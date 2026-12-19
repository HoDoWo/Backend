"""Carrier gateway: book Correos, GLS, SEUR and ShipStation parcels in test mode.

Three modes, selected with ``CARRIER_MODE``:

``mock``
    The fictional HoDoWo carriers of ``shipping.py``. No network, deterministic
    tracking, used by default and by every test.
``sandbox``
    The real carrier APIs of Correos, GLS, SEUR and ShipStation (``TEST_`` key)
    using their test credentials. A carrier without credentials falls back to
    the mock one, so the marketplace keeps working while the contract is being
    signed.
``live``
    Real credentials and real labels. It is never used for a simulated
    checkout: only a Stripe-confirmed order books a live shipment.

Official-partner orders are labelled with ShipStation API V2; community
sellers keep the Correos/GLS/SEUR adapters. The adapters use ``httpx``
directly so they can be tested with ``httpx.MockTransport``. No secret is ever
logged.

Configuration lives in ``config.py`` and ``.env.example``: ``GLS_*``,
``SEUR_*``, ``CORREOS_*`` and ``SHIPSTATION_*``. The test endpoints are:

* GLS ShipIT REST: the base URL and credentials are issued by GLS.
* SEUR Atlas: ``https://servicios.apipre.seur.io``.
* Correos: ``https://preregistroenviospre.correos.es/preregistroenvios``.
* ShipStation V2: ``https://api.shipstation.com/v2``.
"""

from __future__ import annotations

import base64
import datetime as dt
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from xml.sax.saxutils import escape

import httpx

import config
import logging_config
import shipping

logger = logging_config.get_logger(__name__)

DEFAULT_COUNTRY = "ES"
LABEL_MAX_INLINE_BYTES = 700_000


class CarrierError(RuntimeError):
    """A carrier refused the request or returned something unusable."""

    def __init__(self, detail: str, status_code: int = 502) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass
class BookingResult:
    tracking_number: str
    provider: str
    label_base64: str | None = None
    label_content_type: str | None = "application/pdf"
    label_url: str | None = None
    tracking_url: str | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)
    # The carrier's own id for tracking later (ShipStation label_id, else the order id).
    provider_reference: str | None = None
    # Real carrier behind the platform, e.g. ShipStation's carrier_code ("ups" -> "UPS").
    carrier_name: str | None = None


def now_ms() -> int:
    return int(time.time() * 1000)


def _http_client(timeout: float) -> httpx.Client:
    """One client per booking; tests replace this with a MockTransport client."""
    return httpx.Client(timeout=timeout, follow_redirects=True)


def _find_key(data: Any, key: str) -> Any:
    """First non-empty value of [key] in a nested response (carrier formats vary)."""
    if isinstance(data, dict):
        value = data.get(key)
        if value not in (None, "", []):
            return value
        for child in data.values():
            found = _find_key(child, key)
            if found is not None:
                return found
    elif isinstance(data, list):
        for child in data:
            found = _find_key(child, key)
            if found is not None:
                return found
    return None


def _http_error(response: httpx.Response) -> str:
    """A client-safe description of a carrier error response."""
    try:
        body = response.json()
    except ValueError:
        body = response.text
    detail = ""
    if isinstance(body, dict):
        detail = str(body.get("message") or body.get("error") or body.get("detail") or "")
        errors = body.get("errors")
        if not detail and isinstance(errors, list):
            messages = []
            for item in errors:
                if isinstance(item, dict):
                    message = str(item.get("message") or item.get("error_code") or "").strip()
                else:
                    message = str(item or "").strip()
                if message:
                    messages.append(message)
            detail = "; ".join(messages)
    elif body:
        detail = str(body)
    detail = " ".join(detail.split())[:300]
    return f"{response.status_code}{': ' + detail if detail else ''}"


def _street_parts(street: str) -> tuple[str, str]:
    """Split "Carrer Major 5" into ("Carrer Major", "5") for GLS/SEUR."""
    street = " ".join(str(street or "").split())
    match = re.match(r"^(.*?)[,\s]+(\d+[A-Za-z]?)$", street)
    if not match:
        return street, "1"
    return match.group(1).strip() or street, match.group(2)


def _weight_kg(size: str) -> float:
    """A conservative declared weight for the parcel-size band."""
    limits = shipping.PARCEL_SIZES.get(size, shipping.PARCEL_SIZES[shipping.DEFAULT_SIZE])
    return max(float(limits["max_kg"]) * 0.6, 0.1)


def _iso_ms(value: str | None) -> int:
    """Parse an ISO timestamp from a carrier into epoch milliseconds."""
    if not value:
        return now_ms()
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return now_ms()
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return int(parsed.timestamp() * 1000)


def _tracking_url(provider: str, tracking: str) -> str:
    if provider == "gls":
        return f"https://gls-group.eu/EU/en/parcel-tracking?match={tracking}"
    if provider == "seur":
        return f"https://www.seur.com/livetracking/?segOnlineIdentificador={tracking}"
    if provider == "correos":
        return (
            "https://www.correos.es/es/es/herramientas/localizador/envios/detalle"
            f"?tracking-number={tracking}"
        )
    return ""


class _Provider:
    name = ""

    def __init__(self, settings: config.CarrierSettings) -> None:
        self.settings = settings

    @property
    def configured(self) -> bool:
        raise NotImplementedError

    def book(self, *, order_id: str, service: str, size: str,
             recipient: dict[str, Any], point: dict[str, Any] | None,
             sender_zip: str | None) -> BookingResult:
        raise NotImplementedError

    def tracking(self, shipment: dict[str, Any]) -> list[dict[str, Any]]:
        return []


class GlsProvider(_Provider):
    """GLS ShipIT REST (createParcels + parceldetails)."""

    name = "gls"

    @property
    def configured(self) -> bool:
        return bool(
            self.settings.gls_base_url
            and self.settings.gls_contact_id
            and self.settings.gls_username
            and self.settings.gls_password
        )

    def _url(self, path: str) -> str:
        return f"{self.settings.gls_base_url.rstrip('/')}/{path.lstrip('/')}"

    def book(self, *, order_id: str, service: str, size: str,
             recipient: dict[str, Any], point: dict[str, Any] | None,
             sender_zip: str | None) -> BookingResult:
        street, number = _street_parts(str(recipient.get("street") or ""))
        address = {
            "Name1": str(recipient.get("name") or "HoDoWo buyer")[:40],
            "CountryCode": DEFAULT_COUNTRY,
            "ZIPCode": str(recipient.get("zip") or "")[:10],
            "City": str(recipient.get("city") or "")[:40],
            "Street": street[:40],
            "StreetNumber": number[:40],
        }
        if recipient.get("phone"):
            address["MobilePhoneNumber"] = str(recipient["phone"])[:35]
        payload = {
            "Shipment": {
                "Product": "PARCEL",
                "ShipmentReference": [order_id],
                "Shipper": {"ContactID": self.settings.gls_contact_id},
                "Consignee": {"Address": address},
                "ShipmentUnit": [
                    {
                        "Weight": round(_weight_kg(size), 2),
                        "ShipmentUnitReference": [order_id],
                    }
                ],
            },
            "PrintingOptions": {
                "ReturnLabels": {"TemplateSet": "NONE", "LabelFormat": "PDF"}
            },
            "ReturnOptions": {"ReturnPrintData": "true", "ReturnRoutingInfo": "false"},
        }
        with _http_client(self.settings.timeout_seconds) as client:
            response = client.post(
                self._url("/shipments"),
                json=payload,
                auth=(self.settings.gls_username, self.settings.gls_password),
                headers={"Accept": "application/json"},
            )
        if not response.is_success:
            raise CarrierError(f"GLS rejected the shipment: {_http_error(response)}")
        data = response.json()
        tracking = _find_key(data, "TrackID") or _find_key(data, "ParcelNumber")
        if not tracking:
            raise CarrierError("GLS returned no tracking number")
        return BookingResult(
            tracking_number=str(tracking),
            provider=self.name,
            label_base64=_find_key(data, "PrintData"),
            label_content_type="application/pdf",
            tracking_url=_tracking_url(self.name, str(tracking)),
            raw=data,
        )

    def tracking(self, shipment: dict[str, Any]) -> list[dict[str, Any]]:
        payload = {"TrackID": shipment.get("tracking_number")}
        with _http_client(self.settings.timeout_seconds) as client:
            response = client.post(
                self._url("/tracking/parceldetails"),
                json=payload,
                auth=(self.settings.gls_username, self.settings.gls_password),
                headers={"Accept": "application/json"},
            )
        if not response.is_success:
            raise CarrierError(f"GLS tracking failed: {_http_error(response)}")
        history = _find_key(response.json(), "History") or []
        statuses = {
            "DATA_RECEIVED": shipping.LABEL_CREATED,
            "PICKUP": shipping.DROPPED_OFF,
            "HUB": shipping.IN_TRANSIT,
            "IN_DELIVERY": shipping.OUT_FOR_DELIVERY,
            "DELIVERED": shipping.DELIVERED,
            "CANCELLED": shipping.CANCELLED,
        }
        events = []
        for item in history:
            if not isinstance(item, dict):
                continue
            status = statuses.get(str(item.get("StatusCode") or "").upper())
            if not status:
                continue
            events.append({
                "code": status,
                "at": _iso_ms(item.get("Date")),
                "description": item.get("Description"),
                "location": item.get("Location"),
            })
        return sorted(events, key=lambda event: event["at"])


class SeurProvider(_Provider):
    """SEUR Atlas API (pic_token + shipments + labels + tracking)."""

    name = "seur"

    @property
    def configured(self) -> bool:
        return bool(
            self.settings.seur_base_url
            and self.settings.seur_client_id
            and self.settings.seur_client_secret
            and self.settings.seur_username
            and self.settings.seur_password
            and self.settings.seur_account_code
            and self.settings.seur_vat
        )

    def _url(self, path: str) -> str:
        return f"{self.settings.seur_base_url.rstrip('/')}/{path.lstrip('/')}"

    def _token(self, client: httpx.Client) -> str:
        response = client.post(
            self._url("/pic_token"),
            data={
                "grant_type": "password",
                "client_id": self.settings.seur_client_id,
                "client_secret": self.settings.seur_client_secret,
                "username": self.settings.seur_username,
                "password": self.settings.seur_password,
            },
        )
        if not response.is_success:
            raise CarrierError(f"SEUR authentication failed: {_http_error(response)}")
        token = (response.json() or {}).get("access_token")
        if not token:
            raise CarrierError("SEUR returned no access token")
        return str(token)

    def book(self, *, order_id: str, service: str, size: str,
             recipient: dict[str, Any], point: dict[str, Any] | None,
             sender_zip: str | None) -> BookingResult:
        street, _ = _street_parts(str(recipient.get("street") or ""))
        payload = {
            # 15 = SEUR 48, 2 = standard parcel. Both are test defaults and can
            # be changed with SEUR_SERVICE_CODE / SEUR_PRODUCT_CODE later.
            "serviceCode": 15,
            "productCode": 2,
            "charges": "P",
            "reference": order_id,
            "receiver": {
                "name": str(recipient.get("name") or "HoDoWo buyer"),
                "email": "",
                "phone": str(recipient.get("phone") or ""),
                "contactName": str(recipient.get("name") or ""),
                "address": {
                    "streetName": street,
                    "cityName": str(recipient.get("city") or ""),
                    "postalCode": str(recipient.get("zip") or ""),
                    "country": DEFAULT_COUNTRY,
                },
            },
            "sender": {
                "name": self.settings.seur_sender_name,
                "email": self.settings.seur_sender_email,
                "phone": self.settings.seur_sender_phone,
                "accountNumber": self.settings.seur_account_code,
                "contactName": self.settings.seur_sender_name,
                "address": {
                    "streetName": self.settings.seur_sender_street,
                    "cityName": self.settings.seur_sender_city,
                    "postalCode": self.settings.seur_sender_zip,
                    "country": self.settings.seur_sender_country,
                },
            },
            "comments": f"HoDoWo order {order_id}",
            "parcels": [
                {"weight": round(_weight_kg(size), 2), "width": 1, "height": 1, "length": 1}
            ],
        }
        with _http_client(self.settings.timeout_seconds) as client:
            token = self._token(client)
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            response = client.post(self._url("/pic/v1/shipments"), json=payload, headers=headers)
            if not response.is_success:
                raise CarrierError(f"SEUR rejected the shipment: {_http_error(response)}")
            data = (response.json() or {}).get("data") or {}
            tracking = data.get("shipmentCode") if isinstance(data, dict) else None
            if not tracking:
                tracking = _find_key(data, "shipmentCode")
            if not tracking:
                raise CarrierError("SEUR returned no tracking number")
            label = self._label(client, str(tracking), headers)
        return BookingResult(
            tracking_number=str(tracking),
            provider=self.name,
            label_base64=label,
            label_content_type="application/pdf",
            tracking_url=_tracking_url(self.name, str(tracking)),
        )

    def _label(self, client: httpx.Client, tracking: str, headers: dict[str, str]) -> str | None:
        response = client.get(
            self._url("/pic/v1/labels"),
            params={
                "code": tracking,
                "type": "PDF",
                "entity": "EXPEDITIONS",
                "templateType": "NORMAL",
                "outputType": "LABEL",
                "qr": "false",
            },
            headers=headers,
        )
        if not response.is_success:
            raise CarrierError(f"SEUR label failed: {_http_error(response)}")
        data = (response.json() or {}).get("data") or []
        first = data[0] if isinstance(data, list) and data else {}
        if isinstance(first, dict):
            return first.get("label") or first.get("pdf")
        return None

    def tracking(self, shipment: dict[str, Any]) -> list[dict[str, Any]]:
        account, _, unit = self.settings.seur_account_code.partition("-")
        reference = shipment.get("provider_reference") or shipment.get("tracking_number")
        params = {
            "refType": "REFERENCE",
            "ref": reference,
            "idNumber": self.settings.seur_vat,
            "accountNumber": account or self.settings.seur_account_code,
            "businessUnit": unit or "1",
        }
        with _http_client(self.settings.timeout_seconds) as client:
            token = self._token(client)
            response = client.get(
                self._url("/pic/v1/tracking-services/extended"),
                params=params,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            )
        if not response.is_success:
            raise CarrierError(f"SEUR tracking failed: {_http_error(response)}")
        data = (response.json() or {}).get("data") or []
        first = data[0] if isinstance(data, list) and data else {}
        situations = first.get("situations") or [] if isinstance(first, dict) else []
        events = []
        for item in situations:
            if not isinstance(item, dict):
                continue
            events.append({
                "code": _seur_status(str(item.get("eventCode") or "")),
                "at": _iso_ms(item.get("situationDate")),
                "description": item.get("description"),
            })
        return sorted(events, key=lambda event: event["at"])


def _seur_status(code: str) -> str:
    code = code.upper()
    if code.startswith(("LL001", "LL003", "LL009", "LL010", "LL020", "LL030", "LL060", "LL872", "LL873")):
        return shipping.DELIVERED
    if code.startswith("LC"):
        return shipping.OUT_FOR_DELIVERY
    if code.startswith(("LK517", "LK521", "LK522", "LK523")):
        return shipping.CANCELLED
    return shipping.IN_TRANSIT


class CorreosProvider(_Provider):
    """Correos SOAP labeler (Preregistro + Fichero base64)."""

    name = "correos"

    @property
    def configured(self) -> bool:
        return bool(
            self.settings.correos_base_url
            and self.settings.correos_username
            and self.settings.correos_password
            and self.settings.correos_labeler_code
        )

    def book(self, *, order_id: str, service: str, size: str,
             recipient: dict[str, Any], point: dict[str, Any] | None,
             sender_zip: str | None) -> BookingResult:
        now = dt.datetime.now().strftime("%d-%m-%Y %H:%M:%S")
        street, number = _street_parts(str(recipient.get("street") or ""))
        xml = f"""<?xml version="1.0" encoding="utf-8"?>
<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
 xmlns="http://www.correos.es/iris6/services/preregistroetiquetas">
 <soapenv:Header/>
 <soapenv:Body>
  <PreregistroEnvio>
   <FechaOperacion>{now}</FechaOperacion>
   <CodEtiquetador>{escape(self.settings.correos_labeler_code)}</CodEtiquetador>
   <Care>000000</Care>
   <TotalBultos>1</TotalBultos>
   <ModDevEtiqueta>2</ModDevEtiqueta>
   <Remitente>
    <Identificacion>
     <Nombre>{escape(self.settings.correos_sender_name)}</Nombre>
     <Apellido1></Apellido1>
     <Apellido2></Apellido2>
     <Nif>{escape(self.settings.correos_sender_nif)}</Nif>
     <Empresa>{escape(self.settings.correos_sender_company)}</Empresa>
     <PersonaContacto></PersonaContacto>
    </Identificacion>
    <DatosDireccion>
     <Direccion>{escape(self.settings.correos_sender_street)}</Direccion>
     <Numero></Numero>
     <Piso></Piso>
     <Puerta></Puerta>
     <Localidad>{escape(self.settings.correos_sender_city)}</Localidad>
     <Provincia>{escape(self.settings.correos_sender_province)}</Provincia>
    </DatosDireccion>
    <CP>{escape(self.settings.correos_sender_zip)}</CP>
    <Telefonocontacto>{escape(self.settings.correos_sender_phone)}</Telefonocontacto>
    <Email>{escape(self.settings.correos_sender_email)}</Email>
   </Remitente>
   <Destinatario>
    <Identificacion>
     <Nombre>{escape(str(recipient.get("name") or "HoDoWo buyer"))}</Nombre>
     <Apellido1></Apellido1>
     <Apellido2></Apellido2>
    </Identificacion>
    <DatosDireccion>
     <Direccion>{escape(street)}</Direccion>
     <Numero>{escape(number)}</Numero>
     <Piso></Piso>
     <Puerta></Puerta>
     <Localidad>{escape(str(recipient.get("city") or ""))}</Localidad>
     <Provincia>{escape(str(recipient.get("city") or ""))}</Provincia>
    </DatosDireccion>
    <CP>{escape(str(recipient.get("zip") or ""))}</CP>
    <ZIP>{escape(str(recipient.get("zip") or ""))}</ZIP>
    <Pais>ES</Pais>
    <Telefonocontacto>{escape(str(recipient.get("phone") or ""))}</Telefonocontacto>
    <Email></Email>
   </Destinatario>
   <Envio>
    <CodProducto>S0235</CodProducto>
    <ReferenciaCliente>{escape(order_id)}</ReferenciaCliente>
    <ReferenciaCliente2></ReferenciaCliente2>
    <TipoFranqueo>FP</TipoFranqueo>
    <ModalidadEntrega>ST</ModalidadEntrega>
    <Pesos><Peso><TipoPeso>R</TipoPeso><Valor>{int(_weight_kg(size) * 1000)}</Valor></Peso></Pesos>
    <ValoresAnadidos><EntregaExclusivaDestinatario>N</EntregaExclusivaDestinatario></ValoresAnadidos>
    <Observaciones1>HoDoWo order</Observaciones1>
    <Observaciones2></Observaciones2>
    <InstruccionesDevolucion>D</InstruccionesDevolucion>
   </Envio>
  </PreregistroEnvio>
 </soapenv:Body>
</soapenv:Envelope>"""
        with _http_client(self.settings.timeout_seconds) as client:
            response = client.post(
                self.settings.correos_base_url,
                content=xml.encode("utf-8"),
                auth=(self.settings.correos_username, self.settings.correos_password),
                headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": "Preregistro"},
            )
        if not response.is_success:
            raise CarrierError(f"Correos rejected the shipment: {_http_error(response)}")
        result = _xml_text(response.text, "Resultado")
        error = _xml_text(response.text, "Error")
        if error or result not in (None, "0"):
            detail = _xml_text(response.text, "DescError") or error or result
            raise CarrierError(f"Correos rejected the shipment: {detail}")
        tracking = _xml_text(response.text, "CodEnvio")
        if not tracking:
            raise CarrierError("Correos returned no tracking number")
        return BookingResult(
            tracking_number=str(tracking),
            provider=self.name,
            label_base64=_xml_text(response.text, "Fichero"),
            label_content_type="application/pdf",
            tracking_url=_tracking_url(self.name, str(tracking)),
        )


def _xml_text(xml: str, tag: str) -> str | None:
    """Read the first [tag] from a SOAP response without namespace assumptions."""
    import xml.etree.ElementTree as element_tree

    try:
        root = element_tree.fromstring(xml)
    except element_tree.ParseError:
        return None
    for element in root.iter():
        if str(element.tag).split("}")[-1] == tag and element.text:
            return element.text.strip()
    return None


class ShipStationProvider(_Provider):
    """ShipStation API V2 (sandbox ``TEST_`` key): labels and tracking for official partners.

    Carriers are auto-discovered with ``GET /v2/carriers`` unless
    ``SHIPSTATION_CARRIER_ID`` and ``SHIPSTATION_SERVICE_CODE`` are configured.
    """

    name = "shipstation"

    @property
    def configured(self) -> bool:
        return bool(self.settings.shipstation_api_key and self.settings.shipstation_base_url)

    def _url(self, path: str) -> str:
        return f"{self.settings.shipstation_base_url.rstrip('/')}/{path.lstrip('/')}"

    def _headers(self) -> dict[str, str]:
        return {
            "API-Key": self.settings.shipstation_api_key,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _service(self, client: httpx.Client) -> tuple[str, str]:
        """The carrier_id and service_code to book, from env or the account's carriers."""
        carrier_id = self.settings.shipstation_carrier_id
        service_code = self.settings.shipstation_service_code
        if carrier_id and service_code:
            return carrier_id, service_code
        response = client.get(self._url("/carriers"), headers=self._headers())
        if not response.is_success:
            raise CarrierError(f"ShipStation carriers failed: {_http_error(response)}")
        carriers = (response.json() or {}).get("carriers") or []
        for carrier in carriers:
            if not isinstance(carrier, dict):
                continue
            candidate = str(carrier.get("carrier_id") or "")
            if carrier_id and candidate != carrier_id:
                continue
            services = [
                item for item in (carrier.get("services") or [])
                if isinstance(item, dict) and item.get("service_code")
            ]
            if service_code:
                match = next(
                    (item for item in services if str(item["service_code"]) == service_code),
                    None,
                )
                if match:
                    return candidate, str(match["service_code"])
                continue
            if candidate and services:
                return candidate, str(services[0]["service_code"])
        raise CarrierError("ShipStation has no carrier service available for this account")

    def _ship_to(self, recipient: dict[str, Any]) -> dict[str, Any]:
        settings = self.settings
        raw_country = str(recipient.get("country") or "").upper()
        country = raw_country or str(
            settings.shipstation_sender_country or DEFAULT_COUNTRY
        ).upper()
        if settings.mode == "sandbox" and raw_country != "US":
            # ShipStation's sandbox only has US carriers (UPS/FedEx/USPS), which
            # reject non-US addresses. Use the US demo recipient instead.
            recipient = {}
            country = "US"
        city = str(recipient.get("city") or "").strip() or settings.shipstation_demo_city
        province = str(
            recipient.get("province") or recipient.get("state") or ""
        ).strip() or (
            settings.shipstation_demo_province
            if city == settings.shipstation_demo_city
            else city
        )
        return {
            "name": str(recipient.get("name") or "").strip()
            or settings.shipstation_demo_recipient_name,
            "phone": str(recipient.get("phone") or "").strip()
            or settings.shipstation_demo_phone,
            "address_line1": str(recipient.get("street") or "").strip()
            or settings.shipstation_demo_street,
            "city_locality": city,
            "state_province": province,
            "postal_code": str(recipient.get("zip") or "").strip()
            or settings.shipstation_demo_zip,
            "country_code": country,
            "address_residential_indicator": "yes",
        }

    def _ship_from(self) -> dict[str, Any]:
        settings = self.settings
        return {
            "name": settings.shipstation_sender_name,
            "company_name": settings.shipstation_sender_company,
            "phone": settings.shipstation_sender_phone,
            "email": settings.shipstation_sender_email,
            "address_line1": settings.shipstation_sender_street,
            "city_locality": settings.shipstation_sender_city,
            "state_province": settings.shipstation_sender_province,
            "postal_code": settings.shipstation_sender_zip,
            "country_code": settings.shipstation_sender_country or DEFAULT_COUNTRY,
            "address_residential_indicator": "no",
        }

    def _package(self, size: str) -> dict[str, Any]:
        limits = shipping.PARCEL_SIZES.get(size, shipping.PARCEL_SIZES[shipping.DEFAULT_SIZE])
        length, width, height = (max(int(cm), 1) for cm in limits["max_cm"])
        return {
            "weight": {"value": round(_weight_kg(size), 2), "unit": "kilogram"},
            "dimensions": {
                "length": length, "width": width, "height": height, "unit": "centimeter",
            },
        }

    def _download_label(self, client: httpx.Client, href: str) -> str | None:
        """Download the PDF so the seller can print it without ShipStation's expiring URL."""
        try:
            headers: dict[str, str] = {}
            try:
                if httpx.URL(href).host == httpx.URL(self.settings.shipstation_base_url).host:
                    headers["API-Key"] = self.settings.shipstation_api_key
            except httpx.InvalidURL:
                pass
            response = client.get(href, headers=headers)
            if response.is_success and response.content:
                return base64.b64encode(response.content).decode("ascii")
            logger.warning("ShipStation label download failed: %s", response.status_code)
        except Exception:  # noqa: BLE001 - the booking stays valid with its URL
            logger.exception("ShipStation label download failed")
        return None

    def book(self, *, order_id: str, service: str, size: str,
             recipient: dict[str, Any], point: dict[str, Any] | None,
             sender_zip: str | None) -> BookingResult:
        with _http_client(self.settings.timeout_seconds) as client:
            carrier_id, service_code = self._service(client)
            ship_from = self._ship_from()
            package = self._package(size)
            if self.settings.shipstation_package_code:
                package["package_code"] = self.settings.shipstation_package_code
            shipment: dict[str, Any] = {
                "carrier_id": carrier_id,
                "service_code": service_code,
                "ship_date": dt.datetime.now(dt.timezone.utc).isoformat(),
                "ship_to": self._ship_to(recipient),
                "ship_from": ship_from,
                # Stamps.com (USPS) requires an explicit, complete return address.
                "return_to": dict(ship_from),
                "packages": [package],
            }
            payload = {
                "shipment": shipment,
                "label_format": "pdf",
                "label_layout": "4x6",
                "label_download_type": "url",
            }
            response = client.post(self._url("/labels"), json=payload, headers=self._headers())
            if not response.is_success:
                raise CarrierError(f"ShipStation rejected the label: {_http_error(response)}")
            data = response.json() or {}
            tracking = str(data.get("tracking_number") or "")
            if not tracking:
                raise CarrierError("ShipStation returned no tracking number")
            downloads = data.get("label_download") if isinstance(data.get("label_download"), dict) else {}
            href = str(downloads.get("pdf") or downloads.get("href") or "")
            label_base64 = self._download_label(client, href) if href else None
        return BookingResult(
            tracking_number=tracking,
            provider=self.name,
            label_base64=label_base64,
            label_content_type="application/pdf",
            label_url=href or None,
            events=[{
                "code": shipping.LABEL_CREATED,
                "at": now_ms(),
                "description": "Shipping label created",
            }],
            raw=data,
            provider_reference=str(data.get("label_id") or "") or None,
            carrier_name=_shipstation_carrier_name(
                str(data.get("carrier_code") or ""), data.get("service_code")
            ),
        )

    def tracking(self, shipment: dict[str, Any]) -> list[dict[str, Any]]:
        label_id = str(shipment.get("provider_reference") or "")
        if not label_id:
            return []
        with _http_client(self.settings.timeout_seconds) as client:
            response = client.get(
                self._url(f"/labels/{label_id}/track"), headers=self._headers()
            )
        if not response.is_success:
            raise CarrierError(f"ShipStation tracking failed: {_http_error(response)}")
        data = response.json() or {}
        status = str(data.get("status_code") or "").upper()
        events: list[dict[str, Any]] = []
        raw_events = data.get("events") if isinstance(data.get("events"), list) else []
        for item in raw_events:
            if not isinstance(item, dict):
                continue
            description = str(item.get("description") or "").strip() or None
            events.append({
                "code": _shipstation_event_code(description),
                "at": _iso_ms(item.get("occurred_at") or item.get("carrier_occurred_at")),
                "description": description,
                "location": _shipstation_location(item),
            })
        events.sort(key=lambda event: event["at"])
        if not events and status:
            # Sandbox tracking often reports a status without dates. Keep a usable
            # timestamp (the booking time) so the timeline never loses the event.
            raw_occurred = data.get("shipped_date") or data.get("actual_delivery_date")
            occurred = _iso_ms(raw_occurred) if raw_occurred else 0
            if occurred <= 0:
                occurred = int(shipment.get("booked_at") or 0) or now_ms()
            events.append({
                "code": _shipstation_status_code(status),
                "at": occurred,
                "description": data.get("status_description"),
            })
        elif events and status == "DE":
            events[-1] = {**events[-1], "code": shipping.DELIVERED}
        elif events and status == "SP" and events[-1]["code"] in (
            shipping.LABEL_CREATED, shipping.DROPPED_OFF, shipping.IN_TRANSIT,
            shipping.OUT_FOR_DELIVERY,
        ):
            events[-1] = {**events[-1], "code": shipping.READY_FOR_PICKUP}
        return events


_SHIPSTATION_CARRIER_NAMES = {
    "ups": "UPS",
    "usps": "USPS",
    "fedex": "FedEx",
    "dhl_express": "DHL Express",
    "dhl": "DHL",
    "stamps_com": "Stamps.com",
}


def _shipstation_carrier_name(carrier_code: str, service_code: Any = None) -> str:
    code = carrier_code.strip().lower()
    if code in _SHIPSTATION_CARRIER_NAMES:
        return _SHIPSTATION_CARRIER_NAMES[code]
    if code:
        return code.replace("_", " ").title()
    prefix = str(service_code or "").split("_", 1)[0]
    return prefix.replace("_", " ").title() or "ShipStation"


def _shipstation_status_code(status: str) -> str:
    return {
        "AC": shipping.LABEL_CREATED,
        "IT": shipping.IN_TRANSIT,
        "DE": shipping.DELIVERED,
        "EX": shipping.IN_TRANSIT,
        "UN": shipping.LABEL_CREATED,
        "NY": shipping.LABEL_CREATED,
        "AT": shipping.OUT_FOR_DELIVERY,
        "SP": shipping.READY_FOR_PICKUP,
    }.get(status.upper(), shipping.IN_TRANSIT)


def _shipstation_event_code(description: str | None) -> str:
    text = (description or "").lower()
    if "out for delivery" in text or "delivery attempt" in text:
        return shipping.OUT_FOR_DELIVERY
    if any(word in text for word in ("delivered", "signed for")):
        return shipping.DELIVERED
    if any(word in text for word in (
        "available for pickup", "collection location", "pickup point",
        "service point", "ready for pickup", "locker",
    )):
        return shipping.READY_FOR_PICKUP
    if any(word in text for word in (
        "label created", "order received", "information received",
        "not yet in system", "shipment created", "accepted",
    )):
        return shipping.LABEL_CREATED
    if any(word in text for word in (
        "picked up", "dropped off", "received by carrier", "origin scan",
    )):
        return shipping.DROPPED_OFF
    if any(word in text for word in ("cancel", "voided")):
        return shipping.CANCELLED
    return shipping.IN_TRANSIT


def _shipstation_location(item: dict[str, Any]) -> str | None:
    parts = [
        item.get("city_locality"),
        item.get("state_province"),
        item.get("postal_code"),
        item.get("country_code"),
    ]
    text = ", ".join(str(part).strip() for part in parts if str(part or "").strip())
    return text or None


_PROVIDERS: dict[str, Callable[[config.CarrierSettings], _Provider]] = {
    "gls": GlsProvider,
    "seur": SeurProvider,
    "correos": CorreosProvider,
    "shipstation": ShipStationProvider,
}


def provider_for(carrier_id: str | None,
                 settings: config.CarrierSettings | None = None) -> _Provider | None:
    """The adapter for [carrier_id] (``gls_home`` -> GLS), or None for a mock carrier."""
    family = str(carrier_id or "").split("_", 1)[0]
    factory = _PROVIDERS.get(family)
    if factory is None:
        return None
    return factory(settings or config.get_carrier_settings())


def provider_status() -> list[dict[str, Any]]:
    """Which active carrier has credentials, for the seller/buyer UI."""
    settings = config.get_carrier_settings()
    result = []
    for carrier_id in shipping.active_carrier_ids():
        provider = provider_for(carrier_id, settings)
        result.append({
            "carrier": carrier_id,
            "name": shipping.CARRIERS[carrier_id]["name"],
            "provider": provider.name if provider else "mock",
            "configured": bool(provider and provider.configured),
            "mode": settings.mode,
        })
    return result


def book_for_order(order: dict[str, Any], *, allow_live: bool = True) -> dict[str, Any] | None:
    """Book the parcel of a paid order, or return the mock shipment.

    Never raises: a carrier outage must not lose a paid order. The shipment is
    returned with ``fallback_reason`` instead, so the seller can retry later.
    """
    shipment = order.get("shipment")
    if not shipment:
        return None
    settings = config.get_carrier_settings()
    if settings.mode == "mock" or (settings.mode == "live" and not allow_live):
        return shipment

    provider = provider_for(shipment.get("carrier"), settings)
    if provider is None or not provider.configured:
        reason = "no real carrier adapter" if provider is None else "credentials not configured"
        logger.warning("Carrier %s uses the mock fallback (%s)", shipment.get("carrier"), reason)
        return {**shipment, "mode": "mock", "fallback_reason": reason}

    try:
        booking = provider.book(
            order_id=str(order.get("order_id") or ""),
            service=str(shipment.get("service") or shipping.HOME),
            size=str(shipment.get("parcel_size") or shipping.DEFAULT_SIZE),
            recipient=dict(shipment.get("recipient") or {}),
            point=shipment.get("point"),
            sender_zip=shipment.get("sender_zip"),
        )
    except CarrierError as exc:
        logger.warning("Carrier %s booking failed, using mock: %s", provider.name, exc.detail)
        return {**shipment, "mode": "mock", "fallback_reason": exc.detail}
    except Exception as exc:  # noqa: BLE001 - a carrier outage must not lose the order
        logger.exception("Unexpected carrier %s error, using mock", provider.name)
        return {**shipment, "mode": "mock", "fallback_reason": str(exc)[:300]}

    label = None
    if booking.label_base64:
        if len(booking.label_base64) <= LABEL_MAX_INLINE_BYTES:
            label = {
                "base64": booking.label_base64,
                "content_type": booking.label_content_type or "application/pdf",
            }
        else:
            logger.warning("Carrier %s label too large to store inline", provider.name)

    # The ShipStation sandbox never simulates carrier scans. In sandbox mode the
    # demo timeline is advanced locally (label created -> delivered) while the
    # label and tracking number are real sandbox ones.
    demo_tracking = (
        settings.mode != "live"
        and provider.name == "shipstation"
        and settings.shipstation_demo_tracking
    )
    result = {
        **shipment,
        "tracking_number": booking.tracking_number,
        "tracking_url": booking.tracking_url,
        "label_url": booking.label_url,
        "label": label,
        "mode": settings.mode,
        "provider": provider.name,
        "test": settings.mode != "live",
        # ShipStation tracks by its label_id, not by the marketplace order id.
        "provider_reference": booking.provider_reference or str(order.get("order_id") or ""),
        "carrier_name": booking.carrier_name or shipment.get("carrier_name"),
        "booked_at": now_ms(),
        "fallback_reason": None,
    }
    if demo_tracking:
        # No stored events: shipping.tracking_events() simulates the timeline.
        result.pop("tracking_events", None)
        result["demo_tracking"] = True
    else:
        result["tracking_events"] = booking.events or []
    return result


def refresh_tracking(order: dict[str, Any]) -> bool:
    """Fetch the carrier status and store it on the shipment (True when changed)."""
    shipment = order.get("shipment") or {}
    if not shipment.get("provider"):
        return False
    if shipment.get("demo_tracking"):
        # Sandbox has no carrier scans; the local demo timeline is the source.
        return False
    settings = config.get_carrier_settings()
    provider = provider_for(shipment.get("provider") or shipment.get("carrier"), settings)
    if provider is None or not provider.configured:
        return False
    try:
        events = provider.tracking(shipment)
    except CarrierError as exc:
        logger.warning("Tracking refresh failed for %s: %s", shipment.get("carrier"), exc.detail)
        return False
    except Exception:  # noqa: BLE001 - tracking must never break an order
        logger.exception("Unexpected tracking error for %s", shipment.get("carrier"))
        return False
    if not events:
        return False
    shipment["tracking_events"] = events
    shipment["tracked_at"] = now_ms()
    return True

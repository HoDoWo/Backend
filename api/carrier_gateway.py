"""Carrier gateway: book Correos, GLS and SEUR parcels in test mode.

Three modes, selected with ``CARRIER_MODE``:

``mock``
    The fictional HoDoWo carriers of ``shipping.py``. No network, deterministic
    tracking, used by default and by every test.
``sandbox``
    The real carrier APIs of Correos, GLS and SEUR using their test
    credentials. A carrier without credentials falls back to the mock one, so
    the marketplace keeps working while the contract is being signed.
``live``
    Real credentials and real labels. It is never used for a simulated
    checkout: only a Stripe-confirmed order books a live shipment.

The adapters use ``httpx`` directly so they can be tested with
``httpx.MockTransport``. No secret is ever logged.

Configuration lives in ``config.py`` and ``.env.example``: ``GLS_*``,
``SEUR_*`` and ``CORREOS_*``. The test endpoints are:

* GLS ShipIT REST: the base URL and credentials are issued by GLS.
* SEUR Atlas: ``https://servicios.apipre.seur.io``.
* Correos: ``https://preregistroenviospre.correos.es/preregistroenvios``.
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


_PROVIDERS: dict[str, Callable[[config.CarrierSettings], _Provider]] = {
    "gls": GlsProvider,
    "seur": SeurProvider,
    "correos": CorreosProvider,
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

    return {
        **shipment,
        "tracking_number": booking.tracking_number,
        "tracking_url": booking.tracking_url,
        "label_url": booking.label_url,
        "label": label,
        "mode": settings.mode,
        "provider": provider.name,
        "test": settings.mode != "live",
        "provider_reference": str(order.get("order_id") or ""),
        "booked_at": now_ms(),
        "tracking_events": booking.events or [],
        "fallback_reason": None,
    }


def refresh_tracking(order: dict[str, Any]) -> bool:
    """Fetch the carrier status and store it on the shipment (True when changed)."""
    shipment = order.get("shipment") or {}
    if not shipment.get("provider"):
        return False
    settings = config.get_carrier_settings()
    provider = provider_for(shipment.get("carrier"), settings)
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

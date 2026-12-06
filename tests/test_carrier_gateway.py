"""Carrier gateway: mock/sandbox selection and the Correos, GLS and SEUR adapters."""

from __future__ import annotations

import base64
import json

import httpx
import pytest
from fastapi.testclient import TestClient

import carrier_gateway
import config
import shipping
from index import app
from jwt_helpers import bearer, make_token

client = TestClient(app, headers=bearer(make_token(sub="buyer-1")))
RECIPIENT = {
    "name": "Laia Puig",
    "street": "Carrer Major 5",
    "zip": "08001",
    "city": "Barcelona",
    "phone": "+34 600 000 000",
}
PDF = base64.b64encode(b"%PDF-1.4 carrier label").decode()


def use_transport(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        carrier_gateway,
        "_http_client",
        lambda timeout: httpx.Client(transport=transport, timeout=timeout),
    )
    return transport


def clear_carrier_credentials(monkeypatch):
    for name in (
        "GLS_BASE_URL", "GLS_CONTACT_ID", "GLS_USERNAME", "GLS_PASSWORD",
        "SEUR_CLIENT_ID", "SEUR_CLIENT_SECRET", "SEUR_USERNAME", "SEUR_PASSWORD",
        "SEUR_ACCOUNT_CODE", "SEUR_VAT",
        "CORREOS_USERNAME", "CORREOS_PASSWORD", "CORREOS_LABELER_CODE",
    ):
        monkeypatch.delenv(name, raising=False)


def sandbox(monkeypatch, **env):
    monkeypatch.setenv("CARRIER_MODE", "sandbox")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return config.get_carrier_settings()


# ---------- mode and catalogue ----------


def test_mock_is_the_default_and_keeps_the_fictional_carriers():
    settings = config.get_carrier_settings()

    assert settings.mode == "mock"
    assert [option["carrier"] for option in shipping.options("small")] == [
        "hodo_home", "hodo_point", "hodo_locker",
    ]


def test_an_unknown_mode_is_refused(monkeypatch):
    monkeypatch.setenv("CARRIER_MODE", "production-ish")

    with pytest.raises(config.ConfigurationError):
        config.get_carrier_settings()


def test_sandbox_lists_the_real_carriers(monkeypatch):
    sandbox(monkeypatch)
    body = client.get("/api/marketplace/shipping/options").json()

    assert body["mode"] == "sandbox"
    assert body["test"] is True
    assert {carrier["id"] for carrier in body["carriers"]} == {
        "correos_home", "gls_home", "seur_home",
    }
    assert {option["carrier"] for option in shipping.options("small")} == {
        "correos_home", "gls_home", "seur_home",
    }


def test_health_of_each_real_carrier_without_credentials(monkeypatch):
    clear_carrier_credentials(monkeypatch)
    sandbox(monkeypatch)
    status = {item["carrier"]: item for item in carrier_gateway.provider_status()}

    assert status["gls_home"]["configured"] is False
    assert status["correos_home"]["configured"] is False
    assert all(item["mode"] == "sandbox" for item in status.values())


# ---------- GLS ----------


def test_gls_books_a_parcel_and_reads_the_label(monkeypatch):
    settings = sandbox(
        monkeypatch,
        GLS_BASE_URL="https://gls.test/backend/rs",
        GLS_CONTACT_ID="contact-1",
        GLS_USERNAME="user",
        GLS_PASSWORD="secret",
    )
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/shipments"):
            seen["payload"] = json.loads(request.content)
            seen["auth"] = request.headers["authorization"]
            return httpx.Response(200, json={"CreatedShipment": {"ParcelData": [
                {"TrackID": "GLS12345", "PrintData": PDF}
            ]}})
        return httpx.Response(404)

    use_transport(monkeypatch, handler)
    provider = carrier_gateway.GlsProvider(settings)
    booking = provider.book(order_id="order-1", service=shipping.HOME, size="small",
                            recipient=RECIPIENT, point=None, sender_zip="080xx")

    assert booking.tracking_number == "GLS12345"
    assert base64.b64decode(booking.label_base64) == b"%PDF-1.4 carrier label"
    assert seen["auth"].startswith("Basic ")
    assert seen["payload"]["Shipment"]["Shipper"]["ContactID"] == "contact-1"
    assert seen["payload"]["Shipment"]["Consignee"]["Address"]["Street"] == "Carrer Major"
    assert seen["payload"]["Shipment"]["Consignee"]["Address"]["StreetNumber"] == "5"
    assert seen["payload"]["Shipment"]["ShipmentUnit"][0]["Weight"] > 0


def test_gls_tracking_maps_the_carrier_statuses(monkeypatch):
    settings = sandbox(
        monkeypatch,
        GLS_BASE_URL="https://gls.test/backend/rs",
        GLS_CONTACT_ID="contact-1",
        GLS_USERNAME="user",
        GLS_PASSWORD="secret",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/tracking/parceldetails")
        return httpx.Response(200, json={"UnitDetail": {"History": [
            {"Date": "2026-12-05T09:00:00+01:00", "StatusCode": "DATA_RECEIVED"},
            {"Date": "2026-12-06T10:00:00+01:00", "StatusCode": "DELIVERED"},
        ]}})

    use_transport(monkeypatch, handler)
    events = carrier_gateway.GlsProvider(settings).tracking({"tracking_number": "GLS12345"})

    assert [event["code"] for event in events] == [shipping.LABEL_CREATED, shipping.DELIVERED]


# ---------- SEUR ----------


def test_seur_authenticates_books_and_downloads_the_label(monkeypatch):
    settings = sandbox(
        monkeypatch,
        SEUR_CLIENT_ID="client",
        SEUR_CLIENT_SECRET="secret",
        SEUR_USERNAME="user",
        SEUR_PASSWORD="password",
        SEUR_ACCOUNT_CODE="12345-01",
        SEUR_VAT="B12345678",
    )
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/pic_token"):
            assert b"grant_type=password" in request.content
            return httpx.Response(200, json={"access_token": "token-1"})
        if request.url.path.endswith("/pic/v1/shipments"):
            assert request.headers["authorization"] == "Bearer token-1"
            return httpx.Response(200, json={"data": {"shipmentCode": "SEUR123"}})
        if request.url.path.endswith("/pic/v1/labels"):
            return httpx.Response(200, json={"data": [{"label": PDF}]})
        return httpx.Response(404)

    use_transport(monkeypatch, handler)
    booking = carrier_gateway.SeurProvider(settings).book(
        order_id="order-1", service=shipping.HOME, size="medium",
        recipient=RECIPIENT, point=None, sender_zip="080xx",
    )

    assert booking.tracking_number == "SEUR123"
    assert base64.b64decode(booking.label_base64) == b"%PDF-1.4 carrier label"
    assert calls == ["/pic_token", "/pic/v1/shipments", "/pic/v1/labels"]


def test_seur_maps_a_delivered_event(monkeypatch):
    settings = sandbox(
        monkeypatch,
        SEUR_CLIENT_ID="client",
        SEUR_CLIENT_SECRET="secret",
        SEUR_USERNAME="user",
        SEUR_PASSWORD="password",
        SEUR_ACCOUNT_CODE="12345-01",
        SEUR_VAT="B12345678",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pic_token"):
            return httpx.Response(200, json={"access_token": "token-1"})
        return httpx.Response(200, json={"data": [{"situations": [
            {"situationDate": "2026-12-06T10:00:00+01:00", "eventCode": "LL001",
             "description": "Entregado"},
        ]}]})

    use_transport(monkeypatch, handler)
    events = carrier_gateway.SeurProvider(settings).tracking({"tracking_number": "SEUR123"})

    assert [(event["code"], event["description"]) for event in events] == [
        (shipping.DELIVERED, "Entregado"),
    ]


# ---------- Correos ----------


def test_correos_builds_the_soap_request_and_reads_the_label(monkeypatch):
    settings = sandbox(
        monkeypatch,
        CORREOS_USERNAME="user",
        CORREOS_PASSWORD="password",
        CORREOS_LABELER_CODE="LABELER-1",
    )
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content.decode()
        seen["auth"] = request.headers["authorization"]
        return httpx.Response(200, text=f"""<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
 <soap:Body>
  <PreregistroEnvioResponse xmlns="http://www.correos.es/iris6/services/preregistroetiquetas">
   <Resultado>0</Resultado>
   <CodEnvio>COR123</CodEnvio>
   <Fichero>{PDF}</Fichero>
  </PreregistroEnvioResponse>
 </soap:Body>
</soap:Envelope>""")

    use_transport(monkeypatch, handler)
    booking = carrier_gateway.CorreosProvider(settings).book(
        order_id="order-1", service=shipping.HOME, size="large",
        recipient=RECIPIENT, point=None, sender_zip="080xx",
    )

    assert seen["auth"].startswith("Basic ")
    assert "<CodEtiquetador>LABELER-1</CodEtiquetador>" in seen["body"]
    assert "<CodProducto>S0235</CodProducto>" in seen["body"]
    assert "<ReferenciaCliente>order-1</ReferenciaCliente>" in seen["body"]
    assert booking.tracking_number == "COR123"
    assert base64.b64decode(booking.label_base64) == b"%PDF-1.4 carrier label"


def test_a_correos_error_is_reported(monkeypatch):
    settings = sandbox(
        monkeypatch,
        CORREOS_USERNAME="user",
        CORREOS_PASSWORD="password",
        CORREOS_LABELER_CODE="LABELER-1",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="""<?xml version="1.0"?>
<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/"><Body>
 <PreregistroEnvioResponse><Error>300</Error><DescError>Codigo de etiquetador no valido</DescError>
 </PreregistroEnvioResponse></Body></Envelope>""")

    use_transport(monkeypatch, handler)
    with pytest.raises(carrier_gateway.CarrierError, match="no valido"):
        carrier_gateway.CorreosProvider(settings).book(
            order_id="order-1", service=shipping.HOME, size="small",
            recipient=RECIPIENT, point=None, sender_zip="080xx",
        )


# ---------- gateway fallback and order integration ----------


def test_a_missing_credential_falls_back_to_the_mock_carrier(monkeypatch):
    clear_carrier_credentials(monkeypatch)
    sandbox(monkeypatch)
    shipment = shipping.new_shipment(
        "order-1", "ship:gls_home", "small", RECIPIENT, None, "080xx"
    )

    booked = carrier_gateway.book_for_order({"order_id": "order-1", "shipment": shipment})

    assert booked["mode"] == "mock"
    assert booked["tracking_number"] == shipment["tracking_number"]
    assert booked["fallback_reason"] == "credentials not configured"


def test_a_paid_order_gets_the_real_tracking_and_label(monkeypatch):
    clear_carrier_credentials(monkeypatch)
    sandbox(
        monkeypatch,
        GLS_BASE_URL="https://gls.test/backend/rs",
        GLS_CONTACT_ID="contact-1",
        GLS_USERNAME="user",
        GLS_PASSWORD="secret",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"CreatedShipment": {"ParcelData": [
            {"TrackID": "GLS99999", "PrintData": PDF}
        ]}})

    use_transport(monkeypatch, handler)
    shipment = shipping.new_shipment(
        "order-1", "ship:gls_home", "small", RECIPIENT, None, "080xx"
    )
    booked = carrier_gateway.book_for_order({"order_id": "order-1", "shipment": shipment})

    assert booked["provider"] == "gls" and booked["mode"] == "sandbox"
    assert booked["tracking_number"] == "GLS99999"
    assert booked["label"]["content_type"] == "application/pdf"
    assert booked["tracking_url"].endswith("GLS99999")
    assert booked["test"] is True


def test_refresh_tracking_stores_the_carrier_events(monkeypatch):
    clear_carrier_credentials(monkeypatch)
    sandbox(
        monkeypatch,
        GLS_BASE_URL="https://gls.test/backend/rs",
        GLS_CONTACT_ID="contact-1",
        GLS_USERNAME="user",
        GLS_PASSWORD="secret",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"UnitDetail": {"History": [
            {"Date": "2026-12-06T10:00:00+01:00", "StatusCode": "DELIVERED"},
        ]}})

    use_transport(monkeypatch, handler)
    shipment = {
        "carrier": "gls_home",
        "provider": "gls",
        "tracking_number": "GLS99999",
        "provider_reference": "order-1",
    }
    order = {"order_id": "order-1", "shipment": shipment}

    assert carrier_gateway.refresh_tracking(order) is True
    assert [event["code"] for event in shipment["tracking_events"]] == [shipping.DELIVERED]

# Shipping of second-hand items (test mode)

It works like Vinted or Wallapop. The seller says how big the parcel is. The buyer picks a
carrier service and pays for it. The seller then prints a label, and the buyer follows the tracking.

**Everything is simulated**: the carriers are fictional HoDoWo test services, no parcel is
booked, and labels say "TEST - NOT A REAL SHIPMENT".

## Parcel sizes (`parcel_size` of a listing)

| Size | Max weight | Max size |
|---|---|---|
| `small` | 2 kg | 35×25×10 cm |
| `medium` | 5 kg | 40×30×20 cm |
| `large` | 15 kg | 60×40×40 cm |

Listings that ship without a size count as `medium`. Several items of one seller travel in
one parcel: the biggest size, one size up when there is more than one item.
`shipping_price_cents` of a listing is no longer used.

## Carriers (`shipping.CARRIERS`)

| Method | Service | Small | Medium | Large | Days | Tracking |
|---|---|---|---|---|---|---|
| `ship:hodo_home` | home delivery | 4,49 € | 5,99 € | 8,99 € | 2–4 | `HDH0123456789TS` |
| `ship:hodo_point` | pickup point | 2,89 € | 3,69 € | 5,99 € | 3–5 | `HDP-0123-4567-89` |
| `ship:hodo_locker` | locker | 2,99 € | 3,99 € | — | 2–3 | `HDL012345678901` |

Local pickup (`pickup`) stays free.

## API

| Endpoint | What |
|---|---|
| `GET /api/marketplace/shipping/options` | parcel sizes and carriers with prices |
| `GET /api/marketplace/shipping/points?carrier=hodo_point&zip=08001` | 4 fictional points near the postcode (the same every time) |
| `POST /api/marketplace/checkout/quote` | each community group has `options` (`ship:*` with `carrier`, `service`, price) and `parcel_size` |
| `POST /api/marketplace/checkout` | adds `pickup_points` (seller id → point id) and `shipping_address` (`name`; `street`, `zip`, `city` for home; optional `phone`) |
| `GET /api/marketplace/orders[/{id}]` | `shipment`: carrier, tracking number, point, `status`, `events` |
| `GET /api/marketplace/sales[/{id}]` | the seller's paid sales, with the shipment (recipient name only, never the address) |
| `POST /api/marketplace/sales/{id}/ship` | the seller dropped the parcel off: tracking starts |
| `GET /api/marketplace/sales/{id}/label.png` / `.pdf` | the label, seller only (4×6 in, Code 128 barcode, carrier colour) |
| `GET /api/marketplace/orders[/{id}]` | `pickup`: the buyer's collection code and QR (see below) |
| `POST /api/marketplace/shipping/collect` | `{"order_id", "code"}`: the test pickup point scans the QR or types the code |
| `POST /api/marketplace/sales/{id}/handed-over` | `{"code"}`: local pickup, the seller types the buyer's code or scans its QR |

## Tracking

`label_created` (paid) → `dropped_off` (seller) → `in_transit` → `ready_for_pickup` (point,
locker) or `out_for_delivery` (home) → `delivered`.

After the drop-off each step takes `SHIPPING_TEST_STEP_SECONDS` (default 120 s), so a whole
delivery can be shown in a demo. The status is computed when the order is read; nothing runs
in the background. At a pickup point or locker the parcel stays `ready_for_pickup` until the
buyer collects it with the code: only then it is `delivered` (and the seller's money available).

## Collection code and QR (`pickup_codes.py`)

Like a locker or a Vinted pickup point, the parcel is given only to whoever shows the code.

- Every order with a test pickup point, a locker or a local pickup gets a random 6-digit
  `pickup_code` when it is created (older orders get one the first time the buyer opens them).
  It is stored in the order, which only the buyer can read (Firestore rules), and never in the
  seller's view.
- The buyer's order has `pickup`: `{"kind": "point" | "local", "state": "waiting" | "ready" |
  "collected", "code", "qr"}`. `code` and `qr` are set only while `state` is `ready`: at the
  point when the parcel is `ready_for_pickup`, for a local pickup from the payment until the
  hand-over. The QR contains `HODOWO-PICKUP:<order_id>:<code>`.
- **Pickup point / locker**: `POST /api/marketplace/shipping/collect` is the test terminal of
  the point. Any signed-in user can call it, but only the right code opens the parcel; it
  answers only the order id and the new status. `409` when the parcel is not there yet or was
  already collected, `404` for home delivery.
- **Local pickup**: the seller marks the item as handed over only with the buyer's code, so the
  money cannot be released without meeting the buyer.
- A typed code may contain spaces; a scanned QR works too. Five wrong codes answer `429
  {"reason": "pickup_code_locked"}` for 15 minutes; each wrong one answers `422 {"reason":
  "wrong_pickup_code", "attempts_left"}`.
- Real carriers (Correos, GLS, SEUR sandbox) use their own codes and tracking: none of this applies to them.

## Official-partner orders (ShipStation API V2, sandbox)

Official-partner products (`fulfilment.PARTNER`: new/part products sold by a partner or by
`hodowo`) do not use the `ship:*` community flow. Checkout with `standard` or `express`
creates a partner shipment (`carrier="shipstation"`) and, once the order is paid, books a
label through ShipStation API V2.

- Configuration: `SHIPSTATION_API_KEY` (sandbox `TEST_...` key; a production key is refused
  outside `CARRIER_MODE=live`, and a `TEST_` key is refused in live mode),
  `SHIPSTATION_BASE_URL` (default `https://api.shipstation.com/v2`), optional
  `SHIPSTATION_CARRIER_ID` / `SHIPSTATION_SERVICE_CODE` / `SHIPSTATION_PACKAGE_CODE`, sender
  (`SHIPSTATION_SENDER_*`) and demo recipient (`SHIPSTATION_DEMO_*`) defaults.
- Booking: `POST /v2/labels`. Without a pinned carrier/service the gateway auto-discovers the
  first available service with `GET /v2/carriers`. The payload includes an explicit `return_to`
  (Stamps.com/USPS rejects labels without one). The label PDF is downloaded and stored on
  the shipment; the ShipStation `label_id` is saved as `provider_reference`.
- Ship-to address: a hybrid of the buyer's checkout address when present and the demo
  defaults for missing fields (app checkout does not yet have an address form). In sandbox
  mode the defaults are a US demo address (Austin, TX) because the ShipStation sandbox only
  has US carriers (UPS/FedEx/USPS) and rejects non-US origins/destinations; a non-US buyer
  address is replaced by that demo recipient, while mock/live keep the Barcelona defaults.
  A US buyer address is kept. `carrier_name` is mapped from ShipStation's `carrier_code`
  (UPS, USPS, FedEx, DHL, ...).
- Tracking: `GET /v2/labels/{label_id}/track`. Events are stored as `shipment.tracking_events`
  and mapped to the HoDoWo codes (`label_created`, `in_transit`, `out_for_delivery`,
  `ready_for_pickup`, `delivered`, `cancelled`). `GET /api/marketplace/orders[/{id}]` and
  `GET /api/sellers/orders/{id}` refresh the tracking (best effort) and persist any change.
- Sandbox demo timeline: ShipStation's sandbox does not simulate carrier scans. Unless
  `SHIPSTATION_DEMO_TRACKING=false`, a sandbox booking advances the same local timeline as the
  mock carrier once the seller marks the order shipped (label created, dropped off, in transit,
  out for delivery, delivered; `SHIPPING_TEST_STEP_SECONDS` controls the step). Real carrier
  events win whenever an environment provides them, and the demo timeline is never used in
  live mode. In sandbox the tracking endpoint is not polled while the demo timeline is active,
  keeping the demo inside ShipStation's 20 requests/minute sandbox limit.
- Without a ShipStation key the booking falls back to the mock partner shipment
  (`mode="mock"`, deterministic `SS...` tracking) and the existing simulated timeline.
- Seller dashboard: `GET /api/sellers/orders/{id}` returns `tracking_events` and
  `tracking_status`; `GET /api/sellers/orders/{id}/label?file_format=pdf` returns the carrier
  label PDF (or the generated mock test label). Both require the seller session and company.

## Tests

`tests/test_shipping.py`, `tests/test_cart_delivery.py`, `tests/test_pickup_codes.py`,
`tests/test_shipstation.py`, `tests/test_seller_orders.py`.

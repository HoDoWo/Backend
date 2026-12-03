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

## Tracking

`label_created` (paid) → `dropped_off` (seller) → `in_transit` → `ready_for_pickup` (point,
locker) or `out_for_delivery` (home) → `delivered`.

After the drop-off each step takes `SHIPPING_TEST_STEP_SECONDS` (default 120 s), so a whole
delivery can be shown in a demo. The status is computed when the order is read; nothing runs
in the background.

## Tests

`tests/test_shipping.py`, `tests/test_cart_delivery.py`.

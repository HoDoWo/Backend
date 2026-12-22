# Notifications

`GET /api/notifications` (signed-in user) answers `{"items": [...], "unread": n}`. Nothing is stored:
every call works out what is new for the user. The app shows the list under the bell and, every hour,
in the phone's notification bar (app-kotlin `docs/notifications.md`).

| Query | What |
|---|---|
| `country=ES\|IT` | adds the tip of the day and the energy advice for this hour (time zone and tariff of the country) |
| `q=...` (repeated) | the app's last searches, the first 5 are used to choose the sponsored product |
| `Accept-Language` | `en`, `it`, `es`, `ca` for the new texts (tip, energy, parcels, payouts, sponsored) |

## Kinds

| kind | When | `id` |
|---|---|---|
| `message`, `offer`, `offer_accepted`, `offer_declined` | conversations | changes with the last message |
| `price_drop`, `price_change` | a product in the cart changed price | changes with the price |
| `sale` | a second-hand listing was paid (for a week) | per order |
| `money_available` | that sale was delivered or handed over (same rule as Payouts) | per order |
| `parcel_ready` | a bought parcel waits at a pickup point or locker (collection code in the order) | per order |
| `tip` | one a day, about an appliance registered in the Profile; general without appliances | per day |
| `energy` | cheap now, or when to start the user's washing machine, dishwasher, dryer or oven (REE prices for Spain) | per country and day: the phone updates the same notification every hour |
| `sponsored` | one sponsored partner product | per product and day |

`tip`, `energy` and `sponsored` have `unread: false`: they do not add to the bell's badge.

## Targeting (`smart_notifications.py`)

- **Appliances**: read from Firestore `users/{uid}/appliances` (the Profile). Their category comes from
  the category, the name or the subtitle, in any of the app's languages ("Lavatrice Bosch" → washing
  machine). The newest ones come first.
- **Tip**: rotates day by day over the categories of the user's appliances, two tips per category
  (`notification_texts.py`).
- **Energy**: built from `off_peak.off_peak()` for this hour; it names the user's appliances that are
  worth moving to cheap hours, or "washing machine and dishwasher" when there are none.
- **Sponsored**: first a product of the same category and brand as one of the user's appliances (or
  with its model number in the title), then one that matches a recent search, else the product of the
  day. `reason` is `appliance`, `search` or `generic` and the text says why. The candidate products
  come from active sponsored campaigns (inside their dates and with daily budget left); seeded
  products without a campaign keep their static `sponsored` flag ([docs/campaigns.md](campaigns.md)).

Each source is read on its own: if one fails (Firestore, REE, the catalogue), the others are still
returned. Tests: `tests/test_notifications.py`, `tests/test_smart_notifications.py`.

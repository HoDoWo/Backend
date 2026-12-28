# Sponsored campaigns

Partners run sponsored placements through `campaigns` (Backend#96). The web
dashboard uses the partner API below; the app sees the effect in search, the
partner catalogue and the sponsored phone notification without a deploy.

## Access

| Caller | Read | Create / edit / pause |
|---|---|---|
| `role: "partner"`, `partner_admin`, `partner_editor` with a `partner_id` | own partner only | own partner only |
| `partner_viewer` with a `partner_id` | own partner only | `403` (read-only) |
| `role: "admin"` / `admin: true` | any partner (`partner` query filter optional) | any partner; sends `partner_id` when creating |
| regular user | `403` | `403` |

A partner whose `partners/{id}` document has `status` `pending` or `suspended`,
or `active: false`, can still read its campaigns, but writes return `403` with
the reason. The claim aliases and status fields are the partner roles/status
contract of Backend#94; existing `role: "partner"` accounts keep working.

All endpoints need a Bearer Firebase ID token.

## Endpoints

| Method | Path | Body / query | Result |
|---|---|---|---|
| `GET` | `/api/partner/campaigns` | `partner=` (admin), `status=` | `{"items": [...]}` newest first |
| `GET` | `/api/partner/campaigns/{campaign_id}` | - | one campaign |
| `POST` | `/api/partner/campaigns` | create body (below) | `201` + campaign |
| `PATCH` | `/api/partner/campaigns/{campaign_id}` | any subset of the body | `200` + campaign |
| `POST` | `/api/partner/campaigns/{campaign_id}/pause` | - | `200` + campaign with `status: "paused"` |

### Create body

Unknown fields are refused (`422`), so clients cannot set `partner_id` on
PATCH, change the owner of a campaign or send computed fields.

```json
{
  "name": "Winter promo",
  "products": ["voltacasa_VOL-42"],
  "start_date": "2026-12-01",
  "end_date": "2026-12-31",
  "daily_budget_cents": 5000,
  "cost_per_click_cents": 50,
  "status": "active"
}
```

- `products`: 1–100 ids of products that belong to the campaign's partner.
  Every id must be a `partner_products/{partner_id}_{sku}` document of that
  partner; another partner's product is refused with `422`.
- `start_date`, `end_date`: `YYYY-MM-DD`, inclusive, in UTC. `start_date` may
  not be after `end_date`.
- `daily_budget_cents`: integer `0`–`100000000`. `0` means the campaign never
  ranks.
- `cost_per_click_cents`: integer `1`–`100000`, default `50`.
- `status`: `draft`, `active`, `paused` or `ended`, default `draft`. An
  `ended` campaign is terminal: PATCH and pause return `409`.
- `name`: optional, up to 120 characters.

### Response

```json
{
  "id": "campaign-id",
  "partner_id": "voltacasa",
  "partner_name": "VoltaCasa",
  "name": "Winter promo",
  "products": ["voltacasa_VOL-42"],
  "start_date": "2026-12-01",
  "end_date": "2026-12-31",
  "daily_budget_cents": 5000,
  "cost_per_click_cents": 50,
  "status": "active",
  "active": true,
  "clicks_today": 3,
  "spent_today_cents": 150,
  "budget_remaining_cents": 4850,
  "created_at": 1797196800000,
  "updated_at": 1797196800000
}
```

`status` is the effective status: a stored `active` or `paused` campaign whose
`end_date` is before today (UTC) is returned as `ended`. `active` is `true`
only when the effective status is `active`, today is inside the dates and
`budget_remaining_cents > 0`. `clicks_today` and the budget fields are computed
from the daily `partner_stats` aggregates of Backend#97.

## Budget and ranking

- A click on a sponsored placement is reported to `POST /api/events` with the
  product's active `campaign` id (the app already does this).
- For today (UTC), `spent_today_cents = clicks_today × cost_per_click_cents`.
  The campaign has budget left while `spent_today_cents < daily_budget_cents`;
  the budget resets each UTC day.
- Search ranking, the partner catalogue and the sponsored notification mark a
  product `sponsored: true` and expose `campaign: "<campaign id>"` while one of
  its active campaigns has dates covering today and budget left.
- Pausing, ending, or exhausting the budget removes the boost immediately on
  the next request.
- Products not referenced by any campaign keep the static `sponsored` flag
  (seeded data and the existing admin-controlled flow). When a product is
  referenced by any campaign, the campaigns decide: paused/draft/ended/out-of-
  date/out-of-budget means it is not sponsored, even if the static flag was
  set. If several campaigns are active for one product, the earliest created
  wins deterministically.
- Firestore rules keep `campaigns` backend-only; the composite index on
  `partner_id`, `status`, `created_at` lives in `firestore.indexes.json`.

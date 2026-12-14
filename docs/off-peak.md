# Off-peak electricity (app-kotlin #16)

`GET /api/energy/off-peak?country=ES|IT` (Bearer JWT) tells the Home card three things:

- how expensive electricity is now;
- when the next cheap hours start;
- when to run the washer, dishwasher, dryer and oven.

## Tariffs

| Country | Tariff | Cheap | Mid | Peak |
|---|---|---|---|---|
| ES (`Europe/Madrid`) | 2.0TD (PVPC and most offers) | **valle** 00–08, all weekend and national holidays | **llano** 08–10, 14–18, 22–24 | **punta** 10–14, 18–22 |
| IT (`Europe/Rome`) | ARERA bands | **F3** 23–07 Mon–Sat, all Sunday and holidays | **F2** 07–08 and 19–23 Mon–Fri, 07–23 Sat | **F1** 08–19 Mon–Fri |

- Spain counts its fixed-date national holidays as valle.
- Italy counts its holidays, Easter Monday included, as F3.
- Any other country uses Spain.

## Real prices (Spain)

Hourly PVPC prices come from Red Eléctrica's public API (`apidatos.ree.es`, no key), with a
4-second limit. Today's are read once a day and kept in memory. REE publishes tomorrow's around
20:15: after 20:30, if they are still missing, they are read again at most every 15 minutes until
they arrive, so in the evening the window after midnight uses real prices. A failed read keeps the
prices already known. With them, `cheapest_window` is the 3 consecutive
hours with the lowest average price in the next 24 hours, and the tips start then. Without them
(`"source": "schedule"`), the next cheap band is used.

## Answer

```json
{
  "country": "ES", "tariff": "2.0TD", "timezone": "Europe/Madrid", "source": "ree",
  "now": {"band": "punta", "level": "peak", "until": "2026-12-09T14:00+01:00"},
  "next_cheap": {"from": "2026-12-10T00:00+01:00", "to": "2026-12-10T08:00+01:00"},
  "schedule": [{"from": "…", "to": "…", "band": "punta", "level": "peak"}],
  "prices": [{"at": "2026-12-09T11:00+01:00", "eur_kwh": 0.1534, "level": "peak"}],
  "cheapest_window": {"from": "2026-12-09T14:00+01:00", "to": "2026-12-09T17:00+01:00", "avg_eur_kwh": 0.0612},
  "tips": [{"appliance": "washer", "start_at": "2026-12-09T14:00+01:00", "hours": 2}]
}
```

- `level` is `cheap`, `mid` or `peak`; the app writes the band name in its language.
- `next_cheap` is null when it is already cheap.
- Tests: `tests/test_off_peak.py`.

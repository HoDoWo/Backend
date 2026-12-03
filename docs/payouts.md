# Seller payouts (test mode)

A community seller adds the IBAN they are paid on. Their balance grows with every sale.
**No money moves**: verification and withdrawals are simulated.

## IBAN

`PUT /api/payouts/method` `{"holder": "Marc Ribas", "iban": "ES91 2100 0418 4502 0005 1332"}`

The IBAN is checked like a bank would check it:

- the format (country letters, 2 check digits, then letters and digits);
- the length for the country (`payouts_service.IBAN_LENGTHS`: ES 24, IT 27, FR 27, DE 22…);
- the ISO 13616 **mod-97** check digits.

A made-up IBAN with correct check digits passes, so no real account is needed. Example IBANs
for tests: `ES91 2100 0418 4502 0005 1332`, `IT60 X054 2811 1010 0000 0123 456`,
`DE89 3704 0044 0532 0130 00`.

- A valid IBAN is `verified` at once. A real bank would send a micro-payment.
- An invalid one is refused with 422 `{"field": "iban" | "holder", "reason": "format" | "country" | "length" | "checksum" | "invalid"}`,
  and the app shows its own translated message.
- The IBAN is stored whole but always returned masked: `ES91 **** **** **** **** 1332`.

`DELETE /api/payouts/method` removes it.

## Balance

`GET /api/payouts` returns `available_cents`, `pending_cents`, `withdrawn_cents`, the masked
`method` and the past `payouts`.

The seller earns the **item price** of their paid sales. The shipping goes to the carrier.

| A sale is… | when |
|---|---|
| pending | paid, not delivered yet |
| available | delivered (tracking `delivered`) or, for local pickup, handed over (`POST /api/marketplace/sales/{id}/handed-over`) |

`POST /api/payouts/withdraw` sends the whole available balance (at least 1 €) to the
verified IBAN. It is recorded as `paid` at once.

## Storage

- `payout_methods/{uid}` and `payouts/{id}`, written only by the backend.
- Tests: `tests/test_payouts.py`.

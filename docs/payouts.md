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
- **The holder must be the account's own name** (`name_match.py`), so whoever gets into
  someone else's account cannot put their own IBAN there. The name of the account is the one
  in the token (Google) or in the Profile screen. Like a bank's *Verification of Payee*, the
  answer is one of three:

  | Result | Examples for the account "Marc Ribas" | Answer |
  |---|---|---|
  | match | `Marc Ribas`, `marc ribas`, `Ribas Marc`, `Màrc Ribas`, `Marc Ribas Puig` (a second surname) | saved, `name_check: "match"` |
  | close match | `Marc Ribes`, `Mark Ribas` (a typo), `M Ribas` (an initial), `Marc` | 422 `{"reason": "close_match", "account_name": "Marc Ribas"}`: the app offers the account name |
  | no match | `Laia Puig`, `Pere Ribas`, `Marc Vidal` | 422 `{"reason": "name_mismatch"}` |

  Accents, case, word order and joining words (`de`, `del`, `di`, `van`…) do not count. An
  account without a name answers `account_name_missing`; with a first name only,
  `account_name_incomplete`: set name and surname in the Profile screen first.
- The check is repeated at every withdrawal: if the account name changed and no longer matches
  the holder, `withdraw` answers 409 `{"field": "holder", "reason": "name_changed"}` and the
  IBAN must be added again.
- A real bank compares the name with the one it has for that IBAN; in test mode there is no
  bank, so the account name is the reference.
- An invalid one is refused with 422 `{"field": "iban" | "holder", "reason": "format" | "country" | "length" | "checksum" | "invalid" | ...}`,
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
| available | delivered (tracking `delivered`; at a pickup point or locker only once the buyer collected it with the code) or, for local pickup, handed over with the buyer's code (`POST /api/marketplace/sales/{id}/handed-over`) |

`POST /api/payouts/withdraw` sends the whole available balance (at least 1 €) to the
verified IBAN. It is recorded as `paid` at once.

## Storage

- `payout_methods/{uid}` and `payouts/{id}`, written only by the backend.
- Tests: `tests/test_payouts.py`.

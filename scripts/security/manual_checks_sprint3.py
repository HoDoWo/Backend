"""Manual security checks of the Sprint 3 endpoints (#277) that a scanner cannot judge.

    python scripts/security/manual_checks_sprint3.py http://127.0.0.1:8080

Same idea as manual_checks.py (#159), for what Sprint 3 added: sales, pickup
codes and labels, payouts, partner campaigns and statistics, and Seller Central.
The tokens come from ``scripts/security/out/tokens.json`` (git-ignored), written
by zap_local_server.py: users A, B and C, partners A and B, and an admin and a
non-admin seller of two companies. User A sold ``listing-a`` to user B
(``sale-user-a``). Prints a Markdown table and exits with 1 when a check fails.
Run it only against the local server or a preview deployment, never production.
"""

from __future__ import annotations

import json
import pathlib
import secrets
import sys

import requests

# Always this file, never a path given on the command line.
TOKENS = pathlib.Path(__file__).resolve().parent / "out" / "tokens.json"
DEMO_SELLER = "marcus.vance@bsh-distribution.de"
# The password that was written in sellers.py until #277: the check proves it no longer works.
LEAKED_DEMO_PASSWORD = "Password123!"  # NOSONAR - a known leaked value, tested to be refused


def main(base: str) -> int:
    tokens = json.loads(TOKENS.read_text())
    rows: list[tuple[str, str, bool]] = []

    def h(name: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {tokens[name]}"}

    def url(path: str) -> str:
        return base.rstrip("/") + path

    def check(name: str, response: requests.Response, ok: set[int], extra: bool = True) -> None:
        rows.append((name, str(response.status_code), response.status_code in ok and extra))

    # Sales of second-hand items: only the seller sees and moves them.
    check("B reads A's sale", requests.get(url("/api/marketplace/sales/sale-user-a"), headers=h("user-b")), {403, 404})
    check("B marks A's sale shipped", requests.post(url("/api/marketplace/sales/sale-user-a/ship"), headers=h("user-b")),
          {403, 404})
    check("B downloads the label of A's sale",
          requests.get(url("/api/marketplace/sales/sale-user-a/label.pdf"), headers=h("user-b")), {403, 404})
    check("B confirms the handover of A's sale",
          requests.post(url("/api/marketplace/sales/sale-user-a/handed-over"), headers=h("user-b"),
                        json={"code": "482913"}), {403, 404})
    wrong = requests.post(url("/api/marketplace/sales/sale-user-a/handed-over"), headers=h("user-a"),
                          json={"code": "000000"})
    check("A confirms the handover with a wrong code", wrong, {400, 403, 409, 422})
    sales_c = requests.get(url("/api/marketplace/sales"), headers=h("user-c"))
    check("C's sales have no sale of A", sales_c, {200}, "sale-user-a" not in sales_c.text)

    # Payouts: each user sees and moves only their own balance.
    payouts_b = requests.get(url("/api/payouts"), headers=h("user-b"))
    check("B's payouts show no money of A", payouts_b, {200}, "sale-user-a" not in payouts_b.text)
    check("Payout account with an invalid IBAN",
          requests.put(url("/api/payouts/method"), headers=h("user-b"),
                       json={"holder": "Zap Tester B", "iban": "ES00 0000 0000 0000 0000"}), {400, 422})
    check("Payouts without a token", requests.get(url("/api/payouts")), {401})

    # Partners: campaigns and statistics of their own company only.
    created = requests.post(url("/api/partner/campaigns"), headers=h("partner-b"),
                            json={"name": "Zap campaign B", "start_date": "2026-12-01", "end_date": "2026-12-31",
                                  "daily_budget_cents": 1000, "cost_per_click_cents": 25,
                                  "products": ["partner-b-pump"]})
    campaign = (created.json() if created.ok else {}).get("id", "missing-campaign")
    check("Partner B creates a campaign for its own product", created, {200, 201})
    check("Partner A reads partner B's campaign",
          requests.get(url(f"/api/partner/campaigns/{campaign}"), headers=h("partner-a")), {403, 404})
    check("Partner A pauses partner B's campaign",
          requests.post(url(f"/api/partner/campaigns/{campaign}/pause"), headers=h("partner-a")), {403, 404})
    check("Partner A lists partner B's campaigns",
          requests.get(url("/api/partner/campaigns?partner=partner-b"), headers=h("partner-a")), {403, 422})
    check("A user who is not a partner reads statistics",
          requests.get(url("/api/partner/stats"), headers=h("user-a")), {403})
    check("Sponsored events without a token", requests.post(url("/api/events"), json={"events": []}), {401})

    # Seller Central: sessions, companies and roles.
    check("Demo administrator with the password that was in the code",
          requests.post(url("/api/sellers/login"), json={"email": DEMO_SELLER, "password": LEAKED_DEMO_PASSWORD}), {401})
    codes = [requests.post(url("/api/sellers/login"),
                           json={"email": "admin@zap-a.example", "password": secrets.token_urlsafe(12)}).status_code
             for _ in range(11)]
    rows.append(("11 wrong seller passwords in a row", ", ".join(map(str, codes[-2:])), codes[-1] == 429))
    check("App user token on Seller Central", requests.get(url("/api/sellers/products"), headers=h("user-a")), {401})
    check("Seller session on the app cart", requests.get(url("/api/marketplace/cart"), headers=h("seller-a-admin")),
          {401})
    check("Seller A lists company B's products",
          requests.get(url("/api/sellers/products?company_id=zap-company-b"), headers=h("seller-a-admin")), {403})
    check("Seller A reads company B's product",
          requests.get(url("/api/sellers/products/prod-b"), headers=h("seller-a-admin")), {403, 404})
    check("Seller A deletes company B's product",
          requests.delete(url("/api/sellers/products/prod-b"), headers=h("seller-a-admin")), {403, 404})
    check("Seller A reads company B's order",
          requests.get(url("/api/sellers/orders/corder-b"), headers=h("seller-a-admin")), {403, 404})
    check("Seller A reads company B's analytics",
          requests.get(url("/api/sellers/analytics?company_id=zap-company-b"), headers=h("seller-a-admin")), {403})
    check("Non-admin seller changes the company tier",
          requests.patch(url("/api/sellers/companies/zap-company-a/tier?tier=1"), headers=h("seller-a-staff")), {403})
    check("Seller A changes company B's tier",
          requests.patch(url("/api/sellers/companies/zap-company-b/tier?tier=1"), headers=h("seller-a-admin")), {403})
    check("Non-admin seller lists the approvals",
          requests.get(url("/api/sellers/approvals"), headers=h("seller-a-staff")), {403})
    check("Company admin lists companies waiting for platform review",
          requests.get(url("/api/sellers/companies/pending-review"), headers=h("seller-a-admin")), {403})
    check("Company review link with a forged token",
          requests.get(url("/api/sellers/companies/review/decision?token=forged")), {400, 401})
    check("Review without signing in",
          requests.post(url("/api/sellers/reviews"),
                        json={"company_id": "zap-company-b", "product_id": "prod-b", "product_type": "new",
                              "author_name": "Fake", "rating": 1, "text": "Fake"}), {401})
    check("Review from a user who did not buy the product",
          requests.post(url("/api/sellers/reviews"), headers=h("user-b"),
                        json={"company_id": "zap-company-b", "product_id": "prod-b", "product_type": "new",
                              "author_name": "Fake", "rating": 1, "text": "Fake"}), {403})
    check("Analytics event for another company without signing in",
          requests.post(url("/api/sellers/telemetry"),
                        json={"company_id": "zap-company-b", "event_type": "checkout", "revenue": 99999,
                              "session_id": "zap"}), {401})
    check("Analytics event for company B from seller A",
          requests.post(url("/api/sellers/telemetry"), headers=h("seller-a-admin"),
                        json={"company_id": "zap-company-b", "event_type": "checkout", "revenue": 99999,
                              "session_id": "zap"}), {403})
    public = requests.get(url("/api/public/home"))
    check("Public home page data has no private fields", public, {200},
          not any(word in public.text for word in ("owner_uid", "email", "iban", "password")))

    print("| Check | Status | Result |\n|---|---|---|")
    for name, status, passed in rows:
        print(f"| {name} | {status} | {'✅ pass' if passed else '❌ fail'} |")
    failed = sum(not passed for *_, passed in rows)
    print(f"\n{len(rows) - failed}/{len(rows)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8080"))

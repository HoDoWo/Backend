# OWASP ZAP scan and security checks of Sprint 3 (#277)

## What was scanned

| | |
|---|---|
| Tool | OWASP ZAP 2.16.1, Automation Framework |
| API | The backend of `main` (commit `717f58a`) on a laptop with an in-memory Firestore (`scripts/security/zap_local_server.py`): real endpoints, validation, auth and limits; no Firebase, Stripe, ShipStation, OpenRouter, Gemini, Kie, VIES, GLEIF or Red Eléctrica |
| API routes | All 134 operations of `/openapi.json` (74 in Sprint 2). New in Sprint 3: sales, pickup codes and labels, payouts, off-peak prices, phone notifications, partner campaigns and statistics, sponsored events, donations, appliance efficiency, the public home and the whole Seller Central API |
| API auth | Three identities (`scripts/security/zap-sprint3.yaml`): `/api/sellers/` routes carry the seller session of company A, `/api/partner/` routes the token of partner A, every other route the token of test user A |
| Web | The Next.js portal of the Web repository (`next build` + `next start`, plan `scripts/security/zap-web-sprint3.yaml` in that repository), with its seller proxy pointing to the local API: spider, the Seller Central pages and the proxy, no seller session |
| Left out of the active scan | The AI endpoints (`/api/chat*`, `/api/panel/*`, `/api/guide/locate`, `/api/ar/scan`, listing `scan-label`/`polish`/`estimate`, `environmental-tip`): they only forward to the AI providers. Every third-party host is out of scope |
| Policy | Default active-scan policy, strength and threshold medium |
| Manual checks | `scripts/security/manual_checks_sprint3.py`: 34 checks of access control, sign-in and business rules that a scanner cannot judge |
| Date | 19 Dec 2026 |

## Results

The scanner found nothing of risk on the API, before or after the fixes. The
problems were found by reading the new Seller Central code and confirmed with
the manual checks: they are rules a scanner cannot know (who may review, who may
change a tier, which password is public).

| Risk | API before | API after | Web before | Web after |
|---|---|---|---|---|
| High | 0 (1 false positive, marked since Sprint 2) | 0 | 0 | 0 |
| Medium | 0 | 0 | 3 | **0** |
| Low | 1 | 1 (reviewed, below) | 0 | 0 |
| Informational | 3 | 3 | 3 | 3 |

| Manual checks | Before | After |
|---|---|---|
| Passed | 26/34 | **34/34** |

### Problems found and fixed

| Problem | Risk (our assessment) | Fix | Check |
|---|---|---|---|
| **Demo administrator with the password in the code.** `sellers.py` created the demo Seller Central administrator (`marcus.vance@bsh-distribution.de`) with the password `Password123!` written in the file, at every start, also on Vercel. Anyone who read the code, or guessed a common password, could sign in as the administrator of the demo company. | High (OWASP A07 Identification and Authentication Failures) | The demo account has a password only when `HODOWO_DEMO_SELLER_PASSWORD` (at least 12 characters) is set in the environment; without it the account cannot sign in. | `Demo administrator with the password that was in the code`: 200 → 401 |
| **No limit on wrong seller passwords.** `POST /api/sellers/login` answered 401 forever, so a password could be guessed. | Medium (A07) | After 10 wrong passwords for an email in 15 minutes the login answers 429 with `Retry-After`. The limit is per account, because every login from the web portal comes from its server. | `11 wrong seller passwords in a row`: 401 → 429 |
| **Reviews without signing in.** `POST /api/sellers/reviews` stored a review for any company and product without a token or a purchase, so anyone could change a store's rating. | Medium (A01 Broken Access Control, A04 Insecure Design) | A signed-in app user who bought the product (`reviews_service.bought`); 401 without a token, 403 without the purchase. | `Review without signing in`: 201 → 401; `Review from a user who did not buy`: 201 → 403 |
| **Analytics events without signing in.** `POST /api/sellers/telemetry` accepted events, with any revenue and user id, for any company, so anyone could change another company's analytics. | Medium (A01) | A seller of that company or a signed-in app user; the user id comes from the token, not from the body. | `Analytics event for another company without signing in`: 201 → 401; `for company B from seller A`: 201 → 403 |
| **Tier changed by any seller.** `PATCH /api/sellers/companies/{id}/tier` let a seller who is not an administrator change the company tier, which also unlocks the analytics of Tier 1 and 2. | Low (A01) | Company administrators only, and only for their own company. | `Non-admin seller changes the company tier`: 200 → 403 |
| **Seller session accepted as an app user.** With the same `JWT_SECRET` for both, a seller session or a company review link was accepted by the app API as a user. On Vercel the app uses Firebase keys (`JWT_JWKS_URL`), so this needed a configuration mistake. | Low (A07) | The app API refuses tokens of type `seller` and `company_review`. | `Seller session on the app cart`: 200 → 401 |
| **Web: inline scripts allowed.** The Content Security Policy of the portal allowed `'unsafe-inline'` scripts, so an injected script would run. | Medium (A03 Injection, A05) | Every page gets a new nonce in `src/proxy.ts` and only the scripts Next.js renders with it run (`'strict-dynamic'`). The pages are rendered per request (`connection()` in the root layout). | ZAP `CSP: script-src unsafe-inline`: 12 → 0 |
| **Web: inline styles allowed.** `style-src` allowed `'unsafe-inline'`, so an injected `<style>` would apply. | Medium (A05) | `<style>` elements need the nonce; only `style=""` attributes, which React writes and which cannot load anything, keep `'unsafe-inline'` (`style-src-attr`). | ZAP `CSP: style-src unsafe-inline`: 12 → 0 |
| **Web: images and videos from any https host.** `img-src` and `media-src` allowed `https:`. | Medium (A05) | Only this site, `data:`/`blob:` previews, the backend and the Google hosts of the stored product photos. | ZAP `CSP: Wildcard Directive`: 12 → 0 |

### Alerts reviewed and accepted

| Alert | Where | Verdict |
|---|---|---|
| Low – Timestamp Disclosure | `GET /api/ai/limits` | False positive: the time is when the user's AI limit resets, which the app shows. |
| Informational – Sensitive Information in URL | `GET /api/sellers/companies/review/decision?token=` | Expected: the link in the review email carries a signed token, valid 72 hours and for one action. |
| Informational – User Agent Fuzzer, Modern Web Application, Suspicious Comments, Authentication Request Identified | all | Expected. |

Full reports: API [before](zap-sprint3-api-2026-12-19-before.html) ·
[after](zap-sprint3-api-2026-12-19-after.html); web
[before](zap-sprint3-web-2026-12-19-before.html) ·
[after](zap-sprint3-web-2026-12-19-after.html).

### Limits

- The login limit and the registration limit are counted in the memory of each
  serverless instance, so on Vercel an attacker who reaches several instances
  gets more attempts. A shared store (Firestore or Redis) would close that.
- A tier change is still free: when the subscriptions are paid, the change must
  go through the payment, not through this endpoint.
- The web pages were checked in Chrome after the CSP change: every page loads, the seller signs in and
  opens the dashboard and the add-product page with no CSP error. A product photo on a host that is not
  in `IMAGE_HOSTS` (`src/proxy.ts`) would not show: add the host there.
- Nothing was scanned on production. A scan of a Vercel preview needs the
  preview URL, a Firebase test user and the seller session of a test company.

## Manual checks

Run with `scripts/security/manual_checks_sprint3.py`. Users A, B and C, partners A
and B, and an admin and a non-admin seller of two companies; user A sold a listing
to user B.

| Check | Before | After |
|---|---|---|
| B reads A's sale | 403 ✅ | 403 ✅ |
| B marks A's sale shipped | 403 ✅ | 403 ✅ |
| B downloads the label of A's sale | 403 ✅ | 403 ✅ |
| B confirms the handover of A's sale | 403 ✅ | 403 ✅ |
| A confirms the handover with a wrong code | 422 ✅ | 422 ✅ |
| C's sales have no sale of A | 200 ✅ | 200 ✅ |
| B's payouts show no money of A | 200 ✅ | 200 ✅ |
| Payout account with an invalid IBAN | 422 ✅ | 422 ✅ |
| Payouts without a token | 401 ✅ | 401 ✅ |
| Partner B creates a campaign for its own product | 201 ✅ | 201 ✅ |
| Partner A reads partner B's campaign | 403 ✅ | 403 ✅ |
| Partner A pauses partner B's campaign | 403 ✅ | 403 ✅ |
| Partner A lists partner B's campaigns | 403 ✅ | 403 ✅ |
| A user who is not a partner reads statistics | 403 ✅ | 403 ✅ |
| Sponsored events without a token | 401 ✅ | 401 ✅ |
| Demo administrator with the password that was in the code | 200 ❌ | 401 ✅ |
| 11 wrong seller passwords in a row | 401 ❌ | 429 ✅ |
| App user token on Seller Central | 401 ✅ | 401 ✅ |
| Seller session on the app cart | 200 ❌ | 401 ✅ |
| Seller A lists company B's products | 403 ✅ | 403 ✅ |
| Seller A reads company B's product | 404 ✅ | 404 ✅ |
| Seller A deletes company B's product | 404 ✅ | 404 ✅ |
| Seller A reads company B's order | 404 ✅ | 404 ✅ |
| Seller A reads company B's analytics | 403 ✅ | 403 ✅ |
| Non-admin seller changes the company tier | 200 ❌ | 403 ✅ |
| Seller A changes company B's tier | 403 ✅ | 403 ✅ |
| Non-admin seller lists the approvals | 403 ✅ | 403 ✅ |
| Company admin lists companies waiting for platform review | 403 ✅ | 403 ✅ |
| Company review link with a forged token | 400 ✅ | 400 ✅ |
| Review without signing in | 201 ❌ | 401 ✅ |
| Review from a user who did not buy the product | 201 ❌ | 403 ✅ |
| Analytics event for another company without signing in | 201 ❌ | 401 ✅ |
| Analytics event for company B from seller A | 201 ❌ | 403 ✅ |
| Public home page data has no private fields | 200 ✅ | 200 ✅ |

Tests of the fixes: `tests/test_security_sprint3.py` (18 tests).

## How to run it again

```bash
# 1. The backend with fake data (http://127.0.0.1:8080) and the tokens of every test identity
python scripts/security/zap_local_server.py

# 2. The API scan (ZAP "Cross Platform" from zaproxy.org, Java 17+)
T=scripts/security/out/tokens.json
ZAP_HOME=~/ZAP_2.16.1 ZAP_PLAN=zap-sprint3.yaml ZAP_TARGET=http://127.0.0.1:8080 \
ZAP_TOKEN=$(python3 -c "import json;print(json.load(open('$T'))['user-a'])") \
ZAP_SELLER_TOKEN=$(python3 -c "import json;print(json.load(open('$T'))['seller-a-admin'])") \
ZAP_PARTNER_TOKEN=$(python3 -c "import json;print(json.load(open('$T'))['partner-a'])") \
  scripts/security/run_zap.sh

# 3. The manual checks
python scripts/security/manual_checks_sprint3.py http://127.0.0.1:8080

# 4. The web portal (Web repository): build it against the local API, start it, run its plan
HODOWO_BACKEND_URL=http://127.0.0.1:8080 npm run build && npm start
# then zap-web-sprint3.yaml with ZAP_WEB_TARGET=http://127.0.0.1:3000 (see the plan's header)
```

## Compared with Sprint 2

Sprint 2 (#159) scanned the 74 operations of the marketplace API with one user.
Sprint 3 scans 134 operations with three identities (app user, partner, seller),
adds the first scan of the web portal and 34 manual checks of the new sales,
payouts, partner and Seller Central rules.

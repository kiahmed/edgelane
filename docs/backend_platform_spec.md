# Backend platform — spec (shared by Matrix, Simmer and Torque)

**The shared FastAPI backend's cross-product pieces**: sign-in and gating, the
`POST /contact` ticket endpoint, and the history of the Tradier data integration.
Product specs: **`docs/matrix_spec.md`**, **`docs/torque_spec.md`**,
`docs/simmer_path_a_spec.md` / `docs/simmer_path_b_spec.md`. Anything for the
separate facades-portal repo is in a `docs/shared_*` file.

| Part | What | Status |
|---|---|---|
| I | Auth & gating — backend contract | **BUILT** |
| II | Contact / support tickets — backend contract | **BUILT** |
| III | Tradier integration — proposal, design, implementation plan | **HISTORY** — executed; Tradier is the sole data provider, Atlas retired ~May 2026 |

Section numbers inside each Part are the original ones.

Merged 2026-12-20 from: `auth.md`, `contact_tickets.md`, `tradier_integration_proposal.md`,
`tradier_design.md`, `tradier_implementation.md` (removed; history in git).

---

## Part I — Auth & gating — backend contract

Multi-user, public-facing. **Frontend (Vercel) does signup/login against Supabase
directly; the backend only verifies the JWT it attaches.** This doc is the
contract the UI session builds against.

### Tiers

| Tier | Who | How the backend authorizes | What they get |
|---|---|---|---|
| **Teaser** | anonymous | `X-EdgeLane-Session: <anon token>` (minted after Turnstile) | `/snapshot/*` **redacted** — spot + bias (walls) only; `strategies`/`engine_pick` stripped, `teaser:true`, `locked:[...]` |
| **Product** | signed-up user | `Authorization: Bearer <supabase JWT>` | full snapshot, picks, scoring, all strategies, Lookup, orders |
| **Admin** | ops/curl | `X-Admin-Token: <ADMIN_API_TOKEN>` | full (server secret, never in a browser) |

`AUTH_ENABLED=false` (dev/tests) → all gates open, no rate limit. `true` (prod) → enforced.

### Endpoints

- `POST /session/anon` — body `{ "turnstile_token": "<cf-turnstile-response>" }`.
  Verifies Turnstile with Cloudflare, returns `{ session_token, expires_in, sid }`.
  Send `session_token` back as the `X-EdgeLane-Session` header on teaser calls.
  (Dev skips Turnstile but still issues a token, so the FE flow is identical.)
- `GET /snapshot/{symbol}` / `GET /snapshot` — `require_teaser_session`: full for
  user/admin/dev, redacted teaser for a valid anon session, else 401.
- `POST /orders/preview` · `POST /orders/submit` — `get_current_user` (401 if
  unauthenticated). Uses the user's OWN broker token from `broker_configs` when
  present; otherwise falls back to the system token (dev/admin/operator).
- `POST /broker/test` — body `{ "id": "<broker_configs.id>" | null }`,
  `get_current_user` (signed-in user only). Decrypts that connection's token
  server-side and probes Tradier `/v1/user/profile`; returns
  `{ ok, env, account_id }` — never the token. (The browser can't read the
  token back, so connection validation lives here, not client-side.)

### Frontend flow (UI session)

1. On load: render a Cloudflare Turnstile widget → `POST /session/anon` → store
   `session_token`; send it as `X-EdgeLane-Session` on teaser fetches.
2. Show the 3 teaser chips (spot/bias/walls); blur everything below + the Lookup
   tab behind a signup/signin modal (Supabase Auth).
3. After login: send `Authorization: Bearer <supabase access_token>` on all
   calls; drop the anon header. Full data unlocks.
4. Broker-config form → writes the user's Tradier token/account to
   `broker_configs` (RLS: own rows only) so their orders use their own account.

### Config keys (`edgelane_market.config`) — backend (server secrets)

`AUTH_ENABLED`, `SUPABASE_URL`, `SUPABASE_JWT_SECRET` (legacy HS256 only),
`SUPABASE_SERVICE_KEY`, `TURNSTILE_SECRET`, `ANON_SESSION_SECRET`,
`ANON_SESSION_TTL_SEC`, `ADMIN_API_TOKEN`, `RATE_LIMIT_PER_MIN`,
`RATE_LIMIT_WINDOW_SEC`. See `edgelane_market.config.example`.

### Frontend (browser-safe) keys — `dist/edgelane.config.js`

The deployed market UI (`market/ui/index.html`) reads three public globals,
baked by `deploy.sh` from `EDGELANE_*` env vars (browser-safe by design — the
anon key is RLS-gated, the Turnstile site key is public):

- `window.__EDGELANE_SUPABASE_URL__`
- `window.__EDGELANE_SUPABASE_ANON_KEY__`
- `window.__EDGELANE_TURNSTILE_SITE_KEY__`

(plus `window.__EDGELANE_API_BASE__`). See `market/ui/edgelane.config.example.js`.
**If the Supabase values are absent the UI runs in DEV-BYPASS** — gate disabled,
full dashboard open, no login (mirrors `AUTH_ENABLED=false`). Never put
SERVICE_KEY / TURNSTILE_SECRET / JWT_SECRET in this file.

### UI (built)

`market/ui/index.html` ships the gate: the top-3 teaser chips stay crisp while
everything `[data-gated]` is blurred behind a signup/signin card (Supabase Auth +
Turnstile). After login the profile panel (top-right) manages **per-user broker
connections** (written to `broker_configs` via the anon key under RLS — add /
edit / test / set-default / remove) and **notification toggles** (`user_settings`,
migration `0003`). All signed-up users currently get full access — subscription
gating comes later.

**Per-tab sessions:** the Supabase client persists the session in `sessionStorage`
(not the default `localStorage`), keyed `edgelane-auth-<project-ref>`. So two
different users in two tabs of the same origin never clobber each other's token;
**duplicating** a signed-in tab carries the session (browsers copy sessionStorage)
→ auto-signed-in; a brand-new tab starts signed-out. Local (`localhost`) vs prod
(deployed domain) are already isolated — different origins, separate storage.

**Cross-tab sign-out:** because sessionStorage is per-tab, Supabase's
localStorage-based multi-tab sync doesn't fire, so signing out broadcasts over a
`BroadcastChannel` (`edgelane-auth-bc-<ref>`) **scoped to the user id** — the
signed-in user's other tabs (duplicates) follow it out, but a *different* user
signed in elsewhere on the same origin is unaffected.

### Supabase

Project **edgelane** (ref `wfezpfswpywsmbnjrbri`, org Solution Jet) — not shared
with RelativeQs. Migrations live in `supabase/migrations/*.sql` and are applied
idempotently with **`make db-push`** (`make db-push-dry` to preview). A full
`make deploy-prod` runs the push automatically first (`--skip-db` to opt out);
`deploy-be`/`deploy-market_matrix` never touch the DB. Needs `SUPABASE_PROJECT_REF` +
`SUPABASE_ACCESS_TOKEN` in `deploy/.env`.

#### Broker token encryption at rest (migration `0004`)

`broker_configs.tradier_token` is **encrypted at rest** and **write-only from
the browser**:

- A symmetric key lives in **Supabase Vault** (`edgelane_broker_key`, encrypted
  by the project root key — not stored beside the data).
- A `BEFORE INSERT/UPDATE` trigger (`broker_configs_encrypt_token`) encrypts any
  incoming plaintext into `tradier_token_enc` (bytea, pgcrypto), records
  `token_last4`, and **NULLs the plaintext column**. The browser write path is
  unchanged — it still sends `tradier_token`; the trigger swallows it.
- The backend decrypts only via the `service_role`-only `SECURITY DEFINER` RPC
  `public.get_broker_secret(p_user_id[, p_id])` (`supabase_admin.get_broker_config`).
  `anon`/`authenticated` are **revoked** from it.
- The browser never reads the token back: it shows `token_last4`, edits are
  "leave blank to keep," and validation goes through `POST /broker/test`.

#### Per-user Webull (migration `0006`)

Webull is supported alongside Tradier — each user connects their OWN Webull
OpenAPI app. Webull auth is an **`app_key` + `app_secret`** pair (+ region/env),
not a bearer token; we never ship app keys. Same at-rest pattern as Tradier:
browser writes plaintext, trigger encrypts (`webull_app_key_enc` /
`webull_app_secret_enc`), nulls plaintext, stores `webull_app_key_last4`.

**UI form (built in `market/ui/index.html`):** the broker dropdown offers
Tradier **and Webull**; selecting a broker swaps the field set, and the Webull
fields show the trade-authorization warning inline. Submitting writes a
`broker_configs` row (anon key, RLS own-row); the "Test" button calls
`POST /broker/test` which branches on `broker` server-side. The row columns:
- `broker = 'webull'`
- `webull_app_key`, `webull_app_secret` (plaintext in; encrypted at rest by the trigger)
- `webull_region` (default `'us'`), `webull_env` (`'production'` | `'uat'` for paper)
- `webull_account_id` (optional — backend auto-resolves the first account if blank)

Display the saved connection with `webull_app_key_last4` (never the secret).
Editing: leave the key/secret blank to keep the stored values.

`POST /broker/test` branches on `broker`: for Webull it validates by listing the
user's accounts via the signed SDK (returns `{ok, broker:'webull', account_id,
hint}`). The Webull response always carries a short `hint` —
*"Webull production requires the account owner to authorize the app for trading
before its token activates."* — **show this during Webull setup and on a failed
test** (the form already renders `hint` inline). A not-yet-authorized app makes
the SDK's token poll hang; the backend caps that at 20s and returns this hint as
the error instead of blocking ~5 min.
Orders (`/orders/preview` · `/orders/submit`) branch too — the user's `broker`
selects the Tradier or Webull path automatically; the Webull path maps the same
candidate to a `preview_option`/`place_option` payload.

**Live-validated** against Webull's UAT API (2026-06-20, using Webull's public
demo sandbox keys — we have no Webull account of our own yet): connection +
account list, and `preview_option` for SINGLE, VERTICAL (bull_put), and
IRON_CONDOR all return clean estimates through our builder. Other mappings
(butterfly) follow the same shape but weren't individually previewed; production
uses each user's own creds via the UI form, and every order previews before submit.

### Abuse / DDoS

Real shield = Cloudflare edge (WAF + rate-limit rules + Turnstile) in front of
the tunnel; the home-PC origin can't absorb a flood alone. App-level
per-session token-bucket (`ratelimit.py`) is fairness only, keyed on bearer/anon
token, falling back to `CF-Connecting-IP`.

---

## Part II — Contact / support tickets — backend contract

`POST /contact` is **shared by every Facades product**. Two front-ends submit to it
today — Matrix (`market/ui/index.html`, the `#contactModal` dialog) and Simmer
(`simmer/ui/src/lib/components/ContactModal.svelte`) — and each tags itself with a
`product` field so an operator can tell the tickets apart. Torque has no contact
surface yet but is already in the backend's allowlist.

> **Status: implemented.** `POST /contact` lives in
> `market/backend/app/routes/contact.py`. It validates → stores any attachment in
> the private `contact-attachments` Storage bucket → inserts a row into
> `public.contact_tickets` (migration `0008`) via the service_role key → emails
> `SUPPORT_EMAIL` (`app/emailer.py`). The email is **best-effort**: the saved
> ticket is the source of truth, so a send failure still returns 2xx.
>
> **Email transport is pluggable** (`EMAIL_PROVIDER=auto|smtp|brevo`): SMTP when
> `SMTP_HOST` is set (any relay — stdlib `smtplib`, no deps), otherwise **Brevo**'s
> v3 HTTP API. Production runs Brevo, using the same key and authenticated sending
> domain as facades-portal so both products send as the one Facades sender.
> Config keys in `edgelane_market.config`: `SUPPORT_EMAIL`, `CONTACT_FROM_EMAIL`,
> `CONTACT_ATTACHMENT_MAX_BYTES`, `CONTACT_BUCKET`, `EMAIL_PROVIDER`, SMTP:
> `SMTP_HOST/PORT/USER/PASSWORD/STARTTLS/USE_SSL`, or `BREVO_API_KEY`.
>
> Note the two different Brevo credentials: `BREVO_API_KEY` is the **v3 API key**
> (`xkeysib-…`); Brevo's SMTP relay (`smtp-relay.brevo.com:587`) instead wants an
> **SMTP key** (`xsmtpsib-…`) in `SMTP_PASSWORD`. Resend was removed 2026-08.
>
> **Why backend-side, not a Supabase trigger:** the backend already holds the
> uploaded file bytes (so it can attach them directly); a DB-webhook→Edge-Function
> would only get the row JSON and have to re-fetch from Storage, across a separate
> Deno deploy — and Supabase has no native "send email" anyway (its mailer is
> auth-only). One codebase, attachment in hand, synchronous status.

### Endpoint

```
POST {API_BASE}/contact
Content-Type: multipart/form-data
```

Auth header is attached via `_authHeaders()`:
- signed-in user → `Authorization: Bearer <supabase JWT>`
- teaser/anon    → `X-EdgeLane-Session: <anon token>`
- (dev-bypass    → no auth header)

Accept the request whether or not it's authenticated (the form is reachable from
the gated teaser too). If a JWT is present, capture the `sub` (user id) on the row.

### Form fields

| field        | type   | required | notes                                  |
|--------------|--------|----------|----------------------------------------|
| `name`       | text   | yes      | ≤120 chars                             |
| `email`      | text   | yes      | validated client-side, re-validate     |
| `message`    | text   | yes      | ≤5000 chars                            |
| `product`    | text   | no*      | `matrix` \| `simmer` \| `torque`; see below |
| `attachment` | file   | no       | **≤5 MB** (enforced client-side; enforce server-side too) |

\* Not *required*, deliberately — a support ticket must never be rejected over a
metadata field the user never filled in. It is normalised in
`_normalise_product()`: trimmed and lower-cased, matched against the `_PRODUCTS`
allowlist, and **anything unrecognised or absent becomes `unknown`** (a genuinely
wrong value also logs a warning; a plain omission does not, since that is just an
older client). Every caller should send it — a front-end that doesn't gets its
tickets filed as `unknown` rather than mis-attributed to another product.

Validation lives in the route, not as a DB `CHECK`, so adding a fourth product is
a one-line code change rather than a migration.

The value lands in `contact_tickets.product` (migration `0012`) and in the support
email, both in the body and appended to the subject:

```
[EdgeLane contact · Simmer] Jane Doe
```

The `[EdgeLane contact` prefix is kept verbatim on purpose — any existing
support-inbox filter matching it keeps working; the product is appended, not
swapped in.

### Behavior

- Insert a row into a `contact_tickets` table (suggested cols: `id`, `user_id nullable`,
  `name`, `email`, `message`, `attachment_path nullable`, `attachment_name`,
  `attachment_size`, `created_at`, `status default 'open'`).
- Store the attachment in Supabase Storage (private bucket) or DB blob; keep the
  path/name/size on the row.
- Enforce the 5 MB cap and a sane MIME allowlist (client sends
  `image/*,.pdf,.txt,.csv,.log,.json,.zip`).
- Rate-limit by IP / session to prevent abuse (reuse the Turnstile/anon-session
  gating already in front of `/session/anon`).

### Responses the frontend understands

- **2xx** → success ("Thanks — your ticket was submitted."), form resets, dialog closes.
  Body: `{"ok": true, "ticket_id": "<uuid>"}`.
- **non-2xx** → frontend shows `json.detail` or `json.error` if present, else
  `Submission failed (HTTP <status>)`. Return a JSON body with `detail` on errors.

### Frontend wiring notes (as built)

The endpoint is **live** — the UI can call it directly, no further backend work.

- **Don't set `Content-Type` manually.** Build a `FormData` and pass it as the
  fetch `body`; the browser sets `multipart/form-data` + the boundary itself.
  Setting it by hand breaks multipart parsing.
- **Server-enforced limits** (mirror client-side for nice UX, but the server is
  the source of truth): `name` ≤120, `message` ≤5000, attachment ≤5 MB.
- **Attachment extension allowlist** (server rejects anything else with 415):
  `.png .jpg .jpeg .gif .webp .bmp .svg .pdf .txt .csv .log .json .zip`.
- **Error status codes:** 422 (bad/missing field), 413 (attachment too big),
  415 (extension not allowed), 502 (couldn't save). All carry `detail`.
- **CORS:** the calling origin must match `CORS_ALLOW_ORIGINS` /
  `CORS_ALLOW_ORIGIN_REGEX` in `edgelane_market.config`. The deployed Vercel
  origin already matches the `edgelane*.vercel.app` regex; add any custom domain.
- **Auth is optional** — send the usual `_authHeaders()`; a signed-in user's id
  is captured on the ticket, anon/teaser submissions are accepted too.

Example:

```js
const fd = new FormData();
fd.append("name", name);
fd.append("email", email);
fd.append("message", message);
if (file) fd.append("attachment", file);   // optional
const r = await fetch(`${API_BASE}/contact`, {
  method: "POST",
  headers: _authHeaders(),                  // NO Content-Type here
  body: fd,
});
const j = await r.json().catch(() => ({}));
if (r.ok) { /* j.ticket_id */ } else { /* show j.detail */ }
```

---

## Part III-A — Tradier data source: integration proposal (history)

**Status:** Historical proposal — accepted and implemented. EdgeLane originally used Atlas's API (mind-vest.io) as its data backbone; Atlas was fully retired ~May 2026 and Tradier is now the sole data provider. This document is retained for the migration rationale; the Atlas-side details below describe the former system.
**Author:** Research fleet (4 parallel agents) synthesized into this document.

---

### 1. Executive summary

Tradier is a US brokerage that publishes its market-data and trading stack as a REST + WebSocket API. It was a strong technical fit for replacing Atlas (mind-vest.io) as EdgeLane's data backbone, with two structural differences:

1. **Tradier is brokerage-first.** Authentication is tied to a Tradier brokerage account, not a data subscription. Real-time data requires a funded brokerage account; the free sandbox is 15-minute delayed.
2. **Tradier has no dealer-positioning rollups.** Where Atlas exposed `analyze_greek_exposures` with pre-computed `key_levels.call_wall` / `put_wall` and `portfolio_totals.net_gex`, Tradier returns raw chain data only. We would compute GEX/DEX/walls **locally** from the chain we already fetch — the same architectural path I called out as "Path B" earlier in the session.

**Recommendation:** proceed. The migration is mostly a refactor toward a cleaner architecture (raw data in, analytics computed locally) that we'd have wanted anyway for Atlas resilience.

---

### 2. What Tradier brings

| Property | Tradier | Atlas (former) |
|---|---|---|
| Business model | Brokerage; API is a feature of the account | Pure data SaaS |
| Auth | Bearer token (sandbox + production keys) | Bearer token |
| Free tier | Sandbox (15-min delayed) with full feature parity | None — paid subscription required |
| Production data | Real-time consolidated feed (funded account) | Real-time |
| Rate limit | 120/min markets, 60/min sandbox, response headers expose remaining | 200 calls/month on your $30 plan |
| Streaming | HTTP-chunked + WebSocket (`wss://ws.tradier.com/v1/`) | None |
| Greeks (delta, gamma, theta, vega, IV) | In chain endpoint with `greeks=true`; sourced from ORATS, hourly refresh | In chain + analyze_greek_exposures, real-time |
| Open interest | Included on every contract | Included |
| Dealer GEX / walls | **Not provided** — compute locally | `analyze_greek_exposures` + `key_levels` |
| Order placement | Yes (multi-leg supported) | No |
| First-party SDK | OAuth helpers only; community libs exist but unsupported | None |
| Recipes / tutorials | Sidebar exists but is empty; no spread examples | None |
| Token lifetime | 24h via OAuth (partner program); static personal tokens never expire | Static API key |

**Notable wins vs Atlas:**
- No per-call quota anxiety (120/min is generous; cost is account-tier, not per-call)
- WebSocket streaming opens future tile-level live updates
- Multi-leg order placement, positions, balances — replaces a future broker integration we'd have needed anyway
- 15-min delayed sandbox is genuinely free for testing

**Notable concerns:**
- Real-time data gated by funded brokerage account ($-required to switch over)
- No first-party JS SDK — we call REST directly, no change from today
- One-stream-per-user limit will bite if we ever go multi-tab
- Recipes section is empty — no copy-paste examples for credit spreads

---

### 3. Endpoint mapping — Atlas → Tradier

(Historical mapping from the former Atlas calls to their Tradier equivalents.)

| EdgeLane need | Atlas call (former) | Tradier equivalent | Notes |
|---|---|---|---|
| Spot price | `get_stock_quote` | `GET /v1/markets/quotes?symbols=NVDA` | Direct map. Response: `quotes.quote.last`. |
| Options chain for one expiration | `get_options_chain` | `GET /v1/markets/options/chains?symbol=NVDA&expiration=2026-05-23&greeks=true` | Direct map. Per-contract fields: `strike, option_type, bid, ask, last, volume, open_interest, greeks{delta, gamma, theta, vega, bid_iv, mid_iv, ask_iv, smv_vol}`. |
| Expiration list | `Option-Expiration-Dates` | `GET /v1/markets/options/expirations?symbol=NVDA&includeAllRoots=true` | Direct map. Response: `expirations.date[]`. |
| Strikes for an expiration | (we derive from chain) | `GET /v1/markets/options/strikes` | Available if useful, not strictly needed. |
| **Dealer GEX rollup, walls** | `analyze_greek_exposures` | **None — compute locally** | Critical gap. Aggregator built client-side from chain data. |
| Per-expiration GEX | `Greek-Exposure-Single-Expiration` | Compute from per-expiration chain call | Same path as above. |
| Subscription / quota | `get_subscription_status` | Rate-limit headers (`X-Ratelimit-*`) on every response | We'd repurpose the quota pill to show remaining-this-minute. |
| Historical OHLC | (we don't currently use) | `GET /v1/markets/history` | Bonus for future. |
| Time-and-sales | (we don't currently use) | `GET /v1/markets/timesales` | Bonus for future. |
| Streaming quotes | (we don't currently use) | WebSocket `wss://ws.tradier.com/v1/` | Bonus — could enable live spot ticker. |
| User profile (auth verify) | implicit via any call | `GET /v1/user/profile` | Cheap test that the token works. |

**Coverage assessment:** every blocking field EdgeLane consumes today maps to Tradier, **except** the pre-computed dealer GEX rollup. That gap is the only real engineering work.

---

### 4. The dealer-GEX gap — solution sketch

EdgeLane previously consumed from Atlas's `analyze_greek_exposures`:

- `exposures_by_date[date].by_strike[].net_gex` / `net_dex`
- `portfolio_totals.net_gex` / `net_dex`
- `key_levels.call_wall.{strike, gex}`
- `key_levels.put_wall.{strike, gex}`

Tradier's options chain gives us per-contract `gamma`, `delta`, `theta`, `vega`, `open_interest` directly. The aggregation math is standard:

```
dealer_gamma_per_strike(K) = (call_gamma(K) × call_OI(K) − put_gamma(K) × put_OI(K)) × 100 × spot²
dealer_delta_per_strike(K) = (call_delta(K) × call_OI(K) − put_delta(K) × put_OI(K)) × 100 × spot

call_wall = arg max over strikes K>spot of dealer_gamma_per_strike(K)
put_wall  = arg min over strikes K<spot of dealer_gamma_per_strike(K)
net_gex   = Σ dealer_gamma_per_strike(K) for K in chain
```

(The convention is that retail buys options → market makers are short options → MM gamma exposure flips sign by side.)

This computation is fast (~milliseconds for 1,000 contracts), runs entirely client-side, and reuses the chain we already fetch for the optimizer. **Net effect: bias detection became 1 Tradier call (chain) instead of the former 2 Atlas calls (quote + greek_exposures). Heavy symbols like MU stop being a problem entirely** because we never call a slow aggregation endpoint — we just iterate the chain we already have.

**Trade-off:** Atlas's `key_levels` likely used a more sophisticated wall-detection algorithm than naive max-magnitude. Our local version is defensible but may have differed from Atlas's output on edge cases (very flat exposure profiles, dispersed OI). For the symbols we typically trade (liquid index / mega-cap names), the difference should be small.

---

### 5. Architecture — provider abstraction

Single-file JSX deployment means we can't truly split into modules, but we can introduce a clean namespace pattern:

```javascript
// === Data provider abstraction ===
//
// Two providers (atlas, tradier) implement the same interface. Build script
// reads DATA_PROVIDER from config and exposes window.DATA_PROVIDER. Downstream
// code uses `dataProvider.*` instead of provider-specific names.

const atlas = {
  stockQuote(symbol) { ... },
  optionsChain(symbol, expiration) { ... },
  optionExpirations(symbol) { ... },
  greekExposures(symbol, num) { ... },     // → calls analyze_greek_exposures
  subscriptionStatus() { ... },
};

const tradier = {
  stockQuote(symbol) { ... },               // → GET /v1/markets/quotes
  optionsChain(symbol, expiration) { ... }, // → GET /v1/markets/options/chains
  optionExpirations(symbol) { ... },        // → GET /v1/markets/options/expirations
  greekExposures(symbol, num) {             // → fetch N chains in parallel, aggregate locally
    return _computeGreekExposuresFromChains(symbol, num);
  },
  subscriptionStatus() {                    // → uses rate-limit headers from last call
    return _ratelimitFromHeaders;
  },
};

const dataProvider = window.DATA_PROVIDER === 'tradier' ? tradier : atlas;

// Downstream code is provider-agnostic:
const [quote, greeksRaw] = await Promise.all([
  dataProvider.stockQuote(sym),
  dataProvider.greekExposures(sym, 3),
]);
```

Each provider returns the **same shape** to its callers, so `_findGexWall`, `_computeBiasSignals`, `_aggregateExposures` etc. don't change at all. We're swapping the *source* of `exposures_by_date` / `portfolio_totals` / `key_levels`, not the consumers.

#### Python tests

Same pattern — single `data_provider` module with `atlas` and `tradier` namespaces. `tests/utils.py` picks one based on config.

#### Folder layout

```
EdgeLane/
├── spread_optimizer_v4_7_html.jsx       (current; adds tradier namespace)
├── edge_lane_config.config              (adds DATA_PROVIDER + TRADIER_TOKEN)
├── edge_lane.template.html              (adds __TRADIER_TOKEN__, __TRADIER_BASE_URL__, __DATA_PROVIDER__ placeholders)
├── edge_lane_build.sh                   (no structural change, just new placeholders)
├── data_providers/                      NEW — Python provider implementations
│   ├── __init__.py                      Factory: get_provider(name) → Atlas | Tradier
│   ├── atlas.py                         Current atlas_call() refactored here
│   ├── tradier.py                       NEW — Tradier REST client
│   └── gex_local.py                     NEW — local dealer-GEX aggregation
├── tests/
│   ├── utils.py                         (delegates to data_providers/)
│   ├── tradier_smoke.py                 NEW — parallel to atlas_rest_smoke.py
│   └── tradier_chunked_probe.py         NEW — same shape as atlas_chunked_probe.py
└── docs/
    ├── tradier_integration_proposal.md  (this file)
    ├── tradier_design.md                Created after approval
    └── tradier_implementation.md        Created after approval
```

---

### 6. Config wiring

Additions to `edge_lane_config.config.example`:

```bash
# Provider selection
DATA_PROVIDER=tradier

# Tradier — sandbox or production
TRADIER_ACCESS_TOKEN="your-token-here"
TRADIER_BASE_URL="https://api.tradier.com"   # production
# TRADIER_BASE_URL="https://sandbox.tradier.com"   # sandbox
```

Build script (`edge_lane_build.sh`) adds three new placeholder substitutions:
- `__TRADIER_TOKEN__`
- `__TRADIER_BASE_URL__`
- `__DATA_PROVIDER__`

Switching providers is a one-line config edit + rebuild. No code changes per switch.

---

### 7. Risks, unknowns, decisions to make

#### Risks

| Risk | Severity | Mitigation |
|---|---|---|
| Local GEX/wall numbers differ from Atlas's output | Medium | Probe both side-by-side on the same chain; document the deltas; tune local algo to match within tolerance |
| ORATS-sourced greeks lag bid/ask by ~1 hour | Low-Medium | Document this; consider falling back to BS-computed greeks from live IV for intraday-critical use |
| Real-time data requires funded Tradier account | High (cost) | You decide: use sandbox (15-min delayed) for development, decide on funding later |
| Token expiry (24h via OAuth) | Low | Personal tokens (static, never expire) are fine for our use; OAuth flow only needed for multi-user |
| One-stream-per-user limit | Low | Not relevant until we add streaming (Phase 2+) |
| Tradier docs lack recipes for spreads | Low | We have all endpoint specs; minor friction for future extensions |

#### Open questions for you to decide

1. **Sandbox vs production initially?** Sandbox is free + 15-min delayed; production needs a funded brokerage account. I'd start with sandbox to wire the integration, then switch via config when you fund.

2. **Run Atlas + Tradier in parallel (A/B mode) or hard-switch?** Two options:
   - **Hard-switch via config**: simplest. Set `DATA_PROVIDER=tradier`, rebuild, verify, done.
   - **A/B mode**: load both providers, run side-by-side, compare wall/bias outputs cell-by-cell. Costs 2× quota during the comparison window. Useful if you don't fully trust the local GEX math yet.

3. **Should we keep `Atlas` as the fallback provider after Tradier ships?** I'd lean yes for the first month — gives us a known-good reference if Tradier returns surprising bias numbers. After confidence is high, retire the Atlas client entirely.

4. **Streaming quotes — yes/no in Phase 1?** Tradier has WebSocket. We could replace the manual "Reload" button with a live-updating spot ticker. Probably better as Phase 2 — get the REST path stable first.

5. **Token storage in browser.** Same as today's Atlas key — baked into the HTML at build time via the template. We don't store anything client-side beyond what's already there. Confirm this is acceptable for your deployment model (single-user local HTML, not a hosted multi-tenant app).

---

### 8. Phased implementation plan (post-approval)

#### Phase 1 — Foundation (no UI changes visible to user)
- Create `data_providers/` folder; refactor existing `tests/utils.py` Atlas code into `data_providers/atlas.py`
- Build `data_providers/tradier.py` REST client (quotes, options-chain, expirations)
- Build `data_providers/gex_local.py` — local dealer-GEX aggregator with `_computeGreekExposuresFromChains()`
- Add `DATA_PROVIDER` switch to config + template
- Tradier sandbox smoke test (`tests/tradier_smoke.py`) — verify auth, parse quote, parse chain
- Side-by-side probe: `tests/tradier_vs_atlas.py` runs both, diffs wall/bias outputs on a couple symbols
- **Acceptance criteria for Phase 1:** Tradier sandbox quote + chain works; local GEX wall on SPY agrees with Atlas's wall within 1 strike

#### Phase 2 — JSX integration
- Add `tradier` namespace in JSX mirroring `atlas`'s shape
- Add `dataProvider` selector based on `window.DATA_PROVIDER`
- Test rebuild with `DATA_PROVIDER=tradier`, verify bias detection works end-to-end
- Hide Atlas-specific UI elements (quota pill semantics change to "rate limit remaining this minute")
- **Acceptance criteria for Phase 2:** Tickets tab + Lookup tab render correctly with Tradier data on SPY, NVDA, and MU

#### Phase 3 — Cleanup + docs
- Update `operating_manual.md` with Tradier-specific operational notes (already partially done for v4.7.20+ changes)
- Write `tradier_design.md` (architecture decisions) and `tradier_implementation.md` (file-by-file map)
- Decide whether to retain Atlas as fallback or retire it
- Production rollout: fund brokerage account, swap `TRADIER_BASE_URL` to production, retest

#### Phase 4 (optional, future) — Streaming + multi-leg orders
- WebSocket spot ticker on the header
- Replace SnapTrade-based copy/push with Tradier's native multi-leg order placement
- Account balance / positions on the trade ticket card

---

### 9. What I need from you to proceed

1. **Sign off on the approach** (or push back on specific pieces).
2. **Decide sandbox vs production for development** (recommend sandbox first).
3. **A/B mode vs hard-switch?** (recommend hard-switch with `DATA_PROVIDER` flag — easy to flip back).
4. **OK to keep Atlas client present as fallback** in the JSX for now?
5. **Any concern about the local GEX math** vs Atlas's pre-computed walls?

Once approved, I'll:
- Write `docs/tradier_design.md` (now Part III-B) with detailed schema mappings and edge-case handling
- Write `docs/tradier_implementation.md` (now Part III-C) with file-by-file delta from current code
- Begin Phase 1 build

---

### 10. Quick references

- Tradier docs home: https://docs.tradier.com/
- API reference root: https://docs.tradier.com/reference/
- Sandbox token signup: https://web.tradier.com/user/api
- Rate limits: https://docs.tradier.com/docs/rate-limiting
- Streaming guide: https://docs.tradier.com/docs/streaming-data
- Internal: `operating_manual.md` (updated for v4.7.20–24)

---

## Part III-B — Tradier integration: design (history)

**Status:** Historical design doc — implemented. EdgeLane originally used Atlas's API (mind-vest.io) as its data backbone; Atlas was fully retired ~May 2026 and Tradier is now the sole data provider. The Atlas-side details below describe the former system and the migration that replaced it.
**Scope:** Phase 1 + Phase 2 from the proposal. Phase 4 (streaming, order placement) deferred.

This document is the architectural contract for the migration. It does not repeat
the rationale, vendor comparison, or risk register from the proposal — read that
first. This is the design the implementation document follows file-by-file.

---

### 1. Goals and non-goals

**Goal.** Replace Atlas (mind-vest.io) as the data backbone with Tradier, with
**zero observable change** to the UI, the bias engine output, the optimizer
output, or the Lookup tab. From the user's perspective, the only difference is
the quota pill semantics (now "rate-limit remaining this minute" instead of
"calls remaining this month") and the absence of the symbols Atlas choked on
(MU, AMD, SMCI — all instant under Tradier).

**Goal.** Move dealer-GEX aggregation **out of the network path** and into a
pure function the JSX already has access to. The chain we fetch becomes the
single source of truth; GEX/DEX/walls are a `useMemo` over it. This is the
architectural cleanup the proposal flagged as worth doing on its own merits.

**Non-goals (Phase 1 + 2).** No multi-leg order placement via Tradier. No
WebSocket streaming quotes. No account balances, positions, or transaction
history. No first-party JS SDK adoption — we keep calling REST directly. (At
cutover the Atlas client was retained as a selectable fallback for the first
month per the gated-migration policy; it has since been fully removed.)

---

### 2. Architecture overview

```
                  edge_lane_config.config
                          │  DATA_PROVIDER ∈ {atlas, tradier}
                          ▼
                  edge_lane_build.sh
                  ─ substitutes __DATA_PROVIDER__, __TRADIER_TOKEN__, etc.
                          │
                          ▼
        ┌─────────────────────────────────────────────┐
        │           Provider factory (JSX)            │
        │   const dataProvider = window.DATA_PROVIDER │
        │     === 'tradier' ? tradier : atlas;        │
        └────────────┬──────────────────┬─────────────┘
                     │                  │
              ┌──────▼─────┐      ┌─────▼─────┐
              │   atlas    │      │  tradier  │
              │ namespace  │      │ namespace │
              └──────┬─────┘      └─────┬─────┘
                     │ same interface   │
                     │ same shapes      │
                     └────────┬─────────┘
                              │
                              ▼
                  Normalized chain
                  { spot, dte, contracts: [ _normalizeContract ... ] }
                              │
                              ▼
              ┌───────────────────────────────────┐
              │  gexState  (useMemo, derived)     │
              │   _computeDealerExposures(        │
              │     chainData.contracts, spot)    │
              │   → { exposures_by_date,          │
              │       portfolio_totals,           │
              │       key_levels }                │
              └─────────────────┬─────────────────┘
                                │
        ┌───────────────────────┼───────────────────────┐
        ▼                       ▼                       ▼
  _computeBiasSignals      Optimizer engine        Lookup tab grid
  ( _findGexWall,          (ranks candidates       (BS projection
   _aggregateExposures )     over chain)            anchored to mid)
```

The abstraction lives entirely inside the JSX. There is no module split — single
file deploy is preserved. Provider namespaces are objects with identical method
signatures and return shapes. `_computeBiasSignals`, `_findGexWall`,
`_aggregateExposures`, the optimizer, and the Lookup grid are provider-agnostic
by construction — they consume only the normalized contract shape and the
`{exposures_by_date, portfolio_totals, key_levels}` triplet.

The former Atlas path pulled `exposures_by_date` from the
`analyze_greek_exposures` endpoint. The Tradier path computes it locally from
the chain via `_computeDealerExposures` (Section 5). Both terminate at the same
shape — see Section 4.

---

### 3. Provider interface contract

Both `atlas` and `tradier` must implement the following five methods. Method
names, parameter names, and return shapes are load-bearing — downstream code
references the field names verbatim.

```javascript
interface DataProvider {
  stockQuote(symbol: string): Promise<{
    symbol: string,
    price: number,            // last/mid spot — required
    volume: number | null,
    timestamp: string | null,
    raw: object,              // provider-native response, debugging only
  }>;

  optionsChain(
    symbol: string,
    expiration: string,       // 'YYYY-MM-DD'
    opts?: { strikeBandPct?: number, maxExpirations?: number }
  ): Promise<{
    spot: number,
    dte: number,
    atm_iv_pct: number,       // duplicated as atmIV for legacy consumers
    atmIV: number,
    expected_move: number,    // duplicated as expectedMove
    expectedMove: number,
    expected_move_pct: number,
    expectedMovePct: number,
    contracts: NormalizedContract[],
  }>;

  optionExpirations(symbol: string): Promise<{
    symbol: string,
    expirations: string[],    // 'YYYY-MM-DD', ascending
  }>;

  greekExposures(
    symbol: string,
    num_expirations?: number  // default 3
  ): Promise<{
    symbol: string,
    spot: number,
    exposures_by_date: {
      [expiration: string]: {
        by_strike: Array<{ strike: number, gex: number, dex: number, vex?: number, tex?: number }>,
        totals: { net_gex: number, net_dex: number, net_vex?: number, net_tex?: number },
      }
    },
    portfolio_totals: { net_gex: number, net_dex: number, net_vex?: number, net_tex?: number },
    key_levels: {
      call_wall: { strike: number, gex: number } | null,
      put_wall:  { strike: number, gex: number } | null,
    },
  }>;

  subscriptionStatus(): Promise<{
    provider: 'atlas' | 'tradier',
    quota_used?: number,      // atlas only
    quota_total?: number,     // atlas only
    rate_remaining?: number,  // tradier — last X-Ratelimit-Available
    rate_limit?: number,      // tradier — last X-Ratelimit-Allowed
    rate_reset?: number,      // tradier — epoch seconds
  }>;
}
```

#### Error contract

Both providers throw `Error` for any failure. Messages must be prefixed
`Provider <method>:` so the existing status-row error handler renders them
cleanly. Specific failure-mode strings (recognized by the JSX retry layer):

- `Provider <method>: HTTP <status>: <body-snippet>` — non-2xx response
- `Provider <method>: request timed out after <n>s.` — AbortController fired
- `Provider <method>: blocked by CORS or network.` — fetch threw network error
- `Provider <method>: <code>: <message>` — provider returned 200 with error body
  (Atlas-style quota wrap, Tradier `{fault: {...}}`)

Transient errors (HTTP 5xx, timeouts, network errors) are retried with backoff
inside `_atlasCall` / `_tradierCall`; the surfaced error is the final failure
after retries are exhausted. Non-retryable errors (auth, quota, invalid symbol)
throw on the first response.

---

### 4. Schema mapping

#### Per-contract shape

| Normalized field   | Atlas source                                            | Tradier source                          | Notes |
|---|---|---|---|
| `strike`           | `strike` \| `strike_price` \| `strikePrice`             | `strike`                                | number |
| `side`             | `side` \| `type` \| `option_type` \| `contract_type`    | `option_type` (`'call'` \| `'put'`)     | lowercased, mapped to `'call'`/`'put'` |
| `bid`              | `bid` \| `bidPrice`                                     | `bid`                                   | 0 if null |
| `ask`              | `ask` \| `askPrice`                                     | `ask`                                   | 0 if null |
| `mid`              | `mid` if present, else `(bid+ask)/2`, else `last`       | `(bid+ask)/2` else `last`               | 0 if all null |
| `delta`            | `delta` \| `greeks.delta`                               | `greeks.delta`                          | requires `greeks=true` query param |
| `gamma`            | `gamma` \| `greeks.gamma`                               | `greeks.gamma`                          | requires `greeks=true` |
| `theta`            | `theta` \| `greeks.theta`                               | `greeks.theta`                          | requires `greeks=true` |
| `vega`             | `vega` \| `greeks.vega`                                 | `greeks.vega`                           | new field; downstream code already tolerates null |
| `iv`               | `iv` \| `implied_volatility` \| `greeks.iv`             | `greeks.mid_iv`                         | both are percent (e.g. 17.8 for 17.8%) |
| `open_interest`    | `open_interest` \| `openInterest` \| `oi`               | `open_interest`                         | 0 if null |
| `volume`           | `volume` \| `vol`                                       | `volume`                                | 0 if null |

`_normalizeContract` already handles every alias on the Atlas side. The Tradier
side adds no new aliases — its field names are a subset of those already listed.

#### Chain wrapper shape

| Normalized wrapper      | Atlas source                                             | Tradier source                                                         |
|---|---|---|
| `spot`                  | `get_stock_quote` parallel call → `price`                | `GET /v1/markets/quotes` → `quotes.quote.last`                          |
| `contracts`             | `_flattenChain(resp.chain ?? resp.contracts ?? resp)`    | `resp.options.option[]` (already flat, single-expiration)               |
| `expirations` (list)    | `Option-Expiration-Dates` → `expirations.date[]`         | `GET /v1/markets/options/expirations` → `expirations.date[]`            |
| `atm_iv_pct`            | computed: avg of ATM call/put `iv`                       | same — computed from normalized contracts                               |
| `expected_move`         | computed: ATM call mid + ATM put mid                     | same                                                                    |
| `dte`                   | computed from expiration vs now                          | same                                                                    |

Tradier's `options/chains` returns one expiration per call — the existing
`_flattenChain` is overkill for it but harmless. Per-expiration parallel fan-out
(needed by `greekExposures` to populate `exposures_by_date`) uses
`Promise.all([tradier.optionsChain(sym, exp1), ...])`.

#### Greek-exposures shape (the Tradier gap)

Atlas returns the full `exposures_by_date` / `portfolio_totals` / `key_levels`
shape directly from `analyze_greek_exposures`. Tradier returns nothing of the
kind — `tradier.greekExposures` fetches N expirations of chain data in parallel
and feeds each to `_computeDealerExposures` (Section 5) to produce that shape.

---

### 5. Local dealer-GEX aggregator

`_computeDealerExposures(contracts, spot, opts?)` is a pure function. Same
inputs always produce the same output. It runs on the client in O(N) over the
contract array; ~5 ms for 1,000 contracts.

#### Signature

```javascript
function _computeDealerExposures(
  contracts: NormalizedContract[],   // may span 1 or many expirations
  spot: number,
  opts?: {
    contractMultiplier?: number,     // default 100
    strikeTieBreak?: 'lower-call' | 'higher-put',  // default both true (see below)
  }
): {
  exposures_by_date: {
    [expiration: string]: {
      by_strike: Array<{
        strike: number,
        call_oi: number, put_oi: number,
        call_gamma: number, put_gamma: number,
        call_delta: number, put_delta: number,
        gex: number,                 // dollar terms, dealer convention
        dex: number,                 // dollar terms, dealer convention
      }>,
      totals: { net_gex: number, net_dex: number },
    }
  },
  portfolio_totals: { net_gex: number, net_dex: number },
  key_levels: {
    call_wall: { strike: number, gex: number } | null,
    put_wall:  { strike: number, gex: number } | null,
  },
}
```

The input `contracts` array is the same `NormalizedContract` shape from Section
4. The normalized contract must carry its `expiration` (added field — see Section
6 cache invalidation notes) so the aggregator can bucket by date. If
`contracts` is a single-expiration slice (most calls from `useMemo`), the result
has one key in `exposures_by_date`; that's fine.

#### Math

Sign convention matches the standard public-GEX literature and the convention
Atlas's `key_levels` agreed with on the validation symbols. Calibrated during
Phase 1a if the probe (Section 7) disagreed.

```
dealer_gamma_at_strike(K) = put_gamma(K) × put_OI(K)
                          − call_gamma(K) × call_OI(K)

gex(K)                    = dealer_gamma_at_strike(K)
                          × contractMultiplier        // 100
                          × spot²

dealer_delta_at_strike(K) = call_delta(K) × call_OI(K)
                          − put_delta(K) × put_OI(K)

dex(K)                    = dealer_delta_at_strike(K)
                          × contractMultiplier
                          × spot

net_gex                   = Σ over all (expiration, K)
net_dex                   = Σ over all (expiration, K)
```

#### Wall selection

For each expiration's `by_strike` array (sorted ascending by strike):

```
candidates_above_spot = rows where strike >  spot
candidates_below_spot = rows where strike <  spot
candidates_at_spot    = rows where strike == spot   // tie-broken below

call_wall = argmin over candidates_above_spot of gex(K)
            // most-negative dealer GEX above spot

put_wall  = argmax over candidates_below_spot of gex(K)
            // most-positive dealer GEX below spot
```

**Tie-breaks.** If multiple strikes share the extremum:
- `call_wall`: pick the **lower** strike (closer to spot, more relevant resistance)
- `put_wall`:  pick the **higher** strike (closer to spot, more relevant support)

**Portfolio-level `key_levels`** is computed by re-aggregating each strike across
all expirations (sum gex per strike, then apply the wall-selection rules above
to the portfolio-level series). This matches the multi-expiration semantics
Atlas used for its top-level `key_levels` block.

#### Edge cases

| Case                                       | Behavior |
|---|---|
| Contract missing `gamma` (null)            | Treat as 0 — strike contributes nothing to GEX. Same for `delta` / DEX. |
| Strike with zero `open_interest` on a side | Contributes 0 from that side. Both sides zero → row dropped from `by_strike` to keep the array sparse. |
| No strikes above spot                      | `call_wall = null`. `_findGexWall` already handles null and falls through to neutral bias. |
| No strikes below spot                      | `put_wall = null`. Same. |
| All gex values zero                        | Both walls null. `_computeDirectionalScore` returns 0, bias label = `'neutral'`. |
| `spot` is null / zero                      | Aggregator returns `null` (matches the `useMemo` guard in Section 6). |
| `contracts` empty / null                   | Returns `null`. |
| `contractMultiplier` differs (mini options)| Caller passes via opts. Default 100. |

`vex` and `tex` (vega / theta exposures) are deliberately omitted from Phase 1.
Atlas exposes them in `portfolio_totals`; the JSX bias engine (`_aggregateExposures`)
never reads them today. If a future signal needs them, the aggregator extends
trivially — same shape, swap `gamma` → `vega` / `theta`.

---

### 6. Client-side derived state (useMemo pattern)

GEX state is **never fetched separately under Tradier**. It is a pure derivation
of the chain in the React render path.

#### Inside `SpreadOptimizer`

```javascript
const gexState = useMemo(() => {
  if (!chainCache?.data?.contracts || !spotPrice) return null;
  return _computeDealerExposures(chainCache.data.contracts, spotPrice);
}, [chainCache, spotPrice]);
```

#### Lifecycle

| Trigger                                          | What happens                                  |
|---|---|
| `fetchChain` succeeds (Reload, chain refresh)    | `chainCache` updates → memo recomputes        |
| User picks a new expiration                      | `cacheKey` changes → `fetchChain` re-runs → memo recomputes |
| `setSpotPrice(...)` on a fresh quote             | `spotPrice` dep changes → memo recomputes     |
| User flips DATA_PROVIDER and rebuilds            | New page load, fresh memo                     |
| `detectBias` is clicked                          | Reads current `gexState`, no fetch            |

#### Downstream consumption

The current `detectBias` callback issues `tradier.greekExposures(sym, 3)` for
the multi-expiration case (used to find `chosen` expiration from
`exposures_by_date`). Under the new design, that call returns
`gexState`-shaped data computed from N parallel chain fetches — the consumer
code is unchanged.

For the single-expiration case (the common path), `detectBias` reads `gexState`
directly:

```javascript
// Provider-agnostic. Atlas path: gexState comes from analyze_greek_exposures.
// Tradier path: gexState comes from useMemo over chainCache.
const exposuresForChosen = gexState?.exposures_by_date?.[chosen] || null;
const computed = _computeBiasSignals(sym, expiration, spot, gexState, exposuresForChosen);
```

`_computeBiasSignals` already destructures `greeksRaw?.key_levels` and
`greeksRaw?.portfolio_totals` — those keys are populated identically by both
provider paths.

#### Cache invalidation

`chainCache` is keyed by `(symbol, expiration)` already. The useMemo inherits
that key implicitly via its `[chainCache, spotPrice]` dependency. No explicit
invalidation needed. The existing 5-minute soft cache on `greekExposures`
(adaptive denylist path, v4.7.23) becomes redundant for Tradier and is bypassed
when `DATA_PROVIDER === 'tradier'` — the chain cache already gates re-fetches.

#### Required schema addition

The current `_normalizeContract` does **not** carry the contract's expiration.
The aggregator needs it to bucket by date. Add `expiration` as a normalized
field, sourced from either the wrapping group's `expiration` key (Atlas) or
the contract's `expiration_date` field (Tradier).

```javascript
expiration: _str(c.expiration ?? c.expiration_date ?? sideContext?.expiration)
```

This is an additive change — no existing consumer reads or mutates the field.

---

### 7. Validation probe — acceptance criteria

The hard migration gate from the proposal (Part III-A) §4 and §8 Phase 1a.

**Probe location:** `tests/tradier_vs_atlas_probe.py`.

**Probe logic:**

1. For each symbol in `['SPY', 'NVDA', 'MU']`:
2. Resolve the next standard monthly expiration (same expiration both sides).
3. Within a 60-second window:
   - Fetch via Atlas: `get_stock_quote` + `analyze_greek_exposures(symbol, num_expirations=1)`
   - Fetch via Tradier: `GET /v1/markets/quotes` + `GET /v1/markets/options/chains?symbol=...&expiration=...&greeks=true`
4. Run `gex_local.compute_dealer_exposures(tradier_chain, tradier_spot)` (Python mirror of Section 5).
5. Compare:

| Metric                       | Tolerance                          |
|---|---|
| `call_wall.strike`           | within 1 strike step of Atlas's    |
| `put_wall.strike`            | within 1 strike step of Atlas's    |
| `portfolio_totals.net_gex`   | within ±15% magnitude of Atlas's   |

6. **Pass** = all three metrics within tolerance on all three symbols.

**Failure handling.** If a single symbol class fails (e.g., MU's wall is off by
3 strikes but SPY and NVDA pass), document the gap, keep Atlas-as-fallback
specifically for that symbol class, and proceed for the others. If sign
conventions are inverted across the board, flip the sign in
`_computeDealerExposures` and re-run — that's the single tuning knob the
proposal anticipates needing.

Probe is rerun any time the aggregator's math changes. Output is a single CSV
(`tests/probe_results.csv`) with one row per (symbol, run, metric).

---

### 8. Failure modes and fallbacks

| Condition                                        | Surfaced as                                    | Behavior |
|---|---|---|
| Tradier auth fails (401)                         | `Provider <method>: HTTP 401: ...`              | Non-retryable. Error banner. User checks `TRADIER_ACCESS_TOKEN`. |
| Tradier rate limit hit (429 or `X-Ratelimit-Available: 0`) | `Provider <method>: HTTP 429: ...`    | Single retry after `X-Ratelimit-Expiry`. Subsequent failure surfaces. Quota pill turns rose. |
| Greeks=null in chain response (ORATS lag)        | Aggregator treats per-contract gamma/delta as 0 | Walls may degrade to `null` if lag is broad. Bias falls to `neutral`. Logged: `[gex] N contracts missing greeks for SYM @ EXP`. |
| Tradier 5xx / network / timeout                  | `Provider <method>: ...` after backoff retries  | Same retry logic as Atlas (`_atlasCall` mirrored in `_tradierCall`). |
| Spot quote OK, chain fails                       | Error banner; `chainCache` untouched            | Previous chain stays visible (same behavior as today). |
| `gexState` null (no chain yet)                   | `detectBias` sets bias = `neutral` / no wall    | UI shows the same "no bias available" state Atlas's null-exposures path renders. |
| Validation probe **failure for a symbol class**  | Per-class Atlas fallback                        | Phase 1 keeps `atlas.greekExposures` reachable; a thin wrapper checks `SYMBOL_CLASS_USES_ATLAS = ['MU', ...]` and routes accordingly. Default fully Tradier. |
| Atlas path itself fails (fallback path also down)| Surfaced; no silent third fallback              | Operating manual already covers the symptom-to-cause cheat sheet for these. |

---

### 9. Config schema

Additions to `edge_lane_config.config`:

```bash
# Provider selection
DATA_PROVIDER=tradier

# Tradier — sandbox is 15-min delayed and free; production needs a funded
# brokerage account. Switch base URL to flip environments; token must match.
TRADIER_ACCESS_TOKEN="..."
TRADIER_BASE_URL="https://api.tradier.com"        # production
# TRADIER_BASE_URL="https://sandbox.tradier.com"  # sandbox
```

Build placeholders added to `edge_lane.template.html` and substituted by
`edge_lane_build.sh`:

```
__DATA_PROVIDER__         → window.DATA_PROVIDER
__TRADIER_TOKEN__         → window.TRADIER_TOKEN
__TRADIER_BASE_URL__      → window.TRADIER_BASE_URL
```

(During the gated-migration window an `ATLAS_FALLBACK_SYMBOLS` key and matching
`__ATLAS_FALLBACK_SYMBOLS__` placeholder existed for per-symbol Atlas fallback;
both were removed when Atlas was retired ~May 2026.)

---

### 10. Out of scope (Phase 2+)

Explicitly deferred:

- **WebSocket streaming quotes** (`wss://ws.tradier.com/v1/`). Live spot ticker
  in the header, per-tile auto-refresh. Requires session HTTP handshake +
  EventSource/WebSocket plumbing. Single-user-stream limit makes multi-tab
  awkward — needs a design pass before adoption.
- **Multi-leg order placement** via `POST /v1/accounts/{id}/orders`. Replaces
  the disabled "↗ Push to broker" stub. Requires account selection UI, dry-run
  preview parity with the trade ticket, OAuth token rotation if we move off
  personal tokens.
- **Account balances / positions / transaction history.** Adds a fourth panel
  to the page; out of scope for a data-provider swap.
- **OAuth flow.** Personal static tokens cover single-user local deployment.
  Multi-user hosted deployment is a separate project.
- **Historical OHLC, time-and-sales.** Bonus capability Tradier exposes; no
  current EdgeLane consumer.

---

### Open questions flagged for follow-up

- **Vega / theta exposures.** Aggregator omits them in Phase 1; confirm no
  future bias signal needs them before retiring Atlas entirely.
- **Sign-convention alignment.** Section 5's math assumes the standard public-
  GEX convention. If the Phase 1a probe shows Atlas uses an inverted sign on
  any metric, document the flip here and in `gex_local.py`.
- **Mini / weekly contract multipliers.** Default is 100. Tradier exposes
  `contract_size` per contract — wire into the aggregator if probe symbols
  include non-standard multipliers.
- **`atm_iv_pct` units.** Atlas returns IV as percent already (17.8 = 17.8%);
  Tradier `greeks.mid_iv` is decimal (0.178). Conversion happens in
  `_normalizeContract` for the Tradier path — verify against the probe before
  shipping.

---

## Part III-C — Tradier integration: implementation plan (history)

**Status:** Historical implementation plan — executed. EdgeLane originally used Atlas's API (mind-vest.io) as its data backbone; Atlas was fully retired ~May 2026 and Tradier is now the sole data provider. The dual-provider steps and Atlas-side edits below are the historical record of the migration, not current setup instructions — do not configure Atlas.
**Audience:** The next agent (or human) actually making the edits.

---

### 1. Overview

This document is the **how/where/what** for the Tradier swap. The architectural
"why" (provider abstraction, derived-state GEX, the validation gate) lives in
the design (Part III-B); the vendor rationale lives in
the proposal (Part III-A). Don't re-litigate those decisions here.

This file lists every file that needs touching, what changes in each one, and
the order in which to touch them so the working build never regresses. It also
specifies the exact bash and HTML edits needed to wire three new config keys
through to `window.*` globals, and the acceptance shape for the two new smoke
tests that gate the migration.

---

### 2. File-by-file delta

#### 2.1 `spread_optimizer_v4_7_html.jsx` (MODIFIED, ~250 lines added)

The single-file JSX bundle. Five distinct edits, all inside the existing
namespacing — no module split.

**A. Add `tradier` namespace** alongside `atlas`, plus a `_tradierCall` helper
mirroring `_atlasCall`'s retry / abort / error-shape contract.

Diff anchor (insert immediately **after** the closing `};` of `const atlas`):

```javascript
};

// ==============================================
// DETERMINISTIC BIAS ENGINE (v4.7 hybrid)
// ==============================================
```

Insert before the `DETERMINISTIC BIAS ENGINE` banner. New code:

- `_tradierCall(path, params, opts)` — `GET ${TRADIER_BASE_URL}${path}` with
  `Authorization: Bearer ${TRADIER_TOKEN}`, `Accept: application/json`.
  Same 75s timeout, same `_shouldRetry` / `_backoff` policy as `_atlasCall`.
  Throws errors prefixed `Provider <method>:` per design Section 3.
- `_ratelimitFromHeaders` — module-level mutable object updated from each
  response's `X-Ratelimit-Available` / `X-Ratelimit-Allowed` / `X-Ratelimit-Expiry`.
- `const tradier = { stockQuote, optionsChain, optionExpirations, greekExposures,
  subscriptionStatus }` — five methods returning the **exact** shapes from
  design Section 3. `greekExposures` is the load-bearing one: it fan-outs N
  parallel `optionsChain` calls and feeds each to `_computeDealerExposures`.

**B. Add `_computeDealerExposures(contracts, spot, opts?)`** — pure function,
mirror of `data_providers/gex_local.py`. Math + wall selection per design
Section 5. Insert immediately **before** `_strikeRowsFrom` so all bias helpers
sit together.

Diff anchor:

```javascript
// Walk the per-strike rows from Atlas's exposures_by_date entry. The shape
// isn't perfectly documented; try common keys.
function _strikeRowsFrom(exposuresForChosen) {
```

Insert above this block.

**C. Add `dataProvider` selector.** One line, placed immediately after the
`const tradier = { ... };` block so both namespaces exist when it resolves:

```javascript
const dataProvider = (typeof window !== 'undefined' && window.DATA_PROVIDER === 'tradier')
  ? tradier : atlas;
```

**D. Switch `detectBias` to `dataProvider`.** Current code uses
`atlas.stockQuote(sym)` and `_getGreekExposures(sym, 3)`. Replace with
`dataProvider.stockQuote(sym)` and `dataProvider.greekExposures(sym, 3)`. The
existing `_getGreekExposures` helper (adaptive denylist + chunked path,
v4.7.23) stays in place; under the hood, `atlas.greekExposures` delegates to
it so the Atlas path is byte-identical to today.

Diff anchor (lines ~2068–2073):

```javascript
      // STEP 1: REST fetch — quote in parallel with adaptive greek-exposures
      // (fast path for liquid symbols, chunked+cached for heavy chains).
      const [quote, greeksRaw] = await Promise.all([
        atlas.stockQuote(sym),
        _getGreekExposures(sym, 3),
      ]);
```

Replace `atlas.stockQuote(sym)` → `dataProvider.stockQuote(sym)` and
`_getGreekExposures(sym, 3)` → `dataProvider.greekExposures(sym, 3)`.

Also update the `refreshQuota` callback (line ~2009) — swap
`atlas.getSubscriptionStatus()` for `dataProvider.subscriptionStatus()`. Atlas's
returns the existing quota envelope; Tradier's returns
`{ provider: 'tradier', rate_remaining, rate_limit, rate_reset }`. The quota
pill renderer needs a small branch on `parsed.provider` — document but
don't gold-plate; minimal change is "show rate_remaining/rate_limit when
present, else fall back to current Atlas formatter."

**E. `_normalizeContract` — add `expiration` field.** Required by the
aggregator to bucket per-strike rows by date. Additive change; no existing
consumer reads it.

Diff anchor (lines ~237–257):

```javascript
function _normalizeContract(c, sideHint) {
  const sideSrc = String(c.side || c.type || c.option_type || c.contract_type || sideHint || '').toLowerCase();
  ...
  return {
    strike: _num(c.strike ?? c.strike_price ?? c.strikePrice),
    side,
```

Change the signature to `_normalizeContract(c, sideHint, sideContext)` and add
in the return object:

```javascript
    expiration: String(c.expiration ?? c.expiration_date ?? sideContext?.expiration ?? ''),
```

`_flattenChain`'s recursive `walk` already knows the wrapping group's
expiration — pass it through as `sideContext = { expiration: exp }` in the
`node.calls.forEach` / `node.puts.forEach` calls.

**F. Add `gexState` useMemo** inside `SpreadOptimizer`. Placed near the
existing `candidates` useMemo (line ~2039) so React deps live together.

```javascript
const gexState = useMemo(() => {
  if (!chainData?.contracts || !spotPrice) return null;
  return _computeDealerExposures(chainData.contracts, spotPrice);
}, [chainData, spotPrice]);
```

Wire-in is intentionally minimal in this PR — `detectBias` still uses
`dataProvider.greekExposures(...)` (which under Tradier already calls the
aggregator). `gexState` exists as a hook for the future Lookup-tab tile-level
GEX overlay and for a downstream PR that removes the redundant fan-out fetch
when the chain is already cached.

---

#### 2.2 `edge_lane.template.html` (MODIFIED, +3 lines)

Three new placeholders next to the existing `window.ATLAS_KEY` block.

Diff anchor (lines ~69–76):

```html
    window.ATLAS_KEY     = '__ATLAS_KEY__';
    window.ANTHROPIC_KEY = '__ANTHROPIC_KEY__';
    window.GEMINI_API_KEY = '__GEMINI_API_KEY__';
    window.GEMINI_MODEL   = '__GEMINI_MODEL__';
    // Optional: route through a CORS-enabled proxy. Empty string = direct.
    window.ATLAS_BASE_URL  = '__ATLAS_BASE_URL__' || undefined;
    window.GEMINI_BASE_URL = '__GEMINI_BASE_URL__' || undefined;
```

Add immediately after the last `window.GEMINI_BASE_URL` line:

```html
    // Tradier — provider selection + auth. DATA_PROVIDER picks the namespace
    // at runtime; the value is set in edge_lane_config.config and baked in here.
    window.DATA_PROVIDER     = '__DATA_PROVIDER__' || 'atlas';
    window.TRADIER_TOKEN     = '__TRADIER_TOKEN__';
    window.TRADIER_BASE_URL  = '__TRADIER_BASE_URL__' || 'https://api.tradier.com';
```

---

#### 2.3 `edge_lane_build.sh` (MODIFIED, +6 lines)

Three new required-vars and three new substitution lines.

Diff anchor (lines ~89–95):

```bash
: "${ATLAS_KEY:?ATLAS_KEY not set in $CONFIG}"
: "${ANTHROPIC_KEY:?ANTHROPIC_KEY not set in $CONFIG}"
: "${GEMINI_API_KEY:?GEMINI_API_KEY not set in $CONFIG}"
GEMINI_MODEL="${GEMINI_MODEL:-gemini-2.5-flash}"  # default if not in config
ATLAS_BASE_URL="${ATLAS_BASE_URL:-}"     # empty = direct (will CORS-fail from browser)
GEMINI_BASE_URL="${GEMINI_BASE_URL:-}"   # empty = direct
```

Append:

```bash
DATA_PROVIDER="${DATA_PROVIDER:-atlas}"             # 'atlas' or 'tradier'
TRADIER_ACCESS_TOKEN="${TRADIER_ACCESS_TOKEN:-}"    # empty OK when DATA_PROVIDER=atlas
TRADIER_BASE_URL="${TRADIER_BASE_URL:-https://api.tradier.com}"
# Fail-fast: if Tradier is the chosen provider, the token must be set.
if [[ "$DATA_PROVIDER" == "tradier" && -z "$TRADIER_ACCESS_TOKEN" ]]; then
  echo "✗ DATA_PROVIDER=tradier but TRADIER_ACCESS_TOKEN is empty in $CONFIG" >&2
  exit 1
fi
```

Diff anchor (lines ~144–152, the substitution chain):

```bash
OUTPUT="${TEMPLATE_CONTENT//__JSX_BODY__/$JSX_BODY}"
OUTPUT="${OUTPUT//__ATLAS_KEY__/$ATLAS_KEY}"
...
OUTPUT="${OUTPUT//__BIAS_NARRATIVE_OPEN_DEFAULT__/$BIAS_NARRATIVE_OPEN_DEFAULT}"
```

Append after the last `OUTPUT=` line:

```bash
OUTPUT="${OUTPUT//__DATA_PROVIDER__/$DATA_PROVIDER}"
OUTPUT="${OUTPUT//__TRADIER_TOKEN__/$TRADIER_ACCESS_TOKEN}"
OUTPUT="${OUTPUT//__TRADIER_BASE_URL__/$TRADIER_BASE_URL}"
```

Also extend the dry-run summary block (lines ~163–173) to print
`DATA_PROVIDER`, `TRADIER_BASE_URL`, and `mask "$TRADIER_ACCESS_TOKEN"`. Extend
the `REMAINING` placeholder regex to include
`DATA_PROVIDER|TRADIER_TOKEN|TRADIER_BASE_URL`.

---

#### 2.4 `edge_lane_config.config.example` (MODIFIED, +12 lines)

Diff anchor (lines ~17–23):

```bash
# Atlas (mind-vest.io) — get one at https://mind-vest.io/dashboard
ATLAS_KEY="sk_atlas_REPLACE_ME"

# Anthropic — get one at https://console.anthropic.com/settings/keys
# Used by detectBias to call the Messages API + atlas-mcp via mcp_servers.
ANTHROPIC_KEY="sk-ant-REPLACE_ME"
```

Insert before the `Atlas` block:

```bash
# Data provider — 'atlas' or 'tradier'. Default 'atlas' for backward compat;
# flip to 'tradier' after tests/tradier_vs_atlas_probe.py passes on SPY/NVDA/MU.
DATA_PROVIDER=atlas

# Tradier — sandbox is free + 15-min delayed; production needs a funded
# brokerage account. Flip BASE_URL to swap environments; token must match.
TRADIER_ACCESS_TOKEN="tradier_REPLACE_ME"
TRADIER_BASE_URL="https://api.tradier.com"          # production
# TRADIER_BASE_URL="https://sandbox.tradier.com"    # sandbox
```

---

#### 2.5 `data_providers/__init__.py` (NEW, ~30 lines)

Factory module. Single public function:

```python
from .atlas import AtlasProvider
from .tradier import TradierProvider

def get_provider(name: str, cfg: dict) -> "Provider":
    name = (name or "atlas").lower()
    if name == "atlas":   return AtlasProvider(cfg["ATLAS_KEY"], cfg.get("ATLAS_BASE_URL"))
    if name == "tradier": return TradierProvider(cfg["TRADIER_ACCESS_TOKEN"], cfg.get("TRADIER_BASE_URL"))
    raise ValueError(f"unknown provider: {name}")
```

Both provider classes expose the same five methods as the JSX contract,
returning `dict`s shaped per design Section 3.

---

#### 2.6 `data_providers/atlas.py` (NEW, ~120 lines)

Move the existing `atlas_call()` body and its retry helpers out of
`tests/utils.py` into this module, wrapped as a class:

```python
class AtlasProvider:
    def __init__(self, key: str, base_url: str | None = None): ...
    def stock_quote(self, symbol: str) -> dict: ...
    def options_chain(self, symbol: str, expiration: str, **opts) -> dict: ...
    def option_expirations(self, symbol: str) -> dict: ...
    def greek_exposures(self, symbol: str, num: int = 3) -> dict: ...
    def subscription_status(self) -> dict: ...
```

`tests/utils.py` re-exports the legacy `atlas_call` function from this module
so existing test scripts (`atlas_rest_smoke.py`, `e2e_pipeline.py`,
`atlas_subscription.py`, `atlas_chunked_probe.py`) keep working unchanged.

---

#### 2.7 `data_providers/tradier.py` (NEW, ~180 lines)

Tradier REST client. Five public methods matching the interface from §2.5.

Endpoint mappings (per design §4):

| Method                     | HTTP                                                      |
|---|---|
| `stock_quote(sym)`         | `GET /v1/markets/quotes?symbols={sym}`                    |
| `options_chain(sym, exp)`  | `GET /v1/markets/options/chains?symbol={sym}&expiration={exp}&greeks=true` |
| `option_expirations(sym)`  | `GET /v1/markets/options/expirations?symbol={sym}&includeAllRoots=true` |
| `user_profile()`           | `GET /v1/user/profile` (smoke-test convenience method)    |
| `greek_exposures(sym, n)`  | Fans out N parallel `options_chain` calls + aggregates via `gex_local.compute_dealer_exposures` |

Internal helper `_call(path, params, timeout=75, max_retries=3)`:

- `Authorization: Bearer <token>`, `Accept: application/json`
- Reads `X-Ratelimit-Available` / `X-Ratelimit-Allowed` / `X-Ratelimit-Expiry`
  off every response into `self._last_ratelimit`
- Same retry policy as `atlas_call` (429 / 5xx / network / timeout)
- Tradier error envelope: `{ "fault": { "faultstring": ..., "detail": {...} } }`
  → raise `TradierError(f"Provider {path}: {fault.faultstring}")`

Normalization helper `_normalize_contract(raw)` converts Tradier's per-option
dict into the shape from design §4 (notably: `iv = greeks.mid_iv * 100` to
align units with Atlas; carry `expiration_date` → `expiration`).

---

#### 2.8 `data_providers/gex_local.py` (NEW, ~140 lines)

Pure function `compute_dealer_exposures(contracts, spot, opts=None) -> dict`.
Python mirror of the JSX `_computeDealerExposures`. Same math, same wall
selection, same edge-case handling per design §5. Return shape exactly matches
the `greek_exposures` interface. Used by:

- `TradierProvider.greek_exposures` to convert fan-out chain results into the
  Atlas-compatible envelope
- `tests/tradier_vs_atlas_probe.py` to compute the side-by-side reference
- (Future) any Python script that wants dealer exposures from a raw chain

No I/O, no globals, no side effects. Pure Python + stdlib.

---

#### 2.9 `tests/utils.py` (MODIFIED, ~30 lines)

Keep the public surface (`atlas_call`, `gemini_call`, `load_config`,
`require_keys`, `stopwatch`) stable. Under the hood:

- Import `atlas_call` from `data_providers.atlas` and re-export.
- New helper `def get_provider_from_config(cfg)` that returns the configured
  provider instance — usable from any new test.

No behavioral change for existing scripts.

---

#### 2.10 `tests/tradier_smoke.py` (NEW, ~120 lines)

Mirror of `tests/atlas_rest_smoke.py`. Hits four endpoints in sequence, prints
a pass/fail line per step + total elapsed. Exits non-zero on any failure.

Steps:

1. `user_profile` — verifies auth + parses an account ID
2. `stock_quote("SPY")` — verifies REST shape parsing
3. `option_expirations("SPY")` — verifies expirations array
4. `options_chain("SPY", first_expiration, greeks=True)` — verifies greeks present

---

#### 2.11 `tests/tradier_vs_atlas_probe.py` (NEW, ~200 lines)

The **migration gate** from design §7. Loops `['SPY', 'NVDA', 'MU']`, pulls
the next standard monthly expiration via both providers within a 60-second
window, runs `compute_dealer_exposures` on the Tradier chain, and diffs
against Atlas's `analyze_greek_exposures` output:

| Metric                       | Tolerance                |
|---|---|
| `call_wall.strike`           | within 1 strike step     |
| `put_wall.strike`            | within 1 strike step     |
| `portfolio_totals.net_gex`   | within ±15% magnitude    |

Writes `tests/probe_results.csv` (one row per `(symbol, run, metric)`) and
prints a per-symbol PASS/FAIL banner. Exits non-zero on any failure.

---

### 3. Order of operations

Touch files in this order so the existing build keeps producing v4.7.x bundles
the whole time. Every step before step 6 is invisible to end users.

1. **`data_providers/` folder + `gex_local.py` + `tradier.py` + `atlas.py` +
   `__init__.py`.** Pure additions; nothing existing imports from here yet.
2. **`tests/tradier_smoke.py` + `tests/tradier_vs_atlas_probe.py`.** Exercises
   the new code path. Existing test scripts continue using `tests/utils.py`'s
   legacy surface.
3. **(GATE) Run the probe locally.** Requires pass on SPY + NVDA + MU per
   design §7 tolerances. If any symbol class fails by more than the tolerance,
   stop and tune `gex_local.py` (sign convention is the usual culprit) before
   continuing.
4. **JSX additions only (no swaps yet).** Add `tradier` namespace,
   `_computeDealerExposures`, `_tradierCall`, `dataProvider` selector,
   `gexState` useMemo. `detectBias` and `refreshQuota` still call `atlas.*`
   directly — the new code paths are present but inert. Rebuild and verify
   nothing visibly changed.
5. **JSX swap.** Replace `atlas.stockQuote` / `_getGreekExposures` /
   `atlas.getSubscriptionStatus` in `detectBias` and `refreshQuota` with
   `dataProvider.*`. With `DATA_PROVIDER=atlas` (default), behavior is
   identical to step 4.
6. **Template + build script + config.example.** Add the three placeholders +
   substitution lines + example config block. Rebuild — still
   `DATA_PROVIDER=atlas`, still identical output.
7. **Flip the flag.** Set `DATA_PROVIDER=tradier` in
   `edge_lane_config.config`, rebuild, hard-reload the page. Verify Tickets
   tab + Lookup tab on SPY, NVDA, MU. This is the user-visible cutover.
8. **Retire Atlas (done ~May 2026).** Removed the `atlas`
   namespace from JSX, dropped `data_providers/atlas.py` (moving `atlas_call` back
   inline where any test still needed it), and simplified the build-script
   fail-fast. Tradier is now the sole provider.

---

### 4. Build-script change spec

The bash diff for `edge_lane_build.sh` in full (after line ~95, replacing the
trailing comment-only lines):

```bash
DATA_PROVIDER="${DATA_PROVIDER:-atlas}"
TRADIER_ACCESS_TOKEN="${TRADIER_ACCESS_TOKEN:-}"
TRADIER_BASE_URL="${TRADIER_BASE_URL:-https://api.tradier.com}"
if [[ "$DATA_PROVIDER" == "tradier" && -z "$TRADIER_ACCESS_TOKEN" ]]; then
  echo "✗ DATA_PROVIDER=tradier but TRADIER_ACCESS_TOKEN is empty in $CONFIG" >&2
  exit 1
fi
```

After line ~152 (the last `OUTPUT=` substitution):

```bash
OUTPUT="${OUTPUT//__DATA_PROVIDER__/$DATA_PROVIDER}"
OUTPUT="${OUTPUT//__TRADIER_TOKEN__/$TRADIER_ACCESS_TOKEN}"
OUTPUT="${OUTPUT//__TRADIER_BASE_URL__/$TRADIER_BASE_URL}"
```

Dry-run summary additions (after line ~167):

```bash
  printf "  %-20s = %s\n" "DATA_PROVIDER"        "$DATA_PROVIDER"
  printf "  %-20s = %s\n" "TRADIER_TOKEN"        "$(mask "$TRADIER_ACCESS_TOKEN")"
  printf "  %-20s = %s\n" "TRADIER_BASE_URL"     "$TRADIER_BASE_URL"
```

Extend the placeholder grep on line ~173 to include the new placeholders:

```bash
REMAINING=$(printf '%s' "$OUTPUT" | grep -cE '__(JSX_BODY|ATLAS_KEY|ANTHROPIC_KEY|GEMINI_API_KEY|GEMINI_MODEL|DATA_PROVIDER|TRADIER_TOKEN|TRADIER_BASE_URL)__' || true)
```

The HTML template diff is the single insertion block shown in §2.2 above.

---

### 5. Smoke-test recipes

#### `tests/tradier_smoke.py`

Expected output on success (sandbox):

```
Tradier smoke - sandbox
[1/4] user.profile      → ✓ 0.4s — id: id-abc123...
[2/4] quote(SPY)        → ✓ 0.6s — $580.21 (last)
[3/4] expirations(SPY)  → ✓ 0.5s — 14 dates, front: 2026-05-23
[4/4] chain(SPY, 2026-05-23, greeks=true)  → ✓ 1.1s — 184 contracts, IV present
SUMMARY: 4/4 ok
```

Failure pattern (auth bad):

```
[1/4] user.profile      → ✗ 0.2s — TradierError: Provider /v1/user/profile: HTTP 401: ...
SUMMARY: 0/4 ok — aborting subsequent steps
```

#### `tests/tradier_vs_atlas_probe.py`

Expected output on success (3-symbol pass):

```
Tradier vs Atlas — validation probe (2026-05-16 09:42:03 ET)
target expiration: 2026-06-19 (next standard monthly)

[1/3] SPY
  atlas:    call_wall=600  put_wall=575  net_gex=+8.4e9
  tradier:  call_wall=600  put_wall=575  net_gex=+7.9e9
  Δ:        call_wall=0    put_wall=0    net_gex=-5.9%   → PASS

[2/3] NVDA
  atlas:    call_wall=145  put_wall=130  net_gex=-1.2e9
  tradier:  call_wall=145  put_wall=130  net_gex=-1.1e9
  Δ:        call_wall=0    put_wall=0    net_gex=-8.3%   → PASS

[3/3] MU
  atlas:    call_wall=110  put_wall=95   net_gex=+340e6
  tradier:  call_wall=110  put_wall=95   net_gex=+310e6
  Δ:        call_wall=0    put_wall=0    net_gex=-8.8%   → PASS

SUMMARY: 3/3 pass — migration gate satisfied.
results CSV: tests/probe_results.csv
```

Failure pattern (sign-convention inverted):

```
[1/3] SPY
  atlas:    net_gex=+8.4e9
  tradier:  net_gex=-8.2e9
  Δ:        net_gex=-195%                                → FAIL (sign mismatch)
... tune sign in gex_local.compute_dealer_exposures and rerun.
```

---

### 6. Rollout + rollback

**Switch FROM Atlas TO Tradier (post step 6):**

```bash
$ sed -i 's/^DATA_PROVIDER=.*/DATA_PROVIDER=tradier/' edge_lane_config.config
$ ./edge_lane_build.sh
$ # hard-reload edge_lane.html in browser
```

**Switch BACK:** during the gated-migration window this was possible by flipping
the value back to `atlas` while both namespaces remained in the JSX bundle. Atlas
was fully retired ~May 2026, so this rollback path no longer exists — Tradier is
the only provider.

**Per-symbol fallback (during the migration window).** While Atlas was retained,
the hook lived inside `tradier.greekExposures` in the JSX, routing the symbols in
the `ATLAS_FALLBACK_SYMBOLS` config key (CSV, e.g. `"MU,SMCI"`) back to Atlas.
That fallback and its config/template/build wiring were removed when Atlas was
retired.

---

### 7. Estimated effort

| Workstream                          | Files                                       | Estimated hours |
|---|---|---|
| GEX aggregator (Python + JSX)       | `gex_local.py`, JSX `_computeDealerExposures` | 4 |
| Tradier REST client (Python)        | `tradier.py`                                  | 3 |
| Provider factory + Atlas refactor   | `data_providers/__init__.py`, `atlas.py`, `tests/utils.py` | 2 |
| Smoke + validation probe            | `tradier_smoke.py`, `tradier_vs_atlas_probe.py` | 3 |
| JSX `tradier` namespace + selector  | JSX                                           | 3 |
| `_normalizeContract` expiration field + `gexState` useMemo | JSX | 1 |
| Template + build script wiring      | template, `edge_lane_build.sh`, config.example | 1 |
| Manual verification (SPY/NVDA/MU)   | live testing                                  | 2 |
| **Total**                           |                                               | **19 h** |

Estimate assumes the validation probe passes on first or second tune (sign
convention is the only likely calibration knob). Add ~4 h if a symbol class
fails and needs the per-symbol fallback hook wired in.

---

### 8. Conflicts and notes for the next agent

- `atlas.analyzeGreekExposures` (line ~291) is the **only** consumer-visible
  Atlas method that is not called via the new `dataProvider`. It's used
  internally by `_getGreekExposures` (the v4.7.23 adaptive helper). Leave it.
  The new `atlas.greekExposures(sym, n)` in step 4 above is a **thin wrapper**
  that calls `_getGreekExposures(sym, n)` — same code path, different name to
  satisfy the provider interface. No renaming of the existing
  `analyzeGreekExposures` function.
- `atlas.getSubscriptionStatus` becomes `atlas.subscriptionStatus` to match
  the new interface. Update the one call site in `refreshQuota`. The
  underlying tool name (`'get_subscription_status'`) is unchanged.
- `_normalizeContract`'s signature gains a third parameter. All current call
  sites pass two args; the new one is optional and defaults to `undefined`,
  so callers that don't pass `sideContext` continue to work (the field just
  comes back as the empty string for Atlas calls that don't thread expiration
  through). The Tradier path always knows the expiration since
  `options/chains` is a single-expiration endpoint.

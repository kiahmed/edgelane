"""Config loader for EdgeLane MARKET backend.

Reads `edgelane_market.config` (KEY=VALUE shell-style format — the same
convention the retired legacy single-file config used). Parses inline `#`
comments outside quoted values. Exposed as an immutable Pydantic settings object.
"""
from __future__ import annotations
import logging
import os
import re
from pathlib import Path
from typing import Any
from pydantic import BaseModel, Field


# Default config path — repo root (app/ -> backend/ -> market/ -> repo).
# In the container the source lives at /srv/app, which is shallower than the
# repo layout, so parents[3] doesn't exist; the container sets
# EDGELANE_MARKET_CONFIG (read in load_settings) and this default is unused.
# Guard the index so import never crashes regardless of where the file sits.
_PARENTS = Path(__file__).resolve().parents
_DEFAULT_CONFIG = (_PARENTS[3] if len(_PARENTS) > 3 else _PARENTS[-1]) / "edgelane_market.config"



# Old (news-reactor era) config key → new Reflex key.
_REFLEX_KEY_RENAMES = {
    "ACCEPT_NEWS_REACTOR_SIGNALS": "ACCEPT_REFLEX_SIGNALS",
    "NEWS_REACTOR_WEBHOOK_SECRET": "REFLEX_WEBHOOK_SECRET",
    "NEWS_SIGNAL_QUANTITY": "REFLEX_SIGNAL_QUANTITY",
    "NEWS_SIGNAL_MAX_PER_WINDOW": "REFLEX_SIGNAL_MAX_PER_WINDOW",
    "NEWS_SIGNAL_RATE_WINDOW_SEC": "REFLEX_SIGNAL_RATE_WINDOW_SEC",
    "NEWS_SIGNAL_MAX_AGE_SEC": "REFLEX_SIGNAL_MAX_AGE_SEC",
    "NEWS_SIGNAL_MAX_EXPIRY_RETRIES": "REFLEX_SIGNAL_MAX_EXPIRY_RETRIES",
    "NEWS_SIGNAL_ENTRY_STEPS": "REFLEX_SIGNAL_ENTRY_STEPS",
    "NEWS_SIGNAL_ENTRY_STEP_SEC": "REFLEX_SIGNAL_ENTRY_STEP_SEC",
}

def _strip_inline_comment(value: str) -> str:
    """Strip inline `#` comments from a config value, respecting quoted strings."""
    out: list[str] = []
    in_quote: str | None = None
    for ch in value:
        if in_quote:
            if ch == in_quote:
                in_quote = None
            out.append(ch)
        else:
            if ch in ('"', "'"):
                in_quote = ch
                out.append(ch)
            elif ch == "#":
                break
            else:
                out.append(ch)
    return "".join(out).strip()


def _parse_config_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE config file. Tolerant of comments and blank lines.
    Strips surrounding quotes from values."""
    if not path.is_file():
        raise FileNotFoundError(f"Config not found: {path}")
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        v = _strip_inline_comment(v.strip())
        if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
            v = v[1:-1]
        out[k] = v
    return out


class Settings(BaseModel):
    """Immutable runtime settings derived from the config file."""

    model_config = {"frozen": True}

    # Tradier
    tradier_token: str = Field(default="")
    tradier_token_sandbox: str = Field(default="")
    tradier_env: str = Field(default="production")
    # Account IDs: parallel to tokens. Leave blank to let the backend auto-
    # resolve from /v1/user/profile on lifespan startup (recommended).
    tradier_account_id: str = Field(default="")             # production account
    tradier_account_id_sandbox: str = Field(default="")     # sandbox/paper account
    devmode: bool = Field(default=False)
    # Backend-wide log verbosity: quiet (transactions + warnings/errors only),
    # info, or debug. See app/logsetup.py. Read at startup — restart to change.
    log_level: str = Field(default="quiet")

    # Polling
    symbols: list[str] = Field(default_factory=lambda: ["SPX"])
    poll_interval_sec: int = Field(default=20)
    market_hours_tz: str = Field(default="America/New_York")
    market_open: str = Field(default="09:30")
    market_close: str = Field(default="16:00")

    # Strategy
    width_preferences: list[str] = Field(default_factory=lambda: ["balanced", "generous"])
    target_deltas: list[float] = Field(default_factory=lambda: [0.20, 0.30])
    composite_pick_top: int = Field(default=3)

    # Self-eval
    eval_window_min: int = Field(default=3)
    eval_rolling_window: int = Field(default=20)
    # Minimum graded outcomes before the bias-trust state leaves "calibrating"
    # and a win-rate is published (see docs/matrix_spec.md (Part II, spread-outcome eval)).
    eval_min_graded: int = Field(default=10)
    # How long the engine's top pick must HOLD before it counts as a real call.
    # The pick flickers — it can change and change back inside a minute — so a
    # run shorter than this is neither graded nor announced. One number, read by
    # both the win rate (db._EPISODE_CTE) and the Matrix pick_selected chip
    # (matrix_signals), so the product never posts a pick the score ignores.
    pick_min_dwell_polls: int = Field(default=3)
    pill_green_pct: float = Field(default=60.0)
    pill_red_pct: float = Field(default=40.0)
    neutral_band_pct: float = Field(default=0.05)
    regime_alert_consec_losses: int = Field(default=3)
    regime_clear_consec_wins: int = Field(default=2)

    # Storage
    db_path: str = Field(default="~/.edgelane/market.duckdb")

    # HTTP
    http_host: str = Field(default="127.0.0.1")
    http_port: int = Field(default=8788)
    cors_allow_origins: list[str] = Field(default_factory=lambda: [
        "http://localhost:5173",
        "http://127.0.0.1:5500",
        "null",
        # The private GEX provider's page origin (where the extension direct-POSTs
        # from) is added via the local config file, not hardcoded here.
    ])
    # Regex for the deployed frontends' EXACT production hosts. Matched in
    # addition to cors_allow_origins. No `edgelane[a-z0-9-]*` / preview
    # wildcards: vercel.app names are first-come, so a pattern lets anyone
    # register a matching project and call the API as a trusted origin.
    # The facades.trade alternation covers the parent portal's product
    # subdomains, which serve the same Vercel deployments under a custom domain.
    # Torque is absent on purpose: it has no public subdomain yet — add it here
    # at the same time as its DNS record.
    # Override/disable via CORS_ALLOW_ORIGIN_REGEX in the config (blank = off).
    cors_allow_origin_regex: str | None = Field(
        default=r"^https://(edgelane-matrix|edgelane-simmer)\.vercel\.app$|^https://(matrix|simmer)\.facades\.trade$")

    # WebSocket
    ws_heartbeat_sec: int = Field(default=30)

    # --- Auth (Supabase) + abuse protection ---
    # Master switch. When False (default — local dev / parity tests), all auth
    # dependencies pass through anonymously and rate limiting is off, so the
    # existing local flow is unchanged. Set AUTH_ENABLED=true in production.
    auth_enabled: bool = Field(default=False)
    # Supabase project (frontend handles signup/login; backend only verifies the
    # JWT the frontend attaches). service_key is server-only — bypasses RLS.
    supabase_url: str = Field(default="")
    supabase_jwt_secret: str = Field(default="")     # legacy HS256 projects only
    supabase_service_key: str = Field(default="")    # server-only; never shipped
    # Cloudflare Turnstile — verifies a real browser before minting an anon
    # teaser session token. Empty + auth_enabled=False → teaser open in dev.
    turnstile_secret: str = Field(default="")
    # Signs the short-lived anonymous teaser session tokens (spot/bias/walls).
    anon_session_secret: str = Field(default="")
    anon_session_ttl_sec: int = Field(default=1800)  # 30 min
    # Server-side secret for curl/testing — bypasses Turnstile + JWT. NEVER
    # shipped to a browser (kept in the gitignored config only).
    admin_api_token: str = Field(default="")
    # Per-session (authed user / anon session / IP) request budget.
    rate_limit_per_min: int = Field(default=120)
    # Tighter bound on /auth/* (login/signup/resend) — password brute-force, not
    # normal API traffic. Per client IP.
    rate_limit_auth_per_min: int = Field(default=10)
    rate_limit_window_sec: int = Field(default=60)

    # --- Support / contact form (Brevo email) ---
    # POST /contact stores the ticket (+ private-bucket attachment) then emails
    # support. support_email is the destination; from_email must be on a sending
    # domain authenticated in Brevo (facades.trade). If the transport or
    # support_email is blank the ticket is still saved — the email is just
    # logged, not sent (non-fatal).
    support_email: str = Field(default="")
    contact_from_email: str = Field(default="Facades <noreply@facades.trade>")
    contact_attachment_max_bytes: int = Field(default=5 * 1024 * 1024)   # 5 MB
    contact_bucket: str = Field(default="contact-attachments")
    # Transport: auto (SMTP if SMTP_HOST set, else Brevo), or force smtp|brevo.
    email_provider: str = Field(default="auto")
    # SMTP — any relay. For Brevo's, use smtp-relay.brevo.com:587 with an SMTP
    # key (xsmtpsib-…), which is NOT the v3 API key below. Leave SMTP_HOST blank
    # to send over Brevo's HTTP API instead.
    smtp_host: str = Field(default="")
    smtp_port: int = Field(default=587)
    smtp_user: str = Field(default="")
    smtp_password: str = Field(default="")
    smtp_starttls: bool = Field(default=True)   # 587 STARTTLS (set false only with SSL)
    smtp_use_ssl: bool = Field(default=False)   # implicit TLS on 465
    # Brevo v3 HTTP API key (xkeysib-…) — the same key and sending domain as
    # facades-portal, so both products send as the one Facades sender.
    brevo_api_key: str = Field(default="")
    # The sender of every Simmer email (user alerts and admin error notices). MUST be on the
    # Brevo-authenticated sending domain (facades.trade), same as
    # contact_from_email. The old default sent from a SECOND domain that was
    # never authenticated in Brevo, so Brevo rejected every readiness alert while
    # contact email kept working. The failure is silent from the app's side:
    # send_email just returns False.
    simmer_alert_from_email: str = Field(
        default="Facades - Simmer <noreply@facades.trade>")
    # Matrix's own sender (its daily summary email) — same authenticated domain,
    # Matrix-branded so it's never mistaken for another product's mail.
    matrix_from_email: str = Field(default="Facades Matrix <noreply@facades.trade>")
    # When the Matrix daily summary goes out, ET (after the close, once the last
    # picks have been graded).
    matrix_daily_summary_at: str = Field(default="16:15")
    # Base URL of the Simmer UI, for the "open in Simmer" link in alert emails.
    # The public hostname, not the raw Vercel URL it fronts.
    simmer_app_url: str = Field(default="https://simmer.facades.trade")

    # Dev override: keep polling even when market is closed (mock-mode dev)
    force_poll_when_closed: bool = Field(default=False)

    # Outside the regular session (Tradier calendar: holidays, half days) Matrix
    # fetches NOTHING (2026-12-20). display_when_closed: the UI keeps showing the
    # last session's snapshot (saved to disk at the close, loaded after a restart).
    # closed_display_interval_sec: how often the UI re-checks the backend then.
    display_when_closed: bool = Field(default=True)
    closed_display_interval_sec: int = Field(default=60)

    # --- Simmer sweep data provider ---
    # Which market-data source the Simmer 5-minute watcher sweep uses for
    # quote/expirations/chain/daily-bars. "tradier" (default) keeps today's
    # behavior; "yahoo" moves the sweep off Tradier's 120 req/min budget
    # (Matrix + Torque keep it) onto Yahoo's public endpoints — unofficial,
    # personal-use posture; see app/simmer_data_provider.py. Needs no key.
    simmer_data_provider: str = Field(default="tradier")

    # --- Simmer upstream contract (soljet-postiz posting pipeline) ---
    # Read-only API bearer token, SEPARATE from the user JWT / admin token. The
    # postiz poster mounts it from Secret Manager as `simmer-api-token`. Blank ⇒
    # the read-only /simmer/ready + /simmer/state/{sym} endpoints stay CLOSED
    # (401), so the surface is dark until a token is provisioned.
    simmer_api_token: str = Field(default="")
    # Pub/Sub state-transition events → topic `facades.ticker-events`, consumed by
    # the postiz pipeline. Best-effort and DARK by default (never breaks the
    # sweep); flip on only once the topic + publisher IAM binding exist and GCP
    # creds are mounted. `gcp_project` is also the Pub/Sub project.
    simmer_events_enabled: bool = Field(default=False)
    facades_events_topic: str = Field(default="facades.ticker-events")
    gcp_project: str = Field(default="")
    # Matrix → postiz integration (docs/matrix_spec.md). Its OWN topic
    # and token, separate from Simmer's. Same best-effort/dark-by-default posture.
    matrix_events_enabled: bool = Field(default=False)
    matrix_events_topic: str = Field(default="facades.matrix-events")
    # Bearer for the read-only /matrix/state + /matrix/snap endpoints (Secret
    # Manager `matrix-api-token`). Blank ⇒ those endpoints stay CLOSED (401).
    matrix_api_token: str = Field(default="")

    # --- Level Engine data feed (docs/matrix_spec.md (Level Engine) §3.2) ---
    # LEVEL_FEED_ENABLED: the poller also caches the normalised SPX chain and
    # rides SPY on the SPX quote call (one batched `markets/quotes`, no extra
    # request). Off ⇒ the poller behaves exactly as before.
    level_feed_enabled: bool = Field(default=False)
    # INTERNAL_FEED_TOKEN: shared secret the level-engine container presents as
    # `X-Internal-Token` on GET /internal/feed/{symbol}. Blank ⇒ the route 404s
    # for every request (fail closed). Secret — never logged or echoed.
    internal_feed_token: str = Field(default="", repr=False)

    # --- Matrix decision source (docs/matrix_spec.md (Level Engine) §3.4) ---
    # MATRIX_DECISION_SOURCE: `engine` (default) = today, byte-identical.
    # `levels` = EVERY decision Matrix shows or emits follows the level engine
    # (SPX only; revised §3.4): only SPX is polled; /snapshot's engine_pick and
    # strategies grid are the level pick / grid (nothing legacy shown, even
    # when the level engine is unreachable); signals / ledger / snap / email /
    # accuracy follow level grading; the poller stops capturing a gradable
    # legacy pick. The legacy engine stays a data service (spot / bias / walls
    # / the level feed). Helpers: app/level_view.py (levels_mode, …).
    # Unknown values fall back to `engine` with a warning.
    matrix_decision_source: str = Field(default="engine")
    # LEVEL_ENGINE_READ_URL: the level engine's READ listener (compose network
    # only). The /levels/* proxy and the pick swap call this base and nothing else.
    level_engine_read_url: str = Field(default="http://facades-levels-engine:8791")

    # --- Simmer news + sentiment (Phase 3a — see app/simmer_news.py) ---
    # Alpaca Market Data news (free with a paper account at alpaca.markets).
    # Both keys blank → the news refresh is a clean no-op with a data_quality
    # note (nothing breaks; sentiment fields stay NULL).
    alpaca_key_id: str = Field(default="")
    alpaca_secret_key: str = Field(default="")
    # Finnhub — secondary news source (fallback when Alpaca has nothing fresh).
    # Free key from finnhub.io. Empty = fallback disabled.
    finnhub_api_key: str = Field(default="")
    # Gemini headline scoring (aistudio.google.com). No key → headlines are
    # still ingested/deduped, just never scored (sentiment stays NULL, noted).
    gemini_api_key: str = Field(default="")
    # Scores are NOT reproducible across models — the model id is recorded on
    # every scored row. flash-lite is the cheapest with thinking off by default.
    gemini_model: str = Field(default="gemini-2.5-flash-lite")
    # OpenAI (overnight catalyst analyzer, docs/simmer_path_b_spec.md). No
    # key → the OpenAI provider is unavailable (factory returns None, logged).
    openai_api_key: str = Field(default="")
    # News layer, primary→fallback (both swappable). PRIMARY:
    #   finnhub (default; per-symbol company-news, fresh + symbol-specific),
    #   alpaca (batch, needs the keys above), rss (keyless wire firehose), off.
    simmer_news_provider: str = Field(default="finnhub")
    # SECONDARY, merged in when the primary is thin for a symbol (see the
    # per-symbol escalation in simmer_news.refresh_news): finnhub | alpaca | rss |
    # none. Default alpaca (complements finnhub's coverage).
    simmer_news_fallback: str = Field(default="alpaca")
    # Future-earnings-DATE source (the SEC feed only confirms PAST earnings).
    # yahoo (reuses the Simmer data provider's crumb session, no key), nasdaq
    # (free but undocumented/grey-ToS and often blocked), off (default —
    # earnings mode stays dormant). Powers the card's earnings toggle + the
    # catalyst window.
    simmer_earnings_provider: str = Field(default="off")

    # Torque Reflex ingestion (facades-news-reactor webhook). Off by
    # default — see docs/torque_spec.md "Reflex signal ingestion". The endpoint always
    # accepts the POST regardless of this flag (so the sender doesn't need to
    # know Torque's mode); when false it logs-and-drops instead of executing.
    accept_reflex_signals: bool = Field(default=False)
    reflex_signal_quantity: int = Field(default=1)
    # Shared HMAC secret authenticating the webhook caller — this endpoint
    # places real trades, so it fails CLOSED (401) whenever this is unset,
    # never open-to-anyone. See require_reflex_signal_auth in routes/torque.py.
    reflex_webhook_secret: str = Field(default="")
    # Backstop rate cap on signal-driven orders, independent of everything
    # else (auth, entitlement, idempotency) — a compromised secret or a
    # runaway sender still can't place unbounded orders.
    reflex_signal_max_per_window: int = Field(default=10)
    reflex_signal_rate_window_sec: int = Field(default=3600)
    # An entry signal whose `generated_at` is older than this (or missing /
    # unparseable) when it arrives is dropped as stale — a queued, retried or
    # backfilled signal must never trade as if it were current. Cancels are
    # exempt: unwinding late is still risk-reducing.
    reflex_signal_max_age_sec: int = Field(default=180)
    # Same-contract rejection: how many later expiries to walk (one at a time)
    # looking for one without a conflicting open bracket before giving up.
    reflex_signal_max_expiry_retries: int = Field(default=1)
    # Entry step-up for Reflex orders: placed at mid, and if not filled
    # after REFLEX_SIGNAL_ENTRY_STEP_SEC it's re-placed one price step higher, up
    # to REFLEX_SIGNAL_ENTRY_STEPS times (never above the ask); still unfilled
    # after the last step → cancelled. 0 steps = off (rest at mid).
    reflex_signal_entry_steps: int = Field(default=5)
    reflex_signal_entry_step_sec: float = Field(default=5.0)
    # How often each backend container re-reads public.torque_tickers_setup (s).
    # An edit in the table reaches every container within this window.
    torque_tickers_refresh_sec: int = Field(default=60)
    # Torque's trading window (ET, "HH:MM-HH:MM") and the tickers whose options
    # the broker trades outside the regular 09:30-16:00 session (Tradier: 07:30
    # pre, to 16:15 post). Inside the window but outside the regular session
    # only TORQUE_EXTENDED_HOURS_TICKERS can trade. On an early-close day the
    # window ends the same distance after the close (13:00 -> 13:15). Pushed to
    # public.app_config by `make db-push`; the backend reads them from there and
    # falls back to these values (see routes/torque.py torque_hours).
    # Stop-loss / take-profit % for entries placed in the extended session
    # (global; a ticker's ext_stop_loss_pct / ext_close_target_pct row values
    # win). Blank = the regular-hours default for the ticker. Pushed to
    # public.app_config by `make db-push`; read from there first. Seeded at
    # 10% stop / 15% target.
    torque_ext_stop_loss_pct: str = Field(default="10")
    torque_ext_close_target_pct: str = Field(default="15")
    # Torque page alert when a Reflex signal arrives — one per
    # signal, a different tone for accepted / refused / cancel. Style: fanfare
    # (rising four-note), siren (two-tone sweep), chime (bright bell triad),
    # klaxon (square-wave horn), arcade (fast 8-bit arpeggio), off. Volume 0-1.
    # Max cost of ONE Reflex entry (limit × 100 × quantity), in $. Global default;
    # a broker account can override it (torque_account_settings). Pushed to
    # app_config by make db-push and read from there first.
    torque_reflex_max_trade_usd: float = Field(default=500.0)
    # Reflex strength sizing (docs/torque_spec.md "Strength sizing…" step 1). Global
    # defaults, mirrored to app_config by make db-push; per-account overrides in
    # torque_account_settings. qty_strong None = strong entries get the normal size.
    reflex_qty_strong: int | None = Field(default=None, ge=1, le=20)
    reflex_strong_min_conf: float = Field(default=0.70, ge=0.0, le=1.0)
    # Reflex entry hold (proposal §D8), global default; per ticker reflex_hold
    # in torque_tickers_setup wins. Mirrored to app_config by make db-push.
    reflex_hold: bool = Field(default=False)
    # Share (%) of the hold's discount given back so a near miss still fills (0 = full discount).
    reflex_hold_cushion_pct: float = Field(default=25.0, ge=0.0, le=90.0)
    # Global hold wait (s); a ticker's own reflex_hold_sec wins.
    reflex_hold_sec: int = Field(default=180, ge=10, le=1800)
    # Step-up entries may go at most this % above their first price (plus the $ max per contract).
    reflex_max_chase_pct: float = Field(default=25.0, ge=1.0, le=100.0)
    torque_reflex_alert: str = Field(default="fanfare")
    torque_reflex_alert_volume: float = Field(default=0.8)
    torque_trading_hours: str = Field(default="07:30-16:15")
    # Daily broker options pause (ET); the stop guardian doesn't act inside it.
    torque_options_pause: str = Field(default="09:25-09:30")
    torque_extended_hours_tickers: str = Field(default=(
        "AAPL,AMD,AMZN,AVGO,BABA,BAC,F,GOOG,GOOGL,HOOD,INTC,META,MRVL,MSFT,MU,NFLX,"
        "NOK,NVDA,ORCL,PFE,PLTR,SNDK,TSLA,TSM,GLD,IWM,QQQ,SPY"))
    # Stop guardian (app/torque_guardian.py): enforces stop-loss on every open
    # position in Torque tickers, whoever placed it. OFF by default: the
    # production compose file turns it on with the GUARDIAN_ENABLED env var
    # (which overrides this file), so a local `make run` / `run-dev` sharing
    # the same config never runs a second guardian. Even when on, DEVMODE
    # guards sandbox accounts only, and a Supabase lease lets one container act.
    guardian_enabled: bool = Field(default=False)
    guardian_interval_sec: float = Field(default=10.0)
    # Past the stop with a broker-held stop resting that hasn't filled for this
    # long → the guardian cancels it and runs its own exit ladder.
    guardian_takeover_sec: float = Field(default=10.0)

    # Same, for Simmer's public.simmer_tickers_setup + simmer_engine_settings.
    simmer_setup_refresh_sec: int = Field(default=60)

    # Overnight movers (docs/simmer_path_b_spec.md §C). Master kill-switch
    # for the 09:25 RelativeQs import + the premium-decision analyzer. The base
    # URL is normally read from public.app_config (relativeqs_api_base); this is
    # a fallback for local/dev.
    relativeqs_overnight_enabled: bool = Field(default=True)
    relativeqs_api_base: str = Field(default="")
    # Simmer live trading (docs/simmer_path_b_spec.md §10). SnapTrade app keys
    # (the same app as Reflex, so a broker linked there shows up here); gitignored config only.
    snaptrade_client_id: str = Field(default="")
    snaptrade_consumer_key: str = Field(default="")
    # Signed-in users who see the house broker (comma-separated Supabase user ids).
    simmer_admin_user_ids: str = Field(default="")
    # Master switch for real orders from Simmer; off = selections and tests only.
    simmer_live_orders: bool = Field(default=False)   # real-money orders: off unless the config says on

    # Path A (app/path_a, docs/simmer_path_a_spec.md Part I). All optional, all off
    # by default; secrets are repr=False and never logged.
    #   PATH_A_WEBHOOK_SECRETS  "source:SECRET,other:SECRET2" — HMAC per webhook source
    #   PATH_A_STREAM_SOURCE    off (webhook-only, default) | reflex_relay | tradier
    #   PATH_A_TRADIER_STREAM_TOKEN + PATH_A_STREAM_SEPARATE_ACCOUNT=true — the
    #     dedicated stream token, on a Tradier user separate from Reflex's/EdgeLane's
    path_a_webhook_secrets: str = Field(default="", repr=False)
    path_a_stream_source: str = Field(default="off")
    path_a_relay_url: str = Field(default="")
    path_a_relay_key: str = Field(default="", repr=False)
    path_a_tradier_stream_token: str = Field(default="", repr=False)
    path_a_stream_separate_account: bool = Field(default=False)
    # Path A2 listeners (spec §18). All optional; a missing key turns that part off.
    #   OPENROUTER_API_KEY  free/paid LLM tiers (no key → Gemini for every judgement)
    #   X_API_KEY / X_API_SECRET  the X app's consumer key/secret (mints the app-only
    #     bearer token); X_BEARER_TOKEN if one is issued directly. Filtered stream only.
    openrouter_api_key: str = Field(default="", repr=False)
    x_api_key: str = Field(default="", repr=False)
    x_api_secret: str = Field(default="", repr=False)
    x_bearer_token: str = Field(default="", repr=False)
    #   GITHUB_TOKEN  optional, for the repo watch (spec "Future listeners", FL-1): a
    #     read-only token with no permissions. Public data needs none, but without one
    #     GitHub allows 60 requests an hour.
    github_token: str = Field(default="", repr=False)
    # Path A2 market desk publisher (spec §18.11): one message per market/sector-moving
    # post from a global account, to a Pub/Sub topic other apps may subscribe to.
    # Off by default; needs GCP_PROJECT and roles/pubsub.publisher on the topic.
    market_movers_enabled: bool = Field(default=False)
    market_movers_topic: str = Field(default="facades.market-movers")

    # GEX weighting for the Tradier fallback walls (no external feed):
    #   "oi"     -> gamma × open_interest  (resting positioning; default)
    #   "volume" -> gamma × volume         (today's traded gamma; closer to the
    #               flow-based provider levels for 0DTE)
    gex_source: str = Field(default="oi")

    # --- Derived helpers ---
    @property
    def symbols_list(self) -> list[str]:
        return list(self.symbols)

    @property
    def width_preferences_list(self) -> list[str]:
        return list(self.width_preferences)

    @property
    def active_tradier_token(self) -> str:
        if self.devmode or self.tradier_env == "sandbox":
            return self.tradier_token_sandbox or self.tradier_token
        return self.tradier_token

    @property
    def active_account_id(self) -> str:
        """Return the account_id matching the active env. Empty string when
        not configured — main.py lifespan will then auto-resolve via
        /v1/user/profile and cache the result on app.state.tradier_account_id."""
        if self.devmode or self.tradier_env == "sandbox":
            return self.tradier_account_id_sandbox or self.tradier_account_id
        return self.tradier_account_id

    @property
    def tradier_base_url(self) -> str:
        if self.devmode or self.tradier_env == "sandbox":
            return "https://sandbox.tradier.com"
        return "https://api.tradier.com"

    @property
    def db_path_expanded(self) -> Path:
        """Resolve DB_PATH and inject an env suffix so sandbox/prod/mock
        data never co-mingle.

        Example: DB_PATH=~/.edgelane/market.duckdb yields
          - market-prod.duckdb     (live production)
          - market-sandbox.duckdb  (DEVMODE=true or TRADIER_ENV=sandbox)
          - market-mock.duckdb     (no token)
          - market-live_forced.duckdb (FORCE_POLL_WHEN_CLOSED override)

        Flipping DEVMODE in the config automatically routes to a fresh DB,
        so the rolling accuracy pill measures only outcomes from the env
        you're actually polling. No manual pre-seeding required.
        """
        base = Path(os.path.expanduser(self.db_path))
        # The Simmer service (EDGELANE_ROLE=simmer) keeps its DuckDB tables in
        # its own file — DuckDB allows one writing process per file. `all` and
        # `core` keep the original name (docs/simmer_path_a_spec.md §12.5).
        from .role import current as _role
        if _role() == "simmer":
            base = base.with_name(f"{base.stem}-simmer{base.suffix}")
        env_tag = {
            'mock':         'mock',
            'live':         'prod',
            'live_dev':     'sandbox',
            'live_forced':  'prod',  # forced off-hours on prod is still prod data
        }.get(self.tradier_mode, 'unknown')
        if base.suffix:
            return base.with_name(f"{base.stem}-{env_tag}{base.suffix}")
        return base.with_name(f"{base.name}-{env_tag}")

    @property
    def tradier_mode(self) -> str:
        if not self.active_tradier_token:
            return "mock"
        if self.force_poll_when_closed:
            return "live_forced"
        if self.devmode:
            return "live_dev"
        return "live"

    @property
    def should_poll_when_market_closed(self) -> bool:
        if self.force_poll_when_closed:
            return True
        if self.devmode:
            return True
        if not self.active_tradier_token:
            return True
        return False


_DECISION_SOURCES = ("engine", "levels")


def _decision_source(value: str) -> str:
    """MATRIX_DECISION_SOURCE ∈ engine|levels; anything else → engine (+ warning)."""
    v = (value or "").strip().lower()
    if v in _DECISION_SOURCES:
        return v
    if not v:
        return "engine"
    logging.getLogger("edgelane.market.config").warning(
        "MATRIX_DECISION_SOURCE=%r is not one of %s — using 'engine'", value, _DECISION_SOURCES)
    return "engine"


def _coerce(raw: dict[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}

    if "TRADIER_TOKEN" in raw:               out["tradier_token"] = raw["TRADIER_TOKEN"]
    if "TRADIER_TOKEN_SANDBOX" in raw:       out["tradier_token_sandbox"] = raw["TRADIER_TOKEN_SANDBOX"]
    if "TRADIER_ENV" in raw:                 out["tradier_env"] = raw["TRADIER_ENV"].lower().strip()
    if "TRADIER_ACCOUNT_ID" in raw:          out["tradier_account_id"] = raw["TRADIER_ACCOUNT_ID"].strip()
    if "TRADIER_ACCOUNT_ID_SANDBOX" in raw:  out["tradier_account_id_sandbox"] = raw["TRADIER_ACCOUNT_ID_SANDBOX"].strip()
    if "DEVMODE" in raw:                     out["devmode"] = raw["DEVMODE"].strip().lower() in ("true", "1", "yes", "on")
    if "LOG_LEVEL" in raw:                   out["log_level"] = raw["LOG_LEVEL"].strip().lower()

    if "SYMBOLS" in raw:
        out["symbols"] = [s.strip().upper() for s in raw["SYMBOLS"].split(",") if s.strip()]
    if "POLL_INTERVAL_SEC" in raw:           out["poll_interval_sec"] = int(raw["POLL_INTERVAL_SEC"])
    if "MARKET_HOURS_TZ" in raw:             out["market_hours_tz"] = raw["MARKET_HOURS_TZ"]
    if "MARKET_OPEN" in raw:                 out["market_open"] = raw["MARKET_OPEN"]
    if "MARKET_CLOSE" in raw:                out["market_close"] = raw["MARKET_CLOSE"]

    if "WIDTH_PREFERENCES" in raw:
        out["width_preferences"] = [s.strip().lower() for s in raw["WIDTH_PREFERENCES"].split(",") if s.strip()]
    if "TARGET_DELTAS" in raw:
        out["target_deltas"] = [float(s.strip()) for s in raw["TARGET_DELTAS"].split(",") if s.strip()]
    if "COMPOSITE_PICK_TOP" in raw:          out["composite_pick_top"] = int(raw["COMPOSITE_PICK_TOP"])

    if "EVAL_WINDOW_MIN" in raw:             out["eval_window_min"] = int(raw["EVAL_WINDOW_MIN"])
    if "EVAL_ROLLING_WINDOW" in raw:         out["eval_rolling_window"] = int(raw["EVAL_ROLLING_WINDOW"])
    if "EVAL_MIN_GRADED" in raw:             out["eval_min_graded"] = int(raw["EVAL_MIN_GRADED"])
    if "PICK_MIN_DWELL_POLLS" in raw:        out["pick_min_dwell_polls"] = int(raw["PICK_MIN_DWELL_POLLS"])
    if "PILL_GREEN_PCT" in raw:              out["pill_green_pct"] = float(raw["PILL_GREEN_PCT"])
    if "PILL_RED_PCT" in raw:                out["pill_red_pct"] = float(raw["PILL_RED_PCT"])
    if "NEUTRAL_BAND_PCT" in raw:            out["neutral_band_pct"] = float(raw["NEUTRAL_BAND_PCT"])
    if "REGIME_ALERT_CONSEC_LOSSES" in raw:
        out["regime_alert_consec_losses"] = int(raw["REGIME_ALERT_CONSEC_LOSSES"])
    if "REGIME_CLEAR_CONSEC_WINS" in raw:
        out["regime_clear_consec_wins"] = int(raw["REGIME_CLEAR_CONSEC_WINS"])

    if "DB_PATH" in raw:                     out["db_path"] = raw["DB_PATH"]
    if "HTTP_HOST" in raw:                   out["http_host"] = raw["HTTP_HOST"]
    if "HTTP_PORT" in raw:                   out["http_port"] = int(raw["HTTP_PORT"])
    if "CORS_ALLOW_ORIGINS" in raw:
        out["cors_allow_origins"] = [s.strip() for s in raw["CORS_ALLOW_ORIGINS"].split(",") if s.strip()]
    if "CORS_ALLOW_ORIGIN_REGEX" in raw:
        # Blank value explicitly disables the regex fallback.
        out["cors_allow_origin_regex"] = raw["CORS_ALLOW_ORIGIN_REGEX"].strip() or None
    if "WS_HEARTBEAT_SEC" in raw:            out["ws_heartbeat_sec"] = int(raw["WS_HEARTBEAT_SEC"])

    if "AUTH_ENABLED" in raw:
        out["auth_enabled"] = raw["AUTH_ENABLED"].strip().lower() in ("true", "1", "yes", "on")
    if "SUPABASE_URL" in raw:                out["supabase_url"] = raw["SUPABASE_URL"].strip()
    if "SUPABASE_JWT_SECRET" in raw:         out["supabase_jwt_secret"] = raw["SUPABASE_JWT_SECRET"].strip()
    if "SUPABASE_SERVICE_KEY" in raw:        out["supabase_service_key"] = raw["SUPABASE_SERVICE_KEY"].strip()
    if "TURNSTILE_SECRET" in raw:            out["turnstile_secret"] = raw["TURNSTILE_SECRET"].strip()
    if "ANON_SESSION_SECRET" in raw:         out["anon_session_secret"] = raw["ANON_SESSION_SECRET"].strip()
    if "ANON_SESSION_TTL_SEC" in raw:        out["anon_session_ttl_sec"] = int(raw["ANON_SESSION_TTL_SEC"])
    if "ADMIN_API_TOKEN" in raw:             out["admin_api_token"] = raw["ADMIN_API_TOKEN"].strip()
    if "RATE_LIMIT_PER_MIN" in raw:          out["rate_limit_per_min"] = int(raw["RATE_LIMIT_PER_MIN"])
    if "RATE_LIMIT_AUTH_PER_MIN" in raw:     out["rate_limit_auth_per_min"] = int(raw["RATE_LIMIT_AUTH_PER_MIN"])
    if "RATE_LIMIT_WINDOW_SEC" in raw:       out["rate_limit_window_sec"] = int(raw["RATE_LIMIT_WINDOW_SEC"])

    if "SUPPORT_EMAIL" in raw:               out["support_email"] = raw["SUPPORT_EMAIL"].strip()
    if "CONTACT_FROM_EMAIL" in raw:          out["contact_from_email"] = raw["CONTACT_FROM_EMAIL"].strip()
    if "CONTACT_ATTACHMENT_MAX_BYTES" in raw:
        out["contact_attachment_max_bytes"] = int(raw["CONTACT_ATTACHMENT_MAX_BYTES"])
    if "CONTACT_BUCKET" in raw:              out["contact_bucket"] = raw["CONTACT_BUCKET"].strip()
    if "EMAIL_PROVIDER" in raw:              out["email_provider"] = raw["EMAIL_PROVIDER"].strip().lower()
    if "SMTP_HOST" in raw:                   out["smtp_host"] = raw["SMTP_HOST"].strip()
    if "SMTP_PORT" in raw:                   out["smtp_port"] = int(raw["SMTP_PORT"])
    if "SMTP_USER" in raw:                   out["smtp_user"] = raw["SMTP_USER"].strip()
    if "SMTP_PASSWORD" in raw:               out["smtp_password"] = raw["SMTP_PASSWORD"]
    if "SMTP_STARTTLS" in raw:
        out["smtp_starttls"] = raw["SMTP_STARTTLS"].strip().lower() in ("true", "1", "yes", "on")
    if "SMTP_USE_SSL" in raw:
        out["smtp_use_ssl"] = raw["SMTP_USE_SSL"].strip().lower() in ("true", "1", "yes", "on")
    if "BREVO_API_KEY" in raw:               out["brevo_api_key"] = raw["BREVO_API_KEY"].strip()
    if "SIMMER_ALERT_FROM_EMAIL" in raw:     out["simmer_alert_from_email"] = raw["SIMMER_ALERT_FROM_EMAIL"].strip()
    if "MATRIX_FROM_EMAIL" in raw:           out["matrix_from_email"] = raw["MATRIX_FROM_EMAIL"].strip()
    if "MATRIX_DAILY_SUMMARY_AT" in raw:     out["matrix_daily_summary_at"] = raw["MATRIX_DAILY_SUMMARY_AT"].strip()
    if "SIMMER_APP_URL" in raw:              out["simmer_app_url"] = raw["SIMMER_APP_URL"].strip().rstrip("/")

    if "FORCE_POLL_WHEN_CLOSED" in raw:
        out["force_poll_when_closed"] = raw["FORCE_POLL_WHEN_CLOSED"].strip().lower() in ("true", "1", "yes", "on")
    if "DISPLAY_WHEN_CLOSED" in raw:
        out["display_when_closed"] = raw["DISPLAY_WHEN_CLOSED"].strip().lower() in ("true", "1", "yes", "on")
    if "CLOSED_DISPLAY_INTERVAL_SEC" in raw:
        out["closed_display_interval_sec"] = int(raw["CLOSED_DISPLAY_INTERVAL_SEC"])

    if "SIMMER_DATA_PROVIDER" in raw:
        v = raw["SIMMER_DATA_PROVIDER"].strip().lower()
        out["simmer_data_provider"] = v if v in ("tradier", "yahoo") else "tradier"

    if "SIMMER_API_TOKEN" in raw:            out["simmer_api_token"] = raw["SIMMER_API_TOKEN"].strip()
    if "SIMMER_EVENTS_ENABLED" in raw:
        out["simmer_events_enabled"] = raw["SIMMER_EVENTS_ENABLED"].strip().lower() in ("true", "1", "yes", "on")
    if "FACADES_EVENTS_TOPIC" in raw:        out["facades_events_topic"] = raw["FACADES_EVENTS_TOPIC"].strip()
    if "GCP_PROJECT" in raw:                 out["gcp_project"] = raw["GCP_PROJECT"].strip()
    if "MATRIX_EVENTS_ENABLED" in raw:
        out["matrix_events_enabled"] = raw["MATRIX_EVENTS_ENABLED"].strip().lower() in ("true", "1", "yes", "on")
    if "MATRIX_EVENTS_TOPIC" in raw:         out["matrix_events_topic"] = raw["MATRIX_EVENTS_TOPIC"].strip()
    if "MATRIX_API_TOKEN" in raw:            out["matrix_api_token"] = raw["MATRIX_API_TOKEN"].strip()
    if "LEVEL_FEED_ENABLED" in raw:
        out["level_feed_enabled"] = raw["LEVEL_FEED_ENABLED"].strip().lower() in ("true", "1", "yes", "on")
    if "INTERNAL_FEED_TOKEN" in raw:         out["internal_feed_token"] = raw["INTERNAL_FEED_TOKEN"].strip()
    if "MATRIX_DECISION_SOURCE" in raw:
        out["matrix_decision_source"] = _decision_source(raw["MATRIX_DECISION_SOURCE"])
    if raw.get("LEVEL_ENGINE_READ_URL", "").strip():
        out["level_engine_read_url"] = raw["LEVEL_ENGINE_READ_URL"].strip().rstrip("/")

    if "ALPACA_KEY_ID" in raw:               out["alpaca_key_id"] = raw["ALPACA_KEY_ID"].strip()
    if "ALPACA_SECRET_KEY" in raw:           out["alpaca_secret_key"] = raw["ALPACA_SECRET_KEY"].strip()
    if "FINNHUB_API_KEY" in raw:             out["finnhub_api_key"] = raw["FINNHUB_API_KEY"].strip()
    if "GEMINI_API_KEY" in raw:              out["gemini_api_key"] = raw["GEMINI_API_KEY"].strip()
    if "OPENAI_API_KEY" in raw:              out["openai_api_key"] = raw["OPENAI_API_KEY"].strip()
    if "GEMINI_MODEL" in raw:
        v = raw["GEMINI_MODEL"].strip()
        if v:
            out["gemini_model"] = v
    if "SIMMER_NEWS_PROVIDER" in raw:
        v = raw["SIMMER_NEWS_PROVIDER"].strip().lower()
        out["simmer_news_provider"] = v if v in ("finnhub", "alpaca", "rss", "off") else "finnhub"
    if "SIMMER_NEWS_FALLBACK" in raw:
        v = raw["SIMMER_NEWS_FALLBACK"].strip().lower()
        out["simmer_news_fallback"] = v if v in ("finnhub", "alpaca", "rss", "none") else "alpaca"
    if "SIMMER_EARNINGS_PROVIDER" in raw:
        v = raw["SIMMER_EARNINGS_PROVIDER"].strip().lower()
        out["simmer_earnings_provider"] = v if v in ("off", "yahoo", "nasdaq") else "off"

    # Reflex keys were named after the sender's repo (news-reactor) before
    # 2026-12; an old config file keeps working — a new key always wins.
    for _old, _new in _REFLEX_KEY_RENAMES.items():
        if _new not in raw and _old in raw:
            raw[_new] = raw[_old]
    if "ACCEPT_REFLEX_SIGNALS" in raw:
        out["accept_reflex_signals"] = raw["ACCEPT_REFLEX_SIGNALS"].strip().lower() in ("true", "1", "yes", "on")
    if "REFLEX_SIGNAL_QUANTITY" in raw:
        out["reflex_signal_quantity"] = int(raw["REFLEX_SIGNAL_QUANTITY"])
    if "REFLEX_WEBHOOK_SECRET" in raw:
        out["reflex_webhook_secret"] = raw["REFLEX_WEBHOOK_SECRET"]
    if "REFLEX_SIGNAL_MAX_PER_WINDOW" in raw:
        out["reflex_signal_max_per_window"] = int(raw["REFLEX_SIGNAL_MAX_PER_WINDOW"])
    if "REFLEX_SIGNAL_RATE_WINDOW_SEC" in raw:
        out["reflex_signal_rate_window_sec"] = int(raw["REFLEX_SIGNAL_RATE_WINDOW_SEC"])
    if "REFLEX_SIGNAL_MAX_AGE_SEC" in raw:
        out["reflex_signal_max_age_sec"] = int(raw["REFLEX_SIGNAL_MAX_AGE_SEC"])
    if "REFLEX_SIGNAL_MAX_EXPIRY_RETRIES" in raw:
        out["reflex_signal_max_expiry_retries"] = int(raw["REFLEX_SIGNAL_MAX_EXPIRY_RETRIES"])
    if "REFLEX_SIGNAL_ENTRY_STEPS" in raw:
        out["reflex_signal_entry_steps"] = int(raw["REFLEX_SIGNAL_ENTRY_STEPS"])
    if "REFLEX_SIGNAL_ENTRY_STEP_SEC" in raw:
        out["reflex_signal_entry_step_sec"] = float(raw["REFLEX_SIGNAL_ENTRY_STEP_SEC"])
    if "TORQUE_TICKERS_REFRESH_SEC" in raw:
        out["torque_tickers_refresh_sec"] = int(raw["TORQUE_TICKERS_REFRESH_SEC"])
    if raw.get("REFLEX_QTY_STRONG", "").strip():
        out["reflex_qty_strong"] = int(raw["REFLEX_QTY_STRONG"])
    if raw.get("REFLEX_MAX_CHASE_PCT", "").strip():
        try:
            v = float(raw["REFLEX_MAX_CHASE_PCT"].strip().rstrip("%"))
            if 1 <= v <= 100:
                out["reflex_max_chase_pct"] = v
        except ValueError:
            pass                      # keep the default (25) rather than fail startup
    if raw.get("REFLEX_HOLD_SEC", "").strip():
        try:
            v = int(raw["REFLEX_HOLD_SEC"].strip())
            if 10 <= v <= 1800:
                out["reflex_hold_sec"] = v
        except ValueError:
            pass                      # keep the default (180) rather than fail startup
    if raw.get("REFLEX_HOLD_CUSHION_PCT", "").strip():
        try:
            v = float(raw["REFLEX_HOLD_CUSHION_PCT"].strip().rstrip("%"))
            if 0 <= v <= 90:
                out["reflex_hold_cushion_pct"] = v
        except ValueError:
            pass                      # keep the default (25) rather than fail startup
    if raw.get("REFLEX_HOLD", "").strip():
        out["reflex_hold"] = raw["REFLEX_HOLD"].strip().lower() in ("true", "1", "yes", "on")
    if raw.get("REFLEX_STRONG_MIN_CONF", "").strip():
        out["reflex_strong_min_conf"] = float(raw["REFLEX_STRONG_MIN_CONF"])
    if raw.get("TORQUE_REFLEX_MAX_TRADE_USD", "").strip():
        out["torque_reflex_max_trade_usd"] = float(raw["TORQUE_REFLEX_MAX_TRADE_USD"])
    if raw.get("TORQUE_REFLEX_ALERT", "").strip():
        out["torque_reflex_alert"] = raw["TORQUE_REFLEX_ALERT"].strip().lower()
    if raw.get("TORQUE_REFLEX_ALERT_VOLUME", "").strip():
        out["torque_reflex_alert_volume"] = max(0.0, min(1.0, float(raw["TORQUE_REFLEX_ALERT_VOLUME"])))
    for _k in ("TORQUE_TRADING_HOURS", "TORQUE_EXTENDED_HOURS_TICKERS", "TORQUE_OPTIONS_PAUSE",
               "TORQUE_EXT_STOP_LOSS_PCT", "TORQUE_EXT_CLOSE_TARGET_PCT"):
        if raw.get(_k, "").strip():
            out[_k.lower()] = raw[_k].strip()
    if "GUARDIAN_ENABLED" in raw:
        out["guardian_enabled"] = raw["GUARDIAN_ENABLED"].strip().lower() in ("true", "1", "yes", "on")
    if "GUARDIAN_INTERVAL_SEC" in raw:
        out["guardian_interval_sec"] = float(raw["GUARDIAN_INTERVAL_SEC"])
    if "GUARDIAN_TAKEOVER_SEC" in raw:
        out["guardian_takeover_sec"] = float(raw["GUARDIAN_TAKEOVER_SEC"])
    if "SIMMER_SETUP_REFRESH_SEC" in raw:
        out["simmer_setup_refresh_sec"] = int(raw["SIMMER_SETUP_REFRESH_SEC"])
    if "RELATIVEQS_OVERNIGHT_ENABLED" in raw:
        out["relativeqs_overnight_enabled"] = raw["RELATIVEQS_OVERNIGHT_ENABLED"].strip().lower() in ("true", "1", "yes", "on")
    if "RELATIVEQS_API_BASE" in raw:
        out["relativeqs_api_base"] = raw["RELATIVEQS_API_BASE"].strip()
    for _k in ("SNAPTRADE_CLIENT_ID", "SNAPTRADE_CONSUMER_KEY", "SIMMER_ADMIN_USER_IDS"):
        if _k in raw:
            out[_k.lower()] = raw[_k].strip()
    if "SIMMER_LIVE_ORDERS" in raw:
        out["simmer_live_orders"] = raw["SIMMER_LIVE_ORDERS"].strip().lower() in ("true", "1", "yes", "on")
    for _k in ("PATH_A_WEBHOOK_SECRETS", "PATH_A_RELAY_URL", "PATH_A_RELAY_KEY",
               "PATH_A_TRADIER_STREAM_TOKEN",
               # Path A2 listeners (spec §18) — additive, listen team B
               "OPENROUTER_API_KEY", "X_API_KEY", "X_API_SECRET", "X_BEARER_TOKEN",
               "GITHUB_TOKEN"):
        if _k in raw:
            out[_k.lower()] = raw[_k].strip()
    if "PATH_A_STREAM_SOURCE" in raw:
        v = raw["PATH_A_STREAM_SOURCE"].strip().lower()
        out["path_a_stream_source"] = v if v in ("off", "reflex_relay", "tradier") else "off"
    if "PATH_A_STREAM_SEPARATE_ACCOUNT" in raw:
        out["path_a_stream_separate_account"] = raw["PATH_A_STREAM_SEPARATE_ACCOUNT"].strip().lower() in ("true", "1", "yes", "on")
    if "MARKET_MOVERS_ENABLED" in raw:
        out["market_movers_enabled"] = raw["MARKET_MOVERS_ENABLED"].strip().lower() in ("true", "1", "yes", "on")
    if "MARKET_MOVERS_TOPIC" in raw:
        out["market_movers_topic"] = raw["MARKET_MOVERS_TOPIC"].strip()

    if "GEX_SOURCE" in raw:
        v = raw["GEX_SOURCE"].strip().lower()
        out["gex_source"] = "volume" if v == "volume" else "oi"

    return out


def load_settings(path: Path | str | None = None) -> Settings:
    if path is None:
        env_path = os.environ.get("EDGELANE_MARKET_CONFIG")
        path = Path(env_path) if env_path else _DEFAULT_CONFIG
    p = Path(path)
    if not p.is_file():
        return Settings()
    raw = _parse_config_file(p)
    # Deploy-time switches that must NOT come from the shared config file
    # (local dev and the production container read the same file).
    if os.environ.get("GUARDIAN_ENABLED"):
        raw["GUARDIAN_ENABLED"] = os.environ["GUARDIAN_ENABLED"]
    return Settings(**_coerce(raw))


_cached: Settings | None = None


def get_settings() -> Settings:
    global _cached
    if _cached is None:
        _cached = load_settings()
    return _cached

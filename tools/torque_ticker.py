#!/usr/bin/env python3
"""Show / edit rows of public.torque_tickers_setup (Torque's per-ticker setup).

Every column of a row can be set. Changes reach every backend container within
TORQUE_TICKERS_REFRESH_SEC (default 60s) — no restart, no redeploy.

  python3 tools/torque_ticker.py show                       # every ticker, key columns
  python3 tools/torque_ticker.py show QQQ                   # one row, every column
  python3 tools/torque_ticker.py set QQQ stop_loss_default=50 close_target_default=40
  python3 tools/torque_ticker.py set QQQ stop_loss_default=null      # back to the code default
  python3 tools/torque_ticker.py set XLE tp=15 sl=40                 # aliases of the two columns above
  python3 tools/torque_ticker.py set XLE reflex=off                  # refuse Reflex entries on XLE
  python3 tools/torque_ticker.py set NVDA --create tick=0.05 yahoo_symbol=NVDA sort_order=110
  add -n / --dry-run to preview the SQL, -y / --yes to skip the confirmation.

Driven by:  make torque-ticker [T=QQQ] [SET="col=val col=val"] [CREATE=1] [ARGS=-y]

Values are typed from the column, never passed through as raw SQL:
  numeric/integer  a number (range-checked for the % and price-step columns), or null
  boolean          true / false
  jsonb            JSON, e.g. offsets='{"vertical":{"anchor":1,"width":5}}'
  text[]           comma list, e.g. allowed_roots=DJXW,DJX   (or null)
  text             anything (notes, yahoo_symbol)
`null` is accepted only on nullable columns; ticker / created_at / updated_at
are not editable (updated_at is maintained by the table's trigger).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import supabase_admin as sa  # noqa: E402  (load_env, run_sql, render)

TABLE = "public.torque_tickers_setup"
_TICKER = re.compile(r"^[A-Z][A-Z0-9.]{0,9}$")
_LOCKED = {"ticker", "created_at", "updated_at"}
# Sanity ranges (inclusive) — the backend's own validators are the final word,
# this just stops an obvious typo from landing in the live table.
_RANGES = {
    "stop_loss_default": (1, 99), "close_target_default": (1, 500), "close_target_min": (1, 500),
    "ext_stop_loss_pct": (1, 99), "ext_close_target_pct": (1, 500),
    "max_spread_pct": (1, 1000), "richness_floor": (0, 10),
    "tick": (0.001, 100), "tick_above_3": (0.001, 100),
    "commission_per_contract": (0, 50), "extra_fee_per_contract": (0, 50),
    "sort_order": (-100000, 100000),
    "reflex_hold_mult": (1, 50), "reflex_hold_sec": (10, 1800),
}
_SHOW_COLS = ("ticker", "enabled", "sort_order", "tick", "tick_above_3", "stop_loss_default",
              "close_target_default", "close_target_min", "max_spread_pct", "market_orders_allowed",
              "ext_stop_loss_pct", "ext_close_target_pct", "reflex_enabled",
              "reflex_hold", "reflex_hold_mult", "reflex_hold_sec", "reflex_fast_fill")


def _ctx():
    env = sa.load_env(sa.ENV_FILE)
    ref = env.get("SUPABASE_PROJECT_REF") or env.get("SUPABASE_URL", "").split("//")[-1].split(".")[0]
    token = env.get("SUPABASE_ACCESS_TOKEN", "")
    if not ref or not token:
        raise SystemExit("ERROR set SUPABASE_PROJECT_REF and SUPABASE_ACCESS_TOKEN in deploy/.env")
    return ref, token


def _ticker(t: str) -> str:
    t = (t or "").strip().upper()
    if not _TICKER.match(t):
        raise SystemExit(f"ERROR not a ticker: {t!r}")
    return t


def _q(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _columns(ctx) -> dict[str, tuple[str, bool]]:
    rows = sa.run_sql(*ctx, (
        "select column_name, data_type, udt_name, is_nullable from information_schema.columns "
        "where table_schema = 'public' and table_name = 'torque_tickers_setup';"))
    if not rows:
        raise SystemExit(f"ERROR {TABLE} not found (run make db-push)")
    return {r["column_name"]: (r["udt_name"] if r["data_type"] == "ARRAY" else r["data_type"],
                               r["is_nullable"] == "YES") for r in rows}


# The names `show` prints for the ticker's default stop-loss / take-profit,
# accepted on `set` too (used wherever an account has no saved setting).
ALIASES = {"sl": "stop_loss_default", "tp": "close_target_default",
           "ext_sl": "ext_stop_loss_pct", "ext_tp": "ext_close_target_pct",
           "reflex": "reflex_enabled",
           "hold": "reflex_hold", "hold_mult": "reflex_hold_mult", "hold_sec": "reflex_hold_sec",
           "fast_fill": "reflex_fast_fill",
           "reflex_sl": "stop_loss_default", "reflex_stop": "stop_loss_default",
           "reflex_tp": "close_target_default", "reflex_target": "close_target_default"}


def to_sql(col: str, raw: str, cols: dict[str, tuple[str, bool]]) -> str:
    """One CLI value -> a SQL literal typed by the column. Raises SystemExit."""
    col = ALIASES.get(col, col)
    if col not in cols:
        raise SystemExit(f"ERROR unknown column {col!r}; columns: {', '.join(sorted(cols))}")
    if col in _LOCKED:
        raise SystemExit(f"ERROR {col} is not editable")
    typ, nullable = cols[col]
    v = raw.strip()
    if v.lower() == "null":
        if not nullable:
            raise SystemExit(f"ERROR {col} cannot be null")
        return "null"
    if typ in ("numeric", "integer", "bigint", "smallint", "double precision", "real"):
        v = v.rstrip("*").rstrip("%").strip()      # accept what `show` prints: 15%, 30%*
        try:
            num = float(v)
        except ValueError:
            raise SystemExit(f"ERROR {col} needs a number, got {raw!r}")
        if num != num or num in (float("inf"), float("-inf")):
            raise SystemExit(f"ERROR {col} needs a finite number")
        if typ in ("integer", "bigint", "smallint"):
            if not num.is_integer():
                raise SystemExit(f"ERROR {col} needs a whole number, got {raw!r}")
            num = int(num)
        lo, hi = _RANGES.get(col, (None, None))
        if lo is not None and not (lo <= num <= hi):
            raise SystemExit(f"ERROR {col}={num} is outside {lo}..{hi}")
        return repr(num) if isinstance(num, float) else str(num)
    if typ == "boolean":
        b = {"true": "true", "on": "true", "yes": "true", "false": "false", "off": "false", "no": "false"}.get(v.lower())
        if b is None:
            raise SystemExit(f"ERROR {col} needs true/false (or on/off), got {raw!r}")
        return b
    if typ == "jsonb":
        try:
            obj = json.loads(v)
        except json.JSONDecodeError as e:
            raise SystemExit(f"ERROR {col} needs JSON: {e}")
        if col == "offsets" and not isinstance(obj, dict):
            raise SystemExit("ERROR offsets must be a JSON object")
        return _q(json.dumps(obj)) + "::jsonb"
    if typ == "_text":
        items = [x.strip().upper() for x in v.split(",") if x.strip()]
        if not items or not all(_TICKER.match(x) for x in items):
            raise SystemExit(f"ERROR {col} needs a comma list of symbols, got {raw!r}")
        return "array[" + ",".join(_q(x) for x in items) + "]::text[]"
    if typ == "text":
        return _q(v)
    raise SystemExit(f"ERROR column {col} has unsupported type {typ}")


def parse_pairs(pairs: list[str]) -> list[tuple[str, str]]:
    out, seen = [], set()
    for p in pairs:
        if "=" not in p:
            raise SystemExit(f"ERROR expected col=value, got {p!r}")
        col, _, val = p.partition("=")
        col = ALIASES.get(col.strip(), col.strip())
        if col in seen:
            raise SystemExit(f"ERROR {col} given twice")
        seen.add(col)
        out.append((col, val))
    if not out:
        raise SystemExit("ERROR nothing to set (give col=value pairs)")
    return out


def _row(ctx, t: str) -> dict | None:
    rows = sa.run_sql(*ctx, f"select * from {TABLE} where ticker = {_q(t)};")
    return rows[0] if rows else None


# Code defaults the backend falls back to (app/torque_config.py) — shown so the
# "effective" Reflex columns match what an order would actually use.
_DEFAULT_STOP, _DEFAULT_TARGET = 30.0, 30.0


_EXT_GLOBAL: dict = {}


def _hours(ctx) -> tuple[str, set[str]]:
    rows = sa.run_sql(*ctx, ("select key, value from public.app_config where key in "
                             "('torque_trading_hours', 'torque_extended_hours_tickers', "
                             "'torque_ext_stop_loss_pct', 'torque_ext_close_target_pct', "
                             "'torque_reflex_max_trade_usd');"))
    kv = {r["key"]: r["value"] for r in rows}
    _EXT_GLOBAL.update(sl=kv.get("torque_ext_stop_loss_pct"), tp=kv.get("torque_ext_close_target_pct"),
                       cap=kv.get("torque_reflex_max_trade_usd"))
    ext = {t.strip().upper() for t in str(kv.get("torque_extended_hours_tickers") or "").split(",") if t.strip()}
    return kv.get("torque_trading_hours") or "(unset — backend uses edgelane_market.config)", ext


def _effective(r: dict, ext: set[str]) -> dict:
    def pct(v, d):
        try:
            return f"{float(v):g}%" if v is not None else f"{d:g}% (default)"
        except (TypeError, ValueError):
            return f"{d:g}% (default)"
    def ext_pct(v, glob, regular):
        try:
            if v is not None:
                return f"{float(v):g}%"
            if glob not in (None, ""):
                return f"{float(glob):g}% (global)"
        except (TypeError, ValueError):
            pass
        return regular + " (regular)"
    sl = pct(r.get("stop_loss_default"), _DEFAULT_STOP)
    tp = pct(r.get("close_target_default"), _DEFAULT_TARGET)
    return {"extended_hours": "yes" if r.get("ticker") in ext else "no", "sl": sl, "tp": tp,
            "ext_sl": ext_pct(r.get("ext_stop_loss_pct"), _EXT_GLOBAL.get("sl"), sl.split(" ")[0]),
            "ext_tp": ext_pct(r.get("ext_close_target_pct"), _EXT_GLOBAL.get("tp"), tp.split(" ")[0])}


def _saved(ctx, ticker: str | None = None) -> list[dict]:
    """Per-account saved exit settings (torque_sl_settings), as display rows.
    They win over the ticker defaults for that account's page orders."""
    where = f" where ticker = {_q(ticker)}" if ticker else ""
    rows = sa.run_sql(*ctx, ("select account_key, ticker, enabled, pct, sl_saved, tp_enabled, tp_pct "
                             f"from public.torque_sl_settings{where} order by ticker, account_key;"))
    out = []
    for r in rows:
        sl_saved = r.get("sl_saved") is not False or r.get("tp_enabled") is None
        def onoff(on, pct):
            return ("on " if on else "off") + (f" {float(pct):g}%" if pct is not None else " (default %)")
        out.append({"account": r["account_key"], "ticker": r["ticker"],
                    "saved_sl": onoff(r.get("enabled"), r.get("pct")) if sl_saved else "—",
                    "saved_tp": onoff(r.get("tp_enabled"), r.get("tp_pct"))
                    if r.get("tp_enabled") is not None else "—"})
    return out


def _print_saved(ctx, ticker: str | None = None) -> None:
    rows = _saved(ctx, ticker)
    print("\nsaved per account (torque_sl_settings) — wins over the defaults above for that account:")
    print(sa.render(rows) if rows else "  (none saved)")
    print("— = not saved for that account (the default above applies).")


def cmd_show(ctx, a) -> int:
    hours, ext = _hours(ctx)
    print(f"trading window (ET): {hours}   regular session 09:30-16:00")
    print(f"extended-hours tickers ({len(ext)}): {', '.join(sorted(ext)) or '(none)'}")
    print(f"extended-hours entries: stop {_EXT_GLOBAL.get('sl') or '—'}% / target {_EXT_GLOBAL.get('tp') or '—'}% "
          "(global; a ticker's ext_sl / ext_tp wins)")
    print(f"max $ per Reflex contract: ${_EXT_GLOBAL.get('cap') or '500 (code default)'} "
          "(global; per account: make torque-account)")
    if a.ticker:
        r = _row(ctx, _ticker(a.ticker))
        if not r:
            print(f"no row for {a.ticker.upper()} — not a Torque ticker")
            return 1
        print(sa.render([{**r, **_effective(r, ext)}], expanded=True))
        _print_saved(ctx, r["ticker"])
        return 0
    # select * — works before and after a migration adds a column.
    rows = sa.run_sql(*ctx, f"select * from {TABLE} order by sort_order, ticker;")
    out = []
    for r in rows:
        e = _effective(r, ext)
        out.append({"ticker": r["ticker"], "on": "yes" if r.get("enabled") else "no",
                    "reflex": "off" if r.get("reflex_enabled") is False else "on",
                    "fill": "ask" if r.get("reflex_fast_fill") is True else "step",
                    "hold": ("global" if r.get("reflex_hold") is None else ("on" if r.get("reflex_hold") else "off"))
                            + f" {r.get('reflex_hold_mult') or 5:g}x/"
                            + (f"{r['reflex_hold_sec']}s" if r.get("reflex_hold_sec") is not None else "global s"),
                    "ext_hrs": e["extended_hours"],
                    "sl": e["sl"].replace(" (default)", "*"),
                    "tp": e["tp"].replace(" (default)", "*"),
                    "ext_sl": e["ext_sl"].replace(" (global)", "g").replace(" (regular)", "r"),
                    "ext_tp": e["ext_tp"].replace(" (global)", "g").replace(" (regular)", "r"),
                    "tick": r.get("tick"), "max_spread": r.get("max_spread_pct")})
    print(sa.render(out))
    print("sl / tp = the ticker's default stop-loss / take-profit, used wherever an account has no\n"
          "saved setting for it; * = code default (no value on the row). ext_sl / ext_tp = what an\n"
          "entry placed in extended hours is armed with (g = global value, r = regular default).\n"
          "reflex = whether Reflex entry signals are accepted for the ticker (SET=\"reflex=off\").\n"
          "`T=<ticker>` = every column.")
    _print_saved(ctx)
    return 0


def cmd_set(ctx, a) -> int:
    t = _ticker(a.ticker)
    cols = _columns(ctx)
    # `make torque-ticker SET="…"` hands the pairs over in TORQUE_SET (not argv)
    # so JSON keeps its quotes; pairs are whitespace-separated, JSON has no spaces.
    raw_pairs = a.pairs or os.environ.get("TORQUE_SET", "").split()
    pairs = [(c, to_sql(c, v, cols)) for c, v in parse_pairs(raw_pairs)]
    before = _row(ctx, t)
    if before is None and not a.create:
        raise SystemExit(f"ERROR no row for {t}; pass --create (CREATE=1) to add it")
    if before is not None and a.create:
        print(f"note: {t} already exists — updating it")
    if before is None:
        names = ", ".join(["ticker"] + [c for c, _ in pairs])
        vals = ", ".join([_q(t)] + [v for _, v in pairs])
        sql = f"insert into {TABLE} ({names}) values ({vals}) returning *;"
    else:
        sets = ", ".join(f"{c} = {v}" for c, v in pairs)
        sql = f"update {TABLE} set {sets} where ticker = {_q(t)} returning *;"
        print("before:")
        print(sa.render([{c: before.get(c) for c, _ in pairs}]))
    print(f"SQL> {sql}")
    if a.dry_run:
        print("[dry-run] nothing executed")
        return 0
    if not a.yes:
        if not sys.stdin.isatty():
            raise SystemExit("ERROR refusing to write without confirmation; pass --yes (ARGS=-y)")
        if input(f"apply to {t}? [y/N] ").strip().lower() not in ("y", "yes"):
            print("aborted")
            return 1
    after = sa.run_sql(*ctx, sql)
    print("after:")
    print(sa.render([{c: (after[0] if after else {}).get(c) for c in ["ticker"] + [c for c, _ in pairs]}]))
    print("✓ live in every backend within TORQUE_TICKERS_REFRESH_SEC (default 60s)")
    return 0


_ACCOUNT = re.compile(r"^(live|sandbox):[A-Za-z0-9]{1,32}$")
_CAP_RANGE = (1, 1_000_000)
# make torque-account SET keys → torque_account_settings columns (type, min, max).
_ACCT_ALIASES = {"reflex_max": "reflex_max_trade_usd", "max": "reflex_max_trade_usd",
                 "qty_normal": "reflex_qty_normal", "qty_strong": "reflex_qty_strong",
                 "strong_min_conf": "reflex_strong_min_conf",
                 "reflex_sl": "reflex_stop_loss_pct", "reflex_tp": "reflex_close_target_pct"}
_ACCT_COLS = {"reflex_max_trade_usd": (float, *_CAP_RANGE),
              "reflex_qty_normal": (int, 1, 20), "reflex_qty_strong": (int, 1, 20),
              "reflex_strong_min_conf": (float, 0.0, 1.0),
              "reflex_stop_loss_pct": (float, 1, 99), "reflex_close_target_pct": (float, 1, 500)}


def cmd_account(ctx, a) -> int:
    """Per-account Torque settings (torque_account_settings): list, or set the
    Reflex max $ per trade for one account."""
    hours, _ext = _hours(ctx)
    glob = _EXT_GLOBAL.get("cap") or "500"
    if not a.account:
        rows = sa.run_sql(*ctx, (
            "select k.account_key, s.reflex_max_trade_usd, s.reflex_qty_normal, s.reflex_qty_strong, "
            "s.reflex_strong_min_conf, s.reflex_stop_loss_pct, s.reflex_close_target_pct, s.reflex_sl_enabled from "
            "(select account_key from public.torque_sl_settings union select account_key from public.torque_account_settings) k "
            "left join public.torque_account_settings s using (account_key) order by 1;"))
        print(f"global max $ per Reflex contract: ${glob}")
        print(sa.render([{"account": r["account_key"],
                          "reflex_max_usd": (f"${float(r['reflex_max_trade_usd']):g}" if r.get("reflex_max_trade_usd") is not None
                                             else f"${glob} (global)"),
                          "qty_normal": r.get("reflex_qty_normal") or "(global)",
                          "qty_strong": r.get("reflex_qty_strong") or "(global)",
                          "strong_min_conf": r.get("reflex_strong_min_conf") or "(global)",
                          "reflex_sl": ("OFF (page switch)" if r.get("reflex_sl_enabled") is False else
                                        f"{float(r['reflex_stop_loss_pct']):g}%" if r.get("reflex_stop_loss_pct") is not None
                                        else "(ticker)"),
                          "reflex_tp": (f"{float(r['reflex_close_target_pct']):g}%" if r.get("reflex_close_target_pct") is not None
                                        else "(ticker)")}
                         for r in rows]) if rows else "  (no accounts yet)")
        return 0
    acct = a.account.strip()
    if not _ACCOUNT.match(acct):
        raise SystemExit(f"ERROR not an account key (live:<id> / sandbox:<id>): {acct!r}")
    raw_pairs = a.pairs or os.environ.get("TORQUE_SET", "").split()
    if not raw_pairs:
        rows = sa.run_sql(*ctx, f"select * from public.torque_account_settings where account_key = {_q(acct)};")
        print(sa.render(rows, expanded=True) if rows else f"no override for {acct} — uses the global ${glob}")
        return 0
    vals = {}
    for p in raw_pairs:
        k, _, v = p.partition("=")
        k = _ACCT_ALIASES.get(k.strip(), k.strip())
        if k not in _ACCT_COLS:
            raise SystemExit(f"ERROR unknown account setting {k!r} (use {', '.join(_ACCT_ALIASES)})")
        kind, lo, hi = _ACCT_COLS[k]
        v = v.strip().lstrip("$").replace(",", "")
        if v.lower() == "null":
            vals[k] = "null"
            continue
        try:
            num = float(v)
        except ValueError:
            raise SystemExit(f"ERROR {k} needs a number or null, got {v!r}")
        if kind is int and num != int(num):
            raise SystemExit(f"ERROR {k} needs a whole number, got {v!r}")
        if not (lo <= num <= hi):
            raise SystemExit(f"ERROR {k}={num:g} is outside {lo}..{hi}")
        vals[k] = str(int(num)) if kind is int else repr(num)
    cols = list(vals)
    sql = (f"insert into public.torque_account_settings (account_key, {', '.join(cols)}, updated_by, updated_at) "
           f"values ({_q(acct)}, {', '.join(vals[c] for c in cols)}, 'make torque-account', now()) "
           f"on conflict (account_key) do update set "
           + "".join(f"{c} = excluded.{c}, " for c in cols)
           + "updated_by = excluded.updated_by, updated_at = now() returning *;")
    print(f"SQL> {sql}")
    if a.dry_run:
        print("[dry-run] nothing executed")
        return 0
    if not a.yes:
        if not sys.stdin.isatty():
            raise SystemExit("ERROR refusing to write without confirmation; pass --yes (ARGS=-y)")
        if input(f"apply to {acct}? [y/N] ").strip().lower() not in ("y", "yes"):
            print("aborted")
            return 1
    print(sa.render(sa.run_sql(*ctx, sql)))
    print("✓ applies to the next Reflex signal (no restart)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("show", help="list tickers, or every column of one")
    s.add_argument("ticker", nargs="?")
    s.set_defaults(fn=cmd_show)
    u = sub.add_parser("set", help="set columns on one ticker row")
    u.add_argument("ticker")
    u.add_argument("pairs", nargs="*", help="col=value …")
    u.add_argument("--create", action="store_true", help="insert the row if it doesn't exist")
    u.add_argument("--dry-run", "-n", action="store_true")
    u.add_argument("--yes", "-y", action="store_true")
    u.set_defaults(fn=cmd_set)
    ac = sub.add_parser("account", help="per-account settings: list, or set the Reflex max $ per trade")
    ac.add_argument("account", nargs="?")
    ac.add_argument("pairs", nargs="*", help="reflex_max=<$>|null")
    ac.add_argument("--dry-run", "-n", action="store_true")
    ac.add_argument("--yes", "-y", action="store_true")
    ac.set_defaults(fn=cmd_account)
    return p


def main() -> int:
    a = build_parser().parse_args()
    return a.fn(_ctx(), a)


if __name__ == "__main__":
    raise SystemExit(main())

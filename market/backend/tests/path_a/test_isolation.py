"""Isolation guard for Path A (spec §3 C1/C2/C7, §14 "Isolation").

Static AST scan of every module under `app/path_a/**`. Fails when a module:
1. imports Path B code outside the allow-list (C1) —
   allowed: `simmer_premium_tracker.{pick_otm_side, premium_map, volume_map,
   mean_ratio, classify_premium}` (by name, `from … import …` only),
   `simmer_llm.make_llm`, `simmer_paper.{open_trade, close_trade, PaperRefused}`
   (the shared per-user paper account — owner decision 2026-12-21: Path A books
   its paper trades there, origin "watchlist"; by name, `from … import …` only,
   nothing else from that module), and the v1 modules Path A owns
   (`simmer_news`, `simmer_catalysts`, `simmer_calendar`, `simmer_engine`).
   Any other `app.simmer_*` import fails — including `simmer_watcher` — until a
   reviewer adds it to `REVIEWED_SHARED` below;
2. writes a Path B table (C7) — `simmer_overnight*`, `simmer_paper_*`,
   `simmer_watchlist`, `simmer_live*` — through a supabase_admin write helper,
   a Path B-specific writer, an RPC named for a Path B table, SQL text, or an
   HTTP POST/PATCH/PUT/DELETE (also `.request("POST", …)`) whose URL names a
   Path B table after any "/" (the allowed `simmer_paper` calls write
   `simmer_paper_trades` inside that module, not here);
3. could trade (§13 P0: no trading of any kind): imports broker / order code
   (`simmer_live`, `simmer_snaptrade`, order builders, broker clients, any
   `*place_order*` name), calls any `*place_order*` function, or contains a
   "/orders" literal;
4. hides an import behind a non-literal `importlib.import_module` / `__import__`.

Known limits (it is a static guard, reviewed alongside code review — §14):
- a table or URL assembled at run time from non-constant pieces can't be seen,
  so a generic write helper must name its table as a literal or a string
  constant (module- or function-level, matched by name) or the scan fails it;
- `getattr(module, "name")`, `exec` / `eval`, `sys.modules[...]`, `pickle` and
  other reflection are not followed;
- a Path B write made inside an allowed module (e.g. a v1 module) is that
  module's business, not scanned here.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
PATH_A = BACKEND / "app" / "path_a"

V1_OWNED = frozenset({"simmer_news", "simmer_catalysts", "simmer_calendar", "simmer_engine"})
PREMIUM_ALLOWED = frozenset({"pick_otm_side", "premium_map", "volume_map", "mean_ratio",
                             "classify_premium"})
LLM_ALLOWED = frozenset({"make_llm"})
LLM_MODULES = frozenset({"simmer_llm", "simmer_llm.factory"})
# The shared paper account's booking API — exactly these names, nothing else.
PAPER_ALLOWED = frozenset({"open_trade", "close_trade", "PaperRefused"})
# Non-Path-B simmer_* modules a reviewer has cleared for Path A to import. Empty
# on purpose: add a module here only after checking it is platform code.
REVIEWED_SHARED: frozenset[str] = frozenset()

WRITE_HELPERS = frozenset({"insert_row", "insert_row_ignore_duplicates",
                           "insert_row_report_created", "update_rows", "insert_unique",
                           "delete_rows", "upsert_row"})
_PB = r"(?:simmer_overnight\w*|simmer_paper_\w+|simmer_watchlist|simmer_live\w*)"
PATH_B_TABLE = re.compile(rf"^(?:public\.)?{_PB}$")
PATH_B_WRITER = re.compile(r"^(?:insert|upsert|update|delete|claim|record|set|write|put)_\w*"
                           r"(?:simmer_overnight|simmer_paper|simmer_live|watchlist)")
SQL_WRITE = re.compile(
    rf"\b(?:insert\s+into|update|delete\s+from|upsert\s+into|merge\s+into|"
    rf"truncate(?:\s+table)?|alter\s+table|drop\s+table)\s+[\"'`]?(?:public\.)?{_PB}",
    re.IGNORECASE)
# a Path B table at the start of a string or after any "/", ending the segment
URL_PB = re.compile(rf"(?:^|/)(?:public\.)?{_PB}(?:[/?#\s]|$)")
RPC_PB = re.compile(r"^(?:simmer_overnight|simmer_paper|simmer_live)\w*")
HTTP_WRITES = frozenset({"post", "patch", "put", "delete"})
WRITE_VERBS = frozenset({"POST", "PATCH", "PUT", "DELETE"})
RPC_CALLS = frozenset({"rpc", "_rpc"})
# Broker / order code: the lab must never be able to trade (§13 P0).
BROKER_MODULES = frozenset({"simmer_live", "simmer_snaptrade", "order_builder",
                            "webull_order_builder", "webull_client", "broker_resolver",
                            "torque_guardian", "routes.orders", "routes.broker"})
ORDER_NAME = re.compile(r"place_order", re.IGNORECASE)
ORDERS_PATH = re.compile(r"/orders\b")


# ------------------------------------------------------------------ scanner ----

def _app_part(module: str) -> str | None:
    """'app.simmer_llm.factory' → 'simmer_llm.factory'; non-app modules → None."""
    if module == "app":
        return ""
    if module.startswith("app."):
        return module[4:]
    return None


def _resolve_from(node: ast.ImportFrom, modname: str) -> str:
    if not node.level:
        return node.module or ""
    base = modname.split(".")[: -node.level] if node.level else []
    return ".".join(base + ([node.module] if node.module else []))


def _check_module(target: str, names: list[str] | None, where: str) -> list[str]:
    """Rules for importing app.<target> (names = the from-import names, or None)."""
    top = target.split(".")[0]
    out = []
    if target in BROKER_MODULES or top in BROKER_MODULES:
        return [f"{where}: imports broker/order code app.{target} (P0 never trades)"]
    if names and any(ORDER_NAME.search(n) for n in names):
        out.append(f"{where}: imports an order function from app.{target}: {names}")
    if not top.startswith("simmer_"):
        return out
    if top in V1_OWNED or top in REVIEWED_SHARED:
        return out
    if top == "simmer_premium_tracker":
        if names is not None and target == top and set(names) <= PREMIUM_ALLOWED:
            return out
        return out + [f"{where}: simmer_premium_tracker beyond the allow-list "
                      f"({names or 'module import'})"]
    if top == "simmer_paper":
        if names is not None and target == top and set(names) <= PAPER_ALLOWED:
            return out
        return out + [f"{where}: simmer_paper beyond open_trade/close_trade/PaperRefused "
                      f"({names or 'module import'})"]
    if top == "simmer_llm":
        if names is not None and target in LLM_MODULES and set(names) <= LLM_ALLOWED:
            return out
        return out + [f"{where}: simmer_llm beyond make_llm "
                      f"({target}: {names or 'module import'})"]
    tag = " (simmer_watcher is never imported)" if top == "simmer_watcher" else ""
    return out + [f"{where}: imports Path B / unreviewed module app.{target}{tag}"]


def check_imports(tree: ast.AST, modname: str) -> list[str]:
    out: list[str] = []
    for node in ast.walk(tree):
        where = f"{modname}:{getattr(node, 'lineno', '?')}"
        if isinstance(node, ast.Import):
            for a in node.names:
                part = _app_part(a.name)
                if part:
                    out += _check_module(part, None, where)
        elif isinstance(node, ast.ImportFrom):
            mod = _resolve_from(node, modname)
            part = _app_part(mod)
            if part is None:
                continue
            names = [a.name for a in node.names]
            if part == "":          # from app import simmer_x
                for n in names:
                    out += _check_module(n, None, where)
            else:
                out += _check_module(part, names, where)
        elif isinstance(node, ast.Call):
            fn = node.func
            fname = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            if fname in ("import_module", "__import__"):
                arg = node.args[0] if node.args else None
                if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                    out.append(f"{where}: dynamic import with a non-literal name")
                    continue
                part = _app_part(arg.value)
                if part:
                    out += _check_module(part, None, where)
    return out


def _string_constants(tree: ast.Module) -> dict[str, str]:
    """Every `NAME = "literal"` in the module, at any level (matched by name)."""
    consts: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = node.value
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                for t in targets:
                    if isinstance(t, ast.Name):
                        consts[t.id] = value.value
    return consts


_HOLE = "\x00"     # an unknown piece of a rendered string


def _render(node: ast.AST, consts: dict[str, str]) -> str:
    """Best-effort text of a string expression: literals, f-strings, `+` joins
    and names bound to string constants; unknown pieces become a hole."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(_render(v, consts) for v in node.values)
    if isinstance(node, ast.FormattedValue):
        return _render(node.value, consts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _render(node.left, consts) + _render(node.right, consts)
    if isinstance(node, ast.Name) and node.id in consts:
        return consts[node.id]
    return _HOLE


def _call_texts(node: ast.Call, consts: dict[str, str]) -> list[str]:
    args = list(node.args) + [k.value for k in node.keywords]
    out = [_render(a, consts) for a in args]
    for a in args:                     # nested literals too (e.g. inside a dict)
        out += [n.value for n in ast.walk(a)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    return out


def _call_name(fn: ast.AST) -> str:
    if isinstance(fn, ast.Attribute):
        return fn.attr
    if isinstance(fn, ast.Name):
        return fn.id
    return ""


def _names_path_b(texts: list[str]) -> str | None:
    for t in texts:
        for piece in t.split(_HOLE):
            if URL_PB.search(piece) or PATH_B_TABLE.match(piece.strip("/")):
                return t.replace(_HOLE, "{…}")
    return None


def check_writes(tree: ast.Module, modname: str) -> list[str]:
    out: list[str] = []
    consts = _string_constants(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if SQL_WRITE.search(node.value):
                out.append(f"{modname}:{node.lineno}: SQL write to a Path B table")
            if ORDERS_PATH.search(node.value):
                out.append(f"{modname}:{node.lineno}: '/orders' literal (P0 never trades)")
        if not isinstance(node, ast.Call):
            continue
        where = f"{modname}:{node.lineno}"
        name = _call_name(node.func)
        if ORDER_NAME.search(name):
            out.append(f"{where}: calls an order function {name}() (P0 never trades)")
            continue
        if PATH_B_WRITER.match(name):
            out.append(f"{where}: calls Path B writer {name}()")
            continue
        if name in WRITE_HELPERS:
            table = node.args[0] if node.args else next(
                (k.value for k in node.keywords if k.arg == "table"), None)
            tname = _render(table, consts) if table is not None else _HOLE
            if _HOLE in tname:
                out.append(f"{where}: {name}() with a non-literal table — name it so "
                           "the guard can check it")
            elif PATH_B_TABLE.match(tname):
                out.append(f"{where}: {name}() writes Path B table {tname}")
        elif name in RPC_CALLS:
            fn = _render(node.args[0], consts) if node.args else _HOLE
            if _HOLE in fn or RPC_PB.match(fn):
                out.append(f"{where}: {name}({fn.replace(_HOLE, '{…}')!r}) — Path B or "
                           "unnamed RPC")
        elif name in HTTP_WRITES:
            hit = _names_path_b(_call_texts(node, consts))
            if hit:
                out.append(f"{where}: HTTP {name.upper()} to Path B table ({hit!r})")
        elif name == "request":
            texts = _call_texts(node, consts)
            method = texts[0].upper() if texts else _HOLE
            if method in ("GET", "HEAD", "OPTIONS"):
                continue
            hit = _names_path_b(texts[1:])
            if hit:
                verb = method if method in WRITE_VERBS else "non-literal method"
                out.append(f"{where}: HTTP request ({verb}) to Path B table ({hit!r})")
    return out


def scan_source(src: str, modname: str = "app.path_a.x") -> list[str]:
    tree = ast.parse(src)
    return check_imports(tree, modname) + check_writes(tree, modname)


def _path_a_modules() -> list[Path]:
    return sorted(p for p in PATH_A.rglob("*.py") if "__pycache__" not in p.parts)


def _modname(p: Path) -> str:
    rel = p.relative_to(BACKEND).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1] + ["__init__"]
    return ".".join(parts)


# -------------------------------------------------------------- the guard ----

def test_path_a_package_exists():
    assert (PATH_A / "contracts.py").is_file()
    assert len(_path_a_modules()) >= 2


@pytest.mark.parametrize("path", _path_a_modules(), ids=lambda p: str(p.relative_to(PATH_A)))
def test_module_is_isolated_from_path_b(path: Path):
    """C1/C7: every Path A module passes the import + write scan."""
    problems = scan_source(path.read_text(encoding="utf-8"), _modname(path))
    assert not problems, "\n".join(problems)


def test_no_path_a_module_shadows_a_path_b_name():
    """C2: Path A keeps its own module names (no simmer_watcher.py etc. inside)."""
    bad = [p for p in _path_a_modules() if p.stem.startswith("simmer_")]
    assert not bad, bad


# --------------------------------------------------- the scanner catches… ----

@pytest.mark.parametrize("src", [
    "import app.simmer_watcher",
    "from app import simmer_watcher",
    "from app.simmer_watcher import overnight_loop",
    "from ... import simmer_watcher",                       # relative, from app.path_a.lab.x
    "from app.simmer_overnight import run",
    "from app.simmer_paper import ensure_account",
    "from app.simmer_paper import open_trade, run",
    "from app.simmer_paper import _close",
    "from app.simmer_paper import select_all",
    "import app.simmer_paper",
    "from app import simmer_paper",
    "from app.simmer_paper.x import open_trade",
    "import importlib\nimportlib.import_module('app.simmer_paper')",
    "from app.simmer_market_direction import read",
    "from app.simmer_relativeqs import fetch",
    "from app.simmer_live import mirror",
    "import app.simmer_premium_tracker",
    "from app import simmer_premium_tracker",
    "from app.simmer_premium_tracker import analyze",
    "from app.simmer_premium_tracker import premium_map, build_verdict",
    "from app.simmer_llm import GeminiOvernightLLM",
    "from app.simmer_llm.prompts import SYSTEM",
    "import app.simmer_llm",
    "from app.simmer_velocity import x",                    # unreviewed simmer_* module
    "import importlib\nimportlib.import_module('app.simmer_watcher')",
    "import importlib\nname='x'\nimportlib.import_module(name)",
])
def test_scanner_flags_forbidden_imports(src):
    assert scan_source(src, "app.path_a.lab.x"), src


@pytest.mark.parametrize("src", [
    "from app.simmer_premium_tracker import pick_otm_side, premium_map, volume_map",
    "from app.simmer_premium_tracker import mean_ratio, classify_premium",
    "from app.simmer_llm import make_llm",
    "from app.simmer_llm.factory import make_llm",
    "from app.simmer_paper import open_trade, close_trade, PaperRefused",
    "async def f():\n    from app.simmer_paper import close_trade",
    "from app.simmer_news import fetch_news",
    "import app.simmer_calendar",
    "from app import simmer_catalysts, simmer_engine",
    "from app.path_a.contracts import Decision",
    "from . import contracts",
    "from app.config import load_settings",
    "from app import supabase_admin",
    "import importlib\nimportlib.import_module('app.path_a.decide')",
])
def test_scanner_allows_the_allow_list(src):
    assert not scan_source(src, "app.path_a.lab.x"), scan_source(src, "app.path_a.lab.x")


@pytest.mark.parametrize("src", [
    "await supabase_admin.insert_row('simmer_overnight', row)",
    "await supabase_admin.upsert_row('simmer_overnight_analysis', row, 'k')",
    "await supabase_admin.update_rows('simmer_watchlist', {}, {})",
    "await supabase_admin.delete_rows('simmer_paper_trades', {})",
    "await insert_unique('simmer_live_orders', row)",
    "await supabase_admin.insert_row(table='public.simmer_paper_accounts', row=r)",
    "T = 'simmer_watchlist'\nasync def f():\n    await supabase_admin.upsert_row(T, r, 'k')",
    "async def f(t):\n    await supabase_admin.insert_row(t, r)",     # non-literal table
    "await supabase_admin.upsert_simmer_overnight(row)",
    "await supabase_admin.upsert_simmer_overnight_analysis(row)",
    "con.execute('INSERT INTO simmer_overnight VALUES (1)')",
    "sql = '''update public.simmer_paper_trades set x=1'''",
    "con.execute('delete from \"simmer_watchlist\" where 1=1')",
    "await client.post(f'{base}/rest/v1/simmer_overnight', json=row)",
    "await client.patch(url + '/rest/v1/simmer_live_mirrors?id=eq.1', json=row)",
    # PostgREST in the style supabase_admin itself uses (review, 2026-12-20)
    "await c.post(f'{base}/simmer_watchlist', json=r)",
    "T = 'simmer_paper_trades'\nasync def f(c, base):\n    await c.post(f'{base}/{T}')",
    "async def f(c, base):\n    T = 'simmer_overnight'\n    await c.patch(f'{base}/{T}?id=eq.1')",
    "await c.post(base + '/' + 'simmer_live_orders', json=r)",
    "await c.request('POST', f'{base}/simmer_live_orders')",
    "await c.request('patch', f'{base}/simmer_watchlist?id=eq.1')",
    "await c.request(method, f'{base}/simmer_paper_accounts')",       # unknown verb
    "await c.delete(f'{base}/public.simmer_overnight_analysis')",
    "await supabase_admin._rpc('simmer_paper_roll_off', {})",
    "await supabase_admin.rpc('simmer_overnight_reset', {})",
    "await supabase_admin._rpc(fn_name, {})",                           # unnamed RPC
])
def test_scanner_flags_path_b_writes(src):
    assert scan_source(src), src


@pytest.mark.parametrize("src", [
    "await supabase_admin.insert_row('pa_signals', row)",
    "await supabase_admin.upsert_row('pa_llm_calls', row, 'id')",
    "rows = await supabase_admin.select_many('simmer_overnight_analysis')",   # reads are fine
    "await client.get(f'{base}/rest/v1/simmer_overnight?select=*')",
    "q = 'select * from simmer_overnight_analysis'",
    "msg = 'Path A never updates the watchlist'",
    "await c.post(f'{base}/pa_signals', json=r)",
    "await c.request('GET', f'{base}/simmer_watchlist?select=symbol')",
    "await supabase_admin._rpc('pa_roll_off', {})",
    "await c.post(f'{base}/simmer_watchlist_view_is_not_a_table_name_x')",  # not a Path B table
    "from app.tradier_client import TradierClient",
    "bars = await client.get_timesales('SPY')",
])
def test_scanner_allows_reads_and_own_tables(src):
    assert not scan_source(src), scan_source(src)


@pytest.mark.parametrize("src", [
    "await client.place_order(acct, payload)",
    "await tradier.place_order(acct, {'class': 'option'})",
    "await place_order_safely(x)",
    "from app.tradier_client import place_order",
    "import app.simmer_live",
    "from app import simmer_snaptrade",
    "from app.simmer_snaptrade import place",
    "from app.order_builder import build",
    "from app.webull_order_builder import build",
    "from app.routes.orders import router",
    "url = f'accounts/{acct}/orders'",
    "await c.post(f'{base}/v1/accounts/{a}/orders', data=d)",
])
def test_scanner_flags_any_order_path(src):
    """§13 P0: the lab can never trade."""
    assert scan_source(src), src

"""Path A is wired in exactly one place (spec §3 C2; P2 "wire"): Simmer's start-up,
app/simmer_boot.py, imports `app.path_a.wiring` (the single start call), `app.path_a.api`
and `app.path_a.listen.api` (the routers). The shared starter, main.py, references none
of it (§12.5: it holds no Simmer code), and neither does any route module or any other
module outside app/path_a."""
import re
from pathlib import Path

# A real reference to the package (import / attribute), not a doc file name such
# as docs/simmer_path_a_spec.md.
_REF = re.compile(r"(\bfrom\s+\.{0,2}(app\.)?path_a\b|\bimport\s+(app\.)?path_a\b|\bpath_a\.\w"
                  r"|(import_module|__import__)\(\s*['\"](\.{0,2}|app\.)?path_a\b)")

APP = Path(__file__).resolve().parents[2] / "app"

# simmer_boot.py's whole Path A surface, line for line.
BOOT_ALLOWED = {
    "from .path_a import wiring as path_a_wiring",
    "from .path_a import api as path_a_api",
    "from .path_a.listen import api as path_a_listen_api",
}


def _ref_lines(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines() if _REF.search(ln)]


def test_routes_do_not_reference_path_a():
    offenders = [f.name for f in sorted((APP / "routes").glob("*.py"))
                 if _REF.search(f.read_text())]
    assert offenders == [], offenders


def test_the_starter_references_path_a_only_through_wiring_and_api():
    assert set(_ref_lines((APP / "simmer_boot.py").read_text())) == BOOT_ALLOWED
    assert _ref_lines((APP / "main.py").read_text()) == []        # the shared starter: nothing


# The credit-readiness sweep is Path A's own component (owner, 2026-12-22): its news
# group reads the listeners' day signal (spec §18.17) — that one line, nothing else.
WATCHER_ALLOWED = {"from .path_a.listen import readiness_feed"}


def test_no_other_non_path_a_module_imports_path_a():
    offenders = []
    for f in APP.rglob("*.py"):
        if "path_a" in f.parts or f == APP / "simmer_boot.py":
            continue
        text = f.read_text()
        if f == APP / "simmer_watcher.py":
            extra = set(_ref_lines(text)) - WATCHER_ALLOWED
            if extra:
                offenders.append(f"simmer_watcher.py: {sorted(extra)}")
            continue
        if _REF.search(text):
            offenders.append(str(f.relative_to(APP)))
    assert offenders == [], offenders


def test_the_pattern_catches_real_references_only():
    assert _REF.search("from .path_a import loop")
    assert _REF.search("from app.path_a.decide import decide")
    assert _REF.search("import app.path_a")
    assert _REF.search("x = path_a.loop")
    assert _REF.search('importlib.import_module("app.path_a.loop")')
    assert _REF.search("__import__('path_a')")
    assert not _REF.search("see docs/simmer_path_a_spec.md")

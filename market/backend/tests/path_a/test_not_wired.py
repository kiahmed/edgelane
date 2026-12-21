"""P0 is offline: nothing in app/path_a is started by main.py or mounted as a route
(spec §3 C2 — the one main.py line comes with P1, by the owner's go)."""
import re
from pathlib import Path

# A real reference to the package (import / attribute), not a doc file name such
# as docs/simmer_path_a_spec.md.
_REF = re.compile(r"(\bfrom\s+\.{0,2}(app\.)?path_a\b|\bimport\s+(app\.)?path_a\b|\bpath_a\.\w"
                  r"|(import_module|__import__)\(\s*['\"](\.{0,2}|app\.)?path_a\b)")

APP = Path(__file__).resolve().parents[2] / "app"


def test_main_and_routes_do_not_reference_path_a():
    offenders = []
    for f in [APP / "main.py", *sorted((APP / "routes").glob("*.py"))]:
        if _REF.search(f.read_text()):
            offenders.append(f.name)
    assert offenders == [], f"Path A is wired in before P1: {offenders}"


def test_no_non_path_a_module_imports_path_a():
    offenders = []
    for f in APP.rglob("*.py"):
        if "path_a" in f.parts:
            continue
        if _REF.search(f.read_text()):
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

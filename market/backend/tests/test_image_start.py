"""The tree each backend image is built from starts on its own
(docs/simmer_path_a_spec.md §12.5; the reach rules are in tests/test_image_split.py).

Reading imports proves no file of the other backend is NEEDED. This proves the rest: with
those files really gone — the tree pruned as the Dockerfile prunes it — a fresh interpreter
imports every file that was kept, and serves the image's own routes and none of the other's.
"""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("image_closure_start", BACKEND / "tools" / "image_closure.py")
ic = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ic)

_START = """
import importlib
import app.main as main
for n in {names!r}:                  # every file that was kept imports cleanly
    importlib.import_module(n)
paths = set(main.app.openapi()["paths"])
print("ROLE", main.ROLE)
print("SIMMER", any(p.startswith("/simmer/") for p in paths))
print("TORQUE", any(p.startswith("/torque") for p in paths))
import pathlib, runpy
for t in sorted(pathlib.Path("tools").glob("*.py")):      # each tool the image runs loads
    runpy.run_path(str(t), run_name="loaded_not_run")
print("TOOLS", ",".join(sorted(p.name for p in pathlib.Path("tools").glob("*"))) if pathlib.Path("tools").is_dir() else "")
"""


@pytest.mark.parametrize("image", ["core", "simmer"])
def test_the_pruned_tree_starts_and_serves_only_its_own_routes(image, tmp_path):
    root = tmp_path / "src"
    for d in ("app", "level_engine", "tools"):
        shutil.copytree(BACKEND / d, root / d,
                        ignore=shutil.ignore_patterns("__pycache__", "*.config", "*.duckdb"))
    gone = ic.prune(image, root)
    assert gone, "nothing was removed: the image would hold the whole tree"
    assert (root / "tools").is_dir() == bool(ic.IMAGES[image].get("tools"))
    names = sorted(ic.modules(root))
    env = {**os.environ, "EDGELANE_ROLE": image, "PYTHONDONTWRITEBYTECODE": "1",
           "EDGELANE_MARKET_CONFIG": str(tmp_path / "no-such.config"),
           "PYTHONPATH": str(root)}
    out = subprocess.run([sys.executable, "-c", _START.format(names=names)],
                         cwd=root, env=env, capture_output=True, text=True, timeout=240)
    assert out.returncode == 0, out.stderr[-2500:]
    said = dict(line.split(" ", 1) for line in out.stdout.strip().splitlines() if " " in line)
    assert said == {"ROLE": image, "SIMMER": str(image == "simmer"),
                    "TORQUE": str(image == "core"),
                    **({"TOOLS": ",".join(sorted(ic.IMAGES[image]["tools"]))}
                       if ic.IMAGES[image].get("tools") else {})}


def test_a_tool_the_image_runs_ships_with_everything_it_imports():
    """A script of tools/ run inside a container must be on that image's list — then its
    imports (the ones inside functions too) are part of the image, and a foreign one fails
    the build. A script that is not listed does not ship."""
    mods = ic.modules(BACKEND)
    for image, spec in ic.IMAGES.items():
        keep, cross = ic.reached(image)
        assert not [k for k, why in cross.items() if not why]
        for t in spec.get("tools", ()):
            assert (BACKEND / "tools" / t).is_file(), t
            assert ic.wanted_by(f"tools.{Path(t).stem}", BACKEND / "tools" / t, mods) <= keep
    # every in-container tool call of the deploy commands names a listed script
    text = "".join((BACKEND.parents[1] / f).read_text(encoding="utf-8")
                   for f in ("Makefile", "deploy.sh"))
    for line in text.splitlines():
        for container, image in (("facades-simmer-engine", "simmer"), ("edgelane-backend", "core"),
                                 ("facades-levels-engine", "core")):
            if container in line and not line.lstrip().startswith("#"):
                for t in re.findall(r"tools/(\w+\.py)", line):
                    assert t in ic.IMAGES[image].get("tools", ()), (container, t)


def test_the_shared_starter_reaches_a_backend_only_through_its_boot_module():
    """main.py holds no product code: it imports core_boot / simmer_boot where the role
    runs them, and names no other module of either backend."""
    mods = ic.modules(BACKEND)
    edges = ic.imports(mods)["app.main"]
    assert {"app.core_boot", "app.simmer_boot"} <= edges
    core_only = ic.reached("core")[0] - ic.reached("simmer")[0]
    simmer_only = ic.reached("simmer")[0] - ic.reached("core")[0]
    named = sorted(m for m in edges
                   if m in (core_only | simmer_only) and m not in ("app.core_boot", "app.simmer_boot"))
    assert named == [], named


def test_each_boot_module_and_data_file_is_in_one_image_only():
    core = {p.name for p in ic.files("core")}
    simmer = {p.name for p in ic.files("simmer")}
    assert "main.py" in core and "main.py" in simmer
    assert "core_boot.py" in core and "core_boot.py" not in simmer
    assert "simmer_boot.py" in simmer and "simmer_boot.py" not in core
    assert "macro_calendar.json" in simmer and "macro_calendar.json" not in core   # Simmer's calendar reads it

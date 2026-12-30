"""Two backends, two images (Dockerfile BACKEND=core|simmer): neither may need the other's code.

tools/image_closure.py reads the imports; the Docker build runs the same check, so a new
import across the line fails here first."""
from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("image_closure", BACKEND / "tools" / "image_closure.py")
ic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ic)


@pytest.mark.parametrize("image", ["core", "simmer"])
def test_an_image_reaches_nothing_of_the_other_backend(image):
    keep, cross = ic.reached(image)
    assert {k: v for k, v in cross.items() if not v} == {}
    assert set(cross) == set(ic.SEAMS[image]), "a listed seam is gone: delete its entry"
    assert not any(b in keep for b in ic.IMAGES[image]["stop"])


def test_every_product_module_is_claimed_by_one_side_only():
    core, simmer = ic.reached("core")[0], ic.reached("simmer")[0]
    for m in core:
        assert "simmer" not in m and "path_a" not in m, m
    for m in simmer:
        assert "torque" not in m and ".matrix_" not in m and not m.endswith(("poller", "evaluator")), m


def test_the_level_engine_finds_what_it_imports_in_the_core_image():
    mods = ic.modules(BACKEND)
    need = ic.package_needs("level_engine", mods, BACKEND)
    assert need and set(need) <= ic.reached("core")[0]


@pytest.mark.parametrize("image", ["core", "simmer"])
def test_prune_leaves_exactly_the_image(image, tmp_path):
    for d in ("app", "level_engine"):
        shutil.copytree(BACKEND / d, tmp_path / d,
                        ignore=shutil.ignore_patterns("__pycache__", "*.config", "*.duckdb"))
    before = {p.relative_to(tmp_path) for p in ic.files(image, tmp_path)}
    ic.prune(image, tmp_path)
    left = {p.relative_to(tmp_path) for p in (tmp_path / "app").rglob("*") if p.is_file()}
    assert left == before

#!/usr/bin/env python3
"""Which files of app/ an image needs — and nothing else goes into it.

One repo, two backends (docs/simmer_path_a_spec.md §12.5): Matrix + Torque, and Simmer.
Each is built from the modules its own start-up can reach, found here by reading the
imports (every `import` in every file, the ones inside functions included — a lazy
import is still a file the process may open). No module is imported or run.

    python tools/image_closure.py simmer --list          # the files, one per line
    python tools/image_closure.py simmer --check         # exit 1 if a foreign module is reachable
    python tools/image_closure.py simmer --prune DIR     # delete from DIR/app what is outside it,
                                                         # and from DIR/tools every script the
                                                         # image does not run

`--prune` is what the Dockerfile's first stage runs on its copy of the tree; the final
stage copies the result, so no layer of the image ever held the other backend's code.

Stdlib only: it runs in the build before anything is installed.
"""
from __future__ import annotations

import ast
import sys
from fnmatch import fnmatchcase
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]          # market/backend

#: What each image starts from. `main` is the shared starter; it imports a backend's
#: boot module only where that backend runs, so the OTHER backend's boot module is
#: where the walk stops (`stop`). `foreign` are the modules that belong to the other
#: backend: reaching one is a failure of `--check`, unless it is a known seam below.
#: A `foreign` name may end in `*`. `also` are packages outside app/ that ship in the image
#: and import from it: what they import is needed too. `tools` are the scripts of tools/
#: that are run INSIDE the image (the Makefile's `compose run` / `docker exec` calls): they
#: ship, what they import is needed too, and every other script of tools/ stays on the
#: host — the research and replay scripts need modules and test data no image holds.
IMAGES: dict[str, dict] = {
    "core": {
        "entry": ["app.main", "app.core_boot"],
        "stop": ["app.simmer_boot"],
        "also": ["level_engine"],                       # runs from the same image
        "foreign": ["app.simmer_*", "app.path_a", "app.path_a.*", "app.earnings_engine",
                    "app.routes.simmer"],
    },
    "simmer": {
        "entry": ["app.main", "app.simmer_boot"],
        "stop": ["app.core_boot"],
        "data": ["app/macro_calendar.json"],            # read by the Simmer calendar
        "tools": ["simmer_engine_db.py",                # make simmer-engine-restart (lease-check)
                  "simmer_fire_event.py"],              # make simmer-fire-event
        "foreign": [
            "app.poller", "app.evaluator", "app.engine", "app.bias_engine",
            "app.strategy_engine", "app.strike_profiles", "app.market_feed",
            "app.matrix_daily_summary", "app.matrix_events", "app.matrix_ledger",
            "app.matrix_signals", "app.matrix_snap", "app.level_accuracy",
            "app.torque_config", "app.torque_engine",
            "app.torque_guardian", "app.webull_order_builder", "app.session_auth",
            "app.core_boot",
            "app.routes.accuracy", "app.routes.auth_proxy", "app.routes.broker",
            "app.routes.contact", "app.routes.diag", "app.routes.internal_feed",
            "app.routes.levels_proxy", "app.routes.matrix", "app.routes.orders",
            "app.routes.session", "app.routes.snapshot", "app.routes.status",
            "app.routes.strike_profiles", "app.routes.symbols", "app.routes.torque",
        ],
    },
}

#: The places where one backend still reaches into the other: (importer, imported) →
#: why, and what removes it. `--check` passes while every foreign module is reached
#: ONLY through these. The list may only shrink: tests/test_image_split.py fails when an
#: entry is no longer needed (delete it) and when a new one appears (cut it instead).
SEAMS: dict[str, dict[tuple[str, str], str]] = {
    "core": {},
    "simmer": {},
}


def modules(root: Path) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for p in sorted((root / "app").rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        rel = p.relative_to(root).with_suffix("")
        name = ".".join(rel.parts)
        out[name[:-len(".__init__")] if name.endswith(".__init__") else name] = p
    return out


def wanted_by(name: str, path: Path, mods: dict[str, Path]) -> set[str]:
    """The modules of app/ that one file imports, anywhere in its source."""
    pkg = name if path.name == "__init__.py" else name.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), str(path))):
        if isinstance(node, ast.Import):
            wanted = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                up = pkg.split(".")
                up = up[:len(up) - (node.level - 1)]
                base = ".".join(up + ([base] if base else []))
            wanted = [base] + [f"{base}.{a.name}" for a in node.names]
        else:
            continue
        for w in wanted:
            while w and w not in mods:
                w = w.rpartition(".")[0]
            if w and w != name:
                found.add(w)
    return found


def imports(mods: dict[str, Path]) -> dict[str, set[str]]:
    """module → the modules of app/ it imports."""
    return {name: wanted_by(name, path, mods) for name, path in mods.items()}


def package_needs(package: str, mods: dict[str, Path], root: Path) -> list[str]:
    """The modules of app/ that a package outside it imports."""
    need: set[str] = set()
    for p in sorted((root / package).rglob("*.py")):
        name = ".".join(p.relative_to(root).with_suffix("").parts)
        need |= wanted_by(name[:-len(".__init__")] if name.endswith(".__init__") else name, p, mods)
    return sorted(need)


def tool_needs(image: str, mods: dict[str, Path], root: Path) -> list[str]:
    """The modules of app/ that the image's own tools import. A tree with no tools/ at all
    has none; a tree that has the folder but lacks a listed script is a broken build."""
    if not (root / "tools").is_dir():
        return []
    need: set[str] = set()
    for name in IMAGES[image].get("tools", ()):
        need |= wanted_by(f"tools.{Path(name).stem}", root / "tools" / name, mods)
    return sorted(need)


def closure(entry: list[str], edges: dict[str, set[str]], stop: list[str] = ()) -> set[str]:
    seen: set[str] = set()
    todo = [m for m in entry if m in edges]
    while todo:
        m = todo.pop()
        if m in seen or m in stop:
            continue
        seen.add(m)
        parts = m.split(".")
        todo += [".".join(parts[:i]) for i in range(1, len(parts))]     # its packages
        todo += [e for e in edges.get(m, ()) if e in edges]
    return seen


def reached(image: str, root: Path = HERE) -> tuple[set[str], dict[tuple[str, str], str]]:
    """→ (the modules the image needs, {(importer, foreign module): seam reason or ""})."""
    spec = IMAGES[image]
    mods = modules(root)
    edges = imports(mods)
    entry = (spec["entry"] + [m for d in spec.get("also", ()) for m in package_needs(d, mods, root)]
             + tool_needs(image, mods, root))
    keep = closure(entry, edges, spec.get("stop", ()))
    foreign = {m for m in mods if any(fnmatchcase(m, f) for f in spec["foreign"])}
    seams = SEAMS.get(image, {})
    cross = {(a, b): seams.get((a, b), "")
             for a in sorted(keep) if a not in foreign
             for b in sorted(edges[a]) if b in foreign and b not in spec.get("stop", ())}
    return keep, cross


def files(image: str, root: Path = HERE) -> list[Path]:
    keep, _ = reached(image, root)
    mods = modules(root)
    return sorted([mods[m] for m in keep] + [root / d for d in IMAGES[image].get("data", ())])


def prune(image: str, root: Path) -> list[Path]:
    """Delete from root/app every file the image does not need, and from root/tools every
    script it does not run → what was deleted."""
    keep = {p.resolve() for p in files(image, root)}
    keep |= {(root / "tools" / t).resolve() for t in IMAGES[image].get("tools", ())}
    gone: list[Path] = []
    for top in ("app", "tools"):
        if not (root / top).is_dir():
            continue
        for p in sorted((root / top).rglob("*"), reverse=True):
            if p.is_dir():
                if not any(p.iterdir()):
                    p.rmdir()
                continue
            if p.resolve() not in keep:
                p.unlink()
                gone.append(p)
        if (root / top).is_dir() and not any((root / top).iterdir()):
            (root / top).rmdir()
    return gone


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] not in IMAGES or argv[1] not in ("--list", "--check", "--prune"):
        print(__doc__)
        return 2
    image, what = argv[0], argv[1]
    if what == "--prune":
        root = Path(argv[2]).resolve()
        gone = prune(image, root)
        print(f"{image}: removed {len(gone)} files from {root}, {len(files(image, root))} of app/ "
              f"and {len(IMAGES[image].get('tools', ()))} of tools/ kept")
        return 0
    keep, cross = reached(image)
    if what == "--list":
        print("\n".join(str(p.relative_to(HERE)) for p in files(image)))
        return 0
    bad = {k: v for k, v in cross.items() if not v}
    for (a, b), why in sorted(cross.items()):
        print(f"{'SEAM ' if why else 'FOREIGN'} {a} -> {b}" + (f"   ({why})" if why else ""))
    print(f"{image}: {len(keep)} modules, {len(cross) - len(bad)} known seams, {len(bad)} not allowed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

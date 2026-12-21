"""Which part of the backend this process runs (env `EDGELANE_ROLE`).

One image, one codebase, two services (docs/simmer_path_a_spec.md §12.5):

  all     everything in one process — the default; local `make run`, tests.
  core    Matrix + Torque + the shared routes (auth, session, broker, contact).
          Container `edgelane-backend`.
  simmer  Simmer only: its loops and `/simmer/*`. Container `facades-simmer-engine`.

The role comes from the environment, not the config file, because both
containers mount the same `edgelane_market.config`. An unknown value stops the
boot: a typo must never start a container that silently runs nothing, or both.
"""
from __future__ import annotations

import os

ROLES = ("all", "core", "simmer")


def current() -> str:
    v = (os.environ.get("EDGELANE_ROLE") or "all").strip().lower()
    if v not in ROLES:
        raise RuntimeError(f"EDGELANE_ROLE={v!r} is not one of {', '.join(ROLES)}")
    return v


def runs_core(role: str | None = None) -> bool:
    return (role or current()) in ("all", "core")


def runs_simmer(role: str | None = None) -> bool:
    return (role or current()) in ("all", "simmer")

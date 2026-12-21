"""Simmer Path A v2 — the move catcher (docs/simmer_path_a_spec.md, Part I).

Own package, own state, own tables (pa_*). Never imports Path B code outside the
allow-list (spec §3 C1) and never edits simmer_watcher.py. main.py starts it in
exactly one place, ``wiring.start_task`` (simmer role, under the Simmer lease).
"""

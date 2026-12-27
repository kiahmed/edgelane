"""Repo watch, dry run: what a short list of GitHub organisations published lately, and
what the model makes of it (spec "Future listeners", FL-1).

Read-only and one-off. It looks backwards — repositories *created* in the last N days —
because it has no memory of what was visible before; the live watch (repo_watch.py)
uses "first seen" instead. Each one is read exactly as the watch reads it: a scan of its
names and readme, then a verdict on each document the scan picked.

    python tools/path_a_repo_watch.py --days 30 --cache /some/dir

No market data is read and nothing is written to any database. The scan goes the market
desk's route (the cheap read model when one is configured, else the free tier); the
verdict asks the main model. GitHub is read without a
login unless GITHUB_TOKEN is set in the environment (60 requests an hour without one):
``--cache`` keeps every answer on disk so a second run costs no requests. Keys are read
in code and never printed.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx                                                            # noqa: E402

from app.path_a.listen import repos as R                                # noqa: E402
from app.path_a.listen import settings as LS                            # noqa: E402

#: The first list to try. Organisation logins, checked against GitHub when run.
DEFAULT_ORGS = ("anthropics", "openai", "google-deepmind", "google-gemini", "meta-llama",
                "deepseek-ai", "xai-org", "mistralai", "bitcoin", "ethereum", "zcash")
#: Stop asking GitHub when this few requests are left, so a run never ends locked out.
KEEP_BACK = 3


class Fetch:
    """GET with an optional disk cache. Only successful answers are cached."""

    def __init__(self, client: httpx.AsyncClient, cache: Optional[Path]):
        self._c, self._dir = client, cache
        self.network = 0

    async def __call__(self, url: str, headers: Mapping[str, str]):
        key = hashlib.sha256(f"{headers.get('Accept')}|{url}".encode()).hexdigest()[:24]
        f = self._dir / f"{key}.json" if self._dir else None
        if f is not None and f.exists():
            d = json.loads(f.read_text())
            return d["status"], d["body"], {}
        r = await self._c.get(url, headers=dict(headers))
        self.network += 1
        raw = "raw" in str(headers.get("Accept"))
        try:
            body: Any = r.text if raw else r.json()
        except ValueError:
            body = None
        if f is not None and r.status_code == 200:
            f.write_text(json.dumps({"status": r.status_code, "body": body}))
        return r.status_code, body, r.headers


async def ask(llm: Any, system: str, user: str, schema: dict, stage: str
              ) -> tuple[Optional[dict], str, str]:
    """``repos.Ask`` over the engine's own call for the repo watch: the scan on the free
    tier (then the cheap model), the verdict on the main model."""
    data, model, err, _cost = await llm.repo_json(system, user, schema, stage=stage,
                                                  main=(stage == "repo_verdict"))
    return data, model or "", err or ""


def _d(t: Optional[datetime]) -> str:
    return t.strftime("%m-%d %H:%M") if t else "?"


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--orgs", default=",".join(DEFAULT_ORGS))
    ap.add_argument("--per-org", type=int, default=6, help="newest N new repositories per org")
    ap.add_argument("--cache", default=None, help="folder for GitHub answers")
    ap.add_argument("--out", default=None, help="write the report here (default: print)")
    a = ap.parse_args()

    from app.config import get_settings
    from app.path_a.listen.service import build_llm
    s, _warns, _src = await LS.load()
    s = replace(s, repos=replace(s.repos, reads_daily=500))   # a dry run is not the daily watch
    llm = build_llm(get_settings(), lambda: s)          # no ledger, no listening window
    cache = Path(a.cache) if a.cache else None
    if cache:
        cache.mkdir(parents=True, exist_ok=True)
    since = datetime.now(timezone.utc) - timedelta(days=a.days)
    L: list[str] = []
    w = L.append
    models: Counter = Counter()
    seen = read = tradable = 0
    unread: list[str] = []
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        fetch = Fetch(client, cache)
        gh = R.GitHub(fetch, os.environ.get("GITHUB_TOKEN", ""))

        def low() -> bool:
            return gh.remaining is not None and gh.remaining <= KEEP_BACK

        w(f"# Repo watch, dry run — repositories created since {since:%Y-%m-%d} (UTC)")
        w("")
        for org in [o.strip() for o in a.orgs.split(",") if o.strip()]:
            if low():
                unread.append(f"{org} (not listed)")
                continue
            status, rows = await gh.org_repos(org)
            if status != 200:
                w(f"## {org} — could not be listed (HTTP {status})")
                w("")
                continue
            owner = next((r.get("owner", {}).get("id") for r in rows if isinstance(r, dict)), None)
            new = R.newly_listed(rows, org, created_since=since, owner_id=owner)
            w(f"## {org} (id {owner}) — {len(new)} new of the newest {len(rows)}")
            seen += len(new)
            for i, repo in enumerate(new):
                head = (f"- **{repo.name}** — created {_d(repo.created_at)}, last push "
                        f"{_d(repo.pushed_at)}")
                if repo.skip:
                    w(f"{head} — not read: {repo.skip}")
                    continue
                if i >= a.per_org or low():
                    unread.append(repo.full)
                    w(f"{head} — not read this run")
                    continue
                o = await R.look(gh, lambda *x: ask(llm, *x), repo)
                if o.state == "not read":
                    w(f"{head} — not read: {o.why}")
                    continue
                read += 1
                models[o.model or "none"] += 1
                size = (f"{o.folders} folders, {o.files} files"
                        + (" in its top two levels (full listing cut short)" if o.walked else ""))
                if o.scan is None:
                    w(f"{head} — {size} — scan: no usable answer ({o.why})")
                    continue
                w(f"{head} — {size} — scan [{o.model}]: "
                  f"**{'TRADABLE' if o.scan.tradable else 'no'}** — {o.scan.why}")
                tradable += o.scan.tradable
                for d in o.docs:
                    v = d.verdict
                    if v is None:
                        w(f"  - `{d.file or d.path}` — no verdict: {d.note}")
                        continue
                    models[d.model or "none"] += 1
                    w(f"  - `{d.file}` [{d.model}] — **{v.stance.upper()}** on "
                      f"{v.asset or 'no asset'}: sentiment {v.sentiment:+g}, materiality "
                      f"{v.materiality:g}, confidence {v.confidence:g}, horizon {v.horizon}"
                      + ("" if v.is_new else ", not new"))
                    w(f"    - what: {v.what}")
                    w(f"    - means: {v.means}")
                    w(f"    - evidence ({'found in the text' if v.evidence_found else 'NOT found in the text'}): {v.evidence}")
                    for x in v.affected:
                        w(f"    - {x.ticker} **{x.direction}** ({x.confidence:g}) — {x.why}")
                    if v.flips_if:
                        w(f"    - flips if: {v.flips_if}")
            w("")
        w("## Totals")
        w(f"- new repositories: {seen} · read: {read} · judged tradable: {tradable}")
        w(f"- answered by: {dict(models) or 'nobody'}")
        w(f"- GitHub requests this run: {fetch.network} (allowance left: {gh.remaining})")
        if unread:
            w(f"- not read this run (allowance or --per-org): {', '.join(unread)}")
    text = "\n".join(L) + "\n"
    if a.out:
        Path(a.out).write_text(text)
        print(f"wrote {a.out} ({len(L)} lines)")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

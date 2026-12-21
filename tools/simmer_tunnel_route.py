#!/usr/bin/env python3
"""Route edge.facades.trade/simmer/* to the Simmer engine container.

The named Cloudflare tunnel's routing lives in Cloudflare, not in this repo
(docs/simmer_path_a_spec.md §12.5). This adds — or removes — ONE ingress rule in
front of the hostname's catch-all:

    edge.facades.trade  ^/simmer/  ->  http://facades-simmer-engine:8789

    tools/simmer_tunnel_route.py show            print the rules (changes nothing)
    tools/simmer_tunnel_route.py add             print what would change
    tools/simmer_tunnel_route.py add --apply     change it
    tools/simmer_tunnel_route.py remove --apply  roll back (all of the host → backend)

Reads CF_TUNNEL_TOKEN (for the account + tunnel ids) and CF_API_TOKEN from
deploy/.env. Every other rule and setting of the tunnel is sent back unchanged.
Never prints a secret.
"""
from __future__ import annotations

import base64
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

HOST = "edge.facades.trade"
PATH = "^/simmer/"
SERVICE = "http://facades-simmer-engine:8789"
ENV = Path(__file__).resolve().parents[1] / "deploy" / ".env"


def _env() -> dict[str, str]:
    out = {}
    for line in ENV.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip("\"'")
    return out


def _call(url: str, token: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(url, method="PUT" if body is not None else "GET",
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        return json.load(urllib.request.urlopen(req, timeout=30))
    except urllib.error.HTTPError as e:
        sys.exit(f"Cloudflare API {e.code}: {e.read().decode()[:300]}")


def is_simmer_rule(rule: dict) -> bool:
    return rule.get("hostname") == HOST and rule.get("service") == SERVICE


def with_rule(ingress: list[dict]) -> list[dict]:
    """The rules with the Simmer rule placed right before the host's first rule
    (cloudflared takes the first match). Idempotent."""
    rest = [r for r in ingress if not is_simmer_rule(r)]
    at = next((i for i, r in enumerate(rest) if r.get("hostname") == HOST), None)
    if at is None:
        sys.exit(f"no rule for {HOST} in this tunnel — nothing to put the Simmer rule in front of")
    return rest[:at] + [{"hostname": HOST, "path": PATH, "service": SERVICE}] + rest[at:]


def without_rule(ingress: list[dict]) -> list[dict]:
    return [r for r in ingress if not is_simmer_rule(r)]


def _show(ingress: list[dict]) -> None:
    for r in ingress:
        print(f"  {r.get('hostname') or '*':24} {r.get('path') or '':12} -> {r.get('service')}")


def main(argv: list[str]) -> int:
    action = argv[1] if len(argv) > 1 else "show"
    if action not in ("show", "add", "remove"):
        sys.exit(__doc__)
    env = _env()
    raw = env.get("CF_TUNNEL_TOKEN", "")
    ids = json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4)))
    url = f"https://api.cloudflare.com/client/v4/accounts/{ids['a']}/cfd_tunnel/{ids['t']}/configurations"
    config = (_call(url, env.get("CF_API_TOKEN", ""))["result"] or {}).get("config") or {}
    ingress = list(config.get("ingress") or [])
    print("now:"); _show(ingress)
    if action == "show":
        return 0
    new = with_rule(ingress) if action == "add" else without_rule(ingress)
    if new == ingress:
        print("already as wanted — nothing to change")
        return 0
    print("wanted:"); _show(new)
    if "--apply" not in argv:
        print("dry run — add --apply to change it")
        return 0
    _call(url, env.get("CF_API_TOKEN", ""), {"config": {**config, "ingress": new}})
    print("applied")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

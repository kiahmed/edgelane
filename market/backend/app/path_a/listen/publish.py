"""Market-movers publisher — the market desk as a one-time publisher (spec §18.11).

When a global account's post matters for the whole market or a sector, the desk
publishes ONE message per post to the Pub/Sub topic ``facades.market-movers``
(config ``MARKET_MOVERS_TOPIC``). Other apps (Reflex, postiz) may subscribe when
their owners choose; nothing here touches their code.

OFF by default (``MARKET_MOVERS_ENABLED=false``). Disabled, or no topic / GCP
project → logged once and skipped. Never raises. Exactly-once per item id within
the process (in-memory set), and the desk records the publish on the item's
decision step, so a re-run of the same item (restart) is visible.

The lazy PublisherClient + ``asyncio.to_thread`` pattern is a copy of
``app.simmer_events`` (Path A doesn't import it — tests/path_a/test_isolation.py).
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable, Optional

from app.path_a.listen.listeners.base import SeenSet

log = logging.getLogger("edgelane.path_a.listen.publish")

MESSAGE_VERSION = "1"
MAX_BODY_BYTES = 16_000


def _default_publisher() -> Any:
    from google.cloud import pubsub_v1          # optional dep — imported lazily
    return pubsub_v1.PublisherClient()


class MarketMoversPublisher:
    def __init__(self, app_settings: Any, *,
                 make_publisher: Callable[[], Any] = _default_publisher):
        self._s = app_settings
        self._make = make_publisher
        self._client: Any = None
        self._seen = SeenSet(2000)
        self._warned = False
        self.published = 0
        self.failed = 0

    # ------------------------------------------------------------ config --

    @property
    def topic(self) -> str:
        return str(getattr(self._s, "market_movers_topic", "") or "").strip()

    @property
    def project(self) -> str:
        return str(getattr(self._s, "gcp_project", "") or "").strip()

    def state(self) -> str:
        """"enabled" | "disabled" | "unconfigured" (on, but no topic/project)."""
        if not bool(getattr(self._s, "market_movers_enabled", False)):
            return "disabled"
        if not self.topic or not self.project:
            return "unconfigured"
        return "enabled"

    # ----------------------------------------------------------- publish --

    def _blocking(self, topic_path: str, data: bytes, attributes: dict[str, str]) -> None:
        fut = self._client.publish(topic_path, data, **attributes)
        fut.result(timeout=10)

    async def publish(self, message: dict) -> tuple[bool, str]:
        """→ (sent, reason). Never raises."""
        mid = str(message.get("id") or "")
        if not mid:
            return False, "no id"
        st = self.state()
        if st != "enabled":
            if not self._warned:
                self._warned = True
                log.info("path_a.listen: market-movers publish %s — not sent", st)
            return False, st
        if mid in self._seen:
            return False, "already published"
        try:
            data = json.dumps(message, separators=(",", ":"), default=str).encode("utf-8")
        except (TypeError, ValueError):
            return False, "not serializable"
        if len(data) > MAX_BODY_BYTES:
            return False, "message too large"
        attributes = {"product": "simmer", "kind": "market-mover", "event_id": mid,
                      "version": MESSAGE_VERSION,
                      "market_wide": "true" if message.get("market_wide") else "false"}
        try:
            if self._client is None:
                self._client = self._make()
            topic_path = self._client.topic_path(self.project, self.topic)
            await asyncio.to_thread(self._blocking, topic_path, data, attributes)
        except Exception as e:                                    # noqa: BLE001
            self.failed += 1
            log.warning("path_a.listen: market-movers publish failed: %s", type(e).__name__)
            return False, f"publish failed: {type(e).__name__}"
        self._seen.add(mid)
        self.published += 1
        return True, "published"

    def health(self) -> dict:
        return {"state": self.state(), "topic": self.topic or None,
                "published": self.published, "failed": self.failed}


def build_message(*, item_id: str, at: str, author: Optional[str], url: Optional[str],
                  headline: str, gist: str, market_wide: bool, market_direction: str,
                  materiality: float, sectors: list[dict], tickers: list[dict],
                  etfs: Optional[list[dict]] = None) -> dict:
    """The topic's message body (schema in spec §18.11). ``tickers`` = the model's
    calls (with its confidence); ``etfs`` = ETFs the code derived from a sector or a
    market-wide call (``derived: true``, no confidence)."""
    return {"id": item_id, "at": at, "source": "x", "author": author, "url": url,
            "headline": headline[:400], "gist": gist[:200], "market_wide": bool(market_wide),
            "market_direction": market_direction, "materiality": round(float(materiality), 2),
            "sectors": sectors[:8], "tickers": tickers[:6],
            "etfs": [{**e, "derived": True} for e in (etfs or [])][:6],
            "version": MESSAGE_VERSION}

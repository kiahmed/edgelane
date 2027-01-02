"""Bitcoin's signals and warnings as alerts (owner, 2027-01-01): a row in ``simmer_alerts``
like every other alert, so it shows in the dashboard's feed and is mailed when the user's
own email setting is on (``app.alert_mail``). For the admins: they alone see Bitcoin.

State ``bitcoin``; ``payload.kind`` is ``signal`` or ``warning``. A new one takes the place of
the last of its kind, never of the other: a warning does not hide a signal.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional
from uuid import NAMESPACE_URL, uuid5

from app.path_a.listen.trial_alerts import place_alert
from app.path_a.prompts import to_et

log = logging.getLogger("edgelane.path_a.listen.btc_alerts")

STATE, SYMBOL = "bitcoin", "BTC-USD"


class BtcAlerts:
    def __init__(self, db: Any, admins: Callable[[], Iterable[str]],
                 mail: Optional[Callable[[dict], Any]] = None):
        self._db, self._admins, self._mail = db, admins, mail

    async def send(self, alert: dict, at: datetime, told: set[str]) -> tuple[bool, Optional[str]]:
        """Write ``alert`` (kind, title, text, side, price, score) for every admin not in
        ``told`` yet → (done, fault). Not done: call again with the same ``told``."""
        who = sorted({str(x).strip() for x in self._admins() if str(x).strip()})
        if not who:
            return False, "no admin user is set (SIMMER_ADMIN_USER_IDS)"
        fault = None
        refused = getattr(self._db, "RowRefused", ())

        def written(row: dict) -> None:                # at once: a stop a moment later must
            told.add(row["user_id"])                   # not write and mail it a second time
            if self._mail is not None:
                self._mail(row)
        for uid in who:
            if uid in told:
                continue
            # the same id at every try: one whose answer was lost is found, not written twice
            row = {"id": str(uuid5(NAMESPACE_URL, f"{uid}|{at.isoformat()}|{alert['kind']}|{alert.get('title')}")),
                   "user_id": uid, "symbol": SYMBOL, "expiration": to_et(at).date().isoformat(),
                   "score": round(float(alert.get("score") or 0), 2), "state": STATE, "structure": None,
                   "payload": {"path": "bitcoin", "fired_at": at.astimezone(timezone.utc).isoformat(),
                               **{k: alert.get(k) for k in ("kind", "title", "text", "side", "price")}}}
            try:
                _, why = await place_alert(self._db, row, at, mail=written,
                                           same={"payload->>kind": f"eq.{alert['kind']}"})
            except refused:
                told.add(uid)                          # trying again cannot help
                why = "the database refused it for one of the admins (SIMMER_ADMIN_USER_IDS)"
            except Exception as e:                                # noqa: BLE001
                why = f"the alert could not be written ({type(e).__name__})"
            if why:
                fault = why
                log.warning("btc alert: %s", why)
        return told >= set(who), fault

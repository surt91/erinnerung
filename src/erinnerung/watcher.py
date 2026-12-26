"""Beobachtungen: Quellen regelmäßig abfragen und melden, wenn etwas zutrifft.

Läuft neben dem Taktgeber her, damit eine lahme Webseite keine Erinnerung aufhält.
Gemeldet wird der *Wechsel* von 'trifft nicht zu' auf 'trifft zu'. Daraus wird eine
gewöhnliche offene Instanz, und ab da gilt alles, was für Erinnerungen gilt:
nachhaken, schlummern, Nachtruhe.
"""

from __future__ import annotations

import asyncio
import html
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

import httpx

from . import sources
from .config import Watch
from .engine import MISSING_GRACE, Engine
from .sources import RateLimited, SourceError
from .store import WatchState

log = logging.getLogger(__name__)

CHECK_TIMEOUT = 60.0  # Sekunden für eine Abfrage, einschließlich Umleitungen
FAILURES_UNTIL_REPORT = 3  # so oft darf es wackeln, bevor der Chat davon erfährt
MAX_BACKOFF = timedelta(hours=24)


class Watcher:
    def __init__(
        self,
        engine: Engine,
        notify: Callable[[str], Awaitable[None]],
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.engine = engine
        self._notify = notify
        self._transport = transport
        # Wie Engine._missing_since, nur für den gemerkten Stand der Beobachtungen.
        self._missing_since: dict[str, datetime] = {}

    async def check(self) -> None:
        """Alles abfragen, was an der Reihe ist."""
        if self.engine.paused:
            return
        self._forget_missing()
        for watch in list(self.engine.config.watches.values()):
            state = self._state(watch)
            if self._due(watch, state):
                await self._check_one(watch, state)

    # -- Zeitplan ----------------------------------------------------------

    def _state(self, watch: Watch) -> WatchState:
        source = watch.source.model_dump_json()
        state = self.engine.store.watch_state(watch.id)
        if state is None or state.source != source:
            # Neu, oder es wird etwas anderes abgefragt: der alte Stand sagt nichts mehr.
            return WatchState(watch_id=watch.id, source=source)
        return state

    def _due(self, watch: Watch, state: WatchState) -> bool:
        if state.checked_at is None:
            return True
        return self.engine.clock() >= (state.retry_at or state.checked_at + watch.interval)

    def _forget_missing(self) -> None:
        """Stand gelöschter Beobachtungen wegwerfen, damit sie später neu beginnen können."""
        now = self.engine.clock()
        for watch_id in self.engine.store.watch_ids():
            if watch_id in self.engine.config.watches:
                self._missing_since.pop(watch_id, None)
            elif now - self._missing_since.setdefault(watch_id, now) >= MISSING_GRACE:
                self.engine.store.forget_watch(watch_id)
                del self._missing_since[watch_id]

    # -- Abfrage -----------------------------------------------------------

    async def _check_one(self, watch: Watch, state: WatchState) -> None:
        error: SourceError | None = None
        met, detail = False, ""
        try:
            async with asyncio.timeout(CHECK_TIMEOUT), sources.client(self._transport) as http:
                readings = await watch.source.fetch(http)
            met, reading = sources.evaluate(watch.when, readings)
            detail = reading.detail
        except SourceError as exc:
            error = exc
        except TimeoutError:
            error = SourceError("antwortet nicht rechtzeitig")
        except Exception as exc:
            # Auch das muss als Versuch zählen, sonst käme die nächste Abfrage sofort.
            log.exception("Beobachtung '%s': unerwarteter Fehler", watch.id)
            error = SourceError(f"unerwarteter Fehler ({type(exc).__name__})", permanent=True)

        if self.engine.config.watches.get(watch.id) != watch:
            return  # inzwischen geändert oder gelöscht, der nächste Durchlauf sieht es

        if error is not None:
            await self._failed(watch, state, error)
            return

        seen = WatchState(
            watch_id=watch.id,
            source=state.source,
            met=met,
            checked_at=self.engine.clock(),
            note=detail,
        )
        # Die Reihenfolge zählt, falls dazwischen etwas abbricht: lieber einmal zu viel
        # melden als eine Bedingung für gemeldet halten, von der niemand weiß.
        if met:
            await self.engine.raise_watch(watch, detail, fresh=not state.met)
            self.engine.store.save_watch(seen)
        else:
            self.engine.store.save_watch(seen)
            await self.engine.clear_watch(watch)
        log.info("Beobachtung '%s': %s (%s)", watch.id, detail, "trifft zu" if met else "nein")

    async def _failed(self, watch: Watch, state: WatchState, error: SourceError) -> None:
        now = self.engine.clock()
        failures = state.failures + 1
        wait = watch.interval
        if isinstance(error, RateLimited):
            wait = min(wait * 2 ** min(failures, 10), max(wait, MAX_BACKOFF))
            wait = max(wait, error.retry_after or timedelta(0))
        log.warning("Beobachtung '%s': %s — nächster Versuch in %s", watch.id, error, wait)

        # Nachts nicht: ist es am Morgen immer noch kaputt, kommt die Meldung dann.
        report = (
            not state.reported
            and (error.permanent or failures >= FAILURES_UNTIL_REPORT)
            and not self.engine.quiet_at(now)
        )
        self.engine.store.save_watch(
            WatchState(
                watch_id=watch.id,
                source=state.source,
                met=state.met,  # ein Fehler sagt nichts darüber, ob es noch zutrifft
                checked_at=now,
                retry_at=now + wait,
                failures=failures,
                reported=state.reported or report,
                note=str(error),
            )
        )
        if report:
            await self._notify(
                f"⚠️ <b>Beobachtung klappt nicht: {html.escape(watch.title[:200], quote=False)}</b>\n"
                f"{html.escape(str(error), quote=False)}\n"
                "Ich versuche es weiter, melde das aber nicht noch einmal. Stand: /beobachtet"
            )

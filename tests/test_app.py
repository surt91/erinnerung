"""Der Service als Ganzes — vor allem sein Auffangnetz für Telegram-Fehler."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from telegram.error import NetworkError

from erinnerung.app import Service
from erinnerung.config import ConfigError
from erinnerung.engine import HEARTBEAT

from .conftest import FakeClock, FakeNotifier, local

CHAT_ID = 4242
TOKEN = "123456:abcdefghijklmnopqrstuvwxyz"


class Postfach:
    """Nimmt Systemmeldungen an, statt sie nach Telegram zu schicken."""

    def __init__(self) -> None:
        self.notices: list[str] = []

    async def notify(self, text: str) -> None:
        self.notices.append(text)


@pytest.fixture
def service(tmp_path):
    (tmp_path / "settings.yaml").write_text("timezone: Europe/Berlin\n", encoding="utf-8")
    service = Service(
        config_dir=tmp_path, db_path=tmp_path / "state.db", token=TOKEN, chat_id=CHAT_ID
    )
    service.notifier = Postfach()
    yield service
    service.store.close()


def context(error: Exception):
    return SimpleNamespace(error=error)


async def test_fehler_im_handler_landet_im_chat(service):
    await service._on_error("/offen", context(ValueError("kaputt")))

    assert len(service.notifier.notices) == 1
    assert "ValueError: kaputt" in service.notifier.notices[0]


async def test_derselbe_fehler_meldet_sich_nur_einmal(service):
    await service._on_error("/offen", context(ValueError("kaputt")))
    await service._on_error("/offen", context(ValueError("kaputt")))
    await service._on_error("/offen", context(ValueError("etwas anderes")))

    assert len(service.notifier.notices) == 2, "Wiederholungen bleiben im Log"


async def test_netzwerkfehler_bleibt_im_log(service):
    await service._on_error(None, context(NetworkError("Verbindung weg")))

    assert service.notifier.notices == [], "das Polling fängt sich selbst"


KAPUTT = "reminders: [{id: x, title: t}]"
HEIL = "reminders: [{id: x, title: Wäsche, schedule: {every: day, at: '18:00'}}]"


async def test_start_mit_kaputter_yaml_wartet_auf_korrektur(tmp_path):
    (tmp_path / "a.yaml").write_text(HEIL, encoding="utf-8")
    db = tmp_path / "state.db"

    def start() -> Service:
        service = Service(config_dir=tmp_path, db_path=db, token=TOKEN, chat_id=CHAT_ID)
        service.notifier = Postfach()
        service.engine.notifier = FakeNotifier()
        return service

    # Vorher lief alles, eine Erinnerung ist offen.
    service = start()
    clock = service.engine.clock = FakeClock(local(2026, 8, 7, 17, 59))
    await service.engine.tick()
    clock.advance(minutes=2)
    await service.engine.tick()
    assert len(service.store.open_occurrences()) == 1
    service.store.close()

    (tmp_path / "a.yaml").write_text(KAPUTT, encoding="utf-8")
    service = start()
    service.engine.clock = clock
    takt = asyncio.create_task(service._tick_loop())
    await asyncio.sleep(0.05)
    takt.cancel()
    assert "schedule" in service.notifier.notices[0], "der Fehler steht im Chat"

    clock.advance(hours=25)
    await service.engine.tick()
    assert len(service.store.open_occurrences()) == 1, "offen bleibt offen"
    assert service.store.get_time(HEARTBEAT) == clock.moment, "der Healthcheck bleibt grün"

    (tmp_path / "a.yaml").write_text(HEIL, encoding="utf-8")
    assert "neu geladen" in service.reload()
    result = await service.engine.tick()
    assert len(result.created) == 1, "was währenddessen fällig war, wird nachgeholt"
    service.store.close()


async def test_syncthing_konfliktkopie_wird_gemeldet_statt_geladen(service, tmp_path):
    (tmp_path / "a.yaml").write_text(HEIL, encoding="utf-8")
    kopie = "a.sync-conflict-20260807-120000-ABCDEFG.yaml"
    (tmp_path / kopie).write_text(HEIL, encoding="utf-8")

    message = service.reload()
    assert "1 Erinnerungen" in message
    assert kopie in message


async def test_fehlender_ordner_bleibt_ein_startfehler(tmp_path):
    with pytest.raises(ConfigError):
        Service(config_dir=tmp_path / "x", db_path=tmp_path / "s.db", token=TOKEN, chat_id=1)


async def test_fehlerhandler_ist_registriert(service):
    assert service.application.error_handlers, "sonst schluckt PTB die Ausnahmen"

"""Die Telegram-Schicht gegen einen erfundenen Bot."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from telegram import Chat, InaccessibleMessage, Message, MessageEntity, Update, User
from telegram.error import BadRequest, RetryAfter, TimedOut
from telegram.ext import ApplicationBuilder

from erinnerung import bot as bot_module
from erinnerung.bot import BotHandlers, TelegramNotifier
from erinnerung.config import INBOX_FILE, Reminder, Watch, load_config
from erinnerung.engine import Engine
from erinnerung.schedule import Schedule
from erinnerung.store import Store, WatchState

from .conftest import FakeClock, local, make_config

CHAT_ID = 4242


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[SimpleNamespace] = []
        self.deleted: list[int] = []
        self.cleared: list[int] = []
        self._next_id = 500

    async def send_message(self, chat_id, text, reply_markup=None, parse_mode=None):
        self._next_id += 1
        self.sent.append(
            SimpleNamespace(
                chat_id=chat_id, text=text, markup=reply_markup, message_id=self._next_id
            )
        )
        return SimpleNamespace(message_id=self._next_id)

    async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
        self.cleared.append(message_id)

    async def delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)


class Holder:
    """Steht für den Service: Notifier und Handler greifen darüber auf die Engine zu."""

    engine: Engine | None = None
    notifier: TelegramNotifier | None = None


@pytest.fixture
def wired(tmp_path):
    holder = Holder()
    application = SimpleNamespace(bot=FakeBot())
    notifier = TelegramNotifier(application, CHAT_ID, holder)

    reminder = Reminder(
        id="muell",
        title="Biotonne rausstellen",
        text="Deckel zu.",
        schedule=Schedule(every="friday", at="18:00"),
        nag={"interval": "30m"},
    )
    store = Store(tmp_path / "state.db")
    clock = FakeClock(local(2026, 8, 7, 17, 59))
    engine = Engine(store, make_config(reminder), notifier, clock=clock)
    holder.engine = engine
    holder.notifier = notifier

    yield SimpleNamespace(
        engine=engine, clock=clock, bot=application.bot, notifier=notifier, holder=holder
    )
    store.close()


async def test_nachricht_enthaelt_titel_und_knoepfe(wired):
    await wired.engine.tick()
    wired.clock.advance(minutes=2)
    await wired.engine.tick()

    assert len(wired.bot.sent) == 1
    message = wired.bot.sent[0]
    assert message.chat_id == CHAT_ID
    assert "Biotonne rausstellen" in message.text
    assert "Deckel zu." in message.text
    assert "fällig seit 18:00" in message.text

    buttons = [button.text for row in message.markup.inline_keyboard for button in row]
    assert buttons[0].startswith("✅")
    assert any("morgen" in button for button in buttons)


async def test_erneutes_nerven_raeumt_die_alte_nachricht_weg(wired):
    await wired.engine.tick()
    wired.clock.advance(minutes=2)
    await wired.engine.tick()
    erste = wired.bot.sent[0].message_id

    wired.clock.advance(minutes=31)
    await wired.engine.tick()

    assert wired.bot.deleted == [erste], "die alte Nachricht verschwindet, die neue meldet sich"
    assert len(wired.bot.sent) == 2
    assert "2. Erinnerung" in wired.bot.sent[1].text


async def test_vorlauf_zeigt_den_eigentlichen_termin(wired, tmp_path):
    reminder = Reminder(
        id="geschenk",
        title="Geschenk besorgen",
        schedule=Schedule(every="year", date="10-12", at="09:00"),
        lead="3d",
    )
    wired.engine.config = make_config(reminder)
    wired.clock.set(local(2026, 10, 9, 8, 59))
    await wired.engine.tick()
    wired.clock.advance(minutes=2)
    await wired.engine.tick()

    text = wired.bot.sent[-1].text
    assert "Termin: Mo, 12.10.2026 um 09:00" in text
    assert "in 3 Tagen" in text


async def test_sonderzeichen_im_titel_brechen_nichts(wired):
    reminder = Reminder(
        id="html",
        title="Steuer <b>fällig</b> & Co",
        schedule=Schedule(every="day", at="18:00"),
    )
    wired.engine.config = make_config(reminder)
    await wired.engine.tick()
    wired.clock.advance(minutes=2)
    await wired.engine.tick()

    text = wired.bot.sent[-1].text
    assert "&lt;b&gt;fällig&lt;/b&gt; &amp; Co" in text


class FakeMessage:
    def __init__(self, text: str) -> None:
        self.text = text
        self.replies: list[str] = []

        self.markups: list = []

    async def reply_text(self, text, parse_mode=None, reply_markup=None) -> None:
        self.replies.append(text)
        self.markups.append(reply_markup)


def command(text: str):
    """Ein Update, wie es der CommandHandler durchreicht."""
    message = FakeMessage(text)
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=CHAT_ID), effective_message=message
    ), message


@pytest.fixture
def neu(tmp_path):
    """Handler samt echtem Konfigordner — /neu schreibt schließlich Dateien."""
    (tmp_path / "settings.yaml").write_text("timezone: Europe/Berlin\n", encoding="utf-8")

    class FakeService:
        config_dir = tmp_path

        def __init__(self) -> None:
            self.config = load_config(tmp_path)
            self.own_writes = 0

        def expect_own_write(self) -> None:
            self.own_writes += 1

        def reload(self) -> str:
            self.config = load_config(self.config_dir)
            self.engine.config = self.config
            return "♻️ neu geladen"

    service = FakeService()
    store = Store(tmp_path / "state.db")
    service.engine = Engine(store, service.config, None, clock=FakeClock(local(2026, 8, 3, 12)))
    service.notifier = None

    yield SimpleNamespace(
        handlers=BotHandlers(service, CHAT_ID), service=service, config_dir=tmp_path
    )
    store.close()


async def test_neu_legt_die_erinnerung_an(neu):
    update, message = command("/neu freitag 18:00 Biotonne rausstellen\nDeckel zu.")
    await neu.handlers.new(update, None)

    reminder = neu.service.config.reminders["biotonne-rausstellen"]
    assert reminder.title == "Biotonne rausstellen"
    assert reminder.text == "Deckel zu."
    assert reminder.schedule.cron_expr == "0 18 * * FRI"
    assert (neu.config_dir / INBOX_FILE).is_file()

    antwort = message.replies[-1]
    assert "Biotonne rausstellen" in antwort
    assert "jeden Freitag um 18:00" in antwort
    assert "Fr, 07.08.2026 um 18:00" in antwort, "die erste Fälligkeit steht in der Antwort"


async def test_neu_nennt_bei_einmaligem_den_abstand(neu):
    update, message = command("/neu in 2h Wäsche aufhängen")
    await neu.handlers.new(update, None)

    assert "einmalig am Mo, 03.08.2026 um 14:00 (in 2 h)" in message.replies[-1]


async def test_neu_meldet_den_eigenen_schreibvorgang_an(neu):
    update, _ = command("/neu täglich 19:00 Pflanzen gießen")
    await neu.handlers.new(update, None)
    assert neu.service.own_writes == 1, "der Dateiwatch soll deswegen nicht meckern"


async def test_neu_weicht_auch_der_id_einer_beobachtung_aus(neu):
    update, _ = command("/neu täglich 19:00 Pflanzen gießen")
    await neu.handlers.new(update, None)
    (vergeben,) = neu.service.config.reminders
    (neu.config_dir / INBOX_FILE).unlink()
    (neu.config_dir / "w.yaml").write_text(
        f"watches: [{{id: {vergeben}, title: t, when: {{available: true}}, "
        "source: {type: shopify, url: 'https://shop.example/products/a'}}]",
        encoding="utf-8",
    )

    await neu.handlers.new(update, None)
    config = load_config(neu.config_dir)
    assert len(config.reminders) == len(config.watches) == 1


async def test_neu_ohne_verstaendliche_zeitangabe_erklaert_sich(neu):
    update, message = command("/neu Irgendwann mal aufräumen")
    await neu.handlers.new(update, None)

    assert "⚠️" in message.replies[-1]
    assert "/neu freitag 18:00" in message.replies[-1], "die Hilfe kommt gleich mit"
    assert not (neu.config_dir / INBOX_FILE).exists()
    assert not neu.service.config.reminders


async def test_neu_ohne_argumente_zeigt_die_hilfe(neu):
    update, message = command("/neu")
    await neu.handlers.new(update, None)

    assert message.replies[-1].startswith("<b>/neu</b>")
    assert not (neu.config_dir / INBOX_FILE).exists()


async def test_neu_aus_fremdem_chat_wird_ignoriert(neu):
    message = FakeMessage("/neu täglich 19:00 Pflanzen gießen")
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=99), effective_message=message)
    await neu.handlers.new(update, None)

    assert message.replies == []
    assert not (neu.config_dir / INBOX_FILE).exists()


async def test_handler_lassen_sich_registrieren():
    """Fängt Vertipper in der Verdrahtung, ohne echtes Telegram."""
    application = ApplicationBuilder().token("123456:abcdefghijklmnopqrstuvwxyz").build()
    BotHandlers(Holder(), CHAT_ID).register(application)

    handlers = application.handlers[0]
    commands = {
        command for handler in handlers for command in getattr(handler, "commands", None) or []
    }
    assert {
        "neu",
        "offen",
        "erledigt",
        "snooze",
        "plan",
        "beobachtet",
        "status",
        "reload",
    } <= commands


# -- Fehlerhandling ---------------------------------------------------------


@pytest.fixture(autouse=True)
def sofort_wiederholen(monkeypatch):
    """Wartezeiten zwischen den Versuchen interessieren im Test nicht."""
    monkeypatch.setattr(bot_module, "RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(bot_module.asyncio, "sleep", _no_sleep)


async def _no_sleep(_seconds) -> None:
    return None


class FlakyBot(FakeBot):
    """Wirft die vorgegebenen Fehler, bevor er sich zum Senden bequemt."""

    def __init__(self, *errors: Exception) -> None:
        super().__init__()
        self.errors = list(errors)
        self.attempts = 0

    async def send_message(self, *args, **kwargs):
        self.attempts += 1
        if self.errors:
            raise self.errors.pop(0)
        return await super().send_message(*args, **kwargs)


async def test_zustellung_uebersteht_einen_netzwerkwackler(wired):
    flaky = FlakyBot(TimedOut(), RetryAfter(1))
    wired.notifier.application.bot = flaky

    await wired.engine.tick()
    wired.clock.advance(minutes=2)
    await wired.engine.tick()

    assert flaky.attempts == 3, "zwei Fehlversuche, dann kommt sie durch"
    assert "Biotonne rausstellen" in flaky.sent[-1].text
    offen = wired.engine.store.open_occurrences()
    assert offen[0].message_id == flaky.sent[-1].message_id


async def test_dauerhafter_fehler_laesst_die_erinnerung_offen(wired, caplog):
    flaky = FlakyBot(TimedOut(), TimedOut(), TimedOut())
    wired.notifier.application.bot = flaky

    await wired.engine.tick()
    wired.clock.advance(minutes=2)
    await wired.engine.tick()

    assert flaky.attempts == 3, "nach drei Versuchen ist Schluss"
    assert flaky.sent == []
    offen = wired.engine.store.open_occurrences()
    assert offen and offen[0].message_id is None, "ohne Nachricht wird beim nächsten Mal genervt"


async def test_abgelehnte_nachricht_wird_nicht_wiederholt(wired):
    flaky = FlakyBot(*[BadRequest("chat not found")] * 5)
    wired.notifier.application.bot = flaky

    await wired.engine.tick()
    wired.clock.advance(minutes=2)
    await wired.engine.tick()

    assert flaky.attempts == 1, "was Telegram ablehnt, lehnt es auch beim zweiten Mal ab"


async def test_kommandoantwort_scheitert_ohne_absturz(neu):
    class StureMessage(FakeMessage):
        async def reply_text(self, text, parse_mode=None):
            raise TimedOut()

    message = StureMessage("/neu täglich 19:00 Pflanzen gießen")
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=CHAT_ID), effective_message=message)

    await neu.handlers.new(update, None)

    assert "pflanzen-giessen" in neu.service.config.reminders, "angelegt ist sie trotzdem"


async def test_nach_gescheiterter_zustellung_kommt_sie_im_naechsten_durchlauf(wired):
    flaky = FlakyBot(TimedOut(), TimedOut(), TimedOut())
    wired.notifier.application.bot = flaky

    await wired.engine.tick()
    wired.clock.advance(minutes=2)
    await wired.engine.tick()
    assert flaky.sent == []

    wired.clock.advance(seconds=30)
    await wired.engine.tick()
    assert len(flaky.sent) == 1, "nicht erst nach dem Nag-Intervall"
    assert "2. Erinnerung" not in flaky.sent[0].text, "die erste kam ja nie an"


async def test_plan_zeigt_bei_laufendem_vorlauf_den_naechsten_termin(wired):
    wired.engine.config = make_config(
        Reminder(
            id="geschenk",
            title="Geschenk besorgen",
            schedule=Schedule(every="year", date="10-12", at="09:00"),
            lead="3d",
        )
    )
    wired.clock.set(local(2026, 10, 10, 12))  # Erinnerung kam gestern, Termin ist übermorgen
    update, message = command("/plan")
    await BotHandlers(wired.holder, CHAT_ID).plan(update, None)

    assert "vor " not in message.replies[-1]
    assert "09.10.2027 um 09:00" in message.replies[-1]


async def test_knopf_an_uralter_nachricht_wirkt_ohne_fehler(wired):
    await wired.engine.tick()
    wired.clock.advance(minutes=2)
    result = await wired.engine.tick()
    answers: list[str | None] = []

    async def merken(text=None) -> None:
        answers.append(text)

    chat = Chat(id=CHAT_ID, type="private")
    query = SimpleNamespace(
        data=f"done:{result.created[0].id}",
        message=InaccessibleMessage(chat=chat, message_id=1),
        answer=merken,
    )
    update = SimpleNamespace(effective_chat=chat, callback_query=query)
    await BotHandlers(wired.holder, CHAT_ID).on_button(update, None)

    assert answers == ["✅ erledigt"]
    assert wired.engine.store.open_occurrences() == []


async def test_neu_bei_kaputter_inbox_sagt_bescheid(neu):
    kaputt = "reminders:\n  # angelegt\n[]\n"
    (neu.config_dir / INBOX_FILE).write_text(kaputt, encoding="utf-8")
    update, message = command("/neu täglich 19:00 Pflanzen gießen")
    await neu.handlers.new(update, None)

    assert "Nicht angelegt" in message.replies[-1]
    assert neu.service.own_writes == 0, "die nächste Reload-Meldung gehört dem Nutzer"
    assert (neu.config_dir / INBOX_FILE).read_text(encoding="utf-8") == kaputt


async def test_neu_schreibt_nichts_solange_eine_andere_datei_kaputt_ist(neu):
    andere = neu.config_dir / "andere.yaml"
    andere.write_text("reminders: [{id: x}]", encoding="utf-8")
    update, message = command("/neu täglich 19:00 Pflanzen gießen")

    for _ in range(2):
        await neu.handlers.new(update, None)
        assert "andere.yaml" in message.replies[-1]
    assert not (neu.config_dir / INBOX_FILE).exists()

    andere.unlink()
    await neu.handlers.new(update, None)
    assert set(neu.service.config.reminders) == {"pflanzen-giessen"}


async def test_bearbeitete_nachricht_loest_kein_kommando_aus():
    application = ApplicationBuilder().token("123456:abcdefghijklmnopqrstuvwxyz").build()
    application.bot._bot_user = User(id=1, first_name="Bot", is_bot=True, username="testbot")
    BotHandlers(Holder(), CHAT_ID).register(application)
    message = Message(
        message_id=1,
        date=local(2026, 8, 7),
        chat=Chat(id=CHAT_ID, type="private"),
        from_user=User(id=2, first_name="Ich", is_bot=False),
        text="/neu 18:00 Test",
        entities=[MessageEntity(type="bot_command", offset=0, length=4)],
    )
    message.set_bot(application.bot)

    def reagiert(update: Update) -> bool:
        checks = [handler.check_update(update) for handler in application.handlers[0]]
        return any(check not in (None, False) for check in checks)

    assert reagiert(Update(1, message=message))
    assert not reagiert(Update(2, edited_message=message))


@pytest.fixture
async def zwei_offene(wired):
    """Zwei verschiedene Erinnerungen, deren ids gleich anfangen."""
    wired.engine.config = make_config(
        *(
            Reminder(id=i, title=i.title(), schedule=Schedule(every="friday", at="18:00"))
            for i in ("mama", "muell")
        )
    )
    await wired.engine.tick()
    wired.clock.advance(minutes=2)
    await wired.engine.tick()
    wired.handlers = BotHandlers(wired.holder, CHAT_ID)
    return wired


async def druecke(wired, data: str) -> None:
    async def nichts(*_args, **_kwargs) -> None: ...

    chat = Chat(id=CHAT_ID, type="private")
    message = InaccessibleMessage(chat=chat, message_id=1)
    query = SimpleNamespace(data=data, message=message, answer=nichts)
    await wired.handlers.on_button(SimpleNamespace(effective_chat=chat, callback_query=query), None)


async def test_erledigt_fragt_bei_mehreren_treffern_nach(zwei_offene):
    wired = zwei_offene
    update, message = command("/erledigt m")
    await wired.handlers.done(update, SimpleNamespace(args=["m"]))

    assert len(wired.engine.store.open_occurrences()) == 2, "nicht raten"
    assert "Welche" in message.replies[-1]
    (muell,) = wired.engine.store.open_for_reminder("muell")
    buttons = [row[0] for row in message.markups[-1].inline_keyboard]
    (data,) = [b.callback_data for b in buttons if "Muell" in b.text]

    await druecke(wired, data)
    assert [o.reminder_id for o in wired.engine.store.open_occurrences()] == ["mama"]
    assert wired.bot.cleared == [muell.message_id], "auch die Erinnerung verliert ihre Knöpfe"

    await wired.handlers.done(update, SimpleNamespace(args=["m"]))
    assert wired.engine.store.open_occurrences() == [], "eindeutig: ohne Rückfrage"


async def test_snooze_fragt_bei_mehreren_treffern_nach(zwei_offene):
    wired = zwei_offene
    update, message = command("/snooze m 1h30m")
    await wired.handlers.snooze(update, SimpleNamespace(args=["m", "1h30m"]))
    assert all(o.snoozed_until is None for o in wired.engine.store.open_occurrences())

    await druecke(wired, message.markups[-1].inline_keyboard[0][0].callback_data)
    (until,) = [o.snoozed_until for o in wired.engine.store.open_occurrences() if o.snoozed_until]
    assert until - wired.clock.moment == timedelta(minutes=90)

    await wired.handlers.snooze(update, SimpleNamespace(args=["m", "bald"]))
    assert "nicht verstanden" in message.replies[-1]


async def test_lange_listen_kommen_in_mehreren_nachrichten(wired):
    wired.engine.config = make_config(
        *(
            Reminder(
                id=f"nr-{n}",
                title=f"Erinnerung <{n}> mit einem etwas längeren Titel",
                schedule=Schedule(every="friday", at="18:00"),
            )
            for n in range(100)
        )
    )
    await wired.engine.tick()
    wired.clock.advance(minutes=2)
    await wired.engine.tick()
    handlers = BotHandlers(wired.holder, CHAT_ID)

    for handler in (handlers.plan, handlers.open_items):
        update, message = command("/x")
        await handler(update, None)
        assert len(message.replies) > 1
        assert all(len(text) <= 4096 for text in message.replies)
        assert all(text.count("<b>") == text.count("</b>") for text in message.replies)
        ganz = "\n".join(message.replies)
        assert all(f"&lt;{n}&gt;" in ganz for n in range(100))


async def test_ueberlange_beschreibung_wird_gekuerzt_zugestellt(wired):
    wired.engine.config = make_config(
        Reminder(id="x", title="t" * 500, text="x" * 9000, schedule=Schedule(every="day"))
    )
    wired.clock.set(local(2026, 8, 7, 8, 59))
    await wired.engine.tick()
    wired.clock.advance(minutes=2)
    await wired.engine.tick()
    assert len(wired.bot.sent[-1].text) <= 4096


# -- Beobachtungen ----------------------------------------------------------


@pytest.fixture
def beobachtet(wired):
    watch = Watch(
        id="filament",
        title="Filament <verfügbar>",
        source={"type": "shopify", "url": "https://shop.example/products/a?x=1", "variant": 7},
        when={"available": True},
    )
    wired.engine.config.watches[watch.id] = watch
    return watch


async def test_beobachtung_nennt_messwert_und_link(wired, beobachtet):
    await wired.engine.raise_watch(beobachtet, "Rot & Blau · 42,99", fresh=True)
    await wired.engine.tick()

    text = wired.bot.sent[0].text
    assert "Filament &lt;verfügbar&gt;" in text
    assert "Rot &amp; Blau · 42,99" in text
    assert "https://shop.example/products/a?variant=7" in text
    assert "gemeldet 17:59" in text


async def test_beobachtet_zeigt_den_letzten_stand(wired, beobachtet):
    handlers = BotHandlers(wired.holder, CHAT_ID)

    async def antwort() -> str:
        update, message = command("/beobachtet")
        await handlers.watches(update, None)
        return message.replies[-1]

    assert "noch nicht geprüft" in await antwort()

    stand = WatchState("filament", "", checked_at=wired.clock.moment, note="42,99 · ausverkauft")
    wired.engine.store.save_watch(stand)
    assert "42,99 · ausverkauft (Fr, 07.08.2026 um 17:59)" in await antwort()

    wired.engine.store.save_watch(replace(stand, failures=1, note="HTTP 404"))
    assert "⚠️ HTTP 404" in await antwort()

    wired.engine.config.watches.clear()
    assert "keine Beobachtung" in await antwort()

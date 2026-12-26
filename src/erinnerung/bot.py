"""Telegram: Zustellung, Knöpfe, Kommandos.

Der Bot hängt per Long-Polling an Telegram — es muss also kein Port nach außen
offen sein und kein Reverse Proxy davor.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from ruamel.yaml.error import YAMLError as RuamelYAMLError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ParseMode
from telegram.error import (
    BadRequest,
    Forbidden,
    NetworkError,
    RetryAfter,
    TelegramError,
    TimedOut,
)
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, filters
from yaml import YAMLError

from . import compose
from . import format as fmt
from .config import INBOX_FILE, TOMORROW_ALIASES, ConfigError, Entry, Watch, load_config
from .duration import format_duration, parse_duration
from .engine import HEARTBEAT, Engine, snooze_label
from .schedule import next_occurrence
from .store import ACKED, OPEN, Occurrence, Store

log = logging.getLogger(__name__)

DONE = "done"
SKIP = "skip"
SNOOZE = "snooze"

_COMMAND = re.compile(r"^/\w+(?:@\S+)?\s*")

NEW_HELP = (
    "<b>/neu</b> — erst wann, dann was:\n"
    "<code>/neu freitag 18:00 Biotonne rausstellen</code>\n"
    "<code>/neu mo, mi, fr 7:30 Tabletten nehmen</code>\n"
    "<code>/neu täglich 19:00 Pflanzen gießen</code>\n"
    "<code>/neu monatlich am 1. Kontoauszüge durchsehen</code>\n"
    "<code>/neu 12. Oktober 9:00 Geschenk besorgen</code>\n"
    "<code>/neu in 2h Wäsche aufhängen</code>\n"
    "Eine zweite Zeile wird zur Beschreibung. Fängt der Titel selbst mit einer "
    "Zeitangabe an, trenn mit <code>|</code>."
)


PAUSED = "⚠️ Die Konfiguration ist fehlerhaft, ich erinnere gerade an nichts. Details: /reload"


MAX_MESSAGE = 4000  # Telegram erlaubt 4096 Zeichen
MAX_TITLE = 200
MAX_TEXT = 3000
MAX_DETAIL = 300
MAX_CHOICES = 10  # mehr Knöpfe unter einer Rückfrage sind keine Hilfe


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _short_spec(spec: str) -> str:
    """Schlummerdauer prüfen und kürzen: in einen Knopf passen nur 64 Byte."""
    if spec.strip().lower() in TOMORROW_ALIASES:
        return "tomorrow"
    return f"{int(parse_duration(spec).total_seconds())}s"


def _escape(text: str) -> str:
    return html.escape(text, quote=False)


def _title(text: str) -> str:
    return _escape(_clip(text, MAX_TITLE))


RETRY_DELAYS = (2.0, 5.0)  # zwei Nachfassversuche, dann war es kein Wackler mehr
MAX_WAIT = 60.0  # länger auf ein Rate-Limit zu warten bringt nichts


async def call[T](
    action: Callable[[], Awaitable[T]],
    what: str,
    *,
    ignore: tuple[type[BaseException], ...] = (),
) -> T | None:
    """Einen Telegram-Aufruf machen: Wackler wiederholen, alles andere protokollieren.

    Ergebnis ist ``None``, wenn es endgültig nicht geklappt hat. Kein API-Aufruf soll
    den Bot anhalten — die nächste Runde bzw. das nächste Kommando versucht es erneut.
    """
    for attempt, delay in enumerate((*RETRY_DELAYS, None), start=1):
        try:
            return await action()
        except ignore:
            return None
        except RetryAfter as exc:
            wait = min(_seconds(exc.retry_after) + 1.0, MAX_WAIT)
            reason = f"Telegram bremst uns ({exc})"
        except BadRequest as exc:
            # Unterklasse von NetworkError, heilt aber kein zweiter Versuch.
            log.warning("%s: Telegram lehnt ab — %s", what, exc)
            return None
        except (TimedOut, NetworkError) as exc:
            wait = delay or 0.0
            reason = f"Netz wackelt ({exc})"
        except Forbidden as exc:
            log.error("%s: Der Bot darf nicht in diesen Chat — %s", what, exc)
            return None
        except TelegramError:
            log.exception("%s: unerwarteter Telegram-Fehler", what)
            return None

        if delay is None:
            log.error("%s: nach %d Versuchen aufgegeben — %s", what, attempt, reason)
            return None
        log.warning("%s: %s — neuer Versuch in %.0fs", what, reason, wait)
        await asyncio.sleep(wait)
    return None


def _seconds(retry_after) -> float:
    # python-telegram-bot stellt retry_after gerade auf timedelta um.
    if isinstance(retry_after, timedelta):
        return retry_after.total_seconds()
    return float(retry_after)


async def reply(message, text: str, **kwargs) -> None:
    """Antwort auf ein Kommando — scheitert sie, bleibt es beim Logeintrag."""
    await call(lambda: message.reply_text(text, **kwargs), "Antwort im Chat")


async def reply_lines(message, lines: list[str]) -> None:
    """Lange Listen auf mehrere Nachrichten verteilen, statt an Telegrams Grenze zu scheitern.

    Getrennt wird nur zwischen den Zeilen, damit kein HTML-Tag zerreißt.
    """
    chunk: list[str] = []
    size = 0
    for line in lines:
        if chunk and size + len(line) + 1 > MAX_MESSAGE:
            await reply(message, "\n".join(chunk), parse_mode=ParseMode.HTML)
            chunk, size = [], 0
        chunk.append(line)
        size += len(line) + 1
    await reply(message, "\n".join(chunk), parse_mode=ParseMode.HTML)


async def answer(query, text: str | None = None) -> None:
    # Ein unbeantworteter Knopf dreht im Client ewig; zu alte Anfragen sind verloren.
    await call(lambda: query.answer(text), "Knopf-Quittung", ignore=(BadRequest,))


class TelegramNotifier:
    """Stellt Erinnerungen zu und räumt dabei den Chat auf."""

    def __init__(self, application: Application, chat_id: int, engine_holder) -> None:
        self.application = application
        self.chat_id = chat_id
        self._engine_holder = engine_holder

    @property
    def engine(self) -> Engine:
        return self._engine_holder.engine

    async def send(self, occurrence: Occurrence, reminder: Entry | None) -> int | None:
        # Eine bearbeitete Nachricht löst keine Benachrichtigung aus — deshalb
        # wird die alte gelöscht und eine neue geschickt. Das Handy meldet sich,
        # der Chat bleibt trotzdem übersichtlich.
        await self.withdraw(occurrence)

        text = self.render(occurrence, reminder)
        markup = self.keyboard(occurrence)
        message = await call(
            lambda: self.application.bot.send_message(
                chat_id=self.chat_id,
                text=text,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
            ),
            f"Erinnerung '{occurrence.reminder_id}' zustellen",
        )
        if message is None:
            return None  # bleibt offen, der nächste Durchlauf nimmt einen neuen Anlauf
        return message.message_id

    async def withdraw(self, occurrence: Occurrence) -> None:
        if occurrence.message_id is None:
            return
        await call(
            lambda: self.application.bot.delete_message(self.chat_id, occurrence.message_id),
            f"Nachricht {occurrence.message_id} entfernen",
            ignore=(BadRequest,),  # zu alt oder schon weg — nicht schlimm
        )
        self.engine.store.forget_message(occurrence.id)

    async def notify(self, text: str) -> None:
        """Systemmeldung (Konfigurationsfehler, Neustart) ohne Knöpfe."""
        await call(
            lambda: self.application.bot.send_message(
                chat_id=self.chat_id, text=text, parse_mode=ParseMode.HTML
            ),
            "Systemmeldung zustellen",
        )

    # -- Darstellung -------------------------------------------------------

    def render(self, occurrence: Occurrence, reminder: Entry | None) -> str:
        engine = self.engine
        now = engine.clock()
        due_local = engine.local(occurrence.due_at)

        lines = [f"🔔 <b>{_title(occurrence.title)}</b>"]
        if reminder and reminder.text:
            lines.append(_escape(_clip(reminder.text, MAX_TEXT)))
        if occurrence.detail:
            lines.append(_escape(_clip(occurrence.detail, MAX_DETAIL)))
        if isinstance(reminder, Watch) and reminder.source.link:
            lines.append(_escape(_clip(reminder.source.link, MAX_DETAIL)))

        detail = []
        if occurrence.has_lead:
            event_local = engine.local(occurrence.event_at)
            detail.append(
                f"Termin: {fmt.stamp(event_local)} ({fmt.relative(occurrence.event_at - now)})"
            )
        else:
            since = "gemeldet" if isinstance(reminder, Watch) else "fällig seit"
            detail.append(f"{since} {fmt.clock(due_local)}")

        waiting = now - occurrence.due_at
        if waiting.total_seconds() >= 3600:
            detail.append(f"offen seit {format_duration(waiting)}")
        if occurrence.nag_count:
            detail.append(f"{occurrence.nag_count + 1}. Erinnerung")

        lines.append("<i>" + _escape(" · ".join(detail)) + "</i>")
        return "\n".join(lines)

    def keyboard(self, occurrence: Occurrence) -> InlineKeyboardMarkup:
        options = self.engine.config.settings.snooze_options
        rows = [
            [
                InlineKeyboardButton("✅ Erledigt", callback_data=f"{DONE}:{occurrence.id}"),
                InlineKeyboardButton("🚫 Diesmal nicht", callback_data=f"{SKIP}:{occurrence.id}"),
            ]
        ]
        snoozes = [
            InlineKeyboardButton(
                f"⏰ {snooze_label(option)}", callback_data=f"{SNOOZE}:{occurrence.id}:{option}"
            )
            for option in options[:3]
        ]
        if snoozes:
            rows.append(snoozes)
        return InlineKeyboardMarkup(rows)


class BotHandlers:
    """Kommandos und Knopfdrücke. Kennt die Engine, nicht die Datenbank."""

    def __init__(self, engine_holder, chat_id: int) -> None:
        self._engine_holder = engine_holder
        self.chat_id = chat_id

    @property
    def engine(self) -> Engine:
        return self._engine_holder.engine

    @property
    def store(self) -> Store:
        return self.engine.store

    def register(self, application: Application) -> None:
        # Nur neue Nachrichten: sonst liefe ein Kommando beim Bearbeiten ein zweites Mal.
        only_new = filters.UpdateType.MESSAGE
        for names, handler in (
            (["start", "hilfe", "help"], self.help),
            (["neu", "new"], self.new),
            (["offen", "open"], self.open_items),
            (["erledigt", "done"], self.done),
            (["snooze", "schlummern"], self.snooze),
            (["plan", "naechste"], self.plan),
            (["beobachtet", "watches"], self.watches),
            (["status"], self.status),
            (["reload"], self.reload),
        ):
            application.add_handler(CommandHandler(names, handler, filters=only_new))
        application.add_handler(CallbackQueryHandler(self.on_button))

    # -- Zugangskontrolle --------------------------------------------------

    def _allowed(self, update: Update) -> bool:
        chat = update.effective_chat
        if chat is not None and chat.id == self.chat_id:
            return True
        log.warning("Zugriff aus fremdem Chat %s ignoriert", chat.id if chat else "?")
        return False

    # -- Kommandos ---------------------------------------------------------

    async def help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        await reply(
            update.effective_message,
            "<b>Erinnerung</b>\n"
            "Ich melde mich, sobald etwas fällig ist, und hake nach, bis du bestätigst.\n\n"
            "/neu &lt;wann&gt; &lt;was&gt; — neue Erinnerung anlegen, z.B. "
            "<code>/neu freitag 18:00 Biotonne rausstellen</code>\n"
            "/offen — was gerade offen ist\n"
            "/erledigt &lt;id&gt; — ohne Knopfdruck bestätigen\n"
            "/snooze &lt;id&gt; &lt;dauer&gt; — z.B. <code>/snooze muell-bio 2h</code>\n"
            "/plan — nächste Fälligkeiten aller Erinnerungen\n"
            "/beobachtet — was ich im Auge behalte und was ich zuletzt gesehen habe\n"
            "/status — Zustand und Zeitzone\n"
            "/reload — Konfiguration neu einlesen",
            parse_mode=ParseMode.HTML,
        )

    async def new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Eine Erinnerung aus dem Chat anlegen — sie landet in der YAML, nicht in der DB."""
        if not self._allowed(update):
            return
        message = update.effective_message
        if message is None:
            return
        request = _COMMAND.sub("", message.text or "", count=1)
        if not request.strip():
            await reply(message, NEW_HELP, parse_mode=ParseMode.HTML)
            return

        engine = self.engine
        now = engine.local(engine.clock())
        service = self._engine_holder
        try:
            # Vom Datenträger, nicht aus dem Speicher: ist irgendeine Datei kaputt, käme der
            # neue Eintrag nicht an, und ein zweiter Versuch ergäbe eine doppelte id.
            taken = load_config(service.config_dir).sources
        except ConfigError as exc:
            await reply(
                message,
                "⚠️ <b>Nicht angelegt</b>, die Konfiguration ist gerade fehlerhaft:\n"
                f"<pre>{_escape(str(exc))}</pre>\nKorrigiere das zuerst, dann nochmal /neu.",
                parse_mode=ParseMode.HTML,
            )
            return
        try:
            draft = compose.parse(request, now=now, taken=taken)
        except compose.ComposeError as exc:
            await reply(message, f"⚠️ {_escape(str(exc))}\n\n{NEW_HELP}", parse_mode=ParseMode.HTML)
            return

        try:
            compose.write(draft, service.config_dir, now=now)
        except (OSError, YAMLError, RuamelYAMLError) as exc:
            await reply(message, f"⚠️ Schreiben nach {INBOX_FILE} ging schief: {exc}")
            return
        service.expect_own_write()

        notice = service.reload()
        if draft.reminder.id not in self.engine.config.reminders:
            await reply(message, notice, parse_mode=ParseMode.HTML)
            return

        await reply(message, self._confirm(draft), parse_mode=ParseMode.HTML)

    def _confirm(self, draft: compose.Draft) -> str:
        reminder = draft.reminder
        lines = [f"➕ <b>{_title(reminder.title)}</b>"]
        if reminder.text:
            lines.append(_escape(_clip(reminder.text, MAX_TEXT)))

        detail = [draft.description]
        now = self.engine.clock()
        moment = next_occurrence(reminder.schedule, self.engine.config.tzinfo, now)
        if moment is not None:
            moment -= reminder.lead_delta
            if reminder.schedule.is_once:
                # Der Termin steht schon in der Beschreibung — hier fehlt nur, wie weit weg er ist.
                detail[0] += f" ({fmt.relative(moment - now)})"
            else:
                detail.append(
                    f"zum ersten Mal {fmt.stamp(self.engine.local(moment))} "
                    f"({fmt.relative(moment - now)})"
                )
        lines.append("<i>" + _escape(" · ".join(detail)) + "</i>")
        lines.append(f"<code>{_escape(reminder.id)}</code> in {INBOX_FILE}")
        return "\n".join(lines)

    async def open_items(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        occurrences = self.store.open_occurrences()
        if not occurrences:
            await reply(update.effective_message, "Nichts offen. 🎉")
            return

        now = self.engine.clock()
        lines = ["<b>Offen:</b>"]
        for occurrence in occurrences:
            due = self.engine.local(occurrence.due_at)
            note = f"seit {fmt.stamp(due)}"
            if occurrence.snoozed_until and occurrence.snoozed_until > now:
                note += f", schlummert bis {fmt.clock(self.engine.local(occurrence.snoozed_until))}"
            lines.append(
                f"• <b>{_title(occurrence.title)}</b> — {note}\n"
                f"  <code>/erledigt {_escape(occurrence.reminder_id)}</code>"
            )
        await reply_lines(update.effective_message, lines)

    def _find_open(self, needle: str) -> list[Occurrence]:
        """Offene Instanzen zu einer Erinnerungs-id, auch bei Teileingabe."""
        needle = needle.strip().lower()
        occurrences = self.store.open_occurrences()
        exact = [o for o in occurrences if o.reminder_id.lower() == needle]
        if exact:
            return exact
        return [o for o in occurrences if o.reminder_id.lower().startswith(needle)]

    async def _ask_which(
        self,
        update: Update,
        matches: list[Occurrence],
        icon: str,
        callback_data: Callable[[Occurrence], str],
    ) -> None:
        """Mehrere Treffer: nicht raten, sondern je Instanz einen Knopf anbieten."""
        rows = []
        for occurrence in matches[:MAX_CHOICES]:
            due = fmt.stamp(self.engine.local(occurrence.due_at))
            label = f"{icon} {_clip(occurrence.title, 40)} · {due}"
            rows.append([InlineKeyboardButton(label, callback_data=callback_data(occurrence))])
        rest = len(matches) - len(rows)
        more = f" (die ältesten {len(rows)}, {rest} weitere zeigt /offen)" if rest else ""
        await reply(
            update.effective_message,
            f"Das passt auf {len(matches)} offene Erinnerungen{more}. Welche meinst du?",
            reply_markup=InlineKeyboardMarkup(rows),
        )

    async def done(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        if not context.args:
            await reply(update.effective_message, "So: /erledigt <id> — welche id, zeigt /offen.")
            return

        matches = self._find_open(context.args[0])
        if not matches:
            await reply(
                update.effective_message, f"Zu '{context.args[0]}' ist gerade nichts offen."
            )
            return

        if len(matches) > 1:
            await self._ask_which(update, matches, "✅", lambda o: f"{DONE}:{o.id}")
            return

        occurrence = await self.engine.ack(matches[0].id)
        if occurrence is None:
            await reply(update.effective_message, "Das war schon erledigt.")
            return
        await self._clear_message(matches[0])
        await reply(
            update.effective_message,
            f"✅ <b>{_title(occurrence.title)}</b> erledigt",
            parse_mode=ParseMode.HTML,
        )

    async def snooze(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        args = context.args or []
        if len(args) < 2:
            await reply(update.effective_message, "So: /snooze <id> <dauer>, z.B. 2h")
            return

        matches = self._find_open(args[0])
        if not matches:
            await reply(update.effective_message, f"Zu '{args[0]}' ist gerade nichts offen.")
            return

        if len(matches) > 1:
            try:
                spec = _short_spec(args[1])
            except ValueError as exc:
                await reply(update.effective_message, str(exc))
                return
            await self._ask_which(update, matches, "⏰", lambda o: f"{SNOOZE}:{o.id}:{spec}")
            return

        try:
            snoozed = self.engine.snooze(matches[0].id, args[1])
        except ValueError as exc:
            await reply(update.effective_message, str(exc))
            return
        if snoozed is None:
            await reply(update.effective_message, "Das ist nicht mehr offen.")
            return
        occurrence, until = snoozed
        await reply(
            update.effective_message,
            f"⏰ <b>{_title(occurrence.title)}</b> meldet sich wieder um "
            f"{fmt.clock(self.engine.local(until))} ({fmt.day(self.engine.local(until))})",
            parse_mode=ParseMode.HTML,
        )

    async def plan(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        config = self.engine.config
        if self.engine.paused:
            await reply(update.effective_message, PAUSED)
            return
        if not config.reminders:
            await reply(update.effective_message, "Es ist keine Erinnerung konfiguriert.")
            return

        now = self.engine.clock()
        upcoming: list[tuple[datetime | None, str]] = []
        for reminder in config.reminders.values():
            # Gesucht ist der nächste Termin, dessen Vorlauf noch nicht begonnen hat.
            after = now + reminder.lead_delta
            moment = next_occurrence(reminder.schedule, config.tzinfo, after)
            if moment is not None:
                moment -= reminder.lead_delta
            upcoming.append((moment, reminder.title))

        upcoming.sort(key=lambda item: (item[0] is None, item[0] or now))
        lines = ["<b>Als Nächstes:</b>"]
        for moment, title in upcoming:
            when = (
                f"{fmt.stamp(self.engine.local(moment))} ({fmt.relative(moment - now)})"
                if moment
                else "kein weiterer Termin"
            )
            lines.append(f"• <b>{_title(title)}</b> — {when}")
        await reply_lines(update.effective_message, lines)

    async def watches(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        if self.engine.paused:
            await reply(update.effective_message, PAUSED)
            return
        watches = self.engine.config.watches.values()
        if not watches:
            await reply(update.effective_message, "Es ist keine Beobachtung konfiguriert.")
            return

        lines = ["<b>Beobachtet:</b>"]
        for watch in watches:
            state = self.store.watch_state(watch.id)
            if state is None or state.checked_at is None:
                seen = "noch nicht geprüft"
            else:
                icon = "⚠️ " if state.failures else "✅ " if state.met else ""
                checked = fmt.stamp(self.engine.local(state.checked_at))
                seen = f"{icon}{_clip(state.note, MAX_DETAIL)} ({checked})"
            lines.append(f"• <b>{_title(watch.title)}</b> — {_escape(seen)}")
        await reply_lines(update.effective_message, lines)

    async def status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        engine = self.engine
        counts = self.store.counts_by_status()
        heartbeat = self.store.get_time(HEARTBEAT)
        lines = [
            "<b>Status</b>",
            f"Erinnerungen konfiguriert: {len(engine.config.reminders)}",
            f"Beobachtungen konfiguriert: {len(engine.config.watches)}",
            f"Offen: {counts.get(OPEN, 0)} · erledigt: {counts.get(ACKED, 0)}",
            f"Zeitzone: {engine.config.tzinfo.key}",
            "Letzter Durchlauf: "
            + (fmt.clock(engine.local(heartbeat)) if heartbeat else "noch keiner"),
        ]
        if engine.paused:
            lines.append(PAUSED)
        await reply(update.effective_message, "\n".join(lines), parse_mode=ParseMode.HTML)

    async def reload(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        message = self._engine_holder.reload()
        await reply(update.effective_message, message, parse_mode=ParseMode.HTML)

    # -- Knöpfe ------------------------------------------------------------

    async def on_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return
        if not self._allowed(update):
            await answer(query, "Nicht für dich.")
            return

        parts = (query.data or "").split(":")
        action, raw_id, extra = parts[0], parts[1] if len(parts) > 1 else "", parts[2:]
        try:
            occurrence_id = int(raw_id)
        except ValueError:
            await answer(query, "Kann ich nicht zuordnen.")
            return

        if action == DONE:
            occurrence = await self.engine.ack(occurrence_id)
            await self._answer(query, occurrence, "✅ erledigt", "War schon erledigt.")
        elif action == SKIP:
            occurrence = await self.engine.skip(occurrence_id)
            await self._answer(query, occurrence, "🚫 übersprungen", "War schon vom Tisch.")
        elif action == SNOOZE:
            spec = extra[0] if extra else "1h"
            try:
                snoozed = self.engine.snooze(occurrence_id, spec)
            except ValueError:
                await answer(query, "Diese Schlummerdauer verstehe ich nicht.")
                return
            if snoozed is None:
                await answer(query, "Nicht mehr offen.")
                return
            local_until = self.engine.local(snoozed[1])
            await answer(query, f"Bis {fmt.clock(local_until)}.")
            await self._append_note(query, f"⏰ schlummert bis {fmt.clock(local_until)}")
        else:
            await answer(query)

    async def _answer(self, query, occurrence: Occurrence | None, note: str, fallback: str) -> None:
        if occurrence is None:
            await answer(query, fallback)
            return
        await answer(query, note)
        if query.message is None or query.message.message_id != occurrence.message_id:
            # Knopf unter einer Rückfrage: die Erinnerung selbst ist eine andere Nachricht.
            await self._clear_message(occurrence)
        await self._append_note(
            query,
            f"{note} um {fmt.clock(self.engine.local(self.engine.clock()))}",
            keep_buttons=False,
        )

    async def _append_note(self, query, note: str, keep_buttons: bool = True) -> None:
        """Die Nachricht als quittiert markieren, statt sie zu löschen — als Beleg im Chat."""
        if not isinstance(query.message, Message):
            return  # über 48 h alt, Telegram liefert den Text nicht mehr mit
        text = f"{query.message.text_html}\n<i>{_escape(note)}</i>"
        await call(
            lambda: query.edit_message_text(
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=query.message.reply_markup if keep_buttons else None,
            ),
            "Nachricht quittieren",
            ignore=(BadRequest,),  # unverändert oder zu alt — der Knopf hat trotzdem gewirkt
        )

    async def _clear_message(self, occurrence: Occurrence) -> None:
        """Nach /erledigt die zugehörige Nachricht entschärfen."""
        if occurrence.message_id is None:
            return
        bot = self._engine_holder.notifier.application.bot
        await call(
            lambda: bot.edit_message_reply_markup(
                chat_id=self.chat_id, message_id=occurrence.message_id, reply_markup=None
            ),
            f"Knöpfe an Nachricht {occurrence.message_id} entfernen",
            ignore=(BadRequest,),
        )

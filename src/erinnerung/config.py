"""Die YAML-Dateien: Modelle, Validierung, Laden eines ganzen Ordners.

Die Dateien sind die *Definition* der Erinnerungen. Was davon offen, erledigt
oder geschlummert ist, steht in der Datenbank (siehe :mod:`erinnerung.store`).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import time, timedelta
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from .duration import parse_duration
from .schedule import Schedule, ScheduleError
from .sources import Source, When

Duration = Annotated[timedelta, BeforeValidator(parse_duration)]

SETTINGS_FILE = "settings.yaml"
ARCHIVE_DIR = "archive"
# Hier landet, was per /neu aus dem Chat kommt — eine ganz normale Datei.
INBOX_FILE = "inbox.yaml"
# So benennt Syncthing Konfliktkopien: 'termine.sync-conflict-20260807-120000-ABCDEFG.yaml'.
SYNC_CONFLICT = ".sync-conflict-"
DEFAULT_TIMEZONE = "Europe/Berlin"
# Häufiger fragt der Bot fremde Server nicht ab.
MIN_WATCH_INTERVAL = timedelta(minutes=5)

# Schlummern bis zum nächsten Morgen — keine Dauer, sondern ein Zeitpunkt.
TOMORROW_ALIASES = {"tomorrow", "morgen"}


class ConfigError(Exception):
    """Die Konfiguration ist kaputt — mit einer Meldung, die man dem Chat schicken kann."""


class QuietHours(BaseModel):
    """Zeitfenster, in dem nicht genervt wird. Darf über Mitternacht gehen."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    start: time = Field(default=time(22, 0), alias="from")
    end: time = Field(default=time(8, 0), alias="to")

    @field_validator("start", "end", mode="before")
    @classmethod
    def _unquoted_time(cls, value: object) -> object:
        # Ohne Anführungszeichen liest YAML 22:00 als Sexagesimalzahl 1320 — und
        # Pydantic die wiederum als Sekunden, also 00:22.
        if isinstance(value, int) and 0 <= value < 24 * 60:
            return time(*divmod(value, 60))
        return value

    def contains(self, moment: time) -> bool:
        if self.start == self.end:
            return False
        if self.start < self.end:
            return self.start <= moment < self.end
        return moment >= self.start or moment < self.end  # über Mitternacht


class NagConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    interval: Duration = timedelta(minutes=60)


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timezone: str | None = None
    quiet_hours: QuietHours | None = Field(default_factory=QuietHours)
    nag: NagConfig = Field(default_factory=NagConfig)
    catchup_window: Duration = timedelta(hours=24)
    snooze_options: list[str] = Field(default_factory=lambda: ["1h", "3h", "tomorrow"])
    tick_interval: Duration = timedelta(seconds=30)

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError(f"Unbekannte Zeitzone '{value}'") from exc
        return value

    @field_validator("snooze_options")
    @classmethod
    def _usable_snooze_options(cls, options: list[str]) -> list[str]:
        # Lieber beim Start meckern als später unter einem Knopf, der nicht tut.
        for option in options:
            if option.strip().lower() not in TOMORROW_ALIASES:
                parse_duration(option)
        return options

    @property
    def tzinfo(self) -> ZoneInfo:
        """Zeitzone aus der YAML, sonst aus ``TZ``, sonst Europe/Berlin."""
        name = self.timezone or os.environ.get("TZ") or DEFAULT_TIMEZONE
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            return ZoneInfo(DEFAULT_TIMEZONE)


class Entry(BaseModel):
    """Was Erinnerungen und Beobachtungen gemeinsam haben: alles rund ums Melden."""

    model_config = ConfigDict(extra="forbid")

    id: str
    title: str
    text: str | None = None
    nag: NagConfig | None = None
    respect_quiet_hours: bool = True

    @field_validator("id")
    @classmethod
    def _usable_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or any(char.isspace() for char in cleaned):
            raise ValueError("id darf nicht leer sein und keine Leerzeichen enthalten")
        return cleaned

    def nag_interval(self, settings: Settings) -> timedelta:
        return self.nag.interval if self.nag else settings.nag.interval


class Reminder(Entry):
    """Meldet sich nach Zeitplan."""

    schedule: Schedule
    lead: Duration | None = None
    # Was passiert, wenn erneut fällig wird, was noch offen ist:
    # 'replace' lässt nur die neueste Instanz offen, 'stack' sammelt sie.
    on_overlap: Literal["replace", "stack"] = "replace"

    @property
    def lead_delta(self) -> timedelta:
        return self.lead or timedelta(0)


class Watch(Entry):
    """Meldet sich, sobald eine Bedingung zutrifft (siehe :mod:`erinnerung.watcher`)."""

    interval: Duration = timedelta(hours=3)
    source: Source
    when: When

    @field_validator("interval")
    @classmethod
    def _polite_interval(cls, value: timedelta) -> timedelta:
        if value < MIN_WATCH_INTERVAL:
            raise ValueError("interval muss mindestens 5m sein")
        return value

    @model_validator(mode="after")
    def _condition_fits_source(self) -> Watch:
        unknown = sorted(self.when.used - self.source.conditions)
        if unknown:
            raise ValueError(
                f"when: {', '.join(unknown)} gibt es bei der Quelle '{self.source.type}' nicht, "
                f"möglich sind {', '.join(sorted(self.source.conditions))}"
            )
        return self


@dataclass
class LoadedConfig:
    """Eine eingelesene Konfiguration samt Herkunft jedes Eintrags."""

    settings: Settings = field(default_factory=Settings)
    reminders: dict[str, Reminder] = field(default_factory=dict)
    watches: dict[str, Watch] = field(default_factory=dict)
    sources: dict[str, Path] = field(default_factory=dict)

    @property
    def tzinfo(self) -> ZoneInfo:
        return self.settings.tzinfo

    def entry(self, entry_id: str) -> Entry | None:
        """Erinnerung oder Beobachtung — die ids sind über beide hinweg eindeutig."""
        return self.reminders.get(entry_id) or self.watches.get(entry_id)


def _shorten(message: str) -> str:
    # Muss samt Rahmen in eine Telegram-Nachricht passen.
    return message if len(message) <= 3000 else message[:3000] + "…"


def _read_yaml(path: Path) -> object:
    try:
        with path.open(encoding="utf-8") as handle:
            return yaml.safe_load(handle)
    except (yaml.YAMLError, ValueError) as exc:
        # ValueError: Datum wie 2026-02-30 oder eine Datei, die kein UTF-8 ist.
        raise ConfigError(f"{path.name}: YAML lässt sich nicht lesen — {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"{path.name}: Datei nicht lesbar — {exc}") from exc


def _format_validation_error(exc: ValidationError, where: str) -> str:
    lines = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"])
        # Pydantic stellt eigenen Meldungen 'Value error, ' voran — im Chat
        # will das niemand lesen.
        message = error["msg"].removeprefix("Value error, ")
        lines.append(f"  {location + ': ' if location else ''}{message}")
    return _shorten(f"{where}:\n" + "\n".join(lines))


def load_settings(config_dir: Path) -> Settings:
    path = config_dir / SETTINGS_FILE
    if not path.is_file():
        return Settings()

    raw = _read_yaml(path) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{SETTINGS_FILE}: erwartet wird eine Zuordnung von Einstellungen")
    try:
        return Settings.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(exc, SETTINGS_FILE)) from exc
    except ValueError as exc:
        raise ConfigError(f"{SETTINGS_FILE}: {exc}") from exc


def _yaml_files(config_dir: Path) -> list[Path]:
    return sorted(
        path
        for path in config_dir.iterdir()
        if path.is_file() and path.suffix in {".yaml", ".yml"} and path.name != SETTINGS_FILE
    )


def reminder_files(config_dir: Path) -> list[Path]:
    """Alle Erinnerungs-Dateien im Ordner — ohne settings.yaml, Archiv und Konfliktkopien."""
    return [path for path in _yaml_files(config_dir) if SYNC_CONFLICT not in path.name]


def conflict_files(config_dir: Path) -> list[Path]:
    """Konfliktkopien von Syncthing: gleiche ids wie im Original, also nicht mitladen."""
    return [path for path in _yaml_files(config_dir) if SYNC_CONFLICT in path.name]


def load_config(config_dir: Path) -> LoadedConfig:
    """Ordner einlesen. Wirft :class:`ConfigError` mit einer erklärenden Meldung."""
    config_dir = Path(config_dir)
    if not config_dir.is_dir():
        raise ConfigError(f"Konfigurationsordner '{config_dir}' existiert nicht")

    config = LoadedConfig(settings=load_settings(config_dir))

    for path in reminder_files(config_dir):
        raw = _read_yaml(path)
        if raw is None:
            continue
        if not isinstance(raw, dict) or not ("reminders" in raw or "watches" in raw):
            raise ConfigError(
                f"{path.name}: erwartet wird ein Schlüssel 'reminders' oder 'watches' "
                "mit einer Liste darunter"
            )
        for reminder in _read_entries(config, path, raw, "reminders", Reminder):
            config.reminders[reminder.id] = reminder
        for watch in _read_entries(config, path, raw, "watches", Watch):
            config.watches[watch.id] = watch

    return config


def _read_entries[E: Entry](
    config: LoadedConfig, path: Path, raw: dict, key: str, model: type[E]
) -> Iterator[E]:
    """Eine der Listen einer Datei prüfen und dabei die Herkunft jedes Eintrags festhalten."""
    if key not in raw:
        return
    entries = raw[key]
    if not isinstance(entries, list):
        raise ConfigError(f"{path.name}: '{key}' muss eine Liste sein")

    for index, raw_entry in enumerate(entries, start=1):
        if not isinstance(raw_entry, dict):
            raise ConfigError(f"{path.name}: Eintrag {index} ist keine Zuordnung")
        where = f"{path.name}, Eintrag {index}" + (
            f" ({raw_entry['id']})" if isinstance(raw_entry.get("id"), str) else ""
        )
        try:
            entry = model.model_validate(raw_entry)
        except ValidationError as exc:
            raise ConfigError(_format_validation_error(exc, where)) from exc
        except (ScheduleError, ValueError) as exc:
            raise ConfigError(f"{where}: {exc}") from exc

        if entry.id in config.sources:
            first = config.sources[entry.id].name
            raise ConfigError(
                f"Die id '{entry.id}' kommt doppelt vor: in {first} und in {path.name}"
            )
        config.sources[entry.id] = path
        yield entry

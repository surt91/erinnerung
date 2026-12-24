"""Erinnerungs-Dateien schreiben, ohne sie zu verunstalten.

Gelesen und geschrieben wird im Round-Trip-Modus von ruamel.yaml: Kommentare,
Reihenfolge und Anführungszeichen deiner Dateien bleiben erhalten. Gelesen für
die *Konfiguration* wird trotzdem woanders (:mod:`erinnerung.config`) — hier
geht es nur ums Zurückschreiben.
"""

from __future__ import annotations

import re
from io import StringIO
from pathlib import Path

import yaml as pyyaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

# Der Kommentar, den /neu über seine Einträge schreibt (siehe compose.write).
_CREATED = re.compile(r"^\s*# angelegt am \d\d\.\d\d\.\d{4} um \d\d:\d\d\s*$")
_EMPTY_LIST = re.compile(r"^reminders:(\s*(?:#.*)?)$")


def parser() -> YAML:
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    return yaml


def save(yaml: YAML, data, path: Path) -> None:
    """Zurückschreiben — aber nur, was sich danach auch wieder lesen lässt.

    Geprüft wird mit PyYAML, weil :mod:`erinnerung.config` damit liest. Wirft
    ``yaml.YAMLError``, bevor die Datei angefasst wurde.
    """
    buffer = StringIO()
    yaml.dump(data, buffer)
    text = buffer.getvalue()
    pyyaml.safe_load(text)
    path.write_text(text, encoding="utf-8")


def cut_entry(text: str, entries: CommentedSeq, index: int) -> str | None:
    """Den Eintrag ``index`` zeilenweise aus dem Dateitext schneiden.

    ruamel hängt Kommentare an den Eintrag *davor*; beim Entfernen über die
    Datenstruktur bliebe deshalb der falsche zurück. So bleibt jede andere Zeile, wie
    sie ist, nur der Kommentar von /neu geht mit. ``None``, wenn die Datei anders
    aufgebaut ist und das Ergebnis nicht genau die übrigen Einträge enthielte.
    """
    lines = text.splitlines(keepends=True)
    start = entries.lc.item(index)[0]
    if index + 1 < len(entries):
        end = entries.lc.item(index + 1)[0]
    else:
        dash = _indent(lines[start])
        end = start + 1
        while end < len(lines) and (_is_filler(lines[end]) or _indent(lines[end]) > dash):
            end += 1
    # Leerzeilen und Kommentare am Ende gehören zu dem, was danach kommt.
    while end > start + 1 and _is_filler(lines[end - 1]):
        end -= 1
    if start > 0 and _CREATED.match(lines[start - 1]):
        start -= 1
    if start > 0 and not lines[start - 1].strip() and end < len(lines) and not lines[end].strip():
        end += 1  # sonst blieben zwei Leerzeilen hintereinander stehen

    rest = lines[:start] + lines[end:]
    if len(entries) == 1:
        rest = [_EMPTY_LIST.sub(r"reminders: []\1", line) for line in rest]
    shortened = "".join(rest)

    try:
        expected = pyyaml.safe_load(text)
        del expected["reminders"][index]
        return shortened if pyyaml.safe_load(shortened) == expected else None
    except (pyyaml.YAMLError, ValueError):
        return None


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_filler(line: str) -> bool:
    return not line.strip() or line.lstrip().startswith("#")


def append_reminder(
    path: Path,
    entry,
    *,
    comment: str | None = None,
    header: str | None = None,
    yaml: YAML | None = None,
) -> None:
    """``entry`` an die ``reminders``-Liste in ``path`` anhängen.

    Existiert die Datei nicht, wird sie angelegt — dann bekommt sie ``header``
    als Kopfkommentar. ``comment`` steht über dem neuen Eintrag.
    """
    yaml = yaml or parser()

    data = yaml.load(path) if path.is_file() else None
    if not isinstance(data, CommentedMap):
        data = CommentedMap()
        if header:
            data.yaml_set_start_comment(header)
    if not data.get("reminders"):
        # Auch eine leere Liste ersetzen: '[]' bliebe sonst im Flow-Stil, und
        # dort macht der Kommentar über dem Eintrag die Datei unlesbar.
        data["reminders"] = CommentedSeq()

    entries = data["reminders"]
    entries.append(entry)
    if comment and not entries.fa.flow_style():
        try:
            entries.yaml_set_comment_before_after_key(len(entries) - 1, before=comment, indent=2)
        except AttributeError:
            pass  # ohne Kommentar ist auch in Ordnung

    path.parent.mkdir(parents=True, exist_ok=True)
    save(yaml, data, path)

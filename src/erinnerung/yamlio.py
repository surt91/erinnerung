"""Erinnerungs-Dateien schreiben, ohne sie zu verunstalten.

Gelesen und geschrieben wird im Round-Trip-Modus von ruamel.yaml: Kommentare,
Reihenfolge und Anführungszeichen deiner Dateien bleiben erhalten. Gelesen für
die *Konfiguration* wird trotzdem woanders (:mod:`erinnerung.config`) — hier
geht es nur ums Zurückschreiben.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import yaml as pyyaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq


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

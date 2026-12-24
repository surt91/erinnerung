from __future__ import annotations

from datetime import datetime

import pytest
import yaml

from erinnerung import compose, yamlio
from erinnerung.archive import YamlArchiver
from erinnerung.config import load_config

QUELLE = """\
# Meine Termine
reminders:
  # der wichtige hier
  - id: reifen
    title: "Reifenwechsel buchen"
    schedule:
      once: 2026-10-01 09:00

  - id: muell
    title: "Biotonne"   # bleibt drin
    schedule:
      every: friday
      at: "18:00"
"""


class FakeService:
    """Der Archivierer braucht vom Service nur die Konfiguration."""

    def __init__(self, config) -> None:
        self.config = config
        self.own_writes = 0

    def expect_own_write(self) -> None:
        self.own_writes += 1


def prepare(tmp_path):
    (tmp_path / "termine.yaml").write_text(QUELLE, encoding="utf-8")
    service = FakeService(load_config(tmp_path))
    return service, YamlArchiver(service)


async def test_archivieren_verschiebt_den_eintrag(tmp_path):
    _service, archiver = prepare(tmp_path)

    assert await archiver.archive("reifen") is True

    rest = (tmp_path / "termine.yaml").read_text(encoding="utf-8")
    assert "reifen" not in rest
    assert "muell" in rest

    archive = list((tmp_path / "archive").glob("*.yaml"))
    assert len(archive) == 1
    inhalt = archive[0].read_text(encoding="utf-8")
    assert "reifen" in inhalt
    assert "erledigt am" in inhalt


async def test_kommentare_und_formatierung_bleiben(tmp_path):
    _service, archiver = prepare(tmp_path)
    await archiver.archive("reifen")

    rest = (tmp_path / "termine.yaml").read_text(encoding="utf-8")
    assert "# Meine Termine" in rest
    assert "# bleibt drin" in rest
    assert 'at: "18:00"' in rest, "Anführungszeichen bleiben wie geschrieben"


async def test_archivierte_datei_wird_nicht_neu_geladen(tmp_path):
    _service, archiver = prepare(tmp_path)
    await archiver.archive("reifen")

    assert set(load_config(tmp_path).reminders) == {"muell"}


async def test_zweites_archivieren_haengt_an(tmp_path):
    service, archiver = prepare(tmp_path)
    (tmp_path / "mehr.yaml").write_text(
        "reminders:\n  - id: zweiter\n    title: Noch was\n    schedule: {once: 2026-11-01 09:00}\n",
        encoding="utf-8",
    )
    service.config = load_config(tmp_path)

    await archiver.archive("reifen")
    service.config = load_config(tmp_path)
    await archiver.archive("zweiter")

    archive = next((tmp_path / "archive").glob("*.yaml"))
    inhalt = archive.read_text(encoding="utf-8")
    assert "reifen" in inhalt and "zweiter" in inhalt


async def test_eigener_schreibvorgang_wird_angekuendigt(tmp_path):
    service, archiver = prepare(tmp_path)
    await archiver.archive("reifen")
    assert service.own_writes == 1, "der Dateiwatch soll deswegen nicht meckern"


async def test_unbekannte_id_tut_nichts(tmp_path):
    _service, archiver = prepare(tmp_path)
    assert await archiver.archive("gibtsnicht") is False
    assert not (tmp_path / "archive").exists()


async def test_letzten_eintrag_archivieren_und_neu_anlegen(tmp_path):
    """/neu, erledigt, /neu: die Datei muss nach jedem Schritt lesbar bleiben."""
    now = datetime(2026, 8, 7, 12, 0)

    for title in ("Wäsche aufhängen", "Müll rausbringen"):
        draft = compose.parse(f"in 2h {title}", now=now)
        compose.write(draft, tmp_path, now=now)
        config = load_config(tmp_path)
        assert list(config.reminders) == [draft.reminder.id]

        assert await YamlArchiver(FakeService(config)).archive(draft.reminder.id) is True
        assert load_config(tmp_path).reminders == {}


def test_unlesbares_wird_nicht_geschrieben(tmp_path):
    path = tmp_path / "termine.yaml"
    path.write_text(QUELLE, encoding="utf-8")

    class KaputterParser:
        def dump(self, _data, stream) -> None:
            stream.write("reminders:\n  # Kommentar\n[]\n")

    with pytest.raises(yaml.YAMLError):
        yamlio.save(KaputterParser(), {}, path)
    assert path.read_text(encoding="utf-8") == QUELLE


async def archiviere(tmp_path, text: str, reminder_id: str) -> str:
    path = tmp_path / "termine.yaml"
    path.write_text(text, encoding="utf-8")
    vorher = set(load_config(tmp_path).reminders)
    assert await YamlArchiver(FakeService(load_config(tmp_path))).archive(reminder_id) is True
    assert set(load_config(tmp_path).reminders) == vorher - {reminder_id}
    return path.read_text(encoding="utf-8")


def eintrag(name: str) -> str:
    return f"  - id: {name}\n    title: {name}\n    schedule:\n      once: 2026-10-01 09:00\n"


async def test_nur_der_kommentar_von_neu_geht_mit(tmp_path):
    def angelegt(stunde: int) -> str:
        return f"  # angelegt am 07.08.2026 um {stunde}:00\n"

    a, b, c = (
        angelegt(10) + eintrag("a"),
        angelegt(11) + eintrag("b"),
        angelegt(12) + eintrag("c"),
    )
    kopf = "# Kopf\nreminders:\n"
    assert await archiviere(tmp_path, kopf + a + b + c, "a") == kopf + b + c
    assert await archiviere(tmp_path, kopf + a + b + c, "b") == kopf + a + c
    assert await archiviere(tmp_path, kopf + a + b + c, "c") == kopf + a + b
    assert await archiviere(tmp_path, kopf + a, "a") == "# Kopf\nreminders: []\n"


async def test_eigene_kommentare_bleiben_an_ihrem_platz(tmp_path):
    text = (
        "reminders:\n  # Haushalt\n" + eintrag("a") + "\n  # zu b\n" + eintrag("b") + "\n# Ende\n"
    )
    assert await archiviere(tmp_path, text, "a") == (
        "reminders:\n  # Haushalt\n\n  # zu b\n" + eintrag("b") + "\n# Ende\n"
    )
    assert await archiviere(tmp_path, text, "b") == (
        "reminders:\n  # Haushalt\n" + eintrag("a") + "\n  # zu b\n\n# Ende\n"
    )


async def test_ungewoehnlicher_aufbau_geht_ueber_den_umweg(tmp_path):
    flow = "{id: %s, title: t, schedule: {once: 2026-10-01 09:00}}"
    await archiviere(tmp_path, f"reminders: [{flow % 'a'}, {flow % 'b'}]\n", "a")
    await archiviere(tmp_path, f"reminders: [{flow % 'a'}]\n", "a")
    await archiviere(tmp_path, "reminders:\n  -\n" + eintrag("a").replace("- ", "  "), "a")

"""Beobachtungen gegen einen erfundenen Server und eine gefälschte Uhr."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from erinnerung.config import ConfigError, LoadedConfig, Settings, Watch, load_config
from erinnerung.sources import USER_AGENT
from erinnerung.store import ACKED, GONE, Store
from erinnerung.watcher import Watcher

from .conftest import local

NOON = local(2026, 8, 7, 12, 0)
SHOP = "https://shop.example/products/filament"


def shop_watch(**kwargs) -> Watch:
    kwargs.setdefault("id", "filament")
    kwargs.setdefault("title", "Filament verfügbar")
    kwargs.setdefault("source", {"type": "shopify", "url": SHOP, "variant": 1})
    kwargs.setdefault("when", {"available": True, "max_price": 50})
    return Watch(**kwargs)


def json_watch(path: str, **when) -> Watch:
    source = {"type": "json", "url": "https://api.example/x", "path": path}
    return Watch(id="wert", title="Wert", source=source, when=when)


def product(*variants: tuple[int, str, int, bool]) -> dict:
    keys = ("id", "title", "price", "available")
    return {"title": "Filament", "variants": [dict(zip(keys, v, strict=True)) for v in variants]}


class FakeServer:
    """Antwortet mit dem, was gerade in ``answer`` steht."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answer: httpx.Response | Exception = httpx.Response(200, json={})
        self.before_answer = lambda: None

    def stock(self, available: bool, cents: int = 4299) -> None:
        self.answer = httpx.Response(200, json=product((1, "Schwarz", cents, available)))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.before_answer()
        if isinstance(self.answer, Exception):
            raise self.answer
        return httpx.Response(
            self.answer.status_code, headers=self.answer.headers, content=self.answer.content
        )


@pytest.fixture
def setup(build_engine, notifier, store):
    def factory(*watches: Watch, now=NOON, **settings):
        config = LoadedConfig(
            settings=Settings(timezone="Europe/Berlin", **settings),
            watches={watch.id: watch for watch in watches},
        )
        engine, clock = build_engine(config, now)
        server, notices = FakeServer(), []

        async def notify(text: str) -> None:
            notices.append(text)

        watcher = Watcher(engine, notify, transport=httpx.MockTransport(server))

        async def step(**elapsed) -> None:
            clock.advance(**elapsed)
            await watcher.check()
            await engine.tick()

        return SimpleNamespace(
            engine=engine,
            clock=clock,
            server=server,
            notices=notices,
            watcher=watcher,
            step=step,
            sent=notifier.sent,
            withdrawn=notifier.withdrawn,
            store=store,
        )

    return factory


# -- Melden ------------------------------------------------------------------


async def test_meldet_den_wechsel_und_hakt_nach(setup):
    s = setup(shop_watch())
    s.server.stock(available=False)
    await s.step()
    assert s.sent == []

    s.server.stock(available=True)
    await s.step(hours=3)
    assert [o.title for o in s.sent] == ["Filament verfügbar"]
    assert s.sent[0].detail == "Schwarz · 42,99 · verfügbar"

    await s.step(minutes=61)
    assert len(s.sent) == 2, "nachgehakt wird wie bei Erinnerungen"


async def test_trifft_schon_bei_der_ersten_abfrage_zu(setup):
    s = setup(shop_watch())
    s.server.stock(available=True)
    await s.step()
    assert len(s.sent) == 1


async def test_fragt_nur_im_eingestellten_abstand_und_mit_firefox_user_agent(setup):
    s = setup(shop_watch())
    s.server.stock(available=False)
    await s.step()
    await s.step(hours=2, minutes=59)
    assert len(s.server.requests) == 1
    await s.step(minutes=1)
    assert len(s.server.requests) == 2

    request = s.server.requests[0]
    assert str(request.url) == f"{SHOP}.js"
    assert request.headers["User-Agent"] == USER_AGENT
    assert "Firefox/" in request.headers["User-Agent"]


async def test_bestaetigt_bleibt_ruhig_bis_zum_naechsten_wechsel(setup):
    s = setup(shop_watch())
    s.server.stock(available=True)
    await s.step()
    acked = await s.engine.ack(s.sent[0].id)
    assert acked.status == ACKED

    await s.step(hours=3)
    assert len(s.sent) == 1

    s.server.stock(available=False)
    await s.step(hours=3)
    s.server.stock(available=True)
    await s.step(hours=3)
    assert len(s.sent) == 2


async def test_nicht_mehr_zutreffendes_verschwindet(setup):
    s = setup(shop_watch())
    s.server.stock(available=True)
    await s.step()

    s.server.stock(available=False)
    await s.step(hours=3)
    assert s.store.open_occurrences() == []
    assert s.store.get(s.sent[0].id).status == GONE
    assert [o.id for o in s.withdrawn] == [s.sent[0].id]


async def test_neuer_preis_aktualisiert_die_offene_meldung(setup):
    s = setup(shop_watch())
    s.server.stock(available=True)
    await s.step()
    s.server.stock(available=True, cents=3999)
    await s.step(hours=3)
    assert len(s.store.open_occurrences()) == 1
    assert "39,99" in s.sent[-1].detail


async def test_nachtruhe_gilt_auch_hier(setup):
    s = setup(shop_watch(), now=local(2026, 8, 7, 23, 0))
    s.server.stock(available=True)
    await s.step()
    assert s.sent == []
    await s.step(hours=9)
    assert len(s.sent) == 1


async def test_neustart_meldet_nicht_noch_einmal(setup):
    s = setup(shop_watch())
    s.server.stock(available=True)
    await s.step()
    await s.engine.ack(s.sent[0].id)

    neu = setup(shop_watch(), now=s.clock.moment)
    neu.server.stock(available=True)
    await neu.step(minutes=1)
    assert neu.server.requests == [], "der letzte Stand liegt in der Datenbank"
    await neu.step(hours=3)
    assert len(neu.sent) == 1


async def test_kaputte_konfiguration_fragt_nichts_ab(setup):
    s = setup(shop_watch())
    s.engine.paused = True
    await s.step()
    assert s.server.requests == []


# -- Änderungen an der YAML ----------------------------------------------------


async def test_andere_quelle_beginnt_von_vorn(setup):
    s = setup(shop_watch())
    s.server.stock(available=True)
    await s.step()
    await s.engine.ack(s.sent[0].id)

    anderes = {"type": "shopify", "url": "https://shop.example/products/anderes"}
    s.engine.config.watches["filament"] = shop_watch(source=anderes)
    await s.step(minutes=1)
    assert len(s.server.requests) == 2, "nicht erst nach drei Stunden"
    assert len(s.sent) == 2


async def test_waehrend_der_abfrage_geloescht(setup):
    s = setup(shop_watch())
    s.server.stock(available=True)
    s.server.before_answer = s.engine.config.watches.clear
    await s.step()
    assert s.store.open_occurrences() == []


async def test_geloescht_und_spaeter_wieder_eingetragen(setup):
    s = setup(shop_watch())
    s.server.stock(available=True)
    await s.step()
    del s.engine.config.watches["filament"]
    await s.step(minutes=1)
    assert len(s.store.open_occurrences()) == 1, "Karenzzeit fürs Verschieben"
    await s.step(minutes=11)
    assert s.store.open_occurrences() == []
    assert s.store.watch_ids() == []

    s.engine.config.watches["filament"] = shop_watch()
    await s.step(minutes=1)
    assert len(s.store.open_occurrences()) == 1


# -- Fehler ------------------------------------------------------------------


async def test_wackler_meldet_sich_einmal_nach_drei_versuchen(setup):
    s = setup(shop_watch(interval="1h"))
    s.server.answer = httpx.ConnectError("weg")
    for _ in range(2):
        await s.step(hours=1)
    assert s.notices == []
    for _ in range(3):
        await s.step(hours=1)
    assert len(s.notices) == 1
    assert "nicht erreichbar" in s.notices[0]

    s.server.stock(available=False)
    await s.step(hours=1)
    assert s.store.watch_state("filament").failures == 0


async def test_fehler_zieht_eine_offene_meldung_nicht_zurueck(setup):
    s = setup(shop_watch())
    s.server.stock(available=True)
    await s.step()
    s.server.answer = httpx.Response(500)
    await s.step(hours=3)
    assert len(s.store.open_occurrences()) == 1

    await s.engine.ack(s.sent[0].id)
    gesendet = len(s.sent)
    s.server.stock(available=True)
    await s.step(hours=3)
    assert len(s.sent) == gesendet, "der Aussetzer war kein Wechsel"


@pytest.mark.parametrize(
    ("answer", "hint"),
    [
        (httpx.Response(404), "HTTP 404"),
        (httpx.Response(403), "lässt die Abfrage nicht zu"),
        (httpx.Response(200, text="<html>"), "kein JSON"),
        (httpx.Response(200, json=[1]), "nicht nach Shopify"),
        (httpx.Response(200, json=product((2, "Rot", 100, True))), "Variante 1"),
    ],
)
async def test_dauerhafte_fehler_melden_sich_sofort(setup, answer, hint):
    s = setup(shop_watch())
    s.server.answer = answer
    await s.step()
    assert len(s.notices) == 1
    assert hint in s.notices[0]
    await s.step(minutes=1)
    assert len(s.server.requests) == 1, "auch ein Fehlversuch zählt als Abfrage"


async def test_fehlermeldung_wartet_die_nacht_ab(setup):
    s = setup(shop_watch(), now=local(2026, 8, 7, 23, 0))
    s.server.answer = httpx.Response(404)
    await s.step()
    assert s.notices == []
    for _ in range(3):
        await s.step(hours=3)
    assert len(s.notices) == 1


async def test_429_vergroessert_die_abstaende(setup):
    s = setup(shop_watch(interval="1h"))
    s.server.answer = httpx.Response(429, headers={"Retry-After": "60"})

    abstaende = []
    for _ in range(7):
        await s.step()
        state = s.store.watch_state("filament")
        abstaende.append(state.retry_at - s.clock.moment)
        s.clock.set(state.retry_at)
    assert abstaende == [timedelta(hours=h) for h in (2, 4, 8, 16, 24, 24, 24)]


@pytest.mark.parametrize(
    ("header", "wait"),
    [
        ("172800", timedelta(days=2)),
        ("9" * 5000, timedelta(days=7)),
        ("Fri, 01 Jan 2100 00:00:00 GMT", timedelta(days=7)),
        ("bald", timedelta(hours=6)),
        ("", timedelta(hours=6)),
    ],
)
async def test_retry_after_wird_befolgt(setup, header, wait):
    s = setup(shop_watch())
    s.server.answer = httpx.Response(429, headers={"Retry-After": header})
    await s.step()
    assert s.store.watch_state("filament").retry_at - s.clock.moment == wait


# -- Bedingungen -------------------------------------------------------------


@pytest.mark.parametrize(
    ("cents", "available", "erwartet"),
    [(5000, True, 1), (5001, True, 0), (100, False, 0)],
)
async def test_preisgrenze_gilt_einschliesslich(setup, cents, available, erwartet):
    s = setup(shop_watch())
    s.server.stock(available=available, cents=cents)
    await s.step()
    assert len(s.sent) == erwartet


async def test_ohne_variante_zaehlt_die_guenstigste_passende(setup):
    s = setup(shop_watch(source={"type": "shopify", "url": SHOP}))
    s.server.answer = httpx.Response(
        200,
        json=product((1, "Rot", 1000, False), (2, "Blau", 3000, True), (3, "Grau", 2000, True)),
    )
    await s.step()
    assert s.sent[0].detail == "Grau · 20,00 · verfügbar"


@pytest.mark.parametrize(
    ("path", "when", "erwartet"),
    [
        ("a.0.b", {"equals": "x"}, 1),
        ("zahl", {"min": 3}, 1),
        ("zahl", {"min": 3.1}, 0),
        ("zahl", {"min": 1, "max": 2}, 0),
        ("text", {"max": 12.5}, 1),
        ("an", {"equals": True}, 1),
        ("an", {"equals": 1}, 0),
        ("aus", {"equals": False}, 1),
    ],
)
async def test_json_werte(setup, path, when, erwartet):
    s = setup(json_watch(path, **when))
    daten = {"a": [{"b": "x"}], "zahl": 3, "text": "12.5", "an": True, "aus": False}
    s.server.answer = httpx.Response(200, json=daten)
    await s.step()
    assert len(s.sent) == erwartet
    assert s.notices == []


@pytest.mark.parametrize("path", ["fehlt", "a.7", "a.x", "zahl.tiefer", "a"])
async def test_json_pfad_passt_nicht(setup, path):
    s = setup(json_watch(path, min=1))
    s.server.answer = httpx.Response(200, json={"a": [1], "zahl": 3})
    await s.step()
    assert len(s.notices) == 1


# -- Konfiguration -----------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        f"{SHOP}?variant=1&utm=x",
        f"{SHOP}.js?variant=1",
        "https://shop.example/collections/neu/products/filament/?variant=1",
    ],
)
def test_kopierte_adresse_genuegt(url):
    source = shop_watch(source={"type": "shopify", "url": url}).source
    assert source.variant == 1
    assert source.link.endswith("/products/filament?variant=1")


GUT = "id: x, title: t, source: {type: shopify, url: 'https://s.example/products/a'}"
JSON = "id: x, title: t, source: {type: json, url: 'https://s.example/', path: a}"


@pytest.mark.parametrize(
    ("entry", "hint"),
    [
        (GUT, "when"),
        (f"{GUT}, when: {{}}", "Bedingung"),
        (f"{GUT}, when: {{min: 3}}", "'shopify' nicht"),
        (f"{JSON}, when: {{available: true}}", "'json' nicht"),
        (f"{GUT}, when: {{available: true}}, interval: 1m", "mindestens 5m"),
        (f"{GUT}, when: {{available: true}}, schedule: {{every: day}}", "schedule"),
        ("id: x, title: t, source: {type: ftp}, when: {min: 1}", "ftp"),
        (
            GUT.replace("/products/", "/pages/") + ", when: {available: true}",
            "Produktseite",
        ),
        (
            "id: x, title: t, when: {min: 1}, source: {type: json, url: 'file:///etc', path: a}",
            "http://",
        ),
    ],
)
def test_fehler_im_eintrag_werden_erklaert(tmp_path, entry, hint):
    (tmp_path / "w.yaml").write_text(f"watches: [{{{entry}}}]", encoding="utf-8")
    with pytest.raises(ConfigError, match=hint):
        load_config(tmp_path)


def test_beides_in_einer_datei_und_ids_uebergreifend_eindeutig(tmp_path):
    datei = tmp_path / "a.yaml"
    erinnerung = "reminders: [{id: %s, title: t, schedule: {every: day}}]\n"
    beobachtung = f"watches: [{{{GUT}, when: {{available: true}}}}]\n"

    datei.write_text(erinnerung % "y" + beobachtung, encoding="utf-8")
    config = load_config(tmp_path)
    assert (list(config.reminders), list(config.watches)) == (["y"], ["x"])

    datei.write_text(erinnerung % "x" + beobachtung, encoding="utf-8")
    with pytest.raises(ConfigError, match="doppelt"):
        load_config(tmp_path)


# -- Datenbank ---------------------------------------------------------------


def test_aeltere_datenbank_wird_nachgeruestet(tmp_path):
    pfad = tmp_path / "alt.db"
    db = sqlite3.connect(pfad)
    db.execute(
        "CREATE TABLE occurrences (id INTEGER PRIMARY KEY, reminder_id TEXT NOT NULL, "
        "event_at TEXT NOT NULL, due_at TEXT NOT NULL, status TEXT NOT NULL, "
        "title TEXT NOT NULL, created_at TEXT NOT NULL, resolved_at TEXT, last_nag_at TEXT, "
        "nag_count INTEGER NOT NULL DEFAULT 0, snoozed_until TEXT, message_id INTEGER, "
        "UNIQUE(reminder_id, event_at))"
    )
    zeit = NOON.isoformat()
    db.execute(
        "INSERT INTO occurrences(reminder_id, event_at, due_at, status, title, created_at) "
        "VALUES('muell', ?, ?, 'open', 'Müll', ?)",
        (zeit, zeit, zeit),
    )
    db.commit()
    db.close()

    for _ in range(2):  # auch beim zweiten Öffnen
        store = Store(pfad)
        assert [(o.title, o.detail) for o in store.open_occurrences()] == [("Müll", None)]
        store.close()

from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import ValidationError

from erinnerung.schedule import Schedule, next_occurrence, occurrences_between

from .conftest import BERLIN, local


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({"every": "friday", "at": "18:00"}, "0 18 * * FRI"),
        ({"every": "Freitag", "at": "18:00"}, "0 18 * * FRI"),
        ({"every": ["mon", "wed", "fr"], "at": "07:30"}, "30 7 * * MON,WED,FRI"),
        ({"every": "day", "at": "19:00"}, "0 19 * * *"),
        ({"every": "täglich"}, "0 9 * * *"),  # ohne 'at' greift 09:00
        ({"every": "month", "day": 1, "at": "09:00"}, "0 9 1 * *"),
        ({"every": "month", "at": "09:00"}, "0 9 1 * *"),
        ({"every": "year", "date": "10-12", "at": "09:00"}, "0 9 12 10 *"),
        ({"every": "jahr", "date": "12.10.", "at": "09:00"}, "0 9 12 10 *"),
        ({"cron": "0 20 * * SUN"}, "0 20 * * SUN"),
    ],
)
def test_kurzform_wird_zu_cron(kwargs, expected):
    assert Schedule(**kwargs).cron_expr == expected


@pytest.mark.parametrize(
    "kwargs, hint",
    [
        ({}, "genau eines"),
        ({"every": "friday", "cron": "* * * * *"}, "genau eines"),
        ({"every": "freitag-ish", "at": "18:00"}, "weder ein Wochentag"),
        ({"every": "day", "at": "25:00"}, "außerhalb"),
        ({"every": "day", "at": "abends"}, "nicht verstanden"),
        ({"every": "year", "at": "09:00"}, "braucht zusätzlich 'date'"),
        ({"every": "friday", "day": 3}, "ergibt bei Wochentage"),
        ({"cron": "kaputt"}, "Ungültiger Zeitplan"),
        ({"once": "2026-10-01 09:00+02:00"}, "ohne Zeitzonen-Angabe"),
    ],
)
def test_unsinn_wird_abgelehnt(kwargs, hint):
    # Pydantic verpackt die ScheduleError-Meldung; der Loader packt sie
    # wieder aus, damit im Chat kein Stacktrace-Kauderwelsch landet.
    with pytest.raises(ValidationError) as info:
        Schedule(**kwargs)
    assert hint in str(info.value)


def test_faelligkeiten_im_zeitraum():
    schedule = Schedule(every="friday", at="18:00")
    moments = occurrences_between(schedule, BERLIN, local(2026, 8, 1), local(2026, 8, 31))
    assert [m.astimezone(BERLIN).day for m in moments] == [7, 14, 21, 28]
    assert {m.astimezone(BERLIN).hour for m in moments} == {18}


def test_grenzen_sind_links_offen_rechts_geschlossen():
    schedule = Schedule(every="day", at="09:00")
    exakt = local(2026, 8, 5, 9, 0)
    assert occurrences_between(schedule, BERLIN, local(2026, 8, 5, 8, 0), exakt) == [exakt]
    assert occurrences_between(schedule, BERLIN, exakt, local(2026, 8, 5, 10, 0)) == []


def test_einmaliger_termin_nur_einmal():
    schedule = Schedule(once="2026-10-01 09:00")
    treffer = occurrences_between(schedule, BERLIN, local(2026, 9, 1), local(2026, 12, 1))
    assert len(treffer) == 1
    assert treffer[0] == local(2026, 10, 1, 9, 0)
    assert occurrences_between(schedule, BERLIN, local(2026, 10, 2), local(2027, 12, 1)) == []


def test_naechster_termin():
    schedule = Schedule(every="friday", at="18:00")
    moment = next_occurrence(schedule, BERLIN, local(2026, 8, 3, 12, 0))
    assert moment == local(2026, 8, 7, 18, 0)

    vergangen = Schedule(once="2020-01-01 09:00")
    assert next_occurrence(vergangen, BERLIN, local(2026, 8, 3)) is None


def test_zeitumstellung_haelt_die_wanduhrzeit():
    schedule = Schedule(every="day", at="09:00")
    # In der Nacht zum 25.10.2026 wird die Uhr zurückgestellt.
    moments = occurrences_between(schedule, BERLIN, local(2026, 10, 23), local(2026, 10, 27))
    lokal = [m.astimezone(BERLIN) for m in moments]
    assert [m.day for m in lokal] == [23, 24, 25, 26]
    assert {m.hour for m in lokal} == {9}
    # In UTC verschiebt sich der Zeitpunkt um eine Stunde — genau das ist gewollt.
    assert {m.hour for m in moments} == {7, 8}


def test_termin_in_der_uebersprungenen_stunde_kommt_eine_stunde_spaeter():
    """Am 28.03.2027 gibt es 02:30 nicht. Im 30-Sekunden-Takt darf das nicht durchrutschen."""
    schedule = Schedule(every="day", at="02:30")
    takt = timedelta(seconds=30)
    start = local(2027, 3, 28, 0, 0)

    found = []
    for step in range(12 * 120):
        after = start + step * takt
        found += occurrences_between(schedule, BERLIN, after, after + takt)

    assert found == [local(2027, 3, 28, 3, 30)]
    assert next_occurrence(schedule, BERLIN, local(2027, 3, 28, 3, 10)) == found[0]


def test_doppelte_stunde_zaehlt_nur_einmal():
    schedule = Schedule(every="day", at="02:30")
    start = local(2026, 10, 25, 0, 0)
    found = []
    for step in range(12 * 120):
        after = start + step * timedelta(seconds=30)
        found += occurrences_between(schedule, BERLIN, after, after + timedelta(seconds=30))
    assert len(found) == 1


@pytest.mark.parametrize("kwargs", [{"every": "year", "date": "02-30"}, {"cron": "0 9 31 4 *"}])
def test_unmoegliches_datum_faellt_beim_laden_auf(kwargs):
    with pytest.raises(ValidationError, match="Ungültiger Zeitplan"):
        Schedule(**kwargs)


def test_schalttag_ist_erlaubt():
    schedule = Schedule(every="year", date="02-29")
    assert next_occurrence(schedule, BERLIN, local(2026, 1, 1)) == local(2028, 2, 29, 9)


def test_abgelaufener_cron_haelt_nichts_an():
    schedule = Schedule(cron="0 9 1 1 * 0 2025")
    after = local(2026, 8, 1)
    assert occurrences_between(schedule, BERLIN, after, after + timedelta(days=1)) == []
    assert next_occurrence(schedule, BERLIN, after) is None


@pytest.mark.parametrize(
    "day, expected",
    [
        (28, ["28.01.", "28.02.", "28.03.", "28.04."]),
        (29, ["29.01.", "28.02.", "29.03.", "29.04."]),
        (30, ["30.01.", "28.02.", "30.03.", "30.04."]),
        (31, ["31.01.", "28.02.", "31.03.", "30.04."]),
    ],
)
def test_monatsende_in_kurzen_monaten(day, expected):
    schedule = Schedule(every="month", day=day)
    start, end = local(2027, 1, 1), local(2027, 5, 1)
    found = occurrences_between(schedule, BERLIN, start, end)
    assert [f"{moment.astimezone(BERLIN):%d.%m.}" for moment in found] == expected

    einzeln = []
    moment = next_occurrence(schedule, BERLIN, start)
    while moment and moment < end:
        einzeln.append(moment)
        moment = next_occurrence(schedule, BERLIN, moment)
    assert einzeln == found


def test_monatsende_im_schaltjahr_nur_einmal():
    schedule = Schedule(every="month", day=30)
    found = occurrences_between(schedule, BERLIN, local(2028, 2, 1), local(2028, 3, 1))
    assert found == [local(2028, 2, 29, 9)]


def test_ausdruecklicher_cron_bleibt_woertlich():
    schedule = Schedule(cron="0 9 31 * *")
    found = occurrences_between(schedule, BERLIN, local(2027, 1, 1), local(2027, 5, 1))
    assert found == [local(2027, 1, 31, 9), local(2027, 3, 31, 9)]

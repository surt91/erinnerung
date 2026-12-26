"""Quellen für Beobachtungen: abfragen, was sich von außen ändert.

Eine Quelle liefert Messwerte (:class:`Reading`), die Bedingung (:class:`When`)
entscheidet, ob sich deswegen jemand melden soll. Wann abgefragt wird und was bei
Fehlern passiert, steht in :mod:`erinnerung.watcher`.

Der Bot nennt in jeder Anfrage seinen Namen. Lehnt eine Seite das ab, ist das ihre
Antwort: es gibt bewusst keine Einstellung, um sich als Browser auszugeben.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import re
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from typing import Annotated, Any, ClassVar, Literal
from urllib.parse import parse_qs, urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import __version__

USER_AGENT = f"erinnerung/{__version__}"
REQUEST_TIMEOUT = 20
MAX_RETRY_AFTER = timedelta(days=7)

_PRODUCT = re.compile(r"^(?:/[^/]+)*?/products/[^/]+")


class SourceError(Exception):
    """Die Abfrage hat nicht geklappt — mit einer Meldung, die man dem Chat schicken kann.

    ``permanent`` heißt: von selbst wird das vermutlich nicht besser.
    """

    def __init__(self, message: str, *, permanent: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent


class RateLimited(SourceError):
    """Die Gegenseite möchte seltener gefragt werden."""

    def __init__(self, message: str, retry_after: timedelta | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(frozen=True)
class Reading:
    """Ein Messwert. Was eine Quelle nicht kennt, bleibt ``None``."""

    detail: str  # für den Chat
    available: bool | None = None
    price: Decimal | None = None
    value: Any = None


@dataclass(frozen=True)
class Response:
    """Eine einfache HTTP-Antwort — für Tests austauschbar ohne echtes Netz."""

    status: int
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)

    def header(self, name: str) -> str:
        needle = name.lower()
        for key, value in self.headers.items():
            if key.lower() == needle:
                return value
        return ""


Fetch = Callable[[urllib.request.Request], Awaitable[Response]]


def _urlopen(request: urllib.request.Request) -> Response:
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as resp:
            return Response(resp.status, resp.read(), dict(resp.headers.items()))
    except urllib.error.HTTPError as exc:
        try:
            return Response(exc.code, exc.read(), dict(exc.headers.items()))
        finally:
            exc.close()


async def fetch_url(request: urllib.request.Request) -> Response:
    return await asyncio.to_thread(_urlopen, request)


def _retry_after(response: Response) -> timedelta | None:
    """``Retry-After`` gibt es als Sekunden und als Datum."""
    raw = response.header("Retry-After").strip()
    if raw.isascii() and raw.isdigit():
        # Erst deckeln, dann umrechnen: timedelta verträgt keine beliebig großen Zahlen.
        return timedelta(seconds=min(int(raw[:12]), int(MAX_RETRY_AFTER.total_seconds())))
    try:
        moment = parsedate_to_datetime(raw)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return min(max(moment - datetime.now(UTC), timedelta(0)), MAX_RETRY_AFTER)


async def _get_json(fetch: Fetch, url: str) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        response = await fetch(request)
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        raise SourceError(f"nicht erreichbar ({type(exc).__name__})") from exc

    status = response.status
    if status in {429, 503}:
        raise RateLimited(f"möchte seltener gefragt werden (HTTP {status})", _retry_after(response))
    if status >= 500:
        raise SourceError(f"Fehler auf der Gegenseite (HTTP {status})")
    if status in {401, 403}:
        raise SourceError(f"lässt die Abfrage nicht zu (HTTP {status})", permanent=True)
    if status != 200:
        raise SourceError(f"unerwartete Antwort (HTTP {status})", permanent=True)
    try:
        return json.loads(response.body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise SourceError("die Antwort ist kein JSON", permanent=True) from exc


def _number(value: Any) -> Decimal:
    # Viele Schnittstellen liefern Zahlen als Text. bool ist in Python auch ein int.
    if isinstance(value, (int, float, str)) and not isinstance(value, bool):
        try:
            number = Decimal(str(value).strip())
        except InvalidOperation:
            pass
        else:
            if number.is_finite():
                return number
    raise SourceError(f"{str(value)[:80]!r} ist keine Zahl", permanent=True)


class _Source(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Welche Bedingungen zu dieser Quelle passen.
    conditions: ClassVar[frozenset[str]]

    url: str

    @field_validator("url")
    @classmethod
    def _usable_url(cls, value: str) -> str:
        value = value.strip()
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("url muss mit http:// oder https:// beginnen")
        return value

    @property
    def link(self) -> str | None:
        """Wohin man in der Nachricht klicken kann."""
        return None

    async def fetch(self, fetch: Fetch) -> list[Reading]:
        raise NotImplementedError


class ShopifySource(_Source):
    """Ein Produkt in einem Shopify-Shop, über dessen ``/products/<name>.js``."""

    conditions = frozenset({"available", "max_price"})

    type: Literal["shopify"]
    variant: int | None = None

    @model_validator(mode="after")
    def _product_page(self) -> ShopifySource:
        parts = urlsplit(self.url)
        if not _PRODUCT.match(parts.path):
            raise ValueError("url muss auf eine Produktseite zeigen (…/products/<name>)")
        if self.variant is None:
            # Aus der Adresszeile kopiert steckt die gewählte Variante schon in der URL.
            chosen = parse_qs(parts.query).get("variant", [""])[0]
            if chosen.isascii() and chosen.isdigit():
                self.variant = int(chosen)
        return self

    @property
    def _product(self) -> str:
        parts = urlsplit(self.url)
        match = _PRODUCT.match(parts.path)
        path = match.group() if match else parts.path
        return f"{parts.scheme}://{parts.netloc}{path.removesuffix('.js').removesuffix('.json')}"

    @property
    def link(self) -> str:
        return self._product + (f"?variant={self.variant}" if self.variant else "")

    async def fetch(self, fetch: Fetch) -> list[Reading]:
        data = await _get_json(fetch, f"{self._product}.js")
        try:
            readings = [
                self._reading(variant)
                for variant in data["variants"]
                if self.variant is None or variant["id"] == self.variant
            ]
        except (KeyError, TypeError, InvalidOperation) as exc:
            raise SourceError("die Antwort sieht nicht nach Shopify aus", permanent=True) from exc
        if not readings:
            what = f"die Variante {self.variant}" if self.variant else "keine einzige Variante"
            raise SourceError(f"das Produkt kennt {what} nicht (mehr)", permanent=True)
        return readings

    @staticmethod
    def _reading(variant: dict[str, Any]) -> Reading:
        price = Decimal(variant["price"]) / 100  # kommt in Cent, ohne Währung
        available = variant["available"] is True
        title = str(variant["title"])
        parts = [] if title == "Default Title" else [title]
        parts += [f"{price:.2f}".replace(".", ","), "verfügbar" if available else "ausverkauft"]
        return Reading(detail=" · ".join(parts), available=available, price=price)


class JsonSource(_Source):
    """Ein einzelner Wert aus einer beliebigen JSON-Antwort."""

    conditions = frozenset({"equals", "min", "max"})

    type: Literal["json"]
    path: str  # 'daten.0.preis': Schlüssel und Listenplätze, durch Punkte getrennt

    @field_validator("path")
    @classmethod
    def _usable_path(cls, value: str) -> str:
        if not all(value.split(".")):
            raise ValueError("path braucht Schlüssel, durch einzelne Punkte getrennt")
        return value

    async def fetch(self, fetch: Fetch) -> list[Reading]:
        value = await _get_json(fetch, self.url)
        for key in self.path.split("."):
            try:
                value = value[int(key)] if isinstance(value, list) else value[key]
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                raise SourceError(
                    f"'{self.path}' gibt es in der Antwort nicht (gescheitert an '{key}')",
                    permanent=True,
                ) from exc
        return [Reading(detail=f"Wert: {value}", value=value)]


Source = Annotated[ShopifySource | JsonSource, Field(discriminator="type")]


class When(BaseModel):
    """Die Bedingung. Mehrere Angaben müssen alle zugleich erfüllt sein."""

    model_config = ConfigDict(extra="forbid")

    available: bool | None = None
    max_price: Decimal | None = None
    equals: bool | int | float | str | None = None
    min: Decimal | None = None
    max: Decimal | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> When:
        if not self.used:
            raise ValueError("es fehlt eine Bedingung")
        return self

    @property
    def used(self) -> set[str]:
        return {name for name in type(self).model_fields if getattr(self, name) is not None}

    def matches(self, reading: Reading) -> bool:
        if self.available is not None and reading.available != self.available:
            return False
        if self.max_price is not None and (reading.price is None or reading.price > self.max_price):
            return False
        if self.equals is not None and (
            reading.value != self.equals
            or isinstance(reading.value, bool) != isinstance(self.equals, bool)  # 1 == True
        ):
            return False
        if self.min is not None and _number(reading.value) < self.min:
            return False
        return self.max is None or _number(reading.value) <= self.max


def evaluate(when: When, readings: list[Reading]) -> tuple[bool, Reading]:
    """Ist die Bedingung erfüllt, und welcher Messwert erzählt davon am besten?"""

    def rank(reading: Reading) -> tuple[bool, Decimal]:
        return reading.available is False, reading.price or Decimal(0)

    matching = [reading for reading in readings if when.matches(reading)]
    return bool(matching), min(matching or readings, key=rank)

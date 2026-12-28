"""Official Monitor Polski announcements for maximum retail fuel prices.

The official announcement PDF is authoritative. GOV.PL news remains a fallback.
Only VAT-inclusive prices are accepted, never the pre-VAT amounts in point a).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
import logging
import re
import unicodedata
from urllib.parse import urlparse

import aiohttp
from pypdf import PdfReader

from .api import PricePeriod, _NewsPageParser
from .const import FUEL_ON, FUEL_PB95, FUEL_PB98, REQUEST_TIMEOUT_SECONDS, USER_AGENT

_LOGGER = logging.getLogger(__name__)

MONITOR_URL = "https://www.monitorpolski.gov.pl"
MAX_PDF_BYTES = 1_000_000
MAX_PDF_PAGES = 2
MAX_NOTICES = 6

_TITLE_RE = re.compile(
    r"obwieszczenie\s+ministra\s+energii.*?"
    r"w\s+sprawie\s+maksymalnej\s+ceny\s+paliw\s+ciekłych\s+na\s+stacji\s+paliw",
    re.IGNORECASE | re.DOTALL,
)
_PATH_RE = re.compile(r"/MP/(?P<year>20\d{2})/(?P<pos>\d{1,5})/?")
_PROMULGATED_RE = re.compile(
    r"Warszawa,?\s+dnia\s+(?P<day>\d{1,2})\s+"
    r"(?P<month>stycznia|lutego|marca|kwietnia|maja|czerwca|lipca|"
    r"sierpnia|września|października|listopada|grudnia)\s+"
    r"(?P<year>20\d{2})\s*r\.",
    re.IGNORECASE,
)
_MONTHS = {
    "stycznia": 1, "lutego": 2, "marca": 3, "kwietnia": 4,
    "maja": 5, "czerwca": 6, "lipca": 7, "sierpnia": 8,
    "września": 9, "października": 10, "listopada": 11, "grudnia": 12,
}
_PUBLISHED_IN_INDEX_RE = re.compile(r"\b20\d{2}-\d{2}-\d{2}\b")
_GROSS_RE = re.compile(
    r"\bb\s*\)\s*powiększona\s+o\s+podatek\s+od\s+towarów\s+i\s+usług\s+"
    r"wynosi\s+(?P<price>\d{1,2}[,.]\d{2})\s*zł\s+za\s+1\s+l\b",
    re.IGNORECASE,
)
_SECTION_RE = re.compile(
    r"(?P<point>[123])\s*\)\s*dla\s+(?P<name>benzyny\s+silnikowej\s+bezołowiowej\s+"
    r"(?:95|98)|oleju\s+napędowego)\b",
    re.IGNORECASE,
)


class MonitorPolskiError(Exception):
    """The official bulletin is unavailable or cannot be verified."""


class _IncompletePDF(MonitorPolskiError):
    """The stream ended before a complete PDF was received."""


@dataclass(frozen=True, slots=True)
class _Notice:
    year: int
    position: int
    index_date: date | None

    @property
    def url(self) -> str:
        return f"{MONITOR_URL}/MP/{self.year}/{self.position}"

    @property
    def pdf_url(self) -> str:
        return f"{MONITOR_URL}/M{self.year}000{self.position:04d}01.pdf"


def _index_notices(html: str, expected_year: int) -> list[_Notice]:
    """Select only genuine ministerial announcements from the official index."""
    parser = _NewsPageParser()
    parser.feed(html)
    results: list[_Notice] = []
    seen: set[tuple[int, int]] = set()
    for link in parser.links:
        parsed = urlparse(link.href)
        if parsed.netloc not in ("", "www.monitorpolski.gov.pl", "monitorpolski.gov.pl"):
            continue
        match = _PATH_RE.fullmatch(parsed.path)
        if not match or not _TITLE_RE.search(link.text):
            continue
        year, position = int(match.group("year")), int(match.group("pos"))
        if year != expected_year or (year, position) in seen:
            continue
        seen.add((year, position))
        context = parser.text[link.end_position:link.end_position + 180]
        date_match = _PUBLISHED_IN_INDEX_RE.search(context)
        try:
            index_date = date.fromisoformat(date_match.group()) if date_match else None
        except ValueError:
            index_date = None
        results.append(_Notice(year, position, index_date))
    return sorted(results, key=lambda item: item.position, reverse=True)


def _easter(year: int) -> date:
    """Compute Gregorian Easter Sunday (Meeus/Jones/Butcher)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def _is_non_working_day(day: date) -> bool:
    if day.weekday() >= 5:
        return True
    fixed = {(1, 1), (1, 6), (5, 1), (5, 3), (8, 15), (11, 1),
             (11, 11), (12, 25), (12, 26)}
    if day.year >= 2025:
        fixed.add((12, 24))
    if (day.month, day.day) in fixed:
        return True
    easter = _easter(day.year)
    return day in (easter + timedelta(days=1), easter + timedelta(days=60))


def _validity_after_publication(published: date) -> tuple[date, date]:
    """Last announced price covers the next working day, including holidays."""
    start = published + timedelta(days=1)
    last = start
    for _ in range(12):
        if not _is_non_working_day(last):
            return start, last
        last += timedelta(days=1)
    raise MonitorPolskiError("Nie udało się określić końca okresu obowiązywania")


def _extract_pdf_text(blob: bytes) -> str:
    if len(blob) > MAX_PDF_BYTES or not blob.startswith(b"%PDF-"):
        raise MonitorPolskiError("Otrzymano nieprawidłowy lub zbyt duży plik PDF")
    try:
        reader = PdfReader(BytesIO(blob), strict=True)
        if not 1 <= len(reader.pages) <= MAX_PDF_PAGES or reader.is_encrypted:
            raise MonitorPolskiError("Nieobsługiwany format obwieszczenia PDF")
        text = " ".join(page.extract_text() or "" for page in reader.pages)
    except MonitorPolskiError:
        raise
    except Exception as err:
        raise MonitorPolskiError(
            f"Nie można odczytać dokumentu PDF ({type(err).__name__}, {len(blob)} B)"
        ) from err
    return " ".join(unicodedata.normalize("NFKC", text).split())


def _parse_announcement(text: str, notice: _Notice) -> PricePeriod:
    normalized = " ".join(unicodedata.normalize("NFKC", text).split())
    if not re.search(r"OBWIESZCZENIE\s+MINISTRA\s+ENERGII", normalized, re.I) or not re.search(
        r"w\s+sprawie\s+maksymalnej\s+ceny\s+paliw\s+ciekłych\s+na\s+stacji\s+paliw",
        normalized, re.I,
    ):
        raise MonitorPolskiError("Dokument nie jest obwieszczeniem o cenach paliw")
    date_match = _PROMULGATED_RE.search(normalized)
    if not date_match:
        raise MonitorPolskiError("Brak daty ogłoszenia w obwieszczeniu")
    try:
        published = date(
            int(date_match.group("year")),
            _MONTHS[date_match.group("month").lower()],
            int(date_match.group("day")),
        )
    except (ValueError, KeyError) as err:
        raise MonitorPolskiError("Nieprawidłowa data w obwieszczeniu") from err
    if published.year != notice.year or (notice.index_date and published != notice.index_date):
        raise MonitorPolskiError("Data ogłoszenia nie zgadza się z indeksem Monitora Polskiego")

    section_matches = list(_SECTION_RE.finditer(normalized))
    if len(section_matches) != 3:
        raise MonitorPolskiError("W obwieszczeniu nie znaleziono trzech rodzajów paliw")
    expected_names = ("benzyny silnikowej bezołowiowej 95", "benzyny silnikowej bezołowiowej 98", "oleju napędowego")
    prices = {}
    for i, match in enumerate(section_matches):
        name = " ".join(match.group("name").lower().split())
        if match.group("point") != str(i + 1) or name != expected_names[i]:
            raise MonitorPolskiError("Nieprawidłowa kolejność paliw w obwieszczeniu")
        end = section_matches[i+1].start() if i + 1 < 3 else len(normalized)
        # Do not mistake values in the signature/footnotes for an actual price.
        match_price = _GROSS_RE.search(normalized, match.end(), end)
        if not match_price:
            raise MonitorPolskiError("Brak ceny brutto w sekcji paliwa")
        price = Decimal(match_price.group("price").replace(",", "."))
        if not Decimal("1.00") <= price <= Decimal("20.00"):
            raise MonitorPolskiError("Cena paliwa poza dopuszczalnym zakresem")
        prices[(FUEL_PB95, FUEL_PB98, FUEL_ON)[i]] = price
    valid_from, valid_to = _validity_after_publication(published)
    return PricePeriod(valid_from, valid_to, prices, notice.pdf_url, published)


class MonitorPolskiClient:
    """Fetch newest fuel bulletins from official yearly Monitor Polski indexes."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def _get_text(self, url: str) -> str:
        async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
            async with self._session.get(url, headers={"User-Agent": USER_AGENT}) as response:
                response.raise_for_status()
                return await response.text()

    async def _download_pdf(self, url: str) -> bytes:
        # A short read only means the next network chunk has not arrived yet.
        data = bytearray()
        async with self._session.get(url, headers={"User-Agent": USER_AGENT}) as response:
            response.raise_for_status()
            async for chunk in response.content.iter_chunked(64 * 1024):
                if len(data) + len(chunk) > MAX_PDF_BYTES:
                    raise MonitorPolskiError(f"PDF przekracza limit {MAX_PDF_BYTES} B")
                data.extend(chunk)
        if len(data) < 5 and b"%PDF-".startswith(data):
            raise _IncompletePDF(f"Niepełny nagłówek PDF ({len(data)} B)")
        if not data.startswith(b"%PDF-"):
            raise MonitorPolskiError(f"Nieprawidłowy nagłówek PDF ({len(data)} B)")
        if not data.rstrip().endswith(b"%%EOF"):
            raise _IncompletePDF(f"Brak końca PDF (%%EOF, {len(data)} B)")
        return bytes(data)

    async def _get_pdf(self, url: str) -> bytes:
        """Share one timeout across the original request and one retry."""
        async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
            try:
                return await self._download_pdf(url)
            except (_IncompletePDF, aiohttp.ClientPayloadError, aiohttp.ClientConnectionError) as err:
                reason = str(err) if isinstance(err, _IncompletePDF) else type(err).__name__
                _LOGGER.debug("Ponawiam pobranie PDF MP (%s): %s", reason, url.rsplit("/", 1)[-1])
                await asyncio.sleep(0.25)
                return await self._download_pdf(url)

    async def async_fetch_periods(self, today: date) -> list[PricePeriod]:
        """Read official announcements; never infer prices without a valid PDF."""
        notices: list[_Notice] = []
        errors: list[str] = []
        years = [today.year]
        if today.month == 1 and today.day <= 10:
            years.append(today.year - 1)
        # The front page can publish a fresh notice before the yearly index
        # refreshes; consult both official views to avoid needless lag.
        try:
            recent_html = await self._get_text(f"{MONITOR_URL}/MP")
            for year in years:
                notices.extend(_index_notices(recent_html, year))
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            errors.append(f"Strona główna MP: {getattr(err, 'status', None) or err}")
        for year in years:
            try:
                html = await self._get_text(f"{MONITOR_URL}/MP/rok/{year}")
                notices.extend(_index_notices(html, year))
            except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                errors.append(f"Lista MP {year}: {getattr(err, 'status', None) or err}")
        if not notices:
            raise MonitorPolskiError("Nie znaleziono obwieszczeń w oficjalnym indeksie MP")
        unique_notices = {(n.year, n.position): n for n in notices}

        periods: list[PricePeriod] = []
        # The index is newest first. Protect against future-dated announcements.
        for notice in sorted(unique_notices.values(), key=lambda n: (n.year, n.position), reverse=True)[:MAX_NOTICES]:
            try:
                pdf = await self._get_pdf(notice.pdf_url)
                text = await asyncio.to_thread(_extract_pdf_text, pdf)
                period = _parse_announcement(text, notice)
                if period.published_on and period.published_on <= today:
                    periods.append(period)
                    tomorrow = today + timedelta(days=1)
                    if any(p.contains(today) for p in periods) and any(
                        p.contains(tomorrow) for p in periods
                    ):
                        break
            except (aiohttp.ClientError, TimeoutError, MonitorPolskiError) as err:
                reason = str(err) if isinstance(err, MonitorPolskiError) else type(err).__name__
                errors.append(f"MP {notice.year}/{notice.position}: {getattr(err, 'status', None) or reason}")

        if errors:
            _LOGGER.debug("Problemy z odczytem MP: %s", "; ".join(errors))
        if not periods:
            raise MonitorPolskiError("Nie udało się zweryfikować żadnego obwieszczenia MP")
        # Older announcements must not overwrite more recent ones for overlapping days.
        return sorted(periods, key=lambda p: p.published_on or date.min, reverse=True)

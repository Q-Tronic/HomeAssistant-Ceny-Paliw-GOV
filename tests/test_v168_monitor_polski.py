"""Regression tests: official Monitor Polski first, GOV.PL as backup."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import asyncio
from io import BytesIO
from unittest.mock import Mock

import aiohttp.web as web
from aiohttp.test_utils import TestServer
from pypdf import PdfWriter
import importlib.util
import sys
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "ceny_paliw_gov_pl"
package = sys.modules.get("ceny_paliw_gov_pl")
if package is None:
    package = types.ModuleType("ceny_paliw_gov_pl")
    package.__path__ = [str(COMPONENT)]
    sys.modules["ceny_paliw_gov_pl"] = package
for name in ("const", "api", "monitor_polski"):
    key = f"ceny_paliw_gov_pl.{name}"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, COMPONENT / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)

api = sys.modules["ceny_paliw_gov_pl.api"]
mp = sys.modules["ceny_paliw_gov_pl.monitor_polski"]


def bulletin(day: int, month: str, position: int, prices: tuple[str, str, str]) -> str:
    a, b, c = prices
    return f"""MONITOR POLSKI DZIENNIK URZĘDOWY RZECZYPOSPOLITEJ POLSKIEJ
        Warszawa, dnia {day} {month} 2026 r. Poz. {position}
        OBWIESZCZENIE MINISTRA ENERGII z dnia {day} {month} 2026 r.
        w sprawie maksymalnej ceny paliw ciekłych na stacji paliw
        1) dla benzyny silnikowej bezołowiowej 95 (CN 2710 12 45):
        a) wynosi 5,00 zł za 1 dm3,
        b) powiększona o podatek od towarów i usług wynosi {a} zł za 1 l;
        2) dla benzyny silnikowej bezołowiowej 98 (CN 2710 12 49):
        a) wynosi 5,20 zł za 1 dm3,
        b) powiększona o podatek od towarów i usług wynosi {b} zł za 1 l;
        3) dla oleju napędowego (CN 2710 19 42, 2710 19 44 i 2710 20 11):
        a) wynosi 5,30 zł za 1 dm3,
        b) powiększona o podatek od towarów i usług wynosi {c} zł za 1 l.
        Minister Energii"""


HTML_INDEX = """<html><table>
<tr><td><a href="/MP/2026/1264">1264</a></td><td><a href="/MP/2026/1264">Obwieszczenie Ministra Energii z dnia 28 grudnia 2026 r. w sprawie maksymalnej ceny paliw ciekłych na stacji paliw</a></td><td>2026-12-28</td></tr>
<tr><td><a href="/MP/2026/1263">1263</a></td><td><a href="/MP/2026/1263">Obwieszczenie Ministra Energii z dnia 23 grudnia 2026 r. w sprawie maksymalnej ceny paliw ciekłych na stacji paliw</a></td><td>2026-12-23</td></tr>
<tr><td><a href="/MP/2026/1262">1262</a></td><td><a href="/MP/2026/1262">Uchwała Senatu w sprawie powołania członków Rady Polityki Pieniężnej</a></td><td>2026-12-23</td></tr>
</table></html>"""

PDF_TEXT = {
    1264: bulletin(28, "grudnia", 1264, ("5,92", "6,55", "6,91")),
    1263: bulletin(23, "grudnia", 1263, ("5,93", "6,57", "6,97")),
}

GOV_HTML = """<div>28.12.2026</div>
<a href="/web/energia/29-grudnia">Maksymalna cena detaliczna paliw obowiązująca 29 grudnia 2026 r.</a>
<p>Benzyna 95 - 5,80 zł/l, benzyna 98 - 6,40 zł/l, olej napędowy - 6,70 zł/l.</p>"""


class Response:
    def __init__(self, value: str | bytes, *, failed: bool = False) -> None:
        self.value = value
        self.failed = failed
        self.content = self

    def raise_for_status(self):
        if self.failed:
            raise api.aiohttp.ClientResponseError(None, (), status=503)

    async def text(self):
        return self.value if isinstance(self.value, str) else self.value.decode()

    async def iter_chunked(self, size):
        for start in range(0, len(self.value), size):
            yield self.value[start:start + size]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


class Session:
    def __init__(self, *, mp_html=HTML_INDEX, gov_html=GOV_HTML, pdf_error=False):
        self.mp_html = mp_html
        self.gov_html = gov_html
        self.pdf_error = pdf_error
        self.urls: list[str] = []

    def get(self, url, headers):
        self.urls.append(url)
        if url.endswith("/MP/rok/2026") or url.endswith("/MP"):
            return Response(self.mp_html)
        if url.endswith(".pdf"):
            return Response(b"%PDF-1.7 placeholder", failed=self.pdf_error)
        if url == api.NEWS_URL:
            return Response(self.gov_html)
        return Response("", failed=True)


def fake_pdf_extract(blob: bytes) -> str:
    # The PDF source text is separately covered by strict bulletin-parser tests.
    return PDF_TEXT[1264] if b"1264" in blob else PDF_TEXT[1263]


class MonitorPolskiTests(unittest.IsolatedAsyncioTestCase):
    def test_selects_official_bulletins_and_rejects_unrelated_or_foreign_links(self):
        extra = '<a href="https://evil.example/MP/2026/1265">Obwieszczenie Ministra Energii w sprawie maksymalnej ceny paliw ciekłych na stacji paliw</a>'
        found = mp._index_notices(HTML_INDEX + extra, 2026)
        self.assertEqual([(x.year, x.position) for x in found], [(2026, 1264), (2026, 1263)])
        self.assertEqual(found[0].index_date, date(2026, 12, 28))
        self.assertEqual(found[0].pdf_url, "https://www.monitorpolski.gov.pl/M2026000126401.pdf")

    def test_28_december_published_for_29_december(self):
        notice = mp._Notice(2026, 1264, date(2026, 12, 28))
        period = mp._parse_announcement(PDF_TEXT[1264], notice)
        self.assertEqual((period.valid_from, period.valid_to), (date(2026, 12, 29), date(2026, 12, 29)))
        self.assertEqual(period.prices, {"pb95": Decimal("5.92"), "pb98": Decimal("6.55"), "on": Decimal("6.91")})

    def test_23_december_covers_christmas_and_december_28(self):
        period = mp._parse_announcement(PDF_TEXT[1263], mp._Notice(2026, 1263, date(2026, 12, 23)))
        self.assertEqual((period.valid_from, period.valid_to), (date(2026, 12, 24), date(2026, 12, 28)))
        self.assertEqual(period.prices["on"], Decimal("6.97"))

    def test_easter_corpus_christi_and_new_year_rollover(self):
        self.assertEqual(mp._easter(2027), date(2027, 3, 28))
        self.assertEqual(mp._validity_after_publication(date(2027, 3, 25)), (date(2027, 3, 26), date(2027, 3, 26)))
        self.assertEqual(mp._validity_after_publication(date(2026, 12, 31)), (date(2027, 1, 1), date(2027, 1, 4)))
        self.assertTrue(mp._is_non_working_day(date(2027, 5, 27)))  # Corpus Christi

    def test_rejects_net_prices_instead_of_gross_prices(self):
        bad = PDF_TEXT[1264].replace("b) powiększona o podatek od towarów i usług wynosi 6,91 zł za 1 l.", "")
        with self.assertRaisesRegex(mp.MonitorPolskiError, "Brak ceny brutto"):
            mp._parse_announcement(bad, mp._Notice(2026, 1264, date(2026, 12, 28)))

    def test_rejects_wrong_publication_date(self):
        with self.assertRaisesRegex(mp.MonitorPolskiError, "nie zgadza"):
            mp._parse_announcement(PDF_TEXT[1264], mp._Notice(2026, 1264, date(2026, 12, 27)))

    def test_rejects_non_pdf_and_too_many_bytes(self):
        with self.assertRaisesRegex(mp.MonitorPolskiError, "nieprawidłowy"):
            mp._extract_pdf_text(b"<html>not a PDF</html>")
        with self.assertRaisesRegex(mp.MonitorPolskiError, "zbyt duży"):
            mp._extract_pdf_text(b"%PDF-" + b"X" * mp.MAX_PDF_BYTES)

    async def test_main_source_is_preferred_over_conflicting_gov(self):
        session = Session()
        original_get_pdf = mp.MonitorPolskiClient._get_pdf

        async def sample_pdf(self, url):
            position = 1264 if "1264" in url else 1263
            return PDF_TEXT[position].encode("utf-8")

        with patch.object(mp.MonitorPolskiClient, "_get_pdf", sample_pdf), patch.object(mp, "_extract_pdf_text", side_effect=lambda b: b.decode("utf-8")):
            result = await api.FuelPriceApi(session).async_fetch(date(2026, 12, 28), datetime(2026, 12, 28, 12, tzinfo=timezone.utc))
        self.assertEqual(result.today.prices["on"], Decimal("6.97"))
        self.assertEqual(result.tomorrow.prices["pb95"], Decimal("5.92"))
        self.assertNotIn(api.NEWS_URL, session.urls)
        self.assertEqual(result.parsed_periods, 2)

    async def test_gov_fallback_when_monitor_index_empty(self):
        session = Session(mp_html="<html>No official bulletins</html>")
        result = await api.FuelPriceApi(session).async_fetch(date(2026, 12, 28), datetime(2026, 12, 28, 12, tzinfo=timezone.utc))
        self.assertEqual(result.tomorrow.prices["pb95"], Decimal("5.80"))
        self.assertIn(api.NEWS_URL, session.urls)

    async def test_partial_official_data_survives_gov_failure(self):
        # A document for tomorrow is absent: last verified prices remain valid
        # only for today, never guessed for the next day.
        html = HTML_INDEX.replace("/MP/2026/1264", "/MP/2026/9999").replace("1264", "9999")
        session = Session(mp_html=html, gov_html="<html>No readable GOV prices</html>")
        async def sample_pdf(self, url):
            return PDF_TEXT[1263].encode("utf-8")
        with patch.object(mp.MonitorPolskiClient, "_get_pdf", sample_pdf), patch.object(mp, "_extract_pdf_text", side_effect=lambda b: b.decode("utf-8")):
            result = await api.FuelPriceApi(session).async_fetch(date(2026, 12, 28), datetime(2026, 12, 28, 12, tzinfo=timezone.utc))
        self.assertEqual(result.today.prices["on"], Decimal("6.97"))
        self.assertIsNone(result.tomorrow)

    def test_outdated_period_must_not_appear_as_today(self):
        period = mp._parse_announcement(PDF_TEXT[1263], mp._Notice(2026, 1263, date(2026, 12, 23)))
        self.assertIsNone(api._resolve_period([period], date(2026, 12, 29)))


class PdfDownloadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        buffer = BytesIO()
        writer.write(buffer)
        self.pdf = buffer.getvalue()

    async def test_real_pdf_over_chunked_http(self):
        async def handler(request):
            response = web.StreamResponse()
            response.enable_chunked_encoding()
            await response.prepare(request)
            await response.write(self.pdf[:50])
            await asyncio.sleep(0.03)
            await response.write(self.pdf[50:-4])
            await response.write(self.pdf[-4:])
            await response.write_eof()
            return response

        app = web.Application()
        app.router.add_get("/sample.pdf", handler)
        async with TestServer(app) as server, mp.aiohttp.ClientSession() as session:
            data = await mp.MonitorPolskiClient(session)._get_pdf(str(server.make_url("/sample.pdf")))
        self.assertEqual(data, self.pdf)
        self.assertEqual(mp._extract_pdf_text(data), "")

    async def test_retry_restarts_from_zero(self):
        session = Mock()
        session.get.side_effect = [Response(self.pdf[:-12]), Response(self.pdf)]
        with self.assertLogs(mp._LOGGER, "DEBUG") as logs:
            data = await mp.MonitorPolskiClient(session)._get_pdf("sample.pdf")
        self.assertEqual(data, self.pdf)
        self.assertEqual(session.get.call_count, 2)
        self.assertIn("Brak końca PDF", logs.output[0])

    async def test_broken_transport_retries_once(self):
        session = Mock()
        session.get.side_effect = [mp.aiohttp.ClientPayloadError(), Response(self.pdf)]
        self.assertEqual(await mp.MonitorPolskiClient(session)._get_pdf("sample.pdf"), self.pdf)

    async def test_incomplete_after_retry(self):
        session = Mock()
        session.get.return_value = Response(self.pdf[:-15])
        with self.assertRaisesRegex(mp.MonitorPolskiError, "Brak końca"):
            await mp.MonitorPolskiClient(session)._get_pdf("sample.pdf")
        self.assertEqual(session.get.call_count, 2)

    async def test_size_boundary_and_invalid_header(self):
        session = Mock()
        client = mp.MonitorPolskiClient(session)
        session.get.return_value = Response(self.pdf)
        with patch.object(mp, "MAX_PDF_BYTES", len(self.pdf)):
            self.assertEqual(await client._get_pdf("sample.pdf"), self.pdf)
            session.get.return_value = Response(self.pdf + b" ")
            with self.assertRaisesRegex(mp.MonitorPolskiError, "limit"):
                await client._get_pdf("sample.pdf")
        session.get.return_value = Response(b"<html>not a PDF</html>")
        with self.assertRaisesRegex(mp.MonitorPolskiError, "nagłówek"):
            await client._get_pdf("sample.pdf")
        self.assertEqual(session.get.call_count, 3)

    async def test_unreadable_pdf_uses_gov(self):
        session = Session()
        with patch.object(Response, "iter_chunked", self._truncated_stream):
            result = await api.FuelPriceApi(session).async_fetch(
                date(2026, 12, 28), datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
            )
        self.assertEqual(result.tomorrow.prices["pb95"], Decimal("5.80"))
        self.assertIn(api.NEWS_URL, session.urls)

    async def _truncated_stream(self, size):
        yield self.pdf[:-15]


if __name__ == "__main__":
    unittest.main()

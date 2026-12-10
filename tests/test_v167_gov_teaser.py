"""Regression tests for shortened GOV.PL news teasers from 10 December 2026."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import importlib.util
import sys
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "ceny_paliw_gov_pl"

# Keep the tests independent of the installed Home Assistant runtime.
package = sys.modules.get("ceny_paliw_gov_pl")
if package is None:
    package = types.ModuleType("ceny_paliw_gov_pl")
    package.__path__ = [str(COMPONENT)]
    sys.modules["ceny_paliw_gov_pl"] = package

for name in ("const", "api"):
    key = f"ceny_paliw_gov_pl.{name}"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, COMPONENT / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)

api = sys.modules["ceny_paliw_gov_pl.api"]

LATEST_TEASER = """
<html><body>
<div>10.12.2026</div>
<a href="/web/energia/minister-energii-podal-maksymalne-ceny-detaliczne-paliw-obowiazujace-11-grudnia-2026-r">Minister Energii podał maksymalne ceny detaliczne paliw obowiązujące 11 grudnia 2026 r.</a>
<p>Benzyna 95 – 5,94 zł/l, benzyna 98 – 6,53 zł/l, olej napędowy – 6,99. Maksymalne ceny detaliczne paliw obowiązujące 11 grudnia 2026 r.</p>
<div>09.12.2026</div>
<a href="/web/energia/maksymalna-cena-detaliczna-paliw-obowiazujaca-10-grudnia-2026-r">Maksymalna cena detaliczna paliw obowiązująca 10 grudnia 2026 r.</a>
<p>Benzyna 95 – 5,96 zł/l, benzyna 98 – 6,55 zł/l, olej napędowy – 7,07 zł/l.</p>
</body></html>
"""


class GovTeaserTests(unittest.IsolatedAsyncioTestCase):
    def test_latest_news_teaser_without_diesel_unit_is_recognized(self) -> None:
        diagnostics = api._parse_news_page_diagnostics(LATEST_TEASER)
        self.assertEqual(len(diagnostics.rejected), 0)
        self.assertEqual(len(diagnostics.periods), 2)
        periods = {p.valid_from: p for p in diagnostics.periods}
        self.assertEqual(periods[date(2026, 12, 11)].valid_to, date(2026, 12, 11))
        self.assertEqual(periods[date(2026, 12, 11)].published_on, date(2026, 12, 10))
        self.assertEqual(periods[date(2026, 12, 11)].prices, {
            "pb95": Decimal("5.94"),
            "pb98": Decimal("6.53"),
            "on": Decimal("6.99"),
        })
        self.assertEqual(periods[date(2026, 12, 10)].prices["on"], Decimal("7.07"))
        self.assertTrue(periods[date(2026, 12, 11)].source_url.endswith("-11-grudnia-2026-r"))

    async def test_fetch_resolves_tomorrow_and_does_not_raise_recent_parse_error(self) -> None:
        class Response:
            def raise_for_status(self):
                pass

            async def text(self):
                return LATEST_TEASER

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

        class Session:
            def get(self, url, headers):
                return Response()

        now = datetime(2026, 12, 10, 12, 30, tzinfo=timezone.utc)
        result = await api.FuelPriceApi(Session()).async_fetch(date(2026, 12, 10), now)
        self.assertEqual(result.today.prices["pb95"], Decimal("5.96"))
        self.assertEqual(result.tomorrow.prices["on"], Decimal("6.99"))
        self.assertEqual(result.today_date, date(2026, 12, 10))
        self.assertEqual(result.tomorrow_date, date(2026, 12, 11))

    def test_does_not_accept_missing_unit_for_first_two_fuels(self) -> None:
        html = """<div>10.12.2026</div>
        <a href="/web/energia/incomplete">Maksymalna cena detaliczna paliw obowiązująca 11 grudnia 2026 r.</a>
        <p>Benzyna 95 – 5,94, benzyna 98 – 6,53 zł/l, olej napędowy – 6,99.</p>"""
        self.assertEqual(api.parse_news_page(html), [])

    def test_does_not_match_unfinished_diesel_number(self) -> None:
        html = """<div>10.12.2026</div>
        <a href="/web/energia/incomplete">Maksymalna cena detaliczna paliw obowiązująca 11 grudnia 2026 r.</a>
        <p>Benzyna 95 – 5,94 zł/l, benzyna 98 – 6,53 zł/l, olej napędowy – 6,99 więcej tekstu.</p>"""
        self.assertEqual(api.parse_news_page(html), [])

    def test_does_not_mix_prices_from_adjacent_articles(self) -> None:
        html = """<div>10.12.2026</div>
        <a href="/web/energia/first">Maksymalna cena detaliczna paliw obowiązująca 11 grudnia 2026 r.</a>
        <p>Benzyna 95 – 5,94 zł/l,</p>
        <a href="/web/energia/second">Maksymalna cena detaliczna paliw obowiązująca 12 grudnia 2026 r.</a>
        <p>benzyna 98 – 6,53 zł/l, olej napędowy – 6,99.</p>"""
        self.assertEqual(api.parse_news_page(html), [])

    async def test_unrecognized_fresh_news_reports_price_or_date_parse_failure(self) -> None:
        html = """<div>10.12.2026</div>
        <a href="/web/energia/unknown">Maksymalne ceny detaliczne paliw: nowy nieznany format</a>
        <p>Brak informacji o cenach w oczekiwanym formacie.</p>
        <div>09.12.2026</div>
        <a href="/web/energia/old">Maksymalna cena detaliczna paliw obowiązująca 10 grudnia 2026 r.</a>
        <p>Benzyna 95 – 5,96 zł/l, benzyna 98 – 6,55 zł/l, olej napędowy – 7,07 zł/l.</p>"""

        class Response:
            def raise_for_status(self):
                pass
            async def text(self):
                return html
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return None
        class Session:
            def get(self, url, headers):
                return Response()

        with self.assertRaisesRegex(api.FuelPriceParseError, "cen lub zakresu obowiązywania"):
            await api.FuelPriceApi(Session()).async_fetch(
                date(2026, 12, 10),
                datetime(2026, 12, 10, 12, tzinfo=timezone.utc),
            )

    def test_multi_day_and_explicit_units_still_work(self) -> None:
        html = """<div>11.12.2026</div>
        <a href="/web/energia/weekend">Maksymalna cena detaliczna paliw obowiązująca w dniach 12-14 grudnia 2026 r.</a>
        <p>Benzyna 95 – 5,94 zł/l, benzyna 98 – 6,53 zł/l, olej napędowy – 6,99 zł/l.</p>"""
        periods = api.parse_news_page(html)
        self.assertEqual(len(periods), 1)
        self.assertEqual(periods[0].valid_from, date(2026, 12, 12))
        self.assertEqual(periods[0].valid_to, date(2026, 12, 14))


if __name__ == "__main__":
    unittest.main()

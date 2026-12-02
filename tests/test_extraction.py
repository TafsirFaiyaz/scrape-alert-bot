from __future__ import annotations

import threading
from contextlib import asynccontextmanager
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from models import HealthAlertKey
from scraper import Scraper
from tests.conftest import FIXTURE_DIR
from tests.support import FALLBACK_FIELDS, make_app_config, make_target

pytestmark = pytest.mark.browser


@asynccontextmanager
async def running_scraper(config):
    scraper = Scraper(config)
    try:
        await scraper.start()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"Playwright browser unavailable: {exc}")
    try:
        yield scraper
    finally:
        await scraper.stop()


async def test_primary_selectors_extract_normalized_items(fixture_server, tmp_path):
    target = make_target(fixture_server.url("catalog_primary.html"))
    config = make_app_config(tmp_path, [target])

    async with running_scraper(config) as scraper:
        result = await scraper.run_target(target)

    assert result.ok
    assert result.degraded is False
    assert result.http_status == 200
    assert result.attempts == 1
    assert len(result.items) == 3
    assert result.items[0].title == "A Light in the Attic"
    assert result.items[0].price == 51.77
    assert result.items[0].currency == "GBP"
    assert result.items[0].canonical_url.endswith("/catalogue/a-light-in-the-attic_1000.html")
    assert result.items[1].price == 13.74
    assert all(len(item.item_hash) == 64 for item in result.items)


async def test_fallback_selectors_cover_changed_markup(fixture_server, tmp_path):
    target = make_target(
        fixture_server.url("catalog_fallback.html"),
        fields=FALLBACK_FIELDS,
        item_selector={"css": "div.product-card"},
        item_fallbacks=[
            {"css": "li.product-card"},
            {"xpath": "//article[@data-sku]"},
        ],
        alert={
            "enabled": True,
            "on_price_drop": True,
            "min_drop_percent": 0.0,
            "currency": "USD",
        },
    )
    config = make_app_config(tmp_path, [target])

    async with running_scraper(config) as scraper:
        result = await scraper.run_target(target)

    assert result.ok
    assert len(result.items) == 3
    assert [item.title for item in result.items] == [
        "Mechanical Keyboard",
        "Ergonomic Mouse",
        "4K Monitor",
    ]
    assert result.items[0].price == 89.50
    # Tracking params are stripped by canonicalization.
    assert result.items[0].canonical_url.endswith("/products/kbd-01")


async def test_missing_items_triggers_screenshot_and_health_key(fixture_server, tmp_path):
    target = make_target(fixture_server.url("catalog_broken.html"))
    config = make_app_config(tmp_path, [target])

    async with running_scraper(config) as scraper:
        result = await scraper.run_target(target)

    assert not result.ok
    assert result.health_key is HealthAlertKey.EXTRACTION_FAILED
    assert result.screenshot is not None
    screenshot = Path(result.screenshot)
    assert screenshot.is_file()
    assert screenshot.stat().st_size > 0
    assert screenshot.parent == Path(config.error_screenshot_dir)


async def test_partial_extraction_is_degraded_but_keeps_valid_items(fixture_server, tmp_path):
    target = make_target(fixture_server.url("catalog_partial.html"))
    config = make_app_config(tmp_path, [target])

    async with running_scraper(config) as scraper:
        result = await scraper.run_target(target)

    assert result.ok
    assert result.degraded is True
    assert result.health_key is HealthAlertKey.DEGRADED
    assert result.extraction_failures == 1
    assert len(result.items) == 1
    assert result.items[0].title == "A Valid Product"
    assert result.screenshot is not None
    assert Path(result.screenshot).is_file()


async def test_retry_backoff_recovers_from_503(fixture_server, tmp_path):
    class FlakyHandler(SimpleHTTPRequestHandler):
        attempts = 0

        def do_GET(self) -> None:
            type(self).attempts += 1
            if type(self).attempts <= 2:
                self.send_response(503)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"temporarily unavailable")
                return
            super().do_GET()

        def log_message(self, format: str, *args: object) -> None:
            pass

    from functools import partial

    handler = partial(FlakyHandler, directory=str(FIXTURE_DIR))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/catalog_primary.html"
        target = make_target(url)
        config = make_app_config(tmp_path, [target], max_retries=3)
        async with running_scraper(config) as scraper:
            result = await scraper.run_target(target)
        assert result.ok
        assert result.attempts == 3
        assert FlakyHandler.attempts == 3
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

# Scrape Alert Bot

[![tests](https://github.com/TafsirFaiyaz/scrape-alert-bot/actions/workflows/tests.yml/badge.svg)](https://github.com/TafsirFaiyaz/scrape-alert-bot/actions/workflows/tests.yml)

A resilient, production-oriented web scraper and alert bot built with **async Playwright**, **SQLite**, **Pydantic v2**, and **APScheduler**. It watches product catalogues, normalizes listings, deduplicates them deterministically, and alerts on new items or meaningful price drops over Telegram and/or SMTP email.

The default target is [Books to Scrape](https://books.toscrape.com/), a public sandbox maintained for scraping practice, so the pipeline is runnable immediately.

---

## Highlights

| Guardrail | Implementation |
|---|---|
| Anti-fragile extraction | Primary + ordered fallback selectors per field (CSS or XPath, optional attribute/regex), optional `wait_for` selector, per-item validation |
| Failure visibility | Full-page screenshot to `./logs/errors/` plus a throttled health-warning alert instead of silent failure |
| Deduplication contract | SHA-256 of canonical URL + normalized title; alerts only for unseen items or a price below the stored `last_price` |
| Politeness | Random 2–6 second gap between page requests and one serialized request at a time |
| Transient failures | Exponential backoff + jitter on HTTP 408/425/429/5xx, network errors, and extraction timeouts; honors `Retry-After` |
| Transactional alerting | Pending alert persisted before delivery; failed sends are retried instead of lost |
| Browser hygiene | Fresh browser context per attempt, always disposed in `finally` |
| Config safety | Strict Pydantic models reject typos, invalid selector combinations, and conflicting SMTP modes at startup |
| Observability | Rotating logs, per-run SQLite history, alert audit table, health-alert cooldowns |
| Testability | Local HTML fixtures + a local HTTP server; retry, fallback, screenshot, dedupe, and notifier tests |

---

## Architecture

```text
                     ┌──────────────────────────────┐
                     │           main.py            │
                     │  CLI · APScheduler · policy  │
                     └──────────────┬───────────────┘
                                    │
              ┌─────────────────────┼──────────────────────┐
              │                     │                      │
              ▼                     ▼                      ▼
      ┌───────────────┐     ┌───────────────┐      ┌───────────────┐
      │  scraper.py   │     │  storage.py   │      │  notifier.py  │
      │  Playwright   │     │    SQLite     │      │ Telegram/SMTP │
      │ retries/jitter│     │ dedupe+ledger │      │ transactional │
      └───────┬───────┘     └───────┬───────┘      └───────┬───────┘
              │                     │                      │
              ▼                     ▼                      ▼
      models.py · filters.py · utils.py · config.py · logging_setup.py
```

### Files

```text
.
├── config.yaml              # Targets, selectors, filters, polling, retry policy
├── scraper.py               # Async Playwright fetch + extraction + screenshots
├── storage.py               # SQLite dedupe, pending alerts, run/alert history
├── notifier.py              # Telegram Bot API + SMTP delivery
├── main.py                  # --once / --daemon entry point
├── models.py                # Pydantic config + normalized item models
├── filters.py               # Keyword/price eligibility rules
├── config.py                # YAML/.env loading and path resolution
├── utils.py                 # URL canonicalization, price parsing, hashing
├── logging_setup.py         # Rotating UTC logs
├── tests/
│   ├── fixtures/            # Primary, fallback, broken, partial HTML catalogues
│   ├── conftest.py          # Local HTTP server fixture
│   └── test_*.py            # 71 unit/integration tests
├── .github/workflows/tests.yml
├── requirements.txt
├── requirements-dev.txt
├── .env.example
└── pyproject.toml
```

---

## Quick start

### 1. Requirements

- Python **3.11+**
- Windows, macOS, or Linux
- A Telegram bot token and/or SMTP account (optional for dry runs)

### 2. Install

```bash
git clone https://github.com/TafsirFaiyaz/scrape-alert-bot.git
cd scrape-alert-bot

python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS/Linux
source .venv/bin/activate

pip install -r requirements.txt
python -m playwright install chromium
```

### 3. Configure notifications

```bash
cp .env.example .env
```

Edit `.env` and fill in **one or both** channels. See [Notifications](#notifications) below.

### 4. Validate and dry-run

```bash
python main.py --validate-config
python main.py --once --dry-run
```

`--dry-run` logs every notification instead of sending it and uses an in-memory database unless `--db` is supplied, so it does not consume real alert state.

### 5. Run

```bash
python main.py --once       # one cycle across all enabled targets
python main.py --daemon     # long-running, per-target APScheduler intervals
```

---

## CLI

```text
python main.py [--once | --daemon] [options]
```

| Option | Purpose |
|---|---|
| `--once` | Run every enabled target once (default when neither mode is given) |
| `--daemon` | Run on each target's `interval_minutes` |
| `--config PATH` | Config file (default `config.yaml`) |
| `--env-file PATH` | Credentials file (default `.env`) |
| `--target NAME` | Run only this target; repeatable; may explicitly run a disabled target |
| `--db PATH` | Override the SQLite path |
| `--dry-run` | Log alerts, do not send; in-memory DB by default |
| `--validate-config` | Validate config and print a summary, then exit |
| `--log-level` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |

Exit codes: `0` success (degraded runs included), `1` a target failed or fatal error, `2` configuration error, `130` interrupted.

---

## Configuration

`config.yaml` has an `app:` section plus a `targets:` list. Unknown keys are rejected.

```yaml
app:
  database_path: "./data/scraper.db"
  log_dir: "./logs"
  error_screenshot_dir: "./logs/errors"
  timezone: "UTC"

  browser: "chromium"          # chromium | firefox | webkit
  headless: true
  navigation_timeout_ms: 45000
  action_timeout_ms: 15000

  jitter_min_seconds: 2.0      # politeness gap between requests
  jitter_max_seconds: 6.0

  max_retries: 3
  backoff_base_seconds: 2.0
  backoff_max_seconds: 30.0

  health_alert_cooldown_minutes: 60
  run_on_start: true

targets:
  - name: "my-store"
    url: "https://shop.example.com/products"
    enabled: true
    interval_minutes: 30
    max_items: 100

    item_selector:
      css: "article.product"
    item_fallbacks:
      - css: "li.product-card"
      - xpath: "//div[@data-product]"

    wait_for:
      css: "article.product"

    fields:
      title:
        primary:
          css: "h2.title"
        fallbacks:
          - css: ".product-name"
          - xpath: ".//h2"
      price:
        primary:
          css: ".price"
        fallbacks:
          - css: "[data-price]"
            attribute: "data-price"
      url:
        primary:
          css: "a.product-link"
          attribute: "href"
        fallbacks:
          - css: "h2 a"
            attribute: "href"

    filters:
      include_keywords: ["headphones"]
      exclude_keywords: ["refurbished", "used"]
      min_price: 10.0
      max_price: 250.0

    alert:
      enabled: true
      on_price_drop: true
      min_drop_percent: 5.0
      currency: "USD"
```

### Selector rules

Each selector defines **exactly one** of `css` or `xpath`.

```yaml
# CSS, text content
primary:
  css: ".price"

# Attribute instead of text
primary:
  css: "a.product-link"
  attribute: "href"

# XPath (relative to the item node)
fallbacks:
  - xpath: ".//h3/a"
    attribute: "title"

# Regex over the extracted string; first capture group wins
primary:
  css: ".stock"
  regex: "(\d+)\s+left"
```

Fallbacks are tried in order, per field and per item. An item with a missing title, or a missing/unparseable price when a price selector is configured, is rejected without killing the rest of the page. If **50% or more** of candidates fail validation, the run is marked `degraded`, a screenshot is captured, and a health warning is sent while valid items are still processed.

### Price parsing

The parser handles common locale formats and ranges:

| Input | Result |
|---|---|
| `$19.99` | `19.99` |
| `£1,234.50` | `1234.50` |
| `1.234,56 €` | `1234.56` |
| `1 234,56` | `1234.56` |
| `Now $12.50` | `12.50` |
| `Call for price` | `None` |

### Alert policy

An item is **observed** on every run. An alert is *owed* when:

1. the item hash has never been seen, **or**
2. its numeric price is lower than the stored `last_price`.

It is **delivered** only if it also passes:

- `filters.include_keywords` (if non-empty, at least one must match),
- `filters.exclude_keywords` (none may match),
- `filters.min_price` / `filters.max_price` (if set),
- `alert.on_price_drop` and `alert.min_drop_percent` (for price drops).

Suppressed items are still tracked, so a later drop into the price band can alert. New items are reported as `New item`; after the first successful alert, later reductions are reported as `Price drop` with the previous price and percentage.

---

## Deduplication contract

```python
canonical_url = canonicalize_url(item_url)
normalized_title = NFKC(title).casefold().collapse_whitespace()
item_hash = sha256(canonical_url + "\x1f" + normalized_title).hexdigest()
```

Canonicalization:

- resolves relative URLs,
- lowercases scheme/host and removes default ports,
- drops fragments,
- removes `utm_*`, `fbclid`, `gclid`, `ref`, etc.,
- sorts query parameters,
- normalizes duplicate/trailing slashes.

The `items` table tracks `item_hash`, `first_seen`, `last_seen`, `last_price`, `last_alert_price`, `alert_sent`, `pending_alert`, and delivery metadata. `first_seen` is immutable.

### Alert state machine

1. `observe()` reads the previous price and computes whether an alert is owed.
2. Policy is applied. If ineligible, the obligation is cleared; the price remains tracked.
3. `queue_alert()` persists the pending obligation **before** any network call.
4. Delivery is attempted to every enabled channel.
5. On success: `alert_sent = 1`, pending cleared, price recorded, audit row written.
6. On failure: `alert_sent = 0`, pending retained, `alert_attempts` incremented. The next run retries.

Delivery is **at-least-once**. If one of several channels fails, the alert remains pending so no channel loses it; a duplicate can occur on the next retry.

---

## Politeness and retry policy

- A random delay between `jitter_min_seconds` and `jitter_max_seconds` is enforced between navigation starts.
- All navigations are serialized through an `asyncio.Lock`, even when targets fire concurrently.
- HTTP `408`, `425`, `429`, and `5xx` are retried with exponential backoff plus jitter.
- `Retry-After` is honored, capped at 120 seconds.
- Network failures, Playwright timeouts, and extraction failures are retried up to `max_retries`.
- `401`, `403`, `404`, and other non-transient `4xx` fail fast; retrying usually worsens blocking.
- Each attempt gets a fresh `BrowserContext`, closed in `finally`.

---

## Failure health warnings

When a target cannot be fetched or extracted:

1. A full-page screenshot is written to `./logs/errors/YYYYMMDDTHHMMSSZ_<target>_<reason>.png`.
2. A health-warning alert is sent (screenshot attached when possible).
3. The failure is recorded in `runs`; the process continues with other targets.
4. Repeated warnings are throttled by `health_alert_cooldown_minutes` per target + failure class.

If the screenshot itself fails, the alert still goes out with `Debug screenshot: not captured`.

---

## Notifications

### Telegram

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the token.
2. Start a chat with the bot (or add it to a group).
3. Read the chat id from:

```text
https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates
```

4. Set:

```dotenv
TELEGRAM_BOT_TOKEN=123456:ABC...
TELEGRAM_CHAT_ID=123456789
```

Item alerts use HTML formatting and escape user-controlled titles. Health warnings attach the screenshot via `sendPhoto`, falling back to text if the upload fails.

### SMTP email

```dotenv
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_USERNAME=bot@example.com
SMTP_PASSWORD=app-password
SMTP_FROM=bot@example.com
SMTP_TO=you@example.com,oncall@example.com
SMTP_STARTTLS=true
SMTP_USE_SSL=false
```

- Port 587: `SMTP_STARTTLS=true`, `SMTP_USE_SSL=false`
- Port 465: `SMTP_STARTTLS=false`, `SMTP_USE_SSL=true`

The two TLS modes are mutually exclusive and validated at startup. Emails include a plain-text body, HTML body, and the failure screenshot attachment for health warnings.

If no channel is configured, delivery fails loudly (and alerts stay pending) rather than pretending success. Use `--dry-run` for local experimentation.

---

## Daemon mode

APScheduler creates one interval job per target:

- `max_instances=1` prevents overlapping runs of the same target,
- `coalesce=True` collapses missed runs after sleep/hibernation,
- `misfire_grace_time` tolerates short scheduler stalls,
- `run_on_start: true` runs all targets once before scheduling.

Graceful shutdown handles `SIGINT`/`SIGTERM` (with a Windows-compatible fallback), closes the scheduler, browser, and SQLite connection.

### Run as a systemd service (Linux)

```ini
[Unit]
Description=Scrape Alert Bot
After=network-online.target

[Service]
WorkingDirectory=/opt/scrape-alert-bot
Environment=PYTHONUNBUFFERED=1
ExecStart=/opt/scrape-alert-bot/.venv/bin/python main.py --daemon
Restart=always
RestartSec=15
User=scraper

[Install]
WantedBy=multi-user.target
```

### Run from cron instead

```cron
*/30 * * * * cd /opt/scrape-alert-bot && .venv/bin/python main.py --once >> logs/cron.log 2>&1
```

---

## Database

SQLite runs in WAL mode with a 10-second busy timeout. Tables:

| Table | Purpose |
|---|---|
| `items` | Current item state, prices, alert flags, pending obligations |
| `alerts` | Immutable audit log of successfully delivered alerts |
| `runs` | Per-target run history, counts, status, errors |
| `health_alerts` | Cooldown timestamps for health warnings |
| `schema_meta` | Schema version |

Inspect with:

```bash
sqlite3 data/scraper.db "SELECT target_name, title, last_price, alert_sent FROM items LIMIT 10;"
sqlite3 data/scraper.db "SELECT target_name, status, items_seen, alerts_sent FROM runs ORDER BY id DESC LIMIT 10;"
```

---

## Tests

```bash
pip install -r requirements-dev.txt
python -m playwright install chromium
pytest -q
ruff check .
```

The suite covers:

- URL canonicalization, hashing, title normalization, price parsing
- config loading, env expansion, strict validation, path resolution
- dedupe transitions: new → alerted → duplicate → price drop → recovery
- pending alert retries and alert audit history
- keyword/price/drop-percentage policy
- notifier payloads, HTML escaping, channel fan-out, SMTP failures
- Playwright extraction against local HTML fixtures (primary, fallback, broken, partial)
- 503 retry/backoff recovery
- screenshot creation on extraction failure
- end-to-end policy orchestration with a fake notifier

All tests use `127.0.0.1` fixtures and never touch a real store.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Executable doesn't exist ... chromium` | `python -m playwright install chromium` |
| `No items matched the selector chain` | Inspect the screenshot in `logs/errors/`; update primary/fallback selectors |
| `HTTP 403` | The site is blocking automation. Slow down, use a permitted API/feed, or review the site's terms |
| Telegram 400 `chat not found` | Start a chat with the bot first; verify `TELEGRAM_CHAT_ID` |
| Alerts stay pending | Check `notifier` errors in `logs/scraper.log`; credentials or network are failing |
| Health warning spam | Increase `health_alert_cooldown_minutes` |
| No price-drop alerts | Verify `alert.on_price_drop`, `min_drop_percent`, and the configured price band |
| Config error about `app` | Keep `app:` and `targets:` siblings, or flatten the app keys to the top level |

---

## Operational and ethical notes

- Respect each site's `robots.txt`, terms of service, and applicable law.
- Keep intervals conservative; the default 2–6 second jitter is a floor, not a license to hammer a site.
- Prefer official APIs or feeds where available.
- This tool is for monitoring and personal alerting, not for republishing content or bypassing paywalls/access controls.
- The scraper does not solve CAPTCHAs or evade authentication. If a site blocks the browser, treat it as a signal to stop and reconsider access.

---

## License

MIT — see [LICENSE](LICENSE).

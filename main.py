"""Entry point: one-shot and scheduled scraping with transactional alerts.

Usage
-----
    python main.py --once
    python main.py --daemon
    python main.py --once --dry-run
    python main.py --validate-config
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from dataclasses import dataclass
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from config import (
    ConfigError,
    load_config,
    load_notification_settings,
    resolve_runtime_paths,
)
from filters import evaluate_eligibility
from logging_setup import configure_logging
from models import (
    AppConfig,
    HealthAlertKey,
    NotificationResult,
    RunStatus,
    ScrapeResult,
    TargetConfig,
)
from notifier import Notifier
from scraper import Scraper
from storage import Storage
from utils import utc_now_iso

logger = logging.getLogger(__name__)


@dataclass
class ProcessedRun:
    scrape: ScrapeResult
    items_new: int = 0
    alerts_sent: int = 0
    alert_failures: int = 0
    suppressed: int = 0
    health_alert_sent: bool = False

    @property
    def status(self) -> RunStatus:
        if not self.scrape.ok:
            return RunStatus.FAILED
        if self.scrape.degraded or self.alert_failures > 0:
            return RunStatus.DEGRADED
        return RunStatus.SUCCESS

    @property
    def error(self) -> str | None:
        if self.scrape.error:
            return self.scrape.error
        if self.alert_failures:
            return f"{self.alert_failures} alert(s) could not be delivered"
        return None


class ScrapeBot:
    """Coordinates scraping, deduplication, policy, alerts, and health warnings."""

    def __init__(
        self,
        config: AppConfig,
        storage: Storage,
        notifier: Notifier,
        *,
        dry_run: bool = False,
    ) -> None:
        self.config = config
        self.storage = storage
        self.notifier = notifier
        self.dry_run = dry_run
        self.scraper = Scraper(config)

    async def __aenter__(self) -> ScrapeBot:
        await self.scraper.start()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.scraper.stop()

    async def run_all(self, targets: list[TargetConfig]) -> list[ProcessedRun]:
        results = []
        for target in targets:
            results.append(await self.run_target(target))
        return results

    async def run_target(self, target: TargetConfig) -> ProcessedRun:
        run_id = self.storage.start_run(target.name)
        try:
            scrape = await self.scraper.run_target(target)
            processed = await self.process_scrape_result(target, scrape)
            self.storage.finish_run(
                run_id,
                status=processed.status.value,
                items_seen=len(scrape.items),
                items_new=processed.items_new,
                alerts_sent=processed.alerts_sent,
                error=processed.error,
            )
            return processed
        except asyncio.CancelledError:
            self.storage.finish_run(
                run_id,
                status=RunStatus.FAILED.value,
                items_seen=0,
                items_new=0,
                alerts_sent=0,
                error="cancelled",
            )
            raise
        except Exception as exc:
            logger.exception("%s: run failed", target.name)
            self.storage.finish_run(
                run_id,
                status=RunStatus.FAILED.value,
                items_seen=0,
                items_new=0,
                alerts_sent=0,
                error=f"{type(exc).__name__}: {exc}",
            )
            scrape = ScrapeResult(
                target_name=target.name,
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
                health_key=HealthAlertKey.FETCH_FAILED,
            )
            return ProcessedRun(scrape=scrape)

    async def process_scrape_result(
        self, target: TargetConfig, scrape: ScrapeResult
    ) -> ProcessedRun:
        """Apply dedupe + policy and dispatch alerts for one scrape result."""
        processed = ProcessedRun(scrape=scrape)

        for item in scrape.items:
            observation = self.storage.observe(item)
            if observation.is_new:
                processed.items_new += 1

            if observation.reason is None:
                continue

            eligibility = evaluate_eligibility(
                item,
                target,
                observation.reason,
                observation.previous_price,
            )
            if not eligibility.eligible:
                processed.suppressed += 1
                logger.info(
                    "%s: alert suppressed for '%s' (%s)",
                    target.name,
                    item.title,
                    eligibility.reason,
                )
                # If a previous delivery failed and the item no longer
                # qualifies, drop the stale obligation instead of retrying it
                # forever.
                self.storage.clear_pending(item.item_hash)
                continue

            self.storage.queue_alert(item, observation.reason)
            result = await self.notifier.send_item_alert(
                item,
                observation.reason,
                previous_price=observation.previous_price,
            )
            if result.delivered:
                self.storage.mark_alert_sent(
                    item,
                    observation.reason,
                    sorted(result.channels),
                    previous_price=observation.previous_price,
                )
                processed.alerts_sent += 1
            else:
                self.storage.mark_alert_failed(item.item_hash, "; ".join(result.errors))
                processed.alert_failures += 1
                logger.error(
                    "%s: alert delivery failed for '%s': %s",
                    target.name,
                    item.title,
                    "; ".join(result.errors) or "unknown error",
                )

        if scrape.health_key is not None:
            processed.health_alert_sent = await self._send_health_warning(target, scrape)

        return processed

    async def _send_health_warning(self, target: TargetConfig, scrape: ScrapeResult) -> bool:
        key = f"{target.name}:{scrape.health_key}"
        if not self.storage.health_alert_due(key, self.config.health_alert_cooldown_minutes):
            logger.info("%s: health warning throttled by cooldown", target.name)
            return False

        if scrape.ok and scrape.degraded:
            message = (
                f"Partial extraction: {scrape.extraction_failures} candidate item(s) "
                "failed validation. Valid items were still processed."
            )
        else:
            message = scrape.error or "unknown scrape failure"

        result: NotificationResult = await self.notifier.send_health_alert(
            target,
            message,
            screenshot=scrape.screenshot,
        )
        if result.delivered:
            self.storage.mark_health_alert_sent(key)
            logger.warning("%s: health warning dispatched", target.name)
        else:
            logger.error(
                "%s: health warning failed: %s",
                target.name,
                "; ".join(result.errors) or "unknown error",
            )
        return result.delivered


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Resilient Playwright scraper with SQLite dedupe and alerts."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Run every enabled target once.")
    mode.add_argument("--daemon", action="store_true", help="Run forever on per-target intervals.")
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml.")
    parser.add_argument("--env-file", default=".env", help="Path to .env file.")
    parser.add_argument(
        "--db",
        default=None,
        help="Override database path. Defaults to :memory: when --dry-run is used.",
    )
    parser.add_argument(
        "--target",
        action="append",
        default=None,
        metavar="NAME",
        help="Only run this target (repeatable).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Log notifications instead of sending them; uses an in-memory DB unless --db.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
    )
    parser.add_argument(
        "--validate-config",
        action="store_true",
        help="Validate config and print a summary, then exit.",
    )
    return parser


def _select_targets(config: AppConfig, requested: list[str] | None) -> list[TargetConfig]:
    enabled = config.enabled_targets
    if requested:
        by_name = {target.name: target for target in config.targets}
        missing = sorted(set(requested) - set(by_name))
        if missing:
            raise ConfigError(f"unknown target(s): {', '.join(missing)}")
        selected = [by_name[name] for name in requested]
        disabled = [target.name for target in selected if not target.enabled]
        if disabled:
            logger.warning("Running explicitly selected disabled target(s): %s", disabled)
        return selected
    if not enabled:
        raise ConfigError("no enabled targets in config")
    return enabled


def _print_validation(config: AppConfig, notifications: object) -> None:
    print(f"Config OK: {len(config.targets)} target(s), {len(config.enabled_targets)} enabled")
    for target in config.targets:
        state = "enabled" if target.enabled else "disabled"
        print(f"  - {target.name}: {state}, every {target.interval_minutes}m, {target.url}")
    channels = getattr(notifications, "enabled_channels", [])
    print(f"Notification channels: {', '.join(channels) if channels else 'none configured'}")


def build_scheduler(
    config: AppConfig, bot: ScrapeBot, targets: list[TargetConfig]
) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone=config.timezone)
    for target in targets:
        scheduler.add_job(
            bot.run_target,
            trigger=IntervalTrigger(
                minutes=target.interval_minutes,
                timezone=config.timezone,
            ),
            args=[target],
            id=f"scrape:{target.name}",
            name=target.name,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=max(60, target.interval_minutes * 30),
            replace_existing=True,
        )
    return scheduler


def _install_stop_handlers(stop_event: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()

    def request_stop(*_: object) -> None:
        logger.info("Shutdown requested")
        loop.call_soon_threadsafe(stop_event.set)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, request_stop)
        except (NotImplementedError, RuntimeError):
            try:
                signal.signal(sig, request_stop)
            except (ValueError, OSError):
                logger.debug("Could not install handler for %s", sig, exc_info=True)


async def run_once(bot: ScrapeBot, targets: list[TargetConfig]) -> int:
    results = await bot.run_all(targets)
    for processed in results:
        logger.info(
            "SUMMARY %s: status=%s items=%d new=%d alerts=%d suppressed=%d "
            "failures=%d attempts=%d duration=%.2fs",
            processed.scrape.target_name,
            processed.status.value,
            len(processed.scrape.items),
            processed.items_new,
            processed.alerts_sent,
            processed.suppressed,
            processed.scrape.extraction_failures,
            processed.scrape.attempts,
            processed.scrape.duration_seconds,
        )
    return 0 if all(p.status != RunStatus.FAILED for p in results) else 1


async def run_daemon(bot: ScrapeBot, targets: list[TargetConfig]) -> int:
    if bot.config.run_on_start:
        await run_once(bot, targets)

    scheduler = build_scheduler(bot.config, bot, targets)
    scheduler.start()
    logger.info(
        "Daemon started with %d target(s); next runs: %s",
        len(targets),
        ", ".join(
            f"{job.name} at {job.next_run_time.isoformat() if job.next_run_time else 'n/a'}"
            for job in scheduler.get_jobs()
        ),
    )

    stop_event = asyncio.Event()
    _install_stop_handlers(stop_event)
    try:
        await stop_event.wait()
    finally:
        scheduler.shutdown(wait=False)
        logger.info("Daemon stopped")
    return 0


async def async_main(args: argparse.Namespace, config: AppConfig) -> int:
    targets = _select_targets(config, args.target)
    notifications = load_notification_settings(args.env_file)
    notifier = Notifier(notifications, dry_run=args.dry_run)

    database_path = args.db
    if database_path is None:
        database_path = ":memory:" if args.dry_run else config.database_path
    storage = Storage(database_path)
    logger.info("SQLite database: %s", database_path)

    bot = ScrapeBot(config, storage, notifier, dry_run=args.dry_run)
    try:
        async with bot:
            if args.once or not args.daemon:
                return await run_once(bot, targets)
            return await run_daemon(bot, targets)
    finally:
        logger.info("Database stats: %s", storage.stats())
        storage.close()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config_path = Path(args.config).expanduser().resolve()
    try:
        config = load_config(config_path)
        config = resolve_runtime_paths(config, config_path.parent)
        notifications = load_notification_settings(args.env_file)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if args.validate_config:
        _print_validation(config, notifications)
        return 0

    try:
        configure_logging(config.log_dir, args.log_level)
    except OSError as exc:
        print(f"Cannot initialize logging: {exc}", file=sys.stderr)
        return 2

    logger.info("Starting %s at %s", config.name, utc_now_iso())
    if args.dry_run:
        logger.warning("DRY RUN: no messages will be sent")

    try:
        return asyncio.run(async_main(args, config))
    except KeyboardInterrupt:
        logger.info("Interrupted")
        return 130
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 2
    except Exception:
        logger.exception("Fatal error")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

from pathlib import Path

from models import AlertReason
from storage import Storage
from tests.support import make_item


def make_storage(tmp_path: Path) -> Storage:
    return Storage(tmp_path / "test.db")


def test_new_item_is_queued_as_new(tmp_path: Path) -> None:
    with make_storage(tmp_path) as storage:
        item = make_item(price=100.0)
        observation = storage.observe(item)
        assert observation.is_new
        assert observation.reason is AlertReason.NEW
        assert observation.previous_price is None
        row = storage.get_item(item.item_hash)
        assert row is not None
        assert row["alert_sent"] == 0
        assert row["first_seen"] == row["last_seen"]
        assert row["last_price"] == 100.0


def test_duplicate_after_alert_does_not_alert_again(tmp_path: Path) -> None:
    with make_storage(tmp_path) as storage:
        item = make_item(price=100.0)
        first = storage.observe(item)
        storage.queue_alert(item, first.reason)
        storage.mark_alert_sent(item, first.reason, ["test"], first.previous_price)

        second = storage.observe(make_item(price=100.0))
        assert second.reason is None
        assert not second.is_new
        row = storage.get_item(item.item_hash)
        assert row is not None
        assert row["alert_sent"] == 1
        assert row["first_seen"] == second.first_seen
        assert row["alert_count"] == 1


def test_price_drop_triggers_alert_with_previous_price(tmp_path: Path) -> None:
    with make_storage(tmp_path) as storage:
        item = make_item(price=100.0)
        first = storage.observe(item)
        storage.mark_alert_sent(item, first.reason, ["test"], first.previous_price)

        dropped = make_item(price=80.0)
        observation = storage.observe(dropped)
        assert observation.reason is AlertReason.PRICE_DROP
        assert observation.previous_price == 100.0

        storage.queue_alert(dropped, observation.reason)
        row = storage.get_item(item.item_hash)
        assert row is not None
        assert row["alert_sent"] == 0
        assert row["pending_alert"] == "price_drop"

        storage.mark_alert_sent(dropped, observation.reason, ["test"], 100.0)
        row = storage.get_item(item.item_hash)
        assert row is not None
        assert row["alert_sent"] == 1
        assert row["last_price"] == 80.0
        assert row["last_alert_price"] == 80.0
        assert row["alert_count"] == 2

        history = storage.alert_history()
        assert history[0]["reason"] == "price_drop"
        assert history[0]["old_price"] == 100.0
        assert history[0]["new_price"] == 80.0


def test_price_increase_updates_price_without_alert(tmp_path: Path) -> None:
    with make_storage(tmp_path) as storage:
        item = make_item(price=100.0)
        storage.mark_alert_sent(item, storage.observe(item).reason, ["test"])

        observation = storage.observe(make_item(price=120.0))
        assert observation.reason is None
        row = storage.get_item(item.item_hash)
        assert row is not None
        assert row["last_price"] == 120.0
        assert row["alert_sent"] == 1


def test_failed_delivery_is_retried_on_next_observation(tmp_path: Path) -> None:
    with make_storage(tmp_path) as storage:
        item = make_item(price=100.0)
        first = storage.observe(item)
        storage.queue_alert(item, first.reason)
        storage.mark_alert_failed(item.item_hash, "telegram down")

        retry = storage.observe(make_item(price=100.0))
        assert retry.reason is AlertReason.NEW
        row = storage.get_item(item.item_hash)
        assert row is not None
        assert row["alert_sent"] == 0
        assert row["alert_attempts"] == 1
        assert row["last_error"] == "telegram down"


def test_pending_price_drop_survives_retry(tmp_path: Path) -> None:
    with make_storage(tmp_path) as storage:
        item = make_item(price=100.0)
        first = storage.observe(item)
        storage.mark_alert_sent(item, first.reason, ["test"])
        dropped = make_item(price=70.0)
        observation = storage.observe(dropped)
        storage.queue_alert(dropped, observation.reason)
        storage.mark_alert_failed(item.item_hash, "smtp down")

        retry = storage.observe(make_item(price=70.0))
        assert retry.reason is AlertReason.PRICE_DROP
        assert retry.previous_price == 100.0


def test_clear_pending_drops_stale_obligation(tmp_path: Path) -> None:
    with make_storage(tmp_path) as storage:
        item = make_item(price=100.0)
        first = storage.observe(item)
        storage.queue_alert(item, first.reason)
        storage.mark_alert_failed(item.item_hash, "down")
        storage.clear_pending(item.item_hash, mark_sent=True)
        row = storage.get_item(item.item_hash)
        assert row is not None
        assert row["pending_alert"] is None
        assert row["alert_sent"] == 1


def test_health_alert_cooldown(tmp_path: Path) -> None:
    with make_storage(tmp_path) as storage:
        assert storage.health_alert_due("target:extraction_failed", 60)
        storage.mark_health_alert_sent("target:extraction_failed")
        assert not storage.health_alert_due("target:extraction_failed", 60)
        assert storage.health_alert_due("target:extraction_failed", 0)
        assert storage.health_alert_due("other:extraction_failed", 60)


def test_run_history(tmp_path: Path) -> None:
    with make_storage(tmp_path) as storage:
        run_id = storage.start_run("fixture")
        storage.finish_run(
            run_id,
            status="success",
            items_seen=3,
            items_new=1,
            alerts_sent=1,
        )
        row = storage.connection.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        assert row["status"] == "success"
        assert row["items_seen"] == 3
        assert row["finished_at"] is not None

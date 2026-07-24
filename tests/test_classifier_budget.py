from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from polybot.core.budget import ClassifierBudgetStore
from polybot.core.config import ClassifierConfig


def test_shared_sqlite_budget_serializes_final_slots_across_bots(tmp_path) -> None:
    db_path = tmp_path / "fleet-budget.sqlite3"
    config = ClassifierConfig(
        max_escalations_per_hour=10,
        max_escalations_per_day=100,
        max_classifier_errors_per_hour=10,
        budget_db_path=str(db_path),
    )
    stores = [
        ClassifierBudgetStore(tmp_path / f"market-{index}", db_path)
        for index in range(30)
    ]

    with ThreadPoolExecutor(max_workers=len(stores)) as pool:
        results = list(pool.map(lambda store: store.reserve_attempts(config), stores))

    assert results.count(None) == 10
    assert results.count("classifier_budget_exhausted_hourly") == 20
    status = stores[0].status(config)
    assert status["attempts_this_hour"] == 10
    assert status["remaining_this_hour"] == 0
    assert status["block_reason"] == "classifier_budget_exhausted_hourly"


def test_multi_pass_reservation_is_all_or_nothing(tmp_path) -> None:
    db_path = tmp_path / "fleet-budget.sqlite3"
    config = ClassifierConfig(
        max_escalations_per_hour=3,
        max_escalations_per_day=3,
        budget_db_path=str(db_path),
    )
    first = ClassifierBudgetStore(tmp_path / "one", db_path)
    second = ClassifierBudgetStore(tmp_path / "two", db_path)

    assert first.reserve_attempts(config, 2) is None
    assert second.reserve_attempts(config, 2) == "classifier_budget_exhausted_hourly"
    assert first.status(config)["attempts_this_hour"] == 2


def test_shared_error_cap_and_notification_dedupe(tmp_path) -> None:
    db_path = tmp_path / "fleet-budget.sqlite3"
    config = ClassifierConfig(
        max_escalations_per_hour=10,
        max_escalations_per_day=10,
        max_classifier_errors_per_hour=1,
        budget_db_path=str(db_path),
    )
    first = ClassifierBudgetStore(tmp_path / "one", db_path)
    second = ClassifierBudgetStore(tmp_path / "two", db_path)

    first.record_error()
    assert second.block_reason(config) == "classifier_error_cap_exceeded"
    assert first.mark_notified_once("classifier_error_cap_exceeded", "hour") is True
    assert second.mark_notified_once("classifier_error_cap_exceeded", "hour") is False


def test_standalone_budget_keeps_local_json_backend(tmp_path) -> None:
    config = ClassifierConfig(max_escalations_per_hour=2)
    store = ClassifierBudgetStore(tmp_path)

    assert store.reserve_attempts(config) is None
    assert store.status(config)["backend"] == "json"
    assert (tmp_path / "classifier_budget.json").exists()

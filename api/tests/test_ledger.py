"""走行の台帳の制約（domain/ledger.py の publish_result・checked_ledger・is_deleted）。

pipeline の records.py にも同じ関数があり、どちらも contracts/examples/records/ の見本で確かめる（#150）。
"""

import copy
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ct125_api.domain import ledger as ledgermod
from ct125_api.domain.exceptions import LedgerConstraintError, RunNotPublishableError

EXAMPLES = Path(__file__).resolve().parents[2] / "contracts" / "examples" / "records"
PUBLISHED = "ride_20261108_011304"   # 見本の run.json で成功し、見本の台帳で公開中の走行
FAILED = "ride_20261109_020000"      # 見本の run.json で失敗した走行
NOW = datetime(2026, 11, 9, 6, 0, 0, tzinfo=timezone.utc)


def example(name: str) -> dict:
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


def test_publish_result_copies_the_same_fields_as_the_examples():
    ledger, run = example("ledger.json"), example("run.json")
    result = next(r for r in run["rides"] if r["ride_id"] == PUBLISHED)
    entry = {**ledger["rides"][PUBLISHED], "kind": None, "kind_metrics": None, "published_run": None, "runs": []}
    assert ledgermod.publish_result(entry, run["run_id"], result) == ledger["rides"][PUBLISHED]


def test_failed_result_cannot_be_published():
    ledger, run = example("ledger.json"), example("run.json")
    ledger["rides"][FAILED]["runs"].insert(0, run["run_id"])
    with pytest.raises(RunNotPublishableError):
        ledgermod.point_to_run(ledger, FAILED, run, NOW)
    failed = next(r for r in run["rides"] if r["ride_id"] == FAILED)
    with pytest.raises(RunNotPublishableError):
        ledgermod.publish_result(ledger["rides"][FAILED], run["run_id"], failed)


def test_delete_and_restore_set_only_the_deleted_time_and_user():
    ledger = example("ledger.json")
    deleted = ledgermod.mark_deleted(ledger, PUBLISHED, "admin", NOW)
    entry = deleted["rides"][PUBLISHED]
    assert ledgermod.is_deleted(entry) and entry["deleted_at"] == "2026-11-09T06:00:00Z" and entry["deleted_by"] == "admin"
    assert "deleted" not in entry
    restored = ledgermod.restore(deleted, PUBLISHED, NOW)["rides"][PUBLISHED]
    assert not ledgermod.is_deleted(restored) and restored["deleted_by"] is None
    ledgermod.checked_ledger(deleted)
    ledgermod.checked_ledger(ledgermod.restore(deleted, PUBLISHED, NOW))


def test_checked_ledger_keeps_a_valid_ledger_and_drops_the_old_deleted_flag():
    ledger = example("ledger.json")
    assert ledgermod.checked_ledger(ledger) == ledger
    old = copy.deepcopy(ledger)
    for entry in old["rides"].values():
        entry["deleted"] = ledgermod.is_deleted(entry)  # 前の版の台帳
    assert ledgermod.checked_ledger(old) == ledger


@pytest.mark.parametrize("change, message", [
    ({"deleted_at": "2026-11-09T05:00:00Z"}, "消した日時と消した人"),
    ({"deleted_by": "admin"}, "消した日時と消した人"),
    ({"kind": None}, "公開中の結果と分類"),
    ({"kind_metrics": None}, "公開中の結果と分類"),
    ({"published_run": None}, "公開中の結果と分類"),
    ({"runs": []}, "処理した処理の一覧にありません"),
    ({"ride_id": "ride_20261109_020000"}, "ride_id"),
])
def test_checked_ledger_refuses_a_broken_entry(change, message):
    ledger = example("ledger.json")
    ledger["rides"][PUBLISHED].update(change)
    with pytest.raises(LedgerConstraintError, match=message):
        ledgermod.checked_ledger(ledger)

# -*- coding: utf-8 -*-
"""一覧の配列のファイルの組み立て（lists.py。#151）。前のファイルにある行は読み直さず、増えた・変わった分だけを読む。"""
from __future__ import annotations

from datetime import datetime, timezone

from ct125 import lists

NOW = datetime(2026, 11, 9, 5, 0, 0, tzinfo=timezone.utc)
RUN_1 = "20261109T020000Z-aaaaaa"
RUN_2 = "20261109T030000Z-bbbbbb"


def _entry(published_run, name="2026/11/09の走行", deleted=False, kind="ride"):
    return {"name": name, "original_name": None, "kind": kind if published_run else None,
            "deleted_at": "2026-11-09T04:00:00Z" if deleted else None, "published_run": published_run}


def _ledger(**rides):
    return {"rides": rides}


class Reads:
    """読んだものを順に残す読み込み。"""

    def __init__(self, missing=()):
        self.calls = []
        self.missing = set(missing)

    def summary(self, run_id, ride_id):
        self.calls.append((run_id, ride_id))
        return None if run_id in self.missing else {"id": ride_id, "run": run_id}

    def record(self, key):
        self.calls.append(key)
        return None if key in self.missing else {
            "run_id": key, "action": "process", "started_at": "2026-11-09T02:00:00Z", "finished_at": "2026-11-09T02:00:20Z", "where": "lambda",
            "commit": "abc1234", "model_version": "20261109-020000", "status": "succeeded", "error": None, "config": {},
            "rides": [{"ride_id": "ride_001", "status": "succeeded", "kind": "ride", "kind_metrics": None, "n_windows": 1, "n_anomalies": 0, "error": None}],
            "created_at": "2026-11-09T02:00:00Z", "train": {"rides": [{}], "n_windows": 80},
        }


def test_ride_list_reads_only_rides_whose_published_run_changed():
    reads = Reads()
    first = lists.ride_list(_ledger(ride_001=_entry(RUN_1), ride_002=_entry(RUN_1), ride_003=_entry(None)), None, reads.summary, NOW)
    assert reads.calls == [(RUN_1, "ride_001"), (RUN_1, "ride_002")]   # 公開中の結果が無い走行は読まない
    reads.calls.clear()

    # 名前の付け直し・消す・公開中の結果の切り替えを 1 度に
    ledger = _ledger(ride_001=_entry(RUN_1, name="名前を変えた", deleted=True), ride_002=_entry(RUN_2), ride_003=_entry(None))
    second = lists.ride_list(ledger, first, reads.summary, NOW)

    assert reads.calls == [(RUN_2, "ride_002")]
    rows = {row["id"]: row for row in second["rides"]}
    assert rows["ride_001"]["name"] == rows["ride_001"]["summary"]["name"] == "名前を変えた"   # 台帳の項目は書いた台帳から
    assert rows["ride_001"]["deleted"] is True and rows["ride_001"]["deleted_at"] == "2026-11-09T04:00:00Z"
    assert rows["ride_002"]["published_run"] == RUN_2 and rows["ride_002"]["summary"]["run"] == RUN_2
    assert rows["ride_003"]["summary"] is None


def test_ride_list_drops_purged_rides_and_retries_missing_summaries():
    reads = Reads(missing={RUN_1})
    first = lists.ride_list(_ledger(ride_001=_entry(RUN_1), ride_002=_entry(RUN_2)), None, reads.summary, NOW)
    reads.calls.clear()

    second = lists.ride_list(_ledger(ride_001=_entry(RUN_1)), first, reads.summary, NOW)   # ride_002 を完全に削除した

    assert [row["id"] for row in second["rides"]] == ["ride_001"]
    assert reads.calls == [(RUN_1, "ride_001")]   # 要約が無かった行は、次に書くときにもう一度読む


def test_run_list_reads_only_new_runs_and_takes_the_saved_one():
    reads = Reads(missing={"20261109T040000Z-cccccc"})
    first = lists.run_list(None, [RUN_1, "20261109T040000Z-cccccc"], reads.record, NOW)
    assert [row["run_id"] for row in first["runs"]] == [RUN_1]   # run.json の無い処理（まだ終わっていない）は入れない
    reads.calls.clear()

    saved = {**reads.record(RUN_2), "run_id": RUN_2, "status": "failed", "error": "止まった"}
    reads.calls.clear()
    second = lists.run_list(first, [RUN_1, RUN_2], reads.record, NOW, saved=saved)

    assert reads.calls == []   # 前のファイルにある処理と、今書いた処理は読まない
    assert [row["run_id"] for row in second["runs"]] == [RUN_1, RUN_2]
    assert second["runs"][1]["status"] == "failed" and second["runs"][1]["rides"] == [{"ride_id": "ride_001", "status": "succeeded", "error": None}]
    assert "config" not in second["runs"][1]

    rewritten = lists.run_list(second, [RUN_1, RUN_2], reads.record, NOW, saved={**saved, "error": "書き直した"})
    assert rewritten["runs"][1]["error"] == "書き直した"   # 同じ処理の run.json を書き直したら、行も書き直す


def test_model_list_reads_only_new_versions():
    reads = Reads(missing={"20261106"})
    first = lists.model_list(None, ["20261106", "20261109-020000"], reads.record, NOW)
    assert [(row["version"], row["has_record"]) for row in first["models"]] == [("20261109-020000", True), ("20261106", False)]
    reads.calls.clear()

    second = lists.model_list(first, ["20261106", "20261109-020000", "20261110-010000"], reads.record, NOW)

    assert reads.calls == ["20261110-010000"]   # model.json の無い古い版も、読み直さない
    assert [row["version"] for row in second["models"]] == ["20261110-010000", "20261109-020000", "20261106"]
    assert second["models"][0]["n_rides"] == 1 and second["models"][0]["n_windows"] == 80

# -*- coding: utf-8 -*-
"""走行の台帳の制約（records.publish_result・checked_ledger・is_deleted）と、モデルの記録の分類（classify.check_config）。

台帳の分類と理由の数値は公開中の結果の写しなので、写すのは publish_result だけにし、書く前に checked_ledger で確かめる（#150）。
データ API の domain/ledger.py にも同じ関数があり、どちらも contracts/examples/records/ の見本で確かめる。
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from ct125 import classify, records
from ct125.config import load_config

EXAMPLES = Path(__file__).resolve().parents[2] / "contracts" / "examples" / "records"
PUBLISHED = "ride_20261108_011304"   # 見本の run.json で成功し、見本の台帳で公開中の走行
FAILED = "ride_20261109_020000"      # 見本の run.json で失敗した走行


def example(name: str) -> dict:
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


def unpublished(entry: dict) -> dict:
    return {**entry, "kind": None, "kind_metrics": None, "published_run": None, "runs": []}


# ------------------------------------------------------------------ 公開中の結果の写し
def test_publish_result_copies_the_same_fields_as_the_examples():
    ledger, run = example("ledger.json"), example("run.json")
    result = next(r for r in run["rides"] if r["ride_id"] == PUBLISHED)
    assert records.publish_result(unpublished(ledger["rides"][PUBLISHED]), run["run_id"], result) == ledger["rides"][PUBLISHED]


def test_publish_result_refuses_a_failed_result():
    ledger, run = example("ledger.json"), example("run.json")
    failed = next(r for r in run["rides"] if r["ride_id"] == FAILED)
    with pytest.raises(ValueError, match="成功していない"):
        records.publish_result(ledger["rides"][FAILED], run["run_id"], failed)
    ok = next(r for r in run["rides"] if r["ride_id"] == PUBLISHED)
    with pytest.raises(ValueError):  # ほかの走行の結果も入れない
        records.publish_result(ledger["rides"][FAILED], run["run_id"], ok)


def test_record_run_and_point_to_run_skip_failed_rides_the_same_way():
    ledger, run = example("ledger.json"), example("run.json")
    before = copy.deepcopy(ledger)
    for updated in (records.record_run(ledger, run, {}, publish=True, now=records.utc_now()), records.point_to_run(ledger, run, records.utc_now())):
        assert updated["rides"][FAILED]["published_run"] == before["rides"][FAILED]["published_run"]
        assert updated["rides"][FAILED]["kind"] == before["rides"][FAILED]["kind"]
        assert updated["rides"][PUBLISHED]["published_run"] == run["run_id"]
        records.checked_ledger(updated)
    assert ledger == before  # 元は変えない


# ------------------------------------------------------------------ 消した状態
def test_deleted_is_told_by_the_deleted_time():
    ledger = example("ledger.json")
    assert not records.is_deleted(ledger["rides"][PUBLISHED]) and records.is_deleted(ledger["rides"][FAILED])
    assert not records.is_deleted({})
    assert "deleted" not in records.new_entry("ride_20261109_030000", None)


# ------------------------------------------------------------------ 書く前の確かめ
def test_checked_ledger_keeps_a_valid_ledger_and_drops_the_old_deleted_flag():
    ledger = example("ledger.json")
    assert records.checked_ledger(ledger) == ledger
    old = copy.deepcopy(ledger)
    for entry in old["rides"].values():
        entry["deleted"] = records.is_deleted(entry)  # 前の版の台帳
    checked = records.checked_ledger(old)
    assert checked == ledger and "deleted" in old["rides"][PUBLISHED]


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
    with pytest.raises(ValueError, match=message):
        records.checked_ledger(ledger)


# ------------------------------------------------------------------ モデルの記録の分類は設定から決まる
def test_config_kinds_must_be_known():
    cfg = load_config()
    classify.check_config(cfg)
    with pytest.raises(ValueError, match="train_kinds"):
        classify.check_config({**cfg, "classify": {**cfg["classify"], "train_kinds": ["ride", "parking"]}})
    with pytest.raises(ValueError, match="hidden_kinds"):
        classify.check_config({**cfg, "classify": {**cfg["classify"], "hidden_kinds": ["Desk"]}})


def test_reasons_are_kinds_or_the_fixed_reasons():
    cfg = load_config()
    cfg = {**cfg, "classify": {**cfg["classify"], "train_kinds": ["ride"]}}  # 停車も学習に使わない設定
    assert classify.used_for_training("idle", False, cfg) == (False, "idle")
    assert set(classify.REASONS).isdisjoint(classify.KINDS)

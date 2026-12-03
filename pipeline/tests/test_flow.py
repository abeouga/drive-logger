# -*- coding: utf-8 -*-
"""処理の流れ（flow.py）を、記憶の上の置き場所（MemoryStore）で端から端まで確かめる。S3 には繋がない。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from ct125 import lists
from ct125.config import load_config
from ct125.flow import LEDGER, Pipeline, Places, PublishNotAllowedError
from ct125.models import ModelFormatError, ModelLibraryMismatchError, ModelStore
from ct125.storage import Area, MemoryStore
from sd_sessions import put_ride

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts"


def validator(relative: str) -> Draft202012Validator:
    resources = []
    for path in CONTRACTS.glob("*/*.schema.json"):
        schema = json.loads(path.read_text(encoding="utf-8"))
        resources.append((schema["$id"], Resource.from_contents(schema)))
    schema = json.loads((CONTRACTS / relative).read_text(encoding="utf-8"))
    return Draft202012Validator(schema, registry=Registry().with_resources(resources), format_checker=FormatChecker())


class Clock:
    """1 回呼ぶごとに 1 秒進む時計（run_id とモデルの版が重ならないように）。"""

    def __init__(self):
        self.now = datetime(2026, 11, 9, 3, 0, 0, tzinfo=timezone.utc)

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


@pytest.fixture
def cfg():
    config = load_config()
    config["model"] = {**config["model"], "n_estimators": 50}  # テストを速くする
    return config


@pytest.fixture
def stores():
    raw, work, public = MemoryStore(), MemoryStore(), MemoryStore()
    put_ride(raw, "", "ride_20261109_010000", "idle", seed=1)
    put_ride(raw, "", "ride_20261109_011000", "ride", seed=2, memo="# 試走\n家の周り")
    put_ride(raw, "", "ride_20261109_012000", "desk", seed=3)
    return raw, work, public


def lambda_pipeline(cfg, stores, clock):
    raw, work, public = stores
    places = Places(Area(raw, "", "raw"), Area(work, "", "work"), Area(public, "datasets/shared/", "public"))
    return Pipeline(cfg, places, where="lambda", commit="abc1234", log=lambda _: None, clock=clock)


def local_pipeline(cfg, stores, clock):
    raw, work, _ = stores
    places = Places(Area(raw, "", "raw"), Area(work, "", "work"), None)
    return Pipeline(cfg, places, where="local", commit="abc1234", log=lambda _: None, clock=clock)


def read(store: MemoryStore, key: str):
    return json.loads(store.objects[key].decode("utf-8"))


def public_names(public: MemoryStore) -> set[str]:
    return {key.removeprefix("datasets/shared/") for key in public.keys("datasets/shared/")}


class CountingStore(MemoryStore):
    """MemoryStore と同じふるまいで、呼ばれた操作と対象のキーを順に残す（公開で何を読み書きしたかを確かめる）。"""

    def __init__(self, objects=None):
        super().__init__(objects)
        self.calls: list[tuple[str, str]] = []

    def get(self, key):
        self.calls.append(("get", key))
        return super().get(key)

    def put(self, key, data, content_type, if_match=None, if_none_match=False):
        self.calls.append(("put", key))
        super().put(key, data, content_type, if_match, if_none_match)

    def copy_from(self, source, source_key, key):
        self.calls.append(("copy", key))
        super().copy_from(source, source_key, key)

    def delete(self, key):
        self.calls.append(("delete", key))
        super().delete(key)

    def delete_many(self, keys):
        self.calls.append(("delete_many", ",".join(keys)))
        for key in keys:
            super().delete(key)

    def keys(self, prefix):
        self.calls.append(("list", prefix))
        return super().keys(prefix)

    def ops(self, name: str) -> list[str]:
        return [key for op, key in self.calls if op == name]


@pytest.fixture
def counting_stores(stores):
    raw, _, _ = stores
    return raw, CountingStore(), CountingStore()


# ------------------------------------------------------------------ 学習し直し
def test_retrain_trains_only_on_idle_and_ride_and_publishes(cfg, stores):
    raw, work, public = stores
    result = lambda_pipeline(cfg, stores, Clock()).retrain(publish=True)

    assert result["status"] == "succeeded"
    kinds = {ride["ride_id"]: ride["kind"] for ride in result["rides"]}
    assert kinds == {"ride_20261109_010000": "idle", "ride_20261109_011000": "ride", "ride_20261109_012000": "desk"}

    version = result["model_version"]
    record = read(work, f"models/{version}/model.json")
    validator("records/model.schema.json").validate(record)
    assert [item["ride_id"] for item in record["train"]["rides"]] == ["ride_20261109_010000", "ride_20261109_011000"]
    assert record["excluded"] == [{"ride_id": "ride_20261109_012000", "reason": "desk"}]
    assert "## 気づいたこと" in work.objects[f"models/{version}/notes.md"].decode("utf-8")
    assert read(work, "models/current.json") == {"version": version}

    run = read(work, f"runs/{result['run_id']}/run.json")
    validator("records/run.schema.json").validate(run)
    assert run["where"] == "lambda" and run["commit"] == "abc1234" and run["action"] == "retrain"

    ledger = read(work, LEDGER)
    validator("records/ledger.schema.json").validate(ledger)
    assert all(entry["published_run"] == result["run_id"] for entry in ledger["rides"].values())
    assert ledger["rides"]["ride_20261109_010000"]["device_id"] == "d01"

    # 机上の走行は画面に出さない
    rides = read(public, "datasets/shared/rides.json")
    validator("app/rides.schema.json").validate(rides)
    assert [ride["id"] for ride in rides["rides"]] == ["ride_20261109_010000", "ride_20261109_011000"]
    assert rides["rides"][1]["memo"] == "# 試走\n家の周り"
    assert "ride_ride_20261109_012000.json" not in public_names(public)
    assert {"ride_ride_20261109_011000.json", "spec_ride_20261109_011000.png", "spec_ride_20261109_011000.json", "wave_ride_20261109_011000_000.json"} <= public_names(public)
    n_windows = rides["rides"][1]["n_windows"]
    waves = sorted(name for name in public_names(public) if name.startswith("wave_ride_20261109_011000"))
    assert waves == [f"wave_ride_20261109_011000_{k:03d}.json" for k in range((n_windows + 59) // 60)]  # 全部の窓を約 1 分ごとに


def test_retrain_without_usable_rides_fails_and_keeps_the_record(cfg):
    raw, work, public = MemoryStore(), MemoryStore(), MemoryStore()
    put_ride(raw, "", "ride_20261109_012000", "desk")
    with pytest.raises(ValueError, match="学習に使える走行がありません"):
        lambda_pipeline(cfg, (raw, work, public), Clock()).retrain(publish=True)
    runs = [key for key in work.keys("runs/") if key.endswith("run.json")]
    run = read(work, runs[0])
    assert run["status"] == "failed" and "学習に使える走行がありません" in run["error"]
    assert "models/current.json" not in work.objects


# ------------------------------------------------------------------ 新しい走行
def test_new_ride_is_scored_with_the_current_model_and_published(cfg, stores):
    raw, work, public = stores
    clock = Clock()
    trained = lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    put_ride(raw, "", "ride_20261109_020000", "ride_nogps", seed=4)

    result = lambda_pipeline(cfg, stores, clock).process(["ride_20261109_020000"], publish=True)

    assert result["status"] == "succeeded" and result["model_version"] == trained["model_version"]
    assert result["rides"][0]["kind"] == "ride_nogps"
    entry = read(work, LEDGER)["rides"]["ride_20261109_020000"]
    assert entry["kind"] == "ride_nogps" and entry["published_run"] == result["run_id"] and entry["local_session"] == "ride_013"
    assert "ride_20261109_020000" in [ride["id"] for ride in read(public, "datasets/shared/rides.json")["rides"]]
    validator("app/ride.schema.json").validate(read(public, "datasets/shared/ride_ride_20261109_020000.json"))


def test_failed_ride_is_recorded_and_others_are_published(cfg, stores):
    raw, work, public = stores
    clock = Clock()
    lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    put_ride(raw, "", "ride_20261109_030000", "ride", seed=5)
    raw.delete("ride_20261109_030000/gps.csv")
    put_ride(raw, "", "ride_20261109_031000", "idle", seed=6)

    result = lambda_pipeline(cfg, stores, clock).process(["ride_20261109_030000", "ride_20261109_031000"], publish=True)

    assert result["status"] == "failed"
    failed, ok = result["rides"]
    assert failed["status"] == "failed" and "gps.csv" in failed["error"]
    assert ok["status"] == "succeeded"
    run = read(work, f"runs/{result['run_id']}/run.json")
    validator("records/run.schema.json").validate(run)
    ledger = read(work, LEDGER)["rides"]
    assert ledger["ride_20261109_030000"]["published_run"] is None and ledger["ride_20261109_030000"]["runs"] == [result["run_id"]]
    assert ledger["ride_20261109_031000"]["published_run"] == result["run_id"]


# ------------------------------------------------------------------ ローカルの処理と公開
def test_local_run_does_not_change_the_screen_until_published(cfg, stores):
    raw, work, public = stores
    clock = Clock()
    trained = lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    before = dict(public.objects)

    local = local_pipeline(cfg, stores, clock).process(["ride_20261109_011000"], publish=False)

    assert read(work, f"runs/{local['run_id']}/run.json")["where"] == "local"
    assert public.objects == before                                   # 画面は変わらない
    entry = read(work, LEDGER)["rides"]["ride_20261109_011000"]
    assert entry["published_run"] == trained["run_id"] and entry["runs"][0] == local["run_id"]
    with pytest.raises(PublishNotAllowedError):
        local_pipeline(cfg, stores, clock).publish(local["run_id"])

    lambda_pipeline(cfg, stores, clock).publish(local["run_id"])       # Lambda に頼んで公開する
    assert read(work, LEDGER)["rides"]["ride_20261109_011000"]["published_run"] == local["run_id"]
    published = work.objects[f"runs/{local['run_id']}/rides/ride_20261109_011000/app/ride_ride_20261109_011000.json"]
    assert public.objects["datasets/shared/ride_ride_20261109_011000.json"] == published


def test_local_retrain_does_not_switch_the_model(cfg, stores):
    raw, work, public = stores
    clock = Clock()
    trained = lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    local = local_pipeline(cfg, stores, clock).retrain(publish=False)
    assert local["model_version"] != trained["model_version"]
    assert read(work, "models/current.json") == {"version": trained["model_version"]}
    lambda_pipeline(cfg, stores, clock).publish(local["run_id"])
    assert read(work, "models/current.json") == {"version": local["model_version"]}


def test_publishing_an_older_run_rolls_back(cfg, stores):
    raw, work, public = stores
    clock = Clock()
    first = lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    raw.put("ride_20261109_011000/notes.md", "書き直したメモ".encode("utf-8"), "text/markdown")
    second = lambda_pipeline(cfg, stores, clock).process(["ride_20261109_011000"], publish=True)
    memo = lambda: next(r["memo"] for r in read(public, "datasets/shared/rides.json")["rides"] if r["id"] == "ride_20261109_011000")
    assert memo() == "書き直したメモ"
    assert read(work, LEDGER)["rides"]["ride_20261109_011000"]["runs"] == [second["run_id"], first["run_id"]]

    lambda_pipeline(cfg, stores, clock).publish(first["run_id"])        # 前の結果に戻す
    assert memo() == "# 試走\n家の周り"


def test_republishing_removes_wave_files_that_are_no_longer_made(cfg, stores):
    raw, work, public = stores
    clock = Clock()
    lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    public.put("datasets/shared/wave_ride_20261109_011000.json", b"{}", "application/json")      # 1 走行 1 つだった頃の形
    public.put("datasets/shared/wave_ride_20261109_011000_999.json", b"{}", "application/json")  # 今は作られない分
    public.put("datasets/shared/wave_ride_20261109_0110001_000.json", b"{}", "application/json") # 名前の似た別の走行は消さない
    lambda_pipeline(cfg, stores, clock).process(["ride_20261109_011000"], publish=True)
    names = public_names(public)
    assert "wave_ride_20261109_011000.json" not in names
    assert "wave_ride_20261109_011000_999.json" not in names
    assert "wave_ride_20261109_011000_000.json" in names
    assert "wave_ride_20261109_0110001_000.json" in names


def test_deleted_ride_is_hidden_and_not_trained(cfg, stores):
    raw, work, public = stores
    clock = Clock()
    lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    ledger = read(work, LEDGER)
    ledger["rides"]["ride_20261109_010000"].update(deleted_at="2026-11-09T05:00:00Z", deleted_by="admin")  # データ API が台帳を書き換えたことにする
    work.put(LEDGER, json.dumps(ledger).encode("utf-8"), "application/json")

    lambda_pipeline(cfg, stores, clock).publish()
    assert [ride["id"] for ride in read(public, "datasets/shared/rides.json")["rides"]] == ["ride_20261109_011000"]
    assert not any("ride_20261109_010000" in name for name in public_names(public))
    assert raw.get("ride_20261109_010000/accel.csv") is not None          # 生データは残す

    result = lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    record = read(work, f"models/{result['model_version']}/model.json")
    assert {"ride_id": "ride_20261109_010000", "reason": "deleted"} in record["excluded"]


def test_old_deleted_flag_is_dropped_when_the_ledger_is_written(cfg, stores):
    raw, work, public = stores
    clock = Clock()
    first = lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    ledger = read(work, LEDGER)
    for entry in ledger["rides"].values():
        entry["deleted"] = False                                            # 前の版の台帳（消したかどうかの項目がある）
    ledger["rides"]["ride_20261109_010000"].update(deleted=True, deleted_at="2026-11-09T05:00:00Z", deleted_by="admin")
    work.put(LEDGER, json.dumps(ledger).encode("utf-8"), "application/json")

    lambda_pipeline(cfg, stores, clock).publish(first["run_id"])
    ledger = read(work, LEDGER)
    validator("records/ledger.schema.json").validate(ledger)
    assert not any("deleted" in entry for entry in ledger["rides"].values())
    assert ledger["rides"]["ride_20261109_010000"]["deleted_by"] == "admin"
    assert [ride["id"] for ride in read(public, "datasets/shared/rides.json")["rides"]] == ["ride_20261109_011000"]


def test_ledger_breaking_the_constraints_is_not_written(cfg, stores):
    raw, work, public = stores
    clock = Clock()
    first = lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    ledger = read(work, LEDGER)
    ledger["rides"]["ride_20261109_010000"]["deleted_at"] = "2026-11-09T05:00:00Z"   # 消した人が無い
    work.put(LEDGER, json.dumps(ledger).encode("utf-8"), "application/json")
    with pytest.raises(ValueError, match="消した日時と消した人"):
        lambda_pipeline(cfg, stores, clock).publish(first["run_id"])
    assert read(work, LEDGER) == ledger


def test_training_kinds_come_from_the_config(cfg, stores):
    raw, work, public = stores
    cfg = {**cfg, "classify": {**cfg["classify"], "train_kinds": ["ride"]}}  # 停車は学習に使わない設定
    result = lambda_pipeline(cfg, stores, Clock()).retrain(publish=True)
    record = read(work, f"models/{result['model_version']}/model.json")
    validator("records/model.schema.json").validate(record)
    assert [(item["ride_id"], item["kind"]) for item in record["train"]["rides"]] == [("ride_20261109_011000", "ride")]
    assert {"ride_id": "ride_20261109_010000", "reason": "idle"} in record["excluded"]
    assert "停車" in work.objects[f"models/{result['model_version']}/notes.md"].decode("utf-8")


def test_pipeline_refuses_unknown_kinds_in_the_config(cfg, stores):
    cfg = {**cfg, "classify": {**cfg["classify"], "train_kinds": ["idle", "rides"]}}
    with pytest.raises(ValueError, match="知らない分類"):
        lambda_pipeline(cfg, stores, Clock())


# ------------------------------------------------------------------ 公開：変わった走行の分だけを読み書きする（#152）
def summary_reads(work: CountingStore) -> list[str]:
    return [key for key in work.ops("get") if key.endswith("/summary.json")]


def test_publishing_again_without_changes_touches_no_ride_files(cfg, counting_stores):
    raw, work, public = counting_stores
    clock = Clock()
    lambda_pipeline(cfg, counting_stores, clock).retrain(publish=True)
    shown = read(public, "datasets/shared/rides.json")["rides"]
    files = dict(public.objects)
    work.calls.clear()
    public.calls.clear()

    result = lambda_pipeline(cfg, counting_stores, clock).publish()

    assert result == {"n_rides": 2, "copied": [], "removed": []}
    assert summary_reads(work) == []                                   # 要約は前回の公開で残したものを使う
    assert public.calls == [("put", "datasets/shared/rides.json")]       # 一覧も取らず、走行のファイルに触らない
    assert read(public, "datasets/shared/rides.json")["rides"] == shown
    assert {k: v for k, v in public.objects.items() if not k.endswith("rides.json")} == {k: v for k, v in files.items() if not k.endswith("rides.json")}


def test_replacing_one_ride_copies_only_its_files_inside_storage(cfg, counting_stores):
    raw, work, public = counting_stores
    clock = Clock()
    first = lambda_pipeline(cfg, counting_stores, clock).retrain(publish=True)
    raw.put("ride_20261109_011000/notes.md", "書き直したメモ".encode("utf-8"), "text/markdown")
    lambda_pipeline(cfg, counting_stores, clock).process(["ride_20261109_011000"], publish=True)
    public.put("datasets/shared/wave_ride_20261109_011000_999.json", b"{}", "application/json")  # 前の結果にしか無い分
    work.calls.clear()
    public.calls.clear()

    result = lambda_pipeline(cfg, counting_stores, clock).publish(first["run_id"])   # 1 走行だけ前の結果に戻る

    assert result["copied"] == ["ride_20261109_011000"] and result["removed"] == []
    # 公開中の結果が変わった 1 走行の要約だけを読む（台帳を書いた後の走行の一覧の配列のファイル（#151）と、公開で 1 回ずつ）
    assert summary_reads(work) == [f"runs/{first['run_id']}/rides/ride_20261109_011000/summary.json"] * 2
    app = f"runs/{first['run_id']}/rides/ride_20261109_011000/app/"
    expected = sorted("datasets/shared/" + key.removeprefix(app) for key in work.objects if key.startswith(app))
    assert sorted(public.ops("copy")) == expected                      # 中身を読まずにコピーする
    assert all(public.objects[key] == work.objects[app + key.removeprefix("datasets/shared/")] for key in expected)
    assert public.ops("put") == ["datasets/shared/rides.json"]
    assert public.ops("delete_many") == ["datasets/shared/wave_ride_20261109_011000_999.json"]  # 消すのは 1 回にまとめる
    assert public.ops("delete") == []
    assert not any("/app/" in key for key in work.ops("get"))              # 画面用のファイルの中身は読まない


def test_removing_rides_deletes_their_files_at_once(cfg, counting_stores):
    raw, work, public = counting_stores
    clock = Clock()
    lambda_pipeline(cfg, counting_stores, clock).retrain(publish=True)
    ledger = read(work, LEDGER)
    for ride_id in ("ride_20261109_010000", "ride_20261109_011000"):
        ledger["rides"][ride_id].update(deleted_at="2026-11-09T05:00:00Z", deleted_by="admin")
    work.put(LEDGER, json.dumps(ledger).encode("utf-8"), "application/json")
    public.calls.clear()

    result = lambda_pipeline(cfg, counting_stores, clock).publish()

    assert result["removed"] == ["ride_20261109_010000", "ride_20261109_011000"]
    assert public_names(public) == {"rides.json"}
    assert len(public.ops("delete_many")) == 1 and public.ops("delete") == [] and public.ops("copy") == []


def test_published_record_without_summaries_is_read_once_then_reused(cfg, counting_stores):
    raw, work, public = counting_stores
    clock = Clock()
    lambda_pipeline(cfg, counting_stores, clock).retrain(publish=True)
    old = read(work, "ledger/published.json")
    del old["summaries"]                                                 # 要約を残す前の形
    work.put("ledger/published.json", json.dumps(old).encode("utf-8"), "application/json")
    work.calls.clear()
    public.calls.clear()

    lambda_pipeline(cfg, counting_stores, clock).publish()
    assert len(summary_reads(work)) == 2 and public.ops("copy") == []    # 要約だけ読み、ファイルはコピーし直さない
    work.calls.clear()
    lambda_pipeline(cfg, counting_stores, clock).publish()
    assert summary_reads(work) == []


# ------------------------------------------------------------------ 一覧の配列のファイル（#151）
def ride_rows(work: MemoryStore) -> dict[str, dict]:
    return {row["id"]: row for row in read(work, lists.RIDE_LIST)["rides"]}


def test_list_files_follow_the_ledger_runs_and_models(cfg, stores):
    raw, work, public = stores
    clock = Clock()
    first = lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    put_ride(raw, "", "ride_20261109_020000", "ride_nogps", seed=4)
    second = lambda_pipeline(cfg, stores, clock).process(["ride_20261109_020000"], publish=True)

    for name, schema in ((lists.RIDE_LIST, "ride_list"), (lists.RUN_LIST, "run_list"), (lists.MODEL_LIST, "model_list")):
        validator(f"records/{schema}.schema.json").validate(read(work, name))
    ledger = read(work, LEDGER)
    rows = ride_rows(work)
    assert list(rows) == sorted(ledger["rides"])   # 机上の走行も入れる（データ API が admin の一覧で使う）
    for ride_id, entry in ledger["rides"].items():
        summary = read(work, f"runs/{entry['published_run']}/rides/{ride_id}/summary.json")
        assert rows[ride_id]["published_run"] == entry["published_run"] and rows[ride_id]["kind"] == entry["kind"]
        assert rows[ride_id]["summary"] == {**summary, "name": entry["name"]}
    assert [row["run_id"] for row in read(work, lists.RUN_LIST)["runs"]] == [first["run_id"], second["run_id"]]
    assert [(row["version"], row["has_record"]) for row in read(work, lists.MODEL_LIST)["models"]] == [(first["model_version"], True)]

    lambda_pipeline(cfg, stores, clock).publish(first["run_id"])   # 公開中の結果を前の処理に戻す
    rows = ride_rows(work)
    assert rows["ride_20261109_020000"]["published_run"] == second["run_id"]   # 前の処理に無い走行はそのまま
    assert all(row["published_run"] == first["run_id"] for ride_id, row in rows.items() if ride_id != "ride_20261109_020000")


def test_list_files_are_rewritten_from_the_ledger_and_records(cfg, stores):
    raw, work, public = stores
    clock = Clock()
    lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    written = {name: read(work, name) for name in (lists.RIDE_LIST, lists.RUN_LIST, lists.MODEL_LIST)}
    for name in written:
        work.delete(name)
    work.put("models/20261106/baseline.json", b"{}", "application/json")   # model.json の無い古い形の版

    counts = local_pipeline(cfg, stores, clock).rebuild_lists()

    assert counts == {lists.RIDE_LIST: 3, lists.RUN_LIST: 1, lists.MODEL_LIST: 2}
    assert read(work, lists.RIDE_LIST)["rides"] == written[lists.RIDE_LIST]["rides"]
    assert read(work, lists.RUN_LIST)["runs"] == written[lists.RUN_LIST]["runs"]
    assert read(work, lists.MODEL_LIST)["models"] == written[lists.MODEL_LIST]["models"] + [
        {"version": "20261106", "created_at": None, "where": None, "commit": None, "n_rides": None, "n_windows": None, "has_record": False}
    ]


def test_failing_to_write_a_list_file_does_not_stop_the_run(cfg, stores, monkeypatch):
    raw, work, public = stores
    original = Area.write_json

    def write_json(self, relative, document):
        if relative in (lists.RIDE_LIST, lists.RUN_LIST, lists.MODEL_LIST):
            raise PermissionError("AccessDenied")
        original(self, relative, document)

    monkeypatch.setattr(Area, "write_json", write_json)
    logs = []
    places = Places(Area(raw, "", "raw"), Area(work, "", "work"), Area(public, "datasets/shared/", "public"))
    result = Pipeline(cfg, places, where="lambda", commit="abc1234", log=logs.append, clock=Clock()).retrain(publish=True)

    assert result["status"] == "succeeded" and result["published"]["n_rides"] == 2   # 台帳・記録・公開はいつもどおり
    assert not any(name in work.objects for name in (lists.RIDE_LIST, lists.RUN_LIST, lists.MODEL_LIST))
    assert any(f"{lists.RIDE_LIST} を書き直せませんでした" in line for line in logs)


# ------------------------------------------------------------------ モデルの版
def test_model_trained_with_other_library_versions_is_refused(cfg, stores):
    raw, work, public = stores
    result = lambda_pipeline(cfg, stores, Clock()).retrain(publish=True)
    key = f"models/{result['model_version']}/model.json"
    record = read(work, key)
    record["libraries"]["scikit-learn"] = "0.0.1"
    work.put(key, json.dumps(record).encode("utf-8"), "application/json")
    with pytest.raises(ModelLibraryMismatchError, match="scikit-learn"):
        ModelStore(Area(work, "", "work")).load_current()


def test_model_is_saved_with_skops_and_scores_the_same_after_loading(cfg, stores):
    raw, work, public = stores
    result = lambda_pipeline(cfg, stores, Clock()).retrain(publish=True)
    version = result["model_version"]
    names = {key.rsplit("/", 1)[1] for key in work.objects if key.startswith(f"models/{version}/")}
    assert names == {"baseline.json", "isolation_forest.skops", "model.json", "notes.md"}
    assert "skops" in read(work, f"models/{version}/model.json")["libraries"]

    from ct125 import model
    loaded = ModelStore(Area(work, "", "work")).load(version)
    df = pd.DataFrame({c: np.linspace(-1, 1, 20) for c in model.IF_FEATURES})
    forest = model.load_forest(work.objects[f"models/{version}/isolation_forest.skops"])
    pd.testing.assert_frame_equal(model.apply_isolation_forest(df, loaded.forest), model.apply_isolation_forest(df, forest))


def test_old_model_saved_only_as_pickle_is_refused(cfg, stores):
    raw, work, public = stores
    result = lambda_pipeline(cfg, stores, Clock()).retrain(publish=True)
    version = result["model_version"]
    del work.objects[f"models/{version}/isolation_forest.skops"]
    work.put(f"models/{version}/isolation_forest.pkl", b"old pickle (not read)", "application/octet-stream")
    with pytest.raises(ModelFormatError, match="retrain"):
        ModelStore(Area(work, "", "work")).load_current()


# ------------------------------------------------------------------ モデルの切り替え
def test_use_model_rescores_every_ride_with_the_chosen_version(cfg, stores):
    raw, work, public = stores
    clock = Clock()
    first = lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    second = lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    raw.put("_uploads/abc.json", b"{}", "application/json")              # 走行でないフォルダーは数えない
    assert read(work, "models/current.json") == {"version": second["model_version"]}

    result = lambda_pipeline(cfg, stores, clock).use_model(first["model_version"])

    assert read(work, "models/current.json") == {"version": first["model_version"]}
    assert result["action"] == "process" and result["model_version"] == first["model_version"]
    assert sorted(r["ride_id"] for r in result["rides"]) == ["ride_20261109_010000", "ride_20261109_011000", "ride_20261109_012000"]
    assert all(entry["published_run"] == result["run_id"] for entry in read(work, LEDGER)["rides"].values())
    with pytest.raises(PublishNotAllowedError):
        local_pipeline(cfg, stores, clock).use_model(first["model_version"])


# ------------------------------------------------------------------ 走行の名前（#96）
NAMED = {  # 3 本とも 2026-11-02 14:00（日本時間）に走り始めた走行（sd_sessions の GPS の時刻）。同じ時刻なので走行 ID の順
    "ride_20261109_010000": "2026/11/02の走行",
    "ride_20261109_011000": "2026/11/02の走行(1)",
    "ride_20261109_012000": "2026/11/02の走行(2)",
}


def ledger_names(work: MemoryStore) -> dict[str, str]:
    return {ride_id: entry["name"] for ride_id, entry in read(work, LEDGER)["rides"].items()}


def test_rides_are_named_once_and_the_names_go_to_the_screen(cfg, stores):
    raw, work, public = stores
    clock = Clock()
    lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    assert ledger_names(work) == NAMED
    rides = read(public, "datasets/shared/rides.json")
    assert [(ride["id"], ride["name"]) for ride in rides["rides"]] == [("ride_20261109_010000", "2026/11/02の走行"), ("ride_20261109_011000", "2026/11/02の走行(1)")]

    # 後から届いた走行（同じ 11/02 に走った）は続きの番号。処理し直し・学習し直し・モデルの切り替えでも、どの名前も変わらない
    put_ride(raw, "", "ride_20261110_090000", "ride", seed=5)
    pipeline = lambda_pipeline(cfg, stores, clock)
    pipeline.process(["ride_20261110_090000"], publish=True)
    assert ledger_names(work) == {**NAMED, "ride_20261110_090000": "2026/11/02の走行(3)"}
    pipeline.process(pipeline.ride_ids(), publish=True)
    version = pipeline.retrain(publish=True)["model_version"]
    pipeline.use_model(version)
    validator("records/ledger.schema.json").validate(read(work, LEDGER))
    assert ledger_names(work) == {**NAMED, "ride_20261110_090000": "2026/11/02の走行(3)"}
    assert read(public, "datasets/shared/rides.json")["rides"][-1]["name"] == "2026/11/02の走行(3)"


def test_publish_names_rides_in_a_ledger_made_before_names(cfg, stores):
    raw, work, public = stores
    clock = Clock()
    lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    ledger = read(work, LEDGER)
    for entry in ledger["rides"].values():  # 名前を足す前の台帳（本番の今の走行）にする
        del entry["name"]
    work.put(LEDGER, json.dumps(ledger).encode("utf-8"), "application/json")

    lambda_pipeline(cfg, stores, clock).publish()

    validator("records/ledger.schema.json").validate(read(work, LEDGER))
    assert ledger_names(work) == NAMED
    rides = read(public, "datasets/shared/rides.json")
    validator("app/rides.schema.json").validate(rides)
    assert [ride["name"] for ride in rides["rides"]] == ["2026/11/02の走行", "2026/11/02の走行(1)"]


# ------------------------------------------------------------------ 速度を足した Isolation Forest（#81）
def test_retrain_saves_the_forest_threshold_in_model_json(cfg, stores):
    raw, work, public = stores
    result = lambda_pipeline(cfg, stores, Clock()).retrain(publish=True)
    record = read(work, f"models/{result['model_version']}/model.json")
    validator("records/model.schema.json").validate(record)
    forest = record["forest"]
    assert "speed_kmh" in forest["features"] and forest["quantile"] == cfg["model"]["anomaly_quantile"]
    assert isinstance(forest["threshold"], float) and forest["n_train"] > 0
    assert "n_anomaly_sif" in record["summary"]
    assert ModelStore(Area(work, "", "work")).load_current().forest_info == forest


def test_anomaly_method_is_switched_by_config(cfg, stores):
    raw, work, public = stores
    clock = Clock()
    lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    ride = read(public, "datasets/shared/ride_ride_20261109_011000.json")
    assert ride["anomaly"]["method"] == "speed_baseline" and ride["anomaly"]["threshold"] == cfg["model"]["z_threshold"]

    switched = {**cfg, "model": {**cfg["model"], "anomaly_method": "speed_iforest"}}
    result = lambda_pipeline(switched, stores, clock).process(["ride_20261109_011000"], publish=True)
    assert result["status"] == "succeeded"
    ride = read(public, "datasets/shared/ride_ride_20261109_011000.json")
    validator("app/ride.schema.json").validate(ride)
    threshold = read(work, f"models/{result['model_version']}/model.json")["forest"]["threshold"]
    assert ride["anomaly"] == {"method": "speed_iforest", "threshold": round(threshold, 4), "model_version": result["model_version"]}
    rides = read(public, "datasets/shared/rides.json")
    validator("app/rides.schema.json").validate(rides)
    assert {r["id"]: r["anomaly_method"] for r in rides["rides"]}["ride_20261109_011000"] == "speed_iforest"


def test_speed_iforest_with_a_model_without_threshold_fails(cfg, stores):
    """速度を足す前の版（model.json に forest が無い）で speed_iforest を選ぶと、走行の処理を失敗として残す。"""
    raw, work, public = stores
    clock = Clock()
    trained = lambda_pipeline(cfg, stores, clock).retrain(publish=True)
    key = f"models/{trained['model_version']}/model.json"
    record = read(work, key)
    del record["forest"]
    work.put(key, json.dumps(record).encode("utf-8"), "application/json")
    from ct125 import model
    windows = pd.DataFrame({c: np.linspace(-1, 1, 50) for c in model.VIBRATION_FEATURES})
    legacy = model.fit_isolation_forest(windows, n_estimators=5, features=model.VIBRATION_FEATURES)  # 振動の特徴量だけの版
    work.put(f"models/{trained['model_version']}/isolation_forest.skops", model.dump_forest(legacy), "application/octet-stream")
    switched = {**cfg, "model": {**cfg["model"], "anomaly_method": "speed_iforest"}}
    result = lambda_pipeline(switched, stores, clock).process(["ride_20261109_011000"], publish=False)
    assert "学習し直して" in result["rides"][0]["error"]


def test_evaluate_reads_only_and_holds_out_each_training_ride(cfg, stores):
    raw, work, public = stores
    before = (dict(raw.objects), dict(work.objects), dict(public.objects))
    result = local_pipeline(cfg, stores, Clock()).evaluate(top_n=3)
    assert result.rides["ride_id"].tolist() == ["ride_20261109_010000", "ride_20261109_011000"]  # 机上は使わない
    assert (dict(raw.objects), dict(work.objects), dict(public.objects)) == before                # どこにも書かない

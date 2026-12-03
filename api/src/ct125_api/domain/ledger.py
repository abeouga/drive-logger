"""走行の台帳（作業用のバケットの ledger/rides.json）を書き換える決まり。ファイルは読み書きしない。

形は contracts/records/ledger.schema.json。台帳を書くのは処理（pipeline）とこのデータ API だけ。
「消す」は画面と学習から外すだけで、生データと処理の結果は残す（docs/data_flow_design.md 7.）。
「完全に削除」（#82）は、ゴミ箱に入っている走行の 1 件を台帳から除く（ファイルを消すのはサービス）。
項目どうしの制約は、書く前に checked_ledger で確かめる（スキーマは形だけを決める。#150）。
"""

import copy
import re
from datetime import datetime, timezone

from .exceptions import (
    InvalidRequestError,
    LedgerConstraintError,
    RideNotFoundError,
    RideNotInTrashError,
    RunNotFoundError,
    RunNotPublishableError,
)

# contracts/common.json・contracts/records/ と同じ（tests/test_contracts.py で突き合わせる）
RIDE_ID_PATTERN = re.compile(r"ride_([0-9]{8}_[0-9]{6}(_[0-9]{1,2})?|[0-9]{3})")
RUN_ID_PATTERN = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}")
MODEL_VERSION_PATTERN = re.compile(r"[0-9]{8}(-[0-9]{6})?")
HIDDEN_KINDS = ("desk",)  # 画面に出さない分類（机上の試験）
ADMIN_GROUP = "admin"


def check_ride_id(ride_id: str) -> str:
    if not RIDE_ID_PATTERN.fullmatch(ride_id):
        raise InvalidRequestError(f"走行 ID の形が違います：{ride_id}")
    return ride_id


def check_run_id(run_id: str) -> str:
    if not RUN_ID_PATTERN.fullmatch(run_id or ""):
        raise InvalidRequestError(f"処理の ID の形が違います：{run_id}")
    return run_id


def check_model_version(version: str) -> str:
    if not MODEL_VERSION_PATTERN.fullmatch(version or ""):
        raise InvalidRequestError(f"モデルの版の形が違います：{version}")
    return version


def is_deleted(entry: dict) -> bool:
    """画面で消したか（消した日時があれば消した）。pipeline の records.is_deleted と同じ。"""
    return entry.get("deleted_at") is not None


def shown_on_screen(entry: dict) -> bool:
    """画面に出すか（消していない・机上でない・公開中の結果がある）。pipeline の公開の決まりと同じ。"""
    return not is_deleted(entry) and entry["kind"] is not None and entry["kind"] not in HIDDEN_KINDS and entry["published_run"] is not None


def entry_of(ledger: dict, ride_id: str) -> dict:
    entry = ledger["rides"].get(ride_id)
    if entry is None:
        raise RideNotFoundError(f"{ride_id} は台帳にありません")
    return entry


def mark_deleted(ledger: dict, ride_id: str, username: str, now: datetime) -> dict:
    """消した印を付けた新しい台帳（元は変えない）。もう消してあれば、そのまま。"""
    updated = copy.deepcopy(ledger)
    entry = entry_of(updated, ride_id)
    if not is_deleted(entry):
        entry.update(deleted_at=iso(now), deleted_by=username)
    updated["updated_at"] = iso(now)
    return updated


def restore(ledger: dict, ride_id: str, now: datetime) -> dict:
    updated = copy.deepcopy(ledger)
    entry_of(updated, ride_id).update(deleted_at=None, deleted_by=None)
    updated["updated_at"] = iso(now)
    return updated


def remove(ledger: dict, ride_id: str, now: datetime) -> tuple[dict, dict]:
    """ゴミ箱に入っている走行の 1 件を除いた新しい台帳と、除いた 1 件（元は変えない）。ゴミ箱に無ければ断る。"""
    updated = copy.deepcopy(ledger)
    entry = entry_of(updated, ride_id)
    if not is_deleted(entry):
        raise RideNotInTrashError(f"{ride_id} はゴミ箱に入っていません。完全に削除する前に、ゴミ箱へ移してください")
    del updated["rides"][ride_id]
    updated["updated_at"] = iso(now)
    return updated, entry


def point_to_run(ledger: dict, ride_id: str, run: dict | None, now: datetime) -> dict:
    """この走行の「公開中の結果」を run にした新しい台帳。run はその処理の run.json。"""
    updated = copy.deepcopy(ledger)
    entry = entry_of(updated, ride_id)
    if run is None or run["run_id"] not in entry["runs"]:
        raise RunNotFoundError(f"{ride_id} の処理の記録に {run['run_id'] if run else '指定の処理'} はありません")
    result = next((r for r in run["rides"] if r["ride_id"] == ride_id), None)
    if result is None or result["status"] != "succeeded":
        raise RunNotPublishableError(f"処理 {run['run_id']} では {ride_id} が失敗しているので、公開できません")
    updated["rides"][ride_id] = publish_result(entry, run["run_id"], result)
    updated["updated_at"] = iso(now)
    return updated


def publish_result(entry: dict, run_id: str, result: dict) -> dict:
    """台帳の 1 件の「公開中の結果」を、処理 run_id の走行の結果 result にした 1 件（元は変えない）。

    台帳の分類と理由の数値は公開中の結果の写しで、データ API が写すのはここだけ。成功した結果でなければ断る。
    pipeline の records.publish_result と同じ項目を写す（どちらも contracts/examples/records/ で確かめる）。
    """
    if result["ride_id"] != entry["ride_id"]:
        raise RunNotPublishableError(f"処理 {run_id} の {result['ride_id']} の結果は、{entry['ride_id']} の公開中の結果にできません")
    if result["status"] != "succeeded":
        raise RunNotPublishableError(f"処理 {run_id} の {entry['ride_id']} は成功していないので、公開中の結果にできません")
    runs = entry["runs"] if run_id in entry["runs"] else [run_id, *entry["runs"]]
    return {**entry, "kind": result["kind"], "kind_metrics": result["kind_metrics"], "published_run": run_id, "runs": runs}


LEGACY_ENTRY_KEYS = ("deleted",)  # 前の版の台帳にある項目（消したかどうか。今は消した日時で表す）。台帳を書くときに落とす


def checked_ledger(ledger: dict) -> dict:
    """書く前の台帳。1 件ごとの制約を確かめ（破っていれば LedgerConstraintError）、前の版の項目を落とす（元は変えない）。

    制約は pipeline の records.checked_ledger と同じ：消した日時と消した人はそろって入るかそろって空。
    分類と理由の数値は、公開中の結果があるときだけ入る。公開中の結果は、その走行を処理した処理の 1 つ。
    """
    rides = {}
    for ride_id, entry in ledger["rides"].items():
        entry = {key: value for key, value in entry.items() if key not in LEGACY_ENTRY_KEYS}
        if entry["ride_id"] != ride_id:
            raise LedgerConstraintError(f"台帳の {ride_id} の ride_id が {entry['ride_id']} になっています")
        if (entry["deleted_at"] is None) != (entry["deleted_by"] is None):
            raise LedgerConstraintError(f"台帳の {ride_id} は、消した日時と消した人の片方だけが入っています")
        published = entry["published_run"] is not None
        if published != (entry["kind"] is not None) or published != (entry["kind_metrics"] is not None):
            raise LedgerConstraintError(f"台帳の {ride_id} は、公開中の結果と分類の片方だけが入っています")
        if published and entry["published_run"] not in entry["runs"]:
            raise LedgerConstraintError(f"台帳の {ride_id} の公開中の結果 {entry['published_run']} が、処理した処理の一覧にありません")
        rides[ride_id] = entry
    return {**ledger, "rides": rides}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

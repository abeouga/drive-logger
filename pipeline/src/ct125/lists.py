# -*- coding: utf-8 -*-
"""一覧の配列のファイル（#151）を組み立てる。ファイルは読み書きしない（書くのは flow.py）。

データ API の 3 つの一覧が、件数によらず数回の読み込みで返せるように、返す配列を先に作って作業用の場所に置く。

ledger/ride_list.json   走行の一覧（GET /api/rides の配列。消した走行・机上の走行も入れる）。台帳を書いたときに書き直す
runs/run_list.json      処理の記録の一覧（run.json から一覧に要る項目だけ）。run.json を書いたときに書き直す
models/model_list.json  モデルの一覧（GET /api/models の配列）。モデルの新しい版を置いたときに書き直す

どれも台帳と記録から作り直せる写し。データ API は、無い・古い行だけを台帳と記録から読み足す。
要約（summary.json）・run.json・model.json は処理の ID・版ごとに別のファイルなので、前のファイルにある行はそのまま使い、
新しく増えた分だけを読む。形は contracts/records/ride_list・run_list・model_list.schema.json。
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime

from .records import is_deleted, iso

RIDE_LIST = "ledger/ride_list.json"
RUN_LIST = "runs/run_list.json"
MODEL_LIST = "models/model_list.json"
RIDE_LIST_SCHEMA = "ride_list/1"
RUN_LIST_SCHEMA = "run_list/1"
MODEL_LIST_SCHEMA = "model_list/1"

ReadSummary = Callable[[str, str], dict | None]   # (run_id, ride_id) → summary.json の中身
ReadRecord = Callable[[str], dict | None]         # 処理の ID・モデルの版 → run.json・model.json の中身


def ride_list(ledger: dict, previous: dict | None, read_summary: ReadSummary, now: datetime) -> dict:
    """台帳の全走行の行。要約は、前のファイルで公開中の結果が同じ行から使い、変わった行だけ読む。"""
    known = {row["id"]: row for row in (previous or {}).get("rides", [])}
    rows = []
    for ride_id, entry in sorted(ledger["rides"].items()):
        run_id = entry["published_run"]
        old = known.get(ride_id)
        if run_id is None:
            summary = None
        elif old is not None and old["published_run"] == run_id and old["summary"] is not None:
            summary = old["summary"]
        else:
            summary = read_summary(run_id, ride_id)
        rows.append(ride_row(ride_id, entry, summary))
    return {"schema": RIDE_LIST_SCHEMA, "updated_at": iso(now), "rides": rows}


def ride_row(ride_id: str, entry: dict, summary: dict | None) -> dict:
    """GET /api/rides の 1 件。要約（summary.json）は名前を持たないので、公開用の rides.json と同じく台帳の名前を足す。"""
    name = entry.get("name")
    return {
        "id": ride_id,
        "name": name,
        "original_name": entry["original_name"],
        "kind": entry["kind"],
        "deleted": is_deleted(entry),
        "deleted_at": entry["deleted_at"],
        "published_run": entry["published_run"],
        "summary": {**summary, "name": name or ride_id} if summary is not None else None,
    }


def run_list(previous: dict | None, run_ids: Iterable[str], read_run: ReadRecord, now: datetime, saved: dict | None = None) -> dict:
    """処理の記録の一覧（処理の ID の順）。saved は今書いた run.json（書き直したときも、前の行ではなくこちらを使う）。"""
    known = {row["run_id"]: row for row in (previous or {}).get("runs", [])}
    if saved is not None:
        known[saved["run_id"]] = run_row(saved)
    rows = []
    for run_id in sorted(set(run_ids) | set(known)):
        row = known.get(run_id)
        if row is None:
            run = read_run(run_id)
            if run is None:  # まだ終わっていない処理（run.json は終わったときに書く）
                continue
            row = run_row(run)
        rows.append(row)
    return {"schema": RUN_LIST_SCHEMA, "updated_at": iso(now), "runs": rows}


def run_row(run: dict) -> dict:
    """run.json から、処理の記録の一覧（GET /api/rides/{ride_id}/runs）に要る項目だけを抜いたもの。"""
    return {
        "run_id": run["run_id"],
        "action": run["action"],
        "started_at": run["started_at"],
        "finished_at": run["finished_at"],
        "where": run["where"],
        "commit": run["commit"],
        "model_version": run["model_version"],
        "status": run["status"],
        "error": run["error"],
        "rides": [{"ride_id": r["ride_id"], "status": r["status"], "error": r.get("error")} for r in run["rides"]],
    }


def model_list(previous: dict | None, versions: Iterable[str], read_model: ReadRecord, now: datetime) -> dict:
    """モデルの一覧（新しい版から）。前のファイルにある版はそのまま使い、無い版だけ model.json を読む。"""
    known = {row["version"]: row for row in (previous or {}).get("models", [])}
    rows = [known.get(version) or model_row(version, read_model(version)) for version in sorted(set(versions), reverse=True)]
    return {"schema": MODEL_LIST_SCHEMA, "updated_at": iso(now), "models": rows}


def model_row(version: str, record: dict | None) -> dict:
    """GET /api/models の 1 件。model.json の無い古い形の版は、項目を null にする。"""
    return {
        "version": version,
        "created_at": record["created_at"] if record else None,
        "where": record["where"] if record else None,
        "commit": record["commit"] if record else None,
        "n_rides": len(record["train"]["rides"]) if record else None,
        "n_windows": record["train"]["n_windows"] if record else None,
        "has_record": record is not None,
    }

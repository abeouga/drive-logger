"""一覧の配列のファイル（#151）から一覧を組み立てる決まり。ファイルは読み書きしない。

データ API の 3 つの一覧は、返す配列を先に作って作業用のバケットに置いたファイルを読む（台帳を書いた処理と処理の Lambda が書き直す）：
  ledger/ride_list.json   走行の一覧（GET /api/rides の配列。消した走行・机上の走行も入る）
  runs/run_list.json      処理の記録の一覧（run.json から一覧に要る項目だけ）
  models/model_list.json  モデルの一覧（GET /api/models の配列）

どれも台帳と記録から作り直せる写しなので、書き直しが遅れても答えがずれないようにする：
台帳の項目（名前・消したか・分類）は読んだ台帳から取り、ファイルからは処理の ID・版ごとに変わらないもの
（要約・run.json・model.json の中身）だけを使う。ファイルに無い行だけを、要約・記録から 1 件ずつ読み足す。
組み立て方は pipeline の lists.py と同じ。形は contracts/records/ride_list・run_list・model_list.schema.json。
"""

from collections.abc import Callable, Iterable
from datetime import datetime

from .ledger import is_deleted, iso

RIDE_LIST_SCHEMA = "ride_list/1"


def ride_rows(ledger: dict, ride_list: dict | None, read_summary: Callable[[str, str], dict | None]) -> list[dict]:
    """台帳の全走行の行（走行 ID の順）。要約は、ファイルで公開中の結果が同じ行から使い、無い行だけ read_summary で読む。"""
    known = {row["id"]: row for row in (ride_list or {}).get("rides", [])}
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
    return rows


def ride_row(ride_id: str, entry: dict, summary: dict | None) -> dict:
    """GET /api/rides の 1 件。要約（summary.json）は名前を持たないので、公開用の rides.json と同じく台帳の名前を足す。"""
    name = entry.get("name")  # 名前は処理の Lambda が台帳に付ける。付く前の台帳には無い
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


def ride_list(rows: list[dict], now: datetime) -> dict:
    return {"schema": RIDE_LIST_SCHEMA, "updated_at": iso(now), "rides": rows}


def runs_by_id(run_list: dict | None) -> dict[str, dict]:
    """処理の ID → 一覧の行（run.json と同じ項目名。rides は ride_id・status・error だけ）。"""
    return {row["run_id"]: row for row in (run_list or {}).get("runs", [])}


def model_rows(versions: Iterable[str], model_list: dict | None, read_model: Callable[[str], dict | None]) -> list[dict]:
    """モデルの一覧の行（versions の順）。ファイルに無い版だけ model.json を読む。"""
    known = {row["version"]: row for row in (model_list or {}).get("models", [])}
    return [known.get(version) or model_row(version, read_model(version)) for version in versions]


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

"""連続アクティブフレームを「訪問 (visit)」としてグループ化し集約する。

要件 §2.5 のとおり、画像はトラック来訪時のトリガで連続撮像される。
そのため「連続したアクティブフレームの塊 = 1 トラック訪問」と扱う。

architecture.md §4.3 を参照。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

JST_OFFSET_SEC = 9 * 3600


def assign_visits(frames: list[dict], threshold_sec: int) -> list[dict]:
    """アクティブフレームに `visit_id` を付与し、訪問単位の集約レコード一覧を返す。

    Args:
        frames: ts_utc 昇順にソート済み、`is_active` が確定済み、同一カメラの dict 列。
                関数内で各 dict に `visit_id` キーを追記する (ハートビートは None)。
        threshold_sec: 隣接ギャップがこの秒数を超えると新しい visit を開始。

    Returns:
        visits: 訪問単位の集約レコード dict 列 (DB に insert 可能な形)。
    """
    visits: list[dict] = []
    next_id = 1
    current: dict | None = None
    last_active_ts: int | None = None

    for fr in frames:
        if fr["is_active"] == 0:
            fr["visit_id"] = None
            continue

        if current is None or (fr["ts_utc"] - last_active_ts) > threshold_sec:
            if current is not None:
                visits.append(current)
            current = {
                "camera": fr["camera"],
                "visit_id": next_id,
                "ts_start_utc": fr["ts_utc"],
                "ts_end_utc": fr["ts_utc"],
                "n_frames": 0,
                "n_true": 0,
                "n_false": 0,
                "n_ambiguous": 0,
            }
            next_id += 1

        fr["visit_id"] = current["visit_id"]
        last_active_ts = fr["ts_utc"]
        current["ts_end_utc"] = fr["ts_utc"]
        current["n_frames"] += 1
        if fr["label"] == "True":
            current["n_true"] += 1
        elif fr["label"] == "False":
            current["n_false"] += 1
        else:
            current["n_ambiguous"] += 1

    if current is not None:
        visits.append(current)

    # 派生フィールドを後付け
    for v in visits:
        v["ts_start_jst"] = v["ts_start_utc"] + JST_OFFSET_SEC
        v["ts_end_jst"] = v["ts_end_utc"] + JST_OFFSET_SEC
        v["jst_date"] = datetime.fromtimestamp(
            v["ts_start_jst"], tz=timezone.utc
        ).strftime("%Y-%m-%d")
        v["detected"] = 1 if v["n_true"] >= 1 else 0

    return visits


_INSERT_VISIT_SQL = """
INSERT INTO visits
    (camera, visit_id, jst_date, ts_start_utc, ts_end_utc,
     ts_start_jst, ts_end_jst, n_frames, n_true, n_false, n_ambiguous, detected)
VALUES
    (:camera, :visit_id, :jst_date, :ts_start_utc, :ts_end_utc,
     :ts_start_jst, :ts_end_jst, :n_frames, :n_true, :n_false, :n_ambiguous, :detected)
"""


def persist_visits(conn: sqlite3.Connection, camera: str, visits: list[dict]) -> None:
    """指定カメラの visits を DELETE → INSERT で冪等に書き直す。"""
    with conn:
        conn.execute("DELETE FROM visits WHERE camera = ?", (camera,))
        if visits:
            conn.executemany(_INSERT_VISIT_SQL, visits)


def summarize(visits: list[dict]) -> dict:
    """インデクサのログ表示用にカメラ単位サマリを返す。"""
    total = len(visits)
    detected = sum(v["detected"] for v in visits)
    missed = total - detected
    return {"visits": total, "detected": detected, "missed": missed}

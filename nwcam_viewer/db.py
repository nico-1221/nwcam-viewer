"""SQLite 接続とスキーマ。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS frames (
    camera       TEXT NOT NULL,
    date_utc     TEXT NOT NULL,
    hhmmss_utc   TEXT NOT NULL,
    frac         TEXT NOT NULL,                  -- ファイル名の小数秒部 (同一秒内の衝突回避用)
    ts_utc       INTEGER NOT NULL,
    ts_jst       INTEGER NOT NULL,
    label        TEXT NOT NULL CHECK(label IN ('True','False','Ambiguous')),
    is_active    INTEGER NOT NULL CHECK(is_active IN (0,1)),
    visit_id     INTEGER,                        -- アクティブフレームには 1..N、ハートビートは NULL
    fname        TEXT NOT NULL,
    path         TEXT NOT NULL UNIQUE,
    thumb_path   TEXT,
    PRIMARY KEY (camera, ts_utc, frac)
);

CREATE INDEX IF NOT EXISTS idx_frames_jst          ON frames(ts_jst);
CREATE INDEX IF NOT EXISTS idx_frames_label_jst    ON frames(label, ts_jst);
CREATE INDEX IF NOT EXISTS idx_frames_active_label ON frames(is_active, label, ts_jst);
CREATE INDEX IF NOT EXISTS idx_frames_visit        ON frames(camera, visit_id);

CREATE TABLE IF NOT EXISTS visits (
    camera         TEXT NOT NULL,
    visit_id       INTEGER NOT NULL,
    jst_date       TEXT NOT NULL,             -- YYYY-MM-DD (JST、visit 開始時刻基準)
    ts_start_utc   INTEGER NOT NULL,
    ts_end_utc     INTEGER NOT NULL,
    ts_start_jst   INTEGER NOT NULL,
    ts_end_jst     INTEGER NOT NULL,
    n_frames       INTEGER NOT NULL,
    n_true         INTEGER NOT NULL,
    n_false        INTEGER NOT NULL,
    n_ambiguous    INTEGER NOT NULL,
    detected       INTEGER NOT NULL CHECK(detected IN (0,1)),
    PRIMARY KEY (camera, visit_id)
);

CREATE INDEX IF NOT EXISTS idx_visits_jst_date  ON visits(jst_date, camera);
CREATE INDEX IF NOT EXISTS idx_visits_detected  ON visits(detected, jst_date);
"""


def connect(db_path: Path | str) -> sqlite3.Connection:
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    """スキーマ初期化。既存 DB に visit_id 列がない場合は ALTER で追加する。"""
    with conn:
        conn.executescript(SCHEMA)
        # 既存 DB へのマイグレーション: visit_id 列が欠けていれば追加
        cols = {row[1] for row in conn.execute("PRAGMA table_info(frames)").fetchall()}
        if "visit_id" not in cols:
            conn.execute("ALTER TABLE frames ADD COLUMN visit_id INTEGER")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_frames_visit ON frames(camera, visit_id)"
            )

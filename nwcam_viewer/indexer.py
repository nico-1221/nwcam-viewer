"""データ層 → インデックス層へのスキャナ。

各カメラルート以下を再帰的にスキャンし、
  `<HHMMSS>.<frac>_<Label>_[nil_nil_nil_nil].jpg`
にマッチする画像を `frames` テーブルに upsert する。

撮像モード (is_active) は隣接フレームとのギャップ判定で同時に確定する
(architecture.md §4.3)。
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings, load_settings
from .db import connect, ensure_schema
from .visits import assign_visits, persist_visits, summarize as summarize_visits

# `HHMMSS.<frac>_<Label>_[nil_nil_nil_nil].jpg`
FNAME_RE = re.compile(
    r"^(?P<hhmmss>\d{6})\."
    r"(?P<frac>\d+)_"
    r"(?P<label>True|False|Ambiguous)_"
    r"\[nil_nil_nil_nil\]\.jpg$"
)
DATE_DIR_RE = re.compile(r"^\d{8}$")

LABELS = ("True", "False", "Ambiguous")


def _parse_filename(date_utc: str, fname: str) -> tuple[str, str, int, int, str] | None:
    m = FNAME_RE.match(fname)
    if not m:
        return None
    hhmmss = m["hhmmss"]
    frac = m["frac"]
    label = m["label"]
    dt = datetime.strptime(f"{date_utc} {hhmmss}", "%Y%m%d %H%M%S").replace(tzinfo=timezone.utc)
    ts_utc = int(dt.timestamp())
    ts_jst = ts_utc + 9 * 3600
    return hhmmss, frac, ts_utc, ts_jst, label


def _resolve_root(root_str: str, config_dir: Path) -> Path:
    p = Path(root_str)
    return p.resolve() if p.is_absolute() else (config_dir / p).resolve()


def scan_camera_root(root: Path) -> tuple[list[dict], int]:
    """カメラルート配下を 1 パスで走査し、frames リスト＋スキップ件数を返す。

    日付ディレクトリ (`YYYYMMDD`) 以外、命名規則から外れたファイルはスキップ。
    返り値の frames は ts_utc 昇順。
    """
    frames: list[dict] = []
    skipped = 0
    if not root.exists() or not root.is_dir():
        return frames, 0
    camera = root.name
    for date_dir in sorted(root.iterdir()):
        if not (date_dir.is_dir() and DATE_DIR_RE.match(date_dir.name)):
            continue
        date_utc = date_dir.name
        for fpath in sorted(date_dir.iterdir()):
            if not fpath.is_file():
                continue
            parsed = _parse_filename(date_utc, fpath.name)
            if parsed is None:
                skipped += 1
                continue
            hhmmss, frac, ts_utc, ts_jst, label = parsed
            frames.append(
                {
                    "camera": camera,
                    "date_utc": date_utc,
                    "hhmmss_utc": hhmmss,
                    "frac": frac,
                    "ts_utc": ts_utc,
                    "ts_jst": ts_jst,
                    "label": label,
                    "is_active": 0,  # 後段で書き換え
                    "fname": fpath.name,
                    "path": str(fpath.resolve()),
                }
            )
    frames.sort(key=lambda r: (r["ts_utc"], r["frac"]))
    return frames, skipped


def assign_is_active(frames: list[dict], threshold: int) -> None:
    """frames (ts_utc 昇順) に is_active を書き込む。

    前後どちらかの隣接フレームと threshold 秒以内ならアクティブ撮影と判定。
    両側とも threshold 超 (典型は 900 秒ハートビート) なら非アクティブ。
    両端の片側 None は無限大扱い。
    """
    n = len(frames)
    INF = 10**9
    for i, fr in enumerate(frames):
        prev_gap = fr["ts_utc"] - frames[i - 1]["ts_utc"] if i > 0 else INF
        next_gap = frames[i + 1]["ts_utc"] - fr["ts_utc"] if i < n - 1 else INF
        fr["is_active"] = int(prev_gap <= threshold or next_gap <= threshold)


_UPSERT_SQL = """
INSERT OR REPLACE INTO frames
    (camera, date_utc, hhmmss_utc, frac, ts_utc, ts_jst, label, is_active, visit_id, fname, path)
VALUES
    (:camera, :date_utc, :hhmmss_utc, :frac, :ts_utc, :ts_jst, :label, :is_active, :visit_id, :fname, :path)
"""


def upsert_frames(conn: sqlite3.Connection, frames: list[dict]) -> None:
    with conn:
        conn.executemany(_UPSERT_SQL, frames)


def _print_camera_stats(
    camera: str,
    frames: list[dict],
    skipped: int,
    visits_summary: dict | None = None,
) -> None:
    total = len(frames)
    active = sum(fr["is_active"] for fr in frames)
    idle = total - active
    labels = Counter(fr["label"] for fr in frames)
    print(f"  scanned   : {total} files (skipped {skipped} non-matching)")
    if total:
        print(f"  active    : {active:>5d} ({100 * active / total:5.1f}%)")
        print(f"  heartbeat : {idle:>5d} ({100 * idle / total:5.1f}%)")
        for label in LABELS:
            print(f"  label={label:<10s}: {labels.get(label, 0):>5d}")
    if visits_summary is not None:
        v = visits_summary
        det_pct = 100 * v["detected"] / v["visits"] if v["visits"] else 0
        print(
            f"  visits    : {v['visits']:>5d}  "
            f"(detected {v['detected']} / missed {v['missed']}, 検知率 {det_pct:.1f}%)"
        )


def run(settings: Settings, config_dir: Path) -> int:
    cache_dir = (
        Path(settings.cache_dir).resolve()
        if Path(settings.cache_dir).is_absolute()
        else (config_dir / settings.cache_dir).resolve()
    )
    cache_dir.mkdir(parents=True, exist_ok=True)
    db_path = cache_dir / "index.db"
    print(f"Index DB: {db_path}")

    conn = connect(db_path)
    try:
        ensure_schema(conn)
        grand_total = 0
        for root_str in settings.data_roots:
            root = _resolve_root(root_str, config_dir)
            print(f"\n[ {root.name} ] {root}")
            if not root.exists():
                print("  (not present yet — skipping)")
                continue
            frames, skipped = scan_camera_root(root)
            if not frames:
                print("  (no matching files)")
                continue
            assign_is_active(frames, settings.active_gap_threshold)
            visits = assign_visits(frames, settings.active_gap_threshold)
            upsert_frames(conn, frames)
            persist_visits(conn, root.name, visits)
            _print_camera_stats(
                root.name, frames, skipped, visits_summary=summarize_visits(visits)
            )
            grand_total += len(frames)
        print(f"\nGrand total: {grand_total} frames in {db_path}")
        return 0
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scan nwcam data roots and (re)build the index.db."
    )
    parser.add_argument(
        "--config",
        default="config.toml",
        help="Path to config.toml (default: ./config.toml)",
    )
    args = parser.parse_args(argv)
    settings, config_dir = load_settings(args.config)
    return run(settings, config_dir)


if __name__ == "__main__":
    sys.exit(main())

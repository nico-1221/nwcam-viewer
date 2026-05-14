"""サムネイル生成バッチ。

`frames.thumb_path IS NULL` の行を対象に、Pillow で短辺 480px / JPEG q=70 に
リサイズしてキャッシュに保存し、`frames.thumb_path` に格納パスを書き戻す。

出力先: `<cache_dir>/thumbs/<camera>/<date_utc>/<fname>`

並列化は ThreadPoolExecutor を使用（I/O律速のため）。再実行は冪等。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from PIL import Image, ImageOps
from tqdm import tqdm

from .config import Settings, load_settings
from .db import connect, ensure_schema


def _resolve_cache_dir(settings: Settings, config_dir: Path) -> Path:
    p = Path(settings.cache_dir)
    return p.resolve() if p.is_absolute() else (config_dir / p).resolve()


def _generate_one(
    src: str, dst: Path, max_side: int, quality: int
) -> tuple[str, bool, str]:
    """1 枚分のサムネイル生成。返り値 (src, success, error_msg)。

    JPEG の `Image.draft()` で**ネイティブにリサイズデコード**することで
    フル解像度デコード→縮小を回避し、約60倍高速化（840ms→14ms/枚）。
    """
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(src) as img:
            # JPEG の場合、draft() はネイティブに 1/2 / 1/4 / 1/8 にデコードできる
            img.draft("RGB", (max_side, max_side))
            # EXIF Orientation を反映（draft 後でも安全）
            img = ImageOps.exif_transpose(img)
            w, h = img.size
            short = min(w, h)
            if short > max_side:
                scale = max_side / short
                img = img.resize(
                    (round(w * scale), round(h * scale)),
                    Image.Resampling.LANCZOS,
                )
            img.convert("RGB").save(
                dst, format="JPEG", quality=quality, optimize=True
            )
        return (src, True, "")
    except Exception as e:  # 個別失敗は記録して全体は続行
        return (src, False, repr(e))


_UPDATE_SQL = "UPDATE frames SET thumb_path = ? WHERE path = ?"


def _select_rows(
    conn: sqlite3.Connection, missed_only: bool, limit: int | None
) -> list[tuple]:
    """サムネ未生成のフレームを取り出す。`missed_only` の場合は検知漏れ visit に絞る。"""
    where = "WHERE f.thumb_path IS NULL"
    if missed_only:
        sql = f"""
            SELECT f.camera, f.date_utc, f.fname, f.path
            FROM frames f
            JOIN visits v ON v.camera = f.camera AND v.visit_id = f.visit_id
            {where} AND v.detected = 0
            ORDER BY f.camera, f.ts_utc
        """
    else:
        sql = f"""
            SELECT camera, date_utc, fname, path
            FROM frames f
            {where}
            ORDER BY camera, ts_utc
        """
    if limit:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql).fetchall()


def _ingest_existing(conn: sqlite3.Connection, cache_dir: Path) -> int:
    """ディスク上に既にある thumbs ファイルを DB の `thumb_path` に登録する。

    過去の中断・並列走行などで生成済みなのに DB 未登録のサムネを救済する。
    """
    thumbs_root = cache_dir / "thumbs"
    if not thumbs_root.is_dir():
        print("  (thumbs ディレクトリなし)")
        return 0

    rows = conn.execute(
        "SELECT camera, date_utc, fname, path FROM frames WHERE thumb_path IS NULL"
    ).fetchall()

    updates: list[tuple[str, str]] = []
    for camera, date_utc, fname, path in rows:
        dst = thumbs_root / camera / date_utc / fname
        if dst.is_file() and dst.stat().st_size > 0:
            updates.append((str(dst), path))

    if updates:
        with conn:
            conn.executemany(_UPDATE_SQL, updates)
    print(f"  既存ファイルから {len(updates)} 件を DB に登録")
    return len(updates)


def run(
    settings: Settings,
    config_dir: Path,
    workers: int = 4,
    missed_only: bool = False,
    limit: int | None = None,
    ingest: bool = False,
) -> int:
    cache_dir = _resolve_cache_dir(settings, config_dir)
    db_path = cache_dir / "index.db"
    if not db_path.exists():
        print(f"index.db not found at {db_path}. Run the indexer first.", file=sys.stderr)
        return 2

    conn = connect(db_path)
    ensure_schema(conn)

    # Ingest モード: ディスク上の既存サムネを DB に紐付けるだけで終了
    if ingest:
        print(f"Ingest mode: 既存サムネを {cache_dir / 'thumbs'} から走査")
        _ingest_existing(conn, cache_dir)
        return 0

    # 通常の生成前にも、念のため ingest を一度走らせて前回中断分を回収
    _ingest_existing(conn, cache_dir)

    rows = _select_rows(conn, missed_only=missed_only, limit=limit)

    if not rows:
        total = conn.execute("SELECT count(*) FROM frames").fetchone()[0]
        kind = "missed visits" if missed_only else "all frames"
        print(f"Nothing to do for {kind} (total frames in DB: {total}).")
        return 0

    print(
        f"Generating thumbnails: {len(rows)} pending "
        f"(short side ≤ {settings.thumb_max_side}px, q={settings.thumb_quality}, "
        f"{workers} processes, "
        f"{'missed-only' if missed_only else 'all'}"
        f"{f', limit={limit}' if limit else ''})",
        flush=True,
    )

    tasks: list[tuple[str, Path]] = []
    for camera, date_utc, fname, path in rows:
        dst = cache_dir / "thumbs" / camera / date_utc / fname
        tasks.append((path, dst))

    max_side = settings.thumb_max_side
    quality = settings.thumb_quality

    successes: list[tuple[str, str]] = []  # (thumb_path, original_path)
    failures: list[tuple[str, str]] = []

    # ThreadPool は GIL/OS スケジューラの干渉で並列効率が出ない (実測: 8並列で
    # 単発の 1/30 まで悪化)。Pillow 処理は CPU/IO 混合のため ProcessPool を採用。
    # macOS のディスク I/O 状態によっては並列効率が出ないケースもあるため、
    # `--workers 1` も常用ユースケース。
    with ProcessPoolExecutor(max_workers=workers) as ex:
        future_to_task = {
            ex.submit(_generate_one, src, dst, max_side, quality): (src, dst)
            for src, dst in tasks
        }
        for fut in tqdm(
            as_completed(future_to_task),
            total=len(future_to_task),
            desc="thumbs",
            unit="img",
        ):
            src, dst = future_to_task[fut]
            _, ok, err = fut.result()
            if ok:
                successes.append((str(dst), src))
            else:
                failures.append((src, err))

    if successes:
        with conn:
            conn.executemany(_UPDATE_SQL, successes)

    print(f"\nDone. Success: {len(successes)}  Failed: {len(failures)}")
    if failures:
        for src, err in failures[:5]:
            print(f"  FAIL: {src} :: {err}")
        if len(failures) > 5:
            print(f"  ... and {len(failures) - 5} more")
    return 0 if not failures else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate thumbnails for frames missing them."
    )
    parser.add_argument("--config", default="config.toml")
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Parallel worker processes (default: 4)",
    )
    parser.add_argument(
        "--missed-only",
        action="store_true",
        help="Generate only for frames in missed visits (detected=0)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Process at most N frames this run (for incremental batching)",
    )
    parser.add_argument(
        "--ingest",
        action="store_true",
        help="Just scan disk and register existing thumbs into DB, then exit",
    )
    args = parser.parse_args(argv)
    settings, config_dir = load_settings(args.config)
    return run(
        settings,
        config_dir,
        workers=args.workers,
        missed_only=args.missed_only,
        limit=args.limit,
        ingest=args.ingest,
    )


if __name__ == "__main__":
    sys.exit(main())

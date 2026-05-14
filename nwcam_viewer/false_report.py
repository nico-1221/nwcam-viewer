"""visit 中に AI が False と判定したフレームを PDF にまとめるレポート。

「visit 中」= is_active=1 (アクティブ撮影中、ハートビート以外)。
カメラごとに別 PDF を生成し、各ページに画像 + JST 時刻 + visit ID を載せる。

使い方:
    uv run python -m nwcam_viewer.false_report
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .config import load_settings


# A4 横向き @ 150 dpi 相当を画像 px で表現
PAGE_W, PAGE_H = 1754, 1240
MARGIN = 50
COLS, ROWS = 3, 2          # 1 ページあたり 6 枚
TILE_GAP = 24
LABEL_H = 60               # 画像下のラベル領域
HEADER_H = 70              # ページ上部のセクションヘッダ
BG = (255, 255, 255)
FG = (20, 20, 20)
SUB = (90, 90, 90)
BORDER = (200, 200, 200)


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    # macOS の日本語対応フォントを優先
    candidates = [
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/HelveticaNeue.ttc",
        "/Library/Fonts/Arial Unicode.ttf",
    ]
    for c in candidates:
        if Path(c).exists():
            try:
                return ImageFont.truetype(c, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _select_rows(conn: sqlite3.Connection, camera: str | None) -> list[sqlite3.Row]:
    where = "WHERE f.is_active = 1 AND f.label = 'False'"
    params: tuple = ()
    if camera:
        where += " AND f.camera = ?"
        params = (camera,)
    sql = f"""
        SELECT f.camera, f.ts_jst, f.visit_id, f.path, f.thumb_path,
               v.detected
        FROM frames f
        LEFT JOIN visits v ON v.camera = f.camera AND v.visit_id = f.visit_id
        {where}
        ORDER BY f.camera, f.ts_utc
    """
    return conn.execute(sql, params).fetchall()


def _load_tile(src_path: str, tile_w: int, tile_h: int) -> Image.Image:
    """元画像を tile サイズに合わせて読み込み (アスペクト維持、レターボックス)。"""
    with Image.open(src_path) as img:
        # JPEG ネイティブ縮小 → リサイズの順で高速デコード
        img.draft("RGB", (tile_w * 2, tile_h * 2))
        img = ImageOps.exif_transpose(img)
        img = img.convert("RGB")
        img.thumbnail((tile_w, tile_h), Image.Resampling.LANCZOS)
        # 白背景に貼り付けて固定サイズに
        canvas = Image.new("RGB", (tile_w, tile_h), BG)
        x = (tile_w - img.width) // 2
        y = (tile_h - img.height) // 2
        canvas.paste(img, (x, y))
        return canvas


def _draw_page(
    rows: list[sqlite3.Row],
    page_idx: int,
    pages_total: int,
    camera: str,
    font_h: ImageFont.FreeTypeFont,
    font_l: ImageFont.FreeTypeFont,
    font_s: ImageFont.FreeTypeFont,
) -> Image.Image:
    page = Image.new("RGB", (PAGE_W, PAGE_H), BG)
    draw = ImageDraw.Draw(page)

    # ヘッダ
    cam_short = camera[-1]
    header_text = f"cam_{cam_short} / visit 中 False フレーム"
    sub_text = f"page {page_idx + 1} / {pages_total}"
    draw.text((MARGIN, MARGIN - 10), header_text, fill=FG, font=font_h)
    bbox = draw.textbbox((0, 0), sub_text, font=font_s)
    sub_w = bbox[2] - bbox[0]
    draw.text((PAGE_W - MARGIN - sub_w, MARGIN), sub_text, fill=SUB, font=font_s)
    draw.line(
        [(MARGIN, MARGIN + HEADER_H - 12), (PAGE_W - MARGIN, MARGIN + HEADER_H - 12)],
        fill=BORDER, width=1,
    )

    # タイル領域の幾何
    grid_top = MARGIN + HEADER_H
    avail_w = PAGE_W - 2 * MARGIN
    avail_h = PAGE_H - grid_top - MARGIN
    tile_w = (avail_w - TILE_GAP * (COLS - 1)) // COLS
    tile_img_h = (avail_h - TILE_GAP * (ROWS - 1)) // ROWS - LABEL_H

    for i, row in enumerate(rows):
        col = i % COLS
        rrow = i // COLS
        x0 = MARGIN + col * (tile_w + TILE_GAP)
        y0 = grid_top + rrow * (tile_img_h + LABEL_H + TILE_GAP)

        try:
            tile = _load_tile(row["path"], tile_w, tile_img_h)
        except Exception as e:
            tile = Image.new("RGB", (tile_w, tile_img_h), (240, 240, 240))
            ImageDraw.Draw(tile).text((10, 10), f"load fail:\n{e!r}"[:200], fill=(180, 60, 60), font=font_s)
        page.paste(tile, (x0, y0))
        draw.rectangle([x0, y0, x0 + tile_w - 1, y0 + tile_img_h - 1], outline=BORDER, width=1)

        # ラベル: JST 時刻 + visit ID + 検知状況
        jst = datetime.fromtimestamp(row["ts_jst"], tz=timezone.utc)
        time_str = jst.strftime("%Y-%m-%d %H:%M:%S JST")
        visit_id = row["visit_id"]
        detected = row["detected"]
        det_label = "detected" if detected == 1 else "missed" if detected == 0 else "—"
        label_y = y0 + tile_img_h + 8
        draw.text((x0, label_y), time_str, fill=FG, font=font_l)
        draw.text(
            (x0, label_y + 24),
            f"visit #{visit_id} ({det_label})",
            fill=SUB, font=font_s,
        )

    return page


def _build_pdf(
    rows: list[sqlite3.Row],
    camera: str,
    out_path: Path,
) -> int:
    if not rows:
        print(f"  {camera}: 0 frames — skipped")
        return 0
    font_h = _load_font(28)
    font_l = _load_font(18)
    font_s = _load_font(14)

    per_page = COLS * ROWS
    pages_total = (len(rows) + per_page - 1) // per_page
    images: list[Image.Image] = []
    for p in range(pages_total):
        chunk = rows[p * per_page : (p + 1) * per_page]
        page = _draw_page(chunk, p, pages_total, camera, font_h, font_l, font_s)
        images.append(page)
        print(f"  {camera}: page {p + 1}/{pages_total} ({len(chunk)} frames)")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    first, rest = images[0], images[1:]
    first.save(out_path, format="PDF", save_all=True, append_images=rest, resolution=150)
    size_mb = out_path.stat().st_size / 1024 / 1024
    print(f"  → {out_path} ({size_mb:.2f} MB, {pages_total} pages, {len(rows)} frames)")
    return len(rows)


def run(config_path: str, out_dir: Path | None) -> int:
    settings, config_dir = load_settings(config_path)
    cache_dir = Path(settings.cache_dir)
    cache_dir = cache_dir.resolve() if cache_dir.is_absolute() else (config_dir / cache_dir).resolve()
    db_path = cache_dir / "index.db"
    if not db_path.exists():
        print(f"index.db not found at {db_path}", file=sys.stderr)
        return 2

    out_dir = (out_dir or cache_dir / "false_report").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    cameras = [r["camera"] for r in conn.execute(
        "SELECT DISTINCT camera FROM frames WHERE is_active=1 AND label='False' ORDER BY camera"
    )]
    if not cameras:
        print("対象フレームなし (is_active=1 AND label='False')。")
        return 0

    print(f"Output dir: {out_dir}")
    total = 0
    for cam in cameras:
        rows = _select_rows(conn, cam)
        out_path = out_dir / f"{cam}_visit_false.pdf"
        total += _build_pdf(rows, cam, out_path)
    print(f"\nDone. {total} frames across {len(cameras)} cameras.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="visit 中 False フレームのカメラ別 PDF レポートを生成。"
    )
    parser.add_argument("--config", default="config.toml")
    parser.add_argument(
        "--out-dir", default=None,
        help="出力ディレクトリ (既定: <cache_dir>/false_report)",
    )
    args = parser.parse_args(argv)
    out_dir = Path(args.out_dir).resolve() if args.out_dir else None
    return run(args.config, out_dir)


if __name__ == "__main__":
    sys.exit(main())

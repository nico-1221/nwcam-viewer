"""フレーム一覧 HTML を生成する軽量ビューア。

クライアントサイド JS で カメラ・日付・ラベル・漏れvisit を絞り込む単一HTML。
全フレーム metadata を JSON で埋め込み、ブラウザ側で動的にグリッド描画する。

使い方:
    uv run python -m nwcam_viewer.report
    open cache/report.html
"""
from __future__ import annotations

import argparse
import http.server
import io
import json
import os
import socketserver
import sqlite3
import sys
import tomllib
import urllib.parse
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

# 画像配信時のオンザフライ縮小用 (関数内で遅延 import するパターンも可だが、
# サーバ起動時に一度ロードしてキャッシュ温めておく)
try:
    from PIL import Image, ImageOps
    _PIL_OK = True
except ImportError:
    _PIL_OK = False


# サードパーティ依存を避けるため、tomllib で直接 config を読む。
# (pydantic_settings の import が遅い環境への対策)
def _load_config(path: str | Path) -> tuple[dict, Path]:
    p = Path(path).resolve()
    with p.open("rb") as f:
        data = tomllib.load(f)
    # 既定値で穴埋め
    defaults = {
        "data_roots": [],
        "cache_dir": "./cache",
        "thumb_max_side": 480,
        "thumb_quality": 70,
        "tz_display": "Asia/Tokyo",
        "active_gap_threshold": 30,
    }
    defaults.update(data)
    return defaults, p.parent


CSS = """
* { box-sizing: border-box; }
body {
  font-family: -apple-system, "Hiragino Sans", "Yu Gothic UI", sans-serif;
  margin: 0;
  background: #1a1a1a;
  color: #e8e8e8;
  font-size: 14px;
}
header {
  position: sticky; top: 0;
  background: #0d0d0d;
  padding: 12px 20px;
  border-bottom: 1px solid #333;
  z-index: 10;
  display: flex;
  flex-wrap: wrap;
  gap: 10px 20px;
  align-items: center;
}
header h1 { margin: 0; font-size: 1.1rem; }
.filter-group {
  display: flex;
  align-items: center;
  gap: 6px;
  white-space: nowrap;
}
.filter-group label { color: #aaa; font-size: 0.85rem; }
select, button.toggle, input[type=text] {
  background: #222;
  border: 1px solid #444;
  color: #e8e8e8;
  border-radius: 4px;
  padding: 4px 8px;
  font-size: 0.85rem;
  font-family: inherit;
}
select:focus, input:focus { outline: 1px solid #6ad; }
button.toggle {
  cursor: pointer;
  user-select: none;
  padding: 4px 10px;
}
button.toggle:disabled {
  opacity: 0.3;
  cursor: not-allowed;
}
button.toggle.on { background: #2a4; border-color: #4c6; color: #f0fff0; }
button.toggle.off { opacity: 0.4; }
button.toggle.true { background: #2a4; border-color: #4c6; }
button.toggle.false { background: #c33; border-color: #e55; }
button.toggle.ambiguous { background: #b80; border-color: #d92; }
button.toggle.true.off, button.toggle.false.off, button.toggle.ambiguous.off { background: #222; color: #777; border-color: #333; }
.count {
  color: #888;
  font-size: 0.85rem;
  margin-left: auto;
}
.groups { padding: 12px 20px; }
.group { margin-bottom: 20px; }
.group-header {
  position: sticky;
  top: 56px;
  background: #1a1a1a;
  border-left: 4px solid #4a90e2;
  padding: 8px 12px;
  margin-bottom: 6px;
  font-size: 0.9rem;
  display: flex;
  flex-wrap: wrap;
  gap: 8px 14px;
  align-items: center;
  z-index: 5;
}
.group-header .gh-title { font-weight: 600; color: #fff; font-size: 0.95rem; }
.group-header .gh-time { color: #bbb; font-family: ui-monospace, monospace; }
.group-header .gh-counts { color: #aaa; font-size: 0.82rem; }
.group-header .gh-counts .c-true { color: #6c6; }
.group-header .gh-counts .c-false { color: #e88; }
.group-header .gh-counts .c-amb { color: #db9; }
.group-header .gh-badge {
  padding: 2px 8px;
  border-radius: 3px;
  font-size: 0.75rem;
  font-weight: bold;
}
.group-header .gh-badge.detected { background: #2a4; color: #e8ffe8; }
.group-header .gh-badge.missed { background: #e85; color: #fff; }
.group.heartbeat .group-header { border-left-color: #777; }
.group.heartbeat .group-header .gh-title { color: #ccc; }
.grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
  gap: 6px;
}
.frame {
  position: relative;
  background: #111;
  border: 1px solid #333;
  border-radius: 4px;
  overflow: hidden;
  /* lazy-load された画像が読み込み前でも高さを確保 */
  aspect-ratio: 16 / 9;
}
.frame img {
  width: 100%;
  height: 100%;
  object-fit: contain;
  display: block;
  background: #111;
}
.frame .label {
  position: absolute;
  top: 6px; left: 6px;
  padding: 2px 8px;
  font-size: 0.78rem;
  font-weight: bold;
  border-radius: 3px;
}
.label-true { background: #2a4; color: #e8ffe8; }
.label-false { background: #c33; color: #ffe8e8; }
.label-ambiguous { background: #b80; color: #fff7e0; }
.frame .meta {
  position: absolute;
  bottom: 0; left: 0; right: 0;
  background: linear-gradient(transparent, rgba(0,0,0,0.85));
  padding: 14px 6px 4px;
  font-size: 0.75rem;
  color: #ddd;
  font-family: ui-monospace, monospace;
}
.frame.missed { border: 2px solid #e85; }
.frame.missed::before {
  content: "✗ MISSED";
  position: absolute;
  top: 6px; right: 6px;
  background: #e85;
  color: #fff;
  padding: 2px 6px;
  font-size: 0.7rem;
  border-radius: 3px;
  font-weight: bold;
}
.empty { color: #888; text-align: center; padding: 40px; }
"""

JS = r"""
const groupsEl = document.getElementById('groups');
const cnt = document.getElementById('count');
const camSel = document.getElementById('camera');
const dateSel = document.getElementById('date');
const sortSel = document.getElementById('sort');
const pageSizeSel = document.getElementById('page-size');
const prevBtn = document.getElementById('prev');
const nextBtn = document.getElementById('next');
const missedOnly = document.getElementById('missed-only');
const showHeartbeat = document.getElementById('show-heartbeat');
const labelBtns = {
  True: document.querySelector('button[data-label="True"]'),
  False: document.querySelector('button[data-label="False"]'),
  Ambiguous: document.querySelector('button[data-label="Ambiguous"]'),
};

let currentPage = 0;

function onFilterChange() {
  currentPage = 0;
  render();
}

Object.entries(labelBtns).forEach(([k, btn]) => {
  btn.addEventListener('click', () => {
    btn.classList.toggle('on');
    btn.classList.toggle('off');
    onFilterChange();
  });
});
[camSel, dateSel, sortSel, missedOnly, showHeartbeat, pageSizeSel].forEach(el =>
  el.addEventListener('change', onFilterChange)
);

prevBtn.addEventListener('click', () => {
  if (currentPage > 0) { currentPage--; render(); window.scrollTo(0, 0); }
});
nextBtn.addEventListener('click', () => {
  currentPage++; render(); window.scrollTo(0, 0);
});

function fmtHms(epoch) {
  return new Date(epoch * 1000).toISOString().substr(11, 8);
}

function buildGroups(frames) {
  // フレーム (時刻昇順) を (camera, visit_id) で分割。
  // visit_id=0 はハートビート → (camera, date) で 1 グループにまとめる。
  const groups = [];
  let cur = null;
  for (const f of frames) {
    const isHb = f.v === 0;
    const key = isHb ? `hb:${f.c}:${f.d}` : `v:${f.c}:${f.v}`;
    if (!cur || cur.key !== key) {
      cur = {
        key, isHb, cam: f.c, date: f.d, visitId: f.v,
        frames: [], tStart: f.t, tEnd: f.t,
      };
      groups.push(cur);
    }
    cur.frames.push(f);
    if (f.t < cur.tStart) cur.tStart = f.t;
    if (f.t > cur.tEnd) cur.tEnd = f.t;
  }
  return groups;
}

function renderGroup(g) {
  const head = headerHtml(g);
  const tiles = g.frames.map(f => {
    const lcls = 'label-' + f.l.toLowerCase();
    return `<div class="frame">
      <a href="${f.s}" target="_blank"><img src="${f.s}" alt=""></a>
      <span class="label ${lcls}">${f.l}</span>
      <span class="meta">cam${f.c} ${f.d} ${fmtHms(f.t)}</span>
    </div>`;
  }).join('');
  const cls = g.isHb ? 'group heartbeat' : 'group';
  return `<div class="${cls}">${head}<div class="grid">${tiles}</div></div>`;
}

function headerHtml(g) {
  if (g.isHb) {
    return `<div class="group-header">
      <span class="gh-title">♥ Heartbeat</span>
      <span class="gh-time">cam${g.cam} ${g.date}</span>
      <span class="gh-counts">${g.frames.length} コマ</span>
    </div>`;
  }
  const meta = VISITS[`${g.cam}#${g.visitId}`] || {};
  const detected = meta.det === 1;
  const badge = detected
    ? '<span class="gh-badge detected">detected</span>'
    : '<span class="gh-badge missed">✗ missed</span>';
  return `<div class="group-header">
    <span class="gh-title">cam${g.cam} visit #${g.visitId}</span>
    <span class="gh-time">${g.date} ${fmtHms(g.tStart)}〜${fmtHms(g.tEnd)}</span>
    <span class="gh-counts">${g.frames.length} コマ
      / <span class="c-true">T:${meta.nt ?? 0}</span>
      <span class="c-amb">A:${meta.na ?? 0}</span>
      <span class="c-false">F:${meta.nf ?? 0}</span>
    </span>
    ${badge}
  </div>`;
}

function render() {
  const cam = camSel.value;
  const date = dateSel.value;
  const labels = Object.entries(labelBtns)
    .filter(([_, b]) => b.classList.contains('on'))
    .map(([k]) => k);
  const onlyMissed = missedOnly.checked;
  const showHb = showHeartbeat.checked;
  const sortDesc = sortSel.value === 'desc';
  const pageSize = parseInt(pageSizeSel.value, 10);

  // フレーム単位フィルタ (ラベル) は visit 構造を崩さないよう、まずフレーム選別 → グルーピング。
  let filtered = DATA.filter(f =>
    (cam === 'all' || f.c === cam) &&
    (date === 'all' || f.d === date) &&
    labels.includes(f.l) &&
    (showHb || f.v !== 0)
  );
  // 時刻昇順で並べてからグルーピング (グループ内のフレーム順を保つため)
  filtered.sort((a, b) => a.t - b.t);
  let groups = buildGroups(filtered);

  // missed-only は visit メタの detected=0 グループだけ残す (heartbeat は除外)
  if (onlyMissed) {
    groups = groups.filter(g => {
      if (g.isHb) return false;
      const meta = VISITS[`${g.cam}#${g.visitId}`];
      return meta && meta.det === 0;
    });
  }

  groups.sort((a, b) => sortDesc ? b.tStart - a.tStart : a.tStart - b.tStart);

  const totalGroups = groups.length;
  const totalPages = Math.max(1, Math.ceil(totalGroups / pageSize));
  if (currentPage >= totalPages) currentPage = totalPages - 1;
  const start = currentPage * pageSize;
  const head = groups.slice(start, start + pageSize);
  const totalFrames = groups.reduce((s, g) => s + g.frames.length, 0);

  cnt.textContent = totalGroups === 0
    ? '0 グループ'
    : `${totalGroups.toLocaleString()} グループ / ${totalFrames.toLocaleString()} コマ` +
      `  (ページ ${currentPage + 1}/${totalPages}, ${(start+1).toLocaleString()}〜${(start+head.length).toLocaleString()})`;

  prevBtn.disabled = (currentPage === 0);
  nextBtn.disabled = (currentPage >= totalPages - 1);

  if (head.length === 0) {
    groupsEl.innerHTML = '<div class="empty">該当グループなし</div>';
    return;
  }

  groupsEl.innerHTML = head.map(renderGroup).join('');
}

render();
"""


def generate(
    settings: dict,
    config_dir: Path,
    out_path: Path,
    server_root: Path,
) -> int:
    cache_dir = Path(settings["cache_dir"])
    cache_dir = cache_dir.resolve() if cache_dir.is_absolute() else (config_dir / cache_dir).resolve()
    db_path = cache_dir / "index.db"
    if not db_path.exists():
        print(f"index.db not found at {db_path}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    rows = conn.execute(
        """
        SELECT f.camera, f.date_utc, f.ts_jst, f.label,
               f.path, f.thumb_path, f.visit_id, f.is_active,
               COALESCE(v.detected, -1) AS detected
        FROM frames f
        LEFT JOIN visits v ON v.camera = f.camera AND v.visit_id = f.visit_id
        ORDER BY f.ts_utc
        """
    ).fetchall()

    if not rows:
        print("DB に frames がありません。先に indexer を実行してください。", file=sys.stderr)
        return 2

    visit_rows = conn.execute(
        """
        SELECT camera, visit_id, n_frames, n_true, n_false, n_ambiguous, detected
        FROM visits
        """
    ).fetchall()

    # フレーム metadata を JSON にコンパクトに詰める (キーを短く)
    # c=camera末尾(1|2|3), d=jst_date, t=ts_jst(epoch), l=label, s=src,
    # m=missed(0|1: 旧互換), v=visit_id (0 ならハートビート)
    data = []
    cams = set()
    dates = set()
    server_root_abs = server_root.resolve()
    for r in rows:
        cam_short = r["camera"][-1]
        jst_dt = datetime.fromtimestamp(r["ts_jst"], tz=timezone.utc)
        date_str = jst_dt.strftime("%Y-%m-%d")
        missed = 1 if (r["is_active"] == 1 and r["detected"] == 0) else 0
        img = Path(r["thumb_path"] or r["path"]).resolve()
        try:
            rel = img.relative_to(server_root_abs)
            src = "/" + str(rel)
        except ValueError:
            src = "file://" + str(img)
        data.append({
            "c": cam_short,
            "d": date_str,
            "t": int(r["ts_jst"]),
            "l": r["label"],
            "s": src,
            "m": missed,
            "v": r["visit_id"] if r["visit_id"] is not None else 0,
        })
        cams.add(cam_short)
        dates.add(date_str)

    # visit メタを `{cam_short}#{visit_id}` をキーに JSON 化
    visits_map: dict[str, dict] = {}
    for vr in visit_rows:
        cam_short = vr["camera"][-1]
        visits_map[f"{cam_short}#{vr['visit_id']}"] = {
            "nf": vr["n_false"],
            "nt": vr["n_true"],
            "na": vr["n_ambiguous"],
            "n": vr["n_frames"],
            "det": vr["detected"],
        }

    out_path.parent.mkdir(parents=True, exist_ok=True)

    # HTML 組み立て
    cam_options = '<option value="all">All</option>' + "".join(
        f'<option value="{c}">cam{c}</option>' for c in sorted(cams)
    )
    date_options = '<option value="all">All</option>' + "".join(
        f'<option value="{d}">{d}</option>' for d in sorted(dates, reverse=True)
    )

    html = f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8">
<title>nwcam viewer</title>
<style>{CSS}</style>
</head><body>

<header>
  <h1>📷 nwcam</h1>

  <div class="filter-group">
    <label>カメラ</label>
    <select id="camera">{cam_options}</select>
  </div>

  <div class="filter-group">
    <label>日付 (JST)</label>
    <select id="date">{date_options}</select>
  </div>

  <div class="filter-group">
    <label>ラベル</label>
    <button class="toggle true on" data-label="True">True</button>
    <button class="toggle false on" data-label="False">False</button>
    <button class="toggle ambiguous on" data-label="Ambiguous">Ambiguous</button>
  </div>

  <div class="filter-group">
    <label><input type="checkbox" id="missed-only"> 漏れvisit のみ</label>
  </div>

  <div class="filter-group">
    <label><input type="checkbox" id="show-heartbeat"> ハートビート表示</label>
  </div>

  <div class="filter-group">
    <label>並び</label>
    <select id="sort">
      <option value="asc">時刻↑ (早→遅)</option>
      <option value="desc">時刻↓ (遅→早)</option>
    </select>
  </div>

  <div class="filter-group">
    <label>1ページ</label>
    <select id="page-size">
      <option value="10">10 グループ</option>
      <option value="20" selected>20 グループ</option>
      <option value="50">50 グループ</option>
      <option value="100">100 グループ</option>
    </select>
  </div>

  <div class="filter-group">
    <button class="toggle" id="prev">← 前</button>
    <button class="toggle" id="next">次 →</button>
  </div>

  <div class="count" id="count">- / -</div>
</header>

<div id="groups" class="groups"></div>

<script>
const DATA = {json.dumps(data, separators=(',', ':'))};
const VISITS = {json.dumps(visits_map, separators=(',', ':'))};
{JS}
</script>
</body></html>"""

    out_path.write_text(html, encoding="utf-8")
    size_mb = out_path.stat().st_size / 1024 / 1024
    print(f"Wrote {out_path}  ({size_mb:.2f} MB)")
    print(f"  frames embedded: {len(data):,}")
    print(f"  cameras: {sorted(cams)}")
    print(f"  dates: {len(dates)} 日分 ({min(dates)} 〜 {max(dates)})")
    n_missed = sum(1 for d in data if d['m'] == 1)
    print(f"  missed visit frames: {n_missed}")
    print(f"  Open: open {out_path}")
    return 0


class _ImageHandler(http.server.SimpleHTTPRequestHandler):
    """JPEG リクエストを動的に縮小して返すハンドラ。

    `.jpg` リクエストかつパス内にカメラディレクトリ名 (`nw_kyoei`) を含む場合は
    Pillow の draft モードで小さくデコードし、軽量 JPEG として返す。
    それ以外 (HTML, 静的アセット) は親クラスの SimpleHTTPRequestHandler に委譲。
    """

    # クラス変数 (main から設定)
    thumb_max_side = 320
    thumb_quality = 65

    def log_message(self, format, *args):  # noqa: A002
        return  # ログ抑制

    def do_GET(self):
        path = urllib.parse.unquote(self.path.lstrip("/").split("?", 1)[0])
        # 動的縮小対象は「.jpg」かつ「カメラディレクトリ配下」
        if _PIL_OK and path.endswith(".jpg") and "nw_kyoei" in path:
            full = Path(path)
            if full.is_file():
                try:
                    self._serve_thumb(full)
                    return
                except Exception as e:
                    print(f"  thumb error {path}: {e!r}", flush=True)
        # フォールバック: 通常のファイル配信
        super().do_GET()

    def _serve_thumb(self, src: Path) -> None:
        max_side = self.thumb_max_side
        with Image.open(src) as img:
            # JPEG ネイティブ縮小デコード (8倍速)
            img.draft("RGB", (max_side, max_side))
            img = ImageOps.exif_transpose(img)
            w, h = img.size
            if min(w, h) > max_side:
                scale = max_side / min(w, h)
                img = img.resize(
                    (round(w * scale), round(h * scale)),
                    Image.Resampling.LANCZOS,
                )
            buf = io.BytesIO()
            img.convert("RGB").save(
                buf, format="JPEG", quality=self.thumb_quality, optimize=False
            )
            data = buf.getvalue()
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(data)


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """並列リクエスト処理可能な HTTP サーバ。"""

    daemon_threads = True
    allow_reuse_address = True


def _serve_and_open(
    root: Path,
    html_rel: str,
    port: int,
    thumb_max_side: int,
    thumb_quality: int,
) -> None:
    """root をドキュメントルートに HTTP サーバを起動し、ブラウザを開く。"""
    os.chdir(root)
    # ハンドラのクラス変数を設定
    _ImageHandler.thumb_max_side = thumb_max_side
    _ImageHandler.thumb_quality = thumb_quality

    with _ThreadingHTTPServer(("127.0.0.1", port), _ImageHandler) as httpd:
        actual_port = httpd.server_address[1]
        url = f"http://localhost:{actual_port}/{html_rel}"
        print(f"\n📷 nwcam viewer ready")
        print(f"   {url}")
        print(f"   threaded, on-the-fly resize -> {thumb_max_side}px / q={thumb_quality}")
        print(f"   (Ctrl+C で停止)")
        try:
            webbrowser.open(url)
        except Exception:
            pass
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nserver stopped")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate HTML viewer + serve over localhost HTTP."
    )
    parser.add_argument("--config", default="config.toml")
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="HTTP port (default: 8765, 0 で自動割当)",
    )
    parser.add_argument(
        "--no-serve",
        action="store_true",
        help="HTML だけ生成してサーバは起動しない",
    )
    parser.add_argument(
        "--thumb-side",
        type=int,
        default=320,
        help="サーバが配信するサムネ短辺 px (default: 320)",
    )
    parser.add_argument(
        "--thumb-quality",
        type=int,
        default=65,
        help="JPEG 品質 1-95 (default: 65)",
    )
    args = parser.parse_args(argv)
    settings, config_dir = _load_config(args.config)

    # サーバルート: リポジトリルート (= config.toml のあるディレクトリ)。
    # 画像は images/ 配下、report.html もこの直下に出力する。
    server_root = config_dir.resolve()

    # HTML 出力先: サーバルート直下に report.html
    out = server_root / "report.html"

    rc = generate(settings, config_dir, out, server_root)
    if rc != 0 or args.no_serve:
        return rc

    _serve_and_open(
        server_root,
        "report.html",
        args.port,
        thumb_max_side=args.thumb_side,
        thumb_quality=args.thumb_quality,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

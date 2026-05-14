# nwcam_viewer アーキテクチャ

最終更新: 2026-05-11

要件定義は [requirements.md](requirements.md) を参照。本ドキュメントは「どう実現するか」の側を扱う。

## 1. レイヤ構成

```
┌─────────────────────────────────────────────────────────┐
│  UI 層: Streamlit (Grid / Timeline / Slideshow / Detail)│
├─────────────────────────────────────────────────────────┤
│  サムネキャッシュ層 (cache/thumbs/...)                    │
├─────────────────────────────────────────────────────────┤
│  インデックス層 (index.db / SQLite)                       │
├─────────────────────────────────────────────────────────┤
│  データ層 (data_roots[*]/YYYYMMDD/*.jpg)                  │
└─────────────────────────────────────────────────────────┘
```

OCR 層は持たない（時刻はファイル名から決定可能。詳細は requirements.md §2.3）。

## 2. フレームワーク選定: Streamlit

| 候補 | 4モード対応 | 開発速度 | 拡張性 | 判定 |
|---|---|---|---|---|
| **Streamlit** | グリッド・スライドショー・Plotlyタイムライン・連動すべて Python 内で完結 | ◎ | △（高度なレイアウトは弱い） | **採用** |
| FastAPI + 軽量HTML/JS | 連動・タイムラインを自前実装する負担が大きい | △ | ◎ | v2 で UI 要件が膨らんだら再検討 |
| Gradio | タイムライン連動が組みづらい | ○ | △ | 不採用 |

**採用根拠**: ローカル単独利用（N3）かつ要件は MVP 寄りで、Python から離れずに作れる Streamlit が最短。`st.plotly_chart` のセレクションイベントで F4 の連動も実装可。

## 3. データ層

### 3.1 入力構造（再掲）

```
<data_root>/<YYYYMMDD>/<HHMMSS>.<frac>_<Label>_[nil_nil_nil_nil].jpg
            (UTC日付)   (UTC時刻)        ↑AI予測ラベル
```

### 3.2 設定

`config.toml`（または `.env`）に以下を持つ:

| キー | 例 | 説明 |
|---|---|---|
| `data_roots` | `["../nw_kyoei-hirakata_2", "../nw_kyoei-hirakata_3"]` | カメラルートのリスト。カメラ追加はここに足すだけ |
| `cache_dir` | `./cache` | サムネとインデックスの置き場 |
| `thumb_max_side` | `480` | 短辺の最大ピクセル数 |
| `thumb_quality` | `70` | JPEG 品質 |
| `tz_display` | `Asia/Tokyo` | 表示タイムゾーン |
| `active_gap_threshold` | `30` | アクティブ判定の隣接ギャップ閾値（秒） |

設定ロードは `pydantic-settings` を使う（型検証つき）。

## 4. インデックス層

### 4.1 スキーマ

```sql
CREATE TABLE frames (
    camera       TEXT NOT NULL,   -- 例: "nw_kyoei-hirakata_2"
    date_utc     TEXT NOT NULL,   -- "YYYYMMDD"
    hhmmss_utc   TEXT NOT NULL,   -- "HHMMSS"
    frac         TEXT NOT NULL,   -- ファイル名の小数秒部 (9桁ナノ秒)
    ts_utc       INTEGER NOT NULL,-- epoch 秒 (ソート用)
    ts_jst       INTEGER NOT NULL,-- epoch 秒 + 9h (フィルタ高速化用に重複保持)
    label        TEXT NOT NULL CHECK(label IN ('True','False','Ambiguous')),
    is_active    INTEGER NOT NULL CHECK(is_active IN (0,1)), -- 1=アクティブ撮影, 0=アイドルハートビート
    fname        TEXT NOT NULL,
    path         TEXT NOT NULL UNIQUE,
    thumb_path   TEXT,            -- 未生成時は NULL
    PRIMARY KEY (camera, ts_utc, frac)
);
CREATE INDEX idx_frames_jst ON frames(ts_jst);
CREATE INDEX idx_frames_label_jst ON frames(label, ts_jst);
CREATE INDEX idx_frames_active_label ON frames(is_active, label, ts_jst);
```

- `ts_utc`/`ts_jst` を **両方** 持つのは「JSTでの時間範囲フィルタ」を Python 側で毎回足し引きせず SQL だけで終わらせるため（N1: 1秒以内表示）。
- `path` を `UNIQUE` にすることでスキャンの冪等性を担保（同じ画像を二重投入しない）。
- `is_active` は最頻クエリ（U6: アクティブ帯の False/Ambiguous）を高速化するためインデックス化。
- **`frac` を PK に含める理由**: カメラ2 の実データには同一 UTC 秒内の複数フレームは存在しなかったが、カメラ3 以降が異なる撮影仕様で同秒バーストを行う可能性に備えた予防的設計。`ts_utc` 範囲検索は PK の prefix がそのまま効くので性能影響なし。コスト ≈ 9 文字 × 行数（カメラ2 全体で約 170 KB）。

### 4.3 訪問 (visit) 集約

要件 §2.5 のとおり、連続するアクティブフレーム＝1 トラック訪問と扱う。インデクサ実行時に同時に集約して `visits` テーブルに書き戻す（マテリアライズドビュー的運用）。

```sql
CREATE TABLE visits (
    camera         TEXT NOT NULL,
    visit_id       INTEGER NOT NULL,           -- camera 内で 1..N
    jst_date       TEXT NOT NULL,              -- "YYYY-MM-DD" (JST。日跨ぎは visit 開始時刻側に寄せる)
    ts_start_utc   INTEGER NOT NULL,
    ts_end_utc     INTEGER NOT NULL,
    ts_start_jst   INTEGER NOT NULL,
    ts_end_jst     INTEGER NOT NULL,
    n_frames       INTEGER NOT NULL,
    n_true         INTEGER NOT NULL,
    n_false        INTEGER NOT NULL,
    n_ambiguous    INTEGER NOT NULL,
    detected       INTEGER NOT NULL CHECK(detected IN (0,1)),  -- n_true >= 1
    PRIMARY KEY (camera, visit_id)
);
CREATE INDEX idx_visits_jst_date ON visits(jst_date, camera);
CREATE INDEX idx_visits_detected ON visits(detected, jst_date);
```

`frames` テーブルにも **`visit_id INTEGER`**（NULL 可。ハートビートは NULL）を追加して JOIN を高速化する。

訪問境界は同じ閾値 `active_gap_threshold = 30s` を流用（要件 §2.4 のロバスト性により値の選び方には鈍感）。

実装は `nwcam_viewer/visits.py` に分離し、`indexer.py` から `compute_and_persist(conn, frames_for_camera)` を呼ぶ流れ。`visits` テーブルはカメラ単位で **DELETE → INSERT** で冪等的に再構築（visit_id がインデクサ実行ごとにシフトしても問題ない設計）。

### 4.4 撮像モード判定（is_active の算出）

要件 §2.4 のとおり撮像は2モード。アクティブとアイドルハートビートの判定は **隣接フレームとの時間差** から導出する:

```python
ACTIVE_GAP_THRESHOLD = 30  # 秒

def classify_active(prev_gap_s: int | None, next_gap_s: int | None) -> bool:
    """前または次の隣接フレームが30秒以内ならアクティブ。
    両方とも30秒超（典型は900秒ハートビート）なら非アクティブ。"""
    p = prev_gap_s if prev_gap_s is not None else 10**9
    n = next_gap_s if next_gap_s is not None else 10**9
    return p <= ACTIVE_GAP_THRESHOLD or n <= ACTIVE_GAP_THRESHOLD
```

- アクティブ撮影の典型は 7.5 秒間隔（95%タイル 8.06秒）→ 約 4 倍のマージンを取って **30秒** を閾値に設定。両モードの中間帯はほぼ空（要件 §2.4）のため、閾値を 15〜300秒のどこに置いても結果は ±0.5% 内に収まる。30秒は単に分かりやすい既定値という位置づけ。
- 1日の最初/最後のフレームは片側だけで判定（`None` 側は無限大扱い）。
- 判定はカメラ単位・スキャン時に確定して `is_active` に保存（再判定不要）。
- 将来パラメータ調整したくなった場合: 設定 `active_gap_threshold` を `config.toml` で上書きできるようにする。

### 4.2 時刻計算

スキャン時に以下を確定:

```python
ts_utc = datetime.strptime(f"{date_utc} {hhmmss_utc}", "%Y%m%d %H%M%S")
         .replace(tzinfo=timezone.utc).timestamp()
ts_jst = ts_utc + 9 * 3600   # +9h
```

## 5. サムネキャッシュ層

```
cache/
├── index.db
└── thumbs/<camera>/<date_utc>/<basename>.jpg   ← 短辺480px / q=70
```

- 生成は **遅延** が基本: グリッドに表示する直前に存在チェック → 無ければその場で生成 → `thumb_path` を `index.db` に書き戻す。
- バッチ事前生成スクリプト (`nwcam_viewer/thumbs.py`) も用意。モード:
  - 引数なし: 未生成全件を生成
  - `--missed-only`: 検知漏れ visit のフレームに絞る (Phase 3 GUI の初回優先表示用)
  - `--limit N`: バッチ分割用
  - `--ingest`: ディスク上の既存ファイルを DB に登録するだけ（中断回収）
- カメラ追加時は新規分のみ生成すれば良い（冪等）。
- 並列実装は **ProcessPoolExecutor**。ThreadPool は GIL/OS スケジューラ干渉で並列効率が出ない。
- Pillow の `Image.draft('RGB', (480, 480))` で **ネイティブ縮小デコード** (60倍高速化)。
- macOS では Spotlight/メモリ逼迫で disk I/O が詰まると batch 速度が大きく低下するため、GUI 側の on-demand 経路を主、batch を補助と位置付ける。

## 6. UI 層（Streamlit）

### 6.1 全体レイアウト

```
┌─ サイドバー ─────────────┐  ┌─ メインビュー ──────────────┐
│ カメラ (multi-select)   │  │  ┌─────────────────────────┐ │
│ 日付範囲 (JST)          │  │  │ ビュー切替: Grid /       │ │
│ ラベル (multi-select)    │  │  │ Timeline / Slideshow   │ │
│ 時刻範囲 (JST)          │  │  └─────────────────────────┘ │
│ 撮像モード ◉アクティブ   │  │                              │
│   ○ ハートビート ○ 両方  │  │   選択ビューに応じて描画       │
│ ページサイズ            │  │                              │
│ ─────                  │  │                              │
│ [ 再スキャン ]          │  │                              │
└──────────────────────────┘  └────────────────────────────┘
```

撮像モードフィルタは既定で **アクティブのみ**（要件 F1b / U6）。タイムラインでは両モードを表示しつつ、アイドルハートビート部分は薄い色（淡いラベル色）で背景的に描画し、活動帯を視覚的に強調する。

### 6.2 各ビュー

| ビュー | 実装 |
|---|---|
| **Grid** | `st.columns(N)` で N 列にサムネを並べ、各画像のキャプションに `JST時刻 / ラベル` を表示。ページネーションは `st.session_state.page` で管理 |
| **Timeline** | Plotly のヒートマップ。X=JST時刻（5分ビン）、Y=日付（JST）、色=支配的ラベル or False比率。`st.plotly_chart(..., on_select="rerun")` で範囲選択イベントを取り、サイドバーの時刻範囲に反映 |
| **Slideshow** | フィルタ結果から1枚ずつ表示、`time.sleep(interval)` + `st.rerun()` で自動送り。手動: 前/次ボタン |
| **Detail (拡大)** | サムネクリック→`st.dialog`（または expand 状態）で原寸表示。隣の画像へのナビゲーションも |

### 6.3 F4 連動の実装メモ

`st.plotly_chart(..., key="timeline", on_select="rerun")` のセレクション結果（X軸範囲）を `st.session_state.time_range_jst` に書き、サイドバーの time slider も同じ session_state を参照する。グリッドは常に `time_range_jst` を元にクエリ生成。

## 7. 依存ライブラリ

| ライブラリ | 用途 |
|---|---|
| `streamlit` | UI |
| `pillow` | サムネ生成 |
| `pandas` | データフレーム操作（SQLite からの結果保持） |
| `plotly` | Timeline 描画 |
| `pydantic-settings` | 設定ロード |
| `tqdm` | バッチ進捗表示 |

インストールは `uv add streamlit pillow pandas plotly pydantic-settings tqdm`。

**pytesseract は不要**（OCR レイヤなし）。

## 8. ディレクトリ構成（実装後の想定）

```
nwcam_viewer/
├── docs/                        ← 本ドキュメント類
│   ├── requirements.md
│   ├── architecture.md
│   └── dev_plan.md
├── nwcam_viewer/                ← Python パッケージ
│   ├── __init__.py
│   ├── config.py                ← pydantic-settings
│   ├── indexer.py               ← スキャン → index.db
│   ├── thumbs.py                ← サムネ生成・キャッシュ
│   ├── db.py                    ← SQLite アクセス
│   └── app.py                   ← Streamlit エントリポイント
├── cache/                       ← 実行時生成（.gitignore）
│   ├── index.db
│   └── thumbs/...
├── config.toml
├── pyproject.toml
└── README.md
```

## 9. 性能の見積もり

- 4,000 件のスキャン: ファイル名 parse のみなので数秒
- サムネ生成: 1枚 50ms 程度 × 4,000 = 約3分（並列化で1分以下）
- グリッド表示: SQLite クエリ 数十ms + サムネ I/O（キャッシュ済みなら N1 達成）
- カメラ3合流: 同等の規模を想定。並列数は CPU コア数に合わせる

問題が出るとすれば **Streamlit の rerun 全画面再描画**。`st.session_state` の使い方で吸収する。

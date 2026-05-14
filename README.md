# nwcam_viewer

ネットワークカメラの画像データセットを **目視で俯瞰確認** するための内製ビューア。

トラックの荷台（荷受け）を検出する AI を運用しているが、外光（西日など）の差し込みで
検知に失敗するケースがある。本ツールは AI の予測ラベル（`True` / `False` / `Ambiguous`）が
焼き込まれた画像ファイル群をインデックス化し、**どの時間帯・どの visit で誤検知が起きやすいかを
人手でざっと当たりをつける** ことを目的とする。

> AI を再学習するためのものではなく、誤検知パターンの目視把握に絞ったツールです。

---

## 対象データ（今回のスコープ）

- カメラ 3 台分（`nw_kyoei-hirakata_1` / `_2` / `_3`）
- 期間: **2026-04-15 〜 2026-05-11**（JST）
- 約 17,000 枚 / 約 3 GB の JPEG（60 秒バケットで間引き済みの想定）

---

## 画像データはリポジトリに含まれません

画像データ（約 3 GB）は **Git 管理対象外** です。リポジトリに含まれるのはコード・設定・
ドキュメントのみで、**利用者が各自で画像を `images/` 配下に配置** します。

```
nwcam_viewer/                       ← ★リポジトリルート
├── README.md
├── pyproject.toml
├── config.toml                     ← data_roots は "./images/nw_kyoei-hirakata_X"
├── nwcam_viewer/                    ← Python パッケージ
├── docs/                            ← 要件・設計ドキュメント
├── images/                          ← ここに画像を配置（中身は .gitignore 済み）
│   └── .gitkeep                     ← ディレクトリ構造を保持するための空ファイル
└── cache/                           ← 生成物（.gitignore 済み。clone 直後は空）
```

画像データ本体は、データ管理者から別途受け取ってください
（容量が大きく GitHub のファイルサイズ制限を超えるため、リポジトリには同梱していません）。

---

## 画像データの配置

`images/` 配下に、**カメラごとのディレクトリ → UTC 日付ディレクトリ → 画像ファイル** の
階層で配置します。

```
images/
├── nw_kyoei-hirakata_1/
│   ├── 20260415/
│   │   ├── 001530.123456789_False_[nil_nil_nil_nil].jpg
│   │   ├── 001537.987654321_True_[nil_nil_nil_nil].jpg
│   │   └── ...
│   ├── 20260416/
│   └── ...
├── nw_kyoei-hirakata_2/
└── nw_kyoei-hirakata_3/
```

- ディレクトリ名・ファイル名は **後述の命名規則を厳守** してください。形式に合わないものは
  インデックス時に黙ってスキップされます。
- `config.toml` の `data_roots` は既定でこの場所（`./images/nw_kyoei-hirakata_1` 〜 `_3`）を
  指しています。カメラ名のディレクトリを変えた場合は `config.toml` 側も合わせてください。

---

## ファイル命名規則

各画像ファイル: `HHMMSS.<frac>_<Label>_[nil_nil_nil_nil].jpg`

例: `143052.488211900_False_[nil_nil_nil_nil].jpg`

| フィールド | 意味 |
|---|---|
| `HHMMSS` | **UTC** の撮影時刻（zero-pad、6 桁）。親ディレクトリ `YYYYMMDD` も UTC。表示時は +9h で JST に変換 |
| `<frac>` | 9 桁のナノ秒部（同一秒の衝突回避のため主キーに含む） |
| `<Label>` | `True` / `False` / `Ambiguous`。**AI の予測結果そのもの**（人手アノテーションではない） |
| `[nil_nil_nil_nil]` | 意味のないリテラル。そのまま付与する（インデックス・表示では無視される） |

- 親ディレクトリは `YYYYMMDD` の 8 桁（UTC 日付）。
- カメラルートは `nw_kyoei-hirakata_<N>`（`<N>` は 1 始まりの整数）。
- 上記いずれかの形式から外れたファイル・ディレクトリは `indexer` が自動的にスキップします。

---

## 撮像モードと visit

実測解析の結果、撮像は 2 モードに分かれます。

- **アクティブ撮影**: 7.5 秒間隔の連続撮影。トラックが滞在している間の撮影。
- **アイドルハートビート**: 900 秒（15 分）固定間隔のスケジュール撮影。荷台がない時の正常撮影。

隣接フレームとのギャップが `active_gap_threshold` 秒以下なら「アクティブ」と判定し、
連続したアクティブフレームを 1 つの **visit**（トラック 1 台分の訪問）に集約します。
ハートビートのフレームは visit に属しません。

---

## セットアップ

### 必要なもの

- [uv](https://docs.astral.sh/uv/)（Python パッケージ・仮想環境マネージャ）
- Python 3.12（`uv` が `.python-version` を見て自動取得します）
- macOS / Linux（PDF 生成の日本語フォント検出は macOS パス前提。Linux では `false_report.py` の
  フォント候補の調整が必要な場合あり）

### 手順

```bash
# 1. リポジトリを clone し、リポジトリルートへ移動
git clone <repository-url>
cd nwcam_viewer

# 2. 画像データを images/ 配下に配置
#    images/nw_kyoei-hirakata_<N>/<YYYYMMDD>/<画像ファイル> の階層になるように置く
#    （「画像データの配置」「ファイル命名規則」を参照）

# 3. 依存をインストール（.venv が作られる）
uv sync

# 4. config.toml の data_roots が配置したカメラディレクトリと一致しているか確認
cat config.toml
```

---

## 基本ワークフロー

すべてリポジトリルート（`nwcam_viewer/`、`config.toml` がある階層）で実行します。

### 1. インデックス作成

```bash
uv run python -m nwcam_viewer.indexer
```

`config.toml` の `data_roots` 配下を走査し、ファイル名をパースして `cache/index.db`（SQLite）に
`frames` / `visits` テーブルを構築します。撮像モード判定（`is_active`）と visit 集約も同時に行います。
カメラごとにフレーム数・visit 数・検知率を出力します。

### 2. サムネイル生成

```bash
uv run python -m nwcam_viewer.thumbs
```

`thumb_path` が未設定のフレームについて、短辺 480px / JPEG q=70 のサムネイルを
`cache/thumbs/<camera>/<date>/` に生成し、DB に登録します。**冪等**なので再実行しても
未生成分だけが処理されます。

主なオプション:

| オプション | 既定 | 説明 |
|---|---|---|
| `--workers N` | `4` | 並列プロセス数。macOS のディスク I/O 状態によっては `--workers 1` が安定 |
| `--missed-only` | off | 検知漏れ visit（`detected=0`）のフレームだけ生成 |
| `--limit N` | なし | この実行で最大 N 枚まで（分割バッチ用） |
| `--ingest` | off | ディスク上の既存サムネを DB に紐付けるだけで終了（中断分の救済） |

### 3. HTML ビューアを起動

```bash
uv run python -m nwcam_viewer.report
```

`cache/index.db` から単一の `report.html`（リポジトリルート直下に出力）を生成し、
ローカル HTTP サーバ（既定ポート 8765）で配信してブラウザを自動起動します。

- URL: `http://localhost:8765/report.html`
- **visit 単位でグループ表示**（visit ヘッダに時刻範囲・コマ数・ラベル内訳・detected/missed を表示）
- ハートビートは「Heartbeat」グループとしてまとめ、ヘッダのトグルで表示/非表示
- カメラ・JST 日付・ラベル・「漏れ visit のみ」でフィルタ、グループ単位でページネーション

主なオプション:

| オプション | 既定 | 説明 |
|---|---|---|
| `--port N` | `8765` | HTTP ポート。`0` で自動割当 |
| `--no-serve` | off | HTML を生成するだけでサーバは起動しない |
| `--thumb-side N` | `320` | サーバが配信する画像の短辺 px |
| `--thumb-quality N` | `65` | 配信 JPEG の品質（1–95） |

サーバを止めるには起動したターミナルで `Ctrl+C`、またはポートを使っているプロセスを kill します。

### 4.（任意）誤検知 PDF レポート

```bash
uv run python -m nwcam_viewer.false_report
```

**visit 中（ハートビート以外）に AI が `False` と判定したフレーム** をカメラごとに PDF へ
まとめます。各ページ 6 枚（3 列 × 2 行）配置、画像の下に JST 時刻・visit ID・検知状況を表示します。

- 出力先: `cache/false_report/<camera>_visit_false.pdf`
- `--out-dir <dir>` で出力先を変更可能
- Notion へはこの PDF をドラッグ＆ドロップで File ブロックとして貼り付けられます

---

## 画像ファイルを追加したときの手順

新しい日付の画像や新しいカメラを追加したときは、以下を順に実行します。

### A. 既存カメラに新しい日付を追加する場合

```bash
# 1. 画像ディレクトリに、新しい日付フォルダを追加で配置する
#    images/nw_kyoei-hirakata_<N>/<YYYYMMDD>/<HHMMSS>.<frac>_<Label>_[nil_nil_nil_nil].jpg
#    （命名規則・ディレクトリ階層を厳守。違反ファイルはスキップされます）

# 2. リポジトリルートで再インデックス
uv run python -m nwcam_viewer.indexer

# 3. サムネイル生成（冪等。新規追加分だけが処理される）
uv run python -m nwcam_viewer.thumbs

# 4. ビューアで確認
uv run python -m nwcam_viewer.report

# 5.（必要なら）PDF レポートを作り直す
uv run python -m nwcam_viewer.false_report
```

### B. 新しいカメラ（例: `nw_kyoei-hirakata_4`）を追加する場合

上記に加えて、**ステップ 2 の前に** `config.toml` の `data_roots` へ追記します。

```toml
data_roots = [
  "./images/nw_kyoei-hirakata_1",
  "./images/nw_kyoei-hirakata_2",
  "./images/nw_kyoei-hirakata_3",
  "./images/nw_kyoei-hirakata_4",   # ← 追記
]
```

画像は `images/nw_kyoei-hirakata_4/<YYYYMMDD>/...` に配置し、その後 A の手順 2 以降を
実行すれば、新カメラ分が取り込まれます。

### 補足

- **`indexer` は upsert 方式**です。同じファイルを再インデックスしても重複しません。ただし
  ファイルを削除・改名した場合は古い行が残ることがあるため、データを大きく入れ替えたときは
  `cache/index.db` を退避（リネーム）してから作り直すのが確実です。
- `thumbs` も `report` も DB の現在の内容に追従するので、`indexer` を流し直したら
  この 2 つも実行し直してください。
- **画像は `.gitignore` 済み** です（`images/` 配下は `.gitkeep` 以外すべて無視）。
  追加した画像が誤ってコミットされることはありません。

---

## 設定ファイル（config.toml）

| キー | 説明 |
|---|---|
| `data_roots` | カメラルートのリスト。リポジトリルートからの相対パスまたは絶対パス。表示順に並べる |
| `cache_dir` | インデックス DB・サムネイルの置き場（既定 `./cache`、`.gitignore` 済み） |
| `thumb_max_side` | サムネイル生成時の短辺ピクセル数（既定 480） |
| `thumb_quality` | サムネイル JPEG 品質 1–95（既定 70） |
| `tz_display` | 表示タイムゾーン（既定 `Asia/Tokyo`）。ファイル名は UTC なのでここで JST に変換 |
| `active_gap_threshold` | この秒数以下のギャップを「アクティブ撮影」と判定（現在の値は config.toml を参照） |

---

## ディレクトリ構成

```
nwcam_viewer/
├── README.md                ← 本ファイル
├── pyproject.toml            ← 依存定義（uv 管理）
├── uv.lock
├── config.toml               ← データルート・各種パラメータ
├── nwcam_viewer/             ← Python パッケージ
│   ├── indexer.py            ← ファイル → SQLite インデックス + visit 集約
│   ├── visits.py             ← 連続アクティブフレーム → visit への集約ロジック
│   ├── thumbs.py             ← サムネイル生成バッチ
│   ├── report.py             ← HTML ビューア生成 + HTTP サーバ（主要 UI）
│   ├── false_report.py       ← visit 中 False フレームの PDF レポート
│   ├── app.py                ← Streamlit GUI（補助。下記の注意参照）
│   ├── db.py                 ← DB 接続・スキーマ
│   └── config.py             ← config.toml ローダ
├── docs/                     ← 要件・設計ドキュメント
│   ├── requirements.md
│   ├── architecture.md
│   └── dev_plan.md
├── images/                   ← 画像配置先（中身は .gitignore 済み）
│   └── .gitkeep
└── cache/                    ← 生成物（.gitignore 済み）
    ├── index.db              ← SQLite インデックス
    ├── thumbs/               ← サムネイル
    └── false_report/         ← PDF レポート
```

詳しい背景・設計は [docs/requirements.md](docs/requirements.md) と
[docs/architecture.md](docs/architecture.md) を参照してください。

---

## 既知の落とし穴

- **画像を配置しないとフレーム 0 件になる**。clone 直後は `images/` が空なので、
  画像を配置してから `indexer` を実行してください。配置場所が違うと `indexer` が
  「not present yet — skipping」を出します。
- **`app.py`（Streamlit GUI）は macOS のメモリ・swap 状態によっては起動に失敗します。**
  通常は `report.py` の HTTP サーバ + 静的 HTML 方式を主経路としてください。
- **画像フォルダを VS Code などのエディタがインデキシングすると CPU を大量消費します。**
  ワークスペースから `images/nw_kyoei-hirakata_*/` を除外する設定を推奨します。
- **コマンドはリポジトリルートで実行する。** 必ず `config.toml` がある階層で
  `uv run python -m nwcam_viewer.indexer` のように実行してください。
  パッケージディレクトリ（`nwcam_viewer/nwcam_viewer/`）の中で実行するとモジュールが見つかりません。

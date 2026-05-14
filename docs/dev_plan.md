# nwcam_viewer 開発計画

最終更新: 2026-05-11

要件は [requirements.md](requirements.md)、設計は [architecture.md](architecture.md) を参照。本ドキュメントは「どの順番で何を作るか」を扱う。

## 全体方針

- **MVP優先**: Phase 3 までで「サムネを絞り込んで一覧で見る」が成立する状態を目指す。Timeline と連動は Phase 4–5 で乗せる。
- **各 Phase の完了基準を明確化**: 完了基準を満たすまで次フェーズに進まない。
- **各 Phase に *デモ手順* と *主なリスク*** を併記しておく。リスクは「想定される技術的・運用的な詰まり所」。

## Phase 0: セットアップ

| 項目 | 内容 |
|---|---|
| やること | `uv init`、`uv add streamlit pillow pandas plotly pydantic-settings tqdm`、`nwcam_viewer/` パッケージのスケルトン作成、`config.toml` 雛形、`.gitignore`（`cache/`, `*.db` を除外） |
| 完了基準 | `uv run streamlit hello` がブラウザで起動できる |
| デモ手順 | `cd nwcam_viewer && uv run streamlit hello` |
| リスク | 特になし（Streamlit/uv はクロスプラットフォームで安定） |

## Phase 1: インデクサ

| 項目 | 内容 |
|---|---|
| やること | `nwcam_viewer/indexer.py` を作る。`config.data_roots` を再帰スキャンし、`HHMMSS.<frac>_<Label>_[nil_nil_nil_nil].jpg` にマッチする画像を `frames` テーブルに upsert。`ts_utc` / `ts_jst` を計算して投入。**さらにカメラ単位で隣接ギャップから `is_active` を判定して投入**（architecture §4.3） |
| 完了基準 | 既存カメラ2の全ファイルが投入され、ランダム10枚で `ts_jst → datetime → 焼き込み時刻` が ±1秒以内で一致することを目視確認。加えて `SELECT count(*) FROM frames WHERE is_active=0` の **1日あたり件数が 77〜89 件**（要件 §2.4 のハートビート期待値）に収まっていることをサニティチェック |
| デモ手順 | `uv run python -m nwcam_viewer.indexer` → 標準出力で件数とアクティブ/アイドル比表示 → `sqlite3 cache/index.db "SELECT label,is_active,count(*) FROM frames GROUP BY label,is_active"` |
| リスク | 命名規則から外れた画像があった場合の挙動（スキップしてログ出力する方針）。`[nil_nil_nil_nil]` 以外の値が将来出てきたらどう扱うか（v1 はラベル抽出に影響しないので無視）。`active_gap_threshold` のデフォルト30秒はカメラ2の実測に基づく値で、カメラ3が違うトリガ間隔だった場合は要調整 |

## Phase 1.5: 訪問 (visits) 集約

| 項目 | 内容 |
|---|---|
| やること | `nwcam_viewer/visits.py` を新設。インデクサ実行時に `frames` の隣接ギャップから連続アクティブの塊を検出し、`visits` テーブルに DELETE → INSERT で書き戻す。`frames.visit_id` も同時に更新（architecture §4.3） |
| 完了基準 | カメラ2 / カメラ3 を再インデックスして `visits` テーブルが作られる。グラウンドトゥルース（5/11, 5/9, 5/8, 5/7, 5/2, 5/1 JST）と比較して**「検知数」が 6 日中 5 日以上で完全一致**することを確認 |
| デモ手順 | `uv run python -m nwcam_viewer.indexer` → `sqlite3 cache/index.db "SELECT jst_date, count(*) AS n, SUM(detected) AS det FROM visits GROUP BY jst_date ORDER BY jst_date"` |
| リスク | カメラ追加時にビジット集約だけ再実行したい場合の挙動（v1 はインデクサ実行毎に全カメラ再集約でOK）。閾値変更時の影響（ロバストなので±0.5%以内） |

## Phase 2: サムネ生成

| 項目 | 内容 |
|---|---|
| やること | `nwcam_viewer/thumbs.py` を作る。`frames` から未生成のものを拾い、Pillow で短辺 480px / q=70 にリサイズして `cache/thumbs/...` に保存、`thumb_path` を DB に書き戻す。**Pillow の `Image.draft()` でネイティブ縮小デコードを使う**（フル解像度デコード比 60倍高速） |
| 完了基準 | (緩和) **インフラとモード（通常 / `--missed-only` / `--limit N` / `--ingest`）が揃っており、disk 状況が良い時に走らせれば完走できる**こと。upfront で全件揃わなくても Phase 3 GUI 側で on-demand 補完できる前提 |
| デモ手順 | `uv run python -m nwcam_viewer.thumbs --missed-only` → 漏れ visit 分が優先的に生成される。`--ingest` で過去の中断分を DB に取り込み |
| 実装上の学び | <ul><li>**ThreadPool は不向き** (GIL とOS スケジューラ干渉で実測 8並列が単発の 1/30 に劣化)。**ProcessPool** が正解</li><li>Pillow の `Image.draft('RGB', (480, 480))` で JPEG をネイティブに縮小デコード → 840ms → 14ms/枚</li><li>**macOS の disk I/O が他要因（Spotlight / メモリスワップ）で逼迫すると単純な並列化では救えない** → ユーザ側でメモリ整理 or 時間を空けて batch 実行する運用</li></ul> |
| リスク | macOS Spotlight が新着大量ファイル（SCP 直後など）を indexing 中、または qemu/Docker などでメモリ逼迫している場合、batch 速度が 1/100 以下に落ちる。**`--missed-only` で漏れ visit (~800枚) だけ先に作る**運用が現実的 |

## Phase 3: Streamlit MVP（Gridのみ）

| 項目 | 内容 |
|---|---|
| やること | `nwcam_viewer/app.py` を作る。サイドバーに F1 のフィルタ群（カメラ・日付・ラベル・JST時刻範囲・**撮像モード(F1b、既定=アクティブのみ)**・ページサイズ）。メインにグリッド（`st.columns`）。サムネクリックで `st.dialog` 拡大、ファイル名・JST時刻・ラベル・モード併記 |
| 完了基準 | フィルタ各種が効く / 4,000件中のフィルタ→グリッド表示が **1秒以内**（N1）/ ページ送りが滑らか / **U6 シナリオ**（アクティブ帯の False+Ambiguous）が3クリック以内で出せる |
| デモ手順 | `uv run streamlit run nwcam_viewer/app.py` → U1（20260418 / False / 14:00-15:00 JST）→ U6（モード=アクティブ、ラベル=False+Ambiguous）で誤検知候補を一覧 |
| リスク | Streamlit の rerun コストが大きいと体感が悪い。`@st.cache_data` で SQL クエリ結果をキャッシュ |

## Phase 4: Timelineビュー

| 項目 | 内容 |
|---|---|
| やること | ビュー切替を実装。Timeline ビューでは Plotly のヒートマップ（X=JST時刻5分ビン、Y=日付、色=False比率 or 支配ラベル）を描画。判例（True=緑/False=赤/Ambiguous=黄）を凡例に表示。**アイドルハートビートは薄色 or 別レイヤで描画**して活動帯を視覚的に強調する |
| 完了基準 | ユースケース U3（夕方の挙動を期間横断で見たい）が一目で確認できる |
| デモ手順 | Timeline 切替→1週間分のラベル推移を眺める |
| リスク | Plotly ヒートマップの色マッピングが見づらい可能性。色覚多様性対応も検討（カラーパレットの選択） |

## Phase 5: Linked & Slideshow

| 項目 | 内容 |
|---|---|
| やること | F4 連動（Timeline で範囲ドラッグ → `st.session_state.time_range_jst` 更新 → Grid 自動絞り込み）、F5 スライドショー（自動送り間隔スライダー / 前次ボタン） |
| 完了基準 | U4 / U2 のシナリオが操作できる |
| デモ手順 | Timeline でドラッグ → Grid に切替えると絞り込まれている / Slideshow モードで自動送り |
| リスク | Streamlit の Plotly セレクションイベント（`on_select="rerun"`）の挙動がバージョンで変わりがち。動作確認は Phase 開始時に最新ドキュメントで再確認 |

## Phase 6: カメラ3対応 / 仕上げ

| 項目 | 内容 |
|---|---|
| やること | `config.data_roots` にカメラ3パスを追加→再スキャンで増分取り込み→サムネ増分生成。気になった性能箇所の最適化 |
| 完了基準 | カメラ3が GUI のフィルタに出てきて、両カメラ横断のタイムライン比較ができる（U5） |
| デモ手順 | SCP 完了後 `config.toml` を編集 → `uv run python -m nwcam_viewer.indexer` 再実行 → Streamlit を再読み込み |
| リスク | カメラ3のサイズによっては Phase 2 の並列度を上げる必要が出るかも。SCP 終了後にあらためてサイズ確認 |

## マイルストーン目安

| 区切り | 期待状態 |
|---|---|
| **Phase 3 完了 = MVP** | グリッド絞り込みで誤検知傾向を眺められる。ここでユーザに見せて要件の追加・修正を引き出す |
| **Phase 5 完了 = フル機能** | 要件 F1〜F6 が動く |
| **Phase 6 完了 = カメラ拡張対応** | F7 含む全機能 |

## 後回し（v2 以降）

- 人手によるラベル修正・編集インタフェース
- 複数同時利用 / 認証
- 本番サーバへのデプロイ
- 焼き込み時刻を OCR で読み取って `ts_utc` と整合性検証するツール（カメラ側クロックずれが疑われた場合の救済）
- 異常検知の自動ハイライト（False が急増する時間帯の自動マーキングなど）

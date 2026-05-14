"""Streamlit GUI MVP for nwcam viewer.

主目的: AI 検知漏れ visit（鉄ナビ未表示トラック）を画像で確認する。

レイアウト:
- サイドバー: カメラ・日付範囲・ラベル・時刻範囲・撮像モードの絞り込み
- タブ1 「検知漏れ Visit」(既定): 漏れ visit を一覧→選択でフレーム列表示
- タブ2 「フレーム検索」: フィルタによるグリッド表示

サムネは on-demand 生成。`cache/thumbs/...` に未保存ならその場で作成し
DB の `thumb_path` に書き戻す。
"""
from __future__ import annotations

import sqlite3
import sys
from datetime import date, datetime, timezone
from pathlib import Path

# streamlit run は __main__ で実行されるため、相対 import の代わりに sys.path 経由
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd
import streamlit as st
from PIL import Image, ImageOps

from nwcam_viewer.config import load_settings  # noqa: E402

JST_OFFSET_SEC = 9 * 3600


# --- セットアップ -------------------------------------------------------------


@st.cache_resource
def _bootstrap() -> tuple[sqlite3.Connection, Path, dict]:
    # config.toml はプロジェクトルート (app.py の親ディレクトリの親) に置く想定
    config_path = Path(__file__).resolve().parent.parent / "config.toml"
    settings, config_dir = load_settings(config_path)
    p = Path(settings.cache_dir)
    cache_dir = p.resolve() if p.is_absolute() else (config_dir / p).resolve()
    db_path = cache_dir / "index.db"
    if not db_path.exists():
        st.error(
            f"index.db not found at {db_path}. "
            "Run `uv run python -m nwcam_viewer.indexer` first."
        )
        st.stop()
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn, cache_dir, {
        "thumb_max_side": settings.thumb_max_side,
        "thumb_quality": settings.thumb_quality,
    }


CONN, CACHE_DIR, SETTINGS = _bootstrap()


# --- on-demand サムネ生成 -----------------------------------------------------


def get_thumb_path(camera: str, date_utc: str, fname: str, src_path: str) -> Path:
    """サムネが無ければ生成して返す。あれば即返す。"""
    dst = CACHE_DIR / "thumbs" / camera / date_utc / fname
    if dst.exists() and dst.stat().st_size > 0:
        return dst
    dst.parent.mkdir(parents=True, exist_ok=True)
    max_side = SETTINGS["thumb_max_side"]
    quality = SETTINGS["thumb_quality"]
    with Image.open(src_path) as img:
        img.draft("RGB", (max_side, max_side))
        img = ImageOps.exif_transpose(img)
        w, h = img.size
        if min(w, h) > max_side:
            scale = max_side / min(w, h)
            img = img.resize((round(w * scale), round(h * scale)), Image.Resampling.LANCZOS)
        img.convert("RGB").save(dst, format="JPEG", quality=quality, optimize=True)
    try:
        with CONN:
            CONN.execute(
                "UPDATE frames SET thumb_path = ? WHERE path = ?",
                (str(dst), src_path),
            )
    except sqlite3.Error:
        pass  # 表示は壊さない
    return dst


# --- クエリ -------------------------------------------------------------------


@st.cache_data(ttl=60)
def query_cameras() -> list[str]:
    return [r["camera"] for r in CONN.execute("SELECT DISTINCT camera FROM frames ORDER BY camera")]


@st.cache_data(ttl=60)
def query_jst_date_range() -> tuple[date, date]:
    row = CONN.execute(
        "SELECT MIN(jst_date) AS lo, MAX(jst_date) AS hi FROM visits"
    ).fetchone()
    if row["lo"] is None:
        today = date.today()
        return today, today
    return date.fromisoformat(row["lo"]), date.fromisoformat(row["hi"])


@st.cache_data(ttl=60, show_spinner=False)
def query_visits(
    cameras: tuple[str, ...],
    date_lo: date,
    date_hi: date,
    detected_filter: str,
) -> pd.DataFrame:
    """visits テーブルからフィルタ条件で取得。"""
    if not cameras:
        return pd.DataFrame()
    placeholders = ",".join(["?"] * len(cameras))
    where = [
        f"camera IN ({placeholders})",
        "jst_date >= ?",
        "jst_date <= ?",
    ]
    params: list = list(cameras) + [date_lo.isoformat(), date_hi.isoformat()]
    if detected_filter == "missed":
        where.append("detected = 0")
    elif detected_filter == "detected":
        where.append("detected = 1")
    sql = f"""
        SELECT camera, visit_id, jst_date,
               ts_start_jst, ts_end_jst,
               n_frames, n_true, n_false, n_ambiguous, detected
        FROM visits
        WHERE {' AND '.join(where)}
        ORDER BY ts_start_jst DESC
    """
    df = pd.read_sql_query(sql, CONN, params=params)
    if df.empty:
        return df
    df["jst_start"] = pd.to_datetime(df["ts_start_jst"], unit="s", utc=True).dt.tz_convert(None)
    df["jst_end"] = pd.to_datetime(df["ts_end_jst"], unit="s", utc=True).dt.tz_convert(None)
    df["duration_s"] = df["ts_end_jst"] - df["ts_start_jst"]
    df["status"] = df["detected"].map({1: "✓ 検知", 0: "✗ 漏れ"})
    return df


@st.cache_data(ttl=60, show_spinner=False)
def query_visit_frames(camera: str, visit_id: int) -> pd.DataFrame:
    df = pd.read_sql_query(
        """
        SELECT camera, date_utc, hhmmss_utc, ts_jst, label, path, fname, thumb_path
        FROM frames
        WHERE camera = ? AND visit_id = ?
        ORDER BY ts_utc
        """,
        CONN,
        params=(camera, visit_id),
    )
    if not df.empty:
        df["jst"] = pd.to_datetime(df["ts_jst"], unit="s", utc=True).dt.tz_convert(None)
    return df


@st.cache_data(ttl=60, show_spinner=False)
def query_frames(
    cameras: tuple[str, ...],
    date_lo: date,
    date_hi: date,
    labels: tuple[str, ...],
    time_lo: str,
    time_hi: str,
    mode: str,
    limit: int,
    offset: int,
) -> tuple[pd.DataFrame, int]:
    """フィルタ条件でフレームを取り出す。表示用と総件数を返す。"""
    if not cameras or not labels:
        return pd.DataFrame(), 0

    # JST 範囲を epoch に
    lo_ts = int(datetime.combine(date_lo, datetime.strptime(time_lo, "%H:%M").time()).replace(tzinfo=timezone.utc).timestamp())
    hi_ts = int(datetime.combine(date_hi, datetime.strptime(time_hi, "%H:%M").time()).replace(tzinfo=timezone.utc).timestamp()) + 60

    cam_q = ",".join(["?"] * len(cameras))
    lab_q = ",".join(["?"] * len(labels))
    where = [
        f"camera IN ({cam_q})",
        f"label IN ({lab_q})",
        "ts_jst >= ?",
        "ts_jst < ?",
    ]
    params: list = list(cameras) + list(labels) + [lo_ts, hi_ts]
    if mode == "active":
        where.append("is_active = 1")
    elif mode == "heartbeat":
        where.append("is_active = 0")

    base_where = " AND ".join(where)

    count_sql = f"SELECT count(*) AS n FROM frames WHERE {base_where}"
    total = CONN.execute(count_sql, params).fetchone()["n"]

    list_sql = f"""
        SELECT camera, date_utc, hhmmss_utc, ts_jst, label, is_active, path, fname, thumb_path
        FROM frames
        WHERE {base_where}
        ORDER BY ts_jst
        LIMIT ? OFFSET ?
    """
    df = pd.read_sql_query(list_sql, CONN, params=params + [limit, offset])
    if not df.empty:
        df["jst"] = pd.to_datetime(df["ts_jst"], unit="s", utc=True).dt.tz_convert(None)
    return df, total


# --- レンダリング ヘルパー -----------------------------------------------------


def render_frame_grid(df: pd.DataFrame, n_cols: int = 4) -> None:
    """フレーム DataFrame をグリッドに並べる。"""
    if df.empty:
        st.info("該当フレームなし")
        return
    cols = st.columns(n_cols)
    for i, row in df.reset_index(drop=True).iterrows():
        with cols[i % n_cols]:
            try:
                thumb = get_thumb_path(
                    row["camera"], row["date_utc"], row["fname"], row["path"]
                )
                caption_label = row.get("label", "?")
                caption_time = (
                    row["jst"].strftime("%m/%d %H:%M:%S")
                    if "jst" in row.index and pd.notna(row.get("jst"))
                    else ""
                )
                st.image(
                    str(thumb),
                    caption=f"{caption_label}  {caption_time}",
                    use_container_width=True,
                )
            except Exception as e:
                st.warning(f"{row.get('fname','?')}: {e}")


# --- サイドバー ---------------------------------------------------------------


cameras_all = query_cameras()
date_lo_min, date_hi_max = query_jst_date_range()

with st.sidebar:
    st.title("🔍 Filter")
    sel_cameras = st.multiselect(
        "カメラ",
        options=cameras_all,
        default=cameras_all,
    )
    sel_dates = st.date_input(
        "JST 日付範囲",
        value=(date_lo_min, date_hi_max),
        min_value=date_lo_min,
        max_value=date_hi_max,
    )
    if isinstance(sel_dates, tuple) and len(sel_dates) == 2:
        sel_date_lo, sel_date_hi = sel_dates
    else:
        sel_date_lo = sel_date_hi = sel_dates if not isinstance(sel_dates, tuple) else sel_dates[0]

    st.divider()
    st.caption("フレーム検索タブの追加フィルタ")

    sel_labels = st.multiselect(
        "ラベル",
        options=["True", "False", "Ambiguous"],
        default=["True", "False", "Ambiguous"],
    )
    sel_time_range = st.slider(
        "JST 時刻範囲",
        value=(datetime.strptime("00:00", "%H:%M").time(),
               datetime.strptime("23:59", "%H:%M").time()),
        step=pd.Timedelta(minutes=15).to_pytimedelta(),
        format="HH:mm",
    )
    sel_mode = st.radio(
        "撮像モード",
        options=["active", "heartbeat", "both"],
        index=0,
        horizontal=True,
        format_func=lambda x: {"active": "アクティブのみ", "heartbeat": "ハートビートのみ", "both": "両方"}[x],
    )
    sel_page_size = st.selectbox("ページサイズ", [16, 32, 64, 128], index=1)


# --- メイン: タブ --------------------------------------------------------------


st.title("📷 nwcam viewer")
st.caption(
    f"カメラ {len(cameras_all)} 台 / "
    f"frames: {CONN.execute('SELECT count(*) FROM frames').fetchone()['count(*)']:,} / "
    f"visits: {CONN.execute('SELECT count(*) FROM visits').fetchone()['count(*)']:,} "
    f"(うち漏れ: {CONN.execute('SELECT count(*) FROM visits WHERE detected=0').fetchone()['count(*)']:,})"
)

tab_missed, tab_visits, tab_frames = st.tabs(
    ["🚨 検知漏れ Visit", "📋 全 Visit", "🖼️ フレーム検索"]
)


# --- Tab 1: 検知漏れ visit -----------------------------------------------------


with tab_missed:
    st.subheader("検知漏れ visit (鉄ナビ未表示 = AI が True を 1 枚も出せなかった訪問)")
    visits_missed = query_visits(
        tuple(sel_cameras), sel_date_lo, sel_date_hi, "missed"
    )
    if visits_missed.empty:
        st.info("該当範囲に漏れ visit はありません 🎉")
    else:
        # 日別集計バー
        daily = (
            visits_missed.groupby("jst_date").size().reset_index(name="missed_count")
        )
        st.caption("日別 漏れ visit 件数")
        st.bar_chart(daily, x="jst_date", y="missed_count", height=180)

        st.caption(f"漏れ visit 一覧 ({len(visits_missed)} 件)")
        display_df = visits_missed[
            ["camera", "jst_date", "jst_start", "duration_s",
             "n_frames", "n_true", "n_false", "n_ambiguous"]
        ].copy()
        display_df["duration_s"] = display_df["duration_s"].astype(int)
        event = st.dataframe(
            display_df,
            use_container_width=True,
            height=300,
            on_select="rerun",
            selection_mode="single-row",
            hide_index=True,
            column_config={
                "jst_date": "JST日付",
                "jst_start": st.column_config.DatetimeColumn("開始(JST)", format="MM/DD HH:mm:ss"),
                "duration_s": st.column_config.NumberColumn("滞在秒", format="%d s"),
                "n_frames": "枚数",
                "n_true": "True",
                "n_false": "False",
                "n_ambiguous": "Ambig",
            },
        )

        sel_rows = event.selection.rows if hasattr(event, "selection") else []
        if sel_rows:
            i = sel_rows[0]
            v = visits_missed.iloc[i]
            st.divider()
            st.markdown(
                f"### Visit 詳細: **{v['camera']}** / "
                f"{v['jst_start'].strftime('%Y-%m-%d %H:%M:%S')} JST / "
                f"滞在 {int(v['duration_s'])}s / "
                f"{v['n_frames']}枚 (F:{v['n_false']} / A:{v['n_ambiguous']})"
            )
            frames = query_visit_frames(v["camera"], int(v["visit_id"]))
            render_frame_grid(frames, n_cols=4)
        else:
            st.caption("↑ 行を選択するとそのトラック visit のフレームを展開します")


# --- Tab 2: 全 visit -----------------------------------------------------------


with tab_visits:
    st.subheader("全 visit 一覧 (検知成功/漏れ含む)")
    detected_choice = st.radio(
        "検知状態", ["both", "detected", "missed"], index=0, horizontal=True,
        format_func=lambda x: {"both": "両方", "detected": "✓ 検知のみ", "missed": "✗ 漏れのみ"}[x],
        key="visits_tab_detected",
    )
    visits_all = query_visits(
        tuple(sel_cameras), sel_date_lo, sel_date_hi, detected_choice
    )
    if visits_all.empty:
        st.info("該当 visit なし")
    else:
        # 日別 detected/missed の積み上げ
        daily = visits_all.groupby(["jst_date", "status"]).size().reset_index(name="n")
        chart_df = daily.pivot(index="jst_date", columns="status", values="n").fillna(0)
        st.caption("日別 visit 件数 (検知/漏れ)")
        st.bar_chart(chart_df, height=200)

        display_df = visits_all[
            ["status", "camera", "jst_date", "jst_start", "duration_s",
             "n_frames", "n_true", "n_false", "n_ambiguous"]
        ].copy()
        display_df["duration_s"] = display_df["duration_s"].astype(int)
        event = st.dataframe(
            display_df,
            use_container_width=True,
            height=350,
            on_select="rerun",
            selection_mode="single-row",
            hide_index=True,
            column_config={
                "status": "判定",
                "jst_date": "JST日付",
                "jst_start": st.column_config.DatetimeColumn("開始(JST)", format="MM/DD HH:mm:ss"),
                "duration_s": st.column_config.NumberColumn("滞在秒", format="%d s"),
            },
        )

        sel_rows = event.selection.rows if hasattr(event, "selection") else []
        if sel_rows:
            i = sel_rows[0]
            v = visits_all.iloc[i]
            st.divider()
            st.markdown(
                f"### {v['status']} / **{v['camera']}** / "
                f"{v['jst_start'].strftime('%Y-%m-%d %H:%M:%S')} JST / "
                f"滞在 {int(v['duration_s'])}s / "
                f"{v['n_frames']}枚 (T:{v['n_true']} F:{v['n_false']} A:{v['n_ambiguous']})"
            )
            frames = query_visit_frames(v["camera"], int(v["visit_id"]))
            render_frame_grid(frames, n_cols=4)


# --- Tab 3: フレーム検索 -------------------------------------------------------


with tab_frames:
    st.subheader("フレーム検索 (サイドバーの全フィルタ反映)")
    if not sel_labels:
        st.warning("ラベルを少なくとも 1 つ選択してください")
    elif not sel_cameras:
        st.warning("カメラを少なくとも 1 つ選択してください")
    else:
        if "frames_page" not in st.session_state:
            st.session_state.frames_page = 0
        page = st.session_state.frames_page

        df, total = query_frames(
            tuple(sel_cameras),
            sel_date_lo,
            sel_date_hi,
            tuple(sel_labels),
            sel_time_range[0].strftime("%H:%M"),
            sel_time_range[1].strftime("%H:%M"),
            sel_mode,
            sel_page_size,
            page * sel_page_size,
        )

        n_pages = max(1, (total + sel_page_size - 1) // sel_page_size)
        c1, c2, c3 = st.columns([1, 3, 1])
        with c1:
            if st.button("← 前ページ", disabled=(page == 0), use_container_width=True):
                st.session_state.frames_page = max(0, page - 1)
                st.rerun()
        with c2:
            st.markdown(
                f"<div style='text-align:center'>{total:,} 件 / "
                f"{page + 1} / {n_pages} ページ</div>",
                unsafe_allow_html=True,
            )
        with c3:
            if st.button(
                "次ページ →",
                disabled=(page >= n_pages - 1),
                use_container_width=True,
            ):
                st.session_state.frames_page = min(n_pages - 1, page + 1)
                st.rerun()

        render_frame_grid(df, n_cols=4)

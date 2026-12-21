from flask import Flask, render_template, jsonify, request, redirect, url_for, make_response, send_file, abort, session, flash
import secrets
from datetime import datetime, timezone, timedelta
import time
import threading
import calendar as calendar_module
import re
import traceback
import json
import uuid
import sqlite3
import io
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import jpholiday

import requests
from bs4 import BeautifulSoup

app = Flask(__name__)
# 録音管理画面の設定：運用前に必ず自分だけが知る値へ変更してください。
RECORDING_ADMIN_PASSWORD = "Meigen123"
FLASK_SESSION_SECRET = "nidc2i39nfow19dnocms269"
app.secret_key = FLASK_SESSION_SECRET
# 管理者ログインをブラウザ終了後も維持する（ログアウト操作またはCookie削除まで）
app.permanent_session_lifetime = timedelta(days=3650)


# ==================================================
# アクセス解析（Neon PostgreSQL）
# ==================================================

import os
from contextlib import contextmanager
import psycopg2
from psycopg2.extras import DictCursor

PAGE_ANALYTICS_LABELS = {
    "home": "ホーム", "special_timetable": "特別時間割", "schedule": "時間割",
    "timetable_page": "駅時刻表", "train_detail": "列車時刻表", "settings": "設定",
    "operation_page": "時刻表", "calendar_page": "カレンダー", "more_page": "その他",
    "map_page": "地図", "range_page": "範囲表", "winter_assignment_page": "冬休みの課題", "line_page": "路線",
    "roster_page": "名簿", "recording_page": "録音", "quiz_page": "クイズ",
    "vote_page": "投票",
    "stamp_page": "スタンプ", "video_page": "動画", "calculator_page": "電卓",
    "calculator_history_page": "電卓履歴", "unit_converter_page": "単位変換",
    "admin_dashboard": "管理者用ページ", "form_page": "アンケート", "clock page": "時計", "database page": "データベース"
}


class AnalyticsConnection:
    """psycopg2接続をSQLiteに近い execute / fetch 形式で扱う。"""
    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, params=None):
        cursor = self.connection.cursor()
        cursor.execute(query, params or ())
        return cursor


@contextmanager
def analytics_connect():
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        raise RuntimeError("Renderの環境変数 DATABASE_URL が設定されていません。")
    raw_connection = psycopg2.connect(
        database_url, connect_timeout=10, cursor_factory=DictCursor
    )
    try:
        yield AnalyticsConnection(raw_connection)
        raw_connection.commit()
    except Exception:
        raw_connection.rollback()
        raise
    finally:
        raw_connection.close()


def init_analytics_db():
    with analytics_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS page_views (
                id BIGSERIAL PRIMARY KEY,
                page TEXT NOT NULL,
                visited_at TEXT NOT NULL,
                visitor_id TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS button_clicks (
                id BIGSERIAL PRIMARY KEY,
                page TEXT NOT NULL,
                button TEXT NOT NULL,
                clicked_at TEXT NOT NULL,
                visitor_id TEXT
            )
        """)
        # 既存テーブルにも利用者ID列を追加（既存データは保持）
        for table in ("page_views", "button_clicks"):
            columns = {
                row["column_name"]
                for row in conn.execute(
                    """SELECT column_name FROM information_schema.columns
                       WHERE table_schema = current_schema() AND table_name = %s""",
                    (table,),
                ).fetchall()
            }
            if "visitor_id" not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN visitor_id TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_page_views_visitor ON page_views(visitor_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_page_views_page ON page_views(page)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_button_clicks_visitor ON button_clicks(visitor_id)")
        # 全利用者で共有する投票の選択肢・投票記録
        conn.execute("""
            CREATE TABLE IF NOT EXISTS vote_options (
                id BIGSERIAL PRIMARY KEY,
                option_text TEXT NOT NULL UNIQUE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                created_by TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS vote_records (
                id BIGSERIAL PRIMARY KEY,
                option_id BIGINT NOT NULL REFERENCES vote_options(id) ON DELETE CASCADE,
                visitor_id TEXT NOT NULL,
                vote_date DATE NOT NULL,
                voted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        # 旧仕様の「1日1回」制約を解除し、複数回投票できるようにする
        conn.execute("""
            ALTER TABLE vote_records
            DROP CONSTRAINT IF EXISTS vote_records_visitor_id_vote_date_key
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vote_records_option ON vote_records(option_id)")


def analytics_page_name(endpoint):
    if endpoint == "timetable_page":
        station = request.args.get("station", "").strip()
        line_id = request.args.get("line", "") or selected_route()
        line_name = TIMETABLE_LINE_CONFIG.get(line_id, {}).get("name", "時刻表")
        if station:
            return f"{line_name} {station}駅時刻表"
        return f"時刻表（{line_name}・駅未選択）"
    if endpoint == "train_detail":
        train_number = (request.view_args or {}).get("train_number", "")
        if train_number:
            return f"{str(train_number).rstrip(chr(77))}M 列車時刻表"
        return "列車時刻表"
    if endpoint in PAGE_ANALYTICS_LABELS:
        return PAGE_ANALYTICS_LABELS[endpoint]
    return (endpoint or "不明").replace("_", " ")


@app.context_processor
def inject_analytics_page_name():
    return {"analytics_current_page": analytics_page_name(request.endpoint)}


def analytics_owner_excluded():
    return bool(session.get("recording_admin_authenticated"))


def analytics_now():
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")


def analytics_get_visitor_id():
    cached = request.environ.get("meigen_analytics_visitor_id")
    if cached:
        return cached
    value = request.cookies.get("myHomeAnalyticsVisitor", "")
    try:
        value = str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        value = str(uuid.uuid4())
    request.environ["meigen_analytics_visitor_id"] = value
    return value


def analytics_set_visitor_cookie(response, visitor_id):
    response.set_cookie(
        "myHomeAnalyticsVisitor", visitor_id,
        max_age=60 * 60 * 24 * 730,
        httponly=True, samesite="Lax", secure=request.is_secure,
    )
    return response


init_analytics_db()


@app.after_request
def record_analytics_page_view(response):
    endpoint = request.endpoint or ""
    should_track = (
        request.method == "GET"
        and response.status_code < 400
        and response.mimetype == "text/html"
        and not endpoint.startswith("static")
        and not endpoint.startswith("api_")
        and endpoint not in {"recording_admin_login", "recording_admin_logout", "analytics_page"}
        and not analytics_owner_excluded()
    )
    if should_track:
        visitor_id = analytics_get_visitor_id()
        try:
            with analytics_connect() as conn:
                conn.execute(
                    "INSERT INTO page_views (page, visited_at, visitor_id) VALUES (%s, %s, %s)",
                    (analytics_page_name(endpoint), analytics_now(), visitor_id),
                )
        except Exception:
            app.logger.exception("アクセス解析（ページ）の記録に失敗しました")
        analytics_set_visitor_cookie(response, visitor_id)
    return response


@app.route("/api/analytics/click", methods=["POST"])
def analytics_record_click():
    if analytics_owner_excluded():
        return jsonify({"ok": True, "ignored": True})
    data = request.get_json(silent=True) or {}
    page = str(data.get("page", "不明")).strip()[:80] or "不明"
    button = str(data.get("button", "名称未設定")).strip()[:120] or "名称未設定"
    if page in {"管理者用ページ", "アクセス解析"}:
        return jsonify({"ok": True, "ignored": True})
    visitor_id = analytics_get_visitor_id()
    try:
        with analytics_connect() as conn:
            conn.execute(
                "INSERT INTO button_clicks (page, button, clicked_at, visitor_id) VALUES (%s, %s, %s, %s)",
                (page, button, analytics_now(), visitor_id),
            )
        response = jsonify({"ok": True})
        return analytics_set_visitor_cookie(response, visitor_id)
    except Exception:
        app.logger.exception("アクセス解析（クリック）の記録に失敗しました")
        return jsonify({"ok": False}), 500


@app.route("/admin/analytics", methods=["GET", "POST"])
def analytics_page():
    if not session.get("recording_admin_authenticated"):
        return redirect(url_for("recording_admin_login", next=url_for("analytics_page")))
    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "delete_visitor":
            visitor_id = request.form.get("visitor_id", "").strip()
            if visitor_id:
                with analytics_connect() as conn:
                    page_result = conn.execute(
                        "DELETE FROM page_views WHERE visitor_id = %s", (visitor_id,)
                    )
                    click_result = conn.execute(
                        "DELETE FROM button_clicks WHERE visitor_id = %s", (visitor_id,)
                    )
                deleted_total = page_result.rowcount + click_result.rowcount
                flash(
                    f"利用者 #{visitor_id[:8]} のアクセス履歴・クリック履歴を削除しました。"
                    if deleted_total else "該当する利用者の履歴は見つかりませんでした。"
                )
            return redirect(url_for(
                "analytics_page",
                period=request.form.get("period", "all")
                if request.form.get("period") in {"all", "today"} else "all"
            ))
        if action == "reset":
            with analytics_connect() as conn:
                conn.execute("DELETE FROM page_views")
                conn.execute("DELETE FROM button_clicks")
            flash("アクセス解析データをリセットしました。")
            return redirect(url_for("analytics_page"))

    period = request.args.get("period", "all")
    if period not in {"all", "today"}:
        period = "all"
    today_start = datetime.now(JST).strftime("%Y-%m-%d") + " 00:00:00"
    page_where = "WHERE visited_at >= %s" if period == "today" else ""
    click_where = "WHERE clicked_at >= %s" if period == "today" else ""
    page_params = (today_start,) if period == "today" else ()
    click_params = (today_start,) if period == "today" else ()

    with analytics_connect() as conn:
        total_views = conn.execute(
            f"SELECT COUNT(*) FROM page_views {page_where}", page_params
        ).fetchone()[0]
        total_clicks = conn.execute(
            f"SELECT COUNT(*) FROM button_clicks {click_where}", click_params
        ).fetchone()[0]
        visitor_count = conn.execute(
            f"SELECT COUNT(DISTINCT visitor_id) FROM page_views {page_where} "
            + ("AND" if page_where else "WHERE") + " visitor_id IS NOT NULL",
            page_params,
        ).fetchone()[0]
        page_rows = conn.execute(f"""
            SELECT page, COUNT(*) AS count, COUNT(DISTINCT visitor_id) AS visitors
            FROM page_views {page_where} GROUP BY page ORDER BY count DESC, page
        """, page_params).fetchall()
        click_rows = conn.execute(f"""
            SELECT page, button, COUNT(*) AS count, COUNT(DISTINCT visitor_id) AS visitors
            FROM button_clicks {click_where} GROUP BY page, button
            ORDER BY count DESC, page, button
        """, click_params).fetchall()
        visitor_click_rows = conn.execute(f"""
            SELECT visitor_id, COUNT(*) AS clicks, MAX(clicked_at) AS last_clicked,
                   STRING_AGG(DISTINCT page || '：' || button, ',') AS buttons
            FROM button_clicks {click_where}
            {"AND" if click_where else "WHERE"} visitor_id IS NOT NULL
            GROUP BY visitor_id ORDER BY last_clicked DESC
        """, click_params).fetchall()
        recent_rows = conn.execute(f"""
            SELECT page, visited_at, visitor_id FROM page_views {page_where}
            ORDER BY id DESC
        """, page_params).fetchall()
        recent_click_rows = conn.execute(f"""
            SELECT page, button, clicked_at, visitor_id FROM button_clicks {click_where}
            ORDER BY id DESC
        """, click_params).fetchall()
        visitor_rows = conn.execute(f"""
            SELECT pv.visitor_id,
                   COUNT(DISTINCT pv.id) AS visits,
                   COUNT(DISTINCT bc.id) AS clicks,
                   MAX(pv.visited_at) AS last_seen,
                   STRING_AGG(DISTINCT pv.page, ',') AS pages
            FROM page_views pv
            LEFT JOIN button_clicks bc ON bc.visitor_id = pv.visitor_id
                {"AND bc.clicked_at >= %s" if period == "today" else ""}
            {"WHERE pv.visited_at >= %s AND pv.visitor_id IS NOT NULL" if period == "today" else "WHERE pv.visitor_id IS NOT NULL"}
            GROUP BY pv.visitor_id ORDER BY last_seen DESC
        """, ((today_start, today_start) if period == "today" else ())).fetchall()
    return render_template(
        "analytics.html",
        total_views=total_views,
        total_clicks=total_clicks,
        visitor_count=visitor_count,
        page_rows=page_rows,
        click_rows=click_rows,
        visitor_click_rows=visitor_click_rows,
        recent_rows=recent_rows,
        recent_click_rows=recent_click_rows,
        visitor_rows=visitor_rows,
        period=period,
    )

JST = timezone(timedelta(hours=9))
WEEKDAYS = ["月曜日", "火曜日", "水曜日", "木曜日", "金曜日"]


# ==================================================
# 時間割
# ==================================================

CLASS_SCHEDULES = {
    "1組": {
        "月曜日": ["文学国語", "コミⅡ", "情報Ⅰ", "保健", "日本史/世界史", "数学ⅡBC", "論理国語"],
        "火曜日": ["数学ⅡBC", "数学ⅡBC", "日本史/世界史", "地理総合", "体育", "コミⅡ", "化学基礎"],
        "水曜日": ["古典探究", "情報Ⅰ", "数学ⅡBC", "論理表現Ⅱ", "総探", "総探"],
        "木曜日": ["地理総合", "数学ⅡBC", "論理国語", "論理表現Ⅱ", "コミⅡ", "体育", "日本史/世界史"],
        "金曜日": ["文学国語", "古典探究", "化学基礎", "日本史/世界史", "コミⅡ", "数学ⅡBC", "LHR"],
    },
    "2組": {
        "月曜日": ["論理国語", "コミⅡ", "文学国語", "情報Ⅰ", "日本史/世界史", "数学ⅡBC", "化学基礎"],
        "火曜日": ["数学ⅡBC", "数学ⅡBC", "日本史/世界史", "古典探究", "体育", "コミⅡ", "文学国語"],
        "水曜日": ["地理総合", "古典探究", "数学ⅡBC", "論理表現Ⅱ", "総探", "総探"],
        "木曜日": ["化学基礎", "数学ⅡBC", "保健", "論理表現Ⅱ", "コミⅡ", "体育", "日本史/世界史"],
        "金曜日": ["情報Ⅰ", "地理総合", "論理国語", "日本史/世界史", "コミⅡ", "数学ⅡBC", "LHR"],
    },
    "3組": {
        "月曜日": ["数学ⅡBC", "保健", "論理国語", "文学探究A", "コミⅡ", "化学基礎", "地理総合"],
        "火曜日": ["地理総合", "生物/物理", "コミⅡ", "数学ⅡBC", "情報Ⅰ", "体育", "化学基礎"],
        "水曜日": ["数学ⅡBC", "地理総合", "論理表現Ⅱ", "化学基礎", "総探", "総探"],
        "木曜日": ["化学基礎", "コミⅡ", "文学探究A", "体育", "数学ⅡBC", "生物/物理", "論理国語"],
        "金曜日": ["数学ⅡBC", "数学ⅡBC", "論理表現Ⅱ", "コミⅡ", "生物/物理", "情報Ⅰ", "LHR"],
    },
    "4組": {
        "月曜日": ["数学ⅡBC", "論理国語", "化学基礎", "地理総合", "コミⅡ", "文学探究A", "保健"],
        "火曜日": ["生物/物理", "情報Ⅰ", "コミⅡ", "数学ⅡBC", "文学探究A", "体育", "地理総合"],
        "水曜日": ["数学ⅡBC", "化学基礎", "論理表現Ⅱ", "情報Ⅰ", "総探", "総探"],
        "木曜日": ["論理国語", "コミⅡ", "地理総合", "体育", "数学ⅡBC", "化学基礎", "生物/物理"],
        "金曜日": ["数学ⅡBC", "数学ⅡBC", "論理表現Ⅱ", "コミⅡ", "化学基礎", "生物/物理", "LHR"],
    },
}

CLASS_NAMES = list(CLASS_SCHEDULES.keys())

# 日付ごとの特別時間割（アプリと同じフォルダのJSONに保存）
SPECIAL_SCHEDULE_FILE = Path(__file__).resolve().parent / "special_schedule.json"

def load_special_schedule():
    try:
        data = json.loads(SPECIAL_SCHEDULE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}

def save_special_schedule(data):
    SPECIAL_SCHEDULE_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


# ==================================================
# 路線・天気の設定
# ==================================================

ROUTE_OPTIONS = {
    "tohoku_shinkansen": "東北新幹線",
    "ryomo": "両毛線",
    "utsunomiya": "JR宇都宮線",
    "ueno_tokyo": "上野東京ライン",
    "shonan_shinjuku": "湘南新宿ライン",
    "tobu_skytree": "東武スカイツリーライン",
    "tobu_nikko": "東武日光線",
    "tobu_utsunomiya": "東武宇都宮線",
    "tobu_isesaki": "東武伊勢崎線",
    "tobu_sano": "東武佐野線",
}

WEATHER_OPTIONS = {
    "utsunomiya": "宇都宮市",
    "oyama": "小山市",
    "tochigi": "栃木市",
    "sano": "佐野市",
    "ashikaga": "足利市",
}


# ==================================================
# 運行情報の設定
# ==================================================

OPERATION_SOURCE_URL = "https://transit.yahoo.co.jp/diainfo/area/4"

OPERATION_SOURCE_URLS = {
    "tohoku_shinkansen": "https://transit.yahoo.co.jp/diainfo/1/0",
    "utsunomiya": "https://transit.yahoo.co.jp/diainfo/46/46",
    "ueno_tokyo": "https://transit.yahoo.co.jp/diainfo/627/0",
    "shonan_shinjuku": "https://transit.yahoo.co.jp/diainfo/25/0",
    "ryomo": "https://transit.yahoo.co.jp/diainfo/168/0",
    "tobu_nikko": "https://transit.yahoo.co.jp/diainfo/80/0",
    "tobu_skytree": "https://transit.yahoo.co.jp/diainfo/77/0",
    "tobu_utsunomiya": "https://transit.yahoo.co.jp/diainfo/169/0",
    "tobu_isesaki": "https://transit.yahoo.co.jp/diainfo/639/0",
    "tobu_sano": "https://transit.yahoo.co.jp/diainfo/172/0",
}

OPERATION_ROUTE_MATCHES = {
    "tohoku_shinkansen": ("東北新幹線",),
    "utsunomiya": (
        "宇都宮線[東京～宇都宮]",
        "宇都宮線[東京〜宇都宮]",
        "宇都宮線",
    ),
    "ueno_tokyo": ("上野東京ライン",),
    "shonan_shinjuku": ("湘南新宿ライン",),
    "ryomo": ("両毛線",),
    "tobu_nikko": (
        "東武日光線[南栗橋～東武日光]",
        "東武日光線[南栗橋〜東武日光]",
        "東武日光線",
    ),
    "tobu_skytree": ("東武スカイツリーライン",),
    "tobu_utsunomiya": ("東武宇都宮線",),
    "tobu_isesaki": (
        "東武伊勢崎線[久喜～伊勢崎]",
        "東武伊勢崎線[久喜〜伊勢崎]",
        "東武伊勢崎線",
        "東武スカイツリーライン",
    ),
    "tobu_sano": ("東武佐野線",),
}

OPERATION_CACHE = {}
OPERATION_CACHE_SECONDS = 50

OPERATION_ALERT_CACHE = {
    "cached_at": 0,
    "data": [],
}
OPERATION_ALERT_CACHE_SECONDS = 50

OPERATION_LOCK = threading.Lock()


# ==================================================
# 学校行事
# ==================================================

SCHOOL_EVENTS = [
    {"date": "2026-4-27", "title": "内科検診", "detail": ""},
    {"date": "2026-4-29", "title": "水①～⑤授業", "detail": ""},
    {"date": "2026-4-29", "title": "⑤授業参観", "detail": ""},
    {"date": "2026-4-29", "title": "PTA総会", "detail": ""},
    {"date": "2026-4-30", "title": "新体力テスト･身体計測", "detail": ""},
    {"date": "2026-4-30", "title": "交通安全教室", "detail": ""},
    {"date": "2026-4-30", "title": "生徒総会", "detail": ""},
    {"date": "2026-5-1", "title": "PTA総会代休", "detail": ""},
    {"date": "2026-5-2", "title": "吹奏楽部第18回定期演奏会", "detail": ""},
    {"date": "2026-5-2", "title": "吹奏楽部第18回定期演奏会", "detail": ""},
    {"date": "2026-5-7", "title": "いじめ･教育相談アンケート", "detail": ""},
    {"date": "2026-5-9", "title": "自習室空調工事", "detail": ""},
    {"date": "2026-5-10", "title": "自習室空調工事", "detail": ""},
    {"date": "2026-5-12", "title": "眼科検診", "detail": ""},
    {"date": "2026-5-12", "title": "腎臓健診1次2次(該当者)", "detail": ""},
    {"date": "2026-5-15", "title": "授業①②", "detail": ""},
    {"date": "2026-5-15", "title": "創立記念式典", "detail": ""},
    {"date": "2026-5-15", "title": "創立記念講演会⑤⑥", "detail": ""},
    {"date": "2026-5-16", "title": "自習室空調工事", "detail": ""},
    {"date": "2026-5-16", "title": "第2回PTA本部委員会", "detail": ""},
    {"date": "2026-5-17", "title": "自習室空調工事(全停電)", "detail": ""},
    {"date": "2026-5-19", "title": "1学期中間試験(1日目)", "detail": ""},
    {"date": "2026-5-20", "title": "1学期中間試験(2日目)", "detail": ""},
    {"date": "2026-5-21", "title": "1学期中間試験(3日目)", "detail": ""},
    {"date": "2026-5-22", "title": "学校公開代休", "detail": ""},
    {"date": "2026-5-24", "title": "学校公開", "detail": ""},
    {"date": "2026-5-26", "title": "大学SG講座⑤⑥", "detail": ""},
    {"date": "2026-5-26", "title": "職員会議", "detail": ""},
    {"date": "2026-5-27", "title": "歯科検診❶(午前)", "detail": ""},
    {"date": "2026-6-1", "title": "いじめ･教育相談アンケート", "detail": ""},
    {"date": "2026-6-1", "title": "運動会準備⑦", "detail": ""},
    {"date": "2026-6-2", "title": "旭城大運動会", "detail": ""},
    {"date": "2026-6-3", "title": "臨時休校", "detail": ""},
    {"date": "2026-6-4", "title": "歯科検診❷", "detail": ""},
    {"date": "2026-6-5", "title": "腎臓健診2次(該当者)", "detail": ""},
    {"date": "2026-6-10", "title": "40分授業", "detail": ""},
    {"date": "2026-6-10", "title": "リーダーズシンポジウム", "detail": ""},
    {"date": "2026-6-11", "title": "耳鼻科検診❶", "detail": ""},
    {"date": "2026-6-18", "title": "耳鼻科検診❷", "detail": ""},
    {"date": "2026-6-19", "title": "第2回教科主任会", "detail": ""},
    {"date": "2026-6-24", "title": "職員会議", "detail": ""},
    {"date": "2026-6-29", "title": "1学期期末試験(1日目)", "detail": ""},
    {"date": "2026-6-30", "title": "1学期期末試験(2日目)", "detail": ""},
    {"date": "2026-7-1", "title": "1学期期末試験(3日目)", "detail": ""},
    {"date": "2026-7-2", "title": "1学期期末試験(4日目)", "detail": ""},
    {"date": "2026-7-3", "title": "フィールドワーク", "detail": ""},
    {"date": "2026-7-4", "title": "進研模試", "detail": ""},
    {"date": "2026-7-7", "title": "第3回PTA本部役員会", "detail": ""},
    {"date": "2026-7-9", "title": "学校運営協議会", "detail": ""},
    {"date": "2026-7-10", "title": "第1回授業評価アンケート", "detail": ""},
    {"date": "2026-7-11", "title": "土曜講座❷", "detail": ""},
    {"date": "2026-7-13", "title": "生徒会立会演説会", "detail": ""},
    {"date": "2026-7-13", "title": "成績個票", "detail": ""},
    {"date": "2026-7-15", "title": "木曜日課", "detail": ""},
    {"date": "2026-7-16", "title": "水曜日課", "detail": ""},
    {"date": "2026-7-16", "title": "職員会議", "detail": ""},
    {"date": "2026-7-21", "title": "1学期終業式", "detail": ""},
    {"date": "2026-7-22", "title": "前期課外", "detail": ""},
    {"date": "2026-7-23", "title": "前期課外", "detail": ""},
    {"date": "2026-7-24", "title": "前期課外", "detail": ""},
    {"date": "2026-7-27", "title": "前期課外", "detail": ""},
    {"date": "2026-7-28", "title": "前期課外", "detail": ""},
    {"date": "2026-7-29", "title": "東北大学オープンキャンパス", "detail": ""},
    {"date": "2026-7-30", "title": "東北大学オープンキャンパス", "detail": ""},
    {"date": "2026-7-31", "title": "前期課外", "detail": ""},
    {"date": "2026-8-6", "title": "新潟大学オープンキャンパス", "detail": ""},
    {"date": "2026-8-8", "title": "栃木県吹奏楽コンクール", "detail": ""},
    {"date": "2026-8-12", "title": "学校閉庁日", "detail": ""},
    {"date": "2026-8-13", "title": "学校閉庁日", "detail": ""},
    {"date": "2026-8-14", "title": "学校閉庁日", "detail": ""},
    {"date": "2026-8-18", "title": "後期課外(1日目)", "detail": ""},
    {"date": "2026-8-18", "title": "卒業生との交流会", "detail": ""},
    {"date": "2026-8-19", "title": "後期課外(2日目)", "detail": ""},
    {"date": "2026-8-20", "title": "1日体験学習", "detail": ""},
    {"date": "2026-8-21", "title": "後期課外(3日目)", "detail": ""},
    {"date": "2026-8-22", "title": "全統記述模試", "detail": ""},
    {"date": "2026-8-26", "title": "2学期始業式", "detail": ""},
    {"date": "2026-8-26", "title": "いじめ･教育相談アンケート", "detail": ""},
    {"date": "2026-8-26", "title": "旭城祭準備(午後)", "detail": ""},
    {"date": "2026-8-26", "title": "職員会議", "detail": ""},
    {"date": "2026-8-27", "title": "旭城祭準備 授業なし", "detail": ""},
    {"date": "2026-8-28", "title": "旭城祭 開祭式", "detail": ""},
    {"date": "2026-8-28", "title": "旭城祭 校内公開", "detail": ""},
    {"date": "2026-8-29", "title": "旭城祭 一般公開", "detail": ""},
    {"date": "2026-8-31", "title": "旭城祭 代休", "detail": ""},
    {"date": "2026-9-1", "title": "定期試験日課", "detail": ""},
    {"date": "2026-9-1", "title": "旭城祭 閉祭式", "detail": ""},
    {"date": "2026-9-2", "title": "定期試験日課", "detail": ""},
    {"date": "2026-9-3", "title": "定期試験日課", "detail": ""},
    {"date": "2026-9-4", "title": "定期試験日課", "detail": ""},
    {"date": "2026-9-4", "title": "性教育講話⑦", "detail": ""},
    {"date": "2026-9-8", "title": "第4回教科主任会", "detail": ""},
    {"date": "2026-9-10", "title": "実力テスト(1日目)", "detail": ""},
    {"date": "2026-9-11", "title": "実力テスト(2日目)", "detail": ""},
    {"date": "2026-9-12", "title": "土曜講座❸", "detail": ""},
    {"date": "2026-9-16", "title": "職員会議", "detail": ""},
    {"date": "2026-9-18", "title": "保護者会", "detail": ""},
    {"date": "2026-10-7", "title": "2学期中間試験(1日目)", "detail": ""},
    {"date": "2026-10-8", "title": "2学期中間試験(2日目)", "detail": ""},
    {"date": "2026-10-9", "title": "2学期中間試験(3日目)", "detail": ""},
    {"date": "2026-10-13", "title": "午前中授業", "detail": ""},
    {"date": "2026-10-14", "title": "修学旅行(1日目)", "detail": ""},
    {"date": "2026-10-15", "title": "修学旅行(2日目)", "detail": ""},
    {"date": "2026-10-16", "title": "修学旅行(3日目)", "detail": ""},
    {"date": "2026-10-17", "title": "修学旅行(4日目)", "detail": ""},
    {"date": "2026-10-19", "title": "代休", "detail": ""},
    {"date": "2026-10-27", "title": "心肺蘇生講習会", "detail": ""},
    {"date": "2026-10-28", "title": "⑤⑥SG大学講座", "detail": ""},
    {"date": "2026-10-28", "title": "第4回教科主任会", "detail": ""},
    {"date": "2026-10-29", "title": "40分授業", "detail": ""},
    {"date": "2026-10-30", "title": "進研模試(放課後)", "detail": ""},
    {"date": "2026-10-31", "title": "進研模試", "detail": ""},
    {"date": "2026-11-02", "title": "いじめ・教育相談アンケート", "detail": ""},
    {"date": "2026-11-04", "title": "⑤⑥講演会", "detail": ""},
    {"date": "2026-11-11", "title": "職員会議", "detail": ""},
    {"date": "2026-11-13", "title": "旭城駅伝大会", "detail": ""},
    {"date": "2026-11-17", "title": "旭城駅伝大会 予備日", "detail": ""},
    {"date": "2026-11-24", "title": "2学期期末試験 1日目", "detail": ""},
    {"date": "2026-11-25", "title": "2学期期末試験 2日目", "detail": ""},
    {"date": "2026-11-26", "title": "2学期期末試験 3日目", "detail": ""},
    {"date": "2026-11-27", "title": "2学期期末試験 4日目", "detail": ""},
    {"date": "2026-11-28", "title": "第6回教科主任会", "detail": ""},
    {"date": "2026-12-01", "title": "いじめ・教育相談アンケート", "detail": ""},
    {"date": "2026-12-04", "title": "第2回授業評価アンケート", "detail": ""},
    {"date": "2026-12-11", "title": "芸術鑑賞会(大平文化会館)", "detail": ""},
    {"date": "2026-12-12", "title": "土曜講座❹", "detail": ""},
    {"date": "2026-12-15", "title": "献血", "detail": ""},
    {"date": "2026-12-16", "title": "第7回教科主任会", "detail": ""},
    {"date": "2026-12-16", "title": "職員会議", "detail": ""},
    {"date": "2026-12-18", "title": "代休", "detail": ""},
    {"date": "2026-12-19", "title": "課題研究発表会(午前)", "detail": ""},
    {"date": "2026-12-19", "title": "人権教育(午後)", "detail": ""},
    {"date": "2026-12-21", "title": "10:20登校(3時間目から)", "detail": ""},
    {"date": "2026-12-22", "title": "授業変更あり", "detail": ""},
    {"date": "2026-12-23", "title": "終業式", "detail": ""},
    {"date": "2027-1-8", "title": "始業式", "detail": ""},
    {"date": "2027-1-12", "title": "実力テストAM(理社)", "detail": ""},
    {"date": "2027-1-13", "title": "実力テスト(英数国)", "detail": ""},
    {"date": "2027-1-15", "title": "進研模試(放課後)", "detail": ""},
    {"date": "2027-1-16", "title": "進研模試", "detail": ""},
    {"date": "2027-1-19", "title": "授業変更(月⑥⑦･木⑤⑥⑦･火⑥⑦)", "detail": ""},
]


# ==================================================
# 共通設定
# ==================================================

def selected_appearance():
    value = request.cookies.get("myHomeAppearance", "system")
    return value if value in ("light", "dark", "system") else "system"


@app.context_processor
def inject_appearance():
    return {"appearance": selected_appearance()}




def selected_class():
    value = request.cookies.get("myHomeClass")
    return value if value in CLASS_SCHEDULES else None


def selected_route():
    value = request.cookies.get("myHomeRoute", "ryomo")
    return value if value in ROUTE_OPTIONS else "ryomo"


def selected_weather_place():
    value = request.cookies.get("myHomeWeather", "sano")
    if value == "current_location":
        return value if selected_use_current_location() else "sano"
    return value if value in WEATHER_OPTIONS else "sano"


def selected_use_current_location():
    """現在地利用のサイト内設定。初期状態は許可しない。"""
    return request.cookies.get("myHomeUseLocation", "no") == "yes"


def filtered_events(now):
    """ホームの「今週の予定」用に学校行事・祝日・個人予定をまとめる。"""
    start = now.date()
    end = start + timedelta(days=7)
    result = []

    # 学校行事（青）
    for event in SCHOOL_EVENTS:
        try:
            event_date = datetime.strptime(event["date"], "%Y-%m-%d").date()
        except (ValueError, TypeError, KeyError):
            continue

        if start <= event_date <= end:
            result.append({
                **event,
                "date": event_date.isoformat(),
                "kind": "school",
                "event_color": "#077AE3",
                "text_color": "#0563B5",
            })

    # 日本の祝日（赤）
    day = start
    while day <= end:
        holiday_name = jpholiday.is_holiday_name(day)
        if holiday_name:
            result.append({
                "date": day.isoformat(),
                "title": holiday_name,
                "detail": "",
                "kind": "holiday",
                "event_color": "#E53935",
                "text_color": "#C62828",
            })
        day += timedelta(days=1)

    # ユーザーがカレンダーで追加した予定（設定した色）
    personal_events = load_personal_events()  # 既存データは全員共通のまま
    for event in personal_events:
        try:
            event_date = datetime.strptime(event["date"], "%Y-%m-%d").date()
        except (ValueError, TypeError, KeyError):
            continue

        if not start <= event_date <= end:
            continue

        color_key = event.get("color", "blue")
        if color_key not in PERSONAL_EVENT_COLORS:
            color_key = "blue"
        result.append({
            **event,
            "date": event_date.isoformat(),
            "kind": "personal",
            "color": color_key,
            "event_color": PERSONAL_EVENT_COLORS[color_key],
            "text_color": PERSONAL_EVENT_TEXT_COLORS[color_key],
        })

    # 日付順。同じ日は祝日→学校行事→個人予定の順で表示する。
    priority = {"holiday": 0, "school": 1, "personal": 2}
    return sorted(
        result,
        key=lambda item: (item["date"], priority.get(item.get("kind"), 9)),
    )


def _normalise_text(value):
    return " ".join(
        (value or "")
        .replace("\u3000", " ")
        .replace("\xa0", " ")
        .split()
    )


def _normalise_route_name(value):
    """路線名比較用。空白・全角半角の違いを整える。"""
    value = _normalise_text(value)
    value = value.replace("〜", "～")
    value = value.replace("－", "～")
    value = value.replace("−", "～")
    return value.strip()


def _operation_result(route_key, ok, status, detail, source_url):
    return {
        "ok": ok,
        "route": ROUTE_OPTIONS.get(route_key, "路線"),
        "status": status,
        "detail": detail,
        "updated_at": datetime.now(JST).strftime("%H:%M"),
        "source_url": source_url,
    }


# ==================================================
# ホーム
# ==================================================

@app.route("/")
def home():
    now = datetime.now(JST)
    day_offset = max(-3650, min(request.args.get("day_offset", default=0, type=int), 3650))
    selected_day = now + timedelta(days=day_offset)
    weekday = WEEKDAYS[selected_day.weekday()] if selected_day.weekday() < 5 else ("土曜日" if selected_day.weekday() == 5 else "日曜日")
    class_name = selected_class(); weather_place = selected_weather_place()
    key = selected_day.strftime("%Y-%m-%d"); entry = load_special_schedule().get(key, {})
    mode = entry.get("__mode__", "") if isinstance(entry, dict) else ""
    message = entry.get("__message__", "") if isinstance(entry, dict) else ""
    is_holiday = jpholiday.is_holiday(selected_day.date())
    lessons = entry.get(class_name, CLASS_SCHEDULES.get(class_name, {}).get(weekday, [])) if class_name and isinstance(entry, dict) else []
    if is_holiday or mode in ("no_class", "special_message"): lessons = []
    elif mode == "timetable" and class_name: lessons = entry.get(class_name, [])
    is_special_schedule = bool(mode or (class_name and isinstance(entry, dict) and class_name in entry))
    return render_template("index.html", day_offset=day_offset, weekday=weekday, today_lessons=lessons,
        is_holiday=is_holiday, is_special_schedule=is_special_schedule, special_day_mode=mode, special_day_message=message,
        events=filtered_events(now), today=f"{selected_day.year}年{selected_day.month}月{selected_day.day}日",
        schedule_date_label=f"{selected_day.month}/{selected_day.day}({'月火水木金土日'[selected_day.weekday()]})",
        clock_date_label=f"{selected_day.year}年{selected_day.month}月{selected_day.day}日({'月火水木金土日'[selected_day.weekday()]})",
        class_name=class_name, class_names=CLASS_NAMES, weekday_short="月火水木金土日"[selected_day.weekday()],
        weather_place=weather_place, weather_label=("現在地" if weather_place == "current_location" else WEATHER_OPTIONS[weather_place]), railway_label=ROUTE_OPTIONS[selected_route()], use_current_location=selected_use_current_location())

@app.route("/special-timetable", methods=["GET", "POST"])
def special_schedule():
    if not session.get("recording_admin_authenticated"):
        return redirect(url_for("recording_admin_login", next=url_for("special_schedule")))
    selected_date = request.values.get("date", datetime.now(JST).strftime("%Y-%m-%d"))
    try: target_day = datetime.strptime(selected_date, "%Y-%m-%d").date()
    except ValueError:
        target_day = datetime.now(JST).date(); selected_date = target_day.strftime("%Y-%m-%d")
    is_weekday = target_day.weekday() < 5 and not jpholiday.is_holiday(target_day); data = load_special_schedule(); class_name = selected_class()
    if request.method == "POST":
        if request.form.get("action") == "reset":
            data.pop(selected_date, None)
            save_special_schedule(data)
            return redirect(url_for("special_schedule", date=selected_date, reset=1))
        mode = request.form.get("mode", "timetable")
        if mode not in ("timetable", "no_class", "special_message"): mode = "timetable"
        class_name = request.form.get("class_name", "")
        if class_name not in CLASS_SCHEDULES: class_name = selected_class()
        entry = data.setdefault(selected_date, {}); entry["__mode__"] = mode
        if mode == "timetable" and class_name:
            entry[class_name] = [request.form.get(f"period_{i}", "").strip()[:40] for i in range(1, 8)]
        elif mode == "special_message": entry["__message__"] = request.form.get("message", "").strip()[:120] or "今日は特別な予定です"
        else: entry.pop("__message__", None)
        save_special_schedule(data)
        return redirect(url_for("special_schedule", date=selected_date, saved=1))
    entry = data.get(selected_date, {})
    mode = entry.get("__mode__", "timetable") if isinstance(entry, dict) else "timetable"
    lessons = entry.get(class_name, []) if class_name and isinstance(entry, dict) else []; lessons = (lessons + [""] * 7)[:7]
    return render_template("special_schedule.html", date=selected_date, class_name=class_name, class_names=CLASS_NAMES,
        lessons=lessons, mode=mode, message=entry.get("__message__", "") if isinstance(entry, dict) else "",
        is_weekday=is_weekday, saved=request.args.get("saved") == "1", reset=request.args.get("reset") == "1")

@app.route("/clock")
def clock_page():
    return render_template(
        "clock.html",
        weather_place=selected_weather_place(),
        railway_label=ROUTE_OPTIONS[selected_route()],
    )


# 週間時間割
# ==================================================

@app.route("/schedule", methods=["GET"])
def schedule():
    requested_class = request.args.get("class_name", "")

    class_name = (
        requested_class
        if requested_class in CLASS_SCHEDULES
        else selected_class()
    )

    return render_template(
        "schedule.html",
        schedule=CLASS_SCHEDULES.get(class_name, {}) if class_name else {},
        weekdays=WEEKDAYS,
        class_name=class_name,
        class_names=CLASS_NAMES,
    )




# ==================================================
# 両毛線時刻表
# ==================================================

TIMETABLE_STATIONS = {
    "小山": {
        "en": "Oyama",
        "上り": {"direction_label": "栃木･佐野･高崎方面", "platform": "6･8番線"},
    },
    "思川": {
        "en": "Omoigawa",
        "上り": {"direction_label": "栃木･佐野･高崎方面", "platform": "1番線"},
        "下り": {"direction_label": "小山方面", "platform": "2番線"},
    },
    "栃木": {
        "en": "Tochigi",
        "上り": {"direction_label": "佐野･足利･高崎方面", "platform": "2番線"},
        "下り": {"direction_label": "小山方面", "platform": "1番線"},
    },
    "大平下": {
        "en": "Ōhirashita",
        "上り": {"direction_label": "佐野･足利･高崎方面", "platform": ""},
        "下り": {"direction_label": "栃木･小山方面", "platform": ""},
    },
    "岩舟": {
        "en": "Iwafune",
        "上り": {"direction_label": "佐野･足利･高崎方面", "platform": "2･3番線"},
        "下り": {"direction_label": "栃木･小山方面", "platform": "1番線"},
    },
    "佐野": {
        "en": "Sano",
        "上り": {"direction_label": "足利･桐生･高崎方面", "platform": "1番線"},
        "下り": {"direction_label": "栃木･小山方面", "platform": "2番線"},
    },
    "富田": {
        "en": "Tomita",
        "上り": {"direction_label": "足利･桐生･高崎方面", "platform": "1番線"},
        "下り": {"direction_label": "佐野･栃木･小山方面", "platform": "2番線"},
    },
    "あしかがフラワーパーク": {
        "en": "Ashikaga Flower Park",
        "上り": {"direction_label": "足利･桐生･高崎方面", "platform": ""},
        "下り": {"direction_label": "栃木･小山･東京方面", "platform": ""},
    },
    "足利": {
        "en": "Ashikaga",
        "上り": {"direction_label": "桐生･前橋･高崎方面", "platform": "2番線"},
        "下り": {"direction_label": "佐野･栃木･小山方面", "platform": "1番線"},
    },
    "山前": {
        "en": "Yamamae",
        "上り": {"direction_label": "桐生･前橋･高崎方面", "platform": "1番線"},
        "下り": {"direction_label": "足利･佐野･小山方面", "platform": "2･3番線"},
    },
    "小俣": {
        "en": "Omata",
        "上り": {"direction_label": "桐生･前橋･高崎方面", "platform": "1番線"},
        "下り": {"direction_label": "足利･佐野･小山方面", "platform": "2番線"},
    },
    # 列車詳細ページから全停車駅の時刻表へ移動できるように追加
    "桐生": {
        "en": "Kiryu",
        "上り": {"direction_label": "前橋･高崎方面", "platform": ""},
        "下り": {"direction_label": "足利･佐野･小山方面", "platform": ""},
    },
    "岩宿": {
        "en": "Iwajuku",
        "上り": {"direction_label": "前橋･高崎方面", "platform": ""},
        "下り": {"direction_label": "桐生･小山方面", "platform": ""},
    },
    "国定": {
        "en": "Kunisada",
        "上り": {"direction_label": "前橋･高崎方面", "platform": ""},
        "下り": {"direction_label": "桐生･小山方面", "platform": ""},
    },
    "伊勢崎": {
        "en": "Isesaki",
        "上り": {"direction_label": "前橋･高崎方面", "platform": ""},
        "下り": {"direction_label": "桐生･小山方面", "platform": ""},
    },
    "駒形": {
        "en": "Komagata",
        "上り": {"direction_label": "前橋･高崎方面", "platform": ""},
        "下り": {"direction_label": "伊勢崎･桐生･小山方面", "platform": ""},
    },
    "前橋大島": {
        "en": "Maebashi-Oshima",
        "上り": {"direction_label": "前橋･高崎方面", "platform": ""},
        "下り": {"direction_label": "伊勢崎･桐生･小山方面", "platform": ""},
    },
    "前橋": {
        "en": "Maebashi",
        "上り": {"direction_label": "新前橋･高崎方面", "platform": ""},
        "下り": {"direction_label": "伊勢崎･桐生･小山方面", "platform": ""},
    },
    "新前橋": {
        "en": "Shin-Maebashi",
        "上り": {"direction_label": "高崎方面", "platform": ""},
        "下り": {"direction_label": "前橋･伊勢崎･小山方面", "platform": ""},
    },
    "井野": {
        "en": "Ino",
        "上り": {"direction_label": "高崎方面", "platform": ""},
        "下り": {"direction_label": "新前橋･小山方面", "platform": ""},
    },
    "高崎問屋町": {
        "en": "Takasaki-Tonyamachi",
        "上り": {"direction_label": "高崎方面", "platform": ""},
        "下り": {"direction_label": "新前橋･小山方面", "platform": ""},
    },
    "高崎": {
        "en": "Takasaki",
        "上り": {"direction_label": "終点・高崎方面", "platform": ""},
        "下り": {"direction_label": "新前橋･小山方面", "platform": ""},
    },
}

# JR宇都宮線（東京～小山～宇都宮）の駅情報
UTSUNOMIYA_TIMETABLE_STATIONS = {
    "東京": {"en": "Tōkyō", "下り": {"direction_label": "上野･大宮･小山･宇都宮方面", "platform": ""}},
    "上野": {"en": "Ueno", "上り": {"direction_label": "東京方面", "platform": ""}, "下り": {"direction_label": "大宮･小山･宇都宮方面", "platform": ""}},
    "尾久": {"en": "Oku", "上り": {"direction_label": "上野･東京方面", "platform": ""}, "下り": {"direction_label": "大宮･小山･宇都宮方面", "platform": ""}},
    "赤羽": {"en": "Akabane", "上り": {"direction_label": "上野･東京方面", "platform": ""}, "下り": {"direction_label": "大宮･小山･宇都宮方面", "platform": ""}},
    "浦和": {"en": "Urawa", "上り": {"direction_label": "赤羽･上野･東京方面", "platform": ""}, "下り": {"direction_label": "大宮･小山･宇都宮方面", "platform": ""}},
    "さいたま新都心": {"en": "Saitama-Shintoshin", "上り": {"direction_label": "浦和･上野･東京方面", "platform": ""}, "下り": {"direction_label": "大宮･小山･宇都宮方面", "platform": ""}},
    "大宮": {"en": "Ōmiya", "上り": {"direction_label": "浦和･上野･東京方面", "platform": ""}, "下り": {"direction_label": "小山･宇都宮方面", "platform": ""}},
    "土呂": {"en": "Toro", "上り": {"direction_label": "大宮･上野･東京方面", "platform": ""}, "下り": {"direction_label": "小山･宇都宮方面", "platform": ""}},
    "東大宮": {"en": "Higashi-Ōmiya", "上り": {"direction_label": "大宮･上野･東京方面", "platform": ""}, "下り": {"direction_label": "小山･宇都宮方面", "platform": ""}},
    "蓮田": {"en": "Hasuda", "上り": {"direction_label": "大宮･上野･東京方面", "platform": ""}, "下り": {"direction_label": "小山･宇都宮方面", "platform": ""}},
    "白岡": {"en": "Shiraoka", "上り": {"direction_label": "大宮･上野･東京方面", "platform": ""}, "下り": {"direction_label": "小山･宇都宮方面", "platform": ""}},
    "新白岡": {"en": "Shin-Shiraoka", "上り": {"direction_label": "大宮･上野･東京方面", "platform": ""}, "下り": {"direction_label": "小山･宇都宮方面", "platform": ""}},
    "久喜": {"en": "Kuki", "上り": {"direction_label": "大宮･上野･東京方面", "platform": ""}, "下り": {"direction_label": "小山･宇都宮方面", "platform": ""}},
    "東鷲宮": {"en": "Higashi-Washinomiya", "上り": {"direction_label": "久喜･大宮･東京方面", "platform": ""}, "下り": {"direction_label": "古河･小山･宇都宮方面", "platform": ""}},
    "栗橋": {"en": "Kurihashi", "上り": {"direction_label": "久喜･大宮･東京方面", "platform": ""}, "下り": {"direction_label": "古河･小山･宇都宮方面", "platform": ""}},
    "古河": {"en": "Koga", "上り": {"direction_label": "久喜･大宮･東京方面", "platform": ""}, "下り": {"direction_label": "野木･小山･宇都宮方面", "platform": ""}},
    "野木": {"en": "Nogi", "上り": {"direction_label": "古河･大宮･東京方面", "platform": ""}, "下り": {"direction_label": "小山･宇都宮方面", "platform": ""}},
    "間々田": {"en": "Mamada", "上り": {"direction_label": "古河･大宮･東京方面", "platform": ""}, "下り": {"direction_label": "小山･宇都宮方面", "platform": ""}},
    "小山": {"en": "Oyama", "上り": {"direction_label": "古河･大宮･上野･東京方面", "platform": ""}, "下り": {"direction_label": "小金井･宇都宮方面", "platform": ""}},
    "小金井": {"en": "Koganei", "上り": {"direction_label": "小山･大宮･東京方面", "platform": ""}, "下り": {"direction_label": "自治医大･宇都宮方面", "platform": ""}},
    "自治医大": {"en": "Jichi Medical University", "上り": {"direction_label": "小山･大宮･東京方面", "platform": ""}, "下り": {"direction_label": "石橋･宇都宮方面", "platform": ""}},
    "石橋": {"en": "Ishibashi", "上り": {"direction_label": "小山･大宮･東京方面", "platform": ""}, "下り": {"direction_label": "雀宮･宇都宮方面", "platform": ""}},
    "雀宮": {"en": "Suzumenomiya", "上り": {"direction_label": "石橋･小山･東京方面", "platform": ""}, "下り": {"direction_label": "宇都宮方面", "platform": ""}},
    "宇都宮": {"en": "Utsunomiya", "上り": {"direction_label": "小山･大宮･東京方面", "platform": ""}},
    "黒磯": {"en": "Kuroiso", "上り": {"direction_label": "那須塩原･宇都宮･小金井方面", "platform": "1"}},
    "那須塩原": {"en": "Nasushiobara", "上り": {"direction_label": "宇都宮･小金井方面", "platform": "9"}},
    "西那須野": {"en": "Nishi-Nasuno", "上り": {"direction_label": "宇都宮･小金井方面", "platform": ""}},
    "野崎": {"en": "Nozaki", "上り": {"direction_label": "宇都宮･小金井方面", "platform": ""}},
    "矢板": {"en": "Yaita", "上り": {"direction_label": "宇都宮･小金井方面", "platform": "3"}},
    "片岡": {"en": "Kataoka", "上り": {"direction_label": "宇都宮･小金井方面", "platform": ""}},
    "蒲須坂": {"en": "Kamasusaka", "上り": {"direction_label": "宇都宮･小金井方面", "platform": ""}},
    "氏家": {"en": "Ujiie", "上り": {"direction_label": "宇都宮･小金井方面", "platform": "1"}},
    "宝積寺": {"en": "Hoshakuji", "上り": {"direction_label": "宇都宮･小金井方面", "platform": "2"}},
    "岡本": {"en": "Okamoto", "上り": {"direction_label": "宇都宮･小金井方面", "platform": ""}},
}

# 路線選択で使う全駅の英語表記。
STATION_ENGLISH_NAMES = {
    "宇都宮": "Utsunomiya", "雀宮": "Suzumenomiya", "石橋": "Ishibashi", "自治医大": "Jichi Medical University",
    "小金井": "Koganei", "小山": "Oyama", "間々田": "Mamada", "野木": "Nogi", "古河": "Koga",
    "栗橋": "Kurihashi", "東鷲宮": "Higashi-Washinomiya", "久喜": "Kuki", "新白岡": "Shin-Shiraoka",
    "白岡": "Shiraoka", "蓮田": "Hasuda", "東大宮": "Higashi-Ōmiya", "土呂": "Toro", "大宮": "Ōmiya",
    "浦和": "Urawa", "赤羽": "Akabane", "池袋": "Ikebukuro", "新宿": "Shinjuku", "渋谷": "Shibuya",
    "恵比寿": "Ebisu", "大崎": "Ōsaki", "西大井": "Nishi-ōi", "武蔵小杉": "Musashi-Kosugi",
    "新川崎": "Shin-Kawasaki", "横浜": "Yokohama", "保土ケ谷": "Hodogaya", "東戸塚": "Higashi-Totsuka",
    "戸塚": "Totsuka", "大船": "Ōfuna", "北鎌倉": "Kita-Kamakura", "鎌倉": "Kamakura", "逗子": "Zushi",
    "黒磯": "Kuroiso", "那須塩原": "Nasushiobara", "西那須野": "Nishi-Nasuno", "野崎": "Nozaki", "矢板": "Yaita", "片岡": "Kataoka", "蒲須坂": "Kamasusaka", "氏家": "Ujiie", "宝積寺": "Hoshakuji", "岡本": "Okamoto",
    "東京": "Tōkyō", "上野": "Ueno", "尾久": "Oku", "さいたま新都心": "Saitama-Shintoshin",
    "新橋": "Shimbashi", "品川": "Shinagawa", "川崎": "Kawasaki", "藤沢": "Fujisawa", "辻堂": "Tsujidō",
    "茅ケ崎": "Chigasaki", "平塚": "Hiratsuka", "大磯": "Ōiso", "二宮": "Ninomiya", "国府津": "Kōzu",
    "鴨宮": "Kamonomiya", "小田原": "Odawara", "早川": "Hayakawa", "根府川": "Nebukawa", "真鶴": "Manazuru",
    "湯河原": "Yugawara", "熱海": "Atami", "東武動物公園": "Tobu-dobutsu-koen", "姫宮": "Himemiya",
    "北春日部": "Kita-kasukabe", "春日部": "Kasukabe", "一ノ割": "Ichinowari", "武里": "Takesato",
    "せんげん台": "Sengendai", "大袋": "Obukuro", "北越谷": "Kita-koshigaya", "越谷": "Koshigaya",
    "新越谷": "Shin-koshigaya", "蒲生": "Gamo", "新田": "Shinden", "獨協大学前": "Dokkyodaigakumae",
    "草加": "Soka", "谷塚": "Yatsuka", "竹ノ塚": "Takenotsuka", "西新井": "Nishiarai", "梅島": "Umejima",
    "五反野": "Gotanno", "小菅": "Kosuge", "北千住": "Kita-senju", "牛田": "Ushida", "堀切": "Horikiri",
    "鐘ケ淵": "Kane-ga-fuchi", "東向島": "Higashi-mukojima", "曳舟": "Hikifune", "押上": "Oshiage",
    "とうきょうスカイツリー": "TOKYO SKYTREE", "浅草": "Asakusa", "杉戸高野台": "Sugito-takanodai",
    "幸手": "Satte", "南栗橋": "Minami-kurihashi", "新古河": "Shin-koga", "柳生": "Yagyu",
    "板倉東洋大前": "Itakura-toyodaimae", "藤岡": "Fujioka", "静和": "Shizuwa", "新大平下": "Shin-ohirashita",
    "栃木": "Tochigi", "新栃木": "Shin-tochigi", "合戦場": "Kassemba", "家中": "Ienaka",
    "東武金崎": "Tobu-kanasaki", "楡木": "Niregi", "樅山": "Momiyama", "新鹿沼": "Shin-kanuma",
    "北鹿沼": "Kita-kanuma", "板荷": "Itaga", "下小代": "Shimo-goshiro", "明神": "Myojin",
    "下今市": "Shimo-imaichi", "上今市": "Kami-imaichi", "東武日光": "Tobu-nikko", "会津田島": "Aizu-Tajima", "会津高原尾瀬口": "Aizu-Kogen-Ozeguchi",
    "上三依塩原温泉口": "Kamimiyori-Shiobara-Onsenguchi", "中三依温泉": "Nakamiyori-Onsen",
    "湯西川温泉": "Yunishigawa-Onsen", "川治湯元": "Kawaji-Yumoto", "川治温泉": "Kawaji-Onsen",
    "龍王峡": "Ryūōkyō", "新藤原": "Shin-Fujiwara", "鬼怒川公園": "Kinugawa-Koen",
    "鬼怒川温泉": "Kinugawa-Onsen", "東武ワールドスクウェア": "Tobu World Square",
    "小佐越": "Kosagoe", "新高徳": "Shin-Takatoku", "大桑": "Ōkuwa", "大谷向": "Daiya-Muko",
    "野州平川": "Yashu-hirakawa",
    "野州大塚": "Yashu-otsuka", "壬生": "Mibu", "国谷": "Kuniya", "おもちゃのまち": "Omochanomachi",
    "安塚": "Yasuzuka", "西川田": "Nishikawada", "江曽島": "Esojima", "南宇都宮": "Minami-utsunomiya",
    "東武宇都宮": "Tobu-utsunomiya", "和戸": "Wado", "鷲宮": "Washinomiya", "花崎": "Hanasaki",
    "加須": "Kazo", "南羽生": "Minami-hanyu", "羽生": "Hanyu", "川俣": "Kawamata",
    "茂林寺前": "Morinjimae", "館林": "Tatebayashi", "多々良": "Tatara", "県": "Agata",
    "福居": "Fukui", "東武和泉": "Tobu-izumi", "足利市": "Ashikagashi", "野州山辺": "Yashu-yamabe",
    "韮川": "Nigawa", "太田": "Ota", "渡瀬": "Watase", "田島": "Tajima", "佐野市": "Sanoshi",
    "佐野": "Sano", "堀米": "Horigome", "吉水": "Yoshimizu", "田沼": "Tanuma", "多田": "Tada", "葛生": "Kuzu",
    "思川": "Omoigawa", "大平下": "Ōhirashita", "岩舟": "Iwafune", "富田": "Tomita",
    "あしかがフラワーパーク": "Ashikaga Flower Park", "足利": "Ashikaga", "山前": "Yamamae", "小俣": "Omata",
}

# 運行情報ページの時刻表路線選択。駅は指定区間内を路線順に掲載。
def _make_route_stations(names):
    result = {}
    for index, name in enumerate(names):
        result[name] = {
            "en": STATION_ENGLISH_NAMES.get(name, name),
            "上り": {"direction_label": names[max(0, index - 1)] + "方面", "platform": ""},
            "下り": {"direction_label": names[min(len(names) - 1, index + 1)] + "方面", "platform": ""},
        }
    if names:
        result[names[0]].pop("上り", None)
        result[names[-1]].pop("下り", None)
    return result

# 上野東京ライン用は東京→宇都宮の順で保持し、路線表示時に反転して宇都宮→熱海にする。
UTL_STATIONS = list(reversed(list(UTSUNOMIYA_TIMETABLE_STATIONS.keys())))
UTL_STATIONS_REVERSED = list(reversed(UTL_STATIONS))
# JR宇都宮線：駅選択では宇都宮→東京の順に表示する。
UTSUNOMIYA_TIMETABLE_STATIONS = dict(reversed(list(UTSUNOMIYA_TIMETABLE_STATIONS.items())))

# 上野東京ライン：宇都宮～東京～熱海（東海道線内の各駅）
UTL_TOKAIDO = ["東京", "新橋", "品川", "川崎", "横浜", "戸塚", "大船", "藤沢", "辻堂", "茅ケ崎", "平塚", "大磯", "二宮", "国府津", "鴨宮", "小田原", "早川", "根府川", "真鶴", "湯河原", "熱海"]
# 湘南新宿ライン：宇都宮～逗子（普通列車の停車駅を路線順に掲載）
SHONAN_STATIONS = [
    "宇都宮", "雀宮", "石橋", "自治医大", "小金井", "小山",
    "間々田", "野木", "古河", "栗橋", "東鷲宮", "久喜",
    "新白岡", "白岡", "蓮田", "東大宮", "土呂", "大宮",
    "浦和", "赤羽", "池袋", "新宿", "渋谷", "恵比寿", "大崎",
    "西大井", "武蔵小杉", "新川崎", "横浜", "保土ケ谷",
    "東戸塚", "戸塚", "大船", "北鎌倉", "鎌倉", "逗子",
]
SKYTREE_STATIONS = ["東武動物公園", "姫宮", "北春日部", "春日部", "一ノ割", "武里", "せんげん台", "大袋", "北越谷", "越谷", "新越谷", "蒲生", "新田", "獨協大学前", "草加", "谷塚", "竹ノ塚", "西新井", "梅島", "五反野", "小菅", "北千住", "牛田", "堀切", "鐘ケ淵", "東向島", "曳舟", "押上", "とうきょうスカイツリー", "浅草"]
NIKKO_STATIONS = ["東武動物公園", "杉戸高野台", "幸手", "南栗橋", "栗橋", "新古河", "柳生", "板倉東洋大前", "藤岡", "静和", "新大平下", "栃木", "新栃木", "合戦場", "家中", "東武金崎", "楡木", "樅山", "新鹿沼", "北鹿沼", "板荷", "下小代", "明神", "下今市", "上今市", "東武日光"]
KINUGAWA_STATIONS = ["浅草", "とうきょうスカイツリー", "曳舟", "北千住", "春日部", "南栗橋", "栗橋", "新古河", "柳生", "板倉東洋大前", "藤岡", "静和", "新大平下", "栃木", "新栃木", "合戦場", "家中", "東武金崎", "楡木", "樅山", "新鹿沼", "北鹿沼", "板荷", "下小代", "明神", "下今市", "大谷向", "大桑", "新高徳", "小佐越", "東武ワールドスクウェア", "鬼怒川温泉", "鬼怒川公園", "新藤原", "龍王峡", "川治温泉", "川治湯元", "湯西川温泉", "中三依温泉", "上三依塩原温泉口", "会津高原尾瀬口", "会津田島"]
UTSUNOMIYA_TOHBU_STATIONS = ["栃木", "新栃木", "野州平川", "野州大塚", "壬生", "国谷", "おもちゃのまち", "安塚", "西川田", "江曽島", "南宇都宮", "東武宇都宮"]
ISESAKI_STATIONS = ["東武動物公園", "和戸", "久喜", "鷲宮", "花崎", "加須", "南羽生", "羽生", "川俣", "茂林寺前", "館林", "多々良", "県", "福居", "東武和泉", "足利市", "野州山辺", "韮川", "太田"]
SANO_STATIONS = ["館林", "渡瀬", "田島", "佐野市", "佐野", "堀米", "吉水", "田沼", "多田", "葛生"]

# 下今市～浅草間で連結して運転するリバティ列車の組み合わせ
LIBERTY_COUPLED_PAIRS = {
    "1014": "1114",  # リバティけごん14号・リバティきぬ114号
    "1028": "1128",  # リバティけごん28号・リバティ会津128号
    "1036": "1136",  # リバティけごん36号・リバティ会津136号
    "1042": "1142",  # リバティけごん42号・リバティ会津142号
    "1001": "1101",  # リバティけごん1号・リバティ会津101号
    "1013": "1113",  # リバティけごん13号・リバティ会津113号
    "1019": "1119",  # リバティけごん19号・リバティ会津119号
    "1027": "1127",  # リバティけごん27号・リバティきぬ127号
    "1031": "1131",  # リバティけごん31号・リバティ会津131号
}
LIBERTY_COUPLED_GROUPS = {
    number: f"liberty-{kegon}"
    for kegon, kinugawa in LIBERTY_COUPLED_PAIRS.items()
    for number in (kegon, kinugawa)
}

HIBIYA_STATIONS = [
    "中目黒", "恵比寿", "広尾", "六本木", "神谷町", "虎ノ門ヒルズ",
    "霞ケ関", "日比谷", "銀座", "東銀座", "築地", "八丁堀",
    "茅場町", "人形町", "小伝馬町", "秋葉原", "仲御徒町", "上野",
    "入谷", "三ノ輪", "南千住", "北千住",
]
HANZOMON_STATIONS = [
    "渋谷", "表参道", "青山一丁目", "永田町", "半蔵門", "九段下",
    "神保町", "大手町", "三越前", "水天宮前", "清澄白河", "住吉",
    "錦糸町", "押上",
]

TIMETABLE_LINE_CONFIG = {
    "ryomo": {"name": "両毛線", "stations": {k: v for k, v in TIMETABLE_STATIONS.items() if k not in {"桐生", "岩宿", "国定", "伊勢崎", "駒形", "前橋大島", "前橋", "新前橋", "井野", "高崎問屋町", "高崎"}}, "color": "#FACC15", "text_color": "#000000"},
    "utsunomiya": {"name": "JR宇都宮線", "stations": {k: v for k, v in UTSUNOMIYA_TIMETABLE_STATIONS.items() if k not in {"黒磯", "那須塩原", "西那須野", "野崎", "矢板", "片岡", "蒲須坂", "氏家", "宝積寺", "岡本"}}, "color": "#F58A1F", "text_color": "#FFFFFF"},
    "ueno_tokyo": {"name": "上野東京ライン", "stations": _make_route_stations(list(UTSUNOMIYA_TIMETABLE_STATIONS.keys()) + UTL_TOKAIDO[1:]), "color": "#90268E"},
    "shonan_shinjuku": {"name": "湘南新宿ライン", "stations": _make_route_stations(SHONAN_STATIONS), "color": "#E31E27"},
    "tobu_skytree": {"name": "東武スカイツリーライン", "stations": _make_route_stations(SKYTREE_STATIONS), "color": "#0071BB"},
    "tobu_nikko": {"name": "東武日光線", "stations": _make_route_stations(NIKKO_STATIONS), "color": "#F58220", "text_color": "#FFFFFF"},
    "tobu_kinugawa": {"name": "東武鬼怒川線", "stations": _make_route_stations(KINUGAWA_STATIONS), "color": "#F58220", "text_color": "#FFFFFF"},
    "tobu_utsunomiya": {"name": "東武宇都宮線", "stations": _make_route_stations(UTSUNOMIYA_TOHBU_STATIONS), "color": "#D0A248", "text_color": "#292524"},
    "tobu_isesaki": {"name": "東武伊勢崎線", "stations": _make_route_stations(ISESAKI_STATIONS), "color": "#B00339"},
    "tobu_sano": {"name": "東武佐野線", "stations": _make_route_stations(SANO_STATIONS), "color": "#A065AA"},
    "hibiya": {"name": "東京メトロ日比谷線", "stations": _make_route_stations(HIBIYA_STATIONS), "color": "#B5B5AC", "text_color": "#000000"},
    "hanzomon": {"name": "東京メトロ半蔵門線", "stations": _make_route_stations(HANZOMON_STATIONS), "color": "#8B6BAF", "text_color": "#FFFFFF"},
}

# 添付「各駅の時刻表と方面.txt」に基づく駅別方面表示
STATION_DIRECTION_LABEL_OVERRIDES = {'utsunomiya': {'小金井': {'上り': '小山･大宮･東京･新宿･横浜方面', '下り': '宇都宮方面'}, '自治医大': {'上り': '小山･大宮･東京･新宿･横浜方面', '下り': '宇都宮方面'}, '石橋': {'上り': '小山･大宮･東京･新宿･横浜方面', '下り': '宇都宮方面'}, '雀宮': {'上り': '小山･大宮･東京･新宿･横浜方面', '下り': '宇都宮方面'}, '宇都宮': {'上り': '小山･大宮･東京･新宿･横浜方面'}, '野木': {'上り': '古河･大宮･東京･新宿･横浜方面', '下り': '小山･小金井･宇都宮方面'}, '間々田': {'上り': '古河･大宮･東京･新宿･横浜方面', '下り': '小山･小金井･宇都宮方面'}, '小山': {'上り': '古河･大宮･東京･新宿･横浜方面', '下り': '小金井･宇都宮方面'}, '東鷲宮': {'上り': '久喜･大宮･東京･新宿･横浜方面', '下り': '古河･小山･宇都宮方面'}, '栗橋': {'上り': '久喜･大宮･東京･新宿･横浜方面', '下り': '古河･小山･宇都宮方面'}, '古河': {'上り': '久喜･大宮･東京･新宿･横浜方面', '下り': '小山･小金井･宇都宮方面'}, '白岡': {'上り': '蓮田･大宮･東京･新宿･横浜方面', '下り': '古河･小山･宇都宮方面'}, '新白岡': {'上り': '蓮田･大宮･東京･新宿･横浜方面', '下り': '古河･小山･宇都宮方面'}, '久喜': {'上り': '蓮田･大宮･東京･新宿･横浜方面', '下り': '古河･小山･宇都宮方面'}, '土呂': {'上り': '大宮･東京･新宿･横浜方面', '下り': '古河･小山･宇都宮方面'}, '東大宮': {'上り': '大宮･東京･新宿･横浜方面', '下り': '古河･小山･宇都宮方面'}, '蓮田': {'上り': '大宮･東京･新宿･横浜方面', '下り': '古河･小山･宇都宮方面'}, '尾久': {'上り': '上野･東京･新宿･横浜方面', '下り': '大宮･小山･宇都宮方面'}, '赤羽': {'上り': '上野･東京･新宿･横浜方面', '下り': '大宮･小山･宇都宮方面'}, '浦和': {'上り': '上野･東京･新宿･横浜方面', '下り': '大宮･小山･宇都宮方面'}, 'さいたま新都心': {'上り': '上野･東京･新宿･横浜方面', '下り': '大宮･小山･宇都宮方面'}, '大宮': {'上り': '上野･東京･新宿･横浜方面', '下り': '古河･小山･宇都宮方面'}, '上野': {'上り': '東京･品川･横浜･熱海方面', '下り': '大宮･小山･宇都宮方面'}}, 'ueno_tokyo': {'東京': {'下り': '品川･川崎･横浜･小田原･熱海方面', '上り': '上野･大宮･小山･宇都宮方面'}, '新橋': {'下り': '品川･川崎･横浜･小田原･熱海方面', '上り': '東京･大宮･小山･宇都宮方面'}, '品川': {'下り': '川崎･横浜･小田原･熱海方面', '上り': '東京･大宮･小山･宇都宮方面'}, '川崎': {'下り': '横浜･大船･小田原･熱海方面', '上り': '東京･大宮･小山･宇都宮方面'}, '横浜': {'下り': '大船･小田原･熱海方面', '上り': '東京･大宮･小山･宇都宮方面'}, '戸塚': {'下り': '大船･小田原･熱海方面', '上り': '横浜･東京･大宮･宇都宮方面'}, '大船': {'下り': '小田原･熱海方面', '上り': '横浜･東京･大宮･宇都宮方面'}, '藤沢': {'下り': '小田原･熱海方面', '上り': '横浜･東京･大宮･宇都宮方面'}, '辻堂': {'下り': '小田原･熱海方面', '上り': '横浜･東京･大宮･宇都宮方面'}, '茅ケ崎': {'下り': '小田原･熱海方面', '上り': '横浜･東京･大宮･宇都宮方面'}, '平塚': {'下り': '小田原･熱海方面', '上り': '横浜･東京･大宮･宇都宮方面'}, '大磯': {'下り': '小田原･熱海方面', '上り': '横浜･東京･大宮･宇都宮方面'}, '二宮': {'下り': '小田原･熱海方面', '上り': '横浜･東京･大宮･宇都宮方面'}, '国府津': {'下り': '小田原･熱海方面', '上り': '横浜･東京･大宮･宇都宮方面'}, '鴨宮': {'下り': '小田原･熱海方面', '上り': '横浜･東京･大宮･宇都宮方面'}, '小田原': {'下り': '熱海･伊東･沼津方面', '上り': '横浜･東京･大宮･宇都宮方面'}, '早川': {'下り': '熱海･伊東･沼津方面', '上り': '横浜･東京･大宮･宇都宮方面'}, '根府川': {'下り': '熱海･伊東･沼津方面', '上り': '横浜･東京･大宮･宇都宮方面'}, '真鶴': {'下り': '熱海･伊東･沼津方面', '上り': '横浜･東京･大宮･宇都宮方面'}, '湯河原': {'下り': '熱海･伊東･沼津方面', '上り': '横浜･東京･大宮･宇都宮方面'}, '熱海': {'上り': '横浜･東京･大宮･宇都宮方面'}}, 'shonan_shinjuku': {'大宮': {'下り': '池袋･新宿･渋谷･横浜方面', '上り': '小山･宇都宮･東武日光方面'}, '浦和': {'下り': '池袋･新宿･渋谷･横浜方面', '上り': '大宮･小山･宇都宮･東武日光方面'}, '赤羽': {'下り': '池袋･新宿･渋谷･横浜方面', '上り': '大宮･小山･宇都宮･東武日光方面'}, '池袋': {'下り': '新宿･渋谷･横浜･逗子方面', '上り': '大宮･小山･宇都宮･東武日光方面'}, '新宿': {'下り': '渋谷･大崎･横浜･逗子方面', '上り': '大宮･小山･宇都宮･東武日光方面'}, '渋谷': {'下り': '大崎･武蔵小杉･横浜･逗子方面', '上り': '新宿･大宮･小山･宇都宮方面'}, '恵比寿': {'下り': '大崎･武蔵小杉･横浜･逗子方面', '上り': '新宿･大宮･小山･宇都宮方面'}, '大崎': {'下り': '武蔵小杉･横浜･鎌倉･逗子方面', '上り': '新宿･大宮･小山･宇都宮方面'}, '西大井': {'下り': '武蔵小杉･横浜･鎌倉･逗子方面', '上り': '新宿･大宮･小山･宇都宮方面'}, '武蔵小杉': {'下り': '横浜･大船･鎌倉･逗子方面', '上り': '新宿･大宮･小山･宇都宮方面'}, '新川崎': {'下り': '横浜･大船･鎌倉･逗子方面', '上り': '新宿･大宮･小山･宇都宮方面'}, '横浜': {'下り': '大船･鎌倉･逗子方面', '上り': '新宿･大宮･小山･宇都宮方面'}, '保土ケ谷': {'下り': '大船･鎌倉･逗子方面', '上り': '横浜･新宿･大宮･宇都宮方面'}, '東戸塚': {'下り': '大船･鎌倉･逗子方面', '上り': '横浜･新宿･大宮･宇都宮方面'}, '戸塚': {'下り': '大船･鎌倉･逗子方面', '上り': '横浜･新宿･大宮･宇都宮方面'}, '大船': {'下り': '鎌倉･逗子方面', '上り': '横浜･新宿･大宮･宇都宮方面'}, '北鎌倉': {'下り': '鎌倉･逗子方面', '上り': '横浜･新宿･大宮･宇都宮方面'}, '鎌倉': {'下り': '逗子方面', '上り': '横浜･新宿･大宮･宇都宮方面'}, '逗子': {'上り': '横浜･新宿･大宮･宇都宮方面'}}, 'tobu_nikko': {'東武日光': {'上り': '下今市･栃木･南栗橋･浅草方面'}, '上今市': {'上り': '下今市･栃木･南栗橋･浅草方面', '下り': '東武日光方面'}, '北鹿沼': {'上り': '新鹿沼･栃木･南栗橋･浅草方面', '下り': '下今市･東武日光･鬼怒川温泉方面'}, '板荷': {'上り': '新鹿沼･栃木･南栗橋･浅草方面', '下り': '下今市･東武日光･鬼怒川温泉方面'}, '下小代': {'上り': '新鹿沼･栃木･南栗橋･浅草方面', '下り': '下今市･東武日光･鬼怒川温泉方面'}, '明神': {'上り': '新鹿沼･栃木･南栗橋･浅草方面', '下り': '下今市･東武日光･鬼怒川温泉方面'}, '下今市': {'上り': '新鹿沼･栃木･南栗橋･浅草方面', '下り': '東武日光方面'}, '新栃木': {'上り': '栃木･南栗橋･浅草方面', '下り': '新鹿沼･東武日光･鬼怒川温泉方面'}, '合戦場': {'上り': '栃木･南栗橋･浅草方面', '下り': '新鹿沼･東武日光･鬼怒川温泉方面'}, '家中': {'上り': '栃木･南栗橋･浅草方面', '下り': '新鹿沼･東武日光･鬼怒川温泉方面'}, '東武金崎': {'上り': '栃木･南栗橋･浅草方面', '下り': '新鹿沼･東武日光･鬼怒川温泉方面'}, '楡木': {'上り': '栃木･南栗橋･浅草方面', '下り': '新鹿沼･東武日光･鬼怒川温泉方面'}, '樅山': {'上り': '栃木･南栗橋･浅草方面', '下り': '新鹿沼･東武日光･鬼怒川温泉方面'}, '新鹿沼': {'上り': '栃木･南栗橋･浅草方面', '下り': '下今市･東武日光･鬼怒川温泉方面'}, '栃木': {'上り': '南栗橋･春日部･北千住･浅草･JR新宿方面', '下り': '東武日光･鬼怒川温泉･東武宇都宮方面'}, '栗橋': {'上り': '南栗橋･浅草方面', '下り': '栃木･東武日光･東武宇都宮方面'}, '新古河': {'上り': '南栗橋･浅草方面', '下り': '栃木･東武日光･東武宇都宮方面'}, '柳生': {'上り': '南栗橋･浅草方面', '下り': '栃木･東武日光･東武宇都宮方面'}, '板倉東洋大前': {'上り': '南栗橋･浅草方面', '下り': '栃木･東武日光･東武宇都宮方面'}, '藤岡': {'上り': '南栗橋･浅草方面', '下り': '栃木･東武日光･東武宇都宮方面'}, '静和': {'上り': '南栗橋･浅草方面', '下り': '栃木･東武日光･東武宇都宮方面'}, '新大平下': {'上り': '南栗橋･浅草方面', '下り': '栃木･東武日光･東武宇都宮方面'}, '杉戸高野台': {'上り': '東武動物公園･春日部･北千住･浅草方面', '下り': '南栗橋方面'}, '幸手': {'上り': '東武動物公園･春日部･北千住･浅草方面', '下り': '南栗橋方面'}, '南栗橋': {'上り': '東武動物公園･春日部･北千住･浅草方面', '下り': '栃木･東武日光･東武宇都宮方面'}, '東武動物公園': {'上り': '春日部･北千住･中目黒･中央林間方面', '下り': '南栗橋方面'}}, 'tobu_utsunomiya': {'おもちゃのまち': {'上り': '壬生･新栃木･栃木･南栗橋方面', '下り': '東武宇都宮方面'}, '安塚': {'上り': '壬生･新栃木･栃木･南栗橋方面', '下り': '東武宇都宮方面'}, '西川田': {'上り': '壬生･新栃木･栃木･南栗橋方面', '下り': '東武宇都宮方面'}, '江曽島': {'上り': '壬生･新栃木･栃木･南栗橋方面', '下り': '東武宇都宮方面'}, '南宇都宮': {'上り': '壬生･新栃木･栃木･南栗橋方面', '下り': '東武宇都宮方面'}, '東武宇都宮': {'上り': '壬生･新栃木･栃木･南栗橋方面'}, '野州平川': {'上り': '新栃木･栃木･南栗橋方面', '下り': '壬生･東武宇都宮方面'}, '野州大塚': {'上り': '新栃木･栃木･南栗橋方面', '下り': '壬生･東武宇都宮方面'}, '壬生': {'上り': '新栃木･栃木･南栗橋方面', '下り': '東武宇都宮方面'}, '新栃木': {'上り': '栃木･南栗橋方面', '下り': '壬生･東武宇都宮方面'}, '国谷': {'下り': '東武宇都宮方面'}}, 'tobu_isesaki': {'野州山辺': {'上り': '足利市･館林･浅草方面', '下り': '太田･伊勢崎･赤城方面'}, '韮川': {'上り': '足利市･館林･浅草方面', '下り': '太田･伊勢崎･赤城方面'}, '太田': {'上り': '足利市･館林･浅草方面'}, '足利市': {'上り': '館林･北千住･浅草方面', '下り': '太田･伊勢崎･赤城方面'}, '多々良': {'上り': '館林･浅草方面', '下り': '足利市･太田･伊勢崎･赤城方面'}, '県': {'上り': '館林･浅草方面', '下り': '足利市･太田･伊勢崎･赤城方面'}, '福居': {'上り': '館林･浅草方面', '下り': '足利市･太田･伊勢崎･赤城方面'}, '東武和泉': {'上り': '館林･浅草方面', '下り': '足利市･太田･伊勢崎･赤城方面'}, '川俣': {'上り': '羽生･久喜･北千住･浅草方面', '下り': '館林･足利市･太田･伊勢崎方面'}, '茂林寺前': {'上り': '羽生･久喜･北千住･浅草方面', '下り': '館林･足利市･太田･伊勢崎方面'}, '館林': {'上り': '羽生･久喜･北千住･浅草方面', '下り': '足利市･太田･伊勢崎方面'}, '鷲宮': {'上り': '久喜･東武動物公園･北千住･浅草方面', '下り': '羽生･館林･足利市･太田方面'}, '花崎': {'上り': '久喜･東武動物公園･北千住･浅草方面', '下り': '羽生･館林･足利市･太田方面'}, '加須': {'上り': '久喜･東武動物公園･北千住･浅草方面', '下り': '羽生･館林･足利市･太田方面'}, '南羽生': {'上り': '久喜･東武動物公園･北千住･浅草方面', '下り': '羽生･館林･足利市･太田方面'}, '羽生': {'上り': '久喜･東武動物公園･北千住･浅草方面', '下り': '館林･足利市･太田･伊勢崎方面'}, '久喜': {'上り': '東武動物公園･春日部･北千住･浅草方面', '下り': '羽生･館林･足利市･太田方面'}, '和戸': {'上り': '東武動物公園･春日部･北千住･浅草方面', '下り': '久喜･館林･足利市･太田方面'}, '東武動物公園': {'上り': '春日部･北千住･中目黒･中央林間方面', '下り': '久喜･館林･足利市･太田方面'}}, 'tobu_sano': {'葛生': {'上り': '田沼･佐野･館林･浅草方面'}, '多田': {'上り': '田沼･佐野･館林･浅草方面', '下り': '葛生方面'}, '堀米': {'上り': '佐野･佐野市･館林･浅草方面', '下り': '田沼･葛生方面'}, '吉水': {'上り': '佐野･佐野市･館林･浅草方面', '下り': '田沼･葛生方面'}, '田沼': {'上り': '佐野･佐野市･館林･浅草方面', '下り': '葛生方面'}, '佐野': {'上り': '佐野市･館林･浅草方面', '下り': '田沼･葛生方面'}, '佐野市': {'上り': '館林･浅草方面', '下り': '佐野･田沼･葛生方面'}, '田島': {'上り': '館林･浅草方面', '下り': '佐野市･佐野･田沼･葛生方面'}, '渡瀬': {'上り': '館林･浅草方面', '下り': '佐野市･佐野･田沼･葛生方面'}, '館林': {'下り': '佐野市･佐野･田沼･葛生方面'}}, 'tobu_skytree': {'東武動物公園': {'上り': '春日部･北千住･中目黒･中央林間方面', '下り': '久喜･館林･南栗橋方面'}, '姫宮': {'上り': '春日部･北千住･中目黒･中央林間方面', '下り': '東武動物公園･久喜･南栗橋方面'}, '北春日部': {'上り': '春日部･北千住･中目黒･中央林間方面', '下り': '東武動物公園･久喜･南栗橋方面'}, '春日部': {'上り': '北千住･浅草･中目黒･中央林間方面', '下り': '東武動物公園･久喜･南栗橋方面'}, '一ノ割': {'上り': '北千住･浅草･中目黒･中央林間方面', '下り': '春日部･東武動物公園･久喜･南栗橋方面'}, '武里': {'上り': '北千住･浅草･中目黒･中央林間方面', '下り': '春日部･東武動物公園･久喜･南栗橋方面'}, 'せんげん台': {'上り': '北千住･浅草･中目黒･中央林間方面', '下り': '春日部･東武動物公園･久喜･南栗橋方面'}, '大袋': {'上り': '北千住･浅草･中目黒･中央林間方面', '下り': '春日部･東武動物公園･久喜･南栗橋方面'}, '北越谷': {'上り': '北千住･浅草･中目黒･中央林間方面', '下り': '春日部･東武動物公園･久喜･南栗橋方面'}, '越谷': {'上り': '北千住･浅草･中目黒･中央林間方面', '下り': '春日部･東武動物公園･久喜･南栗橋方面'}, '新越谷': {'上り': '北千住･浅草･中目黒･中央林間方面', '下り': '春日部･東武動物公園･久喜･南栗橋方面'}, '草加': {'上り': '北千住･浅草･中目黒･中央林間方面', '下り': '春日部･東武動物公園･久喜･南栗橋方面'}, '西新井': {'上り': '北千住･浅草･中目黒･中央林間方面'}, '蒲生': {'上り': '北千住･上野･銀座･中目黒方面', '下り': '越谷･春日部･東武動物公園･南栗橋方面'}, '新田': {'上り': '北千住･上野･銀座･中目黒方面', '下り': '越谷･春日部･東武動物公園･南栗橋方面'}, '獨協大学前': {'上り': '北千住･上野･銀座･中目黒方面', '下り': '越谷･春日部･東武動物公園･南栗橋方面'}, '谷塚': {'上り': '北千住･上野･銀座･中目黒方面', '下り': '越谷･春日部･東武動物公園･南栗橋方面'}, '竹ノ塚': {'上り': '北千住･上野･銀座･中目黒方面', '下り': '越谷･春日部･東武動物公園･南栗橋方面'}, '梅島': {'上り': '北千住･上野･銀座･中目黒方面', '下り': '越谷･春日部･東武動物公園･南栗橋方面'}, '五反野': {'上り': '北千住･上野･銀座･中目黒方面', '下り': '越谷･春日部･東武動物公園･南栗橋方面'}, '小菅': {'上り': '北千住･上野･銀座･中目黒方面', '下り': '越谷･春日部･東武動物公園･南栗橋方面'}, '北千住': {'上り': '浅草･大手町･渋谷･中央林間方面', '下り': '春日部･東武動物公園･久喜･南栗橋方面'}, '曳舟': {'上り': '浅草･大手町･渋谷･中央林間方面', '下り': '北千住･春日部･久喜･南栗橋方面'}, '牛田': {'上り': '曳舟･とうきょうスカイツリー･浅草方面'}, '堀切': {'上り': '曳舟･とうきょうスカイツリー･浅草方面'}, '鐘ケ淵': {'上り': '曳舟･とうきょうスカイツリー･浅草方面'}, '東向島': {'上り': '曳舟･とうきょうスカイツリー･浅草方面', '下り': '北千住･春日部･久喜･南栗橋方面'}, 'とうきょうスカイツリー': {'上り': '浅草行', '下り': '伊勢崎･東武日光･鬼怒川温泉方面'}, '浅草': {'下り': '伊勢崎･東武日光･鬼怒川温泉方面'}}}
# 方面案内の対象路線は、原稿に書かれた駅・方向だけを残す。
# 既存設定にあった推測の案内や、原稿にない方向は空欄扱いにする。
for _line_id, _station_labels in STATION_DIRECTION_LABEL_OVERRIDES.items():
    _line_stations = TIMETABLE_LINE_CONFIG.get(_line_id, {}).get("stations", {})
    _old_platforms = {}
    for _station, _station_cfg in _line_stations.items():
        _old_platforms[_station] = {
            _direction: _station_cfg.get(_direction, {}).get("platform", "")
            for _direction in ("上り", "下り")
        }
        _station_cfg.pop("上り", None)
        _station_cfg.pop("下り", None)
    for _station, _directions in _station_labels.items():
        if _station in _line_stations:
            for _direction, _label in _directions.items():
                _line_stations[_station][_direction] = {
                    "direction_label": _label,
                    "platform": _old_platforms.get(_station, {}).get(_direction, ""),
                }

# 東武日光線の上り方面案内は、各駅の時刻表と方面.txtの指定を全駅へ確実に反映する。
_NIKKO_UP_LABEL_GROUPS = [
    (["東武日光", "上今市"], "下今市･栃木･南栗橋･浅草方面"),
    (["下今市", "北鹿沼", "板荷", "下小代", "明神"], "新鹿沼･栃木･南栗橋･浅草方面"),
    (["新鹿沼", "樅山", "楡木", "東武金崎", "家中", "合戦場", "新栃木"], "栃木･南栗橋･浅草方面"),
    (["栃木"], "南栗橋･春日部･北千住･浅草･JR新宿方面"),
    (["新大平下", "静和", "藤岡", "板倉東洋大前", "柳生", "新古河", "栗橋"], "南栗橋･浅草方面"),
    (["南栗橋", "幸手", "杉戸高野台"], "東武動物公園･春日部･北千住･浅草方面"),
    (["東武動物公園"], "春日部･北千住･中目黒･中央林間方面"),
]
for _stations, _label in _NIKKO_UP_LABEL_GROUPS:
    for _station_name in _stations:
        if _station_name in TIMETABLE_LINE_CONFIG["tobu_nikko"]["stations"]:
            _station_cfg = TIMETABLE_LINE_CONFIG["tobu_nikko"]["stations"][_station_name]
            _old = _station_cfg.get("上り", {})
            _station_cfg["上り"] = {"direction_label": _label, "platform": _old.get("platform", "")}

# 東武伊勢崎線の東武動物公園駅も、上り方面案内は同じ表示に統一する。
_isesaki_tobu_dobutsu = TIMETABLE_LINE_CONFIG["tobu_isesaki"]["stations"].get("東武動物公園")
if _isesaki_tobu_dobutsu is not None:
    _old = _isesaki_tobu_dobutsu.get("上り", {})
    _isesaki_tobu_dobutsu["上り"] = {
        "direction_label": "春日部･北千住･中目黒･中央林間方面",
        "platform": _old.get("platform", ""),
    }

# 駅別の方面案内は「各駅の時刻表と方面.txt」に記載された駅だけ設定する。
# 記載のない駅・方向は設定を作らず、画面上も空欄とする。
_SKYTREE_UP_LABEL_GROUPS = [
    (["東武動物公園", "姫宮", "北春日部"], "春日部･北千住･中目黒･中央林間方面"),
    (["春日部", "一ノ割", "武里", "せんげん台", "大袋", "北越谷", "越谷", "新越谷", "草加", "西新井"], "北千住･浅草･中目黒･中央林間方面"),
    (["蒲生", "新田", "獨協大学前", "谷塚", "竹ノ塚", "梅島", "五反野", "小菅"], "北千住･上野･銀座･中目黒方面"),
    (["北千住", "曳舟"], "浅草･大手町･渋谷･中央林間方面"),
    (["牛田", "堀切", "鐘ケ淵", "東向島"], "曳舟･とうきょうスカイツリー･浅草方面"),
    (["とうきょうスカイツリー"], "浅草行"),
]
_SKYTREE_DOWN_LABEL_GROUPS = [
    (["浅草", "とうきょうスカイツリー"], "伊勢崎･東武日光･鬼怒川温泉方面"),
    (["曳舟", "東向島"], "北千住･春日部･久喜･南栗橋方面"),
    (["北千住", "西新井", "草加", "新越谷", "越谷", "北越谷", "大袋", "せんげん台", "武里", "一ノ割"], "春日部･東武動物公園･久喜･南栗橋方面"),
    (["小菅", "五反野", "梅島", "竹ノ塚", "谷塚", "獨協大学前", "新田", "蒲生"], "越谷･春日部･東武動物公園･南栗橋方面"),
    (["春日部", "北春日部", "姫宮"], "東武動物公園･久喜･南栗橋方面"),
    (["東武動物公園"], "久喜･館林･南栗橋方面"),
]
_SKYTREE_CONFIG = TIMETABLE_LINE_CONFIG["tobu_skytree"]["stations"]
for _station_name in SKYTREE_STATIONS:
    _station_cfg = _SKYTREE_CONFIG.setdefault(_station_name, {})
    _station_cfg.pop("上り", None)
    _station_cfg.pop("下り", None)
for _stations, _label in _SKYTREE_UP_LABEL_GROUPS:
    for _station_name in _stations:
        if _station_name in _SKYTREE_CONFIG:
            _SKYTREE_CONFIG[_station_name]["上り"] = {"direction_label": _label, "platform": ""}
for _stations, _label in _SKYTREE_DOWN_LABEL_GROUPS:
    for _station_name in _stations:
        if _station_name in _SKYTREE_CONFIG:
            _SKYTREE_CONFIG[_station_name]["下り"] = {"direction_label": _label, "platform": ""}
# 押上は元ファイルに上り案内がなく、ユーザー指定の下り案内のみ表示する。
_SKYTREE_CONFIG.setdefault("押上", {}).pop("上り", None)
_SKYTREE_CONFIG.setdefault("押上", {})["下り"] = {"direction_label": "北千住･春日部･久喜･南栗橋方面", "platform": ""}
# ユーザー指定：東武宇都宮線 国谷駅の上り案内
TIMETABLE_LINE_CONFIG["tobu_utsunomiya"]["stations"].setdefault("国谷", {})["上り"] = {
    "direction_label": "壬生･新栃木･栃木･南栗橋方面", "platform": ""
}


# 設定ページのMy駅候補。My路線に対応する駅だけを表示する。
# 駅時刻表ページがない鬼怒川線と、駅データのない東北新幹線は候補を持たない。
MY_STATION_OPTIONS_BY_ROUTE = {
    route_id: [
        station for station in TIMETABLE_LINE_CONFIG[route_id].get("stations", {}).keys()
        if not (route_id == "ueno_tokyo" and station in {
            "岡本", "宝積寺", "氏家", "蒲須坂", "片岡",
            "矢板", "野崎", "西那須野", "那須塩原", "黒磯",
        })
    ]
    for route_id in ROUTE_OPTIONS
    if route_id in TIMETABLE_LINE_CONFIG and route_id != "tobu_kinugawa"
}
MY_STATION_OPTIONS = list(dict.fromkeys(
    station for stations in MY_STATION_OPTIONS_BY_ROUTE.values() for station in stations
))


# ==================================================
# JR東日本 GTFS-RT 遅延情報
# ==================================================

JR_GTFS_RT_VEHICLE_URL = "https://api-challenge.odpt.org/api/v4/gtfs/realtime/jreast_odpt_train_vehicle"
JR_GTFS_RT_TRIP_UPDATE_URL = "https://api-challenge.odpt.org/api/v4/gtfs/realtime/jreast_odpt_train_trip_update"
JR_GTFS_RT_CACHE_SECONDS = 30
JR_GTFS_RT_CACHE = {"updated_at": 0.0, "trip_updates": {}}
JR_GTFS_RT_CACHE_LOCK = threading.Lock()
JR_GTFS_RT_DIAGNOSTIC_MISSES = set()
JR_GTFS_RT_DIAGNOSTIC_NO_IDS = set()
JR_GTFS_RT_DIAGNOSTIC_NO_STATION = set()
JR_GTFS_RT_DIAGNOSTIC_NO_SEQUENCE = set()
JR_GTFS_RT_DIAGNOSTIC_CALLSITE = set()


def _decode_gtfs_realtime_feed(content):
    """GTFS-Realtime protobufを辞書化する。JSON応答にも対応する。"""
    try:
        payload = json.loads(content.decode("utf-8"))
        if isinstance(payload, dict):
            return payload
    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
        pass

    from google.transit import gtfs_realtime_pb2
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(content)
    return feed


def _fetch_jr_gtfs_rt_trip_updates():
    """Trip Updateを短時間キャッシュして取得。APIキーは環境変数からのみ読む。"""
    now_monotonic = time.monotonic()
    if now_monotonic - JR_GTFS_RT_CACHE["updated_at"] < JR_GTFS_RT_CACHE_SECONDS:
        return JR_GTFS_RT_CACHE["trip_updates"]

    with JR_GTFS_RT_CACHE_LOCK:
        now_monotonic = time.monotonic()
        if now_monotonic - JR_GTFS_RT_CACHE["updated_at"] < JR_GTFS_RT_CACHE_SECONDS:
            return JR_GTFS_RT_CACHE["trip_updates"]

        api_key = os.environ.get("ODPT_API_KEY", "").strip()
        if not api_key:
            JR_GTFS_RT_CACHE["updated_at"] = time.monotonic()
            app.logger.error("JR東日本GTFS-RT: ODPT_API_KEYが設定されていません")
            return JR_GTFS_RT_CACHE["trip_updates"]

        try:
            response = requests.get(
                JR_GTFS_RT_TRIP_UPDATE_URL,
                params={"acl:consumerKey": api_key},
                headers={"Accept": "application/x-protobuf, application/json"},
                timeout=(5, 12),
            )
            app.logger.info(
                "JR東日本GTFS-RT: HTTP %s / Content-Type=%s / bytes=%s",
                response.status_code,
                response.headers.get("Content-Type", "不明"),
                len(response.content),
            )
            response.raise_for_status()
            feed = _decode_gtfs_realtime_feed(response.content)
            trip_updates = {}

            if isinstance(feed, dict):
                entities = feed.get("entity", feed.get("entities", [])) or []
                for entity in entities:
                    update = entity.get("trip_update", entity.get("tripUpdate", {})) or {}
                    trip = update.get("trip", {}) or {}
                    trip_id = str(trip.get("trip_id", trip.get("tripId", ""))).strip()
                    if not trip_id:
                        continue
                    stops = {}
                    for stop_update in update.get("stop_time_update", update.get("stopTimeUpdate", [])) or []:
                        sequence = stop_update.get("stop_sequence", stop_update.get("stopSequence"))
                        if sequence is None:
                            continue
                        events = {}
                        for kind in ("arrival", "departure"):
                            event = stop_update.get(kind, {}) or {}
                            if event.get("delay") is not None:
                                events[kind] = int(event["delay"])
                            elif event.get("time") is not None:
                                events[kind + "_timestamp"] = int(event["time"])
                        if events:
                            stops[int(sequence)] = events
                    if stops:
                        trip_updates[trip_id] = stops
            else:
                for entity in feed.entity:
                    if not entity.HasField("trip_update"):
                        continue
                    update = entity.trip_update
                    trip_id = str(update.trip.trip_id).strip()
                    if not trip_id:
                        continue
                    stops = {}
                    for stop_update in update.stop_time_update:
                        if not stop_update.HasField("stop_sequence"):
                            continue
                        events = {}
                        for kind in ("arrival", "departure"):
                            if not stop_update.HasField(kind):
                                continue
                            event = getattr(stop_update, kind)
                            if event.HasField("delay"):
                                events[kind] = int(event.delay)
                            elif event.HasField("time"):
                                events[kind + "_timestamp"] = int(event.time)
                        if events:
                            stops[int(stop_update.stop_sequence)] = events
                    if stops:
                        trip_updates[trip_id] = stops

            sample_ids = list(trip_updates.keys())[:8]
            sample_sequences = []
            for sample_stops in list(trip_updates.values())[:3]:
                sample_sequences.extend(list(sample_stops.keys())[:5])
            app.logger.info(
                "JR東日本GTFS-RT: 取得成功 / 更新列車数=%s / ID例=%s / stop_sequence例=%s",
                len(trip_updates), sample_ids, sample_sequences[:12],
            )
            JR_GTFS_RT_CACHE["trip_updates"] = trip_updates
            JR_GTFS_RT_CACHE["updated_at"] = time.monotonic()
        except Exception:
            # API障害時も通常の時刻表を表示し続け、短時間の連続再試行を避ける。
            JR_GTFS_RT_CACHE["updated_at"] = time.monotonic()
            app.logger.warning("JR東日本GTFS-RT Trip Updateの取得に失敗しました", exc_info=True)

    return JR_GTFS_RT_CACHE["trip_updates"]


def _jr_train_realtime_delay(train, station_name, event_kind, scheduled_time):
    """列車IDと停車順を使い、指定駅の遅延秒数を取得する。"""
    train_number = str((train or {}).get("train_number", "不明"))
    if not train:
        return None
    raw_train_ids = train.get("odpt_train_ids") or []
    train_ids = [str(value).strip() for value in raw_train_ids if value]
    if not train_ids:
        # 同じ列車・駅については1回だけ記録し、Renderログの大量出力を防ぐ。
        miss_key = (train_number, str(station_name))
        if miss_key not in JR_GTFS_RT_DIAGNOSTIC_NO_IDS:
            JR_GTFS_RT_DIAGNOSTIC_NO_IDS.add(miss_key)
            app.logger.warning(
                "JR東日本GTFS-RT: 時刻表側に列車IDがありません / 路線列車=%s / 駅=%s / train辞書キー=%s",
                train_number, station_name, list(train.keys())[:25],
            )
        return None
    trip_updates = _fetch_jr_gtfs_rt_trip_updates()
    stop_updates = None
    normalized_feed_ids = {
        key.removeprefix("odpt.Train:").removeprefix("odpt.Trip:"): value
        for key, value in trip_updates.items()
    }
    for train_id in train_ids:
        stop_updates = trip_updates.get(train_id)
        if not stop_updates:
            normalized_id = train_id.removeprefix("odpt.Train:").removeprefix("odpt.Trip:")
            stop_updates = normalized_feed_ids.get(normalized_id)
        if stop_updates:
            break
    if not stop_updates:
        miss_key = tuple(train_ids)
        if miss_key not in JR_GTFS_RT_DIAGNOSTIC_MISSES:
            JR_GTFS_RT_DIAGNOSTIC_MISSES.add(miss_key)
            app.logger.info(
                "JR東日本GTFS-RT: 列車ID不一致 / 時刻表側ID=%s / API側ID例=%s",
                train_ids, list(trip_updates.keys())[:8],
            )
        return None

    # timetable.jsonのstopsは始発駅からの順に格納されている。
    # GTFS stop_sequenceは通常1始まりなので、対応する順番の更新を参照する。
    ordered_stations = list(train.get("stops", {}).keys())
    try:
        station_index = ordered_stations.index(station_name)
    except ValueError:
        miss_key = (tuple(train_ids), str(station_name))
        if miss_key not in JR_GTFS_RT_DIAGNOSTIC_NO_STATION:
            JR_GTFS_RT_DIAGNOSTIC_NO_STATION.add(miss_key)
            app.logger.warning(
                "JR東日本GTFS-RT: 時刻表データ内に対象駅がありません / 列車=%s / 駅=%s / 停車駅例=%s",
                train_number, station_name, ordered_stations[:15],
            )
        return None
    stop_sequence = station_index + 1
    stop_event = stop_updates.get(stop_sequence)
    if not stop_event:
        miss_key = (tuple(train_ids), str(station_name), stop_sequence)
        if miss_key not in JR_GTFS_RT_DIAGNOSTIC_NO_SEQUENCE:
            JR_GTFS_RT_DIAGNOSTIC_NO_SEQUENCE.add(miss_key)
            app.logger.warning(
                "JR東日本GTFS-RT: 対象駅のstop_sequenceが見つかりません / 列車=%s / 駅=%s / 想定sequence=%s / API側sequence例=%s",
                train_number, station_name, stop_sequence, list(stop_updates.keys())[:20],
            )
        return None

    kind = event_kind if event_kind in {"arrival", "departure"} else ("departure" if scheduled_time else "arrival")
    event = stop_event.get(kind)
    if event is None:
        # 当該イベントがない場合のみ、反対側のイベントを補助的に参照する。
        event = stop_event.get("arrival") if kind == "departure" else stop_event.get("departure")
    if event is not None:
        return int(event) if int(event) > 0 else None

    timestamp = stop_event.get(kind + "_timestamp")
    if timestamp is None or not scheduled_time:
        return None
    try:
        hour, minute = (int(part) for part in scheduled_time.split(":"))
        scheduled = datetime.now(JST).replace(hour=hour, minute=minute, second=0, microsecond=0)
        actual = datetime.fromtimestamp(int(timestamp), JST)
        delay = int((actual - scheduled).total_seconds())
        return delay if delay > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def load_timetable_data():
    """複数路線形式の時刻表JSONを読み込む。旧形式も後方互換で扱う。"""
    timetable_path = Path(__file__).resolve().parent / "timetable.json"
    try:
        with timetable_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"lines": []}

    if isinstance(data, dict) and isinstance(data.get("lines"), list):
        return data
    # 旧形式 {line, trains} を両毛線として読み替える。
    if isinstance(data, dict) and isinstance(data.get("trains"), list):
        for train in data["trains"]:
            train.setdefault("operating_days", ["毎日"])
        return {"version": 2, "lines": [{
            "id": "ryomo", "name": data.get("line", "両毛線"),
            "stations": list(TIMETABLE_STATIONS.keys()), "trains": data["trains"]
        }]}
    return {"lines": []}



def get_train_service_origin(target_train):
    """直通列車の全区間データから本当の始発駅を取得する（全画面共通）。"""
    service_id = target_train.get("through_service_id")
    if not service_id:
        return target_train.get("origin", "")
    timetable_data = load_timetable_data()
    events = []
    for candidate_line in timetable_data.get("lines", []):
        for candidate_train in candidate_line.get("trains", []):
            if candidate_train.get("through_service_id") != service_id:
                continue
            for station_name, times in candidate_train.get("stops", {}).items():
                value = times.get("departure") or times.get("arrival")
                if not value:
                    continue
                try:
                    hour, minute = (int(part) for part in value.split(":"))
                except (TypeError, ValueError):
                    continue
                minutes = hour * 60 + minute
                events.append((minutes, station_name))
    if not events:
        return target_train.get("origin", "")
    has_late_night = any(minutes >= 23 * 60 for minutes, _ in events)
    if has_late_night:
        events = [
            (minutes + 24 * 60 if minutes < 3 * 60 else minutes, station_name)
            for minutes, station_name in events
        ]
    return min(events)[1]



def timetable_line_data(line_id):
    data = load_timetable_data()
    return next((line for line in data.get("lines", []) if line.get("id") == line_id), None)


def train_operates_on_date(train, target_date):
    """運行日指定を判定。未指定の旧データは毎日運転として扱う。"""
    date_text = target_date.strftime("%Y-%m-%d")
    month_day_text = target_date.strftime("%m-%d")
    excluded_dates = train.get("excluded_dates", [])
    if date_text in excluded_dates or month_day_text in excluded_dates:
        return False
    operating_days = train.get("operating_days") or ["毎日"]
    operating_dates = train.get("operating_dates", [])
    date_is_listed = date_text in operating_dates or month_day_text in operating_dates
    if operating_dates and "特定日" not in operating_days and not date_is_listed:
        return False
    if "特定日" in operating_days and date_is_listed:
        return True
    if "毎日" in operating_days or "全日" in operating_days:
        return True
    is_holiday = target_date.weekday() >= 5 or jpholiday.is_holiday(target_date)
    if "土休日" in operating_days and is_holiday:
        return True
    if "平日" in operating_days and not is_holiday:
        return True
    return False


@app.route("/timetable", methods=["GET"])
def timetable_page():
    data = load_timetable_data()
    available_lines = [
        {"id": line_id, "name": config["name"], "color": config.get("color", "#00A650"), "text_color": config.get("text_color", "#FFFFFF")}
        for line_id, config in TIMETABLE_LINE_CONFIG.items()
if line_id not in {"tobu_kinugawa", "hanzomon"}
    ]
    supported_ids = {line_id for line_id in TIMETABLE_LINE_CONFIG if line_id != "tobu_kinugawa"}
    requested_line = request.args.get("line", "").strip()
    if requested_line == "tobu_kinugawa":
        abort(404)
    if requested_line not in supported_ids:
        preferred = selected_route()
        requested_line = preferred if preferred in supported_ids else (available_lines[0]["id"] if available_lines else "ryomo")
    line_id = requested_line
    station = request.args.get("station", "").strip()

    # 同じ駅の時刻表を共用する路線間の転送先。
    shared_station_targets = {}
    if line_id == "shonan_shinjuku" and station in UTSUNOMIYA_TIMETABLE_STATIONS and station in SHONAN_STATIONS[:SHONAN_STATIONS.index("土呂") + 1]:
        shared_station_targets = {"line": "utsunomiya", "station": station}
    elif line_id == "ueno_tokyo" and station in UTSUNOMIYA_TIMETABLE_STATIONS and station in list(UTSUNOMIYA_TIMETABLE_STATIONS.keys())[:list(UTSUNOMIYA_TIMETABLE_STATIONS.keys()).index("上野") + 1]:
        shared_station_targets = {"line": "utsunomiya", "station": station}
    elif line_id == "utsunomiya" and station == "東京":
        shared_station_targets = {"line": "ueno_tokyo", "station": station}
    elif line_id == "tobu_utsunomiya" and station == "栃木":
        shared_station_targets = {"line": "tobu_nikko", "station": station}
    if shared_station_targets:
        return redirect(url_for("timetable_page", line=shared_station_targets["line"], station=shared_station_targets["station"]))

    line_data = timetable_line_data(line_id) or {"id": line_id, "name": TIMETABLE_LINE_CONFIG.get(line_id, {}).get("name", "時刻表"), "trains": []}
    stations = TIMETABLE_LINE_CONFIG.get(line_id, {}).get("stations", {})
    station_names = line_data.get("stations") or list(stations.keys())
    station_names = [name for name in station_names if name in stations]
    if station not in stations:
        station = ""

    now = datetime.now(JST)

    full_service_origin_cache = {}
    full_service_destination_cache = {}

    def full_service_events(service_id):
        """直通列車の全区間の時刻を、日付またぎを考慮した分単位で返す。"""
        raw_events = []
        for candidate_line in data.get("lines", []):
            for candidate_train in candidate_line.get("trains", []):
                if candidate_train.get("through_service_id") != service_id:
                    continue
                for station_name, times in candidate_train.get("stops", {}).items():
                    value = times.get("departure") or times.get("arrival")
                    if not value:
                        continue
                    try:
                        hour, minute = (int(part) for part in value.split(":"))
                        raw_events.append((hour * 60 + minute, station_name))
                    except (TypeError, ValueError):
                        continue
        # 同じ直通列車に23時台と0～2時台が含まれる場合、0～2時台を翌日として扱う。
        has_late_night = any(minutes >= 23 * 60 for minutes, _ in raw_events)
        if has_late_night:
            raw_events = [
                (minutes + 24 * 60 if minutes < 3 * 60 else minutes, station_name)
                for minutes, station_name in raw_events
            ]
        return raw_events

    def get_train_service_origin(train):
        """列車番号が変わる直通列車は、接続前の区間も含めた本当の始発駅を返す。"""
        service_id = train.get("through_service_id")
        if not service_id:
            return train.get("origin", "")
        if service_id not in full_service_origin_cache:
            candidates = full_service_events(service_id)
            full_service_origin_cache[service_id] = min(candidates)[1] if candidates else train.get("origin", "")
        return full_service_origin_cache[service_id]

    def full_service_destination(train):
        """直通列車は全区間の終着駅、それ以外はJSONのdestinationをそのまま返す。"""
        service_id = train.get("through_service_id")
        # 半蔵門線・日比谷線直通は、各区間データに登録された全区間の行先を優先する。
        # 日比谷線は運転日別の service_id が区間間で一致しない場合があるため、
        # 区間内の時刻だけから終着駅を推定せず、明示された destination を維持する。
        if (not service_id
                or str(service_id).startswith("tokyo-metro-hanzomon-")
                or str(service_id).startswith("tokyo-metro-hibiya-")):
            return train.get("destination", "")
        if service_id not in full_service_destination_cache:
            candidates = full_service_events(service_id)
            full_service_destination_cache[service_id] = max(candidates)[1] if candidates else train.get("destination", "")
        return full_service_destination_cache[service_id]

    def collect_direction(source_line_id, source_station, direction):
        source_config = TIMETABLE_LINE_CONFIG.get(source_line_id, {})
        source_stations = source_config.get("stations", {})
        source_info = source_stations.get(source_station, {}).get(direction)
        if not source_info and line_id == "shonan_shinjuku" and source_line_id in {"tobu_nikko", "utsunomiya"} and source_station in SHONAN_STATIONS:
            source_info = TIMETABLE_LINE_CONFIG["shonan_shinjuku"]["stations"].get(source_station, {}).get(direction)
        # 他路線の列車をスカイツリーライン駅時刻表へ表示する場合は、
        # 表示先（スカイツリーライン）の方面・番線情報を利用する。
        if not source_info and line_id == "tobu_skytree" and source_station in TIMETABLE_LINE_CONFIG["tobu_skytree"]["stations"]:
            source_info = TIMETABLE_LINE_CONFIG["tobu_skytree"]["stations"][source_station].get(direction)
        # 館林駅の上りは伊勢崎線の時刻表に佐野線からの列車も表示する。
        if (not source_info and line_id == "tobu_isesaki"
                and source_line_id == "tobu_sano" and source_station == "館林"):
            source_info = TIMETABLE_LINE_CONFIG["tobu_isesaki"]["stations"].get(source_station, {}).get(direction)
        if not source_info and source_line_id == "tobu_skytree" and source_station == "東武動物公園" and direction == "上り":
            source_info = {"direction_label": "北千住・曳舟・浅草方面", "platform": ""}
        # 日比谷線の駅時刻表に東武線側のTHライナーを表示する場合、
        # 表示先である日比谷線の駅情報（方面・番線）を利用する。
        if line_id == "hibiya" and source_line_id.startswith("tobu_"):
            source_info = (
                TIMETABLE_LINE_CONFIG["hibiya"]["stations"]
                .get(source_station, {})
                .get(direction)
            )
        if not source_info:
            return None
        source_data = timetable_line_data(source_line_id) or {"trains": []}
        trains = []
        for train in source_data.get("trains", []):
            # 日比谷線側に取り込む東武線の列車はTHライナーに限定する。
            if line_id == "hibiya" and source_line_id.startswith("tobu_"):
                if str(train.get("type", "")).strip() != "THライナー":
                    continue
            # 駅時刻表の1日は午前3時から翌日午前3時まで。
            # 0～2時台に閲覧している場合は、前日の運行日指定で判定する。
            service_date = now.date() - timedelta(days=1) if now.hour < 3 else now.date()
            if not train_operates_on_date(train, service_date):
                continue
            # リバティりょうもうは、上りを伊勢崎線・館林駅、下りを佐野線・館林駅に集約する。
            # 伊勢崎線側に登録された下り区間は、伊勢崎線の館林駅時刻表には表示しない。
            if (line_id == "tobu_isesaki" and source_line_id == "tobu_isesaki"
                    and source_station == "館林" and direction == "下り"
                    and str(train.get("through_service_id", "")).startswith("tobu-liberty-ryomo-")):
                continue
            # リバティりょうもうは、上りを伊勢崎線・館林駅、下りを佐野線・館林駅に集約する。
            # 佐野線の上りデータは伊勢崎線側に表示するため、佐野線・館林駅の上りから除外する。
            if (line_id == "tobu_sano" and source_line_id == "tobu_sano"
                    and source_station == "館林" and direction == "上り"
                    and str(train.get("through_service_id", "")).startswith("tobu-liberty-ryomo-")):
                continue
            # 上りは伊勢崎線側の特急区間を表示し、佐野線側の同じ区間は重複表示しない。
            if (line_id == "tobu_isesaki" and source_line_id == "tobu_sano"
                    and source_station == "館林" and direction == "上り"
                    and train.get("type") == "特急"
                    and "リバティりょうもう" in str(train.get("train_name", ""))):
                continue
            # 東武日光～新宿直通特急のJR区間は湘南新宿ラインにのみ掲載
            is_nikko_shinjuku_express = (train.get("type") == "特急" and
                ("きぬがわ" in str(train.get("train_name", "")) or "日光" in str(train.get("train_name", ""))) and
                train.get("destination") in {"新宿", "東武日光", "鬼怒川温泉"})
            # 湘南新宿ラインの北行には、宇都宮線側データに登録された
            # 新宿発・東武日光／鬼怒川温泉行の直通特急も掲載する。
            if source_line_id == "utsunomiya" and is_nikko_shinjuku_express and line_id != "shonan_shinjuku":
                continue
            if line_id == "shonan_shinjuku" and source_line_id == "utsunomiya" and not is_nikko_shinjuku_express:
                continue
            if source_line_id == "tobu_nikko" and line_id == "shonan_shinjuku" and not is_nikko_shinjuku_express:
                continue
            train_direction = train.get("direction")
            # 東武日光⇔鬼怒川方面の直通列車は、東武日光線内では
            # 東武日光・上今市から下今市方面へ向かう上り列車として扱う。
            if (source_line_id == "tobu_nikko"
                    and str(train.get("through_service_id", "")).startswith("tobu-nikko-kinugawa-")
                    and train.get("origin") == "東武日光"):
                train_direction = "上り"
            # 湘南新宿ラインの特急は、行先で南行・北行を明示的に判定する。
            # 新宿行（東武日光・鬼怒川温泉発）は南行、
            # 東武日光・鬼怒川温泉行（新宿発）は北行。
            if line_id == "shonan_shinjuku" and source_line_id in {"shonan_shinjuku", "utsunomiya"} and is_nikko_shinjuku_express:
                if train.get("destination") == "新宿":
                    train_direction = "下り"  # 南行
                elif train.get("destination") in {"東武日光", "鬼怒川温泉"}:
                    train_direction = "上り"  # 北行
            if source_line_id == "tobu_nikko" and line_id == "shonan_shinjuku" and is_nikko_shinjuku_express:
                train_direction = "上り"
            if source_line_id in {"ueno_tokyo", "shonan_shinjuku"} and not (
                    source_line_id == "shonan_shinjuku" and is_nikko_shinjuku_express
                    and train.get("origin") in {"東武日光", "鬼怒川温泉"}
                    and train.get("destination") == "新宿"):
                # 直通列車は stops の登録順が路線順と異なる場合があるため、
                # 始発駅・終着駅の路線上の位置から方面を判定する。
                ordered_station_names = list(source_stations.keys())
                origin_name = train.get("origin")
                destination_name = train.get("destination")
                origin_index = ordered_station_names.index(origin_name) if origin_name in source_stations else None
                destination_index = ordered_station_names.index(destination_name) if destination_name in source_stations else None
                if origin_index is not None and destination_index is not None and origin_index != destination_index:
                    train_direction = "下り" if destination_index > origin_index else "上り"
                else:
                    ordered_indices = [ordered_station_names.index(name)
                                       for name in train.get("stops", {}) if name in source_stations]
                    if len(ordered_indices) >= 2:
                        train_direction = "下り" if ordered_indices[-1] > ordered_indices[0] else "上り"
            # 東武宇都宮行は南栗橋～栃木の東武日光線区間でも下り列車。
            # データ側の方向属性に揺れがあっても、行先から正しい方向を補正する。
            if (source_line_id == "tobu_nikko"
                    and str(train.get("destination", "")).strip() == "東武宇都宮"
                    and source_station in NIKKO_STATIONS):
                train_direction = "下り"
            if train_direction != direction:
                continue
            # 下今市駅の上りには東武日光方面から到着する列車を表示するが、
            # 東武日光から鬼怒川温泉・新藤原方面へ直通する列車は表示対象外とする。
            # これらは下今市で進行方向を変えず鬼怒川線へ直通するため、
            # 下今市駅の東武日光線上り時刻表には掲載しない。
            through_service_id = str(train.get("through_service_id", ""))
            if (line_id == "tobu_nikko" and source_line_id == "tobu_nikko"
                    and source_station == "下今市" and direction == "上り"
                    and train.get("origin") == "東武日光"
                    and through_service_id.startswith("tobu-nikko-kinugawa-")):
                continue
            stop = train.get("stops", {}).get(source_station, {})
            arrival, departure = stop.get("arrival"), stop.get("departure")
            # 東武動物公園駅は路線境界駅のため、到着側と発車側が別々の
            # 路線データに登録される。同駅の駅時刻表には発車側だけを掲載する。
            if source_station == "東武動物公園" and source_line_id.startswith("tobu_") and not departure:
                continue
            event_time = departure or arrival
            if not event_time:
                continue
            try:
                def service_datetime(value):
                    if not value:
                        return None
                    hour_value, minute_value = (int(part) for part in value.split(":"))
                    value_dt = now.replace(hour=hour_value, minute=minute_value, second=0, microsecond=0)
                    # 0時台・1時台に列車が残っている間は、5時～23時台を
                    # 前日の運行分として扱い、すべて発車済み色にする。
                    # 3時を日付の境界とする。0～2時台は3時以降なら翌日、
                    # 3～23時台は0～2時台の間なら前日の運行時刻。
                    if hour_value < 3 and now.hour >= 3:
                        value_dt += timedelta(days=1)
                    elif hour_value >= 3 and now.hour < 3:
                        value_dt -= timedelta(days=1)
                    return value_dt
                event_dt = service_datetime(event_time)
                arrival_dt = service_datetime(arrival)
                departure_dt = service_datetime(departure)
            except (TypeError, ValueError, IndexError):
                continue
            is_stopped = bool(arrival_dt and departure_dt and arrival_dt <= now < departure_dt)
            is_past = bool((departure_dt and departure_dt <= now) or (arrival_dt and not departure_dt and arrival_dt <= now))
            # 現在時刻付近の列車を正しく判定する。
            # 到着時刻を過ぎていて発車時刻が未来なら、発車時刻を次のイベントとして扱う。
            if arrival_dt and arrival_dt > now:
                event_dt = arrival_dt
                event_kind = "arrival"
            elif departure_dt and departure_dt > now:
                event_dt = departure_dt
                event_kind = "departure"
            else:
                event_dt = departure_dt or arrival_dt or event_dt
                event_kind = "departure" if departure_dt else "arrival"
            display_dt = departure_dt or arrival_dt or event_dt
            train_number_text = str(train.get("train_number", ""))
            # 駅時刻表の行先はJSONの destination を基本とする。
            # through_service_id がある直通列車だけ全区間の終着駅を使うが、
            # 半蔵門線直通はJSONに登録された destination をそのまま表示する。
            destination = str(full_service_destination(train) or train.get("destination", "") or "").strip()
            # 東武日光線・下今市駅の下りには、鬼怒川温泉・新藤原・会津田島方面行きを表示しない。
            if (line_id == "tobu_nikko" and source_station == "下今市"
                    and direction == "下り"
                    and destination in {"鬼怒川温泉", "新藤原", "会津田島", "会津高原尾瀬口"}):
                continue
            # 当駅止まりの列車は、直通先を含めた終着駅の時刻表には表示しない。
            # 例：上野止まりの列車は上野駅では非表示にし、手前の駅では通常どおり表示する。
            if destination and destination == source_station:
                continue
            destination_via = ""
            display_direction_for_label = ("北行" if direction == "上り" else "南行") if source_line_id in {"ueno_tokyo", "shonan_shinjuku"} else direction
            # 東武伊勢崎線の館林～太田間では「東京経由」を表示しない。
            is_isesaki_tatebayashi_ota_section = False
            if source_line_id == "tobu_isesaki":
                _station_order = list(source_stations.keys())
                if "館林" in _station_order and "太田" in _station_order and source_station in _station_order:
                    _a, _b = sorted((_station_order.index("館林"), _station_order.index("太田")))
                    is_isesaki_tatebayashi_ota_section = _a <= _station_order.index(source_station) <= _b
            hide_via = (source_line_id == "utsunomiya" and direction == "下り") or (source_line_id in {"ueno_tokyo", "shonan_shinjuku"} and display_direction_for_label == "北行") or source_line_id == "tobu_sano" or is_isesaki_tatebayashi_ota_section
            if (source_line_id.startswith("tobu_")
                    and str(train.get("type", "")).strip() == "THライナー"
                    and destination != "久喜"
                    and line_id != "hibiya"):
                destination_via = "日比谷線直通"
            elif source_line_id.startswith("tobu_") and destination in {"中目黒", "南千住", "六本木"}:
                destination_via = "日比谷線直通"
            elif source_line_id.startswith("tobu_") and destination in {"中央林間", "長津田", "鷺沼"}:
                destination_via = "半蔵門線直通"
            elif not hide_via:
                if train_number_text.endswith("E"):
                    destination_via = "東京経由"
                elif train_number_text.endswith("Y"):
                    destination_via = "新宿経由"
            # 増結・解結を反映した駅ごとの両数。
            # 宇都宮線系統は小金井まで10両（524Mのみ5両）、小金井から15両。
            # 1589E・1657Eは平塚まで15両、平塚発車後は10両。
            cars = stop.get("cars", train.get("cars", ""))
            # 東武の地下鉄直通列車は、路線と列車番号末尾のアルファベットで両数を判定する。
            # 半蔵門線直通：T・S・K は10両、日比谷線直通：T・S は7両。
            suffix = train_number_text[-1] if train_number_text and train_number_text[-1].isalpha() else ""

            if suffix:
                # 始発駅に応じて両数を統一する
                service_origin = str(
                    get_train_service_origin(train) or train.get("origin", "")
                ).strip()

                if service_origin in {"渋谷", "清澄白河", "押上"}:
                    cars_text = "10"
                elif service_origin in {"中目黒", "霞ケ関", "南千住"}:
                    cars_text = "7"
                else:
                    cars_text = str(cars or "").replace("両", "")
                    if not cars_text:
                        if str(train.get("type", "")).strip() == "THライナー" or destination in {"中目黒", "南千住", "六本木"}:
                            cars_text = "7"
                        elif destination_via == "半蔵門線直通" or destination in {"中央林間", "長津田", "鷺沼"}:
                            cars_text = "10"

                if source_line_id in {"tobu_nikko", "tobu_utsunomiya", "tobu_kinugawa"}:
                    # 東武日光線の指定駅と南栗橋上りだけアルファベットを表示
                    show_suffix = (
                        source_line_id == "tobu_nikko"
                        and (
                            source_station in {"東武動物公園", "幸手", "杉戸高野台"}
                            or (source_station == "南栗橋" and direction == "上り")
                        )
                    )

                    if show_suffix:
                        cars = f"{suffix}{cars_text}両" if cars_text else suffix
                    else:
                        cars = f"{cars_text}両" if cars_text else ""
                else:
                    cars = f"{suffix}{cars_text}両" if cars_text else suffix

            elif source_line_id.startswith("tobu_") and destination_via == "半蔵門線直通" and train_number_text[-1:] in {"T", "S", "K"}:
                cars = f"{train_number_text[-1]}10両"

            elif source_line_id.startswith("tobu_") and destination_via == "日比谷線直通" and train_number_text[-1:] in {"T", "S"}:
                cars = f"{train_number_text[-1]}7両"
                cars = f"{train_number_text[-1]}7両"
            elif train_number_text in {"2521Y", "1529E", "2523Y", "532M", "2551Y", "4533Y", "1641E", "2559Y", "1653E", "524M"} and source_line_id == "utsunomiya":
                station_order = list(source_stations.keys())
                koganei_index = station_order.index("小金井") if "小金井" in station_order else -1
                station_index = station_order.index(source_station) if source_station in source_stations else -1
                cars = (5 if train_number_text == "524M" else 10) if koganei_index >= 0 and station_index < koganei_index else 15
            elif train_number_text in {"1589E", "1657E"}:
                if source_line_id == "utsunomiya":
                    cars = 15
                elif source_line_id == "ueno_tokyo":
                    station_order = list(source_stations.keys())
                    hiratsuka_index = station_order.index("平塚") if "平塚" in station_order else -1
                    station_index = station_order.index(source_station) if source_station in source_stations else -1
                    cars = 15 if hiratsuka_index >= 0 and station_index <= hiratsuka_index else 10
            # 東武動物公園駅の駅時刻表では、到着時刻を表示しない。

            # 両数表示の最終調整
            # タプルやリストで取得された場合は、中身を取り出す。
            if isinstance(cars, (tuple, list)):
                cars = cars[0] if cars else ""

            cars_text = str(cars or "").strip()

            # 数字部分だけを取り出す。
            cars_digits = "".join(ch for ch in cars_text if ch.isdigit())

            if not cars_digits:
                cars = ""
            elif line_id in {
                "ryomo",
                "utsunomiya",
                "ueno_tokyo",
                "shonan_shinjuku",
                "tobu_isesaki",
            }:
                # 対象路線ではアルファベットなどを付けず、数字だけ表示する。
                cars = f"{cars_digits}両"

            # 列車の運行判定・並び順には元の到着時刻を残し、表示用データだけ空欄にする。
            display_arrival_iso = (
                "" if source_station == "東武動物公園" and source_line_id.startswith("tobu_")
                else arrival_dt.isoformat() if arrival_dt else ""
            )
            actual_origin = get_train_service_origin(train)
            is_origin_at_station = actual_origin == source_station

            # JR宇都宮線の宇都宮駅始発列車を正しく判定する。
            # 宇都宮駅で到着時刻がなく、発車時刻だけ登録されている列車は始発扱い。
            if (
                source_line_id == "utsunomiya"
                and source_station == "宇都宮"
                and departure
                and not arrival
            ):
                is_origin_at_station = True

            # 今回、東武動物公園までの時刻を補完した地下鉄直通列車は、
            # 東武動物公園が始発駅ではないため、同駅で「始」を表示しない。
            if source_station == "東武動物公園" and train_number_text in {"B1416S", "B1625T", "F1760T"}:
                is_origin_at_station = False
            trains.append({
                "time": departure or arrival, "time_minutes": display_dt.hour * 60 + display_dt.minute,
                "train_number": train.get("train_number", ""),
                "type": train.get("train_name") if train.get("type") == "特急" and train.get("train_name") else train.get("type", "普通"),
                "cars": cars, "destination": destination,
                "destination_display": destination, "destination_via": destination_via,
                "origin": actual_origin, "is_origin": is_origin_at_station,
                "note": "" if train.get("operating_dates") else train.get("note", ""),
                "operating_days": train.get("operating_days", ["毎日"]),
                "minutes_until": int((event_dt - now).total_seconds() // 60), "is_past": is_past, "is_stopped": is_stopped,
                "sort_dt": event_dt, "arrival_iso": display_arrival_iso,
                "departure_iso": departure_dt.isoformat() if departure_dt else "",
                "event_kind": event_kind, "source_line_id": train.get("source_line_id", source_line_id),
                "rank_group": LIBERTY_COUPLED_GROUPS.get(train_number_text, f"{source_line_id}-{train_number_text}"),
            })
            # 遅延表示の呼び出し経路を確認する診断ログ（路線・駅・列車ごとに1回）。
            if source_line_id in {"utsunomiya", "ueno_tokyo", "shonan_shinjuku"}:
                _jr_callsite_key = (source_line_id, str(source_station), str(train.get("train_number", "")))
                if _jr_callsite_key not in JR_GTFS_RT_DIAGNOSTIC_CALLSITE:
                    JR_GTFS_RT_DIAGNOSTIC_CALLSITE.add(_jr_callsite_key)
                    app.logger.warning(
                        "JR東日本GTFS-RT: 遅延判定処理に到達 / 路線=%s / 駅=%s / 列車=%s / 列車ID登録数=%s",
                        source_line_id, source_station, train.get("train_number", ""),
                        len(train.get("odpt_train_ids") or []),
                    )
                # 遅延表示はJR東日本の列車に限定。元の時刻・並び順・列車の高さは維持する。
                scheduled_display_time = departure or arrival
                delay_seconds = _jr_train_realtime_delay(
                    train, source_station,
                    "departure" if departure else "arrival",
                    scheduled_display_time,
                )
                if delay_seconds and scheduled_display_time:
                    try:
                        base_hour, base_minute = (int(part) for part in scheduled_display_time.split(":"))
                        delayed_dt = now.replace(hour=base_hour, minute=base_minute, second=0, microsecond=0) + timedelta(seconds=delay_seconds)
                        trains[-1]["delay_original_time"] = scheduled_display_time
                        trains[-1]["delay_new_time"] = delayed_dt.strftime("%H:%M")
                    except (TypeError, ValueError):
                        pass
        return {"info": source_info, "trains": trains}

    departures_by_direction = {}
    if station:
        direction_sources = {"上り": [(line_id, station)], "下り": [(line_id, station)]}
        # 日比谷線の駅時刻表には、東武伊勢崎線側に登録された
        # THライナーの日比谷線内の停車時刻も表示する。
        if line_id == "hibiya" and station in HIBIYA_STATIONS:
            direction_sources["上り"].append(("tobu_isesaki", station))
            direction_sources["下り"].append(("tobu_isesaki", station))
        # 湘南新宿ライン北行には、新宿発・東武日光／鬼怒川温泉行の直通特急を
        # 宇都宮線側に登録された新宿～大宮間の時刻データから取り込む。
        if line_id == "shonan_shinjuku" and station in SHONAN_STATIONS:
            direction_sources["上り"].append(("utsunomiya", station))
        # 東武日光線の駅時刻表には、鬼怒川線からの浅草直通列車も表示する。
        if line_id == "tobu_nikko" and station in NIKKO_STATIONS:
            direction_sources["上り"].append(("tobu_kinugawa", station))
            # 鬼怒川線特急の下りも、日光線と共用する区間の停車駅に表示する。
            # 下今市駅下りは既存の表示対象外ルールを collect_direction 側で維持する。
            direction_sources["下り"].append(("tobu_kinugawa", station))
        # 新栃木駅では、東武宇都宮線・日光線の直通列車を両路線の駅時刻表に表示する。
        # 南栗橋方面へ向かう上り列車は、宇都宮線側・日光線側の両データを参照する。
        if station == "新栃木" and line_id == "tobu_utsunomiya":
            direction_sources["上り"].append(("tobu_nikko", station))
        if station == "新栃木" and line_id == "tobu_nikko":
            direction_sources["上り"].append(("tobu_utsunomiya", station))
            direction_sources["下り"].append(("tobu_utsunomiya", station))
        # 栃木駅は東武宇都宮線・日光線で共用するため、日光線側で宇都宮線列車も参照する。
        if line_id == "tobu_nikko" and station == "栃木":
            direction_sources["下り"].append(("tobu_utsunomiya", station))
        # 浅草方面へ直通する日光線・鬼怒川線・伊勢崎線の特急は、
        # 東武動物公園～浅草間ではスカイツリーラインの駅時刻表にも集約する。
        if line_id == "tobu_skytree" and station in SKYTREE_STATIONS:
            direction_sources["上り"].extend([("tobu_nikko", station), ("tobu_kinugawa", station), ("tobu_isesaki", station)])
            direction_sources["下り"].extend([("tobu_nikko", station), ("tobu_kinugawa", station), ("tobu_isesaki", station)])
        # 館林駅の上りは伊勢崎線に表示し、佐野線からの普通列車も取り込む。
        if line_id == "tobu_isesaki" and station == "館林":
            direction_sources["上り"].append(("tobu_sano", station))
            # 館林駅の伊勢崎線下りには、伊勢崎線から佐野線へ直通する特急区間を表示する。
            # 普通列車の下りは、従来どおり東武佐野線の館林駅時刻表に表示する。
        # 東武動物公園では上りの表示路線をスカイツリーラインに統一し、
        # 日光線・鬼怒川線からの直通列車も集約する。
        if station == "東武動物公園" and line_id in {"tobu_nikko", "tobu_isesaki"}:
            direction_sources["上り"] = [("tobu_skytree", station), ("tobu_nikko", station), ("tobu_kinugawa", station)]
            if line_id == "tobu_isesaki":
                direction_sources["上り"].append(("tobu_isesaki", station))
        # スカイツリーライン東武動物公園は上り・下りの両方向を表示。
        if station == "東武動物公園" and line_id == "tobu_skytree":
            direction_sources["上り"] = [("tobu_skytree", station), ("tobu_nikko", station), ("tobu_kinugawa", station), ("tobu_isesaki", station)]
        # スカイツリーライン東武動物公園の下りは日光線・鬼怒川線・伊勢崎線を統合。
        if station == "東武動物公園" and line_id == "tobu_skytree":
            direction_sources["下り"] = [("tobu_nikko", station), ("tobu_kinugawa", station), ("tobu_isesaki", station)]
        for direction, sources in direction_sources.items():
            sections = [collect_direction(src_line, src_station, direction) for src_line, src_station in sources]
            sections = [section for section in sections if section]
            if not sections:
                continue
            combined = []
            for section in sections:
                combined.extend(section["trains"])
            # 東武日光線・新栃木駅の下りには、東武日光線（南栗橋・栃木・新栃木始発）
            # の東武宇都宮行列車を表示しない。上りや東武宇都宮線側の表示には影響させない。
            if line_id == "tobu_nikko" and station == "新栃木" and direction == "下り":
                combined = [
                    item for item in combined
                    if str(item.get("destination", "")).strip() != "東武宇都宮"
                ]
            # 新栃木駅では宇都宮線側・日光線側の両方に同じ直通列車が登録されるため、
            # 同一列車番号・同一時刻の重複だけを除いて表示する。
            if (
                (line_id in {"tobu_utsunomiya", "tobu_nikko"} and station == "新栃木" and direction == "上り")
                or (line_id in {"tobu_skytree", "tobu_isesaki"} and station == "東武動物公園" and direction == "上り")
                or (line_id == "tobu_skytree" and station in SKYTREE_STATIONS)
            ):
                unique_trains = []
                seen_trains = set()
                for item in combined:
                    key = (str(item.get("train_number", "")), str(item.get("time", "")))
                    if key in seen_trains:
                        continue
                    seen_trains.add(key)
                    unique_trains.append(item)
                combined = unique_trains
            # 駅時刻表では、日をまたぐ0時台・1時台を前日23時台の後ろに並べる。
            # 運行判定に使う sort_dt は変更せず、一覧表示の順序だけを調整する。
            def station_display_sort_key(item):
                minutes = int(item.get("time_minutes", 0))
                if minutes < 120:
                    minutes += 24 * 60
                return (minutes, 0 if "けごん" in str(item.get("type", "")) else 1)

            combined.sort(key=station_display_sort_key)
            # 連結列車は2本を1組として扱い、先発・次発の順位は発車時刻で判定する。
            rank_groups = {}
            for item in combined:
                rank_groups.setdefault(item.get("rank_group", item["train_number"]), []).append(item)

            def rank_departure_datetime(item):
                """順位判定用の発車日時。到着時刻では順位を決めない。"""
                value = item.get("departure_iso")
                if value:
                    try:
                        return datetime.fromisoformat(value)
                    except (TypeError, ValueError):
                        pass
                return None


            stopped_groups = [
                group for group in rank_groups.values()
                if any(item["is_stopped"] for item in group)
            ]

            # 発車時刻が現在時刻より後の列車を抽出する。
            future_groups = [
                group for group in rank_groups.values()
                if any(
                    (departure_dt := rank_departure_datetime(item)) is not None
                    and departure_dt > now
                    for item in group
                )
            ]

            # 停車中の列車は、複数あってもすべて「停車中」と表示する。
            for group in stopped_groups:
                for item in group:
                    if item["is_stopped"]:
                        item["status_label"] = "停車中"

            # 各列車グループの最も早い発車時刻で並べる。
            future_groups.sort(key=lambda group: min(
                rank_departure_datetime(item)
                for item in group
                if rank_departure_datetime(item) is not None
                and rank_departure_datetime(item) > now
            ))

            # 発車時刻が同じ列車には同じ順位を付ける。
            # 停車中かどうか、到着時刻は順位に影響させない。
            next_rank = 1
            previous_departure_minute = None

            for group in future_groups:
                eligible_departures = [
                    rank_departure_datetime(item)
                    for item in group
                    if rank_departure_datetime(item) is not None
                    and rank_departure_datetime(item) > now
                ]

                if not eligible_departures:
                    continue

                departure_minute = min(
                    value.replace(second=0, microsecond=0)
                    for value in eligible_departures
                )

                if (
                    previous_departure_minute is not None
                    and departure_minute != previous_departure_minute
                ):
                    next_rank += 1

                for item in group:
                    item["upcoming_rank"] = next_rank

                previous_departure_minute = departure_minute

            # 停車中の全列車と、発車時刻順で先発・次発となる列車を含める。
            ranked_groups = [
                group for group in rank_groups.values()
                if (
                    any(item["is_stopped"] for item in group)
                    or any(
                        item.get("upcoming_rank", 0) <= 2
                        and item.get("upcoming_rank", 0) > 0
                        for item in group
                    )
                )
            ]

            # テンプレートへ渡す従来形式の next_trains も、選ばれた連結グループ全体で作る。
            # v14ではグループ化に伴い ranked_now の代入が抜け、駅時刻表表示時に NameError になっていた。
            ranked_now = [item for group in ranked_groups for item in group]
            for item in combined:
                item.setdefault("upcoming_rank", 0)
                item["event_iso"] = item["sort_dt"].isoformat()
                item.pop("sort_dt", None)
            info = sections[0]["info"]
            # 館林駅の伊勢崎線時刻表は、上下とも伊勢崎線の方面案内に統一する。
            if line_id == "tobu_isesaki" and station == "館林":
                info = dict(info)
                info["direction_label"] = {
                    "上り": "羽生･久喜･北千住･浅草方面",
                    "下り": "足利市･太田･伊勢崎･赤城方面",
                }.get(direction, info.get("direction_label", ""))
            if line_id == "tobu_skytree":
                # 直通列車を複数路線から集約しても、方面案内は駅別の原稿どおりにする。
                info = TIMETABLE_LINE_CONFIG["tobu_skytree"]["stations"].get(station, {}).get(direction, {"direction_label": "", "platform": ""})
            if len(sections) > 1 and line_id not in {"shonan_shinjuku", "tobu_skytree"} and not (line_id == "tobu_utsunomiya" and station == "新栃木"):
                info = dict(info)
                if line_id == "tobu_nikko":
                    # 直通列車を統合しても、東武日光線の駅別に指定した方面案内を維持する。
                    info = TIMETABLE_LINE_CONFIG["tobu_nikko"]["stations"].get(station, {}).get(
                        direction, {"direction_label": "", "platform": ""}
                    )
                else:
                    info["direction_label"] = "東武日光線・東武伊勢崎線方面"
            # 東武動物公園駅は、日光線・伊勢崎線とも同じ上り方面案内を表示する。
            if station == "東武動物公園" and direction == "上り" and line_id in {"tobu_nikko", "tobu_isesaki"}:
                info = {
                    "direction_label": "春日部･北千住･中目黒･中央林間方面",
                    "platform": info.get("platform", ""),
                }
            # 館林駅の東武伊勢崎線上りは、佐野線列車を統合した場合でも
            # 伊勢崎線側の方面案内を優先し、統合時の共通案内で上書きさせない。
            if line_id == "tobu_isesaki" and station == "館林" and direction == "上り":
                info = dict(info)
                info["direction_label"] = "羽生･久喜･北千住･浅草方面"
            display_direction = direction
            if line_id in {"ueno_tokyo", "shonan_shinjuku"}:
                display_direction = "北行" if direction == "上り" else "南行"
            departures_by_direction[display_direction] = {
                "info": info, "trains": combined, "next_trains": ranked_now,
                "has_arrival_times": any(item["arrival_iso"] for item in combined),
            }
        if line_id in {"ueno_tokyo", "shonan_shinjuku"}:
            departures_by_direction = {
                key: departures_by_direction[key]
                for key in ("南行", "北行") if key in departures_by_direction
            }

    line_en_names = {
        "ryomo": "Ryōmō Line", "utsunomiya": "Utsunomiya Line", "ueno_tokyo": "Ueno-Tōkyō Line",
        "shonan_shinjuku": "Shōnan-Shinjuku Line", "tobu_skytree": "TOBU SKYTREE Line",
        "tobu_nikko": "Tobu Nikko Line", "tobu_kinugawa": "Tobu Kinugawa Line", "tobu_utsunomiya": "Tobu Utsunomiya Line",
        "tobu_isesaki": "Tobu Isesaki Line", "tobu_sano": "Tobu Sano Line",
    }
    # 駅ページの乗り換え候補を生成する。
    # 上野東京ラインは宇都宮線と一体として扱い、東京駅だけ独立候補にする。
    # 湘南新宿ラインは宇都宮線と共用する土呂～宇都宮間では候補にしない。
    timetable_transfer_options = []
    if station:
        shonan_shared_stations = set(
            SHONAN_STATIONS[:SHONAN_STATIONS.index("土呂") + 1]
        ) if "土呂" in SHONAN_STATIONS else set()
        utsunomiya_shared_stations = set(UTSUNOMIYA_TIMETABLE_STATIONS.keys())

        for target_line_id, target_config in TIMETABLE_LINE_CONFIG.items():
            # 駅ページの乗り換え候補には東武鬼怒川線を表示しない。
            if target_line_id in {line_id, "tobu_kinugawa"}:
                continue

            # 上野東京ラインは原則として東京駅だけ候補にする。
            # ただし湘南新宿ラインとの乗り換え駅である横浜・戸塚・大船では表示する。
            if target_line_id == "ueno_tokyo" and station not in {"東京", "横浜", "戸塚", "大船"}:
                continue

            # 上野東京ライン東京駅では、宇都宮線を乗り換え候補にしない。
            if (
                line_id == "ueno_tokyo"
                and station == "東京"
                and target_line_id == "utsunomiya"
            ):
                continue

            # 東武日光線・東武宇都宮線の栃木駅は同一駅として扱い、
            # お互いを乗り換え候補として表示しない。
            if (
                station == "栃木"
                and {line_id, target_line_id} == {"tobu_nikko", "tobu_utsunomiya"}
            ):
                continue

            # 湘南新宿ラインと宇都宮線の共用区間は乗り換え扱いにしない。
            if (
                target_line_id == "shonan_shinjuku"
                and station in shonan_shared_stations
                and station in utsunomiya_shared_stations
            ):
                continue

            target_stations = target_config.get("stations", {})
            if station in target_stations:
                timetable_transfer_options.append({
                    "line_id": target_line_id,
                    "line_name": target_config.get("name", target_line_id),
                    "station": station,
                })

    # 駅ページの「隣の駅」候補。
    # 通常駅は各路線の駅順から前後駅を自動生成し、乗換駅などは個別指定を優先する。
    neighbor_station_lists = {
        "ryomo": list(TIMETABLE_STATIONS.keys()),
        "utsunomiya": list(UTSUNOMIYA_TIMETABLE_STATIONS.keys()),
        "ueno_tokyo": list(UTSUNOMIYA_TIMETABLE_STATIONS.keys()) + UTL_TOKAIDO[1:],
        "shonan_shinjuku": SHONAN_STATIONS,
        "tobu_skytree": SKYTREE_STATIONS,
        "tobu_nikko": NIKKO_STATIONS,
        "tobu_kinugawa": KINUGAWA_STATIONS,
        "tobu_utsunomiya": UTSUNOMIYA_TOHBU_STATIONS,
        "tobu_isesaki": ISESAKI_STATIONS,
        "tobu_sano": SANO_STATIONS,
    }
    # 路線をまたぐ駅や、通常の隣接駅以外も表示したい駅の個別設定。
    timetable_neighbor_overrides = {
        ("tobu_utsunomiya", "新栃木"): [
            ("tobu_utsunomiya", "野州平川"),
            ("tobu_utsunomiya", "栃木"),
        ],
        ("tobu_nikko", "栃木"): [
            ("tobu_nikko", "新大平下"),
            ("tobu_nikko", "新栃木"),
            ("tobu_utsunomiya", "新栃木"),
        ],
        ("tobu_skytree", "東武動物公園"): [
            ("tobu_nikko", "杉戸高野台"),
            ("tobu_isesaki", "和戸"),
            ("tobu_skytree", "姫宮"),
        ],
        ("tobu_skytree", "曳舟"): [
            ("tobu_skytree", "東向島"),
            ("tobu_skytree", "とうきょうスカイツリー"),
            ("tobu_skytree", "押上"),
        ],
        ("tobu_skytree", "とうきょうスカイツリー"): [
            ("tobu_skytree", "曳舟"),
            ("tobu_skytree", "浅草"),
        ],
        ("tobu_skytree", "押上"): [("tobu_skytree", "曳舟")],
        ("ueno_tokyo", "東京"): [
            ("utsunomiya", "上野"),
            ("ueno_tokyo", "新橋"),
        ],
        ("shonan_shinjuku", "大宮"): [
            ("utsunomiya", "土呂"),
            ("shonan_shinjuku", "浦和"),
        ],
        ("utsunomiya", "土呂"): [
            ("utsunomiya", "東大宮"),
            ("utsunomiya", "大宮"),
            ("shonan_shinjuku", "大宮"),
        ],
    }

    neighbor_pairs = timetable_neighbor_overrides.get((line_id, station))
    if neighbor_pairs is None and station:
        route_stations = neighbor_station_lists.get(line_id, list(stations.keys()))
        try:
            station_index = route_stations.index(station)
        except ValueError:
            neighbor_pairs = []
        else:
            neighbor_pairs = []
            if station_index > 0:
                neighbor_pairs.append((line_id, route_stations[station_index - 1]))
            if station_index + 1 < len(route_stations):
                neighbor_pairs.append((line_id, route_stations[station_index + 1]))

    # 日光線は全駅で隣駅候補の上下を反転。宇都宮線は新栃木以外で反転。
    if line_id == "tobu_nikko" or (line_id == "tobu_utsunomiya" and station != "新栃木"):
        neighbor_pairs = list(reversed(neighbor_pairs or []))

    timetable_neighbor_options = []
    for neighbor_line_id, neighbor_station in (neighbor_pairs or []):
        neighbor_config = TIMETABLE_LINE_CONFIG.get(neighbor_line_id, {})
        if neighbor_station not in neighbor_config.get("stations", {}):
            continue
        timetable_neighbor_options.append({
            "line_id": neighbor_line_id,
            "line_name": neighbor_config.get("name", neighbor_line_id),
            "station": neighbor_station,
        })

    return render_template(
        "timetable.html", station=station, stations=stations, station_names=station_names,
        station_info=stations.get(station, {}), departures_by_direction=departures_by_direction,
        line_name=line_data.get("name", "時刻表"), line_id=line_id, line_en_name=line_en_names.get(line_id, line_data.get("name", "Timetable")),
        line_color=TIMETABLE_LINE_CONFIG.get(line_id, {}).get("color", "#077AE3"),
        timetable_transfer_options=timetable_transfer_options,
        timetable_neighbor_options=timetable_neighbor_options,
        now_label=now.strftime("%Y/%m/%d %H:%M"),
        operating_day_label="土休日" if now.weekday() >= 5 or jpholiday.is_holiday(now.date()) else "平日",
    )

@app.route("/train/<train_number>", defaults={"line_id": "ryomo"}, methods=["GET"])
@app.route("/train/<line_id>/<train_number>", methods=["GET"])
def train_detail(train_number, line_id):
    """列車ごとの全停車駅・到着時刻・発車時刻を表示する。"""
    line_data = timetable_line_data(line_id)
    if line_data is None:
        abort(404)
    train_candidates = [item for item in line_data.get("trains", [])
                        if str(item.get("train_number", "")) == str(train_number)]
    requested_station = request.args.get("station", "").strip()

    # 同じ列車番号の平日版・土休日版を取り違えないよう、
    # URLで運転日が指定されていればそれを優先し、なければ現在の日付で選ぶ。
    requested_day = request.args.get("operating_day", "").strip()
    local_today = datetime.now(timezone(timedelta(hours=9))).date()
    if requested_day not in {"平日", "土休日"}:
        requested_day = "土休日" if local_today.weekday() >= 5 or jpholiday.is_holiday(local_today) else "平日"

    day_candidates = [
        item for item in train_candidates
        if requested_day in item.get("operating_days", ["毎日"])
        or "毎日" in item.get("operating_days", [])
    ]
    if day_candidates:
        train_candidates = day_candidates

    # 同じ列車番号に日付限定版と通常版がある場合、今日の運転条件に
    # 合うレコードを優先する（例：きらきら足利イルミの車両数違い、
    # 期間限定の停車駅変更）。日付限定版を単に先頭から選ばない。
    today_mmdd = local_today.strftime("%m-%d")
    date_matched_candidates = [
        item for item in train_candidates
        if (
            today_mmdd in item.get("operating_dates", [])
            if item.get("operating_dates")
            else today_mmdd not in item.get("excluded_dates", [])
        )
    ]
    if date_matched_candidates:
        train_candidates = date_matched_candidates

    # 駅時刻表から開いた駅を含むレコードを優先する。
    train = next((item for item in train_candidates
                  if requested_station and requested_station in item.get("stops", {})),
                 train_candidates[0] if train_candidates else None)
    if train is None:
        abort(404)

    display_train = dict(train)

    train_number_text = str(train.get("train_number", ""))
    suffix = train_number_text[-1] if train_number_text and train_number_text[-1].isalpha() else ""

    # 両数を初期化
    base_cars = str(train.get("cars", "")).replace("両", "")

    if suffix:
        # 始発駅に応じて両数を統一
        service_origin = str(
            get_train_service_origin(train) or train.get("origin", "")
        ).strip()

        if service_origin in {"渋谷", "清澄白河", "押上"}:
            base_cars = "10"
        elif service_origin in {"中目黒", "霞ケ関", "南千住"}:
            base_cars = "7"
        elif not base_cars:
            destination = str(train.get("destination", "")).strip()

            if str(train.get("type", "")).strip() == "THライナー" or destination in {"中目黒", "南千住", "六本木"}:
                base_cars = "7"
            elif destination in {"中央林間", "長津田", "鷺沼"}:
                base_cars = "10"

    # 東武各線の両数表示
    if line_id in {"tobu_nikko", "tobu_utsunomiya", "tobu_kinugawa"}:

        # 東武日光線の指定駅だけアルファベットを表示
        show_suffix = (
            line_id == "tobu_nikko"
            and (
                requested_station in {"東武動物公園", "幸手", "杉戸高野台"}
                or requested_station == "南栗橋"
            )
        )

        if show_suffix and suffix:
            display_train["cars"] = f"{suffix}{base_cars}両" if base_cars else suffix
        else:
            display_train["cars"] = f"{base_cars}両" if base_cars else ""

    else:
        display_train["cars"] = f"{suffix}{base_cars}両" if suffix and base_cars else f"{base_cars}両" if base_cars else suffix
    combined_stops = {name: dict(times) for name, times in train.get("stops", {}).items()}
    # 路線境界駅に時刻が登録されていない列車もあるため、
    # 時刻順だけでなく各区間の停車駅登録順も保持して結合する。
    segment_stop_sequences = [list(train.get("stops", {}).keys())]

    def merge_stop_times(source_stops):
        for station_name, station_times in (source_stops or {}).items():
            current = combined_stops.setdefault(station_name, {"arrival": None, "departure": None})
            for time_key in ("arrival", "departure"):
                if not current.get(time_key) and station_times.get(time_key):
                    current[time_key] = station_times[time_key]

    train_number_text = str(train.get("train_number", ""))
    suffix = train_number_text[-1:] if train_number_text else ""
    if train_number_text in {"2521Y", "1529E", "2523Y", "532M", "2551Y", "4533Y", "1641E", "2559Y", "1653E"}:
        display_train["cars"] = "10両(小金井から15両)"
    elif train_number_text == "524M":
        display_train["cars"] = "5両(小金井から15両)"
    elif train_number_text in {"1589E", "1657E"}:
        display_train["cars"] = "15両(平塚から10両)"

    # 列車時刻表では、全路線で編成記号や区間別の補足を付けず両数のみ表示する。
    cars_display_text = str(display_train.get("cars", "") or "").strip()
    cars_display_digits = "".join(ch for ch in cars_display_text if ch.isdigit())
    display_train["cars"] = f"{cars_display_digits}両" if cars_display_digits else ""

    # 宇都宮線から上野東京ライン・湘南新宿ラインへ直通する列車。
    route_segments = {
        "E": ["utsunomiya", "ueno_tokyo"],
        "Y": ["utsunomiya", "shonan_shinjuku"],
    }
    segment_ids = route_segments.get(suffix, [])
    if line_id in {"utsunomiya", "ueno_tokyo", "shonan_shinjuku"} and segment_ids:
        for segment_line_id in segment_ids:
            segment_data = timetable_line_data(segment_line_id)
            if not segment_data:
                continue
            matching_train = next((
                item for item in segment_data.get("trains", [])
                if str(item.get("train_number", "")) == train_number_text
                and item.get("operating_days", ["毎日"]) == train.get("operating_days", ["毎日"])
                and item.get("operating_dates", []) == train.get("operating_dates", [])
                and item.get("excluded_dates", []) == train.get("excluded_dates", [])
            ), None)
            if matching_train:
                merge_stop_times(matching_train.get("stops", {}))
                if matching_train.get("origin"):
                    display_train["origin"] = matching_train["origin"]

    # 特急の直通運転（東武日光線↔湘南新宿ライン、両毛線↔宇都宮線）も
    # 列車名・始発駅・終着駅・運転日が一致する別路線データを結合する。
    train_name = train.get("train_name")
    if train.get("type") == "特急" and train_name:
        connected_groups = [
            {"tobu_nikko", "shonan_shinjuku"},
            {"utsunomiya", "tobu_nikko"},
            {"ryomo", "utsunomiya"},
        ]
        connected_group = next((group for group in connected_groups if line_id in group), set())
        all_data = load_timetable_data().get("lines", [])
        for other_line in all_data:
            other_line_id = other_line.get("id")
            if other_line_id == line_id or other_line_id not in connected_group:
                continue
            matching_train = next((
                item for item in other_line.get("trains", [])
                if item.get("type") == "特急"
                and item.get("train_name") == train_name
                and item.get("origin") == train.get("origin")
                and item.get("destination") == train.get("destination")
                and item.get("operating_days", ["毎日"]) == train.get("operating_days", ["毎日"])
                and item.get("operating_dates", []) == train.get("operating_dates", [])
                and item.get("excluded_dates", []) == train.get("excluded_dates", [])
            ), None)
            if matching_train:
                merge_stop_times(matching_train.get("stops", {}))
        display_train["type"] = train_name

    # 東武動物公園駅をまたぐ東武特急は、スカイツリーライン・日光線・
    # 伊勢崎線の各データに同じ列車番号で区間ごとに登録されている。
    # through_service_id が付いていないデータもあるため、列車番号に加え、
    # 始発・終着駅、列車種別、方向、運転日が一致する区間を結合する。
    TOBU_THROUGH_SEGMENT_LINES = {"tobu_skytree", "tobu_nikko", "tobu_isesaki", "tobu_kinugawa", "tobu_utsunomiya", "tobu_sano"}
    if line_id in TOBU_THROUGH_SEGMENT_LINES:
        # 東武各線の境界で分割登録された列車は、列車番号を主キーとして
        # 同一列車の区間データを結合する。区間ごとに origin/destination が
        # 異なる場合があるため、両者の一致は必須条件にしない。
        all_data = load_timetable_data().get("lines", [])
        operating_signature = (
            train.get("operating_days", ["毎日"]),
            train.get("operating_dates", []),
            train.get("excluded_dates", []),
        )
        included_segments = {(line_id, id(train))}
        expanded = True
        while expanded:
            expanded = False
            known_stations = set(combined_stops)
            for other_line in all_data:
                other_line_id = other_line.get("id")
                if other_line_id not in TOBU_THROUGH_SEGMENT_LINES or other_line_id == line_id:
                    continue
                for item in other_line.get("trains", []):
                    segment_key = (other_line_id, id(item))
                    if segment_key in included_segments:
                        continue
                    if str(item.get("train_number", "")) != train_number_text:
                        continue
                    if item.get("type") != train.get("type"):
                        continue
                    if item.get("direction") != train.get("direction"):
                        continue
                    if (item.get("operating_days", ["毎日"]), item.get("operating_dates", []), item.get("excluded_dates", [])) != operating_signature:
                        continue
                    item_stops = item.get("stops", {})
                    # 同じ列車番号でも別列車の誤結合を防ぐため、駅の重複が必要。
                    if not known_stations.intersection(item_stops):
                        continue
                    merge_stop_times(item_stops)
                    segment_stop_sequences.append(list(item_stops.keys()))
                    included_segments.add(segment_key)
                    expanded = True

    # 列車番号が変わる直通列車（320M→1538E、2823M→823Mなど）も全区間を結合する。
    through_service_id = train.get("through_service_id")
    if through_service_id:
        all_data = load_timetable_data().get("lines", [])
        for other_line in all_data:
            for matching_train in other_line.get("trains", []):
                if matching_train.get("through_service_id") != through_service_id:
                    continue
                if other_line.get("id") == line_id and str(matching_train.get("train_number", "")) == train_number_text:
                    continue
                merge_stop_times(matching_train.get("stops", {}))
                sequence = list(matching_train.get("stops", {}).keys())
                if sequence:
                    segment_stop_sequences.append(sequence)

        # 日比谷線直通は、東武日光線側とスカイツリーライン側で
        # 運転日別 through_service_id が異なるデータがある。
        # 東武動物公園の発着時刻が一致する同一列車を手掛かりに区間を接続する。
        if str(through_service_id).startswith("tokyo-metro-hibiya-") and len(segment_stop_sequences) == 1:
            source_stops = train.get("stops", {})
            matched_segment = None
            for candidate_line in all_data:
                if candidate_line.get("id") != "tobu_skytree":
                    continue
                for candidate_train in candidate_line.get("trains", []):
                    if (str(candidate_train.get("train_number", "")) != train_number_text
                            or candidate_train.get("origin") != train.get("origin")
                            or candidate_train.get("destination") != train.get("destination")):
                        continue
                    candidate_stops = candidate_train.get("stops", {})
                    for station_name in set(source_stops).intersection(candidate_stops):
                        source_time = source_stops[station_name]
                        candidate_time = candidate_stops[station_name]
                        if any(source_time.get(key) and source_time.get(key) == candidate_time.get(key)
                               for key in ("arrival", "departure")):
                            matched_segment = candidate_train
                            break
                    if matched_segment:
                        break
                if matched_segment:
                    break
            if matched_segment:
                matched_service_id = matched_segment.get("through_service_id")
                for candidate_line in all_data:
                    for candidate_train in candidate_line.get("trains", []):
                        is_matched_skytree = candidate_train is matched_segment
                        is_matching_hibiya_segment = (
                            candidate_line.get("id") == "hibiya"
                            and str(candidate_train.get("train_number", "")) == train_number_text
                            and candidate_train.get("origin") == train.get("origin")
                            and candidate_train.get("destination") == train.get("destination")
                            and any(
                                any(
                                    candidate_train.get("stops", {}).get(station_name, {}).get(key)
                                    and candidate_train.get("stops", {}).get(station_name, {}).get(key)
                                    == matched_segment.get("stops", {}).get(station_name, {}).get(key)
                                    for key in ("arrival", "departure")
                                )
                                for station_name in set(candidate_train.get("stops", {})).intersection(matched_segment.get("stops", {}))
                            )
                        )
                        if is_matched_skytree or is_matching_hibiya_segment:
                            candidate_stops = candidate_train.get("stops", {})
                            merge_stop_times(candidate_stops)
                            sequence = list(candidate_stops.keys())
                            if sequence:
                                segment_stop_sequences.append(sequence)

        # 始発駅・終着駅は、区間データの時刻を単純な数値比較で決めない。
        # 23時台から0時台へ日付をまたぐ列車では、00:xxの方が小さくなるため、
        # min()/max() で判定すると始発駅を誤る。元データの始発・終着駅を維持する。

    # 路線をまたいで結合した場合も、始発駅を基準に実際の時系列で停車駅を並べる。
    # 23時台→0時台のように日付をまたぐ列車は、0時台の時刻を翌日分として扱う。
    origin_station_name = str(display_train.get("origin", train.get("origin", ""))).strip()
    origin_times = combined_stops.get(origin_station_name, {})
    if not (origin_times.get("departure") or origin_times.get("arrival")):
        origin_times = train.get("stops", {}).get(origin_station_name, {})
    origin_value = origin_times.get("departure") or origin_times.get("arrival")
    try:
        origin_hour, origin_minute = (int(part) for part in origin_value.split(":"))
        origin_minutes = origin_hour * 60 + origin_minute
    except (AttributeError, TypeError, ValueError):
        origin_minutes = None

    def stop_time_key(item):
        times = item[1]
        value = times.get("arrival") or times.get("departure") or "99:99"
        try:
            hour, minute = (int(part) for part in value.split(":"))
            total_minutes = hour * 60 + minute
            # 始発時刻より前の時刻は翌日分として扱う。
            # 0時台は24時台、1時台は25時台となり、23時台の後ろに並ぶ。
            if origin_minutes is not None and total_minutes < origin_minutes:
                total_minutes += 24 * 60
            return total_minutes
        except (TypeError, ValueError):
            return 48 * 60

    # 同じ列車番号で登録された東武各線の区間を、共通する東武動物公園駅で
    # 接続する。境界駅の時刻が空欄でも、区間ごとの停車駅順から正しい位置に置く。
    ordered_station_names = list(segment_stop_sequences[0]) if segment_stop_sequences else []
    remaining_sequences = [seq for seq in segment_stop_sequences[1:] if seq]
    while remaining_sequences:
        joined = False
        for sequence_index, sequence in enumerate(remaining_sequences):
            if ordered_station_names and sequence[0] == ordered_station_names[-1]:
                ordered_station_names.extend(name for name in sequence[1:] if name not in ordered_station_names)
            elif ordered_station_names and sequence[-1] == ordered_station_names[0]:
                ordered_station_names = [name for name in sequence[:-1] if name not in ordered_station_names] + ordered_station_names
            elif ordered_station_names and sequence[0] in ordered_station_names:
                overlap_index = ordered_station_names.index(sequence[0])
                ordered_station_names = ordered_station_names[:overlap_index + 1] + [
                    name for name in sequence[1:] if name not in ordered_station_names
                ]
            elif ordered_station_names and sequence[-1] in ordered_station_names:
                overlap_index = ordered_station_names.index(sequence[-1])
                ordered_station_names = [
                    name for name in sequence[:-1] if name not in ordered_station_names
                ] + ordered_station_names[overlap_index:]
            else:
                continue
            remaining_sequences.pop(sequence_index)
            joined = True
            break
        if not joined:
            # 接続点が見つからないデータは、誤った順序で連結せず時刻順の補完に回す。
            break

    is_th_liner = str(train.get("type", "")).strip() == "THライナー"
    is_hanzomon_through = (
        str(through_service_id or "").startswith("tokyo-metro-hanzomon-")
        or str(train.get("destination", "")).strip() in {"中央林間", "長津田", "鷺沼"}
        or str(train.get("origin", "")).strip() in {"中央林間", "長津田", "鷺沼"}
    )
    # 日比谷線直通は、運転日と列車番号が完全一致するIDだけを対象にする。
    # 行先・始発駅だけでの推測や、列車番号の部分一致による誤判定は行わない。
    hibiya_train_number = str(train.get("train_number", "")).strip()
    hibiya_days = set(train.get("operating_days") or [])
    if hibiya_days >= {"平日", "土休日"}:
        hibiya_day_key = "毎日"
    elif "平日" in hibiya_days:
        hibiya_day_key = "平日"
    elif "土休日" in hibiya_days:
        hibiya_day_key = "土休日"
    else:
        hibiya_day_key = "・".join(sorted(hibiya_days)) if hibiya_days else "不明"
    expected_hibiya_service_id = (
        f"tokyo-metro-hibiya-{hibiya_day_key}-{hibiya_train_number}"
        if hibiya_train_number else ""
    )
    is_hibiya_through = bool(
        hibiya_train_number
        and str(through_service_id or "") == expected_hibiya_service_id
    )

    if is_th_liner:
        # THライナーは東武伊勢崎線・スカイツリーラインの区間データが分かれている。
        # 東武動物公園駅を境に、実際の運転順で1本の列車として表示する。
        # 北千住は通過駅なので、時刻が登録されていない状態のまま経路上に残す。
        hibiya_order = [
            "中目黒", "恵比寿", "広尾", "六本木", "神谷町", "虎ノ門ヒルズ",
            "霞ケ関", "日比谷", "銀座", "東銀座", "築地", "八丁堀",
            "茅場町", "人形町", "小伝馬町", "秋葉原", "仲御徒町", "上野",
            "入谷", "三ノ輪", "南千住", "北千住",
        ]
        if train.get("direction") == "下り":
            th_route_order = hibiya_order + [
                "新越谷", "せんげん台", "春日部", "東武動物公園", "久喜",
            ]
        else:
            th_route_order = [
                "久喜", "東武動物公園", "春日部", "せんげん台", "新越谷",
            ] + list(reversed(hibiya_order))
        for station_name in th_route_order:
            combined_stops.setdefault(station_name, {"arrival": None, "departure": None})
        ordered_stops = [(name, combined_stops[name]) for name in th_route_order]
        # 将来データにこの順序以外の停車駅が追加された場合も、時刻順で後ろに捨てず補完する。
        ordered_stops.extend(sorted(
            ((name, times) for name, times in combined_stops.items() if name not in th_route_order),
            key=stop_time_key,
        ))
        # 始発駅・終着駅はデータの destination/origin を維持する。
    elif is_hanzomon_through:
        # 東武線から半蔵門線・田園都市線へ向かう列車は、曳舟→押上→渋谷の順にする。
        # メトロ側の時刻データが欠けている列車でも駅順を省略しない（時刻は—表示）。
        hanzomon_route = [
            "押上", "錦糸町", "住吉", "清澄白河", "水天宮前", "三越前",
            "大手町", "神保町", "九段下", "半蔵門", "永田町",
            "青山一丁目", "表参道", "渋谷",
        ]
        base_stops = sorted(
            ((name, times) for name, times in combined_stops.items() if name not in hanzomon_route),
            key=stop_time_key,
        )
        hanzomon_stops = [
            (name, combined_stops.get(name, {"arrival": None, "departure": None}))
            for name in hanzomon_route
        ]
        if str(train.get("origin", "")).strip() in {"中央林間", "長津田", "鷺沼"}:
            # 田園都市線始発の上り列車は、渋谷から押上へ進み東武線へ入る。
            hanzomon_stops.reverse()
            anchor = next((i for i, (name, _) in enumerate(base_stops) if name == "曳舟"), len(base_stops))
            ordered_stops = base_stops[:anchor] + hanzomon_stops + base_stops[anchor:]
        else:
            anchor = next((i + 1 for i, (name, _) in enumerate(base_stops) if name == "曳舟"), len(base_stops))
            ordered_stops = base_stops[:anchor] + hanzomon_stops + base_stops[anchor:]
        # origin / destination はデータに登録された値を維持する。
    elif is_hibiya_through:
        # 日比谷線直通は、始発・終着駅に合わせて東武線区間と日比谷線区間を
        # 正しい向きで連結する。特に南栗橋発・中目黒行は北千住から中目黒へ進む。
        hibiya_route = [
            "中目黒", "恵比寿", "広尾", "六本木", "神谷町", "虎ノ門ヒルズ",
            "霞ケ関", "日比谷", "銀座", "東銀座", "築地", "八丁堀",
            "茅場町", "人形町", "小伝馬町", "秋葉原", "仲御徒町", "上野",
            "入谷", "三ノ輪", "南千住", "北千住",
        ]
        base_stops = sorted(
            ((name, times) for name, times in combined_stops.items() if name not in hibiya_route),
            key=stop_time_key,
        )
        hibiya_stops = [
            (name, combined_stops.get(name, {"arrival": None, "departure": None}))
            for name in hibiya_route
        ]
        origin_name = str(train.get("origin", "")).strip()
        destination_name = str(train.get("destination", "")).strip()
        if origin_name in {"中目黒", "霞ケ関", "南千住"}:
            # 日比谷線始発で東武線方面へ向かう列車。
            ordered_stops = hibiya_stops + base_stops
        else:
            # 東武線始発で日比谷線終着へ向かう列車。北千住を重複させない。
            ordered_stops = base_stops + list(reversed(hibiya_stops[:-1]))
    elif line_id in TOBU_THROUGH_SEGMENT_LINES and len(segment_stop_sequences) > 1:
        ordered_stops = [(name, combined_stops[name]) for name in ordered_station_names if name in combined_stops]
        ordered_stops.extend(sorted(
            ((name, times) for name, times in combined_stops.items() if name not in ordered_station_names),
            key=stop_time_key,
        ))
        if ordered_station_names:
            # 始発駅は連結した停車駅順から補完できるが、行先はJSONのdestinationを保持する。
            display_train["origin"] = display_train.get("origin") or ordered_station_names[0]
    else:
        ordered_stops = sorted(combined_stops.items(), key=stop_time_key)
        if through_service_id and ordered_stops:
            display_train["origin"] = train.get("origin") or ordered_stops[0][0]

    # リバティりょうもう赤城行は、提供されたJSONに桐生線区間の時刻データがなく、
    # 伊勢崎線データが太田で終わっている。行先欄の赤城を最終駅として表示するが、
    # 未提供の途中駅・時刻は作らない。
    if ("リバティりょうもう" in str(train.get("train_name", ""))
            and str(train.get("destination", "")).strip() == "赤城"
            and "赤城" not in combined_stops):
        ordered_stops.append(("赤城", {"arrival": None, "departure": None}))

    # 始発駅の発車時刻を基準に日付を補正する。
    # 停車駅の結合順が一部入れ替わっていても、23時台より前の00時台・01時台を
    # 翌日分（24時台・25時台）として扱う。単純に「直前の時刻より小さいか」で
    # 判定すると、直通区間の駅順の乱れを日付変更と誤認するため、始発時刻を基準にする。
    for _, station_times in ordered_stops:
        for time_key in ("arrival", "departure"):
            raw_time = station_times.get(time_key)
            if is_th_liner or not raw_time:
                continue
            try:
                raw_hour, raw_minute = (int(part) for part in str(raw_time).split(":"))
                service_minute = raw_hour * 60 + raw_minute
                if origin_minutes is not None and service_minute < origin_minutes:
                    service_minute += 24 * 60
                display_hour, display_minute = divmod(service_minute, 60)
                station_times[time_key] = f"{display_hour:02d}:{display_minute:02d}"
            except (TypeError, ValueError):
                continue

    # 停車駅の結合順に乱れがあっても、補正後の時刻で時系列順に統一する。
    # 23時台の後に24時台（翌0時台）、25時台（翌1時台）が並ぶ。
    if origin_minutes is not None:
        def normalized_stop_sort_key(item):
            times = item[1]
            candidates = []
            for key in ("arrival", "departure"):
                value = times.get(key)
                if not value:
                    continue
                try:
                    hour, minute = (int(part) for part in str(value).split(":"))
                    candidates.append(hour * 60 + minute)
                except (TypeError, ValueError):
                    pass
            return min(candidates) if candidates else 48 * 60

        ordered_stops.sort(key=normalized_stop_sort_key)

    # 直通列車では、駅ごとに公開されている路線の時刻表へリンクする。
    stop_line_candidates = [line_id]
    if line_id in {"utsunomiya", "ueno_tokyo", "shonan_shinjuku"}:
        stop_line_candidates.extend(["utsunomiya", "ueno_tokyo", "shonan_shinjuku"])
    if line_id == "shonan_shinjuku":
        stop_line_candidates.extend(["tobu_nikko", "shonan_shinjuku"])
    if train.get("type") == "特急" and line_id in {"utsunomiya", "tobu_nikko"}:
        stop_line_candidates.extend(["utsunomiya", "tobu_nikko"])
    is_nikko_shinjuku_express = (
        train.get("type") == "特急" and
        ("日光" in str(train.get("train_name", "")) or
         "きぬがわ" in str(train.get("train_name", "")))
    )
    if is_nikko_shinjuku_express:
        stop_line_candidates.extend(["shonan_shinjuku", "tobu_nikko"])
    if line_id in {"ryomo", "utsunomiya"}:
        stop_line_candidates.extend(["ryomo", "utsunomiya"])
    if is_nikko_shinjuku_express:
        # JR側の停車駅は湘南新宿ライン、東武側は東武日光線を優先する。
        stop_line_candidates = ["shonan_shinjuku", "tobu_nikko"] + stop_line_candidates
    if line_id in {"tobu_skytree", "tobu_isesaki", "tobu_nikko", "hibiya"}:
        stop_line_candidates.extend(["hibiya"])
    if line_id in {"tobu_skytree", "tobu_isesaki", "tobu_nikko", "tobu_utsunomiya", "hanzomon"}:
        stop_line_candidates.extend(["hanzomon"])
    stop_line_candidates = list(dict.fromkeys(stop_line_candidates))

    stops = []
    for name, times in ordered_stops:
        # 時刻が両方とも空欄の駅は通過駅。列車時刻表には停車駅だけを表示する。
        if not times.get("arrival") and not times.get("departure"):
            continue
        service_id = str(train.get("through_service_id", ""))
        is_nikko_to_utsunomiya = (
            line_id == "tobu_nikko"
            and str(train.get("destination", "")).strip() == "東武宇都宮"
        )
        is_tobu_through_train = (
            service_id.startswith("tobu-utsunomiya-")
            or is_nikko_to_utsunomiya
        )
        if is_tobu_through_train:
            # 東武日光線・東武宇都宮線の直通列車は、各区間の駅ページへリンクする。
            # 新栃木は開いた列車時刻表の路線を優先する。
            if name == "新栃木":
                stop_line_id = line_id if line_id in {"tobu_utsunomiya", "tobu_nikko"} else "tobu_utsunomiya"
            elif name in NIKKO_STATIONS:
                stop_line_id = "tobu_nikko"
            elif name in UTSUNOMIYA_TOHBU_STATIONS:
                stop_line_id = "tobu_utsunomiya"
            else:
                stop_line_id = None
        elif service_id.startswith("tobu-liberty-ryomo-"):
            # リバティりょうもうは佐野線・伊勢崎線・スカイツリーラインの各区間へリンクする。
            # 境界駅は進行方向に応じて表示先を切り替える。
            if name == "館林":
                stop_line_id = "tobu_isesaki" if train.get("direction") == "上り" else "tobu_sano"
            elif name == "東武動物公園":
                stop_line_id = "tobu_skytree" if train.get("direction") == "上り" else "tobu_isesaki"
            elif name in SANO_STATIONS:
                stop_line_id = "tobu_sano"
            elif name in ISESAKI_STATIONS:
                stop_line_id = "tobu_isesaki"
            elif name in SKYTREE_STATIONS:
                stop_line_id = "tobu_skytree"
            else:
                stop_line_id = None
        elif name in HIBIYA_STATIONS and line_id.startswith("tobu_"):
            stop_line_id = "hibiya"
        elif name in HANZOMON_STATIONS and line_id.startswith("tobu_"):
            stop_line_id = "hanzomon"
        elif line_id in {"tobu_skytree", "tobu_isesaki", "tobu_sano", "tobu_nikko", "tobu_utsunomiya"}:
            # スカイツリーラインをまたいで日光線・伊勢崎線・佐野線へ直通する列車も、
            # 停車駅が存在する路線の駅時刻表へリンクする。
            destination_name = str(train.get("destination", "")).strip()
            if name in UTSUNOMIYA_TOHBU_STATIONS and destination_name == "東武宇都宮":
                stop_line_id = "tobu_utsunomiya"
            elif name in SKYTREE_STATIONS and line_id == "tobu_skytree":
                stop_line_id = "tobu_skytree"
            elif name in SANO_STATIONS and (line_id == "tobu_sano" or name != "館林"):
                stop_line_id = "tobu_sano"
            elif name in ISESAKI_STATIONS and (line_id == "tobu_isesaki" or name != "東武動物公園"):
                stop_line_id = "tobu_isesaki"
            elif name in NIKKO_STATIONS:
                stop_line_id = "tobu_nikko"
            elif name in UTSUNOMIYA_TOHBU_STATIONS:
                stop_line_id = "tobu_utsunomiya"
            elif name in SKYTREE_STATIONS:
                stop_line_id = "tobu_skytree"
            else:
                stop_line_id = None
        elif name == "館林" and line_id == "tobu_sano":
            # 東武佐野線の普通列車時刻表からは、上り・下りとも佐野線の館林駅ページへリンクする。
            # リバティりょうもうは上の専用分岐で伊勢崎線／佐野線を振り分ける。
            stop_line_id = "tobu_sano"
        elif name == "館林" and line_id in {"tobu_isesaki", "tobu_skytree"}:
            # 佐野線へ直通するリバティりょうもうの下りだけ佐野線へリンクする。
            # 伊勢崎線・桐生線の特急は、上下とも伊勢崎線の館林駅へリンクする。
            is_sano_through = str(train.get("through_service_id", "")).startswith("tobu-liberty-ryomo-")
            stop_line_id = "tobu_sano" if train.get("direction") == "下り" and is_sano_through else "tobu_isesaki"
        elif line_id == "tobu_isesaki":
            if name in SKYTREE_STATIONS:
                stop_line_id = "tobu_skytree"
            elif name in ISESAKI_STATIONS:
                stop_line_id = "tobu_isesaki"
            else:
                stop_line_id = None
        elif line_id in {"tobu_nikko", "tobu_kinugawa"}:
            # JR区間は湘南新宿ライン、東武動物公園～浅草はスカイツリーライン、
            # 東武日光線区間は東武日光線へリンクする。鬼怒川線固有駅はリンク対象外。
            if name in SHONAN_STATIONS:
                stop_line_id = "shonan_shinjuku"
            elif name in SKYTREE_STATIONS:
                stop_line_id = "tobu_skytree"
            elif name in NIKKO_STATIONS:
                stop_line_id = "tobu_nikko"
            else:
                stop_line_id = None
        else:
            stop_line_id = next((
                candidate for candidate in stop_line_candidates
                if name in TIMETABLE_LINE_CONFIG.get(candidate, {}).get("stations", {})
            ), None)
        if name in {"桐生", "岩宿", "国定", "伊勢崎", "駒形", "前橋大島", "前橋", "新前橋", "井野", "高崎問屋町", "高崎",
                    "黒磯", "那須塩原", "西那須野", "野崎", "矢板", "片岡", "蒲須坂", "氏家", "宝積寺", "岡本"}:
            stop_line_id = None
        stops.append({
            "station": name,
            "arrival": times.get("arrival"),
            "departure": times.get("departure"),
            "line_id": stop_line_id,
        })
    public_line_ids = set(TIMETABLE_LINE_CONFIG) - {"tobu_kinugawa"}
    back_line_id = request.args.get("back_line", "").strip()
    back_station = request.args.get("station", "").strip()
    if back_line_id not in public_line_ids:
        back_line_id = "tobu_nikko" if line_id == "tobu_kinugawa" else line_id

    # 駅時刻表から開いた場合は、開いた駅が属する路線名・カラーを
    # 列車時刻表のヘッダーにも引き継ぐ（例：東武日光線／スカイツリーライン）。
    display_line_id = line_id
    if (back_station and back_line_id in public_line_ids
            and back_station in TIMETABLE_LINE_CONFIG.get(back_line_id, {}).get("stations", {})
            and back_station in combined_stops):
        display_line_id = back_line_id

    # 特急列車の東武動物公園～浅草間は、開いた駅にかかわらず
    # 東武スカイツリーラインとして表示する。
    if (train.get("type") == "特急" and back_station in SKYTREE_STATIONS
            and back_station in combined_stops):
        display_line_id = "tobu_skytree"

    # 新栃木駅上りから開いた列車は、東武日光線の区間を走る場合、
    # 東武日光線の路線名・オレンジ色で表示する。
    # 東武宇都宮線内だけで完結する列車は、従来どおり宇都宮線表示を維持する。
    has_nikko_section = any(
        station_name in NIKKO_STATIONS
        and station_name not in UTSUNOMIYA_TOHBU_STATIONS
        for station_name in combined_stops
    )
    is_nikko_route_train = (
        line_id == "tobu_nikko"
        or has_nikko_section
    )
    if back_station == "新栃木" and is_nikko_route_train:
        display_line_id = "tobu_nikko"

    # 特急は列車名の前に「特急」を付けて表示する。
    if train.get("type") == "特急" and train.get("train_name"):
        display_train["type"] = "特急" + str(train.get("train_name")).strip()

    display_line_data = timetable_line_data(display_line_id) or line_data
    return render_template(
        "train_detail.html", train=display_train, stops=stops,
        line_name=display_line_data.get("name", "時刻表"), line_id=display_line_id,
        line_color=TIMETABLE_LINE_CONFIG.get(display_line_id, {}).get("color", "#077AE3"),
        back_station=back_station,
        back_line_id=back_line_id,
    )

# ==================================================
# 設定
# ==================================================

@app.route("/settings", methods=["GET", "POST"])
def settings():
    if request.method == "POST":
        class_name = request.form.get("class_name", "")
        my_route = request.form.get("my_route", "ryomo")
        weather_place = request.form.get("weather_place", "sano")
        appearance = request.form.get("appearance", "system")
        calendar_layout = request.form.get("calendar_layout", "scroll")
        use_current_location = request.form.get("use_current_location", "no") == "yes"
        my_station = request.form.get("my_station", "").strip()

        if class_name not in CLASS_SCHEDULES:
            class_name = ""
        if my_route not in ROUTE_OPTIONS:
            my_route = "ryomo"
        if weather_place == "current_location":
            if not use_current_location:
                weather_place = "sano"
        elif weather_place not in WEATHER_OPTIONS:
            weather_place = "sano"
        if appearance not in ("light", "dark", "system"):
            appearance = "system"
        if calendar_layout not in ("scroll", "compact"):
            calendar_layout = "scroll"
        # My駅は、選択されたMy路線に所属する駅だけ保存する。
        route_station_options = MY_STATION_OPTIONS_BY_ROUTE.get(my_route, [])
        if my_station not in route_station_options:
            my_station = ""

        # 設定画面を開く直前のページへ戻す（外部サイトへのリダイレクトは許可しない）。
        return_to = request.form.get("return_to", "").strip()
        if not return_to.startswith("/") or return_to.startswith("//") or "\\" in return_to:
            return_to = url_for("home")
        if return_to.split("?", 1)[0].rstrip("/") == url_for("settings").rstrip("/"):
            return_to = url_for("home")

        # 保存後はいったん設定画面に留まり、通知を閉じたときに元のページへ戻す。
        response = make_response(redirect(url_for("settings")))
        flash({"text": "設定を保存しました", "return_to": return_to}, "settings-saved")

        cookie_options = {
            "max_age": 60 * 60 * 24 * 365,
            "samesite": "Lax",
        }

        if class_name:
            response.set_cookie("myHomeClass", class_name, **cookie_options)
        else:
            response.delete_cookie("myHomeClass")

        response.set_cookie("myHomeRoute", my_route, **cookie_options)
        response.set_cookie("myHomeWeather", weather_place, **cookie_options)
        response.set_cookie("myHomeAppearance", appearance, **cookie_options)
        response.set_cookie("myHomeCalendarLayout", calendar_layout, **cookie_options)
        response.set_cookie("myHomeUseLocation", "yes" if use_current_location else "no", **cookie_options)
        if my_station:
            response.set_cookie("myHomeStation", my_station, **cookie_options)
        else:
            response.delete_cookie("myHomeStation")

        return response

    return render_template(
        "settings.html",
        class_name=selected_class(),
        class_names=CLASS_NAMES,
        my_route=selected_route(),
        route_options=ROUTE_OPTIONS,
        weather_place=selected_weather_place(),
        weather_options=(
            {"current_location": "位置情報を利用する", **WEATHER_OPTIONS}
            if selected_use_current_location()
            else WEATHER_OPTIONS
        ),
        my_station=(
            request.cookies.get("myHomeStation", "")
            if request.cookies.get("myHomeStation", "") in MY_STATION_OPTIONS_BY_ROUTE.get(selected_route(), [])
            else ""
        ),
        station_options_by_route=MY_STATION_OPTIONS_BY_ROUTE,
        appearance=selected_appearance(),
        use_current_location=selected_use_current_location(),
        calendar_layout=request.cookies.get("myHomeCalendarLayout", "scroll")
            if request.cookies.get("myHomeCalendarLayout", "scroll") in ("scroll", "compact")
            else "scroll",
        return_to=(
            (urlparse(request.referrer).path + ("?" + urlparse(request.referrer).query if urlparse(request.referrer).query else ""))
            if request.referrer and urlparse(request.referrer).netloc == request.host
            and urlparse(request.referrer).path.rstrip("/") != url_for("settings").rstrip("/")
            else url_for("home")
        ),
    )


# ==================================================
# Yahoo!路線情報の解析
# ==================================================

def _get_page_soup(url):
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/130.0.0.0 Safari/537.36"
        ),
        "Accept": (
            "text/html,application/xhtml+xml,"
            "application/xml;q=0.9,*/*;q=0.8"
        ),
        "Accept-Language": "ja-JP,ja;q=0.9,en-US;q=0.8,en;q=0.7",
    }

    response = requests.get(url, headers=headers, timeout=(5, 12))
    response.raise_for_status()
    response.encoding = response.apparent_encoding or "utf-8"

    return BeautifulSoup(response.text, "html.parser")


def _clean_operation_container(soup):
    """
    運行情報本体を優先して残す。
    属性情報が None の HTML 要素があっても停止しない。
    """
    work = BeautifulSoup(str(soup), "html.parser")

    for tag in work.select(
        "script, style, noscript, template, iframe, svg, nav, footer"
    ):
        tag.decompose()

    for tag in list(work.find_all(True)):
        attrs = getattr(tag, "attrs", None)

        if not isinstance(attrs, dict):
            continue

        tag_id = attrs.get("id") or ""
        tag_classes = attrs.get("class") or []

        if isinstance(tag_classes, str):
            tag_classes = [tag_classes]

        marker = " ".join([
            str(tag_id),
            " ".join(str(value) for value in tag_classes),
        ]).lower()

        if any(word in marker for word in (
            "tweet", "twitter", "comment", "review",
            "userpost", "user-post", "social",
        )):
            tag.decompose()

    return work


def _extract_updated(text):
    patterns = [
        r"\d{1,2}月\d{1,2}日\s*\d{1,2}時\d{1,2}分\s*更新",
        r"\d{1,2}月\d{1,2}日\s*\d{1,2}時\d{1,2}分\s*現在",
    ]

    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return match.group(0)

    return ""


# ==================================================
# 運行ステータスの判定
# ==================================================

def _find_status(text):
    """
    運行情報の文章から状態を判定する。
    「遅延情報はありません」などの否定表現を
    異常状態と誤判定しない。
    """
    text = _normalise_text(text)

    if not text:
        return "", -1

    # ------------------------------------------
    # 1. 平常運転を示す明確な文章を先に判定
    # ------------------------------------------
    normal_phrases = (
        "現在､事故･遅延に関する情報はありません",
        "現在、事故・遅延に関する情報はありません",
        "事故･遅延に関する情報はありません",
        "事故・遅延に関する情報はありません",
        "事故や遅延に関する情報はありません",
        "遅延に関する情報はありません",
        "遅れに関する情報はありません",
        "現在、運行情報はありません",
        "現在運行情報はありません",
        "平常運転",
    )

    for phrase in normal_phrases:
        index = text.find(phrase)
        if index >= 0:
            return "平常運転", index


    # ------------------------------------------
    # 2. 運転見合わせ・運転中止
    #    ただし「直通運転を中止」は遅延より優先しない
    # ------------------------------------------
    suspension_options = (
        "運転見合わせ",
        "運転を見合わせ",
        "運転取りやめ",
        "運転を取りやめ",
        "運転中止",
        "運転を中止",
    )

    # 「直通運転を中止」は路線全体の運転中止と区別する
    direct_stop_phrases = (
        "直通運転を中止",
        "直通運転中止",
    )

    has_direct_stop = any(
        phrase in text for phrase in direct_stop_phrases
    )

    # 遅延・遅れの記載があるか確認
    delay_phrases = (
        "列車遅延",
        "遅延",
        "遅れ",
    )

    has_delay = any(
        phrase in text for phrase in delay_phrases
    )

    # 運転再開後も「一部列車に遅れが出ています」などの記載が
    # 残っている場合は、先に「遅延」と判定する。
    # 「運転見合わせ」という過去の説明に引っ張られないようにする。
    has_restart = any(
        phrase in text
        for phrase in (
            "運転を再開",
            "運転再開",
            "運転を再開しました",
        )
    )

    has_remaining_disruption = any(
        phrase in text
        for phrase in (
            "遅れが出ています",
            "遅延が出ています",
            "一部列車に遅れ",
            "一部の列車に遅れ",
            "一部列車に運休",
            "一部の列車に運休",
            "一部運休",
            "遅れや運休",
            "遅延や運休",
        )
    )

    if has_restart and has_remaining_disruption:
        delay_indexes = [
            text.find(phrase)
            for phrase in delay_phrases
            if text.find(phrase) >= 0
        ]
        return "遅延", min(delay_indexes) if delay_indexes else text.find("運転")

    # 直通運転中止と遅延が併記されている場合は「遅延」を優先
    if has_direct_stop and has_delay:
        delay_indexes = [
            text.find(phrase)
            for phrase in delay_phrases
            if text.find(phrase) >= 0
        ]
        return "遅延", min(delay_indexes)

    # 通常の運転中止・見合わせは従来どおり判定
    suspension_matches = [
        (text.find(phrase), phrase)
        for phrase in suspension_options
        if text.find(phrase) >= 0
        and phrase not in direct_stop_phrases
    ]

    if suspension_matches:
        suspension_matches.sort(key=lambda item: item[0])
        index, phrase = suspension_matches[0]
        return phrase, index

    # ------------------------------------------
    # 4. 運休・遅延
    # ------------------------------------------
    disruption_options = (
        "一部運休",
        "列車遅延",
        "遅延",
        "遅れ",
        "運休",
    )

    disruption_matches = [
        (text.find(phrase), phrase)
        for phrase in disruption_options
        if text.find(phrase) >= 0
    ]

    if disruption_matches:
        disruption_matches.sort(key=lambda item: item[0])
        index, phrase = disruption_matches[0]
        return "遅延", index

    # ------------------------------------------
    # 5. その他の運行情報
    # ------------------------------------------
    if has_restart:
        index = text.find("運転")
        return "運転再開", index if index >= 0 else 0

    if "運転計画" in text:
        return "運転計画", text.find("運転計画")

    if "その他" in text:
        return "その他", text.find("その他")

    return "", -1


# ==================================================
# 運行情報の詳細文を抽出
# ==================================================

def _extract_detail(text, status, status_index):
    """運行情報の詳細文を抽出する。"""

    text = _normalise_text(text)

    if not text:
        return "詳細は情報元のページをご確認ください。"

    if status == "平常運転":
        return "事故・遅延に関する情報はありません。"

    # 更新日時を除去
    text = re.sub(
        r"\d{1,2}月\d{1,2}日\s*"
        r"\d{1,2}時\d{1,2}分\s*(?:更新|現在)",
        "",
        text,
    )

    # 掲載日時を除去
    text = re.sub(
        r"[（(]\s*\d{1,2}月\d{1,2}日.*?掲載\s*[）)]",
        "",
        text,
    )

    # 「運転状況」より後ろを対象にする
    marker = "運転状況"
    marker_index = text.find(marker)

    if marker_index >= 0:
        text = text[marker_index + len(marker):]

    # 迂回ルート検索や登録案内以降を除去
    stop_markers = (
        "迂回ルート検索",
        "路線を登録すると",
        "この路線に関するつぶやき",
        "みんなの運行情報",
        "運行情報を投稿",
        "Yahoo! JAPAN",
    )

    positions = [
        text.find(marker)
        for marker in stop_markers
        if text.find(marker) >= 0
    ]

    if positions:
        text = text[:min(positions)]

    text = _normalise_text(text)

    # 詳細欄に混入する操作案内・状態ラベルを除去
    text = re.sub(r"路線を登録", "", text)
    text = re.sub(r"列車遅延", "", text)
    text = re.sub(r"[ \t　]{2,}", " ", text).strip(" \t　・|｜-—")

    # 先頭に路線名が残っている場合は除去
    route_names = (
        "東武宇都宮線",
        "東武日光線",
        "東武伊勢崎線",
        "東武スカイツリーライン",
        "東武佐野線",
        "東北新幹線",
        "上野東京ライン",
        "湘南新宿ライン",
        "宇都宮線",
        "両毛線",
    )

    for route_name in route_names:
        if text.startswith(route_name):
            text = text[len(route_name):].strip()
            break

    text = _normalise_text(text)

    # 詳細文の先頭にある「[東京～宇都宮] 」などの区間名を除去する。
    # 角括弧の直後にスペースがある場合も、ない場合も対応する。
    text = re.sub(r"^\s*[\[［][^\]］]+[\]］]\s*", "", text)

    # 詳細文の先頭にある「[東京～宇都宮]運転見合わせ」などの
    # 区間名・状態ラベルを除き、時刻（例: 16:14頃）以降の本文を表示する。
    time_match = re.search(r"\d{1,2}:\d{2}頃", text)
    if time_match:
        text = text[time_match.start():].strip()

    if not text:
        return "詳細は情報元のページをご確認ください。"

    return text[:4000]

# ==================================================
# Yahoo!運行情報ページの解析
# ==================================================

def _parse_operation_page(soup, route_key):
    """Yahoo!の路線個別ページから運行状況と詳細を取得する。"""
    route_label = ROUTE_OPTIONS.get(route_key, "路線")

    heading = soup.find("h1")

    if heading is None:
        raise ValueError("ページ内に路線名の見出しがありません")

    heading_text = _normalise_route_name(
        heading.get_text(" ", strip=True)
    )

    # Renderなどで路線個別ページではなく関東の一覧ページが返された場合、
    # 東武スカイツリーラインの行から運行情報を取得する。
    if (
        route_key == "tobu_skytree"
        and heading_text == _normalise_route_name("運行情報 関東")
    ):
        target_name = _normalise_route_name("東武スカイツリーライン")
        target_link = None

        for link in soup.find_all("a"):
            link_text = _normalise_route_name(
                link.get_text(" ", strip=True)
            )
            if link_text == target_name:
                target_link = link
                break

        if target_link is None:
            raise ValueError(
                "関東の運行情報一覧に東武スカイツリーラインが見つかりません"
            )

        route_row = target_link.find_parent("tr")
        if route_row is None:
            raise ValueError(
                "関東の運行情報一覧から東武スカイツリーラインの行を取得できません"
            )

        row_text = _normalise_text(
            route_row.get_text(" ", strip=True)
        )
        status, status_index = _find_status(row_text)

        if not status:
            raise ValueError(
                "関東の運行情報一覧から東武スカイツリーラインの状態を判定できません: "
                + row_text[:200]
            )

        detail = _extract_detail(row_text, status, status_index)
        print(
            f"[運行情報解析・一覧ページ] {route_label}: "
            f"status={status!r}, detail={detail[:200]!r}"
        )
        return status, detail

    candidates = OPERATION_ROUTE_MATCHES.get(
        route_key,
        (route_label,),
    )

    candidate_names = {
        _normalise_route_name(name)
        for name in candidates
    }

    if heading_text not in candidate_names:
        raise ValueError(f"路線名が一致しません: {heading_text}")

    # HTML全体から見出し以降のテキストを取得する
    parts = []

    for item in heading.find_all_next(string=True):
        value = _normalise_text(str(item))

        if not value:
            continue

        if "に関するつぶやき" in value:
            break

        if "みんなの運行情報" in value:
            break

        parts.append(value)

    text = _normalise_text(" ".join(parts))
    print("[運行情報取得・確認] 路線:", route_label)
    print("[運行情報取得・確認] 取得文章:", text[:1500])

    text = re.sub(
        r"\d{1,2}月\d{1,2}日\s*"
        r"\d{1,2}時\d{1,2}分\s*(?:更新|現在)",
        "",
        text,
    )

    text = _normalise_text(text)

    status, status_index = _find_status(text)

    # 上野東京ライン・湘南新宿ラインの直通運転中止は、
    # 路線全体の運転中止とは区別して専用ステータスにする。
    direct_stop_route_keys = {"ueno_tokyo", "shonan_shinjuku"}
    direct_stop_match = re.search(
        r"との直通運転を中止(?:しています|しております|しました)?",
        text,
    )
    if route_key in direct_stop_route_keys and direct_stop_match:
        status = "直通運転中止"
        status_index = direct_stop_match.start()

    if not status:
        raise ValueError(
            f"{route_label}の運行状況を判定できません: {text[:250]}"
        )

    detail = _extract_detail(text, status, status_index)

    print(
        f"[運行情報解析] {route_label}: "
        f"status={status!r}, detail={detail[:200]!r}"
    )

    return status, detail

# ==================================================
# 選択中の路線の運行情報
# ==================================================

def fetch_operation_status(route_key):
    route_key = (
        route_key if route_key in ROUTE_OPTIONS else "ryomo"
    )

    route_label = ROUTE_OPTIONS[route_key]

    source_url = OPERATION_SOURCE_URLS.get(
        route_key,
        OPERATION_SOURCE_URL,
    )

    now = time.time()

    with OPERATION_LOCK:
        cached = OPERATION_CACHE.get(route_key)

        if (
            cached
            and now - cached["cached_at"] < OPERATION_CACHE_SECONDS
        ):
            return dict(cached["data"])

    try:
        soup = _get_page_soup(source_url)

        status, detail = _parse_operation_page(
            soup,
            route_key,
        )

        result = _operation_result(
            route_key,
            True,
            status,
            detail,
            source_url,
        )

    except Exception as exc:
        print(
            f"\n[運行情報取得エラー] {route_label}: {exc}"
        )
        traceback.print_exc()

        result = _operation_result(
            route_key,
            False,
            "取得できません",
            (
                "運行情報を取得・判定できませんでした。"
                "情報元のページで最新情報をご確認ください。"
            ),
            source_url,
        )

    with OPERATION_LOCK:
        OPERATION_CACHE[route_key] = {
            "cached_at": time.time(),
            "data": dict(result),
        }

    return dict(result)


# ==================================================
# 複数路線の運行異常情報
# ==================================================

def fetch_operation_alerts():
    now = time.time()

    with OPERATION_LOCK:
        cached_at = OPERATION_ALERT_CACHE["cached_at"]

        if now - cached_at < OPERATION_ALERT_CACHE_SECONDS:
            return [
                dict(item)
                for item in OPERATION_ALERT_CACHE["data"]
            ]

    alerts = []

    abnormal_statuses = (
        "運転見合わせ",
        "運転取りやめ",
        "運転中止",
        "一部運休",
        "運休",
        "列車遅延",
        "遅延",
        "運転計画",
        "運行情報あり",
        "その他",
        "運転再開",
        "直通運転中止",
    )

    for route_key, route_label in ROUTE_OPTIONS.items():
        operation = fetch_operation_status(route_key)

        status = _normalise_text(
            operation.get("status", "")
        )

        detail = _normalise_text(
            operation.get("detail", "")
        )

        # 詳細欄の先頭に付く状態ラベル「運転見合わせ 」を除去
        detail = re.sub(r"^運転見合わせ[ \\t　]+", "", detail).strip()

        source_url = operation.get(
            "source_url",
            OPERATION_SOURCE_URL,
        )

        if not operation.get("ok"):
            alerts.append({
                "route": route_label,
                "status": "取得できません",
                "detail": (
                    "運行状況を確認できません。"
                    "情報元のページで最新情報をご確認ください。"
                ),
                "updated_at": operation.get("updated_at"),
                "source_url": source_url,
                "icon": "warning.png",
            })
            continue

        if status == "平常運転":
            continue

        if not any(
            word in status for word in abnormal_statuses
        ):
            continue

        # 運転再開後も遅れ・運休が残る場合は遅延扱い
        if (
            "運転再開" in detail
            and any(
                word in detail
                for word in ("遅れ", "遅延", "運休")
            )
        ):
            status = "遅延"

        if status == "直通運転中止":
            icon = "direct_stop.png"

        elif any(word in status for word in (
            "運転見合わせ",
            "運転取りやめ",
            "運転中止",
            "一部運休",
            "運休",
        )):
            icon = "stop.png"

        elif "遅延" in status:
            icon = "delay.png"

        else:
            icon = "warning.png"

        alerts.append({
            "route": route_label,
            "status": status,
            "detail": detail or "詳細は情報元のページをご確認ください。",
            "updated_at": operation.get("updated_at"),
            "source_url": source_url,
            "icon": icon,
        })

    with OPERATION_LOCK:
        OPERATION_ALERT_CACHE["cached_at"] = time.time()
        OPERATION_ALERT_CACHE["data"] = [
            dict(item) for item in alerts
        ]

    return [
        dict(item)
        for item in alerts
    ]


# ==================================================
# 運行情報ページ
# ==================================================

# 路線間の乗り換え案内（運行情報ページの乗換ボタン用）
TIMETABLE_TRANSFER_MAP = {
    "ryomo": {
        "小山": [("utsunomiya", "JR宇都宮線"), ("ueno_tokyo", "上野東京ライン"), ("shonan_shinjuku", "湘南新宿ライン")],
        "栃木": [("tobu_nikko", "東武日光線"), ("tobu_utsunomiya", "東武宇都宮線")],
        "佐野": [("tobu_sano", "東武佐野線")],
    },
    "utsunomiya": {
        "小山": [("ryomo", "両毛線"), ("ueno_tokyo", "上野東京ライン"), ("shonan_shinjuku", "湘南新宿ライン")],
        "栗橋": [("tobu_nikko", "東武日光線")],
        "久喜": [("tobu_isesaki", "東武伊勢崎線")],
    },
    "ueno_tokyo": {
        "小山": [("ryomo", "両毛線"), ("utsunomiya", "JR宇都宮線"), ("shonan_shinjuku", "湘南新宿ライン")],
        "栗橋": [("utsunomiya", "JR宇都宮線"), ("tobu_nikko", "東武日光線")],
        "久喜": [("utsunomiya", "JR宇都宮線"), ("tobu_isesaki", "東武伊勢崎線")],
    },
    "shonan_shinjuku": {
        "小山": [("ryomo", "両毛線"), ("utsunomiya", "JR宇都宮線"), ("ueno_tokyo", "上野東京ライン")],
        "栗橋": [("utsunomiya", "JR宇都宮線"), ("tobu_nikko", "東武日光線")],
        "久喜": [("utsunomiya", "JR宇都宮線"), ("tobu_isesaki", "東武伊勢崎線")],
    },
    "tobu_skytree": {
        "東武動物公園": [("tobu_nikko", "東武日光線"), ("tobu_isesaki", "東武伊勢崎線")],
    },
    "tobu_nikko": {
        "東武動物公園": [("tobu_skytree", "東武スカイツリーライン"), ("tobu_isesaki", "東武伊勢崎線")],
        "栗橋": [("utsunomiya", "JR宇都宮線"), ("ueno_tokyo", "上野東京ライン"), ("shonan_shinjuku", "湘南新宿ライン")],
        "栃木": [("ryomo", "両毛線")],
    },
    "tobu_utsunomiya": {
        "栃木": [("ryomo", "両毛線"), ("tobu_nikko", "東武日光線")],
        "新栃木": [("tobu_nikko", "東武日光線")],
    },
    "tobu_isesaki": {
        "東武動物公園": [("tobu_skytree", "東武スカイツリーライン"), ("tobu_nikko", "東武日光線")],
        "久喜": [("utsunomiya", "JR宇都宮線"), ("ueno_tokyo", "上野東京ライン"), ("shonan_shinjuku", "湘南新宿ライン")],
        "館林": [("tobu_sano", "東武佐野線")],
    },
    "tobu_sano": {
        "館林": [("tobu_isesaki", "東武伊勢崎線")],
        "佐野": [("ryomo", "両毛線")],
    },
}

@app.route("/operation")
def operation_page():
    route_key = selected_route()

    operation = fetch_operation_status(route_key)
    operation_alerts = fetch_operation_alerts()

    # 時刻表の路線選択は運行情報ページに配置する。
    timetable_lines = [
        {"id": line_id, "name": config["name"], "color": config.get("color", "#00A650"), "text_color": config.get("text_color", "#FFFFFF")}
        for line_id, config in TIMETABLE_LINE_CONFIG.items()
        if line_id not in {"tobu_kinugawa", "hibiya", "hanzomon"}
    ]
    timetable_line_id = request.args.get("timetable_line", "").strip()
    valid_timetable_ids = {item["id"] for item in timetable_lines}
    if timetable_line_id not in valid_timetable_ids:
        timetable_line_id = route_key if route_key in valid_timetable_ids else "ryomo"
    timetable_station_names = list(TIMETABLE_LINE_CONFIG[timetable_line_id]["stations"].keys())
    # 現在地検索用：各駅がどの時刻表路線に所属するかを駅名ごとに保持する。
    nearest_station_lines = {}
    for line_id, line_config in TIMETABLE_LINE_CONFIG.items():
        if line_id in {"hibiya", "hanzomon"}:
            continue
        for station_name in line_config.get("stations", {}).keys():
            normalized_name = str(station_name).replace(" ", "").replace("　", "")
            if normalized_name.endswith("駅"):
                normalized_name = normalized_name[:-1]
            nearest_station_lines.setdefault(normalized_name, []).append(line_id)
    timetable_transfers = TIMETABLE_TRANSFER_MAP.get(timetable_line_id, {})
    # 運行情報ページの両毛線駅選択は、小山～小俣までに限定する。
    # 桐生以遠の駅情報は列車詳細など既存機能のため設定側に残す。
    if timetable_line_id == "ryomo" and "小俣" in timetable_station_names:
        timetable_station_names = timetable_station_names[:timetable_station_names.index("小俣") + 1]
    # JR宇都宮線・上野東京ラインの駅選択では黒磯～岡本を表示しない。
    # 駅情報そのものは列車詳細・停車駅データのために残す。
    if timetable_line_id in {"utsunomiya", "ueno_tokyo"}:
        excluded_utsunomiya_choices = {
            "黒磯", "那須塩原", "西那須野", "野崎", "矢板",
            "片岡", "蒲須坂", "氏家", "宝積寺", "岡本",
        }
        timetable_station_names = [
            name for name in timetable_station_names
            if name not in excluded_utsunomiya_choices
        ]

    my_station = request.cookies.get("myHomeStation", "").strip()
    if my_station not in MY_STATION_OPTIONS:
        my_station = ""

    timetable_line_color = TIMETABLE_LINE_CONFIG[timetable_line_id].get("color", "#FACC15")
    timetable_line_text_color = TIMETABLE_LINE_CONFIG[timetable_line_id].get("text_color", "#FFFFFF")

    return render_template(
        "operation.html",
        operation=operation,
        operation_alerts=operation_alerts,
        railway_label=ROUTE_OPTIONS[route_key],
        my_route_id=route_key,
        weather_place=selected_weather_place(),
        use_current_location=selected_use_current_location(),
        my_station=my_station,
        my_station_name=my_station,
        timetable_lines=timetable_lines,
        timetable_line_id=timetable_line_id,
        timetable_line_color=timetable_line_color,
        timetable_line_text_color=timetable_line_text_color,
        timetable_station_names=timetable_station_names,
        timetable_transfers=timetable_transfers,
        nearest_station_lines=nearest_station_lines,
    )


# ==================================================
# ユーザー予定の保存
# ==================================================

PERSONAL_EVENTS_FILE = Path(__file__).with_name("personal_events.json")
PERSONAL_EVENTS_LOCK = threading.Lock()

PERSONAL_EVENT_COLORS = {
    "blue": "#077AE3",
    "red": "#E53935",
    "orange": "#F07800",
    "yellow": "#FDD835",
    "green": "#2E9D50",
    "purple": "#8E44AD",
    "pink": "#E84393",
}

# 予定名用の文字色。黄色も背景に埋もれないよう濃い色を使う。
PERSONAL_EVENT_TEXT_COLORS = {
    "blue": "#0563B5",
    "red": "#C62828",
    "orange": "#B94F00",
    "yellow": "#8A6D00",
    "green": "#20743A",
    "purple": "#71368A",
    "pink": "#B91F70",
}


def load_personal_events():
    """保存済みのユーザー予定を読み込む。"""
    with PERSONAL_EVENTS_LOCK:
        try:
            with PERSONAL_EVENTS_FILE.open("r", encoding="utf-8") as file:
                data = json.load(file)
            if not isinstance(data, list):
                return []
            return [
                event for event in data
                if isinstance(event, dict)
                and event.get("id")
                and event.get("date")
                and event.get("title")
            ]
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return []


def save_personal_events(events):
    """ユーザー予定をJSONファイルへ保存する。"""
    with PERSONAL_EVENTS_LOCK:
        temporary_file = PERSONAL_EVENTS_FILE.with_suffix(".tmp")
        with temporary_file.open("w", encoding="utf-8") as file:
            json.dump(events, file, ensure_ascii=False, indent=2)
        temporary_file.replace(PERSONAL_EVENTS_FILE)


# ==================================================
# カレンダー
# ==================================================

@app.route("/calendar", methods=["GET", "POST"])
def calendar_page():
    now = datetime.now(JST)

    if request.method == "POST":
        # 個人予定の新規作成・編集・削除はブラウザーの localStorage で処理する。
        # 旧フォームからのPOSTで共有予定JSONを書き換えない。
        return redirect(url_for("calendar_page", year=now.year, month=now.month))

    try:
        year = int(request.args.get("year", now.year))
        month = int(request.args.get("month", now.month))
        if not 1 <= month <= 12 or not 1 <= year <= 9999:
            raise ValueError
    except (ValueError, TypeError):
        year, month = now.year, now.month

    month_calendar = calendar_module.Calendar(
        firstweekday=6
    ).monthdatescalendar(year, month)

    events_by_date = {}

    # 学校行事
    for event in SCHOOL_EVENTS:
        try:
            event_date = datetime.strptime(event["date"], "%Y-%m-%d").date()
        except (ValueError, TypeError, KeyError):
            continue
        events_by_date.setdefault(event_date.isoformat(), []).append({
            **event, "kind": "school"
        })

    # personal_events.json の既存予定は全員共通。新規予定はブラウザー側で追加する。
    personal_events = load_personal_events()
    for event in personal_events:
        try:
            event_date = datetime.strptime(event["date"], "%Y-%m-%d").date()
        except (ValueError, TypeError, KeyError):
            continue
        color_key = event.get("color", "blue")
        events_by_date.setdefault(event_date.isoformat(), []).append({
            **event,
            "kind": "personal",
            "color": color_key if color_key in PERSONAL_EVENT_COLORS else "blue",
        })

    # 日本の祝日（振替休日・国民の休日を含む）
    for week in month_calendar:
        for day in week:
            holiday_name = jpholiday.is_holiday_name(day)
            if holiday_name:
                events_by_date.setdefault(day.isoformat(), []).insert(0, {
                    "id": "holiday-" + day.isoformat(),
                    "date": day.isoformat(),
                    "title": holiday_name,
                    "detail": "",
                    "kind": "holiday",
                })

    holiday_dates = {
        day.isoformat()
        for week in month_calendar
        for day in week
        if jpholiday.is_holiday(day)
    }

    weeks = []
    for week in month_calendar:
        days = []
        for day in week:
            days.append({
                "date": day,
                "in_month": day.month == month,
                "is_holiday": day.isoformat() in holiday_dates,
                "events": events_by_date.get(day.isoformat(), []),
            })
        weeks.append(days)

    previous_year = year if month > 1 else year - 1
    previous_month = month - 1 if month > 1 else 12
    next_year = year if month < 12 else year + 1
    next_month = month + 1 if month < 12 else 1

    return render_template(
        "calendar.html",
        year=year,
        month=month,
        weeks=weeks,
        today=now.date(),
        personal_event_colors=PERSONAL_EVENT_COLORS,
        personal_event_text_colors=PERSONAL_EVENT_TEXT_COLORS,
        previous_year=previous_year,
        previous_month=previous_month,
        next_year=next_year,
        next_month=next_month,
        weather_place=selected_weather_place(),
        railway_label=ROUTE_OPTIONS[selected_route()],
    )


# ==================================================
# その他
# ==================================================

@app.route("/more")
def more_page():
    return render_template(
        "more.html",
        weather_place=selected_weather_place(),
        railway_label=ROUTE_OPTIONS[selected_route()],
    )

# ==================================================
# 投票
# ==================================================

VOTE_TOPIC = "好きな季節は？"  # 仮のお題。正式なお題が決まったらここだけ変更


@app.route("/vote", methods=["GET", "POST"])
def vote_page():
    visitor_id = analytics_get_visitor_id()
    today = datetime.now(JST).date()
    vote_deadline = datetime(2026, 12, 31).date()
    voting_closed = today > vote_deadline

    # 12月21・22・24～29日は2回、23・30・31日は3回、それ以外は1回
    if today.month == 12 and today.day in (21, 22, 24, 25, 26, 27, 28, 29):
        daily_vote_limit = 2
    elif today.month == 12 and today.day in (23, 30, 31):
        daily_vote_limit = 3
    else:
        daily_vote_limit = 1

    message = ""

    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "add_option":
            option_text = request.form.get("option_text", "").strip()
            if not option_text:
                message = "選択肢を入力してください。"
            elif len(option_text) > 40:
                message = "選択肢は40文字以内で入力してください。"
            else:
                with analytics_connect() as conn:
                    conn.execute(
                        "INSERT INTO vote_options (option_text, created_by) VALUES (%s, %s) ON CONFLICT (option_text) DO NOTHING",
                        (option_text, visitor_id),
                    )
                return redirect(url_for("vote_page"))
        elif action == "vote":
            if voting_closed:
                message = "投票期限は2026年12月31日までです。"
            else:
                try:
                    option_id = int(request.form.get("option_id", ""))
                except (TypeError, ValueError):
                    option_id = 0

                with analytics_connect() as conn:
                    option = conn.execute(
                        "SELECT id FROM vote_options WHERE id = %s", (option_id,)
                    ).fetchone()
                    if not option:
                        message = "選択肢を選んでください。"
                    else:
                        # 同一利用者・同一日の同時送信を直列化して上限超過を防止
                        conn.execute(
                            "SELECT pg_advisory_xact_lock(hashtext(%s), %s)",
                            (visitor_id, today.toordinal()),
                        )
                        vote_count_row = conn.execute(
                            "SELECT COUNT(*) AS vote_count FROM vote_records WHERE visitor_id = %s AND vote_date = %s",
                            (visitor_id, today),
                        ).fetchone()
                        current_vote_count = int(vote_count_row["vote_count"])
                        if current_vote_count < daily_vote_limit:
                            conn.execute(
                                "INSERT INTO vote_records (option_id, visitor_id, vote_date) VALUES (%s, %s, %s)",
                                (option_id, visitor_id, today),
                            )
                            return redirect(url_for("vote_page"))
                        message = f"本日の投票上限（{daily_vote_limit}回）に達しています。"

    with analytics_connect() as conn:
        rows = conn.execute("""
            SELECT o.id, o.option_text, COUNT(v.id) AS vote_count
            FROM vote_options o LEFT JOIN vote_records v ON v.option_id = o.id
            GROUP BY o.id, o.option_text ORDER BY o.created_at ASC, o.id ASC
        """).fetchall()
        vote_count_row = conn.execute(
            "SELECT COUNT(*) AS vote_count FROM vote_records WHERE visitor_id = %s AND vote_date = %s",
            (visitor_id, today),
        ).fetchone()
        current_vote_count = int(vote_count_row["vote_count"])

    already_voted = current_vote_count >= daily_vote_limit
    if voting_closed:
        already_voted = True
        message = "投票期限は2026年12月31日までです。"

    response = make_response(render_template(
        "vote.html", topic=VOTE_TOPIC, options=[dict(row) for row in rows],
        already_voted=already_voted, message=message,
        today=today.strftime("%Y年%m月%d日"),
        vote_count=current_vote_count, vote_limit=daily_vote_limit,
        voting_closed=voting_closed,
        weather_place=selected_weather_place(), railway_label=ROUTE_OPTIONS[selected_route()],
    ))
    return analytics_set_visitor_cookie(response, visitor_id)


@app.route("/admin/vote", methods=["GET", "POST"])
def vote_admin():
    if not session.get("recording_admin_authenticated"):
        return redirect(url_for("recording_admin_login", next=url_for("vote_admin")))
    if request.method == "POST":
        action = request.form.get("action", "")
        try:
            with analytics_connect() as conn:
                if action == "edit_option":
                    option_id = int(request.form.get("option_id", "0"))
                    option_text = request.form.get("option_text", "").strip()
                    if not option_text or len(option_text) > 40:
                        flash("選択肢は1～40文字で入力してください。")
                    else:
                        conn.execute("UPDATE vote_options SET option_text = %s WHERE id = %s", (option_text, option_id))
                        flash("選択肢を更新しました。")
                elif action == "delete_option":
                    option_id = int(request.form.get("option_id", "0"))
                    conn.execute("DELETE FROM vote_options WHERE id = %s", (option_id,))
                    flash("選択肢と、その選択肢への投票記録を削除しました。")
                elif action == "edit_vote":
                    record_id = int(request.form.get("record_id", "0"))
                    option_id = int(request.form.get("option_id", "0"))
                    vote_date = request.form.get("vote_date", "")
                    valid_option = conn.execute("SELECT id FROM vote_options WHERE id = %s", (option_id,)).fetchone()
                    if valid_option and vote_date:
                        conn.execute("UPDATE vote_records SET option_id = %s, vote_date = %s WHERE id = %s", (option_id, vote_date, record_id))
                        flash("投票記録を更新しました。")
                    else:
                        flash("選択肢と投票日を確認してください。")
                elif action == "delete_vote":
                    record_id = int(request.form.get("record_id", "0"))
                    conn.execute("DELETE FROM vote_records WHERE id = %s", (record_id,))
                    flash("投票記録を削除しました。")
        except (TypeError, ValueError):
            flash("入力内容を確認してください。")
        except Exception:
            app.logger.exception("投票管理の更新に失敗しました")
            flash("更新できませんでした。入力内容を確認してください。")
        return redirect(url_for("vote_admin"))

    with analytics_connect() as conn:
        options = conn.execute("""
            SELECT o.id, o.option_text, COUNT(v.id) AS vote_count
            FROM vote_options o LEFT JOIN vote_records v ON v.option_id = o.id
            GROUP BY o.id, o.option_text ORDER BY o.created_at ASC, o.id ASC
        """).fetchall()
        votes = conn.execute("""
            SELECT v.id, v.option_id, o.option_text, v.visitor_id, v.vote_date, v.voted_at
            FROM vote_records v JOIN vote_options o ON o.id = v.option_id
            ORDER BY v.vote_date DESC, v.id DESC LIMIT 500
        """).fetchall()
    return render_template("vote_admin.html", options=[dict(row) for row in options], votes=[dict(row) for row in votes])


# ==================================================
# その他：各ツールのページ
# ==================================================

# ==================================================
# 追加ツール：仮ページ
# ==================================================

@app.route("/map")
def map_page():
    return render_template("map.html")


@app.route("/database")
def database_page():
    return redirect("https://1drv.ms/o/c/da9538a4f9ea7cf2/EiUgrA7IIWBJijIwtkU7a8gB06UBYVQdAmJdf8D-YfVB8g?e=DCUq1E")


@app.route("/range", methods=["GET"])
def range_page():
    requested_class = request.args.get("class_name", "")
    class_name = requested_class if requested_class in CLASS_SCHEDULES else selected_class()
    range_group = "12" if class_name in ("1組", "2組") else "34" if class_name in ("3組", "4組") else None
    return render_template(
        "range.html",
        class_name=class_name,
        class_names=CLASS_NAMES,
        range_group=range_group,
    )


@app.route("/winter-assignment", methods=["GET"])
def winter_assignment_page():
    requested_class = request.args.get("class_name", "")
    class_name = requested_class if requested_class in CLASS_SCHEDULES else selected_class()
    range_group = "12" if class_name in ("1組", "2組") else "34" if class_name in ("3組", "4組") else None
    return render_template(
        "winter_assignment.html",
        class_name=class_name,
        class_names=CLASS_NAMES,
        range_group=range_group,
    )


@app.route("/line")
def line_page():
    return redirect("https://line.me/R/ti/p/@396dngoe")




# ==================================================
# アンケート
# ==================================================

FORM_DB = Path(__file__).resolve().parent / "form_submissions.sqlite3"
FORM_UPLOAD_DIR = Path(__file__).resolve().parent / "form_uploads"
FORM_ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
FORM_MAX_IMAGE_BYTES = 8 * 1024 * 1024  # 8MB


def form_connect():
    conn = sqlite3.connect(FORM_DB, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_form_db():
    FORM_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    with form_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS form_submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL,
                message TEXT NOT NULL,
                image_filename TEXT NOT NULL DEFAULT '',
                image_original_name TEXT NOT NULL DEFAULT '',
                submitted_at TEXT NOT NULL
            )
        """)


init_form_db()


@app.route("/form", methods=["GET", "POST"])
def form_page():
    categories = ("ご意見", "不具合", "その他")
    error = ""
    if request.method == "POST":
        category = request.form.get("category", "").strip()
        message = request.form.get("message", "").strip()
        uploaded = request.files.get("image")

        if category not in categories:
            error = "項目を選択してください。"
        elif not message:
            error = "内容を入力してください。"
        elif len(message) > 10000:
            error = "入力できる文字数は10,000文字までです。"
        elif category != "不具合" and uploaded and uploaded.filename:
            error = "画像を添付できるのは「不具合」の場合のみです。"
        else:
            image_filename = ""
            original_name = ""
            if category == "不具合" and uploaded and uploaded.filename:
                original_name = Path(uploaded.filename.replace("\\", "/")).name[:200]
                extension = Path(original_name).suffix.lower()
                if extension not in FORM_ALLOWED_IMAGE_EXTENSIONS:
                    error = "画像はPNG・JPG・JPEG・WEBP・GIF形式にしてください。"
                else:
                    image_data = uploaded.stream.read(FORM_MAX_IMAGE_BYTES + 1)
                    if len(image_data) > FORM_MAX_IMAGE_BYTES:
                        error = "画像の容量は8MB以下にしてください。"
                    elif not image_data:
                        error = "画像ファイルを読み込めませんでした。"
                    else:
                        image_filename = f"{uuid.uuid4().hex}{extension}"
                        FORM_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
                        (FORM_UPLOAD_DIR / image_filename).write_bytes(image_data)

            if not error:
                try:
                    with form_connect() as conn:
                        conn.execute("""
                            INSERT INTO form_submissions
                                (category, message, image_filename, image_original_name, submitted_at)
                            VALUES (?, ?, ?, ?, ?)
                        """, (
                            category, message, image_filename, original_name,
                            datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")
                        ))
                    # 送信完了後は確認ダイアログを表示するページへリダイレクト
                    return redirect(url_for("form_page", sent="1"))
                except Exception:
                    if image_filename:
                        try:
                            (FORM_UPLOAD_DIR / image_filename).unlink(missing_ok=True)
                        except OSError:
                            pass
                    app.logger.exception("アンケートの保存に失敗しました")
                    error = "送信に失敗しました。時間をおいて再度お試しください。"

    return render_template(
        "form.html",
        error=error,
        submitted=(request.method == "GET" and request.args.get("sent") == "1"),
    )


@app.route("/admin/forms", methods=["GET", "POST"])
def form_admin():
    if not session.get("recording_admin_authenticated"):
        return redirect(url_for("recording_admin_login", next=url_for("form_admin")))
    if request.method == "POST":
        submission_id = request.form.get("submission_id", type=int)
        if submission_id:
            with form_connect() as conn:
                row = conn.execute(
                    "SELECT image_filename FROM form_submissions WHERE id = ?",
                    (submission_id,)
                ).fetchone()
                conn.execute("DELETE FROM form_submissions WHERE id = ?", (submission_id,))
            if row and row["image_filename"]:
                try:
                    (FORM_UPLOAD_DIR / row["image_filename"]).unlink(missing_ok=True)
                except OSError:
                    app.logger.exception("アンケート添付画像の削除に失敗しました")
            flash("アンケートを削除しました。", "success")
        return redirect(url_for("form_admin"))

    with form_connect() as conn:
        submissions = conn.execute(
            "SELECT * FROM form_submissions ORDER BY id DESC"
        ).fetchall()
        counts = {
            row["category"]: row["total"]
            for row in conn.execute(
                "SELECT category, COUNT(*) AS total FROM form_submissions GROUP BY category"
            ).fetchall()
        }
    return render_template("form_admin.html", submissions=submissions, counts=counts)


@app.route("/admin/forms/image/<filename>")
def form_attachment(filename):
    if not session.get("recording_admin_authenticated"):
        abort(403)
    # DBに登録されたランダム生成名の画像だけを配信する
    with form_connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM form_submissions WHERE image_filename = ?", (filename,)
        ).fetchone()
    if not row:
        abort(404)
    path = FORM_UPLOAD_DIR / Path(filename).name
    if not path.is_file():
        abort(404)
    return send_file(path)


@app.route("/roster")
def roster_page():
    """4桁番号と名前だけで管理し、番号から学年・クラス・出席番号を取得する名簿ページ。"""
    roster_file = Path(__file__).resolve().parent / "roster_data.json"
    try:
        with roster_file.open("r", encoding="utf-8") as f:
            raw_students = json.load(f)
    except (OSError, json.JSONDecodeError):
        raw_students = []

    # JSONの最上位は、生徒データを並べた配列であることを確認します。
    if not isinstance(raw_students, list):
        raw_students = []

    students = []
    for item in raw_students:
        # 配列内に辞書以外の値が混ざっていても処理を止めません。
        if not isinstance(item, dict):
            continue
        number = str(item.get("number", "")).strip()
        name = str(item.get("name", "")).strip()
        # 4桁の番号以外は名簿データとして扱わない
        if not re.fullmatch(r"\d{4}", number) or not name:
            continue
        students.append({
            "number": number,
            "grade": number[0],
            "class": number[1],
            "attendance": int(number[2:4]),
            "name": name,
        })

    query = request.args.get("q", "").strip()
    class_filter = request.args.get("class", "").strip()
    results = students
    if class_filter in {"1", "2", "3", "4"}:
        results = [s for s in results if s["class"] == class_filter]
    else:
        class_filter = ""
    if query:
        compact = re.sub(r"\s+", "", query)
        # 4桁番号（1桁目=学年、2桁目=クラス、下2桁=出席番号）
        if re.fullmatch(r"\d{4}", compact):
            results = [s for s in results if s["number"] == compact]
        else:
            # 「1年2組」「2組」「01番」「01」などを認識
            grade_match = re.search(r"(\d)年", compact)
            class_match = re.search(r"(\d)組", compact)
            attendance_match = re.fullmatch(r"(\d{1,2})番?", compact)
            if grade_match or class_match:
                grade = grade_match.group(1) if grade_match else None
                klass = class_match.group(1) if class_match else None
                results = [s for s in students
                           if (grade is None or s["grade"] == grade)
                           and (klass is None or s["class"] == klass)]
            elif attendance_match:
                attendance = int(attendance_match.group(1))
                results = [s for s in results if s["attendance"] == attendance]
            else:
                results = [s for s in results if query.casefold() in s["name"].casefold()]

    results = sorted(results, key=lambda s: (int(s["number"])))
    return render_template(
        "roster.html", students=results, query=query, class_filter=class_filter,
        weather_place=selected_weather_place(),
        railway_label=ROUTE_OPTIONS[selected_route()],
    )

# ==================================================
# 録音（MP3は static/recording/ に手動で配置）
# ==================================================

BASE_DIR = Path(__file__).resolve().parent
RECORDING_DIR = BASE_DIR / "static" / "recording"
RECORDING_DB = BASE_DIR / "recordings.db"

# タグ・人物の表示順は録音管理画面から編集し、SQLiteに保存します。
TAG_ORDER_SETTING_KEY = "recording_tag_order"
PEOPLE_ORDER_SETTING_KEY = "recording_people_order"


def _get_saved_order(conn, setting_key):
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (setting_key,)).fetchone()
    if not row:
        return []
    try:
        value = json.loads(row["value"])
        return [str(item).strip() for item in value if isinstance(item, str) and item.strip()]
    except (TypeError, ValueError, json.JSONDecodeError):
        return []


def get_saved_tag_order(conn):
    return _get_saved_order(conn, TAG_ORDER_SETTING_KEY)


def get_saved_people_order(conn):
    return _get_saved_order(conn, PEOPLE_ORDER_SETTING_KEY)


def get_recording_db():
    conn = sqlite3.connect(RECORDING_DB)
    conn.row_factory = sqlite3.Row
    return conn


def init_recording_db():
    RECORDING_DIR.mkdir(parents=True, exist_ok=True)
    with get_recording_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS recordings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL DEFAULT '',
                people TEXT NOT NULL DEFAULT '',
                recorded_at TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        for path in RECORDING_DIR.iterdir():
            if path.is_file() and path.suffix.lower() == ".mp3":
                conn.execute(
                    "INSERT OR IGNORE INTO recordings (filename, title) VALUES (?, ?)",
                    (path.name, path.stem.replace('_', ' '))
                )


def split_tags(value):
    return [part.strip() for part in (value or '').replace('、', ',').split(',') if part.strip()]


@app.route("/recording", methods=["GET", "POST"])
def recording_page():
    init_recording_db()
    if request.method == "POST":
        filename = Path(request.form.get("filename", "").strip()).name
        title = request.form.get("title", "").strip()
        people = request.form.get("people", "").strip()
        recorded_at = request.form.get("recorded_at", "").strip()
        tags = request.form.get("tags", "").strip()
        audio_path = RECORDING_DIR / filename
        if filename.lower().endswith(".mp3") and audio_path.is_file() and title:
            with get_recording_db() as conn:
                conn.execute(
                    """INSERT INTO recordings (filename, title, people, recorded_at, tags)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(filename) DO UPDATE SET
                         title=excluded.title, people=excluded.people,
                         recorded_at=excluded.recorded_at, tags=excluded.tags""",
                    (filename, title, people, recorded_at, tags)
                )
        return redirect(url_for("recording_page"))

    query = request.args.get("q", "").strip()
    search_scope = request.args.get("scope", "all").strip().lower()
    if search_scope not in {"all", "title", "people", "date", "tags"}:
        search_scope = "all"
    # 初期表示は管理画面で設定した人物順にします。
    sort_by = request.args.get("sort", "people").strip().lower()
    if sort_by not in {"date", "people", "tags"}:
        sort_by = "people"

    with get_recording_db() as conn:
        rows = conn.execute("SELECT * FROM recordings").fetchall()
        tag_options, person_options = [], []
        seen_tags, seen_people = set(), set()
        for row in rows:
            for tag in split_tags(row['tags']):
                if tag.casefold() not in seen_tags:
                    seen_tags.add(tag.casefold()); tag_options.append(tag)
            for person in (row['people'] or '').replace('、', ',').split(','):
                person = person.strip()
                if person and person.casefold() not in seen_people:
                    seen_people.add(person.casefold()); person_options.append(person)
        saved_order = get_saved_tag_order(conn)
        saved_people_order = get_saved_people_order(conn)
        rank = {tag.casefold(): i for i, tag in enumerate(saved_order)}
        people_rank = {person.casefold(): i for i, person in enumerate(saved_people_order)}
        tag_options.sort(key=lambda tag: (0, rank[tag.casefold()]) if tag.casefold() in rank else (1, tag.casefold()))
        person_options.sort(key=lambda person: (0, people_rank[person.casefold()]) if person.casefold() in people_rank else (1, person.casefold()))

        if query:
            like = f"%{query}%"
            search_columns = {
                "title": "title LIKE ? OR filename LIKE ?",
                "people": "people LIKE ?",
                "date": "recorded_at LIKE ?",
                "tags": "tags LIKE ?",
                "all": "title LIKE ? OR filename LIKE ? OR people LIKE ? OR recorded_at LIKE ? OR tags LIKE ?",
            }
            where_clause = search_columns[search_scope]
            recordings = conn.execute(
                f"SELECT * FROM recordings WHERE ({where_clause})",
                tuple([like] * where_clause.count('?'))
            ).fetchall()
        else:
            recordings = rows

    def sort_key(item):
        if sort_by == 'people':
            # 管理画面で保存した人物順を録音一覧の「人名順」にも反映します。
            # 複数人物が登録されている場合は、設定順で最も先の人物を基準にします。
            item_people = [
                person.strip()
                for person in (item['people'] or '').replace('、', ',').split(',')
                if person.strip()
            ]
            if item_people:
                person_key = min(
                    (0, people_rank[person.casefold()], person.casefold())
                    if person.casefold() in people_rank
                    else (1, len(people_rank), person.casefold())
                    for person in item_people
                )
            else:
                person_key = (2, len(people_rank), '')
            return (person_key, (item['title'] or '').casefold())
        if sort_by == 'tags':
            # 管理画面で保存したタグ順を使い、録音に付いているタグのうち
            # 最も優先順位が高いタグを基準に並べます。未登録タグは末尾側です。
            item_tags = split_tags(item['tags'])
            if not item_tags:
                tag_key = (2, '', '')
            else:
                tag_key = min(
                    (0, tag_rank[tag.casefold()], tag.casefold())
                    if tag.casefold() in tag_rank
                    else (1, 0, tag.casefold())
                    for tag in item_tags
                )
            return (tag_key, (item['title'] or '').casefold())
        return (item['recorded_at'] or '', (item['title'] or '').casefold())

    # 保存済みの表示順を録音一覧の「タグ順」ソートにも共通利用します。
    tag_rank = {tag.casefold(): i for i, tag in enumerate(saved_order)}
    recordings = sorted(recordings, key=sort_key, reverse=(sort_by == 'date'))

    return render_template(
        "recording.html", recordings=recordings, query=query,
        search_scope=search_scope, tag_options=tag_options,
        person_options=person_options, sort_by=sort_by,
        weather_place=selected_weather_place(), railway_label=ROUTE_OPTIONS[selected_route()],
    )


@app.route("/recording/download/<path:filename>")
def download_recording(filename):
    safe_name = Path(filename).name
    if safe_name != filename or not safe_name.lower().endswith('.mp3'):
        abort(404)
    path = RECORDING_DIR / safe_name
    if not path.is_file():
        abort(404)
    return send_file(path, as_attachment=True, download_name=safe_name, mimetype='audio/mpeg')


@app.route("/recording/download-all")
def download_all_recordings():
    init_recording_db()
    memory_file = io.BytesIO()
    with get_recording_db() as conn, zipfile.ZipFile(memory_file, 'w', zipfile.ZIP_DEFLATED) as archive:
        rows = conn.execute("SELECT filename, title FROM recordings ORDER BY title COLLATE NOCASE").fetchall()
        added = 0
        for row in rows:
            filename = Path(row['filename']).name
            path = RECORDING_DIR / filename
            if filename.lower().endswith('.mp3') and path.is_file():
                archive.write(path, arcname=filename)
                added += 1
    if added == 0:
        return "ダウンロードできる録音ファイルがありません。", 404
    memory_file.seek(0)
    return send_file(memory_file, mimetype='application/zip', as_attachment=True, download_name='recordings.zip')


# ==================================================
# 録音管理（タイトル・人物名・日付・タグの編集）
# ==================================================

@app.route("/admin", methods=["GET"])
def admin_dashboard():
    """管理者用ページ。録音・スタンプ・時間割の管理入口。"""
    if not session.get("recording_admin_authenticated"):
        return redirect(url_for("recording_admin_login", next=url_for("admin_dashboard")))
    return render_template("admin_dashboard.html")


@app.route("/recording/admin/login", methods=["GET", "POST"])
def recording_admin_login():
    configured_password = RECORDING_ADMIN_PASSWORD
    error = ""
    if request.method == "POST":
        submitted = request.form.get("password", "")
        if configured_password and secrets.compare_digest(
            submitted.encode("utf-8"), configured_password.encode("utf-8")
        ):
            session["recording_admin_authenticated"] = True
            session.permanent = True
            next_url = request.form.get("next", request.args.get("next", ""))
            if next_url.startswith("/") and not next_url.startswith("//"):
                return redirect(next_url)
            return redirect(url_for("admin_dashboard"))
        error = "管理用パスワードが未設定か、パスワードが違います。"
    return render_template("recording_admin_login.html", error=error, next_url=request.args.get("next", ""))


@app.route("/recording/admin/logout", methods=["POST"])
def recording_admin_logout():
    session.pop("recording_admin_authenticated", None)
    return redirect(url_for("recording_admin_login"))


@app.route("/recording/admin", methods=["GET", "POST"])
def recording_admin():
    if not session.get("recording_admin_authenticated"):
        return redirect(url_for("recording_admin_login"))
    init_recording_db()
    if request.method == "POST":
        action = request.form.get("action", "save_all")
        query = request.form.get("q", "")
        if action == "save_tag_order":
            submitted_order = []
            seen = set()
            for raw_tag in request.form.getlist("tag_order"):
                tag = raw_tag.strip()
                if tag and tag.casefold() not in seen:
                    submitted_order.append(tag)
                    seen.add(tag.casefold())
            with get_recording_db() as conn:
                all_rows = conn.execute("SELECT tags FROM recordings").fetchall()
                existing_tags = []
                existing_seen = set()
                for row in all_rows:
                    for tag in split_tags(row["tags"]):
                        if tag.casefold() not in existing_seen:
                            existing_seen.add(tag.casefold())
                            existing_tags.append(tag)
                # 画面送信後に追加されたタグも失わず、最後に追加する
                for tag in existing_tags:
                    if tag.casefold() not in seen:
                        submitted_order.append(tag)
                        seen.add(tag.casefold())
                conn.execute(
                    "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (TAG_ORDER_SETTING_KEY, json.dumps(submitted_order, ensure_ascii=False))
                )
                conn.commit()
            flash("タグの並び順を保存しました。検索画面にも反映されます。", "success")
            return redirect(url_for("recording_admin", q=query))
        if action == "save_people_order":
            submitted_order = []
            seen = set()
            for raw_person in request.form.getlist("people_order"):
                person = raw_person.strip()
                if person and person.casefold() not in seen:
                    submitted_order.append(person)
                    seen.add(person.casefold())
            with get_recording_db() as conn:
                all_rows = conn.execute("SELECT people FROM recordings").fetchall()
                existing_people = []
                existing_seen = set()
                for row in all_rows:
                    for person in (row["people"] or "").replace("、", ",").split(","):
                        person = person.strip()
                        if person and person.casefold() not in existing_seen:
                            existing_seen.add(person.casefold())
                            existing_people.append(person)
                # 保存画面を開いた後に追加された人物名も順番から失わない
                for person in existing_people:
                    if person.casefold() not in seen:
                        submitted_order.append(person)
                        seen.add(person.casefold())
                conn.execute(
                    "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (PEOPLE_ORDER_SETTING_KEY, json.dumps(submitted_order, ensure_ascii=False))
                )
                conn.commit()
            flash("人物の並び順を保存しました。検索画面にも反映されます。", "success")
            return redirect(url_for("recording_admin", q=query))
        if action == "delete":
            rec_id = request.form.get("id", type=int)
            with get_recording_db() as conn:
                row = conn.execute("SELECT filename FROM recordings WHERE id = ?", (rec_id,)).fetchone()
                if row is None:
                    flash("削除対象の録音が見つかりませんでした。", "error")
                else:
                    filename = Path(row["filename"]).name
                    conn.execute("DELETE FROM recordings WHERE id = ?", (rec_id,))
                    conn.commit()
                    audio_path = RECORDING_DIR / filename
                    if audio_path.is_file() and audio_path.resolve().parent == RECORDING_DIR.resolve():
                        try:
                            audio_path.unlink()
                            flash("録音情報と音声ファイルを削除しました。", "success")
                        except OSError:
                            flash("録音情報は削除しましたが、音声ファイルを削除できませんでした。", "error")
                    else:
                        flash("録音情報を削除しました。音声ファイルは見つかりませんでした。", "success")
            return redirect(url_for("recording_admin", q=query))
        if action == "save_all":
            saved = errors = 0
            with get_recording_db() as conn:
                for raw_id in request.form.getlist("recording_ids"):
                    try:
                        rec_id = int(raw_id)
                    except (TypeError, ValueError):
                        errors += 1
                        continue
                    title = request.form.get(f"title_{rec_id}", "").strip()
                    people = request.form.get(f"people_{rec_id}", "").strip()
                    recorded_at = request.form.get(f"recorded_at_{rec_id}", "").strip()
                    raw_tags = request.form.get(f"tags_{rec_id}", "")
                    tags = ",".join(dict.fromkeys(tag.strip() for tag in raw_tags.replace("、", ",").split(",") if tag.strip()))
                    if not title:
                        errors += 1
                        continue
                    result = conn.execute("UPDATE recordings SET title=?, people=?, recorded_at=?, tags=? WHERE id=?", (title, people, recorded_at, tags, rec_id))
                    if result.rowcount:
                        saved += 1
                conn.commit()
            flash(f"{saved}件を保存しました。" + (f" {errors}件は未保存です。" if errors else ""), "error" if errors else "success")
        return redirect(url_for("recording_admin", q=query))
    query = request.args.get("q", "").strip()
    with get_recording_db() as conn:
        if query:
            like = f"%{query}%"
            rows = conn.execute("SELECT * FROM recordings WHERE title LIKE ? OR filename LIKE ? OR people LIKE ? OR tags LIKE ? ORDER BY COALESCE(recorded_at, '') DESC, title COLLATE NOCASE", (like, like, like, like)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM recordings ORDER BY COALESCE(recorded_at, '') DESC, title COLLATE NOCASE").fetchall()
    with get_recording_db() as conn:
        all_tag_rows = conn.execute("SELECT tags FROM recordings").fetchall()
        all_people_rows = conn.execute("SELECT people FROM recordings").fetchall()
        all_tags = []
        seen_tags = set()
        for row in all_tag_rows:
            for tag in split_tags(row["tags"]):
                if tag.casefold() not in seen_tags:
                    seen_tags.add(tag.casefold())
                    all_tags.append(tag)
        all_people = []
        seen_people = set()
        for row in all_people_rows:
            for person in (row["people"] or "").replace("、", ",").split(","):
                person = person.strip()
                if person and person.casefold() not in seen_people:
                    seen_people.add(person.casefold())
                    all_people.append(person)
        saved_order = get_saved_tag_order(conn)
        saved_people_order = get_saved_people_order(conn)
    order_rank = {tag.casefold(): i for i, tag in enumerate(saved_order)}
    all_tags.sort(key=lambda tag: (0, order_rank[tag.casefold()]) if tag.casefold() in order_rank else (1, tag.casefold()))
    people_order_rank = {person.casefold(): i for i, person in enumerate(saved_people_order)}
    all_people.sort(key=lambda person: (0, people_order_rank[person.casefold()]) if person.casefold() in people_order_rank else (1, person.casefold()))
    return render_template("recording_admin.html", recordings=rows, query=query, tag_order=all_tags, people_order=all_people)


# ==================================================
# スタンプ（画像は static/stamps/ に手動で配置）
# 録音とは別DBを使い、既存の録音データに影響しないようにします。
# ==================================================
STAMP_DIR = BASE_DIR / "static" / "stamps"
STAMP_DB = BASE_DIR / "stamps.db"
STAMP_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".bmp"}
STAMP_TAG_ORDER_SETTING_KEY = "stamp_tag_order"
STAMP_PEOPLE_ORDER_SETTING_KEY = "stamp_people_order"


def get_stamp_db():
    conn = sqlite3.connect(STAMP_DB)
    conn.row_factory = sqlite3.Row
    return conn


def init_stamp_db():
    STAMP_DIR.mkdir(parents=True, exist_ok=True)
    with get_stamp_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS stamp_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS stamps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL DEFAULT '',
                people TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # 既存DBにも番号列を追加し、既存スタンプにはID順で1から番号を付けます。
        columns = {row[1] for row in conn.execute("PRAGMA table_info(stamps)").fetchall()}
        if "number" not in columns:
            conn.execute("ALTER TABLE stamps ADD COLUMN number INTEGER NOT NULL DEFAULT 0")
            existing = conn.execute("SELECT id FROM stamps ORDER BY id").fetchall()
            for number, row in enumerate(existing, start=1):
                conn.execute("UPDATE stamps SET number = ? WHERE id = ?", (number, row["id"]))
        # フォルダに新しく置かれた画像を自動登録。既存のタイトル等は上書きしません。
        for path in STAMP_DIR.iterdir():
            if path.is_file() and path.suffix.lower() in STAMP_IMAGE_EXTENSIONS and not path.name.startswith("."):
                conn.execute(
                    "INSERT OR IGNORE INTO stamps (filename, title) VALUES (?, ?)",
                    (path.name, path.stem.replace("_", " "))
                )
        # 新しく検出した画像には、現在の最大番号の次の番号を付けます。
        next_number = conn.execute("SELECT COALESCE(MAX(number), 0) + 1 FROM stamps").fetchone()[0]
        unnumbered = conn.execute("SELECT id FROM stamps WHERE number IS NULL OR number <= 0 ORDER BY id").fetchall()
        for row in unnumbered:
            conn.execute("UPDATE stamps SET number = ? WHERE id = ?", (next_number, row["id"]))
            next_number += 1
        # フォルダからなくなった画像の管理情報も一覧から除外します。
        rows = conn.execute("SELECT id, filename FROM stamps").fetchall()
        for row in rows:
            filename = Path(row["filename"]).name
            if filename != row["filename"] or not (STAMP_DIR / filename).is_file():
                conn.execute("DELETE FROM stamps WHERE id = ?", (row["id"],))


def get_stamp_saved_order(conn, key):
    row = conn.execute("SELECT value FROM stamp_settings WHERE key = ?", (key,)).fetchone()
    if not row:
        return []
    try:
        value = json.loads(row["value"])
        return [str(item).strip() for item in value if isinstance(item, str) and item.strip()]
    except (TypeError, ValueError, json.JSONDecodeError):
        return []


def stamp_metadata_options(rows):
    tags, people, seen_tags, seen_people = [], [], set(), set()
    for row in rows:
        for tag in split_tags(row["tags"]):
            if tag.casefold() not in seen_tags:
                seen_tags.add(tag.casefold())
                tags.append(tag)
        for person in (row["people"] or "").replace("、", ",").split(","):
            person = person.strip()
            if person and person.casefold() not in seen_people:
                seen_people.add(person.casefold())
                people.append(person)
    return tags, people



@app.route("/quiz")
def quiz_page():
    quiz_path = Path(app.root_path) / "static" / "quiz_data.json"
    try:
        with open(quiz_path, encoding="utf-8") as f:
            quiz_data = json.load(f)
    except (OSError, ValueError):
        quiz_data = []
    return render_template(
        "quiz.html",
        quiz_data=quiz_data,
        weather_place=selected_weather_place(),
        railway_label=ROUTE_OPTIONS[selected_route()],
    )


@app.route("/stamp", methods=["GET"])
def stamp_page():
    init_stamp_db()
    query = request.args.get("q", "").strip()
    search_scope = request.args.get("scope", "all").strip().lower()
    if search_scope not in {"all", "title", "people", "tags"}:
        search_scope = "all"
    sort_by = request.args.get("sort", "people").strip().lower()
    if sort_by not in {"number", "title", "people", "tags"}:
        sort_by = "people"

    with get_stamp_db() as conn:
        all_rows = conn.execute("SELECT * FROM stamps").fetchall()
        tag_options, person_options = stamp_metadata_options(all_rows)
        saved_tags = get_stamp_saved_order(conn, STAMP_TAG_ORDER_SETTING_KEY)
        saved_people = get_stamp_saved_order(conn, STAMP_PEOPLE_ORDER_SETTING_KEY)

    tag_rank = {item.casefold(): i for i, item in enumerate(saved_tags)}
    people_rank = {item.casefold(): i for i, item in enumerate(saved_people)}
    tag_options.sort(key=lambda item: (0, tag_rank[item.casefold()]) if item.casefold() in tag_rank else (1, item.casefold()))
    person_options.sort(key=lambda item: (0, people_rank[item.casefold()]) if item.casefold() in people_rank else (1, item.casefold()))

    rows = list(all_rows)
    if query:
        q = query.casefold()
        def matches(row):
            fields = {
                "title": [row["title"], row["filename"]],
                "people": [row["people"]],
                "tags": [row["tags"]],
                "all": [row["title"], row["filename"], row["people"], row["tags"]],
            }[search_scope]
            return any(q in (value or "").casefold() for value in fields)
        rows = [row for row in rows if matches(row)]

    def sort_key(row):
        title_key = (row["title"] or row["filename"]).casefold()
        if sort_by == "number":
            return (int(row["number"] or 0), title_key, row["filename"].casefold())
        if sort_by == "title":
            return (title_key, row["filename"].casefold())
        if sort_by == "tags":
            vals = split_tags(row["tags"])
            rank = min([(0, tag_rank[v.casefold()], v.casefold()) if v.casefold() in tag_rank else (1, 0, v.casefold()) for v in vals], default=(2, 0, ""))
            # タグのグループ内では、スタンプ番号の昇順に並べる
            return (rank, int(row["number"] or 0), title_key, row["filename"].casefold())
        vals = [v.strip() for v in (row["people"] or "").replace("、", ",").split(",") if v.strip()]
        rank = min([(0, people_rank[v.casefold()], v.casefold()) if v.casefold() in people_rank else (1, len(people_rank), v.casefold()) for v in vals], default=(2, len(people_rank), ""))
        # 同じ人物のグループ内では、スタンプ番号の昇順に並べる
        return (rank, int(row["number"] or 0), title_key, row["filename"].casefold())
    rows.sort(key=sort_key)
    return render_template(
        "stamp.html", stamps=rows, query=query, search_scope=search_scope,
        sort_by=sort_by, tag_options=tag_options, person_options=person_options,
        weather_place=selected_weather_place(), railway_label=ROUTE_OPTIONS[selected_route()]
    )


@app.route("/stamp/admin", methods=["GET", "POST"])
def stamp_admin():
    if not session.get("recording_admin_authenticated"):
        return redirect(url_for("recording_admin_login", next=url_for("stamp_admin")))
    init_stamp_db()
    query = request.args.get("q", "").strip()
    if request.method == "POST":
        action = request.form.get("action", "save_all")
        query = request.form.get("q", query).strip()
        if action in {"save_tag_order", "save_people_order"}:
            is_tags = action == "save_tag_order"
            key = STAMP_TAG_ORDER_SETTING_KEY if is_tags else STAMP_PEOPLE_ORDER_SETTING_KEY
            field = "tag_order" if is_tags else "people_order"
            submitted, seen = [], set()
            for raw in request.form.getlist(field):
                value = raw.strip()
                if value and value.casefold() not in seen:
                    submitted.append(value)
                    seen.add(value.casefold())
            with get_stamp_db() as conn:
                all_rows = conn.execute("SELECT tags, people FROM stamps").fetchall()
                _, all_people = stamp_metadata_options(all_rows)
                all_tags, _ = stamp_metadata_options(all_rows)
                existing = all_tags if is_tags else all_people
                for value in existing:
                    if value.casefold() not in seen:
                        submitted.append(value)
                        seen.add(value.casefold())
                conn.execute("INSERT INTO stamp_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(submitted, ensure_ascii=False)))
                conn.commit()
            flash(("タグ" if is_tags else "人物") + "の表示順を保存しました。", "success")
            return redirect(url_for("stamp_admin", q=query))
        if action == "delete":
            stamp_id = request.form.get("id", type=int)
            with get_stamp_db() as conn:
                row = conn.execute("SELECT filename FROM stamps WHERE id = ?", (stamp_id,)).fetchone()
                if row is None:
                    flash("削除対象のスタンプが見つかりませんでした。", "error")
                else:
                    filename = Path(row["filename"]).name
                    conn.execute("DELETE FROM stamps WHERE id = ?", (stamp_id,))
                    conn.commit()
                    image_path = (STAMP_DIR / filename).resolve()
                    if image_path.parent == STAMP_DIR.resolve() and image_path.is_file():
                        try:
                            image_path.unlink()
                            flash("スタンプ情報と画像を削除しました。", "success")
                        except OSError:
                            flash("情報は削除しましたが、画像ファイルを削除できませんでした。", "error")
                    else:
                        flash("スタンプ情報を削除しました。画像ファイルは見つかりませんでした。", "success")
            return redirect(url_for("stamp_admin", q=query))
        if action == "save_all":
            saved = errors = 0
            with get_stamp_db() as conn:
                for raw_id in request.form.getlist("stamp_ids"):
                    try:
                        stamp_id = int(raw_id)
                    except (TypeError, ValueError):
                        errors += 1
                        continue
                    title = request.form.get(f"title_{stamp_id}", "").strip()
                    people = request.form.get(f"people_{stamp_id}", "").strip()
                    tags = ",".join(dict.fromkeys(tag.strip() for tag in request.form.get(f"tags_{stamp_id}", "").replace("、", ",").split(",") if tag.strip()))
                    try:
                        number = int(request.form.get(f"number_{stamp_id}", "").strip())
                    except (TypeError, ValueError):
                        errors += 1
                        continue
                    if not title or number < 1:
                        errors += 1
                        continue
                    result = conn.execute("UPDATE stamps SET number=?, title=?, people=?, tags=? WHERE id=?", (number, title, people, tags, stamp_id))
                    if result.rowcount:
                        saved += 1
                conn.commit()
            flash(f"{saved}件のスタンプ情報を保存しました。" + (f" {errors}件は未保存です。" if errors else ""), "error" if errors else "success")
            return redirect(url_for("stamp_admin", q=query))

    with get_stamp_db() as conn:
        if query:
            like = f"%{query}%"
            rows = conn.execute("SELECT * FROM stamps WHERE title LIKE ? OR filename LIKE ? OR people LIKE ? OR tags LIKE ? ORDER BY number, title COLLATE NOCASE", (like, like, like, like)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM stamps ORDER BY number, title COLLATE NOCASE").fetchall()
        all_rows = conn.execute("SELECT * FROM stamps").fetchall()
        tags, people = stamp_metadata_options(all_rows)
        saved_tags = get_stamp_saved_order(conn, STAMP_TAG_ORDER_SETTING_KEY)
        saved_people = get_stamp_saved_order(conn, STAMP_PEOPLE_ORDER_SETTING_KEY)
    trank = {v.casefold(): i for i, v in enumerate(saved_tags)}
    prank = {v.casefold(): i for i, v in enumerate(saved_people)}
    tags.sort(key=lambda v: (0, trank[v.casefold()]) if v.casefold() in trank else (1, v.casefold()))
    people.sort(key=lambda v: (0, prank[v.casefold()]) if v.casefold() in prank else (1, v.casefold()))
    return render_template("stamp_admin.html", stamps=rows, query=query, tag_order=tags, people_order=people,
                           weather_place=selected_weather_place(), railway_label=ROUTE_OPTIONS[selected_route()])


@app.route("/video")
def video_page():
    return redirect("https://youtube.com/playlist?list=PLCGJL6NeediL94IzE4Kk-dxjv5h7SRTzR&si=w2oGM9GDTKQxV6wT")


@app.route("/calculator")
def calculator_page():
    return render_template(
        "calculator.html",
        weather_place=selected_weather_place(),
        railway_label=ROUTE_OPTIONS[selected_route()],
    )


@app.route("/calculator/history")
def calculator_history_page():
    return render_template(
        "calculator_history.html",
        weather_place=selected_weather_place(),
        railway_label=ROUTE_OPTIONS[selected_route()],
    )


@app.route("/unit-converter")
def unit_converter_page():
    return render_template(
        "unit_converter.html",
        weather_place=selected_weather_place(),
        railway_label=ROUTE_OPTIONS[selected_route()],
    )

# ==================================================
# 運行情報API
# ==================================================

@app.route("/api/operation")
def api_operation():
    response = jsonify(
        fetch_operation_status(selected_route())
    )

    response.headers["Cache-Control"] = "no-store"

    return response


# ==================================================
# 複数路線の運行異常情報API
# ==================================================

@app.route("/api/operation-alerts")
def api_operation_alerts():
    response = jsonify({
        "alerts": fetch_operation_alerts(),
        "updated_at": datetime.now(JST).strftime("%H:%M"),
    })

    response.headers["Cache-Control"] = "no-store"

    return response


# ==================================================
# 時刻API
# ==================================================

@app.route("/api/time")
def api_time():
    now = datetime.now(JST)

    return jsonify({
        "time": now.strftime("%H:%M"),
        "date": f"{now.year}年{now.month}月{now.day}日",
        "weekday": "月火水木金土日"[now.weekday()],
    })


# ==================================================
# 起動
# ==================================================

if __name__ == "__main__":
    app.run(debug=True)
"""
게코디펜스(크레 모프 운빨디펜스) 외부 랭킹 API
================================================
- 게임(미니앱 / 안드로이드 웹뷰)이 부르는 최소 API만 담은 독립 서버.
- Render 무료 플랜에 그대로 올릴 수 있도록 만들었다. (gunicorn app:app)

엔드포인트
----------
GET  /              간단한 상태 페이지(주소 확인용)
GET  /api/health    {"ok": true, "storage": "postgres"|"sqlite", "breeders": N, ...}
GET  /api/load      {"rankings": [...], "champion": {...}}   ← 게임 시작 시 1회
GET  /api/rankings  {"rankings": [...]}                      ← 랭킹 모달 열 때
POST /api/score     브리더 최고 기록 등록/갱신 → {"ok": true, "rankings": [...]}
GET  /api/app-version?app=mealworm|gecko   앱 업데이트 안내 팝업 값 (app_version.py)

저장소
------
1) DATABASE_URL 환경변수(예: Render/Neon PostgreSQL)가 있으면 그 DB에 영구 저장한다.
   → Render 무료 웹서비스가 잠들었다 깨어나거나 재배포돼도 랭킹이 그대로 남는다.
2) DATABASE_URL 이 없으면 예전처럼 SQLite 파일(ranking.db, DATA_DIR)로 저장한다.
   → Render 무료 플랜은 디스크가 영구적이지 않아 이 모드는 개발/로컬용이다.
"""
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone

from flask import Flask, jsonify, request
from flask_cors import CORS

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", BASE_DIR)
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "ranking.db")

# 영구 저장소(PostgreSQL) 접속 문자열. Render 대시보드의 Environment 에서 넣는다.
DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()
if DATABASE_URL.lower().startswith("postgres://"):
    # SQLAlchemy 스타일 postgres:// 는 psycopg 가 그대로 받지만, 명시적으로 맞춰 둔다.
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]

PG_CONNECT_TIMEOUT = int(os.environ.get("PG_CONNECT_TIMEOUT", "10"))
# /api/health 는 Render 상태 체크가 자주 부른다. 매번 DB를 깨우면 무료 DB의
# 컴퓨트 시간을 축내므로(잠들지 않게 되므로) 마지막으로 읽은 값을 잠깐 재사용한다.
HEALTH_CACHE_TTL = float(os.environ.get("HEALTH_CACHE_TTL", "600"))

TOP_N = 20
MAX_NAME = 24
MAX_PROMO = 40
MAX_SKIN = 16

CHAMPION = {
    "breeder": "@feedingncare",
    "morph": "릴리화이트 트라이",
    "promo": "매주 목요일 밤 9시 크레 경매&무료분양방!",
    "photo": "champ.jpg",
}

app = Flask(__name__)
# 게임은 미니앱/웹뷰 등 어디서든(출처가 다름) 부를 수 있어야 하므로 전체 허용.
CORS(app, resources={r"/api/*": {"origins": "*"}}, methods=["GET", "POST", "DELETE", "OPTIONS"], send_wildcard=True)

# v2.2.0 — 크레 모프 판독기 개인 브리더 커뮤니티 API (/api/community/*).
# 랭킹 테이블·엔드포인트와 완전히 분리된 Blueprint 로 붙인다.
from community import community_bp  # noqa: E402

app.register_blueprint(community_bp)

# v2.2.6 — 밀웜마켓·게코디펜스 공용 업데이트 안내 팝업 API (/api/app-version?app=mealworm|gecko).
# DB·기존 엔드포인트와 무관한 읽기 전용 Blueprint.
from app_version import app_version_bp  # noqa: E402

app.register_blueprint(app_version_bp)

_schema_lock = threading.Lock()
_schema_ready = {"pg": False, "sqlite": False}
_health_cache = {"at": 0.0, "breeders": None}
_cache_lock = threading.Lock()
_last_rows = {"rows": []}  # DB 가 잠깐 안 될 때 마지막으로 성공한 랭킹을 대신 보여 준다

SQLITE_SCHEMA = """
    CREATE TABLE IF NOT EXISTS rankings (
        breeder_name TEXT PRIMARY KEY,
        promo_text   TEXT NOT NULL DEFAULT '',
        best_wave    INTEGER NOT NULL DEFAULT 1,
        best_score   INTEGER NOT NULL DEFAULT 0,
        mode         TEXT NOT NULL DEFAULT 'normal',
        skin         TEXT NOT NULL DEFAULT 'none',
        updated_at   DATETIME DEFAULT CURRENT_TIMESTAMP
    )
"""

PG_SCHEMA = """
    CREATE TABLE IF NOT EXISTS rankings (
        breeder_name TEXT PRIMARY KEY,
        promo_text   TEXT NOT NULL DEFAULT '',
        best_wave    INTEGER NOT NULL DEFAULT 1,
        best_score   INTEGER NOT NULL DEFAULT 0,
        mode         TEXT NOT NULL DEFAULT 'normal',
        skin         TEXT NOT NULL DEFAULT 'none',
        updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
    )
"""

SELECT_TOP_SQLITE = """
    SELECT breeder_name, promo_text, best_wave, best_score, mode, skin, updated_at
    FROM rankings
    ORDER BY best_wave DESC, best_score DESC
    LIMIT ?
"""

SELECT_TOP_PG = """
    SELECT breeder_name, promo_text, best_wave, best_score, mode, skin, updated_at
    FROM rankings
    ORDER BY best_wave DESC, best_score DESC
    LIMIT %s
"""

# 최고 기록 등록/갱신 — w.수가 높으면 갱신, 같으면 점수가 높을 때만 갱신.
# 홍보 문구와 스킨은 최고 기록이 아니어도 항상 최신 값으로 바꾼다.
UPSERT_SQLITE = """
    INSERT INTO rankings (breeder_name, promo_text, best_wave, best_score, mode, skin)
    VALUES (?, ?, ?, ?, ?, ?)
    ON CONFLICT(breeder_name) DO UPDATE SET
        promo_text = excluded.promo_text,
        mode = CASE WHEN excluded.best_wave > rankings.best_wave
                     OR (excluded.best_wave = rankings.best_wave
                         AND excluded.best_score > rankings.best_score)
                    THEN excluded.mode ELSE rankings.mode END,
        best_score = CASE WHEN excluded.best_wave > rankings.best_wave
                           OR (excluded.best_wave = rankings.best_wave
                               AND excluded.best_score > rankings.best_score)
                          THEN excluded.best_score ELSE rankings.best_score END,
        best_wave = MAX(rankings.best_wave, excluded.best_wave),
        skin = excluded.skin,
        updated_at = CURRENT_TIMESTAMP
"""

UPSERT_PG = """
    INSERT INTO rankings (breeder_name, promo_text, best_wave, best_score, mode, skin)
    VALUES (%s, %s, %s, %s, %s, %s)
    ON CONFLICT (breeder_name) DO UPDATE SET
        promo_text = EXCLUDED.promo_text,
        mode = CASE WHEN EXCLUDED.best_wave > rankings.best_wave
                     OR (EXCLUDED.best_wave = rankings.best_wave
                         AND EXCLUDED.best_score > rankings.best_score)
                    THEN EXCLUDED.mode ELSE rankings.mode END,
        best_score = CASE WHEN EXCLUDED.best_wave > rankings.best_wave
                           OR (EXCLUDED.best_wave = rankings.best_wave
                               AND EXCLUDED.best_score > rankings.best_score)
                          THEN EXCLUDED.best_score ELSE rankings.best_score END,
        best_wave = GREATEST(rankings.best_wave, EXCLUDED.best_wave),
        skin = EXCLUDED.skin,
        updated_at = now()
"""


def storage_name():
    return "postgres" if DATABASE_URL else "sqlite"


def get_db():
    """(커넥션, postgres 여부). 요청마다 새로 열고 닫는다(서버리스 DB가 잠들었다 깨도 안전)."""
    if DATABASE_URL:
        import psycopg
        from psycopg.rows import dict_row

        conn = psycopg.connect(
            DATABASE_URL,
            connect_timeout=PG_CONNECT_TIMEOUT,
            autocommit=True,
            # Neon 풀러(PgBouncer, transaction 모드)는 이름 있는 prepared statement 를
            # 유지하지 못한다. psycopg3 의 자동 prepare 를 꺼서 충돌을 막는다.
            prepare_threshold=None,
            row_factory=dict_row,
        )
        _ensure_schema(conn, True)
        return conn, True

    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    _ensure_schema(conn, False)
    return conn, False


def _ensure_schema(conn, is_pg):
    key = "pg" if is_pg else "sqlite"
    if _schema_ready[key]:
        return
    with _schema_lock:
        if _schema_ready[key]:
            return
        if is_pg:
            with conn.cursor() as cur:
                cur.execute(PG_SCHEMA)
        else:
            conn.execute(SQLITE_SCHEMA)
            conn.commit()
        _schema_ready[key] = True


def close_db(conn, is_pg):
    try:
        conn.close()
    except Exception:
        pass


def _row_dict(row):
    out = dict(row)
    updated = out.get("updated_at")
    if isinstance(updated, datetime):
        out["updated_at"] = updated.astimezone(timezone.utc).isoformat(timespec="seconds")
    return out


def fetch_top(conn, is_pg, limit=TOP_N):
    if is_pg:
        with conn.cursor() as cur:
            cur.execute(SELECT_TOP_PG, (limit,))
            rows = cur.fetchall()
    else:
        rows = conn.execute(SELECT_TOP_SQLITE, (limit,)).fetchall()
    return [_row_dict(r) for r in rows]


def count_breeders(conn, is_pg):
    if is_pg:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM rankings")
            return int(cur.fetchone()["c"])
    return int(conn.execute("SELECT COUNT(*) AS c FROM rankings").fetchone()["c"])


def _int(value, minimum):
    try:
        return max(minimum, int(value))
    except (TypeError, ValueError):
        return minimum


def cached_breeders(conn_getter=None):
    """health 용: TTL 안에서는 마지막 값을 그대로 쓴다."""
    now = time.time()
    with _cache_lock:
        if _health_cache["breeders"] is not None and (now - _health_cache["at"]) < HEALTH_CACHE_TTL:
            return _health_cache["breeders"]
    conn, is_pg = get_db()
    try:
        count = count_breeders(conn, is_pg)
    finally:
        close_db(conn, is_pg)
    with _cache_lock:
        _health_cache["at"] = time.time()
        _health_cache["breeders"] = count
    return count


def _remember_breeders(n):
    with _cache_lock:
        _health_cache["at"] = time.time()
        _health_cache["breeders"] = n


def top_or_cached():
    """TOP 랭킹을 읽는다. DB 오류면 마지막 성공 값을 그대로 돌려준다(게임이 멈추지 않게)."""
    try:
        conn, is_pg = get_db()
        try:
            rows = fetch_top(conn, is_pg)
        finally:
            close_db(conn, is_pg)
    except Exception:
        app.logger.exception("랭킹 조회 실패 — 마지막 성공 값으로 대체")
        return list(_last_rows["rows"])
    with _cache_lock:
        _last_rows["rows"] = rows
    _remember_breeders(len(rows))
    return rows


@app.get("/")
def index():
    return (
        "<!doctype html><meta charset='utf-8'><title>gecko-ranking</title>"
        "<body style='font-family:system-ui;background:#0b1a13;color:#e2e8f0;padding:24px;line-height:1.7'>"
        "<h1 style='color:#fde047'>🦎 gecko-ranking</h1>"
        "<p>크레 모프 운빨디펜스 외부 랭킹 API가 동작 중입니다.</p>"
        "<ul><li>GET /api/health</li><li>GET /api/load</li><li>GET /api/rankings</li>"
        "<li>POST /api/score</li><li>GET /api/community/health</li><li>GET /api/community/posts</li>"
        "<li>POST /api/community/posts</li><li>GET /api/app-version?app=mealworm|gecko</li></ul></body>"
    )


@app.get("/api/health")
def health():
    payload = {
        "ok": True,
        "service": "gecko-ranking",
        "storage": storage_name(),
        "breeders": None,
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    try:
        payload["breeders"] = cached_breeders()
    except Exception as exc:  # DB가 잠깐 안 될 때도 서버 자체는 살아 있음을 알린다.
        payload["ok"] = False
        payload["db_error"] = exc.__class__.__name__
        with _cache_lock:
            if _health_cache["breeders"] is not None:
                payload["breeders"] = _health_cache["breeders"]
        return jsonify(payload), 503
    return jsonify(payload)


@app.get("/api/load")
def load():
    rows = top_or_cached()
    return jsonify(rankings=rows, champion=CHAMPION)


@app.get("/api/rankings")
def get_rankings():
    return jsonify(rankings=top_or_cached())


@app.post("/api/score")
def post_score():
    data = request.get_json(silent=True) or {}
    breeder = str(data.get("breeder_name") or "").strip()[:MAX_NAME]
    promo = str(data.get("promo_text") or "").strip()[:MAX_PROMO]
    wave = _int(data.get("wave"), 1)
    score = _int(data.get("score"), 0)
    mode = "hard" if data.get("mode") == "hard" else "normal"
    skin = str(data.get("skin") or "none")[:MAX_SKIN]

    if not breeder:
        return jsonify(ok=False, error="missing_breeder"), 400

    conn, is_pg = get_db()
    try:
        sql = UPSERT_PG if is_pg else UPSERT_SQLITE
        if is_pg:
            with conn.cursor() as cur:
                cur.execute(sql, (breeder, promo, wave, score, mode, skin))
        else:
            conn.execute(sql, (breeder, promo, wave, score, mode, skin))
            conn.commit()
        rows = fetch_top(conn, is_pg)
    except Exception as exc:
        app.logger.exception("score 저장 실패")
        return jsonify(ok=False, error="storage_unavailable", detail=exc.__class__.__name__), 503
    finally:
        close_db(conn, is_pg)
    _remember_breeders(len(rows))
    return jsonify(ok=True, rankings=rows)


@app.after_request
def add_headers(resp):
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.errorhandler(404)
def not_found(_e):
    return jsonify(ok=False, error="not_found"), 404


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)

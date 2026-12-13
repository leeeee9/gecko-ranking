"""
게코디펜스(크레 모프 운빨디펜스) 외부 랭킹 API
================================================
- 게임(미니앱 / 안드로이드 웹뷰)이 부르는 최소 API만 담은 독립 서버.
- Render 무료 플랜에 그대로 올릴 수 있도록 만들었다. (gunicorn app:app)

엔드포인트
----------
GET  /              간단한 상태 페이지(주소 확인용)
GET  /api/health    {"ok": true, ...}
GET  /api/load      {"rankings": [...], "champion": {...}}   ← 게임 시작 시 1회
GET  /api/rankings  {"rankings": [...]}                      ← 랭킹 모달 열 때
POST /api/score     브리더 최고 기록 등록/갱신 → {"ok": true, "rankings": [...]}

저장은 SQLite 한 파일(ranking.db). DATA_DIR 환경변수로 위치를 바꿀 수 있다.
※ Render 무료 플랜은 디스크가 영구적이지 않아 재배포/재시작 시 초기화될 수 있다.
   오래 남기려면 Render 유료 디스크를 붙이고 DATA_DIR=/var/data 로 지정한다.
"""
import os
import sqlite3
from datetime import datetime, timezone

from flask import Flask, jsonify, request
from flask_cors import CORS

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", BASE_DIR)
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "ranking.db")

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
CORS(app, resources={r"/api/*": {"origins": "*"}}, methods=["GET", "POST", "OPTIONS"], send_wildcard=True)


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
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
    )
    return conn


def fetch_top(conn, limit=TOP_N):
    rows = conn.execute(
        """
        SELECT breeder_name, promo_text, best_wave, best_score, mode, skin, updated_at
        FROM rankings
        ORDER BY best_wave DESC, best_score DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def _int(value, minimum):
    try:
        return max(minimum, int(value))
    except (TypeError, ValueError):
        return minimum


@app.get("/")
def index():
    return (
        "<!doctype html><meta charset='utf-8'><title>gecko-ranking</title>"
        "<body style='font-family:system-ui;background:#0b1a13;color:#e2e8f0;padding:24px;line-height:1.7'>"
        "<h1 style='color:#fde047'>🦎 gecko-ranking</h1>"
        "<p>크레 모프 운빨디펜스 외부 랭킹 API가 동작 중입니다.</p>"
        "<ul><li>GET /api/health</li><li>GET /api/load</li><li>GET /api/rankings</li>"
        "<li>POST /api/score</li></ul></body>"
    )


@app.get("/api/health")
def health():
    with get_db() as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM rankings").fetchone()["c"]
    return jsonify(
        ok=True,
        service="gecko-ranking",
        breeders=count,
        time=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


@app.get("/api/load")
def load():
    with get_db() as conn:
        return jsonify(rankings=fetch_top(conn), champion=CHAMPION)


@app.get("/api/rankings")
def get_rankings():
    with get_db() as conn:
        return jsonify(rankings=fetch_top(conn))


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

    with get_db() as conn:
        cur = conn.execute(
            "SELECT best_wave, best_score FROM rankings WHERE breeder_name = ?",
            (breeder,),
        ).fetchone()
        if cur is None:
            conn.execute(
                """
                INSERT INTO rankings (breeder_name, promo_text, best_wave, best_score, mode, skin)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (breeder, promo, wave, score, mode, skin),
            )
        elif wave > cur["best_wave"] or (wave == cur["best_wave"] and score > cur["best_score"]):
            conn.execute(
                """
                UPDATE rankings
                SET promo_text = ?, best_wave = ?, best_score = ?, mode = ?, skin = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE breeder_name = ?
                """,
                (promo, wave, score, mode, skin, breeder),
            )
        else:
            # 최고 기록이 아니어도 홍보 문구·스킨은 갱신
            conn.execute(
                "UPDATE rankings SET promo_text = ?, skin = ? WHERE breeder_name = ?",
                (promo, skin, breeder),
            )
        conn.commit()
        return jsonify(ok=True, rankings=fetch_top(conn))


@app.errorhandler(404)
def not_found(_e):
    return jsonify(ok=False, error="not_found"), 404


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)

"""
크레 모프 판독기 v2.2.0 — 개인 브리더 커뮤니티 API (Render + Neon PostgreSQL / 로컬 SQLite)

- 로그인 없음(장벽 0): 기기 UUID(deviceId) + 글/댓글마다 4자리 PIN(해시 저장)으로 삭제를 보호한다.
- 기존 랭킹 API(/api/health, /api/load, /api/rankings, /api/score)와 같은 서버·같은 DB(DATABASE_URL)를 쓰되
  테이블/경로/함수는 완전히 분리되어 있어 랭킹 기능은 그대로 유지된다.

엔드포인트
----------
GET    /api/community/health                         콜드스타트 워밍업
GET    /api/community/posts?board=all|morph_q|sale|showcase|qna&deviceId=...&limit=20&offset=0
GET    /api/community/posts/<id>?deviceId=...        상세 + 댓글
GET    /api/community/posts/<id>/image/<idx>         첨부 사진(JPEG) 바이너리
POST   /api/community/posts                          글쓰기 (개인 분양 sale 1일 1건 · 금지어 · 30초 쿨다운)
DELETE /api/community/posts/<id>                     {pin} 검증 후 삭제
POST   /api/community/posts/<id>/comments            댓글
DELETE /api/community/comments/<id>                  {pin} 검증 후 삭제
POST   /api/community/reports                        신고 (서로 다른 deviceId 3건 누적 시 자동 hidden)
POST   /api/community/blocks                         작성자 차단 {blockerDeviceId, blockedDeviceId}

테이블: community_posts · community_post_images · community_comments · community_reports · community_blocks · community_meta
"""
import base64
import hashlib
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from flask import Blueprint, Response, jsonify, request

KST = timezone(timedelta(hours=9))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", BASE_DIR)
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "ranking.db")

DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()
if DATABASE_URL.lower().startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]
PG_CONNECT_TIMEOUT = int(os.environ.get("PG_CONNECT_TIMEOUT", "10"))

community_bp = Blueprint("community", __name__, url_prefix="/api/community")

BOARDS = ("morph_q", "sale", "showcase", "qna")
DEFAULT_NICKNAME = "익명 브리더"
MAX_NICKNAME = 16
MAX_TITLE = 80
MAX_BODY = 2000
MAX_PRICE = 30
MAX_MORPH_SUMMARY = 200
MAX_CONTACT_URL = 300
MAX_IMEAGE_BYTES = 300 * 1024
MAX_IMAGES = 2
MAX_REPORTS_BEFORE_HIDE = 3
POST_COOLDOWN_MS = 30 * 1000
COMMENT_COOLDOWN_MS = 10 * 1000
DUPLICATE_WINDOW_MS = 10 * 60 * 1000
DEFAULT_LIMIT = 20
MAX_LIMIT = 50

# 금지어/스팸 필터 — 욕설·업체 대량 도배·스팸 키워드 (소문자 비교)
BANNED_WORDS = (
    "시발", "씨발", "ㅅㅂ", "ㅆㅂ", "좆", "병신", "개새끼", "개새기", "미친놈", "미친년", "니미",
    "최저가", "대량판매", "대량 판매", "도매가", "도매 판매", "업체 도배", "전국 최저", "광고 문의", "광고문의",
    "텔레그램", "카지노", "토토", "비아그라", "성인용", "선불금", "선입금 유도", "렌탈 문의",
)
# 같은 문자 12회 이상 연속(도배) — 예: ㅋㅋㅋㅋㅋㅋㅋㅋㅋㅋㅋㅋ 는 허용하되 20회 이상은 차단
REPEAT_FLOOD = re.compile(r"(.)\1{19,}")
URL_PATTERN = re.compile(r"https?://", re.IGNORECASE)

_schema_lock = threading.Lock()
_schema_ready = {"pg": False, "sqlite": False}
_last_request = {"at": 0.0}


# ---------------------------------------------------------------------------------------------
# DB 연결 · 스키마
# ---------------------------------------------------------------------------------------------

def storage_name():
    return "postgres" if DATABASE_URL else "sqlite"


def get_db():
    """(커넥션, postgres 여부) — 요청마다 새로 열고 닫는다(서버리스 DB가 잠들었다 깨도 안전)."""
    if DATABASE_URL:
        import psycopg
        from psycopg.rows import dict_row

        conn = psycopg.connect(
            DATABASE_URL,
            connect_timeout=PG_CONNECT_TIMEOUT,
            autocommit=True,
            prepare_threshold=None,
            row_factory=dict_row,
        )
        _ensure_schema(conn, True)
        return conn, True

    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    _ensure_schema(conn, False)
    return conn, False


def close_db(conn, is_pg):
    try:
        conn.close()
    except Exception:
        pass


def _tables_sql():
    return [
        """CREATE TABLE IF NOT EXISTS community_posts (
            id TEXT PRIMARY KEY,
            board TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            nickname TEXT NOT NULL,
            pin_hash TEXT NOT NULL,
            device_id TEXT NOT NULL,
            contact_url TEXT NOT NULL DEFAULT '',
            price_text TEXT NOT NULL DEFAULT '',
            morph_summary TEXT NOT NULL DEFAULT '',
            author_key TEXT NOT NULL DEFAULT '',
            hidden INTEGER NOT NULL DEFAULT 0,
            created_at BIGINT NOT NULL,
            updated_at BIGINT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS community_post_images (
            post_id TEXT NOT NULL,
            idx INTEGER NOT NULL,
            mime TEXT NOT NULL DEFAULT 'image/jpeg',
            data TEXT NOT NULL,
            bytes INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (post_id, idx)
        )""",
        """CREATE TABLE IF NOT EXISTS community_comments (
            id TEXT PRIMARY KEY,
            post_id TEXT NOT NULL,
            nickname TEXT NOT NULL,
            body TEXT NOT NULL,
            pin_hash TEXT NOT NULL,
            device_id TEXT NOT NULL,
            author_key TEXT NOT NULL DEFAULT '',
            hidden INTEGER NOT NULL DEFAULT 0,
            created_at BIGINT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS community_reports (
            id TEXT PRIMARY KEY,
            target_type TEXT NOT NULL,
            target_id TEXT NOT NULL,
            device_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at BIGINT NOT NULL,
            UNIQUE (target_type, target_id, device_id)
        )""",
        """CREATE TABLE IF NOT EXISTS community_blocks (
            blocker_device_id TEXT NOT NULL,
            blocked_author_key TEXT NOT NULL,
            created_at BIGINT NOT NULL,
            PRIMARY KEY (blocker_device_id, blocked_author_key)
        )""",
        """CREATE TABLE IF NOT EXISTS community_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )""",
    ]


def _ensure_schema(conn, is_pg):
    key = "pg" if is_pg else "sqlite"
    if _schema_ready[key]:
        return
    with _schema_lock:
        if _schema_ready[key]:
            return
        for sql in _tables_sql():
            if is_pg:
                with conn.cursor() as cur:
                    cur.execute(sql)
            else:
                conn.execute(sql)
        if not is_pg:
            conn.commit()
        _seed_posts(conn, is_pg)
        _schema_ready[key] = True


def _exec(conn, is_pg, sql, params=()):
    """SELECT/INSERT 공용 실행. sql 내 ? 자리표시자를 postgres 에서는 %s 로 바꾼다.
    돌려주는 값은 dict 목록(INSERT 등은 빈 목록)."""
    q = sql.replace("?", "%s") if is_pg else sql
    if is_pg:
        with conn.cursor() as cur:
            cur.execute(q, params)
            if cur.description is not None:
                return [dict(r) for r in cur.fetchall()]
            return []
    cur = conn.execute(q, params)
    rows = [dict(r) for r in cur.fetchall()] if cur.description is not None else []
    conn.commit()
    return rows


def _one(conn, is_pg, sql, params=()):
    rows = _exec(conn, is_pg, sql, params)
    return rows[0] if rows else None


# ---------------------------------------------------------------------------------------------
# 유틸 · 검증 · 필터
# ---------------------------------------------------------------------------------------------

def _now_ms():
    return int(time.time() * 1000)


def pin_hash(pin):
    return hashlib.sha256(("gecko-community-v1:" + str(pin)).encode("utf-8")).hexdigest()


def author_key(device_id):
    """공개용 작성자 식별키 — 기기 UUID 원문은 절대 내려보내지 않고 이 해시(16자)만 쓴다(차단 대상 지정용)."""
    return hashlib.sha256(("gecko-author-v1:" + str(device_id or "")).encode("utf-8")).hexdigest()[:16]


def _iso(ms):
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat(timespec="seconds")
    except Exception:
        return None


def kst_day_start_ms(now_ms):
    dt = datetime.fromtimestamp(now_ms / 1000.0, tz=KST)
    start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp() * 1000)


def clean_nickname(raw):
    nick = str(raw or "").strip()
    if not nick:
        return DEFAULT_NICKNAME, None
    if len(nick) > MAX_NICKNAME:
        return nick[:MAX_NICKNAME], None
    hit = check_filter(nick)
    if hit:
        return None, "금지어가 포함되어 있어요 (%s)" % hit
    return nick, None


def check_filter(text):
    """금지어/도배 필터 — 걸리면 사유 문자열, 통과하면 None."""
    t = str(text or "")
    low = t.lower()
    for w in BANNED_WORDS:
        if w in low:
            return w
    if REPEAT_FLOOD.search(t):
        return "같은 문자 반복 도배"
    # 본문에 URL 이 2개를 넘으면 업체 도배로 본다(연락 링크는 contactUrl 칸 사용).
    if len(URL_PATTERN.findall(t)) > 2:
        return "링크 도배"
    return None


def is_valid_pin(pin):
    return isinstance(pin, str) and re.fullmatch(r"\d{4}", pin) is not None


def is_valid_device_id(device_id):
    d = str(device_id or "").strip()
    return 8 <= len(d) <= 64 and not any(ch.isspace() for ch in d)


def is_safe_http_url(url):
    u = str(url or "").strip()
    if not u or any(ch.isspace() for ch in u) or len(u) > MAX_CONTACT_URL:
        return False
    low = u.lower()
    if not (low.startswith("https://") or low.startswith("http://")):
        return False
    rest = u.split("://", 1)[1]
    host = re.split(r"[/?#]", rest, maxsplit=1)[0]
    if not host or host.startswith(".") or host.endswith(".") or "." not in host:
        return False
    return True


def decode_images(payload):
    """imageBase64(문자열/목록) → [(mime, base64_text, byte_len), ...]. 실패 시 ValueError(사람이 읽을 메시지)."""
    if payload is None:
        return []
    raw_list = []
    if isinstance(payload, str):
        if payload.strip():
            raw_list = [payload]
    elif isinstance(payload, list):
        raw_list = payload
    else:
        raise ValueError("사진 형식이 올바르지 않아요")

    if len(raw_list) > MAX_IMAGES:
        raise ValueError("사진은 최대 %d장까지 첨부할 수 있어요" % MAX_IMAGES)

    out = []
    for i, item in enumerate(raw_list):
        if not isinstance(item, str) or not item.strip():
            continue
        s = item.strip()
        mime = "image/jpeg"
        if s.lower().startswith("data:"):
            head, _, body = s.partition(",")
            if not _:
                raise ValueError("사진 데이터가 손상됐어요")
            mime = head[5:].split(";")[0].strip().lower() or "image/jpeg"
            s = body.strip()
        if mime not in ("image/jpeg", "image/jpg", "image/png"):
            raise ValueError("JPEG 사진만 첨부할 수 있어요")
        try:
            data = base64.b64decode(s, validate=True)
        except Exception:
            raise ValueError("사진 데이터를 읽지 못했어요 (base64 아님)")
        if len(data) == 0:
            raise ValueError("빈 사진은 첨부할 수 없어요")
        if len(data) > MAX_IMEAGE_BYTES:
            raise ValueError("사진이 너무 커요 (1장 최대 300KB · 자동 압축 후 올려 주세요)")
        is_jpeg = data[:2] == b"\xff\xd8"
        is_png = data[:8] == b"\x89PNG\r\n\x1a\n"
        if not (is_jpeg or is_png):
            raise ValueError("사진 파일이 올바르지 않아요")
        out.append(("image/png" if is_png else "image/jpeg", base64.b64encode(data).decode("ascii"), len(data)))
    return out


# ---------------------------------------------------------------------------------------------
# 시드 글 (idempotent — 고정 id 라 한 번만 들어간다)
# ---------------------------------------------------------------------------------------------

SEED_AUTHOR_FEED = "seed-device-feedingncare"
SEED_AUTHOR_ANON = "seed-device-anonymous"

# (id, board, title, body, nickname, device_id, price_text, morph_summary, minutes_ago)
SEED_POSTS = [
    (
        "seed-morph-q-01", "morph_q",
        "릴리화이트 헷 초초 × 아잔틱 — 아기 모프 예상 봐주세요",
        "첫 해칭이라 아직 발색이 덜 올라왔어요. 부는 릴리화이트 헷 초초, 모는 아잔틱인데 나올 수 있는 모프 조합이 궁금합니다. 사진은 조명 밝은 곳에서 찍었어요.",
        "익명 브리더", SEED_AUTHOR_ANON, "", "", 260,
    ),
    (
        "seed-morph-q-02", "morph_q",
        "파다운 시기 모프 판독이 어렵네요 — 이 아이 릴리 화이트 맞을까요?",
        "같은 개체를 파다운·파업 사진으로 찍어 비교 중입니다. 발색 상태를 바꿔 가며 판독기로 돌려 보시면 팁이 나와요. 브리더분들 의견 부탁드려요.",
        "피딩앤케어", SEED_AUTHOR_FEED, "", "릴리화이트 / 파다운", 180,
    ),
    (
        "seed-showcase-01", "showcase",
        "첫 해칭 아기 성장일지 — 12g에서 28g까지",
        "해칭 직후 12g이던 아이가 두 달 만에 28g이 됐어요. 급여 주기는 3일, 슈퍼푸드 위주로 주고 탈피 때는 습도를 살짝 올렸습니다.",
        "피딩앤케어", SEED_AUTHOR_FEED, "", "릴리화이트", 150,
    ),
    (
        "seed-showcase-02", "showcase",
        "파이어업 발색 비교 — 같은 개체 다른 조명",
        "낮 조명과 저녁 조명에서 찍은 같은 아이입니다. 발색이 확 달라서 발색 상태 칩(파다운/파업)을 눌러 비교해 보는 재미가 있어요.",
        "익명 브리더", SEED_AUTHOR_ANON, "", "", 100,
    ),
    (
        "seed-qna-01", "qna",
        "슈퍼푸드 급여 주기 몇 일마다가 좋을까요?",
        "성체 크레스티드 게코 기준 슈퍼푸드 주기를 2일·3일·4일 중에 고민 중입니다. 개체 관리 탭에서 급여 주기를 정하고 거식하면 다음 급여일을 미루는 식으로 기록하고 있어요.",
        "익명 브리더", SEED_AUTHOR_ANON, "", "", 70,
    ),
    (
        "seed-qna-02", "qna",
        "해칭 초기 습도 관리 질문",
        "부화 직후 아기 사육장 습도는 어느 정도가 좋을까요? 현재 60~70% 유지 중이고, 물그릇은 작은 걸로 하나 넣어 두었습니다.",
        "피딩앤케어", SEED_AUTHOR_FEED, "", "", 45,
    ),
    (
        "seed-sale-01", "sale",
        "[예시 안내] 개인 분양 게시판 이용 방법",
        "이 게시판은 개인 브리더 직거래 전용입니다. 실제 분양 글은 [글쓰기]에서 게시판을 [개인 분양]으로 고르고 가격·연락 링크를 적어 올려 주세요. 개인 분양은 하루에 1건만 올릴 수 있고, 업체 도배 글은 신고로 숨김 처리됩니다. 생물택배는 아래 [도도시 접수]·[렌코몬 접수] 버튼으로 바로 이동해 예약하세요.",
        "피딩앤케어", SEED_AUTHOR_FEED, "예시", "", 30,
    ),
    (
        "seed-sale-02", "sale",
        "[예시 안내] 거래 전 꼭 확인해 주세요",
        "이 글은 실제 매물이 아닌 이용 안내 예시입니다. 직거래·생물택배 모두 거래 책임은 당사자에게 있으며, 피딩앤케어는 거래에 관여하거나 책임지지 않습니다. 연락은 오픈채팅·인스타·피들 링크를 남겨 주세요.",
        "익명 브리더", SEED_AUTHOR_ANON, "예시", "", 12,
    ),
]

SEED_COMMENTS = [
    ("seed-comment-01", "seed-morph-q-01", "피딩앤케어",
     "부모 모프를 넣고 판독기를 돌려 보시면 상위 후보 확률이 나와요. 헷 초초는 열성이니 자손의 일부에만 나타날 수 있습니다.", 240),
    ("seed-comment-02", "seed-morph-q-01", "익명 브리더",
     "아잔틱이 열성이면 50% 확률로 헷 아잔틱이 나오는 거군요. 답변 감사합니다!", 210),
    ("seed-comment-03", "seed-showcase-01", "익명 브리더",
     "성장 속도 좋네요. 슈푸 권장량 배지도 같이 보면 급여량 잡기 편해요.", 120),
]


def _seed_posts(conn, is_pg):
    now = _now_ms()
    try:
        for (pid, board, title, body, nick, dev, price, morph, mins) in SEED_POSTS:
            created = now - mins * 60 * 1000
            _exec(
                conn, is_pg,
                "INSERT INTO community_posts (id, board, title, body, nickname, pin_hash, device_id, contact_url, price_text, morph_summary, author_key, hidden, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, 0, ?, ?) ON CONFLICT (id) DO NOTHING",
                (pid, board, title, body, nick, pin_hash("0000"), dev, price, morph, author_key(dev), created, created),
            )
        for (cid, post_id, nick, body, mins) in SEED_COMMENTS:
            created = now - mins * 60 * 1000
            sd = SEED_AUTHOR_ANON if nick == "익명 브리더" else SEED_AUTHOR_FEED
            _exec(
                conn, is_pg,
                "INSERT INTO community_comments (id, post_id, nickname, body, pin_hash, device_id, author_key, hidden, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?) ON CONFLICT (id) DO NOTHING",
                (cid, post_id, nick, body, pin_hash("0000"), sd, author_key(sd), created),
            )
        _exec(
            conn, is_pg,
            "INSERT INTO community_meta (key, value) VALUES ('seeded_v1', ?) ON CONFLICT (key) DO NOTHING",
            (str(now),),
        )
    except Exception:
        # 시드는 부가 요소 — 실패해도 API 는 살아 있어야 한다.
        pass


# ---------------------------------------------------------------------------------------------
# 직렬화
# ---------------------------------------------------------------------------------------------

def _post_dict(row, device_id=""):
    pid = row["id"]
    image_count = int(row.get("image_count") or 0)
    activity = int(row.get("author_activity") or 0)
    out = {
        "id": pid,
        "board": row["board"],
        "title": row["title"],
        "body": row["body"],
        "nickname": row["nickname"],
        "priceText": row.get("price_text") or "",
        "morphSummary": row.get("morph_summary") or "",
        "contactUrl": row.get("contact_url") or "",
        "commentCount": int(row.get("comment_count") or 0),
        "authorActivity": activity,
        "imageCount": image_count,
        "hasImage": image_count > 0,
        "imageUrls": ["/api/community/posts/%s/image/%d" % (pid, i) for i in range(image_count)],
        "authorKey": row.get("author_key") or "",
        "isSeed": pid.startswith("seed-"),
        "hidden": bool(int(row.get("hidden") or 0)),
        "mine": bool(device_id) and row.get("device_id") == device_id,
        "createdAt": int(row["created_at"]),
        "createdAtIso": _iso(int(row["created_at"])),
    }
    return out


def _comment_dict(row, device_id=""):
    return {
        "id": row["id"],
        "postId": row["post_id"],
        "nickname": row["nickname"],
        "body": row["body"],
        "authorKey": row.get("author_key") or "",
        "isSeed": row["id"].startswith("seed-"),
        "mine": bool(device_id) and row.get("device_id") == device_id,
        "createdAt": int(row["created_at"]),
        "createdAtIso": _iso(int(row["created_at"])),
    }


POST_SELECT = """
    SELECT p.*,
        (SELECT COUNT(*) FROM community_comments c WHERE c.post_id = p.id AND c.hidden = 0) AS comment_count,
        (SELECT COUNT(*) FROM community_posts p2 WHERE p2.device_id = p.device_id)
          + (SELECT COUNT(*) FROM community_comments c2 WHERE c2.device_id = p.device_id) AS author_activity,
        (SELECT COUNT(*) FROM community_post_images i WHERE i.post_id = p.id) AS image_count
    FROM community_posts p
"""


# ---------------------------------------------------------------------------------------------
# 라우트
# ---------------------------------------------------------------------------------------------

@community_bp.get("/health")
def community_health():
    return jsonify(
        ok=True,
        service="gecko-morph-community",
        version="2.2.0",
        storage=storage_name(),
        time=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


@community_bp.get("/posts")
def community_list_posts():
    board = str(request.args.get("board") or "all").strip()
    if board != "all" and board not in BOARDS:
        return jsonify(ok=False, error="bad_board"), 400
    device_id = str(request.args.get("deviceId") or "").strip()
    limit = _clamp_int(request.args.get("limit"), DEFAULT_LIMIT, 1, MAX_LIMIT)
    offset = _clamp_int(request.args.get("offset"), 0, 0, 100000)

    try:
        conn, is_pg = get_db()
    except Exception as exc:
        app_log("list get_db 실패: %s" % exc.__class__.__name__)
        return jsonify(ok=False, error="storage_unavailable"), 503
    try:
        where = ["p.hidden = 0"]
        params = []
        if board != "all":
            where.append("p.board = ?")
            params.append(board)
        if device_id:
            where.append("p.author_key NOT IN (SELECT blocked_author_key FROM community_blocks WHERE blocker_device_id = ?)")
            params.append(device_id)
        where_sql = " WHERE " + " AND ".join(where)
        total_row = _one(conn, is_pg, "SELECT COUNT(*) AS c FROM community_posts p" + where_sql, tuple(params))
        rows = _exec(
            conn, is_pg,
            POST_SELECT + where_sql + " ORDER BY p.created_at DESC, p.id DESC LIMIT ? OFFSET ?",
            tuple(params + [limit, offset]),
        )
    except Exception as exc:
        app_log("list 실패: %s" % exc.__class__.__name__)
        return jsonify(ok=False, error="storage_unavailable"), 503
    finally:
        close_db(conn, is_pg)

    return jsonify(
        ok=True,
        board=board,
        posts=[_post_dict(r, device_id) for r in rows],
        total=int((total_row or {}).get("c") or 0),
        limit=limit,
        offset=offset,
    )


@community_bp.get("/posts/<post_id>")
def community_get_post(post_id):
    device_id = str(request.args.get("deviceId") or "").strip()
    try:
        conn, is_pg = get_db()
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    try:
        row = _one(conn, is_pg, POST_SELECT + " WHERE p.id = ? AND p.hidden = 0", (post_id,))
        if not row:
            return jsonify(ok=False, error="not_found"), 404
        if device_id:
            comments = _exec(
                conn, is_pg,
                "SELECT * FROM community_comments WHERE post_id = ? AND hidden = 0 "
                "AND author_key NOT IN (SELECT blocked_author_key FROM community_blocks WHERE blocker_device_id = ?) "
                "ORDER BY created_at ASC, id ASC",
                (post_id, device_id),
            )
        else:
            comments = _exec(
                conn, is_pg,
                "SELECT * FROM community_comments WHERE post_id = ? AND hidden = 0 ORDER BY created_at ASC, id ASC",
                (post_id,),
            )
    except Exception as exc:
        app_log("detail 실패: %s" % exc.__class__.__name__)
        return jsonify(ok=False, error="storage_unavailable"), 503
    finally:
        close_db(conn, is_pg)

    return jsonify(
        ok=True,
        post=_post_dict(row, device_id),
        comments=[_comment_dict(c, device_id) for c in comments],
    )


@community_bp.get("/posts/<post_id>/image/<int:idx>")
def community_post_image(post_id, idx):
    try:
        conn, is_pg = get_db()
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    try:
        post = _one(conn, is_pg, "SELECT id, hidden FROM community_posts WHERE id = ?", (post_id,))
        if not post or int(post.get("hidden") or 0):
            return jsonify(ok=False, error="not_found"), 404
        img = _one(conn, is_pg, "SELECT mime, data FROM community_post_images WHERE post_id = ? AND idx = ?", (post_id, idx))
        if not img:
            return jsonify(ok=False, error="not_found"), 404
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    finally:
        close_db(conn, is_pg)
    try:
        raw = base64.b64decode(img["data"])
    except Exception:
        return jsonify(ok=False, error="not_found"), 404
    resp = Response(raw, mimetype=img.get("mime") or "image/jpeg")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@community_bp.post("/posts")
def community_create_post():
    data = request.get_json(silent=True) or {}
    board = str(data.get("board") or "").strip()
    title = str(data.get("title") or "").strip()
    body = str(data.get("body") or "").strip()
    pin = data.get("pin")
    pin = str(pin).strip() if pin is not None else ""
    device_id = str(data.get("deviceId") or "").strip()
    contact_url = str(data.get("contactUrl") or "").strip()
    price_text = str(data.get("priceText") or "").strip()[:MAX_PRICE]
    morph_summary = str(data.get("morphSummary") or "").strip()[:MAX_MORPH_SUMMARY]

    if board not in BOARDS:
        return _err("bad_board", "게시판을 골라 주세요")
    if not is_valid_device_id(device_id):
        return _err("bad_device_id", "기기 식별자가 올바르지 않아요")
    if not is_valid_pin(pin):
        return _err("pin_required", "삭제용 4자리 PIN(숫자)을 넣어 주세요")
    if len(title) < 2:
        return _err("title_required", "제목을 2자 이상 넣어 주세요")
    if len(title) > MAX_TITLE:
        return _err("title_too_long", "제목은 %d자까지 쓸 수 있어요" % MAX_TITLE)
    if not body:
        return _err("body_required", "내용을 넣어 주세요")
    if len(body) > MAX_BODY:
        return _err("body_too_long", "내용은 %d자까지 쓸 수 있어요" % MAX_BODY)
    if contact_url and not is_safe_http_url(contact_url):
        return _err("bad_contact_url", "연락 링크는 http 또는 https 주소만 넣을 수 있어요")

    nickname, nick_err = clean_nickname(data.get("nickname"))
    if nick_err:
        return _err("banned_word", nick_err)
    hit = check_filter(title) or check_filter(body) or check_filter(price_text) or check_filter(morph_summary)
    if hit:
        return _err("banned_word", "금지어/도배 문구가 포함되어 있어요 (%s) — 업체 도배·욕설·스팸은 올릴 수 없어요" % hit)

    try:
        images = decode_images(data.get("imageBase64") if data.get("imageBase64") is not None else data.get("images"))
    except ValueError as exc:
        return _err("bad_image", str(exc))

    now = _now_ms()
    try:
        conn, is_pg = get_db()
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    try:
        # 30초 쿨다운 (같은 기기)
        last = _one(conn, is_pg, "SELECT MAX(created_at) AS m FROM community_posts WHERE device_id = ?", (device_id,))
        last_ms = int((last or {}).get("m") or 0)
        if last_ms and now - last_ms < POST_COOLDOWN_MS:
            wait = max(1, int((POST_COOLDOWN_MS - (now - last_ms)) / 1000) + 1)
            resp = jsonify(
                ok=False, error="cooldown",
                message="너무 빠르게 연달아 글을 쓰고 있어요. %d초 뒤에 다시 시도해 주세요" % wait,
            )
            resp.status_code = 429
            return resp
        # 같은 글 도배 차단 (10분 내 동일 제목+본문)
        dup = _one(
            conn, is_pg,
            "SELECT id FROM community_posts WHERE device_id = ? AND title = ? AND body = ? AND created_at >= ?",
            (device_id, title, body, now - DUPLICATE_WINDOW_MS),
        )
        if dup:
            return _err("duplicate_post", "같은 글을 방금 올렸어요 — 중복 도배는 올릴 수 없어요", 409)
        # 개인 분양 1일 1건 (KST 당일)
        if board == "sale":
            day_start = kst_day_start_ms(now)
            cnt = _one(
                conn, is_pg,
                "SELECT COUNT(*) AS c FROM community_posts WHERE board = 'sale' AND device_id = ? AND created_at >= ?",
                (device_id, day_start),
            )
            if int((cnt or {}).get("c") or 0) >= 1:
                resp = jsonify(
                    ok=False, error="sale_daily_limit",
                    message="개인 분양은 하루 1건만 올릴 수 있어요 — 내일 다시 올려 주세요",
                )
                resp.status_code = 429
                return resp
        pid = "p-" + uuid.uuid4().hex[:16]
        _exec(
            conn, is_pg,
            "INSERT INTO community_posts (id, board, title, body, nickname, pin_hash, device_id, contact_url, price_text, morph_summary, author_key, hidden, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (pid, board, title, body, nickname, pin_hash(pin), device_id, contact_url, price_text, morph_summary, author_key(device_id), now, now),
        )
        for i, (mime, b64, nbytes) in enumerate(images):
            _exec(
                conn, is_pg,
                "INSERT INTO community_post_images (post_id, idx, mime, data, bytes) VALUES (?, ?, ?, ?, ?)",
                (pid, i, mime, b64, nbytes),
            )
        row = _one(conn, is_pg, POST_SELECT + " WHERE p.id = ?", (pid,))
    except Exception as exc:
        app_log("create 실패: %s" % exc.__class__.__name__)
        return jsonify(ok=False, error="storage_unavailable"), 503
    finally:
        close_db(conn, is_pg)

    return jsonify(ok=True, post=_post_dict(row, device_id)), 201


@community_bp.delete("/posts/<post_id>")
def community_delete_post(post_id):
    data = request.get_json(silent=True) or {}
    pin = str(data.get("pin") or "").strip()
    device_id = str(data.get("deviceId") or "").strip()
    if not is_valid_pin(pin):
        return _err("pin_required", "삭제용 4자리 PIN을 넣어 주세요")
    try:
        conn, is_pg = get_db()
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    try:
        row = _one(conn, is_pg, "SELECT id, pin_hash, device_id FROM community_posts WHERE id = ?", (post_id,))
        if not row:
            return jsonify(ok=False, error="not_found"), 404
        if row["pin_hash"] != pin_hash(pin):
            return _err("pin_mismatch", "PIN이 맞지 않아요", 403)
        if device_id and row["device_id"] != device_id:
            # PIN 을 맞혔으면 기기가 달라도 삭제 허용(기기 변경 대비). deviceId 는 참고용.
            pass
        _exec(conn, is_pg, "DELETE FROM community_post_images WHERE post_id = ?", (post_id,))
        _exec(conn, is_pg, "DELETE FROM community_comments WHERE post_id = ?", (post_id,))
        _exec(conn, is_pg, "DELETE FROM community_posts WHERE id = ?", (post_id,))
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    finally:
        close_db(conn, is_pg)
    return jsonify(ok=True, deleted=post_id)


@community_bp.post("/posts/<post_id>/comments")
def community_create_comment(post_id):
    data = request.get_json(silent=True) or {}
    body = str(data.get("body") or "").strip()
    pin = data.get("pin")
    pin = str(pin).strip() if pin is not None else ""
    device_id = str(data.get("deviceId") or "").strip()
    if not is_valid_device_id(device_id):
        return _err("bad_device_id", "기기 식별자가 올바르지 않아요")
    if not is_valid_pin(pin):
        return _err("pin_required", "삭제용 4자리 PIN(숫자)을 넣어 주세요")
    if not body:
        return _err("body_required", "댓글 내용을 넣어 주세요")
    if len(body) > 500:
        return _err("body_too_long", "댓글은 500자까지 쓸 수 있어요")
    nickname, nick_err = clean_nickname(data.get("nickname"))
    if nick_err:
        return _err("banned_word", nick_err)
    hit = check_filter(body)
    if hit:
        return _err("banned_word", "금지어/도배 문구가 포함되어 있어요 (%s)" % hit)

    now = _now_ms()
    try:
        conn, is_pg = get_db()
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    try:
        post = _one(conn, is_pg, "SELECT id FROM community_posts WHERE id = ? AND hidden = 0", (post_id,))
        if not post:
            return jsonify(ok=False, error="not_found"), 404
        last = _one(conn, is_pg, "SELECT MAX(created_at) AS m FROM community_comments WHERE device_id = ?", (device_id,))
        last_ms = int((last or {}).get("m") or 0)
        if last_ms and now - last_ms < COMMENT_COOLDOWN_MS:
            resp = jsonify(ok=False, error="cooldown", message="댓글을 너무 빠르게 달고 있어요 — 잠시 뒤에 다시 시도해 주세요")
            resp.status_code = 429
            return resp
        cid = "c-" + uuid.uuid4().hex[:16]
        _exec(
            conn, is_pg,
            "INSERT INTO community_comments (id, post_id, nickname, body, pin_hash, device_id, author_key, hidden, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)",
            (cid, post_id, nickname, body, pin_hash(pin), device_id, author_key(device_id), now),
        )
        row = _one(conn, is_pg, "SELECT * FROM community_comments WHERE id = ?", (cid,))
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    finally:
        close_db(conn, is_pg)
    return jsonify(ok=True, comment=_comment_dict(row, device_id)), 201


@community_bp.delete("/comments/<comment_id>")
def community_delete_comment(comment_id):
    data = request.get_json(silent=True) or {}
    pin = str(data.get("pin") or "").strip()
    if not is_valid_pin(pin):
        return _err("pin_required", "삭제용 4자리 PIN을 넣어 주세요")
    try:
        conn, is_pg = get_db()
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    try:
        row = _one(conn, is_pg, "SELECT id, pin_hash FROM community_comments WHERE id = ?", (comment_id,))
        if not row:
            return jsonify(ok=False, error="not_found"), 404
        if row["pin_hash"] != pin_hash(pin):
            return _err("pin_mismatch", "PIN이 맞지 않아요", 403)
        _exec(conn, is_pg, "DELETE FROM community_comments WHERE id = ?", (comment_id,))
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    finally:
        close_db(conn, is_pg)
    return jsonify(ok=True, deleted=comment_id)


@community_bp.post("/reports")
def community_report():
    data = request.get_json(silent=True) or {}
    target_type = str(data.get("targetType") or "").strip()
    target_id = str(data.get("targetId") or "").strip()
    device_id = str(data.get("deviceId") or "").strip()
    reason = str(data.get("reason") or "").strip()[:100] or "기타"
    if target_type not in ("post", "comment"):
        return _err("bad_target_type", "신고 대상이 올바르지 않아요")
    if not target_id:
        return _err("bad_target", "신고 대상을 찾을 수 없어요")
    if not is_valid_device_id(device_id):
        return _err("bad_device_id", "기기 식별자가 올바르지 않아요")

    now = _now_ms()
    try:
        conn, is_pg = get_db()
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    try:
        table = "community_posts" if target_type == "post" else "community_comments"
        # target_id 는 whitelist 된 테이블에서만 조회한다(테이블명은 위 두 값 중 하나로만 결정).
        target = _one(conn, is_pg, "SELECT id, hidden FROM " + table + " WHERE id = ?", (target_id,))
        if not target:
            return jsonify(ok=False, error="not_found"), 404
        _exec(
            conn, is_pg,
            "INSERT INTO community_reports (id, target_type, target_id, device_id, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (target_type, target_id, device_id) DO NOTHING",
            ("r-" + uuid.uuid4().hex[:16], target_type, target_id, device_id, reason, now),
        )
        cnt = _one(
            conn, is_pg,
            "SELECT COUNT(DISTINCT device_id) AS c FROM community_reports WHERE target_type = ? AND target_id = ?",
            (target_type, target_id),
        )
        report_count = int((cnt or {}).get("c") or 0)
        auto_hidden = False
        if report_count >= MAX_REPORTS_BEFORE_HIDE and not int(target.get("hidden") or 0):
            if target_type == "post":
                _exec(conn, is_pg, "UPDATE community_posts SET hidden = 1, updated_at = ? WHERE id = ?", (now, target_id))
            else:
                _exec(conn, is_pg, "UPDATE community_comments SET hidden = 1 WHERE id = ?", (target_id,))
            auto_hidden = True
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    finally:
        close_db(conn, is_pg)
    return jsonify(
        ok=True,
        targetType=target_type,
        targetId=target_id,
        reportCount=report_count,
        autoHidden=auto_hidden,
        hidden=auto_hidden or bool(int(target.get("hidden") or 0)),
    )


@community_bp.post("/blocks")
def community_block():
    data = request.get_json(silent=True) or {}
    blocker = str(data.get("blockerDeviceId") or "").strip()
    # 앱은 공개용 authorKey 를 보낸다. (예전 호환: blockedDeviceId 로 기기 UUID 가 오면 해시로 바꿔 저장)
    blocked_key = str(data.get("blockedAuthorKey") or "").strip()
    if not blocked_key and data.get("blockedDeviceId"):
        blocked_key = author_key(str(data.get("blockedDeviceId")).strip())
    if not is_valid_device_id(blocker) or not blocked_key:
        return _err("bad_device_id", "차단 정보가 올바르지 않아요")
    if blocked_key == author_key(blocker):
        return _err("bad_device_id", "자기 자신은 차단할 수 없어요")
    try:
        conn, is_pg = get_db()
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    try:
        _exec(
            conn, is_pg,
            "INSERT INTO community_blocks (blocker_device_id, blocked_author_key, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT (blocker_device_id, blocked_author_key) DO NOTHING",
            (blocker, blocked_key, _now_ms()),
        )
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    finally:
        close_db(conn, is_pg)
    return jsonify(ok=True, blockedAuthorKey=blocked_key)


# ---------------------------------------------------------------------------------------------
# 공용 헬퍼
# ---------------------------------------------------------------------------------------------

def _err(code, message, status=400):
    return jsonify(ok=False, error=code, message=message), status


def _clamp_int(raw, default, lo, hi):
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def app_log(msg):
    try:
        import logging
        logging.getLogger("gecko-community").warning(msg)
    except Exception:
        pass

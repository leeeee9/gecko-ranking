"""
크레 모프 판독기 v2.2.5 — 개인 브리더 커뮤니티 API (Render + Neon PostgreSQL / 로컬 SQLite)

v2.2.5 변경점
------------
- CP-05: 같은 IP 에서 15분 안에 PIN 을 10회 틀리면(게시글 scope 무관) 423 pin_locked (인메모리)
- CP-09/#8: 새 글 제목(전 게시판)·본문(거래 게시판)에 타종 이름이 있으면 400 other_species (기존 글은 미변경)
- 삭제/거래상태/댓글삭제/제안목록은 서버 PBKDF2 PIN 검증(403/423) 유지

- 로그인 없음(장벽 0): 기기 UUID(deviceId) + 글/댓글마다 4자리 PIN(PBKDF2 해시 저장)으로 삭제·관리 보호.
- 기존 랭킹 API(/api/health, /api/load, /api/rankings, /api/score)와 같은 서버·같은 DB(DATABASE_URL)를 쓰되
  테이블/경로/함수는 완전히 분리되어 있어 랭킹 기능은 그대로 유지된다.

v2.2.1 변경점
-------------
1) 좋아요(하트) + 인기순 정렬: posts.like_count 반정규화 + post_likes(UNIQUE post_id, device_uuid)
   POST /posts/<id>/like (토글) · GET /posts?sort=latest|popular (인기 = 최근 14일 · 동점 최신순)
2) 게시판 4개 재편: sale(분양) → supplies(용품) → qna(Q&A) → showcase(자랑/일지)
   구 코드 morph_q / care_qna 는 DB 에 보존 + 읽기 시 qna 로 통합 매핑 · 구 클라이언트 쓰기도 허용
3) 분양·용품 필수값: 사진 · 지역(region) · 연락 방법(contact_info) · 용품은 숫자 가격(price_krw, 무료=0) · 상태(item_condition)
4) 당근식 가격 제안하기: price_offers(UNIQUE post_id, offerer_uuid) · 70% 하한 · 작성자 PIN 통과 시에만 목록
5) 보안: PIN PBKDF2 저장 · 게시글+IP 5회 실패 시 15분 잠금 + 300ms 지연 · 좋아요 IP+UUID 분당 30회 제한

v2.2.1-hardened 변경점 (0원 백엔드 보강 · API 응답 스펙은 v2.2.1 과 하위 호환)
--------------------------------------------------------------------
1) 전역 Rate Limit 확장(인메모리 슬라이딩 윈도우 · 자동 cleanup · 초과 시 429 + Retry-After)
   - 글쓰기 POST /posts              : IP당·기기당 분당 5건 · 시간당 20건
   - 댓글   POST /posts/<id>/comments: IP당·기기당 분당 10건
   - 제안   POST /posts/<id>/offers  : IP당·기기당 분당 5건 (+ 기존 IP 시간당 30건)
   - 신고   POST /reports            : IP당·기기당 분당 5건
   - 좋아요 POST /posts/<id>/like    : 기존 IP+UUID 분당 30회 유지 + Retry-After 헤더
2) GET /health 에 신고·자동숨김 집계 숫자 추가(민감 정보 없음 · DB 조회 실패해도 200 유지)
   - auto_hidden_count_24h : 최근 24시간 안에 신고 3건으로 자동 숨김된 글 수
   - pending_reports_count : 아직 숨김 전인 글/댓글에 쌓여 있는 신고 건수(행 수)
   - pending_report_targets: 위 신고가 걸린 대상(글/댓글) 수 · stats_ok · stats_cached_at
   - 집계는 COMMUNITY_HEALTH_STATS_TTL(기본 1800초) 동안 캐시 — 10분 keep-alive 가 무료 Neon DB 를 깨우지 않게.

엔드포인트
----------
GET    /api/community/health                         콜드스타트 워밍업
GET    /api/community/posts?board=all|sale|supplies|qna|showcase&sort=latest|popular&deviceId=...&limit=20&offset=0
GET    /api/community/posts/<id>?deviceId=...        상세 + 댓글
GET    /api/community/posts/<id>/image/<idx>         첨부 사진(JPEG) 바이너리
POST   /api/community/posts                          글쓰기 (개인 분양 sale 1일 1건 · 금지어 · 30초 쿨다운)
DELETE /api/community/posts/<id>                     {pin} 검증 후 삭제
POST   /api/community/posts/<id>/like                {deviceId} 좋아요 토글 → {liked, like_count}
POST   /api/community/posts/<id>/status              {pin, tradeStatus} 거래 상태 변경(작성자 PIN)
POST   /api/community/posts/<id>/offers              {deviceId, offerPriceKrw, memo, contactInfo} 가격 제안
POST   /api/community/posts/<id>/offers/list         {pin} 작성자 PIN 통과 시 제안 목록
POST   /api/community/posts/<id>/comments            댓글
DELETE /api/community/comments/<id>                  {pin} 검증 후 삭제
POST   /api/community/reports                        신고 (서로 다른 deviceId 3건 누적 시 자동 hidden)
POST   /api/community/blocks                         작성자 차단 {blockerDeviceId, blockedAuthorKey}

테이블: community_posts · community_post_images · community_comments · community_reports · community_blocks ·
        community_meta · post_likes · price_offers · community_pin_attempts
"""
import base64
import hashlib
import hmac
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

# v2.2.1 확정 게시판 순서: ① 분양 → ② 용품 → ③ Q&A → ④ 자랑/일지
BOARDS = ("sale", "supplies", "qna", "showcase")
# 구 v2.2.0 코드 보존 + 읽기/쓰기 통합 매핑(DB 에는 옛 값이 남아 있을 수 있다)
LEGACY_BOARD_MAP = {"morph_q": "qna", "care_qna": "qna"}
QNA_GROUP = ("qna", "morph_q", "care_qna")
TRADE_BOARDS = ("sale", "supplies")
ITEM_CONDITIONS = ("new", "used")
TRADE_STATUSES = ("open", "reserved", "done")
# v2.2.3 — 분양(sale) 글 법령 확인 상태 (optional 필드 · old client 가 안 보내도 통과)
LEGAL_STATUSES = ("none", "cites", "whitelist", "checking")

DEFAULT_NICKNAME = "익명 브리더"
MAX_NICKNAME = 16
MAX_TITLE = 80
MAX_BODY = 2000
MAX_PRICE = 30
MAX_MORPH_SUMMARY = 200
MAX_CONTACT_URL = 300
MAX_REGION = 30
MAX_CONTACT_INFO = 200
MAX_OFFER_MEMO = 200
MAX_IMEAGE_BYTES = 300 * 1024
MAX_IMAGES = 2
MAX_REPORTS_BEFORE_HIDE = 3
POST_COOLDOWN_MS = 30 * 1000
COMMENT_COOLDOWN_MS = 10 * 1000
DUPLICATE_WINDOW_MS = 10 * 60 * 1000
DEFAULT_LIMIT = 20
MAX_LIMIT = 50

MAX_PRICE_KRW = 100_000_000
OFFER_MIN_RATIO = 0.7
OFFER_DAILY_LIMIT = 10            # 제안자(기기)당 24시간 신규 제안 최대 10건
OFFER_IP_HOURLY_LIMIT = 30        # 같은 IP 시간당 제안 요청 최대 30회
LIKE_RATE_LIMIT = 30              # IP+UUID 좋아요 분당 30회
LIKE_RATE_WINDOW_MS = 60 * 1000
POPULAR_WINDOW_MS = 14 * 24 * 60 * 60 * 1000   # 인기순 = 최근 14일 글 대상

# PIN 브루트포스 방어
PIN_HASH_PREFIX = "pbkdf2_sha256"
PIN_HASH_ITERATIONS = 120_000
PIN_MAX_FAILS = 5
PIN_LOCK_MS = 15 * 60 * 1000
PIN_FAIL_DELAY_S = 0.3
# v2.2.5 (CP-05) — 게시글마다 scope 가 달라도 같은 IP 에서 15분 안에 PIN 을 계속 틀리면 막는다.
PIN_IP_MAX_FAILS = 10
PIN_IP_WINDOW_MS = 15 * 60 * 1000

# v2.2.5 (CP-09/#8) — 밀웜마켓은 크레스티드 게코 전용 클린존. 새 글에 타종 이름이 제목/본문(거래 게시판)에 있으면 막는다.
# 기존 글·실사용자 글은 건드리지 않는다(데이터 삭제·숨김 보류).
OTHER_SPECIES_WORDS = (
    "베일드카멜레온", "베일드 카멜레온", "카멜레온", "레오파드게코", "레오파드 게코", "레오파드게코", "팻테일", "가고일게코", "가고일 게코",
    "비어디드", "볼파이톤", "콘스네이크", "옥수수뱀", "밀크스네이크", "킹스네이크", "아놀", "이구아나", "바실리스크",
)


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

# 인메모리 rate limiter (프로세스별 · 서버 재시작 시 초기화 — 짧은 창 도배 방어용)
# gunicorn 워커가 2개라 실제 한도는 워커별 적용(최대 2배) — 짧은 창 도배 방어가 목적이다.
_rl_lock = threading.Lock()
_rl_events = {}      # key -> [이벤트 시각 ms, ...]
_rl_windows = {}     # key -> 창 길이 ms (만료 정리 기준)
_rl_last_cleanup = [0]

VERSION = "2.2.5"

# v2.2.1-hardened 전역 rate limit 상수
RATE_MINUTE_MS = 60 * 1000
RATE_HOUR_MS = 60 * 60 * 1000
POST_RATE_PER_MINUTE = 5         # 글쓰기: IP당 · 기기당 분당 5건
POST_RATE_PER_HOUR = 20          # 글쓰기: IP당 · 기기당 시간당 20건
COMMENT_RATE_PER_MINUTE = 10     # 댓글: IP당 · 기기당 분당 10건
OFFER_RATE_PER_MINUTE = 5        # 가격 제안: IP당 · 기기당 분당 5건
REPORT_RATE_PER_MINUTE = 5       # 신고: IP당 · 기기당 분당 5건
_RL_CLEANUP_INTERVAL_MS = 30 * 1000
_RL_MAX_KEYS = 5000

# health 집계 캐시 — keep-alive(10분)가 매번 DB 를 깨우지 않도록 기본 30분 캐시
HEALTH_STATS_TTL_S = float(os.environ.get("COMMUNITY_HEALTH_STATS_TTL", "1800"))
_health_stats_lock = threading.Lock()
_health_stats_cache = {"at": 0.0, "data": None}

# v2.2.5 (CP-05) — IP 별 PIN 실패 타임스탬프(인메모리 · 워커별). scope 를 바꿔 가며 시도하는 브루트포스를 막는다.
_pin_ip_lock = threading.Lock()
_pin_ip_fails = {}   # ip -> [실패 시각 ms, ...]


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


# community_posts 신규 컬럼(v2.2.1) — 전부 NULL 허용(like_count/accept_offers 만 NOT NULL DEFAULT 0)
NEW_POST_COLUMNS = (
    ("like_count", "INTEGER NOT NULL DEFAULT 0"),
    ("region", "TEXT"),
    ("contact_info", "TEXT"),
    ("price_krw", "INTEGER"),
    ("item_condition", "TEXT"),
    ("accept_offers", "INTEGER NOT NULL DEFAULT 0"),
    ("trade_status", "TEXT"),
    # v2.2.3 — nullable(필수 아님) · old DB 에도 ALTER TABLE ADD COLUMN 으로 안전하게 추가
    ("legal_status", "TEXT"),
)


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
            updated_at BIGINT NOT NULL,
            like_count INTEGER NOT NULL DEFAULT 0,
            region TEXT,
            contact_info TEXT,
            price_krw INTEGER,
            item_condition TEXT,
            accept_offers INTEGER NOT NULL DEFAULT 0,
            trade_status TEXT,
            legal_status TEXT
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
        # v2.2.1 — 좋아요 (1인 1개 · UNIQUE)
        """CREATE TABLE IF NOT EXISTS post_likes (
            post_id TEXT NOT NULL,
            device_uuid TEXT NOT NULL,
            created_at BIGINT NOT NULL,
            UNIQUE (post_id, device_uuid)
        )""",
        # v2.2.1 — 가격 제안 (1인 1건 · 수정만 허용)
        """CREATE TABLE IF NOT EXISTS price_offers (
            id TEXT PRIMARY KEY,
            post_id TEXT NOT NULL,
            offerer_uuid TEXT NOT NULL,
            offer_price_krw INTEGER NOT NULL,
            memo TEXT NOT NULL DEFAULT '',
            contact_info TEXT NOT NULL DEFAULT '',
            created_at BIGINT NOT NULL,
            updated_at BIGINT NOT NULL,
            UNIQUE (post_id, offerer_uuid)
        )""",
        # v2.2.1 — PIN 실패 잠금 (게시글 scope + IP)
        """CREATE TABLE IF NOT EXISTS community_pin_attempts (
            scope TEXT NOT NULL,
            ip TEXT NOT NULL,
            fail_count INTEGER NOT NULL DEFAULT 0,
            locked_until BIGINT NOT NULL DEFAULT 0,
            updated_at BIGINT NOT NULL,
            PRIMARY KEY (scope, ip)
        )""",
    ]


def _ensure_columns(conn, is_pg):
    """기존 v2.2.0 DB(community_posts)에 v2.2.1 신규 컬럼을 안전하게 추가한다."""
    if is_pg:
        with conn.cursor() as cur:
            for col, ddl in NEW_POST_COLUMNS:
                cur.execute("ALTER TABLE community_posts ADD COLUMN IF NOT EXISTS " + col + " " + ddl)
        return
    cur = conn.execute("PRAGMA table_info(community_posts)")
    have = {row[1] for row in cur.fetchall()}
    changed = False
    for col, ddl in NEW_POST_COLUMNS:
        if col not in have:
            conn.execute("ALTER TABLE community_posts ADD COLUMN " + col + " " + ddl)
            changed = True
    if changed:
        conn.commit()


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
        _ensure_columns(conn, is_pg)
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


def client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        first = fwd.split(",")[0].strip()
        if first:
            return first[:64]
    return str(request.remote_addr or "0.0.0.0")[:64]


def _legacy_pin_hash(pin):
    return hashlib.sha256(("gecko-community-v1:" + str(pin)).encode("utf-8")).hexdigest()


def pin_hash(pin):
    """v2.2.1 — PBKDF2-HMAC-SHA256(per-pin salt · 120,000회). 저장 형식: pbkdf2_sha256$iters$salt$hash"""
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", str(pin).encode("utf-8"), salt, PIN_HASH_ITERATIONS).hex()
    return "%s$%d$%s$%s" % (PIN_HASH_PREFIX, PIN_HASH_ITERATIONS, salt.hex(), dk)


def verify_pin(pin, stored):
    """새 PBKDF2 형식과 옛 v2.2.0 sha256 형식 모두 검증한다."""
    stored = str(stored or "")
    if not stored:
        return False
    if stored.startswith(PIN_HASH_PREFIX + "$"):
        parts = stored.split("$")
        if len(parts) != 4:
            return False
        try:
            iters = int(parts[1])
            salt = bytes.fromhex(parts[2])
        except Exception:
            return False
        if iters <= 0 or iters > 2_000_000:
            return False
        got = hashlib.pbkdf2_hmac("sha256", str(pin).encode("utf-8"), salt, iters).hex()
        return hmac.compare_digest(got, parts[3])
    return hmac.compare_digest(stored, _legacy_pin_hash(pin))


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


def normalize_board(raw):
    """게시판 코드 정규화 — 구 v2.2.0 코드(morph_q·care_qna)는 qna 로 통합. 알 수 없으면 None."""
    b = str(raw or "").strip()
    if b in LEGACY_BOARD_MAP:
        return LEGACY_BOARD_MAP[b]
    if b in BOARDS:
        return b
    return None


def parse_price_krw(raw):
    """숫자 가격 파싱 — None/빈칸 → None · 그 외 정수(int 또는 '12,000' 문자열). 실패 시 ValueError."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("가격 형식이 올바르지 않아요")
    if isinstance(raw, (int, float)):
        v = int(raw)
    else:
        s = str(raw).strip().replace(",", "").replace("원", "").replace(" ", "")
        if s == "":
            return None
        if not re.fullmatch(r"-?\d+", s):
            raise ValueError("가격은 숫자로 넣어 주세요")
        v = int(s)
    if v < 0 or v > MAX_PRICE_KRW:
        raise ValueError("가격은 0 ~ %s원 사이의 숫자로 넣어 주세요" % format(MAX_PRICE_KRW, ","))
    return v


def min_offer_krw(price_krw):
    """가격 제안 하한 = 판매가의 70% (반올림). price_krw 가 0/None 이면 None."""
    try:
        p = int(price_krw)
    except (TypeError, ValueError):
        return None
    if p <= 0:
        return None
    return (p * 70 + 50) // 100


def decode_images(payload):
    """imageBase64(문자열/목록) → [(mime, base64_text, byte_len), ...]. 실패 시 ValueError(사람이 읽는 메시지)."""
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


# ---- rate limit (인메모리 슬라이딩 윈도우 + 자동 cleanup) ----

def _rl_cleanup_locked(now):
    """가장 최근 이벤트도 창을 벗어난 키를 지운다(30초마다 또는 키 수가 상한을 넘으면 실행)."""
    if now - _rl_last_cleanup[0] < _RL_CLEANUP_INTERVAL_MS and len(_rl_events) <= _RL_MAX_KEYS:
        return
    for k in list(_rl_events.keys()):
        arr = _rl_events.get(k) or []
        window = _rl_windows.get(k, 0)
        if not arr or now - arr[-1] >= window:
            _rl_events.pop(k, None)
            _rl_windows.pop(k, None)
    _rl_last_cleanup[0] = now
    # 하드 상한 — 정리 후에도 넘치면 가장 오래된 키부터 버린다(메모리 누수 방지).
    if len(_rl_events) > _RL_MAX_KEYS:
        order = sorted(_rl_events.keys(), key=lambda k: _rl_events[k][-1] if _rl_events[k] else 0)
        for k in order[: len(_rl_events) - _RL_MAX_KEYS]:
            _rl_events.pop(k, None)
            _rl_windows.pop(k, None)


def rate_limit_consume(checks):
    """checks=[(key, limit, window_ms), ...] 슬라이딩 윈도우 검사.
    - 하나라도 한도를 넘으면 아무것도 기록하지 않고 (False, retry_after_sec) — Retry-After 용 남은 초.
    - 모두 여유가 있으면 전부 기록하고 (True, 0)."""
    now = _now_ms()
    with _rl_lock:
        _rl_cleanup_locked(now)
        retry_sec = 0
        for key, limit, window_ms in checks:
            arr = [t for t in _rl_events.get(key, ()) if now - t < window_ms]
            if arr:
                _rl_events[key] = arr
                _rl_windows[key] = window_ms
            else:
                _rl_events.pop(key, None)
                _rl_windows.pop(key, None)
            if len(arr) >= limit:
                oldest = arr[0] if arr else now
                wait_ms = max(1, window_ms - (now - oldest))
                retry_sec = max(retry_sec, (wait_ms + 999) // 1000)
        if retry_sec > 0:
            return False, retry_sec
        for key, _limit, window_ms in checks:
            _rl_events.setdefault(key, []).append(now)
            _rl_windows[key] = window_ms
        return True, 0


def rate_limit_take(key, limit, window_ms):
    """key 로 window 안에 limit 회를 넘으면 False. 아니면 기록하고 True. (기존 호출부 호환)"""
    ok, _retry = rate_limit_consume([(key, limit, window_ms)])
    return ok


def _rate_limited(retry_after_sec, message):
    """429 + Retry-After(초) 공통 응답 — 기존 rate_limited JSON 스펙에 retryAfterSec 만 더한다."""
    retry_after_sec = max(1, int(retry_after_sec))
    resp = jsonify(ok=False, error="rate_limited", message=message, retryAfterSec=retry_after_sec)
    resp.status_code = 429
    resp.headers["Retry-After"] = str(retry_after_sec)
    return resp


# ---- health 집계 (신고 누적 대기 · 자동 숨김 수 — 민감 정보 없이 숫자만) ----

def _query_health_stats():
    """SELECT 만 하는 집계 조회. (auto_hidden_count_24h, pending_reports_count, pending_report_targets)"""
    cutoff = _now_ms() - 24 * 60 * 60 * 1000
    conn, is_pg = get_db()
    try:
        hidden = _one(
            conn, is_pg,
            "SELECT COUNT(*) AS c FROM community_posts WHERE hidden = 1 AND updated_at >= ?",
            (cutoff,),
        )
        pending = _one(
            conn, is_pg,
            "SELECT COUNT(*) AS c, COUNT(DISTINCT r.target_type || ':' || r.target_id) AS t "
            "FROM community_reports r "
            "WHERE (r.target_type = 'post' AND EXISTS (SELECT 1 FROM community_posts p WHERE p.id = r.target_id AND p.hidden = 0)) "
            "OR (r.target_type = 'comment' AND EXISTS (SELECT 1 FROM community_comments c WHERE c.id = r.target_id AND c.hidden = 0))",
            (),
        )
    finally:
        close_db(conn, is_pg)
    return {
        "auto_hidden_count_24h": int((hidden or {}).get("c") or 0),
        "pending_reports_count": int((pending or {}).get("c") or 0),
        "pending_report_targets": int((pending or {}).get("t") or 0),
    }


def _get_health_stats():
    """TTL 캐시 — 실패해도 예외를 올리지 않는다(health 가 500이 되지 않게)."""
    now_s = time.time()
    with _health_stats_lock:
        cached = _health_stats_cache.get("data")
        at = _health_stats_cache.get("at", 0.0)
        fresh = cached is not None and (now_s - at) < HEALTH_STATS_TTL_S
    if fresh:
        return dict(cached, stats_ok=True, stats_cached_at=_iso(int(at * 1000)))
    try:
        data = _query_health_stats()
    except Exception as exc:
        app_log("health stats 실패: %s" % exc.__class__.__name__)
        with _health_stats_lock:
            stale = _health_stats_cache.get("data")
            at = _health_stats_cache.get("at", 0.0)
        if stale is not None:
            return dict(stale, stats_ok=False, stats_cached_at=_iso(int(at * 1000)))
        return {
            "auto_hidden_count_24h": None,
            "pending_reports_count": None,
            "pending_report_targets": None,
            "stats_ok": False,
            "stats_cached_at": None,
        }
    with _health_stats_lock:
        _health_stats_cache["at"] = now_s
        _health_stats_cache["data"] = data
    return dict(data, stats_ok=True, stats_cached_at=_iso(int(now_s * 1000)))


# ---- PIN 잠금 ----

def _pin_lock_state(conn, is_pg, scope, ip):
    row = _one(
        conn, is_pg,
        "SELECT fail_count, locked_until FROM community_pin_attempts WHERE scope = ? AND ip = ?",
        (scope, ip),
    )
    now = _now_ms()
    if row and int(row.get("locked_until") or 0) > now:
        return int(row["locked_until"]) - now, int(row.get("fail_count") or 0)
    return 0, int((row or {}).get("fail_count") or 0)


def _pin_record_failure(conn, is_pg, scope, ip):
    now = _now_ms()
    remain_ms, fails = _pin_lock_state(conn, is_pg, scope, ip)
    fails += 1
    locked_until = 0
    if fails >= PIN_MAX_FAILS:
        locked_until = now + PIN_LOCK_MS
    _exec(
        conn, is_pg,
        "INSERT INTO community_pin_attempts (scope, ip, fail_count, locked_until, updated_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (scope, ip) DO UPDATE SET fail_count = excluded.fail_count, "
        "locked_until = excluded.locked_until, updated_at = excluded.updated_at",
        (scope, ip, fails, locked_until, now),
    )
    return fails, locked_until


def _pin_reset(conn, is_pg, scope, ip):
    _exec(conn, is_pg, "DELETE FROM community_pin_attempts WHERE scope = ? AND ip = ?", (scope, ip))


def _ip_pin_fail_count(ip, now=None):
    """최근 PIN_IP_WINDOW_MS 안의 이 IP 전체 PIN 실패 횟수(scope 무관)."""
    now = _now_ms() if now is None else now
    with _pin_ip_lock:
        arr = [t for t in _pin_ip_fails.get(ip, ()) if now - t < PIN_IP_WINDOW_MS]
        if arr:
            _pin_ip_fails[ip] = arr
        else:
            _pin_ip_fails.pop(ip, None)
        return len(arr)


def _ip_pin_fail_record(ip):
    now = _now_ms()
    with _pin_ip_lock:
        arr = [t for t in _pin_ip_fails.get(ip, ()) if now - t < PIN_IP_WINDOW_MS]
        arr.append(now)
        _pin_ip_fails[ip] = arr
        # 메모리 누수 방지 — 너무 커지면 오래된 IP 부터 정리
        if len(_pin_ip_fails) > 5000:
            for k in list(_pin_ip_fails.keys())[: len(_pin_ip_fails) - 4000]:
                _pin_ip_fails.pop(k, None)
        return len(arr)


def check_pin_guarded(conn, is_pg, scope, pin, stored_hash, ip):
    """PIN 검증 + 게시글+IP 5회 실패 시 15분 잠금 + 실패 시 300ms 지연.
    v2.2.5 (CP-05) — 게시글마다 scope 가 달라도 같은 IP 에서 15분 안에 10회 실패하면 막는다.
    (ok, response_or_None) — ok=False 면 response 를 그대로 돌려주면 된다."""
    if _ip_pin_fail_count(ip) >= PIN_IP_MAX_FAILS:
        resp = jsonify(
            ok=False, error="pin_locked",
            message="PIN을 여러 번 잘못 입력해 15분 동안 잠겼어요 — 약 15분 뒤에 다시 시도해 주세요",
            retryAfterSec=PIN_IP_WINDOW_MS // 1000,
        )
        resp.status_code = 423
        return False, resp
    remain_ms, _fails = _pin_lock_state(conn, is_pg, scope, ip)
    if remain_ms > 0:
        mins = max(1, (remain_ms + 59_999) // 60_000)
        resp = jsonify(
            ok=False, error="pin_locked",
            message="PIN을 5회 잘못 입력해 15분 동안 잠겼어요 — 약 %d분 뒤에 다시 시도해 주세요" % mins,
            retryAfterSec=int(remain_ms / 1000),
        )
        resp.status_code = 423
        return False, resp
    if verify_pin(pin, stored_hash):
        _pin_reset(conn, is_pg, scope, ip)
        return True, None
    fails, locked_until = _pin_record_failure(conn, is_pg, scope, ip)
    ip_fails = _ip_pin_fail_record(ip)
    time.sleep(PIN_FAIL_DELAY_S)  # 실패 시 300ms 지연 — 브루트포스 속도 제한
    if locked_until > 0 or ip_fails >= PIN_IP_MAX_FAILS:
        resp = jsonify(
            ok=False, error="pin_locked",
            message="PIN을 5회 잘못 입력해 15분 동안 잠겼어요 — 15분 뒤에 다시 시도해 주세요",
            retryAfterSec=PIN_LOCK_MS // 1000,
        )
        resp.status_code = 423
        return False, resp
    resp = jsonify(
        ok=False, error="pin_mismatch",
        message="PIN이 맞지 않아요 (5회 실패 시 15분 잠금)",
        attemptsLeft=max(0, PIN_MAX_FAILS - fails),
    )
    resp.status_code = 403
    return False, resp


# ---------------------------------------------------------------------------------------------
# 시드 글 (idempotent — 고정 id 라 한 번만 들어간다)
# ---------------------------------------------------------------------------------------------

SEED_AUTHOR_FEED = "seed-device-feedingncare"
SEED_AUTHOR_ANON = "seed-device-anonymous"

# (id, board, title, body, nickname, device_id, price_text, morph_summary, minutes_ago)
# 구 morph_q 시드는 DB 에 그대로 보존하고 API 읽기에서 qna 로 통합 매핑한다.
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
        "이 게시판은 개인 브리더 직거래 전용입니다. 실제 분양 글은 [글쓰기]에서 게시판을 [분양]으로 고르고 사진·지역·연락 방법·가격을 적어 올려 주세요. 개인 분양은 하루에 1건만 올릴 수 있고, 업체 도배 글은 신고로 숨김 처리됩니다. 생물택배는 아래 [도도시 접수]·[렌코몬 접수] 버튼으로 바로 이동해 예약하세요.",
        "피딩앤케어", SEED_AUTHOR_FEED, "예시", "", 30,
    ),
    (
        "seed-sale-02", "sale",
        "[예시 안내] 거래 전 꼭 확인해 주세요",
        "이 글은 실제 매물이 아닌 이용 안내 예시입니다. 직거래·생물택배 모두 거래 책임은 당사자에게 있으며, 피딩앤케어는 거래에 관여하거나 책임지지 않습니다. 연락은 오픈채팅·인스타·피들 링크를 남겨 주세요.",
        "익명 브리더", SEED_AUTHOR_ANON, "예시", "", 12,
    ),
    (
        "seed-supplies-01", "supplies",
        "[예시 안내] 용품 장터 이용 방법",
        "브리더끼리 쓰는 사육장·램프·바닥재 같은 용품을 사고파는 장터입니다. 업체 도배·경매 글은 금지이며, 사진·지역·가격(무료나눔은 0원)·연락 방법을 꼭 적어 주세요. 미개봉은 [미개봉], 사용한 용품은 [중고] 상태 칩을 골라 주세요.",
        "피딩앤케어", SEED_AUTHOR_FEED, "예시", "", 20,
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
        # v2.2.3 — 시드는 새 DB 최초 1회만 넣는다(seeded_v1 마커).
        # 운영 DB 에서 시드 글을 지워도 Render 재시작·재배포 때 되살아나지 않게.
        if _exec(conn, is_pg, "SELECT value FROM community_meta WHERE key = 'seeded_v1'"):
            return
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

def _post_dict(row, device_id="", liked=False, include_contact=False):
    pid = row["id"]
    image_count = int(row.get("image_count") or 0)
    activity = int(row.get("author_activity") or 0)
    board = normalize_board(row["board"]) or row["board"]
    pk = row.get("price_krw")
    try:
        price_krw = int(pk) if pk is not None else None
    except (TypeError, ValueError):
        price_krw = None
    out = {
        "id": pid,
        "board": board,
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
        # ---- v2.2.1 ----
        "likeCount": int(row.get("like_count") or 0),
        "liked": bool(liked),
        "region": row.get("region") or "",
        # 연락 방법 원문은 상세(GET /posts/<id>)에서만 내려준다 — 목록 응답에는 비워 둔다.
        "contactInfo": (row.get("contact_info") or "") if include_contact else "",
        "priceKrw": price_krw,
        "itemCondition": row.get("item_condition") or "",
        "acceptOffers": bool(int(row.get("accept_offers") or 0)),
        "tradeStatus": row.get("trade_status") or ("open" if board in TRADE_BOARDS else ""),
        "offerCount": int(row.get("offer_count") or 0),
        # v2.2.3 — 분양 글 법령 확인 상태(optional · null → "")
        "legalStatus": row.get("legal_status") or "",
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
        (SELECT COUNT(*) FROM community_post_images i WHERE i.post_id = p.id) AS image_count,
        (SELECT COUNT(*) FROM price_offers o WHERE o.post_id = p.id) AS offer_count
    FROM community_posts p
"""


def _liked_post_ids(conn, is_pg, device_id, post_ids):
    if not device_id or not post_ids:
        return set()
    ph = ",".join(["?"] * len(post_ids))
    rows = _exec(
        conn, is_pg,
        "SELECT post_id FROM post_likes WHERE device_uuid = ? AND post_id IN (" + ph + ")",
        tuple([device_id] + list(post_ids)),
    )
    return {r["post_id"] for r in rows}


# ---------------------------------------------------------------------------------------------
# 라우트
# ---------------------------------------------------------------------------------------------

@community_bp.get("/health")
def community_health():
    stats = _get_health_stats()
    return jsonify(
        ok=True,
        service="gecko-morph-community",
        version=VERSION,
        storage=storage_name(),
        boards=list(BOARDS),
        time=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        # v2.2.1-hardened — 집계 숫자만(기기 UUID·연락처 등 민감 정보 없음)
        auto_hidden_count_24h=stats.get("auto_hidden_count_24h"),
        pending_reports_count=stats.get("pending_reports_count"),
        pending_report_targets=stats.get("pending_report_targets"),
        stats_ok=stats.get("stats_ok"),
        stats_cached_at=stats.get("stats_cached_at"),
    )


@community_bp.get("/posts")
def community_list_posts():
    board = str(request.args.get("board") or "all").strip()
    if board != "all" and normalize_board(board) is None:
        return jsonify(ok=False, error="bad_board"), 400
    sort = str(request.args.get("sort") or "latest").strip() or "latest"
    if sort not in ("latest", "popular"):
        return jsonify(ok=False, error="bad_sort", message="정렬은 latest 또는 popular 만 쓸 수 있어요"), 400
    device_id = str(request.args.get("deviceId") or "").strip()
    limit = _clamp_int(request.args.get("limit"), DEFAULT_LIMIT, 1, MAX_LIMIT)
    offset = _clamp_int(request.args.get("offset"), 0, 0, 100000)
    now = _now_ms()

    try:
        conn, is_pg = get_db()
    except Exception as exc:
        app_log("list get_db 실패: %s" % exc.__class__.__name__)
        return jsonify(ok=False, error="storage_unavailable"), 503
    try:
        where = ["p.hidden = 0"]
        params = []
        if board != "all":
            nb = normalize_board(board)
            if nb == "qna":
                # 구 morph_q · care_qna 글까지 Q&A 로 통합
                where.append("p.board IN ('qna', 'morph_q', 'care_qna')")
            else:
                where.append("p.board = ?")
                params.append(nb)
        if sort == "popular":
            # 인기순: 최근 14일 글만 대상 · 좋아요 많을수록 · 동점 시 최신순
            where.append("p.created_at >= ?")
            params.append(now - POPULAR_WINDOW_MS)
        if device_id:
            where.append("p.author_key NOT IN (SELECT blocked_author_key FROM community_blocks WHERE blocker_device_id = ?)")
            params.append(device_id)
        where_sql = " WHERE " + " AND ".join(where)
        total_row = _one(conn, is_pg, "SELECT COUNT(*) AS c FROM community_posts p" + where_sql, tuple(params))
        order_sql = " ORDER BY p.like_count DESC, p.created_at DESC, p.id DESC" if sort == "popular" else " ORDER BY p.created_at DESC, p.id DESC"
        rows = _exec(
            conn, is_pg,
            POST_SELECT + where_sql + order_sql + " LIMIT ? OFFSET ?",
            tuple(params + [limit, offset]),
        )
        liked_ids = _liked_post_ids(conn, is_pg, device_id, [r["id"] for r in rows])
    except Exception as exc:
        app_log("list 실패: %s" % exc.__class__.__name__)
        return jsonify(ok=False, error="storage_unavailable"), 503
    finally:
        close_db(conn, is_pg)

    return jsonify(
        ok=True,
        board=board,
        sort=sort,
        posts=[_post_dict(r, device_id, liked=(r["id"] in liked_ids)) for r in rows],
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
        liked = bool(_liked_post_ids(conn, is_pg, device_id, [post_id]))
    except Exception as exc:
        app_log("detail 실패: %s" % exc.__class__.__name__)
        return jsonify(ok=False, error="storage_unavailable"), 503
    finally:
        close_db(conn, is_pg)

    return jsonify(
        ok=True,
        post=_post_dict(row, device_id, liked=liked, include_contact=True),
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
    raw_board = str(data.get("board") or "").strip()
    # 구 v2.2.0 클라이언트의 morph_q · care_qna 쓰기도 qna 로 매핑해 허용한다.
    board = normalize_board(raw_board)
    if board is None:
        return _err("bad_board", "게시판을 골라 주세요")
    title = str(data.get("title") or "").strip()
    body = str(data.get("body") or "").strip()
    pin = data.get("pin")
    pin = str(pin).strip() if pin is not None else ""
    device_id = str(data.get("deviceId") or "").strip()
    contact_url = str(data.get("contactUrl") or "").strip()
    price_text = str(data.get("priceText") or "").strip()[:MAX_PRICE]
    morph_summary = str(data.get("morphSummary") or "").strip()[:MAX_MORPH_SUMMARY]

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

    # v2.2.5 (CP-09/#8) — 밀웜마켓은 크레스티드 게코 전용 클린존: 새 글에 타종 이름이 보이면 막는다.
    # (기존 글은 삭제·숨김하지 않는다. 제목은 모든 게시판, 본문은 거래 게시판에서 검사)
    species_scan = title + "\n" + (body if board in TRADE_BOARDS else "")
    species_hit = next((w for w in OTHER_SPECIES_WORDS if w in species_scan.replace(" ", "") or w in species_scan), None)
    if species_hit:
        return _err("other_species", "밀웜마켓은 크레스티드 게코 전용 클린존이에요 — 타종(%s)은 올릴 수 없어요" % species_hit)

    # ---- v2.2.1 신규 필드 ----
    region = str(data.get("region") or "").strip()
    if len(region) > MAX_REGION:
        return _err("region_too_long", "지역은 %d자까지 쓸 수 있어요" % MAX_REGION)
    contact_info = str(data.get("contactInfo") or "").strip()
    if len(contact_info) > MAX_CONTACT_INFO:
        return _err("contact_too_long", "연락 방법은 %d자까지 쓸 수 있어요" % MAX_CONTACT_INFO)
    item_condition = str(data.get("itemCondition") or "").strip().lower() or None
    if item_condition is not None and item_condition not in ITEM_CONDITIONS:
        return _err("bad_condition", "용품 상태는 미개봉(new) 또는 중고(used) 중 하나예요")
    accept_offers = bool(data.get("acceptOffers"))
    trade_status = str(data.get("tradeStatus") or "").strip().lower()
    if trade_status and trade_status not in TRADE_STATUSES:
        return _err("bad_trade_status", "거래 상태는 판매중·예약중·거래완료 중 하나예요")
    if not trade_status:
        trade_status = "open" if board in TRADE_BOARDS else ""
    # v2.2.3 — 법령 확인 상태(optional). 구버전 클라이언트가 안 보내도 오류 없이 None 으로 통과한다.
    legal_status = str(data.get("legalStatus") or "").strip().lower() or None
    if legal_status is not None and legal_status not in LEGAL_STATUSES:
        return _err("bad_legal_status", "법령 대상 여부는 해당 없음·CITES·백색목록·확인 중 중 하나예요")
    if board != "sale":
        legal_status = None
    try:
        price_krw = parse_price_krw(data.get("priceKrw"))
    except ValueError as exc:
        return _err("bad_price", str(exc))

    is_trade_board = board in TRADE_BOARDS
    if is_trade_board:
        # ① 사진 필수 ② 지역 필수 ③ 연락 방법 필수 (분양·용품 공통)
        if region == "":
            return _err("region_required", "지역을 꼭 넣어 주세요 (예: 경기 의정부)")
        if contact_info == "" and contact_url == "":
            return _err("contact_required", "연락 방법을 꼭 넣어 주세요 (오픈채팅 · 인스타 DM · 연락처)")
    if board == "supplies":
        if item_condition is None:
            return _err("condition_required", "용품 상태를 골라 주세요 (미개봉 / 중고)")
        if price_krw is None:
            return _err("price_required", "가격을 숫자로 넣어 주세요 (무료나눔은 0원)")

    nickname, nick_err = clean_nickname(data.get("nickname"))
    if nick_err:
        return _err("banned_word", nick_err)
    hit = (check_filter(title) or check_filter(body) or check_filter(price_text) or check_filter(morph_summary)
           or check_filter(region) or check_filter(contact_info))
    if hit:
        return _err("banned_word", "금지어/도배 문구가 포함되어 있어요 (%s) — 업체 도배·욕설·스팸은 올릴 수 없어요" % hit)

    # v2.2.1-hardened — 글쓰기 rate limit: IP당·기기당 분당 5건 · 시간당 20건 (사진 디코딩 전에 막는다)
    ip = client_ip()
    checks = [
        ("post:ip:%s:1m" % ip, POST_RATE_PER_MINUTE, RATE_MINUTE_MS),
        ("post:ip:%s:1h" % ip, POST_RATE_PER_HOUR, RATE_HOUR_MS),
        ("post:dev:%s:1m" % device_id, POST_RATE_PER_MINUTE, RATE_MINUTE_MS),
        ("post:dev:%s:1h" % device_id, POST_RATE_PER_HOUR, RATE_HOUR_MS),
    ]
    allowed, retry = rate_limit_consume(checks)
    if not allowed:
        return _rate_limited(retry, "글을 너무 많이 올리고 있어요 — 잠시 뒤에 다시 시도해 주세요")

    try:
        images = decode_images(data.get("imageBase64") if data.get("imageBase64") is not None else data.get("images"))
    except ValueError as exc:
        return _err("bad_image", str(exc))

    if is_trade_board and len(images) == 0:
        return _err("image_required", "사진은 필수예요 — 개체·용품 사진을 1장 이상 첨부해 주세요")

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
            "INSERT INTO community_posts (id, board, title, body, nickname, pin_hash, device_id, contact_url, price_text, morph_summary, author_key, hidden, created_at, updated_at, "
            "like_count, region, contact_info, price_krw, item_condition, accept_offers, trade_status, legal_status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)",
            (pid, board, title, body, nickname, pin_hash(pin), device_id, contact_url, price_text, morph_summary,
             author_key(device_id), now, now, region, contact_info, price_krw, item_condition,
             1 if accept_offers else 0, trade_status, legal_status),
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

    return jsonify(ok=True, post=_post_dict(row, device_id, include_contact=True)), 201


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
        ok, resp = check_pin_guarded(conn, is_pg, "post:" + post_id, pin, row["pin_hash"], client_ip())
        if not ok:
            return resp
        _exec(conn, is_pg, "DELETE FROM community_post_images WHERE post_id = ?", (post_id,))
        _exec(conn, is_pg, "DELETE FROM community_comments WHERE post_id = ?", (post_id,))
        _exec(conn, is_pg, "DELETE FROM post_likes WHERE post_id = ?", (post_id,))
        _exec(conn, is_pg, "DELETE FROM price_offers WHERE post_id = ?", (post_id,))
        _exec(conn, is_pg, "DELETE FROM community_posts WHERE id = ?", (post_id,))
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    finally:
        close_db(conn, is_pg)
    return jsonify(ok=True, deleted=post_id)


@community_bp.post("/posts/<post_id>/like")
def community_toggle_like(post_id):
    """좋아요 토글 — {deviceId} → {liked, like_count}. IP+UUID 기준 분당 30회 제한."""
    data = request.get_json(silent=True) or {}
    device_id = str(data.get("deviceId") or "").strip()
    if not is_valid_device_id(device_id):
        return _err("bad_device_id", "기기 식별자가 올바르지 않아요")
    ip = client_ip()
    allowed, retry = rate_limit_consume([
        ("like:%s:%s" % (ip, device_id), LIKE_RATE_LIMIT, LIKE_RATE_WINDOW_MS),
    ])
    if not allowed:
        return _rate_limited(retry, "좋아요를 너무 빠르게 누르고 있어요 — 잠시 뒤에 다시 시도해 주세요")
    try:
        conn, is_pg = get_db()
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    try:
        post = _one(conn, is_pg, "SELECT id, like_count FROM community_posts WHERE id = ? AND hidden = 0", (post_id,))
        if not post:
            return jsonify(ok=False, error="not_found"), 404
        existing = _one(conn, is_pg, "SELECT post_id FROM post_likes WHERE post_id = ? AND device_uuid = ?", (post_id, device_id))
        now = _now_ms()
        if existing:
            _exec(conn, is_pg, "DELETE FROM post_likes WHERE post_id = ? AND device_uuid = ?", (post_id, device_id))
            liked = False
        else:
            _exec(
                conn, is_pg,
                "INSERT INTO post_likes (post_id, device_uuid, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT (post_id, device_uuid) DO NOTHING",
                (post_id, device_id, now),
            )
            liked = True
        # 반정규화 카운트를 원본(post_likes)에서 다시 계산해 어긋나지 않게 한다(단일 UPDATE).
        _exec(
            conn, is_pg,
            "UPDATE community_posts SET like_count = (SELECT COUNT(*) FROM post_likes l WHERE l.post_id = ?) WHERE id = ?",
            (post_id, post_id),
        )
        row = _one(conn, is_pg, "SELECT like_count FROM community_posts WHERE id = ?", (post_id,))
        like_count = int((row or {}).get("like_count") or 0)
    except Exception as exc:
        app_log("like 실패: %s" % exc.__class__.__name__)
        return jsonify(ok=False, error="storage_unavailable"), 503
    finally:
        close_db(conn, is_pg)
    return jsonify(ok=True, liked=liked, like_count=like_count, likeCount=like_count)


@community_bp.post("/posts/<post_id>/status")
def community_update_trade_status(post_id):
    """거래 상태 변경 (판매중/예약중/거래완료) — 작성자 PIN 필요."""
    data = request.get_json(silent=True) or {}
    pin = str(data.get("pin") or "").strip()
    trade_status = str(data.get("tradeStatus") or "").strip().lower()
    if not is_valid_pin(pin):
        return _err("pin_required", "4자리 PIN을 넣어 주세요")
    if trade_status not in TRADE_STATUSES:
        return _err("bad_trade_status", "거래 상태는 판매중·예약중·거래완료 중 하나예요")
    device_id = str(data.get("deviceId") or "").strip()
    try:
        conn, is_pg = get_db()
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    try:
        row = _one(conn, is_pg, "SELECT id, board, pin_hash FROM community_posts WHERE id = ? AND hidden = 0", (post_id,))
        if not row:
            return jsonify(ok=False, error="not_found"), 404
        if normalize_board(row["board"]) not in TRADE_BOARDS:
            return _err("bad_board", "거래 상태는 분양·용품 글에서만 바꿀 수 있어요")
        ok, resp = check_pin_guarded(conn, is_pg, "post:" + post_id, pin, row["pin_hash"], client_ip())
        if not ok:
            return resp
        _exec(
            conn, is_pg,
            "UPDATE community_posts SET trade_status = ?, updated_at = ? WHERE id = ?",
            (trade_status, _now_ms(), post_id),
        )
        updated = _one(conn, is_pg, POST_SELECT + " WHERE p.id = ?", (post_id,))
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    finally:
        close_db(conn, is_pg)
    return jsonify(ok=True, tradeStatus=trade_status, post=_post_dict(updated, device_id, include_contact=True))


@community_bp.post("/posts/<post_id>/offers")
def community_create_offer(post_id):
    """가격 제안 (1인 1건 · 수정만 허용) — 판매가 70% 하한 · 24시간 제한 · IP rate limit."""
    data = request.get_json(silent=True) or {}
    device_id = str(data.get("deviceId") or "").strip()
    memo = str(data.get("memo") or "").strip()[:MAX_OFFER_MEMO]
    contact_info = str(data.get("contactInfo") or "").strip()[:MAX_CONTACT_INFO]
    if not is_valid_device_id(device_id):
        return _err("bad_device_id", "기기 식별자가 올바르지 않아요")
    try:
        offer_price = parse_price_krw(data.get("offerPriceKrw"))
    except ValueError:
        offer_price = None
    if offer_price is None or offer_price <= 0:
        return _err("bad_offer_price", "제안 금액을 숫자로 넣어 주세요")
    if not contact_info:
        return _err("contact_required", "연락 방법을 꼭 넣어 주세요 (오픈채팅 · 인스타 DM · 연락처)")
    hit = check_filter(memo) or check_filter(contact_info)
    if hit:
        return _err("banned_word", "금지어/도배 문구가 포함되어 있어요 (%s)" % hit)

    # v2.2.1-hardened — 가격 제안 rate limit: IP당·기기당 분당 5건 + 기존 IP 시간당 30건
    ip = client_ip()
    allowed, retry = rate_limit_consume([
        ("offer:ip:%s:1m" % ip, OFFER_RATE_PER_MINUTE, RATE_MINUTE_MS),
        ("offer:ip:%s:1h" % ip, OFFER_IP_HOURLY_LIMIT, RATE_HOUR_MS),
        ("offer:dev:%s:1m" % device_id, OFFER_RATE_PER_MINUTE, RATE_MINUTE_MS),
    ])
    if not allowed:
        return _rate_limited(retry, "가격 제안을 너무 많이 보내고 있어요 — 잠시 뒤에 다시 시도해 주세요")

    now = _now_ms()
    try:
        conn, is_pg = get_db()
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    try:
        post = _one(
            conn, is_pg,
            "SELECT id, board, price_krw, accept_offers, trade_status FROM community_posts WHERE id = ? AND hidden = 0",
            (post_id,),
        )
        if not post:
            return jsonify(ok=False, error="not_found"), 404
        if normalize_board(post["board"]) not in TRADE_BOARDS:
            return _err("offers_not_allowed", "가격 제안은 분양·용품 글에서만 받을 수 있어요")
        if not int(post.get("accept_offers") or 0):
            return _err("offers_closed", "이 글은 가격 제안을 받지 않아요")
        if str(post.get("trade_status") or "open") == "done":
            return _err("trade_done", "거래완료된 글에는 가격 제안을 할 수 없어요")
        price_krw = post.get("price_krw")
        low = min_offer_krw(price_krw)
        if low is not None and offer_price < low:
            return _err(
                "offer_too_low",
                "제안가가 너무 낮아요 — 판매가의 70%% 이상(%s원)부터 제안할 수 있어요" % format(low, ","),
            )
        existing = _one(
            conn, is_pg,
            "SELECT id FROM price_offers WHERE post_id = ? AND offerer_uuid = ?",
            (post_id, device_id),
        )
        if existing:
            _exec(
                conn, is_pg,
                "UPDATE price_offers SET offer_price_krw = ?, memo = ?, contact_info = ?, updated_at = ? "
                "WHERE post_id = ? AND offerer_uuid = ?",
                (offer_price, memo, contact_info, now, post_id, device_id),
            )
            updated = True
        else:
            # 24시간 신규 제안 제한 (1인 1건 · 수정은 횟수에 포함하지 않는다)
            cnt = _one(
                conn, is_pg,
                "SELECT COUNT(*) AS c FROM price_offers WHERE offerer_uuid = ? AND created_at >= ?",
                (device_id, now - 24 * 60 * 60 * 1000),
            )
            if int((cnt or {}).get("c") or 0) >= OFFER_DAILY_LIMIT:
                resp = jsonify(
                    ok=False, error="offer_daily_limit",
                    message="가격 제안은 24시간 동안 %d건까지 보낼 수 있어요" % OFFER_DAILY_LIMIT,
                )
                resp.status_code = 429
                return resp
            _exec(
                conn, is_pg,
                "INSERT INTO price_offers (id, post_id, offerer_uuid, offer_price_krw, memo, contact_info, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("o-" + uuid.uuid4().hex[:16], post_id, device_id, offer_price, memo, contact_info, now, now),
            )
            updated = False
        cnt_row = _one(conn, is_pg, "SELECT COUNT(*) AS c FROM price_offers WHERE post_id = ?", (post_id,))
        offer_count = int((cnt_row or {}).get("c") or 0)
    except Exception as exc:
        app_log("offer 실패: %s" % exc.__class__.__name__)
        return jsonify(ok=False, error="storage_unavailable"), 503
    finally:
        close_db(conn, is_pg)

    return jsonify(
        ok=True,
        updated=updated,
        offerCount=offer_count,
        offer_count=offer_count,
        minOfferKrw=low,
        myOffer={
            "offerPriceKrw": offer_price,
            "memo": memo,
            "contactInfo": contact_info,
            "updatedAt": now,
        },
    ), (200 if updated else 201)


@community_bp.post("/posts/<post_id>/offers/list")
def community_list_offers(post_id):
    """가격 제안 목록 — 작성자 PIN 통과 시에만 반환(일반 GET 에는 offer_count 만 노출)."""
    data = request.get_json(silent=True) or {}
    pin = str(data.get("pin") or "").strip()
    if not is_valid_pin(pin):
        return _err("pin_required", "4자리 PIN을 넣어 주세요")
    try:
        conn, is_pg = get_db()
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    try:
        post = _one(
            conn, is_pg,
            "SELECT id, pin_hash, price_krw FROM community_posts WHERE id = ? AND hidden = 0",
            (post_id,),
        )
        if not post:
            return jsonify(ok=False, error="not_found"), 404
        ok, resp = check_pin_guarded(conn, is_pg, "post:" + post_id, pin, post["pin_hash"], client_ip())
        if not ok:
            return resp
        rows = _exec(
            conn, is_pg,
            "SELECT offerer_uuid, offer_price_krw, memo, contact_info, created_at, updated_at FROM price_offers "
            "WHERE post_id = ? ORDER BY created_at DESC",
            (post_id,),
        )
    except Exception:
        return jsonify(ok=False, error="storage_unavailable"), 503
    finally:
        close_db(conn, is_pg)

    offers = [
        {
            "offerPriceKrw": int(r["offer_price_krw"]),
            "memo": r.get("memo") or "",
            "contactInfo": r.get("contact_info") or "",
            "offererKey": author_key(r.get("offerer_uuid") or ""),
            "createdAt": int(r["created_at"]),
            "updatedAt": int(r["updated_at"]),
            "createdAtIso": _iso(int(r["created_at"])),
        }
        for r in rows
    ]
    return jsonify(
        ok=True,
        offerCount=len(offers),
        offer_count=len(offers),
        priceKrw=int(post["price_krw"]) if post.get("price_krw") is not None else None,
        minOfferKrw=min_offer_krw(post.get("price_krw")),
        offers=offers,
    )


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

    # v2.2.1-hardened — 댓글 rate limit: IP당·기기당 분당 10건
    ip = client_ip()
    allowed, retry = rate_limit_consume([
        ("comment:ip:%s:1m" % ip, COMMENT_RATE_PER_MINUTE, RATE_MINUTE_MS),
        ("comment:dev:%s:1m" % device_id, COMMENT_RATE_PER_MINUTE, RATE_MINUTE_MS),
    ])
    if not allowed:
        return _rate_limited(retry, "댓글을 너무 많이 달고 있어요 — 잠시 뒤에 다시 시도해 주세요")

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
        row = _one(conn, is_pg, "SELECT id, post_id, pin_hash FROM community_comments WHERE id = ?", (comment_id,))
        if not row:
            return jsonify(ok=False, error="not_found"), 404
        ok, resp = check_pin_guarded(conn, is_pg, "post:" + str(row.get("post_id") or comment_id), pin, row["pin_hash"], client_ip())
        if not ok:
            return resp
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

    # v2.2.1-hardened — 신고 rate limit: IP당·기기당 분당 5건
    ip = client_ip()
    allowed, retry = rate_limit_consume([
        ("report:ip:%s:1m" % ip, REPORT_RATE_PER_MINUTE, RATE_MINUTE_MS),
        ("report:dev:%s:1m" % device_id, REPORT_RATE_PER_MINUTE, RATE_MINUTE_MS),
    ])
    if not allowed:
        return _rate_limited(retry, "신고를 너무 많이 보내고 있어요 — 잠시 뒤에 다시 시도해 주세요")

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

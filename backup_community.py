#!/usr/bin/env python3
"""
gecko-ranking 커뮤니티 데이터 안전 백업 (읽기 전용 JSON 스냅샷)
=================================================================
Render/Neon PostgreSQL(DATABASE_URL) 또는 로컬 SQLite(ranking.db)의
커뮤니티 테이블 4개를 JSON 스냅샷으로 내보낸다.

  - community_posts · community_comments · post_likes · price_offers
  - (선택 --include-images) community_post_images

사용법
------
  # 1) Render/로컬 등 5432 직접 접속이 되는 곳 (psycopg)
  DATABASE_URL='postgresql://...' python backup_community.py

  # 2) 5432 포트가 막힌 환경 — Neon HTTPS SQL API(443)로 읽기
  DATABASE_URL='postgresql://...' python backup_community.py --http

  # 3) 로컬 SQLite 파일로 테스트
  python backup_community.py --sqlite /path/to/ranking.db --out /tmp/backup.json

  # 4) 매일 cron 예시 (최근 14개만 남김) — 상세는 README "커뮤니티 백업" 참고
  10 4 * * * cd /opt/gecko-ranking && DATABASE_URL=... python3 backup_community.py --keep 14

안전 규칙
---------
- SELECT 만 실행한다(데이터 변경 없음 · psycopg 는 세션을 READ ONLY 로 연다).
- DATABASE_URL 등 비밀값은 화면·파일에 출력하지 않는다.
- 스냅샷에는 device_id·연락처·pin 해시가 들어가므로 파일 권한을 0600 으로 쓰고
  backups/ 는 .gitignore 로 저장소에서 제외한다.
- 쓰기는 임시 파일에 쓴 뒤 os.replace 로 원자적으로 바꾼다(중간에 끊겨도 반쪽 파일 없음).
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT_DIR = os.path.join(BASE_DIR, "backups")
FORMAT = "gecko-community-backup-v1"

# (테이블, 정렬 기준 컬럼) — 테이블/컬럼명은 코드에 고정(외부 입력 아님)
BACKUP_TABLES = (
    ("community_posts", "id"),
    ("community_comments", "id"),
    ("post_likes", "post_id, device_uuid"),
    ("price_offers", "id"),
)
OPTIONAL_TABLES = (
    ("community_post_images", "post_id, idx"),
)
# Neon HTTP 응답에서 문자열로 오는 정수 타입(int2/int4/int8)을 JSON 숫자로 되돌린다.
_PG_INT_TYPE_IDS = (20, 21, 23)
_NEON_HOST_SUFFIX = ".neon.tech"


def _normalize_dsn(raw):
    dsn = (raw or "").strip()
    if dsn.lower().startswith("postgres://"):
        dsn = "postgresql://" + dsn[len("postgres://"):]
    return dsn


def _canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fetch_postgres(conn, tables):
    """psycopg 커넥션(사전에 READ ONLY 세션)으로 테이블별 rows 를 읽는다."""
    out = {}
    with conn.cursor() as cur:
        for table, order in tables:
            cur.execute("SELECT * FROM " + table + " ORDER BY " + order)
            out[table] = [dict(r) for r in cur.fetchall()]
    return out


def fetch_neon_http(dsn, tables):
    """Neon HTTPS SQL API (POST https://<host>/sql) 로 읽는다 — 5432 가 막힌 환경용."""
    host = urllib.parse.urlsplit(dsn).hostname or ""
    if not host:
        raise ValueError("DATABASE_URL 에서 host 를 읽지 못했어요")
    url = "https://%s/sql" % host
    out = {}
    for table, order in tables:
        body = json.dumps({"query": "SELECT * FROM " + table + " ORDER BY " + order, "params": []}).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json",
            "Neon-Connection-String": dsn,
        })
        with urllib.request.urlopen(req, timeout=45) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        fields = payload.get("fields") or []
        int_cols = {f.get("name") for f in fields if f.get("dataTypeID") in _PG_INT_TYPE_IDS}
        rows = []
        for row in payload.get("rows") or []:
            if isinstance(row, dict):
                item = dict(row)
            else:  # 배열 형태로 왔을 때
                item = {f.get("name"): v for f, v in zip(fields, row)}
            for col in int_cols:
                v = item.get(col)
                if isinstance(v, str) and re.fullmatch(r"-?\d+", v):
                    item[col] = int(v)
            rows.append(item)
        out[table] = rows
    return out


def fetch_sqlite(path, tables):
    if not os.path.exists(path):
        raise FileNotFoundError("SQLite 파일을 찾을 수 없어요: %s" % path)
    conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        out = {}
        for table, order in tables:
            try:
                rows = conn.execute("SELECT * FROM " + table + " ORDER BY " + order).fetchall()
            except sqlite3.OperationalError:
                rows = []  # 아직 테이블이 없는 로컬 DB(예: 커뮤니티 미사용)
            out[table] = [dict(r) for r in rows]
        return out
    finally:
        conn.close()


def fetch_postgres_direct(dsn, tables):
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError:
        raise RuntimeError("psycopg 가 없어요 — `pip install 'psycopg[binary]'` 또는 --http 를 쓰세요")
    conn = psycopg.connect(dsn, connect_timeout=10, autocommit=True, prepare_threshold=None, row_factory=dict_row)
    try:
        with conn.cursor() as cur:
            try:
                cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            except Exception:
                pass
        return fetch_postgres(conn, tables)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def build_snapshot(storage, data, created_at):
    counts = {t: len(rows) for t, rows in data.items()}
    digest = hashlib.sha256(_canonical_json({"tables": data, "counts": counts}).encode("utf-8")).hexdigest()
    return {
        "format": FORMAT,
        "created_at": created_at,
        "storage": storage,
        "counts": counts,
        "sha256": digest,
        "tables": data,
    }


def write_snapshot(path, snapshot):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp-%d" % os.getpid()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(snapshot, fp, ensure_ascii=False, indent=1)
            fp.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def prune_old(out_dir, keep, new_path):
    """같은 폴더의 community-*.json 중 최신 keep 개만 남긴다(방금 만든 파일 포함)."""
    if keep is None or keep <= 0:
        return []
    candidates = []
    for name in os.listdir(out_dir):
        if re.fullmatch(r"community-\d{8}-\d{6}\.json", name):
            candidates.append(os.path.join(out_dir, name))
    candidates.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    new_abs = os.path.abspath(new_path)
    removed = []
    for p in candidates[keep:]:
        if os.path.abspath(p) == new_abs:
            continue
        try:
            os.unlink(p)
            removed.append(p)
        except OSError:
            pass
    return removed


def main(argv=None):
    ap = argparse.ArgumentParser(description="gecko-ranking 커뮤니티 데이터 JSON 백업(읽기 전용)")
    ap.add_argument("--out", help="스냅샷 파일 경로 (기본: backups/community-YYYYmmdd-HHMMSS.json)")
    ap.add_argument("--out-dir", default=DEFAULT_OUT_DIR, help="기본 출력 폴더 (기본: ./backups)")
    ap.add_argument("--keep", type=int, default=None, help="같은 폴더의 오래된 스냅샷을 최근 N개만 남기고 정리")
    ap.add_argument("--include-images", action="store_true", help="community_post_images(사진 base64)도 포함")
    ap.add_argument("--http", action="store_true", help="Neon HTTPS SQL API(443)로 읽기 — 5432 포트가 막힌 환경용")
    ap.add_argument("--sqlite", help="PostgreSQL 대신 로컬 SQLite 파일에서 읽기(테스트용)")
    args = ap.parse_args(argv)

    tables = list(BACKUP_TABLES) + (list(OPTIONAL_TABLES) if args.include_images else [])

    if args.sqlite:
        storage = "sqlite"
        data = fetch_sqlite(args.sqlite, tables)
    else:
        dsn = _normalize_dsn(os.environ.get("DATABASE_URL"))
        if not dsn:
            print("DATABASE_URL 이 없어요 — Render 대시보드의 DATABASE_URL 을 환경변수로 넣거나 --sqlite 를 쓰세요", file=sys.stderr)
            return 2
        if args.http:
            storage = "postgres-http"
            data = fetch_neon_http(dsn, tables)
        else:
            storage = "postgres"
            try:
                data = fetch_postgres_direct(dsn, tables)
            except Exception as exc:
                msg = str(exc)
                host = urllib.parse.urlsplit(dsn).hostname or ""
                if "--http" not in msg and ("Connection refused" in msg or "connection is bad" in msg or "timeout" in msg.lower()):
                    hint = ""
                    if host.endswith(_NEON_HOST_SUFFIX):
                        hint = " / Neon 이면 --http (HTTPS SQL API) 로 다시 시도해 보세요"
                    print("직접 연결 실패(%s)%s" % (type(exc).__name__, hint), file=sys.stderr)
                    return 3
                raise

    now = datetime.now(timezone.utc)
    created_at = now.isoformat(timespec="seconds")
    stamp = now.astimezone().strftime("%Y%m%d-%H%M%S")
    out_path = args.out or os.path.join(args.out_dir, "community-%s.json" % stamp)

    snapshot = build_snapshot(storage, data, created_at)
    write_snapshot(out_path, snapshot)
    removed = prune_old(os.path.dirname(os.path.abspath(out_path)), args.keep, out_path)

    # 요약만 출력 — 행 데이터·비밀값은 절대 찍지 않는다.
    print(json.dumps({
        "ok": True,
        "snapshot": out_path,
        "storage": storage,
        "created_at": created_at,
        "counts": snapshot["counts"],
        "sha256": snapshot["sha256"],
        "bytes": os.path.getsize(out_path),
        "removed_old": len(removed),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

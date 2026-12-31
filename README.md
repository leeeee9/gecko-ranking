# 🦎 gecko-ranking — 크레 모프 운빨디펜스 랭킹 API

게코디펜스(미니앱 **크레 모프 운빨디펜스**)의 **외부 랭킹 서버**입니다.
브리더 이름(인스타 ID·샵명)과 최고 웨이브·점수를 받아 명예의 전당을 만들어 주고,
게임 로비 맨 위의 "이주의 1등 브리더" 자리도 이 서버가 내려 줍니다.

Flask 한 파일 서버이고, 랭킹은 **PostgreSQL(`DATABASE_URL`)** 에 영구 저장합니다.
Render 무료 웹서비스는 잠들었다 깨거나 재배포되면 컨테이너 디스크가 초기화되므로,
랭킹 원본은 바깥 DB에 둡니다. `DATABASE_URL` 이 없으면 예전처럼 SQLite 파일로 떨어져
동작합니다(로컬 실행·개발용).

## API

| 메서드 | 경로 | 설명 |
| --- | --- | --- |
| GET | `/` | 상태 페이지(주소 열어서 확인용) |
| GET | `/api/health` | `{"ok": true, "service": "gecko-ranking", "storage": "postgres", "breeders": N, "time": ...}` |
| GET | `/api/load` | 게임 시작 시 1회: `{"rankings": [...], "champion": {...}}` |
| GET | `/api/rankings` | 랭킹 TOP 20 |
| POST | `/api/score` | 브리더 기록 등록/갱신 → `{"ok": true, "rankings": [...]}` |

### POST /api/score

```json
{
  "breeder_name": "@feedingncare",
  "promo_text": "매주 목요일 밤 9시 크레 경매&무료분양방!",
  "wave": 37,
  "score": 128400,
  "mode": "hard",
  "skin": "none"
}
```

- `breeder_name` 은 필수(최대 24자). 없으면 `400 {"ok": false, "error": "missing_breeder"}`.
- 같은 브리더가 다시 보내면 **최고 기록일 때만** 웨이브/점수를 갱신하고, 홍보 문구·스킨은 항상 갱신합니다.
- 정렬: `best_wave` 내림차순 → `best_score` 내림차순.

## CORS

게임은 미니앱 백엔드, 안드로이드 웹뷰, 외부 호스팅 어디서든 이 서버를 부를 수 있어야 하므로
`/api/*` 전체에 `Access-Control-Allow-Origin: *` 를 열어 두었습니다(`flask-cors`).
인증이 없는 공개 랭킹이라 토큰·키는 두지 않았습니다. **비밀값은 이 저장소에 없습니다.**

## Render 배포

1. [Render](https://render.com) 무료 계정 로그인 → **New + → Blueprint** 에서 이 저장소를 고르면
   `render.yaml` 대로 서비스가 만들어집니다.
   (또는 **New + → Web Service** → 저장소 선택 → Build `pip install -r requirements.txt`,
   Start `gunicorn app:app --bind 0.0.0.0:$PORT`)
2. 배포가 끝나면 `https://<서비스이름>.onrender.com/api/health` 로 확인.
3. 게임 쪽 주소는 **한 곳만** 바꾸면 됩니다 — `gecko-build/game.js` 의
   `window.GECKO_RANKING_API_BASE` (또는 앱이 넣어 주는 같은 이름의 전역값):

   ```html
   <script>window.GECKO_RANKING_API_BASE = 'https://gecko-ranking.onrender.com';</script>
   ```

   값을 비워 두면 지금처럼 **같은 출처의 상대 경로**(`api/...`, 미니앱 백엔드)로 부릅니다.

> 무료 인스턴스는 15분 미사용 시 잠들고, 첫 요청에 30~60초 걸릴 수 있습니다.
> 게임은 응답을 8초까지만 기다리고 실패하면 조용히 넘어가므로 플레이는 막히지 않습니다.

## 영구 저장소 (PostgreSQL)

랭킹은 `DATABASE_URL` 이 가리키는 PostgreSQL 테이블 `rankings` 에 저장됩니다.
테이블은 서버가 처음 붙을 때 자동으로 만듭니다(`CREATE TABLE IF NOT EXISTS`).

1. 무료 PostgreSQL을 하나 준비합니다. **Render 자체 무료 Postgres는 30일 뒤 만료**되므로
   만료가 없는 [Neon](https://neon.tech) 무료 플랜(1GB)을 씁니다.
2. Render 대시보드 → 이 서비스 → **Environment** → `DATABASE_URL` 추가:
   ```
   postgresql://USER:PASSWORD@HOST/DBNAME?sslmode=require
   ```
   (`render.yaml` 에는 키만 있고 값은 비어 있습니다 — 비밀값은 저장소에 넣지 않습니다.)
3. 재배포 후 `/api/health` 의 `"storage"` 가 `"postgres"` 인지 확인합니다.

`/api/health` 는 Render 상태 체크가 자주 부르므로 마지막으로 읽은 브리더 수를
`HEALTH_CACHE_TTL`(기본 600초) 동안 재사용합니다. 무료 DB가 계속 깨어 있지 않게 하려는 것입니다.

## 로컬 실행

```bash
pip install -r requirements.txt
python app.py                       # http://127.0.0.1:5000
curl -s localhost:5000/api/health
curl -s localhost:5000/api/load
curl -s -X POST localhost:5000/api/score -H 'Content-Type: application/json' \
  -d '{"breeder_name":"@test","wave":12,"score":3400,"mode":"hard"}'
```

## 파일

- `app.py` — API 전체(테이블 자동 생성, Postgres/SQLite 양쪽 지원)
- `requirements.txt` — flask, flask-cors, gunicorn, psycopg[binary]
- `render.yaml` — Render Blueprint 정의
- `.gitignore` — DB·비밀값·캐시 제외

---

## v2.2.0 — 개인 브리더 커뮤니티 API (`/api/community/*`)

크레 모프 판독기 안드로이드 앱의 커뮤니티 탭이 쓰는 로그인 없는 게시판입니다(기기 UUID + 글/댓글 4자리 PIN).
같은 서버·같은 `DATABASE_URL`(Neon)에 새 테이블을 만들며, 랭킹 테이블/엔드포인트와는 완전히 분리되어 있습니다.
코드는 `community.py` (Blueprint) 이고 `app.py` 에서 등록합니다. 로컬 검증은 `python selftest_community.py`.

| 메서드 | 경로 | 설명 |
| --- | --- | --- |
| GET | `/api/community/health` | 콜드스타트 워밍업 |
| GET | `/api/community/posts?board=all\|morph_q\|sale\|showcase\|qna&deviceId=…&limit=20&offset=0` | 글 목록 (숨김·차단 작성자 제외, 최신순) |
| GET | `/api/community/posts/<id>?deviceId=…` | 상세 + 댓글 |
| GET | `/api/community/posts/<id>/image/<idx>` | 첨부 JPEG 바이너리 |
| POST | `/api/community/posts` | 글쓰기 — `board,title,body,nickname,pin,deviceId,imageBase64,contactUrl,priceText,morphSummary` |
| DELETE | `/api/community/posts/<id>` | `{pin}` 검증 후 삭제 |
| POST | `/api/community/posts/<id>/comments` | 댓글 — `nickname,body,pin,deviceId` |
| DELETE | `/api/community/comments/<id>` | `{pin}` 검증 후 삭제 |
| POST | `/api/community/reports` | `targetType=post\|comment, targetId, deviceId, reason` — 서로 다른 기기 3건 누적 시 자동 숨김 |
| POST | `/api/community/blocks` | `blockerDeviceId, blockedAuthorKey` (글·댓글 응답의 공개용 `authorKey` 16자 해시 — 기기 UUID 원문은 노출하지 않음) |

규칙: 개인 분양(`sale`)은 `deviceId` 기준 KST 당일 1건(초과 시 429 `sale_daily_limit`) · 글 30초/댓글 10초 쿨다운 ·
금지어·도배 필터(`banned_word`) · 사진 최대 2장, 1장 300KB 이하 JPEG/PNG · 닉네임 빈칸이면 `익명 브리더` ·
시드 글 8개(4개 게시판) + 시드 댓글 3개가 `ON CONFLICT DO NOTHING` 으로 idempotent 하게 들어갑니다.
새 테이블: `community_posts`, `community_post_images`, `community_comments`, `community_reports`, `community_blocks`, `community_meta`.

---

## v2.2.1-hardened — 0원 보강 (전역 Rate Limit · 신고/자동숨김 집계 · 백업)

기존 v2.2.1 API 응답 스펙은 그대로 두고(하위 호환) 백엔드만 보강했습니다. `GET /api/community/health` 의 `version` 이 `2.2.1-hardened` 로 바뀝니다.

### 전역 Rate Limit (인메모리 슬라이딩 윈도우 · 초과 시 `429` + `Retry-After` 헤더)

| 요청 | 한도 (IP당 · 기기 UUID당 각각) | 비고 |
| --- | --- | --- |
| `POST /api/community/posts` 글쓰기 | 분당 5건 · 시간당 20건 | 입력 검증 통과 후·사진 디코딩 전에 검사 |
| `POST /api/community/posts/<id>/comments` 댓글 | 분당 10건 | |
| `POST /api/community/posts/<id>/offers` 가격 제안 | 분당 5건 | 기존 IP 시간당 30건 유지 |
| `POST /api/community/reports` 신고 | 분당 5건 | |
| `POST /api/community/posts/<id>/like` 좋아요 | IP+UUID 분당 30회 | 기존 유지 + `Retry-After` 추가 |

- 한도를 넘으면 기존과 같은 모양의 `429 {"ok": false, "error": "rate_limited", "message": "...", "retryAfterSec": N}` 이고, **`Retry-After: N`(초) 헤더**가 함께 옵니다.
- 창(window)은 슬라이딩 윈도우이며, 30초마다(또는 키가 5000개를 넘으면) 만료 키를 자동 정리합니다(`_rl_cleanup_locked`).
- 메모리 저장이라 gunicorn 워커(2개)별로 셉니다 — 짧은 창 도배 방어가 목적이고, 서버 재시작 시 초기화됩니다.
- 한 요청이 여러 창(분·시간, IP·기기)을 검사할 때 **하나라도 걸리면 아무 창에도 기록하지 않습니다**(`rate_limit_consume`).

### `/api/community/health` 에 추가된 집계 숫자 (민감 정보 없음)

```json
{
  "ok": true, "service": "gecko-morph-community", "version": "2.2.1-hardened",
  "storage": "postgres", "boards": ["sale", "supplies", "qna", "showcase"], "time": "...",
  "auto_hidden_count_24h": 0,
  "pending_reports_count": 0,
  "pending_report_targets": 0,
  "stats_ok": true,
  "stats_cached_at": "2026-12-26T04:10:00+00:00"
}
```

- `auto_hidden_count_24h` — 최근 24시간 안에 신고 3건 누적으로 자동 숨김(`hidden=1`)된 **글** 수
- `pending_reports_count` — 아직 숨김 전인 글·댓글에 쌓여 있는 신고 행 수(3건에 못 미쳐 대기 중)
- `pending_report_targets` — 위 신고가 걸린 대상(글/댓글) 수
- `stats_ok` / `stats_cached_at` — 집계를 마지막으로 읽은 시각. DB 조회가 실패해도 health 는 **200 `ok: true`** 를 유지하고, 이전 캐시가 있으면 그 값을 `stats_ok: false` 로, 없으면 `null` 로 돌려줍니다(health 가 500이 되지 않음).
- 집계는 `COMMUNITY_HEALTH_STATS_TTL`(기본 1800초 = 30분) 동안 캐시합니다 — Render keep-alive 가 10분마다 health 를 불러도 무료 Neon DB를 매번 깨우지 않게 하려는 것.
  (콜드스타트 후 첫 요청이나 TTL 만료 후 첫 요청에서만 DB 를 읽습니다.)

### 커뮤니티 데이터 백업 (`backup_community.py`)

`community_posts` · `community_comments` · `post_likes` · `price_offers` 4개 테이블을 **읽기 전용**으로 JSON 스냅샷으로 내보냅니다.
`--include-images` 를 주면 `community_post_images`(사진 base64)도 포함합니다.

```bash
# 5432 직접 접속(psycopg) — Render 셸/로컬 등
DATABASE_URL='postgresql://...' python backup_community.py --keep 14

# 5432 가 막힌 환경 — Neon HTTPS SQL API(443)로 읽기
DATABASE_URL='postgresql://...' python backup_community.py --http --keep 14

# 로컬 SQLite 파일 테스트
python backup_community.py --sqlite ranking.db --out /tmp/community.json
```

- 기본 출력: `backups/community-YYYYmmdd-HHMMSS.json`(0600 권한, `backups/` 는 `.gitignore` 제외 — device_id·연락처·pin 해시가 들어 있음).
- 스냅샷에는 `format`·`created_at`·`storage`·`counts`·`sha256`(테이블 데이터+카운트의 정규화 JSON 해시)·`tables` 가 들어 있고, 요약만 stdout 으로 찍습니다(비밀값·행 데이터 출력 없음).
- `--keep N`: 같은 폴더의 `community-*.json` 중 최신 N개만 남기고 오래된 것 삭제. 매일 cron 예:
  `10 4 * * * cd /opt/gecko-ranking && DATABASE_URL=... python3 backup_community.py --keep 14`
- `DATABASE_URL` 은 Render 대시보드 → 서비스 → **Environment** 의 값을 그대로 쓰면 됩니다(저장소·스크립트에 적지 않음).
- 이 작업 환경처럼 5432 포트가 막혀 있으면 스크립트가 `직접 연결 실패(OperationalError) / Neon 이면 --http` 안내를 내고 종료 코드 3으로 끝납니다.

### 로컬 검증

```bash
python selftest_community.py   # SQLite 임시 폴더에서 141개 항목 (레이트리밋·health 집계 포함)
python selftest.py             # 랭킹 API 자기검사
```

---

## v2.2.3 — 분양 글 법령 확인 상태(`legalStatus`)

- `POST /api/community/posts` 가 분양(`sale`) 글에서 선택 필드 `legalStatus` 를 받습니다: `none`·`cites`·`whitelist`·`checking` (그 밖의 값은 400 `bad_legal_status`). 안 보내는 구버전 앱은 그대로 통과하고 저장값은 `null`→응답 `""`. `sale` 이 아닌 게시판은 값을 무시합니다.
- `community_posts.legal_status TEXT`(nullable) 컬럼이 서버 시작 시 `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` 로 자동 추가되고, 목록·상세 응답에 `legalStatus` 로 내려갑니다.
- 시드 글은 `community_meta.seeded_v1` 마커가 없을 때(새 DB 최초 1회)만 들어갑니다 — 운영 DB 에서 시드 글을 지워도 재시작 때 되살아나지 않습니다.
- `/api/community/health` 의 `version` 이 `2.2.3` 입니다.

---

## v2.2.5 — PIN IP 잠금(CP-05) · 타종 가드(CP-09) · 버전 `2.2.5`

밀웜마켓 v2.2.5 검수 티켓의 서버 측 보강입니다. 응답 스펙은 하위 호환을 유지합니다.

- **PIN IP 단위 실패 제한(CP-05)** — 기존에는 (게시글 scope + IP) 5회 실패 시 15분 잠금이었는데, 이제 같은 IP 에서 15분 안에 게시글을 바꿔 가며 PIN 을 10회(`PIN_IP_MAX_FAILS = 10`, `PIN_IP_WINDOW_MS = 15분`) 틀려도 `423 pin_locked` 로 막힙니다. 인메모리·워커별 카운터(재시작 시 초기화).
- **서버 인가(CP-01 / CP-04)** — 변경 없음(이미 서버 검증): 글 삭제(`DELETE /posts/<id>`), 거래 상태 변경(`POST /posts/<id>/status`), 댓글 삭제(`DELETE /comments/<id>`), 제안 목록(`POST /posts/<id>/offers/list`) 모두 서버에서 PBKDF2 PIN 을 검증하며 불일치는 `403 pin_mismatch`, 잠금은 `423 pin_locked`. 글 수정 API 는 없습니다.
- **타종 가드(CP-09 / #8 부분)** — 새 글 작성 시 제목(모든 게시판)과 본문(분양·용품)에 타종 이름(`OTHER_SPECIES_WORDS`: 베일드카멜레온·레오파드게코·가고일게코·비어디드·볼파이톤 등)이 있으면 `400 other_species` 로 거부합니다. **기존 글(운영 DB 의 실사용자 글 포함)은 삭제·숨김하지 않습니다** — 데이터 정리는 보류.
- `/api/community/health` 의 `version` 이 `2.2.5` 입니다.
- 셀프테스트 `selftest_community.py` 156 항목 전부 통과(위 6개 항목 추가).

---

## v2.2.6 — 공용 앱 업데이트 안내 API (`GET /api/app-version`)

밀웜마켓(v2.2.6+)과 게코디펜스(v3.0+)가 같이 쓰는 **업데이트 안내 팝업** 값입니다. DB·기존 엔드포인트·기존 테이블은 건드리지 않는 읽기 전용 엔드포인트입니다.

| 메서드 | 경로 | 설명 |
| --- | --- | --- |
| GET | `/api/app-version?app=mealworm` | 밀웜마켓(`com.feedingncare.geckomorph`) 업데이트 안내 |
| GET | `/api/app-version?app=gecko` | 게코디펜스(`com.feedingncare.geckodefense`) 업데이트 안내 |

```json
{
  "ok": true,
  "app": "mealworm",
  "latest_version_code": 22,
  "latest_version_name": "2.2.5",
  "min_supported_version_code": 1,
  "force_update": false,
  "title": "새 버전이 나왔어요!",
  "message": "더 안정적이고 편해진 최신 버전으로 업데이트해 주세요.",
  "store_url": "https://play.google.com/store/apps/details?id=com.feedingncare.geckomorph"
}
```

- `app` 이 없으면 `400 {"ok": false, "error": "missing_app"}`, `mealworm`·`gecko` 가 아니면 `400 {"ok": false, "error": "unknown_app"}` (대소문자 무시).
- 기본값은 현재 게시된 실측 버전 — `mealworm` `22` / `2.2.5`, `gecko` `2` / `2.1`.
- **Render Environment 로 배포 없이 조정** (값은 요청마다 환경변수에서 읽음):

| 환경변수 (mealworm / gecko 공통 접두어) | 의미 |
| --- | --- |
| `MEALWORM_LATEST_CODE` / `GECKO_LATEST_CODE` | 최신 `versionCode` (정수 ≥1) |
| `MEALWORM_LATEST_NAME` / `GECKO_LATEST_NAME` | 최신 `versionName` |
| `MEALWORM_MIN_CODE` / `GECKO_MIN_CODE` | 최소 지원 `versionCode`(이보다 낮으면 강제 업데이트) |
| `MEALWORM_FORCE_UPDATE` / `GECKO_FORCE_UPDATE` | `1/true/yes/on` → 강제 업데이트 |
| `MEALWORM_UPDATE_MSG` / `GECKO_UPDATE_MSG` | 팝업 본문 |
| `MEALWORM_UPDATE_TITLE` / `GECKO_UPDATE_TITLE` | (선택) 팝업 제목 — 기본 `새 버전이 나왔어요!` |

- 잘못된 값(숫자 아님·빈 문자열)은 기본값으로 떨어지고, `min_supported_version_code` 는 `latest_version_code` 보다 크면 latest 로 보정합니다.
- 앱 쪽 규칙: `BuildConfig.VERSION_CODE < latest_version_code` 이면 팝업 — `force_update == true` 또는 `VERSION_CODE < min_supported_version_code` 이면 취소 불가(강제), 아니면 `[나중에]`/`[업데이트하기]` 선택. `[나중에]` 를 누른 `latest_version_code` 는 로컬에 저장해 같은 버전은 24시간 동안 다시 띄우지 않습니다. 네트워크 실패·타임아웃(3~4초)은 무음 무시합니다.
- 셀프테스트 `selftest.py` 에 12항목 추가(기본값 2종·대소문자·400 2종·환경변수 오버라이드·격리·잘못된 값 폴백·min 보정·원복·기존 엔드포인트 회귀).

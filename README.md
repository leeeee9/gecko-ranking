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

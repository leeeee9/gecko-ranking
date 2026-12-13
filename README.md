# 🦎 gecko-ranking — 크레 모프 운빨디펜스 랭킹 API

게코디펜스(미니앱 **크레 모프 운빨디펜스**)의 **외부 랭킹 서버**입니다.
브리더 이름(인스타 ID·샵명)과 최고 웨이브·점수를 받아 명예의 전당을 만들어 주고,
게임 로비 맨 위의 "이주의 1등 브리더" 자리도 이 서버가 내려 줍니다.

Flask + SQLite 한 파일이라 따로 DB를 준비할 필요가 없고, **Render 무료 플랜**에 그대로 올릴 수 있습니다.

## API

| 메서드 | 경로 | 설명 |
| --- | --- | --- |
| GET | `/` | 상태 페이지(주소 열어서 확인용) |
| GET | `/api/health` | `{"ok": true, "service": "gecko-ranking", "breeders": N, "time": ...}` |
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

> ⚠️ Render **무료 플랜은 디스크가 영구적이지 않습니다.** 재배포·재시작 때 `ranking.db` 가
> 초기화될 수 있어요. 기록을 오래 남기려면 유료 디스크를 붙이고 `DATA_DIR` 을 그 경로로
> 바꾸세요(예: `/var/data`). 무료로는 첫 배포 후 잘 돌아가는 동안만 유지된다고 보면 됩니다.
> 또한 무료 인스턴스는 15분 미사용 시 잠들고, 첫 요청에 30~60초 걸릴 수 있습니다.
> 게임은 응답을 8초까지만 기다리고 실패하면 조용히 넘어가므로 플레이는 막히지 않습니다.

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

- `app.py` — API 전체(테이블 자동 생성)
- `requirements.txt` — flask, flask-cors, gunicorn
- `render.yaml` — Render Blueprint 정의
- `.gitignore` — DB·비밀값·캐시 제외

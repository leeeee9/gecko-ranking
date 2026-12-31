"""로컬 자기검사 — DATABASE_URL 없이 SQLite 모드로 API 4개를 확인한다.

    python selftest.py

Render 배포 후에는 같은 항목을 실제 주소로 확인한다:

    curl -s https://gecko-ranking.onrender.com/api/health
    curl -s https://gecko-ranking.onrender.com/api/rankings
"""
import json
import os
import sys
import tempfile

os.environ.pop("DATABASE_URL", None)
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="gecko-selftest-")

import app as A  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("ok   " if cond else "FAIL ") + name + (("  " + json.dumps(extra, ensure_ascii=False)) if extra else ""))
    if not cond:
        fails.append(name)


c = A.app.test_client()

h = c.get("/api/health").get_json()
check("health ok", h.get("ok") is True and h.get("storage") == "sqlite", h)

l = c.get("/api/load").get_json()
check("load empty + champion", l.get("rankings") == [] and l.get("champion", {}).get("breeder") == "@feedingncare", l.get("champion"))

r = c.post("/api/score", json={"breeder_name": "피딩앤케어", "promo_text": "특수동물케어분양",
                               "wave": 97, "score": 2955540, "mode": "normal", "skin": "none"}).get_json()
check("score insert", r.get("ok") is True and len(r.get("rankings", [])) == 1, r.get("rankings"))

r = c.post("/api/score", json={"breeder_name": "피딩앤케어", "promo_text": "특수동물케어분양",
                               "wave": 50, "score": 9999999, "mode": "hard", "skin": "ice"}).get_json()
row = (r.get("rankings") or [{}])[0]
check("lower wave keeps best (97 / 2,955,540 / normal)", row.get("best_wave") == 97 and row.get("best_score") == 2955540 and row.get("mode") == "normal", row)
check("promo/skin still refresh", row.get("skin") == "ice", row)

r = c.post("/api/score", json={"breeder_name": "피딩앤케어", "wave": 97, "score": 3000000, "mode": "hard"}).get_json()
row = (r.get("rankings") or [{}])[0]
check("same wave + higher score updates (mode hard)", row.get("best_wave") == 97 and row.get("best_score") == 3000000 and row.get("mode") == "hard", row)

r = c.post("/api/score", json={"breeder_name": "테스트브리더", "promo_text": "검증", "wave": 12, "score": 345000}).get_json()
rows = r.get("rankings", [])
check("second breeder + sort", len(rows) == 2 and rows[0]["breeder_name"] == "피딩앤케어" and rows[1]["best_wave"] == 12, rows)

check("missing breeder -> 400", c.post("/api/score", json={}).status_code == 400)
check("name length capped at 24", c.post("/api/score", json={"breeder_name": "x" * 40, "wave": 1, "score": 1}).get_json()["rankings"][-1]["breeder_name"] == "x" * A.MAX_NAME)
check("unknown path -> 404 json", c.get("/api/nope").status_code == 404)
check("rankings list endpoint", isinstance(c.get("/api/rankings").get_json().get("rankings"), list))

# ---- v2.2.6 — GET /api/app-version?app=mealworm|gecko (공용 업데이트 팝업) ----
APP_ENV_KEYS = [
    "MEALWORM_LATEST_CODE", "MEALWORM_LATEST_NAME", "MEALWORM_MIN_CODE", "MEALWORM_FORCE_UPDATE",
    "MEALWORM_UPDATE_MSG", "MEALWORM_UPDATE_TITLE",
    "GECKO_LATEST_CODE", "GECKO_LATEST_NAME", "GECKO_MIN_CODE", "GECKO_FORCE_UPDATE",
    "GECKO_UPDATE_MSG", "GECKO_UPDATE_TITLE",
]
for _k in APP_ENV_KEYS:
    os.environ.pop(_k, None)

av = c.get("/api/app-version?app=mealworm")
mw = av.get_json()
check("app-version mealworm 200 + defaults", av.status_code == 200 and mw.get("ok") is True and mw.get("app") == "mealworm"
      and mw.get("latest_version_code") == 22 and mw.get("latest_version_name") == "2.2.5"
      and mw.get("min_supported_version_code") == 1 and mw.get("force_update") is False
      and mw.get("title") == "새 버전이 나왔어요!"
      and mw.get("message") == "더 안정적이고 편해진 최신 버전으로 업데이트해 주세요."
      and mw.get("store_url") == "https://play.google.com/store/apps/details?id=com.feedingncare.geckomorph", mw)

av = c.get("/api/app-version?app=gecko")
gk = av.get_json()
check("app-version gecko 200 + defaults (2 / 2.1)", av.status_code == 200 and gk.get("ok") is True and gk.get("app") == "gecko"
      and gk.get("latest_version_code") == 2 and gk.get("latest_version_name") == "2.1"
      and gk.get("min_supported_version_code") == 1 and gk.get("force_update") is False
      and gk.get("store_url") == "https://play.google.com/store/apps/details?id=com.feedingncare.geckodefense", gk)

av = c.get("/api/app-version?app=MealWorm")
check("app-version app is case-insensitive", av.status_code == 200 and av.get_json().get("app") == "mealworm", av.get_json())

check("app-version unknown app -> 400", c.get("/api/app-version?app=unknown").status_code == 400)
check("app-version missing app -> 400", c.get("/api/app-version").status_code == 400)
check("app-version unknown app json ok=false", c.get("/api/app-version?app=unknown").get_json().get("ok") is False)

# 환경변수 즉시 조정 — mealworm
os.environ["MEALWORM_LATEST_CODE"] = "23"
os.environ["MEALWORM_LATEST_NAME"] = "2.2.6"
os.environ["MEALWORM_MIN_CODE"] = "23"
os.environ["MEALWORM_FORCE_UPDATE"] = "true"
os.environ["MEALWORM_UPDATE_MSG"] = "중요 수정이 있어요. 업데이트해 주세요."
mw2 = c.get("/api/app-version?app=mealworm").get_json()
check("app-version mealworm env override", mw2.get("latest_version_code") == 23 and mw2.get("latest_version_name") == "2.2.6"
      and mw2.get("min_supported_version_code") == 23 and mw2.get("force_update") is True
      and mw2.get("message") == "중요 수정이 있어요. 업데이트해 주세요.", mw2)
check("app-version env isolation (gecko untouched)", c.get("/api/app-version?app=gecko").get_json().get("latest_version_code") == 2)

# 환경변수 즉시 조정 — gecko + 잘못된 값은 기본값으로 폴백
os.environ["GECKO_LATEST_CODE"] = "abc"
os.environ["GECKO_FORCE_UPDATE"] = "maybe"
os.environ["GECKO_MIN_CODE"] = "5"  # latest(2) 보다 크면 latest 로 보정
gk2 = c.get("/api/app-version?app=gecko").get_json()
check("app-version gecko bad env -> default", gk2.get("latest_version_code") == 2 and gk2.get("force_update") is False, gk2)
check("app-version min_code clamped to latest", gk2.get("min_supported_version_code") == 2, gk2)
os.environ["GECKO_LATEST_CODE"] = "4"
os.environ["GECKO_LATEST_NAME"] = "3.0"
os.environ["GECKO_FORCE_UPDATE"] = "1"
os.environ["GECKO_MIN_CODE"] = "3"
os.environ["GECKO_UPDATE_MSG"] = "새 테라리움으로 업데이트!"
gk3 = c.get("/api/app-version?app=gecko").get_json()
check("app-version gecko env override", gk3.get("latest_version_code") == 4 and gk3.get("latest_version_name") == "3.0"
      and gk3.get("min_supported_version_code") == 3 and gk3.get("force_update") is True
      and gk3.get("message") == "새 테라리움으로 업데이트!", gk3)

for _k in APP_ENV_KEYS:
    os.environ.pop(_k, None)
check("app-version env cleared -> defaults back", c.get("/api/app-version?app=mealworm").get_json().get("latest_version_code") == 22
      and c.get("/api/app-version?app=mealworm").get_json().get("force_update") is False)

# 기존 엔드포인트 무변경(회귀 확인)
check("existing endpoints intact after app-version", c.get("/api/health").status_code == 200
      and c.get("/api/rankings").status_code == 200
      and c.get("/api/community/health").status_code == 200)

print("\n%d개 실패" % len(fails) if fails else "\n전부 통과")
sys.exit(1 if fails else 0)

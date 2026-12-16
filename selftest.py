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

print("\n%d개 실패" % len(fails) if fails else "\n전부 통과")
sys.exit(1 if fails else 0)

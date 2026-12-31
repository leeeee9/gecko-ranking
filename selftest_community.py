"""로컬 자기검사 — v2.2.1 커뮤니티 API (DATABASE_URL 없이 SQLite 모드).

    python selftest_community.py

Render 배포 후에는 같은 항목을 실제 주소로 호출해 확인한다.
"""
import base64
import json
import os
import sys
import tempfile
import time

os.environ.pop("DATABASE_URL", None)
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="gecko-community-selftest-")

import app as A  # noqa: E402
import community as CM  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("ok   " if cond else "FAIL ") + name + (("  " + json.dumps(extra, ensure_ascii=False)) if extra else ""))
    if not cond:
        fails.append(name)


c = A.app.test_client()


def ip(n):
    """테스트별 독립 IP — rate limit · PIN 잠금을 서로 섞지 않는다."""
    return {"X-Forwarded-For": "10.77.0.%d" % n}


# ---- health ----
h = c.get("/api/community/health").get_json()
check("community health " + CM.VERSION, h.get("ok") is True and h.get("storage") == "sqlite" and h.get("version") == CM.VERSION, h)
check("health has report/hide count fields", all(k in h for k in ("auto_hidden_count_24h", "pending_reports_count", "stats_ok"))
      and h.get("auto_hidden_count_24h") is not None and h.get("pending_reports_count") is not None, {k: h.get(k) for k in ("auto_hidden_count_24h", "pending_reports_count", "stats_ok")})
check("health boards order sale→supplies→qna→showcase", h.get("boards") == ["sale", "supplies", "qna", "showcase"], h.get("boards"))

# ---- seeds ----
lst = c.get("/api/community/posts?board=all").get_json()
posts = lst.get("posts", [])
check("seed posts >= 8", len(posts) >= 8 and lst.get("total") == len(posts), {"total": lst.get("total")})
boards = {p["board"] for p in posts}
check("seeds cover all 4 boards (qna 통합 후)", boards == {"sale", "supplies", "qna", "showcase"}, sorted(boards))
check("legacy morph_q never exposed (mapped to qna)", all(p["board"] not in ("morph_q", "care_qna") for p in posts))
check("seeds newest first", all(posts[i]["createdAt"] >= posts[i + 1]["createdAt"] for i in range(len(posts) - 1)))
sale_seeds = [p for p in posts if p["board"] == "sale"]
check("sale seeds are notice tone (예시)", all("예시" in (p["priceText"] + p["title"] + p["body"]) for p in sale_seeds))
check("posts have likeCount/liked/offerCount defaults", all(p.get("likeCount") == 0 and p.get("liked") is False and p.get("offerCount") == 0 for p in posts))
check("list posts never include contactInfo", all(p.get("contactInfo", "") == "" for p in posts))

for b in ("sale", "supplies", "qna", "showcase"):
    r = c.get("/api/community/posts?board=" + b).get_json()
    check("board filter " + b, r.get("ok") and r["posts"] and all(p["board"] == b for p in r["posts"]))
# 구 v2.2.0 코드 호환 — morph_q / care_qna 는 qna 로 통합 조회
r_legacy = c.get("/api/community/posts?board=morph_q").get_json()
r_qna = c.get("/api/community/posts?board=qna").get_json()
check("legacy board=morph_q maps to qna", r_legacy.get("ok") and r_legacy["total"] == r_qna["total"] and r_legacy["total"] >= 4, {"legacy": r_legacy.get("total"), "qna": r_qna.get("total")})
check("legacy board=care_qna accepted", c.get("/api/community/posts?board=care_qna").status_code == 200)
check("bad board -> 400", c.get("/api/community/posts?board=nope").status_code == 400)
check("bad sort -> 400", c.get("/api/community/posts?sort=nope").status_code == 400)

# detail + seed comments
d = c.get("/api/community/posts/seed-morph-q-01").get_json()
check("seed detail + comments", d.get("ok") and len(d.get("comments", [])) == 2, [x["nickname"] for x in d.get("comments", [])])
check("seed detail board mapped to qna", d["post"]["board"] == "qna", d["post"]["board"])
check("unknown detail -> 404", c.get("/api/community/posts/nope").status_code == 404)

# ---- validation (기본) ----
dev1 = "device-test-aaaa-0001"
dev2 = "device-test-bbbb-0002"
dev3 = "device-test-cccc-0003"
dev4 = "device-test-dddd-0004"
dev5 = "device-test-eeee-0005"
valid = {"board": "qna", "title": "테스트 질문", "body": "본문입니다", "nickname": "", "pin": "1234", "deviceId": dev1}
r = c.post("/api/community/posts", json={**valid, "pin": "12"}).get_json()
check("bad pin -> 400", r.get("ok") is False and r.get("error") == "pin_required", r)
r = c.post("/api/community/posts", json={**valid, "board": "nope"}).get_json()
check("bad board -> 400", r.get("error") == "bad_board", r)
r = c.post("/api/community/posts", json={**valid, "title": "시발 최저가 대량판매"}).get_json()
check("banned word -> 400", r.get("error") == "banned_word", r)
r = c.post("/api/community/posts", json={**valid, "contactUrl": "javascript:alert(1)"}).get_json()
check("bad contactUrl -> 400", r.get("error") == "bad_contact_url", r)
big = base64.b64encode(b"\xff\xd8" + b"0" * (301 * 1024)).decode()
r = c.post("/api/community/posts", json={**valid, "title": "큰 사진", "imageBase64": big, "deviceId": dev2}, headers=ip(102)).get_json()
check("image > 300KB -> 400", r.get("error") == "bad_image", r)

jpeg = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xe0" + b"x" * 1200).decode()

# ---- v2.2.1 분양/용품 필수값 ----
sale_base = {
    "board": "sale", "title": "테스트 개인 분양", "body": "분양 테스트 본문", "nickname": "  ",
    "pin": "4321", "deviceId": dev2, "priceText": "100,000원", "morphSummary": "릴리화이트 · 암",
    "contactUrl": "https://band.us/@feedingncare", "region": "경기 의정부",
    "contactInfo": "오픈채팅 https://open.kakao.com/o/test", "priceKrw": 100000,
    "acceptOffers": True, "imageBase64": jpeg,
}
r = c.post("/api/community/posts", json={**{k: v for k, v in sale_base.items() if k != "imageBase64"}}).get_json()
check("sale without photo -> image_required", r.get("error") == "image_required", r)
r = c.post("/api/community/posts", json={**sale_base, "region": ""}).get_json()
check("sale without region -> region_required", r.get("error") == "region_required", r)
r = c.post("/api/community/posts", json={**sale_base, "contactInfo": "", "contactUrl": ""}).get_json()
check("sale without contact -> contact_required", r.get("error") == "contact_required", r)
r = c.post("/api/community/posts", json={**sale_base, "priceKrw": "십만원"}).get_json()
check("sale bad priceKrw -> bad_price", r.get("error") == "bad_price", r)

r = c.post("/api/community/posts", json=sale_base, headers=ip(103))
p = r.get_json()
check("create sale post 201", r.status_code == 201 and p.get("ok") is True, p.get("error"))
sale_id = p.get("post", {}).get("id", "")
check("sale post fields", p["post"]["board"] == "sale" and p["post"]["priceKrw"] == 100000 and p["post"]["acceptOffers"] is True
      and p["post"]["tradeStatus"] == "open" and p["post"]["region"] == "경기 의정부" and p["post"]["offerCount"] == 0
      and p["post"]["contactInfo"].startswith("오픈채팅"), {k: p["post"].get(k) for k in ("priceKrw", "acceptOffers", "tradeStatus", "region", "offerCount")})
check("blank nickname -> 익명 브리더", p["post"]["nickname"] == "익명 브리더", p["post"]["nickname"])
check("image count 1 + hasImage", p["post"]["imageCount"] == 1 and p["post"]["hasImage"], p["post"].get("imageUrls"))
check("create response does not expose pin_hash", "pin_hash" not in p["post"] and "pinHash" not in p["post"])
img = c.get("/api/community/posts/%s/image/0" % sale_id)
check("image endpoint serves jpeg", img.status_code == 200 and img.data[:2] == b"\xff\xd8" and img.mimetype == "image/jpeg")

# 목록 비노출 vs 상세 노출
listed = next(x for x in c.get("/api/community/posts?board=sale").get_json()["posts"] if x["id"] == sale_id)
check("LIST hides contactInfo", listed.get("contactInfo", "") == "", listed.get("contactInfo"))
detail = c.get("/api/community/posts/%s?deviceId=%s" % (sale_id, dev2)).get_json()["post"]
check("DETAIL includes contactInfo + mine", detail.get("contactInfo", "").startswith("오픈채팅") and detail["mine"] is True)
check("GET detail has no offer list/memo/contact leak",
      "offers" not in c.get("/api/community/posts/%s" % sale_id).get_json()
      and "priceOffers" not in c.get("/api/community/posts/%s" % sale_id).get_json())
check("raw device_id never exposed", all("deviceId" not in x and "device_id" not in x for x in c.get("/api/community/posts?board=all").get_json()["posts"]))

# cooldown
r = c.post("/api/community/posts", json={**valid, "deviceId": dev2, "title": "두번째 글"}, headers=ip(103))
check("30s cooldown -> 429", r.status_code == 429 and r.get_json().get("error") == "cooldown", r.get_json())

# supplies 필수값 (별도 기기)
import sqlite3  # noqa: E402
conn = sqlite3.connect(CM.DB_PATH)
conn.execute("UPDATE community_posts SET created_at = created_at - 120000 WHERE id = ?", (sale_id,))
conn.commit()
conn.close()
sup = {
    "board": "supplies", "title": "엑소테라 3030 유리 사육장", "body": "중고 용품 팝니다", "pin": "5555",
    "deviceId": dev3, "region": "서울", "contactInfo": "인스타 DM @feedingncare", "imageBase64": jpeg,
    "priceKrw": 30000, "itemCondition": "used", "acceptOffers": False,
}
r = c.post("/api/community/posts", json={k: v for k, v in sup.items() if k != "itemCondition"}).get_json()
check("supplies without condition -> condition_required", r.get("error") == "condition_required", r)
r = c.post("/api/community/posts", json={k: v for k, v in sup.items() if k != "priceKrw"}).get_json()
check("supplies without priceKrw -> price_required", r.get("error") == "price_required", r)
r = c.post("/api/community/posts", json={**sup, "itemCondition": "broken"}).get_json()
check("supplies bad condition -> bad_condition", r.get("error") == "bad_condition", r)
r = c.post("/api/community/posts", json={**sup, "priceKrw": 0}, headers=ip(104))
sup_post = r.get_json().get("post", {})
check("supplies free(0원) accepted 201", r.status_code == 201 and sup_post.get("priceKrw") == 0 and sup_post.get("itemCondition") == "used", r.get_json().get("error"))
sup_id = sup_post.get("id", "")

# legacy v2.2.0 클라이언트의 morph_q 쓰기 → qna 로 저장
conn = sqlite3.connect(CM.DB_PATH)
conn.execute("UPDATE community_posts SET created_at = created_at - 120000 WHERE device_id IN (?, ?, ?)", (dev2, dev3, dev1))
conn.commit()
conn.close()
r = c.post("/api/community/posts", json={**valid, "board": "morph_q", "deviceId": dev4, "title": "구 클라이언트 질문"}, headers=ip(105))
check("legacy board=morph_q write accepted → qna", r.status_code == 201 and r.get_json()["post"]["board"] == "qna", r.get_json().get("error"))
r = c.post("/api/community/posts", json={**valid, "board": "care_qna", "deviceId": dev4, "title": "구 클라이언트 케어 질문"}, headers=ip(106))
conn = sqlite3.connect(CM.DB_PATH)
conn.execute("UPDATE community_posts SET created_at = created_at - 120000 WHERE device_id = ?", (dev4,))
conn.commit()
conn.close()
r2 = c.post("/api/community/posts", json={**valid, "board": "care_qna", "deviceId": dev4, "title": "구 클라이언트 케어 질문"}, headers=ip(106))
check("legacy board=care_qna write accepted → qna", r2.status_code == 201 and r2.get_json()["post"]["board"] == "qna", r2.get_json().get("error"))

# ---- 좋아요 토글 + 인기순 ----
r = c.post("/api/community/posts/%s/like" % sup_id, json={"deviceId": dev1}, headers=ip(1)).get_json()
check("like toggle ON", r.get("ok") and r.get("liked") is True and r.get("like_count") == 1 and r.get("likeCount") == 1, r)
r = c.post("/api/community/posts/%s/like" % sup_id, json={"deviceId": dev2}, headers=ip(2)).get_json()
check("like second device -> count 2", r.get("liked") is True and r.get("like_count") == 2, r)
r = c.post("/api/community/posts/%s/like" % sup_id, json={"deviceId": dev1}, headers=ip(1)).get_json()
check("like toggle OFF", r.get("liked") is False and r.get("like_count") == 1, r)
d = c.get("/api/community/posts/%s?deviceId=%s" % (sup_id, dev1)).get_json()["post"]
check("detail liked flag for liker=false, count 1", d.get("liked") is False and d.get("likeCount") == 1, {"liked": d.get("liked"), "likeCount": d.get("likeCount")})
d = c.get("/api/community/posts/%s?deviceId=%s" % (sup_id, dev2)).get_json()["post"]
check("detail liked flag for dev2=true", d.get("liked") is True and d.get("likeCount") == 1)
check("like unknown post -> 404", c.post("/api/community/posts/nope/like", json={"deviceId": dev1}, headers=ip(1)).status_code == 404)
check("like bad device -> 400", c.post("/api/community/posts/%s/like" % sup_id, json={"deviceId": "x"}, headers=ip(1)).status_code == 400)

# 인기순: sup_id(좋아요 1) 가 좋아요 0 인 글보다 먼저
pop = c.get("/api/community/posts?board=all&sort=popular&deviceId=%s" % dev2, headers=ip(2)).get_json()
ids = [x["id"] for x in pop.get("posts", [])]
check("popular sort puts most-liked first", pop.get("sort") == "popular" and ids and ids[0] == sup_id and pop["posts"][0]["likeCount"] == 1, ids[:3])
lat = c.get("/api/community/posts?board=all&sort=latest").get_json()
ids_lat = [x["id"] for x in lat["posts"]]
check("latest sort is newest first (not popular order)", ids_lat[0] != sup_id, ids_lat[:2])
# 인기순 14일 필터: 15일 전 글이 좋아요가 많아도 제외
conn = sqlite3.connect(CM.DB_PATH)
conn.execute("UPDATE community_posts SET like_count = 99, created_at = created_at - ? WHERE id = 'seed-showcase-01'", (20 * 24 * 3600 * 1000,))
conn.commit()
conn.close()
pop2 = c.get("/api/community/posts?board=all&sort=popular").get_json()
check("popular excludes posts older than 14 days", all(x["id"] != "seed-showcase-01" for x in pop2["posts"]), [x["id"] for x in pop2["posts"]][:3])
conn = sqlite3.connect(CM.DB_PATH)
conn.execute("UPDATE community_posts SET like_count = 0, created_at = created_at + ? WHERE id = 'seed-showcase-01'", (20 * 24 * 3600 * 1000,))
conn.commit()
conn.close()

# 좋아요 rate limit — 같은 IP+UUID 분당 30회
rl_dev = "device-ratelimit-0001"
rl_ok = True
for i in range(30):
    rr = c.post("/api/community/posts/%s/like" % sup_id, json={"deviceId": rl_dev}, headers=ip(50))
    if rr.status_code != 200:
        rl_ok = False
        break
r31 = c.post("/api/community/posts/%s/like" % sup_id, json={"deviceId": rl_dev}, headers=ip(50))
check("like 30/min allowed, 31st -> 429 rate_limited + Retry-After", rl_ok and r31.status_code == 429 and r31.get_json().get("error") == "rate_limited" and int(r31.headers.get("Retry-After", "0")) >= 1, {"code": r31.status_code, "body": r31.get_json(), "ra": r31.headers.get("Retry-After")})
# 다른 IP 는 영향 없음
check("like rate limit is per IP+UUID (other IP ok)", c.post("/api/community/posts/%s/like" % sup_id, json={"deviceId": rl_dev}, headers=ip(51)).status_code == 200)

# ---- 가격 제안하기 ----
off_headers = ip(10)
r = c.post("/api/community/posts/%s/offers" % sale_id, json={"deviceId": dev1, "offerPriceKrw": 60000, "memo": "네고", "contactInfo": "오픈채팅 @a"}, headers=ip(11)).get_json()
check("offer below 70% -> offer_too_low", r.get("error") == "offer_too_low" and "70,000" in (r.get("message") or ""), r)
r = c.post("/api/community/posts/%s/offers" % sale_id, json={"deviceId": dev1, "offerPriceKrw": 70000, "memo": "제안1", "contactInfo": "오픈채팅 @a"}, headers=ip(11))
o1 = r.get_json()
check("offer at 70% -> 201 offerCount 1", r.status_code == 201 and o1.get("ok") and o1.get("offerCount") == 1 and o1.get("minOfferKrw") == 70000 and o1.get("updated") is False, o1)
r = c.post("/api/community/posts/%s/offers" % sale_id, json={"deviceId": dev1, "offerPriceKrw": 80000, "memo": "제안1 수정", "contactInfo": "오픈채팅 @a"}, headers=ip(11))
o1b = r.get_json()
check("same offerer updates (1인 1건) -> offerCount stays 1", r.status_code == 200 and o1b.get("updated") is True and o1b.get("offerCount") == 1, o1b)
r = c.post("/api/community/posts/%s/offers" % sale_id, json={"deviceId": dev2, "offerPriceKrw": 75000, "memo": "제안2", "contactInfo": "인스타 DM @b"}, headers=ip(12))
o2 = r.get_json()
check("second offerer -> offerCount 2", r.status_code == 201 and o2.get("offerCount") == 2, o2)
check("offer without contact -> contact_required",
      c.post("/api/community/posts/%s/offers" % sale_id, json={"deviceId": dev3, "offerPriceKrw": 90000, "contactInfo": ""}, headers=ip(13)).get_json().get("error") == "contact_required")
check("offer on offers-closed post -> offers_closed",
      c.post("/api/community/posts/%s/offers" % sup_id, json={"deviceId": dev1, "offerPriceKrw": 30000, "contactInfo": "DM"}, headers=ip(14)).get_json().get("error") == "offers_closed")
check("offer on free post (price 0) has no floor",
      c.post("/api/community/posts/%s/offers" % sup_id, json={"deviceId": dev1, "offerPriceKrw": 1000, "contactInfo": "DM"}, headers=ip(14)).get_json().get("error") == "offers_closed")
qna_seed = c.post("/api/community/posts", json={**valid, "deviceId": dev5, "title": "제안 불가 게시판"}, headers=ip(15)).get_json()["post"]["id"]
check("offer on qna board -> offers_not_allowed",
      c.post("/api/community/posts/%s/offers" % qna_seed, json={"deviceId": dev3, "offerPriceKrw": 1000, "contactInfo": "DM"}, headers=ip(16)).get_json().get("error") == "offers_not_allowed")

# GET 응답에는 offerCount 만 — 금액·메모·연락처 누출 없음
det_raw = c.get("/api/community/posts/%s" % sale_id).get_data(as_text=True)
check("GET detail shows offerCount=2 only (no offer amounts/memos)", '"offerCount":2' in det_raw.replace(" ", "") and "제안1 수정" not in det_raw and "인스타 DM @b" not in det_raw and '"offers"' not in det_raw)
lst_raw = c.get("/api/community/posts?board=sale").get_data(as_text=True)
check("GET list offers no amounts/memos", "제안1" not in lst_raw and "인스타 DM @b" not in lst_raw and '"offers"' not in lst_raw)

# offers/list — PIN 필요
r = c.post("/api/community/posts/%s/offers/list" % sale_id, json={"pin": "0000"}, headers=ip(20))
check("offers/list wrong pin -> 403 pin_mismatch", r.status_code == 403 and r.get_json().get("error") == "pin_mismatch" and r.get_json().get("attemptsLeft") == 4, r.get_json())
r = c.post("/api/community/posts/%s/offers/list" % sale_id, json={"pin": "4321"}, headers=ip(20))
ol = r.get_json()
check("offers/list right pin -> 2 offers", r.status_code == 200 and ol.get("ok") and len(ol.get("offers", [])) == 2 and ol.get("minOfferKrw") == 70000, ol)
prices = sorted(x["offerPriceKrw"] for x in ol.get("offers", []))
check("offers list has sorted amounts 75000/80000 & offererKey hash (no raw uuid)",
      prices == [75000, 80000] and all(len(x["offererKey"]) == 16 and x["offererKey"] != dev1 and x["offererKey"] != dev2 for x in ol["offers"]), prices)
check("offers/list bad pin format -> 400 pin_required",
      c.post("/api/community/posts/%s/offers/list" % sale_id, json={"pin": "12"}, headers=ip(20)).status_code == 400)

# PIN 브루트포스 — 게시글 + IP 별 5회 실패 → 15분 잠금 (성공 응답 전에 잠금 확인)
t0 = time.time()
for i in range(4):
    rr = c.post("/api/community/posts/%s/offers/list" % sale_id, json={"pin": "9999"}, headers=ip(30))
    assert rr.status_code == 403, rr.status_code
r5 = c.post("/api/community/posts/%s/offers/list" % sale_id, json={"pin": "9999"}, headers=ip(30))
elapsed = time.time() - t0
check("5th wrong pin -> 423 pin_locked", r5.status_code == 423 and r5.get_json().get("error") == "pin_locked", r5.get_json())
check("wrong pin delays ~300ms each (>=1.2s for 4)", elapsed >= 1.2, round(elapsed, 2))
r6 = c.post("/api/community/posts/%s/offers/list" % sale_id, json={"pin": "4321"}, headers=ip(30))
check("locked even with right pin -> 423 (same post+IP)", r6.status_code == 423 and r6.get_json().get("error") == "pin_locked", r6.get_json())
check("other IP not locked (right pin -> 200)", c.post("/api/community/posts/%s/offers/list" % sale_id, json={"pin": "4321"}, headers=ip(31)).status_code == 200)
check("lock also applies to status endpoint (same post+IP)", c.post("/api/community/posts/%s/status" % sale_id, json={"pin": "4321", "tradeStatus": "reserved"}, headers=ip(30)).status_code == 423)

# ---- 거래 상태 변경 (작성자 PIN) ----
r = c.post("/api/community/posts/%s/status" % sale_id, json={"pin": "4321", "tradeStatus": "reserved"}, headers=ip(40))
st = r.get_json()
check("trade status reserved -> 200", r.status_code == 200 and st.get("ok") and st.get("tradeStatus") == "reserved" and st["post"]["tradeStatus"] == "reserved", st.get("error"))
check("trade status wrong pin -> 403", c.post("/api/community/posts/%s/status" % sale_id, json={"pin": "1111", "tradeStatus": "done"}, headers=ip(40)).status_code == 403)
check("trade status bad value -> 400", c.post("/api/community/posts/%s/status" % sale_id, json={"pin": "4321", "tradeStatus": "nope"}, headers=ip(40)).get_json().get("error") == "bad_trade_status")
r = c.post("/api/community/posts/%s/status" % sale_id, json={"pin": "4321", "tradeStatus": "done"}, headers=ip(41))
check("trade status done -> 200", r.status_code == 200 and r.get_json()["post"]["tradeStatus"] == "done")
check("done post rejects new offers -> trade_done",
      c.post("/api/community/posts/%s/offers" % sale_id, json={"deviceId": dev3, "offerPriceKrw": 90000, "contactInfo": "DM"}, headers=ip(42)).get_json().get("error") == "trade_done")
c.post("/api/community/posts/%s/status" % sale_id, json={"pin": "4321", "tradeStatus": "open"}, headers=ip(43))

# ---- sale 1일 1건 (같은 기기 dev2 는 이미 오늘 sale 1건) ----
r = c.post("/api/community/posts", json={**sale_base, "title": "두번째 분양"}, headers=ip(44))
check("sale daily limit -> 429", r.status_code == 429 and r.get_json().get("error") == "sale_daily_limit", r.get_json())

# ---- 중복 글 도배 ----
conn = sqlite3.connect(CM.DB_PATH)
conn.execute("UPDATE community_posts SET created_at = created_at - 120000 WHERE device_id IN (?, ?, ?)", (dev4, dev5, dev2))
conn.commit()
conn.close()
r = c.post("/api/community/posts", json={**valid, "board": "qna", "deviceId": dev4, "title": "구 클라이언트 질문"}, headers=ip(107))
check("duplicate post -> 409", r.status_code == 409 and r.get_json().get("error") == "duplicate_post", r.get_json())

# ---- comments ----
r = c.post("/api/community/posts/%s/comments" % sale_id, json={"body": "댓글입니다", "nickname": "테스터", "pin": "1111", "deviceId": dev3})
cm = r.get_json()
check("comment create 201", r.status_code == 201 and cm.get("ok") is True, cm.get("error"))
cid = cm.get("comment", {}).get("id", "")
r = c.post("/api/community/posts/%s/comments" % sale_id, json={"body": "시발", "pin": "1111", "deviceId": dev4})
check("comment banned word -> 400", r.status_code == 400 and r.get_json().get("error") == "banned_word")
r = c.post("/api/community/posts/%s/comments" % sale_id, json={"body": "두번째 댓글", "pin": "1111", "deviceId": dev3})
check("comment cooldown -> 429", r.status_code == 429)
r = c.delete("/api/community/comments/%s" % cid, json={"pin": "9999"}, headers=ip(45))
check("comment delete wrong pin -> 403", r.status_code == 403)
d = c.get("/api/community/posts/%s?deviceId=%s" % (sale_id, dev3)).get_json()
check("detail commentCount=1 and mine", d["post"]["commentCount"] == 1 and d["comments"][0]["mine"] is True, d["post"]["commentCount"])
check("authorActivity >= 1", d["post"]["authorActivity"] >= 1, d["post"]["authorActivity"])
r = c.delete("/api/community/comments/%s" % cid, json={"pin": "1111"}, headers=ip(45))
check("comment delete ok (pbkdf2 pin)", r.status_code == 200 and r.get_json().get("ok") is True)
check("comment gone", c.get("/api/community/posts/%s" % sale_id).get_json()["post"]["commentCount"] == 0)

# ---- reports: 3 distinct devices auto hide ----
r = c.post("/api/community/reports", json={"targetType": "post", "targetId": qna_seed, "deviceId": dev1, "reason": "스팸"}).get_json()
check("report 1 not hidden", r.get("ok") and r.get("reportCount") == 1 and r.get("autoHidden") is False, r)
r = c.post("/api/community/reports", json={"targetType": "post", "targetId": qna_seed, "deviceId": dev1, "reason": "또"}).get_json()
check("same device report dedupe", r.get("reportCount") == 1, r)
r = c.post("/api/community/reports", json={"targetType": "post", "targetId": qna_seed, "deviceId": dev3, "reason": "스팸"}).get_json()
check("report 2 not hidden", r.get("reportCount") == 2 and r.get("autoHidden") is False, r)
r = c.post("/api/community/reports", json={"targetType": "post", "targetId": qna_seed, "deviceId": dev4, "reason": "스팸"}).get_json()
check("report 3 -> autoHidden", r.get("reportCount") == 3 and r.get("autoHidden") is True and r.get("hidden") is True, r)
check("hidden post excluded from list", all(p["id"] != qna_seed for p in c.get("/api/community/posts?board=all").get_json()["posts"]))
check("hidden post detail 404", c.get("/api/community/posts/%s" % qna_seed).status_code == 404)

# ---- block: hide author's posts from blocker (공개용 authorKey 로 지정) ----
feed_key = next(p["authorKey"] for p in posts if p["nickname"] == "피딩앤케어")
check("authorKey is 16-char hash (not raw device id)", len(feed_key) == 16 and feed_key != CM.SEED_AUTHOR_FEED, feed_key)
r = c.post("/api/community/blocks", json={"blockerDeviceId": dev1, "blockedAuthorKey": feed_key}).get_json()
check("block ok", r.get("ok") is True, r)
lst_blocked = c.get("/api/community/posts?board=all&deviceId=%s" % dev1).get_json()["posts"]
check("blocked author posts excluded", all(p["nickname"] != "피딩앤케어" for p in lst_blocked))
lst_other = c.get("/api/community/posts?board=all&deviceId=%s" % dev2).get_json()["posts"]
check("block does not affect other device", any(p["nickname"] == "피딩앤케어" for p in lst_other))
check("self block rejected", c.post("/api/community/blocks", json={"blockerDeviceId": dev1, "blockedAuthorKey": CM.author_key(dev1)}).status_code == 400)

# ---- delete post (PBKDF2 PIN + 잠금) ----
r = c.post("/api/community/posts", json={**valid, "deviceId": dev5, "title": "삭제 테스트"}, headers=ip(60))
del_id = r.get_json()["post"]["id"]
r = c.delete("/api/community/posts/%s" % del_id, json={"pin": "0000"}, headers=ip(61))
check("delete post wrong pin -> 403 pin_mismatch", r.status_code == 403 and r.get_json().get("error") == "pin_mismatch", r.get_json())
r = c.delete("/api/community/posts/%s" % del_id, json={"pin": "1234", "deviceId": dev5}, headers=ip(61))
check("delete post ok", r.status_code == 200 and r.get_json().get("ok") is True)
check("deleted post gone", c.get("/api/community/posts/%s" % del_id).status_code == 404)

# delete post cleans likes/offers rows
conn = sqlite3.connect(CM.DB_PATH)
conn.execute("UPDATE community_posts SET created_at = created_at - 120000 WHERE device_id = ?", (dev2,))
conn.commit()
conn.close()
r = c.delete("/api/community/posts/%s" % sale_id, json={"pin": "4321", "deviceId": dev2}, headers=ip(62))
check("delete sale post with offers -> 200", r.status_code == 200 and r.get_json().get("ok") is True, r.get_json())
conn = sqlite3.connect(CM.DB_PATH)
left_offers = conn.execute("SELECT COUNT(*) FROM price_offers WHERE post_id = ?", (sale_id,)).fetchone()[0]
left_likes = conn.execute("SELECT COUNT(*) FROM post_likes WHERE post_id = ?", (sale_id,)).fetchone()[0]
conn.close()
check("delete post cleans offers & likes", left_offers == 0 and left_likes == 0, {"offers": left_offers, "likes": left_likes})

# ---- PIN 저장 형식 — PBKDF2 (옛 sha256 아님) + legacy 검증 호환 ----
conn = sqlite3.connect(CM.DB_PATH)
stored = conn.execute("SELECT pin_hash FROM community_posts WHERE id = '%s'" % sup_id).fetchone()[0]
conn.close()
check("stored pin is pbkdf2 sha256 format", stored.startswith("pbkdf2_sha256$120000$") and len(stored) > 80, stored[:40])
check("seed legacy sha256 pin still verifies (0000)", CM.verify_pin("0000", CM._legacy_pin_hash("0000")) is True and CM.verify_pin("1111", CM._legacy_pin_hash("0000")) is False)
check("verify_pin rejects pbkdf2 wrong pin", CM.verify_pin("1111", stored) is False and CM.verify_pin("5555", stored) is True)

# ================= v2.2.1-hardened: 전역 rate limit · health 집계 =================

# ---- (1) 단위: 슬라이딩 윈도우 consume + 다중 창 + cleanup ----
ok1, _ = CM.rate_limit_consume([("unit:rl:a", 2, 1000)])
ok2, _ = CM.rate_limit_consume([("unit:rl:a", 2, 1000)])
ok3, retry3 = CM.rate_limit_consume([("unit:rl:a", 2, 1000)])
check("rate_limit_consume: limit 2/1s -> 3rd blocked with retry>=1", ok1 and ok2 and (not ok3) and retry3 >= 1, retry3)
CM._rl_events["unit:rl:a"] = [t - 1001 for t in CM._rl_events["unit:rl:a"]]
ok4, _ = CM.rate_limit_consume([("unit:rl:a", 2, 1000)])
check("sliding window: allowed again after window passes", ok4 is True)
okA, _ = CM.rate_limit_consume([("unit:rl:b", 1, 60000), ("unit:rl:c", 1, 60000)])
okB, rB = CM.rate_limit_consume([("unit:rl:b", 1, 60000), ("unit:rl:c", 5, 60000)])
check("multi-window: blocked means nothing else is recorded", okA and (not okB) and len(CM._rl_events.get("unit:rl:c", [])) == 1 and rB >= 1, rB)
CM._rl_events["unit:rl:stale"] = [CM._now_ms() - 5000]
CM._rl_windows["unit:rl:stale"] = 1000
CM._rl_last_cleanup[0] = 0
CM._rl_cleanup_locked(CM._now_ms())
check("cleanup removes expired keys", "unit:rl:stale" not in CM._rl_events and "unit:rl:stale" not in CM._rl_windows)


def _shift_rl(key_part, delta_ms):
    """시간 경과를 흉내 — 해당 창의 이벤트 시각을 delta_ms 만큼 민다(음수=과거)."""
    for k in list(CM._rl_events.keys()):
        if key_part in k:
            CM._rl_events[k] = [t + delta_ms for t in CM._rl_events[k]]


# ---- (2) 글쓰기: IP/기기당 분당 5건 · 시간당 20건 ----
prl_ip = ip(80)
post_rl_devs = ["device-postrl-000%d" % i for i in range(6)]
st = []
for i in range(5):
    rr = c.post("/api/community/posts", json={**valid, "deviceId": post_rl_devs[i], "title": "분당 제한 테스트 %d" % i, "body": "본문 %d" % i}, headers=prl_ip)
    st.append(rr.status_code)
r6 = c.post("/api/community/posts", json={**valid, "deviceId": post_rl_devs[5], "title": "분당 제한 테스트 6", "body": "본문 6"}, headers=prl_ip)
check("post rate limit: 5 posts/min allowed", st == [201] * 5, st)
check("post 6th in a minute -> 429 rate_limited + Retry-After", r6.status_code == 429 and r6.get_json().get("error") == "rate_limited" and int(r6.headers.get("Retry-After", "0")) >= 1 and r6.get_json().get("retryAfterSec", 0) >= 1, {"s": r6.status_code, "b": r6.get_json(), "ra": r6.headers.get("Retry-After")})
check("post rate limit IP keyed: other IP+device unaffected", c.post("/api/community/posts", json={**valid, "deviceId": "device-postrl-other", "title": "다른 IP 글", "body": "본문"}, headers=ip(81)).status_code == 201)
for i in range(4):
    c.post("/api/community/posts", json={**valid, "deviceId": post_rl_devs[0], "title": "기기 제한 %d" % i, "body": "본문"}, headers=ip(82 + i))
rd = c.post("/api/community/posts", json={**valid, "deviceId": post_rl_devs[0], "title": "기기 제한 5", "body": "본문"}, headers=ip(86))
check("post rate limit per device: 6th from same device (fresh IP) -> 429", rd.status_code == 429 and rd.get_json().get("error") == "rate_limited" and int(rd.headers.get("Retry-After", "0")) >= 1, rd.get_json())

hr_ip = ip(90)
hr_devs = ["device-posthr-%04d" % i for i in range(21)]
hr_st = []
for i in range(20):
    if i and i % 5 == 0:
        _shift_rl("post:ip:10.77.0.90:1m", -61000)  # 분당 창만 1분 지난 것처럼
    rr = c.post("/api/community/posts", json={**valid, "deviceId": hr_devs[i], "title": "시간 제한 %d" % i, "body": "본문 %d" % i}, headers=hr_ip)
    hr_st.append(rr.status_code)
_shift_rl("post:ip:10.77.0.90:1m", -61000)
r21 = c.post("/api/community/posts", json={**valid, "deviceId": hr_devs[20], "title": "시간 제한 21", "body": "본문"}, headers=hr_ip)
check("post hourly: 20/hour allowed (minute window aged)", hr_st == [201] * 20, hr_st)
check("post 21st in an hour -> 429 + Retry-After >= 60", r21.status_code == 429 and r21.get_json().get("error") == "rate_limited" and int(r21.headers.get("Retry-After", "0")) >= 60, {"b": r21.get_json(), "ra": r21.headers.get("Retry-After")})

# ---- (3) 댓글: IP/기기당 분당 10건 ----
com_ip = ip(110)
com_devs = ["device-comrl-%04d" % i for i in range(11)]
com_st = [c.post("/api/community/posts/%s/comments" % sup_id, json={"body": "댓글 제한 %d" % i, "pin": "1111", "deviceId": com_devs[i]}, headers=com_ip).status_code for i in range(10)]
r11c = c.post("/api/community/posts/%s/comments" % sup_id, json={"body": "댓글 제한 11", "pin": "1111", "deviceId": com_devs[10]}, headers=com_ip)
check("comment rate limit: 10/min allowed", com_st == [201] * 10, com_st)
check("comment 11th in a minute -> 429 + Retry-After", r11c.status_code == 429 and r11c.get_json().get("error") == "rate_limited" and int(r11c.headers.get("Retry-After", "0")) >= 1, {"b": r11c.get_json(), "ra": r11c.headers.get("Retry-After")})
check("comment rate limit keys (ip + device) recorded", "comment:ip:10.77.0.110:1m" in CM._rl_events and "comment:dev:%s:1m" % com_devs[0] in CM._rl_events)

# ---- (4) 가격 제안: IP/기기당 분당 5건 (+ IP 시간당 30건 유지) ----
off_post = c.post("/api/community/posts", json={**sale_base, "deviceId": "device-offrl-seller", "title": "제안 제한 테스트", "contactInfo": "오픈채팅 https://open.kakao.com/o/test", "contactUrl": "", "priceKrw": 100000, "acceptOffers": True}, headers=ip(111)).get_json().get("post", {}).get("id", "")
off_ip = ip(112)
off_st = [c.post("/api/community/posts/%s/offers" % off_post, json={"deviceId": "device-offrl-%04d" % i, "offerPriceKrw": 80000, "contactInfo": "DM @%d" % i}, headers=off_ip).status_code for i in range(5)]
r6o = c.post("/api/community/posts/%s/offers" % off_post, json={"deviceId": "device-offrl-0006", "offerPriceKrw": 80000, "contactInfo": "DM"}, headers=off_ip)
check("offer rate limit: 5/min allowed", off_st == [201] * 5, off_st)
check("offer 6th in a minute -> 429 + Retry-After", r6o.status_code == 429 and r6o.get_json().get("error") == "rate_limited" and int(r6o.headers.get("Retry-After", "0")) >= 1, {"b": r6o.get_json(), "ra": r6o.headers.get("Retry-After")})
check("offer rate limit: other IP unaffected", c.post("/api/community/posts/%s/offers" % off_post, json={"deviceId": "device-offrl-0006", "offerPriceKrw": 80000, "contactInfo": "DM"}, headers=ip(113)).status_code == 201)

# ---- (5) 신고: IP/기기당 분당 5건 ----
rep_ip = ip(114)
rep_st = [c.post("/api/community/reports", json={"targetType": "post", "targetId": sup_id, "deviceId": "device-reprl-%04d" % i, "reason": "도배"}, headers=rep_ip).status_code for i in range(5)]
r6r = c.post("/api/community/reports", json={"targetType": "post", "targetId": sup_id, "deviceId": "device-reprl-0005", "reason": "도배"}, headers=rep_ip)
check("report rate limit: 5/min allowed (returns 200)", rep_st == [200] * 5, rep_st)
check("report 6th in a minute -> 429 + Retry-After", r6r.status_code == 429 and r6r.get_json().get("error") == "rate_limited" and int(r6r.headers.get("Retry-After", "0")) >= 1, {"b": r6r.get_json(), "ra": r6r.headers.get("Retry-After")})
check("report 3 distinct devices auto-hid sup_id", all(p["id"] != sup_id for p in c.get("/api/community/posts?board=supplies").get_json()["posts"]))
pending_post = c.post("/api/community/posts", json={**valid, "deviceId": "device-pending-0001", "title": "신고 대기 테스트", "body": "대기 본문"}, headers=ip(115)).get_json()["post"]["id"]
c.post("/api/community/reports", json={"targetType": "post", "targetId": pending_post, "deviceId": "device-pending-0002", "reason": "확인 필요"}, headers=ip(115))

# ---- (6) health 집계 노출 (24h 자동 숨김 · 신고 대기) ----
CM._health_stats_cache["at"] = 0.0
CM._health_stats_cache["data"] = None
h2 = c.get("/api/community/health").get_json()
check("health auto_hidden_count_24h >= 2 (qna_seed, sup_id)", isinstance(h2.get("auto_hidden_count_24h"), int) and h2["auto_hidden_count_24h"] >= 2, {k: h2.get(k) for k in ("auto_hidden_count_24h", "pending_reports_count", "stats_ok")})
check("health pending_reports_count == 1 (visible report target only)", h2.get("pending_reports_count") == 1 and h2.get("pending_report_targets") == 1, {k: h2.get(k) for k in ("pending_reports_count", "pending_report_targets")})
check("health stats_ok true + cached_at ISO", h2.get("stats_ok") is True and isinstance(h2.get("stats_cached_at"), str), {k: h2.get(k) for k in ("stats_ok", "stats_cached_at")})
raw_health = c.get("/api/community/health").get_data(as_text=True)
check("health exposes no device ids / ips / pin hashes", all(s not in raw_health for s in ("device-", "10.77.0.", "pin_hash", "pbkdf2")))

orig_get_db = CM.get_db


def _boom_db():
    raise RuntimeError("db down")


CM.get_db = _boom_db
try:
    hc = c.get("/api/community/health").get_json()  # 캐시 적중 → DB 안 부름
finally:
    CM.get_db = orig_get_db
check("health uses TTL cache (no DB hit within TTL)", hc.get("stats_ok") is True and hc.get("pending_reports_count") == 1, hc.get("stats_ok"))
CM._health_stats_cache["at"] = 0.0
CM._health_stats_cache["data"] = None
CM.get_db = _boom_db
try:
    hfail = c.get("/api/community/health")
finally:
    CM.get_db = orig_get_db
hf = hfail.get_json()
check("health stays 200 ok when stats DB fails (nulls, stats_ok false)", hfail.status_code == 200 and hf.get("ok") is True and hf.get("stats_ok") is False and hf.get("auto_hidden_count_24h") is None and hf.get("pending_reports_count") is None, hf)
hf2 = c.get("/api/community/health").get_json()
check("health recovers after DB failure (failure not cached)", hf2.get("stats_ok") is True and hf2.get("auto_hidden_count_24h", 0) >= 2, hf2.get("stats_ok"))

# ---- ranking endpoints untouched ----
check("ranking health intact", c.get("/api/health").get_json().get("service") == "gecko-ranking")
check("ranking load intact", "rankings" in c.get("/api/load").get_json())
check("ranking score intact", c.post("/api/score", json={"breeder_name": "피딩앤케어", "wave": 97, "score": 2955540}).get_json().get("ok") is True)

# =============================================================================================
# v2.2.5 — P0/P1 서버 보강 (CP-01/CP-04/CP-05/CP-06/CP-09)
# =============================================================================================

# ---- CP-01/CP-04: 타인 글에 삭제/거래상태 변경을 직접 호출 -> 403 이고 데이터 그대로 ----
dev_v225 = "device-v225-aaaa-0001"
other_v225 = "device-v225-bbbb-0002"
venom_post = c.post("/api/community/posts", json={**valid, "deviceId": dev_v225, "title": "v225 권한 검증 글", "body": "본문"}, headers=ip(70)).get_json().get("post", {}).get("id", "")
check("v225 post created for authz test", bool(venom_post), venom_post)
rd = c.delete("/api/community/posts/%s" % venom_post, json={"pin": "9999", "deviceId": other_v225}, headers=ip(71))
check("CP-01 other device delete with wrong PIN -> 403", rd.status_code == 403 and rd.get_json().get("error") == "pin_mismatch", rd.get_json())
d_after = c.get("/api/community/posts/%s?deviceId=%s" % (venom_post, dev_v225))
check("CP-01 post still exists after 403 delete attempt", d_after.status_code == 200 and d_after.get_json()["post"]["mine"] is True, d_after.status_code)
check("CP-01 detail mine=false for another device", c.get("/api/community/posts/%s?deviceId=%s" % (venom_post, other_v225)).get_json()["post"]["mine"] is False)

# sale 글 상태 변경 거부 (타 기기 + 틀린 PIN -> 403, 상태 그대로)
sale_v225 = c.post("/api/community/posts", json={**sale_base, "deviceId": "device-v225-cccc-0003", "title": "v225 상태 검증 분양", "contactInfo": "DM @v225"}, headers=ip(72)).get_json().get("post", {}).get("id", "")
rs = c.post("/api/community/posts/%s/status" % sale_v225, json={"pin": "1111", "tradeStatus": "done", "deviceId": other_v225}, headers=ip(73))
check("CP-04 other device status change wrong PIN -> 403", rs.status_code == 403, rs.get_json())
st_after = c.get("/api/community/posts/%s" % sale_v225).get_json()["post"]["tradeStatus"]
check("CP-04 trade status unchanged after 403", st_after == "open", st_after)

# ---- CP-05: 게시글을 바꿔 가며 PIN 을 틀려도 같은 IP 는 막힌다 ----
brute_ip = ip(74)
for sc in ("seed-showcase-01", "seed-showcase-02"):
    for i in range(5):
        c.delete("/api/community/posts/%s" % sc, json={"pin": "9999"}, headers=brute_ip)
check("CP-05 IP fail count reached 10 across scopes", CM._ip_pin_fail_count("10.77.0.74") >= 10, CM._ip_pin_fail_count("10.77.0.74"))
r_ip = c.delete("/api/community/posts/%s" % venom_post, json={"pin": "9999"}, headers=brute_ip)
check("CP-05 other post on same IP now locked (423)", r_ip.status_code == 423 and r_ip.get_json().get("error") == "pin_locked", r_ip.get_json())
check("CP-05 other IP still normal (403 not 423)", c.delete("/api/community/posts/%s" % venom_post, json={"pin": "9999"}, headers=ip(75)).status_code == 403)

# ---- CP-06: 차단한 작성자의 댓글은 상세에서도 숨겨진다 ----
comment_author = "device-v225-dddd-0004"
rc = c.post("/api/community/posts/%s/comments" % venom_post, json={"body": "차단 대상 댓글", "nickname": "차단될 작성자", "pin": "1111", "deviceId": comment_author}, headers=ip(76))
check("v225 comment created", rc.status_code == 201, rc.status_code)
blk = c.post("/api/community/blocks", json={"blockerDeviceId": other_v225, "blockedAuthorKey": CM.author_key(comment_author)}, headers=ip(77))
check("CP-06 block ok", blk.status_code == 200 and blk.get_json().get("ok") is True, blk.get_json())
d_blocked = c.get("/api/community/posts/%s?deviceId=%s" % (venom_post, other_v225)).get_json()
check("CP-06 blocked author comment hidden in detail", all(x["nickname"] != "차단될 작성자" for x in d_blocked["comments"]), [x["nickname"] for x in d_blocked["comments"]])
d_notblocked = c.get("/api/community/posts/%s?deviceId=%s" % (venom_post, dev_v225)).get_json()
check("CP-06 other viewer still sees the comment", any(x["nickname"] == "차단될 작성자" for x in d_notblocked["comments"]), [x["nickname"] for x in d_notblocked["comments"]])

# ---- CP-09/#8: 새 글에 타종 이름은 막는다 (기존 글은 그대로) ----
ro = c.post("/api/community/posts", json={**valid, "deviceId": "device-v225-eeee-0005", "title": "베일드카멜레온 암성체 분양", "body": "분양합니다"}, headers=ip(78))
check("CP-09 other species title -> 400 other_species", ro.status_code == 400 and ro.get_json().get("error") == "other_species", ro.get_json())
ro2 = c.post("/api/community/posts", json={**valid, "board": "qna", "deviceId": "device-v225-eeee-0005", "title": "질문이 있어요", "body": "베일드 카멜레온도 판독되나요?"}, headers=ip(78))
check("CP-09 mention in Q&A body is allowed (title only for non-trade)", ro2.status_code == 201, ro2.get_json().get("error"))

print("\n%d개 실패" % len(fails) if fails else "\n전부 통과")
sys.exit(1 if fails else 0)

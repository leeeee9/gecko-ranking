"""로컬 자기검사 — v2.2.0 커뮤니티 API (DATABASE_URL 없이 SQLite 모드).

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

# ---- health ----
h = c.get("/api/community/health").get_json()
check("community health ok", h.get("ok") is True and h.get("storage") == "sqlite" and h.get("version") == "2.2.0", h)

# ---- seeds ----
lst = c.get("/api/community/posts?board=all").get_json()
posts = lst.get("posts", [])
check("seed posts >= 6", len(posts) >= 6 and lst.get("total") == len(posts), {"total": lst.get("total")})
boards = {p["board"] for p in posts}
check("seeds cover all 4 boards", boards >= {"morph_q", "sale", "showcase", "qna"}, sorted(boards))
check("seeds newest first", all(posts[i]["createdAt"] >= posts[i + 1]["createdAt"] for i in range(len(posts) - 1)))
sale_seeds = [p for p in posts if p["board"] == "sale"]
check("sale seeds are notice tone (예시)", all("예시" in (p["priceText"] + p["title"] + p["body"]) for p in sale_seeds))

for b in ("morph_q", "sale", "showcase", "qna"):
    r = c.get("/api/community/posts?board=" + b).get_json()
    check("board filter " + b, r.get("ok") and r["posts"] and all(p["board"] == b for p in r["posts"]))
check("bad board -> 400", c.get("/api/community/posts?board=nope").status_code == 400)

# detail + seed comments
d = c.get("/api/community/posts/seed-morph-q-01").get_json()
check("seed detail + comments", d.get("ok") and len(d.get("comments", [])) == 2, [x["nickname"] for x in d.get("comments", [])])
check("unknown detail -> 404", c.get("/api/community/posts/nope").status_code == 404)

# ---- validation ----
dev1 = "device-test-aaaa-0001"
dev2 = "device-test-bbbb-0002"
dev3 = "device-test-cccc-0003"
dev4 = "device-test-dddd-0004"
valid = {"board": "morph_q", "title": "테스트 질문", "body": "본문입니다", "nickname": "", "pin": "1234", "deviceId": dev1}
r = c.post("/api/community/posts", json={**valid, "pin": "12"}).get_json()
check("bad pin -> 400", r.get("ok") is False and r.get("error") == "pin_required", r)
r = c.post("/api/community/posts", json={**valid, "board": "nope"}).get_json()
check("bad board -> 400", r.get("error") == "bad_board", r)
r = c.post("/api/community/posts", json={**valid, "title": "시발 최저가 대량판매"}).get_json()
check("banned word -> 400", r.get("error") == "banned_word", r)
r = c.post("/api/community/posts", json={**valid, "contactUrl": "javascript:alert(1)"}).get_json()
check("bad contactUrl -> 400", r.get("error") == "bad_contact_url", r)
r = c.post("/api/community/posts", json={**valid, "contactUrl": "https://band.us/@feedingncare"}).get_json()
check("http contactUrl accepted", r.get("ok") is True, r.get("error"))
big = base64.b64encode(b"\xff\xd8" + b"0" * (301 * 1024)).decode()
r = c.post("/api/community/posts", json={**valid, "title": "큰 사진", "imageBase64": big, "deviceId": dev2}).get_json()
check("image > 300KB -> 400", r.get("error") == "bad_image", r)

# ---- create + image + detail ----
jpeg = base64.b64encode(b"\xff\xd8\xff\xe0" + b"x" * 1200).decode()
r = c.post("/api/community/posts", json={
    "board": "sale", "title": "테스트 개인 분양", "body": "분양 테스트 본문", "nickname": "  ",
    "pin": "4321", "deviceId": dev2, "priceText": "120,000원", "morphSummary": "릴리화이트 · 암",
    "contactUrl": "https://band.us/@feedingncare", "imageBase64": "data:image/jpeg;base64," + jpeg,
})
p = r.get_json()
check("create post 201", r.status_code == 201 and p.get("ok") is True, p.get("error"))
new_id = p.get("post", {}).get("id", "")
check("blank nickname -> 익명 브리더", p["post"]["nickname"] == "익명 브리더", p["post"]["nickname"])
check("image count 1 + hasImage", p["post"]["imageCount"] == 1 and p["post"]["hasImage"], p["post"].get("imageUrls"))
check("mine flag true for author", p["post"]["mine"] is True)
img = c.get("/api/community/posts/%s/image/0" % new_id)
check("image endpoint serves jpeg", img.status_code == 200 and img.data[:2] == b"\xff\xd8" and img.mimetype == "image/jpeg")

# cooldown (same device, same second)
r = c.post("/api/community/posts", json={**valid, "deviceId": dev2, "title": "두번째 글"})
check("30s cooldown -> 429", r.status_code == 429 and r.get_json().get("error") == "cooldown", r.get_json())

# sale 1/day: age the post beyond cooldown, then try another sale on the same KST day
import sqlite3  # noqa: E402
conn = sqlite3.connect(CM.DB_PATH)
conn.execute("UPDATE community_posts SET created_at = created_at - 120000 WHERE id = ?", (new_id,))
conn.commit()
conn.close()
r = c.post("/api/community/posts", json={**valid, "board": "sale", "deviceId": dev2, "title": "두번째 분양"})
check("sale daily limit -> 429", r.status_code == 429 and r.get_json().get("error") == "sale_daily_limit", r.get_json())
r = c.post("/api/community/posts", json={**valid, "board": "qna", "deviceId": dev2, "title": "다른 게시판 글"})
check("other board same device ok after cooldown", r.status_code == 201, r.get_json().get("error"))

# duplicate flood — age post then repost identical
conn = sqlite3.connect(CM.DB_PATH)
conn.execute("UPDATE community_posts SET created_at = created_at - 120000 WHERE device_id = ?", (dev2,))
conn.commit()
conn.close()
r = c.post("/api/community/posts", json={**valid, "board": "qna", "deviceId": dev2, "title": "다른 게시판 글"})
check("duplicate post -> 409", r.status_code == 409 and r.get_json().get("error") == "duplicate_post", r.get_json())

# ---- comments ----
r = c.post("/api/community/posts/%s/comments" % new_id, json={"body": "댓글입니다", "nickname": "테스터", "pin": "1111", "deviceId": dev3})
cm = r.get_json()
check("comment create 201", r.status_code == 201 and cm.get("ok") is True, cm.get("error"))
cid = cm.get("comment", {}).get("id", "")
r = c.post("/api/community/posts/%s/comments" % new_id, json={"body": "시발", "pin": "1111", "deviceId": dev4})
check("comment banned word -> 400", r.status_code == 400 and r.get_json().get("error") == "banned_word")
r = c.post("/api/community/posts/%s/comments" % new_id, json={"body": "두번째 댓글", "pin": "1111", "deviceId": dev3})
check("comment cooldown -> 429", r.status_code == 429)
r = c.delete("/api/community/comments/%s" % cid, json={"pin": "9999"})
check("comment delete wrong pin -> 403", r.status_code == 403)
d = c.get("/api/community/posts/%s?deviceId=%s" % (new_id, dev3)).get_json()
check("detail commentCount=1 and mine", d["post"]["commentCount"] == 1 and d["comments"][0]["mine"] is True, d["post"]["commentCount"])
check("authorActivity >= 1", d["post"]["authorActivity"] >= 1, d["post"]["authorActivity"])
r = c.delete("/api/community/comments/%s" % cid, json={"pin": "1111"})
check("comment delete ok", r.status_code == 200 and r.get_json().get("ok") is True)
check("comment gone", c.get("/api/community/posts/%s" % new_id).get_json()["post"]["commentCount"] == 0)

# ---- reports: 3 distinct devices auto hide ----
r = c.post("/api/community/reports", json={"targetType": "post", "targetId": new_id, "deviceId": dev1, "reason": "스팸"}).get_json()
check("report 1 not hidden", r.get("ok") and r.get("reportCount") == 1 and r.get("autoHidden") is False, r)
r = c.post("/api/community/reports", json={"targetType": "post", "targetId": new_id, "deviceId": dev1, "reason": "또"}).get_json()
check("same device report dedupe", r.get("reportCount") == 1, r)
r = c.post("/api/community/reports", json={"targetType": "post", "targetId": new_id, "deviceId": dev3, "reason": "스팸"}).get_json()
check("report 2 not hidden", r.get("reportCount") == 2 and r.get("autoHidden") is False, r)
r = c.post("/api/community/reports", json={"targetType": "post", "targetId": new_id, "deviceId": dev4, "reason": "스팸"}).get_json()
check("report 3 -> autoHidden", r.get("reportCount") == 3 and r.get("autoHidden") is True and r.get("hidden") is True, r)
check("hidden post excluded from list", all(p["id"] != new_id for p in c.get("/api/community/posts?board=all").get_json()["posts"]))
check("hidden post detail 404", c.get("/api/community/posts/%s" % new_id).status_code == 404)

# ---- block: hide author's posts from blocker (공개용 authorKey 로 지정) ----
feed_key = next(p["authorKey"] for p in posts if p["nickname"] == "피딩앤케어")
check("authorKey is 16-char hash (not raw device id)", len(feed_key) == 16 and feed_key != CM.SEED_AUTHOR_FEED, feed_key)
check("raw device_id never exposed", all("deviceId" not in p and "device_id" not in p for p in posts))
r = c.post("/api/community/blocks", json={"blockerDeviceId": dev1, "blockedAuthorKey": feed_key}).get_json()
check("block ok", r.get("ok") is True, r)
lst_blocked = c.get("/api/community/posts?board=all&deviceId=%s" % dev1).get_json()["posts"]
check("blocked author posts excluded", all(p["nickname"] != "피딩앤케어" for p in lst_blocked))
lst_other = c.get("/api/community/posts?board=all&deviceId=%s" % dev2).get_json()["posts"]
check("block does not affect other device", any(p["nickname"] == "피딩앤케어" for p in lst_other))
check("self block rejected", c.post("/api/community/blocks", json={"blockerDeviceId": dev1, "blockedAuthorKey": CM.author_key(dev1)}).status_code == 400)

# ---- delete post ----
r = c.post("/api/community/posts", json={**valid, "deviceId": dev3, "title": "삭제 테스트"})
del_id = r.get_json()["post"]["id"]
r = c.delete("/api/community/posts/%s" % del_id, json={"pin": "0000"})
check("delete post wrong pin -> 403", r.status_code == 403)
r = c.delete("/api/community/posts/%s" % del_id, json={"pin": "1234", "deviceId": dev3})
check("delete post ok", r.status_code == 200 and r.get_json().get("ok") is True)
check("deleted post gone", c.get("/api/community/posts/%s" % del_id).status_code == 404)

# ---- ranking endpoints untouched ----
check("ranking health intact", c.get("/api/health").get_json().get("service") == "gecko-ranking")
check("ranking load intact", "rankings" in c.get("/api/load").get_json())
check("ranking score intact", c.post("/api/score", json={"breeder_name": "피딩앤케어", "wave": 97, "score": 2955540}).get_json().get("ok") is True)

print("\n%d개 실패" % len(fails) if fails else "\n전부 통과")
sys.exit(1 if fails else 0)

#!/usr/bin/env python3
"""Drive the running scoreboard over HTTP and print measurable observations."""

import json
import re
import sys
import urllib.parse
import urllib.request
import http.cookiejar

BASE = "http://127.0.0.1:8099"


class Client:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )

    def get(self, path):
        with self.opener.open(BASE + path) as r:
            return r.status, r.read().decode()

    def post(self, path, data):
        body = urllib.parse.urlencode(data).encode()
        req = urllib.request.Request(BASE + path, data=body, method="POST")
        with self.opener.open(req) as r:
            return r.status, r.read().decode()


def pair_token(body):
    import re as _re
    m = _re.search(r'name="pair_token" value="(\d+-\d+)"', body)
    return m.group(1) if m else ""


def tok(c, mid):
    _, page = c.get(f"/matches/{mid}")
    t = pair_token(page)
    if not t:
        _, page = c.get(f"/matches/{mid}/override")
        t = pair_token(page)
    return t


def flash(body):
    return [
        re.sub(r"\s+", " ", c.split(">", 1)[1].split("</div>")[0]).strip()
        for c in body.split('<div class="flash ')[1:]
    ]


def match_state(body):
    """Parse status badges per match card from the bracket page."""
    out = {}
    for card in re.findall(r'<article class="match-card ([^"]*)" id="match-(\d+)">(.*?)</article>', body, re.S):
        cls, mid, inner = card
        label = re.search(r'<span class="label">([^<]+)</span>', inner).group(1)
        badge = re.search(r'<span class="badge [^"]*">([^<]+)</span>', inner).group(1)
        out[label] = {"id": int(mid), "status": badge, "card_class": cls}
    return out


def main():
    c = Client()
    teams = ["Red Fox", "Blue Jay", "Green Cat", "White Owl",
             "Black Bat", "Gold Fish", "Silver Wolf", "Bronze Bear"]
    status, body = c.post("/setup", {f"team{i+1}": t for i, t in enumerate(teams)})
    assert status == 200 and "签表" in body
    st = match_state(body)
    print("initial statuses:", {k: v["status"] for k, v in st.items()})

    q1, q2, q3, q4 = (st[f"1/4 决赛 {i}"]["id"] for i in range(1, 5))
    # Red Fox(1) > Bronze Bear(8); White Owl(4) > Black Bat(5);
    # Green Cat(3) > Gold Fish(6); Blue Jay(2) > Silver Wolf(7)
    c.post(f"/matches/{q1}/result", {"try_no": 1, "winner_id": 1, "pair_token": tok(c, q1)})
    c.post(f"/matches/{q2}/result", {"try_no": 1, "winner_id": 4, "pair_token": tok(c, q2)})
    c.post(f"/matches/{q3}/result", {"try_no": 1, "winner_id": 3, "pair_token": tok(c, q3)})
    c.post(f"/matches/{q4}/result", {"try_no": 1, "winner_id": 2, "pair_token": tok(c, q4)})
    status2 = match_state(c.get("/")[1])
    sf1, sf2 = status2["半决赛 1"]["id"], status2["半决赛 2"]["id"]
    fig = status2["决赛"]["id"]
    print("after QFs:", {k: v["status"] for k, v in status2.items()})
    assert status2["半决赛 1"]["status"] == "可开赛"

    c.post(f"/matches/{sf1}/start", {"try_no": 1, "pair_token": tok(c, sf1)})
    c.post(f"/matches/{sf1}/result", {"try_no": 1, "winner_id": 1, "pair_token": tok(c, sf1)})
    c.post(f"/matches/{sf2}/result", {"try_no": 1, "winner_id": 2, "pair_token": tok(c, sf2)})
    c.post(f"/matches/{fig}/start", {"try_no": 1, "pair_token": tok(c, fig)})
    _, body3 = c.post(f"/matches/{fig}/result", {"try_no": 1, "winner_id": 1, "pair_token": tok(c, fig)})
    print("final result flash:", flash(body3))
    s3 = match_state(c.get("/")[1])
    print("final completed:", s3["决赛"]["status"])
    assert s3["决赛"]["status"] == "已结束"

    # Override QF2: White Owl -> Black Bat
    status4, body4 = c.post(f"/matches/{q2}/override",
                            {"try_no": 1, "new_winner_id": 5, "note": "录像回看", "pair_token": tok(c, q2)})
    print("override flashes:", flash(body4))
    s4 = match_state(c.get("/")[1])
    print("after override:", {k: v["status"] for k, v in s4.items()})
    assert s4["半决赛 1"]["status"] == "待重赛（需重开）"
    assert s4["决赛"]["status"] == "停赛（缺队）"
    assert s4["1/4 决赛 1"]["status"] == "已结束"

    # archived page readable + cannot submit
    old = c.get(f"/matches/{sf1}?try=1")[1]
    assert "历史版本" in old and "White Owl" in old and "Red Fox" in old
    print("old SF page shows:", "White Owl" in old, "| archived:", "历史版本" in old)
    status_o, body_o = c.post(f"/matches/{sf1}/result", {"try_no": 1, "winner_id": 1, "pair_token": "1-5"})
    print("old page report flashes:", flash(body_o))
    assert any("不能交赛果" in m for m in flash(body_o))
    assert match_state(c.get("/")[1])["半决赛 1"]["status"] == "待重赛（需重开）"

    # stopped final cannot reopen
    status_f, body_f = c.post(f"/matches/{fig}/reopen", {"try_no": 2, "pair_token": "0-0"})
    print("stopped final reopen:", flash(body_f))
    sf_state = match_state(c.get("/")[1])
    print("| final status:", sf_state["决赛"]["status"])
    assert sf_state["决赛"]["status"] == "停赛（缺队）"

    # reopen/current SF, Black Bat wins
    c.post(f"/matches/{sf1}/reopen", {"try_no": 2, "pair_token": tok(c, sf1)})
    c.post(f"/matches/{sf1}/start", {"try_no": 2, "pair_token": tok(c, sf1)})
    c.post(f"/matches/{sf1}/result", {"try_no": 2, "winner_id": 5, "pair_token": tok(c, sf1)})
    s5 = match_state(c.get("/")[1])
    print("final after SF replay:", s5["决赛"]["status"], "| SF:", s5["半决赛 1"]["status"])
    assert s5["决赛"]["status"] == "待重赛（需重开）"
    fig_try = s5["决赛"]["id"]
    # Need actual try_no from detail page form
    detail = c.get(f"/matches/{fig}")[1]
    f_try = int(re.search(r'name="try_no" value="(\d+)"', detail).group(1))
    c.post(f"/matches/{fig}/reopen", {"try_no": f_try, "pair_token": tok(c, fig)})
    c.post(f"/matches/{fig}/start", {"try_no": f_try, "pair_token": tok(c, fig)})
    _, body6 = c.post(f"/matches/{fig}/result", {"try_no": f_try, "winner_id": 2, "pair_token": tok(c, fig)})
    print("final replay flash:", flash(body6))

    _, hist = c.get("/history")
    print("history has archived ECHO/Black Bat row:",
          "Black Bat" in hist and "原赛果作废" in hist)
    _, br = c.get("/")
    s6 = match_state(br)
    print("final statuses:", {k: v["status"] for k, v in s6.items()})
    print("HTTP SMOKE PASSED")


if __name__ == "__main__":
    sys.exit(main())

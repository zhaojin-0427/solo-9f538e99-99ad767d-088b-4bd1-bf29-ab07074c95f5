"""End-to-end flow checks against the Flask test client."""

import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import create_app  # noqa: E402


def get_statuses(client):
    """Read current status from db to avoid brittle HTML parsing."""
    app = client.application
    with app.app_context():
        db = app.get_db()
        rows = db.execute("SELECT id, label, status, try_no, team1_id, team2_id, winner_id FROM matches ORDER BY id").fetchall()
        return {r["label"]: dict(r) for r in rows}


def post(client, url, **data):
    return client.post(url, data=data, follow_redirects=True)


def token(client, app, match_id, try_no=None):
    """Fresh pair token from a detail page, mimicking a real browser form."""
    if try_no is None:
        with app.app_context():
            try_no = app.get_db().execute(
                "SELECT try_no FROM matches WHERE id = ?", (match_id,)
            ).fetchone()["try_no"]
    html = client.get(f"/matches/{match_id}?try={try_no}").get_data(as_text=True)
    m = re.search(r'name="pair_token" value="(\d+-\d+)"', html)
    if m:
        return m.group(1)
    html = client.get(f"/matches/{match_id}/override").get_data(as_text=True)
    m = re.search(r'name="pair_token" value="(\d+-\d+)"', html)
    return m.group(1) if m else ""


def flashes(html):
    out = []
    for chunk in html.split('<div class="flash ')[1:]:
        out.append(chunk.split(">", 1)[1].split("</div>")[0].strip())
    return out


def main():
    tmp = tempfile.mkdtemp()
    db_path = os.path.join(tmp, "test.db")
    app = create_app({"DATABASE_PATH": db_path, "TESTING": True, "SECRET_KEY": "test"})
    client = app.test_client()

    # 1. setup validation
    r = post(client, "/setup", **{f"team{i}": "" for i in range(1, 9)})
    assert r.status_code == 400, r.status_code
    print("ok setup rejects blanks")

    names = ["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot", "Golf", "Hotel"]
    r = post(client, "/setup", **{f"team{i}": n for i, n in enumerate(names, 1)})
    assert r.status_code == 200
    print("ok setup created")

    r = post(client, "/setup", **{f"team{i}": n for i, n in enumerate(names, 1)})
    assert "已建立" in r.get_data(as_text=True)
    print("ok setup refuses second tournament")

    with app.app_context():
        db = app.get_db()
        qf = [r["id"] for r in db.execute("SELECT id FROM matches WHERE round='QF' ORDER BY slot").fetchall()]
    q1, q2, q3, q4 = qf
    print("qf ids", qf)

    with app.app_context():
        teams = {r["seed"]: dict(r) for r in app.get_db().execute("SELECT * FROM teams").fetchall()}
    print("teams", teams)

    # 2. QF results by team id (seed order differs from match id order)
    d = lambda x: teams[x]["id"]
    tk = lambda mid, t=None: token(client, app, mid, t)
    post(client, f"/matches/{q1}/result", try_no=1, winner_id=d(1), pair_token=tk(q1))
    post(client, f"/matches/{q2}/result", try_no=1, winner_id=d(4), pair_token=tk(q2))
    post(client, f"/matches/{q3}/result", try_no=1, winner_id=d(3), pair_token=tk(q3))
    post(client, f"/matches/{q4}/result", try_no=1, winner_id=d(2), pair_token=tk(q4))
    with app.app_context():
        db = app.get_db()
        sf_ids = [r["id"] for r in db.execute("SELECT id FROM matches WHERE round='SF' ORDER BY slot").fetchall()]
        f_id = db.execute("SELECT id FROM matches WHERE round='F'").fetchone()["id"]
    sf1_id, sf2_id = sf_ids
    s = get_statuses(client)
    assert s["半决赛 1"]["status"] == "ready"
    assert s["半决赛 1"]["team1_id"] == d(1) and s["半决赛 1"]["team2_id"] == d(4)
    print("ok QF auto-fills SF1")

    # 3. SF and final
    r = post(client, f"/matches/{sf1_id}/start", try_no=1, pair_token=tk(sf1_id))
    assert "已开始" in r.get_data(as_text=True)
    post(client, f"/matches/{sf1_id}/result", try_no=1, winner_id=d(1), pair_token=tk(sf1_id))  # A beats D
    post(client, f"/matches/{sf2_id}/result", try_no=1, winner_id=d(2), pair_token=tk(sf2_id))  # B beats C
    s = get_statuses(client)
    assert s["决赛"]["status"] == "ready", s["决赛"]
    post(client, f"/matches/{f_id}/start", try_no=1, pair_token=tk(f_id))
    post(client, f"/matches/{f_id}/result", try_no=1, winner_id=d(1), pair_token=tk(f_id))  # A champion
    s = get_statuses(client)
    assert s["决赛"]["status"] == "completed" and s["决赛"]["winner_id"] == d(1)
    print("ok full bracket completed")

    # 5. override QF2 D->E; SF1 and final invalidated
    r = post(client, f"/matches/{q2}/override", try_no=1, new_winner_id=d(5), note="裁判回看录像", pair_token=tk(q2))
    txt = r.get_data(as_text=True)
    print("override flash", flashes(txt))
    s = get_statuses(client)
    assert s["1/4 决赛 2"]["winner_id"] == d(5) and s["1/4 决赛 2"]["status"] == "completed"
    assert s["半决赛 1"]["status"] == "replay", s["半决赛 1"]
    assert s["半决赛 1"]["team1_id"] == d(1) and s["半决赛 1"]["team2_id"] == d(5)
    assert s["半决赛 1"]["try_no"] == 2 and s["半决赛 1"]["winner_id"] is None
    assert s["决赛"]["status"] == "stopped", s["决赛"]
    assert s["决赛"]["try_no"] == 2 and s["决赛"]["winner_id"] is None
    assert s["半决赛 1"]["status"] not in ("completed",)
    print("ok override propagates: SF replay, final stopped (missing side)")

    # 6. old SF page now archived, POST must fail
    old_html = client.get(f"/matches/{sf1_id}?try=1").get_data(as_text=True)
    assert "历史版本" in old_html and "已作废" in old_html
    assert "原赛果" in old_html
    r = post(client, f"/matches/{sf1_id}/result", try_no=1, winner_id=d(1), pair_token="1-%d" % d(5))
    msg = flashes(r.get_data(as_text=True))
    print("old SF report blocked:", msg)
    assert any("已作废" in m and "不能交赛果" in m for m in msg), msg
    s = get_statuses(client)
    assert s["半决赛 1"]["status"] == "replay"

    # 7. stopped final cannot be reopened while a side is missing
    fin = get_statuses(client)["决赛"]
    expected = f"{fin['team1_id'] or 0}-{fin['team2_id'] or 0}"
    r = post(client, f"/matches/{f_id}/reopen", try_no=fin["try_no"], pair_token=expected)
    msg = flashes(r.get_data(as_text=True))
    print("stopped final reopen blocked:", msg)
    assert any("双方未齐" in m for m in msg), msg
    assert get_statuses(client)["决赛"]["status"] == "stopped"

    # 8. SF1 both known: reopen, replay E beats A
    r = post(client, f"/matches/{sf1_id}/reopen", try_no=2, pair_token=tk(sf1_id))
    assert "已重开" in r.get_data(as_text=True)
    assert get_statuses(client)["半决赛 1"]["status"] == "ready"
    post(client, f"/matches/{sf1_id}/start", try_no=2, pair_token=tk(sf1_id))
    post(client, f"/matches/{sf1_id}/result", try_no=2, winner_id=d(5), pair_token=tk(sf1_id))
    s = get_statuses(client)
    assert s["决赛"]["status"] == "replay", s["决赛"]
    assert s["决赛"]["team1_id"] == d(5) and s["决赛"]["team2_id"] == d(2)
    print("ok final auto-ready-as-replay after SF replay")

    # 9. final reopen and replay B wins
    post(client, f"/matches/{f_id}/reopen", try_no=2, pair_token=tk(f_id))
    post(client, f"/matches/{f_id}/start", try_no=2, pair_token=tk(f_id))
    post(client, f"/matches/{f_id}/result", try_no=2, winner_id=d(2), pair_token=tk(f_id))
    s = get_statuses(client)
    assert s["决赛"]["winner_id"] == d(2) and s["决赛"]["try_no"] == 2
    print("ok final replayed with new winner")

    # 10. override QF2 back E->D: SF1 (E vs A) invalidated; pairing becomes A vs D (same as original try)
    post(client, f"/matches/{q2}/override", try_no=2, new_winner_id=d(4), note="二次改判", pair_token=tk(q2))
    s = get_statuses(client)
    assert s["1/4 决赛 2"]["winner_id"] == d(4)
    assert s["半决赛 1"]["try_no"] == 3 and s["半决赛 1"]["status"] == "replay"
    assert s["半决赛 1"]["team1_id"] == d(1) and s["半决赛 1"]["team2_id"] == d(4)
    assert s["决赛"]["status"] == "stopped", s["决赛"]
    print("ok second override: SF replay, final stopped again")

    # 11. old try1 page for SF still blocked even though same two teams are back
    r = post(client, f"/matches/{sf1_id}/result", try_no=1, winner_id=d(1), pair_token="1-%d" % d(5))
    msg = flashes(r.get_data(as_text=True))
    print("old same-pair page blocked:", msg)
    assert any("已作废" in m for m in msg), msg
    s = get_statuses(client)
    assert s["半决赛 1"]["status"] == "replay"

    # 12. start on old page blocked too
    r = post(client, f"/matches/{sf1_id}/start", try_no=1, pair_token="1-%d" % d(4))
    msg = flashes(r.get_data(as_text=True))
    assert any("已过期" in m for m in msg), msg

    # stale pairing token with current try number is also rejected
    r = post(client, f"/matches/{sf1_id}/result", try_no=3, winner_id=d(1), pair_token="1-%d" % d(5))
    msg = flashes(r.get_data(as_text=True))
    print("stale pair token blocked:", msg)
    assert any("对阵已变化" in m for m in msg), msg
    assert get_statuses(client)["半决赛 1"]["status"] == "replay"

    # 13. reopen current SF, report A vs D; final then replay, reopen, D wins
    post(client, f"/matches/{sf1_id}/reopen", try_no=3, pair_token=tk(sf1_id))
    post(client, f"/matches/{sf1_id}/start", try_no=3, pair_token=tk(sf1_id))
    r = post(client, f"/matches/{sf1_id}/result", try_no=3, winner_id=d(1), pair_token=tk(sf1_id))
    print("SF report try3 flash:", flashes(r.get_data(as_text=True)))
    s = get_statuses(client)
    assert s["决赛"]["status"] == "replay", s["决赛"]
    assert s["决赛"]["team1_id"] == d(1) and s["决赛"]["team2_id"] == d(2)
    f_try = s["决赛"]["try_no"]
    post(client, f"/matches/{f_id}/reopen", try_no=f_try, pair_token=token(client, app, f_id, f_try))
    post(client, f"/matches/{f_id}/start", try_no=f_try, pair_token=token(client, app, f_id, f_try))
    r = post(client, f"/matches/{f_id}/result", try_no=f_try, winner_id=d(2), pair_token=token(client, app, f_id, f_try))
    print("final report flash:", flashes(r.get_data(as_text=True)))
    s = get_statuses(client)
    assert s["决赛"]["winner_id"] == d(2), s["决赛"]
    print("ok final picks up replayed SF and completes")

    # 14. history page contains archived entries and decisions
    html = client.get("/history").get_data(as_text=True)
    assert "裁判改判决定" in html and "原赛果作废" in html
    print("ok history page")

    # 15. the untouched QF branch statuses unaffected
    s = get_statuses(client)
    assert s["1/4 决赛 1"]["status"] == "completed" and s["1/4 决赛 1"]["winner_id"] == d(1)
    assert s["1/4 决赛 3"]["status"] == "completed"
    assert s["1/4 决赛 4"]["status"] == "completed"
    print("ok other branches intact")

    # 16. invalid override requests
    r = post(client, f"/matches/{q2}/override", try_no=2, new_winner_id=d(4), pair_token="0-0")  # QF2 now try 3
    msg = flashes(r.get_data(as_text=True))
    assert any("过期" in m for m in msg), msg
    print("ok stale override form rejected")

    print("\nALL TESTS PASSED")


if __name__ == "__main__":
    main()

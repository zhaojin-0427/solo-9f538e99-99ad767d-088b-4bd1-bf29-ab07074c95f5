"""Concurrency regression tests.

Covers the reported races:
  * a match page opened while another referee submits an override must render
    one consistent committed state (never list an attempt as both current and
    voided);
  * the history page must never show a decision without its archived attempt;
  * a reset landing between page reads, or right after a committed report /
    override, must not produce HTTP 500 — the feedback must still describe
    the committed operation and point at the current bracket / setup page;
  * slow page loads must not block other referees' reports and overrides
    (WAL + deferred read snapshots).

The pauses are deterministic: a wrapping connection fires a callback once a
chosen SQL statement has run, so another request can commit exactly in the
window that used to break.
"""

import os
import re
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import create_app, connect_db  # noqa: E402
from flask import g, request  # noqa: E402

NAMES = ["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot", "Golf", "Hotel"]


class PausingConnection:
    """Delegate that fires a callback once, after a matching SQL statement ran."""

    def __init__(self, real, needle, on_hit):
        self._real = real
        self._needle = needle
        self._on_hit = on_hit

    def execute(self, sql, parameters=()):
        cur = self._real.execute(sql, parameters)
        if self._needle is not None and self._needle in sql:
            self._needle = None
            self._on_hit()
        return cur

    def __getattr__(self, name):
        return getattr(self._real, name)


def section(body, h2):
    m = re.search(re.escape(h2) + r"</h2>(.*?)</section>", body, re.S)
    return m.group(1) if m else ""


def flashes(body):
    return [
        c.split(">", 1)[1].split("</div>")[0].strip()
        for c in body.split('<div class="flash ')[1:]
    ]


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp, "conc.db")
        self.app = create_app(
            {"DATABASE_PATH": self.db_path, "TESTING": True, "SECRET_KEY": "conc"}
        )
        self.client = self.app.test_client()
        self.client.post("/setup", data={f"team{i}": n for i, n in enumerate(NAMES, 1)})

    # ------------------------------------------------------------ helpers

    def match_row(self, label):
        conn = connect_db(self.db_path)
        try:
            row = conn.execute("SELECT * FROM matches WHERE label = ?", (label,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def post_result(self, client, label, winner_id):
        m = self.match_row(label)
        token = f"{m['team1_id'] or 0}-{m['team2_id'] or 0}"
        return client.post(
            f"/matches/{m['id']}/result",
            data={"try_no": m["try_no"], "pair_token": token, "winner_id": winner_id},
            follow_redirects=True,
        )

    def post_override(self, client, label, new_winner):
        m = self.match_row(label)
        token = f"{m['team1_id'] or 0}-{m['team2_id'] or 0}"
        return client.post(
            f"/matches/{m['id']}/override",
            data={"try_no": m["try_no"], "pair_token": token,
                  "new_winner_id": new_winner},
            follow_redirects=True,
        )

    def play_all_qf(self, client):
        # Team ids are 1..8 in seed order; QF2 is Delta(4) vs Echo(5).
        self.post_result(client, "1/4 决赛 1", 1)
        self.post_result(client, "1/4 决赛 2", 4)
        self.post_result(client, "1/4 决赛 3", 3)
        self.post_result(client, "1/4 决赛 4", 2)

    def install_pause(self, needle, fetched, release):
        db_path = self.db_path

        def hook():
            if request.headers.get("X-Pause-Test"):
                g.db = PausingConnection(
                    connect_db(db_path), needle,
                    lambda: (fetched.set(), release.wait(15)),
                )

        self.app.before_request_funcs.setdefault(None, []).append(hook)

    def paused_request(self, method, path, needle, data=None):
        """Run a request in a thread; pause after `needle` SQL until released."""
        fetched, release = threading.Event(), threading.Event()
        self.install_pause(needle, fetched, release)
        out = {}

        def run():
            c = self.app.test_client()
            try:
                r = c.open(path, method=method, data=data,
                           headers={"X-Pause-Test": "1"}, follow_redirects=True)
                out["status"] = r.status_code
                out["body"] = r.get_data(as_text=True)
            except Exception as exc:  # TESTING=True propagates view exceptions
                out["error"] = exc

        t = threading.Thread(target=run)
        t.start()
        self.assertTrue(fetched.wait(15), "request never reached the pause point")
        return out, release, t

    def finish_paused(self, out, release, t):
        release.set()
        t.join(15)
        self.assertFalse(t.is_alive())
        self.assertNotIn("error", out, repr(out.get("error")))
        return out

    # ------------------------------------------------------- deterministic

    def test_match_page_consistent_during_override(self):
        self.play_all_qf(self.client)
        q2 = self.match_row("1/4 决赛 2")["id"]
        out, release, t = self.paused_request(
            "GET", f"/matches/{q2}", "FROM matches WHERE id"
        )
        # The reader is paused mid-page-load; the override commits meanwhile.
        self.post_override(self.client, "1/4 决赛 2", 5)
        out = self.finish_paused(out, release, t)
        body = out["body"]
        self.assertEqual(out["status"], 200)
        # The page shows one committed state: try 1 current, nothing archived.
        self.assertIn("第 1 次尝试", body)
        self.assertIn("Delta 胜", body)
        self.assertNotIn("?try=1", section(body, "尝试记录"))
        # A fresh load shows the new state, again consistently.
        body2 = self.client.get(f"/matches/{q2}").get_data(as_text=True)
        self.assertIn("第 2 次尝试", body2)
        self.assertIn("Echo 胜", body2)
        self.assertIn("?try=1", section(body2, "尝试记录"))

    def test_history_consistent_during_override(self):
        self.play_all_qf(self.client)
        out, release, t = self.paused_request(
            "GET", "/history", "FROM attempt_history h"
        )
        self.post_override(self.client, "1/4 决赛 2", 5)
        out = self.finish_paused(out, release, t)
        body = out["body"]
        self.assertEqual(out["status"], 200)
        # Snapshot predates the override: neither archive nor decision shown.
        self.assertNotIn("1/4 决赛 2", section(body, "作废/改判前的赛果存档"))
        self.assertNotIn("1/4 决赛 2", section(body, "裁判改判决定"))
        # A fresh load shows both sides of the override together.
        body2 = self.client.get("/history").get_data(as_text=True)
        self.assertIn("1/4 决赛 2", section(body2, "作废/改判前的赛果存档"))
        self.assertIn("1/4 决赛 2", section(body2, "裁判改判决定"))

    def test_bracket_consistent_during_reset_and_recreate(self):
        self.play_all_qf(self.client)
        out, release, t = self.paused_request(
            "GET", "/", "FROM teams ORDER BY seed"
        )
        # Reset AND a brand-new tournament commit while the reader is paused.
        self.client.post("/reset", data={"confirm": "yes"})
        self.client.post("/setup", data={f"team{i}": f"New{i}" for i in range(1, 9)})
        out = self.finish_paused(out, release, t)
        body = out["body"]
        self.assertEqual(out["status"], 200)
        # The reader still sees the complete old bracket, not a 500/mix.
        self.assertIn("Alpha", body)
        self.assertIn("半决赛 1", body)

    def test_report_feedback_survives_reset_after_commit(self):
        m = self.match_row("1/4 决赛 1")
        token = f"{m['team1_id']}-{m['team2_id']}"
        out, release, t = self.paused_request(
            "POST", f"/matches/{m['id']}/result",
            "COMMIT",
            data={"try_no": 1, "pair_token": token, "winner_id": 1},
        )
        self.client.post("/reset", data={"confirm": "yes"})
        out = self.finish_paused(out, release, t)
        msgs = flashes(out["body"])
        self.assertEqual(out["status"], 200)
        # Feedback still names THIS committed result...
        self.assertTrue(any("赛果已登记" in m and "Alpha 胜" in m for m in msgs), msgs)
        # ...plus the reset notice, landing on bracket/setup, not a 500.
        self.assertTrue(any("已入账" in m and "重置" in m for m in msgs), msgs)
        self.assertIn("录入", out["body"])

    def test_override_feedback_survives_reset_after_commit(self):
        self.play_all_qf(self.client)
        m = self.match_row("1/4 决赛 2")
        token = f"{m['team1_id']}-{m['team2_id']}"
        out, release, t = self.paused_request(
            "POST", f"/matches/{m['id']}/override",
            "COMMIT",
            data={"try_no": 1, "pair_token": token, "new_winner_id": 5},
        )
        self.client.post("/reset", data={"confirm": "yes"})
        out = self.finish_paused(out, release, t)
        msgs = flashes(out["body"])
        self.assertEqual(out["status"], 200)
        self.assertTrue(any("已改判" in m and "Delta" in m and "Echo" in m for m in msgs), msgs)
        self.assertTrue(any("已入账" in m and "重置" in m for m in msgs), msgs)
        self.assertIn("录入", out["body"])

    def test_stale_form_and_links_after_reset(self):
        self.play_all_qf(self.client)
        q2 = self.match_row("1/4 决赛 2")
        self.client.post("/reset", data={"confirm": "yes"})
        # Old form posts are validated against current state: clean refusal.
        r = self.client.post(
            f"/matches/{q2['id']}/result",
            data={"try_no": 1, "pair_token": "4-5", "winner_id": 4},
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn("赛事已重置", r.get_data(as_text=True))
        # Old bookmark redirects to bracket/setup with an explanation.
        r = self.client.get(f"/matches/{q2['id']}", follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("赛事已重置", r.get_data(as_text=True))
        # Bad id with a live tournament is still a plain 404.
        self.client.post("/setup", data={f"team{i}": n for i, n in enumerate(NAMES, 1)})
        self.assertEqual(self.client.get("/matches/99999").status_code, 404)

    def test_database_is_wal(self):
        conn = connect_db(self.db_path)
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(mode, "wal")

    # ------------------------------------------------------------- stress

    def test_stress_interleaved_reads_writes_and_reset(self):
        self.play_all_qf(self.client)
        errors = []
        stop = threading.Event()

        def note(url, problem):
            errors.append((url, problem))

        def check_match_page(url, body):
            m = re.search(r'badge try">第 (\d+) 次尝试</span>', body)
            if not m:
                return  # archived view or redirect page
            sec = section(body, "尝试记录")
            if re.search(rf"\?try={m.group(1)}\b", sec):
                note(url, f"try {m.group(1)} listed as both current and archived")

        def check_history_page(body):
            archived = set(
                re.findall(r"/matches/(\d+)\?try=(\d+)", section(body, "作废/改判前的赛果存档"))
            )
            for mid, tno in re.findall(
                r"/matches/(\d+)\?try=(\d+)", section(body, "裁判改判决定")
            ):
                if (mid, tno) not in archived:
                    note("/history", f"decision {mid}/{tno} without archived attempt")

        def reader(idx):
            c = self.app.test_client()
            while not stop.is_set():
                q2 = self.match_row("1/4 决赛 2")
                sf1 = self.match_row("半决赛 1")
                urls = ["/", "/history"]
                if q2:
                    urls += [f"/matches/{q2['id']}", f"/matches/{q2['id']}?try=1",
                             f"/matches/{q2['id']}/override"]
                if sf1:
                    urls += [f"/matches/{sf1['id']}", f"/matches/{sf1['id']}?try=1"]
                for url in urls:
                    try:
                        r = c.get(url)
                        if r.status_code >= 500:
                            note(url, r.status_code)
                        elif r.status_code == 200:
                            body = r.get_data(as_text=True)
                            if url == "/history":
                                check_history_page(body)
                            elif url.startswith("/matches/"):
                                check_match_page(url, body)
                    except Exception as exc:
                        note(url, exc)

        def override_writer():
            c = self.app.test_client()
            for i in range(20):
                m = self.match_row("1/4 决赛 2")
                if not m:
                    continue  # tournament mid-reset
                token = f"{m['team1_id'] or 0}-{m['team2_id'] or 0}"
                new_winner = m["team1_id"] if i % 2 == 0 else m["team2_id"]
                try:
                    r = c.post(
                        f"/matches/{m['id']}/override",
                        data={"try_no": m["try_no"], "pair_token": token,
                              "new_winner_id": new_winner},
                        follow_redirects=True,
                    )
                    if r.status_code >= 500:
                        note("override", r.status_code)
                except Exception as exc:
                    note("override", exc)

        def result_writer():
            c = self.app.test_client()
            while not stop.is_set():
                m = self.match_row("1/4 决赛 1")
                if not m or m["status"] not in ("ready", "live"):
                    continue
                token = f"{m['team1_id'] or 0}-{m['team2_id'] or 0}"
                try:
                    r = c.post(
                        f"/matches/{m['id']}/result",
                        data={"try_no": m["try_no"], "pair_token": token,
                              "winner_id": m["team1_id"]},
                        follow_redirects=True,
                    )
                    if r.status_code >= 500:
                        note("result", r.status_code)
                except Exception as exc:
                    note("result", exc)

        def resetter():
            c = self.app.test_client()
            for i in range(3):
                threading.Event().wait(0.05)
                try:
                    c.post("/reset", data={"confirm": "yes"})
                    r = c.post("/setup", data={f"team{k}": f"R{i}T{k}" for k in range(1, 9)})
                    if r.status_code >= 500:
                        note("reset/setup", r.status_code)
                except Exception as exc:
                    note("reset/setup", exc)

        threads = [
            threading.Thread(target=reader, args=(i,)) for i in range(3)
        ] + [
            threading.Thread(target=override_writer),
            threading.Thread(target=result_writer),
            threading.Thread(target=resetter),
        ]
        for t in threads:
            t.start()
        for t in threads[3:]:
            t.join(30)
        stop.set()
        for t in threads[:3]:
            t.join(30)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])

        # DB-level invariants after the storm.
        conn = connect_db(self.db_path)
        try:
            bad_history = conn.execute(
                "SELECT COUNT(*) AS n FROM attempt_history h "
                "JOIN matches m ON m.id = h.match_id WHERE h.try_no >= m.try_no"
            ).fetchone()["n"]
            orphan_decisions = conn.execute(
                "SELECT COUNT(*) AS n FROM decisions d "
                "WHERE NOT EXISTS ("
                "  SELECT 1 FROM attempt_history h "
                "  WHERE h.match_id = d.match_id AND h.try_no = d.try_no "
                "    AND h.event_type = 'overridden')"
            ).fetchone()["n"]
        finally:
            conn.close()
        self.assertEqual(bad_history, 0)
        self.assertEqual(orphan_decisions, 0)


if __name__ == "__main__":
    unittest.main()

"""Small unit checks for schema, pairing token, and bracket sync invariants."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import create_app  # noqa: E402


class ScoreboardUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = create_app(
            {
                "DATABASE_PATH": os.path.join(self.tmp, "unit.db"),
                "TESTING": True,
                "SECRET_KEY": "unit",
            }
        )
        self.client = self.app.test_client()
        names = ["A", "B", "C", "D", "E", "F", "G", "H"]
        self.client.post(
            "/setup", data={f"team{i}": n for i, n in enumerate(names, 1)}
        )

    def db_rows(self):
        with self.app.app_context():
            db = self.app.get_db()
            return [dict(r) for r in db.execute("SELECT * FROM matches ORDER BY id")]

    def token(self, match_id):
        with self.app.app_context():
            row = self.app.get_db().execute(
                "SELECT team1_id, team2_id FROM matches WHERE id = ?", (match_id,)
            ).fetchone()
        return f"{row['team1_id'] or 0}-{row['team2_id'] or 0}"

    def submit(self, match_id, path, **data):
        try_no = next(
            m["try_no"] for m in self.db_rows() if m["id"] == match_id
        )
        return self.client.post(
            f"/matches/{match_id}/{path}",
            data={"try_no": try_no, "pair_token": self.token(match_id), **data},
            follow_redirects=True,
        )

    def test_seeded_bracket_shape(self):
        rows = self.db_rows()
        self.assertEqual(len(rows), 7)
        self.assertEqual([r["status"] for r in rows[:4]], ["ready"] * 4)
        self.assertEqual({r["round"] for r in rows}, {"QF", "SF", "F"})
        self.assertEqual(rows[4]["source1_id"], rows[0]["id"])
        self.assertEqual(rows[4]["source2_id"], rows[1]["id"])
        self.assertEqual(rows[6]["source1_id"], rows[4]["id"])
        self.assertEqual(rows[6]["source2_id"], rows[5]["id"])

    def test_bracket_pairings_by_seed(self):
        with self.app.app_context():
            db = self.app.get_db()
            teams = {
                r["seed"]: r["id"]
                for r in db.execute("SELECT id, seed FROM teams").fetchall()
            }
        rows = self.db_rows()
        self.assertEqual(
            [(r["team1_id"], r["team2_id"]) for r in rows[:4]],
            [
                (teams[1], teams[8]),
                (teams[4], teams[5]),
                (teams[3], teams[6]),
                (teams[2], teams[7]),
            ],
        )

    def test_report_result_and_advance(self):
        with self.app.app_context():
            db = self.app.get_db()
            q1 = db.execute("SELECT id FROM matches WHERE round='QF' AND slot=1").fetchone()["id"]
            q2 = db.execute("SELECT id FROM matches WHERE round='QF' AND slot=2").fetchone()["id"]
            sf = db.execute("SELECT id FROM matches WHERE round='SF' AND slot=1").fetchone()["id"]
            a = db.execute("SELECT id FROM teams WHERE seed=1").fetchone()["id"]
            d = db.execute("SELECT id FROM teams WHERE seed=4").fetchone()["id"]
        self.submit(q1, "result", winner_id=a)
        self.submit(q2, "result", winner_id=d)
        sf_row = next(r for r in self.db_rows() if r["id"] == sf)
        self.assertEqual(sf_row["status"], "ready")
        self.assertEqual((sf_row["team1_id"], sf_row["team2_id"]), (a, d))

    def test_partial_upstream_keeps_next_pending(self):
        with self.app.app_context():
            db = self.app.get_db()
            q1 = db.execute("SELECT id FROM matches WHERE round='QF' AND slot=1").fetchone()["id"]
            sf = db.execute("SELECT id FROM matches WHERE round='SF' AND slot=1").fetchone()["id"]
            a = db.execute("SELECT id FROM teams WHERE seed=1").fetchone()["id"]
        self.submit(q1, "result", winner_id=a)
        sf_row = next(r for r in self.db_rows() if r["id"] == sf)
        self.assertEqual(sf_row["status"], "pending")
        self.assertEqual((sf_row["team1_id"], sf_row["team2_id"]), (a, None))

    def test_result_requires_valid_winner(self):
        r = self.submit(1, "result", winner_id=999)
        self.assertIn("请选择本场两队中的胜方", r.get_data(as_text=True))
        self.assertEqual(self.db_rows()[0]["status"], "ready")

    def test_setup_name_validation(self):
        self.client.post("/reset", data={"confirm": "yes"})
        r = self.client.post(
            "/setup",
            data={f"team{i}": ("Dup" if i < 3 else f"T{i}") for i in range(1, 9)},
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("不能重复", r.get_data(as_text=True))

    def test_healthz(self):
        r = self.client.get("/healthz")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), {"status": "ok"})


if __name__ == "__main__":
    unittest.main()

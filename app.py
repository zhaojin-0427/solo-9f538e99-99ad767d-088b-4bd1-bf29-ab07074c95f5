"""Eight-team single-elimination scoreboard.

Core rule: an override (or a missing participant caused by one) invalidates
every downstream attempt whose pairing changes.  Invalidated attempts are
archived and their report page is permanently read-only; the match slot gets
a new attempt number which can be reopened only after both sides are known.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
from typing import Any, Iterable

from flask import (
    Flask,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)

ROUND_ORDER = {"QF": 0, "SF": 1, "F": 2}
ROUND_TITLE = {"QF": "1/4 决赛", "SF": "半决赛", "F": "决赛"}
STATUS_LABEL = {
    "pending": "待上游赛果",
    "ready": "可开赛",
    "live": "进行中",
    "completed": "已结束",
    "stopped": "停赛（缺队）",
    "replay": "待重赛（需重开）",
}
STATUS_CLASS = {
    "pending": "pending",
    "ready": "ready",
    "live": "live",
    "completed": "completed",
    "stopped": "stopped",
    "replay": "replay",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seed INTEGER NOT NULL UNIQUE,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE
);

CREATE TABLE IF NOT EXISTS matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round TEXT NOT NULL CHECK (round IN ('QF', 'SF', 'F')),
    slot INTEGER NOT NULL,
    label TEXT NOT NULL,
    source1_id INTEGER REFERENCES matches(id),
    source2_id INTEGER REFERENCES matches(id),
    fixed_team1_id INTEGER REFERENCES teams(id),
    fixed_team2_id INTEGER REFERENCES teams(id),
    team1_id INTEGER REFERENCES teams(id),
    team2_id INTEGER REFERENCES teams(id),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'ready', 'live', 'completed', 'stopped', 'replay')),
    winner_id INTEGER REFERENCES teams(id),
    try_no INTEGER NOT NULL DEFAULT 1,
    result_note TEXT,
    changed_by_override INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (round, slot)
);

CREATE TABLE IF NOT EXISTS attempt_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER NOT NULL REFERENCES matches(id),
    try_no INTEGER NOT NULL,
    team1_id INTEGER REFERENCES teams(id),
    team2_id INTEGER REFERENCES teams(id),
    winner_id INTEGER REFERENCES teams(id),
    status_at_end TEXT NOT NULL,
    result_note TEXT,
    event_type TEXT NOT NULL CHECK (event_type IN ('invalidated', 'overridden')),
    reason TEXT,
    caused_by_match_id INTEGER REFERENCES matches(id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER NOT NULL REFERENCES matches(id),
    try_no INTEGER NOT NULL,
    old_winner_id INTEGER REFERENCES teams(id),
    new_winner_id INTEGER REFERENCES teams(id),
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_history_match ON attempt_history(match_id, try_no);
CREATE INDEX IF NOT EXISTS idx_matches_round ON matches(round, slot);
"""


class UserError(Exception):
    """A validation problem that should be shown to the user."""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def connect_db(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(path: str) -> None:
    conn = connect_db(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


@contextmanager
def read_snapshot(conn: sqlite3.Connection):
    """Pin one committed tournament state for a whole page load.

    A deferred read transaction: every SELECT inside sees the same committed
    snapshot, so a page can never mix pre-/post-override data.  In WAL mode
    readers never block writers, so a slow page load does not stop other
    referees from reporting results or submitting overrides.
    """
    conn.execute("BEGIN")
    try:
        yield
    finally:
        conn.execute("ROLLBACK")


def create_app(test_config: dict[str, Any] | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=True)
    default_db = os.path.join(app.instance_path, "scoreboard.db")
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-only-change-me"),
        DATABASE_PATH=os.environ.get("DATABASE_PATH", default_db),
    )
    if test_config:
        app.config.update(test_config)

    init_db(app.config["DATABASE_PATH"])

    def get_db() -> sqlite3.Connection:
        if "db" not in g:
            g.db = connect_db(app.config["DATABASE_PATH"])
        return g.db

    app.get_db = get_db  # type: ignore[attr-defined]

    @app.teardown_appcontext
    def close_db(_exc: BaseException | None) -> None:
        db = g.pop("db", None)
        if db is not None:
            db.close()

    # ---------------------------------------------------------------- helpers

    def team_map(db: sqlite3.Connection) -> dict[int, dict[str, Any]]:
        rows = db.execute("SELECT id, seed, name FROM teams ORDER BY seed").fetchall()
        return {r["id"]: dict(r) for r in rows}

    def all_matches(db: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = db.execute(
            "SELECT * FROM matches ORDER BY "
            "CASE round WHEN 'QF' THEN 0 WHEN 'SF' THEN 1 ELSE 2 END, slot, id"
        ).fetchall()
        return [dict(r) for r in rows]

    def find_match(db: sqlite3.Connection, match_id: int) -> dict[str, Any] | None:
        row = db.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
        return dict(row) if row is not None else None

    def pair_token(match: dict[str, Any]) -> str:
        return f"{match['team1_id'] or 0}-{match['team2_id'] or 0}"

    def history_for(db: sqlite3.Connection, match_id: int, try_no: int | None = None):
        sql = (
            "SELECT h.*, t1.name AS team1_name, t2.name AS team2_name, "
            "w.name AS winner_name, m.label AS caused_by_label "
            "FROM attempt_history h "
            "LEFT JOIN teams t1 ON t1.id = h.team1_id "
            "LEFT JOIN teams t2 ON t2.id = h.team2_id "
            "LEFT JOIN teams w ON w.id = h.winner_id "
            "LEFT JOIN matches m ON m.id = h.caused_by_match_id "
            "WHERE h.match_id = ?"
        )
        params: list[Any] = [match_id]
        if try_no is not None:
            sql += " AND h.try_no = ?"
            params.append(try_no)
        sql += " ORDER BY h.id DESC"
        return db.execute(sql, params).fetchall()

    def decisions_for(db: sqlite3.Connection, match_id: int):
        return db.execute(
            "SELECT d.*, o.name AS old_winner_name, n.name AS new_winner_name "
            "FROM decisions d "
            "LEFT JOIN teams o ON o.id = d.old_winner_id "
            "LEFT JOIN teams n ON n.id = d.new_winner_id "
            "WHERE d.match_id = ? ORDER BY d.id DESC",
            (match_id,),
        ).fetchall()

    def archive_attempt(
        db: sqlite3.Connection,
        match: dict[str, Any],
        event_type: str,
        reason: str,
        caused_by: int | None,
    ) -> None:
        db.execute(
            "INSERT INTO attempt_history "
            "(match_id, try_no, team1_id, team2_id, winner_id, status_at_end, "
            " result_note, event_type, reason, caused_by_match_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                match["id"],
                match["try_no"],
                match["team1_id"],
                match["team2_id"],
                match["winner_id"],
                match["status"],
                match["result_note"],
                event_type,
                reason,
                caused_by,
                utc_now(),
            ),
        )

    def expected_pair(
        state: dict[int, dict[str, Any]], match: dict[str, Any]
    ) -> tuple[int | None, int | None]:
        if match["round"] == "QF":
            if match["fixed_team1_id"] and match["fixed_team2_id"]:
                return match["fixed_team1_id"], match["fixed_team2_id"]
            return match["team1_id"], match["team2_id"]
        s1 = state.get(match["source1_id"])
        s2 = state.get(match["source2_id"])
        w1 = s1["winner_id"] if s1 and s1["status"] == "completed" else None
        w2 = s2["winner_id"] if s2 and s2["status"] == "completed" else None
        return w1, w2

    def sync_bracket(
        db: sqlite3.Connection,
        reason: str,
        caused_by: int | None,
        is_override: bool = False,
    ) -> list[dict[str, Any]]:
        """Re-derive every pair from current winners and void changed attempts.

        Rounds are processed in order so clearing an invalidated winner
        immediately propagates to the next round.  Only attempts that were
        started/finished are archived; an unplayed pairing is simply refreshed.
        """
        state = {m["id"]: m for m in all_matches(db)}
        affected: list[dict[str, Any]] = []

        for match in sorted(
            state.values(),
            key=lambda m: (ROUND_ORDER[m["round"]], m["slot"], m["id"]),
        ):
            exp1, exp2 = expected_pair(state, match)
            if exp1 == match["team1_id"] and exp2 == match["team2_id"]:
                continue

            old_status = match["status"]
            action: str

            if old_status in ("live", "completed"):
                archive_attempt(db, match, "invalidated", reason, caused_by)
                new_try = match["try_no"] + 1
                new_status = "replay" if exp1 and exp2 else "stopped"
                winner = None
                result_note = None
                started_at = None
                finished_at = None
                action = "invalidated"
            else:
                new_try = match["try_no"]
                winner = match["winner_id"]
                result_note = match["result_note"]
                started_at = match["started_at"]
                finished_at = match["finished_at"]
                if old_status in ("stopped", "replay"):
                    # A previously voided attempt still needs a manual reopen.
                    new_status = "replay" if exp1 and exp2 else "stopped"
                else:
                    new_status = "ready" if exp1 and exp2 else "pending"
                action = "rescheduled"

            changed_flag = match["changed_by_override"]
            if is_override or action == "invalidated":
                changed_flag = 1

            db.execute(
                "UPDATE matches SET team1_id = ?, team2_id = ?, status = ?, "
                "winner_id = ?, try_no = ?, result_note = ?, started_at = ?, "
                "finished_at = ?, changed_by_override = ?, updated_at = ? "
                "WHERE id = ?",
                (
                    exp1,
                    exp2,
                    new_status,
                    winner,
                    new_try,
                    result_note,
                    started_at,
                    finished_at,
                    changed_flag,
                    utc_now(),
                    match["id"],
                ),
            )
            updated = dict(state[match["id"]])
            updated.update(
                team1_id=exp1,
                team2_id=exp2,
                status=new_status,
                winner_id=winner,
                try_no=new_try,
                result_note=result_note,
                started_at=started_at,
                finished_at=finished_at,
                changed_by_override=changed_flag,
            )
            state[match["id"]] = updated
            affected.append(
                {
                    "id": match["id"],
                    "label": match["label"],
                    "action": action,
                    "status": new_status,
                    "try_no": new_try,
                }
            )

        return affected

    def downstream_matches(
        db: sqlite3.Connection, match_id: int
    ) -> list[dict[str, Any]]:
        matches = all_matches(db)
        wanted = {match_id}
        result: list[dict[str, Any]] = []
        # Repeated passes are enough for this seven-match fixed bracket.
        for m in sorted(
            matches,
            key=lambda x: (ROUND_ORDER[x["round"]], x["slot"], x["id"]),
        ):
            if m["id"] == match_id:
                continue
            if m["source1_id"] in wanted or m["source2_id"] in wanted:
                wanted.add(m["id"])
                result.append(m)
        return result

    def setup_state(db: sqlite3.Connection) -> dict[str, Any]:
        teams = db.execute("SELECT COUNT(*) AS n FROM teams").fetchone()["n"]
        matches = db.execute("SELECT COUNT(*) AS n FROM matches").fetchone()["n"]
        return {"teams": teams, "matches": matches}

    def tournament_gone(db: sqlite3.Connection) -> bool:
        return setup_state(db)["teams"] != 8

    def reset_notice_redirect():
        flash("赛事已重置，所有场次与记录已清空；请查看当前签表或重新录入队名。", "error")
        return redirect(url_for("setup"))

    def post_commit_redirect(db: sqlite3.Connection, match_id: int, try_no: int):
        """Back to the match page, unless the tournament was reset after commit."""
        if tournament_gone(db):
            flash("提醒：本次结果已入账，但赛事随后被重置，相关记录已清空。", "error")
            return redirect(url_for("setup"))
        return redirect(url_for("match_detail", match_id=match_id, **{"try": try_no}))

    def form_error_redirect(match_id: int, try_no: int | None):
        if try_no is None:
            return redirect(url_for("bracket"))
        return redirect(url_for("match_detail", match_id=match_id, **{"try": try_no}))

    # -------------------------------------------------------------- app setup

    def require_tournament(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            db = get_db()
            if setup_state(db)["teams"] != 8:
                # First visit to the bracket stays a silent redirect; anything
                # else (stale form posts, old bookmarks) gets an explanation.
                if request.method != "GET" or request.path != "/":
                    flash("赛事已重置或尚未建立，请从当前签表/队名录入页继续。", "error")
                return redirect(url_for("setup"))
            return view(*args, **kwargs)

        return wrapper

    @app.context_processor
    def template_globals():
        return {
            "status_label": STATUS_LABEL,
            "status_class": STATUS_CLASS,
            "round_title": ROUND_TITLE,
        }

    # --------------------------------------------------------------- setup/routes

    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        db = get_db()
        state = setup_state(db)
        if request.method == "POST":
            if state["teams"]:
                flash("赛事已建立；如需重开赛事请先重置。", "error")
                return redirect(url_for("bracket"))
            raw = [(request.form.get(f"team{i}") or "").strip() for i in range(1, 9)]
            if any(not name for name in raw):
                flash("8 个队名都必须填写。", "error")
                return render_template("setup.html", state=state, names=raw), 400
            folded = [name.casefold() for name in raw]
            if len(set(folded)) != 8:
                flash("队名不能重复（忽略大小写）。", "error")
                return render_template("setup.html", state=state, names=raw), 400

            try:
                with transaction(db):
                    if setup_state(db)["teams"]:
                        raise UserError("赛事已建立。")
                    for seed, name in enumerate(raw, start=1):
                        db.execute(
                            "INSERT INTO teams (seed, name) VALUES (?, ?)", (seed, name)
                        )
                    ids = {
                        r["seed"]: r["id"]
                        for r in db.execute("SELECT id, seed FROM teams").fetchall()
                    }
                    pairs = [(1, 8), (4, 5), (3, 6), (2, 7)]
                    qf_ids = []
                    for slot, (s1, s2) in enumerate(pairs, start=1):
                        cur = db.execute(
                            "INSERT INTO matches "
                            "(round, slot, label, fixed_team1_id, fixed_team2_id, "
                            " team1_id, team2_id, status, updated_at) "
                            "VALUES ('QF', ?, ?, ?, ?, ?, ?, 'ready', ?)",
                            (
                                slot,
                                f"1/4 决赛 {slot}",
                                ids[s1],
                                ids[s2],
                                ids[s1],
                                ids[s2],
                                utc_now(),
                            ),
                        )
                        qf_ids.append(cur.lastrowid)

                    sf1 = db.execute(
                        "INSERT INTO matches "
                        "(round, slot, label, source1_id, source2_id, status, updated_at) "
                        "VALUES ('SF', 1, '半决赛 1', ?, ?, 'pending', ?)",
                        (qf_ids[0], qf_ids[1], utc_now()),
                    ).lastrowid
                    sf2 = db.execute(
                        "INSERT INTO matches "
                        "(round, slot, label, source1_id, source2_id, status, updated_at) "
                        "VALUES ('SF', 2, '半决赛 2', ?, ?, 'pending', ?)",
                        (qf_ids[2], qf_ids[3], utc_now()),
                    ).lastrowid
                    db.execute(
                        "INSERT INTO matches "
                        "(round, slot, label, source1_id, source2_id, status, updated_at) "
                        "VALUES ('F', 1, '决赛', ?, ?, 'pending', ?)",
                        (sf1, sf2, utc_now()),
                    )
            except (UserError, sqlite3.IntegrityError):
                flash("赛事已建立；如需重开赛事请先重置。", "error")
                return redirect(url_for("bracket") if setup_state(db)["teams"] else url_for("setup"))
            flash("签表已生成，1/4 决赛可以开赛。", "ok")
            return redirect(url_for("bracket"))
        return render_template("setup.html", state=state, names=[""] * 8)

    @app.get("/healthz")
    def healthz():
        get_db().execute("SELECT 1").fetchone()
        return {"status": "ok"}

    @app.post("/reset")
    def reset():
        db = get_db()
        if request.form.get("confirm") != "yes":
            flash("重置需要确认。", "error")
            return redirect(url_for("bracket") if setup_state(db)["teams"] else url_for("setup"))
        with transaction(db):
            db.execute("DELETE FROM attempt_history")
            db.execute("DELETE FROM decisions")
            db.execute("DELETE FROM matches")
            db.execute("DELETE FROM teams")
        flash("赛事已重置，请重新录入队名。", "ok")
        return redirect(url_for("setup"))

    @app.get("/")
    @require_tournament
    def bracket():
        db = get_db()
        with read_snapshot(db):
            # Re-check inside the snapshot: a reset may have committed after
            # the decorator's check; never render from a mixed state.
            if tournament_gone(db):
                return redirect(url_for("setup"))
            teams = team_map(db)
            matches = all_matches(db)
        by_id = {m["id"]: m for m in matches}
        alerts = [m for m in matches if m["status"] in ("stopped", "replay")]
        playable = [m for m in matches if m["status"] in ("ready", "live")]
        by_round = {
            "QF": [m for m in matches if m["round"] == "QF"],
            "SF": [m for m in matches if m["round"] == "SF"],
            "F": [m for m in matches if m["round"] == "F"],
        }
        return render_template(
            "bracket.html",
            teams=teams,
            matches=matches,
            by_round=by_round,
            alerts=alerts,
            playable=playable,
            by_id=by_id,
        )

    @app.get("/matches/<int:match_id>")
    @require_tournament
    def match_detail(match_id: int):
        db = get_db()
        view_try = request.args.get("try", type=int)
        # Everything the template needs is gathered from one committed
        # snapshot: the match row, its archives, decisions and downstream
        # list can never come from different points in time.
        with read_snapshot(db):
            match = find_match(db, match_id)
            context = None
            if match is not None:
                teams = team_map(db)
                if view_try is None:
                    view_try = match["try_no"]
                if view_try != match["try_no"]:
                    rows = history_for(db, match_id, view_try)
                    if rows:
                        context = dict(
                            match=match,
                            teams=teams,
                            view_try=view_try,
                            archived=True,
                            history=rows,
                            decisions=[],
                            can_start=False,
                            can_report=False,
                            can_override=False,
                            can_reopen=False,
                            downstream=[],
                            pair_token=pair_token(match),
                        )
                else:
                    history = history_for(db, match_id)
                    decisions = decisions_for(db, match_id)
                    both_known = bool(match["team1_id"] and match["team2_id"])
                    context = dict(
                        match=match,
                        teams=teams,
                        view_try=view_try,
                        archived=False,
                        history=history,
                        decisions=decisions,
                        can_start=match["status"] == "ready" and both_known,
                        can_report=match["status"] in ("ready", "live") and both_known,
                        can_override=match["status"] == "completed",
                        can_reopen=match["status"] in ("stopped", "replay") and both_known,
                        downstream=downstream_matches(db, match_id),
                        pair_token=pair_token(match),
                    )
        if match is None:
            if tournament_gone(db):
                return reset_notice_redirect()
            abort(404)
        if context is None:
            abort(404)
        return render_template("match.html", **context)

    @app.post("/matches/<int:match_id>/start")
    @require_tournament
    def start_match(match_id: int):
        db = get_db()
        posted_try = request.form.get("try_no", type=int)
        redirect_try = None
        try:
            with transaction(db):
                match = find_match(db, match_id)
                if match is None:
                    raise UserError("赛事已重置，该场次已不存在；本次开赛未入账。")
                redirect_try = match["try_no"]
                if posted_try != match["try_no"]:
                    raise UserError("该报分页已过期（作废场次不能开赛）。")
                if request.form.get("pair_token") != pair_token(match):
                    raise UserError("对阵已变化，此页已过期；请从签表重新进入。")
                if match["status"] == "live":
                    raise UserError("比赛已经开始了。")
                if match["status"] != "ready":
                    raise UserError("本场当前不能开赛，请先完成上游比赛或重开本场。")
                if not (match["team1_id"] and match["team2_id"]):
                    raise UserError("双方未齐，不能开赛。")
                db.execute(
                    "UPDATE matches SET status = 'live', started_at = ?, updated_at = ? "
                    "WHERE id = ?",
                    (utc_now(), utc_now(), match_id),
                )
            flash("比赛已开始。", "ok")
        except UserError as exc:
            flash(str(exc), "error")
            return form_error_redirect(match_id, redirect_try)
        return post_commit_redirect(db, match_id, redirect_try)

    @app.post("/matches/<int:match_id>/result")
    @require_tournament
    def report_result(match_id: int):
        db = get_db()
        posted_try = request.form.get("try_no", type=int)
        redirect_try = None
        try:
            with transaction(db):
                match = find_match(db, match_id)
                if match is None:
                    raise UserError("赛事已重置，该场次已不存在；本次报分未入账。")
                redirect_try = match["try_no"]
                if posted_try != match["try_no"]:
                    raise UserError(
                        f"这张报分页属于已作废的第 {posted_try or '?'} 次尝试，"
                        "不能交赛果；请从签表进入当前版本。"
                    )
                if request.form.get("pair_token") != pair_token(match):
                    raise UserError("对阵已变化，此报分页已过期；请从签表重新进入。")
                if match["status"] not in ("ready", "live"):
                    raise UserError("本场当前不可报分（停赛/待重赛/已结束）。")
                if not (match["team1_id"] and match["team2_id"]):
                    raise UserError("双方未齐，不能交赛果。")
                winner = request.form.get("winner_id", type=int)
                if winner is None or winner not in (match["team1_id"], match["team2_id"]):
                    raise UserError("请选择本场两队中的胜方。")
                note = (request.form.get("note") or "").strip()[:500]
                db.execute(
                    "UPDATE matches SET status = 'completed', winner_id = ?, "
                    "result_note = ?, finished_at = ?, updated_at = ? WHERE id = ?",
                    (winner, note or None, utc_now(), utc_now(), match_id),
                )
                affected = sync_bracket(
                    db,
                    reason=f"上游《{match['label']}》产生赛果，晋级路线重算",
                    caused_by=match_id,
                )
                # Build the feedback inside the transaction so the winner and
                # affected-match prompts always describe THIS committed
                # operation, even if the tournament is reset right after.
                names = team_map(db)
                extra = summarize_affected(affected, names)
                message = (
                    f"《{match['label']}》赛果已登记：{names[winner]['name']} 胜。"
                    + (" " + extra if extra else "")
                )
            flash(message, "ok")
        except UserError as exc:
            flash(str(exc), "error")
            return form_error_redirect(match_id, redirect_try)
        return post_commit_redirect(db, match_id, redirect_try)

    @app.post("/matches/<int:match_id>/reopen")
    @require_tournament
    def reopen_match(match_id: int):
        db = get_db()
        posted_try = request.form.get("try_no", type=int)
        redirect_try = None
        try:
            with transaction(db):
                match = find_match(db, match_id)
                if match is None:
                    raise UserError("赛事已重置，该场次已不存在；本次重开未入账。")
                redirect_try = match["try_no"]
                if posted_try != match["try_no"]:
                    raise UserError("该页属于已作废的历史尝试，不能重开；请使用当前版本。")
                if request.form.get("pair_token") != pair_token(match):
                    raise UserError("对阵已变化，此页已过期；请从签表重新进入。")
                if match["status"] not in ("stopped", "replay"):
                    raise UserError("只有停赛或待重赛的场次才需要重开。")
                if not (match["team1_id"] and match["team2_id"]):
                    raise UserError("双方未齐，不能重开本场。")
                db.execute(
                    "UPDATE matches SET status = 'ready', started_at = NULL, "
                    "finished_at = NULL, updated_at = ? WHERE id = ?",
                    (utc_now(), match_id),
                )
                message = f"《{match['label']}》已重开，双方齐整，可以开赛/报分。"
            flash(message, "ok")
        except UserError as exc:
            flash(str(exc), "error")
            return form_error_redirect(match_id, redirect_try)
        return post_commit_redirect(db, match_id, redirect_try)

    @app.route("/matches/<int:match_id>/override", methods=["GET", "POST"])
    @require_tournament
    def override_result(match_id: int):
        db = get_db()
        if request.method == "GET":
            # Confirmation page: match, teams, downstream and archives all
            # come from the same committed snapshot.
            with read_snapshot(db):
                match = find_match(db, match_id)
                context = None
                if match is not None and match["status"] == "completed":
                    context = dict(
                        match=match,
                        teams=team_map(db),
                        downstream=downstream_matches(db, match_id),
                        history=history_for(db, match_id),
                        pair_token=pair_token(match),
                    )
            if match is None:
                if tournament_gone(db):
                    return reset_notice_redirect()
                abort(404)
            if context is None:
                flash("只有已结束且当前有效的场次才能改判。", "error")
                return redirect(
                    url_for("match_detail", match_id=match_id, **{"try": match["try_no"]})
                )
            return render_template("override.html", **context)

        posted_try = request.form.get("try_no", type=int)
        redirect_try = None
        try:
            with transaction(db):
                current = find_match(db, match_id)
                if current is None:
                    raise UserError("赛事已重置，该场次已不存在；本次改判未入账。")
                redirect_try = current["try_no"]
                if posted_try != current["try_no"]:
                    raise UserError("该改判页已过期，请重新打开当前场次。")
                if request.form.get("pair_token") != pair_token(current):
                    raise UserError("对阵已变化，此改判页已过期；请重新打开当前场次。")
                if current["status"] != "completed":
                    raise UserError("该场赛果已变化，不能按此页改判。")
                new_winner = request.form.get("new_winner_id", type=int)
                if new_winner is None or new_winner not in (
                    current["team1_id"],
                    current["team2_id"],
                ):
                    raise UserError("新胜方必须是本场两队之一。")
                if new_winner == current["winner_id"]:
                    raise UserError("新胜方与原胜方相同，无需改判。")
                note = (request.form.get("note") or "").strip()[:500]
                old_winner = current["winner_id"]
                archive_attempt(
                    db,
                    current,
                    "overridden",
                    note or "裁判改判",
                    None,
                )
                db.execute(
                    "INSERT INTO decisions "
                    "(match_id, try_no, old_winner_id, new_winner_id, note, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (match_id, current["try_no"], old_winner, new_winner, note or None, utc_now()),
                )
                # The overridden result becomes its own archived attempt; the
                # match continues as a new, completed attempt with the new winner.
                db.execute(
                    "UPDATE matches SET winner_id = ?, result_note = ?, "
                    "try_no = ?, changed_by_override = 1, updated_at = ? WHERE id = ?",
                    (
                        new_winner,
                        note or None,
                        current["try_no"] + 1,
                        utc_now(),
                        match_id,
                    ),
                )
                affected = sync_bracket(
                    db,
                    reason=f"《{current['label']}》改判，晋级路线重算",
                    caused_by=match_id,
                    is_override=True,
                )
                # Feedback is built from the same transaction's state so the
                # named winner and affected matches match THIS override.
                names = team_map(db)
                extra = summarize_affected(affected, names)
                message = (
                    f"《{current['label']}》已改判：{names[old_winner]['name']} → "
                    f"{names[new_winner]['name']}。"
                    + (" " + extra if extra else " 下游对阵未变，无需作废。")
                )
            flash(message, "ok")
        except UserError as exc:
            flash(str(exc), "error")
            return form_error_redirect(match_id, redirect_try)
        return post_commit_redirect(db, match_id, redirect_try)

    def summarize_affected(
        affected: Iterable[dict[str, Any]], names: dict[int, dict[str, Any]]
    ) -> str:
        if not affected:
            return ""
        parts = []
        for item in affected:
            if item["action"] == "invalidated":
                if item["status"] == "stopped":
                    parts.append(f"《{item['label']}》原记录作废并停赛（缺队，不能重开）")
                else:
                    parts.append(f"《{item['label']}》原记录作废，双方已齐待重开")
            else:
                parts.append(f"《{item['label']}》对阵已更新")
        return "；".join(parts) + "。"

    @app.get("/history")
    @require_tournament
    def history():
        db = get_db()
        # Archives and decisions are written in the same transaction, so they
        # must also be read in one: a decision can never appear without its
        # archived attempt.
        with read_snapshot(db):
            names = team_map(db)
            rows = db.execute(
                "SELECT h.*, m.label AS match_label, t1.name AS team1_name, "
                "t2.name AS team2_name, w.name AS winner_name, c.label AS caused_by_label "
                "FROM attempt_history h "
                "JOIN matches m ON m.id = h.match_id "
                "LEFT JOIN teams t1 ON t1.id = h.team1_id "
                "LEFT JOIN teams t2 ON t2.id = h.team2_id "
                "LEFT JOIN teams w ON w.id = h.winner_id "
                "LEFT JOIN matches c ON c.id = h.caused_by_match_id "
                "ORDER BY h.id DESC"
            ).fetchall()
            decisions = db.execute(
                "SELECT d.*, m.label AS match_label, o.name AS old_name, n.name AS new_name "
                "FROM decisions d JOIN matches m ON m.id = d.match_id "
                "LEFT JOIN teams o ON o.id = d.old_winner_id "
                "LEFT JOIN teams n ON n.id = d.new_winner_id "
                "ORDER BY d.id DESC"
            ).fetchall()
        return render_template("history.html", rows=rows, decisions=decisions, teams=names)

    return app


if __name__ == "__main__":
    create_app().run(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
        debug=os.environ.get("FLASK_DEBUG") == "1",
    )

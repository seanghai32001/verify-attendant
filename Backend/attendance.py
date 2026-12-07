"""
attendance.py
-------------
Student absence per class session.
  "absent" = ឈប់ (absent)      "leave" = ច្បាប់ (absent with permission)

A session = one class + one time slot + one date (Phnom Penh date). Time, class and
subject are copied into the session so schedule edits do not rewrite history.

Teacher routes (logged in to that institution only):
    GET  /api/attendance/{username}/status?class_id=&date=   marks of that class today, per slot
    POST /api/attendance/{username}/add                      add marks, never removes others
         {"class_id", "slot_id", "student_ids": [...], "reason": "absent"|"leave"}
    GET  /api/attendance/{username}/sessions?date=YYYY-MM-DD
    POST /api/attendance/{username}/mark                     replace the whole list of a session
    GET  /api/attendance/{username}/summary?date_from=&date_to=

Locking: students already marked in a session cannot be messaged in that session
(see assert_not_locked, used by class_manager.tg_send_messages).
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

import database as db

TZ = ZoneInfo(os.environ.get("APP_TIMEZONE", "Asia/Phnom_Penh"))
REASONS = ("absent", "leave")
MAX_RANGE_DAYS = 366

router = APIRouter(prefix="/api/attendance", tags=["attendance"])
_require_owner: Optional[Callable[[Request, str], None]] = None


def configure(require_owner: Callable[[Request, str], None]) -> None:
    global _require_owner
    _require_owner = require_owner


def _owner(request: Request, username: str) -> None:
    if _require_owner is None:
        raise HTTPException(500, "Attendance auth is not configured")
    _require_owner(request, username)


# ------------------------------------------------------------
# Helpers
# ------------------------------------------------------------
def today() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d")


def parse_day(value, field: str = "date") -> Optional[str]:
    if value in (None, ""):
        return None
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, f"{field} ត្រូវតែជា YYYY-MM-DD") from None


def parse_range(date_from, date_to) -> tuple[str, str]:
    start = parse_day(date_from, "date_from") or today()
    end = parse_day(date_to, "date_to") or start
    if end < start:
        raise HTTPException(400, "date_to ត្រូវតែមិនមុន date_from")
    if (datetime.fromisoformat(end) - datetime.fromisoformat(start)).days > MAX_RANGE_DAYS:
        raise HTTPException(400, f"ចន្លោះកាលបរិច្ឆេទមិនលើសពី {MAX_RANGE_DAYS} ថ្ងៃ")
    return start, end


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _as_ids(values) -> list[int]:
    if not isinstance(values, list):
        raise HTTPException(400, "student_ids ត្រូវតែជាបញ្ជី")
    ids = []
    for v in values:
        if not _is_int(v):
            raise HTTPException(400, "student_id ត្រូវតែជាចំនួនគត់")
        ids.append(v)
    return ids


def _check_reason(reason) -> str:
    if reason not in REASONS:
        raise HTTPException(400, "reason ត្រូវតែជា absent ឬ leave")
    return reason


def _slot_snapshot(conn, username: str, class_id: int, slot_id: int) -> Optional[dict]:
    row = conn.execute(
        """SELECT c.class_name, t.start_time, t.end_time,
                  COALESCE(NULLIF(s.name, ''), c.class_name) AS subject_name
           FROM time_slots t
           JOIN classes c ON c.inst_username = t.inst_username AND c.id = t.class_id
           LEFT JOIN subjects s ON s.inst_username = t.inst_username AND s.id = t.subject_id
           WHERE t.inst_username = ? AND t.class_id = ? AND t.id = ?""",
        (username, class_id, slot_id),
    ).fetchone()
    return dict(row) if row else None


def _ensure_session(conn, username: str, class_id: int, slot_id: int, day: str) -> int:
    slot = _slot_snapshot(conn, username, class_id, slot_id)
    if slot is None:
        raise HTTPException(404, "រកមិនឃើញម៉ោងសិក្សា")
    now = datetime.now(TZ).isoformat(timespec="seconds")
    conn.execute(
        """INSERT INTO attendance_sessions
           (class_id, slot_id, session_date, start_time, end_time, class_name, subject_name, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(class_id, slot_id, session_date) DO UPDATE SET
             start_time = excluded.start_time, end_time = excluded.end_time,
             class_name = excluded.class_name, subject_name = excluded.subject_name""",
        (class_id, slot_id, day, slot["start_time"], slot["end_time"],
         slot["class_name"], slot["subject_name"], now),
    )
    return _session_id(conn, class_id, slot_id, day)


def _session_id(conn, class_id: int, slot_id: int, day: str) -> Optional[int]:
    row = conn.execute(
        "SELECT id FROM attendance_sessions WHERE class_id = ? AND slot_id = ? AND session_date = ?",
        (class_id, slot_id, day),
    ).fetchone()
    return row["id"] if row else None


def _class_students(conn, username: str, class_id: int) -> dict[int, str]:
    return {
        r["id"]: r["student_name"]
        for r in conn.execute(
            "SELECT id, student_name FROM students WHERE inst_username = ? AND class_id = ?",
            (username, class_id),
        )
    }


def _write_marks(conn, session_id: int, names: dict, marks: dict[int, str], now: str) -> None:
    for sid, reason in marks.items():
        conn.execute(
            """INSERT INTO attendance_records
               (session_id, student_id, student_name, reason, notified, marked_at)
               VALUES (?, ?, ?, ?, 0, ?)
               ON CONFLICT(session_id, student_id) DO UPDATE SET
                 reason = excluded.reason, marked_at = excluded.marked_at""",
            (session_id, sid, names[sid], reason, now),
        )


# ------------------------------------------------------------
# Writes used by the rest of the app
# ------------------------------------------------------------
def upsert_marks(username: str, class_id: int, slot_id: int, day: str,
                 student_ids: list[int], reason: str) -> int:
    """Add or change the given students only. Other students in the session are untouched."""
    _check_reason(reason)
    now = datetime.now(TZ).isoformat(timespec="seconds")
    with db.transaction(username) as conn:
        session_id = _ensure_session(conn, username, class_id, slot_id, day)
        names = _class_students(conn, username, class_id)
        if any(sid not in names for sid in student_ids):
            raise HTTPException(403, "សិស្សដែលបានជ្រើស មិនស្ថិតក្នុងថ្នាក់នេះ")
        _write_marks(conn, session_id, names, {sid: reason for sid in student_ids}, now)
    return session_id


def remove_marks(username: str, class_id: int, slot_id: int, day: str,
                 student_ids: list[int], reason: str) -> None:
    """Undo a mark of one reason only (e.g. ច្បាប់ -> green again). Other marks are untouched."""
    _check_reason(reason)
    with db.transaction(username) as conn:
        sid = _session_id(conn, class_id, slot_id, day)
        if sid is None or not student_ids:
            return
        marks = ",".join("?" * len(student_ids))
        conn.execute(
            f"DELETE FROM attendance_records WHERE session_id = ? AND reason = ? AND student_id IN ({marks})",
            [sid, reason, *student_ids],
        )


def save_marks(username: str, class_id: int, slot_id: int, day: str, records: list) -> int:
    """Replace the whole list of a session. records=[] means everyone present."""
    wanted: dict[int, str] = {}
    for item in records:
        if not isinstance(item, dict) or not _is_int(item.get("student_id")):
            raise HTTPException(400, "records: student_id ត្រូវតែជាចំនួនគត់")
        wanted[item["student_id"]] = _check_reason(item.get("reason", "absent"))

    now = datetime.now(TZ).isoformat(timespec="seconds")
    with db.transaction(username) as conn:
        session_id = _ensure_session(conn, username, class_id, slot_id, day)
        names = _class_students(conn, username, class_id)
        if any(sid not in names for sid in wanted):
            raise HTTPException(403, "សិស្សដែលបានជ្រើស មិនស្ថិតក្នុងថ្នាក់នេះ")
        keep = list(wanted)
        if keep:
            marks = ",".join("?" * len(keep))
            conn.execute(
                f"DELETE FROM attendance_records WHERE session_id = ? AND student_id NOT IN ({marks})",
                [session_id, *keep],
            )
        else:
            conn.execute("DELETE FROM attendance_records WHERE session_id = ?", (session_id,))
        _write_marks(conn, session_id, names, wanted, now)
    return session_id


def assert_not_locked(username: str, class_id: int, slot_id, day: str, student_ids: list) -> None:
    """Raise 409 if any of these students is already marked.
    slot_id given  -> only that session. slot_id None -> any session of the class today."""
    with db.read(username) as conn:
        if class_id is None:
            marked = {
                r["student_id"]: r["student_name"]
                for r in conn.execute(
                    """SELECT r.student_id, r.student_name
                       FROM attendance_records r
                       JOIN attendance_sessions s ON s.id = r.session_id
                       WHERE s.session_date = ?""",
                    (day,),
                )
                if r["student_id"] in student_ids
            }
        elif slot_id is None:
            marked = {
                r["student_id"]: r["student_name"]
                for r in conn.execute(
                    """SELECT r.student_id, r.student_name
                       FROM attendance_records r
                       JOIN attendance_sessions s ON s.id = r.session_id
                       WHERE s.class_id = ? AND s.session_date = ?""",
                    (class_id, day),
                )
            }
        else:
            sid = _session_id(conn, class_id, slot_id, day)
            if sid is None:
                return
            marked = {
                r["student_id"]: r["student_name"]
                for r in conn.execute(
                    "SELECT student_id, student_name FROM attendance_records WHERE session_id = ?", (sid,)
                )
            }
    blocked = [marked[s] for s in student_ids if s in marked]
    if blocked:
        raise HTTPException(
            409,
            "សិស្សទាំងនេះបានកត់ត្រាថា ឈប់ ឬ ច្បាប់ រួចហើយ មិនអាចផ្ញើសារបាន៖ " + ", ".join(blocked),
        )


def set_notified(username: str, session_id: int, student_ids: list[int]) -> None:
    if not student_ids:
        return
    with db.transaction(username) as conn:
        for sid in student_ids:
            conn.execute(
                "UPDATE attendance_records SET notified = 1 WHERE session_id = ? AND student_id = ?",
                (session_id, sid),
            )


def day_marks(username: str, class_id: int, day: str) -> dict[str, dict[str, str]]:
    """{slot_id: {student_id: reason}} for one class on one day."""
    with db.read(username) as conn:
        rows = conn.execute(
            """SELECT s.slot_id, r.student_id, r.reason
               FROM attendance_sessions s
               JOIN attendance_records r ON r.session_id = s.id
               WHERE s.class_id = ? AND s.session_date = ?""",
            (class_id, day),
        ).fetchall()
    out: dict[str, dict[str, str]] = {}
    for r in rows:
        out.setdefault(str(r["slot_id"]), {})[str(r["student_id"])] = r["reason"]
    return out


# ------------------------------------------------------------
# Reads for admin overview
# ------------------------------------------------------------
def _load_sessions(conn, where: str, params: list) -> list[dict]:
    """`where` only uses attendance_sessions columns (attendance_records has none of the same names)."""
    sessions = {
        r["id"]: {**dict(r), "students": []}
        for r in conn.execute(
            f"SELECT * FROM attendance_sessions WHERE {where} "
            "ORDER BY session_date, start_time, class_name, id",
            params,
        )
    }
    for r in conn.execute(
        f"""SELECT r.session_id, r.student_id, r.student_name, r.reason, r.notified
            FROM attendance_records r
            JOIN attendance_sessions s ON s.id = r.session_id
            WHERE {where}
            ORDER BY r.student_name""",
        params,
    ):
        sessions[r["session_id"]]["students"].append({
            "student_id": r["student_id"],
            "name": r["student_name"],
            "reason": r["reason"],
            "notified": bool(r["notified"]),
        })
    out = list(sessions.values())
    for s in out:
        s["absent_count"] = sum(1 for x in s["students"] if x["reason"] == "absent")
        s["leave_count"] = sum(1 for x in s["students"] if x["reason"] == "leave")
    return out


def _session_detail(username: str, session_id: int) -> dict:
    with db.read(username) as conn:
        return _load_sessions(conn, "id = ?", [session_id])[0]


def admin_overview(start: str, end: str) -> dict:
    """Institution daily attendance and scheduled class/time details (read-only)."""
    institutions = []
    for inst in db.list_institutions():
        username = inst["inst_username"]
        if not db.school_exists(username):
            continue
        with db.read(username) as conn:
            sessions = _load_sessions(conn, "session_date BETWEEN ? AND ?", [start, end])
            roster = {
                r["id"]: r["student_name"]
                for r in conn.execute(
                    "SELECT id, student_name FROM students WHERE inst_username = ?",
                    (username,),
                )
            }
            slots = [
                dict(r)
                for r in conn.execute(
                    """SELECT c.id AS class_id, c.class_name,
                              COALESCE(NULLIF(subject.name, ''), c.class_name) AS subject_name,
                              t.id AS slot_id, t.start_time, t.end_time,
                              COUNT(student.id) AS student_total
                       FROM classes c
                       JOIN time_slots t
                         ON t.inst_username = c.inst_username AND t.class_id = c.id
                       LEFT JOIN subjects subject
                         ON subject.inst_username = c.inst_username AND subject.id = t.subject_id
                       LEFT JOIN students student
                         ON student.inst_username = c.inst_username AND student.class_id = c.id
                       WHERE c.inst_username = ?
                       GROUP BY c.id, c.class_name, subject_name, t.id, t.start_time, t.end_time
                       ORDER BY t.start_time, t.end_time, c.class_name, t.id""",
                    (username,),
                )
            ]
            latest_records: dict[tuple[str, int], dict] = {}
            for row in conn.execute(
                """SELECT s.session_date, r.student_id, r.student_name, r.reason, r.marked_at
                   FROM attendance_records r
                   JOIN attendance_sessions s ON s.id = r.session_id
                   WHERE s.session_date BETWEEN ? AND ?
                   ORDER BY r.marked_at""",
                (start, end),
            ):
                key = (row["session_date"], row["student_id"])
                latest_records[key] = {
                    "reason": row["reason"],
                    "name": row["student_name"],
                }

        sessions_by_slot = {
            (s["session_date"], s["class_id"], s["slot_id"]): s
            for s in sessions
        }
        windows: dict[tuple, dict] = {}

        def get_window(day: str, start_time: str, end_time: str) -> dict:
            key = (day, start_time, end_time)
            return windows.setdefault(key, {
                "date": day,
                "start_time": start_time,
                "end_time": end_time,
                "total_students": 0,
                "present_count": 0,
                "absent_count": 0,
                "leave_count": 0,
                "classes": [],
            })

        days = [
            (datetime.fromisoformat(start) + timedelta(days=offset)).strftime("%Y-%m-%d")
            for offset in range((datetime.fromisoformat(end) - datetime.fromisoformat(start)).days + 1)
        ]
        scheduled_session_keys: set[tuple[str, int, int]] = set()
        for day in days:
            for slot in slots:
                session_key = (day, slot["class_id"], slot["slot_id"])
                session = sessions_by_slot.get(session_key)
                absent_count = session["absent_count"] if session else 0
                leave_count = session["leave_count"] if session else 0
                total_students = max(slot["student_total"], absent_count + leave_count)
                present_count = max(0, total_students - absent_count - leave_count)
                class_info = {
                    "class_id": slot["class_id"],
                    "class_name": slot["class_name"],
                    "subject": slot["subject_name"],
                    "total_students": total_students,
                    "present_count": present_count,
                    "absent_count": absent_count,
                    "leave_count": leave_count,
                    "students": session["students"] if session else [],
                }
                window = get_window(day, slot["start_time"], slot["end_time"])
                window["total_students"] += total_students
                window["present_count"] += present_count
                window["absent_count"] += absent_count
                window["leave_count"] += leave_count
                window["classes"].append(class_info)
                scheduled_session_keys.add(session_key)

        for s in sessions:
            session_key = (s["session_date"], s["class_id"], s["slot_id"])
            if session_key in scheduled_session_keys:
                continue
            window = get_window(s["session_date"], s["start_time"], s["end_time"])
            window["total_students"] += s["absent_count"] + s["leave_count"]
            window["absent_count"] += s["absent_count"]
            window["leave_count"] += s["leave_count"]
            window["classes"].append({
                "class_id": s["class_id"],
                "class_name": s["class_name"],
                "subject": s["subject_name"],
                "total_students": s["absent_count"] + s["leave_count"],
                "present_count": 0,
                "absent_count": s["absent_count"],
                "leave_count": s["leave_count"],
                "students": s["students"],
            })

        ordered = sorted(windows.values(), key=lambda w: (w["date"], w["start_time"], w["end_time"]))
        daily_statuses: dict[str, dict] = {}
        for (day, student_id), record in latest_records.items():
            if day == start:
                daily_statuses[str(student_id)] = record
        absent_total = sum(1 for record in daily_statuses.values() if record["reason"] == "absent")
        leave_total = sum(1 for record in daily_statuses.values() if record["reason"] == "leave")
        total_students = max(
            len(set(roster) | {int(student_id) for student_id in daily_statuses}),
            absent_total + leave_total,
        )
        institutions.append({
            "inst_username": username,
            "institution_name": inst.get("institution_name", ""),
            "profile_image_url": inst.get("profile_image_url"),
            "total_students": total_students,
            "present_total": max(0, total_students - absent_total - leave_total),
            "absent_total": absent_total,
            "leave_total": leave_total,
            "windows": ordered,
        })
    return {"date_from": start, "date_to": end, "institutions": institutions}


def public_overview(start: str, end: str) -> dict:
    """Return aggregate attendance only; never expose student identities publicly."""
    if (datetime.fromisoformat(end) - datetime.fromisoformat(start)).days > 30:
        raise HTTPException(400, "ចន្លោះកាលបរិច្ឆេទសាធារណៈមិនលើសពី ៣១ ថ្ងៃ")

    institutions = []
    days = [
        (datetime.fromisoformat(start) + timedelta(days=offset)).strftime("%Y-%m-%d")
        for offset in range((datetime.fromisoformat(end) - datetime.fromisoformat(start)).days + 1)
    ]

    for inst in db.list_institutions():
        username = inst["inst_username"]
        if not db.school_exists(username):
            continue

        with db.read(username) as conn:
            roster_ids = {
                row["id"]
                for row in conn.execute(
                    "SELECT id FROM students WHERE inst_username = ?",
                    (username,),
                )
            }
            slots = [
                dict(row)
                for row in conn.execute(
                    """SELECT c.id AS class_id, c.class_name,
                              COALESCE(NULLIF(subject.name, ''), c.class_name) AS subject_name,
                              t.id AS slot_id, t.start_time, t.end_time,
                              COUNT(student.id) AS student_total
                       FROM classes c
                       JOIN time_slots t
                         ON t.inst_username = c.inst_username AND t.class_id = c.id
                       LEFT JOIN subjects subject
                         ON subject.inst_username = c.inst_username AND subject.id = t.subject_id
                       LEFT JOIN students student
                         ON student.inst_username = c.inst_username AND student.class_id = c.id
                       WHERE c.inst_username = ?
                       GROUP BY c.id, c.class_name, subject_name, t.id, t.start_time, t.end_time
                       ORDER BY t.start_time, t.end_time, c.class_name, t.id""",
                    (username,),
                )
            ]
            sessions = [
                dict(row)
                for row in conn.execute(
                    """SELECT s.id, s.class_id, s.slot_id, s.session_date, s.start_time, s.end_time,
                              s.class_name, s.subject_name,
                              SUM(CASE WHEN r.reason = 'absent' THEN 1 ELSE 0 END) AS absent_count,
                              SUM(CASE WHEN r.reason = 'leave' THEN 1 ELSE 0 END) AS leave_count
                       FROM attendance_sessions s
                       LEFT JOIN attendance_records r ON r.session_id = s.id
                       WHERE s.session_date BETWEEN ? AND ?
                       GROUP BY s.id
                       ORDER BY s.session_date, s.start_time, s.class_name, s.id""",
                    (start, end),
                )
            ]
            daily_statuses: dict[int, str] = {}
            for row in conn.execute(
                """SELECT r.student_id, r.reason
                   FROM attendance_records r
                   JOIN attendance_sessions s ON s.id = r.session_id
                   WHERE s.session_date = ?
                   ORDER BY r.marked_at""",
                (start,),
            ):
                daily_statuses[row["student_id"]] = row["reason"]

        sessions_by_slot = {
            (session["session_date"], session["class_id"], session["slot_id"]): session
            for session in sessions
        }
        windows: dict[tuple[str, str, str], dict] = {}

        def get_public_window(day: str, start_time: str, end_time: str) -> dict:
            key = (day, start_time, end_time)
            return windows.setdefault(key, {
                "date": day,
                "start_time": start_time,
                "end_time": end_time,
                "total_students": 0,
                "absent_count": 0,
                "leave_count": 0,
                "classes": [],
            })

        scheduled_session_keys: set[tuple[str, int, int]] = set()
        for day in days:
            for slot in slots:
                session_key = (day, slot["class_id"], slot["slot_id"])
                session = sessions_by_slot.get(session_key)
                absent_count = int(session["absent_count"] or 0) if session else 0
                leave_count = int(session["leave_count"] or 0) if session else 0
                total_students = max(int(slot["student_total"]), absent_count + leave_count)
                class_info = {
                    "class_name": session["class_name"] if session else slot["class_name"],
                    "subject": session["subject_name"] if session else slot["subject_name"],
                    "absent_count": absent_count,
                    "leave_count": leave_count,
                }
                window = get_public_window(day, slot["start_time"], slot["end_time"])
                window["total_students"] += total_students
                window["absent_count"] += absent_count
                window["leave_count"] += leave_count
                window["classes"].append(class_info)
                scheduled_session_keys.add(session_key)

        for session in sessions:
            session_key = (session["session_date"], session["class_id"], session["slot_id"])
            if session_key in scheduled_session_keys:
                continue
            absent_count = int(session["absent_count"] or 0)
            leave_count = int(session["leave_count"] or 0)
            window = get_public_window(
                session["session_date"], session["start_time"], session["end_time"]
            )
            window["total_students"] += absent_count + leave_count
            window["absent_count"] += absent_count
            window["leave_count"] += leave_count
            window["classes"].append({
                "class_name": session["class_name"],
                "subject": session["subject_name"],
                "absent_count": absent_count,
                "leave_count": leave_count,
            })

        ordered = sorted(
            windows.values(),
            key=lambda window: (window["date"], window["start_time"], window["end_time"]),
        )
        for window in ordered:
            window["classes"] = [
                class_info
                for class_info in window["classes"]
                if class_info["absent_count"] + class_info["leave_count"] > 0
            ]
        absent_total = sum(1 for reason in daily_statuses.values() if reason == "absent")
        leave_total = sum(1 for reason in daily_statuses.values() if reason == "leave")
        institutions.append({
            "inst_username": inst["inst_username"],
            "institution_name": inst["institution_name"],
            "profile_image_url": inst["profile_image_url"],
            "total_students": max(
                len(roster_ids | daily_statuses.keys()),
                absent_total + leave_total,
            ),
            "present_total": max(
                0,
                len(roster_ids | daily_statuses.keys()) - absent_total - leave_total,
            ),
            "absent_total": absent_total,
            "leave_total": leave_total,
            "windows": ordered,
        })
    return {
        "date_from": start,
        "date_to": end,
        "institutions": institutions,
    }


# ------------------------------------------------------------
# Teacher routes
# ------------------------------------------------------------
@router.get("/{username}/status")
def status(request: Request, username: str, class_id: int, date: Optional[str] = None):
    _owner(request, username)
    day = parse_day(date) or today()
    return {"date": day, "marks": day_marks(username, class_id, day)}


@router.post("/{username}/add")
async def add(request: Request, username: str):
    _owner(request, username)
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "ទិន្នន័យមិនត្រឹមត្រូវ")
    class_id, slot_id = body.get("class_id"), body.get("slot_id")
    if not _is_int(class_id) or not _is_int(slot_id):
        raise HTTPException(400, "ត្រូវការ class_id និង slot_id")
    ids = _as_ids(body.get("student_ids") or [])
    if not ids:
        raise HTTPException(400, "សូមជ្រើសសិស្សយ៉ាងតិច ១ នាក់")
    reason = _check_reason(body.get("reason"))
    day = today()
    await run_in_threadpool(upsert_marks, username, class_id, slot_id, day, ids, reason)
    label = "ច្បាប់" if reason == "leave" else "ឈប់"
    return {
        "message": f"បានកត់ត្រា {label} ចំនួន {len(ids)} នាក់",
        "marks": await run_in_threadpool(day_marks, username, class_id, day),
    }


@router.post("/{username}/remove")
async def remove(request: Request, username: str):
    _owner(request, username)
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "ទិន្នន័យមិនត្រឹមត្រូវ")
    class_id, slot_id = body.get("class_id"), body.get("slot_id")
    if not _is_int(class_id) or not _is_int(slot_id):
        raise HTTPException(400, "ត្រូវការ class_id និង slot_id")
    ids = _as_ids(body.get("student_ids") or [])
    reason = _check_reason(body.get("reason"))
    day = today()
    await run_in_threadpool(remove_marks, username, class_id, slot_id, day, ids, reason)
    return {
        "message": "បានលុបការកត់ត្រា",
        "marks": await run_in_threadpool(day_marks, username, class_id, day),
    }


@router.get("/{username}/sessions")
def list_sessions(request: Request, username: str, date: Optional[str] = None):
    _owner(request, username)
    day = parse_day(date) or today()
    with db.read(username) as conn:
        return {"date": day, "sessions": _load_sessions(conn, "session_date = ?", [day])}


@router.post("/{username}/mark")
async def mark(request: Request, username: str):
    _owner(request, username)
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "ទិន្នន័យមិនត្រឹមត្រូវ")
    class_id, slot_id = body.get("class_id"), body.get("slot_id")
    if not _is_int(class_id) or not _is_int(slot_id):
        raise HTTPException(400, "ត្រូវការ class_id និង slot_id")
    records = body.get("records") or []
    if not isinstance(records, list):
        raise HTTPException(400, "records ត្រូវតែជាបញ្ជី")
    day = today()
    session_id = await run_in_threadpool(save_marks, username, class_id, slot_id, day, records)
    session = await run_in_threadpool(_session_detail, username, session_id)
    return {"message": "រក្សាទុកការកត់ត្រាបានជោគជ័យ", "session": session}


@router.get("/{username}/summary")
def summary(request: Request, username: str, date_from: Optional[str] = None, date_to: Optional[str] = None):
    _owner(request, username)
    start, end = parse_range(date_from, date_to)
    with db.read(username) as conn:
        sessions = _load_sessions(conn, "session_date BETWEEN ? AND ?", [start, end])
    return {"date_from": start, "date_to": end, "sessions": sessions}
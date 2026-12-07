"""
database.py
-----------
SQLite storage with ONE database file PER INSTITUTION.

    DATA_DIR/registry.db                 -> institutions (login accounts) only
    DATA_DIR/<inst_username>/school.db   -> everything that belongs to that institution
                                            (subjects, classes, time slots, students,
                                             templates, telegram config, attendance)

Institution data is only reachable through a connection to that institution's own
file, so one institution's rows cannot be read or changed through another's connection.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR / "data"))).resolve()
REGISTRY_PATH = Path(os.environ.get("REGISTRY_DB", str(DATA_DIR / "registry.db"))).resolve()
# Folder name = username. Must match the username rule used at institution creation.
USERNAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

REGISTRY_SCHEMA = """
CREATE TABLE IF NOT EXISTS institutions (
    id                      INTEGER PRIMARY KEY,
    institution_name        TEXT NOT NULL DEFAULT '',
    teacher_name            TEXT NOT NULL DEFAULT '',
    inst_username           TEXT NOT NULL UNIQUE,
    inst_password           TEXT NOT NULL DEFAULT '',
    inst_password_encrypted TEXT,
    profile_image_url       TEXT,
    created_at              TEXT
);
"""

# Column order of the first 7 tables matches the old single app.db, so the
# migration script can copy rows with SELECT *.
SCHOOL_SCHEMA = """
CREATE TABLE IF NOT EXISTS subjects (
    inst_username TEXT NOT NULL,
    id            INTEGER NOT NULL,
    name          TEXT NOT NULL,
    PRIMARY KEY (inst_username, id)
);

CREATE TABLE IF NOT EXISTS classes (
    inst_username TEXT NOT NULL,
    id            INTEGER NOT NULL,
    class_name    TEXT NOT NULL,
    subject_id    INTEGER,
    created_at    TEXT,
    PRIMARY KEY (inst_username, id)
);

CREATE TABLE IF NOT EXISTS time_slots (
    inst_username TEXT NOT NULL,
    class_id      INTEGER NOT NULL,
    id            INTEGER NOT NULL,
    start_time    TEXT NOT NULL DEFAULT '',
    end_time      TEXT NOT NULL DEFAULT '',
    subject_id    INTEGER,
    PRIMARY KEY (inst_username, class_id, id),
    FOREIGN KEY (inst_username, class_id)
        REFERENCES classes(inst_username, id) ON UPDATE CASCADE ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS students (
    inst_username TEXT NOT NULL,
    id            INTEGER NOT NULL,
    student_name  TEXT NOT NULL,
    phone         TEXT NOT NULL DEFAULT '',
    class_id      INTEGER,
    note          TEXT NOT NULL DEFAULT '',
    slot_ids      TEXT,
    created_at    TEXT,
    PRIMARY KEY (inst_username, id),
    FOREIGN KEY (inst_username, class_id)
        REFERENCES classes(inst_username, id) ON UPDATE CASCADE ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_students_class ON students(inst_username, class_id);

CREATE TABLE IF NOT EXISTS templates (
    inst_username TEXT NOT NULL,
    id            INTEGER NOT NULL,
    name          TEXT NOT NULL,
    content       TEXT NOT NULL,
    is_default    INTEGER NOT NULL DEFAULT 0,
    kind          TEXT NOT NULL DEFAULT 'general',  -- 'absence' = sending it records ឈប់
    PRIMARY KEY (inst_username, id)
);

CREATE TABLE IF NOT EXISTS telegram_config (
    inst_username   TEXT PRIMARY KEY,
    api_id          TEXT NOT NULL DEFAULT '',
    api_hash        TEXT NOT NULL DEFAULT '',
    phone           TEXT NOT NULL DEFAULT '',
    session_string  TEXT NOT NULL DEFAULT '',
    connected       INTEGER NOT NULL DEFAULT 0,
    account_name    TEXT NOT NULL DEFAULT '',
    phone_code_hash TEXT
);

-- Attendance: one row per (class, time slot, date).
-- Time/class/subject are copied here so later schedule edits do not change history.
CREATE TABLE IF NOT EXISTS attendance_sessions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id     INTEGER NOT NULL,
    slot_id      INTEGER NOT NULL,
    session_date TEXT NOT NULL,              -- YYYY-MM-DD
    start_time   TEXT NOT NULL DEFAULT '',
    end_time     TEXT NOT NULL DEFAULT '',
    class_name   TEXT NOT NULL DEFAULT '',
    subject_name TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    UNIQUE (class_id, slot_id, session_date)
);
CREATE INDEX IF NOT EXISTS idx_att_sessions_date ON attendance_sessions(session_date);

-- No foreign key to students on purpose: absence history survives student deletion.
CREATE TABLE IF NOT EXISTS attendance_records (
    session_id   INTEGER NOT NULL REFERENCES attendance_sessions(id) ON DELETE CASCADE,
    student_id   INTEGER NOT NULL,
    student_name TEXT NOT NULL DEFAULT '',
    reason       TEXT NOT NULL CHECK (reason IN ('absent', 'leave')),
    notified     INTEGER NOT NULL DEFAULT 0, -- 1 = guardian message sent successfully
    marked_at    TEXT NOT NULL,
    PRIMARY KEY (session_id, student_id)
);
"""

_ready: set[Path] = set()
_lock = threading.Lock()


# ============================================================
# Paths & connections
# ============================================================
def valid_username(username: str) -> str:
    if not isinstance(username, str) or not USERNAME_RE.fullmatch(username):
        raise ValueError(f"invalid username: {username!r}")
    return username


def school_dir(username: str) -> Path:
    return DATA_DIR / valid_username(username)


def school_path(username: str) -> Path:
    return school_dir(username) / "school.db"


def school_exists(username: str) -> bool:
    try:
        return school_path(username).is_file()
    except ValueError:
        return False


def _connect(path: Path) -> sqlite3.Connection:
    # isolation_level=None: BEGIN/COMMIT are managed explicitly below.
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _init_file(path: Path, schema: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = _connect(path)
    try:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.DatabaseError:
            pass  # some file systems do not support WAL
        conn.executescript(schema)
    finally:
        conn.close()


def init_registry() -> None:
    _init_file(REGISTRY_PATH, REGISTRY_SCHEMA)


def _upgrade_school(path: Path) -> None:
    """Add columns introduced after a school.db was first created."""
    conn = _connect(path)
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(templates)")}
        if "kind" not in cols:
            conn.execute("ALTER TABLE templates ADD COLUMN kind TEXT NOT NULL DEFAULT 'general'")
            conn.execute("UPDATE templates SET kind = 'absence' WHERE id = 2 AND is_default = 1")
    finally:
        conn.close()


def create_school(username: str) -> Path:
    """Create (or check) the database file of one institution. Safe to call again."""
    path = school_path(username)
    with _lock:
        if path not in _ready or not path.is_file():
            _init_file(path, SCHOOL_SCHEMA)
            _upgrade_school(path)
            _ready.add(path)
    return path


@contextmanager
def read(username: str) -> Iterator[sqlite3.Connection]:
    """Read-only connection to ONE institution. Does not create files."""
    path = school_path(username)
    if not path.is_file():
        raise LookupError(f"institution database not found: {username}")
    conn = _connect(path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(username: str) -> Iterator[sqlite3.Connection]:
    """Write transaction on ONE institution: all changes commit, or all roll back."""
    path = create_school(username)
    conn = _connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


@contextmanager
def registry_read() -> Iterator[sqlite3.Connection]:
    conn = _connect(REGISTRY_PATH)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def registry_transaction() -> Iterator[sqlite3.Connection]:
    conn = _connect(REGISTRY_PATH)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def next_id(conn: sqlite3.Connection, table: str, username: str) -> int:
    """Next id inside one institution (table is a constant in code, never user input)."""
    row = conn.execute(
        f"SELECT COALESCE(MAX(id), 0) + 1 AS n FROM {table} WHERE inst_username = ?",
        (username,),
    ).fetchone()
    return int(row["n"])


# ============================================================
# Institutions (registry)
# ============================================================
_UPDATABLE = {
    "institution_name",
    "teacher_name",
    "inst_username",
    "inst_password",
    "inst_password_encrypted",
    "profile_image_url",
}


def list_institutions() -> list[dict]:
    with registry_read() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM institutions ORDER BY id")]


def get_institution_by_username(username: str) -> Optional[dict]:
    with registry_read() as conn:
        row = conn.execute(
            "SELECT * FROM institutions WHERE inst_username = ?", (username,)
        ).fetchone()
    return dict(row) if row else None


def get_institution_by_id(inst_id: int) -> Optional[dict]:
    with registry_read() as conn:
        row = conn.execute("SELECT * FROM institutions WHERE id = ?", (inst_id,)).fetchone()
    return dict(row) if row else None


def get_next_institution_id() -> int:
    with registry_read() as conn:
        row = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 AS n FROM institutions").fetchone()
    return int(row["n"])


def insert_institution(inst: dict) -> None:
    """Raises sqlite3.IntegrityError when id or username already exists."""
    valid_username(inst["inst_username"])
    with registry_transaction() as conn:
        conn.execute(
            """INSERT INTO institutions
               (id, institution_name, teacher_name, inst_username, inst_password,
                inst_password_encrypted, profile_image_url, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                inst["id"],
                inst.get("institution_name", ""),
                inst.get("teacher_name", ""),
                inst["inst_username"],
                inst.get("inst_password", ""),
                inst.get("inst_password_encrypted"),
                inst.get("profile_image_url"),
                inst.get("created_at"),
            ),
        )
    create_school(inst["inst_username"])


def update_institution(inst_id: int, fields: dict) -> Optional[dict]:
    cols = [k for k in fields if k in _UPDATABLE]
    if "inst_username" in cols:
        valid_username(fields["inst_username"])
    with registry_transaction() as conn:
        if cols:
            conn.execute(
                f"UPDATE institutions SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ?",
                [fields[c] for c in cols] + [inst_id],
            )
        row = conn.execute("SELECT * FROM institutions WHERE id = ?", (inst_id,)).fetchone()
    return dict(row) if row else None


def update_institution_credentials(inst_id: int, password_hash: str, encrypted: str) -> None:
    update_institution(
        inst_id, {"inst_password": password_hash, "inst_password_encrypted": encrypted}
    )


def delete_institution(inst_id: int) -> bool:
    """Removes the registry row only. Call delete_school() to remove its data file too."""
    with registry_transaction() as conn:
        cur = conn.execute("DELETE FROM institutions WHERE id = ?", (inst_id,))
        return cur.rowcount > 0


def rename_school(old_username: str, new_username: str) -> None:
    """Move the institution's folder when its username changes. Call after the registry update."""
    old_dir, new_dir = school_dir(old_username), school_dir(new_username)
    if old_dir.exists() and not new_dir.exists():
        os.rename(old_dir, new_dir)
        with _lock:
            _ready.discard(school_path(old_username))


def delete_school(username: str) -> None:
    """Delete one institution's whole data folder (its school.db and WAL files)."""
    folder = school_dir(username)
    with _lock:
        _ready.discard(school_path(username))
    if folder.is_dir():
        shutil.rmtree(folder)

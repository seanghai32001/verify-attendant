"""
migrate_to_per_institution.py
-----------------------------
ONE-TIME split of the old single app.db into one database file per institution.

    python migrate_to_per_institution.py                 # reads DATA_DIR/app.db
    python migrate_to_per_institution.py /path/app.db    # or an explicit file

- The old file is only READ, never changed (keep it as a backup).
- Safe to run again: rows are inserted with INSERT OR IGNORE.
- Institutions whose username is not a safe folder name are skipped and printed.
"""

import sqlite3
import sys
from pathlib import Path

import database as db

COPY_TABLES = ["subjects", "classes", "time_slots", "students", "templates", "telegram_config"]
INST_COLUMNS = (
    "id, institution_name, teacher_name, inst_username, inst_password, "
    "inst_password_encrypted, profile_image_url, created_at"
)


def _table_columns(conn: sqlite3.Connection, schema: str, table: str) -> set[str]:
    return {
        row["name"]
        for row in conn.execute(f"PRAGMA {schema}.table_info({table})")
    }


def _copy_scoped_table(conn: sqlite3.Connection, table: str, username: str) -> int:
    source_columns = _table_columns(conn, "legacy", table)
    target_columns = _table_columns(conn, "main", table)
    if "inst_username" not in source_columns:
        raise ValueError(f"{table} has no inst_username column; cannot split rows safely")
    columns = sorted((source_columns & target_columns) - {"inst_username"})
    if not columns:
        raise ValueError(f"{table} has no columns compatible with the new schema")
    column_list = ", ".join(columns)
    cursor = conn.execute(
        f"""INSERT OR IGNORE INTO main.{table} ({column_list})
            SELECT {column_list} FROM legacy.{table} WHERE inst_username = ?""",
        (username,),
    )
    return cursor.rowcount


def _copy_attendance_tables(conn: sqlite3.Connection, username: str) -> dict[str, int]:
    source_tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM legacy.sqlite_master WHERE type = 'table'"
        )
    }
    if "attendance_sessions" not in source_tables:
        return {}

    session_columns = _table_columns(conn, "legacy", "attendance_sessions")
    if "inst_username" not in session_columns:
        print(
            f"[skip] {username}: legacy attendance_sessions has no inst_username; "
            "attendance history cannot be assigned safely"
        )
        return {}
    if not {"id", "class_id", "slot_id", "session_date"}.issubset(session_columns):
        print(f"[skip] {username}: legacy attendance_sessions schema is incompatible")
        return {}

    counts = {
        "attendance_sessions": _copy_scoped_table(conn, "attendance_sessions", username)
    }
    if "attendance_records" not in source_tables:
        return counts

    record_columns = _table_columns(conn, "legacy", "attendance_records")
    target_columns = _table_columns(conn, "main", "attendance_records")
    columns = sorted(record_columns & target_columns)
    if not {"session_id", "student_id", "reason"}.issubset(columns):
        print(f"[skip] {username}: legacy attendance_records schema is incompatible")
        return counts
    column_list = ", ".join(columns)
    selected_columns = ", ".join(
        "target_session.id" if column == "session_id" else f"source_record.{column}"
        for column in columns
    )
    cursor = conn.execute(
        f"""INSERT OR IGNORE INTO main.attendance_records ({column_list})
            SELECT {selected_columns}
            FROM legacy.attendance_records AS source_record
            JOIN legacy.attendance_sessions AS source_session
              ON source_session.id = source_record.session_id
            JOIN main.attendance_sessions AS target_session
              ON target_session.class_id = source_session.class_id
             AND target_session.slot_id = source_session.slot_id
             AND target_session.session_date = source_session.session_date
            WHERE source_session.inst_username = ?""",
        (username,),
    )
    counts["attendance_records"] = cursor.rowcount
    return counts


def main() -> None:
    old_path = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else db.DATA_DIR / "app.db"
    if not old_path.is_file():
        sys.exit(f"រកមិនឃើញឯកសារ: {old_path}")

    db.init_registry()

    src = sqlite3.connect(str(old_path))
    src.row_factory = sqlite3.Row
    institutions = [dict(r) for r in src.execute(f"SELECT {INST_COLUMNS} FROM institutions ORDER BY id")]
    src.close()

    for inst in institutions:
        username = inst["inst_username"]
        if not db.USERNAME_RE.fullmatch(username):
            print(f"[skip] username មិនអាចប្រើជាឈ្មោះ folder បាន: {username!r}")
            continue

        with db.registry_transaction() as conn:
            conn.execute(
                f"INSERT OR IGNORE INTO institutions ({INST_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                tuple(inst[c.strip()] for c in INST_COLUMNS.split(",")),
            )

        path = db.create_school(username)
        conn = sqlite3.connect(str(path), isolation_level=None)
        conn.row_factory = sqlite3.Row
        counts = {}
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("ATTACH DATABASE ? AS legacy", (str(old_path),))
            conn.execute("BEGIN IMMEDIATE")
            for table in COPY_TABLES:
                counts[table] = _copy_scoped_table(conn, table, username)
            counts.update(_copy_attendance_tables(conn, username))
            conn.execute("COMMIT")
            conn.execute("DETACH DATABASE legacy")
        finally:
            conn.close()
        print(f"[ok] {username}: {counts}")

    print(f"\nសរុប {len(institutions)} ស្ថាប័ន។ ឯកសារចាស់ {old_path} នៅដដែល (backup)។")


if __name__ == "__main__":
    main()

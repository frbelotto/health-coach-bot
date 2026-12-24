from __future__ import annotations

import contextlib
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

SQLITE_BUSY_TIMEOUT_MS = 5000
RETAIN_ADMIN_TABLES: tuple[str, ...] = (
    "user_llm_config",
    "oauth_tokens",
    "user_profile",
)
PURGE_TABLES: tuple[str, ...] = (
    "pending_announcements",
    "invite_tokens",
    "oauth_states",
    "meal_drafts",
    "logged_entries",
    "coach_messages",
)
KNOWN_TABLES: frozenset[str] = frozenset({"users", *RETAIN_ADMIN_TABLES, *PURGE_TABLES})


@dataclass(frozen=True, slots=True)
class SanitizationResult:
    """Aggregate row counts removed while sanitizing a staging SQLite snapshot.

    Intent:
        Report sanitization progress using non-sensitive counts only so
        operator logs never expose tokens, ciphertexts, or user PII.
    """

    deleted_users: int
    purged_rows: dict[str, int]


def sanitize_staging_database(db_path: Path, admin_telegram_user_id: int) -> SanitizationResult:
    """Sanitize a cloned production SQLite database for isolated staging use.

    Intent:
        Keep only the administrator's account and static configuration
        (`/llm`, `/auth`, `/profile`) while removing all other users' data,
        ephemeral queues, active drafts, and recent history so staging never
        retains third-party PII or interferes with production workflows.

    Constraints:
        - `admin_telegram_user_id` must be a positive integer; raises `ValueError` otherwise.
        - `db_path` must reference an existing file; raises `FileNotFoundError` otherwise.
        - Raises `LookupError` if the `users` table or `admin_telegram_user_id` row is missing.
        - Fails closed by raising `RuntimeError` if any unexpected table exists outside
          `KNOWN_TABLES` (excluding SQLite internal `sqlite_sequence`).
        - Explicitly deletes non-admin rows from `RETAIN_ADMIN_TABLES` instead of relying
          solely on `ON DELETE CASCADE`, and verifies post-conditions strictly.
        - Always executes on a cloned staging snapshot, never on the live production file.
        - Enables `PRAGMA foreign_keys = ON`, `PRAGMA secure_delete = ON`, disables
          `weekly_summary_enabled`, and runs `VACUUM` + `wal_checkpoint(TRUNCATE)` so
          deleted ciphertexts do not remain in unused SQLite pages.
        - Verifies post-conditions strictly and raises `RuntimeError` if any invariant fails.
    """
    if admin_telegram_user_id <= 0:
        raise ValueError("admin_telegram_user_id must be a positive integer.")
    if not db_path.is_file():
        raise FileNotFoundError(f"SQLite database not found: {db_path}")

    purged_rows: dict[str, int] = {}

    with contextlib.closing(sqlite3.connect(db_path, timeout=30.0)) as conn:
        conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS};")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA secure_delete = ON;")

        existing_tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if "users" not in existing_tables:
            raise LookupError("Missing required 'users' table in SQLite snapshot.")

        unknown_tables = sorted(existing_tables - {"sqlite_sequence"} - KNOWN_TABLES)
        if unknown_tables:
            raise RuntimeError(
                f"Unexpected table(s) in SQLite snapshot: {unknown_tables}. "
                "Update sanitize_staging_db.py explicitly before syncing."
            )

        admin_exists = conn.execute(
            "SELECT 1 FROM users WHERE telegram_user_id = ?",
            (admin_telegram_user_id,),
        ).fetchone()
        if admin_exists is None:
            raise LookupError(
                f"Admin user {admin_telegram_user_id} was not found in the 'users' table."
            )

        cur = conn.execute(
            "DELETE FROM users WHERE telegram_user_id != ?",
            (admin_telegram_user_id,),
        )
        deleted_users = cur.rowcount if cur.rowcount >= 0 else 0

        for table in RETAIN_ADMIN_TABLES:
            if table in existing_tables:
                # Table names come strictly from the module-level RETAIN_ADMIN_TABLES constant.
                conn.execute(
                    f"DELETE FROM {table} WHERE telegram_user_id != ?",
                    (admin_telegram_user_id,),
                )

        for table in PURGE_TABLES:
            if table in existing_tables:
                # Table names come strictly from the module-level PURGE_TABLES constant.
                purge_cur = conn.execute(f"DELETE FROM {table}")
                purged_rows[table] = purge_cur.rowcount if purge_cur.rowcount >= 0 else 0

        conn.execute("UPDATE users SET weekly_summary_enabled = 0")
        conn.commit()

        conn.execute("VACUUM;")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

        remaining_users = conn.execute(
            "SELECT telegram_user_id, weekly_summary_enabled FROM users"
        ).fetchall()
        if remaining_users != [(admin_telegram_user_id, 0)]:
            raise RuntimeError(
                "Post-sanitization invariant failed for 'users' table: "
                f"expected single admin row with weekly_summary_enabled=0, got {len(remaining_users)} row(s)."
            )

        for table in RETAIN_ADMIN_TABLES:
            if table in existing_tables:
                count_row = conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE telegram_user_id != ?",
                    (admin_telegram_user_id,),
                ).fetchone()
                remaining_count = int(count_row[0]) if count_row is not None else -1
                if remaining_count != 0:
                    raise RuntimeError(
                        f"Post-sanitization invariant failed: table '{table}' still has "
                        f"{remaining_count} non-admin row(s)."
                    )

        for table in PURGE_TABLES:
            if table in existing_tables:
                count_row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                remaining_count = int(count_row[0]) if count_row is not None else -1
                if remaining_count != 0:
                    raise RuntimeError(
                        f"Post-sanitization invariant failed: table '{table}' still has {remaining_count} row(s)."
                    )

    return SanitizationResult(deleted_users=deleted_users, purged_rows=purged_rows)


def main(argv: list[str] | None = None) -> int:
    """Run staging SQLite snapshot sanitization from the command line.

    Intent:
        Provide a zero-dependency stdlib entrypoint invoked by
        `scripts/sync_staging_db.sh` via stdin inside a helper container.

    Constraints:
        - Accepts exactly two positional arguments: `<db_path> <admin_telegram_user_id>`.
        - Prints only aggregate counts (never secrets, tokens, or PII).
        - Returns exit code `2` on invalid CLI arguments and `0` on success.
    """
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        sys.stderr.write("Usage: sanitize_staging_db.py <db_path> <admin_telegram_user_id>\n")
        return 2

    raw_db_path, raw_admin_id = args
    if not raw_admin_id.isdigit() or int(raw_admin_id) <= 0:
        sys.stderr.write("Error: admin_telegram_user_id must be a positive integer.\n")
        return 2

    result = sanitize_staging_database(Path(raw_db_path), int(raw_admin_id))
    purged_summary = ", ".join(f"{table}={count}" for table, count in result.purged_rows.items())
    sys.stdout.write(
        f"Sanitized staging snapshot: removed {result.deleted_users} non-admin user(s); "
        f"purged {purged_summary or 'none'}; weekly_summary_enabled=0; VACUUM complete.\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

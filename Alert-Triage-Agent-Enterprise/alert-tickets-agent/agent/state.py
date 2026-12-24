"""SQLite state store.

One row per (fingerprint, tracker) = the CURRENT ticket for that alert identity.
Closed / auto-resolved tickets are moved to `history` so recurrences can reference
them and we never write to a closed ticket again.
"""

from __future__ import annotations

import datetime as dt
import os
import sqlite3


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class StateStore:
    def __init__(self, db_path: str):
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        # WAL journaling: commits survive a crash/power cut and readers never
        # block the writer; busy_timeout waits out the rare write lock instead
        # of erroring ("database is locked") under concurrent access.
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self._create_schema()

    def _create_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS incident_state (
                fingerprint     TEXT NOT NULL,
                tracker         TEXT NOT NULL,
                ticket_ref      TEXT NOT NULL,
                ticket_number   TEXT,
                status          TEXT DEFAULT 'open',
                occurrences     INTEGER DEFAULT 1,
                first_seen      TEXT,
                last_seen       TEXT,
                last_comment_at TEXT,
                reopened_from   TEXT,
                updated_at      TEXT,
                PRIMARY KEY (fingerprint, tracker)
            );
            CREATE TABLE IF NOT EXISTS history (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT,
                tracker     TEXT,
                ticket_ref  TEXT,
                ticket_number TEXT,
                occurrences INTEGER,
                reopened_from TEXT,
                archived_at TEXT,
                reason      TEXT
            );
            CREATE TABLE IF NOT EXISTS seen_messages (
                message_id  TEXT PRIMARY KEY,
                processed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS failed_messages (
                message_id  TEXT PRIMARY KEY,
                attempts    INTEGER DEFAULT 1,
                last_at     TEXT
            );
            """
        )
        self.conn.commit()

    # --- current state -------------------------------------------------
    def get(self, fingerprint: str, tracker: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM incident_state WHERE fingerprint=? AND tracker=?",
            (fingerprint, tracker),
        ).fetchone()
        return dict(row) if row else None

    def put(
        self,
        fingerprint: str,
        tracker: str,
        ticket_ref: str,
        ticket_number: str,
        *,
        reopened_from: str | None = None,
    ) -> None:
        ts = now_iso()
        self.conn.execute(
            """INSERT INTO incident_state
                 (fingerprint, tracker, ticket_ref, ticket_number, status, occurrences,
                  first_seen, last_seen, reopened_from, updated_at)
               VALUES (?,?,?,?, 'open', 1, ?, ?, ?, ?)
               ON CONFLICT(fingerprint, tracker) DO UPDATE SET
                 ticket_ref=excluded.ticket_ref, ticket_number=excluded.ticket_number,
                 status='open', occurrences=1, first_seen=excluded.first_seen,
                 last_seen=excluded.last_seen, last_comment_at=NULL,
                 reopened_from=excluded.reopened_from, updated_at=excluded.updated_at""",
            (fingerprint, tracker, ticket_ref, ticket_number, ts, ts, reopened_from, ts),
        )
        self.conn.commit()

    def bump(
        self,
        fingerprint: str,
        tracker: str,
        *,
        occurrences: int,
        last_comment_at: str | None = None,
        comment: bool = False,
    ) -> None:
        if comment:
            self.conn.execute(
                """UPDATE incident_state SET occurrences=?, last_seen=?, last_comment_at=?, updated_at=?
                   WHERE fingerprint=? AND tracker=?""",
                (occurrences, now_iso(), last_comment_at or now_iso(), now_iso(), fingerprint, tracker),
            )
        else:
            self.conn.execute(
                "UPDATE incident_state SET occurrences=?, last_seen=?, updated_at=? WHERE fingerprint=? AND tracker=?",
                (occurrences, now_iso(), now_iso(), fingerprint, tracker),
            )
        self.conn.commit()

    def archive(self, fingerprint: str, tracker: str, reason: str) -> None:
        """Move the current ticket row to history (no further writes to that ticket)."""
        row = self.get(fingerprint, tracker)
        if not row:
            return
        self.conn.execute(
            """INSERT INTO history (fingerprint, tracker, ticket_ref, ticket_number,
                                    occurrences, reopened_from, archived_at, reason)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                fingerprint,
                tracker,
                row["ticket_ref"],
                row["ticket_number"],
                row["occurrences"],
                row["reopened_from"],
                now_iso(),
                reason,
            ),
        )
        self.conn.execute(
            "DELETE FROM incident_state WHERE fingerprint=? AND tracker=?",
            (fingerprint, tracker),
        )
        self.conn.commit()

    def last_history(self, fingerprint: str, tracker: str) -> dict | None:
        row = self.conn.execute(
            """SELECT * FROM history WHERE fingerprint=? AND tracker=?
               ORDER BY id DESC LIMIT 1""",
            (fingerprint, tracker),
        ).fetchone()
        return dict(row) if row else None

    def report(self) -> dict:
        cur = self.conn.execute(
            "SELECT tracker, COUNT(*) AS n, SUM(occurrences) AS alerts FROM incident_state GROUP BY tracker"
        )
        return [dict(r) for r in cur.fetchall()]

    def rows(self) -> list[dict]:
        """All open tickets (incident_state), most recent activity first."""
        cur = self.conn.execute("SELECT * FROM incident_state ORDER BY updated_at DESC")
        return [dict(r) for r in cur.fetchall()]

    def history(self, limit: int = 20) -> list[dict]:
        """Recently archived tickets (closed/resolved/recurrences), newest first."""
        cur = self.conn.execute(
            "SELECT * FROM history ORDER BY id DESC LIMIT ?", (int(limit),)
        )
        return [dict(r) for r in cur.fetchall()]

    def history_for(self, fp: str, tracker: str, limit: int = 5) -> list[dict]:
        """Prior archived tickets for this fingerprint+tracker, oldest first.
        Rendered into new tickets so the assignee sees related work at a glance."""
        cur = self.conn.execute(
            "SELECT * FROM history WHERE fingerprint=? AND tracker=? "
            "ORDER BY id DESC LIMIT ?",
            (fp, tracker, int(limit)),
        )
        return list(reversed([dict(r) for r in cur.fetchall()]))

    # --- email-level dedup ----------------------------------------------
    def have_message_id(self, message_id: str) -> bool:
        """Was this exact email (Message-ID) already processed? Lets the mailbox
        search include mail a colleague already read without double handling."""
        if not message_id:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM seen_messages WHERE message_id=?", (message_id,)
        ).fetchone()
        return row is not None

    def remember_message_id(self, message_id: str) -> None:
        if not message_id:
            return
        self.conn.execute(
            "INSERT OR IGNORE INTO seen_messages (message_id, processed_at) VALUES (?,?)",
            (message_id, now_iso()),
        )
        self.conn.commit()

    # --- failure tracking (at-least-once processing) ---------------------
    def remember_failure(self, message_id: str) -> int:
        """Count a failed processing attempt. Returns the attempt count so the
        caller can dead-letter an email that keeps failing (3 strikes)."""
        if not message_id:
            return 0
        self.conn.execute(
            """INSERT INTO failed_messages (message_id, attempts, last_at) VALUES (?,1,?)
               ON CONFLICT(message_id) DO UPDATE SET attempts=attempts+1, last_at=excluded.last_at""",
            (message_id, now_iso()),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT attempts FROM failed_messages WHERE message_id=?", (message_id,)
        ).fetchone()
        return int(row["attempts"]) if row else 1

    def clear_failure(self, message_id: str) -> None:
        if not message_id:
            return
        self.conn.execute("DELETE FROM failed_messages WHERE message_id=?", (message_id,))
        self.conn.commit()

    # --- retention --------------------------------------------------------
    def prune(self, retention_days: int) -> dict:
        """Delete bookkeeping older than retention_days so a years-long run
        keeps a small, fast state DB. Ticket rows (incident_state + history)
        are never pruned — they ARE the audit trail."""
        if retention_days <= 0:
            return {"seen": 0, "failed": 0}
        cutoff = (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=int(retention_days))
        ).isoformat(timespec="seconds")
        cur = self.conn.execute("DELETE FROM seen_messages WHERE processed_at < ?", (cutoff,))
        seen = cur.rowcount
        cur = self.conn.execute("DELETE FROM failed_messages WHERE last_at < ?", (cutoff,))
        failed = cur.rowcount
        self.conn.commit()
        return {"seen": seen, "failed": failed}

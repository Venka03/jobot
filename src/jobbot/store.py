from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .models import Job, Packet, canonical_url, utcnow

TERMINAL = {"submitted", "delivery_uncertain", "submitting", "rejected"}


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'new',
                score REAL NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '', packet TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, attempt_at TEXT, receipt TEXT
            );
            CREATE TABLE IF NOT EXISTS urls (url TEXT PRIMARY KEY, job_id TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, message TEXT NOT NULL,
                sent INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS event_files (
                event_id INTEGER NOT NULL, position INTEGER NOT NULL, artifact TEXT NOT NULL,
                sent INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(event_id, position)
            );
            CREATE TABLE IF NOT EXISTS feedback (
                id INTEGER PRIMARY KEY, job_id TEXT NOT NULL, note TEXT NOT NULL, context TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)

        # Index older Greenhouse tracking URLs under the same identity as employer links in LinkedIn results.
        if not self.setting("gh_src_aliases_indexed"):
            with self.transaction():
                aliases = self.db.execute("SELECT url,job_id FROM urls WHERE instr(lower(url), 'gh_src=') > 0").fetchall()
                self.db.executemany("INSERT OR IGNORE INTO urls VALUES(?,?)",
                                    [(canonical_url(row["url"]), row["job_id"]) for row in aliases])
                self.set_setting("gh_src_aliases_indexed", "1")

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def add(self, job: Job) -> str:
        urls = list({canonical_url(url) for url in [job.url, job.apply_url] if url})
        with self.transaction():
            existing = None
            for url in urls:
                existing = self.db.execute("SELECT job_id FROM urls WHERE url=?", (url,)).fetchone()
                if existing:
                    break
            job_id = existing[0] if existing else job.id
            now = utcnow().isoformat()
            self.db.execute(
                "INSERT OR IGNORE INTO jobs(id,payload,created_at,updated_at) VALUES(?,?,?,?)",
                (job_id, job.model_dump_json(), now, now),
            )
            if existing:
                row = self.get(job_id)
                previous = Job.model_validate_json(row["payload"])
                if row["status"] not in TERMINAL and previous.source == job.source and previous != job:
                    self.db.execute("UPDATE jobs SET payload=?,status='new',score=0,reason='',packet=NULL,"
                                    "updated_at=? WHERE id=?", (job.model_dump_json(), now, job_id))
            for url in urls:
                self.db.execute("INSERT OR IGNORE INTO urls VALUES(?,?)", (url, job_id))
        return job_id

    def get(self, job_id: str):
        return self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

    def list(self, statuses: list[str] | None = None, limit: int = 20):
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            return self.db.execute(
                f"SELECT * FROM jobs WHERE status IN ({placeholders}) ORDER BY updated_at LIMIT ?",
                (*statuses, limit),
            ).fetchall()
        return self.db.execute("SELECT * FROM jobs ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()

    def transition(self, job_id: str, status: str, reason: str = "", packet: Packet | None = None,
                   score: float | None = None, receipt: str | None = None):
        with self.transaction():
            row = self.get(job_id)
            if not row:
                raise ValueError("Unknown job ID")
            self.db.execute(
                "UPDATE jobs SET status=?,reason=?,packet=COALESCE(?,packet),score=COALESCE(?,score),"
                "receipt=COALESCE(?,receipt),updated_at=? WHERE id=?",
                (status, reason, packet.model_dump_json() if packet else None, score, receipt,
                 utcnow().isoformat(), job_id),
            )
            if row["status"] != status or row["reason"] != reason:
                job = Job.model_validate_json(row["payload"])
                attachments = ", ".join(Path(a.path).name for a in packet.attachments) if packet else ""
                message = (f"{status.upper()}: {job.title} — {job.company}\n"
                           f"ID: {job_id}\n{job.url}\n{reason}")
                if attachments:
                    message += "\nAttachments: " + attachments
                if status == "submitted":
                    message += f"\nWriting feedback for future applications: /feedback {job_id} your comments"
                    if packet is None and row["packet"]:
                        packet = Packet.model_validate_json(row["packet"])
                if status != "filtered":
                    event_id = self.event(message, job_id)
                    if status == "submitted" and packet:
                        self.db.executemany("INSERT INTO event_files(event_id,position,artifact) VALUES(?,?,?)",
                                            [(event_id, i, a.model_dump_json()) for i, a in enumerate(packet.attachments)])

    def event(self, message: str, job_id: str | None = None):
        return self.db.execute("INSERT INTO events(job_id,message,created_at) VALUES(?,?,?)",
                        (job_id, message, utcnow().isoformat())).lastrowid

    def record_feedback(self, job_id: str, note: str):
        row = self.get(job_id)
        if not row or not row["packet"]:
            raise ValueError("Choose a job with prepared documents from /jobs.")
        packet = Packet.model_validate_json(row["packet"])
        job = Job.model_validate_json(row["payload"])
        context = f"{job.title} — {job.company}. Motivation: {packet.plan.motivation}. "
        context += "Selected facts: " + ", ".join(packet.plan.fact_ids)
        self.db.execute("INSERT INTO feedback(job_id,note,context) VALUES(?,?,?)", (job_id, note, context))

    def writing_feedback(self):
        rows = self.db.execute("SELECT note,context FROM feedback ORDER BY id DESC LIMIT 12")
        return [f"{row['context']} Owner feedback: {row['note']}" for row in rows]

    def claim(self, job_id: str, limit: int, day_start: str) -> bool:
        """Reserve quota and persist intent before any irreversible network action."""
        with self.transaction():
            count = self.db.execute(
                "SELECT COUNT(*) FROM jobs WHERE attempt_at>=? AND "
                "status IN ('submitting','submitted','delivery_uncertain')", (day_start,),
            ).fetchone()[0]
            if count >= limit:
                return False
            cursor = self.db.execute(
                "UPDATE jobs SET status='submitting',attempt_at=?,updated_at=? WHERE id=? "
                "AND status='prepared'", (utcnow().isoformat(), utcnow().isoformat(), job_id),
            )
            return cursor.rowcount == 1

    def recover(self):
        # A killed process may have submitted externally. Never replay these automatically.
        for row in self.list(["submitting"], limit=10000):
            self.transition(row["id"], "delivery_uncertain",
                            "Process stopped during submission. Check the employer before reconciling.")

    def summary(self) -> dict[str, int]:
        return dict(self.db.execute("SELECT status,COUNT(*) FROM jobs GROUP BY status").fetchall())

    def setting(self, key: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_setting(self, key: str, value: str):
        self.db.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value))


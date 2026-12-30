from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .models import JobPosting, JobStatus, MatchEvaluation, PendingQuestion


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _job_fingerprint(source: str, url: str, title: str, company: str, recruiter_email: str) -> str:
    key = f"{url.strip().lower()}|{recruiter_email.strip().lower()}|{title.strip().lower()}|{company.strip().lower()}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT UNIQUE NOT NULL,
                    external_id TEXT,
                    source TEXT NOT NULL,
                    title TEXT NOT NULL,
                    company TEXT NOT NULL,
                    location TEXT,
                    url TEXT NOT NULL,
                    apply_url TEXT,
                    recruiter_email TEXT,
                    recruiter_name TEXT,
                    requested_email_subject TEXT,
                    description TEXT,
                    apply_channel TEXT,
                    contract_type TEXT,
                    work_mode TEXT,
                    track TEXT,
                    match_score INTEGER DEFAULT 0,
                    priority INTEGER DEFAULT 3,
                    expected_salary_brl INTEGER,
                    match_reason TEXT,
                    matched_keywords TEXT,
                    resume_pdf_path TEXT,
                    custom_pitch TEXT,
                    status TEXT NOT NULL,
                    notes TEXT DEFAULT '',
                    discovered_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    applied_at TEXT
                );

                CREATE TABLE IF NOT EXISTS qa_learned (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    normalized_key TEXT UNIQUE NOT NULL,
                    question_example TEXT NOT NULL,
                    answer TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pending_questions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                    question_text TEXT NOT NULL,
                    normalized_key TEXT NOT NULL,
                    field_selector TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    answer_text TEXT DEFAULT '',
                    email_sent INTEGER DEFAULT 0,
                    telegram_message_id INTEGER DEFAULT 0,
                    options_json TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    answered_at TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS processed_emails (
                    message_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    processed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS human_feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                    outcome TEXT NOT NULL,
                    original_reason TEXT DEFAULT '',
                    user_justification TEXT DEFAULT '',
                    was_agent_error INTEGER DEFAULT 0,
                    diagnosis_category TEXT DEFAULT '',
                    diagnosis_summary TEXT DEFAULT '',
                    improvement_applied TEXT DEFAULT '',
                    telegram_prompt_msg_id INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS learned_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rule_type TEXT NOT NULL,
                    rule_value TEXT NOT NULL,
                    reason TEXT DEFAULT '',
                    source_feedback_id INTEGER DEFAULT 0,
                    active INTEGER DEFAULT 1,
                    created_at TEXT NOT NULL,
                    UNIQUE(rule_type, rule_value)
                );

                CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
                CREATE INDEX IF NOT EXISTS idx_jobs_discovered ON jobs(discovered_at);
                CREATE INDEX IF NOT EXISTS idx_pq_status ON pending_questions(status);
                CREATE INDEX IF NOT EXISTS idx_hf_outcome ON human_feedback(outcome);
                CREATE INDEX IF NOT EXISTS idx_lr_type ON learned_rules(rule_type, active);
                """
            )
            # Safe schema migration for existing SQLite databases
            pq_cols = {r["name"] for r in conn.execute("PRAGMA table_info(pending_questions)").fetchall()}
            if "telegram_message_id" not in pq_cols:
                conn.execute("ALTER TABLE pending_questions ADD COLUMN telegram_message_id INTEGER DEFAULT 0")
            if "options_json" not in pq_cols:
                conn.execute("ALTER TABLE pending_questions ADD COLUMN options_json TEXT DEFAULT ''")

    def upsert_job(self, job: JobPosting) -> tuple[int, bool]:
        """Inserts a new job if not already seen. Returns (job_id, is_new)."""
        fp = _job_fingerprint(job.source, job.url, job.title, job.company, job.recruiter_email)
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT id FROM jobs WHERE fingerprint = ?", (fp,)).fetchone()
            if row:
                return int(row["id"]), False
            cur = conn.execute(
                """
                INSERT INTO jobs (
                    fingerprint, external_id, source, title, company, location,
                    url, apply_url, recruiter_email, recruiter_name, requested_email_subject,
                    description, apply_channel, track, status, discovered_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fp,
                    job.external_id,
                    job.source,
                    job.title,
                    job.company,
                    job.location,
                    job.url,
                    job.apply_url or job.url,
                    job.recruiter_email,
                    job.recruiter_name,
                    job.requested_email_subject,
                    job.description,
                    job.apply_channel.value,
                    job.track_hint,
                    JobStatus.NEW.value,
                    job.discovered_at or now,
                    now,
                ),
            )
            return int(cur.lastrowid), True

    def save_evaluation(self, job_id: int, ev: MatchEvaluation, status: JobStatus) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE jobs SET
                    contract_type = ?,
                    work_mode = ?,
                    track = ?,
                    match_score = ?,
                    priority = ?,
                    expected_salary_brl = ?,
                    apply_channel = ?,
                    recruiter_email = CASE WHEN ? != '' THEN ? ELSE recruiter_email END,
                    apply_url = CASE WHEN ? != '' THEN ? ELSE apply_url END,
                    requested_email_subject = CASE WHEN ? != '' THEN ? ELSE requested_email_subject END,
                    match_reason = ?,
                    matched_keywords = ?,
                    status = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    ev.contract_type.value,
                    ev.work_mode.value,
                    ev.track,
                    ev.match_score,
                    ev.priority,
                    ev.expected_salary_brl,
                    ev.apply_channel.value,
                    ev.recruiter_email,
                    ev.recruiter_email,
                    ev.apply_url,
                    ev.apply_url,
                    ev.requested_email_subject,
                    ev.requested_email_subject,
                    ev.reason,
                    json.dumps(ev.matched_keywords, ensure_ascii=False),
                    status.value,
                    now,
                    job_id,
                ),
            )

    def save_resume_artifact(self, job_id: int, pdf_path: str, custom_pitch: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET resume_pdf_path = ?, custom_pitch = ?, updated_at = ? WHERE id = ?",
                (pdf_path, custom_pitch, _utc_now(), job_id),
            )

    def update_job_status(self, job_id: int, status: JobStatus, notes: str = "", mark_applied: bool = False) -> None:
        now = _utc_now()
        with self._connect() as conn:
            if mark_applied:
                conn.execute(
                    "UPDATE jobs SET status = ?, notes = ?, updated_at = ?, applied_at = ? WHERE id = ?",
                    (status.value, notes, now, now, job_id),
                )
            else:
                conn.execute(
                    "UPDATE jobs SET status = ?, notes = ?, updated_at = ? WHERE id = ?",
                    (status.value, notes, now, job_id),
                )

    def update_job_title(self, job_id: int, new_title: str) -> None:
        clean = (new_title or "").strip()[:140]
        if not clean:
            return
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET title = ?, updated_at = ? WHERE id = ?",
                (clean, _utc_now(), job_id),
            )

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return dict(row) if row else None

    def find_job_by_url(self, url: str) -> dict[str, Any] | None:
        """Finds an existing job by exact URL or canonical base URL (ignoring query tracking params)."""
        clean = (url or "").strip().lower()
        if not clean:
            return None
        base = clean.split("?", 1)[0].rstrip("/")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM jobs
                WHERE lower(url) = ? OR lower(apply_url) = ?
                   OR lower(url) LIKE ? OR lower(apply_url) LIKE ?
                ORDER BY CASE WHEN status IN ('APLICADA_PORTAL','APLICADA_EMAIL') THEN 0 ELSE 1 END, id DESC
                LIMIT 1
                """,
                (clean, clean, base + "%", base + "%"),
            ).fetchone()
            return dict(row) if row else None

    def list_jobs_by_status(self, statuses: list[JobStatus], limit: int = 50) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in statuses)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM jobs
                WHERE status IN ({placeholders})
                ORDER BY priority ASC, match_score DESC, id ASC
                LIMIT ?
                """,
                [*[s.value for s in statuses], limit],
            ).fetchall()
            return [dict(r) for r in rows]

    def list_jobs_by_status_recent(self, statuses: list[JobStatus], limit: int = 50) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in statuses)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM jobs
                WHERE status IN ({placeholders})
                ORDER BY id DESC
                LIMIT ?
                """,
                [*[s.value for s in statuses], limit],
            ).fetchall()
            return [dict(r) for r in rows]

    def get_status_counts(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS c FROM jobs GROUP BY status").fetchall()
            return {str(r["status"]): int(r["c"]) for r in rows}

    def list_applied_today(
        self,
        day_prefix: str | None = None,
        tz_name: str = "America/Sao_Paulo",
    ) -> list[dict[str, Any]]:
        start_utc, end_utc = self._local_day_utc_bounds(day_prefix, tz_name)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM jobs
                WHERE status IN (?, ?)
                  AND applied_at >= ? AND applied_at < ?
                ORDER BY applied_at DESC, id DESC
                """,
                (JobStatus.APPLIED_BROWSER.value, JobStatus.APPLIED_EMAIL.value, start_utc, end_utc),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_recent_applied(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM jobs
                WHERE status IN (?, ?)
                ORDER BY COALESCE(applied_at, updated_at) DESC, id DESC
                LIMIT ?
                """,
                (JobStatus.APPLIED_BROWSER.value, JobStatus.APPLIED_EMAIL.value, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def search_jobs(self, query: str, limit: int = 15) -> list[dict[str, Any]]:
        clean = (query or "").strip()
        if not clean:
            return []
        like = f"%{clean.lower()}%"
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM jobs
                WHERE lower(title) LIKE ?
                   OR lower(company) LIKE ?
                   OR lower(COALESCE(notes, '')) LIKE ?
                   OR lower(COALESCE(match_reason, '')) LIKE ?
                   OR lower(COALESCE(apply_url, '')) LIKE ?
                   OR lower(COALESCE(source, '')) LIKE ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (like, like, like, like, like, like, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def _local_day_utc_bounds(day_iso: str | None, tz_name: str = "America/Sao_Paulo") -> tuple[str, str]:
        tz = ZoneInfo(tz_name)
        day_str = day_iso or datetime.now(tz).strftime("%Y-%m-%d")
        start_local = datetime.fromisoformat(f"{day_str}T00:00:00").replace(tzinfo=tz)
        end_local = start_local + timedelta(days=1)
        return (
            start_local.astimezone(timezone.utc).isoformat(),
            end_local.astimezone(timezone.utc).isoformat(),
        )

    def count_applied_today(
        self,
        channel_status: JobStatus,
        day_prefix: str | None = None,
        tz_name: str = "America/Sao_Paulo",
    ) -> int:
        start_utc, end_utc = self._local_day_utc_bounds(day_prefix, tz_name)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM jobs WHERE status = ? AND applied_at >= ? AND applied_at < ?",
                (channel_status.value, start_utc, end_utc),
            ).fetchone()
            return int(row["c"]) if row else 0

    def get_daily_summary_jobs(self, day_prefix: str, tz_name: str = "America/Sao_Paulo") -> list[dict[str, Any]]:
        start_utc, end_utc = self._local_day_utc_bounds(day_prefix, tz_name)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM jobs
                WHERE (discovered_at >= ? AND discovered_at < ?)
                   OR (updated_at >= ? AND updated_at < ?)
                   OR (applied_at >= ? AND applied_at < ?)
                ORDER BY priority ASC, match_score DESC, id DESC
                """,
                (start_utc, end_utc, start_utc, end_utc, start_utc, end_utc),
            ).fetchall()
            return [dict(r) for r in rows]

    # --- Q&A Learned & Pending Questions ---

    def get_learned_answer(self, normalized_key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT answer FROM qa_learned WHERE normalized_key = ?", (normalized_key,)
            ).fetchone()
            return str(row["answer"]) if row else None

    def list_learned_answers(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM qa_learned ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def save_learned_answer(self, normalized_key: str, question_example: str, answer: str) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO qa_learned (normalized_key, question_example, answer, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(normalized_key) DO UPDATE SET
                    answer = excluded.answer,
                    updated_at = excluded.updated_at
                """,
                (normalized_key, question_example, answer.strip(), now, now),
            )

    def has_open_question_for_key(self, normalized_key: str, exclude_job_id: int | None = None) -> int | None:
        """Returns an existing OPEN question id for the same normalized_key (to avoid duplicate Telegram prompts)."""
        with self._connect() as conn:
            if exclude_job_id is not None:
                row = conn.execute(
                    "SELECT id FROM pending_questions WHERE normalized_key = ? AND status = 'OPEN' AND job_id != ? ORDER BY id ASC LIMIT 1",
                    (normalized_key, int(exclude_job_id)),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT id FROM pending_questions WHERE normalized_key = ? AND status = 'OPEN' ORDER BY id ASC LIMIT 1",
                    (normalized_key,),
                ).fetchone()
            return int(row["id"]) if row else None

    def create_pending_question(
        self,
        job_id: int,
        question_text: str,
        normalized_key: str,
        field_selector: str = "",
        options: list[str] | None = None,
    ) -> int:
        now = _utc_now()
        opt_json = json.dumps(options or [], ensure_ascii=False)
        with self._connect() as conn:
            existing = conn.execute(
                """
                SELECT id FROM pending_questions
                WHERE job_id = ? AND normalized_key = ? AND status = 'OPEN'
                """,
                (job_id, normalized_key),
            ).fetchone()
            if existing:
                return int(existing["id"])
            cur = conn.execute(
                """
                INSERT INTO pending_questions (
                    job_id, question_text, normalized_key, field_selector,
                    options_json, status, created_at
                )
                VALUES (?, ?, ?, ?, ?, 'OPEN', ?)
                """,
                (job_id, question_text, normalized_key, field_selector, opt_json, now),
            )
            return int(cur.lastrowid)

    def mark_question_emailed(self, question_id: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE pending_questions SET email_sent = 1 WHERE id = ?", (question_id,))

    def set_question_telegram_message_id(self, question_id: int, telegram_message_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE pending_questions SET telegram_message_id = ? WHERE id = ?",
                (int(telegram_message_id), question_id),
            )

    def get_pending_question(self, question_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT pq.*, j.title AS job_title, j.company AS company
                FROM pending_questions pq
                JOIN jobs j ON j.id = pq.job_id
                WHERE pq.id = ?
                """,
                (question_id,),
            ).fetchone()
            return dict(row) if row else None

    def find_open_question_by_telegram_message_id(self, telegram_message_id: int) -> PendingQuestion | None:
        with self._connect() as conn:
            r = conn.execute(
                """
                SELECT pq.*, j.title AS job_title, j.company AS company
                FROM pending_questions pq
                JOIN jobs j ON j.id = pq.job_id
                WHERE pq.telegram_message_id = ? AND pq.status = 'OPEN'
                ORDER BY pq.id DESC LIMIT 1
                """,
                (int(telegram_message_id),),
            ).fetchone()
            if not r:
                return None
            return PendingQuestion(
                id=int(r["id"]),
                job_id=int(r["job_id"]),
                job_title=r["job_title"],
                company=r["company"],
                question_text=r["question_text"],
                normalized_key=r["normalized_key"],
                field_selector=r["field_selector"],
                status=r["status"],
                answer_text=r["answer_text"],
                created_at=r["created_at"],
                answered_at=r["answered_at"],
            )

    def answer_pending_question(self, question_id: int, answer_text: str) -> PendingQuestion | None:
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM pending_questions WHERE id = ?", (question_id,)).fetchone()
            if not row:
                return None
            # Find all jobs sharing this same open normalized_key so answering ONCE unlocks ALL of them!
            affected_jobs = {
                int(r["job_id"])
                for r in conn.execute(
                    "SELECT DISTINCT job_id FROM pending_questions WHERE (id = ? OR normalized_key = ?) AND status = 'OPEN'",
                    (question_id, row["normalized_key"]),
                ).fetchall()
            }
            affected_jobs.add(int(row["job_id"]))

            conn.execute(
                "UPDATE pending_questions SET status = 'ANSWERED', answer_text = ?, answered_at = ? WHERE id = ?",
                (answer_text.strip(), now, question_id),
            )
            conn.execute(
                """
                INSERT INTO qa_learned (normalized_key, question_example, answer, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(normalized_key) DO UPDATE SET
                    answer = excluded.answer,
                    updated_at = excluded.updated_at
                """,
                (row["normalized_key"], row["question_text"], answer_text.strip(), now, now),
            )
            # Also resolve any other OPEN questions with the same normalized_key
            conn.execute(
                """
                UPDATE pending_questions
                SET status = 'ANSWERED', answer_text = ?, answered_at = ?
                WHERE normalized_key = ? AND status = 'OPEN'
                """,
                (answer_text.strip(), now, row["normalized_key"]),
            )
            # Unlock EVERY job whose remaining open questions dropped to 0 -> READY_TO_RESUME
            for jid in affected_jobs:
                open_left = conn.execute(
                    "SELECT COUNT(*) AS c FROM pending_questions WHERE job_id = ? AND status = 'OPEN'",
                    (jid,),
                ).fetchone()
                if open_left and int(open_left["c"]) == 0:
                    conn.execute(
                        "UPDATE jobs SET status = ?, notes = ?, updated_at = ? WHERE id = ? AND status = ?",
                        (
                            JobStatus.READY_TO_RESUME.value,
                            f"Pergunta #Q{question_id} respondida e salva no banco; pronta para retomar.",
                            now,
                            jid,
                            JobStatus.WAITING_QA.value,
                        ),
                    )
            return PendingQuestion(
                id=int(row["id"]),
                job_id=int(row["job_id"]),
                question_text=row["question_text"],
                normalized_key=row["normalized_key"],
                field_selector=row["field_selector"],
                status="ANSWERED",
                answer_text=answer_text.strip(),
                created_at=row["created_at"],
                answered_at=now,
            )

    def list_open_questions(self) -> list[PendingQuestion]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT pq.*, j.title AS job_title, j.company AS company
                FROM pending_questions pq
                JOIN jobs j ON j.id = pq.job_id
                WHERE pq.status = 'OPEN'
                ORDER BY pq.id ASC
                """
            ).fetchall()
            return [
                PendingQuestion(
                    id=int(r["id"]),
                    job_id=int(r["job_id"]),
                    job_title=r["job_title"],
                    company=r["company"],
                    question_text=r["question_text"],
                    normalized_key=r["normalized_key"],
                    field_selector=r["field_selector"],
                    status=r["status"],
                    answer_text=r["answer_text"],
                    created_at=r["created_at"],
                    answered_at=r["answered_at"],
                )
                for r in rows
            ]

    def is_email_processed(self, message_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM processed_emails WHERE message_id = ?", (message_id,)
            ).fetchone()
            return row is not None

    def mark_email_processed(self, message_id: str, kind: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO processed_emails (message_id, kind, processed_at) VALUES (?, ?, ?)",
                (message_id, kind, _utc_now()),
            )

    def get_kv(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_kv(self, key: str, value: str) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kv_state (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, str(value), now),
            )

    # ------------------------------------------------------------------
    # Human-action feedback & dynamic self-improvement learned rules
    # ------------------------------------------------------------------
    def create_human_feedback(
        self,
        job_id: int,
        outcome: str,
        original_reason: str = "",
        telegram_prompt_msg_id: int = 0,
    ) -> int:
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO human_feedback (
                    job_id, outcome, original_reason, telegram_prompt_msg_id, created_at,
                    resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    outcome,
                    original_reason,
                    int(telegram_prompt_msg_id),
                    now,
                    now if outcome == "SUCCESS" else "",
                ),
            )
            return int(cur.lastrowid)

    def set_feedback_prompt_msg_id(self, feedback_id: int, msg_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE human_feedback SET telegram_prompt_msg_id = ? WHERE id = ?",
                (int(msg_id), feedback_id),
            )

    def get_feedback(self, feedback_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT hf.*, j.title AS job_title, j.company AS company,
                       j.apply_url AS apply_url, j.url AS url, j.notes AS job_notes
                FROM human_feedback hf
                JOIN jobs j ON j.id = hf.job_id
                WHERE hf.id = ?
                """,
                (feedback_id,),
            ).fetchone()
            return dict(row) if row else None

    def find_awaiting_feedback_by_reply(self, telegram_prompt_msg_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT hf.*, j.title AS job_title, j.company AS company,
                       j.apply_url AS apply_url, j.url AS url, j.notes AS job_notes
                FROM human_feedback hf
                JOIN jobs j ON j.id = hf.job_id
                WHERE hf.telegram_prompt_msg_id = ? AND hf.outcome = 'FAILED_AWAITING_REASON'
                ORDER BY hf.id DESC LIMIT 1
                """,
                (int(telegram_prompt_msg_id),),
            ).fetchone()
            return dict(row) if row else None

    def list_awaiting_feedback(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT hf.*, j.title AS job_title, j.company AS company,
                       j.apply_url AS apply_url, j.url AS url, j.notes AS job_notes
                FROM human_feedback hf
                JOIN jobs j ON j.id = hf.job_id
                WHERE hf.outcome = 'FAILED_AWAITING_REASON'
                ORDER BY hf.id DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def complete_human_feedback(
        self,
        feedback_id: int,
        user_justification: str,
        was_agent_error: bool,
        category: str,
        diagnosis_summary: str,
        improvement_applied: str,
    ) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE human_feedback SET
                    outcome = 'FAILED_ANALYZED',
                    user_justification = ?,
                    was_agent_error = ?,
                    diagnosis_category = ?,
                    diagnosis_summary = ?,
                    improvement_applied = ?,
                    resolved_at = ?
                WHERE id = ?
                """,
                (
                    user_justification.strip(),
                    1 if was_agent_error else 0,
                    category,
                    diagnosis_summary,
                    improvement_applied,
                    now,
                    feedback_id,
                ),
            )

    def add_learned_rule(
        self,
        rule_type: str,
        rule_value: str,
        reason: str = "",
        source_feedback_id: int = 0,
    ) -> bool:
        val = (rule_value or "").strip()
        if not val:
            return False
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO learned_rules (rule_type, rule_value, reason, source_feedback_id, active, created_at)
                VALUES (?, ?, ?, ?, 1, ?)
                ON CONFLICT(rule_type, rule_value) DO UPDATE SET
                    active = 1,
                    reason = CASE WHEN excluded.reason != '' THEN excluded.reason ELSE learned_rules.reason END
                """,
                (rule_type.strip(), val, reason.strip(), int(source_feedback_id), now),
            )
            return cur.rowcount > 0

    def list_learned_rules(self, rule_type: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if rule_type:
                rows = conn.execute(
                    "SELECT * FROM learned_rules WHERE rule_type = ? AND active = 1 ORDER BY id DESC",
                    (rule_type,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM learned_rules WHERE active = 1 ORDER BY id DESC"
                ).fetchall()
            return [dict(r) for r in rows]

    def list_recent_improvements(
        self,
        limit: int = 20,
        day_prefix: str | None = None,
        tz_name: str = "America/Sao_Paulo",
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if day_prefix:
                start_utc, end_utc = self._local_day_utc_bounds(day_prefix, tz_name)
                rows = conn.execute(
                    """
                    SELECT hf.*, j.title AS job_title, j.company AS company, j.url AS url
                    FROM human_feedback hf
                    JOIN jobs j ON j.id = hf.job_id
                    WHERE hf.outcome = 'FAILED_ANALYZED'
                      AND hf.resolved_at >= ? AND hf.resolved_at < ?
                    ORDER BY hf.id DESC LIMIT ?
                    """,
                    (start_utc, end_utc, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT hf.*, j.title AS job_title, j.company AS company, j.url AS url
                    FROM human_feedback hf
                    JOIN jobs j ON j.id = hf.job_id
                    WHERE hf.outcome = 'FAILED_ANALYZED'
                    ORDER BY hf.id DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

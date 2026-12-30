from __future__ import annotations

import logging
import threading
import time
from typing import Any

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from .appliers import BrowserApplier, EmailApplier
from .collectors import (
    GitHubVagasCollector,
    GmailJobAlertsCollector,
    GupySearchCollector,
    LinkedInPostsCollector,
    PublicJobAPIsCollector,
    WhatsAppGroupsCollector,
)
from .config import Settings
from .database import Database
from .email_service import EmailService
from .feedback_analyzer import FeedbackAnalyzer
from .llm_client import LLMClient
from .matcher import JobMatcher
from .models import ApplyChannel, JobPosting, JobStatus
from .qa_manager import QAManager
from .reporter import DailyReporter
from .resume_tailor import ResumeTailor
from .search_client import SearchClient
from .telegram_service import TelegramService

logger = logging.getLogger(__name__)


class VagaOrchestrator:
    """24/7 autonomous pipeline: collect -> match -> tailor PDF -> route/apply -> poll Q&A -> daily report."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db = Database(settings.db_path)
        self.llm = LLMClient(settings)
        self.matcher = JobMatcher(settings, self.llm, db=self.db)
        self.tailor = ResumeTailor(settings, self.llm)
        self.qa = QAManager(settings, self.db, self.llm)
        self.feedback_analyzer = FeedbackAnalyzer(settings, self.db, self.llm)
        self.email = EmailService(settings)
        self.telegram = TelegramService(settings)
        self.email_applier = EmailApplier(settings, self.db, self.email)
        self.browser_applier = BrowserApplier(
            settings,
            self.db,
            self.qa,
            self.email,
            self.telegram,
            matcher=self.matcher,
        )
        self.reporter = DailyReporter(settings, self.db, self.email, self.telegram)
        # Shared SearchClient so a tripped circuit breaker (e.g., Serper out of credits)
        # immediately switches BOTH LinkedInPostsCollector and GupySearchCollector to backup!
        self.search_client = SearchClient(settings)
        self._apply_lock = threading.Lock()
        self._tg_thread_started = False
        self._companion_server: Any | None = None

        self.collectors = [
            WhatsAppGroupsCollector(settings, self.llm, self.telegram),
            LinkedInPostsCollector(settings, self.search_client),
            GupySearchCollector(settings, self.search_client),
            GmailJobAlertsCollector(settings, self.db, self.email),
            GitHubVagasCollector(settings),
            PublicJobAPIsCollector(settings),
        ]

    def collect_and_evaluate(self) -> dict[str, int]:
        stats = {"collected": 0, "new": 0, "ready": 0, "pj_review": 0, "rejected": 0}
        for collector in self.collectors:
            try:
                items = collector.collect()
            except Exception as exc:
                logger.warning("Collector %s crashed: %s", collector.name, exc)
                continue
            stats["collected"] += len(items)
            for posting in items:
                job_id, is_new = self.db.upsert_job(posting)
                if not is_new:
                    continue
                stats["new"] += 1
                ev, status = self.matcher.evaluate(posting)
                self.db.save_evaluation(job_id, ev, status)

                if status in (JobStatus.READY_TO_APPLY, JobStatus.PJ_MANUAL_REVIEW):
                    # Always generate a tailored 1-page ATS PDF even for PJ review jobs so Renan has it ready!
                    try:
                        tailored = self.tailor.tailor_for_job(posting, ev, job_id=job_id)
                        self.db.save_resume_artifact(job_id, tailored.pdf_path, tailored.custom_pitch)
                    except Exception as exc:
                        logger.warning("Could not tailor PDF for job #%d: %s", job_id, exc)

                if status == JobStatus.READY_TO_APPLY:
                    stats["ready"] += 1
                elif status == JobStatus.PJ_MANUAL_REVIEW:
                    stats["pj_review"] += 1
                    if self.telegram.is_configured:
                        self.telegram.send_text(
                            f"⚠️ Vaga PJ para sua análise (NÃO aplicada):\n"
                            f"{posting.title} — {posting.company}\n"
                            f"Match: {ev.match_score}% ({ev.track.upper()})\nLink: {ev.apply_url or posting.url}"
                        )
                else:
                    stats["rejected"] += 1

        logger.info("collect_and_evaluate finished: %s", stats)
        return stats

    def process_pending_applications(self) -> dict[str, int]:
        if not self._apply_lock.acquire(blocking=False):
            logger.info("process_pending_applications already running; skipping overlapping trigger.")
            return {}
        try:
            counts: dict[str, int] = {}
            queue = self.db.list_jobs_by_status([JobStatus.READY_TO_RESUME, JobStatus.READY_TO_APPLY], limit=25)
            for row in queue:
                channel = row.get("apply_channel") or ApplyChannel.UNKNOWN.value
                recruiter_email = (row.get("recruiter_email") or "").strip()

                if recruiter_email and channel in (ApplyChannel.EMAIL.value, ApplyChannel.BOTH.value):
                    final_status = self.email_applier.apply(row)
                else:
                    final_status = self.browser_applier.apply(row)

                counts[final_status.value] = counts.get(final_status.value, 0) + 1
            logger.info("process_pending_applications finished: %s", counts)
            return counts
        finally:
            self._apply_lock.release()

    def _trigger_async_apply(self) -> None:
        threading.Thread(target=self.process_pending_applications, name="async-apply", daemon=True).start()

    def _telegram_long_poll_worker(self) -> None:
        """
        Dedicated real-time Telegram listener thread (long-polling timeout=20s).
        Registers the native `☰` menu commands on startup and responds to inline buttons,
        slash commands, and natural-language chatbot questions in real time even while
        Chromium/Gupy is running!
        """
        logger.info("Started dedicated real-time Telegram long-polling thread.")
        try:
            self.telegram.register_bot_commands()
        except Exception as exc:
            logger.warning("Failed to register Telegram menu commands on startup: %s", exc)
        while True:
            try:
                resolved = self.telegram.poll_qa_replies(
                    self.db,
                    self.qa,
                    feedback_analyzer=self.feedback_analyzer,
                    llm=self.llm,
                    reporter=self.reporter,
                    poll_timeout=20,
                )
                if resolved:
                    logger.info("Resolved %d Telegram Q&A answers; triggering async resume", len(resolved))
                    self._trigger_async_apply()
            except Exception as exc:
                logger.warning("Telegram long-poll worker error: %s", exc)
                time.sleep(3)

    def start_telegram_listener(self) -> None:
        if self.telegram.is_configured and not self._tg_thread_started:
            self._tg_thread_started = True
            t = threading.Thread(target=self._telegram_long_poll_worker, name="telegram-long-poll", daemon=True)
            t.start()

    def start_companion_api(self) -> None:
        if self.settings.extension_api_enabled and self._companion_server is None:
            from .companion_api import start_companion_api_server

            try:
                self._companion_server = start_companion_api_server(
                    self,
                    host="0.0.0.0",
                    port=self.settings.extension_api_port,
                    api_key=self.settings.extension_api_key,
                )
            except Exception as exc:
                logger.warning("Could not start Browser Extension Companion API: %s", exc)

    def poll_telegram_replies(self) -> list[dict[str, Any]]:
        if not self.telegram.is_configured:
            return []
        resolved = self.telegram.poll_qa_replies(
            self.db,
            self.qa,
            feedback_analyzer=self.feedback_analyzer,
            llm=self.llm,
            reporter=self.reporter,
        )
        if resolved:
            logger.info("Resolved %d Q&A Telegram replies; triggering async resume", len(resolved))
            self._trigger_async_apply()
        return resolved

    def poll_qa_replies(self) -> list[dict[str, Any]]:
        # When the dedicated Telegram long-poll thread is running, avoid concurrent getUpdates conflicts
        resolved_tg = (
            []
            if self._tg_thread_started
            else (
                self.telegram.poll_qa_replies(
                    self.db,
                    self.qa,
                    feedback_analyzer=self.feedback_analyzer,
                    llm=self.llm,
                    reporter=self.reporter,
                )
                if self.telegram.is_configured
                else []
            )
        )
        resolved_email = self.email.poll_qa_replies(self.db, self.qa)
        resolved = resolved_tg + resolved_email
        if resolved:
            logger.info("Resolved %d Q&A replies (telegram=%d, email=%d); triggering async resume", len(resolved), len(resolved_tg), len(resolved_email))
            self._trigger_async_apply()
        return resolved

    def run_once(self) -> dict[str, Any]:
        c_stats = self.collect_and_evaluate()
        replies = self.poll_qa_replies()
        a_stats = self.process_pending_applications()
        return {"collect": c_stats, "replies_resolved": len(replies), "apply": a_stats}

    def run_daemon(self) -> None:
        logger.info(
            "Starting Vaga-Agent 24/7 daemon (DRY_RUN=%s, TZ=%s, collect=%dm, reply_poll=%dm, report=%02d:%02d)",
            self.settings.dry_run,
            self.settings.timezone,
            self.settings.collect_interval_minutes,
            self.settings.reply_poll_interval_minutes,
            self.settings.daily_report_hour,
            self.settings.daily_report_minute,
        )
        # Start real-time Telegram listener & Browser Extension Companion API FIRST so neither freezes during run_once()!
        self.start_telegram_listener()
        self.start_companion_api()

        # Run an initial pass on startup
        self.run_once()

        scheduler = BlockingScheduler(timezone=self.settings.timezone)
        scheduler.add_job(
            self.collect_and_evaluate,
            IntervalTrigger(minutes=self.settings.collect_interval_minutes),
            id="collect_and_evaluate",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            self.poll_qa_replies,
            IntervalTrigger(minutes=self.settings.reply_poll_interval_minutes),
            id="poll_qa_replies",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            self.process_pending_applications,
            IntervalTrigger(minutes=self.settings.apply_interval_minutes),
            id="process_pending_applications",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            self.reporter.send_daily_report,
            CronTrigger(hour=self.settings.daily_report_hour, minute=self.settings.daily_report_minute),
            id="daily_report",
            max_instances=1,
            coalesce=True,
        )
        scheduler.start()

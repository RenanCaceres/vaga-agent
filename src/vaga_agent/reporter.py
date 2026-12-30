from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .config import Settings
from .database import Database
from .email_service import EmailService
from .models import JobStatus
from .telegram_service import TelegramService

logger = logging.getLogger(__name__)


class DailyReporter:
    """Generates and dispatches the end-of-day report (Email HTML + local archive + optional Telegram)."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        email_service: EmailService,
        telegram_service: TelegramService | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.email = email_service
        self.telegram = telegram_service
        self.jinja = Environment(
            loader=FileSystemLoader(str(settings.templates_dir)),
            autoescape=select_autoescape(["html", "xml"]),
        )

    def build_report(self, day_iso: str | None = None) -> dict[str, Any]:
        tz = ZoneInfo(self.settings.timezone)
        now = datetime.now(tz)
        day_prefix = day_iso or now.strftime("%Y-%m-%d")
        display_date = now.strftime("%d/%m/%Y %H:%M (%Z)")

        rows = self.db.get_daily_summary_jobs(day_prefix, tz_name=self.settings.timezone)
        for r in rows:
            r["resume_pdf_name"] = Path(r["resume_pdf_path"]).name if r.get("resume_pdf_path") else ""

        applied_statuses = {
            JobStatus.APPLIED_EMAIL.value,
            JobStatus.APPLIED_BROWSER.value,
            JobStatus.SIMULATED_DRY_RUN.value,
        }
        applied_jobs = [r for r in rows if r["status"] in applied_statuses]
        pj_jobs = [r for r in rows if r["status"] == JobStatus.PJ_MANUAL_REVIEW.value]
        human_jobs = [
            r
            for r in rows
            if r["status"] in {JobStatus.WAITING_HUMAN.value, JobStatus.ERROR.value, JobStatus.READY_TO_APPLY.value}
        ]
        qa_jobs = self.db.list_open_questions()
        improvements = self.db.list_recent_improvements(limit=15, day_prefix=day_prefix, tz_name=self.settings.timezone)
        learned_rules = self.db.list_learned_rules()

        mode_label = "SIMULAÇÃO (DRY_RUN)" if self.settings.dry_run else "PRODUÇÃO 24/7"
        tpl = self.jinja.get_template("daily_report.html")
        html = tpl.render(
            report_date=display_date,
            mode_label=mode_label,
            applied_jobs=applied_jobs,
            pj_jobs=pj_jobs,
            human_jobs=human_jobs,
            qa_jobs=qa_jobs,
            improvements=improvements,
            learned_rules=learned_rules,
            total_discovered=len(rows),
        )

        plain_lines = [
            f"Relatório Diário Vaga-Agent — {display_date} ({mode_label})",
            f"Aplicadas: {len(applied_jobs)} | PJ p/ Revisão: {len(pj_jobs)} | Ação Humana: {len(human_jobs)} | Perguntas Q&A: {len(qa_jobs)}",
            "",
        ]
        if applied_jobs:
            plain_lines.append("=== VAGAS APLICADAS ===")
            for j in applied_jobs:
                plain_lines.append(f"- [{j['match_score']}%] {j['title']} ({j['company']}) -> {j['url']}")
        if pj_jobs:
            plain_lines.append("\n=== VAGAS PJ PARA SUA ANÁLISE CUIDADOSA (NÃO APLICADAS) ===")
            for j in pj_jobs:
                plain_lines.append(f"- [{j['match_score']}% PJ] {j['title']} ({j['company']}) -> {j['url']}")
        if human_jobs:
            plain_lines.append("\n=== AGUARDANDO AÇÃO HUMANA ===")
            for j in human_jobs:
                plain_lines.append(f"- {j['title']} ({j['company']}): {j['notes']} -> {j['url']}")
        if qa_jobs:
            plain_lines.append("\n=== PERGUNTAS PENDENTES (#Q) ===")
            for q in qa_jobs:
                plain_lines.append(f"- #Q{q.id} ({q.company}): {q.question_text}")
        if improvements:
            plain_lines.append("\n=== 🧠 MELHORIAS DO AGENTE (FEEDBACKS DE HOJE) ===")
            for imp in improvements:
                tag = "ERRO DO AGENTE" if imp["was_agent_error"] else "EXTERNO"
                plain_lines.append(f"- #F{imp['id']} [{tag}] {imp['job_title']}: {imp['improvement_applied']}")

        plain_text = "\n".join(plain_lines)
        report_file = self.settings.data_dir / f"report_{day_prefix}.html"
        report_file.write_text(html, encoding="utf-8")

        subject = (
            f"[Vaga-Agent] Relatório {now.strftime('%d/%m')} — "
            f"{len(applied_jobs)} aplicadas | {len(pj_jobs)} PJ p/ análise | {len(qa_jobs)} perguntas"
        )
        return {
            "subject": subject,
            "html": html,
            "plain": plain_text,
            "report_file": str(report_file),
            "counts": {
                "applied": len(applied_jobs),
                "pj": len(pj_jobs),
                "human": len(human_jobs),
                "qa": len(qa_jobs),
                "total": len(rows),
            },
        }

    def send_daily_report(self, day_iso: str | None = None) -> dict[str, Any]:
        rep = self.build_report(day_iso=day_iso)
        if self.email.is_configured and self.settings.notify_via_email:
            self.email.send_daily_report_email(rep["subject"], rep["html"], rep["plain"])
        if self.telegram and self.telegram.is_configured:
            self.telegram.send_long_text(rep["plain"])
        logger.info("Daily report generated at %s (%s)", rep["report_file"], rep["counts"])
        return rep

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from ..config import Settings
from ..database import Database
from ..email_service import EmailService
from ..models import ContractType, JobStatus

logger = logging.getLogger(__name__)


class EmailApplier:
    """
    Sends personalized applications with tailored PDF resumes to recruiter emails
    (e.g., extracted from public LinkedIn recruiter posts or GitHub job issues).
    Enforces strict guardrails: NEVER sends automatically for PJ jobs, respects DRY_RUN and daily caps.
    """

    def __init__(self, settings: Settings, db: Database, email_service: EmailService) -> None:
        self.settings = settings
        self.db = db
        self.email_service = email_service

    def apply(self, job_row: dict[str, Any]) -> JobStatus:
        job_id = int(job_row["id"])
        to_email = (job_row.get("recruiter_email") or "").strip()
        pdf_path_str = (job_row.get("resume_pdf_path") or "").strip()

        # Defense-in-depth guardrail: PJ jobs NEVER auto-apply!
        if job_row.get("contract_type") == ContractType.PJ.value:
            self.db.update_job_status(
                job_id,
                JobStatus.PJ_MANUAL_REVIEW,
                notes="Bloqueio de segurança: vaga PJ separada para sua análise manual.",
            )
            return JobStatus.PJ_MANUAL_REVIEW

        if not to_email:
            self.db.update_job_status(job_id, JobStatus.WAITING_HUMAN, notes="Sem e-mail de recrutador válido.")
            return JobStatus.WAITING_HUMAN

        if not pdf_path_str or not Path(pdf_path_str).exists():
            self.db.update_job_status(job_id, JobStatus.ERROR, notes="PDF personalizado não encontrado.")
            return JobStatus.ERROR

        sent_today = self.db.count_applied_today(JobStatus.APPLIED_EMAIL, tz_name=self.settings.timezone)
        if sent_today >= self.settings.max_email_applications_per_day:
            self.db.update_job_status(
                job_id,
                JobStatus.READY_TO_APPLY,
                notes=f"Limite diário de e-mails ({self.settings.max_email_applications_per_day}) atingido; aguardando próximo dia.",
            )
            return JobStatus.READY_TO_APPLY

        if self.settings.dry_run:
            self.db.update_job_status(
                job_id,
                JobStatus.SIMULATED_DRY_RUN,
                notes=f"[DRY_RUN] Enviaria e-mail para {to_email} com {Path(pdf_path_str).name}",
                mark_applied=True,
            )
            return JobStatus.SIMULATED_DRY_RUN

        if not self.settings.auto_send_email:
            self.db.update_job_status(
                job_id,
                JobStatus.WAITING_HUMAN,
                notes=f"AUTO_SEND_EMAIL=false — pronto para envio manual para {to_email} com {Path(pdf_path_str).name}",
            )
            return JobStatus.WAITING_HUMAN

        try:
            subject = self.email_service.send_recruiter_application(
                to_email=to_email,
                job_title=job_row["title"],
                company=job_row["company"],
                track=job_row.get("track") or "backend",
                custom_pitch=job_row.get("custom_pitch") or "",
                pdf_path=Path(pdf_path_str),
                recruiter_name=job_row.get("recruiter_name") or "",
                requested_subject=job_row.get("requested_email_subject") or "",
            )
            self.db.update_job_status(
                job_id,
                JobStatus.APPLIED_EMAIL,
                notes=f"Enviado para {to_email} (assunto: {subject})",
                mark_applied=True,
            )
            return JobStatus.APPLIED_EMAIL
        except Exception as exc:
            logger.exception("Failed sending recruiter email for job #%d", job_id)
            self.db.update_job_status(job_id, JobStatus.ERROR, notes=f"Erro ao enviar e-mail: {exc}")
            return JobStatus.ERROR

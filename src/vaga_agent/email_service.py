from __future__ import annotations

import email
import imaplib
import logging
import re
import smtplib
import unicodedata
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from .config import Settings
from .database import Database
from .qa_manager import QAManager

logger = logging.getLogger(__name__)


def _decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    parts = decode_header(value)
    decoded = []
    for chunk, charset in parts:
        if isinstance(chunk, bytes):
            decoded.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            decoded.append(chunk)
    return "".join(decoded).strip()


def _extract_email_bodies(msg: email.message.Message) -> tuple[str, str]:
    text_parts: list[str] = []
    html_parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp.lower():
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                text_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if payload is not None:
            charset = msg.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(decoded)
            else:
                text_parts.append(decoded)
    return "\n".join(text_parts).strip(), "\n".join(html_parts).strip()


class EmailService:
    """
    Authenticated SMTP + IMAP service (Gmail App Password — SPF/DKIM aligned).
    Handles:
      1. Recruiter email applications with tailored ASCII-safe PDF attachments.
      2. Outbound Q&A emails when a form asks a brand-new question.
      3. Inbound IMAP polling to capture Renan's email replies (#Q<id>) and memorize them.
      4. Inbound IMAP reading of official LinkedIn / Job Board alert emails.
      5. Daily HTML summary reports.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.profile = settings.load_master_profile()
        self.jinja = Environment(loader=FileSystemLoader(str(settings.templates_dir)))

    @property
    def is_configured(self) -> bool:
        return bool(self.settings.email_address and self.settings.email_app_password)

    def _send_message(self, msg: EmailMessage) -> None:
        if not self.is_configured:
            raise RuntimeError("EMAIL_ADDRESS e EMAIL_APP_PASSWORD não configurados no .env.")
        with smtplib.SMTP(self.settings.smtp_host, self.settings.smtp_port, timeout=30) as smtp:
            smtp.ehlo()
            smtp.starttls()
            smtp.ehlo()
            smtp.login(self.settings.email_address, self.settings.email_app_password)
            smtp.send_message(msg)

    def render_recruiter_email_body(
        self,
        job_title: str,
        company: str,
        custom_pitch: str,
        recruiter_name: str = "",
    ) -> str:
        tpl = self.jinja.get_template("recruiter_email.txt")
        p = self.profile["personal"]
        return tpl.render(
            recruiter_name=recruiter_name,
            job_title=job_title,
            company=company,
            custom_pitch=custom_pitch,
            portfolio_url=p["portfolio_url"],
            github_url=p["github_url"],
            linkedin_url=p["linkedin_url"],
            full_name=p["full_name"],
            phone=p["phone"],
            email=p["email"],
        )

    @property
    def _candidate_full_name(self) -> str:
        return str((self.profile.get("personal") or {}).get("full_name") or "Candidato").strip()

    @property
    def _candidate_first_name(self) -> str:
        return self._candidate_full_name.split()[0]

    @property
    def _candidate_ascii_slug(self) -> str:
        clean = "".join(
            c for c in unicodedata.normalize("NFKD", self._candidate_full_name) if not unicodedata.combining(c)
        )
        parts = [re.sub(r"[^A-Za-z0-9]+", "", p) for p in clean.split()[:2]]
        return "_".join(p for p in parts if p) or "Candidato"

    def send_recruiter_application(
        self,
        to_email: str,
        job_title: str,
        company: str,
        track: str,
        custom_pitch: str,
        pdf_path: Path,
        recruiter_name: str = "",
        requested_subject: str = "",
    ) -> str:
        full_name = self._candidate_full_name
        subject = (
            requested_subject.strip()
            if requested_subject.strip()
            else f"Candidatura — {job_title} | {full_name}"
        )
        body = self.render_recruiter_email_body(job_title, company, custom_pitch, recruiter_name)

        msg = EmailMessage()
        msg["From"] = f"{full_name} <{self.settings.email_address}>"
        msg["To"] = to_email
        msg["Subject"] = subject
        msg.set_content(body)

        # ASCII-safe attachment filename for maximum email server compatibility
        attach_name = f"Curriculo_{self._candidate_ascii_slug}_{track}.pdf"
        msg.add_attachment(
            pdf_path.read_bytes(),
            maintype="application",
            subtype="pdf",
            filename=attach_name,
        )
        self._send_message(msg)
        logger.info("Sent recruiter application email to %s (subject=%s)", to_email, subject)
        return subject

    def send_pending_question_email(
        self,
        question_id: int,
        job_title: str,
        company: str,
        job_url: str,
        question_text: str,
    ) -> None:
        if not self.is_configured:
            logger.warning("Email not configured; cannot email pending question #Q%d", question_id)
            return
        subject = f"[VAGA-AGENT #Q{question_id}] Pergunta de formulário — {company} ({job_title})"
        body = (
            f"Olá {self._candidate_first_name},\n\n"
            f"O agente encontrou uma pergunta inédita ao preencher a candidatura abaixo e pausou a vaga para você responder:\n\n"
            f"• Vaga: {job_title}\n"
            f"• Empresa: {company}\n"
            f"• Link: {job_url}\n"
            f"• Pergunta (#Q{question_id}): {question_text}\n\n"
            f"COMO RESPONDER:\n"
            f"Basta clicar em RESPONDER este e-mail escrevendo apenas a sua resposta nas primeiras linhas.\n"
            f"O agente vai ler sua resposta automaticamente, salvar no banco de memória para futuras vagas e retomar a candidatura!\n"
        )
        msg = EmailMessage()
        msg["From"] = f"Vaga-Agent <{self.settings.email_address}>"
        msg["To"] = self.settings.report_recipient_email
        msg["Subject"] = subject
        msg.set_content(body)
        self._send_message(msg)
        logger.info("Emailed pending question #Q%d to %s", question_id, self.settings.report_recipient_email)

    def send_human_action_alert(
        self,
        job_title: str,
        company: str,
        job_url: str,
        reason: str,
        pdf_path: str = "",
    ) -> None:
        if not self.is_configured:
            return
        subject = f"[VAGA-AGENT Ação Humana] {job_title} — {company}"
        body = (
            f"Olá {self._candidate_first_name},\n\n"
            f"A vaga abaixo pausou por segurança (sem burlar CAPTCHA/login/teste comportamental):\n\n"
            f"• Vaga: {job_title}\n"
            f"• Empresa: {company}\n"
            f"• Motivo: {reason}\n"
            f"• Link direto: {job_url}\n"
            f"• Currículo PDF personalizado: {pdf_path or 'gerado na pasta generated_resumes'}\n"
            f"• Acesso visual ao Chromium (noVNC): {self.settings.novnc_public_url}\n"
        )
        msg = EmailMessage()
        msg["From"] = f"Vaga-Agent <{self.settings.email_address}>"
        msg["To"] = self.settings.report_recipient_email
        msg["Subject"] = subject
        msg.set_content(body)
        self._send_message(msg)

    def send_daily_report_email(self, subject: str, html_body: str, plain_fallback: str) -> None:
        if not self.is_configured:
            logger.warning("Email not configured; daily report saved locally only.")
            return
        msg = EmailMessage()
        msg["From"] = f"Vaga-Agent 24/7 <{self.settings.email_address}>"
        msg["To"] = self.settings.report_recipient_email
        msg["Subject"] = subject
        msg.set_content(plain_fallback)
        msg.add_alternative(html_body, subtype="html")
        self._send_message(msg)
        logger.info("Sent daily report email to %s", self.settings.report_recipient_email)

    def poll_qa_replies(self, db: Database, qa_manager: QAManager) -> list[dict[str, Any]]:
        """Polls Gmail IMAP for Renan's replies to '[VAGA-AGENT #Q<id>]' emails."""
        if not self.is_configured:
            return []
        resolved: list[dict[str, Any]] = []
        try:
            with imaplib.IMAP4_SSL(self.settings.imap_host, self.settings.imap_port) as imap:
                imap.login(self.settings.email_address, self.settings.email_app_password)
                imap.select("INBOX")
                status, data = imap.search(None, '(SUBJECT "VAGA-AGENT #Q")')
                if status != "OK" or not data or not data[0]:
                    return []
                for num in data[0].split()[-30:]:
                    st, msg_data = imap.fetch(num, "(RFC822)")
                    if st != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                        continue
                    msg = email.message_from_bytes(msg_data[0][1])
                    msg_id = (msg.get("Message-ID") or f"qa_{num.decode()}").strip()
                    if db.is_email_processed(msg_id):
                        continue
                    subject = _decode_mime_header(msg.get("Subject"))
                    sender = _decode_mime_header(msg.get("From")).lower()
                    # Ignore the outbound prompt sent by Vaga-Agent itself; accept only user replies ("Re:" or non-agent display name)
                    if "vaga-agent <" in sender and not subject.lower().startswith("re:"):
                        continue
                    if self.settings.report_recipient_email.lower() not in sender and self.settings.email_address.lower() not in sender:
                        continue
                    text_body, _ = _extract_email_bodies(msg)
                    outcome = qa_manager.apply_user_reply(subject, text_body)
                    if outcome:
                        db.mark_email_processed(msg_id, "qa_reply")
                        resolved.append(outcome)
                        logger.info("Learned answer for #Q%d from Renan's email reply", outcome["question_id"])
        except Exception as exc:
            logger.warning("IMAP poll_qa_replies failed: %s", exc)
        return resolved

    def fetch_job_alert_emails(self, db: Database, max_emails: int = 15, since_days: int = 3) -> list[dict[str, str]]:
        """Fetches recent official LinkedIn / Job Board alert emails from IMAP (last `since_days` days only)."""
        if not self.is_configured:
            return []
        collected: list[dict[str, str]] = []
        senders = ["jobalerts-noreply@linkedin.com", "jobs-listings@linkedin.com", "programathor.com.br", "indeed.com", "glassdoor.com"]
        # RFC-3501 IMAP SINCE date format requires English 3-letter month regardless of OS locale
        months_en = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
        cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, since_days))
        since_str = f"{cutoff.day:02d}-{months_en[cutoff.month - 1]}-{cutoff.year}"
        try:
            with imaplib.IMAP4_SSL(self.settings.imap_host, self.settings.imap_port) as imap:
                imap.login(self.settings.email_address, self.settings.email_app_password)
                imap.select("INBOX")
                for sender_filter in senders:
                    st, data = imap.search(None, f'(SINCE "{since_str}" FROM "{sender_filter}")')
                    if st != "OK" or not data or not data[0]:
                        continue
                    for num in data[0].split()[-max_emails:]:
                        fst, msg_data = imap.fetch(num, "(RFC822)")
                        if fst != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                            continue
                        msg = email.message_from_bytes(msg_data[0][1])
                        msg_id = (msg.get("Message-ID") or f"alert_{sender_filter}_{num.decode()}").strip()
                        if db.is_email_processed(msg_id):
                            continue
                        text_body, html_body = _extract_email_bodies(msg)
                        collected.append(
                            {
                                "message_id": msg_id,
                                "sender": _decode_mime_header(msg.get("From")),
                                "subject": _decode_mime_header(msg.get("Subject")),
                                "text": text_body,
                                "html": html_body,
                            }
                        )
        except Exception as exc:
            logger.warning("IMAP fetch_job_alert_emails failed: %s", exc)
        return collected

from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from typing import Any

from ..browser_lock import BROWSER_PROFILE_LOCK
from ..config import Settings
from ..llm_client import LLMClient
from ..matcher import (
    extract_external_apply_urls,
    extract_recruiter_emails,
    extract_requested_subject,
)
from ..models import ApplyChannel, JobPosting
from ..telegram_service import TelegramService
from .base import BaseCollector

logger = logging.getLogger(__name__)

HIRING_SIGNAL_RE = re.compile(
    r"\b(vaga[s]?|oportunidade[s]?|est[aá]gio|estagi[aá]ri[oa]|estamos\s+contratando|"
    r"contratamos|contrata-se|processo\s+seletivo|envie\s+seu\s+curr[ií]culo|"
    r"enviar\s+(?:o\s+)?(?:curr[ií]culo|cv)|candidat(?:e-se|ar-se|ura)|"
    r"bolsa[\s\-]?aux[ií]lio|requisitos|benef[ií]cios|modelo\s+(?:remoto|h[ií]brido|presencial)|"
    r"regime\s+(?:clt|pj)|desenvolvedor|analista\s+de\s+dados|intelig[eê]ncia\s+artificial)\b",
    re.IGNORECASE,
)

# Messages from job seekers looking for a job (NOT hiring openings!) — must be ignored in forum groups
SEEKER_SELF_POST_RE = re.compile(
    r"\b(estou\s+(?:procurando|buscando|em\s+busca)|procuro\s+(?:vaga|est[aá]gio|oportunidade)|"
    r"busco\s+(?:vaga|est[aá]gio|oportunidade|recoloca[cç][aã]o)|"
    r"algu[eé]m\s+(?:sabe|indica|conhece|tem\s+dica)|"
    r"segue\s+meu\s+(?:curr[ií]culo|cv|linkedin)|estou\s+dispon[ií]vel\s+para\s+trabalhar|"
    r"quem\s+puder\s+indicar|me\s+ajudem\s+a\s+conseguir)\b",
    re.IGNORECASE,
)

STRUCTURE_SIGNAL_RE = re.compile(
    r"\b(requisitos|diferenciais|atividades|responsabilidades|benef[ií]cios|sal[aá]rio|"
    r"bolsa|remoto|h[ií]brido|presencial|clt|pj|link\s+para|inscreva-se|interessados)\b",
    re.IGNORECASE,
)


def _norm(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c)).lower()


def looks_like_whatsapp_job(text: str, mode: str = "jobs_only") -> tuple[bool, str]:
    """
    Fast deterministic filter separating real job announcements from forum chatter,
    questions, greetings, or job-seeker self-promotion posts.
    """
    clean = (text or "").strip()
    if len(clean) < 45:
        return False, "mensagem muito curta"

    if SEEKER_SELF_POST_RE.search(clean):
        return False, "post de candidato buscando vaga (não é anúncio de vaga)"

    emails = extract_recruiter_emails(clean)
    urls = extract_external_apply_urls(clean)
    hiring_hits = len(set(m.group(0).lower() for m in HIRING_SIGNAL_RE.finditer(clean)))
    structure_hits = len(set(m.group(0).lower() for m in STRUCTURE_SIGNAL_RE.finditer(clean)))
    has_apply_way = bool(emails or urls)

    if mode == "forum":
        # Strict threshold for mixed forum/chat groups
        if hiring_hits == 0:
            return False, "sem sinais de vaga em grupo fórum"
        if not has_apply_way and structure_hits < 2:
            return False, "sem link/e-mail nem estrutura de vaga em grupo fórum"
        if clean.rstrip().endswith("?") and not has_apply_way and structure_hits < 2:
            return False, "parece pergunta de fórum"
        return True, "candidata a vaga em fórum"

    # jobs_only group: still filter out admin announcements/greetings without job info
    if hiring_hits == 0 and not has_apply_way:
        return False, "mensagem sem sinais de vaga ou link/e-mail"
    return True, "vaga em grupo dedicado"


def parse_whatsapp_job_message(
    group_name: str,
    message_text: str,
    mode: str = "jobs_only",
    track_hint: str = "backend",
    llm: LLMClient | None = None,
) -> JobPosting | None:
    """
    Validates whether a WhatsApp group message is a real job posting (using LLM verification
    for forum groups when configured) and converts it into a structured JobPosting.
    """
    is_candidate, _ = looks_like_whatsapp_job(message_text, mode=mode)
    if not is_candidate:
        return None

    clean = message_text.strip()
    emails = extract_recruiter_emails(clean)
    urls = extract_external_apply_urls(clean)
    requested_subject = extract_requested_subject(clean)

    recruiter_email = emails[0] if emails else ""
    apply_url = urls[0] if urls else ""

    # Derive reasonable default title from first meaningful line
    lines = [ln.strip(" •-*🔥🚀📢💼✨[]") for ln in clean.splitlines() if len(ln.strip()) >= 6]
    title = (lines[0] if lines else clean)[:115]
    company = f"WhatsApp ({group_name})"

    # For forum groups, ask LLM to confirm it's genuinely an open job posting and extract clean metadata
    if mode == "forum" and llm is not None and llm.is_available:
        verified = _verify_forum_message_with_llm(llm, group_name, clean)
        if verified is not None:
            if not verified.get("is_job_opening"):
                return None
            if verified.get("title"):
                title = str(verified["title"]).strip()[:115]
            if verified.get("company"):
                company = str(verified["company"]).strip()[:80]
            if verified.get("recruiter_email") and not recruiter_email:
                recruiter_email = str(verified["recruiter_email"]).strip().lower()
            if verified.get("apply_url") and not apply_url:
                apply_url = str(verified["apply_url"]).strip()
            if verified.get("requested_email_subject") and not requested_subject:
                requested_subject = str(verified["requested_email_subject"]).strip()

    if recruiter_email and apply_url:
        channel = ApplyChannel.BOTH
    elif recruiter_email:
        channel = ApplyChannel.EMAIL
    elif apply_url:
        channel = ApplyChannel.EXTERNAL_LINK
    else:
        channel = ApplyChannel.UNKNOWN

    # Stable dedup URL/id based on apply_url or message content hash
    msg_hash = hashlib.sha256(f"{group_name}|{clean[:400]}".encode("utf-8")).hexdigest()[:16]
    canonical_url = apply_url or f"whatsapp://group/{hashlib.sha256(group_name.encode('utf-8')).hexdigest()[:8]}/{msg_hash}"

    return JobPosting(
        external_id=f"wpp_{msg_hash}",
        source=f"whatsapp:{group_name}",
        title=title,
        company=company,
        location="Brasil / Conforme mensagem",
        url=canonical_url,
        apply_url=apply_url,
        recruiter_email=recruiter_email,
        requested_email_subject=requested_subject,
        description=clean[:5000],
        track_hint=track_hint,
        apply_channel=channel,
    )


def _verify_forum_message_with_llm(llm: LLMClient, group_name: str, text: str) -> dict[str, Any] | None:
    sys_prompt = (
        "Você analisa mensagens de um grupo de WhatsApp estilo fórum de tecnologia no Brasil. "
        "Determine se a mensagem está DIVULGANDO UMA VAGA DE EMPREGO/ESTÁGIO real (is_job_opening=true) "
        "ou se é apenas conversa, dúvida, meme, curso, propaganda ou candidato procurando emprego (is_job_opening=false)."
    )
    user_prompt = (
        f"Grupo: {group_name}\nMensagem:\n{text[:2500]}\n\n"
        'Retorne JSON: {"is_job_opening": true/false, "title": "cargo curto", "company": "empresa ou \'\'", '
        '"recruiter_email": "email ou \'\'", "apply_url": "url ou \'\'", "requested_email_subject": "assunto ou \'\'"}'
    )
    return llm.complete_json(sys_prompt, user_prompt, temperature=0.0)


class WhatsAppGroupsCollector(BaseCollector):
    """
    Strictly READ-ONLY WhatsApp Web group monitor using Renan's persistent Chromium profile in Docker.
    NEVER sends messages on WhatsApp — only opens configured groups, reads recent messages,
    identifies real job postings (even inside noisy forum groups), and feeds them into the pipeline.
    """

    name = "whatsapp_groups"

    def __init__(
        self,
        settings: Settings,
        llm: LLMClient | None = None,
        telegram: TelegramService | None = None,
    ) -> None:
        self.settings = settings
        self.llm = llm or LLMClient(settings)
        self.telegram = telegram

    def collect(self) -> list[JobPosting]:
        cfg = self.settings.load_whatsapp_groups()
        if not cfg.get("enabled", False):
            return []

        groups = cfg.get("groups") or []
        if not groups:
            return []

        try:
            from playwright.sync_api import sync_playwright  # type: ignore
        except ImportError:
            logger.info("Playwright not installed locally; WhatsAppGroupsCollector runs inside Docker.")
            return []

        max_msgs = int(cfg.get("max_messages_per_group", 25))
        postings: list[JobPosting] = []

        with BROWSER_PROFILE_LOCK:
            self.settings.browser_profile_dir.mkdir(parents=True, exist_ok=True)
            try:
                with sync_playwright() as p:
                    context = p.chromium.launch_persistent_context(
                        user_data_dir=str(self.settings.browser_profile_dir),
                        headless=self.settings.browser_headless,
                        viewport={"width": 1366, "height": 860},
                        locale="pt-BR",
                    )
                    page = context.new_page()
                    page.set_default_timeout(25000)
                    page.goto("https://web.whatsapp.com", wait_until="domcontentloaded")
                    page.wait_for_timeout(5000)

                    # Detect if QR code login is needed (session disconnected)
                    if page.locator('canvas[aria-label*="QR"], div[data-ref]').count() > 0:
                        logger.warning("WhatsApp Web session disconnected (QR code visible). Run `vaga-agent whatsapp-login`.")
                        if self.telegram and self.telegram.is_configured:
                            self.telegram.send_text(
                                "⚠️ WhatsApp Web desconectado no Chromium do Docker! "
                                f"Rode `vaga-agent whatsapp-login` e escaneie o QR Code no noVNC ({self.settings.novnc_public_url})."
                            )
                        context.close()
                        return []

                    # Wait for sidebar chat list to load
                    page.wait_for_selector("#pane-side, div[role='grid']", timeout=25000)

                    for grp in groups:
                        g_name = str(grp.get("name") or "").strip()
                        g_mode = str(grp.get("mode") or "jobs_only").strip().lower()
                        g_track = str(grp.get("track_hint") or "backend").strip().lower()
                        if not g_name:
                            continue
                        try:
                            messages = self._read_group_messages(page, g_name, max_msgs)
                            for msg_text in messages:
                                jp = parse_whatsapp_job_message(
                                    group_name=g_name,
                                    message_text=msg_text,
                                    mode=g_mode,
                                    track_hint=g_track,
                                    llm=self.llm,
                                )
                                if jp:
                                    postings.append(jp)
                        except Exception as exc:
                            logger.warning("Failed reading WhatsApp group '%s': %s", g_name, exc)

                    context.close()
            except Exception as exc:
                logger.warning("WhatsAppGroupsCollector failed: %s", exc)

        logger.info("WhatsAppGroupsCollector extracted %d job postings across %d groups", len(postings), len(groups))
        return postings

    def _read_group_messages(self, page: Any, group_name: str, max_messages: int) -> list[str]:
        # Search for the group in WhatsApp Web sidebar search box
        search_box = page.locator('div[contenteditable="true"][data-tab="3"], div[role="textbox"][aria-label*="Pesquisar"], div[role="textbox"][aria-label*="Search"]')
        if search_box.count() == 0:
            raise RuntimeError("WhatsApp Web search box not found")

        sb = search_box.first
        sb.click()
        page.keyboard.press("Control+A")
        page.keyboard.press("Backspace")
        sb.type(group_name, delay=35)
        page.wait_for_timeout(1400)

        # Click matching chat row by title attribute or visible text
        chat_item = page.locator(f'span[title="{group_name}"]')
        if chat_item.count() == 0:
            chat_item = page.locator(f'#pane-side span[title*="{group_name}"]')
        if chat_item.count() == 0:
            logger.warning("WhatsApp group '%s' not found in sidebar", group_name)
            return []

        chat_item.first.click()
        page.wait_for_timeout(1600)

        # Expand any "Ler mais" / "Read more" buttons inside visible messages before reading
        read_more = page.locator('div#main span[role="button"]:has-text("Ler mais"), div#main span[role="button"]:has-text("Read more")')
        for idx in range(min(read_more.count(), 15)):
            try:
                read_more.nth(idx).click()
            except Exception:
                pass
        page.wait_for_timeout(400)

        # Collect text from the last N message bubbles in #main
        bubbles = page.locator('div#main div.message-in, div#main div[data-pre-plain-text]')
        total = bubbles.count()
        start = max(0, total - max_messages)
        texts: list[str] = []
        seen: set[str] = set()
        for i in range(start, total):
            try:
                raw = (bubbles.nth(i).inner_text() or "").strip()
                if raw and raw not in seen:
                    seen.add(raw)
                    texts.append(raw)
            except Exception:
                continue
        return texts

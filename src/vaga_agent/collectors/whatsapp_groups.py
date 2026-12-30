from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from typing import Any
from urllib.parse import quote

import httpx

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

PROMO_ONLY_RE = re.compile(
    r"(aprenda\s+(?:a\s+)?programar\s+do\s+zero|aprenda\s+programa[cç][aã]o\s+do\s+zero|"
    r"promo[cç][aã]o\s+exclusiva|90%\s+off|de\s+r\$\s*\d+.*por\s+apenas\s+r\$|"
    r"para\s+de\s+pagar\s+caro|grupo\s+(?:com|de)\s+bate[\s\-]?papo|"
    r"criou\s+um\s+grupo\s+de\s+bate[\s\-]?papo|lembrando\s+que\s+temos\s+um\s+grupo)",
    re.IGNORECASE,
)

PROMO_FOOTER_SPLIT_RE = re.compile(r"\n\s*[_\-=]{5,}\s*\n")
URL_IN_LINE_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)
DIGEST_NOISE_LINE_RE = re.compile(
    r"^(segue\s+as\s+vagas|postamos\s+muito\s+mais|confira\s+as\s+vagas|novas\s+vagas|"
    r"vagas\s+de\s+hoje|compartilhe\s+com|entre\s+no\s+nosso|acesse\s+nosso|siga\s+nosso|"
    r"mais\s+vagas\s+em|discord|telegram|whatsapp)",
    re.IGNORECASE,
)


def _norm(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c)).lower().strip()


def _strip_whatsapp_promo_footer(text: str) -> str:
    """Removes sponsor/affiliate course footers appended after `_____` / `-----` dividers."""
    clean = (text or "").strip()
    parts = PROMO_FOOTER_SPLIT_RE.split(clean)
    if len(parts) <= 1:
        return clean
    kept: list[str] = [parts[0]]
    for part in parts[1:]:
        low = part.lower()
        if PROMO_ONLY_RE.search(part) or any(tok in low for tok in ("hotmart.com", "kiwify", "eduzz", "cupom", "r$9", "por apenas")):
            continue
        kept.append(part)
    return "\n".join(kept).strip()


def _clean_whatsapp_title(raw: str) -> str:
    t = re.sub(r"@all\b", "", raw or "", flags=re.IGNORECASE)
    t = t.replace("*", "").replace("`", "")
    # Strip common leading bullet/emoji markers
    t = re.sub(r"^[\s•\-–—►▶▸▪▫📍🚨🔎🔥🚀📢💼✨⚡👉🎯✅📌💻🌐🟢🔵🟡🔴🟣🟠⭐]+", "", t)
    t = re.sub(r"\s+", " ", t).strip(" -:•|[]")
    return t[:115]


def looks_like_whatsapp_job(text: str, mode: str = "jobs_only") -> tuple[bool, str]:
    """
    Fast deterministic filter separating real job announcements from forum chatter,
    questions, greetings, affiliate promos, or job-seeker self-promotion posts.
    """
    clean = _strip_whatsapp_promo_footer(text)
    if len(clean) < 40:
        return False, "mensagem muito curta"

    if SEEKER_SELF_POST_RE.search(clean):
        return False, "post de candidato buscando vaga (não é anúncio de vaga)"

    emails = extract_recruiter_emails(clean)
    urls = extract_external_apply_urls(clean)
    hiring_hits = len(set(m.group(0).lower() for m in HIRING_SIGNAL_RE.finditer(clean)))
    structure_hits = len(set(m.group(0).lower() for m in STRUCTURE_SIGNAL_RE.finditer(clean)))
    has_apply_way = bool(emails or urls)

    if PROMO_ONLY_RE.search(clean) and not has_apply_way:
        return False, "anúncio promocional/grupo sem link real de vaga"

    if mode == "forum":
        if hiring_hits == 0:
            return False, "sem sinais de vaga em grupo fórum"
        if not has_apply_way and structure_hits < 2:
            return False, "sem link/e-mail nem estrutura de vaga em grupo fórum"
        if clean.rstrip().endswith("?") and not has_apply_way and structure_hits < 2:
            return False, "parece pergunta de fórum"
        return True, "candidata a vaga em fórum"

    if not has_apply_way:
        # In jobs_only groups, if a message has a URL that was stripped as promo (chat.whatsapp.com / hotmart / discord)
        # and no recruiter email or structured job description, discard it!
        if URL_IN_LINE_RE.search(clean) and structure_hits < 2:
            return False, "apenas link promocional/comunidade sem link real de vaga"
        if hiring_hits == 0 or structure_hits < 1:
            return False, "mensagem sem sinais de vaga ou link/e-mail"
    return True, "vaga em grupo dedicado"


def _split_multi_job_digest(
    group_name: str,
    clean: str,
    valid_urls: list[str],
    track_hint: str,
) -> list[JobPosting]:
    """
    Splits WhatsApp digest messages that list multiple job openings (each with its own title + URL)
    into individual JobPostings so each role is scored and matched independently.
    """
    valid_url_set = set(valid_urls)
    lines = [ln.strip() for ln in clean.splitlines()]
    postings: list[JobPosting] = []
    seen_urls: set[str] = set()
    header_context = ""

    # Capture optional short digest header (e.g., "5 OPORTUNIDADES JÚNIOR E REMOTAS" or "VAGAS CRESOL")
    for ln in lines[:4]:
        if ln and not URL_IN_LINE_RE.search(ln) and not DIGEST_NOISE_LINE_RE.search(ln):
            header_context = _clean_whatsapp_title(ln)
            break

    for idx, ln in enumerate(lines):
        found_urls = [u.rstrip(".,;:)*_") for u in URL_IN_LINE_RE.findall(ln)]
        job_urls_here = [u for u in found_urls if u in valid_url_set and u not in seen_urls]
        if not job_urls_here:
            continue

        # Collect up to 3 preceding non-URL, non-noise lines belonging to this job item
        ctx_lines: list[str] = []
        for back in range(idx - 1, max(-1, idx - 5), -1):
            prev = lines[back]
            if not prev:
                if ctx_lines:
                    break
                continue
            if URL_IN_LINE_RE.search(prev):
                break
            if DIGEST_NOISE_LINE_RE.search(prev):
                continue
            ctx_lines.insert(0, prev)

        # Also check inline text before the URL on the same line (e.g. "Dev Node Jr: https://...")
        inline_prefix = URL_IN_LINE_RE.sub("", ln).strip(" -:|👉🔗")
        if inline_prefix and len(inline_prefix) >= 5 and not DIGEST_NOISE_LINE_RE.search(inline_prefix):
            ctx_lines.append(inline_prefix)

        for u in job_urls_here:
            seen_urls.add(u)
            raw_title = ctx_lines[0] if ctx_lines else header_context or u
            title = _clean_whatsapp_title(raw_title) or "Vaga via WhatsApp"
            snippet_parts = []
            if header_context and header_context.lower() not in title.lower():
                snippet_parts.append(header_context)
            snippet_parts.extend(ctx_lines)
            snippet_parts.append(u)
            desc = "\n".join(snippet_parts).strip()

            msg_hash = hashlib.sha256(f"{group_name}|{u}".encode("utf-8")).hexdigest()[:16]
            postings.append(
                JobPosting(
                    external_id=f"wpp_{msg_hash}",
                    source=f"whatsapp:{group_name}",
                    title=title,
                    company=f"WhatsApp ({group_name})",
                    location="Brasil / Conforme mensagem",
                    url=u,
                    apply_url=u,
                    recruiter_email="",
                    requested_email_subject="",
                    description=desc[:5000],
                    track_hint=track_hint,
                    apply_channel=ApplyChannel.EXTERNAL_LINK,
                )
            )
    return postings


def parse_whatsapp_job_messages(
    group_name: str,
    message_text: str,
    mode: str = "jobs_only",
    track_hint: str = "backend",
    llm: LLMClient | None = None,
) -> list[JobPosting]:
    """
    Parses a WhatsApp message into 0, 1, or N structured JobPostings (automatically splitting
    multi-job digest posts and stripping affiliate/course sponsor footers).
    """
    clean = _strip_whatsapp_promo_footer(message_text)
    is_candidate, _ = looks_like_whatsapp_job(clean, mode=mode)
    if not is_candidate:
        return []

    emails = extract_recruiter_emails(clean)
    urls = extract_external_apply_urls(clean)

    # Multi-job digest message (2+ distinct real job URLs) -> split into individual postings
    if len(urls) >= 2 and not emails:
        split_jobs = _split_multi_job_digest(group_name, clean, urls, track_hint)
        if split_jobs:
            return split_jobs

    single = _parse_single_whatsapp_job_message(
        group_name=group_name,
        clean=clean,
        emails=emails,
        urls=urls,
        mode=mode,
        track_hint=track_hint,
        llm=llm,
    )
    return [single] if single else []


def parse_whatsapp_job_message(
    group_name: str,
    message_text: str,
    mode: str = "jobs_only",
    track_hint: str = "backend",
    llm: LLMClient | None = None,
) -> JobPosting | None:
    """Backward-compatible single-job wrapper over `parse_whatsapp_job_messages`."""
    items = parse_whatsapp_job_messages(
        group_name=group_name,
        message_text=message_text,
        mode=mode,
        track_hint=track_hint,
        llm=llm,
    )
    return items[0] if items else None


def _parse_single_whatsapp_job_message(
    group_name: str,
    clean: str,
    emails: list[str],
    urls: list[str],
    mode: str = "jobs_only",
    track_hint: str = "backend",
    llm: LLMClient | None = None,
) -> JobPosting | None:
    requested_subject = extract_requested_subject(clean)
    recruiter_email = emails[0] if emails else ""
    apply_url = urls[0] if urls else ""

    lines = [_clean_whatsapp_title(ln) for ln in clean.splitlines() if len(_clean_whatsapp_title(ln)) >= 5]
    title = (lines[0] if lines else _clean_whatsapp_title(clean))[:115]
    company = f"WhatsApp ({group_name})"

    if mode == "forum" and llm is not None and llm.is_available:
        verified = _verify_forum_message_with_llm(llm, group_name, clean)
        if verified is not None:
            if not verified.get("is_job_opening"):
                return None
            if verified.get("title"):
                title = _clean_whatsapp_title(str(verified["title"]))
            if verified.get("company"):
                company = str(verified["company"]).strip()[:80]
            if verified.get("recruiter_email") and not recruiter_email:
                recruiter_email = str(verified["recruiter_email"]).strip().lower()
            if verified.get("apply_url") and not apply_url:
                cand_urls = extract_external_apply_urls(str(verified["apply_url"]))
                if cand_urls:
                    apply_url = cand_urls[0]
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

    msg_hash = hashlib.sha256(f"{group_name}|{clean[:400]}".encode("utf-8")).hexdigest()[:16]
    canonical_url = apply_url or f"whatsapp://group/{hashlib.sha256(group_name.encode('utf-8')).hexdigest()[:8]}/{msg_hash}"

    return JobPosting(
        external_id=f"wpp_{msg_hash}",
        source=f"whatsapp:{group_name}",
        title=title or "Vaga via WhatsApp",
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


class WAHAReadOnlyClient:
    """
    Strictly READ-ONLY client for an existing WAHA (WhatsApp HTTP API) container.
    Never sends messages — only lists groups and fetches recent messages from configured groups.
    """

    def __init__(self, base_url: str, api_key: str = "", session: str = "default") -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.headers: dict[str, str] = {"Accept": "application/json"}
        if api_key:
            self.headers["X-Api-Key"] = api_key

    def list_groups(self) -> list[dict[str, str]]:
        """
        Returns normalized list of ALL WhatsApp groups (`@g.us`, including Community sub-groups)
        and channels (`@newsletter`) by merging `/groups`, `/chats?limit=500`, and `/channels`.
        """
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        with httpx.Client(timeout=25.0, headers=self.headers) as client:
            # 1. Merge BOTH /groups AND /chats?limit=500 (Community sub-groups often appear only in /chats!)
            for path, params in (
                (f"/api/{self.session}/groups", {"limit": 200}),
                (f"/api/{self.session}/chats", {"limit": 500}),
            ):
                try:
                    resp = client.get(f"{self.base_url}{path}", params=params)
                    if resp.status_code != 200:
                        continue
                    data = resp.json()
                    raw_list = list(data.values()) if isinstance(data, dict) else (data if isinstance(data, list) else [])
                except Exception as exc:
                    logger.debug("WAHA %s failed: %s", path, exc)
                    continue

                for item in raw_list:
                    if not isinstance(item, dict):
                        continue
                    raw_id = item.get("id") or item.get("JID") or ""
                    if isinstance(raw_id, dict):
                        raw_id = raw_id.get("_serialized") or ""
                    chat_id = str(raw_id).strip()
                    if not (chat_id.endswith("@g.us") or chat_id.endswith("@newsletter")) or chat_id in seen:
                        continue
                    name = str(
                        item.get("subject")
                        or item.get("name")
                        or item.get("Name")
                        or (item.get("groupMetadata") or {}).get("subject")
                        or chat_id
                    ).strip()
                    seen.add(chat_id)
                    kind = "channel" if chat_id.endswith("@newsletter") else "group"
                    out.append({"id": chat_id, "name": name, "kind": kind})

            # 2. Channels / Newsletters (@newsletter) via dedicated /channels endpoint
            try:
                resp = client.get(f"{self.base_url}/api/{self.session}/channels")
                if resp.status_code == 200:
                    channels_data = resp.json()
                    if isinstance(channels_data, list):
                        for ch in channels_data:
                            if not isinstance(ch, dict):
                                continue
                            cid = str(ch.get("id") or "").strip()
                            if not cid or cid in seen:
                                continue
                            cname = str(ch.get("name") or ch.get("subject") or cid).strip()
                            seen.add(cid)
                            out.append({"id": cid, "name": cname, "kind": "channel"})
            except Exception as exc:
                logger.debug("WAHA /channels failed (engine may not support channels): %s", exc)

        return out

    def get_group_messages(self, chat_id: str, limit: int = 25, invite_url: str = "") -> list[str]:
        """
        Fetches recent message texts from a WhatsApp group (`@g.us`) OR channel (`@newsletter` / invite code)
        via WAHA in strictly read-only mode.
        """
        raw_msgs: list[Any] = []
        invite_code = _extract_channel_invite_code(invite_url or chat_id)
        is_channel = chat_id.endswith("@newsletter") or bool(invite_code)

        candidate_urls: list[str] = []
        if is_channel:
            ch_key = quote(invite_code or chat_id, safe="")
            candidate_urls.append(f"{self.base_url}/api/{self.session}/channels/{ch_key}/messages/preview")
        if chat_id:
            encoded_id = quote(chat_id, safe="")
            candidate_urls.append(f"{self.base_url}/api/{self.session}/chats/{encoded_id}/messages")

        last_err: Exception | None = None
        with httpx.Client(timeout=25.0, headers=self.headers) as client:
            for url in candidate_urls:
                try:
                    resp = client.get(url, params={"limit": limit, "downloadMedia": "false"})
                    if resp.status_code == 200:
                        data = resp.json()
                        if isinstance(data, list):
                            raw_msgs = data
                            break
                        if isinstance(data, dict) and isinstance(data.get("messages"), list):
                            raw_msgs = data["messages"]
                            break
                except Exception as exc:
                    last_err = exc
                    logger.debug("WAHA messages endpoint %s failed: %s", url, exc)

        if not raw_msgs and last_err is not None:
            raise last_err

        texts: list[str] = []
        for m in raw_msgs:
            if not isinstance(m, dict):
                continue
            # Channel preview responses sometimes nest message fields under {"message": {...}}
            inner = m.get("message") if isinstance(m.get("message"), dict) else m
            body = str(inner.get("body") or inner.get("text") or m.get("body") or "").strip()
            if not body:
                data_obj = inner.get("_data") or m.get("_data") or {}
                if isinstance(data_obj, dict):
                    body = str(data_obj.get("caption") or data_obj.get("body") or "").strip()
            if body:
                texts.append(body)
        return texts


def _extract_channel_invite_code(raw: str) -> str:
    m = re.search(r"whatsapp\.com/channel/([A-Za-z0-9_\-]+)", raw or "", re.IGNORECASE)
    return m.group(1) if m else ""


def match_waha_group(configured_group: dict[str, Any], waha_groups: list[dict[str, str]]) -> dict[str, str] | None:
    """Matches a configured YAML group/channel entry by invite_url, explicit chat_id, or normalized name."""
    invite_url = str(configured_group.get("invite_url") or configured_group.get("url") or "").strip()
    if invite_url:
        return {
            "id": str(configured_group.get("chat_id") or ""),
            "name": str(configured_group.get("name") or "Canal WhatsApp"),
            "invite_url": invite_url,
            "kind": "channel",
        }

    target_id = str(configured_group.get("chat_id") or "").strip()
    if target_id:
        for g in waha_groups:
            if g["id"] == target_id:
                return g
        return {"id": target_id, "name": str(configured_group.get("name") or target_id)}

    target_name = _norm(str(configured_group.get("name") or ""))
    if not target_name:
        return None
    for g in waha_groups:
        if _norm(g["name"]) == target_name:
            return g
    for g in waha_groups:
        if target_name in _norm(g["name"]) or _norm(g["name"]) in target_name:
            return g
    return None


class WhatsAppGroupsCollector(BaseCollector):
    """
    Strictly READ-ONLY WhatsApp group monitor supporting TWO backends:
      1. WAHA REST API (preferred when WAHA_BASE_URL is set — reuses your existing WAHA container
         with zero extra Chromium RAM and zero QR rescan!).
      2. Playwright Chromium persistent profile (fallback when WAHA is not configured).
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

        groups = list(cfg.get("groups") or []) + list(cfg.get("channels") or [])
        if not groups:
            return []

        max_msgs = int(cfg.get("max_messages_per_group", 25))
        if self.settings.waha_base_url:
            return self._collect_via_waha(groups, max_msgs)
        return self._collect_via_playwright(groups, max_msgs)

    def _collect_via_waha(self, groups: list[dict[str, Any]], max_msgs: int) -> list[JobPosting]:
        client = WAHAReadOnlyClient(
            base_url=self.settings.waha_base_url,
            api_key=self.settings.waha_api_key,
            session=self.settings.waha_session,
        )
        postings: list[JobPosting] = []
        try:
            waha_groups = client.list_groups()
        except Exception as exc:
            logger.warning("WAHA list_groups failed (%s): %s", self.settings.waha_base_url, exc)
            return []

        for grp in groups:
            g_mode = str(grp.get("mode") or "jobs_only").strip().lower()
            g_track = str(grp.get("track_hint") or "backend").strip().lower()
            matched = match_waha_group(grp, waha_groups)
            if not matched:
                logger.warning("WAHA group '%s' not found (run `vaga-agent waha-groups` to check exact names)", grp.get("name"))
                continue
            try:
                messages = client.get_group_messages(
                    matched.get("id", ""),
                    limit=max_msgs,
                    invite_url=matched.get("invite_url", ""),
                )
                for msg_text in messages:
                    postings.extend(
                        parse_whatsapp_job_messages(
                            group_name=matched["name"],
                            message_text=msg_text,
                            mode=g_mode,
                            track_hint=g_track,
                            llm=self.llm,
                        )
                    )
            except Exception as exc:
                logger.warning("Failed reading WAHA group '%s' (%s): %s", matched["name"], matched["id"], exc)

        logger.info("WhatsAppGroupsCollector (WAHA) extracted %d job postings across %d groups", len(postings), len(groups))
        return postings

    def _collect_via_playwright(self, groups: list[dict[str, Any]], max_msgs: int) -> list[JobPosting]:
        try:
            from playwright.sync_api import sync_playwright  # type: ignore
        except ImportError:
            logger.info("Playwright not installed locally; WhatsAppGroupsCollector runs inside Docker or via WAHA.")
            return []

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

                    if page.locator('canvas[aria-label*="QR"], div[data-ref]').count() > 0:
                        logger.warning("WhatsApp Web session disconnected (QR code visible). Run `vaga-agent whatsapp-login`.")
                        if self.telegram and self.telegram.is_configured:
                            self.telegram.send_text(
                                "⚠️ WhatsApp Web desconectado no Chromium do Docker! "
                                f"Rode `vaga-agent whatsapp-login` e escaneie o QR Code no noVNC ({self.settings.novnc_public_url})."
                            )
                        context.close()
                        return []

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
                                postings.extend(
                                    parse_whatsapp_job_messages(
                                        group_name=g_name,
                                        message_text=msg_text,
                                        mode=g_mode,
                                        track_hint=g_track,
                                        llm=self.llm,
                                    )
                                )
                        except Exception as exc:
                            logger.warning("Failed reading WhatsApp group '%s': %s", g_name, exc)

                    context.close()
            except Exception as exc:
                logger.warning("WhatsAppGroupsCollector failed: %s", exc)

        logger.info("WhatsAppGroupsCollector (Playwright) extracted %d job postings across %d groups", len(postings), len(groups))
        return postings

    def _read_group_messages(self, page: Any, group_name: str, max_messages: int) -> list[str]:
        search_box = page.locator(
            'div[contenteditable="true"][data-tab="3"], '
            'div[role="textbox"][aria-label*="Pesquisar"], '
            'div[role="textbox"][aria-label*="Search"]'
        )
        if search_box.count() == 0:
            raise RuntimeError("WhatsApp Web search box not found")

        sb = search_box.first
        sb.click()
        page.keyboard.press("Control+A")
        page.keyboard.press("Backspace")
        sb.type(group_name, delay=35)
        page.wait_for_timeout(1400)

        chat_item = page.locator(f'span[title="{group_name}"]')
        if chat_item.count() == 0:
            chat_item = page.locator(f'#pane-side span[title*="{group_name}"]')
        if chat_item.count() == 0:
            logger.warning("WhatsApp group '%s' not found in sidebar", group_name)
            return []

        chat_item.first.click()
        page.wait_for_timeout(1600)

        read_more = page.locator(
            'div#main span[role="button"]:has-text("Ler mais"), '
            'div#main span[role="button"]:has-text("Read more")'
        )
        for idx in range(min(read_more.count(), 15)):
            try:
                read_more.nth(idx).click()
            except Exception:
                pass
        page.wait_for_timeout(400)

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

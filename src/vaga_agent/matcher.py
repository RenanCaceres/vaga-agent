from __future__ import annotations

import re
import unicodedata
from typing import Any
from urllib.parse import urlparse

from .config import Settings
from .llm_client import LLMClient
from .models import ApplyChannel, ContractType, JobPosting, JobStatus, MatchEvaluation, WorkMode

EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b")
URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+")
SUBJECT_RE = re.compile(
    r"(?:assunto|subject|t[ií]tulo\s+do\s+e-?mail)\s*(?::|como|com)?\s*"
    r"(?:[\"“'‘]([^\"”'’\n]{3,80})[\"”'’]|([^\n;]{4,80}?)(?=\.\s|[;\n]|$))",
    re.IGNORECASE,
)

IGNORED_EMAIL_DOMAINS = {
    "example.com",
    "email.com",
    "seuemail.com",
    "dominio.com",
    "linkedin.com",
    "github.com",
    "noreply.github.com",
}

IGNORED_EMAIL_PREFIXES = ("noreply", "no-reply", "donotreply", "mailer-daemon", "postmaster")

SENIOR_PATTERN = re.compile(
    r"\b(s[eê]nior|sr\.?|pleno|pl\.?|staff|principal|tech\s*lead|especialista|coordenador|gerente|head\s+of|arquiteto|diretor)\b",
    re.IGNORECASE,
)
INTERN_PATTERN = re.compile(r"\b(est[aá]gio|estagi[aá]ri[oa]|intern|internship)\b", re.IGNORECASE)
JUNIOR_PATTERN = re.compile(r"\b(j[uú]nior|jr\.?|entry[\s\-]level|trainee|iniciante|assistente)\b", re.IGNORECASE)
PJ_PATTERN = re.compile(r"\b(pj|pessoa\s+jur[ií]dica|mei|contrata[cç][aã]o\s+pj|regime\s+pj)\b", re.IGNORECASE)
CLT_PATTERN = re.compile(r"\b(clt|carteira\s+assinada|efetivo)\b", re.IGNORECASE)

REMOTE_PATTERN = re.compile(r"\b(remot[oa]|home\s*office|remote|100%\s*remot[oa]|trabalho\s+remoto)\b", re.IGNORECASE)
HYBRID_PATTERN = re.compile(r"\b(h[ií]brid[oa]|hybrid)\b", re.IGNORECASE)
ONSITE_PATTERN = re.compile(r"\b(presencial|on[\s\-]?site|alocado)\b", re.IGNORECASE)

# International / non-Brazil signals -> strictly rejected when only_brazil_jobs=true
FOREIGN_LOCATION_PATTERN = re.compile(
    r"(\b(?:united\s+states|u\.s\.a?\.?|us[\s\-]only|us\s+company|united\s+kingdom|uk[\s\-]only|england|london|"
    r"canada|germany|berlin|munich|france|paris|spain|madrid|portugal|lisbon|lisboa|ireland|dublin|"
    r"netherlands|amsterdam|india|bengaluru|bangalore|hyderabad|mumbai|delhi|pune|noida|gurgaon|"
    r"gurugram|chennai|kolkata|ahmedabad|jaipur|pakistan|nigeria|lagos|kenya|philippines|manila|"
    r"australia|sydney|melbourne|singapore|dubai|emea|apac|eu[\s\-]only|immediatejoiner|"
    r"immediate\s+joiner|lpa|ctc|in\s+usd|vaga\s+internacional|empresa\s+(?:americana|estrangeira|dos\s+eua)|"
    r"us\s+citizens?\s+only|authorized\s+to\s+work\s+in\s+the\s+(?:us|u\.s\.|uk|canada))\b|"
    r"\busd\b|\bd[oó]lar(?:es)?\b|us\$\s*\d|\beuros?\b|@[a-z0-9.\-]+\.in\b)",
    re.IGNORECASE,
)

# Experience requirement >= 3 years -> outside Estágio / Júnior scope
HIGH_EXPERIENCE_YEARS_PATTERN = re.compile(
    r"(\b(?:[3-9]|1[0-5])\s*\+\s*(?:anos?|years?)\b|"
    r"\b(?:m[ií]nimo\s+de|pelo\s+menos|mais\s+de|at\s+least|minimum\s+(?:of\s+)?)\s*(?:[3-9]|1[0-5])\s*(?:\+\s*)?(?:anos?|years?)\b|"
    r"\b(?:[3-9]|1[0-5])\s*(?:a|-|–)\s*(?:[4-9]|1[0-9])\s*(?:anos?|years?)\s*(?:de\s+experi[eê]ncia|of\s+experience)\b|"
    r"\b(?:[3-9]|1[0-5])\s*(?:anos?|years?)\s*(?:de\s+experi[eê]ncia|of\s+(?:software\s+|professional\s+|work\s+|proven\s+)?experience)\b)",
    re.IGNORECASE,
)

# Fluent / C1 / C2 English requirement -> outside candidate's Intermediate English level
FLUENT_ENGLISH_PATTERN = re.compile(
    r"(\bingl[eê]s\s*(?:n[ií]vel\s*)?[:\-]?\s*(?:fluente|avan[cç]ado|c1\+?|c2)\b|"
    r"\benglish\s*(?:level)?\s*[:\-]?\s*(?:c1\+?|c2|fluent|native)\b|"
    r"\bfluent\s+(?:in\s+)?(?:spoken\s+and\s+written\s+)?english\b|"
    r"\bstrong\s+communication\s+skills\s+in\s+both\s+spoken\s+and\s+written\s+english\b)",
    re.IGNORECASE,
)

# Exclusive affirmative PCD openings (NOT inclusive statements like "PcDs são sempre bem-vindas")
EXCLUSIVE_PCD_PATTERN = re.compile(
    r"(\b(?:vaga\s+afirmativa\s+(?:para\s+)?pcd|afirmativa\s+(?:para\s+)?pcd|"
    r"exclusiv[ao]\s+(?:para\s+)?(?:pcd|pessoas?\s+com\s+defici[eê]ncia)|"
    r"somente\s+(?:para\s+)?pcd)\b|\[[^\]]*\bpcd\b[^\]]*\])",
    re.IGNORECASE,
)

# Clearly non-tech job titles that occasionally mention "Excel" or "dados" in boilerplate
NON_TECH_TITLE_PATTERN = re.compile(
    r"\b(vendas|comercial|vendedor|seo|m[ií]dias?|social\s+media|economia\s+da\s+sa[uú]de|"
    r"contabilidade|cont[aá]bil|financeir[oa]|tesouraria|recursos\s+humanos|departamento\s+pessoal|"
    r"jur[ií]dic[oa]|direito|advogad[oa]|enfermagem|farm[aá]cia|nutri[cç][aã]o|psicologia|"
    r"fisioterapia|odontologia|log[ií]stica|telemarketing|recepcionista|auxiliar\s+administrativo|"
    r"secret[aá]ri[oa]|design\s+gr[aá]fico|publicidade|jornalismo|arquitetura\s+e\s+urbanismo)\b",
    re.IGNORECASE,
)

TECH_TITLE_OVERRIDE_PATTERN = re.compile(
    r"\b(desenvolvedor|developer|programador|software|back[\s\-]?end|full[\s\-]?stack|front[\s\-]?end|"
    r"dados|data|bi|business\s+intelligence|analytics|banco\s+de\s+dados|sql|python|node\.?js|java|c#|\.net|"
    r"ia|intelig[eê]ncia\s+artificial|machine\s+learning|ti|t\.i\.|tecnologia|sistemas|devops|cloud|qa|suporte\s+t[eé]cnico)\b",
    re.IGNORECASE,
)

# Distant Brazilian cities/states in URLs or live pages that cannot be attended Presencial/Híbrido from Cornélio Procópio/Londrina/Cambé
DISTANT_BR_CITY_URL_PATTERN = re.compile(
    r"(?:em[\-_]|\b)(rio[\s\-_](?:de[\s\-_])?janeiro|sao[\s\-_]paulo|curitiba|belo[\s\-_]horizonte|"
    r"porto[\s\-_]alegre|florianopolis|campinas|maringa|manaus|recife|salvador|fortaleza|"
    r"brasilia|goiania|sorocaba|joinville|blumenau|vitoria|guarulhos|osasco|barueri|niteroi)(?:[\-_]|\b)",
    re.IGNORECASE,
)

CLOSED_JOB_PAGE_SIGNALS = (
    "vaga encerrada",
    "inscrições encerradas",
    "inscrições fechadas",
    "esta vaga não está mais disponível",
    "esta vaga foi encerrada",
    "essa vaga expirou",
    "esta vaga expirou",
    "vaga expirou",
    "vaga expirada",
    "não está aceitando inscrições",
    "não aceita mais candidaturas",
    "vaga não encontrada",
    "oportunidade não encontrada",
    "vaga não existe",
    "página não encontrada",
    "não encontramos a página",
    "link que você acessou não é válido",
    "o link que você acessou não é válido",
    "link inválido",
    "esta oportunidade foi encerrada",
    "no longer accepting applications",
    "this job has expired",
    "this job is closed",
    "job is closed",
    "position is closed",
    "job not found",
    "page not found",
)

BRAZIL_SIGNAL_PATTERN = re.compile(
    r"(\b(?:brasil|brazil|brasileir[oa]|sao\s+paulo|rio\s+de\s+janeiro|belo\s+horizonte|curitiba|"
    r"porto\s+alegre|florianopolis|campinas|londrina|cornelio\s+procopio|maringa|parana|santa\s+catarina|"
    r"minas\s+gerais|bahia|pernambuco|ceara|goias|distrito\s+federal|brasilia|"
    r"estagio|estagiario|estagiaria|curriculo|vaga|vagas|bolsa[\s\-]auxilio|clt|pj|pretensao\s+salarial|"
    r"desenvolvedor|analista\s+de\s+dados|engenharia\s+de\s+dados|inteligencia\s+artificial|remoto|hibrido|"
    r"presencial|oportunidade|candidatar|inscreva|conhecimentos|requisitos|beneficios)\b|"
    r"\.com\.br\b|\.org\.br\b|\.edu\.br\b|gupy\.io|r\$\s*\d)",
    re.IGNORECASE,
)

TRACK_KEYWORDS: dict[str, list[tuple[str, int]]] = {
    "ai": [
        ("inteligencia artificial", 14),
        ("ia generativa", 14),
        ("llm", 12),
        ("gemini", 12),
        ("openai", 10),
        ("langchain", 10),
        ("rag", 10),
        ("machine learning", 10),
        ("visao computacional", 10),
        ("ocr", 10),
        ("agente", 8),
        ("agentes", 8),
        ("automacao", 7),
        ("python", 8),
        ("prompt", 7),
        ("nlp", 8),
    ],
    "backend": [
        ("back-end", 14),
        ("backend", 14),
        ("node.js", 12),
        ("nodejs", 12),
        ("node", 8),
        ("express", 10),
        ("typescript", 9),
        ("javascript", 8),
        ("python", 9),
        ("c#", 10),
        (".net", 10),
        ("api rest", 10),
        ("apis rest", 10),
        ("postgresql", 10),
        ("mysql", 9),
        ("sqlite", 7),
        ("mongodb", 7),
        ("docker", 9),
        ("sql", 8),
        ("git", 5),
    ],
    "data": [
        ("analista de dados", 16),
        ("analise de dados", 14),
        ("business intelligence", 14),
        ("power bi", 14),
        ("dados", 10),
        ("bi", 8),
        ("sql", 12),
        ("mysql", 10),
        ("postgresql", 10),
        ("excel", 9),
        ("vba", 9),
        ("etl", 9),
        ("relatorios", 8),
        ("dashboard", 9),
        ("python", 8),
        ("pandas", 8),
        ("analytics", 10),
    ],
    "fullstack": [
        ("full-stack", 14),
        ("fullstack", 14),
        ("full stack", 14),
        ("react", 10),
        ("react native", 9),
        ("typescript", 9),
        ("node.js", 9),
        ("javascript", 8),
        ("postgresql", 8),
        ("api", 6),
    ],
}


def _strip_accents(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def extract_recruiter_emails(text: str) -> list[str]:
    found: list[str] = []
    for match in EMAIL_RE.findall(text or ""):
        email = match.strip().lower().rstrip(".,;:")
        local, _, domain = email.partition("@")
        if not domain or domain in IGNORED_EMAIL_DOMAINS:
            continue
        if any(local.startswith(pref) for pref in IGNORED_EMAIL_PREFIXES):
            continue
        if email not in found:
            found.append(email)
    return found


NON_JOB_URL_FRAGMENTS = (
    "linkedin.com/in/",
    "linkedin.com/company/",
    "linkedin.com/feed/hashtag",
    "chat.whatsapp.com/",
    "whatsapp.com/channel/",
    "discord.gg/",
    "discord.com/invite/",
    "go.hotmart.com/",
    "pay.hotmart.com/",
    "hotmart.com/",
    "kiwify.com.br/",
    "eduzz.com/",
    "youtube.com/",
    "youtu.be/",
    "tiktok.com/",
    "twitch.tv/",
    "instagram.com/",
    "t.me/+",
    "iuricode.com/grupo",
)

PREFERRED_ATS_URL_HINTS = (
    "gupy.io",
    "greenhouse.io",
    "lever.co",
    "jobs.ashbyhq.com",
    "linkedin.com/jobs",
    "solides.com.br",
    "abler.com.br",
    "trilhadev.com.br",
    "vagas.com.br",
    "quickin.io",
    "inhire.app",
    "kenoby.com",
    "pandape.",
    "burh.com.br",
    "catho.com.br",
    "infojobs.com.br",
    "trabalhabrasil.com.br",
    "programathor.com.br",
    "geekhunter.com.br",
    "coodesh.com",
    "remotar.com.br",
    "workdayjobs.com",
    "carreiras.",
    "careers.",
    "/vaga/",
    "/vagas/",
    "/jobs/",
)


def extract_external_apply_urls(text: str, source_url: str = "") -> list[str]:
    urls: list[str] = []
    for raw in URL_RE.findall(text or ""):
        u = raw.rstrip(".,;:)*_")
        low = u.lower()
        if source_url and low == source_url.lower():
            continue
        if any(skip in low for skip in NON_JOB_URL_FRAGMENTS):
            continue
        if u not in urls:
            urls.append(u)

    def _url_rank(u: str) -> tuple[int, int]:
        parsed = urlparse(u)
        is_root = 1 if parsed.path.strip("/") == "" and not parsed.query else 0
        is_ats = 0 if any(h in u.lower() for h in PREFERRED_ATS_URL_HINTS) else 1
        # Prefer non-root deep job links first (e.g. coodesh.com/jobs/... over bare https://coodesh.com)
        return (is_root, is_ats)

    urls.sort(key=_url_rank)
    return urls


def extract_requested_subject(text: str) -> str:
    m = SUBJECT_RE.search(text or "")
    if not m:
        return ""
    val = m.group(1) or m.group(2) or ""
    return val.strip(" -:.,;\"'")


class JobMatcher:
    def __init__(self, settings: Settings, llm: LLMClient | None = None, db: Any | None = None) -> None:
        self.settings = settings
        self.llm = llm or LLMClient(settings)
        self.db = db
        self.qa_bank = settings.load_qa_bank()
        self.master_profile = settings.load_master_profile()

    def _get_learned_rules(self, rule_type: str) -> list[str]:
        if self.db is None:
            return []
        try:
            return [str(r["rule_value"]).strip() for r in self.db.list_learned_rules(rule_type)]
        except Exception:
            return []

    def check_live_page_disqualification(
        self,
        page_text: str,
        page_url: str,
        job_title: str = "",
    ) -> tuple[JobStatus | None, str]:
        """
        Re-validates eligibility on the ACTUAL loaded job webpage BEFORE clicking buttons or
        alerting the user for human action (catches Presencial/Híbrido in distant cities like RJ/SP,
        closed vacancies, PJ-only, exclusive PCD, and dynamically learned rejection rules).
        """
        low_text = (page_text or "").lower()
        norm_page = _strip_accents(f"{job_title}\n{page_url}\n{page_text[:6000]}").lower()

        if any(sig in low_text for sig in CLOSED_JOB_PAGE_SIGNALS):
            return JobStatus.REJECTED, "Vaga encerrada ou indisponível na página do portal."

        # Check learned skip_domain rules
        host = (urlparse(page_url).netloc or "").lower().removeprefix("www.")
        for skip_dom in self._get_learned_rules("skip_domain"):
            if skip_dom.lower() in host:
                return JobStatus.REJECTED, f"Domínio ignorado por regra aprendida ({skip_dom})."

        # Check live page <h1> title seniority (catches WhatsApp digests whose snippet hid "Sênior"/"Pleno"!)
        if job_title and SENIOR_PATTERN.search(job_title) and not (INTERN_PATTERN.search(job_title) or JUNIOR_PATTERN.search(job_title)):
            return (
                JobStatus.REJECTED,
                f"Página ao vivo revelou senioridade acima de Estágio/Júnior ({job_title}).",
            )

        # Check exclusive PCD on live page
        if not self.qa_bank.get("candidate_rules", {}).get("is_pcd", False):
            if EXCLUSIVE_PCD_PATTERN.search(f"{job_title}\n{page_text[:1200]}"):
                return JobStatus.REJECTED, "Página da vaga indica vaga afirmativa exclusiva para PCD."

        # Check years of experience >= 3 or C1/Fluent English or international US company on live page!
        # Inspect main job content (first 3200 chars, before "Other jobs you might like" recommendations!)
        main_content = page_text[:3200]
        exp_hit = HIGH_EXPERIENCE_YEARS_PATTERN.search(main_content)
        if exp_hit:
            return JobStatus.REJECTED, f"Página ao vivo exige experiência elevada ({exp_hit.group(0).strip()}) — fora do perfil Estágio/Júnior."

        eng_hit = FLUENT_ENGLISH_PATTERN.search(main_content)
        if eng_hit and self.qa_bank.get("candidate_rules", {}).get("max_english_level", "intermediario").lower() in ("basico", "intermediario"):
            return JobStatus.REJECTED, f"Página ao vivo exige inglês avançado/fluente ({eng_hit.group(0).strip()})."

        if self.qa_bank.get("candidate_rules", {}).get("only_brazil_jobs", True):
            if FOREIGN_LOCATION_PATTERN.search(_strip_accents(main_content[:1500]).lower()) and not re.search(r"\b(clt|r\$\s*\d)\b", main_content[:1500], re.IGNORECASE):
                return JobStatus.REJECTED, "Página ao vivo indica vaga internacional / empresa estrangeira em USD."

        # Check live page work mode (Hybrid / Presencial / Distant city without Remote) against allowed local region!
        # Inspect header/summary (first 1800 chars) so "Outras vagas similares" sidebar doesn't pollute mode!
        header_text = page_text[:1800]
        header_norm = _strip_accents(f"{job_title}\n{page_url}\n{header_text}").lower()
        live_mode = self._detect_work_mode(header_text)
        only_local_onsite = self.qa_bank.get("candidate_rules", {}).get("only_local_onsite", True)

        if live_mode == WorkMode.HYBRID and not self._is_within_hybrid_50km(header_norm):
            return (
                JobStatus.REJECTED,
                "Página ao vivo confirmou vaga Híbrida fora da região permitida (Cornélio Procópio ≤ 50 km, Londrina, Cambé).",
            )
        if live_mode == WorkMode.ONSITE and only_local_onsite and not self._is_within_hybrid_50km(header_norm):
            return (
                JobStatus.REJECTED,
                "Página ao vivo confirmou vaga Presencial fora da região permitida (Cornélio Procópio ≤ 50 km, Londrina, Cambé).",
            )
        # Even if the page doesn't write the word "Presencial" (e.g., BTG Pactual showing "São Paulo" + office),
        # reject if header lists a distant city without ANY remote/home-office signal!
        if live_mode != WorkMode.REMOTE and only_local_onsite and not self._is_within_hybrid_50km(header_norm):
            if not REMOTE_PATTERN.search(page_text[:4000]):
                city_hit = DISTANT_BR_CITY_URL_PATTERN.search(header_norm)
                if city_hit:
                    return (
                        JobStatus.REJECTED,
                        f"Página ao vivo indica vaga local em outra cidade ({city_hit.group(1).title()}) sem indicação de trabalho remoto.",
                    )

        # Check learned reject_location rules on live non-remote page
        if live_mode != WorkMode.REMOTE:
            for bad_loc in self._get_learned_rules("reject_location"):
                loc_norm = _strip_accents(bad_loc).lower()
                if loc_norm and re.search(rf"(?<![a-z0-9]){re.escape(loc_norm)}(?![a-z0-9])", header_norm):
                    if not self._is_within_hybrid_50km(header_norm):
                        return (
                            JobStatus.REJECTED,
                            f"Página ao vivo indica localização presencial/híbrida bloqueada ({bad_loc.title()}).",
                        )

        # Check PJ-only revealed only on the full page -> move safely to PJ_MANUAL_REVIEW!
        has_pj = bool(PJ_PATTERN.search(header_text))
        has_clt = bool(CLT_PATTERN.search(header_text))
        has_intern = bool(INTERN_PATTERN.search(header_text))
        if has_pj and not has_clt and not has_intern and not self.qa_bank.get("candidate_rules", {}).get("apply_pj_automatically", False):
            return JobStatus.PJ_MANUAL_REVIEW, "Página ao vivo confirmou contratação PJ — separada para sua análise manual."

        return None, ""

    def evaluate(self, job: JobPosting) -> tuple[MatchEvaluation, JobStatus]:
        full_text = f"{job.title}\n{job.company}\n{job.location}\n{job.description}"
        norm_text = _strip_accents(full_text).lower()
        title_norm = _strip_accents(job.title).lower()

        # 1. Extract recruiter email, external URL & requested email subject
        emails = extract_recruiter_emails(full_text)
        recruiter_email = job.recruiter_email or (emails[0] if emails else "")
        ext_urls = extract_external_apply_urls(job.description, job.url)
        apply_url = job.apply_url or (ext_urls[0] if ext_urls else job.url)
        requested_subject = job.requested_email_subject or extract_requested_subject(job.description)

        if recruiter_email and (ext_urls or (apply_url and "linkedin.com/posts" not in apply_url.lower())):
            channel = ApplyChannel.BOTH
        elif recruiter_email:
            channel = ApplyChannel.EMAIL
        elif apply_url:
            channel = ApplyChannel.EXTERNAL_LINK
        else:
            channel = ApplyChannel.UNKNOWN

        # 2. Seniority check — reject Pleno/Senior OR >= 3 years experience OR C1/Fluent English
        is_intern = bool(INTERN_PATTERN.search(full_text))
        is_junior = bool(JUNIOR_PATTERN.search(full_text))
        has_senior_title = bool(SENIOR_PATTERN.search(job.title))
        has_senior_only = bool(SENIOR_PATTERN.search(full_text)) and not (is_intern or is_junior)
        exp_years_hit = HIGH_EXPERIENCE_YEARS_PATTERN.search(full_text)
        fluent_eng_hit = (
            FLUENT_ENGLISH_PATTERN.search(full_text)
            if self.qa_bank.get("candidate_rules", {}).get("max_english_level", "intermediario").lower() in ("basico", "intermediario")
            else None
        )

        if has_senior_title or has_senior_only or exp_years_hit or fluent_eng_hit:
            if exp_years_hit:
                rej_reason = f"Vaga exige experiência elevada ({exp_years_hit.group(0).strip()}) — fora do perfil Estágio/Júnior."
            elif fluent_eng_hit:
                rej_reason = f"Vaga exige inglês avançado/fluente ({fluent_eng_hit.group(0).strip()}) — perfil com inglês intermediário."
            else:
                rej_reason = "Vaga exige senioridade acima de Estágio/Júnior (Pleno/Sênior/Liderança)."
            ev = MatchEvaluation(
                eligible=False,
                match_score=10,
                priority=5,
                track=self._pick_track(norm_text, job.track_hint)[0],
                contract_type=ContractType.UNKNOWN,
                work_mode=self._detect_work_mode(full_text),
                apply_channel=channel,
                recruiter_email=recruiter_email,
                apply_url=apply_url,
                requested_email_subject=requested_subject,
                reason=rej_reason,
            )
            return ev, JobStatus.REJECTED

        # 2.5 Strict Brazil-only guardrail (reject international / foreign postings!)
        if self.qa_bank.get("candidate_rules", {}).get("only_brazil_jobs", True):
            if not self._is_brazil_job(job, recruiter_email):
                ev = MatchEvaluation(
                    eligible=False,
                    match_score=10,
                    priority=5,
                    track=self._pick_track(norm_text, job.track_hint)[0],
                    contract_type=ContractType.UNKNOWN,
                    work_mode=self._detect_work_mode(full_text),
                    apply_channel=channel,
                    recruiter_email=recruiter_email,
                    apply_url=apply_url,
                    requested_email_subject=requested_subject,
                    reason="Vaga internacional / fora do Brasil (filtro configurado apenas para vagas no Brasil).",
                )
                return ev, JobStatus.REJECTED

        # 2.6 Reject exclusive affirmative PCD openings when candidate is not PCD
        if not self.qa_bank.get("candidate_rules", {}).get("is_pcd", False) and EXCLUSIVE_PCD_PATTERN.search(f"{job.title}\n{job.description[:400]}"):
            ev = MatchEvaluation(
                eligible=False,
                match_score=10,
                priority=5,
                track=self._pick_track(norm_text, job.track_hint)[0],
                contract_type=ContractType.UNKNOWN,
                work_mode=self._detect_work_mode(full_text),
                apply_channel=channel,
                recruiter_email=recruiter_email,
                apply_url=apply_url,
                requested_email_subject=requested_subject,
                reason="Vaga afirmativa exclusiva para PCD (perfil configurado como não-PCD).",
            )
            return ev, JobStatus.REJECTED

        # 2.7 Reject clearly non-tech job titles (e.g., Vendas, SEO, Economia da Saúde) unless tech-oriented
        if NON_TECH_TITLE_PATTERN.search(job.title) and not TECH_TITLE_OVERRIDE_PATTERN.search(job.title):
            ev = MatchEvaluation(
                eligible=False,
                match_score=15,
                priority=5,
                track=self._pick_track(norm_text, job.track_hint)[0],
                contract_type=ContractType.UNKNOWN,
                work_mode=self._detect_work_mode(full_text),
                apply_channel=channel,
                recruiter_email=recruiter_email,
                apply_url=apply_url,
                requested_email_subject=requested_subject,
                reason="Área fora do perfil de TI/Dados/IA (título administrativo/comercial/marketing).",
            )
            return ev, JobStatus.REJECTED

        # 2.8 Check dynamically learned rules from SQLite `learned_rules` (skip_domain / reject_keyword)
        url_host = (urlparse(apply_url or job.url).netloc or "").lower().removeprefix("www.")
        for skip_dom in self._get_learned_rules("skip_domain"):
            if skip_dom.lower() in url_host:
                ev = MatchEvaluation(
                    eligible=False,
                    match_score=10,
                    priority=5,
                    track=self._pick_track(norm_text, job.track_hint)[0],
                    contract_type=ContractType.UNKNOWN,
                    work_mode=self._detect_work_mode(full_text),
                    apply_channel=channel,
                    recruiter_email=recruiter_email,
                    apply_url=apply_url,
                    requested_email_subject=requested_subject,
                    reason=f"Domínio ignorado por regra aprendida no seu feedback ({skip_dom}).",
                )
                return ev, JobStatus.REJECTED

        for bad_kw in self._get_learned_rules("reject_keyword"):
            kw_norm = _strip_accents(bad_kw).lower()
            if kw_norm and kw_norm in title_norm:
                ev = MatchEvaluation(
                    eligible=False,
                    match_score=12,
                    priority=5,
                    track=self._pick_track(norm_text, job.track_hint)[0],
                    contract_type=ContractType.UNKNOWN,
                    work_mode=self._detect_work_mode(full_text),
                    apply_channel=channel,
                    recruiter_email=recruiter_email,
                    apply_url=apply_url,
                    requested_email_subject=requested_subject,
                    reason=f"Palavra-chave bloqueada no título por regra aprendida ({bad_kw}).",
                )
                return ev, JobStatus.REJECTED

        # 3. Contract type, work mode & strict 50 km Hybrid + Local Presencial guardrail!
        has_pj = bool(PJ_PATTERN.search(full_text))
        has_clt = bool(CLT_PATTERN.search(full_text))
        work_mode = self._detect_work_mode(full_text)
        only_local_onsite = self.qa_bank.get("candidate_rules", {}).get("only_local_onsite", True)
        url_and_text_norm = _strip_accents(f"{full_text}\n{apply_url}\n{job.url}").lower()

        if work_mode == WorkMode.HYBRID and not self._is_within_hybrid_50km(url_and_text_norm):
            allowed_cities = ", ".join(self._hybrid_allowed_cities()[:4])
            ev = MatchEvaluation(
                eligible=False,
                match_score=15,
                priority=5,
                track=self._pick_track(norm_text, job.track_hint)[0],
                contract_type=ContractType.INTERNSHIP if is_intern else ContractType.UNKNOWN,
                work_mode=work_mode,
                apply_channel=channel,
                recruiter_email=recruiter_email,
                apply_url=apply_url,
                requested_email_subject=requested_subject,
                reason=f"Vaga Híbrida fora da região permitida (raio 50 km / {allowed_cities}).",
            )
            return ev, JobStatus.REJECTED

        if work_mode == WorkMode.ONSITE and only_local_onsite and not self._is_within_hybrid_50km(url_and_text_norm):
            allowed_cities = ", ".join(self._hybrid_allowed_cities()[:4])
            ev = MatchEvaluation(
                eligible=False,
                match_score=15,
                priority=5,
                track=self._pick_track(norm_text, job.track_hint)[0],
                contract_type=ContractType.INTERNSHIP if is_intern else ContractType.UNKNOWN,
                work_mode=work_mode,
                apply_channel=channel,
                recruiter_email=recruiter_email,
                apply_url=apply_url,
                requested_email_subject=requested_subject,
                reason=f"Vaga Presencial fora da região permitida (raio 50 km / {allowed_cities}).",
            )
            return ev, JobStatus.REJECTED

        # If work mode wasn't explicitly stated as Remote, check distant city in title/location/URL slug or learned reject_location
        if work_mode != WorkMode.REMOTE and only_local_onsite and not self._is_within_hybrid_50km(url_and_text_norm):
            distant_hit = DISTANT_BR_CITY_URL_PATTERN.search(
                _strip_accents(f"{job.title}\n{job.location}\n{apply_url}\n{job.url}").lower()
            )
            if distant_hit:
                ev = MatchEvaluation(
                    eligible=False,
                    match_score=15,
                    priority=5,
                    track=self._pick_track(norm_text, job.track_hint)[0],
                    contract_type=ContractType.INTERNSHIP if is_intern else ContractType.UNKNOWN,
                    work_mode=WorkMode.ONSITE,
                    apply_channel=channel,
                    recruiter_email=recruiter_email,
                    apply_url=apply_url,
                    requested_email_subject=requested_subject,
                    reason=f"Vaga local em outra cidade ({distant_hit.group(1).title()}) sem indicação de trabalho remoto.",
                )
                return ev, JobStatus.REJECTED
            for bad_loc in self._get_learned_rules("reject_location"):
                loc_norm = _strip_accents(bad_loc).lower()
                if loc_norm and re.search(rf"(?<![a-z0-9]){re.escape(loc_norm)}(?![a-z0-9])", url_and_text_norm):
                    ev = MatchEvaluation(
                        eligible=False,
                        match_score=15,
                        priority=5,
                        track=self._pick_track(norm_text, job.track_hint)[0],
                        contract_type=ContractType.INTERNSHIP if is_intern else ContractType.UNKNOWN,
                        work_mode=work_mode,
                        apply_channel=channel,
                        recruiter_email=recruiter_email,
                        apply_url=apply_url,
                        requested_email_subject=requested_subject,
                        reason=f"Localização presencial/híbrida bloqueada por regra aprendida ({bad_loc.title()}).",
                    )
                    return ev, JobStatus.REJECTED

        salary_cfg = self.qa_bank.get("salary_expectations", {})
        is_pj_only = False
        requires_manual_pj_review = False

        if is_intern:
            contract = ContractType.INTERNSHIP
            priority = 1
            expected_salary = (
                int(salary_cfg.get("estagio_remoto_brl", 1000))
                if work_mode == WorkMode.REMOTE
                else int(salary_cfg.get("estagio_presencial_hibrido_brl", 1200))
            )
        elif has_pj and not has_clt:
            contract = ContractType.PJ
            priority = 2
            is_pj_only = True
            requires_manual_pj_review = True
            expected_salary = int(salary_cfg.get("junior_clt_brl", 2000))
        elif has_clt or is_junior:
            contract = ContractType.JUNIOR_CLT
            priority = 2
            expected_salary = int(salary_cfg.get("junior_clt_brl", 2000))
        else:
            contract = ContractType.UNKNOWN
            priority = 3
            expected_salary = int(salary_cfg.get("junior_clt_brl", 2000))

        # 4. Track & keyword scoring
        best_track, score, matched_kw = self._pick_track(norm_text, job.track_hint)
        # Boost for internship & junior alignment
        if is_intern:
            score = min(100, score + 18)
        elif is_junior:
            score = min(100, score + 12)
        if work_mode == WorkMode.REMOTE:
            score = min(100, score + 6)
        if self._is_within_hybrid_50km(norm_text):
            score = min(100, score + 10)
        if any(k in title_norm for k in ("backend", "back-end", "dados", "data", "ia", "inteligencia artificial", "python", "node", "sql", "estagio")):
            score = min(100, score + 8)

        reason = (
            f"Trilha {best_track.upper()} ({contract.value}, {work_mode.value}); "
            f"palavras-chave compatíveis: {', '.join(matched_kw[:6]) or 'perfil geral TI'}."
        )

        # 5. Optional LLM refinement (only on promising matches >= 52; never overrides PJ or 50km Hybrid guardrails)
        if self.llm.is_available and score >= 52:
            llm_ref = self._refine_with_llm(job, best_track, contract.value, score)
            if llm_ref:
                if isinstance(llm_ref.get("match_score"), int):
                    score = max(0, min(100, llm_ref["match_score"]))
                if llm_ref.get("track") in ("backend", "data", "ai", "fullstack"):
                    best_track = llm_ref["track"]
                if llm_ref.get("recruiter_email") and not recruiter_email:
                    recruiter_email = str(llm_ref["recruiter_email"]).strip().lower()
                    channel = ApplyChannel.BOTH if ext_urls else ApplyChannel.EMAIL
                if llm_ref.get("requested_email_subject") and not requested_subject:
                    requested_subject = str(llm_ref["requested_email_subject"]).strip()
                if llm_ref.get("is_pj_only") is True and contract != ContractType.INTERNSHIP:
                    is_pj_only = True
                    requires_manual_pj_review = True
                    contract = ContractType.PJ
                if llm_ref.get("reason"):
                    reason = str(llm_ref["reason"]).strip()

        eligible = score >= self.settings.min_match_score

        ev = MatchEvaluation(
            eligible=eligible,
            is_pj_only=is_pj_only,
            requires_manual_pj_review=requires_manual_pj_review,
            match_score=score,
            priority=priority,
            track=best_track,  # type: ignore[arg-type]
            contract_type=contract,
            work_mode=work_mode,
            expected_salary_brl=expected_salary,
            apply_channel=channel,
            recruiter_email=recruiter_email,
            apply_url=apply_url,
            requested_email_subject=requested_subject,
            matched_keywords=matched_kw,
            reason=reason,
        )

        if not eligible:
            return ev, JobStatus.REJECTED

        # HARD SAFETY RULE: PJ jobs NEVER auto-apply — routed to manual review!
        if requires_manual_pj_review and not self.qa_bank.get("candidate_rules", {}).get("apply_pj_automatically", False):
            return ev, JobStatus.PJ_MANUAL_REVIEW

        return ev, JobStatus.READY_TO_APPLY

    def _is_brazil_job(self, job: JobPosting, recruiter_email: str = "") -> bool:
        """
        Accepts only Brazilian job postings; rejects international/foreign postings.
        IMPORTANT: inspects ONLY the job's real content (NOT synthetic default collector locations like 'Brasil / Remoto').
        """
        raw_loc = (job.location or "").strip()
        synthetic_locs = {"brasil / remoto", "brasil / conforme mensagem", "brasil / conforme anúncio", "brasil"}
        effective_loc = "" if raw_loc.lower() in synthetic_locs else raw_loc
        real_text = f"{job.title}\n{job.company}\n{effective_loc}\n{job.description}\n{job.url}\n{recruiter_email}"
        norm_real = _strip_accents(real_text).lower()

        brazil_native_sources = (
            "gupy_search",
            "github:backend-br/",
            "github:dados-br/",
            "github:frontendbr/",
            "github:react-brasil/",
            "jooble_br",
            "adzuna_br",
            "whatsapp:",
        )
        is_br_source = any(job.source.startswith(pref) for pref in brazil_native_sources)

        has_foreign = bool(FOREIGN_LOCATION_PATTERN.search(norm_real))
        has_brazil = bool(BRAZIL_SIGNAL_PATTERN.search(norm_real))
        explicit_brazil_name = bool(re.search(r"(\b(?:brasil|brazil|clt)\b|\.com\.br\b|gupy\.io|r\$\s*\d)", norm_real))

        if has_foreign and not explicit_brazil_name:
            return False
        if is_br_source:
            return True
        # For LinkedIn posts / Gmail alerts / generic sources: require clear Portuguese / Brazil signals!
        return has_brazil

    def _hybrid_allowed_cities(self) -> list[str]:
        return list(
            self.qa_bank.get("candidate_rules", {}).get(
                "hybrid_allowed_cities_50km",
                [],
            )
        )

    def _is_within_hybrid_50km(self, norm_text: str) -> bool:
        allowed = self._hybrid_allowed_cities()
        if not allowed:
            return True
        for city in allowed:
            c_norm = _strip_accents(city).lower()
            if c_norm and re.search(rf"(?<![a-z0-9]){re.escape(c_norm)}(?![a-z0-9])", norm_text):
                return True
        return False

    def _detect_work_mode(self, text: str) -> WorkMode:
        # Remove UI filter-bar artifacts where all 3 modes sit together (e.g., LinkedIn "Presencial Híbrido Remoto")
        cleaned = re.sub(
            r"(?:presencial|h[ií]brid[oa]|remot[oa])[\s,/|•·\-]{1,6}(?:presencial|h[ií]brid[oa]|remot[oa])[\s,/|•·\-]{1,6}(?:presencial|h[ií]brid[oa]|remot[oa])",
            " ",
            text or "",
            flags=re.IGNORECASE,
        )
        # 1. Explicit labeled field wins (e.g., "Tipo de vaga: Presencial", "Modelo de trabalho: Remoto", "Londrina (Presencial)")
        explicit_m = re.search(
            r"(?:tipo\s+de\s+vaga|modelo(?:\s+de\s+trabalho)?|modalidade)\s*[:\-]\s*(presencial|on[\s\-]?site|h[ií]brid[oa]|hybrid|remot[oa]|remote|home\s*office)\b"
            r"|\(\s*(presencial|h[ií]brid[oa]|remot[oa]|remote|hybrid|on[\s\-]?site)\s*\)",
            cleaned[:3000],
            flags=re.IGNORECASE,
        )
        if explicit_m:
            val = (explicit_m.group(1) or explicit_m.group(2) or "").lower()
            if HYBRID_PATTERN.search(val):
                return WorkMode.HYBRID
            if REMOTE_PATTERN.search(val):
                return WorkMode.REMOTE
            if ONSITE_PATTERN.search(val):
                return WorkMode.ONSITE

        # 2. Check job header (first 500 chars) BEFORE company boilerplate / sidebar footer!
        for chunk in (cleaned[:500], cleaned):
            # Check Hybrid BEFORE Remote so "híbrido (parte remoto)" is classified strictly as Hybrid!
            if HYBRID_PATTERN.search(chunk):
                return WorkMode.HYBRID
            if REMOTE_PATTERN.search(chunk):
                return WorkMode.REMOTE
            if ONSITE_PATTERN.search(chunk):
                return WorkMode.ONSITE
        return WorkMode.UNKNOWN

    def _pick_track(self, norm_text: str, hint: str) -> tuple[str, int, list[str]]:
        scores: dict[str, int] = {}
        matched_by_track: dict[str, list[str]] = {}
        for track, kw_list in TRACK_KEYWORDS.items():
            total = 25  # baseline for tech postings
            hits: list[str] = []
            for kw, weight in kw_list:
                if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", norm_text):
                    total += weight
                    hits.append(kw)
            scores[track] = min(95, total)
            matched_by_track[track] = hits

        # Tie-breaker favors Renan's hint or priority order ai > backend > data > fullstack
        priority_order = ["ai", "backend", "data", "fullstack"]
        best = max(
            priority_order,
            key=lambda t: (scores[t], 1 if t == hint else 0, -priority_order.index(t)),
        )
        return best, scores[best], matched_by_track[best]

    def _refine_with_llm(self, job: JobPosting, track: str, contract: str, base_score: int) -> dict[str, Any] | None:
        personal = self.master_profile.get("personal") or {}
        cand_name = personal.get("full_name", "o candidato")
        cand_loc = personal.get("location", "Brasil")
        tracks_cfg = self.master_profile.get("tracks") or {}
        track_summary = (tracks_cfg.get(track) or next(iter(tracks_cfg.values()), {})).get("summary", "")
        rules = self.qa_bank.get("candidate_rules") or {}
        allowed_hybrid = ", ".join(self._hybrid_allowed_cities()[:8]) or cand_loc
        only_br_rule = (
            "APENAS vagas para o Brasil (reprovar com score < 20 qualquer vaga internacional / fora do Brasil); "
            if rules.get("only_brazil_jobs", True)
            else ""
        )
        pj_rule = (
            "marcar is_pj_only=true se a vaga for PJ sem CLT; "
            if not rules.get("apply_pj_automatically", False)
            else ""
        )
        sys_prompt = (
            f"Você é um especialista em recrutamento avaliando aderência de vagas para {cand_name} ({cand_loc}). "
            f"Resumo do candidato: {' '.join(str(track_summary).split())[:420]}. "
            f"Regras rígidas: {only_br_rule}{pj_rule}"
            f"priorizar Estágio e Júnior compatíveis com o perfil; "
            f"reprovar (score < 30) qualquer vaga Híbrida fora das cidades permitidas ({allowed_hybrid})."
        )
        user_prompt = (
            f"Título: {job.title}\nEmpresa: {job.company}\nLocal: {job.location}\n"
            f"Fonte: {job.source}\nDescrição:\n{job.description[:2500]}\n\n"
            f"Triagem inicial: trilha={track}, contrato={contract}, score={base_score}.\n"
            "Responda JSON com as chaves: match_score (0-100), track (backend|data|ai|fullstack), "
            "is_pj_only (bool), recruiter_email (string ou ''), requested_email_subject (string ou ''), reason (1 frase em PT-BR)."
        )
        return self.llm.complete_json(sys_prompt, user_prompt)

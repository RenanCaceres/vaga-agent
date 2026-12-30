from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any

from .config import Settings
from .database import Database
from .llm_client import LLMClient
from .models import ContractType, JobStatus, WorkMode

QUESTION_TAG_RE = re.compile(r"#Q(\d+)", re.IGNORECASE)


def clean_question_label(text: str) -> str:
    """Strips Gupy/SPA DOM noise (`undefined`, `Campo obrigatório`, `Máx. N caracteres`, NBSP)."""
    cleaned = (text or "").replace("\xa0", " ")
    cleaned = re.sub(r"\bcampo\s+obrigat[oó]rio\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bm[aá]x\.?\s*\d+\s*caracteres?\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*\bundefined\b\s*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def normalize_question(text: str) -> str:
    stripped = clean_question_label(text)
    # Strip leading question numbering (e.g., "4. Qual é o seu nível..." -> "Qual é o seu nível...")
    # so the exact same question from two companies (numbered 2. vs 4.) shares ONE learned answer!
    stripped = re.sub(r"^\s*\d+\s*[\.\)\-–—]\s*", "", stripped)
    clean = "".join(c for c in unicodedata.normalize("NFKD", stripped) if not unicodedata.combining(c))
    clean = re.sub(r"[^a-z0-9\s]", " ", clean.lower())
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def _norm_option(text: str) -> str:
    clean = "".join(c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c))
    clean = re.sub(r"[^a-z0-9\s]", " ", clean.lower())
    return re.sub(r"\s+", " ", clean).strip()


def _score_option(ans_norm: str, opt_norm: str) -> float:
    if not ans_norm or not opt_norm:
        return 0.0
    if opt_norm == ans_norm:
        return 1.0
    # Whole-word match right at the beginning of the answer (e.g., "Sim, possuo CNH" -> "Sim")
    if re.match(rf"^{re.escape(opt_norm)}(?:\b|$)", ans_norm):
        return 0.97 + min(0.02, len(opt_norm) / 200.0)
    # Whole-word match anywhere in the answer (e.g., "Inglês Intermediário (...)" -> "Intermediário")
    if re.search(rf"(?<![a-z0-9]){re.escape(opt_norm)}(?![a-z0-9])", ans_norm):
        return 0.91 + min(0.05, len(opt_norm) / 100.0)
    # Whole-word match of a short answer inside a longer option label (e.g., "Intermediário" -> "Nível Intermediário")
    if len(ans_norm) >= 2 and re.search(rf"(?<![a-z0-9]){re.escape(ans_norm)}(?![a-z0-9])", opt_norm):
        return 0.89 + min(0.04, len(ans_norm) / 100.0)
    if (len(opt_norm) >= 4 and opt_norm in ans_norm) or (len(ans_norm) >= 4 and ans_norm in opt_norm):
        return 0.82
    return SequenceMatcher(None, ans_norm, opt_norm).ratio()


def match_options_from_answer(
    answer: str,
    options: list[str],
    allow_multiple: bool = False,
    min_score: float = 0.60,
) -> list[int]:
    """
    Matches a candidate's text answer against a list of option labels, returning matched 0-based indices.
    Supports both single-choice controls (select/radio/combobox) and multi-choice checkbox groups
    (e.g., "Backend, Dados" checks both Backend and Dados without accidentally double-checking Sim/Não).
    """
    if not answer or not options:
        return []
    norm_opts = [_norm_option(o) for o in options]
    ans_norm = _norm_option(answer)
    if not ans_norm:
        return []

    if allow_multiple and re.search(r"[,;\n/]", answer):
        parts = [p.strip() for p in re.split(r"[,;\n/]+", answer) if p.strip()]
        if len(parts) >= 2 and all(len(p) <= 45 for p in parts):
            picked: list[int] = []
            for part in parts:
                p_norm = _norm_option(part)
                best_i = -1
                best_s = 0.0
                for i, on in enumerate(norm_opts):
                    s = _score_option(p_norm, on)
                    if s > best_s:
                        best_s = s
                        best_i = i
                if best_i >= 0 and best_s >= 0.85 and best_i not in picked:
                    picked.append(best_i)
            picked_norms = {norm_opts[i] for i in picked}
            # Never check contradictory Sim + Não together
            if len(picked) >= 2 and not ({"sim", "nao"} <= picked_norms):
                return picked

    best_idx = -1
    best_score = 0.0
    for i, on in enumerate(norm_opts):
        score = _score_option(ans_norm, on)
        if score > best_score:
            best_score = score
            best_idx = i
    if best_idx >= 0 and best_score >= min_score:
        return [best_idx]
    return []


def extract_clean_email_reply(raw_body: str) -> str:
    """Strips quoted history ('On ... wrote:', 'Em ... escreveu:', lines starting with '>', signatures)."""
    lines: list[str] = []
    for line in (raw_body or "").splitlines():
        stripped = line.strip()
        if stripped.startswith(">"):
            break
        if re.match(r"^(em\s+.+escreveu:|on\s+.+wrote:|de:|from:|enviado em:|sent:|-----original message-----)", stripped, re.IGNORECASE):
            break
        if stripped in ("--", "-- ", "___"):
            break
        lines.append(line.rstrip())
    return "\n".join(lines).strip()


def extract_question_id(subject: str, body: str = "") -> int | None:
    for text in (subject, body):
        m = QUESTION_TAG_RE.search(text or "")
        if m:
            return int(m.group(1))
    return None


# Third-party / referral / conditional-negative follow-up fields where the candidate's own
# personal data (name/email/phone) MUST NEVER be filled!
THIRD_PARTY_OR_CONDITIONAL_PATTERNS = (
    "te indicou",
    "quem indicou",
    "quem te indicou",
    "pessoa que indicou",
    "pessoa que te indicou",
    "email corporativo",
    "e mail corporativo",
    "do indicador",
    "da indicacao",
    "grau de relacao",
    "nome do parente",
    "nome do familiar",
    "qual parentesco",
    "qual o parentesco",
    "do colaborador",
    "da pessoa que",
    "nome da mae",
    "nome do pai",
    "contato de emergencia",
    "nome do gestor",
    "email do gestor",
    "qual deficiencia",
    "qual a deficiencia",
    "tipo de deficiencia",
    "numero do cid",
    "codigo cid",
    "laudo medico",
    "ex colaborador",
    "ex funcionario",
)


def is_third_party_or_conditional_followup(norm_question: str) -> bool:
    """
    Returns True when a form field asks for someone else's data (referrer/relative/manager/emergency contact)
    or is a conditional 'Se sim, ...' follow-up to a 'Não' question — MUST stay blank!
    """
    q = (norm_question or "").strip()
    if not q:
        return False
    if any(p in q for p in THIRD_PARTY_OR_CONDITIONAL_PATTERNS):
        return True
    # Conditional follow-up starting with "Se sim" / "Caso sim" / "Caso positivo" / "If yes"
    if re.match(r"^(?:se\s+sim|caso\s+sim|caso\s+positivo|em\s+caso\s+positivo|if\s+yes)\b", q):
        # Allow positive facts explicitly owned by candidate (like certifications)
        if not any(pos in q for pos in ("certificac", "curso", "idioma", "ingles", "habilitac", "cnh")):
            return True
    return False


class QAManager:
    """
    Human-in-the-Loop Q&A Engine:
    1. Checks learned answers persisted in SQLite (answers previously emailed by Renan).
    2. Applies dynamic rules (e.g., exact salary by Estágio Remoto / Presencial / Júnior CLT).
    3. Matches static FAQ in config/qa_bank.yaml.
    4. If still unknown -> records pending_question, pauses job, emails Renan, and resumes once replied!
    """

    def __init__(self, settings: Settings, db: Database, llm: LLMClient | None = None) -> None:
        self.settings = settings
        self.db = db
        self.llm = llm or LLMClient(settings)
        self.qa_bank = settings.load_qa_bank()
        self.master_profile = settings.load_master_profile()

    def lookup_answer(
        self,
        question_text: str,
        contract_type: ContractType = ContractType.UNKNOWN,
        work_mode: WorkMode = WorkMode.UNKNOWN,
        options: list[str] | None = None,
    ) -> str | None:
        norm = normalize_question(question_text)
        if not norm:
            return None

        # 0. SAFETY GUARD: NEVER fill candidate's own email/name/phone into a referral, relative,
        # manager, emergency-contact, or conditional "Se sim, informe..." follow-up field!
        if is_third_party_or_conditional_followup(norm):
            return None

        # 1. Exact or high-similarity match against previously learned answers in SQLite
        # (also normalizes legacy stored keys that had leading question numbers or trailing 'undefined')
        direct = self.db.get_learned_answer(norm)
        if direct:
            return direct
        for row in self.db.list_learned_answers():
            stored_key = str(row["normalized_key"] or "")
            canonical_key = normalize_question(str(row.get("question_example") or stored_key))
            if norm == canonical_key or norm == stored_key:
                return str(row["answer"])
            ratio = max(
                SequenceMatcher(None, norm, canonical_key).ratio() if canonical_key else 0.0,
                SequenceMatcher(None, norm, stored_key).ratio() if stored_key else 0.0,
            )
            if ratio >= 0.84:
                return str(row["answer"])

        # 1.5 Split name fields (Greenhouse, Workday, Lever, Ashby: Primeiro Nome / Sobrenome / Nome de preferência)
        personal_cfg = self.master_profile.get("personal", {}) if isinstance(self.master_profile, dict) else {}
        full_name_val = str(personal_cfg.get("full_name") or "").strip()
        if full_name_val:
            parts = full_name_val.split()
            first_n = parts[0]
            last_n = " ".join(parts[1:]) if len(parts) > 1 else ""
            if any(k in norm for k in ("nome de preferencia", "preferred name", "nome social", "apelido")):
                return None  # Leave optional preferred/social name blank unless explicitly required/learned
            if any(k in norm for k in ("sobrenome", "last name", "surname", "family name", "ultimo nome")) and last_n:
                return last_n
            if any(k in norm for k in ("primeiro nome", "first name", "given name")):
                return first_n

        # 2. Context-aware salary expectation rule
        if any(k in norm for k in ("pretensao salarial", "expectativa salarial", "bolsa auxilio", "bolsa-auxilio", "valor da bolsa", "salary")):
            salary_cfg = self.qa_bank.get("salary_expectations", {})
            if contract_type == ContractType.INTERNSHIP or "estagio" in norm or "bolsa" in norm:
                if work_mode == WorkMode.REMOTE or "remoto" in norm:
                    val = int(salary_cfg.get("estagio_remoto_brl", 1000))
                    return f"R$ {val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
                if work_mode in (WorkMode.HYBRID, WorkMode.ONSITE) or any(w in norm for w in ("presencial", "hibrido")):
                    val = int(salary_cfg.get("estagio_presencial_hibrido_brl", 1200))
                    return f"R$ {val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
                return "R$ 1.000,00 (remoto) ou R$ 1.200,00 (presencial/híbrido)"
            val = int(salary_cfg.get("junior_clt_brl", 2000))
            return f"R$ {val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

        # 3. Match against config/qa_bank.yaml patterns using WHOLE-WORD boundaries
        # (prevents substring collisions like "curso" matching "recurso", "git" matching "digite", "uf" matching "suficiente"!)
        best_answer: str | None = None
        best_score = 0.0
        for item in self.qa_bank.get("faq", []):
            for pat in item.get("patterns", []):
                p_norm = normalize_question(pat)
                if not p_norm:
                    continue
                if p_norm == norm:
                    score = 1.0
                elif re.search(rf"(?<![a-z0-9]){re.escape(p_norm)}(?![a-z0-9])", norm):
                    word_bonus = 0.06 if " " in p_norm else 0.0
                    score = 0.80 + word_bonus + min(0.13, len(p_norm) / 100.0)
                elif len(norm) >= 5 and re.search(rf"(?<![a-z0-9]){re.escape(norm)}(?![a-z0-9])", p_norm):
                    score = 0.84
                else:
                    score = SequenceMatcher(None, norm, p_norm).ratio()
                if score > best_score:
                    best_score = score
                    best_answer = str(item["answer"]).strip()

        if best_score >= 0.78 and best_answer:
            return best_answer

        # 4. Optional LLM mapping strictly restricted to known facts in qa_bank.yaml + master_profile.yaml
        if self.llm.is_available:
            return self._llm_map_known_only(question_text, options=options)

        return None

    def register_unknown_question(
        self,
        job_id: int,
        question_text: str,
        field_selector: str = "",
        options: list[str] | None = None,
    ) -> int:
        norm = normalize_question(question_text)
        qid = self.db.create_pending_question(job_id, question_text.strip(), norm, field_selector, options=options)
        self.db.update_job_status(
            job_id,
            JobStatus.WAITING_QA,
            notes=f"Pausada aguardando resposta no Telegram/e-mail (#Q{qid}: {question_text[:80]})",
        )
        return qid

    def apply_direct_answer(self, question_id: int, answer_text: str) -> dict[str, Any] | None:
        """Applies a direct answer (e.g., replied via Telegram), saves to qa_learned, and unlocks paused jobs."""
        clean_answer = (answer_text or "").strip()
        if not clean_answer:
            return None
        pq = self.db.answer_pending_question(question_id, clean_answer)
        if not pq:
            return None
        return {
            "question_id": question_id,
            "job_id": pq.job_id,
            "question_text": pq.question_text,
            "answer": clean_answer,
        }

    def apply_user_reply(self, subject: str, raw_body: str) -> dict[str, Any] | None:
        qid = extract_question_id(subject, raw_body)
        if qid is None:
            return None
        clean_answer = extract_clean_email_reply(raw_body)
        if not clean_answer:
            return None
        return self.apply_direct_answer(qid, clean_answer)

    def _llm_map_known_only(self, question_text: str, options: list[str] | None = None) -> str | None:
        known_lines = [f"- {item['key']}: {item['answer']}" for item in self.qa_bank.get("faq", [])]

        # Extract ALL real technical skills from master_profile.yaml (supports both list-of-categories and dict schemas!)
        skills = self.master_profile.get("skills", [])
        all_sk: list[str] = []
        if isinstance(skills, list):
            for group in skills:
                if isinstance(group, dict):
                    for sk_item in group.get("items", []):
                        if isinstance(sk_item, dict) and sk_item.get("name"):
                            all_sk.append(str(sk_item["name"]).strip())
                        elif isinstance(sk_item, str):
                            all_sk.append(sk_item.strip())
                elif isinstance(group, str):
                    all_sk.append(group.strip())
        elif isinstance(skills, dict):
            for vals in skills.values():
                if isinstance(vals, list):
                    all_sk.extend(str(v).strip() for v in vals if str(v).strip())
        if all_sk:
            known_lines.append(f"- habilidades_tecnicas_reais: {', '.join(all_sk[:45])}")

        certs = self.master_profile.get("certifications", [])
        cert_names = [str(c.get("name") if isinstance(c, dict) else c).strip() for c in certs if c]
        if cert_names:
            known_lines.append(f"- certificacoes_e_cursos: {'; '.join(cert_names[:15])}")

        langs = self.master_profile.get("languages", [])
        if isinstance(langs, list) and langs:
            known_lines.append(f"- idiomas: {'; '.join(str(x).strip() for x in langs)}")

        exps = self.master_profile.get("experiences", [])
        if isinstance(exps, list) and exps:
            exp_bits = [
                f"{e.get('role', '')} na {e.get('organization', '')} ({e.get('period', '')})"
                for e in exps[:5]
                if isinstance(e, dict)
            ]
            if exp_bits:
                known_lines.append(f"- experiencias: {'; '.join(exp_bits)}")

        projs = self.master_profile.get("projects", [])
        if isinstance(projs, list) and projs:
            proj_bits = [
                f"{p.get('name', '')} [{p.get('stack', '')}]"
                for p in projs[:6]
                if isinstance(p, dict)
            ]
            if proj_bits:
                known_lines.append(f"- projetos_praticos: {'; '.join(proj_bits)}")

        for row in self.db.list_learned_answers()[:40]:
            known_lines.append(f"- aprendido ({row['question_example'][:70]}): {row['answer']}")

        known = "\n".join(known_lines)
        opts_block = ""
        if options:
            opts_block = "\nOpções disponíveis no formulário:\n" + "\n".join(f"- {o}" for o in options[:20]) + "\n"

        sys_prompt = (
            "Você analisa uma pergunta personalizada de formulário de vaga (ex.: Gupy) e verifica se ela pode ser "
            "respondida COM 100% DE CERTEZA usando APENAS os fatos conhecidos do candidato abaixo. "
            "NUNCA invente documentos (CPF, RG), último salário, coeficiente/CR, experiências que não existem "
            "ou opiniões específicas sobre a empresa. "
            "Para perguntas Sim/Não sobre habilidades/ferramentas (ex.: Linux, Docker, Python, LLMs, SQL): "
            "se a habilidade ESTÁ claramente listada nas habilidades/projetos reais acima, responda Sim; "
            "se a pergunta pedir nível AVANÇADO ou uma ferramenta enterprise específica que NÃO está no perfil "
            "(ex.: Databricks, Spark, SAP, Kubernetes em produção), retorne found=false para que o candidato "
            "confirme no Telegram com 1 clique e a resposta fique memorizada para sempre. "
            "Se a pergunta exigir qualquer informação nova ou pessoal não garantida nos fatos, retorne found=false."
        )
        user_prompt = (
            f"Fatos conhecidos do candidato:\n{known}\n\n"
            f"Pergunta do formulário: {clean_question_label(question_text)}\n"
            f"{opts_block}\n"
            "Se houver opções listadas e found=true, retorne EXATAMENTE o texto da opção correspondente "
            "(ou opções separadas por vírgula se a pergunta for de múltipla escolha).\n"
            'Retorne JSON: {"found": true/false, "answer": "string curta se found=true"}'
        )
        data = self.llm.complete_json(sys_prompt, user_prompt, temperature=0.0)
        if data and data.get("found") is True and data.get("answer"):
            return str(data["answer"]).strip()
        return None

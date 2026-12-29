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


def normalize_question(text: str) -> str:
    clean = "".join(c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c))
    clean = re.sub(r"[^a-z0-9\s]", " ", clean.lower())
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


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

    def lookup_answer(
        self,
        question_text: str,
        contract_type: ContractType = ContractType.UNKNOWN,
        work_mode: WorkMode = WorkMode.UNKNOWN,
    ) -> str | None:
        norm = normalize_question(question_text)
        if not norm:
            return None

        # 1. Exact or high-similarity match against previously learned answers in SQLite
        direct = self.db.get_learned_answer(norm)
        if direct:
            return direct
        for row in self.db.list_learned_answers():
            ratio = SequenceMatcher(None, norm, row["normalized_key"]).ratio()
            if ratio >= 0.84:
                return str(row["answer"])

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

        # 3. Match against config/qa_bank.yaml patterns (prefer specific/multi-word phrases over generic single words)
        best_answer: str | None = None
        best_score = 0.0
        for item in self.qa_bank.get("faq", []):
            for pat in item.get("patterns", []):
                p_norm = normalize_question(pat)
                if not p_norm:
                    continue
                if p_norm == norm:
                    score = 1.0
                elif p_norm in norm:
                    word_bonus = 0.06 if " " in p_norm else 0.0
                    score = 0.80 + word_bonus + min(0.13, len(p_norm) / 100.0)
                elif norm in p_norm and len(norm) >= 5:
                    score = 0.84
                else:
                    score = SequenceMatcher(None, norm, p_norm).ratio()
                if score > best_score:
                    best_score = score
                    best_answer = str(item["answer"]).strip()

        if best_score >= 0.78 and best_answer:
            return best_answer

        # 4. Optional LLM mapping strictly restricted to known facts in qa_bank.yaml
        if self.llm.is_available:
            return self._llm_map_known_only(question_text)

        return None

    def register_unknown_question(
        self,
        job_id: int,
        question_text: str,
        field_selector: str = "",
    ) -> int:
        norm = normalize_question(question_text)
        qid = self.db.create_pending_question(job_id, question_text.strip(), norm, field_selector)
        self.db.update_job_status(
            job_id,
            JobStatus.WAITING_QA,
            notes=f"Pausada aguardando resposta por e-mail (#Q{qid}: {question_text[:80]})",
        )
        return qid

    def apply_user_reply(self, subject: str, raw_body: str) -> dict[str, Any] | None:
        qid = extract_question_id(subject, raw_body)
        if qid is None:
            return None
        clean_answer = extract_clean_email_reply(raw_body)
        if not clean_answer:
            return None
        pq = self.db.answer_pending_question(qid, clean_answer)
        if not pq:
            return None
        return {
            "question_id": qid,
            "job_id": pq.job_id,
            "question_text": pq.question_text,
            "answer": clean_answer,
        }

    def _llm_map_known_only(self, question_text: str) -> str | None:
        known = "\n".join(f"- {item['key']}: {item['answer']}" for item in self.qa_bank.get("faq", []))
        sys_prompt = (
            "Você verifica se uma pergunta de formulário de vaga pode ser respondida COM CERTEZA "
            "usando APENAS os fatos conhecidos abaixo. Se a pergunta pedir algo novo ou específico "
            "que não esteja nos fatos, responda found=false para perguntar ao candidato por e-mail."
        )
        user_prompt = (
            f"Fatos conhecidos:\n{known}\n\n"
            f"Pergunta do formulário: {question_text}\n\n"
            'Retorne JSON: {"found": true/false, "answer": "string curta se found=true"}'
        )
        data = self.llm.complete_json(sys_prompt, user_prompt, temperature=0.0)
        if data and data.get("found") is True and data.get("answer"):
            return str(data["answer"]).strip()
        return None

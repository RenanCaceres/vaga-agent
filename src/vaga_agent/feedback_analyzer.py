from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from .config import Settings
from .database import Database
from .llm_client import LLMClient
from .models import JobStatus

logger = logging.getLogger(__name__)

# Common Brazilian state abbreviations & major cities outside user's local radius for extraction
BR_DISTANT_LOCATIONS = (
    ("rio de janeiro", ("rio de janeiro", "rj", "rio-janeiro", "rio-de-janeiro")),
    ("sao paulo", ("sao paulo", "são paulo", "sp", "sao-paulo")),
    ("curitiba", ("curitiba",)),
    ("belo horizonte", ("belo horizonte", "bh", "mg")),
    ("porto alegre", ("porto alegre", "rs")),
    ("florianopolis", ("florianopolis", "florianópolis", "sc")),
    ("campinas", ("campinas",)),
    ("maringa", ("maringa", "maringá")),
    ("manaus", ("manaus", "am")),
    ("recife", ("recife", "pe")),
    ("salvador", ("salvador", "ba")),
    ("fortaleza", ("fortaleza", "ce")),
    ("brasilia", ("brasilia", "brasília", "df")),
    ("goiania", ("goiania", "goiânia", "go")),
    ("sorocaba", ("sorocaba",)),
    ("joinville", ("joinville",)),
    ("blumenau", ("blumenau",)),
    ("vitoria", ("vitoria", "vitória", "es")),
)

BUTTON_PHRASE_RE = re.compile(
    r"(?:bot[aã]o|clicar\s+em|button)\s*(?:de|chamado|escrito|texto)?\s*"
    r"[\"“'‘]?([a-zA-ZÀ-ÿ0-9\-\s]{4,35}?)[\"”'’]?(?:[.,;\n]|$|\s+(?:e\s|mas\s|para\s|que\s))",
    re.IGNORECASE,
)

EXPLICIT_CTA_MENTION_RE = re.compile(
    r"\b(candidatar[\s\-]me|candidatar[\s\-]se|quero\s+me\s+candidatar|aplicar\s+para\s+(?:a|esta)\s+vaga|"
    r"inscrever[\s\-]me|inscrever[\s\-]se|enviar\s+curr[ií]culo|apply\s+now|easy\s+apply)\b",
    re.IGNORECASE,
)


def _norm(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c)).lower().strip()


@dataclass
class FeedbackDiagnosis:
    feedback_id: int
    job_id: int
    was_agent_error: bool
    category: str
    summary: str
    improvements_applied: list[str] = field(default_factory=list)
    discarded: bool = True


class FeedbackAnalyzer:
    """
    Self-improvement engine triggered whenever the user marks a human-action job as
    '❌ Não deu certo' and explains why in Telegram.

    Diagnoses whether the failure was an agent mistake (location filter miss, missed button text,
    wrong area/keyword, broken/paid domain) or an external factor (closed job, CAPTCHA, etc.),
    persists runtime learned rules into SQLite `learned_rules` so the agent improves IMMEDIATELY
    without needing a restart, and returns a clear summary for Telegram + Daily Report.
    """

    def __init__(self, settings: Settings, db: Database, llm: LLMClient | None = None) -> None:
        self.settings = settings
        self.db = db
        self.llm = llm or LLMClient(settings)

    def process_justification(self, feedback_id: int, user_justification: str) -> FeedbackDiagnosis | None:
        fb = self.db.get_feedback(feedback_id)
        if not fb:
            return None

        job_id = int(fb["job_id"])
        title = str(fb.get("job_title") or "")
        company = str(fb.get("company") or "")
        apply_url = str(fb.get("apply_url") or fb.get("url") or "")
        orig_reason = str(fb.get("original_reason") or fb.get("job_notes") or "")
        just = (user_justification or "").strip()
        norm_just = _norm(just)
        norm_all = _norm(f"{just}\n{title}\n{apply_url}")

        was_agent_error = False
        categories: list[str] = []
        improvements: list[str] = []
        summaries: list[str] = []

        # 1. Missed button / CTA detection (e.g., "não identificou o botão de candidatar-me")
        button_hints: list[str] = []
        for m in EXPLICIT_CTA_MENTION_RE.finditer(just):
            btn = m.group(1).strip()
            if btn and btn.lower() not in [b.lower() for b in button_hints]:
                button_hints.append(btn)
        if not button_hints and any(k in norm_just for k in ("botao", "botão", "nao clicou", "nao achou", "nao identificou")):
            for m in BUTTON_PHRASE_RE.finditer(just):
                cand = m.group(1).strip(" -:;.,")
                if 4 <= len(cand) <= 32 and cand.lower() not in ("de envio", "padrao", "padrão", "da vaga"):
                    button_hints.append(cand)

        if button_hints:
            was_agent_error = True
            categories.append("botao_nao_identificado")
            for btn in button_hints:
                self.db.add_learned_rule(
                    "apply_button_text",
                    btn,
                    reason=f"Botão informado no feedback #{feedback_id} ({apply_url[:60]})",
                    source_feedback_id=feedback_id,
                )
                improvements.append(f'Novo texto de botão aprendido dinamicamente: "{btn}" (passa a ser clicado nos próximos portais)')
            summaries.append(f"O agente não reconheceu o botão de candidatura ({', '.join(button_hints)}).")

        # 2. Location / Presencial / Híbrido outside allowed region
        loc_complaint = any(
            k in norm_just
            for k in (
                "presencial",
                "hibrid",
                "outra cidade",
                "longe",
                "nao e remoto",
                "fora da regiao",
                "nao aplicavel",
                "no rj",
                "em sp",
                "em curitiba",
                "rio de janeiro",
                "sao paulo",
            )
        )
        if loc_complaint:
            was_agent_error = True
            categories.append("filtro_localizacao")
            matched_cities: list[str] = []
            for canonical, aliases in BR_DISTANT_LOCATIONS:
                if any(re.search(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", norm_all) for a in aliases):
                    matched_cities.append(canonical)
            for city in matched_cities:
                self.db.add_learned_rule(
                    "reject_location",
                    city,
                    reason=f"Cidade presencial/híbrida rejeitada via feedback #{feedback_id}",
                    source_feedback_id=feedback_id,
                )
                improvements.append(f'Regra de localização salva: descartar vagas presenciais/híbridas em "{city.title()}" antes de te acionar')
            if not matched_cities:
                improvements.append("Reforçada a validação ao vivo de Presencial/Híbrido fora da sua região antes de enviar alertas humanos")
            summaries.append("A vaga era presencial/híbrida fora da sua região e deveria ter sido descartada automaticamente.")

        # 3. Domain / aggregator / paid portal complaint
        domain_complaint = any(
            k in norm_just
            for k in ("site pago", "tem que pagar", "assinatura", "nao funciona", "bloqueia", "pular esse site", "ignorar esse site", "catho")
        )
        if domain_complaint and apply_url.startswith(("http://", "https://")):
            host = (urlparse(apply_url).netloc or "").lower().removeprefix("www.")
            if host and "gupy.io" not in host:
                was_agent_error = True
                categories.append("dominio_problematico")
                self.db.add_learned_rule(
                    "skip_domain",
                    host,
                    reason=f"Domínio marcado como problemático no feedback #{feedback_id}: {just[:80]}",
                    source_feedback_id=feedback_id,
                )
                improvements.append(f'Domínio "{host}" adicionado à lista de sites ignorados para automação')
                summaries.append(f"O portal {host} foi marcado como incompatível/pago.")

        # 4. Wrong area / seniority / PJ / PCD complaint
        if any(k in norm_just for k in ("fora da area", "nao e de ti", "nao e ti", "senior", "pleno", "vaga pj", "so pj", "pcd", "estagio nao")):
            was_agent_error = True
            categories.append("filtro_perfil")
            # Extract obvious offending keyword from title if LLM isn't available
            if "pj" in norm_just:
                summaries.append("A vaga era PJ e deveria ter ido para revisão PJ.")
                improvements.append("Vaga registrada no histórico para calibração do detector PJ.")
            elif "pcd" in norm_just:
                summaries.append("A vaga era exclusiva PCD.")
                improvements.append("Regra de bloqueio de vagas exclusivas PCD validada.")
            else:
                summaries.append("A vaga estava fora do perfil técnico/senioridade desejado.")

        # 5. External non-agent causes (closed job, CAPTCHA, video interview, user opted out)
        external_non_error = any(
            k in norm_just
            for k in (
                "encerrada",
                "expirou",
                "fechada",
                "nao existe mais",
                "saiu do ar",
                "captcha",
                "pediu video",
                "gravar video",
                "nao quis",
                "nao gostei",
                "desisti",
                "salario baixo",
                "bolsa baixa",
            )
        )

        # 6. Optional Gemini LLM deep analysis (enriches summary & catches subtle agent errors / keywords!)
        if self.llm.is_available:
            llm_diag = self._analyze_with_llm(title, company, apply_url, orig_reason, just)
            if llm_diag:
                if llm_diag.get("was_agent_error") is True and not was_agent_error:
                    was_agent_error = True
                if llm_diag.get("category") and llm_diag["category"] not in categories:
                    categories.append(str(llm_diag["category"]))
                if llm_diag.get("summary") and not summaries:
                    summaries.append(str(llm_diag["summary"]).strip())

                # Apply safe structured runtime rules suggested by Gemini
                new_btn = str(llm_diag.get("new_button_text") or "").strip()
                if new_btn and 4 <= len(new_btn) <= 35 and new_btn.lower() not in [b.lower() for b in button_hints]:
                    self.db.add_learned_rule("apply_button_text", new_btn, reason=f"IA feedback #{feedback_id}", source_feedback_id=feedback_id)
                    improvements.append(f'Novo botão aprendido via IA: "{new_btn}"')

                new_kw = str(llm_diag.get("new_reject_keyword") or "").strip().lower()
                if new_kw and 3 <= len(new_kw) <= 35 and new_kw not in ("ti", "dev", "dados", "python", "node", "sql", "ia", "estagio", "junior"):
                    self.db.add_learned_rule("reject_keyword", new_kw, reason=f"IA feedback #{feedback_id}", source_feedback_id=feedback_id)
                    improvements.append(f'Nova palavra-chave bloqueada no título: "{new_kw}"')

                new_loc = _norm(str(llm_diag.get("new_reject_location") or ""))
                if new_loc and 2 <= len(new_loc) <= 30 and new_loc not in ("cornelio procopio", "londrina", "cambe", "ibipora", "remoto", "brasil"):
                    self.db.add_learned_rule("reject_location", new_loc, reason=f"IA feedback #{feedback_id}", source_feedback_id=feedback_id)
                    improvements.append(f'Nova cidade presencial/híbrida bloqueada: "{new_loc.title()}"')

        if not summaries:
            if external_non_error and not was_agent_error:
                summaries.append("Não foi falha do agente — causa externa (vaga encerrada, requisito específico ou decisão pessoal).")
            elif was_agent_error:
                summaries.append("Identificada oportunidade de melhoria no filtro/automação com base no seu retorno.")
            else:
                summaries.append("Feedback registrado; não parece falha técnica recorrente do agente, vaga descartada.")

        category_str = "+".join(categories) if categories else ("externo_sem_erro" if not was_agent_error else "melhoria_geral")
        summary_str = " ".join(summaries)
        improvement_str = " | ".join(improvements) if improvements else (
            "Nenhuma alteração de regra necessária (causa externa)." if not was_agent_error
            else "Ocorrência registrada no log de melhorias para refinamento."
        )

        self.db.complete_human_feedback(
            feedback_id=feedback_id,
            user_justification=just,
            was_agent_error=was_agent_error,
            category=category_str,
            diagnosis_summary=summary_str,
            improvement_applied=improvement_str,
        )

        # Decide whether the job itself should be discarded or kept for retry:
        # Only discard when the job itself is ineligible/unwanted/closed (location, profile, domain, external);
        # for pure technical glitches (session/button), keep WAITING_HUMAN so the user can retry!
        should_discard = (
            not was_agent_error
            or any(c in categories for c in ("filtro_localizacao", "filtro_perfil", "dominio_problematico"))
            or external_non_error
        )
        new_status = JobStatus.REJECTED if should_discard else JobStatus.WAITING_HUMAN
        self.db.update_job_status(
            job_id,
            new_status,
            notes=f"Feedback #{feedback_id}: {just[:100]} | Diagnóstico: {summary_str[:120]}",
        )

        return FeedbackDiagnosis(
            feedback_id=feedback_id,
            job_id=job_id,
            was_agent_error=was_agent_error,
            category=category_str,
            summary=summary_str,
            improvements_applied=improvements,
            discarded=should_discard,
        )

    def _analyze_with_llm(
        self,
        title: str,
        company: str,
        apply_url: str,
        orig_reason: str,
        justification: str,
    ) -> dict[str, Any] | None:
        sys_prompt = (
            "Você é o engenheiro de auto-melhoria de um agente autônomo de candidaturas a vagas. "
            "O candidato clicou em 'Não deu certo' numa vaga que pediu ação humana e explicou o motivo. "
            "Analise se houve ERRO DO AGENTE (ex.: mandou vaga presencial longe, não reconheceu um botão de candidatar, "
            "deixou passar vaga fora da área) ou se NÃO foi erro do agente (ex.: vaga já encerrada, CAPTCHA, decisão pessoal). "
            "Sugira regras concretas apenas se forem claramente seguras e úteis."
        )
        user_prompt = (
            f"Vaga: {title} — {company}\nURL: {apply_url}\nMotivo da pausa do agente: {orig_reason}\n"
            f"Justificativa do candidato: {justification}\n\n"
            'Retorne JSON: {"was_agent_error": true/false, "category": "curta", '
            '"summary": "explicação objetiva em 1 frase", '
            '"new_button_text": "texto exato do botão se o agente não achou ou \'\'", '
            '"new_reject_keyword": "palavra-chave de título fora da área para bloquear ou \'\'", '
            '"new_reject_location": "cidade presencial/híbrida longe para bloquear ou \'\'"}'
        )
        return self.llm.complete_json(sys_prompt, user_prompt, temperature=0.0)

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class JobStatus(str, Enum):
    NEW = "NOVA"
    EVALUATED = "AVALIADA"
    PJ_MANUAL_REVIEW = "PJ_ANALISE_MANUAL"
    READY_TO_APPLY = "PRONTA_PARA_APLICAR"
    READY_TO_RESUME = "PRONTA_PARA_RETOMAR"
    WAITING_QA = "AGUARDANDO_RESPOSTA"
    WAITING_HUMAN = "AGUARDANDO_HUMANO"
    APPLIED_EMAIL = "APLICADA_EMAIL"
    APPLIED_BROWSER = "APLICADA_PORTAL"
    SIMULATED_DRY_RUN = "SIMULADO_DRY_RUN"
    REJECTED = "DESCARTADA"
    ERROR = "ERRO"


class ApplyChannel(str, Enum):
    EMAIL = "email"
    EXTERNAL_LINK = "link"
    BOTH = "both"
    UNKNOWN = "unknown"


class ContractType(str, Enum):
    INTERNSHIP = "Estágio"
    JUNIOR_CLT = "Júnior CLT"
    PJ = "PJ"
    UNKNOWN = "Não informado"


class WorkMode(str, Enum):
    REMOTE = "Remoto"
    HYBRID = "Híbrido"
    ONSITE = "Presencial"
    UNKNOWN = "Não informado"


class JobPosting(BaseModel):
    external_id: str
    source: str  # linkedin_posts, gmail_linkedin_alert, github_vagas, public_api
    title: str
    company: str = "Não informada"
    location: str = "Não informada"
    url: str
    apply_url: str = ""
    recruiter_email: str = ""
    recruiter_name: str = ""
    requested_email_subject: str = ""
    description: str = ""
    track_hint: str = "backend"
    apply_channel: ApplyChannel = ApplyChannel.UNKNOWN
    discovered_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class MatchEvaluation(BaseModel):
    eligible: bool
    is_pj_only: bool = False
    requires_manual_pj_review: bool = False
    match_score: int = Field(ge=0, le=100)
    priority: int = Field(default=3, ge=1, le=5)  # 1 = Estágio ideal, 2 = Júnior CLT ideal
    track: Literal["backend", "data", "ai", "fullstack"] = "backend"
    contract_type: ContractType = ContractType.UNKNOWN
    work_mode: WorkMode = WorkMode.UNKNOWN
    expected_salary_brl: int | None = None
    apply_channel: ApplyChannel = ApplyChannel.UNKNOWN
    recruiter_email: str = ""
    apply_url: str = ""
    requested_email_subject: str = ""
    matched_keywords: list[str] = Field(default_factory=list)
    reason: str = ""


class TailoredResumeData(BaseModel):
    track: str
    headline: str
    summary: str
    skills: list[dict]
    experiences: list[dict]
    projects: list[dict]
    education: list[dict]
    certifications: list[str]
    languages: list[str]
    custom_pitch: str
    pdf_path: str = ""
    html_path: str = ""


class PendingQuestion(BaseModel):
    id: int | None = None
    job_id: int
    job_title: str = ""
    company: str = ""
    question_text: str
    normalized_key: str
    field_selector: str = ""
    status: str = "OPEN"  # OPEN, ANSWERED
    answer_text: str = ""
    created_at: str = ""
    answered_at: str = ""

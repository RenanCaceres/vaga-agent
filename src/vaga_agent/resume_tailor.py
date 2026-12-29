from __future__ import annotations

import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .config import Settings
from .llm_client import LLMClient
from .models import JobPosting, MatchEvaluation, TailoredResumeData

logger = logging.getLogger(__name__)


def _slugify(text: str, max_len: int = 42) -> str:
    clean = re.sub(r"[^a-zA-Z0-9]+", "_", text.strip()).strip("_").lower()
    return (clean or "vaga")[:max_len]


def _find_chromium_binary() -> str | None:
    candidates = [
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        shutil.which("google-chrome"),
        "/snap/bin/chromium",
        "/usr/bin/chromium",
        "/usr/bin/google-chrome",
    ]
    for c in candidates:
        if c and Path(c).exists():
            return c
    # Also inspect Playwright cache directory if installed
    pw_cache = Path.home() / ".cache" / "ms-playwright"
    if pw_cache.exists():
        for bin_path in pw_cache.glob("chromium-*/chrome-linux*/chrome"):
            if bin_path.exists():
                return str(bin_path)
    return None


class ResumeTailor:
    """
    Truth-grounded ATS resume customizer & PDF renderer.
    Strictly selects, reorders, and adapts emphasis from config/master_profile.yaml —
    NEVER invents companies, degrees, or fabricated skills.
    """

    def __init__(self, settings: Settings, llm: LLMClient | None = None) -> None:
        self.settings = settings
        self.llm = llm or LLMClient(settings)
        self.profile = settings.load_master_profile()
        self.jinja = Environment(
            loader=FileSystemLoader(str(settings.templates_dir)),
            autoescape=select_autoescape(["html", "xml"]),
        )

    def build_tailored_data(self, job: JobPosting, evaluation: MatchEvaluation) -> TailoredResumeData:
        track = evaluation.track if evaluation.track in self.profile["tracks"] else "backend"
        job_text_low = f"{job.title} {job.description}".lower()

        track_cfg = self.profile["tracks"][track]
        headline = track_cfg["headline"]
        summary = " ".join(track_cfg["summary"].split())

        # 1. Reorder skills within each category: prioritize matching job keywords + target track
        skills_out: list[dict[str, Any]] = []
        for group in self.profile["skills"]:
            scored_items = []
            for item in group["items"]:
                name = item["name"]
                in_job = 2 if any(tok in job_text_low for tok in re.split(r"[/(),\s]+", name.lower()) if len(tok) >= 2) else 0
                in_track = 1 if track in item.get("tracks", []) else 0
                scored_items.append((in_job, in_track, name))
            scored_items.sort(key=lambda x: (-x[0], -x[1]))
            skills_out.append({"category": group["category"], "items": [x[2] for x in scored_items]})

        # 2. Select most relevant bullets per experience (keep 1-page compact & ATS-rich)
        experiences_out: list[dict[str, Any]] = []
        for idx, exp in enumerate(self.profile["experiences"]):
            bullets = exp["bullets"]
            scored_bullets = sorted(
                bullets,
                key=lambda b: (
                    1 if track in b.get("tracks", []) else 0,
                    sum(1 for kw in evaluation.matched_keywords if kw in b["text"].lower()),
                ),
                reverse=True,
            )
            limit = int(exp.get("max_bullets", 2 if idx < 3 else 1))
            experiences_out.append(
                {
                    "role": exp["role"],
                    "organization": exp["organization"],
                    "location": exp["location"],
                    "period": exp["period"],
                    "bullets": [b["text"] for b in scored_bullets[:limit]],
                }
            )

        # 3. Select top 3 complementary projects (deprioritize any project flagged covered_in_experience: true)
        scored_projects = []
        for proj in self.profile["projects"]:
            in_track = 20 if track in proj.get("tracks", []) else 0
            kw_overlap = sum(
                5
                for kw in evaluation.matched_keywords
                if kw in (proj["stack"] + " " + proj["description"]).lower()
            )
            dedup_penalty = -14 if proj.get("covered_in_experience", False) else 0
            score = in_track + kw_overlap + int(proj.get("priority", 5)) + dedup_penalty
            scored_projects.append((score, proj))
        scored_projects.sort(key=lambda x: -x[0])
        selected_projects = [
            {
                "name": p["name"],
                "repo_url": p.get("repo_url", ""),
                "stack": p["stack"],
                "description": " ".join(p["description"].split()),
            }
            for _, p in scored_projects[:3]
        ]

        # 4. Certifications ordered by relevance
        certs = sorted(
            self.profile["certifications"],
            key=lambda c: 1 if track in c.get("tracks", []) else 0,
            reverse=True,
        )
        cert_names = [c["name"] for c in certs]

        # 5. Default tailored email pitch (dynamically generated from master_profile.yaml)
        top_proj_names = ", ".join(p["name"].split("—")[0].strip() for p in selected_projects[:2])
        custom_pitch = summary + (f" Entre meus projetos práticos em destaque estão {top_proj_names}." if top_proj_names else "")

        # 6. Optional LLM polish (strictly grounded to master_profile facts!)
        if self.llm.is_available:
            polished = self._polish_with_llm(job, track, headline, summary, selected_projects)
            if polished:
                if polished.get("headline"):
                    headline = str(polished["headline"]).strip()[:95]
                if polished.get("summary"):
                    summary = str(polished["summary"]).strip()[:480]
                if polished.get("custom_pitch"):
                    custom_pitch = str(polished["custom_pitch"]).strip()[:550]

        return TailoredResumeData(
            track=track,
            headline=headline,
            summary=summary,
            skills=skills_out,
            experiences=experiences_out,
            projects=selected_projects,
            education=self.profile["education"],
            certifications=cert_names,
            languages=self.profile["languages"],
            custom_pitch=custom_pitch,
        )

    def render_pdf(
        self,
        data: TailoredResumeData,
        output_stem: str,
        output_dir: Path | None = None,
    ) -> TailoredResumeData:
        target_dir = output_dir or self.settings.resumes_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        safe_stem = _slugify(output_stem, max_len=70)
        html_path = target_dir / f"{safe_stem}.html"
        pdf_path = target_dir / f"{safe_stem}.pdf"

        tpl = self.jinja.get_template("resume_ats.html")
        html_content = tpl.render(
            personal=self.profile["personal"],
            headline=data.headline,
            summary=data.summary,
            skills=data.skills,
            experiences=data.experiences,
            projects=data.projects,
            education=data.education,
            certifications=data.certifications,
            languages=data.languages,
        )
        html_path.write_text(html_content, encoding="utf-8")

        self._html_to_pdf(html_path, pdf_path)
        data.html_path = str(html_path)
        data.pdf_path = str(pdf_path)
        return data

    def tailor_for_job(
        self,
        job: JobPosting,
        evaluation: MatchEvaluation,
        job_id: int | None = None,
        output_dir: Path | None = None,
    ) -> TailoredResumeData:
        data = self.build_tailored_data(job, evaluation)
        first_name = _slugify(str((self.profile.get("personal") or {}).get("full_name") or "candidato").split()[0], 16)
        prefix = f"cv_{first_name}_{job_id}_" if job_id is not None else f"cv_{first_name}_"
        stem = f"{prefix}{evaluation.track}_{_slugify(job.company, 20)}_{_slugify(job.title, 28)}"
        return self.render_pdf(data, stem, output_dir=output_dir)

    def _html_to_pdf(self, html_path: Path, pdf_path: Path) -> None:
        # Engine 1: WeasyPrint (ultra-fast, crisp ATS selectable text & clickable PDF links, zero browser overhead)
        try:
            import weasyprint  # type: ignore

            weasyprint.HTML(filename=str(html_path)).write_pdf(str(pdf_path))
            if pdf_path.exists() and pdf_path.stat().st_size > 1000:
                return
        except Exception as exc:
            logger.debug("WeasyPrint unavailable or failed (%s), falling back to Chromium headless", exc)

        # Engine 2: Chromium headless fallback
        chromium = _find_chromium_binary()
        if chromium:
            render_html = html_path.resolve()
            render_pdf = pdf_path.resolve()
            staging_dir: Path | None = None
            if "/snap/" in chromium and not str(render_pdf).startswith(str(Path.home())):
                staging_dir = Path.home() / ".cache" / "vaga-agent-pdf"
                staging_dir.mkdir(parents=True, exist_ok=True)
                render_html = staging_dir / html_path.name
                render_pdf = staging_dir / pdf_path.name
                shutil.copy2(html_path, render_html)

            cmd = [
                chromium,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--no-pdf-header-footer",
                f"--print-to-pdf={render_pdf}",
                render_html.as_uri(),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if not (res.returncode == 0 and render_pdf.exists() and render_pdf.stat().st_size > 1000):
                cmd[1] = "--headless"
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)

            if res.returncode == 0 and render_pdf.exists() and render_pdf.stat().st_size > 1000:
                if staging_dir is not None:
                    shutil.copy2(render_pdf, pdf_path)
                    render_html.unlink(missing_ok=True)
                    render_pdf.unlink(missing_ok=True)
                return
            logger.warning("Chromium PDF failed: %s", res.stderr[:300])

        raise RuntimeError(
            "Nenhum motor HTML->PDF disponível (WeasyPrint ou Chromium). "
            "Instale weasyprint ou execute via Docker."
        )

    def _polish_with_llm(
        self,
        job: JobPosting,
        track: str,
        default_headline: str,
        default_summary: str,
        selected_projects: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        candidate_name = str((self.profile.get("personal") or {}).get("full_name") or "o candidato").strip()
        proj_brief = "; ".join(f"{p['name']} ({p['stack']})" for p in selected_projects)
        sys_prompt = (
            f"Você adapta currículos ATS em português para {candidate_name}. "
            "REGRA ABSOLUTA: NUNCA invente experiências, empresas, cursos ou tecnologias fora dos fatos fornecidos. "
            "Mantenha texto conciso para caber confortavelmente em 1 página A4."
        )
        user_prompt = (
            f"Vaga alvo: {job.title} na {job.company}\n"
            f"Descrição da vaga:\n{job.description[:2000]}\n\n"
            f"Fatos reais do candidato (trilha {track}):\n"
            f"- Headline padrão: {default_headline}\n"
            f"- Resumo padrão: {default_summary}\n"
            f"- Projetos selecionados: {proj_brief}\n\n"
            "Retorne JSON com:\n"
            '- "headline": título curto de até 85 caracteres alinhado à vaga\n'
            '- "summary": resumo profissional de 3-4 linhas (até 420 caracteres) usando palavras-chave reais da vaga\n'
            '- "custom_pitch": parágrafo de 3-4 linhas para corpo de e-mail ao recrutador'
        )
        return self.llm.complete_json(sys_prompt, user_prompt, temperature=0.25)

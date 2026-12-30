from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from .config import load_settings
from .matcher import JobMatcher
from .models import JobPosting
from .orchestrator import VagaOrchestrator
from .resume_tailor import ResumeTailor


def _setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    # Prevent httpx from logging full URLs containing ?key=... query parameters
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("weasyprint.progress").setLevel(logging.WARNING)


def _generate_sample_resumes(settings) -> list[str]:
    """Generates 3 tailored 1-page ATS sample PDFs (Back-end, Dados e IA) to validate layout & content."""
    samples_dir = settings.root_dir / "samples"
    samples_dir.mkdir(parents=True, exist_ok=True)
    matcher = JobMatcher(settings)
    tailor = ResumeTailor(settings)

    sample_jobs = [
        JobPosting(
            external_id="sample_ai",
            source="linkedin_posts",
            title="Estágio em Inteligência Artificial e Automação (LLMs / Python)",
            company="TechAI Brasil",
            location="Remoto",
            url="https://linkedin.com/posts/sample-ai",
            description="Buscamos estagiário(a) de IA Generativa, Python, Node.js, APIs de LLMs (Gemini/OpenAI), OCR, automação e Docker. 100% remoto.",
            track_hint="ai",
        ),
        JobPosting(
            external_id="sample_backend",
            source="github:backend-br/vagas",
            title="Desenvolvedor Back-end Júnior (CLT) — Node.js / PostgreSQL",
            company="CloudFlow Sistemas",
            location="Remoto / Londrina - PR",
            url="https://github.com/backend-br/vagas/issues/1",
            description="Vaga Júnior CLT para back-end com Node.js, Express, TypeScript, PostgreSQL, APIs REST, Docker e Git. Diferencial: C#/.NET ou Python.",
            track_hint="backend",
        ),
        JobPosting(
            external_id="sample_data",
            source="linkedin_posts",
            title="Estágio em Análise de Dados e BI (SQL / Power BI / Python)",
            company="DataMetrics PR",
            location="Híbrido - Londrina, PR",
            url="https://linkedin.com/posts/sample-data",
            description="Estágio em Dados e BI: consultas SQL (MySQL/PostgreSQL), modelagem relacional, Power BI, Excel, automação de relatórios e Python.",
            track_hint="data",
        ),
    ]

    paths: list[str] = []
    for jp in sample_jobs:
        ev, _ = matcher.evaluate(jp)
        res = tailor.tailor_for_job(jp, ev, output_dir=samples_dir)
        paths.append(res.pdf_path)
    return paths


def main() -> None:
    parser = argparse.ArgumentParser(prog="vaga-agent", description="Agente 24/7 de busca e candidatura a vagas")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("run-daemon", help="Inicia o agente 24/7 com agendador contínuo")
    sub.add_parser("run-once", help="Executa um ciclo completo (coletar -> avaliar -> gerar PDF -> aplicar)")
    sub.add_parser("poll-replies", help="Verifica respostas de perguntas #Q no Gmail IMAP")
    sub.add_parser("send-report", help="Gera e envia o relatório diário agora")
    sub.add_parser("tailor-samples", help="Gera 3 currículos PDF de exemplo (IA, Back-end e Dados)")
    login_p = sub.add_parser(
        "browser-login",
        help="Abre o Chromium persistente no noVNC para você logar manualmente na Gupy / portais uma única vez",
    )
    login_p.add_argument("--url", default="https://portal.gupy.io", help="URL inicial para login manual")
    sub.add_parser(
        "whatsapp-login",
        help="Abre o WhatsApp Web no Chromium persistente (noVNC) para você escanear o QR Code uma única vez",
    )
    sub.add_parser(
        "waha-groups",
        help="Lista os grupos disponíveis na sua sessão WAHA (nome exato e chat_id @g.us) para preencher whatsapp_groups.yaml",
    )
    sub.add_parser("status", help="Exibe contagem atual de vagas e perguntas abertas no banco SQLite")

    args = parser.parse_args()
    _setup_logging(args.verbose)
    settings = load_settings()

    if args.command == "tailor-samples":
        paths = _generate_sample_resumes(settings)
        print(json.dumps({"generated_samples": paths}, indent=2, ensure_ascii=False))
        return

    if args.command in ("browser-login", "whatsapp-login"):
        from playwright.sync_api import sync_playwright  # type: ignore

        target_url = "https://web.whatsapp.com" if args.command == "whatsapp-login" else args.url
        settings.browser_profile_dir.mkdir(parents=True, exist_ok=True)
        print(f"Abrindo Chromium persistente em {target_url}")
        print(f"Acesse o noVNC em {settings.novnc_public_url}, faça login (ou escaneie o QR Code) e volte aqui.")
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(settings.browser_profile_dir),
                headless=False,
                viewport={"width": 1366, "height": 860},
                locale="pt-BR",
            )
            page = ctx.new_page()
            page.goto(target_url, wait_until="domcontentloaded")
            input("Pressione ENTER aqui depois de concluir o login no noVNC para salvar a sessão...")
            ctx.close()
        print("Sessão salva com sucesso em", settings.browser_profile_dir)
        return

    if args.command == "waha-groups":
        from .collectors.whatsapp_groups import WAHAReadOnlyClient

        if not settings.waha_base_url:
            print("WAHA_BASE_URL não configurado no .env.")
            return
        client = WAHAReadOnlyClient(settings.waha_base_url, settings.waha_api_key, settings.waha_session)
        groups = client.list_groups()
        print(json.dumps({"session": settings.waha_session, "total_groups": len(groups), "groups": groups}, indent=2, ensure_ascii=False))
        return

    orch = VagaOrchestrator(settings)

    if args.command == "run-daemon":
        orch.run_daemon()
    elif args.command == "run-once":
        res = orch.run_once()
        print(json.dumps(res, indent=2, ensure_ascii=False))
    elif args.command == "poll-replies":
        res = orch.poll_qa_replies()
        print(json.dumps({"resolved": res}, indent=2, ensure_ascii=False))
    elif args.command == "send-report":
        rep = orch.reporter.send_daily_report()
        print(json.dumps({"report_file": rep["report_file"], "counts": rep["counts"]}, indent=2, ensure_ascii=False))
    elif args.command == "status":
        with orch.db._connect() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS total FROM jobs GROUP BY status").fetchall()
            open_q = len(orch.db.list_open_questions())
        print(
            json.dumps(
                {
                    "dry_run": settings.dry_run,
                    "db_path": str(settings.db_path),
                    "jobs_by_status": {r["status"]: r["total"] for r in rows},
                    "open_questions": open_q,
                },
                indent=2,
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()

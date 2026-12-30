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
    logging.getLogger("fontTools").setLevel(logging.WARNING)
    logging.getLogger("weasyprint").setLevel(logging.ERROR)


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
        help="Pausa a IA no navegador e abre o Chromium persistente no noVNC para login manual (ex.: Gupy)",
    )
    login_p.add_argument("--url", default="https://portal.gupy.io", help="URL inicial para login manual")
    novnc_p = sub.add_parser(
        "open-novnc",
        help="Pausa a IA no navegador e abre uma vaga ou URL específica no noVNC com controle exclusivo para você",
    )
    novnc_p.add_argument("--job-id", type=int, default=None, help="ID da vaga no banco SQLite para abrir no noVNC")
    novnc_p.add_argument("--url", default="", help="URL personalizada para abrir no noVNC")
    sub.add_parser("pause-browser", help="Pausa apenas o uso do navegador/noVNC pela IA até você rodar resume-browser")
    sub.add_parser("resume-browser", help="Libera o navegador/noVNC de volta para a IA continuar aplicando")
    sub.add_parser(
        "whatsapp-login",
        help="Abre o WhatsApp Web no Chromium persistente (noVNC) para você escanear o QR Code uma única vez",
    )
    sub.add_parser(
        "waha-groups",
        help="Lista os grupos disponíveis na sua sessão WAHA (nome exato e chat_id @g.us) para preencher whatsapp_groups.yaml",
    )
    apply_p = sub.add_parser(
        "apply-url",
        help="Avalia, gera currículo PDF personalizado e tenta candidatar-se a uma URL específica",
    )
    apply_p.add_argument("--url", required=True, help="Link direto da vaga (ex.: Gupy, InHire, Greenhouse, Lever)")
    apply_p.add_argument("--title", default="", help="Título opcional da vaga (se omitido, detecta da página)")
    apply_p.add_argument("--company", default="", help="Empresa opcional")
    sub.add_parser("status", help="Exibe contagem atual de vagas e perguntas abertas no banco SQLite")

    args = parser.parse_args()
    _setup_logging(args.verbose)
    settings = load_settings()

    if args.command == "tailor-samples":
        paths = _generate_sample_resumes(settings)
        print(json.dumps({"generated_samples": paths}, indent=2, ensure_ascii=False))
        return

    if args.command == "pause-browser":
        from .browser_lock import set_manual_control

        lock_file = set_manual_control(settings.data_dir, True, "manual pause-browser")
        print(f"⏸️ Navegador da IA PAUSADO ({lock_file}). O noVNC está livre para você!")
        print("Quando terminar, rode: vaga-agent resume-browser")
        return

    if args.command == "resume-browser":
        from .browser_lock import set_manual_control

        set_manual_control(settings.data_dir, False)
        print("▶️ Navegador da IA LIBERADO! O agente voltará a processar a fila no próximo ciclo.")
        return

    if args.command in ("browser-login", "whatsapp-login", "open-novnc"):
        import time
        from playwright.sync_api import sync_playwright  # type: ignore
        from .browser_lock import set_manual_control
        from .database import Database
        from .models import JobStatus

        job_id = getattr(args, "job_id", None)
        target_url = ""
        db = Database(settings.db_path)

        if args.command == "whatsapp-login":
            target_url = "https://web.whatsapp.com"
        elif job_id is not None:
            row = db.get_job(job_id)
            if not row:
                print(f"Vaga #{job_id} não encontrada no banco SQLite.")
                return
            target_url = (row.get("apply_url") or row.get("url") or "").strip()
            print(f"Vaga #{job_id}: {row['title']} ({row['company']})")
            if row.get("resume_pdf_path"):
                print(f"Currículo PDF pronto: {row['resume_pdf_path']}")
        else:
            target_url = getattr(args, "url", "") or "https://portal.gupy.io"

        settings.browser_profile_dir.mkdir(parents=True, exist_ok=True)
        set_manual_control(settings.data_dir, True, f"{args.command} {target_url[:80]}")
        print("⏸️ Automação de navegador da IA PAUSADA automaticamente enquanto você usa o noVNC.")
        try:
            # Wait briefly if the 24/7 daemon was finishing a Chromium step on the same profile;
            # automatically clean stale SingletonLock left by a previous container recreate if no chrome is alive!
            from .browser_lock import (
                clear_stale_chromium_locks,
                has_live_chromium_process,
                restore_browser_session_state,
                save_browser_session_state,
            )

            for _ in range(25):
                if not has_live_chromium_process():
                    clear_stale_chromium_locks(settings.browser_profile_dir)
                    break
                print("Aguardando o daemon encerrar a aba atual do Chromium...")
                time.sleep(2)

            print(f"Abrindo Chromium persistente em {target_url}")
            print(f"Acesse o noVNC em {settings.novnc_public_url} — agora só VOCÊ controla a tela.")
            with sync_playwright() as p:
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=str(settings.browser_profile_dir),
                    headless=False,
                    viewport={"width": 1366, "height": 860},
                    locale="pt-BR",
                )
                restore_browser_session_state(ctx, settings.data_dir)
                page = ctx.new_page()
                if target_url:
                    page.goto(target_url, wait_until="domcontentloaded")
                input("Pressione ENTER aqui quando terminar no noVNC (a IA voltará a rodar depois)...")
                # CRITICAL: export ALL cookies (including session-only expires=-1 cookies!) BEFORE ctx.close() wipes them!
                total_saved = save_browser_session_state(ctx, settings.data_dir)
                gupy_cookie_names = [
                    f"{c.get('domain')}:{c.get('name')}"
                    for c in ctx.cookies()
                    if "gupy" in str(c.get("domain", "")).lower()
                ]
                print(f"🍪 Sessão capturada: {total_saved} cookies salvos ({len(gupy_cookie_names)} da Gupy: {gupy_cookie_names[:8]})")
                ctx.close()

            if job_id is not None:
                ans = input("Você concluiu a candidatura dessa vaga? [s=sim (marcar aplicada) / r=re-tentar IA / n=manter pausada]: ").strip().lower()
                if ans in ("s", "sim", "y", "yes"):
                    db.update_job_status(job_id, JobStatus.APPLIED_BROWSER, notes="Concluída manualmente no noVNC.", mark_applied=True)
                    print(f"✅ Vaga #{job_id} marcada como APLICADA_PORTAL.")
                elif ans in ("r", "retry"):
                    db.update_job_status(job_id, JobStatus.READY_TO_APPLY, notes="Recolocada na fila após validação manual no noVNC.")
                    print(f"🔁 Vaga #{job_id} recolocada na fila da IA.")
            elif args.command == "browser-login" and "gupy.io" in target_url.lower():
                with db._connect() as conn:
                    cur = conn.execute(
                        "UPDATE jobs SET status = ?, notes = ? "
                        "WHERE status = ? AND lower(apply_url) LIKE '%.gupy.io%'",
                        (
                            JobStatus.READY_TO_APPLY.value,
                            "Recolocada na fila automaticamente após login na Gupy.",
                            JobStatus.WAITING_HUMAN.value,
                        ),
                    )
                    if cur.rowcount:
                        print(f"🔁 {cur.rowcount} vagas da Gupy recolocadas na fila automaticamente!")
        finally:
            set_manual_control(settings.data_dir, False)
            print("▶️ Sessão salva e automação da IA LIBERADA novamente!")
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

    if args.command == "apply-url":
        import hashlib
        from urllib.parse import urlparse
        from .models import ApplyChannel, JobStatus

        url = str(args.url).strip()
        host = (urlparse(url).netloc or "").split(".")[0].replace("-", " ").title() or "Empresa"
        slug_title = urlparse(url).path.rstrip("/").split("/")[-1].replace("-", " ").title()
        posting = JobPosting(
            external_id="manual_" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:16],
            source="manual_url",
            title=args.title.strip() or slug_title or f"Vaga em {host}",
            company=args.company.strip() or host,
            location="Brasil / Remoto",
            url=url,
            apply_url=url,
            description=f"Vaga enviada manualmente para análise e candidatura: {args.title or slug_title} ({host}) {url}",
            apply_channel=ApplyChannel.EXTERNAL_LINK,
        )
        job_id, is_new = orch.db.upsert_job(posting)
        ev, status = orch.matcher.evaluate(posting)
        if status == JobStatus.REJECTED:
            # Allow manual URL to proceed to live page re-validation unless strictly PJ
            status = JobStatus.READY_TO_APPLY
        orch.db.save_evaluation(job_id, ev, status)
        tailored = orch.tailor.tailor_for_job(posting, ev, job_id=job_id)
        orch.db.save_resume_artifact(job_id, tailored.pdf_path, tailored.custom_pitch)
        row = orch.db.get_job(job_id)
        if row and status == JobStatus.READY_TO_APPLY:
            import time
            from .browser_lock import clear_stale_chromium_locks, has_live_chromium_process, set_manual_control

            set_manual_control(settings.data_dir, True, f"apply-url {url[:80]}")
            try:
                for _ in range(20):
                    if not has_live_chromium_process():
                        clear_stale_chromium_locks(settings.browser_profile_dir)
                        break
                    time.sleep(1.5)
                final_st = orch.browser_applier.apply(row, allow_during_manual_lock=True)
            finally:
                set_manual_control(settings.data_dir, False)
        else:
            final_st = status
        updated = orch.db.get_job(job_id)
        print(
            json.dumps(
                {
                    "job_id": job_id,
                    "is_new": is_new,
                    "title": updated["title"] if updated else posting.title,
                    "status": final_st.value,
                    "notes": updated["notes"] if updated else "",
                    "resume_pdf": tailored.pdf_path,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return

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

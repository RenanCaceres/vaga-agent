from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..browser_lock import (
    BROWSER_PROFILE_LOCK,
    clear_stale_chromium_locks,
    is_manual_control_active,
    restore_browser_session_state,
    save_browser_session_state,
)
from ..config import Settings
from ..database import Database
from ..email_service import EmailService
from ..models import ContractType, JobStatus, WorkMode
from ..qa_manager import (
    QAManager,
    clean_question_label,
    is_third_party_or_conditional_followup,
    match_options_from_answer,
    normalize_question,
)
from ..telegram_service import TelegramService

logger = logging.getLogger(__name__)

# Real security/anti-bot gates ONLY: if ANY appear visibly, immediately PAUSE — NEVER bypass!
CAPTCHA_TEXT_SIGNALS = (
    "verify you are human",
    "verifique se você é humano",
    "não sou um robô",
    "i'm not a robot",
    "checking if the site connection is secure",
    "um momento…",
    "just a moment...",
    "attention required! | cloudflare",
)

CAPTCHA_HTML_WIDGET_SIGNALS = (
    "recaptcha/api2/anchor",
    "recaptcha/api2/bframe",
    "hcaptcha.com/captcha",
    "challenges.cloudflare.com/cdn-cgi/challenge-platform",
    "id=\"challenge-running\"",
    "id='challenge-running'",
    "id=\"cf-challenge-running\"",
    "class=\"cf-turnstile\"",
    "class='cf-turnstile'",
    "class=\"g-recaptcha\"",
    "class='g-recaptcha'",
)

LOGIN_WALL_SIGNALS = (
    "faça login para continuar",
    "faça seu login",
    "sign in to apply",
    "create an account or sign in",
    "entre ou crie uma conta",
    "ready to take the next step?",
    "entre na sua conta",
    "entrar com sua conta",
    "digite sua senha",
    "digite o código enviado",
    "enter the verification code",
    "autenticação em dois fatores",
    "two-factor authentication",
    "acesse sua conta gupy",
    "entrar sem senha",
    "esqueceu a senha?",
    "continuar com o google",
    "continue with google",
)

LOGIN_WALL_URL_HOSTS = (
    "login.gupy.io",
    "secure.indeed.com",
    "accounts.google.com",
)

LOGIN_WALL_URL_PATH_RE = re.compile(
    r"/(?:candidates/signin|login|signin|sign-in|auth|oauth|account/login)(?:/|$)",
    re.IGNORECASE,
)

FORM_VALIDATION_ERROR_SIGNALS = (
    "campo obrigatório",
    "este campo é obrigatório",
    "preencha este campo",
    "required field",
    "this field is required",
    "please fill out",
)

# Active test screens (e.g., Gupy unlocked tests AFTER registration):
# The agent STOPS immediately so Renan receives the official email and completes tests personally!
ACTIVE_TEST_SCREEN_SIGNALS = (
    "iniciar teste",
    "começar teste",
    "responder teste",
    "questão 1 de",
    "tempo restante para responder",
    "iniciar mapeamento",
    "iniciar prova",
)

GUPY_SUCCESS_SIGNALS = (
    "candidatura enviada",
    "você se candidatou",
    "você já se candidatou",
    "acompanhar candidatura",
    "cadastro concluído",
    "inscrição realizada com sucesso",
    "obrigado por se candidatar",
)

GENERIC_SUBMISSION_SUCCESS_SIGNALS = GUPY_SUCCESS_SIGNALS + (
    "candidatura recebida",
    "recebemos sua candidatura",
    "candidatura concluída",
    "inscrição confirmada",
    "enviado com sucesso",
    "application submitted",
    "application received",
    "thank you for applying",
    "thanks for applying",
)


def detect_human_gate(page_text: str, page_html: str, page_url: str = "") -> str | None:
    low_html = (page_html or "").lower()
    low_text = (page_text or "").lower()
    low_url = (page_url or "").lower()
    for sig in CAPTCHA_TEXT_SIGNALS:
        if sig in low_text:
            return f"Detectado CAPTCHA / desafio anti-bot ({sig}). Pausado sem burlar."
    for sig in CAPTCHA_HTML_WIDGET_SIGNALS:
        if sig in low_html:
            return f"Detectado CAPTCHA / desafio anti-bot ({sig}). Pausado sem burlar."
    if re.search(r"<iframe[^>]+(?:challenges\.cloudflare\.com|hcaptcha\.com|recaptcha/api2)", low_html):
        return "Detectado CAPTCHA / desafio anti-bot (iframe ativo). Pausado sem burlar."

    parsed = urlparse(low_url) if low_url else None
    host = (parsed.netloc or "") if parsed else ""
    path = (parsed.path or "") if parsed else ""
    if any(h in host for h in LOGIN_WALL_URL_HOSTS) or LOGIN_WALL_URL_PATH_RE.search(path):
        if "gupy.io" in host or "/candidates/signin" in path:
            return "Portal exige login/sessão Gupy ativa (/candidates/signin). Rode `browser-login --url https://softexpert.gupy.io/candidates/signin` no noVNC."
        return f"Portal redirecionou para tela de login/autenticação ({host or path}). Abra no noVNC para logar ou conclua no navegador."
    if 'id="button-signin"' in low_html:
        return "Portal Gupy pediu login na conta de candidato. Autentique no noVNC."
    for sig in LOGIN_WALL_SIGNALS:
        if sig in low_text:
            return f"Portal exige login/2FA manual ({sig}). Abra o noVNC para autenticar sua sessão."
    return None


def detect_active_test_screen(page_text: str) -> str | None:
    """Detects when a portal actually starts an interactive test (NOT merely listing stages in a job description)."""
    low_text = (page_text or "").lower()
    for sig in ACTIVE_TEST_SCREEN_SIGNALS:
        if sig in low_text:
            return sig
    return None


class BrowserApplier:
    """
    Persistent-profile Chromium worker (Playwright) running on Renan's own Home Server & IP.

    Supports:
    - Gupy (`*.gupy.io/jobs/...`): registration-only mode! Uses Renan's manually logged-in session
      (authenticated once via noVNC), clicks "Candidatar-se", attaches tailored PDF, fills additional
      questions via QAManager (or emails #Q<id> if unknown), submits registration, and STOPS immediately
      before any test so Gupy emails Renan about pending tests.
    - Standard external forms (Greenhouse, Lever, Ashby, Tally, Google Forms, Typeform, career sites).

    Strict compliance & safety:
    - NEVER automates logged-in LinkedIn clicks/applications (protects account).
    - NEVER bypasses CAPTCHA, Cloudflare Turnstile, 2FA, or expired logins: pauses cleanly + alerts Renan.
    - NEVER touches/guesses behavioral, logic, cultural-fit, or language tests.
    """

    def __init__(
        self,
        settings: Settings,
        db: Database,
        qa_manager: QAManager,
        email_service: EmailService,
        telegram_service: TelegramService | None = None,
        matcher: Any | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.qa = qa_manager
        self.email = email_service
        self.telegram = telegram_service
        self.matcher = matcher

    def apply(self, job_row: dict[str, Any], allow_during_manual_lock: bool = False) -> JobStatus:
        job_id = int(job_row["id"])
        apply_url = (job_row.get("apply_url") or job_row.get("url") or "").strip()
        pdf_path_str = (job_row.get("resume_pdf_path") or "").strip()

        # Defense-in-depth: NEVER auto-apply for PJ jobs
        if job_row.get("contract_type") == ContractType.PJ.value:
            self.db.update_job_status(
                job_id,
                JobStatus.PJ_MANUAL_REVIEW,
                notes="Bloqueio de segurança: vaga PJ separada para sua análise manual.",
            )
            return JobStatus.PJ_MANUAL_REVIEW

        # Respect manual noVNC lock so the daemon NEVER fights the user over Chromium!
        if not allow_during_manual_lock and is_manual_control_active(self.settings.data_dir):
            logger.info("BrowserApplier paused for job #%d (MANUAL_CONTROL.lock active — user controlling noVNC)", job_id)
            return JobStatus.READY_TO_APPLY

        # Non-HTTP pseudo-URLs (e.g., WhatsApp text-only messages without web link)
        if not apply_url.lower().startswith(("http://", "https://")):
            self.db.update_job_status(
                job_id,
                JobStatus.WAITING_HUMAN,
                notes="Vaga sem link web externo (consulte a mensagem original no WhatsApp; PDF pronto).",
            )
            return JobStatus.WAITING_HUMAN

        # Protect LinkedIn account: never run automated browser clicks on linkedin.com
        if "linkedin.com" in apply_url.lower():
            note = (
                "Link direto do LinkedIn sem formulário externo ou e-mail de recrutador. "
                "Currículo PDF sob medida pronto para aplicação segura manual (proteção da conta)."
            )
            self.db.update_job_status(job_id, JobStatus.WAITING_HUMAN, notes=note)
            return JobStatus.WAITING_HUMAN

        if not self.settings.auto_apply_browser and not self.settings.dry_run:
            self.db.update_job_status(
                job_id,
                JobStatus.WAITING_HUMAN,
                notes=f"AUTO_APPLY_BROWSER=false — currículo pronto ({Path(pdf_path_str).name if pdf_path_str else 'PDF'}) para envio rápido no link.",
            )
            return JobStatus.WAITING_HUMAN

        applied_today = self.db.count_applied_today(JobStatus.APPLIED_BROWSER, tz_name=self.settings.timezone)
        if applied_today >= self.settings.max_browser_applications_per_day:
            self.db.update_job_status(
                job_id,
                JobStatus.READY_TO_APPLY,
                notes=f"Limite diário de portais ({self.settings.max_browser_applications_per_day}) atingido.",
            )
            return JobStatus.READY_TO_APPLY

        if self.settings.dry_run and not self.settings.auto_apply_browser:
            self.db.update_job_status(
                job_id,
                JobStatus.SIMULATED_DRY_RUN,
                notes=f"[DRY_RUN] Preencheria formulário em {apply_url} com {Path(pdf_path_str).name if pdf_path_str else 'PDF'}",
                mark_applied=True,
            )
            return JobStatus.SIMULATED_DRY_RUN

        try:
            from playwright.sync_api import sync_playwright  # type: ignore
        except ImportError:
            self.db.update_job_status(
                job_id,
                JobStatus.WAITING_HUMAN,
                notes="Playwright não instalado neste ambiente (use Docker). Currículo PDF pronto para envio manual.",
            )
            return JobStatus.WAITING_HUMAN

        return self._run_playwright_fill(sync_playwright, job_row, apply_url, pdf_path_str)

    def _run_playwright_fill(
        self,
        sync_playwright: Any,
        job_row: dict[str, Any],
        apply_url: str,
        pdf_path_str: str,
    ) -> JobStatus:
        job_id = int(job_row["id"])
        contract = self._parse_contract(job_row.get("contract_type"))
        work_mode = self._parse_work_mode(job_row.get("work_mode"))
        self.settings.browser_profile_dir.mkdir(parents=True, exist_ok=True)
        is_gupy = ".gupy.io" in apply_url.lower()

        try:
            with BROWSER_PROFILE_LOCK:
                clear_stale_chromium_locks(self.settings.browser_profile_dir)
                with sync_playwright() as p:
                    context = p.chromium.launch_persistent_context(
                        user_data_dir=str(self.settings.browser_profile_dir),
                        headless=self.settings.browser_headless,
                        viewport={"width": 1366, "height": 860},
                        locale="pt-BR",
                    )
                    # Restore session-only cookies (expires=-1) saved during `browser-login`!
                    restore_browser_session_state(context, self.settings.data_dir)
                    page = context.new_page()
                    page.set_default_timeout(30000)
                    nav_resp = page.goto(apply_url, wait_until="domcontentloaded", timeout=35000)
                    if nav_resp is not None and nav_resp.status in (404, 410):
                        reason_404 = f"Link da vaga retornou HTTP {nav_resp.status} (página/vaga não existe mais)."
                        logger.info("Job #%d disqualified by HTTP %d at %s", job_id, nav_resp.status, apply_url)
                        self.db.update_job_status(job_id, JobStatus.REJECTED, notes=reason_404)
                        context.close()
                        return JobStatus.REJECTED
                    if is_gupy:
                        self._wait_for_gupy_hydration(page, timeout_ms=35000)
                    else:
                        page.wait_for_timeout(2500)

                    self._dismiss_cookie_banner(page)
                    self._enrich_job_title_if_generic(page, job_row)

                    # LIVE PAGE RE-VALIDATION: before clicking or bothering the user, check if the
                    # full loaded page reveals Presencial/Híbrido in another city (e.g. RJ/SP), closed job,
                    # PJ-only, exclusive PCD, or dynamically learned rejection rules!
                    if self.matcher is not None:
                        live_text = page.inner_text("body") if page.locator("body").count() else ""
                        if not (is_gupy and self._is_gupy_still_loading(live_text)):
                            disq_status, disq_reason = self.matcher.check_live_page_disqualification(
                                live_text,
                                page.url or apply_url,
                                job_title=str(job_row.get("title") or ""),
                            )
                            if disq_status is not None:
                                logger.info(
                                    "Live page re-validation disqualified job #%d (%s): %s",
                                    job_id,
                                    disq_status.value,
                                    disq_reason,
                                )
                                self.db.update_job_status(job_id, disq_status, notes=disq_reason)
                                if disq_status == JobStatus.PJ_MANUAL_REVIEW and self.telegram and self.telegram.is_configured:
                                    self.telegram.send_text(
                                        f"⚠️ Vaga PJ detectada na página (NÃO aplicada):\n"
                                        f"{job_row['title']} — {job_row['company']}\nLink: {apply_url}"
                                    )
                                context.close()
                                return disq_status

                    if is_gupy:
                        status = self._run_gupy_registration(page, job_row, apply_url, pdf_path_str, contract, work_mode)
                    else:
                        status = self._run_generic_form(page, job_row, apply_url, pdf_path_str, contract, work_mode)

                    # Persist any refreshed rolling session cookies before closing Chromium
                    try:
                        save_browser_session_state(context, self.settings.data_dir)
                    except Exception:
                        pass
                    context.close()
                    return status

        except Exception as exc:
            logger.exception("BrowserApplier error on job #%d", job_id)
            self.db.update_job_status(job_id, JobStatus.WAITING_HUMAN, notes=f"Erro ao abrir portal: {exc}")
            return JobStatus.WAITING_HUMAN

    def _wait_for_gupy_hydration(self, page: Any, timeout_ms: int = 35000) -> None:
        """Waits for Gupy's heavy React/Next.js SPA to finish hydrating past the initial blue spinner."""
        try:
            page.wait_for_selector(
                'h1, h2, form, input[type="email"], input[type="text"], '
                'button:has-text("Candidatar-se"), a:has-text("Candidatar-se"), '
                'button:has-text("Responder agora"), button:has-text("Enviar candidatura"), '
                'button:has-text("Continuar")',
                timeout=timeout_ms,
            )
        except Exception:
            pass
        page.wait_for_timeout(2000)

    def _is_gupy_still_loading(self, page_text: str) -> bool:
        """Detects when Gupy is still stuck on its blue spinner (only cookie banner text visible)."""
        cleaned = re.sub(
            r"ao clicar em.*?privacidade|rejeitar todos|aceitar cookies|configurar cookies",
            "",
            page_text or "",
            flags=re.IGNORECASE | re.DOTALL,
        )
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        return len(cleaned) < 60

    def _run_gupy_registration(
        self,
        page: Any,
        job_row: dict[str, Any],
        apply_url: str,
        pdf_path_str: str,
        contract: ContractType,
        work_mode: WorkMode,
    ) -> JobStatus:
        """
        Gupy registration-only flow:
        Clicks 'Candidatar-se para a vaga', uploads tailored PDF, fills additional/personalized questions
        (asking via Telegram + memorizing in SQLite if any question is new), submits registration,
        and STOPS right before any tests (so Gupy notifies Renan by email).
        """
        job_id = int(job_row["id"])
        page_text = page.inner_text("body") if page.locator("body").count() else ""
        page_html = page.content()

        # If Gupy is still on the blue spinner, retry silently next cycle without spamming Telegram!
        if self._is_gupy_still_loading(page_text):
            logger.info("Gupy job #%d still on loading spinner after 35s; will retry silently next cycle.", job_id)
            self.db.update_job_status(
                job_id,
                JobStatus.READY_TO_APPLY,
                notes="Gupy ainda carregando (SPA lenta) — tentará novamente no próximo ciclo.",
            )
            return JobStatus.READY_TO_APPLY

        low_text = page_text.lower()
        # Closed / expired Gupy vacancy -> silently mark DESCARTADA
        if any(
            sig in low_text
            for sig in (
                "vaga encerrada",
                "inscrições encerradas",
                "esta vaga não está mais disponível",
                "vaga não encontrada",
                "página não encontrada",
            )
        ):
            self.db.update_job_status(job_id, JobStatus.REJECTED, notes="Vaga encerrada/indisponível na Gupy.")
            return JobStatus.REJECTED

        gate = detect_human_gate(page_text, page_html, page.url or apply_url)
        if gate:
            return self._pause_for_human(page, job_row, apply_url, gate, pdf_path_str)

        if any(sig in low_text for sig in ("você já se candidatou", "acompanhar candidatura")):
            self.db.update_job_status(
                job_id,
                JobStatus.APPLIED_BROWSER,
                notes="Candidatura já registrada na Gupy (verifique seu e-mail para eventuais testes).",
                mark_applied=True,
            )
            return JobStatus.APPLIED_BROWSER

        # Step 1: Click Gupy apply CTA on job landing page (if not already on Candidatura rápida form)
        has_quick_form = page.locator('input[type="email"], input[name*="cpf"], input[type="tel"]').count() > 0
        apply_cta = page.locator(
            'button:has-text("Candidatar-se para a vaga"), a:has-text("Candidatar-se para a vaga"), '
            'button:has-text("Candidatar-se"), a:has-text("Candidatar-se")'
        )
        if not has_quick_form and apply_cta.count() > 0 and apply_cta.first.is_visible():
            apply_cta.first.click()
            self._wait_for_gupy_hydration(page, timeout_ms=20000)
            self._dismiss_cookie_banner(page)

        # Step 2: Walk through registration steps (Interstitial "Responder agora" / Perguntas criadas pela empresa / Currículo / Finalizar), max 10 steps
        last_state_sig: tuple[str, int] | None = None
        stuck_repeats = 0
        for step_num in range(1, 11):
            self._dismiss_cookie_banner(page)
            body_text = page.inner_text("body") if page.locator("body").count() else ""
            body_html = page.content()

            gate = detect_human_gate(body_text, body_html, page.url or apply_url)
            if gate:
                return self._pause_for_human(page, job_row, apply_url, gate, pdf_path_str)

            # Check if registration succeeded OR Gupy moved to tests -> STOP immediately and celebrate!
            low_body = body_text.lower()
            test_hit = detect_active_test_screen(body_text)
            if any(sig in low_body for sig in GUPY_SUCCESS_SIGNALS) or test_hit:
                note = (
                    "Candidatura registrada na Gupy! "
                    + (
                        f"Etapa seguinte possui teste ({test_hit}) — parado com segurança; confira seu e-mail da Gupy para fazer o teste."
                        if test_hit
                        else "Se houver testes adicionais, a Gupy enviará notificação no seu e-mail."
                    )
                )
                self.db.update_job_status(job_id, JobStatus.APPLIED_BROWSER, notes=note, mark_applied=True)
                if self.telegram:
                    self.telegram.send_text(
                        f"✅ Candidatura registrada na Gupy: {job_row['title']} ({job_row['company']})\n"
                        f"📩 Fique de olho no seu e-mail para eventuais testes pendentes.\nLink: {apply_url}"
                    )
                return JobStatus.APPLIED_BROWSER

            # Upload tailored resume PDF if resume upload input is visible
            self._upload_pdf_if_present(page, job_id, pdf_path_str)

            # Fill inputs, textareas, selects, radios, checkbox question groups, comboboxes & terms with QAManager
            missing = self._fill_visible_fields(page, job_id, contract, work_mode, is_gupy=True)
            if missing:
                return self._pause_for_unknown_question(job_row, apply_url, missing[0])

            # Check for finalization vs next-step button:
            # 1. Gupy's final optional upsell modal ("Apresente-se! Opcional") has
            #    button#dialog-give-up-personalization-step ("Finalizar candidatura"),
            #    which skips the optional 3-minute pitch and SUBMITS the application!
            chosen_btn = None
            giveup_opt_btn = page.locator('button#dialog-give-up-personalization-step')
            if giveup_opt_btn.count() > 0:
                try:
                    if giveup_opt_btn.first.is_visible() and not giveup_opt_btn.first.is_disabled():
                        chosen_btn = giveup_opt_btn.first
                except Exception:
                    pass

            # 2. Other active modal dialogs (e.g., Radix/MUI confirmation dialogs)
            if chosen_btn is None:
                dialog_btn = page.locator(
                    '[role="dialog"] button:visible, [role="alertdialog"] button:visible'
                )
                if dialog_btn.count() > 0:
                    dialog_priority = ("finalizar candidatura", "responder", "continuar", "salvar", "avançar", "confirmar", "enviar")
                    best_rank = 999
                    for di in range(min(dialog_btn.count(), 8)):
                        dbtn = dialog_btn.nth(di)
                        try:
                            if not dbtn.is_visible() or dbtn.is_disabled():
                                continue
                            dtxt = (dbtn.inner_text() or "").strip().lower()
                            if any(bad in dtxt for bad in ("desistir", "cancelar", "sair", "fechar", "voltar")):
                                continue
                            for r_idx, kw in enumerate(dialog_priority):
                                if kw in dtxt and r_idx < best_rank:
                                    best_rank = r_idx
                                    chosen_btn = dbtn
                                    break
                        except Exception:
                            continue

            # 3. Standard Gupy step CTA buttons (Responder agora / Finalizar / Salvar e continuar / etc.)
            if chosen_btn is None:
                btn_selector = (
                    'button:has-text("Responder agora"), a:has-text("Responder agora"), '
                    'button:has-text("Finalizar candidatura"), '
                    'button:has-text("Enviar candidatura"), '
                    'button:has-text("Enviar respostas"), button:has-text("Confirmar e enviar"), '
                    'button:has-text("Concluir cadastro"), button:has-text("Salvar e continuar"), '
                    'button:has-text("Salvar e avançar"), button:has-text("Próxima etapa"), '
                    'button:has-text("Próxima"), button:has-text("Avançar"), button:has-text("Continuar"), '
                    'button:has-text("Candidatar-se"), button[type="submit"]:not(#button-signin)'
                )
                final_btn = page.locator(btn_selector)
                for bi in range(min(final_btn.count(), 10)):
                    cand = final_btn.nth(bi)
                    try:
                        if cand.is_visible() and not cand.is_disabled():
                            chosen_btn = cand
                            break
                    except Exception:
                        continue
            if chosen_btn is None:
                break

            btn_label = (chosen_btn.inner_text() or "").strip()
            if self.settings.dry_run:
                shot = self.settings.screenshots_dir / f"job_{job_id}_gupy_dryrun.png"
                page.screenshot(path=str(shot), full_page=False)
                self.db.update_job_status(
                    job_id,
                    JobStatus.SIMULATED_DRY_RUN,
                    notes=f"[DRY_RUN Gupy] Pronto no passo {step_num} (botão '{btn_label}', screenshot: {shot.name}).",
                    mark_applied=True,
                )
                return JobStatus.SIMULATED_DRY_RUN

            cur_state_sig = (page.url or "", hash(body_text[:2500]))
            try:
                chosen_btn.scroll_into_view_if_needed(timeout=4000)
                page.wait_for_timeout(200)
                chosen_btn.click(timeout=8000)
            except Exception as click_exc:
                # Re-dismiss cookie banner/toast if it occluded the bottom button and retry once!
                logger.info("Gupy button '%s' on job #%d intercepted (%s); dismissing overlays and retrying.", btn_label, job_id, click_exc)
                self._dismiss_cookie_banner(page)
                page.wait_for_timeout(400)
                try:
                    chosen_btn.scroll_into_view_if_needed(timeout=4000)
                    chosen_btn.click(timeout=8000)
                except Exception as click_exc2:
                    logger.info("Gupy button '%s' on job #%d still not clickable: %s", btn_label, job_id, click_exc2)
                    break

            self._wait_for_gupy_hydration(page, timeout_ms=15000)
            self._dismiss_cookie_banner(page)

            # Smart `Campo obrigatório` recovery: if Gupy flagged a required question we somehow missed,
            # extract that exact question & route it to Telegram #Q instead of failing with a vague alert!
            after_text = page.inner_text("body") if page.locator("body").count() else ""
            if any(err in after_text.lower() for err in FORM_VALIDATION_ERROR_SIGNALS):
                missing_retry = self._fill_visible_fields(page, job_id, contract, work_mode, is_gupy=True)
                if missing_retry:
                    return self._pause_for_unknown_question(job_row, apply_url, missing_retry[0])
                recovered = self._extract_required_error_question(page)
                if recovered is not None:
                    return self._pause_for_unknown_question(job_row, apply_url, recovered)

            after_state_sig = (page.url or "", hash(after_text[:2500]))
            if after_state_sig == cur_state_sig or after_state_sig == last_state_sig:
                stuck_repeats += 1
                if stuck_repeats >= 2:
                    logger.info("Gupy job #%d did not advance after 2 attempts on %s; pausing.", job_id, page.url)
                    break
            else:
                stuck_repeats = 0
            last_state_sig = after_state_sig

        # Final post-loop confirmation check
        end_text = (page.inner_text("body") if page.locator("body").count() else "").lower()
        if any(sig in end_text for sig in GUPY_SUCCESS_SIGNALS) or detect_active_test_screen(end_text):
            self.db.update_job_status(
                job_id,
                JobStatus.APPLIED_BROWSER,
                notes="Candidatura registrada na Gupy! Confira seu e-mail para eventuais testes.",
                mark_applied=True,
            )
            return JobStatus.APPLIED_BROWSER

        return self._pause_for_human(
            page,
            job_row,
            apply_url,
            "A etapa da Gupy pediu interação extra (ex.: campo customizado ou validação). Abra no noVNC para concluir.",
            pdf_path_str,
        )

    def _get_apply_cta_labels(self) -> list[str]:
        """Combines built-in Apply CTA button labels with dynamically learned button texts from SQLite."""
        defaults = [
            "Candidatar-me",
            "Candidatar-se para a vaga",
            "Candidatar-se",
            "Quero me candidatar",
            "Aplicar para esta vaga",
            "Aplicar para a vaga",
            "Aplicar agora",
            "Continuar inscrição",
            "Enviar inscrição",
            "Finalizar inscrição",
            "Concluir inscrição",
            "Inscrever-me",
            "Inscrever-se",
            "Enviar candidatura",
            "Finalizar candidatura",
            "Apply now",
            "Easy Apply",
        ]
        learned: list[str] = []
        try:
            for r in self.db.list_learned_rules("apply_button_text"):
                val = str(r.get("rule_value") or "").strip()
                if val and val.lower() not in [d.lower() for d in defaults + learned]:
                    learned.append(val)
        except Exception:
            pass
        return learned + defaults

    def _find_visible_apply_cta(self, page: Any) -> Any | None:
        """Finds a visible <button>, <a>, or [role=button] matching built-in or learned apply CTA labels."""
        for label in self._get_apply_cta_labels():
            safe = label.replace('"', "")
            loc = page.locator(
                f'button:has-text("{safe}"), a:has-text("{safe}"), '
                f'[role="button"]:has-text("{safe}"), input[type="submit"][value*="{safe}" i]'
            )
            for i in range(min(loc.count(), 6)):
                cand = loc.nth(i)
                try:
                    if not cand.is_visible() or cand.is_disabled():
                        continue
                    txt = (cand.inner_text() or cand.get_attribute("value") or "").strip()
                    low = txt.lower()
                    # Avoid clicking nav search/login/share buttons or unrelated cards when exact CTA exists
                    if len(txt) > 55 or any(bad in low for bad in ("achar vagas", "buscar", "pesquisar", "anunciar", "cadastrar cv", "login")):
                        continue
                    return cand
                except Exception:
                    continue
        return None

    def _run_generic_form(
        self,
        page: Any,
        job_row: dict[str, Any],
        apply_url: str,
        pdf_path_str: str,
        contract: ContractType,
        work_mode: WorkMode,
    ) -> JobStatus:
        job_id = int(job_row["id"])
        page_html = page.content()
        page_text = page.inner_text("body") if page.locator("body").count() else ""

        gate_reason = detect_human_gate(page_text, page_html, page.url or apply_url)
        if gate_reason:
            return self._pause_for_human(page, job_row, apply_url, gate_reason, pdf_path_str)

        test_screen = detect_active_test_screen(page_text)
        if test_screen:
            return self._pause_for_human(
                page,
                job_row,
                apply_url,
                f"Portal iniciou teste interativo ({test_screen}) antes da candidatura. Pausado para você fazer.",
                pdf_path_str,
            )

        # If this is a job landing page (like InfoJobs / TrilhaDev / Catho) without visible form inputs yet,
        # look for an Apply CTA button (`CANDIDATAR-ME`, `Candidatar-se`, or learned button text) and click it!
        has_form_inputs = page.locator('input[type="file"], input[type="email"], textarea').count() > 0
        if not has_form_inputs:
            cta = self._find_visible_apply_cta(page)
            if cta is not None:
                try:
                    cta.click(timeout=5000)
                    page.wait_for_timeout(3000)
                    self._dismiss_cookie_banner(page)
                except Exception as exc:
                    logger.debug("Apply CTA click on job #%d failed: %s", job_id, exc)
                # Re-check gate/login wall after clicking Apply CTA (e.g., InfoJobs login screen!)
                after_cta_text = page.inner_text("body") if page.locator("body").count() else ""
                after_cta_html = page.content()
                gate_cta = detect_human_gate(after_cta_text, after_cta_html, page.url or apply_url)
                if gate_cta:
                    return self._pause_for_human(page, job_row, page.url or apply_url, gate_cta, pdf_path_str)
                if any(sig in after_cta_text.lower() for sig in GUPY_SUCCESS_SIGNALS):
                    self.db.update_job_status(
                        job_id,
                        JobStatus.APPLIED_BROWSER,
                        notes=f"Candidatura enviada via Chromium em {page.url or apply_url}",
                        mark_applied=True,
                    )
                    return JobStatus.APPLIED_BROWSER

        # Walk through up to 5 steps on external multi-step forms (e.g., InHire, Greenhouse, Lever, Ashby, Tally)
        total_filled = 0
        any_upload = False
        for step_num in range(1, 6):
            self._dismiss_cookie_banner(page)
            cur_url = page.url or apply_url
            cur_text = page.inner_text("body") if page.locator("body").count() else ""
            cur_html = page.content()

            gate_step = detect_human_gate(cur_text, cur_html, cur_url)
            if gate_step:
                return self._pause_for_human(page, job_row, cur_url, gate_step, pdf_path_str)

            test_step = detect_active_test_screen(cur_text)
            if test_step:
                return self._pause_for_human(
                    page,
                    job_row,
                    cur_url,
                    f"Portal iniciou teste interativo ({test_step}) antes da candidatura. Pausado para você fazer.",
                    pdf_path_str,
                )

            if step_num > 1 and any(sig in cur_text.lower() for sig in GENERIC_SUBMISSION_SUCCESS_SIGNALS):
                self.db.update_job_status(
                    job_id,
                    JobStatus.APPLIED_BROWSER,
                    notes=f"Formulário enviado e confirmado via Chromium ({total_filled} campos, PDF={'sim' if any_upload else 'não'}) em {cur_url}",
                    mark_applied=True,
                )
                if self.telegram and self.telegram.is_configured:
                    self.telegram.send_text(
                        f"✅ Candidatura enviada via portal: {job_row['title']} ({job_row['company']})\nLink: {cur_url}"
                    )
                return JobStatus.APPLIED_BROWSER

            did_upload = self._upload_pdf_if_present(page, job_id, pdf_path_str)
            any_upload = any_upload or did_upload
            missing, filled_count = self._fill_visible_fields_with_count(page, job_id, contract, work_mode)
            total_filled += filled_count
            if missing:
                return self._pause_for_unknown_question(job_row, cur_url, missing[0])

            gate_after = detect_human_gate(page.inner_text("body"), page.content(), page.url or apply_url)
            if gate_after:
                return self._pause_for_human(page, job_row, page.url or apply_url, gate_after, pdf_path_str)

            if self.settings.dry_run:
                shot = self.settings.screenshots_dir / f"job_{job_id}_dryrun.png"
                page.screenshot(path=str(shot), full_page=False)
                self.db.update_job_status(
                    job_id,
                    JobStatus.SIMULATED_DRY_RUN,
                    notes=f"[DRY_RUN] Formulário preenchido no passo {step_num} sem clicar em enviar (screenshot: {shot.name}).",
                    mark_applied=True,
                )
                return JobStatus.SIMULATED_DRY_RUN

            # Only submit/advance when we actually filled >= 1 form field or uploaded a resume PDF (never click a page search bar!)
            if total_filled == 0 and not any_upload:
                break

            submit_btn = self._find_visible_apply_cta(page)
            if submit_btn is None:
                cand_sub = page.locator(
                    'button[type="submit"]:not(:has-text("Buscar")):not(:has-text("Achar")):not(:has-text("Pesquisar")), '
                    'button:has-text("Enviar"), button:has-text("Avançar"), button:has-text("Continuar"), button:has-text("Submit")'
                )
                for si in range(min(cand_sub.count(), 6)):
                    cand = cand_sub.nth(si)
                    try:
                        if cand.is_visible() and not cand.is_disabled():
                            submit_btn = cand
                            break
                    except Exception:
                        continue

            if submit_btn is None:
                break

            prev_sig = (cur_url, hash(cur_text[:2000]))
            try:
                submit_btn.scroll_into_view_if_needed(timeout=4000)
                submit_btn.click(timeout=8000)
            except Exception as exc:
                logger.info("Generic submit button on job #%d not clickable: %s", job_id, exc)
                break
            page.wait_for_timeout(3500)

            after_url = page.url or apply_url
            after_text = page.inner_text("body") if page.locator("body").count() else ""
            after_html = page.content()

            # NEVER blindly mark APLICADA_PORTAL if clicking submit led to a login wall, 2FA, or CAPTCHA!
            gate_post = detect_human_gate(after_text, after_html, after_url)
            if gate_post:
                return self._pause_for_human(page, job_row, after_url, gate_post, pdf_path_str)

            low_after = after_text.lower()
            has_success_banner = any(sig in low_after for sig in GENERIC_SUBMISSION_SUCCESS_SIGNALS)
            remaining_inputs = page.locator('input[type="file"], input[type="email"], input[type="text"], textarea').count()
            if has_success_banner:
                self.db.update_job_status(
                    job_id,
                    JobStatus.APPLIED_BROWSER,
                    notes=f"Formulário enviado e confirmado via Chromium ({total_filled} campos, PDF={'sim' if any_upload else 'não'}) em {after_url}",
                    mark_applied=True,
                )
                if self.telegram and self.telegram.is_configured:
                    self.telegram.send_text(
                        f"✅ Candidatura enviada via portal: {job_row['title']} ({job_row['company']})\nLink: {after_url}"
                    )
                return JobStatus.APPLIED_BROWSER

            if any(err in low_after for err in FORM_VALIDATION_ERROR_SIGNALS):
                return self._pause_for_human(
                    page,
                    job_row,
                    after_url,
                    "Formulário exibiu campo obrigatório pendente após clique em enviar; pausado para você concluir.",
                    pdf_path_str,
                )

            if remaining_inputs == 0 and (after_url != cur_url or hash(after_text[:2000]) != prev_sig[1]):
                self.db.update_job_status(
                    job_id,
                    JobStatus.APPLIED_BROWSER,
                    notes=f"Formulário enviado e confirmado via Chromium ({total_filled} campos, PDF={'sim' if any_upload else 'não'}) em {after_url}",
                    mark_applied=True,
                )
                if self.telegram and self.telegram.is_configured:
                    self.telegram.send_text(
                        f"✅ Candidatura enviada via portal: {job_row['title']} ({job_row['company']})\nLink: {after_url}"
                    )
                return JobStatus.APPLIED_BROWSER

            # If we advanced to a new step (new inputs / new screen), continue loop to fill Step 2+!
            if (after_url, hash(after_text[:2000])) == prev_sig:
                return self._pause_for_human(
                    page,
                    job_row,
                    after_url,
                    "Formulário preenchido, mas o portal não avançou ou não exibiu confirmação clara de envio. Verifique no link.",
                    pdf_path_str,
                )

        return self._pause_for_human(
            page,
            job_row,
            page.url or apply_url,
            "Portal exige cadastro/login ou redirecionamento externo sem formulário direto identificável; pausado para você concluir.",
            pdf_path_str,
        )

    def _upload_pdf_if_present(self, page: Any, job_id: int, pdf_path_str: str) -> bool:
        if not pdf_path_str or not Path(pdf_path_str).exists():
            return False
        file_inputs = page.locator('input[type="file"]')
        if file_inputs.count() > 0:
            try:
                file_inputs.first.set_input_files(pdf_path_str)
                # Give async upload/parse portals (e.g., InHire/Lever) time to finish attaching the PDF
                page.wait_for_timeout(2500)
                return True
            except Exception as exc:
                logger.debug("File upload skipped on job #%d: %s", job_id, exc)
        return False

    def _fill_visible_fields_with_count(
        self,
        page: Any,
        job_id: int,
        contract: ContractType,
        work_mode: WorkMode,
        is_gupy: bool = False,
    ) -> tuple[list[tuple[str, str, list[str]]], int]:
        before_vals = 0
        try:
            inp_all = page.locator('input[type="text"], input[type="email"], input[type="tel"], input[type="url"], textarea')
            for i in range(min(inp_all.count(), 40)):
                if inp_all.nth(i).is_visible() and (inp_all.nth(i).input_value() or "").strip():
                    before_vals += 1
        except Exception:
            pass
        missing = self._fill_visible_fields(page, job_id, contract, work_mode, is_gupy=is_gupy)
        after_vals = 0
        try:
            inp_all = page.locator('input[type="text"], input[type="email"], input[type="tel"], input[type="url"], textarea')
            for i in range(min(inp_all.count(), 40)):
                if inp_all.nth(i).is_visible() and (inp_all.nth(i).input_value() or "").strip():
                    after_vals += 1
        except Exception:
            pass
        return missing, max(0, after_vals - before_vals)

    def _fill_visible_fields(
        self,
        page: Any,
        job_id: int,
        contract: ContractType,
        work_mode: WorkMode,
        is_gupy: bool = False,
    ) -> list[tuple[str, str, list[str]]]:
        """
        Fills visible form controls (text/textarea, native select, radio groups, custom React comboboxes,
        and consent checkboxes). Returns a list of `(question_label, selector_hint, options)` for any
        unanswered required question so the agent can ask the user on Telegram and persist the answer.
        """
        missing_questions: list[tuple[str, str, list[str]]] = []

        # 0. Check standalone consent / LGPD / terms checkboxes when visible and unchecked
        # (NEVER auto-check checkboxes that belong to a multi-option question group — handled in Section 3.5!)
        checkboxes = page.locator('input[type="checkbox"]')
        for idx in range(min(checkboxes.count(), 40)):
            cb = checkboxes.nth(idx)
            try:
                if not cb.is_visible() or cb.is_disabled() or cb.is_checked():
                    continue
                is_part_of_group = cb.evaluate(
                    """e => {
                        const fs = e.closest('fieldset, [role="group"]');
                        if (fs && fs.querySelectorAll('input[type="checkbox"]').length >= 2) return true;
                        const nm = e.name || '';
                        const m = nm.match(/^([a-zA-Z0-9_\\-]+?-\\d+)-\\d+$/);
                        if (m && document.querySelectorAll('input[type="checkbox"][name^="' + m[1] + '-"]').length >= 2) return true;
                        return false;
                    }"""
                )
                if is_part_of_group:
                    continue
                lbl = self._resolve_field_label(page, cb)
                low_lbl = lbl.lower()
                if any(k in low_lbl for k in ("concordo", "termos", "privacidade", "lgpd", "declaro", "autorizo", "política")):
                    cb.check(force=True)
            except Exception:
                continue

        # 1. Text / email / tel / url / number / textarea inputs
        fields = page.locator(
            'input[type="text"], input[type="email"], input[type="tel"], input[type="url"], input[type="number"], input:not([type]), textarea'
        )
        for idx in range(min(fields.count(), 50)):
            el = fields.nth(idx)
            try:
                if not el.is_visible() or el.is_disabled():
                    continue
                if el.get_attribute("readonly") is not None:
                    continue
                # Skip search bars / filter inputs outside forms
                role = (el.get_attribute("role") or "").lower()
                if role == "searchbox":
                    continue
                cur_val = (el.input_value() or "").strip()
                el_type = (el.get_attribute("type") or "").lower()
                # Treat bare country-code prefix in tel fields (e.g. InHire pre-filling "+55") as empty!
                is_bare_tel_prefix = (
                    el_type == "tel" and bool(re.match(r"^\+?\d{1,3}$", cur_val))
                )
                if cur_val and not is_bare_tel_prefix:
                    continue
                label = self._resolve_field_label(page, el)
                if not label:
                    continue
                low_lbl = label.lower()
                if any(skip in low_lbl for skip in ("buscar", "pesquisar", "search", "filtrar", "phonecountry")):
                    continue
                if is_third_party_or_conditional_followup(normalize_question(label)):
                    continue

                is_optional = "opcional" in low_lbl or "optional" in low_lbl
                is_required = (
                    el.get_attribute("required") is not None
                    or el.get_attribute("aria-required") == "true"
                    or "*" in label
                    or (is_gupy and not is_optional)
                )
                answer = self.qa.lookup_answer(label, contract_type=contract, work_mode=work_mode)
                if answer:
                    if el_type == "number":
                        digits = re.sub(r"[^\d]", "", answer)
                        answer = digits or answer
                    elif "cpf" in low_lbl:
                        cpf_digits = re.sub(r"[^\d]", "", answer)
                        hint_txt = f"{label} {el.get_attribute('placeholder') or ''}"
                        if len(cpf_digits) == 11:
                            if any(k in low_lbl for k in ("apenas números", "somente números", "sem pontos", "sem pontuação")):
                                answer = cpf_digits
                            elif any(tok in hint_txt.lower() for tok in (".", "-", "xxx", "000", "formato")):
                                answer = f"{cpf_digits[:3]}.{cpf_digits[3:6]}.{cpf_digits[6:9]}-{cpf_digits[9:]}"
                    elif el_type == "tel" or any(k in low_lbl for k in ("celular", "telefone", "whatsapp", "phone")):
                        # Strip +55 ONLY if a separate country-code picker exists AND the field itself did NOT start with "+55"
                        if not cur_val.startswith("+") and page.locator('text=/BR\\+55|\\+55/').count() > 0:
                            answer = re.sub(r"^\+?55\s*", "", answer).strip()
                    el.fill(answer)
                    # For autocomplete/combobox text inputs (e.g., InHire country/city), select matching dropdown item if one popped open!
                    if any(k in low_lbl for k in ("país", "pais", "country", "cidade", "district", "município")):
                        page.wait_for_timeout(350)
                        ac_opts = page.locator('[role="option"]:visible, [role="listbox"] li:visible, ul[class*="menu"] li:visible')
                        if ac_opts.count() > 0:
                            ac_labels = [(ac_opts.nth(i).inner_text() or "").strip() for i in range(min(ac_opts.count(), 12))]
                            ac_match = match_options_from_answer(answer, ac_labels, allow_multiple=False)
                            if ac_match:
                                try:
                                    ac_opts.nth(ac_match[0]).click(timeout=2000)
                                    page.wait_for_timeout(200)
                                except Exception:
                                    pass
                elif is_required:
                    selector_hint = el.get_attribute("name") or el.get_attribute("id") or f"field_{idx}"
                    missing_questions.append((label, selector_hint, []))
            except Exception as exc:
                logger.debug("Skipping field %d on job #%d: %s", idx, job_id, exc)

        # 2. Native <select> dropdowns
        selects = page.locator("select")
        for idx in range(min(selects.count(), 25)):
            sel = selects.nth(idx)
            try:
                if not sel.is_visible() or sel.is_disabled():
                    continue
                cur_val = (sel.input_value() or "").strip()
                if cur_val and cur_val.lower() not in ("", "selecione", "select", "0"):
                    continue
                label = self._resolve_field_label(page, sel)
                if not label:
                    continue
                low_lbl = label.lower()
                if any(skip in low_lbl for skip in ("código do país", "ddi", "country code")):
                    continue

                opt_els = sel.locator("option")
                opt_pairs: list[tuple[str, str]] = []
                for oi in range(opt_els.count()):
                    opt = opt_els.nth(oi)
                    opt_val = (opt.get_attribute("value") or "").strip()
                    opt_txt = (opt.inner_text() or "").strip()
                    if opt_val and opt_txt and opt_txt.lower() not in ("selecione", "selecione...", "escolha uma opção"):
                        opt_pairs.append((opt_val, opt_txt))
                opt_labels = [t for _, t in opt_pairs]

                is_optional = "opcional" in low_lbl or "optional" in low_lbl
                is_required = (
                    sel.get_attribute("required") is not None
                    or sel.get_attribute("aria-required") == "true"
                    or "*" in label
                    or (is_gupy and not is_optional)
                )
                answer = self.qa.lookup_answer(label, contract_type=contract, work_mode=work_mode, options=opt_labels)
                if answer and opt_pairs:
                    matched_idx = match_options_from_answer(answer, opt_labels, allow_multiple=False)
                    if matched_idx:
                        sel.select_option(opt_pairs[matched_idx[0]][0])
                    elif is_required:
                        missing_questions.append((label, sel.get_attribute("name") or f"select_{idx}", opt_labels))
                elif is_required:
                    missing_questions.append((label, sel.get_attribute("name") or f"select_{idx}", opt_labels))
            except Exception as exc:
                logger.debug("Skipping select %d on job #%d: %s", idx, job_id, exc)

        # 3. Radio button groups (very common on Gupy personalized questions!)
        # Group in Python by `name` instead of interpolating raw `name` into a CSS selector (safe against quotes!)
        radios = page.locator('input[type="radio"]')
        radio_groups: dict[str, list[Any]] = {}
        for idx in range(min(radios.count(), 80)):
            rad = radios.nth(idx)
            try:
                if not rad.is_visible() or rad.is_disabled():
                    continue
                rname = (rad.get_attribute("name") or "").strip() or f"radio_anon_{idx}"
                radio_groups.setdefault(rname, []).append(rad)
            except Exception:
                continue

        for rname, group_nodes in radio_groups.items():
            try:
                already_checked = False
                opt_nodes: list[tuple[Any, str]] = []
                for gr in group_nodes:
                    if gr.is_checked():
                        already_checked = True
                        break
                    opt_txt = self._resolve_choice_option_label(gr)
                    if opt_txt:
                        opt_nodes.append((gr, opt_txt))
                if already_checked or not opt_nodes:
                    continue

                first_rad = group_nodes[0]
                q_label = clean_question_label(self._resolve_radio_group_question(first_rad) or rname)
                low_q = q_label.lower()
                is_optional = "opcional" in low_q or "optional" in low_q
                is_required = (
                    (is_gupy and not is_optional)
                    or "*" in q_label
                    or first_rad.get_attribute("required") is not None
                    or first_rad.get_attribute("aria-required") == "true"
                )
                opt_labels = [t for _, t in opt_nodes]

                answer = self.qa.lookup_answer(q_label, contract_type=contract, work_mode=work_mode, options=opt_labels)
                if answer:
                    matched_idx = match_options_from_answer(answer, opt_labels, allow_multiple=False)
                    if matched_idx:
                        opt_nodes[matched_idx[0]][0].check(force=True)
                    elif is_required:
                        missing_questions.append((q_label, f"radio:{rname}", opt_labels))
                elif is_required:
                    missing_questions.append((q_label, f"radio:{rname}", opt_labels))
            except Exception as exc:
                logger.debug("Skipping radio group %s on job #%d: %s", rname, job_id, exc)

        # 3.5 Checkbox question groups (UNIVERSAL: handles Gupy Variant A `checkbox-<qid>-<i>`,
        # Gupy Variant B `<fieldset>` with `name="additional-question-input-undefined"`, AND any external portal!)
        cb_all = page.locator('input[type="checkbox"]')
        cb_groups: dict[str, dict[str, Any]] = {}
        for idx in range(min(cb_all.count(), 80)):
            cb = cb_all.nth(idx)
            try:
                if not cb.is_visible() or cb.is_disabled():
                    continue
                meta = cb.evaluate(
                    """e => {
                        const cleanText = (s) => (s || '').replace(/\\u00a0/g, ' ').replace(/\\s+/g, ' ').trim();
                        // 1. Option text for this individual checkbox
                        let opt = '';
                        if (e.id) {
                            try {
                                const lf = document.querySelector('label[for="' + CSS.escape(e.id) + '"]');
                                if (lf) opt = cleanText(lf.innerText);
                            } catch (_) {}
                        }
                        if (!opt) {
                            const cl = e.closest('label');
                            if (cl) opt = cleanText(cl.innerText);
                        }
                        if (!opt && e.nextElementSibling) opt = cleanText(e.nextElementSibling.innerText);
                        if (!opt) opt = cleanText(e.getAttribute('aria-label') || e.value || '');

                        const extractHeaderFromContainer = (container, optSet) => {
                            if (!container) return '';
                            const leg = container.querySelector(':scope > legend, legend');
                            if (leg && cleanText(leg.innerText)) return cleanText(leg.innerText);
                            if (container.getAttribute && container.getAttribute('aria-label')) {
                                return cleanText(container.getAttribute('aria-label'));
                            }
                            const cands = container.querySelectorAll('h2, h3, h4, h5, p, label, span, div');
                            for (const el of cands) {
                                if (el.querySelector('input[type="checkbox"]')) continue;
                                if (el.closest('label') && el.closest('label').querySelector('input[type="checkbox"]')) continue;
                                const t = cleanText(el.innerText);
                                if (!t || t.length < 6 || t.length > 260) continue;
                                if (/^campo obrigat/i.test(t)) continue;
                                if (optSet.has(t.toLowerCase())) continue;
                                return t;
                            }
                            // Fallback: first non-option text line of the container
                            const lines = (container.innerText || '').split('\\n').map(cleanText).filter(Boolean);
                            for (const ln of lines) {
                                if (/^campo obrigat/i.test(ln)) continue;
                                if (!optSet.has(ln.toLowerCase()) && ln.length >= 6) return ln;
                            }
                            return '';
                        };

                        // 2. Determine enclosing question group & stable group_key
                        let groupKey = '';
                        let container = e.closest('fieldset, [role="group"]');
                        if (container) {
                            if (!container.dataset.vagaCbgrp) {
                                window.__vagaCbGrpSeq = (window.__vagaCbGrpSeq || 0) + 1;
                                container.dataset.vagaCbgrp = 'fs_' + window.__vagaCbGrpSeq;
                            }
                            groupKey = container.dataset.vagaCbgrp;
                        } else {
                            const nm = e.name || '';
                            const pm = nm.match(/^([a-zA-Z0-9_\\-]+?-\\d+)-\\d+$/);
                            if (pm) {
                                const prefix = pm[1];
                                groupKey = 'pfx_' + prefix;
                                // Walk up to the smallest container holding all checkboxes with this prefix + question heading
                                let cur = e.parentElement;
                                for (let d = 0; d < 6 && cur && cur !== document.body; d++) {
                                    const allCbs = Array.from(cur.querySelectorAll('input[type="checkbox"]'));
                                    const foreign = allCbs.some(x => (x.name || '') && !x.name.startsWith(prefix + '-'));
                                    if (foreign) break;
                                    const sameCount = allCbs.filter(x => (x.name || '').startsWith(prefix + '-')).length;
                                    const hasOtherInputs = cur.querySelectorAll('textarea, input[type="radio"], input[type="text"]').length > 0;
                                    if (hasOtherInputs) break;
                                    container = cur;
                                    // Stop as soon as we see a prompt heading inside this container
                                    const optTexts = new Set(allCbs.map(x => cleanText(x.closest('label')?.innerText || '').toLowerCase()).filter(Boolean));
                                    if (sameCount >= 2 && extractHeaderFromContainer(cur, optTexts)) {
                                        break;
                                    }
                                    cur = cur.parentElement;
                                }
                            } else {
                                // Generic div-based checkbox group (2..12 checkboxes inside a single question block)
                                let cur = e.parentElement;
                                for (let d = 0; d < 4 && cur && cur !== document.body; d++) {
                                    const cbs = cur.querySelectorAll('input[type="checkbox"]');
                                    const otherInputs = cur.querySelectorAll('textarea, input[type="radio"], input[type="text"], input[type="email"]');
                                    if (cbs.length >= 2 && cbs.length <= 12 && otherInputs.length === 0) {
                                        if (!cur.dataset.vagaCbgrp) {
                                            window.__vagaCbGrpSeq = (window.__vagaCbGrpSeq || 0) + 1;
                                            cur.dataset.vagaCbgrp = 'div_' + window.__vagaCbGrpSeq;
                                        }
                                        groupKey = cur.dataset.vagaCbgrp;
                                        container = cur;
                                        break;
                                    }
                                    cur = cur.parentElement;
                                }
                            }
                        }

                        if (!groupKey || !container) {
                            return {groupKey: '', opt, q: '', required: false};
                        }
                        const grpCbs = Array.from(container.querySelectorAll('input[type="checkbox"]'));
                        const optSet = new Set(grpCbs.map(x => cleanText(x.closest('label')?.innerText || x.value || '').toLowerCase()).filter(Boolean));
                        let q = extractHeaderFromContainer(container, optSet);
                        if (!q && container.previousElementSibling) {
                            const pt = cleanText(container.previousElementSibling.innerText);
                            if (pt && pt.length <= 240) q = pt;
                        }
                        const req = Boolean(
                            e.required
                            || e.getAttribute('aria-required') === 'true'
                            || container.getAttribute('aria-required') === 'true'
                            || (q && q.includes('*'))
                        );
                        return {groupKey, opt, q, required: req};
                    }"""
                )
                gkey = str((meta or {}).get("groupKey") or "").strip()
                opt_txt = str((meta or {}).get("opt") or "").strip()
                if not gkey or not opt_txt:
                    continue
                entry = cb_groups.setdefault(
                    gkey,
                    {"q": "", "nodes": [], "required": False},
                )
                entry["nodes"].append((cb, opt_txt))
                if not entry["q"] and meta.get("q"):
                    entry["q"] = str(meta["q"]).strip()
                if meta.get("required"):
                    entry["required"] = True
            except Exception as exc:
                logger.debug("Skipping checkbox inspection %d on job #%d: %s", idx, job_id, exc)

        for gkey, entry in cb_groups.items():
            try:
                opt_nodes: list[tuple[Any, str]] = entry["nodes"]
                q_label = clean_question_label(entry["q"])
                # Ignore single standalone non-question checkboxes (e.g., newsletter opt-ins)
                if len(opt_nodes) < 2 and not (q_label and ("?" in q_label or "*" in q_label)):
                    continue
                if any(node.is_checked() for node, _ in opt_nodes):
                    continue
                if not q_label:
                    continue
                low_q = q_label.lower()
                is_optional = "opcional" in low_q or "optional" in low_q
                is_required = (is_gupy and not is_optional) or "*" in q_label or bool(entry["required"])
                opt_labels = [t for _, t in opt_nodes]

                answer = self.qa.lookup_answer(q_label, contract_type=contract, work_mode=work_mode, options=opt_labels)
                if answer:
                    matched_indices = match_options_from_answer(answer, opt_labels, allow_multiple=True)
                    if matched_indices:
                        for mi in matched_indices:
                            opt_nodes[mi][0].check(force=True)
                        page.wait_for_timeout(150)
                    elif is_required:
                        missing_questions.append((q_label, f"checkbox:{gkey}", opt_labels))
                elif is_required:
                    missing_questions.append((q_label, f"checkbox:{gkey}", opt_labels))
            except Exception as exc:
                logger.debug("Skipping checkbox group %s on job #%d: %s", gkey, job_id, exc)

        # 4. Custom React comboboxes / dropdowns (MUI, Chakra, react-dropdown-select on InHire/Gupy/etc.)
        # Run up to 2 passes so cascading dependent dropdowns (e.g. Country -> Brasil unlocking City dropdown!)
        # are filled in the very same cycle!
        combo_changed = False
        for _combo_pass in range(2):
            pass_changed = False
            combos = page.locator(
                '[role="combobox"], button[aria-haspopup="listbox"], .react-dropdown-select, [aria-label="Dropdown select"]'
            )
            for idx in range(min(combos.count(), 25)):
                cb = combos.nth(idx)
                try:
                    if not cb.is_visible() or cb.is_disabled():
                        continue
                    cur_txt = (cb.inner_text() or cb.get_attribute("value") or "").strip()
                    low_cur = cur_txt.lower()
                    # Skip phone country-code DDI dropdowns (+55 / BR+) or already-selected real values
                    if any(tok in cur_txt for tok in ("+55", "BR+")) or cb.locator('input[name="phoneCountry"]').count() > 0:
                        continue
                    is_placeholder_cur = (
                        not low_cur
                        or low_cur.startswith(("selecione", "escolha", "select", "informe", "digite", "choose"))
                    )
                    if cur_txt and not is_placeholder_cur:
                        continue

                    label = self._resolve_field_label(page, cb)
                    if not label or label.lower() == "dropdown select":
                        # For `.react-dropdown-select` whose aria-label is generic "Dropdown select", inspect sibling/parent label or placeholder!
                        label = clean_question_label(
                            cb.evaluate(
                                """e => {
                                    const clean = (s) => (s || '').replace(/\\u00a0/g, ' ').replace(/\\s+/g, ' ').trim();
                                    let cur = e.parentElement;
                                    for (let d = 0; d < 4 && cur && cur !== document.body; d++) {
                                        const lbl = cur.querySelector('label, legend, p, span');
                                        if (lbl && !e.contains(lbl) && clean(lbl.innerText).length >= 3) return clean(lbl.innerText);
                                        cur = cur.parentElement;
                                    }
                                    const inp = e.querySelector('input[name]');
                                    if (inp && inp.name) return inp.name;
                                    return clean(e.innerText);
                                }"""
                            )
                            or cur_txt
                        )
                    if not label:
                        continue
                    low_lbl = label.lower()
                    if any(skip in low_lbl for skip in ("código do país", "country code", "ddi", "idioma da página", "phonecountry")):
                        continue

                    is_optional = "opcional" in low_lbl or "optional" in low_lbl
                    is_required = (is_gupy and not is_optional) or "*" in label or cb.get_attribute("aria-required") == "true"

                    # Open dropdown briefly to inspect available options (and filter via search input if present!)
                    cb.scroll_into_view_if_needed(timeout=3000)
                    cb.click(timeout=3000)
                    page.wait_for_timeout(450)

                    # First try looking up the answer using the label (so searchable 200+ item lists like Country/City can filter!)
                    pre_answer = self.qa.lookup_answer(label, contract_type=contract, work_mode=work_mode)
                    search_inp = page.locator(
                        '.react-dropdown-select-dropdown input[type="text"]:visible, '
                        '[role="list"] input[type="text"]:visible, '
                        '[role="listbox"] input[type="text"]:visible'
                    )
                    if pre_answer and search_inp.count() > 0:
                        try:
                            # For city dropdowns (e.g. "Cornélio Procópio - PR"), search just the base city name so ", PR" / "(PR)" formats match too!
                            search_query = pre_answer
                            if any(k in low_lbl for k in ("cidade", "município", "city", "district")):
                                search_query = re.split(r"\s*[-,/]\s*", pre_answer)[0].strip() or pre_answer
                            search_inp.first.fill(search_query[:40])
                            page.wait_for_timeout(600)
                        except Exception:
                            pass

                    opts = page.locator('[role="option"]:visible, [role="listbox"] li:visible, .react-dropdown-select-item:visible')
                    opt_labels: list[str] = []
                    if opts.count() > 0:
                        try:
                            raw_texts = opts.evaluate_all(
                                "els => els.slice(0, 300).map(e => (e.innerText || e.getAttribute('aria-label') || '').trim())"
                            )
                            for ot in raw_texts:
                                if ot and ot not in opt_labels:
                                    opt_labels.append(ot)
                        except Exception:
                            for oi in range(min(opts.count(), 40)):
                                ot = (opts.nth(oi).inner_text() or "").strip()
                                if ot and ot not in opt_labels:
                                    opt_labels.append(ot)

                    answer = pre_answer or self.qa.lookup_answer(label, contract_type=contract, work_mode=work_mode, options=opt_labels[:30])
                    clicked = False
                    if answer and opt_labels:
                        matched_idx = match_options_from_answer(answer, opt_labels, allow_multiple=False)
                        if not matched_idx and any(k in low_lbl for k in ("cidade", "município", "city", "district")):
                            base_city = re.split(r"\s*[-,/]\s*", answer)[0].strip()
                            matched_idx = match_options_from_answer(base_city, opt_labels, allow_multiple=False)
                        if matched_idx:
                            target_txt = opt_labels[matched_idx[0]]
                            try:
                                opts.nth(matched_idx[0]).scroll_into_view_if_needed(timeout=2000)
                                opts.nth(matched_idx[0]).click(timeout=2500)
                                page.wait_for_timeout(500)
                                clicked = True
                                combo_changed = True
                                pass_changed = True
                            except Exception:
                                for oi in range(min(opts.count(), 40)):
                                    if (opts.nth(oi).inner_text() or "").strip() == target_txt:
                                        opts.nth(oi).click(timeout=2500)
                                        page.wait_for_timeout(500)
                                        clicked = True
                                        combo_changed = True
                                        pass_changed = True
                                        break

                    if not clicked:
                        page.keyboard.press("Escape")
                        if is_required:
                            missing_questions.append((label, f"combobox_{idx}", opt_labels[:20]))
                except Exception as exc:
                    logger.debug("Skipping combobox %d on job #%d: %s", idx, job_id, exc)
            if not pass_changed:
                break

        # 5. Dependent field re-pass: if selecting a dropdown (e.g. Country -> Brasil on InHire)
        # unlocked a previously disabled text input (e.g. City / District), fill it now!
        if combo_changed:
            dep_fields = page.locator('input[type="text"], input:not([type])')
            for idx in range(min(dep_fields.count(), 40)):
                el = dep_fields.nth(idx)
                try:
                    if not el.is_visible() or el.is_disabled() or el.get_attribute("readonly") is not None:
                        continue
                    if (el.input_value() or "").strip():
                        continue
                    label = self._resolve_field_label(page, el)
                    if not label:
                        continue
                    low_lbl = label.lower()
                    if any(skip in low_lbl for skip in ("buscar", "pesquisar", "search", "filtrar", "phonecountry")):
                        continue
                    ans = self.qa.lookup_answer(label, contract_type=contract, work_mode=work_mode)
                    if ans:
                        el.fill(ans)
                        page.wait_for_timeout(200)
                except Exception:
                    continue

        return missing_questions

    def _pause_for_unknown_question(
        self,
        job_row: dict[str, Any],
        apply_url: str,
        question_item: tuple[str, str, list[str]],
    ) -> JobStatus:
        job_id = int(job_row["id"])
        q_text, selector, options = question_item
        from ..qa_manager import normalize_question

        norm_key = normalize_question(q_text)
        existing_open_qid = self.db.has_open_question_for_key(norm_key, exclude_job_id=job_id)
        qid = self.qa.register_unknown_question(job_id, q_text, selector, options=options)

        # If another job ALREADY has an open Telegram prompt for this EXACT same question,
        # skip sending a duplicate Telegram message — answering that one #Q unlocks ALL waiting jobs at once!
        if existing_open_qid is not None:
            logger.info(
                "Job #%d waiting on already-open question #Q%d (%s); skipping duplicate Telegram prompt.",
                job_id,
                existing_open_qid,
                q_text[:60],
            )
            return JobStatus.WAITING_QA

        # Primary interactive channel: Telegram (with swipe-to-reply + stored message_id!)
        if self.telegram and self.telegram.is_configured:
            mid = self.telegram.send_question_prompt(
                question_id=qid,
                job_title=job_row["title"],
                company=job_row["company"],
                job_url=apply_url,
                question_text=q_text,
                options=options,
            )
            if mid:
                self.db.set_question_telegram_message_id(qid, mid)

        # Secondary backup channel: Gmail email reply (#Q<id>) — only if NOTIFY_VIA_EMAIL=true
        if not self.settings.dry_run and self.settings.notify_via_email:
            self.email.send_pending_question_email(
                question_id=qid,
                job_title=job_row["title"],
                company=job_row["company"],
                job_url=apply_url,
                question_text=q_text + (f"\nOpções: {', '.join(options)}" if options else ""),
            )
            self.db.mark_question_emailed(qid)
        return JobStatus.WAITING_QA

    def _pause_for_human(
        self,
        page: Any,
        job_row: dict[str, Any],
        apply_url: str,
        reason: str,
        pdf_path_str: str,
    ) -> JobStatus:
        job_id = int(job_row["id"])
        try:
            shot = self.settings.screenshots_dir / f"job_{job_id}_gate.png"
            page.screenshot(path=str(shot), full_page=False)
        except Exception:
            pass
        self.db.update_job_status(job_id, JobStatus.WAITING_HUMAN, notes=reason)
        self._notify_human_pause(job_row, apply_url, reason, pdf_path_str)
        return JobStatus.WAITING_HUMAN

    def _resolve_field_label(self, page: Any, el: Any) -> str:
        """
        Safely resolves a single form control's label across standard HTML and React/Gupy SPAs:
        - Escapes special chars (including embedded quotes in Gupy IDs!) via `CSS.escape`
        - NEVER walks up into a multi-input `<form>` container (prevents stealing another field's label!)
        - Strips Gupy helper text (`Máx. 1000 caracteres`, `Campo obrigatório`, `undefined`).
        """
        aria = clean_question_label(el.get_attribute("aria-label") or "")
        if aria:
            return aria
        try:
            near_lbl = el.evaluate(
                """e => {
                    const clean = (s) => (s || '').replace(/\\u00a0/g, ' ').replace(/\\s+/g, ' ').trim();
                    const isNoise = (s) => !s || /^m[aá]x\\.?\\s*\\d+\\s*caracter/i.test(s) || /^campo obrigat/i.test(s);

                    const labelledBy = e.getAttribute('aria-labelledby');
                    if (labelledBy) {
                        const ref = document.getElementById(labelledBy.split(' ')[0]);
                        if (ref && !isNoise(clean(ref.innerText))) return clean(ref.innerText);
                    }
                    if (e.id) {
                        try {
                            const lf = document.querySelector('label[for="' + CSS.escape(e.id) + '"]');
                            if (lf && !isNoise(clean(lf.innerText))) return clean(lf.innerText);
                        } catch (_) {}
                    }
                    const wrapLbl = e.closest('label');
                    if (wrapLbl) {
                        const cloned = wrapLbl.cloneNode(true);
                        cloned.querySelectorAll('input,select,textarea').forEach(n => n.remove());
                        const t = clean(cloned.innerText);
                        if (!isNoise(t)) return t;
                    }
                    // Walk up ONLY while the ancestor contains AT MOST ONE non-hidden text/select/textarea control!
                    let cur = e.parentElement;
                    for (let depth = 0; depth < 5 && cur && cur !== document.body; depth++) {
                        const ctrlCount = cur.querySelectorAll(
                            'input:not([type="hidden"]):not([type="radio"]):not([type="checkbox"]), textarea, select'
                        ).length;
                        if (ctrlCount > 1) break;
                        const cands = cur.querySelectorAll('label, legend, h3, h4, p, [class*="label"], [class*="title"], [class*="question"]');
                        for (const c of cands) {
                            if (c.contains(e)) continue;
                            const t = clean(c.innerText);
                            if (!isNoise(t) && t.length <= 240) return t;
                        }
                        // Check clean non-helper lines of this single-field block (catches Gupy Variant A textareas!)
                        const lines = (cur.innerText || '').split('\\n').map(clean).filter(ln => !isNoise(ln) && ln.length >= 3 && ln.length <= 240);
                        if (lines.length >= 1) return lines[0];
                        cur = cur.parentElement;
                    }
                    return '';
                }"""
            )
            cleaned_near = clean_question_label(str(near_lbl or ""))
            if cleaned_near and len(cleaned_near) <= 240:
                return cleaned_near
        except Exception:
            pass

        placeholder = clean_question_label(el.get_attribute("placeholder") or "")
        name = clean_question_label(el.get_attribute("name") or "")
        if name and not re.match(r"^(field_|input_|additional-question-input-)", name, re.IGNORECASE):
            return name
        if placeholder or name:
            return placeholder or name
        el_type = (el.get_attribute("type") or "").strip().lower()
        if el_type == "tel":
            return "celular"
        if el_type == "email":
            return "email"
        return ""

    def _resolve_choice_option_label(self, inp: Any) -> str:
        """Resolves a radio/checkbox option label safely (handles quotes in `id` via `CSS.escape`)."""
        try:
            txt = inp.evaluate(
                """e => {
                    const clean = (s) => (s || '').replace(/\\u00a0/g, ' ').replace(/\\s+/g, ' ').trim();
                    if (e.id) {
                        try {
                            const lf = document.querySelector('label[for="' + CSS.escape(e.id) + '"]');
                            if (lf && clean(lf.innerText)) return clean(lf.innerText);
                        } catch (_) {}
                    }
                    const p = e.closest('label');
                    if (p && clean(p.innerText)) return clean(p.innerText);
                    const sib = e.nextElementSibling;
                    if (sib && sib.innerText && clean(sib.innerText)) return clean(sib.innerText);
                    return clean(e.getAttribute('aria-label') || e.value || '');
                }"""
            )
            return str(txt or "").strip()
        except Exception:
            return (inp.get_attribute("value") or "").strip()

    def _resolve_radio_group_question(self, rad: Any) -> str:
        try:
            q = rad.evaluate(
                """e => {
                    const clean = (s) => (s || '').replace(/\\u00a0/g, ' ').replace(/\\s+/g, ' ').trim();
                    const fs = e.closest('fieldset, [role="radiogroup"]');
                    if (fs) {
                        const leg = fs.querySelector('legend, h3, h4, p, [class*="title"], [class*="label"]');
                        if (leg && !leg.querySelector('input') && clean(leg.innerText)) return clean(leg.innerText);
                        if (fs.getAttribute('aria-label')) return clean(fs.getAttribute('aria-label'));
                        const prev = fs.previousElementSibling;
                        if (prev && prev.innerText && clean(prev.innerText)) return clean(prev.innerText);
                    }
                    let cur = e.parentElement;
                    for (let d = 0; d < 5 && cur && cur !== document.body; d++) {
                        const hdr = cur.querySelector(':scope > legend, :scope > label, :scope > p, :scope > h3, :scope > h4');
                        if (hdr && !hdr.querySelector('input') && clean(hdr.innerText).length > 4) {
                            return clean(hdr.innerText);
                        }
                        cur = cur.parentElement;
                    }
                    return '';
                }"""
            )
            return clean_question_label(str(q or ""))[:220]
        except Exception:
            return ""

    def _extract_required_error_question(self, page: Any) -> tuple[str, str, list[str]] | None:
        """
        Safety net: if Gupy displays `Campo obrigatório` after clicking next, walks up from the
        visible error badge to extract the exact unanswered question + options so the user gets
        an interactive Telegram `#Q` prompt instead of a generic human-action pause!
        """
        try:
            info = page.evaluate(
                """() => {
                    const clean = (s) => (s || '').replace(/\\u00a0/g, ' ').replace(/\\s+/g, ' ').trim();
                    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                    let errEl = null;
                    while (walker.nextNode()) {
                        const t = clean(walker.currentNode.nodeValue);
                        if (/^campo obrigat[oó]rio/i.test(t) || /este campo [eé] obrigat[oó]rio/i.test(t)) {
                            const p = walker.currentNode.parentElement;
                            if (p && p.getBoundingClientRect().height > 0) {
                                errEl = p;
                                break;
                            }
                        }
                    }
                    if (!errEl) return null;
                    let container = errEl.closest('fieldset, [role="group"], [role="radiogroup"]');
                    if (!container) {
                        let cur = errEl.parentElement;
                        for (let d = 0; d < 5 && cur && cur !== document.body; d++) {
                            if (cur.querySelector('input, textarea, select')) {
                                container = cur;
                                break;
                            }
                            cur = cur.parentElement;
                        }
                    }
                    if (!container) return null;
                    const opts = [];
                    container.querySelectorAll('input[type="radio"], input[type="checkbox"]').forEach(inp => {
                        const lbl = inp.closest('label');
                        const t = clean(lbl ? lbl.innerText : (inp.value || ''));
                        if (t && !opts.includes(t)) opts.push(t);
                    });
                    const optSet = new Set(opts.map(o => o.toLowerCase()));
                    let q = '';
                    const leg = container.querySelector('legend, h3, h4, p');
                    if (leg && !leg.querySelector('input') && !/^campo obrigat/i.test(clean(leg.innerText))) {
                        q = clean(leg.innerText);
                    }
                    if (!q) {
                        const lines = (container.innerText || '').split('\\n').map(clean).filter(Boolean);
                        for (const ln of lines) {
                            if (/^campo obrigat/i.test(ln) || /^m[aá]x\\.?\\s*\\d+/i.test(ln)) continue;
                            if (!optSet.has(ln.toLowerCase()) && ln.length >= 6) {
                                q = ln;
                                break;
                            }
                        }
                    }
                    return q ? {q, opts} : null;
                }"""
            )
            if info and info.get("q"):
                return (clean_question_label(str(info["q"])), "required_error_recovery", list(info.get("opts") or []))
        except Exception:
            pass
        return None

    def _enrich_job_title_if_generic(self, page: Any, job_row: dict[str, Any]) -> None:
        """Replaces generic digest titles (e.g. '🏢 Empresa: Vetta' or 'Job Page | ...') with the live <h1> role title."""
        cur_title = str(job_row.get("title") or "").strip()
        is_generic = (
            cur_title.startswith(("🏢", "Job Page |", "NOVAS VAGAS", "LOCAL:", "VAGA ABERTA", "VAGAS ABERTAS"))
            or cur_title.lower().startswith("empresa:")
        )
        if not is_generic:
            return
        try:
            h1 = page.locator("h1")
            if h1.count() > 0 and h1.first.is_visible():
                live_h1 = re.sub(r"^Job\s+Page\s*\|\s*", "", (h1.first.inner_text() or "").strip(), flags=re.IGNORECASE)
                live_h1 = re.sub(r"\s+", " ", live_h1).strip()
                bad_h1 = ("vaga não encontrada", "acesse sua conta", "perguntas criadas", "404", "opa")
                if 5 <= len(live_h1) <= 130 and not any(b in live_h1.lower() for b in bad_h1):
                    job_row["title"] = live_h1
                    self.db.update_job_title(int(job_row["id"]), live_h1)
        except Exception:
            pass

    def _dismiss_cookie_banner(self, page: Any) -> None:
        """Dismisses cookie consent banners (OneTrust) and floating promo toasts that can obscure submit buttons."""
        for sel in (
            'button#onetrust-accept-btn-handler',
            'button#onetrust-reject-all-handler',
            'button:has-text("Aceitar Cookies")',
            'button:has-text("Rejeitar Todos")',
            'button:has-text("Aceitar todos os cookies")',
            'button:has-text("Aceitar todos")',
        ):
            try:
                loc = page.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    loc.first.click(timeout=2000)
                    page.wait_for_timeout(350)
                    break
            except Exception:
                continue
        # Also close Gupy's floating bottom-left "Suas experiências merecem ser vistas" toast if visible
        try:
            toast_close = page.locator('div:has-text("Suas experiências merecem ser vistas") button, [aria-label="Fechar"], [aria-label="Close"]')
            for i in range(min(toast_close.count(), 3)):
                tb = toast_close.nth(i)
                if tb.is_visible():
                    box = tb.bounding_box()
                    if box and box["y"] > 500 and box["width"] <= 48:
                        tb.click(timeout=1500)
                        page.wait_for_timeout(200)
                        break
        except Exception:
            pass

    def _notify_human_pause(self, job_row: dict[str, Any], apply_url: str, reason: str, pdf_path: str) -> None:
        job_id = int(job_row["id"])
        if not self.settings.dry_run and self.settings.notify_via_email:
            self.email.send_human_action_alert(
                job_title=job_row["title"],
                company=job_row["company"],
                job_url=apply_url,
                reason=reason,
                pdf_path=pdf_path,
            )
        if self.telegram and self.telegram.is_configured:
            self.telegram.send_human_action_prompt(
                job_id=job_id,
                job_title=job_row["title"],
                company=job_row["company"],
                job_url=apply_url,
                reason=reason,
            )
            if pdf_path and Path(pdf_path).exists():
                self.telegram.send_document(
                    pdf_path,
                    caption=f"📄 Currículo sob medida para #{job_id} ({job_row['title'][:65]})",
                )

    @staticmethod
    def _parse_contract(raw: str | None) -> ContractType:
        for c in ContractType:
            if c.value == raw:
                return c
        return ContractType.UNKNOWN

    @staticmethod
    def _parse_work_mode(raw: str | None) -> WorkMode:
        for w in WorkMode:
            if w.value == raw:
                return w
        return WorkMode.UNKNOWN

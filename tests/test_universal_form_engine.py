from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from vaga_agent.appliers.browser_applier import BrowserApplier, detect_human_gate
from vaga_agent.config import load_settings
from vaga_agent.database import Database
from vaga_agent.email_service import EmailService
from vaga_agent.models import ContractType, WorkMode
from vaga_agent.qa_manager import (
    QAManager,
    clean_question_label,
    match_options_from_answer,
    normalize_question,
)
from vaga_agent.telegram_service import TelegramService


ROOT = Path(__file__).resolve().parents[1]


def test_question_normalization_strips_numbering_and_gupy_noise(tmp_path: Path):
    assert clean_question_label("1. Qual o seu Coeficiente de Rendimento (CR)? undefined") == (
        "1. Qual o seu Coeficiente de Rendimento (CR)?"
    )
    assert clean_question_label("4. Qual é o seu nível de Inglês?\xa0* Campo obrigatório") == (
        "4. Qual é o seu nível de Inglês? *"
    )

    # Same question numbered differently across companies shares ONE normalized key!
    assert normalize_question("6. Possui noções de computação em nuvem, preferencialmente AWS? *") == (
        normalize_question("2. Possui noções de computação em nuvem, preferencialmente AWS?")
    )
    assert normalize_question("1. Qual o seu Coeficiente de Rendimento (CR)? undefined") == (
        normalize_question("Qual o seu Coeficiente de Rendimento (CR)?")
    )

    # Legacy SQLite row with leading number still matches newly numbered question!
    s = load_settings(ROOT)
    s.llm_provider = "offline"
    db = Database(tmp_path / "qa_norm.db")
    db.save_learned_answer(
        "6 possui nocoes de computacao em nuvem preferencialmente aws",
        "6. Possui noções de computação em nuvem, preferencialmente AWS? *",
        "Sim",
    )
    qa = QAManager(s, db)
    assert qa.lookup_answer("2. Possui noções de computação em nuvem, preferencialmente AWS?") == "Sim"
    assert qa.lookup_answer("3. Possui alguma certificação? Se sim, cite: *") is not None
    assert qa.lookup_answer("5. Possui conhecimentos básicos de sistemas operacionais Linux *") == "Sim"
    assert qa.lookup_answer("Selecione o país") == "Brasil"


def test_match_options_single_and_multi_select():
    # Single-choice English level from long FAQ answer -> matches ONLY Intermediário
    en_opts = ["Básico", "Intermediário", "Avançado", "Fluente"]
    assert match_options_from_answer(
        "Inglês Intermediário (boa leitura de documentação técnica e conversação intermediária)",
        en_opts,
        allow_multiple=True,
    ) == [1]

    # Single-choice Yes/No from descriptive answer -> matches ONLY Sim
    assert match_options_from_answer("Sim, possuo CNH.", ["Sim", "Não"], allow_multiple=True) == [0]

    # Multi-select checkbox group (e.g., Letras areas) -> checks multiple matching boxes!
    areas = ["Backend", "Frontend", "Mobile", "Produtos", "Projetos", "Testes em TI", "Outros"]
    assert match_options_from_answer("Backend, Produtos", areas, allow_multiple=True) == [0, 3]
    assert match_options_from_answer("Backend", areas, allow_multiple=True) == [0]

    # Contradictory Sim/Não guard: never checks both!
    assert len(match_options_from_answer("Sim, não tenho certeza", ["Sim", "Não"], allow_multiple=True)) == 1


def test_llm_map_known_only_includes_list_skills_and_certifications(tmp_path: Path):
    s = load_settings(ROOT)
    s.llm_provider = "offline"
    db = Database(tmp_path / "llm_prof.db")
    captured: dict[str, Any] = {}

    class FakeLLM:
        is_available = True

        def complete_json(self, sys_prompt: str, user_prompt: str, temperature: float = 0.0):
            captured["sys"] = sys_prompt
            captured["user"] = user_prompt
            return {"found": True, "answer": "Sim"}

    qa = QAManager(s, db, llm=FakeLLM())  # type: ignore[arg-type]
    ans = qa.lookup_answer("Você já trabalhou com integração de APIs usando Google Gemini?", options=["Sim", "Não"])
    assert ans == "Sim"
    assert "habilidades_tecnicas_reais:" in captured["user"]
    assert "Linux" in captured["user"]
    assert "Google Gemini API" in captured["user"]
    assert "certificacoes_e_cursos:" in captured["user"]
    assert "projetos_praticos:" in captured["user"]


def test_hardened_login_wall_detection_catches_indeed_auth_without_false_positives():
    # Indeed /auth login wall (#414 regression!) -> MUST be detected as login wall
    assert detect_human_gate(
        "Ready to take the next step? Create an account or sign in.",
        "<html><body><input type='email'></body></html>",
        "https://secure.indeed.com/auth?hl=en_US&continue=https%3A%2F%2Fbr.indeed.com%2Fviewjob%3Fjk%3D123",
    ) is not None

    # Generic /login, /signin, /oauth paths -> detected
    assert detect_human_gate("Portal", "<html></html>", "https://careers.company.com/login") is not None
    assert detect_human_gate("Portal", "<html></html>", "https://auth.example.com/oauth/authorize") is not None
    assert detect_human_gate("Entre ou crie uma conta para continuar", "<html></html>", "https://site.com/vaga/1") is not None

    # Legitimate job URL whose slug mentions "oauth" or "login" as part of a role slug -> NOT a false positive!
    assert detect_human_gate(
        "Desenvolvedor Backend OAuth & JWT Júnior — Candidatar-se",
        "<html><body><h1>Dev Backend OAuth</h1></body></html>",
        "https://empresa.gupy.io/jobs/12345-oauth-engineer",
    ) is None


def test_live_page_disqualification_rejects_hidden_senior_title_from_whatsapp_digest(tmp_path: Path):
    from vaga_agent.matcher import JobMatcher
    from vaga_agent.models import JobStatus

    s = load_settings(ROOT)
    s.llm_provider = "offline"
    db = Database(tmp_path / "live_sr.db")
    matcher = JobMatcher(s, db=db)

    st, reason = matcher.check_live_page_disqualification(
        "Analista de Inteligência Artificial Sênior\nRemoto\nCandidatar-se",
        "https://vetta.gupy.io/jobs/13036140",
        job_title="Analista de Inteligência Artificial Sênior",
    )
    assert st == JobStatus.REJECTED
    assert "senioridade" in reason.lower()

    # Júnior / Estágio title stays allowed!
    st_jr, _ = matcher.check_live_page_disqualification(
        "ANALISTA DEVOPS JÚNIOR\nRemoto\nCandidatar-se",
        "https://vetta.gupy.io/jobs/13061617",
        job_title="ANALISTA DEVOPS JÚNIOR",
    )
    assert st_jr is None


def test_telegram_question_prompt_renders_buttons_up_to_8_options(tmp_path: Path):
    s = load_settings(ROOT)
    s.telegram_bot_token = "fake"
    s.telegram_chat_id = "123"
    tg = TelegramService(s)
    captured_markup: list[dict[str, Any]] = []
    tg.send_text_with_id = lambda text, reply_to_message_id=None, reply_markup=None: (captured_markup.append(reply_markup or {}), 42)[1]  # type: ignore[method-assign]

    areas = ["Backend", "Frontend", "Mobile", "Produtos", "Projetos", "Testes em TI", "Outros"]
    tg.send_question_prompt(
        question_id=9,
        job_title="Talentos em Tecnologia",
        company="Letras",
        job_url="https://letras.gupy.io/jobs/234442",
        question_text="2. Em que área da tecnologia você gostaria de trabalhar? undefined",
        options=areas,
    )
    rows = captured_markup[0]["inline_keyboard"]
    btn_texts = [btn["text"] for row in rows for btn in row]
    assert "Backend" in btn_texts and "Outros" in btn_texts
    assert "💬 Responder" in btn_texts and "🗑️ Descartar vaga" in btn_texts


def test_playwright_gupy_variant_a_and_b_checkboxes_and_quoted_textarea_ids(tmp_path: Path):
    """End-to-end real Chromium test against BOTH Gupy DOM variants (Vetta non-fieldset + Letras fieldset)."""
    playwright_mod = pytest.importorskip("playwright.sync_api")

    s = load_settings(ROOT)
    s.llm_provider = "offline"
    s.data_dir = tmp_path / "data"
    s.ensure_directories()
    db = Database(tmp_path / "pw.db")
    qa = QAManager(s, db)
    applier = BrowserApplier(s, db, qa, EmailService(s))

    # Exact replica of Gupy Variant A (Vetta): textareas with double-quotes in id/name + non-fieldset checkbox groups
    vetta_html = """<!doctype html><html><body><form>
      <div class="q-block">
        <p>1. Qual foi o seu último salário? *</p>
        <textarea id="input-Qual foi o seu último salário?" name="Qual foi o seu último salário?" aria-required="true"></textarea>
        <span>Máx. 1000 caracteres</span>
      </div>
      <div class="q-block">
        <p>2. Qual é a sua pretensão salarial - Regime CLT? (Gentileza, não colocar "a combinar") *</p>
        <textarea id='input-Qual é a sua pretensão salarial - Regime CLT? (Gentileza, não colocar "a combinar")'
                  name='Qual é a sua pretensão salarial - Regime CLT? (Gentileza, não colocar "a combinar")'
                  aria-required="true"></textarea>
        <span>Máx. 1000 caracteres</span>
      </div>
      <div class="q-block">
        <p>3. Possui alguma certificação? Se sim, cite: *</p>
        <textarea id="input-Possui alguma certificação? Se sim, cite:" name="Possui alguma certificação? Se sim, cite:" aria-required="true"></textarea>
        <span>Máx. 1000 caracteres</span>
      </div>
      <div class="q-block">
        <p>4. Qual é o seu nível de Inglês? *</p>
        <label><input type="checkbox" name="checkbox-7736381-0" /> Básico</label>
        <label><input type="checkbox" name="checkbox-7736381-1" /> Intermediário</label>
        <label><input type="checkbox" name="checkbox-7736381-2" /> Avançado</label>
        <label><input type="checkbox" name="checkbox-7736381-3" /> Fluente</label>
      </div>
      <div class="q-block">
        <p>5. Possui conhecimentos básicos de sistemas operacionais Linux *</p>
        <label><input type="checkbox" name="checkbox-7736382-0" /> Sim</label>
        <label><input type="checkbox" name="checkbox-7736382-1" /> Não</label>
      </div>
      <div class="q-block">
        <p>6. Possui experiência com Databricks e PySpark? *</p>
        <label><input type="checkbox" name="checkbox-7736383-0" /> Sim</label>
        <label><input type="checkbox" name="checkbox-7736383-1" /> Não</label>
      </div>
    </form></body></html>"""

    # Exact replica of Gupy Variant B (Letras): <fieldset> with checkboxes all sharing name="additional-question-input-undefined"
    letras_html = """<!doctype html><html><body><form>
      <fieldset>
        <legend>2. Em que área da tecnologia você gostaria de trabalhar e/ou estagiar no Letras? *</legend>
        <label><input type="checkbox" id="additional-question-input-2-option-1" name="additional-question-input-undefined" /> Backend</label>
        <label><input type="checkbox" id="additional-question-input-2-option-2" name="additional-question-input-undefined" /> Frontend</label>
        <label><input type="checkbox" id="additional-question-input-2-option-3" name="additional-question-input-undefined" /> Produtos</label>
      </fieldset>
    </form></body></html>"""

    with playwright_mod.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        # Test Variant A (Vetta)
        page.set_content(vetta_html)
        missing_a = applier._fill_visible_fields(page, 128, ContractType.JUNIOR_CLT, WorkMode.REMOTE, is_gupy=True)

        # Pretensão CLT and Certificações filled cleanly despite double-quotes in id!
        ta_vals = page.eval_on_selector_all("textarea", "els => els.map(e => e.value)")
        assert ta_vals[0] == ""  # último salário -> unknown, must be asked on Telegram!
        assert "2.000,00" in ta_vals[1]
        assert "IFRS" in ta_vals[2]

        # English checkbox -> Intermediário checked! Linux checkbox -> Sim checked!
        assert page.locator('input[name="checkbox-7736381-1"]').is_checked() is True
        assert page.locator('input[name="checkbox-7736381-0"]').is_checked() is False
        assert page.locator('input[name="checkbox-7736382-0"]').is_checked() is True
        assert page.locator('input[name="checkbox-7736382-1"]').is_checked() is False

        # Unknown required questions cleanly captured with exact text + options (NEVER silent failure!)
        missing_qs = {q for q, _, _ in missing_a}
        assert any("último salário" in q.lower() for q in missing_qs)
        databricks_item = next((m for m in missing_a if "databricks" in m[0].lower()), None)
        assert databricks_item is not None
        assert databricks_item[2] == ["Sim", "Não"]

        # Test Variant B (Letras) — first unknown -> captured with all 3 options; then learned multi-select -> checks BOTH!
        page.set_content(letras_html)
        missing_b = applier._fill_visible_fields(page, 208, ContractType.INTERNSHIP, WorkMode.REMOTE, is_gupy=True)
        assert len(missing_b) == 1
        assert "área da tecnologia" in missing_b[0][0].lower()
        assert missing_b[0][2] == ["Backend", "Frontend", "Produtos"]

        # Now memorize multi-select answer "Backend, Produtos" and verify BOTH checkboxes get checked!
        db.save_learned_answer(normalize_question(missing_b[0][0]), missing_b[0][0], "Backend, Produtos")
        missing_b2 = applier._fill_visible_fields(page, 208, ContractType.INTERNSHIP, WorkMode.REMOTE, is_gupy=True)
        assert missing_b2 == []
        assert page.locator("#additional-question-input-2-option-1").is_checked() is True
        assert page.locator("#additional-question-input-2-option-2").is_checked() is False
        assert page.locator("#additional-question-input-2-option-3").is_checked() is True

        # Test Gupy final optional "Apresente-se!" modal -> clicks #dialog-give-up-personalization-step ("Finalizar candidatura")!
        modal_html = """<!doctype html><html><body>
          <button>Salvar e continuar</button>
          <div role="dialog" data-state="open">
            <h2>Apresente-se!</h2>
            <button>Personalizar candidatura</button>
            <button id="dialog-give-up-personalization-step"
                    onclick="document.body.innerHTML='<h1>Candidatura enviada com sucesso!</h1>'">
              Finalizar candidatura
            </button>
          </div>
        </body></html>"""
        page.set_content(modal_html)
        from vaga_agent.models import JobPosting, JobStatus

        s.dry_run = False
        jid, _ = db.upsert_job(
            JobPosting(external_id="gupy_modal", source="gupy", title="Dev", company="Emp", url="https://emp.gupy.io/jobs/1")
        )
        jrow = db.get_job(jid)
        assert jrow is not None
        final_st = applier._run_gupy_registration(page, jrow, jrow["url"], "", ContractType.JUNIOR_CLT, WorkMode.REMOTE)
        assert final_st == JobStatus.APPLIED_BROWSER

        browser.close()

(() => {
  const ROOT_ID = "va-copilot-root";
  const EMAIL_RE = /\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b/g;

  let lastContextKey = "";
  let ignoredKeys = new Set();
  let lastPreparedData = null; // { job_id, title, company, contract_type, work_mode, profile, resume }
  let isBusy = false;

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function normText(s) {
    return String(s || "")
      .normalize("NFKD")
      .replace(/[\u0300-\u036f]/g, "")
      .toLowerCase()
      .replace(/\s+/g, " ")
      .trim();
  }

  function apiCall(endpoint, method = "POST", payload = null) {
    return new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage({ type: "API_CALL", endpoint, method, payload }, (resp) => {
          if (chrome.runtime.lastError) {
            resolve({ ok: false, error: chrome.runtime.lastError.message });
            return;
          }
          resolve(resp || { ok: false, error: "Sem resposta da extensão." });
        });
      } catch (e) {
        resolve({ ok: false, error: String(e) });
      }
    });
  }

  function getConfig() {
    return new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage({ type: "GET_CONFIG" }, (resp) => {
          resolve(resp?.config || { enabled: true, autoFill: true, autoBackstage: true });
        });
      } catch {
        resolve({ enabled: true, autoFill: true, autoBackstage: true });
      }
    });
  }

  // ---------------------------------------------------------------------------
  // Floating Copilot Card UI (Shadow/Isolated ID, non-intrusive bottom-right)
  // ---------------------------------------------------------------------------
  function removeCard() {
    const el = document.getElementById(ROOT_ID);
    if (el) el.remove();
  }

  function renderCard({ state = "info", heading = "Vaga-Agent Copilot", title = "", pills = [], text = "", buttons = [] }) {
    removeCard();
    const root = document.createElement("div");
    root.id = ROOT_ID;
    root.className = `va-state-${state}`;

    const header = document.createElement("div");
    header.className = "va-header";
    const brand = document.createElement("div");
    brand.className = "va-brand";
    brand.innerHTML = `<span class="va-dot"></span><span></span>`;
    brand.querySelector("span:last-child").textContent = heading;

    const closeBtn = document.createElement("button");
    closeBtn.className = "va-close";
    closeBtn.type = "button";
    closeBtn.title = "Fechar";
    closeBtn.textContent = "×";
    closeBtn.addEventListener("click", removeCard);
    header.append(brand, closeBtn);

    const body = document.createElement("div");
    body.className = "va-body";

    if (title) {
      const tEl = document.createElement("div");
      tEl.className = "va-title";
      tEl.textContent = title;
      body.appendChild(tEl);
    }

    if (pills.length) {
      const meta = document.createElement("div");
      meta.className = "va-meta";
      for (const p of pills) {
        const span = document.createElement("span");
        span.className = `va-pill ${p.cls || ""}`;
        span.textContent = p.text;
        meta.appendChild(span);
      }
      body.appendChild(meta);
    }

    if (text) {
      const pEl = document.createElement("p");
      pEl.className = "va-text";
      pEl.textContent = text;
      body.appendChild(pEl);
    }

    if (buttons.length) {
      const act = document.createElement("div");
      act.className = "va-actions";
      for (const b of buttons) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `va-btn ${b.cls || "va-btn-ghost"}`;
        btn.textContent = b.label;
        btn.addEventListener("click", b.onClick);
        act.appendChild(btn);
      }
      body.appendChild(act);
    }

    root.append(header, body);
    document.body.appendChild(root);
  }

  // ---------------------------------------------------------------------------
  // Page Context Extraction (Passive on LinkedIn — NEVER scrapes or clicks!)
  // ---------------------------------------------------------------------------
  function isSupportedJobView() {
    const host = location.hostname.toLowerCase();
    const path = location.pathname.toLowerCase();
    if (host.includes("linkedin.com")) {
      return (
        path.startsWith("/jobs/") ||
        path.startsWith("/posts/") ||
        path.startsWith("/feed/update/")
      );
    }
    if (host.includes("gupy.io")) {
      if (path.includes("/candidates/")) return false;
      return path.includes("/jobs/") || path.includes("/job/");
    }
    if (host.includes("inhire.app")) {
      return path.includes("/vagas/");
    }
    // Other supported ATS/job portals: run if URL looks like a job page or has visible application form
    return (
      /\/(vaga|vagas|job|jobs|oportunidade|careers?|apply)\b/i.test(path) ||
      document.querySelector('input[type="file"], form input[type="email"]') !== null
    );
  }

  function extractPageJobContext() {
    const url = location.href;
    const host = location.hostname.toLowerCase();
    let title = "";
    let company = "";
    let pageText = "";
    const externalLinks = [];
    const recruiterEmails = [];

    if (host.includes("linkedin.com")) {
      // Strictly passive read of ONLY the right-hand job detail pane (NEVER the left search sidebar or top filter bar!)
      const detailPane =
        document.querySelector(".jobs-search__job-details--wrapper") ||
        document.querySelector(".jobs-search__job-details--container") ||
        document.querySelector(".scaffold-layout__detail") ||
        document.querySelector(".jobs-details__main-content") ||
        document.querySelector("#job-details")?.closest("section, article, div[class*='detail']") ||
        document.querySelector(".feed-shared-update-v2") ||
        document.querySelector(".jobs-description");

      const scope = detailPane || document;
      const titleEl = scope.querySelector(
        ".job-details-jobs-unified-top-card__job-title h1, " +
          ".job-details-jobs-unified-top-card__job-title, " +
          ".jobs-unified-top-card__job-title, " +
          "h1, h2"
      );
      const compEl = scope.querySelector(
        ".job-details-jobs-unified-top-card__company-name, " +
          ".jobs-unified-top-card__company-name, " +
          ".update-components-actor__name"
      );
      const rawDocTitle = (document.title || "").replace(/\s*\|\s*LinkedIn\s*$/i, "").trim();
      title = (titleEl?.innerText || rawDocTitle).split("\n")[0].trim().slice(0, 140);
      company = (compEl?.innerText || "").trim().split("\n")[0].slice(0, 90);
      pageText = (detailPane?.innerText || document.querySelector("#job-details")?.innerText || "").slice(0, 6500);
      if (!pageText) {
        pageText = (document.body?.innerText || "").slice(0, 4000);
      }

      scope.querySelectorAll("a[href]").forEach((a) => {
        const href = a.href || "";
        if (!href) return;
        if (href.startsWith("mailto:")) {
          recruiterEmails.push(href.replace(/^mailto:/i, "").split("?")[0].trim());
        } else if (href.includes(".gupy.io/") || href.includes(".inhire.app/") || href.includes("greenhouse.io") || href.includes("lever.co")) {
          if (!externalLinks.includes(href)) externalLinks.push(href);
        }
      });
    } else {
      const h1 = document.querySelector("h1");
      title = (h1?.innerText || document.title || "").trim().slice(0, 140);
      company = host.split(".")[0].replace(/-/g, " ");
      pageText = (document.body?.innerText || "").slice(0, 6500);
      document.querySelectorAll("a[href]").forEach((a) => {
        const href = a.href || "";
        if (href.startsWith("mailto:")) {
          recruiterEmails.push(href.replace(/^mailto:/i, "").split("?")[0].trim());
        }
      });
    }

    const foundEmails = pageText.match(EMAIL_RE) || [];
    for (const em of foundEmails) {
      if (!recruiterEmails.includes(em)) recruiterEmails.push(em);
    }

    return {
      url,
      title,
      company,
      page_text: pageText,
      external_links: externalLinks.slice(0, 10),
      recruiter_emails: recruiterEmails.slice(0, 5),
    };
  }

  function buildContextKey(ctx) {
    const host = location.hostname.toLowerCase();
    if (host.includes("linkedin.com")) {
      const params = new URLSearchParams(location.search);
      const jid = params.get("currentJobId") || location.pathname;
      return `${jid}|${ctx.title.slice(0, 60)}`;
    }
    return location.href.split("#")[0];
  }

  // ---------------------------------------------------------------------------
  // React-Safe Form Autofill + Cascading Dropdowns + Direct PDF Attachment
  // ---------------------------------------------------------------------------
  function setNativeValue(el, value) {
    if (!el) return false;
    const proto =
      el.tagName === "TEXTAREA"
        ? window.HTMLTextAreaElement.prototype
        : window.HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
    if (setter) {
      setter.call(el, value);
    } else {
      el.value = value;
    }
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    el.dispatchEvent(new Event("blur", { bubbles: true }));
    return true;
  }

  function formatCpf(rawCpf, hintText = "") {
    const digits = String(rawCpf || "").replace(/\D/g, "");
    if (digits.length !== 11) return rawCpf || "";
    const low = normText(hintText);
    if (
      low.includes("apenas numeros") ||
      low.includes("somente numeros") ||
      low.includes("sem pontos") ||
      low.includes("sem pontuacao") ||
      low.includes("sem traco")
    ) {
      return digits;
    }
    if (
      hintText.includes(".") ||
      hintText.includes("-") ||
      /xxx|000|999|formato/i.test(hintText)
    ) {
      return `${digits.slice(0, 3)}.${digits.slice(3, 6)}.${digits.slice(6, 9)}-${digits.slice(9)}`;
    }
    return digits;
  }

  function formatDateValue(rawDate, hintText = "", inputType = "") {
    const m = String(rawDate || "").match(/^(\d{2})\/(\d{2})\/(\d{4})$/);
    if (!m) return rawDate || "";
    const [, dd, mm, yyyy] = m;
    const low = normText(hintText);
    if (inputType === "date" || /yyyy-mm-dd|aaaa-mm-dd/i.test(low)) {
      return `${yyyy}-${mm}-${dd}`;
    }
    if (/mm\/aaaa|mm\/yyyy|mes\/ano/i.test(low)) {
      return `${mm}/${yyyy}`;
    }
    return `${dd}/${mm}/${yyyy}`;
  }

  function isVisible(el) {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden" || parseFloat(style.opacity) === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }

  function resolveFieldLabel(el) {
    const clean = (s) => String(s || "").replace(/\u00a0/g, " ").replace(/\s+/g, " ").trim();
    const isNoise = (s) => !s || /^m[aá]x\.?\s*\d+\s*caracter/i.test(s) || /^campo obrigat/i.test(s);

    const aria = clean(el.getAttribute("aria-label"));
    if (aria && aria.toLowerCase() !== "dropdown select") return aria;

    if (el.id) {
      try {
        const lf = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
        if (lf && !isNoise(clean(lf.innerText))) return clean(lf.innerText);
      } catch {}
    }

    const wrap = el.closest("label");
    if (wrap) {
      const clone = wrap.cloneNode(true);
      clone.querySelectorAll("input, select, textarea").forEach((n) => n.remove());
      const t = clean(clone.innerText);
      if (!isNoise(t)) return t;
    }

    // Walk up ONLY while container holds at most 1 single-value input control
    let cur = el.parentElement;
    for (let d = 0; d < 5 && cur && cur !== document.body; d++) {
      const cnt = cur.querySelectorAll(
        'input:not([type="hidden"]):not([type="radio"]):not([type="checkbox"]), textarea, select'
      ).length;
      if (cnt > 1) break;
      const cands = cur.querySelectorAll('label, legend, h3, h4, p, span, [class*="label"]');
      for (const c of cands) {
        if (c.contains(el)) continue;
        const t = clean(c.innerText);
        if (!isNoise(t) && t.length >= 2 && t.length <= 200) return t;
      }
      cur = cur.parentElement;
    }

    return clean(el.getAttribute("placeholder") || el.getAttribute("name") || "");
  }

  function isThirdPartyOrConditionalField(normLabel) {
    const q = String(normLabel || "").trim();
    if (!q) return false;
    const blocked = [
      "te indicou",
      "quem indicou",
      "quem te indicou",
      "pessoa que indicou",
      "pessoa que te indicou",
      "email corporativo",
      "e-mail corporativo",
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
      "ex colaborador",
      "ex-colaborador",
      "ex funcionario",
      "ex-funcionario",
    ];
    if (blocked.some((b) => q.includes(b))) return true;
    if (/^(se sim|caso sim|caso positivo|em caso positivo|if yes)\b/.test(q)) {
      if (!/(certificac|curso|idioma|ingles|habilitac|cnh)/.test(q)) return true;
    }
    return false;
  }

  function hasWord(normStr, phrase) {
    const p = normText(phrase);
    if (!p) return false;
    const esc = p.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    return new RegExp(`(?:^|[^a-z0-9])${esc}(?:[^a-z0-9]|$)`).test(normStr);
  }

  function matchDirectProfileValue(label, el, profile) {
    const low = normText(`${label} ${el.name || ""} ${el.id || ""} ${el.placeholder || ""}`);
    const lowLbl = normText(label);
    const type = (el.type || "").toLowerCase();

    if (
      low.includes("phonecountry") ||
      hasWord(low, "buscar") ||
      hasWord(low, "pesquisar") ||
      hasWord(low, "search") ||
      hasWord(lowLbl, "consentimento") ||
      isThirdPartyOrConditionalField(lowLbl) ||
      isThirdPartyOrConditionalField(low)
    ) {
      return null;
    }
    if (hasWord(lowLbl, "acessibilidade") || hasWord(lowLbl, "adaptacao")) {
      return "Não";
    }
    if (hasWord(low, "cpf")) {
      return profile.cpf ? formatCpf(profile.cpf, `${label} ${el.placeholder || ""}`) : null;
    }
    if (hasWord(low, "linkedin") || low.includes("linkedinusername")) {
      return profile.linkedin || null;
    }
    if (hasWord(low, "github") || hasWord(low, "repositorio")) {
      return profile.github || null;
    }
    if (hasWord(low, "portfolio") || hasWord(low, "website") || low.includes("site pessoal")) {
      return profile.portfolio || null;
    }
    if (type === "email" || hasWord(low, "email") || hasWord(low, "e mail")) {
      return profile.email || null;
    }
    if (type === "tel" || hasWord(low, "celular") || hasWord(low, "telefone") || hasWord(low, "whatsapp") || hasWord(low, "phone")) {
      const curVal = (el.value || "").trim();
      if (curVal.startsWith("+55")) {
        return `+55 ${profile.phone_local || profile.phone.replace(/^\+?55\s*/, "")}`;
      }
      if (document.body.innerText.includes("+55") || document.querySelector('input[name="phoneCountry"]')) {
        return profile.phone_local || profile.phone;
      }
      return profile.phone || null;
    }
    if (low.includes("nome de preferencia") || low.includes("preferred name") || low.includes("preferred_name") || low.includes("nome social") || hasWord(low, "apelido")) {
      // Leave optional Preferred/Social Name blank!
      return null;
    }
    const fullName = String(profile.full_name || "").trim();
    const parts = fullName.split(/\s+/).filter(Boolean);
    const firstName = profile.first_name || parts[0] || "";
    const lastName = profile.last_name || (parts.length > 1 ? parts.slice(1).join(" ") : "");

    if (hasWord(low, "sobrenome") || low.includes("last name") || low.includes("last_name") || hasWord(low, "lastname") || hasWord(low, "surname") || low.includes("family name")) {
      return lastName || null;
    }
    if (low.includes("primeiro nome") || low.includes("first name") || low.includes("first_name") || hasWord(low, "firstname") || low.includes("given name")) {
      return firstName || null;
    }
    if (low.includes("nome completo") || low.includes("full name") || hasWord(low, "fullname")) {
      return fullName || null;
    }
    if (hasWord(low, "nome") || low === "name") {
      // If this form ALSO has a separate Sobrenome / Last Name field (e.g. Greenhouse, Workday, Lever),
      // put ONLY first name here; otherwise put full name (e.g. InHire)!
      const hasLastNameSibling = Array.from(document.querySelectorAll('input[type="text"], input:not([type])')).some(
        (other) => {
          if (other === el || !isVisible(other)) return false;
          const ol = normText(`${resolveFieldLabel(other)} ${other.name || ""} ${other.id || ""}`);
          return hasWord(ol, "sobrenome") || ol.includes("last name") || ol.includes("last_name") || hasWord(ol, "lastname");
        }
      );
      return (hasLastNameSibling ? firstName : fullName) || null;
    }
    if (hasWord(low, "pretensao") || hasWord(low, "bolsa") || hasWord(low, "salario") || low.includes("salary")) {
      return profile.salary_brl || null;
    }
    if (hasWord(low, "cidade") || hasWord(low, "district") || hasWord(low, "municipio") || hasWord(low, "city")) {
      return profile.city || null;
    }
    if (hasWord(low, "pais") || hasWord(low, "country")) {
      return profile.country || "Brasil";
    }
    if (hasWord(low, "estado") || hasWord(low, "uf") || hasWord(low, "state")) {
      return profile.state || null;
    }
    if (hasWord(low, "certificacao") || hasWord(low, "certificacoes")) {
      return profile.certifications || null;
    }
    if (low.includes("sobre voce") || low.includes("resumo profissional") || low.includes("apresentacao pessoal")) {
      return profile.about || null;
    }
    if (hasWord(lowLbl, "curso") || hasWord(lowLbl, "graduacao") || hasWord(lowLbl, "faculdade") || hasWord(lowLbl, "universidade")) {
      return profile.course || null;
    }
    if (hasWord(lowLbl, "formatura") || lowLbl.includes("conclusao do curso") || lowLbl.includes("data de conclusao")) {
      return profile.graduation_date
        ? formatDateValue(profile.graduation_date, `${label} ${el.placeholder || ""}`, type)
        : null;
    }
    if (hasWord(lowLbl, "periodo atual") || hasWord(lowLbl, "semestre atual") || hasWord(lowLbl, "qual periodo")) {
      return profile.period || null;
    }
    return null;
  }

  function attachPdfToFileInput(resume) {
    if (!resume || !resume.pdf_base64 || !resume.filename) return false;
    const fileInput = document.querySelector('input[type="file"]');
    if (!fileInput) return false;
    try {
      const binStr = atob(resume.pdf_base64);
      const bytes = new Uint8Array(binStr.length);
      for (let i = 0; i < binStr.length; i++) {
        bytes[i] = binStr.charCodeAt(i);
      }
      const file = new File([bytes], resume.filename, { type: "application/pdf" });
      const dt = new DataTransfer();
      dt.items.add(file);
      fileInput.files = dt.files;
      fileInput.dispatchEvent(new Event("input", { bubbles: true }));
      fileInput.dispatchEvent(new Event("change", { bubbles: true }));
      return true;
    } catch (err) {
      console.warn("[Vaga-Agent] Falha ao anexar PDF via DataTransfer:", err);
      return false;
    }
  }

  function downloadResumePdf(resume) {
    if (!resume || !resume.pdf_base64) return;
    const binStr = atob(resume.pdf_base64);
    const bytes = new Uint8Array(binStr.length);
    for (let i = 0; i < binStr.length; i++) bytes[i] = binStr.charCodeAt(i);
    const blob = new Blob([bytes], { type: "application/pdf" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = resume.filename || "curriculo_sob_medida.pdf";
    document.body.appendChild(a);
    a.click();
    setTimeout(() => {
      URL.revokeObjectURL(a.href);
      a.remove();
    }, 1000);
  }

  function bestOptionMatch(answer, options) {
    const a = normText(answer);
    if (!a || !options.length) return -1;
    let bestIdx = -1;
    let bestScore = 0;
    options.forEach((raw, idx) => {
      const o = normText(raw);
      if (!o) return;
      let s = 0;
      if (o === a) s = 1.0;
      else if (o.startsWith(a) || a.startsWith(o)) s = 0.94;
      else if (o.includes(a) || a.includes(o)) s = 0.88;
      if (s > bestScore) {
        bestScore = s;
        bestIdx = idx;
      }
    });
    return bestScore >= 0.8 ? bestIdx : -1;
  }

  async function fillCascadingDropdowns(profile, contractType, workMode) {
    let filled = 0;
    for (let pass = 0; pass < 2; pass++) {
      let passChanged = false;
      const dds = Array.from(
        document.querySelectorAll('.react-dropdown-select, [role="combobox"], button[aria-haspopup="listbox"]')
      ).filter((el) => isVisible(el) && !el.disabled);

      for (const dd of dds) {
        const curTxt = (dd.innerText || dd.value || "").trim();
        const lowCur = normText(curTxt);
        if (curTxt.includes("+55") || curTxt.includes("BR+") || dd.querySelector('input[name="phoneCountry"]')) {
          continue;
        }
        const isPlaceholder =
          !lowCur ||
          lowCur.startsWith("selecione") ||
          lowCur.startsWith("informe") ||
          lowCur.startsWith("escolha") ||
          lowCur.startsWith("digite") ||
          lowCur.startsWith("select");
        if (curTxt && !isPlaceholder) continue;

        let label = resolveFieldLabel(dd);
        if (!label || normText(label) === "dropdown select") {
          const inp = dd.querySelector("input[name]");
          label = inp?.name || curTxt;
        }
        const lowLbl = normText(label);
        if (lowLbl.includes("codigo do pais") || lowLbl.includes("ddi") || lowLbl.includes("idioma da pagina")) {
          continue;
        }

        let targetVal = null;
        let searchQuery = null;
        if (lowLbl.includes("pais") || lowLbl.includes("country")) {
          targetVal = profile.country || "Brasil";
          searchQuery = targetVal;
        } else if (lowLbl.includes("cidade") || lowLbl.includes("district") || lowLbl.includes("municipio")) {
          targetVal = profile.city || "Cornélio Procópio - PR";
          searchQuery = profile.city_base || targetVal.split(/[-,/]/)[0].trim();
        } else if (lowLbl.includes("estado") || lowLbl.includes("state")) {
          targetVal = profile.state || "Paraná";
          searchQuery = targetVal;
        }

        if (!targetVal) {
          // Ask companion QAManager for custom dropdown labels!
          const ansRes = await apiCall("/api/extension/answer-fields", "POST", {
            questions: [{ id: "dd", label, options: [] }],
            contract_type: contractType,
            work_mode: workMode,
          });
          targetVal = ansRes?.answers?.dd || null;
          searchQuery = targetVal;
        }
        if (!targetVal) continue;

        dd.scrollIntoView({ block: "center", behavior: "instant" });
        dd.click();
        await sleep(380);

        const searchInp = document.querySelector(
          '.react-dropdown-select-dropdown input[type="text"], [role="list"] input[type="text"], [role="listbox"] input[type="text"]'
        );
        if (searchInp && isVisible(searchInp) && searchQuery) {
          setNativeValue(searchInp, searchQuery.slice(0, 40));
          await sleep(550);
        }

        const optEls = Array.from(
          document.querySelectorAll('[role="option"], [role="listbox"] li, .react-dropdown-select-item')
        ).filter(isVisible);
        const optLabels = optEls.map((o) => (o.innerText || o.getAttribute("aria-label") || "").trim());

        let idx = bestOptionMatch(targetVal, optLabels);
        if (idx < 0 && searchQuery) idx = bestOptionMatch(searchQuery, optLabels);

        if (idx >= 0 && optEls[idx]) {
          optEls[idx].click();
          await sleep(550);
          filled += 1;
          passChanged = true;
        } else {
          document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
          await sleep(150);
        }
      }
      if (!passChanged) break;
    }
    return filled;
  }

  async function autofillCurrentStep(prep) {
    const { profile, resume, contract_type, work_mode } = prep;
    let filledCount = 0;

    // 1. Standalone LGPD / Terms checkboxes
    document.querySelectorAll('input[type="checkbox"]').forEach((cb) => {
      if (!isVisible(cb) || cb.disabled || cb.checked) return;
      const lbl = normText(resolveFieldLabel(cb));
      if (/(concordo|termos|privacidade|lgpd|declaro|autorizo|politica)/.test(lbl)) {
        cb.click();
        filledCount += 1;
      }
    });

    // 2. Text / email / tel / url / number / textarea inputs
    const unknownFields = [];
    const inputs = Array.from(
      document.querySelectorAll(
        'input[type="text"], input[type="email"], input[type="tel"], input[type="url"], input[type="number"], input:not([type]), textarea'
      )
    );
    inputs.forEach((el, idx) => {
      if (!isVisible(el) || el.disabled || el.readOnly) return;
      // NEVER type arbitrary free text into a React-Select / ARIA combobox input — let fillCascadingDropdowns pick from REAL options!
      const elRole = (el.getAttribute("role") || "").toLowerCase();
      if (
        elRole === "combobox" ||
        el.getAttribute("aria-autocomplete") === "list" ||
        el.closest(".react-dropdown-select, .select__control")
      ) {
        return;
      }
      const curVal = (el.value || "").trim();
      const isBareTel = (el.type || "").toLowerCase() === "tel" && /^\+?\d{1,3}$/.test(curVal);
      if (curVal && !isBareTel) return;

      const label = resolveFieldLabel(el);
      if (!label) return;
      const lowSkip = normText(`${label} ${el.name || ""} ${el.id || ""}`);
      if (
        lowSkip.includes("nome de preferencia") ||
        lowSkip.includes("preferred name") ||
        lowSkip.includes("preferred_name") ||
        lowSkip.includes("nome social") ||
        lowSkip.includes("apelido") ||
        isThirdPartyOrConditionalField(normText(label)) ||
        isThirdPartyOrConditionalField(lowSkip)
      ) {
        return;
      }
      const direct = matchDirectProfileValue(label, el, profile);
      if (direct) {
        setNativeValue(el, direct);
        filledCount += 1;
      } else {
        unknownFields.push({ id: `f_${idx}`, el, label, kind: "input", options: [] });
      }
    });

    // 3. Native <select> elements
    const selects = Array.from(document.querySelectorAll("select")).filter((s) => isVisible(s) && !s.disabled);
    selects.forEach((sel, idx) => {
      const curVal = (sel.value || "").trim();
      if (curVal && !["", "0", "selecione", "select"].includes(curVal.toLowerCase())) return;
      const label = resolveFieldLabel(sel);
      if (!label) return;
      const opts = Array.from(sel.options)
        .map((o) => ({ value: o.value, text: (o.innerText || "").trim() }))
        .filter((o) => o.value && o.text && !/^selecione/i.test(o.text));
      if (!opts.length) return;
      unknownFields.push({
        id: `s_${idx}`,
        el: sel,
        label,
        kind: "select",
        optPairs: opts,
        options: opts.map((o) => o.text),
      });
    });

    // 4. Radio groups
    const radioGroups = new Map();
    document.querySelectorAll('input[type="radio"]').forEach((r) => {
      if (!isVisible(r) || r.disabled || !r.name) return;
      if (!radioGroups.has(r.name)) radioGroups.set(r.name, []);
      radioGroups.get(r.name).push(r);
    });
    let rIdx = 0;
    for (const [rname, nodes] of radioGroups.entries()) {
      if (nodes.some((n) => n.checked)) continue;
      const fs = nodes[0].closest('fieldset, [role="radiogroup"]');
      const qLabel =
        fs?.querySelector("legend, h3, h4, p")?.innerText?.trim() ||
        resolveFieldLabel(nodes[0]) ||
        rname;
      const opts = nodes.map((n) => ({
        node: n,
        text: (n.closest("label")?.innerText || n.value || "").trim(),
      }));
      unknownFields.push({
        id: `r_${rIdx++}`,
        label: qLabel,
        kind: "radio",
        optNodes: opts,
        options: opts.map((o) => o.text),
      });
    }

    // 5. Query Companion QAManager for any remaining custom fields
    if (unknownFields.length) {
      const qPayload = unknownFields.map((u) => ({ id: u.id, label: u.label, options: u.options }));
      const ansResp = await apiCall("/api/extension/answer-fields", "POST", {
        questions: qPayload,
        contract_type,
        work_mode,
      });
      const answers = ansResp?.answers || {};
      for (const u of unknownFields) {
        const ans = answers[u.id];
        if (!ans) continue;
        if (u.kind === "input") {
          setNativeValue(u.el, ans);
          filledCount += 1;
        } else if (u.kind === "select") {
          const mi = bestOptionMatch(ans, u.options);
          if (mi >= 0) {
            u.el.value = u.optPairs[mi].value;
            u.el.dispatchEvent(new Event("change", { bubbles: true }));
            filledCount += 1;
          }
        } else if (u.kind === "radio") {
          const mi = bestOptionMatch(ans, u.options);
          if (mi >= 0) {
            u.optNodes[mi].node.click();
            filledCount += 1;
          }
        }
      }
    }

    // 6. Cascading searchable React dropdowns (InHire Country -> City!)
    filledCount += await fillCascadingDropdowns(profile, contract_type, work_mode);

    // 7. Attach tailored 1-page PDF directly into <input type="file">
    const pdfAttached = attachPdfToFileInput(resume);

    return { filledCount, pdfAttached };
  }

  // ---------------------------------------------------------------------------
  // Orchestrated User-Visible Flows
  // ---------------------------------------------------------------------------
  async function runBackstageFlow(ctx, analysis, force = false) {
    renderCard({
      state: "info",
      heading: "Vaga-Agent · 2º Plano",
      title: analysis.title || ctx.title,
      text: "Capturando vaga e enviando para preenchimento automático em segundo plano...",
    });
    const res = await apiCall("/api/extension/backstage", "POST", {
      ...ctx,
      backstage_url: analysis.backstage_url || ctx.url,
      recruiter_email: analysis.recruiter_email || "",
      force,
    });
    if (!res.ok) {
      renderCard({
        state: "warn",
        title: "Erro ao enviar em 2º plano",
        text: res.error || "Não foi possível comunicar com o servidor.",
      });
      return;
    }
    const isGupyTab = location.hostname.toLowerCase().includes("gupy.io");
    renderCard({
      state: "ok",
      heading: "Vaga-Agent · Em 2º Plano",
      title: res.title || analysis.title,
      pills: [
        { text: `Match ${res.match_score ?? analysis.match_score}%`, cls: "va-pill-ok" },
        { text: (res.track || analysis.track || "TI").toUpperCase(), cls: "va-pill-match" },
      ],
      text:
        res.message +
        (isGupyTab ? "\n\n💡 Você já pode fechar esta aba da Gupy se quiser — eu aviso tudo no Telegram!" : ""),
    });
  }

  async function runAutofillFlow(ctx, analysis, force = false) {
    renderCard({
      state: "info",
      heading: "Vaga-Agent · Preenchendo",
      title: analysis.title || ctx.title,
      pills: [
        { text: `Match ${analysis.match_score}%`, cls: "va-pill-match" },
        { text: (analysis.track || "TI").toUpperCase() },
      ],
      text: "Gerando seu currículo PDF sob medida e preenchendo seus dados no formulário...",
    });

    const prep = await apiCall("/api/extension/prepare-autofill", "POST", { ...ctx, force });
    if (!prep.ok) {
      renderCard({
        state: "warn",
        title: "Falha ao preparar preenchimento",
        text: prep.error || "Erro de conexão com o Vaga-Agent.",
      });
      return;
    }
    lastPreparedData = prep;

    if (analysis.mode === "linkedin_only") {
      renderCard({
        state: "ok",
        heading: "Vaga-Agent · CV Pronto",
        title: prep.title,
        pills: [
          { text: `Match ${prep.match_score}%`, cls: "va-pill-ok" },
          { text: `Trilha ${(prep.track || "").toUpperCase()}`, cls: "va-pill-match" },
        ],
        text: `Currículo sob medida gerado (${prep.resume.filename})! Clique abaixo para baixar e enviar com segurança.`,
        buttons: [
          {
            label: "📄 Baixar CV PDF",
            cls: "va-btn-primary",
            onClick: () => downloadResumePdf(prep.resume),
          },
          {
            label: "✅ Marcar Aplicada",
            cls: "va-btn-success",
            onClick: () => handleMarkApplied(prep, ctx),
          },
        ],
      });
      return;
    }

    const { filledCount, pdfAttached } = await autofillCurrentStep(prep);
    renderCard({
      state: "ok",
      heading: "Vaga-Agent · Pronto!",
      title: prep.title,
      pills: [
        { text: `Match ${prep.match_score}%`, cls: "va-pill-ok" },
        { text: `Trilha ${(prep.track || "").toUpperCase()}`, cls: "va-pill-match" },
        { text: `${filledCount} campos`, cls: "va-pill-ok" },
      ],
      text:
        (pdfAttached
          ? `✅ Preenchi ${filledCount} campos e anexei o CV sob medida (${prep.resume.filename})!\nRevise e clique em Continuar / Enviar.`
          : `✅ Preenchi ${filledCount} campos! Clique em "Baixar CV PDF" se precisar anexar manualmente.`),
      buttons: [
        {
          label: "🔁 Preencher etapa atual",
          cls: "va-btn-ghost",
          onClick: async () => {
            const r2 = await autofillCurrentStep(prep);
            renderCard({
              state: "ok",
              title: prep.title,
              text: `✅ Etapa atual atualizada (${r2.filledCount} campos preenchidos)!`,
              buttons: [
                { label: "📄 Baixar CV PDF", cls: "va-btn-primary", onClick: () => downloadResumePdf(prep.resume) },
                { label: "✅ Marcar Aplicada", cls: "va-btn-success", onClick: () => handleMarkApplied(prep, ctx) },
              ],
            });
          },
        },
        {
          label: "📄 Baixar CV PDF",
          cls: "va-btn-primary",
          onClick: () => downloadResumePdf(prep.resume),
        },
        {
          label: "✅ Marcar Aplicada",
          cls: "va-btn-success",
          onClick: () => handleMarkApplied(prep, ctx),
        },
      ],
    });
  }

  async function handleMarkApplied(prep, ctx) {
    const res = await apiCall("/api/extension/mark-applied", "POST", {
      job_id: prep?.job_id,
      url: ctx.url,
      title: prep?.title || ctx.title,
      company: prep?.company || ctx.company,
    });
    if (res.ok) {
      renderCard({
        state: "ok",
        heading: "Vaga-Agent · Registrada",
        title: prep?.title || ctx.title,
        text: "✅ Vaga marcada como APLICADA! Ela já entrou no seu relatório diário e no Telegram.",
      });
    }
  }

  async function analyzeAndAct(forceReset = false) {
    if (isBusy) return;
    if (!isSupportedJobView()) return;

    const cfg = await getConfig();
    if (!cfg.enabled && !forceReset) return;
    if (!cfg.apiKey) {
      if (forceReset) {
        renderCard({
          state: "warn",
          title: "Configuração pendente",
          text: "Abra o ícone da extensão Vaga-Agent no navegador e cole o IP do servidor e sua EXTENSION_API_KEY.",
        });
      }
      return;
    }

    const ctx = extractPageJobContext();
    if (!ctx.title && ctx.page_text.length < 120) return;

    const ctxKey = buildContextKey(ctx);
    if (!forceReset && (ctxKey === lastContextKey || ignoredKeys.has(ctxKey))) return;

    isBusy = true;
    lastContextKey = ctxKey;
    try {
      renderCard({
        state: "info",
        heading: "Vaga-Agent · Analisando",
        title: ctx.title.slice(0, 75),
        text: "Verificando se esta vaga faz sentido para o seu perfil antes de preencher...",
      });

      const analysis = await apiCall("/api/extension/analyze", "POST", ctx);
      if (!analysis.ok) {
        renderCard({
          state: "warn",
          title: "Sem conexão com o Vaga-Agent",
          text: analysis.error || "Verifique o servidor na extensão.",
        });
        return;
      }

      if (analysis.decision === "already_applied") {
        renderCard({
          state: "ok",
          heading: "Vaga-Agent · Já Aplicada",
          title: analysis.title,
          pills: [{ text: `Vaga #${analysis.job_id}`, cls: "va-pill-ok" }],
          text: analysis.summary_reason,
        });
        return;
      }

      // DOES NOT MAKE SENSE -> Ask user with concise argument BEFORE filling anything!
      if (analysis.decision === "confirm") {
        const isBackstage = analysis.mode === "backstage_gupy" || analysis.mode === "backstage_email";
        renderCard({
          state: "warn",
          heading: "Vaga-Agent · Tem certeza?",
          title: analysis.title,
          pills: [
            { text: `Match ${analysis.match_score}%`, cls: "va-pill-warn" },
            { text: (analysis.track || "TI").toUpperCase() },
          ],
          text: `⚠️ Não recomendo automaticamente:\n${analysis.summary_reason}\n\nVocê tem certeza que deseja prosseguir com esta vaga?`,
          buttons: [
            {
              label: isBackstage ? "🚀 Enviar em 2º plano mesmo assim" : "✍️ Preencher mesmo assim",
              cls: "va-btn-warn",
              onClick: () =>
                isBackstage ? runBackstageFlow(ctx, analysis, true) : runAutofillFlow(ctx, analysis, true),
            },
            {
              label: "Ignorar",
              cls: "va-btn-ghost",
              onClick: () => {
                ignoredKeys.add(ctxKey);
                removeCard();
              },
            },
          ],
        });
        return;
      }

      // MAKES SENSE (decision === "proceed")!
      if (analysis.mode === "backstage_gupy" || analysis.mode === "backstage_email") {
        if (cfg.autoBackstage) {
          await runBackstageFlow(ctx, analysis, false);
        } else {
          renderCard({
            state: "ok",
            title: analysis.title,
            pills: [
              { text: `Match ${analysis.match_score}%`, cls: "va-pill-ok" },
              { text: (analysis.track || "TI").toUpperCase(), cls: "va-pill-match" },
            ],
            text: `${analysis.summary_reason}\nVaga compatível com preenchimento automático em 2º plano!`,
            buttons: [
              {
                label: "🚀 Pegar e preencher em 2º plano",
                cls: "va-btn-primary",
                onClick: () => runBackstageFlow(ctx, analysis, false),
              },
            ],
          });
        }
        return;
      }

      if (analysis.mode === "autofill_portal") {
        if (cfg.autoFill) {
          await runAutofillFlow(ctx, analysis, false);
        } else {
          renderCard({
            state: "ok",
            title: analysis.title,
            pills: [
              { text: `Match ${analysis.match_score}%`, cls: "va-pill-ok" },
              { text: (analysis.track || "TI").toUpperCase(), cls: "va-pill-match" },
            ],
            text: analysis.summary_reason,
            buttons: [
              {
                label: "⚡ Gerar CV e preencher agora",
                cls: "va-btn-primary",
                onClick: () => runAutofillFlow(ctx, analysis, false),
              },
            ],
          });
        }
        return;
      }

      // LinkedIn job without external Gupy/email -> instant match feedback + 1-click tailored CV!
      renderCard({
        state: "ok",
        heading: "Vaga-Agent · Boa Vaga!",
        title: analysis.title,
        pills: [
          { text: `Match ${analysis.match_score}%`, cls: "va-pill-ok" },
          { text: `Trilha ${(analysis.track || "TI").toUpperCase()}`, cls: "va-pill-match" },
        ],
        text: `${analysis.summary_reason}\nSe o botão "Candidatar-se" abrir Gupy ou InHire, eu assumo lá automaticamente!`,
        buttons: [
          {
            label: "📄 Gerar CV Sob Medida",
            cls: "va-btn-primary",
            onClick: () => runAutofillFlow(ctx, analysis, false),
          },
          {
            label: "✅ Marcar Aplicada",
            cls: "va-btn-success",
            onClick: () => handleMarkApplied({ title: analysis.title, company: analysis.company }, ctx),
          },
        ],
      });
    } finally {
      isBusy = false;
    }
  }

  // Listen for manual triggers from the extension popup
  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    (async () => {
      if (msg.type === "TRIGGER_ANALYZE") {
        await analyzeAndAct(true);
        sendResponse({ ok: true, message: "Análise iniciada na aba!" });
        return;
      }
      if (msg.type === "TRIGGER_FILL_STEP") {
        if (lastPreparedData) {
          const r = await autofillCurrentStep(lastPreparedData);
          sendResponse({ ok: true, message: `Preenchi ${r.filledCount} campos na etapa atual!` });
        } else {
          await analyzeAndAct(true);
          sendResponse({ ok: true, message: "Analisando e preenchendo a aba!" });
        }
        return;
      }
      sendResponse({ ok: false });
    })();
    return true;
  });

  // Initial trigger + SPA navigation observer (for LinkedIn Jobs & React SPAs)
  setTimeout(() => analyzeAndAct(false), 1600);
  setInterval(() => {
    if (!isBusy && isSupportedJobView()) {
      const ctx = extractPageJobContext();
      const key = buildContextKey(ctx);
      if (key && key !== lastContextKey && !ignoredKeys.has(key)) {
        analyzeAndAct(false);
      }
    }
  }, 1800);
})();

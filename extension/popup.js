const els = {
  enabled: document.getElementById("chkEnabled"),
  autoFill: document.getElementById("chkAutoFill"),
  autoBackstage: document.getElementById("chkAutoBackstage"),
  server: document.getElementById("inpServer"),
  key: document.getElementById("inpKey"),
  btnSave: document.getElementById("btnSave"),
  btnTest: document.getElementById("btnTest"),
  btnRunTab: document.getElementById("btnRunTab"),
  btnStepFill: document.getElementById("btnStepFill"),
  connBadge: document.getElementById("connBadge"),
  statusMsg: document.getElementById("statusMsg"),
};

function setStatus(text, isError = false) {
  els.statusMsg.textContent = text;
  els.statusMsg.style.color = isError ? "#fca5a5" : "#6ee7b7";
}

function setBadge(ok, label) {
  els.connBadge.textContent = label;
  els.connBadge.className = "badge " + (ok ? "ok" : "err");
}

async function saveConfig() {
  const config = {
    enabled: els.enabled.checked,
    autoFill: els.autoFill.checked,
    autoBackstage: els.autoBackstage.checked,
    serverUrl: els.server.value.trim() || "http://127.0.0.1:8765",
    apiKey: els.key.value.trim(),
  };
  await chrome.runtime.sendMessage({ type: "SET_CONFIG", config });
  return config;
}

async function testConnection(overrideConfig = null) {
  setStatus("Testando conexão...");
  const res = await chrome.runtime.sendMessage({
    type: "API_CALL",
    endpoint: "/api/extension/auth-check",
    method: "GET",
    overrideConfig,
  });
  if (res && res.ok) {
    setBadge(true, "Conectado");
    setStatus("✅ Conectado e autenticado ao Vaga-Agent!");
  } else {
    setBadge(false, "Erro");
    setStatus(`❌ ${res?.error || "Sem resposta do servidor."}`, true);
  }
}

async function sendToActiveTab(message) {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tabs || !tabs[0]?.id) {
    setStatus("Nenhuma aba ativa encontrada.", true);
    return;
  }
  chrome.tabs.sendMessage(tabs[0].id, message, (resp) => {
    if (chrome.runtime.lastError) {
      setStatus("Recarregue a página da vaga (F5) ou abra um portal suportado.", true);
      return;
    }
    if (resp?.ok) {
      setStatus(resp.message || "Executado na aba atual!");
    } else {
      setStatus(resp?.error || "Não foi possível executar nesta aba.", true);
    }
  });
}

(async () => {
  const resp = await chrome.runtime.sendMessage({ type: "GET_CONFIG" });
  const cfg = resp?.config || {};
  els.enabled.checked = cfg.enabled !== false;
  els.autoFill.checked = cfg.autoFill !== false;
  els.autoBackstage.checked = cfg.autoBackstage !== false;
  els.server.value = cfg.serverUrl || "http://127.0.0.1:8765";
  els.key.value = cfg.apiKey || "";
  if (cfg.apiKey) {
    testConnection(cfg);
  }
})();

for (const chk of [els.enabled, els.autoFill, els.autoBackstage]) {
  chk.addEventListener("change", async () => {
    await saveConfig();
    setStatus("Preferência salva!");
  });
}

els.btnSave.addEventListener("click", async () => {
  const cfg = await saveConfig();
  await testConnection(cfg);
});

els.btnTest.addEventListener("click", async () => {
  const cfg = await saveConfig();
  await testConnection(cfg);
});

els.btnRunTab.addEventListener("click", async () => {
  await saveConfig();
  await sendToActiveTab({ type: "TRIGGER_ANALYZE", forceReset: true });
});

els.btnStepFill.addEventListener("click", async () => {
  await saveConfig();
  await sendToActiveTab({ type: "TRIGGER_FILL_STEP" });
});

const DEFAULT_CONFIG = {
  enabled: true,
  autoFill: true,
  autoBackstage: true,
  serverUrl: "http://127.0.0.1:8765",
  apiKey: "",
};

async function getConfig() {
  const stored = await chrome.storage.local.get(DEFAULT_CONFIG);
  return { ...DEFAULT_CONFIG, ...stored };
}

async function callCompanionApi(endpoint, method = "POST", body = null, overrideConfig = null) {
  const cfg = overrideConfig ? { ...(await getConfig()), ...overrideConfig } : await getConfig();
  const baseUrl = String(cfg.serverUrl || DEFAULT_CONFIG.serverUrl).trim().replace(/\/+$/, "");
  const headers = { "Content-Type": "application/json" };
  if (cfg.apiKey) {
    headers["X-Extension-Key"] = String(cfg.apiKey).trim();
  }
  const init = { method, headers };
  if (body !== null && method !== "GET") {
    init.body = JSON.stringify(body);
  }
  const resp = await fetch(`${baseUrl}${endpoint}`, init);
  const text = await resp.text();
  let data = {};
  try {
    data = JSON.parse(text);
  } catch {
    data = { ok: false, error: text.slice(0, 200) || `HTTP ${resp.status}` };
  }
  if (!resp.ok) {
    return { ok: false, status: resp.status, error: data.error || `HTTP ${resp.status}` };
  }
  return data;
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  (async () => {
    try {
      if (msg.type === "GET_CONFIG") {
        sendResponse({ ok: true, config: await getConfig() });
        return;
      }
      if (msg.type === "SET_CONFIG") {
        await chrome.storage.local.set(msg.config || {});
        sendResponse({ ok: true, config: await getConfig() });
        return;
      }
      if (msg.type === "API_CALL") {
        const res = await callCompanionApi(
          msg.endpoint,
          msg.method || "POST",
          msg.payload ?? null,
          msg.overrideConfig || null
        );
        sendResponse(res);
        return;
      }
      sendResponse({ ok: false, error: "Tipo de mensagem desconhecido." });
    } catch (err) {
      sendResponse({
        ok: false,
        error: `Falha ao conectar no servidor Vaga-Agent (${err?.message || err}). Verifique IP/porta e se o container está rodando.`,
      });
    }
  })();
  return true; // keep channel open for async response
});

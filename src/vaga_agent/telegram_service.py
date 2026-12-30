from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx

from .browser_lock import is_manual_control_active, set_manual_control
from .config import Settings
from .database import Database
from .models import JobStatus
from .qa_manager import QAManager

logger = logging.getLogger(__name__)

TAG_Q_PREFIX_RE = re.compile(r"^\s*#?Q(\d+)\s*[:\-–—]?\s*(.+)$", re.IGNORECASE | re.DOTALL)
TAG_F_PREFIX_RE = re.compile(r"^\s*#?F(\d+)\s*[:\-–—]?\s*(.+)$", re.IGNORECASE | re.DOTALL)
JOB_ID_MENTION_RE = re.compile(r"(?:#|vaga\s+#?|id\s+#?)(\d{1,6})\b", re.IGNORECASE)

TELEGRAM_BOT_COMMANDS: list[dict[str, str]] = [
    {"command": "status", "description": "Resumo do dia (aplicadas hoje) e fila"},
    {"command": "pendentes", "description": "Listar vagas aguardando ação humana"},
    {"command": "aplicadas", "description": "Ver vagas aplicadas hoje e recentes"},
    {"command": "pj", "description": "Ver vagas PJ separadas para análise"},
    {"command": "perguntas", "description": "Listar perguntas #Q abertas"},
    {"command": "melhorias", "description": "Ver regras aprendidas com feedbacks"},
    {"command": "relatorio", "description": "Enviar o relatório diário agora"},
    {"command": "pausar", "description": "Pausar navegador da IA (usar noVNC)"},
    {"command": "retomar", "description": "Devolver o navegador para a IA"},
    {"command": "ajuda", "description": "Como usar comandos e o chatbot"},
]

_CHAT_STOPWORDS = {
    "a", "o", "as", "os", "de", "da", "do", "das", "dos", "e", "em", "na", "no", "nas", "nos",
    "que", "qual", "quais", "como", "por", "para", "pra", "com", "sem", "um", "uma", "uns", "umas",
    "tem", "tenho", "esta", "estao", "estão", "está", "foi", "foram", "ser", "seria", "seriam",
    "essa", "essas", "esse", "esses", "isso", "isto", "aqui", "ali", "me", "meu", "minha", "voce",
    "você", "ele", "ela", "eles", "elas", "vaga", "vagas", "aberto", "abertas", "aberta", "mostra",
    "mostrar", "mostre", "lista", "listar", "liste", "fala", "fale", "diga", "ver", "sobre", "hoje",
    "agora", "mais", "menos", "todas", "todos", "alguma", "algumas", "quantas", "quantos", "onde",
}


def _compact_url(url: str) -> str:
    """Shortens noisy Indeed click-tracking redirect URLs to clean canonical job links."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        if "indeed." in (parsed.netloc or "").lower() and "/rc/clk" in parsed.path:
            jk = (parse_qs(parsed.query).get("jk") or [""])[0].strip()
            if jk:
                return f"https://{parsed.netloc}/viewjob?jk={jk}"
    except Exception:
        pass
    return raw


def _short_reason(text: str, limit: int = 95) -> str:
    clean = re.sub(r"\s+", " ", (text or "")).strip()
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


class TelegramService:
    """
    Bidirectional Telegram bot service:
    - Native Telegram `☰` Menu Button with all slash commands (`setMyCommands` + `setChatMenuButton`)
    - Real-time alerts (PJ review, CAPTCHA pause, daily summary, applied confirmations)
    - Human-action interactive inline buttons: `✅ Deu certo (Aplicada)` and `❌ Não deu certo`
    - Interactive Q&A loop for Gupy/portal custom questions (`#Q<id>`) with permanent SQLite memory
    - Read-only conversational chatbot grounded 100% in live SQLite data (Gemini + deterministic fallback)
    - Remote control commands: `/status`, `/pendentes`, `/aplicadas`, `/pj`, `/perguntas`,
      `/melhorias`, `/relatorio`, `/pausar`, `/retomar`, `/ajuda`.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._chat_history: list[tuple[str, str]] = []

    @property
    def is_configured(self) -> bool:
        return bool(self.settings.telegram_bot_token and self.settings.telegram_chat_id)

    def register_bot_commands(self) -> bool:
        """Registers the Telegram `☰` menu button and slash-command list so commands appear in the UI."""
        if not self.is_configured:
            return False
        base = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}"
        ok = False
        try:
            with httpx.Client(timeout=15.0) as client:
                r1 = client.post(f"{base}/setMyCommands", json={"commands": TELEGRAM_BOT_COMMANDS})
                ok = r1.status_code == 200 and bool((r1.json() or {}).get("ok"))
                # Enable the native 3-bar Menu button ("commands") both globally and for the user's chat
                client.post(f"{base}/setChatMenuButton", json={"menu_button": {"type": "commands"}})
                client.post(
                    f"{base}/setChatMenuButton",
                    json={"chat_id": self.settings.telegram_chat_id, "menu_button": {"type": "commands"}},
                )
            if ok:
                logger.info("Registered %d Telegram menu commands (☰).", len(TELEGRAM_BOT_COMMANDS))
            else:
                logger.warning("Telegram setMyCommands failed (HTTP %d): %s", r1.status_code, r1.text[:200])
        except Exception as exc:
            logger.warning("Telegram register_bot_commands failed: %s", exc)
        return ok

    def send_chat_action(self, action: str = "typing") -> None:
        if not self.is_configured:
            return
        url = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/sendChatAction"
        try:
            with httpx.Client(timeout=8.0) as client:
                client.post(url, json={"chat_id": self.settings.telegram_chat_id, "action": action})
        except Exception:
            pass

    def send_long_text(self, text: str, reply_to_message_id: int | None = None, chunk_size: int = 3800) -> list[int]:
        """Splits long messages cleanly on line boundaries so Telegram never truncates lists."""
        clean = (text or "").strip()
        if not clean:
            return []
        if len(clean) <= chunk_size:
            mid = self.send_text_with_id(clean, reply_to_message_id=reply_to_message_id)
            return [mid] if mid else []

        chunks: list[str] = []
        buf: list[str] = []
        buf_len = 0
        for line in clean.splitlines():
            # Split single ultra-long line if needed
            if len(line) > chunk_size:
                if buf:
                    chunks.append("\n".join(buf))
                    buf, buf_len = [], 0
                for i in range(0, len(line), chunk_size):
                    chunks.append(line[i : i + chunk_size])
                continue
            added = len(line) + (1 if buf else 0)
            if buf and buf_len + added > chunk_size:
                chunks.append("\n".join(buf))
                buf = [line]
                buf_len = len(line)
            else:
                buf.append(line)
                buf_len += added
        if buf:
            chunks.append("\n".join(buf))

        sent_ids: list[int] = []
        for idx, chunk in enumerate(chunks):
            mid = self.send_text_with_id(
                chunk,
                reply_to_message_id=reply_to_message_id if idx == 0 else None,
            )
            if mid:
                sent_ids.append(mid)
        return sent_ids

    def send_text_with_id(
        self,
        text: str,
        reply_to_message_id: int | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> int | None:
        if not self.is_configured:
            return None
        url = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": self.settings.telegram_chat_id,
            "text": text[:4000],
            "disable_web_page_preview": True,
        }
        if reply_to_message_id:
            payload["reply_to_message_id"] = int(reply_to_message_id)
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(url, json=payload)
                if resp.status_code != 200:
                    logger.warning("Telegram send_text failed (HTTP %d): %s", resp.status_code, resp.text[:200])
                    return None
                data = resp.json()
                return int((data.get("result") or {}).get("message_id") or 0) or None
        except Exception as exc:
            logger.warning("Telegram send_text failed: %s", exc)
            return None

    def send_text(self, text: str) -> bool:
        return self.send_text_with_id(text) is not None

    def send_document(self, file_path: str, caption: str = "") -> bool:
        """Sends a file (e.g., tailored 1-page resume PDF) directly to Telegram so Gmail inbox stays clean."""
        if not self.is_configured or not file_path:
            return False
        from pathlib import Path

        p = Path(file_path)
        if not p.exists():
            return False
        url = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/sendDocument"
        try:
            with open(p, "rb") as fh, httpx.Client(timeout=25.0) as client:
                resp = client.post(
                    url,
                    data={"chat_id": self.settings.telegram_chat_id, "caption": caption[:900]},
                    files={"document": (p.name, fh, "application/pdf")},
                )
                if resp.status_code != 200:
                    logger.warning("Telegram send_document failed (HTTP %d): %s", resp.status_code, resp.text[:200])
                    return False
            return True
        except Exception as exc:
            logger.warning("Telegram send_document failed: %s", exc)
            return False

    def _answer_callback_query(self, callback_query_id: str, text: str = "") -> None:
        if not self.is_configured or not callback_query_id:
            return
        url = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/answerCallbackQuery"
        try:
            with httpx.Client(timeout=10.0) as client:
                client.post(url, json={"callback_query_id": callback_query_id, "text": text[:180]})
        except Exception:
            pass

    def _clear_inline_keyboard(self, message_id: int) -> None:
        if not self.is_configured or not message_id:
            return
        url = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/editMessageReplyMarkup"
        try:
            with httpx.Client(timeout=10.0) as client:
                client.post(
                    url,
                    json={
                        "chat_id": self.settings.telegram_chat_id,
                        "message_id": int(message_id),
                        "reply_markup": {"inline_keyboard": []},
                    },
                )
        except Exception:
            pass

    def send_human_action_prompt(
        self,
        job_id: int,
        job_title: str,
        company: str,
        job_url: str,
        reason: str,
    ) -> int | None:
        """Sends a human-action alert with two inline buttons: `✅ Deu certo (Aplicada)` and `❌ Não deu certo`."""
        text = (
            f"⏸️ Ação humana necessária (#{job_id}): {job_title} ({company})\n"
            f"Motivo: {reason}\n"
            f"Link: {job_url}\n\n"
            f"💡 Abra o link no navegador OU assuma o noVNC sem a IA mexer:\n"
            f"docker exec -it vaga-agent-24x7 vaga-agent open-novnc --job-id {job_id}\n\n"
            "👇 Depois me diga aqui embaixo se deu certo ou não:"
        )
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "✅ Deu certo (Aplicada)", "callback_data": f"human_ok:{job_id}"},
                    {"text": "❌ Não deu certo", "callback_data": f"human_fail:{job_id}"},
                ]
            ]
        }
        return self.send_text_with_id(text, reply_markup=keyboard)

    def send_question_prompt(
        self,
        question_id: int,
        job_title: str,
        company: str,
        job_url: str,
        question_text: str,
        options: list[str] | None = None,
    ) -> int | None:
        """
        Sends an interactive Q&A prompt on Telegram with:
        - 1-click inline option buttons when the form field has concise choices (e.g. Sim / Não)
        - A `💬 Responder` inline button that opens Telegram's native ForceReply input box
          linked directly to this `#Q<id>` question!
        """
        clean_q = (question_text or "").replace("\xa0", " ")
        clean_q = re.sub(r"\bcampo\s+obrigat[oó]rio\b", "", clean_q, flags=re.IGNORECASE)
        clean_q = re.sub(r"\s*\bundefined\b\s*$", "", clean_q, flags=re.IGNORECASE)
        clean_q = re.sub(r"\s+", " ", clean_q).strip()
        lines = [
            f"❓ Pergunta personalizada (#Q{question_id})",
            f"📌 Vaga: {job_title} — {company}",
            "",
            f"📝 Pergunta:\n{clean_q}",
        ]
        if options:
            opt_lines = "\n".join(f"• {opt}" for opt in options[:15])
            lines.extend(["", f"🔘 Opções disponíveis:\n{opt_lines}"])
        lines.extend(
            [
                "",
                "👇 Toque em uma opção ou clique em 💬 Responder para responder direto aqui no Telegram "
                "(eu memorizo no banco de dados e continuo a candidatura automaticamente!)",
                f"🔗 {job_url}",
            ]
        )

        rows: list[list[dict[str, str]]] = []
        clean_opts = [o.strip() for o in (options or []) if o and o.strip()]
        if 2 <= len(clean_opts) <= 8 and all(len(o) <= 36 for o in clean_opts):
            row: list[dict[str, str]] = []
            for idx, opt in enumerate(clean_opts):
                row.append({"text": opt, "callback_data": f"qa_opt:{question_id}:{idx}"})
                if len(row) == 2:
                    rows.append(row)
                    row = []
            if row:
                rows.append(row)
        rows.append(
            [
                {"text": "💬 Responder", "callback_data": f"qa_reply:{question_id}"},
                {"text": "🗑️ Descartar vaga", "callback_data": f"qa_discard:{question_id}"},
            ]
        )

        return self.send_text_with_id("\n".join(lines), reply_markup={"inline_keyboard": rows})

    def poll_qa_replies(
        self,
        db: Database,
        qa: QAManager,
        feedback_analyzer: Any | None = None,
        llm: Any | None = None,
        reporter: Any | None = None,
        poll_timeout: int = 0,
    ) -> list[dict[str, Any]]:
        """
        Polls Telegram Bot API `getUpdates` for BOTH `message` and `callback_query` (strictly
        for the configured chat_id). Supports real-time long-polling (`poll_timeout=20`) so
        inline button taps, slash commands, and chatbot queries respond in real time!
        """
        if not self.is_configured:
            return []

        last_raw = db.get_kv("telegram_last_update_id", "0")
        try:
            last_update_id = int(last_raw)
        except ValueError:
            last_update_id = 0

        url = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/getUpdates"
        params: dict[str, Any] = {
            "timeout": max(0, int(poll_timeout)),
            "limit": 50,
            "allowed_updates": '["message","callback_query"]',
        }
        if last_update_id > 0:
            params["offset"] = last_update_id + 1

        try:
            with httpx.Client(timeout=max(15.0, float(poll_timeout) + 15.0)) as client:
                resp = client.get(url, params=params)
                if resp.status_code != 200:
                    logger.debug("Telegram getUpdates HTTP %d", resp.status_code)
                    return []
                payload = resp.json()
        except Exception as exc:
            logger.debug("Telegram getUpdates failed: %s", exc)
            return []

        updates = payload.get("result") or []
        if not updates:
            return []

        resolved: list[dict[str, Any]] = []
        max_uid = last_update_id
        expected_chat_id = str(self.settings.telegram_chat_id).strip()

        for upd in updates:
            uid = int(upd.get("update_id") or 0)
            if uid > max_uid:
                max_uid = uid

            # 1. Inline button click (`✅ Deu certo` / `❌ Não deu certo` / `💬 Responder` / 1-click option)
            cb = upd.get("callback_query")
            if isinstance(cb, dict):
                cb_res = self._handle_callback_query(cb, expected_chat_id, db, qa=qa)
                if cb_res:
                    resolved.append(cb_res)
                continue

            # 2. User text message
            msg = upd.get("message")
            if not isinstance(msg, dict):
                continue
            chat_id = str((msg.get("chat") or {}).get("id") or "").strip()
            if chat_id != expected_chat_id:
                continue
            if (msg.get("from") or {}).get("is_bot"):
                continue

            text = (msg.get("text") or "").strip()
            if not text:
                continue
            msg_id = int(msg.get("message_id") or 0) or None

            if text.startswith("/"):
                self._handle_command(text, db, msg_id, reporter=reporter)
                continue

            # 2a. Check if this message is a justification for a `❌ Não deu certo` feedback (#F)
            fid, clean_just = self._match_reply_to_feedback(text, msg, db)
            if fid is not None and clean_just and feedback_analyzer is not None:
                self._process_feedback_justification(fid, clean_just, feedback_analyzer, msg_id)
                continue

            # 2b. Check if this message answers an open `#Q` custom portal question
            qid, clean_answer = self._match_reply_to_question(text, msg, db)
            if qid is None or not clean_answer:
                # NEVER silently hijack a conversational message into qa_learned!
                # Answer naturally as a read-only chatbot grounded 100% in live SQLite data.
                self._handle_chatbot_message(text, db, llm, msg_id)
                continue

            res = qa.apply_direct_answer(qid, clean_answer)
            if res:
                resolved.append(res)
                self.send_text_with_id(
                    f"✅ Resposta salva no banco de dados para #Q{qid}!\n"
                    f"📝 Pergunta: {res['question_text'][:100]}\n"
                    f"💾 Resposta memorizada: {res['answer'][:120]}\n\n"
                    "🚀 Retomando sua candidatura automaticamente agora!",
                    reply_to_message_id=msg_id,
                )

        if max_uid > last_update_id:
            db.set_kv("telegram_last_update_id", str(max_uid))

        return resolved

    def _handle_callback_query(
        self,
        cb: dict[str, Any],
        expected_chat_id: str,
        db: Database,
        qa: QAManager | None = None,
    ) -> dict[str, Any] | None:
        cb_id = str(cb.get("id") or "")
        msg = cb.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id") or "").strip()
        if chat_id != expected_chat_id:
            return None

        data = str(cb.get("data") or "").strip()
        orig_mid = int(msg.get("message_id") or 0)

        if data.startswith("qa_discard:"):
            try:
                qid = int(data.split(":", 1)[1])
            except ValueError:
                return None
            pq = db.get_pending_question(qid)
            if pq:
                with db._connect() as conn:
                    conn.execute("UPDATE pending_questions SET status = 'DISCARDED' WHERE job_id = ? AND status = 'OPEN'", (pq["job_id"],))
                db.update_job_status(int(pq["job_id"]), JobStatus.REJECTED, notes=f"Descartada via botão na pergunta #Q{qid}.")
                self._answer_callback_query(cb_id, "🗑️ Vaga descartada!")
                if orig_mid:
                    self._clear_inline_keyboard(orig_mid)
                self.send_text_with_id(
                    f"🗑️ Beleza! Pergunta #Q{qid} encerrada e vaga #{pq['job_id']} ({pq['job_title']}) marcada como DESCARTADA.",
                    reply_to_message_id=orig_mid or None,
                )
            return None

        if data.startswith("qa_reply:"):
            try:
                qid = int(data.split(":", 1)[1])
            except ValueError:
                return None
            pq = db.get_pending_question(qid)
            if not pq or pq.get("status") != "OPEN":
                self._answer_callback_query(cb_id, "Essa pergunta já foi respondida!")
                if orig_mid:
                    self._clear_inline_keyboard(orig_mid)
                return None
            self._answer_callback_query(cb_id, f"Digite sua resposta para #Q{qid}")
            prompt_mid = self.send_text_with_id(
                f"✍️ Digite sua resposta para #Q{qid}:\n{pq['question_text']}",
                reply_to_message_id=orig_mid or None,
                reply_markup={
                    "force_reply": True,
                    "selective": True,
                    "input_field_placeholder": f"Resposta para #Q{qid}...",
                },
            )
            if prompt_mid:
                db.set_question_telegram_message_id(qid, prompt_mid)
            return None

        if data.startswith("qa_opt:") and qa is not None:
            parts = data.split(":")
            if len(parts) != 3:
                return None
            try:
                qid, opt_idx = int(parts[1]), int(parts[2])
            except ValueError:
                return None
            pq = db.get_pending_question(qid)
            if not pq or pq.get("status") != "OPEN":
                self._answer_callback_query(cb_id, "Essa pergunta já foi respondida!")
                if orig_mid:
                    self._clear_inline_keyboard(orig_mid)
                return None
            try:
                opts = json.loads(pq.get("options_json") or "[]")
            except json.JSONDecodeError:
                opts = []
            if not (0 <= opt_idx < len(opts)):
                return None
            chosen = str(opts[opt_idx]).strip()
            res = qa.apply_direct_answer(qid, chosen)
            self._answer_callback_query(cb_id, f"✅ Salvo: {chosen[:40]}")
            if orig_mid:
                self._clear_inline_keyboard(orig_mid)
            if res:
                self.send_text_with_id(
                    f"✅ Resposta salva no banco de dados para #Q{qid}!\n"
                    f"📝 Pergunta: {res['question_text'][:100]}\n"
                    f"💾 Resposta memorizada: {res['answer']}\n\n"
                    "🚀 Retomando sua candidatura automaticamente agora!",
                    reply_to_message_id=orig_mid or None,
                )
            return res

        if data.startswith("human_ok:"):
            try:
                job_id = int(data.split(":", 1)[1])
            except ValueError:
                return None
            job = db.get_job(job_id)
            if not job:
                self._answer_callback_query(cb_id, "Vaga não encontrada.")
                return None
            db.update_job_status(
                job_id,
                JobStatus.APPLIED_BROWSER,
                notes="Confirmada manualmente via botão no Telegram (✅ Deu certo).",
                mark_applied=True,
            )
            db.create_human_feedback(job_id, "SUCCESS", original_reason=str(job.get("notes") or ""))
            self._answer_callback_query(cb_id, "✅ Marcada como aplicada!")
            if orig_mid:
                self._clear_inline_keyboard(orig_mid)
            self.send_text_with_id(
                f"✅ Boa! Vaga #{job_id} ({job['title']} — {job['company']}) marcada como APLICADA!\n"
                "📊 Ela já entrou para a lista de vagas enviadas no seu relatório diário.",
                reply_to_message_id=orig_mid or None,
            )
            return None

        if data.startswith("human_fail:"):
            try:
                job_id = int(data.split(":", 1)[1])
            except ValueError:
                return None
            job = db.get_job(job_id)
            if not job:
                self._answer_callback_query(cb_id, "Vaga não encontrada.")
                return None
            fid = db.create_human_feedback(
                job_id,
                "FAILED_AWAITING_REASON",
                original_reason=str(job.get("notes") or ""),
            )
            self._answer_callback_query(cb_id, "Me conta o motivo para eu melhorar!")
            if orig_mid:
                self._clear_inline_keyboard(orig_mid)
            prompt_mid = self.send_text_with_id(
                f"📝 Beleza! Me justifique rapidinho por que a vaga #{job_id} ({job['title']}) não deu certo (#F{fid}):\n"
                "Ex.: \"vaga presencial no RJ\", \"não achou o botão Candidatar-me\", \"vaga encerrada\", \"site pago\"...\n\n"
                "👇 Só digitar abaixo e enviar que eu analiso se foi erro meu e já aplico melhoria automática!",
                reply_to_message_id=orig_mid or None,
                reply_markup={
                    "force_reply": True,
                    "selective": True,
                    "input_field_placeholder": f"Por que a vaga #{job_id} não deu certo? (#F{fid})",
                },
            )
            if prompt_mid:
                db.set_feedback_prompt_msg_id(fid, prompt_mid)
            return None

        if data.startswith("job_retry:"):
            try:
                job_id = int(data.split(":", 1)[1])
            except ValueError:
                return None
            job = db.get_job(job_id)
            if job:
                db.update_job_status(job_id, JobStatus.READY_TO_APPLY, notes="Recolocada na fila via botão 🔁 Tentar novamente no Telegram.")
                self._answer_callback_query(cb_id, "🔁 Recolocada na fila!")
                if orig_mid:
                    self._clear_inline_keyboard(orig_mid)
                self.send_text_with_id(
                    f"🔁 Beleza! Vaga #{job_id} ({job['title']}) recolocada na fila para tentar novamente.",
                    reply_to_message_id=orig_mid or None,
                )
            return None

        if data.startswith("job_discard:"):
            try:
                job_id = int(data.split(":", 1)[1])
            except ValueError:
                return None
            job = db.get_job(job_id)
            if job:
                db.update_job_status(job_id, JobStatus.REJECTED, notes="Descartada manualmente via botão no Telegram.")
                self._answer_callback_query(cb_id, "🗑️ Vaga descartada.")
                if orig_mid:
                    self._clear_inline_keyboard(orig_mid)
                self.send_text_with_id(
                    f"🗑️ Vaga #{job_id} ({job['title']}) marcada como DESCARTADA.",
                    reply_to_message_id=orig_mid or None,
                )
            return None

        return None

    def _process_feedback_justification(
        self,
        feedback_id: int,
        justification: str,
        feedback_analyzer: Any,
        reply_to_msg_id: int | None,
    ) -> None:
        diag = feedback_analyzer.process_justification(feedback_id, justification)
        if not diag:
            return
        err_badge = "SIM — erro do agente identificado" if diag.was_agent_error else "NÃO — causa externa (sem erro do agente)"
        status_line = (
            "• Status da vaga: marcada como DESCARTADA (vaga fora do perfil/encerrada)."
            if diag.discarded
            else "• Status da vaga: MANTIDA em pausa (a vaga continua válida — escolha abaixo se quer tentar de novo ou descartar)."
        )
        lines = [
            f"🧠 Diagnóstico do seu feedback (#F{diag.feedback_id} — Vaga #{diag.job_id})",
            f"• Foi erro do agente? {err_badge}",
            f"• Análise: {diag.summary}",
            status_line,
        ]
        if diag.improvements_applied:
            lines.append("\n✅ Melhorias aplicadas automaticamente agora:")
            for imp in diag.improvements_applied:
                lines.append(f"  • {imp}")
        else:
            lines.append("\n📌 Registrado no histórico sem necessidade de alterar regras.")
        lines.append("\n📊 Também vou registrar esse aprendizado no seu relatório diário (e no comando /melhorias)!")

        reply_markup = None
        if not diag.discarded:
            reply_markup = {
                "inline_keyboard": [
                    [
                        {"text": "🔁 Tentar aplicar novamente", "callback_data": f"job_retry:{diag.job_id}"},
                        {"text": "🗑️ Descartar vaga", "callback_data": f"job_discard:{diag.job_id}"},
                    ]
                ]
            }
        self.send_text_with_id("\n".join(lines), reply_to_message_id=reply_to_msg_id, reply_markup=reply_markup)

    def _match_reply_to_feedback(self, text: str, msg: dict[str, Any], db: Database) -> tuple[int | None, str]:
        # 1. Explicit `#F12 motivo` or `F12: motivo`
        m = TAG_F_PREFIX_RE.match(text)
        if m:
            return int(m.group(1)), m.group(2).strip()

        # 2. Direct reply (ForceReply or swipe-to-reply) to the bot's `#F` prompt message
        reply_obj = msg.get("reply_to_message")
        if isinstance(reply_obj, dict):
            reply_mid = int(reply_obj.get("message_id") or 0)
            if reply_mid:
                fb = db.find_awaiting_feedback_by_reply(reply_mid)
                if fb:
                    return int(fb["id"]), text.strip()
            reply_text = str(reply_obj.get("text") or "")
            fm = re.search(r"#F(\d+)", reply_text, re.IGNORECASE)
            if fm:
                return int(fm.group(1)), text.strip()

        # Never blindly capture unrelated conversational text as feedback!
        return None, ""

    def _match_reply_to_question(self, text: str, msg: dict[str, Any], db: Database) -> tuple[int | None, str]:
        # 1. Explicit `#Q12 resposta` or `Q12: resposta`
        m = TAG_Q_PREFIX_RE.match(text)
        if m:
            return int(m.group(1)), m.group(2).strip()

        # 2. Direct reply (ForceReply via "💬 Responder" button or swipe-to-reply) to the `#Q` prompt
        reply_obj = msg.get("reply_to_message")
        if isinstance(reply_obj, dict):
            reply_mid = int(reply_obj.get("message_id") or 0)
            if reply_mid:
                pq = db.find_open_question_by_telegram_message_id(reply_mid)
                if pq:
                    return pq.id, text.strip()
            reply_text = str(reply_obj.get("text") or "")
            qm = re.search(r"#Q(\d+)", reply_text, re.IGNORECASE)
            if qm:
                return int(qm.group(1)), text.strip()

        # Never blindly capture unrelated conversational text (e.g. "E pq foi descartada?") as a form answer!
        return None, ""

    def _format_local_dt(self, iso_ts: str | None) -> str:
        raw = (iso_ts or "").strip()
        if not raw:
            return ""
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            tz = ZoneInfo(self.settings.timezone)
            return dt.astimezone(tz).strftime("%d/%m %H:%M")
        except Exception:
            return raw[:16]

    def _format_status_report(self, db: Database) -> str:
        tz = ZoneInfo(self.settings.timezone)
        now_local = datetime.now(tz)
        today_label = now_local.strftime("%d/%m")
        applied_today = db.list_applied_today(tz_name=self.settings.timezone)
        today_portal = sum(1 for r in applied_today if r["status"] == JobStatus.APPLIED_BROWSER.value)
        today_email = sum(1 for r in applied_today if r["status"] == JobStatus.APPLIED_EMAIL.value)

        counts = db.get_status_counts()
        open_qs = db.list_open_questions()
        learned_rules = db.list_learned_rules()
        paused = is_manual_control_active(self.settings.data_dir)

        lines = [
            f"📊 Status do Vaga-Agent 24/7 ({now_local.strftime('%d/%m %H:%M')}):",
            "",
            f"🚀 Aplicadas HOJE ({today_label}): {len(applied_today)} "
            f"({today_portal} portal · {today_email} e-mail)",
        ]
        if applied_today:
            for r in applied_today[:8]:
                hm = self._format_local_dt(r.get("applied_at")).split(" ")[-1]
                lines.append(f"  • [{hm}] #{r['id']} {r['title'][:50]} ({r['company'][:28]})")
            if len(applied_today) > 8:
                lines.append(f"  … e mais {len(applied_today) - 8} hoje (use /aplicadas)")

        lines.append("")
        lines.append("📦 Acumulado geral:")
        for st, cnt in sorted(counts.items()):
            lines.append(f"• {st}: {cnt}")
        lines.append(f"• Perguntas abertas (#Q): {len(open_qs)}")
        lines.append(f"• Regras aprendidas por feedback: {len(learned_rules)}")
        lines.append(f"• Navegador noVNC: {'⏸️ PAUSADO (controle manual)' if paused else '▶️ ATIVO (automático)'}")
        lines.append("")
        lines.append("💡 Use o menu ☰ (ou /pendentes, /aplicadas, /pj) — ou me pergunte qualquer coisa aqui no chat!")
        return "\n".join(lines)

    def _format_pending_human_jobs(self, db: Database, limit: int = 50) -> str:
        rows = db.list_jobs_by_status_recent([JobStatus.WAITING_HUMAN], limit=limit)
        if not rows:
            return "✅ Nenhuma vaga aguardando ação humana no momento!"
        lines = [f"⏸️ Vagas aguardando ação humana ({len(rows)}):"]
        for r in rows:
            link = _compact_url(r.get("apply_url") or r.get("url") or "")
            reason = _short_reason(r.get("notes") or "Requer revisão manual.", 90)
            lines.append(
                f"\n• #{r['id']} — {r['title'][:75]} ({r['company'][:35]})\n"
                f"  Motivo: {reason}\n"
                f"  🔗 {link}"
            )
        return "\n".join(lines)

    def _format_applied_jobs(self, db: Database, limit: int = 20) -> str:
        today = db.list_applied_today(tz_name=self.settings.timezone)
        recent = db.list_recent_applied(limit=limit)
        if not recent:
            return "📭 Ainda não há vagas marcadas como aplicadas no banco."
        today_ids = {int(r["id"]) for r in today}
        lines = [f"🚀 Vagas aplicadas HOJE: {len(today)} | Recentes (últimas {len(recent)}):"]
        for r in recent:
            when = self._format_local_dt(r.get("applied_at") or r.get("updated_at"))
            badge = "🆕 HOJE" if int(r["id"]) in today_ids else when
            ch = "E-mail" if r["status"] == JobStatus.APPLIED_EMAIL.value else "Portal"
            link = _compact_url(r.get("apply_url") or r.get("url") or "")
            lines.append(
                f"\n• #{r['id']} [{badge} · {ch}] {r['title'][:70]} ({r['company'][:35]})\n"
                f"  🔗 {link}"
            )
        return "\n".join(lines)

    def _format_pj_jobs(self, db: Database, limit: int = 25) -> str:
        rows = db.list_jobs_by_status_recent([JobStatus.PJ_MANUAL_REVIEW], limit=limit)
        if not rows:
            return "✅ Nenhuma vaga PJ aguardando sua análise manual no momento."
        lines = [f"⚠️ Vagas PJ para sua análise manual ({len(rows)} — nunca aplicadas automaticamente):"]
        for r in rows:
            link = _compact_url(r.get("apply_url") or r.get("url") or "")
            lines.append(
                f"\n• #{r['id']} [{r.get('match_score') or 0}% · {(r.get('track') or '').upper()}] "
                f"{r['title'][:70]} ({r['company'][:35]})\n"
                f"  🔗 {link}"
            )
        return "\n".join(lines)

    def _build_chat_context(self, user_text: str, db: Database) -> str:
        """Builds a compact, 100% factual SQLite snapshot so the chatbot never hallucinates."""
        tz = ZoneInfo(self.settings.timezone)
        now_local = datetime.now(tz)
        counts = db.get_status_counts()
        applied_today = db.list_applied_today(tz_name=self.settings.timezone)
        recent_applied = db.list_recent_applied(limit=15)
        waiting_human = db.list_jobs_by_status_recent([JobStatus.WAITING_HUMAN], limit=40)
        pj_jobs = db.list_jobs_by_status_recent([JobStatus.PJ_MANUAL_REVIEW], limit=20)
        queued = db.list_jobs_by_status_recent([JobStatus.READY_TO_APPLY, JobStatus.READY_TO_RESUME], limit=15)
        open_qs = db.list_open_questions()
        rules = db.list_learned_rules()
        paused = is_manual_control_active(self.settings.data_dir)

        sections: list[str] = [
            f"DATA/HORA LOCAL (Brasília): {now_local.strftime('%d/%m/%Y %H:%M')}",
            f"NAVEGADOR noVNC: {'PAUSADO (controle manual)' if paused else 'ATIVO (automático)'}",
            "CONTAGEM POR STATUS: " + json.dumps(counts, ensure_ascii=False),
            f"APLICADAS HOJE ({now_local.strftime('%d/%m')}): {len(applied_today)} "
            f"(portal={sum(1 for r in applied_today if r['status'] == JobStatus.APPLIED_BROWSER.value)}, "
            f"email={sum(1 for r in applied_today if r['status'] == JobStatus.APPLIED_EMAIL.value)})",
        ]

        if applied_today:
            sections.append(
                "LISTA APLICADAS HOJE:\n"
                + "\n".join(
                    f"- #{r['id']} | {self._format_local_dt(r.get('applied_at'))} | {r['status']} | "
                    f"{r['title']} ({r['company']}) | {_compact_url(r.get('apply_url') or r.get('url') or '')}"
                    for r in applied_today[:20]
                )
            )
        if recent_applied:
            sections.append(
                "TODAS APLICADAS RECENTES:\n"
                + "\n".join(
                    f"- #{r['id']} | {self._format_local_dt(r.get('applied_at'))} | {r['status']} | "
                    f"{r['title']} ({r['company']}) | {_compact_url(r.get('apply_url') or r.get('url') or '')}"
                    for r in recent_applied[:15]
                )
            )

        if waiting_human:
            sections.append(
                f"AGUARDANDO_HUMANO ({len(waiting_human)} listadas de {counts.get('AGUARDANDO_HUMANO', len(waiting_human))}):\n"
                + "\n".join(
                    f"- #{r['id']} | {r['title']} | {r['company']} | motivo: {_short_reason(r.get('notes') or '', 85)} | "
                    f"{_compact_url(r.get('apply_url') or r.get('url') or '')}"
                    for r in waiting_human
                )
            )

        if pj_jobs:
            sections.append(
                f"ANALISE_MANUAL_PJ ({len(pj_jobs)}):\n"
                + "\n".join(
                    f"- #{r['id']} | {r['title']} ({r['company']}) | match={r.get('match_score')}% | "
                    f"{_compact_url(r.get('apply_url') or r.get('url') or '')}"
                    for r in pj_jobs
                )
            )

        if queued:
            sections.append(
                f"NA FILA PARA APLICAR ({len(queued)}):\n"
                + "\n".join(f"- #{r['id']} | {r['status']} | {r['title']} ({r['company']})" for r in queued)
            )

        if open_qs:
            sections.append(
                f"PERGUNTAS ABERTAS (#Q) ({len(open_qs)}):\n"
                + "\n".join(f"- #Q{q.id} (vaga #{q.job_id} {q.job_title}): {q.question_text}" for q in open_qs[:15])
            )

        if rules:
            sections.append(
                f"REGRAS APRENDIDAS ({len(rules)}):\n"
                + "\n".join(f"- [{r['rule_type']}] {r['rule_value']} ({_short_reason(r.get('reason') or '', 60)})" for r in rules[:12])
            )

        # Specific job IDs mentioned by user (e.g. "#423" or "vaga 426")
        mentioned_ids = [int(m) for m in JOB_ID_MENTION_RE.findall(user_text or "")][:6]
        if mentioned_ids:
            detail_lines = []
            for jid in mentioned_ids:
                row = db.get_job(jid)
                if row:
                    detail_lines.append(
                        f"- #{row['id']} | status={row['status']} | {row['title']} ({row['company']}) | "
                        f"source={row.get('source')} | mode={row.get('work_mode')} | contract={row.get('contract_type')} | "
                        f"match={row.get('match_score')}% ({row.get('track')}) | "
                        f"match_reason={_short_reason(row.get('match_reason') or '', 120)} | "
                        f"notes={_short_reason(row.get('notes') or '', 160)} | "
                        f"url={_compact_url(row.get('apply_url') or row.get('url') or '')}"
                    )
            if detail_lines:
                sections.append("DETALHES DAS VAGAS CITADAS:\n" + "\n".join(detail_lines))

        lower_q = (user_text or "").lower()
        if any(k in lower_q for k in ("descart", "rejeit", "recus", "fora do perfil", "por que", "pq")):
            rejected = db.list_jobs_by_status_recent([JobStatus.REJECTED], limit=15)
            if rejected:
                sections.append(
                    "ÚLTIMAS VAGAS DESCARTADAS (15 mais recentes):\n"
                    + "\n".join(
                        f"- #{r['id']} | {r['title']} ({r['company']}) | motivo: "
                        f"{_short_reason(r.get('notes') or r.get('match_reason') or '', 100)}"
                        for r in rejected
                    )
                )

        # Keyword search across the whole jobs table for company/tech queries
        tokens = [
            tok for tok in re.findall(r"[a-zA-ZÀ-ÿ0-9#+.\-]{3,}", lower_q)
            if tok not in _CHAT_STOPWORDS and not tok.isdigit()
        ]
        found_map: dict[int, dict[str, Any]] = {}
        for tok in tokens[:3]:
            for row in db.search_jobs(tok, limit=6):
                found_map[int(row["id"])] = row
        if found_map:
            sections.append(
                "RESULTADOS DE BUSCA NO BANCO POR PALAVRAS DA PERGUNTA:\n"
                + "\n".join(
                    f"- #{r['id']} | {r['status']} | {r['title']} ({r['company']}) | "
                    f"motivo/notas: {_short_reason(r.get('notes') or r.get('match_reason') or '', 100)} | "
                    f"{_compact_url(r.get('apply_url') or r.get('url') or '')}"
                    for r in list(found_map.values())[:12]
                )
            )

        return "\n\n".join(sections)

    def _deterministic_chat_reply(self, user_text: str, db: Database) -> str:
        """Fast, 100% offline fallback if Gemini is unavailable or rate-limited."""
        low = (user_text or "").lower()

        mentioned_ids = [int(m) for m in JOB_ID_MENTION_RE.findall(user_text or "")]
        if mentioned_ids:
            parts = []
            for jid in mentioned_ids[:4]:
                row = db.get_job(jid)
                if not row:
                    parts.append(f"❌ Vaga #{jid} não encontrada no banco.")
                    continue
                link = _compact_url(row.get("apply_url") or row.get("url") or "")
                parts.append(
                    f"📌 Vaga #{row['id']} — {row['title']} ({row['company']})\n"
                    f"• Status: {row['status']}\n"
                    f"• Match: {row.get('match_score') or 0}% ({(row.get('track') or '-').upper()}) | "
                    f"{row.get('work_mode') or '-'} | {row.get('contract_type') or '-'}\n"
                    f"• Motivo/Notas: {row.get('notes') or row.get('match_reason') or 'Sem observações.'}\n"
                    f"• Link: {link}"
                )
            return "\n\n".join(parts)

        if any(k in low for k in ("aguardando", "humano", "pendente", "em aberto", "abertas")):
            return self._format_pending_human_jobs(db)
        if any(k in low for k in ("aplicad", "enviad", "mandou", "hoje", "quantas")):
            return self._format_status_report(db)
        if re.search(r"\bpj\b", low):
            return self._format_pj_jobs(db)
        if any(k in low for k in ("descart", "rejeit")):
            rejected = db.list_jobs_by_status_recent([JobStatus.REJECTED], limit=12)
            if not rejected:
                return "Nenhuma vaga descartada registrada."
            lines = [f"🗑️ Últimas {len(rejected)} vagas descartadas:"]
            for r in rejected:
                reason = _short_reason(r.get("notes") or r.get("match_reason") or "Fora do perfil", 95)
                lines.append(f"• #{r['id']} — {r['title'][:60]} ({r['company'][:30]})\n  Motivo: {reason}")
            return "\n".join(lines)
        if "pergunta" in low:
            open_qs = db.list_open_questions()
            if not open_qs:
                return "✅ Nenhuma pergunta #Q pendente no momento!"
            return "\n".join(
                [f"❓ Perguntas abertas ({len(open_qs)}):"]
                + [f"• #Q{q.id} ({q.job_title[:45]}): {q.question_text[:100]}" for q in open_qs[:10]]
            )

        # Try keyword search across jobs
        tokens = [
            tok for tok in re.findall(r"[a-zA-ZÀ-ÿ0-9#+.\-]{3,}", low)
            if tok not in _CHAT_STOPWORDS and not tok.isdigit()
        ]
        for tok in tokens[:2]:
            hits = db.search_jobs(tok, limit=8)
            if hits:
                lines = [f"🔎 Encontrei {len(hits)} vaga(s) relacionadas a \"{tok}\":"]
                for r in hits:
                    link = _compact_url(r.get("apply_url") or r.get("url") or "")
                    lines.append(
                        f"• #{r['id']} [{r['status']}] {r['title'][:60]} ({r['company'][:30]})\n"
                        f"  {_short_reason(r.get('notes') or r.get('match_reason') or '', 85)}\n"
                        f"  🔗 {link}"
                    )
                return "\n".join(lines)

        return (
            "🤖 Aqui está o resumo atual (estou sem resposta da IA neste segundo, usando consulta direta ao banco):\n\n"
            + self._format_status_report(db)
        )

    def _handle_chatbot_message(
        self,
        text: str,
        db: Database,
        llm: Any | None,
        reply_to: int | None,
    ) -> None:
        """
        Read-only conversational chatbot grounded 100% in SQLite.
        Never mutates qa_learned or job statuses (safe against accidental form-answer hijacking).
        """
        self.send_chat_action("typing")
        reply: str | None = None

        if llm is not None and getattr(llm, "is_available", False):
            try:
                context_blob = self._build_chat_context(text, db)
                history_lines = []
                for prev_u, prev_a in self._chat_history[-6:]:
                    history_lines.append(f"Usuário: {prev_u}\nAssistente: {prev_a}")
                history_block = "\n---\n".join(history_lines)

                system_prompt = (
                    "Você é o Vaga-Agent, assistente pessoal 24/7 de candidaturas a vagas do Renan no Telegram.\n"
                    "REGRAS OBRIGATÓRIAS:\n"
                    "1. Responda em português do Brasil, de forma clara, direta, amigável e organizada.\n"
                    "2. Use EXCLUSIVAMENTE os dados reais fornecidos em 'DADOS REAIS DO BANCO SQLITE'. "
                    "NUNCA invente vagas, IDs, contagens, empresas, motivos ou links.\n"
                    "3. Você está em modo somente-leitura pelo chat: nunca diga que alterou, descartou ou aplicou uma vaga "
                    "por esta mensagem. Para responder uma pergunta #Q aberta, lembre o usuário de usar o botão 💬 Responder ou `#Q<n> resposta`.\n"
                    "4. Quando o usuário pedir para listar vagas (ex.: as aguardando humano), liste com #ID, título, empresa, "
                    "motivo bem resumido e link (pode agrupar por categoria se facilitar a leitura, sem omitir itens).\n"
                    "5. Use texto limpo com bullets e emojis leves (sem tabelas Markdown complexas que quebram no Telegram)."
                )
                user_prompt = f"=== DADOS REAIS DO BANCO SQLITE ===\n{context_blob}\n"
                if history_block:
                    user_prompt += f"\n=== HISTÓRICO RECENTE DO CHAT ===\n{history_block}\n"
                user_prompt += f"\n=== PERGUNTA DO RENAN ===\n{text}"

                reply = llm.complete_text(
                    system_prompt,
                    user_prompt,
                    temperature=0.2,
                    max_output_tokens=2200,
                )
            except Exception as exc:
                logger.warning("Telegram chatbot LLM call failed, using deterministic fallback: %s", exc)
                reply = None

        if not reply or not reply.strip():
            reply = self._deterministic_chat_reply(text, db)

        self.send_long_text(reply, reply_to_message_id=reply_to)
        self._chat_history.append((text[:300], reply[:600]))
        if len(self._chat_history) > 6:
            self._chat_history = self._chat_history[-6:]

    def _handle_command(
        self,
        text: str,
        db: Database,
        reply_to: int | None,
        reporter: Any | None = None,
    ) -> None:
        cmd = text.split()[0].lower().split("@")[0]
        if cmd == "/status":
            self.send_long_text(self._format_status_report(db), reply_to_message_id=reply_to)
        elif cmd == "/pendentes":
            self.send_long_text(self._format_pending_human_jobs(db), reply_to_message_id=reply_to)
        elif cmd == "/aplicadas":
            self.send_long_text(self._format_applied_jobs(db), reply_to_message_id=reply_to)
        elif cmd == "/pj":
            self.send_long_text(self._format_pj_jobs(db), reply_to_message_id=reply_to)
        elif cmd == "/relatorio":
            if reporter is not None:
                self.send_chat_action("typing")
                try:
                    reporter.send_daily_report()
                except Exception as exc:
                    self.send_text_with_id(f"❌ Erro ao gerar relatório: {exc}", reply_to_message_id=reply_to)
            else:
                self.send_text_with_id(
                    "⚠️ Gerador de relatório indisponível neste modo. Rode `vaga-agent send-report` no servidor.",
                    reply_to_message_id=reply_to,
                )
        elif cmd == "/perguntas":
            open_qs = db.list_open_questions()
            if not open_qs:
                self.send_text_with_id("✅ Nenhuma pergunta pendente no momento!", reply_to_message_id=reply_to)
            else:
                lines = [f"❓ Perguntas abertas ({len(open_qs)}):"]
                for q in open_qs[:15]:
                    lines.append(f"• #Q{q.id} ({q.job_title[:40]}): {q.question_text[:90]}")
                lines.append("\nResponda com `#Q<número> sua resposta` ou clique em 💬 Responder na pergunta original.")
                self.send_long_text("\n".join(lines), reply_to_message_id=reply_to)
        elif cmd == "/melhorias":
            imps = db.list_recent_improvements(limit=8)
            rules = db.list_learned_rules()
            lines = [f"🧠 Melhorias e Aprendizados do Agente ({len(rules)} regras ativas):"]
            if rules:
                lines.append("\n📌 Regras dinâmicas aprendidas:")
                for r in rules[:12]:
                    lines.append(f"• [{r['rule_type']}] {r['rule_value']}")
            if imps:
                lines.append("\n🔍 Últimos feedbacks analisados:")
                for it in imps[:6]:
                    tag = "Erro do agente" if it["was_agent_error"] else "Externo"
                    lines.append(f"• #F{it['id']} ({tag} · {it['job_title'][:35]}): {it['improvement_applied'][:110]}")
            if not rules and not imps:
                lines.append("Ainda não há feedbacks analisados. Quando clicar em '❌ Não deu certo' e justificar, as melhorias aparecem aqui!")
            self.send_long_text("\n".join(lines), reply_to_message_id=reply_to)
        elif cmd == "/pausar":
            set_manual_control(self.settings.data_dir, True, "paused via Telegram /pausar")
            self.send_text_with_id(
                "⏸️ Navegador da IA PAUSADO! O noVNC está livre para você mexer à vontade.\n"
                "Quando terminar, mande /retomar aqui mesmo no Telegram!",
                reply_to_message_id=reply_to,
            )
        elif cmd == "/retomar":
            set_manual_control(self.settings.data_dir, False)
            self.send_text_with_id(
                "▶️ Navegador da IA LIBERADO! O agente voltará a se candidatar normalmente.",
                reply_to_message_id=reply_to,
            )
        elif cmd in ("/ajuda", "/help", "/start"):
            self.send_text_with_id(
                "🤖 Comandos do Vaga-Agent (também no menu ☰):\n"
                "• /status — resumo com vagas aplicadas HOJE + fila geral\n"
                "• /pendentes — listar vagas aguardando ação humana\n"
                "• /aplicadas — ver vagas aplicadas hoje e recentes\n"
                "• /pj — ver vagas PJ separadas para análise\n"
                "• /perguntas — listar perguntas #Q abertas\n"
                "• /melhorias — ver regras aprendidas com seus feedbacks\n"
                "• /relatorio — gerar e enviar o relatório diário agora\n"
                "• /pausar — pausar a IA no noVNC para você usar\n"
                "• /retomar — devolver o noVNC para a IA\n\n"
                "💬 Modo Chatbot: pode perguntar direto em texto livre aqui! Ex.:\n"
                "• \"quais são as vagas aguardando humano?\"\n"
                "• \"quantas você aplicou hoje?\"\n"
                "• \"por que a vaga #423 parou?\"\n\n"
                "✍️ Para responder perguntas de formulários (#Q), continue usando o botão 💬 Responder ou `#Q<n> resposta`.",
                reply_to_message_id=reply_to,
            )

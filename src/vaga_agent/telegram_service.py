from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from .browser_lock import is_manual_control_active, set_manual_control
from .config import Settings
from .database import Database
from .models import JobStatus
from .qa_manager import QAManager

logger = logging.getLogger(__name__)

TAG_Q_PREFIX_RE = re.compile(r"^\s*#?Q(\d+)\s*[:\-–—]?\s*(.+)$", re.IGNORECASE | re.DOTALL)
TAG_F_PREFIX_RE = re.compile(r"^\s*#?F(\d+)\s*[:\-–—]?\s*(.+)$", re.IGNORECASE | re.DOTALL)


class TelegramService:
    """
    Bidirectional Telegram bot service:
    - Real-time alerts (PJ review, CAPTCHA pause, daily summary, applied confirmations)
    - Human-action interactive inline buttons: `✅ Deu certo (Aplicada)` and `❌ Não deu certo`
      (which prompts for justification, diagnoses whether it was an agent error, applies live
      self-improvement rules in SQLite, and notifies the user immediately + in the Daily Report!)
    - Interactive Q&A loop for Gupy/portal custom questions (`#Q<id>`) with permanent SQLite memory
    - Remote control commands from phone: `/status`, `/perguntas`, `/melhorias`, `/pausar`, `/retomar`.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def is_configured(self) -> bool:
        return bool(self.settings.telegram_bot_token and self.settings.telegram_chat_id)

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
        poll_timeout: int = 0,
    ) -> list[dict[str, Any]]:
        """
        Polls Telegram Bot API `getUpdates` for BOTH `message` and `callback_query` (strictly
        for the configured chat_id). Supports real-time long-polling (`poll_timeout=20`) so
        inline button taps respond in <300ms even while Chromium is busy!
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
                self._handle_command(text, db, msg_id)
                continue

            # 2a. Check if this message is a justification for a `❌ Não deu certo` feedback (#F)
            fid, clean_just = self._match_reply_to_feedback(text, msg, db)
            if fid is not None and clean_just and feedback_analyzer is not None:
                self._process_feedback_justification(fid, clean_just, feedback_analyzer, msg_id)
                continue

            # 2b. Check if this message answers an open `#Q` custom portal question
            qid, clean_answer = self._match_reply_to_question(text, msg, db)
            if qid is None or not clean_answer:
                # NEVER silently hijack a conversational message (like "E pq foi descartada?") into qa_learned!
                open_qs = db.list_open_questions()
                awaiting_fb = db.list_awaiting_feedback()
                hint_lines = [
                    "💬 Não salvei essa mensagem como resposta de formulário para evitar gravar algo errado por engano!"
                ]
                if open_qs:
                    hint_lines.append(
                        "• Para responder uma pergunta aberta, toque no botão 💬 Responder da pergunta (ou digite `#Q<n> resposta`):"
                    )
                    for q in open_qs[:5]:
                        hint_lines.append(f"  - #Q{q.id}: {q.question_text[:65]}")
                if awaiting_fb:
                    hint_lines.append("• Ou responda à mensagem de justificativa `#F<n>` pendente.")
                hint_lines.append("• Comandos úteis: /status, /perguntas, /melhorias, /pausar, /retomar")
                self.send_text_with_id("\n".join(hint_lines), reply_to_message_id=msg_id)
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

    def _handle_command(self, text: str, db: Database, reply_to: int | None) -> None:
        cmd = text.split()[0].lower().split("@")[0]
        if cmd == "/status":
            with db._connect() as conn:
                rows = conn.execute("SELECT status, COUNT(*) AS c FROM jobs GROUP BY status").fetchall()
            open_qs = db.list_open_questions()
            learned_rules = db.list_learned_rules()
            paused = is_manual_control_active(self.settings.data_dir)
            lines = ["📊 Status do Vaga-Agent 24/7:"]
            for r in rows:
                lines.append(f"• {r['status']}: {r['c']}")
            lines.append(f"• Perguntas abertas (#Q): {len(open_qs)}")
            lines.append(f"• Regras aprendidas por feedback: {len(learned_rules)}")
            lines.append(f"• Navegador noVNC: {'⏸️ PAUSADO (controle manual)' if paused else '▶️ ATIVO (automático)'}")
            self.send_text_with_id("\n".join(lines), reply_to_message_id=reply_to)
        elif cmd == "/perguntas":
            open_qs = db.list_open_questions()
            if not open_qs:
                self.send_text_with_id("✅ Nenhuma pergunta pendente no momento!", reply_to_message_id=reply_to)
            else:
                lines = [f"❓ Perguntas abertas ({len(open_qs)}):"]
                for q in open_qs[:10]:
                    lines.append(f"• #Q{q.id} ({q.job_title[:40]}): {q.question_text[:90]}")
                lines.append("\nResponda com `#Q<número> sua resposta` ou responda direto à mensagem original.")
                self.send_text_with_id("\n".join(lines), reply_to_message_id=reply_to)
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
            self.send_text_with_id("\n".join(lines), reply_to_message_id=reply_to)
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
                "🤖 Comandos do Vaga-Agent:\n"
                "• /status — resumo de vagas e fila\n"
                "• /perguntas — listar perguntas #Q abertas\n"
                "• /melhorias — ver melhorias aprendidas com seus feedbacks\n"
                "• /pausar — pausar a IA no noVNC para você usar\n"
                "• /retomar — devolver o noVNC para a IA\n\n"
                "💬 Nos alertas de ação humana, use os botões ✅ Deu certo / ❌ Não deu certo para o agente evoluir sozinho!",
                reply_to_message_id=reply_to,
            )

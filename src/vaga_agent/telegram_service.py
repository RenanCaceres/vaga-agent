from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from .browser_lock import is_manual_control_active, set_manual_control
from .config import Settings
from .database import Database
from .qa_manager import QAManager

logger = logging.getLogger(__name__)

TAG_PREFIX_RE = re.compile(r"^\s*#?Q(\d+)\s*[:\-–—]?\s*(.+)$", re.IGNORECASE | re.DOTALL)


class TelegramService:
    """
    Bidirectional Telegram bot service:
    - Real-time alerts (PJ review, CAPTCHA pause, daily summary, applied confirmations)
    - Interactive Q&A loop: asks unknown Gupy/portal questions right in Telegram (with options!),
      polls your replies (swipe-to-reply, `#Q<id> resposta`, or direct reply when 1 question is open),
      persists learned answers in SQLite `qa_learned`, and unlocks paused applications automatically!
    - Remote control commands from your phone: `/status`, `/perguntas`, `/pausar`, `/retomar`.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def is_configured(self) -> bool:
        return bool(self.settings.telegram_bot_token and self.settings.telegram_chat_id)

    def send_text_with_id(self, text: str, reply_to_message_id: int | None = None) -> int | None:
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

    def send_question_prompt(
        self,
        question_id: int,
        job_title: str,
        company: str,
        job_url: str,
        question_text: str,
        options: list[str] | None = None,
    ) -> int | None:
        """Sends an interactive Q&A prompt on Telegram and returns its message_id for swipe-to-reply matching."""
        lines = [
            f"❓ Pergunta personalizada (#Q{question_id})",
            f"📌 Vaga: {job_title} — {company}",
            "",
            f"📝 Pergunta:\n{question_text}",
        ]
        if options:
            opt_lines = "\n".join(f"• {opt}" for opt in options[:15])
            lines.extend(["", f"🔘 Opções disponíveis:\n{opt_lines}"])
        lines.extend(
            [
                "",
                f"💬 Responda esta mensagem aqui no Telegram (ou digite `#Q{question_id} sua resposta`) "
                "que eu salvo no banco de dados para futuras vagas iguais e já continuo a candidatura!",
                f"🔗 {job_url}",
            ]
        )
        return self.send_text_with_id("\n".join(lines))

    def poll_qa_replies(self, db: Database, qa: QAManager) -> list[dict[str, Any]]:
        """
        Polls Telegram Bot API `getUpdates` (strictly for the configured chat_id) to capture
        user replies to open #Q questions and handle `/status`, `/perguntas`, `/pausar`, `/retomar`.
        """
        if not self.is_configured:
            return []

        last_raw = db.get_kv("telegram_last_update_id", "0")
        try:
            last_update_id = int(last_raw)
        except ValueError:
            last_update_id = 0

        url = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/getUpdates"
        params: dict[str, Any] = {"timeout": 0, "limit": 50, "allowed_updates": '["message"]'}
        if last_update_id > 0:
            params["offset"] = last_update_id + 1

        try:
            with httpx.Client(timeout=15.0) as client:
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
            msg = upd.get("message")
            if not isinstance(msg, dict):
                continue
            chat_id = str((msg.get("chat") or {}).get("id") or "").strip()
            if chat_id != expected_chat_id:
                continue
            # Ignore bot's own messages
            if (msg.get("from") or {}).get("is_bot"):
                continue

            text = (msg.get("text") or "").strip()
            if not text:
                continue
            msg_id = int(msg.get("message_id") or 0) or None

            # Remote control slash commands
            if text.startswith("/"):
                self._handle_command(text, db, msg_id)
                continue

            # Parse answer for an open #Q question
            qid, clean_answer = self._match_reply_to_question(text, msg, db)
            if qid is None or not clean_answer:
                open_qs = db.list_open_questions()
                if len(open_qs) > 1:
                    q_list = "\n".join(f"• #Q{q.id}: {q.question_text[:70]}" for q in open_qs[:8])
                    self.send_text_with_id(
                        f"Tenho {len(open_qs)} perguntas abertas — responda usando swipe-to-reply na mensagem da pergunta "
                        f"ou digite `#Q<número> sua resposta`:\n{q_list}",
                        reply_to_message_id=msg_id,
                    )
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

    def _match_reply_to_question(self, text: str, msg: dict[str, Any], db: Database) -> tuple[int | None, str]:
        # 1. Explicit `#Q12 resposta` or `Q12: resposta`
        m = TAG_PREFIX_RE.match(text)
        if m:
            return int(m.group(1)), m.group(2).strip()

        # 2. Direct swipe-to-reply to the bot's question prompt message
        reply_obj = msg.get("reply_to_message")
        if isinstance(reply_obj, dict):
            reply_mid = int(reply_obj.get("message_id") or 0)
            if reply_mid:
                pq = db.find_open_question_by_telegram_message_id(reply_mid)
                if pq:
                    return pq.id, text.strip()
            # Also check if the replied message text contains `(#Q12)`
            reply_text = str(reply_obj.get("text") or "")
            qm = re.search(r"#Q(\d+)", reply_text, re.IGNORECASE)
            if qm:
                return int(qm.group(1)), text.strip()

        # 3. Convenience shortcut: if there is exactly ONE open question, accept the plain reply directly!
        open_qs = db.list_open_questions()
        if len(open_qs) == 1:
            return open_qs[0].id, text.strip()

        return None, ""

    def _handle_command(self, text: str, db: Database, reply_to: int | None) -> None:
        cmd = text.split()[0].lower().split("@")[0]
        if cmd == "/status":
            with db._connect() as conn:
                rows = conn.execute("SELECT status, COUNT(*) AS c FROM jobs GROUP BY status").fetchall()
            open_qs = db.list_open_questions()
            paused = is_manual_control_active(self.settings.data_dir)
            lines = ["📊 Status do Vaga-Agent 24/7:"]
            for r in rows:
                lines.append(f"• {r['status']}: {r['c']}")
            lines.append(f"• Perguntas abertas (#Q): {len(open_qs)}")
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
                "• /pausar — pausar a IA no noVNC para você usar\n"
                "• /retomar — devolver o noVNC para a IA\n\n"
                "💬 Para responder uma pergunta personalizada da Gupy/portal, basta responder a mensagem da pergunta aqui no Telegram!",
                reply_to_message_id=reply_to,
            )

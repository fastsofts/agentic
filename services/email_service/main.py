"""
Email Microservice — FastAPI
Handles:
  - IMAP polling thread (background) for inbound emails
  - Context-aware email parsing (thread detection, text extraction)
  - SMTP outbound sending
  - AI agent dispatch for intelligent replies
  - Celery tasks for heavy processing
"""
import asyncio
import email
import imaplib
import logging
import os
import re
import smtplib
import threading
import time
from contextlib import asynccontextmanager
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.header import decode_header
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import BackgroundTasks, FastAPI
from pydantic import BaseModel, EmailStr

from shared.config_loader import get_channel_config, get_app_settings, get_prompt
from shared.database import get_conversation_session
from shared.language_detector import detect_language

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")


# ─────────────────────────────────────────────
# HTML Stripper
# ─────────────────────────────────────────────

class _HTMLStripper(HTMLParser):
    def __init__(self):
        super().__init__()
        self.reset()
        self.fed = []

    def handle_data(self, d):
        self.fed.append(d)

    def get_data(self):
        return " ".join(self.fed)


def strip_html(html: str) -> str:
    s = _HTMLStripper()
    s.feed(html)
    text = s.get_data()
    # Collapse whitespace
    return re.sub(r"\s+", " ", text).strip()


# ─────────────────────────────────────────────
# Email Parser
# ─────────────────────────────────────────────

class EmailParser:
    """
    Parses raw email into structured data.
    Handles multipart, HTML/plain, thread detection, attachments.
    """

    def __init__(self):
        cfg = get_channel_config("email")
        self.parse_cfg = cfg.get("parsing", {})

    def parse_raw(self, raw_bytes: bytes) -> Dict[str, Any]:
        msg = email.message_from_bytes(raw_bytes)

        subject = self._decode_header_value(msg.get("Subject", ""))
        from_addr = self._parse_address(msg.get("From", ""))
        to_addr = msg.get("To", "")
        message_id = msg.get("Message-ID", "").strip("<>")
        in_reply_to = msg.get("In-Reply-To", "").strip("<>")
        references = [r.strip("<>") for r in msg.get("References", "").split() if r]
        date = msg.get("Date", "")

        text_body, html_body, attachments = self._extract_parts(msg)

        # Prefer plain text; strip HTML if no plain
        if self.parse_cfg.get("strip_html", True):
            body = text_body or strip_html(html_body)
        else:
            body = text_body or html_body

        # Remove quoted reply threads (lines starting with >)
        clean_body = self._remove_quoted_text(body)

        # Extract apartment/flat context from subject/body
        context = self._extract_context(subject, clean_body)

        return {
            "channel": "email",
            "message_id": message_id,
            "sender_email": from_addr[1] if isinstance(from_addr, tuple) else from_addr,
            "sender_name": from_addr[0] if isinstance(from_addr, tuple) else "",
            "to": to_addr,
            "subject": subject,
            "body": clean_body,
            "full_body": body,
            "html_body": html_body,
            "in_reply_to": in_reply_to,
            "references": references,
            "date": date,
            "attachments": attachments if self.parse_cfg.get("extract_attachments") else [],
            "is_reply": bool(in_reply_to),
            "thread_id": in_reply_to or message_id,
            "context": context,
        }

    def _decode_header_value(self, value: str) -> str:
        parts = decode_header(value)
        decoded = []
        for part, charset in parts:
            if isinstance(part, bytes):
                decoded.append(part.decode(charset or "utf-8", errors="replace"))
            else:
                decoded.append(part)
        return " ".join(decoded)

    def _parse_address(self, addr_str: str) -> Tuple[str, str]:
        """Returns (name, email) tuple."""
        match = re.match(r'"?([^"<]*)"?\s*<([^>]+)>', addr_str)
        if match:
            return match.group(1).strip(), match.group(2).strip()
        return "", addr_str.strip()

    def _extract_parts(self, msg) -> Tuple[str, str, List[Dict]]:
        text_body = ""
        html_body = ""
        attachments = []
        max_size = self.parse_cfg.get("max_attachment_size_mb", 25) * 1024 * 1024
        allowed_types = self.parse_cfg.get("allowed_attachment_types", [])

        if msg.is_multipart():
            for part in msg.walk():
                content_type = part.get_content_type()
                disposition = str(part.get("Content-Disposition", ""))
                filename = part.get_filename()

                if filename:
                    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
                    if ext in allowed_types:
                        payload = part.get_payload(decode=True)
                        if payload and len(payload) <= max_size:
                            attachments.append({
                                "filename": self._decode_header_value(filename),
                                "content_type": content_type,
                                "size": len(payload),
                                "data": payload,
                            })
                elif content_type == "text/plain" and "attachment" not in disposition:
                    text_body = part.get_payload(decode=True).decode("utf-8", errors="replace")
                elif content_type == "text/html" and "attachment" not in disposition:
                    html_body = part.get_payload(decode=True).decode("utf-8", errors="replace")
        else:
            content_type = msg.get_content_type()
            payload = msg.get_payload(decode=True)
            if payload:
                decoded = payload.decode("utf-8", errors="replace")
                if content_type == "text/html":
                    html_body = decoded
                else:
                    text_body = decoded

        return text_body, html_body, attachments

    def _remove_quoted_text(self, text: str) -> str:
        """Remove quoted reply text (lines starting with > or On ... wrote:)."""
        lines = text.split("\n")
        clean = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith(">"):
                break
            if re.match(r"^On .+ wrote:$", stripped):
                break
            clean.append(line)
        return "\n".join(clean).strip()

    def _extract_context(self, subject: str, body: str) -> Dict[str, Any]:
        """
        Extract apartment/block/flat identifiers from email content.
        Example: "Apartment 5B Tower 3" → {apartment: "5B", block: "Tower 3"}
        """
        context = {}
        combined = f"{subject} {body}".upper()

        # Flat/apartment number
        flat_match = re.search(r"\bFLAT[:\s#]*([A-Z0-9\-]+)\b", combined)
        if flat_match:
            context["flat"] = flat_match.group(1)

        apt_match = re.search(r"\bAPARTMENT[:\s#]*([A-Z0-9\-]+)\b", combined)
        if apt_match:
            context["apartment"] = apt_match.group(1)

        # Block/Tower
        block_match = re.search(r"\b(BLOCK|TOWER|WING)[:\s]*([A-Z0-9]+)\b", combined)
        if block_match:
            context["block"] = block_match.group(2)

        # Ticket reference
        ticket_match = re.search(r"\bTICKET[:\s#]*([A-Z0-9\-]+)\b", combined)
        if ticket_match:
            context["ticket_id"] = ticket_match.group(1)

        # Issue type keywords
        issue_keywords = {
            "plumbing": ["leak", "pipe", "water", "drain", "plumb"],
            "electrical": ["electric", "power", "light", "wiring", "switch"],
            "hvac": ["ac", "air condition", "hvac", "cooling", "heating"],
            "carpentry": ["door", "window", "wood", "cabinet", "carpent"],
            "pest": ["pest", "rat", "cockroach", "insect", "bug"],
            "cleaning": ["clean", "dirty", "hygiene", "sweep"],
        }
        body_lower = body.lower()
        for issue_type, keywords in issue_keywords.items():
            if any(kw in body_lower for kw in keywords):
                context["detected_issue_type"] = issue_type
                break

        return context


# ─────────────────────────────────────────────
# IMAP Poller (Background Thread)
# ─────────────────────────────────────────────

class IMAPPoller:
    """
    Polls IMAP server for new emails in a background thread.
    Thread-safe: dispatches to asyncio event loop for processing.
    """

    def __init__(self, event_loop: asyncio.AbstractEventLoop, processor: "EmailProcessor"):
        cfg = get_channel_config("email")
        inbound = cfg.get("inbound", {})
        self.server = os.getenv("EMAIL_IMAP_SERVER", "imap.gmail.com")
        self.port = inbound.get("port", 993)
        self.ssl = inbound.get("ssl", True)
        self.username = os.getenv("EMAIL_USERNAME", "")
        self.password = os.getenv("EMAIL_PASSWORD", "")
        self.folders = inbound.get("folders", ["INBOX"])
        self.poll_interval = inbound.get("poll_interval_seconds", 30)
        self.max_per_poll = inbound.get("max_emails_per_poll", 50)
        self.mark_seen = inbound.get("mark_seen", True)
        self._loop = event_loop
        self._processor = processor
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._parser = EmailParser()

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True, name="imap-poller")
        self._thread.start()
        logger.info("IMAP poller thread started.")

    def stop(self):
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=10)
        logger.info("IMAP poller thread stopped.")

    def _run(self):
        while not self._stop_event.is_set():
            try:
                self._poll_once()
            except Exception as e:
                logger.error(f"[IMAP] Poll error: {e}", exc_info=True)
            self._stop_event.wait(timeout=self.poll_interval)

    def _poll_once(self):
        if not self.username or not self.password:
            logger.warning("[IMAP] No credentials configured, skipping poll.")
            return

        if self.ssl:
            conn = imaplib.IMAP4_SSL(self.server, self.port)
        else:
            conn = imaplib.IMAP4(self.server, self.port)

        try:
            conn.login(self.username, self.password)
            for folder in self.folders:
                self._process_folder(conn, folder)
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    def _process_folder(self, conn: imaplib.IMAP4, folder: str):
        try:
            conn.select(folder)
        except Exception as e:
            logger.warning(f"[IMAP] Cannot select folder '{folder}': {e}")
            return

        _, data = conn.search(None, "UNSEEN")
        if not data or not data[0]:
            return

        message_ids = data[0].split()
        to_process = message_ids[-self.max_per_poll:]  # Newest first, limited
        logger.info(f"[IMAP] {len(message_ids)} unseen in {folder}, processing {len(to_process)}")

        for uid in to_process:
            try:
                _, msg_data = conn.fetch(uid, "(RFC822)")
                raw = msg_data[0][1]
                parsed = self._parser.parse_raw(raw)

                # Dispatch to async processor via event loop
                future = asyncio.run_coroutine_threadsafe(
                    self._processor.process_email(parsed),
                    self._loop,
                )
                # Wait with timeout to avoid runaway processing
                future.result(timeout=90)

                if self.mark_seen:
                    conn.store(uid, "+FLAGS", "\\Seen")
            except Exception as e:
                logger.error(f"[IMAP] Error processing email uid={uid}: {e}", exc_info=True)


# ─────────────────────────────────────────────
# SMTP Sender
# ─────────────────────────────────────────────

class SMTPSender:
    """Thread-safe SMTP email sender."""

    def __init__(self):
        cfg = get_channel_config("email")
        outbound = cfg.get("outbound", {})
        self.server = os.getenv("EMAIL_SMTP_SERVER", "smtp.gmail.com")
        self.port = outbound.get("port", 587)
        self.tls = outbound.get("tls", True)
        self.username = os.getenv("EMAIL_USERNAME", "")
        self.password = os.getenv("EMAIL_PASSWORD", "")
        self.from_name = outbound.get("from_name", "Memory Engine Support")
        self.from_email = os.getenv("EMAIL_FROM_ADDRESS", self.username)
        self.reply_to = os.getenv("EMAIL_REPLY_TO", self.from_email)
        self._lock = threading.Lock()

    def send(
        self,
        to: str,
        subject: str,
        body_text: str,
        body_html: Optional[str] = None,
        in_reply_to: Optional[str] = None,
        references: Optional[List[str]] = None,
        cc: Optional[List[str]] = None,
    ) -> bool:
        """Send email. Returns True on success."""
        try:
            msg = MIMEMultipart("alternative")
            msg["From"] = f"{self.from_name} <{self.from_email}>"
            msg["To"] = to
            msg["Subject"] = subject
            msg["Reply-To"] = self.reply_to
            if in_reply_to:
                msg["In-Reply-To"] = f"<{in_reply_to}>"
            if references:
                msg["References"] = " ".join(f"<{r}>" for r in references)
            if cc:
                msg["Cc"] = ", ".join(cc)

            msg.attach(MIMEText(body_text, "plain", "utf-8"))
            if body_html:
                msg.attach(MIMEText(body_html, "html", "utf-8"))

            with self._lock:
                with smtplib.SMTP(self.server, self.port) as server:
                    if self.tls:
                        server.starttls()
                    server.login(self.username, self.password)
                    all_recipients = [to] + (cc or [])
                    server.sendmail(self.from_email, all_recipients, msg.as_bytes())

            logger.info(f"[SMTP] Sent to {to}: {subject[:50]}")
            return True
        except Exception as e:
            logger.error(f"[SMTP] Failed to send to {to}: {e}")
            return False

    async def send_async(self, *args, **kwargs) -> bool:
        """Run blocking send in thread pool."""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, lambda: self.send(*args, **kwargs))


# ─────────────────────────────────────────────
# Email Processor (AI Dispatch)
# ─────────────────────────────────────────────

class EmailProcessor:
    """
    Processes parsed emails: language detection, session management,
    AI agent dispatch, reply sending.
    """

    def __init__(self, smtp_sender: SMTPSender):
        self.smtp = smtp_sender
        self._http_client = httpx.AsyncClient(timeout=httpx.Timeout(90.0))
        ai_port = get_app_settings()["services"]["ai_agent"]["port"]
        self._ai_url = f"http://ai_agent:{ai_port}/process"

    async def process_email(self, parsed: Dict[str, Any]) -> None:
        sender_email = parsed["sender_email"]
        body = parsed["body"]
        subject = parsed["subject"]
        message_id = parsed["message_id"]
        thread_id = parsed["thread_id"]

        logger.info(f"[EMAIL] Processing from={sender_email} subject={subject[:50]}")

        try:
            # Language detection
            session_store = get_conversation_session()
            session = await session_store.get("email", sender_email)
            hint_lang = session.get("language") if session else None
            lang, confidence = detect_language(body, None, hint_lang)

            # Update session
            session = await session_store.update_turns("email", sender_email, "user", body)
            await session_store.set_language("email", sender_email, lang)
            session["language"] = lang
            session["thread_id"] = thread_id
            session["subject"] = subject

            # Call AI agent
            agent_payload = {
                "channel": "email",
                "sender_id": sender_email,
                "sender_name": parsed.get("sender_name", ""),
                "message_id": message_id,
                "text": body,
                "subject": subject,
                "language": lang,
                "session": session,
                "context": parsed.get("context", {}),
                "attachments_count": len(parsed.get("attachments", [])),
                "is_reply": parsed.get("is_reply", False),
                "thread_id": thread_id,
                "message_type": "email",
            }

            response = await self._http_client.post(self._ai_url, json=agent_payload)
            response.raise_for_status()
            agent_result = response.json()

            # Update session with assistant reply
            reply_text = agent_result.get("reply", "")
            if reply_text:
                await session_store.update_turns("email", sender_email, "assistant", reply_text)

            # Build reply subject
            reply_subject = subject if subject.startswith("Re:") else f"Re: {subject}"

            # Generate HTML version
            reply_html = self._text_to_html(reply_text)

            # Send reply
            await self.smtp.send_async(
                to=sender_email,
                subject=reply_subject,
                body_text=reply_text,
                body_html=reply_html,
                in_reply_to=message_id,
                references=[message_id] + parsed.get("references", []),
            )

            # Notify property manager if escalation
            if agent_result.get("escalate"):
                await self._notify_manager(agent_result, parsed, lang)

        except httpx.HTTPError as e:
            logger.error(f"[EMAIL] AI agent call failed: {e}")
            lang = "en"
            error_msg = get_prompt(lang, "error_generic")
            reply_subject = subject if subject.startswith("Re:") else f"Re: {subject}"
            await self.smtp.send_async(
                to=sender_email,
                subject=reply_subject,
                body_text=error_msg,
            )
        except Exception as e:
            logger.exception(f"[EMAIL] Unexpected error: {e}")

    def _text_to_html(self, text: str) -> str:
        escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        paragraphs = escaped.split("\n\n")
        html_paragraphs = "".join(f"<p>{p.replace(chr(10), '<br>')}</p>" for p in paragraphs)
        return f"""
        <html><body style="font-family: Arial, sans-serif; color: #333;">
        {html_paragraphs}
        <hr style="margin-top: 20px; border: none; border-top: 1px solid #eee;">
        <p style="font-size: 11px; color: #999;">Memory Engine — Powered by AI</p>
        </body></html>
        """

    async def _notify_manager(self, agent_result: Dict, original: Dict, lang: str):
        """Send escalation email to property manager."""
        manager_email = agent_result.get("manager_email")
        if not manager_email:
            return
        escalation_body = (
            f"Escalation from: {original['sender_email']}\n"
            f"Subject: {original['subject']}\n\n"
            f"Original message:\n{original['body'][:500]}\n\n"
            f"Agent note: {agent_result.get('escalation_reason', 'Manual review needed.')}"
        )
        await self.smtp.send_async(
            to=manager_email,
            subject=f"[ESCALATION] {original['subject']}",
            body_text=escalation_body,
        )


# ─────────────────────────────────────────────
# Pydantic Models
# ─────────────────────────────────────────────

class SendEmailRequest(BaseModel):
    to: str
    subject: str
    body: str
    body_html: Optional[str] = None
    in_reply_to: Optional[str] = None


# ─────────────────────────────────────────────
# FastAPI App
# ─────────────────────────────────────────────

smtp_sender = SMTPSender()
email_processor = EmailProcessor(smtp_sender)
_imap_poller: Optional[IMAPPoller] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _imap_poller
    loop = asyncio.get_event_loop()
    _imap_poller = IMAPPoller(loop, email_processor)
    _imap_poller.start()
    logger.info("Email service started with IMAP polling.")
    yield
    _imap_poller.stop()
    await email_processor._http_client.aclose()
    logger.info("Email service stopped.")


app = FastAPI(
    title="Memory Engine — Email Service",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "email"}


@app.post("/send")
async def send_email(req: SendEmailRequest):
    """Send an outbound email (used by other services/AI agent)."""
    success = await smtp_sender.send_async(
        to=req.to,
        subject=req.subject,
        body_text=req.body,
        body_html=req.body_html,
        in_reply_to=req.in_reply_to,
    )
    return {"status": "sent" if success else "failed"}


@app.post("/process-test")
async def process_test_email(body: Dict[str, Any], background_tasks: BackgroundTasks):
    """Test endpoint: manually inject a pre-parsed email for processing."""
    background_tasks.add_task(email_processor.process_email, body)
    return {"status": "queued"}


@app.get("/session/{sender_email:path}")
async def get_email_session(sender_email: str):
    session = await get_conversation_session().get("email", sender_email)
    return session or {}


if __name__ == "__main__":
    import uvicorn
    cfg = get_app_settings().get("services", {}).get("email_service", {})
    uvicorn.run(
        "main:app",
        host=cfg.get("host", "0.0.0.0"),
        port=cfg.get("port", 8002),
        workers=1,  # Single worker for IMAP thread safety
        log_level="info",
    )

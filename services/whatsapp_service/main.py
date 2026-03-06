"""
WhatsApp Microservice — FastAPI
Handles:
  - Webhook verification (GET /webhook)
  - Inbound message processing (POST /webhook)
  - Outbound message sending (/send)
  - Background Celery task dispatch for AI processing
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
import threading
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from shared.config_loader import get_channel_config, get_app_settings
from shared.database import get_conversation_session, ConversationSession
from shared.language_detector import detect_language

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")


# ─────────────────────────────────────────────
# Pydantic Models
# ─────────────────────────────────────────────

class WhatsAppTextMessage(BaseModel):
    body: str


class WhatsAppAudioMessage(BaseModel):
    id: str
    mime_type: Optional[str] = None


class WhatsAppImageMessage(BaseModel):
    id: str
    caption: Optional[str] = None
    mime_type: Optional[str] = None


class WhatsAppDocumentMessage(BaseModel):
    id: str
    filename: Optional[str] = None
    caption: Optional[str] = None


class WhatsAppMessage(BaseModel):
    id: str
    from_: str = Field(alias="from")
    timestamp: str
    type: str
    text: Optional[WhatsAppTextMessage] = None
    audio: Optional[WhatsAppAudioMessage] = None
    image: Optional[WhatsAppImageMessage] = None
    document: Optional[WhatsAppDocumentMessage] = None
    context: Optional[Dict[str, Any]] = None

    class Config:
        populate_by_name = True


class OutboundTextRequest(BaseModel):
    to: str
    body: str
    preview_url: bool = False


class OutboundTemplateRequest(BaseModel):
    to: str
    template_name: str
    language_code: str = "en_US"
    components: List[Dict[str, Any]] = []


class OutboundInteractiveRequest(BaseModel):
    to: str
    header_text: Optional[str] = None
    body_text: str
    footer_text: Optional[str] = None
    buttons: List[Dict[str, Any]] = []


# ─────────────────────────────────────────────
# WhatsApp API Client
# ─────────────────────────────────────────────

class WhatsAppAPIClient:
    """
    Async client for Meta WhatsApp Business API.
    All config driven from config/channels.json.
    """

    def __init__(self):
        cfg = get_channel_config("whatsapp")
        api_cfg = cfg.get("api", {}) if "api" in cfg else cfg
        self.base_url = f"https://graph.facebook.com/v20.0"
        self.phone_number_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
        self.access_token = os.getenv("WHATSAPP_ACCESS_TOKEN", "")
        self.verify_token = os.getenv("WHATSAPP_VERIFY_TOKEN", "memory_engine_verify")
        self.rate_cfg = cfg.get("rate_limits", {})
        self._client: Optional[httpx.AsyncClient] = None
        self._semaphore = asyncio.Semaphore(50)  # Concurrent outbound requests
        # Rate limiting state
        self._message_count = 0
        self._window_start = time.time()
        self._lock = asyncio.Lock()

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                headers={"Authorization": f"Bearer {self.access_token}"},
                timeout=httpx.Timeout(30.0)
            )
        return self._client

    def _messages_url(self) -> str:
        return f"{self.base_url}/{self.phone_number_id}/messages"

    async def _check_rate_limit(self) -> None:
        """Sliding window rate limiter."""
        async with self._lock:
            now = time.time()
            if now - self._window_start > 1.0:
                self._window_start = now
                self._message_count = 0
            per_sec = self.rate_cfg.get("messages_per_second", 80)
            if self._message_count >= per_sec:
                sleep_time = 1.0 - (now - self._window_start) + 0.01
                await asyncio.sleep(max(0, sleep_time))
                self._window_start = time.time()
                self._message_count = 0
            self._message_count += 1

    async def send_text(self, to: str, body: str, preview_url: bool = False) -> Dict[str, Any]:
        await self._check_rate_limit()
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "text",
            "text": {"preview_url": preview_url, "body": body},
        }
        return await self._post(payload)

    async def send_template(
        self, to: str, template_name: str, language_code: str = "en_US",
        components: Optional[List[Dict]] = None
    ) -> Dict[str, Any]:
        await self._check_rate_limit()
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": language_code},
                "components": components or [],
            },
        }
        return await self._post(payload)

    async def send_interactive_buttons(
        self, to: str, body_text: str, buttons: List[Dict],
        header_text: Optional[str] = None, footer_text: Optional[str] = None
    ) -> Dict[str, Any]:
        await self._check_rate_limit()
        interactive = {
            "type": "button",
            "body": {"text": body_text},
            "action": {"buttons": buttons},
        }
        if header_text:
            interactive["header"] = {"type": "text", "text": header_text}
        if footer_text:
            interactive["footer"] = {"text": footer_text}
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "interactive",
            "interactive": interactive,
        }
        return await self._post(payload)

    async def mark_as_read(self, message_id: str) -> None:
        payload = {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
        }
        await self._post(payload)

    async def download_media(self, media_id: str) -> bytes:
        client = await self._get_client()
        # Step 1: get media URL
        r = await client.get(f"{self.base_url}/{media_id}")
        r.raise_for_status()
        url = r.json().get("url")
        # Step 2: download
        r2 = await client.get(url)
        r2.raise_for_status()
        return r2.content

    async def _post(self, payload: Dict) -> Dict[str, Any]:
        async with self._semaphore:
            client = await self._get_client()
            try:
                r = await client.post(self._messages_url(), json=payload)
                if r.status_code != 200:
                    logger.error(f"WhatsApp API error {r.status_code}: {r.text}")
                    r.raise_for_status()
                return r.json()
            except httpx.HTTPStatusError as e:
                logger.error(f"WhatsApp send failed: {e}")
                raise

    async def close(self):
        if self._client and not self._client.is_closed:
            await self._client.aclose()


# ─────────────────────────────────────────────
# Message Parser
# ─────────────────────────────────────────────

class WhatsAppMessageParser:
    """
    Extracts structured data from raw WhatsApp webhook payloads.
    Returns normalized message dict consumed by AI agent.
    """

    @staticmethod
    def parse_webhook(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """
        Parse a webhook payload. Returns list of normalized message events.
        """
        events = []
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {})
                if change.get("field") != "messages":
                    continue

                contacts = {c["wa_id"]: c for c in value.get("contacts", [])}
                statuses = value.get("statuses", [])

                for msg in value.get("messages", []):
                    sender_id = msg.get("from")
                    contact = contacts.get(sender_id, {})
                    normalized = WhatsAppMessageParser._normalize_message(msg, contact)
                    if normalized:
                        events.append(normalized)

                for status in statuses:
                    events.append({
                        "type": "status_update",
                        "message_id": status.get("id"),
                        "status": status.get("status"),
                        "recipient_id": status.get("recipient_id"),
                        "timestamp": status.get("timestamp"),
                    })
        return events

    @staticmethod
    def _normalize_message(msg: Dict, contact: Dict) -> Optional[Dict]:
        msg_type = msg.get("type")
        sender_id = msg.get("from")
        timestamp = msg.get("timestamp")
        message_id = msg.get("id")

        base = {
            "channel": "whatsapp",
            "message_id": message_id,
            "sender_id": sender_id,
            "sender_name": contact.get("profile", {}).get("name", ""),
            "timestamp": timestamp,
            "type": msg_type,
            "raw_text": None,
            "media_id": None,
            "context_message_id": msg.get("context", {}).get("id"),
        }

        if msg_type == "text":
            base["raw_text"] = msg.get("text", {}).get("body", "")
        elif msg_type == "audio":
            base["media_id"] = msg.get("audio", {}).get("id")
            base["raw_text"] = "[Audio message - transcription pending]"
        elif msg_type == "image":
            base["media_id"] = msg.get("image", {}).get("id")
            caption = msg.get("image", {}).get("caption", "")
            base["raw_text"] = caption or "[Image received]"
        elif msg_type == "document":
            base["media_id"] = msg.get("document", {}).get("id")
            base["filename"] = msg.get("document", {}).get("filename")
            base["raw_text"] = msg.get("document", {}).get("caption", "[Document received]")
        elif msg_type == "interactive":
            interactive = msg.get("interactive", {})
            if interactive.get("type") == "button_reply":
                base["raw_text"] = interactive["button_reply"]["title"]
                base["button_id"] = interactive["button_reply"]["id"]
            elif interactive.get("type") == "list_reply":
                base["raw_text"] = interactive["list_reply"]["title"]
        else:
            return None  # Unsupported type

        return base


# ─────────────────────────────────────────────
# Background Processing
# ─────────────────────────────────────────────

class MessageProcessor:
    """
    Dispatches inbound messages to AI agent service asynchronously.
    Uses threading for CPU-bound dispatch while keeping FastAPI async.
    """

    def __init__(self):
        self._http_client = httpx.AsyncClient(timeout=httpx.Timeout(60.0))
        self._ai_agent_url = f"http://ai_agent:{get_app_settings()['services']['ai_agent']['port']}/process"

    async def process_message(
        self,
        normalized_msg: Dict[str, Any],
        wa_client: WhatsAppAPIClient,
        session_store: ConversationSession,
    ) -> None:
        """
        Full pipeline for one inbound message:
        1. Detect language
        2. Load/update conversation session
        3. Dispatch to AI agent
        4. Send AI response back via WhatsApp
        """
        sender_id = normalized_msg["sender_id"]
        raw_text = normalized_msg.get("raw_text", "")
        message_id = normalized_msg["message_id"]

        # Mark as read immediately (UX)
        asyncio.create_task(wa_client.mark_as_read(message_id))

        try:
            # 1. Language detection
            session = await session_store.get("whatsapp", sender_id)
            hint_lang = session.get("language") if session else None
            lang, confidence = detect_language(raw_text, sender_id, hint_lang)
            logger.info(f"[WA] sender={sender_id} lang={lang}({confidence:.2f}) text={raw_text[:60]}")

            # 2. Update session
            session = await session_store.update_turns("whatsapp", sender_id, "user", raw_text)
            await session_store.set_language("whatsapp", sender_id, lang)
            session["language"] = lang

            # 3. Call AI agent service
            agent_payload = {
                "channel": "whatsapp",
                "sender_id": sender_id,
                "sender_name": normalized_msg.get("sender_name", ""),
                "message_id": message_id,
                "text": raw_text,
                "language": lang,
                "session": session,
                "media_id": normalized_msg.get("media_id"),
                "context_message_id": normalized_msg.get("context_message_id"),
                "message_type": normalized_msg.get("type", "text"),
            }

            response = await self._http_client.post(self._ai_agent_url, json=agent_payload)
            response.raise_for_status()
            agent_result = response.json()

            # 4. Send reply
            reply_text = agent_result.get("reply", "")
            if reply_text:
                await session_store.update_turns("whatsapp", sender_id, "assistant", reply_text)

            # Check if interactive buttons needed
            buttons = agent_result.get("buttons", [])
            if buttons and reply_text:
                await wa_client.send_interactive_buttons(
                    to=sender_id,
                    body_text=reply_text,
                    buttons=buttons,
                    footer_text=agent_result.get("footer"),
                )
            elif reply_text:
                await wa_client.send_text(to=sender_id, body=reply_text)

            # Send follow-up messages if any
            for extra in agent_result.get("extra_messages", []):
                await asyncio.sleep(0.5)
                await wa_client.send_text(to=sender_id, body=extra)

        except httpx.HTTPError as e:
            logger.error(f"[WA] AI agent call failed: {e}")
            from shared.config_loader import get_prompt
            session = await session_store.get("whatsapp", sender_id) or {}
            lang = session.get("language", "en")
            error_msg = get_prompt(lang, "error_generic")
            await wa_client.send_text(to=sender_id, body=error_msg)
        except Exception as e:
            logger.exception(f"[WA] Unexpected error processing message: {e}")


# ─────────────────────────────────────────────
# FastAPI App
# ─────────────────────────────────────────────

wa_client = WhatsAppAPIClient()
parser = WhatsAppMessageParser()
processor = MessageProcessor()

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("WhatsApp service starting...")
    yield
    await wa_client.close()
    await processor._http_client.aclose()
    logger.info("WhatsApp service stopped.")


app = FastAPI(
    title="Memory Engine — WhatsApp Service",
    version="1.0.0",
    lifespan=lifespan,
)


def verify_signature(body: bytes, signature: str) -> bool:
    """Verify Meta webhook signature."""
    app_secret = os.getenv("WHATSAPP_APP_SECRET", "")
    if not app_secret:
        return True  # Skip in dev
    expected = "sha256=" + hmac.new(
        app_secret.encode(), body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "whatsapp"}


@app.get("/webhook")
async def verify_webhook(
    hub_mode: str = Query(alias="hub.mode"),
    hub_challenge: str = Query(alias="hub.challenge"),
    hub_verify_token: str = Query(alias="hub.verify_token"),
):
    """Meta webhook verification."""
    if hub_mode == "subscribe" and hub_verify_token == wa_client.verify_token:
        logger.info("WhatsApp webhook verified.")
        return PlainTextResponse(hub_challenge)
    raise HTTPException(status_code=403, detail="Verification failed")


@app.post("/webhook")
async def receive_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_hub_signature_256: Optional[str] = Header(None),
):
    """
    Receive inbound messages from Meta.
    Immediately returns 200 OK, then processes in background.
    """
    body = await request.body()

    # Signature verification
    if x_hub_signature_256 and not verify_signature(body, x_hub_signature_256):
        raise HTTPException(status_code=401, detail="Invalid signature")

    payload = json.loads(body)

    # Fast path: not a message webhook
    if payload.get("object") != "whatsapp_business_account":
        return JSONResponse({"status": "ignored"})

    # Parse all messages
    events = parser.parse_webhook(payload)
    session_store = get_conversation_session()

    for event in events:
        if event.get("type") == "status_update":
            # Handle delivery receipts in background
            background_tasks.add_task(_handle_status_update, event)
        elif event.get("raw_text") is not None:
            # Process real messages in background (non-blocking)
            background_tasks.add_task(
                processor.process_message,
                event,
                wa_client,
                session_store,
            )

    return JSONResponse({"status": "ok"})


@app.post("/send/text")
async def send_text_message(req: OutboundTextRequest):
    """Directly send a text message (used by other services)."""
    result = await wa_client.send_text(req.to, req.body, req.preview_url)
    return {"status": "sent", "result": result}


@app.post("/send/template")
async def send_template_message(req: OutboundTemplateRequest):
    result = await wa_client.send_template(req.to, req.template_name, req.language_code, req.components)
    return {"status": "sent", "result": result}


@app.post("/send/interactive")
async def send_interactive_message(req: OutboundInteractiveRequest):
    result = await wa_client.send_interactive_buttons(
        req.to, req.body_text, req.buttons, req.header_text, req.footer_text
    )
    return {"status": "sent", "result": result}


@app.get("/session/{sender_id}")
async def get_session(sender_id: str):
    """Debug endpoint: get conversation session for a sender."""
    session = await get_conversation_session().get("whatsapp", sender_id)
    return session or {}


async def _handle_status_update(event: Dict[str, Any]) -> None:
    """Log delivery/read receipts."""
    logger.info(
        f"[WA] Status update: msg_id={event.get('message_id')} "
        f"status={event.get('status')} to={event.get('recipient_id')}"
    )


# ─────────────────────────────────────────────
# Entry Point
# ─────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    cfg = get_app_settings().get("services", {}).get("whatsapp_service", {})
    uvicorn.run(
        "main:app",
        host=cfg.get("host", "0.0.0.0"),
        port=cfg.get("port", 8001),
        workers=cfg.get("workers", 4),
        log_level="info",
    )

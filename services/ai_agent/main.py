"""
AI Agent Microservice — FastAPI
The brain of Memory Engine.
Handles: context-aware reasoning, vendor selection, owner relay,
         multi-turn conversation, issue classification, CRM updates.

Architecture:
  - AgentOrchestrator: stateful multi-step reasoning pipeline
  - IssueClassifier: NLP-based issue type + severity detection
  - VendorSelector: queries DB and scores vendors
  - OwnerRelay: manages owner ↔ vendor communication
  - CRMSync: writes back to PostgreSQL
"""
import asyncio
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import BackgroundTasks, FastAPI
from pydantic import BaseModel
from sqlalchemy import text

from shared.config_loader import (
    get_app_settings, get_languages_config, get_models_config,
    get_prompt, get_model_for_issue
)
from shared.database import get_db_session, get_conversation_session
from shared.minimax_client import get_minimax_client, Message
from shared.language_detector import detect_language

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")


# ─────────────────────────────────────────────
# Enums & Dataclasses
# ─────────────────────────────────────────────

class IssueType(str, Enum):
    PLUMBING = "plumbing"
    ELECTRICAL = "electrical"
    HVAC = "hvac"
    APPLIANCE = "appliance"
    PAINTING = "painting"
    CARPENTRY = "carpentry"
    PEST_CONTROL = "pest_control"
    CLEANING = "cleaning"
    WATERPROOFING = "waterproofing"
    GLASS = "glass"
    LOCKSMITH = "locksmith"
    WELDING = "welding"
    TILING = "tiling"
    STATUS_CHECK = "status_check"
    FAQ = "faq"
    GREETING = "greeting"
    CONFIRMATION = "confirmation"
    ESCALATION = "escalation"
    OWNER_RELAY = "owner_relay"
    UNKNOWN = "unknown"


class Severity(str, Enum):
    CRITICAL = "critical"    # Safety risk (gas leak, electrical fire)
    HIGH = "high"            # Major impact (no AC in summer, flood)
    MEDIUM = "medium"        # Inconvenience (slow drain, broken lock)
    LOW = "low"              # Minor (peeling paint, cosmetic)


@dataclass
class ClassifiedIssue:
    issue_type: IssueType
    severity: Severity
    summary: str
    keywords: List[str] = field(default_factory=list)
    preferred_slot: Optional[str] = None
    affected_area: Optional[str] = None


@dataclass
class AgentContext:
    """Full context assembled before reasoning."""
    sender_id: str
    channel: str
    language: str
    text: str
    session: Dict[str, Any]
    customer: Optional[Dict] = None
    flat: Optional[Dict] = None
    block: Optional[Dict] = None
    apartment: Optional[Dict] = None
    active_tickets: List[Dict] = field(default_factory=list)
    past_vendors: List[Dict] = field(default_factory=list)
    classified_issue: Optional[ClassifiedIssue] = None


@dataclass
class AgentResponse:
    reply: str
    buttons: List[Dict] = field(default_factory=list)
    extra_messages: List[str] = field(default_factory=list)
    escalate: bool = False
    manager_email: Optional[str] = None
    escalation_reason: Optional[str] = None
    ticket_id: Optional[str] = None
    action_taken: Optional[str] = None


# ─────────────────────────────────────────────
# Issue Classifier
# ─────────────────────────────────────────────

class IssueClassifier:
    """
    Classifies incoming message into issue type + severity.
    Uses keyword matching first (fast path), then LLM for ambiguous cases.
    """

    KEYWORD_MAP = {
        IssueType.PLUMBING: ["leak", "pipe", "water", "drain", "faucet", "toilet", "plumb",
                              "fuga", "tubería", "grifo", "desagüe"],
        IssueType.ELECTRICAL: ["electric", "power", "light", "wiring", "switch", "circuit",
                                "eléctrico", "luz", "interruptor", "corriente"],
        IssueType.HVAC: ["ac", "air condition", "hvac", "cool", "heat", "ventilation",
                          "aire acondicionado", "calefacción", "ventilación"],
        IssueType.APPLIANCE: ["appliance", "washing machine", "fridge", "refrigerator", "oven",
                               "lavadora", "nevera", "horno", "electrodoméstico"],
        IssueType.PEST_CONTROL: ["pest", "rat", "cockroach", "insect", "bug", "termite", "ant",
                                   "rata", "cucaracha", "termitas", "plaga"],
        IssueType.CLEANING: ["clean", "dirty", "garbage", "hygiene", "limpiar", "sucio", "basura"],
        IssueType.PAINTING: ["paint", "wall", "peel", "crack", "pintura", "pared", "descascarar"],
        IssueType.CARPENTRY: ["door", "window", "wood", "cabinet", "carpent", "puerta", "ventana", "madera"],
        IssueType.STATUS_CHECK: ["status", "ticket", "update", "follow", "estado", "ticket", "seguimiento"],
        IssueType.GREETING: ["hello", "hi ", "hey", "good morning", "hola", "buenos días", "buenas"],
        IssueType.CONFIRMATION: ["yes", "confirm", "ok", "okay", "sure", "sí", "confirmar", "aceptar"],
        IssueType.ESCALATION: ["complaint", "urgent", "emergency", "manager", "unacceptable",
                                "queja", "urgente", "emergencia", "gerente"],
    }

    SEVERITY_KEYWORDS = {
        Severity.CRITICAL: ["fire", "gas leak", "flood", "danger", "emergency", "fuego", "fuga de gas",
                             "inundación", "peligro", "emergencia"],
        Severity.HIGH: ["no water", "no power", "no ac", "broken", "major", "sin agua", "sin luz",
                         "sin ac", "roto", "mayor"],
        Severity.LOW: ["minor", "small", "cosmetic", "slight", "menor", "pequeño", "cosmético"],
    }

    async def classify(self, text: str, language: str, use_llm: bool = True) -> ClassifiedIssue:
        text_lower = text.lower()

        # Fast keyword matching
        issue_type = IssueType.UNKNOWN
        max_matches = 0
        for itype, keywords in self.KEYWORD_MAP.items():
            matches = sum(1 for kw in keywords if kw in text_lower)
            if matches > max_matches:
                max_matches = matches
                issue_type = itype

        # Severity
        severity = Severity.MEDIUM
        for sev, keywords in self.SEVERITY_KEYWORDS.items():
            if any(kw in text_lower for kw in keywords):
                severity = sev
                break

        # If still unknown and text is long, use LLM
        if issue_type == IssueType.UNKNOWN and use_llm and len(text) > 20:
            issue_type, severity = await self._llm_classify(text, language)

        # Extract area
        area_match = re.search(
            r"\b(bedroom|bathroom|kitchen|living|hall|balcony|dormitorio|baño|cocina|sala|balcón)\b",
            text_lower
        )
        affected_area = area_match.group(1) if area_match else None

        return ClassifiedIssue(
            issue_type=issue_type,
            severity=severity,
            summary=text[:200],
            keywords=[kw for kw in self.KEYWORD_MAP.get(issue_type, []) if kw in text_lower],
            affected_area=affected_area,
        )

    async def _llm_classify(self, text: str, language: str) -> Tuple[IssueType, Severity]:
        try:
            client = get_minimax_client()
            prompt = f"""Classify this apartment maintenance message into ONE category.
Categories: {[e.value for e in IssueType]}
Severity: {[e.value for e in Severity]}

Message: "{text}"

Respond ONLY with JSON: {{"type": "...", "severity": "..."}}"""

            response = await client.chat(
                messages=[Message(role="user", content=prompt)],
                task_type="high_speed_tasks",
                language=language,
            )
            data = json.loads(response.content.strip())
            itype = IssueType(data.get("type", "unknown"))
            sev = Severity(data.get("severity", "medium"))
            return itype, sev
        except Exception as e:
            logger.warning(f"LLM classification failed: {e}")
            return IssueType.UNKNOWN, Severity.MEDIUM


# ─────────────────────────────────────────────
# Context Loader (DB Queries)
# ─────────────────────────────────────────────

class ContextLoader:
    """Loads customer, flat, block, apartment data from PostgreSQL."""

    async def load_customer_context(
        self,
        sender_id: str,
        channel: str,
        email_context: Optional[Dict] = None,
    ) -> AgentContext:
        """Build full context from DB for a given sender."""
        ctx = AgentContext(
            sender_id=sender_id,
            channel=channel,
            language="en",
            text="",
            session={},
        )

        async with get_db_session() as db:
            # Look up by phone (WhatsApp) or email
            if channel == "whatsapp":
                result = await db.execute(
                    text("""
                        SELECT u.id, u.first_name, u.last_name, u.email, u.phone,
                               u.preferred_lang, t.flat_id, o.flat_id as owner_flat_id
                        FROM users u
                        LEFT JOIN tenants t ON t.user_id = u.id
                        LEFT JOIN owners o ON o.user_id = u.id
                        WHERE u.phone = :phone
                        LIMIT 1
                    """),
                    {"phone": sender_id}
                )
            else:
                result = await db.execute(
                    text("""
                        SELECT u.id, u.first_name, u.last_name, u.email, u.phone,
                               u.preferred_lang, t.flat_id, o.flat_id as owner_flat_id
                        FROM users u
                        LEFT JOIN tenants t ON t.user_id = u.id
                        LEFT JOIN owners o ON o.user_id = u.id
                        WHERE u.email = :email
                        LIMIT 1
                    """),
                    {"email": sender_id}
                )

            row = result.mappings().first()
            if row:
                ctx.customer = dict(row)
                if row.get("preferred_lang"):
                    ctx.language = row["preferred_lang"]

                flat_id = row.get("flat_id") or row.get("owner_flat_id")
                if flat_id:
                    await self._load_flat_context(db, ctx, flat_id)

            # Load active tickets
            if ctx.customer:
                tickets_result = await db.execute(
                    text("""
                        SELECT id, title, status, category, priority, created_at
                        FROM tickets
                        WHERE created_by = :uid AND status NOT IN ('closed', 'resolved')
                        ORDER BY created_at DESC LIMIT 5
                    """),
                    {"uid": ctx.customer["id"]}
                )
                ctx.active_tickets = [dict(r) for r in tickets_result.mappings()]

        return ctx

    async def _load_flat_context(self, db, ctx: AgentContext, flat_id: str):
        flat_result = await db.execute(
            text("""
                SELECT f.id, f.flat_number, f.floor_number, f.bhk_type, f.area_sqft,
                       b.id as block_id, b.name as block_name, b.code as block_code,
                       a.id as apartment_id, a.name as apartment_name, a.code as apartment_code,
                       a.contact_email as manager_email
                FROM flats f
                JOIN blocks b ON b.id = f.block_id
                JOIN apartments a ON a.id = b.apartment_id
                WHERE f.id = :flat_id
            """),
            {"flat_id": flat_id}
        )
        row = flat_result.mappings().first()
        if row:
            d = dict(row)
            ctx.flat = {"id": d["id"], "number": d["flat_number"], "floor": d["floor_number"], "bhk": d["bhk_type"]}
            ctx.block = {"id": d["block_id"], "name": d["block_name"], "code": d["block_code"]}
            ctx.apartment = {"id": d["apartment_id"], "name": d["apartment_name"],
                              "code": d["apartment_code"], "manager_email": d["manager_email"]}


# ─────────────────────────────────────────────
# Vendor Selector
# ─────────────────────────────────────────────

class VendorSelector:
    """
    Queries DB for suitable vendors and ranks them.
    In production: integrates with LightGBM scoring model.
    """

    async def find_vendors(
        self,
        issue_type: IssueType,
        apartment_id: Optional[str],
        language: str = "en",
        limit: int = 5,
    ) -> List[Dict[str, Any]]:
        """Find and rank vendors for an issue type."""
        async with get_db_session() as db:
            # Map issue type to skill category
            category_map = {
                IssueType.PLUMBING: "Plumbing",
                IssueType.ELECTRICAL: "Electrical",
                IssueType.HVAC: "HVAC",
                IssueType.APPLIANCE: "Appliance",
                IssueType.PAINTING: "Painting",
                IssueType.CARPENTRY: "Carpentry",
                IssueType.PEST_CONTROL: "Pest Control",
                IssueType.CLEANING: "Cleaning",
                IssueType.WATERPROOFING: "Waterproofing",
            }
            category = category_map.get(issue_type, "")

            if apartment_id:
                # Prefer vendors already registered with this apartment
                result = await db.execute(
                    text("""
                        SELECT v.id, v.business_name, v.phone, v.email,
                               v.avg_rating, v.total_jobs, v.city,
                               av.priority_rank,
                               ARRAY_AGG(DISTINCT s.name) as skills
                        FROM vendors v
                        JOIN apartment_vendors av ON av.vendor_id = v.id
                        JOIN engineers e ON e.vendor_id = v.id
                        JOIN skills s ON s.id = ANY(e.skill_ids)
                        WHERE av.apartment_id = :apt_id
                          AND s.category = :category
                          AND v.is_active = true
                        GROUP BY v.id, av.priority_rank
                        ORDER BY av.priority_rank ASC, v.avg_rating DESC
                        LIMIT :lim
                    """),
                    {"apt_id": apartment_id, "category": category, "lim": limit}
                )
            else:
                result = await db.execute(
                    text("""
                        SELECT v.id, v.business_name, v.phone, v.email,
                               v.avg_rating, v.total_jobs, v.city,
                               1 as priority_rank,
                               ARRAY_AGG(DISTINCT s.name) as skills
                        FROM vendors v
                        JOIN engineers e ON e.vendor_id = v.id
                        JOIN skills s ON s.id = ANY(e.skill_ids)
                        WHERE s.category = :category AND v.is_active = true
                        GROUP BY v.id
                        ORDER BY v.avg_rating DESC
                        LIMIT :lim
                    """),
                    {"category": category, "lim": limit}
                )

            return [dict(r) for r in result.mappings()]

    def format_vendor_recommendation(self, vendor: Dict, language: str) -> str:
        name = vendor.get("business_name", "")
        rating = vendor.get("avg_rating", 0)
        jobs = vendor.get("total_jobs", 0)

        if language == "es":
            return (
                f"*{name}* — Calificación: {rating}/5 ⭐ ({jobs} trabajos completados)\n"
                f"📞 {vendor.get('phone', 'N/A')}"
            )
        return (
            f"*{name}* — Rating: {rating}/5 ⭐ ({jobs} jobs completed)\n"
            f"📞 {vendor.get('phone', 'N/A')}"
        )


# ─────────────────────────────────────────────
# CRM Sync
# ─────────────────────────────────────────────

class CRMSync:
    """Writes tickets, conversations, messages back to PostgreSQL."""

    async def create_ticket(
        self,
        customer_id: str,
        flat_id: Optional[str],
        issue_type: str,
        title: str,
        description: str,
        priority: str = "medium",
        channel: str = "whatsapp",
    ) -> Optional[str]:
        """Create a ticket and return its ID."""
        try:
            async with get_db_session() as db:
                result = await db.execute(
                    text("""
                        INSERT INTO tickets (title, description, category, priority, status,
                                             created_by, flat_id, source_channel)
                        VALUES (:title, :desc, :cat, :priority, 'open', :uid, :flat_id, :channel)
                        RETURNING id
                    """),
                    {
                        "title": title[:255],
                        "desc": description,
                        "cat": issue_type,
                        "priority": priority,
                        "uid": customer_id,
                        "flat_id": flat_id,
                        "channel": channel,
                    }
                )
                row = result.first()
                return str(row[0]) if row else None
        except Exception as e:
            logger.error(f"[CRM] Failed to create ticket: {e}")
            return None

    async def save_conversation_turn(
        self,
        sender_id: str,
        channel: str,
        role: str,
        content: str,
        message_id: Optional[str] = None,
    ) -> None:
        try:
            async with get_db_session() as db:
                await db.execute(
                    text("""
                        INSERT INTO messages (conversation_id, direction, body, channel, external_message_id)
                        SELECT c.id, :direction, :body, :channel, :ext_id
                        FROM conversations c
                        JOIN users u ON u.id = c.customer_id
                        WHERE (u.phone = :sid OR u.email = :sid)
                          AND c.channel = :channel
                        ORDER BY c.created_at DESC LIMIT 1
                    """),
                    {
                        "direction": "inbound" if role == "user" else "outbound",
                        "body": content[:5000],
                        "channel": channel,
                        "ext_id": message_id,
                        "sid": sender_id,
                    }
                )
        except Exception as e:
            logger.debug(f"[CRM] Save turn: {e}")  # Non-critical


# ─────────────────────────────────────────────
# Agent Orchestrator — Core Pipeline
# ─────────────────────────────────────────────

SYSTEM_PROMPT = """You are the Memory Engine AI assistant for a property management system.
You help apartment residents in {language_name} with maintenance issues, vendor selection, and support.

PROPERTY CONTEXT:
{context_block}

INSTRUCTIONS:
1. Respond ONLY in {language_name}.
2. Be professional, empathetic, and concise.
3. For maintenance issues: gather details, recommend vendors from the database, confirm actions.
4. For status checks: report the exact ticket status.
5. For unclear messages: ask one clarifying question.
6. Never make up vendor names or ticket IDs — only use what's in the context.
7. If you need to escalate: say so clearly and explain why.
8. Keep responses under 300 words for WhatsApp; emails can be longer.

CONVERSATION HISTORY:
{history}"""


class AgentOrchestrator:
    """
    Multi-step reasoning pipeline.
    Steps: classify → load context → reason → respond → sync CRM
    """

    def __init__(self):
        self.classifier = IssueClassifier()
        self.context_loader = ContextLoader()
        self.vendor_selector = VendorSelector()
        self.crm_sync = CRMSync()

    async def process(self, request: "ProcessRequest") -> AgentResponse:
        """Main entry point for processing any inbound message."""
        text = request.text.strip()
        channel = request.channel
        sender_id = request.sender_id
        language = request.language
        session = request.session or {}

        logger.info(f"[AGENT] Processing: channel={channel} lang={language} text={text[:60]}")

        # Step 1: Classify
        classified = await self.classifier.classify(text, language)
        logger.info(f"[AGENT] Classified: type={classified.issue_type} sev={classified.severity}")

        # Step 2: Load context
        ctx = await self.context_loader.load_customer_context(
            sender_id, channel, request.context
        )
        ctx.text = text
        ctx.language = language
        ctx.session = session
        ctx.classified_issue = classified

        # Step 3: Route to appropriate handler
        if classified.issue_type == IssueType.GREETING:
            return await self._handle_greeting(ctx)
        elif classified.issue_type == IssueType.STATUS_CHECK:
            return await self._handle_status_check(ctx)
        elif classified.issue_type == IssueType.CONFIRMATION:
            return await self._handle_confirmation(ctx)
        elif classified.issue_type == IssueType.ESCALATION:
            return await self._handle_escalation(ctx)
        elif classified.issue_type in [IssueType.UNKNOWN, IssueType.FAQ]:
            return await self._handle_llm_response(ctx)
        else:
            return await self._handle_maintenance_issue(ctx)

    async def _handle_greeting(self, ctx: AgentContext) -> AgentResponse:
        lang = ctx.language
        name = ""
        if ctx.customer:
            name = ctx.customer.get("first_name", "")

        if ctx.flat:
            greeting = get_prompt(
                lang, "greeting"
            ).rstrip("?") + f", {name}!" if name else get_prompt(lang, "greeting")
        else:
            greeting = get_prompt(lang, "greeting")

        return AgentResponse(reply=greeting)

    async def _handle_status_check(self, ctx: AgentContext) -> AgentResponse:
        lang = ctx.language
        if not ctx.active_tickets:
            if lang == "es":
                return AgentResponse(reply="No tienes tickets activos en este momento.")
            return AgentResponse(reply="You have no active tickets at the moment.")

        # List recent tickets
        lines = []
        for t in ctx.active_tickets[:3]:
            status_display = t["status"].replace("_", " ").title()
            lines.append(f"• Ticket #{str(t['id'])[:8].upper()} — {t['title'][:40]} [{status_display}]")

        if lang == "es":
            reply = "Tus tickets activos:\n" + "\n".join(lines)
        else:
            reply = "Your active tickets:\n" + "\n".join(lines)

        return AgentResponse(reply=reply)

    async def _handle_confirmation(self, ctx: AgentContext) -> AgentResponse:
        """Handle yes/confirm responses — check pending actions in session."""
        session = ctx.session
        pending = session.get("context", {}).get("pending_action")
        lang = ctx.language

        if pending == "vendor_confirm":
            vendor_id = session.get("context", {}).get("pending_vendor_id")
            issue_type = session.get("context", {}).get("pending_issue_type", "unknown")

            ticket_id = None
            if ctx.customer:
                ticket_id = await self.crm_sync.create_ticket(
                    customer_id=ctx.customer["id"],
                    flat_id=ctx.flat.get("id") if ctx.flat else None,
                    issue_type=issue_type,
                    title=ctx.classified_issue.summary[:100] if ctx.classified_issue else "Maintenance Request",
                    description=ctx.text,
                    channel=ctx.channel,
                )

            if ticket_id:
                return AgentResponse(
                    reply=get_prompt(lang, "ticket_created", ticket_id=ticket_id[:8].upper()),
                    ticket_id=ticket_id,
                    action_taken="ticket_created",
                )

        if lang == "es":
            return AgentResponse(reply="¿Cómo puedo ayudarte?")
        return AgentResponse(reply="How can I help you?")

    async def _handle_escalation(self, ctx: AgentContext) -> AgentResponse:
        lang = ctx.language
        manager_email = ctx.apartment.get("manager_email") if ctx.apartment else None
        eta = "2 hours" if lang == "en" else "2 horas"

        reply = get_prompt(lang, "escalation", eta=eta)
        return AgentResponse(
            reply=reply,
            escalate=True,
            manager_email=manager_email,
            escalation_reason=f"Customer requested escalation. Message: {ctx.text[:200]}",
        )

    async def _handle_maintenance_issue(self, ctx: AgentContext) -> AgentResponse:
        """Full vendor selection pipeline."""
        lang = ctx.language
        classified = ctx.classified_issue

        # Find vendors
        apartment_id = ctx.apartment.get("id") if ctx.apartment else None
        vendors = await self.vendor_selector.find_vendors(
            classified.issue_type, apartment_id, lang
        )

        if not vendors:
            if lang == "es":
                reply = f"He registrado tu solicitud para {classified.issue_type.value}. Un agente te contactará pronto."
            else:
                reply = f"I've logged your {classified.issue_type.value} request. An agent will contact you shortly."
            return AgentResponse(reply=reply)

        # Build LLM-powered recommendation
        vendor_context = "\n".join([
            self.vendor_selector.format_vendor_recommendation(v, lang)
            for v in vendors[:3]
        ])

        context_block = self._build_context_block(ctx, vendor_context)
        history = self._build_history(ctx.session)
        lang_name = "Spanish" if lang == "es" else "English"

        system = SYSTEM_PROMPT.format(
            language_name=lang_name,
            context_block=context_block,
            history=history,
        )

        messages = [Message(role="user", content=ctx.text)]
        client = get_minimax_client()

        response = await client.chat(
            messages=messages,
            system_prompt=system,
            issue_type=classified.issue_type.value,
            message_length=len(ctx.text),
            turn_count=ctx.session.get("turn_count", 0),
            language=lang,
        )

        # Build confirm buttons
        top_vendor = vendors[0]
        buttons = [
            {"type": "reply", "reply": {"id": f"confirm_vendor_{top_vendor['id']}", "title": "✅ Confirm" if lang == "en" else "✅ Confirmar"}},
            {"type": "reply", "reply": {"id": "show_more_vendors", "title": "🔄 Other options" if lang == "en" else "🔄 Otras opciones"}},
        ]

        # Store pending action in session
        session_store = get_conversation_session()
        session = await session_store.get(ctx.channel, ctx.sender_id) or {}
        session["context"] = {
            "pending_action": "vendor_confirm",
            "pending_vendor_id": str(top_vendor["id"]),
            "pending_issue_type": classified.issue_type.value,
        }
        await session_store.set(ctx.channel, ctx.sender_id, session)

        return AgentResponse(
            reply=response.content,
            buttons=buttons,
        )

    async def _handle_llm_response(self, ctx: AgentContext) -> AgentResponse:
        """General LLM response for FAQ/unknown."""
        lang = ctx.language
        context_block = self._build_context_block(ctx, "")
        history = self._build_history(ctx.session)
        lang_name = "Spanish" if lang == "es" else "English"

        system = SYSTEM_PROMPT.format(
            language_name=lang_name,
            context_block=context_block,
            history=history,
        )

        client = get_minimax_client()
        response = await client.chat(
            messages=[Message(role="user", content=ctx.text)],
            system_prompt=system,
            task_type="high_speed_tasks",
            language=lang,
        )
        return AgentResponse(reply=response.content)

    def _build_context_block(self, ctx: AgentContext, vendor_context: str) -> str:
        lines = []
        if ctx.customer:
            c = ctx.customer
            lines.append(f"Customer: {c.get('first_name', '')} {c.get('last_name', '')} | {c.get('email', '')} | {c.get('phone', '')}")
        if ctx.flat:
            lines.append(f"Flat: {ctx.flat.get('number')} | Floor: {ctx.flat.get('floor')} | {ctx.flat.get('bhk')} BHK")
        if ctx.block:
            lines.append(f"Block: {ctx.block.get('name')} ({ctx.block.get('code')})")
        if ctx.apartment:
            lines.append(f"Apartment Complex: {ctx.apartment.get('name')} ({ctx.apartment.get('code')})")
        if ctx.active_tickets:
            ticket_summaries = ", ".join([f"#{str(t['id'])[:8].upper()} ({t['status']})" for t in ctx.active_tickets[:3]])
            lines.append(f"Open Tickets: {ticket_summaries}")
        if vendor_context:
            lines.append(f"\nAvailable Vendors:\n{vendor_context}")
        if not lines:
            lines.append("No customer profile found. Treat as new contact.")
        return "\n".join(lines)

    def _build_history(self, session: Dict) -> str:
        turns = session.get("turns", [])[-10:]  # Last 10 turns
        if not turns:
            return "No previous conversation."
        lines = []
        for t in turns:
            role = "Customer" if t["role"] == "user" else "Agent"
            lines.append(f"{role}: {t['content'][:150]}")
        return "\n".join(lines)


# ─────────────────────────────────────────────
# Pydantic Request/Response
# ─────────────────────────────────────────────

class ProcessRequest(BaseModel):
    channel: str
    sender_id: str
    sender_name: str = ""
    message_id: Optional[str] = None
    text: str
    language: str = "en"
    session: Optional[Dict[str, Any]] = None
    context: Optional[Dict[str, Any]] = None
    media_id: Optional[str] = None
    context_message_id: Optional[str] = None
    message_type: str = "text"
    subject: Optional[str] = None
    is_reply: bool = False
    thread_id: Optional[str] = None
    attachments_count: int = 0


# ─────────────────────────────────────────────
# FastAPI App
# ─────────────────────────────────────────────

orchestrator = AgentOrchestrator()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("AI Agent service starting...")
    yield
    client = get_minimax_client()
    await client.close()
    logger.info("AI Agent service stopped.")


app = FastAPI(
    title="Memory Engine — AI Agent Service",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "ai_agent"}


@app.post("/process")
async def process_message(request: ProcessRequest, background_tasks: BackgroundTasks):
    """Main endpoint: process any inbound message and return AI response."""
    try:
        result = await orchestrator.process(request)
        return {
            "reply": result.reply,
            "buttons": result.buttons,
            "extra_messages": result.extra_messages,
            "escalate": result.escalate,
            "manager_email": result.manager_email,
            "escalation_reason": result.escalation_reason,
            "ticket_id": result.ticket_id,
            "action_taken": result.action_taken,
        }
    except Exception as e:
        logger.exception(f"[AGENT] Process error: {e}")
        lang = request.language or "en"
        return {"reply": get_prompt(lang, "error_generic"), "buttons": [], "extra_messages": []}


@app.post("/classify")
async def classify_message(body: Dict[str, Any]):
    """Debug: classify a message without full processing."""
    text = body.get("text", "")
    lang = body.get("language", "en")
    classifier = IssueClassifier()
    result = await classifier.classify(text, lang)
    return {
        "issue_type": result.issue_type.value,
        "severity": result.severity.value,
        "keywords": result.keywords,
        "affected_area": result.affected_area,
    }


if __name__ == "__main__":
    import uvicorn
    cfg = get_app_settings().get("services", {}).get("ai_agent", {})
    uvicorn.run(
        "main:app",
        host=cfg.get("host", "0.0.0.0"),
        port=cfg.get("port", 8003),
        workers=cfg.get("workers", 4),
        log_level="info",
    )

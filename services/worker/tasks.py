"""
Celery tasks for async processing.
Covers: WhatsApp outbound, email outbound, ticket notifications,
        AI decision logging, owner relay, session cleanup.
"""
import logging
import os
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import httpx
from celery import Celery, shared_task
from celery.utils.log import get_task_logger

logger = get_task_logger(__name__)

# ─────────────────────────────────────────────
# Celery App Setup
# ─────────────────────────────────────────────

def make_celery() -> Celery:
    from shared.config_loader import get_app_settings
    cfg = get_app_settings()
    redis_url = os.getenv("REDIS_URL", "redis://localhost:6379")

    app = Celery("memory_engine")
    app.config_from_object({
        "broker_url": f"{redis_url}/2",
        "result_backend": f"{redis_url}/2",
        "task_serializer": "json",
        "result_serializer": "json",
        "accept_content": ["json"],
        "timezone": cfg.get("celery", {}).get("timezone", "Asia/Kolkata"),
        "task_routes": {
            "worker.tasks.send_whatsapp_*": {"queue": "whatsapp"},
            "worker.tasks.send_email_*": {"queue": "email"},
            "worker.tasks.process_ai_*": {"queue": "ai"},
            "worker.tasks.notify_*": {"queue": "default"},
            "worker.tasks.cleanup_*": {"queue": "default"},
        },
    })
    return app


celery_app = make_celery()


# ─────────────────────────────────────────────
# HTTP Clients (lazy)
# ─────────────────────────────────────────────

def _get_sync_client() -> httpx.Client:
    return httpx.Client(timeout=30.0)


def _service_url(service: str, path: str) -> str:
    from shared.config_loader import get_app_settings
    cfg = get_app_settings().get("services", {}).get(service, {})
    port = cfg.get("port", 8000)
    host = os.getenv(f"{service.upper()}_HOST", service)
    return f"http://{host}:{port}{path}"


# ─────────────────────────────────────────────
# WhatsApp Tasks
# ─────────────────────────────────────────────

@celery_app.task(
    name="worker.tasks.send_whatsapp_text",
    bind=True,
    max_retries=3,
    default_retry_delay=5,
    queue="whatsapp",
)
def send_whatsapp_text(self, to: str, body: str) -> Dict[str, Any]:
    """Send a WhatsApp text message."""
    try:
        with _get_sync_client() as client:
            r = client.post(
                _service_url("whatsapp_service", "/send/text"),
                json={"to": to, "body": body},
            )
            r.raise_for_status()
            return r.json()
    except Exception as exc:
        logger.error(f"[WA Task] Failed to send to {to}: {exc}")
        raise self.retry(exc=exc)


@celery_app.task(
    name="worker.tasks.send_whatsapp_template",
    bind=True,
    max_retries=3,
    queue="whatsapp",
)
def send_whatsapp_template(
    self, to: str, template_name: str,
    language_code: str = "en_US", components: Optional[List] = None
) -> Dict[str, Any]:
    try:
        with _get_sync_client() as client:
            r = client.post(
                _service_url("whatsapp_service", "/send/template"),
                json={
                    "to": to,
                    "template_name": template_name,
                    "language_code": language_code,
                    "components": components or [],
                },
            )
            r.raise_for_status()
            return r.json()
    except Exception as exc:
        raise self.retry(exc=exc)


@celery_app.task(
    name="worker.tasks.send_whatsapp_bulk",
    queue="whatsapp",
)
def send_whatsapp_bulk(recipients: List[Dict[str, str]], template_name: str) -> Dict[str, Any]:
    """Bulk send template messages to many recipients (e.g., block-wide notifications)."""
    results = {"sent": 0, "failed": 0, "errors": []}
    for r in recipients:
        try:
            send_whatsapp_template.apply_async(
                args=[r["phone"], template_name, r.get("lang_code", "en_US"), r.get("components", [])],
                countdown=results["sent"] * 0.05,  # Rate control: stagger sends
            )
            results["sent"] += 1
        except Exception as e:
            results["failed"] += 1
            results["errors"].append(str(e))
    return results


# ─────────────────────────────────────────────
# Email Tasks
# ─────────────────────────────────────────────

@celery_app.task(
    name="worker.tasks.send_email",
    bind=True,
    max_retries=3,
    default_retry_delay=10,
    queue="email",
)
def send_email(
    self,
    to: str,
    subject: str,
    body: str,
    body_html: Optional[str] = None,
    in_reply_to: Optional[str] = None,
) -> Dict[str, Any]:
    try:
        with _get_sync_client() as client:
            r = client.post(
                _service_url("email_service", "/send"),
                json={
                    "to": to,
                    "subject": subject,
                    "body": body,
                    "body_html": body_html,
                    "in_reply_to": in_reply_to,
                },
            )
            r.raise_for_status()
            return r.json()
    except Exception as exc:
        raise self.retry(exc=exc)


@celery_app.task(name="worker.tasks.send_email_bulk", queue="email")
def send_email_bulk(recipients: List[Dict], subject: str, body_template: str) -> Dict:
    """Bulk email - e.g., maintenance notice to entire apartment."""
    results = {"sent": 0, "failed": 0}
    for r in recipients:
        body = body_template.format(**r.get("vars", {}))
        try:
            send_email.apply_async(
                args=[r["email"], subject, body],
                countdown=results["sent"] * 0.1,
            )
            results["sent"] += 1
        except Exception:
            results["failed"] += 1
    return results


# ─────────────────────────────────────────────
# Notification Tasks
# ─────────────────────────────────────────────

@celery_app.task(name="worker.tasks.notify_ticket_created", queue="default")
def notify_ticket_created(
    ticket_id: str,
    customer_phone: Optional[str],
    customer_email: Optional[str],
    language: str = "en",
) -> None:
    """Notify customer when a ticket is created."""
    from shared.config_loader import get_prompt
    ticket_short = ticket_id[:8].upper()
    msg = get_prompt(language, "ticket_created", ticket_id=ticket_short)

    if customer_phone:
        send_whatsapp_text.apply_async(args=[customer_phone, msg])
    if customer_email:
        subject = f"Ticket Created: #{ticket_short}" if language == "en" else f"Ticket Creado: #{ticket_short}"
        send_email.apply_async(args=[customer_email, subject, msg])


@celery_app.task(name="worker.tasks.notify_vendor_assigned", queue="default")
def notify_vendor_assigned(
    ticket_id: str,
    vendor_name: str,
    customer_phone: Optional[str],
    customer_email: Optional[str],
    language: str = "en",
    eta: str = "",
) -> None:
    from shared.config_loader import get_prompt
    msg = get_prompt(language, "vendor_confirm",
                     vendor_name=vendor_name, rating="N/A", price="TBD", availability=eta)
    if customer_phone:
        send_whatsapp_text.apply_async(args=[customer_phone, msg])
    if customer_email:
        subject = "Vendor Assigned" if language == "en" else "Proveedor Asignado"
        send_email.apply_async(args=[customer_email, subject, msg])


@celery_app.task(name="worker.tasks.notify_owner_relay", queue="default")
def notify_owner_relay(
    owner_email: str,
    owner_phone: Optional[str],
    vendor_name: str,
    query: str,
    ticket_id: str,
    language: str = "en",
) -> None:
    """Relay vendor query to property owner."""
    if language == "es":
        subject = f"Consulta del Proveedor — Ticket #{ticket_id[:8].upper()}"
        body = (f"El proveedor {vendor_name} tiene una consulta sobre el ticket "
                f"#{ticket_id[:8].upper()}:\n\n{query}\n\nPor favor responda a este correo.")
    else:
        subject = f"Vendor Query — Ticket #{ticket_id[:8].upper()}"
        body = (f"Vendor {vendor_name} has a query regarding ticket "
                f"#{ticket_id[:8].upper()}:\n\n{query}\n\nPlease reply to this email.")

    send_email.apply_async(args=[owner_email, subject, body])
    if owner_phone:
        send_whatsapp_text.apply_async(args=[owner_phone, f"[{subject}]\n{body[:300]}"])


@celery_app.task(name="worker.tasks.notify_building_alert", queue="default")
def notify_building_alert(
    apartment_id: str,
    message: str,
    channels: List[str] = None,
) -> Dict:
    """
    Send alert to all residents in an apartment complex.
    Used for: water shutoff, power maintenance, emergency notices.
    """
    if channels is None:
        channels = ["whatsapp", "email"]

    # Would fetch all active residents from DB in production
    logger.info(f"[ALERT] Building alert for apartment {apartment_id}: {message[:60]}")
    return {"status": "dispatched", "apartment_id": apartment_id}


# ─────────────────────────────────────────────
# Maintenance / Cleanup Tasks
# ─────────────────────────────────────────────

@celery_app.task(name="worker.tasks.cleanup_expired_sessions", queue="default")
def cleanup_expired_sessions() -> Dict:
    """Remove expired conversation sessions from Redis."""
    import redis as sync_redis
    r = sync_redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379"), db=0)
    pattern = "conv:*"
    keys = r.keys(pattern)
    expired = 0
    for key in keys:
        ttl = r.ttl(key)
        if ttl == -1:  # No TTL set, clean up
            r.delete(key)
            expired += 1
    logger.info(f"[CLEANUP] Removed {expired} sessions without TTL")
    return {"cleaned": expired, "total_checked": len(keys)}


@celery_app.task(name="worker.tasks.health_check_all", queue="default")
def health_check_all() -> Dict:
    """Check health of all microservices."""
    from shared.config_loader import get_app_settings
    cfg = get_app_settings().get("services", {})
    results = {}
    with _get_sync_client() as client:
        for service, scfg in cfg.items():
            port = scfg.get("port")
            if not port:
                continue
            host = os.getenv(f"{service.upper()}_HOST", service)
            try:
                r = client.get(f"http://{host}:{port}/health", timeout=5.0)
                results[service] = {"status": "ok" if r.status_code == 200 else "degraded"}
            except Exception as e:
                results[service] = {"status": "down", "error": str(e)}
    logger.info(f"[HEALTH] {results}")
    return results


@celery_app.task(name="worker.tasks.log_ai_decision", queue="ai")
def log_ai_decision(log_data: Dict) -> None:
    """Persist AI decision to PostgreSQL for analytics."""
    import psycopg2
    try:
        conn = psycopg2.connect(
            host=os.getenv("DB_HOST", "localhost"),
            port=os.getenv("DB_PORT", "5432"),
            dbname=os.getenv("DB_NAME", "memory_engine"),
            user=os.getenv("DB_USER", "postgres"),
            password=os.getenv("DB_PASSWORD", "postgres"),
        )
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO ai_decision_log
                   (channel, sender_id, input_text, detected_language, issue_type,
                    severity, model_used, latency_ms, output_text, action_taken)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    log_data.get("channel"), log_data.get("sender_id"),
                    log_data.get("input_text", "")[:2000],
                    log_data.get("language", "en"), log_data.get("issue_type", ""),
                    log_data.get("severity", ""), log_data.get("model_used", ""),
                    log_data.get("latency_ms"), log_data.get("output_text", "")[:5000],
                    log_data.get("action_taken", ""),
                )
            )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"[LOG] Failed to save AI decision: {e}")


# ─────────────────────────────────────────────
# Celery Beat Schedule
# ─────────────────────────────────────────────

celery_app.conf.beat_schedule = {
    "cleanup-sessions": {
        "task": "worker.tasks.cleanup_expired_sessions",
        "schedule": 3600.0,  # Every hour
    },
    "health-check": {
        "task": "worker.tasks.health_check_all",
        "schedule": 60.0,  # Every minute
    },
}

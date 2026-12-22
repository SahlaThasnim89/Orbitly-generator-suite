"""Best-effort HITL notifications via webhook and/or SMTP email.

Configure either:
  HITL_WEBHOOK_URL=https://...            (JSON POST on every new ticket)
  SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, SMTP_FROM, HITL_NOTIFY_EMAIL
"""

import asyncio
import json
import os
import smtplib
import ssl
from email.message import EmailMessage


def webhook_url():
    return (os.environ.get("HITL_WEBHOOK_URL") or "").strip()


def smtp_configured():
    return all(
        (os.environ.get(key) or "").strip()
        for key in ("SMTP_HOST", "SMTP_PORT", "HITL_NOTIFY_EMAIL")
    )


def configured():
    return bool(webhook_url() or smtp_configured())


def _send_email_sync(subject, body):
    host = os.environ["SMTP_HOST"].strip()
    port = int(os.environ.get("SMTP_PORT", "587"))
    username = (os.environ.get("SMTP_USER") or "").strip()
    password = os.environ.get("SMTP_PASSWORD") or ""
    sender = (os.environ.get("SMTP_FROM") or username or "orbitly@localhost").strip()
    recipient = os.environ["HITL_NOTIFY_EMAIL"].strip()
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = recipient
    message.set_content(body)
    context = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=context, timeout=10) as server:
            if username:
                server.login(username, password)
            server.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=10) as server:
            server.starttls(context=context)
            if username:
                server.login(username, password)
            server.send_message(message)


async def notify_hitl(company_name, hitl):
    """Send a notification for a new HITL ticket. Never raises."""
    if not configured():
        return False
    payload = {
        "event": "hitl_escalation",
        "company": company_name,
        "ticket_id": hitl.get("id"),
        "call_id": hitl.get("call_id"),
        "reason": hitl.get("reason"),
        "summary": hitl.get("summary"),
        "created_at": hitl.get("created_at"),
    }
    sent = False
    url = webhook_url()
    if url:
        try:
            import httpx

            async with httpx.AsyncClient(timeout=8.0) as client:
                response = await client.post(url, json=payload)
                sent = sent or (200 <= response.status_code < 300)
        except Exception:
            pass
    if smtp_configured():
        try:
            subject = f"[Orbitly HITL] {company_name}: {hitl.get('reason') or 'Escalation'}"
            body = json.dumps(payload, indent=2, ensure_ascii=False)
            await asyncio.to_thread(_send_email_sync, subject, body)
            sent = True
        except Exception:
            pass
    return sent

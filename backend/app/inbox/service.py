"""Self-hosted async inbound SMTP server + OTP & magic-link extraction API."""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
import uuid
from dataclasses import dataclass, field
from email import message_from_bytes
from email.message import Message
from typing import Any

from aiosmtpd.controller import Controller

from backend.app.config import get_settings

OTP_REGEX = re.compile(r"\b(\d{4,8})\b")
URL_REGEX = re.compile(r"https?://[^\s<>\"']+")


@dataclass
class ReceivedEmail:
    recipient: str
    sender: str
    subject: str
    body_text: str
    received_at: float = field(default_factory=time.time)
    extracted_otps: list[str] = field(default_factory=list)
    extracted_links: list[str] = field(default_factory=list)


class _InboxHandler:
    def __init__(self, store: InboundInboxService) -> None:
        self.store = store

    async def handle_DATA(self, server: Any, session: Any, envelope: Any) -> str:
        msg: Message = message_from_bytes(envelope.content)
        subject = str(msg.get("Subject", ""))
        sender = str(envelope.mail_from or msg.get("From", ""))
        body_parts: list[str] = []
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() in {"text/plain", "text/html"}:
                    payload = part.get_payload(decode=True)
                    if isinstance(payload, bytes):
                        body_parts.append(payload.decode("utf-8", errors="replace"))
        else:
            payload = msg.get_payload(decode=True)
            if isinstance(payload, bytes):
                body_parts.append(payload.decode("utf-8", errors="replace"))
            else:
                body_parts.append(str(msg.get_payload()))
        body = "\n".join(body_parts)
        for rcpt in envelope.rcpt_tos:
            self.store.ingest_email(recipient=rcpt, sender=sender, subject=subject, body_text=body)
        return "250 OK"


class InboundInboxService:
    """Thread-safe local SMTP capture + API queryable per-session disposable inboxes."""

    def __init__(self) -> None:
        self._messages: dict[str, list[ReceivedEmail]] = {}
        self._controller: Controller | None = None

    def create_address(self, session_id: str) -> str:
        domain = get_settings().inbound_email_domain
        addr = f"agent-{session_id[:8]}-{uuid.uuid4().hex[:6]}@{domain}".lower()
        self._messages.setdefault(addr, [])
        return addr

    def ingest_email(self, *, recipient: str, sender: str, subject: str, body_text: str) -> ReceivedEmail:
        norm = recipient.strip().lower()
        otps = OTP_REGEX.findall(f"{subject}\n{body_text}")
        links = URL_REGEX.findall(body_text)
        rec = ReceivedEmail(
            recipient=norm,
            sender=sender,
            subject=subject,
            body_text=body_text,
            extracted_otps=otps[:5],
            extracted_links=links[:10],
        )
        self._messages.setdefault(norm, []).append(rec)
        return rec

    def get_messages(self, address: str) -> list[ReceivedEmail]:
        return list(self._messages.get(address.strip().lower(), []))

    async def wait_for_email(self, address: str, timeout_seconds: float = 15.0) -> ReceivedEmail | None:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            msgs = self.get_messages(address)
            if msgs:
                return msgs[-1]
            await asyncio.sleep(0.25)
        return None

    def start_smtp(self) -> int:
        settings = get_settings()
        if self._controller is not None:
            return int(self._controller.port)
        ctrl = Controller(
            _InboxHandler(self),
            hostname=settings.inbound_smtp_host,
            port=settings.inbound_smtp_port,
        )
        with contextlib.suppress(OSError):
            ctrl.start()
        self._controller = ctrl
        return int(ctrl.port)

    def stop_smtp(self) -> None:
        if self._controller is not None:
            with contextlib.suppress(Exception):
                self._controller.stop()
            self._controller = None


_inbox: InboundInboxService | None = None


def get_inbox_service() -> InboundInboxService:
    global _inbox
    if _inbox is None:
        _inbox = InboundInboxService()
    return _inbox

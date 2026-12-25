#!/usr/bin/env python3
"""AgentMail integration for the gold alert agent.

Reads AGENTMAIL_API_KEY from the environment, creates or reuses an AgentMail
inbox, sends alert emails, and replies to incoming email through a
signature-verified webhook (Svix headers: svix-id, svix-timestamp,
svix-signature).

Environment:
    AGENTMAIL_API_KEY          API key from console.agentmail.to (required)
    AGENTMAIL_RECIPIENT        default recipient for alert emails
    AGENTMAIL_WEBHOOK_SECRET   signing secret for the webhook endpoint
    AGENTMAIL_INBOX_ID         optional existing inbox ID override
    AGENTMAIL_STATE_FILE       optional inbox state path

CLI:
    python3 agentmail_agent.py --setup
    python3 agentmail_agent.py --send --to you@example.com \\
        --subject "Gold Alert Agent test" --text "Hello"
"""

import argparse
import html
import json
import os
import threading
from pathlib import Path

from agentmail import AgentMail
from agentmail.inboxes import CreateInboxRequest
from svix.webhooks import Webhook, WebhookVerificationError

BASE = Path(__file__).resolve().parent
STATE_FILE = Path(
    os.environ.get("AGENTMAIL_STATE_FILE", str(BASE / "agentmail_state.json"))
)
INBOX_CLIENT_ID = "gold-alert-agent-inbox-v1"
MAX_SEEN_EVENTS = 500

_STATE_LOCK = threading.Lock()
_SEEN_LOCK = threading.Lock()
_SEEN_ORDER = []
_SEEN_LOOKUP = set()


class WebhookNotConfigured(RuntimeError):
    """Raised when AGENTMAIL_WEBHOOK_SECRET is not set."""


class InvalidWebhook(ValueError):
    """Raised when a webhook signature or payload is invalid."""


def _api_key():
    return os.environ.get("AGENTMAIL_API_KEY", "").strip()


def _recipient(to=None):
    return str(to or os.environ.get("AGENTMAIL_RECIPIENT", "")).strip()


def email_alerts_enabled():
    """Return True when alert emails have both an API key and a recipient."""
    return bool(_api_key() and _recipient())


def get_client():
    """Create an AgentMail client with the API key from the environment."""
    api_key = _api_key()
    if not api_key:
        raise RuntimeError("AGENTMAIL_API_KEY is not set")
    return AgentMail(api_key=api_key)


def load_state():
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(state, dict):
                return state
        except Exception:
            pass
    return {}


def save_state(state):
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def ensure_inbox(client=None):
    """Return the saved AgentMail inbox, creating one on first use."""
    override = os.environ.get("AGENTMAIL_INBOX_ID", "").strip()
    if override:
        return {"inbox_id": override, "email": ""}

    with _STATE_LOCK:
        state = load_state()
        if state.get("inbox_id"):
            return {
                "inbox_id": state["inbox_id"],
                "email": state.get("email", ""),
            }
        client = client or get_client()
        inbox = client.inboxes.create(
            request=CreateInboxRequest(client_id=INBOX_CLIENT_ID)
        )
        state = {"inbox_id": inbox.inbox_id, "email": inbox.email}
        save_state(state)
        return state


def _html_from_text(text):
    lines = [line for line in str(text).splitlines() if line.strip()]
    if not lines:
        return ""
    return "".join(f"<p>{html.escape(line)}</p>" for line in lines)


def send_email(to, subject, text, html_body=None):
    """Send an email through the agent's inbox and return message IDs."""
    recipient = to if isinstance(to, (list, tuple)) else str(to or "").strip()
    if not recipient or (isinstance(recipient, (list, tuple)) and not recipient):
        raise ValueError("recipient is required")
    client = get_client()
    inbox = ensure_inbox(client)
    response = client.inboxes.messages.send(
        inbox["inbox_id"],
        to=recipient,
        subject=" ".join(str(subject).split()),
        text=text,
        html=html_body or _html_from_text(text),
    )
    return {
        "inbox_id": inbox["inbox_id"],
        "message_id": response.message_id,
        "thread_id": response.thread_id,
    }


def send_alert(title, lines, to=None):
    """Send a gold alert email through the agent's inbox."""
    recipient = _recipient(to)
    if not recipient:
        raise RuntimeError("AGENTMAIL_RECIPIENT is not set")
    body = f"{title}\n" + "\n".join(lines)
    return send_email(recipient, title, body)


def reply_to_message(inbox_id, message_id, text):
    """Reply to a received message in its original thread."""
    client = get_client()
    response = client.inboxes.messages.reply(
        inbox_id=inbox_id,
        message_id=message_id,
        text=text,
        html=_html_from_text(text),
    )
    return {
        "inbox_id": inbox_id,
        "message_id": response.message_id,
        "thread_id": response.thread_id,
    }


def verify_webhook(payload, headers):
    """Verify an AgentMail/Svix webhook and return its JSON event."""
    secret = os.environ.get("AGENTMAIL_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise WebhookNotConfigured("AGENTMAIL_WEBHOOK_SECRET is not set")
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    normalized_headers = {str(k).lower(): str(v) for k, v in headers.items()}
    try:
        Webhook(secret).verify(payload, normalized_headers)
        event = json.loads(payload.decode("utf-8"))
    except (WebhookVerificationError, ValueError, UnicodeDecodeError) as exc:
        raise InvalidWebhook("invalid AgentMail webhook signature or payload") from exc
    if not isinstance(event, dict):
        raise InvalidWebhook("invalid AgentMail webhook payload")
    return event


def _remember_event(event_id):
    if not event_id:
        return True
    with _SEEN_LOCK:
        if event_id in _SEEN_LOOKUP:
            return False
        _SEEN_LOOKUP.add(event_id)
        _SEEN_ORDER.append(event_id)
        if len(_SEEN_ORDER) > MAX_SEEN_EVENTS:
            _SEEN_LOOKUP.discard(_SEEN_ORDER.pop(0))
    return True


def _default_reply():
    return (
        "สวัสดีครับ ฉันคือ Gold Alert Agent\n"
        "ตอบกลับด้วยคำสั่ง: status (สถานะ), plan (แผน), alerts (แจ้งเตือน), help (ช่วยเหลือ)\n"
        "คำเตือน: ข้อมูลเป็นสัญญาณตามกฎ ไม่ใช่การรับประกันกำไร"
    )


def handle_event(event, reply_builder=None):
    """Act on a verified message.received event by replying through the inbox."""
    if event.get("event_type") != "message.received":
        return None
    if not _remember_event(event.get("event_id")):
        return None

    message = event.get("message")
    if not isinstance(message, dict):
        return None
    inbox_id = message.get("inbox_id")
    message_id = message.get("message_id")
    if not inbox_id or not message_id:
        return None
    labels = message.get("labels") or []
    if "sent" in labels:
        return None

    sender = message.get("from_")
    senders = sender if isinstance(sender, list) else [sender] if sender else []
    state = load_state()
    own_addresses = {inbox_id, state.get("inbox_id"), state.get("email")} - {None, ""}
    if any(address in own_addresses for address in senders):
        return None

    body = (
        message.get("extracted_text")
        or message.get("text")
        or message.get("preview")
        or ""
    )
    reply_text = reply_builder(body, message) if reply_builder else None
    reply_text = reply_text or _default_reply()
    return reply_to_message(inbox_id, message_id, reply_text)


def _handle_event_safely(event, reply_builder):
    try:
        handle_event(event, reply_builder)
    except Exception as exc:
        print(f"[agentmail] reply failed: {exc}", flush=True)


def handle_webhook(payload, headers, reply_builder=None, background=True):
    """Verify a webhook, then act on the event in a background thread."""
    event = verify_webhook(payload, headers)
    if background:
        threading.Thread(
            target=_handle_event_safely,
            args=(event, reply_builder),
            daemon=True,
        ).start()
    else:
        handle_event(event, reply_builder)
    return event


def main():
    parser = argparse.ArgumentParser(
        description="AgentMail integration for the gold alert agent."
    )
    parser.add_argument(
        "--setup", action="store_true", help="create/reuse the inbox and verify access"
    )
    parser.add_argument("--send", action="store_true", help="send an email")
    parser.add_argument("--to", help="recipient email for --send")
    parser.add_argument("--subject", default="Gold Alert Agent test")
    parser.add_argument("--text", default="AgentMail integration is working.")
    args = parser.parse_args()

    if args.setup:
        client = get_client()
        inbox = ensure_inbox(client)
        remote = client.inboxes.get(inbox["inbox_id"])
        print(
            json.dumps(
                {"ok": True, "inbox_id": remote.inbox_id, "email": remote.email},
                ensure_ascii=False,
            )
        )
    elif args.send:
        if not args.to:
            parser.error("--to is required with --send")
        result = send_email(args.to, args.subject, args.text)
        print(json.dumps({"ok": True, **result}, ensure_ascii=False))
    else:
        parser.print_help()


if __name__ == "__main__":
    main()

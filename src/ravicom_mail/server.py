"""MCP service for Yandex Mail, with per-user OAuth in remote mode."""
from __future__ import annotations

import hashlib
import html
import os
import re
import time
from threading import RLock
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from email.utils import getaddresses

import httpx
from dotenv import load_dotenv
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import imap_client as mail
from . import smtp_client
from .oauth_server import OAuthStore, YandexOAuthProvider

load_dotenv()

_store: OAuthStore | None = None
_provider: YandexOAuthProvider | None = None
_local_previews: dict[str, dict] = {}
_local_security_previews: dict[str, dict] = {}
_pending_sends: dict[str, dict] = {}
_pending_deletions: dict[str, dict] = {}
_pending_action_lock = RLock()


def _mailbox_credentials() -> tuple[str | None, str | None]:
    """Return this request's connected mailbox, never another user's credentials."""
    token = get_access_token()
    if token is None:
        return os.getenv("YANDEX_EMAIL"), None
    if _store is None or not token.subject:
        raise RuntimeError("Mailbox connection is unavailable; reconnect Yandex Mail")
    row = _store.mailbox(token.subject)
    if not row:
        raise RuntimeError("Yandex Mail is not connected; reconnect your mailbox")
    if row["expires_at"] and row["expires_at"] < time.time() + 120:
        if not row["refresh_token"]:
            raise RuntimeError("Yandex access expired; reconnect your mailbox")
        response = httpx.post("https://oauth.yandex.com/token", data={
            "grant_type": "refresh_token", "refresh_token": row["refresh_token"],
            "client_id": os.environ["YANDEX_CLIENT_ID"],
            "client_secret": os.environ["YANDEX_CLIENT_SECRET"],
        }, timeout=20)
        if response.is_error:
            raise RuntimeError("Yandex access expired; reconnect your mailbox")
        data = response.json()
        _store.save_mailbox(token.subject, row["email"], data["access_token"],
                            data.get("refresh_token", row["refresh_token"]),
                            time.time() + int(data.get("expires_in", 3600)), row["yandex_scopes"])
        row = _store.mailbox(token.subject)
    return row["email"], row["access_token"]


def _connection():
    email, access = _mailbox_credentials()
    return mail.connect(os.getenv("YANDEX_IMAP_HOST", "imap.yandex.ru"),
                        int(os.getenv("YANDEX_IMAP_PORT", "993")), user=email, token=access)


def _require_manage():
    token = get_access_token()
    if token is not None and "mail:manage" not in token.scopes:
        raise PermissionError("This action requires the mail:manage permission. Reconnect and approve it in ChatGPT.")


def _require_yandex_scope(scope: str) -> None:
    token = get_access_token()
    if token is None:
        return
    row = _store.mailbox(token.subject) if _store and token.subject else None
    if not row or scope not in row.get("yandex_scopes", []):
        raise RuntimeError(
            f"This Yandex connection lacks {scope}. Add that permission to the Yandex OAuth app, "
            "then reconnect the mailbox and approve the new access."
        )


def _action_owner() -> str:
    token = get_access_token()
    if token is not None:
        if not token.subject:
            raise RuntimeError("Mailbox connection is unavailable; reconnect Yandex Mail")
        return token.subject
    return "local"


def _new_preview_id() -> str:
    return hashlib.sha256(os.urandom(32)).hexdigest()[:24]


def _prune_action_previews(except_preview_id: str | None = None) -> None:
    with _pending_action_lock:
        for storage in (_pending_sends, _pending_deletions):
            for key in [key for key, value in storage.items()
                        if key != except_preview_id and time.time() - value["created"] > 900]:
                storage.pop(key, None)


def _take_action_preview(storage: dict[str, dict], preview_id: str, owner: str) -> dict:
    _prune_action_previews(preview_id)
    with _pending_action_lock:
        plan = storage.get(preview_id)
        if not plan or plan.get("owner") != owner:
            raise ValueError("Preview missing or belongs to another user; create a new preview")
        if time.time() - plan["created"] > 900:
            storage.pop(preview_id, None)
            raise ValueError("Preview expired; create a new preview")
        return storage.pop(preview_id)


def _run(fn):
    client = _connection()
    try:
        return fn(client)
    finally:
        client.logout()


def list_folders() -> list[dict]:
    """List mailbox folders and IMAP flags."""
    return _run(mail.folders)


def create_folder(folder_name: str) -> dict:
    """Create a new mailbox folder."""
    _require_manage()
    return _run(lambda c: mail.create_folder(c, folder_name))


def mailbox_stats() -> dict:
    """Return mailbox folder, message, and unread counts."""
    def read(client):
        result = []
        for folder in mail.folders(client):
            try:
                typ, data = client.select(folder["name"], readonly=True)
                if typ != "OK":
                    continue
                total = int(data[0]); typ, unseen = client.search(None, "UNSEEN")
                unread = len(unseen[0].split()) if typ == "OK" and unseen and unseen[0] else 0
                result.append({"folder": folder["name"], "total": total, "unread": unread})
            except Exception:
                continue
        return {"folders": result, "total": sum(x["total"] for x in result),
                "unread": sum(x["unread"] for x in result)}
    return _run(read)


def search_mail(folder: str = "INBOX", from_addr: str | None = None, subject: str | None = None,
                since: str | None = None, before: str | None = None,
                unread: bool | None = None, limit: int = 50, to_addr: str | None = None,
                text: str | None = None, starred: bool | None = None) -> list[dict]:
    """Search by folder, sender, recipient, subject, text, dates, read and starred state."""
    return _run(lambda c: mail.search(c, folder, from_addr, subject, since, before, unread, limit,
                                      to_addr, text, starred))


def read_message(folder: str, uid: str) -> dict:
    """Read one message by IMAP UID and folder."""
    return _run(lambda c: mail.read_message(c, folder, uid))


def mark_read(folder: str, uids: list[str]) -> dict:
    """Mark messages as read."""
    _require_manage()
    return _run(lambda c: mail.set_read(c, folder, uids, True))


def mark_unread(folder: str, uids: list[str]) -> dict:
    """Mark messages as unread."""
    _require_manage()
    return _run(lambda c: mail.set_read(c, folder, uids, False))


def move_messages(source_folder: str, destination_folder: str, uids: list[str]) -> dict:
    """Move messages between folders."""
    _require_manage()
    return _run(lambda c: mail.move(c, source_folder, destination_folder, uids))


def archive_messages(folder: str, uids: list[str]) -> dict:
    """Move selected messages to the mailbox's Archive folder."""
    _require_manage()
    return _run(lambda c: mail.move_to_special(c, folder, uids, "archive"))


def trash_messages(folder: str, uids: list[str]) -> dict:
    """Move selected messages to Trash; they can be restored later."""
    _require_manage()
    return _run(lambda c: mail.move_to_special(c, folder, uids, "trash"))


def star_messages(folder: str, uids: list[str]) -> dict:
    """Mark selected messages as starred."""
    _require_manage()
    return _run(lambda c: mail.set_starred(c, folder, uids, True))


def unstar_messages(folder: str, uids: list[str]) -> dict:
    """Remove the starred flag from selected messages."""
    _require_manage()
    return _run(lambda c: mail.set_starred(c, folder, uids, False))


def read_attachment(folder: str, uid: str, part_index: int) -> dict:
    """Read one attachment up to 256 KiB as base64; indices follow read_message.attachments."""
    return _run(lambda c: mail.read_attachment(c, folder, uid, part_index))


def list_drafts(limit: int = 50) -> list[dict]:
    """List saved messages in the mailbox's Drafts folder."""
    return _run(lambda c: mail.search(c, mail.special_folder(c, "drafts"), limit=limit))


def create_draft(to: list[str], subject: str, body: str,
                 cc: list[str] | None = None, bcc: list[str] | None = None) -> dict:
    """Save an unsent message to the mailbox's Drafts folder."""
    _require_manage()
    sender, _ = _mailbox_credentials()
    return _run(lambda c: mail.create_draft(c, sender, to, subject, body, cc, bcc))


def read_draft(uid: str) -> dict:
    """Read an unsent plain-text draft and its content fingerprint."""
    return _run(lambda c: mail.read_draft(c, uid))


def update_draft(uid: str, expected_sha256: str, to: list[str], subject: str, body: str,
                 cc: list[str] | None = None, bcc: list[str] | None = None) -> dict:
    """Replace a draft only if it still matches the previously read fingerprint."""
    _require_manage()
    sender, _ = _mailbox_credentials()
    def update(client):
        snapshot = mail.read_draft(client, uid)
        if snapshot["sha256"] != expected_sha256 or snapshot["sender"].casefold() != sender.casefold():
            raise ValueError("Draft changed or belongs to another sender; read it again")
        return mail.update_draft(client, snapshot, sender, to, subject, body, cc, bcc)
    return _run(update)


def trash_draft(uid: str, expected_sha256: str) -> dict:
    """Move a reviewed draft to Trash only if its content is unchanged."""
    _require_manage()
    def trash(client):
        snapshot = mail.read_draft(client, uid)
        if snapshot["sha256"] != expected_sha256:
            raise ValueError("Draft changed since review; read it again")
        return mail.move_to_special(client, snapshot["folder"], [uid], "trash")
    return _run(trash)


def send_draft_preview(uid: str) -> dict:
    """Preview an exact saved draft before sending it."""
    snapshot = _run(lambda c: mail.read_draft(c, uid))
    sender, _ = _mailbox_credentials()
    if snapshot["sender"].casefold() != sender.casefold():
        raise ValueError("Draft sender does not match the connected mailbox")
    preview = send_email_preview(snapshot["to"], snapshot["subject"], snapshot["body"],
                                 snapshot["cc"], snapshot["bcc"])
    with _pending_action_lock:
        _pending_sends[preview["preview_id"]]["draft"] = snapshot
    return {**preview, "draft_uid": uid, "draft_folder": snapshot["folder"]}


def reply_email_preview(folder: str, uid: str, body: str, reply_all: bool = False) -> dict:
    """Preview a reply with quoted source text and standard threading headers."""
    original = _run(lambda c: mail.read_message(c, folder, uid, peek=True))
    sender, _ = _mailbox_credentials()
    target = original.get("Reply-To") or original.get("From", "")
    recipients = smtp_client._addresses([address for _, address in getaddresses([target])], "To")
    if not recipients:
        raise ValueError("The original message has no valid reply address")
    cc = []
    if reply_all:
        others = [address for _, address in getaddresses(
            [original.get("To", ""), original.get("Cc", "")])]
        cc = [address for address in smtp_client._addresses(others, "Cc")
              if address.casefold() != sender.casefold()
              and address.casefold() not in {item.casefold() for item in recipients}]
    subject = original.get("Subject", "")
    if not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"
    quoted = "\n".join("> " + line for line in original.get("text", "").splitlines())
    full_body = body + ("\n\n" + quoted if quoted else "")
    preview = send_email_preview(recipients, subject, full_body, cc=cc)
    message_id = original.get("Message-ID", "").strip()
    if message_id and not any(c in message_id for c in "\r\n\x00"):
        with _pending_action_lock:
            _pending_sends[preview["preview_id"]]["reply_headers"] = {
                "in_reply_to": message_id, "references": message_id}
    return {**preview, "reply_to_uid": uid, "reply_to_folder": folder}


def forward_email_preview(folder: str, uid: str, to: list[str], body: str = "") -> dict:
    """Preview a forward that attaches the exact original MIME message."""
    snapshot = _run(lambda c: mail.raw_message_snapshot(c, folder, uid))
    original = mail.message_details(snapshot["raw"])
    subject = original.get("Subject", "")
    if not subject.lower().startswith("fwd:"):
        subject = f"Fwd: {subject}"
    forwarded = (f"Original message attached as forwarded.eml\n"
                 f"From: {original.get('From', '')}\nDate: {original.get('Date', '')}\n"
                 f"Subject: {original.get('Subject', '')}")
    preview = send_email_preview(to, subject, body + ("\n\n" if body else "") + forwarded)
    original_size = len(snapshot["raw"])
    snapshot.pop("raw")
    with _pending_action_lock:
        _pending_sends[preview["preview_id"]]["forward"] = snapshot
    return {**preview, "forwarded_uid": uid, "forwarded_folder": folder,
            "original_sha256": snapshot["sha256"],
            "original_size": original_size,
            "original_attachments": original["attachments"],
            "attachments_forwarded": True}


def send_email_preview(to: list[str], subject: str, body: str,
                       cc: list[str] | None = None, bcc: list[str] | None = None) -> dict:
    """Prepare a complete email preview. This does not send anything."""
    sender, _ = _mailbox_credentials()
    # Normalize one address per entry so the preview matches the SMTP recipients.
    to = smtp_client._addresses(to, "To")
    cc = smtp_client._addresses(cc, "Cc")
    bcc = smtp_client._addresses(bcc, "Bcc")
    if not to:
        raise ValueError("At least one To recipient is required")
    if len(to) + len(cc) + len(bcc) > 50:
        raise ValueError("A message can have at most 50 recipients")
    if not isinstance(subject, str) or not subject.strip() or any(c in subject for c in "\r\n\x00"):
        raise ValueError("Subject must be non-empty and cannot contain line breaks")
    if len(subject) > 998:
        raise ValueError("Subject must be 998 characters or fewer")
    if not isinstance(body, str) or not body.strip() or "\x00" in body:
        raise ValueError("Message body must be non-empty")
    if len(body) > 100_000:
        raise ValueError("Message body must be 100,000 characters or fewer")
    preview_id = _new_preview_id()
    plan = {"owner": _action_owner(), "sender": sender, "to": to, "cc": cc,
            "bcc": bcc, "subject": subject, "body": body, "created": time.time()}
    with _pending_action_lock:
        _prune_action_previews()
        _pending_sends[preview_id] = plan
    return {"preview_id": preview_id, "from": sender, "to": plan["to"], "cc": plan["cc"],
            "bcc": plan["bcc"], "subject": subject, "body": body,
            "required_confirmation": f"SEND EMAIL {preview_id}", "expires_in_seconds": 900,
            "sent": False}


def confirm_send_email(preview_id: str, confirmation: str) -> dict:
    """Send the preview only after the user explicitly replies with its exact required_confirmation phrase."""
    if confirmation != f"SEND EMAIL {preview_id}":
        raise ValueError(f"Explicit confirmation required: SEND EMAIL {preview_id}")
    _require_manage()
    owner = _action_owner()
    plan = _take_action_preview(_pending_sends, preview_id, owner)
    _require_yandex_scope("mail:smtp")
    sender, access = _mailbox_credentials()
    if sender != plan["sender"]:
        raise ValueError("The connected mailbox changed; create a new email preview")
    if "draft" in plan:
        _run(lambda c: mail.verify_draft(c, plan["draft"]))
    forwarded_message = None
    if "forward" in plan:
        forwarded_message = _run(lambda c: mail.verify_raw_message(c, plan["forward"]))
    if not access:
        access = mail.access_token()
    reply_headers = plan.get("reply_headers", {})
    if forwarded_message is not None:
        reply_headers["forwarded_message"] = forwarded_message
    result = smtp_client.send_message(sender, access, plan["to"], plan["subject"], plan["body"],
                                      plan["cc"], plan["bcc"], **reply_headers)
    if result["refused_recipients"]:
        return {"sent": False, "partially_sent": bool(result["accepted_recipients"]),
                "accepted_recipients": result["accepted_recipients"],
                "refused_recipients": result["refused_recipients"],
                "message": ("Some recipients were accepted and others refused; do not retry automatically."
                            if result["accepted_recipients"] else "SMTP refused all recipients.")}
    if "draft" in plan:
        try:
            _run(lambda c: mail.remove_draft(c, plan["draft"]))
        except Exception:
            return {"sent": True, "accepted_recipients": result["accepted_recipients"],
                    "draft_removed": False,
                    "message": "Message was sent, but the saved draft may remain. Inspect Drafts; do not resend."}
        return {"sent": True, "accepted_recipients": result["accepted_recipients"],
                "draft_removed": True}
    return {"sent": True, "accepted_recipients": result["accepted_recipients"]}


def permanent_delete_preview(folder: str, uids: list[str]) -> dict:
    """Show and fingerprint exact messages, warn that deletion is irreversible, and ask the user to confirm."""
    if not 1 <= len(uids) <= 100:
        raise ValueError("Select between 1 and 100 message UIDs")
    plan = _run(lambda c: mail.preview_permanent_delete(c, folder, uids))
    preview_id = _new_preview_id()
    stored = {**plan, "owner": _action_owner(), "created": time.time()}
    with _pending_action_lock:
        _prune_action_previews()
        _pending_deletions[preview_id] = stored
    visible_messages = [{key: value for key, value in item.items() if key != "header_sha256"}
                        for item in plan["messages"]]
    return {"preview_id": preview_id, "folder": folder, "count": len(visible_messages),
            "messages": visible_messages,
            "warning": "This permanently deletes the selected messages and cannot be undone.",
            "required_confirmation": f"PERMANENTLY DELETE {preview_id}",
            "expires_in_seconds": 900, "deleted": False}


def confirm_permanent_delete(preview_id: str, confirmation: str) -> dict:
    """Delete only after the user explicitly replies with the preview's exact required_confirmation phrase."""
    if confirmation != f"PERMANENTLY DELETE {preview_id}":
        raise ValueError(f"Explicit confirmation required: PERMANENTLY DELETE {preview_id}")
    _require_manage()
    owner = _action_owner()
    plan = _take_action_preview(_pending_deletions, preview_id, owner)
    result = _run(lambda c: mail.permanently_delete(c, plan))
    return {**result, "permanently_deleted": True}


def cleanup_preview(folder: str = "INBOX", older_than_days: int = 365, limit: int = 500) -> dict:
    """Preview old read messages proposed for Trash. This makes no mailbox changes."""
    if older_than_days < 30:
        raise ValueError("older_than_days must be at least 30")
    if not 1 <= limit <= 500:
        raise ValueError("limit must be between 1 and 500")
    before = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).strftime("%d-%b-%Y")
    messages = _run(lambda c: mail.search(c, folder, before=before, unread=False, limit=limit))
    preview_id = hashlib.sha256(os.urandom(32)).hexdigest()[:24]
    token = get_access_token()
    if token and _store and token.subject:
        _store.save_preview(preview_id, token.subject,
                            {"folder": folder, "uids": [m["uid"] for m in messages]})
    else:
        _local_previews[preview_id] = {"folder": folder, "uids": [m["uid"] for m in messages],
                                       "created": time.time()}
    return {"preview_id": preview_id, "folder": folder, "count": len(messages),
            "messages": messages, "expires_in_seconds": 900}


def execute_cleanup(preview_id: str, confirmation: str) -> dict:
    """Move a user's unexpired cleanup preview to Trash after exact confirmation."""
    if confirmation != "MOVE TO TRASH":
        raise ValueError("Explicit confirmation required: MOVE TO TRASH")
    _require_manage()
    token = get_access_token()
    if token and _store and token.subject:
        plan = _store.take_preview(preview_id, token.subject)
    else:
        plan = _local_previews.pop(preview_id, None)
        if plan and time.time() - plan["created"] > 900:
            plan = None
    if not plan:
        raise ValueError("Preview missing, expired, or belongs to another user")
    return _run(lambda c: mail.move(c, plan["folder"], "Trash", plan["uids"])) if plan["uids"] else {"moved": 0, "to": "Trash"}


_DANGEROUS_EXTENSIONS = {".ade", ".adp", ".app", ".bat", ".cmd", ".com", ".cpl", ".docm", ".exe", ".hta", ".iso", ".jar", ".js", ".jse", ".lnk", ".msi", ".ps1", ".scr", ".sh", ".sys", ".vbe", ".vbs", ".wsf", ".xlsm", ".xlam"}
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)


def _security_reasons(message: dict) -> list[str]:
    reasons = []
    subject = str(message.get("subject", ""))
    text = str(message.get("text", ""))
    haystack = f"{subject}\n{text}"
    for attachment in message.get("attachments", []):
        name = str(attachment.get("filename", "")).lower()
        if any(name.endswith(ext) for ext in _DANGEROUS_EXTENSIONS):
            reasons.append(f"опасное расширение вложения: {attachment.get('filename')}")
    urls = _URL_RE.findall(haystack)
    if any("xn--" in url.lower() for url in urls):
        reasons.append("ссылка на IDN/punycode-домен")
    if any(url.lower().startswith("http://") for url in urls):
        reasons.append("незашифрованная HTTP-ссылка")
    if re.search(r"(срочно|немедленно|подтвердите|verification|verify|password|парол|код)", haystack, re.I):
        reasons.append("требование срочного подтверждения или учётных данных")
    return reasons


def security_scan_preview(limit: int = 200) -> dict:
    """Inspect visible headers, text and attachment metadata without changing mail.

    This is a triage preview, not an antivirus or public-reputation verdict.
    """
    if not 1 <= limit <= 500:
        raise ValueError("limit must be between 1 and 500")
    folders = _run(mail.folders)
    excluded = {"Spam", "Trash", "Deleted", "Удаленные", "Спам"}
    candidates = []
    scanned = 0
    def scan(client):
        nonlocal scanned
        for folder in folders:
            name = folder["name"]
            if name in excluded or len(candidates) >= limit:
                continue
            messages = mail.search(client, name, limit=min(200, limit))
            for summary in messages:
                if len(candidates) >= limit:
                    break
                full = mail.read_message(client, name, summary["uid"], peek=True)
                scanned += 1
                reasons = _security_reasons(full)
                if reasons:
                    candidates.append({**summary, "reasons": reasons, "message_id": full.get("Message-ID"), "attachments": full.get("attachments", [])})
        return candidates
    _run(scan)
    preview_id = hashlib.sha256(os.urandom(32)).hexdigest()[:24]
    token = get_access_token()
    plan = {"candidates": candidates, "created": time.time()}
    if token and _store and token.subject:
        _store.save_preview(preview_id, token.subject, plan)
    else:
        _local_security_previews[preview_id] = plan
    return {"preview_id": preview_id, "scanned": scanned, "matches": len(candidates), "messages": candidates,
            "verdict": "heuristic_triage_only", "public_spam_bases_checked": False,
            "limitations": ["IMAP access does not prove malware status", "public reputation databases and sandboxing are not configured", "review matches before moving"],
            "expires_in_seconds": 900}


def execute_security_move(preview_id: str, confirmation: str) -> dict:
    """Move an unexpired security preview to Spam after exact confirmation."""
    if confirmation != "MOVE SECURITY MATCHES TO SPAM":
        raise ValueError("Explicit confirmation required: MOVE SECURITY MATCHES TO SPAM")
    _require_manage()
    token = get_access_token()
    if token and _store and token.subject:
        plan = _store.take_preview(preview_id, token.subject)
    else:
        plan = _local_security_previews.pop(preview_id, None)
        if plan and time.time() - plan["created"] > 900:
            plan = None
    if not plan:
        raise ValueError("Security preview missing, expired, or belongs to another user")
    moved = 0
    for item in plan["candidates"]:
        _run(lambda c, item=item: mail.move(c, item["folder"], "Spam", [item["uid"]]))
        moved += 1
    return {"moved": moved, "to": "Spam"}


def _new_mcp(remote: bool = False) -> FastMCP:
    global _store, _provider
    kwargs = {}
    if remote:
        base = os.environ["PUBLIC_BASE_URL"].rstrip("/")
        _store = OAuthStore(os.environ.get("DATABASE_URL", "sqlite:////data/ravicom-mail.sqlite3"),
                            os.environ["TOKEN_ENCRYPTION_KEY"])
        _provider = YandexOAuthProvider(_store, base, os.environ["YANDEX_CLIENT_ID"],
                                        os.environ["YANDEX_CLIENT_SECRET"])
        kwargs = {
            "auth_server_provider": _provider,
            # ChatGPT sends the hosted service origin as the OAuth resource.
            # Keep this value aligned with the token claim so authentication
            # succeeds during tools/list discovery as well as tool calls.
            "auth": AuthSettings(issuer_url=base, resource_server_url=base,
                                 required_scopes=["mail:read", "mail:manage"], validate_token_resource=True,
                                 client_registration_options=ClientRegistrationOptions(
                                     enabled=True, valid_scopes=["mail:read", "mail:manage"],
                                     default_scopes=["mail:read", "mail:manage"])),
            "transport_security": TransportSecuritySettings(
                allowed_hosts=["mail.ravicom.ru", "mail.ravicom.ru:443", "localhost", "127.0.0.1"],
                allowed_origins=["https://mail.ravicom.ru"],
            ),
        }
    server = FastMCP("MailPilot for Yandex Mail", **kwargs)
    for tool in (list_folders, create_folder, mailbox_stats, search_mail, read_message, read_attachment,
                 list_drafts, create_draft, read_draft, update_draft, trash_draft, send_draft_preview,
                 reply_email_preview, forward_email_preview,
                 mark_read, mark_unread, move_messages, archive_messages, trash_messages,
                 star_messages, unstar_messages, send_email_preview, confirm_send_email,
                 permanent_delete_preview, confirm_permanent_delete, cleanup_preview, execute_cleanup,
                 security_scan_preview, execute_security_move):
        server.add_tool(tool)
    return server


def create_http_app():
    """Create public OAuth-protected Streamable HTTP app."""
    global _store, _provider
    required = ("YANDEX_CLIENT_ID", "YANDEX_CLIENT_SECRET", "TOKEN_ENCRYPTION_KEY", "PRIVACY_CONTACT_EMAIL")
    missing = [key for key in required if not os.getenv(key)]
    if missing:
        raise RuntimeError("Public OAuth configuration missing: " + ", ".join(missing))
    base = os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL", "")
    if not base.startswith("https://"):
        raise RuntimeError("PUBLIC_BASE_URL must be the public HTTPS service URL")
    os.environ["PUBLIC_BASE_URL"] = base.rstrip("/")
    app_mcp = _new_mcp(remote=True)
    @app_mcp.custom_route("/health", methods=["GET"], include_in_schema=False)
    async def health(_: Request):
        return JSONResponse({"status": "ok", "service": "MailPilot for Yandex Mail"})

    @app_mcp.custom_route("/oauth/yandex/callback", methods=["GET", "POST"], include_in_schema=False)
    async def yandex_callback(request: Request):
        global _provider
        if request.method == "POST":
            form = await request.form(); state = str(form.get("state", "")); email = str(form.get("email", ""))
            try:
                redirect, code, client_state = await _provider.finish_yandex(state, email)
            except (ValueError, AttributeError):
                return HTMLResponse("<h1>Connection expired</h1><p>Close this page and connect again from ChatGPT.</p>", status_code=400)
            query = {"code": code}
            if client_state:
                query["state"] = client_state
            return RedirectResponse(redirect + "?" + urlencode(query), status_code=303)
        code, state = request.query_params.get("code"), request.query_params.get("state", "")
        if request.query_params.get("error"):
            return HTMLResponse("<h1>Yandex access was not granted</h1><p>Close this page and try again when ready.</p>", status_code=400)
        if not code or not _provider:
            return HTMLResponse("<h1>Invalid Yandex callback</h1>", status_code=400)
        try:
            await _provider.complete_yandex(state, code)
        except (ValueError, httpx.HTTPError):
            return HTMLResponse("<h1>Could not connect Yandex Mail</h1><p>Close this page and connect again from ChatGPT.</p>", status_code=400)
        safe_state = html.escape(state, quote=True)
        return HTMLResponse(f"""<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connect Yandex Mail</title><main style="font:16px system-ui;max-width:440px;margin:12vh auto;padding:24px">
<h1>Connect Yandex Mail</h1><p>Enter the mailbox address you authorized. This address is used for IMAP and SMTP mail access.</p>
<form method="post"><input type="hidden" name="state" value="{safe_state}">
<label>Yandex mailbox<input name="email" type="email" autocomplete="email" required style="display:block;width:100%;padding:12px;margin:8px 0 16px"></label>
<button style="padding:12px 18px">Continue to ChatGPT</button></form></main>""")

    @app_mcp.custom_route("/", methods=["GET"], include_in_schema=False)
    async def root(_: Request):
        return JSONResponse({"service": "MailPilot for Yandex Mail", "mcp": "/mcp", "health": "/health"})

    @app_mcp.custom_route("/privacy", methods=["GET"], include_in_schema=False)
    async def privacy(_: Request):
        contact = html.escape(os.getenv("PRIVACY_CONTACT_EMAIL", ""))
        if not contact:
            return HTMLResponse("Privacy contact is not configured.", status_code=503)
        return HTMLResponse(f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>MailPilot Privacy Policy</title>
<main style="font:16px/1.6 system-ui;max-width:760px;margin:48px auto;padding:0 20px">
<h1>MailPilot Privacy Policy</h1><p>Effective date: 25 November 2026</p>
<p>MailPilot is a third-party MCP service that lets a user connect their own Yandex Mail account to ChatGPT. The service processes mailbox requests only to provide the tools selected by the user.</p>
<h2>Information processed</h2><p>When you connect, the service receives Yandex OAuth access and refresh tokens, the mailbox address you enter, and OAuth connection metadata. When you use a tool, the service temporarily processes the messages and mailbox information needed to answer that request. Message bodies are not written to the service database. A cleanup preview stores folder names and message UIDs until used or the connection is revoked; the preview can only be executed for 15 minutes.</p>
<h2>How information is used and shared</h2><p>OAuth tokens are encrypted in the service database and used only to access the connected mailbox through Yandex IMAP and SMTP. Mailbox content returned by a tool is sent to ChatGPT to fulfill your request and is subject to the data handling terms and settings of your ChatGPT account. MailPilot sends a message only after you review and explicitly confirm its exact preview. It permanently deletes messages only after you review and confirm the exact selected list.</p>
<h2>Retention and deletion</h2><p>Mailbox tokens and address are retained while the connection is active. Pending send and permanent-delete previews contain message details in service process memory only, are scoped to the account that created them, and expire after 15 minutes or when used; they are not written to the database. Cleanup previews store folder names and message UIDs in the service database until used, expired, or the connection is revoked. Disconnect or revoke RAVICOM Mail in ChatGPT to delete the connection's tokens, address, and database previews. Operational security logs may contain request metadata, but should not include message bodies or OAuth secrets.</p>
<h2>Your choices and contact</h2><p>You can decline authorization or disconnect at any time. For privacy questions or deletion requests, contact <a href="mailto:{contact}">{contact}</a>.</p>
<h2>Security and changes</h2><p>The service uses HTTPS in hosted deployments and encrypts stored Yandex tokens. This policy may be updated as the service changes; the effective date above will be revised when material changes are made.</p>
</main></html>""")

    @app_mcp.custom_route("/terms", methods=["GET"], include_in_schema=False)
    async def terms(_: Request):
        return HTMLResponse("""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>MailPilot Terms</title>
<main style="font:16px/1.6 system-ui;max-width:760px;margin:48px auto;padding:0 20px">
<h1>MailPilot Terms of Service</h1><p>Effective date: 25 November 2026</p>
<p>MailPilot is an optional third-party tool that connects your own Yandex Mail account to ChatGPT through an authenticated MCP service.</p>
<h2>Acceptable use</h2><p>You may use the service only with a mailbox you control or are authorized to manage. You are responsible for reviewing tool requests and confirming mailbox changes.</p>
<h2>Service limits</h2><p>The service is provided as an evolving product and may be unavailable during maintenance. Mail sending and permanent deletion are available only with explicit confirmation of the exact preview. Cleanup actions move messages to Trash only after a separate explicit confirmation.</p>
<h2>Third-party services</h2><p>Yandex Mail and ChatGPT are separate services with their own terms, privacy policies, and availability. You must follow their rules when using RAVICOM Mail.</p>
<h2>Changes and contact</h2><p>We may update these terms as the service changes. Material changes will be reflected in the effective date. For support, use the support page or the privacy contact shown there.</p>
</main></html>""")

    @app_mcp.custom_route("/support", methods=["GET"], include_in_schema=False)
    async def support(_: Request):
        contact = html.escape(os.getenv("PRIVACY_CONTACT_EMAIL", ""))
        return HTMLResponse(f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>MailPilot Support</title>
<main style="font:16px/1.6 system-ui;max-width:760px;margin:48px auto;padding:0 20px">
<h1>MailPilot Support</h1><p>MailPilot connects your Yandex Mail account to ChatGPT through MCP.</p>
<h2>Common fixes</h2><ul><li>Keep the hosted service reachable at its HTTPS address.</li><li>Reconnect Yandex Mail if access has expired or the mailbox was disconnected.</li><li>Start with read-only tools such as folder listing and mailbox statistics.</li></ul>
<h2>Contact</h2><p>For connection, privacy, or deletion requests, email <a href="mailto:{contact}">{contact}</a>.</p>
</main></html>""")

    @app_mcp.custom_route("/.well-known/openai-apps-challenge", methods=["GET"], include_in_schema=False)
    async def openai_challenge(_: Request):
        token = os.getenv("OPENAI_APPS_CHALLENGE", "")
        if not token:
            return JSONResponse({"error": "challenge not configured"}, status_code=404)
        return HTMLResponse(token, media_type="text/plain")

    return app_mcp.streamable_http_app()


def main():
    transport = os.getenv("MCP_TRANSPORT", "stdio").strip().lower()
    if transport == "streamable-http":
        import uvicorn
        uvicorn.run(create_http_app(), host=os.getenv("MCP_HOST", "0.0.0.0"),
                    port=int(os.getenv("PORT", os.getenv("MCP_PORT", "8000"))),
                    # OAuth codes arrive in the callback query string. Avoid writing them to access logs.
                    access_log=False)
    else:
        server = _new_mcp(remote=False)
        server.run(transport="stdio")


if __name__ == "__main__":
    main()

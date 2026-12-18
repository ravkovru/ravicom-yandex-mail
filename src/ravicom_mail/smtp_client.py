"""Send Yandex Mail through SMTP over TLS using OAuth XOAUTH2."""
from __future__ import annotations

import smtplib
import re
import email
from email.message import EmailMessage
from email.utils import parseaddr


class SMTPMailError(RuntimeError):
    pass


def _addresses(values: list[str] | None, field: str) -> list[str]:
    result: list[str] = []
    for value in values or []:
        if not isinstance(value, str) or any(char in value for char in "\r\n\x00"):
            raise ValueError(f"Invalid address in {field}")
        _, address = parseaddr(value)
        if not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+", address):
            raise ValueError(f"Invalid address in {field}: {value}")
        result.append(address)
    return result


def send_message(user: str, token: str, to: list[str], subject: str, body: str,
                 cc: list[str] | None = None, bcc: list[str] | None = None,
                 host: str = "smtp.yandex.com", port: int = 465,
                 in_reply_to: str | None = None, references: str | None = None,
                 forwarded_message: bytes | None = None) -> dict:
    """Send one plain-text message and return SMTP's accepted/refused recipients."""
    to_addresses = _addresses(to, "To")
    cc_addresses = _addresses(cc, "Cc")
    bcc_addresses = _addresses(bcc, "Bcc")
    if not to_addresses:
        raise ValueError("At least one To recipient is required")
    if not isinstance(subject, str) or not subject.strip() or any(c in subject for c in "\r\n\x00"):
        raise ValueError("Subject must be non-empty and cannot contain line breaks")
    if not isinstance(body, str) or not body.strip() or "\x00" in body:
        raise ValueError("Message body must be non-empty")

    message = EmailMessage()
    message["From"] = user
    message["To"] = ", ".join(to_addresses)
    if cc_addresses:
        message["Cc"] = ", ".join(cc_addresses)
    message["Subject"] = subject
    for field, value in (("In-Reply-To", in_reply_to), ("References", references)):
        if value is not None:
            if not isinstance(value, str) or any(c in value for c in "\r\n\x00") or len(value) > 998:
                raise ValueError(f"Invalid {field} header")
            message[field] = value
    message.set_content(body)
    if forwarded_message is not None:
        if not isinstance(forwarded_message, bytes) or len(forwarded_message) > 10_000_000:
            raise ValueError("Forwarded original must be at most 10 MB")
        message.add_attachment(email.message_from_bytes(forwarded_message),
                               subtype="rfc822", filename="forwarded.eml")
    all_recipients = to_addresses + cc_addresses + bcc_addresses

    try:
        with smtplib.SMTP_SSL(host, port, timeout=30) as smtp:
            smtp.auth("XOAUTH2", lambda _challenge=None: f"user={user}\x01auth=Bearer {token}\x01\x01")
            refused = smtp.send_message(message, from_addr=user, to_addrs=all_recipients)
    except smtplib.SMTPAuthenticationError as exc:
        raise SMTPMailError("Yandex rejected SMTP OAuth authorization. Grant mail:smtp and reconnect the mailbox.") from exc
    except (smtplib.SMTPException, OSError, TimeoutError) as exc:
        raise SMTPMailError(f"Yandex SMTP could not confirm the message was sent ({type(exc).__name__})") from exc

    accepted = [recipient for recipient in all_recipients if recipient not in refused]
    return {"accepted_recipients": accepted, "refused_recipients": sorted(refused)}

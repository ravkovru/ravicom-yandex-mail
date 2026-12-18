import base64
from email.message import EmailMessage

import pytest

from ravicom_mail import imap_client as mail
from ravicom_mail import server
from ravicom_mail import smtp_client


class IMAP:
    def __init__(self):
        self.calls = []
        self.raw = b""

    def list(self):
        return "OK", [
            rb'(\Archive) "/" "Archive"',
            rb'(\Trash) "/" "Deleted Items"',
            rb'(\Drafts) "/" "Drafts"',
        ]

    def select(self, folder, readonly=False):
        self.calls.append(("select", folder, readonly))
        return "OK", [b"1"]

    def capability(self):
        return "OK", [b"IMAP4rev1 UIDPLUS"]

    def response(self, name):
        assert name == "UIDVALIDITY"
        return "UIDVALIDITY", [b"17"]

    def uid(self, command, *args):
        self.calls.append((command, *args))
        if command == "fetch":
            return "OK", [(b"1 (UID 7)", self.raw)]
        if command == "search":
            return "OK", [b""]
        return "OK", [b"ok"]

    def append(self, folder, flags, date, data):
        self.calls.append(("append", folder, flags, date, data))
        return "OK", [b"saved"]


def test_archive_and_trash_use_special_use_folders():
    client = IMAP()
    assert mail.move_to_special(client, "INBOX", ["7"], "archive")["to"] == "Archive"
    assert mail.move_to_special(client, "INBOX", ["8"], "trash")["to"] == "Deleted Items"
    assert ("expunge", "7") in client.calls
    assert ("expunge", "8") in client.calls


def test_missing_archive_fails_before_copy():
    client = IMAP()
    client.list = lambda: ("OK", [rb'(\Trash) "/" "Trash"'])
    with pytest.raises(mail.MailError, match="No archive folder"):
        mail.move_to_special(client, "INBOX", ["7"], "archive")
    assert not any(call[0] == "copy" for call in client.calls)


def test_star_and_unstar_are_scoped_to_uid():
    client = IMAP()
    assert mail.set_starred(client, "INBOX", ["7"], True)["starred"]
    assert ("store", "7", "+FLAGS.SILENT", r"\Flagged") in client.calls
    mail.set_starred(client, "INBOX", ["7"], False)
    assert ("store", "7", "-FLAGS.SILENT", r"\Flagged") in client.calls


def test_attachment_content_is_bounded_and_does_not_mark_read():
    message = EmailMessage()
    message["Subject"] = "Example"
    message.set_content("Body")
    message.add_attachment(b"payload", maintype="application", subtype="octet-stream", filename="report.bin")
    client = IMAP()
    client.raw = message.as_bytes()
    result = mail.read_attachment(client, "INBOX", "7", 0)
    assert base64.b64decode(result["base64_content"]) == b"payload"
    assert ("fetch", "7", "(BODY.PEEK[])") in client.calls
    assert ("select", "INBOX", True) in client.calls
    with pytest.raises(mail.MailError, match="exceeds"):
        mail.read_attachment(client, "INBOX", "7", 0, max_bytes=3)


def test_organization_tools_require_manage_scope(monkeypatch):
    monkeypatch.setattr(server, "get_access_token", lambda: type("Token", (), {
        "subject": "user", "scopes": ["mail:read"]})())
    for action in (
        lambda: server.archive_messages("INBOX", ["7"]),
        lambda: server.trash_messages("INBOX", ["7"]),
        lambda: server.star_messages("INBOX", ["7"]),
        lambda: server.unstar_messages("INBOX", ["7"]),
        lambda: server.create_draft(["to@example.com"], "Subject", "Body"),
        lambda: server.trash_draft("7", "hash"),
    ):
        with pytest.raises(PermissionError, match="mail:manage"):
            action()


def test_search_supports_recipient_text_and_starred_without_command_injection():
    client = IMAP()
    client.uid = lambda command, *args: client.calls.append((command, *args)) or ("OK", [b""])
    assert mail.search(client, to_addr='a"b@example.com', text="invoice", starred=True) == []
    assert ("search", None, "TO", r'"a\"b@example.com"', "TEXT", '"invoice"', "FLAGGED") in client.calls
    with pytest.raises(mail.MailError, match="without line breaks"):
        mail.search(client, text="hello\r\nUID SEARCH ALL")



def test_create_draft_saves_unsent_message_with_bcc():
    client = IMAP()
    result = mail.create_draft(client, "me@yandex.ru", ["to@example.com"], "Hello", "Body",
                               bcc=["hidden@example.com"])
    assert result["folder"] == "Drafts"
    append = next(call for call in client.calls if call[0] == "append")
    assert append[1:4] == ("Drafts", r"(\Draft)", None)
    assert b"hidden@example.com" in append[4]
    assert not any(call[0] == "expunge" for call in client.calls)


def test_read_draft_checks_exact_content_and_uidvalidity():
    client = IMAP()
    message = EmailMessage()
    message["From"] = "me@yandex.ru"
    message["To"] = "to@example.com"
    message["Bcc"] = "hidden@example.com"
    message["Subject"] = "Hello"
    message.set_content("Body")
    client.raw = message.as_bytes()
    snapshot = mail.read_draft(client, "7")
    assert snapshot["body"] == "Body\n"
    assert snapshot["bcc"] == ["hidden@example.com"]
    assert snapshot["uidvalidity"] == "17"
    assert mail.verify_draft(client, snapshot)["sha256"] == snapshot["sha256"]
    message.set_content("Changed")
    client.raw = message.as_bytes()
    with pytest.raises(mail.MailError, match="changed since preview"):
        mail.verify_draft(client, snapshot)


def test_update_draft_appends_replacement_then_removes_verified_old_version():
    client = IMAP()
    message = EmailMessage()
    message["From"] = "me@yandex.ru"
    message["To"] = "to@example.com"
    message["Subject"] = "Hello"
    message.set_content("Original")
    client.raw = message.as_bytes()
    snapshot = mail.read_draft(client, "7")
    result = mail.update_draft(client, snapshot, "me@yandex.ru",
                               ["to@example.com"], "Updated", "Replacement")
    assert result["updated"] is True
    actions = [call[0] for call in client.calls]
    assert actions.index("append") < actions.index("store") < actions.index("expunge")


def test_update_draft_rejects_stale_content_before_append():
    client = IMAP()
    message = EmailMessage()
    message["From"] = "me@yandex.ru"
    message["To"] = "to@example.com"
    message["Subject"] = "Hello"
    message.set_content("Original")
    client.raw = message.as_bytes()
    snapshot = mail.read_draft(client, "7")
    message.set_content("Changed")
    client.raw = message.as_bytes()
    with pytest.raises(mail.MailError, match="changed since preview"):
        mail.update_draft(client, snapshot, "me@yandex.ru",
                          ["to@example.com"], "Updated", "Replacement")
    assert not any(call[0] == "append" for call in client.calls)


def test_send_draft_requires_current_snapshot_before_smtp(monkeypatch):
    server._pending_sends.clear()
    snapshot = {"uid": "7", "folder": "Drafts", "uidvalidity": "17", "sha256": "abc",
                "sender": "me@yandex.ru", "to": ["to@example.com"], "cc": [], "bcc": [],
                "subject": "Hello", "body": "Body"}
    monkeypatch.setattr(server, "_mailbox_credentials", lambda: ("me@yandex.ru", "token"))
    monkeypatch.setattr(server, "_run", lambda fn: fn(object()))
    monkeypatch.setattr(server.mail, "read_draft", lambda *_args: snapshot)
    calls = []
    monkeypatch.setattr(server.smtp_client, "send_message", lambda *args: calls.append(args))
    preview = server.send_draft_preview("7")
    monkeypatch.setattr(server.mail, "verify_draft",
                        lambda *_args: (_ for _ in ()).throw(mail.MailError("Draft changed since preview")))
    with pytest.raises(mail.MailError, match="changed since preview"):
        server.confirm_send_email(preview["preview_id"], preview["required_confirmation"])
    assert calls == []


def test_sent_draft_cleanup_failure_reports_send_without_retry(monkeypatch):
    server._pending_sends.clear()
    snapshot = {"uid": "7", "folder": "Drafts", "uidvalidity": "17", "sha256": "abc",
                "sender": "me@yandex.ru", "to": ["to@example.com"], "cc": [], "bcc": [],
                "subject": "Hello", "body": "Body"}
    monkeypatch.setattr(server, "_mailbox_credentials", lambda: ("me@yandex.ru", "token"))
    monkeypatch.setattr(server, "_run", lambda fn: fn(object()))
    monkeypatch.setattr(server.mail, "read_draft", lambda *_args: snapshot)
    monkeypatch.setattr(server.mail, "verify_draft", lambda *_args: snapshot)
    monkeypatch.setattr(server.mail, "remove_draft",
                        lambda *_args: (_ for _ in ()).throw(mail.MailError("cleanup failed")))
    sent = []
    monkeypatch.setattr(server.smtp_client, "send_message",
                        lambda *args: sent.append(args) or {"accepted_recipients": ["to@example.com"],
                                                              "refused_recipients": []})
    preview = server.send_draft_preview("7")
    result = server.confirm_send_email(preview["preview_id"], preview["required_confirmation"])
    assert result["sent"] is True and result["draft_removed"] is False
    assert len(sent) == 1


def test_trash_draft_rejects_stale_fingerprint(monkeypatch):
    monkeypatch.setattr(server, "_run", lambda fn: fn(object()))
    monkeypatch.setattr(server.mail, "read_draft",
                        lambda *_args: {"uid": "7", "folder": "Drafts", "sha256": "current"})
    moves = []
    monkeypatch.setattr(server.mail, "move_to_special",
                        lambda *args: moves.append(args))
    with pytest.raises(ValueError, match="changed since review"):
        server.trash_draft("7", "old")
    assert moves == []


def test_reply_all_preview_preserves_thread_and_excludes_own_address(monkeypatch):
    server._pending_sends.clear()
    monkeypatch.setattr(server, "_mailbox_credentials", lambda: ("me@yandex.ru", "token"))
    monkeypatch.setattr(server, "_run", lambda fn: fn(object()))
    monkeypatch.setattr(server.mail, "read_message", lambda *_args, **_kwargs: {
        "From": "sender@example.com", "To": "me@yandex.ru, other@example.com",
        "Cc": "copy@example.com", "Subject": "Question", "Message-ID": "<id@example.com>",
        "text": "Original line"})
    captured = []
    monkeypatch.setattr(server.smtp_client, "send_message",
                        lambda *args, **kwargs: captured.append((args, kwargs)) or {
                            "accepted_recipients": ["sender@example.com", "other@example.com",
                                                    "copy@example.com"], "refused_recipients": []})
    preview = server.reply_email_preview("INBOX", "7", "Answer", reply_all=True)
    assert preview["to"] == ["sender@example.com"]
    assert preview["cc"] == ["other@example.com", "copy@example.com"]
    assert "> Original line" in preview["body"]
    result = server.confirm_send_email(preview["preview_id"], preview["required_confirmation"])
    assert result["sent"] is True
    assert captured[0][1] == {"in_reply_to": "<id@example.com>",
                               "references": "<id@example.com>"}


def test_forward_preserves_original_with_attachments_and_rechecks_before_smtp(monkeypatch):
    server._pending_sends.clear()
    message = EmailMessage()
    message["From"] = "sender@example.com"
    message["Subject"] = "Report"
    message.set_content("See attached")
    message.add_attachment(b"report", maintype="application", subtype="pdf", filename="report.pdf")
    client = IMAP()
    client.raw = message.as_bytes()
    monkeypatch.setattr(server, "_mailbox_credentials", lambda: ("me@yandex.ru", "token"))
    monkeypatch.setattr(server, "_run", lambda fn: fn(client))
    sent = []
    monkeypatch.setattr(server.smtp_client, "send_message",
                        lambda *args, **kwargs: sent.append((args, kwargs)) or {
                            "accepted_recipients": ["to@example.com"], "refused_recipients": []})
    preview = server.forward_email_preview("INBOX", "7", ["to@example.com"])
    assert preview["attachments_forwarded"] is True
    assert preview["original_attachments"][0]["filename"] == "report.pdf"
    assert server.confirm_send_email(preview["preview_id"], preview["required_confirmation"])["sent"]
    assert sent[0][1]["forwarded_message"] == client.raw
    assert ("fetch", "7", "(BODY.PEEK[])") in client.calls


def test_forward_changed_original_is_not_sent(monkeypatch):
    server._pending_sends.clear()
    client = IMAP()
    client.raw = b"From: sender@example.com\r\nSubject: Report\r\n\r\nFirst"
    monkeypatch.setattr(server, "_mailbox_credentials", lambda: ("me@yandex.ru", "token"))
    monkeypatch.setattr(server, "_run", lambda fn: fn(client))
    sent = []
    monkeypatch.setattr(server.smtp_client, "send_message", lambda *args, **kwargs: sent.append(args))
    preview = server.forward_email_preview("INBOX", "7", ["to@example.com"])
    client.raw = b"From: sender@example.com\r\nSubject: Report\r\n\r\nChanged"
    with pytest.raises(mail.MailError, match="changed since forwarding preview"):
        server.confirm_send_email(preview["preview_id"], preview["required_confirmation"])
    assert sent == []


def test_smtp_forward_attaches_original_as_rfc822(monkeypatch):
    observed = {}
    class SMTP:
        def __init__(self, *_args, **_kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def auth(self, *_args): pass
        def send_message(self, message, **_kwargs):
            observed["message"] = message
            return {}
    monkeypatch.setattr(smtp_client.smtplib, "SMTP_SSL", SMTP)
    original = b"From: sender@example.com\r\nSubject: Source\r\n\r\nBody"
    result = smtp_client.send_message("me@yandex.ru", "token", ["to@example.com"],
                                      "Fwd: Source", "Original attached",
                                      forwarded_message=original)
    assert result["accepted_recipients"] == ["to@example.com"]
    attachment = list(observed["message"].iter_attachments())[0]
    assert attachment.get_content_type() == "message/rfc822"
    assert attachment.get_filename() == "forwarded.eml"
    assert "Source" in str(attachment.get_payload()[0])

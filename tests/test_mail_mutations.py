import pytest
import sqlite3
import smtplib
from cryptography.fernet import Fernet

from ravicom_mail import server, imap_client, smtp_client
from ravicom_mail.oauth_server import MAIL_SCOPE, OAuthStore
from ravicom_mail import oauth


def test_send_preview_does_not_send_until_exact_confirmation(monkeypatch):
    server._pending_sends.clear()
    monkeypatch.setattr(server, "_mailbox_credentials", lambda: ("me@yandex.ru", "token"))
    calls = []
    monkeypatch.setattr(server.smtp_client, "send_message", lambda *args: calls.append(args) or {
        "accepted_recipients": ["to@example.com"], "refused_recipients": []})
    preview = server.send_email_preview(["to@example.com"], "Hello", "Text")
    assert preview["sent"] is False
    assert preview["required_confirmation"] == f"SEND EMAIL {preview['preview_id']}"
    assert calls == []
    with pytest.raises(ValueError, match="Explicit confirmation"):
        server.confirm_send_email(preview["preview_id"], "yes")
    assert calls == []
    result = server.confirm_send_email(preview["preview_id"], preview["required_confirmation"])
    assert result == {"sent": True, "accepted_recipients": ["to@example.com"]}
    assert calls[0][0:5] == ("me@yandex.ru", "token", ["to@example.com"], "Hello", "Text")
    with pytest.raises(ValueError, match="Preview missing"):
        server.confirm_send_email(preview["preview_id"], preview["required_confirmation"])


def test_send_preview_is_scoped_to_authenticated_account(monkeypatch):
    server._pending_sends.clear()
    monkeypatch.setattr(server, "_mailbox_credentials", lambda: ("me@yandex.ru", "token"))
    monkeypatch.setattr(server, "get_access_token", lambda: type("Token", (), {"subject": "owner-a", "scopes": ["mail:manage"]})())
    monkeypatch.setattr(server, "_require_yandex_scope", lambda _scope: None)
    preview = server.send_email_preview(["to@example.com"], "Hello", "Text")
    monkeypatch.setattr(server, "get_access_token", lambda: type("Token", (), {"subject": "owner-b", "scopes": ["mail:manage"]})())
    with pytest.raises(ValueError, match="belongs to another user"):
        server.confirm_send_email(preview["preview_id"], preview["required_confirmation"])


def test_write_tools_require_manage_scope_in_hosted_mode(monkeypatch):
    server._pending_sends.clear()
    monkeypatch.setattr(server, "_mailbox_credentials", lambda: ("me@yandex.ru", "token"))
    monkeypatch.setattr(server, "get_access_token", lambda: type("Token", (), {"subject": "owner-a", "scopes": ["mail:read"]})())
    calls = []
    monkeypatch.setattr(server.smtp_client, "send_message", lambda *args: calls.append(args))
    preview = server.send_email_preview(["to@example.com"], "Hello", "Text")
    with pytest.raises(PermissionError, match="mail:manage"):
        server.confirm_send_email(preview["preview_id"], preview["required_confirmation"])
    assert calls == []


def test_partial_smtp_acceptance_is_not_reported_as_full_success(monkeypatch):
    server._pending_sends.clear()
    monkeypatch.setattr(server, "_mailbox_credentials", lambda: ("me@yandex.ru", "token"))
    monkeypatch.setattr(server.smtp_client, "send_message", lambda *args: {
        "accepted_recipients": ["one@example.com"], "refused_recipients": ["two@example.com"]})
    preview = server.send_email_preview(["one@example.com", "two@example.com"], "Hello", "Text")
    result = server.confirm_send_email(preview["preview_id"], preview["required_confirmation"])
    assert result["sent"] is False
    assert result["partially_sent"] is True


def test_expired_send_preview_cannot_be_used(monkeypatch):
    server._pending_sends.clear()
    monkeypatch.setattr(server, "_mailbox_credentials", lambda: ("me@yandex.ru", "token"))
    calls = []
    monkeypatch.setattr(server.smtp_client, "send_message", lambda *args: calls.append(args))
    preview = server.send_email_preview(["to@example.com"], "Hello", "Text")
    server._pending_sends[preview["preview_id"]]["created"] -= 901
    with pytest.raises(ValueError, match="expired"):
        server.confirm_send_email(preview["preview_id"], preview["required_confirmation"])
    assert calls == []


def test_permanent_delete_preview_requires_confirmation_and_is_one_use(monkeypatch):
    server._pending_deletions.clear()
    plan = {"folder": "INBOX", "uidvalidity": "7", "uids": ["12"],
            "messages": [{"uid": "12", "folder": "INBOX", "subject": "Invoice", "header_sha256": "abc"}]}
    monkeypatch.setattr(server, "_run", lambda fn: fn(object()))
    monkeypatch.setattr(server.mail, "preview_permanent_delete", lambda *args: plan)
    deleted = []
    monkeypatch.setattr(server.mail, "permanently_delete", lambda _client, value: deleted.append(value) or {"deleted": 1, "folder": "INBOX"})
    preview = server.permanent_delete_preview("INBOX", ["12"])
    assert preview["count"] == 1
    assert "cannot be undone" in preview["warning"]
    assert "header_sha256" not in preview["messages"][0]
    with pytest.raises(ValueError, match="Explicit confirmation"):
        server.confirm_permanent_delete(preview["preview_id"], "yes")
    assert deleted == []
    assert server.confirm_permanent_delete(preview["preview_id"], preview["required_confirmation"]) == {
        "deleted": 1, "folder": "INBOX", "permanently_deleted": True}
    with pytest.raises(ValueError, match="Preview missing"):
        server.confirm_permanent_delete(preview["preview_id"], preview["required_confirmation"])


def test_permanent_delete_rejects_empty_or_oversized_selection():
    with pytest.raises(ValueError, match="between 1 and 100"):
        server.permanent_delete_preview("INBOX", [])
    with pytest.raises(ValueError, match="between 1 and 100"):
        server.permanent_delete_preview("INBOX", [str(uid) for uid in range(101)])


class FakeIMAP:
    def __init__(self, header=b"Message-ID: <a@example.com>\r\nSubject: Invoice\r\n\r\n", uidplus=True):
        self.header = header
        self.uidplus = uidplus
        self.calls = []
        self.removed = False
        self.validity = "7"

    def select(self, folder, readonly=False):
        self.calls.append(("select", folder, readonly))
        return "OK", [b"1"]

    def response(self, name):
        return "UIDVALIDITY", [self.validity.encode()]

    def capability(self):
        return "OK", [b"IMAP4rev1 UIDPLUS" if self.uidplus else b"IMAP4rev1"]

    def uid(self, command, *args):
        self.calls.append((command, *args))
        if command == "fetch":
            return "OK", [(b"1 (UID 12 BODY[HEADER])", self.header), b")"]
        if command == "expunge":
            self.removed = True
            return "OK", [b"12"]
        if command == "search":
            return "OK", [b""]
        return "OK", [b"ok"]


def test_permanent_delete_uses_only_uidplus_uid_commands():
    client = FakeIMAP()
    plan = imap_client.preview_permanent_delete(client, "INBOX", ["12"])
    assert plan["messages"][0]["subject"] == "Invoice"
    result = imap_client.permanently_delete(client, plan)
    assert result == {"deleted": 1, "folder": "INBOX"}
    assert client.removed
    assert ("store", "12", "+FLAGS.SILENT", "\\Deleted") in client.calls
    assert ("expunge", "12") in client.calls


def test_permanent_delete_fails_closed_without_uidplus():
    client = FakeIMAP(uidplus=False)
    plan = imap_client.preview_permanent_delete(client, "INBOX", ["12"])
    with pytest.raises(imap_client.MailError, match="does not support safe UID-specific"):
        imap_client.permanently_delete(client, plan)
    assert not any(call[0] == "store" for call in client.calls)
    assert not client.removed


def test_permanent_delete_rechecks_message_fingerprint():
    client = FakeIMAP()
    plan = imap_client.preview_permanent_delete(client, "INBOX", ["12"])
    client.header = b"Message-ID: <b@example.com>\r\nSubject: Changed\r\n\r\n"
    with pytest.raises(imap_client.MailError, match="changed since preview"):
        imap_client.permanently_delete(client, plan)
    assert not any(call[0] == "store" for call in client.calls)


def test_permanent_delete_rejects_changed_uidvalidity():
    client = FakeIMAP()
    plan = imap_client.preview_permanent_delete(client, "INBOX", ["12"])
    client.validity = "8"
    with pytest.raises(imap_client.MailError, match="folder changed since preview"):
        imap_client.permanently_delete(client, plan)
    assert not any(call[0] == "store" for call in client.calls)


def test_smtp_message_uses_oauth_and_handles_refused_recipient(monkeypatch):
    observed = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            observed["connection"] = (host, port, timeout)

        def __enter__(self): return self
        def __exit__(self, *_args): return False

        def auth(self, mechanism, authobject):
            observed["auth"] = (mechanism, authobject())

        def send_message(self, message, from_addr, to_addrs):
            observed["message"] = message
            observed["recipients"] = (from_addr, to_addrs)
            return {"second@example.com": (550, b"no")}

    monkeypatch.setattr(smtp_client.smtplib, "SMTP_SSL", FakeSMTP)
    result = smtp_client.send_message("me@yandex.ru", "secret-token", ["first@example.com", "second@example.com"], "Hi", "Hello")
    assert observed["connection"] == ("smtp.yandex.com", 465, 30)
    assert observed["auth"] == ("XOAUTH2", "user=me@yandex.ru\x01auth=Bearer secret-token\x01\x01")
    assert observed["recipients"] == ("me@yandex.ru", ["first@example.com", "second@example.com"])
    assert "Bcc" not in observed["message"]
    assert result == {"accepted_recipients": ["first@example.com"], "refused_recipients": ["second@example.com"]}


def test_smtp_authentication_error_explains_required_permission(monkeypatch):
    class FailingSMTP:
        def __init__(self, *_args, **_kwargs):
            raise smtplib.SMTPAuthenticationError(535, b"denied")

    monkeypatch.setattr(smtp_client.smtplib, "SMTP_SSL", FailingSMTP)
    with pytest.raises(smtp_client.SMTPMailError, match="Grant mail:smtp"):
        smtp_client.send_message("me@yandex.ru", "bad-token", ["to@example.com"], "Hi", "Hello")


def test_yandex_oauth_requests_separate_imap_and_smtp_scopes(monkeypatch):
    captured = {}

    class Response:
        def raise_for_status(self): pass
        def json(self): return {"device_code": "code"}

    def post(url, data, timeout):
        captured.update(url=url, data=data, timeout=timeout)
        return Response()

    monkeypatch.setattr(oauth.httpx, "post", post)
    assert MAIL_SCOPE == "mail:imap_full mail:smtp"
    assert oauth.request_device_code("client")["device_code"] == "code"
    assert captured["data"]["scope"] == "mail:imap_full mail:smtp"


def test_legacy_hosted_oauth_connection_requires_reauthorization(monkeypatch):
    class Store:
        def mailbox(self, _subject): return {"yandex_scopes": ["mail:imap_full"]}

    monkeypatch.setattr(server, "_store", Store())
    monkeypatch.setattr(server, "get_access_token", lambda: type("Token", (), {"subject": "user"})())
    with pytest.raises(RuntimeError, match="lacks mail:smtp"):
        server._require_yandex_scope("mail:smtp")


def test_mailbox_scope_migration_preserves_old_connection_and_marks_it_for_reconnect(tmp_path):
    database = tmp_path / "legacy-mail.db"
    key = Fernet.generate_key().decode()
    cipher = Fernet(key.encode())
    with sqlite3.connect(database) as db:
        db.execute("""CREATE TABLE mailboxes (
            subject TEXT PRIMARY KEY, email TEXT NOT NULL, access_token BLOB NOT NULL,
            refresh_token BLOB, expires_at REAL, created_at REAL NOT NULL)""")
        db.execute("INSERT INTO mailboxes VALUES(?,?,?,?,?,?)", (
            "user", "person@yandex.ru", cipher.encrypt(b"old-token"), None, None, 1.0))

    store = OAuthStore(f"sqlite:///{database}", key)
    row = store.mailbox("user")
    assert row["access_token"] == "old-token"
    assert row["yandex_scopes"] == []
    store.save_mailbox("user", row["email"], "new-token", None, None, ["mail:imap_full", "mail:smtp"])
    assert store.mailbox("user")["yandex_scopes"] == ["mail:imap_full", "mail:smtp"]

"""IMAP XOAUTH2 operations."""
import os, imaplib, email, re, hashlib, base64
from email.message import EmailMessage
from email.utils import getaddresses
from email.header import decode_header, make_header
from .oauth import access_token

class MailError(RuntimeError): pass

def _auth_string(user, token): return f"user={user}\x01auth=Bearer {token}\x01\x01".encode()

def connect(host="imap.yandex.ru", port=993, user=None, token=None):
    user=user or os.getenv("YANDEX_EMAIL", "")
    if not user: raise MailError("Set YANDEX_EMAIL to the mailbox address")
    client=imaplib.IMAP4_SSL(host,port)
    client.authenticate("XOAUTH2",lambda _: _auth_string(user,token or access_token()))
    return client

def folders(client):
    typ,rows=client.list()
    if typ!="OK": raise MailError("Could not list folders")
    result=[]
    for row in rows or []:
        text=row.decode("utf-8","replace")
        m=re.search(r'\((.*?)\)\s+"([^"]*)"\s+(.+)$',text)
        if m: result.append({"name":m.group(3).strip('"'),"flags":m.group(1).split(),"delimiter":m.group(2)})
    return result

def create_folder(client, folder):
    """Create a mailbox folder and return its name."""
    folder = str(folder or "").strip()
    if not folder or len(folder) > 120:
        raise MailError("Folder name must be between 1 and 120 characters")
    typ, _ = client.create(folder)
    if typ != "OK":
        raise MailError(f"Could not create folder {folder}")
    return {"created": True, "folder": folder}

def _select(client,folder):
    typ,data=client.select(folder,readonly=False)
    if typ!="OK": raise MailError(f"Cannot select folder {folder}")

def _search_text(value):
    if not isinstance(value, str) or any(char in value for char in "\r\n\x00") or len(value) > 500:
        raise MailError("Search text must be a string of at most 500 characters without line breaks")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

def search(client,folder="INBOX",from_addr=None,subject=None,since=None,before=None,unread=None,limit=50,
           to_addr=None,text=None,starred=None):
    if not 1 <= limit <= 200: raise MailError("Search limit must be between 1 and 200")
    _select(client,folder); criteria=[]
    for key,value in (("FROM",from_addr),("TO",to_addr),("SUBJECT",subject),("TEXT",text)):
        if value: criteria.extend((key,_search_text(value)))
    for key,value in (("SINCE",since),("BEFORE",before)):
        if value:
            if not isinstance(value, str) or not re.fullmatch(r"[0-3][0-9]-[A-Za-z]{3}-[0-9]{4}", value):
                raise MailError("Search dates must use DD-Mon-YYYY")
            criteria.extend((key,value))
    if unread is True: criteria.append("UNSEEN")
    elif unread is False: criteria.append("SEEN")
    if starred is True: criteria.append("FLAGGED")
    elif starred is False: criteria.append("UNFLAGGED")
    if not criteria: criteria=["ALL"]
    typ,data=client.uid("search",None,*criteria)
    if typ!="OK": raise MailError("Search failed")
    ids=(data[0].split() if data and data[0] else [])[-max(1,min(limit,200)):]
    return [summary(client,folder,uid.decode()) for uid in reversed(ids)]

def summary(client,folder,uid):
    typ,data=client.uid("fetch",uid,"(RFC822.HEADER FLAGS)")
    if typ!="OK": raise MailError(f"Cannot fetch message {uid}")
    raw = next((item[1] for item in (data or []) if isinstance(item, tuple) and len(item) > 1 and isinstance(item[1], bytes)), None)
    if raw is None: raise MailError(f"Cannot fetch message {uid}")
    msg=email.message_from_bytes(raw); decode=lambda x:str(make_header(decode_header(x or "")))
    return {"uid":uid,"folder":folder,"subject":decode(msg.get("Subject")),"from":decode(msg.get("From")),"date":msg.get("Date"),"flags":data[0][0].decode(errors="replace") if data and isinstance(data[0],tuple) else ""}

def read_message(client,folder,uid,peek=False):
    _select(client,folder); typ,data=client.uid("fetch",str(uid),"(BODY.PEEK[])" if peek else "(RFC822)")
    if typ!="OK": raise MailError(f"Cannot read message {uid}")
    raw = data[0][1]
    return message_details(raw)

def message_details(raw):
    msg=email.message_from_bytes(raw); out={k:str(make_header(decode_header(msg.get(k,"")))) for k in ("Subject","From","To","Cc","Date","Message-ID","Reply-To","Return-Path","Authentication-Results")}; parts=[]; attachments=[]
    for part in msg.walk():
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename or (part.get_content_disposition() == "attachment"):
            attachments.append({"filename": str(make_header(decode_header(filename or ""))), "content_type": part.get_content_type(), "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()})
        if part.get_content_type()=="text/plain" and not part.get_filename():
            if payload: parts.append(payload.decode(part.get_content_charset() or "utf-8",errors="replace"))
    out["text"]="\n".join(parts)[:30000]; out["attachments"] = attachments; return out

def raw_message_snapshot(client, folder, uid, max_bytes=10_000_000):
    """Fetch exact original MIME content without changing read state."""
    uid = _uid_set([uid])[0]
    typ, _ = client.select(folder, readonly=True)
    if typ != "OK":
        raise MailError(f"Cannot select folder {folder}")
    validity = _uidvalidity(client)
    typ, data = client.uid("fetch", uid, "(BODY.PEEK[])")
    if typ != "OK":
        raise MailError(f"Cannot fetch message {uid}")
    raw = next((item[1] for item in (data or []) if isinstance(item, tuple) and len(item) > 1 and isinstance(item[1], bytes)), None)
    if raw is None:
        raise MailError(f"Message UID {uid} is no longer available")
    if len(raw) > max_bytes:
        raise MailError("Original message exceeds the 10 MB forwarding limit")
    return {"uid": uid, "folder": folder, "uidvalidity": validity,
            "sha256": hashlib.sha256(raw).hexdigest(), "raw": raw}

def verify_raw_message(client, snapshot):
    current = raw_message_snapshot(client, snapshot["folder"], snapshot["uid"])
    if (current["uidvalidity"] != snapshot["uidvalidity"] or
            current["sha256"] != snapshot["sha256"]):
        raise MailError("Original message changed since forwarding preview; review it again")
    return current["raw"]

def set_read(client,folder,uids,read=True):
    values = _uid_set(uids)
    _select(client,folder); typ,_=client.uid("store",",".join(values),"+FLAGS.SILENT" if read else "-FLAGS.SILENT","\\Seen")
    if typ!="OK": raise MailError("Could not update read state")
    return {"updated":len(uids),"read":read}

def move(client,source,destination,uids):
    values = _uid_set(uids); ids=",".join(values)
    _select(client,source)
    typ, capabilities = client.capability()
    if typ != "OK" or not any(b"UIDPLUS" in cap.upper() for cap in (capabilities or [])):
        raise MailError("The mail server does not support safe UID-specific moves")
    typ,_=client.uid("copy",ids,destination)
    if typ!="OK": raise MailError("Could not copy messages to destination")
    typ,_=client.uid("store",ids,"+FLAGS.SILENT","\\Deleted")
    if typ!="OK": raise MailError("Messages were copied but could not be removed from the source folder")
    typ,_=client.uid("expunge",ids)
    if typ!="OK": raise MailError("Messages were copied but the source-folder cleanup was not confirmed")
    return {"moved":len(values),"from":source,"to":destination}

def special_folder(client, kind):
    """Resolve a server-advertised special-use folder before using name fallbacks."""
    flags = {"trash": "\\Trash", "archive": "\\Archive", "drafts": "\\Drafts"}
    if kind not in flags:
        raise MailError("Unknown special folder")
    available = folders(client)
    for folder in available:
        if any(flag.lower() == flags[kind].lower() for flag in folder["flags"]):
            return folder["name"]
    names = {"trash": ("Trash", "Deleted", "Удаленные", "Удалённые"),
             "archive": ("Archive", "Архив"), "drafts": ("Drafts", "Черновики")}
    for candidate in names[kind]:
        for folder in available:
            if folder["name"].casefold() == candidate.casefold():
                return folder["name"]
    raise MailError(f"No {kind} folder was found; inspect list_folders first")

def move_to_special(client, source, uids, kind):
    destination = special_folder(client, kind)
    if source.casefold() == destination.casefold():
        raise MailError(f"Messages are already in {destination}")
    return move(client, source, destination, uids)

def set_starred(client, folder, uids, starred=True):
    values = _uid_set(uids)
    _select(client, folder)
    typ, _ = client.uid("store", ",".join(values), "+FLAGS.SILENT" if starred else "-FLAGS.SILENT", "\\Flagged")
    if typ != "OK":
        raise MailError("Could not update starred state")
    return {"updated": len(values), "starred": starred, "folder": folder}

def read_attachment(client, folder, uid, part_index, max_bytes=262144):
    """Return a bounded attachment as base64 without setting the Seen flag."""
    values = _uid_set([uid])
    if len(values) != 1 or not isinstance(part_index, int) or part_index < 0:
        raise MailError("Select one valid message UID and a non-negative attachment index")
    typ, _ = client.select(folder, readonly=True)
    if typ != "OK":
        raise MailError(f"Cannot select folder {folder}")
    typ, data = client.uid("fetch", values[0], "(BODY.PEEK[])")
    if typ != "OK":
        raise MailError(f"Cannot read message {uid}")
    raw = next((item[1] for item in (data or []) if isinstance(item, tuple) and len(item) > 1 and isinstance(item[1], bytes)), None)
    if raw is None:
        raise MailError(f"Message UID {uid} is no longer available")
    message = email.message_from_bytes(raw)
    attachments = [part for part in message.walk() if part.get_filename() or part.get_content_disposition() == "attachment"]
    if part_index >= len(attachments):
        raise MailError("Attachment index is out of range; read the message again")
    part = attachments[part_index]
    payload = part.get_payload(decode=True) or b""
    if len(payload) > max_bytes:
        raise MailError(f"Attachment exceeds the {max_bytes}-byte MCP response limit")
    filename = str(make_header(decode_header(part.get_filename() or "")))
    return {"uid": values[0], "folder": folder, "part_index": part_index,
            "filename": filename, "content_type": part.get_content_type(),
            "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
            "base64_content": base64.b64encode(payload).decode("ascii")}

def create_draft(client, sender, to, subject, body, cc=None, bcc=None):
    """Save an unsent plain-text message in the server's Drafts folder."""
    from .smtp_client import _addresses
    to_addresses = _addresses(to, "To")
    cc_addresses = _addresses(cc, "Cc")
    bcc_addresses = _addresses(bcc, "Bcc")
    if not to_addresses or len(to_addresses) + len(cc_addresses) + len(bcc_addresses) > 50:
        raise MailError("Draft needs 1 to 50 recipients including at least one To address")
    if not isinstance(subject, str) or not subject.strip() or len(subject) > 998 or any(c in subject for c in "\r\n\x00"):
        raise MailError("Draft subject must be valid and at most 998 characters")
    if not isinstance(body, str) or not body.strip() or len(body) > 100_000 or "\x00" in body:
        raise MailError("Draft body must be valid and at most 100,000 characters")
    folder = special_folder(client, "drafts")
    message = EmailMessage()
    message["From"] = sender
    message["To"] = ", ".join(to_addresses)
    if cc_addresses:
        message["Cc"] = ", ".join(cc_addresses)
    if bcc_addresses:
        message["Bcc"] = ", ".join(bcc_addresses)
    message["Subject"] = subject
    message.set_content(body)
    typ, _ = client.append(folder, r"(\Draft)", None, message.as_bytes())
    if typ != "OK":
        raise MailError("The server did not save the draft")
    return {"created": True, "folder": folder, "to": to_addresses, "cc": cc_addresses,
            "bcc": bcc_addresses, "subject": subject}

def read_draft(client, uid):
    """Read an exact plain-text draft and bind it to UIDVALIDITY and content hash."""
    uid = _uid_set([uid])[0]
    folder = special_folder(client, "drafts")
    typ, _ = client.select(folder, readonly=True)
    if typ != "OK":
        raise MailError(f"Cannot select folder {folder}")
    validity = _uidvalidity(client)
    typ, data = client.uid("fetch", uid, "(BODY.PEEK[])")
    if typ != "OK":
        raise MailError(f"Cannot read draft {uid}")
    raw = next((item[1] for item in (data or []) if isinstance(item, tuple) and len(item) > 1 and isinstance(item[1], bytes)), None)
    if raw is None:
        raise MailError(f"Draft UID {uid} is no longer available")
    message = email.message_from_bytes(raw)
    if message.is_multipart() or message.get_content_type() != "text/plain":
        raise MailError("This draft contains rich content or attachments; use the mail client to send it")
    payload = message.get_payload(decode=True) or b""
    if len(payload) > 100_000:
        raise MailError("Draft body exceeds the send limit")
    try:
        body = payload.decode(message.get_content_charset() or "utf-8")
    except (LookupError, UnicodeError) as exc:
        raise MailError("Draft text encoding is unsupported") from exc
    address_fields = {}
    from .smtp_client import _addresses
    for field in ("To", "Cc", "Bcc"):
        address_fields[field.lower()] = _addresses(
            [address for _, address in getaddresses(message.get_all(field, []))], field)
    sender = _addresses([message.get("From", "")], "From")[0]
    subject = str(make_header(decode_header(message.get("Subject", ""))))
    return {"uid": uid, "folder": folder, "uidvalidity": validity,
            "sha256": hashlib.sha256(raw).hexdigest(), "sender": sender,
            "to": address_fields["to"], "cc": address_fields["cc"],
            "bcc": address_fields["bcc"], "subject": subject, "body": body}

def verify_draft(client, snapshot):
    """Reject a changed, replaced, or moved draft before any send or edit."""
    current = read_draft(client, snapshot["uid"])
    if (current["folder"] != snapshot["folder"] or
            current["uidvalidity"] != snapshot["uidvalidity"] or
            current["sha256"] != snapshot["sha256"]):
        raise MailError("Draft changed since preview; review it again")
    return current

def remove_draft(client, snapshot):
    """Delete only the exact verified draft after a successful send or replacement."""
    verify_draft(client, snapshot)
    return permanently_delete(client, {
        "folder": snapshot["folder"], "uidvalidity": snapshot["uidvalidity"],
        "uids": [snapshot["uid"]],
        "messages": [{"uid": snapshot["uid"],
                      "header_sha256": _header_details(_fetch_uid_header(client, snapshot["uid"]))["header_sha256"]}],
    })

def update_draft(client, snapshot, sender, to, subject, body, cc=None, bcc=None):
    """Append the replacement before deleting the verified old draft."""
    verify_draft(client, snapshot)
    replacement = create_draft(client, sender, to, subject, body, cc, bcc)
    try:
        remove_draft(client, snapshot)
    except Exception as exc:
        raise MailError("Replacement draft was saved, but old draft removal failed; inspect Drafts before retrying") from exc
    return {"updated": True, **replacement}

def _uid_set(uids):
    values = list(dict.fromkeys(str(uid) for uid in uids))
    if not values or any(not re.fullmatch(r"[1-9][0-9]*", uid) for uid in values):
        raise MailError("Select one or more valid message UIDs")
    return values

def _uidvalidity(client):
    typ, data = client.response("UIDVALIDITY")
    value = (data or [None])[0]
    if typ != "UIDVALIDITY" or value is None:
        raise MailError("The server did not provide UIDVALIDITY; refusing a potentially unsafe action")
    return value.decode() if isinstance(value, bytes) else str(value)

def _fetch_uid_header(client, uid):
    typ, data = client.uid("fetch", uid, "(BODY.PEEK[HEADER])")
    if typ != "OK":
        raise MailError(f"Could not verify message UID {uid}")
    raw = next((item[1] for item in (data or []) if isinstance(item, tuple) and len(item) > 1 and isinstance(item[1], bytes)), None)
    if raw is None:
        raise MailError(f"Message UID {uid} is no longer available")
    return raw

def _header_details(raw):
    msg = email.message_from_bytes(raw)
    decode = lambda key: str(make_header(decode_header(msg.get(key, ""))))
    details = {"subject": decode("Subject"), "from": decode("From"), "date": msg.get("Date"),
               "message_id": decode("Message-ID")}
    details["header_sha256"] = hashlib.sha256(raw).hexdigest()
    return details

def preview_permanent_delete(client, folder, uids):
    """Read and fingerprint exact UIDs without changing the mailbox."""
    values = _uid_set(uids)
    typ, _ = client.select(folder, readonly=True)
    if typ != "OK":
        raise MailError(f"Cannot select folder {folder}")
    validity = _uidvalidity(client)
    messages = [{"uid": uid, "folder": folder, **_header_details(_fetch_uid_header(client, uid))}
                for uid in values]
    return {"folder": folder, "uidvalidity": validity, "uids": values, "messages": messages}

def permanently_delete(client, plan):
    """Permanently expunge only the exact, revalidated UIDs from a preview."""
    values = _uid_set(plan.get("uids", []))
    folder = plan.get("folder")
    typ, _ = client.select(folder, readonly=False)
    if typ != "OK":
        raise MailError(f"Cannot select folder {folder}")
    if _uidvalidity(client) != str(plan.get("uidvalidity")):
        raise MailError("The folder changed since preview; create a new deletion preview")

    expected = {str(item["uid"]): item for item in plan.get("messages", [])}
    if set(expected) != set(values):
        raise MailError("The deletion preview is incomplete; create a new preview")
    for uid in values:
        current = _header_details(_fetch_uid_header(client, uid))
        if current["header_sha256"] != expected[uid].get("header_sha256"):
            raise MailError("A selected message changed since preview; create a new deletion preview")

    typ, capabilities = client.capability()
    if typ != "OK" or not any(b"UIDPLUS" in cap.upper() for cap in (capabilities or [])):
        raise MailError("The mail server does not support safe UID-specific permanent deletion; no messages were changed")

    uid_set = ",".join(values)
    typ, _ = client.uid("store", uid_set, "+FLAGS.SILENT", "\\Deleted")
    if typ != "OK":
        raise MailError("Could not mark the selected messages for deletion")
    try:
        typ, _ = client.uid("expunge", uid_set)
    except Exception:
        # If expunge fails before completion, clear the flags to avoid a later
        # unrelated EXPUNGE deleting these messages.
        try:
            client.uid("store", uid_set, "-FLAGS.SILENT", "\\Deleted")
        except Exception:
            pass
        raise MailError("Permanent deletion failed; the selected messages may still be marked for deletion")
    if typ != "OK":
        try:
            client.uid("store", uid_set, "-FLAGS.SILENT", "\\Deleted")
        except Exception:
            pass
        raise MailError("The server did not confirm permanent deletion")

    typ, data = client.uid("search", None, "UID", uid_set)
    if typ != "OK":
        raise MailError("The server accepted deletion but could not verify the final mailbox state")
    remaining = (data or [b""])[0].split()
    if remaining:
        raise MailError("The server did not permanently remove every selected message")
    return {"deleted": len(values), "folder": folder}

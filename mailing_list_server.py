#!/usr/bin/env python3
"""
Simple in-server mailing list provider.

- Uses IMAP to fetch incoming emails sent to the list address.
- Uses SMTP to forward allowed emails to list members.
- Users subscribe/unsubscribe by sending commands in the subject line.
- Admins can manage the list and get INFO via email commands.
- Outgoing emails are decorated with a footer explaining the list and
  how to join/leave, to support GDPR transparency.

Environment variables (minimal set):
  ML_DB_PATH         - path to sqlite db (default: mailing_list.db)
  ML_LIST_ADDRESS    - list email address (default: list@example.com)
  ML_LIST_NAME       - human name (default: Example List)
  ML_LIST_FOOTER     - footer text appended to posts (optional)
  ML_POST_FROM       - From address used for list posts (default: ML_LIST_ADDRESS)
  ML_POST_FROM_NAME  - From display name for list posts (default: ML_LIST_NAME)
  ML_ECHO_SENDER     - "1" to send a copy of posts to sender (default: 1)
  ML_AUTOHELP_UNKNOWN - "1" to auto-reply to unknown subjects (default: 0)
  ML_INITIAL_ADMIN   - first admin address (optional, only used once)
  ML_SMTP_HOST       - SMTP host (default: localhost)
  ML_SMTP_PORT       - SMTP port (default: 587)
  ML_SMTP_USER       - SMTP username (optional)
  ML_SMTP_PASS       - SMTP password (optional)
  ML_SMTP_TLS        - "1" to use TLS (default: 1)
  ML_SMTP_FROM       - envelope/from address for system mail (optional)
  ML_LOG_LEVEL       - log level (default: INFO)
  ML_MAX_MESSAGE_BYTES - max raw message size for posts (default: 10485760)
  ML_MAX_ATTACHMENT_BYTES - max size per attachment (default: 2097152)
  ML_BCC_BATCH_SIZE  - max recipients per SMTP message (default: 50)
  ML_POLL_INTERVAL   - IMAP polling interval in seconds (default: 30)
  ML_IMAP_RUN_ONCE   - "1" to poll IMAP once and exit (default: 0)

Optional IMAP (for polling instead of MTA piping):
  ML_IMAP_HOST       - IMAP host (if unset, IMAP poller is disabled)
  ML_IMAP_PORT       - IMAP port (default: 993)
  ML_IMAP_USER       - IMAP username
  ML_IMAP_PASS       - IMAP password
  ML_IMAP_MAILBOX    - mailbox name (default: INBOX)
  ML_IMAP_TLS        - "1" for SSL (default: 1)
"""

import email
import email.policy
from email.message import EmailMessage
import html as html_lib
import imaplib
import smtplib
import sqlite3
import ssl
from dataclasses import dataclass
from typing import List, Optional, Tuple
import datetime as dt
import logging
import re
import os
import signal
import threading


# ----------------- configuration models -----------------


@dataclass
class SMTPConfig:
    host: str
    port: int = 587
    username: Optional[str] = None
    password: Optional[str] = None
    use_tls: bool = True
    from_address: Optional[str] = None  # default envelope from


@dataclass
class IMAPConfig:
    host: str
    port: int = 993
    username: str = ""
    password: str = ""
    mailbox: str = "INBOX"
    use_tls: bool = True


@dataclass
class ListConfig:
    address: str  # list email address, e.g. "team@example.com"
    name: str     # human readable, e.g. "Team List"
    footer_text: str


# ----------------- storage layer (SQLite) -----------------


class MailingListStorage:
    def __init__(self, path: str):
        self.path = path
        self._init_db()

    def _connect(self):
        conn = sqlite3.connect(self.path)
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_db(self):
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS mailing_lists (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    address TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    footer_text TEXT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS members (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    list_id INTEGER NOT NULL,
                    email TEXT NOT NULL,
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    subscribed_at TEXT NOT NULL,
                    UNIQUE(list_id, email),
                    FOREIGN KEY(list_id) REFERENCES mailing_lists(id) ON DELETE CASCADE
                )
                """
            )
            conn.commit()

    # --- list operations ---

    def ensure_list(self, cfg: ListConfig) -> int:
        """Create or fetch a list; returns list_id."""
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id FROM mailing_lists WHERE address = ?",
                (cfg.address.lower(),),
            )
            row = cur.fetchone()
            if row:
                return row[0]
            cur.execute(
                "INSERT INTO mailing_lists(address, name, footer_text) VALUES (?, ?, ?)",
                (cfg.address.lower(), cfg.name, cfg.footer_text),
            )
            conn.commit()
            return cur.lastrowid

    def get_list_by_address(self, address: str) -> Optional[Tuple[int, ListConfig]]:
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, address, name, footer_text FROM mailing_lists WHERE address = ?",
                (address.lower(),),
            )
            row = cur.fetchone()
            if not row:
                return None
            list_id, addr, name, footer = row
            return list_id, ListConfig(address=addr, name=name, footer_text=footer)

    # --- member operations ---

    def subscribe(self, list_id: int, email_addr: str, make_admin: bool = False):
        now = dt.datetime.utcnow().isoformat()
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT OR IGNORE INTO members(list_id, email, is_admin, subscribed_at)
                VALUES (?, ?, ?, ?)
                """,
                (list_id, email_addr.lower(), int(make_admin), now),
            )
            # If we want to ensure admin flag is set even for existing members:
            if make_admin:
                cur.execute(
                    """
                    UPDATE members SET is_admin = 1
                    WHERE list_id = ? AND email = ?
                    """,
                    (list_id, email_addr.lower()),
                )
            conn.commit()

    def unsubscribe(self, list_id: int, email_addr: str):
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                "DELETE FROM members WHERE list_id = ? AND email = ?",
                (list_id, email_addr.lower()),
            )
            conn.commit()

    def remove_all_data_for_email(self, email_addr: str):
        # GDPR-style "forget me" for this installation (all lists)
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                "DELETE FROM members WHERE email = ?",
                (email_addr.lower(),),
            )
            conn.commit()

    def is_admin(self, list_id: int, email_addr: str) -> bool:
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT is_admin FROM members
                WHERE list_id = ? AND email = ?
                """,
                (list_id, email_addr.lower()),
            )
            row = cur.fetchone()
            return bool(row and row[0])

    def set_admin(self, list_id: int, email_addr: str, is_admin: bool):
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE members SET is_admin = ?
                WHERE list_id = ? AND email = ?
                """,
                (int(is_admin), list_id, email_addr.lower()),
            )
            conn.commit()

    def list_members(self, list_id: int) -> List[Tuple[str, bool]]:
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT email, is_admin FROM members WHERE list_id = ? ORDER BY email",
                (list_id,),
            )
            return [(row[0], bool(row[1])) for row in cur.fetchall()]


# ----------------- SMTP helper -----------------


class SMTPClient:
    def __init__(self, cfg: SMTPConfig):
        self.cfg = cfg

    def send(self, msg: EmailMessage, to_addrs: Optional[List[str]] = None):
        context = ssl.create_default_context()
        if self.cfg.use_tls:
            with smtplib.SMTP(self.cfg.host, self.cfg.port) as server:
                server.starttls(context=context)
                if self.cfg.username and self.cfg.password:
                    server.login(self.cfg.username, self.cfg.password)
                server.send_message(msg, to_addrs=to_addrs)
        else:
            with smtplib.SMTP(self.cfg.host, self.cfg.port) as server:
                if self.cfg.username and self.cfg.password:
                    server.login(self.cfg.username, self.cfg.password)
                server.send_message(msg, to_addrs=to_addrs)


# ----------------- core mailing list logic -----------------


class MailingListServer:
    """
    Core engine for processing messages for a single installation
    that can host multiple lists (each identified by its address).
    """

    # Subject-based commands
    POST_PREFIX = "[POST]"
    CMD_SUBSCRIBE = ("subscribe", "join")
    CMD_UNSUBSCRIBE = ("unsubscribe", "leave")
    CMD_INFO = "info"
    CMD_DELETE_ME = "delete me"  # GDPR "forget me"
    CMD_ADMIN_ADD = "admin add"
    CMD_ADMIN_REMOVE = "admin remove"

    # Safeguards: allowed attachment MIME types
    ALLOWED_ATTACHMENT_TYPES = {
        "application/pdf",
        "text/calendar",
        "application/ics",
    }

    def __init__(
        self,
        storage: MailingListStorage,
        smtp_client: SMTPClient,
        logger=None,
        *,
        post_from_address: Optional[str] = None,
        post_from_name: Optional[str] = None,
        autohelp_unknown: bool = False,
        max_message_bytes: int = 10 * 1024 * 1024,
        max_attachment_bytes: int = 2 * 1024 * 1024,
        bcc_batch_size: int = 50,
        echo_sender: bool = True,
    ):
        self.storage = storage
        self.smtp = smtp_client
        self.log = logger or logging.getLogger(__name__)
        self.post_from_address = post_from_address
        self.post_from_name = post_from_name
        self.autohelp_unknown = autohelp_unknown
        self.max_message_bytes = max_message_bytes
        self.max_attachment_bytes = max_attachment_bytes
        self.bcc_batch_size = max(0, int(bcc_batch_size))
        self.echo_sender = echo_sender

    # --- high level entry point ---

    def process_raw_email(self, raw_bytes: bytes):
        if self.max_message_bytes and len(raw_bytes) > self.max_message_bytes:
            msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(
                raw_bytes, headersonly=True
            )
            list_info = self._find_target_list(msg)
            if not list_info:
                self.log.info("Oversize message with no known list address; ignoring.")
                return
            list_id, list_cfg = list_info
            sender = self._extract_sender_email(msg)
            if not sender:
                self.log.warning("Could not extract sender from oversized message; ignoring.")
                return
            subject = (msg.get("Subject") or "").strip().lower()
            if subject.startswith(self.POST_PREFIX.lower()) and self.storage.is_admin(
                list_id, sender
            ):
                self._send_simple_mail(
                    to=sender,
                    subject=f"[{list_cfg.name}] Post rejected",
                    body=(
                        "Your message could not be forwarded because it exceeded the size limit "
                        f"of {self.max_message_bytes} bytes."
                    ),
                )
            return

        msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(raw_bytes)
        list_info = self._find_target_list(msg)
        if not list_info:
            self.log.info("No known list address found in message headers; ignoring.")
            return

        list_id, list_cfg = list_info
        sender = self._extract_sender_email(msg)
        if not sender:
            self.log.warning("Could not extract sender; ignoring message")
            return

        subject = (msg.get("Subject") or "").strip()
        lower_subject = subject.lower()

        # Command routing by subject
        if lower_subject.startswith(self.POST_PREFIX.lower()):
            self._handle_post(list_id, list_cfg, sender, msg)
        elif any(lower_subject.startswith(cmd) for cmd in self.CMD_SUBSCRIBE):
            self._handle_subscribe(list_id, list_cfg, sender)
        elif any(lower_subject.startswith(cmd) for cmd in self.CMD_UNSUBSCRIBE):
            self._handle_unsubscribe(list_id, list_cfg, sender)
        elif lower_subject.startswith(self.CMD_DELETE_ME):
            self._handle_delete_me(sender)
        elif lower_subject.startswith(self.CMD_INFO):
            self._handle_info(list_id, list_cfg, sender)
        elif lower_subject.startswith(self.CMD_ADMIN_ADD):
            self._handle_admin_add(list_id, list_cfg, sender, lower_subject)
        elif lower_subject.startswith(self.CMD_ADMIN_REMOVE):
            self._handle_admin_remove(list_id, list_cfg, sender, lower_subject)
        else:
            # Unknown command: optionally send help (avoid backscatter by default)
            if self.autohelp_unknown:
                self._send_help_message(list_cfg, sender)
            else:
                self.log.info("Unknown subject from %s; ignoring.", sender)

    # --- helper methods ---

    def _extract_recipient_addresses(self, msg: EmailMessage) -> List[str]:
        headers = [
            "To",
            "Cc",
            "Delivered-To",
            "X-Original-To",
            "Envelope-To",
            "X-Envelope-To",
            "X-Original-Recipient",
            "X-Envelope-Recipient",
        ]
        raw_values: List[str] = []
        for name in headers:
            raw_values.extend(msg.get_all(name, []))
        seen = set()
        results: List[str] = []
        for _, addr in email.utils.getaddresses(raw_values):
            addr = addr.lower()
            if addr and addr not in seen:
                seen.add(addr)
                results.append(addr)
        return results

    def _find_target_list(self, msg: EmailMessage) -> Optional[Tuple[int, ListConfig]]:
        for addr in self._extract_recipient_addresses(msg):
            info = self.storage.get_list_by_address(addr)
            if info:
                return info
        return None

    def _extract_sender_email(self, msg: EmailMessage) -> Optional[str]:
        from_header = msg.get("From")
        if not from_header:
            return None
        addrs = email.utils.getaddresses([from_header])
        if not addrs:
            return None
        return addrs[0][1].lower()

    def _chunk_recipients(self, recipients: List[str]) -> List[List[str]]:
        if not recipients:
            return []
        if self.bcc_batch_size <= 0:
            return [recipients]
        size = self.bcc_batch_size
        return [recipients[i : i + size] for i in range(0, len(recipients), size)]

    # --- command handlers ---

    def _handle_subscribe(self, list_id: int, list_cfg: ListConfig, sender: str):
        self.storage.subscribe(list_id, sender, make_admin=False)
        body = (
            f"You are now subscribed to the mailing list '{list_cfg.name}' ({list_cfg.address}).\n\n"
            f"To unsubscribe, send an email to {list_cfg.address} with subject 'UNSUBSCRIBE'."
        )
        self._send_simple_mail(
            to=sender,
            subject=f"[{list_cfg.name}] Subscription confirmed",
            body=body,
        )

    def _handle_unsubscribe(self, list_id: int, list_cfg: ListConfig, sender: str):
        self.storage.unsubscribe(list_id, sender)
        body = (
            f"You have been unsubscribed from '{list_cfg.name}' ({list_cfg.address}).\n\n"
            f"If this was a mistake, send an email with subject 'SUBSCRIBE' to join again."
        )
        self._send_simple_mail(
            to=sender,
            subject=f"[{list_cfg.name}] Unsubscribed",
            body=body,
        )

    def _handle_delete_me(self, sender: str):
        self.storage.remove_all_data_for_email(sender)
        body = (
            "All of your email addresses have been removed from this mailing list server.\n"
            "You will not receive any further messages unless you subscribe again."
        )
        self._send_simple_mail(
            to=sender,
            subject="Your data has been removed",
            body=body,
        )

    def _handle_info(self, list_id: int, list_cfg: ListConfig, sender: str):
        is_admin = self.storage.is_admin(list_id, sender)
        members = self.storage.list_members(list_id)
        lines = [
            f"Mailing list: {list_cfg.name} <{list_cfg.address}>",
            "",
            "Available commands (send in the Subject line):",
            "  SUBSCRIBE   - join the list",
            "  UNSUBSCRIBE - leave the list",
            "  DELETE ME   - remove all your data from this server",
            "  [POST] ...  - post a message to the list (admins only)",
            "  INFO        - show this help",
        ]
        if is_admin:
            lines.extend(
                [
                    "",
                    "Admin commands:",
                    "  ADMIN ADD someone@example.com    - make address an admin (and member)",
                    "  ADMIN REMOVE someone@example.com - remove admin rights",
                    "",
                    "Current members (A = admin):",
                ]
            )
            for email_addr, is_admin_flag in members:
                mark = "A" if is_admin_flag else " "
                lines.append(f"  [{mark}] {email_addr}")
        else:
            lines.extend(
                [
                    "",
                    "You are not an admin. Reply with questions to a list admin.",
                ]
            )
        self._send_simple_mail(
            to=sender,
            subject=f"[{list_cfg.name}] INFO",
            body="\n".join(lines),
        )

    def _handle_admin_add(self, list_id: int, list_cfg: ListConfig, sender: str, lower_subject: str):
        if not self.storage.is_admin(list_id, sender):
            self._send_simple_mail(
                to=sender,
                subject=f"[{list_cfg.name}] Admin command rejected",
                body="You must be an admin to run ADMIN ADD.",
            )
            return
        m = re.match(r"admin add\s+(.+)", lower_subject)
        if not m:
            self._send_simple_mail(
                to=sender,
                subject=f"[{list_cfg.name}] ADMIN ADD usage",
                body="Usage: subject: ADMIN ADD email@example.com",
            )
            return
        new_admin = m.group(1).strip()
        self.storage.subscribe(list_id, new_admin, make_admin=True)
        self._send_simple_mail(
            to=sender,
            subject=f"[{list_cfg.name}] Admin added",
            body=f"{new_admin} is now an admin of {list_cfg.name}.",
        )

    def _handle_admin_remove(self, list_id: int, list_cfg: ListConfig, sender: str, lower_subject: str):
        if not self.storage.is_admin(list_id, sender):
            self._send_simple_mail(
                to=sender,
                subject=f"[{list_cfg.name}] Admin command rejected",
                body="You must be an admin to run ADMIN REMOVE.",
            )
            return
        m = re.match(r"admin remove\s+(.+)", lower_subject)
        if not m:
            self._send_simple_mail(
                to=sender,
                subject=f"[{list_cfg.name}] ADMIN REMOVE usage",
                body="Usage: subject: ADMIN REMOVE email@example.com",
            )
            return
        target = m.group(1).strip()
        self.storage.set_admin(list_id, target, is_admin=False)
        self._send_simple_mail(
            to=sender,
            subject=f"[{list_cfg.name}] Admin removed",
            body=f"{target} is no longer an admin of {list_cfg.name}.",
        )

    def _handle_post(self, list_id: int, list_cfg: ListConfig, sender: str, original_msg: EmailMessage):
        if not self.storage.is_admin(list_id, sender):
            self._send_simple_mail(
                to=sender,
                subject=f"[{list_cfg.name}] Post rejected",
                body="Only admins are allowed to post to this list.",
            )
            return

        members = [m for m, _ in self.storage.list_members(list_id)]
        if not members:
            self._send_simple_mail(
                to=sender,
                subject=f"[{list_cfg.name}] Post not sent",
                body="There are no members on this list.",
            )
            return

        recipients_excluding_sender = [m for m in members if m.lower() != sender.lower()]
        batches = self._chunk_recipients(recipients_excluding_sender)

        if not batches and not self.echo_sender:
            self._send_simple_mail(
                to=sender,
                subject=f"[{list_cfg.name}] Post not sent",
                body="There are no other members on this list.",
            )
            return

        # Build and send to list recipients in batches
        if batches:
            outgoing = self._build_outgoing_from_original(list_cfg, sender, batches[0], original_msg)
            if not outgoing:
                self._send_simple_mail(
                    to=sender,
                    subject=f"[{list_cfg.name}] Post rejected",
                    body=(
                        "Your message could not be forwarded. Only plain text/HTML bodies and "
                        "PDF or calendar (.ics) attachments are allowed."
                    ),
                )
                return
            self.smtp.send(outgoing, to_addrs=batches[0])
            for batch in batches[1:]:
                outgoing = self._build_outgoing_from_original(list_cfg, sender, batch, original_msg)
                if outgoing:
                    self.smtp.send(outgoing, to_addrs=batch)

        # Optional echo to sender (single copy)
        if self.echo_sender:
            outgoing = self._build_outgoing_from_original(list_cfg, sender, [], original_msg)
            if outgoing:
                self.smtp.send(outgoing, to_addrs=[sender])

    # --- message building / safeguards ---

    def _build_outgoing_from_original(
        self,
        list_cfg: ListConfig,
        sender: str,
        recipients: List[str],
        original_msg: EmailMessage,
    ) -> Optional[EmailMessage]:
        subject = original_msg.get("Subject") or ""
        # Strip the [POST] marker from subject
        subject_clean = subject.replace(self.POST_PREFIX, "").strip()

        outgoing = EmailMessage()
        if subject_clean:
            outgoing["Subject"] = f"[{list_cfg.name}] {subject_clean}"
        else:
            outgoing["Subject"] = f"[{list_cfg.name}]"
        from_addr = self.post_from_address or list_cfg.address
        from_name = self.post_from_name or list_cfg.name
        if from_name:
            outgoing["From"] = email.utils.formataddr((from_name, from_addr))
        else:
            outgoing["From"] = from_addr
        outgoing["To"] = email.utils.formataddr((list_cfg.name, list_cfg.address))
        outgoing["Reply-To"] = sender
        outgoing["List-Id"] = f"{list_cfg.name} <{list_cfg.address}>"
        outgoing["List-Subscribe"] = f"<mailto:{list_cfg.address}?subject=SUBSCRIBE>"
        outgoing["List-Unsubscribe"] = f"<mailto:{list_cfg.address}?subject=UNSUBSCRIBE>"
        outgoing["List-Post"] = f"<mailto:{list_cfg.address}>"
        # BCC list members except sender
        bcc = [addr for addr in recipients if addr.lower() != sender.lower()]
        if bcc:
            outgoing["Bcc"] = ", ".join(bcc)

        # Extract body parts, enforce allowed types
        body_plain, body_html = self._extract_body(original_msg)
        if not body_plain and not body_html:
            return None

        footer_plain = (
            "\n\n-- \n"
            f"This email was sent via the '{list_cfg.name}' mailing list <{list_cfg.address}>."
            "\nTo unsubscribe, send an email to this address with subject 'UNSUBSCRIBE'."
            "\nTo remove your data, send an email with subject 'DELETE ME'."
        )
        footer_html = (
            "<hr>"
            f"<p>This email was sent via the '<strong>{list_cfg.name}</strong>' mailing list "
            f"&lt;{list_cfg.address}&gt;.</p>"
            "<p>To unsubscribe, send an email to this address with subject "
            "<code>UNSUBSCRIBE</code>.<br>"
            "To remove your data, send an email with subject <code>DELETE ME</code>.</p>"
        )
        footer_extra = (list_cfg.footer_text or "").strip()
        if footer_extra:
            footer_plain += "\n" + footer_extra
            footer_html += f"<p>{html_lib.escape(footer_extra).replace(chr(10), '<br>')}</p>"

        # Build multipart/alternative if HTML is present, otherwise simple plain text
        if body_html:
            plain_with_footer = (body_plain or "This is an HTML-only message.") + footer_plain
            outgoing.set_content(plain_with_footer)
            outgoing.add_alternative(body_html + footer_html, subtype="html")
        else:
            outgoing.set_content((body_plain or "") + footer_plain)

        # Copy allowed attachments (PDF / ICS)
        for part in original_msg.walk():
            if part.is_multipart():
                continue
            ctype = part.get_content_type()
            if ctype in self.ALLOWED_ATTACHMENT_TYPES:
                filename = part.get_filename()
                data = part.get_payload(decode=True)
                if data is None:
                    content = part.get_content()
                    if isinstance(content, str):
                        data = content.encode()
                    else:
                        data = content
                if self.max_attachment_bytes and len(data) > self.max_attachment_bytes:
                    self.log.info("Attachment too large (%s bytes): %s", len(data), filename)
                    return None
                maintype, subtype = ctype.split("/", 1)
                outgoing.add_attachment(
                    data,
                    maintype=maintype,
                    subtype=subtype,
                    filename=filename,
                )

        return outgoing

    def _extract_body(self, msg: EmailMessage) -> Tuple[Optional[str], Optional[str]]:
        """
        Returns (plain, html) content.
        """
        plain = None
        html = None
        try:
            if msg.is_multipart():
                for part in msg.walk():
                    if part.is_multipart():
                        continue
                    if part.get_content_disposition() == "attachment":
                        continue
                    ctype = part.get_content_type()
                    if ctype == "text/plain" and plain is None:
                        content = part.get_content()
                        if isinstance(content, bytes):
                            content = content.decode(errors="replace")
                        plain = content
                    elif ctype == "text/html" and html is None:
                        content = part.get_content()
                        if isinstance(content, bytes):
                            content = content.decode(errors="replace")
                        html = content
            else:
                ctype = msg.get_content_type()
                if ctype == "text/plain":
                    content = msg.get_content()
                    if isinstance(content, bytes):
                        content = content.decode(errors="replace")
                    plain = content
                elif ctype == "text/html":
                    content = msg.get_content()
                    if isinstance(content, bytes):
                        content = content.decode(errors="replace")
                    html = content
        except Exception as e:
            self.log.exception("Failed to extract body: %s", e)
            return None, None

        return plain, html

    # --- outbound helpers ---

    def _send_simple_mail(self, to: str, subject: str, body: str):
        msg = EmailMessage()
        msg["To"] = to
        msg["Subject"] = subject
        from_addr = self.smtp.cfg.from_address or self.smtp.cfg.username or "no-reply@localhost"
        msg["From"] = from_addr
        msg["Auto-Submitted"] = "auto-generated"
        msg.set_content(body)
        self.smtp.send(msg, to_addrs=[to])

    def _send_help_message(self, list_cfg: ListConfig, recipient: str):
        body = (
            f"This address is a managed mailing list: {list_cfg.name} <{list_cfg.address}>.\n\n"
            "Use one of the following Subject lines:\n"
            "  SUBSCRIBE   - join the list\n"
            "  UNSUBSCRIBE - leave the list\n"
            "  DELETE ME   - remove all your data from this server\n"
            "  INFO        - get info and your current status\n"
            "  [POST] ...  - (admins only) post to the list"
        )
        self._send_simple_mail(
            to=recipient,
            subject=f"[{list_cfg.name}] Command help",
            body=body,
        )


# ----------------- IMAP poller (optional) -----------------


class IMAPPoller:
    """
    Very simple IMAP poller that fetches unseen messages and passes them
    to MailingListServer. In production you might instead integrate with
    your MTA (e.g. piping messages directly to this script).
    """

    def __init__(self, imap_cfg: IMAPConfig, ml_server: MailingListServer):
        self.cfg = imap_cfg
        self.server = ml_server
        self.log = logging.getLogger(__name__)

    def poll_once(self):
        processed = 0
        imap = None
        try:
            if self.cfg.use_tls:
                imap = imaplib.IMAP4_SSL(self.cfg.host, self.cfg.port)
            else:
                imap = imaplib.IMAP4(self.cfg.host, self.cfg.port)
            imap.login(self.cfg.username, self.cfg.password)
            imap.select(self.cfg.mailbox)
            typ, data = imap.search(None, "UNSEEN")
            if typ != "OK":
                self.log.warning("IMAP search failed: %s", typ)
                return processed
            for num in data[0].split():
                typ, msg_data = imap.fetch(num, "(RFC822)")
                if typ != "OK":
                    self.log.warning("IMAP fetch failed for %s", num)
                    continue
                raw = msg_data[0][1]
                try:
                    self.server.process_raw_email(raw)
                    # mark as seen only after successful processing
                    imap.store(num, "+FLAGS", "\\Seen")
                    processed += 1
                except Exception as e:
                    self.log.exception("Failed to process message %s: %s", num, e)
            return processed
        except Exception as e:
            self.log.exception("IMAP poll error: %s", e)
            return processed
        finally:
            if imap is not None:
                try:
                    imap.logout()
                except Exception:
                    self.log.debug("IMAP logout failed", exc_info=True)

    def poll_forever(self, interval_seconds: int, stop_event: threading.Event):
        interval = max(5, int(interval_seconds))
        self.log.info("Starting IMAP poll loop (every %s seconds)", interval)
        while not stop_event.is_set():
            self.poll_once()
            stop_event.wait(interval)


# ----------------- example main -----------------


def main():
    log_level_name = os.environ.get("ML_LOG_LEVEL", "INFO").upper()
    log_level = getattr(logging, log_level_name, logging.INFO)
    logging.basicConfig(level=log_level)
    db_path = os.environ.get("ML_DB_PATH", "mailing_list.db")

    storage = MailingListStorage(db_path)

    # Example: configure one list (will be created if missing)
    list_cfg = ListConfig(
        address=os.environ.get("ML_LIST_ADDRESS", "list@example.com"),
        name=os.environ.get("ML_LIST_NAME", "Example List"),
        footer_text=os.environ.get("ML_LIST_FOOTER", ""),
    )
    list_id = storage.ensure_list(list_cfg)

    # Ensure there is at least one admin (for the first run, override via env)
    initial_admin = os.environ.get("ML_INITIAL_ADMIN")
    if initial_admin:
        storage.subscribe(list_id, initial_admin, make_admin=True)

    smtp_cfg = SMTPConfig(
        host=os.environ.get("ML_SMTP_HOST", "localhost"),
        port=int(os.environ.get("ML_SMTP_PORT", "587")),
        username=os.environ.get("ML_SMTP_USER") or None,
        password=os.environ.get("ML_SMTP_PASS") or None,
        use_tls=os.environ.get("ML_SMTP_TLS", "1") == "1",
        from_address=os.environ.get("ML_SMTP_FROM") or None,
    )
    smtp_client = SMTPClient(smtp_cfg)
    ml_server = MailingListServer(
        storage,
        smtp_client,
        post_from_address=os.environ.get("ML_POST_FROM") or None,
        post_from_name=os.environ.get("ML_POST_FROM_NAME") or None,
        autohelp_unknown=os.environ.get("ML_AUTOHELP_UNKNOWN", "0") == "1",
        max_message_bytes=int(os.environ.get("ML_MAX_MESSAGE_BYTES", str(10 * 1024 * 1024))),
        max_attachment_bytes=int(
            os.environ.get("ML_MAX_ATTACHMENT_BYTES", str(2 * 1024 * 1024))
        ),
        bcc_batch_size=int(os.environ.get("ML_BCC_BATCH_SIZE", "50")),
        echo_sender=os.environ.get("ML_ECHO_SENDER", "1") == "1",
    )

    stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        logging.getLogger(__name__).info("Received signal %s, shutting down.", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    # Optional IMAP polling (enable by setting ML_IMAP_HOST)
    imap_host = os.environ.get("ML_IMAP_HOST")
    if imap_host:
        imap_cfg = IMAPConfig(
            host=imap_host,
            port=int(os.environ.get("ML_IMAP_PORT", "993")),
            username=os.environ.get("ML_IMAP_USER", ""),
            password=os.environ.get("ML_IMAP_PASS", ""),
            mailbox=os.environ.get("ML_IMAP_MAILBOX", "INBOX"),
            use_tls=os.environ.get("ML_IMAP_TLS", "1") == "1",
        )
        poller = IMAPPoller(imap_cfg, ml_server)
        run_once = os.environ.get("ML_IMAP_RUN_ONCE", "0") == "1"
        poll_interval = int(os.environ.get("ML_POLL_INTERVAL", "30"))
        if run_once:
            poller.poll_once()
        else:
            poller.poll_forever(poll_interval, stop_event)
    else:
        print(
            "Mailing list server set up. Configure IMAP env vars to enable polling "
            "or integrate MailingListServer.process_raw_email() with your MTA."
        )


if __name__ == "__main__":
    main()

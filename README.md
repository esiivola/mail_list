# Email Mailing List Server

This service polls an IMAP mailbox for incoming messages addressed to a list address
and forwards approved posts to list members via SMTP. Subscriptions and admin
commands are handled by email subject commands.

Note: This service does **not** run an SMTP server. You still need a mail provider
(or your own MTA) to receive mail for the list address and deliver it to the IMAP
mailbox the service polls.

## Features
- Subscribe/unsubscribe via subject commands
- Admin-only posting to the list
- Footer appended to posts (GDPR-friendly notice + optional custom footer)
- SQLite storage for list members
- Optional IMAP polling loop for standalone operation

## Subject Commands
- `SUBSCRIBE` or `JOIN`
- `UNSUBSCRIBE` or `LEAVE`
- `DELETE ME`
- `INFO`
- `ADMIN ADD someone@example.com`
- `ADMIN REMOVE someone@example.com`
- `[POST] Your subject here` (admins only)

## Configuration (.env)
Copy and edit `.env` with your values:

```
ML_DB_PATH=/data/mailing_list.db
ML_LIST_ADDRESS=list@example.com
ML_LIST_NAME=Example List
ML_LIST_FOOTER=Reply to this email to reach the list admin.
ML_INITIAL_ADMIN=admin@example.com
ML_POST_FROM=list@example.com
ML_POST_FROM_NAME=Example List
ML_ECHO_SENDER=1
ML_AUTOHELP_UNKNOWN=0
ML_MAX_MESSAGE_BYTES=10485760
ML_MAX_ATTACHMENT_BYTES=2097152
ML_BCC_BATCH_SIZE=50

ML_SMTP_HOST=smtp.example.com
ML_SMTP_PORT=587
ML_SMTP_USER=smtp-user@example.com
ML_SMTP_PASS=change-me
ML_SMTP_TLS=1
ML_SMTP_FROM=mailing-list@example.com

ML_IMAP_HOST=imap.example.com
ML_IMAP_PORT=993
ML_IMAP_USER=list@example.com
ML_IMAP_PASS=change-me
ML_IMAP_MAILBOX=INBOX
ML_IMAP_TLS=1
ML_POLL_INTERVAL=30
ML_IMAP_RUN_ONCE=0

ML_LOG_LEVEL=INFO
```

## Best Practices
- Enforce sender authenticity with a mail provider that validates SPF/DKIM/DMARC
  on inbound mail. Without that, anyone can spoof `From` and issue list commands.
- Keep `ML_POST_FROM` set to the list address (DMARC-friendly) and rely on
  `Reply-To` for the original sender.
- Leave `ML_AUTOHELP_UNKNOWN=0` to avoid backscatter; enable only in trusted
  environments.
- Set `ML_MAX_MESSAGE_BYTES` and `ML_MAX_ATTACHMENT_BYTES` to your provider’s
  limits so oversized posts are rejected safely.
- Use `ML_BCC_BATCH_SIZE` for large lists to avoid recipient limits (set to `0`
  to disable batching).
- Set `ML_ECHO_SENDER=0` if you don’t want the sender to receive a copy.

## Run Locally
```
python mailing_list_server.py
```

If `ML_IMAP_HOST` is set, the service runs a polling loop. Use `ML_IMAP_RUN_ONCE=1`
for a single poll (useful for testing).

## Docker
Build and run:
```
docker build -t mailing-list .
docker run --env-file .env -v mailing_list_data:/data --restart unless-stopped mailing-list
```

Or with Docker Compose:
```
docker compose up -d --build
```

### Crash Recovery
The provided `docker-compose.yml` uses `restart: unless-stopped` so the container
will restart automatically after crashes or reboots.

## Notes
- The SQLite database lives at `ML_DB_PATH` (default `mailing_list.db`). Use a
  Docker volume or bind mount to persist it.
- Outbound posts allow plain text/HTML bodies and PDF/calendar attachments only.
- The code file is `mailing_list_server.py` (not `mailing_list_service.py`).

## Mail Delivery Options
You need **one** of the following for inbound mail:
1. IMAP mailbox (recommended): configure your mail provider to receive mail for
   `ML_LIST_ADDRESS`, and set the IMAP environment variables.
2. MTA piping: deliver raw messages to this script and call
   `MailingListServer.process_raw_email()` (requires MTA integration).

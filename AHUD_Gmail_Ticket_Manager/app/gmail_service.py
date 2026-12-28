
import base64
import random
import time

from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from .settings import settings


SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

MAX_RETRIES = 6
REQUEST_DELAY_SECONDS = 1


def gmail_service():
    token_path = Path(settings.gmail_token_file)
    creds = None

    if token_path.exists():
        creds = Credentials.from_authorized_user_file(
            str(token_path), SCOPES
        )

    if not creds or not creds.valid:

        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())

        else:
            cred_file = Path(settings.gmail_credentials_file)

            if not cred_file.exists():
                raise RuntimeError(
                    f"Gmail OAuth credentials file not found: {cred_file}"
                )

            flow = InstalledAppFlow.from_client_secrets_file(
                str(cred_file), SCOPES
            )

            creds = flow.run_local_server(port=0)

        token_path.write_text(
            creds.to_json(),
            encoding="utf-8"
        )

    return build(
        "gmail",
        "v1",
        credentials=creds,
        cache_discovery=False
    )


def execute_with_retry(request):
    """
    Execute Gmail API requests with exponential backoff
    for temporary quota and rate-limit errors.
    """

    for attempt in range(MAX_RETRIES + 1):

        try:
            return request.execute()

        except HttpError as error:

            status = getattr(error.resp, "status", None)

            if status not in (403, 429):
                raise

            error_text = str(error).lower()

            retryable = any(
                keyword in error_text
                for keyword in (
                    "ratelimitexceeded",
                    "userratelimitexceeded",
                    "quotaexceeded",
                    "quota exceeded",
                    "rate limit"
                )
            )

            if not retryable or attempt >= MAX_RETRIES:
                raise

            wait_seconds = min(
                60,
                (2 ** attempt) + random.uniform(0, 1)
            )

            print(
                f"Gmail quota limit reached. "
                f"Retrying in {wait_seconds:.1f} seconds..."
            )

            time.sleep(wait_seconds)


def _decode(data):
    if not data:
        return ""

    raw = base64.urlsafe_b64decode(
        data + "=" * (-len(data) % 4)
    )

    return raw.decode(
        "utf-8",
        errors="replace"
    )


def _body(payload):

    plain = []

    def walk(part):

        mime = part.get("mimeType", "")
        data = part.get("body", {}).get("data")

        if mime == "text/plain" and data:
            plain.append(_decode(data))

        for child in part.get("parts", []) or []:
            walk(child)

    walk(payload)

    if plain:
        return "\n".join(plain)

    data = payload.get("body", {}).get("data")

    return _decode(data) if data else ""


def _emit_progress(progress_callback, processed, total, message):
    if not progress_callback:
        return
    try:
        progress_callback(processed, total, message)
    except Exception:
        # Progress reporting must never interrupt Gmail synchronization.
        pass


def fetch_messages(progress_callback=None):

    service = gmail_service()

    _emit_progress(progress_callback, 0, None, "Listing Gmail threads…")

    result = execute_with_retry(
        service.users().messages().list(
            userId="me",
            q=settings.gmail_query,
            maxResults=settings.gmail_max_results
        )
    )

    thread_ids = list(
        dict.fromkeys(
            item["threadId"]
            for item in result.get("messages", [])
        )
    )

    total_threads = len(thread_ids)
    _emit_progress(
        progress_callback,
        0,
        total_threads,
        f"Found {total_threads} thread(s) to inspect."
    )

    cutoff = (
        datetime.now(timezone.utc)
        - timedelta(days=settings.gmail_lookback_days)
    )

    out = []

    for index, thread_id in enumerate(thread_ids):

        if index > 0:
            time.sleep(REQUEST_DELAY_SECONDS)

        thread = execute_with_retry(
            service.users().threads().get(
                userId="me",
                id=thread_id,
                format="full"
            )
        )

        thread_messages = thread.get("messages", [])

        parsed = []

        for msg in thread_messages:

            headers = {
                h["name"].lower(): h["value"]
                for h in msg.get("payload", {}).get("headers", [])
            }

            try:
                received = parsedate_to_datetime(
                    headers.get("date", "")
                )

                if received.tzinfo is None:
                    received = received.replace(
                        tzinfo=timezone.utc
                    )

            except Exception:
                received = datetime.fromtimestamp(
                    int(msg.get("internalDate", 0)) / 1000,
                    timezone.utc
                )

            parsed.append({
                "id": msg["id"],
                "threadId": msg["threadId"],
                "subject": headers.get(
                    "subject", "(no subject)"
                ),
                "from": headers.get("from", ""),
                "to": headers.get("to", ""),
                "date": received.isoformat(),
                "body": _body(
                    msg.get("payload", {})
                ),
                "snippet": msg.get("snippet", ""),
                "labelIds": msg.get("labelIds", []),
                "raw_headers": headers
            })

        parsed.sort(
            key=lambda x: x["date"]
        )

        # Ignore old conversations even if a recent reply
        # caused the conversation to appear in Gmail search.
        if parsed:
            first_message_date = datetime.fromisoformat(
                parsed[0]["date"]
            )
            if first_message_date >= cutoff:
                out.extend(parsed)

        _emit_progress(
            progress_callback,
            index + 1,
            total_threads,
            f"Fetched {index + 1} of {total_threads} thread(s)…"
        )

    return out

"""Keep personal data out of log lines and error records.

Log output goes to Render's log store (and, as breadcrumbs, to Sentry), where nobody
needs a user's address or a query string. Installed once, at the top of `main.py`, as
a log-record factory, so it applies to every logger — ours, uvicorn's, libraries' — and
to every consumer of the record, including Sentry's logging integration, which reads
records before any handler (and so any handler filter) sees them.

- Messages and tracebacks go through `scrub_text`, which the `error_logs` and `api_logs`
  tables and the Sentry hooks (`core/sentry.py`) use too.
- uvicorn access lines keep the path and query parameter names, but only the values of
  `SAFE_QUERY_KEYS`. Others carry one-time tokens (`/auth/verify-email?token=`) and
  free text (journal search, which can be health terms; admin user search by email).

This catches the shapes below, not health content as such: a filename, a transcript or a
model's reply looks like any other text. Never put those in a log message; log the
record's ID, a length or a type.
"""

import logging
import re
import traceback
from urllib.parse import parse_qsl, urlencode

# The local part is bounded (64 is the longest one allowed) so that a long run of these
# characters with no @ after it costs one short look per position.
_EMAIL = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{0,63}@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})")

# Values that are counts, dates, flags, IDs or fixed categories.
SAFE_QUERY_KEYS = frozenset({
    "limit", "offset", "page", "days", "before_id",
    "user_date", "date", "start_date", "end_date",
    "background", "skip_journal_synthesis", "include_recipients",
    "category", "session_id",
})

REDACTED = "[redacted]"

_installed = False


def mask_emails(text: str) -> str:
    if "@" not in text:
        return text
    return _EMAIL.sub(r"\1***@\2", text)


# What ends a URL in running text (JSON and Python reprs included).
_URL_END = re.compile(r"[\s\"'<>\\]")


def _reduce_urls(text: str) -> str:
    """Drop the query and fragment of every URL, and the whole path of an S3 one.

    Presigned links carry their signature in the query, and older recordings' object keys
    end in the uploaded file's name.
    """
    if "://" not in text:
        return text
    out, pos = [], 0
    while (scheme := text.find("://", pos)) != -1:
        start = scheme + 3
        ending = _URL_END.search(text, start)
        end = ending.start() if ending else len(text)
        url = text[start:end]
        host = url.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        out.append(text[pos:start])
        if host.split(":", 1)[0].lower().endswith(".amazonaws.com"):
            out.append(host if host == url else f"{host}/{REDACTED}")
        else:
            kept = url.split("?", 1)[0].split("#", 1)[0]
            out.append(kept if kept == url else f"{kept}?{REDACTED}")
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _cut(text: str, start: str, ends: tuple) -> str:
    """Replace what follows each `start` with `[redacted]`, up to the nearest of `ends`
    (or the end of the text)."""
    if start not in text:
        return text
    out, pos = [], 0
    # Where each end marker comes next. Looked up again only once passed, and never after
    # it has run out, so repeated starts don't rescan the rest of the text.
    upcoming = {end: 0 for end in ends}
    while (found := text.find(start, pos)) != -1:
        begin = found + len(start)
        for end, at in upcoming.items():
            if at is not None and at < begin:
                at = text.find(end, begin)
                upcoming[end] = at if at != -1 else None
        stop = min((at for at in upcoming.values() if at is not None), default=len(text))
        out.append(text[pos:begin])
        out.append(REDACTED)
        pos = stop
    out.append(text[pos:])
    return "".join(out)


# Where a database error's own text ends: SQLAlchemy's statement (its bound values are
# already hidden, see core/database.py) or the next exception of a chained traceback.
_DB_ERROR_ENDS = (
    "\n[SQL:",
    "\n\nThe above exception was the direct cause",
    "\n\nDuring handling of the above exception",
)
# "LINE 1: INSERT INTO … VALUES ('…": psycopg2 sends values inside the statement, so
# Postgres quotes them back.
_SQL_EXCERPT = re.compile(r"^(LINE \d{1,6}:).*$", re.MULTILINE)


def scrub_text(text):
    """Remove the personal data that messages and tracebacks are known to pick up.

    - email addresses keep their first character and domain: `r***@example.com`
    - URLs lose their query (presigned S3 links lose their path too)
    - Postgres errors lose the row, key or value they quote, and the SQL excerpt
    - Pydantic errors lose the rejected input

    Every step reads the text once, so a long message can't make logging slow.
    """
    if not isinstance(text, str) or not text:
        return text
    text = _cut(text, "DETAIL:", _DB_ERROR_ENDS)
    for quoted in ('invalid input syntax for ', 'invalid input value for ', ' out of range: "'):
        text = _cut(text, quoted, ("\nLINE ",) + _DB_ERROR_ENDS)
    if "LINE " in text:
        text = _SQL_EXCERPT.sub(rf"\1 {REDACTED}", text)
    text = _cut(text, "input_value=", (", input_type=", "\n"))
    return mask_emails(_reduce_urls(text))


def redact_query(path: str) -> str:
    """`/path?token=abc&limit=20` → `/path?token=[redacted]&limit=20`."""
    path, sep, query = path.partition("?")
    if not sep:
        return path
    pairs = [
        (key, value if key in SAFE_QUERY_KEYS else REDACTED)
        for key, value in parse_qsl(query, keep_blank_values=True)
    ]
    return f"{path}?{urlencode(pairs, safe='[]')}"


def _redact(record: logging.LogRecord) -> None:
    # uvicorn's AccessFormatter unpacks exactly these five args, so keep the shape.
    if record.name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) == 5:
        args = list(record.args)
        args[2] = redact_query(str(args[2]))
        record.args = tuple(args)
        return
    message = record.getMessage()
    scrubbed = scrub_text(message)
    if scrubbed != message:
        record.msg, record.args = scrubbed, None
    if record.exc_info and record.exc_info[0] is not None:
        # Formatters print `exc_text` when it is already set, so the exception's own
        # message goes through the same rules as ours.
        record.exc_text = scrub_text("".join(traceback.format_exception(*record.exc_info)).rstrip("\n"))


def install_log_redaction() -> None:
    global _installed
    if _installed:
        return
    _installed = True
    make_record = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = make_record(*args, **kwargs)
        try:
            _redact(record)
        except Exception:
            # A message whose args don't format fails the same way in the handler,
            # which reports it; never let redaction raise into the caller.
            pass
        return record

    logging.setLogRecordFactory(factory)

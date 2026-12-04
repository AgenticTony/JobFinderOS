"""Sentry telemetry — GATED and PII-scrubbed (WO-05 / F7).

F7: the integration captures REQUEST BODIES — on this API that means CV
text, cover letters and profile data. Initialization is a no-op without
SENTRY_DSN, and every event passes scrub_pii() which drops request
bodies entirely and redacts the fields that carry personal data. Run
Sentry in the EU region when the DSN is created (matches the residency
posture; Mistral runs Sentry in the EEA for the same reason).

sentry-scrub-addresses: name-level redaction cannot see an email
address riding inside an outgoing URL. Resend's Contacts API puts the
address in the URL itself (DELETE /contacts/{email},
GET /contacts?email={email} with httpx percent-encoding the @ as %40),
and sentry-sdk's HttpxIntegration copies that URL into breadcrumb data
(url / http.query / http.fragment) and span descriptions, while the
LoggingIntegration turns any ERROR log record that interpolates an
address into an event. Both hooks below therefore mask every email
address — literal and percent-encoded — with one fixed token.
"""

import logging
import urllib.parse

logger = logging.getLogger(__name__)

# Keys whose VALUES are personal data (CVs, letters, profiles, drafts).
# Redaction is by field NAME, recursively, plus bodies dropped whole.
_PII_KEYS = {
    "cv_text", "tailored_cv", "cover_letter", "changes_summary",
    "reasoning", "matched_skills", "missing_skills", "transferable_skills",
    "cover_note", "profile_context", "job_description", "cv_file_path",
    "ai_summary", "recent_roles", "skills", "search_queries",
    # identity fields (reviewer probe: full_name left the machine)
    "full_name", "email", "phone", "location", "preferred_locations",
    "display_name", "username",
}

# ---------------------------------------------------------------------------
# Email-address masking
#
# An address is a local part, then '@' or its percent-encoding '%40',
# then a domain. Local-part atoms: ASCII letters, digits, the RFC 5322
# atext punctuation, non-ASCII letters and %XX percent-escapes (so the
# whole address matches whether it is literal or httpx-encoded —
# user%2Bjobs%40example.se, j%C3%B6ran%40example.se). Domain labels are
# ASCII letters, digits, hyphens, non-ASCII letters and %XX escapes,
# dot-separated.
#
# The whole address — local part, separator and domain — is replaced by
# exactly one EMAIL_MASK token; everything around it is kept.
#
# Implementation note: this is a hand-rolled single-pass scanner, not a
# regex with quantifiers, and it is linear by construction — the run
# start before a separator is remembered (never re-scanned), a '%40'
# that does not complete an address is simply consumed as an atom, and
# the domain probe that follows a separator stops at the first
# non-label character, so no separator's scan ever re-crosses territory
# another separator scanned. before_send / before_send_transaction run
# synchronously on the thread that captured the event, so a
# backtracking match here would stall that request (a naive
# local-part-then-'@' regex goes quadratic on base64/JWT-shaped text).
# ---------------------------------------------------------------------------

EMAIL_MASK = "[email masked]"

_LOCAL_ATOM_ASCII = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "abcdefghijklmnopqrstuvwxyz"
    "0123456789"
    "._+-!#$&'*/=?^`{|}~"
)
_LABEL_ASCII = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "abcdefghijklmnopqrstuvwxyz"
    "0123456789-"
)
_HEX = frozenset("0123456789abcdefABCDEF")


def _local_atom_len(text, i, n):
    """Length (0/1/3) of the local-part atom starting at text[i]."""
    c = text[i]
    if c == "%":
        return 3 if i + 2 < n and text[i + 1] in _HEX and text[i + 2] in _HEX else 0
    if c in _LOCAL_ATOM_ASCII or (not c.isascii() and c.isalpha()):
        return 1
    return 0


def _label_run(text, i, n):
    """End index of the maximal domain-label run starting at text[i]."""
    j = i
    while j < n:
        c = text[j]
        if c == "%":
            if j + 2 < n and text[j + 1] in _HEX and text[j + 2] in _HEX:
                j += 3
                continue
            return j
        if c in _LABEL_ASCII or (not c.isascii() and c.isalpha()):
            j += 1
            continue
        return j
    return j


def _domain_end(text, i, n):
    """End index of the domain starting at text[i], or i if none does
    (one or more dot-separated non-empty labels)."""
    j = _label_run(text, i, n)
    if j == i:
        return i
    while j < n and text[j] == ".":
        k = _label_run(text, j + 1, n)
        if k == j + 1:
            break
        j = k
    return j


def mask_addresses(text):
    """Mask every email address in FREE TEXT (log lines, messages,
    exception values): the whole atom run around each separator is the
    address and becomes one EMAIL_MASK token. Strings without an
    address are returned unchanged."""
    out = []
    copied = 0        # text[:copied] is already flushed to out
    run_start = None  # where the current local-atom run began
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "@" or (c == "%" and text.startswith("%40", i)):
            step = 1 if c == "@" else 3
            if run_start is not None:
                d = _domain_end(text, i + step, n)
                if d > i + step:
                    out.append(text[copied:run_start])
                    out.append(EMAIL_MASK)
                    copied = i = d
                    run_start = None
                    continue
            if c == "%":
                # a '%40' with no address after it is just an atom
                if run_start is None:
                    run_start = i
                i += 3
            else:
                run_start = None  # '@' is never a local atom
                i += 1
        else:
            atom = _local_atom_len(text, i, n)
            if atom:
                if run_start is None:
                    run_start = i
                i += atom
            else:
                run_start = None
                i += 1
    if not out:
        return text
    out.append(text[copied:])
    return "".join(out)


def _mask_query(query):
    """Mask a query string by component: split on '&', then each pair
    at its FIRST '=', so parameter names (unless they themselves carry
    an address — fail-safe) and separators survive while the VALUE
    keeps any '/' or later '=' of its own local part and is masked
    whole."""
    parts = []
    for pair in query.split("&"):
        name, eq, value = pair.partition("=")
        parts.append(mask_addresses(name) + eq + mask_addresses(value))
    return "&".join(parts)


def mask_url_addresses(value):
    """Mask a URL by component with urllib.parse.urlsplit: the scheme
    and network location are never masked; each path segment, each
    query parameter and the fragment are masked as free text and
    rejoined in their original order. Values without an address are
    returned byte for byte."""
    try:
        parts = urllib.parse.urlsplit(value)
    except ValueError:  # e.g. unmatched '[' — degrade to free text
        return mask_addresses(value)
    path = "/".join(mask_addresses(seg) for seg in parts.path.split("/"))
    query = _mask_query(parts.query)
    fragment = mask_addresses(parts.fragment)
    if path == parts.path and query == parts.query and fragment == parts.fragment:
        return value
    out = ""
    if parts.scheme:
        out += parts.scheme + ":"
    if parts.netloc:
        out += "//" + parts.netloc
    elif parts.scheme and value.startswith("//", len(parts.scheme) + 1):
        out += "//"
    out += path
    # Separator PRESENCE is read off the original value, the way
    # urlsplit split it (first '#', then the first '?' before it): a
    # present-but-empty query or fragment keeps its separator, an
    # absent one is not invented — separators are kept byte for byte.
    hash_at = value.find("#")
    if "?" in (value if hash_at < 0 else value[:hash_at]):
        out += "?" + query
    if hash_at >= 0:
        out += "#" + fragment
    return out


def _mask_span_description(description):
    """HttpxIntegration names spans '<METHOD> <url>': keep the method,
    mask the URL part by component; anything else is free text."""
    head, sep, tail = description.partition(" ")
    if sep and "://" in tail:
        return mask_addresses(head) + sep + mask_url_addresses(tail)
    if "://" in description:
        return mask_url_addresses(description)
    return mask_addresses(description)


def _mask_string(value, key=None):
    """One string under key: URL-component masking for url/http.query/
    http.fragment values wherever they sit, free-text masking else. A
    'url' value is a full URL (urlsplit); an 'http.query' value is the
    bare query string; a fragment is masked whole as free text."""
    if key == "url":
        return mask_url_addresses(value)
    if key == "http.query":
        return _mask_query(value)
    return mask_addresses(value)


def _mask_tree(obj, key=None):
    """Recursively mask every string in dicts/lists (logentry params,
    span data): addresses only — no key redaction, no truncation."""
    if isinstance(obj, dict):
        return {k: _mask_tree(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask_tree(x, key) for x in obj]
    if isinstance(obj, str):
        return _mask_string(obj, key)
    return obj


def scrub_pii(event, hint=None):
    """Sentry before_send: drop request/response bodies entirely,
    redact known PII-carrying fields recursively, and mask every email
    address — in breadcrumb data (both the {'values': [...]} shape
    sentry-sdk 2.68.1 hands over and a bare list), the event message,
    the logentry (message/formatted/params), exception values, frame
    source-context lines and extra."""
    for pocket in ("request", "response"):
        body = (event.get(pocket) or {})
        for k in ("data", "body", "cookies", "query_string"):
            if k in body:
                body[k] = "[redacted]"
    extra = event.get("extra")
    if isinstance(extra, dict):
        event["extra"] = _redact(extra)

    message = event.get("message")
    if isinstance(message, str):
        event["message"] = mask_addresses(message)
    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        for k in ("message", "formatted"):
            v = logentry.get(k)
            if isinstance(v, str):
                logentry[k] = mask_addresses(v)
        if "params" in logentry:
            logentry["params"] = _mask_tree(logentry["params"])
    exceptions = event.get("exception")
    if isinstance(exceptions, dict):
        for exc in exceptions.get("values") or []:
            if isinstance(exc, dict) and isinstance(exc.get("value"), str):
                exc["value"] = mask_addresses(exc["value"])

    # Breadcrumbs carry LOG MESSAGES — httpx/uvicorn logs include request
    # payloads; a reviewer probe showed cv_text riding through them.
    # sentry-sdk 2.68.1 (scope.py) hands them as {'values': [...]}; the
    # bare-list shape is kept working so legacy events scrub too.
    crumbs = event.get("breadcrumbs")
    if isinstance(crumbs, dict) and isinstance(crumbs.get("values"), list):
        crumbs = crumbs["values"]
    if isinstance(crumbs, list):
        for c in crumbs:
            if not isinstance(c, dict):
                continue
            if "message" in c:
                c["message"] = _redact(c["message"]) if isinstance(c["message"], dict) \
                    else "[redacted message]"
            # DATA is the field integrations actually populate
            # (logging.py:378 puts every log record's extra here) — it
            # bypassed name-redaction AND the truncation cap until now.
            # A dict as usual; a list of values is masked the same way
            # ("data string values, recursively").
            data = c.get("data")
            if isinstance(data, (dict, list)):
                c["data"] = _redact(data)

    def _redact_frames(frames):
        for f in frames or []:
            if not isinstance(f, dict):
                continue
            vars_ = f.get("vars")
            if isinstance(vars_, dict):
                f["vars"] = _redact(vars_)
            # source-context lines can embed address literals verbatim
            for k in ("context_line", "pre_context", "post_context"):
                if k in f:
                    f[k] = _mask_tree(f[k])

    try:
        _redact_frames(event["exception"]["values"][-1]["stacktrace"]["frames"])
        for exc in event.get("exception", {}).get("values", []):
            _redact_frames((exc.get("stacktrace") or {}).get("frames"))
    except (KeyError, TypeError):
        pass
    return event


def scrub_transaction(event, hint=None):
    """Sentry before_send_transaction: performance events carry the
    same addresses (HttpxIntegration names each http.client span
    '<METHOD> <url>' and sets span data url / http.query /
    http.fragment). Masks the transaction name, every span description
    and every string in span data; drops no span, changes no other
    field."""
    name = event.get("transaction")
    if isinstance(name, str):
        event["transaction"] = mask_addresses(name)
    for span in event.get("spans") or []:
        if not isinstance(span, dict):
            continue
        description = span.get("description")
        if isinstance(description, str):
            span["description"] = _mask_span_description(description)
        if isinstance(span.get("data"), dict):
            span["data"] = _mask_tree(span["data"])
    return event


def _redact(obj, key=None):
    """Key-name redaction (existing behaviour) + address masking + the
    2000-character cap. Masking runs BEFORE the cap so truncation can
    never leave a fragment of an address behind."""
    if isinstance(obj, dict):
        return {k: ("[redacted]" if k in _PII_KEYS else _redact(v, k))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(x, key) for x in obj]
    if isinstance(obj, str):
        masked = _mask_string(obj, key)
        if len(masked) > 2000:
            return masked[:2000] + "…[truncated]"  # CV-sized strings never leave
        return masked
    return obj


def init_sentry() -> None:
    """Initialize Sentry only when SENTRY_DSN is set; no-op otherwise.
    PII scrubbing applies unconditionally when enabled."""
    from app.core.config import settings

    dsn = getattr(settings, "SENTRY_DSN", "") or ""
    if not dsn:
        logger.info("Sentry disabled (no SENTRY_DSN) — WO-05 telemetry off")
        return
    import sentry_sdk

    sentry_sdk.init(
        dsn=dsn,
        # COLLECTION-POINT fix (review r2): frame locals carry CV text
        # under arbitrary names (user_message, raw, result_text…) — name
        # redaction cannot enumerate them. Never collect them at all.
        include_local_variables=False,
        # EU region: create the project on sentry.io's EU data residency
        # (de.sentry.io / eu endpoints) — same posture as the AI residency
        # decision. The DSN encodes the region.
        before_send=scrub_pii,
        # transactions (traces_sample_rate=0.1) are events too — the
        # http.client spans carry the same address-bearing URLs
        before_send_transaction=scrub_transaction,
        traces_sample_rate=0.1,
        send_default_pii=False,  # never send user PII headers/ips
        environment=getattr(settings, "ENVIRONMENT", "development"),
    )
    logger.info("Sentry initialized (PII-scrubbed, send_default_pii=False)")

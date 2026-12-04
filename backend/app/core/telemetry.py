"""Sentry telemetry — GATED and PII-scrubbed (WO-05 / F7).

F7: the integration captures REQUEST BODIES — on this API that means CV
text, cover letters and profile data. Initialization is a no-op without
SENTRY_DSN, and every event passes scrub_pii() which drops request
bodies entirely and redacts the fields that carry personal data. Run
Sentry in the EU region when the DSN is created (matches the residency
posture; Mistral runs Sentry in the EEA for the same reason).

Outgoing URLs carry EMAIL ADDRESSES — Resend's Contacts API puts the
address in the URL itself (DELETE /contacts/{email},
GET /contacts?email={email}) and sentry-sdk's HttpxIntegration copies
that URL into http breadcrumbs and http.client spans, while the
LoggingIntegration turns ERROR log records into events whose text
carries the interpolated message. scrub_pii()/scrub_transaction()
therefore mask every address, literal or httpx-percent-encoded, with
one fixed token: the breadcrumb still says which call was made, but
never who it was about.
"""

import logging
import re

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

# The one fixed token an entire masked address becomes — it contains no
# '@' and no '%40', so nothing of the address survives it.
_EMAIL_MASK = "[email masked]"

# An address is a local part, then '@' or its percent-encoding '%40',
# then a domain. The local part is RFC atext — letters, digits and
# . _ + - ! # $ & ' * / = ? ^ ` { | } ~ — plus non-ASCII letters and %XX
# escapes, so httpx's query encoding of a plus tag
# (user%2Bjobs%40example.se) or a non-ASCII local part
# (j%C3%B6ran%40example.se) is one address, not fragments. The domain is
# dot-separated labels of letters, digits, hyphens, non-ASCII letters or
# %XX escapes.
_LOCAL_ATOM_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    "._+-!#$&'*/=?^`{|}~"
)
_HEXDIGITS = frozenset("0123456789abcdefABCDEF")
_LABEL_ATOM = r"(?:[A-Za-z0-9\-]|[^\x00-\x7f]|%[0-9a-fA-F]{2})"
_DOMAIN_RE = re.compile(_LABEL_ATOM + r"+(?:\." + _LABEL_ATOM + r"+)*")
_SEPARATOR_RE = re.compile(r"@|%40")

# Keys whose string values are URLs/query strings (HttpxIntegration's
# breadcrumb and span data). They are masked in URL CONTEXT: the left
# boundary of the mask respects scheme/host/path/query structure, so
# "which call was made" survives. Every other string is FREE TEXT: the
# whole atom run is the local part, so an address whose local part
# carries atext URL delimiters ('john/doe@…', 'q?a=b#c&d@…') is masked
# whole — the grammar has no hole there.
_URL_CONTEXT_KEYS = frozenset({"url", "http.query", "http.fragment"})


def _is_local_atom(text, i):
    """Is text[i] part of a local-atom run? % counts only as a %XX escape
    (checked against the two characters AFTER it, which a backward scan
    has not yet ruled on — they are re-checked on their own step)."""
    c = text[i]
    if c in _LOCAL_ATOM_CHARS or c >= "\x80":
        return True
    return (c == "%" and i + 2 < len(text)
            and text[i + 1] in _HEXDIGITS and text[i + 2] in _HEXDIGITS)


def _address_start(text, run_start, sep, url):
    """Left boundary of the address inside the atom run [run_start, sep).

    Free text: the run IS the local part. URL context: the run is the
    whole URL fused into one atom run (…api.resend.com/contacts?email=…)
    — move the boundary past that structure so scheme, host, path
    segments that are not the address and the other query parameters
    survive: past the last '/', '?' or '#' that follows a dotted
    authority, then past the last '&' and the first '=' after it (the
    parameter carrying the address keeps its name)."""
    if not url:
        return run_start
    run = text[run_start:sep]
    b = has_dot = 0
    for i, c in enumerate(run):
        if c in "/?#" and has_dot:
            b = i + 1
        elif c == ".":
            has_dot = True
    seg = run[b:]
    g = seg.rfind("&")
    if g >= 0:
        b += g + 1
        seg = seg[g + 1:]
    e = seg.find("=")
    if e >= 0:
        b += e + 1
    return run_start + b


def _mask_addresses(text, url=False):
    """Replace every address in text (literal and %40 forms) with the one
    mask. A linear scanner, not one regex: each separator is located by
    stepping forward, the local part is the atom run ending there
    (scanned backward, amortised — each character is crossed at most
    once via the [floor, ceiling) verified-run cache), and the domain is
    matched from the separator. The regex this replaces restarted its
    greedy local part from every position and backtracked quadratically
    (measured 32k chars ≈ 32 s) — before_send runs synchronously on the
    capturing thread, so an ERROR record carrying a base64/JWT blob next
    to an address stalled the request handler."""
    if "@" not in text and "%40" not in text:
        return text
    out = []
    copied = 0              # text[:copied] is already emitted
    at = 0                  # separator search resumes here
    floor = ceiling = -1    # [floor, ceiling) is verified atom territory
    while True:
        m = _SEPARATOR_RE.search(text, at)
        if m is None:
            break
        sep, sep_end = m.start(), m.end()
        domain = _DOMAIN_RE.match(text, sep_end)
        if domain is None:
            at = sep_end    # no domain label after the separator: not one
            continue
        i = sep
        while i > copied:
            j = i - 1
            if floor <= j < ceiling:
                i = floor   # verified territory: the run starts at floor
                break
            if not _is_local_atom(text, j):
                break
            i = j
        floor, ceiling = i, sep
        if i == sep:
            at = sep_end    # no local part at all
            continue
        start = _address_start(text, i, sep, url)
        if start >= sep:
            at = sep_end    # URL structure consumed the run: no address
            continue
        out.append(text[copied:start])
        out.append(_EMAIL_MASK)
        copied = at = domain.end()
        floor = ceiling = -1   # everything left of copied is emitted
    out.append(text[copied:])
    return "".join(out)


def _mask_deep(obj):
    """Mask addresses in every string, recursively; touch nothing else.
    URL/query keys are masked in URL context (structure kept), other
    strings as free text (whole atom run)."""
    if isinstance(obj, str):
        return _mask_addresses(obj)
    if isinstance(obj, dict):
        return {k: (_mask_addresses(v, url=True)
                    if isinstance(v, str) and k in _URL_CONTEXT_KEYS
                    else _mask_deep(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask_deep(v) for v in obj]
    return obj


def scrub_pii(event, hint=None):
    """Sentry before_send: drop request/response bodies entirely,
    redact known PII-carrying fields recursively, and mask every email
    address (url, http.query, log text, extra) with one fixed token."""
    for pocket in ("request", "response"):
        body = (event.get(pocket) or {})
        for k in ("data", "body", "cookies", "query_string"):
            if k in body:
                body[k] = "[redacted]"
    extra = event.get("extra")
    if isinstance(extra, dict):
        event["extra"] = _redact(extra)
    # The event's own text: the LoggingIntegration (event_level=ERROR)
    # turns every ERROR-or-higher record into an event whose message and
    # logentry carry the interpolated text and raw args.
    if isinstance(event.get("message"), str):
        event["message"] = _mask_addresses(event["message"])
    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        for k in ("message", "formatted"):
            if isinstance(logentry.get(k), str):
                logentry[k] = _mask_addresses(logentry[k])
        if "params" in logentry:
            logentry["params"] = _mask_deep(logentry["params"])
    exception = event.get("exception")
    if isinstance(exception, dict):
        for exc in exception.get("values") or []:
            if isinstance(exc, dict) and isinstance(exc.get("value"), str):
                exc["value"] = _mask_addresses(exc["value"])
    # Breadcrumbs carry LOG MESSAGES — httpx/uvicorn logs include request
    # payloads; a reviewer probe showed cv_text riding through them.
    # sentry-sdk 2.68.1 hands them over as {'values': [...]} (scope.py
    # _apply_breadcrumbs_to_event) — scrub BOTH that shape and a bare
    # list, in place, keeping the shape we were given.
    crumbs = event.get("breadcrumbs")
    values = crumbs.get("values") if isinstance(crumbs, dict) else crumbs
    if isinstance(values, list):
        for c in values:
            if not isinstance(c, dict):
                continue
            if "message" in c:
                c["message"] = _redact(c["message"]) if isinstance(c["message"], dict) \
                    else "[redacted message]"
            # DATA is the field integrations actually populate
            # (logging.py:378 puts every log record's extra here) — it
            # bypassed name-redaction AND the truncation cap until now;
            # HttpxIntegration puts the request URL in data['url'] and
            # data['http.query'], which is where the address rides
            # (those keys are masked in URL context: structure kept)
            if isinstance(c.get("data"), dict):
                c["data"] = _redact(c["data"])

    def _redact_frames(frames):
        for f in frames or []:
            vars_ = f.get("vars")
            if isinstance(vars_, dict):
                f["vars"] = _redact(vars_)

    try:
        _redact_frames(event["exception"]["values"][-1]["stacktrace"]["frames"])
        for exc in event.get("exception", {}).get("values", []):
            _redact_frames((exc.get("stacktrace") or {}).get("frames"))
    except (KeyError, TypeError):
        pass
    return event


def _redact(obj, url_context=False):
    if isinstance(obj, dict):
        return {k: ("[redacted]" if k in _PII_KEYS
                    else _redact(v, url_context=k in _URL_CONTEXT_KEYS))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(x, url_context) for x in obj]
    if isinstance(obj, str):
        # mask FIRST, then cap — truncation can never leave a fragment
        # of an address straddling the 2000-character boundary
        masked = _mask_addresses(obj, url=url_context)
        if len(masked) > 2000:
            return masked[:2000] + "…[truncated]"  # CV-sized strings never leave
        return masked
    return obj


def scrub_transaction(event, hint=None):
    """Sentry before_send_transaction: mask addresses in the transaction
    name, in every span's description and in every span data string,
    recursively. HttpxIntegration names each http.client span
    '<METHOD> <url>' and sets span data url/http.query — the same
    Resend URLs as the breadcrumbs, so names and descriptions are masked
    in URL context (structure kept) and span data per key. Masks only
    addresses: no span is dropped, no other field is changed."""
    name = event.get("transaction")
    if isinstance(name, str):
        event["transaction"] = _mask_addresses(name, url=True)
    spans = event.get("spans")
    if isinstance(spans, list):
        for span in spans:
            if not isinstance(span, dict):
                continue
            description = span.get("description")
            if isinstance(description, str):
                span["description"] = _mask_addresses(description, url=True)
            if "data" in span:
                span["data"] = _mask_deep(span["data"])
    return event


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
        # transactions (sampled at 0.1) carry the same URLs in their
        # spans — scrub them too, or the address rides the performance
        # stream instead of the error stream
        before_send_transaction=scrub_transaction,
        traces_sample_rate=0.1,
        send_default_pii=False,  # never send user PII headers/ips
        environment=getattr(settings, "ENVIRONMENT", "development"),
    )
    logger.info("Sentry initialized (PII-scrubbed, send_default_pii=False)")

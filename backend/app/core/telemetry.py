"""Sentry telemetry — GATED and PII-scrubbed (WO-05 / F7).

F7: the integration captures REQUEST BODIES — on this API that means CV
text, cover letters and profile data. Initialization is a no-op without
SENTRY_DSN, and every event passes scrub_pii() which drops request
bodies entirely and redacts the fields that carry personal data. Run
Sentry in the EU region when the DSN is created (matches the residency
posture; Mistral runs Sentry in the EEA for the same reason).

Email addresses in URLs: Resend's Contacts API puts the address in the
URL itself (DELETE /contacts/{email}, GET /contacts?email={email}) and
sentry-sdk's HttpxIntegration copies that URL — verbatim — into
breadcrumb data, span data and span descriptions, so key-name redaction
never saw it. Every string bound for Sentry is therefore run through
_mask_addresses() first; url/http.query/http.fragment values are masked
by COMPONENT so the breadcrumb still says which call was made.

Incoming requests: the ASGI/Starlette integration attaches the request —
url, query string, headers, cookies and the PARSED JSON BODY — to the
transaction it samples for the call and to every error event raised
inside it (its event processors run for transactions too). Both hooks
therefore run _scrub_http_exchange(): the body-ish fields are dropped
wholesale, the url is masked by component and every header value as
span text (a URL in it by component, the rest as free text).
"""

import logging
from urllib.parse import urlsplit, urlunsplit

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

# The one fixed token every masked address becomes: exactly one token
# per address, containing neither '@' nor '%40'.
_EMAIL_MASK = "[email masked]"

# Values under these keys are a URL, a raw query string or a raw
# fragment (the HttpxIntegration writes all three for every outgoing
# request). They are masked by component — scheme and network location
# are never masked; each path segment, each query parameter value and
# the fragment are masked as free text.
_URL_KEYS = frozenset({"url", "http.query", "http.fragment"})
_URL_SCHEMES = ("http://", "https://", "ftp://", "ws://", "wss://")

# Address grammar. Local part: one or more atext characters (ASCII
# letters, digits and . _ + - ! # $ & ' * / = ? ^ ` { | } ~), any
# non-ASCII letter, or a percent-escape %XX. Separator: '@' or its
# percent-encoding '%40'. Domain: dot-separated labels of ASCII
# letters, digits, hyphens, non-ASCII letters or percent-escapes.
_LOCAL_ATOMS = frozenset(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789"
    "._+-!#$&'*/=?^`{|}~"
)
_DOMAIN_ATOMS = frozenset(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789-"
)
_HEX = frozenset("0123456789abcdefABCDEF")


def _domain_unit(text, i):
    """Length of the domain atom at i: 1 for a label character, 3 for a
    %XX escape, 0 if there is none (linear, no lookahead past one)."""
    if i >= len(text):
        return 0
    ch = text[i]
    if ch in _DOMAIN_ATOMS or (ch >= "\x80" and ch.isalpha()):
        return 1
    if ch == "%" and i + 2 < len(text) \
            and text[i + 1] in _HEX and text[i + 2] in _HEX:
        return 3
    return 0


def _scan_domain(text, i):
    """End index of the dot-separated label run starting at i, or i if
    there is no label at all (an address must have a domain)."""
    n = len(text)
    k = i
    end = i
    while k < n:
        if text[k] == ".":
            # a dot joins labels only when a label follows; a trailing
            # dot belongs to the surrounding text, not the domain
            if _domain_unit(text, k + 1) == 0:
                break
            k += 1
            continue
        unit = _domain_unit(text, k)
        if unit == 0:
            break
        k += unit
        end = k
    return end


def _mask_addresses(text):
    """Mask every email address in a free-text string.

    The WHOLE address — local part, separator ('@' or '%40') and
    domain — becomes exactly one _EMAIL_MASK token; everything around
    it is kept byte for byte. The local part is the maximal atom run
    ending at the separator, so httpx's percent-encoded forms
    (user%2Bjobs%40example.se, j%C3%B6ran%40example.se) are matched
    whole.

    A single left-to-right pass: the current atom run is tracked as an
    index while scanning, so no position is ever re-examined and a
    failed separator candidate costs O(1). There is no regex and no
    nested quantifier — hostile inputs (long base64 runs, '@' or '%40'
    repeated, 'a.b/@' cascades) stay linear; see the AC-4 timing test.
    """
    if not isinstance(text, str) or ("@" not in text and "%40" not in text):
        return text
    atoms = _LOCAL_ATOMS
    hexdigits = _HEX
    mask = _EMAIL_MASK
    n = len(text)
    out = []
    copied = 0        # text[:copied] is already in out
    run_start = -1    # start of the atom run the scan is inside
    i = 0
    while i < n:
        ch = text[i]
        if ch == "@" or (ch == "%" and text[i:i + 3] == "%40"):
            sep_end = i + 1 if ch == "@" else i + 3
            start = run_start if run_start >= 0 else i
            if start < i:
                domain_end = _scan_domain(text, sep_end)
                if domain_end > sep_end:
                    if copied < start:
                        out.append(text[copied:start])
                    out.append(mask)
                    i = copied = domain_end
                    run_start = -1
                    continue
            if ch == "@":
                run_start = -1  # '@' can never be part of the local run
                i += 1
            else:
                # A '%40' that starts no address is still a valid
                # percent-escape atom: the run continues through it, so
                # local parts containing one (a%40!b@c.se) mask whole.
                if run_start < 0:
                    run_start = i
                i += 3
            continue
        if ch in atoms or (ch >= "\x80" and ch.isalpha()):
            if run_start < 0:
                run_start = i
            i += 1
            continue
        if ch == "%":
            escape = text[i + 1:i + 3]
            if len(escape) == 2 and escape[0] in hexdigits \
                    and escape[1] in hexdigits:
                if run_start < 0:
                    run_start = i
                i += 3
                continue
        run_start = -1
        i += 1
    if copied < n:
        out.append(text[copied:])
    return "".join(out)


def _mask_query(query):
    """Mask addresses in a raw query string ('a=1&email=x@y.se'):
    parameter names, '&' and '=' separators are kept byte for byte;
    each parameter VALUE is masked as free text. A pair with no '=' is
    indistinguishable from a value, so it is masked too."""
    if not isinstance(query, str) or ("@" not in query and "%40" not in query):
        return query
    masked = []
    for pair in query.split("&"):
        name, eq, value = pair.partition("=")
        masked.append(name + eq + _mask_addresses(value) if eq
                      else _mask_addresses(pair))
    return "&".join(masked)


def _mask_url(value):
    """Mask addresses in a URL by component: scheme and network
    location are never masked; each path segment, each query parameter
    value and the fragment are masked as free text; the parts are
    rejoined in their original order. Strings without an address are
    returned byte for byte unchanged."""
    if not isinstance(value, str) or ("@" not in value and "%40" not in value):
        return value
    try:
        parts = urlsplit(value)
    except ValueError:
        return _mask_addresses(value)
    path = "/".join([_mask_addresses(seg) for seg in parts.path.split("/")])
    query = _mask_query(parts.query)
    fragment = _mask_addresses(parts.fragment)
    if (path, query, fragment) == (parts.path, parts.query, parts.fragment):
        return value
    return urlunsplit((parts.scheme, parts.netloc, path, query, fragment))


def _mask_url_value(key, value):
    """Dispatch a url/http.query/http.fragment value to its component
    masker, wherever the key occurs (breadcrumb data, span data)."""
    if key == "http.query":
        return _mask_query(value)
    if key == "http.fragment":
        return _mask_addresses(value)
    return _mask_url(value)


def _mask_span_text(text):
    """Mask a span description or transaction name: the HttpxIntegration
    names each http.client span '<METHOD> <url>', so any whitespace-
    separated token that is a URL is masked by component and every
    other token as free text."""
    if not isinstance(text, str) or ("@" not in text and "%40" not in text):
        return text
    return " ".join(
        _mask_url(token) if token.startswith(_URL_SCHEMES)
        else _mask_addresses(token)
        for token in text.split(" ")
    )


def _mask_tree(obj):
    """Recursively mask addresses in every string value; url,
    http.query and http.fragment keys keep their component masking at
    any nesting depth."""
    if isinstance(obj, dict):
        masked = {}
        for key, value in obj.items():
            if isinstance(value, str) and key in _URL_KEYS:
                masked[key] = _mask_url_value(key, value)
            else:
                masked[key] = _mask_tree(value)
        return masked
    if isinstance(obj, list):
        return [_mask_tree(item) for item in obj]
    if isinstance(obj, str):
        return _mask_addresses(obj)
    return obj


def _truncate(text):
    if len(text) > 2000:
        return text[:2000] + "…[truncated]"  # CV-sized strings never leave
    return text


def _redact(obj, url_components=False):
    """Key-name redaction plus address masking (BEFORE the 2000-char
    cap, so the cap can never leave a fragment of an address)."""
    if isinstance(obj, dict):
        redacted = {}
        for key, value in obj.items():
            if key in _PII_KEYS:
                redacted[key] = "[redacted]"
            elif url_components and isinstance(value, str) \
                    and key in _URL_KEYS:
                redacted[key] = _truncate(_mask_url_value(key, value))
            else:
                redacted[key] = _redact(value, url_components)
        return redacted
    if isinstance(obj, list):
        return [_redact(item, url_components) for item in obj]
    if isinstance(obj, str):
        return _truncate(_mask_addresses(obj))
    return obj


def _scrub_breadcrumbs(event):
    """Apply every breadcrumb rule to BOTH shapes sentry-sdk hands
    before_send: the real one, event['breadcrumbs'] = {'values': [...]}
    (scope.py applies it as a dict), and the bare list earlier tests
    feed. The breadcrumbs are scrubbed in place and the shape is
    preserved — a bare list stays a bare list, a dict carrying 'values'
    stays that dict."""
    crumbs = event.get("breadcrumbs")
    if isinstance(crumbs, dict):
        values = crumbs.get("values")
    elif isinstance(crumbs, list):
        values = crumbs
    else:
        return
    if not isinstance(values, list):
        return
    for crumb in values:
        if not isinstance(crumb, dict):
            continue
        if "message" in crumb:
            crumb["message"] = _redact(crumb["message"]) \
                if isinstance(crumb["message"], dict) \
                else "[redacted message]"
        # DATA is the field integrations actually populate
        # (logging.py:378 puts every log record's extra here) — it
        # bypassed name-redaction AND the truncation cap until now
        if isinstance(crumb.get("data"), dict):
            crumb["data"] = _redact(crumb["data"], url_components=True)


def _scrub_http_exchange(event):
    """Treat the event's request and response the same way, wherever the
    pocket came from: data, body, cookies and query_string are dropped
    wholesale ('[redacted]'), the url is masked by component, and every
    header value as span text — a URL in a header value (Referer: a page
    URL with the address in its query) by component, other header text
    as free text. A pocket that is not a dict (None, absent) and header
    values that are not strings are left exactly as they are."""
    for pocket in ("request", "response"):
        body = event.get(pocket)
        if not isinstance(body, dict):
            continue
        for key in ("data", "body", "cookies", "query_string"):
            if key in body:
                body[key] = "[redacted]"
        if isinstance(body.get("url"), str):
            body["url"] = _mask_url(body["url"])
        headers = body.get("headers")
        if isinstance(headers, dict):
            for name, value in headers.items():
                if isinstance(value, str):
                    headers[name] = _mask_span_text(value)


def scrub_pii(event, hint=None):
    """Sentry before_send: drop request/response bodies, cookies and
    query strings entirely, redact known PII-carrying fields recursively,
    and mask every email address — in the request/response url and
    headers, in breadcrumb data (including the url/http.query keys the
    HttpxIntegration writes for each outgoing request), in the event's
    own text (message, logentry, exception values) and in extra."""
    _scrub_http_exchange(event)
    extra = event.get("extra")
    if isinstance(extra, dict):
        event["extra"] = _redact(extra)
    # Breadcrumbs carry LOG MESSAGES — httpx/uvicorn logs include request
    # payloads; a reviewer probe showed cv_text riding through them
    _scrub_breadcrumbs(event)
    if isinstance(event.get("message"), str):
        event["message"] = _mask_addresses(event["message"])
    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        # LoggingIntegration (default event_level=ERROR) turns every
        # ERROR-or-higher record into an event carrying the interpolated
        # text and the raw args in these fields.
        for key in ("message", "formatted"):
            if isinstance(logentry.get(key), str):
                logentry[key] = _mask_addresses(logentry[key])
        params = logentry.get("params")
        if isinstance(params, (list, tuple)):
            logentry["params"] = [_mask_tree(param) for param in params]
    exception = event.get("exception")
    if isinstance(exception, dict) and isinstance(exception.get("values"), list):
        for exc in exception["values"]:
            if isinstance(exc, dict) and isinstance(exc.get("value"), str):
                exc["value"] = _mask_addresses(exc["value"])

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


def scrub_transaction(event, hint=None):
    """Sentry before_send_transaction: the same address masking on the
    transaction name and on every span's description and data (the
    HttpxIntegration names each http.client span '<METHOD> <url>' and
    sets span data url and http.query), and _scrub_http_exchange() on
    the request/response — the ASGI integration attaches the sampled
    request (url, query string, headers, JSON body) to the transaction
    too. Masks and redacts only those — no span is dropped and no other
    field is changed. Transaction events carry no breadcrumbs in
    sentry-sdk 2.68.1 (scope.py applies them only to non-transaction
    events), so there are none to scrub here."""
    _scrub_http_exchange(event)
    if isinstance(event.get("transaction"), str):
        event["transaction"] = _mask_span_text(event["transaction"])
    spans = event.get("spans")
    if isinstance(spans, list):
        for span in spans:
            if not isinstance(span, dict):
                continue
            if isinstance(span.get("description"), str):
                span["description"] = _mask_span_text(span["description"])
            if isinstance(span.get("data"), dict):
                span["data"] = _mask_tree(span["data"])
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
        # Transaction events are sampled too (traces_sample_rate=0.1)
        # and carry the address in span urls — scrub them the same way.
        before_send_transaction=scrub_transaction,
        traces_sample_rate=0.1,
        send_default_pii=False,  # never send user PII headers/ips
        environment=getattr(settings, "ENVIRONMENT", "development"),
    )
    logger.info("Sentry initialized (PII-scrubbed, send_default_pii=False)")

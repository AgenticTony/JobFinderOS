"""Contract tests: Sentry never receives an email address from an
outgoing request URL (task sentry-scrub-addresses).

Resend's Contacts API puts the address in the URL itself (DELETE
/contacts/{email}, GET /contacts?email={email}) and sentry-sdk's
HttpxIntegration copies that URL — verbatim — into breadcrumb data
(url, http.query, http.fragment) and span data/descriptions. Key-name
redaction cannot see it, so the address reached Sentry.

Every test here exercises the PUBLIC seams only: scrub_pii,
scrub_transaction (the before_send_transaction hook) and init_sentry,
plus one end-to-end run through the real SDK with a capturing
transport (no network).
"""

import base64
import json
import logging
import time
from urllib.parse import quote, quote_plus

import sentry_sdk

# Three distinctive addresses: plain, plus-tagged, non-ASCII local part.
# Locals are distinctive strings ("tovah…") that appear nowhere else in
# the fixtures, so a substring scan for the local part can never hit
# unrelated content.
ADDRESSES = [
    "tovah@example.se",
    "tovah+jobs@example.se",
    "tovahjöran@example.se",
]

UNRELATED_URL = "https://cdn.example.se/static/logo.png?v=9#top"


def _encoded(address):
    """The httpx-encoded form of an address: local part percent-encoded
    (quote_plus: '+' -> %2B, 'ö' -> %C3%B6), separator %40."""
    local, _, domain = address.partition("@")
    return quote_plus(local) + "%40" + domain


def _forbidden(address):
    """Every form of the address and of its local part that must not
    appear anywhere in a scrubbed event: the literal address, the local
    part, the %40-encoded address and the percent-encoded local part
    (both hex cases). Derived from the test's own literals, never from
    the implementation."""
    local = address.partition("@")[0]
    forms = {
        address,
        local,
        address.replace("@", "%40"),
        quote(local, safe=""),
        quote_plus(local),
    }
    lowered = {f.lower() for f in forms}
    return forms | lowered


def _breadcrumb_fixture():
    """The breadcrumb list: for each address the literal form, the
    httpx-encoded form, the path form, the percent-encoded query form, a
    nested dict and a list value carrying it; plus an unrelated URL, a
    WARNING-style log line naming an address, and a 2,100-character
    data string whose address straddles character 2000."""
    crumbs = []
    for address in ADDRESSES:
        enc = _encoded(address)
        crumbs.append({  # free text, literal + encoded, nested + list
            "category": "custom", "type": "default",
            "data": {
                "note": f"failed for {address}",
                "encoded_note": f"failed for {enc}",
                "nested": {"deep": [f"cc {address}", {"k": f"bcc {enc}"}]},
                "list_value": [f"a {address}", 7, None],
            },
        })
        crumbs.append({  # path form, encoded (httpx query style)
            "category": "httplib", "type": "http",
            "data": {
                "http.method": "DELETE",
                "http.response.status_code": 200,
                "reason": "OK",
                "url": f"https://api.resend.com/contacts/{enc}",
                "http.query": "",
                "http.fragment": "",
            },
        })
        crumbs.append({  # path form, literal
            "category": "httplib", "type": "http",
            "data": {"url": f"https://api.resend.com/contacts/{address}"},
        })
        crumbs.append({  # percent-encoded query form
            "category": "httplib", "type": "http",
            "data": {
                "url": f"https://api.resend.com/contacts?email={enc}&x=1",
                "http.query": f"email={enc}&x=1",
            },
        })
    crumbs.append({  # unrelated URL: byte for byte unchanged
        "category": "httplib", "type": "http",
        "data": {"url": UNRELATED_URL, "http.query": "v=9"},
    })
    crumbs.append({  # WARNING-style log line naming the address
        "category": "app.services.onboarding", "level": "warning",
        "message": f"onboarding retry scheduled for {ADDRESSES[0]}",
    })
    # 2,100 chars, address straddling character 2000: masking must run
    # BEFORE the 2000-char cap so the cap can never leave a fragment.
    straddler = "z" * 1995 + ADDRESSES[1] + "y" * 84
    assert len(straddler) == 2100 and ADDRESSES[1] in straddler[1990:2020]
    crumbs.append({"category": "payload", "data": {"payload": straddler}})
    return crumbs


def _event_fixture():
    return {
        "message": f"signup notify failed for {ADDRESSES[0]}",
        "logentry": {
            "message": f"signup notify failed for {ADDRESSES[1]}",
            "formatted": f"signup notify failed for {ADDRESSES[2]}",
            "params": [ADDRESSES[0], "plain param"],
        },
        "exception": {"values": [{
            "type": "ValueError",
            "value": f"bad contact {ADDRESSES[2]}",
            "stacktrace": {"frames": [
                {"vars": {"cv_text": "SECRET CV", "safe": "ok"}}]},
        }]},
        "extra": {"user_ref": {"contact": ADDRESSES[0]},
                  "cv_text": "SECRET", "safe": "ok"},
        "request": {"data": {"cv_text": "SECRET CV"}},
    }


def _test_dsn():
    return "https://public@sentry.example.test/1"


def test_ac_1():
    """Error events: scrub_pii masks every email address in every
    breadcrumb's data string values (recursively), including the url and
    http.query keys the HttpxIntegration writes, in the event's own text
    (message, logentry, exception values) and in extra — under BOTH
    breadcrumb shapes sentry-sdk 2.68.1 can hand over."""
    from app.core.telemetry import scrub_pii

    runs = []
    for shape in ("values-dict", "bare-list"):
        event = _event_fixture()
        crumbs = _breadcrumb_fixture()
        event["breadcrumbs"] = {"values": crumbs} if shape == "values-dict" \
            else crumbs
        out = scrub_pii(event)
        assert out is event

        # Shape preserved and scrubbed IN PLACE: a dict carrying 'values'
        # stays that dict, a bare list stays a bare list (the existing
        # tests read out['breadcrumbs'][0] from a bare list).
        if shape == "values-dict":
            assert isinstance(out["breadcrumbs"], dict)
            values = out["breadcrumbs"]["values"]
            assert out["breadcrumbs"] is event["breadcrumbs"]
        else:
            assert isinstance(out["breadcrumbs"], list)
            values = out["breadcrumbs"]
        assert values is crumbs, "breadcrumbs must be scrubbed in place"
        runs.append((json.dumps(values, ensure_ascii=False, default=str),
                     json.dumps(out, ensure_ascii=False, default=str)))

    # The same scrubbing outcome for both shapes.
    assert runs[0][0] == runs[1][0]
    out_blob = runs[0][1]

    # No address, local part or encoded form of either, anywhere.
    for address in ADDRESSES:
        for form in _forbidden(address):
            assert form not in out_blob, f"address form leaked: {form!r}"

    # The WARNING-style breadcrumb message is replaced wholesale.
    warning_crumbs = [c for c in json.loads(runs[0][0])
                      if c.get("level") == "warning"]
    assert warning_crumbs and all(
        c["message"] == "[redacted message]" for c in warning_crumbs)

    # The unrelated URL is byte-for-byte unchanged, host and all.
    assert UNRELATED_URL in out_blob

    # The masked url still says WHICH call was made.
    assert "https://api.resend.com/contacts/[email masked]" in out_blob
    assert "https://api.resend.com/contacts?email=[email masked]&x=1" \
        in out_blob
    assert "api.resend.com/contacts" in out_blob

    # The 2,100-char straddler: masked first, then capped — no fragment.
    result = json.loads(runs[0][1])
    payloads = [c["data"]["payload"] for c in result["breadcrumbs"]["values"]
                if isinstance(c.get("data"), dict) and "payload" in c["data"]]
    assert payloads and len(payloads[0]) <= 2110

    # The event's own text is masked, not dropped.
    assert result["message"] == "signup notify failed for [email masked]"
    assert result["logentry"]["formatted"] == \
        "signup notify failed for [email masked]"
    assert result["logentry"]["params"][0] == "[email masked]"
    assert result["exception"]["values"][0]["value"] == \
        "bad contact [email masked]"

    # Existing behaviour unchanged: key-name redaction, body drop.
    assert result["request"]["data"] == "[redacted]"
    assert result["extra"]["cv_text"] == "[redacted]"
    assert result["extra"]["safe"] == "ok"
    assert "SECRET" not in out_blob


def test_ac_2(monkeypatch):
    """Performance events: init_sentry passes a before_send_transaction
    hook that applies the same address masking to the transaction name
    and every span's description and data — masks only addresses, drops
    no span, changes no other field."""
    import app.core.config as config
    from app.core.telemetry import scrub_pii, scrub_transaction

    # (a) init_sentry wires the hook; SENTRY_DSN must be patched on the
    # settings OBJECT (it is built once at import, so the env var is
    # useless here).
    captured = {}

    def fake_init(*args, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(sentry_sdk, "init", fake_init)
    monkeypatch.setattr(config.settings, "SENTRY_DSN", _test_dsn())

    from app.core import telemetry
    telemetry.init_sentry()
    assert captured.get("before_send") is scrub_pii
    assert captured.get("before_send_transaction") is scrub_transaction

    # (b) the hook masks the address in the transaction name, in span
    # descriptions (literal and encoded form) and in span data
    # (url, http.query), keeping structure intact.
    address = ADDRESSES[1]
    enc = _encoded(address)
    event = {
        "type": "transaction",
        "transaction": f"DELETE https://api.resend.com/contacts/{address}",
        "spans": [
            {"op": "http.client",
             "description": f"DELETE https://api.resend.com/contacts/{enc}",
             "data": {"http.method": "DELETE",
                      "url": f"https://api.resend.com/contacts/{enc}",
                      "http.query": "", "reason": "OK"}},
            {"op": "http.client",
             "description": f"GET https://api.resend.com/contacts?email={address}",
             "data": {"url": "https://api.resend.com/contacts",
                      "http.query": f"email={enc}",
                      "http.fragment": ""}},
            {"op": "db.query", "description": "SELECT contact", "data": {}},
        ],
    }
    out = scrub_transaction(event)
    blob = json.dumps(out, ensure_ascii=False, default=str)
    for form in _forbidden(address):
        assert form not in blob, f"address form leaked: {form!r}"

    assert len(out["spans"]) == 3, "no span may be dropped"
    assert [s["op"] for s in out["spans"]] == \
        ["http.client", "http.client", "db.query"]
    assert out["spans"][2]["description"] == "SELECT contact"

    # URL-component rule: ?email= survives, the address does not.
    assert out["transaction"] == \
        "DELETE https://api.resend.com/contacts/[email masked]"
    assert out["spans"][0]["description"] == \
        "DELETE https://api.resend.com/contacts/[email masked]"
    assert out["spans"][1]["description"] == \
        "GET https://api.resend.com/contacts?email=[email masked]"
    assert out["spans"][1]["data"]["http.query"] == "email=[email masked]"
    assert out["spans"][1]["data"]["url"] == "https://api.resend.com/contacts"


class _CapturingTransport(sentry_sdk.transport.Transport):
    """Records every envelope; no network. A real Transport subclass —
    make_transport() silently drops any transport that is not one."""

    def __init__(self):
        super().__init__()
        self.envelopes = []

    def capture_envelope(self, envelope):
        self.envelopes.append(envelope)


def test_ac_3(monkeypatch):
    """End to end through the real SDK: real httpx calls put the address
    in the URL, a logger.exception turns into an ERROR event, and no
    captured envelope item carries the address — while the http
    breadcrumbs (masked, not dropped) and the two http.client spans
    survive."""
    import httpx

    import app.core.config as config

    real_init = sentry_sdk.init
    holder = {}

    def fake_init(*args, **kwargs):
        kwargs["traces_sample_rate"] = 1.0  # literal 0.1 in init_sentry
        holder["transport"] = _CapturingTransport()
        kwargs["transport"] = holder["transport"]
        return real_init(*args, **kwargs)

    monkeypatch.setattr(sentry_sdk, "init", fake_init)
    monkeypatch.setattr(config.settings, "SENTRY_DSN", _test_dsn())

    from app.core import telemetry
    telemetry.init_sentry()

    address = ADDRESSES[1]  # plus tag: literal in the path, %2B/%40 in query
    logger = logging.getLogger("app.services.contacts")

    def handler(request):
        return httpx.Response(200, json={"ok": True})

    try:
        client = httpx.Client(transport=httpx.MockTransport(handler))
        try:
            with sentry_sdk.start_transaction(name="ac3 contacts sync"):
                client.delete(f"https://api.resend.com/contacts/{address}")
                client.get("https://api.resend.com/contacts",
                           params={"email": address})
                try:
                    raise ValueError("contact sync exploded")
                except ValueError:
                    logger.exception("signup notify failed for %s", address)
                sentry_sdk.capture_message(f"manual check {address}")
        finally:
            client.close()
        sentry_sdk.flush(timeout=5)
    finally:
        # Restore a disabled Sentry client so no later test inherits it.
        real_init()

    envelopes = holder["transport"].envelopes
    assert envelopes, "nothing was captured — the test never exercised the SDK"

    blobs = []
    for envelope in envelopes:
        blobs.append(json.dumps(envelope.headers,
                                ensure_ascii=False, default=str))
        for item in envelope.items:
            blobs.append(json.dumps(item.headers,
                                    ensure_ascii=False, default=str))
            if item.payload is not None and item.payload.json is not None:
                blobs.append(json.dumps(item.payload.json,
                                        ensure_ascii=False, default=str))
    everything = "\n".join(blobs)
    for form in _forbidden(address):
        assert form not in everything, f"address form leaked: {form!r}"

    # The error events still carry the two http breadcrumbs — masked.
    http_crumbs = []
    for envelope in envelopes:
        event = envelope.get_event()
        if not isinstance(event, dict):
            continue
        crumbs = event.get("breadcrumbs")
        values = crumbs.get("values", []) if isinstance(crumbs, dict) else []
        for crumb in values:
            if isinstance(crumb, dict) and crumb.get("category") == "httplib":
                http_crumbs.append(crumb)
    assert len(http_crumbs) >= 2, "http breadcrumbs were dropped, not masked"
    for crumb in http_crumbs:
        crumb_blob = json.dumps(crumb, ensure_ascii=False, default=str)
        assert "api.resend.com/contacts" in crumb_blob
        assert "[email masked]" in crumb_blob
        for form in _forbidden(address):
            assert form not in crumb_blob

    # The transaction still carries the two http.client spans.
    http_spans = []
    for envelope in envelopes:
        for item in envelope.items:
            payload = getattr(item.payload, "json", None) \
                if item.payload is not None else None
            if item.type == "transaction" and isinstance(payload, dict):
                for span in payload.get("spans", []):
                    if isinstance(span, dict) and span.get("op") == "http.client":
                        http_spans.append(span)
    assert len(http_spans) == 2, "http.client spans were dropped"
    for span in http_spans:
        span_blob = json.dumps(span, ensure_ascii=False, default=str)
        for form in _forbidden(address):
            assert form not in span_blob


def _big(pattern_unit, total, suffix=""):
    body = pattern_unit * (total // len(pattern_unit) + 2)
    body = body[: total - len(suffix)] + suffix
    assert len(body) == total
    return body


def _reviewer_probe(total):
    """'https://api.resend.com/contacts?email=' followed by a long
    'a.b/' run and a final '%40x.se' — the exact shape earlier attempts
    went quadratic on."""
    prefix = "https://api.resend.com/contacts?email="
    tail = "%40x.se"
    run = "a.b/" * ((total - len(prefix) - len(tail)) // 4 + 2)
    return prefix + run[: total - len(prefix) - len(tail)] + tail


def _hostile_patterns():
    """200,000-character hostile inputs: separator-dense strings built to
    stress the scanner's left boundary (the shapes that went quadratic
    in earlier attempts)."""
    n = 200_000
    b64 = base64.b64encode(bytes(range(256)) * 800).decode("ascii")
    return {
        "base64 + '@' + '%40example.se'": _big(b64, n, "@%40example.se"),
        "base64 + '@' (no domain)": _big(b64, n, "@"),
        "'@' repeated": "@" * n,
        "'%40' repeated": _big("%40", n),
        "'x.y/%40' repeated": _big("x.y/%40", n),
        "'a.b/@' repeated": _big("a.b/@", n),
        "'.@' repeated": _big(".@", n),
        "50-char atom run + '@x ' repeated": _big("A" * 50 + "@x ", n),
        "reviewer probe (query run)": _reviewer_probe(n),
    }


def _seams():
    from app.core.telemetry import scrub_pii, scrub_transaction

    def free_text(text):
        return scrub_pii({"message": text})

    def url_context(text):
        return scrub_pii({"breadcrumbs": {"values": [
            {"category": "httplib", "data": {"url": text}}]}})

    def span_context(text):
        return scrub_transaction({
            "transaction": "ac4 probe",
            "spans": [{"op": "http.client", "description": text,
                       "data": {"url": text}}]})

    return [("free text (event message)", free_text),
            ("url context (breadcrumb data url)", url_context),
            ("span description/data", span_context)]


def test_ac_4():
    """Masking is linear on hostile input, measured not argued: each
    200,000-character pattern through each public seam completes well
    under 0.5 s (the scanner is a single left-to-right pass — no regex
    backtracking, no re-scanning of the atom run). Also pins the three
    named URL-component results."""
    budget = 0.5
    seams = _seams()
    for name, pattern in _hostile_patterns().items():
        assert len(pattern) == 200_000
        for seam_name, seam in seams:
            t0 = time.perf_counter()
            seam(pattern)
            elapsed = time.perf_counter() - t0
            assert elapsed < budget, (
                f"masking {name!r} via {seam_name} took {elapsed:.3f}s "
                f"(budget {budget}s) — the scanner is not linear")

    # The reviewer probe must actually mask (not just run fast).
    probe = _hostile_patterns()["reviewer probe (query run)"]
    out = _seams()[1][1](probe)
    masked_url = out["breadcrumbs"]["values"][0]["data"]["url"]
    assert masked_url == \
        "https://api.resend.com/contacts?email=[email masked]"
    assert "@x.se" not in masked_url

    # AC-1's three named URL-context results, through the public seam.
    url_seam = _seams()[1][1]

    out = url_seam("https://api.resend.com/contacts?email=a/b=c@x.se")
    assert out["breadcrumbs"]["values"][0]["data"]["url"] == \
        "https://api.resend.com/contacts?email=[email masked]"

    out = url_seam("http://localhost/contacts/user@x.se")
    assert out["breadcrumbs"]["values"][0]["data"]["url"] == \
        "http://localhost/contacts/[email masked]"

    out = url_seam("https://api.resend.com/contacts/user%2Btag%40example.se")
    assert out["breadcrumbs"]["values"][0]["data"]["url"] == \
        "https://api.resend.com/contacts/[email masked]"

    # '@' with no local part is not an address: byte-for-byte unchanged.
    out = url_seam("@" * 500)
    assert out["breadcrumbs"]["values"][0]["data"]["url"] == "@" * 500

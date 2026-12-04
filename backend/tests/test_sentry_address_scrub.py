"""Sentry address scrubbing — contract tests (task sentry-scrub-addresses).

Resend's Contacts API puts the email address in the outgoing URL itself
(DELETE https://api.resend.com/contacts/{email},
GET https://api.resend.com/contacts?email={email}), and sentry-sdk's
HttpxIntegration copies that URL into http breadcrumbs and http.client
spans, so the address reaches Sentry unless scrub_pii masks it.

AC-1: scrub_pii masks every email address — literal or httpx
percent-encoded — in every breadcrumb's data (recursively), in the
event's own text (message, logentry, exception values) and in extra,
under both breadcrumb shapes sentry-sdk 2.68.1 hands to before_send:
a dict carrying 'values' and a bare list.
"""

import json

from app.core.telemetry import scrub_pii

# The single fixed mask token that replaces an entire address (AC-1).
MASK = "[email masked]"

# Three distinctive addresses: a plain one, a plus-tagged one, one with a
# non-ASCII local part. (literal, httpx query encoding, httpx path encoding)
CASES = [
    ("agnes@example.se", "agnes%40example.se", "agnes@example.se"),
    ("stem+jobs@example.se", "stem%2Bjobs%40example.se", "stem+jobs@example.se"),
    ("stemjöran@example.se", "stemj%C3%B6ran%40example.se", "stemj%C3%B6ran@example.se"),
]

UNRELATED_URL = "https://api.resend.com/domains"


def _leaks():
    """Every form of every address that must not reach Sentry: the
    address, its percent-encoded form, its local part, the encoded
    local part."""
    out = set()
    for literal, encoded, _ in CASES:
        out.add(literal)
        out.add(encoded)
        out.add(literal.split("@", 1)[0])
        out.add(encoded.split("%40", 1)[0])
    return out


def _build_event():
    """An event shaped like what the integrations really produce."""
    crumbs = []
    for literal, encoded, path in CASES:
        crumbs.append({
            "type": "http", "category": "httplib",
            "data": {
                "http.method": "DELETE",
                "http.response.status_code": 200,
                "reason": "OK",
                # path form and query form of the same call
                "url": f"https://api.resend.com/contacts/{path}",
                "http.query": f"email={encoded}&limit=10",
                "http.fragment": "",
                # the literal and the encoded form as free strings
                "note": f"deleted contact {literal}",
                "encoded_note": f"deleted contact {encoded}",
                # nested dict and list values carrying the address
                "nested": {"recipient": literal, "deep": {"to": encoded}},
                "list": [literal, "unrelated", encoded],
            },
        })
    # a WARNING-style log line naming the address (LoggingIntegration
    # records log records as breadcrumbs; their message is replaced)
    crumbs.append({
        "level": "warning",
        "message": f"rate limited for {CASES[1][0]}, retrying",
        "data": {"wait_seconds": 30},
    })
    # an unrelated URL with no address in it
    crumbs.append({
        "type": "http", "category": "httplib",
        "data": {"url": UNRELATED_URL, "http.query": "limit=10"},
    })
    # a 2100-character string whose address straddles character 2000:
    # masking must run BEFORE the truncation cap
    straddling = "x" * 1994 + f" {CASES[1][0]} " + "y" * 84
    assert len(straddling) == 2100
    crumbs.append({
        "type": "http", "category": "httplib",
        "data": {"url": straddling},
    })
    # existing key-name redaction must keep working
    crumbs.append({"message": "POST /api", "data": {"cv_text": "SECRET"}})

    return {
        "message": f"contact sync failed for {CASES[0][0]}",
        "logentry": {
            "message": f"signup notify failed for {CASES[1][0]}",
            "formatted": f"signup notify failed for {CASES[2][0]}",
            "params": [CASES[0][1], {"recipient": CASES[1][1]}],
        },
        "exception": {"values": [{
            "type": "ValueError",
            "value": f"invalid contact {CASES[2][1]}",
            "stacktrace": {"frames": [
                {"vars": {"contact": {"email": CASES[1][0], "safe": "ok"}}}]},
        }]},
        "request": {"data": {"cv_text": "SECRET CV"}, "query_string": "a=1"},
        "extra": {"notify": {"recipient": CASES[1][0]}, "plain": CASES[0][0]},
        "breadcrumbs": crumbs,
    }


def test_ac_1():
    """Every case runs twice — once with breadcrumbs as {'values': [...]}
    (the shape sentry-sdk 2.68.1 actually sends) and once as a bare list —
    and both shapes must produce the same scrubbed result."""
    crumbs_by_shape = {}
    for shape in ("dict", "list"):
        event = _build_event()
        if shape == "dict":
            event["breadcrumbs"] = {"values": event["breadcrumbs"]}
        result = scrub_pii(event)

        # no form of any address survives anywhere in the event
        dump = json.dumps(result, ensure_ascii=False)
        for leak in _leaks():
            assert leak not in dump, (
                f"{leak!r} would reach Sentry ({shape} breadcrumb shape)")

        # the given breadcrumb shape is preserved
        crumbs = (result["breadcrumbs"]["values"]
                  if shape == "dict" else result["breadcrumbs"])
        assert isinstance(result["breadcrumbs"],
                          dict if shape == "dict" else list)

        # a WARNING-style log-line breadcrumb message is replaced whole
        warning = next(c for c in crumbs if c.get("level") == "warning")
        assert warning["message"] == "[redacted message]"

        # the unrelated URL is byte-for-byte unchanged
        unrelated = [c for c in crumbs
                     if c.get("data", {}).get("url") == UNRELATED_URL]
        assert len(unrelated) == 1
        assert unrelated[0]["data"] == {"url": UNRELATED_URL,
                                        "http.query": "limit=10"}

        # the call is still identifiable: scheme/host/path/query structure
        # kept, the address replaced by exactly one fixed mask token
        http_crumbs = [c for c in crumbs if c.get("data", {}).get(
            "url", "").startswith("https://api.resend.com/contacts/")]
        assert len(http_crumbs) == len(CASES)
        masked_segments = set()
        for c in http_crumbs:
            data = c["data"]
            assert data["url"] == f"https://api.resend.com/contacts/{MASK}", (
                data["url"])
            assert data["http.query"] == f"email={MASK}&limit=10", (
                data["http.query"])
            assert data["note"] == f"deleted contact {MASK}"
            assert data["encoded_note"] == f"deleted contact {MASK}"
            assert data["nested"] == {"recipient": MASK, "deep": {"to": MASK}}
            assert data["list"] == [MASK, "unrelated", MASK]
            masked_segments.add(data["url"].rsplit("/", 1)[1])
        assert masked_segments == {MASK}, (
            "every address must become the same single fixed mask token")

        # masking runs before the 2000-char cap: the 2100-char string is
        # masked first, then truncated — no fragment of an address remains
        long_url = next(c["data"]["url"] for c in crumbs
                        if isinstance(c.get("data", {}).get("url"), str)
                        and c["data"]["url"].startswith("x" * 100))
        assert len(long_url) < 2100
        assert long_url.endswith("…[truncated]")

        # the event's own text: message, logentry, exception value
        assert result["message"] == f"contact sync failed for {MASK}"
        logentry = result["logentry"]
        assert logentry["message"] == f"signup notify failed for {MASK}"
        assert logentry["formatted"] == f"signup notify failed for {MASK}"
        assert logentry["params"] == [MASK, {"recipient": MASK}]
        assert result["exception"]["values"][0]["value"] == \
            f"invalid contact {MASK}"

        # extra carries the address under a non-PII key name, recursively
        assert result["extra"] == {"notify": {"recipient": MASK},
                                   "plain": MASK}

        # existing behaviour unchanged: key-name redaction and body drop
        assert result["request"]["data"] == "[redacted]"
        assert result["request"]["query_string"] == "[redacted]"
        cv_crumbs = [c for c in crumbs if "cv_text" in c.get("data", {})]
        assert cv_crumbs[0]["data"]["cv_text"] == "[redacted]"
        assert cv_crumbs[0]["message"] == "[redacted message]"
        frame_vars = result["exception"]["values"][0][
            "stacktrace"]["frames"][0]["vars"]
        assert frame_vars == {"contact": {"email": "[redacted]",
                                          "safe": "ok"}}

        crumbs_by_shape[shape] = crumbs

    assert crumbs_by_shape["dict"] == crumbs_by_shape["list"], (
        "both breadcrumb shapes must scrub to the same result")


def test_ac_2(monkeypatch):
    """AC-2: init_sentry passes a before_send_transaction hook, and that
    hook masks addresses in the transaction name, every span description
    and every span data string — dropping no span, changing no other
    field. Today only before_send is passed, so sampled transactions
    leave unscrubbed."""
    import copy

    import sentry_sdk

    from app.core import telemetry
    from app.core.config import settings

    captured = {}

    def fake_init(*args, **kwargs):
        # never really initialise — we only capture the keyword arguments
        captured.update(kwargs)

    monkeypatch.setattr(sentry_sdk, "init", fake_init)
    # settings is built once at import; init_sentry reads it at call time
    monkeypatch.setattr(settings, "SENTRY_DSN",
                        "https://testkey@o1.ingest.example.invalid/1")
    telemetry.init_sentry()

    assert captured.get("before_send") is telemetry.scrub_pii, (
        "before_send must stay scrub_pii")
    hook = captured.get("before_send_transaction")
    assert hook is not None, (
        "init_sentry must pass before_send_transaction — transaction events "
        "are sampled at traces_sample_rate=0.1 and would go out unscrubbed")

    literal, encoded, _ = CASES[1]
    local, local_enc = literal.split("@", 1)[0], encoded.split("%40", 1)[0]
    transaction = {
        "type": "transaction",
        "transaction": f"DELETE https://api.resend.com/contacts/{literal}",
        "timestamp": 1.0,
        "start_timestamp": 0.0,
        "spans": [
            {   # span description and data carry the literal form
                "op": "http.client",
                "description": f"DELETE https://api.resend.com/contacts/{literal}",
                "span_id": "a",
                "start_timestamp": 0.0,
                "timestamp": 0.5,
                "data": {"http.method": "DELETE",
                         "url": f"https://api.resend.com/contacts/{literal}",
                         "http.query": "",
                         "http.fragment": ""},
            },
            {   # ... and the percent-encoded form
                "op": "http.client",
                "description": f"GET https://api.resend.com/contacts?email={encoded}",
                "span_id": "b",
                "start_timestamp": 0.5,
                "timestamp": 1.0,
                "data": {"http.method": "GET",
                         "url": "https://api.resend.com/contacts",
                         "http.query": f"email={encoded}&limit=10",
                         "http.fragment": ""},
            },
        ],
    }
    result = hook(copy.deepcopy(transaction), {})

    dump = json.dumps(result, ensure_ascii=False)
    for leak in (literal, encoded, local, local_enc):
        assert leak not in dump, f"{leak!r} would reach Sentry in a transaction"

    # drops no span, changes no other field
    assert len(result["spans"]) == len(transaction["spans"])
    assert [s["op"] for s in result["spans"]] == \
        [s["op"] for s in transaction["spans"]]
    assert result["spans"][0]["description"] == \
        f"DELETE https://api.resend.com/contacts/{MASK}"
    assert result["spans"][1]["description"] == \
        f"GET https://api.resend.com/contacts?email={MASK}"
    assert result["spans"][0]["data"]["url"] == \
        f"https://api.resend.com/contacts/{MASK}"
    assert result["spans"][1]["data"]["http.query"] == \
        f"email={MASK}&limit=10"
    assert result["transaction"] == \
        f"DELETE https://api.resend.com/contacts/{MASK}"
    assert result["spans"][0]["data"]["http.method"] == "DELETE"
    assert result["spans"][0]["span_id"] == "a"


def test_ac_3(monkeypatch):
    """AC-3: end to end through the real SDK — real init_sentry, real
    HttpxIntegration breadcrumbs/spans, real LoggingIntegration event —
    with a capturing transport instead of the network. No form of the
    address may appear in any captured envelope item; the breadcrumbs
    and spans stay (masked, not dropped)."""
    import logging

    import httpx
    import sentry_sdk
    from sentry_sdk.transport import Transport

    from app.core import telemetry
    from app.core.config import settings

    class CapturingTransport(Transport):
        """Records every envelope; touches no network."""

        def __init__(self):
            super().__init__(None)
            self.envelopes = []

        def capture_envelope(self, envelope):
            self.envelopes.append(envelope)

    transport = CapturingTransport()
    real_init = sentry_sdk.init

    def wrapped_init(*args, **kwargs):
        # init_sentry's source is not edited for the test: the same
        # interception overrides the 0.1 sample rate and injects the
        # capturing transport
        kwargs["traces_sample_rate"] = 1.0
        kwargs["transport"] = transport
        return real_init(*args, **kwargs)

    monkeypatch.setattr(sentry_sdk, "init", wrapped_init)
    monkeypatch.setattr(settings, "SENTRY_DSN",
                        "https://testkey@o1.ingest.example.invalid/1")
    telemetry.init_sentry()

    literal = CASES[1][0]

    def handler(request):
        return httpx.Response(200, json={"id": "cont_123"})

    signup_logger = logging.getLogger("jobfinderos.test.signup")
    try:
        with httpx.Client(transport=httpx.MockTransport(handler)) as client, \
                sentry_sdk.start_transaction(name="contacts-sync"):
            client.delete(f"https://api.resend.com/contacts/{literal}")
            client.get("https://api.resend.com/contacts",
                       params={"email": literal})
            try:
                raise RuntimeError("resend contacts provider blew up")
            except RuntimeError:
                signup_logger.exception("signup notify failed for %s", literal)
            sentry_sdk.capture_message("contacts sync finished")
        sentry_sdk.flush(timeout=10)

        _assert_envelopes_clean(transport)
    finally:
        # restore a disabled Sentry client so no later test inherits
        # this one — even when an assertion above failed
        monkeypatch.undo()
        sentry_sdk.init()
        sentry_sdk.get_isolation_scope().clear_breadcrumbs()


def _assert_envelopes_clean(transport):
    """Serialise every captured envelope item and assert no form of the
    address survived, while the breadcrumbs and spans stayed (masked)."""
    literal, encoded, _ = CASES[1]
    local = literal.split("@", 1)[0]
    local_enc = encoded.split("%40", 1)[0]

    items = []
    for envelope in transport.envelopes:
        for item in envelope.items:
            items.append(json.loads(item.payload.get_bytes().decode()))
    assert items, "nothing was captured — the test exercised nothing"

    events = [i for i in items if i.get("type") != "transaction"]
    transactions = [i for i in items if i.get("type") == "transaction"]
    assert len(transactions) == 1, "the transaction must be sampled and sent"
    assert any("logentry" in e for e in events), (
        "the ERROR log record must have become an event")

    # neither the address, its percent-encoded form, nor its local part
    # appears in any serialised envelope item
    wire = "\n".join(json.dumps(i, ensure_ascii=False) for i in items)
    for leak in (literal, encoded, local, local_enc):
        assert leak not in wire, f"{leak!r} would have left for Sentry"

    # the error event still carries the two http breadcrumbs — masked
    error_event = next(e for e in events if "logentry" in e)
    crumbs = (error_event.get("breadcrumbs") or {}).get("values", [])
    http_crumbs = [c for c in crumbs if c.get("type") == "http"]
    assert len(http_crumbs) == 2, "http breadcrumbs must survive, masked"
    crumb_urls = [c["data"].get("url", "") for c in http_crumbs]
    assert f"https://api.resend.com/contacts/{MASK}" in crumb_urls, (
        "the DELETE breadcrumb url must keep the call, lose the person")
    assert "https://api.resend.com/contacts" in crumb_urls
    crumb_queries = [c["data"].get("http.query", "") for c in http_crumbs]
    assert f"email={MASK}" in crumb_queries, (
        "the GET breadcrumb query must keep the call, lose the person")

    # the transaction still carries the two http.client spans
    http_spans = [s for s in transactions[0].get("spans", [])
                  if s.get("op") == "http.client"]
    assert len(http_spans) == 2, "http.client spans must survive, masked"
    by_method = {s.get("data", {}).get("http.method"): s for s in http_spans}
    assert by_method["DELETE"]["description"] == \
        f"DELETE https://api.resend.com/contacts/{MASK}"
    assert by_method["DELETE"]["data"]["url"] == \
        f"https://api.resend.com/contacts/{MASK}"
    assert by_method["GET"]["description"] == \
        "GET https://api.resend.com/contacts"
    assert by_method["GET"]["data"]["http.query"] == f"email={MASK}"


def test_local_part_grammar_masks_the_whole_address():
    """The address grammar's local part includes the atext URL delimiters
    # $ & / = ? — an address carrying them is masked as ONE token, never
    left as a fragment ('john/[email masked]' would still ship 'john/').
    Free text (log messages, notes, extra) masks the whole atom run; URL
    context (breadcrumb/span url, http.query, span descriptions,
    transaction names) keeps scheme/host/path/query structure."""
    from app.core.telemetry import scrub_pii, scrub_transaction

    # free text, through the public seam: event message, logentry
    # formatted text and a breadcrumb data note
    event = {
        "message": "failed for john/doe@example.se",
        "logentry": {"formatted": "rejected q?a=b#c&d@x.se"},
        "breadcrumbs": [{"data": {"note": "bad z&y@x.se"}}],
        "extra": {"why": "bad a=b@x.se"},
    }
    result = scrub_pii(event)
    assert result["message"] == f"failed for {MASK}"
    assert result["logentry"]["formatted"] == f"rejected {MASK}"
    assert result["breadcrumbs"][0]["data"]["note"] == f"bad {MASK}"
    assert result["extra"]["why"] == f"bad {MASK}"
    # no fragment of any local part ahead of the mask survives
    dump = json.dumps(result, ensure_ascii=False)
    for fragment in ("john/", "doe@", "q?", "a=b#", "z&", "y@", "a="):
        assert fragment not in dump, f"{fragment!r} would reach Sentry"

    # URL context: the same characters inside a URL keep the structure —
    # the whole address (local part included) is still one mask token,
    # whether the '=' rides literally or percent-encoded (%3D)
    transaction = {
        "transaction": "sync",
        "spans": [
            {"op": "http.client",
             "description":
                 "GET https://api.resend.com/contacts?email=a%3Db%40x.se&n=1",
             "data": {"url": "https://api.resend.com/contacts",
                      "http.query": "email=a%3Db%40x.se&n=1"}},
            {"op": "http.client",
             "description":
                 "GET https://api.resend.com/contacts?email=a=b@x.se&n=1",
             "data": {"url": "https://api.resend.com/contacts",
                      "http.query": "email=a=b@x.se&n=1"}},
        ],
    }
    out = scrub_transaction(transaction)
    for span in out["spans"]:
        assert span["description"] == \
            f"GET https://api.resend.com/contacts?email={MASK}&n=1"
        assert span["data"]["http.query"] == f"email={MASK}&n=1"


def test_masking_is_linear_no_quadratic_backtracking():
    """before_send runs synchronously on the capturing thread, so masking
    must stay linear: an ERROR record whose text carries a base64/JWT-style
    atom blob next to an address (the reviewer's probe: with the old
    single regex's greedy local part restarting from every position, a
    32k blob cost ~40 s inside before_send) must be scrubbed in
    milliseconds, at every size."""
    import time

    from app.core.telemetry import scrub_pii

    budgets = {}  # size -> seconds allowed
    for size, budget in ((32_000, 2.0), (128_000, 8.0)):
        tail = " rejected for stem+jobs@example.se"
        blob = ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
                * (size // 36 + 2))[:size - len("auth payload ") - len(tail)]
        message = f"auth payload {blob}{tail}"
        assert len(message) == size
        event = {"message": message}
        start = time.perf_counter()
        scrub_pii(event)
        elapsed = time.perf_counter() - start
        assert elapsed < budget, (
            f"scrubbing a {size}-char message took {elapsed:.1f}s — masking "
            f"has gone superlinear again (before_send would stall the "
            f"capturing thread for that long)")
        assert "stem+jobs@example.se" not in event["message"]
        budgets[size] = elapsed
    # doubling the input must not multiply the cost quadratically
    assert budgets[128_000] < 16 * budgets[32_000] + 0.25, budgets

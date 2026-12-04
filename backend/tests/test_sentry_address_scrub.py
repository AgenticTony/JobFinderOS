"""Contract tests — task sentry-scrub-addresses: Sentry never receives
an email address from an outgoing request URL.

Four module-level functions so the node ids are exactly
...::test_ac_1 .. test_ac_4:

  AC-1  scrub_pii masks every email address (literal and httpx's
        percent-encoded form) in breadcrumbs of BOTH SDK shapes
        ({'values': [...]} — what sentry-sdk 2.68.1 actually hands
        before_send — and a bare list), in the event message, logentry
        message/formatted/params, exception values and extra: by URL
        component for url/http.query/http.fragment values, as whole
        atom runs for free text, always before the 2000-char cap.
  AC-2  init_sentry passes a before_send_transaction hook masking the
        transaction name, span descriptions and span data the same way.
  AC-3  end to end through the real SDK (capturing transport, mocked
        httpx): no envelope item carries the address; the http
        breadcrumbs are masked, not dropped; the http.client spans
        survive.
  AC-4  the masking is measured to run in linear time on hostile
        200k-char input, and the three named URL-component cases hold.
"""

import json
import logging
import time

import httpx
import sentry_sdk
from sentry_sdk.transport import Transport

# Three distinctive addresses — plain, plus-tagged, non-ASCII local
# part — and their httpx-style percent-encoded forms. Defined at module
# level, far from every raise/capture site, so the SDK's source-context
# lines (pre_context/post_context) never contain the literals.
PLAIN = "agnes@example.se"
PLUS = "agnes+jobs@example.se"
UNICODE = "agnesjöran@example.se"
ADDRESSES = (PLAIN, PLUS, UNICODE)
ENCODED = {
    PLAIN: "agnes%40example.se",
    PLUS: "agnes%2Bjobs%40example.se",
    UNICODE: "agnesj%C3%B6ran%40example.se",
}

MASK = "[email masked]"
UNRELATED_URL = "https://api.resend.com/contacts?list=abc&x=1"


def _needles():
    """Every form whose absence the contract asserts: the address, its
    percent-encoded form, the local part, and the encoded local part."""
    out = []
    for addr in ADDRESSES:
        enc = ENCODED[addr]
        out.append(addr)
        out.append(enc)
        out.append(addr.rsplit("@", 1)[0])
        out.append(enc.rsplit("%40", 1)[0])
    return out


def _crumbs():
    """Breadcrumbs exercising every carrier of an address the contract
    names, plus the pockets whose existing behaviour must not move."""
    crumbs = []
    for addr in ADDRESSES:
        enc = ENCODED[addr]
        # Resend Contacts DELETE: the address IS the last path segment
        crumbs.append({
            "type": "http", "category": "resend.delete",
            "data": {"http.method": "DELETE",
                     "http.response.status_code": 200,
                     "reason": "OK",
                     "url": f"https://api.resend.com/contacts/{addr}",
                     "http.query": "",
                     "http.fragment": ""},
        })
        # Resend Contacts GET: httpx percent-encodes the address into
        # the query (@ -> %40, + -> %2B, ö -> %C3%B6)
        crumbs.append({
            "type": "http", "category": "resend.get",
            "data": {"http.method": "GET",
                     "http.response.status_code": 200,
                     "reason": "OK",
                     "url": f"https://api.resend.com/contacts?email={enc}&x=1",
                     "http.query": f"email={enc}&x=1",
                     "http.fragment": ""},
        })
        # a WARNING-level log breadcrumb naming the address, with the
        # address in flat, encoded, nested-dict and list data values
        crumbs.append({
            "type": "default", "category": "app.onboarding",
            "level": "warning",
            "message": f"onboarding email retry scheduled for {addr}",
            "data": {"note": f"failed for {addr}",
                     "encoded": f"failed for {enc}",
                     "nested": {"deeper": {"list": [f"cc {addr}", f"cc {enc}"]}}},
        })
    # an unrelated URL with no address anywhere: kept byte for byte
    crumbs.append({
        "type": "http", "category": "resend.unrelated",
        "data": {"http.method": "GET",
                 "url": UNRELATED_URL,
                 "http.query": "list=abc&x=1",
                 "http.fragment": ""},
    })
    # 2,100 chars with the address straddling character 2000, so the
    # cap could only be safe if masking ran first
    straddle = "y" * 1993 + PLUS + "y" * (2100 - 1993 - len(PLUS))
    assert len(straddle) == 2100 and straddle[2000] != "y"
    crumbs.append({
        "type": "default", "category": "resend.cap",
        "data": {"payload": straddle, "cv_text": "SECRET CV", "safe": "ok"},
    })
    return crumbs


def _error_event(shape):
    """A Sentry error event in the shape sentry-sdk 2.68.1 hands to
    before_send (LoggingIntegration for an ERROR record: logentry with
    raw + formatted + params; breadcrumbs as {'values': [...]}) — or
    the bare-list breadcrumb shape legacy events used."""
    crumbs = _crumbs()
    return {
        "type": "event",
        "level": "error",
        "logger": "app.users",
        "message": f"signup notify failed for {PLUS}",
        "logentry": {
            "message": "signup notify failed for %s",
            "formatted": f"signup notify failed for {PLAIN}",
            "params": [UNICODE, {"nested": ENCODED[PLUS]}, 42],
        },
        "exception": {
            "values": [
                {"type": "RuntimeError",
                 "value": f"resend rejected {ENCODED[UNICODE]}"},
                {"type": "ValueError",
                 "value": "no address anywhere in here"},
            ]
        },
        "extra": {"safe": "ok",
                  "user_note": {"context": [f"asked about {PLAIN}",
                                            f"or {ENCODED[UNICODE]}"]}},
        "request": {"data": {"cv_text": "SECRET CV"}},
        "breadcrumbs": ({"values": crumbs} if shape == "dict" else crumbs),
    }


def _assert_ac_1_invariants(out):
    """Everything AC-1 demands of a scrubbed event, shape-agnostic."""
    blob = json.dumps(out, ensure_ascii=False)
    for needle in _needles():
        assert needle not in blob, f"address form {needle!r} reached the event"

    values = out["breadcrumbs"]
    if isinstance(values, dict):
        values = values["values"]
    by_cat = {}
    for crumb in values:
        by_cat.setdefault(crumb["category"], []).append(crumb)

    # the message replacement applies under both shapes
    for crumb in by_cat["app.onboarding"]:
        assert crumb["message"] == "[redacted message]"
        assert crumb["data"]["note"] == f"failed for {MASK}"
        assert crumb["data"]["encoded"] == f"failed for {MASK}"
        assert crumb["data"]["nested"]["deeper"]["list"] == [f"cc {MASK}",
                                                             f"cc {MASK}"]
    # URL values masked by component: exactly one mask token for the
    # whole address, separators and structure kept
    for crumb in by_cat["resend.delete"]:
        assert crumb["data"]["url"] == f"https://api.resend.com/contacts/{MASK}"
    for crumb in by_cat["resend.get"]:
        assert crumb["data"]["url"] == \
            f"https://api.resend.com/contacts?email={MASK}&x=1"
        assert crumb["data"]["http.query"] == f"email={MASK}&x=1"
    # the unrelated URL is byte-for-byte unchanged
    for crumb in by_cat["resend.unrelated"]:
        assert crumb["data"]["url"] == UNRELATED_URL
        assert crumb["data"]["http.query"] == "list=abc&x=1"
    # masked first, then truncated: the cap leaves no address fragment
    for crumb in by_cat["resend.cap"]:
        payload = crumb["data"]["payload"]
        assert len(payload) <= 2012, "cap no longer applied after masking"
        assert "agnes" not in payload and PLUS not in payload
        assert crumb["data"]["cv_text"] == "[redacted]"
        assert crumb["data"]["safe"] == "ok"
    # the event's own text pockets
    assert out["message"] == f"signup notify failed for {MASK}"
    assert out["logentry"]["message"] == "signup notify failed for %s"
    assert out["logentry"]["formatted"] == f"signup notify failed for {MASK}"
    assert out["logentry"]["params"] == [MASK, {"nested": MASK}, 42]
    assert out["exception"]["values"][0]["value"] == f"resend rejected {MASK}"
    assert out["exception"]["values"][1]["value"] == \
        "no address anywhere in here"
    assert out["extra"]["safe"] == "ok"
    assert out["extra"]["user_note"]["context"] == [f"asked about {MASK}",
                                                    f"or {MASK}"]
    # which call was made is still visible in the masked url
    assert "api.resend.com/contacts" in blob
    # the pre-existing body drop is unchanged
    assert out["request"]["data"] == "[redacted]"


def test_ac_1():
    """AC-1: error events — every address masked in every breadcrumb
    (both SDK shapes) and every event text pocket; everything without
    an address kept byte for byte."""
    from app.core.telemetry import scrub_pii

    outs = {}
    for shape in ("dict", "list"):
        event = _error_event(shape)
        out = scrub_pii(event)
        # returns the breadcrumb shape it was given
        assert isinstance(out["breadcrumbs"],
                          dict if shape == "dict" else list)
        _assert_ac_1_invariants(out)
        outs[shape] = out
    # both shapes scrub to exactly the same breadcrumb list
    assert outs["dict"]["breadcrumbs"]["values"] == outs["list"]["breadcrumbs"]


def test_ac_2(monkeypatch):
    """AC-2: performance events — init_sentry wires a
    before_send_transaction hook (alongside before_send=scrub_pii), and
    that hook masks addresses in the transaction name, every span
    description and every span data string, dropping no span and
    changing no other field."""
    import app.core.config as config
    import app.core.telemetry as telemetry

    captured = {}

    def fake_init(*args, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(sentry_sdk, "init", fake_init)
    # settings is built once at import and init_sentry reads it at call
    # time — patch the instance attribute, not the environment
    monkeypatch.setattr(config.settings, "SENTRY_DSN",
                        "https://public@sentry.test/1")
    telemetry.init_sentry()

    assert captured.get("before_send") is telemetry.scrub_pii, (
        "before_send must remain scrub_pii"
    )
    hook = captured.get("before_send_transaction")
    assert callable(hook), "before_send_transaction hook is not wired"

    transaction = {
        "type": "transaction",
        "transaction": f"resend contacts sync for {PLUS}",
        "transaction_info": {"source": "custom"},
        "contexts": {"trace": {"op": "manual"}},
        "spans": [
            {"op": "http.client",
             "description": f"DELETE https://api.resend.com/contacts/{PLAIN}",
             "data": {"http.method": "DELETE",
                      "url": f"https://api.resend.com/contacts/{PLAIN}",
                      "http.query": "",
                      "http.fragment": "",
                      "http.response.status_code": 200,
                      "reason": "OK"}},
            {"op": "http.client",
             "description":
                 f"GET https://api.resend.com/contacts/{ENCODED[UNICODE]}",
             "data": {
                 "url":
                     f"https://api.resend.com/contacts?email={ENCODED[PLUS]}&x=1",
                 "http.query": f"email={ENCODED[PLUS]}&x=1",
                 "http.fragment": ""}},
            {"op": "db", "description": "SELECT contacts", "data": {}},
        ],
    }
    ops_before = [s["op"] for s in transaction["spans"]]

    result = hook(transaction, {})

    blob = json.dumps(result, ensure_ascii=False)
    for needle in _needles():
        assert needle not in blob, (
            f"address form {needle!r} reached the transaction event"
        )
    assert isinstance(result["spans"], list) and len(result["spans"]) == 3
    assert [s["op"] for s in result["spans"]] == ops_before, (
        "the hook must drop no span and change no span's op"
    )
    assert result["transaction"] == f"resend contacts sync for {MASK}"
    assert result["spans"][0]["description"] == \
        f"DELETE https://api.resend.com/contacts/{MASK}"
    assert result["spans"][1]["description"] == \
        f"GET https://api.resend.com/contacts/{MASK}"
    assert result["spans"][1]["data"]["url"] == \
        f"https://api.resend.com/contacts?email={MASK}&x=1"
    # the URL-component rule holds inside span data exactly as in
    # breadcrumb data: 'email=' kept, the value one mask token
    assert result["spans"][1]["data"]["http.query"] == f"email={MASK}&x=1"
    assert result["contexts"] == {"trace": {"op": "manual"}}


def test_ac_3(monkeypatch):
    """AC-3: end to end through the real SDK — the real init_sentry
    with a test DSN, the init interception overriding
    traces_sample_rate to 1.0 and injecting a capturing transport (no
    network), real httpx calls through a MockTransport to the two
    Resend Contacts endpoints, an ERROR log record and a captured
    message inside one transaction. No serialised envelope item carries
    the address; the two http breadcrumbs survive masked; the
    transaction keeps its two http.client spans."""
    import app.core.config as config
    import app.core.telemetry as telemetry

    envelopes = []

    class CapturingTransport(Transport):
        def capture_envelope(self, envelope):
            envelopes.append(envelope)

        def flush(self, timeout=None, callback=None):
            return True

    real_init = sentry_sdk.init

    def fake_init(*args, **kwargs):
        kwargs["traces_sample_rate"] = 1.0  # literal 0.1 in init_sentry
        kwargs["transport"] = CapturingTransport()
        return real_init(*args, **kwargs)

    monkeypatch.setattr(sentry_sdk, "init", fake_init)
    monkeypatch.setattr(config.settings, "SENTRY_DSN",
                        "https://public@sentry.test/1")
    telemetry.init_sentry()

    def handler(request):
        return httpx.Response(200, json={"ok": True})

    probe_log = logging.getLogger("app.test_sentry_address_scrub")
    try:
        with sentry_sdk.start_transaction(name="resend contacts e2e"):
            with httpx.Client(transport=httpx.MockTransport(handler)) as client:
                client.delete(f"https://api.resend.com/contacts/{PLAIN}")
                client.get("https://api.resend.com/contacts",
                           params={"email": PLUS})
            try:
                raise RuntimeError("resend probe")
            except RuntimeError:
                probe_log.exception("signup notify failed for %s", UNICODE)
            sentry_sdk.capture_message(f"manual for {ENCODED[PLAIN]}")
        sentry_sdk.flush()
    finally:
        # restore a disabled Sentry client (sentry_sdk.init with no DSN —
        # the real one, not the interception, so the test transport goes
        # with it) so no later test inherits a live client, even when a
        # capture path or assertion inside raises
        real_init()

    assert envelopes, "no envelopes captured"

    blobs = []
    http_crumbs = 0
    client_spans = 0
    for envelope in envelopes:
        for item in envelope.items:
            raw = item.get_bytes().decode("utf-8", "replace")
            blobs.append(raw)
            if item.type not in ("event", "transaction"):
                continue
            payload = json.loads(raw)
            if item.type == "event":
                crumbs = (payload.get("breadcrumbs") or {}).get("values") or []
                http_crumbs += sum(
                    1 for c in crumbs if c.get("category") == "httplib")
            else:
                client_spans += sum(
                    1 for s in payload.get("spans") or []
                    if s.get("op") == "http.client")

    whole = "\n".join(blobs)
    for needle in _needles():
        assert needle not in whole, (
            f"address form {needle!r} left the machine in an envelope"
        )
    assert http_crumbs >= 2, "http breadcrumbs were dropped, not masked"
    assert client_spans == 2, "http.client spans missing from the transaction"


def test_ac_4():
    """AC-4: masking runs in linear time on hostile input — measured,
    not argued (before_send / before_send_transaction run synchronously
    on the capturing thread, so a slow mask stalls that request). Each
    200,000-character pattern below goes through the shared masking
    function, scrub_pii and the before_send_transaction hook; every
    single call must stay under 0.5 s of wall clock."""
    from app.core.telemetry import (
        mask_addresses,
        mask_url_addresses,
        scrub_pii,
        scrub_transaction,
    )

    def url_value(value):
        out = scrub_pii({"breadcrumbs": [{"data": {"url": value}}]})
        return out["breadcrumbs"][0]["data"]["url"]

    # the three named URL-component cases of AC-1: the address is one
    # mask token, the structure around it byte-for-byte intact
    assert url_value("?email=a/b=c@x.se") == f"?email={MASK}", (
        "a local part carrying '/' and '=' must be masked whole, leaving "
        "nothing after '?email=' but the one mask token"
    )
    assert url_value("http://localhost/contacts/user@x.se") == \
        f"http://localhost/contacts/{MASK}", "dotless host must survive"
    assert url_value(
        "https://api.resend.com/contacts/user%2Btag%40example.se") == \
        f"https://api.resend.com/contacts/{MASK}"

    n = 200_000
    b64 = "qQ8v/B3mXzK+7LpW2=nR5sT0uY9eH1fJ4gA6oI8dCwE5rF2tG7hJ9k" * 5000
    patterns = [
        ("base64 followed by '@'", b64[: n - 1] + "@"),
        ("base64 followed by '%40example.se'", b64[: n - 14] + "%40example.se"),
        ("'@' repeated", "@" * n),
        ("'%40' repeated", ("%40" * (n // 3 + 1))[:n]),
        ("'x.y/%40' repeated", ("x.y/%40" * (n // 6 + 1))[:n]),
        ("'a.b/@' repeated", ("a.b/@" * (n // 5 + 1))[:n]),
        ("'.@' repeated", (".@" * (n // 2 + 1))[:n]),
        ("50-char atom run + '@x '",
         (("A" * 50 + "@x ") * (n // 53 + 1))[:n]),
        ("reviewer probe",
         "https://api.resend.com/contacts?email=" + "a.b/" * (n // 4)
         + "%40x.se"),
    ]

    seams = [
        ("free text, shared masking function", mask_addresses),
        ("url context, shared masking function", mask_url_addresses),
        ("free text, scrub_pii event message",
         lambda s: scrub_pii({"message": s})),
        ("url context, scrub_pii breadcrumb data url",
         lambda s: scrub_pii({"breadcrumbs": [{"data": {"url": s}}]})),
        ("span description, before_send_transaction hook",
         lambda s: scrub_transaction(
             {"spans": [{"op": "http.client", "description": s}]})),
        ("span data url, before_send_transaction hook",
         lambda s: scrub_transaction(
             {"spans": [{"op": "http.client", "description": "GET x",
                         "data": {"url": s}}]})),
    ]
    for pattern_name, hostile in patterns:
        assert len(hostile) >= n - 14, "hostile pattern shorter than planned"
        for seam_name, call in seams:
            started = time.perf_counter()
            call(hostile)
            elapsed = time.perf_counter() - started
            assert elapsed < 0.5, (
                f"{pattern_name} via {seam_name} took {elapsed:.3f}s — "
                "the mask must stay a linear scanner, no backtracking "
                "hot spot"
            )

    # and the reviewer probe collapses to exactly one mask token after
    # its query prefix, in either context
    probe = patterns[-1][1]
    assert url_value(probe) == f"https://api.resend.com/contacts?email={MASK}"
    assert mask_addresses(probe) == f"https:{MASK}"

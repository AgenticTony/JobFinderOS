"""Contract tests: sampled requests are scrubbed too, and email
addresses in a request's url and headers are masked
(task sentry-scrub-addresses-followup).

sentry-sdk's ASGI/Starlette integration attaches the incoming request —
method, url, query string, headers, cookies and the parsed JSON body —
to the transaction it samples for the call AND to any error event
raised while handling it (its event processors run for transactions
too). scrub_pii redacted data/body/cookies/query_string on error events
but left url and headers as they were, and scrub_transaction ignored
the request entirely: a sampled request reached Sentry with its whole
JSON body — CV text included — and its query string.

Every test here exercises the PUBLIC seams only: scrub_pii,
scrub_transaction (the before_send_transaction hook) and one end-to-end
run through the real SDK with a capturing transport (no network), like
tests/test_sentry_address_scrub.py.
"""

import copy
import json
from urllib.parse import quote, quote_plus

import sentry_sdk

# One distinctive made-up address per location in the fixture: the local
# parts appear nowhere else in this file's fixtures, so a substring scan
# for a local part can never hit unrelated content (a local part like
# "contact" would be swallowed by the "contacts" path segment).
_LOCAL_PARTS = (
    "urania",   # the url (percent-encoded, %40 separator)
    "quinte",   # query_string
    "dorian",   # data
    "brannon",  # body
    "corvin",   # cookies
    "reyna",    # the referer header
    "hesper",   # one other header
)
_DOMAIN = "example.se"

CV_IN_DATA = "CV draft kept in request data"
CV_IN_BODY = "a different CV draft kept in request body"

# What every masked address becomes (the telemetry module's fixed token).
_MASK = "[email masked]"


def _pocket():
    """The request/response dict: a different made-up address in every
    place Sentry's request interface carries one, plus a CV text under
    data and a different one under body."""
    return {
        "method": "POST",
        "url": f"https://api.local/contacts/urania%40{_DOMAIN}",
        "query_string": f"email=quinte@{_DOMAIN}&x=1",
        "data": {"cv_text": CV_IN_DATA, "contact": f"dorian@{_DOMAIN}"},
        "body": {"cv_text": CV_IN_BODY, "contact": f"brannon@{_DOMAIN}"},
        "cookies": {"session": f"corvin@{_DOMAIN}"},
        "headers": {
            "referer": f"https://app.local/x?email=reyna@{_DOMAIN}&y=2",
            "x-contact": f"from hesper@{_DOMAIN} today",
            "accept": "application/json",
            "user-agent": "jobfinderos-tests/1.0",
        },
    }


def test_ac_1():
    """scrub_pii and scrub_transaction treat the event's request and
    response the same way: data, body, cookies and query_string become
    '[redacted]', email addresses are masked in url and in every header
    value (a URL in a header value by component, other header text as
    free text) — and a request carrying none of that comes back equal."""
    from app.core.telemetry import scrub_pii, scrub_transaction

    for hook in (scrub_pii, scrub_transaction):
        for pocket in ("request", "response"):
            event = {"event_id": "ac1", pocket: _pocket()}
            out = hook(event)
            blob = json.dumps(out, ensure_ascii=False, default=str)

            # (1) No local part and neither CV text anywhere.
            for local in _LOCAL_PARTS:
                assert local not in blob, f"local part leaked: {local!r}"
            assert CV_IN_DATA not in blob, "CV text from data leaked"
            assert CV_IN_BODY not in blob, "CV text from body leaked"

            scrubbed = out[pocket]

            # (2) The four body-ish fields are dropped wholesale; the
            # method survives untouched.
            for key in ("data", "body", "cookies", "query_string"):
                assert scrubbed[key] == "[redacted]", key
            assert scrubbed["method"] == "POST"

            # (3) The url masked by component; the referer (a URL) by
            # component; the other header as free text; headers with no
            # address in them unchanged.
            assert scrubbed["url"] == f"https://api.local/contacts/{_MASK}"
            assert scrubbed["headers"]["referer"] == \
                f"https://app.local/x?email={_MASK}&y=2"
            assert scrubbed["headers"]["x-contact"] == f"from {_MASK} today"
            assert scrubbed["headers"]["accept"] == "application/json"
            assert scrubbed["headers"]["user-agent"] == "jobfinderos-tests/1.0"

        # (4) A request with no address and none of the four dropped keys
        # comes back equal to what went in.
        plain = {
            "method": "GET",
            "url": "https://api.local/contacts",
            "headers": {"accept": "application/json", "x-trace": "c0ffee"},
        }
        expected = {"request": copy.deepcopy(plain)}
        assert hook({"request": plain}) == expected

        # (5) No request, request None or {}, url and headers None:
        # equal, and nothing raises.
        for request in (None, {}, {"url": None, "headers": None,
                                   "method": "POST"}):
            event = {"request": request}
            expected = copy.deepcopy(event)
            assert hook(event) == expected
        assert hook({}) == {}

    # A breadcrumb's data url without an address stays exactly itself —
    # by equality, not as a substring.
    clean_url = "https://api.local/contacts/42?email=none&y=2"
    out = scrub_pii({"breadcrumbs": {"values": [
        {"category": "httplib", "type": "http", "data": {"url": clean_url}}]}})
    assert out["breadcrumbs"]["values"][0]["data"]["url"] == clean_url


def _test_dsn():
    return "https://public@sentry.example.test/1"


def _runtime_values():
    """The made-up values, assembled at run time: Sentry events can
    carry the source lines around an error, so a literal value written
    in this file could ride into the envelope that way."""
    local = "".join(("nel", "ida"))
    domain = "".join(("exam", "ple.se"))
    return {
        "local": local,
        "address": "@".join((local, domain)),
        "cv": " ".join(("guarded", "CV text", "about estuaries")),
    }


def _forbidden(values):
    """Every form of the address and of its local part that must not
    appear anywhere in a captured envelope, derived from the run-time
    values — never from the implementation."""
    forms = {
        values["address"],
        values["local"],
        values["address"].replace("@", "%40"),
        quote(values["local"], safe=""),
        quote_plus(values["local"]),
        values["cv"],
    }
    return forms | {form.lower() for form in forms}


class _CapturingTransport(sentry_sdk.transport.Transport):
    """Records every envelope; no network. A real Transport subclass —
    make_transport() silently drops any transport that is not one."""

    def __init__(self):
        super().__init__()
        self.envelopes = []

    def capture_envelope(self, envelope):
        self.envelopes.append(envelope)


def _build_app():
    """A small FastAPI app: one POST route that returns 200 and one that
    raises, both taking a JSON body."""
    from fastapi import FastAPI

    app = FastAPI()

    @app.post("/contacts/{contact}")
    async def ok(contact: str, payload: dict):
        return {"ok": True}

    @app.post("/boom/{contact}")
    async def boom(contact: str, payload: dict):
        raise ValueError("boom route failed on purpose")

    return app


async def _drive(app, values):
    """One successful and one failing POST through the ASGI transport,
    each carrying the address in the path, the query, the body, the
    referer, one other header and a cookie, and the CV text in the
    body."""
    import httpx

    request_kwargs = {
        "params": {"email": values["address"], "x": "1"},
        "json": {"cv_text": values["cv"], "note": values["address"]},
        "headers": {
            "referer": f"https://app.local/x?email={values['address']}&y=2",
            "x-contact": f"from {values['address']} today",
        },
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"session": values["address"]},
    ) as client:
        response = await client.post(f"/contacts/{values['address']}",
                                     **request_kwargs)
        assert response.status_code == 200
        try:
            await client.post(f"/boom/{values['address']}", **request_kwargs)
        except ValueError:
            pass  # the route's error, re-raised through the transport
        else:
            raise AssertionError("the boom route must raise through the transport")


def test_ac_2(monkeypatch):
    """End to end through the real SDK: whether a request to our API
    succeeds or fails, its body, query string and cookies never reach
    Sentry, and neither does an email address in its url or headers —
    the transactions and the error event keep request.method 'POST' and
    a request.url ending in '/[email masked]', so dropping the request
    or the event does not pass."""
    import asyncio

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

    values = _runtime_values()
    app = _build_app()  # after init: the ASGI middleware patch is live

    try:
        # isolation_scope(): the SDK forks an isolation scope per ASGI
        # request anyway; this keeps THIS test's breadcrumbs and spans
        # out of the global scope, so this file and
        # tests/test_sentry_address_scrub.py pass in either order.
        with sentry_sdk.isolation_scope():
            asyncio.run(_drive(app, values))
        sentry_sdk.flush(timeout=5)
    finally:
        # Restore a disabled Sentry client so no later test inherits it.
        real_init()

    envelopes = holder["transport"].envelopes
    assert envelopes, "nothing was captured — the test never exercised the SDK"

    events, transactions, blobs = [], [], []
    for envelope in envelopes:
        blobs.append(json.dumps(envelope.headers,
                                ensure_ascii=False, default=str))
        for item in envelope.items:
            blobs.append(json.dumps(item.headers,
                                    ensure_ascii=False, default=str))
            payload = item.payload.json if item.payload is not None else None
            if payload is None:
                continue
            blobs.append(json.dumps(payload, ensure_ascii=False, default=str))
            if item.type == "transaction" and isinstance(payload, dict):
                transactions.append(payload)
            elif item.type == "event" and isinstance(payload, dict):
                events.append(payload)

    assert len(transactions) == 2, (
        f"expected both request transactions, got {len(transactions)}")
    assert events, "no error event was captured for the failing route"

    for evt in transactions + events:
        request = evt.get("request")
        assert isinstance(request, dict), \
            "the request was dropped instead of scrubbed"
        assert request.get("method") == "POST"
        assert (request.get("url") or "").endswith(f"/{_MASK}"), request.get("url")

    everything = "\n".join(blobs)
    for form in _forbidden(values):
        assert form not in everything, f"made-up value leaked: {form!r}"

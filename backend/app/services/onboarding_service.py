"""Beta onboarding drip — signup trigger + erasure cleanup for Resend.

The daily "how to use this section" email series lives in a Resend
AUTOMATION (dashboard-editable copy, exact-day delays that a sleeping
free-tier API could never keep). This service is the app's half:

  - notify_signup(): on on_after_register, best-effort create the Resend
    contact and fire the `user.created` event the automation listens for.
    Gated by ONBOARDING_EMAILS_ENABLED (default off — the owner flips it
    when the automation copy is reviewed).
  - remove_contact(): on GDPR erasure, best-effort delete the contact so
    the drip never emails a deleted account. NOT gated by the enable
    flag — contacts may exist from a period when emails were on, so
    erasure attempts cleanup whenever the Resend key is present.
  - update_contact_first_name(): when the CV parse produces the user's
    name, push it onto the Resend contact so drip emails 2-6 greet
    the user personally (contacts start as first_name="there" — see
    notify_signup).

Both follow feedback_service.notify_owner's contract: never raise into
the caller (a signup must succeed, an erasure must complete), log the
outcome, return bool. Direct REST via httpx (already a dependency) —
the resend SDK's coverage of the Contacts/Events APIs is version-dependent,
the REST surface is the stable contract (resend.com/docs).
"""

import logging
import re

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

API = "https://api.resend.com"


# ---------------------------------------------------------------------------
# Log redaction — this service is the ONLY thing that knows the user's
# address is talking to Resend's Contacts API, whose REST surface puts the
# ADDRESS IN THE URL itself:
#
#     DELETE https://api.resend.com/contacts/{email}
#     GET    https://api.resend.com/contacts?email={email}
#
# httpx logs one INFO line per request, so without this the address lands
# in the application log on every contact call — including the call GDPR
# erasure makes to remove the contact. The record itself is worth keeping
# (it is how a Resend hiccup is correlated in time), so it is REWRITTEN,
# never suppressed: a logging.Filter on the httpx logger masks the address
# before any handler formats the record. Scope is deliberately narrow —
# only Resend contacts URLs are touched, so no other request line and no
# other logger's record is altered.
# ---------------------------------------------------------------------------
_RESEND_LOG_MASK = "[redacted-address]"
# The two URL shapes the Contacts API puts an address in. httpx renders a
# query-string address PERCENT-ENCODED (?email=a%40b.com), so the marker
# checked for is "@" OR "%40" — matching on a bare email pattern missed
# the encoded form.
_CONTACTS_URL_IN_LOG = re.compile(
    r"(?P<base>https?://api\.resend\.com/contacts)"
    r"(?:/(?P<path>[^\s?\"']*)|\?email=(?P<query>[^\s\"'&]*))"
)


def _mask_contacts_url(match: "re.Match[str]") -> str:
    value = match.group("path")
    separator = "/"
    if value is None:
        value = match.group("query")
        separator = "?email="
    if not (value and ("@" in value or "%40" in value)):
        # Not an address (e.g. PATCH /contacts/{contact_id}) — leave it.
        return match.group(0)
    return f"{match.group('base')}{separator}{_RESEND_LOG_MASK}"


def _redact_resend_contact_addresses(text: str) -> str:
    """Mask the address, but only inside a Resend contacts URL."""
    return _CONTACTS_URL_IN_LOG.sub(_mask_contacts_url, text)


class _ResendAddressRedaction(logging.Filter):
    """httpx request records: keep them, mask the address in them."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 — a malformed record still passes
            return True
        redacted = _redact_resend_contact_addresses(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True  # never suppress a record


def _install_request_log_redaction() -> None:
    """Idempotent: the filter is attached to the logger httpx emits on."""
    httpx_logger = logging.getLogger("httpx")
    if not any(
        isinstance(f, _ResendAddressRedaction) for f in httpx_logger.filters
    ):
        httpx_logger.addFilter(_ResendAddressRedaction())


# One event per language series: the English automation listens for
# user.created, the Swedish one for user.created-sv. notify_signup
# picks by the signup browser Accept-Language header (owner decision
# 2026-09-03: the audience is mostly Swedish job seekers; an explicit
# UI-locale signal can refine this later).
ONBOARDING_EVENT = "user.created"
ONBOARDING_EVENT_SV = "user.created-sv"


def _headers() -> dict:
    return {
        "Authorization": f"Bearer {settings.RESEND_API_KEY}",
        "Content-Type": "application/json",
    }


def _is_swedish(accept_language: str | None) -> bool:
    """True when the browser Accept-Language names Swedish anywhere.

    "sv-SE,sv;q=0.9,en;q=0.8" -> True; "en-GB,en;q=0.9" -> False.
    Absent (API clients, tests) -> False -> English series.
    """
    for part in (accept_language or "").split(","):
        tag = part.split(";")[0].strip().lower()
        if tag == "sv" or tag.startswith("sv-"):
            return True
    return False


def notify_signup(
    user_email: str,
    first_name: str | None = None,
    accept_language: str | None = None,
) -> bool:
    """Create-or-update the Resend contact, then fire the drip trigger.

    Returns True when BOTH calls succeeded. Any failure is logged and
    swallowed — registration must never fail because of onboarding.

    first_name defaults to "there": registration collects no name,
    the drip templates greet \"Hi {{{FIRST_NAME}}},\" and an empty
    contact field renders a dangling \"Hi ,\". The CV parse later
    replaces it with the real name (update_contact_first_name).

    The event language picks the series: a Swedish Accept-Language
    fires user.created-sv (Swedish templates), anything else
    user.created. The contact itself is shared and
    language-agnostic.
    """
    if not settings.ONBOARDING_EMAILS_ENABLED or not settings.RESEND_API_KEY:
        return False
    email = (user_email or "").strip().lower()
    if not email:
        return False

    contact_ok = False
    try:
        resp = httpx.post(
            f"{API}/contacts",
            headers=_headers(),
            json={"email": email, "first_name": first_name or "there"},
            timeout=10,
        )
        # 201 created, 200 updated — both fine; anything else is a soft
        # failure we log (the event fire below may still work for an
        # already-existing contact).
        contact_ok = resp.status_code in (200, 201)
        if not contact_ok:
            # Operation + status ONLY: these functions receive the address,
            # and Resend's error bodies echo it — an identifier or a
            # resp.text excerpt here would put it in the log.
            logger.warning(
                "onboarding: contact create failed -> HTTP %s", resp.status_code
            )
    except Exception:  # noqa: BLE001 — best-effort by contract
        logger.exception("onboarding: contact create failed")

    event = (
        ONBOARDING_EVENT_SV if _is_swedish(accept_language) else ONBOARDING_EVENT
    )
    try:
        resp = httpx.post(
            f"{API}/events",
            headers=_headers(),
            json={"type": event, "contact": {"email": email}},
            timeout=10,
        )
        if resp.status_code in (200, 201, 202):
            return True
        logger.warning(
            "onboarding: event fire failed -> HTTP %s", resp.status_code
        )
        return False
    except Exception:  # noqa: BLE001
        logger.exception("onboarding: event fire failed")
        return False


def update_contact_first_name(user_email: str, first_name: str) -> bool:
    """Sync the CV-parsed name onto the Resend contact.

    The drip templates greet with the reserved {{{FIRST_NAME}}}
    contact field (inline pipe fallbacks are broadcasts-only — the
    Templates API rejects them), and signup knows no name, so contacts
    start life as first_name="there". The CV parse is the first moment
    a real name exists — this pushes it so later drip emails greet
    the user personally. Gated like notify_signup: with the drip off
    there is no contact to update and every upload would log 404s.
    """
    if not settings.ONBOARDING_EMAILS_ENABLED or not settings.RESEND_API_KEY:
        return False
    email = (user_email or "").strip().lower()
    name = (first_name or "").strip()
    if not email or not name:
        return False
    try:
        lookup = httpx.get(
            f"{API}/contacts",
            headers=_headers(),
            params={"email": email},
            timeout=10,
        )
        if lookup.status_code != 200:
            logger.warning(
                "onboarding: contact lookup failed -> HTTP %s", lookup.status_code
            )
            return False
        found = ((lookup.json() or {}).get("data") or [None])[0]
        contact_id = (found or {}).get("id")
        if not contact_id:
            logger.info("onboarding: no Resend contact — name sync skipped")
            return False
        resp = httpx.patch(
            f"{API}/contacts/{contact_id}",
            headers=_headers(),
            json={"first_name": name},
            timeout=10,
        )
        if resp.status_code == 200:
            return True
        logger.warning(
            "onboarding: contact name sync failed -> HTTP %s", resp.status_code
        )
        return False
    except Exception:  # noqa: BLE001 — never fail a CV upload over this
        logger.exception("onboarding: contact name sync failed")
        return False


def remove_contact(user_email: str) -> bool:
    """Erase the Resend contact so the drip stops with the account.

    Deletes via the email PATH form — DELETE /contacts/{email}. The
    query-param form (DELETE /contacts?email=...) returns 405 and was
    silently never deleting anything (verified live 2026-09-03).
    200/204 = gone, 404 = never existed (e.g. emails never enabled) —
    both count as success for erasure purposes.
    """
    if not settings.RESEND_API_KEY:
        return False
    email = (user_email or "").strip().lower()
    if not email:
        return False
    try:
        resp = httpx.delete(
            f"{API}/contacts/{email}",
            headers=_headers(),
            timeout=10,
        )
        if resp.status_code in (200, 204, 404):
            return True
        logger.warning(
            "onboarding: contact delete failed -> HTTP %s", resp.status_code
        )
        return False
    except Exception:  # noqa: BLE001 — erasure must complete regardless
        logger.exception("onboarding: contact delete failed")
        return False


# Attached at import: the redaction has to be in place before the first
# Resend contact call this module makes (signup, name sync or the erasure
# cleanup) emits its httpx request record.
_install_request_log_redaction()

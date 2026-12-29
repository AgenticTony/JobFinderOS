"""WO-19 part F — backticks in a model reply never cost the reply, or
part of it.

Until part F ``AIService._parse_json`` unfenced a reply BEFORE parsing
it, so the first three backticks anywhere in the text were read as a
fence — a cover letter quoting code, a string holding "```json{}" — and
everything outside the cut was thrown away. A valid reply came back as
``{}``; worse, the cut could hand back ONE INNER OBJECT as the whole
reply. A fence that was never closed ate the reply's last character by
accident.

The seam stays ``AIService._parse_json``: every caller (match, tailor,
judge, extract, suggest) goes through it. These tests pin the new order
of the texts it tries, through the public operations where the contract
observes the cost (``tailor_application`` / ``judge_fabrication``, with
``AIService._complete`` patched — no network, no key), and pin the
records part F owes the work order and part D's file.

Every expected value here is written out by hand from the JSON
specification or the contract text — never recomputed the way the
implementation computes it.
"""

import logging
import re
from pathlib import Path

import pytest

from app.services.ai_service import AIService

# ── fixtures ────────────────────────────────────────────────────────────
PROFILE_CONTEXT = (
    "PROFILE FIXTURE: Fullstack developer, 6 years experience, based in "
    "Malmö. Skills: Python, React, Postgres."
)
CV_TEXT = (
    "CV FIXTURE\n"
    "Tony Example — Fullstack Developer\n"
    "- 2019-2025 Nordics Software AB: built billing services in Python\n"
    "Education: BSc Computer Science, Lund University, 2016\n"
)


# ── capture plumbing (the WO-19 D pattern) ──────────────────────────────

def _svc() -> AIService:
    """AIService without __init__ — no key, no httpx client. Harmless:
    _complete is patched, so the instance never touches the network."""
    return AIService.__new__(AIService)


def _record(calls, reply):
    def fake_complete(self, system_prompt, user_message, **kwargs):
        calls.append((system_prompt, user_message))
        return reply

    return fake_complete


def _patch_complete(monkeypatch, reply):
    calls = []
    monkeypatch.setattr(AIService, "_complete", _record(calls, reply))
    return calls


def _tailor(monkeypatch, reply, cv=CV_TEXT, profile=PROFILE_CONTEXT,
            posting="JOB FIXTURE: Python developer in Malmö."):
    """Run tailor_application with _complete patched; returns (calls, out)."""
    monkeypatch.setattr("app.services.ai_service.time.sleep", lambda s: None)
    calls = _patch_complete(monkeypatch, reply)
    out = _svc().tailor_application(profile_context=profile, cv_text=cv,
                                   job_description=posting)
    return calls, out


def _judge(monkeypatch, reply):
    monkeypatch.setattr("app.services.ai_service.time.sleep", lambda s: None)
    calls = _patch_complete(monkeypatch, reply)
    out = _svc().judge_fabrication(CV_TEXT, "PROFESSIONAL SUMMARY\ndoc")
    return calls, out


# ── AC-1 ────────────────────────────────────────────────────────────────

#: The contract's replies, each with the object it spells written out by
#: hand. Rows 1-4 are bare JSON whose own text carries backticks; 5-9
#: wrap such a reply in a fence or in prose; 10-11 open a fence that is
#: never closed.
REPLY_1 = '{"cover_letter": "Use ```x``` now", "n": 1}'
REPLY_1_OBJECT = {"cover_letter": "Use ```x``` now", "n": 1}
REPLY_2 = '{"a": "```json{}"}'
REPLY_2_OBJECT = {"a": "```json{}"}
#: Row 9's text carries a fence marker at its start and one at its end;
#: before part F the reply came back as its own {"k": "v"} inner object.
REPLY_9 = '{"a": "```json", "b": {"k": "v"}, "c": "```"}'
REPLY_9_OBJECT = {"a": "```json", "b": {"k": "v"}, "c": "```"}

BACKTICK_ROWS = [
    # Bare: the whole reply IS the JSON, backticks and all.
    pytest.param(REPLY_1, REPLY_1_OBJECT, id="bare-two-runs"),
    pytest.param(REPLY_2, REPLY_2_OBJECT, id="bare-json-fence-in-string"),
    pytest.param('{"a": "```[1]```"}', {"a": "```[1]```"},
                 id="bare-array-in-string"),
    pytest.param('{"cover_letter": "a ``` b", "meta": {"k": "v"}}',
                 {"cover_letter": "a ``` b", "meta": {"k": "v"}},
                 id="bare-inner-object-today"),
    # Wrapped in a fence: the fence is a LINE, backticks mid-string are
    # content.
    pytest.param("```json\n" + REPLY_1 + "\n```", REPLY_1_OBJECT,
                 id="json-fence"),
    pytest.param("```\n" + REPLY_1 + "\n```", REPLY_1_OBJECT,
                 id="plain-fence"),
    pytest.param("Here it is:\n" + REPLY_1 + "\nThanks", REPLY_1_OBJECT,
                 id="prose-wrapped"),
    pytest.param("```\n" + REPLY_2 + "\n```", REPLY_2_OBJECT,
                 id="plain-fence-json-in-string"),
    pytest.param("```\n" + REPLY_9 + "\n```", REPLY_9_OBJECT,
                 id="plain-fence-fence-markers-in-strings"),
    # A fence that is never closed runs to the end of the reply.
    pytest.param('```json\n{"a": "x"}', {"a": "x"},
                 id="unclosed-json-fence"),
    pytest.param('```\n{"a": "x"}', {"a": "x"}, id="unclosed-plain-fence"),
]


@pytest.mark.parametrize("reply,expected", BACKTICK_ROWS)
def test_ac_1(reply, expected):
    """_parse_json returns the whole JSON object of a reply whose text
    contains three backticks, and of a reply whose opening code fence is
    never closed: backticks inside the text never cost the reply or part
    of it."""
    assert AIService._parse_json(reply) == expected


# ── AC-2 ────────────────────────────────────────────────────────────────

#: (reply, expected result, ERROR records, WARNING records). The log
#: keeps WO-19 part E's rules: the parse-failure ERROR only when neither
#: the whole reply nor its fenced block parsed, the single repair warning
#: only when the attempt behind the returned result changed something.
LOG_ROWS = [
    # Fails today: the contract's bare reply 1 parsed to {} with one
    # ERROR; it is a valid reply and must now cost nothing at all.
    pytest.param(REPLY_1, REPLY_1_OBJECT, 0, 0, id="bare-two-runs"),
    # Holds today and must stay.
    pytest.param('```json\n{"first": 1}\n```\n```json\n{"second": 2}\n```',
                 {"first": 1}, 0, 0, id="two-json-blocks-first-wins"),
    pytest.param('[{"a": 1}]', {}, 0, 0, id="array-bare"),
    pytest.param('```json\n[{"a": 1}]\n```', {}, 0, 0, id="array-fenced"),
    pytest.param('{}', {}, 0, 0, id="empty-object"),
    # One ERROR, as today: nothing inside the fence parses either, and
    # there is no closing brace to rescue.
    pytest.param('```json\n{"a": "x"', {}, 1, 0, id="cut-off-in-fence"),
    # The ERROR is logged when neither the whole reply nor its fenced
    # block parsed — and a rescue by the outermost braces after that
    # still logs it, as today, beside part E's single repair warning.
    pytest.param('```json\n{"a": "x\\_y"} trailing\n```', {"a": "x_y"},
                 1, 1, id="braces-rescue-still-logs-error"),
]


@pytest.mark.parametrize("reply,expected,errors,warnings", LOG_ROWS)
def test_ac_2(reply, expected, errors, warnings, caplog):
    """Every reply the contract pins keeps today's result and log counts,
    except the one accepted change: a valid reply with backticks in its
    text no longer logs an ERROR it never earned."""
    with caplog.at_level(logging.WARNING, logger="app.services.ai_service"):
        assert AIService._parse_json(reply) == expected
    assert len([r for r in caplog.records
                if r.levelno == logging.ERROR]) == errors
    assert len([r for r in caplog.records
                if r.levelno == logging.WARNING]) == warnings


def test_ac_2_a_fence_that_parses_logs_no_error(caplog):
    """The ERROR belongs to the whole-reply and fenced-block failures
    only: a fenced reply rescued inside its own fence — part D's repair
    included — never logs one."""
    with caplog.at_level(logging.WARNING, logger="app.services.ai_service"):
        assert AIService._parse_json(
            '```json\n{"a": "x\\_y"}\n```') == {"a": "x_y"}
    assert [r.getMessage() for r in caplog.records
            if r.levelno == logging.ERROR] == []
    assert len([r for r in caplog.records
                if r.levelno == logging.WARNING]) == 1


# ── AC-3 ────────────────────────────────────────────────────────────────

#: A letter that quotes code: the exact text the seeker must get back.
LETTER_WITH_BACKTICKS = "I wrote ```print(1)``` daily."
TAILOR_BACKTICK_REPLY = (
    '{"cover_letter": "' + LETTER_WITH_BACKTICKS + '", '
    '"tailored_cv": "PROFESSIONAL SUMMARY\\nFullstack developer.", '
    '"changes_summary": ["Flyttade fram din Python-erfarenhet."]}'
)
TAILOR_BACKTICK_EXPECTED = {
    "cover_letter": LETTER_WITH_BACKTICKS,
    "tailored_cv": "PROFESSIONAL SUMMARY\nFullstack developer.",
    "changes_summary": ["Flyttade fram din Python-erfarenhet."],
}

#: The judge's reply: two entries, the first one's value carrying the
#: backticks.
JUDGE_BACKTICK_REPLY = (
    '{"unsupported": [{"claim": "uses ``` fences", '
    '"why": "the letter quotes code"}, {"claim": "Led the team", '
    '"why": "the CV names no team"}]}'
)
JUDGE_BACKTICK_EXPECTED = [
    {"claim": "uses ``` fences", "why": "the letter quotes code"},
    {"claim": "Led the team", "why": "the CV names no team"},
]
#: The same reply cut off before its last ']': still not a verdict.
JUDGE_BACKTICK_REPLY_CUT = JUDGE_BACKTICK_REPLY[: JUDGE_BACKTICK_REPLY.rindex("]")]


def test_ac_3(monkeypatch):
    """The fix reaches the seeker: through the public methods, with only
    _complete patched, a valid reply whose text carries backticks costs
    one call and keeps every character — and the judge still fails
    closed on a reply that does not parse."""
    calls, out = _tailor(monkeypatch, TAILOR_BACKTICK_REPLY)
    assert out == TAILOR_BACKTICK_EXPECTED
    assert len(calls) == 1, (
        f"a reply with backticks in its text must not pay the re-ask "
        f"cost (got {len(calls)} _complete calls)"
    )

    jcalls, unsupported = _judge(monkeypatch, JUDGE_BACKTICK_REPLY)
    assert unsupported == JUDGE_BACKTICK_EXPECTED
    assert len(jcalls) == 1

    # FAIL CLOSED, unchanged: the same reply cut off before its last ']'
    # is still a format failure, never a verdict.
    with pytest.raises(ValueError, match="Unparseable JSON"):
        _judge(monkeypatch, JUDGE_BACKTICK_REPLY_CUT)


# ── AC-4 ────────────────────────────────────────────────────────────────

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = BACKEND_DIR.parent
AI_SERVICE_PATH = BACKEND_DIR / "app" / "services" / "ai_service.py"
WO19_DOC_PATH = REPO_DIR / "docs" / "work-orders" / "WO-19-honest-gates.md"
WO19D_TEST_PATH = BACKEND_DIR / "tests" / "test_wo19d_json_repair.py"

#: The day part F was done, in both places the contract names it.
PART_F_DATE = "2026-12-29"

#: What part D's file said about a fenced reply, and what it says now.
RETIRED_WO19D_COMMENT = ("A fenced reply is unfenced first, then takes the "
                         "same two parses.")
CURRENT_WO19D_COMMENT = ("A fenced reply takes the same parses as any other: "
                         "the whole reply first, then its fenced block, then "
                         "the outermost braces.")


def _normalised(text: str) -> str:
    """Comment markers off, wrapping collapsed: the words are pinned, not
    the line shapes the source happens to break them at."""
    stripped = [re.sub(r"^(?:\s*#:?)+\s*", "", line)
                for line in text.splitlines()]
    return " ".join(" ".join(stripped).split())


def _section(doc: str, heading: str) -> str:
    """One '## ' section of the work order, heading to next heading."""
    start = doc.index(heading)
    end = doc.find("\n## ", start + 1)
    return doc[start:end if end != -1 else len(doc)]


def test_ac_4():
    """The records match the code: the work order gains a part F section
    dated the day of the work, _parse_json's docstring names the texts it
    tries in order, part D's file says the same, and no prompt moved."""
    doc = WO19_DOC_PATH.read_text(encoding="utf-8")
    wo19d = WO19D_TEST_PATH.read_text(encoding="utf-8")

    # A part F record sits directly after the part E section: the next
    # '## ' heading after part E's is part F's, dated the day of the work.
    after_e = doc[doc.index("## Execution record — part E"):]
    next_heading = after_e.split("\n## ", 1)[1].splitlines()[0]
    assert next_heading == f"Execution record — part F ({PART_F_DATE})", (
        next_heading
    )
    part_f_source = _section(doc, "## Execution record — part F")
    part_f = _normalised(part_f_source)

    # It says a valid reply with backticks in its text or an unclosed
    # fence was lost, and that one inner object could be returned as the
    # whole reply.
    assert "backticks" in part_f
    assert "was lost" in part_f
    assert "never closed" in part_f
    assert "one inner object" in part_f
    assert "as the whole reply" in part_f

    # It names the known limits and the accepted change from the
    # contract's out_of_scope — all three limits, and the one accepted
    # change.
    assert "fenced JSON array" in part_f
    assert "prose containing braces" in part_f
    assert "RecursionError" in part_f
    assert "surplus character" in part_f
    # No prompt text moved, in the record as in the code.
    assert "t4-92da8e21" in part_f
    assert "m2-7bc7123f" in part_f

    # The header status line names part F with the same date as the
    # heading, no longer says 'not started', and says of part C what
    # happened to it.
    status = doc[doc.index("> Priority:"):].splitlines()[0]
    assert f"**part F {PART_F_DATE}**" in status
    assert "not started" not in status
    assert "merged 2026-12-28 (#200, follow-up #201)" in status
    # Parts B, A, D and E keep their recorded dates.
    for part in ("part B", "part A", "part D", "part E"):
        assert part in status, part

    # The code: _parse_json no longer says a fenced reply 'is unfenced
    # first', and names the texts it tries in order.
    parse_doc = " ".join((AIService._parse_json.__doc__ or "").split())
    assert "is unfenced first" not in parse_doc
    assert "unfenced" not in parse_doc
    whole = parse_doc.index("the whole reply")
    fenced = parse_doc.index("the fenced block")
    braces = parse_doc.index("the outermost braces")
    assert whole < fenced < braces, parse_doc
    # The docstring still says what it returns and that it logs at most
    # one warning (part E's pin, unchanged).
    for required in ("Args:", "text:", "Returns:", "{}", "every string",
                     "at most one WARNING"):
        assert required in parse_doc, required

    # Part D's file: the comment about a fenced reply is reworded to
    # match, and that is the only edit it carries.
    assert RETIRED_WO19D_COMMENT not in _normalised(wo19d)
    assert CURRENT_WO19D_COMMENT in _normalised(wo19d)

    # No prompt text changed: both version pins hold.
    assert AIService.tailoring_prompt_version() == "t4-92da8e21"
    assert AIService.matching_prompt_version() == "m2-7bc7123f"
    assert AIService.TAILORING_PROMPT_MAJOR == "t4"
    assert AIService.TAILOR_INPUT_COMPOSITION_VERSION == 4
    assert AIService.MATCHING_PROMPT_MAJOR == "m2"
    assert AIService.MATCHING_INPUT_COMPOSITION_VERSION == 3

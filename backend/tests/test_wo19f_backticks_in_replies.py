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
import time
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
    # Wrapped in a fence: a fence is a marker, so backticks mid-string
    # are content.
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
    # Review round 1: an opening fence that does not start its line. The
    # first part F head saw a fence only there, took the closing fence for
    # the opener and read what came AFTER the block. Main reads each of
    # these; every expected value is the object the reply spells.
    pytest.param('Here it is: ```json\n{"a": "x"}\n```', {"a": "x"},
                 id="opener-after-prose-json"),
    pytest.param('Here it is: ```\n{"a": "x"}\n```', {"a": "x"},
                 id="opener-after-prose-plain"),
    pytest.param('Here it is: ```json\n{"a": "x"}\n```\nHope this helps.',
                 {"a": "x"}, id="opener-after-prose-then-prose"),
    pytest.param('> ```json\n{"a": "x"}\n```', {"a": "x"},
                 id="opener-in-blockquote"),
    pytest.param('- ```json\n{"a": "x"}\n```', {"a": "x"},
                 id="opener-in-list-item"),
    pytest.param('**JSON:** ```json\n{"a": "x"}\n```', {"a": "x"},
                 id="opener-after-bold-label"),
    pytest.param('For {name}: ```json\n{"a": "x"}\n```', {"a": "x"},
                 id="brace-in-prose-before-block"),
    # The first block wins, as it does for two ```json blocks.
    pytest.param('A: ```json\n{"a": "x"}\n```\nB: ```json\n{"b": 2}\n```',
                 {"a": "x"}, id="two-mid-line-blocks-first-wins"),
    # What follows the block never becomes the answer — here the very
    # object that reads as a clean verdict.
    pytest.param('Here: ```json\n{"unsupported": [{"claim": "c"}]}\n```\n'
                 'A clean one would be {"unsupported": []}',
                 {"unsupported": [{"claim": "c"}]},
                 id="prose-with-braces-after-block"),
    pytest.param('Here: ```json\n{"unsupported": [{"claim": "c"}]}\n```\n'
                 '{"unsupported": []}',
                 {"unsupported": [{"claim": "c"}]}, id="object-after-block"),
    # A closing fence on the JSON's own line.
    pytest.param('```json\n{"a": "x"} ```\nfill in {name}', {"a": "x"},
                 id="closer-on-json-line"),
    pytest.param('```json{"a": "x"} ``` fill in {name}', {"a": "x"},
                 id="one-line-block"),
    # Review round 1, own attack: the block ends at the fence that closes
    # valid JSON, wherever that one sits. Every fence before it sits
    # inside a string value, so the text up to it is not JSON.
    pytest.param('```json\n{"cover_letter": "Run:\n```\nnpm test\n```\n'
                 'then call me.", "n": 1}\n```',
                 {"cover_letter": "Run:\n```\nnpm test\n```\nthen call me.",
                  "n": 1}, id="own-line-fences-inside-a-string"),
    pytest.param('Here it is: ```\n{"a": "x```", "b": {"k": "v"}}\n```',
                 {"a": "x```", "b": {"k": "v"}},
                 id="backticks-in-string-before-inner-object"),
    pytest.param('```json\n{"a": "x```"} ``` done', {"a": "x```"},
                 id="backticks-then-closer-on-json-line"),
    pytest.param('````json\n{"a": "x"}\n```', {"a": "x"},
                 id="four-backtick-opener"),
    # A fence whose block holds no bracket is passed over: a code sample,
    # a note, a run of backticks in prose. The JSON block behind it is
    # read as the block, and the first block that could be JSON wins.
    pytest.param('```\nprint(1)\n```\n```json\n{"a": "x"}\n```',
                 {"a": "x"}, id="code-block-before-block"),
    pytest.param('```\nSome notes.\n```\n```json\n{"a": "x"}\n```',
                 {"a": "x"}, id="notes-block-before-block"),
    pytest.param('```\nUnclosed notes\n```json\n{"a": "x"}\n```',
                 {"a": "x"}, id="unclosed-notes-before-block"),
    pytest.param('Use ``` for code.\n```json\n{"a": "x"}\n```',
                 {"a": "x"}, id="backticks-in-prose-before-block"),
    pytest.param('The ```json``` block:\n```json\n{"a": "x"}\n```',
                 {"a": "x"}, id="json-markers-in-prose-before-block"),
    pytest.param('```\n{"first": 1}\n```\n```json\n{"second": 2}\n```',
                 {"first": 1}, id="plain-block-then-json-block-first-wins"),
    # The reply's JSON began before its first fence, so nothing after
    # that fence is the answer. A reply that spells one object before
    # the fence and another after it has none: {}.
    pytest.param('{"a": "x ``` y"}\nThanks', {"a": "x ``` y"},
                 id="bare-backticks-in-string-then-prose"),
    pytest.param('{"a": "x"}\n```\n{"second": 2}', {},
                 id="object-then-stray-fence-then-object"),
    pytest.param('{"a": "x\\_y"}\n```\n{"second": 2}', {},
                 id="repaired-object-then-stray-fence-then-object"),
    pytest.param('~~~json\n{"a": "x ``` y"}\n```\n{"second": 2}', {},
                 id="tilde-block-backticks-inside-then-object"),
    pytest.param('[{"a": "x ``` y"}] thanks!', {},
                 id="array-backticks-in-string-then-prose"),
    pytest.param('Result:\n[{"a": "x ``` y"}]\nThanks', {},
                 id="prose-then-array-backticks-in-string"),
    # A string is open when the fence comes: JSON began before it all
    # the same.
    pytest.param('Result:\n["```", {"a": "```json"}]\nThanks', {},
                 id="prose-then-array-open-string"),
    # JSON that is malformed but balanced — neither complete nor cut
    # off — began before the fence all the same.
    pytest.param('{"a": 1 "b": 2}\n```\n{"second": 2}', {},
                 id="malformed-object-then-stray-fence-then-object"),
    pytest.param('Here it is:\n{"a": 1 "b": 2}\n```\n{"second": 2}', {},
                 id="prose-then-malformed-object-then-stray-fence"),
    pytest.param('{"unsupported": [{"claim": "c"} "x": 1}\n```\n'
                 '{"unsupported": []}', {},
                 id="malformed-verdict-then-stray-fence-then-clean"),
    # ... and so does JSON whose keys are not quoted.
    pytest.param('Here it is:\n{unsupported: []}\n```\n'
                 '{"unsupported": [{"claim": "c"}]}', {},
                 id="unquoted-key-object-then-stray-fence-then-object"),
    # A colon OUTSIDE the prose brace is not a key: the block is read.
    pytest.param('Note {a}:\n```json\n{"a": "x"}\n```', {"a": "x"},
                 id="prose-brace-then-colon-before-block"),
    # An array block before the JSON block — one with no object inside
    # it: the first block wins, and an array is never unwrapped.
    pytest.param('```\n[1, 2]\n```\n```json\n{"second": 2}\n```',
                 {}, id="array-block-then-json-block"),
    # The same array inside a fence, with text after it inside the
    # fence: its braces are not rescued either.
    pytest.param('```json\n[{"a": "x ``` y"}] trailing\n```', {},
                 id="fenced-array-backticks-in-string-then-text"),
    # An empty array is a reply too: the fence after it opens nothing.
    pytest.param('[] ``` {"second": 2}', {},
                 id="empty-array-then-stray-fence-then-object"),
    # The reply opens like JSON and its fence sits inside a string
    # value, whatever brace or escaped quote that string holds.
    pytest.param('{"a": "x}``` {"second": 2}', {},
                 id="brace-inside-string-then-fence-then-object"),
    pytest.param('{"a": "x\\"}``` {"second": 2}', {},
                 id="escaped-quote-inside-string-then-fence-then-object"),
    # More backtick runs than the parser tries fences for: still the
    # whole object, through the outermost braces.
    pytest.param('```json\n{"cover_letter": "' + "```code``` here. " * 50
                 + '"}\n```',
                 {"cover_letter": "```code``` here. " * 50},
                 id="hundred-backtick-runs-in-a-string"),
]

#: Replies main reads and this parser does not, on purpose. Each carries
#: a bracket before its first fence and a fenced block after it, and
#: nothing in the text tells that bracket from a verdict followed by a
#: stray fence. They come back {}, never the object behind the fence:
#: a decoy would be the worse miss. All four are "prose containing
#: braces" in the work order's list of known limits.
KNOWN_LIMIT_ROWS = [
    pytest.param('```\nSome notes {in braces}.\n```\n```json\n{"a": "x"}\n```',
                 id="notes-with-braces-before-block"),
    pytest.param('The schema is {"unsupported": []}. Verdict:\n```json\n'
                 '{"unsupported": [{"claim": "c"}]}\n```',
                 id="object-in-prose-before-block"),
    pytest.param('It is {} when clean. Verdict:\n```json\n'
                 '{"unsupported": [{"claim": "c"}]}\n```',
                 id="empty-object-in-prose-before-block"),
    pytest.param('Returns {unsupported: list}. Verdict:\n```json\n'
                 '{"unsupported": [{"claim": "c"}]}\n```',
                 id="colon-brace-group-in-prose-before-block"),
]


@pytest.mark.parametrize("reply,expected", BACKTICK_ROWS)
def test_ac_1(reply, expected):
    """_parse_json returns the whole JSON object of a reply whose text
    contains three backticks, and of a reply whose opening code fence is
    never closed: backticks inside the text never cost the reply or part
    of it."""
    assert AIService._parse_json(reply) == expected


@pytest.mark.parametrize("reply", KNOWN_LIMIT_ROWS)
def test_ac_1_known_limits_fail_closed(reply):
    """The replies main reads and this parser does not come back {},
    never another object. A change here is a change to the work order's
    list of known limits and belongs in its part F record."""
    assert AIService._parse_json(reply) == {}


def test_ac_1_a_wall_of_fences_costs_no_time():
    """The parser tries each of a block's next fences as its end. Without
    a cap a malformed reply made of fences cost time that grew with the
    square of its length — 5.3 seconds for this one, measured on
    2026-12-30, against 0.04 ms on main. The reply still has no answer;
    it must just not stall the worker that reads it."""
    reply = '```json\n{"a": "x' + "\n```" * 20000
    assert len(reply) > 75000
    started = time.perf_counter()
    assert AIService._parse_json(reply) == {}
    elapsed = time.perf_counter() - started
    assert elapsed < 1.0, f"a wall of fences took {elapsed:.2f} s"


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
    # Review round 1: a block that opens after prose on the same line, or
    # closes on the JSON's own line, is found by the block itself — no
    # rescue, so no ERROR, as on main. The last row came back as the
    # object AFTER the block, and logged nothing at all.
    pytest.param('Here it is: ```json\n{"a": "x"}\n```', {"a": "x"},
                 0, 0, id="opener-after-prose-json"),
    pytest.param('A: ```json\n{"a": "x"}\n```\nB: ```json\n{"b": 2}\n```',
                 {"a": "x"}, 0, 0, id="two-mid-line-blocks-first-wins"),
    pytest.param('Here: ```json\n{"unsupported": [{"claim": "c"}]}\n```\n'
                 '{"unsupported": []}',
                 {"unsupported": [{"claim": "c"}]}, 0, 0,
                 id="object-after-block"),
    pytest.param('```json\n{"a": "x"} ```\nfill in {name}', {"a": "x"},
                 0, 0, id="closer-on-json-line"),
    pytest.param('```json{"a": "x"} ``` fill in {name}', {"a": "x"},
                 0, 0, id="one-line-block"),
    # The block is read behind fences that sit inside a string value, up
    # to its closing one: no rescue, so no ERROR — as main reads a fenced
    # reply whose strings are plain.
    pytest.param("```json\n" + REPLY_1 + "\n```", REPLY_1_OBJECT, 0, 0,
                 id="json-fence"),
    pytest.param('```json\n{"cover_letter": "Run:\n```\nnpm test\n```\n'
                 'then call me.", "n": 1}\n```',
                 {"cover_letter": "Run:\n```\nnpm test\n```\nthen call me.",
                  "n": 1}, 0, 0, id="own-line-fences-inside-a-string"),
    pytest.param('```json\n{"cover_letter": "' + "```code``` here. " * 10
                 + '"}\n```',
                 {"cover_letter": "```code``` here. " * 10}, 0, 0,
                 id="twenty-backtick-runs-in-a-string"),
    pytest.param('````json\n{"a": "x"}\n```', {"a": "x"}, 0, 0,
                 id="four-backtick-opener"),
    # A block with no bracket is passed over and the JSON block read as
    # the block: main read these without an ERROR, and so does this.
    pytest.param('```\nprint(1)\n```\n```json\n{"a": "x"}\n```',
                 {"a": "x"}, 0, 0, id="code-block-before-block"),
    pytest.param('```\nSome notes.\n```\n```json\n{"a": "x"}\n```',
                 {"a": "x"}, 0, 0, id="notes-block-before-block"),
    pytest.param('```\nUnclosed notes\n```json\n{"a": "x"}\n```',
                 {"a": "x"}, 0, 0, id="unclosed-notes-before-block"),
    pytest.param('Use ``` for code.\n```json\n{"a": "x"}\n```',
                 {"a": "x"}, 0, 0, id="backticks-in-prose-before-block"),
    pytest.param('The ```json``` block:\n```json\n{"a": "x"}\n```',
                 {"a": "x"}, 0, 0, id="json-markers-in-prose-before-block"),
    pytest.param('```\n{"first": 1}\n```\n```json\n{"second": 2}\n```',
                 {"first": 1}, 0, 0,
                 id="plain-block-then-json-block-first-wins"),
    # The walk stops at the first block that could be JSON. This one is
    # cut off, so the reply has no answer and the clean block behind it
    # is never read: {} after one ERROR.
    pytest.param('```\n{"a": "x"\n```\n```json\n{"second": 2}\n```', {},
                 1, 0, id="cut-off-block-then-object"),
    # The JSON began before the fence: nothing after it is tried, and
    # the whole reply's braces span two objects.
    pytest.param('{"a": "x"}\n```\n{"second": 2}', {}, 1, 0,
                 id="object-then-stray-fence-then-object"),
    pytest.param('[{"a": "x ``` y"}] thanks!', {}, 1, 0,
                 id="array-backticks-in-string-then-prose"),
    pytest.param('{"a": "x ``` y"}\nThanks', {"a": "x ``` y"}, 1, 0,
                 id="bare-backticks-in-string-then-prose"),
    # An array is told by the reply's FIRST bracket. This reply's first
    # bracket opens its object; the array is a value inside it, and the
    # rescue still reads the object.
    pytest.param('Here it is:\n{"score": 85, "matched_skills": ["Python"]}'
                 ' trailing\n```',
                 {"score": 85, "matched_skills": ["Python"]}, 1, 0,
                 id="array-inside-object-then-stray-fence"),
    # A fence that is never closed runs to the end of the reply, as the
    # block itself: no rescue, so no ERROR. Main cut the last character
    # off and logged one.
    pytest.param('```json\n{"a": "x"}', {"a": "x"}, 0, 0,
                 id="unclosed-json-fence"),
    pytest.param('```\n{"a": "x"}', {"a": "x"}, 0, 0,
                 id="unclosed-plain-fence"),
    # A bracket in the prose before the fence keeps the whole reply's
    # braces from spanning one object; the fenced text's braces still
    # rescue the block, as main's did.
    pytest.param('For {name}: ```json\n{"a": "x\\_y"} trailing\n```',
                 {"a": "x_y"}, 1, 1, id="brace-in-prose-braces-rescue"),
    # A citation in the prose is not the reply's JSON begun: the block
    # is read, with no ERROR, as on main.
    pytest.param('As shown in [1]:\n```json\n{"a": "x"}\n```',
                 {"a": "x"}, 0, 0, id="array-in-prose-before-block"),
    pytest.param('{"a": 1 "b": 2}\n```\n{"second": 2}', {}, 1, 0,
                 id="malformed-object-then-stray-fence-then-object"),
    # The whole reply is tried first, its braces too, so when nothing
    # parses the last attempt is the fenced text's. Here that is the
    # one that repaired a backslash, and part E's single warning says
    # so. The whole reply's braces stop at the prose brace first and
    # repair nothing.
    pytest.param('For {name}: ```json\n{"a": "x\\_y"}{"k": "v"}', {}, 1, 1,
                 id="warning-counts-describe-the-last-fenced-attempt"),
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


#: Review round 1, through the judge: a fenced verdict that does not open
#: at the start of its line, and what follows its block. The second and
#: third replies end with the very object that reads as a clean verdict.
JUDGE_FENCED_VERDICTS = [
    pytest.param('Here: ```json\n{"unsupported": [{"claim": "c"}]}\n```\n'
                 'A clean one would be {"unsupported": []}',
                 [{"claim": "c"}], id="prose-with-braces-after-block"),
    pytest.param('Here: ```json\n{"unsupported": [{"claim": "c"}]}\n```\n'
                 '{"unsupported": []}',
                 [{"claim": "c"}], id="object-after-block"),
    pytest.param('A: ```json\n{"unsupported": [{"claim": "c"}]}\n```\n'
                 'B: ```json\n{"unsupported": []}\n```',
                 [{"claim": "c"}], id="two-mid-line-blocks-first-wins"),
    pytest.param('```json\n{"unsupported": [{"claim": "c"}]} ```\n'
                 'fill in {name}',
                 [{"claim": "c"}], id="closer-on-json-line"),
]


@pytest.mark.parametrize("reply,expected", JUDGE_FENCED_VERDICTS)
def test_ac_3_a_fenced_verdict_is_read_whatever_sits_around_it(
        monkeypatch, reply, expected):
    """A flagged document is reported as flagged from its own block, on one
    call: neither the line the fence shares with prose nor what follows
    the block turns the verdict into the clean one."""
    calls, unsupported = _judge(monkeypatch, reply)
    assert unsupported == expected
    assert len(calls) == 1


def _judge_must_raise(monkeypatch, reply):
    """judge_fabrication on the reply, with _complete patched to return
    THAT reply: the format failure it must raise, on one call."""
    calls = _patch_complete(monkeypatch, reply)
    with pytest.raises(ValueError, match="Unparseable JSON"):
        _svc().judge_fabrication(CV_TEXT, "PROFESSIONAL SUMMARY\ndoc")
    assert len(calls) == 1, (
        f"the judge raises on an unreadable verdict and never re-asks "
        f"(got {len(calls)} _complete calls)"
    )


#: A verdict's block that is cut off, with the clean verdict after it —
#: bare, in prose with braces, behind a closer on its own line.
CUT_OFF_THEN_CLEAN = [
    pytest.param(('Here: ```json\n{"unsupported": [{"claim": "c"\n```\n'
                 '{"unsupported": []}'), id="object-after-block"),
    pytest.param(('Here: ```json\n{"unsupported": [{"claim": "c"\n```\n'
                 'A clean one would be {"unsupported": []}'),
                 id="prose-with-braces-after-block"),
    pytest.param(('```json\n{"unsupported": [{"claim": "c"} ```\n'
                 '{"unsupported": []}'), id="closer-on-json-line"),
    pytest.param('```\n{"unsupported": [{"claim": "c"\n```\n```json\n'
                 '{"unsupported": []}\n```', id="plain-block-then-json-block"),
]


@pytest.mark.parametrize("reply", CUT_OFF_THEN_CLEAN)
def test_ac_3_a_cut_off_fenced_verdict_never_reads_clean(monkeypatch, reply):
    """FAIL CLOSED: the verdict's own block is cut off and the text after
    it spells a clean verdict. The reply has no verdict to give, so the
    judge raises — it never returns the clean list."""
    _judge_must_raise(monkeypatch, reply)


#: The flagged verdict whole, then a fence that opens nothing, then the
#: clean verdict — the shape the first head read as clean, with no log
#: line at all.
STRAY_FENCE_THEN_CLEAN = [
    pytest.param('{"unsupported": [{"claim": "c"}]}\n```\n'
                 '{"unsupported": []}', id="stray-plain-fence"),
    pytest.param('{"unsupported": [{"claim": "c"}]}\n```json\n'
                 '{"unsupported": []}\n```', id="stray-json-fence"),
    pytest.param('{"unsupported": [{"claim": "c"}]} done\n```\n'
                 '{"unsupported": []}', id="word-after-verdict"),
    pytest.param('{"unsupported": [{"claim": "c"} "x": 1}\n```\n'
                 '{"unsupported": []}', id="malformed-verdict"),
]


@pytest.mark.parametrize("reply", STRAY_FENCE_THEN_CLEAN)
def test_ac_3_a_stray_fence_never_turns_a_verdict_clean(monkeypatch, reply):
    """FAIL CLOSED: the text before the fence spells one verdict and the
    text after it another, so the reply has none: the judge raises, it
    never returns the clean list."""
    _judge_must_raise(monkeypatch, reply)


#: A tailor reply behind a code block, and one whose letter quotes a
#: hundred runs of code.
LETTER_100 = "```code``` here. " * 50
TAILOR_BEHIND_CODE_REPLY = (
    '```\ngit status\n```\n```json\n'
    '{"cover_letter": "I run ```git status``` before every commit.", '
    '"tailored_cv": "PROFESSIONAL SUMMARY\\nFullstack developer.", '
    '"changes_summary": ["Flyttade fram din Python-erfarenhet."]}\n```'
)
TAILOR_BEHIND_CODE_EXPECTED = {
    "cover_letter": "I run ```git status``` before every commit.",
    "tailored_cv": "PROFESSIONAL SUMMARY\nFullstack developer.",
    "changes_summary": ["Flyttade fram din Python-erfarenhet."],
}


@pytest.mark.parametrize("reply,expected", [
    pytest.param(TAILOR_BEHIND_CODE_REPLY, TAILOR_BEHIND_CODE_EXPECTED,
                 id="code-block-before-block"),
    pytest.param('```json\n{"cover_letter": "' + LETTER_100
                 + '", "tailored_cv": "CV."}\n```',
                 {"cover_letter": LETTER_100, "tailored_cv": "CV.",
                  "changes_summary": []},
                 id="hundred-backtick-runs-in-the-letter"),
])
def test_ac_3_the_whole_letter_reaches_the_seeker(monkeypatch, reply,
                                                  expected):
    """Through the tailor: the JSON block behind a code block, and a
    letter that quotes a hundred runs of code, reach the seeker whole on
    one call. On main both cost three _complete calls and raised — a
    failed draft (measured on 737249c, 2026-12-30)."""
    calls, out = _tailor(monkeypatch, reply)
    assert out == expected
    assert len(calls) == 1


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

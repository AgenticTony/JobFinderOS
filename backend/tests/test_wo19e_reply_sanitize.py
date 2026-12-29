"""WO-19 part E — a parsed reply never carries a character that breaks a
letter, a PDF or a database write.

Part D made ``AIService._parse_json`` repair a stray backslash before
giving up. What survives the parse can still be unpublishable: a control
character (backspace, NUL, DEL) silently eats the letter beside it in a
rendered document, and a lone surrogate cannot be encoded as UTF-8 at
all — it kills the PDF build and the database write downstream.

The seam stays ``AIService._parse_json``: every caller (match, tailor,
judge, extract, suggest) goes through it. These tests pin the cleaning
there, through the public operations where the contract observes the
log discipline (``tailor_application``, with ``AIService._complete``
patched — no network, no key), and pin the explanation corrections part
E owes part D's record.

Every expected value here is written out by hand from the JSON
specification or the contract text — never recomputed the way the
implementation computes it.
"""

import json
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

#: Distinctive strings that must never reach a log record.
REPLY_MARKER = "ZZREPLY-PRIVACY-MARKER-ZZ"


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


def _every_string(obj):
    """Every string in a parsed result, at any depth: dict keys, dict
    values, list items."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for key, value in obj.items():
            yield key
            yield from _every_string(value)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            yield from _every_string(item)


# ── AC-1 ────────────────────────────────────────────────────────────────

#: (raw reply handed to _parse_json, what it must return). Every expected
#: dict is written by hand from the JSON specification: the escape forms
#: decode exactly as JSON says, then the characters that cannot ride into
#: a letter, a PDF or a database row are gone — control characters other
#: than tab/newline/carriage return removed, lone surrogates replaced by
#: U+FFFD, a valid surrogate pair kept as the one code point it names.
CLEAN_ROWS = [
    # The contract's parametrised rows.
    pytest.param('{"a": "x\\bold"}', {"a": "xold"}, id="backspace-from-b"),
    pytest.param('{"a": "x\\fold"}', {"a": "xold"}, id="form-feed-from-f"),
    pytest.param('{"a": "x\x01y"}', {"a": "xy"}, id="raw-u+0001"),
    pytest.param('{"a": "x\\u0000y"}', {"a": "xy"}, id="nul-from-u0000"),
    pytest.param('{"a": "\\ud800"}', {"a": "�"},
                 id="lone-ud800-replaced"),
    pytest.param('{"a": "\\udc00"}', {"a": "�"},
                 id="lone-udc00-replaced"),
    pytest.param('{"a": "\\ud83d\\ude00"}', {"a": "\U0001F600"},
                 id="valid-pair-kept-as-emoji"),
    pytest.param('{"a": "x\\ty\\nz\\rz"}', {"a": "x\ty\nz\rz"},
                 id="tab-newline-cr-kept"),
    pytest.param(
        '{"outer": [{"t": "x\\bold", "tags": ["p\\fq", "\\ud800"]},'
        ' {"t": "\\u0000z", "note": "\\ud83d\\ude00"}]}',
        {"outer": [{"t": "xold", "tags": ["pq", "�"]},
                   {"t": "z", "note": "\U0001F600"}]},
        id="nested-list-of-dicts"),
    # U+007F (DEL) goes with the C0 controls.
    pytest.param('{"a": "x\\u007fy"}', {"a": "xy"}, id="del-u+007f"),
    # A dict KEY is a string in the result like any other.
    pytest.param('{"x\\u0001k": 1}', {"xk": 1}, id="dict-key-cleaned"),
    # Non-string values are untouched.
    pytest.param(
        '{"n": 7, "f": 2.5, "t": true, "no": false, "z": null,'
        ' "s": "x\\by"}',
        {"n": 7, "f": 2.5, "t": True, "no": False, "z": None, "s": "xy"},
        id="non-strings-untouched"),
    # Two keys that become one after cleaning: the key that needed no
    # cleaning keeps its value, in either order, at any depth. Before the
    # review fix the later key always won, and the 'clean-key-first' rows
    # came back as {'cover_letter': ''} — the letter json.loads keeps,
    # lost.
    pytest.param('{"cover_letter": "real", "cover_letter\\u0000": ""}',
                 {"cover_letter": "real"}, id="clean-key-first"),
    pytest.param('{"cover_letter\\u0000": "", "cover_letter": "real"}',
                 {"cover_letter": "real"}, id="clean-key-last"),
    pytest.param('{"outer": [{"cover_letter": "real",'
                             ' "cover_letter\\u0000": ""}]}',
                 {"outer": [{"cover_letter": "real"}]},
                 id="clean-key-first-nested"),
    pytest.param('{"outer": [{"cover_letter\\u0000": "",'
                             ' "cover_letter": "real"}]}',
                 {"outer": [{"cover_letter": "real"}]},
                 id="clean-key-last-nested"),
    # Two keys that both needed cleaning: the last one wins, as
    # json.loads does for a repeated key.
    pytest.param('{"a\\u0000": 1, "a\\u0001": 2}', {"a": 2},
                 id="both-cleaned-last-wins"),
    pytest.param('{"a\\u0001": 2, "a\\u0000": 1}', {"a": 1},
                 id="both-cleaned-last-wins-reversed"),
]


@pytest.mark.parametrize("reply,expected", CLEAN_ROWS)
def test_ac_1(reply, expected):
    """_parse_json cleans every string it returns, at any depth: control
    characters other than tab/newline/carriage return removed, lone
    surrogates replaced by U+FFFD, and every surviving string encodes
    as UTF-8."""
    result = AIService._parse_json(reply)
    assert result == expected
    for value in _every_string(result):
        value.encode("utf-8")


def test_ac_1_leaves_a_clean_reply_alone():
    """A result with nothing to clean is returned equal to what
    json.loads returns — the cleaning is not a rewriter of clean
    replies."""
    for reply in ['{"a": "caf\\u00e9"}', '{"a": "x\\ty"}',
                  '{"a": "line1\nline2"}', '{"n": [1, 2.5, true, null]}']:
        assert AIService._parse_json(reply) == json.loads(reply, strict=False)


def test_ac_1_two_keys_become_one(monkeypatch):
    """Two keys that become the same after cleaning never cost the value
    under the key that needed no cleaning — wherever it comes, and end to
    end: the letter json.loads keeps is the letter the caller gets, on
    one call. Before the review fix {"cover_letter": "real",
    "cover_letter\\u0000": ""} came back as {'cover_letter': ''}; through
    the tailor that was three calls and a failed draft."""
    # A clean key before, between or after two cleaned ones: its value
    # stays.
    for reply in ('{"a": 1, "a\\u0000": 2, "a\\u0001": 3}',
                  '{"a\\u0000": 2, "a": 1, "a\\u0001": 3}',
                  '{"a\\u0000": 2, "a\\u0001": 3, "a": 1}'):
        assert AIService._parse_json(reply) == {"a": 1}

    # Through the tailor, in either order: the real letter reaches the
    # caller on one _complete call.
    letter = "Hej! Om " + REPLY_MARKER + "."
    for reply in (
            '{"cover_letter": "' + letter + '", "tailored_cv": "CV.", '
            '"changes_summary": [], "cover_letter\\u0000": ""}',
            '{"cover_letter\\u0000": "", "cover_letter": "' + letter
            + '", "tailored_cv": "CV.", "changes_summary": []}'):
        calls, out = _tailor(monkeypatch, reply)
        assert out["cover_letter"] == letter
        assert out["tailored_cv"] == "CV."
        assert len(calls) == 1, (
            f"a colliding key must not cost the letter (got {len(calls)} "
            "_complete calls)"
        )


# ── AC-2 ────────────────────────────────────────────────────────────────

#: The whole warning, written out by hand from the contract: part D's
#: backslash phrasing, then the two new counts.
WARNING_BOTH_ATTEMPTS = (
    "malformed reply repaired for JSON: removed 1 stray escape "
    "backslash(es); characters that followed them: U+005F; removed 1 "
    "control character(s); replaced 1 lone surrogate(s)"
)
WARNING_CLEANING_ONLY = (
    "malformed reply repaired for JSON: removed 0 stray escape "
    "backslash(es); characters that followed them: none; removed 1 "
    "control character(s); replaced 0 lone surrogate(s)"
)
WARNING_BACKSLASH_ONLY = (
    "malformed reply repaired for JSON: removed 1 stray escape "
    "backslash(es); characters that followed them: U+005F; removed 0 "
    "control character(s); replaced 0 lone surrogate(s)"
)
#: A control character in a key and one in the value under it.
WARNING_TWO_CONTROLS = (
    "malformed reply repaired for JSON: removed 0 stray escape "
    "backslash(es); characters that followed them: none; removed 2 "
    "control character(s); replaced 0 lone surrogate(s)"
)


def _errors(records):
    return [r.getMessage() for r in records if r.levelno == logging.ERROR]


def test_ac_2(monkeypatch, caplog):
    """One _parse_json call logs exactly one WARNING when it changed
    anything — backslashes, control characters or lone surrogates, a
    reply that needed only cleaning included — and none when it changed
    nothing. The counts describe the text that produced the returned
    result, so a stray backslash both attempts repaired is counted once."""
    def warnings(records):
        return [r.getMessage() for r in records
                if r.levelno == logging.WARNING]

    # (a) Repaired in BOTH attempts and still returns a result: the whole
    # reply fails on the trailing prose, the outermost-braces fallback
    # repairs the same backslash again — one warning, one count.
    reply = '{"a": "x\\_y \\u0001 \\ud800 ' + REPLY_MARKER + '"} thanks!'
    with caplog.at_level(logging.WARNING,
                         logger="app.services.ai_service"):
        result = AIService._parse_json(reply)
    assert result == {"a": "x_y  � " + REPLY_MARKER}
    assert warnings(caplog.records) == [WARNING_BOTH_ATTEMPTS]

    # A distinctive marker string in the reply appears in no log record.
    for record in caplog.records:
        assert REPLY_MARKER not in record.getMessage()

    # (b) A reply of the error class that stays unrepaired: {} and still
    # exactly one warning (its last attempt repaired a backslash), with
    # the parse-failure ERROR record kept and not counted.
    caplog.clear()
    with caplog.at_level(logging.WARNING,
                         logger="app.services.ai_service"):
        assert AIService._parse_json('{"a": "x\\_y" "b": 1}') == {}
    assert warnings(caplog.records) == [WARNING_BACKSLASH_ONLY]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1, (
        "the existing parse-failure ERROR record must stay, exactly once"
    )

    # (b2) Nothing parses and the LAST attempt repaired nothing: {} and NO
    # warning. The only stray backslash sits outside the braces, so the
    # first attempt repaired one and the braces it fell back to none.
    # Before the review fix the first attempt's count was logged. The
    # ERROR record stays, exactly once.
    caplog.clear()
    with caplog.at_level(logging.WARNING,
                         logger="app.services.ai_service"):
        assert AIService._parse_json('["x\\_y", {"a": 1 "b": 2}]') == {}
    assert warnings(caplog.records) == []
    assert len(_errors(caplog.records)) == 1

    # (b3) The last attempt is the one counted — never the first, never
    # both: the first attempt here repaired three backslashes, the braces
    # it fell back to one.
    caplog.clear()
    with caplog.at_level(logging.WARNING,
                         logger="app.services.ai_service"):
        assert AIService._parse_json(
            '["x\\_y x\\&z", {"a": "x\\_y" "b": 1}]') == {}
    assert warnings(caplog.records) == [WARNING_BACKSLASH_ONLY]
    assert len(_errors(caplog.records)) == 1

    # (b4) No braces to try: the first attempt is the last one, so its
    # repair is the one counted. (The reply has to open inside a string
    # for the escape to be what fails it: 'x\_y' fails on 'Expecting
    # value' first, repairs nothing and rightly logs no warning.)
    caplog.clear()
    with caplog.at_level(logging.WARNING,
                         logger="app.services.ai_service"):
        assert AIService._parse_json('"x\\_y') == {}
    assert warnings(caplog.records) == [WARNING_BACKSLASH_ONLY]
    assert len(_errors(caplog.records)) == 1

    caplog.clear()
    with caplog.at_level(logging.WARNING,
                         logger="app.services.ai_service"):
        assert AIService._parse_json('x\\_y') == {}
    assert warnings(caplog.records) == []
    assert len(_errors(caplog.records)) == 1

    # (c) A reply needing only cleaning: parses, one control character
    # goes, and the warning still fires — with 'none' where no character
    # followed a removed backslash.
    caplog.clear()
    with caplog.at_level(logging.WARNING,
                         logger="app.services.ai_service"):
        assert AIService._parse_json('{"a": "x\\u0001"}') == {"a": "x"}
    assert warnings(caplog.records) == [WARNING_CLEANING_ONLY]

    # (d) A valid reply needing nothing logs none.
    caplog.clear()
    with caplog.at_level(logging.WARNING,
                         logger="app.services.ai_service"):
        assert AIService._parse_json('{"a": "hello"}') == {"a": "hello"}
    assert warnings(caplog.records) == []

    # (e) End to end through the tailor: one reply, one _parse_json call,
    # one warning — the cleaned document reaches the caller, and no
    # record carries the reply's text.
    caplog.clear()
    reply = ('{"cover_letter": "Hej! Om ' + REPLY_MARKER + ' och x\\u0001y.",'
             ' "tailored_cv": "CV.", "changes_summary": []}')
    with caplog.at_level(logging.WARNING,
                         logger="app.services.ai_service"):
        calls, out = _tailor(monkeypatch, reply)
    assert out["cover_letter"] == "Hej! Om " + REPLY_MARKER + " och xy."
    assert len(calls) == 1
    assert warnings(caplog.records) == [WARNING_CLEANING_ONLY]
    for record in caplog.records:
        assert REPLY_MARKER not in record.getMessage()

    # (f) A key collision changes which value survives, never the counts:
    # they cover every string the reply parsed, the entry that lost
    # included, whichever order the two keys come in — here one control
    # character in its key, one in its value.
    with caplog.at_level(logging.WARNING,
                         logger="app.services.ai_service"):
        for reply in (
                '{"cover_letter\\u0000": "x\\u0001", "cover_letter": "real"}',
                '{"cover_letter": "real", "cover_letter\\u0000": "x\\u0001"}'):
            caplog.clear()
            assert AIService._parse_json(reply) == {"cover_letter": "real"}
            assert warnings(caplog.records) == [WARNING_TWO_CONTROLS]


# ── AC-3 ────────────────────────────────────────────────────────────────

def test_ac_3():
    """The cleaning also applies to a result rescued by the
    outermost-braces fallback, and the rescue itself is pinned beside
    it: a failed repair of the whole reply must still try the outermost
    braces, and the known-limit error class must stay unrepaired."""
    # Before part E this returned {'a': 'x_y\x01'}: the reply parses only
    # through the fallback, and the control character survived the rescue.
    assert AIService._parse_json(
        '{"a": "x\\_y\\u0001"} thanks!') == {"a": "x_y"}
    # Regression pins, already true before part E: the fallback rescue.
    assert AIService._parse_json('{"a": "x\\_y"} thanks!') == {"a": "x_y"}
    # The known-limit class stays unrepaired: {} as today.
    assert AIService._parse_json('{"a": "x\\_y" "b": 1}') == {}


# ── AC-4 ────────────────────────────────────────────────────────────────

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = BACKEND_DIR.parent
AI_SERVICE_PATH = BACKEND_DIR / "app" / "services" / "ai_service.py"
WO19_DOC_PATH = REPO_DIR / "docs" / "work-orders" / "WO-19-honest-gates.md"
WO19D_TEST_PATH = BACKEND_DIR / "tests" / "test_wo19d_json_repair.py"

#: The corrected explanation, exactly as the contract words it.
CORRECTED_EXPLANATION = (
    "The model writes invalid JSON escapes itself: in WO-19 A's paid "
    "runs, replies on both t2 and t3 carried some, although the tailor "
    "prompts contained no backslash. A copied boundary escape is another "
    "possible source, not the measured one."
)

#: What none of the four corrected places may still say.
RETIRED_PHRASES = ("copies one into ordinary prose",
                   "a stray backslash the model copied")


def _normalised(text: str) -> str:
    """Comment markers off, wrapping collapsed: the words are pinned, not
    the line shapes the source happens to break them at."""
    stripped = [re.sub(r"^(?:\s*#:?)+\s*", "", line)
                for line in text.splitlines()]
    return " ".join(" ".join(stripped).split())


def _comment_above(source: str, anchor: str) -> str:
    """The comment lines above the anchor line, blank lines between
    comment blocks included."""
    lines = source.splitlines()
    for index, line in enumerate(lines):
        if anchor in line:
            block, j = [], index - 1
            while j >= 0 and (lines[j].lstrip().startswith("#")
                              or not lines[j].strip()):
                block.append(lines[j])
                j -= 1
            while block and not block[-1].strip():
                block.pop()
            return "\n".join(reversed(block))
    raise AssertionError(f"anchor not found in source: {anchor}")


def _method_source(source: str, name: str) -> str:
    """One method's source, from its def line to the next method's."""
    start = source.index(f"def {name}(")
    end = source.index("\n    def ", start + 1)
    return source[start:end]


def _module_docstring(source: str) -> str:
    """The module docstring of a test module."""
    return source.partition('"""')[2].partition('"""')[0]


def _section(doc: str, heading: str) -> str:
    """One '## ' section of the work order, heading to next heading."""
    start = doc.index(heading)
    end = doc.find("\n## ", start + 1)
    return doc[start:end if end != -1 else len(doc)]


def _bullet(section: str, start: str) -> str:
    """One '- ' bullet of a work-order section, normalised: from the line
    that opens with ``start`` to the next bullet, a blank line or the
    section's end."""
    lines = section.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("- " + start):
            block = [line]
            for following in lines[index + 1:]:
                if not following.strip() or following.startswith("- "):
                    break
                block.append(following)
            return _normalised("\n".join(block))
    raise AssertionError(f"bullet not found in section: {start}")


def test_ac_4():
    """The explanation is corrected wherever part D wrote that the model
    copies the boundary's backslashes; the WO-19 record gains part E
    without touching a prompt."""
    service = AI_SERVICE_PATH.read_text(encoding="utf-8")
    doc = WO19_DOC_PATH.read_text(encoding="utf-8")
    wo19d = WO19D_TEST_PATH.read_text(encoding="utf-8")

    # The four places carry the corrected explanation, verbatim once
    # line breaks, repeated spaces and leading comment markers are
    # normalised.
    above = _normalised(
        _comment_above(service, "_VALID_ESCAPE_CHARS = "))
    inside = _normalised(_method_source(service, "_parse_json"))
    docstring = _normalised(_module_docstring(wo19d))
    part_d = _normalised(_section(doc, "## Execution record — part D"))
    for place in (above, inside, docstring, part_d):
        assert CORRECTED_EXPLANATION in place

    # None of the four still blames a copied boundary escape.
    for place_name, place in (("comment above _VALID_ESCAPE_CHARS", above),
                              ("comment inside _parse_json", inside),
                              ("wo19d module docstring", docstring),
                              ("part D execution record", part_d)):
        for phrase in RETIRED_PHRASES:
            assert phrase not in place, (place_name, phrase)

    # The WO-19 A clean-up comments elsewhere are correct and stay.
    assert "the WO-19 A raw-reply clean-up exists for" in _normalised(wo19d)

    # The statement AC-1 made untrue is corrected, in that docstring
    # only; the test's code stays as it is.
    assert ("changes_summary gets no remove_added_escapes pass after "
            "the parse") in _normalised(wo19d)
    assert "never cleaned after the parse" not in _normalised(wo19d)

    # A part E record sits directly after the part D section: the next
    # '## ' heading after part D's is part E's.
    after_d = doc[doc.index("## Execution record — part D"):]
    next_heading = after_d.split("\n## ", 1)[1].splitlines()[0]
    assert next_heading.startswith("Execution record — part E"), next_heading
    part_e_source = _section(doc, "## Execution record — part E")
    part_e = _normalised(part_e_source)
    # It names the cleaning and the single warning, and records the
    # measurement.
    assert "control characters" in part_e
    assert "lone surrogates" in part_e
    assert "single warning" in part_e
    assert "3 replies on t2 and 10 on t3" in part_e

    # The record carries two dates, each in its own place: part E was
    # built on 2026-12-29, and 2026-12-02 is the date of the paid
    # measurement, beside the counts in the Measurement bullet. The part E
    # head under review carried the measurement's date in the heading and
    # the status line, and a bare "2026-12-02 somewhere in the section"
    # passed on the heading's.
    assert part_e_source.startswith(
        "## Execution record — part E (2026-12-29)"), part_e_source[:60]
    measurement = _bullet(part_e_source, "Measurement:")
    assert ("Measurement: 3 replies on t2 and 10 on t3, in the paid runs "
            "of 2026-12-02.") in measurement

    # The record states the two rules the review added: which value
    # survives two keys that become one, and which attempt the counts
    # describe when nothing parses.
    assert "a key that needed no cleaning keeps its value" in part_e
    assert "last one wins" in part_e
    assert ("A last attempt that repaired nothing logs no warning, even "
            "when the first attempt repaired something") in part_e

    # The header status line names part E, built 2026-12-29, beside parts
    # B, A and D and no longer says 'still owed'.
    status = doc[doc.index("> Priority:"):]
    assert status.splitlines()[0].startswith("> Priority:")
    for part in ("part B", "part A", "part D", "part E"):
        assert part in status.splitlines()[0], part
    assert "**part E 2026-12-29**" in status.splitlines()[0]
    assert "still owed" not in status.splitlines()[0]

    # AC-4 on the code: _parse_json is a changed helper, and its
    # docstring is Google-style — it says what it returns, that it cleans
    # the strings and that it logs at most one warning. The words are
    # pinned, not the line lengths.
    parse_doc = " ".join((AIService._parse_json.__doc__ or "").split())
    for required in ("Args:", "text:", "Returns:", "{}",
                     "every string", "at most one WARNING"):
        assert required in parse_doc, required

    # The part A 'Owed after merge (paid)' bullet keeps its text and
    # gains the run date.
    owed_start = doc.index("**Owed after merge (paid):**")
    owed = _normalised(doc[owed_start:doc.index("\n## ", owed_start)])
    assert "RUN_FABRICATION t2 vs t3" in owed
    assert ("Both were run on 2026-12-02; the fabrication rates are "
            "not recorded here.") in owed

    # No prompt text moved: both version pins hold.
    assert AIService.tailoring_prompt_version() == "t4-92da8e21"
    assert AIService.matching_prompt_version() == "m2-7bc7123f"
r"""WO-19 part C: the deterministic required-language detector.

``passes_language_filter`` (language_filter.py) tests the language an ad
is WRITTEN in; this module tests the languages an ad REQUIRES as a job
condition — a posting written in English that requires "fluent Swedish"
passes the written-in filter clean for an English-only user, which is
exactly the miss the WO names (gap 3, the source repo's Language Gate).

Owner decisions baked in (they supersede rows in the WO's design C.2):

- FLAG, never drop: an undeclared required language surfaces as a note
  on the match card, computed when matches are READ (never stored, so
  adding the language to the profile clears it with no re-run).
- A required language the user DID declare passes, whatever level is
  asked — profiles.languages holds names only, so "the bar is plausibly
  higher" is not decidable here and is not tried.
- Either/or requirements (languages joined to each other by 'or'/
  'eller') flag nothing: a missed flag is preferred to a false one.
- Languages outside the nine LANGUAGE_OPTIONS values (Polish, Arabic…)
  are not detected in v1: onboarding cannot declare them, so the flag
  could never be cleared.

Detection, per clause of each sentence (a negation kills only its own
clause — the eligibility lexicon's rule):

- a fluency/proficiency frame carrying a nine-language name
  ("fluent Swedish", "fluent in German", "flytande svenska",
  "kunskaper i svenska och engelska");
- a requirement word beside the name — after it ("Fluent Swedish is
  required", "Norska krävs", "Italian language proficiency is
  required") or before it ("Krav: svenska", "Du behärskar svenska").

Names joined by and/och (comma lists included) are ALL required; names
joined by or/eller are NEITHER — "(C1 or above)" is stripped first, so
"Fluent in German (C1 or above) and English" requires both (the 'or'
joins levels, not languages). Word boundaries reject compounds
("a Swedish-speaking team" matches nothing). Citizenship/clearance
wording is part B's gate, never read as a language requirement here
("svenskt medborgarskap krävs" would otherwise double-flag the same ad
with the wrong gate).

Pure functions, no DB, no AI — testable in isolation.
"""

import re
from typing import Dict, List, Optional, Tuple

# The nine LANGUAGE_OPTIONS values (the onboarding wizard stores these
# exact English names; language_filter and this gate read the same
# spelling). Danish and Norwegian share one bucket, one chip — the
# written-in filter's rule, kept for the requirement side too.
# Nationality adjectives are deliberately absent ("svensk", "tysk"):
# "svenskt medborgarskap krävs" is a work-rights requirement, and the
# citizenship shield below is the second line of that defence.
_LANGUAGE_WORDS: Dict[str, Tuple[str, ...]] = {
    "English": ("english", "engelska"),
    "Swedish": ("swedish", "svenska"),
    "German": ("german", "tyska"),
    "French": ("french", "franska"),
    "Spanish": ("spanish", "spanska"),
    "Danish/Norwegian": (
        "danish", "dansk", "danska", "norwegian", "norska", "norsk"),
    "Finnish": ("finnish", "finska"),
    "Italian": ("italian", "italienska"),
    "Dutch": ("dutch", "nederländska", "holländska"),
}

_WORD_TO_NAME: Dict[str, str] = {
    word.lower(): name
    for name, words in _LANGUAGE_WORDS.items()
    for word in words
}

# Longest-first so 'norska' wins over 'norsk' in the alternation.
_TOKENS = "|".join(
    re.escape(word)
    for word in sorted(_WORD_TO_NAME, key=len, reverse=True)
)

# (?<![\w-]) … (?![\w-]): word boundaries that also reject hyphen
# compounds ("Swedish-speaking", "English-language") — the eligibility
# round-2 F2 lesson, reused because the same adjective does the same
# double duty here.
_LANG = rf"(?<![\w-])({_TOKENS})(?![\w-])"
_LANG_PATTERN = re.compile(_LANG, re.I)

# Requirement frames. Group 1 of each match is the language token, so a
# frame hit marks exactly the mention it frames (a mention the run
# inherits from is marked via its and-joined sibling, below).
_FRAMES = [
    # fluency/proficiency frames carrying the name
    re.compile(
        rf"(?:fluent|proficient|professional|native|excellent)\s+"
        rf"(?:in\s+)?{_LANG}", re.I),
    re.compile(rf"flytande\s+(?:i\s+)?{_LANG}", re.I),
    re.compile(rf"(?:kunskaper|kunnighet)\s+i\s+{_LANG}", re.I),
    re.compile(rf"proficiency\s+in\s+{_LANG}", re.I),
    # a requirement word right AFTER the name ("Fluent Swedish is
    # required", "Italian language proficiency is required" — up to
    # three words may sit between — "Norska krävs", "är ett krav")
    re.compile(
        rf"{_LANG}(?:\s+\w+){{0,3}}\s+"
        rf"(?:is\s+|are\s+|är\s+ett\s+|är\s+|ett\s+)?"
        rf"(?:required|needed|krävs|krav)(?![\w-])", re.I),
    # a requirement word right BEFORE the name ("Krav: svenska",
    # "Du behärskar svenska", "Kräver svenska", "Requires: Italian")
    re.compile(
        rf"(?:krav|kräver|krävs|behärskar|behov\s+av|requires?"
        rf"|requirement)(?![\w-])[^.\n]{{0,20}}{_LANG}", re.I),
]

# A clause carrying one of these does NOT state a language requirement.
# Same shape as the eligibility negation (round-2 finding 3): the
# negator may sit up to 40 characters before the requirement word, and
# the two Swedish post-negations are their own alternatives.
_NEGATION_RE = re.compile(
    r"(?i)\b(?:not|no|without|inte|ej|utan|ingen|inget|inga)\b[^.\n]{0,40}"
    r"(?:required|needed|necessary|krav|krävs|kräver|behärskar"
    r"|kunskaper|kunnighet|flytande|fluent|proficient)"
    r"|required[^.\n]{0,20}\bnot\b"
    r"|kräver\s+inte|krävs\s+inte",
)

# Part B owns citizenship/clearance wording; a sentence like "svenskt
# medborgarskap krävs" is a work-rights verdict there, and reading it as
# a language requirement here would double-flag the same ad with the
# wrong gate.
_CITIZENSHIP_RE = re.compile(
    r"(?i)citizen|medborgarskap|medborgerskab|statsborgerskab",
)

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
_CLAUSE_SPLIT = re.compile(r"[;–—]| - ")
_PAREN_RE = re.compile(r"\([^)]*\)")
_EITHER_RE = re.compile(r"(?i)\b(?:or|eller)\b")

# Two mentions share a run only when nothing but a connector joins them
# ("svenska och engelska", "German, Italian and Dutch"). A joiner
# carrying its own words ("X is required, Y is a plus") is a new
# statement: Y never inherits X's frame — it needs one of its own.
_CONNECTORS = frozenset(
    {"and", "och", "samt", "plus", "also", "or", "eller", "&"})

_NOTE_MAX = 500
_QUOTE_MAX = 140


def required_languages(description: Optional[str]) -> List[Tuple[str, str]]:
    """Each language the description requires, in the profile's stored
    spelling, with the sentence that requires it (first requiring
    sentence per language, in order of appearance). [] when no
    requirement is detected. The caller passes the SHOWN copy's own
    description — requirement text in a collapsed duplicate or in the
    title is invisible (accepted residuals, owner decision 2026-11-30).
    """
    found: Dict[str, str] = {}
    for sentence in _SENTENCE_SPLIT.split(description or ""):
        sentence = sentence.strip()
        if not sentence:
            continue
        for clause in _CLAUSE_SPLIT.split(sentence):
            clause = clause.strip()
            if not clause or _NEGATION_RE.search(clause):
                continue
            if _CITIZENSHIP_RE.search(clause):
                continue
            # Parentheticals are stripped before any language logic:
            # "(C1 or above)" joins levels, not languages — an 'or'
            # inside parens must never turn an and-list into an
            # either/or.
            flat = _PAREN_RE.sub(" ", clause)
            mentions = [
                (m.start(), m.end(), _WORD_TO_NAME[m.group(1).lower()])
                for m in _LANG_PATTERN.finditer(flat)
            ]
            if not mentions:
                continue
            # Frame hits are matched back to mention INDICES (both are
            # found on the same paren-stripped text, so positions agree).
            by_start = {start: i for i, (start, _end, _name) in
                        enumerate(mentions)}
            framed = set()
            for frame in _FRAMES:
                for m in frame.finditer(flat):
                    index = by_start.get(m.start(1))
                    if index is not None:
                        framed.add(index)
            # Either/or: two mentions joined by or/eller are poisoned
            # BOTH sides ("Fluent German or English is required" flags
            # neither — an or between languages outranks any frame).
            poisoned = set()
            for i in range(1, len(mentions)):
                joiner = flat[mentions[i - 1][1]:mentions[i][0]]
                if _EITHER_RE.search(joiner):
                    poisoned.add(i - 1)
                    poisoned.add(i)
            # Remaining mentions form runs of and-joined siblings; a run
            # with ANY framed member requires ALL of its members ("Goda
            # kunskaper i svenska och engelska" — the frame lands on the
            # first name, the second inherits it). A joiner carrying
            # other words starts a NEW run: no inheritance.
            runs: List[List[int]] = []
            for i in range(len(mentions)):
                if i in poisoned:
                    continue  # either/or side — never required
                if runs and runs[-1][-1] == i - 1 and _connector_only(
                        flat[mentions[i - 1][1]:mentions[i][0]]):
                    runs[-1].append(i)
                else:
                    runs.append([i])
            for run in runs:
                if any(i in framed for i in run):
                    for i in run:
                        found.setdefault(mentions[i][2], sentence)
    return list(found.items())


def language_requirement_note(
    description: Optional[str], user_languages: Optional[List[str]]
) -> Optional[str]:
    """The read-time card note, or None.

    None when the user's language list is empty (gate disabled — the
    same rule as passes_language_filter), when no requirement is found,
    or when every required language is declared (case-insensitive;
    whatever level is asked — profiles.languages holds names only).
    Otherwise one note naming the undeclared language(s), quoting the
    first requiring sentence per language and listing the declared
    languages, at most 500 characters.
    """
    if not user_languages:
        return None  # gate disabled until onboarding captures languages
    declared = {str(lang).strip().lower() for lang in user_languages}
    missing = [
        (name, sentence)
        for name, sentence in required_languages(description)
        if name.lower() not in declared
    ]
    if not missing:
        return None
    listed = ", ".join(
        str(lang).strip() for lang in user_languages if str(lang).strip())
    parts = [f'{name} ("{_clip(sentence)}")' for name, sentence in missing]
    note = (
        f"Requires {_join(parts)} — your profile lists: {listed}."
    )
    if len(note) > _NOTE_MAX:
        # The quoted sentences are the expendable half: the names alone
        # still say what to check.
        note = f"Requires {_join([name for name, _ in missing])} " \
               f"— your profile lists: {listed}."
    return note[:_NOTE_MAX]


def _connector_only(joiner: str) -> bool:
    """True when nothing but connectors (and punctuation) sit between
    two mentions — the shapes that make one requirement list."""
    return all(word.lower() in _CONNECTORS
               for word in re.findall(r"\w+", joiner, re.UNICODE))


def _clip(sentence: str) -> str:
    return sentence if len(sentence) <= _QUOTE_MAX \
        else sentence[:_QUOTE_MAX - 1] + "…"


def _join(parts: List[str]) -> str:
    return parts[0] if len(parts) == 1 \
        else ", ".join(parts[:-1]) + " and " + parts[-1]

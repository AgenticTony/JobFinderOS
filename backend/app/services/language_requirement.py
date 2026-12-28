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

Detection, per clause of each sentence, and within a clause per COMMA
segment. A negation kills only the requirement it is about ("Fluent
Swedish is required, no prior experience needed." keeps Swedish; "No
Swedish needed, but fluent English is required." keeps English), and a
bare negator reaches the names in its own comma segment only ("Krav:
Python, no PHP, svenska" keeps Swedish). A segment that is nothing but
language names and connectors is a list continuation: the requirement
word before the comma reaches it ("Krav: Python, svenska"). A segment
with words of its own is a statement of its own — no frame crosses the
comma into it, and it inherits nothing from the segment before unless it
opens on a list ("You must speak English, Swedish is a plus." keeps
English only).

- a fluency/proficiency frame carrying a nine-language name
  ("fluent Swedish", "fluent in German", "flytande svenska",
  "kunskaper i svenska och engelska", "Knowledge of Swedish",
  "Svenska som modersmål", "i tal och skrift på svenska");
- a requirement word beside the name — after it ("Fluent Swedish is
  required", "Svenska språket krävs", "Swedish strictly required") or
  before it ("Krav: svenska C1", "Du behärskar svenska språket",
  "Required: German"). Whatever follows the name is the requirement's
  own wording, so these two frames carry no guard;
- a modal + speech verb before the name ("You must speak Swedish", "You
  must be able to communicate in Swedish").

The tail guard: the adjectives that describe things as readily as skills
(professional, native, excellent) and the frames that read a verb or
'must' into the name — knowledge of, the modal, the speech verbs, "is a
must" — demand a requirement/skill word, a fluency adverb, a function
word, a connector or nothing after the name. Default deny, because a
missed flag beats a false one: "Excellent English communication skills"
is a requirement, while "Excellent German engineering culture", "a
professional French bakery" and "Knowledge of Swedish law is a must"
put a noun after the name, and that noun is what they are about. "fluent",
"proficient" and "flytande" only ever describe a person's skill, so they
carry no guard; neither do the fixed phrases (kunskaper i, proficiency
in, som modersmål, i tal och skrift). A speech verb is a requirement only
in the APPLICANT's own statement: it opens the statement, or follows
du, som, att or a modal (kan, måste, kunna, behöver, förväntas…), and a
verb joined to it by 'och' speaks with it. "Teamet talar svenska" and
"Våra kunder talar svenska" are the employer's own language use.

Names joined by and/och (comma lists included) are ALL required. Names
joined by or/eller are alternatives: neither is required, and neither is
the bare-comma list behind them ("You must speak Swedish, German or
English" flags nothing); an 'and' ends the list ("Fluent English and
Swedish or Norwegian" keeps English). "(C1 or above)" is stripped first,
so "Fluent in German (C1 or above) and English" requires both (the 'or'
joins levels, not languages). A skill called a plus or a merit is not
required, its and-list with it ("Fluent Swedish and English is a plus"),
unless a connector or a requirement word separates the marker from the
name ("Svenska krävs och engelska är meriterande" keeps Swedish). 'plus'
counts only with its article: a bare 'plus' joins names like 'and'
("Fluent English plus Swedish required" requires both). Word boundaries
reject compounds ("a Swedish-speaking team" matches nothing).

Citizenship/clearance wording is part B's gate, never read as a language
requirement here ("svenskt medborgarskap krävs" would otherwise
double-flag the same ad with the wrong gate). A document is not the
language either: a name the document follows directly is shielded
("Swedish work permit required", "Krav: Swedish or EU passport"), a name
stated beside one is not ("Fluent Swedish and a valid driving licence
are required").

Pure functions, no DB, no AI — testable in isolation. The one exception
is ``caller_languages`` (WO-19 part C follow-up, PR #200 review U-1/U-2):
the single place that resolves the caller's declared languages from the
active profile, so every read surface pays ONE profile query per request
instead of one per card.
"""

import re
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

from app.schemas.common import parse_json_list
from app.services.cv_service import get_active_profile

if TYPE_CHECKING:  # pragma: no cover — annotations only, no import cost
    from sqlalchemy.orm import Session

    from app.models import User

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

# What may directly follow the language name in a guarded frame (see
# _FRAMES): a requirement or skill word (the skill, or the person who has
# it: speaker, writing, grammar), a fluency adverb, a connector, a
# function word (a preposition or conjunction keeps describing the
# applicant's skill — "fluent in German with extensive experience", "must
# speak Swedish when meeting customers"), or nothing at all — a closing
# HTML tag, a slash or an ampersand between names included. Any other
# noun ("bakery", "engineering", "law", "kunder") is a thing the name
# merely MODIFIES, and is denied by omission.
_SKILL_TAIL = (
    r"(?:is|are|was|were|be|been|being|required|needed|must|krävs|krav"
    r"|är|communication|communications|skill|skills|language|languages"
    r"|proficiency|verbal|written|speaking|spoken"
    r"|speaker|speakers|writer|writers|writing|oral|reading|level|knowledge"
    r"|fluency|comprehension|grammar|vocabulary|språk|språket"
    r"|flytande|obehindrat|muntligt|skriftligt|väl|bra"
    r"|fluently|confidently|well|daily"
    r"|and|or|och|eller|samt|i|på|with|in|at|for|to|of|on|as|med|inom|för"
    r"|av|när|till|varje|when|while|during|if|without|every|both)\b"
)
# An HTML tag directly after the name is "nothing follows". Its body is
# bounded on purpose: on malformed markup (a '<' that no '>' closes) the
# guard then costs a fixed scan per name instead of a scan to the end
# of the text — which is quadratic on a hostile description.
_TAG_SKIP = r"(?:</?[a-zA-Z][^>]{0,300}>\s*)*"
_ADJ_TAIL = rf"(?=\s*{_TAG_SKIP}(?:{_SKILL_TAIL}|$|[,.;:!?/&+]))"

# The speech verbs, shared by their frame and by the voice scan below.
_SPEECH_VERB = (r"(?:talar|tala|pratar|prata|skriver|skriva|kommunicerar"
               r"|kommunicera)")

# Requirement frames. Group 1 of each match is the language token, so a
# frame hit marks exactly the mention it frames (a mention the run
# inherits from is marked via its and-joined sibling, below).
_FRAMES = [
    # fluency adjectives carrying the name. They only ever describe a
    # person's skill, so whatever follows is left alone — the first
    # version's behaviour ("fluent Swedish speaker", "flytande svenska
    # muntligt och skriftligt").
    re.compile(rf"(?:fluent|proficient)\s+(?:in\s+)?{_LANG}", re.I),
    re.compile(rf"flytande\s+(?:i\s+)?{_LANG}", re.I),
    # the adjectives that describe things as readily as skills. The tail
    # guard (_ADJ_TAIL) is what separates "Excellent English
    # communication skills" (a requirement on the applicant) from
    # "Excellent German engineering culture" and "a professional French
    # bakery" (the same adjective describing the EMPLOYER).
    re.compile(
        rf"(?:professional|native|excellent)\s+"
        rf"(?:in\s+)?{_LANG}{_ADJ_TAIL}", re.I),
    re.compile(rf"(?:kunskaper|kunnighet)\s+i\s+{_LANG}", re.I),
    re.compile(rf"knowledge\s+of\s+{_LANG}{_ADJ_TAIL}", re.I),
    re.compile(rf"proficiency\s+in\s+{_LANG}", re.I),
    # mother tongue ("Svenska som modersmål")
    re.compile(rf"{_LANG}\s+som\s+modersmål", re.I),
    # "Du uttrycker dig väl i tal och skrift på svenska"
    re.compile(rf"i\s+tal\s+och\s+skrift\s+(?:på\s+)?{_LANG}", re.I),
    # "You must speak Swedish", "You must be able to communicate in
    # Swedish" — the modal + a speech/communication verb is the
    # requirement; guarded, so "must understand German engineering
    # standards" names standards, not German
    re.compile(
        rf"(?:must|should)\s+(?:be\s+able\s+to\s+)?"
        rf"(?:speak|write|read|understand|converse"
        rf"|communicate(?:\s+in)?)\s+(?:in\s+|på\s+)?{_LANG}{_ADJ_TAIL}",
        re.I),
    # a requirement word right AFTER the name ("Fluent Swedish is
    # required", "Italian language proficiency is required" — up to
    # three words may sit between — "Norska krävs", "är ett krav",
    # "Swedish strictly required")
    re.compile(
        rf"{_LANG}(?:\s+\w+){{0,3}}\s+"
        rf"(?:is\s+|are\s+|är\s+ett\s+|är\s+|ett\s+)?"
        rf"(?:required|needed|krävs|krav)(?![\w-])", re.I),
    # 'must' after the name, on its own and guarded: the bare modal is
    # a statement about something else when another noun follows the
    # name ("Our Swedish office must be on-site", "Knowledge of Swedish
    # law is a must")
    re.compile(
        rf"{_LANG}{_ADJ_TAIL}(?:\s+\w+){{0,3}}\s+must(?![\w-])", re.I),
    # a requirement word right BEFORE the name ("Krav: svenska",
    # "Du behärskar svenska", "Kräver svenska", "Requires: Italian",
    # "Required: German")
    re.compile(
        rf"(?:krav|kräver|krävs|behärskar|behov\s+av"
        rf"|require(?:s|d)?|requirement)(?![\w-])[^.\n]{{0,20}}{_LANG}",
        re.I),
    # a speech verb before the name ("Du talar och skriver svenska",
    # "Talar och skriver obehindrat på svenska") — only in the
    # applicant's own statement (see _SPEECH_FRAME use below). Guarded:
    # "svenska artiklar", "svenska kunder" are things written and met,
    # not the language skill
    re.compile(
        rf"{_SPEECH_VERB}(?![\w-])[^.\n]{{0,20}}{_LANG}{_ADJ_TAIL}", re.I),
]
_SPEECH_FRAME = _FRAMES[-1]

# The words a speech verb may follow and still speak for the applicant
# (module docstring); a verb joined to such a verb by 'och' speaks with it.
_APPLICANT_BEFORE_RE = re.compile(
    r"[:•*>]\s*$"
    r"|\b(?:du|som|att|kan|ska|skall|måste|bör|kunna|behöver|förväntas)\s+$",
    re.I)
_JOINED_BY_OCH_RE = re.compile(r"\boch\s+$", re.I)
_SPEECH_VERB_RE = re.compile(rf"(?<![\w-]){_SPEECH_VERB}(?![\w-])", re.I)

# An optional skill (module docstring). Group 1 is the language token.
# 'plus' counts only with its article: a bare 'plus' between two names is
# the conjunction. Markers BEFORE the name ("a bonus if you speak …") are
# not read: a missed flag beats a false one.
_OPTIONAL_AFTER_RE = re.compile(
    rf"{_LANG}(?:\s+(?!(?:and|och|samt|but|men|required|needed|must"
    rf"|krävs|krav)(?![\w-]))\w+){{0,3}}\s+"
    rf"(?:(?:an?|ett|en)(?:\s+\w+){{0,2}}\s+plus|advantage|asset"
    rf"|merit\w*|meriterande|fördel|preferred"
    rf"|desirable|helpful|beneficial|useful|önskv\w*|optional)(?![\w-])",
    re.I)

# A comma segment that is nothing but language names and connectors
# ("svenska", " Italian and Dutch", "German or English") — a list item.
_BARE_ITEM_RE = re.compile(
    rf"^[\s(]*(?:(?:and|or|och|eller|samt|&|/|\+)\s*)?"
    rf"{_LANG}(?:\s*(?:and|or|och|eller|samt|&|/|\+)\s*{_LANG})*"
    rf"\s*[.!?:;]*$", re.I)

# A language name that opens on a list — a connector (or an HTML tag,
# then a connector) follows it directly ("Italian and Dutch are …").
_CONNECTOR_AFTER_RE = re.compile(
    rf"\s*{_TAG_SKIP}(?:(?:and|or|och|eller|samt)(?![\w-])|[&/+])", re.I)

# A clause carrying one of these does NOT state a language requirement.
# Same shape as the eligibility negation (round-2 finding 3): the
# negator may sit up to 40 characters before the requirement word, and
# the Swedish post-negations are their own alternatives. Every word
# that acts as a requirement marker in _FRAMES appears here too, so a
# negated phrasing is never read as a requirement ("Swedish is not a
# must", "No knowledge of Swedish is needed", "Svenska som modersmål
# behövs inte", "Swedish must not be a barrier").
_NEGATION_RE = re.compile(
    r"(?i)\b(?:not|no|without|inte|ej|utan|ingen|inget|inga)\b[^.\n]{0,40}"
    r"(?:required|needed|necessary|must|knowledge|krav|krävs|kräver"
    r"|behärskar|kunskaper|kunnighet|flytande|fluent|proficient)"
    r"|required[^.\n]{0,20}\bnot\b"
    r"|must\s+not\b"
    r"|(?:kräver|krävs|behövs)\s+(?:inte|ej)",
)

# The mirror half: a negator sitting just before the MENTION it negates
# ("No Swedish needed", "Du talar inte svenska", "We don't require
# Swedish") kills that mention alone — in its own comma segment, so it
# never cancels another language's requirement in the same sentence.
# English contractions ride along here because they are always negations.
_NEGATOR_BEFORE_RE = re.compile(
    r"(?i)\b(?:not|no|without|inte|ej|utan|ingen|inget|inga)\b"
    r"|\w+n't\b"
)
_NEGATOR_WINDOW = 30

# Part B owns citizenship/clearance wording; a sentence like "svenskt
# medborgarskap krävs" is a work-rights verdict there, and reading it as
# a language requirement here would double-flag the same ad with the
# wrong gate.
_CITIZENSHIP_RE = re.compile(
    r"(?i)citizen|medborgarskap|medborgerskab|statsborgerskab",
)

# Document requirements are not language requirements either (PR #200
# review U-3): "Swedish work permit required", "Svenskt körkort krävs"
# and "a valid Swedish driver's license is required" put the nationality
# adjective on a PIECE OF PAPER. The shield sits on the NAME, and only
# when the document follows it directly ("or EU" / "/EU" may sit between)
# — never on the whole segment, which would cost a real requirement
# stated beside the document ("Fluent Swedish and a valid driving
# licence are required"). Group 1 is the language token.
_DOCUMENT_AFTER_RE = re.compile(
    rf"{_LANG}(?:(?:\s+(?:or|eller)\s+|\s*/\s*)\w+)?"
    rf"(?:\s+(?:work|residence|driving|driver\W?s))?"
    rf"\s+(?:permits?|licen[cs]es?|körkort|passport)(?![\w-])", re.I)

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
            if not clause:
                continue
            # Parentheticals are stripped before any language logic:
            # "(C1 or above)" joins levels, not languages — an 'or'
            # inside parens must never turn an and-list into an
            # either/or.
            flat = _PAREN_RE.sub(" ", clause)
            # A negation kills only the requirement it is ABOUT, so the
            # clause is read one COMMA SEGMENT at a time. A list item —
            # names and connectors, or no language at all — joins the unit
            # before it, so a requirement word reaches across the comma
            # ("Krav: Python, svenska"); a statement about a language, or
            # a negated segment, stands alone. The segments still form ONE
            # mention list for the run logic below.
            # Each unit: the offset of its first segment, its segments,
            # and whether it holds a language name at all.
            units: List[List] = []
            unit_item: List[bool] = []  # per unit: list item / statement
            prev_statement = False  # last unit is a statement about a language
            prev_blocked = False    # last unit is negated / part B's wording
            offset = 0
            for segment in flat.split(","):
                text = segment.strip()
                if not text and units:
                    # an empty segment ("a,,b") stays in its unit, so the
                    # unit keeps the text's offsets
                    units[-1][1].append(segment)
                elif text:
                    negated = bool(_NEGATION_RE.search(segment)
                                   or _CITIZENSHIP_RE.search(segment))
                    has_lang = bool(_LANG_PATTERN.search(segment))
                    # a list item: names and connectors only, or no language
                    # at all ("Krav: Python, SQL, svenska")
                    item = bool(_BARE_ITEM_RE.match(text) or not has_lang)
                    if item and not negated and units and not prev_statement \
                            and not prev_blocked:
                        units[-1][1].append(segment)
                        units[-1][2] = units[-1][2] or has_lang
                    else:
                        units.append([offset, [segment], has_lang])
                        unit_item.append(item)
                        prev_statement = not item
                    prev_blocked = negated
                offset += len(segment) + 1
            mentions: List[Tuple[int, int, str]] = []
            unit_of: List[int] = []  # the comma segment each mention sits in
            framed = set()
            optional = set()
            blocked = set()
            for unit_id, (unit_start, segments, has_lang) in enumerate(units):
                if not has_lang:
                    continue  # nothing here to frame, block or require
                unit = ",".join(segments)
                local = [
                    (unit_start + m.start(), unit_start + m.end(),
                     _WORD_TO_NAME[m.group(1).lower()])
                    for m in _LANG_PATTERN.finditer(unit)
                ]
                first = len(mentions)
                mentions.extend(local)
                unit_of.extend([unit_id] * len(local))
                if (_NEGATION_RE.search(unit)
                        or _CITIZENSHIP_RE.search(unit)):
                    # negated / part B's wording: nothing this segment
                    # says about a language is a language requirement
                    blocked.update(range(first, len(mentions)))
                    continue
                by_start = {start: first + k
                            for k, (start, _e, _n) in enumerate(local)}
                for k, (start, _e, _n) in enumerate(local):
                    # the negator must sit in the mention's own comma
                    # segment: one in an earlier list item ("Krav: Python,
                    # no PHP, svenska") is about that item. Only the
                    # window's last characters are inspected — a slice of
                    # the whole prefix is quadratic on a name-rich text.
                    at = start - unit_start
                    prefix = unit[max(0, at - _NEGATOR_WINDOW - 1):at] \
                        .rsplit(",", 1)[-1][-_NEGATOR_WINDOW:]
                    if _NEGATOR_BEFORE_RE.search(prefix):
                        blocked.add(first + k)
                for m in _DOCUMENT_AFTER_RE.finditer(unit):
                    blocked.add(by_start[unit_start + m.start(1)])
                # which speech verbs speak for the applicant: the one
                # that opens the unit, one after du/som/att/a modal, and
                # any verb such a verb leads by 'och'
                voice = {}
                head = None
                opener = next((k for k, ch in enumerate(unit)
                               if ch.isalnum() or ch == "_"), None)
                for m in _SPEECH_VERB_RE.finditer(unit):
                    tail = unit[max(0, m.start() - 60):m.start()]
                    voice[m.start()] = (
                        m.start() == opener
                        or bool(_APPLICANT_BEFORE_RE.search(tail))
                        or (head is not None and voice[head]
                            and bool(_JOINED_BY_OCH_RE.search(tail))))
                    head = m.start()
                for frame in _FRAMES:
                    for m in frame.finditer(unit):
                        index = by_start.get(unit_start + m.start(1))
                        if index is None:
                            continue
                        if frame is _SPEECH_FRAME and not voice.get(m.start()):
                            continue
                        framed.add(index)
                for m in _OPTIONAL_AFTER_RE.finditer(unit):
                    index = by_start.get(unit_start + m.start(1))
                    if index is not None:
                        optional.add(index)
            if not mentions:
                continue
            # Mentions joined by nothing but connectors form runs; a run
            # with a framed member requires ALL of its members ("Goda
            # kunskaper i svenska och engelska"). Across a comma a name
            # inherits only into a list item or a statement that opens on
            # a list ("Fluent German, Italian and Dutch are essential") —
            # never into a statement that makes the language its subject
            # ("You must speak English, Swedish customers are based in
            # Berlin").
            runs: List[List[int]] = []
            for i in range(len(mentions)):
                if i in blocked:
                    continue  # negated / part B's wording — never required
                if runs and runs[-1][-1] == i - 1 and _connector_only(
                        flat[mentions[i - 1][1]:mentions[i][0]]) and (
                        unit_of[i] == unit_of[i - 1]
                        or unit_item[unit_of[i]]
                        or _CONNECTOR_AFTER_RE.match(flat, mentions[i][1])):
                    runs[-1].append(i)
                else:
                    runs.append([i])
            # Either/or: names joined by or/eller are alternatives, an 'or'
            # outranking any frame, and so is the bare-comma list behind
            # them ("You must speak Swedish, German or English" flags
            # nothing). An 'and' ends the list ("Fluent English and Swedish
            # or Norwegian" keeps English).
            run_of = {i: k for k, run in enumerate(runs) for i in run}
            either = set()
            for i in range(1, len(mentions)):
                if i - 1 in run_of and i in run_of and _EITHER_RE.search(
                        flat[mentions[i - 1][1]:mentions[i][0]]):
                    lo = i - 1
                    # back through bare commas only, inside the same run
                    while (lo - 1 in run_of
                           and run_of[lo - 1] == run_of[i - 1]
                           and not flat[mentions[lo - 1][1]:mentions[lo][0]]
                           .strip(" ,")):
                        lo -= 1
                    either.update(range(lo, i + 1))
            for run in runs:
                if any(i in optional for i in run):
                    continue  # a plus for one name is a plus for its list
                # an alternative never hands its frame to the rest of the list
                if any(i in framed and i not in either for i in run):
                    for i in run:
                        if i not in either:
                            found.setdefault(mentions[i][2], sentence)
    return list(found.items())


def caller_languages(db: "Session", user: "User") -> List[str]:
    """The caller's declared languages, from the ACTIVE profile.

    Public and singular on purpose: ``matches.py`` and ``pipeline.py``
    both call it (PR #200 review U-1/U-2), so a request reads the
    profile row once and hands the same list to every card it returns.
    No profile means an empty list — the note gate stays disabled, the
    same rule as ``passes_language_filter``.
    """
    profile = get_active_profile(db, user_id=user.id)
    return parse_json_list(profile.languages) if profile else []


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

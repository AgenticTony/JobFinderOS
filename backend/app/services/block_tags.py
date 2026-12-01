"""Keep untrusted text inside the prompt block it was placed in (WO-19 A).

Text placed in (or next to) a `<job_posting>` or `<tailored_document>` block
must not carry anything a model could take for that block's own tag. Such a
tag gets a backslash after its opening bracket; every other character stays,
because the text is content the model must still read.

The reader is a model, so a tag need not have our exact bytes. A tag here is
an opening bracket, or a character Unicode names as one, then the tag's name
in any case or width. What may sit between the letters: anything that is not
a letter or a digit, whole nested markup, and HTML entities for any of it. A
letter of another alphabet may stand in for any letter of the name, a digit
for the letters it resembles.

This is a filter, not a proof: no list of look-alikes is complete. The
system prompts' trust rules are the other half of the boundary.
"""

import html
import re
import unicodedata
from functools import lru_cache
from html.entities import html5
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple

#: Most characters a cut may cost beyond the cap. A longer broken tag is
#: escaped instead, so no amount of ordinary text goes missing.
MAX_TRIM = 32

# Brackets by their Unicode name, so there is no list to fall behind.
_OPENER_NAME = re.compile(
    r"^(?!COMBINING|ARABIC).*(?:LESS-THAN|\bPRECEDES|LEFT ARROWHEAD"
    r"|\bLEFT\b.*ANGLE)")
_CLOSER_NAME = re.compile(
    r"^(?!COMBINING|ARABIC).*(?:GREATER-THAN|\bSUCCEEDS|RIGHT ARROWHEAD"
    r"|\bRIGHT\b.*ANGLE)")
# Drawn like a bracket, named as something else.
_MORE_OPENERS = frozenset("ᐸᚲ\U0001d236")
_MORE_CLOSERS = frozenset("ᐳ\U0001d237")
#: Letters by category that draw nothing.
_INVISIBLE_LETTERS = frozenset("ᅟᅠㅤ")
#: The letters a digit is commonly written for.
_DIGIT_LETTERS = {"0": "o", "1": "il", "2": "z", "3": "e", "4": "a",
                  "5": "s", "6": "bg", "7": "t", "8": "b", "9": "g"}
#: Boxed, circled, small-capital and invisible 'tag' letters have no
#: compatibility form; their Unicode name ends in the letter.
_NAMED_LETTER = re.compile(
    r"^(?:.*\bLATIN\b|REGIONAL INDICATOR|TAG).*\bLETTER\b.*\b([A-Z])$")

_ENTITY = re.compile(
    r"&(?:(?:amp|#0*38|#x0*26);?)*"
    r"(#0*[0-9]{1,7};?|#x0*[0-9a-f]{1,6};?|[a-z][a-z0-9]{1,31};?)",
    re.IGNORECASE)
# Where a tag could start: everything before it is skipped unread.
_CANDIDATE = re.compile(r"[<&]|[^\x00-\x7f]")


class _Letter(NamedTuple):
    """One character read as a letter of a tag name.

    Attributes:
        letters: The plain letters it is.
        like: Letters it may be written for.
        any: Whether it may stand in for any letter at all.
        skip: Whether it may also be nothing.
    """

    letters: str
    like: str = ""
    any: bool = False
    skip: bool = False


_OPEN, _CLOSE = "open", "close"


@lru_cache(maxsize=4096)
def _is_bracket(char: str, opening: bool) -> bool:
    if char.isascii():
        return char == ("<" if opening else ">")
    if char in (_MORE_OPENERS if opening else _MORE_CLOSERS):
        return True
    pattern = _OPENER_NAME if opening else _CLOSER_NAME
    return bool(pattern.match(unicodedata.name(char, "")))


@lru_cache(maxsize=4096)
def _events(decoded: str) -> tuple:
    """What a piece of text means to the scan.

    Args:
        decoded: One character, or the characters of one HTML entity.

    Returns:
        _OPEN, _CLOSE and _Letter items in order; noise yields nothing.
    """
    found: List[object] = []
    for char in decoded:
        if _is_bracket(char, True):
            found.append(_OPEN)
        elif _is_bracket(char, False):
            found.append(_CLOSE)
        else:
            for plain in unicodedata.normalize("NFKD", char).casefold():
                letter = _letter(plain)
                if letter:
                    found.append(letter)
    return tuple(found)


def _letter(char: str) -> Optional[_Letter]:
    """Read one folded character as a letter of a tag name.

    Args:
        char: A compatibility-decomposed, case-folded character.

    Returns:
        How it reads, or None for noise.
    """
    if char.isascii():
        if char.isalpha():
            return _Letter(char)
        return _Letter("", _DIGIT_LETTERS[char]) if char.isdigit() else None
    if char in _INVISIBLE_LETTERS:
        return None
    named = _NAMED_LETTER.match(unicodedata.name(char, ""))
    plain = named.group(1).lower() if named else ""
    # A modifier letter draws a mark; it may pad a name or stand in.
    modifier = unicodedata.category(char) == "Lm"
    if char.isalnum():
        return _Letter(plain, any=True, skip=modifier)
    return _Letter(plain, skip=True) if plain else None


def _decode(text: str, index: int) -> Tuple[str, int]:
    """Read one character, or one HTML entity (however often its ampersand
    was escaped).

    Args:
        text: The text being read.
        index: Where to read.

    Returns:
        (what it stands for, index just past it).
    """
    match = _ENTITY.match(text, index) if text[index] == "&" else None
    if match:
        body, start = match.group(1), match.start(1)
        if body[0] == "#":
            return html.unescape(f"&{body.rstrip(';')};"), match.end()
        # As HTML does: the longest known name, with its semicolon if any.
        for length in range(len(body), 1, -1):
            name = body[:length]
            value = html5.get(name) or html5.get(name.lower())
            if value:
                return value, start + length
    return text[index], index + 1


class _Scan:
    """One pass over a text for one tag name.

    Every open bracket is followed at once, as a set of readings keyed by
    (letters of the name read, how many were the name's own). The brackets
    behind a reading are a tree of (left, right) pairs shared between
    readings, so the pass is linear however many brackets there are.

    Attributes:
        found: Each opener that starts a tag, as (start, end), and where the
            name it starts ends.
        unfinished: Openers still being read when the text ended.
        interrupted: Openers whose reading an unclosed bracket interrupted.
    """

    def __init__(self, text: str, tag: str, whole_name: bool):
        self._text = text
        self._name = tag.replace("_", "")
        self._whole_name = whole_name
        self._seen: Dict[int, object] = {}
        self.found: Dict[Tuple[int, int], int] = {}
        self._run()

    def _run(self) -> None:
        text, states, stack, index = self._text, {}, [], 0
        live = 0  # interrupted readings on the stack
        while index < len(text):
            if not states and not live:
                stack.clear()
                candidate = _CANDIDATE.search(text, index)
                if not candidate:
                    break
                index = candidate.start()
            decoded, end = _decode(text, index)
            for event in _events(decoded):
                if event is _OPEN:
                    stack.append(states)
                    live += bool(states)
                    # A backslash right after it: escaped already.
                    if text[end:end + 1] != "\\":
                        states = {**states, (0, 0): self._join(
                            states.get((0, 0)), [(index, end)])}
                elif event is _CLOSE:
                    before = stack.pop() if stack else {}
                    live -= bool(before)
                    states = self._merge(states, before)
                elif states:
                    states = self._advance(states, event, end)
            index = end
        self.unfinished = self._openers(states.values())
        self.interrupted = self._openers(
            node for before in stack for node in before.values())

    @staticmethod
    def _join(left, right):
        if left is None or left is right:
            return right
        return (left, right)

    def _merge(self, states: dict, before: dict) -> dict:
        merged = dict(states)
        for key, node in before.items():
            merged[key] = self._join(merged.get(key), node)
        return merged

    def _advance(self, states: dict, event: _Letter, end: int) -> dict:
        after: dict = {}
        for (read, own), node in states.items():
            wanted = self._name[read]
            if event.skip:
                after[read, own] = self._join(after.get((read, own)), node)
            is_own = wanted == event.letters
            if not (is_own or event.any or wanted in event.like):
                continue
            key = (read + 1, own + is_own)
            if key[0] < len(self._name):
                after[key] = self._join(after.get(key), node)
            elif self._is_tag(key[1], end):
                for opener in self._openers([node], self._seen):
                    self.found.setdefault(opener, end)
        return after

    def _is_tag(self, own: int, end: int) -> bool:
        """Whether a name read to its last letter is taken for the tag.

        Args:
            own: How many of its letters are the name's own.
            end: Where the name ends.

        Returns:
            True when it is to be escaped.
        """
        if self._whole_name:
            return (own * 2 > len(self._name) and not re.match(
                r"[^\W_]|[_-]\w", self._text[end:end + 2]))
        if own:
            return True
        # Not one letter of ours: only a name of exactly this length with
        # nothing after it but a bracket, or the rest of the line.
        rest = re.match(r"[^\w\n]*", self._text[end:end + 40]).group(0)
        follows = self._text[end + len(rest):end + len(rest) + 1]
        return follows in ("", "\n") or any(
            char == "&" or _is_bracket(char, side) for char in rest
            for side in (True, False))

    @staticmethod
    def _openers(nodes: Iterable, seen: Optional[dict] = None) -> set:
        """Collect the openers behind some readings.

        Args:
            nodes: Roots of the shared trees.
            seen: Nodes not to visit again, kept alive so that their ids
                stay theirs; updated.

        Returns:
            The openers not collected before.
        """
        seen = {} if seen is None else seen
        todo, found = list(nodes), set()
        while todo:
            node = todo.pop()
            if id(node) in seen:
                continue
            seen[id(node)] = node
            if isinstance(node, list):
                found.update(node)
            else:
                todo.extend(node)
        return found


def escape_block_tags(text: str, tag: str, whole_name: bool = False,
                      cut: bool = False) -> str:
    """Rewrite every opening or closing `tag`, look-alikes included, so it
    can no longer be read as the edge of the block.

    Args:
        text: The text to place in, or next to, the block.
        tag: The block's tag name, without brackets.
        whole_name: For the seeker's own CV. Leave a longer name that
            only starts with ours alone (<JobPostingCard/> is not our tag),
            and one written mostly in another script.
        cut: The text was cut, so a tag may be missing its end: escape one
            still unfinished at the end too.

    Returns:
        The text with each tag escaped in place.
    """
    scan = _Scan(text, tag, whole_name)
    openers = set(scan.found) | (scan.unfinished if cut else set())
    pieces, last = [], 0
    for _, end in sorted(openers):
        pieces += [text[last:end], "\\"]
        last = end
    return "".join(pieces) + text[last:]


def trim_cut_tag(text: str, tag: str) -> str:
    """Drop the piece of a `tag` that a cut left at the end of the text.

    Args:
        text: Text that was just cut.
        tag: The block's tag name, without brackets.

    Returns:
        The text without its partial trailing tag, at most MAX_TRIM shorter.
    """
    floor = len(text) - MAX_TRIM
    while True:
        scan = _Scan(text, tag, False)
        pieces = [start for start, end in
                  scan.unfinished | scan.interrupted
                  if start >= floor]
        if not pieces:
            return text
        text = text[:min(pieces)]


def untrusted_block_content(text: str, limit: Optional[int],
                            tag: str) -> str:
    """Prepare untrusted text to sit inside (or, for a correction, beside)
    the `tag` block: cut it, then escape it.

    Only a real cut trims the tail. Text that merely ENDS in '<' keeps its
    last characters — the judge must see at least what the generator saw.

    Args:
        text: The untrusted text.
        limit: Most characters to keep; None means uncapped.
        tag: The block's tag name, without brackets.

    Returns:
        The text, ready to place.
    """
    cut = limit is not None and len(text) > limit
    if cut:
        text = trim_cut_tag(text[:limit], tag)
    return escape_block_tags(text, tag, cut=cut)


def added_escapes(text: str, tag: str,
                  whole_name: bool = False) -> List[re.Pattern]:
    """Patterns for the tags escape_block_tags would escape in the seeker's
    own text, as a reply may quote them back.

    Args:
        text: The seeker's text, unescaped.
        tag: The block's tag name, without brackets.
        whole_name: As given to escape_block_tags.

    Returns:
        One pattern per distinct tag. Group 1 is what goes before the
        backslashes and group 2 what goes after.
    """
    patterns = {}
    for (start, end), name_end in _Scan(text, tag, whole_name).found.items():
        name = r"\s+".join(map(re.escape, re.split(r"\s+",
                                                   text[end:name_end])))
        pattern = re.compile(f"({re.escape(text[start:end])})\\\\+({name})",
                             re.IGNORECASE)
        patterns[pattern.pattern] = pattern
    return list(patterns.values())


def remove_added_escapes(text: str, patterns: Iterable[re.Pattern],
                         raw_json: bool = False) -> str:
    """Take back out of a reply the backslashes added to the seeker's text.

    Args:
        text: The reply, or one of its documents.
        patterns: From added_escapes.
        raw_json: The text is the reply before it is parsed, where a
            backslash before a quote is JSON's own: leave it.

    Returns:
        The text with the seeker's own spelling.
    """
    def clean(match) -> str:
        if raw_json and match.group(2)[0] == '"':
            return match.group(0)
        return match.group(1) + match.group(2)

    for pattern in patterns:
        text = pattern.sub(clean, text)
    return text

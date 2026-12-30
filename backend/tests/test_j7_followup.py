"""J-7 follow-up — the two loose ends the J-7 review left open.

AC-1  Every third-party package the app imports is a DECLARED direct
      dependency, with a floor (name>=version) in the place
      scripts/check_dev_lock.py reads floors from (requirements.txt).
      Today one is not: app/services/pdf_service.py imports fontTools,
      which is installed only because fpdf2 happens to depend on it —
      a Dependabot bump of fpdf2 that drops fontTools would break the
      import in production while every lock check stays green.
      Nothing about the lock files changes: fonttools is already pinned
      in both; only the declaration is missing.

AC-2  A fallback font candidate that cannot be used logs ONE warning,
      and it says what actually happened. Today a font file that cannot
      be opened logs two warnings — 'could not be opened', then 'has no
      TrueType (glyf) outlines', which is not what happened: the file
      was never read far enough to have outlines at all. A missing
      candidate stays silent (it costs only the glyphs it would have
      added, and an operator who has installed no extra font is not
      being warned at).

Every font below is BUILT at test time with fontTools.fontBuilder, the
same technique tests/test_j7_pdf_font_fallback.py uses (this file does
not touch it): no font file is committed and nothing depends on the
host's fonts.
"""

import ast
import importlib.metadata
import importlib.util
import logging
import pathlib
import re
import sys

from fontTools.fontBuilder import FontBuilder
from fontTools.pens.t2CharStringPen import T2CharStringPen
from fontTools.pens.ttGlyphPen import TTGlyphPen

from app.services import pdf_service

BACKEND_DIR = pathlib.Path(__file__).resolve().parents[1]
LOGGER_NAME = "app.services.pdf_service"

# The name a character of which only the fallback font has a glyph, and
# the charsets of the two built fonts: the primary is Latin-only (like
# DejaVu in the production images), the fallback carries ONLY the CJK
# name — nothing the primary already has — so any CJK glyph in a
# render's text layer can only have come from the fallback font.
CJK_NAME = "王伟"
LATIN_CHARSET = (
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789 .,;:!?'\"()-—’éèçüåäöô"
)
FALLBACK_CHARSET = CJK_NAME

# A body whose every character the Latin primary covers (including the
# 'é' and '—' the glyph-survival check insists on).
BODY = (
    "Dear Hiring Manager,\n"
    "\n"
    "I am applying for the backend developer role at Acme. My five "
    "years of experience make me a strong fit — and I am excited about "
    "this rôle in your géniale équipe.\n"
    "\n"
    "Best regards,\n"
)
ASCII_NAME = "Test Candidate"

OPENED = "could not be opened"
NO_GLYF = "has no TrueType (glyf) outlines"


# --------------------------------------------------------------------------
# AC-2 fixtures: fonts built the way tests/test_j7_pdf_font_fallback.py
# builds them.
# --------------------------------------------------------------------------
def _box(pen, width=500, height=700):
    """A closed rectangle outline — a real drawn glyph, however plain."""
    pen.moveTo((0, 0))
    pen.lineTo((0, height))
    pen.lineTo((width, height))
    pen.lineTo((width, 0))
    pen.closePath()
    return pen


def _build_font(path, charset, family, *, cff=False):
    """A minimal font file covering exactly `charset` (plus space).

    glyf outlines by default (TrueType) — the outline kind the renderer
    accepts; with cff=True the very same coverage is laid out as CFF
    charstrings in an OTF, the outline kind it must refuse.
    """
    charset = set(charset) | {" "}
    cmap = {0x20: "space"}
    names = ["space"]
    for index, char in enumerate(sorted(c for c in charset if c != " ")):
        name = f"g{index}"
        cmap[ord(char)] = name
        names.append(name)
    glyph_order = [".notdef"] + names
    builder = FontBuilder(1000, isTTF=not cff)
    builder.setupGlyphOrder(glyph_order)
    builder.setupCharacterMap(cmap)
    widths = {name: (300 if name == "space" else 500, 0) for name in glyph_order}
    if cff:
        char_strings = {}
        for name in glyph_order:
            pen = T2CharStringPen(widths[name][0], None)
            if name != ".notdef":
                _box(pen)
            char_strings[name] = pen.getCharString()
        builder.setupCFF(family, {"FullName": family}, char_strings, {})
    else:
        glyphs = {".notdef": _box(TTGlyphPen(None), 300, 300).glyph()}
        for name in names:
            glyphs[name] = _box(TTGlyphPen(None)).glyph()
        builder.setupGlyf(glyphs)
    builder.setupHorizontalMetrics(widths)
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": family, "styleName": "Regular"})
    builder.setupOS2()
    builder.setupPost()
    builder.save(str(path))
    return str(path)


# --------------------------------------------------------------------------
# AC-1
# --------------------------------------------------------------------------
def _norm(name):
    """PEP 503 name normalisation (fontTools == fonttools, PyJWT == pyjwt)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _top_level_imports():
    """The top-level package of every absolute import in backend/app."""
    packages = set()
    for path in sorted((BACKEND_DIR / "app").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                packages.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    packages.add(node.module.split(".")[0])
    return packages


def _floors():
    """name (normalised) -> floor version, from requirements.txt — the
    file scripts/check_dev_lock.py reads floors from, i.e. the only
    place a floor IS a declaration. Only `name>=version` is a floor; a
    line with any other specifier declares nothing here (the check
    reads floors, and fails closed on shapes it cannot read)."""
    floors = {}
    for raw in (BACKEND_DIR / "requirements.txt").read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = re.fullmatch(
            r"([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?\s*>=\s*(\S+)", line
        )
        if match:
            floors[_norm(match.group(1))] = match.group(3)
    return floors


def _pins(path):
    """name (normalised) -> pinned version, from a lock file."""
    pins_ = {}
    for raw in path.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        name, sep, version = line.partition("==")
        if sep:
            pins_[_norm(name)] = version.strip()
    return pins_


def _release(version):
    """A plain numeric release as an int tuple, or None when it is not one."""
    if not re.fullmatch(r"\d+(\.\d+)*", version):
        return None
    return tuple(int(part) for part in version.split("."))


def _check_dev_lock_module():
    path = BACKEND_DIR / "scripts" / "check_dev_lock.py"
    spec = importlib.util.spec_from_file_location("check_dev_lock_j7f", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ac_1():
    """AC-1: nothing the app imports rides in on another package's
    dependency — every third-party import is a declared direct
    dependency with a floor in requirements.txt."""
    stdlib = set(sys.stdlib_module_names)
    distributions = importlib.metadata.packages_distributions()
    declared = _floors()

    collected = sorted(
        package
        for package in _top_level_imports()
        if package not in stdlib and package != "app"
    )

    # The import the contract is about is still imported: deleting or
    # hiding `from fontTools.ttLib import TTFont` must not pass this.
    assert "fontTools" in collected, (
        "fontTools must still be imported by the app — the point of "
        "AC-1 is to DECLARE it, not to stop using it"
    )

    undeclared = []
    for package in collected:
        providing = distributions.get(package) or distributions.get(package.lower())
        if not providing:
            # An import that maps to no installed distribution is just as
            # undeclared as one whose distribution has no floor.
            undeclared.append(package)
            continue
        if not any(_norm(distribution) in declared for distribution in providing):
            undeclared.append(providing[0])
    assert undeclared == [], (
        f"app imports {undeclared} without a floor in requirements.txt — "
        "every third-party package the app imports must be declared as a "
        "direct dependency there (it is installed today only because "
        "another package happens to require it)"
    )

    # The floor is a floor of the thing that is pinned: not above the
    # version requirements.lock pins (and the lock files do not change —
    # fonttools is already pinned in both, only the declaration is new).
    floor = _release(_floors()[_norm("fonttools")])
    pinned = _release(_pins(BACKEND_DIR / "requirements.lock")[_norm("fonttools")])
    assert floor is not None and pinned is not None and floor <= pinned, (
        f"fonttools floor {_floors()[_norm('fonttools')]} is above the "
        f"requirements.lock pin — bump both locks together"
    )

    # Declaring it must not break the lock-split guard.
    assert _check_dev_lock_module().main() == 0


# --------------------------------------------------------------------------
# AC-2
# --------------------------------------------------------------------------
def _warnings(caplog):
    """The WARNING-or-worse records from the service under test."""
    return [
        record
        for record in caplog.records
        if record.name == LOGGER_NAME and record.levelno >= logging.WARNING
    ]


def test_ac_2(tmp_path, monkeypatch, caplog):
    """AC-2: one warning per unusable fallback candidate, saying what
    actually happened; nothing for a missing one; and a candidate that
    cannot be used never costs the glyphs a LATER candidate has."""
    primary = _build_font(tmp_path / "primary.ttf", LATIN_CHARSET, "J7fPrimary")
    usable = _build_font(
        tmp_path / "usable.ttf", FALLBACK_CHARSET, "J7fUsableFallback"
    )
    cff = _build_font(
        tmp_path / "cff.otf", FALLBACK_CHARSET, "J7fCffFallback", cff=True
    )
    not_a_font = tmp_path / "not-a-font.ttf"
    not_a_font.write_bytes(b"definitely not a font - there is no sfnt header here\n")
    missing = str(tmp_path / "no-such-font.ttf")
    assert not pathlib.Path(missing).exists()

    monkeypatch.setattr(pdf_service, "_resolve_unicode_font", lambda: primary)

    def render(candidates, name=ASCII_NAME):
        """Render a verified cover letter with these fallback candidates —
        verified, so a render that lost a glyph raises instead of
        returning a plausible-looking PDF."""
        monkeypatch.setattr(
            pdf_service, "FALLBACK_FONT_CANDIDATES", list(candidates)
        )
        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            return pdf_service.verified_cover_letter_pdf(BODY, name)

    def extracted_phrase_survives(blob):
        extracted = pdf_service.extract_text(blob)
        assert (
            pdf_service.normalize_ws("Dear Hiring Manager")
            in pdf_service.normalize_ws(extracted)
        ), extracted

    # --- (1) an existing file that is not a font: ONE warning, and it
    # says the file could not be opened — not that it lacks outlines ---
    caplog.clear()
    extracted_phrase_survives(render([str(not_a_font)]))
    warned = _warnings(caplog)
    assert len(warned) == 1, [record.getMessage() for record in warned]
    message = warned[0].getMessage()
    assert str(not_a_font) in message, message
    assert OPENED in message, message
    assert not any(
        NO_GLYF in record.getMessage() for record in caplog.records
    ), "a file that could not be opened was also reported as having no outlines"

    # --- (2) a font with CFF outlines: ONE warning, and it says THAT ---
    caplog.clear()
    extracted_phrase_survives(render([cff]))
    warned = _warnings(caplog)
    assert len(warned) == 1, [record.getMessage() for record in warned]
    message = warned[0].getMessage()
    assert cff in message, message
    assert "no TrueType (glyf) outlines" in message, message

    # --- (3) a path that does not exist: no warning at all ---
    caplog.clear()
    extracted_phrase_survives(render([missing]))
    assert _warnings(caplog) == [], [
        record.getMessage() for record in _warnings(caplog)
    ]

    # --- (4) the unusable file first, a usable font after it: still one
    # warning, and the usable font's glyphs ARE in the text layer ---
    caplog.clear()
    blob = render([str(not_a_font), usable], name=CJK_NAME)
    extracted = pdf_service.extract_text(blob)
    assert "王" in extracted and "伟" in extracted, extracted
    warned = _warnings(caplog)
    assert len(warned) == 1, [record.getMessage() for record in warned]
    assert str(not_a_font) in warned[0].getMessage(), warned[0].getMessage()
    assert OPENED in warned[0].getMessage(), warned[0].getMessage()

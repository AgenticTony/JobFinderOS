"""J-7 follow-up — the font library is a declared dependency, and a
fallback font that cannot be used logs ONE true warning.

Two loose ends the J-7 review left:

  * app/services/pdf_service.py imports fontTools directly (the outline
    probe), but nothing declares it: the package is installed only
    because fpdf2 happens to depend on it, so any fpdf2 release that
    drops the dependency breaks the render at import time — in
    production, not in CI, which installs the same lock today.
  * a fallback font file that cannot be OPENED logged two warnings: the
    probe's own "could not be opened", then the caller's "has no TrueType
    (glyf) outlines" — which is not what happened. An operator reading
    the log was sent hunting for a CFF font that does not exist.

test_ac_1  every third-party package backend/app imports is a declared
           direct dependency with a floor (name>=version) in the one
           place scripts/check_dev_lock.py reads floors from
           (backend/requirements.txt); today fontTools is the single
           exception. Deleting or hiding the import does not pass: the
           test asserts fontTools is still among the collected imports.
test_ac_2  one warning per unusable candidate, naming the real reason:
           an unopenable file says "could not be opened" (and never
           claims an outline problem it never got far enough to check),
           a CFF-outline font says "no TrueType (glyf) outlines", a
           missing path stays silent, and a usable candidate behind an
           unusable one still contributes its glyphs.

Every font below is BUILT at test time with fontTools.fontBuilder, as
tests/test_j7_pdf_font_fallback.py builds them: nothing depends on the
host's fonts, and no font file is committed.
"""

import ast
import importlib.util
import logging
import pathlib
import re
import sys
from importlib.metadata import packages_distributions

import pytest
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.t2CharStringPen import T2CharStringPen
from fontTools.pens.ttGlyphPen import TTGlyphPen

from app.services import pdf_service

BACKEND_DIR = pathlib.Path(__file__).resolve().parents[1]

# The two log lines this follow-up is about (AC-2) — the second is the
# lie a file that cannot be opened used to tell.
COULD_NOT_BE_OPENED = "could not be opened"
NO_GLYF = "has no TrueType (glyf) outlines"
PDF_SERVICE_LOG = "app.services.pdf_service"

# A body every character of the Latin primary covers, and the name only
# the fallback font can draw (the glyph the primary lacks).
LATIN_CHARSET = (
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789 .,;:!?'\"()-—’éèçüåäöô"
)
CJK_NAME = "王伟"
FALLBACK_CHARSET = CJK_NAME
BODY = (
    "Dear Hiring Manager,\n"
    "\n"
    "I am applying for the backend developer role at Acme. My five "
    "years of experience make me a strong fit — and I am excited about "
    "this rôle in your géniale équipe.\n"
    "\n"
    "Best regards,\n"
)
# A name the primary covers on its own: no fallback glyph is needed, so
# the render below proves nothing but the candidate handling.
LATIN_NAME = "Test Candidate"


# --------------------------------------------------------------------------
# AC-1 — every imported third-party package is declared
# --------------------------------------------------------------------------

_FLOOR = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?\s*>=\s*(\S+)")


def _norm(name: str) -> str:
    """PEP 503 normalisation (fontTools == fonttools)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _floors(path: pathlib.Path) -> dict:
    """name (normalised) -> floor version for every requirements.txt line.

    A line that is not a floor fails the test rather than being skipped:
    a specifier this test cannot read is a dependency it cannot vouch for.
    """
    floors = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = _FLOOR.fullmatch(line)
        assert match, f"{path.name}: not a name>=version floor: {line!r}"
        floors[_norm(match.group(1))] = match.group(3)
    return floors


def _lock_pin(name: str) -> str:
    """The version requirements.lock pins for `name` (normalised)."""
    for raw in (BACKEND_DIR / "requirements.lock").read_text(
        encoding="utf-8"
    ).splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            pin, sep, version = line.partition("==")
            if sep and _norm(pin.strip()) == _norm(name):
                return version.strip()
    raise AssertionError(f"requirements.lock does not pin {name}")


def _release(version: str):
    parts = [int(x) for x in version.split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _imported_top_level_packages() -> set:
    """The top-level package of every absolute import in backend/app."""
    imported = set()
    for path in sorted((BACKEND_DIR / "app").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                # relative imports (level > 0) stay inside the app
                if node.level == 0 and node.module:
                    imported.add(node.module.split(".")[0])
    return imported


def _check_dev_lock():
    path = BACKEND_DIR / "scripts" / "check_dev_lock.py"
    spec = importlib.util.spec_from_file_location("check_dev_lock", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ac_1():
    """AC-1: every third-party package backend/app imports is a declared
    direct dependency, with a floor where scripts/check_dev_lock.py reads
    them — today fontTools is installed only because fpdf2 depends on it."""
    third_party = sorted(
        name
        for name in _imported_top_level_packages()
        if name != "app" and name not in sys.stdlib_module_names
    )
    # The import this follow-up exists for cannot be removed to pass:
    # pdf_service uses fontTools for the outline probe.
    assert "fontTools" in third_party

    floors = _floors(BACKEND_DIR / "requirements.txt")
    distributions = packages_distributions()
    undeclared = sorted(
        package
        for package in third_party
        # an import that maps to no installed distribution is undeclared too
        if not any(_norm(dist) in floors for dist in distributions.get(package, ()))
    )
    assert undeclared == [], (
        f"imported but never declared in requirements.txt: {undeclared} — "
        "each is installed only as somebody else's transitive dependency, "
        "so a dependency drop breaks the app where it is imported"
    )

    # The guard agrees: every floor (fonttools' included) is one the
    # production lock actually meets, and no lock file had to change.
    assert _check_dev_lock().main() == 0
    assert "fonttools" in floors, "the fontTools import needs its own floor"
    assert _release(floors["fonttools"]) <= _release(_lock_pin("fonttools")), (
        floors["fonttools"],
        _lock_pin("fonttools"),
    )


# --------------------------------------------------------------------------
# AC-2 — one warning, and it names the real reason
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
    """Build a minimal font file covering exactly `charset` (plus space).

    glyf outlines by default (TrueType); with cff=True the same coverage
    is laid out as CFF charstrings — the outline kind the renderer must
    refuse as a fallback.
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


@pytest.fixture()
def primary_font(tmp_path):
    """A working Latin-only primary (like DejaVu in the production images)."""
    return _build_font(tmp_path / "primary.ttf", LATIN_CHARSET, "J7FollowupPrimary")


@pytest.fixture()
def fallback_font(tmp_path):
    """A working fallback carrying the CJK glyphs the primary lacks."""
    return _build_font(tmp_path / "fallback.ttf", FALLBACK_CHARSET, "J7FollowupFallback")


def _use_fonts(monkeypatch, primary, fallbacks):
    """Point the renderer at a built primary and a fallback candidate list."""
    monkeypatch.setattr(pdf_service, "_resolve_unicode_font", lambda: primary)
    monkeypatch.setattr(pdf_service, "FALLBACK_FONT_CANDIDATES", list(fallbacks))


def _warnings(caplog):
    """The WARNING records the renderer's own logger emitted."""
    return [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and record.name == PDF_SERVICE_LOG
    ]


def _render_and_extract(caplog, monkeypatch, primary, candidates, name):
    """Render a cover letter with these candidates and return its text.

    The verified builder re-opens and checks its own output, so a broken
    render raises here — in every case below the document must still be
    produced and machine-readable.
    """
    caplog.clear()
    _use_fonts(monkeypatch, primary, candidates)
    with caplog.at_level(logging.WARNING, logger=PDF_SERVICE_LOG):
        blob = pdf_service.verified_cover_letter_pdf(BODY, name)
    extracted = pdf_service.normalize_ws(pdf_service.extract_text(blob))
    assert "Cover Letter" in extracted and "rôle" in extracted, extracted
    return extracted, _warnings(caplog)


def test_ac_2(primary_font, fallback_font, tmp_path, monkeypatch, caplog):
    """AC-2: a fallback candidate that cannot be used logs exactly one
    warning, and the warning says what actually happened."""
    # case 1 — a file that exists but is not a font: one warning naming
    # the path and the real reason (it could not be opened), and never
    # the outline complaint of a check it never got far enough to make.
    not_a_font = tmp_path / "not-a-font.txt"
    not_a_font.write_bytes(b"plain text, not a font, no tables at all\n")
    extracted, warnings = _render_and_extract(
        caplog, monkeypatch, primary_font, [str(not_a_font)], LATIN_NAME
    )
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert str(not_a_font) in warnings[0].getMessage(), warnings[0].getMessage()
    assert COULD_NOT_BE_OPENED in warnings[0].getMessage(), (
        warnings[0].getMessage()
    )
    assert not any(NO_GLYF in r.getMessage() for r in caplog.records), (
        [r.getMessage() for r in caplog.records]
    )

    # case 2 — a real font whose outlines are CFF, not TrueType: one
    # warning naming the path and the outline reason.
    cff = _build_font(
        tmp_path / "cff-fallback.otf", FALLBACK_CHARSET, "J7FollowupCff", cff=True
    )
    extracted, warnings = _render_and_extract(
        caplog, monkeypatch, primary_font, [cff], LATIN_NAME
    )
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert cff in warnings[0].getMessage(), warnings[0].getMessage()
    assert "no TrueType (glyf) outlines" in warnings[0].getMessage(), (
        warnings[0].getMessage()
    )

    # case 3 — a path that is not there: no candidate to complain about,
    # so not one warning.
    missing = str(tmp_path / "no-such-font.ttf")
    assert not pathlib.Path(missing).exists()
    extracted, warnings = _render_and_extract(
        caplog, monkeypatch, primary_font, [missing], LATIN_NAME
    )
    assert warnings == [], [r.getMessage() for r in warnings]

    # case 4 — the unusable file first, a usable font behind it: still
    # exactly one warning (for the file that cannot be opened), and the
    # usable candidate still contributes the glyph only it has.
    extracted, warnings = _render_and_extract(
        caplog,
        monkeypatch,
        primary_font,
        [str(not_a_font), fallback_font],
        CJK_NAME,
    )
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert str(not_a_font) in warnings[0].getMessage()
    assert COULD_NOT_BE_OPENED in warnings[0].getMessage()
    assert "王" in extracted and "伟" in extracted, extracted

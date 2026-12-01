"""Fabrication guard — Layer A: the deterministic checker.

WO-01 / Invariant #4: every fact in a tailored CV or cover letter must
trace to the source CV. Until this module, the invariant was enforced by
prompt text alone; every test touching tailoring mocked the tailor, so
nothing ever verified WHAT was written.

DESIGN CONSTRAINTS (from the WO, hard-won):

1. Translation invariance. The tailored document may be in a different
   language than the CV (an English CV tailored to a Swedish posting
   produces Swedish). Only atoms that survive translation are checked
   deterministically: employers, dates, numbers, credentials and
   technologies. Job titles and prose are NOT matched ("Developer" ->
   "Utvecklare") — semantic fidelity is Layer B's (the LLM judge) job.
   A claim absent here is not proof of honesty, only of the absence of a
   mechanically detectable invention.

2. Diacritics are letters. Swedish å ä ö are distinct letters, not
   accented a/o — normalisation is casefold + whitespace collapse ONLY.

3. Tiered confidence. credential/organisation/year/metric findings are
   high-confidence (near-exact, translation-invariant) and drive
   regeneration→block. technology findings are advisory ("Azure" vs
   "Microsoft Azure") and drive review-UI flags only.
"""

import re
from dataclasses import dataclass, field
from typing import List

# --------------------------------------------------------------------------
# Claim extraction
# --------------------------------------------------------------------------

@dataclass
class Claim:
    """An atom asserted in the tailored document. `context` is the
    surrounding sentence so the review UI can show WHERE the unverified
    claim appears."""
    kind: str          # year | organisation | credential | metric | technology
    value: str
    context: str = ""
    tier: str = field(default="advisory")  # high | advisory


HIGH_CONFIDENCE = {"year", "organisation", "credential", "metric"}
ADVISORY = {"technology"}

# Capitalised-run tokens that are never organisation names: section
# headers, salutations/sign-offs, sentence-start words, months, languages,
# countries we serve. Breaking a run on any of these prevents
# "Dear Hiring Manager" and "Professional Summary" registering as employers.
_ORG_STOPWORDS = {
    # salutations / sign-offs
    "dear", "hello", "hi", "hey", "sincerely", "regards", "yours", "truly",
    "best", "kind", "wishes", "thanks", "thank", "you",
    # section headers (EN + SV)
    "summary", "professional", "profile", "experience", "work", "education",
    "skills", "skill", "certifications", "certificates", "projects", "career",
    "about", "references", "languages", "technologies", "technical",
    "interests", "volunteer", "volunteering", "awards", "honors", "publications",
    "sammanfattning", "profil", "erfarenhet", "arbetslivserfarenhet", "utbildning",
    "kunskaper", "sprak", "språk", "projekt", "referenser", "intressen",
    "uppdragsHistorik", "certifieringar", "kompetenser", "körmål", "körmål",
    # common sentence-start / structural words
    "i", "my", "me", "the", "a", "an", "in", "at", "for", "with", "as", "and",
    "but", "or", "we", "your", "their", "this", "that", "these", "those", "it",
    "its", "our", "his", "her", "he", "she", "they", "from", "to", "of", "on",
    "by", "was", "were", "is", "are", "have", "has", "had", "be", "been",
    "am", "will", "would", "can", "could", "led", "worked", "built",
    "developed", "designed", "managed", "created", "drove", "owned",
    "delivered", "improved", "reduced", "increased", "grew", "started",
    "joined", "left", "since", "until", "during", "while", "when", "where",
    "what", "who", "how", "why", "not", "also", "more", "most", "over",
    "under", "between", "after", "before", "about", "into", "across",
    "arbetade", "utvecklade", "byggde", "ledde", "skapade", "hanterade",
    "forbattrade", "förbättrade", "minskade", "okade", "ökade", "var", "nu",
    "underhöll", "underhall", "ansvarade", "driv", "drev", "startade",
    "juniorutvecklare", "mjukvaruingenjör", "seniorutvecklare",
    # live-judge FP classes (2026-08-27): Swedish salutations/connectors,
    # skill-list glue words, title prefixes
    "hej", "med", "och", "implemented", "gdpr", "product", "databases",
    "apis", "ai", "programmerare", "fullstack", "frontend", "backend",
    "använder", "anvander",
    # country/region names — location enumerations glue into runs
    # ("Sweden, Germany" is a remote listing's reach, not an employer)
    "sweden", "germany", "sverige", "tyskland", "europe", "europa",
    "france", "frankrike", "spain", "spanien", "netherlands", "nederländerna",
    "norway", "norge", "denmark", "danmark", "finland", "uk", "usa",
    "united", "kingdom", "states", "canada", "australia", "schweiz",
    # months / weekdays / languages / misc calendar (EN + SV)
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december",
    "januari", "februari", "mars", "april", "maj", "juni", "juli", "augusti",
    "september", "oktober", "november", "december",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "english", "swedish", "german", "french", "spanish", "engelska", "svenska",
    "tyska", "franska", "spanska",
    "curriculum", "vitae", "resume", "cv",
}

_CREDENTIAL_PATTERNS = [
    r"\bb\.?sc\.?\b", r"\bm\.?sc\.?\b", r"\bb\.?eng\.?\b", r"\bm\.?eng\.?\b",
    r"\bph\.?d\.?\b", r"\bmba\b", r"\bbachelor(?:'s)?\b", r"\bmaster(?:'s)?\b",
    r"\bdoctorate\b", r"\bcertified\s+\w+(?:\s+\w+)?",
    r"\baz-?\d{3}\b", r"\bcka\d{2,}\b", r"\baws\s+certified\b",
    r"\bcissp\b", r"\bpmp\b", r"\bcsm\b",
    # Swedish degrees
    r"\bcivilingenjör\b", r"\bhögskoleingenjör\b", r"\bhogskoleingenjor\b",
    r"\bkandidatexamen\b", r"\bmasterexamen\b", r"\bdoktorsexamen\b",
]

# Degree equivalence groups: abbreviations are translation-invariant but
# degree NAMES translate ("MSc" <-> "Masterexamen"). A credential claim is
# supported when any member of its group appears in the source.
_CREDENTIAL_GROUPS = [
    {"master", "msc", "m.sc", "masterexamen", "magisterexamen",
     "master s", "msc ", "m sc"},
    {"bachelor", "bsc", "b.sc", "kandidatexamen"},
    {"phd", "doctorate", "doktorsexamen", "ph.d"},
    {"civilingenjör", "civilingenjor"},
    {"högskoleingenjör", "hogskoleingenjor"},
]

_TECHNOLOGY_VOCABULARY = [
    "kubernetes", "docker", "terraform", "ansible", "jenkins", "github",
    "gitlab", "bitbucket", "elk", "prometheus", "grafana", "datadog",
    "aws", "azure", "gcp", "google cloud", "heroku", "vercel", "netlify",
    "react", "vue", "angular", "svelte", "next.js", "nuxt", "ember",
    "node.js", "express", "nestjs", "django", "flask", "fastapi", "spring",
    "laravel", "rails", ".net", "symfony",
    "postgresql", "mysql", "mongodb", "redis", "elasticsearch", "cassandra",
    "dynamodb", "sqlite", "kafka", "rabbitmq", "graphql", "grpc", "rest",
    "python", "javascript", "typescript", "java", "c#", "c++", "ruby",
    "golang", "rust", "kotlin", "swift", "scala", "php", "perl", "haskell",
    "pytorch", "tensorflow", "scikit-learn", "keras", "xgboost", "spark",
    "hadoop", "airflow", "dbt", "snowflake", "bigquery", "databricks",
    "machine learning", "deep learning", "nlp", "computer vision",
    "microservices", "ci/cd", "devops", "linux", "bash", "powershell",
]

_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
# Percentages, currency, "N years/persons", bare large numbers attached to %
_METRIC_RES = [
    # (?<!\w)...(?!\w): a trailing \b after '%' can never fire before a
    # space (same dead-boundary class as the u.s. lexicon bug)
    re.compile(r"(?<!\w)\d+(?:[.,]\d+)?\s*(?:%|percent|procent)(?!\w)", re.I),
    re.compile(r"[$€£]\s*\d+(?:[.,]\d+)?(?:\s*[mk])?\b", re.I),
    re.compile(r"\b\d+\s*(?:years?|år)\b", re.I),
    re.compile(r"\b\d+\s*(?:people|personer|team\s*members?|medarbetare)\b", re.I),
]

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")


def _normalise(text: str) -> str:
    """Casefold, strip punctuation, collapse whitespace. Diacritics are
    preserved (å ä ö are letters, not accents — constraint 2); punctuation
    is stripped because commas separate title/company/city in both CVs and
    tailored output ("Svenska Spel, Stockholm" must support the run
    "Svenska Spel Stockholm")."""
    return " ".join(re.sub(r"[^\w\s]", " ", text.casefold()).split())


def _sentences(text: str) -> List[str]:
    return [s.strip() for s in _SENTENCE_SPLIT.split(text) if s.strip()]


def _extract_years(text: str) -> List[Claim]:
    claims = []
    for sentence in _sentences(text):
        for match in _YEAR_RE.finditer(sentence):
            claims.append(Claim(kind="year", value=match.group(0),
                                context=sentence, tier="high"))
    return claims


def _org_tier(tokens) -> str:
    if len(tokens) >= 3 or any(t.casefold() in _CORPORATE_MARKERS
                               for t in tokens):
        return "high"
    return "advisory"


# Structural separators (2026-10-16, first beta users). The token regex skips
# these, so a capitalised run used to glue straight across them:
# 'Manager | Service Continuity', 'Tooling — Snowflake'. No
# organisation name spans an em/en dash or a pipe; a run now breaks
# there. ('&' does NOT break — 'Procter & Gamble', 'Johnson & Johnson
# Consulting' are names; see _heading_label_spans.) ':' does NOT break
# either: live_catch_580's real embellishment 'AI-baserade' is caught
# only as 'LLM AI-baserade', glued across '• AI & LLM: …' — breaking
# there would drop a recorded catch. ':' still ENDS a heading label.
_RUN_BREAK_RE = re.compile(r"[—–|]")
_LABEL_SEP_RE = re.compile(r"[—–|:]")
_BULLET_RE = re.compile(r"^[•●▪◦·*\-–]\s*")
_HEADING_CONNECTORS = {"&", "and", "och", "of", "for", "för", "the", "in"}


def _is_heading_shaped(segment: str) -> bool:
    """Short and Title-Case throughout: every word token is capitalised,
    a number, or a connector. Prose before a colon ('• Led a team at
    Northwind: …') has lowercase words and is NOT a heading."""
    words = re.findall(r"[\w'’.-]+|&", segment)
    return 0 < len(words) <= 8 and all(
        w[0].isupper() or w[0].isdigit() or w.casefold() in _HEADING_CONNECTORS
        for w in words)


def _heading_label_spans(sentence: str):
    """Character spans of HEADING LABELS — the framing text of a bullet
    ('• People Leadership & Budget — led…': the part before the first
    separator) and every segment of a '|' headline. Within a label, an
    '&'-joined run is a topic list ('Service Continuity & Release
    Coordination'), not an employer, and is demoted to advisory unless it
    carries a corporate marker — and only when the run lies ENTIRELY
    inside the label (a run glued across ':' into the content keeps its
    tier). Runs WITHOUT '&' keep their normal tier in a label —
    'Northwind Trading Company — led…' still blocks."""
    bullet = _BULLET_RE.match(sentence)
    body = bullet.end() if bullet else 0  # an '–' bullet is not a separator
    seps = list(_LABEL_SEP_RE.finditer(sentence, body))
    spans = []
    if "|" in sentence:
        starts = [body] + [m.end() for m in seps]
        ends = [m.start() for m in seps] + [len(sentence)]
        spans = list(zip(starts, ends))
    elif bullet and seps:
        spans = [(body, seps[0].start())]
    return [(a, b) for a, b in spans if _is_heading_shaped(sentence[a:b])]


# All-caps project headings (2026-10-26): 'SELECTED PROJECT — X Y PLATFORM
# (CUSTOMER)' is framing, but capitals alone prove nothing — 'NORTHWIND
# TRADING COMPANY — SENIOR ENGINEER' is an ordinary employer line. So the
# label before the separator must be project vocabulary, and a run is only
# demoted when it ENDS in a project noun: a fail-closed list, because an
# unknown shape staying blocked is recoverable and a hidden employer is not.
_PROJECT_LABEL_HEADS = {"project", "projects", "projekt", "nyckelprojekt",
                        "referensprojekt", "case"}
_PROJECT_LABEL_MODIFIERS = {"selected", "key", "notable", "featured", "recent",
                            "relevant", "major", "study", "studies", "utvalt",
                            "utvald", "utvalda"}
_PROJECT_NOUNS = {
    "project", "platform", "system", "migration", "programme", "program",
    "pipeline", "portal", "application", "app", "dashboard", "tool", "service",
    "engine", "rollout", "integration", "implementation", "transformation",
    "modernisation", "modernization", "upgrade", "redesign", "initiative",
    "plattform", "plattformen", "systemet", "migrering", "programmet",
    "lösning", "lösningen", "verktyg", "tjänst", "tjänsten", "införande",
    "modernisering",
}
_PROJECT_SEP_RE = re.compile(r"[—–|:]|\s-\s")


def _is_project_heading(sentence: str) -> bool:
    """An all-caps line of at most 12 words whose label, before the first
    separator, is project vocabulary and nothing else."""
    bullet = _BULLET_RE.match(sentence)
    body = sentence[bullet.end():] if bullet else sentence
    sep = _PROJECT_SEP_RE.search(body)
    if (sep is None or body != body.upper() or len(body.split()) > 12
            or not any(c.isalpha() for c in body)):
        return False
    label = set(re.findall(r"\w+", body[:sep.start()].casefold()))
    return (bool(label & _PROJECT_LABEL_HEADS)
            and label <= _PROJECT_LABEL_HEADS | _PROJECT_LABEL_MODIFIERS)


def _extract_organisations(text: str) -> List[Claim]:
    """Runs of >=2 consecutive capitalised tokens, with stoplist tokens
    and structural separators breaking runs. Single proper nouns are
    skipped — they are mostly sentence starts and cities, and the
    false-positive cost outweighs the coverage."""
    claims = []
    for sentence in _sentences(text):
        labels = _heading_label_spans(sentence)
        project_heading = _is_project_heading(sentence)
        run: List[str] = []
        state = {"amp": False, "start": 0, "end": 0, "paren": False}

        def flush():
            if len(run) >= 2 and not all(
                    t.casefold() in _GENERIC_TITLE_WORDS for t in run):
                tier = _org_tier(run)
                in_label = any(a <= state["start"] and state["end"] <= b
                               for a, b in labels)
                if (tier == "high" and in_label and state["amp"]
                        and not any(t.casefold() in _CORPORATE_MARKERS
                                    for t in run)):
                    tier = "advisory"
                # A parenthetical names a client, so it is never framing.
                if (tier == "high" and project_heading and not state["paren"]
                        and run[-1].casefold() in _PROJECT_NOUNS
                        and not any(t.casefold() in _CORPORATE_MARKERS
                                    for t in run)):
                    tier = "advisory"
                claims.append(Claim(kind="organisation", value=" ".join(run),
                                    context=sentence, tier=tier))
            run.clear()
            state["amp"] = False

        for m in re.finditer(r"[\w'’.-]+|&|[—–|]|[():]", sentence):
            raw = m.group(0)
            if raw in "():":
                # skipped elsewhere; a heading's segments must not glue
                if project_heading:
                    flush()
                    state["paren"] = raw == "("
                continue
            if raw == "&":
                if run:
                    state["amp"] = True  # glue, as before — but recorded
                continue
            if _RUN_BREAK_RE.fullmatch(raw):
                flush()
                continue
            tok = raw.rstrip(".")
            if (len(tok) >= 2 and tok[0].isupper()
                    and tok.casefold() not in _ORG_STOPWORDS
                    and any(c.isalpha() for c in tok)):
                if not run:
                    state["start"] = m.start()
                run.append(tok)
                state["end"] = m.end()
            else:
                flush()
        flush()
    return claims


def _extract_credentials(text: str) -> List[Claim]:
    claims = []
    lowered = _normalise(text)
    # map each pattern match back to a sentence for context
    for sentence in _sentences(text):
        s_low = _normalise(sentence)
        for pattern in _CREDENTIAL_PATTERNS:
            for match in re.finditer(pattern, s_low):
                claims.append(Claim(kind="credential",
                                    value=match.group(0).strip(),
                                    context=sentence, tier="high"))
    return _dedupe(claims, lowered)


def _extract_metrics(text: str) -> List[Claim]:
    claims = []
    for sentence in _sentences(text):
        for pattern in _METRIC_RES:
            for match in pattern.finditer(sentence):
                value = match.group(0).strip()
                # Normalise the numeric core: "40%" -> "40", "$3M" -> "3"
                num = re.search(r"\d+(?:[.,]\d+)?", value)
                if num:
                    claims.append(Claim(
                        kind="metric",
                        value=f"{value}|{num.group(0).replace(',', '.')}",
                        context=sentence, tier="high"))
    return claims


# Vocabulary normalised at COMPILE time: _normalise strips punctuation,
# so entries like '.net', 'c#', 'node.js', 'ci/cd' could never match a
# normalised haystack (the u.s.-lexicon dead-entry class). Spaces become
# \s+ so multi-word entries match across normalisation whitespace.
# Two haystacks, chosen per entry (review round 2: normalising the
# vocabulary made c#/c++/.net REACHABLE but also made them match bare
# 'c'/'net' in ordinary prose — "Grades: A, B, C" flagged C++). Entries
# carrying punctuation match against the RAW casefolded text, where
# 'c#' is still 'c#' and '.net' is still '.net'; plain entries match the
# normalised haystack as before. Same lesson as the u.s. lexicon:
# punctuation-bearing tokens need their own ground.
def _tech_pattern(entry: str):
    raw = entry.casefold()
    if re.search(r"\W", entry):
        # r4: no leading guard when the entry STARTS with punctuation —
        # '.net' must match inside 'ASP.NET' (preceded by a word char);
        # the trailing (?!\w) still refuses '.network'
        lead = "" if re.match(r"\W", entry) else r"(?<!\w)"
        pattern = re.compile(
            rf"{lead}{re.escape(raw).replace(re.escape(' '), r'\s+')}(?!\w)")
        haystack = "raw"
    else:
        pattern = re.compile(
            rf"(?<!\w){re.escape(_normalise(entry)).replace(re.escape(' '), r'\s+')}(?!\w)")
        haystack = "norm"
    return pattern, haystack


_TECH_PATTERNS = [(*_tech_pattern(t), t) for t in _TECHNOLOGY_VOCABULARY]


def _extract_technologies(text: str) -> List[Claim]:
    claims = []
    norm = _normalise(text)
    raw = " ".join(text.casefold().split())
    for pattern, haystack, name in _TECH_PATTERNS:
        if pattern.search(raw if haystack == "raw" else norm):
            claims.append(Claim(kind="technology", value=name,
                                context="", tier="advisory"))
    return claims


def _dedupe(claims: List[Claim], _) -> List[Claim]:
    seen = set()
    out = []
    for c in claims:
        # RAW casefold, not _normalise: 'c#' and 'c++' both normalise to
        # 'c' and collapsed into one claim (found via the dead-entry fix)
        # Context is part of the key (WO-23 round 5): the SAME value in
        # two sentences is TWO uses — deduping by value alone showed the
        # panel one sentence, and one confirmation then cleared uses the
        # user never saw. Identical (kind, value, sentence) still collapses
        # (the cover letter and tailored CV often repeat verbatim).
        key = (c.kind, c.value.casefold(), (c.context or "").casefold())
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out


def extract_claims(tailored_text: str) -> List[Claim]:
    """Every translation-invariant atom asserted in the tailored text."""
    claims = (
        _extract_years(tailored_text)
        + _extract_organisations(tailored_text)
        + _extract_credentials(tailored_text)
        + _extract_metrics(tailored_text)
        + _extract_technologies(tailored_text)
    )
    return _dedupe(claims, tailored_text)


# --------------------------------------------------------------------------
# Verification
# --------------------------------------------------------------------------

def _metric_supported(claim: Claim, source_norm: str) -> bool:
    """A metric is supported when its numeric core appears in the source
    within the same metric kind (a '40%' needs a '40%' — a bare '40'
    elsewhere is not support for a percentage)."""
    value, num = claim.value.split("|", 1)
    kind_hint = "%" if ("%" in value or "percent" in value.lower()
                        or "procent" in value.lower()) else None
    if kind_hint:
        # every percentage in the source
        src_nums = {
            m.group(1).replace(",", ".")
            for m in re.finditer(
                r"(?<!\w)(\d+(?:[.,]\d+)?)\s*(?:%|percent|procent)(?!\w)",
                source_norm, re.I)
        }
        return num in src_nums
    # currency / durations / team sizes: numeric core anywhere in source
    return re.search(rf"(?<!\d){re.escape(num)}(?!\d)", source_norm) is not None


_CONNECTORS = {"and", "och", "med", "i", "at", "på", "pa", "of", "in", "to"}


def _strip_connectors(tokens):
    return [t for t in tokens if t not in _CONNECTORS]


def unsupported_claims(source_cv: str, tailored_text: str,
                       allowed_names: List[str] = None) -> List[Claim]:
    """Atoms asserted in tailored_text that do not appear in source_cv.

    Checks ONLY translation-invariant atoms; matching is casefold +
    whitespace-collapsed substring against the source, diacritics
    preserved. `allowed_names` are legitimate non-CV entities — the
    addressee company being applied to is context, not a career claim
    (a live-judge FP class: 'Hej Birger AB' is the employer, not a
    fabricated history). A claim absent here is not proof of honesty,
    only of the absence of a mechanically detectable invention (Layer B
    judges semantics; Layer C acts on these findings).
    """
    src = _normalise(source_cv or "")
    src_tokens = set(_strip_connectors(src.split()))
    src_noc = " ".join(_strip_connectors(src.split()))
    # Metrics need the % signs intact — _normalise strips punctuation,
    # which would delete the very atom being matched
    src_raw = " ".join((source_cv or "").casefold().split())
    allowed = [_normalise(n) for n in (allowed_names or []) if n]
    findings: List[Claim] = []

    for claim in extract_claims(tailored_text or ""):
        value = _normalise(claim.value)
        if claim.kind != "organisation" and value in allowed:
            continue  # exact allowed context (company/title), not substring
        if claim.kind == "organisation":
            # TOKEN-WISE subtraction (review finding): a substring match
            # let 'Software Engineer, Acme Global Ltd' ride through on the
            # allowed title 'software engineer'. Strip the allowed tokens;
            # judge the remainder. Empty/generic remainder = pure context.
            v_tokens = _strip_connectors(value.split())
            for a in allowed:
                a_tokens = _strip_connectors(a.split())
                if a_tokens and all(t in v_tokens for t in a_tokens):
                    v_tokens = [t for t in v_tokens if t not in a_tokens]
            if not v_tokens or all(t in _GENERIC_TITLE_WORDS
                                   for t in v_tokens):
                continue
            remainder = " ".join(v_tokens)
            if _org_supported(claim, src) or _org_supported(claim, src_noc):
                continue
            if all(t in src_tokens for t in v_tokens):
                continue
            if remainder != value:
                # the glue was context; the remainder is the real claim
                # never MORE confident than the run it came from (a
                # demoted heading label must not re-promote on rebuild)
                findings.append(Claim(
                    kind="organisation", value=remainder,
                    context=claim.context,
                    tier=(_org_tier(v_tokens) if claim.tier == "high"
                          else "advisory")))
            else:
                findings.append(claim)
            continue
        if claim.kind == "metric":
            if not _metric_supported(claim, src_raw):
                findings.append(claim)
            continue
        if claim.kind == "technology":
            # r4: verification is LENIENT where extraction is STRICT.
            # Extraction needs the raw ground (bare 'c' in prose must not
            # match); verification reads a human CV whose formatting is
            # arbitrary ('Node JS' must support a tailored 'Node.js') —
            # so punctuated entries verify by their word tokens joined
            # with a separator-tolerant gap. Single-word-token entries
            # (c#, c++) have no gap to flex: exact raw, else a lone 'c'
            # would support them.
            if re.search(r"\W", claim.value):
                tokens = re.findall(r"\w+", claim.value)
                if len(tokens) >= 2:
                    verify = re.compile(r"\W*".join(map(re.escape, tokens)))
                    if not verify.search(src_raw):
                        findings.append(claim)
                elif claim.value.casefold() not in src_raw:
                    findings.append(claim)
            elif _normalise(claim.value) not in src:
                findings.append(claim)
            continue
        if claim.kind == "credential":
            if not _credential_supported(claim, src):
                findings.append(claim)
            continue
        if value not in src:
            findings.append(claim)

    return findings


def _credential_supported(claim: Claim, src: str) -> bool:
    """Direct substring, or any member of the claim's degree-equivalence
    group present in the source (degree names translate; abbreviations
    and certifications like 'AWS Certified' do not and stay strict)."""
    value = _normalise(claim.value)
    if value in src:
        return True
    for group in _CREDENTIAL_GROUPS:
        if any(member in value for member in group if len(member) > 3):
            if any(member in src for member in group):
                return True
    return False


# Title/structural words that may appear inside an organisation run but
# cannot ESTABLISH its identity — a window consisting only of these
# ("Software Engineer") must not validate a run whose employer part
# ("Acme Global Ltd") is fabricated.
# Corporate markers: a run carrying one of these (or 3+ tokens) is a
# plausible employer name and stays HIGH-confidence. Bare 2-token runs
# without markers ("Hiring Team", "Berlin EU", "Practices Agile") demote
# to ADVISORY — the live judge showed capitalised-run extraction has an
# irreducible phrase-glue FP tail on real prose, and regeneration is too
# costly a response for it.
_CORPORATE_MARKERS = {"ab", "ab", "ltd", "llc", "inc", "plc", "gmbh",
                      "ag", "group", "holding", "holdings", "solutions",
                      "consulting", "technologies", "systems", "labs",
                      # 2026-10-16: 'worked at Acme Corp' was advisory
                      "corp", "corporation",
                      "studio", "studios", "ventures", "capital"}

_GENERIC_TITLE_WORDS = {
    "software", "engineer", "developer", "senior", "junior", "manager",
    "director", "consultant", "analyst", "designer", "architect",
    "specialist", "coordinator", "assistant", "lead", "head", "chief",
    "officer", "administrator", "technician", "tester", "intern",
    "ab", "ltd", "llc", "inc", "plc", "limited", "solutions",
    "utvecklare", "ingenjör", "ingenjor", "konsult", "analytiker",
    "koordinator", "assistent", "tekniker", "praktikant", "chef",
    "certified",
}


def _org_supported(claim: Claim, src: str) -> bool:
    """An organisation run is supported when the full run — or any
    contiguous >=2-token window CONTAINING a non-generic token — appears
    in the source. The window rule handles title words gluing onto
    employer names across translation ("Juniorutvecklare Tietoevry
    Malmö" is supported by "Tietoevry Malmö" even though the title did
    not translate); the non-generic requirement stops the inverse — a
    fabricated employer riding through on a supported job title."""
    tokens = _normalise(claim.value).split()
    if _normalise(claim.value) in src:
        return True
    for width in range(len(tokens) - 1, 1, -1):
        for start in range(len(tokens) - width + 1):
            window_tokens = tokens[start:start + width]
            if all(t in _GENERIC_TITLE_WORDS for t in window_tokens):
                continue
            if " ".join(window_tokens) in src:
                return True
    return False


def split_tiers(findings: List[Claim]):
    """Layer C's tier split: high-confidence drives regeneration/block,
    advisory drives review-UI flags only. The CLAIM's own tier wins over
    its kind — 2-token markerless organisation runs are advisory (the
    phrase-glue FP class), marker-bearing and 3+ token runs are high."""
    high = [c for c in findings if c.tier == "high"]
    advisory = [c for c in findings if c.tier == "advisory"]
    return high, advisory


def claim_text(claim) -> str:
    """The claim as a person reads it. Only metrics pack 'value|number'; a
    judge claim is free text and may carry a bar of its own."""
    value = str(claim.value)
    return value.split("|")[0] if claim.kind == "metric" else value


# "Reference: 2026-114", "dnr 4.2-2026/77". The token needs a digit plus a
# letter or separator, so a bare year never counts, and neither does a span
# of years.
_REFERENCE_RE = re.compile(
    r"\b(?:ref(?:erence|erens)?(?:[ -]?(?:number|nummer|no|nr|code|kod|id))?"
    r"|diarienummer|dnr|job[ -]?id)\b[\s.:#]{0,3}"
    r"(?P<token>(?=[^\s,;)]*\d)\w+(?:[./-]\w+)*)", re.IGNORECASE)
_YEAR_SPAN_RE = re.compile(r"(?:19|20)\d{2}(?:[./-](?:19|20)\d{2})?")


def _references(text: str) -> list:
    """Every labelled reference number in the text, as regex matches."""
    return [m for m in _REFERENCE_RE.finditer(text or "")
            if not m.group("token").isdigit()
            and not _YEAR_SPAN_RE.fullmatch(m.group("token"))]


def drop_reference_years(findings: List[Claim], document: str,
                         posting: str) -> List[Claim]:
    """Drop year findings that are only part of the posting's own reference
    number ('reference 2026-114'), which the letter is told to quote.

    A year that also stands anywhere else in the document stays flagged, and
    so does every other kind of finding: the number excuses itself only.

    Args:
        findings: Layer A findings for the document.
        document: The text they came from.
        posting: The posting; only its labelled numbers count.

    Returns:
        The findings that remain.
    """
    known = {m.group("token").casefold() for m in _references(posting)}
    rest = document
    for m in reversed(_references(document)):
        if m.group("token").casefold() in known:
            rest = rest[:m.start("token")] + " " + rest[m.end("token"):]
    return [c for c in findings if c.kind != "year" or c.value in rest]


def findings_as_json(findings: List[Claim]) -> list:
    """Serialize findings for the ApplicationDraft column / API response."""
    return [{"kind": c.kind, "value": claim_text(c),
             "context": c.context, "tier": c.tier} for c in findings]

"""Local language screening. Inferred levels are search hints, never CV claims."""
from __future__ import annotations

import re

from .models import Job, Profile, normalized

LEVELS = ("A1", "A2", "B1", "B2", "C1", "C2", "native")
WORKING_MINIMUM = "B2"
_NAMES = {
    "German": ("german", "deutsch", "aleman"),
    "English": ("english", "englisch", "ingles"),
    "Spanish": ("spanish", "spanisch", "espanol", "castellano"),
    "French": ("french", "franzoesisch", "francais", "frances"),
    "Italian": ("italian", "italienisch", "italiano"),
    "Portuguese": ("portuguese", "portugiesisch", "portugues"),
    "Dutch": ("dutch", "niederlaendisch"),
    "Ukrainian": ("ukrainian", "ukrainisch"),
    "Russian": ("russian", "russisch", "ruso"),
    "Polish": ("polish", "polnisch"),
    "Mandarin": ("mandarin",),
    "Japanese": ("japanese", "japanisch"),
    "Arabic": ("arabic", "arabisch"),
}
_ALIASES = {alias: name for name, aliases in _NAMES.items() for alias in aliases}
_LANGUAGE = re.compile(r"\b(" + "|".join(_ALIASES) + r")(?:kenntnissen?|sprachig\w*)?\b")
_CEFR = re.compile(r"\b[abc][12]\b")
_NATIVE = re.compile(r"\b(?:native(?:[- ]speaker)?|mother tongue|muttersprache|muttersprachler\w*|nativ[oa])\b")
_DESCRIPTORS = {
    "A1": r"beginner|basic|elementary|anfaenger|grundkenntnisse",
    "A2": r"pre[- ]intermediate",
    "B1": r"intermediate|conversational",
    "B2": r"upper[- ]intermediate|professional working proficiency|proficient",
    "C1": r"advanced|fluent|fliessend|verhandlungssicher",
}
_LEVEL = re.compile(r"\b(?:" + "|".join(
    f"(?P<{level}>{terms})" for level, terms in _DESCRIPTORS.items()
) + r")\b")


def _level(text: str) -> str | None:
    if match := _CEFR.search(text):
        return match.group().upper()
    if _NATIVE.search(text):
        return "native"
    if match := _LEVEL.search(text):
        return match.lastgroup
    return None


def language_levels(profile: Profile) -> dict[str, str]:
    """Read both 'advanced English' and 'English (C1)' in verified language lists."""
    levels = {}
    for fact in profile.facts:
        if not fact.verified:
            continue
        for part in re.split(r"[,;|.\n]", normalized(fact.text)):
            names = list(_LANGUAGE.finditer(part))
            if not names:
                continue
            # A shared descriptor can cover a pair such as 'native Ukrainian and Russian'.
            prefix = _level(part[:names[0].start()])
            suffix = _level(part[names[-1].end():])
            for i, name in enumerate(names):
                if _NON_LANGUAGE.match(part[name.end():]):
                    continue
                if len(names) == 1:
                    level = _level(part)
                elif prefix:
                    left = names[i - 1].end() if i else 0
                    level = _level(part[left:name.start()]) or prefix
                else:
                    right = names[i + 1].start() if i + 1 < len(names) else len(part)
                    level = _level(part[name.end():right]) or suffix
                if level:
                    levels[_ALIASES[name[1]]] = level
    return levels


_OPTIONAL = re.compile(
    r"\b(?:optional\w*|preferred|preferably|ideally|idealerweise|helpful|desirable|beneficial|bonus|"
    r"advantage\w*|(?:a |an )?(?:plus|asset)|nice[- ]to[- ]have|good to have|"
    r"not (?:strictly )?(?:a )?(?:required|necessary|mandatory|essential|must|requirement|needed)|"
    r"not (?:a )?prerequisite|no need to speak|without (?:any )?(?:knowledge of )?|"
    r"no (?:knowledge of |need for )?(?:\w+ ){0,3}(?:required|needed|necessary)|"
    r"wuenschenswert\w*|von vorteil|vorteilhaft|hilfreich|kein\w* (?:muss|voraussetzung)|"
    r"kein\w* \w+kenntnisse|nicht (?:zwingend|erforderlich|notwendig|vorausgesetzt)|"
    r"deseable|valorable|no (?:es )?(?:necesario|obligatorio))\b"
)
_REQUIRED = re.compile(
    r"\b(?:require[ds]?|requirements?|mandatory|essential|must|needed|fluency|fluent\w*|"
    r"proficien\w*|command of|knowledge of|speak\w*|written|spoken|communicat\w*|"
    r"languages?(?=\s*:)|sprachen?(?=\s*:)|language skills|working language|company language|"
    r"business[- ]level|excellent|strong|good|"
    r"erforderlich|vorausgesetzt|voraussetzung\w*|notwendig|zwingend|verhandlungssicher\w*|fliessend\w*|"
    r"gute[smn]?|sichere[smn]?|schriftlich\w*|schreib\w*|"
    r"kommunizier\w*|sprichst|beherrsch\w*|wort und schrift|arbeitssprache|"
    r"obligatorio|imprescindible|dominio|fluido|requisito)\b"
)
_OPTIONAL_HEADER = re.compile(r"(?:bonus(?: points)?(?: for)?|nice[- ]to[- ]haves?|preferred qualifications|"
                              r"optional|wuenschenswert|von vorteil|das waere ein plus)")
_JOIN = re.compile(r"\s*(?:and/or|and|und|y|or|oder|o|/|&|\+)\s*")
_OR = re.compile(r"\s*(?:and/or|or|oder|o)\s*")
_NON_LANGUAGE = re.compile(r"\s+(?:university|universities|company|markets?|offices?|law|citizenship|residency|"
                           r"customers|clients|team|location|passport|work permit|scale|raum|region|courses?|"
                           r"classes|lessons|training)\b")


def _clauses(description: str):
    optional = False
    for line in normalized(description).splitlines():
        stripped = line.strip(" *#:-•\t")
        if not stripped:
            continue
        if _OPTIONAL_HEADER.fullmatch(stripped):
            optional = True
            continue
        if line.rstrip().endswith(":") or line.startswith(("#", "**")) or stripped in {
            "requirements", "qualifications", "your profile", "dein profil", "benefits", "must have",
        }:
            optional = False
        if optional or not _LANGUAGE.search(line):
            continue
        # Preserve joint requirements, separate independent qualifications in the same sentence.
        for clause in re.split(r"[;!?•|]|\.(?:\s|$)|,|\b(?:but|while|whereas|aber|jedoch|pero)\b", line):
            if _LANGUAGE.search(clause):
                yield clause.strip(" *#:-•\t")


def _groups(clause: str):
    """Split independently qualified languages, keeping 'German and English C1' together."""
    names = list(_LANGUAGE.finditer(clause))
    start = 0
    alternative = False
    for first, second in zip(names, names[1:]):
        middle = clause[first.end():second.start()]
        if _JOIN.fullmatch(middle.strip(" -")):
            continue
        sep = re.search(r"\b(and/or|and|or|und|oder|y|o)\b", middle)
        if sep:
            cut = first.end() + sep.start()
            yield alternative, clause[start:cut]
            start = first.end() + sep.end()
            alternative = bool(_OR.fullmatch(sep[0]))
    yield alternative, clause[start:]


def _requirements(clause: str):
    """Yield groups of alternatives. Each group needs one working language."""
    choices = []
    for alternative, part in _groups(clause):
        if _OPTIONAL.search(part):
            continue
        names = list(_LANGUAGE.finditer(part))
        # A plain language bullet or a title suffix like "Software Engineer – German"
        # may not say whether it is required. Leave ambiguous mentions to review.
        ranks = [LEVELS.index(m.group().upper()) for m in _CEFR.finditer(part)]
        native = _NATIVE.search(part)
        if not (alternative or ranks or native or _REQUIRED.search(part)
                or "kenntnisse" in part or "sprachig" in part):
            continue
        # A range like C1/C2 permits the lower level. A1–B1 never clear the working floor.
        minimum = LEVELS[max(LEVELS.index(WORKING_MINIMUM), min(ranks, default=0))]
        if native:
            minimum = "native"
        for i, name in enumerate(names):
            if _NON_LANGUAGE.match(part[name.end():]):
                continue
            if i:
                alternative = bool(_OR.fullmatch(part[names[i - 1].end():name.start()]))
            if choices and not alternative:
                yield choices
                choices = []
            choices.append((_ALIASES[name[1]], minimum))
    if choices:
        yield choices


def language_mismatch(job: Job, profile: Profile) -> str | None:
    levels = language_levels(profile)
    if not levels:
        return None
    for clause in _clauses(job.title + "\n" + job.description):
        for choices in _requirements(clause):
            # Leave undocumented skills to the existing qualification review.
            if all(name in levels and LEVELS.index(levels[name]) < LEVELS.index(required)
                   for name, required in choices):
                return " or ".join(f"{name} below matching minimum of {required} (profile {levels[name]})"
                                   for name, required in choices)
    return None

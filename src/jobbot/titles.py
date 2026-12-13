"""Role variants shared by discovery and local matching. Each role keeps one priority."""
from __future__ import annotations

import re
from functools import lru_cache

from .models import normalized

# Titles with different nouns for the same work. Keep these literal for text-only searches.
_FAMILIES = (
    ("Data Scientist", "Data Science", "Datenwissenschaft", "Datenwissenschaftler"),
    ("Data Analyst", "Data Analysis", "Data Analytics", "Datenanalyse", "Datenanalyst"),
    ("Technical Data Analyst", "Technical Data Analysis", "Technical Data Analytics"),
    ("High-Performance Computing", "HPC", "Hochleistungsrechnen"),
    ("Scientific Computing", "Scientific Computation", "Wissenschaftliches Rechnen"),
    ("Python Automation", "Python Automatization", "Python Automatisierung", "Automation with Python"),
    ("Operations Research Analyst", "Operations Research", "Operations Research Analytics"),
    ("Software Test Automation Engineer", "Software Test Automation", "Test Automation Engineer",
     "Testautomatisierung", "QA Automation Engineer"),
    ("CFD Engineer", "Computational Fluid Dynamics Engineer", "CFD Simulation", "Strömungssimulation"),
    ("Aerodynamics Engineer", "Aerodynamic Engineer", "Aerodynamik Ingenieur", "Aerodynamicist"),
    ("Motorsport Aerodynamics Intern", "Motorsport Aerodynamics Internship", "Motorsport Aerodynamik"),
    ("Graduate Thermal and Fluid Simulation Engineer", "Thermal and Fluid Simulation Engineer",
     "Thermofluid Simulation Engineer"),
    ("C# Backend Developer", "C# Backend Engineer", "Backend Developer C#", "Backend Engineer C#"),
    ("CAD Software Engineer", "CAD Software Developer"),
    ("Scientific Software Engineer", "Scientific Software Developer", "Scientific Software Development"),
    ("Numerical Methods Software Engineer", "Numerical Methods Software Developer",
     "Numerical Software Engineer"),
    ("Scientific Computing Research Assistant", "Research Assistant Scientific Computing"),
)
_AI = ("AI Engineer", "AI Engineering", "AI Developer", "AI Development", "KI Entwickler",
       "KI Entwicklung", "Artificial Intelligence Engineer", "Machine Learning Engineer",
       "ML Engineer", "GenAI Engineer", "LLM Engineer", "Deep Learning Engineer", "MLOps Engineer",
       "AI Software Engineer", "AI Platform Engineer", "Generative AI Engineer", "KI Ingenieur",
       "Machine Learning Intern", "Working Student AI", "Werkstudent KI")
_SOFTWARE = ("Software Engineer", "Software Engineering", "Software Developer", "Software Development",
             "Softwareentwickler", "Softwareentwicklung", "Softwareingenieur", "SWE")
_SEP = r"[\s_./&:–—-]+"
_ENGINEER = r"(?:engineer(?:s|ing)?|ingenieur(?:e|in|innen)?)"
_DEVELOPER = r"(?:developers?|development|entwickler(?:in|innen)?|entwicklung)"
_ENDING = re.compile(r"\b(engineers?|engineering|developers?|development)$", re.I)


def _key(title: str) -> str:
    return re.sub(_SEP, " ", normalized(title)).strip()


def _counterpart(title: str) -> str:
    match = _ENDING.search(title)
    if not match:
        return title
    word = match[0].lower()
    other = {"engineer": "Engineering", "engineering": "Engineer",
             "developer": "Development", "development": "Developer"}[word.rstrip("s")]
    return title[:match.start()] + other


_LOOKUP = {_key(title): family for family in _FAMILIES
           for item in family for title in (item, _counterpart(item))}
_LOOKUP.update(dict.fromkeys(("ai engineer", "ai engineering", "artificial intelligence engineer",
                              "artificial intelligence engineering", "ki engineer", "ki engineering"), _AI))
_LOOKUP.update(dict.fromkeys(("software engineer", "software engineering"), _SOFTWARE))


@lru_cache(maxsize=512)
def role_terms(role: str) -> tuple[str, ...]:
    """Examples for Telegram and plain-text job boards, with the original title first."""
    family = _LOOKUP.get(_key(role), ())
    terms = {}
    for item in (role, *family):
        for phrase in (item, _counterpart(item)):
            terms.setdefault(_key(phrase), phrase)
    return tuple(terms.values())


def _phrase(phrase: str) -> str:
    """Escape user input before adding the limited, known suffix and separator variants."""
    parts = re.split(_SEP, phrase.strip())
    ending = parts[-1].lower()
    parts = [re.escape(part) for part in parts]
    if _ENDING.fullmatch(ending):
        parts[-1] = _ENGINEER if ending.startswith("engineer") else _DEVELOPER
    return _SEP.join(parts)


_AI_TOPIC = (r"(?:a\.?i\.?|ki|gen[\s-]?ai|generative[\s-]+(?:ai|ki)|artificial[\s-]+intelligence|"
             r"k(?:ü|ue)nstliche[\s-]+intelligenz|ml|(?:machine|deep)[\s-]+learning|"
             r"maschinelles[\s-]+lernen|llms?|large[\s-]+language[\s-]+models?|ml[\s-]?ops|"
             r"computer[\s-]+vision|nlp)")
_TECH = rf"(?:{_ENGINEER}|{_DEVELOPER})"
_AI_MODIFIER = (r"(?:software|systems?|platform|research|applications?|solutions?|automation|"
                r"agents?|infrastructure|models?|backend|tools?|product|data)")
_STUDENT = (r"(?:intern(?:ship)?|working[\s-]*student|werkstudent(?:in)?|"
            r"praktikant(?:in)?|(?:pflicht)?praktikum)")
_AI_PATTERN = (
    rf"(?:{_AI_TOPIC}{_SEP}(?:{_AI_MODIFIER}{_SEP})?{_TECH}"
    rf"|{_TECH}{_SEP}\(?(?:(?:for|in|für|fuer){_SEP})?{_AI_TOPIC}"
    rf"|{_AI_TOPIC}{_SEP}{_STUDENT}"
    rf"|ki(?:entwicklung|entwickler(?:in|innen)?|ingenieur(?:in|innen)?))"
)
# TheirStack rejects an end anchor inside an alternation (E-013). Send this
# as its own pattern so "Working Student AI Marketing" still doesn't qualify.
_STUDENT_AI = rf"\b{_STUDENT}{_SEP}(?:(?:in|im bereich){_SEP})?{_AI_TOPIC}$"
_SOFTWARE_PATTERN = rf"(?:software[\s_./–—-]*{_TECH}|sw{_SEP}{_TECH}|swe)"


@lru_cache(maxsize=512)
def role_patterns(role: str) -> tuple[str, ...]:
    """Return separate alternatives for indexed search, combined locally for ranking."""
    family = _LOOKUP.get(_key(role))
    if family is _AI:
        return rf"\b{_AI_PATTERN}\b", _STUDENT_AI
    if family is _SOFTWARE:
        return (rf"\b{_SOFTWARE_PATTERN}\b",)
    terms = role_terms(role)
    patterns = list(dict.fromkeys(_phrase(term) for term in terms))
    if len(patterns) == 1:
        return (patterns[0],)
    return ("(?:" + "|".join(patterns) + ")",)


@lru_cache(maxsize=512)
def _local_pattern(role: str) -> re.Pattern:
    alternatives = normalized("|".join(role_patterns(role)))
    return re.compile(r"(?<!\w)(?:" + alternatives + r")(?!\w)")


def role_rank(title: str, roles: list[str]) -> int | None:
    text = normalized(title).replace("_", " ").strip()
    return next((i for i, role in enumerate(roles) if role.strip() and _local_pattern(role).search(text)), None)


# These titles justify reading the duties, never a match on their own.
RELATED_TITLES = (r"\b(digital transformation|digitalisierung|technical innovation|engineering automation|"
                  r"process automation|automation|automatisierung|simulation development|simulation|"
                  r"simulationsentwicklung|datenanalysen|business intelligence|data insights|"
                  r"data engineering|software tools|scientific programming)\b")


def related_title(title: str) -> bool:
    return bool(re.search(RELATED_TITLES, title.replace("-", " "), re.I))


# Require a task and a technical object in the same sentence. Pick the user's own
# priority for the role family, without allowing an unrelated skill to count.
_DUTIES = (
    ("AI Engineer", r"machine learning|neural networks?|llms?|language models?|ai agents?|ki.modelle?|deep learning"),
    ("Data Analyst", r"data analysis|data analytics|dashboards?|data pipelines?|datasets?|datenanalysen?|datenanalyse"),
    ("Data Scientist", r"predictive models?|statistical models?|machine learning models?|data science"),
    ("CFD Engineer", r"cfd|computational fluid dynamics|stroemungssimulation"),
    ("Scientific Computing", r"numerical methods?|simulations?|numerical models?|numerische verfahren"),
    ("Software Engineer", r"software|scripts?|apis?|applications?|backend|automation tools?|softwaretools?|skripte?"),
    ("Python Automation", r"automation|automate|automatisierung|automatisieren"),
)
_ACTION = re.compile(r"\b(build|develop|write|implement|design|automate|maintain|analy[sz]e|train|optimize|"
                     r"simulate|create|test|evaluate|program|model|entwirf|entwickel|entwickl|implementier|"
                     r"erstell|analysier|automatisier|programmier|optimier)\w*\b")
_TOOLS = ("Python", "C++", "C#", "SQL", "MATLAB", "PyTorch", "Pandas", "OpenMP", "CFD", "Java", "Power BI")


def duty_match(title, description, roles, excluded_roles, facts):
    if not related_title(title) or re.search(
            r"\b(sales|marketing|recruiting|recruiter|hr|procurement|vertrieb|senior|director|manager)\b", title, re.I):
        return None
    evidence = normalized(" ".join(" ".join([f.text, *f.tags]) for f in facts if f.verified))
    text = normalized(description)
    skills = []
    for skill in _TOOLS:
        term = r"(?<!\w)" + re.escape(normalized(skill)) + r"(?!\w)"
        if re.search(term, evidence) and re.search(term, text):
            skills.append(skill)
    if not skills:
        return None
    sentences = [s for s in re.split(r"[.!?;\n]", text) if _ACTION.search(s)]
    candidates = []
    for role, objects in _DUTIES:
        if not any(re.search(r"\b(?:" + objects + r")\b", s) for s in sentences):
            continue
        if role_rank(role, excluded_roles) is not None:
            return None
        rank = role_rank(role, roles)
        if rank is not None:
            candidates.append((rank, role, skills))
    return min(candidates, default=None)

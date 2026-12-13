"""Reuse applicant-supplied experience without turning model output into a CV fact."""
from __future__ import annotations

import re

from .models import Profile, normalized

# Match only open-ended technical experience prompts. Preserve concrete constraints
# (e.g. "in production", tool names, "professional") as part of the subject.
_SKILL = (r"(?:familiarity|knowledge|experience|background|understanding|"
          r"practical experience(?: or (?:solid|in-depth) knowledge)?)")
_OPEN = re.compile(
    rf"(?:(?:what|which) (?:level of )?{_SKILL}"
    r" (?:do you have|have you had) (?:with|of|in|using)|"
    r"how familiar are you with|"
    r"(?:please )?(?:describe|explain|outline|tell us about) your (?:level of )?"
    rf"{_SKILL} (?:with|of|in|using)|"
    rf"what is your (?:level of )?{_SKILL} (?:with|of|in)|"
    r"welche (?:praktischen )?erfahrungen haben sie mit|wie vertraut sind sie mit) "
)
_PRIVATE = re.compile(
    r"\b(?:visa|sponsor\w*|citizenship|nationality|salary|pay|compensation|availability|"
    r"relocation|relocate|authorization|authorisation|permit|consent|disability|gender|"
    r"address|contact|email|phone|previous application|hours?|months?|years?|certifications?|"
    r"gehalt|visum|arbeitserlaubnis|stunden|monate|jahre|verfuegbarkeit)\b"
)
_NEGATIVE = re.compile(r"\b(?:no|never|not|none|cannot|lack|n't|nicht|nie|kein\w*)\b|n['’]t\b")


def subject(question: str) -> str:
    text = " ".join(normalized(question).split()).rstrip(" *")
    text = re.sub(r"\((?:required|pflichtfeld)\)$", "", text).rstrip("?. *")
    if _PRIVATE.search(text) or "?" in text:
        return ""
    match = _OPEN.match(text)
    if not match:
        return ""
    topic = text[match.end():]
    topic = re.sub(r"\blarge language models?\b(?:\s*\(llms?\))?|\bllms?\b", "llm", topic)
    topic = re.sub(r"\b(?:prompt design|designing prompts|writing prompts)\b", "prompt engineering", topic)
    topic = re.sub(r"\bprompt engineering (?:for|with) llm\b|\bllm prompt engineering\b",
                   "prompt engineering", topic)
    return topic.strip()


def saved_experience(question: str, profile: Profile) -> str:
    """Only reuse clear matches. Form-specific fields and writing feedback stay separate."""
    topic = subject(question)
    if not topic:
        return ""
    candidates = set()
    for key, value in profile.answers.items():
        if not key.startswith("Question: ") or not value.strip():
            continue
        if subject(key.removeprefix("Question: ")) == topic:
            candidates.add(value.strip())
    if len(candidates) != 1:
        return ""
    answer = candidates.pop()
    # A one-word confirmation is not an explanation of experience.
    return answer if len(answer.split()) >= 4 and not _NEGATIVE.search(normalized(answer)) else ""

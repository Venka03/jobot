from unittest.mock import AsyncMock

import pytest

from jobbot.config import SearchConfig
from jobbot.engine import Engine
from jobbot.languages import language_levels
from jobbot.matching import match_job
from jobbot.models import Fact


@pytest.fixture
def multilingual(profile):
    profile.facts.append(Fact(
        id="languages", verified=True,
        text="Native Ukrainian and Russian, advanced English, upper-intermediate Spanish, and beginner German.",
    ))
    return profile


def match(job, profile, text):
    return match_job(job.model_copy(update={"description": text}), profile,
                     SearchConfig(roles=["Software Engineer"]))


def test_verified_levels(multilingual):
    multilingual.facts.append(Fact(id="draft", text="German C1", verified=False))
    assert language_levels(multilingual) == {
        "Ukrainian": "native", "Russian": "native", "English": "C1", "Spanish": "B2", "German": "A1",
    }
    multilingual.facts.append(Fact(id="update", text="German (B1) and Spanish (C1)", verified=True))
    assert language_levels(multilingual)["German"] == "B1"
    assert language_levels(multilingual)["Spanish"] == "C1"


@pytest.mark.parametrize("text", [
    "German is required.",
    "German language skills are mandatory.",
    "You need to speak German.",
    "Fluency in German and English.",
    "Excellent oral and written communication skills in both German and English (C1/C2).",
    "Du kommunizierst sehr gut auf Deutsch und kannst englische technische Dokumentation sicher lesen.",
    "Du verfügst über verhandlungssichere Deutsch- und gute Englischkenntnisse.",
    "Sehr gute Deutsch- und Englischkenntnisse in Wort und Schrift.",
    "Deutsch ist Voraussetzung.",
    "Sehr gutes Deutsch.",
    "You must speak German. English would be a plus.",
    "English is optional and German is required.",
    "German B1 is enough.",
    "German at A1 required.",
    "German C1 or Spanish C1.",
    "Spanish at C1 level.",
    "Español nativo obligatorio.",
    "German is our working language.",
    "Mandatory languages: English and German",
    "Language: German",
    "German and English required, French is optional.",
    "Nice to have:\n- German\nRequirements:\n- German required",
])
def test_language_exclusions(job, multilingual, text):
    result = match(job, multilingual, text)
    assert not result.eligible and result.score == 0
    assert "German" in result.reasons[0] or "Spanish" in result.reasons[0]


@pytest.mark.parametrize("text", [
    "Communicate clearly in English. German is a plus, not a requirement.",
    "German preferred. German would be beneficial.",
    "English mandatory, German optional.",
    "Fluent English and ideally German.",
    "Fluent English and German is a plus.",
    "English required and German helpful.",
    "Strong German skills are desirable.",
    "German is not required.",
    "No German knowledge required.",
    "Deutschkenntnisse von Vorteil.",
    "Deutschkenntnisse sind wünschenswert.",
    "Keine Deutschkenntnisse erforderlich.",
    "Deutschkenntnisse sind kein Muss.",
    "German B2 preferred.",
    "Must be enrolled at a German university.",
    "We have a German office. You must be based in Germany.",
    "You will be part of a German team.",
    "Wir entwickeln innovative Software in München.",
    "Bonus points for:\n- Git\n- German skills",
    "Fluent German or English required.",
    "Deutsch oder Englisch auf C1-Niveau.",
    "German C1 or English B2.",
    "German C1 or English.",
    "Spanish required.",
    "Fluent Spanish.",
    "Se requiere español B2.",
    "English C1 and Spanish B2 are required.",
    "Native Ukrainian speakers.",
])
def test_language_matches(job, multilingual, text):
    assert match(job, multilingual, text).eligible


@pytest.mark.parametrize("level,allowed", [("A1", False), ("A2", False), ("B1", False),
                                           ("B2", True), ("C1", True), ("C2", True)])
def test_working_floor_for_any_profile(profile, job, level, allowed):
    profile.facts.append(Fact(id="level", text=f"German: {level}", verified=True))
    job.title = "German-speaking Software Engineer"
    assert match(job, profile, "Internship").eligible is allowed


async def test_filter_before_ai_and_recheck_packet(workspace, store, job, monkeypatch, multilingual):
    monkeypatch.setenv("JOBBOT_LIVE", "1")
    workspace.config.applications.mode = "review"
    engine = Engine(workspace, store)
    job.description = "German required."
    job_id = store.add(job)
    await engine.prepare(job_id)
    assert store.get(job_id)["status"] == "prepared"
    workspace.path(workspace.config.paths.profile).write_text(multilingual.model_dump_json(), encoding="utf-8")
    submit = AsyncMock()
    plan = AsyncMock()
    monkeypatch.setattr("jobbot.engine.submit", submit)
    monkeypatch.setattr("jobbot.engine.Planner.plan", plan)
    assert "German" in await engine.apply(job_id)
    assert store.get(job_id)["status"] == "filtered"
    await engine.prepare(job_id)
    row = store.get(job_id)
    assert row["status"] == "filtered" and "A1" in row["reason"]
    plan.assert_not_awaited()
    submit.assert_not_awaited()

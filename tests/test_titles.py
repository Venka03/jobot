import re
from unittest.mock import AsyncMock

import pytest

from jobbot.config import SearchConfig, SourceConfig
from jobbot.engine import Engine
from jobbot.linkedin import search_filters
from jobbot.matching import match_job
from jobbot.sources import extra_city_searches
from jobbot.telegram import Bot
from jobbot.titles import role_rank, role_terms


def indexed(prefs, title):
    filters = search_filters(prefs)[0]
    return (any(re.search(pat, title, re.I) for pat in filters["job_title_pattern_or"])
            and all(re.search(pat, title, re.I) for pat in filters.get("job_title_pattern_and", [])))


@pytest.mark.parametrize("role,title", [
    ("AI Engineer", "Praktikant (m/w/d) Multi-Agent Orchestration & AI Engineering"),
    ("AI Engineer", "Werkstudent*in Agentic AI Engineering & Workflow-Automatisierung (m/w/d/x)"),
    ("AI Engineering", "AI Engineer Intern"),
    ("AI Engineer", "Working-Student – Artificial Intelligence Engineering"),
    ("AI Engineer", "Werkstudent Machine Learning Engineer"),
    ("AI Engineer", "Praktikantin KI-Entwicklung"),
    ("AI Engineer", "Pflichtpraktikum Künstliche Intelligenz / Entwicklung"),
    ("AI Engineer", "Praktikum GenAI-Engineering"),
    ("AI Engineer", "Intern AI/ML Engineer"),
    ("AI Engineer", "Intern Engineering – Generative AI"),
    ("AI Engineer", "Werkstudentin AI Platform Engineering"),
    ("AI Engineer", "Werkstudent AI Software Developer"),
    ("AI Engineer", "Werkstudent MLOps Engineer"),
    ("AI Engineer", "Working Student in Machine Learning"),
    ("AI Engineer", "Praktikum im Bereich Künstliche Intelligenz"),
    ("AI Engineer", "LLM Intern"),
    ("Software engineer", "Werkstudent Software Engineering"),
    ("Software Engineering", "Software Engineer Internship"),
    ("Software Engineer", "Werkstudententätigkeit Softwareentwicklung"),
    ("Software Engineer", "Studentische Hilfskraft Software-Entwicklerin"),
    ("Software Engineer", "Working Student SW Development"),
    ("Data Scientist", "Data-Science Intern"),
    ("Data Analyst", "Internship Data Analytics"),
    ("Scientific Software Engineer", "Working Student Scientific Software Development"),
    ("High-Performance Computing", "Praktikum HPC"),
    ("Scientific Computing", "Intern Scientific-Computing"),
    ("CFD Engineer", "Intern Computational Fluid Dynamics Engineering"),
    ("CFD Engineer", "Working Student Marine CFD Simulation (m/f/d)"),
    ("C++ Software Engineer", "C++ Software Engineering Intern"),
    ("C# Backend Developer", "Intern Backend Developer C#"),
    ("Aerodynamics Engineer", "Aerodynamics Engineering Intern"),
    ("CAD Software Engineer", "Werkstudent CAD-Software-Engineering"),
    ("Robotics Engineer", "Robotics Engineering Intern"),
    ("Robotics Engineering", "Working Student Robotics Engineer"),
])
def test_local_and_indexed_variants(role, title, profile, job):
    prefs = SearchConfig(roles=[role], employment_types=["working student", "internship"])
    assert indexed(prefs, title)
    job.title = title
    assert match_job(job, profile, prefs).eligible


@pytest.mark.parametrize("role,title", [
    ("AI Engineer", "AI Sales Intern"),
    ("AI Engineer", "Dubai Engineer Intern"),
    ("AI Engineer", "HTML Engineer Intern"),
    ("Software Engineer", "Engineering Intern"),
    ("AI Engineer", "Retail Assistant Intern"),
    ("C++", "C# Engineer Intern"),
    ("AI Engineer", "AI EngineeringManager"),
    ("AI Engineer", "AI Software Sales"),
    ("AI Engineer", "Working Student AI Marketing"),
    ("Java", "JavaScript Developer"),
    ("CFD Engineer", "Civil Engineering Intern"),
    ("Python.*", "Python Engineer"),
])
def test_boundaries_and_literal_keywords(role, title):
    assert role_rank(title, [role]) is None


def test_priority_exclusions_and_other_gates(job, profile):
    prefs = SearchConfig(roles=["Data Scientist", "AI Engineer", "Software Engineer", "Software Engineering"],
                         prioritize_roles=True, employment_types=["internship"])
    job.title = "AI Software Engineering Intern"
    result = match_job(job, profile, prefs)
    assert result.eligible and "role priority 2, location priority 1" in result.reasons
    job.title = "Software Engineering Intern"
    result = match_job(job, profile, prefs)
    assert result.eligible and "role priority 3, location priority 1" in result.reasons
    prefs.excluded_roles = ["Software Engineer"]
    assert "excluded role" in match_job(job, profile, prefs).reasons
    job.title = "AI Engineering Manager"
    assert not match_job(job, profile, prefs).eligible
    job.title = "AI Engineering Intern"
    job.location = "Paris"
    assert not match_job(job, profile, prefs).eligible


def test_rotation_keeps_originals_and_skips_disabled_city():
    source = SourceConfig(name="jobs.ch Munich AI Engineer", enabled=True, kind="jsonld",
                          url="https://www.jobs.ch/en/vacancies/?location=Munich&term=AI+Engineer")
    assert not extra_city_searches([source.model_copy(update={"enabled": False})], ["AI Engineer"], 0)
    seen = set()
    for i in range(len(role_terms("AI Engineer"))):
        extra = extra_city_searches([source], ["AI Engineer"], i)
        assert len(extra) == 3 and all(s.url != source.url for s in extra)
        seen.update(s.name for s in extra)
    assert seen == {"jobs.ch Munich " + t for t in role_terms("AI Engineer")[1:]}


async def test_existing_filtered_job_rechecked_without_setup_or_live_submission(workspace, job, store):
    workspace.config.search.roles = ["AI Engineer"]
    workspace.config.search.prioritize_roles = True
    workspace.config.bot.max_jobs_per_scan = 1
    job.title = "Werkstudent AI Engineering"
    job_id = store.add(job)
    store.transition(job_id, "filtered", "title does not match configured roles")
    store.add(job.model_copy(update={"url": job.url + "/other", "title": "Sales Manager"}))
    engine = Engine(workspace, store)
    await engine.scan()
    assert store.get(job_id)["status"] == "dry_run"
    bot = Bot(AsyncMock(chat_id=123), engine, store)
    await bot.handle({"message": {"chat": {"id": 123, "type": "private"}, "text": "/roles"}})
    assert "AI Engineering" in bot.telegram.send.call_args.args[0]

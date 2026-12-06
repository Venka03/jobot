
import pytest

from jobbot.config import Workspace
from jobbot.models import Job, Profile
from jobbot.store import Store


@pytest.fixture
def profile():
    return Profile.model_validate({
        "is_placeholder": False, "full_name": "Test Applicant", "email": "applicant@example.invalid",
        "phone": "+41000000000", "facts": [
            {"id": "python", "category": "Experience", "text": "Built a Python tool in a university project.",
             "verified": True, "tags": ["Python", "SQL"]},
            {"id": "education", "category": "Education", "text": "Completed a test degree in 2024.",
             "verified": True, "tags": []},
            {"id": "unverified", "category": "Experience", "text": "Unverified management claim.",
             "verified": False, "tags": ["management"]},
        ],
    })


@pytest.fixture
def job():
    return Job(source="test", title="Software Engineer", company="Example Employer", location="Zürich",
               url="https://careers.example.com/jobs/42", description="Python and SQL development.")


@pytest.fixture
def workspace(tmp_path, profile):
    (tmp_path / "cv").mkdir()
    (tmp_path / "cv/base.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n%%JOBBOT_NAME%%\n%%JOBBOT_CONTENT%%\n\\end{document}",
        encoding="utf-8",
    )
    (tmp_path / "profile.json").write_text(profile.model_dump_json(), encoding="utf-8")
    (tmp_path / "documents.json").write_text('{"documents": []}', encoding="utf-8")
    (tmp_path / "config.toml").write_text('''[paths]
profile = "profile.json"
documents = "documents.json"
cv_template = "cv/base.tex"
database = "data/test.sqlite3"
output = "output"
[search]
roles = ["Software Engineer"]
[applications]
mode = "dry_run"
pdf_engine = "reportlab"
[[routes]]
name = "test-email"
enabled = true
host = "careers.example.com"
kind = "email"
recipient = "recruiting@example.invalid"
''', encoding="utf-8")
    return Workspace(tmp_path / "config.toml")


@pytest.fixture
def store(workspace):
    db = Store(workspace.path(workspace.config.paths.database))
    yield db
    db.close()


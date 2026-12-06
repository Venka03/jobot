from pathlib import Path

import pytest

from jobbot.cli import process_lock
from jobbot.documents import MissingInformation, latex_escape, prepare_packet
from jobbot.models import DocumentManifest, canonical_url, utcnow
from jobbot.tailoring import local_plan


def test_url_normalization_keeps_job_identity():
    assert canonical_url("https://example.com/jobs/?utm_source=x&gh_jid=42#apply") == \
        "https://example.com/jobs?gh_jid=42"


def test_duplicate_offer_and_apply_urls_share_one_application(store, job):
    first = job.model_copy(update={"apply_url": "https://apply.example.com/jobs/42"})
    first_id = store.add(first)
    second_id = store.add(job.model_copy(update={"url": "https://apply.example.com/jobs/42?utm_source=feed"}))
    assert first_id == second_id and len(store.list()) == 1


def test_daily_limit_claim_and_crash_recovery(store, job):
    first_id = store.add(job)
    second_id = store.add(job.model_copy(update={"url": "https://example.com/second"}))
    for job_id in [first_id, second_id]:
        store.transition(job_id, "prepared")
    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    assert store.claim(first_id, 1, start)
    assert not store.claim(first_id, 1, start)
    assert not store.claim(second_id, 1, start)
    store.recover()
    assert store.get(first_id)["status"] == "delivery_uncertain"
    assert not store.claim(second_id, 1, start)


def test_unchanged_state_does_not_duplicate_notifications(store, job):
    job_id = store.add(job)
    store.transition(job_id, "needs_input", "Missing name")
    store.transition(job_id, "needs_input", "Missing name")
    assert store.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1


def test_cv_and_letter_contain_only_verified_facts(workspace, job, profile):
    plan = local_plan(job, profile, workspace.manifest())
    packet = prepare_packet(workspace, job.id, job, profile, workspace.manifest(), plan)
    packet.verify()
    source = (Path(packet.directory) / "latex/jobbot_cv.tex").read_text(encoding="utf-8")
    assert "unverified" not in plan.fact_ids
    assert "Unverified management claim" not in source
    assert "Built a Python tool" in source and "Completed a test degree" in source
    assert all(Path(artifact.path).read_bytes().startswith(b"%PDF") for artifact in packet.attachments)
    assert {a.kind for a in packet.attachments} == {"cv", "motivation_letter"}


def test_attachment_hash_prevents_silent_replacement(workspace, job, profile):
    packet = prepare_packet(workspace, job.id, job, profile, workspace.manifest(),
                            local_plan(job, profile, workspace.manifest()))
    Path(packet.attachments[0].path).write_bytes(b"replaced")
    with pytest.raises(ValueError, match="changed"):
        packet.verify()


def test_required_missing_and_disabled_docs_block(workspace, job, profile):
    plan = local_plan(job, profile, workspace.manifest())
    plan.required_document_kinds = ["degree_certificate"]
    with pytest.raises(MissingInformation, match="degree_certificate"):
        prepare_packet(workspace, job.id, job, profile, workspace.manifest(), plan)


def test_only_registered_selected_files_are_copied(workspace, job, profile):
    (workspace.root / "degree.pdf").write_bytes(b"%PDF example")
    (workspace.root / "private.pdf").write_bytes(b"private")
    manifest = DocumentManifest.model_validate({"documents": [{
        "kind": "degree_certificate", "path": "degree.pdf", "enabled": True, "always_attach": True,
    }]})
    packet = prepare_packet(workspace, job.id, job, profile, manifest, local_plan(job, profile, manifest))
    assert {a.kind for a in packet.attachments} == {"cv", "motivation_letter", "degree_certificate"}
    assert not (Path(packet.directory) / "private.pdf").exists()


def test_path_escape_and_latex_escape(workspace):
    with pytest.raises(ValueError, match="inside workspace"):
        workspace.path("../secret.pdf")
    assert latex_escape(r"a & b_1 \input{secret}") == r"a \& b\_1 \textbackslash{}input\{secret\}"


def test_workspace_process_lock_is_exclusive(tmp_path):
    path = tmp_path / "instance.lock"
    with process_lock(path):
        with pytest.raises(ValueError, match="Another JobBot"):
            with process_lock(path):
                pass


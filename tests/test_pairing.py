import runpy
from pathlib import Path

import pytest


pairing_chat = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/check_telegram.py"))["pairing_chat"]


def message(chat_id, text, kind="private", sender_id=None):
    return {"message": {"chat": {"id": chat_id, "type": kind},
                        "from": {"id": sender_id or chat_id, "is_bot": False}, "text": text}}


def test_pairing_binds_only_matching_private_chat():
    updates = [message(11, "Привет"), message(22, "/start incorrect"), message(33, "/start test-code")]
    assert pairing_chat(updates, "test-code") == 33


def test_pairing_ignores_groups_and_other_sender():
    updates = [message(11, "/start test-code", "group"), message(22, "/start test-code", sender_id=33)]
    assert pairing_chat(updates, "test-code") is None


def test_pairing_rejects_ambiguous_owner():
    with pytest.raises(ValueError, match="more than one"):
        pairing_chat([message(11, "/start test-code"), message(22, "/start test-code")], "test-code")

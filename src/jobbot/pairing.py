"""Pair a private Telegram chat using a code displayed on the local computer."""

import secrets


def pairing_chat(updates, code):
    matches = set()
    for update in updates:
        message = update.get("message", {})
        chat = message.get("chat", {})
        sender = message.get("from", {})
        if (chat.get("type") == "private" and chat.get("id", 0) > 0
                and sender.get("id") == chat["id"] and not sender.get("is_bot", False)
                and secrets.compare_digest(message.get("text", "").strip().encode("utf-8"),
                                           ("/start " + code).encode("utf-8"))):
            matches.add(chat["id"])
    if len(matches) > 1:
        raise ValueError("Pairing code appeared in more than one private chat")
    return next(iter(matches), None)



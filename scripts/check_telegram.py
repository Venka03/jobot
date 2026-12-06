"""Check Telegram setup without displaying tokens or token-bearing error URLs."""

import argparse
import json
import os
import secrets
from pathlib import Path

import httpx
from dotenv import load_dotenv, set_key

from jobbot.network import tls_context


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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pair-code", help="Bind only the private chat that sent /start CODE")
    args = parser.parse_args()
    env_path = Path(__file__).resolve().parents[1] / ".env"
    load_dotenv(env_path, override=False)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        print(json.dumps({"ok": False, "error": "TELEGRAM_BOT_TOKEN is missing"}))
        return
    try:
        with httpx.Client(timeout=20, verify=tls_context()) as client:
            def call(method):
                response = client.get(f"https://api.telegram.org/bot{token}/{method}")
                result = response.json()
                if not result.get("ok"):
                    raise ValueError(f"Telegram returned HTTP {response.status_code}")
                return result["result"]

            identity = call("getMe")
            webhook = call("getWebhookInfo")
            chats = {}
            paired = False
            if not webhook.get("url"):
                updates = call("getUpdates")
                for update in updates:
                    chat = update.get("message", {}).get("chat", {})
                    if chat.get("type") == "private":
                        chats[chat["id"]] = {key: chat.get(key) for key in ("id", "first_name", "username")}
                if args.pair_code:
                    if len(args.pair_code) < 16:
                        raise ValueError("Pairing codes must contain at least 16 characters")
                    chat_id = pairing_chat(updates, args.pair_code)
                    existing = os.environ.get("TELEGRAM_CHAT_ID", "")
                    if chat_id and existing and existing != str(chat_id):
                        raise ValueError("A different owner chat is already configured")
                    if chat_id:
                        set_key(env_path, "TELEGRAM_CHAT_ID", str(chat_id), quote_mode="never")
                        os.environ["TELEGRAM_CHAT_ID"] = str(chat_id)
                        paired = True
            print(json.dumps({"ok": True, "bot_username": identity.get("username"),
                              "webhook_enabled": bool(webhook.get("url")),
                              "chat_id_configured": bool(os.environ.get("TELEGRAM_CHAT_ID")),
                              "paired": paired,
                              "private_chats": list(chats.values())}, ensure_ascii=True))
    except Exception as exc:
        causes = []
        cause = exc
        while cause is not None and len(causes) < 6:
            causes.append(type(cause).__name__)
            cause = cause.__cause__
        print(json.dumps({"ok": False, "error_types": causes}))


if __name__ == "__main__":
    main()

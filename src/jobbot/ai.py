"""Structured text generation using the machine owner's selected sign-in."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx
from pydantic import BaseModel

from .config import AIConfig


class ProviderError(ValueError):
    pass


def find_codex() -> str | None:
    binary = shutil.which("codex.exe") or shutil.which("codex")
    if binary and Path(binary).suffix.lower() not in {".cmd", ".bat"}:
        return binary
    if sys.platform == "darwin":
        bundled = Path("ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")
        for applications in (Path("/Applications"), Path.home() / "Applications"):
            candidate = applications / bundled
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return None


def codex_json(instructions: str, payload: str, schema: dict, timeout: int) -> str:
    binary = find_codex()
    if not binary:
        raise ProviderError("JobBot could not find the Codex CLI. Install the native CLI or add its "
                            "directory to PATH, then restart JobBot and send chatgpt again.")
    with tempfile.TemporaryDirectory(prefix="jobbot-ai-") as directory:
        root = Path(directory)
        (root / "schema.json").write_text(json.dumps(schema), encoding="utf-8")
        args = [binary, "-a", "never", "exec", "--ephemeral", "--ignore-user-config", "--sandbox", "read-only",
                "--skip-git-repo-check", "--disable", "shell_tool", "--disable", "apps", "--disable", "plugins",
                "-c", 'forced_login_method="chatgpt"', "-c", 'web_search="disabled"',
                "--output-schema", "schema.json", "--output-last-message", "result.json", "-"]
        allowed = {"PATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT", "WINDIR",
                   "TEMP", "TMP", "TMPDIR", "CODEX_HOME", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
                   "SSL_CERT_FILE", "USER", "USERNAME", "LANG"}
        env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
        try:
            result = subprocess.run(args, cwd=root, env=env, input=(instructions + "\n\nInput JSON:\n" + payload)
                                    .encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ProviderError("Codex could not finish. Check local sign-in and the AI timeout, then retry.") from exc
        output = root / "result.json"
        if result.returncode or not output.is_file():
            raise ProviderError("Codex failed. Check codex login status, ChatGPT usage limits and CLI version.")
        return output.read_text(encoding="utf-8")


async def generate(config: AIConfig, client: httpx.AsyncClient, instructions: str, payload: dict,
                   model: type[BaseModel]):
    data = json.dumps(payload, ensure_ascii=False)
    schema = model.model_json_schema()
    if config.provider == "chatgpt":
        text = await asyncio.to_thread(codex_json, instructions, data, schema, config.timeout_seconds)
    else:
        key = os.environ.get("OPENAI_API_KEY")
        if not key:
            raise ProviderError("Set OPENAI_API_KEY in the local .env and restart JobBot.")
        response = await client.post("https://api.openai.com/v1/responses",
            headers={"Authorization": f"Bearer {key}"}, timeout=config.timeout_seconds,
            json={"model": os.environ.get("OPENAI_MODEL") or "gpt-4.1-mini", "store": False,
                  "input": [{"role": "system", "content": instructions}, {"role": "user", "content": data}],
                  "text": {"format": {"type": "json_schema", "name": model.__name__, "schema": schema,
                                      "strict": True}}, "max_output_tokens": 4500})
        if response.is_error:
            raise ProviderError(f"OpenAI API returned HTTP {response.status_code}. Check the local key and quota.")
        body = response.json()
        if body.get("status") != "completed":
            raise ProviderError("The AI response was incomplete. Please retry.")
        text = "".join(part["text"] for output in body.get("output", []) if output.get("type") == "message"
                       for part in output.get("content", []) if part.get("type") == "output_text")
    return model.model_validate_json(text)

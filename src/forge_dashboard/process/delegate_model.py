"""Model-only transport for the built-in issue agent. Its one tool runs offline."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from pydantic import BaseModel, JsonValue, ValidationError

from forge_dashboard.core.service import ActionError
from forge_dashboard.process import tree
from forge_dashboard.process.sandbox import Sandbox

KEY_ENV = "FORGE_DELEGATE_ANTHROPIC_API_KEY"
DEFAULT_MODEL = "claude-sonnet-4-6"
_TOOL = {
    "name": "run_command",
    "description": "Read and edit files or run tests with a shell command in /workspace. The sandbox is offline.",
    "input_schema": {
        "type": "object",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
        "additionalProperties": False,
    },
}


class _Message(BaseModel):
    stop_reason: str
    content: list[dict[str, JsonValue]]


@dataclass(frozen=True)
class DelegateModel:
    model: str
    max_turns: int
    api_key: str = field(repr=False)

    @classmethod
    def require(cls, *, model: str | None, max_turns: int | None) -> DelegateModel:
        key = os.environ.get(KEY_ENV)
        if not key:
            raise ActionError(f"Set {KEY_ENV} for the built-in issue delegation agent", status=409)
        return cls(model or DEFAULT_MODEL, max_turns or 30, key)

    async def run(
        self, sandbox: Sandbox, worktree: Path, prompt: str, on_line: Callable[[str], None], *, timeout_s: float
    ) -> tree.CompletedRun:
        started = time.monotonic()
        on_line(json.dumps({"type": "system", "subtype": "init", "model": self.model}))
        reason, turns, result = "timeout", 0, None
        try:
            async with asyncio.timeout(timeout_s):
                reason, turns, result = await self._conversation(sandbox, worktree, prompt, on_line)
        except TimeoutError:
            pass
        except httpx.HTTPStatusError as error:
            reason = f"model API returned HTTP {error.response.status_code}"
        except (httpx.RequestError, ValidationError, ValueError):
            reason = "model API request or response failed"
        duration = time.monotonic() - started
        ok = reason == "end_turn"
        on_line(
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success" if ok else reason,
                    "is_error": not ok,
                    "num_turns": turns,
                    "duration_ms": round(duration * 1000),
                    "result": result,
                }
            )
        )
        return tree.CompletedRun((), 0 if ok else 1, "", "", reason == "timeout", duration)

    async def _conversation(
        self, sandbox: Sandbox, worktree: Path, prompt: str, on_line: Callable[[str], None]
    ) -> tuple[str, int, str | None]:
        messages: list[dict[str, JsonValue]] = [{"role": "user", "content": prompt}]
        headers = {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"}
        async with httpx.AsyncClient(headers=headers, trust_env=False, timeout=120) as client:
            for turn in range(1, self.max_turns + 1):
                response = await client.post(
                    "https://api.anthropic.com/v1/messages",
                    json={"model": self.model, "max_tokens": 8192, "tools": [_TOOL], "messages": messages},
                )
                response.raise_for_status()
                message = _Message.model_validate_json(response.content)
                assistant: dict[str, JsonValue] = {"role": "assistant", "content": [*message.content]}
                on_line(json.dumps({"type": "assistant", "message": assistant}))
                if message.stop_reason != "tool_use":
                    text = "\n".join(
                        value
                        for block in message.content
                        if block.get("type") == "text" and isinstance(value := block.get("text"), str)
                    )
                    return message.stop_reason, turn, text or None
                if turn == self.max_turns:
                    break
                results = [
                    await _tool_result(sandbox, worktree, block)
                    for block in message.content
                    if block.get("type") == "tool_use"
                ]
                user: dict[str, JsonValue] = {"role": "user", "content": [*results]}
                on_line(json.dumps({"type": "user", "message": user}))
                messages.extend((assistant, user))
        return "maximum model turns reached", self.max_turns, None


async def _tool_result(sandbox: Sandbox, worktree: Path, block: dict[str, JsonValue]) -> dict[str, JsonValue]:
    tool_id = block.get("id")
    inputs = block.get("input")
    command = inputs.get("command") if isinstance(inputs, dict) else None
    result: dict[str, JsonValue] = {"type": "tool_result", "tool_use_id": tool_id}
    if block.get("name") != "run_command" or not isinstance(command, str) or "\0" in command:
        return {**result, "content": "Invalid command", "is_error": True}
    argv = sandbox.command(worktree, ["/bin/sh", "-c", command])
    completed = await tree.run(argv, Path("/"), {}, timeout_s=120, output_limit=16_000)
    status = "timed out" if completed.timed_out else f"exit {completed.exit_code}"
    return {**result, "content": f"{status}\n{completed.stdout}{completed.stderr}", "is_error": not completed.ok}

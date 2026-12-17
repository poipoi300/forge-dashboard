"""Shared session data model and prompt formatting for multi-provider agent insight."""

from __future__ import annotations

from pydantic import BaseModel, Field

from forge_dashboard.core.ui import ui
from forge_dashboard.domain.providers import SessionProvider

MAX_PROMPT_CHARS = 200


class AgentSession(BaseModel):
    """One agent session recorded in a transcript or session store."""

    id: str = Field(json_schema_extra=ui(format="code"))
    provider: SessionProvider = Field("claude", json_schema_extra=ui(format="badge"))
    start: float = Field(json_schema_extra=ui(format="relative-time"))
    end: float = Field(json_schema_extra=ui(format="relative-time", help="The last recorded activity."))
    duration_s: float = Field(json_schema_extra=ui(format="duration", short_label="duration"))
    first_prompt: str | None = Field(None, json_schema_extra=ui(help="First line of the first prompt typed."))
    cwd: str | None = Field(None, json_schema_extra=ui(format="path", help="Where the session started."))
    message_count: int = Field(json_schema_extra=ui(short_label="messages", help="User and assistant records."))
    transcript_path: str = Field(json_schema_extra=ui(format="path"))


def one_line_prompt(text: str) -> str | None:
    """First non-empty line of `text`, whitespace-collapsed and truncated to `MAX_PROMPT_CHARS`."""
    for line in text.splitlines():
        if line.strip():
            collapsed = " ".join(line.split())
            return collapsed if len(collapsed) <= MAX_PROMPT_CHARS else collapsed[: MAX_PROMPT_CHARS - 1] + "…"
    return None


__all__ = [
    "MAX_PROMPT_CHARS",
    "AgentSession",
    "one_line_prompt",
]

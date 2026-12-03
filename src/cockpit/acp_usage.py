"""Gemini and Grok use per session, for the Usage page (SPEC SESSION-32).

Neither agent writes session files Cockpit reads, as Claude Code and Codex do, so Cockpit counts their use from the
answer to each prompt (acp_agent.py), which names the turn's tokens. Antigravity puts them in the answer's `usage`, as the
Agent Client Protocol's draft has it:

    {"stopReason": "end_turn", "usage": {"inputTokens": 9820, "outputTokens": 22, "cachedReadTokens": 0,
                                         "cachedWriteTokens": 0, "thoughtTokens": 20, "totalTokens": 9842}}

Grok Build puts the same counts in the answer's `_meta.usage`, with `reasoningTokens` for the thinking and the model's
id in `_meta.modelId`. In both, the input counts the tokens read from the cache, and the output counts the thinking.
Each turn's tokens are kept in acp_usage in the kinds the page counts Codex's in (codex.KINDS): input read fresh,
input read from the cache, output, and the reasoning within the output. Cockpit has no price for either agent's
models, and no meter of a weekly limit to share out, so their use shows in tokens.

A reply Antigravity sends after its turn ended, with no prompt open, answers no prompt, so its tokens are not counted.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from cockpit import config

KINDS = ("fresh", "cached", "output", "reasoning")


def _count(value: Any) -> int:
    """A token count from the agent: a whole number of at least 0, else 0."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def tokens_of(result: dict[str, Any]) -> tuple[dict[str, int], str | None] | None:
    """The tokens in KINDS that the answer to a prompt (`result`) reports, and the model it names (Grok's
    `_meta.modelId`) or None; None when it reports no use."""
    found = result.get("_meta")
    meta: dict[str, Any] = found if isinstance(found, dict) else {}
    found = result.get("usage")
    usage = found if isinstance(found, dict) else meta.get("usage")
    if not isinstance(usage, dict):
        return None
    cached = _count(usage.get("cachedReadTokens"))
    counted = {
        "fresh": max(_count(usage.get("inputTokens")) - cached, 0),
        "cached": cached,
        "output": _count(usage.get("outputTokens")),
        "reasoning": _count(usage.get("thoughtTokens")) or _count(usage.get("reasoningTokens")),
    }
    if not any(counted.values()):
        return None
    model = meta.get("modelId")
    return counted, model if isinstance(model, str) and model else None


def record(conn: sqlite3.Connection, session_id: str, provider: str, model: str, at: str, tokens: dict[str, int]) -> None:
    conn.execute(
        "INSERT INTO acp_usage (session_id, provider, model, at, fresh, cached, output, reasoning)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (session_id, provider, model, at, *(tokens[kind] for kind in KINDS)),
    )


def summary(conn: sqlite3.Connection, since: datetime, providers: tuple[str, ...]) -> list[dict[str, Any]]:
    """Each ACP agent's use since `since`: the agents the setup enables (`providers`) and any other with use in the
    period, in config.ACP_PROVIDERS order. Each has its tokens in total and per session (most first), with the turns
    that counted them."""
    start = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        "SELECT u.session_id, u.provider, s.name, s.cwd, GROUP_CONCAT(DISTINCT u.model) AS models, COUNT(*) AS turns,"
        " MIN(u.at) AS first, MAX(u.at) AS last, SUM(u.fresh) AS fresh, SUM(u.cached) AS cached,"
        " SUM(u.output) AS output, SUM(u.reasoning) AS reasoning"
        " FROM acp_usage u JOIN acp_sessions s ON s.session_id = u.session_id"
        " WHERE u.at >= ? GROUP BY u.session_id, u.provider",
        (start,),
    ).fetchall()
    agents: dict[str, dict[str, Any]] = {}
    for provider in config.ACP_PROVIDERS:
        if provider in providers or any(row["provider"] == provider for row in rows):
            agents[provider] = {"provider": provider, "name": config.PROVIDER_NAMES[provider],
                                "total": dict.fromkeys(KINDS, 0), "turns": 0, "sessions": []}
    for row in rows:
        agent = agents.get(row["provider"])
        if agent is None:
            continue
        tokens = {kind: row[kind] for kind in KINDS}
        for kind in KINDS:
            agent["total"][kind] += tokens[kind]
        agent["turns"] += row["turns"]
        agent["sessions"].append({
            "session_id": row["session_id"], "title": row["name"], "cwd": row["cwd"],
            "models": sorted(row["models"].split(",")), "turns": row["turns"], "first": row["first"],
            "last": row["last"], "tokens": tokens,
        })
    for agent in agents.values():
        agent["sessions"].sort(key=lambda each: -(each["tokens"]["fresh"] + each["tokens"]["cached"] + each["tokens"]["output"]))
    return list(agents.values())

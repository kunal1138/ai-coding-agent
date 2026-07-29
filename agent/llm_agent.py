"""
Core agent loop.

This is a standard "ReAct with native tool-use" loop against the Anthropic
Messages API:

    1. Send the conversation (system prompt + running message history) with
       the tool schemas.
    2. The model replies with some mix of plain-text reasoning and tool_use
       blocks.
    3. We print the text (this is the human-readable trace used for the demo
       recording), execute each requested tool locally, and append the
       results as a `tool_result` user message.
    4. Repeat until the model calls `finish_task`, or a safety cap on
       iterations/tokens is hit.

The loop is intentionally model-agnostic in structure -- swapping the model
string is the only change needed to use a different Claude model.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import anthropic

from .prompts import SYSTEM_PROMPT, build_user_task_prompt
from .tools import TOOL_SCHEMAS, RepoTools, ToolError, dispatch

DEFAULT_MODEL = "claude-sonnet-4-5"
MAX_ITERATIONS = 40
MAX_TOKENS_PER_TURN = 4096


@dataclass
class AgentResult:
    completed: bool
    summary: str = ""
    files_changed: list[str] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    iterations_used: int = 0


class CodingAgent:
    def __init__(self, repo_root: str, model: str = DEFAULT_MODEL, verbose: bool = True):
        self.client = anthropic.Anthropic()
        self.model = model
        self.verbose = verbose
        self.tools = RepoTools(repo_root)
        self.messages: list[dict[str, Any]] = []

    def _log(self, text: str) -> None:
        if self.verbose:
            print(text)

    def run(self, user_request: str) -> AgentResult:
        self.messages = [
            {"role": "user", "content": build_user_task_prompt(user_request, str(self.tools.repo_root))}
        ]

        for iteration in range(1, MAX_ITERATIONS + 1):
            response = self.client.messages.create(
                model=self.model,
                max_tokens=MAX_TOKENS_PER_TURN,
                system=SYSTEM_PROMPT,
                tools=TOOL_SCHEMAS,
                messages=self.messages,
            )

            assistant_content = []
            tool_uses: list[Any] = []
            for block in response.content:
                if block.type == "text":
                    if block.text.strip():
                        self._log(f"\n[agent] {block.text.strip()}")
                    assistant_content.append({"type": "text", "text": block.text})
                elif block.type == "tool_use":
                    tool_uses.append(block)
                    assistant_content.append(
                        {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
                    )

            self.messages.append({"role": "assistant", "content": assistant_content})

            if not tool_uses:
                # Model produced only text and stopped calling tools without
                # finishing -- nudge it back on track instead of silently looping.
                self.messages.append(
                    {
                        "role": "user",
                        "content": "Continue the workflow. If the task is complete, call finish_task.",
                    }
                )
                continue

            finish_result: AgentResult | None = None
            tool_results = []
            for tool_use in tool_uses:
                if tool_use.name == "finish_task":
                    args = tool_use.input
                    finish_result = AgentResult(
                        completed=True,
                        summary=args.get("summary", ""),
                        files_changed=args.get("files_changed", []) or self.tools.files_written,
                        assumptions=args.get("assumptions", []),
                        iterations_used=iteration,
                    )
                    tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_use.id,
                            "content": "Task marked complete.",
                        }
                    )
                    continue

                self._log(f"  -> {tool_use.name}({_short_repr(tool_use.input)})")
                try:
                    result = dispatch(self.tools, tool_use.name, tool_use.input)
                    content = json.dumps(result)
                    is_error = False
                except ToolError as e:
                    content = f"ERROR: {e}"
                    is_error = True
                    self._log(f"     ! {e}")
                except Exception as e:  # defensive: never let a tool crash the loop
                    content = f"ERROR: unexpected failure running tool: {e}"
                    is_error = True
                    self._log(f"     ! unexpected error: {e}")

                tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": tool_use.id,
                        "content": content,
                        "is_error": is_error,
                    }
                )

            self.messages.append({"role": "user", "content": tool_results})

            if finish_result:
                self._log(f"\n[agent] Done in {iteration} iteration(s).")
                self._log(f"[agent] Summary: {finish_result.summary}")
                self._log(f"[agent] Files changed: {finish_result.files_changed}")
                if finish_result.assumptions:
                    self._log(f"[agent] Assumptions: {finish_result.assumptions}")
                return finish_result

        self._log("\n[agent] Reached max iterations without calling finish_task.")
        return AgentResult(
            completed=False,
            summary="Agent stopped after reaching the iteration limit before calling finish_task.",
            files_changed=self.tools.files_written,
            iterations_used=MAX_ITERATIONS,
        )


def _short_repr(d: dict[str, Any], limit: int = 120) -> str:
    s = json.dumps(d)
    return s if len(s) <= limit else s[: limit - 3] + "..."

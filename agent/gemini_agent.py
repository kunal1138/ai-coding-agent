"""
Gemini backend for the agent loop.

Functionally identical workflow to CodingAgent (agent/llm_agent.py) --
same tools, same system prompt, same Explore/Plan/Implement/Summarize
contract -- but driven by Google's Gemini API instead of Claude. Included
because Google AI Studio offers a genuinely free, no-credit-card API tier
(aistudio.google.com), which is useful if you don't have Anthropic credits.

Get a free key at https://aistudio.google.com/apikey, then either:
    set GEMINI_API_KEY=...      (Windows cmd)
    $env:GEMINI_API_KEY="..."   (PowerShell)
    export GEMINI_API_KEY=...   (macOS/Linux)

and run main.py with --provider gemini.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from google import genai
from google.genai import errors, types

from .prompts import SYSTEM_PROMPT, build_user_task_prompt
from .tools import TOOL_SCHEMAS, RepoTools, ToolError, dispatch

DEFAULT_GEMINI_MODEL = "gemini-flash-latest"
MAX_ITERATIONS = 40
MAX_RATE_LIMIT_RETRIES = 8
DEFAULT_RATE_LIMIT_WAIT = 20  # seconds, used if the API doesn't tell us a delay


@dataclass
class AgentResult:
    completed: bool
    summary: str = ""
    files_changed: list[str] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    iterations_used: int = 0


def _to_gemini_tool() -> types.Tool:
    """Reuse the same TOOL_SCHEMAS defined for Claude -- both APIs accept a
    JSON-Schema-shaped parameters object, so no need to maintain two copies."""
    declarations = []
    for schema in TOOL_SCHEMAS:
        declarations.append(
            types.FunctionDeclaration(
                name=schema["name"],
                description=schema["description"],
                parameters_json_schema=schema["input_schema"],
            )
        )
    return types.Tool(function_declarations=declarations)


class GeminiCodingAgent:
    def __init__(self, repo_root: str, model: str = DEFAULT_GEMINI_MODEL, verbose: bool = True):
        self.client = genai.Client()  # reads GEMINI_API_KEY from the environment
        self.model = model
        self.verbose = verbose
        self.tools = RepoTools(repo_root)
        self.contents: list[types.Content] = []
        self._tool = _to_gemini_tool()
        self._last_call_at: float = 0.0
        # Free tier is commonly limited to ~5 requests/minute on this model;
        # pace calls so we rarely hit the limit reactively.
        self._min_seconds_between_calls = 13.0

    def _log(self, text: str) -> None:
        if self.verbose:
            print(text)

    def _generate_with_retry(self, config: types.GenerateContentConfig):
        """Call generate_content, automatically waiting and retrying on the
        free tier's per-minute rate limit (HTTP 429) instead of crashing.
        The free tier here is quite strict (as low as 5 requests/minute), so
        this is expected during a normal run, not an exceptional case."""
        for attempt in range(1, MAX_RATE_LIMIT_RETRIES + 1):
            elapsed = time.monotonic() - self._last_call_at
            if elapsed < self._min_seconds_between_calls:
                time.sleep(self._min_seconds_between_calls - elapsed)
            try:
                response = self.client.models.generate_content(
                    model=self.model,
                    contents=self.contents,
                    config=config,
                )
                self._last_call_at = time.monotonic()
                return response
            except errors.ClientError as e:
                if getattr(e, "code", None) != 429 or attempt == MAX_RATE_LIMIT_RETRIES:
                    raise
                wait_s = _extract_retry_delay(e) or DEFAULT_RATE_LIMIT_WAIT
                self._log(
                    f"\n[agent] Hit the free-tier rate limit -- waiting {wait_s:.0f}s before retrying "
                    f"(attempt {attempt}/{MAX_RATE_LIMIT_RETRIES})..."
                )
                time.sleep(wait_s)
        raise RuntimeError("unreachable")  # loop always returns or raises

    def run(self, user_request: str) -> AgentResult:
        self.contents = [
            types.Content(
                role="user",
                parts=[types.Part(text=build_user_task_prompt(user_request, str(self.tools.repo_root)))],
            )
        ]

        config = types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            tools=[self._tool],
        )

        for iteration in range(1, MAX_ITERATIONS + 1):
            response = self._generate_with_retry(config)

            candidate = response.candidates[0]
            self.contents.append(candidate.content)

            function_calls = [p.function_call for p in candidate.content.parts if p.function_call]

            text_parts = [p.text for p in candidate.content.parts if p.text]
            for t in text_parts:
                if t.strip():
                    self._log(f"\n[agent] {t.strip()}")

            if not function_calls:
                self.contents.append(
                    types.Content(
                        role="user",
                        parts=[types.Part(text="Continue the workflow. If the task is complete, call finish_task.")],
                    )
                )
                continue

            finish_result: AgentResult | None = None
            response_parts = []
            for fc in function_calls:
                name = fc.name
                args = dict(fc.args) if fc.args else {}

                if name == "finish_task":
                    finish_result = AgentResult(
                        completed=True,
                        summary=args.get("summary", ""),
                        files_changed=args.get("files_changed", []) or self.tools.files_written,
                        assumptions=args.get("assumptions", []),
                        iterations_used=iteration,
                    )
                    response_parts.append(
                        types.Part.from_function_response(name=name, response={"result": "Task marked complete."})
                    )
                    continue

                self._log(f"  -> {name}({_short_repr(args)})")
                try:
                    result = dispatch(self.tools, name, args)
                except ToolError as e:
                    result = {"error": str(e)}
                    self._log(f"     ! {e}")
                except Exception as e:  # defensive: never let a tool crash the loop
                    result = {"error": f"unexpected failure running tool: {e}"}
                    self._log(f"     ! unexpected error: {e}")

                response_parts.append(types.Part.from_function_response(name=name, response={"result": result}))

            self.contents.append(types.Content(role="user", parts=response_parts))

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


def _extract_retry_delay(e: "errors.ClientError") -> float | None:
    """Best-effort parse of the server-suggested retry delay out of a 429
    error's details (e.g. {'@type': '...RetryInfo', 'retryDelay': '46s'})."""
    try:
        details = e.details.get("error", {}).get("details", [])  # type: ignore[union-attr]
        for d in details:
            if d.get("@type", "").endswith("RetryInfo") and "retryDelay" in d:
                match = re.match(r"([\d.]+)s", d["retryDelay"])
                if match:
                    return float(match.group(1)) + 1  # small buffer
    except Exception:
        pass
    return None


def _short_repr(d: dict[str, Any], limit: int = 120) -> str:
    s = json.dumps(d)
    return s if len(s) <= limit else s[: limit - 3] + "..."

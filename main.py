#!/usr/bin/env python3
"""
CLI entry point.

Usage:
    export ANTHROPIC_API_KEY=sk-ant-...
    python main.py --repo /path/to/node-easy-notes-app \\
        --request "Improve the application so users can better organise and search their notes."

    # or clone the repo for you first:
    python main.py --clone https://github.com/callicoder/node-easy-notes-app \\
        --request "..."
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


def clone_repo(url: str, dest: Path) -> Path:
    if dest.exists() and any(dest.iterdir()):
        print(f"[setup] Using existing checkout at {dest}")
        return dest
    print(f"[setup] Cloning {url} -> {dest}")
    subprocess.run(["git", "clone", "--depth", "1", url, str(dest)], check=True)
    return dest


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the AI coding agent against a target repository.")
    parser.add_argument("--repo", type=str, help="Path to an existing local checkout of the target repo.")
    parser.add_argument("--clone", type=str, help="Git URL to clone if --repo is not supplied / doesn't exist yet.")
    parser.add_argument(
        "--workdir", type=str, default="./workspace/target-repo", help="Where to clone the repo if --clone is used."
    )
    parser.add_argument(
        "--request",
        type=str,
        default="Improve the application so users can better organise and search their notes.",
        help="The single product request given to the agent.",
    )
    parser.add_argument(
        "--provider",
        type=str,
        choices=["anthropic", "gemini"],
        default="anthropic",
        help=(
            "Which LLM backend to use. 'anthropic' needs ANTHROPIC_API_KEY (paid). "
            "'gemini' needs GEMINI_API_KEY (free tier available at aistudio.google.com/apikey)."
        ),
    )
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="Model id to use. Defaults to claude-sonnet-4-5 (anthropic) or gemini-2.5-flash (gemini).",
    )
    parser.add_argument("--quiet", action="store_true", help="Suppress the step-by-step trace.")
    args = parser.parse_args()

    if args.repo:
        repo_path = Path(args.repo).resolve()
        if not repo_path.exists():
            print(f"error: --repo path does not exist: {repo_path}", file=sys.stderr)
            return 1
    elif args.clone:
        repo_path = clone_repo(args.clone, Path(args.workdir).resolve())
    else:
        print("error: supply either --repo <existing checkout> or --clone <git url>", file=sys.stderr)
        return 1

    if args.provider == "gemini":
        from agent.gemini_agent import GeminiCodingAgent, DEFAULT_GEMINI_MODEL

        model = args.model or DEFAULT_GEMINI_MODEL
        agent_cls = GeminiCodingAgent
    else:
        from agent import CodingAgent, DEFAULT_MODEL

        model = args.model or DEFAULT_MODEL
        agent_cls = CodingAgent

    print(f"[setup] Target repository: {repo_path}")
    print(f"[setup] Provider: {args.provider}")
    print(f"[setup] Model: {model}")
    print(f"[setup] Request: {args.request}\n")

    agent = agent_cls(repo_root=str(repo_path), model=model, verbose=not args.quiet)
    result = agent.run(args.request)

    print("\n" + "=" * 72)
    print("AGENT RUN " + ("COMPLETE" if result.completed else "STOPPED (incomplete)"))
    print("=" * 72)
    print(f"Iterations used: {result.iterations_used}")
    print(f"Files changed:   {result.files_changed}")
    if result.assumptions:
        print("Assumptions:")
        for a in result.assumptions:
            print(f"  - {a}")
    print("\nSummary:\n" + result.summary)

    return 0 if result.completed else 2


if __name__ == "__main__":
    raise SystemExit(main())



# Testing CodeRabbit review

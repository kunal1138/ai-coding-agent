# AI Coding Agent

## Demo Video

Watch the agent explore the target repo, plan, implement, and verify its own work:
https://drive.google.com/file/d/1tqc-JrDLEKOKc6hj6__deo6v74Ko6WHJ/view?usp=sharing

#An autonomous coding agent that takes a single, open-ended product request,
explores an unfamiliar codebase, plans a change, implements it, and reports
back — with no further human guidance in the loop.

Built for the target repository:
[`node-easy-notes-app`](https://github.com/callicoder/node-easy-notes-app)
(a small Express + MongoDB/Mongoose REST API), but the agent itself is
**not** hard-coded to that repository — it works out what to do by reading
the code it's pointed at.

## Quick start

```bash
pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-ant-...

# Point at a repo the agent should clone itself:
python main.py \
  --clone https://github.com/callicoder/node-easy-notes-app \
  --request "Improve the application so users can better organise and search their notes."

# ...or an existing local checkout:
python main.py --repo ./path/to/node-easy-notes-app --request "..."
```

This prints a live trace of the agent's reasoning, its tool calls, and a
final summary of what it changed. Run `pytest` to run the tool-layer unit
tests (no API key needed).

## Architecture

```
main.py                 CLI: clones/points at a repo, runs the agent, prints results
agent/
  llm_agent.py           The agent loop (CodingAgent) — orchestrates the LLM conversation
  tools.py               Tool implementations (RepoTools) + their Anthropic tool schemas
  prompts.py             System prompt defining the agent's workflow & constraints
tests/
  test_tools.py          Unit tests for the tool layer (path safety, read/write/search)
```

The design deliberately separates three concerns:

- **`tools.py` — what the agent is *capable* of doing.** A small set of
  composable primitives: `list_directory`, `read_file`, `search_code`,
  `write_file`, `run_check`, `finish_task`. There is no "edit the whole repo"
  mega-tool — every action is small and independently auditable in the trace.
  This module also owns the only safety boundary that matters here: every
  path is resolved and checked to stay inside the repo root, and `write_file`
  refuses to touch `.git`/`node_modules`/etc.
- **`prompts.py` — what the agent is *told* to do.** A system prompt that
  imposes an explicit four-phase workflow (Explore → Plan → Implement →
  Summarize) and a couple of hard rules (don't fabricate file contents you
  haven't read, don't stall waiting for clarification that won't come, keep
  the change scoped).
- **`llm_agent.py` — the loop that ties them together.** Plain
  request/response/tool-execution cycling against the Anthropic Messages API
  (native tool use), with no framework dependency, so the control flow is
  easy to read top to bottom.

## Agent workflow

The system prompt (see `agent/prompts.py`) enforces four phases, and the
agent narrates each one in plain text before/between its tool calls, so the
trace reads like a engineer thinking out loud:

1. **Explore** — `list_directory` on the repo root, then progressively
   `read_file` on the entry point, routes, controllers, and models it finds,
   using `search_code` to confirm how existing pieces are wired together
   before touching them.
2. **Plan** — a short bullet-point plan stating which files it will touch and
   why, and explicitly naming the assumption it's making about how to
   interpret the open-ended request (see below).
3. **Implement** — `write_file` calls with complete file contents (the tool
   is deliberately whole-file, not patch/diff, to avoid subtle merge errors),
   always preceded by a `read_file` of anything being modified. It may run
   `node --check <file>` via the restricted `run_check` tool as a syntax
   sanity check.
4. **Summarize** — a single `finish_task` call with a human-readable summary,
   the list of changed files, and stated assumptions/trade-offs.

The loop itself (`CodingAgent.run`) is a straightforward cycle:
send conversation → read back text + tool_use blocks → execute each tool
locally → append `tool_result`s → repeat, until `finish_task` is called or a
40-iteration safety cap is hit.

## How the repository is explored

The agent has no prior knowledge of the target repo baked in. Exploration is
driven entirely by the LLM deciding which tool to call next, based on what
previous calls returned:

- `list_directory` gives a recursive file tree (vendor/build/VCS directories
  filtered out) so the model can see the project shape (e.g. `app/models`,
  `app/controllers`, `app/routes`, `server.js`) without spending tokens on
  `node_modules`.
- `read_file` returns line-numbered content so the model can refer back to
  specific lines and so `start_line`/`end_line` slicing works for large files.
- `search_code` (literal or regex) lets the model confirm, e.g., where a
  Mongoose model is `require`'d and registered as a route, before deciding
  where a new field or endpoint should plug in — rather than guessing from
  file names alone.

This mirrors how a human engineer would onboard onto an unfamiliar repo:
skim the tree, open the obvious entry points, grep for how things connect,
then start editing.

## Expected implementation for this repo (what the agent should land on)

The request — *"Improve the application so users can better organise and
search their notes"* — is intentionally open-ended. Given `node-easy-notes-app`
is a Mongoose/Express CRUD API for notes with just `title` and `content`, the
most idiomatic, low-risk interpretation an engineer (or this agent) would
reach for is:

- Add a `tags: [String]` field to the `Note` model (organisation).
- Accept/return `tags` in create and update.
- Add a `GET /notes/search?q=...&tags=...` endpoint that matches on title,
  content, and/or tags (search), without breaking any existing endpoint.
- Document the new query parameters in the repo's `Readme.md`.

The agent is not told any of this directly — it decides the concrete feature
itself during the Plan phase based on what it reads in the Explore phase.
Because it's LLM-driven, the exact field/route names it lands on can vary
slightly between runs; what's fixed is the workflow and the constraint that
existing behavior must keep working.

## Assumptions & trade-offs

- **No clarifying questions.** The brief states no further requirements will
  be given, so the agent is instructed to pick the most reasonable
  interpretation and explicitly log it as an assumption rather than stalling.
- **Whole-file writes, not diffs.** Simpler and more reliable for a repo this
  size than asking the model to produce/apply patches, at the cost of higher
  token usage on large files — acceptable here since the target files are
  small.
- **Restricted `run_check` instead of a general shell.** The agent can run
  `node --check <file>` (and a couple of read-only equivalents) to catch
  syntax errors, but cannot run arbitrary shell commands. This was chosen
  over full shell access to keep an autonomous, unattended agent from being
  able to do anything destructive (e.g. `npm install` reaching the network,
  or a stray `rm`) beyond editing files inside the repo.
- **No database required to "run" the agent.** The agent edits source code;
  it doesn't need a live MongoDB instance to do its job. Actually exercising
  the new search endpoint end-to-end (for the demo recording) does need
  `mongod` + `npm install` + `node server.js`, which is a manual step after
  the agent finishes, not something the agent itself performs.
- **Path safety over sandboxing.** All file tools are confined to the target
  repo root by resolved-path checks. This is appropriate for a coding-agent
  exercise; a production version of this would run inside a container with
  no other credentials/network reachable at all.
- **Generalization.** Because none of the four modules mention "notes" or
  "MongoDB" anywhere — only `prompts.py`'s phase structure and `tools.py`'s
  generic file/search primitives — the same agent can be pointed at a
  different repo and a different request (e.g. "add pagination to the notes
  list") and should follow the same Explore → Plan → Implement → Summarize
  workflow without any code changes, which is what the follow-up interview
  will test.

## Configuration

| Flag/env | Purpose | Default |
|---|---|---|
| `ANTHROPIC_API_KEY` (env) | Auth for the Anthropic API | required |
| `--model` | Claude model id | `claude-sonnet-4-5` |
| `--repo` | Existing local checkout to run against | — |
| `--clone` | Git URL to clone into `--workdir` first | — |
| `--request` | The single product request | the notes-organisation request above |
| `--quiet` | Suppress the step-by-step trace | off |

## Testing

`tests/test_tools.py` exercises the tool layer directly (listing, reading,
searching, writing, path-traversal/vendor-dir protection, and the
`run_check` allow-list) against a throwaway fixture repo, with no network or
API key required:

```bash
pytest tests/ -v
```

## Deliverables checklist (for submission)

- [ ] Push this project to a public GitHub repo and use that URL as the
      "Source code" deliverable.
- [ ] Record a 2–3 minute screen capture running:
      `python main.py --clone https://github.com/callicoder/node-easy-notes-app --request "Improve the application so users can better organise and search their notes."`
      showing the Explore/Plan/Implement/Summarize trace, then a quick
      `npm install && node server.js` + a couple of `curl` calls against the
      new endpoint to prove existing + new functionality both work.
- [ ] Upload the recording to Google Drive, set sharing to "anyone with the
      link", and include that link alongside the GitHub URL.

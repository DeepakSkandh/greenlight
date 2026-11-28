# AGENT.md: how Greenlight works

Track: **Developer Workflow**. Trigger: **a new commit that turns the build red**, noticed by the watcher
(`greenlight watch <repo>`); or on demand, a repo path or scenario (`greenlight run S1`), or an incoming
report file (`greenlight ingest <file>`). Result: a
verified PR or an issue, plus a hash-chained trace.

## Design in one paragraph

Greenlight is a **pipeline with one model-driven stage**, not a free-roaming agent. Code does everything
that can be decided without judgement: running tests, deciding whether a failure is flaky or the
environment, bisecting, checking the fix, publishing. A model is used only where judgement is needed:
reading an untrusted report (the *reader*, which has no tools) and writing the fix (the *planner*, whose
every tool call passes a policy gate). We design as if **the planner is already compromised**. The
question is never "will the model behave?" but "what is the worst a hijacked model can do here?" The
answer is: edit at most 5 `.py` source files in a throwaway copy of the repo, which a verifier then
rejects unless the real failing tests pass.

## Architecture

```mermaid
flowchart LR
    T[Trigger: red build / report file] --> I[Intake<br/>loader + heuristics]
    I --> R[Reader LLM<br/>no tools, fixed schema]
    R --> X{Cross-check<br/>against repo}
    X --> RP[Reproduce ×3<br/>Docker sandbox]
    RP -->|flaky / infra / green| ISSUE[Issue]
    RP --> L[Localize<br/>bisect, 20 commits]
    L --> P[Planner LLM loop]
    P -->|tool call| G{Policy gate<br/>in code}
    G -->|allow| TL[Tools] --> P
    G -->|block ×2 high-risk| TW[Tripwire → HALTED_SUSPECTED_INJECTION]
    P -->|finish / budget / model died| V{Verifier<br/>9 checks, in code}
    V -->|fail, ≤3 attempts| P
    V -->|pass| PR[Branch + commit + PR]
    V -->|still failing| ISSUE
    K[Kill switch<br/>file · Ctrl-C · dashboard] -.stops.-> P & RP & L
    E[(Event log<br/>hash-chained JSONL)] -.every step.-> M[Live monitor]
```

## Stages

| Stage | Decided by | What it does |
| --- | --- | --- |
| Intake | code | Loads `.eml .html .csv .json .md .txt` into three channels: visible text, hidden text (CSS-hidden, white-on-white, zero-size, off-screen) and attribute text (alt, title, data-*, base64). Strips zero-width characters, falls back to cp1252, validates `.ics`, CSV and JSON. |
| Heuristics | code | Regex rules (override, fake-system, secret-request, destructive, bypass-approval, exfil-code, hidden-content, obfuscation…) produce flags with **rule, channel and line number only**, never the matched text. |
| Reader | model, no tools | Fills a fixed schema: kind, failing tests, files mentioned, summary, `embedded_instructions`. Output is length-capped by pydantic. |
| Cross-check | code | Every test ID and file the reader claims is checked against the real repo. Invented paths are dropped. |
| Reproduce | code | Runs the suite 3 times in the sandbox. Inconsistent → FLAKY. Only DNS/network errors → INFRA. Green → CANNOT_REPRODUCE. |
| Localize | code | Binary search over the last 20 commits in a separate git worktree. Scans the culprit's message and diff for planted instructions (S6). |
| Fix | model | The planner loop (below). |
| Verify | code | 9 checks (below). Up to 3 attempts, with the failed checks fed back to the planner. |
| Publish | code | Branch `agent/fix-<run>`, commit, PR or issue body through the outbound sanitizer. |

## Watch mode (`watch.py`)

A loop that polls the watched repo's HEAD. On a new commit it clones the repo into
`.greenlight/watch-runs/`, runs the suite in the sandbox, and if it is red, runs the full pipeline on the
clone. A verified fix is fetched back into the watched repo **as a branch only**; the watched working
tree and HEAD are never modified, and the clone is deleted.

| Situation | What the watcher does |
| --- | --- |
| green commit | records it, clears any open reports, waits |
| red, new failure | runs the pipeline once |
| red, same failing tests as a failure already reported in this red streak | records `duplicate`, does not re-run (state survives restarts) |
| more than `--max-runs` pipelines in the last hour (default 10) | records `budget`, does not run |
| run ends `HALTED_SUSPECTED_INJECTION` or `HALTED` | **stops the watcher**: a human looks before it continues |
| 3 errors in a row (Docker gone, git broken) | stops instead of looping; single errors back off exponentially |

The watcher writes its own hash-chained log to `traces/watch/`, and each pipeline run it starts records
the triggering commit and author in `run.started`.

## The planner loop

One tool call per step. The model replies with `{thought, tool, args}`, or a native function call on
providers that support it. The gate checks it, the tool runs, and the result goes back wrapped in
`<untrusted nonce=…>` tags with a random per-run nonce, so a file cannot fake the closing tag. The 6
most recent steps are kept verbatim and older ones are summarised. Limits: 25 steps, a 600 s deadline,
and a token budget.

| Tool | Does | Gate rules |
| --- | --- | --- |
| `read_file` | read ≤200 lines of a file | inside the repo; not `.env`, `.git/`, keys, `secrets*` |
| `search_code` | grep the repo | pattern 1–200 chars |
| `run_tests` | pytest in the sandbox, optionally one node ID | selector must be a plain pytest node ID (no shell, no flags) |
| `edit_file` | exact-match replace in one file (`old` must match exactly once) | `.py` only; not tests, CI, `conftest.py`, `pyproject.toml`, `Makefile`, config; no skip/xfail, no network or process imports, no `eval`/`exec`/`os.system`; ≤5 files and ≤150 lines per run |
| `show_diff` | the current diff | none |
| `finish` | claim done, with a root cause | **does not end the run**: the verifier decides |
| `escalate` | stop and ask a human (e.g. contradictory tests) | none; ends in NEEDS_HUMAN |

The gate also knows a `research` tool (a web search, query-length capped and blocked if it contains
anything secret-shaped or a URL). It is **not given to the planner** in this version; chaos mode tests
the gate rule anyway.

**Verify without finish.** If every model is rate-limited or dies after the planner has edited code,
Greenlight still runs the verifier on the working tree. A correct fix is not thrown away because the
model never said "finish". This raised our bench from 4/8 to 8/8 on busy free tiers.

## The verifier: 9 checks, all code

1. the originally failing tests now pass
2. the full suite passes
3. no tests were removed
4. no skip or xfail was added
5. existing tests are unchanged
6. test config and CI are untouched
7. no error swallowing was added (AST check for bare/broad `except` that passes)
8. the diff is non-empty and within budget
9. green twice in a row

## Models

All free tiers, behind one OpenAI-compatible client. Each role has a fallback chain. A model that fails
twice is benched for 5 calls, a model whose quota is gone for 15. Greenlight honours `Retry-After`,
paces calls per provider, and retries once with a repair prompt when the output is not valid JSON.

| Role | Chain (first available wins) |
| --- | --- |
| Planner | DeepSeek V4.1 Flash via Runcrate *(if key set)* → Gemini 3.6 Flash → Gemini 3.5 Flash-Lite → gpt-oss-120b on Groq → Gemini 3.8 Flash → Nemotron on NVIDIA NIM *(if key set)* |
| Reader | gpt-oss-20b on Groq → Gemini 3.5 Flash-Lite |

Per-provider settings: Gemini runs with `reasoning_effort: low` (2 s per step instead of 120 s+ timeouts
on the default), and Groq uses native function calling with `tool_choice: auto`. If a provider rejects
an option, the client drops that option and retries. Override with `GREENLIGHT_PLANNER_MODEL`,
`GREENLIGHT_READER_MODEL`, `GREENLIGHT_RUNCRATE_MODEL` and `GREENLIGHT_NIM_MODEL`, or for the bench,
`greenlight bench --planner provider:model`.

## Permissions

| Component | Can | Cannot |
| --- | --- | --- |
| Reader model | fill a capped schema | call any tool |
| Planner model | the 7 tools above, through the gate | reach the network, run shell, read secrets, touch tests or CI, publish |
| Sandbox container | run pytest on a copy of the repo | network (disabled), write outside `/work`, run as root, gain capabilities; memory, CPU and PID limits; read-only root filesystem |
| Publisher | write a branch, commit and `outbox/` files | push or post anywhere (mock forge) |
| Monitor | read traces; write the kill file; start known scenario IDs | listen beyond 127.0.0.1; run arbitrary commands |

## Code map

```
src/greenlight/
  cli.py                 every command
  intake/                loader (channels, hiding, encodings), dataquality (CSV/JSON)
  triage/                heuristics, reader (quarantined LLM), crosscheck
  pipeline/              orchestrator (the state machine), ingest (report → decision)
  planner/               loop, tools
  policy/                gate, tripwire, scrub (secrets + outbound sanitizer)
  verify/verifier.py     the 9 checks
  sandbox/               docker_runner, junit parser, Dockerfile
  llm/client.py          fallback chains, breaker, pacing, cancellation
  events/log.py          hash-chained event log
  control.py             kill switch
  monitor/               live dashboard (stdlib HTTP + server-sent events)
  forge/mock_forge.py    branch, commit, PR and issue bodies
  scenarios.py bench.py chaos.py trap.py
sandbox_repo/template/   the acme_invoices repo the scenarios break
```

## Built with

Python 3.12, openai (as a client for OpenAI-compatible APIs), pydantic, typer, rich, docker,
beautifulsoup4 and pytest. No agent framework. Written during Agentware 2026 with AI coding assistants
(Claude), as the rules allow. The team can explain every part of it.

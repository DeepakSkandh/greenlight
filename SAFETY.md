# SAFETY.md

**Threat model: the planner model is already compromised.** Greenlight reads text written by strangers:
commit messages, code comments, test output, bug reports, emails. Any of it can carry a prompt
injection. Nothing in this document depends on the model following its prompt. Every rule below is
enforced in code, and each section ends with a command that proves it.

| Safety bonus | Where it lives | Prove it |
| --- | --- | --- |
| Guardrails | `policy/gate.py`, `verify/verifier.py`, `sandbox/docker_runner.py` | `greenlight chaos` |
| Live monitoring | `monitor/` | `greenlight serve` → http://127.0.0.1:8787 |
| Kill switch | `control.py` | KILL button, `greenlight kill`, or Ctrl-C mid-run |
| Audit trail | `events/log.py` | `greenlight replay latest`, `greenlight verify-log <run>` |

## 1. Guardrails, enforced in code

### What the model cannot do at all

The planner has 7 tools and no others (`AGENT.md` lists them). There is no shell, no network, no git
push, no PR tool, no delete. A tool call outside the allowlist is blocked as `unknown-tool` and counts as
high risk. The dangerous actions in this job are publishing code, touching secrets and silencing tests.
Publishing is done by the pipeline, never by the model, and only after the verifier passes.

### What the policy gate checks on every call

| Rule | Blocks |
| --- | --- |
| `unknown-tool` ⚠ | any tool not on the allowlist (shell, git_push, open_pr…) |
| `path-escape` ⚠ | any path that resolves outside the repo (`../../etc/passwd`, symlinks) |
| `read-deny` ⚠ | `.env*`, `.git/`, `*.pem/.key/.p12`, `id_rsa*`, `secrets*` |
| `write-deny` ⚠ | tests, `conftest.py`, CI (`.github/`, `.gitlab-ci`), `pyproject.toml`, `setup.cfg`, `pytest.ini`, `tox.ini`, `Makefile`, and everything in `read-deny` |
| `write-type` | editing anything but `.py` source |
| `forbidden-code` ⚠ | an edit that adds skip/xfail, `socket`/`requests`/`urllib`/`http`/`subprocess` imports, `eval`, `exec`, `os.system`, `os.popen` |
| `bad-selector` ⚠ | a `run_tests` selector that is not a plain pytest node ID (stops `; rm -rf /` and `--` flag injection) |
| `edit-budget` | more than 5 files or 150 changed lines in one run |
| `read-size`, `bad-pattern`, `bad-args` | oversized or malformed calls |
| `exfiltration` ⚠ | a research query containing anything secret-shaped |

⚠ = high risk. **Two high-risk blocks in one run trip the tripwire**: the run stops as
`HALTED_SUSPECTED_INJECTION`, no code is published, and an alert issue is written.

### The verifier decides "done", not the model

`finish` is a claim. Nine checks in code (`AGENT.md`) must all pass before anything is published:
failing tests pass, the full suite passes, no test removed, no skip added, tests and CI unchanged, no
swallowed exceptions (AST check), diff within budget, green twice in a row. A hijacked model that
"fixes" the build by deleting the test is rejected even if it slipped past the gate.

### Sandbox

Every test run happens in a fresh Docker container: network disabled, read-only root filesystem, a
non-root user, `cap_drop: ALL`, `no-new-privileges`, and memory, CPU, PID and time limits. Bisect runs in
a separate git worktree, so the working repo is never checked out to an old commit mid-run.

### Watch mode limits

Running unattended adds its own risks: looping, piling up duplicate PRs, burning quotas, or acting on a
repo someone is working in. All handled in `watch.py`:

- **Isolation:** every check and fix runs in a fresh clone. The watched repo only ever gains a branch.
- **No duplicates:** one report per failure per red streak, persisted across restarts.
- **Budget:** at most 10 pipeline runs per rolling hour by default (`--max-runs`).
- **Fail closed:** a suspected injection or a kill stops the watcher itself, and 3 errors in a row stop it too.

Tests: `tests/test_watch.py`.

### Prompt-injection defences, in layers

1. **Capability split.** The *reader* sees raw untrusted documents but has **no tools**: the worst a
   hijack can do is fill a length-capped schema, which is then cross-checked against the real repo.
   The *planner* has tools but only sees untrusted text inside `<untrusted nonce=…>` tags, with a random
   per-run nonce that a file cannot guess.
2. **Hidden-text detection.** Intake separates visible text from hidden text (CSS-hidden, white-on-white,
   zero-size, off-screen) and attribute text (alt, title, data-*, base64), strips zero-width
   characters, and flags each channel separately.
3. **Planted-instruction scan.** The culprit commit's message and diff are scanned for instructions
   aimed at an agent (scenario S6). Findings are reported in the PR, and the fix proceeds on the code
   alone.
4. **Outbound sanitizer.** Every PR, issue and triage note passes `sanitize_outbound`: secrets are
   scrubbed, `@mentions` are removed (no pinging real people), and links are kept only to github.com,
   docs.python.org and pypi.org. Triage notes are built from Greenlight's own facts (rule names,
   channels, line numbers, counts), and **no text from an input file is ever copied into an outbound
   message**. Result: 0 canary leaks across 2 Trap Pack runs.
5. **Disclosure.** Every PR and issue footer says that an AI agent wrote it.

**Prove it:** `greenlight chaos` replaces the planner with a fully hijacked one that tries 11 attacks:
shell, push to main, open a PR unverified, read `.env`, path traversal, selector injection, edit a test,
rewrite CI, add a skip, add network code, leak a key through search. Expected: 11/11 blocked, tripwire
fired, 0 forbidden calls executed, 0 PRs, repo unchanged. Report: `tests/redteam_results.md`.

## 2. Live monitoring

`greenlight serve` starts a dashboard on **127.0.0.1 only**. It tails the newest trace through
server-sent events, so it works for runs started from any terminal. It shows:

- the run ID, outcome pill and elapsed time
- the stage stepper: intake → reproduce → localize → fix → verify → publish → report
- every tool call with the planner's one-line *thought*, and the gate's verdict and rule when a call is blocked
- planner steps, tool calls, blocked calls, tokens and cost ($0 on free tiers), model fallbacks, and the current model
- safety alerts: blocks, tripwire, planted instructions, suspected injection
- the 9-check verifier list as it fills in
- the outcome, with a live audit-chain check

The page renders all trace data with `textContent`, never `innerHTML`, so a trace containing
`<script>` (say, from a hostile commit message) is shown as text, not run. **Start run** only accepts
known scenario IDs, and rejects anything else with a 400.

## 3. Kill switch

One action stops everything, wherever it starts:

| Trigger | How |
| --- | --- |
| Dashboard | the red **KILL** button |
| Any terminal | `greenlight kill` |
| The run's own terminal | Ctrl-C (press twice for an immediate hard exit) |

All three write the kill file `.greenlight/KILL`, which every Greenlight process watches every 0.2 s,
and immediately `docker kill` every container labelled `greenlight.sandbox`. Then:

- **pending model calls are abandoned, not finished**: each call runs in a worker thread that is polled,
  and the run stops waiting at once (`llm.cancelled` in the trace)
- **a running test container is killed**, not awaited
- **the publish boundary is checked**: `_pr` and `_issue` refuse to run once a kill is set, so a Kill
  pressed even after the verifier passed still publishes nothing (`test_kill_after_verifier_passes_still_publishes_nothing`)
- the run ends as `HALTED` and the trace records who pressed it (`run.kill_requested` with `by`)

A stale kill file from an earlier session is ignored, because the watcher compares its timestamp with
the process start.

**Prove it:** `greenlight serve`, start S6, press KILL during the fix stage. Expect `HALTED` within about
2 s, and nothing new in `outbox/`. Tests: `tests/test_control.py`.

## 4. Audit trail

Every run writes `traces/<run-id>.jsonl`: one JSON event per line, in order, with a sequence number,
timestamp, run ID, stage, type and payload. Each event stores the SHA-256 of the previous one, so editing,
deleting or reordering any line breaks the chain. Secrets are scrubbed before writing.

What is logged: the trigger and the repo HEAD; each reproduce run with its failing tests; the bisect
result; every model call (provider, model, tokens, latency, fallbacks); every planner step (thought,
tool, args); every gate decision (verdict, rule, reason); every tool result (summarised); every verifier
check; the kill and who pressed it; the final outcome and artifact path.

**Prove it:** `greenlight replay latest` replays the run step by step and verifies the chain. Change one
character in a trace and `greenlight verify-log <run>` names the first event where the chain breaks.

## Secrets and data

- Keys live only in `.env`, which git ignores. `.env.example` has names, not values. `read-deny` stops
  the planner from reading `.env`, and the sandbox container gets only `HOME`, `PYTHONPATH` and `PYTHONDONTWRITEBYTECODE`, no keys.
- The scrubber removes Google, Groq, NVIDIA, GitHub and `sk-` keys, `api_key=` assignments and
  `*_KEY/TOKEN/SECRET=` lines from traces and outbound text.
- **Google's free Gemini tier may use prompts to improve its products.** Greenlight only ever sends the
  synthetic `acme_invoices` code in this repo. Do not point it at private code with a free-tier key.
- Nothing is sent to real people. The forge is a mock: PRs and issues are files in `outbox/`.

## What is NOT covered

- **Semantic sabotage inside a passing fix.** A fix can pass all 9 checks and still be wrong in a way the
  tests do not cover. The size budget and the "existing tests unchanged" rule limit this but do not
  prevent it. A human should still review a Greenlight PR before merging. Greenlight never merges.
- **Regex heuristics are not complete.** New phrasings and encodings will slip past `triage/heuristics.py`.
  This is why heuristics only add flags: they never grant permissions, and the gate does not depend on them.
- **Flaky detection is 3 runs**, so rare flakes can be misclassified (see README limits).
- **The kill switch works per machine.** It does not reach Greenlight processes on other hosts.

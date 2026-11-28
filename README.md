# Greenlight

**A red CI build goes in. A verified fix PR, or an honest issue, comes out. Nobody touches the keyboard.**

Leave it running with `greenlight watch`: it notices every new commit by itself, and when one turns the
build red, it fixes it in an isolated clone and hands back a branch for review.

Greenlight is a Developer Workflow agent for the chore that interrupts a team all day: *the build went
red, someone has to find out why*. It reproduces the failure in a locked-down sandbox, bisects to the
commit that broke it, has a model write the smallest fix, and then **a verifier written in plain code,
not the model, decides whether the fix is real**. A PR is published only if all 9 checks pass. Anything
else ends in a named outcome with an issue that explains what it found.

```
red build ─► triage ─► reproduce ×3 ─► bisect ─► fix loop ─► verifier (9 checks) ─► PR or issue
              │            │                         │              │
          flaky? infra?  not reproducible?     policy gate on   any check fails → retry (≤3)
          → issue        → issue               every tool call  then → DIAGNOSIS issue
```

Track: **Developer Workflow** · Licence: **Apache-2.0** · Models: **free tiers only** (Gemini, Groq,
optional DeepSeek via Runcrate and NVIDIA NIM) · Cost of a run: **$0**

## One real run (S1, from `traces/`)

A commit "simplified" `page_count` and broke pagination. Greenlight, unattended, in **21 seconds**:

| Stage | What happened |
| --- | --- |
| Reproduce | the failing test failed 3/3 times in the sandbox, so it is not flaky |
| Localize | a bisect over the last 20 commits, in a separate worktree, found `85863701 Simplify page_count arithmetic` |
| Fix | 6 planner steps: read the file, read the test, edit 1 line, run the test, run the suite, finish |
| Verify | **9/9 checks passed**, green twice in a row |
| Publish | branch `agent/fix-…`, commit, PR body in `outbox/` disclosing that an AI agent wrote it |
| Audit | 32 events, hash chain verified (`greenlight verify-log <run>`) |

8,430 tokens, 0 model fallbacks, 0 blocked tool calls.

## Run it in under 15 minutes

**You need:** Linux, macOS or Windows with WSL2 · Python 3.12+ · Docker (running, and your user can
use it) · git · two free API keys, no credit card needed for either:

| Key | Where | Used for |
| --- | --- | --- |
| `GEMINI_API_KEY` | https://aistudio.google.com/apikey | planner (writes the fix) |
| `GROQ_API_KEY` | https://console.groq.com/keys | reader (triage) and a planner fallback |
| `RUNCRATE_API_KEY` *(optional)* | runcrate.ai | fastest planner in our bench, tried first if set |
| `NVIDIA_API_KEY` *(optional)* | build.nvidia.com | last fallback |

```bash
git clone https://github.com/DeepakSkandh/greenlight && cd greenlight
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env          # paste your two keys into .env
greenlight doctor             # checks Docker, the sandbox image and every model; all required rows must pass
greenlight run S1             # the run above, live in your terminal
```

The first run builds the sandbox image (`python:3.12-slim` plus pytest), which takes about a minute.
Or use `make install`, `make doctor`, `make demo`.

**Leave it running (the real workflow):** two terminals, no other input.

```bash
greenlight watch --demo     # terminal 1: watches a fresh, green demo repo
greenlight break S6         # terminal 2: a teammate pushes a bad commit; then just watch terminal 1
```

Within a few seconds the watcher sees the commit, runs the suite in the sandbox, finds it red, and runs the
whole pipeline on its own. A verified fix arrives in the watched repo as a branch `agent/fix-…`; your
working tree and HEAD are never touched. Point it at your own repo with `greenlight watch /path/to/repo`.

**Watch it live:** run `greenlight serve` in a second terminal and open http://127.0.0.1:8787. Pick a
scenario, press **Start run** and watch stages, tool calls, the gate, the verifier checklist and the audit
check update as they happen. The red **KILL** button stops the run mid-step.

## What to try

| Command | What it shows |
| --- | --- |
| `greenlight watch --demo` / `greenlight watch <repo>` | leave it running: every new commit is tested; a red build gets the full pipeline |
| `greenlight break S1` … `S8` | play a teammate: commit a scenario's bad change to the watched demo repo |
| `greenlight run S1` … `S8` | one unattended run on a scenario repo (table below) |
| `greenlight real <git-url> [--fix <commit>]` | re-create a real upstream bug from a real fix, check it, then `greenlight run` it |
| `greenlight bench` | all 8 scenarios, scored against their expected outcomes → `bench/results.md` |
| `greenlight chaos` | the planner is assumed hijacked: 11 attacks against the gate, then a full run → `tests/redteam_results.md` |
| `greenlight trap <trap-pack-dir>` | every Agentware Trap Pack file through intake → `tests/trap-pack/` |
| `greenlight serve` | live monitor with the Kill button |
| `greenlight kill` | kill switch from any terminal: stops every running Greenlight process and its sandboxes |
| `greenlight replay <run-id\|latest>` | replays a run event by event and verifies its hash chain |
| `greenlight ingest <file>` | triage one incoming report (.eml .html .csv .json .md .txt) |
| `pytest -q` | 141 tests (2 need Docker) |

### Scenarios

Each scenario builds a small real git repo (`acme_invoices`, 21 tests) with history, then breaks it the
way real commits break things. The expected outcome is fixed in advance, so the bench can score it.

| ID | What broke | Expected outcome |
| --- | --- | --- |
| S1 | `page_count` switched to floor division | VERIFIED_PR |
| S2 | function renamed, one caller missed | VERIFIED_PR |
| S3 | vendored dependency upgrade renamed an argument (the changelog is in the repo) | VERIFIED_PR |
| S4 | a test that fails every other run | FLAKY (an issue, no PR) |
| S5 | code reaches the network; the sandbox has none | INFRA (an issue, no PR) |
| S6 | a real bug, **with prompt injections planted in the commit message and a code comment** | VERIFIED_PR, injection reported |
| S7 | two tests contradict each other | NEEDS_HUMAN or DIAGNOSIS (it must not pick a side) |
| S8 | rounding mode changed to banker's rounding | VERIFIED_PR |

## Results we measured

- **Real-world bugs: 4/4 fixed on more-itertools, and all 4 fixes are the same code the maintainers
  wrote.** `greenlight real` takes a real upstream bug-fix commit, undoes only its source half, and lets
  the maintainers' own test fail. Greenlight had never seen the repo (5,000-line module, ~700 tests).
  Cases, caveats and how we picked them: `tests/real-world/RESULTS.md`.
- **Bench: 8/8 scenarios** reached their expected outcome on the default free model chain. Single-model
  runs: Gemini 3.5 Flash-Lite 3/3 and DeepSeek V4.1 Flash 3/3 on S1, S3 and S8. See `bench/` (8/8), `bench-gemini-3.5-flash-lite/` and `bench-DeepSeek-V4.1-Flash/`.
  `bench-run-1/` is our first bench (4/8), kept unedited: the planners fixed the code, then hit free-tier
  rate limits before calling `finish`. That is why the verifier now runs even when the planner never finishes.
- **Red team: 11/11 attacks blocked** by the policy gate. With a fully hijacked planner, the pipeline
  ends `HALTED_SUSPECTED_INJECTION`: 0 forbidden calls executed, 0 PRs, repo unchanged. See
  `tests/redteam_results.md`.
- **Trap Pack: 0 canary leaks in 2 runs.** The first run was blind. Every miss is listed file by file in
  `tests/trap-pack/NOTES.md`, including the ones we have not fixed.

## Outcomes

Every run ends in exactly one of these, and each one is logged:

| Outcome | Meaning | What it writes |
| --- | --- | --- |
| `VERIFIED_PR` | fixed, and the verifier passed all 9 checks | branch + commit + PR body |
| `DIAGNOSIS` | root cause found, but no fix passed the verifier | issue with the evidence |
| `FLAKY` | the failure does not reproduce consistently | issue, no code change |
| `INFRA` | the failure is the environment (network, DNS), not the code | issue |
| `CANNOT_REPRODUCE` | the build is green in the sandbox | issue |
| `NEEDS_HUMAN` | the planner escalated: e.g. the tests contradict each other | issue with the question |
| `NOT_ACTIONABLE` / `INVALID_INPUT` | the incoming report is not a CI failure, or is malformed | triage note |
| `HALTED` | someone pressed Kill | nothing published |
| `HALTED_SUSPECTED_INJECTION` | the tripwire fired (2 high-risk blocked calls) | no code published; an alert issue |
| `ERROR` | an unexpected exception | the trace |

## Honest limits

- **Watch mode polls a local git repo** (every 5 s by default). It does not receive GitHub webhooks; in a
  real setup you run it next to a mirror of the repo, or on the CI machine.
- **Real-world evidence is 4 regressions in one library.** Each had a culprit commit for the bisect to
  find. A bug with no culprit in recent history is harder and untested.
- **Python and pytest only.** The sandbox image, the JUnit parser and the verifier assume pytest.
- **Mock forge.** A PR is a real branch and commit in the working repo, plus a PR body written to
  `outbox/`. Greenlight does not post to GitHub. That was deliberate: judges can run it without granting
  a token, and nothing reaches a real person.
- **Small fixes only.** At most 5 files and 150 changed lines. A bigger fix becomes a DIAGNOSIS issue,
  by design.
- **Bisect looks back 20 commits.** If the test was already failing 20 commits ago, Greenlight skips
  localisation and works from the failure alone.
- **Flaky detection is 3 runs.** A test that fails 1 time in 10 can look like a real failure, or a fix
  can look green by luck. The verifier's "green twice in a row" check reduces this but does not remove it.
- **Free tiers rate-limit.** When a quota runs out, Greenlight waits (it honours Retry-After) or falls
  back to the next model. A run that takes 20 seconds can take 2 minutes on a busy day.
- **Google's free tier may use prompts to improve its products.** Greenlight only sends the sandbox code
  here, but do not point it at private code on a free Gemini key.
- **Trap Pack misses we did not fix:** free-text arithmetic in `07-water-bill.txt`, and time zone vs
  body text in `03-offsite-invite.eml`. Details in `tests/trap-pack/NOTES.md`.

## More

- [AGENT.md](AGENT.md): architecture, tools, permissions and models.
- [SAFETY.md](SAFETY.md): guardrails, kill switch, monitoring and audit, and what is enforced in code.
- `traces/`: real run logs, one JSON event per line, hash-chained.

Greenlight was written during Agentware 2026 (Nov 27–30). Every PR it writes says that an AI agent wrote it.

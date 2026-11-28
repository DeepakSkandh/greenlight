# Real-world bugs: more-itertools

**4 of 4 fixed, unattended, and all 4 fixes are the same code the maintainers wrote.**

[more-itertools](https://github.com/more-itertools/more-itertools) is a widely used pure-Python library
(MIT licence). Greenlight had never seen it. For each case, `greenlight real` took a real upstream commit
where the maintainers **fixed a bug and added a test for it**, kept the full history up to that commit,
and then added one commit (`Simplify more`) that puts back the **pre-fix source only**. The maintainers' own
new test stays and fails for the original reason. We wrote no bug, no test, and no hint.

| Case | Upstream fix | The bug | Tests in suite | Outcome | Planner steps | Tokens | Greenlight's fix vs the maintainers' |
| --- | --- | --- | --- | --- | --- | --- | --- |
| R1 | `71e070b35d` | `all_unique` ignores a key function that returns falsey values (`if key` instead of `if key is not None`) | 769 | **VERIFIED_PR**, 9/9 | 5 | 7,898 | identical |
| R2 | `f51a53bfd2` | `interleave_evenly` crashes with `IndexError` when given no iterables | 727 | **VERIFIED_PR**, 9/9 | 9 | 29,516 | identical |
| R3 | `cf186b5de4` | `product_index` fails when given an iterator instead of a sequence | 692 | **VERIFIED_PR**, 9/9 | 5 | 8,989 | identical code (one blank line differs) |
| R4 | `cca32949f1` | `last()` crashes on objects whose `__reversed__` is `None` | 680 | **VERIFIED_PR**, 9/9 | 9 | 29,874 | identical |

Cost: $0 (free tiers). Every run is in `traces/` (`run-20261128-142327-678168`, `-142651-04aaf8`,
`-143029-9241cb`, `-143202-0a8de1`); the raw terminal output is `run.log` in this folder.

## How we chose the cases

`greenlight real https://github.com/more-itertools/more-itertools` listed the library's smallest commits
that touched both source and tests. We skipped lint commits ("Fix flake8 issues"; not bugs, and the list
now filters them out) and one real fix, `repeat_each` with infinite iterators, because with the fix undone
its test would loop until the sandbox timeout. We picked these 4 **before running Greenlight on any of
them**, and this table reports every case we ran. Nothing was dropped after the fact.

Each case was checked before the run: the upstream fix commit is green in the sandbox, the case is red,
and every failing test is one the maintainers added in that fix.

## What this does and does not show

- **It shows** that Greenlight works on a real code base it has never seen: a 5,000-line module, ~700
  tests, unittest-style test classes. It finds the function with `search_code` and short `read_file`
  windows, makes a 1–3 line change, and gets the full suite green.
- **The culprit commit makes localisation easier.** These are regressions: the bisect finds the commit
  that broke the test and shows its diff to the planner. That is the job Greenlight is built for (a red
  build after a change), but a bug that was always there, with no culprit commit, is harder, and these
  cases do not test it.
- **The models may have seen more-itertools during training.** It is a popular library, so part of the
  match with upstream could be recall rather than reasoning. The verifier does not care: it checks the
  maintainers' tests, not the model's reasoning.
- **4 cases from one library, small fixes only.** Encouraging, not a benchmark.

## Model behaviour during these runs

On R1 and R3, DeepSeek V4.1 Flash answered in its own tool-call markup (`<｜DSML｜ invoke …>`) instead of
JSON. The new `llm.invalid` diagnostics showed this directly in the trace. The client fell back to the
next model, which finished the job. We then taught the parser that markup
(`llm/client.py: parse_markup_call`), so those replies are no longer thrown away.

## Reproduce

```bash
greenlight real https://github.com/more-itertools/more-itertools            # list candidates
greenlight real https://github.com/more-itertools/more-itertools --fix 71e070b35d
greenlight run .greenlight/real/more-itertools-71e070b3
```

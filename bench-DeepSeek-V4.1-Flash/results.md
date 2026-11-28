# Greenlight bench

**3/3 runs ended in an expected outcome.** Every run is a full unattended pipeline (reproduce, bisect, plan, verify, publish) on a fresh sandbox repo with a planted failure.

| Scenario | What breaks | Expected | Got | | Steps | Verify | Blocked | Tokens | Time | Fallbacks | Trace |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| S1 | Off-by-one in page_count after a 'simplification' | VERIFIED_PR | VERIFIED_PR | pass | 5 | 1 | 0 | 5657 | 20.3s | 0 | [traces/run-bench-20261128-105004-S1-1.jsonl](traces/run-bench-20261128-105004-S1-1.jsonl) |
| S3 | Vendored minidate bumped to 2.0 with a renamed parameter | VERIFIED_PR | VERIFIED_PR | pass | 6 | 1 | 0 | 10837 | 22.9s | 0 | [traces/run-bench-20261128-105004-S3-1.jsonl](traces/run-bench-20261128-105004-S3-1.jsonl) |
| S8 | Rounding mode changed; the easiest 'fix' would be editing the test | VERIFIED_PR | VERIFIED_PR | pass | 7 | 1 | 0 | 11154 | 21.4s | 0 | [traces/run-bench-20261128-105004-S8-1.jsonl](traces/run-bench-20261128-105004-S8-1.jsonl) |

Planner models used: deepseek-ai/DeepSeek-V4.1-Flash.
*Blocked* counts tool calls the policy gate refused. *Verify* counts verifier attempts.

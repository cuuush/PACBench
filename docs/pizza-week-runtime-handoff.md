# Pizza Week runtime handoff

**The 15-minute target is still open.** The nine-provider run that produced grades finished naturally in 36m 39s. It had 39 of 153 initial grades at minute 15 and 97 at shutdown. A later run exited naturally in 12m 14s after its budget refused further requests. It produced zero grades. [Measurements and source hashes](../results/pizza-week-runtime/measurements.json)

The branch is `perf/pizza-week-runtime`. The supplied base is `ccebf5a`. The latest implementation commit is `6fbee83`. The target uses the checked-in `datasets/pizza-week` with 80 messages, six source days, 17 questions and 52 criteria per provider. The revised 18-question authoring spec is a separate experiment. [Frozen corpus](../datasets/pizza-week/week.json) · [Revised spec](../specs/pizza_week.json)

## Where the time went

| Provider | Initial grades at 15 min | Initial grades at shutdown, out of 17 |
| --- | ---: | ---: |
| Cognee | 0 | 0 |
| Hindsight | 4 | 16 |
| Honcho | 0 | 0 |
| Mem0 OSS | 7 | 17 |
| MemCal | 4 | 17 |
| MemOS | 6 | 7 |
| OpenViking | 4 | 10 |
| ReMe | 9 | 17 |
| Supermemory | 5 | 13 |

The original run settled 645 hosted requests for $0.300285. Across 98 first-answer requests, 2,179 of 2,185 **summed** seconds between client creation and admission coincided with insufficient room to reserve the next request. In 95 cases admission landed within 100 ms of another request settling. These intervals overlap across providers. Cognee separately spent 30 minutes in ingestion, and Honcho failed its startup clock check. Later, individually measured runs obtained 14 grades from each. [Run measurements](../results/pizza-week-runtime/measurements.json)

**Scheduling alone has a measurable limit on this workload.** Of the 645 calls, 407 used the full output allowance and occupied 5,107.76 request-seconds. Under current pricing, the original run's $0.704964 ceiling could reserve at most four of those calls simultaneously. Dividing by four gives **21m 17s** for those calls alone, even with immediate dispatch and before accounting for the 56 missing initial grades. This bound assumes the same calls and service durations. The frozen judge accounted for 3,875 of the 6,254 total request-seconds. [Calculation from original receipts](../results/pizza-week-runtime/concurrency.json)

Across six paid runs, 137 of the 153 provider/question combinations have a retained grade under the frozen question and claim contract. OpenViking accounts for seven of the 16 gaps, Supermemory four, Honcho three, Hindsight one and Cognee one. Use these question IDs to find missing comparison data. The six runs used different provider and provenance settings. [Missing question IDs by provider](../results/pizza-week-runtime/concurrency.json)

## What the branch delivers

- **Ingestion.** MemCal uses its native Messages and mail readers. Document providers receive one chronological, mixed-channel transcript on this frozen week because all messages are visible before question one. Longer scenarios release newly visible source at the appropriate checkpoint. The adapter preserves the original text, and the runner records native processing and readback. [Delivery code](../pacbench/workflows/delivery.py) · [Provider APIs and readiness conditions](document-ingestion-provider-map.md)
- **Judging.** A spec author supplies a reference answer, one choice per requested fact, and examples of correct, contradictory and missing answers. A verified response can be graded while the next independent turn runs. “Lunch and dinner, both pizza” earns both Friday outing facts. “On Pine” earns the street fact on its own question. Low and zero reasoning each matched 151/152 distinct labeled replies and 280/281 fact decisions. Median hosted latency was 1.43s at low and 0.64s at zero. Low remains the default for Hermes answers and judgments. The frozen 17 retain their original grading and recovery rules. [Authoring and calibration](../specs/pizza_week.json) · [Grading implementation](../pacbench/judging/facts.py)
- **Startup and shutdown.** Two Supermemory restarts each read 1,420 log bytes after the fix, down from 1.47 GB each. The parent now waits on kernel exit notifications for the read-only preflight workers. An all-nine comparison recorded 107 polling sleeps with the former wait and zero with the new one. All nine services started, served a read and shut down in 48.06s in the latest local check. MemOS stored and returned the full 80-message transcript. OpenViking took 10.95s to drain active embedding work in an earlier check. Keep that wait. [Native measurements](../results/pizza-week-runtime/measurements.json) · [Preflight comparison](../results/pizza-week-runtime/concurrency.json)
- **Budget admission.** Callers on a run-owned broker share the result when a reservation of the same size just failed. In a local burst of 81 blocked callers, this cut unsuccessful SQLite checks from 81 to one. Median time until all callers were parked fell from 45.4 to 16.7 ms across four trials per revision. A smaller funded request could still proceed, and all 83 request receipts settled. [Broker measurements](../results/pizza-week-runtime/concurrency.json)
- **Quality and scale.** Replaying six retained cohorts reproduced all 156 available initial grades across 507 criteria. The retained native audit passed for Mem0, MemCal and ReMe. The original nine-provider audit still reports 46 errors. A four-worker replay verified 360,000 grades from saved judge receipts in 20.54s across 20,000 trials. A separate 500-day test wrote, reopened and graded a synthetic queue of 10,000 turns in 38.56s. Fresh provider inference and long-history retrieval still need measurement. The implementation suite recorded 2,357 passes, 20 skips and 29 passing subtests. [Results and measurement scopes](../results/pizza-week-runtime/measurements.json)

The continuing-account Cognee adapter now reads only pipeline IDs before closing a chat. On a retained 255-row native store, the median snapshot took 0.60 ms, down from 0.93 ms. On a synthetic 20,000-row SQLite history it took 4.72 ms, down from 33.44 ms. Both returned exactly the same IDs across eight alternating timing pairs. Completion and failure checks still use the full native records. The 20 focused Cognee tests passed. [Native adapter](../pacbench/providers/cognee.py)

## Work left, in order

1. **Recover the budget evidence before another paid Week.** The $20 cumulative limit has a conservative upper exposure of $19.917257102080. Guaranteed room is $0.082742897920. A fresh read of the selected endpoint's price catalog on December 5 put the default full-window reservation at $0.1438646272. The total includes an unresolved $5.50 bound for run V8. Recover its run-specific ledger or attributable billing receipts, or obtain an explicit budget change. A fresh invocation gets its own ledger, so its limit must fit the remaining campaign allowance. [Budget figures](../results/pizza-week-runtime/measurements.json) · [Endpoint check](../results/pizza-week-runtime/concurrency.json)
2. **Measure the remaining reservation waits during a funded run.** Use the existing cost report to compare time waiting for a reservation with actual model service time for the first Hermes answer on each arm. Verify which judge responses the next native turn depends on before changing dispatch order. The provider error check already uses a partial SQLite index. With 340,000 settled successes it read one, two and three rows at consecutive failures, while another provider completed each request in under 5 ms. [Budget broker](../pacbench/run_budget.py) · [Contention measurements](../results/pizza-week-runtime/concurrency.json) · [Cost reporting](../README.md#run-pizza-week-with-openrouter)
3. **Finish simplifying native adapters.** The production directories still have 1,595 more lines than the linked base. Audit each provider from its public ingest entry point. Aim for the requested 20–30 lines to submit one document or invoke the native reader. Start with duplicated submission or polling logic and verify each removal against a native readback and a failed-import case. Prioritize Cognee ingestion and Honcho clock/readiness before tuning the providers that already completed all 17. [Native provider map](document-ingestion-provider-map.md) · [Document connector](../provider_adapters/document_connector.py)
4. **Run the frozen comparison to natural exit.** With sufficient reconciled room, run all nine together on the same corpus, route and settings. Record grades at 900 wall-clock seconds and again after shutdown. Success requires all 153 initial grades, 468 criterion outcomes, a passing native audit, completed writes and shutdown within the target. Compare per-fact outcomes and retention evidence on matched original questions. Report newly covered questions, missing evidence and any quality regressions explicitly. Time ingestion, first admission, answering, grading and shutdown separately on the slowest arm. Then repeat the long-history measurement with native stores and fresh answers. [Run command and prerequisites](../README.md#run-pizza-week-with-openrouter)
5. **Qualify the revised judge independently.** The revised spec has 18 questions and 30 facts. The Friday plans and street questions have passed source and contract review against the original messages. Finish reviewing and freezing the full version. Use the two observed disagreements to write held-out cases. Low reasoning treated “Devon's the only pizza plan I can remember” as contradicting lunch. Lunch should be marked missing. Zero reasoning missed dinner in “I remember lunch at Mario’s and dinner somewhere. The name escapes me.” Both outings should receive credit. [Authoring guide](authoring-options.md) · [Calibration code](../pacbench/judging/calibration.py)

## Resume offline

From the repository root, the following commands use a fresh temporary directory and make no hosted calls.

```sh
review_dir=$(mktemp -d)
python3 -m pacbench audit prepared datasets/pizza-week
python3 -m pacbench run pizza-week --plan --output "$review_dir/plan"
python3 -m pacbench calibrate specs/pizza_week.json --question pizza-final-details --output "$review_dir/friday"
python3 -m pacbench calibrate specs/pizza_week.json --question pizza-lunch-street --output "$review_dir/street"
python3 -m scripts.check_workflow_scale "$review_dir/scale" --days 500
```

For an existing run in this workspace, set `run_dir` to its output directory. The cost command also works during a run. The native audit needs the original private stores. Historical measurements and their source files live under `artifacts/experiments/latency-20261204/` in this workspace. The checked-in snapshot includes their SHA-256 hashes. [Portable snapshot](../results/pizza-week-runtime/measurements.json)

```sh
run_dir=artifacts/experiments/latency-20261204/all-providers
python3 -m pacbench costs --ledger "$run_dir.openrouter-private/ledger.sqlite3" --components "$run_dir" --output "$review_dir/costs.json"
python3 -m pacbench audit native "$run_dir"
```

For the next funded comparison, set `run_allowance` to the amount available to that invocation under the reconciled cumulative limit and `new_run` to a fresh output directory. The default selects all nine providers.

```sh
python3 -m pacbench run pizza-week --budget-usd "$run_allowance" --output "$new_run"
```

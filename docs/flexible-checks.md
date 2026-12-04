# Assistant conversations

Put conversations under the weekday where they happen. Each has an `id`, a human-readable `time` and ordered `turns`. For a recall turn, write the public `prompt` and the shortest natural full-credit answer in `expect`. List the details the question asks for in `facts`. Older specs can use either field alone.

```json
{
  "id": "morning",
  "time": "9 am",
  "turns": [
    {"id": "plans", "prompt": "What pizza plans do I have tomorrow?",
     "expect": "Lunch with Maya and Leo, then dinner with Devon.",
     "facts": [{"id": "lunch", "fact": "Identifies the lunch outing.", "ask": "What does the reply say about lunch?",
                "yes": "mentions the lunch outing", "wrong": "rules out lunch", "missing": "no lunch plan given"},
               {"id": "dinner", "fact": "Identifies the evening outing.", "ask": "What does the reply say about dinner?",
                "yes": "mentions the dinner outing", "wrong": "rules out dinner", "missing": "no dinner plan given"}],
     "examples": [{"answer": "Lunch and dinner, both pizza.", "grades": ["yes", "yes"]}]},
    {"id": "lunch-street", "prompt": "What street is the lunch place on?",
     "expect": "Pine Street.",
     "facts": [{"id": "street", "fact": "The lunch place is on Pine Street.",
                "ask": "Which street does the reply name for lunch?",
                "yes": "Pine", "wrong": "a different street", "missing": "no lunch street given"}],
     "examples": [{"answer": "On Pine.", "grades": ["yes"]},
                  {"answer": "Oak Street.", "grades": ["wrong"]},
                  {"answer": "Mario's. I forget the street.", "grades": ["missing"]}]}
  ]
}
```

Run `python -m pacbench calibrate specs/pizza_week.json` to inspect every example and expected label offline. Add `--budget-usd AMOUNT` to test them through OpenRouter at low reasoning. Use `--reasoning none` to compare. Start with the reference answer in `expect`. For each requested detail, write one question about the reply and three possible readings. Include a short paraphrase, a plausible wrong value and an omission in the answer key.

Turns in the same conversation resume one actual Hermes session. A different conversation ID starts fresh while preserving the provider's memory. Reuse an ID on a later day to resume it. Each turn can override `time`; otherwise turns are two minutes apart. Planned story turns are distinct from omission-recovery follow-ups.

Preparation derives independently assessable criteria from each expectation, verifies them against available source and scripted user instructions, and reviews whether the public prompt fairly requests them. Expectations, scenes and private judging criteria never enter Hermes questions or source imports. Future source batches are ingested only when their native processing has completed by the simulated turn time.

Use `run --plan` to inspect each frozen question, fact ID, statement and source reference before starting providers. When authoring a fact, identify its person or event and specify whether it describes the original, proposed or agreed plan. Keep independently gradable details in separate facts.

For “Are we getting pizza?”, “Yep” answers the question in full. Ask “What day?” to check Friday. For “Are we getting pizza Friday?”, a plain “Yep” confirms the Friday plan.

Newly prepared recall questions with authored choices use `authored-fact-choices-v1`. The native judge sees the public question, its local date, the reference answer, the candidate reply and the options. One request returns one selection per field. The audit replays those selections from the recorded model response. A truncated or malformed selection leaves the turn ungraded. This protocol measures factual answer quality. Additional detail comes from explicit questions in the spec. Native session, source access and write evidence remain available in the run artifacts.

```python
from pacbench.judging.facts import grade_facts

facts = {"agreed": "Pizza is agreed."}
verdicts = grade_facts("Are we getting pizza?", "Yep.", facts, model, reference_answer="Yes.")
```

For supplied factual questions, `event-scoped-v7` uses one independent request to review both the drafted criteria and the supplied question. Both reviews must pass; the shared request and response are bound to the frozen contract. Generated questions and behavioral checks retain their existing review sequence. Corpus-wide realism review remains separate.

Keep `expect` to the facts being graded. Put background and traps in the source scenes: for a yes/no question, a correct yes/no need not retell a joke or explain every rejected option. Inspect the derived criteria before provider execution; an English scope limit can still be misread by the draft and review models.

When a list is complete, say so explicitly and check the derived claim preserves that meaning. “Maya is attending” cannot rule out an invented extra attendee. Spot-check the actual judge with a plausible wrong answer before scaling a new condition; keep that receipt separate from provider results.

Current-state questions can expose superseded plans, partial changes and declined reschedule proposals. Grade the final agreed state: an unresolved old/new alternative or an extra cancelled outing is incorrect. Clearly labeled history is fine, and a provider returning historical records is not itself a failure. Keep unrelated correct attributes independent when another detail is stale.

Use factual recall for the memory benchmark. Do not use an ambiguous cancellation plus a mandatory clarification as proof of memory quality. Separately, `kind: behavior` can grade an authored observable reply or clarification and gets no omission recovery. An acknowledgement does not prove a retained update or external calendar action. A later fresh conversation checks persistence. `trigger: clarification` sends its scripted reply only when the semantic judge identifies a clarification request; replies are not invented to rescue the agent. Use `depends_on` for later checks that require that reply. Contracts also bind conditional evidence dependencies, so an undelivered instruction cannot become assumed truth.

Use `requires: ["earlier-turn-id"]` when a later test assumes a public instruction was delivered, including across fresh sessions. Required IDs must be unique preceding turns. An acknowledged update is not proof of persistence; check it later through the provider in a fresh conversation. Undelivered or ungraded prerequisites skip dependent checks rather than inventing successful writes.

For Supermemory and OpenViking, a dependent fresh session also waits for the accepted native document/task to finish processing. This uses read-only status APIs and saved receipts, without flushing or resubmitting data. A simulated hour does not advance a real backend's queue. A failed or unavailable completion receipt leaves the dependent question ungraded. Native defaults and the daily budget still apply.

The frozen 17-question `pizza-week`, plain factual rubrics, behavioral turns and questions that can trigger a scripted clarification use the full diagnostic judge. Its date-scoped protocol assesses upcoming plans against the simulated question date. A malformed response can receive one recorded retry. Each diagnostic gets pass/fail. Missing script truth and execution errors leave the turn ungraded. An unavailable prerequisite skips its dependent turn.

[Omission recovery](followups.md) keeps its original policy: one combined question for silent implicit omissions, partial credit separately, and none for zero recall, incorrect details, explicit misses or admitted lookup failure. Tools, gateway cost windows, native provider work and actual session continuity remain logged. The explorer's **Criteria & judges** view shows the frozen criteria and decisions per answer.


Fresh-session checks that depend on an earlier assistant update use
`accepted-native-writes-v3`. Explicit writes and automatic conversation capture
are additive obligations. Supermemory must contain the exact native-cleaned user
and final assistant pair in the current conversation document, with indexing and
dreaming complete for that content. OpenViking binds both captured sides to
completed archive tasks. Honcho observes distinct contiguous native chunks for
both peers and causal representation queue receipts, plus actually scheduled
summaries and active workspace dreams. Accepted conclusions are verified
separately. Native transforms are recomputed during execution and audit.

Honcho retains its native accumulation delay. Future idle dreaming is deferred
and unclaimed; no clock is advanced to force it. Its native cleanup may remove
successful queue rows, so observed processing receipts are retained. If a needed
completion receipt disappeared before observation, readiness remains unproven;
facts, empty queues and model traces do not substitute for it. Earlier v1/v2
receipts retain their historical condition. These are availability-gated recall
trials; simulated question clocks are not measurements of wall-clock aging or a
response-time SLA.

Answer evidence diagnostics can be requested alongside the existing semantic judgment. They report whether captured prefetch or direct tool results contain evidence for each criterion, and separately assess factual assertions made beyond the criteria against the cited source excerpts. These are diagnostic observations and do not change claim scores or recovery. Source coverage is partial: missing support is unverifiable, and only direct contrary evidence supports a contradiction. Captured inputs record truncation and missing citations; provider background traces are not treated as visible to the answer. Availability alone does not establish whether the assistant used or ignored evidence. Malformed diagnostics remain ungraded without discarding an otherwise valid answer grade; older judgments remain unchanged.

### Offline review of incomplete diagnostics

`judge-diagnostic-isolation-v1` is an opt-in, format-only review for saved
responses with complete semantic fields followed by an unfinished diagnostic.
It accepts only missing closing containers in the final diagnostic, rejects
duplicate keys and damaged or incomplete semantic values, and replays the
existing verdicts through the original validator. It never repairs or credits
diagnostic evidence, calls a model, or changes the native judge protocol.

```sh
python -m pacbench.judge_format_review create \
  runs/pizza-month-local-20261105/reviews/judge-format-isolation-v1 \
  --source runs/pizza-month-local-20261105
python -m pacbench.judge_format_review audit \
  runs/pizza-month-local-20261105/reviews/judge-format-isolation-v1
```

Creation requires a new overlay directory. Review includes every saved judgment
and binds contracts, answers, model requests and original attempts. The audit
recomputes the review and rejects changed evidence. This recovers an existing
model verdict, not independent proof of answer correctness. Original summaries,
recovery attempts and source penalties remain unchanged; no new retention credit
is assigned. Unexecuted checks and provider ingestion failures are outside this
review and remain incomplete. New live judging conditions still require their
own correct/wrong-answer controls and cost authorization.

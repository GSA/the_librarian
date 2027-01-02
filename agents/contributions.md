# Context contribution and disposition

Use this private handoff contract to report **concrete contradictions** against Librarian claims and explicit **retrieval gaps** discovered during engineering, refinement, or code/cloud analysis to an authorized Librarian maintenance session. Keep instance-specific findings in the program's private workspace.

## When to submit (anti-noise boundary)

Coding and analysis agents should **not** submit open-ended summaries of whatever seems "important." Submit only when an objective trigger fires:

1. **Contradiction (`correction` / `conflict`)**: A specific claim in `the_librarian` (at an exact `locator` + `source_hash`) is contradicted by verified primary evidence from your work—such as pinned repository code (`service-a@<commit>:path#L10-L40`), live cloud configuration, or a newer authoritative upstream record. Always state the **relative authority** between the source and the Librarian record:
   - `implementation-diverges-from-spec`: Code or runtime is authoritative for *current operational behavior*, while normative business intent may still belong to the document (flags potential code defect or undocumented change).
   - `supersedes-stale-doc`: The contradicting source holds higher descriptive and normative authority (for example an approved newer change, policy, or intentional replacement).
   - `spec-supersedes-legacy-code`: The Librarian document is confirmed normative policy and the observed code is legacy/non-compliant drift.
   - `peer-conflict`: Comparable-authority sources disagree and require human/maintenance disposition.
2. **Explicit retrieval gap (`retrieval problem`)**: A verified system component, external feed, CMDB item, or business workflow encountered in code/tickets has zero qualified coverage in `the_librarian` (`absent-corpus`).

For a recurring question, call `match_cards(question)` first when available: a `matched` card is an operator-vetted answer whose quoted sources were just re-verified (still read and cite those sources with `get`); `stale` or `no_match` means search as usual. An accepted learning that proves to be a repeatable answer can be promoted by an operator with `python -m tools.review_events.cards propose --from-learning`.

Check `learnings(locator=...)` first when available so repeated runs do not submit duplicate unreviewed entries for the same claim and source.

## Contribution

Use one bounded block per contradiction or retrieval gap and keep task-only implementation choices on the originating task. Mark missing evidence as `unknown` or `not inspected`.

```markdown
### Context contribution: <task/run reference>:C1

- Kind: correction | conflict | retrieval problem
- Authority relation: implementation-diverges-from-spec | supersedes-stale-doc | spec-supersedes-legacy-code | peer-conflict | n/a (retrieval gap)
- Target and claim: <exact qualified piece locator/hash and quoted Librarian claim, or searched topic for a retrieval gap>
- Observed behavior and reuse: <what the contradicting source actually shows and why future agents need to know>
- Basis: observed | reported | working interpretation | unresolved
- Contradicting evidence: <repo@commit:path#line, cloud snapshot, collector receipt, or corpus receipt D..., author, observation date, and actual inspected scope>
- Affected context: <canonical destination or unknown; proposed versus confirmed>
- Limits and handling: <missing scope, conflicts and source restrictions>
- Origin: <ticket/Kata/run references, attributed contributor/role and date>
- Return route: <same task or explicitly authorized private destination;
  unavailable when none exists>
```

An agent whose MCP server has `--correction-writes` reports a concrete contradiction with `propose_correction`: the exact quoted `claim` and the `source_hash` that `get` returned, a pinned contradicting `source` (`code_commit` as `repo@<40-hex commit>:path#Lstart-Lend`, `cloud_runtime`, `collector_receipt`, `corpus_document` as `D…#anchor`, or `human_answer`), what you observed and when, and the `authority_relation` (`implementation-diverges-from-spec`, `supersedes-stale-doc`, `spec-supersedes-legacy-code` or `peer-conflict`). Check `contradictions(locator=...)` first; a repeat of an active report is not stored again. The report is an unverified `agent-contradiction` shown beside the claim; an operator promotes it into a durable claim correction, routes it to a work item, rejects it or retracts it. Do not use it for opinions or topics merely missing from the corpus.

Check `questions(locator=...)` before asking or guessing: an `open` question means a human has not decided, and an `answered` one carries the answer and who gave it. An agent whose MCP server has `--question-writes` files a question with `propose_question` (the claims as `{locator, claim, source_hash}` or pinned `code_commit`/`collector_receipt` references, the candidate `options`, any linked `ctr-…` ids and the `task_ref`) when `peer-conflict` sources or a business ambiguity block the task; a repeat over the same claims is not stored again. An operator answers, defers or withdraws it with `python -m tools.review_events.questions`; `answer` records the correction, closes linked peer conflicts and can declare supersession or propose a card. See [open questions](../docs/design/open-questions.md).

An agent whose MCP server has `--learning-writes` can record a retrieval gap (an explicit search that found no coverage) or a conflict it cannot pin to one claim directly with `record_learning` (`kind`: `retrieval_gap`, `conflict` or `correction_candidate`). That entry is an unverified, low-confidence `agent-learning` in the instance's learnings
store, not a registered submission: maintenance reviews it, answers with a disposition entry (`accepted`,
`superseded`, `rejected`, `retracted`) and, if it holds up, promotes it into `claim-corrections` or saves the narrative through the
steps below. Use the block for anything that needs a receipt or a handoff outside the instance.

Keep the task/run reference and local `C1`, `C2` correlation keys stable across agents. Preserve original submitted bytes and link corrections as new submissions.

## Authorized maintenance handoff

1. Return the contribution block or save it to an authorized private destination.
2. Transfer it to Librarian maintenance, preserve the received artifact, and register it through the catalog writer. On retries, match correlation and bytes to return the existing receipt or record a linked revision.
3. Acknowledge with the receipt reference and `pending review`, then verify the underlying evidence, handling, and scope.
4. Save supported narrative in its canonical home and record a scoped review event when substantive review is performed. Apply independent review to new evidence mappings and disputed corrections.
5. Refresh selected retrieval when affected and return the disposition below (or record `return pending` in intake tracking if the return route is unavailable).

## Disposition

```markdown
### Context disposition: <task/run reference>:C1

- Receipt: <actual receipt and private intake reference>
- Outcome: pending review | incorporated | already covered | deferred | rejected
- Reason and scope: <what was accepted or not, and why>
- Destinations: <canonical anchors, existing answer or none; actual review refs>
- Remaining work: <missing evidence/decision and revisit trigger, or none>
- Recorded by/date: <attributed maintenance actor and actual date>
- Retrieval: refreshed selected context | not selected | refresh blocked |
  no retrieval change
```

Outcome meanings:
- `incorporated`: supported update saved and checked in the corpus
- `already covered`: linked to an existing answer
- `deferred`: retained as pending with a revisit trigger
- `rejected`: unsupported or out of scope for the corpus


# Agentic Startup Kit — Project Spec

Dec 28, 2026 · @James

## Goal and problem

**Goal: delivery assurance.** Automate the checks that make sure the scope, schedule, and kickoff materials Startup Kit hands off are actually right for the engagement — not just quickly produced.

**The problem has two halves.** Extraction is AI-driven, but when it gets something wrong today, there’s no self-correction: the error goes straight through to a human reviewer to catch. Generation — turning approved facts into the schedule, decks, and Scope Baseline — is deterministic: the same template, filled in the same way, every time, so nothing in that step reads the contract and adjusts to it. That’s why the schedule (one rigid shape regardless of contract type) and the kickoff decks (the internal deck largely copy-pasted from the client one) are the weakest outputs today.

**Four agents close both gaps**, each tied to a measurable outcome:

| Agent | Stage | Measurable outcome |
| --- | --- | --- |
| Resolver | Extraction | Fewer extraction errors reaching a human reviewer (tracked as review rejections caused by bad extraction) |
| Baseline | Generation | Zero assembly-level errors shipped in the Scope Baseline (content dropped or misformatted after facts were already approved) |
| Schedule | Generation | Fewer schedule rework cycles, from a timeline that matches how the contract is actually structured |
| Deck | Generation | Less “needs rewrite” review feedback, from removing generic/boilerplate content before a reviewer sees it |

Each agent is expected to keep improving, not just hold steady: when a reviewer catches something an agent missed, that becomes a new check the agent applies automatically going forward.

## Program context: four-workflow AI-PMO transformation

This project (Startup Kit plus its Governance Platform bridge) is workflow 1 of a larger ask: an AI-driven PS/MS Delivery Org running four agentic workflows end to end.

| # | Workflow | Status |
| --- | --- | --- |
| 1 | Project start-up | This spec — Phase 1, in progress |
| 2 | Weekly governance digest (5 signals → at-risk/off-track portfolio digest) | Mostly the existing Governance Platform bridge (Phase 3) — see “Downstream integration” below |
| 3 | Weekly status report generation | Net new — see Agent spec: Weekly Status Report |
| 4 | Airtable dashboard reports | Net new — see Agent spec: Airtable Dashboard Sync |

**Decided:** workflow 2 launches on all 5 signals from the start, not a 3-then-2 fast-follow; workflow 3 ports the existing Gemini-tuned status-report prompt into this pipeline rather than leaving generation in Gemini; workflow 4 writes into an existing Airtable base (name/schema still to confirm). Workflow 3’s output is also workflow 2’s “last week’s status report” signal, so it has to exist before weekly governance can run on real data, not after.

## Architecture overview

Full diagrams (conceptual flow, generation-stage lanes, and the literal LangGraph node graph) are published here: [Proposed Agentic Architecture — Startup Kit](https://claude.ai/artifact/NiertEfxYte7Q6FycgcjHv).

**Shape of the graph:**

1. `upload → extract → validate` (unchanged today)
2. Validation routes clean drafts to `human_review`; flagged drafts go to **Resolver**, which retries extraction with the findings as targeted feedback (bounded, max 2 retries) before escalating to `human_review` with its own notes
3. On approval, `human_review` fans out into three independent branches, each running its own draft → critique loop (bounded, max 2 retries): **Baseline** (assemble → fact-check), **Schedule** (classify cadence → infer dependencies → draft → critique), **Deck** (differentiate audience → select emphasis → draft → genericness check)
4. All three branches join at `finalize`, which only runs once every branch reports approved

This fan-out/join structure is why the three generation-stage agents don’t block each other, and why a rework loop in one lane (say, the schedule needing a second pass) doesn’t stall the others.

## Proposed Agentic Architecture (LangGraph)

Full diagrams are also published as a standalone artifact (linked above); this section embeds the same three figures natively so they stay in sync with this doc.

### Conceptual flow

*Diagram: A bounded retry loop resolves extraction gaps before a human ever sees them (conceptual flow · upload → extraction → clean? → resolver/human review → generate)*

*Proposed flow: a new LangGraph decision + resolver step (outlined in orange) sits between extraction and human review; upload, human review and document generation are unchanged.*

### Generation-stage lanes

*Diagram: Baseline, schedule and deck generation each get their own draft and critique agent chain before output (generation-stage lanes · baseline, schedule, deck draft → critique loops)*

*Each lane adds its own draft → critique chain; a flagged draft loops back for another pass before reaching the human reviewer, same bounded-retry pattern as extraction. The baseline lane is shorter since it’s mainly a rendering step today — its value-add is the fact-check right after assembly.*

### Full LangGraph graph

*Diagram: The full LangGraph graph: extraction loop, one human review gate, a fan-out into three generation lanes joined at finalize, then a handoff to the downstream PMO Governance Platform (full LangGraph graph · every node, every edge, including the governance-platform bridge)*

*Orange = new agent nodes (resolver, all three generation lanes, and the governance handoff). Plain outline = unchanged logic now wrapped inside the graph (upload, extract, validate, human\_review, finalize). `finalize` has three incoming edges, so LangGraph treats it as a join: it only runs once all three lanes report “approved”. `export_to_governance` seeds a separate PMO Governance Platform’s `baseline.db` — that platform is currently a working prototype, not yet completed or deployed, so this bridge is a later phase, not a quick wire-up — so that once it’s ready, delivery monitoring can start from day one instead of a second manual baseline upload.*

## Agent spec: Resolver

**Stage:** extraction, between `validate` and `human_review`.

**Input:** the current extraction draft, plus the validation findings that flagged it (field, expected vs. found, severity).

**Behavior:** re-runs extraction with the specific findings fed back in as targeted correction, rather than a blind retry. Bounded to `MAX_EXTRACTION_RETRIES = 2`. On the 3rd flagged pass, stops retrying and escalates to `human_review` with a summary of what it tried and why it’s still flagged, so the reviewer starts from the agent’s notes instead of a blank slate. **Open design question, per the real system’s own standard (investigate before building — see `HTL-55`/`HTL-68` in the consolidated requirements spec):** the real pipeline doesn’t retry extraction today — it runs one deterministic reconciliation pass (`src/llm/validation.py`’s `VAL-01`–`VAL-11`) and ships straight to one human correction step (Fact Review). Before building this retry loop, confirm there’s a real, demonstrated case where re-prompting the LLM with validation findings fixes something reconciliation plus a human edit don’t already handle — the same test `HTL-55` applied to `problem_statement` before deciding a two-pass chain wasn’t needed there.

**Graph nodes** (`startup_kit_langgraph_sketch.py`): `resolver_node`, `resolver_router` (`retry` → back to `extract`, `escalate` → `human_review`).

**Real-code hookup:** the real extraction validation layer, `src/llm/validation.py` (`ValidationReport`, invariants `VAL-01`–`VAL-11`), which runs after `BaselineAggregator` and before any document is generated, and the real human correction checkpoint, Fact Review (`src/review_ui/app.py`, the `ReviewStorage` interface in `src/core/interfaces.py`, `HTL-01`–`HTL-15`).

**Acceptance criteria:**

- Given a flagged extraction with findings on N fields, a retry pass changes only those N fields (no unrelated drift)
- After `MAX_EXTRACTION_RETRIES` exhausted, the run reaches `human_review`/Fact Review with non-empty reviewer notes, never silently
- Before this ships: a real, live-tested case (not a hypothetical) where re-prompting with validation findings fixes something the existing `VAL-01`–`VAL-11` reconciliation and a human Fact Review correction don’t already resolve
- Regression: on the existing oracle suite, resolver-assisted runs have an equal or lower rate of validation `error`/`warning` findings reaching Fact Review than the current no-retry baseline

## Agent spec: Baseline

**Stage:** generation, one of three parallel branches off `start_generation`.

**Input:** the approved facts (post `human_review`).

**Behavior:** assembles the Scope Baseline (.docx) from the approved facts, then fact-checks the assembled document against those same facts — catching content dropped or misformatted during assembly, which is distinct from an extraction error (the facts were already approved by this point). Bounded to `MAX_GENERATION_RETRIES = 2`; shorter than the other two lanes since today this is mainly a rendering step — the value-add is the fact-check immediately after assembly, not new judgment about what to include.

**Graph nodes:** `assemble_baseline_node`, `baseline_critique_node`, `baseline_critique_router` (`rework` → back to `assemble_baseline`, `approved` → `finalize`).

**Real-code hookup:** the real Scope Baseline generator (`HTL-108`): a deterministic, contract-type-selected (Fixed Bid or Time and Materials — exactly one variant per run) `.docx` builder reusing already-extracted baseline fields across its 5 fixed tables (Scope Baseline Summary, Change Decision Matrix, Decision Rules & Commercial Controls, Classification Guide, Practical Example Decisions).

**Acceptance criteria:**

- Every approved fact that should appear in the Scope Baseline is present and correctly formatted in the assembled document, verified field-by-field against the approved-facts set
- A deliberately corrupted assembly (a dropped section, a misformatted field) is caught by the critique step in internal testing before this ships
- Regression: zero assembly-level errors on the existing oracle suite’s Scope Baseline outputs
- Generates exactly one contract-type variant (Fixed Bid or T&M) per run, never both, per `HTL-108`’s confirmed scope

## Agent spec: Schedule

**Stage:** generation, one of three parallel branches off `start_generation`.

**Input:** the approved facts (post `human_review`), specifically the contract type and the workstreams/deliverables it defines.

**Behavior:** classifies the contract’s cadence (Programmatic/sprint-based, Fixed Bid/milestone-based, or T&M/phased), infers real — non-sequential — dependencies between workstreams, drafts the schedule, then critiques its own draft for the specific failure modes seen today: zero parallelism, a milestone count that doesn’t match the contract, or a fixed date stated on a Programmatic contract where none was required. Bounded to `MAX_GENERATION_RETRIES = 2`. Honors the existing SOW-drafting rule: don’t state a week or date unless the customer has to deliver something by it.

**Graph nodes:** `classify_cadence_node → infer_dependencies_node → draft_schedule_node → schedule_critique_node`, `schedule_critique_router` (`rework` → back to `draft_schedule_node`, `approved` → `finalize`).

**Real-code hookup:** the real Project Delivery Workbook builder, `src/generators/pmo_workbook/` (`workstreams.py`, `task_library.py`, `mapping.py`, `rows.py`, `builder.py`, `writer.py`, `styles.py`), specifically `build_workbook_model(baseline, today, start_date)`.

**Acceptance criteria:**

- Given a Programmatic (sprint-based) SOW, the drafted schedule shows parallel workstreams and states no fixed date the customer isn’t required to meet
- Given a Fixed Bid SOW, milestone count in the schedule matches the milestone count in the approved facts
- Self-critique catches at least the three named failure modes above in internal testing before this ships
- Regression: fewer schedule rework cycles on the existing oracle suite than the current fixed-template baseline

## Agent spec: Deck

**Stage:** generation, one of three parallel branches off `start_generation`.

**Input:** the approved facts (post `human_review`).

**Behavior:** generates both the Client Kickoff Deck and the PS Governance Kickoff deck (the real deck that replaced the Talent Onboarding Deck, `HTL-72`) separately from the same baseline, rather than one deck’s content being lifted wholesale from the other. Differentiates by audience, selects what’s distinctive enough per-engagement to earn a slide/bullet/omission, drafts both decks, then checks its own draft for (a) generic or boilerplate text not tied to an extracted fact, (b) a day-count, deadline, or other numeric claim that doesn’t match a real extracted fact — the exact fabrication pattern found and re-found in `HTL-106`/`HTL-107` — and (c) text or layout overflow, the recurring failure class `HTL-48`/`HTL-97`/`HTL-105` fixed by hand across many rounds. Bounded to `MAX_GENERATION_RETRIES = 2`.

**Graph nodes:** `differentiate_audience_node → select_emphasis_node → draft_decks_node → genericness_check_node`, `genericness_check_router` (`rework` → back to `draft_decks_node`, `approved` → `finalize`).

**Real-code hookup:** the real deck generators, `client_deck` (`OUT-14`) and `governance_deck` (`src/generators/governance_deck/`, `HTL-72`), sharing `deck_header.py` and the deterministic text-fit engine `fit.py` (`HTL-48`).

**Acceptance criteria:**

- PS Governance Kickoff deck content is generated, not copied, from the approved facts — no shared object graph with the Client Kickoff Deck
- A sample of generated slides shows content traceable to a specific extracted fact, not generic boilerplate, for both decks
- Self-critique flags boilerplate/generic phrasing not tied to an extracted fact in internal testing before this ships
- Self-critique flags any day-count, deadline, or numeric claim that doesn’t match a real extracted fact, checked against that specific fact’s own category rather than a flattened union of all day-counts — the fix `HTL-106` had to make after a category-blind first pass let a conflation through
- Self-critique flags text/layout overflow before it reaches a reviewer, with a regression test per deliverable per `HTL-76`’s standing principle (a fix isn’t done until a test exists that would have caught it)
- Regression: less “needs rewrite” review feedback on the existing oracle suite’s decks than the current baseline

## Agent spec: Weekly Status Report

**Stage:** ongoing, weekly — runs on a schedule against a live engagement, not part of the kickoff graph above. Its own pipeline (new).

**Input:** the engagement’s current project plan, RAID log, and budget/financial facts — the same facts the Governance Platform’s forensic tools already read — plus whatever inputs the existing Gemini-tuned prompt expects.

**Behavior:** drafts the weekly status report, porting the judgment already tuned in Gemini into this pipeline rather than rebuilding it from scratch, then self-critiques against the same failure modes that tuning was built to avoid. Its approved output becomes the Governance Platform’s “last week’s status report” signal (see Downstream integration above), so it has to run before that week’s governance digest, not after.

**Graph nodes (new pipeline — name TBD):** `draft_status_report_node → status_report_critique_node`, a critique router (`rework` → back to draft, `approved` → hands off to the governance digest).

**Real-code hookup (placeholder):** `[[MODULE: the existing Gemini-tuned status-report prompt/logic — needs to be obtained and ported]]`.

**Acceptance criteria:**

- Drafted report matches the quality bar of the existing Gemini-tuned output on a sample of past engagements
- Report is available before the weekly governance digest runs for that engagement
- Self-critique catches the same failure modes the Gemini tuning was built to avoid

## Agent spec: Airtable Dashboard Sync

**Stage:** ongoing, weekly — runs after the governance digest (and the status report that feeds it) are ready for an engagement.

**Input:** the governance digest’s at-risk/off-track signals per engagement, plus that week’s status report.

**Behavior:** writes the week’s results into the existing Airtable base so the portfolio view there stays current without manual entry. No new judgment — a mapping and sync step, not a drafting one.

**Graph nodes (new pipeline — name TBD):** `map_digest_to_airtable_node → write_airtable_node`.

**Real-code hookup (placeholder):** `[[MODULE: Airtable API client]]`, `[[MODULE: the target base/table — needs its id and schema]]`.

**Acceptance criteria:**

- Every engagement in that week’s governance digest has a corresponding, correctly-mapped row/update in Airtable
- A failed write is retried or surfaced, never silently dropped

## State schema

Defined as `RunState(BaseModel)` in `startup_kit_langgraph_sketch.py`. Key fields by stage:

| Stage | Fields |
| --- | --- |
| Run identity | `run_id`, `source_files` |
| Extraction | `baseline`, `validation_findings`, `retry_count`, `reviewer_notes` |
| Human gate | `human_decision` (`approved` \| `rejected`) |
| Baseline lane | `baseline_draft`, `baseline_critique_notes`, `baseline_retry_count`, `baseline_approved` |
| Schedule lane | `schedule_draft`, `schedule_critique_notes`, `schedule_retry_count`, `schedule_approved` |
| Deck lane | `deck_draft`, `deck_critique_notes`, `deck_retry_count`, `deck_approved` |
| Output | `documents` |

Constants: `MAX_EXTRACTION_RETRIES = 2`, `MAX_GENERATION_RETRIES = 2` (shared across all three generation lanes).

**Checkpointer:** the sketch uses `MemorySaver` as a stand-in. Production needs a Firestore-backed checkpointer so a pending `human_review` interrupt survives a Cloud Run restart — `[[MODULE: Firestore-backed LangGraph checkpointer — does not yet exist, needs to be built]]`.

Pydantic adds runtime validation here, with two caveats: validation mainly fires on the graph’s initial input, not on every node’s partial return mid-run, and the graph’s final output is a plain dict, not a `RunState` instance. Separately, Pydantic is also how `langchain-anthropic` defines structured output (`ChatAnthropic.with_structured_output(SomeModel)`), so this modeling style carries over cleanly if a node ends up calling Claude directly for a structured extraction or critique result.

## Testing approach

Follows the agentify-then-migrate sequencing principle: validate agent logic on current Cloud Run infrastructure against the existing oracle/regression suite before any infrastructure change, so agent-logic bugs and deployment-migration bugs stay isolated from each other.

1. **Unit tests per node** — each node function (`resolver_node`, `assemble_baseline_node`, `classify_cadence_node`, etc.) tested in isolation against fixed input state, asserting the output state fields it’s responsible for
2. **Router tests** — each conditional-edge router (`resolver_router`, `baseline_critique_router`, `schedule_critique_router`, `genericness_check_router`) tested against both branches of its decision
3. **Regression against the oracle suite** — run full graphs end-to-end against the existing SOW examples used to validate today’s deterministic output; compare agent-assisted output to the current baseline on the four measurable outcomes (resolver, baseline, schedule, deck)
4. **Retry-bound tests** — confirm every lane actually stops retrying at `MAX_EXTRACTION_RETRIES` / `MAX_GENERATION_RETRIES` and escalates/ships rather than looping indefinitely
5. **Interrupt/resume tests** — confirm a run paused at `human_review` resumes correctly with the reviewer’s decision, including after a simulated restart (once the Firestore checkpointer exists)

## Deployment plan

**Phase 1 — current infrastructure, no migration.** Build and ship the four agents on the existing Cloud Run service (`startup-kit-app`, `us-east1`, `toptal-delivery-apps`), behind a flag, running alongside today’s deterministic path so outputs can be compared side by side before cutting over. Requires the Firestore-backed checkpointer (state schema section) so a paused `human_review` interrupt survives a Cloud Run restart.

**Phase 2 — platform choice, revisited later.** Once the four measurable outcomes show real improvement on current infrastructure, reassess Vertex AI Agent Engine as a separate decision — it’s framework-agnostic but gives LangGraph “full integration”: managed runtime/scaling, Cloud Trace/Logging built in, Sessions + Memory Bank as managed services, VPC-SC/CMEK, and an isolated code-execution sandbox. Deliberately not bundled with Phase 1, so agent-logic bugs and infra-migration bugs stay isolated from each other.

**Phase 3 — bridge to the PMO Governance Platform.** Once Phase 1’s four agents are proven, add the `export_to_governance` step so Startup Kit’s approved baseline, schedule, and SOW facts seed that platform’s `baseline.db` directly — persisting past kickoff and feeding its delivery-monitoring and escalation pipeline for the life of the engagement, instead of a second manual baseline upload. Decided: finishing the Governance Platform prototype is in scope for this phase — "finish the prototype, then wire it," not two separate efforts owned by two separate teams. Phase 3 therefore covers both: completing whatever the prototype still needs to run in production, and then building export\_to\_governance against it, including resolving the baseline\_milestones date-nullability tension (see the integration section above). Its scope has grown again: the weekly governance digest now needs all 5 signals from day one, so this phase also covers building the two missing ones — Slack activity and call-transcript ingestion — not just closing the prototype’s existing gaps (the punch list in Open items).

**Phase 4 — Weekly Status Report agent.** Build the new pipeline that ports the existing Gemini-tuned status-report prompt into this system (Agent spec: Weekly Status Report). Sequenced before Phase 3’s weekly digest goes live on real data, since the digest’s “last week’s status report” signal is this agent’s output.

**Phase 5 — Airtable Dashboard Sync.** Once Phases 3 and 4 are both producing real weekly output, add the sync step that writes the governance digest and status report into the existing Airtable base (Agent spec: Airtable Dashboard Sync).

## Measurable outcomes to instrument

Baseline each of these against current (pre-agent) numbers before Phase 1 ships, so there’s real before/after data rather than a sense that it’s better:

| Agent | Metric | How to capture it |
| --- | --- | --- |
| Resolver | Review rejections caused by bad extraction | Tag human-review rejections by cause today, before any agent exists, to get a true baseline rate |
| Baseline | Assembly-level errors shipped in the Scope Baseline | Count post-ship corrections traceable to assembly (not extraction) |
| Schedule | Schedule rework cycles per engagement | Count review-to-redraft cycles on the schedule specifically |
| Deck | “Needs rewrite” review feedback on decks | Tag reviewer feedback by whether it flags generic/boilerplate content |

These four numbers are also the ones named in the message already sent to Lori — keep this doc and that message consistent if either changes.

## Downstream integration: PMO Governance Platform bridge

Startup Kit should serve as the front door to a separate project — a PMO Delivery Governance & Risk Intelligence Platform (LangGraph ReAct agent, SQLite-persisted baseline, a forensic tool suite, a signal lifecycle state machine, HIL executive escalation) — that is currently a working prototype, not yet completed or deployed. Today that platform’s Stage 1 (`baseline_pipeline.py`) expects someone to hand it a baseline workbook (e.g. `Acme_Health_Baseline_Report.xlsx`) separately from whatever produced the SOW’s scope, schedule, and facts. Startup Kit already produces exactly that data at kickoff — so instead of a second manual baseline entry, a new `export_to_governance` graph step (wired after `finalize`) seeds that platform’s `baseline.db` directly. Startup Kit’s approved facts then persist and feed that platform’s Stage 2 delivery-monitoring and escalation pipeline for the rest of the engagement.

Financial data is intentionally excluded from `export_to_governance` — it is out of scope for Startup Kit’s handoff entirely. The Governance Platform’s baseline and ongoing financial figures are instead sourced through a live Maestro agentic workflow API call, kept wholly separate from anything Startup Kit produces.

The weekly governance digest (workflow 2) needs five signals: budget, current project plan, current RAID log, last week’s status report, and the past 7 days of Slack activity and call transcripts. Three already have a tool in the Governance Platform’s forensic suite — `query_baseline_contract_metrics` (budget), `calculate_schedule_variance` (project plan), `check_active_risks_and_issues` (RAID log). The fifth, last week’s status report, is covered by the Weekly Status Report agent below rather than by this platform’s own tooling. The remaining two — Slack activity and call transcripts — have no ingestion today and need new tools; that work is now part of Phase 3 (see Deployment plan), since the digest launches on all 5 signals from the start rather than as a fast-follow.

**Field mapping** (Startup Kit’s `RunState` → the Governance Platform’s SQLite schema):

| Governance table | Column(s) | Sourced from |
| --- | --- | --- |
| `project_baseline` | `project_id`, `client`, `delivery_lead` | `state.baseline` |
| `project_baseline` | `overall_health` | Set to `GREEN` at handoff — no signals exist yet |
| `project_baseline` | `milestone_summary`, `staffing_summary`, `scope_summary`, `sentiment_summary`, `risks_summary`, `decisions_summary` | Narrative rollups generated from `state.baseline` + `state.schedule_draft` + `state.deck_draft` |
| `baseline_milestones` | one row per workstream: `milestone_id`, `milestone_name`, `phase`, `deliverables`, `success_criteria` | `state.schedule_draft` |
| `baseline_milestones` | `baseline_start_date`, `baseline_target_date` | See open tension below |
| `baseline_financials` | one row per metric: `metric_name`, `metric_value`, `unit_format` | Not sourced from Startup Kit — see the Maestro financial feed note below; `export_to_governance` writes no rows to this table |

**Financial data and the RAID/scope gap (open, needs resolution):** financial baseline and ongoing actuals reach the Governance Platform exclusively through a live Maestro agentic workflow API call — never through `export_to_governance`, never stored in a Startup Kit-produced file. Separately, two structural gaps surfaced while reviewing a real Governance Platform input (`Acme_Health_Baseline_Report.xlsx`): RunState has no RAID fields today, so there is no `baseline_raid` table in the mapping above — Startup Kit doesn’t yet capture risk data in a structured form, only as prose. And scope only reaches Governance as a narrative `scope_summary` rollup, not a structured Scope Baseline table the way milestones already are. Both need a decision before a `baseline_raid` table (or a structured scope table) can be added to the mapping above.

**Open tension (unresolved, needs a decision before this ships):** the Governance Platform’s `baseline_milestones` table requires `baseline_start_date` and `baseline_target_date` as `DATE NOT NULL`. The Schedule agent (above) deliberately avoids stating a fixed date on a contract where the customer isn’t required to hit one — the existing SOW-drafting rule this project already follows. These two requirements conflict as written. Most likely resolution: relax the Governance Platform’s schema to accept a null/inferred date rather than having Startup Kit invent dates it shouldn’t state — but that’s a change to the *other* project, not this one, and needs sign-off there.

**Sequencing:** this bridge is its own phase, added only after the four generation agents are proven (see Deployment plan) — it’s an integration with a separate system that is itself still a prototype needing further work, so it carries its own risk on top of this project’s, and shouldn’t be bundled with agentifying extraction/generation or treated as a quick wire-up.

**Graph node:** `export_to_governance_node` in `startup_kit_langgraph_sketch.py`, wired `finalize → export_to_governance → END`.

## Open items

- [ ] Fill in the real-code hookup placeholders in each agent spec once wired into the live repo (resolver, baseline, schedule, deck modules; the Firestore checkpointer doesn’t exist yet and needs to be built)
- [ ] Capture true pre-agent baseline numbers for all four measurable outcomes before Phase 1 ships
- [ ] Decide whether the Governance Deck’s `copy.deepcopy`-from-Client-Deck pattern gets removed as part of the Deck agent work or handled separately
- [ ] Confirm oracle/regression suite coverage is sufficient for all four agents, not just today’s deterministic paths
- [ ] Revisit Vertex AI Agent Engine migration (Phase 2) only after Phase 1 outcomes are proven
- [ ] Resolve the `baseline_milestones` date-nullability conflict between the Schedule agent’s no-fixed-dates rule and the PMO Governance Platform’s `DATE NOT NULL` columns
- [ ] Build `map_baseline_to_governance_schema()` and `seed_governance_baseline()` (currently TODO placeholders in the sketch)
- [ ] Decided: finishing the Governance Platform prototype is in scope for Phase 3 — “finish the prototype, then wire it.” Governing principle: everything must be auditable — a stored change history, not just a current value. Punch list so far (growing as more gaps are confirmed):
  1. operational\_routing\_node and governance\_board\_routing\_node are stubs — they feed into “Headless State Compiled” but take no real action (no notification, assignment, or tracking at those tiers). Only the EXECUTIVE tier has a working end-to-end path today (the HIL interrupt\_before / resume\_executive\_escalation approve-or-reject cycle). OPERATIONAL and GOVERNANCE\_BOARD escalations currently route correctly but then go nowhere — comparatively mechanical to fix
  2. The core RAG-grounded step — using fetch\_previous\_signal\_history’s retrieved precedent to decide what to escalate to and what action to take based on what’s actually wrong, not just a tier label — is weak. Today the agent retrieves precedent but the escalate-and-act decision doesn’t translate that retrieval into a concrete, specific action; this is the harder problem, not just the routing plumbing in item 1
  3. baseline.db itself (SQLite, SqliteSaver checkpointing, GCS-FUSE-mirrored for Cloud Run) has the same durability problem Startup Kit’s own state schema avoided by moving off a local/in-memory checkpointer — a local SQLite file doesn’t survive a Cloud Run instance restart or scale beyond one instance, and SQLite over GCS FUSE is a known-fragile combination for concurrent writes. SQLite is relational (foreign keys, cascading deletes, multi-column indexes), and this schema genuinely uses that, so the fix is Cloud SQL (managed Postgres/MySQL) — relational, Cloud-Run-safe, and close to a lift-and-shift of the existing DDL — not Firestore, which is document-based and would mean redesigning the schema rather than relocating it
  4. data/thresholds.yaml (the per-contract-profile severity thresholds) moves into Cloud SQL alongside baseline.db rather than staying a file — per the auditability principle, threshold changes need a change history (who changed which metric’s threshold/severity, when, and why), which a file in GCS can’t give without building versioning on top of it anyway. A thresholds\_profile table (with a thresholds\_change\_log, append-only) gets this for free from the same database move already underway in item 3
- [ ] Confirm with the Governance Platform’s owner/maintainer whether a schema change there is in scope, or Startup Kit must always supply a date
- [ ] Build Slack ingestion for the weekly governance digest (past 7 days of channel/thread activity per engagement) — no existing tool covers this; needs a new forensic-tool-suite entry
- [ ] Build call-transcript ingestion for the weekly governance digest (past 7 days) — check whether an existing meeting/call-transcript source can supply this per engagement before building a bespoke one
- [ ] Get the existing Gemini-tuned status-report prompt/logic so it can be ported into the new Weekly Status Report agent (Workflow 3), rather than rebuilding its judgment from scratch
- [ ] Confirm which Airtable base/table the Dashboard Sync agent (Workflow 4) writes into, and its existing schema
- [ ] Decide the exact handoff shape between the Weekly Status Report agent’s output and the governance digest’s “last week’s status report” signal (same-pipeline pass-through vs. a stored artifact the digest reads)
- [ ] Confirm a real, demonstrated gap exists before building Resolver’s extraction-retry loop — the real pipeline today uses deterministic validation (`VAL-01`–`VAL-11`) plus one human correction step, not iterative extraction retries, per `HTL-55`/`HTL-68`’s investigate-before-build standard Reconcile this spec’s `RunState` state schema against the real `StartupKitBaseline`/`ReviewRun`/`ReviewRunSummary` models and the real `ReviewStorage` interface (`src/core/interfaces.py`), rather than inventing a parallel state model Wire each generation agent’s critique-loop acceptance criteria to the real, hard-won failure modes the consolidated spec already documents (fabricated numbers, text/layout overflow, silent regressions) rather than generic placeholders
  - [ ] Decide where RAID log data originates in Startup Kit’s RunState — no RAID fields exist today, but the Governance Platform’s weekly digest and a baseline\_raid table both expect one
  - [ ] Scope currently only reaches Governance as a narrative scope\_summary rollup — decide whether a structured Scope Baseline table is needed, the same way milestones already has one
  - [ ] Specify the Maestro agentic workflow API contract for financial baseline + ongoing actuals — this replaces baseline\_financials as an export\_to\_governance responsibility entirely
- [ ] Reconcile the RAID log open item above against your boss’s AI-Driven PMO framework sheet: Agent 1 (“Project Start-Up”) already lists an Initial RAID Log as a named output alongside the Initial Project Plan and Client Kick-Off Deck — this may resolve the “no RAID field in RunState” gap rather than leave it as an open decision, pending confirmation
- [ ] Confirm whether “Weekly Governance Flagging” (Agent 2 in the boss’s framework — a hygiene/drift digest over last week’s status report, RAID log, Project Plan, call transcripts, and Slack activity, producing an Exception Digest of 5 qualitative signals with verbatim receipts, posted to #ps-ms-delivery-triage) is the same system as this spec’s Governance Platform (RAG-scored, tiered routing on structured signals), a separate upstream layer feeding it, or needs reconciling — as written these are two different kinds of system, not one
- [ ] Confirm whether Startup Kit needs the pricing worksheet as an input, since the boss’s Agent 1 gate has the Delivery Lead validate “scope, dates, and margin” before kickoff — margin implies some financial input reaches Startup Kit even though export\_to\_governance still carries none onward
- [ ] Confirmed: none of the Maestro packages this architecture depends on — a weekly governance hygiene digest, a financial billables rollup, and Slack/Calendar capability adapters — exist in Maestro’s catalog today. These are net-new packages to build (Hub skill + Spoke skills + Package Builder), not existing integrations to route calls through.
- [ ] Boss’s stated timeline for the 4-agent PMO framework (confirmed mapping: Workflow 1 = Agent 1 Project Start-Up, Workflow 2 = Agent 2 Weekly Governance Flagging, Workflow 3 = Agent 3 Weekly Status Report; Agent 4 Weekly Portfolio Reporting already Live): Workflows 1 and 3 by end of January 2027; Workflow 2 by end of February 2027 — boss noted “a lot of process change necessary to make Workflow 2 work,” consistent with the still-unresolved Agent 2 reconciliation gap (text/pattern-drift hygiene digest vs. our RAG-scored/tiered-routing Governance Platform). Everything by end of Q1 2027.

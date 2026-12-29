# Agentic Startup Kit — Consolidated Spec

Dec 28, 2026 · @James

This doc tracks the LangGraph agent layer (Resolver/Baseline/Schedule/Deck plus Weekly Status Report and Airtable Dashboard Sync) as it gets built, the same way [PMO\_Startup\_Kit\_Consolidated\_Spec.md](https://claude.ai/) tracks the already-shipped Startup Kit generator: one stable ID per requirement, a Status and a Test for each, and an append-only appendix log of what actually happened during the build. The [Agentic Startup Kit — Project Spec](https://claude.ai/code/artifact/793d1011-2d9e-4dd4-a8ef-7b28e1b21818) stays the architecture/design-rationale doc — behavior, graph nodes, real-code hookups. This doc is where that design turns into tracked, testable requirements as implementation proceeds.

## How this spec works

Four rules, carried over directly from the real generator’s own consolidated spec:

1. **Stable IDs, not prose descriptions.** Every tracked requirement gets an ID (`RES-01`, `DCK-04`, …) that gets referenced forever after — in code, in commit messages, in later appendix entries — instead of re-describing the behavior each time. Prefix per agent: `RES-*` Resolver, `BAS-*` Baseline, `SCH-*` Schedule, `DCK-*` Deck, `WSR-*` Weekly Status Report, `ADS-*` Airtable Dashboard Sync. (Assumption: per-agent prefixes rather than one shared series, mirroring how the real spec splits `VAL-*`/`MAP-*`/`DECK-*` by subsystem — flag it if a single series is preferred instead.)
2. **Status is one of four values:** `New` (designed, not yet built), `Pending` (an open question to resolve before building — see `RES-03` below), `Done` (built and tested), `Standing` (a rule that applies continuously, not a one-time build item).
3. **A requirement isn’t `Done` until its Test passes** and, if it was closing a real bug, until a regression test exists that would have caught the original defect — the real spec’s `HTL-76` standing principle, carried over here.
4. **Don’t add complexity without a demonstrated gap.** `RES-03` is written as `Pending`, not `New`, for exactly this reason: the real system’s own history (`HTL-55`/`HTL-68`/`HTL-73`) found that live-testing the simple version first, before reaching for more architecture, usually settles the question. Any future requirement here that proposes new complexity should default to `Pending` until that test has actually been run.
5. **Capture a real baseline test run before implementation starts, not just after.** For any implementation prompt touching existing/shared code, ask for (or have the agent run) the full test suite on the base commit first, before changes land — so “is this failure pre-existing” is answered by comparison to a captured baseline, not reconstructed after the fact via `git stash`/checkout. Learned the hard way on `RES-05`: the full-suite run came after the change, requiring a retroactive stash to confirm 2 unrelated `test_out_14.py` failures were pre-existing rather than introduced.

**Append-only appendix.** As the build happens, real incidents (a bug, a failed test run, a design decision reversed) get logged chronologically in the Appendix section, each entry tied to the requirement ID(s) it affects and the date. Entries are never edited after the fact — a correction is a new entry that references the old one by date, the same discipline the real spec’s `QA-11` applies to itself.

**Relationship to the other two docs.** The [Project Spec](https://claude.ai/code/artifact/793d1011-2d9e-4dd4-a8ef-7b28e1b21818) holds the architecture (graph shape, behavior, real-code hookups) and isn’t duplicated here. `PMO_Startup_Kit_Consolidated_Spec.md` remains ground truth for the already-shipped generator and is never edited by this effort, the same way it already says agents never modify anything under `spec/`.

## Repo & branching setup

Same repo, new branch — not a new clone or a separate repo. The agent layer calls into code that already exists (`ValidationReport`, `build_workbook_model`, `fit.py`, the deck generators); splitting it out means either duplicating that code or wiring a cross-repo dependency for no benefit.

1. **Branch off `main`.** `feature/agentic-layer` (or `langgraph-agents`) — one feature branch, not a new clone.
2. **New top-level package, existing modules untouched.** Create `src/agentic/` (or `src/langgraph_pipeline/`) for the LangGraph graph, nodes and prompts. Don’t edit `src/generators/*` or `src/llm/validation.py` in place — the agent layer imports and calls them, it doesn’t modify their contract.
3. **Add a feature-flagged entrypoint.** A new CLI flag (`--agentic`) or a parallel entrypoint script, rather than replacing the current `upload → extract → validate → generate` path. Keeps the deterministic pipeline shippable in production while the agent layer is still being built.
4. **Add `langgraph` + `langchain-anthropic` as new, pinned dependencies.** Isolated enough that bumping them later doesn’t touch the deterministic pipeline’s own dependency set.
5. **Extend the existing oracle/test suite — don’t fork it.** New agent-layer tests run alongside the current oracle suite, in the same harness, so the regression requirements (`BAS-03`, `SCH-04`, `DCK-06`, `RES-04`) are comparing against the same baseline before and after.
6. **Build order follows this doc’s Status column, not file order.** Baseline → Schedule → Deck first (`New`, real-code hookups already filled in). Resolver’s retry loop (`RES-03`) stays off the branch until its live-test condition is actually met — don’t let that PR land ahead of the evidence.
7. **Link both specs from the repo.** Add the Project Spec and this Consolidated Spec doc’s links to the repo’s `README.md` or `CONTRIBUTING.md`, the same way the real repo’s own `spec/` folder is the first thing a contributor is pointed to.

| ID | Requirement | Status | Test |
| --- | --- | --- | --- |
| INF-01 | Branch off `main` as `feature/agentic-layer`, pushed to `origin/main` first with the spec docs committed | Done | `main` at `f64a1fa` on `origin/main` (confirmed via `git push` output); `feature/agentic-layer` checked out from it |
| INF-02 | Both spec docs (Project Spec, Consolidated Spec) checked into `spec/` so they survive independent of the live docs | Done | `git commit` confirmed 3 files changed (`AGENTIC_STARTUP_KIT_CONSOLIDATED_SPEC.md`, `Agentic Startup Kit — Project Spec.md` and `.docx`), pushed in the same commit as INF-01 |
| INF-03 | `langgraph` and `langchain-anthropic` added as new, pinned dependencies in `requirements.txt`, isolated from the deterministic pipeline’s own dependency set | Done | Pinned to versions already installed and running in the project’s own `.venv` (`langgraph==1.2.12`, `langchain-anthropic==1.7.4`, confirmed via `.venv/Lib/site-packages` dist-info), not an untested latest-release bump. **Commit evidence (closed gap):** previously only written via the device bridge, not actually in git — now confirmed by real `git commit` (`1c87e2a`, “2 files changed, 14 insertions(+), 1 deletion(-)”) and `git status` showing a clean working tree. |
| INF-04 | New top-level `src/agentic/` package created, existing modules (`src/generators/*`, `src/llm/validation.py`) untouched | Done | `src/agentic/__init__.py` created with a docstring pointing back to both specs; no existing file under `src/generators/` or `src/llm/` modified. **Commit evidence (closed gap):** same `1c87e2a` commit as INF-03, confirmed via real `git commit`/`git status` output (clean working tree) — this file sat uncommitted since creation until now. |
| INF-05 | Feature-flagged entrypoint (`--agentic` CLI flag or parallel entrypoint script) added, rather than replacing the current `upload → extract → validate → generate` path. Deferred by decision (not a blocked question): not needed for now while the agent nodes themselves are built — revisit once there’s an agentic path worth invoking | Pending | Run both the existing path and the new flag against a sample SOW; confirm the deterministic pipeline’s output is byte-identical to before this change, and the new flag reaches the (currently empty) agentic package |

## Agent spec: Resolver

| ID | Requirement | Status | Test |
| --- | --- | --- | --- |
| RES-01 | A retry pass triggered by flagged findings on N fields changes only those N fields — no unrelated drift. Decided approach: a new narrow single-field prompt per flagged field (not re-running the full owning domain extractor and discarding the rest) — new prompt-engineering surface, needs its own testing, but avoids burning a full-domain extraction call to fix one field. Depends on RES-05 for structured finding-target metadata. | New | Given a flagged extraction with findings on N fields, a retry pass changes only those N fields |
| RES-02 | After `MAX_EXTRACTION_RETRIES` is exhausted, the run escalates to `human_review`/Fact Review with non-empty reviewer notes, never silently | New | Run reaches Fact Review with reviewer notes populated on every exhausted-retry path |
| RES-03 | Resolver self-corrects flagged extraction findings as a standing process step, before or in lieu of human Fact Review — not gated behind a demonstrated-gap live test. Reversed by explicit user decision 2026-12-29 (see Appendix A); the original live-test gate is waived, not satisfied by evidence. | Standing | N/A — decided by process directive, not a live test. RES-01/RES-02/RES-04 are unblocked by this decision and proceed on their own Tests. |
| RES-04 | Regression: resolver-assisted runs have an equal or lower rate of validation `error`/`warning` findings reaching Fact Review than the current no-retry baseline | New | Run against the existing oracle suite, compare rates before/after |
| RES-05 | ValidationFinding carries structured retry-target metadata (field\_path, domain, expected/found) as optional fields, populated by validators, without breaking existing consumers. Blocks RES-01. Confirmed via investigation: ValidationFinding (src/core/models.py:718-722) is only invariant\_id/severity/message — prose only. All 9 call sites in src/llm/validation.py would need updates; existing unit tests and review\_ui display must keep working with the new optional fields unset. | Done | 5 optional fields (field\_path, domain, item\_id, expected, found) added; populated at the 4 single-field-mappable call sites (both INV-20, INV-18, INV-23) with real computed values; left None at the 5 non-mappable sites (both INV-01, INV-07, INV-38, INV-39) — confirmed by design, not oversight. Verified: targeted suite 50 passed (45 existing + 5 new); full `pytest -q` run to completion (584s) showed 1173 passed/1 skipped/2 failed/20 errors — the 2 failures (test\_out\_14.py phase-ordering) and 20 errors (Firestore/GCS emulators not running) confirmed pre-existing via real git-stash-and-rerun evidence on the base commit (identical failures reproduced), not introduced by this change. |
| RES-06 | ReviewRun / review storage gains a field for escalation reviewer notes, rendered visibly in the Fact Review UI, populated when retry attempts exhaust. Blocks RES-02. Confirmed via investigation: neither LocalReviewStorage.create\_run, FirestoreReviewStorage.create\_run, nor ReviewRun (src/core/models.py:793-810) has such a field today — escalation notes would otherwise be buried only inside validation\_report.json messages, not visible where a reviewer actually looks. | New | A run that exhausts retries shows non-empty, readable escalation notes in src/review\_ui/app.py’s Fact Review screen, not just in validation\_report.json |

## Agent spec: Baseline

| ID | Requirement | Status | Test |
| --- | --- | --- | --- |
| BAS-01 | Every approved fact that should appear in the Scope Baseline is present and correctly formatted in the assembled document | New | Verify field-by-field against the approved-facts set |
| BAS-02 | A deliberately corrupted assembly (dropped section, misformatted field) is caught by the critique step | New | Inject a corrupted assembly in internal testing, confirm the critique loop flags it before ship |
| BAS-03 | Regression: zero assembly-level errors shipped | New | Run against the existing oracle suite’s Scope Baseline outputs |
| BAS-04 | Generates exactly one contract-type variant per run (Fixed Bid, Time & Materials, or Programmatic — matching the generator’s real `CONTRACT_TYPES`), never more than one. Expanded from the original two-variant wording after Junie’s investigation found the generator already supports Programmatic (`src/review_ui/constants.py`, `resolve_contract_variant` in `templates.py`). | New | Confirm single-variant output against `HTL-108`’s confirmed scope |
| BAS-05 | Reviewed oracle (golden Scope Baseline outputs) exists for representative fixtures/variants, checked in and runnable as a regression suite | Done | Golden oracles for Fixed Bid, T&M and Programmatic checked in at `tests/oracles/scope_baseline/`, built from real existing test fixtures post-BAS-06-fix. Verified: diff against pre-fix JSON showed only the BAS-06 changes moved in; `tests/test_scope_baseline_oracles.py` compares exact model JSON, exact extracted docx text, and exact ZIP member bytes (ignoring only ZIP date\_time headers); a deliberate tamper test confirmed the regression test actually fails on drift (then was restored); combined suite 32 passed. Committed via real `git commit` (`8f99ef2`), confirmed in `git log --oneline` on `feature/agentic-layer`. |
| BAS-06 | Scope Baseline Table 3 / Table 5 boilerplate no longer invents deliverable features or asserts governance thresholds (day counts, % variance, sprint buffers) that contradict the real approved baseline. Blocks BAS-05. Found while reviewing BAS-05 candidates: with llm\_client=None (deterministic fallback), Table 5 invents features not in the real deliverable (a ‘reporting dashboard’ / ‘export utility’ inside an architecture-blueprint deliverable that is only a design doc) in Fixed Bid, T&M and Programmatic. Worse, Fixed Bid Table 3 asserts a 5-business-day dependency SLA that directly contradicts the fixture’s real 3-business-day obligation — confirming these are static per-variant boilerplate strings in templates.py, not values derived from the approved baseline. Live content-accuracy risk in production documents, not just a test artifact. Also: Programmatic Table 1 has a stray double period. | Done | Confirmed via real `git diff src/generators/scope_baseline/templates.py` (3 scoped hunks: Fixed Bid’s hardcoded “5 business days” replaced with non-specific SLA language; all 3 Table 5 invented sub-features replaced with generic phrasing; trailing period removed from the change-trigger fallback string, fixing the Programmatic double period). Verified with real `pytest` output (29 passed) against `tests/test_scope_baseline_generator.py`, `test_htl_114/115/116.py`, and regenerated BAS-05 candidates showing `fallback_calls:1`, `matches_fallback:true`, `table5_docx_matches_model:true`, `validation_findings:[]` for all 3 variants — fix didn’t break prior determinism. |
| BAS-07 | Remaining hardcoded day-count/threshold boilerplate (same class of bug as BAS-06, deliberately left out of that fix’s scope) reviewed and resolved: Programmatic/T&M Table 3 “exceeds 3 days” (templates.py:422,455), Table 5 Dependency Impact “7 business days” (templates.py:577) and “5-day outage” (templates.py:631) | New | Disclosed by Junie during BAS-06 as explicitly out of scope, not fixed. Not blocking BAS-05/BAS-03 since the regenerated oracle candidates didn’t trip these rows, but same fabrication risk pattern exists until addressed |

## Agent spec: Schedule

| ID | Requirement | Status | Test |
| --- | --- | --- | --- |
| SCH-01 | Given a Programmatic (sprint-based) SOW, the drafted schedule shows parallel workstreams and states no fixed date the customer isn’t required to meet | New | Inspect drafted schedule against a sample Programmatic SOW |
| SCH-02 | Given a Fixed Bid SOW, milestone count in the schedule matches the milestone count in the approved facts | New | Compare schedule milestone count to approved facts |
| SCH-03 | Self-critique catches at least the three named failure modes (cadence mismatch, milestone-count drift, date-nullability conflict) | New | Internal testing before ship |
| SCH-04 | Regression: fewer schedule rework cycles than the current fixed-template baseline | New | Run against the existing oracle suite |

## Agent spec: Deck

| ID | Requirement | Status | Test |
| --- | --- | --- | --- |
| DCK-01 | PS Governance Kickoff deck content is generated, not copied, from the approved facts — no shared object graph with the Client Kickoff Deck | New | Verify no shared object graph between the two decks’ generation paths |
| DCK-02 | A sample of generated slides shows content traceable to a specific extracted fact, not generic boilerplate, for both decks | New | Manual trace-back on a slide sample |
| DCK-03 | Self-critique flags boilerplate/generic phrasing not tied to an extracted fact | New | Internal testing before ship |
| DCK-04 | Self-critique flags a day-count, deadline, or numeric claim that doesn’t match a real extracted fact, checked against that fact’s own category rather than a flattened union of all day-counts | New | The category-aware check `HTL-106` had to add after a category-blind first pass let a conflation through |
| DCK-05 | Self-critique flags text/layout overflow before it reaches a reviewer, with a regression test per deliverable | New | Per `HTL-76`: no fix counted done without its regression test |
| DCK-06 | Regression: less “needs rewrite” review feedback than the current baseline | New | Run against the existing oracle suite’s decks |

## Agent spec: Weekly Status Report

| ID | Requirement | Status | Test |
| --- | --- | --- | --- |
| WSR-01 | Drafted report matches the quality bar of the existing Gemini-tuned output | Pending | Compare against a sample of past engagements — blocked on obtaining the existing Gemini-tuned prompt/logic to port (real-code hookup still a placeholder) |
| WSR-02 | Report is available before the weekly governance digest runs for that engagement | New | Check pipeline ordering/timing |
| WSR-03 | Self-critique catches the same failure modes the Gemini tuning was built to avoid | Pending | Needs the Gemini tuning’s own failure-mode history, not yet obtained |

## Agent spec: Airtable Dashboard Sync

| ID | Requirement | Status | Test |
| --- | --- | --- | --- |
| ADS-01 | Every engagement in that week’s governance digest has a corresponding, correctly-mapped row/update in Airtable | Pending | Blocked on confirming which Airtable base/table this writes to (real-code hookup still a placeholder) |
| ADS-02 | A failed write is retried or surfaced, never silently dropped | New | Fault-injection test on the write step |

## Agent spec: PMO Governance Platform bridge

Pulled from the Project Spec’s Downstream integration, Phase 3, and Open items sections — the architecture is already specified there; this gives it stable IDs the same way the other five agents already have them.

| ID | Requirement | Status | Test |
| --- | --- | --- | --- |
| GOV-01 | `export_to_governance` seeds the Governance Platform’s `baseline.db` directly from Startup Kit’s approved facts at `finalize` — `project_baseline` and `baseline_milestones` — replacing a second manual baseline upload. Writes no financial data; see GOV-11. | New | After a completed run, confirm `project_baseline`/`baseline_milestones` rows exist in `baseline.db` with no manual entry step, and confirm zero rows are written to any financial table by this step |
| GOV-02 | Field mapping from `RunState` to the Governance Platform’s SQLite schema matches the documented table exactly (`state.baseline` + `state.schedule_draft` + `state.deck_draft` → the narrative-rollup columns, plus milestone rows — financial rows are explicitly out of scope; see GOV-11) | New | Spot-check each mapped column against its documented source field |
| GOV-03 | `baseline_milestones`’ `DATE NOT NULL` columns and the Schedule agent’s no-fixed-date rule (`SCH-01`) are reconciled, with sign-off from the Governance Platform’s owner, before this ships | Pending | N/A until the owner decides — tracked as an open decision, not a build item |
| GOV-04 | Weekly governance digest launches on all 5 signals (budget, project plan, RAID log, last week’s status report, Slack + call-transcript activity) from day one, not 3-then-2 — budget is sourced via the Maestro financial API; the other four originate from Startup Kit’s baseline plus governance-side collectors | New | Run the digest for a sample engagement; confirm all 5 signal fields populate, none silently blank |
| GOV-05 | Slack ingestion tool built for the forensic-tool suite (past 7 days of channel/thread activity per engagement) | New | Ingest a sample channel’s 7-day history; confirm it reaches the digest as a signal |
| GOV-06 | Before building bespoke call-transcript ingestion, confirm whether an existing meeting/call-transcript source already covers it | Pending | Check the existing source first — the same don’t-add-complexity-without-a-demonstrated-gap rule `RES-03` applies |
| GOV-07 | `operational_routing_node` and `governance_board_routing_node` take a real action (notification, assignment, tracking) at their tier instead of dead-ending at “Headless State Compiled” — today only EXECUTIVE has a working end-to-end path | New | Trigger an OPERATIONAL and a GOVERNANCE\_BOARD escalation each; confirm each produces a real action |
| GOV-08 | The escalate-and-act decision translates `fetch_previous_signal_history`’s retrieved precedent into a concrete, specific action, not just a tier label | Pending | Given a signal with clear retrieved precedent, confirm the chosen action matches what that precedent calls for |
| GOV-09 | `baseline.db` and `data/thresholds.yaml` move from local SQLite/GCS-FUSE to Cloud SQL (managed Postgres/MySQL) — SQLite over GCS FUSE doesn’t survive a Cloud Run restart or scale past one instance | New | Confirm reads/writes survive a simulated instance restart and concurrent writes from two instances without corruption |
| GOV-10 | Every stored value (notably per-contract-profile severity thresholds) carries an append-only change history — who changed what, when, why | New | Change a threshold; confirm a `thresholds_change_log` row is written with actor/timestamp/reason and the prior value stays readable |

| ID | Requirement | Status | Test |
| --- | --- | --- | --- |
| GOV-11 | Financial baseline and ongoing financial actuals reach the Governance Platform exclusively through a live Maestro agentic workflow API call — never through `export_to_governance`, never stored in a Startup Kit-produced file. Confirmed: no existing Maestro package covers this; it’s a net-new package (Hub skill + Spoke skills, built via the Agent Tasks API with a JSON-Schema-validated answer) to be built, not an existing integration to route through. | New | Confirm `baseline.db`’s financial tables are populated only via the Maestro API path; zero financial rows trace back to a Startup Kit export |
| GOV-12 | A `baseline_raid` table (or equivalent) exists so the Talent PM’s Startup Kit output — schedule, scope baseline, and RAID log, no financial data — can actually be input into the Governance Platform; today RunState has no RAID fields at all | Pending | N/A until RunState’s RAID fields are designed — tracked as an open decision, not a build item |
| GOV-13 | The Talent PM-facing baseline input needs a structured Scope Baseline table, not just a narrative `scope_summary` rollup — confirmed against a real sample (`Acme_Health_Baseline_Report.xlsx`), which currently has no structured scope or RAID sheets at all | Pending | Confirm the redesigned input has dedicated Scope Baseline and RAID Log sheets/tables with per-row fields, not narrative text |

| ID | Requirement | Status | Test |
| --- | --- | --- | --- |
| GOV-14 | Slack/Calendar automation (meeting scheduling, posting, checking) routes through Maestro-hosted capability adapters first, with direct Google Calendar/Slack connectors as fallback where Maestro doesn’t reach. Confirmed: no existing Maestro package covers this either — it’s a net-new package, built the same way as GOV-11’s financial feed, registering a custom MCP tool (`POST /api/mcp/custom`) and calling it via the Agent Tasks API | Pending | Confirm a built package can schedule a meeting and post/read a Slack message via a schema-validated Agent Tasks API call, with the direct-connector fallback path exercised when the package is unavailable |

## Appendix

No entries yet. The first real build incident — a bug, a failed test run, a reversed design decision — becomes Appendix A, dated, naming the requirement ID(s) it touches. Entries are never edited after the fact; a correction is a new entry referencing the old one.

**Appendix A — 2026-12-29 — RES-03 design decision reversed.** RES-03 originally required a live-tested case proving auto-retry fixes something `VAL-01`–`VAL-11` reconciliation plus human Fact Review doesn’t already resolve, before any retry-loop code was written (the spec’s own “don’t add complexity without a demonstrated gap” principle). User explicitly overrode this: the assumption is now that Resolver should always attempt self-correction of flagged extraction findings as a matter of process, before or in lieu of Fact Review — not contingent on first proving a gap exists. RES-03 status changed from `Pending` to `Standing` to record this as a decided process rule rather than an open question; `RES-01`/`RES-02`/`RES-04` (previously `New` but implicitly blocked on `RES-03`) are now actually unblocked.

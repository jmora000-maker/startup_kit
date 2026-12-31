# Pipeline Internals — Startup Kit App

This document records four core behaviors of the Startup Kit extraction pipeline as they actually
exist in the codebase today: document role tagging, multi-pass extraction and aggregation,
`validate_and_repair_baseline`, and the Resolver retry loop. It is a reference doc so these
mechanics do not need to be re-investigated from scratch. For cloud deployment and operations, see
`docs/Cloud_Run_Deployment.md`.

All citations reflect the current source tree (no code was modified to produce this document).

## Pipeline Flow Overview

Inside `StartupKitController.run()` (`src/orchestrator.py:338-618`), data flows sequentially
through these stages:

```text
1. Ingestion + role tagging ("sow" vs "supporting")    [orchestrator.py:369-414]
2. Stated award/start date extraction (VAL-11)         [orchestrator.py:417-419]
3. Multi-pass LLM extraction (13 concurrent + 1 seq.)  [orchestrator.py:421-490]
4. Leadership & governance overrides                   [orchestrator.py:492-515]
5. BaselineAggregator.aggregate(...)                   [orchestrator.py:519-536]
6. validate_and_repair_baseline(...)                   [orchestrator.py:541]
7. BAS-12 extraction-fidelity audit                    [orchestrator.py:543-548]
8. Optional Resolver retry_hook + escalation_notes     [orchestrator.py:550-568]
9. Optional start_date shift (HTL-104)                 [orchestrator.py:570-573]
10. pause_for_review -> review_queue OR generate docs  [orchestrator.py:575-618]
```

---

## 1. Document Role Tagging (`"sow"` vs `"supporting"`)

**Short answer:** Role tagging is **explicitly assigned by the caller** — via two separate upload
slots in the Review UI or explicit `sow_documents` / `supporting_documents` / tuple arguments in
Python. There is **no** filename heuristic and **no** content-based classifier anywhere in
ingestion.

### How roles are assigned at each entry point

- **Review UI (user-facing slot choice):** `src/review_ui/generate.py:756-801` renders two
  separate `st.file_uploader` widgets:
  - **SOW slot** (`key="gen_sow_uploader"`, `generate.py:756-762`): *"Upload Statement of Work
    (SOW / Exhibit A / Attachments) * [Required]"*.
  - **Supporting slot** (`key="gen_supporting_uploader"`, `generate.py:787-793`): *"Upload
    Supporting Documents (meeting notes, technical assessments, etc.) [Optional]"*.
  - `_run_generate()` (`src/review_ui/generate.py:455-457`) tags every file strictly from which
    slot it came from:
    - `sow_docs = [(f.name, f.getvalue(), "sow") for f in sow_files]`
    - `supp_docs = [(f.name, f.getvalue(), "supporting") for f in supp_files]`
    - Concatenates them into `input_documents = sow_docs + supp_docs` and passes them to
      `controller.run(...)` (`generate.py:460-472`).
- **Controller with separated arguments:** `StartupKitController.run()` accepts
  `sow_documents` and `supporting_documents` (`src/orchestrator.py:342-343, 369-376`). It calls
  `self.ingestion_service.ingest_sources(sow_sources, default_role="sow")` and
  `self.ingestion_service.ingest_sources(supp_sources, default_role="supporting")`, then
  concatenates `sow_docs + supp_docs`.
- **Controller with mixed `input_documents`:** `src/orchestrator.py:383-386` calls
  `self.ingestion_service.ingest_sources(input_documents)` using the default `default_role="sow"`.
- **Controller with `inputs_dir` (CLI / directory mode):** `src/orchestrator.py:407` calls
  `self.ingestion_service.ingest_directory(in_path)` with no explicit role override, so every file
  in the directory gets `default_role="sow"` (`src/extractors/service.py:65, 83`).

### How `IngestionService` writes `doc.metadata["document_role"]`

- `UploadSource` (`src/extractors/service.py:19-22`) is either a 2-tuple `(file_name, content)`
  or a 3-tuple `(file_name, content, role)`.
- `ingest_directory(dir_path, default_role="sow")` (`src/extractors/service.py:65-91`): uses
  `doc.metadata.setdefault("document_role", default_role)` at line `83` — every file defaults to
  `"sow"` unless an extractor already set the key.
- `ingest_sources(sources, default_role="sow")` (`src/extractors/service.py:93-152`):
  - For on-disk `str`/`Path` items (`service.py:108-121`): sets
    `doc.metadata.setdefault("document_role", default_role)` at line `119`.
  - For upload tuples (`service.py:124-144`): unpacks the 3rd tuple element as `doc_role` if
    present (otherwise falls back to `default_role`), and unconditionally assigns
    `doc.metadata["document_role"] = doc_role` at line `143`.

### How downstream stages read `document_role`

- **LLM extraction prompts:** `format_documents_for_prompt(documents)`
  (`src/llm/parsers.py:41-58`) defaults missing roles to `"sow"` (`line 48`) and labels each
  document header as either:
  - `=== PRIMARY SOURCE OF TRUTH (SOW): <file_name> (Format: <TYPE>) ===` (`line 52`), or
  - `=== SUPPORTING DOCUMENT (FALLBACK CONTEXT ONLY): <file_name> (Format: <TYPE>) ===`
    (`line 50`).
- **BAS-12 extraction-fidelity audit:** `build_source_claim_index(documents)`
  (`src/llm/fidelity_audit.py:436-455`) partitions claims by `metadata.get("document_role")`,
  treating anything other than `"supporting"` as `"sow"` (`lines 443-446`).

---

## 2. Multi-Pass Extraction & Aggregation Conflict Resolution

### 2a. Multi-pass LLM extraction structure

**Yes — the named, field-category-scoped prompt pattern holds across the entire extractor.**
There are **14 distinct domain extraction passes** (each with its own extractor class in
`src/llm/parsers.py`, its own prompt template in `src/llm/prompts.py`, and its own Pydantic output
schema), all sharing `SYSTEM_PROMPT` (`src/llm/prompts.py:3-27`) and receiving the full formatted
document corpus via `format_documents_for_prompt(documents)`.

> **Minor log mismatch worth knowing:** `src/orchestrator.py:423` still logs
> `"Executing concurrent multi-pass LLM extractions (12 domain passes)..."`, while the code
> actually instantiates and runs **14** extractors (`orchestrator.py:323-336, 425-485`): **13**
> concurrently in a `ThreadPoolExecutor(max_workers=14)` plus **1** sequential pass
> (`ScopeDecompositionDomainExtractor`) that runs afterward because it takes the extracted
> `deliverables.deliverables` as extra input (`orchestrator.py:474-481`).

| # | Extractor class (`src/llm/parsers.py`) | Prompt constant (`src/llm/prompts.py`) | Output schema | Execution (`src/orchestrator.py`) |
| --- | --- | --- | --- | --- |
| 1 | `CharterDomainExtractor` (`:61`) | `CHARTER_PROMPT` (`:29-71`) | `CharterExtraction` | Concurrent (`:427`) |
| 2 | `DeliverablesDomainExtractor` (`:74`) | `DELIVERABLES_PROMPT` (`:73-93`) | `DeliverablesExtraction` | Concurrent (`:428`) |
| 3 | `MilestonesDomainExtractor` (`:87`) | `MILESTONES_PROMPT` (`:95-113`) | `MilestonesExtraction` | Concurrent (`:429`) |
| 4 | `RAIDDomainExtractor` (`:100`) | `RAID_PROMPT` (`:115-131`) | `RAIDExtraction` | Concurrent (`:430`) |
| 5 | `QuestionsDomainExtractor` (`:113`) | `QUESTIONS_PROMPT` (`:133-142`) | `QuestionsExtraction` | Concurrent (`:431`) |
| 6 | `SOWInterpretationDomainExtractor` (`:126`) | `SOW_INTERPRETATION_PROMPT` (`:144-166`) | `SOWInterpretationExtraction` | Concurrent (`:434`) |
| 7 | `AcceptanceProcessDomainExtractor` (`:161`) | `ACCEPTANCE_PROCESS_PROMPT` (`:202-247`) | `AcceptanceProcessExtraction` | Concurrent (`:436`) |
| 8 | `StakeholdersDomainExtractor` (`:174`) | `STAKEHOLDERS_PROMPT` (`:249-267`) | `StakeholdersExtraction` | Concurrent (`:438`) |
| 9 | `CommunicationsDomainExtractor` (`:187`) | `COMMUNICATIONS_PROMPT` (`:269-289`) | `CommunicationsExtraction` | Concurrent (`:440`) |
| 10 | `CommercialGuardrailsDomainExtractor` (`:200`) | `COMMERCIAL_GUARDRAILS_PROMPT` (`:291-315`) | `CommercialGuardrailsExtraction` | Concurrent (`:442`) |
| 11 | `TalentOnboardingDomainExtractor` (`:213`) | `TALENT_ONBOARDING_PROMPT` (`:317-334`) | `TalentOnboardingExtraction` | Concurrent (`:444`) |
| 12 | `DecisionsDomainExtractor` (`:226`) | `DECISIONS_PROMPT` (`:336-353`) | `DecisionsExtraction` | Concurrent (`:446`) |
| 13 | `ContractConflictsDomainExtractor` (`:239`) | `CONTRACT_CONFLICTS_PROMPT` (`:355-372`) | `ContractConflictsExtraction` | Concurrent (`:448`) |
| 14 | `ScopeDecompositionDomainExtractor` (`:139`) | `SCOPE_DECOMPOSITION_PROMPT` (`:168-200`) | `ScopeDecompositionExtraction` | Sequential after #2 (`:474-481`) |

*(There are also 3 slide-condensation prompts in `src/llm/prompts.py:374-404` —
`CONDENSE_PROBLEM_STATEMENT_PROMPT`, `CONDENSE_SOLUTION_OVERVIEW_PROMPT`, and
`CONDENSE_WHY_ARE_WE_DOING_THIS_PROMPT` — which are used later during governance-deck generation,
not in extraction.)*

### 2b. How `BaselineAggregator.aggregate(...)` resolves cross-pass overlaps and conflicts

`BaselineAggregator.aggregate()` (`src/llm/aggregator.py:60-1215`) receives the 14 typed
extraction outputs (it does **not** see raw documents or `document_role` metadata). Any conflict
between two *source documents* is therefore already supposed to have been resolved by the LLM
reading the `PRIMARY SOURCE OF TRUTH` vs. `FALLBACK CONTEXT ONLY` headers; `aggregator.py` only
reconciles **cross-pass overlaps** between the 14 extraction objects.

There is **no** general-purpose conflict detector or voting layer. Instead, each overlapping field
has a fixed, deterministic precedence or fill-if-empty rule:

- **Deliverables vs. Acceptance Process (`aggregator.py:91-205`):**
  - Default `review_window` starts from the first sentence (truncated to 120 chars) of
    `sow_interpretation_ext.approval_expectations` (`lines 97-106`).
  - **Pass 1 — shared SOW work-item references (`lines 108-154`):** Matches acceptance items to
    deliverables by intersecting non-Section SOW references. For `evidence_required`, `client_approver`,
    `acceptance_criteria`, `owner`, `sow_reference`, and `rejection_rework_path`, the **deliverable
    pass wins** unless empty or a placeholder (`Unassigned` / `[UNASSIGNED - TO BE CONFIRMED]` /
    `[CONFIRMATION REQUIRED]`), in which case `acceptance_ext` fills the gap. By contrast,
    `review_window` is **overwritten** by `acceptance_ext` whenever `rw_val` is non-empty and
    lacks `[CONFIRMATION REQUIRED]` (`lines 152-154`). If one acceptance item matches multiple
    deliverables, `evidence_required` gets appended with a `"Shared evidence item covering ..."`
    note (`lines 130-135`).
  - **Pass 2 — greedy Jaccard name match (`lines 156-197`):** For still-unmatched acceptance items
    and deliverables missing `evidence_required` or `acceptance_criteria`, computes token Jaccard
    similarity (`threshold >= 0.35`, `line 170`) sorted by `(-score, natural_sort_key(acc.id),
    natural_sort_key(deliv.id))` (`line 173`). Here `acceptance_ext` **overwrites**
    `client_approver`, `evidence_required`, `review_window`, and `rejection_rework_path` whenever
    non-empty/non-placeholder (`lines 182-191`), while `acceptance_criteria`, `owner`, and
    `sow_reference` are fill-if-empty (`lines 186-187, 192-197`).
  - Any deliverable still missing `review_window` (or carrying `[CONFIRMATION REQUIRED]`) falls
    back to `default_review_window` (`lines 199-205`).
- **Acceptance narrative (`aggregator.py:435-439`):** Fixed precedence — `acceptance_ext` wins
  over `sow_interpretation_ext`.
- **Contract ambiguities (`aggregator.py:321-325`):** Fixed precedence — `conflicts_ext.ambiguities`
  wins if non-empty; otherwise falls back to `sow_interpretation_ext.contract_ambiguities`.
- **SOW interpretation vs. Charter / Deliverables / RAID (`aggregator.py:441-496`):**
  `sow_interpretation_ext` wins field-by-field when populated; empty lists fall back to:
  - `contracted_deliverables` ← `deliverables` names (`line 443`)
  - `out_of_scope_items` ← `charter_obj.exclusions` (`line 444`)
  - `assumptions` / `dependencies` ← `dependencies_assumptions` filtered by `type` (`lines 450, 458`)
  - `ambiguity_notes` ← `open_questions` containing `[CONFIRMATION REQUIRED]` (`line 461`)
  - `customer_obligations`, `constraints`, `platform_environment_commitments`,
    `approval_expectations` ← static fallbacks (`lines 445-459, 470-490`).
- **Scope catalogue & deliverable `sow_reference` (`aggregator.py:499-551`):**
  - Deduplicates `backlog_ext.work_items` by exact `item.reference` string (first seen wins; skips
    `"Section"` references, `lines 503-511`).
  - Deliverable `sow_reference` is **overwritten** by the comma-joined rolled-up references from
    `backlog_ext` whenever any work item carries that `deliverable_id` (`lines 514-516`).
  - Any work package whose `parent_deliverable_id` does not exist in `deliverables` has its parent
    cleared to `None` with a log warning (`lines 548-550`).
- **Leadership roles (`aggregator.py:795-810`):** When `talent_ext` is present,
  `charter.{delivery_manager, talent_pm, pmo_lead}` (which already include user/CLI overrides
  applied at `orchestrator.py:501-515`) **overwrite** `talent_onboarding`'s role fields.
- **Commercial guardrails (`aggregator.py:748-781`):** `commercial_ext.commercial_guardrails` is
  taken verbatim when present; otherwise variant-specific default objects are constructed (`Fixed
  Bid` vs. `else` for T&M/other).
- **Milestones (`aggregator.py:248-267`):** Never merged across passes; `internal_buffer_date` is
  derived as `external_date - timedelta(days=buffer_days)` (`10` Elevated, `7` Partnered/default,
  `3` Guided) when absent (`lines 249-262`).
- **RAID / Dependencies / Assumptions (`aggregator.py:270-318`):** Splits `raid_ext.items` by
  `type` — `Dependency` (`DEP-01`…) and `Assumption` (`ASM-01`…) move to
  `dependencies_assumptions`, while `Risk`/`Issue` stay in `raid_items`. No deduplication.
- **Open questions (`aggregator.py:81-88`):** Exact-string deduplication via `seen_questions` set;
  subsequent checks append confirmation questions for missing acceptance criteria, unassigned
  owners, unmapped story IDs, missing milestone dates, unassigned leadership, and low confidence
  (`< 0.7`, `lines 242, 264, 278`).

---

## 3. `validate_and_repair_baseline` Checks & Repairs

**Short answer:** It does **both** — most steps silently **auto-correct/mutate** the baseline in
place, and several steps also **flag** `ValidationFinding` records (`severity="warning"` or
`"repaired"`). No step in this function emits `severity="error"`, and it never raises on a bad
field.

Entry point: `validate_and_repair_baseline(baseline, date_conflict_warning=None)` at
`src/llm/validation.py:878-928`. Called from `src/orchestrator.py:541` (and as a fallback in
`src/review_ui/facts.py:119` if a reviewed baseline has `validation_report is None`, plus inside
Resolver re-validation at `src/agentic/resolver.py:416`).

Steps run in exact order:

| Step | Function (`src/llm/validation.py`) | Mode | What it actually does | Finding(s) emitted |
| --- | --- | --- | --- | --- |
| 1 | `reconcile_gates_and_checkpoints` (`:85-220`) — VAL-01 | **Both** | Groups milestones by phase code; picks one primary gate per phase; merges restatements into `merged_milestone_ids` / `key_dependencies` / `critical_path_assumptions`; moves non-gate milestones to `baseline.interim_checkpoints` (`CP-01`…); renumbers gates `M1`…`MN` storing provenance in `extracted_ids`. | `INV-01` `warning` if fewer gates than SOW specifies (also appends open question, no `field_path`); `INV-01` `repaired` if any checkpoints were moved (no `field_path`). |
| 2 | `rebuild_backlog_from_catalogue` (`:223-452`) — VAL-02/08/09 | **Both** | Filters out `"Section"` catalogue items when real work items exist; infers missing `item.phase`; matches items to parent deliverables (exact ID → SOW ref → phase); assigns unmatched items to matching phase or `deliverables[0]`; rolls up `d.sow_reference`; strips filler words from titles; deduplicates titles with `(Part N)`; **replaces** `baseline.backlog_seed` with rebuilt `WP-01`… items. | `INV-20` `warning` with `field_path="sow_stories_catalogue[idx].phase"` if phase missing (`:264-273`); `INV-20` `warning` with `field_path="sow_stories_catalogue[cat_idx].title"` if title missing/≤3 chars (`:376-385`); `INV-07` `repaired` summary (no `field_path`, `:448-452`). |
| 3 | `validate_and_repair_ids` (`:455-470`) — VAL-03 | **Repair only** | Renumbers deliverables sequentially to `DEL-01`…`DEL-NN` and updates `wp.parent_deliverable_id` references; renumbers decisions to `DEC-01`…`DEC-NN`. | None. |
| 4 | `validate_award_date` (`:473-523`) — VAL-05 | **Both** | Requires `has_stated_award_date(baseline)` (VAL-11 `"stated"` provenance). If absent, updates checklist item `G01-01` to `"Confirmation Required"` and appends an open question. If present, removes that question and updates `G01-01` evidence/status. | `INV-18` `warning` with `field_path="sow_awarded_date"` when absent/unprovenanced (`:480-496`). |
| 4b | `validate_award_date_conflict` (`:526-546`) — VAL-11 | **Flag + open question** | Records any differing-dates warning returned by `extract_stated_award_date(documents)` in `findings` and `baseline.open_questions`. | `INV-38` `warning` (no `field_path`, `:540-544`). |
| 5 | `validate_one_numbering_system` (`:579-604`) — VAL-06 | **Repair only** | Strips `Milestone N` / `Phase X` headers from `d.sow_reference`, keeping only extracted SOW references or references matching `sow_stories_catalogue`; clears unrecognized text to `""`. | None. |
| 6 | `validate_contract_ambiguities` (`:549-576`) — VAL-10 | **Both** | Checks each `amb.conflicting_clauses` for a file extension, Exhibit/Schedule/Appendix, SOW ref ID, or Section/Clause/§ citation. If missing, prepends `source_reference` when available; otherwise prepends `"[CITATION MISSING] "`. | `INV-23` `warning` with `field_path="contract_ambiguities[idx].conflicting_clauses"` when no citation or `source_reference` exists (`:566-575`). |
| 7 | `validate_evidence_and_review_windows` (`:607-699`) — KIT-03 | **Repair only** | Replaces missing/`NONE`/placeholder `d.evidence_required` with a synthesized default string; appends `"(Shared evidence item with ...)"` when deliverables share identical evidence; detects a uniform contract-wide review window regex and normalizes missing/generic/overly-long (>120 char) `d.review_window` values. | None. |
| 8 | `validate_talent_and_leadership` (`:702-766`) — KIT-10 | **Repair only** | Applies `config.{pmo_lead, delivery_manager, talent_pm}` if set, otherwise normalizes empty/placeholder names to `"[UNASSIGNED - TO BE CONFIRMED]"`. Creates a default `TalentOnboardingRecord` if missing, and populates a 4-role default `delivery_talent_roster` if empty. | None. |
| 9 | `validate_decision_owners` (`:769-795`) — KIT-11 | **Repair only** | Maps decision owners to a closed role set (`PMO Lead`, `Director, PMO`, `Delivery Manager`, `Talent PM`, `Client Approver`, `Client Sponsor`, `Client`, `Toptal`), defaulting unknown values to `"Client"` (if `"client"` in string) or `"Toptal"`. | None. |
| 10 | `validate_commercial_guardrails` (`:819-848`) — CHK-06 | **Both** | **Fixed Bid only** (`lines 825-827`): preserves compliant extracted fields verbatim; replaces empty fields silently with `_FIXED_BID_GUARDRAIL_DEFAULTS` (`lines 803-816`); replaces any field matching `_FIXED_BID_BANNED_GUARDRAIL_TERMS` (`burn`, `hourly`, `hours`, `timesheets`, `rate cards`, `nte`, `not-to-exceed`, `effort burn/variance/overrun/tracking`, `\d+%`, `lines 798-801`) with its default. Sets empty `margin_risk_indicator` to `"Low"`. | `CHK-06` `repaired` per sanitized field (no `field_path`, `:837-846`). |
| 10b | `validate_deliverable_work_output_count` (`:856-880`) — VAL-12 | **Flag only** | Counts non-Section `sow_stories_catalogue` items representing bullet-level Work Outputs / Deliverables / Tasks / `SOW-` items (excluding non-Work-Output `ACT-*`/`Activity` entries) and compares against `len(baseline.deliverables)`. Aligned with `SCOPE_DECOMPOSITION_PROMPT`'s 1:1 leaf bullet-level extraction rule (BAS-14). | `INV-39` `warning` on mismatch (no `field_path`, `:873-880`). |
| 11 | `ReadinessScoringEngine.synchronize_checklist_with_artifacts` (`:922-923`) | **Repair only** | Re-synchronizes G-01 readiness checklist items against the repaired baseline state. | None. |
| 12 | Report attachment (`:926-928`) — VAL-07 | — | Constructs `ValidationReport(findings=findings)` and attaches it to `baseline.validation_report`. | Returns `ValidationReport`. |

---

## 4. Resolver Retry Mechanism (`src/agentic/resolver.py`)

**Short answer:** Resolver is a **narrow-prompt, single-field LLM re-extraction loop** with a
strict structural allowlist guard. It does **not** apply deterministic repairs itself — it asks the
LLM to re-extract one field, applies the patch to a `deepcopy`, re-runs
`validate_and_repair_baseline`, and accepts the patch only if that exact finding disappears.

### What makes a `ValidationFinding` retry-eligible vs. escalated straight to human review

`_select_retryable_findings(report)` (`src/agentic/resolver.py:42-48`):

```python
[
    finding
    for finding in report.findings
    if finding.severity in ("error", "warning") and finding.field_path is not None
]
```

- **Retry-eligible:** `severity in ("error", "warning")` **and** `field_path is not None`
  (an unambiguous single dotted/indexed path such as `sow_stories_catalogue[2].phase`,
  `sow_awarded_date`, or `contract_ambiguities[0].conflicting_clauses`).
- **Skipped (no retry):**
  - `severity == "repaired"` (informational/already-fixed entries such as `INV-01`, `INV-07`,
    `CHK-06`).
  - Any `error`/`warning` with `field_path is None` (for example `INV-01` gate count mismatch,
    `INV-38` award-date conflict, or `INV-39` deliverable/work-output count mismatch — BAS-14
    aligned `SCOPE_DECOMPOSITION_PROMPT` to 1:1 leaf bullet-level extraction and excluded
    non-Work-Output `ACT-*`/`Activity` entries from `validate_deliverable_work_output_count` so
    `INV-39` fires only on genuine consolidation/missing-deliverable mismatches). In
    `_format_escalation_notes()` (`resolver.py:275-295`), these are formatted as:
    `"{invariant_id}: escalated without retry (not a single-field target). {message}"`.

### How Resolver attempts a fix (`resolve_extraction_findings`, `resolver.py:298-510`)

1. **Retry budget:** `retries_limit = max(0, config.max_extraction_retries if max_retries is None
   else max_retries)` (`resolver.py:249-252`). `AppConfig.max_extraction_retries` defaults to `2`
   (env `MAX_EXTRACTION_RETRIES`, `src/config.py:244`).
2. **Dedup / skip already-cleared findings:** Before retrying each finding, checks whether its
   identity key `(invariant_id, field_path, item_id)` (`resolver.py:51-53`) is still open in
   `current_report.findings` (`resolver.py:264-269`).
3. **Narrow single-field LLM re-extraction:** Reads the current field value (`_get_field_value`,
   `resolver.py:76-84`; if unreadable, logs a warning and breaks out without retrying,
   `resolver.py:349-358`), builds a targeted prompt with `_build_targeted_prompt(...)`
   (`resolver.py:179-205`) containing the invariant ID, `field_path`, item ID, expected/found
   values, issue message, current serialized value, and the formatted source documents, and calls:
   `llm_client.generate_structured(prompt=prompt, schema=_FieldPatch,
   system_prompt=_RESOLVER_SYSTEM_PROMPT)` (`resolver.py:287-291`).
   `_FieldPatch` (`resolver.py:35-39`) accepts only `field_path: str` and
   `value: Optional[Union[str, int, float, bool, List[str]]]`.
4. **Guards before accepting a patch:**
   - Any LLM exception (`resolver.py:367-376`) or mismatched `patch.field_path != target_path`
     (`resolver.py:378-386`) is logged at `WARNING` and retried on the next attempt.
   - `_apply_allowlisted_patch(...)` (`resolver.py:161-176`) applies the value to a `copy.deepcopy`
     of `current_baseline` (coercing ISO strings for `date`/`Optional[date]` fields via
     `_coerce_date_if_needed`, `resolver.py:87-100`) and calls
     `_assert_only_allowed_paths_changed(...)` (`resolver.py:144-158`), raising `AssertionError`
     if **any** field outside `{target_path}` mutated.
5. **Re-validation and acceptance:** Calls `validate_and_repair_baseline(candidate,
   date_conflict_warning=date_conflict_warning)` (`resolver.py:319-322`). The candidate replaces
   `current_baseline` and `current_report` **only if** the finding key is no longer present with
   `severity in ("error", "warning")` (`resolver.py:324-339`).
6. **Exhaustion, auto-clear notes, and escalation (RES-02 / RES-10):** If all attempts fail,
   `current_baseline` is left unchanged for that field (`resolver.py:493-499`). Remaining
   `error`/`warning` findings are formatted once via `_format_escalation_notes(...)`
   (`resolver.py:501-506`) as:
   `"{invariant_id} ({field_path}): still unresolved after {N} extraction retry/retries. {message}"`.
   In addition, when an `ACCEPTED` `BAS-12` patch clears a non-`None`
   `raid_items[i].due_date` to `None` (`_RAID_DUE_DATE_PATH_RE`, `resolver.py:34, 469-479`),
   Resolver appends a distinct informational note to `escalation_notes` (`resolver.py:507-508`):
   `"INFO (auto-cleared): BAS-12 ({target_path}) — Resolver removed ungrounded due date '{current_value}' (no matching date in source documents). Confirm no due date should apply, or enter one in Fact Review."`
   Replacing an ungrounded RAID due date with a real grounded SOW date emits no `INFO` note.

### Resolver lifecycle logging (RES-09)

All Resolver lifecycle events in `resolve_extraction_findings()` emit at `WARNING` level (so
they are visible under Python's default root log level and in Cloud Run):

- Retry-eligible findings selected (`resolver.py:326-332`).
- `_FieldPatch` generated with `current_value -> patch.value` (`resolver.py:388-396`).
- Candidate patch rejected due to a `BAS-12` fidelity regression (`resolver.py:435-445`).
- Candidate patch `ACCEPTED` and finding cleared (`resolver.py:462-468`).
- Candidate patch `REJECTED` because the finding remained flagged after re-validation
  (`resolver.py:485-491`).
- Retries exhausted; field left unchanged for Fact Review (`resolver.py:494-499`).

### Production wiring (RES-08)

- Both production `StartupKitController.run()` call sites pass
  `retry_hook=build_resolver_retry_hook(max_retries=config.max_extraction_retries)`, reusing the
  caller's live `llm_client` (no second client is constructed):
  - Review UI generation: `src/review_ui/generate.py:461-474` (`_run_generate`).
  - CLI Mode 1 (Initial Generation): `main.py:513-524`.
- `retry_hook` remains optional (`default=None`) on `StartupKitController.run()`
  (`src/orchestrator.py:355`), so callers and tests that omit it keep their existing behavior.
- Re-validation inside `resolve_extraction_findings()` (`src/agentic/resolver.py:398-455`) runs
  both `validate_and_repair_baseline` and a field-scoped BAS-12 `audit_extraction_fidelity(...,
  field_paths={target_path})` check before and after applying each candidate patch. Patches are
  rejected (leaving `current_baseline`/`current_report` unchanged) if the patched field's fidelity
  tier worsens (`grounded_primary` < `grounded_supporting` < `ungrounded` <
  `grounded_supporting_but_conflicts_with_sow`) or introduces a new error/warning fidelity finding.
  Unrelated BAS-12 findings on other fields are preserved in `candidate_report.findings`.
- Post-retry-only `escalation_notes` (`src/orchestrator.py:550-568`, RES-10): pre-retry `BAS-12`
  findings are **not** pre-formatted or unconditionally appended when `retry_hook` runs —
  `resolve_extraction_findings()` already emits every remaining `error`/`warning` finding once
  (plus any `INFO (auto-cleared)` RAID due-date notes). Only when `retry_hook is None` does
  `orchestrator.py` call `format_fidelity_escalation_notes()` for open `BAS-12` findings.

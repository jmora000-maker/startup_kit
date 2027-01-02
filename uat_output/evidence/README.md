# uat_output/evidence/

This directory holds durable copies of non-reproducible evidence used to justify a
Done closure in `spec/AGENTIC_STARTUP_KIT_CONSOLIDATED_SPEC.md` — full-suite or
targeted test-run console output, log excerpts, ad hoc verification script output.

Per the spec's standing rule 10: if a closure rests on evidence that isn't already
self-reproducible (a commit hash, or file:line of code still in the repo), save the
raw output here before writing the closure, and cite the file path in the spec.

Naming convention: `<ID>_<YYYY-MM-DD>.txt` (e.g. `RES-13_2027-01-02.txt`).

Item-specific live-run artifact bundles (generated deliverables like a `.docx` or a
full Cloud Run log tied to one UAT run) keep living in their own
`uat_output/<item>_rerun/` folder, same as before (e.g. `uat_output/bas14_rerun/`).
This `evidence/` folder is for smaller, standalone evidence files that don't belong
to a specific run bundle.

Nothing of this kind goes at the project root.

"""Pipeline stages: the contract between the worker and the lanes that implement each step.

`lots.stage` holds the LAST COMPLETED step. The worker picks lots whose stage equals a step's
`after` and runs that step; the step sets `lots.stage` to its `done` value (or `excluded` /
`review`) in the same transaction as its outputs. Every step is idempotent: rerunning it on the
same lot version overwrites its own outputs. A changed lot (new content hash) is reset to
`collected` by the runner, and its current КП is marked stale.
"""

from __future__ import annotations

from dataclasses import dataclass

# lots.stage values
COLLECTED = "collected"
PREFILTERED = "prefiltered"
CLASSIFIED = "classified"
DOCS_READ = "docs_read"
MATCHED = "matched"
SCORED = "scored"
KP_READY = "kp_ready"
NOTIFIED = "notified"
EXCLUDED = "excluded"  # conclusive hard fail; reason in lots.excluded_reason
REVIEW = "review"  # unresolved eligibility or SKU: manager check, no automatic КП

LOT_STAGES: tuple[str, ...] = (
    COLLECTED, PREFILTERED, CLASSIFIED, DOCS_READ, MATCHED, SCORED, KP_READY, NOTIFIED, EXCLUDED, REVIEW,
)


@dataclass(frozen=True)
class Step:
    name: str  # also the `llm_calls.stage` / `analyses.task` label
    after: str  # runs on lots in this stage
    done: str  # stage written on success
    reads: str
    writes: str
    llm: str | None = None  # settings attribute of the model, None = script only


STEPS: tuple[Step, ...] = (
    Step("prefilter", COLLECTED, PREFILTERED,
         reads="lots normalised fields, settings (nmc cap, deadline buffer)",
         writes="lots.hard_checks (three-valued), lots.excluded_reason on a conclusive fail"),
    Step("classify", PREFILTERED, CLASSIFIED,
         reads="lot JSON (fields + items + texts)",
         writes="analyses(task='classify'), lots.hard_checks refined", llm="llm_model_small"),
    Step("read_docs", CLASSIFIED, DOCS_READ,
         reads="lots.docs, gaps left by classify",
         writes="analyses(task='read_docs'), evidence source='attachment'", llm="llm_model_big"),
    Step("match", DOCS_READ, MATCHED,
         reads="lot_items, catalog_skus",
         writes="matches (one per lot_item, confidence, needs_check)", llm="llm_model_big"),
    Step("score", MATCHED, SCORED,
         reads="lots, analyses, matches, catalog_skus, settings",
         writes="deals (criteria, met x/5, margin, headroom, priority, reason)", llm="llm_model_small"),
    Step("kp", SCORED, KP_READY,
         reads="deals (5/5 auto, others on request), matches, catalog_skus",
         writes="quotes + quote_lines (revision), kp_files (docx, pdf)"),
    Step("notify", KP_READY, NOTIFIED,
         reads="deals, quotes, kp_files",
         writes="notifications (idempotency_key unique)"),
)

STEP_BY_NAME = {step.name: step for step in STEPS}


def analysis_facts(result: object) -> dict:
    """The fact fields of an `analyses.result`: `read_docs` nests them under "facts" (next to docs, status,
    doc_risks); `classify` keeps them at the top level. Every reader of lot facts goes through this."""
    if not isinstance(result, dict):
        return {}
    nested = result.get("facts")
    return nested if isinstance(nested, dict) else result

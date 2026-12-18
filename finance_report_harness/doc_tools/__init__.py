"""Multi-format read-only document inspection tools and in-loop mathematical reconciler."""
from finance_report_harness.doc_tools.evidence_registry import VALID_EVIDENCE_KINDS, EvidenceRef, EvidenceRegistry
from finance_report_harness.doc_tools.html_ixbrl import (
    extract_html_ixbrl_period_windows,
    extract_html_tables_and_ixbrl,
    html_outline,
    inspect_ixbrl_coverage,
    reverify_unverified_periods_from_html_ixbrl,
    search_html,
)
from finance_report_harness.doc_tools.pdf_inspector import (
    pdf_outline,
    pdf_table_grid,
    read_pdf_page,
    render_crop,
    reverify_unverified_periods_from_pdf,
    search_pdf,
)
from finance_report_harness.doc_tools.reconciler import (
    IXBRL_L1_ALLOWLIST_VERSION,
    STANDARD_IXBRL_AXES,
    STANDARD_IXBRL_L1_CONCEPTS,
    reconcile_submitted_facts,
)

__all__ = [
    "VALID_EVIDENCE_KINDS",
    "EvidenceRef",
    "EvidenceRegistry",
    "IXBRL_L1_ALLOWLIST_VERSION",
    "STANDARD_IXBRL_AXES",
    "STANDARD_IXBRL_L1_CONCEPTS",
    "extract_html_ixbrl_period_windows",
    "extract_html_tables_and_ixbrl",
    "html_outline",
    "inspect_ixbrl_coverage",
    "reverify_unverified_periods_from_html_ixbrl",
    "search_html",
    "pdf_outline",
    "pdf_table_grid",
    "read_pdf_page",
    "render_crop",
    "reverify_unverified_periods_from_pdf",
    "search_pdf",
    "reconcile_submitted_facts",
]

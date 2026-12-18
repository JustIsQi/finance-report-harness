"""Native-Source Agent Extraction & Compiler-JSON Synthesis Engine."""
from __future__ import annotations

from finance_report_harness.source_extractor.adapter import (
    EXTRACTOR_VERSION,
    SourceExtractionOutput,
    SourceExtractionRequest,
    compile_committed_facts_to_graph_json,
)
from finance_report_harness.source_extractor.extractor import extract_from_native_source

__all__ = [
    "EXTRACTOR_VERSION",
    "SourceExtractionRequest",
    "SourceExtractionOutput",
    "compile_committed_facts_to_graph_json",
    "extract_from_native_source",
]

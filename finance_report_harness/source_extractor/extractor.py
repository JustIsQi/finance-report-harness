"""Native-Source Agent Extraction Orchestrator.

Runs ``AgentSessionRunner`` directly over frozen PDF or HTML/iXBRL filings,
handles compact HTML/iXBRL tool responses,
multi-cluster PDF / multi-table HTML sub-session partitioning, disk caching,
and deterministic compilation into Layer-2-ready JSON via
``finance_report_harness.source_extractor.adapter``.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import copy
from dataclasses import replace
import functools
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Callable, Collection, Mapping, Optional, Sequence
import unicodedata

from finance_report_harness.agent_runtime.budget import SessionBudget
from finance_report_harness.agent_runtime.session import AgentSessionRunner
from finance_report_harness.doc_tools.evidence_registry import EvidenceRegistry
from finance_report_harness.doc_tools.exhibit21_parser import (
    ExhibitDomScopes,
    is_explicit_subsidiary_exhibit_slice_cue,
    is_standalone_subsidiary_exhibit_path,
    locate_exhibit_dom_scopes,
    parse_subsidiary_exhibit_html,
    split_pdf_page_lines_by_parent_notes,
)
from finance_report_harness.doc_tools.source_role import (
    classify_block_source_role,
    evaluate_ref_source_scope,
    infer_filing_industry,
)
from finance_report_harness.source_extractor.adapter import (
    EXTRACTOR_VERSION,
    SourceExtractionOutput,
    SourceExtractionRequest,
    _extract_entity_number_tokens,
    _normalize_section_name,
    build_per_page_outputs,
    clean_entity_name,
    compile_committed_facts_to_graph_json,
    is_filtered_negative_entity,
    subsidiary_identity_key,
)
from finance_report_harness.source_extractor.prompts import (
    build_schema_spec,
    build_system_prompt,
    build_user_prompt,
    parse_page_range,
    parse_table_hints,
)

DEFAULT_MAX_STEPS = 64
DEFAULT_MAX_CROPS = 12
DEFAULT_MAX_TOTAL_TOKENS = 2_500_000
DEFAULT_MAX_WALL_SECONDS = 900.0
DEFAULT_HTML_MAX_TABLES_NO_TARGET = 4

_SINGLE_TABLE_ID_RE = re.compile(r"^\s*(?:tables?[_\s-]*|#)?(\d+)\s*$", re.I)
_REF_STR_KEYS = ("ref_id", "evidence_ref_id", "text_ref_id", "header_ref_id", "unit_ref_id")
_REF_LIST_KEYS = ("ref_ids", "evidence_ref_ids", "evidence_refs")
_TRANSIENT_SUBSESSION_ERR_RE = re.compile(
    r"APIError|连接中断|Connection|timeout|timed\s*out|RemoteProtocolError",
    re.I,
)


def _sha256_file(path: Optional[Path]) -> str:
    if path is None or not path.is_file():
        return ""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_source_type_and_paths(
    request: SourceExtractionRequest,
) -> tuple[str, Optional[Path], Optional[Path]]:
    pdf_path = Path(request.pdf_path) if request.pdf_path is not None else None
    html_path = Path(request.html_path) if request.html_path is not None else None
    src_type = str(request.source_type or "").strip().lower()
    if src_type not in {"pdf", "html_ixbrl"}:
        if html_path is not None and pdf_path is None:
            src_type = "html_ixbrl"
        elif pdf_path is not None:
            src_type = "pdf"
        elif html_path is not None:
            src_type = "html_ixbrl"
        else:
            src_type = "pdf"
    return src_type, pdf_path, html_path


def _normalize_single_table_id(target_id: Optional[str]) -> Optional[str]:
    if target_id is None:
        return None
    raw = str(target_id).strip()
    if not raw:
        return None
    m = _SINGLE_TABLE_ID_RE.match(raw)
    if m:
        return f"table_{int(m.group(1)):04d}"
    return raw


def compact_html_table_payload(
    raw_payload: Mapping[str, Any],
    *,
    graph: str = "",
) -> dict[str, Any]:
    """Strip duplicate grids, contexts, empty cells, and verbose iXBRL blobs from HTML table tool output."""
    compact_tables: list[dict[str, Any]] = []
    for tbl in raw_payload.get("tables") or ():
        if not isinstance(tbl, Mapping):
            continue
        compact_rows: list[list[dict[str, Any]]] = []
        for r_idx, row in enumerate(tbl.get("rows") or ()):
            if not isinstance(row, list):
                continue
            row_cells: list[dict[str, Any]] = []
            for c_idx, cell in enumerate(row):
                if not isinstance(cell, Mapping) or cell.get("is_span_continuation"):
                    continue
                txt = str(cell.get("text") or "").strip()
                ix_list = [f for f in (cell.get("ixbrl_facts") or ()) if isinstance(f, Mapping)]
                if not txt and not ix_list:
                    continue
                c_entry: dict[str, Any] = {
                    "r": r_idx,
                    "c": c_idx,
                    "text": txt,
                    "ref_id": cell.get("ref_id"),
                }
                if ix_list:
                    f0 = ix_list[0]
                    p0 = f0.get("period") if isinstance(f0.get("period"), Mapping) else {}
                    ix_obj = {
                        k: v
                        for k, v in (
                            ("concept", f0.get("concept")),
                            ("scale", f0.get("scale")),
                            ("unit", f0.get("unit")),
                            ("sign", f0.get("sign") or None),
                            ("start", p0.get("start_date")),
                            ("end", p0.get("end_date")),
                            ("instant", p0.get("instant")),
                            ("dims", f0.get("dimensions") or None),
                        )
                        if v is not None
                    }
                    c_entry["ix"] = ix_obj
                    if len(ix_list) > 1:
                        c_entry["extra_ix"] = [
                            {
                                k: v
                                for k, v in (
                                    ("ref_id", fi.get("ref_id")),
                                    ("text", fi.get("raw_text")),
                                    ("concept", fi.get("concept")),
                                    ("scale", fi.get("scale")),
                                    ("unit", fi.get("unit")),
                                    ("sign", fi.get("sign") or None),
                                    ("start", (fi.get("period") or {}).get("start_date") if isinstance(fi.get("period"), Mapping) else None),
                                    ("end", (fi.get("period") or {}).get("end_date") if isinstance(fi.get("period"), Mapping) else None),
                                    ("instant", (fi.get("period") or {}).get("instant") if isinstance(fi.get("period"), Mapping) else None),
                                )
                                if v is not None
                            }
                            for fi in ix_list[1:]
                        ]
                row_cells.append(c_entry)
            if row_cells:
                compact_rows.append(row_cells)
        raw_header_paths = tbl.get("header_paths")
        column_headers: dict[str, str] = {}
        if isinstance(raw_header_paths, Sequence) and not isinstance(raw_header_paths, (str, bytes)):
            for c_idx, hp in enumerate(raw_header_paths):
                if isinstance(hp, (list, tuple)):
                    lbl = " | ".join(str(x).strip() for x in hp if str(x).strip())
                else:
                    lbl = str(hp or "").strip()
                if lbl:
                    column_headers[f"c{c_idx}"] = lbl
        compact_entry: dict[str, Any] = {
            "table_id": tbl.get("table_id"),
            "title": tbl.get("title"),
            "row_count": tbl.get("row_count"),
            "col_count": tbl.get("col_count"),
            "header_paths": raw_header_paths,
            "rows": compact_rows,
        }
        if column_headers:
            compact_entry["column_headers"] = column_headers
        if tbl.get("source_role") is not None:
            compact_entry["source_role"] = tbl.get("source_role")
        if tbl.get("source_scope_hint") is not None:
            compact_entry["source_scope_hint"] = tbl.get("source_scope_hint")
        if tbl.get("source_title") is not None:
            compact_entry["source_title"] = tbl.get("source_title")
        if tbl.get("preceding_context"):
            compact_entry["preceding_context"] = list(tbl["preceding_context"])
        if tbl.get("footnotes"):
            compact_entry["footnotes"] = list(tbl["footnotes"])
        try:
            from finance_report_harness.doc_tools.html_ixbrl import build_ixbrl_table_structured_digest

            ix_digest = build_ixbrl_table_structured_digest(
                tbl,
                source_role=tbl.get("source_role"),
            )
            alerts: list[str] = []
            if isinstance(ix_digest, Mapping):
                alerts.extend(
                    str(a)
                    for a in (ix_digest.get("routing_alerts") or ())
                    if str(a).startswith("INCOME_STATEMENT_PRODUCT_AXIS_DETECTED")
                )
            # Detect 2D Segment x Geography/Customer/Product iXBRL matrices (never inject into supply)
            if str(graph or "").strip().lower() != "supply":
                two_d_rev_cnt = 0
                one_d_geo_cust_cnt = 0
                two_d_cust_prod_cnt = 0
                one_d_cust_prod_cnt = 0
                for raw_row in (tbl.get("rows") or ()):
                    for raw_cell in (raw_row if isinstance(raw_row, Sequence) else ()):
                        if not isinstance(raw_cell, Mapping):
                            continue
                        for fi in (raw_cell.get("ixbrl_facts") or ()):
                            if not isinstance(fi, Mapping):
                                continue
                            c_low = str(fi.get("concept") or "").lower()
                            if "revenue" not in c_low and "sales" not in c_low:
                                continue
                            dims = fi.get("dimensions") if isinstance(fi.get("dimensions"), Mapping) else {}
                            if not dims:
                                continue
                            axes_low = [str(ax).lower() for ax in dims.keys()]
                            has_seg = any("segment" in ax for ax in axes_low)
                            has_geo = any("geograph" in ax or "country" in ax for ax in axes_low)
                            has_cust_conc = any(
                                "majorcustomer" in ax
                                or "customer" in ax
                                or "concentration" in ax
                                for ax in axes_low
                            )
                            has_geo_or_cust = has_geo or any("majorcustomer" in ax or "customer" in ax for ax in axes_low)
                            if has_seg and has_geo_or_cust:
                                two_d_rev_cnt += 1
                            elif has_geo_or_cust and not has_seg and len(dims) == 1:
                                one_d_geo_cust_cnt += 1
                            if has_seg and has_cust_conc:
                                two_d_cust_prod_cnt += 1
                            elif has_cust_conc and not has_seg and len(dims) == 1:
                                one_d_cust_prod_cnt += 1
                if two_d_rev_cnt >= 4 and one_d_geo_cust_cnt == 0:
                    alerts.append(
                        "2D_SEGMENT_X_GEO_OR_CUSTOMER_MATRIX_NO_1D_TOTAL: This table has 2D Segment x Geography/Customer "
                        "iXBRL cells and NO 1D company-wide Geography/Customer total column — emit every 2D row prefixed "
                        "as '<Segment> - <Region/Customer>' across all comparative periods."
                    )
                elif two_d_cust_prod_cnt >= 6 and one_d_cust_prod_cnt >= 2:
                    alerts.append(
                        "2D_SEGMENT_X_CUSTOMER_OR_PRODUCT_MATRIX_WITH_1D_TOTAL: This table has BOTH 2D Segment x "
                        "Customer/Product cells AND 1D company-wide Total rows — emit EVERY 2D cell prefixed as "
                        "'<Segment> - <Customer/Product>' AND EVERY 1D company-wide Customer/Product Total row "
                        "(as '<Customer/Product>') into products_services across all comparative periods."
                    )
            if alerts:
                compact_entry["ixbrl_routing_alerts"] = alerts
        except Exception:
            pass
        compact_tables.append(compact_entry)

    return {
        "table_count": len(compact_tables),
        "tables": compact_tables,
    }


def _filter_accepted_kwargs(target: Callable[..., Any], kwargs: Mapping[str, Any]) -> dict[str, Any]:
    try:
        sig = inspect.signature(target)
    except (TypeError, ValueError):
        return dict(kwargs)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return dict(kwargs)
    return {k: v for k, v in kwargs.items() if k in sig.parameters}


def make_compact_html_table_handler(
    html_text: str,
    registry: EvidenceRegistry,
    *,
    allowed_table_ids: Optional[Sequence[str]] = None,
    graph: str = "",
    form: str = "",
    industry: str = "",
    excluded_table_ids: Optional[Collection[str]] = None,
    exhibit_table_roles: Optional[Mapping[str, str]] = None,
    exhibit_scopes: Optional[Any] = None,
    exclude_exhibit_roles: Collection[str] = frozenset(),
) -> Callable[..., dict[str, Any]]:
    """Build a compact ``html_table_and_ixbrl`` handler that still registers full ``EvidenceRef``s."""
    excl_roles_frozen = frozenset(str(r).strip() for r in (exclude_exhibit_roles or ()) if str(r).strip())
    immutable_excl_set: set[str] = {
        norm for raw_id in (excluded_table_ids or ()) if (norm := _normalize_single_table_id(raw_id))
    }
    if exhibit_scopes is not None and excl_roles_frozen:
        for tid_k, r_val in (getattr(exhibit_scopes, "table_roles", None) or {}).items():
            if r_val in excl_roles_frozen and (norm_k := _normalize_single_table_id(tid_k)):
                immutable_excl_set.add(norm_k)
        if getattr(exhibit_scopes, "fail_closed_tail_start_ordinal", None) is not None:
            for tid_k in getattr(exhibit_scopes, "excluded_table_ids", None) or ():
                if norm_k := _normalize_single_table_id(tid_k):
                    immutable_excl_set.add(norm_k)
    immutable_excl = frozenset(immutable_excl_set)
    allowed_set = frozenset(
        norm
        for raw_id in (allowed_table_ids or ())
        if (norm := _normalize_single_table_id(raw_id)) and norm not in immutable_excl
    )

    def _handle_html_table_and_ixbrl(
        target_id: Optional[str] = None,
        max_tables: Optional[int] = None,
    ) -> dict[str, Any]:
        from finance_report_harness.doc_tools.html_ixbrl import extract_html_tables_and_ixbrl

        norm_target = _normalize_single_table_id(target_id)
        if norm_target is not None and norm_target in immutable_excl:
            return {
                "error": "target_id_out_of_scope",
                "requested_target_id": norm_target,
                "excluded_exhibit": True,
                "allowed_table_ids": sorted(allowed_set),
                "tables": [],
                "hint": (
                    "The requested table belongs to an excluded SEC Exhibit and is out of scope for this task. "
                    "Inspect only main-filing tables in scope."
                ),
            }
        if allowed_set and (norm_target is None or norm_target not in allowed_set):
            return {
                "error": "target_id_out_of_scope",
                "requested_target_id": norm_target,
                "allowed_table_ids": sorted(allowed_set),
                "tables": [],
                "hint": (
                    "This task is strictly scoped to the tables listed in allowed_table_ids. "
                    "Inspect ONLY those allowed tables, submit all verified facts from them via submit_facts, "
                    "and finish with declare_coverage."
                ),
            }
        if norm_target is None:
            eff_max = (
                DEFAULT_HTML_MAX_TABLES_NO_TARGET
                if max_tables is None
                else max(1, min(int(max_tables), DEFAULT_HTML_MAX_TABLES_NO_TARGET))
            )
        else:
            eff_max = 1 if max_tables is None else max(1, int(max_tables))

        ext_kwargs = _filter_accepted_kwargs(
            extract_html_tables_and_ixbrl,
            {
                "target_id": norm_target,
                "max_tables": eff_max,
                "registry": registry,
                "graph": graph,
                "form": form,
                "industry": industry,
                "excluded_table_ids": immutable_excl or None,
                "exhibit_table_roles": exhibit_table_roles,
                "exhibit_scopes": exhibit_scopes,
                "exclude_exhibit_roles": excl_roles_frozen,
            },
        )
        raw = extract_html_tables_and_ixbrl(html_text, **ext_kwargs)
        return compact_html_table_payload(raw, graph=graph)

    return _handle_html_table_and_ixbrl


def make_scoped_html_outline_handler(
    html_text: str,
    *,
    excluded_table_ids: Optional[Collection[str]] = None,
    exhibit_table_roles: Optional[Mapping[str, str]] = None,
    exhibit_scopes: Optional[Any] = None,
    exclude_exhibit_roles: Collection[str] = frozenset(),
) -> Callable[..., dict[str, Any]]:
    """Build an Exhibit-scoped ``doc_outline`` handler for HTML filings."""
    excl_ids = frozenset(
        norm for raw_id in (excluded_table_ids or ()) if (norm := _normalize_single_table_id(raw_id))
    )
    excl_roles = frozenset(str(r).strip() for r in (exclude_exhibit_roles or ()) if str(r).strip())

    def _handle_doc_outline(**_kwargs: Any) -> dict[str, Any]:
        from finance_report_harness.doc_tools.html_ixbrl import html_outline

        ol_kwargs = _filter_accepted_kwargs(
            html_outline,
            {
                "excluded_table_ids": excl_ids or None,
                "exhibit_table_roles": exhibit_table_roles,
                "exhibit_scopes": exhibit_scopes,
                "exclude_exhibit_roles": excl_roles,
            },
        )
        return {"source": "html", "outline": html_outline(html_text, **ol_kwargs)}

    return _handle_doc_outline


def make_scoped_html_search_handler(
    html_text: str,
    registry: EvidenceRegistry,
    *,
    graph: str = "",
    form: str = "",
    industry: str = "",
    excluded_table_ids: Optional[Collection[str]] = None,
    exhibit_table_roles: Optional[Mapping[str, str]] = None,
    exhibit_scopes: Optional[Any] = None,
    exclude_exhibit_roles: Collection[str] = frozenset(),
) -> Callable[..., dict[str, Any]]:
    """Build an Exhibit-scoped ``search_source`` handler for HTML filings (preserving repo defaults)."""
    excl_ids = frozenset(
        norm for raw_id in (excluded_table_ids or ()) if (norm := _normalize_single_table_id(raw_id))
    )
    excl_roles = frozenset(str(r).strip() for r in (exclude_exhibit_roles or ()) if str(r).strip())

    def _handle_search_source(
        query: str = "",
        mode: str = "literal",
        max_hits: int = 30,
        **_extra: Any,
    ) -> dict[str, Any]:
        from finance_report_harness.doc_tools.html_ixbrl import search_html

        cand_kw: dict[str, Any] = {
            "mode": str(mode or "literal"),
            "max_hits": int(max_hits if max_hits is not None else 30),
            "registry": registry,
            "excluded_table_ids": excl_ids or None,
            "exhibit_table_roles": exhibit_table_roles,
            "exhibit_scopes": exhibit_scopes,
            "exclude_exhibit_roles": excl_roles,
            "graph": graph,
            "form": form,
            "industry": industry,
        }
        if "timeout_seconds" in _extra and _extra["timeout_seconds"] is not None:
            cand_kw["timeout_seconds"] = float(_extra["timeout_seconds"])
        s_kwargs = _filter_accepted_kwargs(search_html, cand_kw)
        hits = search_html(html_text, str(query or ""), **s_kwargs)
        return {"source": "html", "hits": hits}

    return _handle_search_source


def partition_pdf_page_clusters(
    pages: Sequence[int],
    *,
    max_gap: int = 2,
    max_cluster_size: int = 4,
) -> list[list[int]]:
    """Split sorted PDF page numbers into focused clusters when ``gap > max_gap`` or size ``> max_cluster_size``."""
    clean = sorted({int(p) for p in pages if int(p) > 0})
    if not clean:
        return []
    clusters: list[list[int]] = [[clean[0]]]
    for pg in clean[1:]:
        cur = clusters[-1]
        if (pg - cur[-1] > max_gap) or (len(cur) >= max_cluster_size):
            clusters.append([pg])
        else:
            cur.append(pg)
    return clusters


_PLURAL_TABLES_INTRO_RE = re.compile(
    r"\b(?:following|below)\s+tables\b|\btables\s+(?:below|present|summarize|set\s+forth|show)\b|"
    r"\bbusiness\s+segment\s+results\b",
    re.I,
)
_NEW_NOTE_HEADING_RE = re.compile(r"^\s*(?:note\s+\d+\b|item\s+\d+[a-z]?\b)", re.I)
_HEADING_NUMBER_STRIP_RE = re.compile(
    r"\b(?:note|item|part|table|schedule)\s+\d+[a-z]?\b|\b(?:19|20)\d{2}\b",
    re.I,
)
_FOOTNOTE_STUB_PREFIX_RE = re.compile(r"^\s*(?:\(\d+\)|\[\d+\]|\d+\.\s|[*†‡])")
_STANDALONE_YEAR_RE = re.compile(r"^20\d{2}$")
_ZERO_WIDTH_WS_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\xa0\s]+")
_YEAR_TOKEN_RE = re.compile(r"\b(20\d{2})\b")
_INCOME_STMT_TITLE_RE = re.compile(r"state\s*ments?\s+of\s+(?:consolidated\s+)?(?:operations|income|earnings)", re.I)
_PRIMARY_INCOME_STMT_HEADING_RE = re.compile(
    r"(?:unaudited\s+)?(?:condensed\s+)?(?:"
    r"consolidated\s+state\s*ments?\s+of\s+(?:operations|income|earnings)|"
    r"state\s*ments?\s+of\s+consolidated\s+(?:operations|income|earnings)"
    r")\b",
    re.I,
)
_COMPREHENSIVE_INCOME_HEADING_RE = re.compile(
    r"(?:condensed\s+)?(?:consolidated\s+state\s*ments?\s+of\s+comprehensive\s+(?:income|loss)|"
    r"state\s*ments?\s+of\s+consolidated\s+comprehensive\s+(?:income|loss))\b",
    re.I,
)
_DECOY_FOOTNOTE_INCOME_REF_RE = re.compile(
    r"\b(?:following|below)\s+tables?\b|\bfollowing\s+is\b|\bsummary\s+of\b|\bselected\s+financial\b|"
    r"\btable\s+of\s+contents\b|\bindex\s+to\b|"
    r"\bon\s+(?:our|the)\s+(?:condensed\s+)?consolidated\s+state\s*ments?\b|"
    r"\bincluded\s+(?:in|on)\s+(?:our|the)\b|\breflected\s+in\b|\brelated\s+to\b|\bimpact\s+of\b|"
    r"\breconciliation\s+of\b|\bsupplemental\b",
    re.I,
)
_NON_INCOME_PRIMARY_STMT_RE = re.compile(
    r"\bbalance\s+sheets?\b|\bcash\s+flows?\b|\b(?:stockholders|shareholders)['’]?\s+equity\b|"
    r"\bchanges\s+in\s+(?:stockholders|shareholders|equity)\b|\bfinancial\s+position\b",
    re.I,
)
_DECOY_OVERSEA_TABLE_RE = re.compile(
    r"\bimpact\s+of\s+(?:our\s+)?use\s+of\s+derivative\b|\bhedge\s+impacts?\b|\bundesignated\s+derivative\b|"
    r"\bincome\s+tax\s+expense\s*\(benefit\)\s+reflected\s+in\b|\bderivative\s+instruments?\b",
    re.I,
)
_COMBINED_PNL_REV_RE = re.compile(r"\b(?:total\s+revenues?|net\s+sales|total\s+net\s+sales|revenues)\b", re.I)
_COMBINED_PNL_EARN_RE = re.compile(r"\b(?:operating\s+(?:income|earnings|profit)|net\s+(?:income|earnings))\b", re.I)
_PERIOD_HEADING_ONLY_RE = re.compile(
    r"^(?:(?:for\s+the\s+)?(?:three|six|nine|twelve)\s+months?\s+ended|years?\s+ended|quarter\s+ended)\b",
    re.I,
)
_CONTINUED_TITLE_RE = re.compile(r"\(\s*continued\s*\)\s*$", re.I)
_WORLDWIDE_CAP_SUMMARY_RE = re.compile(
    r"\b(?:worldwide|total\s+(?:company|consolidated|production|average\s+daily)|average\s+daily\s+(?:net\s+)?production|"
    r"average\s+net\s+production|summary\s+operating\s+statistics|consolidated\s+results|"
    r"consolidated\s+production|crude\s+oil\b.*\bnatural\s+gas\s+liquids)\b",
    re.I,
)
_HTML_PROVED_RESERVES_TITLE_RE = re.compile(
    r"(?:net\s+proved\s+reserves|proved\s+(?:developed|undeveloped)?\s*reserves|oil\s+and\s+gas\s+reserves|"
    r"mineral\s+reserves|standardized\s+measure)",
    re.I,
)
_HTML_CAPACITY_PROD_TITLE_RE = re.compile(
    r"(?:production|sales\s+volume|throughput|average\s+daily|capacity|deliveries|operating\s+volumes|operating\s+statistics|\bmbd\b|\bmboe/d\b)",
    re.I,
)
_PDF_TOC_TITLE_RE = re.compile(r"(?:目\s*[錄录]|table\s+of\s+contents|\bcontents\b)", re.I)
_PDF_TOC_SPACED_DOT_RE = re.compile(r"(?:\.\s*){5,}|…{2,}")
_PDF_INCOME_STMT_PAGE_RE = re.compile(
    r"(?:合并利润表|合併利潤表|合併收入表|合并收入表|中期合併收入表|中期合并收入表|"
    r"合併損益表|簡明合併損益表|簡明合併收益表|綜合損益表|簡明綜合損益表|簡明綜合收益表|"
    r"綜合收益表|綜合收入表|簡明綜合收入表|"
    r"consolidated\s+statements?\s+of\s+(?:profit\s+or\s+loss|income|operations))",
    re.I,
)


def _clean_outline_title(s: Any) -> str:
    return _ZERO_WIDTH_WS_RE.sub(" ", str(s or "")).strip()


def _is_html_heading_stub(tbl: Mapping[str, Any]) -> bool:
    """Return True when a <=3-row HTML table is a heading/banner/layout stub (even with colspan)."""
    rc = int(tbl.get("row_count") or 0)
    if rc <= 0 or rc > 3:
        return False
    unique_texts: set[str] = set()
    data_num_cells = 0
    for row in tbl.get("grid") or ():
        prev_txt = None
        for cell in row:
            txt = _clean_outline_title(cell)
            if not txt or txt == prev_txt:
                continue
            prev_txt = txt
            unique_texts.add(txt)
            stripped = _HEADING_NUMBER_STRIP_RE.sub("", txt)
            if re.search(r"\d", stripped):
                data_num_cells += 1
    return len(unique_texts) <= 2 or data_num_cells == 0


def _html_table_top_text(tbl: Mapping[str, Any], max_rows: int = 4) -> str:
    parts: list[str] = []
    seen_hdr: set[str] = set()
    for ctx_item in (tbl.get("preceding_context") or ()):
        ctx_clean = _clean_outline_title(ctx_item)
        if ctx_clean and ctx_clean not in seen_hdr:
            seen_hdr.add(ctx_clean)
            parts.append(ctx_clean)
    title = _clean_outline_title(tbl.get("title"))
    if title and title not in seen_hdr:
        seen_hdr.add(title)
        parts.append(title)
    for row in (tbl.get("grid") or ())[:max_rows]:
        prev_txt = None
        for cell in row:
            txt = _clean_outline_title(cell)
            if txt and txt != prev_txt:
                prev_txt = txt
                parts.append(txt)
    return " ".join(parts)


def _html_table_header_signature(tbl: Optional[Mapping[str, Any]]) -> tuple[str, ...]:
    """Return canonical non-numeric header cell tuple from the first >=4-cell header row."""
    if tbl is None:
        return ()
    for row in (tbl.get("grid") or ())[:4]:
        toks: list[str] = []
        prev_t = None
        for cell in row:
            txt = _clean_outline_title(cell)
            if not txt or txt == prev_t:
                continue
            prev_t = txt
            if re.fullmatch(r"[\s($¥￥€£+-]*\d[\d,.]*(?:\.\d+)?[)%％\s]*", txt):
                continue
            toks.append(txt.casefold())
        if len(toks) >= 4:
            return tuple(toks[:8])
    return ()


def _html_table_row_labels(tbl: Optional[Mapping[str, Any]]) -> set[str]:
    """Return lowercased non-numeric left-column row labels of an HTML table (skipping Workiva spacer cols)."""
    if tbl is None:
        return set()
    labels: set[str] = set()
    for row in (tbl.get("grid") or ())[1:]:
        for cell in row:
            txt = _clean_outline_title(cell)
            if not txt:
                continue
            if re.fullmatch(r"[\s($¥￥€£+-]*\d[\d,.]*(?:\.\d+)?[)%％\s]*", txt):
                break
            if len(txt) >= 3:
                labels.add(txt.casefold())
                break
    return labels


def _html_tables_share_structure(tbl_a: Optional[Mapping[str, Any]], tbl_b: Optional[Mapping[str, Any]]) -> bool:
    """Return True when two HTML tables share >=4 header cells or >=3 identical row labels."""
    if tbl_a is None or tbl_b is None:
        return False
    sig_a = _html_table_header_signature(tbl_a)
    sig_b = _html_table_header_signature(tbl_b)
    if len(sig_a) >= 4 and sig_a == sig_b:
        return True
    lbl_a = _html_table_row_labels(tbl_a)
    lbl_b = _html_table_row_labels(tbl_b)
    if not lbl_a or not lbl_b:
        return False
    overlap = len(lbl_a & lbl_b)
    min_sz = min(len(lbl_a), len(lbl_b))
    return overlap >= 3 and (overlap / max(1, min_sz)) >= 0.50


def _is_pdf_toc_page_text(text: str) -> bool:
    if not text:
        return False
    leader_hits = len(_PDF_TOC_SPACED_DOT_RE.findall(text))
    if leader_hits >= 3:
        return True
    first_lines = "\n".join(text.splitlines()[:12])
    if _PDF_TOC_TITLE_RE.search(first_lines) and (
        leader_hits >= 1 or len(re.findall(r"(?m)^\s*.{2,80}\s+\d{1,3}\s*$", text)) >= 8
    ):
        return True
    return False


def _count_numeric_tokens_no_regex(text: str) -> int:
    cnt = 0
    in_num = False
    for ch in text or "":
        if "0" <= ch <= "9":
            if not in_num:
                cnt += 1
                in_num = True
        elif in_num and ch in {",", "."}:
            continue
        else:
            in_num = False
    return cnt


def _candidate_pdf_heading_lines(lines: Sequence[str]) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for idx, raw in enumerate(lines or ()):
        s = str(raw or "").strip()
        if not s or len(s) < 2 or len(s) > 95 or "|" in s:
            continue
        if any(ch.isalpha() or ("\u4e00" <= ch <= "\u9fff") for ch in s):
            out.append((idx, s))
    return out


_OVERSEA_ALLOWED_BREAKDOWN_ROLES = frozenset({
    "business_breakdown",
    "segment_or_disaggregation",
    "operating_kpi",
    "customer_or_supplier",
})
_OVERSEA_HARD_EXCLUDED_BREAKDOWN_ROLES = frozenset({
    "statement_total_only",
    "parent_statement",
    "financial_summary",
    "financial_restatement",
    "excluded_note",
    "exhibit",
    "subsidiary_exhibit",
    "glossary_reference",
    "cip_detail",
    "supply_disclosure",
    "company_profile",
    "physical_or_project",
})
_CAPACITY_ALLOWED_DISCOVERY_ROLES = frozenset({"physical_or_project", "cip_detail"})
_SUPPLY_ALLOWED_DISCOVERY_ROLES = frozenset({
    "company_profile",
    "customer_or_supplier",
    "supply_disclosure",
    "business_breakdown",
})


def _scan_oversea_pdf_doc(
    doc: Any,
    *,
    min_page: int = 1,
    max_page: Optional[int] = None,
    form: str = "",
    industry: str = "",
) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {
        "consolidated_pnl": [],
        "mda_revenue_breakdown": [],
        "segment_and_revenue_notes": [],
    }
    n_pages = len(doc)
    if n_pages <= 0:
        return out
    lo = max(1, int(min_page))
    hi = min(n_pages, int(max_page) if max_page is not None else n_pages)
    if lo > hi:
        return out

    front_cutoff = max(25, int(n_pages * 0.45))
    report_part = "consolidated"
    last_cons_pg = hi
    for pre_idx in range(0, lo - 1):
        pre_txt = doc[pre_idx].get_text("text") or ""
        _, _, saw_pre_parent = split_pdf_page_lines_by_parent_notes(pre_txt)
        if saw_pre_parent and (pre_idx + 1) >= max(3, int(n_pages * 0.40)):
            report_part = "parent_notes"
            last_cons_pg = pre_idx
            break

    pnl_scored: list[tuple[int, int]] = []
    mda_scored: list[tuple[int, int]] = []
    seg_scored: list[tuple[int, int]] = []
    seg_note_scored: list[tuple[int, int]] = []
    rev_note_scored: list[tuple[int, int]] = []

    for pg in range(lo, hi + 1):
        txt = doc[pg - 1].get_text("text") or ""
        if not txt or _is_pdf_toc_page_text(txt):
            continue
        cons_lines, _parent_lines, saw_parent_heading = split_pdf_page_lines_by_parent_notes(txt)
        if report_part == "parent_notes":
            cons_lines = []
        cons_txt = "\n".join(cons_lines)
        if saw_parent_heading and report_part != "parent_notes" and (pg >= max(3, int(n_pages * 0.40)) or n_pages <= 20):
            report_part = "parent_notes"
            last_cons_pg = pg if cons_txt.strip() else max(lo, pg - 1)

        if not cons_txt.strip():
            continue

        head_lines = "\n".join(cons_lines[:10])
        num_tokens = _count_numeric_tokens_no_regex(cons_txt)
        if num_tokens < 8:
            continue

        cand_headings = _candidate_pdf_heading_lines(cons_lines)
        page_roles: list[str] = []
        for l_idx, h_str in cand_headings[:28]:
            win_lines = cons_lines[l_idx + 1 : l_idx + 10]
            blk = classify_block_source_role(
                graph="oversea",
                title=h_str,
                block_lines=win_lines,
                report_part="consolidated",
                form=form,
                industry=industry,
            )
            if blk.source_role != "unknown":
                page_roles.append(blk.source_role)

        has_allowed_breakdown_block = any(r in _OVERSEA_ALLOWED_BREAKDOWN_ROLES for r in page_roles)
        has_only_excluded_blocks = bool(page_roles) and not has_allowed_breakdown_block and all(
            r in _OVERSEA_HARD_EXCLUDED_BREAKDOWN_ROLES for r in page_roles
        )

        # 1. Primary Consolidated Income Statement (strictly for financial_performance only)
        if _AUTO_PDF_PNL_HEADING_RE.search(head_lines) or (
            _PDF_INCOME_STMT_PAGE_RE.search(cons_txt) and not _AUTO_PDF_PNL_DECOY_RE.search(head_lines)
        ):
            top_blk = classify_block_source_role(
                graph="oversea",
                title="\n".join(cons_lines[:4]),
                block_lines=cons_lines[1:12],
                report_part="consolidated",
                form=form,
                industry=industry,
            )
            if (
                not _AUTO_PDF_PARENT_ONLY_RE.search(head_lines)
                and not _AUTO_PDF_PNL_DECOY_RE.search(head_lines)
                and top_blk.source_role not in {"parent_statement", "financial_summary", "excluded_note", "exhibit", "financial_restatement"}
                and not top_blk.is_non_pnl_statement
            ):
                body_hits = len(_AUTO_PDF_PNL_BODY_RE.findall(cons_txt))
                if body_hits >= 2:
                    score = body_hits * 10 + (30 if _AUTO_PDF_PNL_HEADING_RE.search(head_lines) else 0)
                    pnl_scored.append((score, pg))

        # 2. Front-half MD&A revenue / cost / gross-margin breakdown (excluding pure restatements/excluded blocks)
        if (
            (pg <= front_cutoff or n_pages <= 30)
            and not has_only_excluded_blocks
            and (
                (_AUTO_PDF_MDA_REV_RE.search(cons_txt) and _AUTO_PDF_MDA_MARGIN_RE.search(cons_txt))
                or ("business_breakdown" in page_roles and _AUTO_PDF_MDA_MARGIN_RE.search(cons_txt))
            )
        ):
            m_score = len(_AUTO_PDF_MDA_MARGIN_RE.findall(cons_txt)) * 5 + min(num_tokens, 60)
            mda_scored.append((m_score, pg))

        # 3. Consolidated Financial Note Segment Reporting & Revenue Disaggregation (prior to parent_notes heading)
        if (
            not has_only_excluded_blocks
            and (_AUTO_PDF_SEG_NOTE_RE.search(cons_txt) or "segment_or_disaggregation" in page_roles)
            and not _AUTO_PDF_PNL_DECOY_RE.search(head_lines)
        ):
            if pg >= max(10, int(n_pages * 0.15)) or n_pages <= 40 or min_page > 1:
                s_hits = len(_AUTO_PDF_SEG_NOTE_RE.findall(cons_txt))
                s_score = (
                    max(1, s_hits) * 15
                    + min(num_tokens, 80)
                    + (20 if _AUTO_PDF_SEG_NOTE_RE.search(head_lines) else 0)
                    + (20 if has_allowed_breakdown_block else 0)
                )
                seg_scored.append((s_score, pg))
                txt_low = cons_txt.lower()
                if any(
                    kw in txt_low
                    for kw in ("分部报告", "分部報告", "分部资料", "分部資料", "分部信息", "经营分部", "經營分部", "报告分部", "報告分部", "segment")
                ):
                    seg_note_scored.append((s_score, pg))
                if any(
                    kw in txt_low
                    for kw in (
                        "营业收入和营业成本", "營業收入和營業成本", "客户合约收益", "客戶合約收益",
                        "收益分拆", "客户合同收入", "利息收入和利息支出", "利息收入及利息支出", "利息收入与利息支出",
                        "disaggregation of revenue", "contracts with customers",
                    )
                ):
                    rev_note_scored.append((s_score, pg))

    if pnl_scored:
        pnl_scored.sort(key=lambda pair: (-pair[0], pair[1]))
        top_pnl: list[int] = []
        for _sc, p in pnl_scored[:2]:
            if p not in top_pnl:
                top_pnl.append(p)
            if p + 1 <= hi and (p + 1) not in top_pnl:
                top_pnl.append(p + 1)
        out["consolidated_pnl"] = top_pnl[:4]

    if mda_scored:
        mda_scored.sort(key=lambda pair: (-pair[0], pair[1]))
        top_mda: list[int] = []
        for _sc, p in mda_scored[:2]:
            if p not in top_mda:
                top_mda.append(p)
            if p + 1 <= last_cons_pg and (p + 1) not in top_mda:
                top_mda.append(p + 1)
        out["mda_revenue_breakdown"] = top_mda[:4]

    max_cons_pg = min(hi, last_cons_pg)
    if seg_note_scored and rev_note_scored:
        rev_note_scored.sort(key=lambda pair: (-pair[0], pair[1]))
        seg_note_scored.sort(key=lambda pair: (-pair[0], pair[1]))
        balanced_spreads: list[int] = []
        p_rev = rev_note_scored[0][1]
        for cand_p in (p_rev, p_rev + 1):
            if lo <= cand_p <= max_cons_pg and cand_p not in balanced_spreads:
                balanced_spreads.append(cand_p)
        p_seg = seg_note_scored[0][1]
        for cand_p in (p_seg, p_seg + 1):
            if lo <= cand_p <= max_cons_pg and cand_p not in balanced_spreads:
                balanced_spreads.append(cand_p)
        for _sc, p in sorted(seg_scored, key=lambda pair: (-pair[0], pair[1])):
            if len(balanced_spreads) >= 4:
                break
            if lo <= p <= max_cons_pg and p not in balanced_spreads:
                balanced_spreads.append(p)
        out["segment_and_revenue_notes"] = balanced_spreads[:4]
    elif seg_scored:
        seg_scored.sort(key=lambda pair: (-pair[0], pair[1]))
        top_seg: list[int] = []
        for _sc, p in seg_scored[:4]:
            if lo <= p <= max_cons_pg and p not in top_seg:
                top_seg.append(p)
            if p + 1 <= max_cons_pg and (p + 1) not in top_seg and len(top_seg) < 6:
                top_seg.append(p + 1)
        out["segment_and_revenue_notes"] = top_seg[:4]
    return out


def _recover_oversea_pdf_toc_pages(
    pdf_path: Path,
    requested_pages: Sequence[int],
    *,
    form: str = "",
    industry: str = "",
) -> list[int]:
    """If any requested ``oversea`` PDF page is a Table-of-Contents page, recover whitelisted oversea pages
    (MD&A breakdown, Segment, Revenue Disaggregation) alongside the Primary Income Statement (<= 100-page cap)."""
    if not requested_pages or not pdf_path.is_file():
        return list(requested_pages)
    try:
        import pymupdf as fitz
    except ImportError:
        return list(requested_pages)

    out_pages = list(requested_pages)
    try:
        doc = fitz.open(str(pdf_path))
    except Exception:
        return list(requested_pages)
    try:
        n_pages = len(doc)
        toc_replaced: set[int] = set()
        for pg in list(requested_pages):
            if not (1 <= pg <= n_pages):
                continue
            txt = doc[pg - 1].get_text("text") or ""
            if not _is_pdf_toc_page_text(txt):
                continue
            hi = min(n_pages, pg + 100)
            recovered_any = False
            for cand_pg in range(pg + 1, hi + 1):
                c_txt = doc[cand_pg - 1].get_text("text") or ""
                if _is_pdf_toc_page_text(c_txt):
                    continue
                c_head = "\n".join(c_txt.splitlines()[:10])
                if _PDF_INCOME_STMT_PAGE_RE.search(c_txt) and not _AUTO_PDF_PARENT_ONLY_RE.search(c_head) and not _AUTO_PDF_PNL_DECOY_RE.search(c_head):
                    top_blk = classify_block_source_role(
                        graph="oversea",
                        title="\n".join(c_txt.splitlines()[:4]),
                        form=form,
                        industry=industry,
                    )
                    if top_blk.source_role not in {"parent_statement", "financial_summary", "excluded_note", "exhibit"} and not top_blk.is_non_pnl_statement:
                        if cand_pg not in out_pages:
                            out_pages.append(cand_pg)
                        recovered_any = True
                        break
            scanned = _scan_oversea_pdf_doc(doc, min_page=pg + 1, max_page=hi, form=form, industry=industry)
            for mda_pg in scanned.get("mda_revenue_breakdown", ())[:2]:
                if mda_pg > pg and mda_pg not in out_pages:
                    out_pages.append(mda_pg)
                recovered_any = True
            for seg_pg in scanned.get("segment_and_revenue_notes", ())[:4]:
                if seg_pg > pg and seg_pg not in out_pages:
                    out_pages.append(seg_pg)
                recovered_any = True
            if recovered_any:
                toc_replaced.add(pg)
        if toc_replaced:
            out_pages = [p for p in out_pages if p not in toc_replaced]
    finally:
        doc.close()
    return sorted(set(out_pages))


_AUTO_PDF_PNL_HEADING_RE = re.compile(
    r"(?:合并利润表|合併利潤表|綜合損益表|綜合收益表|合併損益表|綜合全面收益表|"
    r"consolidated\s+statements?\s+of\s+(?:profit\s+or\s+loss|operations|income|earnings|comprehensive\s+income))",
    re.I,
)
_AUTO_PDF_PARENT_ONLY_RE = re.compile(r"母公司利润表|母公司利潤表|company\s+income\s+statement", re.I)
_AUTO_PDF_PNL_DECOY_RE = re.compile(
    r"独立核数师报告|獨立核數師報告|审计报告|審計報告|财务摘要|財務摘要|financial\s+highlights|五年财务概要|五年財務概要",
    re.I,
)
_AUTO_PDF_PNL_BODY_RE = re.compile(
    r"(?:营业收入|營業收入|营业成本|營業成本|销售成本|銷售成本|除稅前溢利|除税前利润|"
    r"归属于母公司股东的净利润|本公司擁有人應佔|profit\s+for\s+the\s+(?:year|period)|net\s+income|operating\s+profit)",
    re.I,
)
_AUTO_PDF_MDA_REV_RE = re.compile(
    r"(?:主营业务|主營業務|营业收入|營業收入).{0,40}(?:分行业|分产品|分地区|构成|分部|分類|分產品|分地區)",
    re.I | re.S,
)
_AUTO_PDF_MDA_MARGIN_RE = re.compile(r"毛利率|营业成本|營業成本", re.I)
_AUTO_PDF_SEG_NOTE_RE = re.compile(
    r"(?:分部报告|分部報告|分部资料|分部資料|分部信息|经营分部|經營分部|报告分部|報告分部|"
    r"segment\s+(?:information|reporting|results?)|"
    r"营业收入和营业成本|營業收入和營業成本|客户合约收益|客戶合約收益|收益分拆|"
    r"來自客戶合約之(?:收入|收益)|客户合同收入|收入及分部資料|收益及分部資料|"
    r"利息收入[和及与]利息支出|"
    r"disaggregation\s+of\s+revenue|revenue\s+from\s+contracts\s+with\s+customers)",
    re.I,
)
_AUTO_HTML_SEG_DISAGG_RE = re.compile(
    r"(?:segment\s+(?:information|reporting|results?|revenue|operating|profit|loss|performance)|"
    r"reportable\s+segments?|operating\s+segments?|"
    r"disaggregat\w*\s+of\s+revenue|revenue\s+disaggregat|revenue\s+by\s+(?:product|service|category|geography|region|customer|segment)|"
    r"net\s+(?:sales|revenues?)\s+by\s+(?:product|service|category|geography|region|customer|segment)|"
    r"geographic\s+(?:information|areas?|markets?|revenue|net\s+sales))",
    re.I,
)
_AUTO_HTML_NON_PNL_SEG_RE = re.compile(
    r"\b(?:goodwill|intangible\s+assets?|long-lived\s+assets?|property,?\s*plant|lease\s+liabilit|"
    r"income\s+taxes?|deferred\s+tax|pension|retirement\s+benefit|stock-based\s+compensation|"
    r"share-based\s+compensation|fair\s+value|derivative|hedg|guarantor|debt\s+maturit)\b",
    re.I,
)


def _pre_discover_oversea_pdf_candidates(
    pdf_path: Path,
    *,
    form: str = "",
    industry: str = "",
) -> dict[str, list[int]]:
    """Deterministically pre-scan an unscoped PDF filing for high-priority ``oversea`` pages.

    Returns a non-restrictive candidate map ``{consolidated_pnl, mda_revenue_breakdown,
    segment_and_revenue_notes}`` using pure text extraction and block-level ``source_role`` (SC-1).
    """
    out: dict[str, list[int]] = {
        "consolidated_pnl": [],
        "mda_revenue_breakdown": [],
        "segment_and_revenue_notes": [],
    }
    if not pdf_path.is_file():
        return out
    try:
        import pymupdf as fitz
    except ImportError:
        return out
    try:
        doc = fitz.open(str(pdf_path))
    except Exception:
        return out
    try:
        return _scan_oversea_pdf_doc(doc, min_page=1, max_page=len(doc), form=form, industry=industry)
    finally:
        doc.close()


def _pre_discover_capacity_pdf_candidates(
    pdf_path: Path,
    *,
    form: str = "",
    industry: str = "",
) -> dict[str, list[int]]:
    """Deterministically pre-scan an unscoped PDF filing for whitelisted ``capacity`` pages (SC-1 / SC-5)."""
    out: dict[str, list[int]] = {"capacity_operations": [], "cip_notes": []}
    if not pdf_path.is_file():
        return out
    try:
        import pymupdf as fitz
    except ImportError:
        return out
    try:
        doc = fitz.open(str(pdf_path))
    except Exception:
        return out
    try:
        n_pages = len(doc)
        report_part = "consolidated"
        ops_scored: list[tuple[int, int]] = []
        cip_scored: list[tuple[int, int]] = []
        for idx in range(n_pages):
            pg = idx + 1
            txt = doc[idx].get_text("text") or ""
            if not txt or _is_pdf_toc_page_text(txt):
                continue
            cons_lines, _parent_lines, saw_parent = split_pdf_page_lines_by_parent_notes(txt)
            if report_part == "parent_notes":
                cons_lines = []
            if saw_parent and report_part != "parent_notes" and (pg >= max(3, int(n_pages * 0.40)) or n_pages <= 20):
                report_part = "parent_notes"
            if not cons_lines:
                continue
            cons_txt = "\n".join(cons_lines)
            if _HTML_PROVED_RESERVES_TITLE_RE.search("\n".join(cons_lines[:5])) and "产能" not in cons_txt and "在建工程" not in cons_txt:
                continue
            num_tokens = _count_numeric_tokens_no_regex(cons_txt)
            ops_hits = 0
            cip_hits = 0
            policy_ctx = "重要会计政策" in "\n".join(cons_lines[:8]) or "accounting polic" in "\n".join(cons_lines[:8]).casefold()
            for l_idx, h_str in _candidate_pdf_heading_lines(cons_lines)[:30]:
                if "在建开发产品" in h_str or "拟开发土地" in h_str:
                    continue
                blk = classify_block_source_role(
                    graph="capacity",
                    title=h_str,
                    block_lines=cons_lines[l_idx + 1 : l_idx + 10],
                    report_part="consolidated",
                    form=form,
                    industry=industry,
                )
                if blk.source_role == "physical_or_project":
                    ops_hits += 1
                elif blk.source_role == "cip_detail" and not policy_ctx and "会计政策" not in h_str:
                    cip_hits += 1
            if ops_hits > 0:
                ops_scored.append((ops_hits * 20 + min(num_tokens, 60), pg))
            if cip_hits > 0 and num_tokens >= 4:
                cip_scored.append((cip_hits * 25 + min(num_tokens, 60), pg))
        ops_scored.sort(key=lambda pair: (-pair[0], pair[1]))
        cip_scored.sort(key=lambda pair: (-pair[0], pair[1]))
        out["capacity_operations"] = [pg for _sc, pg in ops_scored[:6]]
        out["cip_notes"] = [pg for _sc, pg in cip_scored[:4]]
    finally:
        doc.close()
    return out


def _pre_discover_supply_pdf_candidates(
    pdf_path: Path,
    *,
    form: str = "",
    industry: str = "",
) -> dict[str, list[int]]:
    """Deterministically pre-scan an unscoped PDF filing for whitelisted ``supply`` pages (SC-1 / SC-5)."""
    out: dict[str, list[int]] = {"company_profile_and_governance": [], "supply_and_subsidiaries": []}
    if not pdf_path.is_file():
        return out
    try:
        import pymupdf as fitz
    except ImportError:
        return out
    try:
        doc = fitz.open(str(pdf_path))
    except Exception:
        return out
    try:
        n_pages = len(doc)
        report_part = "consolidated"
        prof_scored: list[tuple[int, int]] = []
        sup_scored: list[tuple[int, int]] = []
        for idx in range(n_pages):
            pg = idx + 1
            txt = doc[idx].get_text("text") or ""
            if not txt or _is_pdf_toc_page_text(txt):
                continue
            cons_lines, _parent_lines, saw_parent = split_pdf_page_lines_by_parent_notes(txt)
            if report_part == "parent_notes":
                cons_lines = []
            if saw_parent and report_part != "parent_notes" and (pg >= max(3, int(n_pages * 0.40)) or n_pages <= 20):
                report_part = "parent_notes"
            if not cons_lines:
                continue
            cons_txt = "\n".join(cons_lines)
            num_tokens = _count_numeric_tokens_no_regex(cons_txt)
            prof_hits = 0
            sup_hits = 0
            parent_note_ctx = ""
            for l_idx, h_str in _candidate_pdf_heading_lines(cons_lines)[:32]:
                blk = classify_block_source_role(
                    graph="supply",
                    title=h_str,
                    parent_note_title=parent_note_ctx,
                    block_lines=cons_lines[l_idx + 1 : l_idx + 10],
                    report_part="consolidated",
                    form=form,
                    industry=industry,
                )
                if blk.source_role == "company_profile":
                    prof_hits += 1
                elif blk.source_role in {"customer_or_supplier", "supply_disclosure", "business_breakdown"}:
                    sup_hits += 1
                    if "关联" in h_str or "在其他主体中的权益" in h_str or "子公司" in h_str or "related" in h_str.casefold():
                        parent_note_ctx = h_str
            if prof_hits > 0:
                prof_scored.append((prof_hits * 25 + min(num_tokens, 30), pg))
            if sup_hits > 0:
                sup_scored.append((sup_hits * 20 + min(num_tokens, 50), pg))
        prof_scored.sort(key=lambda pair: (-pair[0], pair[1]))
        sup_scored.sort(key=lambda pair: (-pair[0], pair[1]))
        out["company_profile_and_governance"] = [pg for _sc, pg in prof_scored[:4]]
        out["supply_and_subsidiaries"] = [pg for _sc, pg in sup_scored[:8]]
    finally:
        doc.close()
    return out


def _pre_discover_oversea_html_candidates(
    html_text: str,
    *,
    form: str = "",
    industry: str = "",
    exhibit_scopes: Optional[Any] = None,
) -> dict[str, list[str]]:
    """Deterministically pre-scan an unscoped HTML/iXBRL filing for high-priority ``oversea`` tables."""
    out: dict[str, list[str]] = {
        "consolidated_pnl": [],
        "segment_and_disaggregation": [],
    }
    if not html_text:
        return out
    try:
        from finance_report_harness.doc_tools.html_ixbrl import extract_html_tables_and_ixbrl, html_outline
    except Exception:
        return out

    excl_roles = frozenset({"subsidiary_exhibit", "exhibit"})
    ol_kw = _filter_accepted_kwargs(
        html_outline,
        {
            "exhibit_scopes": exhibit_scopes,
            "exclude_exhibit_roles": excl_roles,
        },
    )
    outline = html_outline(html_text, **ol_kw)
    items = outline if isinstance(outline, list) else (outline.get("outline") or outline.get("tables") or [])
    meta_by_num: dict[int, dict[str, Any]] = {}
    for entry in items:
        if not isinstance(entry, Mapping) or entry.get("kind") != "table":
            continue
        tid = _normalize_single_table_id(entry.get("table_id"))
        if not tid:
            continue
        m_num = _SINGLE_TABLE_ID_RE.match(tid)
        if m_num:
            meta_by_num[int(m_num.group(1))] = dict(entry)
    if not meta_by_num:
        return out

    tbl_cache: dict[str, Optional[dict[str, Any]]] = {}

    def _get_tbl(tid: str) -> Optional[dict[str, Any]]:
        if tid not in tbl_cache:
            ext_kw = _filter_accepted_kwargs(
                extract_html_tables_and_ixbrl,
                {
                    "target_id": tid,
                    "max_tables": 1,
                    "graph": "oversea",
                    "form": form,
                    "industry": industry,
                    "exhibit_scopes": exhibit_scopes,
                    "exclude_exhibit_roles": excl_roles,
                },
            )
            ext = extract_html_tables_and_ixbrl(html_text, **ext_kw)
            tbls = ext.get("tables") or []
            tbl_cache[tid] = dict(tbls[0]) if tbls and isinstance(tbls[0], Mapping) else None
        return tbl_cache[tid]

    def _is_valid_primary_pnl_table(tid: str, t_str: str) -> bool:
        if _DECOY_FOOTNOTE_INCOME_REF_RE.search(t_str) or _NON_INCOME_PRIMARY_STMT_RE.search(t_str):
            return False
        if _DECOY_OVERSEA_TABLE_RE.search(t_str):
            return False
        cand = _get_tbl(tid)
        if cand is None:
            return False
        c_role = str(cand.get("source_role") or "")
        if c_role in {"parent_statement", "financial_summary", "excluded_note", "exhibit", "subsidiary_exhibit", "financial_restatement"}:
            return False
        return True

    # 1. Primary Consolidated Statement of Operations/Income (strictly for financial_performance only)
    pnl_ids: list[str] = []
    for k in sorted(meta_by_num):
        meta = meta_by_num[k]
        rc = int(meta.get("row_count") or 0)
        if rc < 10:
            continue
        tid = f"table_{k:04d}"
        t_str = _clean_outline_title(meta.get("title"))
        if _PRIMARY_INCOME_STMT_HEADING_RE.search(t_str) and "comprehensive" not in t_str.casefold():
            if _is_valid_primary_pnl_table(tid, t_str):
                pnl_ids.append(tid)
                if len(pnl_ids) >= 2:
                    break
    if not pnl_ids:
        for k in sorted(meta_by_num):
            meta = meta_by_num[k]
            rc = int(meta.get("row_count") or 0)
            if rc < 10:
                continue
            tid = f"table_{k:04d}"
            t_str = _clean_outline_title(meta.get("title"))
            if _DECOY_FOOTNOTE_INCOME_REF_RE.search(t_str) or _NON_INCOME_PRIMARY_STMT_RE.search(t_str):
                continue
            cand = _get_tbl(tid)
            if cand is None:
                continue
            top_txt = _html_table_top_text(cand, max_rows=5)
            if (
                _PRIMARY_INCOME_STMT_HEADING_RE.search(top_txt)
                and "comprehensive" not in top_txt.casefold()
                and not _DECOY_FOOTNOTE_INCOME_REF_RE.search(top_txt)
                and not _NON_INCOME_PRIMARY_STMT_RE.search(top_txt)
                and _is_valid_primary_pnl_table(tid, top_txt)
            ):
                pnl_ids.append(tid)
                break
    out["consolidated_pnl"] = pnl_ids[:2]

    def _is_allowed_oversea_breakdown_html_table(tid: str, meta: Mapping[str, Any]) -> bool:
        t_str = _clean_outline_title(meta.get("title"))
        if _DECOY_OVERSEA_TABLE_RE.search(t_str) or _AUTO_HTML_NON_PNL_SEG_RE.search(t_str):
            return False
        if _DECOY_FOOTNOTE_INCOME_REF_RE.search(t_str) or _NON_INCOME_PRIMARY_STMT_RE.search(t_str):
            return False
        if _PRIMARY_INCOME_STMT_HEADING_RE.search(t_str) and not _AUTO_HTML_SEG_DISAGG_RE.search(t_str):
            return False
        cand = _get_tbl(tid)
        if cand is None:
            return False
        c_role = str(cand.get("source_role") or "")
        if c_role in _OVERSEA_HARD_EXCLUDED_BREAKDOWN_ROLES:
            return False
        top_txt = _html_table_top_text(cand, max_rows=5)
        if _NON_INCOME_PRIMARY_STMT_RE.search(top_txt):
            return False
        if _PRIMARY_INCOME_STMT_HEADING_RE.search(top_txt) and not _AUTO_HTML_SEG_DISAGG_RE.search(top_txt):
            return False
        # Also run classify_block_source_role on outline/fallback title when explicit title left c_role=="unknown"
        if c_role in {"", "unknown"} and t_str:
            grid_rows = cand.get("grid") or ()
            hdr_cnt = int(cand.get("header_row_count") or 0)
            r_lbls = [
                str(r[0] or "").strip()
                for r in grid_rows[hdr_cnt:]
                if isinstance(r, Sequence) and r and str(r[0] or "").strip()
            ]
            fallback_blk = classify_block_source_role(
                graph="oversea",
                title=t_str,
                row_labels=r_lbls,
                form=form,
                industry=industry,
            )
            if fallback_blk.source_role in _OVERSEA_HARD_EXCLUDED_BREAKDOWN_ROLES:
                return False
        return True

    # 2. Segment Reporting & Revenue/Geographic Disaggregation tables (primary face statements,
    # financial restatements, excluded notes, and exhibits are hard-rejected even with ProductOrServiceAxis)
    seg_score_by_num: dict[int, int] = {}
    pnl_set = set(out["consolidated_pnl"])
    for k in sorted(meta_by_num):
        tid = f"table_{k:04d}"
        if tid in pnl_set:
            continue
        meta = meta_by_num[k]
        rc = int(meta.get("row_count") or 0)
        if rc < 4:
            continue
        t_str = _clean_outline_title(meta.get("title"))
        if not _AUTO_HTML_SEG_DISAGG_RE.search(t_str):
            continue
        if not _is_allowed_oversea_breakdown_html_table(tid, meta):
            continue
        t_low = t_str.casefold()
        score = min(rc, 30) + (25 if ("segment" in t_low or "disaggregat" in t_low) else 10)
        seg_score_by_num[k] = max(seg_score_by_num.get(k, 0), score)
    try:
        from finance_report_harness.doc_tools.html_ixbrl import discover_ixbrl_dimensional_tables

        for dtab in discover_ixbrl_dimensional_tables(html_text):
            tid = str(dtab.get("table_id") or "")
            k = int(dtab.get("table_num") or 0)
            if not k or k not in meta_by_num or tid in pnl_set:
                continue
            meta = meta_by_num[k]
            if not _is_allowed_oversea_breakdown_html_table(tid, meta):
                continue
            ix_boost = min(int(dtab.get("rev_dim_count") or 0) * 3, 60) + min(int(dtab.get("dim_fact_count") or 0), 30)
            seg_score_by_num[k] = seg_score_by_num.get(k, 0) + ix_boost
    except Exception:
        pass
    seg_scored = sorted(((sc, k) for k, sc in seg_score_by_num.items()), key=lambda pair: (-pair[0], pair[1]))
    out["segment_and_disaggregation"] = [f"table_{k:04d}" for _sc, k in seg_scored[:6]]
    return out


def _pre_discover_capacity_html_candidates(
    html_text: str,
    *,
    form: str = "",
    industry: str = "",
    exhibit_scopes: Optional[Any] = None,
) -> dict[str, list[str]]:
    """Deterministically pre-scan an unscoped HTML filing for whitelisted ``capacity`` tables."""
    out: dict[str, list[str]] = {"capacity_tables": []}
    if not html_text:
        return out
    try:
        from finance_report_harness.doc_tools.html_ixbrl import extract_html_tables_and_ixbrl, html_outline
    except Exception:
        return out
    excl_roles = frozenset({"subsidiary_exhibit", "exhibit"})
    outline = html_outline(
        html_text,
        **_filter_accepted_kwargs(html_outline, {"exhibit_scopes": exhibit_scopes, "exclude_exhibit_roles": excl_roles}),
    )
    scored: list[tuple[int, int, str]] = []
    for entry in (outline if isinstance(outline, list) else ()):
        if not isinstance(entry, Mapping) or entry.get("kind") != "table":
            continue
        tid = _normalize_single_table_id(entry.get("table_id"))
        rc = int(entry.get("row_count") or 0)
        if not tid or rc < 3:
            continue
        m_num = _SINGLE_TABLE_ID_RE.match(tid)
        if not m_num:
            continue
        k = int(m_num.group(1))
        t_str = _clean_outline_title(entry.get("title"))
        if _HTML_PROVED_RESERVES_TITLE_RE.search(t_str):
            continue
        ext = extract_html_tables_and_ixbrl(
            html_text,
            **_filter_accepted_kwargs(
                extract_html_tables_and_ixbrl,
                {
                    "target_id": tid,
                    "max_tables": 1,
                    "graph": "capacity",
                    "form": form,
                    "industry": industry,
                    "exhibit_scopes": exhibit_scopes,
                    "exclude_exhibit_roles": excl_roles,
                },
            ),
        )
        tbls = ext.get("tables") or []
        if not tbls:
            continue
        tbl = tbls[0]
        if _HTML_PROVED_RESERVES_TITLE_RE.search(_html_table_top_text(tbl, max_rows=5)):
            continue
        role = str(tbl.get("source_role") or "")
        if role in {"", "unknown"} and t_str:
            role = classify_block_source_role(graph="capacity", title=t_str, form=form, industry=industry).source_role
        if role in _CAPACITY_ALLOWED_DISCOVERY_ROLES:
            scored.append((min(rc, 30) + (20 if role == "cip_detail" else 15), k, tid))
    scored.sort(key=lambda item: (-item[0], item[1]))
    out["capacity_tables"] = [tid for _sc, _k, tid in scored[:6]]
    return out


def _pre_discover_supply_html_candidates(
    html_text: str,
    *,
    form: str = "",
    industry: str = "",
    exhibit_scopes: Optional[Any] = None,
) -> dict[str, list[str]]:
    """Deterministically pre-scan an unscoped HTML filing for whitelisted main-filing ``supply`` tables."""
    out: dict[str, list[str]] = {"supply_tables": []}
    if not html_text:
        return out
    try:
        from finance_report_harness.doc_tools.html_ixbrl import extract_html_tables_and_ixbrl, html_outline
    except Exception:
        return out
    excl_roles = frozenset({"subsidiary_exhibit", "exhibit"})
    outline = html_outline(
        html_text,
        **_filter_accepted_kwargs(html_outline, {"exhibit_scopes": exhibit_scopes, "exclude_exhibit_roles": excl_roles}),
    )
    scored: list[tuple[int, int, str]] = []
    for entry in (outline if isinstance(outline, list) else ()):
        if not isinstance(entry, Mapping) or entry.get("kind") != "table":
            continue
        tid = _normalize_single_table_id(entry.get("table_id"))
        rc = int(entry.get("row_count") or 0)
        if not tid or rc < 3:
            continue
        m_num = _SINGLE_TABLE_ID_RE.match(tid)
        if not m_num:
            continue
        k = int(m_num.group(1))
        t_str = _clean_outline_title(entry.get("title"))
        ext = extract_html_tables_and_ixbrl(
            html_text,
            **_filter_accepted_kwargs(
                extract_html_tables_and_ixbrl,
                {
                    "target_id": tid,
                    "max_tables": 1,
                    "graph": "supply",
                    "form": form,
                    "industry": industry,
                    "exhibit_scopes": exhibit_scopes,
                    "exclude_exhibit_roles": excl_roles,
                },
            ),
        )
        tbls = ext.get("tables") or []
        if not tbls:
            continue
        tbl = tbls[0]
        role = str(tbl.get("source_role") or "")
        if role in {"", "unknown"} and t_str:
            role = classify_block_source_role(graph="supply", title=t_str, form=form, industry=industry).source_role
        if role in _SUPPLY_ALLOWED_DISCOVERY_ROLES:
            scored.append((min(rc, 30) + 15, k, tid))
    scored.sort(key=lambda item: (-item[0], item[1]))
    out["supply_tables"] = [tid for _sc, _k, tid in scored[:8]]
    return out


def _format_auto_discovered_hints(
    source_type: str,
    pdf_cands: Optional[Mapping[str, Sequence[int]]] = None,
    html_cands: Optional[Mapping[str, Sequence[str]]] = None,
    *,
    market: str = "",
    issuer_name: str = "",
) -> Optional[str]:
    del issuer_name
    parts: list[str] = []
    mkt_u = str(market or "").strip().upper()
    if source_type == "pdf" and pdf_cands:
        if pdf_cands.get("consolidated_pnl"):
            parts.append(
                "- Primary Consolidated Income Statement candidate pages "
                "(extract ONLY `financial_performance` (`entity='total'`) from the Primary Consolidated Income Statement table/block itself "
                "— NEVER extract `products_services`, `business_segments`, `geographic_markets`, or `operations_data` rows from primary face statements; "
                "any distinct non-statement breakdown table on the same page remains in scope under its own table whitelist): "
                f"{list(pdf_cands['consolidated_pnl'])[:2]}"
            )
        if pdf_cands.get("mda_revenue_breakdown") and mkt_u != "HK":
            parts.append(
                f"- MD&A Main Business Breakdown by Industry/Product/Region (Revenue, Cost & Gross Margin %) candidate pages: "
                f"{list(pdf_cands['mda_revenue_breakdown'])[:3]}"
            )
        if pdf_cands.get("segment_and_revenue_notes"):
            parts.append(
                f"- Financial Note Segment & Revenue Disaggregation candidate pages: "
                f"{list(pdf_cands['segment_and_revenue_notes'])[:4]}"
            )
        if pdf_cands.get("capacity_operations"):
            parts.append(
                f"- Capacity, Output, Production Base & Fundraising Project candidate pages: "
                f"{list(pdf_cands['capacity_operations'])[:6]}"
            )
        if pdf_cands.get("cip_notes"):
            parts.append(
                f"- Financial Note Construction-in-Progress (CIP) Project Detail candidate pages: "
                f"{list(pdf_cands['cip_notes'])[:4]}"
            )
        if pdf_cands.get("company_profile_and_governance"):
            parts.append(
                f"- Company Profile & Basic Corporate Registration candidate pages: "
                f"{list(pdf_cands['company_profile_and_governance'])[:4]}"
            )
        if pdf_cands.get("supply_and_subsidiaries"):
            parts.append(
                f"- Major Customers/Suppliers, Shareholders, Subsidiaries & Related-Party candidate pages: "
                f"{list(pdf_cands['supply_and_subsidiaries'])[:8]}"
            )
    elif source_type == "html_ixbrl" and html_cands:
        if html_cands.get("consolidated_pnl"):
            parts.append(
                "- Primary Consolidated Statement of Operations/Income candidate table "
                "(STRICTLY for `financial_performance` (`entity='total'`) ONLY "
                "— NEVER extract `products_services`, `business_segments`, `geographic_markets`, or `operations_data` rows from this primary statement table): "
                f"{', '.join(list(html_cands['consolidated_pnl'])[:1])}"
            )
        if html_cands.get("segment_and_disaggregation"):
            parts.append(
                f"- Segment Reporting & Revenue Disaggregation candidate tables: "
                f"{', '.join(list(html_cands['segment_and_disaggregation'])[:6])}"
            )
        if html_cands.get("capacity_tables"):
            parts.append(
                f"- Capacity, Production Facilities & CIP Project candidate tables: "
                f"{', '.join(list(html_cands['capacity_tables'])[:6])}"
            )
        if html_cands.get("supply_tables"):
            parts.append(
                f"- Supply Chain, Company Profile, Shareholders, Subsidiaries & Related-Party candidate tables: "
                f"{', '.join(list(html_cands['supply_tables'])[:8])}"
            )
    return "\n".join(parts) if parts else None


def _format_supply_glossary_hints(
    pdf_path: Optional[Path],
    requested_pages: Sequence[int],
    *,
    max_entries: int = 25,
    prefer_english: bool = False,
) -> Optional[str]:
    """Extract target-page-relevant 释义/Definitions corporate aliases for supply PDF prompts."""
    if pdf_path is None or not pdf_path.is_file():
        return None
    try:
        from finance_report_harness.source_extractor.adapter import extract_pdf_glossary_for_prompt

        single_map, group_map = extract_pdf_glossary_for_prompt(pdf_path)
    except Exception:
        return None
    if not single_map and not group_map:
        return None

    page_text_norm = ""
    if requested_pages:
        try:
            import pymupdf as fitz

            doc = fitz.open(str(pdf_path))
            try:
                chunks = []
                n_pages = len(doc)
                for pg in requested_pages:
                    if 1 <= pg <= n_pages:
                        chunks.append(doc[pg - 1].get_text("text") or "")
                page_text_norm = unicodedata.normalize("NFKC", "\n".join(chunks)).casefold()
            finally:
                doc.close()
        except Exception:
            page_text_norm = ""

    from finance_report_harness.source_extractor.adapter import _ADAPTER_TRAD_TO_SIMP

    page_text_simp = page_text_norm.translate(_ADAPTER_TRAD_TO_SIMP) if page_text_norm else ""
    is_bilingual_page = False
    if prefer_english and page_text_norm:
        cjk_cnt = sum(1 for ch in page_text_norm if "\u4e00" <= ch <= "\u9fff")
        ascii_words = sum(1 for tok in page_text_norm.split() if len(tok) >= 2 and tok.isascii() and any(c.isalpha() for c in tok))
        is_bilingual_page = cjk_cnt >= 40 and ascii_words >= 40
    lines: list[str] = []
    seen_k: set[str] = set()
    for kind_tag, amap in (("single", single_map), ("group", group_map)):
        for k, full_name in sorted(amap.items()):
            if k in seen_k or k.startswith("__"):
                continue
            if len(full_name) > 60 or re.search(r"\.\s+[A-Z(0-9]", full_name):
                continue
            if is_bilingual_page and any("\u4e00" <= ch <= "\u9fff" for ch in full_name):
                continue
            if page_text_simp and k not in page_text_simp:
                continue
            seen_k.add(k)
            note = " (group -> single parent when not split)" if kind_tag == "group" else ""
            lines.append(f"- `{k}` => `{full_name}`{note}")
            if len(lines) >= max_entries:
                break
        if len(lines) >= max_entries:
            break
    return "\n".join(lines) if lines else None


def _backfill_missing_ixbrl_comparative_periods(
    graph: str,
    committed_facts: Sequence[Mapping[str, Any]],
    evidence_refs: Sequence[Mapping[str, Any]],
    *,
    form: str = "",
    industry: str = "",
) -> list[dict[str, Any]]:
    """deterministic comparative-period completion for opened HTML/iXBRL tables.

    Whenever the agent committed an ``<ix:nonFraction>`` fact for a ``(concept, dims)`` series
    in one period (e.g., Q2 2026 in ``table_0025``), deterministically synthesize any omitted
    comparative-period ``<ix:nonFraction>`` cells with the EXACT same ``(concept, dims)`` in
    opened sibling tables (e.g., Q2 2025 / YTD 2026 / YTD 2025 in ``table_0026..0029``),
    strictly respecting ``evaluate_ref_source_scope`` on both seed and candidate refs.
    """
    if graph not in {"oversea", "supply"} or not committed_facts or not evidence_refs:
        return list(committed_facts)
    from finance_report_harness.doc_tools.html_ixbrl import _classify_ixbrl_duration_kind

    ref_by_id: dict[str, Mapping[str, Any]] = {}
    ix_by_sig: dict[tuple[str, tuple[tuple[str, str], ...]], list[dict[str, Any]]] = {}
    for ref in evidence_refs:
        if not isinstance(ref, Mapping):
            continue
        rid = str(ref.get("ref_id") or "").strip()
        if not rid:
            continue
        ref_by_id[rid] = ref
        ix = ref.get("ixbrl_meta")
        if ref.get("kind") != "ixbrl_fact" or not isinstance(ix, Mapping):
            continue
        concept = str(ix.get("concept") or "").strip()
        if not concept:
            continue
        per = ix.get("period") if isinstance(ix.get("period"), Mapping) else {}
        s_dt = str(per.get("start_date") or "")[:10]
        e_dt = str(per.get("end_date") or "")[:10]
        if not s_dt or not e_dt:
            continue
        pt = _classify_ixbrl_duration_kind(s_dt, e_dt)
        if pt not in {"FY", "Q", "YTD"}:
            continue
        dims = ix.get("dimensions") if isinstance(ix.get("dimensions"), Mapping) else {}
        dims_sig = tuple(sorted((str(k), str(v)) for k, v in dims.items()))
        raw_txt = str(ix.get("raw_text") or ref.get("text") or "").strip()
        if not raw_txt or raw_txt in {"-", "—", "–", "0", "0.0", "0.00"}:
            continue
        ix_by_sig.setdefault((concept, dims_sig), []).append({
            "ref_id": rid,
            "start": s_dt,
            "end": e_dt,
            "pt": pt,
            "raw_text": raw_txt,
            "unit": ix.get("unit") or "",
            "scale": ix.get("scale"),
            "sign": ix.get("sign") or "",
            "table_id": ref.get("table_id") or "",
        })

    if not ix_by_sig:
        return list(committed_facts)

    # Track already-committed (section, entity_low, metric_low, start, end, pt) and ref_ids
    committed_keys: set[tuple[str, str, str, str, str, str]] = set()
    committed_ref_ids: set[str] = set()
    seed_by_sig: dict[tuple[str, tuple[tuple[str, str], ...], str, str], dict[str, Any]] = {}
    for f in committed_facts:
        if not isinstance(f, Mapping):
            continue
        rid = str(f.get("ref_id") or f.get("evidence_ref_id") or "").strip()
        if rid:
            committed_ref_ids.add(rid)
        sec = _normalize_section_name(graph, f.get("section") or f.get("record_type") or "")
        ent = str(f.get("entity") or f.get("entity_name") or "").strip()
        met = str(f.get("metric") or f.get("field") or "").strip()
        ref = ref_by_id.get(rid)
        ix = ref.get("ixbrl_meta") if isinstance(ref, Mapping) else None
        if isinstance(ix, Mapping) and ref.get("kind") == "ixbrl_fact":
            per = ix.get("period") if isinstance(ix.get("period"), Mapping) else {}
            s_dt = str(per.get("start_date") or "")[:10]
            e_dt = str(per.get("end_date") or "")[:10]
            pt = _classify_ixbrl_duration_kind(s_dt, e_dt) or str(f.get("period_type") or "")
            committed_keys.add((sec, ent.casefold(), met.casefold(), s_dt, e_dt, pt))
            concept = str(ix.get("concept") or "").strip()
            dims = ix.get("dimensions") if isinstance(ix.get("dimensions"), Mapping) else {}
            dims_sig = tuple(sorted((str(k), str(v)) for k, v in dims.items()))
            if concept and ent and met:
                # For supply, only backfill multi-period sections (major_customers / major_suppliers)
                if graph == "supply" and sec not in {"major_customers", "major_suppliers"}:
                    continue
                seed_eval = evaluate_ref_source_scope(
                    ref,
                    graph=graph,
                    section=sec,
                    metric=met,
                    form=form,
                    industry=industry,
                )
                if not seed_eval.allowed:
                    continue
                seed_key = (concept, dims_sig, sec, met.casefold())
                seed_by_sig.setdefault(seed_key, dict(f))
        else:
            committed_keys.add((
                sec,
                ent.casefold(),
                met.casefold(),
                str(f.get("period_start") or "")[:10],
                str(f.get("period_end") or "")[:10],
                str(f.get("period_type") or ""),
            ))

    augmented: list[dict[str, Any]] = [dict(f) for f in committed_facts if isinstance(f, Mapping)]
    for (concept, dims_sig, sec, met_low), template in seed_by_sig.items():
        ent = str(template.get("entity") or template.get("entity_name") or "").strip()
        met = str(template.get("metric") or template.get("field") or "").strip()
        for cand in ix_by_sig.get((concept, dims_sig), ()):
            ckey = (sec, ent.casefold(), met_low, cand["start"], cand["end"], cand["pt"])
            if ckey in committed_keys or cand["ref_id"] in committed_ref_ids:
                continue
            cand_ref = ref_by_id.get(cand["ref_id"])
            if cand_ref is not None:
                cand_eval = evaluate_ref_source_scope(
                    cand_ref,
                    graph=graph,
                    section=sec,
                    metric=met,
                    form=form,
                    industry=industry,
                )
                if not cand_eval.allowed or cand_eval.decision == "exclude":
                    continue
            synth = {
                "ref_id": cand["ref_id"],
                "section": sec,
                "entity": ent,
                "metric": met,
                "raw_value": cand["raw_text"],
                "value": cand["raw_text"],
                "unit": template.get("unit") or "",
                "currency": template.get("currency") or cand["unit"] or "",
                "period_start": cand["start"],
                "period_end": cand["end"],
                "period_type": cand["pt"],
                "period": f"{cand['start']}..{cand['end']}",
                "_ixbrl_backfilled": True,
            }
            if cand["table_id"]:
                synth["table_id"] = cand["table_id"]
            augmented.append(synth)
            committed_keys.add(ckey)
            committed_ref_ids.add(cand["ref_id"])
    return augmented


def _check_compile_completeness(
    graph: str,
    compiler_data: Mapping[str, Any],
    committed_facts: Sequence[Mapping[str, Any]],
    evidence_refs: Sequence[Mapping[str, Any]],
    request: SourceExtractionRequest,
    *,
    all_no_disclosures: bool = False,
) -> list[str]:
    """compile-time completeness & accounting checks returning diagnostic gap messages."""
    if all_no_disclosures:
        return []
    gaps: list[str] = []
    numeric_ix_refs = sum(
        1 for r in (evidence_refs or ())
        if isinstance(r, Mapping) and r.get("kind") in {"ixbrl_fact", "html_cell", "pdf_cell"}
    )
    if not committed_facts and numeric_ix_refs >= 8:
        gaps.append(
            f"Zero facts were committed despite opening tables with {numeric_ix_refs} grounded cells/iXBRL facts. "
            "Extract all disclosed target-graph facts from the opened tables before calling declare_coverage."
        )
        return gaps

    if graph == "capacity":
        has_cip_mov = any(
            str(f.get("section") or f.get("record_type") or "").lower() == "construction_project"
            and str(f.get("table_role") or "").lower() == "cip_movement"
            for f in (committed_facts or ())
            if isinstance(f, Mapping)
        )
        has_cip_bal = any(
            str(f.get("section") or f.get("record_type") or "").lower() == "construction_project"
            and str(f.get("table_role") or "").lower() == "cip_balance"
            for f in (committed_facts or ())
            if isinstance(f, Mapping)
        )
        if has_cip_mov and not has_cip_bal:
            all_ref_txt = " ".join(
                str(r.get("text") or "") for r in (evidence_refs or ()) if isinstance(r, Mapping)
            )
            if "在建工程情况" in all_ref_txt and "期初余额" in all_ref_txt and "账面价值" in all_ref_txt:
                gaps.append(
                    "Opened pages also contain the `在建工程情况` CIP ending-balance table (`账面余额`/`账面价值`/`期初余额`). "
                    "Extract every named project's current `期末余额 -> 账面价值` with `table_role='cip_balance'` and `period_type='POINT'` before calling declare_coverage."
                )

    if graph == "oversea":
        fp = compiler_data.get("financial_performance")
        has_fp = isinstance(fp, Mapping) and any(
            isinstance(v, Mapping) and bool(v.get("periods")) for v in fp.values()
        )
        title_l = str(request.chapter_title or "").casefold()
        expects_pnl = (not request.page_range) or bool(
            re.search(r"利润表|損益表|收益表|收入表|p&l|income|operations|earnings", title_l)
        )
        if expects_pnl and not has_fp and numeric_ix_refs >= 12:
            gaps.append(
                "Missing consolidated `financial_performance` totals (`entity='total'`: revenue, cost, operating_income, net_income) "
                "from the Primary Consolidated Statement of Operations / Income Statement."
            )
        if request.page_range:
            all_ref_txt = " ".join(
                str(r.get("text") or "") for r in (evidence_refs or ()) if isinstance(r, Mapping)
            )
            if "分季度主要财务指标" in all_ref_txt and "第一季度" in all_ref_txt and "第四季度" in all_ref_txt:
                has_q_fp = any(
                    str(pt.get("period_type") or "").upper() == "Q"
                    for mv in (fp.values() if isinstance(fp, Mapping) else ())
                    if isinstance(mv, Mapping)
                    for pt in (mv.get("periods") or ())
                    if isinstance(pt, Mapping)
                )
                if not has_q_fp:
                    gaps.append(
                        "Target pages include `分季度主要财务指标` (`第一季度`–`第四季度`). Extract every disclosed quarter's "
                        "`营业收入` (`revenue`) and `归属于上市公司股东的净利润` (`net_income`) with `period_type='Q'` into `financial_performance`."
                    )
    return gaps


def expand_html_companion_tables(
    html_text: str,
    hinted_ids: Sequence[str],
    *,
    graph: str = "",
    chapter_title: str = "",
    form: str = "",
    industry: str = "",
    excluded_table_ids: Optional[Collection[str]] = None,
    exhibit_scopes: Optional[Any] = None,
) -> tuple[list[str], list[str]]:
    """Expand hinted HTML ``table_NNNN`` IDs to include consecutive untitled sibling tables
    strictly when the hinted table's heading explicitly introduces plural tables, and recover
    the single primary Consolidated Statement of Operations/Income when an oversea chapter
    hint points to a small (<12-row) footnote decoy referencing that statement.

    Returns ``(expanded_hinted_ids, expanded_allowed_ids)``.
    """
    excl_set = frozenset(
        norm for raw_id in (excluded_table_ids or ()) if (norm := _normalize_single_table_id(raw_id))
    )
    norm_hints: list[str] = []
    for raw in hinted_ids or ():
        tid = _normalize_single_table_id(raw)
        if tid and tid not in excl_set and tid not in norm_hints:
            norm_hints.append(tid)
    if not norm_hints:
        return [], []

    from finance_report_harness.doc_tools.html_ixbrl import html_outline

    excl_roles = frozenset({"subsidiary_exhibit", "exhibit"})
    outline = html_outline(
        html_text,
        **_filter_accepted_kwargs(
            html_outline,
            {
                "excluded_table_ids": excl_set or None,
                "exhibit_scopes": exhibit_scopes,
                "exclude_exhibit_roles": excl_roles,
            },
        ),
    )
    items = outline if isinstance(outline, list) else (outline.get("outline") or outline.get("tables") or [])
    meta_by_num: dict[int, dict[str, Any]] = {}
    for entry in items:
        if not isinstance(entry, Mapping) or entry.get("kind") != "table":
            continue
        tid = _normalize_single_table_id(entry.get("table_id"))
        if not tid or tid in excl_set:
            continue
        m_num = _SINGLE_TABLE_ID_RE.match(tid)
        if not m_num:
            continue
        meta_by_num[int(m_num.group(1))] = {
            "table_id": tid,
            "title": str(entry.get("title") or "").strip(),
            "row_count": int(entry.get("row_count") or 0),
        }

    from finance_report_harness.doc_tools.html_ixbrl import extract_html_tables_and_ixbrl as _ext_html

    graph_low = str(graph or "").strip().lower()
    _tbl_cache: dict[str, Optional[Mapping[str, Any]]] = {}

    def _get_tbl(tid_s: str) -> Optional[Mapping[str, Any]]:
        if tid_s not in _tbl_cache:
            ext_kw = _filter_accepted_kwargs(
                _ext_html,
                {
                    "target_id": tid_s,
                    "max_tables": 1,
                    "graph": graph_low,
                    "form": form,
                    "industry": industry,
                    "excluded_table_ids": excl_set or None,
                    "exhibit_scopes": exhibit_scopes,
                    "exclude_exhibit_roles": excl_roles,
                },
            )
            t_list = (_ext_html(html_text, **ext_kw).get("tables") or [])
            _tbl_cache[tid_s] = t_list[0] if t_list else None
        return _tbl_cache[tid_s]

    expanded_hints: list[str] = []
    expanded_allowed: set[str] = set()
    proved_reserves_to_drop: set[str] = set()
    footnote_stubs_to_drop: set[str] = set()

    def _add_hint(tid_s: str) -> None:
        if tid_s in excl_set:
            return
        if tid_s not in expanded_hints:
            expanded_hints.append(tid_s)
        expanded_allowed.add(tid_s)

    for tid in norm_hints:
        _add_hint(tid)
        m_num = _SINGLE_TABLE_ID_RE.match(tid)
        if not m_num:
            continue
        num = int(m_num.group(1))
        hint_meta = meta_by_num.get(num) or {}
        hint_title = _clean_outline_title(hint_meta.get("title"))
        hint_rc = int(hint_meta.get("row_count") or 0)
        seed_num = num
        seed_title = hint_title

        # 1. Heading-banner stub recovery (forward) & footnote-row-below-table recovery (backward)
        if 1 <= hint_rc <= 3:
            _st = _get_tbl(tid)
            _first_txt = _html_table_top_text(_st, max_rows=2) if _st is not None else hint_title
            _is_footnote_row = bool(
                _FOOTNOTE_STUB_PREFIX_RE.match(hint_title) or _FOOTNOTE_STUB_PREFIX_RE.match(_first_txt)
            )
            if _st is not None and _is_footnote_row:
                # Walk backward past adjacent rc<=3 footnote rows to recover parent data table (rc>=8)
                for cand_k in range(num - 1, max(0, num - 8), -1):
                    cand_meta = meta_by_num.get(cand_k)
                    if cand_meta is None:
                        continue
                    c_rc = int(cand_meta.get("row_count") or 0)
                    if c_rc <= 3:
                        continue
                    if c_rc >= 8:
                        c_tid = f"table_{cand_k:04d}"
                        _add_hint(c_tid)
                        footnote_stubs_to_drop.add(tid)
                        seed_num = cand_k
                        seed_title = _clean_outline_title(cand_meta.get("title"))
                    break
            elif _st is not None and not _is_footnote_row and _is_html_heading_stub(_st):
                for cand_k in range(num + 1, num + 3):
                    cand_meta = meta_by_num.get(cand_k)
                    if cand_meta is None or int(cand_meta.get("row_count") or 0) < 4:
                        continue
                    c_tid = f"table_{cand_k:04d}"
                    _add_hint(c_tid)
                    seed_num = cand_k
                    if not seed_title:
                        seed_title = _clean_outline_title(cand_meta.get("title"))
                    break

        # 2. Proved-reserves grid-row & title decoy recovery for capacity (prioritizing multi-year worldwide summaries)
        if graph_low == "capacity":
            _hint_tbl = _get_tbl(tid)
            _top_txt = _html_table_top_text(_hint_tbl) if _hint_tbl is not None else hint_title
            if _HTML_PROVED_RESERVES_TITLE_RE.search(hint_title) or _HTML_PROVED_RESERVES_TITLE_RE.search(_top_txt):
                scored_cands: list[tuple[int, int, str]] = []
                near_set = {k for k in range(max(1, num - 20), num + 25) if k != num and k in meta_by_num}
                for cand_k in sorted(meta_by_num):
                    if cand_k == num:
                        continue
                    cand_meta = meta_by_num[cand_k]
                    c_rc = int(cand_meta.get("row_count") or 0)
                    if c_rc < 4:
                        continue
                    c_title = _clean_outline_title(cand_meta.get("title"))
                    if _HTML_PROVED_RESERVES_TITLE_RE.search(c_title):
                        continue
                    title_matched = bool(_HTML_CAPACITY_PROD_TITLE_RE.search(c_title))
                    if not title_matched and not (cand_k in near_set and len(c_title) <= 30):
                        continue
                    c_tid = f"table_{cand_k:04d}"
                    c_tbl = _get_tbl(c_tid)
                    c_top = _html_table_top_text(c_tbl, max_rows=10) if c_tbl is not None else c_title
                    if not title_matched and _HTML_PROVED_RESERVES_TITLE_RE.search(c_top):
                        continue
                    if not title_matched and not _HTML_CAPACITY_PROD_TITLE_RE.search(c_top):
                        continue
                    c_years = {int(y) for y in _YEAR_TOKEN_RE.findall(c_top)}
                    score = 0
                    if _WORLDWIDE_CAP_SUMMARY_RE.search(c_top):
                        score += 100
                    if len(c_years) >= 2:
                        score += 40
                    if title_matched:
                        score += 20
                    if cand_k in near_set:
                        score += 5
                    scored_cands.append((-score, cand_k, c_tid))
                scored_cands.sort()
                if scored_cands and (-scored_cands[0][0]) >= 140:
                    replacements = [scored_cands[0][2]]
                else:
                    replacements = [c_tid for _, _, c_tid in scored_cands[:3]]
                if replacements:
                    for r_tid in replacements:
                        _add_hint(r_tid)
                    proved_reserves_to_drop.add(tid)
                continue

        # 3. Strict sibling expansion: plural intro, stacked years, explicit (continued),
        # and comparative-period panels sharing table structure (zero singular/same-title over-expansion)
        _seed_tbl = _get_tbl(f"table_{seed_num:04d}")
        _seed_top = _html_table_top_text(_seed_tbl) if _seed_tbl is not None else seed_title
        _seed_years = {int(y) for y in _YEAR_TOKEN_RE.findall(_seed_top)}
        _seed_title_base = _CONTINUED_TITLE_RE.sub("", seed_title).strip().casefold()
        _is_plural_intro = bool(_PLURAL_TABLES_INTRO_RE.search(seed_title) or _PLURAL_TABLES_INTRO_RE.search(hint_title))
        added_siblings = 0
        for k in range(seed_num + 1, seed_num + 8):
            if added_siblings >= 4:
                break
            meta = meta_by_num.get(k)
            if meta is None:
                break
            t_str_clean = _clean_outline_title(meta.get("title"))
            rc = int(meta.get("row_count") or 0)
            if t_str_clean and _NEW_NOTE_HEADING_RE.match(t_str_clean) and t_str_clean.casefold() != seed_title.casefold():
                break
            if rc < 4:
                continue
            cand_tid = f"table_{k:04d}"
            if cand_tid in excl_set:
                break
            cand_tbl = _get_tbl(cand_tid)
            seed_role = str((_seed_tbl or {}).get("source_role") or "")
            cand_role = str((cand_tbl or {}).get("source_role") or "")
            if cand_role in {"exhibit", "subsidiary_exhibit"}:
                break
            has_own_heading = bool(
                t_str_clean
                and not _STANDALONE_YEAR_RE.match(t_str_clean)
                and not _PERIOD_HEADING_ONLY_RE.match(t_str_clean)
            )
            if has_own_heading:
                direct_cand_role = classify_block_source_role(
                    graph=graph_low,
                    title=t_str_clean,
                    form=form,
                    industry=industry,
                ).source_role
                if direct_cand_role in {
                    "excluded_note",
                    "exhibit",
                    "subsidiary_exhibit",
                    "glossary_reference",
                    "parent_statement",
                    "financial_summary",
                    "financial_restatement",
                }:
                    break
                if direct_cand_role == "statement_total_only" and seed_role != "statement_total_only":
                    break
            elif (
                cand_role == "statement_total_only"
                and seed_role != "statement_total_only"
                and bool(cand_tbl and cand_tbl.get("ixbrl_facts"))
                and not _html_tables_share_structure(_seed_tbl, cand_tbl)
            ):
                break
            t_base_low = _CONTINUED_TITLE_RE.sub("", t_str_clean).strip().casefold()
            include_sib = False
            if _is_plural_intro and t_str_clean == "":
                include_sib = True
            elif _STANDALONE_YEAR_RE.match(t_str_clean):
                yr_val = int(t_str_clean)
                if _is_plural_intro or (len(_seed_years) == 1 and 1 <= abs(yr_val - next(iter(_seed_years))) <= 2):
                    include_sib = True
            elif (
                _seed_title_base
                and len(_seed_title_base) >= 6
                and _seed_title_base not in {"(unaudited)", "unaudited"}
                and _CONTINUED_TITLE_RE.search(t_str_clean)
                and t_base_low == _seed_title_base
            ):
                include_sib = True
            elif (
                (t_str_clean == "" or _PERIOD_HEADING_ONLY_RE.match(t_str_clean))
                and _html_tables_share_structure(_seed_tbl, cand_tbl)
            ):
                include_sib = True
            if include_sib:
                _add_hint(cand_tid)
                added_siblings += 1
            else:
                break

    drop_ids = proved_reserves_to_drop | footnote_stubs_to_drop
    if drop_ids:
        expanded_hints = [t for t in expanded_hints if t not in drop_ids]
        expanded_allowed = {t for t in expanded_allowed if t not in drop_ids}

    # 4. Primary Consolidated Statement of Operations/Income prepending when an oversea chapter title requests it
    if graph_low == "oversea" and _INCOME_STMT_TITLE_RE.search(str(chapter_title or "")):
        has_primary = False
        for tid in expanded_hints:
            m_num = _SINGLE_TABLE_ID_RE.match(tid)
            if not m_num:
                continue
            num = int(m_num.group(1))
            meta = meta_by_num.get(num) or {}
            t_str = _clean_outline_title(meta.get("title"))
            rc = int(meta.get("row_count") or 0)
            next_title = _clean_outline_title((meta_by_num.get(num + 1) or {}).get("title"))
            if rc >= 12:
                _h_tbl = _get_tbl(tid)
                _h_top = _html_table_top_text(_h_tbl, max_rows=4) if _h_tbl is not None else t_str
                if not _DECOY_FOOTNOTE_INCOME_REF_RE.search(_h_top) and not _NON_INCOME_PRIMARY_STMT_RE.search(_h_top):
                    if (
                        (_PRIMARY_INCOME_STMT_HEADING_RE.search(_h_top) and "comprehensive" not in _h_top.casefold())
                        or _COMPREHENSIVE_INCOME_HEADING_RE.search(next_title)
                    ):
                        has_primary = True
                        break
        if not has_primary:
            primary_k: Optional[int] = None
            for k in sorted(meta_by_num):
                meta = meta_by_num[k]
                t_str = _clean_outline_title(meta.get("title"))
                rc = int(meta.get("row_count") or 0)
                if (
                    rc >= 12
                    and _PRIMARY_INCOME_STMT_HEADING_RE.search(t_str)
                    and "comprehensive" not in t_str.casefold()
                    and not _DECOY_FOOTNOTE_INCOME_REF_RE.search(t_str)
                    and not _NON_INCOME_PRIMARY_STMT_RE.search(t_str)
                ):
                    primary_k = k
                    break
            if primary_k is None:
                for c_num in sorted(meta_by_num):
                    c_title = _clean_outline_title((meta_by_num[c_num] or {}).get("title"))
                    if _COMPREHENSIVE_INCOME_HEADING_RE.search(c_title) and not _DECOY_FOOTNOTE_INCOME_REF_RE.search(c_title):
                        for cand_k in (c_num - 1, c_num - 2):
                            cand_meta = meta_by_num.get(cand_k)
                            if cand_meta is None:
                                continue
                            cand_rc = int(cand_meta.get("row_count") or 0)
                            cand_t = _clean_outline_title(cand_meta.get("title"))
                            if _NON_INCOME_PRIMARY_STMT_RE.search(cand_t) or _DECOY_FOOTNOTE_INCOME_REF_RE.search(cand_t):
                                continue
                            if cand_rc >= 12:
                                primary_k = cand_k
                                break
                            if cand_k == c_num - 1 and cand_rc >= 4:
                                break
                        if primary_k is not None:
                            break
            # Fallback 1: inspect preceding_context + title + top-5 grid rows across ALL rc >= 12 tables
            if primary_k is None:
                for k in sorted(meta_by_num):
                    meta = meta_by_num[k]
                    if int(meta.get("row_count") or 0) < 12:
                        continue
                    t_str = _clean_outline_title(meta.get("title"))
                    if _DECOY_FOOTNOTE_INCOME_REF_RE.search(t_str) or _NON_INCOME_PRIMARY_STMT_RE.search(t_str):
                        continue
                    cand_tbl = _get_tbl(f"table_{k:04d}")
                    top_txt = _html_table_top_text(cand_tbl, max_rows=5) if cand_tbl is not None else t_str
                    if (
                        _PRIMARY_INCOME_STMT_HEADING_RE.search(top_txt)
                        and "comprehensive" not in top_txt.casefold()
                        and not _DECOY_FOOTNOTE_INCOME_REF_RE.search(top_txt)
                        and not _NON_INCOME_PRIMARY_STMT_RE.search(top_txt)
                    ):
                        primary_k = k
                        break
            # Fallback 2: combined Statement of Comprehensive Income that prints Revenue + Operating/Net Earnings
            if primary_k is None:
                for k in sorted(meta_by_num):
                    meta = meta_by_num[k]
                    if int(meta.get("row_count") or 0) < 20:
                        continue
                    t_str = _clean_outline_title(meta.get("title"))
                    cand_tbl = _get_tbl(f"table_{k:04d}")
                    if cand_tbl is None:
                        continue
                    top_txt = _html_table_top_text(cand_tbl, max_rows=3)
                    if not _COMPREHENSIVE_INCOME_HEADING_RE.search(top_txt) or _DECOY_FOOTNOTE_INCOME_REF_RE.search(top_txt):
                        continue
                    body_parts: list[str] = []
                    for row in (cand_tbl.get("grid") or ())[:25]:
                        non_empty = [_clean_outline_title(c) for c in row if _clean_outline_title(c)]
                        body_parts.extend(non_empty[:2])
                    body_txt = " ".join(body_parts)
                    if _COMBINED_PNL_REV_RE.search(body_txt) and _COMBINED_PNL_EARN_RE.search(body_txt):
                        primary_k = k
                        break
            if primary_k is not None:
                p_tid = f"table_{primary_k:04d}"
                if p_tid not in expanded_hints:
                    expanded_hints.insert(0, p_tid)
                expanded_allowed.add(p_tid)

        # Drop pure derivative/hedge/tax footnote decoys once a real primary P&L or segment table is present
        if len(expanded_hints) >= 2:
            decoy_tids: set[str] = set()
            for tid in expanded_hints:
                m_num = _SINGLE_TABLE_ID_RE.match(tid)
                if not m_num:
                    continue
                t_str = _clean_outline_title((meta_by_num.get(int(m_num.group(1))) or {}).get("title"))
                if _DECOY_OVERSEA_TABLE_RE.search(t_str):
                    decoy_tids.add(tid)
            if decoy_tids and len(decoy_tids) < len(expanded_hints):
                expanded_hints = [t for t in expanded_hints if t not in decoy_tids]
                expanded_allowed = {t for t in expanded_allowed if t not in decoy_tids}

    return expanded_hints, sorted(expanded_allowed)


def partition_html_table_clusters(
    table_hints: Sequence[str],
    *,
    min_tables_to_partition: int = 3,
    max_gap: int = 1,
    max_cluster_size: int = 2,
) -> list[list[str]]:
    """Group ``>= 3`` hinted HTML tables into focused adjacent clusters (``gap <= 1``, max 2 tables each)."""
    deduped: list[str] = []
    for raw in table_hints:
        norm = _normalize_single_table_id(raw)
        if norm and norm not in deduped:
            deduped.append(norm)
    if not deduped:
        return []
    if len(deduped) < min_tables_to_partition:
        return [deduped]

    indexed: list[tuple[int, str]] = []
    non_numeric: list[str] = []
    for tid in deduped:
        m = _SINGLE_TABLE_ID_RE.match(tid)
        if m:
            indexed.append((int(m.group(1)), tid))
        else:
            non_numeric.append(tid)
    indexed.sort(key=lambda pair: pair[0])

    clusters: list[list[str]] = []
    if indexed:
        cur_indices: list[int] = [indexed[0][0]]
        cur_ids: list[str] = [indexed[0][1]]
        for idx_num, tid in indexed[1:]:
            if (idx_num - cur_indices[-1] <= max_gap) and (len(cur_ids) < max_cluster_size):
                cur_indices.append(idx_num)
                cur_ids.append(tid)
            else:
                clusters.append(cur_ids)
                cur_indices = [idx_num]
                cur_ids = [tid]
        clusters.append(cur_ids)

    for tid in non_numeric:
        clusters.append([tid])

    return clusters


def _format_page_cluster_range(pages: Sequence[int]) -> str:
    if not pages:
        return ""
    if len(pages) == 1:
        return str(pages[0])
    if pages[-1] - pages[0] == len(pages) - 1:
        return f"{pages[0]}-{pages[-1]}"
    return ",".join(str(p) for p in pages)


def _remap_subsession_refs(
    prefix: str,
    committed_facts: Sequence[Mapping[str, Any]],
    evidence_refs: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Prefix every ``ref_id`` in facts and evidence refs so sub-sessions never collide."""

    def _pref(rid: Any) -> Any:
        if isinstance(rid, str) and rid.strip():
            s = rid.strip()
            return s if s.startswith(prefix) else f"{prefix}{s}"
        return rid

    remapped_refs: list[dict[str, Any]] = []
    for ref in evidence_refs or ():
        if not isinstance(ref, Mapping):
            continue
        r_copy = dict(ref)
        if r_copy.get("ref_id"):
            r_copy["ref_id"] = _pref(r_copy["ref_id"])
        remapped_refs.append(r_copy)

    remapped_facts: list[dict[str, Any]] = []
    for fact in committed_facts or ():
        if not isinstance(fact, Mapping):
            continue
        f_copy = dict(fact)
        for key in _REF_STR_KEYS:
            if key in f_copy and f_copy[key]:
                f_copy[key] = _pref(f_copy[key])
        for key in _REF_LIST_KEYS:
            val = f_copy.get(key)
            if isinstance(val, list):
                new_list = []
                for item in val:
                    if isinstance(item, str):
                        new_list.append(_pref(item))
                    elif isinstance(item, Mapping):
                        ic = dict(item)
                        if ic.get("ref_id"):
                            ic["ref_id"] = _pref(ic["ref_id"])
                        new_list.append(ic)
                    else:
                        new_list.append(item)
                f_copy[key] = new_list
        field_refs = f_copy.get("field_refs")
        if isinstance(field_refs, Mapping):
            f_copy["field_refs"] = {k: _pref(v) for k, v in field_refs.items()}
        remapped_facts.append(f_copy)

    return remapped_facts, remapped_refs


_EXTRACTOR_CODE_FINGERPRINT_DIRS: tuple[str, ...] = (
    "finance_report_harness/source_extractor",
    "finance_report_harness/agent_runtime",
    "finance_report_harness/doc_tools",
    "finance_report_harness/storage",
)
_EXTRACTOR_CODE_FINGERPRINT_EXTRA_FILES: tuple[str, ...] = (
    "finance_report_harness/source_extractor/cip_stage_b.py",
    "finance_report_harness/source_extractor/contract_lexicon_v1.json",
    "finance_report_harness/llm/openai_client.py",
    "finance_report_harness/extraction_rules.py",
    "finance_report_harness/entities.py",
    "finance_report_harness/report_periods.py",
    "finance_report_harness/period_evidence.py",
)


@functools.lru_cache(maxsize=1)
def compute_extractor_code_fingerprint() -> str:
    """Compute a deterministic SHA-256 over extractor, runtime, doc-tool, lexicon, transport, and CIP balance sources."""
    repo_root = Path(__file__).resolve().parents[2]
    digest = hashlib.sha256()
    digest.update(str(EXTRACTOR_VERSION).encode("utf-8"))
    digest.update(b"\0")
    seen_rel: set[str] = set()
    files: list[Path] = []
    for rel_dir in _EXTRACTOR_CODE_FINGERPRINT_DIRS:
        target_dir = repo_root / rel_dir
        if target_dir.is_dir():
            for p in target_dir.rglob("*.py"):
                if p.is_file():
                    rel = p.relative_to(repo_root).as_posix()
                    if rel not in seen_rel:
                        seen_rel.add(rel)
                        files.append(p)
    for rel_file in _EXTRACTOR_CODE_FINGERPRINT_EXTRA_FILES:
        extra_p = repo_root / rel_file
        if extra_p.is_file():
            rel = extra_p.relative_to(repo_root).as_posix()
            if rel not in seen_rel:
                seen_rel.add(rel)
                files.append(extra_p)
    for path in sorted(files, key=lambda p: p.relative_to(repo_root).as_posix()):
        rel_posix = path.relative_to(repo_root).as_posix()
        digest.update(rel_posix.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _resolve_client_config(llm_client: Any) -> Any:
    cfg = getattr(llm_client, "config", None)
    if cfg is not None:
        return cfg
    return None


def compute_prompt_and_model_signature(
    request: SourceExtractionRequest,
    *,
    llm_client: Any = None,
    allowed_tiers: Optional[Collection[str]] = None,
    avoid_tiers: Optional[Collection[str]] = None,
    source_type: str = "",
) -> tuple[str, str]:
    """Compute ``(prompt_sha256, model_signature_sha256)`` for cache key isolation."""
    sys_prompt = build_system_prompt(request)
    user_prompt = build_user_prompt(request)
    prompt_raw = json.dumps([sys_prompt, user_prompt], ensure_ascii=False, separators=(",", ":"))
    prompt_sha256 = hashlib.sha256(prompt_raw.encode("utf-8")).hexdigest()

    eff_src_type = source_type
    if not eff_src_type:
        eff_src_type, _, _ = _resolve_source_type_and_paths(request)
    eff_allowed = _resolve_allowed_tiers(llm_client, eff_src_type, allowed_tiers)
    eff_avoid = tuple(sorted(str(t).strip() for t in (avoid_tiers or ()) if str(t).strip()))

    cfg = _resolve_client_config(llm_client)
    if cfg is None and llm_client is None:
        from finance_report_harness.llm.openai_client import load_settings
        cfg = load_settings()
    provider_models = [[getattr(cfg, "model", ""), getattr(cfg, "base_url", "")]]
    eff_cip_stage_b = bool(
        getattr(request, "enable_cip_stage_b", False)
        or os.environ.get("ENABLE_CIP_STAGE_B", "").strip() == "1"
    )
    model_payload = {
        "allowed_tiers": list(eff_allowed) if eff_allowed is not None else None,
        "avoid_tiers": list(eff_avoid),
        "providers": provider_models,
        "cip_stage_b": eff_cip_stage_b,
    }
    model_raw = json.dumps(model_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    model_signature = hashlib.sha256(model_raw.encode("utf-8")).hexdigest()
    return prompt_sha256, model_signature


def compute_cache_key(
    request: SourceExtractionRequest,
    source_sha256: str,
    *,
    prompt_sha256: str = "",
    model_signature: str = "",
    code_fingerprint: str = "",
    consensus_passes: int = 1,
    external_exhibit_sha256: str = "",
) -> str:
    """Compute the deterministic SHA256 disk-cache key for a native-source extraction."""
    payload: list[Any] = [
        str(source_sha256 or ""),
        str(request.graph or "").strip().lower(),
        str(request.page_range or "").strip(),
        sorted(int(p) for p in (request.target_pages or ()) if int(p) > 0),
        str(request.chapter_title or "").strip(),
        sorted(str(s).strip() for s in (request.sections_hint or ()) if str(s).strip()),
        EXTRACTOR_VERSION,
    ]
    if prompt_sha256 or model_signature or code_fingerprint:
        payload.extend(
            [
                str(prompt_sha256 or ""),
                str(model_signature or ""),
                str(code_fingerprint or ""),
            ]
        )
    if int(consensus_passes or 1) > 1:
        payload.append(f"consensus={int(consensus_passes)}")
    if bool(getattr(request, "enable_cip_stage_b", False) or os.environ.get("ENABLE_CIP_STAGE_B", "").strip() == "1"):
        payload.append("cip_stage_b=1")
    req_ind = str(getattr(request, "industry", "") or "").strip()
    if req_ind:
        payload.append(f"industry={req_ind}")
    if external_exhibit_sha256:
        payload.append(f"exhibit_sha256={external_exhibit_sha256}")
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _cache_file_path(cache_dir: Path, graph: str, cache_key: str) -> Path:
    safe_graph = str(graph or "unknown").strip().lower()
    return cache_dir / f"{safe_graph}_{cache_key[:32]}.json"


def _is_hex64_no_regex(val: Any) -> bool:
    s = str(val or "").strip().lower()
    return len(s) == 64 and all(c in "0123456789abcdef" for c in s)


def _is_recoverable_non_adopted_error_route(
    rt: Mapping[str, Any],
    *,
    allowed_tiers: Optional[Collection[str]] = None,
) -> bool:
    """Return True iff an error route was a recovered transient retry or non-adopted adjudication attempt."""
    if not isinstance(rt, Mapping):
        return False
    is_err = str(rt.get("status") or "").strip().lower() == "error" or bool(rt.get("error"))
    if not is_err:
        return False
    is_transient = bool(rt.get("transient_retry"))
    is_discarded_ws4 = bool(rt.get("ws4_retry")) and rt.get("ws4_retry_adopted") is False
    is_adj = bool(
        rt.get("consensus_adjudication")
        or rt.get("missing_section_recovery")
        or rt.get("missing_supply_section_recovery")
    )
    is_discarded_adj = is_adj and rt.get("adjudication_adopted") is False
    if not (is_transient or is_discarded_ws4 or is_discarded_adj):
        return False
    if not _is_hex64_no_regex(rt.get("request_sha256")):
        return False
    if not str(rt.get("error") or "").strip():
        return False
    tier_s = str(rt.get("tier") or "").strip()
    if allowed_tiers is not None:
        allowed_set = {str(t).strip() for t in allowed_tiers if str(t).strip()}
        if allowed_set and tier_s not in allowed_set:
            return False
    return True


def _load_cached_output(
    cache_path: Path,
    request: Optional[SourceExtractionRequest] = None,
    *,
    expected_prompt_sha256: str = "",
    expected_model_signature: str = "",
    expected_code_fingerprint: str = "",
    expected_consensus_passes: int = 1,
) -> Optional[SourceExtractionOutput]:
    if not cache_path.is_file():
        return None
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, Mapping):
        return None
    if raw.get("status") != "completed" or raw.get("extractor_version") != EXTRACTOR_VERSION:
        return None
    if raw.get("error"):
        return None
    if expected_prompt_sha256 and str(raw.get("prompt_sha256") or "") != expected_prompt_sha256:
        return None
    if expected_model_signature and str(raw.get("model_signature") or "") != expected_model_signature:
        return None
    if expected_code_fingerprint and str(raw.get("code_fingerprint") or "") != expected_code_fingerprint:
        return None
    eff_expected_passes = max(1, int(expected_consensus_passes or 1))
    cached_passes = int(raw.get("consensus_passes") or (0 if raw.get("consensus_compiled") else 1))
    if cached_passes != eff_expected_passes:
        return None
    raw_traj_statuses = [str(x) for x in (raw.get("traj_statuses") or ())]
    raw_traj_receipts = [dict(x) for x in (raw.get("traj_receipts") or ()) if isinstance(x, Mapping)]
    raw_cons_compiled = [dict(x) for x in (raw.get("consensus_trajectories_compiled") or ()) if isinstance(x, Mapping)]
    if eff_expected_passes > 1:
        if (
            raw_traj_statuses != ["completed"] * eff_expected_passes
            or len(raw_traj_receipts) != eff_expected_passes
            or len(raw_cons_compiled) != eff_expected_passes
        ):
            return None

    raw_routes = [dict(x) for x in (raw.get("route_history") or ()) if isinstance(x, Mapping)]
    if any(
        (str(r.get("status") or "").strip().lower() == "error" or bool(r.get("error")))
        and not _is_recoverable_non_adopted_error_route(r)
        for r in raw_routes
    ):
        return None
    if raw.get("traj_receipts_sha256") and str(raw.get("traj_receipts_sha256")) != _canonical_json_sha256(raw_traj_receipts):
        return None
    if raw.get("route_history_sha256") and str(raw.get("route_history_sha256")) != _canonical_json_sha256(raw_routes):
        return None

    committed_facts = [dict(x) for x in (raw.get("committed_facts") or ()) if isinstance(x, Mapping)]
    if raw.get("committed_facts_sha256") and str(raw.get("committed_facts_sha256")) != _canonical_json_sha256(committed_facts):
        return None
    evidence_refs = [dict(x) for x in (raw.get("evidence_refs") or ()) if isinstance(x, Mapping)]
    graph_name = str((request.graph if request is not None else None) or raw.get("graph") or "").strip().lower()

    if (
        not raw.get("consensus_compiled")
        and request is not None
        and committed_facts
        and evidence_refs
        and graph_name in {"supply", "capacity", "oversea"}
    ):
        src_type, _, _ = _resolve_source_type_and_paths(request)
        req_pages = parse_page_range(request.page_range, request.target_pages) if src_type == "pdf" else []
        compiler_data = compile_committed_facts_to_graph_json(graph_name, committed_facts, evidence_refs, request)
        fact_page_map, per_page_compiler_data = build_per_page_outputs(
            graph_name,
            committed_facts,
            evidence_refs,
            request,
            requested_pages=req_pages,
        )
    else:
        raw_fpm = raw.get("fact_page_map") or {}
        fact_page_map = {}
        if isinstance(raw_fpm, Mapping):
            for k, v in raw_fpm.items():
                try:
                    pg = int(k)
                except (TypeError, ValueError):
                    continue
                if isinstance(v, list):
                    fact_page_map[pg] = [dict(x) for x in v if isinstance(x, Mapping)]

        raw_pp = raw.get("per_page_compiler_data") or {}
        per_page_compiler_data = {}
        if isinstance(raw_pp, Mapping):
            for k, v in raw_pp.items():
                try:
                    pg = int(k)
                except (TypeError, ValueError):
                    continue
                if isinstance(v, Mapping):
                    per_page_compiler_data[pg] = dict(v)
        compiler_data = dict(raw.get("compiler_data") or {})
        if raw.get("compiler_data_sha256") and str(raw.get("compiler_data_sha256")) != _canonical_json_sha256(compiler_data):
            return None

    raw_per_pass_trajs = [
        {
            "pass_idx": int(x.get("pass_idx", idx)),
            "status": str(x.get("status") or "completed"),
            "committed_facts": [dict(f) for f in (x.get("committed_facts") or ()) if isinstance(f, Mapping)],
            "evidence_refs": [dict(r) for r in (x.get("evidence_refs") or ()) if isinstance(r, Mapping)],
        }
        for idx, x in enumerate(raw.get("per_pass_raw_trajectories") or ())
        if isinstance(x, Mapping)
    ]

    return SourceExtractionOutput(
        status="completed",
        graph=graph_name or str(raw.get("graph") or ""),
        doc_id=str((request.doc_id if request is not None and request.doc_id else None) or raw.get("doc_id") or ""),
        compiler_data=compiler_data,
        committed_facts=committed_facts,
        fact_page_map=fact_page_map,
        per_page_compiler_data=per_page_compiler_data,
        extractor_version=str(raw.get("extractor_version") or EXTRACTOR_VERSION),
        cache_hit=True,
        usage_summary=dict(raw.get("usage_summary") or {}),
        route_history=raw_routes,
        error=None,
        evidence_refs=evidence_refs,
        traj_statuses=raw_traj_statuses or ["completed"],
        traj_receipts=raw_traj_receipts,
        consensus_trajectories_compiled=raw_cons_compiled,
        per_pass_raw_trajectories=raw_per_pass_trajs,
    )


def _write_cached_output(
    cache_path: Path,
    output: SourceExtractionOutput,
    *,
    prompt_sha256: str = "",
    model_signature: str = "",
    code_fingerprint: str = "",
    consensus_passes: int = 1,
    consensus_compiled: bool = False,
    consensus_trajectories_compiled: Optional[Sequence[Mapping[str, Any]]] = None,
) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "status": output.status,
        "graph": output.graph,
        "doc_id": output.doc_id,
        "compiler_data": output.compiler_data,
        "compiler_data_sha256": _canonical_json_sha256(output.compiler_data),
        "committed_facts": output.committed_facts,
        "committed_facts_sha256": _canonical_json_sha256(output.committed_facts),
        "evidence_refs": list(output.evidence_refs or ()),
        "fact_page_map": {str(k): v for k, v in output.fact_page_map.items()},
        "per_page_compiler_data": {str(k): v for k, v in output.per_page_compiler_data.items()},
        "extractor_version": output.extractor_version,
        "prompt_sha256": prompt_sha256,
        "model_signature": model_signature,
        "code_fingerprint": code_fingerprint,
        "consensus_passes": max(1, int(consensus_passes or 1)),
        "consensus_compiled": bool(consensus_compiled),
        "traj_statuses": list(output.traj_statuses or ()),
        "traj_receipts": list(output.traj_receipts or ()),
        "traj_receipts_sha256": _canonical_json_sha256(list(output.traj_receipts or ())),
        "usage_summary": output.usage_summary,
        "route_history": output.route_history,
        "route_history_sha256": _canonical_json_sha256(list(output.route_history or ())),
        "error": output.error,
    }
    if consensus_trajectories_compiled is not None:
        payload["consensus_trajectories_compiled"] = list(consensus_trajectories_compiled)
    raw_pp_trajs = getattr(output, "per_pass_raw_trajectories", None)
    if raw_pp_trajs:
        payload["per_pass_raw_trajectories"] = [dict(x) for x in raw_pp_trajs if isinstance(x, Mapping)]
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    fd, tmp_name = tempfile.mkstemp(prefix=".report_cache_", suffix=".tmp", dir=str(cache_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
        tmp_path.replace(cache_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _resolve_allowed_tiers(
    llm_client: Any,
    source_type: str,
    allowed_tiers: Optional[Collection[str]],
) -> Optional[tuple[str, ...]]:
    """A local run uses only the explicitly configured endpoint."""
    if allowed_tiers is not None:
        return tuple(allowed_tiers)
    return None


def _clone_fresh_budget(template: SessionBudget) -> SessionBudget:
    return SessionBudget(
        max_steps=template.max_steps,
        max_wall_seconds=template.max_wall_seconds,
        max_crops=template.max_crops,
        max_total_tokens=template.max_total_tokens,
    )


def _aggregate_usage_summaries(summaries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if not summaries:
        return {}
    if len(summaries) == 1:
        return dict(summaries[0])
    sum_int_keys = ("steps_used", "crops_used", "prompt_tokens", "completion_tokens", "total_tokens", "llm_calls")
    agg: dict[str, Any] = {"sub_sessions": len(summaries)}
    for k in sum_int_keys:
        agg[k] = sum(int(s.get(k) or 0) for s in summaries)
    agg["elapsed_seconds"] = round(sum(float(s.get("elapsed_seconds") or 0.0) for s in summaries), 3)
    for k in ("max_steps", "max_crops", "max_total_tokens", "max_wall_seconds"):
        if k in summaries[0]:
            agg[k] = summaries[0][k]
    exhausted = [s.get("exhausted_reason") for s in summaries if s.get("exhausted_reason")]
    agg["exhausted_reason"] = exhausted[0] if exhausted else None
    return agg


def _empty_output(
    request: SourceExtractionRequest,
    *,
    status: str,
    error: Optional[str] = None,
    usage_summary: Optional[dict[str, Any]] = None,
    route_history: Optional[list[dict[str, Any]]] = None,
) -> SourceExtractionOutput:
    empty_data = compile_committed_facts_to_graph_json(request.graph, [], [], request)
    return SourceExtractionOutput(
        status=status,
        graph=str(request.graph or "").strip().lower(),
        doc_id=str(request.doc_id or ""),
        compiler_data=empty_data,
        committed_facts=[],
        fact_page_map={},
        per_page_compiler_data={},
        extractor_version=EXTRACTOR_VERSION,
        cache_hit=False,
        usage_summary=dict(usage_summary or {}),
        route_history=list(route_history or []),
        error=error,
    )


def _resolve_subsession_workers(subsession_workers: Optional[int]) -> int:
    if subsession_workers is not None:
        return max(1, int(subsession_workers))
    raw = str(os.environ.get("SOURCE_EXTRACTOR_SUBSESSION_WORKERS", "1") or "1").strip()
    try:
        val = int(raw)
    except ValueError:
        return 1
    return max(1, val)


_CONSENSUS_UNIT_SCALE_MAP: tuple[tuple[str, float], ...] = (
    ("十亿元", 1e9),
    ("十億港元", 1e9),
    ("billions", 1e9),
    ("billion", 1e9),
    ("亿元", 1e8),
    ("億元", 1e8),
    ("亿港元", 1e8),
    ("億港元", 1e8),
    ("亿美元", 1e8),
    ("億美元", 1e8),
    ("千万元", 1e7),
    ("千萬元", 1e7),
    ("百万元", 1e6),
    ("百萬元", 1e6),
    ("百万港元", 1e6),
    ("百萬港元", 1e6),
    ("百万美元", 1e6),
    ("百萬美元", 1e6),
    ("rmb in millions", 1e6),
    ("$ in millions", 1e6),
    ("millions", 1e6),
    ("million", 1e6),
    ("万元", 1e4),
    ("萬元", 1e4),
    ("万港元", 1e4),
    ("萬港元", 1e4),
    ("万美元", 1e4),
    ("萬美元", 1e4),
    ("千元", 1e3),
    ("千港元", 1e3),
    ("千美元", 1e3),
    ("hk$'000", 1e3),
    ("rmb'000", 1e3),
    ("us$'000", 1e3),
    ("$ in thousands", 1e3),
    ("thousands", 1e3),
    ("thousand", 1e3),
)


def _consensus_monetary_multiplier(unit: Any) -> float:
    u = unicodedata.normalize("NFKC", str(unit or "")).strip().casefold()
    if not u:
        return 1.0
    for token, mult in _CONSENSUS_UNIT_SCALE_MAP:
        if token in u:
            return mult
    return 1.0


def _consensus_value_sig(raw_val: Any, unit: Any = "", metric: Any = "") -> str:
    """Build a canonical scale-normalized numeric or string signature for cross-trajectory voting."""
    if raw_val is None:
        return ""
    if isinstance(raw_val, bool):
        return f"b:{raw_val}"
    met_low = str(metric or "").strip().casefold()
    u_low = unicodedata.normalize("NFKC", str(unit or "")).strip().casefold()
    raw_str = unicodedata.normalize("NFKC", str(raw_val)).strip() if not isinstance(raw_val, (int, float)) else ""
    has_pct_symbol = ("%" in raw_str) or ("％" in raw_str) or ("%" in u_low) or ("％" in u_low)
    is_ratio_metric = (
        has_pct_symbol
        or u_low in {"percent", "ratio", "pct"}
        or any(k in met_low for k in ("percentage", "ratio", "margin", "progress", "rate", "yoy"))
    )

    fv: Optional[float] = None
    if isinstance(raw_val, (int, float)):
        cand_f = float(raw_val)
        if cand_f == cand_f and abs(cand_f) < 1e300:
            fv = cand_f
    else:
        if not raw_str:
            return ""
        cand = raw_str
        neg = cand.startswith("(") and cand.endswith(")")
        if neg:
            cand = cand[1:-1].strip()
        for ch in ("$", "¥", "￥", "€", "£", "%", "％", ",", "，", " "):
            cand = cand.replace(ch, "")
        try:
            cand_f = float(cand)
            if cand_f == cand_f and abs(cand_f) < 1e300:
                fv = -abs(cand_f) if neg else cand_f
        except ValueError:
            fv = None

    if fv is not None:
        if fv == 0.0:
            fv = 0.0
        if is_ratio_metric:
            if u_low == "ratio" and not has_pct_symbol and 0.0 < abs(fv) <= 1.0:
                fv = fv * 100.0
            return f"pct:{fv:.4g}"
        mult = _consensus_monetary_multiplier(unit)
        scaled = fv * mult
        if scaled == 0.0:
            scaled = 0.0
        return f"n:{scaled:.4g}"

    alnum = "".join(ch for ch in raw_str.casefold() if ch.isalnum())
    return f"s:{alnum}"


def _consensus_fact_key(
    graph: str,
    fact: Mapping[str, Any],
    *,
    tx_category_sig: str = "",
) -> tuple[str, str, str, str, str, str, str, str]:
    sec = _normalize_section_name(graph, fact.get("section") or fact.get("record_type") or "")
    ent_raw = str(fact.get("entity") or fact.get("entity_name") or "").strip()
    if sec == "plant_base_capacity" and "::" not in ent_raw:
        bname = str(fact.get("base_name") or "").strip()
        prod = str(fact.get("product") or "").strip()
        if bname or prod:
            left = bname or ent_raw
            ent_raw = f"{left}::{prod}".strip(":") if prod else left
    ent_clean = clean_entity_name(ent_raw, section=sec)
    ent_sig = "".join(ch for ch in unicodedata.normalize("NFKC", ent_clean).casefold() if ch.isalnum())
    met_sig = str(fact.get("metric") or fact.get("field") or "").strip().casefold()
    pe = str(fact.get("period_end") or "").strip()[:10]
    pt = str(fact.get("period_type") or "").strip().upper()
    tr = str(fact.get("table_role") or "").strip().lower()
    if graph == "capacity":
        if sec == "fundraising_project" and not tr:
            tr = "committed"
        elif sec == "construction_project" and not tr:
            tr = "cip_balance" if pt == "POINT" else "cip_movement"
        elif sec in {"product_capacity", "plant_base_capacity"}:
            tr = ""
    else:
        tr = ""
    vsig = _consensus_value_sig(fact.get("value"), unit=fact.get("unit") or "", metric=met_sig)
    cat_sig = tx_category_sig if sec == "related_transactions" else ""
    return (sec, ent_sig, met_sig, pe, pt, tr, cat_sig, vsig)


def _fact_evidence_richness(
    fact: Mapping[str, Any],
    ref_by_id: Mapping[str, Mapping[str, Any]],
) -> tuple[int, int]:
    rid = str(fact.get("ref_id") or fact.get("evidence_ref_id") or "").strip()
    ref = ref_by_id.get(rid)
    kind_score = 0
    if isinstance(ref, Mapping):
        rk = str(ref.get("kind") or "")
        if rk == "ixbrl_fact":
            kind_score = 3
        elif rk in {"pdf_cell", "html_cell"}:
            kind_score = 2
        else:
            kind_score = 1
    field_score = sum(
        1
        for k in ("unit", "currency", "period_start", "raw_value", "table_role")
        if str(fact.get(k) or "").strip()
    )
    return (kind_score, field_score)


def _build_grounded_evidence_for_adjudication(
    fact: Mapping[str, Any],
    ref_by_id: Mapping[str, Mapping[str, Any]],
    row_stubs: Mapping[tuple[str, int], str],
    col_headers: Mapping[tuple[str, int], str],
    page_lines: Mapping[int, list[str]],
) -> dict[str, Any]:
    rid = str(fact.get("ref_id") or fact.get("evidence_ref_id") or "").strip()
    ref = ref_by_id.get(rid)
    ev: dict[str, Any] = {"ref_id": rid}
    if not isinstance(ref, Mapping):
        return ev
    ev["kind"] = str(ref.get("kind") or "")
    ev["ref_text"] = str(ref.get("text") or "")[:160]
    pg = ref.get("page")
    dom_v = ref.get("dom_id")
    src_k = ""
    if dom_v:
        src_k = str(dom_v).split(":", 1)[0].split("#", 1)[0].strip()
        ev["table_id"] = src_k
    elif isinstance(pg, int) and pg > 0:
        src_k = f"p{pg}"
        ev["page"] = pg
    row_i = ref.get("row")
    col_i = ref.get("col")
    if isinstance(row_i, int):
        ev["row"] = row_i
        if src_k and (src_k, row_i) in row_stubs:
            ev["row_col0_stub"] = row_stubs[(src_k, row_i)]
    if isinstance(col_i, int):
        ev["col"] = col_i
        if src_k and (src_k, col_i) in col_headers:
            ev["col_header"] = col_headers[(src_k, col_i)]
    ix = ref.get("ixbrl_meta")
    if isinstance(ix, Mapping):
        per = ix.get("period") if isinstance(ix.get("period"), Mapping) else {}
        ev["ixbrl"] = {
            "concept": str(ix.get("concept") or "")[:80],
            "start": str(per.get("start_date") or "")[:10],
            "end": str(per.get("end_date") or "")[:10],
            "scale": ix.get("scale"),
            "unit": ix.get("unit"),
        }
    if isinstance(pg, int) and pg in page_lines:
        ev["page_context"] = page_lines[pg][:4]
    return ev


def _parse_adjudication_keep_indices(raw_text: str, max_len: int) -> set[int]:
    txt = str(raw_text or "").strip()
    if not txt:
        return set()
    start = txt.find("{")
    end = txt.rfind("}")
    if start < 0 or end <= start:
        return set()
    try:
        obj = json.loads(txt[start : end + 1])
    except ValueError:
        return set()
    if not isinstance(obj, Mapping):
        return set()
    raw_idx = obj.get("keep_indices")
    if not isinstance(raw_idx, list):
        return set()
    kept: set[int] = set()
    for item in raw_idx:
        try:
            iv = int(item)
            if 0 <= iv < max_len:
                kept.add(iv)
        except (TypeError, ValueError):
            continue
    return kept


def _norm_consensus_entity_key(raw: Any) -> str:
    """Canonicalize compiled entity/label text across Traditional/Simplified and trailing short acronyms."""
    from finance_report_harness.source_extractor.adapter import _ADAPTER_TRAD_TO_SIMP

    t = unicodedata.normalize("NFKC", str(raw or "")).translate(_ADAPTER_TRAD_TO_SIMP).casefold().strip()
    if not t:
        return ""
    if t.endswith(")") and "(" in t:
        idx = t.rfind("(")
        inner = t[idx + 1 : -1].strip()
        if idx >= 6 and 1 <= len(inner) <= 8 and inner.isalnum():
            t = t[:idx].strip()
    return "".join(ch for ch in t if ch.isalnum())


_FACILITY_ACRONYM_STOP_WORDS: frozenset[str] = frozenset({"of", "and", "the", "co", "ltd", "inc"})
_CAPACITY_OP_CANON_PAIRS: tuple[tuple[str, str], ...] = (
    ("≤", "<="),
    ("≥", ">="),
    ("−", "-"),
    ("＜", "<"),
    ("＞", ">"),
    ("＝", "="),
    ("＋", "+"),
    ("－", "-"),
)
_CAPACITY_PRESERVED_OP_CHARS: frozenset[str] = frozenset({"<", ">", "=", "±", "+"})


def _canonicalize_capacity_comparison_ops(t: str) -> str:
    """Canonicalize Unicode/full-width comparison operators and minus signs without regexes."""
    out = t
    for src_op, dst_op in _CAPACITY_OP_CANON_PAIRS:
        if src_op in out:
            out = out.replace(src_op, dst_op)
    return out


def _compact_capacity_key_preserve_digit_seps(t: str) -> str:
    """Compact alphanumeric + CJK characters while preserving digit separators and comparison operators/signs."""
    t_canon = _canonicalize_capacity_comparison_ops(t)
    out: list[str] = []
    n = len(t_canon)
    for idx, ch in enumerate(t_canon):
        if ch.isalnum() or ch in _CAPACITY_PRESERVED_OP_CHARS:
            out.append(ch)
        elif (
            ch in {".", "/"}
            and 0 < idx < n - 1
            and t_canon[idx - 1].isascii()
            and t_canon[idx - 1].isdigit()
            and t_canon[idx + 1].isascii()
            and t_canon[idx + 1].isdigit()
        ):
            out.append(ch)
        elif ch == "-" and idx + 1 < n and t_canon[idx + 1].isascii() and t_canon[idx + 1].isdigit():
            if (
                idx == 0
                or not t_canon[idx - 1].isalnum()
                or (t_canon[idx - 1].isascii() and t_canon[idx - 1].isdigit())
            ):
                out.append(ch)
    return "".join(out)


def _norm_capacity_consensus_key(raw: Any) -> str:
    """Qualifier-preserving capacity consensus key (never strips parenthetical grade/phase/line qualifiers)."""
    from finance_report_harness.source_extractor.adapter import _ADAPTER_TRAD_TO_SIMP

    t = unicodedata.normalize("NFKC", str(raw or "")).translate(_ADAPTER_TRAD_TO_SIMP).casefold().strip()
    if not t:
        return ""
    return _compact_capacity_key_preserve_digit_seps(t)


def _norm_capacity_facility_key(raw: Any) -> str:
    """Canonicalize capacity facility/base_name while stripping trailing `(ACRONYM)` only on verified initials."""
    from finance_report_harness.source_extractor.adapter import _ADAPTER_TRAD_TO_SIMP

    t = unicodedata.normalize("NFKC", str(raw or "")).translate(_ADAPTER_TRAD_TO_SIMP).casefold().strip()
    if not t:
        return ""
    if t.endswith(")") and "(" in t:
        idx = t.rfind("(")
        inner = t[idx + 1 : -1].strip()
        if idx >= 6 and 2 <= len(inner) <= 8 and inner.isascii() and inner.isalpha():
            prefix = t[:idx].strip()
            if not any(ch.isalnum() and not ch.isascii() for ch in prefix):
                raw_words = "".join((ch if ch.isalnum() else " ") for ch in prefix).split()
                sig_words = [w for w in raw_words if w not in _FACILITY_ACRONYM_STOP_WORDS]
                initials = "".join(w[0] for w in sig_words if w)
                if initials == inner:
                    t = prefix
    return _compact_capacity_key_preserve_digit_seps(t)


_INLINE_BASE_UNIT_TOKENS: frozenset[str] = frozenset({
    "元", "rmb", "cny", "usd", "hkd", "eur", "gbp", "jpy",
    "美元", "港元", "港币", "人民币", "欧元", "英镑", "日元",
    "元人民币", "人民币元", "元港币", "港币元", "港元整",
})


def _has_inline_unit_text(val: Any) -> bool:
    """Return True when ``val`` is a string carrying its own inline unit word (e.g. ``'403624 万元'``)."""
    if not isinstance(val, str):
        return False
    s = unicodedata.normalize("NFKC", val).strip()
    if not s:
        return False
    for idx, ch in enumerate(s):
        if ch.isalpha():
            if ch in {"e", "E"} and 0 < idx < len(s) - 1 and s[idx - 1].isdigit() and (s[idx + 1].isdigit() or s[idx + 1] in "+-"):
                continue
            return True
    return False


def _compiled_num_sig(val: Any, scale_hint: Any = "") -> Optional[str]:
    """Parse a compiled numeric/percent value (including inline unit suffixes) into a canonical signature."""
    if val is None or isinstance(val, bool):
        return None
    fv: Optional[float] = None
    inline_unit = ""
    if isinstance(val, (int, float)):
        cand = float(val)
        if cand == cand and abs(cand) < 1e300:
            fv = cand
    else:
        s = unicodedata.normalize("NFKC", str(val)).strip()
        if not s:
            return None
        neg = s.startswith("(") and s.endswith(")")
        if neg:
            s = s[1:-1].strip()
        for ch in ("$", "¥", "￥", "€", "£", "%", "％", ",", "，"):
            s = s.replace(ch, "")
        s = s.strip()
        if not s:
            return None
        num_chars: list[str] = []
        seen_dot = False
        idx = 0
        while idx < len(s):
            ch = s[idx]
            if ch in "+-" and idx == 0:
                num_chars.append(ch)
            elif ch.isdigit():
                num_chars.append(ch)
            elif ch == "." and not seen_dot:
                seen_dot = True
                num_chars.append(ch)
            else:
                break
            idx += 1
        num_str = "".join(num_chars)
        rest = s[idx:].strip()
        if not num_str or num_str in {"+", "-", ".", "+.", "-."}:
            return None
        if rest:
            rest_clean = rest.replace(" ", "")
            if _consensus_monetary_multiplier(rest_clean) != 1.0 or rest_clean.casefold() in _INLINE_BASE_UNIT_TOKENS:
                inline_unit = rest_clean
            else:
                return None
        try:
            cand = float(num_str)
            if cand == cand and abs(cand) < 1e300:
                fv = -abs(cand) if neg else cand
        except ValueError:
            fv = None
    if fv is None:
        return None
    if inline_unit:
        mult = _consensus_monetary_multiplier(inline_unit)
    else:
        mult = _consensus_monetary_multiplier(scale_hint) if scale_hint else 1.0
    scaled = fv * mult
    if scaled == 0.0:
        return "0"
    return f"{scaled:.4g}"


def _ops_num_sig_no_regex(val: Any, unit: Any = "") -> Optional[str]:
    """Scale-normalize physical count/volume magnitude prefixes (万片/万吨/亿度/百万) for operations_data consensus."""
    sig = _compiled_num_sig(val, unit)
    if sig is None or sig == "0":
        return sig
    from finance_report_harness.source_extractor.adapter import _ADAPTER_TRAD_TO_SIMP

    u = unicodedata.normalize("NFKC", str(unit or "")).translate(_ADAPTER_TRAD_TO_SIMP).strip()
    if not u or _consensus_monetary_multiplier(u) != 1.0:
        return sig
    mult = 1.0
    if len(u) >= 3 and u.startswith("百万") and u[2] not in {"千", "兆", "亿"}:
        mult = 1e6
    elif len(u) >= 2 and u.startswith("万") and u[1] not in {"千", "兆", "亿"}:
        mult = 1e4
    elif len(u) >= 2 and u.startswith("亿") and u[1] not in {"千", "兆"}:
        mult = 1e8
    if mult == 1.0:
        return sig
    try:
        scaled = float(sig) * mult
    except ValueError:
        return sig
    return "0" if scaled == 0.0 else f"{scaled:.4g}"


def _compiled_atomic_keys_for_medoid(graph: str, cd: Mapping[str, Any]) -> set[str]:
    """Extract a lightweight set of compiled semantic keys for Medoid trajectory selection."""
    keys: set[str] = set()
    if not isinstance(cd, Mapping):
        return keys
    if graph == "oversea":
        fp = cd.get("financial_performance")
        if isinstance(fp, Mapping):
            for mk, mv in fp.items():
                if isinstance(mv, Mapping):
                    u_s = mv.get("unit") or ""
                    for pt in (mv.get("periods") or ()):
                        if isinstance(pt, Mapping):
                            ns = _compiled_num_sig(pt.get("value"), u_s)
                            if ns is not None:
                                keys.add(f"fp|{mk}|{str(pt.get('period_end') or '')[:10]}|{str(pt.get('period_type') or '').upper()}|{ns}")
        for sec, nf in (("business_segments", "segment_name"), ("products_services", "name"), ("geographic_markets", "region")):
            for item in (cd.get(sec) or ()):
                if not isinstance(item, Mapping):
                    continue
                ek = _norm_consensus_entity_key(item.get(nf) or item.get("name") or "")
                if not ek:
                    continue
                rev = item.get("revenue")
                if isinstance(rev, Mapping):
                    u_s = rev.get("unit") or ""
                    for pt in (rev.get("periods") or ()):
                        if isinstance(pt, Mapping):
                            ns = _compiled_num_sig(pt.get("value"), u_s)
                            if ns is not None:
                                keys.add(f"{sec}|{ek}|rev|{str(pt.get('period_end') or '')[:10]}|{str(pt.get('period_type') or '').upper()}|{ns}")
                fm = item.get("financial_metrics")
                if isinstance(fm, Mapping):
                    for mk, mv in fm.items():
                        if isinstance(mv, Mapping):
                            u_s = mv.get("unit") or ""
                            for pt in (mv.get("periods") or ()):
                                if isinstance(pt, Mapping):
                                    ns = _compiled_num_sig(pt.get("value"), u_s)
                                    if ns is not None:
                                        keys.add(f"{sec}|{ek}|{mk}|{str(pt.get('period_end') or '')[:10]}|{str(pt.get('period_type') or '').upper()}|{ns}")
    elif graph == "capacity":
        cap_d = cd.get("capacity_data")
        if isinstance(cap_d, Mapping):
            for rlist in cap_d.values():
                if not isinstance(rlist, list):
                    continue
                for r in rlist:
                    if not isinstance(r, Mapping):
                        continue
                    ek = "::".join(
                        part
                        for part in (
                            _norm_capacity_facility_key(r.get("base_name") or ""),
                            _norm_capacity_consensus_key(r.get("product") or ""),
                            _norm_capacity_consensus_key(r.get("project_name") or ""),
                        )
                        if part
                    )
                    keys.add(f"{r.get('record_type') or ''}|{r.get('table_role') or ''}|{str(r.get('period_end') or '')[:10]}|{ek}")
    else:
        for sec, nf in (
            ("major_suppliers", "supplier_name"),
            ("major_customers", "customer_name"),
            ("main_business_composition", "product_name"),
            ("product_volumes", "product_name"),
            ("shareholders", "name"),
            ("subsidiaries", "subsidiary_name"),
            ("related_companies", "related_party_name"),
            ("related_transactions", "related_party_name"),
            ("persons", "person_name"),
        ):
            for r in (cd.get(sec) or ()):
                if isinstance(r, Mapping):
                    ek = _norm_consensus_entity_key(r.get(nf) or r.get("name") or "")
                    if ek:
                        keys.add(f"{sec}|{ek}|{str(r.get('period_end') or '')[:10]}")
    return keys


def _pick_medoid_trajectory_index(graph: str, valid_trajs: Sequence[Mapping[str, Any]]) -> int:
    if len(valid_trajs) <= 1:
        return 0
    key_sets = [_compiled_atomic_keys_for_medoid(graph, t.get("compiler_data") or {}) for t in valid_trajs]
    best_idx = 0
    best_score = (-1.0, -1)
    for i, ki in enumerate(key_sets):
        sims: list[float] = []
        for j, kj in enumerate(key_sets):
            if i == j:
                continue
            union_sz = len(ki | kj)
            sims.append(1.0 if union_sz == 0 else (len(ki & kj) / union_sz))
        avg_sim = sum(sims) / max(1, len(sims))
        score = (avg_sim, len(ki))
        if score > best_score:
            best_score = score
            best_idx = i
    return best_idx


def _rescale_compiled_value_for_unit(val: Any, src_unit: Any, dst_unit: Any) -> Any:
    """Rescale a compiled numeric value when source and destination monetary units differ."""
    if val is None or isinstance(val, bool):
        return val
    mult_src = _consensus_monetary_multiplier(src_unit)
    mult_dst = _consensus_monetary_multiplier(dst_unit)
    if mult_src == mult_dst or mult_dst <= 0.0:
        return val
    fv: Optional[float] = None
    if isinstance(val, (int, float)):
        cand = float(val)
        if cand == cand and abs(cand) < 1e300:
            fv = cand
    else:
        s = unicodedata.normalize("NFKC", str(val)).strip()
        if not s:
            return val
        neg = s.startswith("(") and s.endswith(")")
        if neg:
            s = s[1:-1].strip()
        for ch in ("$", "¥", "￥", "€", "£", ",", "，", " "):
            s = s.replace(ch, "")
        try:
            cand = float(s)
            if cand == cand and abs(cand) < 1e300:
                fv = -abs(cand) if neg else cand
        except ValueError:
            fv = None
    if fv is None:
        return val
    converted = fv * (mult_src / mult_dst)
    if converted == 0.0:
        converted = 0.0
    if isinstance(val, (int, float)):
        return round(converted, 6)
    formatted = f"{converted:.6f}".rstrip("0").rstrip(".")
    return "0" if formatted in {"", "-0"} else formatted


def _derive_client_single_route_defaults(
    client: Any,
    allowed_tiers: Optional[Collection[str]] = None,
) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    from finance_report_harness.llm.openai_client import provider_key
    from finance_report_harness.llm.openai_client import infer_model_family

    allowed_list = [str(t).strip() for t in (allowed_tiers or ()) if str(t).strip()]
    default_tier = allowed_list[0] if len(allowed_list) == 1 else None
    cfg = getattr(client, "config", None)
    if cfg is None and hasattr(client, "_inner"):
        cfg = getattr(getattr(client, "_inner", None), "config", None)
    if cfg is None:
        return default_tier, None, None, None
    provs = list(getattr(cfg, "providers", None) or ())
    matched_p = None
    if default_tier:
        cands = [p for p in provs if str(getattr(p, "name", "") or "").strip() == default_tier]
        if len(cands) == 1:
            matched_p = cands[0]
    elif provs:
        cands = [p for p in provs if float(getattr(p, "weight", 0.0) or 0.0) > 0]
        if len(cands) == 1:
            matched_p = cands[0]
    if matched_p is not None:
        p_tier = str(getattr(matched_p, "name", "") or "").strip() or default_tier
        p_models = [str(m).strip() for m in (getattr(matched_p, "models", None) or ()) if str(m).strip()]
        p_model = p_models[0] if len(p_models) == 1 else (str(getattr(matched_p, "model", "") or "").strip() or None)
        p_family = infer_model_family(p_model) if p_model else None
        raw_url = str(getattr(matched_p, "base_url", None) or getattr(matched_p, "url", None) or "").strip()
        p_provider = provider_key(raw_url) if raw_url else None
        return p_tier, p_model, p_family, p_provider
    if not provs:
        c_model = str(getattr(cfg, "model", "") or "").strip() or None
        c_family = infer_model_family(c_model) if c_model else None
        c_url = str(getattr(cfg, "base_url", "") or "").strip()
        c_provider = provider_key(c_url) if c_url else None
        return default_tier, c_model, c_family, c_provider
    return default_tier, None, None, None


def _extract_adjudication_route_meta(
    r_meta: Any,
    *,
    kind_key: str,
    section_name: str,
    allowed_tiers: Optional[Collection[str]] = None,
    client: Any = None,
    error: Optional[Exception] = None,
    request_sha256: str = "",
    response_sha256: str = "",
    adjudication_adopted: Optional[bool] = None,
    parse_failed: bool = False,
) -> dict[str, Any]:
    d_tier, d_model, d_family, d_provider = _derive_client_single_route_defaults(client, allowed_tiers)
    prior_failed: list[dict[str, Any]] = []
    adm_at = None
    comp_at = None
    if isinstance(r_meta, Mapping):
        tier = r_meta.get("tier") or d_tier
        model = r_meta.get("model") or d_model
        family = r_meta.get("family") or d_family
        resp_model = r_meta.get("response_model")
        provider = r_meta.get("provider") or d_provider
        adm_at = r_meta.get("admitted_at_monotonic")
        comp_at = r_meta.get("completed_at_monotonic")
        raw_prior = r_meta.get("failed_attempts") or ()
    elif r_meta is not None:
        tier = getattr(r_meta, "tier", None) or d_tier
        model = getattr(r_meta, "model", None) or d_model
        family = getattr(r_meta, "family", None) or d_family
        resp_model = getattr(r_meta, "response_model", None)
        provider = getattr(r_meta, "provider", None) or d_provider
        adm_at = getattr(r_meta, "admitted_at_monotonic", None)
        comp_at = getattr(r_meta, "completed_at_monotonic", None)
        raw_prior = getattr(r_meta, "failed_attempts", None) or ()
    else:
        term_att = getattr(error, "_terminal_route_attempt", None) if error is not None else None
        t_map = term_att if isinstance(term_att, Mapping) else {}
        tier = t_map.get("tier") or d_tier
        model = t_map.get("model") or d_model
        family = t_map.get("family") or d_family
        resp_model = None
        provider = t_map.get("provider") or d_provider
        adm_at = t_map.get("admitted_at_monotonic")
        comp_at = t_map.get("completed_at_monotonic")
        raw_prior = (getattr(error, "_failed_route_attempts", None) or ()) if error is not None else ()

    for fa in raw_prior:
        if isinstance(fa, Mapping):
            fa_rec: dict[str, Any] = {
                "request_seq": len(prior_failed) + 1,
                "step": 1,
                "http_retry_count": len(prior_failed),
                kind_key: section_name,
                "section": section_name,
                "consensus_adjudication": True,
                "adjudication_adopted": False,
                "transient_retry": True,
                "internal_http_retry": True,
                "tier": fa.get("tier") or d_tier,
                "model": fa.get("model") or d_model,
                "family": fa.get("family") or d_family,
                "response_model": None,
                "provider": fa.get("provider") or d_provider,
                "status": "error",
                "completion_marker": "error",
                "error_type": str(fa.get("error_type") or "HTTPAttemptError"),
                "error": AgentSessionRunner._sanitize_route_error(fa.get("error") or "HTTPAttemptError"),
                "request_sha256": request_sha256,
                "response_sha256": "",
            }
            if fa.get("admitted_at_monotonic") is not None:
                fa_rec["admitted_at_monotonic"] = fa.get("admitted_at_monotonic")
            if fa.get("completed_at_monotonic") is not None:
                fa_rec["completed_at_monotonic"] = fa.get("completed_at_monotonic")
            prior_failed.append(fa_rec)

    rec: dict[str, Any] = {
        "request_seq": len(prior_failed) + 1,
        "step": 1,
        "http_retry_count": len(prior_failed),
        kind_key: section_name,
        "section": section_name,
        "consensus_adjudication": True,
        "tier": tier,
        "model": model,
        "family": family,
        "response_model": resp_model,
        "provider": provider,
        "status": "error" if error is not None else "completed",
        "completion_marker": "error" if error is not None else "stop",
        "request_sha256": request_sha256,
        "response_sha256": "" if error is not None else response_sha256,
    }
    if adjudication_adopted is not None:
        rec["adjudication_adopted"] = bool(adjudication_adopted)
    elif error is not None:
        rec["adjudication_adopted"] = False
    if parse_failed:
        rec["parse_failed"] = True
    if adm_at is not None:
        rec["admitted_at_monotonic"] = adm_at
    if comp_at is not None:
        rec["completed_at_monotonic"] = comp_at
    if error is not None:
        rec["error_type"] = type(error).__name__
        rec["error"] = AgentSessionRunner._sanitize_route_error(error)
    if prior_failed:
        rec["_prior_failed_routes"] = prior_failed
    return rec


def _verify_missing_oversea_section(
    section_name: str,
    candidate_items: Sequence[Mapping[str, Any]],
    traj_refs: Sequence[Mapping[str, Any]],
    merged_so_far: Mapping[str, Any],
    request: SourceExtractionRequest,
    client: Any,
    *,
    base_session_key: str,
    traj_facts: Sequence[Mapping[str, Any]] = (),
    is_supplemental_uninspected_source: bool = False,
    allowed_tiers: Optional[Collection[str]] = None,
    avoid_tiers: Collection[str] = (),
) -> tuple[bool, dict[str, Any], Optional[dict[str, Any]]]:
    """Run 1 strict grounded LLM check to recover a missing section or uninspected-source supplemental items in 1/3 trajectory."""
    if not candidate_items or client is None or not hasattr(client, "chat"):
        return False, {}, None
    fp_keys = sorted((merged_so_far.get("financial_performance") or {}).keys())
    ps_names = [
        str(x.get("name") or x.get("product_name") or "")
        for x in (merged_so_far.get("products_services") or ())[:25]
        if isinstance(x, Mapping)
    ]
    bs_names = [
        str(x.get("segment_name") or x.get("name") or "")
        for x in (merged_so_far.get("business_segments") or ())[:25]
        if isinstance(x, Mapping)
    ]
    ref_by_id: dict[str, Mapping[str, Any]] = {}
    for r in traj_refs:
        if isinstance(r, Mapping) and r.get("ref_id"):
            ref_by_id[str(r["ref_id"]).strip()] = r

    def _pack_ref(r: Mapping[str, Any]) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "kind": r.get("kind"),
            "page": r.get("page"),
            "dom_id": r.get("dom_id"),
            "row": r.get("row"),
            "col": r.get("col"),
            "text": str(r.get("text") or "")[:100],
        }
        ix = r.get("ixbrl_meta")
        if isinstance(ix, Mapping) and ix.get("concept"):
            entry["ixbrl_concept"] = str(ix.get("concept") or "")[:80]
        return entry

    eff_ind_ov = infer_filing_industry(
        industry=str(getattr(request, "industry", "") or ""),
        issuer_name=str(request.issuer_name or ""),
    )
    cand_ek_set = {
        _norm_consensus_entity_key(
            it.get("segment_name") or it.get("name") or it.get("product_name") or it.get("region") or ""
        )
        for it in candidate_items
        if isinstance(it, Mapping)
    }
    sec_refs: list[dict[str, Any]] = []
    seen_rids: set[str] = set()
    saw_sec_fact = False
    for f in traj_facts or ():
        if not isinstance(f, Mapping):
            continue
        if _normalize_section_name("oversea", f.get("section") or f.get("record_type") or "") != section_name:
            continue
        if is_supplemental_uninspected_source and cand_ek_set:
            f_ek = _norm_consensus_entity_key(
                f.get("entity") or f.get("entity_name") or f.get("segment_name") or f.get("name") or ""
            )
            if f_ek and f_ek not in cand_ek_set:
                continue
        saw_sec_fact = True
        rid = str(f.get("ref_id") or f.get("evidence_ref_id") or "").strip()
        if rid and rid not in seen_rids and rid in ref_by_id:
            r_cand = ref_by_id[rid]
            scope_ev = evaluate_ref_source_scope(
                r_cand,
                graph="oversea",
                section=section_name,
                metric=str(f.get("metric") or f.get("field") or ""),
                form=str(request.form_type or ""),
                industry=eff_ind_ov,
            )
            if not scope_ev.allowed or scope_ev.decision == "exclude":
                continue
            seen_rids.add(rid)
            sec_refs.append(_pack_ref(r_cand))
            if len(sec_refs) >= 40:
                break
    if saw_sec_fact and not sec_refs:
        return False, {}, None
    tail_tabular_refs = [
        r
        for r in traj_refs[-40:]
        if isinstance(r, Mapping) and r.get("kind") in {"ixbrl_fact", "html_cell", "pdf_cell"}
    ]
    sample_refs = sec_refs if sec_refs else [
        _pack_ref(r)
        for r in tail_tabular_refs
        if evaluate_ref_source_scope(
            r,
            graph="oversea",
            section=section_name,
            form=str(request.form_type or ""),
            industry=eff_ind_ov,
        ).allowed
    ]
    if tail_tabular_refs and not sample_refs:
        return False, {}, None
    if is_supplemental_uninspected_source:
        context_clause = (
            f"The candidate items for `{section_name}` came from a financial-note page or table that ONLY 1/3 extraction run "
            "opened (the other 2/3 runs never inspected that page/table). "
            "Approve ONLY if these items are valid supplemental disclosures from that uninspected Note/table "
            "(such as multi-year revenue disaggregation or segment note categories) that do NOT contradict or duplicate "
            "already-accepted items and do NOT violate exclusion rules (no balance-sheet items, no catch-all Other, no totals)."
        )
    else:
        context_clause = (
            f"Section `{section_name}` was empty in 2/3 extraction runs but populated in 1/3 run. "
            "Approve ONLY if the candidate items are genuinely disclosed in the filing's target section/tables, "
            "carry accurate values/periods, and do NOT violate exclusion rules."
        )
    sys_msg = (
        "You are a strict financial filing verification judge. "
        f"Issuer: {request.issuer_name} ({request.stock_code}), Market: {request.market}, Form: {request.form_type}, "
        f"Report Period End: {request.report_period_end}. "
        f"{context_clause} "
        "Return ONLY JSON `{\"approve_section\": true}` or `{\"approve_section\": false}`. "
        "Parent reportable segments in business_segments (e.g. '<Segment A>', '<Segment B>', '<Region>') are NOT duplicates "
        "of granular sub-product lines in products_services (e.g. '<Segment A> - <Product 1>', '<Segment B> - <Service 2>') "
        "— GAAP/IFRS disaggregation tables legitimately disclose both parent segment totals (business_segments) "
        "and sub-product lines (products_services). Reject for duplication ONLY if the exact same entity names "
        "and values were copied verbatim into both sections."
    )
    user_msg = json.dumps(
        {
            "section": section_name,
            "candidate_items": list(candidate_items)[:15],
            "already_accepted_fp_metrics": fp_keys,
            "already_accepted_business_segments": bs_names,
            "already_accepted_products_services": ps_names,
            "sample_grounded_refs": sample_refs,
        },
        ensure_ascii=False,
    )
    session_suffix = f"supp_{section_name}" if is_supplemental_uninspected_source else f"recover_{section_name}"
    chat_kwargs: dict[str, Any] = {
        "temperature": 0.0,
        "session_key": f"{base_session_key}:{session_suffix}",
        "require_vision": False,
        "return_route_meta": True,
    }
    if allowed_tiers is not None:
        chat_kwargs["allowed_tiers"] = allowed_tiers
    if avoid_tiers:
        chat_kwargs["avoid_tiers"] = avoid_tiers
    adj_msgs_ov = [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}]
    req_sha_ov = _canonical_json_sha256({"messages": adj_msgs_ov, "temperature": 0.0})
    try:
        raw_resp = client.chat(
            adj_msgs_ov,
            **chat_kwargs,
        )
    except Exception as exc:
        err_route = _extract_adjudication_route_meta(
            None,
            kind_key="missing_section_recovery",
            section_name=section_name,
            allowed_tiers=allowed_tiers,
            client=client,
            error=exc,
            request_sha256=req_sha_ov,
            adjudication_adopted=False,
        )
        err_calls = 1 + len(err_route.get("_prior_failed_routes") or ())
        return False, {"llm_calls": err_calls}, err_route

    if isinstance(raw_resp, tuple) and len(raw_resp) == 3:
        reply, u_obj, r_meta = raw_resp
    elif isinstance(raw_resp, tuple) and len(raw_resp) == 2:
        reply, u_obj = raw_resp
        r_meta = None
    else:
        reply, u_obj, r_meta = raw_resp, None, None
    route_d = _extract_adjudication_route_meta(
        r_meta,
        kind_key="missing_section_recovery",
        section_name=section_name,
        allowed_tiers=allowed_tiers,
        client=client,
        request_sha256=req_sha_ov,
        response_sha256=_canonical_json_sha256(reply),
    )
    usage_d: dict[str, Any] = {}
    if isinstance(u_obj, Mapping):
        for uk in ("prompt_tokens", "completion_tokens", "total_tokens"):
            usage_d[uk] = int(u_obj.get(uk) or 0)
    usage_d["llm_calls"] = 1 + len(route_d.get("_prior_failed_routes") or ())
    content = str((reply.get("content") if isinstance(reply, Mapping) else reply) or "").strip()
    s_idx, e_idx = content.find("{"), content.rfind("}")
    if s_idx < 0 or e_idx <= s_idx:
        route_d["parse_failed"] = True
        route_d["adjudication_adopted"] = False
        return False, usage_d, route_d
    try:
        parsed = json.loads(content[s_idx : e_idx + 1])
    except ValueError:
        route_d["parse_failed"] = True
        route_d["adjudication_adopted"] = False
        return False, usage_d, route_d
    approved_ov = bool(isinstance(parsed, Mapping) and parsed.get("approve_section") is True)
    route_d["adjudication_adopted"] = approved_ov
    return approved_ov, usage_d, route_d


def _parse_scaled_float_no_regex(val: Any, unit: Any = "") -> Optional[float]:
    """Parse a compiled numeric value into a scale-normalized float without regexes."""
    if val is None or isinstance(val, bool):
        return None
    fv: Optional[float] = None
    if isinstance(val, (int, float)):
        cand = float(val)
        if cand == cand and abs(cand) < 1e300:
            fv = cand
    else:
        s = unicodedata.normalize("NFKC", str(val)).strip()
        if not s:
            return None
        neg = s.startswith("(") and s.endswith(")")
        if neg:
            s = s[1:-1].strip()
        for ch in ("$", "¥", "￥", "€", "£", ",", "，", " "):
            s = s.replace(ch, "")
        try:
            cand = float(s)
            if cand == cand and abs(cand) < 1e300:
                fv = -abs(cand) if neg else cand
        except ValueError:
            fv = None
    if fv is None:
        return None
    return fv * _consensus_monetary_multiplier(unit)


def _verify_missing_supply_section(
    section_name: str,
    candidate_rows: Sequence[Mapping[str, Any]],
    traj_refs: Sequence[Mapping[str, Any]],
    merged_so_far: Mapping[str, Any],
    request: SourceExtractionRequest,
    client: Any,
    *,
    base_session_key: str,
    traj_facts: Sequence[Mapping[str, Any]] = (),
    allowed_tiers: Optional[Collection[str]] = None,
    avoid_tiers: Collection[str] = (),
) -> tuple[bool, dict[str, Any], Optional[dict[str, Any]]]:
    """Run 1 strict grounded LLM check to recover a missing supply section populated in 1/3 trajectory."""
    if not candidate_rows or client is None or not hasattr(client, "chat"):
        return False, {}, None
    eff_ind_sup = infer_filing_industry(
        industry=str(getattr(request, "industry", "") or ""),
        issuer_name=str(request.issuer_name or ""),
    )
    ref_by_id: dict[str, Mapping[str, Any]] = {}
    for r in traj_refs:
        if isinstance(r, Mapping) and r.get("ref_id"):
            ref_by_id[str(r["ref_id"]).strip()] = r
    sec_refs: list[dict[str, Any]] = []
    seen_rids: set[str] = set()
    has_tabular_grounding = False
    for f in traj_facts or ():
        if not isinstance(f, Mapping):
            continue
        if _normalize_section_name("supply", f.get("section") or f.get("record_type") or "") != section_name:
            continue
        rid = str(f.get("ref_id") or f.get("evidence_ref_id") or "").strip()
        if rid and rid not in seen_rids and rid in ref_by_id:
            r_obj = ref_by_id[rid]
            scope_ev = evaluate_ref_source_scope(
                r_obj,
                graph="supply",
                section=section_name,
                metric=str(f.get("metric") or f.get("field") or ""),
                form=str(request.form_type or ""),
                industry=eff_ind_sup,
            )
            if not scope_ev.allowed or scope_ev.decision == "exclude":
                continue
            if r_obj.get("kind") in {"pdf_cell", "html_cell", "ixbrl_fact"}:
                has_tabular_grounding = True
            seen_rids.add(rid)
            sec_refs.append({
                "kind": r_obj.get("kind"),
                "page": r_obj.get("page"),
                "dom_id": r_obj.get("dom_id"),
                "row": r_obj.get("row"),
                "col": r_obj.get("col"),
                "text": str(r_obj.get("text") or "")[:100],
            })
            if len(sec_refs) >= 30:
                break
    if not has_tabular_grounding:
        return False, {}, None
    populated_secs = [
        k for k in ("major_customers", "major_suppliers", "main_business_composition", "shareholders", "subsidiaries", "related_transactions")
        if merged_so_far.get(k)
    ]
    sys_msg = (
        "You are a strict financial filing verification judge. "
        f"Issuer: {request.issuer_name} ({request.stock_code}), Market: {request.market}, Form: {request.form_type}, "
        f"Report Period End: {request.report_period_end}. "
        f"Section `{section_name}` was empty in 2/3 extraction runs but populated from grounded table cells in 1/3 run. "
        "Approve ONLY if the candidate rows are genuinely disclosed in the target table/pages with accurate values/periods "
        "and do NOT violate exclusion rules (no anonymous counterparties, no totals/subtotals, no Other/Eliminations, "
        "no partial single-fee sub-schedules <50% of revenue). "
        "Return ONLY JSON `{\"approve_section\": true}` or `{\"approve_section\": false}`."
    )
    user_msg = json.dumps(
        {
            "section": section_name,
            "candidate_rows": list(candidate_rows)[:15],
            "already_populated_sections": populated_secs,
            "sample_grounded_refs": sec_refs,
        },
        ensure_ascii=False,
    )
    chat_kwargs: dict[str, Any] = {
        "temperature": 0.0,
        "session_key": f"{base_session_key}:recover_supply_{section_name}",
        "require_vision": False,
        "return_route_meta": True,
    }
    if allowed_tiers is not None:
        chat_kwargs["allowed_tiers"] = allowed_tiers
    if avoid_tiers:
        chat_kwargs["avoid_tiers"] = avoid_tiers
    adj_msgs_sup = [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}]
    req_sha_sup = _canonical_json_sha256({"messages": adj_msgs_sup, "temperature": 0.0})
    try:
        raw_resp = client.chat(
            adj_msgs_sup,
            **chat_kwargs,
        )
    except Exception as exc:
        err_route = _extract_adjudication_route_meta(
            None,
            kind_key="missing_supply_section_recovery",
            section_name=section_name,
            allowed_tiers=allowed_tiers,
            client=client,
            error=exc,
            request_sha256=req_sha_sup,
            adjudication_adopted=False,
        )
        err_calls = 1 + len(err_route.get("_prior_failed_routes") or ())
        return False, {"llm_calls": err_calls}, err_route

    if isinstance(raw_resp, tuple) and len(raw_resp) == 3:
        reply, u_obj, r_meta = raw_resp
    elif isinstance(raw_resp, tuple) and len(raw_resp) == 2:
        reply, u_obj = raw_resp
        r_meta = None
    else:
        reply, u_obj, r_meta = raw_resp, None, None
    route_d = _extract_adjudication_route_meta(
        r_meta,
        kind_key="missing_supply_section_recovery",
        section_name=section_name,
        allowed_tiers=allowed_tiers,
        client=client,
        request_sha256=req_sha_sup,
        response_sha256=_canonical_json_sha256(reply),
    )
    usage_d: dict[str, Any] = {}
    if isinstance(u_obj, Mapping):
        for uk in ("prompt_tokens", "completion_tokens", "total_tokens"):
            usage_d[uk] = int(u_obj.get(uk) or 0)
    usage_d["llm_calls"] = 1 + len(route_d.get("_prior_failed_routes") or ())
    content = str((reply.get("content") if isinstance(reply, Mapping) else reply) or "").strip()
    s_idx, e_idx = content.find("{"), content.rfind("}")
    if s_idx < 0 or e_idx <= s_idx:
        route_d["parse_failed"] = True
        route_d["adjudication_adopted"] = False
        return False, usage_d, route_d
    try:
        parsed = json.loads(content[s_idx : e_idx + 1])
    except ValueError:
        route_d["parse_failed"] = True
        route_d["adjudication_adopted"] = False
        return False, usage_d, route_d
    approved_sup = bool(isinstance(parsed, Mapping) and parsed.get("approve_section") is True)
    route_d["adjudication_adopted"] = approved_sup
    return approved_sup, usage_d, route_d


def _dedup_competing_oversea_segment_partitions(cd: dict[str, Any]) -> None:
    """Drop a competing secondary full-revenue segment table in `business_segments` when >=2 MD&A rows (with gross_margin) and >=2 Note rows (without gross_margin) EACH independently cover >=75% of consolidated revenue."""
    if not isinstance(cd, dict):
        return
    bs_list = cd.get("business_segments")
    fp_rev = (cd.get("financial_performance") or {}).get("revenue") if isinstance(cd.get("financial_performance"), Mapping) else None
    if not (isinstance(bs_list, list) and len(bs_list) >= 4 and isinstance(fp_rev, Mapping)):
        return
    gm_rows: list[Mapping[str, Any]] = []
    non_gm_rows: list[Mapping[str, Any]] = []
    for item in bs_list:
        if not isinstance(item, Mapping):
            continue
        fm = item.get("financial_metrics")
        has_gm = isinstance(fm, Mapping) and bool(fm.get("gross_margin") or fm.get("gross_profit_margin"))
        if has_gm:
            gm_rows.append(item)
        else:
            non_gm_rows.append(item)
    if len(gm_rows) < 2 or len(non_gm_rows) < 2:
        return

    fp_u = fp_rev.get("unit") or ""
    for pt in (fp_rev.get("periods") or ()):
        if not isinstance(pt, Mapping):
            continue
        pe = str(pt.get("period_end") or "")[:10]
        ptype = str(pt.get("period_type") or "").upper()
        fp_tot = _parse_scaled_float_no_regex(pt.get("value"), pt.get("unit") or fp_u)
        if not pe or fp_tot is None or fp_tot <= 0:
            continue

        def _sum_group_rev(rows: Sequence[Mapping[str, Any]]) -> float:
            total_s = 0.0
            for r in rows:
                rev_b = r.get("revenue")
                if not isinstance(rev_b, Mapping):
                    continue
                r_u = rev_b.get("unit") or ""
                for rpt in (rev_b.get("periods") or ()):
                    if (
                        isinstance(rpt, Mapping)
                        and str(rpt.get("period_end") or "")[:10] == pe
                        and str(rpt.get("period_type") or "").upper() == ptype
                    ):
                        fv = _parse_scaled_float_no_regex(rpt.get("value"), rpt.get("unit") or r_u)
                        if fv is not None:
                            total_s += fv
                        break
            return total_s

        if _sum_group_rev(gm_rows) >= 0.75 * fp_tot and _sum_group_rev(non_gm_rows) >= 0.75 * fp_tot:
            cd["business_segments"] = list(gm_rows)
            return


def _is_valid_consensus_trajectory(traj: Any) -> bool:
    """Return True iff a trajectory genuinely completed with facts or a verified no_disclosures receipt.

    Failed/partial/errored trajectories MUST NEVER count as empty consensus votes even when
    ``compile_committed_facts_to_graph_json`` populated non-empty ``period_context`` / ``company_info``.
    """
    if not isinstance(traj, Mapping):
        return False
    if str(traj.get("status") or "") != "completed":
        return False
    if traj.get("error"):
        return False
    sub_covs = traj.get("sub_coverages")
    if isinstance(sub_covs, Sequence) and not isinstance(sub_covs, (str, bytes)):
        if any(str(c or "").strip().lower() == "partial" for c in sub_covs):
            return False
    sub_sts = traj.get("sub_statuses")
    if isinstance(sub_sts, Sequence) and not isinstance(sub_sts, (str, bytes)):
        if sub_sts and any(str(s or "").strip() != "completed" for s in sub_sts):
            return False
    if "all_no_disclosures" in traj:
        return bool(traj.get("committed_facts")) or bool(traj.get("all_no_disclosures"))
    return isinstance(traj.get("compiler_data"), Mapping)


def _canonical_json_sha256(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


_EXTRACTOR_METADATA_ONLY_KEYS = frozenset({
    "period_context",
    "doc_id",
    "report_last_date",
    "s_info_windcode",
    "company_name",
    "company_name_en",
    "company_abbr",
    "stock_code",
    "form_type",
    "report_period_end",
    "release_date",
    "market",
    "issuer_id",
    "issuer_name",
    "authority_profile",
    "_source_identity",
    "_source_md_path",
    "_disclosed_company_info_fields",
    "_disclosed_stock_info_fields",
    "_inferred_shareholder_type_names",
    "_pending_verification",
    "contract_version",
    "contract_lexicon_version",
    "extractor_version",
})


def _compiled_data_has_domain_rows(cdata: Mapping[str, Any], *, graph: str = "") -> bool:
    """Return True iff compiled `compiler_data` contains extracted domain records beyond metadata."""
    if not isinstance(cdata, Mapping) or not cdata:
        return False
    _ = graph
    for key, val in cdata.items():
        if key in _EXTRACTOR_METADATA_ONLY_KEYS or str(key).startswith("_"):
            continue
        if key == "company_info":
            if cdata.get("_disclosed_company_info_fields"):
                return True
            if isinstance(val, Mapping) and any(
                k not in {"company_name", "company_name_en", "company_abbr", "stock_code", "s_info_windcode"}
                and v not in (None, "", [], {})
                for k, v in val.items()
            ):
                return True
            continue
        if key == "stock_info":
            if cdata.get("_disclosed_stock_info_fields"):
                return True
            if isinstance(val, Mapping) and any(
                k not in {"stock_code", "s_info_windcode", "stock_abbr", "company_name"}
                and v not in (None, "", [], {})
                for k, v in val.items()
            ):
                return True
            continue
        if key in {"capacity_data", "supply_chain"}:
            if isinstance(val, Mapping) and any(isinstance(rows, (list, tuple)) and len(rows) > 0 for rows in val.values()):
                return True
            continue
        if key == "financial_performance":
            if isinstance(val, Mapping) and any(
                (isinstance(mv, Mapping) and bool(mv.get("periods"))) or (not isinstance(mv, Mapping) and bool(mv))
                for mv in val.values()
            ):
                return True
            continue
        if key == "supply_chain_summary":
            if isinstance(val, Mapping) and any(v not in (None, "", [], {}) for v in val.values()):
                return True
            continue
        if isinstance(val, Mapping):
            if any(v not in (None, "", [], {}) for v in val.values()):
                return True
        elif isinstance(val, (list, tuple, set)):
            if len(val) > 0:
                return True
        elif val not in (None, "", False):
            return True
    return False


def _build_trajectory_receipt(traj: Mapping[str, Any], default_pass_idx: int = 0) -> dict[str, Any]:
    p_idx = int(traj.get("pass_idx", default_pass_idx))
    routes = [dict(r) for r in (traj.get("route_history") or ()) if isinstance(r, Mapping)]
    cdata = traj.get("compiler_data") if isinstance(traj.get("compiler_data"), Mapping) else {}
    committed_list = [dict(f) for f in (traj.get("committed_facts") or ()) if isinstance(f, Mapping)]
    sub_sts = list(traj.get("sub_statuses") or ())
    has_domain_rows = _compiled_data_has_domain_rows(cdata, graph=str(traj.get("graph") or ""))
    return {
        "pass_idx": p_idx,
        "status": str(traj.get("status") or "error"),
        "error": traj.get("error"),
        "all_no_disclosures": bool(traj.get("all_no_disclosures")),
        "sub_session_count": len(sub_sts),
        "sub_statuses": sub_sts,
        "sub_coverages": list(traj.get("sub_coverages") or ()),
        "committed_fact_count": len(committed_list),
        "committed_facts_sha256": _canonical_json_sha256(committed_list),
        "adapter_filtered_all_committed": bool(len(committed_list) > 0 and not has_domain_rows),
        "evidence_ref_count": len(traj.get("evidence_refs") or ()),
        "route_count": len(routes),
        "compiler_data_sha256": _canonical_json_sha256(cdata),
        "usage_summary": dict(traj.get("usage_summary") or {}),
    }


def _merge_compiled_consensus_trajectories(
    graph: str,
    request: SourceExtractionRequest,
    trajectories: Sequence[Mapping[str, Any]],
    client: Any,
    *,
    base_session_key: str,
    allowed_tiers: Optional[Collection[str]] = None,
    avoid_tiers: Collection[str] = (),
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Merge K compiled ``compiler_data`` trajectories via schema-aware >=2/3 consensus + Medoid tie-breaking."""
    valid_trajs = [t for t in trajectories if _is_valid_consensus_trajectory(t)]
    if not valid_trajs:
        empty_cd = compile_committed_facts_to_graph_json(graph, [], [], request)
        return (
            empty_cd,
            [],
            [],
            {},
            [],
            {
                "passes": len(trajectories),
                "valid_passes": 0,
                "complete_consensus": False,
                "mode": "compiled_consensus",
            },
        )

    med_idx = _pick_medoid_trajectory_index(graph, valid_trajs)
    med_traj = valid_trajs[med_idx]
    med_facts = [dict(f) for f in (med_traj.get("committed_facts") or ()) if isinstance(f, Mapping)]
    med_refs = [dict(r) for r in (med_traj.get("evidence_refs") or ()) if isinstance(r, Mapping)]
    c_list = [dict(t.get("compiler_data") or {}) for t in valid_trajs]

    if len(valid_trajs) == 1:
        return (
            copy.deepcopy(c_list[0]),
            med_facts,
            med_refs,
            {},
            [],
            {
                "passes": len(trajectories),
                "valid_passes": 1,
                "complete_consensus": len(trajectories) == 1,
                "medoid_idx": 0,
                "mode": "compiled_consensus",
            },
        )

    maj = (len(valid_trajs) // 2) + 1
    adj_usage: dict[str, Any] = {}
    adj_routes: list[dict[str, Any]] = []
    adj_stream_seq_counters: dict[str, int] = {}

    def _append_adj_route(raw_adj_rt: Mapping[str, Any], *, section_val: str, stream_name: str) -> None:
        next_s = adj_stream_seq_counters.get(stream_name, 0) + 1
        adj_stream_seq_counters[stream_name] = next_s
        adj_routes.append({
            **dict(raw_adj_rt),
            "consensus_adjudication": True,
            "section": section_val,
            "adjudication_stream": stream_name,
            "request_seq": next_s,
            "step": int(raw_adj_rt.get("step") or 1),
        })
    recovered_sections: list[str] = []

    if graph == "oversea":
        base = copy.deepcopy(c_list[med_idx])
        # 1. financial_performance
        all_fp_mets: list[str] = []
        for c in c_list:
            fp = c.get("financial_performance")
            if isinstance(fp, Mapping):
                for m in fp:
                    if m not in all_fp_mets:
                        all_fp_mets.append(m)
        out_fp: dict[str, Any] = {}
        for m in all_fp_mets:
            pts_by_k: dict[tuple[str, str, str], list[tuple[int, str, str, dict[str, Any]]]] = {}
            order_k: list[tuple[str, str, str]] = []
            for t_i, c in enumerate(c_list):
                m_obj = (c.get("financial_performance") or {}).get(m)
                if not isinstance(m_obj, Mapping):
                    continue
                u_s = str(m_obj.get("unit") or "")
                cu_s = str(m_obj.get("currency") or "")
                seen_t: set[tuple[str, str, str]] = set()
                for pt in (m_obj.get("periods") or ()):
                    if not isinstance(pt, Mapping):
                        continue
                    pe = str(pt.get("period_end") or "")[:10]
                    ptype = str(pt.get("period_type") or "").upper()
                    ns = _compiled_num_sig(pt.get("value"), pt.get("unit") or u_s)
                    if ns is None:
                        continue
                    vk = (pe, ptype, ns)
                    if vk in seen_t:
                        continue
                    seen_t.add(vk)
                    if vk not in pts_by_k:
                        pts_by_k[vk] = []
                        order_k.append(vk)
                    pts_by_k[vk].append((t_i, u_s, cu_s, copy.deepcopy(dict(pt))))
            kept_pts: list[dict[str, Any]] = []
            win_u = ""
            win_c = ""
            for vk in order_k:
                votes = pts_by_k[vk]
                if len(votes) >= maj:
                    chosen = next((v for v in votes if v[0] == med_idx), votes[0])
                    if chosen[1] and not win_u:
                        win_u = chosen[1]
                    if chosen[2] and not win_c:
                        win_c = chosen[2]
                    kept_pts.append(chosen[3])
            if kept_pts:
                out_fp[m] = {"unit": win_u, "currency": win_c, "periods": kept_pts}
        base["financial_performance"] = out_fp
        established_fp_periods: set[tuple[str, str]] = {
            (str(pt.get("period_end") or "")[:10], str(pt.get("period_type") or "").upper())
            for mv in out_fp.values()
            if isinstance(mv, Mapping)
            for pt in (mv.get("periods") or ())
            if isinstance(pt, Mapping)
        }

        # 2. business_segments, products_services, geographic_markets (value-signature + name clustering)
        def _ref_source_id(ref: Mapping[str, Any]) -> str:
            t_id = str(ref.get("table_id") or "").strip()
            if t_id:
                return t_id.split(":", 1)[0].split("#", 1)[0].strip()
            dom_v = str(ref.get("dom_id") or "").strip()
            if dom_v:
                return dom_v.split(":", 1)[0].split("#", 1)[0].strip()
            pg = ref.get("page")
            if isinstance(pg, int) and pg > 0:
                return f"p{pg}"
            return ""

        opened_sources_per_traj: list[set[str]] = []
        ref_src_by_traj: list[dict[str, str]] = []
        for vt in valid_trajs:
            s_set: set[str] = set()
            r_map: dict[str, str] = {}
            for r in (vt.get("evidence_refs") or ()):
                if not isinstance(r, Mapping):
                    continue
                sid = _ref_source_id(r)
                if sid:
                    s_set.add(sid)
                    rid = str(r.get("ref_id") or "").strip()
                    if rid:
                        r_map[rid] = sid
            opened_sources_per_traj.append(s_set)
            ref_src_by_traj.append(r_map)

        sec_clusters_by_sec: dict[str, list[dict[str, Any]]] = {}
        accepted_sigs_by_sec: dict[str, set[tuple[str, str, str, str]]] = {}
        accepted_eks_by_sec: dict[str, set[str]] = {}

        for sec, name_field in (
            ("business_segments", "segment_name"),
            ("products_services", "name"),
            ("geographic_markets", "region"),
        ):
            sec_clusters: list[dict[str, Any]] = []
            for t_i, c in enumerate(c_list):
                raw_sec_items = [it for it in (c.get(sec) or ()) if isinstance(it, Mapping)]
                is_single_row_traj = len(raw_sec_items) == 1
                for item in raw_sec_items:
                    raw_nm = str(
                        item.get(name_field)
                        or item.get("name")
                        or item.get("product_name")
                        or item.get("segment_name")
                        or item.get("region")
                        or ""
                    ).strip()
                    ek = _norm_consensus_entity_key(raw_nm)
                    if not ek:
                        continue
                    blocks: list[tuple[str, Mapping[str, Any]]] = []
                    if isinstance(item.get("revenue"), Mapping):
                        blocks.append(("revenue", item["revenue"]))
                    if isinstance(item.get("long_lived_assets"), Mapping):
                        blocks.append(("long_lived_assets", item["long_lived_assets"]))
                    fm = item.get("financial_metrics")
                    if isinstance(fm, Mapping):
                        for mk, mv in fm.items():
                            if isinstance(mv, Mapping):
                                blocks.append((str(mk), mv))
                    item_pts: list[tuple[str, str, str, str, str, str, dict[str, Any]]] = []
                    seen_item_k: set[tuple[str, str, str, str]] = set()
                    for mk, b_obj in blocks:
                        u_b = str(b_obj.get("unit") or "")
                        c_b = str(b_obj.get("currency") or "")
                        for pt in (b_obj.get("periods") or ()):
                            if not isinstance(pt, Mapping):
                                continue
                            pe = str(pt.get("period_end") or "")[:10]
                            ptype = str(pt.get("period_type") or "").upper()
                            ns = _compiled_num_sig(pt.get("value"), pt.get("unit") or u_b)
                            if ns is None:
                                continue
                            pk_t = (mk, pe, ptype, ns)
                            if pk_t in seen_item_k:
                                continue
                            seen_item_k.add(pk_t)
                            item_pts.append((mk, u_b, c_b, pe, ptype, ns, copy.deepcopy(dict(pt))))
                    pts_sig = {(mk, pe, ptype, ns) for (mk, _, _, pe, ptype, ns, _) in item_pts if ns != "0"}

                    matched_cl = None
                    for cl in sec_clusters:
                        if t_i in cl["per_t"]:
                            continue
                        same_ek = ek in cl["ek_set"]
                        shared_pts = len(pts_sig & cl["pts_sig"])
                        sub_ek = any((ek in old_ek or old_ek in ek) for old_ek in cl["ek_set"] if old_ek)
                        if (
                            same_ek
                            or (shared_pts >= 2)
                            or (shared_pts >= 1 and ((is_single_row_traj and cl["all_single_row"]) or sub_ek))
                        ):
                            matched_cl = cl
                            break
                    if matched_cl is None:
                        sec_clusters.append({
                            "ek_set": {ek},
                            "names": [raw_nm],
                            "pts_sig": set(pts_sig),
                            "all_single_row": is_single_row_traj,
                            "per_t": {t_i: (copy.deepcopy(dict(item)), item_pts)},
                        })
                    else:
                        matched_cl["ek_set"].add(ek)
                        matched_cl["names"].append(raw_nm)
                        matched_cl["pts_sig"].update(pts_sig)
                        matched_cl["all_single_row"] = matched_cl["all_single_row"] and is_single_row_traj
                        matched_cl["per_t"][t_i] = (copy.deepcopy(dict(item)), item_pts)

            sec_clusters_by_sec[sec] = sec_clusters
            # Build per-cluster point votes & established periods
            established_sec_periods: set[tuple[str, str]] = set()
            cl_met_votes_list: list[
                tuple[
                    dict[str, Any],
                    dict[tuple[str, str, str, str], list[tuple[int, str, str, dict[str, Any]]]],
                    list[tuple[str, str, str, str]],
                ]
            ] = []
            for cl in sec_clusters:
                c_votes: dict[tuple[str, str, str, str], list[tuple[int, str, str, dict[str, Any]]]] = {}
                c_order: list[tuple[str, str, str, str]] = []
                for t_i, (_, item_pts) in cl["per_t"].items():
                    seen_t_cl: set[tuple[str, str, str, str]] = set()
                    for mk, u_b, c_b, pe, ptype, ns, pt_obj in item_pts:
                        vk = (mk, pe, ptype, ns)
                        if vk in seen_t_cl:
                            continue
                        seen_t_cl.add(vk)
                        if vk not in c_votes:
                            c_votes[vk] = []
                            c_order.append(vk)
                        c_votes[vk].append((t_i, u_b, c_b, pt_obj))
                for vk, votes in c_votes.items():
                    if len(votes) >= maj:
                        established_sec_periods.add((vk[1], vk[2]))
                cl_met_votes_list.append((cl, c_votes, c_order))

            established_periods = established_fp_periods | established_sec_periods
            out_items: list[dict[str, Any]] = []
            acc_sigs: set[tuple[str, str, str, str]] = set()
            acc_eks: set[str] = set()

            for cl, c_votes, c_order in cl_met_votes_list:
                if len(cl["per_t"]) < maj:
                    continue
                nms = cl["names"]
                if (
                    sec == "business_segments"
                    and cl["all_single_row"]
                    and any(
                        "reporting segment" in nm.casefold() or "reportable segment" in nm.casefold()
                        for nm in nms
                    )
                ):
                    best_nm = "Reportable segment"
                else:
                    best_nm = max(set(nms), key=lambda x: (nms.count(x), -len(x)))
                confirmed_mks = {vk[0] for vk, votes in c_votes.items() if len(votes) >= maj}
                slot_vks: dict[tuple[str, str, str], list[tuple[str, str, str, str]]] = {}
                slot_order: list[tuple[str, str, str]] = []
                for vk in c_order:
                    sk = (vk[0], vk[1], vk[2])
                    if sk not in slot_vks:
                        slot_vks[sk] = []
                        slot_order.append(sk)
                    slot_vks[sk].append(vk)

                rev_pts: list[dict[str, Any]] = []
                rev_u = ""
                rev_c = ""
                lla_pts: list[dict[str, Any]] = []
                lla_u = ""
                lla_c = ""
                fm_out: dict[str, dict[str, Any]] = {}
                comp_candidates: list[tuple[str, str, str, dict[str, Any]]] = []
                for sk in slot_order:
                    mk, pe, ptype = sk
                    vks_here = slot_vks[sk]
                    maj_vks = [vk for vk in vks_here if len(c_votes[vk]) >= maj]
                    if maj_vks:
                        for vk in maj_vks:
                            votes = c_votes[vk]
                            chosen = next((v for v in votes if v[0] == med_idx), votes[0])
                            _, u_b, c_b, pt_obj = chosen
                            pt_copy = copy.deepcopy(pt_obj)
                            if mk == "revenue":
                                if u_b and not rev_u:
                                    rev_u = u_b
                                if c_b and not rev_c:
                                    rev_c = c_b
                                if rev_u and u_b and rev_u != u_b:
                                    pt_copy["value"] = _rescale_compiled_value_for_unit(pt_copy.get("value"), u_b, rev_u)
                                rev_pts.append(pt_copy)
                            elif mk == "long_lived_assets":
                                if u_b and not lla_u:
                                    lla_u = u_b
                                if c_b and not lla_c:
                                    lla_c = c_b
                                if lla_u and u_b and lla_u != u_b:
                                    pt_copy["value"] = _rescale_compiled_value_for_unit(pt_copy.get("value"), u_b, lla_u)
                                lla_pts.append(pt_copy)
                            else:
                                slot = fm_out.setdefault(mk, {"unit": u_b, "currency": c_b, "periods": []})
                                if slot["unit"] and u_b and slot["unit"] != u_b:
                                    pt_copy["value"] = _rescale_compiled_value_for_unit(pt_copy.get("value"), u_b, slot["unit"])
                                slot["periods"].append(pt_copy)
                    elif (
                        mk in confirmed_mks
                        and (pe, ptype) in established_periods
                        and len(vks_here) == 1
                    ):
                        votes = c_votes[vks_here[0]]
                        chosen = next((v for v in votes if v[0] == med_idx), votes[0])
                        _, u_b, c_b, pt_obj = chosen
                        comp_candidates.append((mk, u_b, c_b, copy.deepcopy(pt_obj)))
                for mk, u_b, c_b, pt_copy in comp_candidates:
                    if mk == "revenue":
                        if rev_u and u_b and rev_u != u_b:
                            pt_copy["value"] = _rescale_compiled_value_for_unit(pt_copy.get("value"), u_b, rev_u)
                        elif u_b and not rev_u:
                            rev_u = u_b
                        if c_b and not rev_c:
                            rev_c = c_b
                        rev_pts.append(pt_copy)
                    elif mk == "long_lived_assets":
                        if lla_u and u_b and lla_u != u_b:
                            pt_copy["value"] = _rescale_compiled_value_for_unit(pt_copy.get("value"), u_b, lla_u)
                        elif u_b and not lla_u:
                            lla_u = u_b
                        if c_b and not lla_c:
                            lla_c = c_b
                        lla_pts.append(pt_copy)
                    else:
                        slot = fm_out.setdefault(mk, {"unit": u_b, "currency": c_b, "periods": []})
                        if slot["unit"] and u_b and slot["unit"] != u_b:
                            pt_copy["value"] = _rescale_compiled_value_for_unit(pt_copy.get("value"), u_b, slot["unit"])
                        slot["periods"].append(pt_copy)
                if rev_pts or lla_pts or fm_out:
                    rec: dict[str, Any] = {name_field: best_nm}
                    if sec in {"business_segments", "geographic_markets"}:
                        rec["name"] = best_nm
                    if rev_pts:
                        rec["revenue"] = {"unit": rev_u, "currency": rev_c, "periods": rev_pts}
                    if lla_pts:
                        rec["long_lived_assets"] = {"unit": lla_u, "currency": lla_c, "periods": lla_pts}
                    if fm_out:
                        rec["financial_metrics"] = fm_out
                    out_items.append(rec)
                    acc_sigs.update(cl["pts_sig"])
                    acc_eks.update(cl["ek_set"])
            base[sec] = out_items
            accepted_sigs_by_sec[sec] = acc_sigs
            accepted_eks_by_sec[sec] = acc_eks

        # 2b. Cross-section (business_segments <-> products_services) vote pooling for exact entity+value matches
        acc_bs_ps_eks = accepted_eks_by_sec.get("business_segments", set()) | accepted_eks_by_sec.get("products_services", set())
        acc_bs_ps_sigs = accepted_sigs_by_sec.get("business_segments", set()) | accepted_sigs_by_sec.get("products_services", set())
        cross_bs_ps_clusters: list[dict[str, Any]] = []
        for t_i, c in enumerate(c_list):
            for sec_c, nf_c in (("business_segments", "segment_name"), ("products_services", "name")):
                for item in (c.get(sec_c) or ()):
                    if not isinstance(item, Mapping):
                        continue
                    raw_nm = str(
                        item.get(nf_c)
                        or item.get("name")
                        or item.get("product_name")
                        or item.get("segment_name")
                        or ""
                    ).strip()
                    ek = _norm_consensus_entity_key(raw_nm)
                    if not ek or ek in acc_bs_ps_eks:
                        continue
                    blocks: list[tuple[str, Mapping[str, Any]]] = []
                    if isinstance(item.get("revenue"), Mapping):
                        blocks.append(("revenue", item["revenue"]))
                    if isinstance(item.get("long_lived_assets"), Mapping):
                        blocks.append(("long_lived_assets", item["long_lived_assets"]))
                    fm = item.get("financial_metrics")
                    if isinstance(fm, Mapping):
                        for mk, mv in fm.items():
                            if isinstance(mv, Mapping):
                                blocks.append((str(mk), mv))
                    item_pts: list[tuple[str, str, str, str, str, str, dict[str, Any]]] = []
                    seen_ik: set[tuple[str, str, str, str]] = set()
                    for mk, b_obj in blocks:
                        u_b = str(b_obj.get("unit") or "")
                        c_b = str(b_obj.get("currency") or "")
                        for pt in (b_obj.get("periods") or ()):
                            if not isinstance(pt, Mapping):
                                continue
                            pe = str(pt.get("period_end") or "")[:10]
                            ptype = str(pt.get("period_type") or "").upper()
                            ns = _compiled_num_sig(pt.get("value"), pt.get("unit") or u_b)
                            if ns is None:
                                continue
                            pk_t = (mk, pe, ptype, ns)
                            if pk_t in seen_ik:
                                continue
                            seen_ik.add(pk_t)
                            item_pts.append((mk, u_b, c_b, pe, ptype, ns, copy.deepcopy(dict(pt))))
                    pts_sig = {(mk, pe, ptype, ns) for (mk, _, _, pe, ptype, ns, _) in item_pts if ns != "0"}
                    if not pts_sig or (pts_sig & acc_bs_ps_sigs):
                        continue
                    m_cl = next(
                        (
                            cl
                            for cl in cross_bs_ps_clusters
                            if t_i not in cl["per_t"] and cl["ek"] == ek and bool(pts_sig & cl["pts_sig"])
                        ),
                        None,
                    )
                    if m_cl is None:
                        cross_bs_ps_clusters.append({
                            "ek": ek,
                            "names": [raw_nm],
                            "secs": [sec_c],
                            "pts_sig": set(pts_sig),
                            "per_t": {t_i: (sec_c, copy.deepcopy(dict(item)), item_pts)},
                        })
                    else:
                        m_cl["names"].append(raw_nm)
                        m_cl["secs"].append(sec_c)
                        m_cl["pts_sig"].update(pts_sig)
                        m_cl["per_t"][t_i] = (sec_c, copy.deepcopy(dict(item)), item_pts)

        for cl in cross_bs_ps_clusters:
            if len(cl["per_t"]) < maj:
                continue
            win_sec = "business_segments" if "business_segments" in cl["secs"] else "products_services"
            win_nf = "segment_name" if win_sec == "business_segments" else "name"
            nms = cl["names"]
            best_nm = max(set(nms), key=lambda x: (nms.count(x), -len(x)))
            c_votes: dict[tuple[str, str, str, str], list[tuple[int, str, str, dict[str, Any]]]] = {}
            c_order: list[tuple[str, str, str, str]] = []
            for t_i, (_, _, item_pts) in cl["per_t"].items():
                seen_t_cl: set[tuple[str, str, str, str]] = set()
                for mk, u_b, c_b, pe, ptype, ns, pt_obj in item_pts:
                    vk = (mk, pe, ptype, ns)
                    if vk in seen_t_cl:
                        continue
                    seen_t_cl.add(vk)
                    if vk not in c_votes:
                        c_votes[vk] = []
                        c_order.append(vk)
                    c_votes[vk].append((t_i, u_b, c_b, pt_obj))
            confirmed_mks = {vk[0] for vk, votes in c_votes.items() if len(votes) >= maj}
            slot_vks: dict[tuple[str, str, str], list[tuple[str, str, str, str]]] = {}
            slot_order: list[tuple[str, str, str]] = []
            for vk in c_order:
                sk = (vk[0], vk[1], vk[2])
                if sk not in slot_vks:
                    slot_vks[sk] = []
                    slot_order.append(sk)
                slot_vks[sk].append(vk)
            rev_pts: list[dict[str, Any]] = []
            rev_u = rev_c = ""
            lla_pts: list[dict[str, Any]] = []
            lla_u = lla_c = ""
            fm_out: dict[str, dict[str, Any]] = {}
            for sk in slot_order:
                mk, pe, ptype = sk
                vks_here = slot_vks[sk]
                maj_vks = [vk for vk in vks_here if len(c_votes[vk]) >= maj]
                chosen_vks = maj_vks if maj_vks else (
                    vks_here
                    if (mk in confirmed_mks and (pe, ptype) in established_fp_periods and len(vks_here) == 1)
                    else []
                )
                for vk in chosen_vks:
                    votes = c_votes[vk]
                    chosen = next((v for v in votes if v[0] == med_idx), votes[0])
                    _, u_b, c_b, pt_obj = chosen
                    pt_copy = copy.deepcopy(pt_obj)
                    if mk == "revenue":
                        if rev_u and u_b and rev_u != u_b:
                            pt_copy["value"] = _rescale_compiled_value_for_unit(pt_copy.get("value"), u_b, rev_u)
                        elif u_b and not rev_u:
                            rev_u = u_b
                        if c_b and not rev_c:
                            rev_c = c_b
                        rev_pts.append(pt_copy)
                    elif mk == "long_lived_assets":
                        if lla_u and u_b and lla_u != u_b:
                            pt_copy["value"] = _rescale_compiled_value_for_unit(pt_copy.get("value"), u_b, lla_u)
                        elif u_b and not lla_u:
                            lla_u = u_b
                        if c_b and not lla_c:
                            lla_c = c_b
                        lla_pts.append(pt_copy)
                    else:
                        slot = fm_out.setdefault(mk, {"unit": u_b, "currency": c_b, "periods": []})
                        if slot["unit"] and u_b and slot["unit"] != u_b:
                            pt_copy["value"] = _rescale_compiled_value_for_unit(pt_copy.get("value"), u_b, slot["unit"])
                        slot["periods"].append(pt_copy)
            if rev_pts or lla_pts or fm_out:
                rec: dict[str, Any] = {win_nf: best_nm}
                if win_sec == "business_segments":
                    rec["name"] = best_nm
                if rev_pts:
                    rec["revenue"] = {"unit": rev_u, "currency": rev_c, "periods": rev_pts}
                if lla_pts:
                    rec["long_lived_assets"] = {"unit": lla_u, "currency": lla_c, "periods": lla_pts}
                if fm_out:
                    rec["financial_metrics"] = fm_out
                base[win_sec] = list(base.get(win_sec) or ()) + [rec]
                accepted_eks_by_sec.setdefault(win_sec, set()).add(cl["ek"])
                accepted_sigs_by_sec.setdefault(win_sec, set()).update(cl["pts_sig"])

        # 3. operations_data (nested [{"category": cat, "items": [{"name": ..., "periods": [...]}]}])
        ops_votes: dict[tuple[str, str, str, str, str], list[tuple[int, str, str, dict[str, Any]]]] = {}
        ops_order: list[tuple[str, str, str, str, str]] = []
        for t_i, c in enumerate(c_list):
            seen_ops_t: set[tuple[str, str, str, str, str]] = set()
            for grp in (c.get("operations_data") or ()):
                if not isinstance(grp, Mapping):
                    continue
                if isinstance(grp.get("items"), list):
                    cat_s = str(grp.get("category") or "general")
                    ck = _norm_consensus_entity_key(cat_s) or "general"
                    for it in grp["items"]:
                        if not isinstance(it, Mapping):
                            continue
                        nm_s = str(it.get("name") or "")
                        nk = _norm_consensus_entity_key(nm_s)
                        if not nk:
                            continue
                        for pt in (it.get("periods") or ()):
                            if not isinstance(pt, Mapping):
                                continue
                            pe = str(pt.get("period_end") or "")[:10]
                            ptype = str(pt.get("period_type") or "").upper()
                            vs = _ops_num_sig_no_regex(pt.get("value"), pt.get("unit") or it.get("unit") or "") or _norm_consensus_entity_key(pt.get("value"))
                            if not vs:
                                continue
                            vk = (ck, nk, pe, ptype, vs)
                            if vk in seen_ops_t:
                                continue
                            seen_ops_t.add(vk)
                            if vk not in ops_votes:
                                ops_votes[vk] = []
                                ops_order.append(vk)
                            ops_votes[vk].append((t_i, cat_s, nm_s, copy.deepcopy(dict(pt))))
                elif isinstance(grp.get("periods"), list):
                    cat_s = str(grp.get("category") or "general")
                    nm_s = str(grp.get("metric_name") or grp.get("name") or "")
                    ck = _norm_consensus_entity_key(cat_s) or "general"
                    nk = _norm_consensus_entity_key(nm_s)
                    if not nk:
                        continue
                    for pt in grp["periods"]:
                        if not isinstance(pt, Mapping):
                            continue
                        pe = str(pt.get("period_end") or "")[:10]
                        ptype = str(pt.get("period_type") or "").upper()
                        vs = _ops_num_sig_no_regex(pt.get("value"), pt.get("unit") or "") or _norm_consensus_entity_key(pt.get("value"))
                        if not vs:
                            continue
                        vk = (ck, nk, pe, ptype, vs)
                        if vk in seen_ops_t:
                            continue
                        seen_ops_t.add(vk)
                        if vk not in ops_votes:
                            ops_votes[vk] = []
                            ops_order.append(vk)
                        ops_votes[vk].append((t_i, cat_s, nm_s, copy.deepcopy(dict(pt))))
        if any(c.get("operations_data") for c in c_list):
            ops_by_cat_item: dict[str, dict[str, dict[str, Any]]] = {}
            cat_disp: dict[str, str] = {}
            est_ops_pes: set[str] = {pe for (pe, _) in established_fp_periods if pe}
            for vk in ops_order:
                if len(ops_votes[vk]) < maj:
                    continue
                ck, nk, pe_k, _, _ = vk
                if pe_k:
                    est_ops_pes.add(pe_k)
                votes = ops_votes[vk]
                chosen = next((v for v in votes if v[0] == med_idx), votes[0])
                _, cat_s, nm_s, pt_obj = chosen
                cat_disp.setdefault(ck, cat_s)
                item_slot = ops_by_cat_item.setdefault(ck, {}).setdefault(nk, {"name": nm_s, "periods": []})
                item_slot["periods"].append(pt_obj)
            # Comparative-period completion on >=maj-confirmed operations_data items
            for ck, items_map in ops_by_cat_item.items():
                for nk, item_slot in items_map.items():
                    have_pes = {str(p.get("period_end") or "")[:10] for p in item_slot["periods"]}
                    comp_by_pe: dict[str, list[tuple[str, str, dict[str, Any]]]] = {}
                    for vk in ops_order:
                        v_ck, v_nk, v_pe, v_pt, v_vs = vk
                        if v_ck == ck and v_nk == nk and v_pe in est_ops_pes and v_pe not in have_pes:
                            votes = ops_votes[vk]
                            chosen = next((v for v in votes if v[0] == med_idx), votes[0])
                            comp_by_pe.setdefault(v_pe, []).append((v_pt, v_vs, chosen[3]))
                    for v_pe, cands in comp_by_pe.items():
                        distinct_sigs = {(pt_s, vs_s) for pt_s, vs_s, _ in cands}
                        if len(distinct_sigs) == 1:
                            item_slot["periods"].append(cands[0][2])
            base["operations_data"] = [
                {"category": cat_disp[ck], "items": list(items_map.values())}
                for ck, items_map in ops_by_cat_item.items()
                if items_map
            ]

        # 4. supply_chain (customers & suppliers inside oversea)
        sc_out: dict[str, list[dict[str, Any]]] = {"customers": [], "suppliers": []}
        for sc_key in ("customers", "suppliers"):
            sc_clusters: list[dict[str, Any]] = []
            for t_i, c in enumerate(c_list):
                sc_blk = c.get("supply_chain")
                if not isinstance(sc_blk, Mapping):
                    continue
                for r in (sc_blk.get(sc_key) or ()):
                    if not isinstance(r, Mapping):
                        continue
                    ek = _norm_consensus_entity_key(r.get("name") or r.get("customer_name") or r.get("supplier_name") or "")
                    pe = str(r.get("period_end") or "")[:10]
                    if not ek:
                        continue
                    rk = f"{ek}|{pe}"
                    m_cl = next((cl for cl in sc_clusters if t_i not in cl["per_t"] and cl["rk"] == rk), None)
                    if m_cl is None:
                        sc_clusters.append({"rk": rk, "per_t": {t_i: copy.deepcopy(dict(r))}})
                    else:
                        m_cl["per_t"][t_i] = copy.deepcopy(dict(r))
            for cl in sc_clusters:
                if len(cl["per_t"]) >= maj:
                    sc_out[sc_key].append(cl["per_t"].get(med_idx) or next(iter(cl["per_t"].values())))
        base["supply_chain"] = sc_out

        # 5. Safe Missing-Section Recall Recovery +  Grounded Singleton Verification
        if len(valid_trajs) >= 3:
            for miss_sec in ("business_segments", "products_services", "geographic_markets"):
                if base.get(miss_sec):
                    continue
                non_empty_idxs = [i for i, c in enumerate(c_list) if isinstance(c.get(miss_sec), list) and c.get(miss_sec)]
                if len(non_empty_idxs) == 1:
                    sole_i = non_empty_idxs[0]
                    cand_items = c_list[sole_i][miss_sec]
                    approved, u_rec, r_rec = _verify_missing_oversea_section(
                        miss_sec,
                        cand_items,
                        valid_trajs[sole_i].get("evidence_refs") or (),
                        base,
                        request,
                        client,
                        base_session_key=base_session_key,
                        traj_facts=valid_trajs[sole_i].get("committed_facts") or (),
                        allowed_tiers=allowed_tiers,
                        avoid_tiers=avoid_tiers,
                    )
                    if u_rec:
                        for uk, uv in u_rec.items():
                            adj_usage[uk] = int(adj_usage.get(uk, 0)) + int(uv or 0)
                    if r_rec is not None:
                        r_clean = dict(r_rec)
                        adj_st_nm = f"recover:{miss_sec}"
                        for pf_r in r_clean.pop("_prior_failed_routes", None) or ():
                            _append_adj_route(pf_r, section_val=miss_sec, stream_name=adj_st_nm)
                        _append_adj_route(r_clean, section_val=miss_sec, stream_name=adj_st_nm)
                    if approved:
                        base[miss_sec] = copy.deepcopy(cand_items)
                        recovered_sections.append(miss_sec)

            # : Recover singleton items from uninspected sources (all 3 sections) OR grounded omissions in geographic_markets
            for supp_sec in ("business_segments", "products_services", "geographic_markets"):
                if not base.get(supp_sec):
                    continue
                acc_sigs = accepted_sigs_by_sec.get(supp_sec, set())
                acc_eks = accepted_eks_by_sec.get(supp_sec, set())
                cand_by_traj: dict[int, list[dict[str, Any]]] = {}
                for cl in sec_clusters_by_sec.get(supp_sec, ()):
                    if len(cl["per_t"]) != 1:
                        continue
                    if (cl["ek_set"] & acc_eks) or (cl["pts_sig"] & acc_sigs):
                        continue
                    sole_i = next(iter(cl["per_t"]))
                    r_src_map = ref_src_by_traj[sole_i]
                    item_sids: set[str] = set()
                    for f in (valid_trajs[sole_i].get("committed_facts") or ()):
                        if not isinstance(f, Mapping):
                            continue
                        if _normalize_section_name("oversea", f.get("section") or f.get("record_type") or "") != supp_sec:
                            continue
                        f_ek = _norm_consensus_entity_key(
                            f.get("entity") or f.get("entity_name") or f.get("segment_name") or f.get("name") or ""
                        )
                        if f_ek in cl["ek_set"]:
                            rid = str(f.get("ref_id") or f.get("evidence_ref_id") or "").strip()
                            sid = r_src_map.get(rid, "")
                            if sid:
                                item_sids.add(sid)
                    if not item_sids:
                        continue
                    is_uninspected = all(sum(1 for sset in opened_sources_per_traj if sid in sset) == 1 for sid in item_sids)
                    if is_uninspected or supp_sec == "geographic_markets":
                        raw_item_copy = cl["per_t"][sole_i][0]
                        cand_by_traj.setdefault(sole_i, []).append(raw_item_copy)
                for sole_i, supp_cands in cand_by_traj.items():
                    if not supp_cands:
                        continue
                    approved, u_rec, r_rec = _verify_missing_oversea_section(
                        supp_sec,
                        supp_cands,
                        valid_trajs[sole_i].get("evidence_refs") or (),
                        base,
                        request,
                        client,
                        base_session_key=f"{base_session_key}:t{sole_i}",
                        traj_facts=valid_trajs[sole_i].get("committed_facts") or (),
                        is_supplemental_uninspected_source=True,
                        allowed_tiers=allowed_tiers,
                        avoid_tiers=avoid_tiers,
                    )
                    if u_rec:
                        for uk, uv in u_rec.items():
                            adj_usage[uk] = int(adj_usage.get(uk, 0)) + int(uv or 0)
                    if r_rec is not None:
                        r_clean = dict(r_rec)
                        adj_st_supp = f"supp:{supp_sec}:t{sole_i}"
                        for pf_r in r_clean.pop("_prior_failed_routes", None) or ():
                            _append_adj_route(pf_r, section_val=supp_sec, stream_name=adj_st_supp)
                        _append_adj_route(r_clean, section_val=supp_sec, stream_name=adj_st_supp)
                    if approved:
                        base[supp_sec] = list(base.get(supp_sec) or ()) + copy.deepcopy(supp_cands)
                        recovered_sections.append(f"{supp_sec}:uninspected_t{sole_i}")

        _dedup_competing_oversea_segment_partitions(base)
        from finance_report_harness.source_extractor.contract import apply_contract_to_compiler_data

        merged_cd = apply_contract_to_compiler_data(
            "oversea",
            base,
            market=request.market,
            form_type=request.form_type,
            report_period_end=request.report_period_end,
            issuer_name=request.issuer_name,
        )

    elif graph == "capacity":
        base = copy.deepcopy(
            min(
                c_list,
                key=lambda c_d: (
                    0
                    if (
                        isinstance(c_d.get("capacity_data"), Mapping)
                        and any(isinstance(rl, list) and rl for rl in c_d["capacity_data"].values())
                    )
                    else 1,
                    _canonical_json_sha256(c_d),
                ),
            )
        )
        val_fields = (
            "capacity_value",
            "capacity_value_design",
            "capacity_value_actual",
            "capacity_under_construction",
            "production_volume",
            "sales_volume",
            "inventory_volume",
            "capacity_utilization_rate",
            "shareholding_percentage",
            "investment_amount",
            "investment_amount_planned",
            "investment_amount_reported",
            "investment_amount_accumulated",
            "transfer_to_fixed_assets",
            "project_progress",
            "funding_source",
        )
        cap_monetary_fields = {
            "investment_amount",
            "investment_amount_planned",
            "investment_amount_reported",
            "investment_amount_accumulated",
            "transfer_to_fixed_assets",
        }
        cap_carrier_word_map = {
            "electricity": "electricity",
            "electric": "electricity",
            "gas": "gas",
            "steam": "steam",
            "water": "water",
            "solar": "solar",
            "wind": "wind",
            "coal": "coal",
            "nuclear": "nuclear",
            "hydro": "hydro",
        }
        cap_generic_plant_prod_suffixes: tuple[tuple[str, ...], ...] = (
            ("sales", "volume"),
            ("production", "volume"),
            ("sales",),
            ("delivered",),
            ("volume",),
        )
        cap_generic_plant_prod_cjk_stems: frozenset[str] = frozenset({
            "合计", "总计", "小计", "其他", "净额", "总额",
            "销量", "产量", "产能", "销售", "生产",
        })
        cap_generic_plant_prod_en_words: frozenset[str] = frozenset({
            "total", "overall", "all", "subtotal", "sub", "net", "gross",
            "other", "others", "sales", "production", "output", "volume",
            "delivered", "delivery", "capacity", "utilization",
        })
        cap_generic_project_stems: frozenset[str] = frozenset({
            "新建", "扩建", "改建", "迁建", "技改", "技术改造", "研发", "其他",
            "在建", "在建工程", "建设", "工程", "募投", "合计", "总计", "小计",
            "plant", "solar", "wind", "coal", "hydro", "nuclear", "gas", "steam",
            "water", "power", "energy", "other", "others", "new", "general",
            "total", "subtotal", "construction", "expansion", "fundraising",
            "renovation", "upgrade",
        })
        cap_project_type_cjk_endings: tuple[str, ...] = (
            "工程", "在建", "建设", "技改", "技术改造", "募投",
        )
        cap_project_type_en_endings: tuple[str, ...] = (
            " construction", " expansion", " fundraising", " renovation", " upgrade",
        )

        def _cap_ascii_words_no_regex(s_val: str) -> list[str]:
            buf: list[str] = []
            for ch in s_val.casefold():
                if ("a" <= ch <= "z") or ("0" <= ch <= "9"):
                    buf.append(ch)
                else:
                    buf.append(" ")
            return "".join(buf).split()

        def _cap_paren_qualifiers(raw_s: str) -> tuple[str, ...]:
            from finance_report_harness.source_extractor.adapter import _ADAPTER_TRAD_TO_SIMP

            s_norm = _canonicalize_capacity_comparison_ops(
                unicodedata.normalize("NFKC", str(raw_s or "")).translate(_ADAPTER_TRAD_TO_SIMP).casefold().strip()
            )
            if "(" not in s_norm or ")" not in s_norm:
                return ()
            quals: list[str] = []
            depth = 0
            cur_chars: list[str] = []
            for ch in s_norm:
                if ch == "(":
                    if depth > 0:
                        cur_chars.append(ch)
                    depth += 1
                elif ch == ")" and depth > 0:
                    depth -= 1
                    if depth == 0:
                        q_clean = _compact_capacity_key_preserve_digit_seps("".join(cur_chars))
                        if q_clean:
                            quals.append(q_clean)
                        cur_chars = []
                    else:
                        cur_chars.append(ch)
                elif depth > 0:
                    cur_chars.append(ch)
            return tuple(quals)

        def _cap_normalize_plant_product_stem(raw_prod: str) -> tuple[str, frozenset[str], bool]:
            raw_clean = " ".join(str(raw_prod or "").split())
            if not raw_clean:
                return "", frozenset(), False
            words_p = _cap_ascii_words_no_regex(raw_clean)
            carriers = frozenset(cap_carrier_word_map[w] for w in words_p if w in cap_carrier_word_map)
            low_clean = raw_clean.casefold()
            stripped = False
            stem_str = raw_clean
            for sfx_words in cap_generic_plant_prod_suffixes:
                sfx_phrase = " ".join(sfx_words)
                if low_clean.endswith(" " + sfx_phrase):
                    cand_stem = raw_clean[: len(raw_clean) - len(sfx_phrase) - 1].strip()
                    cand_key = _norm_capacity_consensus_key(cand_stem)
                    cand_words = _cap_ascii_words_no_regex(cand_stem)
                    cand_has_carrier = any(w in cap_carrier_word_map for w in cand_words)
                    is_generic_en = (
                        bool(cand_words)
                        and not cand_has_carrier
                        and set(cand_words) <= cap_generic_plant_prod_en_words
                    )
                    if (
                        cand_key
                        and cand_key not in cap_generic_plant_prod_cjk_stems
                        and not is_generic_en
                    ):
                        stem_str = cand_stem
                        stripped = True
                    break
            return _norm_capacity_consensus_key(stem_str), carriers, stripped

        def _cap_consensus_plant_product_compatible(prod_a: str, prod_b: str) -> tuple[bool, bool]:
            if _cap_paren_qualifiers(prod_a) != _cap_paren_qualifiers(prod_b):
                return False, False
            stem_a, carriers_a, _ = _cap_normalize_plant_product_stem(prod_a)
            stem_b, carriers_b, _ = _cap_normalize_plant_product_stem(prod_b)
            if not stem_a or not stem_b:
                return False, False
            if carriers_a and carriers_b and carriers_a.isdisjoint(carriers_b):
                return False, False
            if stem_a == stem_b:
                return True, True
            return False, False

        def _cap_normalize_project_stem(raw_proj: str) -> str:
            from finance_report_harness.source_extractor.adapter import _ADAPTER_TRAD_TO_SIMP

            s_norm = " ".join(
                unicodedata.normalize("NFKC", str(raw_proj or ""))
                .translate(_ADAPTER_TRAD_TO_SIMP)
                .casefold()
                .split()
            )
            k = _norm_capacity_consensus_key(raw_proj)
            if not k or s_norm.endswith(")"):
                return k
            raw_cand = ""
            if s_norm.endswith("项目") and len(s_norm) > 2:
                cand_cjk = s_norm[:-2].strip()
                if not cand_cjk.endswith(cap_project_type_cjk_endings):
                    raw_cand = cand_cjk
            elif s_norm.endswith(" project") and len(s_norm) > len(" project"):
                cand_en = s_norm[: -len(" project")].strip()
                if not cand_en.endswith(cap_project_type_en_endings):
                    raw_cand = cand_en
            if not raw_cand:
                return k
            cand = _norm_capacity_consensus_key(raw_cand)
            if not cand or cand in cap_generic_project_stems:
                return k
            cjk_cnt = sum(1 for ch in cand if "\u3400" <= ch <= "\u9fff")
            ascii_cnt = sum(1 for ch in cand if ch.isascii() and ch.isalnum())
            if not (cjk_cnt >= 2 or ascii_cnt >= 5):
                return k
            cand_words = _cap_ascii_words_no_regex(raw_cand)
            if cand_words and cjk_cnt == 0 and set(cand_words) <= cap_generic_project_stems:
                return k
            return cand

        def _cap_row_role_and_ek(
            r_obj: Mapping[str, Any],
        ) -> tuple[str, str, str, str, str, str, str, tuple[str, ...], tuple[str, str, str]]:
            rt_v = str(r_obj.get("record_type") or "")
            tr_v = str(r_obj.get("table_role") or "").strip().lower()
            ps_v = str(r_obj.get("period_start") or "").strip()[:10]
            pe_v = str(r_obj.get("period_end") or "").strip()[:10]
            pt_v = str(r_obj.get("period_type") or "").strip().upper()
            raw_base = str(r_obj.get("base_name") or "").strip()
            raw_prod = str(r_obj.get("product") or "").strip()
            raw_proj = str(r_obj.get("project_name") or "").strip()
            base_k = _norm_capacity_facility_key(raw_base)
            prod_k = _norm_capacity_consensus_key(raw_prod)
            proj_k = _norm_capacity_consensus_key(raw_proj)
            ek_v = "::".join(part for part in (base_k, prod_k, proj_k) if part)
            raw_parts = (raw_base, raw_prod, raw_proj)
            raw_ent_str = "::".join(p for p in raw_parts if p)
            num_toks = _extract_entity_number_tokens(raw_ent_str)
            return rt_v, tr_v, ps_v, pe_v, pt_v, ek_v, prod_k, num_toks, raw_parts

        cap_eks_per_traj: list[dict[tuple[str, str, str, str, str], set[str]]] = []
        for c in c_list:
            t_map: dict[tuple[str, str, str, str, str], set[str]] = {}
            cap_d_scan = c.get("capacity_data")
            if isinstance(cap_d_scan, Mapping):
                for rlist_scan in cap_d_scan.values():
                    if not isinstance(rlist_scan, list):
                        continue
                    for r_scan in rlist_scan:
                        if isinstance(r_scan, Mapping):
                            rt_s, tr_s, ps_s, pe_s, pt_s, ek_s, _, _, _ = _cap_row_role_and_ek(r_scan)
                            if ek_s:
                                t_map.setdefault((rt_s, tr_s, ps_s, pe_s, pt_s), set()).add(ek_s)
            cap_eks_per_traj.append(t_map)

        def _cap_distinct_in_any_traj(
            scope_k: tuple[str, str, str, str, str],
            cand_ek: str,
            existing_eks: set[str],
        ) -> bool:
            if not cand_ek or not existing_eks:
                return False
            for t_map in cap_eks_per_traj:
                present = t_map.get(scope_k)
                if present and cand_ek in present and any(e != cand_ek and e in present for e in existing_eks):
                    return True
            return False

        raw_cap_nodes: list[dict[str, Any]] = []
        for t_i, c in enumerate(c_list):
            cap_d = c.get("capacity_data")
            if not isinstance(cap_d, Mapping):
                continue
            intra_dup_counts: dict[tuple[Any, ...], int] = {}
            for pk, rlist in cap_d.items():
                if not isinstance(rlist, list):
                    continue
                for r in rlist:
                    if not isinstance(r, Mapping):
                        continue
                    rt, tr, ps, pe, pt, ek, prod_k, num_toks, raw_parts = _cap_row_role_and_ek(r)
                    scope_k = (rt, tr, ps, pe, pt)
                    amt_u = str(r.get("amount_unit") or "").strip()
                    num_vs: set[tuple[str, str]] = set()
                    for vf in val_fields:
                        if vf == "funding_source" or r.get(vf) in (None, ""):
                            continue
                        s_hint = amt_u if vf in cap_monetary_fields else ""
                        ns = _compiled_num_sig(r.get(vf), s_hint)
                        if ns and ns != "0":
                            num_vs.add((vf, ns))
                    r_copy = copy.deepcopy(dict(r))
                    pk_str = str(pk)
                    r_sha = _canonical_json_sha256(r_copy)
                    base_ck = (scope_k, num_toks, ek, raw_parts, tuple(sorted(num_vs)), amt_u, pk_str, r_sha)
                    dup_ord = intra_dup_counts.get(base_ck, 0)
                    intra_dup_counts[base_ck] = dup_ord + 1
                    raw_cap_nodes.append({
                        "t_i": t_i,
                        "pk": pk_str,
                        "r": r_copy,
                        "scope_k": scope_k,
                        "rt": rt,
                        "ek": ek,
                        "prod_k": prod_k,
                        "num_toks": num_toks,
                        "raw_parts": raw_parts,
                        "num_vs": frozenset(num_vs),
                        "amt_u": amt_u,
                        "content_key": (*base_ck, dup_ord),
                    })

        cap_nodes = sorted(raw_cap_nodes, key=lambda nd: nd["content_key"])

        def _cap_pair_compatibility_edge(
            nd_u: Mapping[str, Any],
            nd_v: Mapping[str, Any],
        ) -> Optional[tuple[int, int]]:
            if nd_u["t_i"] == nd_v["t_i"]:
                return None
            scope_u = nd_u["scope_k"]
            if scope_u != nd_v["scope_k"] or nd_u["num_toks"] != nd_v["num_toks"]:
                return None
            ek_u = nd_u["ek"]
            ek_v = nd_v["ek"]
            if ek_u and ek_v and ek_u != ek_v:
                if _cap_distinct_in_any_traj(scope_u, ek_u, {ek_v}) or _cap_distinct_in_any_traj(scope_u, ek_v, {ek_u}):
                    return None
            shared_nums = len(nd_u["num_vs"] & nd_v["num_vs"])
            if ek_u and ek_u == ek_v:
                return 0, shared_nums
            rt_u = nd_u["rt"]
            parts_u = nd_u["raw_parts"]
            parts_v = nd_v["raw_parts"]
            if rt_u == "plant_base_capacity":
                base_u = _norm_capacity_facility_key(parts_u[0])
                base_v = _norm_capacity_facility_key(parts_v[0])
                if not base_u or base_u != base_v:
                    return None
                if _norm_capacity_consensus_key(parts_u[2]) != _norm_capacity_consensus_key(parts_v[2]):
                    return None
                p_compat, p_exact_stem = _cap_consensus_plant_product_compatible(parts_u[1], parts_v[1])
                if p_compat and ((shared_nums >= 2) or (shared_nums >= 1 and p_exact_stem)):
                    return 1, shared_nums
            elif rt_u == "product_capacity":
                if not parts_u[1].strip() or not parts_v[1].strip():
                    return None
                if _norm_capacity_facility_key(parts_u[0]) != _norm_capacity_facility_key(parts_v[0]):
                    return None
                if _norm_capacity_consensus_key(parts_u[2]) != _norm_capacity_consensus_key(parts_v[2]):
                    return None
                p_compat, p_exact_stem = _cap_consensus_plant_product_compatible(parts_u[1], parts_v[1])
                if p_compat and ((shared_nums >= 2) or (shared_nums >= 1 and p_exact_stem)):
                    return 1, shared_nums
            elif rt_u in {"construction_project", "fundraising_project"}:
                stem_u = _cap_normalize_project_stem(parts_u[2])
                stem_v = _cap_normalize_project_stem(parts_v[2])
                if (
                    stem_u
                    and stem_u == stem_v
                    and _norm_capacity_facility_key(parts_u[0]) == _norm_capacity_facility_key(parts_v[0])
                    and _norm_capacity_consensus_key(parts_u[1]) == _norm_capacity_consensus_key(parts_v[1])
                    and _cap_paren_qualifiers(parts_u[2]) == _cap_paren_qualifiers(parts_v[2])
                    and shared_nums >= 1
                ):
                    return 1, shared_nums
            return None

        n_cap = len(cap_nodes)
        cap_edges: list[tuple[tuple[Any, ...], int, int]] = []
        for idx_u in range(n_cap):
            nd_u = cap_nodes[idx_u]
            ck_u = nd_u["content_key"]
            for idx_v in range(idx_u + 1, n_cap):
                nd_v = cap_nodes[idx_v]
                edge_meta = _cap_pair_compatibility_edge(nd_u, nd_v)
                if edge_meta is not None:
                    e_tier, e_shared = edge_meta
                    ck_v = nd_v["content_key"]
                    min_ck = ck_u if ck_u <= ck_v else ck_v
                    max_ck = ck_v if ck_u <= ck_v else ck_u
                    cap_edges.append(((e_tier, -e_shared, min_ck, max_ck), idx_u, idx_v))

        cap_edges.sort(key=lambda item: item[0])
        uf_parent = list(range(n_cap))
        comp_trajs: list[set[int]] = [{nd["t_i"]} for nd in cap_nodes]
        comp_eks: list[set[str]] = [{nd["ek"]} if nd["ek"] else set() for nd in cap_nodes]
        comp_members: list[list[int]] = [[idx] for idx in range(n_cap)]

        def _uf_find(x: int) -> int:
            while uf_parent[x] != x:
                uf_parent[x] = uf_parent[uf_parent[x]]
                x = uf_parent[x]
            return x

        for _ekey, idx_u, idx_v in cap_edges:
            ru = _uf_find(idx_u)
            rv = _uf_find(idx_v)
            if ru == rv:
                continue
            if not comp_trajs[ru].isdisjoint(comp_trajs[rv]):
                continue
            scope_uv = cap_nodes[ru]["scope_k"]
            if any(_cap_distinct_in_any_traj(scope_uv, ea, comp_eks[rv]) for ea in comp_eks[ru]) or any(
                _cap_distinct_in_any_traj(scope_uv, eb, comp_eks[ru]) for eb in comp_eks[rv]
            ):
                continue
            root = ru if ru < rv else rv
            other = rv if ru < rv else ru
            uf_parent[other] = root
            comp_trajs[root].update(comp_trajs[other])
            comp_eks[root].update(comp_eks[other])
            comp_members[root].extend(comp_members[other])

        surviving_clusters: list[list[dict[str, Any]]] = []
        for idx_root in range(n_cap):
            if uf_parent[idx_root] == idx_root and len(comp_members[idx_root]) >= maj:
                c_nodes = sorted((cap_nodes[m_idx] for m_idx in comp_members[idx_root]), key=lambda nd: nd["content_key"])
                surviving_clusters.append(c_nodes)
        surviving_clusters.sort(key=lambda c_nodes: c_nodes[0]["content_key"])

        out_cd: dict[str, list[dict[str, Any]]] = {}
        for c_nodes in surviving_clusters:
            eks = [nd["ek"] for nd in c_nodes]
            raw_lens = [
                len(f"{nd['r'].get('base_name') or ''}{nd['r'].get('product') or ''}{nd['r'].get('project_name') or ''}".strip())
                for nd in c_nodes
            ]
            best_pos = min(
                range(len(c_nodes)),
                key=lambda idx: (-eks.count(eks[idx]), raw_lens[idx], c_nodes[idx]["content_key"]),
            )
            best_pk = c_nodes[best_pos]["pk"]
            template_r = copy.deepcopy(c_nodes[best_pos]["r"])
            target_amt_unit = str(template_r.get("amount_unit") or "").strip()
            if not target_amt_unit:
                non_empty_aus = [nd["amt_u"] for nd in c_nodes if nd["amt_u"]]
                if non_empty_aus:
                    target_amt_unit = min(set(non_empty_aus), key=lambda au: (-non_empty_aus.count(au), au))
                    template_r["amount_unit"] = target_amt_unit
            kept_any = False
            for vf in val_fields:
                f_vals: list[tuple[str, Any, str, tuple[Any, ...]]] = []
                for nd in c_nodes:
                    r = nd["r"]
                    if r.get(vf) not in (None, ""):
                        r_au = nd["amt_u"]
                        if vf == "funding_source":
                            sig = _norm_consensus_entity_key(r.get(vf))
                        else:
                            sig = _compiled_num_sig(r.get(vf), r_au if vf in cap_monetary_fields else "")
                        if sig:
                            f_vals.append((sig, r.get(vf), r_au, nd["content_key"]))
                if not f_vals:
                    template_r.pop(vf, None)
                    continue
                sigs = [s for s, _, _, _ in f_vals]
                top_sig = min(set(sigs), key=lambda s: (-sigs.count(s), s))
                if sigs.count(top_sig) >= maj:
                    winners = [fv for fv in f_vals if fv[0] == top_sig]
                    chosen_t = min(
                        winners,
                        key=lambda fv: (
                            0 if (vf in cap_monetary_fields and target_amt_unit and fv[2] == target_amt_unit) else 1,
                            str(fv[1]),
                            fv[2],
                            fv[3],
                        ),
                    )
                    _, chosen_v, chosen_au, _ = chosen_t
                    if (
                        vf in cap_monetary_fields
                        and not _has_inline_unit_text(chosen_v)
                        and target_amt_unit
                        and chosen_au
                        and chosen_au != target_amt_unit
                    ):
                        chosen_v = _rescale_compiled_value_for_unit(chosen_v, chosen_au, target_amt_unit)
                    template_r[vf] = chosen_v
                    kept_any = True
                else:
                    template_r.pop(vf, None)
            if kept_any:
                out_cd.setdefault(best_pk, []).append(template_r)

        base["capacity_data"] = out_cd
        from finance_report_harness.source_extractor.contract import apply_contract_to_compiler_data

        merged_cd = apply_contract_to_compiler_data(
            "capacity",
            base,
            market=request.market,
            form_type=request.form_type,
            report_period_end=request.report_period_end,
            issuer_name=request.issuer_name,
        )
        pctx_m = merged_cd.get("period_context")
        cap_m = merged_cd.get("capacity_data")
        if isinstance(pctx_m, dict) and isinstance(pctx_m.get("periods"), list) and isinstance(cap_m, Mapping):
            active_pairs = {
                (str(r.get("period_start") or "")[:10], str(r.get("period_end") or "")[:10])
                for rlist in cap_m.values()
                if isinstance(rlist, list)
                for r in rlist
                if isinstance(r, Mapping)
            }
            if active_pairs:
                kept_p = [
                    p
                    for p in pctx_m["periods"]
                    if not (
                        isinstance(p, Mapping)
                        and str(p.get("period_type") or "").upper() != "POINT"
                        and p.get("period_months") is None
                        and (str(p.get("period_start") or "")[:10], str(p.get("period_end") or "")[:10]) not in active_pairs
                    )
                ]
                if kept_p:
                    pctx_m["periods"] = kept_p
                elif pctx_m.get("report_period_start") and pctx_m.get("report_period_end"):
                    pctx_m["periods"] = [{
                        "period_start": pctx_m["report_period_start"],
                        "period_end": pctx_m["report_period_end"],
                        "period_type": pctx_m.get("report_period_kind") or "YTD",
                        "period_months": pctx_m.get("report_period_months"),
                        "period_weeks": pctx_m.get("report_period_weeks"),
                        "fiscal_year_label": pctx_m.get("fiscal_year_label"),
                    }]

    else:
        # supply: schema-aware 2-of-3 compiled merge with Medoid tie-breaking for agreed text fields
        base = copy.deepcopy(c_list[med_idx])
        meta_skip = {
            "doc_id", "period", "period_start", "period_end", "period_type",
            "period_evidence", "currency", "unit", "amount_unit",
        }
        dict_sections = ("company_info", "stock_info", "supply_chain_summary")
        for dsec in dict_sections:
            dicts_t: list[tuple[int, dict[str, Any]]] = []
            for t_i, c in enumerate(c_list):
                v = c.get(dsec)
                if isinstance(v, Mapping) and v:
                    dicts_t.append((t_i, copy.deepcopy(dict(v))))
            if not dicts_t:
                continue
            if len(dicts_t) < maj:
                if dsec == "supply_chain_summary":
                    base[dsec] = {}
                continue
            merged_d = next((d for ti, d in dicts_t if ti == med_idx), dicts_t[0][1])
            merged_d = copy.deepcopy(merged_d)
            all_ks: list[str] = []
            for _, d in dicts_t:
                for k in d:
                    if k not in all_ks:
                        all_ks.append(k)
            for k in all_ks:
                if k in meta_skip or k.endswith("_currency"):
                    continue
                vals_t = [(ti, d.get(k), d.get(f"{k}_currency") or d.get("currency") or "") for ti, d in dicts_t if d.get(k) not in (None, "")]
                if len(vals_t) < maj:
                    if dsec == "supply_chain_summary" or k not in {"company_name", "stock_code"}:
                        merged_d.pop(k, None)
                    continue
                is_bool_val = any(isinstance(v, bool) for _, v, _ in vals_t)
                ns_t = [(ti, _compiled_num_sig(v, cur_h), v) for ti, v, cur_h in vals_t]
                if not is_bool_val and all(sig is not None for _, sig, _ in ns_t):
                    sigs = [sig for _, sig, _ in ns_t if sig is not None]
                    top_s = max(set(sigs), key=lambda x: sigs.count(x))
                    if sigs.count(top_s) >= maj:
                        chosen_v = next((v for ti, sig, v in ns_t if sig == top_s and ti == med_idx), None)
                        merged_d[k] = chosen_v if chosen_v is not None else next(v for _, sig, v in ns_t if sig == top_s)
                    else:
                        merged_d.pop(k, None)
                else:
                    ks_t = [(ti, _norm_consensus_entity_key(v) if not isinstance(v, bool) else str(v), v) for ti, v, _ in vals_t]
                    ks = [nk for _, nk, _ in ks_t]
                    top_k = max(set(ks), key=lambda x: ks.count(x))
                    if ks.count(top_k) >= maj:
                        chosen_v = next((v for ti, nk, v in ks_t if nk == top_k and ti == med_idx), None)
                        merged_d[k] = chosen_v if chosen_v is not None else next(v for _, nk, v in ks_t if nk == top_k)
                    else:
                        # Agreed present by >= maj trajectories; pick Medoid's phrasing to prevent text fragmentation
                        med_v = next((v for ti, v, _ in vals_t if ti == med_idx), vals_t[0][1])
                        merged_d[k] = med_v
            base[dsec] = merged_d

        list_sec_keys: dict[str, tuple[str, ...]] = {
            "major_suppliers": ("supplier_name", "period_end", "period_type"),
            "major_customers": ("customer_name", "period_end", "period_type"),
            "main_business_composition": ("product_name",),
            "product_volumes": ("product_name",),
            "shareholders": ("name",),
            "subsidiaries": ("subsidiary_name",),
            "related_companies": ("related_party_name",),
            "related_transactions": ("related_party_name", "transaction_category", "period_end"),
            "persons": ("person_name", "name"),
        }
        for sec, id_fields in list_sec_keys.items():
            if not any(isinstance(c.get(sec), list) and c.get(sec) for c in c_list):
                continue
            multi_class_sh_names: set[str] = set()
            if sec == "shareholders":
                for c in c_list:
                    rows_c = c.get(sec)
                    if not isinstance(rows_c, list):
                        continue
                    sh_types_by_ek: dict[str, set[str]] = {}
                    for r in rows_c:
                        if not isinstance(r, Mapping):
                            continue
                        ek_s = _norm_consensus_entity_key(r.get("name") or "")
                        st_s = _norm_consensus_entity_key(r.get("share_type") or "")
                        if ek_s and st_s:
                            sh_types_by_ek.setdefault(ek_s, set()).add(st_s)
                    for ek_s, st_set in sh_types_by_ek.items():
                        if len(st_set) >= 2:
                            multi_class_sh_names.add(ek_s)
            clusters_s: list[dict[str, Any]] = []
            for t_i, c in enumerate(c_list):
                rows = c.get(sec)
                if not isinstance(rows, list):
                    continue
                for r in rows:
                    if not isinstance(r, Mapping):
                        continue
                    r_dict = copy.deepcopy(dict(r))
                    if sec == "related_transactions":
                        ek = _norm_consensus_entity_key(r_dict.get("related_party_name") or r_dict.get("name") or "")
                        pe = str(r_dict.get("period_end") or "")[:10]
                        cur_h = str(r_dict.get("currency") or "")
                        amts = {
                            sig
                            for af in ("current_amount", "previous_amount", "approved_quota")
                            if (sig := _compiled_num_sig(r_dict.get(af), cur_h)) and sig != "0"
                        }
                        ck = _norm_consensus_entity_key(r_dict.get("transaction_category") or "")
                        matched = None
                        for cl in clusters_s:
                            if t_i in cl["per_t"] or cl["ek"] != ek or cl["pe"] != pe:
                                continue
                            if (amts and (amts & cl["amts"])) or (ck and ck == cl["ck"]) or (not amts and not cl["amts"]):
                                matched = cl
                                break
                        if matched is None:
                            clusters_s.append({"ek": ek, "pe": pe, "ck": ck, "amts": set(amts), "per_t": {t_i: r_dict}})
                        else:
                            matched["amts"].update(amts)
                            matched["per_t"][t_i] = r_dict
                    elif sec == "persons":
                        ek = _norm_consensus_entity_key(r_dict.get("person_name") or r_dict.get("name") or "")
                        if not ek:
                            continue
                        matched = next((cl for cl in clusters_s if t_i not in cl["per_t"] and cl["rk"] == ek), None)
                        if matched is None:
                            clusters_s.append({"rk": ek, "per_t": {t_i: r_dict}})
                        else:
                            matched["per_t"][t_i] = r_dict
                    elif sec == "shareholders":
                        ek = _norm_consensus_entity_key(r_dict.get("name") or "")
                        if not ek:
                            continue
                        st_k = _norm_consensus_entity_key(r_dict.get("share_type") or "")
                        sh_nums = {
                            sig
                            for sf in (
                                "period_end_holdings",
                                "unrestricted_shares",
                                "shareholding_percentage",
                                "share_percentage",
                                "vote_percentage",
                            )
                            if (sig := _compiled_num_sig(r_dict.get(sf))) and sig != "0"
                        }
                        matched = None
                        if ek in multi_class_sh_names:
                            for cl in clusters_s:
                                if t_i in cl["per_t"] or cl.get("ek") != ek:
                                    continue
                                cl_st = cl.get("st_k") or ""
                                if (st_k and cl_st == st_k) or (
                                    (not st_k or not cl_st) and bool(sh_nums & cl.get("sh_nums", set()))
                                ):
                                    matched = cl
                                    break
                            if matched is None:
                                rk = f"{ek}|{st_k}" if st_k else ek
                                clusters_s.append({
                                    "rk": rk,
                                    "ek": ek,
                                    "st_k": st_k,
                                    "sh_nums": set(sh_nums),
                                    "per_t": {t_i: r_dict},
                                })
                            else:
                                matched["sh_nums"].update(sh_nums)
                                if not matched.get("st_k") and st_k:
                                    matched["st_k"] = st_k
                                matched["per_t"][t_i] = r_dict
                        else:
                            matched = next((cl for cl in clusters_s if t_i not in cl["per_t"] and cl["rk"] == ek), None)
                            if matched is None:
                                clusters_s.append({
                                    "rk": ek,
                                    "ek": ek,
                                    "st_k": st_k,
                                    "sh_nums": set(sh_nums),
                                    "per_t": {t_i: r_dict},
                                })
                            else:
                                matched["sh_nums"].update(sh_nums)
                                matched["per_t"][t_i] = r_dict
                    elif sec == "subsidiaries":
                        sub_ent, sub_jur = subsidiary_identity_key(r_dict)
                        ek_sub = _norm_consensus_entity_key(sub_ent)
                        if not ek_sub:
                            continue
                        jur_sub = _norm_consensus_entity_key(sub_jur)
                        rk = f"{ek_sub}|{jur_sub}" if jur_sub else ek_sub
                        matched = next((cl for cl in clusters_s if t_i not in cl["per_t"] and cl["rk"] == rk), None)
                        if matched is None:
                            clusters_s.append({"rk": rk, "ek": ek_sub, "per_t": {t_i: r_dict}})
                        else:
                            matched["per_t"][t_i] = r_dict
                    else:
                        parts = [_norm_consensus_entity_key(r_dict.get(f)) for f in id_fields if r_dict.get(f)]
                        rk = "|".join(p for p in parts if p)
                        if not rk:
                            continue
                        matched = next((cl for cl in clusters_s if t_i not in cl["per_t"] and cl["rk"] == rk), None)
                        if matched is None:
                            clusters_s.append({"rk": rk, "per_t": {t_i: r_dict}})
                        else:
                            matched["per_t"][t_i] = r_dict

            # Positional exact-holdings control-chain alignment for singleton shareholders (cross-script / acronym alignment)
            if sec == "shareholders" and len(valid_trajs) >= 3:
                prefer_en_sh = bool(
                    str(request.market or "").strip().upper() == "HK"
                    and request.chapter_title
                    and not any("\u4e00" <= ch <= "\u9fff" for ch in str(request.chapter_title or ""))
                )
                sing_by_sig_t: dict[tuple[str, str, str], dict[int, list[dict[str, Any]]]] = {}
                for cl in clusters_s:
                    if len(cl["per_t"]) != 1:
                        continue
                    t_only, r_only = next(iter(cl["per_t"].items()))
                    h_str = str(r_only.get("period_end_holdings") or "").strip()
                    if not (h_str.isdigit() and len(h_str) >= 5):
                        continue
                    p1 = _compiled_num_sig(r_only.get("shareholding_percentage"))
                    p2 = _compiled_num_sig(r_only.get("share_percentage"))
                    pct_vals = [float(x) for x in (p1, p2) if x is not None and x != "0"]
                    p_sig = f"{min(pct_vals):.4g}" if pct_vals else ""
                    if not p_sig:
                        continue
                    nat_k = _norm_consensus_entity_key(r_only.get("shareholder_nature") or "")
                    sing_by_sig_t.setdefault((h_str, p_sig, nat_k), {}).setdefault(t_only, []).append(cl)
                for _sig_k, by_t in sing_by_sig_t.items():
                    if len(by_t) < maj:
                        continue
                    lens = [len(v) for v in by_t.values()]
                    m_cnt = max(set(lens), key=lambda x: lens.count(x))
                    if not (1 <= m_cnt <= 3):
                        continue
                    aligned_ts = sorted(ti for ti, v in by_t.items() if len(v) == m_cnt)
                    if len(aligned_ts) < maj:
                        continue
                    for pos_j in range(m_cnt):
                        pos_cls = [by_t[ti][pos_j] for ti in aligned_ts]
                        anchor_cl = pos_cls[0]
                        for extra_cl in pos_cls[1:]:
                            for ti_e, rd_e in extra_cl["per_t"].items():
                                anchor_cl["per_t"][ti_e] = rd_e
                            extra_cl["per_t"].clear()
                        # Pick longest non-acronym corporate name matching preferred script
                        cand_rows = list(anchor_cl["per_t"].values())
                        if prefer_en_sh and any(
                            str(r.get("name") or "").strip().isascii() and any(ch.isalpha() for ch in str(r.get("name") or ""))
                            for r in cand_rows
                        ):
                            pool_r = [
                                r for r in cand_rows
                                if str(r.get("name") or "").strip().isascii() and any(ch.isalpha() for ch in str(r.get("name") or ""))
                            ]
                        else:
                            pool_r = cand_rows
                        win_nm = max(pool_r, key=lambda r: len(str(r.get("name") or "").strip())).get("name")
                        if win_nm:
                            anchor_cl["_preferred_name"] = win_nm

            _sh_uncontested_cols = frozenset({"report_period_change_amount", "pledge_freeze_amount", "vote_percentage"})
            _person_uncontested_cols = frozenset({"term_start_date", "term_end_date", "status_change_time", "education_level", "birth", "sex"})
            confirmed_ek_counts: dict[str, int] = {}
            for cl in clusters_s:
                if len(cl["per_t"]) >= maj:
                    ek_c = cl.get("ek") or cl.get("rk") or ""
                    if ek_c:
                        confirmed_ek_counts[ek_c] = confirmed_ek_counts.get(ek_c, 0) + 1

            out_rows: list[dict[str, Any]] = []
            for cl in clusters_s:
                if len(cl["per_t"]) < maj:
                    continue
                t_rows = list(cl["per_t"].items())
                merged_r = copy.deepcopy(cl["per_t"].get(med_idx) or t_rows[0][1])
                if cl.get("_preferred_name"):
                    merged_r["name"] = cl["_preferred_name"]
                all_ks = []
                for _, d in t_rows:
                    for k in d:
                        if k not in all_ks:
                            all_ks.append(k)
                row_id_fields = set(id_fields)
                if sec == "subsidiaries":
                    row_id_fields.add("extra")
                if sec == "shareholders" and cl.get("ek") in multi_class_sh_names:
                    row_id_fields.add("share_type")
                    if not merged_r.get("share_type"):
                        non_empty_st = next(
                            (d.get("share_type") for _, d in t_rows if d.get("share_type") not in (None, "")),
                            None,
                        )
                        if non_empty_st:
                            merged_r["share_type"] = non_empty_st
                ek_c = cl.get("ek") or cl.get("rk") or ""
                is_unique_ent = bool(ek_c and confirmed_ek_counts.get(ek_c, 0) == 1)
                for k in all_ks:
                    if k in meta_skip or k in row_id_fields or k.endswith("_currency"):
                        continue
                    vals_t = [
                        (ti, d.get(k), d.get(f"{k}_currency") or d.get("currency") or "")
                        for ti, d in t_rows
                        if d.get(k) not in (None, "")
                    ]
                    if len(vals_t) < maj:
                        allow_uncontested = (
                            len(vals_t) == 1
                            and is_unique_ent
                            and (
                                (sec == "shareholders" and k in _sh_uncontested_cols)
                                or (sec == "persons" and k in _person_uncontested_cols)
                            )
                        )
                        if allow_uncontested:
                            merged_r[k] = vals_t[0][1]
                        else:
                            merged_r.pop(k, None)
                        continue
                    is_bool_val = any(isinstance(v, bool) for _, v, _ in vals_t)
                    ns_t = [(ti, _compiled_num_sig(v, cur_h), v) for ti, v, cur_h in vals_t]
                    if not is_bool_val and all(sig is not None for _, sig, _ in ns_t):
                        sigs = [sig for _, sig, _ in ns_t if sig is not None]
                        top_s = max(set(sigs), key=lambda x: sigs.count(x))
                        if sigs.count(top_s) >= maj:
                            chosen_v = next((v for ti, sig, v in ns_t if sig == top_s and ti == med_idx), None)
                            merged_r[k] = chosen_v if chosen_v is not None else next(v for _, sig, v in ns_t if sig == top_s)
                        else:
                            merged_r.pop(k, None)
                    else:
                        ks_t = [(ti, _norm_consensus_entity_key(v) if not isinstance(v, bool) else str(v), v) for ti, v, _ in vals_t]
                        ks = [nk for _, nk, _ in ks_t]
                        top_k = max(set(ks), key=lambda x: ks.count(x))
                        if ks.count(top_k) >= maj:
                            chosen_v = next((v for ti, nk, v in ks_t if nk == top_k and ti == med_idx), None)
                            merged_r[k] = chosen_v if chosen_v is not None else next(v for _, nk, v in ks_t if nk == top_k)
                        else:
                            med_v = next((v for ti, v, _ in vals_t if ti == med_idx), vals_t[0][1])
                            merged_r[k] = med_v
                if sec == "shareholders" and merged_r.get("share_percentage") not in (None, "") and merged_r.get("shareholding_percentage") not in (None, ""):
                    sp_s = _compiled_num_sig(merged_r.get("share_percentage"))
                    shp_s = _compiled_num_sig(merged_r.get("shareholding_percentage"))
                    if sp_s is not None and shp_s is not None and sp_s == shp_s:
                        merged_r.pop("share_percentage", None)
                out_rows.append(merged_r)
            base[sec] = out_rows

        # Grounded missing-section recovery for supply (main_business_composition / major_customers / major_suppliers)
        if len(valid_trajs) >= 3:
            for miss_s in ("main_business_composition", "major_customers", "major_suppliers"):
                if base.get(miss_s):
                    continue
                non_empty_idxs = [i for i, c in enumerate(c_list) if isinstance(c.get(miss_s), list) and c.get(miss_s)]
                if len(non_empty_idxs) == 1:
                    sole_i = non_empty_idxs[0]
                    cand_rows = c_list[sole_i][miss_s]
                    approved, u_rec, r_rec = _verify_missing_supply_section(
                        miss_s,
                        cand_rows,
                        valid_trajs[sole_i].get("evidence_refs") or (),
                        base,
                        request,
                        client,
                        base_session_key=base_session_key,
                        traj_facts=valid_trajs[sole_i].get("committed_facts") or (),
                        allowed_tiers=allowed_tiers,
                        avoid_tiers=avoid_tiers,
                    )
                    if u_rec:
                        for uk, uv in u_rec.items():
                            adj_usage[uk] = int(adj_usage.get(uk, 0)) + int(uv or 0)
                    if r_rec is not None:
                        r_clean = dict(r_rec)
                        adj_st_sup_s = f"recover_supply:{miss_s}"
                        for pf_r in r_clean.pop("_prior_failed_routes", None) or ():
                            _append_adj_route(pf_r, section_val=miss_s, stream_name=adj_st_sup_s)
                        _append_adj_route(r_clean, section_val=miss_s, stream_name=adj_st_sup_s)
                    if approved:
                        base[miss_s] = copy.deepcopy(cand_rows)
                        recovered_sections.append(f"supply:{miss_s}")

        from finance_report_harness.source_extractor.contract import apply_contract_to_compiler_data

        merged_cd = apply_contract_to_compiler_data(
            "supply",
            base,
            market=request.market,
            form_type=request.form_type,
            report_period_end=request.report_period_end,
            issuer_name=request.issuer_name,
        )

    stats = {
        "passes": len(trajectories),
        "valid_passes": len(valid_trajs),
        "complete_consensus": len(valid_trajs) == len(trajectories),
        "medoid_idx": med_idx,
        "recovered_sections": recovered_sections,
        "mode": "compiled_consensus",
    }
    return merged_cd, med_facts, med_refs, adj_usage, adj_routes, stats


def _resolve_external_subsidiary_exhibit(
    html_path: Optional[Path],
    doc_uid: str,
    form_type: str,
) -> tuple[Optional[Path], str, str]:
    """Locate a companion unpacked ``ex21_html`` / ``ex8_html`` file in the same directory."""
    if html_path is None or not html_path.is_file():
        return None, "", ""
    is_st, _ = is_standalone_subsidiary_exhibit_path(html_path, form_type=form_type)
    if is_st:
        return None, "", ""

    base_form = unicodedata.normalize("NFKC", str(form_type or "")).strip().upper().removesuffix("/A")
    if base_form not in {"10-K", "20-F"}:
        return None, "", ""
    suffix_stem = "_ex8" if base_form == "20-F" else "_ex21"
    default_hint = "8" if base_form == "20-F" else "21"
    parent_dir = html_path.parent
    for ext in (".html", ".htm", ".xhtml", ".txt"):
        sib = parent_dir / f"{html_path.stem}{suffix_stem}{ext}"
        if not sib.is_symlink() and sib.is_file() and sib.stat().st_size > 0:
            return sib, _sha256_file(sib), default_hint
    return None, "", ""


def _exhibit_scopes_require_handlers(scopes: Optional[ExhibitDomScopes]) -> bool:
    """Install condition for scoped HTML handlers & runner kwargs."""
    if scopes is None:
        return False
    return bool(
        scopes.excluded_table_ids
        or scopes.elem_ordinal_roles
        or scopes.fail_closed_tail_start_ordinal is not None
    )


def _parse_and_reconcile_subsidiary_exhibit(
    *,
    html_text_shared: str,
    source_sha256: str,
    external_ex_path: Optional[Path],
    external_ex_sha256: str,
    external_ex_hint: str,
    is_standalone_primary: bool,
    standalone_hint: str,
    request: SourceExtractionRequest,
    doc_uid: str,
    eff_industry: str,
):
    from finance_report_harness.doc_tools.reconciler import reconcile_submitted_facts

    if is_standalone_primary:
        reg = EvidenceRegistry(document_uid=doc_uid, source_sha256=source_sha256)
        res = parse_subsidiary_exhibit_html(
            html_text_shared,
            form_type=request.form_type,
            report_period_end=request.report_period_end,
            doc_id=doc_uid,
            registry=reg,
            is_standalone_exhibit=True,
            exhibit_hint=standalone_hint,
            source_sha256=source_sha256,
        )
    else:
        reg = EvidenceRegistry(document_uid=doc_uid, source_sha256=source_sha256)
        res = parse_subsidiary_exhibit_html(
            html_text_shared,
            form_type=request.form_type,
            report_period_end=request.report_period_end,
            doc_id=doc_uid,
            registry=reg,
            is_standalone_exhibit=False,
            source_sha256=source_sha256,
        )
        if res.status == "not_found" and external_ex_path is not None and external_ex_path.is_file():
            ext_txt = external_ex_path.read_text(encoding="utf-8", errors="replace")
            ext_sha = external_ex_sha256 or _sha256_file(external_ex_path)
            reg = EvidenceRegistry(document_uid=doc_uid, source_sha256=source_sha256)
            res = parse_subsidiary_exhibit_html(
                ext_txt,
                form_type=request.form_type,
                report_period_end=request.report_period_end,
                doc_id=doc_uid,
                registry=reg,
                is_standalone_exhibit=True,
                exhibit_hint=external_ex_hint,
                source_sha256=ext_sha,
            )

    if res.status != "extracted" or not res.facts:
        return res, [], []

    rec_out = reconcile_submitted_facts(
        res.facts,
        reg,
        graph="supply",
        form=str(request.form_type or ""),
        industry=eff_industry,
    )
    accepted_facts = [dict(f) for f in (rec_out.get("accepted") or ()) if isinstance(f, Mapping)]
    refs_dicts = [r.to_dict() for r in reg.list_refs()]
    return res, accepted_facts, refs_dicts


def extract_from_native_source(
    request: SourceExtractionRequest,
    *,
    llm_client: Any = None,
    cache_dir: Optional[Path | str] = None,
    force_refresh: bool = False,
    budget: Optional[SessionBudget] = None,
    allowed_tiers: Optional[Collection[str]] = None,
    avoid_tiers: Collection[str] = (),
    subsession_workers: Optional[int] = None,
    consensus_passes: int = 1,
) -> SourceExtractionOutput:
    """Run native-source extraction and synthesize compiler-ready JSON."""
    graph = str(request.graph or "").strip().lower()
    if graph not in {"supply", "capacity", "oversea"}:
        raise ValueError(f"Unsupported graph: {request.graph!r}")
    eff_consensus = max(1, int(consensus_passes or 1))
    eff_industry = infer_filing_industry(
        industry=str(getattr(request, "industry", "") or ""),
        issuer_name=str(request.issuer_name or ""),
    )
    mkt_u = str(request.market or "").strip().upper()
    base_form = unicodedata.normalize("NFKC", str(request.form_type or "")).strip().upper().removesuffix("/A")

    source_type, pdf_path, html_path = _resolve_source_type_and_paths(request)
    primary_path = html_path if source_type == "html_ixbrl" else pdf_path
    if primary_path is None:
        primary_path = pdf_path or html_path

    if primary_path is None or not primary_path.is_file():
        return _empty_output(
            request,
            status="error",
            error=f"Source file not found: {primary_path}",
        )

    doc_uid = str(request.doc_id or primary_path.stem)
    source_sha256 = _sha256_file(primary_path)
    external_ex_path: Optional[Path] = None
    external_ex_sha256 = ""
    external_ex_hint = ""
    if (
        graph == "supply"
        and source_type == "html_ixbrl"
        and (mkt_u == "US" or base_form in {"10-K", "20-F"})
        and html_path is not None
    ):
        external_ex_path, external_ex_sha256, external_ex_hint = _resolve_external_subsidiary_exhibit(
            html_path,
            doc_uid,
            str(request.form_type or ""),
        )

    eff_allowed_tiers = _resolve_allowed_tiers(llm_client, source_type, allowed_tiers)
    eff_avoid_tiers = tuple(str(t) for t in (avoid_tiers or ()))
    prompt_sha256, model_signature = compute_prompt_and_model_signature(
        request,
        llm_client=llm_client,
        allowed_tiers=eff_allowed_tiers,
        avoid_tiers=eff_avoid_tiers,
        source_type=source_type,
    )
    code_fingerprint = compute_extractor_code_fingerprint()
    cache_key = compute_cache_key(
        request,
        source_sha256,
        prompt_sha256=prompt_sha256,
        model_signature=model_signature,
        code_fingerprint=code_fingerprint,
        consensus_passes=eff_consensus,
        external_exhibit_sha256=external_ex_sha256,
    )
    cache_path: Optional[Path] = None
    if cache_dir is not None:
        cache_path = _cache_file_path(Path(cache_dir), graph, cache_key)
        if not force_refresh:
            cached = _load_cached_output(
                cache_path,
                request=request,
                expected_prompt_sha256=prompt_sha256,
                expected_model_signature=model_signature,
                expected_code_fingerprint=code_fingerprint,
                expected_consensus_passes=eff_consensus,
            )
            if cached is not None:
                return cached

    html_text_shared: Optional[str] = None
    if source_type == "html_ixbrl" and html_path is not None and html_path.is_file():
        html_text_shared = html_path.read_text(encoding="utf-8", errors="replace")

    # V4-5: Compute Exhibit DOM scopes ONCE per document across ALL THREE graphs for US / SEC HTML filings
    is_standalone_ex, standalone_ex_hint = is_standalone_subsidiary_exhibit_path(
        html_path,
        form_type=str(request.form_type or ""),
    )
    is_sec_html = source_type == "html_ixbrl" and html_text_shared is not None and (
        mkt_u in {"US", ""}
        or base_form in {"10-K", "10-Q", "20-F", "40-F", "6-K", "8-K"}
    )
    exhibit_scopes: Optional[ExhibitDomScopes] = None
    exhibit_table_roles: dict[str, str] = {}
    exhibit_ids: dict[str, set[str]] = {
        "subsidiary": set(),
        "other_excluded": set(),
        "report_carrier_unknown": set(),
    }
    if is_sec_html and html_text_shared is not None and not is_standalone_ex:
        exhibit_scopes = locate_exhibit_dom_scopes(
            html_text_shared,
            form_type=str(request.form_type or ""),
        )
        exhibit_table_roles = dict(exhibit_scopes.table_roles)
        exhibit_ids = {
            "subsidiary": set(exhibit_scopes.subsidiary_table_ids),
            "other_excluded": set(exhibit_scopes.excluded_table_ids) - set(exhibit_scopes.subsidiary_table_ids),
            "report_carrier_unknown": set(exhibit_scopes.report_carrier_unknown_table_ids),
        }

    initial_raw_table_hints = (
        [
            norm_t
            for raw_t in parse_table_hints(request.page_range, request.chapter_title)
            if (norm_t := _normalize_single_table_id(raw_t))
        ]
        if source_type == "html_ixbrl"
        else []
    )

    exhibit_mode = "main_set_scoped_skip"
    if (
        graph == "supply"
        and source_type == "html_ixbrl"
        and html_text_shared is not None
        and (mkt_u == "US" or base_form in {"10-K", "20-F"})
    ):
        is_slice_cue = is_explicit_subsidiary_exhibit_slice_cue(
            str(request.chapter_title or ""),
            str(request.page_range or ""),
            form_type=str(request.form_type or ""),
        )
        hints_all_subsidiary_ex = bool(
            initial_raw_table_hints
            and exhibit_ids["subsidiary"]
            and set(initial_raw_table_hints) <= exhibit_ids["subsidiary"]
        )
        if is_standalone_ex or is_slice_cue or hints_all_subsidiary_ex:
            exhibit_mode = "slice_only"
        elif (
            mkt_u == "US"
            and base_form in {"10-K", "20-F"}
            and str(request.chapter_title or "").strip() == ""
            and str(request.page_range or "").strip() == ""
            and not request.target_pages
            and not request.sections_hint
        ):
            exhibit_mode = "full_doc_augment"

    # Deterministic 0-LLM slice_only execution (never invokes LLM client)
    if exhibit_mode == "slice_only" and html_text_shared is not None:
        ex_res, det_facts, det_refs = _parse_and_reconcile_subsidiary_exhibit(
            html_text_shared=html_text_shared,
            source_sha256=source_sha256,
            external_ex_path=external_ex_path,
            external_ex_sha256=external_ex_sha256,
            external_ex_hint=external_ex_hint,
            is_standalone_primary=is_standalone_ex,
            standalone_hint=standalone_ex_hint,
            request=request,
            doc_uid=doc_uid,
            eff_industry=eff_industry,
        )
        if ex_res.status == "parse_error":
            return _empty_output(
                request,
                status="error",
                error=ex_res.error or "Exhibit 21/8 deterministic parse failed",
                usage_summary={
                    "llm_calls": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "deterministic_exhibit21": True,
                    "exhibit_status": "parse_error",
                },
            )
        det_cd = compile_committed_facts_to_graph_json("supply", det_facts, det_refs, request)
        det_fpm, det_pp_cd = build_per_page_outputs("supply", det_facts, det_refs, request, requested_pages=[])
        det_usage: dict[str, Any] = {
            "steps_used": 0,
            "crops_used": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "llm_calls": 0,
            "deterministic_exhibit21": True,
            "exhibit_status": ex_res.status,
            "exhibit": ex_res.exhibit,
        }
        det_trajs: list[dict[str, Any]] = []
        for p_idx in range(eff_consensus):
            if eff_consensus > 1:
                p_facts, p_refs = _remap_subsession_refs(f"c{p_idx}_", det_facts, det_refs)
            else:
                p_facts, p_refs = copy.deepcopy(det_facts), copy.deepcopy(det_refs)
            det_trajs.append({
                "pass_idx": p_idx,
                "graph": "supply",
                "status": "completed",
                "error": None,
                "all_no_disclosures": not bool(p_facts),
                "sub_statuses": ["completed"],
                "sub_coverages": ["complete" if p_facts else "no_disclosures"],
                "committed_facts": p_facts,
                "evidence_refs": p_refs,
                "compiler_data": copy.deepcopy(det_cd),
                "usage_summary": dict(det_usage),
                "route_history": [],
            })
        if eff_consensus > 1:
            det_usage["consensus"] = {
                "passes": eff_consensus,
                "valid_passes": eff_consensus,
                "complete_consensus": True,
                "medoid_idx": 0,
                "recovered_sections": [],
                "mode": "deterministic_exhibit21",
            }
        det_receipts = [_build_trajectory_receipt(t, i) for i, t in enumerate(det_trajs)]
        det_cons_compiled = [copy.deepcopy(det_cd) for _ in range(eff_consensus)] if eff_consensus > 1 else []
        det_per_pass_raw = (
            [
                {
                    "pass_idx": int(t["pass_idx"]),
                    "status": "completed",
                    "committed_facts": list(t["committed_facts"]),
                    "evidence_refs": list(t["evidence_refs"]),
                }
                for t in det_trajs
            ]
            if eff_consensus > 1
            else []
        )
        det_output = SourceExtractionOutput(
            status="completed",
            graph="supply",
            doc_id=str(request.doc_id or doc_uid),
            compiler_data=det_cd,
            committed_facts=det_trajs[0]["committed_facts"] if eff_consensus > 1 else det_facts,
            fact_page_map=det_fpm,
            per_page_compiler_data=det_pp_cd,
            extractor_version=EXTRACTOR_VERSION,
            cache_hit=False,
            usage_summary=det_usage,
            route_history=[],
            error=None,
            evidence_refs=det_trajs[0]["evidence_refs"] if eff_consensus > 1 else det_refs,
            traj_statuses=["completed"] * eff_consensus,
            traj_receipts=det_receipts,
            consensus_trajectories_compiled=det_cons_compiled,
            per_pass_raw_trajectories=det_per_pass_raw,
        )
        if cache_path is not None:
            _write_cached_output(
                cache_path,
                det_output,
                prompt_sha256=prompt_sha256,
                model_signature=model_signature,
                code_fingerprint=code_fingerprint,
                consensus_passes=eff_consensus,
                consensus_compiled=bool(eff_consensus > 1),
                consensus_trajectories_compiled=det_cons_compiled if eff_consensus > 1 else None,
            )
        return det_output

    # Exclude Exhibit tables & non-table Exhibit DOM elements across all LLM-visible main-filing paths
    exclude_exhibit_roles: frozenset[str] = (
        frozenset({"subsidiary_exhibit", "exhibit"})
        if exhibit_mode != "slice_only"
        else frozenset()
    )
    immutable_excluded_table_ids: frozenset[str] = frozenset(
        exhibit_ids["subsidiary"] | exhibit_ids["other_excluded"]
    )
    install_scoped_exhibit_handlers = _exhibit_scopes_require_handlers(exhibit_scopes)

    # V4-6 fail-closed on all-stripped table_hints: return empty skip output with 0 LLM calls
    if source_type == "html_ixbrl" and initial_raw_table_hints:
        surviving_initial_hints = [t for t in initial_raw_table_hints if t not in immutable_excluded_table_ids]
        if not surviving_initial_hints:
            skip_usage: dict[str, Any] = {
                "steps_used": 0,
                "crops_used": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "llm_calls": 0,
                "note": "all_hinted_tables_excluded_exhibit",
            }
            if eff_consensus > 1:
                skip_usage["consensus"] = {
                    "passes": eff_consensus,
                    "valid_passes": eff_consensus,
                    "complete_consensus": True,
                    "medoid_idx": 0,
                    "recovered_sections": [],
                    "mode": "all_hinted_tables_excluded_exhibit",
                }
            empty_cd = compile_committed_facts_to_graph_json(graph, [], [], request)
            skip_trajs = [
                {
                    "pass_idx": p_i,
                    "graph": graph,
                    "status": "completed",
                    "error": None,
                    "all_no_disclosures": True,
                    "sub_statuses": ["completed"],
                    "sub_coverages": ["no_disclosures"],
                    "committed_facts": [],
                    "evidence_refs": [],
                    "compiler_data": copy.deepcopy(empty_cd),
                    "usage_summary": dict(skip_usage),
                    "route_history": [],
                }
                for p_i in range(eff_consensus)
            ]
            return SourceExtractionOutput(
                status="completed",
                graph=graph,
                doc_id=str(request.doc_id or doc_uid),
                compiler_data=empty_cd,
                committed_facts=[],
                fact_page_map={},
                per_page_compiler_data={},
                extractor_version=EXTRACTOR_VERSION,
                cache_hit=False,
                usage_summary=skip_usage,
                route_history=[],
                error=None,
                evidence_refs=[],
                traj_statuses=["completed"] * eff_consensus,
                traj_receipts=[_build_trajectory_receipt(t, i) for i, t in enumerate(skip_trajs)],
                consensus_trajectories_compiled=[copy.deepcopy(empty_cd) for _ in range(eff_consensus)] if eff_consensus > 1 else [],
                per_pass_raw_trajectories=[
                    {"pass_idx": p_i, "status": "completed", "committed_facts": [], "evidence_refs": []}
                    for p_i in range(eff_consensus)
                ] if eff_consensus > 1 else [],
            )

    # Pre-parse deterministic Exhibit 21/8 facts for full_doc_augment (unscoped US 10-K/20-F supply only)
    augment_ex_facts: list[dict[str, Any]] = []
    augment_ex_refs: list[dict[str, Any]] = []
    if exhibit_mode == "full_doc_augment" and html_text_shared is not None:
        _aug_res, augment_ex_facts, augment_ex_refs = _parse_and_reconcile_subsidiary_exhibit(
            html_text_shared=html_text_shared,
            source_sha256=source_sha256,
            external_ex_path=external_ex_path,
            external_ex_sha256=external_ex_sha256,
            external_ex_hint=external_ex_hint,
            is_standalone_primary=False,
            standalone_hint="",
            request=request,
            doc_uid=doc_uid,
            eff_industry=eff_industry,
        )

    client = llm_client
    if client is None:
        from finance_report_harness.llm.openai_client import get_shared_client

        client = get_shared_client()

    base_budget = budget if budget is not None else SessionBudget(
        max_steps=DEFAULT_MAX_STEPS,
        max_crops=DEFAULT_MAX_CROPS,
        max_total_tokens=DEFAULT_MAX_TOTAL_TOKENS,
        max_wall_seconds=DEFAULT_MAX_WALL_SECONDS,
    )
    eff_allowed_tiers = _resolve_allowed_tiers(client, source_type, allowed_tiers)
    initial_require_vision = source_type == "pdf"

    # Build focused sub-session plans for disjoint PDF page clusters or >= 3 HTML table hints
    sub_plans: list[tuple[SourceExtractionRequest, Optional[list[str]]]] = []
    expanded_html_allowed: list[str] = []
    auto_discovered_hints: Optional[str] = None
    supply_glossary_hints: Optional[str] = None
    requested_pages = parse_page_range(request.page_range, request.target_pages) if source_type == "pdf" else []
    if source_type == "pdf":
        if graph == "supply" and pdf_path is not None and pdf_path.is_file():
            hk_prefer_en = bool(
                mkt_u == "HK"
                and request.chapter_title
                and not any("\u4e00" <= ch <= "\u9fff" for ch in str(request.chapter_title or ""))
            )
            supply_glossary_hints = _format_supply_glossary_hints(
                pdf_path,
                requested_pages,
                prefer_english=hk_prefer_en,
            )
        if not requested_pages and pdf_path is not None and pdf_path.is_file():
            if graph == "oversea":
                pdf_cands = _pre_discover_oversea_pdf_candidates(
                    pdf_path,
                    form=str(request.form_type or ""),
                    industry=eff_industry,
                )
            elif graph == "capacity":
                pdf_cands = _pre_discover_capacity_pdf_candidates(
                    pdf_path,
                    form=str(request.form_type or ""),
                    industry=eff_industry,
                )
            else:
                pdf_cands = _pre_discover_supply_pdf_candidates(
                    pdf_path,
                    form=str(request.form_type or ""),
                    industry=eff_industry,
                )
            auto_discovered_hints = _format_auto_discovered_hints(
                "pdf",
                pdf_cands=pdf_cands,
                market=str(request.market or ""),
                issuer_name=str(request.issuer_name or ""),
            )
        if graph == "oversea" and requested_pages and pdf_path is not None and pdf_path.is_file():
            recovered_pages = _recover_oversea_pdf_toc_pages(
                pdf_path,
                requested_pages,
                form=str(request.form_type or ""),
                industry=eff_industry,
            )
            if recovered_pages != requested_pages:
                requested_pages = recovered_pages
                request = replace(
                    request,
                    target_pages=list(requested_pages),
                    page_range=_format_page_cluster_range(requested_pages),
                )
        page_clusters = partition_pdf_page_clusters(
            requested_pages,
            max_cluster_size=1 if graph == "supply" else 4,
        )
        if len(page_clusters) > 1:
            for cluster in page_clusters:
                sub_req = replace(
                    request,
                    page_range=_format_page_cluster_range(cluster),
                    target_pages=list(cluster),
                )
                sub_plans.append((sub_req, None))
        else:
            sub_plans.append((request, None))
    else:
        table_hints = [t for t in initial_raw_table_hints if t not in immutable_excluded_table_ids]
        if not table_hints and html_text_shared is not None:
            if graph == "oversea":
                html_cands = _pre_discover_oversea_html_candidates(
                    html_text_shared,
                    form=str(request.form_type or ""),
                    industry=eff_industry,
                    exhibit_scopes=exhibit_scopes,
                )
            elif graph == "capacity":
                html_cands = _pre_discover_capacity_html_candidates(
                    html_text_shared,
                    form=str(request.form_type or ""),
                    industry=eff_industry,
                    exhibit_scopes=exhibit_scopes,
                )
            else:
                html_cands = _pre_discover_supply_html_candidates(
                    html_text_shared,
                    form=str(request.form_type or ""),
                    industry=eff_industry,
                    exhibit_scopes=exhibit_scopes,
                )
            auto_discovered_hints = _format_auto_discovered_hints(
                "html_ixbrl",
                html_cands=html_cands,
            )
        if table_hints and html_text_shared is not None:
            table_hints, expanded_html_allowed = expand_html_companion_tables(
                html_text_shared,
                table_hints,
                graph=graph,
                chapter_title=str(request.chapter_title or ""),
                form=str(request.form_type or ""),
                industry=eff_industry,
                excluded_table_ids=immutable_excluded_table_ids,
                exhibit_scopes=exhibit_scopes,
            )
            table_hints = [t for t in table_hints if t not in immutable_excluded_table_ids]
            expanded_html_allowed = [t for t in expanded_html_allowed if t not in immutable_excluded_table_ids]
        table_clusters = partition_html_table_clusters(
            table_hints,
            min_tables_to_partition=3,
            max_cluster_size=4,
            max_gap=2,
        )
        if len(table_clusters) > 1:
            for t_cluster in table_clusters:
                sub_req = replace(
                    request,
                    page_range=",".join(t_cluster),
                )
                sub_plans.append((sub_req, list(t_cluster)))
        else:
            sub_plans.append((request, table_hints if table_hints else None))

    multi_sub = len(sub_plans) > 1
    eff_subsession_workers = _resolve_subsession_workers(subsession_workers)
    base_session_prefix = f"{graph}:{request.doc_id or request.stock_code or primary_path.stem}:{cache_key[:12]}"

    def _run_single_trajectory(pass_idx: int) -> dict[str, Any]:
        traj_tag = f":c{pass_idx + 1}" if eff_consensus > 1 else ""
        t_merged_committed: list[dict[str, Any]] = []
        t_merged_refs: list[dict[str, Any]] = []
        t_sub_statuses: list[str] = []
        t_sub_coverages: list[str] = []
        t_sub_usage: list[dict[str, Any]] = []
        t_merged_route_history: list[dict[str, Any]] = []
        t_sub_errors: list[str] = []
        t_committed_segments: list[str] = []
        t_committed_segments_seen: set[str] = set()

        def _run_one_subplan(
            sub_idx: int,
            sub_req: SourceExtractionRequest,
            t_override: Optional[list[str]],
            prior_segments: Optional[list[str]] = None,
            retry_diag: Optional[str] = None,
            extra_avoid_tiers: Sequence[str] = (),
            locked_script: Optional[str] = None,
        ) -> dict[str, Any]:
            session_key = (
                f"{base_session_prefix}{traj_tag}:s{sub_idx}"
                if multi_sub
                else f"{base_session_prefix}{traj_tag}"
            )
            if retry_diag:
                session_key = f"{session_key}:retry"
            session_result = None
            last_exc: Optional[Exception] = None
            last_runner: Optional[AgentSessionRunner] = None
            last_budget: Optional[SessionBudget] = None
            prior_attempt_routes: list[dict[str, Any]] = []
            prior_attempt_usages: list[dict[str, Any]] = []
            sub_avoid_tiers = tuple(dict.fromkeys((*eff_avoid_tiers, *(str(t) for t in extra_avoid_tiers if str(t).strip()))))
            # Never avoid the sole allowed tier (preserves single-model benchmark purity)
            if eff_allowed_tiers and all(t in sub_avoid_tiers for t in eff_allowed_tiers):
                sub_avoid_tiers = eff_avoid_tiers

            final_attempt = 0
            for attempt in range(2):
                final_attempt = attempt
                sub_budget = _clone_fresh_budget(base_budget) if (multi_sub or eff_consensus > 1 or attempt > 0) else base_budget
                registry = EvidenceRegistry(document_uid=doc_uid, source_sha256=source_sha256)
                tool_handlers: dict[str, Callable[..., Any]] = {}
                scoped_table_ids: list[str] = []
                if source_type == "html_ixbrl" and html_text_shared is not None:
                    raw_scoped_ids = t_override or parse_table_hints(sub_req.page_range, sub_req.chapter_title)
                    scoped_table_ids = [
                        norm_s
                        for raw_s in raw_scoped_ids
                        if (norm_s := _normalize_single_table_id(raw_s)) and norm_s not in immutable_excluded_table_ids
                    ]
                    sub_allowed_ids: Optional[list[str]] = None
                    if scoped_table_ids:
                        cand_allowed = (
                            set(scoped_table_ids)
                            if multi_sub
                            else (set(scoped_table_ids) | set(expanded_html_allowed))
                        ) - set(immutable_excluded_table_ids)
                        sub_allowed_ids = sorted(cand_allowed) if cand_allowed else None
                        # Unlock main-body auto-discovery if every hinted/allowed table is a <=3-row layout/bullet stub,
                        # NEVER clearing immutable_excluded_table_ids!
                        from finance_report_harness.doc_tools.html_ixbrl import html_outline as _html_outline

                        _ol = _html_outline(
                            html_text_shared,
                            **_filter_accepted_kwargs(
                                _html_outline,
                                {
                                    "excluded_table_ids": immutable_excluded_table_ids or None,
                                    "exhibit_table_roles": exhibit_table_roles or None,
                                    "exhibit_scopes": exhibit_scopes,
                                    "exclude_exhibit_roles": exclude_exhibit_roles,
                                },
                            ),
                        )
                        _rc_by_tid = {
                            _normalize_single_table_id(e.get("table_id")): int(e.get("row_count") or 0)
                            for e in _ol
                            if isinstance(e, Mapping) and e.get("kind") == "table" and e.get("table_id")
                        }
                        if sub_allowed_ids and all(tid in _rc_by_tid and 1 <= _rc_by_tid[tid] <= 3 for tid in sub_allowed_ids):
                            from finance_report_harness.doc_tools.html_ixbrl import extract_html_tables_and_ixbrl as _ext_html_chk

                            _all_stubs = True
                            for _tid in sub_allowed_ids:
                                _e_tbls = (
                                    _ext_html_chk(
                                        html_text_shared,
                                        **_filter_accepted_kwargs(
                                            _ext_html_chk,
                                            {
                                                "target_id": _tid,
                                                "max_tables": 1,
                                                "graph": graph,
                                                "form": str(sub_req.form_type or ""),
                                                "industry": eff_industry,
                                                "excluded_table_ids": immutable_excluded_table_ids or None,
                                                "exhibit_table_roles": exhibit_table_roles or None,
                                                "exhibit_scopes": exhibit_scopes,
                                                "exclude_exhibit_roles": exclude_exhibit_roles,
                                            },
                                        ),
                                    ).get("tables")
                                    or []
                                )
                                if _e_tbls and not _is_html_heading_stub(_e_tbls[0]):
                                    _all_stubs = False
                                    break
                            if _all_stubs:
                                sub_allowed_ids = None
                                scoped_table_ids = []
                                t_override = []
                    tool_handlers["html_table_and_ixbrl"] = make_compact_html_table_handler(
                        html_text_shared,
                        registry,
                        allowed_table_ids=sub_allowed_ids,
                        graph=graph,
                        form=str(sub_req.form_type or ""),
                        industry=eff_industry,
                        excluded_table_ids=immutable_excluded_table_ids,
                        exhibit_table_roles=exhibit_table_roles or None,
                        exhibit_scopes=exhibit_scopes,
                        exclude_exhibit_roles=exclude_exhibit_roles,
                    )
                    if install_scoped_exhibit_handlers:
                        tool_handlers["doc_outline"] = make_scoped_html_outline_handler(
                            html_text_shared,
                            excluded_table_ids=immutable_excluded_table_ids,
                            exhibit_table_roles=exhibit_table_roles or None,
                            exhibit_scopes=exhibit_scopes,
                            exclude_exhibit_roles=exclude_exhibit_roles,
                        )
                        tool_handlers["search_source"] = make_scoped_html_search_handler(
                            html_text_shared,
                            registry,
                            graph=graph,
                            form=str(sub_req.form_type or ""),
                            industry=eff_industry,
                            excluded_table_ids=immutable_excluded_table_ids,
                            exhibit_table_roles=exhibit_table_roles or None,
                            exhibit_scopes=exhibit_scopes,
                            exclude_exhibit_roles=exclude_exhibit_roles,
                        )

                scoped_pdf_pages = (
                    parse_page_range(sub_req.page_range, sub_req.target_pages)
                    if source_type == "pdf"
                    else []
                )
                runner_opt_kwargs: dict[str, Any] = {
                    "form_type": str(sub_req.form_type or ""),
                    "market": str(sub_req.market or ""),
                    "industry": eff_industry,
                }
                if install_scoped_exhibit_handlers:
                    runner_opt_kwargs.update({
                        "exhibit_table_roles": exhibit_table_roles or None,
                        "exhibit_scopes": exhibit_scopes,
                        "exclude_exhibit_roles": exclude_exhibit_roles,
                    })
                runner = AgentSessionRunner(
                    client,
                    pdf_path=pdf_path if source_type == "pdf" else None,
                    html_path=html_path if source_type == "html_ixbrl" else None,
                    html_text=html_text_shared,
                    document_uid=doc_uid,
                    graph=graph,
                    session_key=session_key,
                    budget=sub_budget,
                    registry=registry,
                    tool_handlers=tool_handlers or None,
                    allowed_tiers=eff_allowed_tiers,
                    avoid_tiers=sub_avoid_tiers,
                    temperature=0.0,
                    system_prompt=build_system_prompt(sub_req),
                    schema_provider=build_schema_spec,
                    initial_require_vision=initial_require_vision,
                    allowed_pages=scoped_pdf_pages or None,
                    allowed_table_ids=scoped_table_ids or None,
                    require_completeness_audit=True,
                    **_filter_accepted_kwargs(AgentSessionRunner.__init__, runner_opt_kwargs),
                )
                last_runner = runner
                last_budget = sub_budget
                last_exc = None
                session_result = None

                try:
                    session_result = runner.run(
                        user_prompt=build_user_prompt(
                            sub_req,
                            table_hints_override=t_override,
                            committed_segments=prior_segments if (graph == "oversea" and prior_segments) else None,
                            auto_discovered_hints=auto_discovered_hints if not multi_sub else None,
                            glossary_hints=supply_glossary_hints if graph == "supply" else None,
                            retry_diagnostic=retry_diag,
                            locked_entity_script=locked_script,
                        )
                    )
                except Exception as exc:
                    last_exc = exc
                    if attempt == 0 and _TRANSIENT_SUBSESSION_ERR_RE.search(f"{type(exc).__name__}: {exc}"):
                        for r_entry in runner.route_history:
                            prior_attempt_routes.append(
                                {
                                    **dict(r_entry),
                                    "subsession_attempt": attempt,
                                    "retry_attempt": attempt,
                                    "transient_retry": True,
                                }
                            )
                        prior_attempt_usages.append(sub_budget.snapshot())
                        continue
                    break

                if (
                    attempt == 0
                    and str(session_result.status or "") == "error"
                    and _TRANSIENT_SUBSESSION_ERR_RE.search(str(session_result.error or ""))
                ):
                    for r_entry in session_result.route_history or ():
                        prior_attempt_routes.append(
                            {
                                **dict(r_entry),
                                "subsession_attempt": attempt,
                                "retry_attempt": attempt,
                                "transient_retry": True,
                            }
                        )
                    prior_attempt_usages.append(dict(session_result.usage_summary or sub_budget.snapshot()))
                    continue
                break

            return {
                "sub_idx": sub_idx,
                "final_attempt": final_attempt,
                "session_result": session_result,
                "last_exc": last_exc,
                "last_runner": last_runner,
                "last_budget": last_budget,
                "prior_attempt_routes": prior_attempt_routes,
                "prior_attempt_usages": prior_attempt_usages,
            }

        hk_supply_seq = bool(
            multi_sub
            and graph == "supply"
            and source_type == "pdf"
            and str(request.market or "").strip().upper() == "HK"
        )
        if multi_sub and eff_subsession_workers > 1 and graph != "oversea" and not hk_supply_seq:
            max_w = min(len(sub_plans), eff_subsession_workers)
            with ThreadPoolExecutor(max_workers=max_w) as sub_pool:
                futures = [
                    sub_pool.submit(_run_one_subplan, sub_idx, sub_req, t_override, None)
                    for sub_idx, (sub_req, t_override) in enumerate(sub_plans)
                ]
                ordered_sub_outcomes = [fut.result() for fut in futures]
        else:
            ordered_sub_outcomes = []
            t_locked_script: Optional[str] = None
            title_has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in str(request.chapter_title or ""))
            for sub_idx, (sub_req, t_override) in enumerate(sub_plans):
                outcome = _run_one_subplan(
                    sub_idx,
                    sub_req,
                    t_override,
                    list(t_committed_segments) if (graph == "oversea" and t_committed_segments) else None,
                    locked_script=t_locked_script if hk_supply_seq else None,
                )
                ordered_sub_outcomes.append(outcome)
                sr_tmp = outcome["session_result"]
                if hk_supply_seq and t_locked_script is None and sr_tmp is not None:
                    en_ents = 0
                    zh_ents = 0
                    for sf in sr_tmp.committed_facts or ():
                        if not isinstance(sf, Mapping):
                            continue
                        ent_s = str(sf.get("entity") or sf.get("entity_name") or "").strip()
                        if not ent_s or ent_s.casefold() == "total":
                            continue
                        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in ent_s)
                        has_ascii = any(ch.isascii() and ch.isalpha() for ch in ent_s)
                        if has_cjk:
                            zh_ents += 1
                        elif has_ascii:
                            en_ents += 1
                    if not title_has_cjk and en_ents >= 2 and zh_ents == 0:
                        t_locked_script = "English"
                    elif title_has_cjk and zh_ents >= 2 and en_ents == 0:
                        t_locked_script = "Chinese"
                if graph == "oversea" and sr_tmp is not None:
                    for sf in sr_tmp.committed_facts or ():
                        if not isinstance(sf, Mapping):
                            continue
                        if _normalize_section_name("oversea", sf.get("section") or sf.get("record_type") or "") != "business_segments":
                            continue
                        seg_raw = (
                            sf.get("entity")
                            or sf.get("entity_name")
                            or sf.get("segment_name")
                            or sf.get("segment")
                            or sf.get("name")
                            or ""
                        )
                        seg_clean = clean_entity_name(seg_raw, section="business_segments")
                        if not seg_clean or is_filtered_negative_entity(seg_clean, graph="oversea", section="business_segments"):
                            continue
                        seg_key = unicodedata.normalize("NFKC", seg_clean).strip().casefold()
                        if seg_key not in t_committed_segments_seen:
                            t_committed_segments_seen.add(seg_key)
                            t_committed_segments.append(seg_clean)

        stream_seq_counters: dict[tuple[str, int], int] = {}

        def _stamp_traj_route(
            raw_r: Mapping[str, Any],
            *,
            sub_idx_val: int,
            **extra_fields: Any,
        ) -> dict[str, Any]:
            item = dict(raw_r)
            is_err = str(item.get("status") or "").strip().lower() == "error" or bool(item.get("error"))
            item["status"] = "error" if is_err else str(item.get("status") or "completed")
            item["completion_marker"] = str(
                item.get("completion_marker") or ("error" if is_err else "stop")
            )
            item.setdefault("provider", None)
            item["request_sha256"] = str(item.get("request_sha256") or "")
            item["response_sha256"] = "" if is_err else str(item.get("response_sha256") or "")
            item["consensus_pass"] = pass_idx
            item["sub_session"] = sub_idx_val
            item["sub_session_idx"] = sub_idx_val
            item.update(extra_fields)
            item.setdefault("subsession_attempt", 0)
            item.setdefault("http_retry_count", 0)
            stream_k = ("ws4" if bool(item.get("ws4_retry")) else "sub", int(sub_idx_val))
            next_stream_seq = stream_seq_counters.get(stream_k, 0) + 1
            stream_seq_counters[stream_k] = next_stream_seq
            item["request_seq"] = next_stream_seq
            return item

        fb_tier, fb_model, fb_family, fb_provider = _derive_client_single_route_defaults(client, eff_allowed_tiers)
        for outcome in ordered_sub_outcomes:
            sub_idx = outcome["sub_idx"]
            sub_final_attempt = int(outcome.get("final_attempt", 0))
            session_result = outcome["session_result"]
            last_exc = outcome["last_exc"]
            last_runner = outcome["last_runner"]
            last_budget = outcome["last_budget"]
            for pu_entry in outcome.get("prior_attempt_usages") or ():
                if isinstance(pu_entry, Mapping):
                    t_sub_usage.append(dict(pu_entry))
            for p_entry in outcome.get("prior_attempt_routes") or ():
                t_merged_route_history.append(_stamp_traj_route(p_entry, sub_idx_val=sub_idx))

            if last_exc is not None or session_result is None:
                t_sub_statuses.append("error")
                t_sub_coverages.append("")
                if last_exc is not None:
                    t_sub_errors.append(f"{type(last_exc).__name__}: {last_exc}")
                err_snap = last_budget.snapshot() if last_budget is not None else {"llm_calls": 0}
                recorded_sub_err = 0
                if last_runner is not None:
                    for r_entry in last_runner.route_history:
                        t_merged_route_history.append(
                            _stamp_traj_route(r_entry, sub_idx_val=sub_idx, subsession_attempt=sub_final_attempt)
                        )
                        recorded_sub_err += 1
                if recorded_sub_err == 0:
                    err_snap["llm_calls"] = int(err_snap.get("llm_calls") or 0) + 1
                    t_merged_route_history.append(
                        _stamp_traj_route(
                            {
                                "step": 1,
                                "http_retry_count": 0,
                                "status": "error",
                                "completion_marker": "error",
                                "error_type": type(last_exc).__name__ if last_exc is not None else "MissingSubsessionResult",
                                "error": (
                                    AgentSessionRunner._sanitize_route_error(last_exc)
                                    if last_exc is not None
                                    else "missing_subsession_result"
                                ),
                                "tier": fb_tier,
                                "model": fb_model,
                                "family": fb_family,
                                "response_model": None,
                                "provider": fb_provider,
                                "request_sha256": _canonical_json_sha256(
                                    {"fallback_sub_error": doc_uid, "pass": pass_idx, "sub": sub_idx}
                                ),
                            },
                            sub_idx_val=sub_idx,
                            subsession_attempt=sub_final_attempt,
                        )
                    )
                t_sub_usage.append(err_snap)
                continue

            t_sub_statuses.append(str(session_result.status or "error"))
            t_sub_coverages.append(str((session_result.coverage or {}).get("status") or "").strip().lower())
            t_sub_usage.append(dict(session_result.usage_summary or {}))
            if session_result.error:
                t_sub_errors.append(str(session_result.error))
            for r_entry in session_result.route_history or ():
                t_merged_route_history.append(
                    _stamp_traj_route(r_entry, sub_idx_val=sub_idx, subsession_attempt=sub_final_attempt)
                )

            sub_facts = list(session_result.committed_facts or ())
            sub_refs = list(session_result.evidence_refs or ())
            if multi_sub:
                sub_facts, sub_refs = _remap_subsession_refs(f"s{sub_idx}_", sub_facts, sub_refs)
            t_merged_committed.extend(sub_facts)
            t_merged_refs.extend(sub_refs)

        has_partial_sub = any(c == "partial" for c in t_sub_coverages)
        if t_sub_statuses and all(st == "completed" for st in t_sub_statuses):
            t_status = "partial_verified" if has_partial_sub else "completed"
        elif t_merged_committed:
            t_status = "partial_verified"
        else:
            t_status = next((st for st in t_sub_statuses if st != "completed"), "error")

        t_error = "; ".join(t_sub_errors) if t_sub_errors else None
        t_usage = _aggregate_usage_summaries(t_sub_usage)
        t_all_no_disc = bool(t_sub_coverages) and all(c == "no_disclosures" for c in t_sub_coverages)

        if source_type == "html_ixbrl" and t_merged_committed:
            t_merged_committed = _backfill_missing_ixbrl_comparative_periods(
                graph,
                t_merged_committed,
                t_merged_refs,
                form=str(request.form_type or ""),
                industry=eff_industry,
            )
        if augment_ex_facts:
            t_merged_committed.extend(copy.deepcopy(augment_ex_facts))
            t_merged_refs.extend(copy.deepcopy(augment_ex_refs))
            if t_status != "completed" and not t_sub_errors:
                t_status = "completed"

        t_compiler_data = compile_committed_facts_to_graph_json(graph, t_merged_committed, t_merged_refs, request)

        # WS4-4: Compile-time completeness check & single targeted retry when a severe gap is detected.
        completeness_gaps = _check_compile_completeness(
            graph,
            t_compiler_data,
            t_merged_committed,
            t_merged_refs,
            request,
            all_no_disclosures=t_all_no_disc,
        )
        if completeness_gaps and not multi_sub and len(sub_plans) == 1:
            used_tiers = [
                str(r.get("tier") or "").strip()
                for r in t_merged_route_history
                if isinstance(r, Mapping) and str(r.get("tier") or "").strip()
            ]
            diag_text = "\n".join(f"- {g}" for g in completeness_gaps)
            retry_outcome = _run_one_subplan(
                0,
                sub_plans[0][0],
                sub_plans[0][1],
                prior_segments=None,
                retry_diag=diag_text,
                extra_avoid_tiers=used_tiers,
            )
            r_sr = retry_outcome.get("session_result")
            r_exc = retry_outcome.get("last_exc")
            ws4_final_attempt = int(retry_outcome.get("final_attempt", 0))
            for pu_entry in retry_outcome.get("prior_attempt_usages") or ():
                if isinstance(pu_entry, Mapping):
                    t_sub_usage.append(dict(pu_entry))
            for p_entry in retry_outcome.get("prior_attempt_routes") or ():
                t_merged_route_history.append(
                    _stamp_traj_route(
                        p_entry,
                        sub_idx_val=0,
                        ws4_retry=True,
                        ws4_retry_adopted=False,
                        ws4_retry_result_status=str(r_sr.status or "error") if (r_exc is None and r_sr is not None) else "error",
                    )
                )
            if r_exc is not None or r_sr is None:
                r_runner = retry_outcome.get("last_runner")
                r_budget = retry_outcome.get("last_budget")
                r_snap = r_budget.snapshot() if r_budget is not None else {"llm_calls": 0}
                recorded_failed_routes = 0
                if r_runner is not None:
                    for r_entry in r_runner.route_history or ():
                        t_merged_route_history.append(
                            _stamp_traj_route(
                                r_entry,
                                sub_idx_val=0,
                                subsession_attempt=ws4_final_attempt,
                                ws4_retry=True,
                                ws4_retry_adopted=False,
                                ws4_retry_result_status="error",
                                ws4_retry_failed=True,
                            )
                        )
                        recorded_failed_routes += 1
                if recorded_failed_routes == 0:
                    r_snap["llm_calls"] = int(r_snap.get("llm_calls") or 0) + 1
                    t_merged_route_history.append(
                        _stamp_traj_route(
                            {
                                "step": 1,
                                "http_retry_count": 0,
                                "status": "error",
                                "completion_marker": "error",
                                "error_type": type(r_exc).__name__ if r_exc is not None else "WS4MissingSessionResult",
                                "error": (
                                    AgentSessionRunner._sanitize_route_error(r_exc)
                                    if r_exc is not None
                                    else "ws4_retry_missing_session_result"
                                ),
                                "tier": fb_tier,
                                "model": fb_model,
                                "family": fb_family,
                                "response_model": None,
                                "provider": fb_provider,
                                "request_sha256": _canonical_json_sha256(
                                    {"fallback_ws4_error": doc_uid, "pass": pass_idx}
                                ),
                            },
                            sub_idx_val=0,
                            subsession_attempt=ws4_final_attempt,
                            ws4_retry=True,
                            ws4_retry_adopted=False,
                            ws4_retry_result_status="error",
                            ws4_retry_failed=True,
                        )
                    )
                t_sub_usage.append(r_snap)
                t_usage = _aggregate_usage_summaries(t_sub_usage)
            else:
                r_facts = list(r_sr.committed_facts or ())
                r_refs = list(r_sr.evidence_refs or ())
                if source_type == "html_ixbrl" and r_facts:
                    r_facts = _backfill_missing_ixbrl_comparative_periods(
                        graph,
                        r_facts,
                        r_refs,
                        form=str(request.form_type or ""),
                        industry=eff_industry,
                    )
                if augment_ex_facts:
                    r_facts.extend(copy.deepcopy(augment_ex_facts))
                    r_refs.extend(copy.deepcopy(augment_ex_refs))
                r_cdata = compile_committed_facts_to_graph_json(graph, r_facts, r_refs, request)
                r_cov = str((r_sr.coverage or {}).get("status") or "").strip().lower()
                r_no_disc = r_cov == "no_disclosures"
                r_gaps = _check_compile_completeness(
                    graph,
                    r_cdata,
                    r_facts,
                    r_refs,
                    request,
                    all_no_disclosures=r_no_disc,
                )
                raw_r_st = str(r_sr.status or "error")
                r_has_unrecovered_err = any(
                    isinstance(rt, Mapping)
                    and (str(rt.get("status") or "").strip().lower() == "error" or bool(rt.get("error")))
                    and not _is_recoverable_non_adopted_error_route(rt, allowed_tiers=eff_allowed_tiers)
                    for rt in (r_sr.route_history or ())
                )
                r_is_complete_clean = (
                    raw_r_st == "completed"
                    and not r_sr.error
                    and r_cov != "partial"
                    and not r_has_unrecovered_err
                )
                ws4_adopted = bool(
                    r_is_complete_clean
                    and (len(r_gaps) < len(completeness_gaps) or (not t_merged_committed and r_facts))
                )
                for r_entry in r_sr.route_history or ():
                    extra_ws4: dict[str, Any] = {
                        "subsession_attempt": ws4_final_attempt,
                        "ws4_retry": True,
                        "ws4_retry_adopted": ws4_adopted,
                        "ws4_retry_result_status": raw_r_st,
                    }
                    is_r_err = str(r_entry.get("status") or "").strip().lower() == "error" or bool(r_entry.get("error"))
                    if raw_r_st == "error" or (is_r_err and not bool(r_entry.get("transient_retry"))):
                        extra_ws4["ws4_retry_failed"] = True
                    t_merged_route_history.append(_stamp_traj_route(r_entry, sub_idx_val=0, **extra_ws4))
                t_sub_usage.append(dict(r_sr.usage_summary or {"llm_calls": len(r_sr.route_history or ())}))
                t_usage = _aggregate_usage_summaries(t_sub_usage)
                if ws4_adopted:
                    t_merged_committed = r_facts
                    t_merged_refs = r_refs
                    t_compiler_data = r_cdata
                    t_status = "completed"
                    t_error = None
                    t_sub_statuses = [raw_r_st]
                    t_sub_coverages = [r_cov]
                    t_all_no_disc = r_no_disc

        if eff_consensus > 1:
            t_merged_committed, t_merged_refs = _remap_subsession_refs(
                f"c{pass_idx}_", t_merged_committed, t_merged_refs
            )

        return {
            "pass_idx": pass_idx,
            "graph": graph,
            "status": t_status,
            "error": t_error,
            "all_no_disclosures": t_all_no_disc,
            "sub_statuses": t_sub_statuses,
            "sub_coverages": t_sub_coverages,
            "committed_facts": t_merged_committed,
            "evidence_refs": t_merged_refs,
            "compiler_data": t_compiler_data,
            "usage_summary": t_usage,
            "route_history": t_merged_route_history,
        }

    if eff_consensus == 1:
        traj0 = _run_single_trajectory(0)
        merged_committed = traj0["committed_facts"]
        merged_refs = traj0["evidence_refs"]
        compiler_data = traj0["compiler_data"]
        overall_status = traj0["status"]
        overall_error = traj0["error"]
        usage_summary = traj0["usage_summary"]
        merged_route_history = [
            {**dict(r_entry), "chapter_request_seq": r_seq}
            for r_seq, r_entry in enumerate(traj0["route_history"], 1)
            if isinstance(r_entry, Mapping)
        ]
        traj0["route_history"] = merged_route_history
        all_no_disclosures = bool(traj0["all_no_disclosures"])
        traj_statuses = [str(overall_status or "error")]
        traj_receipts = [_build_trajectory_receipt(traj0, 0)]
        cons_trajectories_compiled: list[dict[str, Any]] = []
        per_pass_raw_trajectories: list[dict[str, Any]] = []
    else:
        with ThreadPoolExecutor(max_workers=eff_consensus) as cons_pool:
            cons_futs = [cons_pool.submit(_run_single_trajectory, p_idx) for p_idx in range(eff_consensus)]
            trajectories = [fut.result() for fut in cons_futs]

        per_pass_raw_trajectories = [
            {
                "pass_idx": int(t.get("pass_idx", i)),
                "status": str(t.get("status") or "error"),
                "committed_facts": [dict(f) for f in (t.get("committed_facts") or ()) if isinstance(f, Mapping)],
                "evidence_refs": [dict(r) for r in (t.get("evidence_refs") or ()) if isinstance(r, Mapping)],
            }
            for i, t in enumerate(trajectories)
        ]

        compiler_data, merged_committed, merged_refs, adj_usage, adj_routes, cons_stats = _merge_compiled_consensus_trajectories(
            graph,
            request,
            trajectories,
            client,
            base_session_key=base_session_prefix,
            allowed_tiers=eff_allowed_tiers,
            avoid_tiers=eff_avoid_tiers,
        )
        traj_statuses = [str(t.get("status") or "error") for t in trajectories]
        traj_receipts = [_build_trajectory_receipt(t, i) for i, t in enumerate(trajectories)]
        cons_trajectories_compiled = [dict(t.get("compiler_data") or {}) for t in trajectories]
        distinct_passes = {int(t.get("pass_idx", -1)) for t in trajectories}
        all_tracks_valid = (
            len(trajectories) == eff_consensus
            and distinct_passes == set(range(eff_consensus))
            and all(_is_valid_consensus_trajectory(t) for t in trajectories)
        )
        if all_tracks_valid:
            overall_status = "completed"
        elif any(_is_valid_consensus_trajectory(t) for t in trajectories) or merged_committed:
            overall_status = "incomplete_consensus"
        else:
            overall_status = next((st for st in traj_statuses if st != "completed"), "error")
        traj_errs = [str(t.get("error")) for t in trajectories if t.get("error")]
        if overall_status == "completed":
            overall_error = None
        elif traj_errs:
            overall_error = "; ".join(traj_errs)
        else:
            overall_error = (
                f"incomplete_consensus: valid_passes={cons_stats.get('valid_passes', 0)}/{eff_consensus}, "
                f"traj_statuses={traj_statuses}"
            )
        all_no_disclosures = bool(trajectories) and all(bool(t.get("all_no_disclosures")) for t in trajectories)
        all_usages = [dict(t.get("usage_summary") or {}) for t in trajectories if t.get("usage_summary")]
        if adj_usage:
            all_usages.append(adj_usage)
        usage_summary = _aggregate_usage_summaries(all_usages)
        usage_summary["consensus"] = cons_stats
        raw_merged_routes: list[dict[str, Any]] = []
        for t in trajectories:
            p_i = t.get("pass_idx", 0)
            for r_entry in (t.get("route_history") or ()):
                if isinstance(r_entry, Mapping):
                    raw_merged_routes.append({**dict(r_entry), "consensus_pass": p_i})
        for adj_r in adj_routes:
            if isinstance(adj_r, Mapping):
                raw_merged_routes.append({**dict(adj_r), "consensus_pass": None, "sub_session_idx": None})
        merged_route_history = [
            {**r_item, "chapter_request_seq": r_seq}
            for r_seq, r_item in enumerate(raw_merged_routes, 1)
        ]

    fact_page_map, per_page_compiler_data = build_per_page_outputs(
        graph,
        merged_committed,
        merged_refs,
        request,
        requested_pages=requested_pages,
    )

    output = SourceExtractionOutput(
        status=overall_status,
        graph=graph,
        doc_id=str(request.doc_id or doc_uid),
        compiler_data=compiler_data,
        committed_facts=merged_committed,
        fact_page_map=fact_page_map,
        per_page_compiler_data=per_page_compiler_data,
        extractor_version=EXTRACTOR_VERSION,
        cache_hit=False,
        usage_summary=usage_summary,
        route_history=merged_route_history,
        error=overall_error,
        evidence_refs=merged_refs,
        traj_statuses=traj_statuses,
        traj_receipts=traj_receipts,
        consensus_trajectories_compiled=cons_trajectories_compiled,
        per_pass_raw_trajectories=per_pass_raw_trajectories,
    )

    has_unrecovered_route_error = any(
        isinstance(r, Mapping)
        and (str(r.get("status") or "").strip().lower() == "error" or bool(r.get("error")))
        and not (
            output.status == "completed"
            and _is_recoverable_non_adopted_error_route(r, allowed_tiers=eff_allowed_tiers)
        )
        for r in merged_route_history
    )
    has_valid_cache_payload = (
        (all_tracks_valid or bool(merged_committed) or all_no_disclosures)
        if eff_consensus > 1
        else (bool(merged_committed) or all_no_disclosures)
    )
    should_cache = (
        cache_path is not None
        and output.status == "completed"
        and output.error is None
        and not has_unrecovered_route_error
        and has_valid_cache_payload
    )
    if should_cache and cache_path is not None:
        _write_cached_output(
            cache_path,
            output,
            prompt_sha256=prompt_sha256,
            model_signature=model_signature,
            code_fingerprint=code_fingerprint,
            consensus_passes=eff_consensus,
            consensus_compiled=bool(eff_consensus > 1),
            consensus_trajectories_compiled=(
                cons_trajectories_compiled if eff_consensus > 1 else None
            ),
        )

    return output

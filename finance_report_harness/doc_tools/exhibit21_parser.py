"""Deterministic SEC Exhibit 21 / 21.1 (10-K) & Exhibit 8 / 8.1 (20-F) HTML/text parser
and DOM-direct Exhibit scope locator (extraction-contract-v2.0, SC-3 / SC-6 / S-6).

Zero sample-specific names, codes, or amounts — 100% general structural & lexical rules.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
from pathlib import Path
import re
from typing import Any, Collection, Mapping, Optional, Sequence
import unicodedata

from bs4 import BeautifulSoup, NavigableString, Tag
from lxml import html as lxml_html

from finance_report_harness.doc_tools.evidence_registry import EvidenceRegistry
from finance_report_harness.doc_tools.html_ixbrl import (
    _ParsedHtmlDoc,
    _expand_table,
    _get_parsed_html_doc,
    _is_hidden_ancestor,
    _local_name,
    _parse_soup,
    _top_level_tables,
)
from finance_report_harness.doc_tools.source_role import (
    _PARENT_NOTES_START_RE,
    classify_sec_exhibit_number,
)


class ExhibitIncorporatedByReference(ValueError):
    """Subsidiary exhibit is incorporated by reference to another filing rather than attached."""


class ExhibitAlignmentError(ValueError):
    """Raw HTML contains an Exhibit span that cannot be unambiguously aligned to DOM tables."""


@dataclass(frozen=True)
class ExhibitDomScopes:
    table_roles: dict[str, str]
    excluded_table_ids: set[str]
    subsidiary_table_ids: set[str]
    report_carrier_unknown_table_ids: set[str]
    elem_ordinal_roles: dict[int, str]
    alignment_ok: bool
    error: Optional[str]
    fail_closed_tail_start_ordinal: Optional[int]


@dataclass(frozen=True)
class Exhibit21ParseResult:
    status: str  # "extracted" | "incorporated_by_reference" | "not_found" | "parse_error"
    exhibit: str  # "21" | "21.1" | "8" | "8.1" | ""
    facts: list[dict[str, Any]]
    evidence_refs: list[dict[str, Any]]
    table_ids: list[str]
    notes: str = ""
    error: Optional[str] = None


_ZW_CLEAN_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_SPACED_EXHIBIT_RE = re.compile(r"\bE\s+XHIBIT\b", re.I)
_HTML_SPLIT_RE = re.compile(r"(?i)(?=<html\b)")
_EXHIBIT_START_RE = re.compile(
    r"^(?:document\s*)?ex(?:hibit|-)\s*(?:no\.?\s*)?\(?\s*(\d+(?:\.\d+)*)\)?(?:/A)?(?!\d|\.\d)",
    re.I,
)
_BANNER_EXHIBIT_RE = re.compile(
    r"^(?:reg\.?\s*s-k\s*item\s*601\s*|subsidiaries(?:\s+of\s+[^|]{1,80})?\s*)?"
    r"(?:document\s*)?ex(?:hibit|-)\s*(?:no\.?\s*)?\(?\s*(\d+(?:\.\d+)*)\)?(?:/A)?(?!\d|\.\d)",
    re.I,
)
_INLINE_EXHIBIT_BANNER_RE = re.compile(
    r"^(?:reg\.?\s*s-k\s*item\s*601\s*)?(?:document\s*)?(?:exhibit|ex-)\s*(?:no\.?\s*)?"
    r"\(?\s*(\d+(?:\.\d+)*)\)?(?:/A)?(?!\d|\.\d)"
    r"(?:\s*$|\s*(?:[:—–\-.,(|]|\b(?:subsidiaries|significant\s+subsidiaries|principal\s+subsidiaries|"
    r"list\s+of|certification|certifications|consent|power\s+of\s+attorney|by-?laws|articles|"
    r"indenture|material\s+contracts?|opinion|press\s+release|annual\s+report|section\s+\d+)\b))",
    re.I,
)
_EXHIBIT_INDEX_RE = re.compile(
    r"\b(?:exhibit\s+index|index\s+to\s+exhibits|exhibits?\s+and\s+financial\s+statement\s+schedules)\b",
    re.I,
)
_EXHIBIT_PROSE_OR_INDEX_LINE_RE = re.compile(
    r"\b(?:incorporated\s+by\s+reference|filed\s+herewith|furnished\s+herewith|"
    r"see\s+exhibit|refer(?:red)?\s+to\s+(?:in\s+)?exhibit|pursuant\s+to\s+exhibit|"
    r"as\s+exhibit\s+\d|included\s+as\s+exhibit|table\s+exhibits|exhibits\s+(?:our|its|their))\b",
    re.I,
)
_MAIN_SECTION_BREAK_RE = re.compile(
    r"^(?:PART\s+[IVX]+\b|ITEM\s+\d+[A-Z]?\.?\b|SIGNATURES?\s*$|REPORT\s+OF\s+INDEPENDENT\b)",
    re.I,
)
_RAW_TYPE_EX_MARKER_RE = re.compile(r"<type>\s*ex-\s*(\d+(?:\.\d+)*)(?:/a)?\b", re.I)
_RAW_BLOCK_EX_BANNER_RE = re.compile(
    r"<(?:h[1-6]|p|div|section|article|caption)\b[^>]*>\s*(?:<(?:b|strong|span|font|u)\b[^>]*>\s*)*"
    r"(?:reg\.?\s*s-k\s*item\s*601\s*)?(?:document\s*)?(?:e\s*xhibit|ex-)\s*(?:no\.?\s*)?"
    r"(\d+(?:\.\d+)*)(?:/a)?(?!\d|\.\d)"
    r"\s*(?:</(?:b|strong|span|font|u)>\s*)*(?:[:—–\-.,(|<]|\b(?:subsidiaries|list\s+of|certification|consent)\b)",
    re.I,
)
_OPEN_TABLE_TAG_RE = re.compile(r"<table\b", re.I)
_CLOSE_TABLE_TAG_RE = re.compile(r"</table\s*>", re.I)
_HEADER_PLACE_RE = re.compile(
    r"jurisdiction|domicile|incorporation\s*location|organized\s+under|"
    r"(?:state|country|place|jurisdiction)s?(?:/country|\s+or\s+(?:other\s+)?(?:jurisdiction|country))?\s*of\s*"
    r"(?:incorporation|organization|formation|domicile|ownership|registration)|"
    r"^(?:country|state(?:/country)?|location\*?)$",
    re.I,
)
_IDENTIFIER_NAME_RE = re.compile(
    r"^(?:(?:legal|entity|company|corporate|subsidiary|organization)\s+name\b|"
    r"name\b|entity\b|company\b|organization\b|subsidiar(?:y|ies)\b|"
    r"list of (?:significant |principal )?subsidiaries|as of .*name of subsidiar)",
    re.I,
)
_INTEREST_PCT_RE = re.compile(r"\s*\(([\d.]+)\s*%\s*interest\)$", re.I)
_PAREN_PCT_RE = re.compile(r"\s*\(([\d.]+)\s*%\)$")
_INLINE_ROW_RE = re.compile(
    r"^(.+?)\s+[-–—]\s+(?:incorporated|organized|formed|registered)\s+in\s+(.+)$",
    re.I,
)
_PARAGRAPH_LIST_ITEM_RE = re.compile(r"^([^()]+?)\s+\(([A-Za-z][A-Za-z .,&'/-]{1,60})\)$")
_INCORP_BY_REF_21_RE = re.compile(
    r"(?:\b(?:exhibit\s*)?21(?:\.1)?\b[^.\n]{0,180}incorporated\s+by\s+reference|"
    r"incorporated\s+by\s+reference[^.\n]{0,180}\bexhibit\s*21(?:\.1)?\b)",
    re.I,
)
_INCORP_BY_REF_8_RE = re.compile(
    r"(?:\b(?:exhibit\s*)?8(?:\.1)?\b[^.\n]{0,180}incorporated\s+by\s+reference|"
    r"incorporated\s+by\s+reference[^.\n]{0,180}\bexhibit\s*8(?:\.1)?\b)",
    re.I,
)
_SUPER_STYLE_RE = re.compile(r"(?:top:\s*-\d|vertical-align:\s*super)", re.I)
_EXPLICIT_SLICE_EX21_RE = re.compile(
    r"\b(?:us_ex21_subsidiaries|table_ex\d+_list|(?:exhibit|ex[- ])\s*21(?:\.1)?(?:/a)?)\b",
    re.I,
)
_EXPLICIT_SLICE_EX8_RE = re.compile(
    r"\b(?:us_ex21_subsidiaries|table_ex\d+_list|(?:exhibit|ex[- ])\s*8(?:\.1)?(?:/a)?)\b",
    re.I,
)
_STANDALONE_EX21_FILE_RE = re.compile(r"(?:^|[_.-])ex[-_]?21(?:\.1)?\.(?:html?|xhtml|txt)$", re.I)
_STANDALONE_EX8_FILE_RE = re.compile(r"(?:^|[_.-])ex[-_]?8(?:\.1)?\.(?:html?|xhtml|txt)$", re.I)
_PLAIN_HTML_TAG_RE = re.compile(r"<(?:html|body|table|tr|td|th|p|div|li|ul|ol)\b", re.I)
_PLAIN_COLS_SPLIT_RE = re.compile(r"\t+|\s{3,}")
_DIRECT_OWNERSHIP_HDR_RE = re.compile(
    r"(?:(?:direct|effective|beneficial|issuer|registrant|company)\s+ownership|ownership\s*(?:%|percentage|\(%\)))",
    re.I,
)


def _clean(text: Any) -> str:
    return " ".join(_ZW_CLEAN_RE.sub("", str(text or "")).split())


def _normalize_exhibit_text(text: str) -> str:
    return _SPACED_EXHIBIT_RE.sub("Exhibit", _clean(text))


def _compact(text: Any) -> str:
    return re.sub(r"\s+", "", re.sub(r"\[(\d+)\]", r"\1", str(text or ""))).casefold()


def _sha256_str(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def is_explicit_subsidiary_exhibit_slice_cue(
    chapter_title: str,
    page_range: str,
    *,
    form_type: str = "",
) -> bool:
    """Return True iff chapter_title or page_range explicitly targets a US Exhibit 21/8 slice."""
    combined = f"{chapter_title or ''} | {page_range or ''}"
    base_form = unicodedata.normalize("NFKC", str(form_type or "")).strip().upper().removesuffix("/A")
    if base_form == "20-F":
        return bool(_EXPLICIT_SLICE_EX8_RE.search(combined) or _EXPLICIT_SLICE_EX21_RE.search(combined))
    return bool(_EXPLICIT_SLICE_EX21_RE.search(combined))


def is_standalone_subsidiary_exhibit_path(
    html_path: Optional[Path],
    *,
    form_type: str = "",
) -> tuple[bool, str]:
    """Return ``(is_standalone, exhibit_hint)`` for unpacked ``*_ex21.*`` / ``*_ex8.*`` files."""
    if html_path is None:
        return False, ""
    name = html_path.name
    base_form = unicodedata.normalize("NFKC", str(form_type or "")).strip().upper().removesuffix("/A")
    if base_form == "20-F" and _STANDALONE_EX8_FILE_RE.search(name):
        return True, "8"
    if base_form in {"10-K", ""} and _STANDALONE_EX21_FILE_RE.search(name):
        return True, "21"
    return False, ""


def split_pdf_page_lines_by_parent_notes(page_text: str) -> tuple[list[str], list[str], bool]:
    """Split a PDF page's lines at the exact ``母公司财务报表项目注释`` heading line (SC-1)."""
    lines = (page_text or "").splitlines()
    for idx, raw_line in enumerate(lines):
        cleaned = raw_line.strip()
        if cleaned and len(cleaned) <= 80 and _PARENT_NOTES_START_RE.search(cleaned):
            return lines[:idx], lines[idx:], True
    return lines, [], False


def _infer_effective_sec_form(doc: _ParsedHtmlDoc, form_type: str) -> str:
    explicit = unicodedata.normalize("NFKC", str(form_type or "")).strip().upper().removesuffix("/A")
    if explicit:
        return explicit
    # Check DEI DocumentType iXBRL tag or SGML <TYPE> tag in primary doc
    for tag in doc.soup.find_all(True):
        lname = _local_name(tag.name)
        if lname in ("nonnumeric", "nonfraction"):
            nm = str(tag.attrs.get("name") or "").lower()
            if nm.endswith(":documenttype") or nm == "documenttype":
                dt = _clean(tag.get_text(" ", strip=True)).upper().removesuffix("/A")
                if dt in {"10-K", "10-Q", "20-F", "40-F"}:
                    return dt
        elif lname == "type":
            dt = _clean(tag.get_text(" ", strip=True)).upper().removesuffix("/A")
            if dt in {"10-K", "10-Q", "20-F", "40-F"}:
                return dt
    head_txt = _clean(doc.soup.get_text(" ", strip=True)[:4000]).upper()
    for cand in ("20-F", "40-F", "10-K", "10-Q"):
        if f"FORM {cand}" in head_txt:
            return cand
    return "10-K"


def _compute_subtree_ends(doc: _ParsedHtmlDoc, all_tags: list[Tag]) -> list[int]:
    n = len(all_tags)
    ends = list(range(n))
    for idx in range(n - 1, -1, -1):
        parent = all_tags[idx].parent
        if isinstance(parent, Tag):
            p_ord = doc.get_elem_ordinal(parent)
            if 0 <= p_ord < idx and ends[idx] > ends[p_ord]:
                ends[p_ord] = ends[idx]
    return ends


def _direct_own_text(tag: Tag) -> str:
    parts: list[str] = []
    for child in tag.children:
        if isinstance(child, NavigableString):
            s = _clean(str(child))
            if s:
                parts.append(s)
    return " ".join(parts)


def _table_direct_row_sigs(tbl: Tag) -> list[str]:
    sigs: list[str] = []
    for tr in tbl.find_all("tr"):
        if tr.find_parent("table") is not tbl:
            continue
        first_cell = ""
        for cell in tr.find_all(["td", "th"], recursive=False):
            c_txt = _clean(cell.get_text(" ", strip=True))
            if c_txt:
                first_cell = _compact(c_txt)[:48]
                break
        sigs.append(first_cell)
    return sigs


def _detect_fragment_exhibit_number(f_soup: BeautifulSoup, *, is_attachment_part: bool) -> str:
    for t_tag in f_soup.find_all("type", limit=3):
        t_txt = _normalize_exhibit_text(t_tag.get_text(" ", strip=True))
        m_t = re.match(r"^(?:EX|EXHIBIT)[-\s.]*(\d+(?:\.\d+)*)(?:/A)?\b", t_txt, re.I)
        if m_t:
            return m_t.group(1)
    body = f_soup.body or f_soup
    non_tbl_parts: list[str] = []
    for node in body.descendants:
        if isinstance(node, NavigableString):
            p = node.parent
            if isinstance(p, Tag) and p.name and p.name.lower() in ("script", "style"):
                continue
            if isinstance(p, Tag) and p.find_parent("table") is not None:
                continue
            s = _clean(str(node))
            if s:
                non_tbl_parts.append(s)
                if sum(len(x) for x in non_tbl_parts) >= 260:
                    break
    norm_header = _normalize_exhibit_text(" ".join(non_tbl_parts)[:220])
    m = _EXHIBIT_START_RE.match(norm_header)
    if m:
        return m.group(1)
    if is_attachment_part:
        norm_banner = _normalize_exhibit_text(body.get_text(" ", strip=True)[:300])
        m_b = _BANNER_EXHIBIT_RE.match(norm_banner)
        if m_b:
            return m_b.group(1)
    return ""


def _is_exhibit_index_table(tbl: Tag) -> bool:
    cap = tbl.find("caption")
    if cap is not None and _EXHIBIT_INDEX_RE.search(_clean(cap.get_text(" ", strip=True))):
        return True
    ex_num_rows = 0
    for r_idx, tr in enumerate(tbl.find_all("tr", limit=12)):
        if tr.find_parent("table") is not tbl:
            continue
        cells = [_clean(c.get_text(" ", strip=True)) for c in tr.find_all(["td", "th"], recursive=False)]
        cells_nonempty = [c for c in cells if c]
        if not cells_nonempty:
            continue
        joined = " | ".join(cells_nonempty)
        if r_idx <= 2 and (
            _EXHIBIT_INDEX_RE.search(joined)
            or re.search(r"\bexhibit\s*(?:no\.?|number)\b.*?\bdescription\b", joined, re.I)
        ):
            return True
        if re.fullmatch(r"\d{1,3}(?:\.\d{1,3})?(?:/A)?", cells_nonempty[0], re.I):
            ex_num_rows += 1
    return ex_num_rows >= 2


def _match_inline_banner_text(text: str) -> Optional[str]:
    norm = _normalize_exhibit_text(text)
    if not norm or len(norm) > 180:
        return None
    if _EXHIBIT_INDEX_RE.search(norm) or _EXHIBIT_PROSE_OR_INDEX_LINE_RE.search(norm):
        return None
    m = _INLINE_EXHIBIT_BANNER_RE.match(norm)
    return m.group(1) if m else None


def _compute_fail_closed_tail_ordinal(
    html_text: str,
    raw_offset: int,
    doc: _ParsedHtmlDoc,
    all_tags: list[Tag],
    subtree_ends: list[int],
) -> int:
    body_ord = doc.get_elem_ordinal(doc.soup.body) if doc.soup.body is not None else -1
    min_safe = max(0, body_ord + 1)
    if not all_tags:
        return 0
    if raw_offset <= 0:
        return min(min_safe, len(all_tags) - 1)

    prefix_soup = _parse_soup(html_text[:raw_offset])
    prefix_tags = list(prefix_soup.find_all(True))
    diverge_ord = len(prefix_tags)
    limit = min(len(prefix_tags), len(all_tags))
    for idx in range(limit):
        t_pre = prefix_tags[idx]
        t_full = all_tags[idx]
        if (t_pre.name or "").lower() != (t_full.name or "").lower():
            diverge_ord = idx
            break
        if _direct_own_text(t_pre) != _direct_own_text(t_full):
            diverge_ord = idx
            break

    tail_ord = max(min_safe, min(diverge_ord, len(all_tags)))
    # If an unclosed <table> started before raw_offset, ensure that swallowed table itself is included in the tail.
    top_tables, _ = doc.get_top_tables()
    prefix_str = html_text[:raw_offset]
    if len(_OPEN_TABLE_TAG_RE.findall(prefix_str)) > len(_CLOSE_TABLE_TAG_RE.findall(prefix_str)) and top_tables:
        pre_top_cnt = len(_top_level_tables(prefix_soup))
        unclosed_idx = min(max(0, pre_top_cnt - 1), len(top_tables) - 1)
        t_ord_unclosed = doc.get_elem_ordinal(top_tables[unclosed_idx])
        if t_ord_unclosed >= min_safe:
            tail_ord = min(tail_ord, t_ord_unclosed)
    for tbl in top_tables:
        t_ord = doc.get_elem_ordinal(tbl)
        if min_safe <= t_ord < tail_ord <= subtree_ends[t_ord]:
            tail_ord = t_ord
            break
    return tail_ord


def _build_fail_closed_scopes(
    doc: _ParsedHtmlDoc,
    tail_ord: int,
    error_msg: str,
    *,
    partial_table_roles: Optional[dict[str, str]] = None,
    partial_excluded: Optional[set[str]] = None,
    partial_subsidiary: Optional[set[str]] = None,
    partial_unknown: Optional[set[str]] = None,
    partial_ord_roles: Optional[dict[int, str]] = None,
) -> ExhibitDomScopes:
    table_roles = dict(partial_table_roles or {})
    excluded_ids = set(partial_excluded or set())
    subsidiary_ids = set(partial_subsidiary or set())
    unknown_ids = set(partial_unknown or set())
    ord_roles = dict(partial_ord_roles or {})

    top_tables, table_id_map = doc.get_top_tables()
    for tbl in top_tables:
        tid = table_id_map.get(id(tbl))
        t_ord = doc.get_elem_ordinal(tbl)
        if tid and t_ord >= tail_ord:
            excluded_ids.add(tid)
            table_roles[tid] = "exhibit"
            subsidiary_ids.discard(tid)
            unknown_ids.discard(tid)

    return ExhibitDomScopes(
        table_roles=table_roles,
        excluded_table_ids=excluded_ids,
        subsidiary_table_ids=subsidiary_ids,
        report_carrier_unknown_table_ids=unknown_ids,
        elem_ordinal_roles=ord_roles,
        alignment_ok=False,
        error=error_msg,
        fail_closed_tail_start_ordinal=tail_ord,
    )


def locate_exhibit_dom_scopes(html_text: str, *, form_type: str = "") -> ExhibitDomScopes:
    """Walk ``_get_parsed_html_doc(html_text)`` in DOM order, classifying Exhibit tables and non-table elements.

    Fails closed (``alignment_ok=False`` + ``fail_closed_tail_start_ordinal`` + tail tables forced into
    ``excluded_table_ids`` and ``table_roles[tid] = "exhibit"``) whenever a raw Exhibit attachment/banner
    cannot be unambiguously aligned to DOM spans.
    """
    text = html_text or ""
    if not text.strip():
        return ExhibitDomScopes(
            table_roles={},
            excluded_table_ids=set(),
            subsidiary_table_ids=set(),
            report_carrier_unknown_table_ids=set(),
            elem_ordinal_roles={},
            alignment_ok=True,
            error=None,
            fail_closed_tail_start_ordinal=None,
        )

    doc = _get_parsed_html_doc(text)
    eff_form = _infer_effective_sec_form(doc, form_type)
    all_tags = list(doc.soup.find_all(True))
    n_tags = len(all_tags)
    subtree_ends = _compute_subtree_ends(doc, all_tags)
    top_tables, table_id_map = doc.get_top_tables()
    top_table_ord_to_tid: dict[int, str] = {
        doc.get_elem_ordinal(tbl): table_id_map[id(tbl)]
        for tbl in top_tables
        if id(tbl) in table_id_map
    }

    in_any_table: set[int] = set()
    for tbl_tag in doc.soup.find_all("table"):
        t_ord = doc.get_elem_ordinal(tbl_tag)
        if 0 <= t_ord < n_tags:
            in_any_table.update(range(t_ord, subtree_ends[t_ord] + 1))

    body_ord = doc.get_elem_ordinal(doc.soup.body) if doc.soup.body is not None else -1
    head_ord = doc.get_elem_ordinal(doc.soup.head) if doc.soup.head is not None else -1
    in_head: set[int] = (
        set(range(head_ord, subtree_ends[head_ord] + 1))
        if 0 <= head_ord < n_tags
        else set()
    )

    spans: list[tuple[int, int, str]] = []  # (start_ord, end_ord, role)
    main_doc_end_ord = n_tags - 1

    # 1. Multi-<html concatenated bundle check (*_with_exhibits.html)
    raw_parts = _HTML_SPLIT_RE.split(text)
    html_parts_with_offsets: list[tuple[int, str]] = []
    running_off = 0
    for piece in raw_parts:
        if piece.lstrip().lower().startswith("<html"):
            lead_ws = len(piece) - len(piece.lstrip())
            html_parts_with_offsets.append((running_off + lead_ws, piece))
        running_off += len(piece)

    if len(html_parts_with_offsets) >= 2:
        part_soups: list[BeautifulSoup] = []
        part_top_tables: list[list[Tag]] = []
        part_ex_nos: list[str] = []
        for p_idx, (_p_off, p_html) in enumerate(html_parts_with_offsets):
            p_soup = _parse_soup(p_html)
            part_soups.append(p_soup)
            part_top_tables.append(_top_level_tables(p_soup))
            part_ex_nos.append(_detect_fragment_exhibit_number(p_soup, is_attachment_part=(p_idx > 0)))

        total_frag_tables = sum(len(x) for x in part_top_tables)
        frag0_str = html_parts_with_offsets[0][1]
        frag0_has_unclosed_table = len(_OPEN_TABLE_TAG_RE.findall(frag0_str)) > len(_CLOSE_TABLE_TAG_RE.findall(frag0_str))
        lxml_truncated_after_first_html = (
            not frag0_has_unclosed_table
            and len(top_tables) == len(part_top_tables[0])
            and total_frag_tables >= len(top_tables)
            and len(all_tags) == len(part_soups[0].find_all(True))
        )
        if lxml_truncated_after_first_html:
            # libxml2 stopped at the first </html> when no outer <XBRL>/<DOCUMENT> wrapper preceded <html>;
            # trailing fragments do not exist in doc.soup at all.
            main_doc_end_ord = n_tags - 1
        elif total_frag_tables != len(top_tables) or frag0_has_unclosed_table:
            first_att_off = html_parts_with_offsets[1][0]
            tail_ord = _compute_fail_closed_tail_ordinal(text, first_att_off, doc, all_tags, subtree_ends)
            return _build_fail_closed_scopes(
                doc,
                tail_ord,
                f"Multi-HTML table count mismatch: fragments={total_frag_tables} vs merged={len(top_tables)}",
            )
        else:
            # Verify 1-to-1 contiguous top-table alignment across fragments
            tbl_cursor = 0
            for p_idx, f_tbls in enumerate(part_top_tables):
                p_off = html_parts_with_offsets[p_idx][0]
                for f_tbl in f_tbls:
                    g_tbl = top_tables[tbl_cursor]
                    f_sigs = _table_direct_row_sigs(f_tbl)
                    g_sigs = _table_direct_row_sigs(g_tbl)
                    if len(f_sigs) != len(g_sigs) or any(
                        fs and gs and (fs not in gs and gs not in fs)
                        for fs, gs in zip(f_sigs, g_sigs)
                    ):
                        err_off = p_off if p_idx > 0 else html_parts_with_offsets[1][0]
                        tail_ord = _compute_fail_closed_tail_ordinal(text, err_off, doc, all_tags, subtree_ends)
                        return _build_fail_closed_scopes(
                            doc,
                            tail_ord,
                            f"Multi-HTML table signature mismatch at table_{tbl_cursor + 1:04d} (part {p_idx})",
                        )
                    tbl_cursor += 1

            # Align each attachment part's DOM span in doc.soup sequentially
            search_ord = max(0, body_ord + 1)
            for p_idx, p_soup in enumerate(part_soups):
                p_off = html_parts_with_offsets[p_idx][0]
                p_body = p_soup.body or p_soup
                p_roots = [
                    c
                    for c in p_body.find_all(True, recursive=False)
                    if (c.name or "").lower() not in ("html", "head", "body", "meta", "title", "link", "style", "script")
                    and not _is_hidden_ancestor(c)
                ]
                if not p_roots:
                    continue
                part_start: Optional[int] = None
                part_end: Optional[int] = None
                cur = search_ord
                for r_tag in p_roots:
                    r_name = (r_tag.name or "").lower()
                    r_txt = _clean(r_tag.get_text(" ", strip=True))
                    matched_ord: Optional[int] = None
                    while cur < n_tags:
                        cand = all_tags[cur]
                        if cur in in_head or (cand.name or "").lower() in ("html", "head", "body", "xbrl"):
                            cur += 1
                            continue
                        if (cand.name or "").lower() == r_name:
                            c_txt = _clean(cand.get_text(" ", strip=True))
                            if c_txt == r_txt or (r_txt and c_txt.startswith(r_txt[:80]) and abs(len(c_txt) - len(r_txt)) <= 4):
                                matched_ord = cur
                                break
                        cur += 1
                    if matched_ord is None:
                        err_off = p_off if p_idx > 0 else html_parts_with_offsets[1][0]
                        tail_ord = _compute_fail_closed_tail_ordinal(text, err_off, doc, all_tags, subtree_ends)
                        return _build_fail_closed_scopes(
                            doc,
                            tail_ord,
                            f"Failed to bracket DOM roots for concatenated HTML part {p_idx}",
                        )
                    if part_start is None:
                        part_start = matched_ord
                    part_end = subtree_ends[matched_ord]
                    cur = part_end + 1
                if part_start is not None and part_end is not None:
                    search_ord = part_end + 1
                    if p_idx == 0:
                        main_doc_end_ord = part_end
                    else:
                        ex_no = part_ex_nos[p_idx]
                        role = classify_sec_exhibit_number(eff_form, ex_no) if ex_no else "exhibit"
                        spans.append((part_start, part_end, role))

    # 2. SGML <DOCUMENT><TYPE>EX-... blocks inside single-HTML
    covered_ords: set[int] = set()
    for s_o, e_o, _ in spans:
        covered_ords.update(range(s_o, e_o + 1))

    for doc_tag in doc.soup.find_all("document"):
        d_ord = doc.get_elem_ordinal(doc_tag)
        if d_ord < 0 or d_ord in covered_ords:
            continue
        t_tag = doc_tag.find("type")
        if t_tag is None:
            continue
        t_txt = _clean(t_tag.get_text(" ", strip=True))
        m_ex = re.match(r"^(?:EX|EXHIBIT)[-\s.]*(\d+(?:\.\d+)*)(?:/A)?\b", t_txt, re.I)
        if m_ex:
            d_end = subtree_ends[d_ord]
            role = classify_sec_exhibit_number(eff_form, m_ex.group(1))
            spans.append((d_ord, d_end, role))
            covered_ords.update(range(d_ord, d_end + 1))

    # 3. Inline Exhibit banners inside main document (handles paragraph-only Exhibits, mixed <li>/<div> wrappers, inline tables)
    inline_banners: list[tuple[int, str, bool]] = []  # (start_ord, ex_no, single_table_only)
    banner_tags = frozenset({
        "h1", "h2", "h3", "h4", "h5", "h6",
        "p", "div", "li", "span", "b", "strong", "section", "article", "type",
    })
    scan_limit = min(main_doc_end_ord + 1, n_tags)
    skip_until_ord = -1
    in_exhibit_index_sec = False
    for ord_val in range(max(0, body_ord + 1), scan_limit):
        if ord_val <= skip_until_ord or ord_val in covered_ords or ord_val in in_head:
            continue
        elem = all_tags[ord_val]
        tname = (elem.name or "").lower()
        if _is_hidden_ancestor(elem):
            continue
        if ord_val in in_any_table:
            tid = top_table_ord_to_tid.get(ord_val)
            if tid is not None and not _is_exhibit_index_table(elem) and not in_exhibit_index_sec:
                cap = elem.find("caption")
                cap_ex = _match_inline_banner_text(_clean(cap.get_text(" ", strip=True))) if cap is not None else None
                if not cap_ex:
                    for tr in elem.find_all("tr", limit=2):
                        if tr.find_parent("table") is elem:
                            row_txt = _clean(tr.get_text(" ", strip=True))
                            if row_txt:
                                cap_ex = _match_inline_banner_text(row_txt)
                                break
                if cap_ex:
                    inline_banners.append((ord_val, cap_ex, False))
                    skip_until_ord = subtree_ends[ord_val]
            continue

        if tname not in banner_tags:
            continue
        if tname == "type":
            t_txt = _clean(elem.get_text(" ", strip=True))
            m_type = re.match(r"^(?:EX|EXHIBIT)[-\s.]*(\d+(?:\.\d+)*)(?:/A)?\b", t_txt, re.I)
            if m_type:
                in_exhibit_index_sec = False
                inline_banners.append((ord_val, m_type.group(1), False))
                skip_until_ord = subtree_ends[ord_val]
            continue

        elem_txt = _clean(elem.get_text(" ", strip=True))
        if elem_txt and len(elem_txt) <= 160:
            if _EXHIBIT_INDEX_RE.search(elem_txt):
                in_exhibit_index_sec = True
                continue
            if _MAIN_SECTION_BREAK_RE.match(elem_txt) and not _EXHIBIT_INDEX_RE.search(elem_txt):
                in_exhibit_index_sec = False
        if in_exhibit_index_sec:
            continue
        ex_no = _match_inline_banner_text(elem_txt)
        if ex_no:
            inline_banners.append((ord_val, ex_no, False))
            skip_until_ord = subtree_ends[ord_val]

    for b_idx, (b_start, ex_no, _) in enumerate(inline_banners):
        next_banner_ord = inline_banners[b_idx + 1][0] if (b_idx + 1) < len(inline_banners) else (main_doc_end_ord + 1)
        span_end = next_banner_ord - 1
        # Stop earlier if a new main-filing PART / ITEM / SIGNATURES section heading appears outside tables
        for probe_ord in range(subtree_ends[b_start] + 1, next_banner_ord):
            if probe_ord in in_any_table or probe_ord in in_head:
                continue
            p_tag = all_tags[probe_ord]
            p_name = (p_tag.name or "").lower()
            if p_name in ("h1", "h2", "h3", "h4", "h5", "h6", "p", "div"):
                if p_name in ("p", "div") and p_tag.find(["p", "div", "table", "h1", "h2", "h3", "h4", "h5", "h6"]) is not None:
                    continue
                p_txt = _clean(p_tag.get_text(" ", strip=True))
                if p_txt and len(p_txt) <= 140 and _MAIN_SECTION_BREAK_RE.match(p_txt):
                    span_end = probe_ord - 1
                    break
        role = classify_sec_exhibit_number(eff_form, ex_no)
        spans.append((b_start, max(b_start, span_end), role))
        covered_ords.update(range(b_start, max(b_start, span_end) + 1))

    # 4. Populate table roles & non-table elem_ordinal_roles from verified DOM spans
    table_roles: dict[str, str] = {}
    excluded_ids: set[str] = set()
    subsidiary_ids: set[str] = set()
    unknown_ids: set[str] = set()
    elem_ordinal_roles: dict[int, str] = {}

    for s_ord, e_ord, role in spans:
        for t_ord, tid in top_table_ord_to_tid.items():
            if s_ord <= t_ord <= e_ord:
                table_roles[tid] = role
                if role == "subsidiary_exhibit":
                    subsidiary_ids.add(tid)
                    excluded_ids.add(tid)
                elif role == "unknown":
                    unknown_ids.add(tid)
                else:
                    excluded_ids.add(tid)

        for ord_val in range(s_ord, min(e_ord + 1, n_tags)):
            if ord_val in in_any_table or ord_val in in_head:
                continue
            tag = all_tags[ord_val]
            if (tag.name or "").lower() in ("html", "head", "body"):
                continue
            if subtree_ends[ord_val] <= e_ord:
                elem_ordinal_roles[ord_val] = role

    # 5. Fail-closed check for unbracketed raw <TYPE>EX-... markers or unclosed-table swallowed Exhibit banners
    raw_scan_limit = (
        html_parts_with_offsets[1][0]
        if (len(html_parts_with_offsets) >= 2 and len(all_tags) == len(_parse_soup(html_parts_with_offsets[0][1]).find_all(True)))
        else len(text)
    )
    raw_candidates: list[tuple[int, str]] = []
    for m_type in _RAW_TYPE_EX_MARKER_RE.finditer(text):
        if m_type.start() < raw_scan_limit:
            raw_candidates.append((m_type.start(), "type"))
    for m_blk in _RAW_BLOCK_EX_BANNER_RE.finditer(text):
        if m_blk.start() >= raw_scan_limit:
            continue
        window_after = text[m_blk.start() : m_blk.end() + 200]
        if _EXHIBIT_INDEX_RE.search(window_after) or _EXHIBIT_PROSE_OR_INDEX_LINE_RE.search(window_after):
            continue
        prefix_str = text[: m_blk.start()]
        if len(_OPEN_TABLE_TAG_RE.findall(prefix_str)) > len(_CLOSE_TABLE_TAG_RE.findall(prefix_str)):
            raw_candidates.append((m_blk.start(), "unclosed_table_block"))
    raw_candidates.sort(key=lambda pair: pair[0])

    for raw_pos, kind in raw_candidates:
        prefix_str = text[:raw_pos]
        has_unclosed_table = len(_OPEN_TABLE_TAG_RE.findall(prefix_str)) > len(_CLOSE_TABLE_TAG_RE.findall(prefix_str))
        cand_tail = _compute_fail_closed_tail_ordinal(text, raw_pos, doc, all_tags, subtree_ends)
        is_covered = (not has_unclosed_table) and any(
            s_o <= cand_tail <= e_o or (0 <= cand_tail - 1 and s_o <= cand_tail + 1 <= e_o)
            for s_o, e_o, _ in spans
        )
        if not is_covered:
            return _build_fail_closed_scopes(
                doc,
                cand_tail,
                f"Unbracketed raw Exhibit marker ({kind}) at offset {raw_pos}",
                partial_table_roles=table_roles,
                partial_excluded=excluded_ids,
                partial_subsidiary=subsidiary_ids,
                partial_unknown=unknown_ids,
                partial_ord_roles=elem_ordinal_roles,
            )

    return ExhibitDomScopes(
        table_roles=table_roles,
        excluded_table_ids=excluded_ids,
        subsidiary_table_ids=subsidiary_ids,
        report_carrier_unknown_table_ids=unknown_ids,
        elem_ordinal_roles=elem_ordinal_roles,
        alignment_ok=True,
        error=None,
        fail_closed_tail_start_ordinal=None,
    )


def locate_exhibit_table_ids(
    html_text: str,
    *,
    form_type: str = "",
) -> dict[str, set[str]]:
    """Return ``{"subsidiary", "other_excluded", "report_carrier_unknown"}`` table ID sets.

    Raises ``ExhibitAlignmentError`` when ``not scopes.alignment_ok``.
    """
    scopes = locate_exhibit_dom_scopes(html_text, form_type=form_type)
    if not scopes.alignment_ok:
        raise ExhibitAlignmentError(scopes.error or "Exhibit DOM alignment failed")
    other_excluded = set(scopes.excluded_table_ids) - set(scopes.subsidiary_table_ids)
    return {
        "subsidiary": set(scopes.subsidiary_table_ids),
        "other_excluded": other_excluded,
        "report_carrier_unknown": set(scopes.report_carrier_unknown_table_ids),
    }


@dataclass(frozen=True)
class _SyntheticCell:
    text: str
    style: str = ""
    sup_digits: tuple[str, ...] = ()

    def text_content(self) -> str:
        return self.text


def _extract_sup_digits_lxml(cell_el: Any) -> tuple[str, ...]:
    out: list[str] = []
    for child in cell_el.iterdescendants():
        tag_s = str(getattr(child, "tag", "") or "").lower()
        style_s = str(child.get("style", "") or "")
        mark = _clean(child.text_content())
        if (tag_s == "sup" or _SUPER_STYLE_RE.search(style_s)) and mark.isdigit():
            out.append(mark)
    return tuple(out)


def _split_cell_br_lines(cell_el: Any) -> list[str]:
    raw_html = lxml_html.tostring(cell_el, encoding="unicode")
    if not re.search(r"<br\s*/?>", raw_html, re.I):
        return []
    parts = re.split(r"(?i)<br\s*/?>", raw_html)
    lines: list[str] = []
    for p in parts:
        stripped = _clean(re.sub(r"<[^>]+>", " ", p))
        if stripped:
            lines.append(stripped)
    return lines


def _iter_logical_rows(grid: list[list[Any]]):
    """Yield ``(row_idx, subrow_idx_or_None, cells)`` supporting ``<p>/<div>`` and ``<br>`` parallel columns."""
    for row_idx, cells in enumerate(grid):
        if not cells:
            continue
        blocks = [
            [p for p in td.xpath("./div|./p") if _clean(p.text_content())]
            for td in cells
        ]
        if len(cells) >= 2 and all(len(b) > 1 for b in blocks):
            if len({len(b) for b in blocks}) != 1:
                raise ValueError("Unaligned multiline subsidiary row")
            for subrow, parts in enumerate(zip(*blocks), 1):
                yield row_idx, subrow, list(parts)
            continue

        if len(cells) >= 2:
            br_cols = [_split_cell_br_lines(td) for td in cells]
            if all(len(b) > 1 for b in br_cols):
                if len({len(b) for b in br_cols}) != 1:
                    raise ValueError("Unaligned <br> multiline subsidiary row")
                style0 = str(cells[0].get("style", "") or "")
                for subrow, parts_txt in enumerate(zip(*br_cols), 1):
                    synth = [
                        _SyntheticCell(text=txt, style=style0 if c_i == 0 else "")
                        for c_i, txt in enumerate(parts_txt)
                    ]
                    yield row_idx, subrow, synth
                continue
            if any(len(b) > 1 for b in br_cols) and any(len(b) == 1 for b in br_cols):
                # Check if raw cell actually used <br> as multi-row layout vs wrapped single name
                if sum(1 for b in br_cols if len(b) > 1) >= 2 and len({len(b) for b in br_cols if len(b) > 1}) > 1:
                    raise ValueError("Unaligned <br> multiline subsidiary row")

        yield row_idx, None, cells


def _build_harness_expanded_tables(
    html_text: str,
    *,
    only_tids: Optional[Collection[str]] = None,
) -> dict[str, dict[str, Any]]:
    doc = _get_parsed_html_doc(html_text)
    top_tables, _ = doc.get_top_tables()
    frags = [f for f in _HTML_SPLIT_RE.split(html_text or "") if f.lstrip().lower().startswith("<html")]
    if len(frags) >= 2 and not (html_text or "").lstrip().lower().startswith("<xbrl"):
        wrapped_doc = _get_parsed_html_doc(f"<XBRL>{html_text}</XBRL>")
        wrapped_tables, _ = wrapped_doc.get_top_tables()
        if len(wrapped_tables) > len(top_tables):
            doc = wrapped_doc
            top_tables = wrapped_tables
    only_set = set(only_tids) if only_tids else None
    contexts: dict[str, dict[str, Any]] = {}
    units: dict[str, str] = {}
    tables_map: dict[str, dict[str, Any]] = {}
    for idx, tbl in enumerate(top_tables, start=1):
        tid = f"table_{idx:04d}"
        if only_set is not None and tid not in only_set:
            continue
        grid, _, _ = _expand_table(tbl, contexts, units, max_cols=512)
        rows_compact: list[list[list[Any]]] = []
        for row in grid:
            r_cells: list[list[Any]] = []
            for c_idx, cell in enumerate(row):
                if cell.get("is_span_continuation"):
                    continue
                span = max(1, int(cell.get("colspan") or 1))
                r_cells.append([c_idx, str(cell.get("text") or ""), [], span])
            rows_compact.append(r_cells)
        tables_map[tid] = {"rows": rows_compact}
    return tables_map


def _align_lxml_tables(
    att_doc: Any,
    tables_map: Mapping[str, Mapping[str, Any]],
    *,
    restrict_tids: Optional[Sequence[str]] = None,
) -> list[tuple[str, list[list[Any]]]]:
    nodes = [
        n
        for n in att_doc.xpath("//table[not(ancestor::table)]")
        if not re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", str(n.get("style", "") or ""), re.I)
    ]
    grids: list[list[list[Any]]] = []
    for node in nodes:
        native: list[list[Any]] = []
        for tr in node.xpath("./tr|./thead/tr|./tbody/tr|./tfoot/tr"):
            cells = [el for el in tr.xpath("./td|./th") if _clean(el.text_content())]
            native.append(cells)
        grids.append(native)
    if not grids:
        raise ValueError("Exhibit has no tables")

    if restrict_tids is not None:
        if len(restrict_tids) != len(grids):
            raise ValueError(f"Exhibit table count mismatch: {len(restrict_tids)} vs {len(grids)}")
        return list(zip(restrict_tids, grids))

    ids = list(tables_map.keys())
    matches: list[list[str]] = []
    for start in range(len(ids) - len(nodes) + 1):
        block = ids[start : start + len(nodes)]
        if not all(len(tables_map[key]["rows"]) == len(grid) for key, grid in zip(block, grids)):
            continue
        if all(
            all(
                not row or (printed and _compact(printed[0][1]) in _compact(row[0].text_content()))
                for row, printed in zip(grid, tables_map[key]["rows"])
            )
            for key, grid in zip(block, grids)
        ):
            matches.append(block)
    if len(matches) != 1:
        raise ValueError(f"Ambiguous attachment grid: {len(matches)} alignments")
    return list(zip(matches[0], grids))


def _extract_paragraph_list_rows(att_doc: Any, part: int) -> tuple[str, list[str], list[tuple[str, str, str]]]:
    blocks = [
        _clean(el.text_content())
        for el in att_doc.xpath("//body//*[self::p or self::div or self::li]")
        if not el.xpath(".//p|.//div|.//li") and _clean(el.text_content())
    ]
    preamble: list[str] = []
    rows: list[tuple[str, str, str]] = []  # (name, place, raw_line)
    for text in blocks:
        if re.match(r"^(?:exhibit|list of|subsidiaries)\b", text, re.I):
            if not rows:
                preamble.append(text)
            continue
        m_paren = _PARAGRAPH_LIST_ITEM_RE.match(text)
        if m_paren:
            rows.append((_clean(m_paren.group(1)), _clean(m_paren.group(2)), text))
            continue
        m_inline = _INLINE_ROW_RE.match(text)
        if m_inline:
            rows.append((_clean(m_inline.group(1)), _clean(m_inline.group(2)), text))
            continue
        if not rows:
            preamble.append(text)
    if not rows:
        raise ValueError("Exhibit has no tables or subsidiary list items")
    tid = f"table_ex{part:02d}_list"
    return tid, preamble, rows


def _grid_col_roles(header_row: Sequence[Sequence[Any]]) -> list[tuple[int, int, str, str]]:
    roles: list[tuple[int, int, str, str]] = []
    for cell in header_row:
        start = int(cell[0])
        text = _clean(cell[1])
        span = max(1, int(cell[3]) if len(cell) > 3 else 1)
        role = "other"
        if _IDENTIFIER_NAME_RE.search(text):
            role = "name"
        elif _HEADER_PLACE_RE.search(text):
            role = "place"
        elif re.search(r"voting", text, re.I):
            role = "voting"
        elif re.search(r"percentage\s*ownership", text, re.I):
            role = "percentage_ownership"
        elif _DIRECT_OWNERSHIP_HDR_RE.search(text) or re.search(r"equity\s+interest|shareholding|%\s*owned", text, re.I):
            role = "direct_ownership"
        elif re.search(r"business\s+segment|\bsegment\b", text, re.I):
            role = "segment"
        elif re.search(r"subsidiary\s+or\s+joint\s+venture\s+of|immediate\s+parent|parent\s+entity", text, re.I):
            role = "parent"
        elif re.search(r"(?:#|number)\s*of.*(?:non-u\.?s\.?|foreign)\s*subsidiaries", text, re.I):
            role = "omitted_foreign"
        elif re.search(r"(?:#|number)\s*of.*u\.?s\.?\s*subsidiaries", text, re.I):
            role = "omitted_us"
        elif re.search(r"assumed\s+name|d/b/a|doing\s+business\s+as", text, re.I):
            role = "dba"
        roles.append((start, start + span, role, text))
    return roles


def _is_footnote_legend_row(values: Sequence[str]) -> bool:
    if len(values) == 1 and re.match(r"^(?:\([a-z0-9]+\)|\[\d+\]|\*+|\d+\.)\s+\S", values[0]):
        return True
    if (
        len(values) == 2
        and re.fullmatch(r"\([a-z0-9]+\)|\[\d+\]|\*+", values[0])
        and len(values[1]) > 25
    ):
        return True
    return False


def _registrant_self_names(texts: Sequence[str]) -> list[str]:
    found: list[str] = []
    for text in texts:
        for m in re.finditer(
            r"\bsubsidiaries of (?:the registrant[, ]+)?([A-Za-z0-9 .,&'/-]+?)"
            r"(?:\s+(?:as of|at|that|which|are|have|is)\b|\*|\||$)",
            text,
            re.I,
        ):
            cand = _clean(m.group(1))
            if cand and cand.lower() not in {"registrant", "the company", "company"}:
                found.append(cand)
    return found


def _looks_like_headerless_data_row(values: Sequence[str]) -> bool:
    if len(values) != 2:
        return False
    v0, v1 = values[0], values[1]
    if not v0 or not v1:
        return False
    if _IDENTIFIER_NAME_RE.search(v0) or _HEADER_PLACE_RE.search(v1) or _HEADER_PLACE_RE.search(v0):
        return False
    if re.match(
        r"^(?:exhibit|item|part|list of|subsidiaries|at\s+[a-z]+\s+\d|as\s+of\b|note\b|business\b|segment\b|location\b|place\s+of\b)",
        v0,
        re.I,
    ):
        return False
    if re.search(
        r"\b(?:exhibit|jurisdiction|incorporation|organization|formation|place\s+of|segment|location|ownership|voting)\b",
        f"{v0} | {v1}",
        re.I,
    ):
        return False
    return bool(re.search(r"[A-Za-z]", v0) and re.search(r"[A-Za-z]", v1) and len(v1) <= 64)


def _table_has_explicit_header_cue(grid: Sequence[Sequence[Any]]) -> bool:
    acc: list[str] = []
    for r_cells in grid[:10]:
        vals = [_clean(x.text_content()) for x in r_cells if _clean(x.text_content())]
        if not vals:
            continue
        line = " | ".join(vals)
        acc.append(line)
        joined = " ".join(acc).replace(" | ", " ")
        if _IDENTIFIER_NAME_RE.search(vals[0]) and (
            _HEADER_PLACE_RE.search(joined) or bool(re.search("place of .*organization", joined, re.I))
        ):
            return True
        if any(re.fullmatch(r"location\*?", v, re.I) for v in vals):
            return True
        if _HEADER_PLACE_RE.search(vals[0]) and _IDENTIFIER_NAME_RE.search(line):
            return True
    return False


def _find_bundled_subsidiary_attachments(raw_text: str, eff_form: str) -> list[tuple[int, str, Any, Optional[list[str]]]]:
    base_form = eff_form.upper().removesuffix("/A")
    accepted = {"10-K": {"21", "21.1"}, "20-F": {"8", "8.1"}}.get(base_form, {"21", "21.1"})
    found: list[tuple[int, str, Any, Optional[list[str]]]] = []

    frags = [f for f in _HTML_SPLIT_RE.split(raw_text) if f.lstrip().lower().startswith("<html")]
    for part, fragment in enumerate(frags):
        try:
            doc = lxml_html.fromstring(fragment)
        except Exception:
            continue
        header = _clean(" ".join(doc.xpath("//body//text()[not(ancestor::table)]")))[:200]
        norm_header = _normalize_exhibit_text(header)
        match = _EXHIBIT_START_RE.match(norm_header)
        if not match and part > 0:
            banner = _clean(" ".join(doc.xpath("//body//text()")))[:260]
            norm_banner = _normalize_exhibit_text(banner)
            match = _BANNER_EXHIBIT_RE.match(norm_banner)
        if match and match.group(1) in accepted:
            found.append((part, match.group(1), doc, None))

    if found:
        return found

    # Fallback: single-HTML inline Exhibit 21 / 8 span or <DOCUMENT><TYPE>EX-21/8 block
    scopes = locate_exhibit_dom_scopes(raw_text, form_type=eff_form)
    if not scopes.alignment_ok:
        return []
    has_sub_ords = any(r == "subsidiary_exhibit" for r in scopes.elem_ordinal_roles.values())
    if not scopes.subsidiary_table_ids and not has_sub_ords:
        return []

    parsed_doc = _get_parsed_html_doc(raw_text)
    all_tags = list(parsed_doc.soup.find_all(True))
    top_tables, id_map = parsed_doc.get_top_tables()
    sub_tids_ordered = [
        id_map[id(t)]
        for t in top_tables
        if id_map.get(id(t)) in scopes.subsidiary_table_ids
    ]
    sub_table_ords = {
        parsed_doc.get_elem_ordinal(t)
        for t in top_tables
        if id_map.get(id(t)) in scopes.subsidiary_table_ids
    }
    sub_non_table_ords = {o for o, r in scopes.elem_ordinal_roles.items() if r == "subsidiary_exhibit"}
    all_sub_ords = sorted(sub_table_ords | sub_non_table_ords)
    if not all_sub_ords:
        return []

    min_o, max_o = all_sub_ords[0], all_sub_ords[-1]
    ex_num = "8" if base_form == "20-F" else "21"
    frag_pieces: list[str] = []
    skip_end = -1
    subtree_ends = _compute_subtree_ends(parsed_doc, all_tags)
    for o in range(min_o, max_o + 1):
        if o <= skip_end or o >= len(all_tags):
            continue
        tag = all_tags[o]
        is_sub_tbl = o in sub_table_ords
        is_sub_el = o in sub_non_table_ords
        if is_sub_tbl or is_sub_el:
            txt_t = _normalize_exhibit_text(tag.get_text(" ", strip=True)[:160])
            m_e = re.search(r"\bExhibit\s*(\d+(?:\.\d+)*)", txt_t, re.I)
            if m_e and m_e.group(1) in accepted:
                ex_num = m_e.group(1)
            frag_pieces.append(str(tag))
            skip_end = subtree_ends[o]
    if frag_pieces:
        synth_html = f"<html><body>{''.join(frag_pieces)}</body></html>"
        return [(1, ex_num, lxml_html.fromstring(synth_html), sub_tids_ordered if sub_tids_ordered else None)]
    return []


def _parse_plain_text_exhibit(
    raw_text: str,
    *,
    exhibit: str,
    report_period_end: str,
    doc_uid: str,
    source_sha: str,
    reg: EvidenceRegistry,
) -> Exhibit21ParseResult:
    rows: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    notes_lines: list[str] = []
    for raw_line in (raw_text or "").splitlines():
        s = _clean(raw_line)
        if not s:
            continue
        if re.fullmatch(r"[_=\-—–*.\s]{3,}", s):
            continue
        if re.match(r"^(?:exhibit|document|page\s+\d|list\s+of|subsidiaries\s+of)\b", s, re.I):
            notes_lines.append(s)
            continue
        m_in = _INLINE_ROW_RE.match(s)
        if m_in:
            nm, pl = _clean(m_in.group(1)), _clean(m_in.group(2))
        else:
            cols = [_clean(c) for c in _PLAIN_COLS_SPLIT_RE.split(raw_line.strip()) if _clean(c)]
            if len(cols) >= 2:
                if _IDENTIFIER_NAME_RE.search(cols[0]) or _HEADER_PLACE_RE.search(cols[1]):
                    continue
                nm, pl = cols[0], cols[1]
            else:
                m_p = _PARAGRAPH_LIST_ITEM_RE.match(s)
                if not m_p:
                    notes_lines.append(s)
                    continue
                nm, pl = _clean(m_p.group(1)), _clean(m_p.group(2))
        if not nm or not pl or (nm, pl) in seen:
            continue
        seen.add((nm, pl))
        rows.append((nm, pl, s))

    if not rows:
        return Exhibit21ParseResult(
            status="not_found",
            exhibit=exhibit,
            facts=[],
            evidence_refs=[],
            table_ids=[],
            notes=" ".join(notes_lines),
        )

    tid = "table_ex01_txt"
    ex_doc_uid = f"{doc_uid}:exhibit_{exhibit}"
    ex_title = f"Exhibit {exhibit}"
    name_counts = Counter(nm for nm, _, _ in rows)
    facts: list[dict[str, Any]] = []
    for r_idx, (nm, pl, raw_line) in enumerate(rows):
        ref = reg.register(
            "html_text",
            text=raw_line,
            dom_id=f"{tid}#r{r_idx}c0",
            row=r_idx,
            col=0,
            table_id=tid,
            source_sha256=source_sha,
            source_role="subsidiary_exhibit",
            source_title=ex_title,
            document_uid=ex_doc_uid,
            ref_id_prefix="ex21",
        )
        extra: dict[str, Any] = {"exhibit": exhibit, "document_part": 1, "raw_name": nm}
        if name_counts[nm] > 1:
            extra["jurisdiction"] = pl
        facts.append({
            "ref_id": ref.ref_id,
            "graph": "supply",
            "section": "subsidiaries",
            "entity": nm,
            "metric": "registration_place",
            "period_start": "",
            "period_type": "POINT",
            "period_end": report_period_end,
            "value": pl,
            "unit": "",
            "currency": "",
            "raw_value": pl,
            "table_id": tid,
            "table_role": "subsidiary_exhibit",
            "extra": extra,
        })
    return Exhibit21ParseResult(
        status="extracted",
        exhibit=exhibit,
        facts=facts,
        evidence_refs=[r.to_dict() for r in reg.list_refs()],
        table_ids=[tid],
        notes=" ".join(notes_lines),
    )


def parse_subsidiary_exhibit_html(
    html_text: str,
    *,
    form_type: str = "",
    report_period_end: str = "",
    doc_id: str = "",
    registry: Optional[EvidenceRegistry] = None,
    is_standalone_exhibit: bool = False,
    exhibit_hint: str = "",
    bundle_html_text: Optional[str] = None,
    source_sha256: str = "",
) -> Exhibit21ParseResult:
    """Deterministically parse SEC 10-K Exhibit 21/21.1 or 20-F Exhibit 8/8.1 with 0 LLM calls.

    Registers ``EvidenceRef`` anchors with ``ref_id_prefix="ex21"``, ``source_role="subsidiary_exhibit"``,
    ``document_uid=f"{doc_uid}:exhibit_{exhibit}"``, and ``dom_id=f"{tid}#r{r}c{col}"``.
    """
    raw_text = html_text or ""
    if not raw_text.strip():
        return Exhibit21ParseResult(status="not_found", exhibit="", facts=[], evidence_refs=[], table_ids=[])

    ex_sha = source_sha256 or _sha256_str(raw_text)
    doc_uid = str(doc_id or "doc").strip() or "doc"

    scopes: Optional[ExhibitDomScopes] = None
    if not is_standalone_exhibit:
        scopes = locate_exhibit_dom_scopes(raw_text, form_type=form_type)
        if not scopes.alignment_ok:
            return Exhibit21ParseResult(
                status="parse_error",
                exhibit="",
                facts=[],
                evidence_refs=[],
                table_ids=[],
                error=scopes.error or "Exhibit DOM alignment failed",
            )
        parsed_bundle = _get_parsed_html_doc(raw_text)
        eff_form = _infer_effective_sec_form(parsed_bundle, form_type)
    else:
        eff_form = unicodedata.normalize("NFKC", str(form_type or "")).strip().upper().removesuffix("/A") or "10-K"

    base_form = eff_form.upper().removesuffix("/A")
    default_ex = "8" if base_form == "20-F" else "21"
    hint_clean = re.sub(r"^(?:exhibit|ex[- ]?)\s*", "", str(exhibit_hint or "").strip(), flags=re.I).removesuffix("/A").strip()

    local_reg = EvidenceRegistry(document_uid=doc_uid, source_sha256=ex_sha)

    if is_standalone_exhibit and not _PLAIN_HTML_TAG_RE.search(raw_text):
        res_txt = _parse_plain_text_exhibit(
            raw_text,
            exhibit=hint_clean or default_ex,
            report_period_end=report_period_end,
            doc_uid=doc_uid,
            source_sha=ex_sha,
            reg=local_reg,
        )
        if registry is not None and res_txt.facts:
            registry.merge_from(local_reg)
        return res_txt

    if is_standalone_exhibit:
        try:
            att_doc = lxml_html.fromstring(raw_text)
        except Exception as exc:
            return Exhibit21ParseResult(
                status="parse_error",
                exhibit=hint_clean or default_ex,
                facts=[],
                evidence_refs=[],
                table_ids=[],
                error=str(exc),
            )
        hdr_probe = _normalize_exhibit_text(_clean(" ".join(att_doc.xpath("//body//text()")))[:260])
        m_ex = _BANNER_EXHIBIT_RE.match(hdr_probe) or re.search(r"\bExhibit\s*(21(?:\.1)?|8(?:\.1)?)\b", hdr_probe, re.I)
        exhibit = m_ex.group(1) if m_ex else (hint_clean or default_ex)
        part = 1
        restrict_tids: Optional[list[str]] = None
        tables_source_html = raw_text
    else:
        found = _find_bundled_subsidiary_attachments(raw_text, eff_form)
        if not found:
            first_frag = next(
                (f for f in _HTML_SPLIT_RE.split(raw_text) if f.lstrip().lower().startswith("<html")),
                raw_text,
            )
            try:
                body_txt = _clean(" ".join(lxml_html.fromstring(first_frag).xpath("//body//text()")))
            except Exception:
                body_txt = _clean(first_frag)
            inc_re = _INCORP_BY_REF_8_RE if base_form == "20-F" else _INCORP_BY_REF_21_RE
            m_inc = inc_re.search(body_txt)
            if m_inc:
                return Exhibit21ParseResult(
                    status="incorporated_by_reference",
                    exhibit=default_ex,
                    facts=[],
                    evidence_refs=[],
                    table_ids=[],
                    notes=m_inc.group(0),
                )
            return Exhibit21ParseResult(
                status="not_found",
                exhibit="",
                facts=[],
                evidence_refs=[],
                table_ids=[],
            )
        if len(found) != 1:
            return Exhibit21ParseResult(
                status="parse_error",
                exhibit="",
                facts=[],
                evidence_refs=[],
                table_ids=[],
                error=f"Expected 1 Exhibit 21/8 attachment, found {len(found)}",
            )
        part, exhibit, att_doc, restrict_tids = found[0]
        tables_source_html = bundle_html_text if bundle_html_text is not None else raw_text

    ex_doc_uid = f"{doc_uid}:exhibit_{exhibit}"
    ex_title = f"Exhibit {exhibit}"

    notes = _clean(" ".join(att_doc.xpath("//body//text()[not(ancestor::table)]")))
    extra_notes: list[str] = []
    for tr in att_doc.xpath("//table//tr"):
        s_tr = _clean(" ".join(tr.xpath(".//text()")))
        if re.match(r"^(?:\([a-z0-9]+\)|\[\d+\]|\*+)\s*.{15,}", s_tr):
            extra_notes.append(s_tr)
    all_notes = " ".join(filter(None, [notes, *extra_notes]))
    omitted = bool(re.search(r"number in parentheses.*?omitted", all_notes, re.I))
    paren_ownership = bool(re.search(r"percentages? in parentheses represent .*?ownership", all_notes, re.I))
    whole_vote = re.search(
        r"[^.]*100%\s+of the voting securities of each of the listed subsidiaries",
        all_notes,
        re.I,
    )
    consolidated = re.search(
        r"all of the above listed subsidiaries have been consolidated[^.]*",
        all_notes,
        re.I,
    )

    records: list[dict[str, Any]] = []
    addresses: list[str] = []
    head: list[str] = []
    preamble_notes: list[str] = []
    started = False
    seen: set[tuple[str, str]] = set()
    col_roles: list[tuple[int, int, str, str]] = []
    name_grid_cols: set[int] = set()
    place_grid_cols: set[int] = set()

    try:
        top_att_tables = [
            n
            for n in att_doc.xpath("//table[not(ancestor::table)]")
            if not re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", str(n.get("style", "") or ""), re.I)
        ]
        if not top_att_tables:
            tid, _preamble, para_rows = _extract_paragraph_list_rows(att_doc, part)
            addresses.append(tid)
            for r_idx, (nm, pl, raw_line) in enumerate(para_rows):
                if (nm, pl) in seen:
                    raise ValueError(f"Duplicate or empty subsidiary at {tid} r{r_idx}")
                seen.add((nm, pl))
                ref = local_reg.register(
                    "html_text",
                    text=raw_line,
                    dom_id=f"{tid}#r{r_idx}c0",
                    row=r_idx,
                    col=0,
                    table_id=tid,
                    source_sha256=ex_sha,
                    source_role="subsidiary_exhibit",
                    source_title=ex_title,
                    document_uid=ex_doc_uid,
                    ref_id_prefix="ex21",
                )
                records.append({
                    "ref_id": ref.ref_id,
                    "graph": "supply",
                    "section": "subsidiaries",
                    "entity": nm,
                    "metric": "registration_place",
                    "period_start": "",
                    "period_type": "POINT",
                    "period_end": report_period_end,
                    "value": pl,
                    "unit": "",
                    "currency": "",
                    "raw_value": pl,
                    "table_id": tid,
                    "table_role": "subsidiary_exhibit",
                    "extra": {"exhibit": exhibit, "document_part": part, "raw_name": nm},
                })
        else:
            only_sub_tids = (
                scopes.subsidiary_table_ids
                if (scopes is not None and scopes.subsidiary_table_ids and bundle_html_text is None)
                else None
            )
            tables_map = _build_harness_expanded_tables(tables_source_html, only_tids=only_sub_tids)
            if not tables_map:
                tables_map = _build_harness_expanded_tables(tables_source_html)
            aligned = _align_lxml_tables(att_doc, tables_map, restrict_tids=restrict_tids)

            whole_vote_ref_id: Optional[str] = None
            consolidated_ref_id: Optional[str] = None
            direct_own_col_active = False

            for tid, grid in aligned:
                table_contributed = False
                table_has_hdr = _table_has_explicit_header_cue(grid)
                for r, subrow, cells in _iter_logical_rows(grid):
                    if not cells:
                        continue
                    values = [_clean(x.text_content()) for x in cells]
                    if not any(values):
                        continue
                    line = " | ".join(values)
                    if not started and len(values) == 1 and _INLINE_ROW_RE.match(values[0]):
                        if not head:
                            head.append(f"Exhibit {exhibit}")
                        started = True
                    if not started and not table_has_hdr and _looks_like_headerless_data_row(values):
                        if not head:
                            head.append(f"Exhibit {exhibit}")
                        started = True

                    if not started:
                        head.append(line)
                        h = " ".join(head).replace(" | ", " ")
                        split_org = re.search("place of .*organization", h, re.I)
                        banner_loc = any(re.fullmatch(r"location\*?", v, re.I) for v in head) and bool(
                            re.match(r"^this list includes\b", line, re.I)
                        )
                        cand_roles = _grid_col_roles(tables_map[tid]["rows"][r])
                        role_names = {rl for _, _, rl, _ in cand_roles if rl != "other"}
                        nonempty_roles = [rl for _, txt_c, rl, _ in ((s, ht, rl, e) for s, e, rl, ht in cand_roles) if _clean(txt_c)]
                        name_is_first_nonempty = bool(nonempty_roles and nonempty_roles[0] == "name")
                        has_noncol0_name_place = (
                            "name" in role_names
                            and "place" in role_names
                            and not name_is_first_nonempty
                        )
                        if not (
                            (_IDENTIFIER_NAME_RE.search(values[0]) and (_HEADER_PLACE_RE.search(h) or split_org))
                            or banner_loc
                            or has_noncol0_name_place
                        ):
                            continue
                        started = True
                        table_contributed = True
                        header_text = " ".join(head).replace(" | ", " ")
                        row_has_direct_own_col = (
                            len(values) >= 3
                            and not bool(re.search(r"percentage\s*ownership", header_text, re.I))
                            and any(len(v) <= 45 and bool(_DIRECT_OWNERSHIP_HDR_RE.search(v)) for v in values)
                        )
                        direct_own_col_active = row_has_direct_own_col
                        has_special_roles = bool(
                            role_names & {"omitted_us", "omitted_foreign", "dba"}
                            or row_has_direct_own_col
                            or has_noncol0_name_place
                            or re.search(r"(?:#|number)\s*of\s*(?:omitted|(?:non-)?u\.?s\.?)\s*subsidiaries", header_text, re.I)
                        )
                        if has_special_roles and "name" in role_names and "place" in role_names:
                            col_roles = cand_roles
                        continue

                    if (
                        (_IDENTIFIER_NAME_RE.search(values[0]) and _HEADER_PLACE_RE.search(line))
                        or (_HEADER_PLACE_RE.search(values[0]) and _IDENTIFIER_NAME_RE.search(line))
                        or (
                            not records
                            and _IDENTIFIER_NAME_RE.search(values[0])
                            and bool(re.search(r"\b(?:organization|incorporation|formation|jurisdiction)\b", line, re.I))
                        )
                    ):
                        head.append(line)
                        continue
                    if len(values) == 1 and re.fullmatch(r"[_=\-—–*.\s]{3,}", values[0]):
                        continue
                    if len(values) == 1 and re.fullmatch(
                        r"\d+\s+other\s+(?:[\w.-]+\s+){0,4}subsidiaries\*?",
                        values[0],
                        re.I,
                    ):
                        preamble_notes.append(line)
                        continue
                    if re.search(r"\bexhibit\s*(?:21(?:\.1)?|8(?:\.1)?)\b", line, re.I) or (
                        len(values) == 1
                        and re.match(
                            r"^(?:at\s+[a-z]+\s+\d{1,2},\s*\d{4}|location\*?|this list includes\b)",
                            values[0],
                            re.I,
                        )
                    ):
                        continue
                    if _is_footnote_legend_row(values):
                        preamble_notes.append(line)
                        continue

                    header = " ".join(head).replace(" | ", " ")
                    segment = bool(re.search("business segment", header, re.I))
                    voting = bool(re.search(r"percentage of\s*voting", header, re.I))
                    parent_col = bool(re.search(r"subsidiary or joint venture of", header, re.I))
                    ownership_col = bool(re.search(r"percentage\s*ownership", header, re.I))
                    direct_own_col = not ownership_col and direct_own_col_active
                    inline_match = _INLINE_ROW_RE.match(values[0]) if len(values) == 1 else None

                    name = values[0]
                    name_cell_obj = cells[0]
                    name_grid_col_override: Optional[int] = None
                    extras: dict[str, Any] = {"exhibit": exhibit, "document_part": part, "raw_name": name}
                    extra_fields: list[tuple[str, Any, int, str, bool]] = []
                    place_val = ""
                    place_offset = 1
                    place_grid_col: Optional[int] = None

                    if inline_match:
                        name = _clean(inline_match.group(1))
                        place_val = _clean(inline_match.group(2))
                        place_offset = 0
                    elif col_roles and subrow is None:
                        by_role: dict[str, tuple[int, str]] = {}
                        for c_idx, c_txt, _, _ in tables_map[tid]["rows"][r]:
                            c_clean = _clean(c_txt)
                            if not c_clean:
                                continue
                            role = next(
                                (rl for s_c, e_c, rl, _ in col_roles if s_c <= c_idx < e_c),
                                "other",
                            )
                            if role not in by_role:
                                by_role[role] = (c_idx, c_clean)
                        if "name" not in by_role or "place" not in by_role:
                            raise ValueError(f"Nonstandard multi-column row at {tid} r{r}: {line}")
                        if "percentage_ownership" in by_role and by_role["percentage_ownership"][1].casefold() == "publicly held":
                            continue
                        if "direct_ownership" in by_role and by_role["direct_ownership"][1].casefold() == "publicly held":
                            continue
                        name_grid_col_override, name = by_role["name"]
                        extras["raw_name"] = name
                        # Locate matching lxml cell for superscript/indent inspection
                        nonempty_grid = [c for c in tables_map[tid]["rows"][r] if _clean(c[1])]
                        for pos_idx, g_cell in enumerate(nonempty_grid):
                            if g_cell[0] == name_grid_col_override and pos_idx < len(cells):
                                name_cell_obj = cells[pos_idx]
                                break
                        place_grid_col, place_val = by_role["place"]
                        if "segment" in by_role:
                            extras["business_segment"] = by_role["segment"][1]
                        if "parent" in by_role:
                            extras["immediate_parent"] = by_role["parent"][1]
                        if "percentage_ownership" in by_role:
                            extras["disclosed_ownership"] = by_role["percentage_ownership"][1]
                        if "direct_ownership" in by_role:
                            o_col, o_txt = by_role["direct_ownership"]
                            o_clean = o_txt.strip().rstrip("%").strip()
                            if o_clean not in {"—", "-", "N/A", ""}:
                                try:
                                    o_pct = Decimal(o_clean)
                                    if not 0 <= o_pct <= 100:
                                        raise ValueError("Invalid ownership percentage")
                                    raw_o = o_txt if "%" in o_txt else f"{o_clean}%"
                                    extra_fields.append(("ownership_percentage", float(o_pct / 100), o_col, raw_o, True))
                                except InvalidOperation as exc:
                                    raise ValueError(f"Invalid ownership percentage: {o_txt!r}") from exc
                        if "voting" in by_role:
                            v_col, v_txt = by_role["voting"]
                            v_clean = v_txt.strip().rstrip("%").strip()
                            if v_clean not in {"—", "-", "N/A", ""}:
                                pct = Decimal(v_clean)
                                if not 0 <= pct <= 100:
                                    raise ValueError("Invalid voting percentage")
                                v_hdr = next((ht for _, _, rl, ht in col_roles if rl == "voting"), header)
                                if "immediate" in v_hdr.lower() or "immediate" in header.lower():
                                    extras["immediate_parent_vote_percentage"] = float(pct / 100)
                                else:
                                    raw_v = v_txt if "%" in v_txt else f"{v_clean}%"
                                    extra_fields.append(("vote_percentage", float(pct / 100), v_col, raw_v, True))
                        if "omitted_us" in by_role and by_role["omitted_us"][1] not in {"—", "-", "N/A"}:
                            extras["omitted_us_subsidiaries"] = int(by_role["omitted_us"][1])
                        if "omitted_foreign" in by_role and by_role["omitted_foreign"][1] not in {"—", "-", "N/A"}:
                            extras["omitted_foreign_subsidiaries"] = int(by_role["omitted_foreign"][1])
                        if "dba" in by_role and by_role["dba"][1] not in {"—", "-", "N/A"}:
                            extras["doing_business_as"] = by_role["dba"][1]
                    else:
                        place_col = 2 if segment else 1
                        expected_cols = 3 if (segment or voting or parent_col or ownership_col or direct_own_col) else 2
                        if len(values) != expected_cols and not (
                            (voting or direct_own_col) and len(values) == 4 and values[-1] == "%"
                        ):
                            raise ValueError(f"Nonstandard row requires review: {tid} r{r}: {line}")
                        if (ownership_col or direct_own_col) and values[2].casefold() == "publicly held":
                            continue
                        place_val = values[place_col]
                        place_offset = place_col
                        if segment:
                            extras["business_segment"] = values[1]
                        if parent_col:
                            extras["immediate_parent"] = values[2]
                        if ownership_col:
                            raw_cell0 = name_cell_obj.text_content()
                            lead_nbsp = len(raw_cell0) - len(raw_cell0.lstrip("\xa0 "))
                            if lead_nbsp:
                                extras["disclosed_indent_spaces"] = lead_nbsp
                            extras["disclosed_ownership"] = values[2]
                        if direct_own_col:
                            o_raw = values[2].strip()
                            pct = Decimal(o_raw.rstrip("%").strip())
                            if not 0 <= pct <= 100:
                                raise ValueError("Invalid ownership percentage")
                            printed_o = o_raw if "%" in o_raw else f"{o_raw}%"
                            extra_fields.append(("ownership_percentage", float(pct / 100), 2, printed_o, False))
                        if voting:
                            v_raw = values[2].strip()
                            pct = Decimal(v_raw.rstrip("%").strip())
                            if not 0 <= pct <= 100:
                                raise ValueError("Invalid voting percentage")
                            if "immediate" in header.lower():
                                extras["immediate_parent_vote_percentage"] = float(pct / 100)
                            else:
                                printed_v = v_raw if "%" in v_raw else f"{v_raw}%"
                                extra_fields.append(("vote_percentage", float(pct / 100), 2, printed_v, False))

                    # Inspect indent & superscript footnote markers on the entity cell
                    if isinstance(name_cell_obj, _SyntheticCell):
                        cell_style = name_cell_obj.style
                        sup_marks = name_cell_obj.sup_digits
                    else:
                        cell_style = lxml_html.tostring(name_cell_obj, encoding="unicode")
                        sup_marks = _extract_sup_digits_lxml(name_cell_obj)

                    if indent := re.search(r"padding-left:\s*(\d+(?:\.\d+)?(?:pt|px))", cell_style):
                        extras["disclosed_indent"] = indent.group(1)
                    for mark in sup_marks:
                        bracket_sfx = f"[{mark}]"
                        if name.endswith(bracket_sfx):
                            name = name[: -len(bracket_sfx)].rstrip()
                            extras["footnote_marker"] = mark
                            break
                        if name.endswith(mark):
                            name = name[: -len(mark)].rstrip()
                            extras["footnote_marker"] = mark
                            break

                    if omitted and (m_om := re.search(r"\s+\((\d+)\)$", name)):
                        extras["omitted_direct_subsidiaries"] = int(m_om.group(1))
                        name = name[: m_om.start()]
                    elif not omitted and "footnote_marker" not in extras and (
                        m_fn := re.search(r"\s+\((\d+|[a-z])\)$", name)
                    ):
                        pat = (
                            rf"(?:^|\s)(?:\({re.escape(m_fn.group(1))}\)|"
                            rf"\[{re.escape(m_fn.group(1))}\]|{re.escape(m_fn.group(1))}\.)\s*[A-Za-z0-9]"
                        )
                        if re.search(pat, all_notes):
                            extras["footnote_marker"] = m_fn.group(1)
                            name = name[: m_fn.start()].rstrip()
                    elif "footnote_marker" not in extras and (m_ast := re.search(r"\s*(\*+)$", name)):
                        if re.search(r"(?:^|\s)\*+\s*[A-Za-z0-9]", all_notes):
                            extras["footnote_marker"] = m_ast.group(1)
                            name = name[: m_ast.start()].rstrip()

                    nonempty_row = [c for c in tables_map[tid]["rows"][r] if _clean(c[1])]
                    if not records:
                        reg_names = _registrant_self_names([*head, *preamble_notes, notes])
                        if any(_compact(name).rstrip(".") == _compact(rn).rstrip(".") for rn in reg_names):
                            if len(nonempty_row) >= 2:
                                name_grid_cols.add(nonempty_row[0][0])
                                place_grid_cols.add(nonempty_row[-1][0])
                            continue

                    cur_name_gcol = (
                        name_grid_col_override
                        if name_grid_col_override is not None
                        else (nonempty_row[0][0] if nonempty_row else 0)
                    )
                    cur_place_gcol = (
                        place_grid_col
                        if place_grid_col is not None
                        else (nonempty_row[place_offset][0] if place_offset < len(nonempty_row) else 0)
                    )
                    name_grid_cols.add(cur_name_gcol)
                    if cur_place_gcol:
                        place_grid_cols.add(cur_place_gcol)
                    is_indented_tree = len(name_grid_cols) >= 2 and len(place_grid_cols) == 1 and cur_name_gcol > 0

                    name_col_arg = cur_name_gcol if name_grid_col_override is not None else 0
                    name_is_direct = name_grid_col_override is not None

                    fields: list[tuple[str, Any, int, str, bool]] = [
                        (
                            "registration_place",
                            place_val,
                            place_grid_col if place_grid_col is not None else place_offset,
                            place_val,
                            place_grid_col is not None,
                        )
                    ]
                    if m_int := _INTEREST_PCT_RE.search(name):
                        name = name[: m_int.start()]
                        fields.append((
                            "ownership_percentage",
                            float(Decimal(m_int.group(1)) / 100),
                            name_col_arg,
                            m_int.group(1) + "%",
                            name_is_direct,
                        ))
                    elif paren_ownership and (m_pp := _PAREN_PCT_RE.search(name)):
                        name = name[: m_pp.start()]
                        fields.append((
                            "ownership_percentage",
                            float(Decimal(m_pp.group(1)) / 100),
                            name_col_arg,
                            m_pp.group(1) + "%",
                            name_is_direct,
                        ))
                    fields.extend(extra_fields)
                    if whole_vote:
                        fields.append(("vote_percentage", 1.0, name_col_arg, "100%", name_is_direct))
                        extras["vote_basis"] = whole_vote.group().strip()
                    if consolidated:
                        fields.append(("is_consolidated", True, name_col_arg, consolidated.group().strip(), name_is_direct))
                        extras["consolidation_basis"] = consolidated.group().strip()

                    if not name:
                        raise ValueError(f"Duplicate or empty subsidiary at {tid} r{r}: {name} | {place_val}")
                    if (name, place_val) in seen:
                        if is_indented_tree and not extra_fields:
                            continue
                        raise ValueError(f"Duplicate or empty subsidiary at {tid} r{r}: {name} | {place_val}")
                    seen.add((name, place_val))
                    table_contributed = True

                    eff_row = (r * 1000 + subrow) if subrow is not None else r
                    raw_name_cell_txt = _clean(name_cell_obj.text_content()) or name
                    # Always register col-0 entity anchor for cross-row entity verification
                    col0_ref = local_reg.register(
                        "html_cell",
                        text=raw_name_cell_txt,
                        dom_id=f"{tid}#r{eff_row}c0",
                        row=eff_row,
                        col=0,
                        table_id=tid,
                        source_sha256=ex_sha,
                        source_role="subsidiary_exhibit",
                        source_title=ex_title,
                        document_uid=ex_doc_uid,
                        ref_id_prefix="ex21",
                    )

                    for metric, value, offset_or_col, printed, is_direct_col in fields:
                        if metric == "vote_percentage" and whole_vote and printed == "100%":
                            if whole_vote_ref_id is None:
                                w_ref = local_reg.register(
                                    "html_text",
                                    text=whole_vote.group().strip(),
                                    dom_id=f"{tid}#note_vote",
                                    table_id=tid,
                                    source_sha256=ex_sha,
                                    source_role="subsidiary_exhibit",
                                    source_title=ex_title,
                                    document_uid=ex_doc_uid,
                                    ref_id_prefix="ex21",
                                )
                                whole_vote_ref_id = w_ref.ref_id
                            target_ref_id = whole_vote_ref_id
                        elif metric == "is_consolidated" and consolidated:
                            if consolidated_ref_id is None:
                                c_ref = local_reg.register(
                                    "html_text",
                                    text=consolidated.group().strip(),
                                    dom_id=f"{tid}#note_consolidated",
                                    table_id=tid,
                                    source_sha256=ex_sha,
                                    source_role="subsidiary_exhibit",
                                    source_title=ex_title,
                                    document_uid=ex_doc_uid,
                                    ref_id_prefix="ex21",
                                )
                                consolidated_ref_id = c_ref.ref_id
                            target_ref_id = consolidated_ref_id
                        else:
                            if is_direct_col:
                                col = offset_or_col
                                cell_text = next(
                                    (_clean(c[1]) for c in tables_map[tid]["rows"][r] if c[0] == col and _clean(c[1])),
                                    printed,
                                )
                            else:
                                col = nonempty_row[offset_or_col][0] if offset_or_col < len(nonempty_row) else offset_or_col
                                if subrow is not None and offset_or_col < len(values):
                                    cell_text = values[offset_or_col]
                                elif offset_or_col < len(nonempty_row):
                                    cell_text = _clean(nonempty_row[offset_or_col][1])
                                else:
                                    cell_text = printed

                            if col == 0 and cell_text == raw_name_cell_txt:
                                target_ref_id = col0_ref.ref_id
                            else:
                                v_ref = local_reg.register(
                                    "html_cell",
                                    text=cell_text,
                                    dom_id=f"{tid}#r{eff_row}c{col}",
                                    row=eff_row,
                                    col=col,
                                    table_id=tid,
                                    source_sha256=ex_sha,
                                    source_role="subsidiary_exhibit",
                                    source_title=ex_title,
                                    document_uid=ex_doc_uid,
                                    ref_id_prefix="ex21",
                                )
                                target_ref_id = v_ref.ref_id

                        records.append({
                            "ref_id": target_ref_id,
                            "graph": "supply",
                            "section": "subsidiaries",
                            "entity": name,
                            "metric": metric,
                            "period_start": "",
                            "period_type": "POINT",
                            "period_end": report_period_end,
                            "value": value,
                            "unit": "ratio" if metric.endswith("_percentage") else "",
                            "currency": "",
                            "raw_value": printed,
                            "table_id": tid,
                            "table_role": "subsidiary_exhibit",
                            "extra": dict(extras),
                        })

                if table_contributed:
                    addresses.append(tid)
                elif not started and head:
                    preamble_notes.extend(head)
                    head = []

        if preamble_notes and not notes:
            notes = " ".join(preamble_notes)
        if not records:
            return Exhibit21ParseResult(
                status="parse_error",
                exhibit=exhibit,
                facts=[],
                evidence_refs=[],
                table_ids=[],
                notes=notes,
                error="No subsidiary header or data rows parsed",
            )

        name_places: dict[str, list[str]] = {}
        for nm_s, pl_s in seen:
            name_places.setdefault(nm_s, []).append(pl_s)

        # Group emitted facts per (entity, row_jurisdiction) so duplicate entity names across distinct
        # jurisdictions stamp extra["jurisdiction"] consistently across all metrics of that row.
        current_place_by_idx: dict[int, str] = {}
        last_place_for_name: dict[str, str] = {}
        for idx_rec, rec in enumerate(records):
            if rec["metric"] == "registration_place":
                last_place_for_name[rec["entity"]] = str(rec["value"])
            current_place_by_idx[idx_rec] = last_place_for_name.get(rec["entity"], "")

        for idx_rec, rec in enumerate(records):
            ent_nm = rec["entity"]
            if len(name_places.get(ent_nm, ())) > 1:
                jur_val = current_place_by_idx.get(idx_rec, "")
                if jur_val:
                    rec["extra"]["jurisdiction"] = jur_val

    except ExhibitIncorporatedByReference as exc:
        return Exhibit21ParseResult(
            status="incorporated_by_reference",
            exhibit=exhibit,
            facts=[],
            evidence_refs=[],
            table_ids=[],
            notes=str(exc),
        )
    except Exception as exc:
        return Exhibit21ParseResult(
            status="parse_error",
            exhibit=exhibit,
            facts=[],
            evidence_refs=[],
            table_ids=[],
            notes=notes,
            error=str(exc),
        )

    if registry is not None:
        remap = registry.merge_from(local_reg)
        if remap:
            for rec in records:
                old_rid = rec.get("ref_id")
                if old_rid in remap:
                    rec["ref_id"] = remap[old_rid]
        out_refs = [
            registry.get(rid).to_dict()  # type: ignore[union-attr]
            for rid in dict.fromkeys(r["ref_id"] for r in records)
            if registry.get(rid) is not None
        ]
        # Include col-0 entity anchors registered in local_reg as well
        all_merged_ids = [remap.get(r.ref_id, r.ref_id) for r in local_reg.list_refs()]
        out_refs = [
            registry.get(rid).to_dict()  # type: ignore[union-attr]
            for rid in dict.fromkeys(all_merged_ids)
            if registry.get(rid) is not None
        ]
    else:
        out_refs = [r.to_dict() for r in local_reg.list_refs()]

    return Exhibit21ParseResult(
        status="extracted",
        exhibit=exhibit,
        facts=records,
        evidence_refs=out_refs,
        table_ids=addresses,
        notes=notes,
        error=None,
    )

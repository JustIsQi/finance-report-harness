"""Read-only PDF inspection, layout-aware table grid reconstruction, and vision crop rendering."""
from __future__ import annotations

import base64
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import math
from pathlib import Path
import re
from statistics import median
import time
from typing import Any, Mapping, Optional, Sequence
import unicodedata

try:
    import pymupdf
except ImportError:  # pragma: no cover
    import fitz as pymupdf  # type: ignore[no-redef]

try:
    import pdfplumber
except ImportError:  # pragma: no cover
    pdfplumber = None  # type: ignore[assignment]

from finance_report_harness.doc_tools._safe_regex import (
    DEFAULT_SEARCH_TIMEOUT_SECONDS,
    compile_safe_search_pattern,
)
from finance_report_harness.doc_tools.evidence_registry import EvidenceRegistry
from finance_report_harness.doc_tools.source_role import (
    _ACCOUNT_SUBTABLE_RE,
    _BROAD_CHAPTER_WRAPPER_RE,
    _PARENT_NOTES_START_RE,
    _PARENT_SUPPLY_NOTE_RE,
    classify_block_source_role,
)
from finance_report_harness.period_evidence import _WALK_SKIP_KEYS
from finance_report_harness.report_periods import context_from, fact_window, window

_MIN_CROP_DPI = 72
_MAX_CROP_DPI = 300
_MIN_CROP_DIM = 256
_MAX_CROP_DIM = 2000

_NUMERIC_TOKEN_RE = re.compile(
    r"^(?:[$¥￥€£+-]?\(\s*\d[\d,]*(?:\.\d+)?\s*%?\s*\)|[$¥￥€£+-]?\d[\d,]*(?:\.\d+)?[%％]?)$"
)
_HEADING_PATTERNS: tuple[tuple[int, re.Pattern[str]], ...] = (
    (1, re.compile(r"^(?:第[一二三四五六七八九十百\d]+[节節章]\s*.+|PART\s+[IVX]+\b.*)", re.I)),
    (2, re.compile(r"^(?:[一二三四五六七八九十]+、\s*.+|ITEM\s+\d+[A-Z]?\.?\s*.+)", re.I)),
    (3, re.compile(r"^(?:[（(][一二三四五六七八九十]+[)）]\s*.+|Note\s+\d+\b.*)", re.I)),
    (
        2,
        re.compile(
            r"^(?:重要提示|募集资金使用情况|主要控股参股公司|前五名客户|前五名供应商|产能情况|在建工程|"
            r"(?:Unaudited\s+)?(?:Interim\s+)?(?:Condensed\s+)?Consolidated\s+Statements?\s+of\b.*|"
            r"Segment\s+Information\b.*)$",
            re.I,
        ),
    ),
)


def _is_numeric_token(text: str) -> bool:
    s = str(text or "").strip()
    if not s or not re.search(r"\d", s):
        return False
    return bool(_NUMERIC_TOKEN_RE.fullmatch(s))


def _round_bbox(bbox: Sequence[float]) -> list[float]:
    return [round(float(bbox[0]), 2), round(float(bbox[1]), 2), round(float(bbox[2]), 2), round(float(bbox[3]), 2)]


_SUPERSCRIPT_DIGIT_RE = re.compile(r"^[1-9]\d?$")
_SUP_PREV_BLOCK_RE = re.compile(r"[.,\-/+=$¥￥€£]$")
_SUP_NEXT_BLOCK_RE = re.compile(r"^[.,%％]")
_SUP_PREV_ADJ_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff)）\]」』\"'”]$")
_SUP_NEXT_ADJ_RE = re.compile(r"^[A-Za-z0-9\u4e00-\u9fff(（\[「『]")


def _span_baseline_y(span: dict[str, Any]) -> Optional[float]:
    origin = span.get("origin")
    if isinstance(origin, (list, tuple)) and len(origin) >= 2:
        try:
            return float(origin[1])
        except (TypeError, ValueError):
            pass
    bbox = span.get("bbox")
    if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
        try:
            return float(bbox[3])
        except (TypeError, ValueError):
            pass
    return None


def _is_superscript_footnote_span(
    span: dict[str, Any],
    prev_span: Optional[dict[str, Any]],
    next_span: Optional[dict[str, Any]],
) -> bool:
    """Detect a 1–2 digit superscript footnote marker span so it is not glued onto an adjacent number."""
    txt = str(span.get("text") or "").strip()
    if not _SUPERSCRIPT_DIGIT_RE.fullmatch(txt):
        return False
    neighbors = [nb for nb in (prev_span, next_span) if nb is not None]
    if not neighbors:
        return False

    prev_txt = str(prev_span.get("text") or "").rstrip() if prev_span is not None else ""
    next_txt = str(next_span.get("text") or "").lstrip() if next_span is not None else ""
    if prev_txt and _SUP_PREV_BLOCK_RE.search(prev_txt):
        return False
    if next_txt and _SUP_NEXT_BLOCK_RE.match(next_txt):
        return False
    if not ((prev_txt and _SUP_PREV_ADJ_RE.search(prev_txt)) or (next_txt and _SUP_NEXT_ADJ_RE.match(next_txt))):
        return False

    sp_size = float(span.get("size") or 0.0)
    sp_flags = int(span.get("flags") or 0)
    nb_sizes = [float(nb.get("size") or 0.0) for nb in neighbors if float(nb.get("size") or 0.0) > 0]
    ref_size = max(nb_sizes) if nb_sizes else 0.0

    sp_y = _span_baseline_y(span)
    sp_bbox = span.get("bbox")
    is_elevated = False
    for nb in neighbors:
        nb_y = _span_baseline_y(nb)
        if sp_y is not None and nb_y is not None and (nb_y - sp_y) >= max(0.8, 0.08 * ref_size):
            is_elevated = True
            break
        nb_bbox = nb.get("bbox")
        if (
            isinstance(sp_bbox, (list, tuple))
            and len(sp_bbox) >= 4
            and isinstance(nb_bbox, (list, tuple))
            and len(nb_bbox) >= 4
            and float(sp_bbox[1]) < float(nb_bbox[1])
            and float(sp_bbox[3]) <= float(nb_bbox[3]) - max(0.8, 0.12 * ref_size)
        ):
            is_elevated = True
            break

    is_small_elevated = bool(ref_size > 0 and sp_size > 0 and sp_size < 0.76 * ref_size and is_elevated)
    is_flag_sup = bool(sp_flags & 1) and (ref_size == 0 or sp_size <= 0.92 * ref_size or is_elevated)

    # Between two digits, require strict small+elevated geometry so ordinary numbers stay untouched
    if prev_txt and prev_txt[-1].isdigit() and next_txt and next_txt[0].isdigit():
        return is_small_elevated
    return is_flag_sup or is_small_elevated


def _join_line_spans(spans: Sequence[dict[str, Any]]) -> str:
    """Join PyMuPDF line spans, separating superscript footnote digits from adjacent text/numbers."""
    non_empty = [sp for sp in spans if str(sp.get("text") or "") != ""]
    if not non_empty:
        return ""
    pieces: list[str] = []
    for idx, sp in enumerate(non_empty):
        prev_sp = non_empty[idx - 1] if idx > 0 else None
        next_sp = non_empty[idx + 1] if idx + 1 < len(non_empty) else None
        raw_t = str(sp.get("text") or "")
        if _is_superscript_footnote_span(sp, prev_sp, next_sp):
            pieces.append(f" [注{raw_t.strip()}] ")
        else:
            pieces.append(raw_t)
    return re.sub(r"\s+", " ", "".join(pieces)).strip()


def _extract_page_lines(pg: Any) -> list[dict[str, Any]]:
    """Extract sorted visual text lines with bbox and max font size from a PyMuPDF page."""
    raw = pg.get_text("dict")
    lines: list[dict[str, Any]] = []
    for block in raw.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            if not spans:
                continue
            text = _join_line_spans(spans)
            if not text:
                continue
            bbox = line.get("bbox")
            if not bbox or len(bbox) != 4:
                continue
            max_size = max((float(sp.get("size") or 0.0) for sp in spans), default=0.0)
            lines.append({
                "text": text,
                "bbox": _round_bbox(bbox),
                "font_size": round(max_size, 2),
            })
    lines.sort(key=lambda ln: (round(ln["bbox"][1], 1), round(ln["bbox"][0], 1)))
    for idx, ln in enumerate(lines, start=1):
        ln["line_no"] = idx
    return lines


def pdf_outline(pdf_path: Path | str) -> list[dict[str, Any]]:
    """Return PDF TOC bookmarks or heuristic section headings, including `page_count`."""
    path = Path(pdf_path)
    with pymupdf.open(str(path)) as doc:
        page_count = doc.page_count
        if page_count == 0:
            return []

        toc = doc.get_toc(simple=True)
        if toc:
            return [
                {
                    "level": int(level),
                    "title": str(title).strip(),
                    "page": max(1, min(int(page_num), page_count)),
                    "source": "toc",
                    "page_count": page_count,
                }
                for level, title, page_num in toc
                if str(title).strip()
            ]

        scan_limit = min(page_count, 150)
        all_font_sizes: list[float] = []
        page_lines_cache: list[tuple[int, list[dict[str, Any]]]] = []
        for p_idx in range(scan_limit):
            lines = _extract_page_lines(doc[p_idx])
            page_lines_cache.append((p_idx + 1, lines))
            for ln in lines:
                if ln["font_size"] > 0:
                    all_font_sizes.append(ln["font_size"])
        body_size = median(all_font_sizes) if all_font_sizes else 10.0

        outline: list[dict[str, Any]] = []
        seen: set[tuple[int, str]] = set()
        for page_num, lines in page_lines_cache:
            for ln in lines:
                if len(outline) >= 200:
                    break
                text = ln["text"]
                if len(text) < 2 or len(text) > 120:
                    continue
                if _is_numeric_token(text):
                    continue
                matched_level: Optional[int] = None
                for lvl, pat in _HEADING_PATTERNS:
                    if pat.match(text):
                        matched_level = lvl
                        break
                if matched_level is None and ln["font_size"] >= max(body_size * 1.25, body_size + 2.0):
                    if len(text) >= 3:
                        matched_level = 1 if ln["font_size"] >= body_size * 1.5 else 2
                if matched_level is not None:
                    key = (page_num, text)
                    if key not in seen:
                        seen.add(key)
                        outline.append({
                            "level": matched_level,
                            "title": text,
                            "page": page_num,
                            "source": "heuristic",
                            "page_count": page_count,
                        })
            if len(outline) >= 200:
                break

        if not outline:
            return [{
                "level": 0,
                "title": "",
                "page": 1,
                "source": "empty",
                "page_count": page_count,
            }]
        return outline


def search_pdf(
    pdf_path: Path | str,
    query: str,
    *,
    mode: str = "literal",
    max_hits: int = 30,
    timeout_seconds: float = DEFAULT_SEARCH_TIMEOUT_SECONDS,
) -> list[dict[str, Any]]:
    """Search PDF native text lines using literal or ReDoS-guarded regex mode."""
    if not query:
        return []
    pattern = compile_safe_search_pattern(query, mode=mode, flags=re.I)
    deadline = time.monotonic() + max(0.1, float(timeout_seconds))

    path = Path(pdf_path)
    hits: list[dict[str, Any]] = []
    with pymupdf.open(str(path)) as doc:
        for p_idx in range(doc.page_count):
            if len(hits) >= max_hits or time.monotonic() >= deadline:
                break
            lines = _extract_page_lines(doc[p_idx])
            for ln in lines:
                if time.monotonic() >= deadline:
                    break
                m = pattern.search(ln["text"])
                if not m:
                    continue
                start = max(0, m.start() - 60)
                end = min(len(ln["text"]), m.end() + 100)
                hits.append({
                    "page": p_idx + 1,
                    "line_no": ln["line_no"],
                    "bbox": ln["bbox"],
                    "snippet": ln["text"][start:end],
                })
                if len(hits) >= max_hits:
                    break
    return hits


_PDF_RUNNING_PAGE_HEADER_RE = re.compile(
    r"^(?:[-–—]?\s*\d{1,4}\s*[-–—]?|"
    r"第\s*\d+\s*页(?:\s*/\s*共\s*\d+\s*页)?|page\s+\d+\s+of\s+\d+|\d+\s*/\s*\d+|"
    r".{0,40}(?:年度报告|半年度报告|annual report|interim report|quarterly report)(?:\s*(?:全文|摘要|正文))?)$",
    re.I,
)
_PDF_PURE_UNIT_OR_PERIOD_BANNER_RE = re.compile(
    r"^(?:[（(]?\s*(?:单位|單位|币种|幣種|货币|貨幣|unit|currency|"
    r"(?:amounts?|dollars?)\s+in|in\s+(?:millions|thousands|billions)|"
    r"(?:hk|us|rmb|cny)\s*\$?\s*[mkb]?)[\s:：,，].{0,55}[)）]?|"
    r"[（(]?\s*(?:单位|單位|币种|幣種|货币|貨幣)\s*[:：]\s*\S.{0,35}[)）]?|"
    r"(?:人民币|人民幣|港元|港幣|美元)(?:百万元|百萬|千元|萬元|万元|亿元|億元|元)?|"
    r"(?:千美元|千港元|百萬港元|百万元|千元|萬元|万元)|"
    r"[√□✓☑☒]\s*适\s*用.{0,20}|截至.{2,28}止.{1,14}|"
    r"(?:for\s+the\s+)?(?:three|six|nine|twelve)?\s*(?:months?|years?)\s+ended\b.{0,55}|"
    r"20\d{2}\s*年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?)?(?:\s*[及至\-~]\s*20\d{2}\s*年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?)?)?|"
    r"\(?\s*unaudited\s*\)?|[（(]?\s*(?:未经审[计核]|未經審[計核])\s*[)）]?)$",
    re.I,
)
_PDF_SHORT_INDEX_MARKER_RE = re.compile(
    r"^(?:[（(]?[一二三四五六七八九十\d]+[)）、.．]?|[（(]?[ivxIVXa-zA-Z][)）.．]|[①-⑩]|附[注註]\s*\d+|note\s+\d+)$",
    re.I,
)
_PDF_TABLE_LEAD_CAPTION_RE = re.compile(r"(?:如下|下文|follows|below)[:：]$", re.I)
_PDF_BARE_COLUMN_HEADER_TOKENS = frozenset({
    "生产量", "销售量", "库存量", "分地区", "分行业", "分产品", "销售模式",
    "营业收入", "营业成本", "毛利率", "本期金额", "上年同期", "上年同期金额",
    "主要产品", "单位", "总额", "總額", "项目", "項目", "附注", "附註",
})
_PDF_CONTINUATION_CAPTION_RE = re.compile(r"^(?:续表|續表|\(?continued\)?)\b", re.I)
_PDF_FOOTNOTE_PREFIX_RE = re.compile(
    r"^(?:注\s*\d*[:：]|附注[:：]?$|備注[:：]|备注[:：]|说明[:：]|notes?[:：]|source[:：]|"
    r"(?:单位|單位|币种|幣種|货币|貨幣)[:：]|unit[:：])",
    re.I,
)
_PDF_NUMBERED_HEADING_RE = re.compile(
    r"^(?:[（(]?[一二三四五六七八九十]+[)）、．.]\s*\S|"
    r"(?!20\d{2}\b|\d{4}\b)\d+(?:\.\d+)*[、．.]\s*[^\d\s]|"
    r"note\s+\d+\b|item\s+\d+[a-z]?\b|exhibit\s+\d+|ex[- ]?\d+|"
    r"第[一二三四五六七八九十\d]+[节章部分]\s*\S)",
    re.I,
)
_PDF_TOP_NOTE_RESET_RE = re.compile(r"^(?:[一二三四五六七八九十]+[、.．]|note\s+\d+|item\s+\d+)", re.I)
_PDF_HEADING_SUFFIX_RE = re.compile(
    r"(?:情况|情況|明细|明細|分析|分析表|表|注释|注釋|说明|說明|构成|構成|分布|分佈|"
    r"概览|概覽|摘要|概要|简介|簡介|资料|資料|变动|變動|用途|"
    r"股东|股東|客户|客戶|供应商|供應商|子公司|附属公司|附屬公司|关联方|關聯方|关联交易|關連交易|"
    r"分部|产能|產能|在建工程|分产品|分產品|分行业|分行業|分地区|分地區|分销售模式|分銷售模式|"
    r"statement|operations|income|balance sheet|notes|summary|report|information|schedule|"
    r"overview|analysis|highlights|discussion|segments?|subsidiaries|shareholders|customers|suppliers)$",
    re.I,
)
_PDF_INLINE_QTY_UNIT_RE = re.compile(r"\d[\d,.\s]*(?:元|万元|萬元|亿元|億元|千元|百万元|百萬|%|％|股|吨|噸)")
_PDF_UNIT_STRIP_RE = re.compile(r"[（(]\s*(?:单位|單位|unit|货币|幣種|in\s+millions|in\s+thousands)[^()（）]{0,40}[)）]", re.I)


def _join_pdf_row_words(row_words: Sequence[tuple[Any, ...]]) -> str:
    parts: list[str] = []
    for idx, w in enumerate(row_words):
        tok = str(w[4] or "").strip()
        if not tok:
            continue
        if idx > 0 and parts:
            prev_w = row_words[idx - 1]
            dx = float(w[0]) - float(prev_w[2])
            if dx > 2.0 or (parts[-1][-1].isascii() and tok[0].isascii()):
                parts.append(" ")
        parts.append(tok)
    return "".join(parts).strip()


def _is_standalone_pdf_heading_text(text: str) -> bool:
    s = unicodedata.normalize("NFKC", str(text or "")).strip()
    if not s or len(s) < 2 or len(s) > 95:
        return False
    if _PDF_CONTINUATION_CAPTION_RE.search(s) or _PDF_FOOTNOTE_PREFIX_RE.search(s):
        return False
    if _PDF_RUNNING_PAGE_HEADER_RE.search(s) or _PDF_PURE_UNIT_OR_PERIOD_BANNER_RE.match(s):
        return False
    if re.search(r"^(?:[-•·)）、，,。]|[a-z])", s):
        return False
    if _PARENT_NOTES_START_RE.search(s):
        return True
    cleaned = _PDF_UNIT_STRIP_RE.sub("", s).strip()
    if not cleaned or cleaned in _PDF_BARE_COLUMN_HEADER_TOKENS:
        return False
    if cleaned.endswith(("比上", "较上年同", "成本构成项", "out below.", "follows:", "如下:")):
        return False
    if _PDF_INLINE_QTY_UNIT_RE.search(cleaned):
        return False
    is_num_head = bool(_PDF_NUMBERED_HEADING_RE.match(cleaned))
    if not is_num_head and re.search(r"[:：]\s*\S.{8,}", cleaned):
        return False
    if re.search(r"[。；;]", cleaned):
        return False
    if not is_num_head and len(cleaned) > 28 and re.search(r"[，,]", cleaned):
        return False
    tokens = cleaned.split()
    non_index_tokens = tokens[1:] if (is_num_head and len(tokens) >= 2) else tokens
    num_data_toks = sum(
        1 for tok in non_index_tokens if _is_numeric_token(tok) and not _is_year_like_header_token(tok)
    )
    if num_data_toks >= 1:
        return False
    if is_num_head:
        return not bool(re.match(r"^\d+\s*年", cleaned))
    if len(cleaned) <= 45 and _PDF_HEADING_SUFFIX_RE.search(cleaned):
        return True
    if len(cleaned) <= 40:
        cls = classify_block_source_role(title=cleaned)
        if cls.source_role in {
            "statement_total_only",
            "parent_statement",
            "financial_summary",
            "financial_restatement",
            "mixed_summary",
            "exhibit",
            "subsidiary_exhibit",
            "company_profile",
            "cip_detail",
        }:
            return True
    return False


def _line_has_horizontal_column_peers(
    ln: Mapping[str, Any],
    all_lines: Sequence[Mapping[str, Any]],
    *,
    allow_numbered_two_col: bool = False,
) -> bool:
    """Detect whether a PDF text span shares its horizontal row band with sibling table-column headers."""
    lb = ln.get("bbox")
    if not lb or len(lb) < 4:
        return False
    x0, y0, x1, y1 = float(lb[0]), float(lb[1]), float(lb[2]), float(lb[3])
    h = max(1.0, y1 - y0)
    txt = unicodedata.normalize("NFKC", str(ln.get("text") or "")).strip()
    cleaned = _PDF_UNIT_STRIP_RE.sub("", txt).strip()
    ln_is_short_idx = bool(_PDF_SHORT_INDEX_MARKER_RE.match(cleaned) and (x1 - x0) <= 65.0)
    non_index_peers = 0
    for o in all_lines:
        if o is ln:
            continue
        ob = o.get("bbox")
        if not ob or len(ob) < 4:
            continue
        ox0, oy0, ox1, oy1 = float(ob[0]), float(ob[1]), float(ob[2]), float(ob[3])
        oh = max(1.0, oy1 - oy0)
        if min(y1, oy1) - max(y0, oy0) < 0.45 * min(h, oh):
            continue
        if not (ox0 >= x1 + 6.0 or x0 >= ox1 + 6.0):
            continue
        o_txt = unicodedata.normalize("NFKC", str(o.get("text") or "")).strip()
        if not o_txt:
            continue
        if ln_is_short_idx and ox0 >= x1 + 6.0:
            return True
        if _PDF_SHORT_INDEX_MARKER_RE.match(o_txt) and (ox1 - ox0) <= 65.0 and ox1 <= x0 + 25.0:
            continue
        non_index_peers += 1
    if allow_numbered_two_col and _PDF_NUMBERED_HEADING_RE.match(cleaned):
        return non_index_peers > 1
    return non_index_peers > 0


def _is_standalone_pdf_heading_line(
    ln: Mapping[str, Any],
    all_lines: Sequence[Mapping[str, Any]],
    *,
    page_height: Optional[float] = None,
) -> bool:
    txt = unicodedata.normalize("NFKC", str(ln.get("text") or "")).strip()
    if not _is_standalone_pdf_heading_text(txt):
        return False
    lb = ln.get("bbox")
    if lb and len(lb) >= 4:
        is_margin = float(lb[3]) <= 58.0 or (page_height is not None and float(lb[1]) >= float(page_height) - 48.0)
        if is_margin and (
            _BROAD_CHAPTER_WRAPPER_RE.search(txt)
            or re.search(r"中期[报報]告|年度[报報]告|半年度[报報]告|interim report|annual report|quarterly report", txt, re.I)
        ):
            return False
    return not _line_has_horizontal_column_peers(ln, all_lines, allow_numbered_two_col=True)


def _is_standalone_pdf_heading_row(
    row_words: Sequence[tuple[Any, ...]],
    med_h: float,
    *,
    is_first_row: bool = False,
) -> tuple[bool, str]:
    if not row_words:
        return False, ""
    wide_gaps = 0
    gap_thresh = max(22.0, med_h * 2.4)
    for idx in range(len(row_words) - 1):
        dx = float(row_words[idx + 1][0]) - float(row_words[idx][2])
        if dx > gap_thresh:
            wide_gaps += 1
    text = _join_pdf_row_words(row_words)
    if is_first_row and _PDF_RUNNING_PAGE_HEADER_RE.search(text):
        return False, text
    if wide_gaps >= 2:
        return False, text
    if wide_gaps == 1 and any(
        _is_numeric_token(str(w[4])) or _is_year_like_header_token(str(w[4])) for w in row_words
    ):
        return False, text
    return _is_standalone_pdf_heading_text(text), text


def _segment_pdf_page_lines(
    lines: Sequence[Mapping[str, Any]],
    *,
    graph: str = "",
    form: str = "",
    industry: str = "",
    page_height: Optional[float] = None,
) -> list[dict[str, Any]]:
    if not lines:
        return []
    blocks: list[dict[str, Any]] = []
    report_part = ""
    parent_note_title = ""
    prev_heading = ""
    cur_lines: list[Mapping[str, Any]] = []
    cur_title = ""
    cur_report_part = ""
    cur_parent_note = ""

    def _flush() -> None:
        nonlocal cur_lines, cur_title, cur_report_part, cur_parent_note
        if not cur_lines:
            return
        blk_texts = [str(x["text"]) for x in cur_lines]
        role_res = classify_block_source_role(
            graph=graph,
            title=cur_title,
            preceding_context=prev_heading if not cur_title else "",
            block_lines=blk_texts,
            report_part=cur_report_part,
            parent_note_title=cur_parent_note,
            form=form,
            industry=industry,
        )
        blocks.append({
            "lines": list(cur_lines),
            "title": cur_title or role_res.source_title,
            "role": role_res,
            "report_part": cur_report_part,
        })
        cur_lines = []
        cur_title = ""

    for ln in lines:
        txt = str(ln.get("text") or "").strip()
        is_head = _is_standalone_pdf_heading_line(ln, lines, page_height=page_height)
        if is_head and cur_lines:
            if cur_title:
                prev_heading = cur_title
            _flush()
        if is_head:
            if _PARENT_NOTES_START_RE.search(txt):
                report_part = "parent_notes"
                parent_note_title = ""
            elif _PARENT_SUPPLY_NOTE_RE.search(txt):
                parent_note_title = txt
            elif _PDF_TOP_NOTE_RESET_RE.match(txt) and not _ACCOUNT_SUBTABLE_RE.match(txt):
                parent_note_title = ""
            cur_title = txt
            cur_report_part = report_part
            cur_parent_note = parent_note_title
        elif not cur_lines:
            cur_report_part = report_part
            cur_parent_note = parent_note_title
        cur_lines.append(ln)
    _flush()
    return blocks


def read_pdf_page(
    pdf_path: Path | str,
    page: int,
    *,
    registry: Optional[EvidenceRegistry] = None,
    graph: Optional[str] = None,
    form: Optional[str] = None,
    industry: Optional[str] = None,
) -> dict[str, Any]:
    """Read native text lines and layout metadata for a 1-indexed PDF page."""
    path = Path(pdf_path)
    with pymupdf.open(str(path)) as doc:
        page_count = doc.page_count
        if page < 1 or page > page_count:
            raise ValueError(f"Page {page} out of range 1..{page_count}")
        pg = doc[page - 1]
        lines = _extract_page_lines(pg)
        segmented = _segment_pdf_page_lines(
            lines,
            graph=str(graph or ""),
            form=str(form or ""),
            industry=str(industry or ""),
            page_height=float(pg.rect.height),
        )
        line_meta_by_no: dict[int, tuple[str, Any]] = {}
        blocks_out: list[dict[str, Any]] = []
        for blk_idx, blk in enumerate(segmented, start=1):
            blk_tid = f"pdf_p{page}_b{blk_idx}"
            blk_role = blk["role"]
            line_nos: list[int] = []
            for ln in blk["lines"]:
                lno = int(ln["line_no"])
                line_nos.append(lno)
                line_meta_by_no[lno] = (blk_tid, blk_role)
            blocks_out.append({
                "block_index": blk_idx,
                "table_id": blk_tid,
                "title": blk_role.source_title or blk["title"],
                "source_role": blk_role.source_role,
                "source_scope_hint": blk_role.source_scope_hint,
                "allowed_sections": list(blk_role.allowed_sections),
                "report_part": blk["report_part"],
                "line_nos": line_nos,
            })

        lines_out: list[dict[str, Any]] = []
        for ln in lines:
            lno = int(ln["line_no"])
            blk_tid, blk_role = line_meta_by_no.get(lno, (f"pdf_p{page}_b1", classify_block_source_role(graph=str(graph or ""))))
            entry: dict[str, Any] = {
                "line_no": ln["line_no"],
                "text": ln["text"],
                "bbox": ln["bbox"],
                "table_id": blk_tid,
                "source_role": blk_role.source_role,
                "source_title": blk_role.source_title,
                "source_scope_hint": blk_role.source_scope_hint,
            }
            if registry is not None:
                ref = registry.register(
                    "pdf_line",
                    text=ln["text"],
                    page=page,
                    bbox=tuple(ln["bbox"]),  # type: ignore[arg-type]
                    table_id=blk_tid,
                    source_role=blk_role.source_role,
                    source_title=blk_role.source_title or None,
                )
                entry["ref_id"] = ref.ref_id
            lines_out.append(entry)

        non_ws_chars = sum(len(re.sub(r"\s+", "", ln["text"])) for ln in lines_out)
        images = pg.get_images(full=True)
        drawings = pg.get_drawings()
        needs_vision = bool((len(images) > 0 or len(drawings) > 0) and non_ws_chars < 30)
        if registry is not None:
            record_fn = getattr(registry, "record_page_vision_status", None)
            if callable(record_fn):
                record_fn(page, needs_vision)

        distinct_roles = {b["source_role"] for b in blocks_out if b["source_role"] and b["source_role"] != "unknown"}
        if len(distinct_roles) > 1:
            page_role = "mixed"
            page_hint = "mixed"
        elif len(distinct_roles) == 1:
            only_role = next(iter(distinct_roles))
            page_role = only_role
            page_hint = next((b["source_scope_hint"] for b in blocks_out if b["source_role"] == only_role), "unknown")
        else:
            page_role = "unknown"
            page_hint = "unknown"

        return {
            "page": page,
            "page_count": page_count,
            "page_width": round(float(pg.rect.width), 2),
            "page_height": round(float(pg.rect.height), 2),
            "lines": lines_out,
            "blocks": blocks_out,
            "source_role": page_role,
            "source_scope_hint": page_hint,
            "source_title": blocks_out[0]["title"] if blocks_out else "",
            "text": "\n".join(ln["text"] for ln in lines_out),
            "char_count": non_ws_chars,
            "image_count": len(images),
            "drawing_count": len(drawings),
            "needs_vision": needs_vision,
        }


def _group_words_into_rows(words: list[tuple[Any, ...]]) -> list[list[tuple[Any, ...]]]:
    """Group PyMuPDF word tuples (x0, y0, x1, y1, text, ...) into visual rows."""
    if not words:
        return []
    heights = [max(1.0, float(w[3]) - float(w[1])) for w in words]
    med_h = median(heights) if heights else 10.0
    y_tol = max(3.0, med_h * 0.5)

    sorted_words = sorted(words, key=lambda w: ((float(w[1]) + float(w[3])) / 2.0, float(w[0])))
    rows: list[list[tuple[Any, ...]]] = []
    row_ys: list[float] = []
    for w in sorted_words:
        y_mid = (float(w[1]) + float(w[3])) / 2.0
        if rows and abs(y_mid - row_ys[-1]) <= y_tol:
            rows[-1].append(w)
            row_ys[-1] = sum((float(x[1]) + float(x[3])) / 2.0 for x in rows[-1]) / len(rows[-1])
        else:
            rows.append([w])
            row_ys.append(y_mid)
    for row in rows:
        row.sort(key=lambda w: float(w[0]))
    return rows


def _detect_glued_in_words(
    cell_words: list[tuple[Any, ...]],
    row_idx: int,
    col_idx: int,
) -> list[dict[str, Any]]:
    """Detect wide intra-cell horizontal gaps between adjacent numeric tokens."""
    if len(cell_words) < 2:
        return []
    diagnostics: list[dict[str, Any]] = []
    sub_rows = _group_words_into_rows(cell_words)
    for srow in sub_rows:
        for i in range(len(srow) - 1):
            w1, w2 = srow[i], srow[i + 1]
            t1, t2 = str(w1[4]).strip(), str(w2[4]).strip()
            if not (_is_numeric_token(t1) and _is_numeric_token(t2)):
                continue
            dx = float(w2[0]) - float(w1[2])
            h = min(max(1.0, float(w1[3]) - float(w1[1])), max(1.0, float(w2[3]) - float(w2[1])))
            cw = max(3.0, h * 0.45)
            if dx >= max(10.0, 2.2 * cw):
                diagnostics.append({
                    "row": row_idx,
                    "col": col_idx,
                    "tokens": [t1, t2],
                    "dx": round(dx, 2),
                    "x_split": round((float(w1[2]) + float(w2[0])) / 2.0, 2),
                })
    return diagnostics


def _words_in_bbox(
    all_words: list[tuple[Any, ...]],
    bbox: Optional[Sequence[float]],
) -> list[tuple[Any, ...]]:
    if bbox is None:
        return []
    x0, y0, x1, y1 = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
    selected: list[tuple[Any, ...]] = []
    for w in all_words:
        wx = (float(w[0]) + float(w[2])) / 2.0
        wy = (float(w[1]) + float(w[3])) / 2.0
        if (x0 - 1.5) <= wx <= (x1 + 1.5) and (y0 - 1.5) <= wy <= (y1 + 1.5):
            selected.append(w)
    return selected


def _segment_row_into_spans(row_words: list[tuple[Any, ...]]) -> list[dict[str, Any]]:
    """Split a visual row's sorted words into column-level visual spans."""
    if not row_words:
        return []
    spans: list[dict[str, Any]] = []
    cur_words = [row_words[0]]
    for i in range(1, len(row_words)):
        prev_w = row_words[i - 1]
        cur_w = row_words[i]
        dx = float(cur_w[0]) - float(prev_w[2])
        h = min(max(1.0, float(prev_w[3]) - float(prev_w[1])), max(1.0, float(cur_w[3]) - float(cur_w[1])))
        cw = max(3.0, h * 0.45)
        both_num = _is_numeric_token(str(prev_w[4])) and _is_numeric_token(str(cur_w[4]))
        split_thresh = max(6.0, 1.3 * cw) if both_num else max(9.0, 2.0 * cw)
        if dx >= split_thresh:
            spans.append(_make_span(cur_words))
            cur_words = [cur_w]
        else:
            cur_words.append(cur_w)
    spans.append(_make_span(cur_words))
    return spans


def _make_span(words: list[tuple[Any, ...]]) -> dict[str, Any]:
    x0 = min(float(w[0]) for w in words)
    y0 = min(float(w[1]) for w in words)
    x1 = max(float(w[2]) for w in words)
    y1 = max(float(w[3]) for w in words)
    text = " ".join(str(w[4]).strip() for w in words if str(w[4]).strip())
    return {"x0": x0, "y0": y0, "x1": x1, "y1": y1, "text": text, "words": list(words)}


def _cluster_x_columns(row_spans_list: list[list[dict[str, Any]]]) -> list[tuple[float, float]]:
    """Compute column x-intervals from multi-span rows while ignoring colspan headers/titles."""
    multi_rows = [spans for spans in row_spans_list if len(spans) >= 2]
    if not multi_rows:
        all_spans = [sp for spans in row_spans_list for sp in spans]
        if not all_spans:
            return []
        return [(round(min(sp["x0"] for sp in all_spans), 2), round(max(sp["x1"] for sp in all_spans), 2))]

    # Exclude spans that straddle >=2 distinct spans in another row (colspan headers / titles)
    leaf_intervals: list[tuple[float, float]] = []
    for r_idx, spans in enumerate(multi_rows):
        for sp in spans:
            straddles = False
            for o_idx, other_spans in enumerate(multi_rows):
                if o_idx == r_idx or len(other_spans) <= len(spans):
                    continue
                overlap_count = sum(
                    1
                    for osp in other_spans
                    if min(sp["x1"], osp["x1"]) - max(sp["x0"], osp["x0"]) > 1.0
                )
                if overlap_count >= 2:
                    straddles = True
                    break
            if not straddles:
                leaf_intervals.append((sp["x0"], sp["x1"]))

    if not leaf_intervals:
        leaf_intervals = [(sp["x0"], sp["x1"]) for spans in multi_rows for sp in spans]

    leaf_intervals.sort(key=lambda iv: (iv[0], iv[1]))
    merged: list[list[float]] = []
    for x0, x1 in leaf_intervals:
        if merged and x0 <= merged[-1][1] + 2.0:
            merged[-1][1] = max(merged[-1][1], x1)
        else:
            merged.append([x0, x1])
    return [(round(iv[0], 2), round(iv[1], 2)) for iv in merged]


def _assign_words_to_cols(
    rows_words: list[list[tuple[Any, ...]]],
    col_bounds: list[tuple[float, float]],
) -> tuple[list[list[dict[str, Any]]], list[dict[str, Any]]]:
    """Assign each row's words into column intervals using Voronoi midpoints."""
    num_cols = len(col_bounds)
    if num_cols == 0:
        return [], []
    sorted_cols = sorted(col_bounds, key=lambda c: c[0])
    midpoints = [
        (sorted_cols[i][1] + sorted_cols[i + 1][0]) / 2.0
        for i in range(num_cols - 1)
    ]

    def _pick_col(wx0: float, wx1: float) -> int:
        # Prefer column with maximum direct horizontal overlap; else nearest midpoint partition
        best_c = -1
        best_ov = 0.0
        for c_idx, (cx0, cx1) in enumerate(sorted_cols):
            ov = min(wx1, cx1) - max(wx0, cx0)
            if ov > best_ov:
                best_ov = ov
                best_c = c_idx
        if best_c >= 0:
            return best_c
        center = (wx0 + wx1) / 2.0
        for i, mp in enumerate(midpoints):
            if center < mp:
                return i
        return num_cols - 1

    grid_rows: list[list[dict[str, Any]]] = []
    glued_diags: list[dict[str, Any]] = []
    for r_idx, rwords in enumerate(rows_words):
        buckets: list[list[tuple[Any, ...]]] = [[] for _ in range(num_cols)]
        for w in rwords:
            c_idx = _pick_col(float(w[0]), float(w[2]))
            buckets[c_idx].append(w)
        row_cells: list[dict[str, Any]] = []
        for c_idx, bwords in enumerate(buckets):
            bwords.sort(key=lambda w: (round(float(w[1]), 1), float(w[0])))
            if bwords:
                glued_diags.extend(_detect_glued_in_words(bwords, r_idx, c_idx))
                text = " ".join(str(w[4]).strip() for w in bwords if str(w[4]).strip())
                cbbox = _round_bbox([
                    min(float(w[0]) for w in bwords),
                    min(float(w[1]) for w in bwords),
                    max(float(w[2]) for w in bwords),
                    max(float(w[3]) for w in bwords),
                ])
            else:
                text = ""
                cbbox = None
            row_cells.append({
                "row": r_idx,
                "col": c_idx,
                "text": text,
                "bbox": cbbox,
                "ref_id": None,
            })
        grid_rows.append(row_cells)
    return grid_rows, glued_diags


def _reconstruct_x_projection(
    words: list[tuple[Any, ...]],
) -> tuple[list[list[dict[str, Any]]], list[tuple[float, float]], list[dict[str, Any]]]:
    rows_words = _group_words_into_rows(words)
    row_spans = [_segment_row_into_spans(rw) for rw in rows_words]
    col_bounds = _cluster_x_columns(row_spans)
    grid_rows, glued_diags = _assign_words_to_cols(rows_words, col_bounds)
    return grid_rows, col_bounds, glued_diags


def _is_clean_column_split(
    words: list[tuple[Any, ...]],
    proj_cols: list[tuple[float, float]],
) -> bool:
    """Return True iff `proj_cols` aligns across rows without tearing continuous prose spans."""
    rows_words = _group_words_into_rows(words)
    if len(rows_words) < 2 or len(proj_cols) < 2:
        return False
    row_spans = [_segment_row_into_spans(rw) for rw in rows_words]
    torn_body_rows = 0
    full_span_rows = 0
    for r_idx, spans in enumerate(row_spans):
        if len(spans) >= len(proj_cols):
            full_span_rows += 1
        if r_idx == 0:
            # Allow a top colspan header row to straddle columns
            continue
        for sp in spans:
            overlaps = sum(
                1
                for cx0, cx1 in proj_cols
                if min(sp["x1"], cx1) - max(sp["x0"], cx0) > 2.0
            )
            if overlaps >= 2:
                torn_body_rows += 1
                break
    return torn_body_rows == 0 and full_span_rows >= 2


def _build_pymupdf_ruled_entry(
    tbl: Any,
    all_words: list[tuple[Any, ...]],
) -> Optional[dict[str, Any]]:
    raw_rows = tbl.extract() or []
    if not raw_rows or max((len(r) for r in raw_rows), default=0) < 2:
        return None
    num_cols = max(len(r) for r in raw_rows)
    row_objs = getattr(tbl, "rows", None) or []
    col_x0s: list[list[float]] = [[] for _ in range(num_cols)]
    col_x1s: list[list[float]] = [[] for _ in range(num_cols)]

    grid_rows: list[list[dict[str, Any]]] = []
    glued_diags: list[dict[str, Any]] = []
    for r_idx, rvals in enumerate(raw_rows):
        row_cells_bbox = getattr(row_objs[r_idx], "cells", None) if r_idx < len(row_objs) else None
        row_out: list[dict[str, Any]] = []
        for c_idx in range(num_cols):
            val = rvals[c_idx] if c_idx < len(rvals) else None
            text = re.sub(r"\s+", " ", str(val or "")).strip()
            cbbox_raw = row_cells_bbox[c_idx] if (row_cells_bbox and c_idx < len(row_cells_bbox)) else None
            cbbox = _round_bbox(cbbox_raw) if cbbox_raw is not None else None
            if cbbox is not None:
                col_x0s[c_idx].append(cbbox[0])
                col_x1s[c_idx].append(cbbox[2])
                cwords = _words_in_bbox(all_words, cbbox)
                if cwords:
                    glued_diags.extend(_detect_glued_in_words(cwords, r_idx, c_idx))
            row_out.append({
                "row": r_idx,
                "col": c_idx,
                "text": text,
                "bbox": cbbox,
                "ref_id": None,
            })
        grid_rows.append(row_out)

    col_bounds: list[tuple[float, float]] = []
    for c_idx in range(num_cols):
        if col_x0s[c_idx] and col_x1s[c_idx]:
            col_bounds.append((round(min(col_x0s[c_idx]), 2), round(max(col_x1s[c_idx]), 2)))
        else:
            col_bounds.append((0.0, 0.0))

    return {
        "method": "pymupdf_ruled",
        "bbox": _round_bbox(tbl.bbox) if getattr(tbl, "bbox", None) else None,
        "rows": grid_rows,
        "col_bounds": col_bounds,
        "glued_diags": glued_diags,
    }


def _extract_all_pymupdf_ruled(
    pg: Any,
    clip: Any,
    all_words: list[tuple[Any, ...]],
) -> list[dict[str, Any]]:
    try:
        try:
            finder = pg.find_tables(clip=clip, use_layout=False)
        except TypeError:
            finder = pg.find_tables(clip=clip)
    except Exception:
        return []
    tables = list(getattr(finder, "tables", None) or [])
    if not tables:
        return []

    scored: list[tuple[int, dict[str, Any]]] = []
    for t in tables:
        entry = _build_pymupdf_ruled_entry(t, all_words)
        if entry is None:
            continue
        area_score = int(getattr(t, "row_count", len(entry["rows"])) or 1) * int(
            getattr(t, "col_count", len(entry["col_bounds"])) or 1
        )
        scored.append((area_score, entry))
    if not scored:
        return []

    # Deduplicate overlapping detections (prefer larger cell count), then sort top-to-bottom
    scored.sort(key=lambda item: -item[0])
    kept: list[dict[str, Any]] = []
    for _score, cand in scored:
        cb = cand.get("bbox")
        overlaps_kept = False
        if cb is not None and len(cb) >= 4:
            for prev in kept:
                pb = prev.get("bbox")
                if pb is None or len(pb) < 4:
                    continue
                y_ov = min(float(cb[3]), float(pb[3])) - max(float(cb[1]), float(pb[1]))
                min_h = max(1.0, min(float(cb[3]) - float(cb[1]), float(pb[3]) - float(pb[1])))
                x_ov = min(float(cb[2]), float(pb[2])) - max(float(cb[0]), float(pb[0]))
                min_w = max(1.0, min(float(cb[2]) - float(cb[0]), float(pb[2]) - float(pb[0])))
                if (y_ov / min_h) > 0.5 and (x_ov / min_w) > 0.5:
                    overlaps_kept = True
                    break
        if not overlaps_kept:
            kept.append(cand)
    kept.sort(key=lambda e: (float(e["bbox"][1]) if e.get("bbox") else 0.0, float(e["bbox"][0]) if e.get("bbox") else 0.0))
    return kept


def _extract_pymupdf_ruled(
    pg: Any,
    clip: Any,
    all_words: list[tuple[Any, ...]],
) -> Optional[dict[str, Any]]:
    try:
        try:
            finder = pg.find_tables(clip=clip, use_layout=False)
        except TypeError:
            finder = pg.find_tables(clip=clip)
    except Exception:
        return None
    tables = list(getattr(finder, "tables", None) or [])
    if not tables:
        return None

    best_tbl = max(tables, key=lambda t: (getattr(t, "row_count", 0) * getattr(t, "col_count", 0)))
    return _build_pymupdf_ruled_entry(best_tbl, all_words)


def _extract_pdfplumber_ruled(
    path: Path,
    page: int,
    clip_tuple: Optional[tuple[float, float, float, float]],
    all_words: list[tuple[Any, ...]],
) -> Optional[dict[str, Any]]:
    if pdfplumber is None:
        return None
    try:
        with pdfplumber.open(str(path)) as pdoc:
            if page < 1 or page > len(pdoc.pages):
                return None
            ppg = pdoc.pages[page - 1]
            target = ppg.crop(clip_tuple) if clip_tuple is not None else ppg
            tables = target.find_tables()
            if not tables:
                return None
            best = max(tables, key=lambda t: len(t.rows) * len(t.cells))
            raw_rows = best.extract() or []
            if len(raw_rows) < 2 or max((len(r) for r in raw_rows), default=0) < 2:
                return None
            num_cols = max(len(r) for r in raw_rows)
            col_x0s: list[list[float]] = [[] for _ in range(num_cols)]
            col_x1s: list[list[float]] = [[] for _ in range(num_cols)]
            grid_rows: list[list[dict[str, Any]]] = []
            glued_diags: list[dict[str, Any]] = []
            for r_idx, rvals in enumerate(raw_rows):
                rcells = best.rows[r_idx].cells if r_idx < len(best.rows) else []
                row_out: list[dict[str, Any]] = []
                for c_idx in range(num_cols):
                    val = rvals[c_idx] if c_idx < len(rvals) else None
                    text = re.sub(r"\s+", " ", str(val or "")).strip()
                    cbbox_raw = rcells[c_idx] if c_idx < len(rcells) else None
                    cbbox = _round_bbox(cbbox_raw) if cbbox_raw is not None else None
                    if cbbox is not None:
                        col_x0s[c_idx].append(cbbox[0])
                        col_x1s[c_idx].append(cbbox[2])
                        cwords = _words_in_bbox(all_words, cbbox)
                        if cwords:
                            glued_diags.extend(_detect_glued_in_words(cwords, r_idx, c_idx))
                    row_out.append({
                        "row": r_idx,
                        "col": c_idx,
                        "text": text,
                        "bbox": cbbox,
                        "ref_id": None,
                    })
                grid_rows.append(row_out)
            col_bounds = [
                (round(min(col_x0s[c]), 2), round(max(col_x1s[c]), 2)) if col_x0s[c] else (0.0, 0.0)
                for c in range(num_cols)
            ]
            return {
                "method": "pdfplumber_ruled",
                "bbox": _round_bbox(best.bbox) if getattr(best, "bbox", None) else None,
                "rows": grid_rows,
                "col_bounds": col_bounds,
                "glued_diags": glued_diags,
            }
    except Exception:
        return None


def _register_grid_cells(
    grid_rows: list[list[dict[str, Any]]],
    page: int,
    registry: Optional[EvidenceRegistry],
    *,
    table_id: Optional[str] = None,
    source_role: Optional[str] = None,
    source_title: Optional[str] = None,
) -> None:
    if registry is None:
        return
    for row in grid_rows:
        for cell in row:
            if not cell["text"]:
                continue
            ref = registry.register(
                "pdf_cell",
                text=cell["text"],
                page=page,
                bbox=tuple(cell["bbox"]) if cell["bbox"] is not None else None,  # type: ignore[arg-type]
                row=cell["row"],
                col=cell["col"],
                table_id=table_id,
                source_role=source_role,
                source_title=source_title,
            )
            cell["ref_id"] = ref.ref_id


_NUMERIC_CELL_TEXT_RE = re.compile(r"^[\(\[]?[+-]?\d[\d,]*(?:\.\d+)?[%％]?[\)\]]?$")


def _detect_collapsed_row_labels(grid_rows: list[list[dict[str, Any]]]) -> Optional[str]:
    """Detect PDF tables where col=0 row labels are collapsed or vertically shifted relative to numbers."""
    if len(grid_rows) < 4:
        return None
    empty_lbl_num_rows = 0
    packed_lbl_rows = 0
    for row in grid_rows:
        if len(row) < 2:
            continue
        c0 = str((row[0] or {}).get("text") or "").strip()
        has_num_right = any(
            _NUMERIC_CELL_TEXT_RE.match(str((c or {}).get("text") or "").strip())
            for c in row[1:]
            if str((c or {}).get("text") or "").strip()
        )
        if not c0 and has_num_right:
            empty_lbl_num_rows += 1
        elif c0 and len(c0) >= 24 and ("\n" in c0 or len(re.findall(r"[\u4e00-\u9fff]{3,}", c0)) >= 3):
            packed_lbl_rows += 1
    if empty_lbl_num_rows >= 3 or (packed_lbl_rows >= 1 and empty_lbl_num_rows >= 2):
        return (
            "COLLAPSED_ROW_LABELS_CALL_RENDER_CROP: Multiple row labels collapsed or shifted in col 0; "
            "call render_crop on this table bbox to verify exact row-label-to-number alignment."
        )
    return None


def _is_year_like_header_token(text: str) -> bool:
    """Return True for standalone 4-digit year labels (e.g. 2023, 2024, 2025) or column-index markers like (1)."""
    s = str(text or "").strip()
    if len(s) == 4 and s.isdigit():
        yr = int(s)
        return 1990 <= yr <= 2035
    if len(s) == 5 and s.endswith("年") and s[:4].isdigit():
        yr = int(s[:4])
        return 1990 <= yr <= 2035
    if (
        len(s) == 3
        and s[1].isdigit()
        and ((s.startswith("(") and s.endswith(")")) or (s.startswith("（") and s.endswith("）")))
    ):
        return True
    return False


def _derive_pdf_col_headers_and_raw_lines(
    pg: Any,
    grid_rows: list[list[dict[str, Any]]],
    table_bbox: Sequence[float],
    clip_tuple: tuple[float, float, float, float],
    *,
    max_below_y: Optional[float] = None,
    min_above_y: Optional[float] = None,
) -> tuple[dict[str, str], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Derive column headers and un-packed surrounding raw lines cleanly before ref registration."""
    col_headers: dict[str, str] = {}
    if grid_rows:
        num_cols = max((len(r) for r in grid_rows), default=0)
        header_rows: list[list[dict[str, Any]]] = []
        for row in grid_rows[:4]:
            c0_txt = str((row[0] or {}).get("text") or "").strip() if row else ""
            c0_is_data_num = bool(
                c0_txt and _is_numeric_token(c0_txt) and not _is_year_like_header_token(c0_txt)
            )
            num_data_cells = 0
            for cell in row[1:]:
                txt = str((cell or {}).get("text") or "").strip()
                if txt and _is_numeric_token(txt) and not _is_year_like_header_token(txt):
                    num_data_cells += 1
            if num_data_cells >= 2 or (
                num_data_cells >= 1 and (not c0_txt or c0_is_data_num or len(row) <= 2)
            ):
                break
            header_rows.append(row)
            if len(header_rows) >= 3:
                break
        for c_idx in range(num_cols):
            parts: list[str] = []
            for hrow in header_rows:
                if c_idx >= len(hrow):
                    continue
                txt = str((hrow[c_idx] or {}).get("text") or "").strip()
                if txt and txt not in parts:
                    parts.append(txt)
            if parts:
                col_headers[f"c{c_idx}"] = " | ".join(parts)

    above_raw: list[dict[str, Any]] = []
    below_raw: list[dict[str, Any]] = []
    try:
        page_lines = _extract_page_lines(pg)
    except Exception:
        page_lines = []

    if page_lines and len(table_bbox) >= 4:
        t_y0 = float(table_bbox[1])
        t_y1 = float(table_bbox[3])
        cx0, _cy0, cx1, _cy1 = clip_tuple

        def _within_x(ln: Mapping[str, Any]) -> bool:
            lb = ln.get("bbox")
            if not lb or len(lb) < 4:
                return True
            return float(lb[2]) >= (cx0 - 20.0) and float(lb[0]) <= (cx1 + 20.0)

        above_raw = [
            ln for ln in page_lines
            if float(ln["bbox"][3]) <= t_y0 + 2.0
            and (min_above_y is None or float(ln["bbox"][1]) >= min_above_y - 1.0)
            and _within_x(ln)
        ]
        below_raw = [
            ln for ln in page_lines
            if float(ln["bbox"][1]) >= t_y1 - 2.0
            and (max_below_y is None or float(ln["bbox"][3]) < max_below_y)
            and _within_x(ln)
        ]

    return col_headers, page_lines, above_raw[-4:], below_raw[:12]


def _classify_pdf_table_role(
    *,
    page_lines: Sequence[Mapping[str, Any]],
    above_raw: Sequence[Mapping[str, Any]],
    explicit_heading: str = "",
    col_headers: Mapping[str, str],
    grid_rows: Sequence[Sequence[Mapping[str, Any]]],
    graph: Optional[str] = None,
    form: Optional[str] = None,
    industry: Optional[str] = None,
    inherited_title: Optional[str] = None,
    inherited_headers: Optional[str] = None,
    table_y0: Optional[float] = None,
    table_bbox: Optional[Sequence[float]] = None,
    page_width: Optional[float] = None,
    page_height: Optional[float] = None,
) -> Any:
    report_part = ""
    parent_note = ""
    sec_heading = ""
    narrow_table = bool(
        table_bbox
        and len(table_bbox) >= 4
        and page_width
        and (float(table_bbox[2]) - float(table_bbox[0])) < 0.58 * float(page_width)
    )
    for ln in page_lines:
        lb = ln.get("bbox")
        if table_y0 is not None and lb and len(lb) >= 4 and float(lb[1]) > table_y0 + 2.0:
            break
        if narrow_table and lb and len(lb) >= 4 and table_bbox is not None:
            if float(lb[2]) < float(table_bbox[0]) - 20.0 or float(lb[0]) > float(table_bbox[2]) + 20.0:
                continue
        txt = str(ln.get("text") or "").strip()
        if not txt or not _is_standalone_pdf_heading_line(ln, page_lines, page_height=page_height):
            continue
        if _PARENT_NOTES_START_RE.search(txt):
            report_part = "parent_notes"
            parent_note = ""
        elif _PARENT_SUPPLY_NOTE_RE.search(txt):
            parent_note = txt
        elif _PDF_TOP_NOTE_RESET_RE.match(txt) and not _ACCOUNT_SUBTABLE_RE.match(txt):
            parent_note = ""
        sec_heading = txt

    local_title = unicodedata.normalize("NFKC", str(explicit_heading or "")).strip()
    if not local_title and above_raw:
        for ln in reversed(above_raw):
            cand = unicodedata.normalize("NFKC", str(ln.get("text") or "")).strip()
            if (
                not cand
                or _PDF_FOOTNOTE_PREFIX_RE.search(cand)
                or _PDF_UNIT_STRIP_RE.fullmatch(cand)
                or _PDF_PURE_UNIT_OR_PERIOD_BANNER_RE.match(cand)
                or _PDF_RUNNING_PAGE_HEADER_RE.search(cand)
            ):
                continue
            if _is_standalone_pdf_heading_line(ln, page_lines, page_height=page_height):
                local_title = cand
                break
        if not local_title:
            for ln in reversed(above_raw[-2:]):
                cand = unicodedata.normalize("NFKC", str(ln.get("text") or "")).strip()
                if (
                    cand
                    and len(cand) <= 85
                    and _PDF_TABLE_LEAD_CAPTION_RE.search(cand)
                    and not _PDF_INLINE_QTY_UNIT_RE.search(cand)
                    and not _line_has_horizontal_column_peers(ln, page_lines)
                ):
                    lead_role = classify_block_source_role(graph=str(graph or ""), title=cand)
                    if lead_role.source_role != "unknown":
                        local_title = cand
                        break
        if not local_title and (not sec_heading or _BROAD_CHAPTER_WRAPPER_RE.search(sec_heading)) and not inherited_title:
            for ln in reversed(above_raw):
                cand = unicodedata.normalize("NFKC", str(ln.get("text") or "")).strip()
                if (
                    cand
                    and len(cand) >= 2
                    and cand not in _PDF_BARE_COLUMN_HEADER_TOKENS
                    and not _PDF_FOOTNOTE_PREFIX_RE.search(cand)
                    and not _PDF_UNIT_STRIP_RE.fullmatch(cand)
                    and not _PDF_PURE_UNIT_OR_PERIOD_BANNER_RE.match(cand)
                    and not _PDF_RUNNING_PAGE_HEADER_RE.search(cand)
                    and not _PDF_CONTINUATION_CAPTION_RE.search(cand)
                    and not _line_has_horizontal_column_peers(ln, page_lines)
                ):
                    local_title = cand
                    break

    row_labels = [
        str((row[0] or {}).get("text") or "").strip()
        for row in grid_rows
        if row and str((row[0] or {}).get("text") or "").strip()
    ]
    prec_ctx = " | ".join(
        str(x.get("text") or "").strip()
        for x in above_raw[-2:]
        if str(x.get("text") or "").strip() and str(x.get("text") or "").strip() != local_title
    )
    hdr_joined = " | ".join(v for v in col_headers.values() if v)
    return classify_block_source_role(
        graph=str(graph or ""),
        title=local_title,
        section_heading=sec_heading,
        headers=hdr_joined,
        preceding_context=prec_ctx,
        row_labels=row_labels,
        inherited_title=str(inherited_title or ""),
        inherited_headers=str(inherited_headers or ""),
        report_part=report_part,
        parent_note_title=parent_note,
        form=str(form or ""),
        industry=str(industry or ""),
    )


def _pack_pdf_surrounding_lines(
    items: Sequence[Mapping[str, Any]],
    *,
    page: int,
    registry: Optional[EvidenceRegistry],
    table_id: str,
    kind_suffix: str,
    table_role: Any,
    graph: Optional[str] = None,
    form: Optional[str] = None,
    industry: Optional[str] = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, ln in enumerate(items, start=1):
        txt = str(ln["text"] or "")
        is_head = _is_standalone_pdf_heading_text(txt)
        ln_role = classify_block_source_role(
            graph=str(graph or ""),
            title=txt if is_head else "",
            block_lines=[txt],
            inherited_title="" if is_head else (table_role.source_title or ""),
            form=str(form or ""),
            industry=str(industry or ""),
        )
        ln_tid = f"{table_id}_{kind_suffix}_{idx}"
        entry: dict[str, Any] = {
            "line_no": ln["line_no"],
            "text": txt,
            "bbox": ln["bbox"],
            "table_id": ln_tid,
            "source_role": ln_role.source_role,
            "source_title": ln_role.source_title,
            "source_scope_hint": ln_role.source_scope_hint,
        }
        if registry is not None:
            ref = registry.register(
                "pdf_line",
                text=txt,
                page=page,
                bbox=tuple(ln["bbox"]),  # type: ignore[arg-type]
                table_id=ln_tid,
                source_role=ln_role.source_role,
                source_title=ln_role.source_title or None,
            )
            entry["ref_id"] = ref.ref_id
        out.append(entry)
    return out


def _build_pdf_table_context_and_headers(
    pg: Any,
    grid_rows: list[list[dict[str, Any]]],
    table_bbox: Sequence[float],
    clip_tuple: tuple[float, float, float, float],
    page: int,
    registry: Optional[EvidenceRegistry],
    *,
    table_id: Optional[str] = None,
    table_role: Any = None,
    above_raw_override: Optional[Sequence[Mapping[str, Any]]] = None,
    below_raw_override: Optional[Sequence[Mapping[str, Any]]] = None,
    col_headers_override: Optional[dict[str, str]] = None,
    max_below_y: Optional[float] = None,
    graph: Optional[str] = None,
    form: Optional[str] = None,
    industry: Optional[str] = None,
) -> tuple[dict[str, str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Derive explicit column headers and surrounding page context/footnotes for a PDF table."""
    if col_headers_override is not None and above_raw_override is not None and below_raw_override is not None:
        col_headers = dict(col_headers_override)
        above_sel = list(above_raw_override)
        below_sel = list(below_raw_override)
    else:
        col_headers, _pl, above_sel, below_sel = _derive_pdf_col_headers_and_raw_lines(
            pg, grid_rows, table_bbox, clip_tuple, max_below_y=max_below_y
        )
    if table_role is None:
        table_role = classify_block_source_role(graph=str(graph or ""))
    tid = table_id or f"pdf_p{page}_t1"
    above_context = _pack_pdf_surrounding_lines(
        above_sel,
        page=page,
        registry=registry,
        table_id=tid,
        kind_suffix="above",
        table_role=table_role,
        graph=graph,
        form=form,
        industry=industry,
    )
    table_footnotes = _pack_pdf_surrounding_lines(
        below_sel,
        page=page,
        registry=registry,
        table_id=tid,
        kind_suffix="fn",
        table_role=table_role,
        graph=graph,
        form=form,
        industry=industry,
    )
    return col_headers, above_context, table_footnotes


def _split_borderless_segments_by_headings(
    all_words: list[tuple[Any, ...]],
) -> tuple[list[dict[str, Any]], Optional[float]]:
    if not all_words:
        return [], None
    heights = [max(1.0, float(w[3]) - float(w[1])) for w in all_words]
    med_h = median(heights) if heights else 10.0
    rows_words = _group_words_into_rows(all_words)

    segments: list[dict[str, Any]] = []
    cur_heading = ""
    cur_y_start: Optional[float] = None
    cur_rows: list[list[tuple[Any, ...]]] = []
    trailing_y_cut: Optional[float] = None

    for r_idx, rw in enumerate(rows_words):
        is_head, head_txt = _is_standalone_pdf_heading_row(rw, med_h, is_first_row=(r_idx == 0))
        if is_head:
            y0_row = float(min(float(w[1]) for w in rw))
            if cur_rows:
                segments.append({
                    "heading": cur_heading,
                    "y_start": cur_y_start,
                    "words": [w for r in cur_rows for w in r],
                    "y_cut": y0_row,
                })
                cur_rows = []
            else:
                trailing_y_cut = trailing_y_cut if trailing_y_cut is not None else y0_row
            cur_heading = head_txt
            cur_y_start = y0_row
        else:
            cur_rows.append(rw)

    if cur_rows:
        segments.append({
            "heading": cur_heading,
            "y_start": cur_y_start,
            "words": [w for r in cur_rows for w in r],
            "y_cut": None,
        })
    elif segments:
        return segments, segments[-1]["y_cut"]
    return segments, (segments[0]["y_cut"] if len(segments) == 1 else trailing_y_cut)


def _find_prev_header_y_cut(rows_words: list[list[tuple[Any, ...]]], all_words: list[tuple[Any, ...]]) -> tuple[int, Optional[float]]:
    if len(rows_words) < 2:
        return len(rows_words), None
    heights = [max(1.0, float(w[3]) - float(w[1])) for w in all_words]
    med_h = median(heights) if heights else 10.0
    for idx in range(1, len(rows_words)):
        is_head, _ = _is_standalone_pdf_heading_row(rows_words[idx], med_h, is_first_row=False)
        if is_head:
            return idx, float(min(float(w[1]) for w in rows_words[idx]))
    return len(rows_words), None


def pdf_table_grid(
    pdf_path: Path | str,
    page: int,
    *,
    bbox: Optional[tuple[float, float, float, float]] = None,
    prev_header_cols: Optional[list[tuple[float, float]]] = None,
    registry: Optional[EvidenceRegistry] = None,
    graph: Optional[str] = None,
    form: Optional[str] = None,
    industry: Optional[str] = None,
    inherited_title: Optional[str] = None,
    inherited_headers: Optional[str] = None,
) -> dict[str, Any]:
    """Reconstruct a PDF table grid using rulings, x-projection clustering, or `prev_header_cols`."""
    path = Path(pdf_path)
    with pymupdf.open(str(path)) as doc:
        page_count = doc.page_count
        if page < 1 or page > page_count:
            raise ValueError(f"Page {page} out of range 1..{page_count}")
        pg = doc[page - 1]
        clip = (pymupdf.Rect(*bbox) & pg.rect) if bbox is not None else pg.rect
        clip_tuple = (float(clip.x0), float(clip.y0), float(clip.x1), float(clip.y1))
        all_words = list(pg.get_text("words", clip=clip))

        # 1. Cross-page continuation alignment using previous page's column intervals
        if prev_header_cols:
            norm_cols = [(round(float(c[0]), 2), round(float(c[1]), 2)) for c in prev_header_cols]
            rows_words = _group_words_into_rows(all_words)
            cut_idx, y_cut = _find_prev_header_y_cut(rows_words, all_words)
            if y_cut is not None:
                rows_words = rows_words[:cut_idx]
            grid_rows, glued_diags = _assign_words_to_cols(rows_words, norm_cols)
            row_words_flat = [w for r in rows_words for w in r]
            if y_cut is not None and row_words_flat:
                prev_bbox = _round_bbox([
                    clip_tuple[0],
                    clip_tuple[1],
                    clip_tuple[2],
                    min(clip_tuple[3], y_cut - 0.5),
                ])
            else:
                prev_bbox = _round_bbox(clip_tuple)
            table_id = f"pdf_p{page}_t1"
            col_headers, page_lines, above_raw, below_raw = _derive_pdf_col_headers_and_raw_lines(
                pg, grid_rows, prev_bbox, clip_tuple, max_below_y=y_cut
            )
            tbl_role = _classify_pdf_table_role(
                page_lines=page_lines,
                above_raw=above_raw,
                col_headers=col_headers,
                grid_rows=grid_rows,
                graph=graph,
                form=form,
                industry=industry,
                inherited_title=inherited_title,
                inherited_headers=inherited_headers,
                table_y0=float(prev_bbox[1]) if prev_bbox else None,
                table_bbox=prev_bbox,
                page_width=float(pg.rect.width),
                page_height=float(pg.rect.height),
            )
            _register_grid_cells(
                grid_rows,
                page,
                registry,
                table_id=table_id,
                source_role=tbl_role.source_role,
                source_title=tbl_role.source_title or None,
            )
            row_warn = _detect_collapsed_row_labels(grid_rows)
            col_headers, above_ctx, footnotes = _build_pdf_table_context_and_headers(
                pg,
                grid_rows,
                prev_bbox,
                clip_tuple,
                page,
                registry,
                table_id=table_id,
                table_role=tbl_role,
                above_raw_override=above_raw,
                below_raw_override=below_raw,
                col_headers_override=col_headers,
                max_below_y=y_cut,
                graph=graph,
                form=form,
                industry=industry,
            )
            res_prev: dict[str, Any] = {
                "page": page,
                "table_id": table_id,
                "method": "prev_header_cols",
                "bbox": prev_bbox,
                "col_bounds": norm_cols,
                "row_count": len(grid_rows),
                "col_count": len(norm_cols),
                "column_headers": col_headers,
                "above_table_context": above_ctx,
                "table_footnotes": footnotes,
                "rows": grid_rows,
                "grid": [[c["text"] for c in row] for row in grid_rows],
                "glued_columns_suspected": bool(glued_diags),
                "glued_columns_detected": bool(glued_diags),
                "glued_column_diagnostics": glued_diags,
                "source_role": tbl_role.source_role,
                "source_title": tbl_role.source_title,
                "source_scope_hint": tbl_role.source_scope_hint,
                "allowed_sections": list(tbl_role.allowed_sections),
            }
            if row_warn:
                res_prev["row_alignment_warning"] = row_warn
            return res_prev

        # 2. Try ruled table detection: use PyMuPDF first (with use_layout=False to
        # bypass pymupdf-layout ONNX crashes while preserving rotated-page coords and
        # exact row alignment), falling back to pure-Python pdfplumber only if PyMuPDF
        # finds no multi-row ruled table on an unrotated page.
        pg_rotation = int(getattr(pg, "rotation", 0) or 0)
        ruled_list: list[dict[str, Any]] = (
            _extract_all_pymupdf_ruled(pg, clip, all_words)
            if bbox is None
            else ([r_one] if (r_one := _extract_pymupdf_ruled(pg, clip, all_words)) is not None else [])
        )
        if not ruled_list and pg_rotation == 0 and pdfplumber is not None:
            r_pb = _extract_pdfplumber_ruled(path, page, clip_tuple if bbox is not None else None, all_words)
            if r_pb is not None:
                ruled_list = [r_pb]

        if ruled_list:
            ruled_outputs: list[dict[str, Any]] = []
            for r_idx_tbl, ruled in enumerate(ruled_list, start=1):
                initial_glued = ruled["glued_diags"]
                chosen_rows = ruled["rows"]
                chosen_cols = ruled["col_bounds"]
                chosen_method = ruled["method"]
                chosen_bbox = ruled["bbox"] or _round_bbox(clip_tuple)
                remaining_glued = list(initial_glued)

                # If ruled table glued numeric columns (common in three-line tables without vertical rules),
                # attempt word-level x-projection splitting inside the table bbox.
                if initial_glued:
                    tbl_words = _words_in_bbox(all_words, chosen_bbox) if chosen_bbox else all_words
                    proj_rows, proj_cols, proj_glued = _reconstruct_x_projection(tbl_words)
                    if (
                        len(proj_cols) > len(chosen_cols)
                        and len(proj_glued) < len(initial_glued)
                        and _is_clean_column_split(tbl_words, proj_cols)
                    ):
                        chosen_rows = proj_rows
                        chosen_cols = proj_cols
                        chosen_method = "x_projection_split"
                        remaining_glued = proj_glued

                table_id = f"pdf_p{page}_t{r_idx_tbl}"
                min_above_ruled: Optional[float] = None
                next_tbl_y0: Optional[float] = None
                if bbox is None and len(ruled_list) > 1:
                    if r_idx_tbl > 1:
                        prev_bb = ruled_list[r_idx_tbl - 2].get("bbox")
                        if prev_bb and len(prev_bb) >= 4:
                            min_above_ruled = float(prev_bb[3]) - 1.0
                    if r_idx_tbl < len(ruled_list):
                        next_bb = ruled_list[r_idx_tbl].get("bbox")
                        if next_bb and len(next_bb) >= 4:
                            next_tbl_y0 = float(next_bb[1])

                y_cut_ruled: Optional[float] = next_tbl_y0
                if bbox is None and chosen_bbox:
                    below_words = [
                        w
                        for w in all_words
                        if float(w[1]) >= float(chosen_bbox[3]) - 2.0
                        and (next_tbl_y0 is None or float(w[3]) <= next_tbl_y0 + 1.0)
                    ]
                    if below_words:
                        heights_b = [max(1.0, float(w[3]) - float(w[1])) for w in below_words]
                        med_hb = median(heights_b) if heights_b else 10.0
                        for rw_b in _group_words_into_rows(below_words):
                            is_hb, _ = _is_standalone_pdf_heading_row(rw_b, med_hb, is_first_row=False)
                            if is_hb:
                                y_cut_ruled = float(min(float(w[1]) for w in rw_b))
                                break

                col_headers, page_lines, above_raw, below_raw = _derive_pdf_col_headers_and_raw_lines(
                    pg,
                    chosen_rows,
                    chosen_bbox,
                    clip_tuple,
                    max_below_y=y_cut_ruled,
                    min_above_y=min_above_ruled,
                )
                tbl_role = _classify_pdf_table_role(
                    page_lines=page_lines,
                    above_raw=above_raw,
                    col_headers=col_headers,
                    grid_rows=chosen_rows,
                    graph=graph,
                    form=form,
                    industry=industry,
                    inherited_title=inherited_title if r_idx_tbl == 1 else None,
                    inherited_headers=inherited_headers if r_idx_tbl == 1 else None,
                    table_y0=float(chosen_bbox[1]) if chosen_bbox else None,
                    table_bbox=chosen_bbox,
                    page_width=float(pg.rect.width),
                    page_height=float(pg.rect.height),
                )
                _register_grid_cells(
                    chosen_rows,
                    page,
                    registry,
                    table_id=table_id,
                    source_role=tbl_role.source_role,
                    source_title=tbl_role.source_title or None,
                )
                row_warn_r = _detect_collapsed_row_labels(chosen_rows)
                col_headers, above_ctx, footnotes = _build_pdf_table_context_and_headers(
                    pg,
                    chosen_rows,
                    chosen_bbox,
                    clip_tuple,
                    page,
                    registry,
                    table_id=table_id,
                    table_role=tbl_role,
                    above_raw_override=above_raw,
                    below_raw_override=below_raw,
                    col_headers_override=col_headers,
                    max_below_y=y_cut_ruled,
                    graph=graph,
                    form=form,
                    industry=industry,
                )
                res_ruled: dict[str, Any] = {
                    "page": page,
                    "table_id": table_id,
                    "method": chosen_method,
                    "bbox": chosen_bbox,
                    "col_bounds": chosen_cols,
                    "row_count": len(chosen_rows),
                    "col_count": len(chosen_cols),
                    "column_headers": col_headers,
                    "above_table_context": above_ctx,
                    "table_footnotes": footnotes,
                    "rows": chosen_rows,
                    "grid": [[c["text"] for c in row] for row in chosen_rows],
                    "glued_columns_suspected": bool(remaining_glued),
                    "glued_columns_detected": bool(initial_glued),
                    "glued_column_diagnostics": remaining_glued if remaining_glued else initial_glued,
                    "source_role": tbl_role.source_role,
                    "source_title": tbl_role.source_title,
                    "source_scope_hint": tbl_role.source_scope_hint,
                    "allowed_sections": list(tbl_role.allowed_sections),
                }
                if row_warn_r:
                    res_ruled["row_alignment_warning"] = row_warn_r
                ruled_outputs.append(res_ruled)

            if len(ruled_outputs) == 1:
                return ruled_outputs[0]
            primary_ruled = dict(ruled_outputs[0])
            primary_ruled["tables"] = ruled_outputs
            primary_ruled["table_count"] = len(ruled_outputs)
            return primary_ruled

        # 3. Borderless / three-line fallback via word-level x-projection clustering
        split_segments, single_y_cut = (
            _split_borderless_segments_by_headings(all_words) if bbox is None else ([], None)
        )
        if bbox is None and len(split_segments) >= 2:
            split_results: list[dict[str, Any]] = []
            for seg_idx, seg in enumerate(split_segments, start=1):
                seg_words = seg["words"]
                seg_rows, seg_cols, seg_glued = _reconstruct_x_projection(seg_words)
                seg_bbox = _round_bbox([
                    min(float(w[0]) for w in seg_words),
                    min(float(w[1]) for w in seg_words),
                    max(float(w[2]) for w in seg_words),
                    max(float(w[3]) for w in seg_words),
                ])
                seg_tid = f"pdf_p{page}_t{seg_idx}"
                seg_hdrs, page_lines, above_raw, below_raw = _derive_pdf_col_headers_and_raw_lines(
                    pg,
                    seg_rows,
                    seg_bbox,
                    clip_tuple,
                    max_below_y=seg["y_cut"],
                    min_above_y=seg["y_start"],
                )
                seg_role = _classify_pdf_table_role(
                    page_lines=page_lines,
                    above_raw=above_raw,
                    explicit_heading=seg["heading"],
                    col_headers=seg_hdrs,
                    grid_rows=seg_rows,
                    graph=graph,
                    form=form,
                    industry=industry,
                    inherited_title=inherited_title if seg_idx == 1 and not seg["heading"] else None,
                    inherited_headers=inherited_headers if seg_idx == 1 else None,
                    table_y0=float(seg_bbox[1]) if seg_bbox else None,
                    table_bbox=seg_bbox,
                    page_width=float(pg.rect.width),
                    page_height=float(pg.rect.height),
                )
                _register_grid_cells(
                    seg_rows,
                    page,
                    registry,
                    table_id=seg_tid,
                    source_role=seg_role.source_role,
                    source_title=seg_role.source_title or None,
                )
                seg_warn = _detect_collapsed_row_labels(seg_rows)
                seg_hdrs, above_ctx, footnotes = _build_pdf_table_context_and_headers(
                    pg,
                    seg_rows,
                    seg_bbox,
                    clip_tuple,
                    page,
                    registry,
                    table_id=seg_tid,
                    table_role=seg_role,
                    above_raw_override=above_raw,
                    below_raw_override=below_raw,
                    col_headers_override=seg_hdrs,
                    max_below_y=seg["y_cut"],
                    graph=graph,
                    form=form,
                    industry=industry,
                )
                seg_out: dict[str, Any] = {
                    "page": page,
                    "table_id": seg_tid,
                    "method": "x_projection",
                    "bbox": seg_bbox,
                    "col_bounds": seg_cols,
                    "row_count": len(seg_rows),
                    "col_count": len(seg_cols),
                    "column_headers": seg_hdrs,
                    "above_table_context": above_ctx,
                    "table_footnotes": footnotes,
                    "rows": seg_rows,
                    "grid": [[c["text"] for c in row] for row in seg_rows],
                    "glued_columns_suspected": bool(seg_glued),
                    "glued_columns_detected": bool(seg_glued),
                    "glued_column_diagnostics": seg_glued,
                    "source_role": seg_role.source_role,
                    "source_title": seg_role.source_title,
                    "source_scope_hint": seg_role.source_scope_hint,
                    "allowed_sections": list(seg_role.allowed_sections),
                }
                if seg_warn:
                    seg_out["row_alignment_warning"] = seg_warn
                split_results.append(seg_out)
            primary = dict(split_results[0])
            primary["tables"] = split_results
            primary["table_count"] = len(split_results)
            return primary

        proj_rows, proj_cols, proj_glued = _reconstruct_x_projection(all_words)
        table_bbox = (
            _round_bbox([
                min(float(w[0]) for w in all_words),
                min(float(w[1]) for w in all_words),
                max(float(w[2]) for w in all_words),
                max(float(w[3]) for w in all_words),
            ])
            if all_words
            else _round_bbox(clip_tuple)
        )
        table_id = f"pdf_p{page}_t1"
        explicit_single_heading = split_segments[0]["heading"] if split_segments else ""
        col_headers, page_lines, above_raw, below_raw = _derive_pdf_col_headers_and_raw_lines(
            pg, proj_rows, table_bbox, clip_tuple, max_below_y=single_y_cut
        )
        tbl_role = _classify_pdf_table_role(
            page_lines=page_lines,
            above_raw=above_raw,
            explicit_heading=explicit_single_heading,
            col_headers=col_headers,
            grid_rows=proj_rows,
            graph=graph,
            form=form,
            industry=industry,
            inherited_title=inherited_title,
            inherited_headers=inherited_headers,
            table_y0=float(table_bbox[1]) if table_bbox else None,
            table_bbox=table_bbox,
            page_width=float(pg.rect.width),
            page_height=float(pg.rect.height),
        )
        _register_grid_cells(
            proj_rows,
            page,
            registry,
            table_id=table_id,
            source_role=tbl_role.source_role,
            source_title=tbl_role.source_title or None,
        )
        row_warn_p = _detect_collapsed_row_labels(proj_rows)
        col_headers, above_ctx, footnotes = _build_pdf_table_context_and_headers(
            pg,
            proj_rows,
            table_bbox,
            clip_tuple,
            page,
            registry,
            table_id=table_id,
            table_role=tbl_role,
            above_raw_override=above_raw,
            below_raw_override=below_raw,
            col_headers_override=col_headers,
            max_below_y=single_y_cut,
            graph=graph,
            form=form,
            industry=industry,
        )
        res_proj: dict[str, Any] = {
            "page": page,
            "table_id": table_id,
            "method": "x_projection",
            "bbox": table_bbox,
            "col_bounds": proj_cols,
            "row_count": len(proj_rows),
            "col_count": len(proj_cols),
            "column_headers": col_headers,
            "above_table_context": above_ctx,
            "table_footnotes": footnotes,
            "rows": proj_rows,
            "grid": [[c["text"] for c in row] for row in proj_rows],
            "glued_columns_suspected": bool(proj_glued),
            "glued_columns_detected": bool(proj_glued),
            "glued_column_diagnostics": proj_glued,
            "source_role": tbl_role.source_role,
            "source_title": tbl_role.source_title,
            "source_scope_hint": tbl_role.source_scope_hint,
            "allowed_sections": list(tbl_role.allowed_sections),
        }
        if row_warn_p:
            res_proj["row_alignment_warning"] = row_warn_p
        return res_proj


def render_crop(
    pdf_path: Path | str,
    page: int,
    *,
    bbox: Optional[tuple[float, float, float, float]] = None,
    dpi: int = 300,
    max_dim: int = 1800,
    registry: Optional[EvidenceRegistry] = None,
) -> dict[str, Any]:
    """Render a 1-indexed PDF page or bbox crop to PNG bytes + base64, clamped to `max_dim`."""
    if dpi <= 0:
        raise ValueError(f"dpi must be positive, got {dpi}")
    if max_dim <= 0:
        raise ValueError(f"max_dim must be positive, got {max_dim}")
    # Silently clamp model-supplied parameters to safe server-side bounds.
    dpi = max(_MIN_CROP_DPI, min(_MAX_CROP_DPI, int(dpi)))
    max_dim = max(_MIN_CROP_DIM, min(_MAX_CROP_DIM, int(max_dim)))

    path = Path(pdf_path)
    with pymupdf.open(str(path)) as doc:
        page_count = doc.page_count
        if page < 1 or page > page_count:
            raise ValueError(f"Page {page} out of range 1..{page_count}")
        pg = doc[page - 1]
        clip = (pymupdf.Rect(*bbox) & pg.rect) if bbox is not None else pg.rect
        if clip.is_empty or clip.width <= 0 or clip.height <= 0:
            raise ValueError(f"Invalid or empty crop bbox: {bbox!r}")

        scale = float(dpi) / 72.0
        proj_max = max(clip.width * scale, clip.height * scale)
        if proj_max > max_dim:
            scale *= float(max_dim) / proj_max

        pix = pg.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=clip, alpha=False)
        if max(pix.width, pix.height) > max_dim:
            scale *= float(max_dim - 1) / float(max(pix.width, pix.height))
            pix = pg.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=clip, alpha=False)

        png_bytes = pix.tobytes("png")
        crop_sha256 = hashlib.sha256(png_bytes).hexdigest()
        b64_str = base64.b64encode(png_bytes).decode("ascii")
        norm_bbox = _round_bbox([clip.x0, clip.y0, clip.x1, clip.y1])

        ref_id: Optional[str] = None
        if registry is not None:
            ref = registry.register(
                "pdf_crop",
                text="",
                page=page,
                bbox=tuple(norm_bbox),  # type: ignore[arg-type]
                crop_sha256=crop_sha256,
            )
            ref_id = ref.ref_id

        return {
            "page": page,
            "bbox": norm_bbox,
            "dpi": dpi,
            "effective_dpi": round(scale * 72.0, 2),
            "width": int(pix.width),
            "height": int(pix.height),
            "png_bytes": png_bytes,
            "base64_png": b64_str,
            "data_url": f"data:image/png;base64,{b64_str}",
            "crop_sha256": crop_sha256,
            "ref_id": ref_id,
        }


# ---------------------------------------------------------------------------
# Track 0 Native PDF Cross-Source Period Re-Verifier
# ---------------------------------------------------------------------------

_PDF_TRAD_TRANS = str.maketrans(
    "產運營運興規劃籌變結達預項業轉資電廠設備續後發裝節階進關時車線儲復經滿為與無個體機幣萬億圓歐鎊韓臺門稅銀行總計銷採購戶餘額貸淨利潤股東長匯國區場類對週覆蓋係統評構佈況帳賬算應權債險聯異動減增損兌際礎決訊務績",
    "产运运营兴规划筹变结达预项业转资电厂设备续后发装节阶进关时车线储复经满为与无个体机币万亿元欧镑韩台门税银行总计销采购户余额贷净利润股东长汇国区场类对周覆盖系统评构布况帐账算应权债险联异动减增损兑际础决讯务绩",
)

_PDF_ISO_DATE_RE = re.compile(r"(?<!\d)(20\d{2})-(\d{2})-(\d{2})(?!\d)")
_PDF_YEAR_RE = re.compile(r"(?<!\d)(20\d{2})(?!\d)")
_PDF_ZH_YEAR_RE = re.compile(r"(?<!\d)(20\d{2})(?=年|年度|财年|全年)")
_PDF_FY_YEAR_RE = re.compile(r"(?:^|[^a-z0-9])fy\s*(20\d{2})(?!\d)", re.I)

_PDF_MONTH_NAMES: dict[int, tuple[str, ...]] = {
    1: ("january", "jan"),
    2: ("february", "feb"),
    3: ("march", "mar"),
    4: ("april", "apr"),
    5: ("may",),
    6: ("june", "jun"),
    7: ("july", "jul"),
    8: ("august", "aug"),
    9: ("september", "sept", "sep"),
    10: ("october", "oct"),
    11: ("november", "nov"),
    12: ("december", "dec"),
}

_PDF_ENTITY_STOP_EN = frozenset({
    "the", "and", "for", "with", "from", "inc", "ltd", "llc", "plc", "corp",
    "company", "group", "total", "other", "others", "segment", "business",
    "products", "product", "services", "service", "revenue", "revenues",
    "income", "cost", "profit", "assets", "data", "operations",
})
_PDF_ENTITY_STOP_ZH = frozenset({
    "产品", "项目", "工程", "公司", "业务", "分部", "地区", "其他", "其它",
    "合计", "总计", "小计", "其中", "集团", "基地", "产能",
})
_PDF_ENTITY_SUFFIX_RE = re.compile(
    r"(?:工程|项目|基地|产品|业务|分部|板块|系列|车间|生产线|收入|销售)$"
)
_PDF_METRIC_LABEL_SYNONYMS: dict[str, tuple[str, ...]] = {
    "revenue": ("revenue", "revenues", "sales", "营业收入", "营业总收入", "主营业务收入", "收入"),
    "net_income": ("net income", "net profit", "净利润", "期内溢利", "年度溢利"),
    "operating_income": ("operating income", "operating profit", "营业利润", "经营利润", "经营溢利", "分部业绩"),
    "gross_profit": ("gross profit", "毛利", "毛利润"),
    "gross_margin": ("gross margin", "毛利率"),
    "cost": ("cost of sales", "cost of revenue", "营业成本", "销售成本"),
    "pretax_income": ("profit before tax", "income before tax", "利润总额", "税前利润", "除税前溢利"),
    "long_lived_assets": ("long-lived assets", "long lived assets", "长期资产", "非流动资产"),
}

_PDF_CAPACITY_PHYSICAL_FIELDS: tuple[tuple[str, str], ...] = (
    ("capacity_value", "capacity"),
    ("capacity_value_design", "capacity"),
    ("capacity_value_actual", "capacity"),
    ("capacity_under_construction", "capacity"),
    ("production_volume", "production"),
    ("sales_volume", "production"),
    ("inventory_volume", "production"),
)
_PDF_CAPACITY_MONEY_FIELDS: tuple[str, ...] = (
    "investment_amount",
    "investment_amount_planned",
    "investment_amount_reported",
    "investment_amount_accumulated",
    "transfer_to_fixed_assets",
)
_PDF_CAPACITY_RATIO_FIELDS: tuple[str, ...] = (
    "capacity_utilization_rate",
    "shareholding_percentage",
    "project_progress",
)
_PDF_OVERSEA_VALUE_KEYS: tuple[str, ...] = (
    "value",
    "raw_value",
    "revenue",
    "sales_revenue",
    "cost",
    "gross_profit",
    "operating_income",
    "net_income",
    "amount",
)
_PDF_MONETARY_UNIT_RE = re.compile(
    r"元|人民币|港元|港币|美元|欧元|英镑|日元|cny|rmb|usd|hkd|eur|gbp|jpy|cad|aud|dollar|[$¥￥€£]",
    re.I,
)
_PDF_WAN_RE = re.compile(r"万元|万(?!吨|台|套|件|辆|个|米|千瓦)")
_PDF_QIAN_RE = re.compile(r"千元|千(?!瓦|米|克|升)|thousands?|'000", re.I)
_PDF_SCALED_MONETARY_RE = re.compile(
    r"万元|千元|百万元|亿元|十亿元|thousands?|millions?|billions?|'000|\b(?:k|m|mn|bn)\b",
    re.I,
)
_PDF_RATIO_UNIT_RE = re.compile(r"%|percent|pct|ratio|百分比|百分点", re.I)


def _pdf_fold_text(text: Any) -> str:
    s = unicodedata.normalize("NFKC", str(text or "")).translate(_PDF_TRAD_TRANS)
    return s.casefold()


def _pdf_parse_decimal(raw: Any) -> Optional[Decimal]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    if isinstance(raw, (int, float)):
        if not math.isfinite(float(raw)):
            return None
        try:
            return Decimal(str(raw))
        except InvalidOperation:
            return None
    s = unicodedata.normalize("NFKC", str(raw)).strip()
    if not s:
        return None
    s = re.sub(r"^(?:approximately|approx\.?|about|roughly|~)\s*", "", s, flags=re.I)
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1].strip()
    s = re.sub(r"^(?:US\$|HK\$|A\$|C\$|[$¥￥€£])\s*", "", s, flags=re.I)
    s = re.sub(r"[%％]\s*$", "", s)
    s = s.replace(",", "").replace("，", "").replace(" ", "")
    if not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", s):
        return None
    try:
        dec = Decimal(s)
    except InvalidOperation:
        return None
    if neg and dec > 0:
        dec = -dec
    return dec if dec.is_finite() else None


def _pdf_with_commas(num_str: str) -> str:
    int_part, dot, frac_part = num_str.partition(".")
    try:
        formatted_int = f"{int(int_part):,}"
    except ValueError:
        return num_str
    return f"{formatted_int}.{frac_part}" if dot else formatted_int


def _pdf_format_decimal_tokens(val: Decimal) -> list[str]:
    aval = abs(val)
    if not aval.is_finite():
        return []
    if aval == 0:
        return ["0", "0.0", "0.00"]

    out: list[str] = []

    def _add(s: str) -> None:
        if s and s not in out:
            out.append(s)
        c = _pdf_with_commas(s)
        if c and c not in out:
            out.append(c)

    # Canonical normalized representation without scientific notation or trailing zeros
    norm_str = format(aval.normalize(), "f")
    if "." in norm_str:
        norm_str = norm_str.rstrip("0").rstrip(".")
    _add(norm_str)

    if aval == aval.to_integral_value():
        s_int = str(int(aval))
        _add(s_int)
        _add(f"{s_int}.0")
        _add(f"{s_int}.00")
    else:
        for places in ("0.01", "0.1", "0.001"):
            try:
                q = aval.quantize(Decimal(places), rounding=ROUND_HALF_UP)
            except InvalidOperation:
                continue
            if q > 0 and abs(q - aval) <= aval * Decimal("0.001"):
                _add(format(q, "f"))
                q_trim = format(q.normalize(), "f")
                if "." in q_trim:
                    q_trim = q_trim.rstrip("0").rstrip(".")
                _add(q_trim)
        # Integer rounding if very close (<= 0.1% relative difference)
        q_int = aval.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        if q_int > 0 and abs(q_int - aval) <= aval * Decimal("0.001"):
            _add(str(int(q_int)))
    return out


def _pdf_build_value_token_groups(
    value_specs: Sequence[tuple[Any, str, bool, bool]],
) -> list[list[tuple[str, str]]]:
    """Build per-field list of ``(token_str, scale_kind)`` candidates for PDF matching."""
    groups: list[list[tuple[str, str]]] = []
    for raw_val, unit_str, is_monetary, is_ratio in value_specs:
        d_val = _pdf_parse_decimal(raw_val)
        if d_val is None:
            continue
        unit_folded = _pdf_fold_text(unit_str)
        is_r = is_ratio or bool(_PDF_RATIO_UNIT_RE.search(unit_folded)) or (
            isinstance(raw_val, str) and raw_val.strip().endswith(("%", "％"))
        )
        is_m = (not is_r) and (is_monetary or bool(_PDF_MONETARY_UNIT_RE.search(unit_folded)))
        has_wan = bool(_PDF_WAN_RE.search(unit_folded))
        has_qian = bool(_PDF_QIAN_RE.search(unit_folded))

        cands: list[tuple[str, str]] = []
        seen: set[str] = set()

        def _push(tokens: Sequence[str], kind: str) -> None:
            for tok in tokens:
                if tok not in seen:
                    seen.add(tok)
                    cands.append((tok, kind))

        # Preserve raw printed numeric string when given as text
        if isinstance(raw_val, str):
            raw_clean = re.sub(r"^(?:US\$|HK\$|[$¥￥€£+-])\s*", "", unicodedata.normalize("NFKC", raw_val).strip())
            raw_clean = raw_clean.strip("() ").rstrip("%％").strip()
            if re.fullmatch(r"\d[\d,]*(?:\.\d+)?", raw_clean):
                _push([raw_clean, raw_clean.replace(",", "")], "1x")

        _push(_pdf_format_decimal_tokens(d_val), "1x")

        if is_r and Decimal("0") < abs(d_val) <= Decimal("1"):
            _push(_pdf_format_decimal_tokens(d_val * Decimal("100")), "ratio_pct")

        if is_m:
            unit_is_scaled = bool(_PDF_SCALED_MONETARY_RE.search(unit_folded))
            # 0.0001x (万元) and 0.001x (千元) when value is in base monetary units
            if not unit_is_scaled and abs(d_val) >= Decimal("100"):
                wan_val = d_val * Decimal("0.0001")
                if abs(wan_val) >= Decimal("0.01"):
                    _push(_pdf_format_decimal_tokens(wan_val), "0.0001x")
                qian_val = d_val * Decimal("0.001")
                if abs(qian_val) >= Decimal("0.01"):
                    _push(_pdf_format_decimal_tokens(qian_val), "0.001x")
            if has_wan:
                _push(_pdf_format_decimal_tokens(d_val * Decimal("10000")), "10000x")
            if has_qian:
                _push(_pdf_format_decimal_tokens(d_val * Decimal("1000")), "1000x")

        if cands:
            groups.append(cands)
    return groups


def _pdf_resolve_target_period(
    raw_period: str,
    info_as_of: Any,
    effective_context: dict[str, Any],
) -> Optional[dict[str, Any]]:
    expected: Optional[dict[str, Any]] = None
    if raw_period:
        try:
            expected = fact_window(raw_period, effective_context)
        except (ValueError, TypeError):
            expected = None
        if expected is None:
            try:
                expected = window(raw_period)
            except (ValueError, TypeError):
                expected = None

    period_end = str((expected or {}).get("period_end") or "").strip()[:10]
    if not _PDF_ISO_DATE_RE.fullmatch(period_end):
        m_iso = _PDF_ISO_DATE_RE.search(str(raw_period or "")) or _PDF_ISO_DATE_RE.search(str(info_as_of or ""))
        period_end = m_iso.group(0) if m_iso else ""

    period_type = str((expected or {}).get("period_type") or "").upper()
    period_months = (expected or {}).get("period_months")

    target_year = period_end[:4] if len(period_end) >= 4 else ""
    if not target_year and expected:
        fy_lbl = str(expected.get("fiscal_year_label") or "")
        m_fy = _PDF_YEAR_RE.search(fy_lbl)
        if m_fy:
            target_year = m_fy.group(1)
    if not target_year:
        m_y = _PDF_YEAR_RE.search(str(raw_period or ""))
        if m_y:
            target_year = m_y.group(1)

    if not period_end and not target_year:
        return None
    return {
        "period_end": period_end,
        "period_type": period_type,
        "period_months": period_months,
        "target_year": target_year,
    }


def _pdf_index_page(pg: Any, page_num: int) -> dict[str, Any]:
    raw_text = pg.get_text("text") or ""
    page_sha256 = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    nfkc = unicodedata.normalize("NFKC", raw_text)
    space_text = re.sub(r"\s+", " ", nfkc).strip()
    # Rejoin digits wrapped across commas/decimals without gluing adjacent table columns
    num_text = re.sub(r"([,.])\s+(?=\d)", r"\1", nfkc)
    num_text = re.sub(r"(?<=\d)\s+(?=[,.]\d)", "", num_text)
    num_text = re.sub(r"\s+", " ", num_text).strip()

    space_folded = space_text.translate(_PDF_TRAD_TRANS).casefold()
    compact_folded = re.sub(r"\s+", "", space_folded)

    years: set[str] = set(_PDF_YEAR_RE.findall(space_folded))
    years.update(_PDF_ZH_YEAR_RE.findall(compact_folded))
    years.update(_PDF_FY_YEAR_RE.findall(space_folded))
    years.update(_PDF_FY_YEAR_RE.findall(compact_folded))

    return {
        "page": page_num,
        "page_sha256": page_sha256,
        "space_text": space_text,
        "num_text": num_text,
        "space_folded": space_folded,
        "compact_folded": compact_folded,
        "years": years,
    }


def _pdf_page_matches_period(
    page_info: dict[str, Any],
    target_period: dict[str, Any],
    report_period_kind: str = "",
) -> bool:
    compact = page_info["compact_folded"]
    period_end = target_period.get("period_end") or ""
    target_year = target_period.get("target_year") or ""
    period_type = target_period.get("period_type") or ""
    period_months = target_period.get("period_months")

    month_day_hit = False
    if period_end and _PDF_ISO_DATE_RE.fullmatch(period_end):
        y_s, m_s, d_s = period_end.split("-")
        y, m, d = int(y_s), int(m_s), int(d_s)
        exact_dates = [
            f"{y}-{m:02d}-{d:02d}",
            f"{y}/{m:02d}/{d:02d}",
            f"{y}.{m:02d}.{d:02d}",
            f"{y}/{m}/{d}",
            f"{y}.{m}.{d}",
            f"{y}年{m}月{d}日",
            f"{y}年{m:02d}月{d:02d}日",
        ]
        md_tokens = [f"{m}月{d}日", f"{m:02d}月{d:02d}日"]
        for mname in _PDF_MONTH_NAMES.get(m, ()):
            exact_dates.extend([
                f"{mname}{d},{y}",
                f"{mname}{d}{y}",
                f"{d}{mname}{y}",
                f"{d}{mname},{y}",
            ])
            md_tokens.extend([f"{mname}{d}", f"{d}{mname}"])
        if any(dt in compact for dt in exact_dates):
            return True
        month_day_hit = any(md in compact for md in md_tokens)

    if not target_year or target_year not in page_info["years"]:
        return False

    if period_type == "Q" or period_months == 3:
        if month_day_hit or report_period_kind == "Q":
            return True
        return any(
            cue in compact
            for cue in ("q1", "q2", "q3", "q4", "quarter", "threemonths", "3months", "季度", "三个月")
        )
    if period_type == "YTD" or period_months in (6, 9):
        if month_day_hit or report_period_kind == "YTD":
            return True
        return any(
            cue in compact
            for cue in (
                "sixmonths", "6months", "ninemonths", "9months", "interim",
                "半年度", "上半年", "中期", "h1", "1h", "六个月", "九个月", "1-6月", "1至6月", "1-9月", "1至9月",
            )
        )
    return True


def _pdf_page_matches_entity(page_info: dict[str, Any], labels: Sequence[str]) -> bool:
    if not labels:
        return False
    compact_page = page_info["compact_folded"]
    expanded: list[str] = []
    for lbl in labels:
        s = str(lbl or "").strip()
        if not s:
            continue
        expanded.append(s)
        folded_key = re.sub(r"\s+", "_", _pdf_fold_text(s))
        for syn in _PDF_METRIC_LABEL_SYNONYMS.get(folded_key, ()):
            expanded.append(syn)

    for lbl in expanded:
        folded = _pdf_fold_text(lbl)
        compact_lbl = re.sub(r"\s+", "", folded)
        if len(compact_lbl) >= 2 and compact_lbl in compact_page:
            return True
        # Strip trailing generic CJK noun suffix (e.g. 工程/项目/产品/业务)
        stem = _PDF_ENTITY_SUFFIX_RE.sub("", compact_lbl)
        if len(stem) >= 2 and stem != compact_lbl and stem in compact_page:
            return True

    # Significant token fallback across provided labels
    tokens: list[tuple[str, bool]] = []  # (token, is_cjk)
    seen_tok: set[str] = set()
    for lbl in expanded:
        folded = _pdf_fold_text(lbl)
        for zh in re.findall(r"[\u4e00-\u9fff]{2,}", folded):
            if zh not in _PDF_ENTITY_STOP_ZH and zh not in seen_tok:
                seen_tok.add(zh)
                tokens.append((zh, True))
        for en in re.findall(r"[a-z0-9]{3,}", folded):
            if en not in _PDF_ENTITY_STOP_EN and not en.isdigit() and en not in seen_tok:
                seen_tok.add(en)
                tokens.append((en, False))

    if not tokens:
        return False
    hits = [tok for tok, _ in tokens if tok in compact_page]
    if not hits:
        return False
    # Require either >= 50% of significant tokens or a distinctive token (CJK>=3 or Latin>=4)
    if len(hits) * 2 >= len(tokens):
        return True
    return any(
        (is_cjk and len(tok) >= 3) or (not is_cjk and len(tok) >= 4)
        for tok, is_cjk in tokens
        if tok in compact_page
    )


def _pdf_page_matched_values(
    page_info: dict[str, Any],
    token_groups: Sequence[Sequence[tuple[str, str]]],
) -> list[str]:
    matched: list[str] = []
    space_txt = page_info["space_text"]
    num_txt = page_info["num_text"]
    compact_folded = page_info["compact_folded"]
    page_has_wan = "万" in compact_folded
    page_has_qian = ("千" in compact_folded) or ("thousand" in compact_folded) or ("'000" in compact_folded)
    for group in token_groups:
        hit_tok: Optional[str] = None
        for tok, kind in group:
            if kind == "0.0001x" and not page_has_wan:
                # Require at least a 2-digit magnitude when the page doesn't explicitly print 万
                if len(re.sub(r"[,.]", "", tok).lstrip("0")) < 2:
                    continue
            if kind == "0.001x" and not page_has_qian:
                if len(re.sub(r"[,.]", "", tok).lstrip("0")) < 2:
                    continue
            pat = rf"(?<![\d.,]){re.escape(tok)}(?!\d|\.\d|,\d)"
            if re.search(pat, space_txt) or re.search(pat, num_txt):
                hit_tok = tok
                break
        if hit_tok is not None:
            matched.append(hit_tok)
    return matched


def reverify_unverified_periods_from_pdf(
    data: dict[str, Any],
    pdf_path: Path | str,
    *,
    graph: str = "auto",
    mutate: bool = True,
    verify_values: bool = True,
) -> dict[str, Any]:
    """Re-verify ``period_evidence.status == 'unverified'`` rows/points against a native PDF.

    Supports both ``capacity`` (``capacity_data[period_key]`` rows) and ``oversea``
    (nested ``periods`` points). A target is upgraded to ``verified_supported`` when
    a native PDF page simultaneously contains:
    (a) the target period's year / end-date header,
    (b) the entity / product / project / segment label (or significant token), and
    (c) when ``verify_values=True``, the exact printed numeric token(s) (formatted
        with/without commas, checking ``1x``, ``0.0001x`` 万元, and ``0.001x`` 千元
        where unit indicates).
    """
    graph_norm = str(graph or "auto").strip().lower()
    include_capacity = graph_norm in {"auto", "capacity"}
    include_oversea = graph_norm in {"auto", "oversea"}

    effective_context = context_from(data) if isinstance(data, dict) else {}
    report_period_kind = str(effective_context.get("report_period_kind") or "").upper()

    targets: list[dict[str, Any]] = []

    if include_capacity and isinstance(data, dict) and isinstance(data.get("capacity_data"), dict):
        for period_key, rows in data["capacity_data"].items():
            if not isinstance(rows, list):
                continue
            for idx, row in enumerate(rows):
                if not isinstance(row, dict):
                    continue
                pe = row.get("period_evidence")
                if not (isinstance(pe, dict) and pe.get("status") == "unverified"):
                    continue
                labels = [
                    str(row.get(k)).strip()
                    for k in ("product", "project_name", "base_name")
                    if row.get(k) is not None and str(row.get(k)).strip()
                ]
                cap_u = str(row.get("capacity_unit") or "").strip()
                prod_u = str(row.get("production_unit") or row.get("amount_unit") or cap_u or "").strip()
                money_u = " ".join(
                    str(row.get(k)).strip()
                    for k in ("amount_unit", "currency_unit", "unit", "currency")
                    if row.get(k) is not None and str(row.get(k)).strip()
                )
                value_specs: list[tuple[Any, str, bool, bool]] = []
                for field_name, u_kind in _PDF_CAPACITY_PHYSICAL_FIELDS:
                    if row.get(field_name) not in (None, ""):
                        value_specs.append((row[field_name], cap_u if u_kind == "capacity" else prod_u, False, False))
                for field_name in _PDF_CAPACITY_MONEY_FIELDS:
                    if row.get(field_name) not in (None, ""):
                        value_specs.append((row[field_name], money_u, True, False))
                for field_name in _PDF_CAPACITY_RATIO_FIELDS:
                    if row.get(field_name) not in (None, ""):
                        value_specs.append((row[field_name], "%", False, True))

                raw_period = str(row.get("period") or period_key or "").strip()
                targets.append({
                    "node": row,
                    "graph": "capacity",
                    "path": f"/capacity_data/{period_key}/{idx}",
                    "raw_period": raw_period,
                    "info_as_of": row.get("info_as_of_date"),
                    "labels": labels,
                    "value_specs": value_specs,
                })

    if include_oversea and isinstance(data, dict):
        def _visit_oversea(
            node: Any,
            path: str,
            inherited_labels: tuple[str, ...] = (),
            inherited_period: Optional[str] = None,
            inherited_unit: Optional[str] = None,
        ) -> None:
            if isinstance(node, list):
                for idx, child in enumerate(node):
                    _visit_oversea(
                        child,
                        f"{path}/{idx}",
                        inherited_labels=inherited_labels,
                        inherited_period=inherited_period,
                        inherited_unit=inherited_unit,
                    )
                return
            if not isinstance(node, dict):
                return

            local_labels = [
                str(node.get(k)).strip()
                for k in ("segment_name", "product_name", "region", "name", "metric_name", "category")
                if node.get(k) is not None and str(node.get(k)).strip()
            ]
            next_labels = tuple(dict.fromkeys([*local_labels, *inherited_labels]))

            node_unit_parts = [
                str(node.get(k)).strip()
                for k in ("unit", "currency", "scale", "table_unit", "amount_unit", "value_unit")
                if node.get(k) is not None and str(node.get(k)).strip()
            ]
            next_unit = " ".join(node_unit_parts) if node_unit_parts else inherited_unit

            pe = node.get("period_evidence")
            if isinstance(pe, dict) and pe.get("status") == "unverified":
                raw_period = str(node.get("period") or node.get("time_period") or inherited_period or "").strip()
                unit_str = next_unit or ""
                is_m_hint = bool(_PDF_MONETARY_UNIT_RE.search(_pdf_fold_text(unit_str))) or any(
                    _pdf_fold_text(lbl) in {"revenue", "cost", "gross_profit", "operating_income", "net_income", "pretax_income", "long_lived_assets"}
                    for lbl in next_labels
                )
                value_specs: list[tuple[Any, str, bool, bool]] = []
                for vk in _PDF_OVERSEA_VALUE_KEYS:
                    if node.get(vk) not in (None, ""):
                        value_specs.append((node[vk], unit_str, is_m_hint, False))
                targets.append({
                    "node": node,
                    "graph": "oversea",
                    "path": path,
                    "raw_period": raw_period,
                    "info_as_of": node.get("period_end"),
                    "labels": list(next_labels),
                    "value_specs": value_specs,
                })

            for key, child in list(node.items()):
                if key in _WALK_SKIP_KEYS or key == "capacity_data":
                    continue
                child_labels = next_labels
                if path == "/financial_performance" or path.startswith("/financial_performance/"):
                    if key not in {"periods", "unit", "currency", "scale", "description", "notes"}:
                        child_labels = tuple(dict.fromkeys([str(key), *next_labels]))
                _visit_oversea(
                    child,
                    f"{path}/{key}",
                    inherited_labels=child_labels,
                    inherited_period=inherited_period,
                    inherited_unit=next_unit,
                )

        _visit_oversea(data, "")

    path_obj = Path(pdf_path)
    pages: list[dict[str, Any]] = []
    with pymupdf.open(str(path_obj)) as doc:
        pages_scanned = doc.page_count
        if targets:
            for p_idx in range(pages_scanned):
                pages.append(_pdf_index_page(doc[p_idx], p_idx + 1))

    checked_unverified = len(targets)
    verified_supported = 0
    refuted_mismatch = 0
    still_unverified = 0
    details: list[dict[str, Any]] = []

    for tgt in targets:
        raw_period = tgt["raw_period"]
        labels = tgt["labels"]
        primary_label = labels[0] if labels else ""
        target_period = _pdf_resolve_target_period(raw_period, tgt["info_as_of"], effective_context)
        token_groups = _pdf_build_value_token_groups(tgt["value_specs"]) if verify_values else []

        if target_period is None or (verify_values and not token_groups):
            still_unverified += 1
            details.append({
                "path": tgt["path"],
                "graph": tgt["graph"],
                "period": raw_period,
                "entity": primary_label,
                "outcome": "still_unverified",
                "page": None,
                "page_sha256": None,
                "matched_values": [],
            })
            continue

        best_match: Optional[tuple[int, dict[str, Any], list[str]]] = None
        contradicting_page: Optional[tuple[dict[str, Any], list[str]]] = None
        target_year = target_period.get("target_year") or ""

        for page_info in pages:
            if not _pdf_page_matches_entity(page_info, labels):
                continue
            matched_vals = _pdf_page_matched_values(page_info, token_groups) if verify_values else []
            if verify_values and not matched_vals:
                continue
            if _pdf_page_matches_period(page_info, target_period, report_period_kind=report_period_kind):
                score = len(matched_vals) if verify_values else 1
                if best_match is None or score > best_match[0]:
                    best_match = (score, page_info, matched_vals)
            elif verify_values and target_year:
                other_years = page_info["years"] - {target_year}
                if other_years and target_year not in page_info["years"] and contradicting_page is None:
                    contradicting_page = (page_info, matched_vals)

        if best_match is not None:
            _, pg_info, matched_vals = best_match
            verified_supported += 1
            if mutate:
                tgt["node"]["period_evidence"] = {
                    "status": "supported",
                    "verified_by": "pdf_native_cross_source",
                    "page": pg_info["page"],
                    "page_sha256": pg_info["page_sha256"],
                }
            details.append({
                "path": tgt["path"],
                "graph": tgt["graph"],
                "period": raw_period,
                "entity": primary_label,
                "outcome": "verified_supported",
                "page": pg_info["page"],
                "page_sha256": pg_info["page_sha256"],
                "matched_values": matched_vals,
            })
        elif contradicting_page is not None:
            pg_info, matched_vals = contradicting_page
            refuted_mismatch += 1
            details.append({
                "path": tgt["path"],
                "graph": tgt["graph"],
                "period": raw_period,
                "entity": primary_label,
                "outcome": "refuted_mismatch",
                "page": pg_info["page"],
                "page_sha256": pg_info["page_sha256"],
                "matched_values": matched_vals,
            })
        else:
            still_unverified += 1
            details.append({
                "path": tgt["path"],
                "graph": tgt["graph"],
                "period": raw_period,
                "entity": primary_label,
                "outcome": "still_unverified",
                "page": None,
                "page_sha256": None,
                "matched_values": [],
            })

    return {
        "checked_unverified": checked_unverified,
        "verified_supported": verified_supported,
        "refuted_mismatch": refuted_mismatch,
        "still_unverified": still_unverified,
        "pages_scanned": pages_scanned,
        "details": details,
    }

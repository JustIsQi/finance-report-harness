"""Read-only SEC HTML & Inline XBRL (iXBRL) parser, table extractor, and period reverifier."""
from __future__ import annotations

import calendar
from collections import OrderedDict
from collections.abc import Set as AbstractSet
from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
import re
import threading
import time
from typing import Any, Mapping, Optional

from bs4 import BeautifulSoup, CData, NavigableString, Tag

from finance_report_harness.doc_tools._safe_regex import (
    DEFAULT_SEARCH_TIMEOUT_SECONDS,
    compile_safe_search_pattern,
)
from finance_report_harness.doc_tools.evidence_registry import (
    EvidenceRegistry,
    _extract_numeric_tokens,
    _parse_numeric_token,
)
from finance_report_harness.doc_tools.source_role import (
    _ACCOUNT_SUBTABLE_RE,
    _PARENT_NOTES_START_RE,
    _PARENT_SUPPLY_NOTE_RE,
    classify_block_source_role,
    classify_sec_exhibit_number,
)
from finance_report_harness.period_evidence import _WALK_SKIP_KEYS, _compatible
from finance_report_harness.report_periods import DATE_RE, MONTH_WORD, context_from, fact_window, window

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_COMPOUND_MONTHS_RE = re.compile(
    r"\b(?P<first>three|six|nine|3|6|9)\s+and\s+(?P<second>three|six|nine|3|6|9)\s+months?\s+ended\b",
    re.I,
)
_ZH_MD_ENDED_RE = re.compile(
    r"截至\s*(?P<md>\d{1,2}\s*月\s*\d{1,2}\s*日)\s*(?:止\s*)?"
    r"(?P<dur>年度|全年|财年|財年|(?:十二|九|六|三|12|9|6|3)[个個]月|中期|半年度|季度)"
)
_YEAR_CELL_RE = re.compile(r"^(?:FY\s*)?(20\d{2})\s*年?$", re.I)
_MD_CELL_RE = re.compile(rf"^(?P<md>{MONTH_WORD}\s*\d{{1,2}}(?:st|nd|rd|th)?|\d{{1,2}}(?:st|nd|rd|th)?\s+{MONTH_WORD})\s*,?\s*$", re.I)
_NON_YEAR_NUMERIC_RE = re.compile(r"^[\s($¥￥€£+-]*\d[\d,]*(?:\.\d+)?[)%％\s]*$")
_SEC_HEADING_RE = re.compile(
    r"^(?:PART\s+[IVX]+\b|ITEM\s+\d+[A-Z]?\.?|NOTE\s+\d+\b|"
    r"(?:UNAUDITED\s+)?(?:INTERIM\s+)?(?:CONDENSED\s+)?CONSOLIDATED\s+STATEMENTS?\s+OF\b|"
    r"SEGMENT\s+INFORMATION\b|第[一二三四五六七八九十\d]+[节節章]\s*)",
    re.I,
)
_ZERO_DASH_TOKENS = frozenset({"-", "—", "–", "−", "--"})
_HTML_SUP_FOOTNOTE_RE = re.compile(
    r"^(?:\(\s*\d{1,2}\s*\)|\[\s*\d{1,2}\s*\]|\d{1,2}(?:\s*[,，/]\s*\d{1,2})*|[*†‡#]+|\(\s*[a-zivx]{1,4}\s*\))$",
    re.I,
)
_HTML_UNIT_EXPONENT_PREFIX_RE = re.compile(r"(?:^|[\s/(])(?:k?m|cm|mm|ft|yd|in)$", re.I)
_HTML_BARE_DIGITS_LIST_RE = re.compile(r"^\d{1,2}(?:\s*[,，/]\s*\d{1,2})*$")
_CSS_HIDDEN_RE = re.compile(
    r"(?:display\s*:\s*none|visibility\s*:\s*hidden|"
    r"opacity\s*:\s*0(?:\.0+)?(?:\s*;|$)|"
    r"font-size\s*:\s*0(?:px|pt|em|rem|%)?(?:\s*;|$))",
    re.I,
)
_SEGMENT_AXIS_LOCAL_RE = re.compile(r"(?:StatementBusinessSegmentsAxis|SegmentsAxis)$", re.I)
_GEO_AXIS_LOCAL_RE = re.compile(r"(?:StatementGeographicalAxis|EntityGeographicAxis|Geographic.*Axis)$", re.I)
_VALUE_FIELD_KEYS = (
    "value",
    "revenue",
    "sales_revenue",
    "cost",
    "gross_profit",
    "operating_income",
    "net_income",
    "amount",
    "planned_investment",
    "accumulated_investment",
    "capacity",
    "production_volume",
    "sales_volume",
    "raw_value",
)
_ISO_CURRENCY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("USD", re.compile(r"\b(?:USD|US\$|U\.S\.\s*dollars?)\b|US\$", re.I)),
    ("EUR", re.compile(r"\b(?:EUR|euros?)\b|€", re.I)),
    ("GBP", re.compile(r"\b(?:GBP|pounds?\s+sterling)\b|£", re.I)),
    ("HKD", re.compile(r"\b(?:HKD|HK\$)\b|HK\$|港元|港币|港幣", re.I)),
    ("CNY", re.compile(r"\b(?:CNY|RMB)\b|人民币|人民幣", re.I)),
    ("ZAR", re.compile(r"\b(?:ZAR|South\s+African\s+rand)\b", re.I)),
    ("CAD", re.compile(r"\b(?:CAD|C\$|CA\$)\b|C\$|CA\$", re.I)),
    ("JPY", re.compile(r"\b(?:JPY|yen)\b|日元", re.I)),
    ("AUD", re.compile(r"\b(?:AUD|A\$|AU\$)\b|A\$|AU\$", re.I)),
)
_SCALE_HINTS: tuple[tuple[float, re.Pattern[str]], ...] = (
    (1e9, re.compile(r"\b(?:in\s+)?billions?\b|十亿|十億", re.I)),
    (1e8, re.compile(r"亿元|億元|(?<!十)亿(?!元)|(?<!十)億(?!元)")),
    (1e6, re.compile(r"\b(?:in\s+)?millions?\b|百万|百萬", re.I)),
    (1e4, re.compile(r"万元|萬元|(?<!百)万(?!元)|(?<!百)萬(?!元)")),
    (1e3, re.compile(r"\b(?:in\s+)?thousands?\b|千元|千(?!米|克|瓦)", re.I)),
)


def _extract_iso_currency(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    s = str(text)
    found: list[str] = []
    for code, pat in _ISO_CURRENCY_PATTERNS:
        if pat.search(s):
            found.append(code)
    return found[0] if len(found) == 1 else None


def _extract_scale_multiplier(text: Optional[str]) -> Optional[float]:
    if not text:
        return None
    s = str(text)
    for mult, pat in _SCALE_HINTS:
        if pat.search(s):
            return mult
    return None


def _is_css_hidden_node(tag: Tag) -> bool:
    if not isinstance(tag, Tag):
        return False
    if tag.has_attr("hidden"):
        return True
    style = _get_attr(tag, "style")
    if style and _CSS_HIDDEN_RE.search(style):
        return True
    return False


def _has_ixbrl_descendant(tag: Tag) -> bool:
    if not isinstance(tag, Tag):
        return False
    if _tag_prefix(tag.name) in ("ix", "xbrli") or _local_name(tag.name) in (
        "nonfraction",
        "nonnumeric",
        "context",
        "unit",
    ):
        return True
    for child in tag.find_all(True):
        if _tag_prefix(child.name) in ("ix", "xbrli") or _local_name(child.name) in (
            "nonfraction",
            "nonnumeric",
            "context",
            "unit",
        ):
            return True
    return False


def _sha256_str(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _local_name(tag_name: Optional[str]) -> str:
    if not tag_name:
        return ""
    name = str(tag_name)
    if "}" in name:
        name = name.rsplit("}", 1)[1]
    if ":" in name:
        name = name.rsplit(":", 1)[1]
    return name.lower()


def _tag_prefix(tag_name: Optional[str]) -> str:
    if not tag_name:
        return ""
    name = str(tag_name)
    if "}" in name:
        ns = name.split("}", 1)[0].lstrip("{").lower()
        if "inlinexbrl" in ns:
            return "ix"
        if "xbrl.org/2003/instance" in ns:
            return "xbrli"
        if "xbrl.org/2006/xbrldi" in ns:
            return "xbrldi"
        return ""
    if ":" in name:
        return name.split(":", 1)[0].lower()
    return ""


def _get_attr(tag: Tag, *names: str) -> Optional[str]:
    if not isinstance(tag, Tag) or not tag.attrs:
        return None
    lower_map = {str(k).lower(): v for k, v in tag.attrs.items()}
    for name in names:
        val = lower_map.get(name.lower())
        if val is not None:
            if isinstance(val, list):
                return " ".join(str(x) for x in val).strip()
            return str(val).strip()
    return None


def _collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").replace("\u00a0", " ")).strip()


_CONTEXT_OR_UNIT_TAG_RE = re.compile(r"(?:^|:|\})(?:context|unit)$", re.I)
_RESOURCES_TAG_RE = re.compile(r"(?:^|:|\})(?:resources|header)$", re.I)
_HTML_DOC_CACHE_MAX = 24
_HTML_DOC_CACHE_LOCK = threading.Lock()
_HTML_DOC_CACHE: OrderedDict[tuple[int, str], "_ParsedHtmlDoc"] = OrderedDict()
_HTML_DOC_BUILD_LOCKS: dict[tuple[int, str], threading.Lock] = {}


def _parse_soup(html_text: str) -> BeautifulSoup:
    return BeautifulSoup(html_text or "", "lxml")


def _clean_measure(raw: str) -> str:
    text = _collapse_ws(raw)
    if ":" in text:
        return text.rsplit(":", 1)[1].strip()
    return text


def _extract_contexts_and_units(soup: BeautifulSoup) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Extract xbrli:context and xbrli:unit in a single fast pass over iXBRL resource nodes."""
    candidates: list[Tag] = []
    seen_ids: set[int] = set()
    for res_node in soup.find_all(_RESOURCES_TAG_RE):
        if _tag_prefix(res_node.name) == "ix" or _local_name(res_node.name) == "resources":
            for t in res_node.find_all(_CONTEXT_OR_UNIT_TAG_RE):
                tid = id(t)
                if tid not in seen_ids:
                    seen_ids.add(tid)
                    candidates.append(t)
    if not candidates:
        candidates = list(soup.find_all(_CONTEXT_OR_UNIT_TAG_RE))

    contexts: dict[str, dict[str, Any]] = {}
    units: dict[str, str] = {}

    for tag in candidates:
        lname_root = _local_name(tag.name)
        if lname_root == "context":
            ctx_id = _get_attr(tag, "id")
            if not ctx_id:
                continue
            prefix = _tag_prefix(tag.name)
            period_tag = None
            entity_tag = None
            scenario_tag = None
            for child in tag.find_all(True, recursive=False):
                lname = _local_name(child.name)
                if lname == "period":
                    period_tag = child
                elif lname == "entity":
                    entity_tag = child
                elif lname == "scenario":
                    scenario_tag = child
            if period_tag is None and prefix != "xbrli":
                continue

            period_type: Optional[str] = None
            start_date: Optional[str] = None
            end_date: Optional[str] = None
            instant: Optional[str] = None

            if period_tag is not None:
                for pchild in period_tag.find_all(True, recursive=False):
                    plname = _local_name(pchild.name)
                    val = _collapse_ws(pchild.get_text(" ", strip=True))
                    if plname == "startdate" and val:
                        start_date = val[:10] if _ISO_DATE_RE.match(val[:10]) else val
                    elif plname == "enddate" and val:
                        end_date = val[:10] if _ISO_DATE_RE.match(val[:10]) else val
                    elif plname == "instant" and val:
                        instant = val[:10] if _ISO_DATE_RE.match(val[:10]) else val
                if instant:
                    period_type = "instant"
                elif start_date or end_date:
                    period_type = "duration"

            entity_id: Optional[str] = None
            if entity_tag is not None:
                for sub in entity_tag.find_all(True):
                    if _local_name(sub.name) == "identifier":
                        scheme = _collapse_ws(_get_attr(sub, "scheme") or "")
                        ident_val = _collapse_ws(sub.get_text(" ", strip=True))
                        if ident_val:
                            entity_id = f"{scheme}|{ident_val}" if scheme else ident_val
                            break

            dimensions: dict[str, str] = {}
            search_roots = [r for r in (entity_tag, scenario_tag) if r is not None]
            for root in search_roots:
                for member_tag in root.find_all(True):
                    mlname = _local_name(member_tag.name)
                    if mlname in ("explicitmember", "typedmember"):
                        axis = _get_attr(member_tag, "dimension")
                        member = _collapse_ws(member_tag.get_text(" ", strip=True))
                        if axis and member:
                            dimensions[axis] = member

            contexts[ctx_id] = {
                "context_id": ctx_id,
                "entity": entity_id,
                "period_type": period_type,
                "start_date": start_date,
                "end_date": end_date,
                "instant": instant,
                "dimensions": dimensions,
            }
        elif lname_root == "unit":
            unit_id = _get_attr(tag, "id")
            if not unit_id:
                continue
            divide_tag = None
            measures: list[str] = []
            for child in tag.find_all(True, recursive=False):
                clname = _local_name(child.name)
                if clname == "divide":
                    divide_tag = child
                elif clname == "measure":
                    m = _clean_measure(child.get_text(" ", strip=True))
                    if m:
                        measures.append(m)
            if divide_tag is not None:
                nums: list[str] = []
                dens: list[str] = []
                for dchild in divide_tag.find_all(True, recursive=False):
                    dlname = _local_name(dchild.name)
                    if dlname == "unitnumerator":
                        for mtag in dchild.find_all(True):
                            if _local_name(mtag.name) == "measure":
                                m = _clean_measure(mtag.get_text(" ", strip=True))
                                if m:
                                    nums.append(m)
                    elif dlname == "unitdenominator":
                        for mtag in dchild.find_all(True):
                            if _local_name(mtag.name) == "measure":
                                m = _clean_measure(mtag.get_text(" ", strip=True))
                                if m:
                                    dens.append(m)
                if nums and dens:
                    units[unit_id] = f"{'*'.join(nums)}/{'*'.join(dens)}"
            elif measures:
                units[unit_id] = "*".join(measures)

    return contexts, units


class _ParsedHtmlDoc:
    """Read-only cached BeautifulSoup & structural indexes for a single HTML/iXBRL document."""

    def __init__(self, html_text: str, source_sha256: str) -> None:
        self.source_sha256 = source_sha256
        self.soup = _parse_soup(html_text)
        self._lock = threading.RLock()
        self._contexts: Optional[dict[str, dict[str, Any]]] = None
        self._units: Optional[dict[str, str]] = None
        self._top_tables: Optional[list[Tag]] = None
        self._table_id_map: Optional[dict[int, str]] = None
        self._outline: Optional[list[dict[str, Any]]] = None
        self._outline_entries: Optional[list[tuple[dict[str, Any], int, tuple[int, ...], Optional[Tag]]]] = None
        self._search_blocks: Optional[list[tuple[Optional[str], str, Optional[str], str]]] = None
        self._search_block_entries: Optional[
            list[tuple[Tag, int, tuple[int, ...], Optional[str], str, Optional[str]]]
        ] = None
        self._elem_ordinals: Optional[dict[int, int]] = None

    def _ensure_elem_ordinals(self) -> dict[int, int]:
        if self._elem_ordinals is None:
            with self._lock:
                if self._elem_ordinals is None:
                    self._elem_ordinals = {id(tag): idx for idx, tag in enumerate(self.soup.find_all(True))}
        return self._elem_ordinals

    def get_elem_ordinal(self, elem: Any) -> int:
        if elem is None:
            return -1
        return self._ensure_elem_ordinals().get(id(elem), -1)

    def _descendant_ordinals(self, elem: Tag) -> tuple[int, ...]:
        ords = self._ensure_elem_ordinals()
        out: list[int] = []
        for d in elem.find_all(True):
            ov = ords.get(id(d), -1)
            if ov >= 0:
                out.append(ov)
        return tuple(out)

    def get_contexts_and_units(self) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        if self._contexts is None or self._units is None:
            with self._lock:
                if self._contexts is None or self._units is None:
                    self._contexts, self._units = _extract_contexts_and_units(self.soup)
        return self._contexts, self._units

    def get_top_tables(self) -> tuple[list[Tag], dict[int, str]]:
        if self._top_tables is None or self._table_id_map is None:
            with self._lock:
                if self._top_tables is None or self._table_id_map is None:
                    tbls = _top_level_tables(self.soup)
                    self._top_tables = tbls
                    self._table_id_map = {id(tbl): f"table_{idx:04d}" for idx, tbl in enumerate(tbls, start=1)}
        return self._top_tables, self._table_id_map

    def _get_outline_entries(self) -> list[tuple[dict[str, Any], int, tuple[int, ...], Optional[Tag]]]:
        if self._outline_entries is None:
            with self._lock:
                if self._outline_entries is None:
                    _, table_ids = self.get_top_tables()
                    entries: list[tuple[dict[str, Any], int, tuple[int, ...], Optional[Tag]]] = []
                    for elem in self.soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "table", "p", "div"]):
                        if _is_hidden_ancestor(elem):
                            continue
                        tag_l = elem.name.lower()
                        ord_val = self.get_elem_ordinal(elem)
                        if tag_l in ("h1", "h2", "h3", "h4", "h5", "h6"):
                            title = _collapse_ws(elem.get_text(" ", strip=True))
                            if title:
                                entries.append((
                                    {
                                        "kind": "heading",
                                        "id": _get_attr(elem, "id"),
                                        "table_id": None,
                                        "level": int(tag_l[1]),
                                        "title": title[:200],
                                        "tag": tag_l,
                                    },
                                    ord_val,
                                    self._descendant_ordinals(elem),
                                    None,
                                ))
                        elif tag_l == "table":
                            tid = table_ids.get(id(elem))
                            if tid is None:
                                continue
                            rows = [r for r in elem.find_all("tr") if r.find_parent("table") is elem]
                            entries.append((
                                {
                                    "kind": "table",
                                    "id": _get_attr(elem, "id"),
                                    "table_id": tid,
                                    "level": None,
                                    "title": _table_title(elem),
                                    "tag": "table",
                                    "row_count": len(rows),
                                },
                                ord_val,
                                self._descendant_ordinals(elem),
                                elem,
                            ))
                        elif tag_l in ("p", "div"):
                            if elem.find_parent("table") is not None:
                                continue
                            if elem.find(["p", "div", "table", "h1", "h2", "h3", "h4", "h5", "h6"]) is not None:
                                continue
                            title = _collapse_ws(elem.get_text(" ", strip=True))
                            if title and len(title) <= 140 and _SEC_HEADING_RE.match(title):
                                entries.append((
                                    {
                                        "kind": "heading",
                                        "id": _get_attr(elem, "id"),
                                        "table_id": None,
                                        "level": 2,
                                        "title": title,
                                        "tag": tag_l,
                                    },
                                    ord_val,
                                    self._descendant_ordinals(elem),
                                    None,
                                ))
                    self._outline_entries = entries
        return self._outline_entries

    def get_outline(self) -> list[dict[str, Any]]:
        if self._outline is None:
            with self._lock:
                if self._outline is None:
                    self._outline = [dict(item) for item, _, _, _ in self._get_outline_entries()]
        return [dict(item) for item in self._outline]

    def _get_search_block_entries(
        self,
    ) -> list[tuple[Tag, int, tuple[int, ...], Optional[str], str, Optional[str]]]:
        if self._search_block_entries is None:
            with self._lock:
                if self._search_block_entries is None:
                    _, table_id_map = self.get_top_tables()
                    entries: list[tuple[Tag, int, tuple[int, ...], Optional[str], str, Optional[str]]] = []
                    for elem in self.soup.find_all(["tr", "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "caption"]):
                        if _is_hidden_ancestor(elem):
                            continue
                        tag_l = elem.name.lower()
                        if tag_l in ("div", "p") and elem.find(["table", "tr", "p", "div"]) is not None:
                            continue
                        if tag_l != "tr" and elem.find_parent("tr") is not None:
                            continue
                        parent_tbl = elem.find_parent("table")
                        while parent_tbl is not None and parent_tbl.find_parent("table") is not None:
                            parent_tbl = parent_tbl.find_parent("table")
                        tid = table_id_map.get(id(parent_tbl)) if parent_tbl is not None else None
                        dom_id = _get_attr(elem, "id")
                        ord_val = self.get_elem_ordinal(elem)
                        desc_ords = self._descendant_ordinals(elem)
                        entries.append((elem, ord_val, desc_ords, tid, tag_l, dom_id))
                    self._search_block_entries = entries
        return self._search_block_entries

    def get_search_blocks_with_ordinals(self) -> list[tuple[int, Optional[str], str, Optional[str], str]]:
        blocks: list[tuple[int, Optional[str], str, Optional[str], str]] = []
        for elem, ord_val, _desc_ords, tid, tag_l, dom_id in self._get_search_block_entries():
            text = _collapse_ws(elem.get_text(" ", strip=True))
            if not text:
                continue
            blocks.append((ord_val, tid, tag_l, dom_id, text))
        return blocks

    def get_search_blocks(self) -> list[tuple[Optional[str], str, Optional[str], str]]:
        if self._search_blocks is None:
            with self._lock:
                if self._search_blocks is None:
                    self._search_blocks = [
                        (tid, tag_l, dom_id, text)
                        for _, tid, tag_l, dom_id, text in self.get_search_blocks_with_ordinals()
                    ]
        return self._search_blocks


def _get_parsed_html_doc(html_text: str) -> _ParsedHtmlDoc:
    text = html_text or ""
    sha = _sha256_str(text)
    key = (len(text), sha)
    with _HTML_DOC_CACHE_LOCK:
        hit = _HTML_DOC_CACHE.get(key)
        if hit is not None:
            _HTML_DOC_CACHE.move_to_end(key)
            return hit
        build_lock = _HTML_DOC_BUILD_LOCKS.setdefault(key, threading.Lock())
    with build_lock:
        with _HTML_DOC_CACHE_LOCK:
            hit = _HTML_DOC_CACHE.get(key)
            if hit is not None:
                _HTML_DOC_CACHE.move_to_end(key)
                return hit
        doc = _ParsedHtmlDoc(text, sha)
        with _HTML_DOC_CACHE_LOCK:
            _HTML_DOC_CACHE[key] = doc
            _HTML_DOC_CACHE.move_to_end(key)
            while len(_HTML_DOC_CACHE) > _HTML_DOC_CACHE_MAX:
                old_key, _ = _HTML_DOC_CACHE.popitem(last=False)
                _HTML_DOC_BUILD_LOCKS.pop(old_key, None)
        return doc


def _parse_xbrli_contexts(soup: BeautifulSoup) -> dict[str, dict[str, Any]]:
    contexts, _ = _extract_contexts_and_units(soup)
    return contexts


def _parse_xbrli_units(soup: BeautifulSoup) -> dict[str, str]:
    _, units = _extract_contexts_and_units(soup)
    return units


def _compute_scaled_value(
    raw_text: str,
    scale: Optional[int],
    sign: Optional[str],
    fmt: Optional[str],
) -> Optional[float]:
    cleaned = _collapse_ws(raw_text)
    if not cleaned:
        return None
    if cleaned in _ZERO_DASH_TOKENS or (fmt and ("zerodash" in fmt.lower() or "numdash" in fmt.lower())):
        return 0.0
    s = re.sub(r"[$¥￥€£,\s%]", "", cleaned)
    neg = sign == "-"
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1]
    if s.startswith("-"):
        neg = True
        s = s[1:]
    elif s.startswith("+"):
        s = s[1:]
    if not s or not re.fullmatch(r"\d+(?:\.\d+)?", s):
        return None
    try:
        dec = Decimal(s)
        if scale:
            dec = dec * (Decimal(10) ** int(scale))
        if neg and dec > 0:
            dec = -dec
        return float(dec)
    except (InvalidOperation, ValueError, OverflowError):
        return None


def _parse_ixbrl_tag(
    tag: Tag,
    contexts: dict[str, dict[str, Any]],
    units: dict[str, str],
) -> Optional[dict[str, Any]]:
    lname = _local_name(tag.name)
    prefix = _tag_prefix(tag.name)
    if lname not in ("nonfraction", "nonnumeric"):
        return None
    concept = _get_attr(tag, "name")
    context_ref = _get_attr(tag, "contextRef")
    if not concept and not context_ref and prefix != "ix":
        return None

    is_numeric = lname == "nonfraction"
    unit_ref = _get_attr(tag, "unitRef")
    scale_raw = _get_attr(tag, "scale")
    scale: Optional[int] = None
    if scale_raw is not None and scale_raw != "":
        try:
            scale = int(scale_raw)
        except ValueError:
            scale = 0 if is_numeric else None
    elif is_numeric:
        scale = 0

    decimals = _get_attr(tag, "decimals")
    sign_raw = _get_attr(tag, "sign")
    sign = "-" if sign_raw == "-" else None
    fmt = _get_attr(tag, "format")
    raw_text = _collapse_ws(tag.get_text(" ", strip=True))
    scaled_value = _compute_scaled_value(raw_text, scale, sign, fmt) if is_numeric else None

    ctx = contexts.get(context_ref or "")
    period = (
        {
            "period_type": ctx["period_type"],
            "start_date": ctx["start_date"],
            "end_date": ctx["end_date"],
            "instant": ctx["instant"],
        }
        if ctx is not None
        else None
    )
    dimensions = dict(ctx["dimensions"]) if ctx is not None else {}

    return {
        "tag_type": "nonFraction" if is_numeric else "nonNumeric",
        "concept": concept,
        "context_ref": context_ref,
        "context_resolved": ctx is not None,
        "entity": ctx.get("entity") if ctx is not None else None,
        "unit_ref": unit_ref,
        "unit": units.get(unit_ref) if unit_ref else None,
        "scale": scale,
        "decimals": decimals,
        "sign": sign,
        "format": fmt,
        "raw_text": raw_text,
        "scaled_value": scaled_value,
        "period": period,
        "dimensions": dimensions,
    }


def _find_ixbrl_facts_in_tag(
    root: Tag,
    contexts: dict[str, dict[str, Any]],
    units: dict[str, str],
) -> list[dict[str, Any]]:
    facts: list[dict[str, Any]] = []
    for sub in root.find_all(True):
        if _local_name(sub.name) in ("nonfraction", "nonnumeric"):
            fact = _parse_ixbrl_tag(sub, contexts, units)
            if fact is not None:
                facts.append(fact)
    return facts


def _safe_span(raw: Optional[str], default: int = 1, upper: int = 512) -> int:
    if not raw:
        return default
    m = re.search(r"\d+", str(raw))
    if not m:
        return default
    val = int(m.group(0))
    if val < 1:
        return 1
    return min(val, upper)


def _extract_cell_text_and_footnotes(tag: Tag) -> tuple[str, list[str]]:
    """Extract collapsed cell text while preserving structural boundaries for footnote <sup> / <a href='#...'> markers."""
    has_sup_or_anchor = tag.find(["sup", "a"]) is not None
    if not has_sup_or_anchor:
        return _collapse_ws(tag.get_text(" ", strip=True)), []

    parts: list[str] = []
    footnotes: list[str] = []

    def _walk(node: Any) -> None:
        for child in getattr(node, "children", ()):
            if isinstance(child, Tag):
                cname = _local_name(child.name)
                if cname in {"script", "style", "template"}:
                    continue
                is_fn_anchor = cname == "a" and str(_get_attr(child, "href") or "").startswith("#")
                if cname == "sup" or is_fn_anchor:
                    marker_txt = _collapse_ws(child.get_text(" ", strip=True))
                    prefix_txt = _collapse_ws(" ".join(parts))
                    raw_tail = parts[-1] if parts else ""
                    touches_unit = (
                        marker_txt in {"2", "3", "-1", "-2", "-3"}
                        and bool(raw_tail and not raw_tail[-1].isspace())
                        and bool(_HTML_UNIT_EXPONENT_PREFIX_RE.search(prefix_txt))
                    )
                    is_sci_power = bool(re.fullmatch(r"[+-]?\d+", prefix_txt))
                    has_word_prefix = bool(re.search(r"[A-Za-z\u3400-\u9fff]", prefix_txt))
                    if (
                        marker_txt
                        and has_word_prefix
                        and not touches_unit
                        and not is_sci_power
                        and _HTML_SUP_FOOTNOTE_RE.fullmatch(marker_txt)
                    ):
                        footnotes.append(marker_txt)
                        if _HTML_BARE_DIGITS_LIST_RE.fullmatch(marker_txt):
                            bracketed = "".join(
                                f"[{d.strip()}]" for d in re.split(r"[,，/]", marker_txt) if d.strip()
                            )
                            parts.append(f" {bracketed} ")
                        else:
                            parts.append(f" {marker_txt} ")
                        continue
                _walk(child)
            elif type(child) in (NavigableString, CData):
                s = str(child)
                if s:
                    parts.append(s)

    _walk(tag)
    return _collapse_ws(" ".join(parts)), footnotes


def _expand_table(
    table: Tag,
    contexts: dict[str, dict[str, Any]],
    units: dict[str, str],
    *,
    max_cols: int = 512,
) -> tuple[list[list[dict[str, Any]]], int, int]:
    """Safely expand HTML <table> rowspan/colspan up to `max_cols`."""
    rows = [
        r
        for r in table.find_all("tr")
        if r.find_parent("table") is table
        and not (_is_css_hidden_node(r) and not _has_ixbrl_descendant(r))
    ]
    if not rows:
        return [], 0, 0

    occupied: dict[tuple[int, int], dict[str, Any]] = {}
    max_col_seen = 0
    num_rows = len(rows)

    for ri, tr in enumerate(rows):
        in_thead = tr.find_parent("thead") is not None
        ci = 0
        for tag in tr.find_all(["td", "th"], recursive=False):
            while (ri, ci) in occupied and ci < max_cols:
                ci += 1
            if ci >= max_cols:
                break
            rs = _safe_span(_get_attr(tag, "rowspan"), default=1, upper=max(1, num_rows - ri))
            cs = _safe_span(_get_attr(tag, "colspan"), default=1, upper=max_cols - ci)
            if ci + cs > max_cols:
                cs = max(1, max_cols - ci)
            text, footnote_markers = _extract_cell_text_and_footnotes(tag)
            is_header = tag.name.lower() == "th" or in_thead
            cell_facts = _find_ixbrl_facts_in_tag(tag, contexts, units)
            dom_id = _get_attr(tag, "id")
            origin_cell: dict[str, Any] = {
                "row": ri,
                "col": ci,
                "origin_row": ri,
                "origin_col": ci,
                "rowspan": rs,
                "colspan": cs,
                "is_header": is_header,
                "is_span_continuation": False,
                "dom_id": dom_id,
                "text": text,
                "ixbrl_facts": cell_facts,
            }
            if footnote_markers:
                origin_cell["footnote_markers"] = footnote_markers
            for r_off in range(rs):
                rr = ri + r_off
                if rr >= num_rows:
                    break
                for c_off in range(cs):
                    cc = ci + c_off
                    if cc >= max_cols:
                        break
                    if (rr, cc) in occupied:
                        continue
                    if r_off == 0 and c_off == 0:
                        occupied[(rr, cc)] = origin_cell
                    else:
                        occupied[(rr, cc)] = {
                            **origin_cell,
                            "row": rr,
                            "col": cc,
                            "is_span_continuation": True,
                            "ixbrl_facts": [],
                        }
                    if cc + 1 > max_col_seen:
                        max_col_seen = cc + 1
            ci += cs

    width = min(max_col_seen, max_cols)
    grid: list[list[dict[str, Any]]] = []
    for r in range(num_rows):
        row_cells: list[dict[str, Any]] = []
        for c in range(width):
            cell = occupied.get((r, c))
            if cell is None:
                cell = {
                    "row": r,
                    "col": c,
                    "origin_row": r,
                    "origin_col": c,
                    "rowspan": 1,
                    "colspan": 1,
                    "is_header": False,
                    "is_span_continuation": False,
                    "dom_id": None,
                    "text": "",
                    "ixbrl_facts": [],
                }
            row_cells.append(cell)
        grid.append(row_cells)
    return grid, num_rows, width


def _is_data_row(row_cells: list[dict[str, Any]]) -> bool:
    """Heuristic: a row containing >=1 non-year numeric value cell (or ix:nonFraction) is a data row."""
    non_year_nums = 0
    for cell in row_cells:
        if cell.get("ixbrl_facts") and any(f.get("tag_type") == "nonFraction" for f in cell["ixbrl_facts"]):
            return True
        txt = cell.get("text", "").strip()
        if not txt:
            continue
        if _YEAR_CELL_RE.fullmatch(txt):
            continue
        if _NON_YEAR_NUMERIC_RE.fullmatch(txt) and re.search(r"\d", txt):
            non_year_nums += 1
    return non_year_nums >= 1


def _detect_header_row_count(grid: list[list[dict[str, Any]]]) -> int:
    if not grid:
        return 0
    header_rows = 0
    limit = min(len(grid), 6)
    for r_idx in range(limit):
        row = grid[r_idx]
        non_empty = [c for c in row if c["text"]]
        if not non_empty:
            header_rows += 1
            continue
        if all(c["is_header"] for c in non_empty):
            header_rows += 1
            continue
        if _is_data_row(row):
            break
        header_rows += 1
    return header_rows


def _build_header_paths(grid: list[list[dict[str, Any]]], header_row_count: int) -> list[list[str]]:
    if not grid or not grid[0]:
        return []
    width = len(grid[0])
    paths: list[list[str]] = []
    for c in range(width):
        col_parts: list[str] = []
        for r in range(header_row_count):
            txt = grid[r][c]["text"]
            if txt and (not col_parts or col_parts[-1] != txt):
                col_parts.append(txt)
        paths.append(col_parts)
    return paths


def _unwrap_single_table_containers(table: Tag, max_depth: int = 2) -> list[Tag]:
    """Return ``[table, wrapper_div, ...]`` for single-table SEC Workiva wrapper divs."""
    containers: list[Tag] = [table]
    tbl_text_len = len(_collapse_ws(table.get_text(" ", strip=True)))
    cur = table
    for _ in range(max_depth):
        parent = cur.parent
        if not isinstance(parent, Tag):
            break
        if (parent.name or "").lower() not in ("div", "section"):
            break
        # Stop if wrapper holds multiple tables or substantial surrounding prose
        if len(parent.find_all("table")) > 1:
            break
        parent_text_len = len(_collapse_ws(parent.get_text(" ", strip=True)))
        if parent_text_len - tbl_text_len > 40:
            break
        containers.append(parent)
        cur = parent
    return containers


def _node_or_descendant_in_excluded_exhibit(
    node: Tag,
    doc: Optional[_ParsedHtmlDoc],
    exhibit_scopes: Optional[Any],
    exclude_exhibit_roles: AbstractSet[str],
) -> bool:
    if doc is None or exhibit_scopes is None:
        return False
    ord_roles = getattr(exhibit_scopes, "elem_ordinal_roles", None) or {}
    tail_ord = getattr(exhibit_scopes, "fail_closed_tail_start_ordinal", None)
    if not ord_roles and tail_ord is None:
        return False
    nodes: list[Tag] = [node]
    nodes.extend(node.find_all(True))
    for n in nodes:
        ord_val = doc.get_elem_ordinal(n)
        if ord_val < 0:
            continue
        if tail_ord is not None and ord_val >= tail_ord:
            return True
        if exclude_exhibit_roles and ord_roles.get(ord_val) in exclude_exhibit_roles:
            return True
    return False


_HTML_BANNER_SKIP_RE = re.compile(
    r"^(?:\(?\s*unaudited\s*\)?|"
    r"\(?\s*(?:dollars?|amounts?)\s+in\s+(?:millions|thousands|billions).*|"
    r"\(?\s*in\s+(?:millions|thousands|billions)(?:,\s*except\s+per\s+share\s+(?:data|amounts?))?\s*\)?|"
    r"(?:for\s+the\s+)?(?:three|six|nine|twelve)?\s*(?:months?|years?)\s+ended\b.{0,55}|"
    r"(?:单位|單位|币种|幣種)\s*[:：].{0,40})$",
    re.I,
)
_HTML_TOC_ONLY_RE = re.compile(r"^table\s+of\s+contents$", re.I)
_HTML_TOC_PREFIX_RE = re.compile(r"^table\s+of\s+contents\s+", re.I)
_NOTES_TO_FS_HEADING_RE = re.compile(
    r"^notes?\s+to\s+(?:the\s+)?(?:condensed\s+)?(?:consolidated\s+)?financial\s+statements?\b",
    re.I,
)
_HTML_STATEMENT_HEADING_RE = re.compile(
    r"^(?:unaudited\s+)?(?:interim\s+)?(?:condensed\s+)?(?:consolidated\s+)?"
    r"(?:statements?\s+of\s+(?:operations|income|earnings|loss|profit|cash\s+flows?|financial\s+position|(?:stockholders|shareholders)[’']?\s+equity)|"
    r"(?:consolidated\s+)?balance\s+sheets?)$",
    re.I,
)


def _explicit_table_title(
    table: Tag,
    *,
    doc: Optional[_ParsedHtmlDoc] = None,
    exhibit_scopes: Optional[Any] = None,
    exclude_exhibit_roles: AbstractSet[str] = frozenset(),
) -> str:
    cap = table.find("caption")
    if cap is not None:
        raw_cap = _collapse_ws(cap.get_text(" ", strip=True))
        txt = _HTML_TOC_PREFIX_RE.sub("", raw_cap).strip() or raw_cap
        if txt and not _HTML_BANNER_SKIP_RE.match(txt):
            return txt[:200]
    # Walk backwards through previous siblings on table and single-table wrapper divs, skipping qualifier/unit banners.
    # Keep a standalone "Table of Contents" label when no real heading precedes it before top-of-container,
    # while still skipping running page-top "Table of Contents" anchors between a real heading and its table.
    for node in _unwrap_single_table_containers(table):
        checked = 0
        toc_title = ""
        hit_barrier = False
        sib = node.previous_sibling
        while sib is not None and checked < 8:
            if isinstance(sib, Tag):
                sib_name = (sib.name or "").lower()
                if sib_name == "table" or sib.find("table") is not None:
                    hit_barrier = True
                    break
                if _node_or_descendant_in_excluded_exhibit(sib, doc, exhibit_scopes, exclude_exhibit_roles):
                    hit_barrier = True
                    break
                if _is_hidden_ancestor(sib):
                    sib = sib.previous_sibling
                    continue
                raw_txt = _collapse_ws(sib.get_text(" ", strip=True))
                if raw_txt:
                    checked += 1
                    if _HTML_TOC_ONLY_RE.match(raw_txt):
                        if not toc_title:
                            toc_title = raw_txt[:200]
                        sib = sib.previous_sibling
                        continue
                    txt = _HTML_TOC_PREFIX_RE.sub("", raw_txt).strip() or raw_txt
                    if _HTML_BANNER_SKIP_RE.match(txt):
                        sib = sib.previous_sibling
                        continue
                    if len(txt) <= 220:
                        return txt[:200]
                    hit_barrier = True
                    break
            sib = sib.previous_sibling
        if toc_title and not hit_barrier:
            return toc_title
    return ""


def _table_title(
    table: Tag,
    *,
    doc: Optional[_ParsedHtmlDoc] = None,
    exhibit_scopes: Optional[Any] = None,
    exclude_exhibit_roles: AbstractSet[str] = frozenset(),
) -> str:
    explicit = _explicit_table_title(
        table,
        doc=doc,
        exhibit_scopes=exhibit_scopes,
        exclude_exhibit_roles=exclude_exhibit_roles,
    )
    if explicit:
        return explicit
    # Fallback to first non-empty row text (Workiva SEC tables often have an empty spacer row 0)
    for tr in table.find_all("tr", limit=4):
        txt = _collapse_ws(tr.get_text(" ", strip=True))
        if txt:
            return txt[:160]
    return ""


def _table_surrounding_context(
    table: Tag,
    *,
    doc: Optional[_ParsedHtmlDoc] = None,
    exhibit_scopes: Optional[Any] = None,
    exclude_exhibit_roles: AbstractSet[str] = frozenset(),
) -> tuple[list[str], list[str]]:
    """Collect concise preceding context blocks (unit banners/intro) and trailing footnotes."""
    containers = _unwrap_single_table_containers(table)
    anchor = containers[-1]

    preceding: list[str] = []
    seen_prev: set[str] = set()
    for node in (table, anchor) if anchor is not table else (table,):
        sib = node.previous_sibling
        steps = 0
        while sib is not None and steps < 6 and len(preceding) < 2:
            if isinstance(sib, Tag):
                sib_name = (sib.name or "").lower()
                if sib_name == "table" or sib.find("table") is not None:
                    break
                if _node_or_descendant_in_excluded_exhibit(sib, doc, exhibit_scopes, exclude_exhibit_roles):
                    break
                if _is_hidden_ancestor(sib):
                    sib = sib.previous_sibling
                    continue
                txt = _collapse_ws(sib.get_text(" ", strip=True))
                if txt:
                    steps += 1
                    clipped = txt[:320]
                    if clipped not in seen_prev:
                        seen_prev.add(clipped)
                        preceding.append(clipped)
            sib = sib.previous_sibling
        if preceding:
            break
    preceding.reverse()

    footnotes: list[str] = []
    seen_fn: set[str] = set()
    for node in (table, anchor) if anchor is not table else (table,):
        sib = node.next_sibling
        steps = 0
        while sib is not None and steps < 8 and len(footnotes) < 3:
            if isinstance(sib, Tag):
                sib_name = (sib.name or "").lower()
                if sib_name == "table" or sib.find("table") is not None:
                    break
                if sib_name in ("h1", "h2", "h3", "h4", "h5", "h6"):
                    break
                if _node_or_descendant_in_excluded_exhibit(sib, doc, exhibit_scopes, exclude_exhibit_roles):
                    break
                if _is_hidden_ancestor(sib):
                    sib = sib.next_sibling
                    continue
                txt = _collapse_ws(sib.get_text(" ", strip=True))
                if txt:
                    if len(txt) <= 140 and _SEC_HEADING_RE.match(txt):
                        break
                    steps += 1
                    clipped = txt[:280]
                    if clipped not in seen_fn:
                        seen_fn.add(clipped)
                        footnotes.append(clipped)
            sib = sib.next_sibling
        if footnotes:
            break

    return preceding, footnotes


def _top_level_tables(soup: BeautifulSoup) -> list[Tag]:
    tables: list[Tag] = []
    for tbl in soup.find_all("table"):
        if tbl.find_parent("table") is not None:
            continue
        if _is_hidden_ancestor(tbl, preserve_ixbrl=True):
            continue
        tables.append(tbl)
    return tables


def _is_hidden_ancestor(tag: Tag, *, preserve_ixbrl: bool = False) -> bool:
    for parent in [tag, *tag.parents]:
        if not isinstance(parent, Tag):
            continue
        lname = _local_name(parent.name)
        if lname in ("script", "style"):
            return True
        if lname in ("hidden", "header", "resources") and _tag_prefix(parent.name) == "ix":
            if not (preserve_ixbrl and _has_ixbrl_descendant(tag)):
                return True
        if _is_css_hidden_node(parent):
            if not (preserve_ixbrl and _has_ixbrl_descendant(tag)):
                return True
    return False


_ITEM_PART_RE = re.compile(r"^(?:part\s+[ivx]+\b|item\s+\d+[a-z]?\b)", re.I)
_NUMBERED_NOTE_RE = re.compile(
    r"^(?:[一二三四五六七八九十]+[、.．]\s*\S|note\s+\d+\b|(?!20\d{2}\b|\d{4}\b)\d+(?:\.\d+)*[、.]\s*[^\d\s])",
    re.I,
)
_BUNDLED_EX_HEADER_RE = re.compile(r"\b(?:EX|EXHIBIT)[-.\s]*(\d+(?:\.\d+)*)\b", re.I)


def _merge_exhibit_params(
    excluded_table_ids: Optional[AbstractSet[str]],
    exhibit_table_roles: Optional[Mapping[str, str]],
    exhibit_scopes: Optional[Any],
    exclude_exhibit_roles: AbstractSet[str],
) -> tuple[set[str], dict[str, str], dict[int, str], Optional[int]]:
    excl_tids: set[str] = set(excluded_table_ids or ())
    if exhibit_scopes is not None:
        excl_tids.update(getattr(exhibit_scopes, "excluded_table_ids", None) or ())
    table_roles: dict[str, str] = {}
    if exhibit_scopes is not None:
        table_roles.update(getattr(exhibit_scopes, "table_roles", None) or ())
    if exhibit_table_roles:
        table_roles.update(exhibit_table_roles)
    if exclude_exhibit_roles:
        for tid_k, r_val in table_roles.items():
            if r_val in exclude_exhibit_roles:
                excl_tids.add(tid_k)
    ord_roles: dict[int, str] = dict(getattr(exhibit_scopes, "elem_ordinal_roles", None) or ()) if exhibit_scopes else {}
    tail_ord: Optional[int] = getattr(exhibit_scopes, "fail_closed_tail_start_ordinal", None) if exhibit_scopes else None
    return excl_tids, table_roles, ord_roles, tail_ord


def _ordinal_or_descendants_excluded(
    elem_ord: int,
    desc_ords: tuple[int, ...],
    ord_roles: Mapping[int, str],
    tail_ord: Optional[int],
    exclude_exhibit_roles: AbstractSet[str],
    *,
    elem: Optional[Tag] = None,
    doc: Optional[_ParsedHtmlDoc] = None,
) -> bool:
    if elem_ord >= 0:
        if tail_ord is not None and elem_ord >= tail_ord:
            return True
        if exclude_exhibit_roles and ord_roles.get(elem_ord) in exclude_exhibit_roles:
            return True
    for d_ord in desc_ords:
        if tail_ord is not None and d_ord >= tail_ord:
            return True
        if exclude_exhibit_roles and ord_roles.get(d_ord) in exclude_exhibit_roles:
            return True
    if elem is not None and doc is not None and (exclude_exhibit_roles or tail_ord is not None):
        for anc in elem.parents:
            if not isinstance(anc, Tag):
                continue
            a_ord = doc.get_elem_ordinal(anc)
            if a_ord < 0:
                continue
            if tail_ord is not None and a_ord >= tail_ord:
                return True
            if exclude_exhibit_roles and ord_roles.get(a_ord) in exclude_exhibit_roles:
                return True
    return False


def _compute_doc_hierarchy(
    doc: _ParsedHtmlDoc,
) -> tuple[dict[str, dict[str, str]], list[tuple[int, dict[str, str]]]]:
    """Track (report_part, item_context, parent_note_title, section_heading, bundled_exhibit_no) in order."""
    _, table_id_map = doc.get_top_tables()
    report_part = ""
    item_context = ""
    parent_note_title = ""
    section_heading = ""
    bundled_exhibit_no = ""
    has_multi_html = len(doc.soup.find_all("html")) > 1

    by_tid: dict[str, dict[str, str]] = {}
    checkpoints: list[tuple[int, dict[str, str]]] = []

    def _snapshot() -> dict[str, str]:
        return {
            "report_part": report_part,
            "item_context": item_context,
            "parent_note_title": parent_note_title,
            "section_heading": section_heading,
            "bundled_exhibit_no": bundled_exhibit_no,
        }

    for elem in doc.soup.find_all(["html", "type", "h1", "h2", "h3", "h4", "h5", "h6", "p", "div", "table"]):
        tag_l = (elem.name or "").lower()
        if tag_l == "html" and has_multi_html:
            report_part = ""
            item_context = ""
            parent_note_title = ""
            section_heading = ""
            bundled_exhibit_no = ""
            checkpoints.append((doc.get_elem_ordinal(elem), _snapshot()))
            continue
        if tag_l == "type":
            t_txt = _collapse_ws(elem.get_text(" ", strip=True))
            m_ex = _BUNDLED_EX_HEADER_RE.search(t_txt)
            bundled_exhibit_no = m_ex.group(1) if m_ex else ""
            checkpoints.append((doc.get_elem_ordinal(elem), _snapshot()))
            continue
        if _is_hidden_ancestor(elem):
            continue
        if tag_l == "table":
            tid = table_id_map.get(id(elem))
            if tid is not None:
                by_tid[tid] = _snapshot()
            continue
        if tag_l in ("p", "div"):
            if elem.find_parent("table") is not None:
                continue
            if elem.find(["p", "div", "table", "h1", "h2", "h3", "h4", "h5", "h6"]) is not None:
                continue
            h_txt = _HTML_TOC_PREFIX_RE.sub("", _collapse_ws(elem.get_text(" ", strip=True))).strip()
            if not h_txt or len(h_txt) > 140 or _HTML_BANNER_SKIP_RE.match(h_txt):
                continue
            if not (
                _SEC_HEADING_RE.match(h_txt)
                or _PARENT_NOTES_START_RE.search(h_txt)
                or _ITEM_PART_RE.match(h_txt)
                or _NOTES_TO_FS_HEADING_RE.match(h_txt)
                or _HTML_STATEMENT_HEADING_RE.match(h_txt)
                or (_NUMBERED_NOTE_RE.match(h_txt) and not re.search(r"[。；;]", h_txt))
            ):
                continue
        else:
            h_txt = _HTML_TOC_PREFIX_RE.sub("", _collapse_ws(elem.get_text(" ", strip=True))).strip()
        if not h_txt or _HTML_BANNER_SKIP_RE.match(h_txt):
            continue
        if _PARENT_NOTES_START_RE.search(h_txt):
            report_part = "parent_notes"
            parent_note_title = ""
            section_heading = h_txt
        elif _ITEM_PART_RE.match(h_txt):
            item_context = h_txt
            section_heading = h_txt
            parent_note_title = ""
        elif _PARENT_SUPPLY_NOTE_RE.search(h_txt):
            parent_note_title = h_txt
            section_heading = h_txt
        elif _NUMBERED_NOTE_RE.match(h_txt):
            if not _ACCOUNT_SUBTABLE_RE.match(h_txt):
                parent_note_title = ""
            section_heading = h_txt
        else:
            section_heading = h_txt
        checkpoints.append((doc.get_elem_ordinal(elem), _snapshot()))

    return by_tid, checkpoints


def _context_for_ordinal(checkpoints: list[tuple[int, dict[str, str]]], ord_val: int) -> dict[str, str]:
    best: dict[str, str] = {
        "report_part": "",
        "item_context": "",
        "parent_note_title": "",
        "section_heading": "",
        "bundled_exhibit_no": "",
    }
    for cp_ord, ctx in checkpoints:
        if cp_ord <= ord_val:
            best = ctx
        else:
            break
    return best


def html_outline(
    html_text: str,
    *,
    excluded_table_ids: Optional[AbstractSet[str]] = None,
    exhibit_table_roles: Optional[Mapping[str, str]] = None,
    exhibit_scopes: Optional[Any] = None,
    exclude_exhibit_roles: AbstractSet[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Return document headings and table titles with stable `table_id`s."""
    doc = _get_parsed_html_doc(html_text)
    if (
        excluded_table_ids is None
        and exhibit_table_roles is None
        and exhibit_scopes is None
        and not exclude_exhibit_roles
    ):
        return doc.get_outline()

    excl_tids, _table_roles, ord_roles, tail_ord = _merge_exhibit_params(
        excluded_table_ids, exhibit_table_roles, exhibit_scopes, exclude_exhibit_roles
    )
    out: list[dict[str, Any]] = []
    for item, ord_val, desc_ords, tbl_elem in doc._get_outline_entries():
        tid = item.get("table_id")
        if tid is not None:
            if tid in excl_tids:
                continue
            if tail_ord is not None and ord_val >= tail_ord:
                continue
            entry = dict(item)
            if tbl_elem is not None and exhibit_scopes is not None:
                entry["title"] = _table_title(
                    tbl_elem,
                    doc=doc,
                    exhibit_scopes=exhibit_scopes,
                    exclude_exhibit_roles=exclude_exhibit_roles,
                )
            out.append(entry)
        else:
            if _ordinal_or_descendants_excluded(ord_val, desc_ords, ord_roles, tail_ord, exclude_exhibit_roles):
                continue
            out.append(dict(item))
    return out


def search_html(
    html_text: str,
    query: str,
    *,
    mode: str = "literal",
    max_hits: int = 30,
    timeout_seconds: float = DEFAULT_SEARCH_TIMEOUT_SECONDS,
    registry: Optional[EvidenceRegistry] = None,
    excluded_table_ids: Optional[AbstractSet[str]] = None,
    exhibit_table_roles: Optional[Mapping[str, str]] = None,
    exhibit_scopes: Optional[Any] = None,
    exclude_exhibit_roles: AbstractSet[str] = frozenset(),
    graph: str = "",
    form: str = "",
    industry: str = "",
) -> list[dict[str, Any]]:
    """Search visible HTML blocks and table rows using literal or ReDoS-guarded regex matching."""
    if not query:
        return []
    pattern = compile_safe_search_pattern(query, mode=mode, flags=re.I)
    deadline = time.monotonic() + max(0.1, float(timeout_seconds))
    doc = _get_parsed_html_doc(html_text)
    source_sha256 = (registry.source_sha256 or doc.source_sha256) if registry is not None else doc.source_sha256

    excl_tids, ex_table_roles, ord_roles, tail_ord = _merge_exhibit_params(
        excluded_table_ids, exhibit_table_roles, exhibit_scopes, exclude_exhibit_roles
    )
    top_tables, table_id_map = doc.get_top_tables()
    tid_to_ord = {table_id_map.get(id(t)): doc.get_elem_ordinal(t) for t in top_tables}
    by_tid_ctx, checkpoints = _compute_doc_hierarchy(doc)
    tid_role_cache: dict[str, Any] = {}

    hits: list[dict[str, Any]] = []
    seen_texts: set[tuple[Optional[str], str]] = set()
    for elem, elem_ord, desc_ords, tid, tag_l, dom_id in doc._get_search_block_entries():
        if len(hits) >= max_hits or time.monotonic() >= deadline:
            break
        if tid is not None:
            if tid in excl_tids:
                continue
            t_ord = tid_to_ord.get(tid, -1)
            if tail_ord is not None and t_ord >= tail_ord:
                continue
        if _ordinal_or_descendants_excluded(
            elem_ord,
            desc_ords,
            ord_roles,
            tail_ord,
            exclude_exhibit_roles,
            elem=elem,
            doc=doc,
        ):
            continue

        text = _collapse_ws(elem.get_text(" ", strip=True))
        if not text:
            continue
        m = pattern.search(text)
        if not m:
            continue
        dedup_key = (tid, text[:120])
        if dedup_key in seen_texts:
            continue
        seen_texts.add(dedup_key)

        if tid is not None:
            if tid not in tid_role_cache:
                tbl_elem = next((t for t in top_tables if table_id_map.get(id(t)) == tid), None)
                ctx = by_tid_ctx.get(tid, _context_for_ordinal(checkpoints, tid_to_ord.get(tid, elem_ord)))
                role_ovr = str(ex_table_roles.get(tid) or "")
                if not role_ovr and ctx.get("bundled_exhibit_no") and form:
                    role_ovr = classify_sec_exhibit_number(form, ctx["bundled_exhibit_no"])
                loc_title = (
                    _explicit_table_title(
                        tbl_elem,
                        doc=doc,
                        exhibit_scopes=exhibit_scopes,
                        exclude_exhibit_roles=exclude_exhibit_roles,
                    )
                    if tbl_elem is not None
                    else ""
                )
                tid_role_cache[tid] = classify_block_source_role(
                    graph=graph,
                    title=loc_title,
                    section_heading=ctx.get("section_heading", ""),
                    report_part=ctx.get("report_part", ""),
                    item_context=ctx.get("item_context", ""),
                    parent_note_title=ctx.get("parent_note_title", ""),
                    form=form,
                    industry=industry,
                    exhibit_role_override=role_ovr,
                )
            blk_role = tid_role_cache[tid]
        else:
            ctx = _context_for_ordinal(checkpoints, elem_ord)
            ord_ovr = str(ord_roles.get(elem_ord) or "")
            if not ord_ovr and ctx.get("bundled_exhibit_no") and form:
                ord_ovr = classify_sec_exhibit_number(form, ctx["bundled_exhibit_no"])
            blk_role = classify_block_source_role(
                graph=graph,
                title=text if tag_l in ("h1", "h2", "h3", "h4", "h5", "h6", "caption") else "",
                section_heading=ctx.get("section_heading", ""),
                block_lines=[text],
                report_part=ctx.get("report_part", ""),
                item_context=ctx.get("item_context", ""),
                parent_note_title=ctx.get("parent_note_title", ""),
                form=form,
                industry=industry,
                exhibit_role_override=ord_ovr,
            )

        start = max(0, m.start() - 240)
        end = min(len(text), m.end() + 360)
        hit: dict[str, Any] = {
            "index": len(hits),
            "dom_id": dom_id,
            "table_id": tid,
            "tag": tag_l,
            "match": m.group(0),
            "snippet": text[start:end],
            "source_role": blk_role.source_role,
            "source_title": blk_role.source_title,
            "source_scope_hint": blk_role.source_scope_hint,
        }
        if registry is not None:
            ref_start = max(0, m.start() - 1200)
            ref_end = min(len(text), m.end() + 1800)
            ref = registry.register(
                "html_text",
                text=text[ref_start:ref_end],
                dom_id=dom_id,
                source_sha256=source_sha256,
                table_id=tid,
                source_role=blk_role.source_role,
                source_title=blk_role.source_title or None,
            )
            hit["ref_id"] = ref.ref_id
        hits.append(hit)
    return hits


_TARGET_TABLE_INDEX_RE = re.compile(r"^(?:table[_:\-\s]*|#)(\d+)$|^(\d+)$", re.I)


def _target_id_matches(
    target_id: Optional[str],
    idx: int,
    tid: str,
    native_id: Optional[str],
) -> bool:
    """Match ``target_id`` against ``tid`` (``table_0045``), ``native_id``, or unpadded/numeric shorthands."""
    if target_id is None:
        return True
    if target_id in (tid, native_id):
        return True
    cleaned = str(target_id).strip()
    if cleaned in (tid, native_id):
        return True
    m = _TARGET_TABLE_INDEX_RE.fullmatch(cleaned)
    if m:
        raw_num = m.group(1) or m.group(2)
        if raw_num is not None and int(raw_num) == idx:
            return True
    return False


def extract_html_tables_and_ixbrl(
    html_text: str,
    *,
    target_id: Optional[str] = None,
    max_tables: int = 50,
    max_cols: int = 512,
    registry: Optional[EvidenceRegistry] = None,
    graph: str = "",
    form: str = "",
    industry: str = "",
    excluded_table_ids: Optional[AbstractSet[str]] = None,
    exhibit_table_roles: Optional[Mapping[str, str]] = None,
    exhibit_scopes: Optional[Any] = None,
    exclude_exhibit_roles: AbstractSet[str] = frozenset(),
) -> dict[str, Any]:
    """Parse HTML tables (with rowspan/colspan expansion) and iXBRL contexts, units, and facts."""
    doc = _get_parsed_html_doc(html_text)
    soup = doc.soup
    source_sha256 = doc.source_sha256
    contexts, units = doc.get_contexts_and_units()

    excl_tids, ex_table_roles, ord_roles, tail_ord = _merge_exhibit_params(
        excluded_table_ids, exhibit_table_roles, exhibit_scopes, exclude_exhibit_roles
    )
    by_tid_ctx, checkpoints = _compute_doc_hierarchy(doc)

    tables_out: list[dict[str, Any]] = []
    all_facts: list[dict[str, Any]] = []

    top_tables, _ = doc.get_top_tables()
    for idx, tbl in enumerate(top_tables, start=1):
        tid = f"table_{idx:04d}"
        tbl_ord = doc.get_elem_ordinal(tbl)
        if tid in excl_tids or (tail_ord is not None and tbl_ord >= tail_ord):
            continue
        native_id = _get_attr(tbl, "id")
        if not _target_id_matches(target_id, idx, tid, native_id):
            continue
        if len(tables_out) >= max_tables:
            break

        grid, num_rows, width = _expand_table(tbl, contexts, units, max_cols=max_cols)
        header_row_count = _detect_header_row_count(grid)
        header_paths = _build_header_paths(grid, header_row_count)

        preceding_ctx, table_footnotes = _table_surrounding_context(
            tbl,
            doc=doc,
            exhibit_scopes=exhibit_scopes,
            exclude_exhibit_roles=exclude_exhibit_roles,
        )
        explicit_title = _explicit_table_title(
            tbl,
            doc=doc,
            exhibit_scopes=exhibit_scopes,
            exclude_exhibit_roles=exclude_exhibit_roles,
        )
        disp_title = _table_title(
            tbl,
            doc=doc,
            exhibit_scopes=exhibit_scopes,
            exclude_exhibit_roles=exclude_exhibit_roles,
        )
        ctx = by_tid_ctx.get(tid, _context_for_ordinal(checkpoints, tbl_ord))
        role_ovr = str(ex_table_roles.get(tid) or "")
        if not role_ovr and ctx.get("bundled_exhibit_no") and form:
            role_ovr = classify_sec_exhibit_number(form, ctx["bundled_exhibit_no"])

        hdr_joined = " | ".join(" / ".join(p) for p in header_paths if p)
        row_labels = [
            str(row[0].get("text") or "").strip()
            for row in grid[header_row_count:]
            if row and str(row[0].get("text") or "").strip()
        ]
        ix_concepts: list[str] = []
        ix_axes: list[str] = []
        for row in grid:
            for cell in row:
                if cell.get("is_span_continuation"):
                    continue
                for fx in cell.get("ixbrl_facts") or ():
                    if fx.get("concept"):
                        ix_concepts.append(str(fx["concept"]))
                    dims = fx.get("dimensions")
                    if isinstance(dims, Mapping):
                        ix_axes.extend(str(k) for k in dims.keys())

        blk_role = classify_block_source_role(
            graph=graph,
            title=explicit_title,
            section_heading=ctx.get("section_heading", ""),
            headers=hdr_joined,
            preceding_context=" | ".join(preceding_ctx),
            row_labels=row_labels,
            report_part=ctx.get("report_part", ""),
            item_context=ctx.get("item_context", ""),
            parent_note_title=ctx.get("parent_note_title", ""),
            form=form,
            industry=industry,
            ixbrl_concepts=ix_concepts,
            ixbrl_axes=ix_axes,
            exhibit_role_override=role_ovr,
        )

        origin_ref_map: dict[tuple[int, int], Optional[str]] = {}
        table_facts: list[dict[str, Any]] = []

        for r_idx, row in enumerate(grid):
            for c_idx, cell in enumerate(row):
                if cell["is_span_continuation"]:
                    cell["ref_id"] = origin_ref_map.get((cell["origin_row"], cell["origin_col"]))
                    continue

                cell_dom = cell["dom_id"] or f"{tid}:r{r_idx}c{c_idx}"
                cell_ref_id: Optional[str] = None
                for fact in cell["ixbrl_facts"]:
                    fact["table_id"] = tid
                    fact["row"] = r_idx
                    fact["col"] = c_idx
                    fact["source_role"] = blk_role.source_role
                    fact["source_title"] = blk_role.source_title
                    if registry is not None:
                        ref = registry.register(
                            "ixbrl_fact",
                            text=fact["raw_text"] or cell["text"],
                            dom_id=cell_dom,
                            row=r_idx,
                            col=c_idx,
                            ixbrl_meta=fact,
                            source_sha256=source_sha256,
                            table_id=tid,
                            source_role=blk_role.source_role,
                            source_title=blk_role.source_title or None,
                        )
                        fact["ref_id"] = ref.ref_id
                        if cell_ref_id is None:
                            cell_ref_id = ref.ref_id
                    table_facts.append(fact)
                    all_facts.append(fact)

                if registry is not None and cell_ref_id is None and cell["text"]:
                    ref = registry.register(
                        "html_cell",
                        text=cell["text"],
                        dom_id=cell_dom,
                        row=r_idx,
                        col=c_idx,
                        source_sha256=source_sha256,
                        table_id=tid,
                        source_role=blk_role.source_role,
                        source_title=blk_role.source_title or None,
                    )
                    cell_ref_id = ref.ref_id

                cell["ref_id"] = cell_ref_id
                origin_ref_map[(r_idx, c_idx)] = cell_ref_id

        tbl_entry: dict[str, Any] = {
            "table_id": tid,
            "dom_id": native_id,
            "title": disp_title,
            "table_sha256": _sha256_str(str(tbl)),
            "row_count": num_rows,
            "col_count": width,
            "header_row_count": header_row_count,
            "header_paths": header_paths,
            "rows": grid,
            "grid": [[c["text"] for c in row] for row in grid],
            "ixbrl_facts": table_facts,
            "source_role": blk_role.source_role,
            "source_title": blk_role.source_title,
            "source_scope_hint": blk_role.source_scope_hint,
            "source_rule": blk_role.rule,
            "allowed_sections": list(blk_role.allowed_sections),
        }
        if preceding_ctx:
            tbl_entry["preceding_context"] = preceding_ctx
        if table_footnotes:
            tbl_entry["footnotes"] = table_footnotes
        tables_out.append(tbl_entry)

    # Capture standalone document-level iXBRL facts outside tables only on full-document extraction
    if target_id is None and len(top_tables) <= max_tables:
        for tag in soup.find_all(True):
            if _local_name(tag.name) not in ("nonfraction", "nonnumeric"):
                continue
            if tag.find_parent("table") is not None:
                continue
            tag_ord = doc.get_elem_ordinal(tag)
            if _ordinal_or_descendants_excluded(
                tag_ord,
                doc._descendant_ordinals(tag),
                ord_roles,
                tail_ord,
                exclude_exhibit_roles,
                elem=tag,
                doc=doc,
            ):
                continue
            fact = _parse_ixbrl_tag(tag, contexts, units)
            if fact is None:
                continue
            ctx = _context_for_ordinal(checkpoints, tag_ord)
            ord_ovr = str(ord_roles.get(tag_ord) or "")
            if not ord_ovr and ctx.get("bundled_exhibit_no") and form:
                ord_ovr = classify_sec_exhibit_number(form, ctx["bundled_exhibit_no"])
            st_role = classify_block_source_role(
                graph=graph,
                section_heading=ctx.get("section_heading", ""),
                block_lines=[fact["raw_text"]],
                report_part=ctx.get("report_part", ""),
                item_context=ctx.get("item_context", ""),
                parent_note_title=ctx.get("parent_note_title", ""),
                form=form,
                industry=industry,
                ixbrl_concepts=[str(fact.get("concept") or "")],
                ixbrl_axes=list((fact.get("dimensions") or {}).keys()) if isinstance(fact.get("dimensions"), Mapping) else (),
                exhibit_role_override=ord_ovr,
            )
            fact["table_id"] = None
            fact["row"] = None
            fact["col"] = None
            fact["source_role"] = st_role.source_role
            fact["source_title"] = st_role.source_title
            if registry is not None:
                ref = registry.register(
                    "ixbrl_fact",
                    text=fact["raw_text"],
                    dom_id=_get_attr(tag, "id"),
                    ixbrl_meta=fact,
                    source_sha256=source_sha256,
                    source_role=st_role.source_role,
                    source_title=st_role.source_title or None,
                )
                fact["ref_id"] = ref.ref_id
            all_facts.append(fact)

    used_context_ids = {f["context_ref"] for f in all_facts if f.get("context_ref")}
    used_unit_ids = {f["unit_ref"] for f in all_facts if f.get("unit_ref")}
    scoped_contexts = {cid: ctx for cid, ctx in contexts.items() if cid in used_context_ids}
    scoped_units = {uid: measure for uid, measure in units.items() if uid in used_unit_ids}

    return {
        "source_sha256": source_sha256,
        "contexts": scoped_contexts,
        "units": scoped_units,
        "total_document_contexts": len(contexts),
        "total_document_units": len(units),
        "table_count": len(tables_out),
        "tables": tables_out,
        "ixbrl_facts": all_facts,
    }


def _context_to_period_window(ctx: dict[str, Any]) -> Optional[dict[str, Any]]:
    ptype = ctx.get("period_type")
    if ptype == "instant":
        inst = ctx.get("instant")
        if not inst or not _ISO_DATE_RE.match(inst):
            return None
        try:
            date.fromisoformat(inst)
        except ValueError:
            return None
        return {
            "period_start": None,
            "period_end": inst,
            "period_type": "POINT",
            "period_months": None,
            "period_weeks": None,
            "period_basis": "ixbrl_instant",
            "raw": f"instant:{inst}",
            "fiscal_year_label": None,
            "source": "ixbrl_context",
            "context_id": ctx.get("context_id"),
        }

    if ptype == "duration":
        start = ctx.get("start_date")
        end = ctx.get("end_date")
        if not start or not end or not _ISO_DATE_RE.match(start) or not _ISO_DATE_RE.match(end):
            return None
        try:
            a, b = date.fromisoformat(start), date.fromisoformat(end)
        except ValueError:
            return None
        if a > b:
            return None
        days = (b - a).days + 1
        cal_aligned = a.day == 1 and b.day == calendar.monthrange(b.year, b.month)[1]
        months: Optional[int] = None
        weeks: Optional[int] = None
        if cal_aligned:
            months = (b.year - a.year) * 12 + b.month - a.month + 1
            if months == 12:
                kind = "FY"
            elif months == 3:
                kind = "Q"
            elif months in (6, 9):
                kind = "YTD"
            else:
                kind = "RANGE"
        else:
            if days % 7 == 0 and days > 0:
                weeks = days // 7
            if 80 <= days <= 100:
                kind, months = "Q", 3
            elif 170 <= days <= 195:
                kind, months = "YTD", 6
            elif 260 <= days <= 285:
                kind, months = "YTD", 9
            elif 350 <= days <= 371:
                kind, months = "FY", 12
            else:
                kind = "RANGE"
        return {
            "period_start": start,
            "period_end": end,
            "period_type": kind,
            "period_months": months,
            "period_weeks": weeks,
            "period_basis": "ixbrl_duration",
            "raw": f"{start} to {end}",
            "fiscal_year_label": None,
            "source": "ixbrl_context",
            "context_id": ctx.get("context_id"),
        }
    return None


def _singularize_header_phrase(phrase: str) -> str:
    out = re.sub(r"\byears\b", "year", phrase, flags=re.I)
    return re.sub(r"\bquarters\b", "quarter", out, flags=re.I)


def _header_path_candidate_phrases(parts: list[str]) -> list[str]:
    phrases: list[str] = []
    if not parts:
        return phrases

    # Individual parts that already contain a full date
    for p in parts:
        if DATE_RE.search(p):
            phrases.append(_singularize_header_phrase(p))

    # Full vertical path join & sub-joins
    joined = " ".join(parts)
    joined_norm = _singularize_header_phrase(joined)

    # Handle Chinese split header like ["截至6月30日止六个月", "2025年"]
    for i, part in enumerate(parts):
        zh_m = _ZH_MD_ENDED_RE.search(part)
        if zh_m and not DATE_RE.search(part):
            for later in parts[i + 1 :]:
                ym = _YEAR_CELL_RE.fullmatch(later.strip())
                if ym:
                    md = re.sub(r"\s+", "", zh_m.group("md"))
                    phrases.append(f"截至{ym.group(1)}年{md}止{zh_m.group('dur')}")

    # Handle English compound header like "Three and Six Months Ended" + "June 30," + "2025"
    comp = _COMPOUND_MONTHS_RE.search(joined)
    if comp:
        tail = joined[comp.end() :].strip(" ,:")
        # Re-normalize "June 30, 2025" or "June 30 2025"
        for dt in DATE_RE.findall(tail):
            phrases.append(f"{comp.group('first')} months ended {dt}")
            phrases.append(f"{comp.group('second')} months ended {dt}")
        # Also handle split md + year parts after compound prefix
        for i in range(len(parts) - 1):
            md_m = _MD_CELL_RE.fullmatch(parts[i].strip())
            yr_m = _YEAR_CELL_RE.fullmatch(parts[i + 1].strip())
            if md_m and yr_m:
                dt = f"{md_m.group('md')}, {yr_m.group(1)}"
                phrases.append(f"{comp.group('first')} months ended {dt}")
                phrases.append(f"{comp.group('second')} months ended {dt}")

    if DATE_RE.search(joined_norm):
        phrases.append(joined_norm)

    # Also test pairs (e.g. row 0 prefix + row 2 full date, or row 1 prefix + row 2 date)
    for i in range(len(parts)):
        for j in range(i + 1, len(parts)):
            pair = _singularize_header_phrase(f"{parts[i]} {parts[j]}")
            if DATE_RE.search(pair):
                phrases.append(pair)
            if j + 1 < len(parts):
                triple = _singularize_header_phrase(f"{parts[i]} {parts[j]} {parts[j + 1]}")
                if DATE_RE.search(triple):
                    phrases.append(triple)

    return list(dict.fromkeys(phrases))


def extract_html_ixbrl_period_windows(html_text: str) -> list[dict[str, Any]]:
    """Extract verified period windows from BOTH <xbrli:context> and multi-row HTML <table> headers."""
    doc = _get_parsed_html_doc(html_text)
    contexts, units = doc.get_contexts_and_units()
    top_tables, _ = doc.get_top_tables()

    windows: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()

    def _add(win: dict[str, Any]) -> None:
        key = (
            win.get("period_start"),
            win.get("period_end"),
            win.get("period_type"),
            win.get("period_months"),
            win.get("period_weeks"),
            win.get("source"),
        )
        if key not in seen:
            seen.add(key)
            windows.append(win)

    for ctx in contexts.values():
        w = _context_to_period_window(ctx)
        if w is not None:
            _add(w)

    for idx, tbl in enumerate(top_tables, start=1):
        tid = f"table_{idx:04d}"
        grid, _, _ = _expand_table(tbl, contexts, units, max_cols=512)
        if not grid:
            continue
        header_row_count = _detect_header_row_count(grid)
        # Inspect header rows (or at least top 3 rows if header heuristic stopped early)
        scan_rows = max(header_row_count, min(len(grid), 3))
        header_paths = _build_header_paths(grid, scan_rows)
        for path in header_paths:
            for phrase in _header_path_candidate_phrases(path):
                try:
                    w = window(phrase)
                except ValueError:
                    continue
                if w.get("period_end"):
                    w["source"] = "html_table_header"
                    w["table_id"] = tid
                    _add(w)

    return windows


def inspect_ixbrl_coverage(html_text: str) -> dict[str, Any]:
    """Summarize Inline XBRL tag density and segment/geographic axis coverage in an HTML filing."""
    doc = _get_parsed_html_doc(html_text)
    soup = doc.soup
    contexts, units = doc.get_contexts_and_units()
    top_tables, _ = doc.get_top_tables()

    nonfraction_count = 0
    nonnumeric_count = 0
    segment_axis_facts = 0
    geo_axis_facts = 0

    for tag in soup.find_all(True):
        lname = _local_name(tag.name)
        if lname not in ("nonfraction", "nonnumeric"):
            continue
        fact = _parse_ixbrl_tag(tag, contexts, units)
        if fact is None:
            continue
        if fact["tag_type"] == "nonFraction":
            nonfraction_count += 1
        else:
            nonnumeric_count += 1
        dims = fact.get("dimensions") or {}
        if any(_SEGMENT_AXIS_LOCAL_RE.search(_local_name(axis)) for axis in dims):
            segment_axis_facts += 1
        if any(_GEO_AXIS_LOCAL_RE.search(_local_name(axis)) for axis in dims):
            geo_axis_facts += 1

    tables_with_ixbrl = sum(1 for tbl in top_tables if _has_ixbrl_descendant(tbl))
    table_count = len(top_tables)
    return {
        "has_ixbrl": bool(nonfraction_count > 0 or nonnumeric_count > 0),
        "nonfraction_count": nonfraction_count,
        "nonnumeric_count": nonnumeric_count,
        "context_count": len(contexts),
        "unit_count": len(units),
        "segment_axis_facts": segment_axis_facts,
        "geo_axis_facts": geo_axis_facts,
        "table_count": table_count,
        "tables_with_ixbrl": tables_with_ixbrl,
        "coverage_ratio": round(tables_with_ixbrl / table_count, 4) if table_count else 0.0,
    }


def _build_source_value_index(
    soup: BeautifulSoup,
    contexts: dict[str, dict[str, Any]],
    units: dict[str, str],
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], Optional[float], Optional[float], Optional[str]]]]:
    """Build `(all_windows, value_records)` where each record is `(window, raw_val, scaled_val, iso_currency)`."""
    all_windows: list[dict[str, Any]] = []
    seen_wins: set[tuple[Any, ...]] = set()
    value_records: list[tuple[dict[str, Any], Optional[float], Optional[float], Optional[str]]] = []

    def _add_win(win: dict[str, Any]) -> None:
        key = (
            win.get("period_start"),
            win.get("period_end"),
            win.get("period_type"),
            win.get("period_months"),
            win.get("period_weeks"),
            win.get("source"),
        )
        if key not in seen_wins:
            seen_wins.add(key)
            all_windows.append(win)

    ctx_windows: dict[str, dict[str, Any]] = {}
    for cid, ctx in contexts.items():
        w = _context_to_period_window(ctx)
        if w is not None:
            ctx_windows[cid] = w
            _add_win(w)

    # 1. Index all <ix:nonFraction> facts (including statutory <ix:hidden> facts)
    for tag in soup.find_all(True):
        if _local_name(tag.name) != "nonfraction":
            continue
        fact = _parse_ixbrl_tag(tag, contexts, units)
        if fact is None:
            continue
        c_win = ctx_windows.get(fact.get("context_ref") or "")
        if c_win is None:
            continue
        raw_dec = _parse_numeric_token(fact.get("raw_text") or "")
        raw_val = float(raw_dec) if raw_dec is not None else None
        if raw_val is not None and fact.get("sign") == "-" and raw_val > 0:
            raw_val = -raw_val
        scaled_val = fact.get("scaled_value")
        rec_curr = _extract_iso_currency(fact.get("unit"))
        if raw_val is not None or scaled_val is not None:
            value_records.append((c_win, raw_val, scaled_val, rec_curr))

    # 2. Index visible HTML table cells under their column header period windows
    for idx, tbl in enumerate(_top_level_tables(soup), start=1):
        tid = f"table_{idx:04d}"
        grid, _, _ = _expand_table(tbl, contexts, units, max_cols=512)
        if not grid:
            continue
        header_row_count = _detect_header_row_count(grid)
        scan_rows = max(header_row_count, min(len(grid), 3))
        header_paths = _build_header_paths(grid, scan_rows)
        title_text = _table_title(tbl)
        header_flat = " ".join(" ".join(p) for p in header_paths)
        table_meta_text = f"{title_text} {header_flat}"
        tbl_scale = _extract_scale_multiplier(table_meta_text)
        tbl_curr = _extract_iso_currency(table_meta_text)

        col_windows: list[list[dict[str, Any]]] = []
        for path in header_paths:
            cwins: list[dict[str, Any]] = []
            for phrase in _header_path_candidate_phrases(path):
                try:
                    w = window(phrase)
                except ValueError:
                    continue
                if w.get("period_end"):
                    w["source"] = "html_table_header"
                    w["table_id"] = tid
                    _add_win(w)
                    cwins.append(w)
            col_windows.append(cwins)

        data_start = header_row_count if header_row_count < len(grid) else 0
        for row in grid[data_start:]:
            for c_idx, cell in enumerate(row):
                if c_idx >= len(col_windows) or not col_windows[c_idx]:
                    continue
                if cell.get("is_span_continuation"):
                    continue
                cell_text = cell.get("text") or ""
                if not cell_text:
                    continue
                cell_curr = _extract_iso_currency(cell_text) or tbl_curr
                for _, dec_val in _extract_numeric_tokens(cell_text):
                    raw_f = float(dec_val)
                    scaled_f = raw_f * tbl_scale if tbl_scale is not None else None
                    for cw in col_windows[c_idx]:
                        value_records.append((cw, raw_f, scaled_f, cell_curr))

    return all_windows, value_records


def _extract_point_numeric_candidates(
    point: dict[str, Any],
    inherited_unit: Optional[str] = None,
) -> tuple[list[float], Optional[str]]:
    """Extract numeric candidates (raw + unit-scaled) and ISO currency from a point dict."""
    unit_parts = [
        str(point.get(k) or "")
        for k in ("unit", "currency", "scale", "amount_unit", "value_unit")
        if point.get(k) is not None
    ]
    if inherited_unit:
        unit_parts.append(str(inherited_unit))
    unit_text = " ".join(p for p in unit_parts if p).strip()
    point_curr = _extract_iso_currency(unit_text)
    point_scale = _extract_scale_multiplier(unit_text)

    raw_vals: list[float] = []
    for key in _VALUE_FIELD_KEYS:
        val = point.get(key)
        if val is None or isinstance(val, bool):
            continue
        if isinstance(val, (int, float, Decimal)):
            raw_vals.append(float(val))
        else:
            parsed = _parse_numeric_token(str(val))
            if parsed is not None:
                raw_vals.append(float(parsed))
                if point_curr is None:
                    point_curr = _extract_iso_currency(str(val))
                if point_scale is None:
                    point_scale = _extract_scale_multiplier(str(val))

    if not raw_vals:
        skip_num_keys = {"year", "fiscal_year", "rank", "page", "row", "col", "period_months", "period_weeks"}
        for key, val in point.items():
            if key in skip_num_keys or key in _WALK_SKIP_KEYS or key == "period_evidence":
                continue
            if isinstance(val, (int, float, Decimal)) and not isinstance(val, bool):
                raw_vals.append(float(val))

    candidates: list[float] = []
    for rv in raw_vals:
        candidates.append(rv)
        if point_scale is not None:
            candidates.append(rv * point_scale)
    return candidates, point_curr


def _numeric_matches(
    point_candidates: list[float],
    rec_raw: Optional[float],
    rec_scaled: Optional[float],
) -> bool:
    rec_vals = [v for v in (rec_raw, rec_scaled) if v is not None]
    if not rec_vals or not point_candidates:
        return False
    for pv in point_candidates:
        for rv in rec_vals:
            tol = 1e-4 if (abs(pv) < 10.0 and abs(rv) < 10.0) else max(1e-6, abs(rv) * 0.001)
            if abs(pv - rv) <= tol:
                return True
            if abs(pv) >= 1.0 and abs(abs(pv) - abs(rv)) <= tol:
                return True
    return False


def reverify_unverified_periods_from_html_ixbrl(
    payload: dict[str, Any],
    html_text: str,
    context: Optional[dict[str, Any]] = None,
    *,
    mutate: bool = False,
    verify_values: bool = True,
) -> dict[str, Any]:
    """Re-verify unverified period_evidence points against HTML + iXBRL sources.

    When `verify_values=True` (default), enforces cross-source **value + period + unit**
    alignment against `<ix:nonFraction>` facts and HTML table columns rather than checking
    document-wide period existence alone. Classifies each unverified point into:
    - `verified_supported` (aliased as `recovered`)
    - `refuted_mismatch` (value found only under an incompatible period or contradicting currency)
    - `still_unverified`

    Non-destructive by default (`mutate=False`). Uses `finance_report_harness.report_periods.fact_window`
    and `finance_report_harness.period_evidence._compatible` without modifying `finance_report_harness/period_evidence.py`.
    """
    doc = _get_parsed_html_doc(html_text)
    source_html_sha256 = doc.source_sha256
    effective_context = context if context is not None else (context_from(payload) if isinstance(payload, dict) else {})
    soup = doc.soup
    contexts, units = doc.get_contexts_and_units()
    all_windows, value_records = _build_source_value_index(soup, contexts, units)
    ixbrl_contexts = sum(1 for w in all_windows if w.get("source") == "ixbrl_context")
    html_windows = sum(1 for w in all_windows if w.get("source") == "html_table_header")

    checked_unverified = 0
    verified_supported = 0
    refuted_mismatch = 0
    still_unverified = 0
    recovered_paths: list[str] = []
    refuted_paths: list[str] = []

    def _check_point(
        point: dict[str, Any],
        raw_period: str,
        path: str,
        inherited_unit: Optional[str],
    ) -> None:
        nonlocal checked_unverified, verified_supported, refuted_mismatch, still_unverified
        checked_unverified += 1
        try:
            expected = fact_window(raw_period, effective_context)
        except (ValueError, TypeError):
            expected = None
        if expected is None and raw_period:
            try:
                expected = window(raw_period)
            except (ValueError, TypeError):
                expected = None

        if not (expected and expected.get("period_end")):
            still_unverified += 1
            return

        period_exists = any(_compatible(expected, cand) for cand in all_windows)
        if not verify_values:
            if period_exists:
                verified_supported += 1
                recovered_paths.append(path)
                if mutate:
                    prior = dict(point.get("period_evidence") or {})
                    prior["status"] = "supported"
                    prior["basis"] = "html_ixbrl_reverified"
                    prior["reverified"] = True
                    prior["value_verified"] = False
                    prior["source_html_sha256"] = source_html_sha256
                    prior.pop("reason", None)
                    point["period_evidence"] = prior
            else:
                still_unverified += 1
            return

        point_candidates, point_curr = _extract_point_numeric_candidates(point, inherited_unit)
        if not point_candidates:
            still_unverified += 1
            return

        matched_compatible = False
        currency_conflict_on_compatible = False
        matched_incompatible = False
        for rec_win, rec_raw, rec_scaled, rec_curr in value_records:
            if not _numeric_matches(point_candidates, rec_raw, rec_scaled):
                continue
            if _compatible(expected, rec_win):
                if point_curr and rec_curr and point_curr != rec_curr:
                    currency_conflict_on_compatible = True
                else:
                    matched_compatible = True
                    break
            else:
                matched_incompatible = True

        if matched_compatible:
            verified_supported += 1
            recovered_paths.append(path)
            if mutate:
                prior = dict(point.get("period_evidence") or {})
                prior["status"] = "supported"
                prior["basis"] = "html_ixbrl_value_reverified"
                prior["reverified"] = True
                prior["value_verified"] = True
                prior["source_html_sha256"] = source_html_sha256
                prior.pop("reason", None)
                point["period_evidence"] = prior
        elif currency_conflict_on_compatible or (matched_incompatible and period_exists):
            refuted_mismatch += 1
            refuted_paths.append(path)
        else:
            still_unverified += 1

    def _visit(
        node: Any,
        path: str,
        inherited_period: Optional[str] = None,
        inherited_unit: Optional[str] = None,
    ) -> None:
        if isinstance(node, list):
            for idx, child in enumerate(node):
                _visit(child, f"{path}/{idx}", inherited_period=inherited_period, inherited_unit=inherited_unit)
        elif isinstance(node, dict):
            node_unit_parts = [
                str(node.get(k))
                for k in ("unit", "currency", "scale", "table_unit", "amount_unit")
                if node.get(k) is not None and str(node.get(k)).strip()
            ]
            next_unit = " ".join(node_unit_parts) if node_unit_parts else inherited_unit
            pe = node.get("period_evidence")
            if isinstance(pe, dict) and pe.get("status") == "unverified":
                raw = node.get("period") or node.get("time_period") or inherited_period or ""
                _check_point(node, str(raw), path, next_unit)
            for key, child in list(node.items()):
                if key in _WALK_SKIP_KEYS:
                    continue
                if key == "capacity_data" and isinstance(child, dict):
                    for period_label, rows in child.items():
                        _visit(
                            rows,
                            f"{path}/capacity_data/{period_label}",
                            inherited_period=str(period_label),
                            inherited_unit=next_unit,
                        )
                else:
                    _visit(child, f"{path}/{key}", inherited_period=inherited_period, inherited_unit=next_unit)

    _visit(payload, "")

    return {
        "checked_unverified": checked_unverified,
        "verified_supported": verified_supported,
        "refuted_mismatch": refuted_mismatch,
        "still_unverified": still_unverified,
        "recovered": verified_supported,
        "remaining_unverified": refuted_mismatch + still_unverified,
        "verify_values": verify_values,
        "ixbrl_contexts": ixbrl_contexts,
        "html_windows": html_windows,
        "source_html_sha256": source_html_sha256,
        "recovered_paths": recovered_paths,
        "refuted_paths": refuted_paths,
    }


_DISAGG_AXIS_RE = re.compile(
    r"(?:StatementBusinessSegmentsAxis|SegmentsAxis|ProductOrServiceAxis|SubsegmentsAxis|"
    r"StatementGeographicalAxis|EntityGeographicAxis|Geographic.*Axis|"
    r"MajorCustomersAxis|ConcentrationRiskByBenchmarkAxis|DisaggregationOfRevenue)",
    re.I,
)
_REVENUE_CONCEPT_RE = re.compile(
    r"(?:Revenue|Sales|NetSales|OperatingIncome|SegmentProfit|GrossProfit|Premiums|InterestIncome)",
    re.I,
)
_AXIS_FAMILY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("product", re.compile(r"ProductOrServiceAxis|DisaggregationOfRevenue", re.I)),
    ("geo", re.compile(r"StatementGeographicalAxis|EntityGeographicAxis|Geographic.*Axis", re.I)),
    ("customer", re.compile(r"MajorCustomersAxis|ConcentrationRiskByBenchmarkAxis", re.I)),
    ("segment", re.compile(r"StatementBusinessSegmentsAxis|SubsegmentsAxis|SegmentsAxis", re.I)),
)
_ISO_DATE_IX_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def _classify_axis_family(axis_name: str) -> str:
    for fam, pat in _AXIS_FAMILY_PATTERNS:
        if pat.search(axis_name):
            return fam
    return "other"


def _classify_ixbrl_duration_kind(start_date: str, end_date: str) -> str:
    ms = _ISO_DATE_IX_RE.match(str(start_date or "")[:10])
    me = _ISO_DATE_IX_RE.match(str(end_date or "")[:10])
    if not ms or not me:
        return ""
    try:
        from datetime import date as _date

        a = _date(int(ms.group(1)), int(ms.group(2)), int(ms.group(3)))
        b = _date(int(me.group(1)), int(me.group(2)), int(me.group(3)))
    except ValueError:
        return ""
    days = (b - a).days + 1
    if 345 <= days <= 385:
        return "FY"
    if 75 <= days <= 108:
        return "Q"
    if 165 <= days <= 295:
        return "YTD"
    return ""


def extract_ixbrl_period_registry(html_text: str) -> dict[tuple[str, str], str]:
    """Return authoritative ``(period_end, period_type) -> period_start`` from filing ``<xbrli:context>`` tags.

    Prioritizes primary non-dimensional contexts, breaking ties by highest occurrence count.
    Enables deterministic ``period_start`` anchoring for 52/53-week and calendar-transition
    SEC filings even on plain-HTML tables whose cells lack ``<ix:nonFraction>`` wrappers.
    """
    if not html_text:
        return {}
    parsed = _get_parsed_html_doc(html_text)
    contexts, _units = parsed.get_contexts_and_units()
    if not contexts:
        return {}
    # Score each (end_date, kind) -> start_date by (non_dim_hits, total_hits)
    scores: dict[tuple[str, str], dict[str, list[int]]] = {}
    for ctx in contexts.values():
        if not isinstance(ctx, dict):
            continue
        per = ctx.get("period") if isinstance(ctx.get("period"), dict) else ctx
        s_dt = str(per.get("start_date") or "")[:10]
        e_dt = str(per.get("end_date") or "")[:10]
        if not s_dt or not e_dt:
            continue
        kind = _classify_ixbrl_duration_kind(s_dt, e_dt)
        if not kind:
            continue
        has_dims = bool(ctx.get("dimensions"))
        bucket = scores.setdefault((e_dt, kind), {})
        cnt = bucket.setdefault(s_dt, [0, 0])
        if not has_dims:
            cnt[0] += 1
        cnt[1] += 1

    registry: dict[tuple[str, str], str] = {}
    for key, cand_map in scores.items():
        best_start = max(
            cand_map.items(),
            key=lambda kv: (kv[1][0], kv[1][1], kv[0]),
        )[0]
        registry[key] = best_start
    return registry


def discover_ixbrl_dimensional_tables(html_text: str) -> list[dict[str, Any]]:
    """Fast read-only scan of top-level HTML tables containing dimensional ``<ix:nonFraction>`` facts.

    Returns tables ranked by dimensional revenue/segment/product/geographic fact coverage with
    ``axis_families`` tags so auto-discovery surfaces balanced segment + product + geographic tables.
    """
    if not html_text:
        return []
    parsed = _get_parsed_html_doc(html_text)
    contexts, _units = parsed.get_contexts_and_units()
    if not contexts:
        return []
    top_tables, _id_map = parsed.get_top_tables()
    if not top_tables:
        return []

    results: list[dict[str, Any]] = []
    for idx, tbl in enumerate(top_tables, start=1):
        axes_found: set[str] = set()
        families_found: set[str] = set()
        dim_fact_count = 0
        rev_dim_count = 0
        for tag in tbl.find_all(True):
            if _local_name(tag.name) != "nonfraction":
                continue
            ctx_id = _get_attr(tag, "contextref")
            if not ctx_id:
                continue
            ctx = contexts.get(ctx_id)
            if not isinstance(ctx, dict):
                continue
            dims = ctx.get("dimensions") or {}
            if not dims:
                continue
            matched_axes = [ax for ax in dims if _DISAGG_AXIS_RE.search(str(ax))]
            if not matched_axes:
                continue
            dim_fact_count += 1
            for ax in matched_axes:
                ax_short = str(ax).rsplit(":", 1)[-1]
                axes_found.add(ax_short)
                families_found.add(_classify_axis_family(ax_short))
            concept = _get_attr(tag, "name") or ""
            if _REVENUE_CONCEPT_RE.search(concept):
                rev_dim_count += 1
        if dim_fact_count >= 3 and (rev_dim_count >= 2 or len(axes_found) >= 1):
            row_count = len(tbl.find_all("tr"))
            results.append({
                "table_id": f"table_{idx:04d}",
                "table_num": idx,
                "row_count": row_count,
                "axes": sorted(axes_found),
                "axis_families": sorted(families_found),
                "dim_fact_count": dim_fact_count,
                "rev_dim_count": rev_dim_count,
            })

    results.sort(key=lambda r: (-r["rev_dim_count"], -r["dim_fact_count"], r["table_num"]))
    return results


def build_ixbrl_table_structured_digest(
    tbl: Mapping[str, Any],
    *,
    source_role: Optional[str] = None,
) -> dict[str, Any]:
    """Build a compact Cell-to-iXBRL dimensional digest and routing alerts for an extracted HTML table.

    Groups ``<ix:nonFraction>`` cells by ``(parent_group, row_label, concept, dims)`` so the agent
    can see every dimensional series across all comparative periods at a glance without dropping rows.
    """
    eff_role = source_role if source_role is not None else tbl.get("source_role")
    rows = tbl.get("rows") or ()
    if not rows:
        return {}
    header_paths = tbl.get("header_paths") or ()
    parent_group = ""
    series_map: dict[tuple[str, str, str, tuple[tuple[str, str], ...]], list[dict[str, Any]]] = {}
    all_axes: set[str] = set()
    has_undim_pnl_rev = False
    has_product_axis_rev_or_cost = False
    has_2d_seg_cross = False

    _rev_or_cost_re = re.compile(r"(?:Revenue|Sales|CostOfGoods|CostOfRevenue|CostOfSales|CostOfProducts|CostOfServices)", re.I)

    for r_idx, row in enumerate(rows):
        if not isinstance(row, list):
            continue
        non_cont = [c for c in row if isinstance(c, Mapping) and not c.get("is_span_continuation")]
        if not non_cont:
            continue
        # Extract row label (first non-numeric text cell)
        row_label = ""
        has_any_ix = False
        has_any_num = False
        for c in non_cont:
            if c.get("ixbrl_facts"):
                has_any_ix = True
            txt = str(c.get("text") or "").strip()
            if not txt or txt in {"$", "€", "£", "¥", "—", "–", "-", "%"}:
                continue
            if re.fullmatch(r"[\s($¥￥€£+-]*\d[\d,.]*(?:\.\d+)?[)%％\s]*", txt):
                has_any_num = True
                continue
            if not row_label:
                row_label = txt
        if row_label and not has_any_ix and not has_any_num:
            # Skip date/unit header rows; capture section/segment group header rows (e.g. "Engineered Materials", "Net Revenue:")
            if not re.search(r"(?:three|six|nine|twelve)\s+months?\s+ended|years?\s+ended|\bin\s+(?:millions|thousands|billions)\b", row_label, re.I):
                parent_group = row_label.rstrip(":： ").strip()
            continue

        for c in non_cont:
            ix_list = [f for f in (c.get("ixbrl_facts") or ()) if isinstance(f, Mapping) and f.get("tag_type") == "nonFraction"]
            if not ix_list:
                continue
            c_idx = int(c.get("col") or 0)
            col_hdr = " / ".join(header_paths[c_idx]) if 0 <= c_idx < len(header_paths) else ""
            for fx in ix_list:
                concept = str(fx.get("concept") or "")
                dims = fx.get("dimensions") if isinstance(fx.get("dimensions"), Mapping) else {}
                short_dims = tuple(sorted((str(k).rsplit(":", 1)[-1], str(v).rsplit(":", 1)[-1]) for k, v in dims.items()))
                for ax_k, _ in short_dims:
                    all_axes.add(ax_k)
                if not short_dims and _rev_or_cost_re.search(concept):
                    has_undim_pnl_rev = True
                ax_names = {ax_k for ax_k, _ in short_dims}
                if any("ProductOrServiceAxis" in ax for ax in ax_names) and _rev_or_cost_re.search(concept):
                    has_product_axis_rev_or_cost = True
                if (
                    any("Segment" in ax for ax in ax_names)
                    and any(("Geographical" in ax or "MajorCustomers" in ax or "ProductOrService" in ax) for ax in ax_names)
                ):
                    has_2d_seg_cross = True
                per = fx.get("period") if isinstance(fx.get("period"), Mapping) else {}
                s_dt = str(per.get("start_date") or "")[:10]
                e_dt = str(per.get("end_date") or "")[:10]
                inst = str(per.get("instant") or "")[:10]
                pt = "POINT" if inst else _classify_ixbrl_duration_kind(s_dt, e_dt)
                s_key = (parent_group, row_label, concept, short_dims)
                series_map.setdefault(s_key, []).append({
                    "ref_id": fx.get("ref_id") or c.get("ref_id"),
                    "r": r_idx,
                    "c": c_idx,
                    "col_header": col_hdr[:80] if col_hdr else None,
                    "raw": fx.get("raw_text") or c.get("text"),
                    "scale": fx.get("scale"),
                    "unit": fx.get("unit"),
                    "sign": fx.get("sign") or None,
                    "start": s_dt or None,
                    "end": e_dt or inst or None,
                    "pt": pt or None,
                })

    if not series_map:
        return {}

    alerts: list[str] = []
    should_emit_product_axis_alert = (
        has_undim_pnl_rev
        and has_product_axis_rev_or_cost
        and (eff_role is None or str(eff_role) == "statement_total_only")
    )
    if should_emit_product_axis_alert:
        alerts.append(
            "INCOME_STATEMENT_PRODUCT_AXIS_DETECTED: This primary Statement of Operations contains "
            "`ProductOrServiceAxis` revenue/cost rows. DO NOT submit primary face-statement "
            "`ProductOrServiceAxis` rows into `products_services`; extract product/service disaggregation "
            "from the Revenue Disaggregation note, Segment note, or MD&A breakdown tables instead, "
            "while keeping consolidated primary totals in `financial_performance`."
        )
    if has_2d_seg_cross:
        alerts.append(
            "2D_DIMENSIONAL_MATRIX_DETECTED: Cells carry TWO explicit XBRL axes (Segment x Geography/Customer/Product). "
            "For `oversea`, submit EVERY non-total `<Segment> - <Sub-line/Region>` cell across ALL periods "
            "(using the parent group/column segment prefix per Contract N-7), plus 1D segment totals into `business_segments`. "
            "For `supply`, submit ONLY 1D primary-axis totals (Contract S-2) and 1D `MajorCustomersAxis` totals into `major_customers`."
        )

    compact_series: list[dict[str, Any]] = []
    for (p_grp, r_lbl, concept, short_dims), pts in list(series_map.items())[:80]:
        entry: dict[str, Any] = {
            "row": r_lbl,
            "concept": concept.rsplit(":", 1)[-1],
            "points": [{k: v for k, v in p.items() if v is not None} for p in pts],
        }
        if p_grp and p_grp.casefold() != r_lbl.casefold():
            entry["group"] = p_grp
        if short_dims:
            entry["dims"] = dict(short_dims)
        compact_series.append(entry)

    out: dict[str, Any] = {
        "axes": sorted(all_axes),
        "series_count": len(series_map),
        "series": compact_series,
    }
    if alerts:
        out["routing_alerts"] = alerts
    return out

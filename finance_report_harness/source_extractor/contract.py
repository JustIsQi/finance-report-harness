"""Normalize extracted records with the packaged domain lexicon."""
from __future__ import annotations

from collections import Counter
import copy
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
from typing import Any, Mapping, Optional, Sequence
import unicodedata

from finance_report_harness.extraction_rules import opening_balance_date, strip_metric_suffix

CONTRACT_VERSION = "extraction-contract-v2.0"
LEXICON_PATH = Path(__file__).with_name("contract_lexicon_v1.json")

_LEXICON: dict[str, Any] = json.loads(LEXICON_PATH.read_text(encoding="utf-8"))
LEXICON_VERSION: str = str(_LEXICON.get("lexicon_version") or "contract-lexicon-v1.0")

_SUMMARY_EXACT_SET = frozenset(str(x).casefold() for x in _LEXICON.get("summary_exact_terms") or ())
_AGG_SHARE_TYPE_VALUES = frozenset(str(x).casefold() for x in _LEXICON.get("aggregate_share_types") or ())
_SH_NATURE_NON_NATURE_VALUES = frozenset(
    str(x).casefold() for x in _LEXICON.get("non_nature_shareholder_placeholders") or ()
)
_CORPORATE_KEYWORDS = tuple(str(x).casefold() for x in _LEXICON.get("corporate_keywords") or ())
_PERSON_EN_TITLES = frozenset(str(x).casefold() for x in _LEXICON.get("person_en_titles") or ())
_PERSON_EN_HONORS = frozenset(str(x) for x in _LEXICON.get("person_en_honors") or ())
_PERSON_ZH_HONORIFICS = tuple(sorted((str(x) for x in _LEXICON.get("person_zh_honorifics") or ()), key=len, reverse=True))
_MONETARY_CURRENCY_TOKENS = tuple(str(x).casefold() for x in _LEXICON.get("monetary_currency_tokens") or ())
_NON_CAPACITY_WC_SET = frozenset(str(x).casefold() for x in _LEXICON.get("non_capacity_working_capital_terms") or ())
_TX_CATEGORY_SUFFIXES = tuple(
    sorted((str(x) for x in _LEXICON.get("tx_category_agreement_suffixes") or ()), key=len, reverse=True)
)

_LEXICON_HITS: Counter[str] = Counter()


def _record_lexicon_hit(category: str, token: str) -> None:
    _LEXICON_HITS[f"{category}:{token}"] += 1


def reset_lexicon_telemetry() -> None:
    _LEXICON_HITS.clear()


def get_lexicon_telemetry() -> dict[str, Any]:
    by_cat: dict[str, int] = {}
    for k, cnt in _LEXICON_HITS.items():
        cat = k.partition(":")[0]
        by_cat[cat] = by_cat.get(cat, 0) + cnt
    return {
        "lexicon_version": LEXICON_VERSION,
        "total_hits": sum(_LEXICON_HITS.values()),
        "hits_by_category": dict(sorted(by_cat.items())),
        "top_tokens": _LEXICON_HITS.most_common(20),
    }


VALID_FACT_PERIOD_TYPES = frozenset({"FY", "Q", "YTD", "POINT", "RANGE"})
_H1_PERIOD_TYPES = frozenset({"H1", "1H", "HY", "HALF", "INTERIM", "半年度", "上半年", "中期"})

# Contract T-5: dual-track metric classification.
UNCONDITIONAL_TEXT_METRICS = frozenset({
    "transaction_content",
    "concerted_action_note",
    "business_scope",
    "business_description",
    "supply_content",
    "business_content",
})
CONDITIONAL_PROSE_METRICS = frozenset({
    "shareholder_nature",
    "relationship",
})

# Minimal pure structural/format regexes (no closed industry/company wordlists)
_MULTI_CLAUSE_SEP_RE = re.compile(r"[/╱;；,，、]|(?:以及|及)|\band\b", re.I)
_CJK_CHAR_RE = re.compile(r"[\u3400-\u9fff]")
_ASCII_WORD_RE = re.compile(r"[A-Za-z]+")
_WRAPPING_PARENS_RE = re.compile(r"^[（(]\s*([^()（）]+?)\s*[)）]$")
_LEADING_LIST_INDEX_RE = re.compile(
    r"^\s*(?:\d+(?:[、)）]|[．.](?!\d))|[（(]\s*\d+\s*[)）]|[一二三四五六七八九十]+[、.．])\s*"
)
_TRAILING_FOOTNOTE_RE = re.compile(
    r"(?:\s*[（(\[]\s*(?:(?:注|註)\s*\d*|notes?\s*\d+)\s*[)）\]]"
    r"|\s*[（(]\s*[ivxIVX]{1,4}\s*[)）]"
    r"|\s*\[\d+\]"
    r"|\s*[*†‡#]+)+$",
    re.I,
)
_TRAILING_NON_ABBR_PUNCT_RE = re.compile(r"[\s\-—–_:：,，。;；]+$")
_CJK_SPACE_RE = re.compile(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])")
_MBC_SUBTOTAL_PREFIX_RE = re.compile(r"^(?:sub-?total)\s*[:：\-—–]\s*", re.I)
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_WEEKS_ENDED_RE = re.compile(
    r"\b(13|14|26|27|39|40|52|53)[-\s]+weeks?\s+ended\b|"
    r"(?:截至[^，。；\n]{0,24}止)?(13|14|26|27|39|40|52|53)\s*(?:个|個)?(?:周|週)",
    re.I,
)
_EN_COMPOUND_SCALE_UNIT_RE = re.compile(
    r"\b(thousand|million|billion|trillion)s(?:\s+(?!of\s+[^,;()]{1,45}\bdaily\b)(?:of\s+)?)(?=[A-Za-z])",
    re.I,
)
_UNIT_TRAD_SL_TRANS = str.maketrans(
    "億萬噸臺個雙輛條塊隻盞顆張╱／∕",
    "亿万吨台个双辆条块只盏颗张///",
)


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    return " ".join(text.replace("\u00a0", " ").split())


def is_numeric_fact(fact: Any) -> bool:
    """Return True if a NormalizedFact or fact mapping holds a numeric (non-bool) value."""
    val = fact.get("value") if isinstance(fact, Mapping) else getattr(fact, "value", None)
    if isinstance(val, bool):
        return False
    return isinstance(val, (int, float, Decimal))


def classify_fact_track(fact: Any) -> str:
    """Classify a NormalizedFact or fact mapping into ``'core'`` or ``'text'`` (Contract T-5)."""
    if isinstance(fact, Mapping):
        metric = _clean_text(fact.get("metric_norm") or fact.get("metric")).lower()
        val = fact.get("value")
    else:
        metric = _clean_text(getattr(fact, "metric_norm", None) or getattr(fact, "metric", None)).lower()
        val = getattr(fact, "value", None)

    if is_numeric_fact(fact):
        return "core"
    if metric in UNCONDITIONAL_TEXT_METRICS:
        return "text"
    if metric in CONDITIONAL_PROSE_METRICS:
        sv = _clean_text(val)
        if not sv:
            return "core"
        if _MULTI_CLAUSE_SEP_RE.search(sv):
            return "text"
        if len(_CJK_CHAR_RE.findall(sv)) > 14:
            return "text"
        if len(_ASCII_WORD_RE.findall(sv)) > 7:
            return "text"
    return "core"


def _has_corporate_keyword(text: str) -> bool:
    low = text.casefold()
    for kw in _CORPORATE_KEYWORDS:
        if kw in low:
            _record_lexicon_hit("corporate_keywords", kw)
            return True
    return False


def normalize_contract_entity(name: Any, *, section: str = "") -> str:
    """Apply Contract N-3 structural entity cleanup while preserving English legal-suffix dots."""
    s = _clean_text(name)
    if not s:
        return ""
    wrapped = _WRAPPING_PARENS_RE.match(s)
    if wrapped:
        s = wrapped.group(1).strip()
    s = _LEADING_LIST_INDEX_RE.sub("", s).strip()
    s = _TRAILING_FOOTNOTE_RE.sub("", s).strip()
    s = _TRAILING_NON_ABBR_PUNCT_RE.sub("", s).strip()
    s = _CJK_SPACE_RE.sub("", s)
    sec = _clean_text(section).lower()
    if sec == "main_business_composition":
        stripped_sub = _MBC_SUBTOTAL_PREFIX_RE.sub("", s).strip()
        if stripped_sub:
            s = stripped_sub
    return s


def _strip_leading_en_title(text: str) -> str:
    parts = text.split(None, 1)
    if len(parts) == 2:
        tok = parts[0].rstrip(".").casefold()
        if tok in _PERSON_EN_TITLES and len(parts[1].strip()) >= 3:
            _record_lexicon_hit("person_en_titles", tok)
            return parts[1].strip()
    return text


def _strip_trailing_en_honors(text: str) -> str:
    cur = text
    while True:
        trimmed = cur.rstrip()
        if "," in trimmed:
            head, tail = trimmed.rsplit(",", 1)
            if tail.strip() in _PERSON_EN_HONORS and len(head.strip()) >= 3:
                _record_lexicon_hit("person_en_honors", tail.strip())
                cur = head.strip()
                continue
        parts = trimmed.rsplit(None, 1)
        if len(parts) == 2 and parts[1] in _PERSON_EN_HONORS and len(parts[0].strip()) >= 3:
            _record_lexicon_hit("person_en_honors", parts[1])
            cur = parts[0].strip()
            continue
        break
    return cur


def _strip_trailing_zh_honorific(text: str) -> tuple[str, bool]:
    for hon in _PERSON_ZH_HONORIFICS:
        if text.endswith(hon) and len(text) > len(hon):
            _record_lexicon_hit("person_zh_honorifics", hon)
            return text[: -len(hon)].strip(), True
    return text, False


def normalize_person_honorific(name: Any, *, allow_shareholder: bool = False) -> str:
    """Apply Contract N-4 person honorific stripping (preserving original script)."""
    s = normalize_contract_entity(name)
    if not s:
        return ""
    if allow_shareholder:
        if _has_corporate_keyword(s):
            return s
        s = _strip_leading_en_title(s)
        stem, stripped = _strip_trailing_zh_honorific(s)
        if stripped:
            cjk_count = len(_CJK_CHAR_RE.findall(stem))
            ascii_words = _ASCII_WORD_RE.findall(stem)
            if (2 <= cjk_count <= 5 and cjk_count == len(stem)) or (cjk_count == 0 and 2 <= len(ascii_words) <= 4):
                return stem
        return s

    s2 = _strip_trailing_en_honors(_strip_leading_en_title(s))
    stem, stripped = _strip_trailing_zh_honorific(s2)
    if stripped and len(stem) >= 2:
        s2 = stem
    return s2 or s


def normalize_product_entity(name: Any) -> str:
    """Apply N-5 to a dimensional label, preserving an all-metric label."""
    s = normalize_contract_entity(name)
    stem = strip_metric_suffix(s)
    if stem != s:
        _record_lexicon_hit("product_metric_suffixes", s[len(stem):])
    return stem


def normalize_project_entity(name: Any) -> str:
    """Apply Contract N-3 structural entity cleanup to project names (no closed verb-list stripping)."""
    return normalize_contract_entity(name)


def is_excluded_fundraising_working_capital(name: Any) -> bool:
    """Return True for pure working-capital / debt-repayment rows from contract_lexicon_v1."""
    s = normalize_project_entity(name)
    if not s:
        return False
    low = s.casefold()
    if low in _NON_CAPACITY_WC_SET:
        _record_lexicon_hit("non_capacity_working_capital_terms", low)
        return True
    return False


def normalize_education_level(value: Any) -> str:
    """Clean education_level text without ad-hoc verbose-degree rewrite regexes."""
    return _clean_text(value)


def normalize_transaction_category(value: Any) -> str:
    """Apply Contract T-1 cleanup to related-party transaction_category."""
    s = _clean_text(value)
    if not s:
        return ""
    s = _TRAILING_FOOTNOTE_RE.sub("", s).strip()
    s = _TRAILING_NON_ABBR_PUNCT_RE.sub("", s).strip()
    for suf in _TX_CATEGORY_SUFFIXES:
        if s.endswith(suf) and len(_CJK_CHAR_RE.findall(s[: -len(suf)])) >= 2:
            _record_lexicon_hit("tx_category_agreement_suffixes", suf)
            return s[: -len(suf)].strip()
    return s


def normalize_physical_unit(unit: Any) -> str:
    """Apply Contract U-3: Traditional -> Simplified + Unicode slash unification + English scale grammar."""
    s = _clean_text(unit)
    if not s:
        return ""
    s = s.translate(_UNIT_TRAD_SL_TRANS)
    s = _EN_COMPOUND_SCALE_UNIT_RE.sub(r"\1 ", s)
    return s


def normalize_contract_period_type(period_type: Any) -> str:
    """Apply Contract P-1: map non-standard H1/1H/HY fact period_type to YTD."""
    pt = _clean_text(period_type).upper()
    if not pt:
        return ""
    if pt in _H1_PERIOD_TYPES:
        return "YTD"
    return pt


def derive_week_period_start(period_end: Any, text_hint: Any) -> str:
    """Apply Contract P-2: derive exact period_start ONLY when explicit week count is disclosed."""
    pe = _clean_text(period_end)[:10]
    m_date = _ISO_DATE_RE.match(pe)
    if not m_date or not text_hint:
        return ""
    m_wk = _WEEKS_ENDED_RE.search(_clean_text(text_hint))
    if not m_wk:
        return ""
    wk_str = m_wk.group(1) or m_wk.group(2)
    if not wk_str:
        return ""
    weeks = int(wk_str)
    try:
        end_dt = date(int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3)))
    except ValueError:
        return ""
    start_dt = end_dt - timedelta(days=weeks * 7 - 1)
    return start_dt.isoformat()


def is_summary_entity(name: Any, *, section: str = "") -> bool:
    """Apply Contract U-5: True for exact summary/total labels outside financial_performance."""
    sec = _clean_text(section).lower()
    if sec in {"financial_performance", "supply_chain_summary"}:
        return False
    s = _clean_text(name)
    if not s:
        return False
    compact = s.strip(" :：()（）[]【】").casefold()
    compact_no_sp = compact.replace(" ", "")
    if compact in _SUMMARY_EXACT_SET:
        _record_lexicon_hit("summary_exact_terms", compact)
        return True
    if compact_no_sp in _SUMMARY_EXACT_SET:
        _record_lexicon_hit("summary_exact_terms", compact_no_sp)
        return True
    return False


def is_excluded_non_physical_capacity(entity: Any, *, unit: Any = "", metric: Any = "") -> bool:
    """Apply Contract C-1/C-2 structural check: reject facility-count metric or monetary-only unit."""
    ent = _clean_text(entity)
    u = normalize_physical_unit(unit)
    met = _clean_text(metric).lower()
    if not ent:
        return False
    if met == "company_facility_count":
        return True
    if u:
        u_low = u.casefold()
        u_words = set(u_low.replace("/", " ").split())
        for tok in _MONETARY_CURRENCY_TOKENS:
            is_alpha = tok.isascii() and tok.isalpha()
            hit = (tok in u_words) if is_alpha else (tok in u_low)
            if hit:
                _record_lexicon_hit("monetary_currency_tokens", tok)
                return True
    return False


def _to_decimal(val: Any) -> Optional[Decimal]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return Decimal(str(val).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


def _decimal_to_num(d: Decimal) -> int | float:
    norm = d.normalize()
    if norm == norm.to_integral_value():
        return int(norm)
    return float(norm)


def normalize_shareholders_contract(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Apply Contract S-3 & N-4 to supply shareholders compiler rows."""
    cleaned_rows: list[dict[str, Any]] = []
    for raw in rows or ():
        if not isinstance(raw, Mapping):
            continue
        row = copy.deepcopy(dict(raw))
        nm = normalize_person_honorific(row.get("name"), allow_shareholder=True)
        if not nm or is_summary_entity(nm, section="shareholders"):
            continue
        row["name"] = nm
        sn = _clean_text(row.get("shareholder_nature"))
        if sn and (
            sn.replace(" ", "").casefold() == nm.replace(" ", "").casefold()
            or sn.casefold() in _SH_NATURE_NON_NATURE_VALUES
        ):
            if sn.casefold() in _SH_NATURE_NON_NATURE_VALUES:
                _record_lexicon_hit("non_nature_shareholder_placeholders", sn.casefold())
            row.pop("shareholder_nature", None)
        st = _clean_text(row.get("share_type"))
        if st.casefold() in _AGG_SHARE_TYPE_VALUES:
            _record_lexicon_hit("aggregate_share_types", st.casefold())
            row.pop("share_type", None)
        cleaned_rows.append(row)

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in cleaned_rows:
        key = (row["name"].casefold(), _clean_text(row.get("period_end") or ""))
        grouped.setdefault(key, []).append(row)

    result: list[dict[str, Any]] = []
    for grp in grouped.values():
        if len(grp) == 1:
            result.append(grp[0])
            continue
        distinct_types = {_clean_text(r.get("share_type")).casefold() for r in grp if _clean_text(r.get("share_type"))}
        has_missing_type = any(not _clean_text(r.get("share_type")) for r in grp)
        if len(distinct_types) >= 2:
            typed_rows = [r for r in grp if _clean_text(r.get("share_type"))]
            untyped_rows = [r for r in grp if not _clean_text(r.get("share_type"))]
            if untyped_rows and typed_rows:
                primary_t = typed_rows[0]
                for ur in untyped_rows:
                    for fk, fv in ur.items():
                        if fv not in (None, "") and primary_t.get(fk) in (None, ""):
                            primary_t[fk] = fv
            result.extend(typed_rows)
        elif has_missing_type or len(distinct_types) <= 1:
            merged = dict(grp[0])
            for sum_field in ("unrestricted_shares", "restricted_shares", "period_end_holdings"):
                vals = [_to_decimal(r.get(sum_field)) for r in grp]
                non_null = [v for v in vals if v is not None]
                if len(non_null) >= 2:
                    mx = max(non_null)
                    rest_sum = sum(non_null, Decimal(0)) - mx
                    if mx > 0 and rest_sum > 0 and abs(mx - rest_sum) <= Decimal("0.005") * mx:
                        merged[sum_field] = _decimal_to_num(mx)
                    elif len({v for v in non_null}) == 1:
                        merged[sum_field] = _decimal_to_num(non_null[0])
                    else:
                        merged[sum_field] = _decimal_to_num(sum(non_null, Decimal(0)))
                elif len(non_null) == 1:
                    merged[sum_field] = _decimal_to_num(non_null[0])
            for extra_r in grp[1:]:
                for k, v in extra_r.items():
                    if v not in (None, "") and merged.get(k) in (None, ""):
                        merged[k] = v
            result.append(merged)

    # Structural S-3 guard: drop standalone restricted-only unlock rows when >=5 normal top-10 rows exist.
    normal_sh_count = sum(
        1
        for r in result
        if r.get("period_end_holdings") not in (None, "")
        or r.get("shareholding_percentage") not in (None, "")
        or r.get("unrestricted_shares") not in (None, "")
    )
    if normal_sh_count >= 5:
        filtered_res: list[dict[str, Any]] = []
        for r in result:
            has_core_sh = (
                r.get("period_end_holdings") not in (None, "")
                or r.get("shareholding_percentage") not in (None, "")
                or r.get("unrestricted_shares") not in (None, "")
            )
            st_val = _clean_text(r.get("share_type"))
            if not has_core_sh and r.get("restricted_shares") not in (None, "") and (not st_val or "限售" in st_val):
                continue
            filtered_res.append(r)
        result = filtered_res
    return result


def normalize_transaction_content_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    report_period_end: str = "",
) -> list[dict[str, Any]]:
    """Apply Contract T-1 and single-row cap+actual merge to supply related_transactions."""
    _ = report_period_end
    prepared: list[dict[str, Any]] = []
    for raw in rows or ():
        if not isinstance(raw, Mapping):
            continue
        row = copy.deepcopy(dict(raw))
        party = normalize_contract_entity(row.get("related_party_name"), section="related_transactions")
        if party:
            row["related_party_name"] = party
        cat = normalize_transaction_category(row.get("transaction_category"))
        if cat:
            row["transaction_category"] = cat
        if row.get("transaction_content") is not None:
            row["transaction_content"] = _clean_text(row.get("transaction_content"))
        prepared.append(row)

    # WS5-2: Consolidate split cap-only (`approved_quota`) + actual-only (`current_amount`) rows
    # belonging to the same continuing connected transaction `(party, category, currency, period_end)`.
    merged_tx: list[dict[str, Any]] = []
    cap_actual_buckets: dict[tuple[str, str, str, str], list[int]] = {}
    for row in prepared:
        bkey = (
            _clean_text(row.get("related_party_name")).casefold(),
            _clean_text(row.get("transaction_category")).casefold(),
            _clean_text(row.get("currency")).casefold(),
            _clean_text(row.get("period_end")),
        )
        merged_into = False
        if bkey[0] and bkey[1] and bkey in cap_actual_buckets:
            has_cap = row.get("approved_quota") not in (None, "")
            has_act = row.get("current_amount") not in (None, "")
            if has_cap ^ has_act:
                for prev_idx in cap_actual_buckets[bkey]:
                    prev_row = merged_tx[prev_idx]
                    p_cap = prev_row.get("approved_quota") not in (None, "")
                    p_act = prev_row.get("current_amount") not in (None, "")
                    if (has_cap and not p_cap and p_act) or (has_act and not p_act and p_cap):
                        for fk, fv in row.items():
                            if fv not in (None, "") and prev_row.get(fk) in (None, ""):
                                prev_row[fk] = fv
                        merged_into = True
                        break
        if not merged_into:
            cap_actual_buckets.setdefault(bkey, []).append(len(merged_tx))
            merged_tx.append(row)
    return merged_tx


def _normalize_oversea_period_list(periods: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for pt in periods or ():
        if not isinstance(pt, Mapping):
            continue
        item = dict(pt)
        if item.get("period_type"):
            item["period_type"] = normalize_contract_period_type(item.get("period_type"))
        if item.get("unit"):
            item["unit"] = normalize_physical_unit(item.get("unit"))
        out.append(item)
    return out


def apply_contract_to_compiler_data(
    graph: str,
    compiler_data: Mapping[str, Any],
    *,
    market: str = "",
    form_type: str = "",
    report_period_end: str = "",
    issuer_name: str = "",
) -> dict[str, Any]:
    """Deterministically normalize a Layer-1 compiler JSON under ``extraction-contract-v2.0``."""
    _ = market, issuer_name
    if not isinstance(compiler_data, Mapping) or not compiler_data:
        return dict(compiler_data or {})
    data = copy.deepcopy(dict(compiler_data))
    g = _clean_text(graph).lower()

    if g == "supply":
        for key, name_field, sec in (
            ("major_suppliers", "supplier_name", "major_suppliers"),
            ("major_customers", "customer_name", "major_customers"),
            ("subsidiaries", "subsidiary_name", "subsidiaries"),
            ("related_companies", "related_party_name", "related_companies"),
        ):
            if isinstance(data.get(key), list):
                cleaned_list = []
                for row in data[key]:
                    if not isinstance(row, Mapping):
                        continue
                    r = dict(row)
                    nm = normalize_contract_entity(r.get(name_field), section=sec)
                    if not nm or is_summary_entity(nm, section=sec):
                        continue
                    r[name_field] = nm
                    cleaned_list.append(r)
                data[key] = cleaned_list

        if isinstance(data.get("persons"), list):
            cleaned_persons = []
            for row in data["persons"]:
                if not isinstance(row, Mapping):
                    continue
                r = dict(row)
                p_field = "person_name" if "person_name" in r else "name"
                nm = normalize_person_honorific(r.get(p_field), allow_shareholder=False)
                if not nm:
                    continue
                r[p_field] = nm
                if r.get("education_level"):
                    r["education_level"] = normalize_education_level(r["education_level"])
                cleaned_persons.append(r)
            data["persons"] = cleaned_persons

        if isinstance(data.get("shareholders"), list):
            data["shareholders"] = normalize_shareholders_contract(data["shareholders"])

        if isinstance(data.get("related_transactions"), list):
            data["related_transactions"] = normalize_transaction_content_rows(
                data["related_transactions"],
                report_period_end=report_period_end,
            )

        if isinstance(data.get("main_business_composition"), list):
            cleaned_mbc = []
            for row in data["main_business_composition"]:
                if not isinstance(row, Mapping):
                    continue
                r = dict(row)
                nm = normalize_contract_entity(r.get("product_name"), section="main_business_composition")
                nm = strip_metric_suffix(nm)
                if not nm or is_summary_entity(nm, section="main_business_composition"):
                    continue
                r["product_name"] = nm
                cleaned_mbc.append(r)
            data["main_business_composition"] = cleaned_mbc

        if isinstance(data.get("product_volumes"), list):
            cleaned_vols = []
            for row in data["product_volumes"]:
                if not isinstance(row, Mapping):
                    continue
                r = dict(row)
                nm = normalize_product_entity(r.get("product_name"))
                if not nm or is_summary_entity(nm, section="product_volumes"):
                    continue
                r["product_name"] = nm
                if r.get("unit"):
                    r["unit"] = normalize_physical_unit(r.get("unit"))
                cleaned_vols.append(r)
            data["product_volumes"] = cleaned_vols

    elif g == "capacity":
        cap_data = data.get("capacity_data")
        pctx = data.get("period_context") if isinstance(data.get("period_context"), Mapping) else {}
        ctx_ps = _clean_text(pctx.get("report_period_start"))[:10]
        ctx_pe = _clean_text(pctx.get("report_period_end") or report_period_end)[:10]
        ctx_pt = normalize_contract_period_type(pctx.get("report_period_kind"))
        if not ctx_pt and form_type:
            ft_up = _clean_text(form_type).upper().removesuffix("/A")
            if ft_up in {"ANNUAL", "ARS", "10-K", "20-F", "40-F"}:
                ctx_pt = "FY"
            elif ft_up in {"INTERIM", "INTRM"}:
                ctx_pt = "YTD"
            elif ft_up in {"10-Q", "QUARTERLY"}:
                ctx_pt = "Q"
        if isinstance(cap_data, Mapping):
            new_cap_data: dict[str, list[dict[str, Any]]] = {}
            for period_k, rows in cap_data.items():
                if not isinstance(rows, list):
                    continue
                kept_rows: list[dict[str, Any]] = []
                for raw in rows:
                    if not isinstance(raw, Mapping):
                        continue
                    r = dict(raw)
                    rt = _clean_text(r.get("record_type")).lower()
                    if r.get("period_type"):
                        r["period_type"] = normalize_contract_period_type(r.get("period_type"))
                    for u_field in (
                        "unit",
                        "capacity_unit",
                        "production_unit",
                        "sales_unit",
                        "inventory_unit",
                        "production_volume_unit",
                        "sales_volume_unit",
                        "inventory_volume_unit",
                    ):
                        if r.get(u_field):
                            r[u_field] = normalize_physical_unit(r.get(u_field))

                    if rt == "product_capacity":
                        nm = normalize_product_entity(r.get("product"))
                        r_pt_u = _clean_text(r.get("period_type")).upper()
                        r_ps_c, r_pe_c = _clean_text(r.get("period_start"))[:10], _clean_text(r.get("period_end"))[:10]
                        if r_pt_u == "RANGE":
                            continue
                        if r_ps_c and r_pe_c and _ISO_DATE_RE.match(r_ps_c) and _ISO_DATE_RE.match(r_pe_c):
                            try:
                                if (date.fromisoformat(r_pe_c) - date.fromisoformat(r_ps_c)).days + 1 > 400:
                                    continue
                            except ValueError:
                                pass
                        u_any = (
                            r.get("capacity_unit")
                            or r.get("production_unit")
                            or r.get("sales_unit")
                            or r.get("inventory_unit")
                            or r.get("production_volume_unit")
                            or r.get("sales_volume_unit")
                            or r.get("inventory_volume_unit")
                            or r.get("unit")
                            or ""
                        )
                        if not nm or is_summary_entity(nm, section=rt) or is_excluded_non_physical_capacity(nm, unit=u_any):
                            continue
                        r["product"] = nm
                    elif rt == "plant_base_capacity":
                        r_pt_u = _clean_text(r.get("period_type")).upper()
                        r_ps_c, r_pe_c = _clean_text(r.get("period_start"))[:10], _clean_text(r.get("period_end"))[:10]
                        if r_pt_u == "RANGE":
                            continue
                        if r_ps_c and r_pe_c and _ISO_DATE_RE.match(r_ps_c) and _ISO_DATE_RE.match(r_pe_c):
                            try:
                                if (date.fromisoformat(r_pe_c) - date.fromisoformat(r_ps_c)).days + 1 > 400:
                                    continue
                            except ValueError:
                                pass
                        base = normalize_contract_entity(r.get("base_name"), section=rt)
                        prod = normalize_product_entity(r.get("product"))
                        u_any = (
                            r.get("capacity_unit")
                            or r.get("production_unit")
                            or r.get("sales_unit")
                            or r.get("inventory_unit")
                            or r.get("production_volume_unit")
                            or r.get("sales_volume_unit")
                            or r.get("inventory_volume_unit")
                            or r.get("unit")
                            or ""
                        )
                        combined = f"{base}::{prod}" if (base and prod) else (base or prod)
                        if not combined or is_summary_entity(combined, section=rt) or is_excluded_non_physical_capacity(combined, unit=u_any):
                            continue
                        if base:
                            r["base_name"] = base
                        if prod:
                            r["product"] = prod
                    elif rt in {"fundraising_project", "construction_project"}:
                        pnm = normalize_project_entity(r.get("project_name"))
                        if not pnm or is_summary_entity(pnm, section=rt):
                            continue
                        if rt == "fundraising_project" and is_excluded_fundraising_working_capital(pnm):
                            continue
                        r["project_name"] = pnm
                        if rt == "construction_project" and r.get("balance_side") == "opening":
                            evidence = dict(r.get("period_evidence") or {})
                            end = opening_balance_date(evidence.get("header_date", ""), pctx,
                                                       column_header=evidence.get("column_header", ""))
                            if not end or (r.get("period_end") and r["period_end"] != end):
                                evidence.update(status="unverified", reason="P-5")
                            else:
                                r.update(period_type="POINT", period_start="", period_end=end)
                            r["period_evidence"] = evidence
                        r_ps = _clean_text(r.get("period_start"))[:10]
                        r_pe = _clean_text(r.get("period_end"))[:10]
                        if ctx_pe and r_pe == ctx_pe and ctx_ps and r_ps and r_ps != ctx_ps:
                            try:
                                d_span = (date.fromisoformat(r_pe) - date.fromisoformat(r_ps)).days + 1
                                if d_span > 375 or r_ps < ctx_ps:
                                    r["period_start"] = ctx_ps
                                    if ctx_pt:
                                        r["period_type"] = ctx_pt
                            except ValueError:
                                pass
                    kept_rows.append(r)
                if kept_rows:
                    for kr in kept_rows:
                        kr_rt = _clean_text(kr.get("record_type")).lower()
                        kr_ps = _clean_text(kr.get("period_start"))[:10]
                        kr_pe = _clean_text(kr.get("period_end"))[:10]
                        target_k = str(period_k)
                        if (
                            kr_rt in {"fundraising_project", "construction_project"}
                            and ctx_ps
                            and ctx_pe
                            and kr_ps == ctx_ps
                            and kr_pe == ctx_pe
                            and (".." in target_k or " to " in target_k.lower())
                            and ctx_ps not in target_k
                        ):
                            target_k = f"{ctx_ps}..{ctx_pe}"
                        new_cap_data.setdefault(target_k, []).append(kr)

            def _cap_row_merge_key(cr: Mapping[str, Any]) -> tuple[str, ...]:
                rt_k = _clean_text(cr.get("record_type")).lower()
                if rt_k == "product_capacity":
                    ek = _clean_text(cr.get("product")).casefold()
                elif rt_k == "plant_base_capacity":
                    ek = f"{_clean_text(cr.get('base_name')).casefold()}::{_clean_text(cr.get('product')).casefold()}"
                else:
                    ek = _clean_text(cr.get("project_name")).casefold()
                return (
                    rt_k,
                    ek,
                    _clean_text(cr.get("location_path") or ""),
                    _clean_text(cr.get("period_start"))[:10],
                    _clean_text(cr.get("period_end"))[:10],
                    _clean_text(cr.get("period_type")).upper(),
                    _clean_text(cr.get("balance_side")),
                )

            merged_cap_by_mkey: dict[tuple[str, ...], tuple[str, dict[str, Any]]] = {}
            ordered_mkeys: list[tuple[str, ...]] = []
            for pk_name, pk_rows in new_cap_data.items():
                for kr in pk_rows:
                    mk = _cap_row_merge_key(kr)
                    if mk not in merged_cap_by_mkey:
                        merged_cap_by_mkey[mk] = (pk_name, kr)
                        ordered_mkeys.append(mk)
                    else:
                        _, dst = merged_cap_by_mkey[mk]
                        for fk, fv in kr.items():
                            if fv not in (None, "") and dst.get(fk) in (None, ""):
                                dst[fk] = fv
            consolidated_cap_data: dict[str, list[dict[str, Any]]] = {}
            for mk in ordered_mkeys:
                pk_name, merged_r = merged_cap_by_mkey[mk]
                consolidated_cap_data.setdefault(pk_name, []).append(merged_r)

            # Structural arithmetic guard: drop project_progress when >=3 fundraising rows carry
            # percentages summing <=105% that match planned-allocation share rather than utilized/planned.
            for pk_rows in consolidated_cap_data.values():
                fr_prog_rows = []
                for cr in pk_rows:
                    if _clean_text(cr.get("record_type")).lower() != "fundraising_project":
                        continue
                    pr_raw = _clean_text(cr.get("project_progress"))
                    pr_d = _to_decimal(pr_raw.rstrip("%％")) if pr_raw else None
                    pl_d = _to_decimal(cr.get("investment_amount_planned"))
                    ut_d = _to_decimal(cr.get("investment_amount_accumulated"))
                    if ut_d is None:
                        ut_d = _to_decimal(cr.get("investment_amount_reported"))
                    if pr_d is not None and pl_d is not None and pl_d > 0:
                        pr_ratio = pr_d / Decimal("100") if pr_d > Decimal("1") or "%" in pr_raw or "％" in pr_raw else pr_d
                        fr_prog_rows.append((cr, pr_ratio, pl_d, ut_d))
                if len(fr_prog_rows) >= 3:
                    prog_sum = sum((x[1] for x in fr_prog_rows), Decimal(0))
                    tot_planned = sum((x[2] for x in fr_prog_rows), Decimal(0))
                    if Decimal("0") < prog_sum <= Decimal("1.05") and tot_planned > 0:
                        matches_alloc = sum(
                            1
                            for _cr, pr_r, pl_d, _ut in fr_prog_rows
                            if abs((pl_d / tot_planned) - pr_r) <= Decimal("0.05")
                        )
                        disagrees_util = all(
                            ut_d is None or abs((ut_d / pl_d) - pr_r) > Decimal("0.15")
                            for _cr, pr_r, pl_d, ut_d in fr_prog_rows
                        )
                        if matches_alloc >= 2 or disagrees_util:
                            for cr, _pr_r, _pl_d, _ut in fr_prog_rows:
                                cr.pop("project_progress", None)

            data["capacity_data"] = consolidated_cap_data

    elif g == "oversea":
        for sec_key, name_fields in (
            ("business_segments", ("segment_name", "name")),
            ("products_services", ("name",)),
            ("geographic_markets", ("region", "name")),
        ):
            if isinstance(data.get(sec_key), list):
                cleaned_items = []
                for raw in data[sec_key]:
                    if not isinstance(raw, Mapping):
                        continue
                    r = dict(raw)
                    primary_nm = normalize_product_entity(r.get(name_fields[0]) or r.get("name"))
                    if not primary_nm or is_summary_entity(primary_nm, section=sec_key):
                        continue
                    for nf in name_fields:
                        if nf in r or nf == name_fields[0]:
                            r[nf] = primary_nm
                    if isinstance(r.get("revenue"), Mapping) and isinstance(r["revenue"].get("periods"), list):
                        r["revenue"] = {**r["revenue"], "periods": _normalize_oversea_period_list(r["revenue"]["periods"])}
                    if isinstance(r.get("long_lived_assets"), Mapping) and isinstance(r["long_lived_assets"].get("periods"), list):
                        r["long_lived_assets"] = {
                            **r["long_lived_assets"],
                            "periods": _normalize_oversea_period_list(r["long_lived_assets"]["periods"]),
                        }
                    if isinstance(r.get("financial_metrics"), Mapping):
                        fm = {}
                        for mk, mv in r["financial_metrics"].items():
                            if isinstance(mv, Mapping) and isinstance(mv.get("periods"), list):
                                fm[mk] = {**mv, "periods": _normalize_oversea_period_list(mv["periods"])}
                            else:
                                fm[mk] = mv
                        r["financial_metrics"] = fm
                    cleaned_items.append(r)
                data[sec_key] = cleaned_items

        if isinstance(data.get("financial_performance"), Mapping):
            fp_new = {}
            for mk, mv in data["financial_performance"].items():
                if isinstance(mv, Mapping) and isinstance(mv.get("periods"), list):
                    fp_new[mk] = {**mv, "periods": _normalize_oversea_period_list(mv["periods"])}
                else:
                    fp_new[mk] = mv
            data["financial_performance"] = fp_new

        if isinstance(data.get("operations_data"), list):
            ops_new = []
            for grp in data["operations_data"]:
                if not isinstance(grp, Mapping):
                    continue
                g_copy = dict(grp)
                if isinstance(g_copy.get("items"), list):
                    items_new = []
                    for it in g_copy["items"]:
                        if not isinstance(it, Mapping):
                            continue
                        it_copy = dict(it)
                        if it_copy.get("name"):
                            it_copy["name"] = normalize_contract_entity(it_copy["name"], section="operations_data")
                        if isinstance(it_copy.get("periods"), list):
                            it_copy["periods"] = _normalize_oversea_period_list(it_copy["periods"])
                        items_new.append(it_copy)
                    g_copy["items"] = items_new
                ops_new.append(g_copy)
            data["operations_data"] = ops_new

    data["contract_version"] = CONTRACT_VERSION
    return data

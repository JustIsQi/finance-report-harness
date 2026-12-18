"""In-loop grounding and mathematical reconciler for Agent-submitted financial facts."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation
import re
from typing import Any, Mapping, Optional, Sequence

from finance_report_harness.doc_tools.evidence_registry import EvidenceRef, EvidenceRegistry

IXBRL_L1_ALLOWLIST_VERSION = "2026.12"
STANDARD_IXBRL_L1_CONCEPTS: frozenset[str] = frozenset({
    "us-gaap:Revenues",
    "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
    "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
    "us-gaap:SalesRevenueNet",
    "us-gaap:SalesRevenueGoodsNet",
    "us-gaap:SalesRevenueServicesNet",
    "us-gaap:CostOfRevenue",
    "us-gaap:CostOfGoodsAndServicesSold",
    "us-gaap:CostOfGoodsSold",
    "us-gaap:GrossProfit",
    "us-gaap:OperatingIncomeLoss",
    "us-gaap:NetIncomeLoss",
    "us-gaap:Assets",
    "us-gaap:PropertyPlantAndEquipmentNet",
    "us-gaap:ConstructionInProgressGross",
    "us-gaap:CapitalExpendituresIncurredButNotYetPaid",
    "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
    "ifrs-full:Revenue",
    "ifrs-full:RevenueFromContractsWithCustomers",
    "ifrs-full:CostOfSales",
    "ifrs-full:GrossProfit",
    "ifrs-full:ProfitLossFromOperatingActivities",
    "ifrs-full:ProfitLoss",
    "ifrs-full:Assets",
    "ifrs-full:PropertyPlantAndEquipment",
})
STANDARD_IXBRL_AXES: frozenset[str] = frozenset({
    "StatementBusinessSegmentsAxis",
    "StatementGeographicalAxis",
    "ProductOrServiceAxis",
    "EntityGeographicAxis",
    "SegmentsAxis",
    "MajorCustomersAxis",
    "ConcentrationRiskByBenchmarkAxis",
    "ConcentrationRiskByTypeAxis",
    "GeographicalAreasAxis",
    "ProductsAndServicesAxis",
})
_YEAR_RE = re.compile(r"(?<!\d)(20\d{2}|19\d{2})(?!\d)")
_ISO_CURR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("USD", re.compile(r"\b(?:USD|US\$)\b|US\$", re.I)),
    ("EUR", re.compile(r"\bEUR\b|€", re.I)),
    ("GBP", re.compile(r"\bGBP\b|£", re.I)),
    ("HKD", re.compile(r"\b(?:HKD|HK\$)\b|HK\$|港元|港币|港幣", re.I)),
    ("CNY", re.compile(r"\b(?:CNY|RMB)\b|人民币|人民幣", re.I)),
    ("ZAR", re.compile(r"\bZAR\b", re.I)),
    ("CAD", re.compile(r"\bCAD\b", re.I)),
    ("JPY", re.compile(r"\bJPY\b|日元", re.I)),
)

_SUMMARY_LABEL_RE = re.compile(
    r"^(?:"
    r"合\s*计|小\s*计|总\s*计|總\s*計|小\s*計|合\s*計|"
    r"总\s*(?:销量|銷量|产量|產量|产能|產能|收入|营收|營收|成本|金额|金額|规模|規模)|"
    r"總\s*(?:銷量|產量|產能|收入|營收|成本|金額|規模)|"
    r"(?:销量|銷量|产量|產量|产能|產能)\s*(?:合计|合計|总计|總計|小计|小計)|"
    r"sub-?totals?|grand\s+totals?|"
    r"totals?(?:\s+(?:revenue|sales|cost|profit|investment|capacity|amount|projects?|customers?|suppliers?|all))?"
    r")[\s:：()（）\[\]【】]*$",
    re.I,
)

_NAME_FIELDS = (
    "name",
    "project_name",
    "entity_name",
    "subject",
    "customer",
    "supplier",
    "product_name",
    "segment",
    "label",
)
_PLANNED_FIELDS = ("planned_investment", "planned", "committed_investment", "total_investment")
_ACCUMULATED_FIELDS = ("accumulated_investment", "accumulated", "actual_investment", "invested_amount")
_PROGRESS_FIELDS = ("progress", "investment_progress", "completion_rate", "progress_pct")
_PCT_FIELDS = ("percentage", "share_pct", "revenue_pct", "ratio_pct", "purchase_pct", "sales_pct")
_SUMMABLE_FIELDS = (
    *_PLANNED_FIELDS,
    *_ACCUMULATED_FIELDS,
    "amount",
    "value",
    "revenue",
    "cost",
    "gross_profit",
    "capacity",
    "production_volume",
    "sales_volume",
    "percentage",
)
_NUMERIC_ANCHOR_FIELDS = (
    "value",
    *_PLANNED_FIELDS,
    *_ACCUMULATED_FIELDS,
    *_PROGRESS_FIELDS,
    *_PCT_FIELDS,
    "revenue",
    "cost",
    "gross_profit",
    "amount",
    "capacity",
    "production_volume",
    "sales_volume",
)
AUXILIARY_FIELD_REF_KEYS = frozenset(
    {
        "entity",
        "entity_name",
        "name",
        "customer",
        "supplier",
        "company_name",
        "related_party_name",
        "header_ref_id",
        "unit_ref_id",
        "alias_ref_id",
        "glossary_ref_id",
        "definition_ref_id",
    }
)

_VERTICAL_TOLERANCE = 0.005  # 0.5%
_L1_RESIDUAL_LIMIT = 0.0005  # 0.05%
_PROGRESS_TOLERANCE_PP = 2.0  # 2.0 percentage points
_PCT_SUM_MAX = 100.5
_GROSS_PROFIT_TOLERANCE = 0.005  # 0.5%


def _to_float(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, Decimal):
        return float(raw)
    s = str(raw).strip()
    if not s:
        return None
    s = re.sub(r"(?:US|HK|CN|RMB|USD|HKD|EUR|GBP)?[$¥￥€£]", "", s, flags=re.I).strip()
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1].strip()
    if s.endswith("%") or s.endswith("％"):
        s = s[:-1].strip()
    s = s.replace(",", "").replace(" ", "")
    try:
        val = float(Decimal(s))
    except (InvalidOperation, ValueError):
        return None
    if neg and val > 0:
        val = -val
    return val


def _first_field(fact: dict[str, Any], keys: tuple[str, ...]) -> tuple[Optional[str], Any]:
    for key in keys:
        if key in fact and fact[key] is not None and str(fact[key]).strip() != "":
            return key, fact[key]
    return None, None


def _is_summary_row_label(fact: dict[str, Any]) -> Optional[str]:
    for key in _NAME_FIELDS:
        val = fact.get(key)
        if isinstance(val, str) and val.strip():
            if _SUMMARY_LABEL_RE.fullmatch(val.strip()):
                return val.strip()
    return None


def _group_key(fact: dict[str, Any]) -> tuple[str, str]:
    tid = str(fact.get("table_id") or "_default")
    per = str(fact.get("period") or fact.get("time_period") or "")
    return tid, per


def _extract_iso_currency(text: Any) -> Optional[str]:
    if not text:
        return None
    s = str(text)
    found = [code for code, pat in _ISO_CURR_PATTERNS if pat.search(s)]
    return found[0] if len(found) == 1 else None


def _extract_years(text: Any) -> set[str]:
    if not text:
        return set()
    return set(_YEAR_RE.findall(str(text)))


def _local_qname(qname: str) -> str:
    s = str(qname or "").strip()
    return s.rsplit(":", 1)[-1] if ":" in s else s


def _member_tokens(member_qname: str) -> set[str]:
    local = _local_qname(member_qname)
    cleaned = re.sub(r"(?:Member|Segment|Domain|Axis)$", "", local)
    parts = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\b)|\d+", cleaned)
    return {p.lower() for p in parts if len(p) >= 2}


def _extract_paired_text_ref_id(fact: dict[str, Any], registry: EvidenceRegistry) -> Optional[str]:
    explicit = fact.get("text_ref_id")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    for key in ("evidence_refs", "ref_ids", "evidence_ref_ids"):
        val = fact.get(key)
        if not isinstance(val, (list, tuple)):
            continue
        for item in val:
            rid = item.get("ref_id") if isinstance(item, dict) else item
            if isinstance(rid, str) and rid.strip():
                cand = registry.get(rid.strip())
                if cand is not None and cand.kind in ("pdf_line", "pdf_cell", "html_cell", "html_text"):
                    return cand.ref_id
    return None


_RAW_NUMBER_TOKEN_RE = re.compile(r"\(?\s*[-−+]?\d+(?:,\d{3})*(?:\.\d+)?\s*\)?%?")
_ISO_DATE_LIKE_RE = re.compile(r"^\d{4}[-/.]\d{1,2}(?:[-/.]\d{1,2})?$")
_POWER10_SCALES: tuple[float, ...] = tuple(10.0 ** k for k in range(-4, 13))


def _extract_numeric_candidates_from_raw(raw_str: str) -> list[float]:
    s = str(raw_str or "").strip()
    if not s or _ISO_DATE_LIKE_RE.match(s):
        return []
    direct = _to_float(s)
    if direct is not None:
        return [direct]
    vals: list[float] = []
    for tok in _RAW_NUMBER_TOKEN_RE.findall(s):
        cleaned = tok.replace("−", "-").strip()
        num = _to_float(cleaned)
        if num is not None:
            vals.append(num)
    return vals


def _numeric_value_matches_raw(value: Any, raw_value: Any) -> bool:
    """Return True when numeric ``value`` agrees with at least one number in ``raw_value`` up to 10**k."""
    if value is None or isinstance(value, bool):
        return True
    val_str = str(value).strip()
    if not val_str or _ISO_DATE_LIKE_RE.match(val_str):
        return True
    val_num = _to_float(value)
    if val_num is None:
        return True
    raw_nums = _extract_numeric_candidates_from_raw(str(raw_value or ""))
    if not raw_nums:
        return True
    abs_v = abs(val_num)
    for r in raw_nums:
        abs_r = abs(r)
        if abs_v == 0.0 and abs_r == 0.0:
            return True
        if abs_v == 0.0 or abs_r == 0.0:
            continue
        for scale in _POWER10_SCALES:
            scaled_r = abs_r * scale
            if abs(abs_v - scaled_r) <= 0.005 * max(abs_v, scaled_r):
                return True
    return False


def _split_anchor_error(err: Optional[str], default_code: str, fallback_msg: str) -> tuple[str, str]:
    err_s = str(err or "")
    if err_s.startswith("out_of_scope_source"):
        msg = err_s.split(":", 1)[1] if ":" in err_s else err_s
        return "out_of_scope_source", msg or fallback_msg
    return default_code, fallback_msg


def _verify_numeric_against_ref(
    fact: dict[str, Any],
    ref_id_str: str,
    ref: EvidenceRef,
    registry: EvidenceRegistry,
    *,
    graph: str = "",
    form: str = "",
    industry: str = "",
) -> tuple[bool, Optional[str], Optional[str]]:
    section = str(fact.get("section") or "")
    metric = str(fact.get("metric") or "")
    text_grounded_field_keys: set[str] = set()

    # Per-field refs if caller supplied them
    field_refs = fact.get("field_refs")
    if isinstance(field_refs, dict) and field_refs:
        for fname, fref_id in field_refs.items():
            fname_s = str(fname)
            is_aux = fname_s in AUXILIARY_FIELD_REF_KEYS
            has_val = fname in fact and fact[fname] is not None and str(fact[fname]).strip() != ""
            fref_id_s = str(fref_id) if fref_id is not None else ""
            if not fref_id_s.strip() and not has_val:
                continue
            ok, err = registry.verify_anchor(
                fref_id_s,
                raw_value=str(fact[fname]) if has_val else None,
                graph=graph or None,
                section=section,
                metric=metric,
                form=form,
                industry=industry,
                is_auxiliary_ref=is_aux,
            )
            if not ok:
                code, msg = _split_anchor_error(
                    err,
                    "ungrounded_value",
                    f"Field {fname!r}={fact.get(fname)!r} failed anchor check on {fref_id!r}: {err}.",
                )
                return False, code, msg
            if has_val and not is_aux:
                fref_obj = registry.get(fref_id_s)
                if fref_obj is not None and fref_obj.kind != "pdf_crop":
                    text_grounded_field_keys.add(fname_s)

    # Explicit raw_value takes precedence
    if fact.get("raw_value") is not None and str(fact["raw_value"]).strip() != "":
        if "raw_value" not in text_grounded_field_keys:
            ok, err = registry.verify_anchor(
                ref_id_str,
                raw_value=str(fact["raw_value"]),
                graph=graph or None,
                section=section,
                metric=metric,
                form=form,
                industry=industry,
            )
            if not ok:
                code, msg = _split_anchor_error(
                    err,
                    "ungrounded_value",
                    f"raw_value {fact['raw_value']!r} not grounded in {ref_id_str!r}: {err}.",
                )
                return False, code, msg
        if (
            "value" in fact
            and fact["value"] is not None
            and str(fact["value"]).strip() != ""
            and "value" not in text_grounded_field_keys
            and not _numeric_value_matches_raw(fact.get("value"), fact.get("raw_value"))
        ):
            return (
                False,
                "ungrounded_derived_value",
                (
                    f"Numeric value {fact.get('value')!r} does not match printed raw_value "
                    f"{fact['raw_value']!r} at any unit/percent scale. Never submit computed or "
                    "derived figures that are not physically printed in the referenced cell."
                ),
            )
        return True, None, None

    present_nums: list[tuple[str, str]] = []
    for key in _NUMERIC_ANCHOR_FIELDS:
        if key in fact and fact[key] is not None and str(fact[key]).strip() != "":
            if _to_float(fact[key]) is not None:
                present_nums.append((key, str(fact[key])))

    uncovered_nums = [(k, v) for k, v in present_nums if k not in text_grounded_field_keys]
    if present_nums and not uncovered_nums:
        return True, None, None

    if not present_nums:
        ok, err = registry.verify_anchor(
            ref_id_str,
            graph=graph or None,
            section=section,
            metric=metric,
            form=form,
            industry=industry,
        )
        if not ok:
            code, msg = _split_anchor_error(
                err,
                err or "ungrounded_value",
                f"Anchor check failed for {ref_id_str!r}: {err}.",
            )
            return False, code, msg
        return True, None, None

    if ref.kind in ("pdf_line", "html_text"):
        for fname, fval in uncovered_nums:
            ok, err = registry.verify_anchor(
                ref_id_str,
                raw_value=fval,
                graph=graph or None,
                section=section,
                metric=metric,
                form=form,
                industry=industry,
            )
            if not ok:
                code, msg = _split_anchor_error(
                    err,
                    "ungrounded_value",
                    f"Field {fname!r}={fval!r} not found in line anchor {ref_id_str!r}: {err}.",
                )
                return False, code, msg
        return True, None, None

    if len(uncovered_nums) == 1:
        fname, fval = uncovered_nums[0]
        ok, err = registry.verify_anchor(
            ref_id_str,
            raw_value=fval,
            graph=graph or None,
            section=section,
            metric=metric,
            form=form,
            industry=industry,
        )
        if not ok:
            code, msg = _split_anchor_error(
                err,
                "ungrounded_value",
                f"Field {fname!r}={fval!r} not grounded in cell anchor {ref_id_str!r}: {err}.",
            )
            return False, code, msg
        return True, None, None

    uncovered_by_key = dict(uncovered_nums)
    if "value" in uncovered_by_key:
        ok, err = registry.verify_anchor(
            ref_id_str,
            raw_value=uncovered_by_key["value"],
            graph=graph or None,
            section=section,
            metric=metric,
            form=form,
            industry=industry,
        )
        if not ok:
            code, msg = _split_anchor_error(
                err,
                "ungrounded_value",
                f"Field 'value'={uncovered_by_key['value']!r} not grounded in cell anchor {ref_id_str!r}: {err}.",
            )
            return False, code, msg
        return True, None, None

    for fname, fval in uncovered_nums:
        ok, err = registry.verify_anchor(
            ref_id_str,
            raw_value=fval,
            graph=graph or None,
            section=section,
            metric=metric,
            form=form,
            industry=industry,
        )
        if not ok:
            code, msg = _split_anchor_error(
                err,
                "ungrounded_value",
                f"Field {fname!r}={fval!r} not grounded in cell anchor {ref_id_str!r}: {err}.",
            )
            return False, code, msg
    return True, None, None


def _verify_ixbrl_meta_consistency(
    fact: dict[str, Any],
    ref: EvidenceRef,
) -> tuple[bool, Optional[str], Optional[str]]:
    meta = ref.ixbrl_meta
    if not isinstance(meta, dict):
        return True, None, None
    fact_curr = _extract_iso_currency(fact.get("currency")) or _extract_iso_currency(fact.get("unit"))
    meta_curr = _extract_iso_currency(meta.get("unit"))
    if fact_curr and meta_curr and fact_curr != meta_curr:
        return (
            False,
            "ixbrl_anchor_mismatch",
            f"Fact currency {fact_curr!r} contradicts iXBRL unit {meta_curr!r} on {ref.ref_id!r}.",
        )
    fact_period = fact.get("period") or fact.get("time_period")
    meta_period = meta.get("period")
    if fact_period and isinstance(meta_period, dict):
        fact_years = _extract_years(fact_period)
        meta_years = (
            _extract_years(meta_period.get("start_date"))
            | _extract_years(meta_period.get("end_date"))
            | _extract_years(meta_period.get("instant"))
        )
        if fact_years and meta_years and not (fact_years & meta_years):
            return (
                False,
                "ixbrl_anchor_mismatch",
                f"Fact period {fact_period!r} contradicts iXBRL period {meta_period!r} on {ref.ref_id!r}.",
            )
    return True, None, None


def _is_ixbrl_l1_eligible(fact: dict[str, Any], ref: EvidenceRef) -> bool:
    if ref.kind != "ixbrl_fact" or not isinstance(ref.ixbrl_meta, dict):
        return False
    concept = str(ref.ixbrl_meta.get("concept") or "").strip()
    if concept not in STANDARD_IXBRL_L1_CONCEPTS:
        return False
    dims = ref.ixbrl_meta.get("dimensions") or {}
    if isinstance(dims, dict) and dims:
        for axis, member in dims.items():
            if _local_qname(str(axis)) not in STANDARD_IXBRL_AXES:
                return False
            # Deterministic row-label / explicitMember alignment when fact carries a label
            label_parts = [
                str(fact.get(k) or "")
                for k in ("segment", "entity_name", "name", "subject", "label", "dimension")
                if fact.get(k)
            ]
            if label_parts:
                mem_toks = _member_tokens(str(member))
                label_blob = " ".join(label_parts).lower()
                if mem_toks and not any(tok in label_blob for tok in mem_toks):
                    return False
    return True


def _check_header_unit_derivation(
    fact: dict[str, Any],
    ref: EvidenceRef,
    registry: EvidenceRegistry,
) -> tuple[bool, Optional[str], Optional[str], bool]:
    """Validate optional header/unit anchor consistency and return `(ok, code, msg, derivation_missing)`."""
    header_ref_id = fact.get("header_ref_id")
    unit_ref_id = fact.get("unit_ref_id")
    header_ref: Optional[EvidenceRef] = None
    unit_ref: Optional[EvidenceRef] = None

    if header_ref_id:
        header_ref = registry.get(str(header_ref_id).strip())
        if header_ref is None:
            return False, "unregistered_header_ref_id", f"header_ref_id {header_ref_id!r} is not registered.", True
    if unit_ref_id:
        unit_ref = registry.get(str(unit_ref_id).strip())
        if unit_ref is None:
            return False, "unregistered_unit_ref_id", f"unit_ref_id {unit_ref_id!r} is not registered.", True

    fact_period = fact.get("period") or fact.get("time_period")
    fact_years = _extract_years(fact_period)
    if header_ref is not None and fact_years:
        hdr_years = _extract_years(header_ref.text)
        if hdr_years and not (fact_years & hdr_years):
            return (
                False,
                "header_period_mismatch",
                f"Fact period {fact_period!r} contradicts header anchor {header_ref.ref_id!r} ({header_ref.text!r}).",
                True,
            )

    fact_curr = _extract_iso_currency(fact.get("currency")) or _extract_iso_currency(fact.get("unit"))
    unit_text_pool = " ".join(r.text for r in (unit_ref, header_ref) if r is not None)
    if fact_curr and unit_text_pool:
        hdr_curr = _extract_iso_currency(unit_text_pool)
        if hdr_curr and hdr_curr != fact_curr:
            return (
                False,
                "header_unit_mismatch",
                f"Fact currency {fact_curr!r} contradicts unit/header anchor ({hdr_curr!r}).",
                True,
            )

    derivation_missing = False
    if ref.kind != "ixbrl_fact":
        if fact_period:
            period_str = str(fact_period).strip()
            support_texts = [ref.text]
            if header_ref is not None:
                support_texts.append(header_ref.text)
            support_blob = " ".join(support_texts)
            has_period_support = bool(
                (period_str and period_str.lower() in support_blob.lower())
                or (fact_years and (fact_years & _extract_years(support_blob)))
            )
            if not has_period_support:
                derivation_missing = True
        fact_unit_raw = str(fact.get("unit") or fact.get("currency") or "").strip()
        if fact_unit_raw:
            support_texts = [ref.text]
            if unit_ref is not None:
                support_texts.append(unit_ref.text)
            if header_ref is not None:
                support_texts.append(header_ref.text)
            support_blob = " ".join(support_texts)
            has_unit_support = bool(
                fact_unit_raw.lower() in support_blob.lower()
                or (fact_curr and _extract_iso_currency(support_blob) == fact_curr)
            )
            if not has_unit_support:
                derivation_missing = True

    return True, None, None, derivation_missing


def _x_overlap_ratio(b1: tuple[float, float, float, float], b2: tuple[float, float, float, float]) -> float:
    w1 = max(1e-6, float(b1[2]) - float(b1[0]))
    w2 = max(1e-6, float(b2[2]) - float(b2[0]))
    ov = max(0.0, min(float(b1[2]), float(b2[2])) - max(float(b1[0]), float(b2[0])))
    return ov / min(w1, w2)


def _y_overlap_ratio(b1: tuple[float, float, float, float], b2: tuple[float, float, float, float]) -> float:
    h1 = max(1e-6, float(b1[3]) - float(b1[1]))
    h2 = max(1e-6, float(b2[3]) - float(b2[1]))
    ov = max(0.0, min(float(b1[3]), float(b2[3])) - max(float(b1[1]), float(b2[1])))
    return ov / min(h1, h2)


def _group_anchors_same_column(
    item_entries: list[tuple[dict[str, Any], dict[str, Any]]],
    registry: EvidenceRegistry,
) -> bool:
    """Verify all rows in a math-L1 group use non-crop text anchors aligned on the same column."""
    refs: list[EvidenceRef] = []
    for fact, flags in item_entries:
        if flags.get("vision_only") or flags.get("vision_override") or flags.get("derivation_missing"):
            return False
        ref_id = str(fact.get("ref_id") or fact.get("evidence_ref_id") or "").strip()
        ref = registry.get(ref_id)
        if ref is None or ref.kind not in ("pdf_cell", "pdf_line", "html_cell", "ixbrl_fact"):
            return False
        refs.append(ref)

    cell_cols = {r.col for r in refs if r.kind in ("pdf_cell", "html_cell") and r.col is not None}
    if len(cell_cols) > 1:
        bboxes = [r.bbox for r in refs if r.bbox is not None]
        if len(bboxes) < 2:
            return False
        anchor_box = bboxes[0]
        if any(_x_overlap_ratio(anchor_box, other) < 0.5 for other in bboxes[1:]):
            return False

    bboxes = [r.bbox for r in refs if r.bbox is not None]
    if len(bboxes) >= 2:
        anchor_box = bboxes[0]
        if any(_x_overlap_ratio(anchor_box, other) < 0.5 for other in bboxes[1:]):
            return False
    return True


def _verify_fact_anchor(
    fact: dict[str, Any],
    registry: EvidenceRegistry,
    *,
    graph: str = "",
    form: str = "",
    industry: str = "",
) -> tuple[bool, Optional[str], Optional[str], dict[str, Any]]:
    """Verify ref_id existence, crop grounding rules, and numeric/text grounding."""
    from finance_report_harness.doc_tools.source_role import evaluate_ref_source_scope

    flags: dict[str, Any] = {
        "vision_only": False,
        "vision_override": False,
        "raw_text_before_vision_override": None,
        "derivation_missing": False,
        "fp_advisory_warning": None,
    }
    section = str(fact.get("section") or "")
    metric = str(fact.get("metric") or "")
    ref_id = fact.get("ref_id") or fact.get("evidence_ref_id")
    if not ref_id or not str(ref_id).strip():
        return False, "missing_ref_id", "Fact is missing required `ref_id` grounded in EvidenceRegistry.", flags
    ref_id_str = str(ref_id).strip()
    ref = registry.get(ref_id_str)
    if ref is None:
        return False, "unregistered_ref_id", f"ref_id {ref_id_str!r} is not registered in this session.", flags

    if ref.kind == "pdf_crop":
        ok, err = registry.verify_anchor(
            ref_id_str,
            graph=graph or None,
            section=section,
            metric=metric,
            form=form,
            industry=industry,
        )
        if not ok:
            code, msg = _split_anchor_error(
                err,
                err or "invalid_crop_anchor",
                f"Crop anchor {ref_id_str!r} failed verification: {err}.",
            )
            return False, code, msg, flags
        page_needs_vision = getattr(registry, "page_needs_vision", lambda _p: None)(ref.page)
        page_has_text = getattr(registry, "page_has_text_refs", lambda _p: False)(ref.page)
        is_text_page = (page_needs_vision is False) or bool(page_has_text)
        paired_text_id = _extract_paired_text_ref_id(fact, registry)
        if is_text_page:
            if not paired_text_id:
                return (
                    False,
                    "crop_cannot_solely_anchor_text_page",
                    (
                        f"Crop anchor {ref_id_str!r} on text-layer page {ref.page} cannot anchor numeric values alone. "
                        "Provide a paired `text_ref_id` (or `vision_override=True` with `text_ref_id` when overriding garbled text)."
                    ),
                    flags,
                )
            text_ref = registry.get(paired_text_id)
            if text_ref is None or text_ref.kind not in ("pdf_line", "pdf_cell", "html_cell", "html_text"):
                return (
                    False,
                    "invalid_text_ref_id",
                    f"Paired text_ref_id {paired_text_id!r} is missing or not a text anchor.",
                    flags,
                )
            if graph:
                scope_eval = evaluate_ref_source_scope(
                    text_ref,
                    graph=graph,
                    section=section,
                    metric=metric,
                    form=form,
                    industry=industry,
                )
                if scope_eval.fp_advisory_warning:
                    flags["fp_advisory_warning"] = scope_eval.fp_advisory_warning
                if not scope_eval.allowed:
                    return False, "out_of_scope_source", scope_eval.reason, flags
            if fact.get("vision_override") is True:
                if (
                    "value" in fact
                    and fact.get("raw_value") is not None
                    and str(fact["raw_value"]).strip() != ""
                    and not _numeric_value_matches_raw(fact.get("value"), fact.get("raw_value"))
                ):
                    return (
                        False,
                        "ungrounded_derived_value",
                        (
                            f"Numeric value {fact.get('value')!r} does not match visually read raw_value "
                            f"{fact['raw_value']!r} at any unit/percent scale. Never submit computed or "
                            "derived figures that do not match the cell's raw_value."
                        ),
                        flags,
                    )
                flags["vision_override"] = True
                flags["raw_text_before_vision_override"] = text_ref.text
                return True, None, None, flags
            ok_num, err_code, err_msg = _verify_numeric_against_ref(
                fact,
                paired_text_id,
                text_ref,
                registry,
                graph=graph,
                form=form,
                industry=industry,
            )
            if not ok_num:
                return False, err_code, err_msg, flags
            return True, None, None, flags
        if graph:
            scope_eval = evaluate_ref_source_scope(
                ref,
                graph=graph,
                section=section,
                metric=metric,
                form=form,
                industry=industry,
            )
            if scope_eval.fp_advisory_warning:
                flags["fp_advisory_warning"] = scope_eval.fp_advisory_warning
            if not scope_eval.allowed:
                return False, "out_of_scope_source", scope_eval.reason, flags
        flags["vision_only"] = True
        return True, None, None, flags

    if graph:
        scope_eval = evaluate_ref_source_scope(
            ref,
            graph=graph,
            section=section,
            metric=metric,
            form=form,
            industry=industry,
        )
        if scope_eval.fp_advisory_warning:
            flags["fp_advisory_warning"] = scope_eval.fp_advisory_warning
        if not scope_eval.allowed:
            return False, "out_of_scope_source", scope_eval.reason, flags

    ok_num, err_code, err_msg = _verify_numeric_against_ref(
        fact,
        ref_id_str,
        ref,
        registry,
        graph=graph,
        form=form,
        industry=industry,
    )
    if not ok_num:
        return False, err_code, err_msg, flags

    if ref.kind == "ixbrl_fact":
        ok_ix, ix_code, ix_msg = _verify_ixbrl_meta_consistency(fact, ref)
        if not ok_ix:
            return False, ix_code, ix_msg, flags

    ok_hdr, hdr_code, hdr_msg, deriv_missing = _check_header_unit_derivation(fact, ref, registry)
    if not ok_hdr:
        return False, hdr_code, hdr_msg, flags
    flags["derivation_missing"] = deriv_missing
    return True, None, None, flags


def _normalize_table_totals(
    table_totals: Optional[Any],
    total_rows: list[dict[str, Any]],
) -> dict[tuple[str, str], dict[str, float]]:
    """Merge caller-supplied `table_totals` and `is_total=True` rows into {(table_id, period): {field: total}}."""
    merged: dict[tuple[str, str], dict[str, float]] = defaultdict(dict)

    for row in total_rows:
        gkey = _group_key(row)
        for field in _SUMMABLE_FIELDS:
            val = _to_float(row.get(field))
            if val is not None:
                merged[gkey][field] = val

    if not table_totals:
        return merged

    if isinstance(table_totals, list):
        for entry in table_totals:
            if not isinstance(entry, dict):
                continue
            gkey = _group_key(entry)
            for field in _SUMMABLE_FIELDS:
                val = _to_float(entry.get(field))
                if val is not None:
                    merged[gkey][field] = val
        return merged

    if isinstance(table_totals, dict):
        # Detect flat metric dict like {"planned_investment": 1000, "accumulated_investment": 500}
        if all(not isinstance(v, dict) for v in table_totals.values()):
            for field, raw_val in table_totals.items():
                val = _to_float(raw_val)
                if val is not None:
                    merged[("_default", "")][str(field)] = val
            return merged

        for key, sub in table_totals.items():
            if not isinstance(sub, dict):
                continue
            if isinstance(key, tuple) and len(key) == 2:
                gkey = (str(key[0] or "_default"), str(key[1] or ""))
            else:
                gkey = (str(key or "_default"), str(sub.get("period") or sub.get("time_period") or ""))
            for field, raw_val in sub.items():
                if field in ("table_id", "period", "time_period", "ref_id"):
                    continue
                val = _to_float(raw_val)
                if val is not None:
                    merged[gkey][str(field)] = val

    return merged


_ENTITY_CMP_STRIP_RE = re.compile(r"[\s,，。.;；:：、'\"“”‘’()（）\[\]【】\-－–—−·•/]+")
_GENERIC_ENTITY_CMP = frozenset({
    "total", "consolidated", "operations", "group", "company", "issuer", "overall",
})


def _normalize_entity_cmp(text: Any) -> str:
    if text is None:
        return ""
    s = str(text).strip().casefold()
    return _ENTITY_CMP_STRIP_RE.sub("", s)


_GLUED_CN_ROW_ENTITY_PREFIX_RE = re.compile(
    r"^\s*([\u4e00-\u9fff][\u4e00-\u9fffA-Za-z0-9()（）－\-·\s]{3,65}?(?:公司|基金|产品|账户|合伙|银行|集团|中心|有限|证券|保险|信托)(?:\s*[－\-]\s*[A-Za-z0-9\u4e00-\u9fff]{1,16})*)\s+[+\-]?\d[\d,]*(?:\.\d+)?(?:\s+(?:[+\-]?\d|人民币|境外|境内|普通股|外资股))"
)


def _check_cross_row_entity_mismatch(
    fact: dict[str, Any],
    registry: EvidenceRegistry,
    batch_named_entities: list[tuple[str, str]],
) -> tuple[bool, Optional[str]]:
    """Reject cell anchors whose own text or row-0 label explicitly names a different entity."""
    ent_raw = ""
    for key in ("entity", *_NAME_FIELDS):
        val = fact.get(key)
        if isinstance(val, str) and val.strip():
            ent_raw = val.strip()
            break
    ent_norm = _normalize_entity_cmp(ent_raw)
    if len(ent_norm) < 4 or ent_norm in _GENERIC_ENTITY_CMP:
        return True, None

    ref_id = str(fact.get("ref_id") or fact.get("evidence_ref_id") or "").strip()
    ref = registry.get(ref_id) if ref_id else None
    if ref is None or ref.kind not in ("pdf_cell", "pdf_line", "html_cell"):
        return True, None

    # Glued full-row Chinese pdf_cell/pdf_line leading entity check (direct OR via same-page 2D bbox containment
    # or text superset — works on both portrait and 90-degree rotated landscape PDF tables)
    if ref.kind in ("pdf_cell", "pdf_line"):
        ref_txt = str(ref.text or "")
        m_lead = _GLUED_CN_ROW_ENTITY_PREFIX_RE.match(ref_txt)
        if m_lead:
            lead_raw = m_lead.group(1).strip()
            lead_norm = _normalize_entity_cmp(lead_raw)
            if len(lead_norm) >= 6 and ent_norm not in lead_norm and lead_norm not in ent_norm:
                return (
                    False,
                    (
                        f"Anchor {ref_id!r} starts with row entity {lead_raw!r}, not {ent_raw!r}. "
                        "Re-verify the table row alignment and anchor each fact strictly to its own row's cell ref_id."
                    ),
                )
        else:
            ref_clean = ref_txt.strip()
            all_refs = getattr(registry, "_refs", None)
            if isinstance(all_refs, dict):
                for other in all_refs.values():
                    if other.ref_id == ref.ref_id or other.page != ref.page:
                        continue
                    if other.kind not in ("pdf_cell", "pdf_line"):
                        continue
                    o_txt = str(other.text or "")
                    bbox_contained = (
                        ref.bbox is not None
                        and other.bbox is not None
                        and _x_overlap_ratio(ref.bbox, other.bbox) >= 0.7
                        and _y_overlap_ratio(ref.bbox, other.bbox) >= 0.7
                    )
                    text_superset = len(ref_clean) >= 10 and ref_clean in o_txt
                    if not (bbox_contained or text_superset):
                        continue
                    m_sup = _GLUED_CN_ROW_ENTITY_PREFIX_RE.match(o_txt)
                    if not m_sup:
                        continue
                    lead_raw = m_sup.group(1).strip()
                    lead_norm = _normalize_entity_cmp(lead_raw)
                    if len(lead_norm) >= 6 and ent_norm not in lead_norm and lead_norm not in ent_norm:
                        return (
                            False,
                            (
                                f"Anchor {ref_id!r} belongs to row entity {lead_raw!r} (same-page full row {other.ref_id!r}), not {ent_raw!r}. "
                                "Re-verify the table row alignment and anchor each fact strictly to its own row's cell ref_id."
                            ),
                        )

    if ref.kind == "pdf_line" or len(batch_named_entities) < 2:
        return True, None

    row_texts: list[str] = [str(ref.text or "")]
    if ref.row is not None:
        tbl_prefix = ref.dom_id.split("#")[0] if (ref.dom_id and "#" in ref.dom_id) else ""
        all_refs = getattr(registry, "_refs", None)
        if isinstance(all_refs, dict):
            for other in all_refs.values():
                if other.kind != ref.kind or other.row != ref.row or other.col != 0:
                    continue
                if other.page != ref.page:
                    continue
                if ref.table_id and other.table_id and other.table_id != ref.table_id:
                    continue
                if tbl_prefix:
                    o_dom = str(other.dom_id or "")
                    if not o_dom.startswith(tbl_prefix + "#"):
                        continue
                if other.text:
                    row_texts.append(str(other.text))

    row_norm = _normalize_entity_cmp(" ".join(row_texts))
    if not row_norm or ent_norm in row_norm:
        return True, None

    for other_raw, other_norm in batch_named_entities:
        if other_norm == ent_norm or other_norm in ent_norm or ent_norm in other_norm:
            continue
        if other_norm in row_norm:
            return (
                False,
                (
                    f"Anchor {ref_id!r} belongs to row entity {other_raw!r}, not {ent_raw!r}. "
                    "Re-verify the table row alignment and anchor each fact strictly to its own row's cell ref_id."
                ),
            )
    return True, None


def reconcile_submitted_facts(
    facts: list[dict[str, Any]],
    registry: EvidenceRegistry,
    *,
    graph: str = "capacity",
    table_totals: Optional[Any] = None,
    prior_facts: Optional[Sequence[Mapping[str, Any]]] = None,
    form: str = "",
    industry: str = "",
) -> dict[str, Any]:
    """Validate grounding, reject summary rows, and enforce horizontal & vertical math invariants."""
    accepted_staging: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    rejected: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    would_be_fp_scope_warnings: list[dict[str, Any]] = []
    out_of_scope_rejected_count = 0
    total_rows: list[dict[str, Any]] = []
    is_derived_render = bool(getattr(registry, "derived_render", False))

    # Collect distinct named entities in this batch + prior committed facts for cross-row cell anchor verification
    batch_named_entities: list[tuple[str, str]] = []
    seen_ent_norms: set[str] = set()
    for raw_f in (*(prior_facts or ()), *facts):
        if not isinstance(raw_f, Mapping) or raw_f.get("is_total") is True:
            continue
        for key in ("entity", *_NAME_FIELDS):
            val = raw_f.get(key)
            if isinstance(val, str) and val.strip():
                norm_e = _normalize_entity_cmp(val.strip())
                if len(norm_e) >= 4 and norm_e not in _GENERIC_ENTITY_CMP and norm_e not in seen_ent_norms:
                    seen_ent_norms.add(norm_e)
                    batch_named_entities.append((val.strip(), norm_e))
                break

    # Per-group reconciliation tracking for L1_RECONCILED promotion
    group_horiz_residuals: dict[tuple[str, str], list[float]] = defaultdict(list)
    group_vert_residuals: dict[tuple[str, str], list[float]] = defaultdict(list)
    group_pct_residuals: dict[tuple[str, str], list[float]] = defaultdict(list)
    group_vert_failed: dict[tuple[str, str], bool] = defaultdict(bool)

    for idx, raw_fact in enumerate(facts):
        if not isinstance(raw_fact, dict):
            rejected.append({
                "fact_index": idx,
                "code": "invalid_fact_type",
                "message": "Each submitted fact must be a JSON object/dict.",
                "fact": raw_fact,
            })
            continue

        # 1. Total row explicitly tagged `is_total=True` -> collect for vertical closure, never accept as entity fact
        if raw_fact.get("is_total") is True:
            if raw_fact.get("ref_id") or raw_fact.get("evidence_ref_id"):
                ok, err_code, err_msg, total_flags = _verify_fact_anchor(
                    raw_fact, registry, graph=graph, form=form, industry=industry
                )
                if total_flags.get("fp_advisory_warning"):
                    adv = {
                        "fact_index": idx,
                        "code": "fp_source_scope_advisory",
                        "message": total_flags["fp_advisory_warning"],
                    }
                    would_be_fp_scope_warnings.append(adv)
                    warnings.append(adv)
                if not ok:
                    warnings.append({
                        "fact_index": idx,
                        "code": err_code or "invalid_total_anchor",
                        "message": f"Total row anchor warning: {err_msg}",
                    })
            total_rows.append(raw_fact)
            continue

        # 2. Reject summary/total rows submitted as concrete project/entity facts
        summary_label = _is_summary_row_label(raw_fact)
        if summary_label is not None:
            rejected.append({
                "fact_index": idx,
                "code": "summary_row_rejected",
                "message": (
                    f"Summary/total row {summary_label!r} cannot be submitted as a concrete project/entity fact. "
                    "Pass total figures via `table_totals` or tag with `is_total=True` for vertical closure checking."
                ),
                "fact": raw_fact,
            })
            continue

        # 3. Anchor grounding verification
        ok, err_code, err_msg, anchor_flags = _verify_fact_anchor(
            raw_fact, registry, graph=graph, form=form, industry=industry
        )
        if anchor_flags.get("fp_advisory_warning"):
            adv = {
                "fact_index": idx,
                "code": "fp_source_scope_advisory",
                "message": anchor_flags["fp_advisory_warning"],
            }
            would_be_fp_scope_warnings.append(adv)
            warnings.append(adv)
        if not ok:
            if (err_code or "") == "out_of_scope_source":
                out_of_scope_rejected_count += 1
            rejected.append({
                "fact_index": idx,
                "code": err_code or "ungrounded_value",
                "message": err_msg or "Anchor verification failed.",
                "fact": raw_fact,
            })
            continue

        # 3b. Cross-row entity mismatch verification on table cell anchors
        ok_row, row_err = _check_cross_row_entity_mismatch(raw_fact, registry, batch_named_entities)
        if not ok_row:
            rejected.append({
                "fact_index": idx,
                "code": "cross_row_entity_mismatch",
                "hint": "render_crop",
                "message": row_err or "Cross-row entity mismatch on cell anchor.",
                "fact": raw_fact,
            })
            continue

        gkey = _group_key(raw_fact)

        # 4. Horizontal math invariants
        # 4a. Capacity fundraising / construction: accumulated / planned vs progress
        _, planned_raw = _first_field(raw_fact, _PLANNED_FIELDS)
        _, accum_raw = _first_field(raw_fact, _ACCUMULATED_FIELDS)
        _, prog_raw = _first_field(raw_fact, _PROGRESS_FIELDS)
        planned = _to_float(planned_raw)
        accumulated = _to_float(accum_raw)
        progress = _to_float(prog_raw)

        if planned is not None and accumulated is not None and planned > 0 and accumulated > 0:
            calc_pct = (accumulated / planned) * 100.0
            prog_pct = progress
            if prog_pct is not None and 0.0 < prog_pct <= 1.0 and calc_pct > 2.0:
                if abs(prog_pct * 100.0 - calc_pct) <= _PROGRESS_TOLERANCE_PP:
                    prog_pct = prog_pct * 100.0

            scale_ratio = max(planned / accumulated, accumulated / planned)
            normal_progress = prog_pct is None or (1.0 <= prog_pct <= 120.0)
            if scale_ratio > 100.0 and normal_progress:
                rejected.append({
                    "fact_index": idx,
                    "code": "unit_or_column_shift_suspected",
                    "hint": "render_crop",
                    "message": (
                        f"planned ({planned}) and accumulated ({accumulated}) differ by {scale_ratio:.1f}x (>100x) "
                        f"with progress={prog_raw!r}; unit_or_column_shift_suspected — call `render_crop` to visually "
                        "verify table column alignment and unit scale before resubmitting."
                    ),
                    "fact": raw_fact,
                })
                continue

            if prog_pct is not None:
                diff_pp = abs(calc_pct - prog_pct)
                if diff_pp > _PROGRESS_TOLERANCE_PP:
                    rejected.append({
                        "fact_index": idx,
                        "code": "progress_ratio_mismatch",
                        "hint": "render_crop",
                        "message": (
                            f"accumulated/planned = {calc_pct:.2f}% disagrees with reported progress {prog_pct:.2f}% "
                            f"(diff {diff_pp:.2f}pp > {_PROGRESS_TOLERANCE_PP:.1f}pp); call `render_crop` to verify "
                            "source figures."
                        ),
                        "fact": raw_fact,
                    })
                    continue
                group_horiz_residuals[gkey].append(diff_pp / 100.0)

        # 4b. Supply / Oversea gross profit identity: revenue - cost ≈ gross_profit
        rev = _to_float(raw_fact.get("revenue"))
        cost = _to_float(raw_fact.get("cost"))
        gp = _to_float(raw_fact.get("gross_profit"))
        if rev is not None and cost is not None and gp is not None:
            expected_gp = rev - cost
            denom = max(abs(rev), abs(gp), 1.0)
            rel_err = abs(expected_gp - gp) / denom
            if rel_err > _GROSS_PROFIT_TOLERANCE:
                rejected.append({
                    "fact_index": idx,
                    "code": "gross_profit_mismatch",
                    "hint": "render_crop",
                    "message": (
                        f"revenue ({rev}) - cost ({cost}) = {expected_gp:.4f} does not match gross_profit ({gp}) "
                        f"(residual {rel_err * 100:.2f}% > 0.5%); call `render_crop` to verify."
                    ),
                    "fact": raw_fact,
                })
                continue
            group_horiz_residuals[gkey].append(rel_err)

        accepted_staging.append((idx, raw_fact, anchor_flags))

    # 5. Composition percentage sum check: sum(percentage) <= 100.5% per (table_id, period, dimension)
    pct_groups: dict[tuple[str, str, str], list[tuple[int, dict[str, Any], float]]] = defaultdict(list)
    for idx, fact, _ in accepted_staging:
        _, pct_raw = _first_field(fact, _PCT_FIELDS)
        pct_val = _to_float(pct_raw)
        if pct_val is not None:
            tid, per = _group_key(fact)
            dim = str(fact.get("dimension") or fact.get("category") or fact.get("role") or "")
            pct_groups[(tid, per, dim)].append((idx, fact, pct_val))

    pct_rejected_indices: set[int] = set()
    for (tid, per, dim), entries in pct_groups.items():
        pct_sum = sum(v for _, _, v in entries)
        if pct_sum > _PCT_SUM_MAX:
            msg = (
                f"Sum of percentages ({pct_sum:.2f}%) exceeds {_PCT_SUM_MAX:.1f}% "
                f"for table={tid!r}, period={per!r}, dimension={dim!r}."
            )
            warnings.append({
                "code": "percentage_sum_exceeds_100",
                "table_id": tid,
                "period": per,
                "dimension": dim,
                "percentage_sum": round(pct_sum, 4),
                "message": msg,
            })
            for orig_idx, fact, _ in entries:
                pct_rejected_indices.add(orig_idx)
                rejected.append({
                    "fact_index": orig_idx,
                    "code": "percentage_sum_exceeds_100",
                    "hint": "render_crop",
                    "message": msg,
                    "fact": fact,
                })
        elif len(entries) >= 3:
            # Track closure residual relative to 100% if composition is near-complete
            if 99.0 <= pct_sum <= 100.5:
                group_pct_residuals[(tid, per)].append(abs(pct_sum - 100.0) / 100.0)

    if pct_rejected_indices:
        accepted_staging = [(i, f, fl) for i, f, fl in accepted_staging if i not in pct_rejected_indices]

    # 6. Vertical sum closure check against `table_totals` and `is_total=True` rows (tolerance 0.5%)
    totals_map = _normalize_table_totals(table_totals, total_rows)
    grouped_accepted: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    grouped_entries: dict[tuple[str, str], list[tuple[dict[str, Any], dict[str, Any]]]] = defaultdict(list)
    for _, fact, fl in accepted_staging:
        gkey = _group_key(fact)
        grouped_accepted[gkey].append(fact)
        grouped_entries[gkey].append((fact, fl))

    table_reconciliation: dict[str, list[dict[str, Any]]] = {}
    for gkey, item_rows in grouped_accepted.items():
        tid, per = gkey
        expected_totals = dict(totals_map.get(gkey, {}))
        # Fall back to table-level total (blank period) or flat `_default` total when single table
        if not expected_totals and (tid, "") in totals_map:
            expected_totals = dict(totals_map[(tid, "")])
        if not expected_totals and len(grouped_accepted) == 1 and ("_default", "") in totals_map:
            expected_totals = dict(totals_map[("_default", "")])

        if not expected_totals:
            continue

        label = f"{tid}:{per}" if per else tid
        checks_out: list[dict[str, Any]] = []
        for field, expected_total in expected_totals.items():
            vals = [_to_float(row.get(field)) for row in item_rows]
            present_vals = [v for v in vals if v is not None]
            if not present_vals:
                continue
            computed_sum = sum(present_vals)
            if abs(expected_total) > 0:
                rel_err = abs(computed_sum - expected_total) / abs(expected_total)
            else:
                rel_err = 0.0 if abs(computed_sum) == 0 else 1.0
            closed = rel_err <= _VERTICAL_TOLERANCE
            group_vert_residuals[gkey].append(rel_err)
            checks_out.append({
                "field": field,
                "item_count": len(present_vals),
                "computed_sum": round(computed_sum, 6),
                "expected_total": round(expected_total, 6),
                "residual": round(rel_err, 6),
                "residual_pct": round(rel_err * 100.0, 4),
                "closed": closed,
            })
            if not closed:
                group_vert_failed[gkey] = True
                warnings.append({
                    "code": "vertical_sum_mismatch",
                    "table_id": tid,
                    "period": per,
                    "field": field,
                    "computed_sum": round(computed_sum, 6),
                    "expected_total": round(expected_total, 6),
                    "residual_pct": round(rel_err * 100.0, 4),
                    "message": (
                        f"Vertical sum for {field!r} in ({tid}, {per}) is {computed_sum:.4f}, "
                        f"differing from total {expected_total:.4f} by {rel_err * 100:.2f}% (>0.5%)."
                    ),
                })
        if checks_out:
            table_reconciliation[label] = checks_out

    # 7. Assign evidence_level: "L1_RECONCILED" vs "L2_NEEDS_REVIEW"
    group_l1_math: dict[tuple[str, str], bool] = {}
    for gkey, item_rows in grouped_accepted.items():
        if is_derived_render or len(item_rows) < 3 or group_vert_failed.get(gkey, False):
            group_l1_math[gkey] = False
            continue
        if not _group_anchors_same_column(grouped_entries[gkey], registry):
            group_l1_math[gkey] = False
            continue
        v_res = group_vert_residuals.get(gkey, [])
        p_res = group_pct_residuals.get(gkey, [])
        h_res = group_horiz_residuals.get(gkey, [])
        # Eligible if vertical sum, percentage sum, or all rows' horizontal checks closed within <= 0.05%
        has_math_proof = bool(v_res or p_res or len(h_res) >= len(item_rows))
        all_residuals = [*v_res, *p_res, *(h_res if len(h_res) >= len(item_rows) else [])]
        group_l1_math[gkey] = bool(has_math_proof and all_residuals and max(all_residuals) <= _L1_RESIDUAL_LIMIT)

    accepted: list[dict[str, Any]] = []
    l1_count = 0
    l2_count = 0
    for _, fact, fl in accepted_staging:
        ref_id = str(fact.get("ref_id") or fact.get("evidence_ref_id") or "")
        ref = registry.get(ref_id)
        is_crop = ref is not None and ref.kind == "pdf_crop"
        is_ixbrl_l1 = (
            not is_derived_render
            and ref is not None
            and _is_ixbrl_l1_eligible(fact, ref)
        )
        gkey = _group_key(fact)
        can_l1 = (
            not is_derived_render
            and not is_crop
            and not fl.get("vision_only")
            and not fl.get("vision_override")
            and not fl.get("derivation_missing")
            and (is_ixbrl_l1 or group_l1_math.get(gkey, False))
        )
        level = "L1_RECONCILED" if can_l1 else "L2_NEEDS_REVIEW"
        if level == "L1_RECONCILED":
            l1_count += 1
        else:
            l2_count += 1
        out_fact = dict(fact)
        out_fact["evidence_level"] = level
        if fl.get("vision_only"):
            out_fact["vision_only"] = True
        if fl.get("vision_override"):
            out_fact["vision_override"] = True
            out_fact["raw_text_before_vision_override"] = fl.get("raw_text_before_vision_override")
        if fl.get("derivation_missing"):
            out_fact["derivation_missing"] = True
        accepted.append(out_fact)

    return {
        "accepted": accepted,
        "rejected": rejected,
        "warnings": warnings,
        "summary": {
            "graph": graph,
            "total_submitted": len(facts),
            "accepted_count": len(accepted),
            "rejected_count": len(rejected),
            "warning_count": len(warnings),
            "total_rows_checked": len(total_rows),
            "l1_reconciled_count": l1_count,
            "l2_needs_review_count": l2_count,
            "derived_render": is_derived_render,
            "ixbrl_allowlist_version": IXBRL_L1_ALLOWLIST_VERSION,
            "table_reconciliation": table_reconciliation,
            "out_of_scope_rejected_count": out_of_scope_rejected_count,
            "would_be_fp_scope_warnings": would_be_fp_scope_warnings,
            "source_role_summary": (
                registry.source_role_summary() if hasattr(registry, "source_role_summary") else {}
            ),
        },
    }

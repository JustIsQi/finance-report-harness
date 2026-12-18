"""Shared period and label rules."""

from __future__ import annotations

from datetime import date
import re

LABEL_SECTIONS = frozenset(
    {
        "products_services",
        "business_segments",
        "geographic_markets",
        "product_capacity",
        "product_volumes",
        "main_business_composition",
    }
)
_UNIT = re.compile(
    r"\s*[(（]\s*(?:(?:百|千|万|萬|亿|億|百万|百萬)?(?:台|臺|套|件|个|個|只|吨|噸|辆|輛|千瓦时|千瓦時|立方米|平方米|元|股|片)"
    r"|(?:thousand |million |billion )?(?:units?|tonnes?|tons?|barrels?|[kmg]?w(?:h)?|kg|t|m[23²³]|usd|hkd|cny))"
    r"(?:\s*[/／╱]\s*(?:年|日|天|day|year))?\s*[)）]\s*$",
    re.I,
)
_SUFFIX = re.compile(
    r"(?:(?:总|總|净|淨)?(?:营业收入|營業收入|销售收入|銷售收入|收入|营收|營收|收益)|(?<![A-Za-z0-9_])(?:revenues?|sales|income)"
    r"|(?:总|總|净|淨|年)?(?:设计产能|設計產能|实际产能|實際產能|有效产能|有效產能|实际产量|實際產量|"
    r"销售量|銷售量|生产量|生產量|产销量|產銷量|库存量|庫存量|交付量|出货量|出貨量|发电量|發電量|"
    r"售电量|售電量|装机容量|裝機容量|销量|銷量|产量|產量|产能|產能))$",
    re.I,
)


_RESIDUAL_STEMS = frozenset({"other", "others", "其他", "其它", "contra"})


def strip_metric_suffix(label: str) -> str:
    """N-5. Preserve legal names, internal words, residual quantifiers, non-unit qualifiers and bare metrics."""
    result = label.strip()
    while result:
        stem = _SUFFIX.sub("", _UNIT.sub("", result)).rstrip(" \t-–—:/：")
        if stem == result or not re.search(r"[^\W_]", stem) or stem.casefold() in _RESIDUAL_STEMS:
            break
        result = stem
    return result


def opening_balance_date(header_date: str, context: dict, *, column_header: str = "") -> str:
    """P-5. An empty result requires source review. Never infer from the amount."""
    printed = re.findall(
        r"(?<!\d)(\d{4})\s*[-年/.]\s*(\d{1,2})\s*[-月/.]\s*(\d{1,2})(?!\d)",
        str(header_date or "") + " " + str(column_header or ""),
    )
    if printed:
        try:
            dates = {date(int(y), int(m), int(d)).isoformat() for y, m, d in printed}
            return dates.pop() if len(dates) == 1 else ""
        except ValueError:
            return ""
    if header_date or re.search(r"\d{4}", str(column_header)):
        return ""
    if (
        context.get("fiscal_calendar_basis") != "calendar"
        or context.get("report_type") not in {"ANNUAL", "INTERIM"}
        or context.get("opening_basis_verified") is not True
        or any(context.get(k) for k in ("restated", "transition", "scope_change", "newly_established"))
    ):
        return ""
    try:
        start = date.fromisoformat(context["report_period_start"])
        end = date.fromisoformat(context["report_period_end"])
    except (TypeError, ValueError, KeyError):
        return ""
    expected = (12, 31) if context["report_type"] == "ANNUAL" else (6, 30)
    if start.year != end.year or (start.month, start.day) != (1, 1) or (end.month, end.day) != expected:
        return ""
    return f"{start.year - 1:04d}-12-31"

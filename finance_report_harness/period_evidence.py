import html

import re

from finance_report_harness.report_periods import (
    DATE_RE,
    DATE_TEXT,
    MONTH_WORD,
    RANGE_RE,
    _normalize_period_text,
    window,
)

_DURATION = (
    r"(?:years?|quarters?|quarterly\s+period|"
    r"(?:three|six|nine|twelve|thirteen|twenty[- ]six|thirty[- ]nine|fifty[- ]two|fifty[- ]three|"
    r"3|6|9|12|13|26|39|52|53)[- ]+(?:months?|weeks?))"
)

_PREFIX = rf"(?:(?:fiscal|financial)\s+)?{_DURATION}\s+ended"

_ENDED = re.compile(rf"{_PREFIX}\s+{DATE_TEXT}", re.I)

_SPLIT_YEARS = re.compile(
    rf"(?P<prefix>{_PREFIX})\s+(?P<month>{MONTH_WORD})\s+(?P<day>\d{{1,2}})"
    r"\s*,?\s+(?P<years>20\d{2}(?:\s*(?:,|and)?\s+20\d{2})*)",
    re.I,
)

_ZH_ENDED = re.compile(
    rf"截至\s*{DATE_TEXT}\s*(?:止\s*)?"
    r"(?:年度|全年|财年|財年|(?:十二|九|六|三|12|9|6|3)[个個]月|中期|半年度|季度)",
    re.I,
)

_HTML_TR_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.I | re.S)

_HTML_CELL_RE = re.compile(r"<t[dh]\b([^>]*)>(.*?)</t[dh]>", re.I | re.S)

_SPAN_ATTR_RE = re.compile(r'\b(colspan|rowspan)\s*=\s*["\']?(\d+)', re.I)

_HEADER_PREFIX_RE = re.compile(rf"(?:for\s+the\s+)?{_PREFIX}\s*[,:]?\s*$", re.I)

_HEADER_COMPOUND_PREFIX_RE = re.compile(
    r"\b(?P<first>three|six|nine|3|6|9)\s+and\s+(?P<second>three|six|nine|3|6|9)\s+months?\s+ended\s*[,:]?\s*$",
    re.I,
)

_MD_ONLY_RE = re.compile(rf"^(?P<md>{MONTH_WORD}\s*\d{{1,2}})\s*,?\s*$", re.I)

_YEAR_ONLY_RE = re.compile(r"^(?P<year>20\d{2})$")

_WALK_SKIP_KEYS = frozenset(
    {
        "period_context",
        "period_evidence",
        "source_cell",
        "other_info",
        "extraction_quality",
        "validation",
        "_validation",
    }
)


def _singularize_prefix(prefix):
    value = re.sub(r"\byears\b", "year", prefix, flags=re.I)
    return re.sub(r"\bquarters\b", "quarter", value, flags=re.I)


def _html_table_header_texts(source):
    """Pair multi-row HTML <tr> duration prefixes with aligned dates in the next row(s)."""
    if "<tr" not in source.lower():
        return []
    out = []
    tables = re.findall(r"<table\b[^>]*>.*?</table>", source, re.I | re.S) or [source]
    for table in tables:
        grid = []
        pending_rowspans = {}
        for tr_match in _HTML_TR_RE.finditer(table):
            row = []
            col = 0

            def _fill_pending():
                nonlocal col
                while col in pending_rowspans:
                    rem, val = pending_rowspans[col]
                    row.append(val)
                    if rem <= 1:
                        del pending_rowspans[col]
                    else:
                        pending_rowspans[col] = (rem - 1, val)
                    col += 1

            _fill_pending()
            for cell_match in _HTML_CELL_RE.finditer(tr_match[1]):
                _fill_pending()
                attrs, body = cell_match[1], cell_match[2]
                colspan = rowspan = 1
                for attr, num in _SPAN_ATTR_RE.findall(attrs):
                    span = max(1, min(int(num), 32))
                    if attr.lower() == "colspan":
                        colspan = span
                    else:
                        rowspan = span
                plain = html.unescape(re.sub(r"<[^>]+>", " ", body))
                clean = re.sub(r"\s+", " ", _normalize_period_text(plain)).strip()
                for _ in range(colspan):
                    row.append(clean)
                    if rowspan > 1:
                        pending_rowspans[col] = (rowspan - 1, clean)
                    col += 1
            _fill_pending()
            if row:
                grid.append(row)
        for r_idx in range(len(grid) - 1):
            upper, lower = grid[r_idx], grid[r_idx + 1]
            for c_idx in range(min(len(upper), len(lower))):
                top, bot = upper[c_idx], lower[c_idx]
                if not top or not bot or DATE_RE.search(top):
                    continue
                comp = _HEADER_COMPOUND_PREFIX_RE.search(top)
                prefix_match = None if comp else _HEADER_PREFIX_RE.search(top)
                if not comp and not prefix_match:
                    continue
                dates = DATE_RE.findall(bot)
                if not dates and r_idx + 2 < len(grid) and c_idx < len(grid[r_idx + 2]):
                    md_match = _MD_ONLY_RE.match(bot)
                    yr_match = (
                        _YEAR_ONLY_RE.match(grid[r_idx + 2][c_idx])
                        if md_match
                        else None
                    )
                    if md_match and yr_match:
                        dates = [f"{md_match['md']}, {yr_match['year']}"]
                if not dates:
                    continue
                if comp:
                    for dt in dates:
                        out.append(f"{comp['first']} months ended {dt}")
                        out.append(f"{comp['second']} months ended {dt}")
                else:
                    prefix = _singularize_prefix(
                        re.sub(
                            r"^for\s+the\s+",
                            "",
                            prefix_match[0].rstrip(",: ").strip(),
                            flags=re.I,
                        )
                    )
                    for dt in dates:
                        out.append(f"{prefix} {dt}")
    return out


def _visible(source):
    return re.sub(r"\s+", " ", _normalize_period_text(source)).strip()


def _source_windows(source):
    visible = _visible(source)
    texts = [
        match[0]
        for pattern in (_ENDED, _ZH_ENDED, RANGE_RE, DATE_RE)
        for match in pattern.finditer(visible)
    ]
    texts.extend(_html_table_header_texts(source))
    compound = re.compile(
        rf"\b(?P<first>three|six|nine|3|6|9)\s+and\s+"
        rf"(?P<second>three|six|nine|3|6|9)\s+months?\s+ended\s+(?P<end>{DATE_TEXT})",
        re.I,
    )
    for match in compound.finditer(visible):
        texts.extend(
            f"{match[key]} months ended {match['end']}" for key in ("first", "second")
        )
    # HTML/Markdown headers often print a common month/day above comparative years.
    for match in _SPLIT_YEARS.finditer(visible):
        prefix = _singularize_prefix(match["prefix"])
        texts.extend(
            f"{prefix} {match['month']} {match['day']}, {year}"
            for year in re.findall(r"20\d{2}", match["years"])
        )
    for match in re.finditer(
        rf"(?P<prefix>{_PREFIX})\s+(?P<month>{MONTH_WORD})\s+(?P<day>\d{{1,2}})\b",
        visible,
        re.I,
    ):
        tail_plain = re.sub(r"<[^>]+>", " ", visible[match.end() : match.end() + 320])
        if not re.match(r"\s*,?\s*20\d{2}\b", tail_plain):
            prefix = _singularize_prefix(match["prefix"])
            for year in re.findall(r"\b20\d{2}\b", tail_plain[:200]):
                texts.append(f"{prefix} {match['month']} {match['day']}, {year}")
    for match in re.finditer(
        r"截至\s*(?P<md>\d{1,2}月\d{1,2}日)\s*(?:止\s*)?(?P<dur>年度|全年|财年|財年|(?:十二|九|六|三|12|9|6|3)[个個]月|中期|半年度|季度)",
        visible,
        re.I,
    ):
        tail_plain = re.sub(r"<[^>]+>", " ", visible[match.end() : match.end() + 320])
        for year in re.findall(r"(?<!\d)20\d{2}(?!\d)", tail_plain[:200]):
            texts.append(f"截至{year}年{match['md']}止{match['dur']}")
    windows = []
    for text in texts:
        try:
            windows.append(window(text))
        except ValueError:
            continue
    return visible, windows


def _compatible(expected, candidate):
    if expected["period_end"] != candidate["period_end"]:
        return False
    if expected.get("period_start") and candidate.get("period_start"):
        if expected["period_start"] != candidate["period_start"]:
            return False
    # An explicit range can supply its own basis; a bare date cannot certify duration.
    if (
        expected["period_type"] != candidate["period_type"]
        and candidate["period_type"] != "RANGE"
    ):
        same_range_start = bool(
            expected.get("period_start")
            and expected["period_start"] == candidate.get("period_start")
        )
        fy_12m_range = (
            candidate["period_type"] == "FY"
            and candidate.get("period_start") is None
            and not candidate.get("period_weeks")
            and expected.get("period_months") == 12
        )
        if not (
            expected["period_type"] == "RANGE" and (same_range_start or fy_12m_range)
        ):
            return False
    for key in ("period_months", "period_weeks"):
        if expected.get(key) and expected[key] != candidate.get(key):
            if (
                key == "period_months"
                and expected[key] == 12
                and expected["period_type"] in ("FY", "RANGE")
                and candidate["period_type"] == "FY"
                and not candidate.get("period_months")
                and not candidate.get("period_weeks")
            ):
                continue
            return (
                candidate["period_type"] == "RANGE"
                and expected.get("period_start") is not None
                and expected["period_start"] == candidate.get("period_start")
            )
    return True

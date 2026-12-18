"""Optional cross-period balance anchoring and carrying-value checks."""
from __future__ import annotations

from dataclasses import dataclass, replace as dc_replace
from datetime import date
from decimal import Decimal
import math
import os
from typing import Any, Callable, Mapping, Optional, Sequence
import unicodedata

_REGIONAL_BALANCE_ROLES = {"账面余额": "gross_carrying_amount", "减值准备": "impairment_allowance",
                           "账面价值": "net_carrying_amount"}


_CIP_EN_MONTHS: dict[str, int] = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
    "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

# Strictly limited to roll-forward flow columns (never budget/progress/funding columns,
# which frequently appear on PRC annual-report CIP balance tables).
_CIP_MOVEMENT_HDR_KWS: tuple[str, ...] = (
    "本期增加", "本期减少", "转入固定资产", "转入无形资产", "其他减少", "本期转入", "本期变动",
    "increasedthisyear", "periodadditions", "transferredtofixed", "otherdecreases",
)

_CIP_SERIAL_COL_HDR_KWS: frozenset[str] = frozenset({
    "序号", "编号", "项号", "no", "no.", "#", "itemno", "itemno.",
})

_CIP_PROJECT_NAME_HDR_KWS: frozenset[str] = frozenset({
    "项目名称", "工程名称", "工程项目名称", "项目", "在建工程项目", "在建工程名称",
    "project", "projectname", "projects", "item", "name",
})

_CIP_NON_STUB_ATTR_HDR_KWS: tuple[str, ...] = (
    "预算", "投入", "比例", "进度", "资金来源", "利息", "资本化", "转入", "增加", "减少",
    "产能", "完工", "状态", "币种", "单位",
    "budget", "progress", "funding", "source", "interest", "capitali", "addition", "decrease", "transfer",
)

_CIP_EXTRA_LEAF_ROLES: dict[str, str] = {
    "账面净值": "net_carrying_amount",
    "账面净额": "net_carrying_amount",
    "净值": "net_carrying_amount",
    "净额": "net_carrying_amount",
    "账面原值": "gross_carrying_amount",
    "原值": "gross_carrying_amount",
    "减值": "impairment_allowance",
    "减:减值": "impairment_allowance",
    "减：减值": "impairment_allowance",
    "减减值": "impairment_allowance",
    "减:减值准备": "impairment_allowance",
    "减：减值准备": "impairment_allowance",
    "减减值准备": "impairment_allowance",
    "减值拨备": "impairment_allowance",
    "减值准备金": "impairment_allowance",
    "累计减值": "impairment_allowance",
    "累计减值准备": "impairment_allowance",
    "gross": "gross_carrying_amount",
    "originalvalue": "gross_carrying_amount",
    "originalcost": "gross_carrying_amount",
    "cost": "gross_carrying_amount",
    "grosscarryingamount": "gross_carrying_amount",
    "grosscarryingvalue": "gross_carrying_amount",
    "grossbookvalue": "gross_carrying_amount",
    "carryingamountgross": "gross_carrying_amount",
    "carryingvaluegross": "gross_carrying_amount",
    "bookvaluegross": "gross_carrying_amount",
    "grossbalance": "gross_carrying_amount",
    "grossamount": "gross_carrying_amount",
    "impairment": "impairment_allowance",
    "allowance": "impairment_allowance",
    "lessimpairment": "impairment_allowance",
    "less:impairment": "impairment_allowance",
    "lessimpairmentallowance": "impairment_allowance",
    "less:impairmentallowance": "impairment_allowance",
    "lessimpairmentprovision": "impairment_allowance",
    "less:impairmentprovision": "impairment_allowance",
    "lessprovisionforimpairment": "impairment_allowance",
    "less:provisionforimpairment": "impairment_allowance",
    "lessallowanceforimpairment": "impairment_allowance",
    "less:allowanceforimpairment": "impairment_allowance",
    "lessaccumulatedimpairment": "impairment_allowance",
    "less:accumulatedimpairment": "impairment_allowance",
    "impairmentallowance": "impairment_allowance",
    "impairmentprovision": "impairment_allowance",
    "provisionforimpairment": "impairment_allowance",
    "allowanceforimpairment": "impairment_allowance",
    "accumulatedimpairment": "impairment_allowance",
    "impairmentlossallowance": "impairment_allowance",
    "impairmentreserve": "impairment_allowance",
    "net": "net_carrying_amount",
    "netvalue": "net_carrying_amount",
    "netamount": "net_carrying_amount",
    "netcarryingamount": "net_carrying_amount",
    "netcarryingvalue": "net_carrying_amount",
    "netbookvalue": "net_carrying_amount",
    "carryingamount": "net_carrying_amount",
    "carryingvalue": "net_carrying_amount",
    "carryingamountnet": "net_carrying_amount",
    "carryingvaluenet": "net_carrying_amount",
    "bookvaluenet": "net_carrying_amount",
    "netbalance": "net_carrying_amount",
}

_CIP_RESTATEMENT_CUES: tuple[str, ...] = (
    "调整前", "调整后", "重述", "追溯调整", "会计政策变更", "restated", "asrestated",
)

_CIP_RANGE_CONNECTORS: frozenset[str] = frozenset({
    "-", "–", "—", "~", "～", "..", "至", "到", "to", "through", "until",
})

_CIP_UNIT_BANNER_PREFIXES: tuple[str, ...] = (
    "单位:", "单位：", "unit:", "currency:", "币种:", "币种：", "金额单位:", "金额单位：",
)

_CIP_UNIT_BANNER_EXACT: frozenset[str] = frozenset({
    "人民币元", "人民币万元", "人民币千元", "人民币百万元",
    "单位:元", "单位：元", "单位:万元", "单位：万元", "单位:千元", "单位：千元",
    "单位:百万元", "单位：百万元", "单位:人民币元", "单位：人民币元",
    "(inthousands)", "(inmillions)", "inthousands", "inmillions",
})

_CIP_CELL_TRAILING_UNITS: tuple[str, ...] = (
    "人民币百万元", "人民币千万元", "人民币千元", "人民币万元", "人民币亿元", "人民币元",
    "港币千元", "港币万元", "港币百万元", "港元", "美元", "欧元",
    "百万元", "千万元", "亿元", "萬元", "万元", "千元", "元",
    "rmb", "cny", "hkd", "usd", "eur",
)

_CIP_CELL_LEADING_CURRENCIES: tuple[str, ...] = (
    "人民币", "港币", "港元", "美元", "欧元", "rmb", "cny", "hkd", "usd", "eur",
)

_CIP_UNICODE_SUPERSCRIPTS: frozenset[str] = frozenset("⁰¹²³⁴⁵⁶⁷⁸⁹")

_CIP_VERIFIED_SCALE_POWERS: frozenset[int] = frozenset({
    1_000,
    10_000,
    100_000,
    1_000_000,
    10_000_000,
    100_000_000,
    1_000_000_000,
})

_CIP_NON_POINT_FLOW_PERIOD_TYPES: frozenset[str] = frozenset({
    "FY", "YTD", "Q", "Q1", "Q2", "Q3", "Q4", "H1", "H2", "RANGE",
})

_CIP_OPENING_ASCII_WORDS: frozenset[str] = frozenset({
    "prior", "previous", "preceding", "comparative", "opening", "beginning",
})

_CIP_PRIOR_MODIFIER_ASCII_WORDS: frozenset[str] = frozenset({
    "prior", "previous", "preceding", "comparative",
})

_CIP_LAST_PERIOD_FOLLOWERS: frozenset[str] = frozenset({
    "year", "years", "fiscal", "financial", "fy", "fys",
    "period", "periods", "annual", "reporting",
    "quarter", "quarters", "qtr", "qtrs",
    "half", "interim", "semiannual", "month", "months",
})

_CIP_OPENING_CJK_CUES: tuple[str, ...] = (
    "上一会计年度", "上一报告期期末", "上一报告期末", "上一报告期",
    "上报告期期末", "上报告期末", "上报告期", "前一报告期末", "前一报告期",
    "上一年度", "上一季度期末", "上一季度末", "上一季度", "上一季期末", "上一季末", "上一季",
    "上季度期末", "上季度末", "上季度", "上季期末", "上季末", "上季",
    "前一年", "期初", "年初", "上年", "上期", "去年", "前年",
)

_CIP_PRIOR_MODIFIER_CJK_CUES: tuple[str, ...] = (
    "上一会计年度", "上一报告期期末", "上一报告期末", "上一报告期",
    "上报告期期末", "上报告期末", "上报告期", "前一报告期末", "前一报告期",
    "上一年度", "上一季度期末", "上一季度末", "上一季度", "上一季期末", "上一季末", "上一季",
    "上季度期末", "上季度末", "上季度", "上季期末", "上季末", "上季",
    "前一年", "上年", "上期", "去年", "前年",
)

_CIP_EXTRA_OPENING_HDR_KWS: tuple[str, ...] = (
    "期初", "年初", "上年末", "上年年末", "上期末", "上年期末", "去年年末", "去年末",
    "上一报告期期末", "上一报告期末", "上报告期期末", "上报告期末", "前一报告期末",
    "上一季度期末", "上一季度末", "上一季期末", "上一季末", "上季度期末", "上季度末", "上季期末", "上季末",
    "opening", "beginning",
    "prioryear", "previousyear", "lastyear", "lastyears", "lastfiscal",
    "lastfy", "priorfy", "previousfy",
    "lastfinancial", "priorfinancial", "previousfinancial",
    "lastfinancialyear", "priorfinancialyear", "previousfinancialyear",
    "priorperiod", "previousperiod", "lastperiod", "lastperiods",
    "priorquarter", "previousquarter", "lastquarter", "lastquarters",
    "prioryearend", "endofprioryear", "previousyearend", "endofpreviousyear",
    "lastyearend", "endoflastyear", "priorperiodend", "endofpriorperiod",
    "previousperiodend", "endofpreviousperiod", "lastperiodend", "endoflastperiod",
    "lastfiscalyearend", "priorfiscalyearend", "previousfiscalyearend",
    "lastfinancialyearend", "priorfinancialyearend", "previousfinancialyearend",
    "lastfyend", "priorfyend", "previousfyend",
    "lastquarterend", "priorquarterend", "previousquarterend",
    "lastyearclosing", "lastyearsclosing", "lastperiodclosing",
    "lastfyclosing", "priorfyclosing", "previousfyclosing",
    "lastfinancialyearclosing", "priorfinancialyearclosing", "previousfinancialyearclosing",
    "lastquarterclosing", "priorquarterclosing", "previousquarterclosing",
    "prioryearclosing", "priorperiodclosing", "previousyearclosing", "previousperiodclosing",
    "lastyearending", "lastyearsending", "lastperiodending",
    "lastfyending", "priorfyending", "previousfyending",
    "lastfinancialyearending", "priorfinancialyearending", "previousfinancialyearending",
    "lastquarterending", "priorquarterending", "previousquarterending",
    "prioryearending", "priorperiodending", "previousyearending", "previousperiodending",
    "beginningofperiod", "beginningoftheperiod", "beginningofyear", "beginningoftheyear",
)

_CIP_PRIOR_END_COMPOUNDS: tuple[str, ...] = (
    "上一会计年度年末", "上一会计年度期末", "上一会计年度末",
    "上一报告期期末", "上一报告期末", "上报告期期末", "上报告期末", "前一报告期末",
    "上一年度年末", "上一年度期末", "上一年度末",
    "上一季度期末", "上一季度末", "上一季期末", "上一季末",
    "上季度期末", "上季度末", "上季期末", "上季末",
    "前一年年末", "前一年期末", "前一年末",
    "上年年末", "上年末", "上年期末", "上期末", "去年年末", "去年末", "去年期末", "前年年末", "前年末", "前期末",
    "prioryearend", "endofprioryear", "previousyearend", "endofpreviousyear",
    "lastyearend", "endoflastyear", "priorperiodend", "endofpriorperiod",
    "previousperiodend", "endofpreviousperiod", "lastperiodend", "endoflastperiod",
    "lastfiscalyearend", "priorfiscalyearend", "previousfiscalyearend",
    "lastfinancialyearend", "priorfinancialyearend", "previousfinancialyearend",
    "lastfyend", "priorfyend", "previousfyend",
    "lastquarterend", "priorquarterend", "previousquarterend",
    "lastyearclosing", "lastyearsclosing", "lastperiodclosing",
    "lastfyclosing", "priorfyclosing", "previousfyclosing",
    "lastfinancialyearclosing", "priorfinancialyearclosing", "previousfinancialyearclosing",
    "lastquarterclosing", "priorquarterclosing", "previousquarterclosing",
    "prioryearclosing", "priorperiodclosing", "previousyearclosing", "previousperiodclosing",
    "lastyearending", "lastyearsending", "lastperiodending",
    "lastfyending", "priorfyending", "previousfyending",
    "lastfinancialyearending", "priorfinancialyearending", "previousfinancialyearending",
    "lastquarterending", "priorquarterending", "previousquarterending",
    "prioryearending", "priorperiodending", "previousyearending", "previousperiodending",
)

_CIP_KNOWN_ISO_CURRENCIES: frozenset[str] = frozenset({
    "USD", "CNY", "HKD", "EUR", "GBP", "JPY", "CAD", "AUD", "SGD", "CHF",
    "KRW", "TWD", "MYR", "THB", "INR", "BRL", "ZAR", "RUB", "MXN", "SEK", "NOK", "DKK", "NZD",
})

_CIP_STANDALONE_IXBRL_EXACT_LOCAL_STEMS: frozenset[str] = frozenset({
    "constructioninprogress",
    "constructioninprogressgross",
    "constructioninprogressnet",
    "constructioninprogresscarryingamount",
    "constructioninprogresscarryingvalue",
    "constructioninprogressbookvalue",
    "assetsunderconstruction",
    "assetsunderconstructiongross",
    "assetsunderconstructionnet",
    "assetsunderconstructioncarryingamount",
    "assetsunderconstructioncarryingvalue",
    "capitalworkinprogress",
    "capitalworkinprogressgross",
    "capitalworkinprogressnet",
    "propertyplantandequipmentconstructioninprogress",
    "在建工程",
    "在建工程净额",
    "在建工程净值",
    "在建工程账面价值",
    "在建工程账面余额",
    "在建工程余额",
})

_CIP_STANDALONE_IXBRL_CONCEPT_FORBID: tuple[str, ...] = (
    "impair",
    "allowance",
    "provision",
    "reserve",
    "writeoff",
    "writedown",
    "loss",
    "addition",
    "increase",
    "decrease",
    "transfer",
    "disposal",
    "depreciation",
    "amortization",
    "goodwill",
    "policy",
    "textblock",
    "disclosure",
    "commitment",
    "payable",
    "receivable",
    "budget",
    "advance",
    "prepay",
    "deposit",
    "capex",
    "expenditure",
    "costincurred",
    "obligation",
    "减值",
    "跌价",
    "准备",
    "增加",
    "减少",
    "转入",
    "转固",
    "商誉",
    "承诺",
    "应付",
    "应收",
    "预算",
    "预付",
    "订金",
    "定金",
)

_CIP_GRID_IXBRL_ASSET_STEMS: tuple[str, ...] = (
    "constructioninprogress",
    "assetsunderconstruction",
    "capitalworkinprogress",
    "propertyplantandequipment",
    "fixedassets",
    "tangibleassets",
    "plantandequipment",
    "在建工程",
    "固定资产",
    "工程物资",
)

_CIP_GRID_IXBRL_IMPAIRMENT_STEMS: tuple[str, ...] = (
    "impair",
    "allowance",
    "provision",
    "reserve",
    "writedown",
    "writeoff",
    "减值",
    "准备",
    "跌价",
)

_CIP_GRID_IXBRL_GLOBAL_FORBID: tuple[str, ...] = (
    "goodwill",
    "intangible",
    "commitment",
    "payable",
    "receivable",
    "budget",
    "advance",
    "prepay",
    "deposit",
    "inventory",
    "inventories",
    "revenue",
    "sales",
    "lease",
    "rightofuse",
    "debt",
    "loan",
    "borrowing",
    "tax",
    "dividend",
    "cash",
    "equity",
    "sharecapital",
    "policy",
    "textblock",
    "disclosure",
    "depreciation",
    "amortization",
    "addition",
    "disposal",
    "transfer",
    "商誉",
    "无形资产",
    "承诺",
    "应付",
    "应收",
    "预算",
    "预付",
    "存货",
    "收入",
    "借款",
    "折旧",
    "摊销",
)

_CIP_NON_CIP_TABLE_HDR_KWS: tuple[str, ...] = (
    "客户", "供应商", "销售", "营业收入", "采购", "股东", "持股", "关联方",
    "应收", "应付", "存货", "商誉", "无形资产",
    "customer", "supplier", "vendor", "revenue", "sales", "purchase", "shareholder",
    "receivable", "payable", "inventory", "goodwill",
)

_CIP_EXTRA_CLOSING_HDR_KWS: tuple[str, ...] = (
    "期末", "年末", "本期末", "本年末", "closing", "ending",
    "endofyear", "endoftheyear", "endofperiod", "endoftheperiod",
    "currentyearend", "currentperiodend", "yearend", "periodend",
)

_CIP_PAREN_UNIT_CUES: tuple[str, ...] = (
    "(元)", "（元）", "(人民币元)", "（人民币元）", "(港元)", "（港元）", "(美元)", "（美元）",
    "(万元)", "（万元）", "(人民币万元)", "（人民币万元）", "(千元)", "（千元）",
    "(百万元)", "（百万元）", "(亿元)", "（亿元）",
    "(rmb)", "(usd)", "(hkd)", "(cny)", "(eur)",
    "(rmb'000)", "(hk$'000)", "($'000)", "(in thousands)", "(in millions)", "(in billions)",
    "(inthousands)", "(inmillions)", "(inbillions)", "(inyuan)", "(indollars)",
)


def is_cip_stage_b_enabled(request: Any = None) -> bool:
    """Return ``True`` iff CIP Stage B is enabled on ``request`` or ``ENABLE_CIP_STAGE_B=1``."""
    if request is not None and bool(getattr(request, "enable_cip_stage_b", False)):
        return True
    return os.environ.get("ENABLE_CIP_STAGE_B", "").strip() == "1"


def _is_strict_int(v: Any) -> bool:
    return type(v) is int


def _ordered_ascii_alpha_tokens(s: str) -> tuple[str, ...]:
    tokens: list[str] = []
    cur: list[str] = []
    n = len(s)
    for idx, ch in enumerate(s):
        if ch.isascii() and ch.isalpha():
            cur.append(ch.lower())
        elif (
            ch in ("'", "’", "`")
            and cur
            and idx + 1 < n
            and s[idx + 1].isascii()
            and s[idx + 1].isalpha()
        ):
            continue
        elif cur:
            tokens.append("".join(cur))
            cur.clear()
    if cur:
        tokens.append("".join(cur))
    return tuple(tokens)


def _tokenize_ascii_alpha_words(s: str) -> set[str]:
    return set(_ordered_ascii_alpha_tokens(s))


def _has_prior_period_ascii_modifier(tokens: Sequence[str]) -> bool:
    for idx, tok in enumerate(tokens):
        if tok in _CIP_PRIOR_MODIFIER_ASCII_WORDS:
            return True
        if tok.startswith(
            (
                "prioryear",
                "previousyear",
                "lastyear",
                "lastfiscal",
                "lastfinancial",
                "lastfy",
                "priorfy",
                "previousfy",
                "priorfinancial",
                "previousfinancial",
                "priorperiod",
                "previousperiod",
                "lastperiod",
                "priorquarter",
                "previousquarter",
                "lastquarter",
            )
        ):
            return True
        if tok == "last" and idx + 1 < len(tokens) and tokens[idx + 1] in _CIP_LAST_PERIOD_FOLLOWERS:
            return True
    return False


def _has_current_period_ascii_modifier(tokens: Sequence[str]) -> bool:
    for idx, tok in enumerate(tokens):
        if tok == "current" or tok.startswith(
            ("currentyear", "currentperiod", "currentquarter", "currentfy", "thisyear", "thisperiod", "thisquarter", "thisfy")
        ):
            return True
        if tok == "this" and idx + 1 < len(tokens) and tokens[idx + 1] in _CIP_LAST_PERIOD_FOLLOWERS:
            return True
    return False


def _normalize_ixbrl_local_concept_stem(
    raw_concept: Any,
    clean_text_fn: Callable[[Any], str],
    trad_to_simp: Mapping[int, int],
) -> str:
    s = clean_text_fn(raw_concept)
    if not s:
        return ""
    local_s = s.rsplit(":", 1)[-1]
    return (
        unicodedata.normalize("NFKC", local_s)
        .translate(trad_to_simp)
        .casefold()
        .replace("_", "")
        .replace("-", "")
        .replace(" ", "")
    )


def _is_compatible_html_carrying_role_concept(
    role_key: str,
    raw_concept: Any,
    clean_text_fn: Callable[[Any], str],
    trad_to_simp: Mapping[int, int],
) -> bool:
    stem = _normalize_ixbrl_local_concept_stem(raw_concept, clean_text_fn, trad_to_simp)
    if not stem:
        return False
    if any(bad_tok in stem for bad_tok in _CIP_GRID_IXBRL_GLOBAL_FORBID):
        return False
    if role_key == "impairment_allowance":
        if not any(imp_tok in stem for imp_tok in _CIP_GRID_IXBRL_IMPAIRMENT_STEMS):
            return False
        if stem.endswith(("gross", "net", "账面余额", "账面价值")):
            return False
        return True
    if any(imp_tok in stem for imp_tok in _CIP_GRID_IXBRL_IMPAIRMENT_STEMS) or "loss" in stem:
        return False
    if not any(asset_tok in stem for asset_tok in _CIP_GRID_IXBRL_ASSET_STEMS):
        return False
    has_gross_cue = "gross" in stem or "账面余额" in stem or "原值" in stem
    has_net_cue = (
        stem.endswith(("net", "carryingamount", "carryingvalue", "bookvalue", "净额", "净值", "账面价值"))
        or "netof" in stem
    )
    if role_key == "gross_carrying_amount" and has_net_cue and not has_gross_cue:
        return False
    if role_key == "net_carrying_amount" and has_gross_cue and not has_net_cue:
        return False
    return True


def _normalize_ixbrl_entity_token(raw_entity: Any, clean_text_fn: Callable[[Any], str]) -> str:
    s = clean_text_fn(raw_entity)
    if not s:
        return ""
    return unicodedata.normalize("NFKC", s).strip()


def _canonicalize_ixbrl_dimensions(
    raw_dims: Any,
    clean_text_fn: Callable[[Any], str],
) -> Optional[tuple[tuple[str, str], ...]]:
    if raw_dims is None:
        return ()
    if not isinstance(raw_dims, Mapping):
        return None
    pairs: list[tuple[str, str]] = []
    for k, v in raw_dims.items():
        ks = clean_text_fn(k)
        vs = clean_text_fn(v)
        if ks or vs:
            pairs.append((ks, vs))
    pairs.sort()
    return tuple(pairs)


def _extract_ixbrl_iso_currency(raw_unit: Any, clean_text_fn: Callable[[Any], str]) -> str:
    s = clean_text_fn(raw_unit)
    if not s:
        return ""
    norm = s.replace(":", " ").replace("/", " ").replace("-", " ").replace("_", " ")
    toks = [t.strip() for t in norm.split() if t.strip()]
    low_toks = [t.casefold() for t in toks]
    if any(t in {"shares", "share", "pure", "percent", "ratio"} for t in low_toks):
        return "__NON_MONETARY__"
    for idx, tok in enumerate(toks):
        up = tok.upper()
        if up == "RMB":
            return "CNY"
        if up in _CIP_KNOWN_ISO_CURRENCIES:
            return up
        if idx > 0 and low_toks[idx - 1] == "iso4217" and len(up) == 3 and up.isascii() and up.isalpha():
            return up
    return ""


def _normalize_cip_iso_currency(raw_ccy: Any, clean_text_fn: Callable[[Any], str]) -> str:
    s = clean_text_fn(raw_ccy)
    if not s:
        return ""
    low = unicodedata.normalize("NFKC", s).casefold().strip()
    if low in {"cny", "rmb", "人民币", "人民币元", "元"}:
        return "CNY"
    if low in {"usd", "us$", "$", "美元"}:
        return "USD"
    if low in {"hkd", "hk$", "港元", "港币", "港幣"}:
        return "HKD"
    if low in {"eur", "€", "欧元", "歐元"}:
        return "EUR"
    if low in {"gbp", "£", "英镑", "英鎊"}:
        return "GBP"
    if low in {"jpy", "日元", "日圓"}:
        return "JPY"
    extracted = _extract_ixbrl_iso_currency(s, clean_text_fn)
    if extracted and extracted != "__NON_MONETARY__":
        return extracted
    up = s.strip().upper()
    return up if (len(up) == 3 and up.isascii() and up.isalpha()) else ""


def _is_iso_yyyy_mm_dd_shape(s: str) -> bool:
    return (
        len(s) == 10
        and s[:4].isdigit()
        and s[4] == "-"
        and s[5:7].isdigit()
        and s[7] == "-"
        and s[8:10].isdigit()
    )


def _is_valid_iso_calendar_date(s: str) -> bool:
    if not _is_iso_yyyy_mm_dd_shape(s):
        return False
    try:
        return date.fromisoformat(s).isoformat() == s
    except ValueError:
        return False


def _raw_finite_bbox(r: Mapping[str, Any]) -> tuple[float, ...]:
    coords = r.get("bbox")
    if (
        isinstance(coords, (tuple, list))
        and len(coords) == 4
        and all(type(x) is int or (type(x) is float and math.isfinite(x)) for x in coords)
        and coords[0] < coords[2]
        and coords[1] < coords[3]
    ):
        return (float(coords[0]), float(coords[1]), float(coords[2]), float(coords[3]))
    return ()


def _x_intervals_overlap(
    a: Sequence[float],
    b: Sequence[float],
    *,
    min_ratio: float = 0.5,
    pad: float = 1.0,
) -> bool:
    min_w = min(a[2] - a[0], b[2] - b[0])
    if min_w <= 0:
        return False
    ov = min(a[2], b[2]) - max(a[0], b[0])
    return ov >= max(0.0, min_w * min_ratio - pad)


def _strip_cjk_wrap_spaces(s: str) -> str:
    """Remove PDF line-wrap spaces adjacent to CJK characters while keeping ASCII word spaces."""
    if " " not in s:
        return s
    out: list[str] = []
    n = len(s)
    for idx, ch in enumerate(s):
        if ch == " ":
            prev_cjk = idx > 0 and "\u2e80" <= s[idx - 1] <= "\u9fff"
            next_cjk = (idx + 1) < n and "\u2e80" <= s[idx + 1] <= "\u9fff"
            if prev_cjk or next_cjk:
                continue
        out.append(ch)
    return "".join(out)


def _scan_cip_header_date_spans_and_consumed(
    raw_title: Any,
    clean_text_fn: Callable[[Any], str],
) -> tuple[list[tuple[int, int, str]], bool, set[int], str]:
    """Scan explicit calendar dates and return ``(valid_spans, has_invalid, consumed_indices, norm_s)``."""
    s = unicodedata.normalize("NFKC", clean_text_fn(raw_title))
    if not s:
        return [], False, set(), ""
    consumed: set[int] = set()
    valid_spans: list[tuple[int, int, str]] = []
    has_invalid = False
    n = len(s)

    # 1. Mark harmless footnote markers like (注1), (附注2), [注1], (Note 1) as consumed.
    pairs = {"(": ")", "[": "]"}
    idx_p = 0
    while idx_p < n:
        ch_open = s[idx_p]
        if ch_open in pairs:
            ch_close = pairs[ch_open]
            end_p = s.find(ch_close, idx_p + 1)
            if end_p != -1 and (end_p - idx_p) <= 16:
                inner = s[idx_p + 1 : end_p].strip().casefold()
                for fn_pref in ("附注", "附註", "注", "註", "notes", "note"):
                    if inner.startswith(fn_pref):
                        rest = inner[len(fn_pref) :].strip(" ,、:：#")
                        if not rest or all(c.isdigit() or c in " ,、" for c in rest):
                            consumed.update(range(idx_p, end_p + 1))
                        break
        idx_p += 1

    # 2. Scan YYYY-MM-DD / YYYY/MM/DD / YYYY.MM.DD / YYYY年M月D日.
    i = 0
    while i < n:
        if i in consumed:
            i += 1
            continue
        if (
            i + 4 <= n
            and s[i : i + 4].isdigit()
            and (i == 0 or not s[i - 1].isdigit())
            and (i + 4 == n or not s[i + 4].isdigit())
        ):
            yr = int(s[i : i + 4])
            if 1900 <= yr <= 2100:
                j = i + 4
                while j < n and s[j] == " ":
                    j += 1
                if j < n and s[j] in ("-", "/", ".", "年"):
                    sep1 = s[j]
                    j += 1
                    while j < n and s[j] == " ":
                        j += 1
                    m_start = j
                    while j < n and s[j].isdigit() and (j - m_start) < 2:
                        j += 1
                    if j > m_start and not (j < n and s[j].isdigit()):
                        mo = int(s[m_start:j])
                        while j < n and s[j] == " ":
                            j += 1
                        exp_sep2 = "月" if sep1 == "年" else sep1
                        if j < n and s[j] == exp_sep2:
                            j += 1
                            while j < n and s[j] == " ":
                                j += 1
                            d_start = j
                            while j < n and s[j].isdigit() and (j - d_start) < 2:
                                j += 1
                            if j > d_start and not (j < n and s[j].isdigit()):
                                dy = int(s[d_start:j])
                                end_j = j
                                if sep1 == "年":
                                    k = j
                                    while k < n and s[k] == " ":
                                        k += 1
                                    if k < n and s[k] in ("日", "号"):
                                        end_j = k + 1
                                try:
                                    valid_spans.append((i, end_j, date(yr, mo, dy).isoformat()))
                                except ValueError:
                                    has_invalid = True
                                consumed.update(range(i, end_j))
                                i = end_j
                                continue
        i += 1

    # 2b. Scan numeric M/D/YYYY and MM/DD/YYYY (also '-' or '.'), strictly after YYYY-first scan.
    i_mdy = 0
    while i_mdy < n:
        if i_mdy in consumed or not s[i_mdy].isdigit() or (i_mdy > 0 and s[i_mdy - 1].isdigit()):
            i_mdy += 1
            continue
        m_end = i_mdy
        while m_end < n and m_end not in consumed and s[m_end].isdigit() and (m_end - i_mdy) < 3:
            m_end += 1
        if 1 <= (m_end - i_mdy) <= 2 and not (m_end < n and s[m_end].isdigit()):
            j_m = m_end
            while j_m < n and j_m not in consumed and s[j_m] == " ":
                j_m += 1
            if j_m < n and j_m not in consumed and s[j_m] in ("/", "-", "."):
                sep_m = s[j_m]
                j_m += 1
                while j_m < n and j_m not in consumed and s[j_m] == " ":
                    j_m += 1
                d_st = j_m
                d_en = j_m
                while d_en < n and d_en not in consumed and s[d_en].isdigit() and (d_en - d_st) < 3:
                    d_en += 1
                if 1 <= (d_en - d_st) <= 2 and not (d_en < n and s[d_en].isdigit()):
                    k_m = d_en
                    while k_m < n and k_m not in consumed and s[k_m] == " ":
                        k_m += 1
                    if k_m < n and k_m not in consumed and s[k_m] == sep_m:
                        k_m += 1
                        while k_m < n and k_m not in consumed and s[k_m] == " ":
                            k_m += 1
                        if (
                            k_m + 4 <= n
                            and all((k_m + off) not in consumed and s[k_m + off].isdigit() for off in range(4))
                            and (k_m + 4 == n or not s[k_m + 4].isdigit())
                            and not any(idx_c in consumed for idx_c in range(i_mdy, k_m + 4))
                        ):
                            yr_m = int(s[k_m : k_m + 4])
                            if 1900 <= yr_m <= 2100:
                                mo_m = int(s[i_mdy:m_end])
                                dy_m = int(s[d_st:d_en])
                                try:
                                    valid_spans.append((i_mdy, k_m + 4, date(yr_m, mo_m, dy_m).isoformat()))
                                except ValueError:
                                    has_invalid = True
                                consumed.update(range(i_mdy, k_m + 4))
                                i_mdy = k_m + 4
                                continue
        i_mdy += 1

    # 3. Scan English <D> <Month>[.] <YYYY> and <Month>[.] <D>[,] <YYYY>.
    tokens: list[tuple[int, int, str]] = []
    t_pos = 0
    while t_pos < n:
        if t_pos in consumed or not (s[t_pos].isascii() and s[t_pos].isalnum()):
            t_pos += 1
            continue
        t_end = t_pos + 1
        is_dig = s[t_pos].isdigit()
        while t_end < n and t_end not in consumed and s[t_end].isascii() and (
            s[t_end].isdigit() if is_dig else s[t_end].isalpha()
        ):
            t_end += 1
        tokens.append((t_pos, t_end, s[t_pos:t_end].casefold()))
        t_pos = t_end

    ti = 0
    while ti + 2 < len(tokens):
        s0, e0, w0 = tokens[ti]
        s1, e1, w1 = tokens[ti + 1]
        s2, e2, w2 = tokens[ti + 2]
        if w2.isdigit() and len(w2) == 4 and 1900 <= int(w2) <= 2100:
            yr_en = int(w2)
            mo_en: Optional[int] = None
            dy_en: Optional[int] = None
            if (
                w0.isdigit()
                and 1 <= len(w0) <= 2
                and w1 in _CIP_EN_MONTHS
                and all(ch in " ," for ch in s[e0:s1])
                and all(ch in " ,." for ch in s[e1:s2])
            ):
                dy_en, mo_en = int(w0), _CIP_EN_MONTHS[w1]
            elif (
                w0 in _CIP_EN_MONTHS
                and w1.isdigit()
                and 1 <= len(w1) <= 2
                and all(ch in " ,." for ch in s[e0:s1])
                and all(ch in " ," for ch in s[e1:s2])
            ):
                mo_en, dy_en = _CIP_EN_MONTHS[w0], int(w1)
            if mo_en is not None and dy_en is not None:
                try:
                    valid_spans.append((s0, e2, date(yr_en, mo_en, dy_en).isoformat()))
                except ValueError:
                    has_invalid = True
                consumed.update(range(s0, e2))
                ti += 3
                continue
        ti += 1

    valid_spans.sort(key=lambda item: item[0])
    return valid_spans, has_invalid, consumed, s


def _parse_cip_header_date_spans(
    raw_title: Any,
    clean_text_fn: Callable[[Any], str],
) -> tuple[list[tuple[int, int, str]], bool, bool, str]:
    """Extract explicit calendar dates with character spans ``(start_idx, end_idx, iso_date)``."""
    valid_spans, has_invalid, consumed, s = _scan_cip_header_date_spans_and_consumed(raw_title, clean_text_fn)
    if not s:
        return [], False, False, ""
    has_unexplained_digits = any(ch.isdigit() for idx, ch in enumerate(s) if idx not in consumed)
    return valid_spans, has_invalid, has_unexplained_digits, s


def _extract_standalone_header_years(
    raw_title: Any,
    clean_text_fn: Callable[[Any], str],
) -> tuple[int, ...]:
    """Collect standalone 4-digit years (``1900..2100``) outside footnotes and full calendar dates."""
    _, _, consumed, s = _scan_cip_header_date_spans_and_consumed(raw_title, clean_text_fn)
    if not s:
        return ()
    years: list[int] = []
    n = len(s)
    i = 0
    while i + 4 <= n:
        if (
            not any((i + off) in consumed for off in range(4))
            and s[i : i + 4].isdigit()
            and (i == 0 or not s[i - 1].isdigit())
            and (i + 4 == n or not s[i + 4].isdigit())
        ):
            yr = int(s[i : i + 4])
            if 1900 <= yr <= 2100 and yr not in years:
                years.append(yr)
            i += 4
            continue
        i += 1
    return tuple(years)


def _parse_cip_header_dates(raw_title: Any, clean_text_fn: Callable[[Any], str]) -> tuple[list[str], bool, bool]:
    spans, has_invalid, has_unexplained_digits, _ = _parse_cip_header_date_spans(raw_title, clean_text_fn)
    return [iso_d for _, _, iso_d in spans], has_invalid, has_unexplained_digits


def _resolve_header_effective_date(
    raw_title: Any,
    clean_text_fn: Callable[[Any], str],
    *,
    allow_range_end: bool,
    reject_extra_digits: bool = False,
) -> tuple[Optional[str], bool]:
    """Return ``(effective_iso_date, has_error_or_conflict)`` for a single header cell."""
    spans, has_bad, has_extra, norm_s = _parse_cip_header_date_spans(raw_title, clean_text_fn)
    if has_bad or (reject_extra_digits and has_extra):
        return None, True
    if not spans:
        return None, False
    uniq_dates = {d for _, _, d in spans}
    if len(uniq_dates) == 1:
        return spans[0][2], False
    if len(spans) == 2 and allow_range_end:
        (_, e0, d0), (s1, _, d1) = spans
        connector = norm_s[e0:s1].strip().casefold()
        if d0 <= d1 and connector in _CIP_RANGE_CONNECTORS:
            return d1, False
    return None, True


def _normalize_submitted_cip_date(
    raw_date_str: str,
    clean_text_fn: Callable[[Any], str],
) -> tuple[str, bool]:
    """Normalize an explicit ``period_end`` submission (ISO, slash, dot, Chinese, or English date).

    Returns ``(normalized_iso_date, is_invalid)``.
    """
    s = clean_text_fn(raw_date_str)
    if not s:
        return "", False
    for iso_midnight_sfx in ("T00:00:00Z", "T00:00:00", " 00:00:00"):
        if len(s) == 10 + len(iso_midnight_sfx) and s.endswith(iso_midnight_sfx):
            s = s[:10]
            break
    if len(s) == 10 and _is_iso_yyyy_mm_dd_shape(s):
        if _is_valid_iso_calendar_date(s):
            return s, False
        return "", True
    dts, has_bad, has_extra = _parse_cip_header_dates(s, clean_text_fn)
    if has_bad or has_extra or len(dts) != 1:
        return "", True
    return dts[0], False


@dataclass(frozen=True)
class CipStageBContext:
    """Dependency bundle passed from ``adapter._build_capacity_json`` into CIP Stage B."""

    request: Any
    refs: Mapping[str, Mapping[str, Any]]
    calibrated_facts: Sequence[Mapping[str, Any]]
    period_context: Mapping[str, Any]
    filing_end: str
    cells_by_tkey_row: Mapping[tuple[str, int], Sequence[Mapping[str, Any]]]
    ref_table_key_fn: Callable[[Mapping[str, Any]], str]
    clean_text_fn: Callable[[Any], str]
    clean_entity_name_fn: Callable[..., str]
    parse_number_fn: Callable[[Any], Optional[Decimal]]
    resolve_fact_period_fields_fn: Callable[[Mapping[str, Any], Any], tuple[str, str, str]]
    format_compiler_period_fn: Callable[[str, str, str, str], str]
    extract_scale_info_fn: Callable[[Any], tuple[str, int]]
    capacity_amount_unit_and_currency_fn: Callable[[str, str], tuple[str, str]]
    format_decimal_plain_fn: Callable[[Decimal], str]
    capacity_metric_map: Mapping[str, str]
    opening_hdr_re: Any
    closing_hdr_re: Any
    trad_to_simp: Mapping[int, int]


class CipStageBVerifier:
    """Stateful per-document CIP Stage B evaluator for ``_build_capacity_json``."""

    def __init__(self, ctx: CipStageBContext, pending_verifications: list[dict[str, Any]]) -> None:
        self.ctx = ctx
        self.pending_verifications = pending_verifications
        self._no_default_req = dc_replace(ctx.request, report_period_end="", release_date="")
        self._req_filing_end = ctx.clean_text_fn(getattr(ctx.request, "report_period_end", ""))[:10]
        self._tkey_by_ref_id, self._cells_by_tkey_row = self._build_stage_b_table_index()

    def _build_stage_b_table_index(
        self,
    ) -> tuple[dict[str, str], dict[tuple[str, int], list[Mapping[str, Any]]]]:
        """Segment PDF tables on a page without fracturing out-of-order banners or appended columns."""
        tkey_by_id: dict[str, str] = {}
        cells_by_tkey_row: dict[tuple[str, int], list[Mapping[str, Any]]] = {}
        page_sub_idx: dict[tuple[str, int], int] = {}
        page_prev_row: dict[tuple[str, int], int] = {}
        page_seen_coords: dict[tuple[str, int, int], set[tuple[int, int]]] = {}
        page_max_y1: dict[tuple[str, int, int], float] = {}

        for rid_k, r_o in self.ctx.refs.items():
            if not isinstance(r_o, Mapping):
                continue
            ix_m = r_o.get("ixbrl_meta")
            ix_tid = self.ctx.clean_text_fn(ix_m.get("table_id")) if isinstance(ix_m, Mapping) else ""
            dom = self.ctx.clean_text_fn(r_o.get("dom_id"))
            kind_o = self.ctx.clean_text_fn(r_o.get("kind"))
            tid = self.ctx.clean_text_fn(r_o.get("table_id"))
            if ix_tid:
                tk = ix_tid
            elif tid and (kind_o in {"html_cell", "ixbrl_fact", "html_text"} or bool(dom)):
                tk = tid
            elif "#" in dom:
                tk = dom.split("#", 1)[0]
            elif ":" in dom:
                tk = dom.split(":", 1)[0]
            else:
                pg_v = r_o.get("page")
                r_v = r_o.get("row")
                c_v = r_o.get("col")
                if _is_strict_int(pg_v) and pg_v > 0 and _is_strict_int(r_v) and r_v >= 0:
                    base_tk = tid or f"page_{pg_v}"
                    sub_key_pg = (base_tk, pg_v)
                    prev_r = page_prev_row.get(sub_key_pg)
                    sub_i = page_sub_idx.get(sub_key_pg, 0)
                    coord_rc = (r_v, c_v) if _is_strict_int(c_v) else None
                    seen_rc = page_seen_coords.setdefault((base_tk, pg_v, sub_i), set())
                    bb = r_o.get("bbox")
                    y0 = (
                        float(bb[1])
                        if isinstance(bb, (tuple, list))
                        and len(bb) == 4
                        and isinstance(bb[1], (int, float))
                        and math.isfinite(float(bb[1]))
                        else None
                    )
                    y1 = (
                        float(bb[3])
                        if isinstance(bb, (tuple, list))
                        and len(bb) == 4
                        and isinstance(bb[3], (int, float))
                        and math.isfinite(float(bb[3]))
                        else None
                    )
                    prev_y1 = page_max_y1.get((base_tk, pg_v, sub_i))
                    if prev_r is not None and r_v == 0 and prev_r >= 2:
                        is_below_or_dup = (
                            (coord_rc is not None and coord_rc in seen_rc)
                            or y0 is None
                            or prev_y1 is None
                            or y0 >= prev_y1
                        )
                        if is_below_or_dup:
                            sub_i += 1
                            page_sub_idx[sub_key_pg] = sub_i
                            seen_rc = page_seen_coords.setdefault((base_tk, pg_v, sub_i), set())
                    page_prev_row[sub_key_pg] = r_v
                    if coord_rc is not None:
                        seen_rc.add(coord_rc)
                    if y1 is not None:
                        cur_y1 = page_max_y1.get((base_tk, pg_v, sub_i))
                        page_max_y1[(base_tk, pg_v, sub_i)] = y1 if cur_y1 is None else max(cur_y1, y1)
                    if tid:
                        tk = tid if sub_i == 0 else f"{tid}__p{pg_v}_t{sub_i}"
                    else:
                        tk = f"page_{pg_v}_t{sub_i}"
                elif tid:
                    tk = tid
                elif _is_strict_int(pg_v) and pg_v > 0:
                    tk = f"page_{pg_v}"
                else:
                    tk = ""
            tkey_by_id[rid_k] = tk
            r_idx = r_o.get("row")
            if tk and _is_strict_int(r_idx) and r_idx >= 0:
                cells_by_tkey_row.setdefault((tk, r_idx), []).append(r_o)
        return tkey_by_id, cells_by_tkey_row

    def _ref_tkey(self, r_o: Mapping[str, Any]) -> str:
        rid_v = self.ctx.clean_text_fn(r_o.get("ref_id"))
        if rid_v and rid_v in self._tkey_by_ref_id:
            return self._tkey_by_ref_id[rid_v]
        return self.ctx.ref_table_key_fn(r_o)

    def withhold(self, fact: Mapping[str, Any], reason: str, **extra_meta: Any) -> None:
        entry: dict[str, Any] = {
            "reason": reason,
            "section": fact.get("_section"),
            "table_role": fact.get("_table_role"),
            "entity": fact.get("_entity"),
            "period_end": fact.get("_period_end") or fact.get("_raw_period_end"),
            "ref_id": fact.get("_ref_id"),
        }
        entry.update({k: v for k, v in extra_meta.items() if v is not None})
        self.pending_verifications.append(entry)

    def _parse_cip_cell_number(self, raw_txt: Any) -> Optional[Decimal]:
        """Parse a printed monetary CIP cell number, tolerating trailing footnotes and unit words."""
        if raw_txt is None or isinstance(raw_txt, bool):
            return None
        if isinstance(raw_txt, (Decimal, int, float)):
            return self.ctx.parse_number_fn(raw_txt)
        raw_s = str(raw_txt).strip()
        if not raw_s or "%" in raw_s or "％" in raw_s:
            return None
        # Strip trailing Unicode superscript footnote digits BEFORE NFKC normalization.
        sup_cut = len(raw_s)
        while sup_cut > 0 and raw_s[sup_cut - 1] in _CIP_UNICODE_SUPERSCRIPTS:
            sup_cut -= 1
        if 0 < sup_cut < len(raw_s) and (raw_s[sup_cut - 1].isdigit() or raw_s[sup_cut - 1] in ".)）"):
            raw_s = raw_s[:sup_cut].rstrip()

        s = self.ctx.clean_text_fn(raw_s)
        if not s or "%" in s or "％" in s:
            return None
        direct = self.ctx.parse_number_fn(s)
        if direct is not None:
            return direct

        for _ in range(4):
            prev_s = s
            s = s.rstrip("*†‡#※＊ ").strip()
            if s.endswith("]"):
                lb = s.rfind("[")
                if lb > 0 and (len(s) - 1 - lb) <= 16:
                    inner = s[lb + 1 : -1].strip().casefold()
                    if (
                        (inner.isdigit() and len(inner) <= 2)
                        or (len(inner) == 1 and inner.isascii() and inner.isalpha())
                        or any(inner.startswith(p) for p in ("附注", "附註", "注", "註", "notes", "note"))
                    ):
                        s = s[:lb].strip()
            if s.endswith(")"):
                lb = s.rfind("(")
                if lb > 0 and (len(s) - 1 - lb) <= 16:
                    inner = s[lb + 1 : -1].strip().casefold()
                    if (
                        (inner.isdigit() and len(inner) <= 2)
                        or (len(inner) == 1 and inner.isascii() and inner.isalpha())
                        or any(inner.startswith(p) for p in ("附注", "附註", "注", "註", "notes", "note"))
                    ):
                        s = s[:lb].strip()
            s_low = s.casefold()
            for suf in _CIP_CELL_TRAILING_UNITS:
                if len(s) > len(suf) and s_low.endswith(suf):
                    s = s[: len(s) - len(suf)].strip()
                    s_low = s.casefold()
                    break
            for pref in _CIP_CELL_LEADING_CURRENCIES:
                if len(s) > len(pref) and s_low.startswith(pref):
                    s = s[len(pref) :].strip()
                    break
            if s == prev_s:
                break
        if not s or "%" in s or "％" in s:
            return None
        return self.ctx.parse_number_fn(s)

    def _is_opening_header_text(self, raw_txt: Any) -> bool:
        s = self.ctx.clean_text_fn(raw_txt)
        if not s:
            return False
        if self.ctx.opening_hdr_re.search(s):
            return True
        norm_s = unicodedata.normalize("NFKC", s).translate(self.ctx.trad_to_simp)
        ord_toks = _ordered_ascii_alpha_tokens(norm_s)
        if _has_prior_period_ascii_modifier(ord_toks) or (set(ord_toks) & _CIP_OPENING_ASCII_WORDS):
            return True
        simp_compact = _strip_cjk_wrap_spaces(norm_s).replace(" ", "")
        if any(cue in simp_compact for cue in _CIP_OPENING_CJK_CUES):
            return True
        low = simp_compact.casefold().replace("-", "").replace("'", "").replace("’", "")
        return any(k in low for k in _CIP_EXTRA_OPENING_HDR_KWS)

    def _is_closing_header_text(self, raw_txt: Any) -> bool:
        s = self.ctx.clean_text_fn(raw_txt)
        if not s:
            return False
        if self._req_filing_end and _is_valid_iso_calendar_date(self._req_filing_end):
            f_yr = int(self._req_filing_end[:4])
            dts_c, bad_c, _ = _parse_cip_header_dates(s, self.ctx.clean_text_fn)
            if bad_c or any(d != self._req_filing_end for d in dts_c):
                return False
            yrs_c = _extract_standalone_header_years(s, self.ctx.clean_text_fn)
            if any(y != f_yr for y in yrs_c):
                return False

        norm_s = unicodedata.normalize("NFKC", s).translate(self.ctx.trad_to_simp)
        ord_toks = _ordered_ascii_alpha_tokens(norm_s)
        has_cur_ascii = _has_current_period_ascii_modifier(ord_toks)
        if _has_prior_period_ascii_modifier(ord_toks) and not has_cur_ascii:
            return False

        s_for_close = _strip_cjk_wrap_spaces(norm_s)
        for comp in _CIP_PRIOR_END_COMPOUNDS:
            if comp in s_for_close:
                s_for_close = s_for_close.replace(comp, " ")
        if any(cue in s_for_close for cue in _CIP_PRIOR_MODIFIER_CJK_CUES) and not any(
            cur_cue in s_for_close
            for cur_cue in (
                "本报告期末",
                "本报告期",
                "本季度末",
                "本季度",
                "本季末",
                "本季",
                "本期末",
                "本年末",
                "本期",
                "本年",
                "当期",
                "当季",
            )
        ):
            return False
        low = s_for_close.casefold().replace(" ", "").replace("-", "").replace("'", "").replace("’", "")
        for comp in _CIP_PRIOR_END_COMPOUNDS:
            if comp in low:
                low = low.replace(comp, "")
                s_for_close = ""
        if any(
            low_pref in low
            for low_pref in (
                "prioryear",
                "previousyear",
                "lastyear",
                "lastfiscal",
                "lastfinancial",
                "lastfy",
                "priorfy",
                "previousfy",
                "priorfinancial",
                "previousfinancial",
                "priorperiod",
                "previousperiod",
                "lastperiod",
                "priorquarter",
                "previousquarter",
                "lastquarter",
            )
        ) and not has_cur_ascii:
            return False
        if s_for_close and self.ctx.closing_hdr_re.search(s_for_close):
            return True
        return any(k in low for k in _CIP_EXTRA_CLOSING_HDR_KWS)

    def _extract_explicit_unit_scale(self, raw_txt: Any) -> Optional[int]:
        """Return explicit monetary unit scale (including ``1`` for ``单位：元``) or ``None`` if undeclared."""
        s = self.ctx.clean_text_fn(raw_txt)
        if not s:
            return None
        low = unicodedata.normalize("NFKC", s).translate(self.ctx.trad_to_simp).casefold().replace(" ", "")
        if not low:
            return None
        has_paren = any(p in low for p in _CIP_PAREN_UNIT_CUES)
        has_decl = (
            self._is_unit_declaration_text(s)
            or has_paren
            or any(
                k in low
                for k in (
                    "单位:",
                    "单位：",
                    "金额单位",
                    "货币单位",
                    "unit:",
                    "units:",
                    "expressedin",
                    "statedin",
                    "inthousands",
                    "inmillions",
                    "inbillions",
                    "'000",
                    "’000",
                )
            )
        )
        if not has_decl:
            return None
        _, sc = self.ctx.extract_scale_info_fn(s)
        if isinstance(sc, int) and sc > 1:
            return sc
        # Explicitly declared base scale 1 (e.g. '单位：元', 'Unit: RMB Yuan', '(元)') — exclude pure
        # currency-only banners like '币种：人民币' that do not declare a monetary unit scale.
        has_mult_token = any(
            m in low
            for m in ("万", "千", "百万", "亿", "thousand", "million", "billion", "'000", "’000")
        )
        if has_mult_token:
            return None
        declares_unit_word = (
            "单位" in low
            or "unit" in low
            or has_paren
            or low in ("人民币元", "港元", "美元", "欧元", "inyuan", "indollars")
        )
        has_base_currency_unit = any(
            u in low for u in ("元", "yuan", "dollar", "rmb", "cny", "usd", "hkd", "eur")
        )
        if declares_unit_word and has_base_currency_unit:
            return 1
        return None

    def _extract_cell_inline_unit_scale(self, raw_txt: Any) -> Optional[int]:
        """Extract inline trailing monetary unit scale printed inside a value cell (e.g. ``1,200.00万元``)."""
        s = self.ctx.clean_text_fn(raw_txt)
        if not s or "%" in s or "％" in s:
            return None
        low = unicodedata.normalize("NFKC", s).translate(self.ctx.trad_to_simp).casefold().strip()
        low = low.rstrip("*†‡#※＊ ")
        if not any(ch.isdigit() for ch in low):
            return None
        for suf in _CIP_CELL_TRAILING_UNITS:
            if len(low) > len(suf) and low.endswith(suf):
                _, sc = self.ctx.extract_scale_info_fn(suf)
                return int(sc) if isinstance(sc, int) and sc >= 1 else 1
        return None

    def _collect_witnessed_table_scales(
        self,
        f: Mapping[str, Any],
        cip_ref: Mapping[str, Any],
        *,
        tables: Sequence[str],
        pages: Sequence[int],
        is_remap: bool = False,
        is_unscaled_exact: bool = False,
    ) -> tuple[set[int], str]:
        """Collect explicit monetary unit scale factors (``>= 1``) strictly scoped to the target table.

        Returns ``(witnessed_scales, error_reason)``. ``in_table_scales`` is authoritative over
        horizontally-overlapping pre-table banners, and any out-of-scope or conflicting ``unit_ref_id``
        fails closed.
        """
        clean = self.ctx.clean_text_fn
        target_tkeys = [tk for tk in dict.fromkeys(tables) if tk]
        target_tkey_set = set(target_tkeys)
        in_table_scales: set[int] = set()

        sc_inline = self._extract_cell_inline_unit_scale(cip_ref.get("text"))
        if sc_inline is not None:
            in_table_scales.add(sc_inline)

        c_tkey_self = self._ref_tkey(cip_ref)
        c_pg_self = cip_ref.get("page") if isinstance(cip_ref.get("page"), int) else 0
        c_sha = cip_ref.get("source_sha256")
        c_row = cip_ref.get("row") if isinstance(cip_ref.get("row"), int) else 6
        c_box_self = (
            self._valid_pdf_box(cip_ref, sha=c_sha, page=c_pg_self, table=c_tkey_self)
            if c_pg_self > 0 and c_tkey_self
            else ()
        )

        for tk in target_tkeys:
            if tk == c_tkey_self:
                hdr_rs = self._table_header_row_indices(
                    tk,
                    c_row,
                    sha=c_sha,
                    page=(c_pg_self if c_pg_self > 0 else None),
                    before_y0=(c_box_self[1] if c_box_self else None),
                )
            else:
                hdr_rs = self._table_header_row_indices(tk, max(c_row, 6))
            scan_rs = set(hdr_rs)
            for b_r in (0, 1):
                for bc in self._cells_by_tkey_row.get((tk, b_r), ()):
                    if tk == c_tkey_self and c_box_self:
                        bcb = self._valid_pdf_box(bc, sha=c_sha, page=c_pg_self, table=tk)
                        if bcb and bcb[1] > c_box_self[1] + 1.5:
                            continue
                    if self._extract_explicit_unit_scale(bc.get("text")) is not None:
                        scan_rs.add(b_r)
            for r_i in sorted(scan_rs):
                for hc in self._cells_by_tkey_row.get((tk, r_i), ()):
                    if tk == c_tkey_self and c_box_self:
                        hcb = self._valid_pdf_box(hc, sha=c_sha, page=c_pg_self, table=tk)
                        if hcb and hcb[1] > c_box_self[1] + 1.5:
                            continue
                    sc_h = self._extract_explicit_unit_scale(hc.get("text"))
                    if sc_h is not None:
                        in_table_scales.add(sc_h)

        if len(in_table_scales) > 1:
            return set(), "cip_table_unit_conflict"

        # Compute valid pre-table standalone banner window above the header table on its header page
        # (requiring horizontal x-overlap with tbl_x_span and lying strictly below any earlier table).
        hdr_tk = (
            tables[1]
            if len(tables) >= 2 and tables[1]
            else (tables[0] if tables and tables[0] else c_tkey_self)
        )
        hdr_pg = (
            pages[1]
            if len(pages) >= 2 and isinstance(pages[1], int) and pages[1] > 0
            else (pages[0] if pages and isinstance(pages[0], int) and pages[0] > 0 else c_pg_self)
        )
        tbl_top_y: Optional[float] = None
        tbl_x_span: Optional[tuple[float, float]] = None
        prev_tbl_bottom_y = float("-inf")
        if hdr_tk and isinstance(hdr_pg, int) and hdr_pg > 0:
            hdr_ys: list[float] = []
            hdr_x0s: list[float] = []
            hdr_x1s: list[float] = []
            for (tk_k, _), rlist in self._cells_by_tkey_row.items():
                if tk_k != hdr_tk:
                    continue
                for rc_o in rlist:
                    if rc_o.get("page") != hdr_pg:
                        continue
                    bb_rc = self._valid_pdf_box(rc_o, sha=c_sha, page=hdr_pg, table=hdr_tk)
                    if not bb_rc:
                        continue
                    if hdr_tk == c_tkey_self and hdr_pg == c_pg_self and c_box_self and bb_rc[1] > c_box_self[3] + 1.5:
                        continue
                    hdr_ys.append(bb_rc[1])
                    hdr_x0s.append(bb_rc[0])
                    hdr_x1s.append(bb_rc[2])
            if hdr_ys:
                tbl_top_y = min(hdr_ys)
                tbl_x_span = (min(hdr_x0s), max(hdr_x1s))
                for r_other in self.ctx.refs.values():
                    if not isinstance(r_other, Mapping) or r_other.get("page") != hdr_pg:
                        continue
                    if clean(r_other.get("kind")) != "pdf_cell":
                        continue
                    tk_other = self._ref_tkey(r_other)
                    if not tk_other or tk_other in target_tkey_set:
                        continue
                    bb_o = _raw_finite_bbox(r_other)
                    if bb_o and bb_o[3] <= tbl_top_y + 1.0:
                        prev_tbl_bottom_y = max(prev_tbl_bottom_y, bb_o[3])

        def _banner_overlaps_table_window(
            bb_l: tuple[float, ...],
            top_y: float,
            x_span: tuple[float, float],
            prev_bot_y: float,
        ) -> bool:
            x_ov = min(bb_l[2], x_span[1] + 5.0) > max(bb_l[0], x_span[0] - 5.0)
            if not x_ov:
                return False
            max_y_gap = 220.0 if prev_bot_y == float("-inf") else 45.0
            return (
                bb_l[1] <= top_y + 2.0
                and bb_l[3] <= top_y + 8.0
                and bb_l[1] >= prev_bot_y - 0.5
                and (top_y - bb_l[3]) <= max_y_gap
            )

        def _is_in_pre_table_banner_window(r_cand: Mapping[str, Any]) -> bool:
            if tbl_top_y is None or tbl_x_span is None or not isinstance(hdr_pg, int) or hdr_pg <= 0:
                return False
            if r_cand.get("page") != hdr_pg:
                return False
            if clean(r_cand.get("kind")) not in ("pdf_line", "pdf_text"):
                return False
            if clean(r_cand.get("table_id")) or clean(r_cand.get("dom_id")):
                return False
            bb_l = _raw_finite_bbox(r_cand)
            if not bb_l:
                return False
            return _banner_overlaps_table_window(bb_l, tbl_top_y, tbl_x_span, prev_tbl_bottom_y)

        def _norm_top_table_hdr_seq(tk_chk: str, pg_chk: int) -> list[str]:
            rows_on_pg = sorted(
                r_k
                for (t_k, r_k), rlist_k in self._cells_by_tkey_row.items()
                if t_k == tk_chk and any(c.get("page") == pg_chk for c in rlist_k)
            )
            if not rows_on_pg:
                return []
            table_max_c = max(
                (
                    int(c.get("col"))
                    for r_k in rows_on_pg
                    for c in self._cells_by_tkey_row.get((tk_chk, r_k), ())
                    if c.get("page") == pg_chk and _is_strict_int(c.get("col"))
                ),
                default=0,
            )
            ordered_items: list[tuple[int, int, float, int, str]] = []
            consumed_wraps: set[tuple[int, int]] = set()
            started = False
            for hr_k in rows_on_pg:
                raw_b = [
                    c for c in self._cells_by_tkey_row.get((tk_chk, hr_k), ()) if c.get("page") == pg_chk
                ]
                ordered_b = sorted(
                    (c for c in raw_b if _is_strict_int(c.get("col"))),
                    key=lambda item: int(item["col"]),
                )
                non_banners = [c for c in ordered_b if not self._is_banner_header_cell(c, raw_b, table_max_c)]
                if not non_banners:
                    if not started:
                        continue
                    break
                has_num_cell = any(
                    self._parse_cip_cell_number(c.get("text")) is not None
                    and not _parse_cip_header_dates(c.get("text"), clean)[0]
                    and not _extract_standalone_header_years(c.get("text"), clean)
                    for c in non_banners
                )
                has_hdr_cue = any(
                    self._lookup_leaf_role_with_wrap(tk_chk, hr_k, c, None)[0] is not None
                    or self._is_opening_header_text(c.get("text"))
                    or self._is_closing_header_text(c.get("text"))
                    or self._is_movement_header_text(c.get("text"))
                    or self._is_project_name_header_text(c.get("text"))
                    or self._is_serial_header_text(c.get("text"))
                    or self._is_non_stub_attr_header_text(c.get("text"))
                    or bool(_parse_cip_header_dates(c.get("text"), clean)[0])
                    or any(
                        bad_kw
                        in _strip_cjk_wrap_spaces(
                            unicodedata.normalize("NFKC", clean(c.get("text"))).translate(self.ctx.trad_to_simp)
                        )
                        .casefold()
                        .replace(" ", "")
                        for bad_kw in _CIP_NON_CIP_TABLE_HDR_KWS
                    )
                    for c in non_banners
                )
                if has_num_cell and not has_hdr_cue:
                    break
                if started and not has_hdr_cue:
                    is_wrap_cont = any(
                        (hr_k, int(c["col"])) in consumed_wraps
                        for c in non_banners
                    )
                    if not is_wrap_cont:
                        break
                if not started and not has_hdr_cue:
                    break
                started = True
                for c in non_banners:
                    col_i = int(c["col"])
                    if (hr_k, col_i) in consumed_wraps:
                        continue
                    _, wrap_c = self._lookup_leaf_role_with_wrap(tk_chk, hr_k, c, None)
                    raw_txt = clean(c.get("text"))
                    if wrap_c is not None and wrap_c.get("page") == pg_chk and _is_strict_int(wrap_c.get("row")):
                        raw_txt = raw_txt + clean(wrap_c.get("text"))
                        consumed_wraps.add((int(wrap_c["row"]), col_i))
                    nt = (
                        _strip_cjk_wrap_spaces(
                            unicodedata.normalize("NFKC", raw_txt).translate(self.ctx.trad_to_simp)
                        )
                        .casefold()
                        .replace(" ", "")
                    )
                    if not nt:
                        continue
                    if self._is_project_name_header_text(raw_txt) or self._is_serial_header_text(raw_txt):
                        tier = 0
                    elif self._lookup_leaf_role(raw_txt) is not None:
                        tier = 2
                    else:
                        tier = 1
                    bb_c = _raw_finite_bbox(c)
                    x_key = float(bb_c[0]) if bb_c else float(col_i * 1000)
                    ordered_items.append((tier, col_i, x_key, hr_k, nt))
            ordered_items.sort(key=lambda it: (it[0], it[1], it[2], it[3]))
            return [it[4] for it in ordered_items]

        def _pre_table_pdf_line_hdr_info(
            pg_chk: int,
            top_y_chk: float,
            x0_chk: float,
            x1_chk: float,
        ) -> tuple[bool, list[str]]:
            """Inspect pre-table ``pdf_line``/``pdf_text`` rows above ``top_y_chk`` for non-CIP titles or uncelled column headers."""
            has_bad_non_cip_ln = False
            line_hdr_items: list[tuple[int, float, float, str]] = []
            for r_ln in self.ctx.refs.values():
                if (
                    not isinstance(r_ln, Mapping)
                    or r_ln.get("page") != pg_chk
                    or clean(r_ln.get("kind")) not in ("pdf_line", "pdf_text")
                ):
                    continue
                bb_ln = _raw_finite_bbox(r_ln)
                if not bb_ln:
                    continue
                dy_ln = top_y_chk - bb_ln[3]
                if not (-2.0 <= dy_ln <= 95.0):
                    continue
                if min(bb_ln[2], x1_chk + 24.0) <= max(bb_ln[0], x0_chk - 24.0):
                    continue
                raw_ln = clean(r_ln.get("text"))
                if not raw_ln:
                    continue
                nt_ln = (
                    _strip_cjk_wrap_spaces(
                        unicodedata.normalize("NFKC", raw_ln).translate(self.ctx.trad_to_simp)
                    )
                    .casefold()
                    .replace(" ", "")
                )
                if not nt_ln:
                    continue
                if any(bad_kw in nt_ln for bad_kw in _CIP_NON_CIP_TABLE_HDR_KWS):
                    has_bad_non_cip_ln = True
                    break
                if dy_ln <= 65.0 and self._extract_explicit_unit_scale(raw_ln) is None and not self._is_unit_declaration_text(raw_ln):
                    has_cue_ln = (
                        self._lookup_leaf_role(raw_ln) is not None
                        or self._is_opening_header_text(raw_ln)
                        or self._is_closing_header_text(raw_ln)
                        or self._is_movement_header_text(raw_ln)
                        or self._is_project_name_header_text(raw_ln)
                        or self._is_serial_header_text(raw_ln)
                        or self._is_non_stub_attr_header_text(raw_ln)
                        or bool(_parse_cip_header_dates(raw_ln, clean)[0])
                    )
                    if has_cue_ln:
                        if self._is_project_name_header_text(raw_ln) or self._is_serial_header_text(raw_ln):
                            tier_ln = 0
                        elif self._lookup_leaf_role(raw_ln) is not None:
                            tier_ln = 2
                        else:
                            tier_ln = 1
                        line_hdr_items.append((tier_ln, round(float(bb_ln[0]), 1), round(float(bb_ln[1]), 1), nt_ln))
            if has_bad_non_cip_ln:
                return True, []
            line_hdr_items.sort(key=lambda it: (it[0], it[1], it[2]))
            return False, [it[3] for it in line_hdr_items]

        def _is_in_continuation_start_banner_window(r_cand: Mapping[str, Any]) -> bool:
            """Check a pre-table unit banner on the preceding page where a verified CIP multi-page table began."""
            u_pg = r_cand.get("page")
            if (
                tbl_x_span is None
                or prev_tbl_bottom_y != float("-inf")
                or not _is_strict_int(u_pg)
                or u_pg <= 0
                or not (1 <= (c_pg_self - u_pg) <= 3)
                or clean(r_cand.get("kind")) not in ("pdf_line", "pdf_text")
                or clean(r_cand.get("table_id"))
                or clean(r_cand.get("dom_id"))
            ):
                return False
            bb_l = _raw_finite_bbox(r_cand)
            if not bb_l:
                return False
            cand_unit_sc = self._extract_explicit_unit_scale(r_cand.get("text"))

            # Target table must be the top-most pdf_cell table on c_pg_self.
            cur_tbl_cells = [
                rc_s
                for (tk_s, _), rlist_s in self._cells_by_tkey_row.items()
                if tk_s == c_tkey_self
                for rc_s in rlist_s
                if rc_s.get("page") == c_pg_self
            ]
            cur_tbl_bbs = [b_s for rc_s in cur_tbl_cells if (b_s := _raw_finite_bbox(rc_s))]
            if not cur_tbl_bbs:
                return False
            cur_top_self = min(b_s[1] for b_s in cur_tbl_bbs)
            cur_x0_self = min(b_s[0] for b_s in cur_tbl_bbs)
            cur_x1_self = max(b_s[2] for b_s in cur_tbl_bbs)
            for r_same_pg in self.ctx.refs.values():
                if (
                    not isinstance(r_same_pg, Mapping)
                    or r_same_pg.get("page") != c_pg_self
                    or clean(r_same_pg.get("kind")) != "pdf_cell"
                ):
                    continue
                tk_sp = self._ref_tkey(r_same_pg)
                if tk_sp and tk_sp != c_tkey_self:
                    bb_sp = _raw_finite_bbox(r_same_pg)
                    if bb_sp and bb_sp[3] <= cur_top_self + 1.0:
                        return False

            cols_target = {int(rc_s["col"]) for rc_s in cur_tbl_cells if _is_strict_int(rc_s.get("col"))}
            if len(cols_target) < 2:
                return False
            grid_w_t = max(cols_target) + 1

            norm_hdrs_self = _norm_top_table_hdr_seq(c_tkey_self, c_pg_self)
            bad_line_self, line_hdrs_self = _pre_table_pdf_line_hdr_info(
                c_pg_self,
                cur_top_self,
                cur_x0_self,
                cur_x1_self,
            )
            if bad_line_self:
                return False
            eff_hdrs_self = norm_hdrs_self or line_hdrs_self

            # Group tables on u_pg and check only the bottom-most table on u_pg.
            t_cells_prev: dict[str, list[Mapping[str, Any]]] = {}
            t_boxes_prev: dict[str, list[tuple[float, ...]]] = {}
            for r_p in self.ctx.refs.values():
                if not isinstance(r_p, Mapping) or r_p.get("page") != u_pg or clean(r_p.get("kind")) != "pdf_cell":
                    continue
                tk_p = self._ref_tkey(r_p)
                bb_p = _raw_finite_bbox(r_p)
                if tk_p and bb_p:
                    t_cells_prev.setdefault(tk_p, []).append(r_p)
                    t_boxes_prev.setdefault(tk_p, []).append(bb_p)
            if not t_boxes_prev:
                return False

            for tk_p, bbs_p in t_boxes_prev.items():
                top_p = min(b[1] for b in bbs_p)
                bot_p = max(b[3] for b in bbs_p)
                # tk_p must be the bottom table on u_pg (no lower table starts at or below tk_p).
                if any(
                    min(b_o[1] for b_o in bbs_o) >= bot_p - 1.0 or max(b_o[3] for b_o in bbs_o) > bot_p + 2.0
                    for tk_o, bbs_o in t_boxes_prev.items()
                    if tk_o != tk_p
                ):
                    continue
                x0_p = min(b[0] for b in bbs_p)
                x1_p = max(b[2] for b in bbs_p)
                if min(x1_p, cur_x1_self) - max(x0_p, cur_x0_self) < 0.6 * min(
                    x1_p - x0_p, cur_x1_self - cur_x0_self
                ):
                    continue
                cells_p = t_cells_prev.get(tk_p, ())
                cols_p = {int(rc_p["col"]) for rc_p in cells_p if _is_strict_int(rc_p.get("col"))}
                if len(cols_p) < 2:
                    continue
                grid_w_p = max(cols_p) + 1
                if abs(grid_w_p - grid_w_t) > 1 and abs(len(cols_p) - len(cols_target)) > 1:
                    continue
                norm_hdrs_p = _norm_top_table_hdr_seq(tk_p, u_pg)
                if not norm_hdrs_p:
                    continue
                if any(bad_kw in ht_p for ht_p in norm_hdrs_p for bad_kw in _CIP_NON_CIP_TABLE_HDR_KWS):
                    continue
                has_pos_cip_hdr = (
                    any(self._lookup_leaf_role(ht_p) is not None for ht_p in norm_hdrs_p)
                    or any(self._is_movement_header_text(ht_p) for ht_p in norm_hdrs_p)
                    or any("在建工程" in ht_p or "constructioninprogress" in ht_p for ht_p in norm_hdrs_p)
                    or (
                        any(self._is_project_name_header_text(ht_p) for ht_p in norm_hdrs_p)
                        and any(
                            self._is_opening_header_text(ht_p) or self._is_closing_header_text(ht_p)
                            for ht_p in norm_hdrs_p
                        )
                    )
                )
                if not has_pos_cip_hdr:
                    continue
                bad_line_prev, _ = _pre_table_pdf_line_hdr_info(u_pg, top_p, x0_p, x1_p)
                if bad_line_prev:
                    continue
                if eff_hdrs_self and eff_hdrs_self != norm_hdrs_p:
                    continue

                # Every intermediate page u_pg < pg_mid < c_pg_self must be a single unbroken CIP continuation page.
                mid_chain_ok = True
                for pg_mid in range(u_pg + 1, c_pg_self):
                    mid_t_cells: dict[str, list[Mapping[str, Any]]] = {}
                    mid_t_bbs: dict[str, list[tuple[float, ...]]] = {}
                    for r_m in self.ctx.refs.values():
                        if not isinstance(r_m, Mapping) or r_m.get("page") != pg_mid or clean(r_m.get("kind")) != "pdf_cell":
                            continue
                        tk_m = self._ref_tkey(r_m)
                        bb_m = _raw_finite_bbox(r_m)
                        if tk_m and bb_m:
                            mid_t_cells.setdefault(tk_m, []).append(r_m)
                            mid_t_bbs.setdefault(tk_m, []).append(bb_m)
                    if len(mid_t_bbs) != 1:
                        mid_chain_ok = False
                        break
                    tk_m, bbs_m = next(iter(mid_t_bbs.items()))
                    cells_m = mid_t_cells[tk_m]
                    x0_m = min(b[0] for b in bbs_m)
                    x1_m = max(b[2] for b in bbs_m)
                    top_m = min(b[1] for b in bbs_m)
                    if (x1_m - x0_m) <= 0 or (
                        min(x1_m, cur_x1_self) - max(x0_m, cur_x0_self)
                    ) < 0.6 * min(x1_m - x0_m, cur_x1_self - cur_x0_self):
                        mid_chain_ok = False
                        break
                    cols_m = {int(rc_m["col"]) for rc_m in cells_m if _is_strict_int(rc_m.get("col"))}
                    if len(cols_m) < 2:
                        mid_chain_ok = False
                        break
                    grid_w_m = max(cols_m) + 1
                    if abs(grid_w_m - grid_w_t) > 1 and abs(len(cols_m) - len(cols_target)) > 1:
                        mid_chain_ok = False
                        break
                    bad_line_mid, line_hdrs_mid = _pre_table_pdf_line_hdr_info(pg_mid, top_m, x0_m, x1_m)
                    if bad_line_mid:
                        mid_chain_ok = False
                        break
                    norm_hdrs_m = _norm_top_table_hdr_seq(tk_m, pg_mid)
                    eff_hdrs_m = norm_hdrs_m or line_hdrs_mid
                    if eff_hdrs_m:
                        if eff_hdrs_m != norm_hdrs_p:
                            mid_chain_ok = False
                            break
                    else:
                        min_r_m = min(
                            (int(rc_m["row"]) for rc_m in cells_m if _is_strict_int(rc_m.get("row"))),
                            default=-1,
                        )
                        first_row_m = [rc_m for rc_m in cells_m if rc_m.get("row") == min_r_m]
                        if not any(self._parse_cip_cell_number(rc_m.get("text")) is not None for rc_m in first_row_m):
                            mid_chain_ok = False
                            break
                        if any(
                            bad_kw
                            in _strip_cjk_wrap_spaces(
                                unicodedata.normalize("NFKC", clean(rc_m.get("text"))).translate(self.ctx.trad_to_simp)
                            )
                            .casefold()
                            .replace(" ", "")
                            for rc_m in first_row_m
                            for bad_kw in _CIP_NON_CIP_TABLE_HDR_KWS
                        ):
                            mid_chain_ok = False
                            break
                    # Reject if pg_mid carries a conflicting pre-table unit banner starting a new table.
                    if cand_unit_sc is not None and any(
                        isinstance(r_mu, Mapping)
                        and r_mu.get("page") == pg_mid
                        and clean(r_mu.get("kind")) in ("pdf_line", "pdf_text")
                        and (bb_mu := _raw_finite_bbox(r_mu))
                        and _banner_overlaps_table_window(bb_mu, top_m, (x0_m, x1_m), float("-inf"))
                        and (sc_mu := self._extract_explicit_unit_scale(r_mu.get("text"))) is not None
                        and sc_mu != cand_unit_sc
                        for r_mu in self.ctx.refs.values()
                    ):
                        mid_chain_ok = False
                        break
                if not mid_chain_ok:
                    continue

                prev_bot_p = max(
                    (
                        b_o[3]
                        for tk_o, bbs_o in t_boxes_prev.items()
                        if tk_o != tk_p
                        for b_o in bbs_o
                        if b_o[3] <= top_p + 1.0
                    ),
                    default=float("-inf"),
                )
                if _banner_overlaps_table_window(bb_l, top_p, (x0_p, x1_p), prev_bot_p):
                    return True
            return False

        banner_scales: set[int] = set()
        cont_start_scales: set[int] = set()
        if tbl_top_y is not None and tbl_x_span is not None:
            for r_any in self.ctx.refs.values():
                if not isinstance(r_any, Mapping):
                    continue
                if _is_in_pre_table_banner_window(r_any):
                    sc_p = self._extract_explicit_unit_scale(r_any.get("text"))
                    if sc_p is not None:
                        banner_scales.add(sc_p)
                elif _is_in_continuation_start_banner_window(r_any):
                    sc_cs = self._extract_explicit_unit_scale(r_any.get("text"))
                    if sc_cs is not None:
                        cont_start_scales.add(sc_cs)

        if not in_table_scales and len(banner_scales) > 1:
            return set(), "cip_table_unit_conflict"

        auth_scales = set(in_table_scales) if in_table_scales else set(banner_scales)

        u_rid = clean(f.get("unit_ref_id"))
        if u_rid:
            u_ref = self.ctx.refs.get(u_rid)
            if not isinstance(u_ref, Mapping):
                return set(), "invalid_cip_unit_ref"
            u_kind = clean(u_ref.get("kind"))
            u_tk = self._ref_tkey(u_ref)
            u_dom_tbl = clean(u_ref.get("dom_id")).split(":", 1)[0].split("#", 1)[0]
            u_in_scope = (
                (u_kind in ("pdf_cell", "html_cell", "ixbrl_fact") and bool(u_tk) and u_tk in target_tkey_set)
                or _is_in_pre_table_banner_window(u_ref)
                or _is_in_continuation_start_banner_window(u_ref)
                or (
                    u_kind == "html_text"
                    and c_pg_self == 0
                    and bool(target_tkey_set)
                    and (
                        (bool(u_tk) and u_tk in target_tkey_set)
                        or (bool(u_dom_tbl) and u_dom_tbl in target_tkey_set)
                    )
                )
            )
            sc_u = self._extract_explicit_unit_scale(u_ref.get("text"))
            if not u_in_scope:
                same_pg_cont_unit_ok = (
                    not is_remap
                    and is_unscaled_exact
                    and u_kind in ("pdf_line", "pdf_text")
                    and u_ref.get("page") == c_pg_self
                    and sc_u is not None
                    and not in_table_scales
                    and not banner_scales
                    and cont_start_scales == {sc_u}
                )
                if not same_pg_cont_unit_ok:
                    return set(), "cip_remap_scale_mismatch"
            if sc_u is not None:
                if in_table_scales and sc_u not in in_table_scales:
                    return set(), "cip_remap_scale_mismatch"
                if not in_table_scales:
                    if banner_scales and sc_u not in banner_scales:
                        return set(), "cip_remap_scale_mismatch"
                    auth_scales = {sc_u}

        return auth_scales, ""

    def _verify_printed_or_prescaled_submission(
        self,
        f: Mapping[str, Any],
        cip_ref: Mapping[str, Any],
        *,
        tables: Sequence[str],
        pages: Sequence[int],
        allow_prescaled: bool,
        is_remap: bool,
    ) -> tuple[bool, Decimal, str]:
        """Verify ``f['_value']`` / ``f['_raw_value']`` against ``cip_ref['text']`` and return scale multiplier."""
        clean = self.ctx.clean_text_fn
        orig_printed = self._parse_cip_cell_number(cip_ref.get("text"))
        submitted_val = self.ctx.parse_number_fn(f.get("_value"))
        if orig_printed is None or submitted_val is None:
            return False, Decimal(1), "cip_printed_value_mismatch"
        if f.get("_raw_value") is not None and clean(f.get("_raw_value")) != "":
            raw_parsed = self._parse_cip_cell_number(f.get("_raw_value"))
            if raw_parsed != orig_printed:
                return False, Decimal(1), "cip_printed_value_mismatch"

        _, f_unit_sc = self.ctx.extract_scale_info_fn(f.get("_unit"))
        f_unit_sc = max(1, int(f_unit_sc))
        witnessed, witness_err = self._collect_witnessed_table_scales(
            f,
            cip_ref,
            tables=tables,
            pages=pages,
            is_remap=is_remap,
            is_unscaled_exact=(submitted_val == orig_printed),
        )
        if witness_err:
            return False, Decimal(1), witness_err

        if submitted_val == orig_printed:
            if witnessed and f_unit_sc not in witnessed:
                return False, Decimal(1), "cip_remap_scale_mismatch"
            return True, Decimal(1), ""

        if not allow_prescaled or orig_printed == 0 or (submitted_val > 0) != (orig_printed > 0):
            return False, Decimal(1), "cip_remap_scale_mismatch" if is_remap else "cip_printed_value_mismatch"

        matched_mults: list[int] = []
        for tbl_sc in witnessed:
            if tbl_sc > f_unit_sc and tbl_sc % f_unit_sc == 0:
                mult = tbl_sc // f_unit_sc
                if mult in _CIP_VERIFIED_SCALE_POWERS and submitted_val == orig_printed * Decimal(mult):
                    matched_mults.append(mult)
        if len(matched_mults) == 1:
            return True, Decimal(matched_mults[0]), ""
        return False, Decimal(1), "cip_remap_scale_mismatch" if is_remap else "cip_printed_value_mismatch"

    def _lookup_leaf_role(self, raw_hdr: Any) -> Optional[str]:
        s = self.ctx.clean_text_fn(raw_hdr)
        if not s:
            return None
        if s in _REGIONAL_BALANCE_ROLES:
            return _REGIONAL_BALANCE_ROLES[s]
        simp = s.translate(self.ctx.trad_to_simp).replace(" ", "")
        if simp in _REGIONAL_BALANCE_ROLES:
            return _REGIONAL_BALANCE_ROLES[simp]
        norm_key = simp.casefold().replace(",", "").replace("-", "").replace("_", "")
        direct = _CIP_EXTRA_LEAF_ROLES.get(norm_key)
        if direct is not None:
            return direct
        return _CIP_EXTRA_LEAF_ROLES.get(norm_key.replace(":", "").replace("：", ""))

    def _lookup_leaf_role_with_wrap(
        self,
        hdr_tbl: str,
        leaf_row: int,
        child: Mapping[str, Any],
        max_row_exclusive: Optional[int] = None,
    ) -> tuple[Optional[str], Optional[Mapping[str, Any]]]:
        """Lookup carrying leaf role, joining a 2-line wrapped leaf cell (e.g. ``减值`` + ``准备``)."""
        direct = self._lookup_leaf_role(child.get("text"))
        c_col = child.get("col")
        if _is_strict_int(c_col):
            next_r = leaf_row + 1
            if max_row_exclusive is None or next_r < max_row_exclusive:
                next_band = self._cells_by_tkey_row.get((hdr_tbl, next_r), ())
                if next_band and not any(self._parse_cip_cell_number(nc.get("text")) is not None for nc in next_band):
                    for nc in next_band:
                        if _is_strict_int(nc.get("col")) and nc["col"] == c_col:
                            joined = self.ctx.clean_text_fn(child.get("text")) + self.ctx.clean_text_fn(nc.get("text"))
                            role = self._lookup_leaf_role(joined)
                            if role is not None:
                                return role, nc
        if direct is not None:
            return direct, None
        return None, None

    def _row_has_sparse_micro_cols(
        self,
        hdr_tbl: str,
        leaf_row: int,
        max_row_exclusive: Optional[int] = None,
    ) -> bool:
        """Detect PyMuPDF cell-padding micro-column grids where adjacent leaf columns jump by >= 2."""
        cols = sorted(
            int(ch["col"])
            for ch in self._cells_by_tkey_row.get((hdr_tbl, leaf_row), ())
            if isinstance(ch.get("col"), int)
            and self._lookup_leaf_role_with_wrap(hdr_tbl, leaf_row, ch, max_row_exclusive)[0] is not None
        )
        return len(cols) >= 2 and any((b - a) >= 2 for a, b in zip(cols, cols[1:]))

    def _cells_in_row_band(
        self,
        table: str,
        row: int,
        anchor_box: tuple[float, ...],
        *,
        sha: Any,
        page: int,
    ) -> Sequence[Mapping[str, Any]]:
        """Return cells in ``(table, row)`` excluding cells from lower stacked subtables on the same page."""
        rcells = self._cells_by_tkey_row.get((table, row), ())
        if not rcells or not anchor_box or page <= 0:
            return rcells
        return [
            c_o
            for c_o in rcells
            if not (cb := self._valid_pdf_box(c_o, sha=sha, page=page, table=table))
            or cb[1] <= anchor_box[3] + 12.0
        ]

    def _effective_parent_band(
        self,
        *,
        hdr_tbl: str,
        h_pg: int,
        leaf_row: int,
        children: Sequence[Mapping[str, Any]],
        hb: tuple[float, ...],
        sha: Any,
        is_comparative: bool = False,
    ) -> Sequence[Mapping[str, Any]]:
        """Return ``leaf_row - 1``, stepping over intermediate stub-only rows (``col < min_leaf_col``)."""
        top = self._cells_in_row_band(hdr_tbl, leaf_row - 1, hb, sha=sha, page=h_pg)
        if not top or leaf_row < 2 or not hb:
            return top
        min_leaf_col = min(
            (
                int(ch["col"])
                for ch in children
                if isinstance(ch.get("col"), int)
                and self._lookup_leaf_role_with_wrap(hdr_tbl, leaf_row, ch, None)[0] is not None
            ),
            default=1,
        )
        hdr_tbl_max_col = max(
            (
                int(c.get("col"))
                for r_i in range(0, leaf_row + 1)
                for c in self._cells_in_row_band(hdr_tbl, r_i, hb, sha=sha, page=h_pg)
                if isinstance(c.get("col"), int)
            ),
            default=len(children),
        )
        cur = top
        for pr_i in range(leaf_row - 1, 0, -1):
            if not cur:
                return ()
            non_unit = [c for c in cur if not self._is_unit_declaration_text(c.get("text"))]
            if not non_unit or not all(
                isinstance(c.get("col"), int) and c["col"] < min_leaf_col
                for c in non_unit
            ):
                break
            above = self._cells_in_row_band(hdr_tbl, pr_i - 1, hb, sha=sha, page=h_pg)
            if not above:
                return cur
            has_adj_parent = any(
                not self._is_banner_header_cell(p2, above, hdr_tbl_max_col)
                and (pb2 := self._valid_pdf_box(p2, sha=sha, page=h_pg, table=hdr_tbl))
                and (
                    abs(pb2[3] - hb[1]) <= 1.0
                    if is_comparative
                    else (-1.0 <= (hb[1] - pb2[3]) <= 20.0)
                )
                for p2 in above
            )
            if not has_adj_parent:
                break
            cur = above
        return cur

    def _match_centered_narrow_parent(
        self,
        *,
        hdr_tbl: str,
        h_pg: int,
        leaf_row: int,
        target_col: int,
        hb: tuple[float, ...],
        children: Sequence[Mapping[str, Any]],
        top: Sequence[Mapping[str, Any]],
        max_row_exclusive: Optional[int],
        sha: Any,
    ) -> Optional[tuple[Mapping[str, Any], tuple[float, ...], str]]:
        """Match a narrow centered borderless group label over a contiguous (gross[, allow], net) block."""
        if not hb or not children or not top:
            return None
        leaf_triples: list[tuple[int, str, tuple[float, ...]]] = []
        for ch_t in sorted(
            (c for c in children if isinstance(c.get("col"), int)),
            key=lambda c: int(c["col"]),
        ):
            r_t, w_nc = self._lookup_leaf_role_with_wrap(hdr_tbl, leaf_row, ch_t, max_row_exclusive)
            cb_t = self._valid_pdf_box(ch_t, sha=sha, page=h_pg, table=hdr_tbl)
            if r_t and cb_t:
                if w_nc is not None:
                    wb = self._valid_pdf_box(w_nc, sha=sha, page=h_pg, table=hdr_tbl)
                    if wb:
                        cb_t = (min(cb_t[0], wb[0]), min(cb_t[1], wb[1]), max(cb_t[2], wb[2]), max(cb_t[3], wb[3]))
                leaf_triples.append((int(ch_t["col"]), r_t, cb_t))

        blocks: list[tuple[set[int], float, float]] = []
        gi = 0
        while gi < len(leaf_triples):
            if (
                gi + 2 < len(leaf_triples)
                and [leaf_triples[gi][1], leaf_triples[gi + 1][1], leaf_triples[gi + 2][1]]
                == ["gross_carrying_amount", "impairment_allowance", "net_carrying_amount"]
            ):
                grp_slice = leaf_triples[gi : gi + 3]
                gi += 3
            elif (
                gi + 1 < len(leaf_triples)
                and [leaf_triples[gi][1], leaf_triples[gi + 1][1]]
                == ["gross_carrying_amount", "net_carrying_amount"]
            ):
                grp_slice = leaf_triples[gi : gi + 2]
                gi += 2
            else:
                return None
            if any(a_b[2] > b_b[0] + 0.5 for (_, _, a_b), (_, _, b_b) in zip(grp_slice, grp_slice[1:])):
                return None
            blocks.append(({c_i for c_i, _, _ in grp_slice}, grp_slice[0][2][0], grp_slice[-1][2][2]))

        for grp_cols, blk_left, blk_right in blocks:
            if target_col not in grp_cols:
                continue
            blk_w = blk_right - blk_left
            if blk_w <= 0:
                return None
            overlapping_prs: list[tuple[Mapping[str, Any], tuple[float, ...], str]] = []
            centered_prs: list[tuple[Mapping[str, Any], tuple[float, ...], str]] = []
            for pr in top:
                pb = self._valid_pdf_box(pr, sha=sha, page=h_pg, table=hdr_tbl)
                if not pb or not (-1.0 <= (hb[1] - pb[3]) <= 20.0):
                    continue
                if pb[2] > blk_left and pb[0] < blk_right:
                    ptxt_c = self.ctx.clean_text_fn(pr.get("text"))
                    overlapping_prs.append((pr, pb, ptxt_c))
                    pb_w = pb[2] - pb[0]
                    pb_mid = 0.5 * (pb[0] + pb[2])
                    if (
                        pb_w > 0
                        and blk_w >= 1.8 * pb_w
                        and blk_left - 2.0 <= pb[0]
                        and pb[2] <= blk_right + 2.0
                        and blk_left < pb_mid < blk_right
                    ):
                        centered_prs.append((pr, (blk_left, pb[1], blk_right, pb[3]), ptxt_c))
            if len(overlapping_prs) == 1 and len(centered_prs) == 1:
                return centered_prs[0]
            return None
        return None

    def _is_movement_header_text(self, raw_hdr: Any) -> bool:
        norm = self.ctx.clean_text_fn(raw_hdr).translate(self.ctx.trad_to_simp).casefold().replace(" ", "")
        return bool(norm) and any(kw in norm for kw in _CIP_MOVEMENT_HDR_KWS)

    def _is_serial_header_text(self, raw_hdr: Any) -> bool:
        norm = self.ctx.clean_text_fn(raw_hdr).translate(self.ctx.trad_to_simp).casefold().replace(" ", "")
        return norm in _CIP_SERIAL_COL_HDR_KWS

    def _is_project_name_header_text(self, raw_hdr: Any) -> bool:
        norm = self.ctx.clean_text_fn(raw_hdr).translate(self.ctx.trad_to_simp).casefold().replace(" ", "")
        return norm in _CIP_PROJECT_NAME_HDR_KWS

    def _is_non_stub_attr_header_text(self, raw_hdr: Any) -> bool:
        norm = self.ctx.clean_text_fn(raw_hdr).translate(self.ctx.trad_to_simp).casefold().replace(" ", "")
        return bool(norm) and any(kw in norm for kw in _CIP_NON_STUB_ATTR_HDR_KWS)

    def _is_unit_declaration_text(self, raw_txt: Any) -> bool:
        low = (
            unicodedata.normalize("NFKC", self.ctx.clean_text_fn(raw_txt))
            .translate(self.ctx.trad_to_simp)
            .casefold()
            .replace(" ", "")
        )
        if not low:
            return False
        return low.startswith(_CIP_UNIT_BANNER_PREFIXES) or low in _CIP_UNIT_BANNER_EXACT

    def _table_has_restatement_cue(self, table: str, before_row: int) -> bool:
        for r_i in range(0, max(0, before_row)):
            for cell in self._cells_by_tkey_row.get((table, r_i), ()):
                norm = (
                    unicodedata.normalize("NFKC", self.ctx.clean_text_fn(cell.get("text")))
                    .translate(self.ctx.trad_to_simp)
                    .casefold()
                    .replace(" ", "")
                )
                if norm and any(cue in norm for cue in _CIP_RESTATEMENT_CUES):
                    return True
        return False

    def _valid_pdf_box(self, r: Mapping[str, Any], *, sha: Any, page: int, table: str) -> tuple[float, ...]:
        if (
            r.get("kind") == "pdf_cell"
            and (not sha or r.get("source_sha256") == sha)
            and r.get("page") == page
            and self._ref_tkey(r) == table
            and all(type(r.get(k)) is int for k in ("page", "row", "col"))
        ):
            return _raw_finite_bbox(r)
        return ()

    def _table_header_row_indices(
        self,
        table: str,
        before_row: int,
        *,
        sha: Any = None,
        page: Optional[int] = None,
        before_y0: Optional[float] = None,
    ) -> list[int]:
        """Locate contiguous non-data header rows above the data section of ``table``."""
        if not table or before_row <= 0:
            return []
        hdr_rows: list[int] = []
        reached_headers = False
        for r_i in range(before_row - 1, -1, -1):
            rcells_raw = self._cells_by_tkey_row.get((table, r_i), ())
            if before_y0 is not None and isinstance(page, int) and page > 0:
                rcells: Sequence[Mapping[str, Any]] = [
                    c_o
                    for c_o in rcells_raw
                    if not (cb_o := self._valid_pdf_box(c_o, sha=sha, page=page, table=table))
                    or cb_o[1] <= before_y0 + 1.5
                ]
            else:
                rcells = rcells_raw
            if not rcells:
                if reached_headers:
                    break
                continue
            num_cells = 0
            for c_obj in rcells:
                txt_c = self.ctx.clean_text_fn(c_obj.get("text"))
                if not txt_c:
                    continue
                dts_c, _, _ = _parse_cip_header_dates(txt_c, self.ctx.clean_text_fn)
                if dts_c:
                    continue
                if self._parse_cip_cell_number(txt_c) is not None or all(ch in "-–—" for ch in txt_c):
                    num_cells += 1
            if not reached_headers and num_cells >= 1 and not any(
                self._lookup_leaf_role(c.get("text")) is not None
                or self._is_movement_header_text(c.get("text"))
                or self._is_opening_header_text(c.get("text"))
                or self._is_closing_header_text(c.get("text"))
                for c in rcells
            ):
                continue
            reached_headers = True
            hdr_rows.append(r_i)
        hdr_rows.sort()
        return hdr_rows

    def _is_banner_header_cell(
        self,
        hc: Mapping[str, Any],
        band_cells: Sequence[Mapping[str, Any]],
        table_max_col: int,
    ) -> bool:
        """Identify full-table title or unit banner rows (1-cell or 2-cell title+unit banners)."""
        txt = self.ctx.clean_text_fn(hc.get("text"))
        if self._is_project_name_header_text(txt) or self._is_serial_header_text(txt):
            return False
        if len(band_cells) == 1 and hc.get("col") == 0 and table_max_col >= 2:
            return True
        if self._is_unit_declaration_text(txt):
            return True
        low = txt.translate(self.ctx.trad_to_simp).casefold()
        if hc.get("col") == 0 and ("在建工程情况" in low or "本期变动情况" in low):
            return True
        if (
            len(band_cells) == 2
            and table_max_col >= 3
            and any(c.get("col") == 0 for c in band_cells)
            and any(self._is_unit_declaration_text(c.get("text")) for c in band_cells)
        ):
            return True
        return False

    def _resolve_child_leaf_under_spanning_parent(
        self,
        parent_h: Mapping[str, Any],
        *,
        hdr_table: str,
        hdr_page: int,
        target_col: int,
        max_row_exclusive: Optional[int],
        sha: Any,
        data_box: tuple[float, ...],
    ) -> Optional[Mapping[str, Any]]:
        """Resolve child leaf header below a spanning parent group header."""
        p_row = parent_h.get("row")
        if not isinstance(p_row, int) or p_row < 0:
            return None
        pb = self._valid_pdf_box(parent_h, sha=sha, page=hdr_page, table=hdr_table)
        cand_rows = [p_row + 1]
        r_plus_1 = self._cells_by_tkey_row.get((hdr_table, p_row + 1), ())
        if r_plus_1 and all(isinstance(c.get("col"), int) and c["col"] == 0 for c in r_plus_1):
            cand_rows.append(p_row + 2)
        for leaf_r in cand_rows:
            if max_row_exclusive is not None and leaf_r >= max_row_exclusive:
                continue
            sparse_mc = self._row_has_sparse_micro_cols(hdr_table, leaf_r, max_row_exclusive)
            pad_x = 6.5 if sparse_mc else 0.5
            if pb and data_box and not (pb[0] - pad_x <= data_box[0] and data_box[2] <= pb[2] + pad_x):
                continue
            matches: list[Mapping[str, Any]] = []
            for ch in self._cells_by_tkey_row.get((hdr_table, leaf_r), ()):
                ch_col = ch.get("col")
                if not isinstance(ch_col, int):
                    continue
                role_ch, _ = self._lookup_leaf_role_with_wrap(hdr_table, leaf_r, ch, max_row_exclusive)
                if role_ch is None:
                    continue
                col_ok = (ch_col == target_col) or (sparse_mc and abs(ch_col - target_col) <= 1)
                if not col_ok:
                    continue
                if pb:
                    cb = self._valid_pdf_box(ch, sha=sha, page=hdr_page, table=hdr_table)
                    if not cb or not (pb[0] - pad_x <= cb[0] and cb[2] <= pb[2] + pad_x):
                        continue
                    if data_box and not _x_intervals_overlap(
                        data_box,
                        cb,
                        min_ratio=(0.8 if sparse_mc and ch_col != target_col else 0.5),
                    ):
                        continue
                matches.append(ch)
            if len(matches) == 1:
                return matches[0]
        return None

    def _find_enclosing_pdf_cell_on_page(
        self,
        line_ref: Mapping[str, Any],
        *,
        page: int,
        sha: Any,
        max_row_exclusive: Optional[int] = None,
        expected_table: Optional[str] = None,
    ) -> Optional[Mapping[str, Any]]:
        lb = _raw_finite_bbox(line_ref)
        if not lb:
            return None
        cands: list[Mapping[str, Any]] = []
        for r_o in self.ctx.refs.values():
            if not isinstance(r_o, Mapping) or r_o.get("kind") != "pdf_cell" or r_o.get("page") != page:
                continue
            if sha and r_o.get("source_sha256") and r_o.get("source_sha256") != sha:
                continue
            tk = self._ref_tkey(r_o)
            if expected_table and tk != expected_table:
                continue
            rw = r_o.get("row")
            if not isinstance(rw, int) or rw < 0 or (max_row_exclusive is not None and rw >= max_row_exclusive):
                continue
            cb = self._valid_pdf_box(r_o, sha=sha, page=page, table=tk)
            if not cb:
                continue
            if (
                cb[0] - 2.0 <= lb[0]
                and lb[2] <= cb[2] + 2.0
                and cb[1] - 2.0 <= lb[1]
                and lb[3] <= cb[3] + 2.0
            ):
                cands.append(r_o)
        return cands[0] if len(cands) == 1 else None

    def _resolve_sibling_closing_leaf_in_same_group(
        self,
        cited_h: Mapping[str, Any],
        *,
        hdr_table: str,
        hdr_page: int,
        target_col: int,
        max_row_exclusive: Optional[int],
        sha: Any,
        data_box: tuple[float, ...],
        expected_closing_date: str,
    ) -> Optional[Mapping[str, Any]]:
        """Resolve ``actual_leaf`` at ``target_col`` when ``cited_h`` is its gross/net sibling in the same closing group."""
        leaf_row = cited_h.get("row")
        cited_col = cited_h.get("col")
        if (
            not data_box
            or not isinstance(leaf_row, int)
            or leaf_row < 1
            or not isinstance(cited_col, int)
            or cited_col == target_col
            or (max_row_exclusive is not None and leaf_row >= max_row_exclusive)
        ):
            return None
        cited_role, _ = self._lookup_leaf_role_with_wrap(hdr_table, leaf_row, cited_h, max_row_exclusive)
        if cited_role not in {"gross_carrying_amount", "net_carrying_amount"}:
            return None
        hb_cited = self._valid_pdf_box(cited_h, sha=sha, page=hdr_page, table=hdr_table)
        if not hb_cited:
            return None
        if max_row_exclusive is not None and hb_cited[3] > data_box[1] + 1.5:
            return None

        children = self._cells_in_row_band(hdr_table, leaf_row, hb_cited, sha=sha, page=hdr_page)
        if not children or len({c.get("col") for c in children}) != len(children):
            return None
        sparse_mc = self._row_has_sparse_micro_cols(hdr_table, leaf_row, max_row_exclusive)
        pad_p = 6.5 if sparse_mc else 0.5

        actual_cands: list[tuple[Mapping[str, Any], tuple[float, ...]]] = []
        for ch in children:
            ch_col = ch.get("col")
            if not isinstance(ch_col, int) or ch_col == cited_col:
                continue
            col_ok = (ch_col == target_col) or (sparse_mc and abs(ch_col - target_col) <= 1)
            if not col_ok:
                continue
            role_ch, _ = self._lookup_leaf_role_with_wrap(hdr_table, leaf_row, ch, max_row_exclusive)
            if role_ch not in {"gross_carrying_amount", "net_carrying_amount"} or role_ch == cited_role:
                continue
            hb_ch = self._valid_pdf_box(ch, sha=sha, page=hdr_page, table=hdr_table)
            if (
                not hb_ch
                or abs(hb_ch[1] - hb_cited[1]) > 2.5
                or abs(hb_ch[3] - hb_cited[3]) > 2.5
                or not _x_intervals_overlap(
                    data_box,
                    hb_ch,
                    min_ratio=(0.8 if sparse_mc and ch_col != target_col else 0.5),
                    pad=(0.5 if sparse_mc else 0.0),
                )
            ):
                continue
            actual_cands.append((ch, hb_ch))
        if len(actual_cands) != 1:
            return None
        actual_leaf, hb_actual = actual_cands[0]

        top = self._effective_parent_band(
            hdr_tbl=hdr_table,
            h_pg=hdr_page,
            leaf_row=leaf_row,
            children=children,
            hb=hb_actual,
            sha=sha,
            is_comparative=False,
        )
        if not top or len({r.get("col") for r in top}) != len(top):
            return None

        def _governing_parent(leaf_cell: Mapping[str, Any], leaf_box: tuple[float, ...]) -> Optional[Mapping[str, Any]]:
            direct: list[Mapping[str, Any]] = []
            for pr in top:
                pb = self._valid_pdf_box(pr, sha=sha, page=hdr_page, table=hdr_table)
                if (
                    pb
                    and pb[0] - pad_p <= leaf_box[0]
                    and leaf_box[2] <= pb[2] + pad_p
                    and -1.0 <= (leaf_box[1] - pb[3]) <= 20.0
                ):
                    direct.append(pr)
            if len(direct) == 1:
                return direct[0]
            if not direct and isinstance(leaf_cell.get("col"), int):
                narrow = self._match_centered_narrow_parent(
                    hdr_tbl=hdr_table,
                    h_pg=hdr_page,
                    leaf_row=leaf_row,
                    target_col=int(leaf_cell["col"]),
                    hb=leaf_box,
                    children=children,
                    top=top,
                    max_row_exclusive=max_row_exclusive,
                    sha=sha,
                )
                if narrow is not None:
                    return narrow[0]
            return None

        p_cited = _governing_parent(cited_h, hb_cited)
        p_actual = _governing_parent(actual_leaf, hb_actual)
        if p_cited is None or p_cited is not p_actual:
            return None

        title = self.ctx.clean_text_fn(p_actual.get("text"))
        if self._is_opening_header_text(title):
            return None
        is_close_t = self._is_closing_header_text(title)
        eff_p_date, p_date_err = _resolve_header_effective_date(
            title,
            self.ctx.clean_text_fn,
            allow_range_end=True,
            reject_extra_digits=True,
        )
        if p_date_err:
            return None
        if eff_p_date is not None and expected_closing_date and eff_p_date != expected_closing_date:
            return None
        if not is_close_t and not (eff_p_date is not None and expected_closing_date and eff_p_date == expected_closing_date):
            return None
        return actual_leaf

    def _resolve_cip_header_context(
        self,
        cip_ref: Mapping[str, Any],
        c_tkey: str,
        h_ref_cip: Optional[Mapping[str, Any]],
        *,
        allow_continuation: bool,
        allow_closing_sibling_leaf: bool = False,
        expected_closing_date: str = "",
    ) -> tuple[Optional[Mapping[str, Any]], str, int, bool, str]:
        """Validate and resolve ``h_ref_cip`` (including spanning parent & multi-page continuation headers).

        Returns ``(eff_leaf_h_ref, hdr_table, hdr_page, is_pdf_line_continuation_verified, precheck_err)``.
        """
        c_pg, c_row, c_col = cip_ref["page"], cip_ref["row"], cip_ref["col"]
        if not isinstance(h_ref_cip, Mapping):
            return None, c_tkey, c_pg, False, ""

        sha = cip_ref.get("source_sha256")
        h_sha = h_ref_cip.get("source_sha256")
        if sha and h_sha and sha != h_sha:
            return None, c_tkey, c_pg, False, "invalid_cip_cell_or_header_geometry"
        c_doc = self.ctx.clean_text_fn(cip_ref.get("document_uid"))
        h_doc = self.ctx.clean_text_fn(h_ref_cip.get("document_uid"))
        if c_doc and h_doc and c_doc != h_doc:
            return None, c_tkey, c_pg, False, "invalid_cip_cell_or_header_geometry"

        h_pg = h_ref_cip.get("page")
        h_kind = self.ctx.clean_text_fn(h_ref_cip.get("kind"))
        data_box = self._valid_pdf_box(cip_ref, sha=sha, page=c_pg, table=c_tkey)

        # 1. Same-page header reference
        if h_pg == c_pg:
            cand_h: Optional[Mapping[str, Any]] = h_ref_cip
            if h_kind == "pdf_line" and allow_continuation:
                cand_h = self._find_enclosing_pdf_cell_on_page(
                    h_ref_cip,
                    page=c_pg,
                    sha=sha,
                    max_row_exclusive=c_row,
                    expected_table=c_tkey,
                )
                if cand_h is None and data_box:
                    cand_h = self._find_enclosing_pdf_cell_on_page(
                        h_ref_cip,
                        page=c_pg,
                        sha=sha,
                    )
            if (
                allow_continuation
                and data_box
                and cand_h is not None
                and self.ctx.clean_text_fn(cand_h.get("kind")) == "pdf_cell"
                and isinstance(cand_h.get("row"), int)
                and cand_h["row"] >= 0
                and isinstance(cand_h.get("col"), int)
            ):
                hdr_tk_sp = self._ref_tkey(cand_h)
                if (
                    hdr_tk_sp
                    and hdr_tk_sp != c_tkey
                    and not self._table_header_row_indices(
                        c_tkey,
                        c_row,
                        sha=sha,
                        page=c_pg,
                        before_y0=data_box[1],
                    )
                ):
                    hb_sp = self._valid_pdf_box(cand_h, sha=sha, page=c_pg, table=hdr_tk_sp)
                    if (
                        hb_sp
                        and hb_sp[3] <= data_box[1] + 1.5
                        and self._lookup_leaf_role(cand_h.get("text")) is not None
                        and _x_intervals_overlap(data_box, hb_sp, min_ratio=0.6, pad=0.5)
                    ):
                        return cand_h, hdr_tk_sp, c_pg, False, ""
            if (
                cand_h is None
                or self.ctx.clean_text_fn(cand_h.get("kind")) != "pdf_cell"
                or self._ref_tkey(cand_h) != c_tkey
                or not isinstance(cand_h.get("row"), int)
                or cand_h["row"] < 0
                or cand_h["row"] >= c_row
                or not isinstance(cand_h.get("col"), int)
            ):
                return None, c_tkey, c_pg, False, "misaligned_cip_leaf_header"

            cand_role = self._lookup_leaf_role(cand_h.get("text"))
            if cand_h["col"] == c_col:
                if cand_role is None:
                    child_h = self._resolve_child_leaf_under_spanning_parent(
                        cand_h,
                        hdr_table=c_tkey,
                        hdr_page=c_pg,
                        target_col=c_col,
                        max_row_exclusive=c_row,
                        sha=sha,
                        data_box=data_box,
                    )
                    if child_h is not None:
                        return child_h, c_tkey, c_pg, False, ""
                return cand_h, c_tkey, c_pg, False, ""

            if cand_role is not None and abs(cand_h["col"] - c_col) == 1 and data_box:
                if self._row_has_sparse_micro_cols(c_tkey, cand_h["row"], c_row):
                    hb_cand = self._valid_pdf_box(cand_h, sha=sha, page=c_pg, table=c_tkey)
                    if hb_cand and _x_intervals_overlap(data_box, hb_cand, min_ratio=0.8, pad=0.5):
                        return cand_h, c_tkey, c_pg, False, ""

            if cand_role is None and data_box:
                can_span = allow_continuation or self._row_has_sparse_micro_cols(c_tkey, cand_h["row"] + 1, c_row)
                if can_span:
                    child_h = self._resolve_child_leaf_under_spanning_parent(
                        cand_h,
                        hdr_table=c_tkey,
                        hdr_page=c_pg,
                        target_col=c_col,
                        max_row_exclusive=c_row,
                        sha=sha,
                        data_box=data_box,
                    )
                    if child_h is not None:
                        return child_h, c_tkey, c_pg, False, ""
            if allow_closing_sibling_leaf and cand_role in {"gross_carrying_amount", "net_carrying_amount"} and data_box:
                sib_h = self._resolve_sibling_closing_leaf_in_same_group(
                    cand_h,
                    hdr_table=c_tkey,
                    hdr_page=c_pg,
                    target_col=c_col,
                    max_row_exclusive=c_row,
                    sha=sha,
                    data_box=data_box,
                    expected_closing_date=expected_closing_date,
                )
                if sib_h is not None:
                    return sib_h, c_tkey, c_pg, False, ""
            return None, c_tkey, c_pg, False, "misaligned_cip_leaf_header"

        # 2. Multi-page continuation table (P_hdr < P <= P_hdr + 3, with no header rows above c_row on P)
        if (
            allow_continuation
            and isinstance(h_pg, int)
            and 1 <= (c_pg - h_pg) <= 3
            and data_box
            and not self._table_header_row_indices(c_tkey, c_row, sha=sha, page=c_pg, before_y0=data_box[1])
        ):
            cand_cont: Optional[Mapping[str, Any]] = h_ref_cip if h_kind == "pdf_cell" else None
            if h_kind == "pdf_line":
                cand_cont = self._find_enclosing_pdf_cell_on_page(h_ref_cip, page=h_pg, sha=sha)
            if (
                cand_cont is not None
                and self.ctx.clean_text_fn(cand_cont.get("kind")) == "pdf_cell"
                and isinstance(cand_cont.get("row"), int)
                and cand_cont["row"] >= 0
                and isinstance(cand_cont.get("col"), int)
            ):
                hdr_tk = self._ref_tkey(cand_cont)
                hb_cont = self._valid_pdf_box(cand_cont, sha=sha, page=h_pg, table=hdr_tk) if hdr_tk else ()
                if hdr_tk and hb_cont:
                    c_role = self._lookup_leaf_role(cand_cont.get("text"))
                    if cand_cont["col"] == c_col and c_role is not None and _x_intervals_overlap(data_box, hb_cont):
                        return cand_cont, hdr_tk, h_pg, False, ""
                    if c_role is None:
                        child_h = self._resolve_child_leaf_under_spanning_parent(
                            cand_cont,
                            hdr_table=hdr_tk,
                            hdr_page=h_pg,
                            target_col=c_col,
                            max_row_exclusive=None,
                            sha=sha,
                            data_box=data_box,
                        )
                        if child_h is not None:
                            return child_h, hdr_tk, h_pg, False, ""
                    elif allow_closing_sibling_leaf and c_role in {"gross_carrying_amount", "net_carrying_amount"}:
                        sib_cont = self._resolve_sibling_closing_leaf_in_same_group(
                            cand_cont,
                            hdr_table=hdr_tk,
                            hdr_page=h_pg,
                            target_col=c_col,
                            max_row_exclusive=None,
                            sha=sha,
                            data_box=data_box,
                            expected_closing_date=expected_closing_date,
                        )
                        if sib_cont is not None:
                            return sib_cont, hdr_tk, h_pg, False, ""

            if h_kind == "pdf_line":
                has_any_cell_on_h_pg = any(
                    isinstance(r_o, Mapping) and r_o.get("kind") == "pdf_cell" and r_o.get("page") == h_pg
                    for r_o in self.ctx.refs.values()
                )
                hl_b = _raw_finite_bbox(h_ref_cip)
                line_role = self._lookup_leaf_role(h_ref_cip.get("text"))
                if (
                    not has_any_cell_on_h_pg
                    and hl_b
                    and line_role == "net_carrying_amount"
                    and data_box[0] - 2.0 <= hl_b[0]
                    and hl_b[2] <= data_box[2] + 2.0
                ):
                    exp_yr_l = (
                        int(expected_closing_date[:4])
                        if expected_closing_date and _is_valid_iso_calendar_date(expected_closing_date)
                        else None
                    )
                    line_conflict = False
                    has_pos_closing_line = False
                    htxt_self = self.ctx.clean_text_fn(h_ref_cip.get("text"))
                    if self._is_opening_header_text(htxt_self):
                        line_conflict = True
                    eff_ds, err_ds = _resolve_header_effective_date(
                        htxt_self,
                        self.ctx.clean_text_fn,
                        allow_range_end=False,
                        reject_extra_digits=True,
                    )
                    if err_ds or (eff_ds is not None and (not expected_closing_date or eff_ds != expected_closing_date)):
                        line_conflict = True
                    yrs_ds = _extract_standalone_header_years(htxt_self, self.ctx.clean_text_fn)
                    if yrs_ds and (exp_yr_l is None or any(y != exp_yr_l for y in yrs_ds)):
                        line_conflict = True
                    if self._is_closing_header_text(htxt_self) or (
                        eff_ds is not None and expected_closing_date and eff_ds == expected_closing_date
                    ):
                        has_pos_closing_line = True

                    # Derive [grp_x0, grp_x1] strictly from the contiguous (gross[, allow], net) carrying block on h_pg.
                    same_band_leaves: list[tuple[tuple[float, ...], str, Mapping[str, Any]]] = []
                    for r_o in self.ctx.refs.values():
                        if not isinstance(r_o, Mapping) or r_o.get("page") != h_pg:
                            continue
                        if self.ctx.clean_text_fn(r_o.get("kind")) not in ("pdf_line", "pdf_text"):
                            continue
                        if sha and r_o.get("source_sha256") and r_o.get("source_sha256") != sha:
                            continue
                        bb_o = _raw_finite_bbox(r_o)
                        role_o = self._lookup_leaf_role(r_o.get("text"))
                        if bb_o and role_o is not None and abs(bb_o[1] - hl_b[1]) <= 4.5:
                            same_band_leaves.append((bb_o, role_o, r_o))
                    same_band_leaves.sort(key=lambda it: it[0][0])

                    grp_bounds: Optional[tuple[float, float]] = None
                    if len(same_band_leaves) <= 1:
                        grp_bounds = (min(hl_b[0], data_box[0]), max(hl_b[2], data_box[2]))
                    else:
                        blocks_hl: list[list[tuple[tuple[float, ...], str, Mapping[str, Any]]]] = []
                        bi_h = 0
                        blocks_valid = True
                        while bi_h < len(same_band_leaves):
                            c3_h = same_band_leaves[bi_h : bi_h + 3]
                            c2_h = same_band_leaves[bi_h : bi_h + 2]
                            if len(c3_h) == 3 and [x[1] for x in c3_h] == [
                                "gross_carrying_amount",
                                "impairment_allowance",
                                "net_carrying_amount",
                            ]:
                                blocks_hl.append(c3_h)
                                bi_h += 3
                            elif len(c2_h) == 2 and [x[1] for x in c2_h] == [
                                "gross_carrying_amount",
                                "net_carrying_amount",
                            ]:
                                blocks_hl.append(c2_h)
                                bi_h += 2
                            else:
                                blocks_valid = False
                                break
                        if blocks_valid:
                            for blk_h in blocks_hl:
                                if any(
                                    r_item is h_ref_cip
                                    or (
                                        abs(b_item[0] - hl_b[0]) <= 1.0
                                        and abs(b_item[2] - hl_b[2]) <= 1.0
                                    )
                                    for b_item, _, r_item in blk_h
                                ):
                                    grp_bounds = (
                                        min(blk_h[0][0][0], data_box[0] if len(blocks_hl) == 1 else blk_h[0][0][0]),
                                        max(blk_h[-1][0][2], data_box[2]),
                                    )
                                    break

                    if grp_bounds is None:
                        line_conflict = True
                    else:
                        x_min_chk = grp_bounds[0] - 8.0
                        x_max_chk = grp_bounds[1] + 8.0
                        gov_parent_txts: list[str] = []
                        for r_o in self.ctx.refs.values():
                            if not isinstance(r_o, Mapping) or r_o is h_ref_cip or r_o.get("page") != h_pg:
                                continue
                            if self.ctx.clean_text_fn(r_o.get("kind")) not in ("pdf_line", "pdf_text"):
                                continue
                            if sha and r_o.get("source_sha256") and r_o.get("source_sha256") != sha:
                                continue
                            pb_l = _raw_finite_bbox(r_o)
                            if not pb_l or not (-2.0 <= (hl_b[1] - pb_l[3]) <= 45.0):
                                continue
                            ptxt_l = self.ctx.clean_text_fn(r_o.get("text"))
                            if (
                                not ptxt_l
                                or self._is_unit_declaration_text(ptxt_l)
                                or self._is_project_name_header_text(ptxt_l)
                                or self._is_serial_header_text(ptxt_l)
                                or self._lookup_leaf_role(ptxt_l) is not None
                            ):
                                continue
                            if pb_l[2] > x_min_chk and pb_l[0] < x_max_chk:
                                gov_parent_txts.append(ptxt_l)

                        for ptxt_l in gov_parent_txts:
                            if self._is_opening_header_text(ptxt_l):
                                line_conflict = True
                                break
                            eff_dl, err_dl = _resolve_header_effective_date(
                                ptxt_l,
                                self.ctx.clean_text_fn,
                                allow_range_end=False,
                                reject_extra_digits=True,
                            )
                            if err_dl or (eff_dl is not None and (not expected_closing_date or eff_dl != expected_closing_date)):
                                line_conflict = True
                                break
                            yrs_dl = _extract_standalone_header_years(ptxt_l, self.ctx.clean_text_fn)
                            if yrs_dl and (exp_yr_l is None or any(y != exp_yr_l for y in yrs_dl)):
                                line_conflict = True
                                break
                            if self._is_closing_header_text(ptxt_l) or (
                                eff_dl is not None and expected_closing_date and eff_dl == expected_closing_date
                            ):
                                has_pos_closing_line = True
                    if not line_conflict and has_pos_closing_line:
                        return h_ref_cip, "", h_pg, True, ""

        return None, c_tkey, c_pg, False, "misaligned_cip_leaf_header"

    def _governing_cip_column_headers(
        self,
        cell: Mapping[str, Any],
        table: str,
        h_ref: Optional[Mapping[str, Any]],
        *,
        hdr_table: Optional[str] = None,
        hdr_page: Optional[int] = None,
    ) -> list[str]:
        """Collect column headers governing ``cell`` without mixing table-wide banners."""
        c_pg, c_row, c_col = cell["page"], cell["row"], cell["col"]
        eff_hdr_tbl = hdr_table or table
        eff_hdr_pg = hdr_page if hdr_page is not None else c_pg
        sha = cell.get("source_sha256")
        cell_box = self._valid_pdf_box(cell, sha=sha, page=c_pg, table=table)
        hdr_rows = self._table_header_row_indices(
            table,
            c_row,
            sha=sha,
            page=c_pg,
            before_y0=(cell_box[1] if cell_box else None),
        )
        row_cells_all = self._cells_in_row_band(table, c_row, cell_box, sha=sha, page=c_pg)
        table_max_col = max(
            (
                int(c.get("col"))
                for r_i in (*hdr_rows, c_row)
                for c in self._cells_in_row_band(table, r_i, cell_box, sha=sha, page=c_pg)
                if isinstance(c.get("col"), int)
            ),
            default=len(row_cells_all),
        )
        parts: list[str] = []
        if (
            isinstance(h_ref, Mapping)
            and eff_hdr_tbl
            and self._ref_tkey(h_ref) == eff_hdr_tbl
            and isinstance(h_ref.get("row"), int)
            and (eff_hdr_tbl != table or h_ref["row"] < c_row)
        ):
            leaf_r = h_ref["row"]
            hb = self._valid_pdf_box(h_ref, sha=sha, page=eff_hdr_pg, table=eff_hdr_tbl)
            hdr_tbl_max_col = max(
                (
                    int(c.get("col"))
                    for r_i in range(0, leaf_r + 1)
                    for c in self._cells_in_row_band(eff_hdr_tbl, r_i, hb, sha=sha, page=eff_hdr_pg)
                    if isinstance(c.get("col"), int)
                ),
                default=table_max_col,
            )
            if hb and leaf_r >= 1:
                leaf_band = self._cells_in_row_band(eff_hdr_tbl, leaf_r, hb, sha=sha, page=eff_hdr_pg)
                sparse_mc_g = self._row_has_sparse_micro_cols(eff_hdr_tbl, leaf_r, None)
                pad_g = 6.5 if sparse_mc_g else 0.5
                parent_band = self._effective_parent_band(
                    hdr_tbl=eff_hdr_tbl,
                    h_pg=eff_hdr_pg,
                    leaf_row=leaf_r,
                    children=leaf_band,
                    hb=hb,
                    sha=sha,
                    is_comparative=False,
                )
                matched_parent_txts: list[str] = []
                for pc in parent_band:
                    if self._is_banner_header_cell(pc, parent_band, hdr_tbl_max_col):
                        continue
                    pb = self._valid_pdf_box(pc, sha=sha, page=eff_hdr_pg, table=eff_hdr_tbl)
                    if (
                        pb
                        and pb[0] - pad_g <= hb[0]
                        and hb[2] <= pb[2] + pad_g
                        and -1.0 <= (hb[1] - pb[3]) <= 20.0
                    ):
                        ptxt = self.ctx.clean_text_fn(pc.get("text"))
                        if ptxt:
                            matched_parent_txts.append(ptxt)
                if not matched_parent_txts and isinstance(h_ref.get("col"), int):
                    narrow_g = self._match_centered_narrow_parent(
                        hdr_tbl=eff_hdr_tbl,
                        h_pg=eff_hdr_pg,
                        leaf_row=leaf_r,
                        target_col=int(h_ref["col"]),
                        hb=hb,
                        children=leaf_band,
                        top=[pc for pc in parent_band if not self._is_banner_header_cell(pc, parent_band, hdr_tbl_max_col)],
                        max_row_exclusive=(c_row if eff_hdr_tbl == table and eff_hdr_pg == c_pg else None),
                        sha=sha,
                    )
                    if narrow_g is not None and narrow_g[2]:
                        matched_parent_txts.append(narrow_g[2])
                parts.extend(matched_parent_txts)
            htxt = self.ctx.clean_text_fn(h_ref.get("text"))
            if htxt:
                parts.append(htxt)
            if parts:
                return parts

        for hr_i in hdr_rows:
            band = sorted(
                (
                    c
                    for c in self._cells_in_row_band(table, hr_i, cell_box, sha=sha, page=c_pg)
                    if isinstance(c.get("col"), int)
                ),
                key=lambda c: int(c["col"]),
            )
            if not band:
                continue
            if cell_box and all(self._valid_pdf_box(c, sha=sha, page=c_pg, table=table) for c in band):
                sparse_mc_fb = (
                    self._row_has_sparse_micro_cols(table, hr_i, c_row)
                    if hr_i == hdr_rows[-1]
                    else False
                )
                row_matched = False
                for hc in band:
                    if self._is_banner_header_cell(hc, band, table_max_col):
                        continue
                    hb_i = self._valid_pdf_box(hc, sha=sha, page=c_pg, table=table)
                    if hb_i and (
                        (hb_i[0] - 0.5 <= cell_box[0] and cell_box[2] <= hb_i[2] + 0.5)
                        or (
                            hr_i == hdr_rows[-1]
                            and (
                                (hc["col"] == c_col and _x_intervals_overlap(cell_box, hb_i))
                                or (
                                    sparse_mc_fb
                                    and abs(hc["col"] - c_col) <= 1
                                    and _x_intervals_overlap(cell_box, hb_i, min_ratio=0.8, pad=0.5)
                                )
                            )
                        )
                    ):
                        ht = self.ctx.clean_text_fn(hc.get("text"))
                        if ht:
                            parts.append(ht)
                            row_matched = True
                if not row_matched and hr_i < hdr_rows[-1]:
                    leaf_r_fb = hdr_rows[-1]
                    leaf_band_fb = self._cells_in_row_band(table, leaf_r_fb, cell_box, sha=sha, page=c_pg)
                    leaf_matches_fb = [
                        lc for lc in leaf_band_fb
                        if lc.get("col") == c_col
                        and (lcb := self._valid_pdf_box(lc, sha=sha, page=c_pg, table=table))
                        and _x_intervals_overlap(cell_box, lcb)
                    ]
                    if len(leaf_matches_fb) == 1:
                        lcb_fb = self._valid_pdf_box(leaf_matches_fb[0], sha=sha, page=c_pg, table=table)
                        narrow_fb = self._match_centered_narrow_parent(
                            hdr_tbl=table,
                            h_pg=c_pg,
                            leaf_row=leaf_r_fb,
                            target_col=c_col,
                            hb=lcb_fb,
                            children=leaf_band_fb,
                            top=[pc for pc in band if not self._is_banner_header_cell(pc, band, table_max_col)],
                            max_row_exclusive=c_row,
                            sha=sha,
                        )
                        if narrow_fb is not None and narrow_fb[2]:
                            parts.append(narrow_fb[2])
            else:
                for hc in band:
                    if self._is_banner_header_cell(hc, band, table_max_col):
                        continue
                    if hc["col"] == c_col:
                        ht = self.ctx.clean_text_fn(hc.get("text"))
                        if ht:
                            parts.append(ht)
        return parts

    def _verify_row_stub_label(
        self,
        *,
        table: str,
        c_pg: int,
        c_row: int,
        sha: Any,
        row_box: tuple[float, ...],
        min_balance_col: int,
        expected_entity: str,
        require_geometry: bool,
        strict_y: bool = True,
    ) -> bool:
        row_cells = self._cells_in_row_band(table, c_row, row_box, sha=sha, page=c_pg)
        hdr_rows = self._table_header_row_indices(
            table,
            c_row,
            sha=sha,
            page=c_pg,
            before_y0=(row_box[1] if row_box else None),
        )
        table_max_col = max(
            (
                int(c.get("col"))
                for r_i in (*hdr_rows, c_row)
                for c in self._cells_in_row_band(table, r_i, row_box, sha=sha, page=c_pg)
                if isinstance(c.get("col"), int)
            ),
            default=len(row_cells),
        )
        serial_cols: set[int] = set()
        proj_name_cols: set[int] = set()
        non_stub_attr_cols: set[int] = set()
        for hr_i in hdr_rows:
            band = self._cells_by_tkey_row.get((table, hr_i), ())
            for hc in band:
                hc_col = hc.get("col")
                if not isinstance(hc_col, int) or hc_col >= min_balance_col:
                    continue
                if self._is_banner_header_cell(hc, band, table_max_col):
                    continue
                htxt = hc.get("text")
                if self._is_serial_header_text(htxt):
                    serial_cols.add(hc_col)
                elif self._is_project_name_header_text(htxt):
                    proj_name_cols.add(hc_col)
                elif self._is_non_stub_attr_header_text(htxt):
                    non_stub_attr_cols.add(hc_col)

        stub_cands = sorted(
            (
                sc
                for sc in row_cells
                if isinstance(sc.get("col"), int) and sc["col"] < min_balance_col
            ),
            key=lambda sc: int(sc["col"]),
        )
        if len(proj_name_cols) == 1:
            target_proj_col = next(iter(proj_name_cols))
            label_cells = [
                sc for sc in stub_cands
                if sc["col"] == target_proj_col and self.ctx.clean_text_fn(sc.get("text"))
            ]
        else:
            label_cells = []
            for sc in stub_cands:
                sc_col = sc["col"]
                sc_txt = self.ctx.clean_text_fn(sc.get("text"))
                if not sc_txt:
                    continue
                if sc_col in serial_cols or sc_col in non_stub_attr_cols:
                    continue
                stripped_idx = sc_txt.strip("()（）.、①②③④⑤⑥⑦⑧⑨⑩")
                if sc_col == 0 and len(stub_cands) >= 2 and stripped_idx.isdigit():
                    continue
                label_cells.append(sc)
        if len(label_cells) != 1:
            return False
        raw_lbl_txt = self.ctx.clean_text_fn(label_cells[0].get("text"))
        if require_geometry:
            lbl_box = self._valid_pdf_box(label_cells[0], sha=sha, page=c_pg, table=table)
            if not lbl_box:
                return False
            eff_y0, eff_y1 = lbl_box[1], lbl_box[3]
            if row_box and abs(eff_y0 - row_box[1]) <= 0.5 and eff_y1 < row_box[3] - 0.5:
                lbl_col = label_cells[0].get("col")
                scan_r = c_row + 1
                while eff_y1 < row_box[3] - 0.5:
                    next_lbls = [
                        nc for nc in self._cells_by_tkey_row.get((table, scan_r), ())
                        if nc.get("col") == lbl_col and self.ctx.clean_text_fn(nc.get("text"))
                    ]
                    if len(next_lbls) != 1:
                        break
                    nb = self._valid_pdf_box(next_lbls[0], sha=sha, page=c_pg, table=table)
                    if not nb or abs(nb[1] - eff_y1) > 1.0 or nb[3] > row_box[3] + 0.5:
                        break
                    raw_lbl_txt = raw_lbl_txt + self.ctx.clean_text_fn(next_lbls[0].get("text"))
                    eff_y1 = nb[3]
                    scan_r += 1
            if strict_y:
                if (eff_y0, eff_y1) != row_box[1::2]:
                    return False
            else:
                if abs(eff_y0 - row_box[1]) > 3.0 or abs(eff_y1 - row_box[3]) > 3.0:
                    return False
        cleaned_lbl = self.ctx.clean_entity_name_fn(raw_lbl_txt, section="construction_project")
        return _strip_cjk_wrap_spaces(cleaned_lbl) == _strip_cjk_wrap_spaces(expected_entity)

    def _evaluate_carrying_amounts(
        self,
        *,
        leaf_role: str,
        cell: Mapping[str, Any],
        has_allowance_col: bool,
        amounts: Mapping[str, Optional[Decimal]],
        cells_by_role: Mapping[str, Mapping[str, Any]],
    ) -> tuple[bool, Optional[Decimal], Optional[Mapping[str, Any]], str]:
        gross_v = amounts.get("gross_carrying_amount")
        net_v = amounts.get("net_carrying_amount")
        if has_allowance_col and gross_v is not None and gross_v > 0:
            allow_chk = amounts.get("impairment_allowance", Decimal(0))
            if (
                allow_chk is not None
                and abs(gross_v - abs(allow_chk)) <= Decimal("0.01")
                and (net_v is None or (leaf_role != "net_carrying_amount" and net_v <= 0))
            ):
                return False, None, None, "cip_fully_impaired_gross_not_carrying_value"
        if gross_v is None or net_v is None:
            return False, None, None, "cip_carrying_amount_mismatch"
        if has_allowance_col:
            allow_raw = amounts.get("impairment_allowance", Decimal(0))
            if allow_raw is None:
                return False, None, None, "cip_carrying_amount_mismatch"
            allow_mag = abs(allow_raw)
            if abs((gross_v - allow_mag) - net_v) > Decimal("0.01"):
                return False, None, None, "cip_carrying_amount_mismatch"
            has_impairment = allow_mag > 0
        else:
            if net_v > gross_v + Decimal("0.01"):
                return False, None, None, "cip_carrying_amount_mismatch"
            has_impairment = abs(gross_v - net_v) > Decimal("0.01")

        if leaf_role == "net_carrying_amount":
            return True, net_v, cells_by_role["net_carrying_amount"], ""
        if not has_impairment:
            return True, gross_v, cell, ""
        if net_v <= 0:
            return False, None, None, "cip_fully_impaired_gross_not_carrying_value"
        return True, net_v, cells_by_role["net_carrying_amount"], ""

    def _resolve_single_row_closing_carrying_cell(
        self,
        cell: Mapping[str, Any],
        h_ref: Mapping[str, Any],
        data_table: str,
        *,
        header_table: Optional[str] = None,
        header_page: Optional[int] = None,
        expected_period_end: str = "",
    ) -> tuple[bool, Optional[Decimal], Optional[Mapping[str, Any]], str]:
        """Verify a genuine 1-row closing carrying table with explicit closing banner/title confirmation."""
        clean = self.ctx.clean_text_fn
        sha = cell.get("source_sha256")
        if not sha:
            return False, None, None, "missing_cip_source_sha256"
        hdr_tbl = header_table or data_table
        c_pg, c_row = cell["page"], cell["row"]
        h_pg = header_page if header_page is not None else c_pg
        row_box = self._valid_pdf_box(cell, sha=sha, page=c_pg, table=data_table)
        hb = self._valid_pdf_box(h_ref, sha=sha, page=h_pg, table=hdr_tbl)
        leaf_row = h_ref.get("row")
        if (
            not row_box
            or not hb
            or not isinstance(leaf_row, int)
            or leaf_row < 0
            or (hdr_tbl == data_table and h_pg == c_pg and (leaf_row >= c_row or hb[3] > row_box[1] + 1.5))
            or h_ref.get("col") != cell.get("col")
            or not _x_intervals_overlap(row_box, hb)
        ):
            return False, None, None, "misaligned_cip_leaf_header"

        max_hdr_excl_sr = c_row if hdr_tbl == data_table and h_pg == c_pg else None
        leaf_role, _ = self._lookup_leaf_role_with_wrap(hdr_tbl, leaf_row, h_ref, max_hdr_excl_sr)
        if leaf_role not in {"gross_carrying_amount", "net_carrying_amount"}:
            return False, None, None, "cip_leaf_header_unverified"

        children = self._cells_in_row_band(hdr_tbl, leaf_row, hb, sha=sha, page=h_pg)
        if not children or len({r.get("col") for r in children}) != len(children):
            return False, None, None, "ambiguous_duplicate_cip_header_columns"

        table_max_col = max(
            (
                int(c.get("col"))
                for r_i in range(0, leaf_row + 1)
                for c in self._cells_in_row_band(hdr_tbl, r_i, hb, sha=sha, page=h_pg)
                if isinstance(c.get("col"), int)
            ),
            default=len(children),
        )
        top_y_sr = hb[1]
        sr_x0 = hb[0]
        sr_x1 = hb[2]
        for ch_b in children:
            cbb_sr = self._valid_pdf_box(ch_b, sha=sha, page=h_pg, table=hdr_tbl)
            if cbb_sr:
                top_y_sr = min(top_y_sr, cbb_sr[1])
                sr_x0 = min(sr_x0, cbb_sr[0])
                sr_x1 = max(sr_x1, cbb_sr[2])

        gov_sr_txts: list[str] = []
        for pr_i in range(0, leaf_row):
            above = self._cells_in_row_band(hdr_tbl, pr_i, hb, sha=sha, page=h_pg)
            if any(not self._is_banner_header_cell(pc, above, table_max_col) for pc in above):
                return False, None, None, "unverified_cip_parent_header"
            for pc in above:
                pcb = self._valid_pdf_box(pc, sha=sha, page=h_pg, table=hdr_tbl)
                if pcb:
                    top_y_sr = min(top_y_sr, pcb[1])
                    sr_x0 = min(sr_x0, pcb[0])
                    sr_x1 = max(sr_x1, pcb[2])
                pt_sr = clean(pc.get("text"))
                if pt_sr:
                    gov_sr_txts.append(pt_sr)

        prev_tbl_bot_sr = float("-inf")
        for r_o in self.ctx.refs.values():
            if not isinstance(r_o, Mapping) or r_o.get("page") != h_pg or clean(r_o.get("kind")) != "pdf_cell":
                continue
            if sha and r_o.get("source_sha256") and r_o.get("source_sha256") != sha:
                continue
            tk_o = self._ref_tkey(r_o)
            if tk_o and tk_o != hdr_tbl:
                bb_o = _raw_finite_bbox(r_o)
                if bb_o and bb_o[3] <= top_y_sr + 1.0:
                    prev_tbl_bot_sr = max(prev_tbl_bot_sr, bb_o[3])

        for r_ln in self.ctx.refs.values():
            if not isinstance(r_ln, Mapping) or r_ln.get("page") != h_pg:
                continue
            if clean(r_ln.get("kind")) not in ("pdf_line", "pdf_text"):
                continue
            if sha and r_ln.get("source_sha256") and r_ln.get("source_sha256") != sha:
                continue
            lb_sr = _raw_finite_bbox(r_ln)
            if not lb_sr:
                continue
            if lb_sr[1] < prev_tbl_bot_sr - 0.5:
                continue
            if not (-1.0 <= (top_y_sr - lb_sr[3]) <= 60.0):
                continue
            if min(lb_sr[2], sr_x1 + 8.0) <= max(lb_sr[0], sr_x0 - 8.0):
                continue
            lt_sr = clean(r_ln.get("text"))
            if lt_sr:
                gov_sr_txts.append(lt_sr)

        for ch_t in children:
            ct_sr = clean(ch_t.get("text"))
            if ct_sr:
                gov_sr_txts.append(ct_sr)

        exp_pe_sr = expected_period_end or self._req_filing_end
        exp_yr_sr = int(exp_pe_sr[:4]) if exp_pe_sr and _is_valid_iso_calendar_date(exp_pe_sr) else None
        has_pos_closing_sr = False
        for txt_sr in gov_sr_txts:
            is_op_sr = self._is_opening_header_text(txt_sr)
            is_cl_sr = self._is_closing_header_text(txt_sr)
            if is_op_sr and is_cl_sr:
                return False, None, None, "ambiguous_dual_cip_period_header"
            if is_op_sr:
                return False, None, None, "cip_opening_header_on_closing_period"
            eff_sr, err_sr = _resolve_header_effective_date(
                txt_sr,
                clean,
                allow_range_end=False,
                reject_extra_digits=False,
            )
            if err_sr or (eff_sr is not None and (not exp_pe_sr or eff_sr != exp_pe_sr)):
                return False, None, None, "cip_header_date_conflict"
            yrs_sr = _extract_standalone_header_years(txt_sr, clean)
            if yrs_sr and (exp_yr_sr is None or any(y != exp_yr_sr for y in yrs_sr)):
                return False, None, None, "cip_header_date_conflict"
            if is_cl_sr or (eff_sr is not None and exp_pe_sr and eff_sr == exp_pe_sr):
                has_pos_closing_sr = True

        if not has_pos_closing_sr:
            return False, None, None, "unverified_closing_cip_cell"

        col_roles: dict[int, tuple[str, tuple[float, ...]]] = {}
        for ch in children:
            r_ch, wrap_sr = self._lookup_leaf_role_with_wrap(hdr_tbl, leaf_row, ch, max_hdr_excl_sr)
            if r_ch is None:
                continue
            c_idx = ch.get("col")
            cb = self._valid_pdf_box(ch, sha=sha, page=h_pg, table=hdr_tbl)
            if cb and wrap_sr is not None:
                wb_sr = self._valid_pdf_box(wrap_sr, sha=sha, page=h_pg, table=hdr_tbl)
                if wb_sr and -1.5 <= (wb_sr[1] - cb[3]) <= 8.0 and _x_intervals_overlap(cb, wb_sr, min_ratio=0.5):
                    cb = (min(cb[0], wb_sr[0]), min(cb[1], wb_sr[1]), max(cb[2], wb_sr[2]), max(cb[3], wb_sr[3]))
            if not isinstance(c_idx, int) or not cb or any(rv == r_ch for rv, _ in col_roles.values()):
                return False, None, None, "ambiguous_duplicate_cip_header_columns"
            col_roles[c_idx] = (r_ch, cb)

        role_set = {rv for rv, _ in col_roles.values()}
        if role_set == {leaf_role}:
            val_single = self._parse_cip_cell_number(cell.get("text"))
            if val_single is None:
                return False, None, None, "cip_printed_value_mismatch"
            return True, val_single, cell, ""

        if role_set not in (
            {"gross_carrying_amount", "impairment_allowance", "net_carrying_amount"},
            {"gross_carrying_amount", "net_carrying_amount"},
        ):
            return False, None, None, "incomplete_cip_carrying_columns"

        ordered_cols = sorted(col_roles.items(), key=lambda kv: kv[0])
        expected_seq = (
            ["gross_carrying_amount", "impairment_allowance", "net_carrying_amount"]
            if len(role_set) == 3
            else ["gross_carrying_amount", "net_carrying_amount"]
        )
        if [rv for _, (rv, _) in ordered_cols] != expected_seq:
            return False, None, None, "misaligned_cip_carrying_columns"
        if any(a_cb[2] > b_cb[0] + 0.5 for (_, (_, a_cb)), (_, (_, b_cb)) in zip(ordered_cols, ordered_cols[1:])):
            return False, None, None, "misaligned_cip_carrying_columns"

        amounts: dict[str, Optional[Decimal]] = {}
        cells_by_role: dict[str, Mapping[str, Any]] = {}
        for sibling in self._cells_in_row_band(data_table, c_row, row_box, sha=sha, page=c_pg):
            s_col = sibling.get("col")
            if not isinstance(s_col, int) or s_col not in col_roles:
                continue
            sb = self._valid_pdf_box(sibling, sha=sha, page=c_pg, table=data_table)
            role_s, cb_s = col_roles[s_col]
            if (
                not sb
                or not _x_intervals_overlap(sb, cb_s)
                or abs(sb[1] - row_box[1]) > 2.5
                or abs(sb[3] - row_box[3]) > 2.5
                or role_s in amounts
            ):
                return False, None, None, "misaligned_cip_row_cell_geometry"
            text_s = self.ctx.clean_text_fn(sibling.get("text"))
            amounts[role_s] = (
                Decimal(0)
                if role_s == "impairment_allowance" and text_s in {"", "-", "—", "–", "--"}
                else self._parse_cip_cell_number(text_s)
            )
            cells_by_role[role_s] = sibling

        return self._evaluate_carrying_amounts(
            leaf_role=leaf_role,
            cell=cell,
            has_allowance_col=(len(role_set) == 3),
            amounts=amounts,
            cells_by_role=cells_by_role,
        )

    def _resolve_three_col_group_carrying_cell(
        self,
        cell: Mapping[str, Any],
        h_ref: Mapping[str, Any],
        table: str,
        *,
        header_table: Optional[str] = None,
        header_page: Optional[int] = None,
        require_strict_row_label_for: Optional[str] = None,
        expected_period_end: str = "",
        is_comparative: bool = False,
        require_adjacent_parent: bool = True,
    ) -> tuple[bool, Optional[Decimal], Optional[Mapping[str, Any]], str]:
        """Verify a 2-level CIP balance carrying group and return net carrying cell/value."""
        sha = cell.get("source_sha256")
        if not sha:
            return False, None, None, "missing_cip_source_sha256"
        hdr_tbl = header_table or table
        c_pg, c_row = cell["page"], cell["row"]
        h_pg = header_page if header_page is not None else c_pg
        same_tbl_pg = hdr_tbl == table and h_pg == c_pg
        if is_comparative and not same_tbl_pg:
            return False, None, None, "misaligned_cip_leaf_header"

        row_box = self._valid_pdf_box(cell, sha=sha, page=c_pg, table=table)
        hb = self._valid_pdf_box(h_ref, sha=sha, page=h_pg, table=hdr_tbl)
        if not row_box or not hb:
            return False, None, None, "invalid_cip_cell_or_header_geometry"
        leaf_row = h_ref.get("row")
        max_hdr_excl = c_row if same_tbl_pg else None
        sparse_mc = (
            self._row_has_sparse_micro_cols(hdr_tbl, leaf_row, max_hdr_excl)
            if isinstance(leaf_row, int) and leaf_row >= 0
            else False
        )
        col_ok_leaf = (
            not same_tbl_pg
            or h_ref.get("col") == cell.get("col")
            or (
                sparse_mc
                and isinstance(h_ref.get("col"), int)
                and isinstance(cell.get("col"), int)
                and abs(h_ref["col"] - cell["col"]) <= 1
            )
        )
        if is_comparative and not sparse_mc:
            x_leaf_ok = row_box[::2] == hb[::2]
        elif not same_tbl_pg:
            x_leaf_ok = _x_intervals_overlap(row_box, hb, min_ratio=0.65, pad=0.5)
        elif sparse_mc:
            x_leaf_ok = _x_intervals_overlap(row_box, hb, min_ratio=0.8, pad=0.5)
        else:
            x_leaf_ok = _x_intervals_overlap(row_box, hb)
        y_leaf_ok = (
            (leaf_row < c_row and (hb[3] <= row_box[1] if (is_comparative and not sparse_mc) else hb[3] <= row_box[1] + 1.5))
            if same_tbl_pg
            else True
        )
        min_leaf_row = 1 if is_comparative else 0
        if (
            not isinstance(leaf_row, int)
            or leaf_row < min_leaf_row
            or not col_ok_leaf
            or not x_leaf_ok
            or not y_leaf_ok
        ):
            return False, None, None, "misaligned_cip_leaf_header"

        leaf_role, h_wrap_nc = self._lookup_leaf_role_with_wrap(hdr_tbl, leaf_row, h_ref, max_hdr_excl)
        if leaf_role == "impairment_allowance":
            return False, None, None, "cip_impairment_allowance_not_balance"
        if leaf_role not in {"gross_carrying_amount", "net_carrying_amount"}:
            return False, None, None, "cip_leaf_header_unverified"

        children = self._cells_in_row_band(hdr_tbl, leaf_row, hb, sha=sha, page=h_pg)
        if not children:
            return False, None, None, "incomplete_cip_multi_row_header"

        top: Sequence[Mapping[str, Any]] = ()
        if leaf_row == 0 and not is_comparative:
            # Three-line PDF tables where PyMuPDF extracted the top period-group row ('期末余额 / 期初余额') as pdf_lines
            # immediately above row=0 leaf cells ('账面余额 / 减值准备 / 账面价值').
            seen_line_parents: set[tuple[float, float, float, float, str]] = set()
            raw_line_parents: list[tuple[tuple[float, ...], Mapping[str, Any]]] = []
            for r_ln in self.ctx.refs.values():
                if not isinstance(r_ln, Mapping) or r_ln.get("page") != h_pg:
                    continue
                if self.ctx.clean_text_fn(r_ln.get("kind")) not in ("pdf_line", "pdf_text"):
                    continue
                if sha and r_ln.get("source_sha256") and r_ln.get("source_sha256") != sha:
                    continue
                ltxt_p = self.ctx.clean_text_fn(r_ln.get("text"))
                if not ltxt_p or self._is_unit_declaration_text(ltxt_p):
                    continue
                lb_p = _raw_finite_bbox(r_ln)
                if not lb_p or not (-1.0 <= (hb[1] - lb_p[3]) <= 20.0):
                    continue
                sig_lp = (round(lb_p[0], 1), round(lb_p[1], 1), round(lb_p[2], 1), round(lb_p[3], 1), ltxt_p)
                if sig_lp in seen_line_parents:
                    continue
                seen_line_parents.add(sig_lp)
                raw_line_parents.append((lb_p, r_ln))
            raw_line_parents.sort(key=lambda it: (it[0][0], it[0][1]))
            top = [
                {
                    **r_ln,
                    "ref_id": "",
                    "kind": "pdf_cell",
                    "source_sha256": sha,
                    "page": h_pg,
                    "table_id": hdr_tbl,
                    "dom_id": None,
                    "row": -1,
                    "col": idx_lp,
                }
                for idx_lp, (_, r_ln) in enumerate(raw_line_parents)
            ]
        elif require_adjacent_parent:
            top = self._effective_parent_band(
                hdr_tbl=hdr_tbl,
                h_pg=h_pg,
                leaf_row=leaf_row,
                children=children,
                hb=hb,
                sha=sha,
                is_comparative=is_comparative,
            )
        else:
            hdr_rows = self._table_header_row_indices(
                hdr_tbl,
                leaf_row + 1,
                sha=sha,
                page=h_pg,
                before_y0=hb[3],
            )
            table_max_col = max(
                (
                    int(c.get("col"))
                    for r_i in (*hdr_rows, leaf_row)
                    for c in self._cells_in_row_band(hdr_tbl, r_i, hb, sha=sha, page=h_pg)
                    if isinstance(c.get("col"), int)
                ),
                default=len(children),
            )
            for pr_i in range(leaf_row - 1, -1, -1):
                cand_top = self._cells_in_row_band(hdr_tbl, pr_i, hb, sha=sha, page=h_pg)
                if not cand_top:
                    continue
                non_banner = [
                    pc for pc in cand_top
                    if not self._is_banner_header_cell(pc, cand_top, table_max_col)
                ]
                if non_banner:
                    top = non_banner
                    break

        if not top:
            return False, None, None, "incomplete_cip_multi_row_header"
        if len({r.get("col") for r in top}) != len(top) or len({r.get("col") for r in children}) != len(children):
            return False, None, None, "ambiguous_duplicate_cip_header_columns"

        pad_parent = 6.5 if sparse_mc else (0.0 if is_comparative else 0.5)
        parents: list[tuple[tuple[float, ...], str]] = []
        for pr in top:
            pb = self._valid_pdf_box(pr, sha=sha, page=h_pg, table=hdr_tbl)
            if not pb:
                if pr.get("col") == h_ref.get("col"):
                    return False, None, None, "invalid_cip_parent_header_geometry"
                continue
            if is_comparative and not sparse_mc:
                y_ok = (pb[3] == hb[1]) if require_adjacent_parent else (pb[3] <= hb[1])
            else:
                y_ok = (-1.0 <= (hb[1] - pb[3]) <= 20.0) if require_adjacent_parent else (pb[3] <= hb[1] + 1.0)
            x_ok = pb[0] - pad_parent <= hb[0] and hb[2] <= pb[2] + pad_parent
            if x_ok and y_ok:
                parents.append((pb, self.ctx.clean_text_fn(pr.get("text"))))

        used_centered_word_parent = False
        # Borderless note layout: narrow period word box centered over contiguous (gross[, allow], net) block.
        if not parents and not is_comparative and isinstance(h_ref.get("col"), int):
            narrow_match = self._match_centered_narrow_parent(
                hdr_tbl=hdr_tbl,
                h_pg=h_pg,
                leaf_row=leaf_row,
                target_col=int(h_ref["col"]),
                hb=hb,
                children=children,
                top=top,
                max_row_exclusive=max_hdr_excl,
                sha=sha,
            )
            if narrow_match is not None:
                parents = [(narrow_match[1], narrow_match[2])]
                used_centered_word_parent = True

        if len(parents) != 1:
            return False, None, None, "unverified_cip_parent_header"

        (left, _, right, _), title = parents[0]
        is_open_t = self._is_opening_header_text(title)
        is_close_t = self._is_closing_header_text(title)
        if is_open_t and is_close_t:
            return False, None, None, "ambiguous_dual_cip_period_header"

        eff_p_date, p_date_err = _resolve_header_effective_date(
            title,
            self.ctx.clean_text_fn,
            allow_range_end=(not is_comparative),
            reject_extra_digits=True,
        )
        if p_date_err:
            return False, None, None, "invalid_cip_parent_header_date"

        if is_comparative:
            if is_close_t:
                return False, None, None, "cip_closing_header_on_comparative_period"
            if eff_p_date is not None:
                if eff_p_date != expected_period_end:
                    return False, None, None, "cip_header_date_conflict"
            else:
                if not is_open_t:
                    return False, None, None, "cip_opening_header_missing"
                if self._table_has_restatement_cue(hdr_tbl, c_row):
                    return False, None, None, "cip_restated_opening_date_unverified"
                start = self.ctx.clean_text_fn(self.ctx.period_context.get("report_period_start"))
                if (
                    self.ctx.period_context.get("report_period_kind") not in {"FY", "YTD"}
                    or not _is_valid_iso_calendar_date(start)
                    or not _is_valid_iso_calendar_date(self._req_filing_end)
                    or not (expected_period_end < start < self._req_filing_end)
                    or (date.fromisoformat(start) - date.fromisoformat(expected_period_end)).days != 1
                ):
                    return False, None, None, "cip_opening_date_unverified"
        else:
            if is_open_t:
                return False, None, None, "cip_opening_header_on_closing_period"
            if eff_p_date is not None and expected_period_end and eff_p_date != expected_period_end:
                return False, None, None, "cip_header_date_conflict"
            if not is_close_t and not (eff_p_date is not None and expected_period_end and eff_p_date == expected_period_end):
                return False, None, None, "cip_closing_header_missing"

        min_balance_col = cell["col"]
        for pr_c in top:
            pr_col = pr_c.get("col")
            if not isinstance(pr_col, int):
                continue
            pr_txt = self.ctx.clean_text_fn(pr_c.get("text"))
            if (
                self._is_opening_header_text(pr_txt)
                or self._is_closing_header_text(pr_txt)
                or bool(_parse_cip_header_dates(pr_txt, self.ctx.clean_text_fn)[0])
            ):
                min_balance_col = min(min_balance_col, pr_col)

        if is_comparative and not sparse_mc:
            # Strict flush 3-column partition on comparative balance anchoring.
            columns: dict[tuple[int, tuple[float, ...]], str] = {}
            for child in children:
                c_role_any = self._lookup_leaf_role(child.get("text"))
                if c_role_any and isinstance(child.get("col"), int):
                    min_balance_col = min(min_balance_col, child["col"])
                cb = self._valid_pdf_box(child, sha=sha, page=h_pg, table=hdr_tbl)
                if not cb:
                    continue
                if cb[0] >= right or cb[2] <= left:
                    continue
                role = self._lookup_leaf_role(child.get("text"))
                if not role or role in columns.values() or cb[0] < left or cb[2] > right or cb[1::2] != hb[1::2]:
                    return False, None, None, "incomplete_cip_carrying_columns"
                columns[(child["col"], cb[::2])] = role
            if set(columns.values()) != set(_REGIONAL_BALANCE_ROLES.values()):
                return False, None, None, "incomplete_cip_carrying_columns"
            spans = sorted(span for _, span in columns)
            if spans[0][0] != left or spans[-1][1] != right or any(a[1] != b[0] for a, b in zip(spans, spans[1:])):
                return False, None, None, "misaligned_cip_carrying_columns"

            if require_strict_row_label_for is not None:
                if not self._verify_row_stub_label(
                    table=table,
                    c_pg=c_pg,
                    c_row=c_row,
                    sha=sha,
                    row_box=row_box,
                    min_balance_col=min_balance_col,
                    expected_entity=require_strict_row_label_for,
                    require_geometry=True,
                    strict_y=True,
                ):
                    return False, None, None, "cip_row_label_unverified"

            row_cells = self._cells_in_row_band(table, c_row, row_box, sha=sha, page=c_pg)
            amounts: dict[str, Optional[Decimal]] = {}
            cells_by_role: dict[str, Mapping[str, Any]] = {}
            for sibling in row_cells:
                sb = self._valid_pdf_box(sibling, sha=sha, page=c_pg, table=table)
                if not sb:
                    if isinstance(sibling.get("col"), int) and any(sibling["col"] == ck for ck, _ in columns):
                        return False, None, None, "invalid_cip_row_cell_geometry"
                    continue
                if sb[0] < right and sb[2] > left:
                    if sb[0] < left or sb[2] > right or sb[1::2] != row_box[1::2]:
                        return False, None, None, "misaligned_cip_row_cell_geometry"
                    role = columns.get((sibling["col"], sb[::2]))
                    if not role or role in amounts:
                        return False, None, None, "ambiguous_cip_row_cell_column"
                    text = self.ctx.clean_text_fn(sibling.get("text"))
                    amounts[role] = (
                        Decimal(0)
                        if role == "impairment_allowance" and text in {"", "-", "—", "–", "--"}
                        else self._parse_cip_cell_number(text)
                    )
                    cells_by_role[role] = sibling

            return self._evaluate_carrying_amounts(
                leaf_role=leaf_role,
                cell=cell,
                has_allowance_col=True,
                amounts=amounts,
                cells_by_role=cells_by_role,
            )

        # Current-period closing carrying group (or sparse micro-column comparative group):
        # supports ruled & borderless word-box 3-col and 2-col layouts, including 2-line wrapped sibling headers.
        hb_eff_bottom = hb[3]
        if h_wrap_nc is not None:
            h_wb = self._valid_pdf_box(h_wrap_nc, sha=sha, page=h_pg, table=hdr_tbl)
            if h_wb and -1.5 <= (h_wb[1] - hb[3]) <= 8.0:
                hb_eff_bottom = max(hb_eff_bottom, h_wb[3])
        pad_child = 6.5 if sparse_mc else 0.5
        closing_cols: dict[int, tuple[str, tuple[float, ...]]] = {}
        for child in children:
            c_role_any, wrap_nc = self._lookup_leaf_role_with_wrap(hdr_tbl, leaf_row, child, max_hdr_excl)
            if c_role_any and isinstance(child.get("col"), int):
                min_balance_col = min(min_balance_col, child["col"])
            cb_orig = self._valid_pdf_box(child, sha=sha, page=h_pg, table=hdr_tbl)
            if not cb_orig:
                continue
            cb = cb_orig
            wrap_y_ok = False
            if wrap_nc is not None:
                wb = self._valid_pdf_box(wrap_nc, sha=sha, page=h_pg, table=hdr_tbl)
                if (
                    wb
                    and -1.5 <= (wb[1] - cb_orig[3]) <= 8.0
                    and _x_intervals_overlap(cb_orig, wb, min_ratio=0.5)
                    and (not same_tbl_pg or max(cb_orig[3], wb[3]) <= row_box[1] + 1.5)
                ):
                    cb = (
                        min(cb_orig[0], wb[0]),
                        min(cb_orig[1], wb[1]),
                        max(cb_orig[2], wb[2]),
                        max(cb_orig[3], wb[3]),
                    )
                    wrap_y_ok = abs(cb_orig[1] - hb[1]) <= 3.0 and cb[3] >= hb[3] - 2.5
                else:
                    return False, None, None, "incomplete_cip_carrying_columns"
            if cb[0] >= right - 0.5 or cb[2] <= left + 0.5:
                continue
            role = c_role_any
            c_idx = child.get("col")
            single_y_ok = abs(cb_orig[1] - hb[1]) <= 3.0 and (
                abs(cb[3] - hb[3]) <= 2.5 or abs(cb[3] - hb_eff_bottom) <= 2.5
            )
            if (
                not role
                or not isinstance(c_idx, int)
                or any(rv == role for rv, _ in closing_cols.values())
                or cb[0] < left - pad_child
                or cb[2] > right + pad_child
                or not (wrap_y_ok if wrap_nc is not None else single_y_ok)
            ):
                return False, None, None, "incomplete_cip_carrying_columns"
            closing_cols[c_idx] = (role, cb)

        role_set_cl = {rv for rv, _ in closing_cols.values()}
        allowed_role_sets = (
            ({"gross_carrying_amount", "impairment_allowance", "net_carrying_amount"},)
            if is_comparative
            else (
                {"gross_carrying_amount", "impairment_allowance", "net_carrying_amount"},
                {"gross_carrying_amount", "net_carrying_amount"},
            )
        )
        if role_set_cl not in allowed_role_sets:
            return False, None, None, "incomplete_cip_carrying_columns"
        ordered_cl = sorted(closing_cols.items(), key=lambda kv: kv[0])
        expected_cl_seq = (
            ["gross_carrying_amount", "impairment_allowance", "net_carrying_amount"]
            if len(role_set_cl) == 3
            else ["gross_carrying_amount", "net_carrying_amount"]
        )
        if [rv for _, (rv, _) in ordered_cl] != expected_cl_seq:
            return False, None, None, "misaligned_cip_carrying_columns"
        if any(a_cb[2] > b_cb[0] + 0.5 for (_, (_, a_cb)), (_, (_, b_cb)) in zip(ordered_cl, ordered_cl[1:])):
            return False, None, None, "misaligned_cip_carrying_columns"

        is_flush_ruled = (
            same_tbl_pg
            and not sparse_mc
            and not used_centered_word_parent
            and abs(ordered_cl[0][1][1][0] - left) <= 0.5
            and abs(ordered_cl[-1][1][1][2] - right) <= 0.5
        )
        if require_strict_row_label_for is not None:
            if not self._verify_row_stub_label(
                table=table,
                c_pg=c_pg,
                c_row=c_row,
                sha=sha,
                row_box=row_box,
                min_balance_col=min_balance_col,
                expected_entity=require_strict_row_label_for,
                require_geometry=True,
                strict_y=is_comparative,
            ):
                return False, None, None, "cip_row_label_unverified"

        row_cells_cl = self._cells_in_row_band(table, c_row, row_box, sha=sha, page=c_pg)
        amounts_cl: dict[str, Optional[Decimal]] = {}
        cells_by_role_cl: dict[str, Mapping[str, Any]] = {}
        matched_sbs: list[tuple[int, tuple[float, ...]]] = []
        for sibling in row_cells_cl:
            s_col = sibling.get("col")
            sb = self._valid_pdf_box(sibling, sha=sha, page=c_pg, table=table)
            if not sb:
                if same_tbl_pg and isinstance(s_col, int) and s_col in closing_cols:
                    return False, None, None, "invalid_cip_row_cell_geometry"
                continue
            matched_c_idx: Optional[int] = None
            if same_tbl_pg and isinstance(s_col, int) and s_col in closing_cols:
                matched_c_idx = s_col
            elif not same_tbl_pg:
                near = [
                    ck for ck, (_, cb_k) in closing_cols.items()
                    if _x_intervals_overlap(sb, cb_k, min_ratio=0.65, pad=0.5)
                ]
                if len(near) == 1:
                    matched_c_idx = near[0]
            elif sparse_mc and isinstance(s_col, int):
                near = [
                    ck for ck, (_, cb_k) in closing_cols.items()
                    if abs(ck - s_col) <= 1 and _x_intervals_overlap(sb, cb_k, min_ratio=0.8, pad=0.5)
                ]
                if len(near) == 1:
                    matched_c_idx = near[0]
            if matched_c_idx is not None:
                role_s, cb_s = closing_cols[matched_c_idx]
                if is_flush_ruled and (sb[0] < left - 0.5 or sb[2] > right + 0.5):
                    return False, None, None, "misaligned_cip_row_cell_geometry"
                if sparse_mc and (sb[0] < left - pad_child or sb[2] > right + pad_child):
                    return False, None, None, "misaligned_cip_row_cell_geometry"
                if (
                    not _x_intervals_overlap(sb, cb_s)
                    or abs(sb[1] - row_box[1]) > (0.5 if is_comparative else 2.5)
                    or abs(sb[3] - row_box[3]) > (0.5 if is_comparative else 2.5)
                ):
                    return False, None, None, "misaligned_cip_row_cell_geometry"
                if role_s in amounts_cl:
                    return False, None, None, "ambiguous_cip_row_cell_column"
                text_s = self.ctx.clean_text_fn(sibling.get("text"))
                amounts_cl[role_s] = (
                    Decimal(0)
                    if role_s == "impairment_allowance" and text_s in {"", "-", "—", "–", "--"}
                    else self._parse_cip_cell_number(text_s)
                )
                cells_by_role_cl[role_s] = sibling
                matched_sbs.append((matched_c_idx, sb))
            elif is_flush_ruled and sb[0] < right - 0.5 and sb[2] > left + 0.5:
                return False, None, None, "ambiguous_cip_row_cell_column"

        if is_comparative and "impairment_allowance" not in amounts_cl:
            amounts_cl["impairment_allowance"] = Decimal(0)

        matched_sbs.sort(key=lambda item: item[0])
        if any(a_sb[2] > b_sb[0] + 0.5 for (_, a_sb), (_, b_sb) in zip(matched_sbs, matched_sbs[1:])):
            return False, None, None, "misaligned_cip_row_cell_geometry"

        return self._evaluate_carrying_amounts(
            leaf_role=leaf_role,
            cell=cell,
            has_allowance_col=(len(role_set_cl) == 3),
            amounts=amounts_cl,
            cells_by_role=cells_by_role_cl,
        )

    def _find_verified_same_row_closing_cell(
        self,
        cell: Mapping[str, Any],
        table: str,
        *,
        entity_name: str,
    ) -> Optional[Mapping[str, Any]]:
        """Locate the UNIQUE verified closing-balance cell on ``(table, cell['row'])`` for ``_req_filing_end``."""
        if not self._req_filing_end or not _is_valid_iso_calendar_date(self._req_filing_end):
            return None
        c_pg, c_row, c_col = cell["page"], cell["row"], cell["col"]
        sha = cell.get("source_sha256")
        cell_box_f = self._valid_pdf_box(cell, sha=sha, page=c_pg, table=table)
        hdr_rows = self._table_header_row_indices(
            table,
            c_row,
            sha=sha,
            page=c_pg,
            before_y0=(cell_box_f[1] if cell_box_f else None),
        )
        if not hdr_rows:
            return None

        # 1. Prefer verified 2-level 3-col or 2-col closing group (`期末余额 -> 账面价值`), requiring uniqueness.
        verified_three_col: list[Mapping[str, Any]] = []
        seen_cell_coords: set[tuple[int, int]] = set()
        for hr_i in hdr_rows:
            for hc in self._cells_in_row_band(table, hr_i, cell_box_f, sha=sha, page=c_pg):
                if self._lookup_leaf_role(hc.get("text")) != "net_carrying_amount":
                    continue
                hc_col = hc.get("col")
                if not isinstance(hc_col, int):
                    continue
                net_cells = [
                    rc for rc in self._cells_in_row_band(table, c_row, cell_box_f, sha=sha, page=c_pg)
                    if rc.get("col") == hc_col
                ]
                if len(net_cells) != 1:
                    continue
                ok_c, val_c, chosen_c, _ = self._resolve_three_col_group_carrying_cell(
                    net_cells[0],
                    hc,
                    table,
                    require_strict_row_label_for=entity_name,
                    expected_period_end=self._req_filing_end,
                    is_comparative=False,
                    require_adjacent_parent=True,
                )
                if ok_c and val_c is not None and chosen_c is not None:
                    coord = (int(chosen_c.get("row", -1)), int(chosen_c.get("col", -1)))
                    if coord not in seen_cell_coords:
                        seen_cell_coords.add(coord)
                        verified_three_col.append(chosen_c)

        if len(verified_three_col) == 1:
            return verified_three_col[0]
        if len(verified_three_col) >= 2:
            return None

        # 2. Fallback for 1-level single closing column (`期末余额`) without carrying decomposition.
        has_leaf_roles = any(
            self._lookup_leaf_role(hc.get("text")) is not None
            for hr_i in hdr_rows
            for hc in self._cells_by_tkey_row.get((table, hr_i), ())
        )
        if has_leaf_roles:
            return None
        closing_hdrs = [
            hc
            for hr_i in hdr_rows
            for hc in self._cells_by_tkey_row.get((table, hr_i), ())
            if isinstance(hc.get("col"), int)
            and self._is_closing_header_text(hc.get("text"))
            and not self._is_opening_header_text(hc.get("text"))
        ]
        if len(closing_hdrs) != 1:
            return None
        ch = closing_hdrs[0]
        eff_c_date, c_date_err = _resolve_header_effective_date(
            ch.get("text"),
            self.ctx.clean_text_fn,
            allow_range_end=True,
            reject_extra_digits=True,
        )
        if c_date_err or (eff_c_date is not None and eff_c_date != self._req_filing_end):
            return None

        target_c = ch["col"]
        min_data_col = min(
            (
                int(hc["col"])
                for hr_i in hdr_rows
                for hc in self._cells_by_tkey_row.get((table, hr_i), ())
                if isinstance(hc.get("col"), int)
                and (
                    self._is_opening_header_text(hc.get("text"))
                    or self._is_closing_header_text(hc.get("text"))
                    or self._is_movement_header_text(hc.get("text"))
                )
            ),
            default=min(c_col, target_c),
        )
        row_box_cell = self._valid_pdf_box(cell, sha=sha, page=c_pg, table=table)
        if not self._verify_row_stub_label(
            table=table,
            c_pg=c_pg,
            c_row=c_row,
            sha=sha,
            row_box=row_box_cell,
            min_balance_col=min_data_col,
            expected_entity=entity_name,
            require_geometry=bool(row_box_cell),
            strict_y=False,
        ):
            return None

        row_cells = sorted(
            (o for o in self._cells_by_tkey_row.get((table, c_row), ()) if isinstance(o.get("col"), int)),
            key=lambda o: int(o["col"]),
        )
        ch_box = self._valid_pdf_box(ch, sha=sha, page=c_pg, table=table)
        if ch_box:
            cand_vals = [
                o for o in row_cells
                if (ob := self._valid_pdf_box(o, sha=sha, page=c_pg, table=table))
                and (
                    (ch_box[0] - 0.5 <= ob[0] and ob[2] <= ch_box[2] + 0.5)
                    or (o["col"] == target_c and _x_intervals_overlap(ob, ch_box))
                )
                and self._parse_cip_cell_number(o.get("text")) is not None
            ]
        else:
            cand_vals = [
                o for o in row_cells
                if o["col"] != c_col
                and o["col"] == target_c
                and self._parse_cip_cell_number(o.get("text")) is not None
            ]
        return cand_vals[0] if len(cand_vals) == 1 else None

    def _is_html_table_grid_cell(self, r_o: Any) -> bool:
        """Return ``True`` when ``r_o`` is an HTML or HTML-iXBRL cell anchored on a table grid."""
        return (
            isinstance(r_o, Mapping)
            and self.ctx.clean_text_fn(r_o.get("kind")) in {"html_cell", "ixbrl_fact"}
            and _is_strict_int(r_o.get("row"))
            and r_o["row"] >= 0
            and _is_strict_int(r_o.get("col"))
            and r_o["col"] >= 0
            and bool(self._ref_tkey(r_o))
        )

    def _resolve_enclosing_pdf_table_cell_for_line(
        self,
        line_ref: Mapping[str, Any],
        fact: Mapping[str, Any],
        ent: str,
    ) -> Optional[Mapping[str, Any]]:
        """Resolve a ``pdf_line`` inside an existing ``pdf_cell`` table row to its matching ``pdf_cell``."""
        clean = self.ctx.clean_text_fn
        pg = line_ref.get("page")
        if clean(line_ref.get("kind")) != "pdf_line" or not _is_strict_int(pg) or pg <= 0:
            return None
        lb = _raw_finite_bbox(line_ref)
        if not lb:
            return None
        line_txt = clean(line_ref.get("text"))
        target_num = self._parse_cip_cell_number(line_txt)
        is_row_span_line = False
        if target_num is None and line_txt:
            toks = line_txt.split()
            raw_num = self._parse_cip_cell_number(fact.get("_raw_value"))
            tail_num = self._parse_cip_cell_number(toks[-1]) if toks else None
            ent_norm = self.ctx.clean_entity_name_fn(ent)
            line_ent_norm = self.ctx.clean_entity_name_fn(line_txt)
            if (
                tail_num is not None
                and (raw_num is None or tail_num == raw_num)
                and ent_norm
                and ent_norm in line_ent_norm
            ):
                target_num = tail_num
                is_row_span_line = True
        if target_num is None:
            return None

        sha = line_ref.get("source_sha256")
        exact_cands: list[Mapping[str, Any]] = []
        row_span_cands: list[tuple[str, int, int, Mapping[str, Any]]] = []
        for r_o in self.ctx.refs.values():
            if (
                not isinstance(r_o, Mapping)
                or clean(r_o.get("kind")) != "pdf_cell"
                or not _is_strict_int(r_o.get("page"))
                or r_o["page"] != pg
                or not _is_strict_int(r_o.get("row"))
                or r_o["row"] < 0
                or not _is_strict_int(r_o.get("col"))
                or r_o["col"] < 0
            ):
                continue
            if sha and r_o.get("source_sha256") and r_o.get("source_sha256") != sha:
                continue
            tk = self._ref_tkey(r_o)
            if not tk:
                continue
            cb = self._valid_pdf_box(r_o, sha=sha, page=pg, table=tk)
            if not cb:
                continue
            if self._parse_cip_cell_number(r_o.get("text")) != target_num:
                continue
            if (
                not is_row_span_line
                and cb[0] - 3.5 <= lb[0]
                and lb[2] <= cb[2] + 3.5
                and cb[1] - 3.0 <= lb[1]
                and lb[3] <= cb[3] + 3.0
            ):
                exact_cands.append(r_o)
            elif (
                abs(cb[1] - lb[1]) <= 3.5
                and abs(cb[3] - lb[3]) <= 3.5
                and lb[0] - 3.5 <= cb[0]
                and cb[2] <= lb[2] + 3.5
            ):
                row_span_cands.append((tk, r_o["row"], r_o["col"], r_o))

        if len(exact_cands) == 1:
            return exact_cands[0]
        if row_span_cands:
            tks_rows = {(tk_i, rw_i) for tk_i, rw_i, _, _ in row_span_cands}
            if len(tks_rows) == 1:
                row_span_cands.sort(key=lambda it: it[2])
                tk_s, rw_s, col_s, chosen_s = row_span_cands[-1]
                cb_s = self._valid_pdf_box(chosen_s, sha=sha, page=pg, table=tk_s)
                if cb_s and self._verify_row_stub_label(
                    table=tk_s,
                    c_pg=pg,
                    c_row=rw_s,
                    sha=sha,
                    row_box=cb_s,
                    min_balance_col=max(1, col_s),
                    expected_entity=ent,
                    require_geometry=False,
                ):
                    return chosen_s
        return None

    def _evaluate_pdf_three_line_borderless_cip_row(
        self,
        line_ref: Mapping[str, Any],
        f: dict[str, Any],
        val: Any,
        ent: str,
        *,
        expected_closing_date: str,
    ) -> tuple[bool, dict[str, Any], Any, str]:
        """Verify a current-period ``cip_balance`` row in a borderless three-line ``pdf_line`` table (``三线表``).

        Fails closed (``missing_cip_header_evidence`` / specific conflict reason) whenever verified closing
        ``pdf_line`` column headers, row stub label, unit scale, or carrying arithmetic are absent.
        """
        clean = self.ctx.clean_text_fn
        c_pg = line_ref.get("page")
        if clean(line_ref.get("kind")) != "pdf_line" or not _is_strict_int(c_pg) or c_pg <= 0:
            return False, f, val, "missing_cip_header_evidence"
        lb = _raw_finite_bbox(line_ref)
        if not lb:
            return False, f, val, "missing_cip_header_evidence"
        sha = line_ref.get("source_sha256")
        line_txt = clean(line_ref.get("text"))
        printed_num = self._parse_cip_cell_number(line_txt)
        is_row_span = False
        data_x0, data_x1 = lb[0], lb[2]
        if printed_num is None and line_txt:
            toks = line_txt.split()
            tail_num = self._parse_cip_cell_number(toks[-1]) if toks else None
            raw_num = self._parse_cip_cell_number(f.get("_raw_value"))
            ent_norm_chk = self.ctx.clean_entity_name_fn(ent)
            if (
                tail_num is not None
                and (raw_num is None or tail_num == raw_num)
                and ent_norm_chk
                and ent_norm_chk in self.ctx.clean_entity_name_fn(line_txt)
            ):
                printed_num = tail_num
                is_row_span = True
                data_x0 = max(lb[0], lb[2] - 72.0)
        if printed_num is None:
            return False, f, val, "cip_printed_value_mismatch"

        def _page_lines_and_cell_ys(pg_k: int) -> tuple[list[tuple[tuple[float, ...], Mapping[str, Any]]], list[tuple[float, float]]]:
            lns: list[tuple[tuple[float, ...], Mapping[str, Any]]] = []
            c_ys: list[tuple[float, float]] = []
            for r_o in self.ctx.refs.values():
                if not isinstance(r_o, Mapping) or not _is_strict_int(r_o.get("page")) or r_o["page"] != pg_k:
                    continue
                if sha and r_o.get("source_sha256") and r_o.get("source_sha256") != sha:
                    continue
                bb_o = _raw_finite_bbox(r_o)
                if not bb_o:
                    continue
                k_o = clean(r_o.get("kind"))
                if k_o == "pdf_cell":
                    c_ys.append((bb_o[1], bb_o[3]))
                elif k_o in ("pdf_line", "pdf_text"):
                    lns.append((bb_o, r_o))
            return lns, c_ys

        def _find_leaf_band(
            lns: Sequence[tuple[tuple[float, ...], Mapping[str, Any]]],
            *,
            min_y0: float,
            max_y1: float,
        ) -> list[tuple[tuple[float, ...], str, Mapping[str, Any]]]:
            leaf_cands = [
                (bb_o, role_o, r_o)
                for bb_o, r_o in lns
                if bb_o[1] >= min_y0 - 0.5
                and bb_o[3] <= max_y1 + 1.0
                and (role_o := self._lookup_leaf_role(r_o.get("text"))) is not None
            ]
            if len(leaf_cands) < 2:
                return []
            leaf_cands.sort(key=lambda it: it[0][1])
            bands: list[list[tuple[tuple[float, ...], str, Mapping[str, Any]]]] = []
            for item in leaf_cands:
                if bands and abs(item[0][1] - bands[-1][0][0][1]) <= 4.5:
                    bands[-1].append(item)
                else:
                    bands.append([item])
            valid_bands = [b for b in bands if len(b) >= 2]
            if not valid_bands:
                return []
            chosen_b = valid_bands[-1]
            chosen_b.sort(key=lambda it: it[0][0])
            return chosen_b

        cur_lines, cur_cell_ys = _page_lines_and_cell_ys(c_pg)
        prev_cell_bot_cur = max((y1 for _, y1 in cur_cell_ys if y1 <= lb[1] + 0.5), default=float("-inf"))
        h_pg = c_pg
        h_lines = cur_lines
        prev_cell_bot_h = prev_cell_bot_cur
        leaf_band = _find_leaf_band(cur_lines, min_y0=max(0.0, prev_cell_bot_cur), max_y1=lb[1])
        if not leaf_band and c_pg > 1 and prev_cell_bot_cur == float("-inf") and lb[1] <= 300.0:
            prev_lines, prev_cell_ys = _page_lines_and_cell_ys(c_pg - 1)
            last_cell_bot_prev = max((y1 for _, y1 in prev_cell_ys), default=0.0)
            cand_prev_band = _find_leaf_band(prev_lines, min_y0=last_cell_bot_prev, max_y1=10_000.0)
            if cand_prev_band:
                h_pg = c_pg - 1
                h_lines = prev_lines
                prev_cell_bot_h = last_cell_bot_prev
                leaf_band = cand_prev_band

        if not leaf_band:
            return False, f, val, "missing_cip_header_evidence"

        # Partition leaf_band into contiguous (gross[, allow], net) carrying blocks.
        blocks: list[list[tuple[tuple[float, ...], str, Mapping[str, Any]]]] = []
        bi = 0
        while bi < len(leaf_band):
            c3 = leaf_band[bi : bi + 3]
            c2 = leaf_band[bi : bi + 2]
            if len(c3) == 3 and [x[1] for x in c3] == [
                "gross_carrying_amount",
                "impairment_allowance",
                "net_carrying_amount",
            ]:
                blocks.append(c3)
                bi += 3
            elif len(c2) == 2 and [x[1] for x in c2] == [
                "gross_carrying_amount",
                "net_carrying_amount",
            ]:
                blocks.append(c2)
                bi += 2
            else:
                return False, f, val, "incomplete_cip_carrying_columns"

        matched_leaf: Optional[tuple[int, tuple[float, ...], str, Mapping[str, Any]]] = None
        for b_idx, blk in enumerate(blocks):
            for l_bb, l_role, l_ref in blk:
                ov = min(data_x1, l_bb[2]) - max(data_x0, l_bb[0])
                min_w = min(max(1.0, data_x1 - data_x0), max(1.0, l_bb[2] - l_bb[0]))
                if ov >= 0.4 * min_w:
                    if matched_leaf is not None:
                        return False, f, val, "ambiguous_duplicate_cip_header_columns"
                    matched_leaf = (b_idx, l_bb, l_role, l_ref)
        if matched_leaf is None:
            return False, f, val, "missing_cip_header_evidence"

        blk_idx, _, self_role, _ = matched_leaf
        if self_role == "impairment_allowance":
            return False, f, val, "cip_impairment_allowance_not_balance"

        chosen_blk = blocks[blk_idx]
        blk_x0 = chosen_blk[0][0][0]
        blk_x1 = chosen_blk[-1][0][2]
        leaf_top_y = min(x[0][1] for x in chosen_blk)

        # If header_ref_id was cited, require it to lie on h_pg in the header region above leaf_band.
        h_rid = clean(f.get("header_ref_id"))
        if h_rid:
            h_ref_o = self.ctx.refs.get(h_rid)
            h_bb_o = _raw_finite_bbox(h_ref_o) if isinstance(h_ref_o, Mapping) else ()
            if (
                not isinstance(h_ref_o, Mapping)
                or h_ref_o.get("page") != h_pg
                or not h_bb_o
                or h_bb_o[2] < blk_x0 - 5.0
                or h_bb_o[0] > blk_x1 + 5.0
            ):
                return False, f, val, "misaligned_cip_leaf_header"

        # Locate unique parent period pdf_line governing chosen_blk.
        blk_parents: list[tuple[tuple[float, ...], str]] = []
        for pb_o, pr_o in h_lines:
            if not (-2.0 <= (leaf_top_y - pb_o[3]) <= 26.0):
                continue
            ptxt = clean(pr_o.get("text"))
            if (
                not ptxt
                or self._is_unit_declaration_text(ptxt)
                or self._is_project_name_header_text(ptxt)
                or self._is_serial_header_text(ptxt)
                or self._lookup_leaf_role(ptxt) is not None
            ):
                continue
            if pb_o[2] > blk_x0 - 5.0 and pb_o[0] < blk_x1 + 5.0:
                blk_parents.append((pb_o, ptxt))
        if len(blk_parents) != 1:
            return False, f, val, "unverified_cip_parent_header"

        parent_bb, parent_txt = blk_parents[0]
        is_op_p = self._is_opening_header_text(parent_txt)
        is_cl_p = self._is_closing_header_text(parent_txt)
        if is_op_p and is_cl_p:
            return False, f, val, "ambiguous_dual_cip_period_header"
        if is_op_p:
            return False, f, val, "cip_opening_column_conflicts_with_closing_period"
        eff_dp, err_dp = _resolve_header_effective_date(
            parent_txt,
            clean,
            allow_range_end=False,
            reject_extra_digits=True,
        )
        if err_dp or (eff_dp is not None and expected_closing_date and eff_dp != expected_closing_date):
            return False, f, val, "cip_header_date_conflict"
        yrs_p = _extract_standalone_header_years(parent_txt, clean)
        if (
            yrs_p
            and expected_closing_date
            and _is_valid_iso_calendar_date(expected_closing_date)
            and any(y != int(expected_closing_date[:4]) for y in yrs_p)
        ):
            return False, f, val, "cip_header_date_conflict"
        if not (is_cl_p or (eff_dp is not None and expected_closing_date and eff_dp == expected_closing_date)):
            return False, f, val, "unverified_closing_cip_cell"

        # Verify project stub label on c_pg to the left of blocks[0] first so table x-span is bounded.
        first_blk_x0 = blocks[0][0][0][0]
        row_mid_y = 0.5 * (lb[1] + lb[3])
        stub_parts: list[tuple[float, str]] = []
        stub_x0s: list[float] = []
        if is_row_span:
            stub_parts.append((lb[1], line_txt.rsplit(None, 1)[0]))
            stub_x0s.append(lb[0])
        for sb_o, sr_o in cur_lines:
            if sr_o is line_ref or sb_o[0] >= first_blk_x0 - 5.0:
                continue
            if abs(0.5 * (sb_o[1] + sb_o[3]) - row_mid_y) <= 12.0:
                stxt = clean(sr_o.get("text"))
                if stxt and self._parse_cip_cell_number(stxt) is None:
                    stub_parts.append((sb_o[1], stxt))
                    stub_x0s.append(sb_o[0])
        stub_parts.sort(key=lambda it: it[0])
        joined_stub = self.ctx.clean_entity_name_fn("".join(t for _, t in stub_parts))
        ent_norm = self.ctx.clean_entity_name_fn(ent)
        if not ent_norm or not joined_stub or (ent_norm not in joined_stub and joined_stub not in ent_norm):
            return False, f, val, "cip_row_label_unverified"

        leaf_max_y1 = max(x[0][3] for blk_o in blocks for x in blk_o)
        hdr_stub_x0s = [
            hb_s[0]
            for hb_s, hr_s in h_lines
            if hb_s[0] < first_blk_x0 - 5.0
            and parent_bb[1] - 6.0 <= hb_s[1] <= leaf_max_y1 + 4.0
            and (
                self._is_project_name_header_text(hr_s.get("text"))
                or self._is_serial_header_text(hr_s.get("text"))
            )
        ]
        all_leaf_boxes = [x[0] for blk_o in blocks for x in blk_o]
        same_row_data_x1s = [
            rb_d[2]
            for rb_d, rr_d in cur_lines
            if abs(rb_d[1] - lb[1]) <= 3.0
            and abs(rb_d[3] - lb[3]) <= 3.0
            and self._parse_cip_cell_number(rr_d.get("text")) is not None
            and any(
                min(rb_d[2], l_b[2]) - max(rb_d[0], l_b[0])
                >= 0.4 * min(max(1.0, rb_d[2] - rb_d[0]), max(1.0, l_b[2] - l_b[0]))
                for l_b in all_leaf_boxes
            )
        ]
        base_x1_3l = max([blocks[-1][-1][0][2], parent_bb[2], lb[2], *same_row_data_x1s])
        right_wall_x0 = float("inf")
        for hb_r, hr_r in h_lines:
            if hb_r[0] < base_x1_3l - 2.0 or not (parent_bb[1] - 8.0 <= hb_r[1] <= leaf_max_y1 + 6.0):
                continue
            ht_r = clean(hr_r.get("text"))
            if not ht_r:
                continue
            nt_r = (
                _strip_cjk_wrap_spaces(
                    unicodedata.normalize("NFKC", ht_r).translate(self.ctx.trad_to_simp)
                )
                .casefold()
                .replace(" ", "")
            )
            r_dts, _, _ = _parse_cip_header_dates(ht_r, clean)
            is_dup_closing_r = (
                (self._is_closing_header_text(ht_r) and not self._is_opening_header_text(ht_r))
                or bool(
                    r_dts
                    and self._req_filing_end
                    and any(d >= self._req_filing_end for d in r_dts)
                    and not self._is_opening_header_text(ht_r)
                )
            )
            if (
                self._is_project_name_header_text(ht_r)
                or self._is_serial_header_text(ht_r)
                or any(bad_kw in nt_r for bad_kw in _CIP_NON_CIP_TABLE_HDR_KWS)
                or is_dup_closing_r
            ):
                right_wall_x0 = min(right_wall_x0, hb_r[0])
        for rb_r, rr_r in cur_lines:
            if rb_r[0] < base_x1_3l + 2.0 or abs(rb_r[1] - lb[1]) > 4.0:
                continue
            rt_r = clean(rr_r.get("text"))
            if rt_r and rt_r not in {"-", "—", "–", "−", "--"} and self._parse_cip_cell_number(rt_r) is None:
                right_wall_x0 = min(right_wall_x0, rb_r[0])

        same_band_period_x1s: list[float] = []
        if len(blocks) == 1:
            for pb_s, pr_s in h_lines:
                if abs(pb_s[1] - parent_bb[1]) > 4.5:
                    continue
                if not (base_x1_3l - 2.0 <= pb_s[0] <= min(right_wall_x0 - 2.0, base_x1_3l + 160.0)):
                    continue
                if pb_s[2] > right_wall_x0 - 2.0:
                    continue
                pt_s = clean(pr_s.get("text"))
                p_dts_s, p_bad_s, _ = _parse_cip_header_dates(pt_s, clean)
                if p_bad_s:
                    continue
                is_comp_open_s = (
                    (self._is_opening_header_text(pt_s) and not self._is_closing_header_text(pt_s))
                    or bool(
                        p_dts_s
                        and self._req_filing_end
                        and all(d < self._req_filing_end for d in p_dts_s)
                        and not self._is_closing_header_text(pt_s)
                    )
                )
                if is_comp_open_s:
                    same_band_period_x1s.append(pb_s[2])

        tbl_x0_3l = min([first_blk_x0, parent_bb[0], data_x0, *stub_x0s, *hdr_stub_x0s])
        tbl_x1_3l = max([base_x1_3l, *same_band_period_x1s])
        eff_right_bound_3l = min(tbl_x1_3l + 8.0, right_wall_x0 - 2.0)

        # Verify unit banner & numeric scale strictly within the pre-header window AND isolated table x-span on h_pg.
        witnessed_sc: set[int] = set()
        for ub_o, ur_o in h_lines:
            if (
                ub_o[1] >= prev_cell_bot_h - 0.5
                and 0.0 <= (parent_bb[1] - ub_o[3]) <= 40.0
                and ub_o[0] < eff_right_bound_3l
                and min(ub_o[2], eff_right_bound_3l) > max(ub_o[0], tbl_x0_3l - 8.0)
            ):
                sc_cand = self._extract_explicit_unit_scale(ur_o.get("text"))
                if sc_cand is not None:
                    witnessed_sc.add(sc_cand)
        if len(witnessed_sc) > 1:
            return False, f, val, "cip_table_unit_conflict"
        u_rid = clean(f.get("unit_ref_id"))
        if u_rid:
            u_ref_o = self.ctx.refs.get(u_rid)
            u_bb_o = _raw_finite_bbox(u_ref_o) if isinstance(u_ref_o, Mapping) else ()
            sc_u = self._extract_explicit_unit_scale(u_ref_o.get("text")) if isinstance(u_ref_o, Mapping) else None
            if (
                not isinstance(u_ref_o, Mapping)
                or u_ref_o.get("page") != h_pg
                or not u_bb_o
                or u_bb_o[1] < prev_cell_bot_h - 0.5
                or not (-2.0 <= (parent_bb[1] - u_bb_o[3]) <= 45.0)
                or u_bb_o[0] >= eff_right_bound_3l
                or min(u_bb_o[2], eff_right_bound_3l) <= max(u_bb_o[0], tbl_x0_3l - 8.0)
                or sc_u is None
                or (witnessed_sc and sc_u not in witnessed_sc)
            ):
                return False, f, val, "cip_remap_scale_mismatch"
            witnessed_sc = {sc_u}

        sub_val = self.ctx.parse_number_fn(f.get("_value"))
        if sub_val is None:
            return False, f, val, "cip_printed_value_mismatch"
        if f.get("_raw_value") is not None and clean(f.get("_raw_value")) != "":
            if self._parse_cip_cell_number(f.get("_raw_value")) != printed_num:
                return False, f, val, "cip_printed_value_mismatch"
        _, f_unit_sc = self.ctx.extract_scale_info_fn(f.get("_unit"))
        f_unit_sc = max(1, int(f_unit_sc))
        scale_mult = Decimal(1)
        if sub_val == printed_num:
            if witnessed_sc and f_unit_sc not in witnessed_sc:
                return False, f, val, "cip_remap_scale_mismatch"
        else:
            if printed_num == 0 or (sub_val > 0) != (printed_num > 0):
                return False, f, val, "cip_printed_value_mismatch"
            matched_m = [
                tbl_sc // f_unit_sc
                for tbl_sc in witnessed_sc
                if tbl_sc > f_unit_sc
                and tbl_sc % f_unit_sc == 0
                and (tbl_sc // f_unit_sc) in _CIP_VERIFIED_SCALE_POWERS
                and sub_val == printed_num * Decimal(tbl_sc // f_unit_sc)
            ]
            if len(matched_m) != 1:
                return False, f, val, "cip_printed_value_mismatch"
            scale_mult = Decimal(matched_m[0])

        # Evaluate carrying amounts across same-y-row sibling pdf_lines under chosen_blk.
        amounts_ln: dict[str, Optional[Decimal]] = {}
        cells_by_role_ln: dict[str, Mapping[str, Any]] = {}
        for l_bb, l_role, _ in chosen_blk:
            if l_role == self_role:
                amounts_ln[l_role] = printed_num
                cells_by_role_ln[l_role] = line_ref
                continue
            sib_matches: list[tuple[Decimal, Mapping[str, Any]]] = []
            for rb_o, rr_o in cur_lines:
                if rr_o is line_ref:
                    continue
                if abs(rb_o[1] - lb[1]) > 3.0 or abs(rb_o[3] - lb[3]) > 3.0:
                    continue
                ov_s = min(rb_o[2], l_bb[2]) - max(rb_o[0], l_bb[0])
                min_ws = min(max(1.0, rb_o[2] - rb_o[0]), max(1.0, l_bb[2] - l_bb[0]))
                if ov_s < 0.4 * min_ws:
                    continue
                rtxt = clean(rr_o.get("text"))
                rnum = (
                    Decimal(0)
                    if l_role == "impairment_allowance" and rtxt in {"", "-", "—", "–", "−", "--"}
                    else self._parse_cip_cell_number(rtxt)
                )
                if rnum is not None:
                    sib_matches.append((rnum, rr_o))
            if len(sib_matches) > 1:
                return False, f, val, "ambiguous_cip_row_cell_column"
            if len(sib_matches) == 1:
                amounts_ln[l_role] = sib_matches[0][0]
                cells_by_role_ln[l_role] = sib_matches[0][1]
            else:
                amounts_ln[l_role] = Decimal(0) if l_role == "impairment_allowance" else None

        ok_ln, chosen_v_ln, chosen_ref_ln, err_ln = self._evaluate_carrying_amounts(
            leaf_role=self_role,
            cell=line_ref,
            has_allowance_col=(len(chosen_blk) == 3),
            amounts=amounts_ln,
            cells_by_role=cells_by_role_ln,
        )
        if not ok_ln or chosen_v_ln is None or chosen_ref_ln is None:
            return False, f, val, err_ln or "unverified_closing_cip_cell"
        scaled_ln = chosen_v_ln * scale_mult
        if chosen_ref_ln is not line_ref or scaled_ln != sub_val:
            val = scaled_ln
            f = {
                **f,
                "_value": scaled_ln,
                "_raw_value": chosen_ref_ln.get("text"),
                "_ref_id": chosen_ref_ln.get("ref_id") or f["_ref_id"],
            }
        return True, f, val, ""

    def _extract_ixbrl_native_numeric_info(
        self,
        cell_ref: Mapping[str, Any],
        *,
        allow_zero_dash: bool = False,
    ) -> tuple[bool, Optional[Decimal], Optional[str], str, str]:
        """Validate native iXBRL metadata on ``cell_ref`` and return ``(ok, scaled_val, instant_date, iso_ccy, reason)``."""
        clean = self.ctx.clean_text_fn
        ixm = cell_ref.get("ixbrl_meta")
        if not isinstance(ixm, Mapping):
            return False, None, None, "", "unverified_ixbrl_cip_fact"
        tag_t = clean(ixm.get("tag_type") or ixm.get("ix_tag") or ixm.get("tag")).casefold()
        if "nonnumeric" in tag_t or ixm.get("is_numeric") is False:
            return False, None, None, "", "ixbrl_non_numeric_fact"

        raw_txt = clean(ixm.get("raw_text")) if ixm.get("raw_text") is not None else clean(cell_ref.get("text"))
        if not raw_txt:
            raw_txt = clean(cell_ref.get("text"))
        sv = self.ctx.parse_number_fn(ixm.get("scaled_value"))
        if sv is None:
            return False, None, None, "", "cip_printed_value_mismatch"

        raw_num = self._parse_cip_cell_number(raw_txt)
        if raw_num is None:
            if allow_zero_dash and raw_txt in {"-", "—", "–", "−", "--"} and sv == 0:
                raw_num = Decimal(0)
            else:
                return False, None, None, "", "cip_printed_value_mismatch"

        sign_s = clean(ixm.get("sign"))
        if sign_s == "-" and sv > 0:
            return False, None, None, "", "cip_printed_value_mismatch"
        if raw_num == 0:
            if sv != 0:
                return False, None, None, "", "cip_printed_value_mismatch"
        else:
            sc_attr = ixm.get("scale")
            if sc_attr is not None and not isinstance(sc_attr, bool):
                try:
                    sc_pow = int(sc_attr)
                except (TypeError, ValueError):
                    return False, None, None, "", "cip_printed_value_mismatch"
                exp_mag = abs(raw_num) * (Decimal(10) ** sc_pow)
                if abs(abs(sv) - exp_mag) > Decimal("0.01"):
                    return False, None, None, "", "cip_printed_value_mismatch"
            else:
                abs_sv = abs(sv)
                abs_pr = abs(raw_num)
                if abs_sv != abs_pr:
                    if abs_sv < abs_pr or abs_sv % abs_pr != 0 or int(abs_sv // abs_pr) not in _CIP_VERIFIED_SCALE_POWERS:
                        return False, None, None, "", "cip_printed_value_mismatch"

        ctx_ref_s = clean(ixm.get("context_ref") or ixm.get("contextRef"))
        per = ixm.get("period")
        if ixm.get("context_resolved") is False or (ctx_ref_s and per is None) or not isinstance(per, Mapping):
            return False, None, None, "", "invalid_ixbrl_period_date"
        inst_raw = clean(per.get("instant"))
        start_raw = clean(per.get("start_date"))
        end_raw = clean(per.get("end_date"))
        if (
            (inst_raw and not _is_valid_iso_calendar_date(inst_raw[:10]))
            or start_raw
            or (end_raw and not inst_raw)
        ):
            return False, None, None, "", "ixbrl_authoritative_period_conflict"
        if not inst_raw:
            return False, None, None, "", "invalid_ixbrl_period_date"
        inst_dt: Optional[str] = inst_raw[:10]

        unit_ref_s = clean(ixm.get("unit_ref") or ixm.get("unitRef"))
        raw_unit_s = clean(ixm.get("unit"))
        ix_ccy = _extract_ixbrl_iso_currency(raw_unit_s, clean)
        if (unit_ref_s and not raw_unit_s) or not ix_ccy or ix_ccy == "__NON_MONETARY__":
            return False, None, None, "", "cip_table_unit_conflict"
        return True, sv, inst_dt, ix_ccy, ""

    def _compute_html_target_cell_value(
        self,
        target_cell: Mapping[str, Any],
        *,
        f: Mapping[str, Any],
        default_scale_mult: Decimal,
    ) -> Optional[Decimal]:
        """Compute target cell value in ``f['_unit']``, using native ``scaled_value`` when ``target_cell`` is iXBRL."""
        clean = self.ctx.clean_text_fn
        if clean(target_cell.get("kind")) == "ixbrl_fact" or isinstance(target_cell.get("ixbrl_meta"), Mapping):
            ok_ix, sv_ix, _, _, _ = self._extract_ixbrl_native_numeric_info(target_cell, allow_zero_dash=False)
            if not ok_ix or sv_ix is None or sv_ix < 0:
                return None
            _, f_unit_sc = self.ctx.extract_scale_info_fn(f.get("_unit"))
            f_unit_sc = max(1, int(f_unit_sc))
            return sv_ix / Decimal(f_unit_sc)
        pr_num = self._parse_cip_cell_number(target_cell.get("text"))
        if pr_num is None:
            return None
        return pr_num * default_scale_mult

    def _verify_standalone_non_table_ixbrl_cip_fact(
        self,
        cip_ref: Any,
        f: Mapping[str, Any],
        *,
        ix_meta: Optional[Mapping[str, Any]],
        ix_is_instant: bool,
        ix_auth_end: str,
        expected_period_end: str,
        is_comparative: bool,
    ) -> tuple[bool, str]:
        """Fail-closed verifier for genuinely standalone (non-table) narrative ``ixbrl_fact`` CIP balances."""
        clean = self.ctx.clean_text_fn
        default_non_cell_err = (
            "unverified_comparative_cip_non_cell_ref" if is_comparative else "missing_cip_header_evidence"
        )
        if not isinstance(cip_ref, Mapping) or clean(cip_ref.get("kind")) != "ixbrl_fact":
            return False, default_non_cell_err
        dom_s = clean(cip_ref.get("dom_id"))
        if (
            cip_ref.get("row") is not None
            or cip_ref.get("col") is not None
            or bool(clean(cip_ref.get("table_id")))
            or bool(self._ref_tkey(cip_ref))
            or ":" in dom_s
            or "#" in dom_s
            or bool(cip_ref.get("header_paths"))
            or bool(clean(cip_ref.get("column_header")))
            or bool(clean(cip_ref.get("col_header")))
            or not isinstance(ix_meta, Mapping)
            or ix_meta.get("row") is not None
            or ix_meta.get("col") is not None
            or bool(clean(ix_meta.get("table_id")))
            or bool(ix_meta.get("header_paths"))
        ):
            return False, default_non_cell_err
        if clean(f.get("header_ref_id")) or clean(f.get("unit_ref_id")):
            return False, default_non_cell_err
        if not ix_is_instant or not ix_auth_end or ix_auth_end != expected_period_end:
            return False, default_non_cell_err

        ok_ix, ix_scaled_num, inst_dt, ix_ccy, ix_err = self._extract_ixbrl_native_numeric_info(
            cip_ref,
            allow_zero_dash=False,
        )
        if not ok_ix or ix_scaled_num is None:
            return False, ix_err or "cip_printed_value_mismatch"
        if inst_dt != expected_period_end:
            return False, "ixbrl_authoritative_period_conflict"
        if ix_scaled_num < 0:
            return False, "cip_printed_value_mismatch"

        concept_raw = clean(ix_meta.get("concept") or ix_meta.get("name"))
        local_stem = _normalize_ixbrl_local_concept_stem(concept_raw, clean, self.ctx.trad_to_simp)
        if (
            not local_stem
            or any(bad_tok in local_stem for bad_tok in _CIP_STANDALONE_IXBRL_CONCEPT_FORBID)
            or local_stem not in _CIP_STANDALONE_IXBRL_EXACT_LOCAL_STEMS
        ):
            return False, "unverified_ixbrl_cip_concept"

        raw_src = clean(ix_meta.get("raw_text")) if ix_meta.get("raw_text") is not None else clean(cip_ref.get("text"))
        if not raw_src:
            raw_src = clean(cip_ref.get("text"))
        ix_raw_num = self._parse_cip_cell_number(raw_src)
        if ix_raw_num is None:
            return False, "cip_printed_value_mismatch"
        raw_field = clean(f.get("_raw_value"))
        if raw_field and self._parse_cip_cell_number(raw_field) != ix_raw_num:
            return False, "cip_printed_value_mismatch"

        f_ccy = _normalize_cip_iso_currency(f.get("_currency"), clean)
        raw_sub_ccy = _normalize_cip_iso_currency(
            f.get("currency") or f.get("currency_unit") or f.get("_currency"),
            clean,
        )
        if ix_ccy and ((f_ccy and ix_ccy != f_ccy) or (raw_sub_ccy and ix_ccy != raw_sub_ccy)):
            return False, "cip_table_unit_conflict"

        sub_num = self.ctx.parse_number_fn(f.get("_value"))
        if sub_num is None:
            return False, "cip_printed_value_mismatch"
        _, f_unit_sc = self.ctx.extract_scale_info_fn(f.get("_unit"))
        f_unit_sc = max(1, int(f_unit_sc))
        if sub_num * Decimal(f_unit_sc) != ix_scaled_num:
            return False, "cip_printed_value_mismatch"
        raw_sub_val = self.ctx.parse_number_fn(f.get("value") if f.get("value") is not None else f.get("_value"))
        raw_sub_unit = clean(f.get("unit") or f.get("amount_unit") or f.get("_unit"))
        _, raw_sub_unit_sc = self.ctx.extract_scale_info_fn(raw_sub_unit)
        raw_sub_unit_sc = max(1, int(raw_sub_unit_sc))
        if raw_sub_val is None or raw_sub_val * Decimal(raw_sub_unit_sc) != ix_scaled_num:
            return False, "cip_printed_value_mismatch"
        return True, ""

    def _verify_ixbrl_or_table_submission_scale(
        self,
        f: Mapping[str, Any],
        cip_ref: Mapping[str, Any],
        *,
        htk: str,
        ix_meta: Optional[Mapping[str, Any]],
    ) -> tuple[bool, Decimal, str]:
        """Verify printed or pre-scaled HTML / HTML-iXBRL submission value and return scale multiplier."""
        clean = self.ctx.clean_text_fn
        eff_ix = ix_meta if isinstance(ix_meta, Mapping) else (
            cip_ref.get("ixbrl_meta") if isinstance(cip_ref.get("ixbrl_meta"), Mapping) else None
        )
        if isinstance(eff_ix, Mapping) or clean(cip_ref.get("kind")) == "ixbrl_fact":
            ok_ix, ix_scaled_num, _, ix_ccy, ix_err = self._extract_ixbrl_native_numeric_info(
                cip_ref,
                allow_zero_dash=False,
            )
            if not ok_ix or ix_scaled_num is None or ix_scaled_num < 0:
                return False, Decimal(1), ix_err or "cip_printed_value_mismatch"
            f_ccy = _normalize_cip_iso_currency(f.get("_currency"), clean)
            raw_sub_ccy = _normalize_cip_iso_currency(
                f.get("currency") or f.get("currency_unit") or f.get("_currency"),
                clean,
            )
            if ix_ccy and ((f_ccy and ix_ccy != f_ccy) or (raw_sub_ccy and ix_ccy != raw_sub_ccy)):
                return False, Decimal(1), "cip_table_unit_conflict"
            orig_printed = self._parse_cip_cell_number(
                cip_ref.get("text") or (eff_ix.get("raw_text") if isinstance(eff_ix, Mapping) else None)
            )
            if orig_printed is None:
                return False, Decimal(1), "cip_printed_value_mismatch"
            raw_field = clean(f.get("_raw_value"))
            if raw_field and self._parse_cip_cell_number(raw_field) != orig_printed:
                return False, Decimal(1), "cip_printed_value_mismatch"
            sub_num = self.ctx.parse_number_fn(f.get("_value"))
            if sub_num is None:
                return False, Decimal(1), "cip_printed_value_mismatch"
            _, f_unit_sc = self.ctx.extract_scale_info_fn(f.get("_unit"))
            f_unit_sc = max(1, int(f_unit_sc))
            if sub_num * Decimal(f_unit_sc) != ix_scaled_num:
                return False, Decimal(1), "cip_printed_value_mismatch"
            raw_sub_val = self.ctx.parse_number_fn(f.get("value") if f.get("value") is not None else f.get("_value"))
            raw_sub_unit = clean(f.get("unit") or f.get("amount_unit") or f.get("_unit"))
            _, raw_sub_unit_sc = self.ctx.extract_scale_info_fn(raw_sub_unit)
            raw_sub_unit_sc = max(1, int(raw_sub_unit_sc))
            if raw_sub_val is None or raw_sub_val * Decimal(raw_sub_unit_sc) != ix_scaled_num:
                return False, Decimal(1), "cip_printed_value_mismatch"
            if clean(f.get("unit_ref_id")):
                ok_u, _, err_u = self._verify_printed_or_prescaled_submission(
                    f,
                    cip_ref,
                    tables=(htk,),
                    pages=(),
                    allow_prescaled=True,
                    is_remap=False,
                )
                if not ok_u:
                    return False, Decimal(1), err_u or "cip_remap_scale_mismatch"
            if orig_printed == 0:
                return True, Decimal(1), ""
            return True, sub_num / orig_printed, ""

        ok_pr, mult_pr, err_pr = self._verify_printed_or_prescaled_submission(
            f,
            cip_ref,
            tables=(htk,),
            pages=(),
            allow_prescaled=True,
            is_remap=False,
        )
        if ok_pr:
            return True, mult_pr, ""
        return False, Decimal(1), err_pr or "cip_printed_value_mismatch"

    def _collect_html_column_governing_headers(
        self,
        *,
        htk: str,
        c_row: int,
        c_col: int,
        cell_ref: Optional[Mapping[str, Any]] = None,
    ) -> list[str]:
        """Collect governing column header strings for an HTML table cell ``(htk, c_row, c_col)``."""
        clean = self.ctx.clean_text_fn
        gov_txts: list[str] = []
        if htk and c_row >= 1:
            hdr_rows = self._table_header_row_indices(htk, c_row)
            table_max_col = max(
                (
                    int(c.get("col"))
                    for r_i in (*hdr_rows, c_row)
                    for c in self._cells_by_tkey_row.get((htk, r_i), ())
                    if _is_strict_int(c.get("col"))
                ),
                default=c_col,
            )
            for hr_i in hdr_rows:
                raw_band = self._cells_by_tkey_row.get((htk, hr_i), ())
                band = sorted(
                    (
                        c
                        for c in raw_band
                        if _is_strict_int(c.get("col"))
                        and not self._is_banner_header_cell(c, raw_band, table_max_col)
                    ),
                    key=lambda c: int(c["col"]),
                )
                if not band:
                    continue
                exact = [clean(c.get("text")) for c in band if c["col"] == c_col and clean(c.get("text"))]
                if exact:
                    gov_txts.extend(exact)
                elif len(band) <= table_max_col:
                    nearest = ""
                    for c in band:
                        if c["col"] <= c_col:
                            nearest = clean(c.get("text"))
                        else:
                            break
                    if nearest:
                        gov_txts.append(nearest)

        if isinstance(cell_ref, Mapping):
            hp_raw = cell_ref.get("header_paths")
            if isinstance(hp_raw, (list, tuple)):
                for item in hp_raw:
                    if isinstance(item, str):
                        t_i = clean(item)
                        if t_i and t_i not in gov_txts:
                            gov_txts.append(t_i)
                    elif isinstance(item, (list, tuple)):
                        for sub in item:
                            if isinstance(sub, str):
                                t_s = clean(sub)
                                if t_s and t_s not in gov_txts:
                                    gov_txts.append(t_s)
            for k_h in ("column_header", "col_header"):
                v_h = clean(cell_ref.get(k_h))
                if v_h and v_h not in gov_txts:
                    gov_txts.append(v_h)
        return gov_txts

    def _classify_html_column_period(
        self,
        gov_txts: Sequence[str],
        *,
        allow_range_end: bool,
    ) -> tuple[bool, bool, bool, bool, list[str], bool]:
        """Return ``(is_open_col, is_close_col, is_open_kw, is_close_kw, col_dates, has_bad_dt)``."""
        clean = self.ctx.clean_text_fn
        is_open_kw = any(self._is_opening_header_text(gt) for gt in gov_txts)
        is_close_kw = any(self._is_closing_header_text(gt) for gt in gov_txts)
        col_dates: list[str] = []
        col_years: list[int] = []
        has_bad_dt = False
        for gt in gov_txts:
            eff_d, dt_err = _resolve_header_effective_date(
                gt,
                clean,
                allow_range_end=allow_range_end,
                reject_extra_digits=False,
            )
            if dt_err:
                has_bad_dt = True
            elif eff_d is not None:
                col_dates.append(eff_d)
            for yr in _extract_standalone_header_years(gt, clean):
                if yr not in col_years:
                    col_years.append(yr)
        if not col_dates and not has_bad_dt and len(gov_txts) >= 2:
            for idx_g in range(len(gov_txts) - 1):
                if self._lookup_leaf_role(gov_txts[idx_g]) is not None or self._lookup_leaf_role(gov_txts[idx_g + 1]) is not None:
                    continue
                eff_pair, err_pair = _resolve_header_effective_date(
                    f"{gov_txts[idx_g]} {gov_txts[idx_g + 1]}",
                    clean,
                    allow_range_end=allow_range_end,
                    reject_extra_digits=False,
                )
                if not err_pair and eff_pair is not None:
                    col_dates.append(eff_pair)
                    col_years = [y for y in col_years if y != int(eff_pair[:4])]
        if len(set(col_years)) > 1 or (
            col_dates and col_years and any(int(d[:4]) != y for d in col_dates for y in col_years)
        ):
            has_bad_dt = True
        filing_valid = bool(self._req_filing_end and _is_valid_iso_calendar_date(self._req_filing_end))
        f_yr = int(self._req_filing_end[:4]) if filing_valid else 0
        if filing_valid and not col_dates and col_years and any(y > f_yr for y in col_years):
            has_bad_dt = True
        is_earlier_date = bool(
            filing_valid
            and not has_bad_dt
            and not is_close_kw
            and (
                (col_dates and all(d < self._req_filing_end for d in col_dates))
                or (not col_dates and col_years and all(y < f_yr for y in col_years))
            )
        )
        is_open_col = (is_open_kw and not is_close_kw) or is_earlier_date
        is_close_col = (is_close_kw and not is_open_kw) or bool(
            filing_valid
            and not has_bad_dt
            and col_dates
            and all(d == self._req_filing_end for d in col_dates)
            and not is_open_kw
        )
        return is_open_col, is_close_col, is_open_kw, is_close_kw, col_dates, has_bad_dt

    def _evaluate_html_carrying_group_with_ixbrl(
        self,
        *,
        leaf_role: str,
        cell: Mapping[str, Any],
        has_allowance_col: bool,
        amounts_h: Mapping[str, Optional[Decimal]],
        cells_by_role_h: Mapping[str, Mapping[str, Any]],
        expected_period_end: str,
        expected_currency: str,
    ) -> tuple[bool, Optional[Decimal], Optional[Mapping[str, Any]], str]:
        """Evaluate an HTML carrying group, enforcing native iXBRL period/currency/scale/sign parity when tagged."""
        clean = self.ctx.clean_text_fn
        has_any_ix = any(
            clean(rc.get("kind")) == "ixbrl_fact" or isinstance(rc.get("ixbrl_meta"), Mapping)
            for rc in cells_by_role_h.values()
        )
        if not has_any_ix:
            return self._evaluate_carrying_amounts(
                leaf_role=leaf_role,
                cell=cell,
                has_allowance_col=has_allowance_col,
                amounts=amounts_h,
                cells_by_role=cells_by_role_h,
            )

        exp_ccy = _normalize_cip_iso_currency(expected_currency, clean)
        native_amounts: dict[str, Optional[Decimal]] = {}
        seen_instants: set[str] = set()
        seen_ccys: set[str] = set()
        seen_entities: set[str] = set()
        missing_entity_roles: list[str] = []
        seen_dimensions: set[tuple[tuple[str, str], ...]] = set()
        missing_inst_roles: list[str] = []

        for rk in ("gross_carrying_amount", "impairment_allowance", "net_carrying_amount"):
            if rk == "impairment_allowance" and not has_allowance_col:
                continue
            rc_o = cells_by_role_h.get(rk)
            if rc_o is None:
                native_amounts[rk] = Decimal(0) if rk == "impairment_allowance" else None
                continue
            is_rc_ix = clean(rc_o.get("kind")) == "ixbrl_fact" or isinstance(rc_o.get("ixbrl_meta"), Mapping)
            if not is_rc_ix:
                if rk == "impairment_allowance" and amounts_h.get(rk) == Decimal(0):
                    native_amounts[rk] = Decimal(0)
                    continue
                return False, None, None, "cip_carrying_amount_mismatch"
            ok_rc, sv_rc, inst_rc, ccy_rc, err_rc = self._extract_ixbrl_native_numeric_info(
                rc_o,
                allow_zero_dash=(rk == "impairment_allowance"),
            )
            if not ok_rc or sv_rc is None:
                return False, None, None, err_rc or "cip_carrying_amount_mismatch"
            if rk in {"gross_carrying_amount", "net_carrying_amount"} and sv_rc < 0:
                return False, None, None, "cip_carrying_amount_mismatch"
            ixm_rc = rc_o.get("ixbrl_meta") if isinstance(rc_o.get("ixbrl_meta"), Mapping) else {}
            if not _is_compatible_html_carrying_role_concept(
                rk,
                ixm_rc.get("concept") or ixm_rc.get("name"),
                clean,
                self.ctx.trad_to_simp,
            ):
                return False, None, None, "unverified_ixbrl_cip_concept"
            ent_rc = _normalize_ixbrl_entity_token(ixm_rc.get("entity"), clean)
            if ent_rc:
                seen_entities.add(ent_rc)
            else:
                missing_entity_roles.append(rk)
            dims_rc = _canonicalize_ixbrl_dimensions(ixm_rc.get("dimensions"), clean)
            if dims_rc is None:
                return False, None, None, "ixbrl_context_dimension_conflict"
            seen_dimensions.add(dims_rc)
            if inst_rc is not None:
                seen_instants.add(inst_rc)
            else:
                missing_inst_roles.append(rk)
            if ccy_rc:
                seen_ccys.add(ccy_rc)
            native_amounts[rk] = sv_rc

        if len(seen_entities) > 1 or (seen_entities and missing_entity_roles):
            return False, None, None, "ixbrl_context_entity_conflict"
        if len(seen_dimensions) > 1:
            return False, None, None, "ixbrl_context_dimension_conflict"
        if len(seen_instants) > 1 or (seen_instants and missing_inst_roles):
            return False, None, None, "cip_header_date_conflict"
        if seen_instants and expected_period_end and seen_instants != {expected_period_end}:
            return False, None, None, "cip_header_date_conflict"
        if len(seen_ccys) > 1 or (seen_ccys and exp_ccy and seen_ccys != {exp_ccy}):
            return False, None, None, "cip_table_unit_conflict"

        return self._evaluate_carrying_amounts(
            leaf_role=leaf_role,
            cell=cell,
            has_allowance_col=has_allowance_col,
            amounts=native_amounts,
            cells_by_role=cells_by_role_h,
        )

    def _find_verified_same_row_html_closing_cell(
        self,
        cell: Mapping[str, Any],
        htk: str,
        *,
        entity_name: str,
        expected_currency: str = "",
    ) -> Optional[Mapping[str, Any]]:
        """Locate the UNIQUE verified closing cell on ``(htk, cell['row'])`` for ``_req_filing_end``."""
        if not htk or not self._req_filing_end or not _is_valid_iso_calendar_date(self._req_filing_end):
            return None
        c_row, c_col = cell.get("row"), cell.get("col")
        if not _is_strict_int(c_row) or c_row < 1 or not _is_strict_int(c_col) or c_col < 0:
            return None
        hdr_rows = self._table_header_row_indices(htk, c_row)
        if not hdr_rows:
            return None

        all_cols = sorted(
            {
                int(c["col"])
                for r_i in (*hdr_rows, c_row)
                for c in self._cells_by_tkey_row.get((htk, r_i), ())
                if _is_strict_int(c.get("col"))
            }
        )
        if not all_cols:
            return None

        min_data_col = c_col
        closing_cand_cols: list[tuple[int, Optional[str]]] = []
        has_any_leaf_roles = False
        for col_k in all_cols:
            col_txts = self._collect_html_column_governing_headers(htk=htk, c_row=c_row, c_col=col_k)
            is_open_k, is_close_k, is_open_kw_k, _, dates_k, bad_dt_k = self._classify_html_column_period(
                col_txts,
                allow_range_end=True,
            )
            leaf_roles_k = [r_l for gt in col_txts if (r_l := self._lookup_leaf_role(gt)) is not None]
            if leaf_roles_k:
                has_any_leaf_roles = True
            has_mov_k = any(self._is_movement_header_text(gt) for gt in col_txts)
            has_attr_k = any(self._is_non_stub_attr_header_text(gt) for gt in col_txts)
            if is_open_k or is_close_k or dates_k or leaf_roles_k or has_mov_k or has_attr_k:
                min_data_col = min(min_data_col, col_k)
            if (
                col_k == c_col
                or bad_dt_k
                or is_open_k
                or is_open_kw_k
                or has_mov_k
                or not is_close_k
                or (dates_k and any(d != self._req_filing_end for d in dates_k))
            ):
                continue
            leaf_role_k = leaf_roles_k[-1] if len(set(leaf_roles_k)) == 1 else (None if not leaf_roles_k else "conflict")
            if leaf_role_k == "conflict":
                return None
            closing_cand_cols.append((col_k, leaf_role_k))

        if not closing_cand_cols:
            return None

        if not self._verify_row_stub_label(
            table=htk,
            c_pg=0,
            c_row=c_row,
            sha=None,
            row_box=(),
            min_balance_col=min_data_col,
            expected_entity=entity_name,
            require_geometry=False,
        ):
            return None

        row_cells = self._cells_by_tkey_row.get((htk, c_row), ())
        if has_any_leaf_roles or len(closing_cand_cols) >= 2:
            role_to_col: dict[str, int] = {}
            for col_k, role_k in closing_cand_cols:
                if role_k is None or role_k in role_to_col:
                    return None
                role_to_col[role_k] = col_k
            if set(role_to_col) not in (
                {"gross_carrying_amount", "impairment_allowance", "net_carrying_amount"},
                {"gross_carrying_amount", "net_carrying_amount"},
            ):
                return None
            ordered_roles = [rk for _, rk in sorted(((ck, rk) for rk, ck in role_to_col.items()), key=lambda x: x[0])]
            expected_roles = (
                ["gross_carrying_amount", "impairment_allowance", "net_carrying_amount"]
                if len(role_to_col) == 3
                else ["gross_carrying_amount", "net_carrying_amount"]
            )
            if ordered_roles != expected_roles:
                return None
            amounts_h: dict[str, Optional[Decimal]] = {}
            cells_by_role_h: dict[str, Mapping[str, Any]] = {}
            for rc in row_cells:
                rc_col = rc.get("col")
                if not _is_strict_int(rc_col):
                    continue
                for rk, ck in role_to_col.items():
                    if rc_col == ck:
                        if rk in amounts_h:
                            return None
                        txt_rc = self.ctx.clean_text_fn(rc.get("text"))
                        amounts_h[rk] = (
                            Decimal(0)
                            if rk == "impairment_allowance" and txt_rc in {"", "-", "—", "–", "−", "--"}
                            else self._parse_cip_cell_number(txt_rc)
                        )
                        cells_by_role_h[rk] = rc
            if "net_carrying_amount" not in cells_by_role_h:
                return None
            ok_h, _, chosen_h, _ = self._evaluate_html_carrying_group_with_ixbrl(
                leaf_role="net_carrying_amount",
                cell=cells_by_role_h["net_carrying_amount"],
                has_allowance_col=(len(role_to_col) == 3),
                amounts_h=amounts_h,
                cells_by_role_h=cells_by_role_h,
                expected_period_end=self._req_filing_end,
                expected_currency=expected_currency,
            )
            return chosen_h if ok_h else None

        if len(closing_cand_cols) != 1 or closing_cand_cols[0][1] is not None:
            return None
        target_col_h = closing_cand_cols[0][0]
        matches_h = [
            rc
            for rc in row_cells
            if _is_strict_int(rc.get("col"))
            and rc["col"] == target_col_h
            and self._parse_cip_cell_number(rc.get("text")) is not None
        ]
        if len(matches_h) != 1:
            return None
        cand_single_h = matches_h[0]
        if (
            self.ctx.clean_text_fn(cand_single_h.get("kind")) == "ixbrl_fact"
            or isinstance(cand_single_h.get("ixbrl_meta"), Mapping)
        ):
            ok_s_ix, sv_s_ix, inst_s_ix, ccy_s_ix, _ = self._extract_ixbrl_native_numeric_info(
                cand_single_h,
                allow_zero_dash=False,
            )
            ixm_s = cand_single_h.get("ixbrl_meta") if isinstance(cand_single_h.get("ixbrl_meta"), Mapping) else {}
            exp_ccy_s = _normalize_cip_iso_currency(expected_currency, self.ctx.clean_text_fn)
            if (
                not ok_s_ix
                or sv_s_ix is None
                or sv_s_ix < 0
                or not _is_compatible_html_carrying_role_concept(
                    "single_balance",
                    ixm_s.get("concept") or ixm_s.get("name"),
                    self.ctx.clean_text_fn,
                    self.ctx.trad_to_simp,
                )
                or (inst_s_ix is not None and inst_s_ix != self._req_filing_end)
                or (ccy_s_ix and exp_ccy_s and ccy_s_ix != exp_ccy_s)
            ):
                return None
        return cand_single_h

    def _is_peer_on_opening_column(self, p_other: Mapping[str, Any]) -> bool:
        """Return ``True`` when peer fact ``p_other`` points to an opening/earlier-dated column."""
        clean = self.ctx.clean_text_fn
        p_ref_o = self.ctx.refs.get(p_other.get("_ref_id", ""))
        if not isinstance(p_ref_o, Mapping):
            return False
        p_kind = clean(p_ref_o.get("kind"))
        if p_kind == "pdf_line" and _is_strict_int(p_ref_o.get("page")) and p_ref_o["page"] > 0:
            resolved_p = self._resolve_enclosing_pdf_table_cell_for_line(
                p_ref_o,
                p_other,
                clean(p_other.get("_entity")),
            )
            if resolved_p is not None:
                p_ref_o = resolved_p
                p_kind = "pdf_cell"
        if (
            p_kind == "pdf_cell"
            and all(_is_strict_int(p_ref_o.get(k)) for k in ("page", "row", "col"))
            and p_ref_o["page"] > 0
            and p_ref_o["row"] >= 0
            and p_ref_o["col"] >= 0
        ):
            p_h_rid = clean(p_other.get("header_ref_id"))
            p_h_ref = (
                self.ctx.refs.get(p_h_rid)
                if p_h_rid and isinstance(self.ctx.refs.get(p_h_rid), Mapping)
                else None
            )
            p_tk = self._ref_tkey(p_ref_o)
            p_eff_h, p_htk, p_hpg, _, _ = self._resolve_cip_header_context(
                p_ref_o,
                p_tk,
                p_h_ref,
                allow_continuation=True,
            )
            p_hdr_parts = self._governing_cip_column_headers(
                p_ref_o,
                p_tk,
                p_eff_h,
                hdr_table=p_htk,
                hdr_page=p_hpg,
            )
            p_hdr_b = " ".join(p_hdr_parts)
            is_close_p = self._is_closing_header_text(p_hdr_b)
            if self._is_opening_header_text(p_hdr_b) and not is_close_p:
                return True
            p_dates = [
                d
                for hp in p_hdr_parts
                for d, bad in (_resolve_header_effective_date(hp, clean, allow_range_end=True),)
                if not bad and d is not None
            ]
            if self._req_filing_end and p_dates and all(d < self._req_filing_end for d in p_dates) and not is_close_p:
                return True
            if (
                not p_dates
                and not is_close_p
                and self._req_filing_end
                and _is_valid_iso_calendar_date(self._req_filing_end)
            ):
                p_years = [yr for hp in p_hdr_parts for yr in _extract_standalone_header_years(hp, clean)]
                if p_years and all(yr < int(self._req_filing_end[:4]) for yr in p_years):
                    return True
            return False
        if self._is_html_table_grid_cell(p_ref_o):
            p_htk = self._ref_tkey(p_ref_o)
            p_gov = self._collect_html_column_governing_headers(
                htk=p_htk,
                c_row=p_ref_o["row"],
                c_col=p_ref_o["col"],
                cell_ref=p_ref_o,
            )
            p_is_open, _, _, _, _, _ = self._classify_html_column_period(p_gov, allow_range_end=True)
            return p_is_open
        return False

    def _resolve_html_carrying_group_cell(
        self,
        cell: Mapping[str, Any],
        htk: str,
        *,
        is_comparative: bool,
        expected_period_end: str = "",
        expected_currency: str = "",
    ) -> tuple[Optional[bool], Optional[Decimal], Optional[Mapping[str, Any]], str]:
        """Evaluate 3-column / 2-column HTML ``(Gross[, Impairment], Net)`` carrying group on ``(htk, cell['row'])``.

        Returns ``(None, None, None, "")`` ONLY when ``c_col`` is a genuine single-column balance period group
        with no multi-column sub-headers and no carrying leaf decomposition; otherwise returns
        ``(ok, chosen_value, chosen_cell, fail_reason)``.
        """
        clean = self.ctx.clean_text_fn
        c_row, c_col = cell.get("row"), cell.get("col")
        if not htk or not _is_strict_int(c_row) or c_row < 1 or not _is_strict_int(c_col) or c_col < 0:
            return False, None, None, "unverified_closing_cip_cell"
        hdr_rows = self._table_header_row_indices(htk, c_row)
        row_cells_all = self._cells_by_tkey_row.get((htk, c_row), ())
        by_col: dict[int, Mapping[str, Any]] = {}
        for rc in row_cells_all:
            rc_c = rc.get("col")
            if not _is_strict_int(rc_c) or rc_c < 0:
                continue
            if rc_c in by_col:
                prev_rc = by_col[rc_c]
                if clean(prev_rc.get("text")) != clean(rc.get("text")):
                    return False, None, None, "ambiguous_cip_row_cell_column"
                if rc is cell or clean(rc.get("kind")) == "ixbrl_fact":
                    by_col[rc_c] = rc
                continue
            by_col[rc_c] = rc

        all_cols = sorted(
            {
                int(c["col"])
                for r_i in (*hdr_rows, c_row)
                for c in self._cells_by_tkey_row.get((htk, r_i), ())
                if _is_strict_int(c.get("col")) and c["col"] >= 0
            }
            | set(by_col)
        )

        col_meta: dict[int, tuple[tuple[str, ...], tuple[str, ...], Optional[str]]] = {}
        stub_cols: set[int] = set()
        table_has_leaf_roles = False
        for ck in all_cols:
            rc_k = by_col.get(ck)
            gov_k = self._collect_html_column_governing_headers(
                htk=htk,
                c_row=c_row,
                c_col=ck,
                cell_ref=(cell if ck == c_col else rc_k),
            )
            l_roles = [r_l for gt in gov_k if (r_l := self._lookup_leaf_role(gt)) is not None]
            if l_roles:
                table_has_leaf_roles = True
            if len(set(l_roles)) > 1:
                return False, None, None, "ambiguous_duplicate_cip_header_columns"
            non_leaf_hdrs = tuple(gt for gt in gov_k if self._lookup_leaf_role(gt) is None)
            period_hdr_list: list[str] = []
            for gt in non_leaf_hdrs:
                dts_g, bad_g, _ = _parse_cip_header_dates(gt, clean)
                yrs_g = _extract_standalone_header_years(gt, clean)
                if (
                    self._is_opening_header_text(gt)
                    or self._is_closing_header_text(gt)
                    or bool(dts_g)
                    or bad_g
                    or bool(yrs_g)
                ):
                    period_hdr_list.append(gt)
            if not period_hdr_list and len(non_leaf_hdrs) >= 2:
                for idx_nl in range(len(non_leaf_hdrs) - 1):
                    joined_nl = f"{non_leaf_hdrs[idx_nl]} {non_leaf_hdrs[idx_nl + 1]}"
                    dts_j, bad_j, _ = _parse_cip_header_dates(joined_nl, clean)
                    if dts_j or bad_j:
                        period_hdr_list.append(joined_nl)
            period_hdr_sig = tuple(period_hdr_list)
            if (
                ck != c_col
                and not l_roles
                and not period_hdr_sig
                and (
                    any(self._is_serial_header_text(gt) or self._is_project_name_header_text(gt) for gt in gov_k)
                    or (
                        ck == 0
                        and (rc_k is None or self._parse_cip_cell_number(rc_k.get("text")) is None)
                    )
                )
            ):
                stub_cols.add(ck)
            col_meta[ck] = (non_leaf_hdrs, period_hdr_sig, l_roles[0] if l_roles else None)

        self_sig, self_period_sig, self_role = col_meta.get(c_col, ((), (), None))
        if self_role == "impairment_allowance":
            return False, None, None, "cip_impairment_allowance_not_balance"

        non_stub_cols = [ck for ck in all_cols if ck not in stub_cols]
        if self_period_sig:
            all_group_cols = [ck for ck in non_stub_cols if col_meta[ck][1] == self_period_sig]
        elif self_sig:
            all_group_cols = [ck for ck in non_stub_cols if col_meta[ck][0] == self_sig]
        else:
            all_group_cols = [ck for ck in non_stub_cols if not col_meta[ck][0] and not col_meta[ck][1]]

        if len(all_group_cols) >= 2:
            if any(col_meta[ck][2] is None for ck in all_group_cols):
                return False, None, None, "cip_leaf_header_unverified"
        elif not table_has_leaf_roles:
            return None, None, None, ""

        if self_role not in {"gross_carrying_amount", "net_carrying_amount"}:
            return (
                False,
                None,
                None,
                "unverified_comparative_cip_cell" if is_comparative else "unverified_closing_cip_cell",
            )
        if is_comparative and not self_sig:
            return False, None, None, "incomplete_cip_multi_row_header"
        if not is_comparative and not self_sig:
            for ck_o, (sig_o, psig_o, role_o) in col_meta.items():
                if ck_o != c_col and (sig_o or psig_o):
                    is_op_o, is_cl_o, _, _, dts_o, bad_o = self._classify_html_column_period(sig_o, allow_range_end=True)
                    if role_o is not None or is_op_o or is_cl_o or dts_o or bad_o:
                        return False, None, None, "unverified_cip_parent_header"
            if len(all_group_cols) > 3 or len({col_meta[ck][2] for ck in all_group_cols}) != len(all_group_cols):
                return False, None, None, "unverified_cip_parent_header"

        same_sig_cols = [ck for ck in all_group_cols if col_meta[ck][2] is not None]
        # Partition contiguous (gross[, allow], net) blocks only when an identical non-empty period label
        # genuinely repeats across two separate period groups.
        chosen_block: Optional[list[tuple[int, str]]] = None
        if len(same_sig_cols) > 3:
            if not self_sig:
                return False, None, None, "unverified_cip_parent_header"
            bi = 0
            while bi < len(same_sig_cols):
                c3 = same_sig_cols[bi : bi + 3]
                c2 = same_sig_cols[bi : bi + 2]
                if len(c3) == 3 and [col_meta[x][2] for x in c3] == [
                    "gross_carrying_amount",
                    "impairment_allowance",
                    "net_carrying_amount",
                ]:
                    if c_col in c3:
                        chosen_block = [(x, str(col_meta[x][2])) for x in c3]
                    bi += 3
                elif not is_comparative and len(c2) == 2 and [col_meta[x][2] for x in c2] == [
                    "gross_carrying_amount",
                    "net_carrying_amount",
                ]:
                    if c_col in c2:
                        chosen_block = [(x, str(col_meta[x][2])) for x in c2]
                    bi += 2
                else:
                    return False, None, None, "ambiguous_duplicate_cip_header_columns"
        else:
            chosen_block = [(x, str(col_meta[x][2])) for x in same_sig_cols]

        if not chosen_block:
            return False, None, None, "incomplete_cip_carrying_columns"

        role_to_col: dict[str, int] = {}
        for ck_b, rk_b in chosen_block:
            if rk_b in role_to_col:
                return False, None, None, "ambiguous_duplicate_cip_header_columns"
            role_to_col[rk_b] = ck_b

        if set(role_to_col) == {self_role}:
            if len(all_group_cols) >= 2:
                return False, None, None, "incomplete_cip_carrying_columns"
            if clean(cell.get("kind")) == "ixbrl_fact" or isinstance(cell.get("ixbrl_meta"), Mapping):
                ok_s1, sv_s1, inst_s1, ccy_s1, err_s1 = self._extract_ixbrl_native_numeric_info(
                    cell,
                    allow_zero_dash=False,
                )
                ixm_s1 = cell.get("ixbrl_meta") if isinstance(cell.get("ixbrl_meta"), Mapping) else {}
                exp_ccy_s1 = _normalize_cip_iso_currency(expected_currency, clean)
                if not ok_s1 or sv_s1 is None or sv_s1 < 0:
                    return False, None, None, err_s1 or "cip_printed_value_mismatch"
                if not _is_compatible_html_carrying_role_concept(
                    self_role,
                    ixm_s1.get("concept") or ixm_s1.get("name"),
                    clean,
                    self.ctx.trad_to_simp,
                ):
                    return False, None, None, "unverified_ixbrl_cip_concept"
                if inst_s1 is not None and expected_period_end and inst_s1 != expected_period_end:
                    return False, None, None, "cip_header_date_conflict"
                if ccy_s1 and exp_ccy_s1 and ccy_s1 != exp_ccy_s1:
                    return False, None, None, "cip_table_unit_conflict"
            val_s = self._parse_cip_cell_number(cell.get("text"))
            if val_s is None:
                return False, None, None, "cip_printed_value_mismatch"
            return True, val_s, cell, ""

        allowed_sets_h = (
            ({"gross_carrying_amount", "impairment_allowance", "net_carrying_amount"},)
            if is_comparative
            else (
                {"gross_carrying_amount", "impairment_allowance", "net_carrying_amount"},
                {"gross_carrying_amount", "net_carrying_amount"},
            )
        )
        if set(role_to_col) not in allowed_sets_h:
            return False, None, None, "incomplete_cip_carrying_columns"
        ordered_roles_h = [rk_b for _, rk_b in sorted(chosen_block, key=lambda it: it[0])]
        expected_roles_h = (
            ["gross_carrying_amount", "impairment_allowance", "net_carrying_amount"]
            if len(role_to_col) == 3
            else ["gross_carrying_amount", "net_carrying_amount"]
        )
        if ordered_roles_h != expected_roles_h:
            return False, None, None, "misaligned_cip_carrying_columns"

        amounts_h: dict[str, Optional[Decimal]] = {}
        cells_by_role_h: dict[str, Mapping[str, Any]] = {}
        for rk_b, ck_b in role_to_col.items():
            rc_b = by_col.get(ck_b)
            if rc_b is None:
                amounts_h[rk_b] = Decimal(0) if rk_b == "impairment_allowance" else None
                continue
            txt_b = clean(rc_b.get("text"))
            amounts_h[rk_b] = (
                Decimal(0)
                if rk_b == "impairment_allowance" and txt_b in {"", "-", "—", "–", "−", "--"}
                else self._parse_cip_cell_number(txt_b)
            )
            cells_by_role_h[rk_b] = rc_b

        return self._evaluate_html_carrying_group_with_ixbrl(
            leaf_role=self_role,
            cell=cell,
            has_allowance_col=(len(role_to_col) == 3),
            amounts_h=amounts_h,
            cells_by_role_h=cells_by_role_h,
            expected_period_end=expected_period_end,
            expected_currency=expected_currency,
        )

    def _verify_html_comparative_cip_cell(
        self,
        cip_ref: Mapping[str, Any],
        f: Mapping[str, Any],
        ent: str,
        *,
        expected_period_end: str,
        ix_meta: Optional[Mapping[str, Any]] = None,
    ) -> tuple[bool, Optional[Decimal], Optional[Mapping[str, Any]], str]:
        """Verify an HTML / HTML-iXBRL table cell comparative ``cip_balance`` anchor."""
        clean = self.ctx.clean_text_fn
        if not self._is_html_table_grid_cell(cip_ref) or cip_ref["row"] < 1:
            return False, None, None, "unverified_comparative_cip_non_cell_ref"
        htk = self._ref_tkey(cip_ref)
        c_row, c_col = cip_ref["row"], cip_ref["col"]
        h_rid = clean(f.get("header_ref_id"))
        if h_rid:
            h_ref_h = self.ctx.refs.get(h_rid)
            if (
                not isinstance(h_ref_h, Mapping)
                or self._ref_tkey(h_ref_h) != htk
                or not _is_strict_int(h_ref_h.get("row"))
                or not (0 <= h_ref_h["row"] < c_row)
                or not _is_strict_int(h_ref_h.get("col"))
            ):
                return False, None, None, "misaligned_cip_leaf_header"
            if h_ref_h["col"] != c_col:
                raw_hr_b = self._cells_by_tkey_row.get((htk, h_ref_h["row"]), ())
                if any(_is_strict_int(c.get("col")) and c["col"] == c_col for c in raw_hr_b) or h_ref_h["col"] > c_col:
                    return False, None, None, "misaligned_cip_leaf_header"
                left_cands = sorted(
                    (c for c in raw_hr_b if _is_strict_int(c.get("col")) and c["col"] <= c_col),
                    key=lambda c: int(c["col"]),
                )
                if not left_cands or left_cands[-1] is not h_ref_h:
                    return False, None, None, "misaligned_cip_leaf_header"

        hdr_rows = self._table_header_row_indices(htk, c_row)
        if not hdr_rows:
            return False, None, None, "missing_cip_header_evidence"
        if any(
            self._is_movement_header_text(hc.get("text"))
            for hr_i in hdr_rows
            for hc in self._cells_by_tkey_row.get((htk, hr_i), ())
        ):
            return False, None, None, "comparative_cip_requires_balance_table"

        ok_pr_hc, scale_mult_hc, pr_hc_err = self._verify_ixbrl_or_table_submission_scale(
            f,
            cip_ref,
            htk=htk,
            ix_meta=ix_meta,
        )
        if not ok_pr_hc:
            return False, None, None, pr_hc_err or "cip_printed_value_mismatch"

        gov_txts = self._collect_html_column_governing_headers(
            htk=htk,
            c_row=c_row,
            c_col=c_col,
            cell_ref=cip_ref,
        )
        if not gov_txts:
            return False, None, None, "missing_cip_header_evidence"

        exp_yr = int(expected_period_end[:4]) if _is_valid_iso_calendar_date(expected_period_end) else 0
        eff_dates: list[str] = []
        col_years_hc: list[int] = []
        has_open_kw_hc = False
        for gt in gov_txts:
            is_op_gt = self._is_opening_header_text(gt)
            is_cl_gt = self._is_closing_header_text(gt)
            if is_op_gt and is_cl_gt:
                return False, None, None, "ambiguous_dual_cip_period_header"
            if is_cl_gt:
                return False, None, None, "cip_closing_header_on_comparative_period"
            if is_op_gt:
                has_open_kw_hc = True
            if self._lookup_leaf_role(gt) == "impairment_allowance":
                return False, None, None, "cip_impairment_allowance_not_balance"
            eff_d, dt_err = _resolve_header_effective_date(
                gt,
                clean,
                allow_range_end=False,
                reject_extra_digits=(ix_meta is None),
            )
            if dt_err:
                return False, None, None, "invalid_cip_parent_header_date"
            if eff_d is not None:
                eff_dates.append(eff_d)
            for yr_h in _extract_standalone_header_years(gt, clean):
                if yr_h not in col_years_hc:
                    col_years_hc.append(yr_h)
        if col_years_hc and (not exp_yr or any(y != exp_yr for y in col_years_hc)):
            return False, None, None, "cip_header_date_conflict"
        if eff_dates:
            if any(d != expected_period_end for d in eff_dates):
                return False, None, None, "cip_header_date_conflict"
        elif ix_meta is None or not (has_open_kw_hc or (exp_yr and col_years_hc == [exp_yr])):
            return False, None, None, "cip_header_date_conflict"

        min_bal_col_h = c_col
        for hr_i in hdr_rows:
            for hc in self._cells_by_tkey_row.get((htk, hr_i), ()):
                hc_c = hc.get("col")
                if not _is_strict_int(hc_c):
                    continue
                ht_c = clean(hc.get("text"))
                if (
                    self._is_opening_header_text(ht_c)
                    or self._is_closing_header_text(ht_c)
                    or self._lookup_leaf_role(ht_c) is not None
                    or self._is_non_stub_attr_header_text(ht_c)
                    or bool(_parse_cip_header_dates(ht_c, clean)[0])
                    or bool(_extract_standalone_header_years(ht_c, clean))
                ):
                    min_bal_col_h = min(min_bal_col_h, hc_c)

        if not self._verify_row_stub_label(
            table=htk,
            c_pg=0,
            c_row=c_row,
            sha=None,
            row_box=(),
            min_balance_col=min_bal_col_h,
            expected_entity=ent,
            require_geometry=False,
        ):
            return False, None, None, "cip_row_label_unverified"

        ok_cg, cg_val, cg_cell, cg_err = self._resolve_html_carrying_group_cell(
            cip_ref,
            htk,
            is_comparative=True,
            expected_period_end=expected_period_end,
            expected_currency=clean(f.get("_currency")),
        )
        if ok_cg is False:
            return False, None, None, cg_err or "unverified_comparative_cip_cell"
        if ok_cg is True and cg_val is not None and cg_cell is not None:
            out_cg_val = self._compute_html_target_cell_value(
                cg_cell,
                f=f,
                default_scale_mult=scale_mult_hc,
            )
            if out_cg_val is None:
                return False, None, None, "cip_printed_value_mismatch"
            return True, out_cg_val, cg_cell, ""

        if clean(cip_ref.get("kind")) == "ixbrl_fact" or isinstance(cip_ref.get("ixbrl_meta"), Mapping):
            eff_ix_hc = ix_meta if isinstance(ix_meta, Mapping) else (
                cip_ref.get("ixbrl_meta") if isinstance(cip_ref.get("ixbrl_meta"), Mapping) else {}
            )
            if not _is_compatible_html_carrying_role_concept(
                "single_balance",
                eff_ix_hc.get("concept") or eff_ix_hc.get("name"),
                clean,
                self.ctx.trad_to_simp,
            ):
                return False, None, None, "unverified_ixbrl_cip_concept"

        out_self_hc = self._compute_html_target_cell_value(
            cip_ref,
            f=f,
            default_scale_mult=scale_mult_hc,
        )
        if out_self_hc is None:
            return False, None, None, "cip_printed_value_mismatch"
        return True, out_self_hc, cip_ref, ""

    def evaluate_investment_fact(
        self,
        f: dict[str, Any],
        val: Any,
        ent: str,
    ) -> tuple[bool, dict[str, Any], Any]:
        """Evaluate ``construction_project.investment_amount`` under CIP Stage B.

        Returns ``(keep, updated_fact, updated_val)``.
        """
        clean = self.ctx.clean_text_fn
        filing_end = self._req_filing_end
        f_pe_chk = clean(f.get("_period_end"))
        raw_pe_chk = clean(f.get("_raw_period_end"))
        raw_p_chk = clean(f.get("_raw_period"))
        cip_base_role = clean(f.get("_table_role")).lower().partition(":")[0]

        if filing_end and not _is_valid_iso_calendar_date(filing_end):
            self.withhold(f, "invalid_cip_report_period_end")
            return False, f, val

        norm_raw_pe, bad_raw_pe = _normalize_submitted_cip_date(raw_pe_chk, clean)
        if bad_raw_pe:
            self.withhold(f, "invalid_cip_period_date")
            return False, f, val

        raw_ps_chk = clean(f.get("period_start"))
        norm_raw_ps = ""
        if raw_ps_chk:
            norm_raw_ps, bad_raw_ps = _normalize_submitted_cip_date(raw_ps_chk, clean)
            if bad_raw_ps:
                self.withhold(f, "invalid_cip_period_date")
                return False, f, val

        norm_raw_p = ""
        if raw_p_chk:
            p_res_start, p_res_end, _ = self.ctx.resolve_fact_period_fields_fn({"period": raw_p_chk}, self._no_default_req)
            p_raw_dates, p_raw_bad, _ = _parse_cip_header_dates(raw_p_chk, clean)
            p_eff_dt, p_dt_err = _resolve_header_effective_date(
                raw_p_chk,
                clean,
                allow_range_end=(cip_base_role != "cip_balance"),
                reject_extra_digits=False,
            )
            if (
                p_dt_err
                or p_raw_bad
                or (cip_base_role == "cip_balance" and len(p_raw_dates) > 1)
                or (
                    p_res_start
                    and p_res_end
                    and _is_valid_iso_calendar_date(p_res_start)
                    and _is_valid_iso_calendar_date(p_res_end)
                    and p_res_start > p_res_end
                )
            ):
                self.withhold(f, "invalid_cip_period_date")
                return False, f, val
            if p_res_end:
                norm_raw_p = p_res_end
            elif p_eff_dt is not None:
                norm_raw_p = p_eff_dt

        if norm_raw_pe and norm_raw_p and norm_raw_pe != norm_raw_p:
            self.withhold(f, "cip_period_field_conflict")
            return False, f, val
        if norm_raw_ps and (norm_raw_pe or norm_raw_p) and norm_raw_ps > (norm_raw_pe or norm_raw_p):
            self.withhold(f, "invalid_cip_period_date")
            return False, f, val

        is_raw_p_open_lbl = bool(
            raw_p_chk
            and self._is_opening_header_text(raw_p_chk)
            and not self._is_closing_header_text(raw_p_chk)
        )
        is_raw_p_close_lbl = bool(
            raw_p_chk
            and self._is_closing_header_text(raw_p_chk)
            and not self._is_opening_header_text(raw_p_chk)
        )
        explicit_submitted_date = norm_raw_pe or norm_raw_p
        if filing_end and explicit_submitted_date:
            if is_raw_p_open_lbl and explicit_submitted_date >= filing_end:
                self.withhold(f, "cip_period_field_conflict")
                return False, f, val
            if is_raw_p_close_lbl and explicit_submitted_date < filing_end:
                self.withhold(f, "cip_period_field_conflict")
                return False, f, val

        # Inspect authoritative iXBRL context period BEFORE normalizing submitted dates (Codex B10).
        cip_ref = self.ctx.refs.get(f["_ref_id"])
        ix_meta = (
            cip_ref.get("ixbrl_meta")
            if isinstance(cip_ref, Mapping) and isinstance(cip_ref.get("ixbrl_meta"), Mapping)
            else None
        )
        ix_period = (
            ix_meta.get("period")
            if isinstance(ix_meta, Mapping) and isinstance(ix_meta.get("period"), Mapping)
            else None
        )
        ix_auth_end = ""
        ix_is_instant = False
        if isinstance(ix_period, Mapping):
            ix_inst_raw = clean(ix_period.get("instant"))
            ix_start_raw = clean(ix_period.get("start_date"))
            ix_end_raw = clean(ix_period.get("end_date"))
            ix_inst = ix_inst_raw[:10]
            ix_start = ix_start_raw[:10]
            ix_end = ix_end_raw[:10]
            if (
                (ix_inst_raw and not _is_valid_iso_calendar_date(ix_inst))
                or (ix_start_raw and not _is_valid_iso_calendar_date(ix_start))
                or (ix_end_raw and not _is_valid_iso_calendar_date(ix_end))
            ):
                self.withhold(f, "invalid_ixbrl_period_date")
                return False, f, val
            if ix_inst:
                ix_auth_end = ix_inst
                ix_is_instant = True
            elif ix_end:
                ix_auth_end = ix_end
                ix_is_instant = False

        if ix_auth_end:
            if (
                (explicit_submitted_date and explicit_submitted_date != ix_auth_end)
                or (filing_end and is_raw_p_open_lbl and ix_auth_end >= filing_end)
                or (filing_end and is_raw_p_close_lbl and ix_auth_end < filing_end)
                or (cip_base_role == "cip_balance" and not ix_is_instant)
            ):
                self.withhold(f, "ixbrl_authoritative_period_conflict")
                return False, f, val
            f_pe_chk = ix_auth_end
        elif explicit_submitted_date and not f.get("_ixbrl_backfilled") and f_pe_chk != explicit_submitted_date:
            # If _calibrate_fact defaulted _period_end to filing_end because raw period_end/period used
            # non-ISO date formatting (e.g. "2029/12/31" or "2029年12月31日"), apply normalized ISO date.
            f_pe_chk = explicit_submitted_date
            new_pt = clean(f.get("_period_type")) or ("POINT" if cip_base_role == "cip_balance" else "")
            new_ps = "" if new_pt == "POINT" else clean(f.get("_period_start"))
            new_pstr = self.ctx.format_compiler_period_fn(new_ps, explicit_submitted_date, new_pt, raw_p_chk)
            f = {
                **f,
                "_period_start": new_ps,
                "_period_end": explicit_submitted_date,
                "_period_type": new_pt,
                "_period_str": new_pstr,
                "period_start": new_ps,
                "period_end": explicit_submitted_date,
                "period_type": new_pt,
            }

        if f_pe_chk and not _is_valid_iso_calendar_date(f_pe_chk):
            self.withhold(f, "invalid_cip_period_date")
            return False, f, val

        if filing_end and f_pe_chk and f_pe_chk > filing_end:
            self.withhold(f, "cip_future_date_after_report_period_end")
            return False, f, val

        is_comparative_submission = bool(filing_end and f_pe_chk and f_pe_chk < filing_end)

        eff_pdf_ref: Optional[Mapping[str, Any]] = None
        resolved_from_pdf_line = False
        if isinstance(cip_ref, Mapping):
            ref_kind_cur = clean(cip_ref.get("kind"))
            if (
                ref_kind_cur == "pdf_cell"
                and _is_strict_int(cip_ref.get("page"))
                and cip_ref["page"] > 0
                and _is_strict_int(cip_ref.get("row"))
                and cip_ref["row"] >= 0
                and _is_strict_int(cip_ref.get("col"))
                and cip_ref["col"] >= 0
            ):
                eff_pdf_ref = cip_ref
            elif (
                not is_comparative_submission
                and ref_kind_cur == "pdf_line"
                and _is_strict_int(cip_ref.get("page"))
                and cip_ref["page"] > 0
            ):
                eff_pdf_ref = self._resolve_enclosing_pdf_table_cell_for_line(cip_ref, f, ent)
                resolved_from_pdf_line = eff_pdf_ref is not None

        if eff_pdf_ref is not None:
            orig_cip_ref = cip_ref
            cip_ref = eff_pdf_ref
            if resolved_from_pdf_line and clean(cip_ref.get("text")) != clean(orig_cip_ref.get("text")):
                f = {**f, "_raw_value": cip_ref.get("text")}
            c_tkey = self._ref_tkey(cip_ref)
            h_rid_cip = clean(f.get("header_ref_id"))
            h_ref_cip = (
                self.ctx.refs.get(h_rid_cip)
                if h_rid_cip and isinstance(self.ctx.refs.get(h_rid_cip), Mapping)
                else None
            )
            eff_h_ref, hdr_tkey, hdr_page, is_line_cont_ok, hdr_pre_err = self._resolve_cip_header_context(
                cip_ref,
                c_tkey,
                h_ref_cip,
                allow_continuation=(not is_comparative_submission),
                allow_closing_sibling_leaf=(not is_comparative_submission and cip_base_role == "cip_balance"),
                expected_closing_date=f_pe_chk,
            )
            c_hdr_parts = self._governing_cip_column_headers(
                cip_ref,
                c_tkey,
                eff_h_ref if not is_line_cont_ok else None,
                hdr_table=hdr_tkey,
                hdr_page=hdr_page,
            )
            if is_line_cont_ok and isinstance(eff_h_ref, Mapping):
                ltxt = clean(eff_h_ref.get("text"))
                if ltxt:
                    c_hdr_parts = [ltxt]
            c_hdr_blob = " ".join(c_hdr_parts)
            is_open_col = self._is_opening_header_text(c_hdr_blob)
            is_close_col = self._is_closing_header_text(c_hdr_blob)
            col_years_pdf = [yr for hp in c_hdr_parts for yr in _extract_standalone_header_years(hp, clean)]
            if (
                not is_open_col
                and not is_close_col
                and col_years_pdf
                and filing_end
                and _is_valid_iso_calendar_date(filing_end)
                and not any(_parse_cip_header_dates(hp, clean)[0] for hp in c_hdr_parts)
                and all(yr < int(filing_end[:4]) for yr in col_years_pdf)
            ):
                is_open_col = True
            c_box_ev = self._valid_pdf_box(
                cip_ref,
                sha=cip_ref.get("source_sha256"),
                page=cip_ref["page"],
                table=c_tkey,
            )
            hdr_rows_cip = self._table_header_row_indices(
                c_tkey,
                cip_ref["row"],
                sha=cip_ref.get("source_sha256"),
                page=cip_ref["page"],
                before_y0=(c_box_ev[1] if c_box_ev else None),
            )
            has_mov_hdrs = any(
                self._is_movement_header_text(hc.get("text"))
                for hr_i in hdr_rows_cip
                for hc in self._cells_in_row_band(
                    c_tkey,
                    hr_i,
                    c_box_ev,
                    sha=cip_ref.get("source_sha256"),
                    page=cip_ref["page"],
                )
            )

            # Non-POINT cip_movement flow submissions (e.g. FY/YTD additions on full-line col=0 borderless rows)
            # are exempt from POINT balance dual-header / parent-header gates unless mis-anchored to an opening column.
            f_pt_upper = clean(f.get("_period_type")).upper()
            if (
                cip_base_role == "cip_movement"
                and f_pt_upper in _CIP_NON_POINT_FLOW_PERIOD_TYPES
                and not is_comparative_submission
                and not (is_open_col and not is_close_col)
            ):
                return True, f, val

            if is_open_col and is_close_col:
                self.withhold(f, "ambiguous_dual_cip_period_header")
                return False, f, val

            if is_comparative_submission:
                # Earlier comparative submission: NEVER borrow closing cell!
                if cip_base_role != "cip_balance" or has_mov_hdrs:
                    self.withhold(f, "comparative_cip_requires_balance_table")
                    return False, f, val
                if (
                    not explicit_submitted_date
                    or f.get("_period_type") != "POINT"
                    or not f.get("_unit")
                    or not f.get("_currency")
                    or f.get("_ixbrl_backfilled")
                    or f.get("_vision_override")
                ):
                    self.withhold(f, "unverified_comparative_cip_metadata")
                    return False, f, val
                if h_ref_cip is None:
                    self.withhold(f, "missing_comparative_cip_header_ref")
                    return False, f, val

                peer_conflict_reason = ""
                for p_other in self.ctx.calibrated_facts:
                    if p_other is f or p_other.get("_seq_same_ref") == id(f):
                        continue
                    if (
                        p_other.get("_ref_id") == f.get("_ref_id")
                        and clean(p_other.get("_raw_period_end")) == raw_pe_chk
                        and clean(p_other.get("_raw_period")) == raw_p_chk
                        and p_other.get("_value") == f.get("_value")
                    ):
                        continue
                    p_role_b = clean(p_other.get("_table_role")).lower().partition(":")[0]
                    p_mlow = p_other.get("_metric_low", "")
                    if (
                        p_other.get("_section") != "construction_project"
                        or self.ctx.capacity_metric_map.get(p_mlow, p_mlow) != "investment_amount"
                        or p_role_b != "cip_balance"
                        or p_other.get("_entity") != ent
                    ):
                        continue
                    p_ref_o = self.ctx.refs.get(p_other.get("_ref_id", ""))
                    same_row_peer = (
                        isinstance(p_ref_o, Mapping)
                        and self._ref_tkey(p_ref_o) == c_tkey
                        and p_ref_o.get("row") == cip_ref["row"]
                    )
                    if any(
                        clean(p_other.get(ctx_f)) != clean(f.get(ctx_f))
                        for ctx_f in ("base_name", "product", "location_path")
                    ):
                        peer_conflict_reason = "cip_project_context_conflict"
                        break
                    if same_row_peer and (
                        p_other.get("_unit") != f.get("_unit")
                        or p_other.get("_currency") != f.get("_currency")
                    ):
                        peer_conflict_reason = "cip_table_unit_conflict"
                        break
                if peer_conflict_reason:
                    self.withhold(f, peer_conflict_reason)
                    return False, f, val

                ok_pr_comp, scale_mult_comp, pr_comp_err = self._verify_printed_or_prescaled_submission(
                    f,
                    cip_ref,
                    tables=(c_tkey, hdr_tkey),
                    pages=(cip_ref["page"], hdr_page),
                    allow_prescaled=True,
                    is_remap=False,
                )
                if not ok_pr_comp:
                    self.withhold(f, pr_comp_err or "cip_printed_value_mismatch")
                    return False, f, val

                if hdr_pre_err or eff_h_ref is None:
                    self.withhold(f, hdr_pre_err or "misaligned_cip_leaf_header")
                    return False, f, val

                ok_open, open_val, open_cell, fail_reason = self._resolve_three_col_group_carrying_cell(
                    cip_ref,
                    eff_h_ref,
                    c_tkey,
                    require_strict_row_label_for=ent,
                    expected_period_end=f_pe_chk,
                    is_comparative=True,
                    require_adjacent_parent=True,
                )
                if not ok_open or open_val is None or open_cell is None:
                    self.withhold(f, fail_reason or "unverified_comparative_cip_cell")
                    return False, f, val
                scaled_open = open_val * scale_mult_comp
                if open_cell is not cip_ref or scaled_open != self.ctx.parse_number_fn(val):
                    val = scaled_open
                    f = {
                        **f,
                        "_value": scaled_open,
                        "_raw_value": open_cell.get("text"),
                        "_ref_id": open_cell.get("ref_id") or f["_ref_id"],
                    }
                return True, f, val

            if is_open_col and not is_close_col:
                if not filing_end:
                    self.withhold(f, "missing_cip_report_period_end")
                    return False, f, val
                # Closing remap is ONLY allowed when the raw submission explicitly targeted
                # report_period_end (never via default fallback or opening labels like "期初").
                explicit_targets_closing = bool(
                    explicit_submitted_date == filing_end and not is_raw_p_open_lbl
                )
                if not explicit_targets_closing:
                    self.withhold(f, "missing_cip_opening_period")
                    return False, f, val

                has_non_opening_closing_peer = False
                for p_other in self.ctx.calibrated_facts:
                    if p_other is f:
                        continue
                    if (
                        p_other.get("_ref_id") == f.get("_ref_id")
                        and clean(p_other.get("_raw_period_end")) == raw_pe_chk
                        and clean(p_other.get("_raw_period")) == raw_p_chk
                    ):
                        continue
                    p_role_b = clean(p_other.get("_table_role")).lower().partition(":")[0]
                    p_mlow = p_other.get("_metric_low", "")
                    if (
                        p_other.get("_section") != "construction_project"
                        or self.ctx.capacity_metric_map.get(p_mlow, p_mlow) != "investment_amount"
                        or p_role_b != cip_base_role
                        or p_other.get("_entity") != ent
                        or clean(p_other.get("_period_end")) != filing_end
                    ):
                        continue
                    if self._is_peer_on_opening_column(p_other):
                        continue
                    has_non_opening_closing_peer = True
                    break
                if has_non_opening_closing_peer:
                    self.withhold(f, "cip_opening_column_conflicts_with_closing_period")
                    return False, f, val

                ok_scale_r, scale_mult_r, scale_err_r = self._verify_printed_or_prescaled_submission(
                    f,
                    cip_ref,
                    tables=(c_tkey, hdr_tkey),
                    pages=(cip_ref["page"], hdr_page),
                    allow_prescaled=True,
                    is_remap=True,
                )
                if not ok_scale_r:
                    self.withhold(f, scale_err_r or "cip_remap_scale_mismatch")
                    return False, f, val

                chosen_c = self._find_verified_same_row_closing_cell(cip_ref, c_tkey, entity_name=ent)
                target_printed = self._parse_cip_cell_number(chosen_c.get("text")) if chosen_c is not None else None
                if chosen_c is None or target_printed is None:
                    self.withhold(f, "unverified_cip_closing_remap")
                    return False, f, val
                val = target_printed * scale_mult_r
                f = {
                    **f,
                    "_value": val,
                    "_raw_value": chosen_c.get("text"),
                    "_ref_id": chosen_c.get("ref_id") or f["_ref_id"],
                }
                return True, f, val

            # Current-period closing/non-opening cell: validate header dates, printed value & carrying value.
            col_eff_dates: list[str] = []
            col_bad_dt = False
            for hp in c_hdr_parts:
                eff_d, b_dt = _resolve_header_effective_date(
                    hp,
                    clean,
                    allow_range_end=True,
                    reject_extra_digits=False,
                )
                if b_dt:
                    col_bad_dt = True
                elif eff_d is not None:
                    col_eff_dates.append(eff_d)
            if (
                col_bad_dt
                or len(set(col_eff_dates)) > 1
                or (col_eff_dates and f_pe_chk and col_eff_dates[0] != f_pe_chk)
                or len(set(col_years_pdf)) > 1
                or (
                    col_years_pdf
                    and f_pe_chk
                    and _is_valid_iso_calendar_date(f_pe_chk)
                    and any(yr != int(f_pe_chk[:4]) for yr in col_years_pdf)
                )
            ):
                self.withhold(f, "cip_header_date_conflict")
                return False, f, val

            if cip_base_role == "cip_balance":
                target_leaf_h = eff_h_ref
                target_hdr_tbl = hdr_tkey
                target_hdr_pg = hdr_page
                if target_leaf_h is None and not h_rid_cip and not hdr_rows_cip and c_box_ev:
                    # Multi-page or same-page split continuation subtable without repeated header rows:
                    # recover horizontally-aligned leaf header from the immediately preceding table object.
                    c_pg_inf = cip_ref["page"]
                    c_sha_inf = cip_ref.get("source_sha256")
                    cur_bbs = [
                        bb_c
                        for (tk_i, _), rlist_i in self._cells_by_tkey_row.items()
                        if tk_i == c_tkey
                        for rc_i in rlist_i
                        if rc_i.get("page") == c_pg_inf
                        and (bb_c := self._valid_pdf_box(rc_i, sha=c_sha_inf, page=c_pg_inf, table=c_tkey))
                    ]
                    if cur_bbs:
                        cur_x0 = min(b[0] for b in cur_bbs)
                        cur_x1 = max(b[2] for b in cur_bbs)
                        cur_top = min(b[1] for b in cur_bbs)
                        cur_w = cur_x1 - cur_x0
                        same_pg_above: list[tuple[float, str, int]] = []
                        any_tbl_above_on_c_pg = False
                        for tk_o in {tk_k for tk_k, _ in self._cells_by_tkey_row if tk_k and tk_k != c_tkey}:
                            bbs_o = [
                                bb_o
                                for (tk_i, _), rlist_i in self._cells_by_tkey_row.items()
                                if tk_i == tk_o
                                for rc_i in rlist_i
                                if rc_i.get("page") == c_pg_inf
                                and (bb_o := self._valid_pdf_box(rc_i, sha=c_sha_inf, page=c_pg_inf, table=tk_o))
                            ]
                            if not bbs_o:
                                continue
                            top_o = min(b[1] for b in bbs_o)
                            if top_o < cur_top - 1.0:
                                any_tbl_above_on_c_pg = True
                                ox0, ox1 = min(b[0] for b in bbs_o), max(b[2] for b in bbs_o)
                                min_w_o = min(cur_w, ox1 - ox0)
                                if min_w_o > 0 and (min(cur_x1, ox1) - max(cur_x0, ox0)) >= 0.75 * min_w_o:
                                    same_pg_above.append((top_o, tk_o, c_pg_inf))

                        cand_prev: Optional[tuple[str, int]] = None
                        if same_pg_above:
                            same_pg_above.sort(key=lambda it: it[0])
                            cand_prev = (same_pg_above[-1][1], same_pg_above[-1][2])
                        elif not any_tbl_above_on_c_pg and c_pg_inf > 1:
                            prev_pg_cands: list[tuple[float, str, int]] = []
                            p_prev = c_pg_inf - 1
                            for tk_p in {tk_k for tk_k, _ in self._cells_by_tkey_row if tk_k}:
                                bbs_p = [
                                    bb_p
                                    for (tk_i, _), rlist_i in self._cells_by_tkey_row.items()
                                    if tk_i == tk_p
                                    for rc_i in rlist_i
                                    if rc_i.get("page") == p_prev
                                    and (bb_p := self._valid_pdf_box(rc_i, sha=c_sha_inf, page=p_prev, table=tk_p))
                                ]
                                if not bbs_p:
                                    continue
                                px0, px1 = min(b[0] for b in bbs_p), max(b[2] for b in bbs_p)
                                min_w_p = min(cur_w, px1 - px0)
                                if min_w_p > 0 and (min(cur_x1, px1) - max(cur_x0, px0)) >= 0.75 * min_w_p:
                                    prev_pg_cands.append((max(b[3] for b in bbs_p), tk_p, p_prev))
                            if prev_pg_cands:
                                prev_pg_cands.sort(key=lambda it: it[0])
                                cand_prev = (prev_pg_cands[-1][1], prev_pg_cands[-1][2])

                        if cand_prev is not None:
                            prev_tk, prev_pg = cand_prev
                            prev_max_r = max(
                                (r_k for tk_k, r_k in self._cells_by_tkey_row if tk_k == prev_tk),
                                default=-1,
                            ) + 1
                            prev_hdr_rs = self._table_header_row_indices(
                                prev_tk,
                                prev_max_r,
                                sha=c_sha_inf,
                                page=prev_pg,
                            )
                            for hr_p in reversed(prev_hdr_rs):
                                matches_p = [
                                    hc_p
                                    for hc_p in self._cells_by_tkey_row.get((prev_tk, hr_p), ())
                                    if hc_p.get("page") == prev_pg
                                    and self._lookup_leaf_role_with_wrap(prev_tk, hr_p, hc_p, None)[0] is not None
                                    and (
                                        hcb_p := self._valid_pdf_box(
                                            hc_p,
                                            sha=c_sha_inf,
                                            page=prev_pg,
                                            table=prev_tk,
                                        )
                                    )
                                    and _x_intervals_overlap(c_box_ev, hcb_p, min_ratio=0.6, pad=0.5)
                                ]
                                if len(matches_p) == 1:
                                    target_leaf_h = matches_p[0]
                                    target_hdr_tbl = prev_tk
                                    target_hdr_pg = prev_pg
                                    break
                if target_leaf_h is None and not h_rid_cip and hdr_rows_cip:
                    for hr_cand in reversed(hdr_rows_cip):
                        sparse_inf = self._row_has_sparse_micro_cols(c_tkey, hr_cand, cip_ref["row"])
                        band_inf = self._cells_in_row_band(
                            c_tkey,
                            hr_cand,
                            c_box_ev,
                            sha=cip_ref.get("source_sha256"),
                            page=cip_ref["page"],
                        )
                        cand_inferred = [
                            hc
                            for hc in band_inf
                            if hc.get("col") == cip_ref["col"]
                            and self._lookup_leaf_role_with_wrap(c_tkey, hr_cand, hc, cip_ref["row"])[0] is not None
                        ]
                        if not cand_inferred and sparse_inf and c_box_ev:
                            cand_inferred = [
                                hc
                                for hc in band_inf
                                if isinstance(hc.get("col"), int)
                                and abs(hc["col"] - cip_ref["col"]) <= 1
                                and self._lookup_leaf_role_with_wrap(c_tkey, hr_cand, hc, cip_ref["row"])[0] is not None
                                and (
                                    hcb_i := self._valid_pdf_box(
                                        hc,
                                        sha=cip_ref.get("source_sha256"),
                                        page=cip_ref["page"],
                                        table=c_tkey,
                                    )
                                )
                                and _x_intervals_overlap(c_box_ev, hcb_i, min_ratio=0.8, pad=0.5)
                            ]
                        if len(cand_inferred) == 1:
                            target_leaf_h = cand_inferred[0]
                            target_hdr_tbl = c_tkey
                            target_hdr_pg = cip_ref["page"]
                            break

                scale_mult_cur = Decimal(1)
                if not f.get("_vision_override"):
                    ok_pr, scale_mult_cur, pr_err = self._verify_printed_or_prescaled_submission(
                        f,
                        cip_ref,
                        tables=(c_tkey, target_hdr_tbl),
                        pages=(cip_ref["page"], target_hdr_pg),
                        allow_prescaled=True,
                        is_remap=False,
                    )
                    if not ok_pr:
                        self.withhold(f, pr_err or "cip_printed_value_mismatch")
                        return False, f, val

                if h_rid_cip and h_ref_cip is None:
                    self.withhold(f, "missing_cip_header_ref")
                    return False, f, val

                if isinstance(h_ref_cip, Mapping):
                    if hdr_pre_err or eff_h_ref is None:
                        self.withhold(f, hdr_pre_err or "misaligned_cip_leaf_header")
                        return False, f, val
                    if is_line_cont_ok and self._lookup_leaf_role(eff_h_ref.get("text")) == "net_carrying_amount":
                        return True, f, val

                table_has_carrying_leaves = any(
                    self._lookup_leaf_role_with_wrap(c_tkey, hr_i, hc, cip_ref["row"])[0] is not None
                    for hr_i in hdr_rows_cip
                    for hc in self._cells_in_row_band(
                        c_tkey,
                        hr_i,
                        c_box_ev,
                        sha=cip_ref.get("source_sha256"),
                        page=cip_ref["page"],
                    )
                )
                if target_leaf_h is None and not is_line_cont_ok and table_has_carrying_leaves:
                    self.withhold(f, "unverified_closing_cip_cell")
                    return False, f, val

                verified_pdf_carrying = False
                if isinstance(target_leaf_h, Mapping):
                    t_max_excl = (
                        cip_ref["row"]
                        if target_hdr_tbl == c_tkey and target_hdr_pg == cip_ref["page"]
                        else None
                    )
                    c_leaf_role = (
                        self._lookup_leaf_role_with_wrap(
                            target_hdr_tbl,
                            target_leaf_h["row"],
                            target_leaf_h,
                            t_max_excl,
                        )[0]
                        if isinstance(target_leaf_h.get("row"), int)
                        else self._lookup_leaf_role(target_leaf_h.get("text"))
                    )
                    if c_leaf_role == "impairment_allowance":
                        self.withhold(f, "cip_impairment_allowance_not_balance")
                        return False, f, val
                    if c_leaf_role in {"gross_carrying_amount", "net_carrying_amount"}:
                        ok_cl, cl_val, cl_cell, cl_reason = self._resolve_three_col_group_carrying_cell(
                            cip_ref,
                            target_leaf_h,
                            c_tkey,
                            header_table=target_hdr_tbl,
                            header_page=target_hdr_pg,
                            expected_period_end=f_pe_chk,
                            is_comparative=False,
                            require_adjacent_parent=True,
                        )
                        _hard_carrying_conflicts = {
                            "cip_opening_header_on_closing_period",
                            "cip_header_date_conflict",
                            "ambiguous_dual_cip_period_header",
                            "invalid_cip_parent_header_date",
                            "cip_fully_impaired_gross_not_carrying_value",
                            "cip_carrying_amount_mismatch",
                            "cip_impairment_allowance_not_balance",
                        }
                        if (not ok_cl or cl_val is None or cl_cell is None) and cl_reason not in _hard_carrying_conflicts:
                            ok_sr, sr_val, sr_cell, sr_reason = self._resolve_single_row_closing_carrying_cell(
                                cip_ref,
                                target_leaf_h,
                                c_tkey,
                                header_table=target_hdr_tbl,
                                header_page=target_hdr_pg,
                                expected_period_end=f_pe_chk,
                            )
                            if ok_sr and sr_val is not None and sr_cell is not None:
                                ok_cl, cl_val, cl_cell = True, sr_val, sr_cell
                            elif sr_reason and (
                                cl_reason == "incomplete_cip_multi_row_header"
                                or sr_reason in _hard_carrying_conflicts
                                or sr_reason == "unverified_closing_cip_cell"
                            ):
                                cl_reason = sr_reason

                        if ok_cl and cl_val is not None and cl_cell is not None:
                            verified_pdf_carrying = True
                            scaled_cl = cl_val * scale_mult_cur
                            if cl_cell is not cip_ref or scaled_cl != self.ctx.parse_number_fn(val):
                                val = scaled_cl
                                f = {
                                    **f,
                                    "_value": scaled_cl,
                                    "_raw_value": cl_cell.get("text"),
                                    "_ref_id": cl_cell.get("ref_id") or f["_ref_id"],
                                }
                        else:
                            self.withhold(f, cl_reason or "unverified_closing_cip_cell")
                            return False, f, val

                if not is_line_cont_ok and not verified_pdf_carrying:
                    if not c_hdr_parts:
                        self.withhold(
                            f,
                            "missing_cip_header_evidence"
                            if not hdr_rows_cip and h_ref_cip is None
                            else "unverified_closing_cip_cell",
                        )
                        return False, f, val
                    has_pos_pdf_closing = any(
                        self._is_closing_header_text(hp) for hp in c_hdr_parts
                    ) or (bool(col_eff_dates) and bool(f_pe_chk) and set(col_eff_dates) == {f_pe_chk})
                    if not has_pos_pdf_closing:
                        self.withhold(f, "unverified_closing_cip_cell")
                        return False, f, val
            return True, f, val

        if not is_comparative_submission and self._is_html_table_grid_cell(cip_ref):
            assert isinstance(cip_ref, Mapping)
            htk_cur = self._ref_tkey(cip_ref)
            h_gov_cur = self._collect_html_column_governing_headers(
                htk=htk_cur,
                c_row=cip_ref["row"],
                c_col=cip_ref["col"],
                cell_ref=cip_ref,
            )
            h_is_open, _, h_open_kw, h_close_kw, h_dates, h_bad_dt = self._classify_html_column_period(
                h_gov_cur,
                allow_range_end=(cip_base_role != "cip_balance"),
            )
            f_pt_h = clean(f.get("_period_type")).upper()
            if (
                cip_base_role == "cip_movement"
                and f_pt_h in _CIP_NON_POINT_FLOW_PERIOD_TYPES
                and not h_is_open
            ):
                return True, f, val
            if h_open_kw and h_close_kw:
                self.withhold(f, "ambiguous_dual_cip_period_header")
                return False, f, val
            if h_is_open:
                if ix_auth_end:
                    self.withhold(f, "cip_header_date_conflict")
                    return False, f, val
                if not filing_end:
                    self.withhold(f, "missing_cip_report_period_end")
                    return False, f, val
                explicit_targets_cl_h = bool(
                    explicit_submitted_date == filing_end and not is_raw_p_open_lbl
                )
                if not explicit_targets_cl_h:
                    self.withhold(f, "missing_cip_opening_period")
                    return False, f, val
                has_closing_peer_h = False
                for p_other in self.ctx.calibrated_facts:
                    if p_other is f:
                        continue
                    if (
                        p_other.get("_ref_id") == f.get("_ref_id")
                        and clean(p_other.get("_raw_period_end")) == raw_pe_chk
                        and clean(p_other.get("_raw_period")) == raw_p_chk
                    ):
                        continue
                    p_role_bh = clean(p_other.get("_table_role")).lower().partition(":")[0]
                    p_mlow_h = p_other.get("_metric_low", "")
                    if (
                        p_other.get("_section") != "construction_project"
                        or self.ctx.capacity_metric_map.get(p_mlow_h, p_mlow_h) != "investment_amount"
                        or p_role_bh != cip_base_role
                        or p_other.get("_entity") != ent
                        or clean(p_other.get("_period_end")) != filing_end
                    ):
                        continue
                    if self._is_peer_on_opening_column(p_other):
                        continue
                    has_closing_peer_h = True
                    break
                if has_closing_peer_h:
                    self.withhold(f, "cip_opening_column_conflicts_with_closing_period")
                    return False, f, val

                ok_sc_h, scale_mult_h, sc_err_h = self._verify_printed_or_prescaled_submission(
                    f,
                    cip_ref,
                    tables=(htk_cur,),
                    pages=(),
                    allow_prescaled=True,
                    is_remap=True,
                )
                if not ok_sc_h:
                    self.withhold(f, sc_err_h or "cip_remap_scale_mismatch")
                    return False, f, val

                chosen_hc = self._find_verified_same_row_html_closing_cell(
                    cip_ref,
                    htk_cur,
                    entity_name=ent,
                    expected_currency=clean(f.get("_currency")),
                )
                scaled_remap_h = (
                    self._compute_html_target_cell_value(
                        chosen_hc,
                        f=f,
                        default_scale_mult=scale_mult_h,
                    )
                    if chosen_hc is not None
                    else None
                )
                if chosen_hc is None or scaled_remap_h is None:
                    self.withhold(f, "unverified_cip_closing_remap")
                    return False, f, val
                val = scaled_remap_h
                f = {
                    **f,
                    "_value": val,
                    "_raw_value": chosen_hc.get("text"),
                    "_ref_id": chosen_hc.get("ref_id") or f["_ref_id"],
                }
                return True, f, val

            h_rid_cur = clean(f.get("header_ref_id"))
            if h_rid_cur:
                h_ref_cur = self.ctx.refs.get(h_rid_cur)
                if not isinstance(h_ref_cur, Mapping):
                    self.withhold(f, "missing_cip_header_ref")
                    return False, f, val
                if (
                    self._ref_tkey(h_ref_cur) != htk_cur
                    or not _is_strict_int(h_ref_cur.get("row"))
                    or not (0 <= h_ref_cur["row"] < cip_ref["row"])
                    or not _is_strict_int(h_ref_cur.get("col"))
                ):
                    self.withhold(f, "misaligned_cip_leaf_header")
                    return False, f, val
                if h_ref_cur["col"] != cip_ref["col"]:
                    raw_hr_band = self._cells_by_tkey_row.get((htk_cur, h_ref_cur["row"]), ())
                    has_exact_col = any(_is_strict_int(c.get("col")) and c["col"] == cip_ref["col"] for c in raw_hr_band)
                    if has_exact_col:
                        # Permit same-closing-group sibling gross <-> net leaf citation on HTML carrying tables.
                        cited_r_h = self._lookup_leaf_role(h_ref_cur.get("text"))
                        own_r_h = [
                            r_l
                            for c in raw_hr_band
                            if _is_strict_int(c.get("col"))
                            and c["col"] == cip_ref["col"]
                            and (r_l := self._lookup_leaf_role(c.get("text"))) in {"gross_carrying_amount", "net_carrying_amount"}
                        ]
                        own_sig_h = tuple(
                            gt for gt in h_gov_cur if self._lookup_leaf_role(gt) is None
                        )
                        cited_gov_h = self._collect_html_column_governing_headers(
                            htk=htk_cur,
                            c_row=cip_ref["row"],
                            c_col=h_ref_cur["col"],
                        )
                        cited_sig_h = tuple(
                            gt for gt in cited_gov_h if self._lookup_leaf_role(gt) is None
                        )
                        if not (
                            cited_r_h in {"gross_carrying_amount", "net_carrying_amount"}
                            and len(own_r_h) == 1
                            and own_r_h[0] != cited_r_h
                            and own_sig_h == cited_sig_h
                        ):
                            self.withhold(f, "misaligned_cip_leaf_header")
                            return False, f, val
                    elif h_ref_cur["col"] > cip_ref["col"]:
                        self.withhold(f, "misaligned_cip_leaf_header")
                        return False, f, val
                    else:
                        left_h_cands = sorted(
                            (c for c in raw_hr_band if _is_strict_int(c.get("col")) and c["col"] <= cip_ref["col"]),
                            key=lambda c: int(c["col"]),
                        )
                        if not left_h_cands or left_h_cands[-1] is not h_ref_cur:
                            self.withhold(f, "misaligned_cip_leaf_header")
                            return False, f, val

            h_years_cur = [yr for gt in h_gov_cur for yr in _extract_standalone_header_years(gt, clean)]
            if (
                h_bad_dt
                or len(set(h_dates)) > 1
                or (h_dates and f_pe_chk and h_dates[0] != f_pe_chk)
                or len(set(h_years_cur)) > 1
                or (
                    h_years_cur
                    and f_pe_chk
                    and _is_valid_iso_calendar_date(f_pe_chk)
                    and any(yr != int(f_pe_chk[:4]) for yr in h_years_cur)
                )
            ):
                self.withhold(f, "cip_header_date_conflict")
                return False, f, val

            if cip_base_role == "cip_balance":
                if not h_gov_cur:
                    self.withhold(f, "missing_cip_header_evidence")
                    return False, f, val
                if any(self._lookup_leaf_role(gt) == "impairment_allowance" for gt in h_gov_cur):
                    self.withhold(f, "cip_impairment_allowance_not_balance")
                    return False, f, val
                scale_mult_cur_h = Decimal(1)
                if not f.get("_vision_override"):
                    ok_pr_h, scale_mult_cur_h, pr_err_h = self._verify_ixbrl_or_table_submission_scale(
                        f,
                        cip_ref,
                        htk=htk_cur,
                        ix_meta=ix_meta,
                    )
                    if not ok_pr_h:
                        self.withhold(f, pr_err_h or "cip_printed_value_mismatch")
                        return False, f, val

                ok_hcg, hcg_val, hcg_cell, hcg_err = self._resolve_html_carrying_group_cell(
                    cip_ref,
                    htk_cur,
                    is_comparative=False,
                    expected_period_end=f_pe_chk,
                    expected_currency=clean(f.get("_currency")),
                )
                if ok_hcg is False:
                    self.withhold(f, hcg_err or "unverified_closing_cip_cell")
                    return False, f, val
                if ok_hcg is None and (
                    clean(cip_ref.get("kind")) == "ixbrl_fact" or isinstance(cip_ref.get("ixbrl_meta"), Mapping)
                ):
                    eff_ix_cur = ix_meta if isinstance(ix_meta, Mapping) else (
                        cip_ref.get("ixbrl_meta") if isinstance(cip_ref.get("ixbrl_meta"), Mapping) else {}
                    )
                    if not _is_compatible_html_carrying_role_concept(
                        "single_balance",
                        eff_ix_cur.get("concept") or eff_ix_cur.get("name"),
                        clean,
                        self.ctx.trad_to_simp,
                    ):
                        self.withhold(f, "unverified_ixbrl_cip_concept")
                        return False, f, val

                has_pos_html_closing = (
                    h_close_kw
                    or (bool(h_dates) and bool(f_pe_chk) and set(h_dates) == {f_pe_chk})
                    or (
                        bool(ix_is_instant)
                        and bool(ix_auth_end)
                        and ix_auth_end == f_pe_chk
                        and not h_is_open
                        and not h_dates
                        and not h_years_cur
                    )
                )
                if not has_pos_html_closing:
                    self.withhold(f, "unverified_closing_cip_cell")
                    return False, f, val

                if ok_hcg is True and hcg_val is not None and hcg_cell is not None:
                    scaled_hcg = self._compute_html_target_cell_value(
                        hcg_cell,
                        f=f,
                        default_scale_mult=scale_mult_cur_h,
                    )
                    if scaled_hcg is None:
                        self.withhold(f, "cip_printed_value_mismatch")
                        return False, f, val
                    if hcg_cell is not cip_ref or scaled_hcg != self.ctx.parse_number_fn(val):
                        val = scaled_hcg
                        f = {
                            **f,
                            "_value": scaled_hcg,
                            "_raw_value": hcg_cell.get("text"),
                            "_ref_id": hcg_cell.get("ref_id") or f["_ref_id"],
                        }
            return True, f, val

        if is_comparative_submission:
            if cip_base_role != "cip_balance":
                self.withhold(f, "comparative_cip_requires_balance_table")
                return False, f, val
            if (
                f.get("_period_type") != "POINT"
                or not f.get("_unit")
                or not f.get("_currency")
                or f.get("_vision_override")
                or (not explicit_submitted_date and not (ix_is_instant and ix_auth_end == f_pe_chk))
            ):
                self.withhold(f, "unverified_comparative_cip_metadata")
                return False, f, val
            if self._is_html_table_grid_cell(cip_ref):
                assert isinstance(cip_ref, Mapping)
                ok_hc, val_hc, cell_hc, err_hc = self._verify_html_comparative_cip_cell(
                    cip_ref,
                    f,
                    ent,
                    expected_period_end=f_pe_chk,
                    ix_meta=ix_meta,
                )
                if ok_hc and val_hc is not None and cell_hc is not None:
                    if cell_hc is not cip_ref or val_hc != self.ctx.parse_number_fn(val):
                        val = val_hc
                        f = {
                            **f,
                            "_value": val_hc,
                            "_raw_value": cell_hc.get("text"),
                            "_ref_id": cell_hc.get("ref_id") or f["_ref_id"],
                        }
                    return True, f, val
                self.withhold(f, err_hc or "unverified_comparative_cip_cell")
                return False, f, val
            if isinstance(cip_ref, Mapping) and clean(cip_ref.get("kind")) == "ixbrl_fact":
                ok_st_prev, err_st_prev = self._verify_standalone_non_table_ixbrl_cip_fact(
                    cip_ref,
                    f,
                    ix_meta=ix_meta,
                    ix_is_instant=ix_is_instant,
                    ix_auth_end=ix_auth_end,
                    expected_period_end=f_pe_chk,
                    is_comparative=True,
                )
                if ok_st_prev:
                    return True, f, val
                self.withhold(f, err_st_prev or "unverified_comparative_cip_non_cell_ref")
                return False, f, val
            self.withhold(f, "unverified_comparative_cip_non_cell_ref")
            return False, f, val

        if not is_comparative_submission and cip_base_role == "cip_balance":
            if (
                isinstance(cip_ref, Mapping)
                and clean(cip_ref.get("kind")) == "pdf_line"
                and _is_strict_int(cip_ref.get("page"))
                and cip_ref["page"] > 0
            ):
                ok_3l, f_3l, val_3l, err_3l = self._evaluate_pdf_three_line_borderless_cip_row(
                    cip_ref,
                    f,
                    val,
                    ent,
                    expected_closing_date=f_pe_chk,
                )
                if ok_3l:
                    return True, f_3l, val_3l
                self.withhold(f, err_3l or "missing_cip_header_evidence")
                return False, f, val
            if isinstance(cip_ref, Mapping) and clean(cip_ref.get("kind")) == "ixbrl_fact":
                ok_st_cur, err_st_cur = self._verify_standalone_non_table_ixbrl_cip_fact(
                    cip_ref,
                    f,
                    ix_meta=ix_meta,
                    ix_is_instant=ix_is_instant,
                    ix_auth_end=ix_auth_end,
                    expected_period_end=f_pe_chk,
                    is_comparative=False,
                )
                if ok_st_cur:
                    return True, f, val
                self.withhold(f, err_st_cur or "missing_cip_header_evidence")
                return False, f, val
            self.withhold(f, "missing_cip_header_evidence")
            return False, f, val

        return True, f, val

    def resolve_group_investment_conflicts(
        self,
        *,
        rec_type: str,
        t_role: str,
        ent_key: str,
        pe: str,
        items: Sequence[dict[str, Any]],
    ) -> tuple[bool, Optional[int]]:
        """Withhold conflicting same-(project, period_end, table_role) CIP ``investment_amount`` values."""
        if rec_type != "construction_project":
            return False, None
        inv_cands: list[tuple[Decimal, int, dict[str, Any]]] = []
        for idx_it, it_c in enumerate(items):
            if it_c["_cap_field"] != "investment_amount":
                continue
            n_c = self.ctx.parse_number_fn(it_c["_value"])
            if n_c is None:
                continue
            _, raw_sc_c = self.ctx.extract_scale_info_fn(it_c["_unit"])
            if raw_sc_c == 1_000_000_000_000:
                sc_val = (n_c * Decimal("1000000000000")).normalize()
            else:
                amt_uc, _ = self.ctx.capacity_amount_unit_and_currency_fn(it_c["_currency"], it_c["_unit"])
                _, u_sc_c = self.ctx.extract_scale_info_fn(amt_uc)
                sc_val = (n_c * Decimal(u_sc_c)).normalize()
            inv_cands.append((sc_val, idx_it, it_c))

        distinct_inv = {sv for sv, _, _ in inv_cands}
        if len(distinct_inv) <= 1:
            return False, None

        resolved_end_idx: Optional[int] = None
        if t_role.partition(":")[0] == "cip_movement" and len(inv_cands) == 2:
            rep_items = [
                x for x in items
                if x["_cap_field"] == "investment_amount_reported" and self.ctx.parse_number_fn(x["_value"]) is not None
            ]
            if len(rep_items) == 1:
                r_rep = self.ctx.refs.get(rep_items[0].get("_ref_id", ""))
                r_0 = self.ctx.refs.get(inv_cands[0][2].get("_ref_id", ""))
                r_1 = self.ctx.refs.get(inv_cands[1][2].get("_ref_id", ""))
                if (
                    isinstance(r_rep, Mapping)
                    and isinstance(r_0, Mapping)
                    and isinstance(r_1, Mapping)
                    and r_0.get("page") == r_1.get("page") == r_rep.get("page")
                    and r_0.get("row") == r_1.get("row") == r_rep.get("row")
                    and all(isinstance(x.get("col"), int) for x in (r_0, r_1, r_rep))
                    and r_0["col"] != r_1["col"]
                ):
                    left_cand, right_cand = (
                        (inv_cands[0], inv_cands[1]) if r_0["col"] < r_1["col"] else (inv_cands[1], inv_cands[0])
                    )
                    left_col = min(r_0["col"], r_1["col"])
                    right_col = max(r_0["col"], r_1["col"])
                    if left_col < r_rep["col"] < right_col:
                        rep_num = self.ctx.parse_number_fn(rep_items[0]["_value"])
                        amt_ur, _ = self.ctx.capacity_amount_unit_and_currency_fn(
                            rep_items[0]["_currency"], rep_items[0]["_unit"]
                        )
                        _, sc_r = self.ctx.extract_scale_info_fn(amt_ur)
                        add_sc = ((rep_num or Decimal(0)) * Decimal(sc_r)).normalize()
                        xfer_sc = Decimal(0)
                        for xf in items:
                            xf_n = self.ctx.parse_number_fn(xf["_value"])
                            if xf["_cap_field"] == "transfer_to_fixed_assets" and xf_n is not None:
                                amt_ux, _ = self.ctx.capacity_amount_unit_and_currency_fn(xf["_currency"], xf["_unit"])
                                _, sc_x = self.ctx.extract_scale_info_fn(amt_ux)
                                xfer_sc += xf_n * Decimal(sc_x)
                        tol_rf = max(Decimal("0.001") * abs(right_cand[0]), Decimal("1"))
                        if abs((left_cand[0] + add_sc - xfer_sc) - right_cand[0]) <= tol_rf:
                            resolved_end_idx = right_cand[1]

        if resolved_end_idx is not None:
            return False, resolved_end_idx

        self.pending_verifications.append({
            "reason": "conflicting_cip_investment_amounts",
            "section": rec_type,
            "table_role": t_role,
            "entity": ent_key,
            "period_end": pe,
            "values": sorted({self.ctx.format_decimal_plain_fn(sv) for sv, _, _ in inv_cands}),
            "ref_ids": sorted({it_c["_ref_id"] for _, _, it_c in inv_cands if it_c.get("_ref_id")}),
        })
        return True, None

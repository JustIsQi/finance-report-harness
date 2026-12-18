"""Deterministic Compiler-JSON Adapter for Native-Source Extraction.

Converts session-grounded ``committed_facts`` and ``evidence_refs`` into
compiler-ready JSON for all three graph domains (``supply``, ``capacity``,
``oversea``) without any LLM calls, or issuer-specific rules.
"""
from __future__ import annotations

import calendar
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from difflib import SequenceMatcher
import functools
from pathlib import Path
import re
from typing import Any, Mapping, Optional, Sequence
import unicodedata

from finance_report_harness.entities import is_anonymous_entity
from finance_report_harness.source_extractor.contract import (
    apply_contract_to_compiler_data,
    derive_week_period_start,
    normalize_person_honorific,
)
from finance_report_harness.source_extractor.cip_stage_b import (
    CipStageBContext,
    CipStageBVerifier,
    is_cip_stage_b_enabled,
)
from finance_report_harness.storage import capacity_graph, oversea_graph, supply_graph

EXTRACTOR_VERSION = "native_v1"

# ---------------------------------------------------------------------------
# Public Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class SourceExtractionRequest:
    """Input specification for a native-source Agent extraction run."""

    graph: str  # "supply" | "capacity" | "oversea"
    market: str  # "A" | "HK" | "US"
    form_type: str
    issuer_name: str
    stock_code: str
    issuer_id: str = ""
    doc_id: str = ""
    report_period_end: str = ""
    release_date: str = ""
    source_type: str = ""  # "pdf" | "html_ixbrl"
    pdf_path: Optional[Path] = None
    html_path: Optional[Path] = None
    page_range: str = ""
    target_pages: Optional[list[int]] = None
    chapter_title: str = ""
    sections_hint: Optional[list[str]] = None
    enable_cip_stage_b: bool = False
    industry: str = ""


@dataclass
class SourceExtractionOutput:
    """Structured output of a native-source Agent extraction run."""

    status: str
    graph: str
    doc_id: str
    compiler_data: dict[str, Any]
    committed_facts: list[dict[str, Any]]
    fact_page_map: dict[int, list[dict[str, Any]]]
    per_page_compiler_data: dict[int, dict[str, Any]]
    extractor_version: str
    cache_hit: bool = False
    usage_summary: dict[str, Any] = field(default_factory=dict)
    route_history: list[dict[str, Any]] = field(default_factory=list)
    error: Optional[str] = None
    evidence_refs: list[dict[str, Any]] = field(default_factory=list)
    traj_statuses: list[str] = field(default_factory=list)
    traj_receipts: list[dict[str, Any]] = field(default_factory=list)
    consensus_trajectories_compiled: list[dict[str, Any]] = field(default_factory=list)
    per_pass_raw_trajectories: list[dict[str, Any]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# General Text, Entity-Name, Negative-Control & Numeric Helpers
# ---------------------------------------------------------------------------

_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_PERIOD_RANGE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})\s*(?:\.\.|/|~|至|到|to)\s*(\d{4}-\d{2}-\d{2})$",
    re.I,
)
_TRAILING_DEFINED_ALIAS_PATTERNS: tuple[re.Pattern[str], ...] = (
    # e.g. （「简称」）, ("Short Name"), （以下简称“简称”）, (hereinafter referred to as "Short")
    re.compile(
        r"\s*[（(]\s*(?:(?:以下)?(?:简称|簡稱|统称|統稱|合称|合稱|称|稱)|"
        r"hereinafter(?:\s+referred\s+to\s+as)?|referred\s+to\s+as|the)?\s*"
        r"[「『“\"'‘][^」』”\"'’]+[」』”\"'’]\s*[)）]\s*$",
        re.I,
    ),
    re.compile(
        r"\s*[（(]\s*(?:以下)?(?:简称|簡稱|统称|統稱|合称|合稱)[：:\s]*[^（）()]+[)）]\s*$",
        re.I,
    ),
)
_MARKDOWN_BOLD_RE = re.compile(r"^\*\*(.+)\*\*$")
_TRAILING_FOOTNOTE_RE = re.compile(
    r"(?:\s*[（(\[]\s*(?:(?:注|註)\s*\d*|notes?\s*\d+)\s*[)）\]]|\s*\[\d+\]|\s*[*†‡#]+)+$",
    re.I,
)
_TRAILING_SUPERSCRIPT_DIGIT_RE = re.compile(r"^(.+[A-Za-z\u4e00-\u9fff])\s+[1-9]$")
_NUMBERED_NOUN_GUARD = frozenset({
    "phase", "tier", "stage", "part", "line", "plant", "unit", "block",
    "type", "quarter", "no", "no.", "model", "level", "group", "series",
    "step", "item", "note", "class", "grade", "category", "tranche",
    "version", "q", "h", "fy", "fy20", "co",
})
_CSRC_SALES_MODE_ENTITY_RE = re.compile(
    r"^(?:直销|经销|代销|分销|直营|加盟|线上|线下|线上销售|线下销售|直销模式|经销模式|直营模式|加盟模式|经销及代理)$",
    re.I,
)
_SPECIFIC_REFINED_FUEL_RE = re.compile(
    r"\b(?:gasoline|naphthas?|heating\s+oils?|kerosene|diesel|aviation\s+fuels?|jet\s+fuels?|heavy\s+fuels?)\b",
    re.I,
)
_AGG_REFINED_SALES_ENTITY_RE = re.compile(
    r"^(?:energy|refined|petroleum)\s+products?\s+sales$",
    re.I,
)
_SUB_CHANNEL_SPLIT_RE = re.compile(
    r"(?:^|[\s/\-—–(（:：])(?:"
    r"b2b|b2c|d2c|dtc|c2c|o2o|"
    r"wholesale|retail|direct(?:[\s\-]+to[\s\-]+consumer)?|indirect|online|offline|"
    r"e[\-\s]?commerce|channel|channels|partner|partners|reseller|resellers|"
    r"distributor|distributors|distribution|dealer|dealers|franchise|franchisee|franchised|"
    r"company[\-\s]?operated|self[\-\s]?operated|third[\-\s]?party|marketplace|"
    r"brick[\-\s]?and[\-\s]?mortar|digital|store|stores|in[\-\s]?store|web|"
    r"commercial|consumer|enterprise|smb|government|institutional|individual|"
    r"oem|odm|obm|own[\-\s]?brand|private[\-\s]?label|"
    r"直销|经销|代销|分销|线上|线下|直营|加盟|零售|批发|电商|自营|联营|内销|外销|渠道|代理"
    r")(?:$|[\s/\-—–)）:：])",
    re.I,
)
_LEADING_LIST_INDEX_RE = re.compile(
    r"^\s*(?:\d+(?:[、)）]|[．.](?!\d))|[（(]\s*\d+\s*[)）]|[一二三四五六七八九十]+[、.．])\s*"
)
_TRAILING_UNIT_PAREN_RE = re.compile(
    r"\s*[（(]\s*(?:"
    r"(?:万|萬|千|百|亿|億)?(?:套|件|吨|噸|台|臺|个|個|支|片|块|塊|条|條|箱|升|只|隻|辆|輛|瓶|盒|袋|根|张|張|座|组|組|米|千米|公里|立方米|平方米|平米|千瓦时|兆瓦时|吉瓦时|千瓦|兆瓦|吉瓦|度)|"
    r"(?:[kMGT]?Wh|[kMGT]?Wp?|[kMGT]?W|kg|kt|mt|t|ton(?:ne)?s?|Mbbls?/d|MMbbls?/d|bbls?/d|bpd|kbpd|mbpd|mmbpd|boe/d|pcs|units?|sets?)"
    r")\s*[)）]\s*$",
    re.I,
)
_DOUBLE_SCALE_FACTORS = frozenset({
    1_000, 10_000, 100_000, 1_000_000, 10_000_000, 100_000_000, 1_000_000_000, 1_000_000_000_000,
})
_ASSET_TITLE_RE = re.compile(r"资产|資產|\bassets?\b", re.I)

# Named-entity sections subject to hard negative-control filtering.
_NAMED_ENTITY_SECTIONS = frozenset({
    "major_customers",
    "major_suppliers",
    "products_services",
    "business_segments",
    "geographic_markets",
    "product_capacity",
    "plant_base_capacity",
    "construction_project",
    "fundraising_project",
    "main_business_composition",
    "product_volumes",
    "shareholders",
    "subsidiaries",
    "related_companies",
    "related_transactions",
})

_SUMMARY_ENTITY_RE = re.compile(
    r"^(?:"
    r"合\s*计|合\s*計|小\s*计|小\s*計|总\s*计|總\s*計|汇\s*总|匯\s*總|"
    r"地区|地區|分地区|分地區|分行业|分行業|分产品|分產品|region|regions|geography|"
    r"集团|集團|本集团|本集團|group|the\s+group|consolidated|"
    r"总\s*(?:销量|銷量|产量|產量|产能|產能|收入|营收|營收|成本|金额|金額|规模|規模)|"
    r"總\s*(?:銷量|產量|產能|收入|營收|成本|金額|規模)|"
    r"(?:销量|銷量|产量|產量|产能|產能)\s*(?:合计|合計|总计|總計|小计|小計)|"
    r"(?:分部|地区|地區|区域|區域|产品|產品|业务|業務|行业|行業|项目|項目|募集资金|募集資金|承诺投资项目|承諾投資項目|"
    r"前五名|前五大|前五名客户|前五名供应商|前五大客户|前五大供应商|主营业务|主營業務|境内|境內|境外|国内|國內|海外|合并|合併)"
    r"(?:合计|合計|小计|小計|总计|總計|汇总|匯總)(?:金额|金額)?|"
    r".*(?:合计|合計|小计|小計|总计|總計)|"
    r"totals?|sub-?totals?|grand\s+totals?|consolidated\s+totals?|"
    r"segment\s+(?:sales|revenues?)|total\s+segment\s+(?:sales|revenues?)|"
    r".*[-—–:]\s*total\s+(?:revenues?\s+from\s+contracts\s+with\s+customers|services|revenues?|products?|sales|operating\s+revenues?)|"
    r"total\s+(?:revenue|revenues|sales|cost|costs|profit|income|assets|segments?|products?|services?|projects?|customers?|suppliers?|all|amount|investments?|capacity)"
    r")[\s:：()（）\[\]【】]*$",
    re.I,
)

_MATRIX_RECONCILING_PREFIX_RE = re.compile(
    r"^(?:corporate(?:\s+and\s+(?:other|eliminations?|unallocated)|\s*/\s*(?:other|eliminations?)|\s+items)?|"
    r"eliminations?|inter-?segment(?:\s+eliminations?)?|reconciling\s+items?|unallocated(?:\s+corporate)?)\s*[-—–:]\s*.+|"
    r"^.+?\s*[-—–:]\s*inter-?segment\b.*$",
    re.I,
)
_SEG_TRAILING_REVENUE_SUFFIX_RE = re.compile(
    r"\s*[-—–]\s*(?:total\s+|net\s+)?revenues?\s*:?\s*$",
    re.I,
)
_UTILIZATION_SOURCE_CUE_RE = re.compile(
    r"utili[sz]|operating\s+rate|load\s+factor|利用率|产能利用|開工率|开工率|负荷率|負荷率|稼动率|稼動率",
    re.I,
)
_PURE_GEO_MARKET_NAME_RE = re.compile(
    r"^(?:"
    r"中国|中国内地|中国大陆|内地|大陆|香港|中国香港|香港特别行政区|澳门|中国澳门|台湾|中国台湾|"
    r"泰国|新加坡|马来西亚|印尼|印度尼西亚|越南|菲律宾|日本|韩国|印度|东南亚|东亚|南亚|亚太|亚太区|亚洲|"
    r"欧洲|北美|北美洲|南美|拉美|美国|英国|德国|法国|澳洲|澳大利亚|新西兰|中东|非洲|"
    r"新市场|其他市场|境内|境外|海外|国内|"
    r"china|mainland\s+china|prc|hong\s+kong(?:\s*\(china\))?|macau|macao|taiwan|greater\s+china|"
    r"thailand|singapore|malaysia|indonesia|vietnam|philippines|japan|korea|south\s+korea|india|"
    r"southeast\s+asia|asean|asia|asia[\s\-]+pacific|apac|europe|emea|north\s+america|americas|latin\s+america|"
    r"united\s+states|u\.s\.a?\.?|usa|uk|united\s+kingdom|australia|new\s+zealand|middle\s+east|africa|"
    r"new\s+markets?|other\s+markets?|overseas|domestic"
    r")$",
    re.I,
)
_FUNDRAISING_TRANCHE_PREFIX_RE = re.compile(
    r"^(?:承接[^\s，,：:()（）]{2,16}?)?"
    r"(?:20\d{2}\s*年(?:度)?)?"
    r"(?:首次公开发行(?:股票|A股|人民币普通股)?|非公开发行(?:股票|A股)?|"
    r"向特定对象发行(?:股票|A股)?|向不特定对象发行可转换公司债券|"
    r"公开发行可转换公司债券|配股|前次募集资金|超募资金)"
    r"(?:募集资金)?(?:承诺投资项目|投资项目)?[\s:：\-—]*",
    re.I,
)
_FUNDRAISING_PROJECT_NOUN_RE = re.compile(
    r"(?:项目|工程|基地|中心|产线|生产线|建设|改造|扩建|研发|升级|车间|工厂|园区|系统|平台)"
)

_CATCHALL_RESIDUAL_RE = re.compile(
    r"^(?:"
    r"其\s*他|其\s*它|"
    r"其他(?:业务|業務|产品|產品|服务|服務|地区|地區|区域|區域|国家|國家|项目|項目|工程|在建工程|零星工程|行业|行業|分部|板块|板塊|收入|成本|客户|客戶|供应商|供應商|项目合计)?|"
    r"零星工程|零星项目|零星項目|零星基建|零星设备|零星設備|其他零星.*|"
    r"(?:.+\s*[-—–:]\s*)?(?:(?:在|於|于)?某一[时時][点點段](?:[内內]?[确確][认認])?|[随隨][时時][间間](?:推移)?|"
    r"(?:(?:recognized|transferred)\s+)?(?:at\s+a\s+point\s+in\s+time|over\s+time))(?:\s*[-—–:]\s*.+)?|"
    r"未分配(?:项目|項目|金额|金額)?|总部|總部|本部|内部抵销|內部抵銷|分部间抵销|分部間抵銷|合并抵销|合併抵銷|抵销|抵銷|抵消|"
    r"公司项目|公司項目|企业项目|企業項目|集团项目|集團項目|总部项目|總部項目|总部及(?:其他|公司项目)|總部及(?:其他|公司項目)|"
    r"other|others|all\s+others?|other\s+(?:[a-z\-]+\s+)?(?:products?|services?|segments?|regions?|countries|country|geographies|locations?|businesses?|operations?|projects?|items?|revenues?|incomes?|activities|corporate(?:\s+expenses?(?:,\s*net)?)?)|"
    r".+\s*[-—–]\s*other\s+(?:revenues?|incomes?)|"
    r"miscellaneous|unallocated(?:\s+corporate(?:\s+(?:items?|expenses?|income|amounts?))?)?|eliminations?|inter-?segment(?:\s+(?:sales|revenues?|eliminations?))?|"
    r"corporate(?:\s*(?:/\s*other|\s+(?:items?|expenses?|and\s+(?:other|unallocated|eliminations?)|&\s*(?:other|unallocated|eliminations?))))?|reconciling\s+items?|headquarters"
    r")[\s:：()（）\[\]【】]*$",
    re.I,
)

_TRAD_FINANCE_TRANS = str.maketrans(
    "補動資營運償還歸銀貸債務負業體項總餘額淨價賬產物為現融購優構發對象專戶來",
    "补动资营运偿还归银贷债务负业体项总余额净价账产物为现融购优构发对象专户来",
)
_GENERIC_BS_CIP_HEADER_RE = re.compile(
    r"^(?:"
    r"在建工程(?:合计|总计|余额|净额|净值|原值|账面价值)?|"
    r"固定资产(?:合计|总计|余额|净额|净值)?|"
    r"工程物资(?:合计|总计)?|"
    r"重要在建工程项目|"
    r"(?:add:\s*)?(?:construction\s+in\s+progress|assets?\s+not\s+yet\s+in\s+service|"
    r"property,?\s*plant\s+and\s+equipment(?:,?\s*net)?|capital\s+work\s+in\s+progress)"
    r")[\s:：()（）\[\]【】]*$",
    re.I,
)
_NON_CAPACITY_FUNDRAISING_RE = re.compile(
    r"^(?:用于)?(?:永久)?补充(?:流动|营运|运营)资金(?:项目)?(?:(?:及|和|与)(?:偿还|归还)(?:银行)?(?:贷款|借款|债务|有息负债|有息债务)(?:项目)?)?$|"
    r"^(?:用于|为)?(?:偿还|归还)(?:现有)?(?:银行)?(?:贷款|借款|债务|有息负债|有息债务)(?:以优化.*资本(?:结构|架构))?(?:项目)?(?:(?:及|和|与)(?:永久)?补充(?:流动|营运|运营)资金(?:项目)?)?$|"
    r"^(?:用于|为)?(?:现有)?(?:银行)?(?:贷款|借款|债务|有息负债|有息债务)再融资(?:项目)?$|"
    r"^(?:用于)?(?:未来)?股份回购(?:项目)?$|"
    r"^(?:20\d{2}年(?:度)?)?(?:向特定对象发行|向不特定对象发行|非公开发行|公开发行|首次公开发行|承接.+?(?:首次公开发行|非公开发行|发行))(?:a股|h股|普通股)?(?:股票|股份|可转换公司债券)?(?:募集资金)?$|"
    r"^补流(?:及还贷)?$|"
    r"^(?:用于)?(?:一般企业用途|一般公司用途|一般营运资金|营运资金及一般企业用途|补充营运资金及一般企业用途)$|"
    r"^(?:debt\s*refinancing|refinancing\s*of\s*(?:existing\s*)?(?:debt|indebtedness|borrowings)|(?:future\s*)?share\s*repurchases?)$|"
    r"^(?:for\s*(?:the\s*)?)?repayment\s*of\s*(?:the\s*|existing\s*)?(?:bank\s*)?(?:loan|credit|debt|borrowings?)(?:\s*facilit(?:y|ies))?(?:\s*(?:and|&)\s*(?:the\s*|existing\s*)?(?:bank\s*)?(?:loan|credit|debt|borrowings?)(?:\s*facilit(?:y|ies))?)*$|"
    r"^(?:working\s*capital|general\s*corporate\s*purposes?)(?:\s*(?:and|&)\s*(?:working\s*capital|general\s*corporate\s*purposes?))*$",
    re.I,
)

_PLACEHOLDER_RAW_VALUES = frozenset({
    "", "-", "--", "---", "—", "–", "−", "/", "n/a", "na", "nil", "none", "null",
    "无", "無", "不适用", "不適用", "未披露",
})

_TEXT_METRIC_NAMES = frozenset({
    "capacity_status", "status", "commissioning_date", "funding_source", "ownership_type",
    "base_name_location", "supply_content", "business_content", "customer_name", "supplier_name",
    "name", "subsidiary_name", "related_party_name", "person_name", "person_name_en",
    "position", "education_level", "sex", "birth", "is_active", "relationship",
    "related_party_type", "transaction_category", "transaction_content", "business_scope",
    "registration_place", "business_place", "industry", "actual_controller",
    "controlling_shareholder", "company_name", "company_name_en", "company_abbr",
    "company_qualification", "company_type", "is_bond_issuer",
    "stock_code", "stock_name", "stock_type", "exchange", "list_dt", "list_status",
    "risk_warning_status", "risk_warning_time", "cancel_risk_warning_time",
    "shareholder_type", "shareholder_nature", "share_type", "pledge_freeze_status",
    "concerted_action_note", "is_major_shareholder", "subsidiary_type",
    "investment_method", "is_wholly_owned", "is_consolidated",
    "is_related_party", "is_major_supplier", "is_major_customer", "is_exceeded",
    "paid_by_related_party", "term_start_date", "term_end_date", "status_change_time",
    "business_country", "business_description",
})

_PHYSICAL_NUMERIC_METRICS = frozenset({
    "capacity_value", "capacity", "capacity_design", "capacity_value_design", "design_capacity",
    "capacity_actual", "capacity_value_actual", "actual_capacity", "capacity_building",
    "capacity_under_construction", "production_vol", "production_volume", "sales_vol",
    "sales_volume", "inventory_vol", "inventory_volume", "rank", "rank_no",
})

_IXBRL_SCALE_TO_WORD: dict[int, str] = {
    0: "",
    3: "thousands",
    6: "millions",
    9: "billions",
}

_ISO_CURRENCIES = frozenset({
    "USD", "CNY", "HKD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "SGD",
    "KRW", "TWD", "MOP", "THB", "MXN", "MYR", "IDR", "VND", "AED", "INR",
    "PHP", "BRL", "ZAR", "SEK", "NOK", "DKK", "NZD", "RUB", "SAR", "PLN",
    "TRY", "ILS", "CLP",
})

_ISO_TO_ZH_CURRENCY: dict[str, str] = {
    "CNY": "人民币",
    "USD": "美元",
    "HKD": "港元",
    "EUR": "欧元",
    "GBP": "英镑",
    "JPY": "日元",
    "AUD": "澳元",
    "CAD": "加元",
    "SGD": "新加坡元",
    "KRW": "韩元",
    "TWD": "新台币",
    "CHF": "瑞士法郎",
    "MOP": "澳门元",
}

_CURRENCY_TOKEN_MAP: dict[str, str] = {
    "CNY": "CNY", "RMB": "CNY", "人民币": "CNY", "人民幣": "CNY", "人民币元": "CNY", "元": "CNY", "¥": "CNY", "￥": "CNY",
    "USD": "USD", "US$": "USD", "美元": "USD", "美金": "USD", "$": "USD",
    "HKD": "HKD", "HK$": "HKD", "港元": "HKD", "港币": "HKD", "港幣": "HKD",
    "EUR": "EUR", "€": "EUR", "欧元": "EUR", "歐元": "EUR",
    "GBP": "GBP", "£": "GBP", "英镑": "GBP", "英鎊": "GBP",
    "JPY": "JPY", "日元": "JPY", "日圆": "JPY",
    "AUD": "AUD", "A$": "AUD", "AU$": "AUD", "澳元": "AUD",
    "CAD": "CAD", "C$": "CAD", "CA$": "CAD", "加元": "CAD",
    "SGD": "SGD", "S$": "SGD", "新加坡元": "SGD", "新元": "SGD",
    "TWD": "TWD", "NT$": "TWD", "新台币": "TWD", "台币": "TWD",
    "KRW": "KRW", "韩元": "KRW", "韓元": "KRW",
    "CHF": "CHF", "瑞士法郎": "CHF", "瑞郎": "CHF",
    "ZAR": "ZAR", "南非兰特": "ZAR",
}

_SCALE_PATTERNS: tuple[tuple[str, int, re.Pattern[str]], ...] = (
    ("trillions", 1_000_000_000_000, re.compile(r"万亿元?|萬億(?:元)?|\btrillions?\b", re.I)),
    ("billions", 1_000_000_000, re.compile(r"\bbillions?\b|十亿|十億|\bbn\b", re.I)),
    ("亿元", 100_000_000, re.compile(r"亿元|億元|(?<!十)亿(?!元)|(?<!十)億(?!元)|\bhundred\s+millions?\b", re.I)),
    ("千万", 10_000_000, re.compile(r"千万元?|千萬(?:元)?")),
    ("millions", 1_000_000, re.compile(r"\b(?:in\s+)?millions?\b|百万元?|百萬(?:元)?|\bmn\b|\bmm\b", re.I)),
    ("万元", 10_000, re.compile(r"万元|萬元|(?<!百|千)万(?!亿|元)|(?<!百|千)萬(?!億|元)")),
    ("thousands", 1_000, re.compile(r"\b(?:in\s+)?thousands?\b|'000s?|\b000s?\b|千元|千港元|千美元|千(?!瓦|米|克|升)", re.I)),
)

_RATIO_METRIC_NAMES = frozenset({
    "supply_percentage", "supply_ratio", "customer_percentage", "customer_proportion",
    "top5_customers_sales_ratio", "top5_customers_related_ratio",
    "top5_suppliers_purchase_ratio", "top5_suppliers_related_ratio",
    "revenue_percentage", "revenue_share", "gross_profit_margin", "gross_margin",
    "operating_margin", "operating_profit_as_a_percent_of_sales",
    "capital_expenditures_share",
    "revenue_yoy", "cost_yoy", "gross_profit_margin_yoy", "gross_margin_yoy",
    "production_yoy", "sales_yoy", "inventory_yoy",
    "shareholding_percentage", "shareholding_ratio", "share_percentage", "share_ratio",
    "vote_percentage", "vote_ratio", "ownership_percentage", "direct_ownership_percentage",
    "indirect_ownership_percentage", "relationship_percentage", "transaction_ratio",
    "capacity_utilization_rate", "utilization_rate", "project_progress",
    "percentage_of_total", "growth_rate",
})

_MONETARY_METRIC_NAMES = frozenset({
    "supply_amount", "supplier_amount", "customer_amount", "sales_amount",
    "top5_customers_sales_amount", "top5_customers_related_amount",
    "top5_suppliers_purchase_amount", "top5_suppliers_related_amount",
    "revenue", "reported_sales", "本期营业收入", "cost", "gross_profit",
    "operating_income", "operating_profit", "reported_operating_profit",
    "adjusted_operating_profit",
    "operating_expenses", "pretax_income", "net_income", "net_profit",
    "r&d_expense", "费用化研发支出", "本期费用化研发投入",
    "long_lived_assets", "non_current_assets", "segment_assets", "total_assets",
    "net_assets", "registered_capital", "compensation",
    "investment_amount", "investment_amount_planned", "investment_planned",
    "investment_amount_reported", "investment_reported",
    "investment_amount_accumulated", "investment_accum",
    "transfer_to_fixed_assets", "transfer_fixed",
    "current_amount", "previous_amount", "approved_quota",
})

_CAPACITY_LOCATION_BY_ROLE: dict[str, str] = {
    "cip_balance": "财务报告 > 报表附注 > 在建工程 > 在建工程情况",
    "cip_movement": "财务报告 > 报表附注 > 在建工程 > 重要在建工程项目本期变动情况",
    "mda_investment": "经营情况讨论与分析 > 重大非股权投资",
    "committed": "募集资金使用情况 > 承诺投资项目情况",
    "changed": "募集资金使用情况 > 变更募集资金投资项目情况",
    "overraised": "募集资金使用情况 > 超募资金明细",
}

_FUNDING_PROGRAM_LABEL: dict[str, str] = {
    "convertible_bond": "可转债",
    "ipo": "首次公开发行",
    "private_placement": "非公开发行",
    "overraised": "超募资金",
}


_UNICODE_SUP_DIGITS = frozenset("⁰¹²³⁴⁵⁶⁷⁸⁹")
_UNICODE_SUP_INNER_CHARS = _UNICODE_SUP_DIGITS | frozenset("0123456789,，/ ")
_ROMAN_NUMERAL_TOKENS = frozenset({"i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x"})
_CJK_ORDINAL_CHARS = frozenset("一二三四五六七八九十零〇百")
_CJK_ORDINAL_NOUNS = frozenset("期号號线線厂廠站区區栋棟座")


def _strip_unicode_superscript_footnotes(s: str) -> str:
    """Strip explicit Unicode superscript footnote markers before NFKC flattens them into plain digits."""
    cur = s.rstrip()
    while cur:
        if cur.endswith("\u207e"):
            open_idx = cur.rfind("\u207d")
            if open_idx > 0:
                inner = cur[open_idx + 1 : -1]
                if inner and all(ch in _UNICODE_SUP_INNER_CHARS for ch in inner):
                    cur = cur[:open_idx].rstrip()
                    continue
        end_i = len(cur)
        pos = end_i
        while pos > 0 and cur[pos - 1] in _UNICODE_SUP_DIGITS:
            pos -= 1
        if pos < end_i and pos > 0:
            sup_run = cur[pos:end_i]
            prefix = cur[:pos]
            has_word = any(ch.isalpha() or ("\u3400" <= ch <= "\u9fff") for ch in prefix)
            if has_word:
                touches_prev = not prefix[-1].isspace()
                p_low = prefix.rstrip().casefold()
                is_unit_exp = (
                    touches_prev
                    and sup_run in {"²", "³"}
                    and any(
                        p_low.endswith(u) and (len(p_low) == len(u) or not p_low[-len(u) - 1].isalpha())
                        for u in ("km", "cm", "mm", "m", "ft", "yd", "in")
                    )
                )
                if not is_unit_exp:
                    cur = prefix.rstrip()
                    continue
        break
    return cur


def _extract_entity_number_tokens(name: Any) -> tuple[str, ...]:
    """Extract ordered numeric, Roman-numeral, and CJK-ordinal identifiers from an entity name."""
    s = _clean_text(name).casefold()
    if not s:
        return ()
    tokens: list[str] = []
    n = len(s)
    i = 0
    while i < n:
        ch = s[i]
        if ch.isascii() and ch.isdigit():
            j = i + 1
            while j < n and s[j].isascii() and s[j].isdigit():
                j += 1
            segs: list[str] = [s[i:j].lstrip("0") or "0"]
            k = j
            while (
                k + 1 < n
                and s[k] == "."
                and s[k + 1].isascii()
                and s[k + 1].isdigit()
            ):
                m_end = k + 2
                while m_end < n and s[m_end].isascii() and s[m_end].isdigit():
                    m_end += 1
                segs.append(s[k + 1 : m_end])
                k = m_end
            tokens.append(".".join(segs))
            i = k
            continue
        if ch.isascii() and ch.isalpha():
            j = i + 1
            while j < n and s[j].isascii() and s[j].isalpha():
                j += 1
            word = s[i:j]
            if word in _ROMAN_NUMERAL_TOKENS:
                tokens.append(f"roman:{word}")
            i = j
            continue
        if ch in _CJK_ORDINAL_CHARS:
            j = i + 1
            while j < n and s[j] in _CJK_ORDINAL_CHARS:
                j += 1
            if j < n and s[j] in _CJK_ORDINAL_NOUNS:
                tokens.append(f"ord:{s[i : j + 1]}")
                i = j + 1
                continue
        i += 1
    return tuple(tokens)


def _compact_alnum_cjk(value: Any) -> str:
    s = _clean_text(value).casefold()
    return "".join(ch for ch in s if ch.isalnum() or ("\u3400" <= ch <= "\u9fff"))


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    s = unicodedata.normalize("NFKC", str(value)).strip()
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def subsidiary_identity_key(fact: Mapping[str, Any]) -> tuple[str, str]:
    """Canonical subsidiary dedup key `(entity_name, extra_jurisdiction)` without `row_id`."""
    ent = _clean_text(
        fact.get("_entity")
        or fact.get("entity")
        or fact.get("subsidiary_name")
        or ""
    )
    extra = fact.get("extra")
    jur = _clean_text(extra.get("jurisdiction") or "") if isinstance(extra, Mapping) else ""
    return (ent, jur)


def clean_entity_name(raw_name: Any, *, section: str = "") -> str:
    """Clean a legal/entity name, stripping defined-term aliases, list prefixes, and unit parens."""
    if raw_name is None:
        return ""
    sec = str(section or "").strip().lower()
    if sec == "plant_base_capacity" and isinstance(raw_name, str) and "::" in raw_name:
        b_raw, _, p_raw = raw_name.partition("::")
        b_clean = clean_entity_name(b_raw, section="plant_base_capacity")
        p_clean = clean_entity_name(p_raw, section="plant_base_capacity")
        return f"{b_clean}::{p_clean}" if (b_clean and p_clean) else (b_clean or p_clean)
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(raw_name))
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return ""
    m_bold = _MARKDOWN_BOLD_RE.match(s)
    if m_bold:
        s = m_bold.group(1).strip()
    s = _strip_unicode_superscript_footnotes(s)
    s = _TRAILING_FOOTNOTE_RE.sub("", s).strip()
    s = supply_graph.strip_footnotes(s)
    if not sec or sec in {"construction_project", "fundraising_project", "product_capacity", "plant_base_capacity"}:
        s = _LEADING_LIST_INDEX_RE.sub("", s).strip()
    if sec in {"fundraising_project", "construction_project"}:
        if len(s) >= 6 and s.startswith(("为", "為")) and any(
            k in s for k in ("提供资金", "提供資金", "募集资金", "所得款项", "建设项目", "工程")
        ):
            s = s[1:].strip()
    if sec == "fundraising_project":
        m_tr = _FUNDRAISING_TRANCHE_PREFIX_RE.match(s)
        if m_tr:
            rem = s[m_tr.end():].strip()
            if len(rem) >= 6 and _FUNDRAISING_PROJECT_NOUN_RE.search(rem):
                s = rem
    if sec in {"related_companies", "related_transactions"}:
        s_before_excl = s
        s = _RELATED_GROUP_EXCLUSION_PAREN_RE.sub("", s).strip()
        if s != s_before_excl:
            m_gsubs = re.match(r"^(.+?)(?:及其(?:子|附[属屬])公司|\s+and\s+its\s+subsidiaries)$", s, re.I)
            if m_gsubs:
                stem_g = m_gsubs.group(1).strip()
                if len(stem_g) >= 2:
                    s = f"{stem_g}集团" if re.search(r"[\u4e00-\u9fff]", stem_g) else f"{stem_g} Group"
    if sec == "persons":
        s = normalize_person_honorific(s, allow_shareholder=False)
    prev = None
    while prev != s:
        prev = s
        for pat in _TRAILING_DEFINED_ALIAS_PATTERNS:
            s = pat.sub("", s).strip()
        s = _strip_unicode_superscript_footnotes(s)
        s = _TRAILING_FOOTNOTE_RE.sub("", s).strip()
        if sec != "plant_base_capacity":
            m_sup = _TRAILING_SUPERSCRIPT_DIGIT_RE.match(s)
            if m_sup:
                prefix = m_sup.group(1).rstrip()
                m_word = re.search(r"([A-Za-z0-9.]+)$", prefix)
                prev_word = m_word.group(1).lower() if m_word else ""
                if prev_word not in _NUMBERED_NOUN_GUARD and prev_word.rstrip(".") not in _NUMBERED_NOUN_GUARD:
                    s = prefix
        if not sec or sec in {"product_capacity", "product_volumes"}:
            s = _TRAILING_UNIT_PAREN_RE.sub("", s).strip()
    return s


_SEGMENT_PRODUCT_SECTIONS = frozenset({
    "business_segments",
    "products_services",
    "main_business_composition",
})
_NON_ANONYMOUS_SEGMENT_LABELS = frozenset({"client", "clients"})


_STOCK_LISTING_PLACE_RE = re.compile(
    r"stock\s+exchange[-\s]*listed|\blisted\s+(?:company|on\s+the)\b|证券交易所上市|聯交所上市",
    re.I,
)
_RELATED_GROUP_EXCLUSION_PAREN_RE = re.compile(
    r"\s*[(（]\s*(?:除本(?:集团|集團|公司).*?外|"
    r"(?:other\s+than|excluding)\s+(?:entities\s+controlled\s+by\s+)?the\s+(?:Group|Company).*?)[)）]\s*$",
    re.I,
)
_GENERIC_PLURAL_COUNTERPARTY_RE = re.compile(
    r"^(?:other\s+(?:u\.?s\.?\s+)?(?:government\s+)?(?:agencies|customers?|clients?|suppliers?)|"
    r"(?:commercial|government|international|foreign|non-u\.?s\.?|domestic|retail|institutional)"
    r"(?:\s+and\s+(?:non-u\.?s\.?|international|foreign|commercial|government))?\s+"
    r"(?:customers?|clients?|agencies|suppliers?))$",
    re.I,
)
_PERSON_AGE_STRING_RE = re.compile(
    r"^(?:现年|現年|年龄|年齡|aged?\s*)?(\d{1,3})\s*(?:岁|歲|years?\s+old)?$",
    re.I,
)
_CAP_MACRO_INDUSTRY_RE = re.compile(
    r"^(?:全球|全国|全國|中国在运|中國在運|世界|global\s+|world(?:wide)?\s+industry\b|china\s+operating\s+nuclear)",
    re.I,
)
_OVERSEA_COST_ELEMENT_ENTITY_RE = re.compile(
    r"(?:^|[-—–:：/])\s*(?:原材料|直接材料|人工工资|直接人工|工资及福利|制造费用|製造費用|"
    r"燃料及动力|燃料及動力|折旧(?:费|費|及摊销)?|能源|低值易耗品|运输费|運輸費|外协加工费)$"
)


def is_filtered_negative_entity(name: Any, *, graph: str = "", section: str = "") -> bool:
    """Return True if an entity name must be dropped under hard negative-control rules."""
    sec = _normalize_section_name(graph, section)
    if sec and sec not in _NAMED_ENTITY_SECTIONS:
        return False
    cleaned = clean_entity_name(name, section=sec)
    if not cleaned:
        return True
    if sec in {"related_companies", "related_transactions"} and (
        _RELATED_TX_BALANCE_SHEET_RE.match(cleaned)
        or _RELATED_TX_BALANCE_SHEET_RE.match(cleaned.translate(_ADAPTER_TRAD_TO_SIMP))
    ):
        return True
    if sec in {"major_customers", "major_suppliers"} and _GENERIC_PLURAL_COUNTERPARTY_RE.fullmatch(cleaned):
        return True
    if sec == "fundraising_project":
        simp = re.sub(r"\s+", "", cleaned.translate(_TRAD_FINANCE_TRANS))
        if _NON_CAPACITY_FUNDRAISING_RE.match(simp):
            return True
    if sec == "construction_project":
        simp = re.sub(r"\s+", " ", cleaned.translate(_TRAD_FINANCE_TRANS)).strip()
        if _GENERIC_BS_CIP_HEADER_RE.fullmatch(simp):
            return True
    if _SUMMARY_ENTITY_RE.fullmatch(cleaned):
        return True
    if _CATCHALL_RESIDUAL_RE.fullmatch(cleaned):
        return True
    if sec in _SEGMENT_PRODUCT_SECTIONS and _MATRIX_RECONCILING_PREFIX_RE.fullmatch(cleaned):
        return True
    if sec in _SEGMENT_PRODUCT_SECTIONS and cleaned.casefold() in _NON_ANONYMOUS_SEGMENT_LABELS:
        return False
    if is_anonymous_entity(cleaned):
        return True
    return False


def _is_blank_or_placeholder_fact(
    raw_fact: Mapping[str, Any],
    *,
    is_numeric_metric: bool,
) -> bool:
    """Return True when a fact's raw_value (or value) is a blank/dash/N/A placeholder."""
    has_raw = "raw_value" in raw_fact and raw_fact.get("raw_value") is not None
    if has_raw:
        raw_s = _clean_text(raw_fact.get("raw_value"))
        if raw_s.lower() in _PLACEHOLDER_RAW_VALUES:
            return True
        if is_numeric_metric and not re.search(r"\d", raw_s):
            return True
        return False
    val = raw_fact.get("value")
    if val is None:
        return True
    if isinstance(val, str):
        val_s = _clean_text(val)
        if val_s.lower() in _PLACEHOLDER_RAW_VALUES:
            return True
        if is_numeric_metric and not re.search(r"\d", val_s):
            return True
    return False


def _parse_number(raw: Any) -> Optional[Decimal]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    if isinstance(raw, (int, float)):
        try:
            d = Decimal(str(raw))
            return d if d.is_finite() else None
        except InvalidOperation:
            return None
    s = _clean_text(raw)
    if not s or s in {"-", "--", "—", "–", "N/A", "n/a", "无", "不适用"}:
        return None
    s = re.sub(r"^(?:approximately|approx\.?|about|roughly|~|约|約)\s*", "", s, flags=re.I)
    s = re.sub(r"(?:US|HK|CN|RMB|USD|HKD|EUR|GBP|JPY)?[$¥￥€£]", "", s, flags=re.I).strip()
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1].strip()
    if s.endswith("%") or s.endswith("％"):
        s = s[:-1].strip()
    s = s.replace(",", "").replace(" ", "")
    if not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", s):
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    if neg and d > 0:
        d = -d
    return d if d.is_finite() else None


def _format_decimal_plain(d: Decimal) -> str:
    norm = format(d, "f")
    if "." in norm:
        norm = norm.rstrip("0").rstrip(".")
    return norm or "0"


def _format_percent_value(raw_val: Any, raw_unit: str = "") -> Optional[str]:
    """Ensure percentage/ratio values always carry a trailing ``%``."""
    s = _clean_text(raw_val)
    if not s:
        return None
    has_pct = s.endswith("%") or s.endswith("％")
    num = _parse_number(s)
    if num is None:
        return s
    u_low = _clean_text(raw_unit).lower()
    if not has_pct and u_low == "ratio" and abs(num) <= Decimal("1"):
        num = num * Decimal("100")
    return f"{_format_decimal_plain(num)}%"


def _extract_iso_currency(raw_curr: Any, raw_unit: Any = "", market: str = "") -> str:
    for candidate in (raw_curr, raw_unit):
        s = _clean_text(candidate)
        if not s:
            continue
        up = s.upper()
        if up in _ISO_CURRENCIES:
            return up
        if s in _CURRENCY_TOKEN_MAP:
            return _CURRENCY_TOKEN_MAP[s]
        if up in _CURRENCY_TOKEN_MAP:
            return _CURRENCY_TOKEN_MAP[up]
        iso_c, _ = oversea_graph.split_currency(s, None)
        if iso_c and iso_c in _ISO_CURRENCIES:
            return iso_c
        for tok, iso in sorted(_CURRENCY_TOKEN_MAP.items(), key=lambda kv: len(kv[0]), reverse=True):
            if len(tok) >= 2 and (tok in s or tok in up):
                return iso
        if "$" in s:
            if "HK" in up:
                return "HKD"
            if "A$" in up or "AU$" in up:
                return "AUD"
            if "C$" in up or "CA$" in up:
                return "CAD"
            return "USD"
        if "元" in s:
            if "港" in s:
                return "HKD"
            if "美" in s:
                return "USD"
            if "欧" in s or "歐" in s:
                return "EUR"
            return "CNY"
    # Fallback by market only if explicitly needed by caller
    if market == "A":
        return "CNY"
    return ""


def _extract_scale_info(raw_unit: Any) -> tuple[str, int]:
    """Return ``(scale_token, factor)`` from a monetary unit string."""
    s = _clean_text(raw_unit)
    if not s:
        return "", 1
    for tok, factor, pat in _SCALE_PATTERNS:
        if pat.search(s):
            return tok, factor
    return "", 1


def _strip_unit_banner_prefix(unit: str) -> str:
    s = _clean_text(unit)
    s = re.sub(r"^(?:单位|單位|unit)[：:\s]*", "", s, flags=re.I).strip()
    if (s.startswith("(") and s.endswith(")")) or (s.startswith("（") and s.endswith("）")):
        s = s[1:-1].strip()
    return s


# ---------------------------------------------------------------------------
# Period Parsing, Normalization & Formatting
# ---------------------------------------------------------------------------


def _infer_period_type_from_dates(start: str, end: str) -> str:
    if not end or not _ISO_DATE_RE.match(end):
        return ""
    if not start or not _ISO_DATE_RE.match(start):
        return "POINT"
    if start == end:
        return "POINT"
    try:
        a = date.fromisoformat(start)
        b = date.fromisoformat(end)
    except ValueError:
        return ""
    days = (b - a).days + 1
    if 330 <= days <= 375:
        return "FY"
    if 70 <= days <= 105:
        return "Q"
    if 150 <= days <= 300:
        return "YTD"
    return "RANGE"


def _month_start_iso(end_iso: str, months: int) -> str:
    try:
        b = date.fromisoformat(end_iso)
    except ValueError:
        return ""
    if b.day != calendar.monthrange(b.year, b.month)[1]:
        return ""
    idx = b.year * 12 + b.month - months
    return date(idx // 12, idx % 12 + 1, 1).isoformat()


def _normalize_period_type(raw_pt: Any) -> str:
    pt = _clean_text(raw_pt).upper()
    if pt in {"FY", "ANNUAL", "FULL_YEAR", "YEAR", "12M"}:
        return "FY"
    if pt in {"YTD", "H1", "1H", "HY", "HALF", "HALF_YEAR", "INTERIM", "6M", "9M"}:
        return "YTD"
    if pt in {"Q", "Q1", "Q2", "Q3", "Q4", "QUARTER", "QUARTERLY", "3M"}:
        return "Q"
    if pt in {"POINT", "INSTANT", "AS_OF", "BALANCE"}:
        return "POINT"
    if pt in {"H2", "2H", "RANGE"}:
        return "RANGE"
    return pt


def _resolve_fact_period_fields(
    fact: Mapping[str, Any],
    request: SourceExtractionRequest,
) -> tuple[str, str, str]:
    """Return ``(period_start, period_end, period_type)`` from a fact dict."""
    ps = _clean_text(fact.get("period_start"))[:10]
    pe = _clean_text(fact.get("period_end"))[:10]
    pt = _normalize_period_type(fact.get("period_type"))
    raw_period = _clean_text(fact.get("period") or fact.get("time_period"))

    if not _ISO_DATE_RE.match(ps):
        ps = ""
    if not _ISO_DATE_RE.match(pe):
        pe = ""

    if (not ps or not pe) and raw_period:
        m_rng = _PERIOD_RANGE_RE.match(raw_period)
        if m_rng:
            ps = ps or m_rng.group(1)
            pe = pe or m_rng.group(2)
        elif _ISO_DATE_RE.match(raw_period):
            pe = pe or raw_period
            if not pt:
                pt = "POINT"
        elif m_yr := re.fullmatch(r"(?:FY\s*)?(20\d{2})\s*(?:年|年度)?", raw_period, re.I):
            yr = m_yr.group(1)
            ps = ps or f"{yr}-01-01"
            pe = pe or f"{yr}-12-31"
            pt = pt or "FY"
        elif m_h := re.fullmatch(r"(20\d{2})\s*[- ]?(?:H1|1H|半年度|上半年|中期)", raw_period, re.I):
            yr = m_h.group(1)
            ps = ps or f"{yr}-01-01"
            pe = pe or f"{yr}-06-30"
            pt = pt or "YTD"
        elif m_q := re.fullmatch(r"(20\d{2})\s*[- ]?Q([1-4])", raw_period, re.I):
            yr, q = int(m_q.group(1)), int(m_q.group(2))
            q_bounds = {
                1: (f"{yr}-01-01", f"{yr}-03-31"),
                2: (f"{yr}-04-01", f"{yr}-06-30"),
                3: (f"{yr}-07-01", f"{yr}-09-30"),
                4: (f"{yr}-10-01", f"{yr}-12-31"),
            }
            ps = ps or q_bounds[q][0]
            pe = pe or q_bounds[q][1]
            pt = pt or "Q"

    if pt == "POINT":
        ps = ""
    elif ps and pe and not pt:
        pt = _infer_period_type_from_dates(ps, pe)

    # Fill missing bounds from request.report_period_end if completely absent
    if not pe and request.report_period_end and _ISO_DATE_RE.match(request.report_period_end[:10]):
        pe = request.report_period_end[:10]
        if not pt:
            form = _clean_text(request.form_type).upper().removesuffix("/A")
            if form in {"ANNUAL", "ARS", "10-K", "20-F", "40-F"}:
                pt = "FY"
            elif form in {"INTERIM", "INTRM"}:
                pt = "YTD"
            elif form in {"10-Q", "QUARTERLY"}:
                pt = "Q"
            elif pe.endswith("-12-31"):
                pt = "FY"
            elif pe.endswith("-06-30"):
                pt = "YTD"
        if pt == "FY" and not ps:
            ps = _month_start_iso(pe, 12)
        elif pt == "YTD" and not ps:
            months = 6 if pe[5:7] == "06" else (9 if pe[5:7] == "09" else 6)
            ps = _month_start_iso(pe, months)
        elif pt == "Q" and not ps:
            ps = _month_start_iso(pe, 3)

    return ps, pe, pt


def format_compiler_period(ps: str, pe: str, pt: str, fallback_raw: str = "") -> str:
    """Format ``(period_start, period_end, period_type)`` into a string accepted by ``report_periods.fact_window``."""
    pt_norm = _normalize_period_type(pt)
    if pt_norm == "POINT" and pe and _ISO_DATE_RE.match(pe):
        return f"As of {pe}"

    if ps and pe and _ISO_DATE_RE.match(ps) and _ISO_DATE_RE.match(pe):
        try:
            a = date.fromisoformat(ps)
            b = date.fromisoformat(pe)
        except ValueError:
            a = b = None
        if a is not None and b is not None and a <= b:
            days = (b - a).days + 1
            is_cal_months = (a.day == 1 and b.day == calendar.monthrange(b.year, b.month)[1])
            actual_months = ((b.year - a.year) * 12 + b.month - a.month + 1) if is_cal_months else None
            if not pt_norm:
                pt_norm = _infer_period_type_from_dates(ps, pe)

            if pt_norm == "FY":
                if actual_months == 12:
                    return f"Twelve months: {ps} to {pe}"
                return f"Fiscal year {ps} to {pe}"
            if pt_norm == "Q":
                if actual_months == 3:
                    return f"Three months: {ps} to {pe}"
                return f"Quarter {ps} to {pe}"
            if pt_norm == "YTD":
                if actual_months == 6:
                    return f"Six months: {ps} to {pe}"
                if actual_months == 9:
                    return f"Nine months: {ps} to {pe}"
                if days % 7 == 0 and (days // 7) in (26, 39):
                    return f"{days // 7} weeks {ps} to {pe}"
                return f"Half-year {ps} to {pe}"
            return f"{ps} to {pe}"

    if pe and _ISO_DATE_RE.match(pe):
        if pt_norm == "FY":
            return f"Year ended {pe}"
        if pt_norm == "Q":
            return f"Three months ended {pe}"
        if pt_norm == "YTD":
            if pe[5:7] == "09":
                return f"Nine months ended {pe}"
            return f"Six months ended {pe}"
        return f"As of {pe}"

    raw = _clean_text(fallback_raw)
    if ".." in raw:
        raw = raw.replace("..", " to ")
    return raw


def _build_period_context(
    request: SourceExtractionRequest,
    calibrated_facts: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Construct a clean, ``sanitize_period_context``-compatible document ``period_context``."""
    form = _clean_text(request.form_type).upper().removesuffix("/A")
    if form in {"ANNUAL", "ARS", "10-K", "20-F", "40-F"}:
        report_type, kind, default_months = "ANNUAL", "FY", 12
    elif form in {"INTERIM", "INTRM"}:
        report_type, kind, default_months = "INTERIM", "YTD", 6
    elif form in {"10-Q", "QUARTERLY"}:
        report_type, kind, default_months = "QUARTERLY", "Q", 3
    else:
        pe_hint = _clean_text(request.report_period_end)[:10]
        if pe_hint.endswith("-06-30"):
            report_type, kind, default_months = "INTERIM", "YTD", 6
        elif pe_hint.endswith(("-03-31", "-09-30")):
            report_type, kind, default_months = "QUARTERLY", "Q", 3
        else:
            report_type, kind, default_months = "ANNUAL", "FY", 12

    pe = _clean_text(request.report_period_end)[:10]
    if not _ISO_DATE_RE.match(pe):
        ends = [
            str(f.get("_period_end") or f.get("period_end") or "")
            for f in calibrated_facts
            if (f.get("_period_end") or f.get("period_end"))
            and _ISO_DATE_RE.match(str(f.get("_period_end") or f.get("period_end")))
        ]
        pe = max(ends) if ends else ""

    if kind == "Q" and pe:
        pe_facts = [f for f in calibrated_facts if (f.get("_period_end") or f.get("period_end")) == pe]
        has_q_at_pe = any((f.get("_period_type") or f.get("period_type")) == "Q" for f in pe_facts)
        has_ytd_at_pe = any((f.get("_period_type") or f.get("period_type")) == "YTD" for f in pe_facts)
        if pe_facts and not has_q_at_pe and has_ytd_at_pe:
            kind = "YTD"
            default_months = 9 if pe.endswith("-09-30") else 6

    def _span_valid_for_kind(ps_s: str, pe_s: str, k: str) -> bool:
        try:
            d_span = (date.fromisoformat(pe_s) - date.fromisoformat(ps_s)).days + 1
        except ValueError:
            return False
        if d_span <= 0:
            return False
        if k == "FY":
            return 300 <= d_span <= 385
        if k == "YTD":
            return 120 <= d_span <= 305
        if k == "Q":
            return 60 <= d_span <= 115
        return d_span <= 385

    ps = ""
    if pe:
        for f in calibrated_facts:
            f_pe = f.get("_period_end") or f.get("period_end")
            f_pt = f.get("_period_type") or f.get("period_type")
            f_ps = f.get("_period_start") or f.get("period_start")
            cand_ps = str(f_ps)[:10] if f_ps else ""
            if f_pe == pe and f_pt == kind and cand_ps and _ISO_DATE_RE.match(cand_ps) and _span_valid_for_kind(cand_ps, pe, kind):
                ps = cand_ps
                break
        if not ps:
            # Fallback to any calibrated fact at `pe` with a valid ISO start_date whose span
            # matches its period_type (e.g., 52/53-week FY fact; rejects multi-year IPO spans).
            for f in calibrated_facts:
                f_pe = f.get("_period_end") or f.get("period_end")
                f_pt = f.get("_period_type") or f.get("period_type")
                f_ps = f.get("_period_start") or f.get("period_start")
                cand_ps = str(f_ps)[:10] if f_ps else ""
                cand_k = str(f_pt) if f_pt in {"FY", "Q", "YTD"} else kind
                if f_pe == pe and cand_ps and _ISO_DATE_RE.match(cand_ps) and _span_valid_for_kind(cand_ps, pe, cand_k):
                    ps = cand_ps
                    if f_pt in {"FY", "Q", "YTD"} and not any(
                        (x.get("_period_end") or x.get("period_end")) == pe
                        and (x.get("_period_type") or x.get("period_type")) == kind
                        for x in calibrated_facts
                    ):
                        kind = str(f_pt)
                    break
        if not ps:
            ps = _month_start_iso(pe, default_months)

    months: Optional[int] = default_months
    weeks: Optional[int] = None
    basis = "unknown"
    fy_start: Optional[str] = None
    fy_end: Optional[str] = None
    fy_label: Optional[str] = None

    if ps and pe and _ISO_DATE_RE.match(ps) and _ISO_DATE_RE.match(pe):
        a = date.fromisoformat(ps)
        b = date.fromisoformat(pe)
        days = (b - a).days + 1
        if a.day == 1 and b.day == calendar.monthrange(b.year, b.month)[1]:
            months = (b.year - a.year) * 12 + b.month - a.month + 1
            if ps.endswith("-01-01") and pe[5:] in {"03-31", "06-30", "09-30", "12-31"}:
                basis = "calendar"
        elif days % 7 == 0:
            weeks = days // 7
            months = None
            basis = "week_based"

        if kind == "FY" and 350 <= days <= 375:
            fy_start = ps
            fy_end = pe
            fy_label = f"FY{pe[:4]}"
            if basis == "unknown":
                basis = "non_calendar"

    # Collect witnessed distinct period windows from all calibrated facts
    seen_periods: set[tuple[str, str, str]] = set()
    periods_list: list[dict[str, Any]] = []
    for f in calibrated_facts:
        f_ps = str(f.get("_period_start") or f.get("period_start") or "")
        f_pe = str(f.get("_period_end") or f.get("period_end") or "")
        f_pt = str(f.get("_period_type") or f.get("period_type") or "")
        if not f_pe or not f_pt or (f_ps, f_pe, f_pt) in seen_periods:
            continue
        seen_periods.add((f_ps, f_pe, f_pt))
        p_months: Optional[int] = None
        p_weeks: Optional[int] = None
        if f_ps and _ISO_DATE_RE.match(f_ps) and _ISO_DATE_RE.match(f_pe):
            fa, fb = date.fromisoformat(f_ps), date.fromisoformat(f_pe)
            fdays = (fb - fa).days + 1
            if fa.day == 1 and fb.day == calendar.monthrange(fb.year, fb.month)[1]:
                p_months = (fb.year - fa.year) * 12 + fb.month - fa.month + 1
            elif fdays % 7 == 0:
                p_weeks = fdays // 7
        periods_list.append({
            "period_start": f_ps or None,
            "period_end": f_pe,
            "period_type": f_pt,
            "period_months": p_months,
            "period_weeks": p_weeks,
            "fiscal_year_label": f"FY{f_pe[:4]}" if f_pt == "FY" else None,
        })

    ctx: dict[str, Any] = {
        "report_type": report_type,
        "report_period_start": ps or None,
        "report_period_end": pe or None,
        "report_period_kind": kind,
        "report_period_months": months,
        "report_period_weeks": weeks,
        "fiscal_year_label": fy_label,
        "fiscal_year_start": fy_start,
        "fiscal_year_end": fy_end,
        "fiscal_calendar_basis": basis,
        "periods": periods_list,
    }
    return ctx


# ---------------------------------------------------------------------------
# Section & Metric Normalization
# ---------------------------------------------------------------------------


def _normalize_section_name(graph: str, raw_section: Any) -> str:
    g = _clean_text(graph).lower()
    s = _clean_text(raw_section).lower().replace("-", "_").replace(" ", "_")
    if g == "supply":
        return {
            "supplier": "major_suppliers",
            "suppliers": "major_suppliers",
            "major_supplier": "major_suppliers",
            "major_suppliers": "major_suppliers",
            "customer": "major_customers",
            "customers": "major_customers",
            "major_customer": "major_customers",
            "major_customers": "major_customers",
            "summary": "supply_chain_summary",
            "supply_chain_summary": "supply_chain_summary",
            "composition": "main_business_composition",
            "revenue_breakdown": "main_business_composition",
            "main_business_composition": "main_business_composition",
            "product_volume": "product_volumes",
            "product_volumes": "product_volumes",
            "shareholder": "shareholders",
            "shareholders": "shareholders",
            "subsidiary": "subsidiaries",
            "subsidiaries": "subsidiaries",
            "related_company": "related_companies",
            "related_companies": "related_companies",
            "related_transaction": "related_transactions",
            "related_transactions": "related_transactions",
            "person": "persons",
            "persons": "persons",
            "company_info": "company_info",
            "stock_info": "stock_info",
        }.get(s, s)
    if g == "capacity":
        return {
            "product": "product_capacity",
            "product_capacity": "product_capacity",
            "plant": "plant_base_capacity",
            "base": "plant_base_capacity",
            "plant_base": "plant_base_capacity",
            "plant_base_capacity": "plant_base_capacity",
            "construction": "construction_project",
            "cip": "construction_project",
            "construction_project": "construction_project",
            "fundraising": "fundraising_project",
            "fundraising_project": "fundraising_project",
        }.get(s, s)
    if g == "oversea":
        return {
            "segment": "business_segments",
            "segments": "business_segments",
            "segment_revenue": "business_segments",
            "business_segment": "business_segments",
            "business_segments": "business_segments",
            "region": "geographic_markets",
            "regions": "geographic_markets",
            "geographic": "geographic_markets",
            "geographic_revenue": "geographic_markets",
            "geographic_market": "geographic_markets",
            "geographic_markets": "geographic_markets",
            "product": "products_services",
            "products": "products_services",
            "product_service": "products_services",
            "products_services": "products_services",
            "total": "financial_performance",
            "consolidated": "financial_performance",
            "financial_performance": "financial_performance",
            "operations": "operations_data",
            "operating_metrics": "operations_data",
            "operations_data": "operations_data",
            "customer": "major_customers",
            "customers": "major_customers",
            "major_customer": "major_customers",
            "major_customers": "major_customers",
            "supplier": "major_suppliers",
            "suppliers": "major_suppliers",
            "major_supplier": "major_suppliers",
            "major_suppliers": "major_suppliers",
            "supply_chain": "supply_chain",
        }.get(s, s)
    return s


# ---------------------------------------------------------------------------
# iXBRL Authoritative Calibration & Evidence Resolution
# ---------------------------------------------------------------------------


def _build_ref_map(evidence_refs: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    ref_map: dict[str, dict[str, Any]] = {}
    for ref in evidence_refs or ():
        if not isinstance(ref, Mapping):
            continue
        rid = _clean_text(ref.get("ref_id"))
        if rid:
            ref_map[rid] = dict(ref)
    return ref_map


def _resolve_fact_page(fact: Mapping[str, Any], ref_map: Mapping[str, Mapping[str, Any]]) -> Optional[int]:
    for key in ("ref_id", "evidence_ref_id", "text_ref_id"):
        rid = _clean_text(fact.get(key))
        if rid and rid in ref_map:
            pg = ref_map[rid].get("page")
            if isinstance(pg, int) and pg > 0:
                return pg
    pg_raw = fact.get("page")
    if isinstance(pg_raw, int) and pg_raw > 0:
        return pg_raw
    if isinstance(pg_raw, str) and pg_raw.strip().isdigit():
        val = int(pg_raw.strip())
        if val > 0:
            return val
    return None


_NON_MONETARY_PHYSICAL_OR_COUNT_UNIT_RE = re.compile(
    r"(?:千瓦时|兆瓦时|吉瓦时|千瓦|兆瓦|吉瓦|瓦|吨|噸|千克|公斤|克|立方米|立方英尺|桶|升|米|千米|公里|"
    r"平方米|平米|公顷|亩|件|台|臺|套|辆|輛|艘|架|座|处|處|条|條|户|戶|人|名|个|個|家|只|隻|笔|筆|张|張|次|单|單|间|間|"
    r"\b(?:[kMGT]?Wh|[kMGT]?Wp?|[kMGT]?W|tons?|tonnes?|mt|kt|kg|bbls?|mbbls?|mmbbls?|boe|mboe|mmboe|"
    r"bpd|kbpd|mbpd|mbd|mcf|mmcf|bcf|tcf|mmbtu|sqft|sqm|km|pcs|units?|sets?|vehicles?|ships?|aircraft|"
    r"stores?|users?|customers?|accounts?|employees?)\b)",
    re.I,
)


@functools.lru_cache(maxsize=64)
def _load_html_ixbrl_period_registry(html_path_str: str, mtime_ns: int) -> dict[tuple[str, str], str]:
    _ = mtime_ns
    if not html_path_str:
        return {}
    try:
        from finance_report_harness.doc_tools.html_ixbrl import extract_ixbrl_period_registry

        txt = Path(html_path_str).read_text(encoding="utf-8", errors="replace")
        return extract_ixbrl_period_registry(txt)
    except Exception:
        return {}


def _get_request_ixbrl_period_registry(request: SourceExtractionRequest) -> dict[tuple[str, str], str]:
    hp = Path(request.html_path) if request.html_path else None
    if hp is None or not hp.is_file():
        return {}
    try:
        mtime_ns = hp.stat().st_mtime_ns
    except OSError:
        return {}
    return _load_html_ixbrl_period_registry(str(hp), mtime_ns)


def _calibrate_fact(
    raw_fact: Mapping[str, Any],
    ref_map: Mapping[str, Mapping[str, Any]],
    request: SourceExtractionRequest,
    *,
    ixbrl_period_registry: Optional[Mapping[tuple[str, str], str]] = None,
) -> dict[str, Any]:
    """Normalize a single committed fact and apply authoritative iXBRL calibration if anchored to an iXBRL ref."""
    fact = dict(raw_fact)
    ref_id = _clean_text(fact.get("ref_id") or fact.get("evidence_ref_id"))
    ref = ref_map.get(ref_id)
    page = _resolve_fact_page(fact, ref_map)

    section = _normalize_section_name(request.graph, fact.get("section") or fact.get("record_type") or "")
    entity_raw = (
        fact.get("entity")
        or fact.get("entity_name")
        or fact.get("project_name")
        or fact.get("product_name")
        or fact.get("product")
        or fact.get("segment_name")
        or fact.get("segment")
        or fact.get("region")
        or fact.get("customer_name")
        or fact.get("supplier_name")
        or fact.get("base_name")
        or fact.get("name")
        or fact.get("subject")
        or ""
    )
    entity = clean_entity_name(entity_raw, section=section)
    if section == "plant_base_capacity" and not (
        fact.get("entity") or fact.get("entity_name") or fact.get("project_name")
    ):
        if fact.get("base_name") and (fact.get("product") or fact.get("product_name")):
            b_cal = clean_entity_name(fact.get("base_name"), section="plant_base_capacity")
            p_cal = _strip_capacity_production_heading(
                clean_entity_name(fact.get("product") or fact.get("product_name"), section="plant_base_capacity")
            )
            entity = f"{b_cal}::{p_cal}" if (b_cal and p_cal) else (b_cal or p_cal)
        elif fact.get("product") or fact.get("product_name"):
            entity = _strip_capacity_production_heading(entity)
    metric = _clean_text(fact.get("metric") or fact.get("field") or "")
    raw_value = fact.get("raw_value")
    value = fact.get("value") if fact.get("value") is not None else raw_value
    unit = _strip_unit_banner_prefix(_clean_text(fact.get("unit") or fact.get("amount_unit") or ""))
    currency = _clean_text(fact.get("currency") or fact.get("currency_unit") or "")

    ps, pe, pt = _resolve_fact_period_fields(fact, request)

    # Authoritative iXBRL calibration
    ixbrl_meta = ref.get("ixbrl_meta") if isinstance(ref, Mapping) else None
    if isinstance(ixbrl_meta, Mapping):
        # 1. Period calibration from xbrli:context
        meta_period = ixbrl_meta.get("period")
        if isinstance(meta_period, Mapping):
            instant = _clean_text(meta_period.get("instant"))[:10]
            s_dt = _clean_text(meta_period.get("start_date"))[:10]
            e_dt = _clean_text(meta_period.get("end_date"))[:10]
            if instant and _ISO_DATE_RE.match(instant):
                ps, pe, pt = "", instant, "POINT"
            elif s_dt and e_dt and _ISO_DATE_RE.match(s_dt) and _ISO_DATE_RE.match(e_dt):
                ps, pe = s_dt, e_dt
                pt = _infer_period_type_from_dates(ps, pe) or pt

        # 2. ISO currency calibration from xbrli:unit
        meta_unit = _clean_text(ixbrl_meta.get("unit"))
        if meta_unit and meta_unit.upper() in _ISO_CURRENCIES:
            currency = meta_unit.upper()

        # 3. Scale calibration from ix:nonFraction @scale (preventing double-scaling!)
        meta_scale = ixbrl_meta.get("scale")
        if isinstance(meta_scale, int) and not isinstance(meta_scale, bool):
            fact_num = _parse_number(value)
            raw_num = _parse_number(ixbrl_meta.get("raw_text"))
            scaled_val_raw = ixbrl_meta.get("scaled_value")
            scaled_num = _parse_number(scaled_val_raw)
            is_ratio_metric = (
                metric.lower() in _RATIO_METRIC_NAMES
                or unit.lower() in {"%", "percent", "percentage", "ratio"}
                or (isinstance(value, str) and value.strip().endswith("%"))
            )

            if meta_scale == -2 and not currency:
                # Percentage in iXBRL (e.g. raw_text="45.2", scale=-2 -> 0.452)
                if raw_num is not None:
                    value = f"{_format_decimal_plain(raw_num)}%"
                unit = "%"
            elif not is_ratio_metric and meta_scale in _IXBRL_SCALE_TO_WORD:
                expected_word = _IXBRL_SCALE_TO_WORD[meta_scale]
                already_scaled = False
                if (
                    meta_scale > 0
                    and fact_num is not None
                    and scaled_num is not None
                    and raw_num is not None
                    and abs(raw_num) > 0
                ):
                    rel_to_scaled = abs(abs(fact_num) - abs(scaled_num)) / max(abs(scaled_num), Decimal("1"))
                    rel_to_raw = abs(abs(fact_num) - abs(raw_num)) / max(abs(raw_num), Decimal("1"))
                    if rel_to_scaled <= Decimal("0.005") and rel_to_raw > Decimal("0.05"):
                        already_scaled = True

                if already_scaled:
                    # Agent already multiplied by 10**scale; clear scale word to avoid double-scaling!
                    unit = currency or ""
                elif expected_word:
                    # Preserve scale word authoritatively
                    unit = expected_word
                else:
                    # scale == 0 (base units): ensure no accidental thousands/millions unit remains
                    unit = currency or ""

        # 4. Authoritative sign negation from ix:nonFraction @sign="-"
        if ixbrl_meta.get("sign") == "-":
            signed_num = _parse_number(value)
            if signed_num is not None and signed_num > 0:
                if isinstance(value, str) and (value.strip().endswith("%") or value.strip().endswith("％")):
                    value = f"-{_format_decimal_plain(signed_num)}%"
                else:
                    value = -signed_num
    elif pe and pt in {"FY", "Q", "YTD"}:
        # Authoritative HTML <xbrli:context> fiscal period anchoring (fixes 52/53-week &
        # calendar-transition plain-HTML tables such as major_customers lacking <ix:nonFraction>).
        reg_ps = (ixbrl_period_registry or {}).get((pe, pt)) if ixbrl_period_registry else None
        if reg_ps and _ISO_DATE_RE.match(reg_ps):
            ps = reg_ps
        elif not ps:
            # Contract P-2: derive exact 52/53-week period_start when explicit week count is printed
            hdr_rid = _clean_text(fact.get("header_ref_id"))
            hint_parts = [
                str(fact.get("period") or ""),
                str((ref or {}).get("text") or "") if isinstance(ref, Mapping) else "",
                str((ref_map.get(hdr_rid) or {}).get("text") or "") if hdr_rid else "",
            ]
            wk_ps = derive_week_period_start(pe, " ".join(hint_parts))
            if wk_ps:
                ps = wk_ps

    # Normalize currency token when monetary
    metric_low = metric.lower().replace(" ", "_")
    is_ratio = (
        metric_low in _RATIO_METRIC_NAMES
        or unit.lower() in {"%", "percent", "percentage", "pct", "ratio", "百分比", "百分点"}
        or (isinstance(value, str) and value.strip().endswith("%"))
    )
    if (
        currency
        and metric_low not in _MONETARY_METRIC_NAMES
        and not _extract_iso_currency("", unit)
        and _NON_MONETARY_PHYSICAL_OR_COUNT_UNIT_RE.search(unit)
    ):
        currency = ""
    is_monetary = (not is_ratio) and (
        metric_low in _MONETARY_METRIC_NAMES
        or bool(_extract_iso_currency(currency, unit))
    )
    if is_ratio:
        currency = ""
    elif is_monetary:
        iso_c = _extract_iso_currency(currency, unit, market=request.market)
        if iso_c:
            currency = iso_c
        # Deterministic double-scaling guard: if agent pre-multiplied value by unit scale S
        # while also keeping the scaled unit (e.g. raw_value="8,430.00", value=84300000, unit="万元"),
        # revert value to raw_num (preserving sign) so downstream compiler scales exactly once.
        if raw_value is not None:
            raw_num = _parse_number(raw_value)
            val_num = _parse_number(value)
            _, unit_scale = _extract_scale_info(unit)
            if (
                raw_num is not None
                and val_num is not None
                and raw_num != 0
                and unit_scale in _DOUBLE_SCALE_FACTORS
            ):
                scale_dec = Decimal(unit_scale)
                ratio_mag = abs(val_num) / abs(raw_num)
                if abs(ratio_mag - scale_dec) / scale_dec <= Decimal("0.01"):
                    value = -abs(raw_num) if val_num < 0 else abs(raw_num)

    is_numeric_metric = (
        metric_low not in _TEXT_METRIC_NAMES
        and (
            is_ratio
            or is_monetary
            or metric_low in _PHYSICAL_NUMERIC_METRICS
            or (isinstance(value, (int, float, Decimal)) and not isinstance(value, bool))
        )
    )
    drop_blank = _is_blank_or_placeholder_fact(raw_fact, is_numeric_metric=is_numeric_metric)

    ref_kind = _clean_text(ref.get("kind")) if isinstance(ref, Mapping) else ""
    table_id = _clean_text(
        fact.get("table_id")
        or (ref.get("table_id") if isinstance(ref, Mapping) else "")
        or ((ref.get("locator") or {}).get("table_id") if isinstance(ref, Mapping) and isinstance(ref.get("locator"), Mapping) else "")
    )
    if not table_id and isinstance(ref, Mapping):
        dom_prefix = _clean_text(ref.get("dom_id")).split("#", 1)[0].split(":", 1)[0]
        if re.fullmatch(r"table_\d+", dom_prefix, re.I):
            table_id = dom_prefix
    vision_override = bool(fact.get("vision_override")) or ref_kind == "pdf_crop"

    return {
        **fact,
        "_ref_id": ref_id,
        "_ref_kind": ref_kind,
        "_table_id": table_id,
        "_vision_override": vision_override,
        "_page": page,
        "_section": section,
        "_entity": entity,
        "_metric": metric,
        "_metric_low": metric_low,
        "_value": value,
        "_raw_value": raw_value,
        "_unit": unit,
        "_currency": currency,
        "_is_ratio": is_ratio,
        "_is_monetary": is_monetary,
        "_drop_blank": drop_blank,
        "_period_start": ps,
        "_period_end": pe,
        "_period_type": pt,
        "_raw_period_end": _clean_text(raw_fact.get("period_end")),
        "_raw_period": _clean_text(raw_fact.get("period") or raw_fact.get("time_period")),
        "_raw_period_type": _clean_text(raw_fact.get("period_type")),
        "_period_str": format_compiler_period(ps, pe, pt, str(fact.get("period") or "")),
        "_table_role": _clean_text(fact.get("table_role") or ""),
        "period_start": ps,
        "period_end": pe,
        "period_type": pt,
    }


# ---------------------------------------------------------------------------
# Graph 1: Supply Compiler-JSON Builder
# ---------------------------------------------------------------------------


def _supply_currency_unit(currency_iso: str, raw_unit: str) -> str:
    """Format currency+scale string understood by ``supply_graph.amount``."""
    scale_tok, factor = _extract_scale_info(raw_unit)
    curr = currency_iso or _extract_iso_currency(raw_unit) or ""
    if factor == 1:
        if curr == "CNY":
            return "元"
        return curr or _strip_unit_banner_prefix(raw_unit)
    if curr == "CNY":
        zh_map = {1_000: "千元", 10_000: "万元", 1_000_000: "百万元", 10_000_000: "千万元", 100_000_000: "亿元", 1_000_000_000: "十亿元"}
        return zh_map.get(factor, f"{scale_tok} CNY")
    if curr:
        en_map = {1_000: "thousands", 10_000: "万", 1_000_000: "millions", 100_000_000: "亿", 1_000_000_000: "billions"}
        tok = en_map.get(factor, scale_tok)
        if tok in {"万", "亿"} and curr in _ISO_TO_ZH_CURRENCY:
            return f"{tok}{_ISO_TO_ZH_CURRENCY[curr]}"
        return f"{curr} {tok}"
    return _strip_unit_banner_prefix(raw_unit)


_SHARE_COUNT_SCALE_PATTERNS: tuple[tuple[int, re.Pattern[str]], ...] = (
    (1_000_000_000, re.compile(r"十亿股?|十億股?|\bbillions?\b", re.I)),
    (100_000_000, re.compile(r"(?<!十)亿股?|(?<!十)億股?|\bhundred\s+millions?\b", re.I)),
    (10_000_000, re.compile(r"千万股?|千萬股?")),
    (1_000_000, re.compile(r"百万股?|百萬股?|\bmillions?\b", re.I)),
    (10_000, re.compile(r"(?<!百|千)万股?|(?<!百|千)萬股?")),
    (1_000, re.compile(r"千股?|\bthousands?\b|'000", re.I)),
)
_SHARE_SUFFIX_STRIP_RE = re.compile(
    r"(?:十亿|十億|千万|千萬|百万|百萬|亿|億|万|萬|千|\bbillions?\b|\bmillions?\b|\bthousands?\b|'000|"
    r"(?:普通|优先|優先|限售|流通|[ABH])?股|份|(?:ordinary|common|preferred)?\s*shares?|adss?|units?|\((?:L|好[仓倉])\))+$",
    re.I,
)
_SUPPLY_SHAREHOLDER_SHARE_FIELDS = frozenset({
    "period_end_holdings", "report_period_change_amount", "restricted_shares",
    "unrestricted_shares", "pledge_freeze_amount",
})
_SUPPLY_STOCK_SHARE_FIELDS = frozenset({
    "total_share_capital", "circulating_share_capital",
})
_SUPPLY_PERSON_SHARE_FIELDS = frozenset({
    "period_start_shares", "period_end_shares",
})


def _extract_share_scale_factor(text_val: Any) -> int:
    s = _clean_text(text_val)
    if not s:
        return 1
    for factor, pat in _SHARE_COUNT_SCALE_PATTERNS:
        if pat.search(s):
            return factor
    return 1


def _parse_share_number(raw: Any) -> Optional[Decimal]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float, Decimal)):
        return _parse_number(raw)
    s = _clean_text(raw)
    if not s:
        return None
    prev = None
    while prev != s:
        prev = s
        s = _SHARE_SUFFIX_STRIP_RE.sub("", s).strip()
    return _parse_number(s)


def _format_supply_share_count(val: Any, raw_unit: str = "", raw_value: Any = None) -> str:
    """Scale share counts by 万股/亿股/千股 when present and format as a clean integer string."""
    val_str = _clean_text(val) if isinstance(val, str) else ""
    inline_factor = _extract_share_scale_factor(val_str) if val_str else 1
    unit_factor = _extract_share_scale_factor(raw_unit)
    num = _parse_share_number(val)
    if num is None:
        return _clean_text(val)
    factor = inline_factor if inline_factor > 1 else unit_factor
    if inline_factor == 1 and unit_factor > 1 and raw_value is not None:
        raw_num = _parse_share_number(raw_value)
        if raw_num is not None and raw_num != 0:
            scale_dec = Decimal(unit_factor)
            ratio_mag = abs(num) / abs(raw_num)
            if abs(ratio_mag - scale_dec) / scale_dec <= Decimal("0.01"):
                factor = 1
    scaled = num * Decimal(factor)
    int_val = int(scaled.to_integral_value(rounding=ROUND_HALF_UP))
    return str(int_val)


_RELATED_TX_BALANCE_SHEET_RE = re.compile(
    r"^(?:应收|应付|预收|预付|其他应收|其他应付|合同资产|合同负债|长期应收|长期应付|"
    r"应收票据|应付票据|应收股利|应付股利|应收利息|应付利息|应收营业款|"
    r"使用权资产|租赁负债|预提费用|递延所得税|吸收存款|存放同业|拆出资金|拆入资金|买入返售|卖出回购|"
    r"應收|應付|預收|預付|其他應收|其他應付|合同資產|合同負債|長期應收|長期應付|"
    r"應收票據|應付票據|應收股利|應付股利|應收利息|應付利息|應收營業款|"
    r"使用權資產|租賃負債|預提費用|遞延所得稅|存放同業|拆出資金|拆入資金|買入返售|賣出回購|"
    r"accounts?\s+(?:receivable|payable)|due\s+(?:from|to)\s+related|"
    r"right-of-use\s+assets?|lease\s+liabilities|accrued\s+expenses?|prepayments?\s+and\s+other).*",
    re.I,
)
_SUPPLY_COMPANY_MONETARY_FIELDS = frozenset({"total_assets", "net_assets", "registered_capital"})
_SUPPLY_SUBSIDIARY_PERIOD_FIELDS = frozenset({"revenue", "operating_profit", "net_profit", "total_assets", "net_assets"})
_SUPPLY_STOCK_CAPITAL_FIELDS = frozenset({
    "total_share_capital",
    "circulating_share_capital",
    "circulating_a_shares",
    "restricted_shares",
})
_SUPPLY_PERIOD_FILTERED_SECTIONS = frozenset({
    "supply_chain_summary",
    "product_volumes",
    "main_business_composition",
})


_INSTITUTION_NATURE_RE = re.compile(
    r"国家|國家|国有|國有|法人|法团|法團|机构|機構|基金|境外|社团|社團|"
    r"state|legal\s+person|institution|fund|nominee|corporation|company",
    re.I,
)
_PERSON_NATURE_RE = re.compile(r"自然人|个人|個人|\bindividual\b", re.I)
_INSTITUTION_NAME_RE = re.compile(
    r"(?:公司|集团|集團|企业|企業|合伙|合夥|银行|銀行|证券|證券|保险|保險|财务|財務|"
    r"投资|投資|资产|資產|资本|資本|控股|基金|基金会|基金會|理事会|理事會|委员会|委員會|"
    r"协会|協會|工会|工會|财政部|財政部|社保|汇金|匯金|结算|結算|政府|国资|國資|"
    r"部|局|厅|廳|院|所|中心|专户|專戶|账户|賬戶|计划|計劃|组合|組合)|"
    r"\b(?:Ltd|Limited|Inc|Corp|Corporation|LLC|PLC|LP|LLP|GmbH|Bank|Fund|Trust|Trustee|"
    r"Nominees|Holdings|Group|Capital|Management|Investments|Ministry|Council|Foundation|Authority)\b",
    re.I,
)
_ZH_PERSON_NAME_RE = re.compile(r"^[\u4e00-\u9fff·•]{2,4}$")
_NON_PERSON_CJK_NOUN_RE = re.compile(
    r"能源|科技|实业|實業|国际|國際|商业|商業|物流|置业|置業|地产|地產|医药|醫藥|生物|"
    r"电子|電子|电气|電氣|通信|通讯|通訊|网络|網絡|汽车|汽車|航空|矿业|礦業|电力|電力|"
    r"化工|机械|機械|建设|建設|发展|發展|贸易|貿易|铁塔|鐵塔|电网|電網|电信|電信|移动|移動|"
    r"联通|聯通|燃气|燃氣|水务|水務|环保|環保|材料|半导体|半導體|软件|軟件|传媒|傳媒|娱乐|娛樂|"
    r"制造|製造|工程|咨询|諮詢|服务|服務|租赁|租賃|理财|理財|账款|賬款|负债|負債|资产|資產|"
    r"费用|費用|准备|準備|存款|贷款|貸款|债券|債券|收益|成本|利润|利潤|收入|支出|现金|現金|"
    r"股本|权益|權益|钢铁|鋼鐵|煤炭|石油|石化|有色|黄金|黃金|铝业|鋁業|铜业|銅業|核电|核電|"
    r"光电|光電|光伏|新能源|新材料|医疗|醫療|药业|藥業|食品|饮料|飲料|酒业|酒業|乳业|乳業|"
    r"服饰|服飾|家居|家电|家電|航运|航運|港口|机场|機場|铁路|鐵路|公路|桥梁|橋樑|建筑|建築"
)


def _infer_party_kind_label(
    name: Any,
    nature: Any = "",
    *,
    allow_cjk_name_person_guess: bool = True,
) -> str:
    """Deterministically infer ``机构投资者`` vs ``自然人`` from party nature or name."""
    nm = _clean_text(name)
    nat = _clean_text(nature)
    nm_core = re.sub(r"[（(][^）)]*[）)]", "", nm).strip()
    if _INSTITUTION_NATURE_RE.search(nat) or _INSTITUTION_NAME_RE.search(nm):
        return "机构投资者"
    if _PERSON_NATURE_RE.search(nat):
        return "自然人"
    if allow_cjk_name_person_guess and _ZH_PERSON_NAME_RE.fullmatch(nm_core) and not _NON_PERSON_CJK_NOUN_RE.search(nm_core):
        return "自然人"
    return ""


def _is_period_filtered_supply_fact(sec: str, met: str) -> bool:
    return (
        sec in _SUPPLY_PERIOD_FILTERED_SECTIONS
        or (sec == "company_info" and met in _SUPPLY_COMPANY_MONETARY_FIELDS)
        or (sec == "subsidiaries" and met in _SUPPLY_SUBSIDIARY_PERIOD_FIELDS)
        or (sec == "stock_info" and met in _SUPPLY_STOCK_CAPITAL_FIELDS)
    )


_PERSON_YM_RE = re.compile(r"^((?:19|20)\d{2})\s*[./年\-]\s*(\d{1,2})\s*月?$")
_PERSON_YMD_RE = re.compile(r"^((?:19|20)\d{2})\s*[./年\-]\s*(\d{1,2})\s*[./月\-]\s*(\d{1,2})\s*日?$")


def _normalize_supply_person_date(val: Any, raw_value: Any = None) -> Any:
    """Normalize YYYY.MM / YYYY/MM / YYYY年MM月 -> YYYY-MM on supply.persons date fields.

    Prefers the string ``raw_value`` when ``val`` was parsed as a JSON float (so ``"2025.10"``
    does not lose its trailing zero as ``2025.1``).
    """
    candidates = []
    if isinstance(raw_value, str) and _clean_text(raw_value):
        candidates.append(_clean_text(raw_value))
    val_s = _clean_text(val)
    if val_s and val_s not in candidates:
        candidates.append(val_s)
    for s in candidates:
        m_full = _PERSON_YMD_RE.fullmatch(s)
        if m_full:
            y, mo, d = int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
            if 1 <= mo <= 12 and 1 <= d <= 31:
                return f"{y:04d}-{mo:02d}-{d:02d}"
        m_ym = _PERSON_YM_RE.fullmatch(s)
        if m_ym:
            y, mo = int(m_ym.group(1)), int(m_ym.group(2))
            if 1 <= mo <= 12:
                return f"{y:04d}-{mo:02d}"
    return val


def _format_supply_monetary_cell(val: Any) -> str:
    num = _parse_number(val)
    if num is not None:
        return _format_decimal_plain(num)
    return _clean_text(val)


def _format_supply_monetary_and_unit(val: Any, currency_iso: str, raw_unit: str) -> tuple[str, str]:
    """Format monetary value and currency+scale string for ``supply_graph.amount``, safely downscaling 1e12."""
    _, factor = _extract_scale_info(raw_unit)
    curr = currency_iso or _extract_iso_currency(raw_unit) or ""
    if factor == 1_000_000_000_000:
        num = _parse_number(val)
        if num is not None:
            if curr == "CNY" or not curr:
                return _format_decimal_plain(num * Decimal("10000")), "亿元"
            return _format_decimal_plain(num * Decimal("1000000")), f"{curr} millions"
    return _format_supply_monetary_cell(val), _supply_currency_unit(currency_iso, raw_unit)


def _supply_canonical_metric(section: str, metric_low: str) -> str:
    if section == "major_suppliers":
        return {
            "supplier_amount": "supply_amount",
            "amount": "supply_amount",
            "purchase_amount": "supply_amount",
            "supply_ratio": "supply_percentage",
            "percentage": "supply_percentage",
            "ratio": "supply_percentage",
            "purchase_percentage": "supply_percentage",
            "content": "supply_content",
            "rank_no": "rank",
        }.get(metric_low, metric_low)
    if section == "major_customers":
        return {
            "sales_amount": "customer_amount",
            "amount": "customer_amount",
            "revenue": "customer_amount",
            "customer_proportion": "customer_percentage",
            "percentage": "customer_percentage",
            "ratio": "customer_percentage",
            "sales_percentage": "customer_percentage",
            "content": "business_content",
            "rank_no": "rank",
        }.get(metric_low, metric_low)
    if section == "supply_chain_summary":
        return {
            "top5_customers_amount": "top5_customers_sales_amount",
            "top5_customer_amount": "top5_customers_sales_amount",
            "top5_customers_ratio": "top5_customers_sales_ratio",
            "top5_customer_ratio": "top5_customers_sales_ratio",
            "related_customer_amount": "top5_customers_related_amount",
            "related_customer_ratio": "top5_customers_related_ratio",
            "top5_suppliers_amount": "top5_suppliers_purchase_amount",
            "top5_supplier_amount": "top5_suppliers_purchase_amount",
            "top5_suppliers_ratio": "top5_suppliers_purchase_ratio",
            "top5_supplier_ratio": "top5_suppliers_purchase_ratio",
            "related_supplier_amount": "top5_suppliers_related_amount",
            "related_supplier_ratio": "top5_suppliers_related_ratio",
        }.get(metric_low, metric_low)
    if section == "main_business_composition":
        return {
            "sale_revenue": "revenue",
            "sales": "revenue",
            "business_cost": "cost",
            "cost_of_sales": "cost",
            "cost_of_revenue": "cost",
            "gross_profits": "gross_profit",
            "gross_margin": "gross_profit_margin",
            "revenue_share": "revenue_percentage",
            "percentage_of_total": "revenue_percentage",
            "gross_margin_yoy": "gross_profit_margin_yoy",
        }.get(metric_low, metric_low)
    if section == "shareholders":
        return {
            "holdings_of_period_end": "period_end_holdings",
            "period_end_shares": "period_end_holdings",
            "shares_held": "period_end_holdings",
            "report_period_exchange_amount": "report_period_change_amount",
            "shareholding_ratio": "shareholding_percentage",
            "share_ratio": "share_percentage",
            "vote_ratio": "vote_percentage",
        }.get(metric_low, metric_low)
    if section == "subsidiaries":
        return {
            "shareholding_percentage": "ownership_percentage",
            "shareholding_ratio": "ownership_percentage",
            "direct_shareholding_ratio": "direct_ownership_percentage",
            "indirect_shareholding_ratio": "indirect_ownership_percentage",
            "vote_ratio": "vote_percentage",
            "total_investment": "investment_amount",
        }.get(metric_low, metric_low)
    if section == "related_companies":
        return {
            "related_ratio": "relationship_percentage",
        }.get(metric_low, metric_low)
    if section == "related_transactions":
        return {
            "amount": "current_amount",
            "prior_amount": "previous_amount",
            "quota": "approved_quota",
            "ratio": "transaction_ratio",
            "category": "transaction_category",
            "content": "transaction_content",
        }.get(metric_low, metric_low)
    if section == "persons":
        return {
            "personal_salary": "compensation",
            "salary": "compensation",
        }.get(metric_low, metric_low)
    if section == "company_info":
        return {
            "company_type": "company_qualification",
            "current_registered_capital": "registered_capital",
        }.get(metric_low, metric_low)
    if section == "stock_info":
        return {
            "total_share_num": "total_share_capital",
            "circulating_share_number": "circulating_share_capital",
            "stock_list_status": "list_status",
        }.get(metric_low, metric_low)
    return metric_low


_COST_SHARE_HEADER_RE = re.compile(
    r"占总成本|占總成本|占营业成本|占營業成本|成本比例|cost\s+ratio|%\s*of\s+total\s+cost",
    re.I,
)
_REVENUE_SHARE_HEADER_RE = re.compile(r"营业收入|營業收入|销售|銷售|revenue|sales", re.I)
_TOP1_SUMMARY_METRIC_RE = re.compile(
    r"top_?1|largest_customer|largest_supplier|single_largest|最大客[户戶]|最大供应|最大供應|第一大",
    re.I,
)
_SUBSIDIARY_DISPOSAL_METHODS = frozenset({"注销", "新设", "处置", "出售", "转让", "清算", "破产", "吸收合并"})
_HKEX_SPOUSE_NATURE_RE = re.compile(r"配偶[权權]益|interest\s+of\s+spouse", re.I)
_SH_NATURE_FOOTNOTE_RE = re.compile(
    r"(?:\s*[（(\[]\s*(?:附[注註]|[注註]|notes?)\s*[0-9a-zA-Z一二三四五六七八九十,\s、]*\s*[)）\]])+$",
    re.I,
)
_LEGAL_CORP_SUFFIX_RE = re.compile(
    r"(?:有限公司|有限责任公司|有限責任公司|股份有限公司|有限合伙|有限合夥|合伙企业|合夥企業|集團有限公司|集团有限公司|股份公司|銀行|银行|财务公司|財務公司|"
    r"理事会|理事會|集团公司|集團公司|总公司|總公司|"
    r"\b(?:limited|ltd\.?|inc\.?|incorporated|corp\.?|corporation|plc|llc|l\.l\.c\.|llp|l\.p\.|"
    r"gmbh|ag|s\.a\.|b\.v\.|n\.v\.|co\.?,?\s*ltd\.?|company)(?:\b|(?<=\.)))\s*$",
    re.I,
)
_GLOSSARY_SELF_OR_REGULATOR_RE = re.compile(
    r"^(?:公司|本公司|本集团|本集團|贵公司|貴公司|贵集团|貴集團|集团|集團|本行|上市公司|发行人|發行人|母公司|"
    r"中国证监会|中國證監會|证监会|證監會|上交所|深交所|北交所|联交所|聯交所|港交所|香港联交所|香港聯交所|"
    r"国资委|國資委|财政部|財政部|央行|人行|银保监会|金监局|交易所|元|万元|亿元|人民币|港元|美元|"
    r"company|the\s+company|group|the\s+group|we|us|our|sec|hkex|stock\s+exchange|sfc|csrc|sse|szse)$",
    re.I,
)
_GLOSSARY_COLLECTIVE_GROUP_RE = re.compile(
    r"(?:及其(?:附属|附屬|子|控股|联营|聯營|合营|合營|下属|下屬)|and\s+its\s+subsidiaries|and\s+its\s+affiliates)",
    re.I,
)
_GLOSSARY_PAGE_MARKER_RE = re.compile(
    r"(?:释\s*义|釋\s*義|常用词语释义|词汇表|詞彙表|简称表|簡稱表|definitions?|glossary)",
    re.I,
)
_GLOSSARY_INLINE_SEP_RE = re.compile(
    r"^\s*[\"“「『']?([^\"”」』'指係\t]{2,28}?)[\"”」』']?\s*(?:指|係指|系指|指的是|means|refers?\s+to)\s+(.+)$",
    re.I,
)
_GLOSSARY_DEF_TAIL_STRIP_RE = re.compile(
    r"(?:[（(][^（）()]{0,60}(?:股份代[号號]|代码|代碼|股票代[码碼]|stock\s+code|注册|註冊|incorporated|原名|前称|前稱)[^（）()]*[)）]|"
    r"[，,]\s*(?:一家|一間|為|为|系|係|是|本公司(?:之)?(?:控股股[东東]|主要股[东東]|唯一股[东東]|附[属屬]公司|全[资資]附[属屬]公司|直[属屬]|最终|最終|实际控制人|實際控制人)|"
    r"本集团|本集團|控股股[东東]|a\s+company|an?\s+exempted|incorporated|established|registered).*$|"
    r"\s+(?:is|was)\s+(?:a\s+company|an?\s+exempted|incorporated|established|registered).*$|"
    r"[。;；].*$)",
    re.I,
)
_LEGAL_DOT_ABBR_END_RE = re.compile(
    r"\b(?:inc|ltd|corp|co|l\.p|l\.l\.c|plc|s\.a|n\.v|b\.v|pte)\.$",
    re.I,
)
_REAL_SHARE_CLASS_RE = re.compile(
    r"(?:人民币普通股|人民幣普通股|境内上市外资股|境內上市外資股|境外上市外资股|境外上市外資股|"
    r"\bclass\s*[abc]\b|^[abc]类股份|^[abc]類股份|^[abh]\s*股|"
    r"优先股|優先股|\bpreferred\b|\bordinary(?:\s+shares?)?\b|普通股|\badrs?\b|\badss?\b)",
    re.I,
)


def _canonical_share_class_bucket(raw_label: str) -> str:
    """Map genuine share-class labels into canonical buckets; non-class labels return 'ORD'."""
    s = _clean_text(raw_label)
    if not s:
        return "ORD"
    low = s.translate(_ADAPTER_TRAD_TO_SIMP).casefold()
    compact = low.replace(" ", "").replace("-", "").replace("_", "")
    words = set(low.replace("-", " ").replace("_", " ").split())
    if "人民币普通股" in low or compact.startswith(("a股", "ashare")):
        return "A"
    if "境外上市外资股" in low or compact.startswith(("h股", "hshare")):
        return "H"
    if "境内上市外资股" in low or compact.startswith(("b股", "bshare")):
        return "B"
    if "class a" in low or compact.startswith(("a类股份", "a_")) or low.startswith("a_"):
        return "CA"
    if "class b" in low or compact.startswith(("b类股份", "b_")) or low.startswith("b_"):
        return "CB"
    if "class c" in low or compact.startswith(("c类股份", "c_")) or low.startswith("c_"):
        return "CC"
    if "优先股" in low or "preferred" in words:
        return "PREF"
    if words & {"adr", "adrs", "ads", "adss"}:
        return "ADR"
    return "ORD"


def _has_legal_corporate_suffix(name: str) -> bool:
    s = _clean_text(name)
    return bool(s and _LEGAL_CORP_SUFFIX_RE.search(s))


def _clean_glossary_legal_definition(raw_def: str) -> str:
    s = _clean_text(raw_def)
    if not s or _GLOSSARY_COLLECTIVE_GROUP_RE.search(s):
        return ""
    s = re.sub(r"^(?:指|係指|系指|指的是|means|refers?\s+to)\s*", "", s, flags=re.I).strip()
    s = _GLOSSARY_DEF_TAIL_STRIP_RE.sub("", s).strip(" ，,。;；:：")
    if s.endswith(".") and not _LEGAL_DOT_ABBR_END_RE.search(s):
        s = s.rstrip(".").strip()
    s = clean_entity_name(s)
    if not s or len(s) < 4 or len(s) > 90:
        return ""
    if _GLOSSARY_COLLECTIVE_GROUP_RE.search(s):
        return ""
    if not _has_legal_corporate_suffix(s):
        return ""
    return s


def _clean_glossary_group_parent_definition(raw_def: str) -> tuple[str, bool]:
    """Extract parent legal name (or parent alias stem) from a collective group definition.
    Returns ``(cleaned_name, has_legal_suffix)``.
    """
    s = _clean_text(raw_def)
    if not s or not _GLOSSARY_COLLECTIVE_GROUP_RE.search(s):
        return "", False
    s = re.sub(r"^(?:指|係指|系指|指的是|means|refers?\s+to)\s*", "", s, flags=re.I).strip()
    head = _GLOSSARY_COLLECTIVE_GROUP_RE.split(s, maxsplit=1)[0].strip(" ，,。;；:：()（）「」『』\"'“”")
    head = _GLOSSARY_DEF_TAIL_STRIP_RE.sub("", head).strip(" ，,。;；:：")
    if head.endswith(".") and not _LEGAL_DOT_ABBR_END_RE.search(head):
        head = head.rstrip(".").strip()
    head = clean_entity_name(head)
    if not head or len(head) < 2 or len(head) > 90:
        return "", False
    if _GLOSSARY_SELF_OR_REGULATOR_RE.match(head):
        return "", False
    return head, _has_legal_corporate_suffix(head)


def _register_glossary_pair(
    raw_alias: str,
    raw_def: str,
    candidates: dict[str, set[str]],
    group_candidates: Optional[dict[str, set[tuple[str, bool]]]] = None,
) -> None:
    def_clean = _clean_glossary_legal_definition(raw_def)
    parts = re.split(r"[、，,/]|\s+(?:or|and)\s+|或", _clean_text(raw_alias))
    if def_clean:
        if re.search(r"控股股[东東]|controlling\s+shareholder", _clean_text(raw_def), re.I):
            candidates["__controlling_parent__"].add(def_clean)
        for part in parts:
            al = _clean_text(part).strip("「」『』\"'“”‘’()（）")
            if not al or len(al) < 2 or len(al) > 28:
                continue
            if _has_legal_corporate_suffix(al) or _GLOSSARY_SELF_OR_REGULATOR_RE.match(al):
                continue
            key = al.translate(_ADAPTER_TRAD_TO_SIMP).casefold()
            candidates[key].add(def_clean)
        return
    if group_candidates is not None:
        g_head, g_is_legal = _clean_glossary_group_parent_definition(raw_def)
        if g_head:
            for part in parts:
                al = _clean_text(part).strip("「」『』\"'“”‘’()（）")
                if not al or len(al) < 2 or len(al) > 28:
                    continue
                if _has_legal_corporate_suffix(al) or _GLOSSARY_SELF_OR_REGULATOR_RE.match(al):
                    continue
                key = al.translate(_ADAPTER_TRAD_TO_SIMP).casefold()
                group_candidates[key].add((g_head, g_is_legal))


def _finalize_glossary_alias_maps(
    candidates: Mapping[str, set[str]],
    group_candidates: Mapping[str, set[tuple[str, bool]]],
    *,
    base_resolved: Optional[Mapping[str, str]] = None,
) -> tuple[dict[str, str], dict[str, str]]:
    resolved: dict[str, str] = {}
    for k, vals in candidates.items():
        if len(vals) == 1:
            resolved[k] = next(iter(vals))

    lookup_single: dict[str, str] = dict(base_resolved or {})
    lookup_single.update(resolved)

    group_resolved: dict[str, str] = {}
    for k, g_vals in group_candidates.items():
        if k in resolved or (base_resolved and k in base_resolved):
            continue
        targets: set[str] = set()
        for g_head, g_is_legal in g_vals:
            if g_is_legal:
                targets.add(g_head)
            else:
                gk = g_head.translate(_ADAPTER_TRAD_TO_SIMP).casefold()
                if gk in lookup_single:
                    targets.add(lookup_single[gk])
        if len(targets) == 1:
            group_resolved[k] = next(iter(targets))

    return resolved, group_resolved


@functools.lru_cache(maxsize=64)
def _parse_pdf_glossary_corporate_aliases_full(pdf_path_str: str, mtime_ns: int) -> tuple[dict[str, str], dict[str, str]]:
    """Deterministically extract ``(single_entity_aliases, group_parent_aliases)`` from formal PDF 释义/Definitions pages."""
    _ = mtime_ns
    if not pdf_path_str:
        return {}, {}
    try:
        import pymupdf as fitz
    except ImportError:
        return {}, {}
    glossary_candidates: dict[str, set[str]] = defaultdict(set)
    glossary_group_candidates: dict[str, set[tuple[str, bool]]] = defaultdict(set)
    try:
        doc = fitz.open(pdf_path_str)
    except Exception:
        return {}, {}
    try:
        n_pages = len(doc)
        if n_pages == 0:
            return {}, {}
        glossary_index_set: set[int] = set(range(0, min(20, n_pages)))
        if n_pages > 20:
            glossary_index_set.update(range(max(20, n_pages - 20), n_pages))
        glossary_pages: list[tuple[int, str]] = []
        for idx in sorted(glossary_index_set):
            pg = doc[idx]
            txt = pg.get_text("text") or ""
            if _GLOSSARY_PAGE_MARKER_RE.search(txt):
                glossary_pages.append((idx, txt))
        if glossary_pages:
            try:
                import pdfplumber  # type: ignore[import-untyped]
            except ImportError:
                pdfplumber = None
            if pdfplumber is not None:
                try:
                    with pdfplumber.open(pdf_path_str) as pdoc:
                        p_count = len(pdoc.pages)
                        for idx, _txt in glossary_pages:
                            if idx >= p_count:
                                continue
                            try:
                                raw_tables = pdoc.pages[idx].extract_tables() or []
                            except Exception:
                                continue
                            for rows in raw_tables:
                                for row in rows or ():
                                    cells = [_clean_text(c) for c in (row or ()) if _clean_text(c)]
                                    if len(cells) == 3 and re.fullmatch(
                                        r"指|係指|系指|指的是|means|refers?\s+to", cells[1], re.I
                                    ):
                                        _register_glossary_pair(cells[0], cells[2], glossary_candidates, glossary_group_candidates)
                                    elif len(cells) == 2:
                                        _register_glossary_pair(cells[0], cells[1], glossary_candidates, glossary_group_candidates)
                except Exception:
                    pass
            for _idx, txt in glossary_pages:
                lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
                for i_ln, ln in enumerate(lines):
                    m_in = _GLOSSARY_INLINE_SEP_RE.match(ln)
                    if m_in:
                        _register_glossary_pair(m_in.group(1), m_in.group(2), glossary_candidates, glossary_group_candidates)
                    elif re.fullmatch(r"指|係指|系指|means", ln, re.I) and 0 < i_ln < len(lines) - 1:
                        _register_glossary_pair(lines[i_ln - 1], lines[i_ln + 1], glossary_candidates, glossary_group_candidates)
                    elif i_ln + 1 < len(lines):
                        al_cand = _clean_text(ln).strip("「」『』\"'“”‘’()（）")
                        if (
                            2 <= len(al_cand) <= 20
                            and not _has_legal_corporate_suffix(al_cand)
                            and not _GLOSSARY_SELF_OR_REGULATOR_RE.match(al_cand)
                            and not any(ch in al_cand for ch in "。；;：:，,")
                        ):
                            def_c = _clean_glossary_legal_definition(lines[i_ln + 1])
                            if def_c:
                                c1 = {ch for ch in al_cand.translate(_ADAPTER_TRAD_TO_SIMP) if "\u4e00" <= ch <= "\u9fff"}
                                if c1:
                                    c2 = {ch for ch in def_c.translate(_ADAPTER_TRAD_TO_SIMP) if "\u4e00" <= ch <= "\u9fff"}
                                    if len(c1 & c2) >= 2:
                                        _register_glossary_pair(al_cand, lines[i_ln + 1], glossary_candidates, glossary_group_candidates)
                                else:
                                    w1 = [w.lower() for w in al_cand.split() if len(w) >= 2]
                                    w2 = [w.lower().strip(".,()") for w in def_c.split() if len(w.strip(".,()")) >= 2]
                                    if any(w in w2 for w in w1 if len(w) >= 3) or (
                                        len(al_cand) >= 2 and al_cand.lower() in "".join(w[0] for w in w2 if w)
                                    ):
                                        _register_glossary_pair(al_cand, lines[i_ln + 1], glossary_candidates, glossary_group_candidates)
    finally:
        doc.close()

    return _finalize_glossary_alias_maps(glossary_candidates, glossary_group_candidates)


def _parse_pdf_glossary_corporate_aliases(pdf_path_str: str, mtime_ns: int) -> dict[str, str]:
    single, _group = _parse_pdf_glossary_corporate_aliases_full(pdf_path_str, mtime_ns)
    return dict(single)


def _extract_filing_glossary_corporate_aliases_full(request: SourceExtractionRequest) -> tuple[dict[str, str], dict[str, str]]:
    single_out: dict[str, str] = {}
    group_out: dict[str, str] = {}
    pdf_p = Path(request.pdf_path) if request.pdf_path else None
    if pdf_p is not None and pdf_p.is_file():
        try:
            mtime_ns = pdf_p.stat().st_mtime_ns
            s_pdf, g_pdf = _parse_pdf_glossary_corporate_aliases_full(str(pdf_p), mtime_ns)
            single_out.update(s_pdf)
            group_out.update(g_pdf)
        except OSError:
            pass
    return single_out, group_out


def _extract_filing_glossary_corporate_aliases(request: SourceExtractionRequest) -> dict[str, str]:
    single, _group = _extract_filing_glossary_corporate_aliases_full(request)
    return single


def extract_pdf_glossary_for_prompt(pdf_path: Optional[Path]) -> tuple[dict[str, str], dict[str, str]]:
    """Public helper for ``extractor.py`` to surface filing 释义/Definitions into supply prompts."""
    if pdf_path is None or not pdf_path.is_file():
        return {}, {}
    try:
        mtime_ns = pdf_path.stat().st_mtime_ns
    except OSError:
        return {}, {}
    single, group = _parse_pdf_glossary_corporate_aliases_full(str(pdf_path), mtime_ns)
    return dict(single), dict(group)


def _strip_shareholder_nature_footnote(raw: Any) -> str:
    s = supply_graph.strip_footnotes(_clean_text(raw))
    return _SH_NATURE_FOOTNOTE_RE.sub("", s).strip()


def _concat_wrapped_pdf_text(prev_val: Any, new_val: Any) -> str:
    """Join wrapped consecutive same-column PDF cell fragments cleanly."""
    a = _clean_text(prev_val)
    b = _clean_text(new_val)
    if not a:
        return b
    if not b:
        return a
    if b == a or b in a:
        return a
    if a in b:
        return b
    if a.endswith("-") or ord(a[-1]) > 127 or ord(b[0]) > 127:
        return f"{a}{b}"
    return f"{a} {b}"


def _build_supply_json(
    calibrated_facts: Sequence[dict[str, Any]],
    request: SourceExtractionRequest,
    period_context: dict[str, Any],
    ref_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> dict[str, Any]:
    refs = ref_map or {}
    report_end = _clean_text(request.report_period_end)[:10] or _clean_text(period_context.get("report_period_end"))[:10]
    company_info: dict[str, Any] = {
        "company_name": _clean_text(request.issuer_name),
        "company_abbr": "",
    }
    stock_info: dict[str, Any] = {
        "stock_code": _clean_text(request.stock_code),
    }

    # Preserve ALL comparative periods on major_suppliers / major_customers, and preserve
    # snapshot/event dates on subsidiaries, persons, shareholders, related_companies,
    # related_transactions, non-monetary company_info, and stock_info. Only filter
    # f_pe != report_end on single-period flow/balance sections.
    pf_facts = [
        f
        for f in calibrated_facts
        if _is_period_filtered_supply_fact(f["_section"], _supply_canonical_metric(f["_section"], f["_metric_low"]))
    ]
    has_current_pf = any(not f["_period_end"] or f["_period_end"] == report_end for f in pf_facts) if report_end else True
    fallback_pf_pe = max((f["_period_end"] for f in pf_facts if f["_period_end"]), default="")

    is_q_report = _clean_text(period_context.get("report_period_kind")).upper() == "Q"
    _title_scope_txt = f"{request.chapter_title or ''} {request.page_range or ''}"
    title_wants_ytd = bool(
        re.search(r"\b(?:six|nine)\s+months?\s+ended\b|\bytd\b|半年度|上半年|前[三六九]季度", _title_scope_txt, re.I)
    )
    ytd_comp_facts = [
        f
        for f in calibrated_facts
        if f["_section"] == "main_business_composition"
        and f["_period_type"] == "YTD"
        and (not report_end or not f["_period_end"] or f["_period_end"] == report_end)
    ]
    prefer_ytd_comp = is_q_report and title_wants_ytd and bool(ytd_comp_facts)
    if prefer_ytd_comp:
        ytd_ps = next((f["_period_start"] for f in ytd_comp_facts if f["_period_start"]), "")
        period_context = {
            **period_context,
            "report_period_kind": "YTD",
            "report_period_start": ytd_ps or period_context.get("report_period_start"),
            "report_period_months": 9 if re.search(r"\bnine\s+months?\b|前三季度", _title_scope_txt, re.I) else 6,
        }
    has_q_comp = (not prefer_ytd_comp) and is_q_report and any(
        f["_section"] == "main_business_composition"
        and f["_period_type"] == "Q"
        and (not report_end or not f["_period_end"] or f["_period_end"] == report_end)
        for f in calibrated_facts
    )

    suppliers_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    customers_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    summary: dict[str, Any] = {}
    comp_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    comp_metric_col: dict[tuple[str, str, str], tuple[str, int]] = {}
    comp_ixbrl_dim_counts: dict[tuple[str, str], int] = {}
    vol_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    shareholder_facts: list[tuple[dict[str, Any], str, str, Any]] = []
    subsidiaries_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    subsidiary_current_pe_fields: dict[tuple[str, str], set[str]] = defaultdict(set)
    sub_ref_kinds_by_key: dict[tuple[str, str], set[str]] = defaultdict(set)
    sub_pages_by_key: dict[tuple[str, str], set[int]] = defaultdict(set)
    sub_pdf_cell_ents_by_page: dict[int, set[str]] = defaultdict(set)
    sub_cell_span_by_key_met: dict[tuple[tuple[str, str], str], tuple[int, int, int]] = {}
    related_co_by_name: dict[str, dict[str, Any]] = {}
    related_tx_facts: list[tuple[dict[str, Any], str, str, Any]] = []
    persons_by_name: dict[str, dict[str, Any]] = {}
    disclosed_company_info_fields: list[str] = []
    disclosed_stock_info_fields: list[str] = []

    for f in calibrated_facts:
        sec = f["_section"]
        ent = f["_entity"]
        met = _supply_canonical_metric(sec, f["_metric_low"])
        val = f["_value"]
        if val is None or (not isinstance(val, bool) and _clean_text(val) == ""):
            continue

        f_pe = f["_period_end"]
        if _is_period_filtered_supply_fact(sec, met):
            if report_end and has_current_pf and f_pe and f_pe != report_end:
                continue
            if not has_current_pf and fallback_pf_pe and f_pe and f_pe != fallback_pf_pe:
                continue
        if sec == "main_business_composition" and prefer_ytd_comp and f["_period_type"] != "YTD":
            continue
        if sec == "main_business_composition" and has_q_comp and f["_period_type"] != "Q":
            continue

        if sec in _NAMED_ENTITY_SECTIONS and is_filtered_negative_entity(ent, graph="supply", section=sec):
            continue

        if sec == "major_suppliers":
            row_pe = f_pe if (f_pe and report_end and f_pe != report_end) else ""
            row_pt = f["_period_type"] if (is_q_report or f["_period_type"] in {"Q", "YTD"}) else ""
            row = suppliers_by_key.setdefault((ent, row_pe, row_pt), {"supplier_name": ent})
            if row_pe or row_pt:
                eff_pe = row_pe or report_end
                row["period_start"] = f["_period_start"] or (f"{eff_pe[:4]}-01-01" if eff_pe.endswith("-12-31") else "")
                if eff_pe:
                    row["period_end"] = eff_pe
                row["period_type"] = row_pt or f["_period_type"] or "FY"
            if met == "supply_amount":
                num_s, cur_unit = _format_supply_monetary_and_unit(val, f["_currency"], f["_unit"])
                row["supply_amount"] = num_s
                if cur_unit:
                    row["currency"] = cur_unit
            elif met == "supply_percentage":
                pct = _format_percent_value(val, f["_unit"])
                if pct:
                    row["supply_percentage"] = pct
            elif met in {"supply_content", "rank", "is_related_party", "is_major_supplier"}:
                row[met] = val
        elif sec == "major_customers":
            row_pe = f_pe if (f_pe and report_end and f_pe != report_end) else ""
            row_pt = f["_period_type"] if (is_q_report or f["_period_type"] in {"Q", "YTD"}) else ""
            row = customers_by_key.setdefault((ent, row_pe, row_pt), {"customer_name": ent})
            if row_pe or row_pt:
                eff_pe = row_pe or report_end
                row["period_start"] = f["_period_start"] or (f"{eff_pe[:4]}-01-01" if eff_pe.endswith("-12-31") else "")
                if eff_pe:
                    row["period_end"] = eff_pe
                row["period_type"] = row_pt or f["_period_type"] or "FY"
            if met == "customer_amount":
                num_s, cur_unit = _format_supply_monetary_and_unit(val, f["_currency"], f["_unit"])
                row["customer_amount"] = num_s
                if cur_unit:
                    row["currency"] = cur_unit
            elif met == "customer_percentage":
                pct = _format_percent_value(val, f["_unit"])
                if pct:
                    row["customer_percentage"] = pct
            elif met in {"business_content", "rank", "is_related_party", "is_major_customer"}:
                row[met] = val
        elif sec == "supply_chain_summary":
            if _TOP1_SUMMARY_METRIC_RE.search(f["_metric_low"]) or _TOP1_SUMMARY_METRIC_RE.search(f["_metric"]):
                continue
            if met.endswith("_ratio"):
                pct = _format_percent_value(val, f["_unit"])
                if pct:
                    if met in summary:
                        ex_num = _parse_number(summary[met])
                        in_num = _parse_number(pct)
                        if ex_num is not None and in_num is not None and abs(in_num) <= abs(ex_num):
                            continue
                    summary[met] = pct
            elif met.endswith("_amount"):
                num_s, cur_unit = _format_supply_monetary_and_unit(val, f["_currency"], f["_unit"])
                if met in summary:
                    ex_num = _parse_number(summary[met])
                    in_num = _parse_number(num_s)
                    _, ex_sc = _extract_scale_info(summary.get(f"{met}_currency") or summary.get("currency") or "")
                    _, in_sc = _extract_scale_info(cur_unit or "")
                    if ex_num is not None and in_num is not None and abs(in_num * Decimal(in_sc)) <= abs(ex_num * Decimal(ex_sc)):
                        continue
                summary[met] = num_s
                if cur_unit:
                    summary[f"{met}_currency"] = cur_unit
                    summary.setdefault("currency", cur_unit)
        elif sec == "main_business_composition":
            btype = _clean_text(f.get("business_type") or f.get("dimension") or "") or "产品分类"
            row = comp_by_key.setdefault((ent, btype), {"product_name": ent, "business_type": btype})
            c_ref = refs.get(f["_ref_id"])
            c_ix = c_ref.get("ixbrl_meta") if isinstance(c_ref, Mapping) else None
            # Leftward current-column precedence on HTML tables: never let a rightward comparative
            # column (e.g. prior-year Q1 col=21) overwrite a leftward current-period cell (col=9).
            if isinstance(c_ref, Mapping) and _clean_text(c_ref.get("kind")) in {"html_cell", "ixbrl_fact"}:
                c_col = c_ref.get("col")
                c_dom = _clean_text(c_ref.get("dom_id"))
                c_tid = c_dom.split(":", 1)[0].split("#", 1)[0] if c_dom else _clean_text(f.get("_table_id"))
                if isinstance(c_col, int) and c_tid:
                    cm_key = (ent, btype, met)
                    prev_col_info = comp_metric_col.get(cm_key)
                    if prev_col_info is not None and prev_col_info[0] == c_tid and c_col > prev_col_info[1]:
                        continue
                    if prev_col_info is None or (prev_col_info[0] == c_tid and c_col < prev_col_info[1]):
                        comp_metric_col[cm_key] = (c_tid, c_col)
            if isinstance(c_ix, Mapping) and isinstance(c_ix.get("dimensions"), Mapping):
                n_dims = len(c_ix["dimensions"])
                prev_n = comp_ixbrl_dim_counts.get((ent, btype))
                comp_ixbrl_dim_counts[(ent, btype)] = n_dims if prev_n is None else min(prev_n, n_dims)
            if met in {"revenue", "cost", "gross_profit"}:
                num_s, cur_unit = _format_supply_monetary_and_unit(val, f["_currency"], f["_unit"])
                existing_cur = row.get("currency")
                if existing_cur and cur_unit and existing_cur != cur_unit:
                    row[met] = f"{num_s}{cur_unit}"
                else:
                    row[met] = num_s
                    if cur_unit:
                        row["currency"] = cur_unit
            elif met in {"revenue_percentage", "gross_profit_margin", "revenue_yoy", "cost_yoy", "gross_profit_margin_yoy"}:
                if met == "revenue_percentage":
                    hdr_rid = _clean_text(f.get("header_ref_id"))
                    hdr_txt = str((refs.get(hdr_rid) or {}).get("text") or "") if hdr_rid else ""
                    ref_obj = refs.get(f["_ref_id"])
                    ref_txt = str((ref_obj or {}).get("text") or "") if isinstance(ref_obj, Mapping) else ""
                    col_hdr_txts: list[str] = []
                    if (
                        not hdr_rid
                        and isinstance(ref_obj, Mapping)
                        and ref_obj.get("kind") == "pdf_cell"
                        and isinstance(ref_obj.get("page"), int)
                        and isinstance(ref_obj.get("col"), int)
                    ):
                        r_pg = ref_obj["page"]
                        r_col = ref_obj["col"]
                        r_row = ref_obj.get("row") if isinstance(ref_obj.get("row"), int) else 999
                        for cand_r in refs.values():
                            if (
                                isinstance(cand_r, Mapping)
                                and cand_r.get("kind") == "pdf_cell"
                                and cand_r.get("page") == r_pg
                                and isinstance(cand_r.get("row"), int)
                                and isinstance(cand_r.get("col"), int)
                            ):
                                cr_row = cand_r["row"]
                                cr_col = cand_r["col"]
                                if (cr_col == r_col and 0 <= cr_row <= 2 and cr_row < r_row) or (cr_row == 0 and cr_col == 0):
                                    ct = _clean_text(cand_r.get("text"))
                                    if ct:
                                        col_hdr_txts.append(ct)
                    ctx_txt = " ".join(
                        t
                        for t in (
                            hdr_txt,
                            *col_hdr_txts,
                            _clean_text(f.get("column_header")),
                            _clean_text(f.get("note")),
                            ref_txt,
                        )
                        if t
                    )
                    if ctx_txt and _COST_SHARE_HEADER_RE.search(ctx_txt) and not _REVENUE_SHARE_HEADER_RE.search(ctx_txt):
                        continue
                pct = _format_percent_value(val, f["_unit"])
                if pct:
                    row[met] = pct
            elif met in {"business_country", "business_description"}:
                row[met] = _clean_text(val)
            for opt_k in ("business_country", "business_description"):
                if f.get(opt_k) and not row.get(opt_k):
                    row[opt_k] = _clean_text(f[opt_k])
        elif sec == "product_volumes":
            u_str = _strip_unit_banner_prefix(f["_unit"])
            row = vol_by_key.setdefault((ent, u_str), {"product_name": ent, "unit": u_str})
            if met in {"production_volume", "sales_volume", "inventory_volume"}:
                row[met] = _format_supply_monetary_cell(val)
            elif met in {"production_yoy", "sales_yoy", "inventory_yoy"}:
                pct = _format_percent_value(val, f["_unit"])
                if pct:
                    row[met] = pct
        elif sec == "shareholders":
            shareholder_facts.append((f, ent, met, val))
        elif sec == "subsidiaries":
            sub_key = subsidiary_identity_key(f)
            row = subsidiaries_by_key.setdefault(sub_key, {"subsidiary_name": ent})
            if sub_key[1]:
                row_extra = dict(row.get("extra") or {}) if isinstance(row.get("extra"), Mapping) else {}
                row_extra.setdefault("jurisdiction", sub_key[1])
                row["extra"] = row_extra
            sub_ref_obj = refs.get(f["_ref_id"])
            if isinstance(sub_ref_obj, Mapping):
                sub_rk = _clean_text(sub_ref_obj.get("kind"))
                if sub_rk:
                    sub_ref_kinds_by_key[sub_key].add(sub_rk)
                sub_pg = sub_ref_obj.get("page")
                if isinstance(sub_pg, int):
                    sub_pages_by_key[sub_key].add(sub_pg)
                    if sub_rk == "pdf_cell":
                        sub_pdf_cell_ents_by_page[sub_pg].add(ent)
            if met in {"ownership_percentage", "direct_ownership_percentage", "indirect_ownership_percentage", "vote_percentage"}:
                pct = _format_percent_value(val, f["_unit"])
                if pct:
                    row[met] = pct
            elif met in {"investment_amount", "total_assets", "registered_capital", "net_assets", "revenue", "operating_profit", "net_profit"}:
                is_cur_pe = bool(report_end and f_pe and f_pe == report_end)
                if met in _SUPPLY_SUBSIDIARY_PERIOD_FIELDS and met in row:
                    if not (is_cur_pe and met not in subsidiary_current_pe_fields[sub_key]):
                        continue
                num_s, cur_unit = _format_supply_monetary_and_unit(val, f["_currency"], f["_unit"])
                if met in row:
                    old_num = _parse_number(row.get(met))
                    new_num = _parse_number(num_s)
                    if old_num is not None and old_num != 0 and new_num is not None and new_num == 0:
                        continue
                existing_cur = row.get("currency")
                if existing_cur and cur_unit and existing_cur != cur_unit:
                    row[met] = f"{num_s}{cur_unit}"
                else:
                    row[met] = num_s
                    if cur_unit:
                        row["currency"] = cur_unit
                if is_cur_pe and met in _SUPPLY_SUBSIDIARY_PERIOD_FIELDS:
                    subsidiary_current_pe_fields[sub_key].add(met)
            elif met in {"is_wholly_owned", "is_consolidated"}:
                row[met] = val
            elif met == "investment_method":
                row[met] = _clean_text(val)
            elif met in {"business_scope", "registration_place", "business_place"}:
                clean_v = _clean_text(val)
                if met in {"registration_place", "business_place"} and _STOCK_LISTING_PLACE_RE.search(clean_v):
                    continue
                if (
                    isinstance(sub_ref_obj, Mapping)
                    and _clean_text(sub_ref_obj.get("kind")) == "pdf_cell"
                    and isinstance(sub_ref_obj.get("page"), int)
                    and isinstance(sub_ref_obj.get("col"), int)
                    and isinstance(sub_ref_obj.get("row"), int)
                ):
                    pg_i = sub_ref_obj["page"]
                    col_i = sub_ref_obj["col"]
                    row_i = sub_ref_obj["row"]
                    prev_span = sub_cell_span_by_key_met.get((sub_key, met))
                    if met in row and prev_span is not None and prev_span[0] == pg_i and prev_span[1] == col_i:
                        prev_row_i = prev_span[2]
                        if 0 < (row_i - prev_row_i) <= 4:
                            row[met] = _concat_wrapped_pdf_text(row[met], clean_v)
                            sub_cell_span_by_key_met[(sub_key, met)] = (pg_i, col_i, row_i)
                        elif 0 < (prev_row_i - row_i) <= 4:
                            row[met] = _concat_wrapped_pdf_text(clean_v, row[met])
                        else:
                            row[met] = clean_v
                            sub_cell_span_by_key_met[(sub_key, met)] = (pg_i, col_i, row_i)
                    else:
                        row[met] = clean_v
                        sub_cell_span_by_key_met[(sub_key, met)] = (pg_i, col_i, row_i)
                else:
                    row[met] = clean_v
            elif met != "subsidiary_name":
                row[met] = val
            for opt_k in ("is_wholly_owned", "is_consolidated", "investment_method"):
                if f.get(opt_k) is not None and f.get(opt_k) != "" and opt_k not in row:
                    row[opt_k] = f[opt_k]
        elif sec == "related_companies":
            row = related_co_by_name.setdefault(ent, {"related_party_name": ent})
            if met == "relationship_percentage":
                pct = _format_percent_value(val, f["_unit"])
                if pct:
                    row[met] = pct
            elif met in {"investment_amount", "total_assets", "registered_capital", "net_assets", "revenue", "operating_profit", "net_profit"}:
                num_s, cur_unit = _format_supply_monetary_and_unit(val, f["_currency"], f["_unit"])
                existing_cur = row.get("currency")
                if existing_cur and cur_unit and existing_cur != cur_unit:
                    row[met] = f"{num_s}{cur_unit}"
                else:
                    row[met] = num_s
                    if cur_unit:
                        row["currency"] = cur_unit
            elif met != "related_party_name":
                row[met] = val
        elif sec == "related_transactions":
            related_tx_facts.append((f, ent, met, val))
        elif sec == "persons":
            row = persons_by_name.setdefault(ent, {"person_name": ent})
            if met == "compensation":
                num_s, cur_unit = _format_supply_monetary_and_unit(val, f["_currency"], f["_unit"])
                row["compensation"] = num_s
                if cur_unit:
                    row["currency"] = cur_unit
            elif met in _SUPPLY_PERSON_SHARE_FIELDS:
                row[met] = _format_supply_share_count(val, f["_unit"], f["_raw_value"])
            elif met in {"term_start_date", "term_end_date", "status_change_time"}:
                row[met] = _normalize_supply_person_date(val, f["_raw_value"])
            elif met == "birth":
                birth_s = _clean_text(val)
                m_age = _PERSON_AGE_STRING_RE.fullmatch(birth_s)
                if m_age and (
                    int(m_age.group(1)) < 1900
                    or any(tok in birth_s.lower() for tok in ("岁", "歲", "aged", "age", "years"))
                ):
                    continue
                row[met] = val
            elif met == "is_active":
                if (
                    _clean_text(request.market).upper() == "HK"
                    and str(val).strip().lower() in {"true", "1", "yes"}
                ):
                    p_ref = refs.get(f["_ref_id"])
                    if isinstance(p_ref, Mapping) and _clean_text(p_ref.get("kind")) == "pdf_line":
                        continue
                row[met] = val
            elif met != "person_name":
                row[met] = val
        elif sec == "company_info":
            if met in {"total_assets", "net_assets", "registered_capital"}:
                num_s, cur_unit = _format_supply_monetary_and_unit(val, f["_currency"], f["_unit"])
                existing_cur = company_info.get("currency")
                if existing_cur and cur_unit and existing_cur != cur_unit:
                    company_info[met] = f"{num_s}{cur_unit}"
                else:
                    company_info[met] = num_s
                    if cur_unit:
                        company_info["currency"] = cur_unit
                if met not in disclosed_company_info_fields:
                    disclosed_company_info_fields.append(met)
            elif met:
                company_info[met] = val
                if met not in disclosed_company_info_fields:
                    disclosed_company_info_fields.append(met)
        elif sec == "stock_info":
            if met in _SUPPLY_STOCK_SHARE_FIELDS:
                stock_info[met] = _format_supply_share_count(val, f["_unit"], f["_raw_value"])
                if met not in disclosed_stock_info_fields:
                    disclosed_stock_info_fields.append(met)
            elif met:
                stock_info[met] = val
                if met not in disclosed_stock_info_fields:
                    disclosed_stock_info_fields.append(met)

    # Subsidiary deterministic guards:
    # 1. Minority-interest ownership_percentage guard & Note 企业集团的构成 ungrounded flag guard
    _sub_pages_with_wholly_hdr: set[int] = set()
    _sub_pages_with_consol_hdr: set[int] = set()
    for r_o in refs.values():
        if isinstance(r_o, Mapping) and _clean_text(r_o.get("kind")) == "pdf_cell" and isinstance(r_o.get("page"), int):
            rt_s = _clean_text(r_o.get("text"))
            if "是否全资" in rt_s or "是否全資" in rt_s:
                _sub_pages_with_wholly_hdr.add(r_o["page"])
            if "是否合并" in rt_s or "是否合併" in rt_s or "纳入合并" in rt_s:
                _sub_pages_with_consol_hdr.add(r_o["page"])
    _sub_type_change_caption_re = re.compile(r"^(?:报告期内|本期|報告期內)?(?:新增|减少|減少|新设|新設).*(?:公司|主体|主體)$")

    for sub_key, sub_row in subsidiaries_by_key.items():
        if _sub_type_change_caption_re.match(_clean_text(sub_row.get("subsidiary_type") or "")):
            sub_row.pop("subsidiary_type", None)
        has_dir_or_ind = "direct_ownership_percentage" in sub_row or "indirect_ownership_percentage" in sub_row
        if "ownership_percentage" in sub_row and has_dir_or_ind:
            own_p = _parse_number(sub_row.get("ownership_percentage"))
            dir_p = _parse_number(sub_row.get("direct_ownership_percentage")) or Decimal("0")
            ind_p = _parse_number(sub_row.get("indirect_ownership_percentage")) or Decimal("0")
            parent_sum = dir_p + ind_p
            if (
                own_p is not None
                and parent_sum > 0
                and abs((parent_sum + own_p) - Decimal("100")) <= Decimal("0.15")
                and abs(own_p - parent_sum) > Decimal("0.5")
            ):
                sub_row.pop("ownership_percentage", None)
        is_note_sub_table = bool(
            "pdf_cell" in sub_ref_kinds_by_key.get(sub_key, set())
            and has_dir_or_ind
            and (_clean_text(sub_row.get("registration_place")) or _clean_text(sub_row.get("business_place")))
        )
        if is_note_sub_table:
            ent_pgs = sub_pages_by_key.get(sub_key, set())
            if not (ent_pgs & _sub_pages_with_wholly_hdr):
                sub_row.pop("is_wholly_owned", None)
            if not (ent_pgs & _sub_pages_with_consol_hdr):
                sub_row.pop("is_consolidated", None)
            if "ownership_percentage" in sub_row:
                own_p2 = _parse_number(sub_row.get("ownership_percentage"))
                dir_p2 = _parse_number(sub_row.get("direct_ownership_percentage")) or Decimal("0")
                ind_p2 = _parse_number(sub_row.get("indirect_ownership_percentage")) or Decimal("0")
                if own_p2 is not None and abs(own_p2 - (dir_p2 + ind_p2)) <= Decimal("0.15"):
                    sub_row.pop("ownership_percentage", None)

    # 2. Drop half-cut page-break pdf_line-only subsidiary fragments on dense pdf_cell subsidiary pages
    for sub_key in list(subsidiaries_by_key.keys()):
        rk_set = sub_ref_kinds_by_key.get(sub_key, set())
        if not rk_set or (rk_set & {"pdf_cell", "html_cell", "ixbrl_fact"}):
            continue
        ent_pgs = sub_pages_by_key.get(sub_key, set())
        if not any(len(sub_pdf_cell_ents_by_page.get(pg, set())) >= 5 for pg in ent_pgs):
            continue
        sub_row = subsidiaries_by_key[sub_key]
        has_dangling_trunc = any(
            _clean_text(sub_row.get(tk) or "").endswith(("、", ",", "，"))
            for tk in ("business_scope", "registration_place", "business_place")
        )
        if has_dangling_trunc:
            subsidiaries_by_key.pop(sub_key, None)

    # 3. 1-char vision_override rare-glyph OCR misread dedup against text-layer-verified subsidiary names
    def _norm_sub_cmp(name_s: str) -> str:
        s = _clean_text(name_s).replace("（", "(").replace("）", ")")
        return re.sub(r"\s+", "", s).casefold()

    _text_layer_blob_norms = [
        _norm_sub_cmp(r.get("text") or "")
        for r in refs.values()
        if isinstance(r, Mapping) and _clean_text(r.get("kind")) in {"pdf_cell", "pdf_line", "html_cell", "html_text"}
    ]
    _non_merge_diff_chars = set("0123456789abcdefghijklmnopqrstuvwxyz一二三四五六七八九十壹贰叁肆伍陆柒捌玖拾")
    verified_sub_ents: dict[tuple[str, str], str] = {}
    unverified_sub_ents: dict[tuple[str, str], str] = {}
    for sub_key in list(subsidiaries_by_key.keys()):
        sub_ent, _sub_jur = sub_key
        ns = _norm_sub_cmp(sub_ent)
        if ns and any(ns in blob for blob in _text_layer_blob_norms if blob):
            verified_sub_ents[sub_key] = ns
        else:
            unverified_sub_ents[sub_key] = ns

    if verified_sub_ents and unverified_sub_ents:
        for ocr_key, ocr_ns in unverified_sub_ents.items():
            if len(ocr_ns) < 7 or ocr_key not in subsidiaries_by_key:
                continue
            ocr_jur = ocr_key[1]
            cands: list[tuple[str, str]] = []
            for ver_key, ver_ns in verified_sub_ents.items():
                if ver_key[1] != ocr_jur or len(ver_ns) != len(ocr_ns) or ver_key not in subsidiaries_by_key:
                    continue
                diffs = [(a, b) for a, b in zip(ocr_ns, ver_ns) if a != b]
                if len(diffs) == 1 and diffs[0][0] not in _non_merge_diff_chars and diffs[0][1] not in _non_merge_diff_chars:
                    cands.append(ver_key)
            if len(cands) == 1:
                dst_row = subsidiaries_by_key[cands[0]]
                src_row = subsidiaries_by_key.pop(ocr_key)
                for k, v in src_row.items():
                    if k != "subsidiary_name" and k not in dst_row:
                        dst_row[k] = v

    # Group shareholder facts by (ent, share_type or row_id), excluding HKEX SFO short/lending positions
    # and synthesizing distinct share_type labels when a single shareholder has multiple share-class rows.
    _sfo_short_text_re = re.compile(
        r"淡[仓倉]|short\s+position|可供借出|lending\s+pool|核准借出代理人|借出代理人|approved\s+lending\s+agent|[（(]\s*[SP]\s*[)）]\s*$",
        re.I,
    )
    _row_id_long_re = re.compile(r"(?:^|[_\-\s])(?:long|l)(?:$|[_\-\s])", re.I)
    _row_id_short_re = re.compile(r"(?:^|[_\-\s])(?:short|s)(?:$|[_\-\s])", re.I)

    ent_has_long_rowid: set[str] = set()
    for f, ent, _met, _val in shareholder_facts:
        r_id = _clean_text(f.get("row_id"))
        if r_id and _row_id_long_re.search(r_id):
            ent_has_long_rowid.add(ent)

    _pure_share_class_exact_re = re.compile(
        r"^(?:a\s*股|b\s*股|h\s*股|人民币普通股|人民幣普通股|境内上市外资股|境內上市外資股|"
        r"境外上市外资股|境外上市外資股|普通股|优先股|優先股|class\s*[abc]|ordinary\s+shares?)$",
        re.I,
    )
    ent_page_group_keys: dict[tuple[str, Optional[int]], set[str]] = defaultdict(set)
    ent_all_group_keys: dict[str, set[str]] = defaultdict(set)
    sh_prepared: list[tuple[dict[str, Any], str, str, Any, str, str]] = []
    for f, ent, met, val in shareholder_facts:
        if met == "shareholder_nature" and _pure_share_class_exact_re.fullmatch(_clean_text(val)):
            met = "share_type"
        s_type = _clean_text(f.get("share_type") or "")
        if not s_type and met == "share_type":
            s_type = _clean_text(val)
        sh_nat = _clean_text(f.get("shareholder_nature") or "")
        raw_v = _clean_text(f.get("_raw_value") or "")
        r_id = _clean_text(f.get("row_id"))
        if any(_sfo_short_text_re.search(t) for t in (s_type, sh_nat, raw_v) if t):
            continue
        if r_id and ent in ent_has_long_rowid and _row_id_short_re.search(r_id):
            continue
        g_key = s_type or r_id
        if g_key:
            ent_page_group_keys[(ent, f["_page"])].add(g_key)
            ent_all_group_keys[ent].add(g_key)
        sh_prepared.append((f, ent, met, val, s_type, g_key))

    _incomplete_cn_sh_nature_prefixes = frozenset({"境内", "境外", "国有", "境内非", "境内非国有", "外资"})
    # Segment stacked tables on the same page by dom_id/table_id or PDF (row, col) table resets
    # so header checks never bleed across distinct tables on a page.
    sh_ref_tkey_by_id: dict[str, str] = {}
    _sh_page_sub_idx: dict[int, int] = {}
    _sh_page_prev_row: dict[int, int] = {}
    _sh_page_seen_coords: dict[tuple[int, int], set[tuple[int, int]]] = defaultdict(set)
    _sh_page_max_y1: dict[tuple[int, int], float] = {}
    for rid_s, r_os in refs.items():
        if not isinstance(r_os, Mapping):
            continue
        dom_s = _clean_text(r_os.get("dom_id"))
        if "#" in dom_s:
            tk_s = dom_s.split("#", 1)[0]
        elif ":" in dom_s:
            tk_s = dom_s.split(":", 1)[0]
        else:
            tid_s = _clean_text(r_os.get("table_id"))
            if tid_s:
                tk_s = tid_s
            else:
                pg_s = r_os.get("page")
                rw_s = r_os.get("row")
                cl_s = r_os.get("col")
                if isinstance(pg_s, int) and pg_s > 0:
                    if isinstance(rw_s, int) and rw_s >= 0:
                        prev_rs = _sh_page_prev_row.get(pg_s)
                        sub_is = _sh_page_sub_idx.get(pg_s, 0)
                        coord_rc = (rw_s, cl_s) if isinstance(cl_s, int) else None
                        bb_s = r_os.get("bbox")
                        y0_s = float(bb_s[1]) if isinstance(bb_s, (list, tuple)) and len(bb_s) == 4 and isinstance(bb_s[1], (int, float)) else None
                        y1_s = float(bb_s[3]) if isinstance(bb_s, (list, tuple)) and len(bb_s) == 4 and isinstance(bb_s[3], (int, float)) else None
                        prev_max_y1 = _sh_page_max_y1.get((pg_s, sub_is))
                        new_sub_tbl = (
                            (prev_rs is not None and rw_s == 0 and prev_rs >= 2)
                            or (coord_rc is not None and coord_rc in _sh_page_seen_coords[(pg_s, sub_is)])
                            or (
                                prev_rs is not None
                                and rw_s <= prev_rs
                                and y0_s is not None
                                and prev_max_y1 is not None
                                and y0_s >= prev_max_y1
                            )
                        )
                        if new_sub_tbl:
                            sub_is += 1
                            _sh_page_sub_idx[pg_s] = sub_is
                        _sh_page_prev_row[pg_s] = rw_s
                        if coord_rc is not None:
                            _sh_page_seen_coords[(pg_s, sub_is)].add(coord_rc)
                        if y1_s is not None:
                            _sh_page_max_y1[(pg_s, sub_is)] = max(_sh_page_max_y1.get((pg_s, sub_is), y1_s), y1_s)
                        tk_s = f"page_{pg_s}_t{sub_is}"
                    else:
                        tk_s = f"page_{pg_s}"
                else:
                    tk_s = ""
        sh_ref_tkey_by_id[rid_s] = tk_s

    def _sh_ref_tkey(r_os: Mapping[str, Any]) -> str:
        rid_v = _clean_text(r_os.get("ref_id"))
        if rid_v and rid_v in sh_ref_tkey_by_id:
            return sh_ref_tkey_by_id[rid_v]
        dom_s = _clean_text(r_os.get("dom_id"))
        if "#" in dom_s:
            return dom_s.split("#", 1)[0]
        if ":" in dom_s:
            return dom_s.split(":", 1)[0]
        tid_s = _clean_text(r_os.get("table_id"))
        if tid_s:
            return tid_s
        pg_s = r_os.get("page")
        return f"page_{pg_s}_t0" if isinstance(pg_s, int) and pg_s > 0 else ""

    sh_cells_by_tkey_row: dict[tuple[str, int], list[Mapping[str, Any]]] = defaultdict(list)
    sh_tkeys_by_page: dict[int, list[str]] = defaultdict(list)
    sh_max_row_by_tkey: dict[str, int] = {}
    sh_pages_with_table_refs: set[int] = set()
    sh_doc_has_table_refs = False
    sh_pdf_lines_by_page: dict[int, list[Mapping[str, Any]]] = defaultdict(list)
    for r_os in refs.values():
        if not isinstance(r_os, Mapping):
            continue
        pg_os = r_os.get("page")
        rk_os = _clean_text(r_os.get("kind"))
        has_rc_os = isinstance(r_os.get("row"), int) and isinstance(r_os.get("col"), int)
        if rk_os in {"pdf_cell", "pdf_line", "html_cell"} or has_rc_os:
            sh_doc_has_table_refs = True
            if isinstance(pg_os, int) and pg_os > 0:
                sh_pages_with_table_refs.add(pg_os)
        if rk_os == "pdf_line" and isinstance(pg_os, int) and pg_os > 0 and _clean_text(r_os.get("text")):
            bb_pl = r_os.get("bbox")
            if (
                isinstance(bb_pl, (list, tuple))
                and len(bb_pl) == 4
                and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in bb_pl)
                and float(bb_pl[3]) > float(bb_pl[1])
                and float(bb_pl[2]) >= float(bb_pl[0])
            ):
                sh_pdf_lines_by_page[pg_os].append(r_os)
        if isinstance(r_os.get("row"), int) and r_os["row"] >= 0:
            tk_os = _sh_ref_tkey(r_os)
            if tk_os:
                rw_os = int(r_os["row"])
                sh_cells_by_tkey_row[(tk_os, rw_os)].append(r_os)
                if rw_os > sh_max_row_by_tkey.get(tk_os, -1):
                    sh_max_row_by_tkey[tk_os] = rw_os
                if isinstance(pg_os, int) and pg_os > 0 and tk_os not in sh_tkeys_by_page[pg_os]:
                    sh_tkeys_by_page[pg_os].append(tk_os)

    has_current_sh_facts = bool(
        report_end
        and any(
            not _clean_text(f_s.get("_period_end")) or _clean_text(f_s.get("_period_end")) >= report_end
            for f_s, _e_s, _m_s, _v_s, _st_s, _gk_s in sh_prepared
        )
    )
    _sh_nature_hdr_kws = (
        "股东性质", "股東性質", "股东类别", "股東類別", "股东类型", "股東類型",
        "股份性质", "股份性質", "股份类别", "股份類別", "股份类型", "股份類型",
    )
    _sh_non_status_exact_kws = (
        *_sh_nature_hdr_kws,
        "质押数量", "質押數量", "冻结数量", "凍結數量", "标记数量", "標記數量",
        "质押股数", "質押股數", "冻结股数", "凍結股數", "标记股数", "標記股數",
        "质押股份数", "質押股份數", "冻结股份数", "凍結股份數", "质押股份总数", "質押股份總數",
        "冻结股份总数", "凍結股份總數", "质押总数", "質押總數", "冻结总数", "凍結總數",
        "质押比例", "質押比例", "冻结比例", "凍結比例",
        "质押率", "質押率", "冻结率", "凍結率",
        "持股数量", "持股數量", "持股股数", "持股股數", "持股比例", "持股占比",
        "sharespledged", "pledgedshares", "frozenshares", "encumberedshares",
        "sharesfrozen", "sharesencumbered",
    )
    _sh_non_status_leaf_kws = (
        "数量", "數量", "总数", "總數", "股份数", "股份數", "股数", "股數",
        "金额", "金額", "比例", "占比", "比重",
        "质押率", "質押率", "冻结率", "凍結率",
        "质权人", "質權人", "质权", "質權", "出质人", "出質人",
        "冻结机关", "凍結機關",
        "到期日", "到期", "期限", "起始日", "解除日", "解冻日", "解凍日", "变更日期", "變更日期", "日期",
        "备注", "備註", "附注", "附註", "说明", "說明", "注释", "註釋",
        "变动", "變動", "增减", "增減",
        "性质", "性質", "类别", "類別", "类型", "類型", "限售",
        "控股", "实际控制", "實際控制", "关联", "關聯", "一致行动", "一致行動",
        "前十", "新进", "新進", "国有", "國有", "境外", "自然人",
        "百分比", "占总股本", "占總股本", "占公司总股本", "占公司總股本",
        "%", "％",
        "(万)", "（万）", "(萬)", "（萬）", "(千)", "（千）", "(亿)", "（亿）", "(億)", "（億）",
        "(股)", "（股）", "(万股)", "（万股）", "(萬股)", "（萬股）",
        "(亿股)", "（亿股）", "(億股)", "（億股）", "(千股)", "（千股）",
        "(shares)", "（shares）", "(share)", "（share）", "(%)", "（%）",
        "thousand", "million", "number", "no.of", "noof", "count", "qty", "quantity", "amount",
        "shares(", "（shares",
        "numberofshares", "no.ofshares", "numofshares", "amountofshares",
        "%of", "percentage", "percent", "ratio",
        "pledgee", "maturity", "expiry", "expiration", "date",
        "note", "notes", "remark", "remarks",
    )
    _sh_non_status_cjk_endings = ("数", "數", "股", "率", "额", "額", "比", "份", "日")
    _sh_cell_forbidden_field_labels = (
        "股东性质", "股東性質", "股东类别", "股東類別", "股东类型", "股東類型",
        "股份性质", "股份性質", "股份种类", "股份種類", "股份类别", "股份類別", "股份类型", "股份類型",
        "质权人", "質權人", "冻结机关", "凍結機關", "到期日", "持股比例", "持股占比", "期末持股",
    )
    _sh_unknown_status_tokens = ("未知", "不详", "不詳", "不明", "unknown")
    _sh_combined_qty_status_leaves = frozenset({"股份数量", "股份數量"})
    _sh_placeholder_cell_tokens = frozenset({"-", "—", "–", "―", "--", "/", "N/A", "n/a"})
    _sh_bare_non_status_cjk_leaves = frozenset({
        "股份", "质押股份", "質押股份", "冻结股份", "凍結股份", "标记股份", "標記股份",
    })
    _sh_cjk_pledge_cues = ("质押", "質押", "出质", "出質", "冻结", "凍結", "标记", "標記")
    _sh_cjk_pledge_or_lock_cues = (*_sh_cjk_pledge_cues, "锁定", "鎖定")
    _sh_cjk_status_cues = (
        "状态", "狀態", "情况", "情況", "情形", "状况", "狀況", "是否", "有无", "有無",
    )
    _sh_child_leaf_forbidden_cues = (
        "是否", "有无", "有無", "控股", "实际控制", "實際控制", "关联", "關聯",
        "一致行动", "一致行動", "前十", "新进", "新進", "限售", "国有", "國有",
        "境外", "自然人",
    )
    _sh_footnote_prefix_labels = frozenset({
        "注", "附注", "附註", "备注", "備註", "说明", "說明", "注释", "註釋",
        "note", "notes", "remark", "remarks",
    })
    _sh_en_pledge_cues = ("pledge", "freez", "frozen", "encumb")
    _sh_en_status_words = frozenset({
        "status", "statuses", "condition", "conditions", "state", "states", "whether",
    })
    _sh_en_bare_non_status_leaves = frozenset({
        "shares", "share", "amount", "number", "no", "count", "qty", "quantity",
        "sharespledged", "pledgedshares", "frozenshares", "encumberedshares",
        "sharesfrozen", "sharesencumbered",
    })
    _sh_strict_status_words = ("状态", "狀態", "status")
    _sh_positive_pledge_kws = (
        "质押", "質押", "出质", "出質", "冻结", "凍結", "标记", "標記",
        "pledge", "freez", "frozen", "encumb",
    )

    def _valid_sh_bbox(bb: Any) -> Optional[tuple[float, float, float, float]]:
        if (
            isinstance(bb, (list, tuple))
            and len(bb) == 4
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in bb)
        ):
            x0, y0, x1, y1 = float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])
            if y1 > y0 and x1 >= x0:
                return (x0, y0, x1, y1)
        return None

    def _sh_bboxes_same_visual_row(bb_a: Any, bb_b: Any) -> bool:
        ba = _valid_sh_bbox(bb_a)
        bb = _valid_sh_bbox(bb_b)
        if ba is None or bb is None:
            return False
        min_h = min(ba[3] - ba[1], bb[3] - bb[1])
        if min_h <= 0.0:
            return False
        return (min(ba[3], bb[3]) - max(ba[1], bb[1])) >= 0.5 * min_h

    def _sh_x_spans_match(
        span_a: Optional[tuple[float, float]],
        span_b: Optional[tuple[float, float]],
    ) -> bool:
        if span_a is None or span_b is None:
            return False
        if span_b[0] - 1.0 <= span_a[0] and span_a[1] <= span_b[1] + 1.0:
            return True
        min_w = min(max(1.0, span_a[1] - span_a[0]), max(1.0, span_b[1] - span_b[0]))
        return (min(span_a[1], span_b[1]) - max(span_a[0], span_b[0])) >= 0.5 * min_w

    _sh_hdr_hint_kws = (
        "股东", "股東", "名称", "名稱", "持股", "数量", "數量", "股数", "股數",
        "比例", "占比", "质押", "質押", "出质", "出質", "冻结", "凍結", "标记", "標記",
        "状态", "狀態", "情况", "情況", "情形", "状况", "狀況",
        "性质", "性質", "类别", "類別", "类型", "類型", "限售",
        "增减", "增減", "变动", "變動", "种类", "種類",
        "shareholder", "stockholder", "holding", "shares", "percent",
        "pledge", "freez", "frozen", "encumb", "status", "nature", "capacity", "class",
    )

    def _sh_match_band_col_text(
        band_cells: Sequence[Mapping[str, Any]],
        col_idx: Optional[int],
        x_span: Optional[tuple[float, float]],
    ) -> str:
        best_x_txt = ""
        best_x_width: Optional[float] = None
        for bc in band_cells:
            bt = _clean_text(bc.get("text"))
            if not bt:
                continue
            bc_bb = _valid_sh_bbox(bc.get("bbox"))
            bc_span = (bc_bb[0], bc_bb[2]) if bc_bb is not None else None
            x_matches = bc_span is not None and _sh_x_spans_match(x_span, bc_span)
            if col_idx is not None and bc.get("col") == col_idx:
                if x_span is None or bc_span is None or x_matches:
                    return bt
            if x_matches and bc_span is not None:
                w = bc_span[1] - bc_span[0]
                if best_x_width is None or w < best_x_width:
                    best_x_width = w
                    best_x_txt = bt
        return best_x_txt

    def _sh_band_is_numeric_data_row(band_cells: Sequence[Mapping[str, Any]]) -> bool:
        return any(
            _parse_number(_clean_text(bc.get("text"))) is not None
            and isinstance(bc.get("col"), int)
            and bc["col"] > 0
            for bc in band_cells
        )

    def _is_single_cjk_char_fragment(txt: str) -> bool:
        compact_t = "".join(txt.split()).replace("·", "").replace("・", "")
        return len(compact_t) == 1 and ("\u3400" <= compact_t <= "\u9fff")

    def _sh_band_is_single_cjk_fragment_row(band_cells: Sequence[Mapping[str, Any]]) -> bool:
        non_empty = [bc for bc in band_cells if _clean_text(bc.get("text"))]
        return len(non_empty) == 1 and _is_single_cjk_char_fragment(_clean_text(non_empty[0].get("text")))

    def _sh_band_is_header_row(band_cells: Sequence[Mapping[str, Any]]) -> bool:
        if not band_cells or _sh_band_is_numeric_data_row(band_cells):
            return False
        non_empty = [bc for bc in band_cells if _clean_text(bc.get("text"))]
        if not non_empty:
            return False
        has_col_gt0 = any(isinstance(bc.get("col"), int) and bc["col"] > 0 for bc in non_empty)
        if len(non_empty) >= 2 and has_col_gt0:
            return True
        for bc in non_empty:
            bt = _clean_text(bc.get("text"))
            if _is_single_cjk_char_fragment(bt):
                continue
            if (
                any(hk in bt.casefold() for hk in _sh_hdr_hint_kws)
                or _is_valid_pledge_status_header(bt, bt)
                or _is_non_pledge_status_header(bt, bt)
            ):
                return True
        return False

    def _sh_extract_raw_leaf(col_blob: str, leaf_txt: str) -> str:
        norm_col = col_blob.replace("・", "·")
        norm_leaf = leaf_txt.replace("・", "·")
        if "·" in norm_leaf:
            return norm_leaf.rsplit("·", 1)[-1]
        if "·" in norm_col and (not norm_leaf or norm_leaf == norm_col):
            return norm_col.rsplit("·", 1)[-1]
        return norm_leaf

    def _is_non_pledge_status_header(col_blob: str, leaf_txt: str) -> bool:
        compact_col = "".join(col_blob.replace("・", "·").split()).replace("·", "")
        col_low = compact_col.casefold()
        raw_leaf = _sh_extract_raw_leaf(col_blob, leaf_txt)
        compact_leaf = "".join(raw_leaf.split()).replace("·", "")
        check_leaf = compact_leaf or compact_col
        leaf_low = check_leaf.casefold()
        if len(check_leaf) >= 2 and any(check_leaf.endswith(sfx) for sfx in _sh_non_status_cjk_endings):
            return True
        if check_leaf in _sh_bare_non_status_cjk_leaves or leaf_low in _sh_en_bare_non_status_leaves:
            return True
        if ("是否" in check_leaf or "有无" in check_leaf or "有無" in check_leaf) and not any(
            pk in check_leaf for pk in _sh_cjk_pledge_or_lock_cues
        ):
            return True
        has_strict_status_word = any(sw in leaf_low for sw in _sh_strict_status_words)
        has_qty_or_nature_leaf = any(k in leaf_low for k in _sh_non_status_leaf_kws)
        if has_qty_or_nature_leaf:
            return True
        if col_low and not has_strict_status_word:
            if any(k.casefold() in col_low for k in _sh_non_status_exact_kws):
                return True
            if any(k in col_low for k in _sh_non_status_leaf_kws):
                return True
        return False

    def _is_valid_pledge_status_header(
        col_blob: str,
        leaf_txt: str,
        *,
        cell_text: str = "",
        leaf_band_has_dedicated_status_col: bool = False,
    ) -> bool:
        compact_col = "".join(col_blob.replace("・", "·").split()).replace("·", "")
        if not compact_col:
            return False
        raw_leaf = _sh_extract_raw_leaf(col_blob, leaf_txt)
        compact_leaf = "".join(raw_leaf.split()).replace("·", "")
        check_leaf = compact_leaf or compact_col
        is_distinct_child_leaf = bool(compact_leaf and compact_leaf != compact_col)
        if (
            is_distinct_child_leaf
            and check_leaf in _sh_combined_qty_status_leaves
            and not leaf_band_has_dedicated_status_col
        ):
            parent_part = (
                compact_col[: len(compact_col) - len(check_leaf)]
                if compact_col.endswith(check_leaf)
                else compact_col
            )
            parent_low = parent_part.casefold()
            has_pledge_parent = any(pk in parent_part for pk in _sh_cjk_pledge_cues)
            has_bad_parent = any(
                bp.casefold() in parent_low
                for bp in (
                    *_sh_nature_hdr_kws,
                    "限售", "比例", "占比", "比重", "质押率", "質押率", "冻结率", "凍結率",
                    "质权", "質權", "出质人", "出質人", "到期", "日期", "%", "％",
                )
            )
            clean_ct = _clean_text(cell_text)
            if (
                has_pledge_parent
                and parent_part.endswith("的")
                and not has_bad_parent
                and clean_ct
                and clean_ct not in _sh_placeholder_cell_tokens
                and _parse_number(clean_ct.rstrip("%％")) is None
                and any(
                    st_tok in clean_ct.casefold()
                    for st_tok in (
                        *_sh_cjk_pledge_cues,
                        *_sh_en_pledge_cues,
                        "无", "無", "未知", "不详", "不詳", "不明", "正常", "none", "nil", "unknown",
                    )
                )
            ):
                return True
            return False
        if _is_non_pledge_status_header(col_blob, leaf_txt):
            return False
        if any(check_leaf.endswith(sfx) for sfx in _sh_non_status_cjk_endings):
            return False
        col_low = compact_col.casefold()
        leaf_low = check_leaf.casefold()
        has_cjk = any("\u3400" <= ch <= "\u9fff" for ch in compact_col)
        if not has_cjk:
            if not any(pk in col_low for pk in _sh_en_pledge_cues):
                return False
            col_words = "".join((ch if ch.isalpha() else " ") for ch in col_blob.casefold()).split()
            if not any(w in _sh_en_status_words for w in col_words):
                return False
            if is_distinct_child_leaf or leaf_low != col_low:
                if leaf_low in _sh_en_bare_non_status_leaves:
                    return False
                leaf_words = "".join((ch if ch.isalpha() else " ") for ch in raw_leaf.casefold()).split()
                if not leaf_words or all(w in _sh_en_bare_non_status_leaves for w in leaf_words):
                    return False
                if any(
                    w in {"whether", "controlling", "affiliate", "affiliated", "related", "restricted", "top"}
                    for w in leaf_words
                ):
                    return False
                if not any(
                    w in {"status", "statuses", "pledge", "pledged", "freeze", "frozen", "encumbered", "encumbrance", "lock", "locked"}
                    for w in leaf_words
                ):
                    return False
            return True
        if is_distinct_child_leaf:
            if any(fc in check_leaf for fc in _sh_child_leaf_forbidden_cues):
                return False
            leaf_is_dedicated_status = check_leaf in {"股份状态", "股份狀態", "状态", "狀態"}
            leaf_has_self_pledge_status = any(pk in check_leaf for pk in _sh_cjk_pledge_or_lock_cues) and (
                any(sk in check_leaf for sk in ("状态", "狀態", "情况", "情況", "情形", "状况", "狀況"))
                or (
                    any(sk in compact_col for sk in ("状态", "狀態", "情况", "情況", "情形", "状况", "狀況"))
                    and check_leaf
                    in {
                        "质押", "質押", "冻结", "凍結", "或冻结", "或凍結",
                        "质押或冻结", "質押或凍結", "标记或冻结", "標記或凍結",
                        "锁定", "鎖定",
                    }
                )
            )
            if not (leaf_is_dedicated_status or leaf_has_self_pledge_status):
                return False
        if ("股份状态" in check_leaf or "股份狀態" in check_leaf) and "限售" not in compact_col:
            return True
        if check_leaf in _sh_bare_non_status_cjk_leaves:
            return False
        has_cjk_pledge = any(pk in compact_col for pk in _sh_cjk_pledge_cues)
        has_cjk_status = any(sk in compact_col for sk in _sh_cjk_status_cues)
        return bool(has_cjk_pledge and has_cjk_status)

    sh_pdf_line_bands_cache: dict[int, list[tuple[tuple[float, float, float, float], list[Mapping[str, Any]]]]] = {}

    def _get_page_pdf_line_bands(
        pg_num: int,
    ) -> list[tuple[tuple[float, float, float, float], list[Mapping[str, Any]]]]:
        if pg_num in sh_pdf_line_bands_cache:
            return sh_pdf_line_bands_cache[pg_num]
        raw_lines = sh_pdf_lines_by_page.get(pg_num) or []
        deduped: list[tuple[tuple[float, float, float, float], Mapping[str, Any]]] = []
        seen_line_sigs: set[tuple[float, float, float, float, str]] = set()
        for r_pl in raw_lines:
            bb_v = _valid_sh_bbox(r_pl.get("bbox"))
            txt_v = _clean_text(r_pl.get("text"))
            if bb_v is None or not txt_v:
                continue
            sig_pl = (round(bb_v[0], 1), round(bb_v[1], 1), round(bb_v[2], 1), round(bb_v[3], 1), txt_v)
            if sig_pl not in seen_line_sigs:
                seen_line_sigs.add(sig_pl)
                deduped.append((bb_v, r_pl))
        deduped.sort(key=lambda item: (item[0][1], item[0][0]))
        bands: list[tuple[tuple[float, float, float, float], list[Mapping[str, Any]]]] = []
        for bb_v, r_pl in deduped:
            if bands and _sh_bboxes_same_visual_row(bands[-1][0], bb_v):
                prev_bb, prev_list = bands[-1]
                prev_list.append(r_pl)
                bands[-1] = (
                    (
                        min(prev_bb[0], bb_v[0]),
                        min(prev_bb[1], bb_v[1]),
                        max(prev_bb[2], bb_v[2]),
                        max(prev_bb[3], bb_v[3]),
                    ),
                    prev_list,
                )
            else:
                bands.append((bb_v, [r_pl]))
        sh_pdf_line_bands_cache[pg_num] = bands
        return bands

    def _sh_pdf_line_band_is_numeric_data_row(band_items: Sequence[Mapping[str, Any]]) -> bool:
        if len(band_items) < 2:
            return False
        ordered = sorted(
            band_items,
            key=lambda it: (_valid_sh_bbox(it.get("bbox")) or (0.0, 0.0, 0.0, 0.0))[0],
        )
        return any(
            _parse_number(_clean_text(it.get("text")).rstrip("%％")) is not None
            for it in ordered[1:]
        )

    def _sh_pdf_line_band_is_header_row(band_items: Sequence[Mapping[str, Any]]) -> bool:
        if not band_items or _sh_pdf_line_band_is_numeric_data_row(band_items):
            return False
        for it in band_items:
            bt = _clean_text(it.get("text"))
            if "：" in bt or ":" in bt or bt.endswith(("。", "，", ";", "；")):
                return False
        if len(band_items) == 1:
            bt0 = _clean_text(band_items[0].get("text"))
            bb0 = _valid_sh_bbox(band_items[0].get("bbox"))
            if not bt0 or _is_single_cjk_char_fragment(bt0) or bb0 is None or (bb0[2] - bb0[0]) > 160.0 or len(bt0) > 16:
                return False
            return bool(
                any(hk in bt0.casefold() for hk in _sh_hdr_hint_kws)
                or _is_valid_pledge_status_header(bt0, bt0)
                or _is_non_pledge_status_header(bt0, bt0)
            )
        return any(
            not _is_single_cjk_char_fragment(_clean_text(it.get("text")))
            and (
                any(hk in _clean_text(it.get("text")).casefold() for hk in _sh_hdr_hint_kws)
                or _is_valid_pledge_status_header(_clean_text(it.get("text")), _clean_text(it.get("text")))
                or _is_non_pledge_status_header(_clean_text(it.get("text")), _clean_text(it.get("text")))
            )
            for it in band_items
        )

    def _sh_band_has_other_status_col(
        band_cells: Sequence[Mapping[str, Any]],
        matched_txt: str,
    ) -> bool:
        for bc in band_cells:
            bt = _clean_text(bc.get("text"))
            if bt and bt != matched_txt and _is_valid_pledge_status_header(bt, bt):
                return True
        return False

    def _is_synthetic_page_tkey(tk: str) -> bool:
        return not tk or tk.startswith("page_")

    def _sh_cells_same_visual_row(
        cand: Mapping[str, Any],
        *,
        ref_tkey: str,
        ref_page: Optional[int],
        ref_row: Optional[int],
        ref_bb: Any,
        ref_kind: str,
    ) -> bool:
        c_tkey = _clean_text(cand.get("_table_key"))
        c_page = cand.get("_ref_page")
        if ref_page is not None and c_page is not None and ref_page != c_page:
            return False
        c_kinds = cand.get("_ref_kinds") or set()
        same_pdf_visual_band = (
            ref_kind == "pdf_cell"
            and "pdf_cell" in c_kinds
            and ref_page is not None
            and c_page == ref_page
            and _sh_bboxes_same_visual_row(ref_bb, cand.get("_ref_bbox"))
        )
        if ref_tkey and c_tkey and ref_tkey != c_tkey:
            if not (_is_synthetic_page_tkey(ref_tkey) and _is_synthetic_page_tkey(c_tkey) and same_pdf_visual_band):
                return False
        c_row = cand.get("_ref_row")
        if ref_row is not None and c_row is not None:
            if ref_row == c_row and (not ref_tkey or not c_tkey or ref_tkey == c_tkey):
                return True
            if same_pdf_visual_band:
                return True
            return False
        if ref_row is None and c_row is None:
            if ref_tkey and c_tkey and ref_tkey != c_tkey:
                return same_pdf_visual_band
            if _valid_sh_bbox(ref_bb) is not None and _valid_sh_bbox(cand.get("_ref_bbox")) is not None:
                return _sh_bboxes_same_visual_row(ref_bb, cand.get("_ref_bbox"))
            return True
        return False

    shareholder_subrows_by_key: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for f, ent, met, val, s_type, g_key in sh_prepared:
        f_sh_pe = _clean_text(f.get("_period_end")) or report_end
        if report_end and has_current_sh_facts and f_sh_pe and f_sh_pe < report_end:
            continue
        eff_gk = g_key
        if not eff_gk:
            pg_gks = ent_page_group_keys.get((ent, f["_page"]), set())
            if len(pg_gks) == 1:
                eff_gk = next(iter(pg_gks))
            elif len(ent_all_group_keys.get(ent, set())) == 1:
                eff_gk = next(iter(ent_all_group_keys[ent]))
        ref_obj = refs.get(f["_ref_id"])
        if isinstance(ref_obj, Mapping):
            ref_doc_uid = _clean_text(ref_obj.get("document_uid"))
            req_doc_uid = _clean_text(request.doc_id)
            if ref_doc_uid and req_doc_uid and ref_doc_uid != req_doc_uid:
                continue
        ref_kind = _clean_text(ref_obj.get("kind")) if isinstance(ref_obj, Mapping) else ""
        ref_row_idx = ref_obj.get("row") if isinstance(ref_obj, Mapping) and isinstance(ref_obj.get("row"), int) else None
        ref_col_idx = ref_obj.get("col") if isinstance(ref_obj, Mapping) and isinstance(ref_obj.get("col"), int) else None
        ref_page_idx = (
            f["_page"]
            if isinstance(f.get("_page"), int)
            else (ref_obj.get("page") if isinstance(ref_obj, Mapping) and isinstance(ref_obj.get("page"), int) else None)
        )
        ref_tkey_sh = _sh_ref_tkey(ref_obj) if isinstance(ref_obj, Mapping) else _clean_text(f.get("_table_id"))
        ref_bb = ref_obj.get("bbox") if isinstance(ref_obj, Mapping) else None
        if met == "pledge_freeze_status":
            clean_val_pf = _clean_text(val)
            if not clean_val_pf or _parse_number(clean_val_pf) is not None:
                continue
            raw_ref_txt = _clean_text(ref_obj.get("text")) if isinstance(ref_obj, Mapping) else ""
            if raw_ref_txt:
                if _parse_number(raw_ref_txt.rstrip("%％")) is not None:
                    continue
                raw_ref_compact = "".join(raw_ref_txt.split()).casefold()
                if any(lbl.casefold() in raw_ref_compact for lbl in _sh_cell_forbidden_field_labels):
                    continue
            val_pf_low = clean_val_pf.casefold()
            if val_pf_low in _sh_unknown_status_tokens:
                raw_ref_low = raw_ref_txt.casefold()
                if not raw_ref_low or not any(ut in raw_ref_low for ut in _sh_unknown_status_tokens):
                    continue
                if ":" in raw_ref_txt or "：" in raw_ref_txt:
                    clauses = [raw_ref_txt]
                    for sep_ch in ("\n", ";", "；", ",", "，"):
                        if sep_ch in raw_ref_txt:
                            next_clauses: list[str] = []
                            for cl_piece in clauses:
                                next_clauses.extend(cl_piece.split(sep_ch))
                            clauses = next_clauses
                    has_structured_kv_clause = False
                    pledge_status_unknown_clauses = 0
                    pledge_status_contradicted = False
                    for cl_raw in clauses:
                        cl_txt = _clean_text(cl_raw)
                        if not cl_txt:
                            continue
                        idx_ascii_c = cl_txt.find(":")
                        idx_full_c = cl_txt.find("：")
                        if idx_ascii_c < 0 and idx_full_c < 0:
                            continue
                        if idx_ascii_c < 0:
                            c_pos = idx_full_c
                        elif idx_full_c < 0:
                            c_pos = idx_ascii_c
                        else:
                            c_pos = idx_ascii_c if idx_ascii_c < idx_full_c else idx_full_c
                        lhs_raw = _clean_text(cl_txt[:c_pos])
                        rhs_raw = _clean_text(cl_txt[c_pos + 1 :])
                        lhs_compact = "".join(lhs_raw.split())
                        lhs_prefix_base = lhs_compact.casefold().rstrip("0123456789()（）[]")
                        if lhs_prefix_base in _sh_footnote_prefix_labels and ":" not in rhs_raw and "：" not in rhs_raw:
                            continue
                        has_structured_kv_clause = True
                        lhs_low = lhs_compact.casefold()
                        rhs_low = rhs_raw.casefold()
                        is_pledge_status_lhs = not _is_non_pledge_status_header(lhs_raw, lhs_raw) and (
                            _is_valid_pledge_status_header(lhs_raw, lhs_raw)
                            or lhs_compact in {"状态", "狀態", "股份状态", "股份狀態"}
                            or lhs_low in {"status", "sharestatus", "pledgestatus", "freezestatus"}
                            or any(pk in lhs_compact for pk in _sh_cjk_pledge_or_lock_cues)
                            or any(pk in lhs_low for pk in _sh_en_pledge_cues)
                        )
                        if is_pledge_status_lhs:
                            if any(ut in rhs_low for ut in _sh_unknown_status_tokens):
                                pledge_status_unknown_clauses += 1
                            else:
                                pledge_status_contradicted = True
                    if pledge_status_contradicted or (
                        has_structured_kv_clause and pledge_status_unknown_clauses == 0
                    ):
                        continue
            auth_hdr_rows_rev: list[str] = []
            auth_leaf_hdr_txt = ""
            leaf_band_has_status_col = False
            cur_tbl_has_hdrs = False
            prev_page_has_hdrs = False
            v_ref_bb = _valid_sh_bbox(ref_bb)
            ref_x_span = (v_ref_bb[0], v_ref_bb[2]) if v_ref_bb is not None else None
            if ref_tkey_sh and ref_col_idx is not None and ref_row_idx is not None and ref_row_idx > 0:
                reached_sh_hdr = False
                for r_scan in range(ref_row_idx - 1, -1, -1):
                    band_cells = sh_cells_by_tkey_row.get((ref_tkey_sh, r_scan), ())
                    if not band_cells:
                        if reached_sh_hdr:
                            break
                        continue
                    if _sh_band_is_numeric_data_row(band_cells):
                        if reached_sh_hdr:
                            break
                        continue
                    if not _sh_band_is_header_row(band_cells):
                        if _sh_band_is_single_cjk_fragment_row(band_cells):
                            continue
                        if reached_sh_hdr:
                            break
                        continue
                    reached_sh_hdr = True
                    cur_tbl_has_hdrs = True
                    matched_row_txt = _sh_match_band_col_text(band_cells, ref_col_idx, ref_x_span)
                    if matched_row_txt:
                        if not auth_leaf_hdr_txt:
                            auth_leaf_hdr_txt = matched_row_txt
                            leaf_band_has_status_col = _sh_band_has_other_status_col(band_cells, matched_row_txt)
                        auth_hdr_rows_rev.append(matched_row_txt)
            auth_hdr_rows_rev.reverse()
            auth_col_hdr_blob = " ".join(auth_hdr_rows_rev)

            # Non-grid pdf_line table column header resolution via same-page visual bands above v_ref_bb[1]
            if (
                not auth_col_hdr_blob
                and ref_kind == "pdf_line"
                and v_ref_bb is not None
                and isinstance(ref_page_idx, int)
                and ref_page_idx > 0
            ):
                reached_pdf_hdr = False
                prev_y_top = v_ref_bb[1]
                pdf_hdr_rows_rev: list[str] = []
                pdf_leaf_txt = ""
                pdf_leaf_has_other_st = False
                for b_bb, b_items in reversed(_get_page_pdf_line_bands(ref_page_idx)):
                    if _sh_bboxes_same_visual_row(b_bb, v_ref_bb) or b_bb[1] >= v_ref_bb[1]:
                        continue
                    if prev_y_top - b_bb[3] > 32.0:
                        break
                    if _sh_pdf_line_band_is_numeric_data_row(b_items):
                        if reached_pdf_hdr:
                            break
                        prev_y_top = b_bb[1]
                        continue
                    if not _sh_pdf_line_band_is_header_row(b_items):
                        break
                    reached_pdf_hdr = True
                    cur_tbl_has_hdrs = True
                    prev_y_top = b_bb[1]
                    m_pdf_txt = _sh_match_band_col_text(b_items, None, ref_x_span)
                    if m_pdf_txt:
                        if not pdf_leaf_txt:
                            pdf_leaf_txt = m_pdf_txt
                            pdf_leaf_has_other_st = _sh_band_has_other_status_col(b_items, m_pdf_txt)
                        pdf_hdr_rows_rev.append(m_pdf_txt)
                if pdf_hdr_rows_rev:
                    pdf_hdr_rows_rev.reverse()
                    auth_col_hdr_blob = " ".join(pdf_hdr_rows_rev)
                    auth_leaf_hdr_txt = pdf_leaf_txt
                    leaf_band_has_status_col = pdf_leaf_has_other_st

            # Headerless continuation page fallback: scan top header rows of up to 5 preceding pages
            if (
                not auth_col_hdr_blob
                and not cur_tbl_has_hdrs
                and ref_col_idx is not None
                and isinstance(ref_page_idx, int)
                and ref_page_idx > 1
            ):
                for prev_pg in range(ref_page_idx - 1, max(0, ref_page_idx - 6), -1):
                    prev_tkeys = sh_tkeys_by_page.get(prev_pg) or []
                    if not prev_tkeys:
                        continue
                    found_on_prev_pg = False
                    for prev_tk in reversed(prev_tkeys):
                        prev_max_r = sh_max_row_by_tkey.get(prev_tk, -1)
                        prev_hdr_rows: list[str] = []
                        prev_last_band: Sequence[Mapping[str, Any]] = ()
                        reached_prev_hdr = False
                        for r_scan in range(0, prev_max_r + 1):
                            band_cells = sh_cells_by_tkey_row.get((prev_tk, r_scan), ())
                            if not band_cells:
                                if reached_prev_hdr:
                                    break
                                continue
                            if _sh_band_is_numeric_data_row(band_cells):
                                break
                            if not _sh_band_is_header_row(band_cells):
                                if _sh_band_is_single_cjk_fragment_row(band_cells):
                                    continue
                                if reached_prev_hdr:
                                    break
                                continue
                            reached_prev_hdr = True
                            prev_page_has_hdrs = True
                            m_txt = _sh_match_band_col_text(band_cells, ref_col_idx, ref_x_span)
                            if m_txt:
                                prev_hdr_rows.append(m_txt)
                                prev_last_band = band_cells
                        if prev_hdr_rows:
                            auth_col_hdr_blob = " ".join(prev_hdr_rows)
                            auth_leaf_hdr_txt = prev_hdr_rows[-1]
                            leaf_band_has_status_col = _sh_band_has_other_status_col(prev_last_band, auth_leaf_hdr_txt)
                            found_on_prev_pg = True
                            break
                        if reached_prev_hdr:
                            found_on_prev_pg = True
                            break
                    if found_on_prev_pg:
                        break

            if auth_col_hdr_blob and not _is_valid_pledge_status_header(
                auth_col_hdr_blob,
                auth_leaf_hdr_txt,
                cell_text=raw_ref_txt,
                leaf_band_has_dedicated_status_col=leaf_band_has_status_col,
            ):
                rt_self_chk = raw_ref_txt
                is_full_row_pledge_note = (
                    ref_col_idx == 0
                    and not _is_non_pledge_status_header(auth_col_hdr_blob, auth_leaf_hdr_txt)
                    and any(pk in rt_self_chk.casefold() for pk in _sh_positive_pledge_kws)
                )
                if not is_full_row_pledge_note:
                    continue

            hdr_rid_pf = _clean_text(f.get("header_ref_id"))
            h_ref_pf = refs.get(hdr_rid_pf) if hdr_rid_pf and isinstance(refs.get(hdr_rid_pf), Mapping) else None
            valid_h_ref_txt = ""
            if isinstance(h_ref_pf, Mapping):
                h_tk_pf = _sh_ref_tkey(h_ref_pf)
                h_rw_pf = h_ref_pf.get("row")
                h_cl_pf = h_ref_pf.get("col")
                h_pg_pf = h_ref_pf.get("page")
                h_bb_pf = _valid_sh_bbox(h_ref_pf.get("bbox"))
                h_x_span = (h_bb_pf[0], h_bb_pf[2]) if h_bb_pf is not None else None
                grid_col_matches_href = (
                    ref_col_idx is not None
                    and isinstance(h_cl_pf, int)
                    and h_cl_pf == ref_col_idx
                )
                geom_col_matches_href = (
                    v_ref_bb is not None
                    and h_bb_pf is not None
                    and _sh_x_spans_match(ref_x_span, h_x_span)
                )
                col_matches_href = grid_col_matches_href or geom_col_matches_href
                if ref_row_idx is not None:
                    same_tbl_col = (
                        (
                            (bool(ref_tkey_sh) and h_tk_pf == ref_tkey_sh)
                            or (
                                not ref_tkey_sh
                                and not h_tk_pf
                                and (ref_page_idx is None or h_pg_pf == ref_page_idx)
                            )
                        )
                        and isinstance(h_rw_pf, int)
                        and 0 <= h_rw_pf < ref_row_idx
                        and col_matches_href
                    )
                else:
                    same_tbl_col = (
                        ref_kind == "pdf_line"
                        and isinstance(ref_page_idx, int)
                        and h_pg_pf == ref_page_idx
                        and v_ref_bb is not None
                        and h_bb_pf is not None
                        and h_bb_pf[1] < v_ref_bb[1]
                        and not _sh_bboxes_same_visual_row(h_bb_pf, v_ref_bb)
                        and geom_col_matches_href
                    )
                prev_page_cont_href = (
                    not cur_tbl_has_hdrs
                    and not (prev_page_has_hdrs and not auth_col_hdr_blob)
                    and ref_col_idx is not None
                    and isinstance(ref_page_idx, int)
                    and isinstance(h_pg_pf, int)
                    and max(1, ref_page_idx - 5) <= h_pg_pf < ref_page_idx
                    and col_matches_href
                )
                if same_tbl_col or prev_page_cont_href:
                    valid_h_ref_txt = _clean_text(h_ref_pf.get("text"))
                elif ref_tkey_sh and not auth_col_hdr_blob:
                    continue
            if (
                valid_h_ref_txt
                and not auth_col_hdr_blob
                and not _is_valid_pledge_status_header(valid_h_ref_txt, valid_h_ref_txt, cell_text=raw_ref_txt)
            ):
                continue

            raw_col_hdr_pf = _clean_text(f.get("column_header"))
            is_table_grid_cell = ref_kind in {"pdf_cell", "html_cell"} or (
                ref_col_idx is not None and ref_row_idx is not None
            )
            if is_table_grid_cell:
                eff_col_hdr = auth_col_hdr_blob or valid_h_ref_txt
                eff_leaf_hdr = auth_leaf_hdr_txt or valid_h_ref_txt
                if eff_col_hdr:
                    rt_self_chk = raw_ref_txt
                    is_full_row_pledge_note = (
                        ref_col_idx == 0
                        and not _is_non_pledge_status_header(eff_col_hdr, eff_leaf_hdr)
                        and any(pk in rt_self_chk.casefold() for pk in _sh_positive_pledge_kws)
                    )
                    if not is_full_row_pledge_note and not _is_valid_pledge_status_header(
                        eff_col_hdr,
                        eff_leaf_hdr,
                        cell_text=raw_ref_txt,
                        leaf_band_has_dedicated_status_col=leaf_band_has_status_col,
                    ):
                        continue
                else:
                    rt_self_chk = raw_ref_txt
                    is_full_row_pledge_note = (
                        ref_col_idx == 0
                        and any(pk in rt_self_chk.casefold() for pk in _sh_positive_pledge_kws)
                    )
                    if not is_full_row_pledge_note:
                        # Without verified table/column header evidence in refs, unverified model
                        # column_header can NEVER authorize ambiguous values such as "未知".
                        if cur_tbl_has_hdrs or prev_page_has_hdrs:
                            continue
                        if raw_col_hdr_pf and not _is_valid_pledge_status_header(
                            raw_col_hdr_pf,
                            raw_col_hdr_pf,
                            cell_text=raw_ref_txt,
                        ):
                            continue
                        if not (
                            any(pk in val_pf_low for pk in _sh_positive_pledge_kws)
                            and (not raw_ref_txt or any(pk in raw_ref_txt.casefold() for pk in _sh_positive_pledge_kws))
                        ):
                            continue
            else:
                eff_non_grid_hdr = auth_col_hdr_blob or valid_h_ref_txt
                eff_non_grid_leaf = auth_leaf_hdr_txt or valid_h_ref_txt
                if eff_non_grid_hdr:
                    if not _is_valid_pledge_status_header(
                        eff_non_grid_hdr,
                        eff_non_grid_leaf,
                        cell_text=raw_ref_txt,
                        leaf_band_has_dedicated_status_col=leaf_band_has_status_col,
                    ):
                        continue
                elif raw_col_hdr_pf:
                    if not _is_valid_pledge_status_header(
                        raw_col_hdr_pf,
                        raw_col_hdr_pf,
                        cell_text=raw_ref_txt,
                    ):
                        continue
                    if not (
                        any(pk in val_pf_low for pk in _sh_positive_pledge_kws)
                        and bool(raw_ref_txt)
                        and any(pk in raw_ref_txt.casefold() for pk in _sh_positive_pledge_kws)
                    ):
                        continue
                else:
                    has_grounded_positive_pledge = (
                        any(pk in val_pf_low for pk in _sh_positive_pledge_kws)
                        and bool(raw_ref_txt)
                        and any(pk in raw_ref_txt.casefold() for pk in _sh_positive_pledge_kws)
                    )
                    page_has_tbl_refs = (
                        ref_page_idx in sh_pages_with_table_refs
                        if isinstance(ref_page_idx, int)
                        else sh_doc_has_table_refs
                    )
                    is_stage2_synthetic_pdftext = (
                        ref_kind == "pdf_text"
                        and isinstance(ref_obj, Mapping)
                        and ref_obj.get("bbox") is None
                        and not page_has_tbl_refs
                        and raw_ref_txt == clean_val_pf
                        and ":" not in raw_ref_txt
                        and "：" not in raw_ref_txt
                    )
                    if not (has_grounded_positive_pledge or is_stage2_synthetic_pdftext):
                        continue
        sub_list = shareholder_subrows_by_key[(ent, eff_gk)]
        r_id = _clean_text(f.get("row_id"))

        formatted_val: Any = val
        if met in {"shareholding_percentage", "share_percentage", "vote_percentage"}:
            formatted_val = _format_percent_value(val, f["_unit"])
            if not formatted_val:
                continue
        elif met in _SUPPLY_SHAREHOLDER_SHARE_FIELDS:
            formatted_val = _format_supply_share_count(val, f["_unit"], f["_raw_value"])
        elif met == "shareholder_nature":
            formatted_val = _strip_shareholder_nature_footnote(val)

        target_row: Optional[dict[str, Any]] = None
        is_wrapped_nature_cont = False
        ordered_cands = list(sub_list)
        if ref_page_idx is not None and ref_row_idx is not None and len(ordered_cands) > 1:
            ordered_cands.sort(
                key=lambda c: (
                    (0, 0)
                    if _sh_cells_same_visual_row(
                        c,
                        ref_tkey=ref_tkey_sh,
                        ref_page=ref_page_idx,
                        ref_row=ref_row_idx,
                        ref_bb=ref_bb,
                        ref_kind=ref_kind,
                    )
                    else (
                        (1, abs(c["_ref_row"] - ref_row_idx))
                        if (
                            c.get("_ref_page") == ref_page_idx
                            and isinstance(c.get("_ref_row"), int)
                            and abs(c["_ref_row"] - ref_row_idx) <= 1
                        )
                        else (2, 999)
                    )
                )
            )
        for cand in ordered_cands:
            c_tkey_sh = _clean_text(cand.get("_table_key"))
            if ref_tkey_sh and c_tkey_sh and ref_tkey_sh != c_tkey_sh:
                if not _sh_cells_same_visual_row(
                    cand,
                    ref_tkey=ref_tkey_sh,
                    ref_page=ref_page_idx,
                    ref_row=ref_row_idx,
                    ref_bb=ref_bb,
                    ref_kind=ref_kind,
                ):
                    continue
            if ref_page_idx is not None and cand.get("_ref_page") is not None and ref_page_idx != cand.get("_ref_page"):
                continue
            if bool(r_id) != bool(cand.get("_row_id")) or (r_id and cand.get("_row_id") != r_id):
                continue
            if f_sh_pe and cand.get("_sh_pe") and cand["_sh_pe"] != f_sh_pe:
                continue
            if (
                ref_row_idx is not None
                and cand.get("_ref_row") is not None
                and not _sh_cells_same_visual_row(
                    cand,
                    ref_tkey=ref_tkey_sh,
                    ref_page=ref_page_idx,
                    ref_row=ref_row_idx,
                    ref_bb=ref_bb,
                    ref_kind=ref_kind,
                )
            ):
                if (
                    met == "shareholder_nature"
                    and "shareholder_nature" in cand
                    and cand["shareholder_nature"] != formatted_val
                    and ref_kind == "pdf_cell"
                    and ref_page_idx is not None
                    and ref_col_idx is not None
                    and _clean_text(cand["shareholder_nature"]) in _incomplete_cn_sh_nature_prefixes
                ):
                    prev_span = (cand.get("_field_spans") or {}).get("shareholder_nature")
                    if (
                        prev_span is not None
                        and prev_span[0] == ref_page_idx
                        and prev_span[1] == ref_col_idx
                        and 0 < (ref_row_idx - prev_span[2]) <= 2
                    ):
                        target_row = cand
                        is_wrapped_nature_cont = True
                        break
                continue
            if met in {"period_end_holdings", "shareholding_percentage", "shareholder_nature"} and met in cand and cand[met] != formatted_val:
                continue
            target_row = cand
            break
        if target_row is None:
            target_row = {"name": ent, "_sh_pe": f_sh_pe, "_field_spans": {}, "_ref_kinds": set(), "_ref_texts": []}
            if ref_tkey_sh:
                target_row["_table_key"] = ref_tkey_sh
            if r_id:
                target_row["_row_id"] = r_id
            if ref_row_idx is not None:
                target_row["_ref_row"] = ref_row_idx
            if ref_page_idx is not None:
                target_row["_ref_page"] = ref_page_idx
            if _valid_sh_bbox(ref_bb) is not None:
                target_row["_ref_bbox"] = ref_bb
            sub_list.append(target_row)
        else:
            if ref_tkey_sh and not target_row.get("_table_key"):
                target_row["_table_key"] = ref_tkey_sh
            if f_sh_pe and not target_row.get("_sh_pe"):
                target_row["_sh_pe"] = f_sh_pe
            if r_id and not target_row.get("_row_id"):
                target_row["_row_id"] = r_id
            if ref_row_idx is not None and target_row.get("_ref_row") is None:
                target_row["_ref_row"] = ref_row_idx
            if ref_page_idx is not None and target_row.get("_ref_page") is None:
                target_row["_ref_page"] = ref_page_idx
            if _valid_sh_bbox(ref_bb) is not None and target_row.get("_ref_bbox") is None:
                target_row["_ref_bbox"] = ref_bb
            target_row.setdefault("_field_spans", {})
            target_row.setdefault("_ref_kinds", set())
            target_row.setdefault("_ref_texts", [])
        if ref_kind:
            target_row["_ref_kinds"].add(ref_kind)
        if isinstance(ref_obj, Mapping):
            rt_sh = _clean_text(ref_obj.get("text"))
            if rt_sh:
                target_row["_ref_texts"].append(rt_sh)

        if s_type and not target_row.get("share_type"):
            target_row["share_type"] = s_type
        if met != "name":
            if is_wrapped_nature_cont:
                target_row[met] = _concat_wrapped_pdf_text(target_row[met], formatted_val)
                target_row["_field_spans"][met] = (ref_page_idx, ref_col_idx, ref_row_idx)
            elif (
                met == "concerted_action_note"
                and met in target_row
                and ref_kind == "pdf_cell"
                and ref_page_idx is not None
                and ref_col_idx is not None
                and ref_row_idx is not None
            ):
                prev_span = target_row["_field_spans"].get(met)
                if prev_span is not None and prev_span[0] == ref_page_idx and prev_span[1] == ref_col_idx:
                    if 0 < (ref_row_idx - prev_span[2]) <= 4:
                        target_row[met] = _concat_wrapped_pdf_text(target_row[met], formatted_val)
                        target_row["_field_spans"][met] = (ref_page_idx, ref_col_idx, ref_row_idx)
                    elif 0 < (prev_span[2] - ref_row_idx) <= 4:
                        target_row[met] = _concat_wrapped_pdf_text(formatted_val, target_row[met])
                    else:
                        target_row[met] = formatted_val
                        target_row["_field_spans"][met] = (ref_page_idx, ref_col_idx, ref_row_idx)
                else:
                    target_row[met] = formatted_val
                    target_row["_field_spans"][met] = (ref_page_idx, ref_col_idx, ref_row_idx)
            else:
                target_row[met] = formatted_val
                if (
                    ref_kind == "pdf_cell"
                    and ref_page_idx is not None
                    and ref_col_idx is not None
                    and ref_row_idx is not None
                    and met in {"shareholder_nature", "concerted_action_note"}
                ):
                    target_row["_field_spans"][met] = (ref_page_idx, ref_col_idx, ref_row_idx)
        for opt_k in ("shareholder_nature", "shareholder_type", "share_type"):
            if f.get(opt_k) and not target_row.get(opt_k):
                opt_clean = _clean_text(f[opt_k])
                if opt_k == "shareholder_nature":
                    opt_clean = _strip_shareholder_nature_footnote(opt_clean)
                target_row[opt_k] = opt_clean

    page_row_cell_texts: dict[tuple[int, int], list[str]] = defaultdict(list)
    for r_obj in refs.values():
        if (
            isinstance(r_obj, Mapping)
            and _clean_text(r_obj.get("kind")) == "pdf_cell"
            and isinstance(r_obj.get("page"), int)
            and isinstance(r_obj.get("row"), int)
        ):
            ct = _clean_text(r_obj.get("text"))
            if ct:
                page_row_cell_texts[(r_obj["page"], r_obj["row"])].append(ct)

    def _is_hkex_spouse_subrow(sr: Mapping[str, Any]) -> bool:
        if _HKEX_SPOUSE_NATURE_RE.search(_clean_text(sr.get("shareholder_nature") or "")):
            return True
        spg = sr.get("_ref_page")
        srow = sr.get("_ref_row")
        if isinstance(spg, int) and isinstance(srow, int):
            if any(_HKEX_SPOUSE_NATURE_RE.search(ct) for ct in page_row_cell_texts.get((spg, srow), ())):
                return True
        return False

    # Drop pdf_line-only footnote sub-entity rows lacking shareholding_percentage on pages where
    # >= 3 pdf_cell-anchored table rows carry shareholding_percentage (e.g., HKEX SFO intermediate-holding footnotes),
    # and drop HKEX post-footnote rows below an explicit `附註：` / `Notes:` row cutoff when >= 2 shareholders sit above it.
    _note_cutoff_hdr_re = re.compile(r"^(?:附[註注]|notes?)\s*[：:]", re.I)
    note_cutoff_row_by_page: dict[int, int] = {}
    for (pg_i, rw_i), cell_txts in page_row_cell_texts.items():
        if any(_note_cutoff_hdr_re.match(ct) for ct in cell_txts):
            prev_c = note_cutoff_row_by_page.get(pg_i)
            if prev_c is None or rw_i < prev_c:
                note_cutoff_row_by_page[pg_i] = rw_i

    def _pledge_backfill_holdings_proven(dst_r: Mapping[str, Any], src_r: Mapping[str, Any]) -> bool:
        d_hold = _parse_number(dst_r.get("period_end_holdings"))
        s_hold = _parse_number(src_r.get("period_end_holdings"))
        d_unr = _parse_number(dst_r.get("unrestricted_shares"))
        s_unr = _parse_number(src_r.get("unrestricted_shares"))
        d_pct = _parse_number(dst_r.get("shareholding_percentage"))
        s_pct = _parse_number(src_r.get("shareholding_percentage"))
        if s_hold is None and s_unr is None and s_pct is None:
            return False
        if d_hold is not None and s_hold is not None and d_hold != s_hold:
            return False
        if d_pct is not None and s_pct is not None and abs(d_pct - s_pct) > Decimal("0.01"):
            return False
        if d_hold is not None and s_hold is None and s_unr is not None and d_hold < s_unr:
            return False
        if d_hold is None and d_unr is not None and s_hold is not None and s_hold < d_unr:
            return False
        return bool(
            (d_hold is not None and s_hold is not None and d_hold == s_hold)
            or (d_pct is not None and s_pct is not None and abs(d_pct - s_pct) <= Decimal("0.01"))
            or (d_hold is not None and s_unr is not None and d_hold >= s_unr)
            or (d_unr is not None and s_hold is not None and s_hold >= d_unr)
        )

    sh_cell_pct_pages: dict[int, set[str]] = defaultdict(set)
    sh_above_cutoff_ents_by_page: dict[int, set[str]] = defaultdict(set)
    sh_meta_by_key: dict[tuple[str, str], tuple[Optional[int], Optional[int], set[str]]] = {}
    sh_pe_by_key: dict[tuple[str, str], str] = {}
    shareholders_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for skey, sub_list in shareholder_subrows_by_key.items():
        if not sub_list:
            continue
        if len(sub_list) == 1:
            chosen = sub_list[0]
            others: list[dict[str, Any]] = []
        else:
            non_spouse = [sr for sr in sub_list if not _is_hkex_spouse_subrow(sr)]
            pool = non_spouse if non_spouse else sub_list

            def _sh_sort_key(item: tuple[int, dict[str, Any]]) -> tuple[Decimal, Decimal, int]:
                idx_i, sr = item
                h_num = _parse_number(sr.get("period_end_holdings")) or Decimal(-1)
                p_num = _parse_number(sr.get("shareholding_percentage")) or Decimal(-1)
                return (h_num, p_num, -idx_i)

            best_idx, chosen = max(enumerate(pool), key=_sh_sort_key)
            others = [sr for sr in sub_list if sr is not chosen and not _is_hkex_spouse_subrow(sr)]
            _ = best_idx

        cleaned_row = {k: v for k, v in chosen.items() if not k.startswith("_")}
        # Backfill ALL non-conflicting companion fields across Table 1 (前10名股东持股情况)
        # and Table 2 (前10名无限售条件股东持股情况) without dropping zero values ("0").
        _sh_backfill_fields = (
            "period_end_holdings",
            "shareholding_percentage",
            "share_percentage",
            "vote_percentage",
            "report_period_change_amount",
            "restricted_shares",
            "unrestricted_shares",
            "pledge_freeze_status",
            "pledge_freeze_amount",
            "shareholder_nature",
            "shareholder_type",
            "share_type",
            "concerted_action_note",
            "is_major_shareholder",
        )
        _sh_pledge_fields = frozenset({"pledge_freeze_status", "pledge_freeze_amount"})
        chosen_pe_s = _clean_text(chosen.get("_sh_pe"))
        sh_pe_by_key[skey] = chosen_pe_s
        for other_sr in others:
            other_pe_s = _clean_text(other_sr.get("_sh_pe"))
            if chosen_pe_s and other_pe_s and chosen_pe_s != other_pe_s:
                continue
            same_page_origin = not (
                chosen.get("_ref_page") is not None
                and other_sr.get("_ref_page") is not None
                and chosen.get("_ref_page") != other_sr.get("_ref_page")
            )
            other_kinds = other_sr.get("_ref_kinds") or set()
            other_primary_kind = "pdf_cell" if "pdf_cell" in other_kinds else (next(iter(other_kinds)) if other_kinds else "")
            same_origin_row = bool(
                same_page_origin
                and chosen.get("_ref_page") is not None
                and other_sr.get("_ref_page") == chosen.get("_ref_page")
                and chosen.get("_ref_row") is not None
                and other_sr.get("_ref_row") is not None
                and _sh_cells_same_visual_row(
                    chosen,
                    ref_tkey=_clean_text(other_sr.get("_table_key")),
                    ref_page=other_sr.get("_ref_page"),
                    ref_row=other_sr.get("_ref_row"),
                    ref_bb=other_sr.get("_ref_bbox"),
                    ref_kind=other_primary_kind,
                )
            )
            pledge_holdings_compatible = same_origin_row or _pledge_backfill_holdings_proven(cleaned_row, other_sr)
            for bf_k in _sh_backfill_fields:
                if bf_k in _sh_pledge_fields and not pledge_holdings_compatible:
                    continue
                if other_sr.get(bf_k) not in (None, "") and cleaned_row.get(bf_k) in (None, ""):
                    cleaned_row[bf_k] = other_sr[bf_k]
        shareholders_by_key[skey] = cleaned_row
        r_pg_s = chosen.get("_ref_page")
        r_rw_s = chosen.get("_ref_row")
        r_kinds_s = set(chosen.get("_ref_kinds") or ())
        sh_meta_by_key[skey] = (
            r_pg_s if isinstance(r_pg_s, int) else None,
            r_rw_s if isinstance(r_rw_s, int) else None,
            r_kinds_s,
        )
        if isinstance(r_pg_s, int) and "pdf_cell" in r_kinds_s and cleaned_row.get("shareholding_percentage"):
            sh_cell_pct_pages[r_pg_s].add(skey[0])
        if (
            isinstance(r_pg_s, int)
            and isinstance(r_rw_s, int)
            and r_pg_s in note_cutoff_row_by_page
            and r_rw_s < note_cutoff_row_by_page[r_pg_s]
        ):
            sh_above_cutoff_ents_by_page[r_pg_s].add(skey[0])

    for skey in list(shareholders_by_key.keys()):
        row_s = shareholders_by_key[skey]
        r_pg_s, r_rw_s, r_kinds_s = sh_meta_by_key.get(skey, (None, None, set()))
        if (
            r_pg_s is not None
            and r_rw_s is not None
            and r_pg_s in note_cutoff_row_by_page
            and len(sh_above_cutoff_ents_by_page.get(r_pg_s, set())) >= 2
            and r_rw_s > note_cutoff_row_by_page[r_pg_s]
            and skey[0] not in sh_above_cutoff_ents_by_page[r_pg_s]
        ):
            shareholders_by_key.pop(skey, None)
            continue
        if (
            r_pg_s is not None
            and len(sh_cell_pct_pages.get(r_pg_s, set())) >= 3
            and r_kinds_s
            and not (r_kinds_s & {"pdf_cell", "html_cell", "ixbrl_fact"})
            and not row_s.get("shareholding_percentage")
            and not row_s.get("unrestricted_shares")
        ):
            shareholders_by_key.pop(skey, None)

    # Coalesce companion-table shareholder entries for the same entity when Table 1 (前10名股东持股情况,
    # keyed by synthetic row_id without share_type) and Table 2 (前10名无限售条件股东持股情况, keyed by
    # share_type like "人民币普通股") split into separate keys for the exact same shareholder & share class.
    _sh_merge_fields = (
        "period_end_holdings",
        "shareholding_percentage",
        "share_percentage",
        "vote_percentage",
        "report_period_change_amount",
        "restricted_shares",
        "unrestricted_shares",
        "pledge_freeze_status",
        "pledge_freeze_amount",
        "shareholder_nature",
        "shareholder_type",
        "share_type",
        "concerted_action_note",
        "is_major_shareholder",
    )
    _class_gk_re = re.compile(r"^(?:a[_\s]|b[_\s]|h[_\s]|class[_\s]*[ab]|a股|b股|h股)", re.I)
    keys_by_ent: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for skey in shareholders_by_key:
        keys_by_ent[skey[0]].append(skey)
    for ent_k, skeys in keys_by_ent.items():
        if len(skeys) < 2:
            continue
        # Group shareholder keys by canonical real share-class bucket (A/H/B/CA/CB/CC/PREF/ADR vs default ORD).
        # Never merge distinct genuine share classes (e.g., 人民币普通股 vs 境外上市外资股 on dual-listed banks),
        # while always collapsing same-class multi-capacity HKEX SFO rows (e.g., 受控法團權益 19.55% + 實益擁有人 0.30%)
        # onto the single largest long-position entry so minor trailing capacities never overwrite the primary holding.
        buckets_by_cls: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for sk in skeys:
            row_st = _clean_text(shareholders_by_key[sk].get("share_type"))
            cls_src = row_st if (row_st and _REAL_SHARE_CLASS_RE.search(row_st)) else (
                _clean_text(sk[1]) if _class_gk_re.match(_clean_text(sk[1])) else ""
            )
            buckets_by_cls[_canonical_share_class_bucket(cls_src)].append(sk)

        # If there is exactly 1 explicit non-ORD share class + ORD untyped companion rows (e.g. A-share Table 1 + Table 2),
        # fold the ORD rows into that single share class when holdings are compatible.
        non_ord_classes = [c for c in buckets_by_cls if c != "ORD"]
        if len(non_ord_classes) == 1 and "ORD" in buckets_by_cls:
            only_cls = non_ord_classes[0]
            target_sk = max(
                buckets_by_cls[only_cls],
                key=lambda sk: (
                    _parse_number(shareholders_by_key[sk].get("period_end_holdings")) or Decimal(-1),
                    _parse_number(shareholders_by_key[sk].get("shareholding_percentage")) or Decimal(-1),
                ),
            )
            target_row = shareholders_by_key[target_sk]
            target_pe_m = sh_pe_by_key.get(target_sk, "")
            t_hold = _parse_number(target_row.get("period_end_holdings"))
            for u_sk in list(buckets_by_cls["ORD"]):
                u_pe_m = sh_pe_by_key.get(u_sk, "")
                if target_pe_m and u_pe_m and target_pe_m != u_pe_m:
                    continue
                u_row = shareholders_by_key[u_sk]
                u_hold = _parse_number(u_row.get("period_end_holdings"))
                compatible = (
                    t_hold is None
                    or u_hold is None
                    or t_hold == u_hold
                    or (
                        target_row.get("unrestricted_shares") not in (None, "")
                        and target_row.get("shareholding_percentage") in (None, "")
                        and u_hold >= t_hold
                    )
                )
                if not compatible:
                    continue
                pledge_ok_ord = _pledge_backfill_holdings_proven(target_row, u_row)
                if u_hold is not None and (t_hold is None or u_hold > t_hold):
                    target_row["period_end_holdings"] = u_row["period_end_holdings"]
                    t_hold = u_hold
                for mf in _sh_merge_fields:
                    if mf in {"pledge_freeze_status", "pledge_freeze_amount"} and not pledge_ok_ord:
                        continue
                    if u_row.get(mf) not in (None, "") and target_row.get(mf) in (None, ""):
                        target_row[mf] = u_row[mf]
                shareholders_by_key.pop(u_sk, None)
                buckets_by_cls["ORD"].remove(u_sk)

        # Within each share-class bucket (including ORD), coalesce >=2 multi-capacity / duplicate rows
        # onto the single largest long-position entry.
        for cls_b, cls_skeys in buckets_by_cls.items():
            live_skeys = [sk for sk in cls_skeys if sk in shareholders_by_key]
            if len(live_skeys) < 2:
                continue
            primary_sk = max(
                live_skeys,
                key=lambda sk: (
                    _parse_number(shareholders_by_key[sk].get("period_end_holdings")) or Decimal(-1),
                    _parse_number(shareholders_by_key[sk].get("shareholding_percentage")) or Decimal(-1),
                ),
            )
            primary_row = shareholders_by_key[primary_sk]
            primary_pe_m = sh_pe_by_key.get(primary_sk, "")
            for u_sk in live_skeys:
                if u_sk == primary_sk:
                    continue
                u_row = shareholders_by_key.pop(u_sk)
                u_pe_m = sh_pe_by_key.get(u_sk, "")
                same_pe_m = not (primary_pe_m and u_pe_m and primary_pe_m != u_pe_m)
                pledge_ok_cls = same_pe_m and _pledge_backfill_holdings_proven(primary_row, u_row)
                for mf in _sh_merge_fields:
                    if mf in {"pledge_freeze_status", "pledge_freeze_amount"} and not pledge_ok_cls:
                        continue
                    if not same_pe_m:
                        continue
                    if u_row.get(mf) not in (None, "") and primary_row.get(mf) in (None, ""):
                        primary_row[mf] = u_row[mf]

    for row in shareholders_by_key.values():
        if not _clean_text(row.get("shareholder_nature")) and _clean_text(row.get("shareholder_type")):
            row["shareholder_nature"] = _clean_text(row["shareholder_type"])
        if row.get("share_percentage") not in (None, "") and row.get("shareholding_percentage") not in (None, ""):
            n_sp = _parse_number(row.get("share_percentage"))
            n_shp = _parse_number(row.get("shareholding_percentage"))
            if n_sp is not None and n_shp is not None and abs(n_sp - n_shp) <= Decimal("0.0001"):
                row.pop("share_percentage", None)

    # Drop restricted-only sub-table rows (e.g. 前十名有限售条件股东 / 战略配售 unlocking rows lacking
    # shareholding_percentage, share_type, and positive unrestricted_shares) when the document already
    # has >= 5 substantive top-10 / top-10-unrestricted shareholder rows.
    substantive_sh_count = sum(
        1
        for r_s in shareholders_by_key.values()
        if _clean_text(r_s.get("shareholding_percentage"))
        or (
            _clean_text(r_s.get("unrestricted_shares")) not in ("", "0", "0.0")
            and (_parse_number(r_s.get("unrestricted_shares")) or Decimal(0)) > 0
        )
    )
    if substantive_sh_count >= 5:
        for skey in list(shareholders_by_key.keys()):
            r_s = shareholders_by_key[skey]
            u_num = _parse_number(r_s.get("unrestricted_shares"))
            if (
                not _clean_text(r_s.get("shareholding_percentage"))
                and not _clean_text(r_s.get("share_type"))
                and (u_num is None or u_num <= 0)
            ):
                shareholders_by_key.pop(skey, None)

    ent_row_counts: dict[str, int] = defaultdict(int)
    for ent_k, _gk in shareholders_by_key:
        ent_row_counts[ent_k] += 1
    for (ent_k, gk), row in shareholders_by_key.items():
        if ent_row_counts[ent_k] >= 2 and gk and not _clean_text(row.get("share_type")):
            gk_low = gk.casefold()
            if gk_low.startswith(("a_", "class_a", "class a")):
                row["share_type"] = "Class A"
            elif gk_low.startswith(("b_", "class_b", "class b")):
                row["share_type"] = "Class B"
            elif _REAL_SHARE_CLASS_RE.search(gk):
                row["share_type"] = gk

    inferred_shareholder_type_names: set[str] = set()
    for row in shareholders_by_key.values():
        sh_name = row.get("name")
        if (
            not _clean_text(row.get("shareholder_type"))
            and supply_graph.known_shareholder_kind(row, sh_name) is None
        ):
            inferred = _infer_party_kind_label(sh_name, row.get("shareholder_nature"))
            if inferred:
                row["shareholder_type"] = inferred
                clean_sh = _clean_text(sh_name)
                if clean_sh:
                    inferred_shareholder_type_names.add(clean_sh)

    # Group atomic related_transactions facts into unified transaction dicts by (ent, row_group_key)
    ent_page_tx_keys: dict[tuple[str, Optional[int]], set[str]] = defaultdict(set)
    ent_all_tx_keys: dict[str, set[str]] = defaultdict(set)
    tx_prepared: list[tuple[dict[str, Any], str, str, Any, str]] = []
    for f, ent, met, val in related_tx_facts:
        r_id = _clean_text(f.get("row_id"))
        t_content = _clean_text(f.get("transaction_content"))
        t_cat = _clean_text(f.get("transaction_category"))
        if not t_content and met == "transaction_content":
            t_content = _clean_text(val)
        if not t_cat and met == "transaction_category":
            t_cat = _clean_text(val)
        g_key = r_id or t_content or t_cat or ""
        if g_key:
            ent_page_tx_keys[(ent, f["_page"])].add(g_key)
            ent_all_tx_keys[ent].add(g_key)
        tx_prepared.append((f, ent, met, val, g_key))

    related_tx_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for f, ent, met, val, g_key in tx_prepared:
        eff_key = g_key
        if not eff_key:
            pg_keys = ent_page_tx_keys.get((ent, f["_page"]), set())
            if len(pg_keys) == 1:
                eff_key = next(iter(pg_keys))
            elif f["_page"] is None and len(ent_all_tx_keys.get(ent, set())) == 1:
                eff_key = next(iter(ent_all_tx_keys[ent]))
        tx_row = related_tx_by_key.setdefault((ent, eff_key), {"related_party_name": ent})
        if met in {"current_amount", "previous_amount", "approved_quota"}:
            t_ref_o = refs.get(f["_ref_id"])
            if (
                met in {"current_amount", "previous_amount"}
                and isinstance(t_ref_o, Mapping)
                and _clean_text(t_ref_o.get("kind")) == "pdf_cell"
                and isinstance(t_ref_o.get("page"), int)
                and isinstance(t_ref_o.get("row"), int)
            ):
                tx_row.setdefault("_mon_pdf_cells", []).append((t_ref_o["page"], t_ref_o["row"]))
            num_s, cur_unit = _format_supply_monetary_and_unit(val, f["_currency"], f["_unit"])
            existing_cur = tx_row.get("currency")
            if existing_cur and cur_unit and existing_cur != cur_unit:
                tx_row[met] = f"{num_s}{cur_unit}"
            else:
                tx_row[met] = num_s
                if cur_unit:
                    tx_row["currency"] = cur_unit
        elif met == "transaction_ratio":
            pct = _format_percent_value(val, f["_unit"])
            if pct:
                tx_row[met] = pct
        elif met != "related_party_name":
            tx_row[met] = val
            if met == "transaction_content":
                tc_ref = refs.get(f["_ref_id"])
                if (
                    isinstance(tc_ref, Mapping)
                    and _clean_text(tc_ref.get("kind")) == "pdf_cell"
                    and tc_ref.get("col") == 0
                ):
                    tx_row["_tc_col0_pdf_cell"] = True
        for extra_k in ("relationship", "transaction_category", "transaction_content"):
            if f.get(extra_k) and not tx_row.get(extra_k):
                tx_row[extra_k] = _clean_text(f[extra_k])

    # Reroute balance-sheet receivable/payable rows from related_transactions into related_companies,
    # and mirror explicit counterparty relationships from genuine P&L related_transactions into related_companies.
    related_tx_list: list[dict[str, Any]] = []
    for tx_row in related_tx_by_key.values():
        tx_row.pop("_mon_pdf_cells", None)
        tc_col0_cell = bool(tx_row.pop("_tc_col0_pdf_cell", False))
        ent = tx_row["related_party_name"]
        tx_cat = _clean_text(tx_row.get("transaction_category"))
        tx_content = _clean_text(tx_row.get("transaction_content"))
        rel = _clean_text(tx_row.get("relationship"))
        has_tx_num = any(
            tx_row.get(k) not in (None, "")
            for k in ("current_amount", "previous_amount", "approved_quota", "transaction_ratio")
        )
        # Promote short col=0 pdf_cell transaction_content labels to transaction_category when category is absent
        if tc_col0_cell and not tx_cat and tx_content and len(re.findall(r"[\u4e00-\u9fff]", tx_content)) <= 18 and "。" not in tx_content:
            tx_row["transaction_category"] = tx_content
            tx_cat = tx_content
            if has_tx_num:
                tx_row.pop("transaction_content", None)
                tx_content = ""
        if (
            _RELATED_TX_BALANCE_SHEET_RE.match(tx_cat)
            or _RELATED_TX_BALANCE_SHEET_RE.match(tx_cat.translate(_ADAPTER_TRAD_TO_SIMP))
            or _RELATED_TX_BALANCE_SHEET_RE.match(tx_content)
            or _RELATED_TX_BALANCE_SHEET_RE.match(tx_content.translate(_ADAPTER_TRAD_TO_SIMP))
        ):
            rc = related_co_by_name.setdefault(ent, {"related_party_name": ent})
            if rel and not rc.get("relationship"):
                rc["relationship"] = rel
            continue
        if rel:
            rc = related_co_by_name.setdefault(ent, {"related_party_name": ent})
            if not rc.get("relationship"):
                rc["relationship"] = rel
        related_tx_list.append(tx_row)

    # Drop expired historical annual-cap rows when a current/future annual-cap row for the same counterparty exists
    _rep_yr_int = int(report_end[:4]) if (len(report_end) >= 4 and report_end[:4].isdigit()) else None
    if _rep_yr_int is not None and related_tx_list:
        _cap_yr_re = re.compile(
            r"(?:截至\s*(20\d{2})\s*年.*?(?:年度上限|上限)|(?:annual\s+cap|cap).*?\b(20\d{2})\b|\b(20\d{2})\b.*?(?:annual\s+cap|年度上限))",
            re.I,
        )
        _has_curr_cap_ent: set[str] = set()
        _tx_cap_years: list[Optional[int]] = []
        for tx_row in related_tx_list:
            yr_found: Optional[int] = None
            if tx_row.get("approved_quota") and not tx_row.get("current_amount"):
                txt_cap = f"{tx_row.get('transaction_category') or ''} {tx_row.get('transaction_content') or ''}"
                m_cy = _cap_yr_re.search(txt_cap)
                if m_cy:
                    yr_s = m_cy.group(1) or m_cy.group(2) or m_cy.group(3)
                    if yr_s and yr_s.isdigit():
                        yr_found = int(yr_s)
                        if yr_found >= _rep_yr_int:
                            _has_curr_cap_ent.add(tx_row.get("related_party_name") or "")
            _tx_cap_years.append(yr_found)
        if _has_curr_cap_ent:
            related_tx_list = [
                tx_row
                for tx_row, yr_found in zip(related_tx_list, _tx_cap_years)
                if not (
                    yr_found is not None
                    and yr_found < _rep_yr_int
                    and (tx_row.get("related_party_name") or "") in _has_curr_cap_ent
                )
            ]

    # Backfill missing relationship on related_companies from normalized matching related_transactions
    tx_rel_by_norm: dict[str, str] = {}
    all_tx_rels: set[str] = set()
    for tx_row in related_tx_list:
        t_rel = _clean_text(tx_row.get("relationship"))
        t_nm = _clean_text(tx_row.get("related_party_name")).translate(_ADAPTER_TRAD_TO_SIMP).casefold()
        if t_rel:
            all_tx_rels.add(t_rel)
        if t_rel and t_nm and t_nm not in tx_rel_by_norm:
            tx_rel_by_norm[t_nm] = t_rel
    uniform_tx_rel = next(iter(all_tx_rels)) if len(all_tx_rels) == 1 else ""
    for rc_row in related_co_by_name.values():
        if not _clean_text(rc_row.get("relationship")):
            r_nm = _clean_text(rc_row.get("related_party_name")).translate(_ADAPTER_TRAD_TO_SIMP).casefold()
            if r_nm in tx_rel_by_norm:
                rc_row["relationship"] = tx_rel_by_norm[r_nm]
            elif uniform_tx_rel and len(rc_row) <= 2:
                rc_row["relationship"] = uniform_tx_rel

    # Fallback party-kind hint on related_companies / related_transactions when SupplyGraphWriter
    # cannot otherwise resolve Company vs Person (read by known_shareholder_kind without emitting
    # a synthetic related_party_type edge property). Propagate same-document resolved kinds first
    # and never guess ``自然人`` purely from 2-4 CJK characters on corporate related-party tables.
    same_doc_party_kind: dict[str, str] = {}
    for p_nm in persons_by_name:
        clean_p = _clean_text(p_nm)
        if clean_p:
            same_doc_party_kind[clean_p] = "自然人"
    for s_nm, _s_jur in subsidiaries_by_key:
        clean_s = _clean_text(s_nm)
        if clean_s and clean_s not in same_doc_party_kind:
            same_doc_party_kind[clean_s] = "机构投资者"
    for sh_row in shareholders_by_key.values():
        clean_sh = _clean_text(sh_row.get("name"))
        if not clean_sh or clean_sh in same_doc_party_kind:
            continue
        sh_type_s = _clean_text(sh_row.get("shareholder_type"))
        if sh_type_s in {"机构投资者", "自然人"}:
            same_doc_party_kind[clean_sh] = sh_type_s
        else:
            k_sh = supply_graph.known_shareholder_kind(sh_row, clean_sh)
            if k_sh == "Company":
                same_doc_party_kind[clean_sh] = "机构投资者"
            elif k_sh == "Person":
                same_doc_party_kind[clean_sh] = "自然人"

    for rc_row in related_co_by_name.values():
        rc_name = rc_row.get("related_party_name")
        if supply_graph.known_shareholder_kind(rc_row, rc_name) is None:
            inferred = same_doc_party_kind.get(_clean_text(rc_name)) or _infer_party_kind_label(
                rc_name,
                rc_row.get("related_party_type") or rc_row.get("relationship"),
            )
            if inferred:
                rc_row["shareholder_type"] = inferred
    for tx_row in related_tx_list:
        tx_name = tx_row.get("related_party_name")
        if supply_graph.known_shareholder_kind(tx_row, tx_name) is None:
            inferred = same_doc_party_kind.get(_clean_text(tx_name)) or _infer_party_kind_label(
                tx_name,
                tx_row.get("related_party_type") or tx_row.get("relationship"),
            )
            if inferred:
                tx_row["shareholder_type"] = inferred

    # Route main_business_composition rows carrying Main_Business_Composition-only properties
    # (or lacking revenue) to "产品分类" so SupplyGraphWriter emits Main_Business_Composition
    # instead of Revenue_Breakdown (which silently drops yoy/country/description fields).
    _comp_mbc_only_fields = (
        "revenue_yoy",
        "cost_yoy",
        "gross_profit_margin_yoy",
        "business_country",
        "business_description",
    )
    _cost_element_row_re = re.compile(
        r"^(?:.+[-—–:/]\s*)?(?:原材料|直接材料|人工(?:工资|成本|费用)?|直接人工|制造费用|折旧(?:及摊销)?|能源(?:及动力)?|燃料及动力|动力及能源|运费|运输费)$"
    )
    merged_comp: dict[tuple[str, str], dict[str, Any]] = {}
    merged_comp_dim_counts: dict[tuple[str, str], int] = {}
    for (orig_ent, orig_bt), comp_row in comp_by_key.items():
        if not comp_row.get("revenue") and _cost_element_row_re.match(_clean_text(comp_row.get("product_name") or "")):
            continue
        if any(comp_row.get(k) for k in _comp_mbc_only_fields) or not comp_row.get("revenue"):
            comp_row["business_type"] = "产品分类"
        ckey = (comp_row["product_name"], comp_row["business_type"])
        dc = comp_ixbrl_dim_counts.get((orig_ent, orig_bt))
        if dc is not None:
            prev_dc = merged_comp_dim_counts.get(ckey)
            merged_comp_dim_counts[ckey] = dc if prev_dc is None else min(prev_dc, dc)
        if ckey not in merged_comp:
            merged_comp[ckey] = comp_row
        else:
            existing_c = merged_comp[ckey]
            for rk, rv in comp_row.items():
                if rv is not None and rk not in existing_c:
                    existing_c[rk] = rv

    # Contract S-2: 1st-level primary axis filter on main_business_composition.
    # Drop 2D Product/Segment x Geographic cross-tab interior cells whenever >=2 1st-level rows exist.
    if len(merged_comp) >= 3:
        def _strip_sub_prefix(txt: str) -> str:
            t = _clean_text(txt)
            low_t = t.casefold()
            for pref in ("subtotal:", "sub-total:", "subtotal：", "sub-total：", "subtotal-", "sub-total-"):
                if low_t.startswith(pref):
                    return t[len(pref):].strip()
            return t

        def _split_2d_geo_pair(txt: str) -> tuple[str, str] | None:
            for sep in (" - ", " — ", " – ", "—", "–", "-"):
                if sep in txt:
                    left, right = txt.split(sep, 1)
                    left_s, right_s = left.strip(), right.strip()
                    if left_s and right_s and _is_geographic_segment_label(right_s):
                        return left_s, right_s
            return None

        keys_2d: set[tuple[str, str]] = set()
        for ck, crow in merged_comp.items():
            dc = merged_comp_dim_counts.get(ck)
            if dc is not None and dc >= 2:
                keys_2d.add(ck)
                continue
            p_clean = _strip_sub_prefix(crow.get("product_name"))
            if _split_2d_geo_pair(p_clean) is not None:
                keys_2d.add(ck)
        # Also detect <1D_parent>-<sub_line> matrix cells when the 1D parent itself exists in merged_comp
        keys_1d_names = {
            _strip_sub_prefix(merged_comp[ck].get("product_name")).casefold()
            for ck in merged_comp
            if ck not in keys_2d
        }
        if len(keys_1d_names) >= 2:
            for ck, crow in merged_comp.items():
                if ck in keys_2d:
                    continue
                p_clean = _strip_sub_prefix(crow.get("product_name"))
                parts = re.split(r"\s*[-—–]\s*", p_clean, maxsplit=1)
                if len(parts) == 2 and parts[0].strip().casefold() in keys_1d_names and parts[1].strip():
                    keys_2d.add(ck)
        remaining_1d = [ck for ck in merged_comp if ck not in keys_2d]
        if len(remaining_1d) >= 2 and keys_2d:
            for ck in keys_2d:
                merged_comp.pop(ck, None)
        elif keys_2d and len(remaining_1d) < 2:
            # Collapse pure 2D `<Segment> - <Geo>` matrix rows into 1st-level `<Segment>` totals
            # when no 1D `<Segment>` rows exist (Contract S-2).
            seg_rollup: dict[str, list[dict[str, Any]]] = defaultdict(list)
            matched_2d_keys: list[tuple[str, str]] = []
            for ck in keys_2d:
                crow = merged_comp[ck]
                p_clean = _strip_sub_prefix(crow.get("product_name"))
                pair = _split_2d_geo_pair(p_clean)
                if pair is not None:
                    left_seg = pair[0]
                    if left_seg and crow.get("revenue") not in (None, ""):
                        seg_rollup[left_seg].append(crow)
                        matched_2d_keys.append(ck)
            if len(seg_rollup) >= 2 and len(matched_2d_keys) >= 4:
                collapsed_ok = True
                collapsed_rows: dict[tuple[str, str], dict[str, Any]] = {}
                for left_seg, grp_rows in seg_rollup.items():
                    currs = {_clean_text(gr.get("currency")) for gr in grp_rows if _clean_text(gr.get("currency"))}
                    if len(currs) > 1:
                        collapsed_ok = False
                        break
                    rev_vals = [_parse_number(gr.get("revenue")) for gr in grp_rows]
                    if any(v is None for v in rev_vals):
                        collapsed_ok = False
                        break
                    rev_sum = sum((v for v in rev_vals if v is not None), Decimal(0))
                    bt_val = _clean_text(grp_rows[0].get("business_type")) or "产品分类"
                    new_r: dict[str, Any] = {
                        "product_name": left_seg,
                        "business_type": bt_val,
                        "revenue": _format_decimal_plain(rev_sum),
                    }
                    if currs:
                        new_r["currency"] = next(iter(currs))
                    collapsed_rows[(left_seg, bt_val)] = new_r
                if collapsed_ok and collapsed_rows:
                    for ck in matched_2d_keys:
                        merged_comp.pop(ck, None)
                    for new_ck, new_r in collapsed_rows.items():
                        merged_comp.setdefault(new_ck, new_r)

    out: dict[str, Any] = {
        "doc_id": _clean_text(request.doc_id),
        "s_info_windcode": _clean_text(request.stock_code),
        "report_last_date": report_end,
        "release_date": _clean_text(request.release_date),
        "period_context": period_context,
        "company_info": company_info,
        "stock_info": stock_info,
        "_disclosed_company_info_fields": disclosed_company_info_fields,
        "_disclosed_stock_info_fields": disclosed_stock_info_fields,
        "_inferred_shareholder_type_names": sorted(inferred_shareholder_type_names),
        "major_suppliers": list(suppliers_by_key.values()),
        "major_customers": list(customers_by_key.values()),
        "supply_chain_summary": summary,
        "main_business_composition": list(merged_comp.values()),
        "product_volumes": list(vol_by_key.values()),
    }
    if request.market in {"HK", "US"} or request.issuer_id:
        out["authority_profile"] = {
            "market": _clean_text(request.market).upper(),
            "company_name": _clean_text(request.issuer_name),
            "stock_code": _clean_text(request.stock_code),
            "company_id": _clean_text(request.issuer_id),
            "listing_id": _clean_text(request.issuer_id),
        }
    # Route financial-metric associates/JVs from 主要控股参股公司分析 tables out of
    # related_companies into subsidiaries_by_name because SupplyGraphWriter persists
    # company financial properties (total_assets/net_assets/registered_capital/revenue/net_profit)
    # strictly on Subsidiary edges.
    _rc_financial_fields = (
        "total_assets",
        "net_assets",
        "registered_capital",
        "revenue",
        "operating_profit",
        "net_profit",
    )
    tx_party_names = {tx_row.get("related_party_name") for tx_row in related_tx_list}
    for rc_name in list(related_co_by_name.keys()):
        rc_row = related_co_by_name[rc_name]
        if not any(rc_row.get(fk) not in (None, "") for fk in _rc_financial_fields):
            continue
        sub_row = subsidiaries_by_key.setdefault((rc_name, ""), {"subsidiary_name": rc_name})
        for copy_k in (
            "investment_amount",
            "total_assets",
            "net_assets",
            "registered_capital",
            "revenue",
            "operating_profit",
            "net_profit",
            "business_scope",
            "currency",
        ):
            if rc_row.get(copy_k) not in (None, "") and sub_row.get(copy_k) in (None, ""):
                sub_row[copy_k] = rc_row[copy_k]
        if rc_row.get("relationship_percentage") not in (None, "") and sub_row.get("ownership_percentage") in (None, ""):
            sub_row["ownership_percentage"] = rc_row["relationship_percentage"]
        if not _clean_text(sub_row.get("subsidiary_type")):
            sub_row["subsidiary_type"] = _clean_text(rc_row.get("relationship")) or "参股公司"
        if rc_name in tx_party_names and _clean_text(rc_row.get("relationship")):
            related_co_by_name[rc_name] = {
                "related_party_name": rc_name,
                "relationship": rc_row["relationship"],
            }
        else:
            related_co_by_name.pop(rc_name, None)

    # Deterministic filing 释义/Definitions + intra-doc full corporate legal-name unification:
    # Always resolve short defined corporate aliases (lacking a legal suffix) on related_companies,
    # related_transactions, shareholders, major_customers, major_suppliers; and on MD&A financial-analysis /
    # M&A subsidiaries (without Note 企业集团的构成 registration_place + direct/indirect ownership columns).
    glossary_aliases, group_glossary_aliases = _extract_filing_glossary_corporate_aliases_full(request)
    intra_doc_full_names: list[str] = []
    for cand_n in (
        *(r.get("name") for r in shareholders_by_key.values()),
        *(r.get("subsidiary_name") for r in subsidiaries_by_key.values()),
        *(r.get("related_party_name") for r in related_co_by_name.values()),
    ):
        cn = _clean_text(cand_n)
        if cn and _has_legal_corporate_suffix(cn):
            intra_doc_full_names.append(cn)

    _group_subs_phrase_re = re.compile(
        r"^(.+?)(?:及其(?:子|附[属屬])公司|\s+and\s+its\s+subsidiaries)$",
        re.I,
    )
    _group_tail_strip_re = re.compile(r"(?:集团|集團|\s+group)$", re.I)

    def _resolve_short_corp_alias(raw_name: str, *, allow_group_parent: bool = False) -> str:
        nm = _clean_text(raw_name)
        if not nm or _has_legal_corporate_suffix(nm):
            return nm
        nm_simp_low = nm.translate(_ADAPTER_TRAD_TO_SIMP).casefold()
        if "__controlling_parent__" in glossary_aliases:
            if nm_simp_low in {"母公司", "控股股东", "母公司集团", "母公司及其子公司", "母公司及其附属公司"}:
                return glossary_aliases["__controlling_parent__"]
        if _GLOSSARY_SELF_OR_REGULATOR_RE.match(nm):
            return nm
        if re.search(
            r"(?:母公司|控股股东|控股股東|主要股东|主要股東)(?:之|的)?(?:子公司|附属公司|附屬公司|合营企业|合營企業|联营企业|聯營企業)",
            nm,
        ):
            return nm
        key = nm.translate(_ADAPTER_TRAD_TO_SIMP).casefold()
        if key in glossary_aliases:
            return glossary_aliases[key]
        if allow_group_parent:
            if key in group_glossary_aliases:
                return group_glossary_aliases[key]
            stem_no_grp = _group_tail_strip_re.sub("", key).strip()
            if stem_no_grp and stem_no_grp != key and stem_no_grp in glossary_aliases:
                return glossary_aliases[stem_no_grp]
        m_gs = _group_subs_phrase_re.match(nm)
        if m_gs:
            stem_g = m_gs.group(1).strip()
            stem_k = stem_g.translate(_ADAPTER_TRAD_TO_SIMP).casefold()
            for cand_k in (f"{stem_k}集团", f"{stem_k} group", stem_k):
                if cand_k in glossary_aliases:
                    return glossary_aliases[cand_k]
                if allow_group_parent and cand_k in group_glossary_aliases:
                    return group_glossary_aliases[cand_k]
            if stem_g and len(stem_g) >= 2 and re.search(r"[\u4e00-\u9fff]", stem_g):
                return f"{stem_g}集团" if "子" in nm else f"{stem_g}集團"
        # Unambiguous intra-document prefix/stem match.
        if len(key) >= 4:
            matches: set[str] = set()
            for full_n in intra_doc_full_names:
                fn_simp = full_n.translate(_ADAPTER_TRAD_TO_SIMP).casefold()
                if fn_simp.startswith(key) or (len(key) >= 4 and key[:2] == fn_simp[:2] and key[-2:] in fn_simp and all(ch in fn_simp for ch in key)):
                    matches.add(full_n)
            if len(matches) == 1:
                return next(iter(matches))
        return nm

    if glossary_aliases or group_glossary_aliases or intra_doc_full_names:
        for row in suppliers_by_key.values():
            row["supplier_name"] = _resolve_short_corp_alias(row.get("supplier_name") or "")
        for row in customers_by_key.values():
            row["customer_name"] = _resolve_short_corp_alias(row.get("customer_name") or "")
        for row in shareholders_by_key.values():
            row["name"] = _resolve_short_corp_alias(row.get("name") or "")
        # Contract N-2: Detect whether the note explicitly splits parent vs parent-subsidiaries
        _all_rp_names_low = {
            _clean_text(r).translate(_ADAPTER_TRAD_TO_SIMP).casefold()
            for r in (*related_co_by_name.keys(), *(t.get("related_party_name") or "" for t in related_tx_list))
            if _clean_text(r)
        }
        _has_explicit_parent_sub_split = any(
            "母公司之子公司" in nm or "母公司附属" in nm or "控股股东之子公司" in nm
            for nm in _all_rp_names_low
        )
        remapped_rc: dict[str, dict[str, Any]] = {}
        for rc_name, rc_row in related_co_by_name.items():
            resolved_rc = _resolve_short_corp_alias(rc_name, allow_group_parent=not _has_explicit_parent_sub_split)
            rc_row["related_party_name"] = resolved_rc
            if resolved_rc not in remapped_rc:
                remapped_rc[resolved_rc] = rc_row
            else:
                for rk, rv in rc_row.items():
                    if rv not in (None, "") and remapped_rc[resolved_rc].get(rk) in (None, ""):
                        remapped_rc[resolved_rc][rk] = rv
        related_co_by_name = remapped_rc
        # Contract N-2 rank-collision guard: resolve group alias on related_transactions ONLY if
        # it does not collide with another row's (party, category, content, currency) rank key.
        existing_tx_rank_keys = {
            (
                _clean_text(r.get("related_party_name")).casefold(),
                _clean_text(r.get("transaction_category")).casefold(),
                _clean_text(r.get("transaction_content")).casefold(),
                _clean_text(r.get("currency")).casefold(),
            )
            for r in related_tx_list
        }
        for tx_row in related_tx_list:
            orig_party = _clean_text(tx_row.get("related_party_name"))
            resolved_party = _resolve_short_corp_alias(orig_party, allow_group_parent=not _has_explicit_parent_sub_split)
            if resolved_party and resolved_party.casefold() != orig_party.casefold():
                cand_rk = (
                    resolved_party.casefold(),
                    _clean_text(tx_row.get("transaction_category")).casefold(),
                    _clean_text(tx_row.get("transaction_content")).casefold(),
                    _clean_text(tx_row.get("currency")).casefold(),
                )
                if cand_rk not in existing_tx_rank_keys:
                    tx_row["related_party_name"] = resolved_party
                    existing_tx_rank_keys.add(cand_rk)

        _mda_sub_fin_fields = ("total_assets", "net_assets", "revenue", "operating_profit", "net_profit")
        remapped_subs: dict[tuple[str, str], dict[str, Any]] = {}
        for (sub_name, sub_jur), sub_row in subsidiaries_by_key.items():
            is_note_schedule = bool(
                _clean_text(sub_row.get("registration_place"))
                and (sub_row.get("direct_ownership_percentage") or sub_row.get("indirect_ownership_percentage"))
            )
            is_mda_or_ma = (
                any(sub_row.get(fk) not in (None, "") for fk in _mda_sub_fin_fields)
                or _clean_text(sub_row.get("investment_method")).lower() == "acquisition"
            )
            resolved_sub = _resolve_short_corp_alias(sub_name) if (is_mda_or_ma and not is_note_schedule) else sub_name
            sub_row["subsidiary_name"] = resolved_sub
            resolved_key = (resolved_sub, sub_jur)
            if resolved_key not in remapped_subs:
                remapped_subs[resolved_key] = sub_row
            else:
                for sk_f, sv_f in sub_row.items():
                    if sv_f not in (None, "") and remapped_subs[resolved_key].get(sk_f) in (None, ""):
                        remapped_subs[resolved_key][sk_f] = sv_f
        subsidiaries_by_key = remapped_subs

    if shareholders_by_key:
        out["shareholders"] = list(shareholders_by_key.values())
    if subsidiaries_by_key:
        out["subsidiaries"] = list(subsidiaries_by_key.values())
    if related_co_by_name:
        out["related_companies"] = list(related_co_by_name.values())
    if related_tx_list:
        out["related_transactions"] = related_tx_list
    if persons_by_name:
        out["persons"] = list(persons_by_name.values())
    return out


# ---------------------------------------------------------------------------
# Graph 2: Capacity Compiler-JSON Builder
# ---------------------------------------------------------------------------

_CAPACITY_METRIC_MAP: dict[str, str] = {
    "capacity_value": "capacity_value",
    "capacity": "capacity_value",
    "capacity_design": "capacity_value_design",
    "capacity_value_design": "capacity_value_design",
    "design_capacity": "capacity_value_design",
    "capacity_actual": "capacity_value_actual",
    "capacity_value_actual": "capacity_value_actual",
    "actual_capacity": "capacity_value_actual",
    "capacity_building": "capacity_under_construction",
    "capacity_under_construction": "capacity_under_construction",
    "production_vol": "production_volume",
    "production_volume": "production_volume",
    "sales_vol": "sales_volume",
    "sales_volume": "sales_volume",
    "inventory_vol": "inventory_volume",
    "inventory_volume": "inventory_volume",
    "investment_amount": "investment_amount",
    "carrying_value": "investment_amount",
    "ending_balance": "investment_amount",
    "opening_balance": "investment_amount",
    "investment_planned": "investment_amount_planned",
    "investment_amount_planned": "investment_amount_planned",
    "planned_investment": "investment_amount_planned",
    "committed_investment": "investment_amount_planned",
    "budget": "investment_amount_planned",
    "investment_reported": "investment_amount_reported",
    "investment_amount_reported": "investment_amount_reported",
    "current_investment": "investment_amount_reported",
    "period_addition": "investment_amount_reported",
    "investment_accum": "investment_amount_accumulated",
    "investment_amount_accumulated": "investment_amount_accumulated",
    "accumulated_investment": "investment_amount_accumulated",
    "cumulative_investment": "investment_amount_accumulated",
    "transfer_fixed": "transfer_to_fixed_assets",
    "transfer_to_fixed_assets": "transfer_to_fixed_assets",
    "utilization_rate": "capacity_utilization_rate",
    "capacity_utilization_rate": "capacity_utilization_rate",
    "shareholding_ratio": "shareholding_percentage",
    "shareholding_percentage": "shareholding_percentage",
    "project_progress": "project_progress",
    "progress": "project_progress",
    "investment_progress": "project_progress",
    "completion_rate": "project_progress",
    "capacity_status": "capacity_status",
    "status": "capacity_status",
    "commissioning_date": "commissioning_date",
    "funding_source": "funding_source",
    "ownership_type": "ownership_type",
}

_CAPACITY_PHYSICAL_CAP_FIELDS = frozenset({
    "capacity_value", "capacity_value_design", "capacity_value_actual", "capacity_under_construction",
})
_CAPACITY_PHYSICAL_VOL_FIELDS = frozenset({
    "production_volume", "sales_volume", "inventory_volume",
})
_CAPACITY_MONEY_ROW_FIELDS = frozenset({
    "investment_amount", "investment_amount_planned", "investment_amount_reported",
    "investment_amount_accumulated", "transfer_to_fixed_assets",
})
_CAPACITY_FLOW_ONLY_FIELDS = frozenset({
    "investment_amount_reported", "transfer_to_fixed_assets",
})
_CAPACITY_FLOW_OR_PROGRESS_FIELDS = frozenset({
    "investment_amount_planned",
    "investment_amount_reported",
    "investment_amount_accumulated",
    "transfer_to_fixed_assets",
    "project_progress",
})
_CAPACITY_RATIO_ROW_FIELDS = frozenset({
    "capacity_utilization_rate",
    "shareholding_percentage",
    "project_progress",
})


def _coerce_capacity_flow_period(pe: str, period_context: Mapping[str, Any]) -> tuple[str, str]:
    """Coerce an invalid ``POINT`` period on a capacity flow schedule to ``FY``/``YTD``/``Q``."""
    ctx_kind = _clean_text(period_context.get("report_period_kind")).upper()
    if ctx_kind in {"FY", "YTD", "Q"}:
        flow_pt = ctx_kind
    else:
        flow_pt = "FY" if pe.endswith("-12-31") else "YTD"
    if pe:
        months = 3 if flow_pt == "Q" else (6 if flow_pt == "YTD" else 12)
        flow_ps = _month_start_iso(pe, months)
    else:
        flow_ps = ""
    return flow_ps, flow_pt


def _capacity_numeric_vectors_match(vec_a: Mapping[str, Decimal], vec_b: Mapping[str, Decimal]) -> bool:
    """Return True when two rows share >= 2 identical non-zero numeric values with zero conflicts."""
    if len(vec_a) < 2 or len(vec_b) < 2:
        return False
    if vec_a == vec_b:
        return True
    shared = set(vec_a.keys()) & set(vec_b.keys())
    if len(shared) < 2:
        return False
    return all(vec_a[k] == vec_b[k] for k in shared)


_GENERIC_CAPACITY_ENTITY_SUFFIX_RE = re.compile(
    r"(?:厂房|廠房|生产基地|生產基地|制造基地|製造基地|基地|工厂|工廠|车间|車間|炼油厂|煉油廠|炼厂|煉廠|分公司|子公司|有限公司|公司|项目|項目|工程)$"
)


def _capacity_entity_names_similar(name_a: str, name_b: str, *, section: str = "") -> bool:
    """Return True when two entity names are likely glyph-garble variants of the same entity."""
    raw_a = _clean_text(name_a)
    raw_b = _clean_text(name_b)
    if not raw_a or not raw_b:
        return False
    if "::" in raw_a or "::" in raw_b:
        if ("::" in raw_a) != ("::" in raw_b):
            return False
        ba, _, pa = raw_a.partition("::")
        bb, _, pb = raw_b.partition("::")
        return (
            _capacity_entity_names_similar(ba, bb, section="plant_base_capacity")
            and _capacity_entity_names_similar(pa, pb, section="plant_base_capacity")
        )
    if raw_a.casefold() == raw_b.casefold():
        return True
    if _extract_entity_number_tokens(raw_a) != _extract_entity_number_tokens(raw_b):
        return False
    a, b = raw_a, raw_b
    sa = _GENERIC_CAPACITY_ENTITY_SUFFIX_RE.sub("", a).strip()
    sb = _GENERIC_CAPACITY_ENTITY_SUFFIX_RE.sub("", b).strip()
    if sa and sb:
        a, b = sa, sb
    if a.casefold() == b.casefold():
        return True
    sec_norm = str(section or "").strip().lower()
    if sec_norm == "plant_base_capacity":
        has_cjk = any("\u3400" <= ch <= "\u9fff" for ch in (a + b))
        if not has_cjk:
            if len(a) >= 6 and len(b) >= 6 and abs(len(a) - len(b)) <= 1:
                return SequenceMatcher(None, a.casefold(), b.casefold()).ratio() >= 0.88
            return False
        if len(a) == len(b) and len(a) >= 3:
            diff = sum(c1 != c2 for c1, c2 in zip(a, b))
            if (len(a) <= 4 and diff <= 1) or (len(a) >= 5 and diff <= 2 and diff * 2 <= len(a)):
                return True
        return abs(len(a) - len(b)) <= 1 and len(a) >= 4 and SequenceMatcher(None, a, b).ratio() >= 0.72
    if len(a) == len(b) and len(a) >= 3:
        diff = sum(c1 != c2 for c1, c2 in zip(a, b))
        if (len(a) <= 4 and diff <= 1) or (len(a) >= 5 and diff <= 2 and diff * 2 <= len(a)):
            return True
    return SequenceMatcher(None, a, b).ratio() >= 0.60


def _plant_entity_matches_split_fields(
    ent: str,
    raw_base_nm: str,
    raw_prod_nm: str,
    raw_prod_unstripped: str = "",
) -> bool:
    """Return True when ``ent`` is consistent with explicit ``(base_name, product)`` on ``plant_base_capacity``."""
    ent_c = clean_entity_name(ent, section="plant_base_capacity")
    if not ent_c:
        return True
    ent_p = _strip_capacity_production_heading(ent_c)
    b_cf = raw_base_nm.casefold()
    p_cf = raw_prod_nm.casefold()
    pu_clean = clean_entity_name(raw_prod_unstripped, section="plant_base_capacity")
    pu_cf = pu_clean.casefold()
    if ent_c.casefold() in {b_cf, p_cf, pu_cf} or ent_p.casefold() in {b_cf, p_cf, pu_cf}:
        return True
    if not (raw_base_nm and raw_prod_nm):
        return False
    ent_nums = _extract_entity_number_tokens(ent_c)
    base_nums = _extract_entity_number_tokens(raw_base_nm)
    prod_nums = _extract_entity_number_tokens(raw_prod_nm)
    if ent_nums not in {base_nums + prod_nums, prod_nums + base_nums}:
        return False
    allowed_compact = {
        _compact_alnum_cjk(f"{raw_base_nm} {raw_prod_nm}"),
        _compact_alnum_cjk(f"{raw_prod_nm} {raw_base_nm}"),
    }
    if pu_clean:
        allowed_compact.add(_compact_alnum_cjk(f"{raw_base_nm} {pu_clean}"))
        allowed_compact.add(_compact_alnum_cjk(f"{pu_clean} {raw_base_nm}"))
    return _compact_alnum_cjk(ent_c) in allowed_compact or _compact_alnum_cjk(ent_p) in allowed_compact


def _capacity_amount_unit_and_currency(currency_iso: str, raw_unit: str) -> tuple[str, str]:
    """Return ``(amount_unit, currency_unit)`` cleanly understood by ``capacity_graph.money``."""
    scale_tok, factor = _extract_scale_info(raw_unit)
    curr = currency_iso or _extract_iso_currency(raw_unit) or ""
    zh_curr = _ISO_TO_ZH_CURRENCY.get(curr, curr)
    if factor == 1:
        if curr == "CNY":
            return "元", "人民币"
        if zh_curr:
            return zh_curr, zh_curr
        return _strip_unit_banner_prefix(raw_unit), ""
    if curr == "CNY":
        zh_scale = {1_000: "千元", 10_000: "万元", 1_000_000: "百万元", 10_000_000: "千万元", 100_000_000: "亿元", 1_000_000_000: "十亿元"}
        return zh_scale.get(factor, f"{scale_tok} 人民币"), "人民币"
    if curr:
        en_scale = {1_000: "thousands", 10_000: "万", 1_000_000: "millions", 100_000_000: "亿", 1_000_000_000: "billions"}
        tok = en_scale.get(factor, scale_tok)
        if tok in {"万", "亿"} and zh_curr:
            return f"{tok}{zh_curr}", zh_curr
        return f"{curr} {tok}", zh_curr or curr
    return _strip_unit_banner_prefix(raw_unit), ""


def _resolve_capacity_location_path(record_type: str, table_role: str, has_movement: bool, period_type: str) -> tuple[str, str]:
    """Return ``(canonical_location_path, optional_funding_source_hint)`` matching ``capacity_graph._project_table_role``."""
    role = _clean_text(table_role).lower()
    base_role, _, prog = role.partition(":")
    funding_hint = _FUNDING_PROGRAM_LABEL.get(prog, "")

    if base_role in _CAPACITY_LOCATION_BY_ROLE:
        return _CAPACITY_LOCATION_BY_ROLE[base_role], funding_hint

    if record_type == "construction_project":
        if period_type == "POINT" and not has_movement:
            return _CAPACITY_LOCATION_BY_ROLE["cip_balance"], ""
        if has_movement:
            return _CAPACITY_LOCATION_BY_ROLE["cip_movement"], ""
        return _CAPACITY_LOCATION_BY_ROLE["cip_balance"], ""
    if record_type == "fundraising_project":
        return _CAPACITY_LOCATION_BY_ROLE["committed"], funding_hint
    return "经营情况讨论与分析 > 产能及产销量情况", ""


_GEO_DEST_EXACT_LABELS = frozenset({
    "中国市场", "国内市场", "境内市场", "境外市场", "海外市场", "国际市场",
    "出口", "出口市场", "出口销量", "内销", "外销",
    "domestic market", "export", "exports", "overseas market",
})
_GEO_DEST_PREFIX_RE = re.compile(
    r"^(?:中国市场|国内市场|境内市场|境外市场|海外市场|国际市场)",
)
_GEO_DEST_SUFFIX_RE = re.compile(
    r"(?:出口|出口销量|内销|外销)$",
)
_ADAPTER_TRAD_TO_SIMP = str.maketrans(
    "中國內場銷車氣電發產營業潤總額淨資變動增長減餘虧損屬於東經團聯網絡訊鐵廣華銀險證灣臺區亞歐際貿實創醫藥療機設備製統稱簡權匯豐寶鋼鋁銅達運輸郵儲農廠煉鈾礦兩萬億學會計師開關連務進數據體係專條線點賬預負債賃應費釋義辭彙稅類購賣買",
    "中国内场销车气电发产营业润总额净资变动增长减余亏损属于东经团联网络讯铁广华银险证湾台区亚欧际贸实创医药疗机设备制统称简权汇丰宝钢铝铜达运输邮储农厂炼铀矿两万亿学会计师开关连务进数据体系专条线点账预负债赁应费释义辞汇税类购买卖",
)


def _is_geographic_destination_product_split(entity_name: str) -> bool:
    """Return True when a ``product_capacity`` entity is a geographic/export market split rather than a product."""
    norm = _clean_text(entity_name).translate(_ADAPTER_TRAD_TO_SIMP).casefold()
    if not norm:
        return False
    compact = re.sub(r"\s+", "", norm)
    if norm in _GEO_DEST_EXACT_LABELS or compact in _GEO_DEST_EXACT_LABELS:
        return True
    if _GEO_DEST_PREFIX_RE.search(compact) or _GEO_DEST_SUFFIX_RE.search(compact):
        return True
    return False


_CAPACITY_PROD_OF_PREFIX_RE = re.compile(r"^(?:net|total|gross)\s+production\s+of\s+", re.I)
_CAPACITY_NET_PROD_INLINE_RE = re.compile(
    r"^(?:net|total|gross)\s+(.+?)\s+production(?=\s+(?:available|for|by|in)\b|$)(.*)$",
    re.I,
)


def _strip_capacity_production_heading(name: str) -> str:
    """Strip redundant leading 'Net/Total/Gross production of ...' phrasing from capacity product labels."""
    s = _clean_text(name)
    if not s:
        return ""
    s2 = _CAPACITY_PROD_OF_PREFIX_RE.sub("", s).strip()
    if s2 and s2 != s:
        return s2
    m = _CAPACITY_NET_PROD_INLINE_RE.match(s)
    if m:
        combined = re.sub(r"\s+", " ", f"{m.group(1).strip()} {m.group(2).strip()}").strip()
        if combined:
            return combined
    return s


_UNUTILIZED_PROCEEDS_HEADER_RE = re.compile(
    r"未动用|未動用|尚未动用|尚未動用|未使用|余下所得|餘下所得|未用结余|未用結餘|"
    r"\bunutili[sz]ed\b|\bunused\s+proceeds\b|\bremaining\s+(?:unutili[sz]ed|balance|proceeds)\b",
    re.I,
)
_PERIOD_UTILIZED_PROCEEDS_HEADER_RE = re.compile(
    r"本期投入|於報告期內動用|于报告期内动用|报告期内动用|報告期內動用|"
    r"於\s*20\d{2}\s*年(?:度)?內(?:已)?(?:動用|动用|使用)|"
    r"于\s*20\d{2}\s*年(?:度)?内(?:已)?(?:动用|使用)|"
    r"截至\s*20\d{2}\s*年\d+月\d+日止(?:六個?月|半年度|年度)(?:已)?(?:動用|动用|使用)|"
    r"\butili[sz]ed\s+during\s+(?:the\s+)?(?:reporting\s+period|year|six\s+months|20\d{2})\b",
    re.I,
)
_DEPLOY_DELIVERY_SNIPPET_RE = re.compile(
    r"\b(?:deploy(?:ed|ments?)|deliver(?:ed|ies)|ship(?:ped|ments?))\b|交付量|出货量|出貨量",
    re.I,
)
_PRODUCED_SNIPPET_RE = re.compile(r"\b(?:produc(?:ed|tion)|manufactur(?:ed|ing))\b|产量|產量|生产量|生產量", re.I)
_SUB_ROW_LABEL_TOTAL_RE = re.compile(r"^(?:total|sub-?total|合计|合計|小计|小計|总计|總計)\b", re.I)


def _extract_sub_row_qualifier_from_refs(
    fact: Mapping[str, Any],
    ref_map: Mapping[str, Mapping[str, Any]],
) -> str:
    """Recover a row/dimension sub-label (e.g. 'Equipment' / 'Services') from table EvidenceRefs."""
    ref_id = _clean_text(fact.get("_ref_id"))
    ref = ref_map.get(ref_id)
    if not isinstance(ref, Mapping):
        return ""
    # 1. Check same-table row label cell (col == 0 on same dom_id / page + row)
    r_row = ref.get("row")
    r_dom = _clean_text(ref.get("dom_id"))
    r_page = ref.get("page")
    r_tbl = r_dom.split("#")[0] if "#" in r_dom else _clean_text(fact.get("_table_id"))
    if isinstance(r_row, int) and r_row >= 0:
        cand_labels: list[tuple[int, str]] = []
        for other in ref_map.values():
            if other.get("row") != r_row:
                continue
            o_col = other.get("col")
            if not isinstance(o_col, int) or o_col > 1:
                continue
            if r_tbl:
                o_dom = _clean_text(other.get("dom_id"))
                if r_tbl not in o_dom and _clean_text(other.get("table_id")) != r_tbl:
                    continue
            elif r_page is not None and other.get("page") != r_page:
                continue
            txt = _clean_text(other.get("text"))
            if txt and _parse_number(txt) is None:
                cand_labels.append((o_col, txt))
        if cand_labels:
            cand_labels.sort(key=lambda pair: pair[0])
            lbl = cand_labels[0][1]
            if not _SUB_ROW_LABEL_TOTAL_RE.match(lbl):
                return lbl
    # 2. Check iXBRL concept/dimension local token (e.g. SalesRevenueGoodsNet / SalesRevenueServicesNet)
    ix = ref.get("ixbrl_meta")
    if isinstance(ix, Mapping):
        concept = _clean_text(ix.get("concept")).lower()
        if "goods" in concept or "equipment" in concept or "product" in concept:
            return "Equipment" if "equipment" in concept else "Products"
        if "service" in concept:
            return "Services"
    return ""


def _disambiguate_colliding_table_entities(
    calibrated: list[dict[str, Any]],
    ref_map: Mapping[str, Mapping[str, Any]],
) -> None:
    """Disambiguate colliding identical-entity rows in 2-level revenue/segment matrices using EvidenceRefs."""
    _target_secs = frozenset({"main_business_composition", "business_segments", "products_services"})
    buckets: dict[tuple[str, str, str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for f in calibrated:
        sec = f["_section"]
        if sec not in _target_secs:
            continue
        ent = f["_entity"]
        if not ent or is_filtered_negative_entity(ent, graph="", section=sec):
            continue
        key = (sec, ent.casefold(), f["_metric_low"], f["_period_start"], f["_period_end"], f["_period_type"])
        buckets[key].append(f)

    for group in buckets.values():
        if len(group) < 2:
            continue
        # Only trigger when multiple distinct numeric values collide on the exact same entity+metric+period
        distinct_vals = {
            _parse_number(item["_value"])
            for item in group
            if _parse_number(item["_value"]) is not None
        }
        if len(distinct_vals) < 2:
            continue
        qualifiers = [_extract_sub_row_qualifier_from_refs(item, ref_map) for item in group]
        if not any(qualifiers):
            continue
        # Preserve parent subtotal row (whose value equals the sum of the qualified sub-rows or has no/total label)
        for item, qual in zip(group, qualifiers):
            if not qual:
                continue
            q_low = qual.casefold()
            e_low = item["_entity"].casefold()
            if q_low == e_low or q_low in e_low:
                continue
            item["_entity"] = f"{item['_entity']} — {qual}"


_AVAILABLE_PROCEEDS_POOL_HEADER_RE = re.compile(
    r"\bavailable\b|可供使用|可供[动動]用|期初未[动動]用|brought\s+forward",
    re.I,
)
_PLANNED_PROCEEDS_HEADER_RE = re.compile(
    r"\b(?:planned|allocated|allocation|committed|commitment)\b|承诺|承諾|计划|計劃|拟定|擬定",
    re.I,
)
_PROCEEDS_ALLOCATION_PCT_HEADER_RE = re.compile(
    r"佔所得款項|占所得款项|佔募集資金|占募集资金|佔配售所得|占配售所得|"
    r"\bpercentage\s+of\s+(?:net\s+)?proceeds\b|%\s+of\s+(?:total\s+|net\s+)?proceeds|\ballocation\s*%",
    re.I,
)
_PROGRESS_HEADER_WORD_RE = re.compile(r"進度|进度|\bprogress\b", re.I)
_CAP_CN_COUNT_TRAD_TRANS = str.maketrans(
    "萬億戶個項隻筆張臺處條單間輛",
    "万亿户个项只笔张台处条单间辆",
)
_CAP_CN_COUNT_MAGNITUDES: dict[str, int] = {
    "万亿": 1_000_000_000_000,
    "亿": 100_000_000,
    "千万": 10_000_000,
    "百万": 1_000_000,
    "十万": 100_000,
    "万": 10_000,
    "千": 1_000,
}
_CAP_CN_SCALED_COUNT_RE = re.compile(
    r"^(万亿|亿|千万|百万|十万|万|千)(户|个|项|家|只|人|笔|张|台|套|件|座|处|条|名|次|单|间|艘|架|辆)(.*)$"
)
_CAP_FLOW_RATE_UNIT_RE = re.compile(
    r"(?:/\s*(?:d|day|yr|year|a|h|hr|mo|month|年|日|天|月|班)s?\b|\b(?:bpd|kbpd|mbpd|mmbpd|mbd|mmbd|mcfd|mmcfd|bcfd|mmbtu/d|boe/d|mboe/d)\b)",
    re.I,
)
_CAP_STATIC_STORAGE_UNIT_RE = re.compile(
    r"^(?:bcf|mcf|mmcf|tcf|bbls?|mbbls?|mmbbls?|mwh|gwh|kwh|亿立方米|万立方米|立方米|万桶|桶)$",
    re.I,
)
_CAP_ENERGY_SOURCE_BASES = frozenset({
    "wind", "solar", "coal", "natural gas", "hydro", "hydroelectric", "nuclear",
    "geothermal", "biomass", "oil", "gas", "battery", "battery storage", "energy storage",
})
_CAP_PSEUDO_PRODUCT_HEADER_RE = re.compile(
    r"^(?:facility\s+net\s+capacity|net\s+owned\s+capacity|owned\s+capacity|"
    r"installed\s+capacity|nameplate\s+capacity|operable\s+capacity|net\s+capacity)\b",
    re.I,
)
_CAPACITY_PROVED_RESERVES_RE = re.compile(
    r"(?:net\s+proved\s+reserves|proved\s+(?:developed|undeveloped)?\s*reserves|"
    r"oil\s+and\s+gas\s+reserves|mineral\s+reserves|standardized\s+measure)",
    re.I,
)
_CAPACITY_PRICE_COL_RE = re.compile(
    r"(?:\brealized\s+prices?\b|\baverage\s+(?:sales?\s+|realized\s+)?prices?\b|"
    r"\bselling\s+prices?\b|\$/\s*(?:bbl|mcf|boe|mmbtu|ton|tonne|gal|lb|oz|mwh|kwh))",
    re.I,
)
_CAPACITY_CURRENCY_VALUE_RE = re.compile(r"^\s*(?:US|C|CA|HK|A)?\s*[$€£¥￥]", re.I)
_CAP_MONETARY_ONLY_UNIT_RE = re.compile(
    r"^(?:人民币|人民幣|元|万元|萬元|百万元|百萬元|千万元|千萬|亿元|億元|万亿元|萬億|港元|港币|港幣|千港元|百万港元|美元|万美元|百万美元|usd|cny|rmb|hkd|eur|gbp)$",
    re.I,
)
_CAP_MARKET_SHARE_RE = re.compile(
    r"市占率|市场份额|市場份額|收入占比|收入佔比|\bmarket\s+share\b|\brevenue\s+share\b",
    re.I,
)
_CAP_OPENING_BAL_HDR_RE = re.compile(r"期初|年初|\bopening\b|\bbeginning\b", re.I)
_CAP_CLOSING_BAL_HDR_RE = re.compile(r"期末|年末|\bending\b|\bclosing\b", re.I)


def _scale_capacity_chinese_count_value_and_unit(
    num: Optional[Decimal],
    unit_raw: str,
    raw_value: Any,
) -> tuple[Optional[Decimal], str]:
    """Scale Chinese count-unit prefixes (e.g. ``千件`` -> ``*1000 件``, ``百萬件`` -> ``*1e6 件``) with double-scale guard."""
    clean_u = _strip_unit_banner_prefix(unit_raw)
    if not clean_u:
        return num, ""
    simp_u = clean_u.translate(_CAP_CN_COUNT_TRAD_TRANS)
    m = _CAP_CN_SCALED_COUNT_RE.match(simp_u)
    if not m or num is None:
        return num, clean_u
    mag = Decimal(_CAP_CN_COUNT_MAGNITUDES[m.group(1)])
    base_u = f"{m.group(2)}{m.group(3)}".strip()
    raw_num = _parse_number(raw_value)
    already_scaled = (
        raw_num is not None
        and raw_num != 0
        and abs(num - (raw_num * mag)) <= Decimal("0.01") * max(Decimal(1), abs(num))
    )
    scaled_num = num if already_scaled else (num * mag)
    return scaled_num, base_u


_CAP_TRAD_UNIT_TRANS = str.maketrans("億萬噸臺個雙輛條塊隻盞顆張╱／∕", "亿万吨台个双辆条块只盏颗张///")


def _normalize_capacity_unit_phrasing(unit: str) -> str:
    """Normalize Traditional Chinese physical unit characters while preserving verbatim English unit phrasing."""
    s = _clean_text(unit)
    if not s:
        return ""
    return s.translate(_CAP_TRAD_UNIT_TRANS)


def _is_capacity_flow_rate_unit(unit_s: str) -> bool:
    return bool(unit_s and _CAP_FLOW_RATE_UNIT_RE.search(unit_s))


def _is_capacity_static_storage_unit(unit_s: str) -> bool:
    u = _clean_text(unit_s)
    if not u or _is_capacity_flow_rate_unit(u):
        return False
    return bool(_CAP_STATIC_STORAGE_UNIT_RE.match(u))


def _build_capacity_json(
    calibrated_facts: Sequence[dict[str, Any]],
    request: SourceExtractionRequest,
    period_context: dict[str, Any],
    ref_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> dict[str, Any]:
    # Group facts into rows by (period_key, record_type, entity_key, effective_table_role)
    grouped: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    filing_end = _clean_text(request.report_period_end)[:10] or _clean_text(period_context.get("report_period_end"))[:10]
    refs = ref_map or {}

    pages_with_unutilized_banner: set[int] = set()
    pages_with_period_utilized_banner: set[int] = set()
    cells_by_page_row: dict[tuple[int, int], list[Mapping[str, Any]]] = defaultdict(list)
    cells_by_tkey_row: dict[tuple[str, int], list[Mapping[str, Any]]] = defaultdict(list)
    cells_by_tkey_col: dict[tuple[str, int], dict[int, list[str]]] = defaultdict(lambda: defaultdict(list))
    table_top_texts: dict[str, list[str]] = defaultdict(list)
    table_hdr_cells_by_row: dict[tuple[str, int], list[tuple[int, str]]] = defaultdict(list)
    table_col_hdr_texts: dict[tuple[int, str, int], list[str]] = defaultdict(list)
    page_hdr_join_texts: dict[int, list[str]] = defaultdict(list)
    _UTILIZED_COL_HDR_RE = re.compile(r"已動用|已动用|動用金額|动用金额|\butili[sz]ed\b", re.I)

    # Segment sequential PDF tables on the same page whenever row index resets (r_idx < prev_row)
    # so stacked tables on a single page (e.g., CIP summary + CIP balance + CIP movement) never collide.
    ref_tkey_by_id: dict[str, str] = {}
    _pdf_page_sub_idx: dict[int, int] = {}
    _pdf_page_prev_row: dict[int, int] = {}
    for rid_k, r_o in refs.items():
        if not isinstance(r_o, Mapping):
            continue
        dom = _clean_text(r_o.get("dom_id"))
        if "#" in dom:
            tk = dom.split("#", 1)[0]
        elif ":" in dom:
            tk = dom.split(":", 1)[0]
        else:
            tid = _clean_text(r_o.get("table_id"))
            if tid:
                tk = tid
            else:
                pg_v = r_o.get("page")
                r_v = r_o.get("row")
                if isinstance(pg_v, int) and pg_v > 0:
                    if isinstance(r_v, int) and r_v >= 0:
                        prev_r = _pdf_page_prev_row.get(pg_v)
                        sub_i = _pdf_page_sub_idx.get(pg_v, 0)
                        if prev_r is not None and r_v == 0 and prev_r >= 2:
                            sub_i += 1
                            _pdf_page_sub_idx[pg_v] = sub_i
                        _pdf_page_prev_row[pg_v] = r_v
                        tk = f"page_{pg_v}_t{sub_i}"
                    else:
                        tk = f"page_{pg_v}"
                else:
                    tk = ""
        ref_tkey_by_id[rid_k] = tk

    def _ref_table_key(r_o: Mapping[str, Any]) -> str:
        rid_v = _clean_text(r_o.get("ref_id"))
        if rid_v and rid_v in ref_tkey_by_id:
            return ref_tkey_by_id[rid_v]
        dom = _clean_text(r_o.get("dom_id"))
        if "#" in dom:
            return dom.split("#", 1)[0]
        if ":" in dom:
            return dom.split(":", 1)[0]
        tid = _clean_text(r_o.get("table_id"))
        if tid:
            return tid
        pg_v = r_o.get("page")
        if isinstance(pg_v, int) and pg_v > 0:
            return f"page_{pg_v}"
        return ""

    def _collect_pdf_col_header_blob(tkey_c: str, c_row_i: int, c_col_i: int) -> str:
        """Walk upward from ``c_row_i - 1`` in ``(tkey_c, c_col_i)`` to recover the contiguous
        non-numeric header band immediately above a table's data rows (works even when a table
        starts below introductory paragraphs at row >= 8)."""
        col_rows = cells_by_tkey_col.get((tkey_c, c_col_i))
        if not col_rows or c_row_i <= 0:
            return ""
        hdr_rows_collected: list[tuple[int, str]] = []
        in_hdr_band = False
        band_bottom_row: Optional[int] = None
        for r_scan in range(c_row_i - 1, -1, -1):
            txts = col_rows.get(r_scan)
            if not txts:
                if in_hdr_band and band_bottom_row is not None and (band_bottom_row - r_scan) > 5:
                    break
                continue
            joined_r = " ".join(txts).strip()
            if not joined_r:
                continue
            is_num_r = _parse_number(joined_r) is not None or bool(re.fullmatch(r"[-–—]+", joined_r))
            if is_num_r:
                if in_hdr_band:
                    break
                continue
            if len(joined_r) > 80:
                if in_hdr_band:
                    break
                continue
            if not in_hdr_band:
                in_hdr_band = True
                band_bottom_row = r_scan
            if band_bottom_row is not None and (band_bottom_row - r_scan) > 6:
                break
            hdr_rows_collected.append((r_scan, joined_r))
        hdr_rows_collected.sort(key=lambda pair: pair[0])
        return " ".join(t for _, t in hdr_rows_collected)

    for r_obj in refs.values():
        pg = r_obj.get("page")
        r_txt = str(r_obj.get("text") or "")
        r_idx = r_obj.get("row")
        c_idx = r_obj.get("col")
        tkey_r = _ref_table_key(r_obj)
        if tkey_r and isinstance(r_idx, int) and 0 <= r_idx <= 4 and r_txt.strip():
            table_top_texts[tkey_r].append(r_txt)
            if isinstance(c_idx, int) and c_idx >= 0:
                table_hdr_cells_by_row[(tkey_r, r_idx)].append((c_idx, _clean_text(r_txt)))
        if tkey_r and isinstance(r_idx, int) and r_idx >= 0:
            cells_by_tkey_row[(tkey_r, r_idx)].append(r_obj)
            if isinstance(c_idx, int) and c_idx >= 0 and r_txt.strip():
                cells_by_tkey_col[(tkey_r, c_idx)][r_idx].append(_clean_text(r_txt))
        if isinstance(pg, int) and pg > 0:
            if _UNUTILIZED_PROCEEDS_HEADER_RE.search(r_txt):
                pages_with_unutilized_banner.add(pg)
            if _PERIOD_UTILIZED_PROCEEDS_HEADER_RE.search(r_txt):
                pages_with_period_utilized_banner.add(pg)
            if r_txt.strip() and (r_idx is None or (isinstance(r_idx, int) and 0 <= r_idx <= 6)):
                page_hdr_join_texts[pg].append(_clean_text(r_txt))
                if tkey_r and isinstance(r_idx, int) and isinstance(c_idx, int) and c_idx >= 0:
                    table_col_hdr_texts[(pg, tkey_r, c_idx)].append(_clean_text(r_txt))
            if isinstance(r_idx, int) and r_idx >= 0:
                cells_by_page_row[(pg, r_idx)].append(r_obj)

    # Also detect multi-row period-utilized headers at any vertical row offset on a page
    for (tkey_c, col_c), r_map in cells_by_tkey_col.items():
        m_pg_t = re.match(r"^page_(\d+)", tkey_c)
        if not m_pg_t:
            continue
        pg_c = int(m_pg_t.group(1))
        sorted_rs = sorted(r_map.keys())
        non_num_run: list[str] = []
        last_r: Optional[int] = None
        for r_i in sorted_rs:
            txt_i = " ".join(r_map[r_i]).strip()
            if not txt_i or _parse_number(txt_i) is not None or len(txt_i) > 80:
                if non_num_run:
                    blob_c = re.sub(r"\s+", "", "".join(non_num_run))
                    if _PERIOD_UTILIZED_PROCEEDS_HEADER_RE.search(blob_c):
                        pages_with_period_utilized_banner.add(pg_c)
                    non_num_run = []
                last_r = None
                continue
            if last_r is not None and (r_i - last_r) > 2:
                blob_c = re.sub(r"\s+", "", "".join(non_num_run))
                if _PERIOD_UTILIZED_PROCEEDS_HEADER_RE.search(blob_c):
                    pages_with_period_utilized_banner.add(pg_c)
                non_num_run = []
            non_num_run.append(txt_i)
            last_r = r_i
        if non_num_run:
            blob_c = re.sub(r"\s+", "", "".join(non_num_run))
            if _PERIOD_UTILIZED_PROCEEDS_HEADER_RE.search(blob_c):
                pages_with_period_utilized_banner.add(pg_c)

    util_cols_by_pg_tkey: dict[tuple[int, str], set[int]] = defaultdict(set)
    for (pg_h, tkey_h, col_h), parts_h in table_col_hdr_texts.items():
        joined_col = "".join(parts_h)
        joined_col_sp = " ".join(parts_h)
        if _PERIOD_UTILIZED_PROCEEDS_HEADER_RE.search(joined_col) or _PERIOD_UTILIZED_PROCEEDS_HEADER_RE.search(joined_col_sp):
            pages_with_period_utilized_banner.add(pg_h)
        if (
            (_UTILIZED_COL_HDR_RE.search(joined_col) or _UTILIZED_COL_HDR_RE.search(joined_col_sp))
            and not _UNUTILIZED_PROCEEDS_HEADER_RE.search(joined_col)
            and not _UNUTILIZED_PROCEEDS_HEADER_RE.search(joined_col_sp)
        ):
            util_cols_by_pg_tkey[(pg_h, tkey_h)].add(col_h)
    for (pg_h, _tkey_h), u_cols in util_cols_by_pg_tkey.items():
        if len(u_cols) >= 2:
            pages_with_period_utilized_banner.add(pg_h)
    for pg_h, parts_p in page_hdr_join_texts.items():
        joined_p = re.sub(r"\s+", "", "".join(parts_p))
        if _PERIOD_UTILIZED_PROCEEDS_HEADER_RE.search(joined_p):
            pages_with_period_utilized_banner.add(pg_h)

    for hdr_list in table_hdr_cells_by_row.values():
        hdr_list.sort(key=lambda pair: pair[0])
    pending_verifications: list[dict[str, Any]] = []
    cip_stage_b_verifier: Optional[CipStageBVerifier] = (
        CipStageBVerifier(
            CipStageBContext(
                request=request,
                refs=refs,
                calibrated_facts=calibrated_facts,
                period_context=period_context,
                filing_end=filing_end,
                cells_by_tkey_row=cells_by_tkey_row,
                ref_table_key_fn=_ref_table_key,
                clean_text_fn=_clean_text,
                clean_entity_name_fn=clean_entity_name,
                parse_number_fn=_parse_number,
                resolve_fact_period_fields_fn=_resolve_fact_period_fields,
                format_compiler_period_fn=format_compiler_period,
                extract_scale_info_fn=_extract_scale_info,
                capacity_amount_unit_and_currency_fn=_capacity_amount_unit_and_currency,
                format_decimal_plain_fn=_format_decimal_plain,
                capacity_metric_map=_CAPACITY_METRIC_MAP,
                opening_hdr_re=_CAP_OPENING_BAL_HDR_RE,
                closing_hdr_re=_CAP_CLOSING_BAL_HDR_RE,
                trad_to_simp=_ADAPTER_TRAD_TO_SIMP,
            ),
            pending_verifications,
        )
        if is_cip_stage_b_enabled(request)
        else None
    )

    for seq_idx, f in enumerate(calibrated_facts):
        rec_type = f["_section"]
        if rec_type not in capacity_graph.RECORD_TYPES:
            continue
        ent = f["_entity"]
        if is_filtered_negative_entity(ent, graph="capacity", section=rec_type):
            continue
        if rec_type in {"product_capacity", "plant_base_capacity"} and _CAP_MACRO_INDUSTRY_RE.match(ent):
            continue
        if rec_type == "product_capacity" and _is_geographic_destination_product_split(ent):
            continue
        if rec_type == "plant_base_capacity":
            b_chk = clean_entity_name(
                f.get("base_name") or (ent.partition("::")[0] if "::" in ent else ent),
                section="plant_base_capacity",
            )
            if (
                is_filtered_negative_entity(b_chk, graph="capacity", section=rec_type)
                or _is_geographic_destination_product_split(b_chk)
                or _is_geographic_destination_product_split(ent)
                or _CAP_MACRO_INDUSTRY_RE.match(b_chk)
            ):
                continue
        val = f["_value"]
        if val is None or _clean_text(val) == "":
            continue

        row_field = _CAPACITY_METRIC_MAP.get(f["_metric_low"], f["_metric_low"])
        # Guard 1: Drop geological Proved Reserves facts, Realized-Price column misreads,
        # negative physical volumes, and monetary-unit physical capacity misreads
        if rec_type in {"product_capacity", "plant_base_capacity"} and (
            row_field in _CAPACITY_PHYSICAL_CAP_FIELDS or row_field in _CAPACITY_PHYSICAL_VOL_FIELDS
        ):
            phys_num_chk = _parse_number(val)
            if phys_num_chk is not None and phys_num_chk < 0:
                continue
            phys_u_chk = _strip_unit_banner_prefix(f.get("_unit") or "")
            if phys_u_chk and _CAP_MONETARY_ONLY_UNIT_RE.fullmatch(phys_u_chk):
                continue
            cap_ref = refs.get(f["_ref_id"])
            cap_ref_txt = _clean_text(cap_ref.get("text")) if isinstance(cap_ref, Mapping) else ""
            cap_tkey = _ref_table_key(cap_ref) if isinstance(cap_ref, Mapping) else _clean_text(f.get("_table_id"))
            top_blob = " ".join(table_top_texts.get(cap_tkey, ()))
            if top_blob and _CAPACITY_PROVED_RESERVES_RE.search(top_blob):
                continue
            if _CAPACITY_CURRENCY_VALUE_RE.match(cap_ref_txt) or _CAPACITY_CURRENCY_VALUE_RE.match(_clean_text(f.get("_raw_value"))):
                continue
            hdr_rid_c = _clean_text(f.get("header_ref_id"))
            hdr_c_txt = _clean_text((refs.get(hdr_rid_c) or {}).get("text")) if hdr_rid_c else ""
            col_band_hdrs: list[str] = []
            if hdr_c_txt:
                col_band_hdrs.append(hdr_c_txt)
            if isinstance(cap_ref, Mapping) and isinstance(cap_ref.get("col"), int) and cap_tkey:
                c_col_i = cap_ref["col"]
                c_row_i = cap_ref.get("row") if isinstance(cap_ref.get("row"), int) else 999
                for hr_i in range(0, min(5, c_row_i)):
                    band = table_hdr_cells_by_row.get((cap_tkey, hr_i)) or ()
                    nearest_txt = ""
                    for bc_i, bt_s in band:
                        if bc_i <= c_col_i:
                            # Never treat a giant merged stub-column body cell at col=0 as a column header for col>=1
                            if c_col_i > 0 and bc_i == 0 and len(bt_s) > 80:
                                continue
                            if len(bt_s) > 140:
                                continue
                            nearest_txt = bt_s
                        else:
                            break
                    if nearest_txt:
                        col_band_hdrs.append(nearest_txt)
            col_hdr_blob = " ".join(col_band_hdrs)
            if col_hdr_blob and _CAPACITY_PRICE_COL_RE.search(col_hdr_blob):
                continue
        # Guard 1b: Drop market-share / revenue-share ratios AND ungrounded non-percentage cells
        # mislabeled as capacity_utilization_rate (e.g., volume numbers on tables without % or utilization cues).
        if row_field == "capacity_utilization_rate":
            u_ref = refs.get(f["_ref_id"])
            u_hdr_id = _clean_text(f.get("header_ref_id"))
            u_parts = [
                _clean_text((refs.get(u_hdr_id) or {}).get("text")) if u_hdr_id else "",
                _clean_text(u_ref.get("text")) if isinstance(u_ref, Mapping) else "",
                _clean_text(f.get("column_header")),
                _clean_text(f.get("note")),
            ]
            if isinstance(u_ref, Mapping) and isinstance(u_ref.get("page"), int) and isinstance(u_ref.get("row"), int):
                for rc_o in cells_by_page_row.get((u_ref["page"], u_ref["row"]), ()):
                    u_parts.append(_clean_text(rc_o.get("text")))
            u_ctx = " ".join(p for p in u_parts if p)
            if u_ctx and _CAP_MARKET_SHARE_RE.search(u_ctx) and not re.search(r"利用率|開工率|开工率|\butili[sz]ation\b", u_ctx, re.I):
                continue
            raw_u_val = _clean_text(f.get("raw_value"))
            ref_u_txt = _clean_text(u_ref.get("text")) if isinstance(u_ref, Mapping) else ""
            ix_u_meta = u_ref.get("ixbrl_meta") if isinstance(u_ref, Mapping) and isinstance(u_ref.get("ixbrl_meta"), Mapping) else {}
            ix_u_unit = _clean_text(ix_u_meta.get("unit")).lower()
            has_pct_signal = ("%" in raw_u_val) or ("％" in raw_u_val) or ("%" in ref_u_txt) or ("％" in ref_u_txt) or (ix_u_unit in {"pure", "ratio", "percent"})
            if not has_pct_signal and isinstance(u_ref, Mapping):
                u_tkey = _ref_table_key(u_ref)
                u_page = u_ref.get("page")
                has_util_cue = bool(_UTILIZATION_SOURCE_CUE_RE.search(u_ctx))
                has_non_num_scope_ctx = False
                if not has_util_cue:
                    for r_any in refs.values():
                        if not isinstance(r_any, Mapping):
                            continue
                        same_scope = (
                            (u_tkey is not None and _ref_table_key(r_any) == u_tkey)
                            or (isinstance(u_page, int) and r_any.get("page") == u_page)
                        )
                        if not same_scope:
                            continue
                        r_any_txt = _clean_text(r_any.get("text"))
                        if r_any_txt and _parse_number(r_any_txt) is None:
                            has_non_num_scope_ctx = True
                        if r_any_txt and _UTILIZATION_SOURCE_CUE_RE.search(r_any_txt):
                            has_util_cue = True
                            break
                if not has_util_cue and (has_non_num_scope_ctx or bool(ix_u_unit)):
                    continue
        # Guard 1c: On PRC CIP pdf_cell tables, remap or drop opening-balance (期初余额) cells misread as investment_amount
        # (or run isolated Stage B cross-period anchoring & carrying-value verification when explicitly enabled).
        if rec_type == "construction_project" and row_field == "investment_amount":
            if cip_stage_b_verifier is not None:
                keep_cip, f, val = cip_stage_b_verifier.evaluate_investment_fact(f, val, ent)
                if not keep_cip:
                    continue
                norm_pe_b = _clean_text(f.get("_period_end"))
                norm_pt_b = _clean_text(f.get("_period_type"))
                norm_ps_b = _clean_text(f.get("_period_start"))
                if norm_pe_b and norm_pt_b and isinstance(period_context.get("periods"), list):
                    if not any(
                        (p_it.get("period_start") or "") == norm_ps_b
                        and p_it.get("period_end") == norm_pe_b
                        and p_it.get("period_type") == norm_pt_b
                        for p_it in period_context["periods"]
                    ):
                        period_context["periods"].append({
                            "period_start": norm_ps_b or None,
                            "period_end": norm_pe_b,
                            "period_type": norm_pt_b,
                            "period_months": None,
                            "period_weeks": None,
                            "fiscal_year_label": f"FY{norm_pe_b[:4]}" if norm_pt_b == "FY" else None,
                        })
            else:
                cip_ref = refs.get(f["_ref_id"])
                if (
                    isinstance(cip_ref, Mapping)
                    and _clean_text(cip_ref.get("kind")) == "pdf_cell"
                    and isinstance(cip_ref.get("page"), int)
                    and isinstance(cip_ref.get("row"), int)
                    and isinstance(cip_ref.get("col"), int)
                ):
                    c_pg, c_row, c_col = cip_ref["page"], cip_ref["row"], cip_ref["col"]
                    c_tkey = _ref_table_key(cip_ref)
                    c_hdr_parts: list[str] = []
                    for hr_i in range(0, min(4, c_row)):
                        band = table_hdr_cells_by_row.get((c_tkey, hr_i)) or ()
                        nearest_h = ""
                        for bc_i, bt_s in band:
                            if bc_i <= c_col:
                                nearest_h = bt_s
                            else:
                                break
                        if nearest_h:
                            c_hdr_parts.append(nearest_h)
                    c_hdr_blob = " ".join(c_hdr_parts)
                    if c_hdr_blob and _CAP_OPENING_BAL_HDR_RE.search(c_hdr_blob) and not _CAP_CLOSING_BAL_HDR_RE.search(c_hdr_blob):
                        closing_cols: list[int] = []
                        for hr_i in range(0, min(4, c_row)):
                            for bc_i, bt_s in table_hdr_cells_by_row.get((c_tkey, hr_i)) or ():
                                if _CAP_CLOSING_BAL_HDR_RE.search(bt_s):
                                    closing_cols.append(bc_i)
                        remapped_closing = False
                        if closing_cols:
                            row_cells = sorted(
                                cells_by_tkey_row.get((c_tkey, c_row), ()),
                                key=lambda o: int(o.get("col") or 0),
                            )
                            target_c = closing_cols[0]
                            cand_vals = [
                                o
                                for o in row_cells
                                if isinstance(o.get("col"), int)
                                and abs(o["col"] - target_c) <= 2
                                and _parse_number(o.get("text")) is not None
                            ]
                            if cand_vals:
                                # Prefer rightmost cell in the 期末余额 band (账面价值 / 期末余额)
                                chosen_c = cand_vals[-1]
                                val = _parse_number(chosen_c.get("text"))
                                f = {**f, "_value": val, "_raw_value": chosen_c.get("text"), "_ref_id": chosen_c.get("ref_id") or f["_ref_id"]}
                                remapped_closing = True
                        if not remapped_closing:
                            continue
        # Normalize customer deliveries/deployments mislabeled as production_volume using EvidenceRef snippet
        if rec_type == "product_capacity" and row_field == "production_volume":
            ref_obj = refs.get(f["_ref_id"])
            ref_txt = str(ref_obj.get("text") or "") if isinstance(ref_obj, Mapping) else ""
            if ref_txt and _DEPLOY_DELIVERY_SNIPPET_RE.search(ref_txt) and not _PRODUCED_SNIPPET_RE.search(ref_txt):
                row_field = "sales_volume"
        # Drop fundraising facts explicitly anchored to an unutilized/remaining proceeds header
        if rec_type == "fundraising_project" and row_field in {
            "investment_amount_accumulated",
            "investment_amount_reported",
            "investment_amount",
        }:
            hdr_rid = _clean_text(f.get("header_ref_id"))
            hdr_parts_u: list[str] = []
            if f.get("column_header"):
                hdr_parts_u.append(_clean_text(f.get("column_header")))
            if hdr_rid:
                ht_u = _clean_text((refs.get(hdr_rid) or {}).get("text"))
                if ht_u:
                    hdr_parts_u.append(ht_u)
            cell_ref_u = refs.get(f["_ref_id"])
            if (
                isinstance(cell_ref_u, Mapping)
                and _clean_text(cell_ref_u.get("kind")) == "pdf_cell"
                and isinstance(cell_ref_u.get("row"), int)
                and isinstance(cell_ref_u.get("col"), int)
            ):
                u_tkey = _ref_table_key(cell_ref_u)
                col_blob_u = _collect_pdf_col_header_blob(u_tkey, cell_ref_u["row"], cell_ref_u["col"])
                if col_blob_u:
                    hdr_parts_u.append(col_blob_u)
            hdr_txt = " ".join(p for p in hdr_parts_u if p)
            if hdr_txt and _UNUTILIZED_PROCEEDS_HEADER_RE.search(re.sub(r"\s+", "", hdr_txt)):
                continue
        # Drop fundraising investment_amount_planned when anchored to an "available / 可供使用" proceeds pool column
        if rec_type == "fundraising_project" and row_field == "investment_amount_planned":
            hdr_rid = _clean_text(f.get("header_ref_id"))
            hdr_parts: list[str] = []
            if hdr_rid:
                ht = _clean_text((refs.get(hdr_rid) or {}).get("text"))
                if ht:
                    hdr_parts.append(ht)
            cell_ref = refs.get(f["_ref_id"])
            if (
                isinstance(cell_ref, Mapping)
                and _clean_text(cell_ref.get("kind")) == "pdf_cell"
                and isinstance(cell_ref.get("page"), int)
                and isinstance(cell_ref.get("row"), int)
                and isinstance(cell_ref.get("col"), int)
            ):
                c_pg, c_row, c_col = cell_ref["page"], cell_ref["row"], cell_ref["col"]
                for hdr_r in range(0, min(3, c_row)):
                    for c_obj in cells_by_page_row.get((c_pg, hdr_r), ()):
                        if c_obj.get("col") == c_col:
                            ct = _clean_text(c_obj.get("text"))
                            if ct:
                                hdr_parts.append(ct)
            hdr_ctx = " ".join(hdr_parts)
            if (
                hdr_ctx
                and _AVAILABLE_PROCEEDS_POOL_HEADER_RE.search(hdr_ctx)
                and not _PLANNED_PROCEEDS_HEADER_RE.search(hdr_ctx)
            ):
                continue
        # Drop fundraising project_progress when anchored to an allocation-share-% column (e.g. 佔所得款項淨額之百分比)
        if rec_type == "fundraising_project" and row_field == "project_progress":
            hdr_rid = _clean_text(f.get("header_ref_id"))
            hdr_parts_p: list[str] = []
            if hdr_rid:
                ht_p = _clean_text((refs.get(hdr_rid) or {}).get("text"))
                if ht_p:
                    hdr_parts_p.append(ht_p)
            cell_ref_p = refs.get(f["_ref_id"])
            if (
                isinstance(cell_ref_p, Mapping)
                and _clean_text(cell_ref_p.get("kind")) == "pdf_cell"
                and isinstance(cell_ref_p.get("page"), int)
                and isinstance(cell_ref_p.get("row"), int)
                and isinstance(cell_ref_p.get("col"), int)
            ):
                c_pg_p, c_row_p, c_col_p = cell_ref_p["page"], cell_ref_p["row"], cell_ref_p["col"]
                for hdr_r in range(0, min(7, c_row_p)):
                    for c_obj in cells_by_page_row.get((c_pg_p, hdr_r), ()):
                        if c_obj.get("col") == c_col_p:
                            ct_p = _clean_text(c_obj.get("text"))
                            if ct_p:
                                hdr_parts_p.append(ct_p)
            hdr_ctx_p = " ".join(hdr_parts_p)
            if (
                hdr_ctx_p
                and _PROCEEDS_ALLOCATION_PCT_HEADER_RE.search(hdr_ctx_p)
                and not _PROGRESS_HEADER_WORD_RE.search(hdr_ctx_p)
            ):
                continue
        remapped_from_inv_amt = False
        if rec_type == "fundraising_project" and row_field == "investment_amount":
            row_field = "investment_amount_accumulated"
            remapped_from_inv_amt = True

        ps, pe, pt = f["_period_start"], f["_period_end"], f["_period_type"]
        t_role = f["_table_role"].lower()
        base_t_role = t_role.partition(":")[0]
        f_prog = _clean_text(f.get("funding_program") or "").lower()
        if rec_type == "fundraising_project" and f_prog in _FUNDING_PROGRAM_LABEL and ":" not in t_role:
            t_role = f"{t_role or 'committed'}:{f_prog}"
            base_t_role = t_role.partition(":")[0]

        # Strict Flow-Schedule Period Coercion:
        # POINT is permitted strictly for construction_project with table_role == "cip_balance"
        # and no flow/progress fields; all other schedules coerce POINT -> FY/YTD.
        # Cumulative RANGE dates ending on the filing's report_period_end on fundraising_project
        # or non-cip_balance construction_project also coerce to the filing's flow period.
        if rec_type == "construction_project":
            if base_t_role == "cip_balance" and row_field not in _CAPACITY_FLOW_OR_PROGRESS_FIELDS:
                pt = "POINT"
                ps = ""
            elif pt == "POINT" and (
                base_t_role != "cip_balance" or row_field in _CAPACITY_FLOW_OR_PROGRESS_FIELDS
            ):
                if row_field in _CAPACITY_FLOW_OR_PROGRESS_FIELDS and base_t_role in {"", "cip_balance"}:
                    t_role = "cip_movement"
                ps, pt = _coerce_capacity_flow_period(pe, period_context)
            elif pt == "RANGE" and base_t_role != "cip_balance" and filing_end and pe == filing_end:
                ps, pt = _coerce_capacity_flow_period(pe, period_context)
        elif rec_type == "fundraising_project":
            if pt == "POINT" or (pt == "RANGE" and filing_end and pe == filing_end):
                ps, pt = _coerce_capacity_flow_period(pe, period_context)
        elif pt == "POINT":
            ps, pt = _coerce_capacity_flow_period(pe, period_context)

        p_str = format_compiler_period(ps, pe, pt, str(f.get("period") or ""))
        if not p_str:
            continue

        # Normalize plant_base_capacity / product_capacity entity key
        cap_item_prio = 0
        if rec_type == "plant_base_capacity":
            raw_base_nm = clean_entity_name(f.get("base_name") or "", section="plant_base_capacity")
            raw_prod_src = f.get("product") or f.get("product_name") or ""
            raw_prod_nm = _strip_capacity_production_heading(
                clean_entity_name(raw_prod_src, section="plant_base_capacity")
            )
            if "::" in ent:
                b_part, _, p_part = ent.partition("::")
                ent_base_nm = clean_entity_name(b_part, section="plant_base_capacity")
                ent_prod_nm = _strip_capacity_production_heading(
                    clean_entity_name(p_part, section="plant_base_capacity")
                )
                if (
                    (raw_base_nm and ent_base_nm and raw_base_nm.casefold() != ent_base_nm.casefold())
                    or (raw_prod_nm and ent_prod_nm and raw_prod_nm.casefold() != ent_prod_nm.casefold())
                ):
                    pending_verifications.append({
                        "reason": "explicit_vs_composite_facility_conflict",
                        "section": rec_type,
                        "entity": ent,
                        "base_name": raw_base_nm,
                        "product": raw_prod_nm,
                        "ref_id": f.get("_ref_id"),
                    })
                    continue
                base_nm = raw_base_nm or ent_base_nm
                prod_nm = raw_prod_nm or ent_prod_nm
            else:
                if (
                    raw_base_nm
                    and ent
                    and not _plant_entity_matches_split_fields(ent, raw_base_nm, raw_prod_nm, str(raw_prod_src))
                ):
                    pending_verifications.append({
                        "reason": "explicit_vs_entity_facility_conflict",
                        "section": rec_type,
                        "entity": ent,
                        "base_name": raw_base_nm,
                        "product": raw_prod_nm,
                        "ref_id": f.get("_ref_id"),
                    })
                    continue
                base_nm = raw_base_nm or ent
                prod_nm = raw_prod_nm
            # Energy-source summary tables (e.g., Wind::Net Owned Capacity / Wind::Facility Net Capacity)
            # belong in product_capacity keyed by the fuel/energy source, preferring Net Owned Capacity.
            if (
                base_nm
                and prod_nm
                and base_nm.casefold() in _CAP_ENERGY_SOURCE_BASES
                and _CAP_PSEUDO_PRODUCT_HEADER_RE.match(prod_nm)
            ):
                rec_type = "product_capacity"
                ent_key = base_nm
                cap_item_prio = 2 if "owned" in prod_nm.casefold() else 1
                if row_field == "capacity_value":
                    row_field = "capacity_value_design"
            else:
                ent_key = f"{base_nm}::{prod_nm}" if (base_nm and prod_nm) else (base_nm or prod_nm or ent)
        elif rec_type == "product_capacity":
            ent_key = _strip_capacity_production_heading(ent)
        else:
            ent_key = ent

        grouped[(p_str, rec_type, ent_key, t_role)].append({
            **f,
            "_seq_idx": seq_idx,
            "_cap_field": row_field,
            "_cap_prio": cap_item_prio,
            "_remapped_from_inv_amt": remapped_from_inv_amt,
            "_adj_ps": ps,
            "_adj_pe": pe,
            "_adj_pt": pt,
        })

    built_entries: list[dict[str, Any]] = []
    for (p_str, rec_type, ent_key, t_role), items in grouped.items():
        first = items[0]
        ps, pe, pt = first["_adj_ps"], first["_adj_pe"], first["_adj_pt"]

        row: dict[str, Any] = {
            "record_type": rec_type,
            "source": "table",
            "period_start": ps or None,
            "period_end": pe or None,
            "period_type": pt or None,
        }
        if pe and _ISO_DATE_RE.match(pe):
            row["info_as_of_date"] = pe

        if rec_type == "product_capacity":
            row["product"] = ent_key
        elif rec_type == "plant_base_capacity":
            if "::" in ent_key:
                b_part, _, p_part = ent_key.partition("::")
                row["base_name"] = b_part
                row["product"] = p_part
            else:
                row["base_name"] = ent_key
                prod_hint = _strip_capacity_production_heading(
                    clean_entity_name(
                        first.get("product") or first.get("product_name") or "",
                        section="plant_base_capacity",
                    )
                )
                if prod_hint and prod_hint != ent_key:
                    row["product"] = prod_hint
        else:
            row["project_name"] = ent_key
            for opt_k, src_k in (("product", "product"), ("base_name", "base_name")):
                opt_sec = "plant_base_capacity" if opt_k == "base_name" else rec_type
                opt_v = clean_entity_name(first.get(src_k) or "", section=opt_sec)
                if opt_v and opt_v != ent_key and not is_filtered_negative_entity(opt_v, graph="capacity", section=rec_type):
                    row[opt_k] = opt_v

        has_direct_accum = any(
            it["_cap_field"] == "investment_amount_accumulated" and not it.get("_remapped_from_inv_amt")
            for it in items
        )
        withheld_cip_inv_conflict = False
        chosen_cip_mov_end_id: Optional[int] = None
        if cip_stage_b_verifier is not None and rec_type == "construction_project":
            withheld_cip_inv_conflict, chosen_cip_mov_end_id = cip_stage_b_verifier.resolve_group_investment_conflicts(
                rec_type=rec_type,
                t_role=t_role,
                ent_key=ent_key,
                pe=pe,
                items=items,
            )
        money_units_seen: list[tuple[str, str, str, Any]] = []  # (field, amt_unit, curr_unit, val)
        num_vec: dict[str, Decimal] = {}
        has_movement = False
        primary_ref_id = ""
        primary_page: Optional[int] = None
        has_vision_override = False
        seq_last = -1

        cap_field_prio: dict[str, int] = {}
        vol_field_ref: dict[str, str] = {}
        cap_unit_is_flow = False
        prog_min_col: Optional[int] = None
        for idx_it, it in enumerate(items):
            fld = it["_cap_field"]
            if fld == "investment_amount":
                if withheld_cip_inv_conflict:
                    continue
                if chosen_cip_mov_end_id is not None and idx_it != chosen_cip_mov_end_id:
                    continue
            val = it["_value"]
            if it["_seq_idx"] > seq_last:
                seq_last = it["_seq_idx"]
            if it.get("_vision_override"):
                has_vision_override = True
            if not primary_ref_id and it["_ref_id"]:
                primary_ref_id = it["_ref_id"]
                primary_page = it["_page"]
            elif primary_page is None and it["_page"] is not None:
                primary_page = it["_page"]

            if fld in _CAPACITY_PHYSICAL_CAP_FIELDS:
                num = _parse_number(val)
                scaled_num, clean_u = _scale_capacity_chinese_count_value_and_unit(num, it["_unit"], it.get("_raw_value"))
                clean_u = _normalize_capacity_unit_phrasing(clean_u)
                is_flow_u = _is_capacity_flow_rate_unit(clean_u)
                is_storage_u = _is_capacity_static_storage_unit(clean_u)
                item_prio = int(it.get("_cap_prio") or 0)
                if fld in row:
                    # Never let static storage (e.g. 76 Bcf) overwrite throughput/flow-rate capacity (e.g. 14.56 Bcf/d),
                    # and never let lower-priority Facility Net Capacity overwrite Net Owned Capacity.
                    if cap_unit_is_flow and is_storage_u:
                        continue
                    if cap_field_prio.get(fld, 0) > item_prio:
                        continue
                row[fld] = _format_decimal_plain(scaled_num) if scaled_num is not None else _clean_text(val)
                cap_field_prio[fld] = max(cap_field_prio.get(fld, 0), item_prio)
                if scaled_num is not None and scaled_num != 0:
                    num_vec[fld] = scaled_num.normalize()
                if clean_u and (not row.get("capacity_unit") or (is_flow_u and not cap_unit_is_flow)):
                    row["capacity_unit"] = clean_u
                    if is_flow_u:
                        cap_unit_is_flow = True
            elif fld in _CAPACITY_PHYSICAL_VOL_FIELDS:
                num = _parse_number(val)
                scaled_num, clean_u = _scale_capacity_chinese_count_value_and_unit(num, it["_unit"], it.get("_raw_value"))
                clean_u = _normalize_capacity_unit_phrasing(clean_u)
                # Structural guard: never overwrite an already-populated physical volume with a secondary
                # unit conversion from the same source ref or conflicting unit.
                if fld in row and row.get("production_unit"):
                    if (clean_u and clean_u != row["production_unit"]) or (
                        it.get("_ref_id") and vol_field_ref.get(fld) == it.get("_ref_id")
                    ):
                        continue
                row[fld] = _format_decimal_plain(scaled_num) if scaled_num is not None else _clean_text(val)
                if it.get("_ref_id"):
                    vol_field_ref[fld] = it["_ref_id"]
                if scaled_num is not None and scaled_num != 0:
                    num_vec[fld] = scaled_num.normalize()
                if clean_u and not row.get("production_unit"):
                    row["production_unit"] = clean_u
            elif fld in _CAPACITY_MONEY_ROW_FIELDS:
                if rec_type == "fundraising_project" and it.get("_remapped_from_inv_amt") and has_direct_accum:
                    continue
                if rec_type == "construction_project" and t_role == "cip_movement" and fld == "investment_amount_accumulated":
                    continue
                if fld in {"investment_amount_planned", "investment_amount_reported", "investment_amount_accumulated", "transfer_to_fixed_assets"}:
                    has_movement = True
                _, raw_scale = _extract_scale_info(it["_unit"])
                num = _parse_number(val)
                if raw_scale == 1_000_000_000_000 and num is not None:
                    curr_iso = it["_currency"] or _extract_iso_currency(it["_unit"]) or ""
                    if curr_iso == "CNY" or not curr_iso:
                        amt_u, cur_u = "亿元", "人民币"
                        val_s = _format_decimal_plain(num * Decimal("10000"))
                    else:
                        zh_c = _ISO_TO_ZH_CURRENCY.get(curr_iso, curr_iso)
                        amt_u, cur_u = f"{curr_iso} millions", zh_c or curr_iso
                        val_s = _format_decimal_plain(num * Decimal("1000000"))
                    money_units_seen.append((fld, amt_u, cur_u, val_s))
                    if num != 0:
                        num_vec[fld] = (num * Decimal("1000000000000")).normalize()
                else:
                    amt_u, cur_u = _capacity_amount_unit_and_currency(it["_currency"], it["_unit"])
                    val_s = _format_decimal_plain(num) if num is not None else _clean_text(val)
                    money_units_seen.append((fld, amt_u, cur_u, val_s))
                    if num is not None and num != 0:
                        _, u_scale = _extract_scale_info(amt_u)
                        num_vec[fld] = (num * Decimal(u_scale)).normalize()
            elif fld in {"capacity_utilization_rate", "shareholding_percentage"}:
                pct = _format_percent_value(val, it["_unit"])
                if pct:
                    row[fld] = pct
                    p_num = _parse_number(pct)
                    if p_num is not None and p_num != 0:
                        num_vec[fld] = p_num.normalize()
            elif fld == "project_progress":
                has_movement = True
                pct = _format_percent_value(val, it["_unit"])
                if pct:
                    pr_col_i: Optional[int] = None
                    if rec_type == "construction_project" and t_role == "cip_movement" and it.get("_ref_id"):
                        pr_ref_o = refs.get(it["_ref_id"])
                        if (
                            isinstance(pr_ref_o, Mapping)
                            and _clean_text(pr_ref_o.get("kind")) == "pdf_cell"
                            and isinstance(pr_ref_o.get("col"), int)
                        ):
                            pr_col_i = pr_ref_o["col"]
                    if pr_col_i is not None and prog_min_col is not None and pr_col_i > prog_min_col:
                        continue
                    if pr_col_i is not None and (prog_min_col is None or pr_col_i < prog_min_col):
                        prog_min_col = pr_col_i
                    row["project_progress"] = pct
                    p_num = _parse_number(pct)
                    if p_num is not None and p_num != 0:
                        num_vec[fld] = p_num.normalize()
            elif fld in {"capacity_status", "commissioning_date", "funding_source", "ownership_type", "base_name_location"}:
                row[fld] = _clean_text(val)

            # Copy auxiliary metadata fields if attached on the fact object
            for aux_k in ("funding_source", "ownership_type", "base_name_location"):
                if it.get(aux_k) and not row.get(aux_k):
                    row[aux_k] = _clean_text(it[aux_k])

        if money_units_seen:
            # CSRC Statutory Row-Arithmetic Reconciliation ((2) / (1) = (3)):
            # On fundraising_project schedules printing both 募集资金承诺投资总额 and 调整后投资总额(1),
            # if accum / planned disagrees with project_progress by >3pp while an adjacent numeric
            # cell on the exact same PDF/HTML table row reconciles within <=0.5pp, select that cell.
            if (
                rec_type == "fundraising_project"
                and "investment_amount_planned" in num_vec
                and "investment_amount_accumulated" in num_vec
                and "project_progress" in num_vec
            ):
                p_dec = num_vec["investment_amount_planned"]
                a_dec = num_vec["investment_amount_accumulated"]
                prog_ratio = num_vec["project_progress"] / Decimal("100")
                if p_dec > 0 and a_dec > 0 and prog_ratio > 0 and abs((a_dec / p_dec) - prog_ratio) > Decimal("0.03"):
                    planned_it = next(
                        (x for x in items if x["_cap_field"] == "investment_amount_planned" and x.get("_ref_id")),
                        None,
                    )
                    p_ref = refs.get(planned_it["_ref_id"]) if planned_it else None
                    if isinstance(p_ref, Mapping) and isinstance(p_ref.get("page"), int) and isinstance(p_ref.get("row"), int):
                        p_amt_u = next((u for fld, u, _c, _v in money_units_seen if fld == "investment_amount_planned"), "")
                        _, u_scale = _extract_scale_info(p_amt_u)
                        best_cand: Optional[tuple[Decimal, Decimal, Decimal]] = None
                        for cell in cells_by_page_row.get((p_ref["page"], p_ref["row"]), ()):
                            c_txt = _clean_text(cell.get("text"))
                            if not c_txt or "%" in c_txt or "％" in c_txt:
                                continue
                            c_num = _parse_number(c_txt)
                            if c_num is None or c_num <= 0:
                                continue
                            c_scaled = (c_num * Decimal(u_scale)).normalize()
                            if c_scaled == a_dec:
                                continue
                            diff = abs((a_dec / c_scaled) - prog_ratio)
                            if diff <= Decimal("0.005") and (best_cand is None or diff < best_cand[0]):
                                best_cand = (diff, c_num, c_scaled)
                        if best_cand is not None:
                            _, repl_num, repl_scaled = best_cand
                            repl_s = _format_decimal_plain(repl_num)
                            money_units_seen = [
                                (fld, u, c, repl_s if fld == "investment_amount_planned" else vs)
                                for fld, u, c, vs in money_units_seen
                            ]
                            num_vec["investment_amount_planned"] = repl_scaled

            # CSRC CIP Movement Row-Arithmetic Reconciliation (累计投入 / 预算数 = 工程累计投入占预算比例)
            # AND right-side interest-capitalization-rate (`本期利息资本化率`, 1%–5%) guard:
            if (
                rec_type == "construction_project"
                and "investment_amount_planned" in num_vec
                and ("investment_amount_accumulated" in num_vec or "investment_amount" in num_vec)
                and "project_progress" in num_vec
            ):
                p_dec = num_vec["investment_amount_planned"]
                inv_dec = num_vec.get("investment_amount_accumulated") or num_vec.get("investment_amount")
                xfer_dec = num_vec.get("transfer_to_fixed_assets") or Decimal(0)
                prog_ratio = num_vec["project_progress"] / Decimal("100")
                if p_dec > 0 and inv_dec and inv_dec > 0 and abs((inv_dec / p_dec) - prog_ratio) > Decimal("0.05"):
                    prog_it = next(
                        (x for x in items if x["_cap_field"] == "project_progress" and x.get("_ref_id")),
                        None,
                    )
                    pr_ref = refs.get(prog_it["_ref_id"]) if prog_it else None
                    is_bogus_cap_rate = bool(
                        t_role == "cip_movement"
                        and (inv_dec / p_dec) >= Decimal("0.25")
                        and prog_ratio < Decimal("0.06")
                    )
                    replaced_prog = False
                    if isinstance(pr_ref, Mapping) and isinstance(pr_ref.get("page"), int) and isinstance(pr_ref.get("row"), int):
                        target_ratio = inv_dec / p_dec
                        best_pct: Optional[tuple[Decimal, Decimal]] = None
                        for cell in cells_by_page_row.get((pr_ref["page"], pr_ref["row"]), ()):
                            c_txt = _clean_text(cell.get("text"))
                            if not c_txt or ("%" not in c_txt and "％" not in c_txt):
                                continue
                            c_num = _parse_number(c_txt)
                            if c_num is None or c_num <= 0:
                                continue
                            diff = abs(target_ratio - (c_num / Decimal("100")))
                            if diff <= Decimal("0.005") and (best_pct is None or diff < best_pct[0]):
                                best_pct = (diff, c_num)
                        if best_pct is None and is_bogus_cap_rate:
                            # When `本期利息资本化率` (<6%) was misread as `project_progress` while
                            # ending CIP alone is >=25% of budget, search same-row % cells matching
                            # (ending + transfer_to_fixed_assets) / planned within +-15pp.
                            approx_ratio = (inv_dec + xfer_dec) / p_dec
                            for cell in cells_by_page_row.get((pr_ref["page"], pr_ref["row"]), ()):
                                c_txt = _clean_text(cell.get("text"))
                                if not c_txt or ("%" not in c_txt and "％" not in c_txt):
                                    continue
                                c_num = _parse_number(c_txt)
                                if c_num is None or c_num < Decimal("20") or c_num > Decimal("200"):
                                    continue
                                diff = abs(approx_ratio - (c_num / Decimal("100")))
                                if diff <= Decimal("0.15") and (best_pct is None or diff < best_pct[0]):
                                    best_pct = (diff, c_num)
                        if best_pct is not None:
                            _, repl_pct = best_pct
                            row["project_progress"] = f"{_format_decimal_plain(repl_pct)}%"
                            num_vec["project_progress"] = repl_pct.normalize()
                            replaced_prog = True
                    if is_bogus_cap_rate and not replaced_prog:
                        row.pop("project_progress", None)
                        num_vec.pop("project_progress", None)

            # CSRC CIP Movement `期末余额` Percentage-Shift Reconciliation:
            # On multi-column PRC CAS `重要在建工程项目本期变动情况` tables, if the cell anchored as
            # `investment_amount` (期末余额) actually landed on the adjacent `工程累计投入占预算比例` (%)
            # column (matching `project_progress` or <1,000 against >=10M planned budget), recover
            # the true `期末余额` from same-row numeric `pdf_cell`s to its left.
            _recovered_end_col: Optional[int] = None
            if (
                rec_type == "construction_project"
                and t_role == "cip_movement"
                and "investment_amount" in num_vec
            ):
                end_it_shift = next((x for x in items if x["_cap_field"] == "investment_amount" and x.get("_ref_id")), None)
                e_ref_shift = refs.get(end_it_shift["_ref_id"]) if end_it_shift else None
                if (
                    isinstance(e_ref_shift, Mapping)
                    and _clean_text(e_ref_shift.get("kind")) == "pdf_cell"
                    and isinstance(e_ref_shift.get("page"), int)
                    and isinstance(e_ref_shift.get("row"), int)
                    and isinstance(e_ref_shift.get("col"), int)
                ):
                    raw_e_num = _parse_number(e_ref_shift.get("text"))
                    prog_dec_s = num_vec.get("project_progress")
                    planned_dec_s = num_vec.get("investment_amount_planned")
                    end_dec_s = num_vec["investment_amount"]
                    is_pct_shifted_end = (
                        (prog_dec_s is not None and raw_e_num is not None and abs(raw_e_num - prog_dec_s) <= Decimal("0.01"))
                        or (planned_dec_s is not None and planned_dec_s >= Decimal("10000000") and end_dec_s < Decimal("1000"))
                    )
                    if is_pct_shifted_end:
                        end_amt_u_s = next((u for fld, u, _c, _v in money_units_seen if fld == "investment_amount"), "")
                        _, end_u_scale_s = _extract_scale_info(end_amt_u_s)
                        left_end_cands: list[tuple[int, Decimal, Decimal]] = []
                        for cell in sorted(
                            cells_by_page_row.get((e_ref_shift["page"], e_ref_shift["row"]), ()),
                            key=lambda c: int(c.get("col") or 0),
                        ):
                            c_col = cell.get("col")
                            if not isinstance(c_col, int) or c_col >= e_ref_shift["col"]:
                                continue
                            c_txt = _clean_text(cell.get("text"))
                            if not c_txt or "%" in c_txt or "％" in c_txt:
                                continue
                            c_num = _parse_number(c_txt)
                            if c_num is None or c_num < 0:
                                continue
                            c_scaled = (c_num * Decimal(end_u_scale_s)).normalize()
                            if (
                                planned_dec_s is not None
                                and not left_end_cands
                                and abs(c_scaled - planned_dec_s) <= Decimal("0.001") * max(abs(planned_dec_s), Decimal(1))
                            ):
                                continue
                            left_end_cands.append((c_col, c_num, c_scaled))
                        chosen_end: Optional[tuple[int, Decimal, Decimal]] = None
                        n_lec = len(left_end_cands)
                        # Prefer the rightmost cell satisfying open + add - ded == c_end
                        for i_end in range(n_lec - 1, -1, -1):
                            ec_col, ec_num, ec_s = left_end_cands[i_end]
                            if ec_s <= 0:
                                continue
                            tol_ec = max(Decimal("0.001") * abs(ec_s), Decimal("1"))
                            matched_arith = False
                            for i_open in range(i_end):
                                open_s = left_end_cands[i_open][2]
                                for i_add in range(i_open + 1, i_end):
                                    add_s = left_end_cands[i_add][2]
                                    between = [left_end_cands[k][2] for k in range(i_add + 1, i_end)]
                                    deds: list[Decimal] = [Decimal(0), *between]
                                    if len(between) >= 2:
                                        deds.append(sum(between, Decimal(0)))
                                    if any(abs((open_s + add_s - d) - ec_s) <= tol_ec for d in deds):
                                        matched_arith = True
                                        break
                                if matched_arith:
                                    break
                            if matched_arith:
                                chosen_end = (ec_col, ec_num, ec_s)
                                break
                        if chosen_end is None:
                            rep_floor = num_vec.get("investment_amount_reported", Decimal(0))
                            for ec_col, ec_num, ec_s in reversed(left_end_cands):
                                if ec_s >= rep_floor and (planned_dec_s is None or ec_s <= planned_dec_s * Decimal("2")):
                                    chosen_end = (ec_col, ec_num, ec_s)
                                    break
                        if chosen_end is not None:
                            _recovered_end_col, repl_e_num, repl_e_scaled = chosen_end
                            repl_e_s = _format_decimal_plain(repl_e_num)
                            money_units_seen = [
                                (fld, u, c, repl_e_s if fld == "investment_amount" else vs)
                                for fld, u, c, vs in money_units_seen
                            ]
                            num_vec["investment_amount"] = repl_e_scaled

            # CSRC CIP Movement Right-of-Ending Interest-Capitalization Guard (`本期增加金额` vs `其中：本期利息资本化金额`):
            # In PRC CAS `重要在建工程项目本期变动情况`, `本期增加金额` is ALWAYS to the left of `期末余额` (col < end_col)
            # and satisfies `期初余额 + 本期增加金额 - 本期转入固定资产 (- 本期其他减少) == 期末余额`,
            # whereas `其中：本期利息资本化金额` is ALWAYS to the right of `期末余额` (col > end_col).
            if (
                rec_type == "construction_project"
                and t_role == "cip_movement"
                and "investment_amount" in num_vec
                and "investment_amount_reported" in num_vec
            ):
                rep_it = next((x for x in items if x["_cap_field"] == "investment_amount_reported" and x.get("_ref_id")), None)
                end_cands = [x for x in items if x["_cap_field"] == "investment_amount" and x.get("_ref_id")]
                end_it = (
                    max(
                        end_cands,
                        key=lambda x: (
                            (refs.get(x["_ref_id"]) or {}).get("col")
                            if isinstance((refs.get(x["_ref_id"]) or {}).get("col"), int)
                            else -1,
                            x["_seq_idx"],
                        ),
                    )
                    if end_cands
                    else None
                )
                r_ref = refs.get(rep_it["_ref_id"]) if rep_it else None
                e_ref = refs.get(end_it["_ref_id"]) if end_it else None
                eff_end_col = _recovered_end_col if _recovered_end_col is not None else (e_ref.get("col") if isinstance(e_ref, Mapping) else None)
                if (
                    isinstance(r_ref, Mapping)
                    and isinstance(e_ref, Mapping)
                    and isinstance(r_ref.get("page"), int)
                    and isinstance(r_ref.get("row"), int)
                    and isinstance(r_ref.get("col"), int)
                    and isinstance(eff_end_col, int)
                    and r_ref.get("page") == e_ref.get("page")
                    and r_ref.get("row") == e_ref.get("row")
                    and r_ref["col"] > eff_end_col
                ):
                    rep_amt_u = next((u for fld, u, _c, _v in money_units_seen if fld == "investment_amount_reported"), "")
                    _, rep_u_scale = _extract_scale_info(rep_amt_u)
                    end_dec = num_vec["investment_amount"]
                    planned_dec = num_vec.get("investment_amount_planned")
                    left_cells: list[tuple[int, Decimal, Decimal]] = []
                    for cell in sorted(
                        cells_by_page_row.get((e_ref["page"], e_ref["row"]), ()),
                        key=lambda c: int(c.get("col") or 0),
                    ):
                        c_col = cell.get("col")
                        if not isinstance(c_col, int) or c_col >= eff_end_col:
                            continue
                        c_txt = _clean_text(cell.get("text"))
                        if not c_txt or "%" in c_txt or "％" in c_txt:
                            continue
                        c_num = _parse_number(c_txt)
                        if c_num is None or c_num < 0:
                            continue
                        c_scaled = (c_num * Decimal(rep_u_scale)).normalize()
                        if (
                            planned_dec is not None
                            and not left_cells
                            and abs(c_scaled - planned_dec) <= Decimal("0.001") * max(abs(planned_dec), Decimal(1))
                        ):
                            continue
                        left_cells.append((c_col, c_num, c_scaled))
                    tol_e = max(Decimal("0.001") * abs(end_dec), Decimal("1"))
                    best_add: Optional[tuple[Decimal, Decimal, Decimal]] = None
                    n_lc = len(left_cells)
                    for i_open in range(n_lc):
                        for i_add in range(i_open + 1, n_lc):
                            open_s = left_cells[i_open][2]
                            add_num, add_s = left_cells[i_add][1], left_cells[i_add][2]
                            between = [left_cells[k][2] for k in range(i_add + 1, n_lc)]
                            ded_cands: list[Decimal] = [Decimal(0), *between]
                            if len(between) >= 2:
                                ded_cands.append(sum(between, Decimal(0)))
                                for k1 in range(len(between)):
                                    for k2 in range(k1 + 1, len(between)):
                                        ded_cands.append(between[k1] + between[k2])
                            for ded in ded_cands:
                                diff = abs((open_s + add_s - ded) - end_dec)
                                if diff <= tol_e and (best_add is None or diff < best_add[0]):
                                    best_add = (diff, add_num, add_s)
                    if best_add is None:
                        # Brand-new project with blank/dash opening balance (open_s == 0)
                        for i_add in range(n_lc):
                            add_num, add_s = left_cells[i_add][1], left_cells[i_add][2]
                            between = [left_cells[k][2] for k in range(i_add + 1, n_lc)]
                            ded_cands = [Decimal(0), *between]
                            if len(between) >= 2:
                                ded_cands.append(sum(between, Decimal(0)))
                            for ded in ded_cands:
                                diff = abs((add_s - ded) - end_dec)
                                if diff <= tol_e and (best_add is None or diff < best_add[0]):
                                    best_add = (diff, add_num, add_s)
                    if best_add is not None:
                        _, repl_add_num, repl_add_scaled = best_add
                        repl_add_s = _format_decimal_plain(repl_add_num)
                        money_units_seen = [
                            (fld, u, c, repl_add_s if fld == "investment_amount_reported" else vs)
                            for fld, u, c, vs in money_units_seen
                        ]
                        num_vec["investment_amount_reported"] = repl_add_scaled
                    else:
                        money_units_seen = [t for t in money_units_seen if t[0] != "investment_amount_reported"]
                        num_vec.pop("investment_amount_reported", None)

            # HKEX / Bilingual Use-of-Proceeds Unutilized-Balance Guard:
            # When a fundraising row on a page with an unutilized-proceeds column header has
            # planned > 0, reported > 0, accum > 0 satisfying planned - reported == accum,
            # the model mapped '已动用' -> reported and '未动用结余' -> accum. Drop the unutilized
            # balance and promote the utilized amount to investment_amount_accumulated.
            if (
                rec_type == "fundraising_project"
                and primary_page in pages_with_unutilized_banner
                and "investment_amount_planned" in num_vec
                and "investment_amount_reported" in num_vec
                and "investment_amount_accumulated" in num_vec
            ):
                p_dec = num_vec["investment_amount_planned"]
                r_dec = num_vec["investment_amount_reported"]
                a_dec = num_vec["investment_amount_accumulated"]
                if p_dec > 0 and r_dec > 0 and a_dec > 0 and abs((p_dec - r_dec) - a_dec) <= Decimal("0.005") * p_dec:
                    repaired_money: list[tuple[str, str, str, Any]] = []
                    for fld, amt_u, cur_u, val_s in money_units_seen:
                        if fld == "investment_amount_accumulated":
                            continue
                        if fld == "investment_amount_reported":
                            repaired_money.append(("investment_amount_accumulated", amt_u, cur_u, val_s))
                        else:
                            repaired_money.append((fld, amt_u, cur_u, val_s))
                    money_units_seen = repaired_money
                    num_vec["investment_amount_accumulated"] = r_dec
                    num_vec.pop("investment_amount_reported", None)
            elif (
                rec_type == "fundraising_project"
                and primary_page in pages_with_unutilized_banner
                and primary_page not in pages_with_period_utilized_banner
                and "investment_amount_reported" in num_vec
                and "investment_amount_accumulated" not in num_vec
                and num_vec["investment_amount_reported"] > 0
            ):
                # Single utilized-proceeds column on an HKEX/bilingual Use-of-Proceeds table
                # without a separate period-only utilization column is cumulative utilized proceeds.
                r_dec = num_vec["investment_amount_reported"]
                repaired_single: list[tuple[str, str, str, Any]] = []
                for fld, amt_u, cur_u, val_s in money_units_seen:
                    if fld == "investment_amount_reported":
                        repaired_single.append(("investment_amount_accumulated", amt_u, cur_u, val_s))
                    else:
                        repaired_single.append((fld, amt_u, cur_u, val_s))
                money_units_seen = repaired_single
                num_vec["investment_amount_accumulated"] = r_dec
                num_vec.pop("investment_amount_reported", None)
            elif (
                rec_type == "fundraising_project"
                and "investment_amount_accumulated" in num_vec
                and "investment_amount_reported" not in num_vec
                and num_vec["investment_amount_accumulated"] > 0
            ):
                # If the anchored column header is explicitly period-only utilization (e.g. `於2025年內已動用` /
                # `截至2024年6月30日止六個月動用金額`) and not cumulative, map back to `investment_amount_reported`.
                acc_it = next((x for x in items if x["_cap_field"] == "investment_amount_accumulated" and x.get("_ref_id")), None)
                acc_ref = refs.get(acc_it["_ref_id"]) if acc_it else None
                acc_hdr_parts: list[str] = []
                if acc_it:
                    if acc_it.get("column_header"):
                        acc_hdr_parts.append(_clean_text(acc_it["column_header"]))
                    acc_hid = _clean_text(acc_it.get("header_ref_id"))
                    if acc_hid and isinstance(refs.get(acc_hid), Mapping):
                        acc_hdr_parts.append(_clean_text(refs[acc_hid].get("text")))
                if isinstance(acc_ref, Mapping) and isinstance(acc_ref.get("page"), int) and isinstance(acc_ref.get("col"), int):
                    acc_tkey = _ref_table_key(acc_ref)
                    if isinstance(acc_ref.get("row"), int):
                        col_blob_acc = _collect_pdf_col_header_blob(acc_tkey, acc_ref["row"], acc_ref["col"])
                        if col_blob_acc:
                            acc_hdr_parts.append(col_blob_acc)
                    for hr_i in (0, 1, 2):
                        for hc in cells_by_page_row.get((acc_ref["page"], hr_i), ()):
                            if hc.get("col") == acc_ref["col"]:
                                acc_hdr_parts.append(_clean_text(hc.get("text")))
                acc_hdr_txt = re.sub(r"\s+", "", " ".join(p for p in acc_hdr_parts if p))
                if (
                    acc_hdr_txt
                    and _PERIOD_UTILIZED_PROCEEDS_HEADER_RE.search(acc_hdr_txt)
                    and not re.search(r"累計|累计|直至|截至期末|cumulative|up\s+to", acc_hdr_txt, re.I)
                ):
                    a_dec = num_vec["investment_amount_accumulated"]
                    repaired_per: list[tuple[str, str, str, Any]] = []
                    for fld, amt_u, cur_u, val_s in money_units_seen:
                        if fld == "investment_amount_accumulated":
                            repaired_per.append(("investment_amount_reported", amt_u, cur_u, val_s))
                        else:
                            repaired_per.append((fld, amt_u, cur_u, val_s))
                    money_units_seen = repaired_per
                    num_vec["investment_amount_reported"] = a_dec
                    num_vec.pop("investment_amount_accumulated", None)

            distinct_units = {(u, c) for _, u, c, _ in money_units_seen if u}
            if len(distinct_units) <= 1:
                chosen_u, chosen_c = next(iter(distinct_units)) if distinct_units else ("", "")
                if chosen_u:
                    row["amount_unit"] = chosen_u
                if chosen_c:
                    row["currency_unit"] = chosen_c
                for fld, _, _, val_s in money_units_seen:
                    row[fld] = val_s
            else:
                # Distinct monetary units across columns: embed explicit unit per cell so capacity_graph parses each safely
                currencies_only = {c for _, _, c, _ in money_units_seen if c}
                if len(currencies_only) == 1:
                    row["currency_unit"] = next(iter(currencies_only))
                for fld, amt_u, _, val_s in money_units_seen:
                    row[fld] = f"{val_s} {amt_u}".strip() if amt_u else val_s

        # Multi-line wrapped funding_source PDF cell recovery (e.g. "自有" -> "自有资金" / "自有资金及借款")
        cur_fs = _clean_text(row.get("funding_source") or "")
        if cur_fs and len(cur_fs) <= 4 and isinstance(primary_page, int) and primary_page > 0:
            ent_compact = re.sub(r"\s+", "", _clean_text(ent_key).translate(_ADAPTER_TRAD_TO_SIMP).casefold())
            for (c_pg, c_row), row_cells in cells_by_page_row.items():
                if c_pg != primary_page:
                    continue
                row_sorted = sorted(
                    (c for c in row_cells if isinstance(c.get("col"), int)),
                    key=lambda c: int(c["col"]),
                )
                if len(row_sorted) < 2:
                    continue
                first_txt = re.sub(r"\s+", "", _clean_text(row_sorted[0].get("text")).translate(_ADAPTER_TRAD_TO_SIMP).casefold())
                if not first_txt or (ent_compact not in first_txt and first_txt not in ent_compact):
                    continue
                for rc_cell in reversed(row_sorted[1:]):
                    cand_fs = re.sub(r"\s+", "", _clean_text(rc_cell.get("text")))
                    if (
                        cand_fs
                        and _parse_number(cand_fs) is None
                        and cand_fs.startswith(cur_fs)
                        and len(cur_fs) < len(cand_fs) <= 16
                    ):
                        row["funding_source"] = cand_fs
                        break
                if row.get("funding_source") != cur_fs:
                    break

        loc_path, funding_hint = _resolve_capacity_location_path(rec_type, t_role, has_movement, pt)
        row["location_path"] = loc_path
        if (
            funding_hint
            and not row.get("funding_source")
            and _clean_text(t_role).lower().partition(":")[0] != "overraised"
            and _clean_text(request.market).upper() == "A"
        ):
            _hint_kw_map = {
                "首次公开发行": ("首次公开发行", "IPO", "ipo"),
                "非公开发行": ("非公开发行", "向特定对象发行", "特定对象"),
                "可转债": ("可转债", "可转换公司债券"),
            }
            req_kws = _hint_kw_map.get(funding_hint)
            page_has_kw = True
            if req_kws and isinstance(primary_page, int) and refs:
                adj_pages = {primary_page, primary_page - 1}
                page_ref_txts = [
                    _clean_text(r.get("text"))
                    for r in refs.values()
                    if isinstance(r, Mapping) and r.get("page") in adj_pages and r.get("text")
                ]
                non_num_txts = [t for t in page_ref_txts if _parse_number(t) is None]
                if len(non_num_txts) >= 2:
                    page_has_kw = any(any(kw in txt for kw in req_kws) for txt in non_num_txts)
            if page_has_kw:
                row["funding_source"] = funding_hint

        entry_ref_ids: set[str] = set()
        for it in items:
            if it.get("_ref_id"):
                entry_ref_ids.add(_clean_text(it["_ref_id"]))
            if it.get("text_ref_id"):
                entry_ref_ids.add(_clean_text(it["text_ref_id"]))
        entry_ref_ids.discard("")
        entry_table_keys: set[str] = set()
        entry_located_rows: set[tuple[str, int]] = set()
        for rid_e in entry_ref_ids:
            r_meta_e = refs.get(rid_e)
            if not isinstance(r_meta_e, Mapping):
                continue
            tk_e = _ref_table_key(r_meta_e)
            if tk_e:
                entry_table_keys.add(tk_e)
            rw_e = r_meta_e.get("row")
            if isinstance(rw_e, int) and rw_e >= 0:
                scope_k = tk_e or (f"page_{r_meta_e.get('page')}" if isinstance(r_meta_e.get("page"), int) else "")
                if scope_k:
                    entry_located_rows.add((scope_k, rw_e))

        if withheld_cip_inv_conflict and not any(
            row.get(k) not in (None, "")
            for k in (
                *_CAPACITY_PHYSICAL_CAP_FIELDS,
                *_CAPACITY_PHYSICAL_VOL_FIELDS,
                *_CAPACITY_MONEY_ROW_FIELDS,
                "capacity_utilization_rate",
                "shareholding_percentage",
                "project_progress",
                "capacity_status",
                "commissioning_date",
                "funding_source",
                "ownership_type",
            )
        ):
            continue

        row["period_evidence"] = {
            "status": "supported",
            "verified_by": "native_source",
            "ref_id": primary_ref_id,
            "page": primary_page,
        }
        built_entries.append({
            "p_str": p_str,
            "page": primary_page,
            "rec_type": rec_type,
            "t_role": t_role,
            "pe": pe,
            "period_tuple": (ps or "", pe or "", pt or ""),
            "ent_key": ent_key,
            "num_tokens": _extract_entity_number_tokens(ent_key),
            "table_keys": entry_table_keys,
            "located_rows": entry_located_rows,
            "ref_ids": entry_ref_ids,
            "seq_last": seq_last,
            "has_vision_override": has_vision_override,
            "num_vec": num_vec,
            "row": row,
        })

    # Visual Self-Correction / Glyph-Garble Row Deduplication:
    # Within the same (page, record_type, base_table_role, period_tuple), merge earlier garbled
    # rows into later visually-corrected rows ONLY when source provenance allows it (never across
    # distinct tables, distinct located rows, distinct products, or distinct facility numbers unless
    # same-source-row PDF vision_override digit correction is proven by located_rows/ref_ids).
    buckets: dict[tuple[Optional[int], str, str, tuple[str, str, str]], list[int]] = defaultdict(list)
    for idx, entry in enumerate(built_entries):
        base_role = entry["t_role"].partition(":")[0]
        buckets[(entry["page"], entry["rec_type"], base_role, entry["period_tuple"])].append(idx)

    dropped_indices: set[int] = set()
    _non_entity_backfill_skip = frozenset({
        "record_type", "source", "period_start", "period_end", "period_type",
        "info_as_of_date", "product", "base_name", "project_name",
        "location_path", "period_evidence",
    })
    for idx_list in buckets.values():
        if len(idx_list) < 2:
            continue
        # Order candidates so visually overridden and later-submitted rows come last (winners)
        ordered = sorted(
            idx_list,
            key=lambda i: (1 if built_entries[i]["has_vision_override"] else 0, built_entries[i]["seq_last"], i),
        )
        for pos_a, idx_a in enumerate(ordered):
            if idx_a in dropped_indices:
                continue
            entry_a = built_entries[idx_a]
            for idx_b in reversed(ordered[pos_a + 1 :]):
                if idx_b in dropped_indices:
                    continue
                entry_b = built_entries[idx_b]
                if entry_a["period_tuple"] != entry_b["period_tuple"]:
                    continue
                tks_a, tks_b = entry_a["table_keys"], entry_b["table_keys"]
                if tks_a and tks_b and tks_a.isdisjoint(tks_b):
                    continue
                lrows_a, lrows_b = entry_a["located_rows"], entry_b["located_rows"]
                if lrows_a and lrows_b and lrows_a.isdisjoint(lrows_b):
                    continue
                same_located_pdf_row_vision = bool(
                    entry_b["has_vision_override"]
                    and entry_a["page"] is not None
                    and entry_a["page"] == entry_b["page"]
                    and (
                        (lrows_a and lrows_b and lrows_a == lrows_b and len(lrows_a) == 1)
                        or (
                            entry_a["ref_ids"]
                            and entry_b["ref_ids"]
                            and not entry_a["ref_ids"].isdisjoint(entry_b["ref_ids"])
                        )
                    )
                )
                if entry_a["num_tokens"] != entry_b["num_tokens"] and not same_located_pdf_row_vision:
                    continue
                # Non-PDF (HTML/iXBRL) text has no OCR glyph garble: require shared located source row/ref
                if entry_a["page"] is None and entry_b["page"] is None:
                    has_shared_origin = bool(
                        (lrows_a and lrows_b and not lrows_a.isdisjoint(lrows_b))
                        or (entry_a["ref_ids"] and entry_b["ref_ids"] and not entry_a["ref_ids"].isdisjoint(entry_b["ref_ids"]))
                    )
                    if not has_shared_origin:
                        continue
                prod_a = _clean_text(entry_a["row"].get("product"))
                prod_b = _clean_text(entry_b["row"].get("product"))
                if (prod_a or prod_b) and (
                    bool(prod_a) != bool(prod_b)
                    or not _capacity_entity_names_similar(prod_a, prod_b, section="plant_base_capacity")
                ):
                    continue
                if not _capacity_numeric_vectors_match(entry_a["num_vec"], entry_b["num_vec"]):
                    continue
                if not (
                    _capacity_entity_names_similar(
                        entry_a["ent_key"],
                        entry_b["ent_key"],
                        section=entry_a["rec_type"],
                    )
                    or (entry_b["has_vision_override"] and entry_b["page"] is not None)
                ):
                    continue
                # Backfill any missing non-conflicting fields from earlier A into later B
                for k, v in entry_a["row"].items():
                    if k in _non_entity_backfill_skip or k in entry_b["row"]:
                        continue
                    entry_b["row"][k] = v
                for nk, nv in entry_a["num_vec"].items():
                    entry_b["num_vec"].setdefault(nk, nv)
                dropped_indices.add(idx_a)
                break

    capacity_data: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for idx, entry in enumerate(built_entries):
        if idx not in dropped_indices:
            capacity_data[entry["p_str"]].append(entry["row"])

    # Drop aggregate "Energy/Refined/Petroleum products sales" summary rows in product_capacity
    # when >=2 itemized refined fuel product rows (Gasoline, Heating oils/Diesel, Aviation fuels,
    # Heavy fuels) are already extracted for the same (period, sales_volume_unit).
    for p_str, rows_in_p in list(capacity_data.items()):
        fuel_units_count: dict[str, int] = defaultdict(int)
        for r in rows_in_p:
            if r.get("record_type") == "product_capacity" and r.get("sales_volume") is not None:
                if _SPECIFIC_REFINED_FUEL_RE.search(_clean_text(r.get("product") or "")):
                    fuel_units_count[_clean_text(r.get("sales_volume_unit") or "").casefold()] += 1
        if any(cnt >= 2 for cnt in fuel_units_count.values()):
            filtered_rows: list[dict[str, Any]] = []
            for r in rows_in_p:
                if (
                    r.get("record_type") == "product_capacity"
                    and r.get("sales_volume") is not None
                    and r.get("production_volume") is None
                    and r.get("capacity_value") is None
                    and r.get("capacity_value_design") is None
                    and fuel_units_count.get(_clean_text(r.get("sales_volume_unit") or "").casefold(), 0) >= 2
                    and _AGG_REFINED_SALES_ENTITY_RE.match(_clean_text(r.get("product") or ""))
                ):
                    continue
                filtered_rows.append(r)
            capacity_data[p_str] = filtered_rows

    out_cap_payload: dict[str, Any] = {
        "doc_id": _clean_text(request.doc_id),
        "period_context": period_context,
        "company_info": {
            "company_name": _clean_text(request.issuer_name),
            "stock_code": _clean_text(request.stock_code),
        },
        "capacity_data": dict(capacity_data),
    }
    if pending_verifications:
        out_cap_payload["_pending_verification"] = pending_verifications
    return out_cap_payload


# ---------------------------------------------------------------------------
# Graph 3: Oversea Compiler-JSON Builder
# ---------------------------------------------------------------------------

_OVERSEA_METRIC_MAP: dict[str, str] = {
    "revenues": "revenue",
    "total_revenue": "revenue",
    "total_revenues": "revenue",
    "external_revenue": "revenue",
    "external_revenues": "revenue",
    "revenue_from_external_customers": "revenue",
    "external_sales": "revenue",
    "外部客户收入": "revenue",
    "来自外部客户的收入": "revenue",
    "對外客戶收入": "revenue",
    "來自外部客戶的收入": "revenue",
    "net_sales": "revenue",
    "sales": "revenue",
    "sales_revenue": "revenue",
    "reported_sales": "revenue",
    "营业收入": "revenue",
    "本期营业收入": "revenue",
    "营业总收入": "revenue",
    "主营业务收入": "revenue",
    "收入": "revenue",
    "cost_of_sales": "cost",
    "cost_of_revenue": "cost",
    "cost_of_goods_sold": "cost",
    "cost_of_services": "cost",
    "purchase_and_service_costs": "cost",
    "purchases_and_services_cost": "cost",
    "business_cost": "cost",
    "营业成本": "cost",
    "销售成本": "cost",
    "銷售成本": "cost",
    "采购及服务成本": "cost",
    "採購及服務成本": "cost",
    "已售存货成本": "cost",
    "已售存貨成本": "cost",
    "gross_profits": "gross_profit",
    "毛利": "gross_profit",
    "毛利润": "gross_profit",
    "gross_profit_margin": "gross_margin",
    "gross_margins": "gross_margin",
    "毛利率": "gross_margin",
    "operating_profit": "operating_income",
    "reported_operating_profit": "operating_income",
    "segment_profit": "operating_income",
    "segment_operating_income": "operating_income",
    "segment_operating_profit": "operating_income",
    "results": "operating_income",
    "segment_results": "operating_income",
    "segment_result": "operating_income",
    "分部业绩": "operating_income",
    "分部業績": "operating_income",
    "operating_profit_as_a_percent_of_sales": "operating_margin",
    "营业利润": "operating_income",
    "经营利润": "operating_income",
    "net_profit": "net_income",
    "net_earnings": "net_income",
    "profit_for_the_year": "net_income",
    "loss_for_the_year": "net_income",
    "net_profit_attributable": "net_income",
    "净利润": "net_income",
    "归母净利润": "net_income",
    "归属于上市公司股东的净利润": "net_income",
    "年内溢利": "net_income",
    "年內溢利": "net_income",
    "本年度溢利": "net_income",
    "本公司拥有人应占溢利": "net_income",
    "本公司擁有人應佔溢利": "net_income",
    "pretax_profit": "pretax_income",
    "income_before_taxes": "pretax_income",
    "profit_before_tax": "pretax_income",
    "利润总额": "pretax_income",
    "税前利润": "pretax_income",
    "operating_expense": "operating_expenses",
    "费用化研发支出": "r&d_expense",
    "本期费用化研发投入": "r&d_expense",
    "long_lived_asset": "long_lived_assets",
    "non_current_assets": "long_lived_assets",
    "non_current_asset": "long_lived_assets",
    "revenue_percentage": "percentage_of_total",
    "revenue_share": "percentage_of_total",
    "share_pct": "percentage_of_total",
    "percentage": "percentage_of_total",
}


def _oversea_unit_and_currency(f: Mapping[str, Any]) -> tuple[str, str]:
    """Return ``(unit, currency)`` cleanly accepted by ``oversea_graph.parse_value`` + ``split_currency``."""
    if f["_is_ratio"]:
        return "%", ""
    raw_u = _strip_unit_banner_prefix(f["_unit"])
    curr = f["_currency"]
    if f["_is_monetary"] or curr:
        scale_tok, factor = _extract_scale_info(raw_u)
        if factor == 1:
            # Explicit base currency avoids oversea_graph marking the cell as UNIT_MISSING
            return curr or raw_u, curr
        if factor == 1_000:
            return "thousands", curr
        if factor == 10_000:
            return "万元" if curr == "CNY" else "万", curr
        if factor == 1_000_000:
            return "millions", curr
        if factor == 100_000_000:
            return "亿元" if curr == "CNY" else "hundred million", curr
        if factor == 1_000_000_000:
            return "billions", curr
        if factor == 1_000_000_000_000:
            return ("亿元" if curr == "CNY" else "millions"), curr
        return scale_tok or raw_u, curr
    # Non-monetary physical / count KPI
    return raw_u, ""


def _make_oversea_point(f: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    val = f["_value"]
    if val is None or _clean_text(val) == "":
        return None
    unit_str, curr_str = _oversea_unit_and_currency(f)
    if f["_is_ratio"]:
        val_str = _format_percent_value(val, f["_unit"])
        if not val_str:
            return None
    else:
        num = _parse_number(val)
        if num is None:
            return None
        if f["_is_monetary"] or curr_str:
            _, raw_factor = _extract_scale_info(_strip_unit_banner_prefix(f["_unit"]))
            if raw_factor == 1_000_000_000_000:
                num = num * (Decimal("10000") if curr_str == "CNY" else Decimal("1000000"))
        val_str = _format_decimal_plain(num)

    p_str = f["_period_str"]
    if not p_str:
        return None

    return {
        "period": p_str,
        "period_start": f["_period_start"] or None,
        "period_end": f["_period_end"] or None,
        "period_type": f["_period_type"] or None,
        "value": val_str,
        "unit": unit_str,
        "currency": curr_str,
        "period_evidence": {
            "status": "supported",
            "verified_by": "native_source",
            "ref_id": f["_ref_id"],
            "page": f["_page"],
        },
    }


def _append_dedup_point(points: list[dict[str, Any]], new_pt: dict[str, Any], *, overwrite: bool = False) -> None:
    """Append an oversea point while deduplicating identical period tuples."""
    new_key = (
        new_pt.get("period_start") or "",
        new_pt.get("period_end") or "",
        new_pt.get("period_type") or "",
        new_pt.get("period") or "",
    )
    for idx, existing in enumerate(points):
        ex_key = (
            existing.get("period_start") or "",
            existing.get("period_end") or "",
            existing.get("period_type") or "",
            existing.get("period") or "",
        )
        if ex_key == new_key:
            if overwrite:
                points[idx] = new_pt
            return
    points.append(new_pt)


def _oversea_point_scaled_decimal(pt: Mapping[str, Any]) -> Optional[Decimal]:
    num = _parse_number(pt.get("value"))
    if num is None:
        return None
    _, factor = _extract_scale_info(pt.get("unit") or "")
    return (num * Decimal(factor)).normalize()


def _drop_zero_placeholder_cost_and_margin(
    rev_periods: Sequence[Mapping[str, Any]],
    fin_metrics: dict[str, dict[str, list[dict[str, Any]]]],
) -> None:
    """Drop zero placeholder ``cost`` and ``gross_margin`` cells on revenue-bearing periods."""
    nonzero_rev_periods: set[tuple[str, str, str]] = set()
    for pt in rev_periods:
        num = _parse_number(pt.get("value"))
        if num is not None and num != 0:
            nonzero_rev_periods.add((
                pt.get("period_start") or "",
                pt.get("period_end") or "",
                pt.get("period_type") or "",
            ))
    if not nonzero_rev_periods:
        return

    dropped_zero_cost: set[tuple[str, str, str]] = set()
    nonzero_cost: set[tuple[str, str, str]] = set()
    if "cost" in fin_metrics:
        kept_cost: list[dict[str, Any]] = []
        for pt in fin_metrics["cost"].get("periods") or []:
            pk = (pt.get("period_start") or "", pt.get("period_end") or "", pt.get("period_type") or "")
            num = _parse_number(pt.get("value"))
            if pk in nonzero_rev_periods and num is not None and num == 0:
                dropped_zero_cost.add(pk)
                continue
            if num is not None and num != 0:
                nonzero_cost.add(pk)
            kept_cost.append(pt)
        if kept_cost:
            fin_metrics["cost"]["periods"] = kept_cost
        else:
            fin_metrics.pop("cost", None)

    if "gross_margin" in fin_metrics:
        kept_gm: list[dict[str, Any]] = []
        for pt in fin_metrics["gross_margin"].get("periods") or []:
            pk = (pt.get("period_start") or "", pt.get("period_end") or "", pt.get("period_type") or "")
            num = _parse_number(pt.get("value"))
            if (
                pk in nonzero_rev_periods
                and num is not None
                and num == 0
                and (pk in dropped_zero_cost or pk not in nonzero_cost)
            ):
                continue
            kept_gm.append(pt)
        if kept_gm:
            fin_metrics["gross_margin"]["periods"] = kept_gm
        else:
            fin_metrics.pop("gross_margin", None)


def _is_channel_split_entity(child_name: str, parent_name: str) -> bool:
    """Return True if ``child_name`` is a sales/distribution sub-channel split name."""
    c_clean = _clean_text(child_name)
    p_clean = _clean_text(parent_name)
    if not c_clean or c_clean.casefold() == p_clean.casefold():
        return False
    if _SUB_CHANNEL_SPLIT_RE.search(c_clean):
        return True
    if p_clean and c_clean.casefold().startswith(p_clean.casefold()):
        rest = c_clean[len(p_clean) :].strip(" -—–:/()（）")
        if rest and _SUB_CHANNEL_SPLIT_RE.search(rest):
            return True
    return False


def _drop_redundant_subchannel_products(
    products_map: dict[str, dict[str, Any]],
    products_meta: Mapping[str, dict[str, Any]],
    *,
    segment_names_low: frozenset[str] = frozenset(),
    filtered_other_product_revs: Optional[Mapping[tuple[Any, ...], Mapping[tuple[str, str, str], Decimal]]] = None,
    segment_revs_by_low: Optional[Mapping[str, Mapping[tuple[str, str, str], Decimal]]] = None,
) -> None:
    """Drop indented channel-split child rows (and preceding/cross-table segment-subtotal child rows) in ``products_services``."""
    from itertools import combinations

    if len(products_map) < 2:
        return

    rev_by_ent: dict[str, dict[tuple[str, str, str], Decimal]] = {}
    for ent, row in products_map.items():
        p_map: dict[tuple[str, str, str], Decimal] = {}
        for pt in row["revenue"]["periods"]:
            val = _oversea_point_scaled_decimal(pt)
            if val is not None:
                pk = (pt.get("period_start") or "", pt.get("period_end") or "", pt.get("period_type") or "")
                p_map[pk] = val
        if p_map:
            rev_by_ent[ent] = p_map

    by_table: dict[tuple[Any, ...], list[str]] = defaultdict(list)
    for ent in products_map:
        meta = products_meta.get(ent) or {}
        for t_key in meta.get("table_keys") or (("default",),):
            by_table[t_key].append(ent)

    other_revs_map = filtered_other_product_revs or {}
    dropped: set[str] = set()
    for t_key, ents in by_table.items():
        if len(ents) < 3:
            continue
        ordered = sorted(
            dict.fromkeys(ents),
            key=lambda e: int((products_meta.get(e) or {}).get("first_seq", 0)),
        )
        t_other_revs = other_revs_map.get(t_key) or {}
        for i, parent in enumerate(ordered):
            if parent in dropped or parent not in rev_by_ent:
                continue
            p_revs = rev_by_ent[parent]
            subsequent = [
                c
                for c in ordered
                if c != parent and c not in dropped and c in rev_by_ent and _is_channel_split_entity(c, parent)
            ]
            if len(subsequent) < 2:
                continue

            def _matches_parent(group: Sequence[str]) -> bool:
                common_p = [
                    pk
                    for pk, pv in p_revs.items()
                    if pv > 0 and all(pk in rev_by_ent[c] for c in group)
                ]
                if not common_p:
                    return False
                for pk in common_p:
                    pv = p_revs[pk]
                    c_sum = sum((rev_by_ent[c][pk] for c in group), Decimal(0))
                    if abs(c_sum - pv) > Decimal("0.005") * abs(pv):
                        return False
                return True

            # First test contiguous runs immediately following parent in the table
            matched_group: Optional[Sequence[str]] = None
            contig: list[str] = []
            for cand in ordered[i + 1 :]:
                if cand in dropped:
                    continue
                if cand in rev_by_ent and _is_channel_split_entity(cand, parent):
                    contig.append(cand)
                else:
                    break
            for end_k in range(len(contig), 1, -1):
                slice_grp = contig[:end_k]
                if _matches_parent(slice_grp):
                    matched_group = slice_grp
                    break

            # Fallback: test small combinations of subsequent channel-split rows in the same table
            if matched_group is None and len(subsequent) <= 8:
                for r_size in range(2, min(len(subsequent), 5) + 1):
                    for comb in combinations(subsequent, r_size):
                        if _matches_parent(comb):
                            matched_group = comb
                            break
                    if matched_group is not None:
                        break

            if matched_group is not None:
                dropped.update(matched_group)

        # Preceding sub-rows summing (with optional filtered Other row) to an immediately following
        # reportable-segment subtotal row in the same table (e.g. Rooms + F&B + Other == Owned and leased).
        def _is_prefixed_seg_subline(ent_label: str) -> bool:
            if not segment_names_low:
                return False
            parts = re.split(r"\s*[-—–]\s*", _clean_text(ent_label).casefold(), maxsplit=1)
            return len(parts) == 2 and parts[0].strip() in segment_names_low and bool(parts[1].strip())

        if segment_names_low:
            for j in range(2, len(ordered)):
                parent = ordered[j]
                if parent in dropped or parent not in rev_by_ent:
                    continue
                if _clean_text(parent).casefold() not in segment_names_low:
                    continue
                p_revs = rev_by_ent[parent]
                for start_s in range(j - 2, -1, -1):
                    grp = ordered[start_s:j]
                    if any(
                        g in dropped
                        or g not in rev_by_ent
                        or _clean_text(g).casefold() in segment_names_low
                        or _is_prefixed_seg_subline(g)
                        for g in grp
                    ):
                        break
                    common_p = [
                        pk
                        for pk, pv in p_revs.items()
                        if pv > 0 and all(pk in rev_by_ent[c] for c in grp)
                    ]
                    if not common_p:
                        continue
                    all_close = True
                    for pk in common_p:
                        pv = p_revs[pk]
                        g_sum = sum((rev_by_ent[c][pk] for c in grp), Decimal(0))
                        other_v = t_other_revs.get(pk, Decimal(0))
                        tol = Decimal("0.005") * abs(pv)
                        if abs(g_sum - pv) > tol and abs((g_sum + other_v) - pv) > tol:
                            all_close = False
                            break
                    if all_close:
                        dropped.update(grp)
                        break

    # Cross-table footnote disaggregation subsumption: if >=2 unprefixed non-segment rows in a secondary
    # HTML table sum (optionally with filtered Other row from that table) to a single primary
    # segment-named product (or a segment-named product deduped out of products_map) across all common
    # positive periods, drop them — never dropping explicit `<Segment> - <Sub-line>` ASC 606 disaggregation rows.
    if segment_names_low:
        def _is_prefixed_seg_subline_ct(ent_label: str) -> bool:
            parts = re.split(r"\s*[-—–]\s*", _clean_text(ent_label).casefold(), maxsplit=1)
            return len(parts) == 2 and parts[0].strip() in segment_names_low and bool(parts[1].strip())

        parent_rev_targets: list[tuple[set[tuple[Any, ...]], Mapping[tuple[str, str, str], Decimal]]] = []
        for p_ent in products_map:
            if p_ent not in dropped and p_ent in rev_by_ent and _clean_text(p_ent).casefold() in segment_names_low:
                p_tkeys = set((products_meta.get(p_ent) or {}).get("table_keys") or set())
                parent_rev_targets.append((p_tkeys, rev_by_ent[p_ent]))
        for _seg_low, s_revs in (segment_revs_by_low or {}).items():
            if s_revs:
                parent_rev_targets.append((set(), s_revs))
        if parent_rev_targets:
            for t_key, ents in by_table.items():
                if not t_key or t_key[0] != "table":
                    continue
                sub_ents = [
                    e
                    for e in dict.fromkeys(ents)
                    if e not in dropped
                    and e in rev_by_ent
                    and _clean_text(e).casefold() not in segment_names_low
                    and not _is_prefixed_seg_subline_ct(e)
                ]
                if len(sub_ents) < 2:
                    continue
                t_other = other_revs_map.get(t_key) or {}
                for p_tkeys, p_revs in parent_rev_targets:
                    if t_key in p_tkeys:
                        continue
                    common_p = [
                        pk
                        for pk, pv in p_revs.items()
                        if pv > 0 and all(pk in rev_by_ent[c] for c in sub_ents)
                    ]
                    if not common_p:
                        continue
                    all_close = True
                    for pk in common_p:
                        pv = p_revs[pk]
                        g_sum = sum((rev_by_ent[c][pk] for c in sub_ents), Decimal(0))
                        other_v = t_other.get(pk, Decimal(0))
                        tol = Decimal("0.005") * abs(pv)
                        if abs(g_sum - pv) > tol and abs((g_sum + other_v) - pv) > tol:
                            all_close = False
                            break
                    if all_close:
                        dropped.update(sub_ents)
                        break

    for ent in dropped:
        products_map.pop(ent, None)


_GENERIC_OPS_ENTITIES = frozenset({
    "total", "consolidated", "operations", "group", "company", "issuer", "overall", "all",
    "本集团", "本集團", "本公司", "本行", "公司", "集团", "集團", "合计", "合計", "总计", "總計",
})
_OPS_PURE_PNL_METRICS = frozenset({
    "revenue", "cost", "gross_profit", "operating_income", "pretax_income", "net_income",
    "营业收入", "营业总收入", "营业利润", "利润总额", "净利润",
    "归母净利润", "归属于上市公司股东的净利润", "扣除非经常性损益", "扣非净利润",
    "扣除非经常性损益的净利润", "归属于上市公司股东的扣除非经常性损益的净利润",
})
_OPS_ACCOUNTING_NOISE_SUBSTRINGS = (
    "每股收益", "每股净资产", "每股经营", "每股盈利", "每股股利",
    "earnings per share", "basic eps", "diluted eps",
    "净资产收益率", "总资产收益率", "总资产报酬率", "投入资本回报率",
    "同比增长", "同比变动", "同比增减", "环比增长", "环比变动", "增减变动",
    "year-over-year", "% change",
    "net cash provided by", "net cash used in", "net cash used for", "cash flows from",
    "free cash flow", "operating cash flow",
    "经营活动产生的现金流量", "投资活动产生的现金流量", "筹资活动产生的现金流量", "现金流量净额",
    "dividends paid", "cash dividends", "dividend per share", "dividends declared", "股利支付", "现金分红",
    "share repurchase", "stock repurchase", "repurchase of common stock", "shares repurchased", "股份回购",
    "effective tax rate", "effective income tax rate", "有效税率", "实际税率",
    "增持", "减持", "股份质押", "股份冻结", "持股比例", "股东人数", "普通股股东总数",
    "专精特新", "小巨人", "启航企业", "示范企业", "高新技术企业数量", "投资完成率",
    "货币资金", "拆出资金", "结算备付金", "授信额度", "银行授信", "尚未使用的授信", "债券注册", "创新平台",
    "营业成本构成", "销售费用", "广告宣传费", "市场拓展费",
    "研发费用占营业收入", "销售费用占营业收入", "管理费用占营业收入", "财务费用",
)
_OPS_ACCOUNTING_NOISE_EXACT = frozenset({"eps", "roe", "roa", "roic", "yoy"})
_OPS_YOY_WORD_RE = re.compile(r"(?:^|[\s_\-/])yoy(?:$|[\s_\-/])", re.I)


def _is_accounting_summary_ops_noise(ent: str, item_name: str, raw_metric: str) -> bool:
    """Return True for financial-statement per-share, ROE/ROA, YoY, or pure P&L rows emitted under ``operations_data``."""
    for candidate in (item_name, raw_metric):
        norm = _clean_text(candidate).translate(_ADAPTER_TRAD_TO_SIMP).casefold()
        if not norm:
            continue
        compact = re.sub(r"\s+", "", norm)
        if norm in _OPS_PURE_PNL_METRICS or compact in _OPS_PURE_PNL_METRICS:
            return True
        if norm in _OPS_ACCOUNTING_NOISE_EXACT or compact in _OPS_ACCOUNTING_NOISE_EXACT:
            return True
        if any(sub in norm or sub in compact for sub in _OPS_ACCOUNTING_NOISE_SUBSTRINGS):
            return True
        if _OPS_YOY_WORD_RE.search(norm):
            return True
    return False


_EXTERNAL_REVENUE_ALIASES = frozenset({
    "external_revenue",
    "external_revenues",
    "revenue_from_external_customers",
    "external_sales",
    "外部客户收入",
    "来自外部客户的收入",
    "對外客戶收入",
    "來自外部客戶的收入",
})
_SEGMENT_EXCLUDED_METRICS = frozenset({
    "segment_assets",
    "segment_liabilities",
    "total_liabilities",
    "intersegment_revenue",
    "inter_segment_revenue",
    "分部间收入",
    "分部間收入",
    "ebitda",
    "adjusted_ebitda",
    "segment_ebitda",
    "core_ebitda",
})


_FINANCIAL_ISSUER_NAME_RE = re.compile(
    r"(?:银行|证券|保险|信托|期货|金融|金控|租赁|资产管理|财富管理|"
    r"\b(?:bank|banking|bancorp|securities|insurance|assurance|reinsurance|financial|capital|trust|credit|brokerage)\b)",
    re.I,
)
_GEO_SEGMENT_TRAD_TRANS = str.maketrans(
    "東亞區國陸內灣澳門馬來西亞賓韓歐羅巴洲際場興境",
    "东亚区国陆内湾澳门马来西亚宾韩欧罗巴洲际场兴境",
)
_GEO_SEGMENT_NON_GEO_NOUN_RE = re.compile(
    r"(?:业务|分部|事业部|品牌|产品|服务|银行|保险|科技|零售|批发|制造|能源|医药|地产|物流|平台|"
    r"\b(?:segment|division|products?|services?|cloud|retail|solutions?|platform|banking|insurance|technology|manufacturing)\b)",
    re.I,
)
_GEO_SEGMENT_EXACT_LABELS = frozenset({
    "中国", "中国内地", "中国大陆", "内地", "大陆", "香港", "中国香港", "澳门", "中国澳门",
    "台湾", "中国台湾", "港澳台", "大中华", "大中华区", "东南亚", "新市场", "新兴市场",
    "亚太", "亚太区", "亚太地区", "其他亚太", "其他市场", "亚洲", "东亚", "南亚",
    "泰国", "新加坡", "马来西亚", "印尼", "印度尼西亚", "越南", "菲律宾", "日本", "韩国", "印度",
    "美国", "北美", "北美洲", "加拿大", "墨西哥", "拉美", "拉丁美洲", "南美", "南美洲", "美洲",
    "欧洲", "西欧", "东欧", "英国", "德国", "法国", "意大利", "西班牙", "荷兰", "瑞士",
    "中东", "非洲", "中东及非洲", "大洋洲", "澳大利亚", "澳洲", "新西兰",
    "境内", "境外", "国内", "海外", "国际", "国际市场", "海外市场",
    "china", "mainland china", "prc", "hong kong", "macau", "macao", "taiwan", "greater china",
    "southeast asia", "south east asia", "new markets", "emerging markets", "other markets",
    "asia", "asia pacific", "asia-pacific", "apac", "other asia", "thailand", "singapore",
    "malaysia", "indonesia", "vietnam", "philippines", "japan", "korea", "south korea", "india",
    "united states", "u.s.", "us", "usa", "north america", "americas", "canada", "mexico",
    "latin america", "south america", "europe", "emea", "uk", "united kingdom", "germany",
    "france", "middle east", "africa", "oceania", "australia", "new zealand",
    "international", "overseas", "rest of world", "rest of the world", "domestic",
})


def _is_geographic_segment_label(name: str) -> bool:
    """Return True when an IFRS 8 reportable segment label is a pure country/geographic region."""
    clean = _clean_text(name)
    if not clean:
        return False
    simp = clean.translate(_ADAPTER_TRAD_TO_SIMP).translate(_GEO_SEGMENT_TRAD_TRANS)
    if _GEO_SEGMENT_NON_GEO_NOUN_RE.search(simp):
        return False
    low = re.sub(r"\s+", " ", simp).strip().casefold()
    compact = re.sub(r"\s+", "", low)
    if low in _GEO_SEGMENT_EXACT_LABELS or compact in _GEO_SEGMENT_EXACT_LABELS:
        return True
    try:
        reg = oversea_graph.normalize_region(simp)
    except Exception:
        reg = ""
    if reg and _clean_text(reg).casefold() != low:
        return True
    return False


def _build_oversea_json(
    calibrated_facts: Sequence[dict[str, Any]],
    request: SourceExtractionRequest,
    period_context: dict[str, Any],
    ref_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> dict[str, Any]:
    refs = ref_map or {}
    issuer_norms = {
        re.sub(r"\s+", "", _clean_text(x).translate(_ADAPTER_TRAD_TO_SIMP).casefold())
        for x in (request.issuer_name, request.stock_code)
        if _clean_text(x)
    }
    raw_issuer_clean = _clean_text(request.issuer_name).translate(_ADAPTER_TRAD_TO_SIMP).casefold()
    if raw_issuer_clean:
        compact_iss = re.sub(r"\s+", "", raw_issuer_clean)
        for pat in (
            r"(?:控股)?(?:集团)?(?:股份)?(?:有限|有限责任)?公司$",
            r"(?:股份)?(?:有限|有限责任)?公司$",
        ):
            stem = re.sub(pat, "", compact_iss)
            if len(stem) >= 3:
                issuer_norms.add(stem)
        en_stem = re.sub(
            r"(?:[\s,.\-]+(?:co|company|ltd|limited|inc|incorporated|corp|corporation|plc|llc|holdings?|group))+\s*\.?$",
            "",
            raw_issuer_clean,
        )
        en_stem_compact = re.sub(r"\s+", "", en_stem)
        if len(en_stem_compact) >= 3:
            issuer_norms.add(en_stem_compact)
    segments_map: dict[str, dict[str, Any]] = {}
    segments_table_keys: dict[str, set[tuple[Any, ...]]] = defaultdict(set)
    products_map: dict[str, dict[str, Any]] = {}
    products_meta: dict[str, dict[str, Any]] = {}
    products_min_table_num: dict[tuple[str, str, str], int] = {}
    filtered_other_product_revs: dict[tuple[Any, ...], dict[tuple[str, str, str], Decimal]] = defaultdict(
        lambda: defaultdict(Decimal)
    )
    regions_map: dict[str, dict[str, Any]] = {}
    region_has_table_rev: dict[str, bool] = defaultdict(bool)
    region_has_html_text_rev: dict[str, bool] = defaultdict(bool)
    fin_perf: dict[str, dict[str, list[dict[str, Any]]]] = {}
    fp_core_table_ids: set[str] = set()
    fp_op_margin_refs: list[tuple[str, str]] = []  # (ref_kind, table_id)
    fp_rev_is_subline: dict[tuple[str, str, str, str], bool] = {}
    fp_rev_candidates: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    ops_map: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    customers_map: dict[str, dict[str, Any]] = {}
    suppliers_map: dict[str, dict[str, Any]] = {}

    from finance_report_harness.doc_tools.source_role import evaluate_ref_source_scope, infer_filing_industry

    eff_industry = infer_filing_industry(
        industry=str(getattr(request, "industry", "") or ""),
        issuer_name=str(getattr(request, "issuer_name", "") or ""),
    )
    eff_form = str(getattr(request, "form_type", "") or "")
    is_us_market = _clean_text(request.market).upper() == "US"
    is_a_market = _clean_text(request.market).upper() == "A"
    is_html_ixbrl = _clean_text(request.source_type).lower() == "html_ixbrl"
    _ebitda_label_re = re.compile(r"\bebitda\b", re.I)
    _op_inc_label_re = re.compile(r"\boperating\s+(?:income|profit|earnings)\b", re.I)

    # Pre-index 1D geographic iXBRL total facts, same-(table, context) iXBRL facts (for insurance
    # segment total-revenue snap), and HTML table row labels (for EBITDA/metric verification).
    _ixbrl_1d_geo_refs: dict[tuple[str, str, str, str], tuple[str, Mapping[str, Any]]] = {}
    _ixbrl_by_tbl_ctx: dict[tuple[str, str], list[tuple[str, Mapping[str, Any]]]] = defaultdict(list)
    _html_row_labels: dict[tuple[str, int], list[str]] = defaultdict(list)
    for rid_k, r_obj in refs.items():
        if not isinstance(r_obj, Mapping):
            continue
        r_kind_k = _clean_text(r_obj.get("kind"))
        if r_kind_k == "html_cell":
            dom_k = _clean_text(r_obj.get("dom_id"))
            tid_k = dom_k.split("#", 1)[0].split(":", 1)[0] if dom_k else _clean_text(r_obj.get("table_id"))
            rr_k, cc_k = r_obj.get("row"), r_obj.get("col")
            if tid_k and isinstance(rr_k, int) and isinstance(cc_k, int) and cc_k <= 1:
                rt_k = _clean_text(r_obj.get("text"))
                if rt_k:
                    _html_row_labels[(tid_k, rr_k)].append(rt_k)
        if r_kind_k != "ixbrl_fact":
            continue
        ixm = r_obj.get("ixbrl_meta")
        if not isinstance(ixm, Mapping):
            continue
        ix_tid = _clean_text(ixm.get("table_id")) or _clean_text(r_obj.get("dom_id")).split(":", 1)[0].split("#", 1)[0]
        ix_ctx = _clean_text(ixm.get("context_ref"))
        if ix_tid and ix_ctx:
            _ixbrl_by_tbl_ctx[(ix_tid, ix_ctx)].append((rid_k, r_obj))
        dims = ixm.get("dimensions")
        if not isinstance(dims, Mapping) or len(dims) != 1:
            continue
        axis_k, mem_v = next(iter(dims.items()))
        axis_low = _clean_text(axis_k).lower()
        if "geograph" not in axis_low and "country" not in axis_low:
            continue
        per = ixm.get("period") if isinstance(ixm.get("period"), Mapping) else {}
        concept_k = _clean_text(ixm.get("concept")).lower()
        s_dt = _clean_text(per.get("start_date"))[:10]
        e_dt = _clean_text(per.get("end_date"))[:10]
        mem_s = _clean_text(mem_v)
        if concept_k and mem_s and s_dt and e_dt:
            _ixbrl_1d_geo_refs[(concept_k, mem_s, s_dt, e_dt)] = (rid_k, r_obj)

    for seq_idx, f in enumerate(calibrated_facts):
        sec = f["_section"]
        ent = f["_entity"]
        met_raw = f["_metric"]
        met = _OVERSEA_METRIC_MAP.get(f["_metric_low"], f["_metric_low"])

        # iXBRL BeforeIncomeTaxes remap & EBITDA exclusion on operating_income
        if met == "operating_income":
            op_ref = refs.get(f["_ref_id"])
            if isinstance(op_ref, Mapping):
                op_ixm = op_ref.get("ixbrl_meta") if isinstance(op_ref.get("ixbrl_meta"), Mapping) else {}
                op_concept = _clean_text(op_ixm.get("concept")).lower()
                if "beforeincometaxes" in op_concept and "operatingincome" not in op_concept:
                    met = "pretax_income"
                else:
                    eb_parts = [_clean_text(met_raw), _clean_text(op_ref.get("text")), _clean_text(f.get("column_header"))]
                    op_dom = _clean_text(op_ref.get("dom_id"))
                    op_tid = op_dom.split("#", 1)[0].split(":", 1)[0] if op_dom else _clean_text(f.get("_table_id"))
                    if op_tid and isinstance(op_ref.get("row"), int):
                        eb_parts.extend(_html_row_labels.get((op_tid, op_ref["row"]), ()))
                    eb_blob = " ".join(p for p in eb_parts if p)
                    if eb_blob and _ebitda_label_re.search(eb_blob) and not _op_inc_label_re.search(eb_blob):
                        continue

        # Route counterparties
        if sec in {"major_customers", "major_suppliers", "supply_chain"}:
            role_is_supplier = (
                sec == "major_suppliers"
                or "supplier" in f["_metric_low"]
                or _clean_text(f.get("role")).lower() == "supplier"
            )
            cp_name = ent or clean_entity_name(f["_value"])
            if is_filtered_negative_entity(cp_name, graph="oversea", section="major_suppliers" if role_is_supplier else "major_customers"):
                continue
            if role_is_supplier:
                row = suppliers_map.setdefault(cp_name, {"supplier_name": cp_name})
                if f.get("supplier_type"):
                    row["supplier_type"] = _clean_text(f["supplier_type"])
                if f.get("details") or f.get("supply_content"):
                    row["details"] = _clean_text(f.get("details") or f.get("supply_content"))
            else:
                row = customers_map.setdefault(cp_name, {"customer_name": cp_name})
                if f.get("customer_type"):
                    row["customer_type"] = _clean_text(f["customer_type"])
                if f.get("concentration"):
                    row["concentration"] = _clean_text(f["concentration"])
                elif f["_is_ratio"]:
                    pct = _format_percent_value(f["_value"], f["_unit"])
                    if pct:
                        row["concentration"] = pct
            continue

        # Hard negative-control filter & derived/unrequested metric exclusions for named-entity sections
        hints_low = {str(h).strip().lower() for h in (request.sections_hint or ())}
        if sec in {"business_segments", "products_services", "geographic_markets"}:
            if (
                sec == "products_services"
                and met == "revenue"
                and _clean_text(ent).casefold() in {"other", "others", "其他", "其它"}
            ):
                o_pt = _make_oversea_point(f)
                if o_pt is not None:
                    o_val = _oversea_point_scaled_decimal(o_pt)
                    if o_val is not None:
                        o_tk: tuple[Any, ...] = (
                            ("table", f["_table_id"])
                            if f.get("_table_id")
                            else (("page", f["_page"]) if f.get("_page") is not None else ("default",))
                        )
                        o_pk = (
                            o_pt.get("period_start") or "",
                            o_pt.get("period_end") or "",
                            o_pt.get("period_type") or "",
                        )
                        filtered_other_product_revs[o_tk][o_pk] += o_val
            if is_filtered_negative_entity(ent, graph="oversea", section=sec):
                continue
            if sec in {"products_services", "business_segments"}:
                ent_simp_low = _clean_text(ent).translate(_ADAPTER_TRAD_TO_SIMP).casefold()
                if sec == "products_services" and ent_simp_low in {"其他收益", "其他业务收益", "other gains"}:
                    continue
                if _CSRC_SALES_MODE_ENTITY_RE.match(ent_simp_low):
                    title_str_sm = _clean_text(request.chapter_title)
                    wants_sales_mode = bool(
                        re.search(r"销售模式|銷售模式|sales\s+mode|sales\s+channel", title_str_sm, re.I)
                    ) or bool(hints_low & {"sales_mode", "sales_channel"})
                    if not wants_sales_mode:
                        continue
            if met == "percentage_of_total":
                continue
            if sec == "business_segments" and met in _SEGMENT_EXCLUDED_METRICS and met not in hints_low:
                continue
            if sec == "geographic_markets" and met == "long_lived_assets":
                title_str = _clean_text(request.chapter_title)
                wants_assets = (
                    not title_str
                    or bool(_ASSET_TITLE_RE.search(title_str))
                    or bool(hints_low & {"long_lived_assets", "non_current_assets", "assets"})
                )
                if not wants_assets:
                    continue
        _geo_product_allowed_metrics = frozenset({
            "revenue",
            "cost",
            "gross_profit",
            "gross_margin",
            "operating_income",
            "operating_margin",
            "pretax_income",
            "net_income",
            "long_lived_assets",
        })
        if sec in {"geographic_markets", "products_services", "business_segments"} and met not in _geo_product_allowed_metrics and met != "operating_expenses" and met not in hints_low:
            if met in _SEGMENT_EXCLUDED_METRICS:
                continue
            sec = "operations_data"
        # Contract U-6: Printed-vs-computed margin guard — verify EVERY gross/operating margin
        # against its anchored EvidenceRef (catching both dollar-cell anchors AND YoY `% change`
        # anchors whose printed percentage differs from the model-computed margin).
        if met in {"gross_margin", "operating_margin"} and not f.get("_vision_override"):
            m_ref = refs.get(f["_ref_id"])
            if isinstance(m_ref, Mapping):
                rkind = _clean_text(m_ref.get("kind"))
                rtxt = _clean_text(m_ref.get("text"))
                has_pct_in_ref = "%" in rtxt or "％" in rtxt
                if rkind in {"html_cell", "ixbrl_fact", "pdf_cell"}:
                    ix_u = _clean_text((m_ref.get("ixbrl_meta") or {}).get("unit")) if isinstance(m_ref.get("ixbrl_meta"), Mapping) else ""
                    if ix_u.upper() in _ISO_CURRENCIES and not has_pct_in_ref:
                        continue
                    r_num = _parse_number(rtxt)
                    v_num = _parse_number(f["_value"])
                    if v_num is not None and Decimal("0") < abs(v_num) < Decimal("1"):
                        v_num = v_num * Decimal("100")
                    if r_num is not None and v_num is not None:
                        num_mismatch = (
                            abs(r_num - v_num) > Decimal("0.5")
                            and abs(r_num - (v_num / Decimal("100"))) > Decimal("0.005")
                        )
                        if has_pct_in_ref and num_mismatch:
                            continue
                        if not has_pct_in_ref and ix_u.lower() not in {"pure", "ratio", "percent"}:
                            if sec == "financial_performance" and abs(r_num) > Decimal("100") and abs(r_num - v_num) > Decimal("1"):
                                continue
                            if rkind == "ixbrl_fact" and (abs(r_num) > Decimal("100") or abs(r_num - v_num) > Decimal("0.3")):
                                continue
                            if rkind in {"html_cell", "pdf_cell"} and len(refs) >= 4 and (abs(r_num) > Decimal("100") or num_mismatch):
                                continue
                elif rkind == "pdf_line":
                    r_num = _parse_number(rtxt)
                    v_num = _parse_number(f["_value"])
                    if v_num is not None and Decimal("0") < abs(v_num) < Decimal("1"):
                        v_num = v_num * Decimal("100")
                    if r_num is not None and v_num is not None:
                        num_mismatch = (
                            abs(r_num - v_num) > Decimal("0.5")
                            and abs(r_num - (v_num / Decimal("100"))) > Decimal("0.005")
                        )
                        if abs(r_num) > Decimal("100") or num_mismatch:
                            continue
                    elif not has_pct_in_ref and "percent" not in rtxt.lower():
                        continue
                elif rkind == "html_text":
                    if met == "operating_margin" and is_us_market and is_html_ixbrl and "operating_margin" not in hints_low:
                        continue
                    if not has_pct_in_ref and "percent" not in rtxt.lower():
                        continue
        _fp_allowed_core_metrics = frozenset({
            "revenue",
            "cost",
            "gross_profit",
            "gross_margin",
            "operating_income",
            "operating_margin",
            "pretax_income",
            "net_income",
            "adjusted_operating_profit",
            "r&d_expense",
        })
        if sec == "financial_performance" and met not in _fp_allowed_core_metrics and met not in hints_low:
            continue
        if sec == "financial_performance" and met == "r&d_expense":
            rd_explicit_hint = "r&d_expense" in hints_low or "operations_data" in hints_low
            title_clean = _clean_text(request.chapter_title)
            title_wants_rd = bool(re.search(r"研发|研發|\br\s*&\s*d\b|research\s+and\s+development", title_clean, re.I))
            if not rd_explicit_hint and (request.sections_hint is not None or (bool(title_clean) and not title_wants_rd)):
                continue

        # 2D iXBRL Geographic 1D-Total Snap: when a `geographic_markets` revenue fact is anchored
        # to a >=2-dimension (Segment x Geography) cross-cell and the filing has a matching 1D
        # geography-only iXBRL fact for the same (concept, geo_member, start_date, end_date), snap to it.
        if sec == "geographic_markets" and met == "revenue" and _ixbrl_1d_geo_refs:
            g_ref = refs.get(f["_ref_id"])
            if isinstance(g_ref, Mapping) and _clean_text(g_ref.get("kind")) == "ixbrl_fact":
                g_ixm = g_ref.get("ixbrl_meta")
                if isinstance(g_ixm, Mapping):
                    g_dims = g_ixm.get("dimensions")
                    if isinstance(g_dims, Mapping) and len(g_dims) >= 2:
                        geo_mem = ""
                        has_seg_dim = False
                        for ax_k, mv_v in g_dims.items():
                            ax_l = _clean_text(ax_k).lower()
                            if "geograph" in ax_l or "country" in ax_l:
                                geo_mem = _clean_text(mv_v)
                            elif "segment" in ax_l or "product" in ax_l or "business" in ax_l:
                                has_seg_dim = True
                        if geo_mem and has_seg_dim:
                            g_per = g_ixm.get("period") if isinstance(g_ixm.get("period"), Mapping) else {}
                            snap_key = (
                                _clean_text(g_ixm.get("concept")).lower(),
                                geo_mem,
                                _clean_text(g_per.get("start_date"))[:10],
                                _clean_text(g_per.get("end_date"))[:10],
                            )
                            snapped = _ixbrl_1d_geo_refs.get(snap_key)
                            if snapped is not None:
                                snap_rid, snap_ref = snapped
                                if evaluate_ref_source_scope(
                                    snap_ref,
                                    graph="oversea",
                                    section=sec,
                                    metric=met,
                                    form=eff_form,
                                    industry=eff_industry,
                                ).allowed:
                                    snap_ixm = snap_ref.get("ixbrl_meta") or {}
                                    snap_raw_txt = _clean_text(snap_ixm.get("raw_text") or snap_ref.get("text"))
                                    snap_num = _parse_number(snap_raw_txt)
                                    if snap_num is not None:
                                        if snap_ixm.get("sign") == "-" and snap_num > 0:
                                            snap_num = -snap_num
                                        snap_scale = snap_ixm.get("scale")
                                        snap_unit = (
                                            _IXBRL_SCALE_TO_WORD.get(snap_scale, "")
                                            if isinstance(snap_scale, int) and not isinstance(snap_scale, bool)
                                            else f["_unit"]
                                        )
                                        f = dict(f)
                                        f["_ref_id"] = snap_rid
                                        f["_value"] = snap_num
                                        f["_raw_value"] = snap_raw_txt
                                        f["_unit"] = snap_unit or f["_currency"]

        # Structural iXBRL Segment Total-Revenue Snap: when a `business_segments` revenue fact
        # is anchored to `PremiumsEarnedNet` while the exact same `(table_id, context_ref)`
        # carries a larger total segment revenue tag (e.g. `PremiumsEarnedFeesAndOtherRevenue`),
        # snap cleanly to total segment revenue (zero issuer-name hardcoding).
        if sec == "business_segments" and met == "revenue" and _ixbrl_by_tbl_ctx:
            seg_ref = refs.get(f["_ref_id"])
            if isinstance(seg_ref, Mapping) and _clean_text(seg_ref.get("kind")) == "ixbrl_fact":
                s_ixm = seg_ref.get("ixbrl_meta") if isinstance(seg_ref.get("ixbrl_meta"), Mapping) else {}
                s_con = _clean_text(s_ixm.get("concept")).lower()
                s_tid = _clean_text(s_ixm.get("table_id")) or _clean_text(seg_ref.get("dom_id")).split(":", 1)[0].split("#", 1)[0]
                s_ctx = _clean_text(s_ixm.get("context_ref"))
                cur_scaled = _parse_number(s_ixm.get("scaled_value"))
                if s_con.endswith(":premiumsearnednet") and s_tid and s_ctx and cur_scaled is not None and cur_scaled > 0:
                    best_tot: Optional[tuple[Decimal, str, Mapping[str, Any]]] = None
                    for cand_rid, cand_ref in _ixbrl_by_tbl_ctx.get((s_tid, s_ctx), ()):
                        if not evaluate_ref_source_scope(
                            cand_ref,
                            graph="oversea",
                            section=sec,
                            metric=met,
                            form=eff_form,
                            industry=eff_industry,
                        ).allowed:
                            continue
                        c_ixm = cand_ref.get("ixbrl_meta") if isinstance(cand_ref.get("ixbrl_meta"), Mapping) else {}
                        c_con = _clean_text(c_ixm.get("concept")).lower()
                        if "revenue" not in c_con or c_con == s_con:
                            continue
                        c_scaled = _parse_number(c_ixm.get("scaled_value"))
                        if c_scaled is not None and cur_scaled < c_scaled <= cur_scaled * Decimal("1.5"):
                            if best_tot is None or c_scaled > best_tot[0]:
                                best_tot = (c_scaled, cand_rid, cand_ref)
                    if best_tot is not None:
                        _, snap_rid, snap_ref = best_tot
                        snap_ixm = snap_ref.get("ixbrl_meta") or {}
                        snap_raw_txt = _clean_text(snap_ixm.get("raw_text") or snap_ref.get("text"))
                        snap_num = _parse_number(snap_raw_txt)
                        if snap_num is not None:
                            snap_scale = snap_ixm.get("scale")
                            snap_unit = (
                                _IXBRL_SCALE_TO_WORD.get(snap_scale, "")
                                if isinstance(snap_scale, int) and not isinstance(snap_scale, bool)
                                else f["_unit"]
                            )
                            f = dict(f)
                            f["_ref_id"] = snap_rid
                            f["_value"] = snap_num
                            f["_raw_value"] = snap_raw_txt
                            f["_unit"] = snap_unit or f["_currency"]

        pt = _make_oversea_point(f)
        if pt is None:
            continue
        # IFRS/HKFRS statements often print Cost of sales in parentheses as an expense deduction;
        # normalize negative numeric cost to positive magnitude without altering profit/loss signs.
        if met == "cost" and not f["_is_ratio"]:
            cost_num = _parse_number(pt.get("value"))
            if cost_num is not None and cost_num < 0:
                pt["value"] = _format_decimal_plain(abs(cost_num))

        if sec == "business_segments":
            if met == "revenue":
                ent_stripped = _SEG_TRAILING_REVENUE_SUFFIX_RE.sub("", ent).strip()
                if ent_stripped:
                    ent = ent_stripped
            row = segments_map.setdefault(ent, {"segment_name": ent, "name": ent, "revenue": {"periods": []}, "financial_metrics": {}})
            seg_t_key: tuple[Any, ...] = (
                ("table", f["_table_id"])
                if f.get("_table_id")
                else (("page", f["_page"]) if f.get("_page") is not None else ("default",))
            )
            segments_table_keys[ent].add(seg_t_key)
            if met == "revenue":
                # IFRS 8 / HKFRS 8: explicit external-customer revenue takes precedence over
                # total segment revenue (which includes inter-segment sales) for the same period.
                is_external_rev = f["_metric_low"] in _EXTERNAL_REVENUE_ALIASES
                _append_dedup_point(row["revenue"]["periods"], pt, overwrite=is_external_rev)
            else:
                block = row["financial_metrics"].setdefault(met, {"periods": []})
                _append_dedup_point(block["periods"], pt)
        elif sec == "products_services":
            row = products_map.setdefault(ent, {"name": ent, "revenue": {"periods": []}, "financial_metrics": {}})
            p_meta = products_meta.setdefault(ent, {"first_seq": seq_idx, "table_keys": set()})
            t_key: tuple[Any, ...] = (
                ("table", f["_table_id"])
                if f.get("_table_id")
                else (("page", f["_page"]) if f.get("_page") is not None else ("default",))
            )
            p_meta["table_keys"].add(t_key)
            raw_tid = str(f.get("_table_id") or "")
            m_tnum = re.search(r"(\d+)", raw_tid)
            new_tnum = int(m_tnum.group(1)) if m_tnum else None
            p_dedup_key = (ent, met, str(pt.get("period") or ""))
            prev_tnum = products_min_table_num.get(p_dedup_key)
            overwrite_earlier_table = False
            if new_tnum is not None:
                if prev_tnum is None or new_tnum < prev_tnum:
                    overwrite_earlier_table = prev_tnum is not None
                    products_min_table_num[p_dedup_key] = new_tnum
                elif new_tnum > prev_tnum:
                    continue
            if met == "revenue":
                _append_dedup_point(row["revenue"]["periods"], pt, overwrite=overwrite_earlier_table)
            else:
                block = row["financial_metrics"].setdefault(met, {"periods": []})
                _append_dedup_point(block["periods"], pt, overwrite=overwrite_earlier_table)
        elif sec == "geographic_markets":
            row = regions_map.setdefault(
                ent,
                {"region": ent, "name": ent, "revenue": {"periods": []}, "long_lived_assets": {"periods": []}, "financial_metrics": {}},
            )
            if met == "revenue":
                g_r_obj = refs.get(f["_ref_id"])
                g_rk = _clean_text(g_r_obj.get("kind")) if isinstance(g_r_obj, Mapping) else ""
                if g_rk == "html_text":
                    region_has_html_text_rev[ent] = True
                elif g_rk in {"ixbrl_fact", "html_cell", "pdf_cell"}:
                    region_has_table_rev[ent] = True
                _append_dedup_point(row["revenue"]["periods"], pt)
            elif met == "long_lived_assets":
                _append_dedup_point(row["long_lived_assets"]["periods"], pt)
            else:
                block = row["financial_metrics"].setdefault(met, {"periods": []})
                _append_dedup_point(block["periods"], pt)
        elif sec == "financial_performance":
            target_met = met or "revenue"
            block = fin_perf.setdefault(target_met, {"periods": []})
            fp_ref_o = refs.get(f["_ref_id"])
            fp_rk = _clean_text(fp_ref_o.get("kind")) if isinstance(fp_ref_o, Mapping) else ""
            fp_tid = _clean_text(f.get("_table_id"))
            if not fp_tid and isinstance(fp_ref_o, Mapping):
                fp_dom = _clean_text(fp_ref_o.get("dom_id"))
                fp_tid = fp_dom.split("#", 1)[0].split(":", 1)[0] if fp_dom else ""
            if target_met in {"revenue", "operating_income", "net_income"} and fp_tid:
                fp_core_table_ids.add(fp_tid)
            if target_met == "operating_margin":
                fp_op_margin_refs.append((fp_rk, fp_tid))
            overwrite_fp = False
            if target_met == "revenue":
                r_ref = refs.get(f["_ref_id"])
                ix_meta = r_ref.get("ixbrl_meta") if isinstance(r_ref, Mapping) else None
                ix_concept = _clean_text(ix_meta.get("concept")).lower() if isinstance(ix_meta, Mapping) else ""
                is_subline = ("premium" in ix_concept) or ("interestanddividend" in ix_concept)
                is_total_rev = ix_concept.endswith((
                    ":revenues",
                    ":revenuefromcontractwithcustomerexcludingassessedtax",
                    ":salesrevenuenet",
                    ":regulatedandunregulatedoperatingrevenue",
                ))
                fp_pk = (
                    pt.get("period_start") or "",
                    pt.get("period_end") or "",
                    pt.get("period_type") or "",
                    pt.get("period") or "",
                )
                prev_sub = fp_rev_is_subline.get(fp_pk)
                if prev_sub is None:
                    fp_rev_is_subline[fp_pk] = is_subline
                elif is_total_rev or (prev_sub and not is_subline):
                    overwrite_fp = True
                    fp_rev_is_subline[fp_pk] = False
                fp_pk3 = (
                    pt.get("period_start") or "",
                    pt.get("period_end") or "",
                    pt.get("period_type") or "",
                )
                fp_rev_candidates[fp_pk3].append(pt)
            _append_dedup_point(block["periods"], pt, overwrite=overwrite_fp)
        elif sec == "operations_data":
            raw_cat = _clean_text(f.get("category") or "")
            item_name = met if f["_metric_low"] in _OVERSEA_METRIC_MAP else _clean_text(met_raw or f.get("metric_name") or ent or "metric")
            if _is_accounting_summary_ops_noise(ent, item_name, met_raw):
                continue
            ent_compact = re.sub(r"\s+", "", _clean_text(ent).translate(_ADAPTER_TRAD_TO_SIMP).casefold())
            item_compact = re.sub(r"\s+", "", _clean_text(item_name).translate(_ADAPTER_TRAD_TO_SIMP).casefold())
            is_metric_echo_entity = bool(ent_compact and item_compact and ent_compact in item_compact and len(ent_compact) >= 2)
            is_issuer_ent = bool(ent_compact and ent_compact in issuer_norms)
            if ent and ent.casefold() not in _GENERIC_OPS_ENTITIES and not is_metric_echo_entity and not is_issuer_ent:
                cat = ent
            else:
                raw_cat_compact = re.sub(r"\s+", "", raw_cat.translate(_ADAPTER_TRAD_TO_SIMP).casefold())
                if (
                    raw_cat
                    and raw_cat.casefold() not in _GENERIC_OPS_ENTITIES
                    and raw_cat_compact not in issuer_norms
                    and raw_cat_compact not in item_compact
                ):
                    cat = raw_cat
                else:
                    cat = "operations"
            if item_name == cat:
                item_name = raw_cat if (raw_cat and raw_cat != cat) else "value"
            _append_dedup_point(ops_map[(cat, item_name)], pt)

    seg_keys_low = {_clean_text(k).casefold() for k in segments_map}

    # If financial_performance["revenue"] currently holds a single products_services sub-line
    # in a period with >=2 positive products_services revenue lines AND a larger grounded
    # financial_performance["revenue"] candidate was submitted for that period (e.g. bank total
    # 营业收入 vs 净利息收入), promote the larger consolidated revenue point.
    fp_rev_periods = (fin_perf.get("revenue") or {}).get("periods") or []
    for pt_idx, cur_pt in enumerate(fp_rev_periods):
        pk3 = (
            cur_pt.get("period_start") or "",
            cur_pt.get("period_end") or "",
            cur_pt.get("period_type") or "",
        )
        cur_scaled = _oversea_point_scaled_decimal(cur_pt)
        if cur_scaled is None:
            continue
        ps_vals = [
            v
            for row in products_map.values()
            for p in row["revenue"]["periods"]
            if (p.get("period_start") or "", p.get("period_end") or "", p.get("period_type") or "") == pk3
            and (v := _oversea_point_scaled_decimal(p)) is not None
            and v > 0
        ]
        if len(ps_vals) < 2:
            continue
        if not any(abs(cur_scaled - v) <= Decimal("0.001") * max(abs(cur_scaled), Decimal(1)) for v in ps_vals):
            continue
        larger_cands = [
            (cand, cs)
            for cand in fp_rev_candidates.get(pk3, ())
            if (cs := _oversea_point_scaled_decimal(cand)) is not None and cs > cur_scaled
        ]
        if larger_cands:
            ps_sum = sum(ps_vals, Decimal(0))
            best_cand, _ = min(larger_cands, key=lambda pair: (abs(pair[1] - ps_sum), -pair[1]))
            fp_rev_periods[pt_idx] = best_cand

    # Keep pretax_income in financial_performance only when operating_income is not separately disclosed
    if "operating_income" in fin_perf and "pretax_income" in fin_perf:
        fin_perf.pop("pretax_income", None)

    # On business_segments, drop pretax_income only when operating_income is also present on the same segment;
    # keep operating_expenses ONLY on US GAAP segment P&L schedules with positive values, operating_income,
    # no consolidated gross_profit line, and not anchored in a combined "Cost of sales and operating expenses" table
    # (or when explicitly hinted in sections_hint).
    _combined_cogs_opex_re = re.compile(
        r"cost\s+of\s+(?:sales|revenues?|goods\s+sold)\s+and\s+operating\s+expenses",
        re.I,
    )
    _combined_cogs_opex_tables: set[str] = set()
    for r_o in refs.values():
        if not isinstance(r_o, Mapping):
            continue
        r_txt = _clean_text(r_o.get("text"))
        if not r_txt or not _combined_cogs_opex_re.search(r_txt):
            continue
        r_tid = _clean_text(r_o.get("table_id"))
        if not r_tid:
            dom_p = _clean_text(r_o.get("dom_id")).split("#", 1)[0].split(":", 1)[0]
            if re.fullmatch(r"table_\d+", dom_p, re.I):
                r_tid = dom_p
        if r_tid:
            _combined_cogs_opex_tables.add(r_tid)

    hints_low_final = {str(h).strip().lower() for h in (request.sections_hint or ())}
    if (
        is_us_market
        and is_html_ixbrl
        and "operating_margin" in fin_perf
        and "operating_margin" not in hints_low_final
        and fp_core_table_ids
        and fp_op_margin_refs
    ):
        has_valid_fp_om = any(
            rk == "ixbrl_fact" or (rk == "html_cell" and tid in fp_core_table_ids)
            for rk, tid in fp_op_margin_refs
        )
        if not has_valid_fp_om:
            fin_perf.pop("operating_margin", None)
    _fp_has_distinct_gp_and_opinc = False
    if "gross_profit" in fin_perf:
        if "operating_income" not in fin_perf:
            _fp_has_distinct_gp_and_opinc = True
        else:
            gp_by_pk = {
                (p.get("period_start") or "", p.get("period_end") or "", p.get("period_type") or ""): _oversea_point_scaled_decimal(p)
                for p in (fin_perf["gross_profit"].get("periods") or ())
            }
            op_by_pk = {
                (p.get("period_start") or "", p.get("period_end") or "", p.get("period_type") or ""): _oversea_point_scaled_decimal(p)
                for p in (fin_perf["operating_income"].get("periods") or ())
            }
            common_fp_pk = [pk for pk in gp_by_pk if pk in op_by_pk and gp_by_pk[pk] is not None and op_by_pk[pk] is not None]
            if not common_fp_pk or any(gp_by_pk[pk] != op_by_pk[pk] for pk in common_fp_pk):
                _fp_has_distinct_gp_and_opinc = True

    for seg_k_name, row in segments_map.items():
        fm = row["financial_metrics"]
        if "operating_income" in fm and "pretax_income" in fm:
            fm.pop("pretax_income", None)
        if (
            is_us_market
            and "operating_income" in fin_perf
            and "pretax_income" in fm
            and "operating_income" not in fm
            and "pretax_income" not in hints_low_final
        ):
            fm.pop("pretax_income", None)
        # A-share MD&A 分行业/分产品 tables print 营业收入/营业成本/毛利率 (never segment operating_income).
        if (
            is_a_market
            and "cost" in fm
            and "gross_margin" in fm
            and "operating_income" in fm
            and "operating_income" not in hints_low_final
        ):
            fm.pop("operating_income", None)
        # US GAAP retail/dealership segment schedules sometimes disclose Gross Profit (rev - cost)
        # without segment Operating Income; drop mislabeled gross-profit-as-operating_income and cost.
        if (
            is_us_market
            and _fp_has_distinct_gp_and_opinc
            and "cost" in fm
            and "operating_income" in fm
            and "cost" not in hints_low_final
        ):
            s_rev_m = {
                (p.get("period_start") or "", p.get("period_end") or "", p.get("period_type") or ""): _oversea_point_scaled_decimal(p)
                for p in (row["revenue"].get("periods") or ())
            }
            s_cost_m = {
                (p.get("period_start") or "", p.get("period_end") or "", p.get("period_type") or ""): _oversea_point_scaled_decimal(p)
                for p in (fm["cost"].get("periods") or ())
            }
            s_op_m = {
                (p.get("period_start") or "", p.get("period_end") or "", p.get("period_type") or ""): _oversea_point_scaled_decimal(p)
                for p in (fm["operating_income"].get("periods") or ())
            }
            common_s_pk = [
                pk
                for pk in s_rev_m
                if pk in s_cost_m
                and pk in s_op_m
                and s_rev_m[pk] is not None
                and s_rev_m[pk] > 0
                and s_cost_m[pk] is not None
                and s_op_m[pk] is not None
            ]
            if common_s_pk and all(
                abs((s_rev_m[pk] - s_cost_m[pk]) - s_op_m[pk]) <= Decimal("0.002") * abs(s_rev_m[pk])  # type: ignore[operator]
                for pk in common_s_pk
            ):
                fm.pop("operating_income", None)
                fm.pop("cost", None)
        if is_us_market and "cost" in fm and "cost" not in hints_low_final:
            fm.pop("cost", None)
        if "operating_expenses" in fm and "operating_expenses" not in hints_low_final:
            opex_pts = (fm.get("operating_expenses") or {}).get("periods") or []
            all_pos = bool(opex_pts) and all(
                (v := _parse_number(p.get("value"))) is not None and v > 0
                for p in opex_pts
            )
            seg_in_combined_cogs_tbl = any(
                tk[0] == "table" and tk[1] in _combined_cogs_opex_tables
                for tk in segments_table_keys.get(seg_k_name, set())
            )
            if not (
                is_us_market
                and "operating_income" in fm
                and all_pos
                and "gross_profit" not in fin_perf
                and not seg_in_combined_cogs_tbl
            ):
                fm.pop("operating_expenses", None)

    # Structural orphan cost guard on products_services: drop cost points lacking same-period revenue
    # (when the row has revenue on other periods; pure cost-only rows are handled by the positive-cost guard below).
    for prow in products_map.values():
        pfm = prow.get("financial_metrics") or {}
        if "cost" not in pfm:
            continue
        rev_pks = {
            (p.get("period_start") or "", p.get("period_end") or "", p.get("period_type") or "")
            for p in (prow.get("revenue") or {}).get("periods") or ()
        }
        if not rev_pks:
            continue
        kept_costs = [
            cpt
            for cpt in pfm["cost"].get("periods") or ()
            if (cpt.get("period_start") or "", cpt.get("period_end") or "", cpt.get("period_type") or "") in rev_pks
        ]
        if kept_costs:
            pfm["cost"]["periods"] = kept_costs
        else:
            pfm.pop("cost", None)

    # Table-Partitioned geographic_markets vs html_text Prose Sub-Country Drop:
    # When table-backed (ixbrl_fact/html_cell/pdf_cell) geographic_markets already partition >=98%
    # of consolidated revenue on common periods, drop redundant html_text-only prose sub-countries.
    if regions_map and any(region_has_table_rev.values()) and any(
        region_has_html_text_rev.get(rk) and not region_has_table_rev.get(rk) for rk in regions_map
    ):
        fp_rev_geo_pk: dict[tuple[str, str, str], Decimal] = {}
        for pt in (fin_perf.get("revenue") or {}).get("periods") or ():
            pv = _oversea_point_scaled_decimal(pt)
            if pv is not None and pv > 0:
                fp_rev_geo_pk[(pt.get("period_start") or "", pt.get("period_end") or "", pt.get("period_type") or "")] = pv
        if fp_rev_geo_pk:
            tbl_geo_sum: dict[tuple[str, str, str], Decimal] = defaultdict(Decimal)
            for rk, rrow in regions_map.items():
                if not region_has_table_rev.get(rk):
                    continue
                for pt in (rrow.get("revenue") or {}).get("periods") or ():
                    rv = _oversea_point_scaled_decimal(pt)
                    if rv is not None and rv > 0:
                        tbl_geo_sum[(pt.get("period_start") or "", pt.get("period_end") or "", pt.get("period_type") or "")] += rv
            common_g_pks = [pk for pk in fp_rev_geo_pk if pk in tbl_geo_sum]
            if common_g_pks and all(
                Decimal("0.98") * fp_rev_geo_pk[pk] <= tbl_geo_sum[pk] <= Decimal("1.02") * fp_rev_geo_pk[pk]
                for pk in common_g_pks
            ):
                for rk in list(regions_map.keys()):
                    if region_has_html_text_rev.get(rk) and not region_has_table_rev.get(rk):
                        regions_map.pop(rk, None)

    # Zero-activity cost/gross_margin placeholder guard on revenue-bearing rows
    for row in segments_map.values():
        _drop_zero_placeholder_cost_and_margin(row["revenue"]["periods"], row["financial_metrics"])
    for row in products_map.values():
        _drop_zero_placeholder_cost_and_margin(row["revenue"]["periods"], row["financial_metrics"])
    for row in regions_map.values():
        _drop_zero_placeholder_cost_and_margin(row["revenue"]["periods"], row["financial_metrics"])
    _drop_zero_placeholder_cost_and_margin((fin_perf.get("revenue") or {}).get("periods", []), fin_perf)

    # Cross-subsession business_segments -> products_services deduplication
    seg_rev_by_norm: dict[str, set[tuple[str, Decimal]]] = defaultdict(set)
    for seg_name, seg_row in segments_map.items():
        norm_seg = _clean_text(seg_name).casefold()
        for pt in seg_row["revenue"]["periods"]:
            pe = pt.get("period_end") or ""
            scaled = _oversea_point_scaled_decimal(pt)
            if pe and scaled is not None:
                seg_rev_by_norm[norm_seg].add((pe, scaled))

    deduped_seg_prod_names_low: set[str] = set()
    if seg_rev_by_norm:
        for prod_name in list(products_map.keys()):
            norm_prod = _clean_text(prod_name).casefold()
            seg_pairs = seg_rev_by_norm.get(norm_prod)
            if not seg_pairs:
                continue
            prod_periods = products_map[prod_name]["revenue"]["periods"]
            if any(
                (pt.get("period_end") or "", _oversea_point_scaled_decimal(pt)) in seg_pairs
                for pt in prod_periods
            ):
                products_map.pop(prod_name, None)
                products_meta.pop(prod_name, None)
                deduped_seg_prod_names_low.add(norm_prod)

    # Same-table ASC 280 sub-segment promotion: when >=2 "<Parent Segment> - <Sub-segment>" rows
    # in products_map are physically anchored in the exact same segment table as a reportable parent
    # segment carrying operating_income AND sum to that parent segment's revenue across common positive
    # periods, promote them cleanly into business_segments before sub-channel subsumption runs.
    for seg_name, seg_row in list(segments_map.items()):
        if "operating_income" not in seg_row["financial_metrics"]:
            continue
        seg_real_tkeys = {tk for tk in segments_table_keys.get(seg_name, set()) if tk != ("default",)}
        if not seg_real_tkeys:
            continue
        seg_low = _clean_text(seg_name).casefold()
        seg_compound_parts = {
            tok.strip()
            for tok in re.split(r"\s+(?:and|&)\s+|[、/]", seg_low)
            if tok.strip()
        }
        has_compound_seg = len(seg_compound_parts) >= 2
        seg_rev_map: dict[tuple[str, str, str], Decimal] = {}
        for pt in seg_row["revenue"]["periods"]:
            sv = _oversea_point_scaled_decimal(pt)
            if sv is not None and sv > 0:
                seg_rev_map[(pt.get("period_start") or "", pt.get("period_end") or "", pt.get("period_type") or "")] = sv
        if not seg_rev_map:
            continue
        cands: list[str] = []
        cand_rev_maps: dict[str, dict[tuple[str, str, str], Decimal]] = {}
        for p_name, p_row in products_map.items():
            p_tkeys = set((products_meta.get(p_name) or {}).get("table_keys") or set())
            if not (p_tkeys & seg_real_tkeys):
                continue
            p_low = _clean_text(p_name).casefold()
            parts = re.split(r"\s*[-—–]\s*", p_low, maxsplit=1)
            is_prefixed_child = len(parts) == 2 and parts[0].strip() == seg_low and bool(parts[1].strip())
            is_compound_child = has_compound_seg and p_low in seg_compound_parts
            if not (is_prefixed_child or is_compound_child):
                continue
            pm: dict[tuple[str, str, str], Decimal] = {}
            for pt in p_row["revenue"]["periods"]:
                pv = _oversea_point_scaled_decimal(pt)
                if pv is not None:
                    pm[(pt.get("period_start") or "", pt.get("period_end") or "", pt.get("period_type") or "")] = pv
            if pm:
                cands.append(p_name)
                cand_rev_maps[p_name] = pm
        if len(cands) < 2:
            continue
        common_p = [pk for pk in seg_rev_map if all(pk in cand_rev_maps[c] for c in cands)]
        if not common_p:
            continue
        if all(
            abs(sum((cand_rev_maps[c][pk] for c in cands), Decimal(0)) - seg_rev_map[pk])
            <= Decimal("0.005") * abs(seg_rev_map[pk])
            for pk in common_p
        ):
            for c_name in cands:
                prow = products_map.pop(c_name)
                products_meta.pop(c_name, None)
                if c_name not in segments_map:
                    segments_map[c_name] = {
                        "segment_name": c_name,
                        "name": c_name,
                        "revenue": prow["revenue"],
                        "financial_metrics": prow["financial_metrics"],
                    }

    # 2D Segment x Region cross-cell filter on products_services (structural via _is_geographic_segment_label)
    if segments_map and products_map:
        _seg_low_set = {_clean_text(k).casefold() for k in segments_map}
        _reg_low_set = {_clean_text(k).casefold() for k in regions_map}

        def _is_2d_seg_geo_key(pn: str) -> bool:
            pl = _clean_text(pn).casefold()
            pts = re.split(r"\s*[-—–]\s*", pl, maxsplit=1)
            return (
                len(pts) == 2
                and pts[0].strip() in _seg_low_set
                and bool(pts[1].strip())
                and (pts[1].strip() in _reg_low_set or _is_geographic_segment_label(pts[1].strip()))
            )

        _has_non_geo_prod_rows = any(not _is_2d_seg_geo_key(pn) for pn in products_map)
        for p_name in list(products_map.keys()):
            p_low = _clean_text(p_name).casefold()
            parts = re.split(r"\s*[-—–]\s*", p_low, maxsplit=1)
            if len(parts) != 2:
                continue
            seg_p, sub_p = parts[0].strip(), parts[1].strip()
            if seg_p not in _seg_low_set or not sub_p:
                continue
            if sub_p in _reg_low_set or ((bool(regions_map) or _has_non_geo_prod_rows) and _is_geographic_segment_label(sub_p)):
                products_map.pop(p_name, None)
                products_meta.pop(p_name, None)

    # Indented sub-channel partition & preceding segment-subtotal child guard on products_services
    seg_revs_by_low: dict[str, dict[tuple[str, str, str], Decimal]] = {}
    for seg_name, seg_row in segments_map.items():
        seg_low = _clean_text(seg_name).casefold()
        if seg_low not in deduped_seg_prod_names_low:
            continue
        s_map: dict[tuple[str, str, str], Decimal] = {}
        for pt in seg_row["revenue"]["periods"]:
            s_val = _oversea_point_scaled_decimal(pt)
            if s_val is not None:
                s_pk = (pt.get("period_start") or "", pt.get("period_end") or "", pt.get("period_type") or "")
                s_map[s_pk] = s_val
        if s_map:
            seg_revs_by_low[seg_low] = s_map
    _drop_redundant_subchannel_products(
        products_map,
        products_meta,
        segment_names_low=frozenset(_clean_text(k).casefold() for k in segments_map),
        filtered_other_product_revs=filtered_other_product_revs,
        segment_revs_by_low=seg_revs_by_low,
    )
    if "cost" not in fin_perf and segments_map:
        for prod_name, prod_row in products_map.items():
            if _clean_text(prod_name).casefold() in seg_keys_low:
                prod_row["financial_metrics"].pop("cost", None)

    # Clean up empty blocks so compilers never see empty noise
    # Fix E: Route non-US (IFRS 8 / HKFRS 8 / CAS 35) geographic reportable segments
    # (e.g. 东南亚/中国/新市场, 中国内地/香港/泰国/新加坡/马来西亚) to geographic_markets when regions_map is empty.
    # US GAAP ASC 280 geographic operating segments (e.g. Americas/Europe/Greater China) stay in business_segments.
    _has_profit_bearing_segs = any(
        "net_income" in s["financial_metrics"]
        for s in segments_map.values()
    )
    if (
        not regions_map
        and len(segments_map) >= 2
        and not is_us_market
        and not _has_profit_bearing_segs
        and "business_segments" not in hints_low_final
    ):
        geo_keys = [k for k in segments_map if _is_geographic_segment_label(k)]
        if len(geo_keys) / len(segments_map) >= 0.6:
            for gk in list(segments_map.keys()):
                seg_row = segments_map.pop(gk)
                regions_map[gk] = {
                    "region": seg_row["name"],
                    "name": seg_row["name"],
                    "revenue": seg_row["revenue"],
                    "long_lived_assets": {"periods": []},
                    "financial_metrics": seg_row["financial_metrics"],
                }

    # Fix F: On non-financial industrial issuers, drop minor (<3% of total revenue) statutory
    # captive-finance sub-lines (利息收入/已赚保费/手续费及佣金收入) when core products_services
    # already account for >=90% of consolidated revenue.
    if products_map and not _FINANCIAL_ISSUER_NAME_RE.search(_clean_text(request.issuer_name).translate(_ADAPTER_TRAD_TO_SIMP)):
        _captive_fin_labels = frozenset({"利息收入", "已赚保费", "手续费及佣金收入"})
        fp_rev_by_pk: dict[tuple[str, str, str], Decimal] = {}
        for pt in (fin_perf.get("revenue") or {}).get("periods") or ():
            pv = _oversea_point_scaled_decimal(pt)
            if pv is not None and pv > 0:
                pk3 = (pt.get("period_start") or "", pt.get("period_end") or "", pt.get("period_type") or "")
                fp_rev_by_pk[pk3] = pv
        if fp_rev_by_pk:
            non_fin_sum_by_pk: dict[tuple[str, str, str], Decimal] = defaultdict(Decimal)
            for pname, prow in products_map.items():
                p_simp = _clean_text(pname).translate(_ADAPTER_TRAD_TO_SIMP)
                if p_simp in _captive_fin_labels:
                    continue
                for pt in prow["revenue"]["periods"]:
                    pv = _oversea_point_scaled_decimal(pt)
                    if pv is not None and pv > 0:
                        pk3 = (pt.get("period_start") or "", pt.get("period_end") or "", pt.get("period_type") or "")
                        non_fin_sum_by_pk[pk3] += pv
            for pname in list(products_map.keys()):
                p_simp = _clean_text(pname).translate(_ADAPTER_TRAD_TO_SIMP)
                if p_simp not in _captive_fin_labels:
                    continue
                kept_pts: list[dict[str, Any]] = []
                for pt in products_map[pname]["revenue"]["periods"]:
                    pk3 = (pt.get("period_start") or "", pt.get("period_end") or "", pt.get("period_type") or "")
                    tot_v = fp_rev_by_pk.get(pk3)
                    pv = _oversea_point_scaled_decimal(pt)
                    if (
                        tot_v is not None
                        and pv is not None
                        and non_fin_sum_by_pk.get(pk3, Decimal(0)) >= Decimal("0.90") * tot_v
                        and abs(pv) < Decimal("0.03") * tot_v
                    ):
                        continue
                    kept_pts.append(pt)
                products_map[pname]["revenue"]["periods"] = kept_pts
                if not kept_pts and not products_map[pname]["financial_metrics"]:
                    products_map.pop(pname, None)

    # Enforce IFRS 8 / HKFRS 8 / CAS rule deterministically: on HK/A filings where geographic_markets
    # is empty and ALL reportable business_segments (>=2) are pure sovereign countries/regions,
    # promote them cleanly into geographic_markets.
    if (
        _clean_text(request.market).upper() in {"HK", "A"}
        and not regions_map
        and not _has_profit_bearing_segs
        and len(segments_map) >= 2
        and all(
            bool(_PURE_GEO_MARKET_NAME_RE.match(_clean_text(k).translate(_ADAPTER_TRAD_TO_SIMP)))
            for k in segments_map
        )
    ):
        for seg_k, seg_row in segments_map.items():
            regions_map[seg_k] = {
                "region": seg_k,
                "name": seg_k,
                "revenue": seg_row["revenue"],
                "long_lived_assets": {"periods": []},
                "financial_metrics": seg_row["financial_metrics"],
            }
        segments_map.clear()

    # Drop CSRC 成本分析表 cost-input element rows (e.g. 酒类-人工工资 / 制造费用) AND pure cost-only
    # positive liability interest-expense rows (e.g. Bank deposits / Long-term debt with 0 revenue) in products_services.
    for pname in list(products_map.keys()):
        prow = products_map[pname]
        if not prow["revenue"]["periods"]:
            _cost_pts = (prow["financial_metrics"].get("cost") or {}).get("periods") or ()
            _has_pos_cost = any((v := _parse_number(p.get("value"))) is not None and v > 0 for p in _cost_pts)
            if _OVERSEA_COST_ELEMENT_ENTITY_RE.search(_clean_text(pname)) or (
                "cost" not in hints_low_final
                and bool(prow["financial_metrics"])
                and set(prow["financial_metrics"].keys()) <= {"cost"}
                and _has_pos_cost
            ):
                products_map.pop(pname, None)
                products_meta.pop(pname, None)

    # Deduplicate redundant <Segment> - <Region> cross-tab entries in geographic_markets when
    # >= 2 plain company-wide geographic entries already exist in regions_map.
    if len(regions_map) >= 3 and segments_map:
        seg_prefixes_low = {
            re.sub(r"\s+", " ", _clean_text(s).translate(_ADAPTER_TRAD_TO_SIMP)).casefold()
            for s in segments_map
            if _clean_text(s)
        }
        plain_geo_keys: list[str] = []
        seg_prefixed_geo_keys: list[str] = []
        for rk in regions_map:
            rk_norm = re.sub(r"\s+", " ", _clean_text(rk).translate(_ADAPTER_TRAD_TO_SIMP)).casefold()
            parts = re.split(r"\s*[-—–]\s*", rk_norm, maxsplit=1)
            if len(parts) == 2 and parts[0].strip() in seg_prefixes_low and parts[1].strip():
                seg_prefixed_geo_keys.append(rk)
            else:
                plain_geo_keys.append(rk)
        if len(plain_geo_keys) >= 2 and seg_prefixed_geo_keys:
            for rk in seg_prefixed_geo_keys:
                regions_map.pop(rk, None)

    # Undated current-period MD&A table period re-anchoring (e.g. A-share CSRC single-period
    # 主营业务分行业/分产品/分地区 tables mis-dated to T-1 when T is report_period_end and sum matches rev[T]).
    req_pe_str = _clean_text(request.report_period_end)[:10]
    m_rpe = _ISO_DATE_RE.match(req_pe_str)
    if m_rpe and "revenue" in fin_perf:
        cur_yr = int(m_rpe.group(1))
        prev_pe_str = f"{cur_yr - 1}-{m_rpe.group(2)}-{m_rpe.group(3)}"
        cur_ps_str = _clean_text(period_context.get("report_period_start"))[:10]
        cur_pt_kind = _clean_text(period_context.get("report_period_kind")) or "FY"
        fp_rev_by_pe: dict[str, Decimal] = {}
        for fp_pt in fin_perf["revenue"].get("periods") or ():
            f_pe = _clean_text(fp_pt.get("period_end"))[:10]
            f_v = _oversea_point_scaled_decimal(fp_pt)
            if f_pe and f_v is not None and f_v > 0:
                fp_rev_by_pe[f_pe] = f_v
        rev_cur = fp_rev_by_pe.get(req_pe_str)
        rev_prev = fp_rev_by_pe.get(prev_pe_str)
        if rev_cur is not None and rev_cur > 0:
            for sec_map in (products_map, regions_map):
                if len(sec_map) < 2:
                    continue
                all_pes: set[str] = set()
                sum_prev_rev = Decimal(0)
                for item_row in sec_map.values():
                    for p_obj in item_row["revenue"].get("periods") or ():
                        pe_i = _clean_text(p_obj.get("period_end"))[:10]
                        if pe_i:
                            all_pes.add(pe_i)
                        if pe_i == prev_pe_str:
                            dv = _oversea_point_scaled_decimal(p_obj)
                            if dv is not None:
                                sum_prev_rev += dv
                if all_pes == {prev_pe_str} and sum_prev_rev > 0:
                    err_cur = abs(sum_prev_rev - rev_cur) / rev_cur
                    err_prev = (abs(sum_prev_rev - rev_prev) / rev_prev) if (rev_prev and rev_prev > 0) else Decimal("99")
                    if err_cur <= Decimal("0.08") and err_cur < err_prev:
                        new_per_str = format_compiler_period(cur_ps_str, req_pe_str, cur_pt_kind, "")
                        for item_row in sec_map.values():
                            for p_obj in item_row["revenue"].get("periods") or ():
                                if _clean_text(p_obj.get("period_end"))[:10] == prev_pe_str:
                                    if cur_ps_str:
                                        p_obj["period_start"] = cur_ps_str
                                    p_obj["period_end"] = req_pe_str
                                    p_obj["period"] = new_per_str
                            for fm_blk in (item_row.get("financial_metrics") or {}).values():
                                for p_obj in (fm_blk.get("periods") or ()) if isinstance(fm_blk, Mapping) else ():
                                    if _clean_text(p_obj.get("period_end"))[:10] == prev_pe_str:
                                        if cur_ps_str:
                                            p_obj["period_start"] = cur_ps_str
                                        p_obj["period_end"] = req_pe_str
                                        p_obj["period"] = new_per_str

    business_segments: list[dict[str, Any]] = []
    for row in segments_map.values():
        cleaned = {"segment_name": row["segment_name"], "name": row["name"]}
        if row["revenue"]["periods"]:
            cleaned["revenue"] = row["revenue"]
        if row["financial_metrics"]:
            cleaned["financial_metrics"] = row["financial_metrics"]
        if "revenue" in cleaned or "financial_metrics" in cleaned:
            business_segments.append(cleaned)

    products_services: list[dict[str, Any]] = []
    for row in products_map.values():
        cleaned = {"name": row["name"]}
        if row["revenue"]["periods"]:
            cleaned["revenue"] = row["revenue"]
        if row["financial_metrics"]:
            cleaned["financial_metrics"] = row["financial_metrics"]
        if "revenue" in cleaned or "financial_metrics" in cleaned:
            products_services.append(cleaned)

    geographic_markets: list[dict[str, Any]] = []
    for row in regions_map.values():
        cleaned = {"region": row["region"], "name": row["name"]}
        if row["revenue"]["periods"]:
            cleaned["revenue"] = row["revenue"]
        if row["long_lived_assets"]["periods"]:
            cleaned["long_lived_assets"] = row["long_lived_assets"]
        if row["financial_metrics"]:
            cleaned["financial_metrics"] = row["financial_metrics"]
        if "revenue" in cleaned or "long_lived_assets" in cleaned or "financial_metrics" in cleaned:
            geographic_markets.append(cleaned)

    ops_by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (cat, item_name), pts in ops_map.items():
        if pts:
            ops_by_cat[cat].append({"name": item_name, "periods": pts})
    operations_data = [{"category": cat, "items": items} for cat, items in ops_by_cat.items()]

    return {
        "doc_id": _clean_text(request.doc_id),
        "period_context": period_context,
        "business_segments": business_segments,
        "geographic_markets": geographic_markets,
        "products_services": products_services,
        "financial_performance": fin_perf,
        "operations_data": operations_data,
        "supply_chain": {
            "customers": list(customers_map.values()),
            "suppliers": list(suppliers_map.values()),
        },
    }


# ---------------------------------------------------------------------------
# Public Entrypoint & Per-Page Grouping
# ---------------------------------------------------------------------------


_REF_NUM_TOK_RE = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")


def _dedup_same_ref_duplicate_period_hallucinations(
    calibrated: list[dict[str, Any]],
    ref_map: Mapping[str, Mapping[str, Any]],
    request: SourceExtractionRequest,
) -> list[dict[str, Any]]:
    """Drop comparative-period hallucination duplicates anchored to the exact same single-occurrence cell/prose ref."""
    if len(calibrated) < 2:
        return calibrated
    filing_pe = _clean_text(request.report_period_end)[:10]
    groups: dict[tuple[str, str, str, str, Decimal], list[int]] = defaultdict(list)
    for idx, cf in enumerate(calibrated):
        rid = _clean_text(cf.get("_ref_id"))
        pe = _clean_text(cf.get("_period_end"))
        if not rid or not pe:
            continue
        val_num = _parse_number(cf.get("_value"))
        if val_num is None or val_num == 0:
            continue
        key = (
            str(cf.get("_section") or ""),
            str(cf.get("_entity") or "").casefold(),
            str(cf.get("_metric_low") or ""),
            rid,
            abs(val_num).normalize(),
        )
        groups[key].append(idx)

    drop_indices: set[int] = set()
    for (_sec, _ent, _met, rid, norm_abs), idxs in groups.items():
        if len(idxs) < 2:
            continue
        distinct_pes = {calibrated[i].get("_period_end") for i in idxs}
        if len(distinct_pes) < 2:
            continue
        ref_obj = ref_map.get(rid)
        if not isinstance(ref_obj, Mapping):
            continue
        ref_txt = str(ref_obj.get("text") or "")
        if not ref_txt:
            continue
        # Count how many printed numeric tokens in ref_txt match either |val_num| or |raw_value|
        target_nums: set[Decimal] = {norm_abs}
        raw_n = _parse_number(calibrated[idxs[0]].get("_raw_value"))
        if raw_n is not None and raw_n != 0:
            target_nums.add(abs(raw_n).normalize())
        occ = 0
        for tok in _REF_NUM_TOK_RE.findall(ref_txt):
            tn = _parse_number(tok)
            if tn is not None and abs(tn).normalize() in target_nums:
                occ += 1
        if occ > 1:
            continue
        # Single occurrence in source text -> keep ONLY the filing's current period_end (or latest period_end)
        keep_idx = next(
            (i for i in idxs if filing_pe and calibrated[i].get("_period_end") == filing_pe),
            max(idxs, key=lambda i: str(calibrated[i].get("_period_end") or "")),
        )
        for i in idxs:
            if i != keep_idx:
                drop_indices.add(i)

    if not drop_indices:
        return calibrated
    return [cf for idx, cf in enumerate(calibrated) if idx not in drop_indices]


def compile_committed_facts_to_graph_json(
    graph: str,
    committed_facts: Sequence[Mapping[str, Any]],
    evidence_refs: Sequence[Mapping[str, Any]],
    request: SourceExtractionRequest,
    *,
    ixbrl_period_registry: Optional[Mapping[tuple[str, str], str]] = None,
) -> dict[str, Any]:
    """Deterministically synthesize compiler-ready JSON for ``supply``, ``capacity``, or ``oversea``."""
    g = _clean_text(graph or request.graph).lower()
    if g not in {"supply", "capacity", "oversea"}:
        raise ValueError(f"Unsupported graph: {graph!r}")

    eff_ixbrl_reg = (
        ixbrl_period_registry
        if ixbrl_period_registry is not None
        else _get_request_ixbrl_period_registry(request)
    )
    ref_map = _build_ref_map(evidence_refs)
    calibrated = [
        cf
        for f in (committed_facts or ())
        if isinstance(f, Mapping)
        and not (cf := _calibrate_fact(f, ref_map, request, ixbrl_period_registry=eff_ixbrl_reg)).get("_drop_blank")
    ]
    calibrated = _dedup_same_ref_duplicate_period_hallucinations(calibrated, ref_map, request)
    _disambiguate_colliding_table_entities(calibrated, ref_map)
    period_context = _build_period_context(request, calibrated)

    if g == "supply":
        raw_out = _build_supply_json(calibrated, request, period_context, ref_map=ref_map)
    elif g == "capacity":
        raw_out = _build_capacity_json(calibrated, request, period_context, ref_map=ref_map)
    else:
        raw_out = _build_oversea_json(calibrated, request, period_context, ref_map=ref_map)
    out = apply_contract_to_compiler_data(
        g,
        raw_out,
        market=request.market,
        form_type=request.form_type,
        report_period_end=request.report_period_end,
        issuer_name=request.issuer_name,
    )
    if g == "capacity" and isinstance(out, dict):
        pctx_out = out.get("period_context")
        cap_out = out.get("capacity_data")
        if isinstance(pctx_out, dict) and isinstance(pctx_out.get("periods"), list) and isinstance(cap_out, Mapping):
            active_pairs = {
                (_clean_text(r.get("period_start"))[:10], _clean_text(r.get("period_end"))[:10])
                for rlist in cap_out.values()
                if isinstance(rlist, list)
                for r in rlist
                if isinstance(r, Mapping)
            }
            if active_pairs:
                filtered_periods = [
                    p
                    for p in pctx_out["periods"]
                    if not (
                        isinstance(p, Mapping)
                        and _clean_text(p.get("period_type")).upper() != "POINT"
                        and p.get("period_months") is None
                        and (_clean_text(p.get("period_start"))[:10], _clean_text(p.get("period_end"))[:10]) not in active_pairs
                    )
                ]
                if filtered_periods:
                    pctx_out["periods"] = filtered_periods
                elif pctx_out.get("report_period_start") and pctx_out.get("report_period_end"):
                    pctx_out["periods"] = [{
                        "period_start": pctx_out["report_period_start"],
                        "period_end": pctx_out["report_period_end"],
                        "period_type": pctx_out.get("report_period_kind") or "YTD",
                        "period_months": pctx_out.get("report_period_months"),
                        "period_weeks": pctx_out.get("report_period_weeks"),
                        "fiscal_year_label": pctx_out.get("fiscal_year_label"),
                    }]
    return out


def build_per_page_outputs(
    graph: str,
    committed_facts: Sequence[Mapping[str, Any]],
    evidence_refs: Sequence[Mapping[str, Any]],
    request: SourceExtractionRequest,
    *,
    requested_pages: Sequence[int] = (),
) -> tuple[dict[int, list[dict[str, Any]]], dict[int, dict[str, Any]]]:
    """Group committed facts by 1-indexed source page and build page-scoped compiler JSONs."""
    ref_map = _build_ref_map(evidence_refs)
    fact_page_map: dict[int, list[dict[str, Any]]] = defaultdict(list)

    for raw_fact in committed_facts or ():
        if not isinstance(raw_fact, Mapping):
            continue
        pg = _resolve_fact_page(raw_fact, ref_map)
        if pg is not None and pg > 0:
            fact_page_map[pg].append(dict(raw_fact))

    all_pages = sorted(set(fact_page_map.keys()) | {int(p) for p in requested_pages if int(p) > 0})
    per_page_compiler_data: dict[int, dict[str, Any]] = {}
    for pg in all_pages:
        pg_facts = fact_page_map.get(pg, [])
        per_page_compiler_data[pg] = compile_committed_facts_to_graph_json(
            graph,
            pg_facts,
            evidence_refs,
            request,
        )

    return dict(sorted(fact_page_map.items())), per_page_compiler_data

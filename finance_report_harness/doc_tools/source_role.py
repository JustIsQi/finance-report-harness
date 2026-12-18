"""Table/paragraph-level evidence roles for extraction-contract-v2.0 (SC-1..6).

Callers pass the nearest table heading and structural headers, never page or
chapter text. Unknown evidence is explicitly reviewable, never auto-deleted.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional


@dataclass(frozen=True)
class Role:
    name: str
    rule: str
    decision: str


@dataclass(frozen=True)
class BlockSourceRole:
    role: Role
    source_role: str
    source_title: str
    decision: str
    source_scope_hint: str
    allowed_sections: tuple[str, ...] = ()
    rule: str = "SC-1"
    inherited: bool = False
    is_non_pnl_statement: bool = False


@dataclass(frozen=True)
class SourceScopeEvaluation:
    allowed: bool
    decision: str
    source_role: str
    source_title: str
    rule: str
    code: Optional[str] = None
    reason: Optional[str] = None
    fp_advisory_warning: Optional[str] = None


UNKNOWN = Role("unknown", "SC-1", "review")
_FINANCE = re.compile(
    r"银行|銀行|证券|證券|保险|保險|非银金融|bank|insur|brokerage|lending|investment management", re.I
)
_NON_FINANCIAL_RE = re.compile(r"\bnon[-\s]?financial\b|非金融", re.I)
_EXHIBIT = re.compile(r"\b(?:exhibits?\b|ex[- ])\s*[-.:]?\s*(\d+(?:\.\d+)*)?", re.I)
_EXHIBIT_PROSE_FALSE_POSITIVE = re.compile(r"\btable\s+exhibits\b|\bexhibits\s+(?:our|its|their)\b", re.I)
_STATEMENT = re.compile(
    r"(?:母公司|合并|合併|綜合|综合|公司)?(?:利[润潤]|[損损]益(?:及其他[綜综]合收益)?|收益|"
    r"[綜综]合收益|[资資][产產][负負][债債]|[财財][务務][状狀][况況]|[现現]金流量|(?:股[东東]|所有者)?[权權]益[变變][动動])表"
    r"(?![项項]目|分析|[补補]充|情況分析|情况分析|主要)"
    r"|statements? of (?:consolidated )?(?:comprehensive |financial )?(?:operations|income|earnings|loss|profit|"
    r"cash flows?|financial position|changes in .*?equity|(?:stockholders[’']?|shareholders[’']?) equity)"
    r"|balance sheets?|(?:consolidated |condensed |parent company )?(?:income|cash flow) statements?",
    re.I,
)
_NON_PNL_STATEMENT_RE = re.compile(
    r"(?:母公司|合并|合併|綜合|综合|公司)?(?:[资資][产產][负負][债債]|[财財][务務][状狀][况況]|[现現]金流量|"
    r"(?:股[东東]|所有者)?[权權]益[变變][动動])表(?![项項]目|分析|情況分析|情况分析|主要)"
    r"|balance sheets?|statements? of (?:consolidated )?(?:financial position|cash flows?|"
    r"changes in .*?equity|(?:stockholders[’']?|shareholders[’']?) equity)"
    r"|(?:consolidated |condensed |parent company )?cash flow statements?",
    re.I,
)
_PARENT_MARKER_RE = re.compile(r"母公司|parent company|separate statement|unconsolidated", re.I)
_PARENT_NOTES_START_RE = re.compile(r"母公司(?:财务|會計|会计|財務)?[报報]表[项項]目注[释釋]", re.I)
_SUMMARY = re.compile(
    r"主要[会會][计計][数數][据據]|主要[财財][务務]指[标標]|分季度主要[财財][务務]|非[经經]常性[损損]益|[财財][务務](?:摘要|概要|概[览覽]|亮[点點])"
    r"|[会會][计計][数數][据據].{0,10}摘要|[现現]金流量表[补補]充|selected financial data|financial (?:highlights|summary)"
    r"|five.?(?:year|years) (?:financial|summary)",
    re.I,
)
_MIXED_SUMMARY_RE = re.compile(
    r"[会會][计計][数數][据據][和及與与][业業][务務][数數][据據]摘要|公司[简簡]介和主要[财財][务務]指[标標]|"
    r"主要[选選]定[财財][务務]、[产產]量|[财財][务務][报報]表相[关關]科目[变變][动動]分析表|"
    r"(?:summary |consolidated )?operating results|sets forth .{0,30}operating results",
    re.I,
)
_REPEAT = re.compile(r"(?:利[润潤]|[损損]益|收益)表.{0,10}分析|income statement analysis|results of operations", re.I)
_LEGACY_EXCEPTION_INLINE_REPEAT = re.compile(
    "discussion of .*statements? of|by line item in .*statements? of|表.*科目变动分析", re.I
)
_STRICT_RESTATEMENT_HEADING = re.compile(
    r"(?:利[润潤]|[损損]益|收益)表.{0,10}分析|income statement analysis|"
    r"discussion of .*statements? of|by line item in .*statements? of|表.*科目[变變][动動]分析",
    re.I,
)
_BROAD_OPERATIONS_WRAPPER = re.compile(r"\bresults of operations\b|[经經][营營]成果分析", re.I)
_FINANCIAL_ROW = re.compile(
    r"^(?:利息(?:净|淨)?收入|[净淨]利息收入|(?:[净淨])?(?:手[续續][费費](?:及佣金)?|佣金及手[续續][费費])(?:[净淨]?收入|收支[净淨][额額])"
    r"|投[资資]收益(?:[净淨][额額])?|[净淨]交易收益|已[赚賺]保[费費]|股息收入|其他[业業][务務]收入|保[险險]服[务務]收入"
    r"|net (?:interest income|investment income|realized investment (?:losses|gains)|trading income|premiums earned)"
    r"|premiums earned|interest income|investment income|financing revenue|fee and commission income)$",
    re.I,
)
_GLOSSARY_RE = re.compile(
    r"^(?:[一二三四五六七八九十\d（(、.\s)*)*(?:常用词[语語])?(?:[释釋][义義](?:表|及技术术语)?|定[义義](?:及[释釋][义義])?|glossary|definitions)\b",
    re.I,
)
_EXCLUDED = re.compile(
    r"[审審][计計](?:[师師])?[报報]告|核[数數][师師][报報]告|[会會][计計](?:政策|估[计計])|[税稅][项項]|所得[税稅]|"
    r"固定[资資][产產](?:清理)?|[应應]收[账帳款]|[应應]付[账帳款]|[货貨][币幣][资資]金|[递遞]延[税稅]|"
    r"投[资資]收益|investment income|investment gains(?: \(losses\))?|"
    r"其他收益|公允[价價]值|[减減]值[损損]失|[资資][产產][处處]置|[销銷]售[费費]用|管理[费費]用|[财財][务務][费費]用|"
    r"股份支付|[资資]本[运運]作|利[润潤]分配|募集[资資]金[专專][项項]核查|限售股份[变變][动動]|[资資][产產][构構]成(?:重大)?[变變][动動]|以股份付款|[减減]值[规規]定.*金融工具|"
    r"存[货貨]|商[誉譽]|[无無]形[资資][产產]|可[转轉][债債]|[债債]券相关|股[权權]激[励勵]|"
    r"政府[补補]助|或有事[项項]|[资資][产產][负負][债債]表日[后後]事[项項]|非[经經][营營]性[资資]金占用|衍生金融(?:工具|[资資][产產]|[负負][债債])?|"
    r"企[业業]管治[报報]告|公司治理[报報]告|[内內]部控制|[环環]境[、和與与社]|社[会會][责責]任|[备備]查文件|[签簽]字[页頁]|"
    r"[释釋][义義](?![及和与])|定[义義](?![见見])|"
    r"independent (?:registered |public )*audit|accounting polic|income tax|fair value|derivatives|goodwill|leases|share[- ]based payment|expected credit loss|"
    r"receivables|inventories|(?:property,? plant and equipment)|stock.based compensation|subsequent events|"
    r"commitments and contingencies|corporate governance report|controls and procedures|signatures|\bglossary\b|\bdefinitions\b|"
    r"\b(?:esg|sustainability|reserves(?!\s+market\b)|item (?:5|7a|9a|1[0-4]))\b",
    re.I,
)
_RESERVES_RE = re.compile(r"[储儲]量|[矿礦][产産][资資]源|油[气氣][资資]源|\breserves\b(?!\s+market\b)", re.I)
_CIP = re.compile(
    r"在建工程(?:[项項]目|情[况況]|本期|明[细細])|重要在建工程|工程累[计計]投入|construction in progress", re.I
)
_CAP = re.compile(
    r"[产產][销銷]量|[产產]能|[产產]量|生[产產]基地|重大非股[权權]投[资資]|募集[资資]金|承[诺諾]投[资資]|"
    r"[达達]到[预預]定可使用|所得款[项項]用途|生[产產][设設]施|[装裝][机機]|[发發][电電]量|工程[进進]度|[项項]目[进進]度|"
    r"capacity|production|operating statistics|manufacturing facilities|gross mw|throughput|generation resource|production volumes|"
    r"\b(?:gwh|mwh|barrels?|boe)\b",
    re.I,
)
_COMPANY = re.compile(
    r"公司(?:基本情[况況]|[简簡]介|概[况況])|工商登[记記]|corporate information|company profile", re.I
)
_SUPPLY = re.compile(
    r"主要股[东東]|前十[名大]|前10\s*[名大]|股[东東](?:情[况況]|名[称稱]|[权權]益|持股|[数數]量及持股)|持股[数數]量|"
    r"[实實][际際]控制人|董事[、及和與权權]|董[监監]高|高[级級]管理人[员員]|最高行政人[员員]|於本公司的[权權]益|"
    r"主要客[户戶]|前五[大名].{0,4}(?:客[户戶]|供[应應]商)|主要供[应應][商方]|"
    r"在其他主[体體]中的[权權]益|合[并併][范範][围圍]|[关關][联聯连連](?:方|交易)|附[属屬]公司|子公司|"
    r"控股[、及和與与]?[参參]股|[权權]益法核算.*长期股权投资|股份[变變][动動]|股份[数數]量|股本[变變][动動]|"
    r"公司名[称稱].*主要业务.*注册资本|"
    r"major (?:customers|suppliers)|customer concentration|related party|(?:(?:principal|list of|major)\s+subsidiaries\b|^\s*subsidiaries\s*$)|"
    r"substantial shareholders|directors[’'] interests|connected transactions?|shareholding",
    re.I,
)
_CUSTOMER_SUPPLIER = re.compile(
    r"主要客[户戶]|前五[大名].{0,6}(?:客[户戶]|供[应應]商)|主要供[应應][商方]|"
    r"major (?:customers?|suppliers?)|(?:customer|supplier) concentration|significant customers?",
    re.I,
)
_SEGMENT = re.compile(
    r"[业業][务務]分部|[报報]告分部|[经經][营營]分部|分部(?:[资資]料|信息|[报報]告|[业業][绩績])|呈[报報]分[类類]|分[类類][报報]告|"
    r"(?:reportable|operating|business) segments?|segment (?:information|results|reporting)",
    re.I,
)
_REVENUE = re.compile(
    r"[营營][业業]收入.{0,7}[营營][业業]成本|收入(?:分析|分解|[细細]分|[来來]源|分[类類])|收益(?:分析|附[注註])|"
    r"[营營][业業]收入[构構]成|主[营營][业業][务務]分析|operating revenues?|\bturnover\b|"
    r"^(?:note\s+\d+[\s.:：\-]*|[一二三四五六七八九十\d]+[、.．)\s]+)?(?:[经經][营營])?(?:收入|收益|[营營][业業][额額]|revenues?|turnover)(?:\s*[（(]?(?:续|續|continued)[)）]?)?(?:\s+\d+[.、\s]*(?:收入|收益|[营營][业業][额額])(?:\s*[（(]?(?:续|續|continued)[)）]?)?)?$|"
    r"disaggregat|revenues? (?:from contracts|by|breakdown)|sales by|revenue recognition|geographic information|"
    r"revenues?.{0,80}(?:geographic|by region)|"
    r"[按依].{0,12}(?:[产產]品|服[务務][线線]|地[区區]|地理位置|客[户戶]|[类類][别別]|分[类類]|分部).{0,12}(?:收入|[营營][业業][额額]|收益)",
    re.I,
)
_SPLIT = re.compile(
    r"分(?:行[业業]|[产產]品|地[区區]|[销銷]售模式)|主[营營][业業][务務][构構]成|[产產]品名[称稱]|收入[与與及和]成本|[营營][业業]成本[构構]成|成本分析表|"
    r"按(?:[业業][务務]|[险險][种種]|[资資][产產][类類][别別])|[险險][种種]|"
    r"by (?:business|asset|product|line of business|type of service|region)|"
    r"cost of (?:revenues?|sales|goods sold)(?: and gross margin)?",
    re.I,
)
_BROAD_CHAPTER_WRAPPER_RE = re.compile(
    r"^(?:item\s+7\b|management[’']?s?\s+discussion\s+and\s+analysis|管理[层層][讨討][论論][与與和及]分析|经营情况讨论与分析|董事[会會局][报報]告|"
    r"directors[’']?\s*report|chair(?:man|lady|person|men)[’']?s?\s+(?:report|statement))",
    re.I,
)
_KPI = re.compile(
    r"[经經][营營]指[标標]|[业業][务務][数數][据據]|(?:[产產]品|基金|在管|受[托託]|[资資][产產]管理)[规規]模|"
    r"key performance indicators|operating (?:metrics|statistics)|\bkpi\b|\baums?\b",
    re.I,
)
_STATEMENT_REFERENCE_RE = re.compile(
    r"reconcil|reported (?:on|in)|selected statement|statement of .+ information|"
    r"(?:as|included|presented) (?:on|in) (?:the |our )?|参见|參見|[详詳][见見]",
    re.I,
)
_NAMED_SUBUNIT_LINE_ITEM_RE = re.compile(
    r"\bpresents\s+(?:our\s+)?(?!our\b|consolidated\b|total\b|net\b|revenues?\b)"
    r"[A-Za-z][\w&/,\- ]+?\s+(?:net\s+)?revenues?\s+by\s+line\s+item",
    re.I,
)
_ACCOUNT_SUBTABLE_RE = re.compile(
    r"^(?:[\d一二三四五六七八九十（(]+[)）.]*\s*)?"
    r"(?:应收账款|應收帳款|应付账款|應付帳款|预付款项|預付款項|其他应收款|其他應收款|其他应付款|其他應付款|"
    r"应收票据|應收票據|应付票据|應付票據|合同资产|合同資產|合同负债|合同負債|"
    r"accounts?\s+receivable|accounts?\s+payable|prepayments?|other\s+receivables|other\s+payables)"
    r"(?:\s*[（(].*[)）])?$",
    re.I,
)
_PARENT_SUPPLY_NOTE_RE = re.compile(
    r"[关關][联聯连連](?:方|交易)|在其他主[体體]中的[权權]益|子公司|附[属屬]公司|related[\s-]part(?:y|ies)|subsidiaries",
    re.I,
)
_INDUSTRY_PLACEHOLDERS = frozenset(
    {"", "unknown", "n/a", "na", "none", "null", "-", "未知", "无", "無", "不适用", "不適用"}
)
_SIC_RE = re.compile(r"^(?:sic[\s:-]*)?(\d{4})(?:\D|$)", re.I)
_ZH_FIN_ISSUER_RE = re.compile(
    r"(?:银行|銀行|证券|證券|保险|保險|信托|信託|期货|期貨)(?:集团|集團|控股)?(?:股份)?有限公司$|"
    r"(?:银行|銀行|证券|證券|保险|保險)$"
)
_EN_FIN_BANCORP_RE = re.compile(r"\b(?:bancorp|bancshares)\b", re.I)
_EN_FIN_NEG_PRE_RE = re.compile(
    r"\b(?:data|food|blood|seed|power|memory|filter|cloud|gene|bio|info|software|technology)\s+(?:bank|insurance|assurance)\b",
    re.I,
)
_EN_FIN_NEG_POST_RE = re.compile(
    r"\b(?:bank|insurance|assurance)\s+(?:technology|technologies|systems|software|energy|devices|media|solutions)\b",
    re.I,
)
_EN_FIN_LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:bank|insurance|assurance)"
    r"(?:\s*,?\s*(?:group|holdings?|corp(?:oration)?|co\.?|company|ltd\.?|limited|inc\.?|plc|n\.?a\.?|s\.?a\.?|ag|nv))*\s*$",
    re.I,
)
_ROW_LEAD_IDX_RE = re.compile(
    r"^(?:[（(](?:[\d一二三四五六七八九十]+|[a-zA-Z])[)）]\s*|"
    r"(?:[\d一二三四五六七八九十]+)[、.．)]\s*)+",
)
_ROW_TRAIL_FOOTNOTE_RE = re.compile(
    r"(?:\s*(?:\[(?:notes?[^\]]*|[^\]]*注[^\]]*|[\d*]+)\]|[（(](?:notes?[^()（）]{0,12}|\d+|注\d*|[a-zA-Z]\d*)[)）]|[*†‡]+))+$",
    re.I,
)
_ROW_TRAIL_UNIT_RE = re.compile(
    r"(?:\s*[（(][^()（）]{0,40}(?:元|万元|萬元|亿元|億元|千元|百万元|百萬港元|港[币幣]|[美港]元|人民币|人民幣|"
    r"million|billion|thousand|rmb|usd|hkd|eur|cny|%|％)[^()（）]{0,12}[)）])+$",
    re.I,
)
_PNL_TOP_CONCEPT_RE = re.compile(
    r"(?:Revenues?|SalesRevenueNet|RevenueFromContractWithCustomer|OperatingRevenue|TotalRevenue)", re.I
)
_PNL_BOTTOM_CONCEPT_RE = re.compile(
    r"(?:NetIncomeLoss|ProfitLoss|ComprehensiveIncomeNetOfTax|NetIncome|NetProfit)", re.I
)
_PNL_ANCHOR_CONCEPT_RE = re.compile(
    r"(?:EarningsPerShare|IncomeTaxExpense|TaxExpense|OperatingIncomeLoss|"
    r"IncomeLossFromContinuingOperationsBeforeIncomeTaxes|OperatingProfit)",
    re.I,
)
_BS_ASSET_CONCEPT_RE = re.compile(r"(?:Assets|AssetsCurrent|AssetsNoncurrent|TotalAssets)$", re.I)
_BS_LIAB_EQ_CONCEPT_RE = re.compile(
    r"(?:Liabilities|LiabilitiesCurrent|StockholdersEquity|LiabilitiesAndStockholdersEquity)$", re.I
)
_CF_CONCEPT_RE = re.compile(
    r"(?:NetCashProvidedByUsedIn|CashFlowsFromOperating|CashAndCashEquivalentsAtCarryingValue|OperatingCashFlow)",
    re.I,
)
_EQ_CONCEPT_RE = re.compile(
    r"(?:StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest|DividendsCash|StockIssuedDuringPeriod|"
    r"IncreaseDecreaseInStockholdersEquity)",
    re.I,
)
_COMPANY_PROFILE_EXCLUDED_METRICS = frozenset(
    {"net_income", "total_assets", "revenue", "operating_profit", "net_profit", "net_assets"}
)


def _load_summary_exact_terms() -> frozenset[str]:
    lex_path = Path(__file__).resolve().parents[1] / "source_extractor" / "contract_lexicon_v1.json"
    terms: set[str] = {"合计", "合計", "小计", "小計", "总计", "總計", "total", "subtotal", "grand total"}
    try:
        raw = json.loads(lex_path.read_text(encoding="utf-8"))
        for term in raw.get("summary_exact_terms", ()):
            s = unicodedata.normalize("NFKC", str(term or "")).strip().casefold()
            if s:
                terms.add(s)
    except Exception:
        pass
    return frozenset(terms)


_SUMMARY_EXACT_TERMS = _load_summary_exact_terms()


def financial_industry(value):
    return bool(_FINANCE.search(value or ""))


def _is_runtime_financial_industry(value: str) -> bool:
    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    if not text:
        return False
    if _NON_FINANCIAL_RE.search(text):
        return False
    return text.casefold() == "financial" or financial_industry(text)


def classify_sec_exhibit_number(form_type: str, exhibit_no: str) -> str:
    form = unicodedata.normalize("NFKC", str(form_type or "")).strip().upper()
    if form.endswith("/A"):
        form = form[:-2].strip()
    ex = unicodedata.normalize("NFKC", str(exhibit_no or "")).strip()
    ex = re.sub(r"^(?:exhibits?\b|ex[- ]?)\s*[-.:]?\s*", "", ex, flags=re.I).strip()
    if ex.upper().endswith("/A"):
        ex = ex[:-2].strip()
    if not form:
        return "unknown"
    if (form, ex) in {("10-K", "21"), ("10-K", "21.1"), ("20-F", "8"), ("20-F", "8.1")}:
        return "subsidiary_exhibit"
    if (form == "10-K" and ex == "13") or (form == "40-F" and (ex == "99" or ex.startswith("99."))):
        return "unknown"
    return "exhibit"


def infer_filing_industry(*, industry: str = "", issuer_name: str = "") -> str:
    ind_raw = unicodedata.normalize("NFKC", str(industry or "")).strip()
    industry_clean = "" if ind_raw.casefold() in _INDUSTRY_PLACEHOLDERS else ind_raw
    if industry_clean:
        sic_m = _SIC_RE.match(industry_clean)
        if sic_m:
            sic = int(sic_m.group(1))
            return "financial" if (6000 <= sic <= 6799 and not _NON_FINANCIAL_RE.search(industry_clean)) else ""
        return "financial" if _is_runtime_financial_industry(industry_clean) else ""

    issuer = unicodedata.normalize("NFKC", str(issuer_name or "")).strip()
    if not issuer or _NON_FINANCIAL_RE.search(issuer):
        return ""
    if _ZH_FIN_ISSUER_RE.search(issuer):
        return "financial"
    if _EN_FIN_BANCORP_RE.search(issuer):
        return "financial"
    if _EN_FIN_NEG_PRE_RE.search(issuer) or _EN_FIN_NEG_POST_RE.search(issuer):
        return ""
    if _EN_FIN_LEGAL_SUFFIX_RE.search(issuer):
        return "financial"
    return ""


def _normalize_row_label(label: str) -> str:
    text = unicodedata.normalize("NFKC", str(label or "")).strip()
    if not text:
        return ""
    prev = None
    while text != prev:
        prev = text
        text = _ROW_LEAD_IDX_RE.sub("", text).strip()
        text = _ROW_TRAIL_FOOTNOTE_RE.sub("", text).strip()
        text = _ROW_TRAIL_UNIT_RE.sub("", text).strip()
    return text.strip()


def _is_summary_row_label(norm_label: str) -> bool:
    low = norm_label.strip().casefold()
    if not low:
        return True
    if low in _SUMMARY_EXACT_TERMS:
        return True
    return bool(re.fullmatch(r"(?:小计|小計|合计|合計|总计|總計|total|subtotal|grand total)", low, re.I))


def _has_financial_row_majority(row_labels: Sequence[str]) -> bool:
    non_summary = []
    matched = 0
    for raw in row_labels or ():
        norm = _normalize_row_label(raw)
        if not norm or _is_summary_row_label(norm):
            continue
        non_summary.append(norm)
        if _FINANCIAL_ROW.fullmatch(norm):
            matched += 1
    if len(non_summary) < 2:
        return False
    return (matched / len(non_summary)) >= 0.6


def _extract_candidate_rows_from_lines(block_lines: Sequence[str]) -> tuple[str, ...]:
    rows: list[str] = []
    for line in block_lines or ():
        raw = str(line or "").strip()
        if not raw:
            continue
        if "|" in raw:
            first = raw.split("|", 1)[0].strip()
        elif "\t" in raw:
            first = raw.split("\t", 1)[0].strip()
        else:
            first = re.split(r"\s{2,}", raw, maxsplit=1)[0].strip()
        if first and len(first) <= 80:
            rows.append(first)
    return tuple(rows)


def _detect_ixbrl_face_statement(
    ixbrl_concepts: Sequence[str],
    ixbrl_axes: Sequence[str],
    *,
    title: str = "",
) -> tuple[bool, bool]:
    concepts = [str(c or "").split(":")[-1] for c in (ixbrl_concepts or ()) if c]
    if not concepts:
        return False, False
    axes_lower = [str(a or "").lower() for a in (ixbrl_axes or ()) if a]
    has_seg_or_geo_axis = any(
        "segment" in a or "geographical" in a or "consolidationitemsaxis" in a for a in axes_lower
    )
    if has_seg_or_geo_axis:
        return False, False
    if _SEGMENT.search(title) or re.search(r"disaggregat|收入[分细][解分]|breakdown", title, re.I):
        return False, False

    has_top = any(_PNL_TOP_CONCEPT_RE.search(c) for c in concepts)
    has_bottom = any(_PNL_BOTTOM_CONCEPT_RE.search(c) for c in concepts)
    has_anchor = any(_PNL_ANCHOR_CONCEPT_RE.search(c) for c in concepts)
    is_face_pnl = has_top and has_bottom and has_anchor

    bs_assets = {c for c in concepts if _BS_ASSET_CONCEPT_RE.search(c)}
    bs_le = {c for c in concepts if _BS_LIAB_EQ_CONCEPT_RE.search(c)}
    is_face_bs = bool(bs_assets and bs_le)

    cf_hits = {c for c in concepts if _CF_CONCEPT_RE.search(c)}
    is_face_cf = len(cf_hits) >= 2

    eq_hits = {c for c in concepts if _EQ_CONCEPT_RE.search(c)}
    is_face_eq = len(eq_hits) >= 2

    is_face = is_face_pnl or is_face_bs or is_face_cf or is_face_eq
    is_non_pnl = bool(is_face_bs or is_face_cf or is_face_eq) and not is_face_pnl
    return is_face, is_non_pnl


def _hint_and_sections(role: Role, graph: str) -> tuple[str, tuple[str, ...]]:
    hint_map = {
        "allow": "in_scope",
        "slice": "slice_only",
        "exclude": "out_of_scope",
        "review": "unknown",
    }
    hint = hint_map.get(role.decision, "unknown")
    sec_map = {
        "cip_detail": ("construction_project",),
        "physical_or_project": ("product_capacity", "plant_base_capacity", "fundraising_project"),
        "company_profile": ("company_info", "stock_info"),
        "subsidiary_exhibit": ("subsidiaries",),
        "customer_or_supplier": ("major_customers", "major_suppliers")
        if graph == "oversea"
        else ("major_customers", "major_suppliers", "related_transactions", "supply_chain_summary"),
        "supply_disclosure": (
            "shareholders",
            "persons",
            "subsidiaries",
            "related_companies",
            "related_transactions",
            "major_customers",
            "major_suppliers",
        ),
        "segment_or_disaggregation": ("products_services", "business_segments", "geographic_markets", "operations_data"),
        "business_breakdown": ("products_services", "business_segments", "geographic_markets", "operations_data")
        if graph in {"oversea", ""}
        else ("main_business_composition",),
        "operating_kpi": ("operations_data", "products_services", "business_segments"),
    }
    return hint, sec_map.get(role.name, ())


def classify(
    graph,
    section,
    *,
    title="",
    headers="",
    row_label="",
    form="",
    industry="",
    metric="",
    row_labels=(),
):
    text = unicodedata.normalize("NFKC", title).strip()
    fields = f"{text} {headers}"
    exception = graph == "oversea" and section == "financial_performance"
    ex = _EXHIBIT.search(text)
    if ex and not _EXHIBIT_PROSE_FALSE_POSITIVE.search(text):
        form_clean = unicodedata.normalize("NFKC", str(form or "")).strip().upper().removesuffix("/A")
        if form_clean in {"10-K", "20-F", "40-F"}:
            ex_kind = classify_sec_exhibit_number(form_clean, ex[1] or "")
            if ex_kind == "unknown":
                return UNKNOWN
            if ex_kind == "subsidiary_exhibit":
                if graph == "supply" and section == "subsidiaries":
                    return Role("subsidiary_exhibit", "S-6", "slice")
                return Role("exhibit", "SC-3", "exclude")
            return Role("exhibit", "SC-3", "exclude")
        allowed = (form_clean, ex[1]) in {("10-K", "21"), ("10-K", "21.1"), ("20-F", "8")}
        if allowed and graph == "supply" and section == "subsidiaries":
            return Role("subsidiary_exhibit", "S-6", "slice")
        return Role("exhibit", "SC-3", "exclude")

    if exception:
        if _REPEAT.search(text) or _LEGACY_EXCEPTION_INLINE_REPEAT.search(text):
            has_sub_unit_split = _SPLIT.search(fields) or bool(_NAMED_SUBUNIT_LINE_ITEM_RE.search(text))
            if has_sub_unit_split and not _FINANCIAL_ROW.fullmatch(row_label):
                return Role("business_breakdown", "SC-4", "allow")
            if financial_industry(industry) or _FINANCIAL_ROW.fullmatch(row_label):
                return Role("financial_restatement", "SC-4", "allow")
            return UNKNOWN
    else:
        norm_row_label = _normalize_row_label(row_label)
        row_match_single = bool(norm_row_label and _FINANCIAL_ROW.fullmatch(norm_row_label))
        row_match_multi = _has_financial_row_majority(row_labels) if row_labels else False
        is_strict_repeat = bool(_STRICT_RESTATEMENT_HEADING.search(text))
        is_broad_repeat = bool(_BROAD_OPERATIONS_WRAPPER.search(text))
        if is_strict_repeat or is_broad_repeat:
            has_sub_unit_split = _SPLIT.search(fields) or bool(_NAMED_SUBUNIT_LINE_ITEM_RE.search(text))
            if has_sub_unit_split and not row_match_single:
                return Role("business_breakdown", "SC-4", "allow" if graph == "oversea" else "exclude")
            if is_strict_repeat:
                if _is_runtime_financial_industry(industry) or row_match_single or row_match_multi:
                    return Role("financial_restatement", "SC-4", "exclude")
                if _MIXED_SUMMARY_RE.search(text):
                    return Role("mixed_summary", "SC-2", "review")
                return UNKNOWN
            if row_match_single or row_match_multi:
                return Role("financial_restatement", "SC-4", "exclude")
            if _MIXED_SUMMARY_RE.search(text):
                return Role("mixed_summary", "SC-2", "review")
            return UNKNOWN

    if _MIXED_SUMMARY_RE.search(text) and not _SUMMARY.search(text):
        return Role("mixed_summary", "SC-2", "review")
    if _SUMMARY.search(text):
        if section == "operations_data":
            return Role("mixed_summary", "SC-2", "review")
        return Role(
            "financial_summary",
            "SC-2",
            "allow" if exception and not re.search("母公司|parent company", text, re.I) else "exclude",
        )
    reference = _STATEMENT_REFERENCE_RE.search(text)
    if not exception and _PARENT_NOTES_START_RE.search(text):
        return Role("parent_statement", "SC-2", "exclude")
    if _STATEMENT.search(text) and not reference and not re.search(r"表日[后後]|表附[注註]", text):
        parent = _PARENT_MARKER_RE.search(text)
        allowed = exception and not parent
        return Role(
            "parent_statement" if parent else "statement_total_only",
            "SC-4" if graph == "oversea" and not exception else "SC-2",
            "allow" if allowed else "exclude",
        )
    if _EXCLUDED.search(text) and not (_REVENUE.search(text) and re.search("geographic|by region", text, re.I)):
        if len(text) > 45 and not re.search("^(?:note |item |exhibit)", text, re.I):
            return UNKNOWN
        if (
            graph == "supply"
            and section in {"persons", "shareholders"}
            and re.search(r"管治|governance|[释釋][义義]", text, re.I)
            and headers
        ):
            return UNKNOWN
        if _GLOSSARY_RE.search(text):
            return Role("glossary_reference", "SC-3", "exclude")
        return Role("excluded_note", "SC-3", "exclude")
    if (
        _is_runtime_financial_industry(industry)
        and section == "products_services"
        and (_FINANCIAL_ROW.fullmatch(row_label) or _FINANCIAL_ROW.fullmatch(_normalize_row_label(row_label)))
    ):
        return Role("financial_line", "O-4", "review")
    if _COMPANY.search(text):
        ok = (
            graph == "supply"
            and section in {"company_info", "stock_info"}
            and metric not in _COMPANY_PROFILE_EXCLUDED_METRICS
        )
        return Role("company_profile", "SC-5", "allow" if ok else "exclude")
    if _CIP.search(fields):
        return Role(
            "cip_detail", "SC-5", "allow" if graph == "capacity" and section == "construction_project" else "exclude"
        )
    if _SEGMENT.search(text) or _REVENUE.search(text):
        if graph != "oversea" and text in {"收入", "收益", "Revenue"}:
            return UNKNOWN
        if (
            graph == "supply"
            and section in {"major_customers", "major_suppliers"}
            and re.search(r"customer|supplier|客[户戶]|供[应應]商", fields, re.I)
        ):
            return Role("customer_or_supplier", "SC-1", "allow")
        if graph == "supply" and section == "main_business_composition":
            return Role("composition_reference", "S-2", "review")
        return Role("segment_or_disaggregation", "SC-5", "allow" if graph == "oversea" else "exclude")
    if graph == "oversea" and section in {"major_customers", "major_suppliers"} and _CUSTOMER_SUPPLIER.search(fields):
        return Role("customer_or_supplier", "SC-1", "allow")
    if _SUPPLY.search(text) and graph != "supply":
        return (
            UNKNOWN
            if _CAP.search(headers) or _SEGMENT.search(headers)
            else Role("supply_disclosure", "SC-5", "exclude")
        )
    if graph == "supply" and _SUPPLY.search(fields):
        return Role("supply_disclosure", "SC-5", "allow")
    if graph == "capacity" and _CAP.search(fields) and not _RESERVES_RE.search(fields):
        return Role("physical_or_project", "SC-1", "allow")
    if _SPLIT.search(fields):
        return Role("business_breakdown", "SC-1", "allow" if graph in {"oversea", "supply"} else "exclude")
    if _CAP.search(fields) and graph == "capacity":
        return Role("physical_or_project", "SC-1", "allow")
    if _KPI.search(fields) and graph == "oversea":
        return Role("operating_kpi", "SC-1", "allow")
    return UNKNOWN


def classify_block_source_role(
    graph: str = "",
    *,
    title: str = "",
    section_heading: str = "",
    headers: str = "",
    preceding_context: str = "",
    block_lines: Sequence[str] = (),
    row_labels: Sequence[str] = (),
    inherited_title: str = "",
    inherited_headers: str = "",
    report_part: str = "",
    item_context: str = "",
    parent_note_title: str = "",
    form: str = "",
    industry: str = "",
    ixbrl_concepts: Sequence[str] = (),
    ixbrl_axes: Sequence[str] = (),
    exhibit_role_override: str = "",
) -> BlockSourceRole:
    g = str(graph or "").strip().lower()
    local_title = unicodedata.normalize("NFKC", str(title or "")).strip()
    sec_head = unicodedata.normalize("NFKC", str(section_heading or "")).strip()
    inh_title = unicodedata.normalize("NFKC", str(inherited_title or "")).strip()
    inh_headers = unicodedata.normalize("NFKC", str(inherited_headers or "")).strip()
    parent_note = unicodedata.normalize("NFKC", str(parent_note_title or "")).strip()
    item_ctx = unicodedata.normalize("NFKC", str(item_context or "")).strip()
    prec_ctx = unicodedata.normalize("NFKC", str(preceding_context or "")).strip()
    hdr_text = unicodedata.normalize("NFKC", str(headers or "")).strip() or inh_headers
    rows = tuple(str(r or "") for r in (row_labels or ()) if str(r or "").strip())
    if not rows and block_lines:
        rows = _extract_candidate_rows_from_lines(block_lines)

    def _finish(
        role_obj: Role,
        src_title: str,
        *,
        inherited: bool = False,
        is_non_pnl: bool = False,
    ) -> BlockSourceRole:
        hint, secs = _hint_and_sections(role_obj, g)
        return BlockSourceRole(
            role=role_obj,
            source_role=role_obj.name,
            source_title=src_title,
            decision=role_obj.decision,
            source_scope_hint=hint,
            allowed_sections=secs,
            rule=role_obj.rule,
            inherited=inherited,
            is_non_pnl_statement=is_non_pnl,
        )

    ovr = str(exhibit_role_override or "").strip().lower()
    if ovr in {"subsidiary_exhibit", "exhibit", "unknown"}:
        src_t = local_title or sec_head or item_ctx or ("Subsidiary Exhibit" if ovr == "subsidiary_exhibit" else "Exhibit")
        if ovr == "subsidiary_exhibit":
            return _finish(Role("subsidiary_exhibit", "S-6", "slice" if g in {"supply", ""} else "exclude"), src_t)
        if ovr == "unknown":
            return _finish(UNKNOWN, src_t)
        return _finish(Role("exhibit", "SC-3", "exclude"), src_t)

    ex_src = local_title or sec_head
    ex_m = _EXHIBIT.search(ex_src)
    if ex_m and not _EXHIBIT_PROSE_FALSE_POSITIVE.search(ex_src):
        ex_kind = classify_sec_exhibit_number(form, ex_m.group(1) or "")
        if ex_kind == "subsidiary_exhibit":
            return _finish(Role("subsidiary_exhibit", "S-6", "slice" if g in {"supply", ""} else "exclude"), ex_src)
        if ex_kind == "unknown":
            return _finish(UNKNOWN, ex_src)
        return _finish(Role("exhibit", "SC-3", "exclude"), ex_src)

    is_ixbrl_face, is_ixbrl_non_pnl = _detect_ixbrl_face_statement(ixbrl_concepts, ixbrl_axes, title=local_title)
    if is_ixbrl_face:
        src_t = local_title or sec_head or item_ctx or "Primary Financial Statement"
        is_parent = bool(_PARENT_MARKER_RE.search(src_t) or report_part == "parent_notes")
        r = Role("parent_statement" if is_parent else "statement_total_only", "SC-4" if g == "oversea" else "SC-2", "exclude")
        return _finish(r, src_t, is_non_pnl=is_ixbrl_non_pnl or bool(_NON_PNL_STATEMENT_RE.search(src_t)))

    if report_part == "parent_notes" or _PARENT_NOTES_START_RE.search(local_title) or _PARENT_NOTES_START_RE.search(parent_note):
        src_t = local_title or parent_note or sec_head or "Parent Company Notes"
        return _finish(Role("parent_statement", "SC-2", "exclude"), src_t, is_non_pnl=True)

    eff_title = local_title
    inherited = False
    if not eff_title:
        latest_heading = sec_head or prec_ctx
        sec_blocks_inheritance = bool(sec_head and not _BROAD_CHAPTER_WRAPPER_RE.search(sec_head))
        heading_blocks_inheritance = sec_blocks_inheritance or bool(
            latest_heading
            and (
                _EXCLUDED.search(latest_heading)
                or (_STATEMENT.search(latest_heading) and not _STATEMENT_REFERENCE_RE.search(latest_heading))
                or _SUMMARY.search(latest_heading)
                or _STRICT_RESTATEMENT_HEADING.search(latest_heading)
                or _BROAD_OPERATIONS_WRAPPER.search(latest_heading)
            )
        )
        if inh_title and not heading_blocks_inheritance:
            eff_title = inh_title
            inherited = True
        elif sec_head:
            eff_title = sec_head
        elif prec_ctx:
            eff_title = prec_ctx

    if eff_title and parent_note and _ACCOUNT_SUBTABLE_RE.search(eff_title) and _PARENT_SUPPLY_NOTE_RE.search(parent_note):
        src_t = f"{parent_note} / {eff_title}"
        return _finish(
            Role("supply_disclosure", "SC-5", "allow" if g in {"supply", ""} else "exclude"),
            src_t,
            inherited=True,
        )

    fields = f"{eff_title} {hdr_text}".strip()
    axes_l = [str(a or "").lower() for a in (ixbrl_axes or ()) if a]
    has_ixbrl_disagg_axis = any("productorservice" in a or "segment" in a or "geographical" in a for a in axes_l)
    has_ixbrl_seg_or_geo_axis = any("segment" in a or "geographical" in a for a in axes_l)

    if eff_title and (_STRICT_RESTATEMENT_HEADING.search(eff_title) or _BROAD_OPERATIONS_WRAPPER.search(eff_title)):
        has_sub_unit_split = bool(_SPLIT.search(fields)) or bool(_NAMED_SUBUNIT_LINE_ITEM_RE.search(eff_title))
        has_fin_rows = _has_financial_row_majority(rows)
        if has_sub_unit_split and not has_fin_rows:
            return _finish(Role("business_breakdown", "SC-4", "allow" if g == "oversea" else "exclude"), eff_title, inherited=inherited)
        if _STRICT_RESTATEMENT_HEADING.search(eff_title):
            if _is_runtime_financial_industry(industry) or has_fin_rows:
                return _finish(Role("financial_restatement", "SC-4", "exclude"), eff_title, inherited=inherited)
            if _MIXED_SUMMARY_RE.search(eff_title):
                return _finish(Role("mixed_summary", "SC-2", "review"), eff_title, inherited=inherited)
            return _finish(UNKNOWN, eff_title, inherited=inherited)
        if has_fin_rows:
            return _finish(Role("financial_restatement", "SC-4", "exclude"), eff_title, inherited=inherited)
        if _MIXED_SUMMARY_RE.search(eff_title):
            return _finish(Role("mixed_summary", "SC-2", "review"), eff_title, inherited=inherited)
        return _finish(UNKNOWN, eff_title, inherited=inherited)

    if (
        eff_title
        and not (has_ixbrl_seg_or_geo_axis and not local_title)
        and _STATEMENT.search(eff_title)
        and not _STATEMENT_REFERENCE_RE.search(eff_title)
        and not re.search(r"表日[后後]|表附[注註]", eff_title)
    ):
        is_parent = bool(_PARENT_MARKER_RE.search(eff_title))
        is_non_pnl = bool(_NON_PNL_STATEMENT_RE.search(eff_title))
        return _finish(
            Role("parent_statement" if is_parent else "statement_total_only", "SC-4" if g == "oversea" else "SC-2", "exclude"),
            eff_title,
            inherited=inherited,
            is_non_pnl=is_non_pnl,
        )

    if eff_title and _SUMMARY.search(eff_title):
        if _MIXED_SUMMARY_RE.search(eff_title):
            return _finish(Role("mixed_summary", "SC-2", "review"), eff_title, inherited=inherited)
        is_cf_supp = bool(re.search(r"[现現]金流量表[补補]充", eff_title))
        return _finish(Role("financial_summary", "SC-2", "exclude"), eff_title, inherited=inherited, is_non_pnl=is_cf_supp)

    is_bilingual_geo_note = bool(
        _SEGMENT.search(fields)
        or (
            _REVENUE.search(fields)
            and re.search(r"geographic|by region|地[区區]|地理位置|对外(?:交易|客[户戶])|對外(?:交易|客[户戶])|非流动资产|非流動資產", fields, re.I)
        )
        or re.search(r"(?:对外(?:交易|客[户戶])|對外(?:交易|客[户戶])).*(?:非流动资产|非流動資產|递延(?:所得税|稅項))", eff_title)
    )
    is_prose_sentence = bool(
        not re.search(r"^(?:note\s+\d|item\s+\d|exhibit\b|[一二三四五六七八九十\d]+[、.．])", eff_title, re.I)
        and (re.search(r"[。；;]", eff_title) or len(eff_title) > 50)
    )
    if eff_title and _EXCLUDED.search(eff_title) and not is_bilingual_geo_note and not is_prose_sentence:
        if (
            g in {"supply", ""}
            and hdr_text
            and re.search(r"管治|governance", eff_title, re.I)
            and _SUPPLY.search(hdr_text)
        ):
            return _finish(UNKNOWN, eff_title, inherited=inherited)
        if _GLOSSARY_RE.search(eff_title):
            return _finish(Role("glossary_reference", "SC-3", "exclude"), eff_title, inherited=inherited)
        return _finish(Role("excluded_note", "SC-3", "exclude"), eff_title, inherited=inherited)

    if eff_title and _MIXED_SUMMARY_RE.search(eff_title):
        return _finish(Role("mixed_summary", "SC-2", "review"), eff_title, inherited=inherited)

    if eff_title and _COMPANY.search(eff_title):
        return _finish(
            Role("company_profile", "SC-5", "allow" if g in {"supply", ""} else "exclude"),
            eff_title,
            inherited=inherited,
        )

    if _CIP.search(fields):
        return _finish(
            Role("cip_detail", "SC-5", "allow" if g in {"capacity", ""} else "exclude"),
            eff_title or "CIP",
            inherited=inherited,
        )

    if _CUSTOMER_SUPPLIER.search(fields):
        return _finish(
            Role("customer_or_supplier", "SC-1", "allow" if g in {"supply", "oversea", ""} else "exclude"),
            eff_title,
            inherited=inherited,
        )

    if g == "capacity" and (_CAP.search(hdr_text) or _CAP.search(local_title)) and not _RESERVES_RE.search(fields):
        return _finish(Role("physical_or_project", "SC-1", "allow"), eff_title, inherited=inherited)

    if _SEGMENT.search(eff_title) or _REVENUE.search(eff_title) or has_ixbrl_disagg_axis:
        if g not in {"oversea", ""} and eff_title in {"收入", "收益", "Revenue"} and not has_ixbrl_disagg_axis:
            return _finish(UNKNOWN, eff_title, inherited=inherited)
        return _finish(
            Role("segment_or_disaggregation", "SC-5", "allow" if g in {"oversea", ""} else "exclude"),
            eff_title,
            inherited=inherited,
        )

    if g in {"oversea", ""} and len(eff_title) > 35 and _KPI.search(fields):
        return _finish(Role("operating_kpi", "SC-1", "allow"), eff_title, inherited=inherited)

    if eff_title and len(eff_title) <= 45 and _SUPPLY.search(eff_title):
        if g in {"capacity", "oversea"}:
            r = (
                UNKNOWN
                if (
                    _CAP.search(fields)
                    or _SEGMENT.search(fields)
                    or _REVENUE.search(fields)
                    or _KPI.search(fields)
                    or re.search(r"[:：]\s*\S.{6,}", eff_title)
                )
                else Role("supply_disclosure", "SC-5", "exclude")
            )
            return _finish(r, eff_title, inherited=inherited)
        return _finish(Role("supply_disclosure", "SC-5", "allow"), eff_title, inherited=inherited)

    if g in {"supply", ""} and _SUPPLY.search(fields):
        return _finish(Role("supply_disclosure", "SC-5", "allow"), eff_title, inherited=inherited)

    if g in {"capacity", ""} and _CAP.search(fields) and not _RESERVES_RE.search(fields):
        return _finish(Role("physical_or_project", "SC-1", "allow"), eff_title, inherited=inherited)

    if _SPLIT.search(fields):
        return _finish(
            Role("business_breakdown", "SC-1", "allow" if g in {"oversea", "supply", ""} else "exclude"),
            eff_title,
            inherited=inherited,
        )

    if g in {"oversea", ""} and _KPI.search(fields):
        return _finish(Role("operating_kpi", "SC-1", "allow"), eff_title, inherited=inherited)

    if (hdr_text or rows) and (not eff_title or _BROAD_CHAPTER_WRAPPER_RE.search(eff_title)):
        short_rows = [str(r).strip() for r in rows[:6] if len(str(r).strip()) <= 28]
        hdr_and_rows = f"{hdr_text} {' '.join(short_rows)}".strip()
        row_only_fin = _has_financial_row_majority(rows)
        if hdr_and_rows and not row_only_fin:
            if g == "supply" and _SUPPLY.search(hdr_and_rows):
                return _finish(Role("supply_disclosure", "SC-5", "allow"), eff_title or hdr_and_rows[:80], inherited=inherited)
            if g in {"capacity", ""} and _CAP.search(hdr_and_rows) and not _RESERVES_RE.search(hdr_and_rows):
                return _finish(Role("physical_or_project", "SC-1", "allow"), eff_title or hdr_and_rows[:80], inherited=inherited)
            if _SEGMENT.search(hdr_and_rows) or _REVENUE.search(hdr_and_rows):
                return _finish(
                    Role("segment_or_disaggregation", "SC-5", "allow" if g in {"oversea", ""} else "exclude"),
                    eff_title or hdr_and_rows[:80],
                    inherited=inherited,
                )
            if g == "" and _SUPPLY.search(hdr_and_rows):
                return _finish(Role("supply_disclosure", "SC-5", "allow"), eff_title or hdr_and_rows[:80], inherited=inherited)
            if _SPLIT.search(hdr_and_rows):
                return _finish(
                    Role("business_breakdown", "SC-1", "allow" if g in {"oversea", "supply", ""} else "exclude"),
                    eff_title or hdr_and_rows[:80],
                    inherited=inherited,
                )
            if g in {"oversea", ""} and _KPI.search(hdr_and_rows):
                return _finish(Role("operating_kpi", "SC-1", "allow"), eff_title or hdr_and_rows[:80], inherited=inherited)

    if not eff_title and item_ctx:
        if _EXCLUDED.search(item_ctx):
            return _finish(Role("excluded_note", "SC-3", "exclude"), item_ctx)
        if _STATEMENT.search(item_ctx) and not _STATEMENT_REFERENCE_RE.search(item_ctx):
            is_parent = bool(_PARENT_MARKER_RE.search(item_ctx))
            is_non_pnl = bool(_NON_PNL_STATEMENT_RE.search(item_ctx))
            return _finish(
                Role("parent_statement" if is_parent else "statement_total_only", "SC-4" if g == "oversea" else "SC-2", "exclude"),
                item_ctx,
                is_non_pnl=is_non_pnl,
            )

    return _finish(UNKNOWN, eff_title or item_ctx, inherited=inherited)


def evaluate_fact_source_scope(
    *,
    graph: str,
    section: str = "",
    metric: str = "",
    source_role: Optional[str] = None,
    source_title: str = "",
    row_label: str = "",
    form: str = "",
    industry: str = "",
    is_auxiliary_ref: bool = False,
) -> SourceScopeEvaluation:
    g = str(graph or "").strip().lower()
    sec = str(section or "").strip()
    met = str(metric or "").strip()
    role = str(source_role or "").strip()
    title = unicodedata.normalize("NFKC", str(source_title or "")).strip()

    if is_auxiliary_ref:
        return SourceScopeEvaluation(
            allowed=True,
            decision="allow",
            source_role=role or "unknown",
            source_title=title,
            rule="SC-3",
        )

    if g == "oversea" and sec == "financial_performance":
        advisory: Optional[str] = None
        if role == "parent_statement" or _PARENT_MARKER_RE.search(title):
            advisory = f"parent_statement_advisory: {title or role}"
        elif _NON_PNL_STATEMENT_RE.search(title) or re.search(r"[现現]金流量表[补補]充|cash flow.*supplement", title, re.I):
            advisory = f"non_pnl_statement_advisory: {title or role}"
        return SourceScopeEvaluation(
            allowed=True,
            decision="allow",
            source_role=role or "unknown",
            source_title=title,
            rule="O-1",
            fp_advisory_warning=advisory,
        )

    if role in {"", "unknown", "mixed_summary", "composition_reference", "financial_line"}:
        return SourceScopeEvaluation(
            allowed=True,
            decision="review",
            source_role=role or "unknown",
            source_title=title,
            rule="SC-1" if role in {"", "unknown"} else ("SC-2" if role == "mixed_summary" else "S-2"),
        )

    if role == "segment_or_disaggregation":
        if g == "oversea":
            return SourceScopeEvaluation(True, "allow", role, title, "SC-5")
        if g == "supply" and sec == "main_business_composition":
            return SourceScopeEvaluation(True, "review", role, title, "S-2")
        if g == "supply" and sec in {"major_customers", "major_suppliers"}:
            return SourceScopeEvaluation(True, "allow", role, title, "SC-1")
        return SourceScopeEvaluation(
            False,
            "exclude",
            role,
            title,
            "SC-5",
            code="out_of_scope_source",
            reason=f"Source role {role!r} is not allowed for graph={g!r}, section={sec!r} (title={title!r}).",
        )

    if role == "business_breakdown":
        if g in {"oversea", "supply"}:
            return SourceScopeEvaluation(True, "allow", role, title, "SC-1")
        return SourceScopeEvaluation(
            False,
            "exclude",
            role,
            title,
            "SC-1",
            code="out_of_scope_source",
            reason=f"Source role {role!r} is not allowed for graph={g!r}, section={sec!r} (title={title!r}).",
        )

    if role == "operating_kpi":
        if g == "oversea":
            return SourceScopeEvaluation(True, "allow", role, title, "SC-1")
        return SourceScopeEvaluation(
            False,
            "exclude",
            role,
            title,
            "SC-1",
            code="out_of_scope_source",
            reason=f"Source role {role!r} is not allowed for graph={g!r}, section={sec!r} (title={title!r}).",
        )

    if role == "cip_detail":
        if g == "capacity" and sec in {"construction_project", ""}:
            return SourceScopeEvaluation(True, "allow", role, title, "SC-5")
        return SourceScopeEvaluation(
            False,
            "exclude",
            role,
            title,
            "SC-5",
            code="out_of_scope_source",
            reason=f"Source role {role!r} requires capacity.construction_project (got graph={g!r}, section={sec!r}).",
        )

    if role == "physical_or_project":
        if g == "capacity":
            return SourceScopeEvaluation(True, "allow", role, title, "SC-1")
        return SourceScopeEvaluation(
            False,
            "exclude",
            role,
            title,
            "SC-1",
            code="out_of_scope_source",
            reason=f"Source role {role!r} is allowed only for capacity graph (got graph={g!r}).",
        )

    if role == "supply_disclosure":
        if g == "supply":
            return SourceScopeEvaluation(True, "allow", role, title, "SC-5")
        return SourceScopeEvaluation(
            False,
            "exclude",
            role,
            title,
            "SC-5",
            code="out_of_scope_source",
            reason=f"Source role {role!r} is allowed only for supply graph (got graph={g!r}).",
        )

    if role == "customer_or_supplier":
        if g == "supply" or (g == "oversea" and sec in {"major_customers", "major_suppliers", ""}):
            return SourceScopeEvaluation(True, "allow", role, title, "SC-1")
        return SourceScopeEvaluation(
            False,
            "exclude",
            role,
            title,
            "SC-1",
            code="out_of_scope_source",
            reason=f"Source role {role!r} is not allowed for graph={g!r}, section={sec!r} (title={title!r}).",
        )

    if role == "subsidiary_exhibit":
        if g == "supply" and sec in {"subsidiaries", ""}:
            return SourceScopeEvaluation(True, "slice", role, title, "S-6")
        return SourceScopeEvaluation(
            False,
            "exclude",
            role,
            title,
            "S-6",
            code="out_of_scope_source",
            reason=f"Source role {role!r} is allowed only for supply.subsidiaries (got graph={g!r}, section={sec!r}).",
        )

    if role == "company_profile":
        if (
            g == "supply"
            and sec in {"company_info", "stock_info", ""}
            and met not in _COMPANY_PROFILE_EXCLUDED_METRICS
        ):
            return SourceScopeEvaluation(True, "allow", role, title, "SC-5")
        return SourceScopeEvaluation(
            False,
            "exclude",
            role,
            title,
            "SC-5",
            code="out_of_scope_source",
            reason=f"Source role {role!r} is not allowed for graph={g!r}, section={sec!r}, metric={met!r}.",
        )

    if role in {
        "statement_total_only",
        "parent_statement",
        "financial_restatement",
        "financial_summary",
        "excluded_note",
        "exhibit",
        "glossary_reference",
    }:
        rule_id = "SC-4" if role in {"statement_total_only", "financial_restatement"} and g == "oversea" else "SC-3"
        if role in {"statement_total_only", "parent_statement", "financial_summary"} and g != "oversea":
            rule_id = "SC-2"
        return SourceScopeEvaluation(
            False,
            "exclude",
            role,
            title,
            rule_id,
            code="out_of_scope_source",
            reason=f"Excluded source_role={role!r} for graph={g!r}, section={sec!r} (title={title!r}).",
        )

    _ = (row_label, form, _is_runtime_financial_industry(industry))
    return SourceScopeEvaluation(
        allowed=True,
        decision="review",
        source_role=role,
        source_title=title,
        rule="SC-6",
    )


def evaluate_ref_source_scope(
    ref: Any,
    *,
    graph: str,
    section: str = "",
    metric: str = "",
    form: str = "",
    industry: str = "",
    is_auxiliary_ref: bool = False,
) -> SourceScopeEvaluation:
    if isinstance(ref, Mapping):
        s_role = ref.get("source_role")
        s_title = str(ref.get("source_title") or "")
    else:
        s_role = getattr(ref, "source_role", None)
        s_title = str(getattr(ref, "source_title", "") or "")
    return evaluate_fact_source_scope(
        graph=graph,
        section=section,
        metric=metric,
        source_role=s_role,
        source_title=s_title,
        form=form,
        industry=industry,
        is_auxiliary_ref=is_auxiliary_ref,
    )

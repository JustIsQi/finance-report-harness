"""General, zero-hardcoding prompts and page/table range parsers for extraction."""
from __future__ import annotations

import re
from typing import Any, Optional, Sequence

from finance_report_harness.source_extractor.adapter import SourceExtractionRequest

_TABLE_PREFIX_RANGE_RE = re.compile(
    r"\btables?[_\s-]*#?\s*(\d+)\s*(?:[-–—~]\s*(?:tables?[_\s-]*)?#?\s*(\d+))?",
    re.I,
)
_HASH_RANGE_RE = re.compile(
    r"#\s*(\d+)(?:\s*[-–—~]\s*#?\s*(\d+))?",
)
_TABLE_TOKEN_DETECT_RE = re.compile(r"\btables?[_\s-]*#?\d+|#\s*\d+", re.I)
_PAGE_RANGE_TOKEN_RE = re.compile(r"^\s*(?:p(?:ages?|gs?)?\.?\s*)?(\d+)\s*(?:[-–—~]\s*(\d+))?\s*$", re.I)


def _append_table_range(seen: list[str], start: int, end: int) -> None:
    if start <= 0 or end <= 0:
        return
    lo, hi = (start, end) if start <= end else (end, start)
    if hi - lo > 50:
        hi = lo + 50
    for n in range(lo, hi + 1):
        tid = f"table_{n:04d}"
        if tid not in seen:
            seen.append(tid)


def parse_table_hints(page_range: str = "", chapter_title: str = "") -> list[str]:
    """Extract zero-padded ``table_NNNN`` hints from ``page_range`` and ``chapter_title``.

    Supports:
    - Single IDs: ``"table_45"``, ``"table_0045"``, ``"Table-12"``, ``"table #7"``
    - Ranges: ``"table_0185-0186"``, ``"table_15-16"``, ``"#45-#47"``
    - Hash lists: ``"HTML tables #45 & #50"``, ``"tables #45, #50"``
    """
    combined_parts = [p for p in (str(page_range or "").strip(), str(chapter_title or "").strip()) if p]
    if not combined_parts:
        return []

    seen: list[str] = []
    for text in combined_parts:
        # Collect (pos, start, end) matches from both patterns so output preserves source order
        hits: list[tuple[int, int, int]] = []
        occupied_spans: list[tuple[int, int]] = []

        for m in _TABLE_PREFIX_RANGE_RE.finditer(text):
            s = int(m.group(1))
            e = int(m.group(2)) if m.group(2) else s
            hits.append((m.start(), s, e))
            occupied_spans.append((m.start(), m.end()))

        for m in _HASH_RANGE_RE.finditer(text):
            # Skip #N tokens already consumed inside a table #N match
            if any(lo <= m.start() < hi for lo, hi in occupied_spans):
                continue
            s = int(m.group(1))
            e = int(m.group(2)) if m.group(2) else s
            hits.append((m.start(), s, e))

        hits.sort(key=lambda item: item[0])
        for _, s, e in hits:
            _append_table_range(seen, s, e)

    return seen


def parse_page_range(
    page_range: str = "",
    target_pages: Optional[Sequence[int]] = None,
) -> list[int]:
    """Parse 1-indexed PDF page numbers from ``page_range`` and ``target_pages``.

    Examples:
        ``"18,45-48"`` -> ``[18, 45, 46, 47, 48]``
        ``"table_45,table_50"`` -> ``[]`` (HTML table hints are not PDF page numbers)
    """
    pages: set[int] = set()
    if target_pages:
        for p in target_pages:
            try:
                val = int(p)
            except (TypeError, ValueError):
                continue
            if val > 0:
                pages.add(val)

    if page_range:
        for raw_tok in re.split(r"[,;，；]+", str(page_range)):
            tok = raw_tok.strip()
            if not tok or _TABLE_TOKEN_DETECT_RE.search(tok):
                continue
            m = _PAGE_RANGE_TOKEN_RE.match(tok)
            if not m:
                continue
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else start
            if start <= 0 or end <= 0:
                continue
            lo, hi = (start, end) if start <= end else (end, start)
            if hi - lo > 200:
                hi = lo + 200
            for p in range(lo, hi + 1):
                pages.add(p)

    return sorted(pages)


_GRAPH_SCHEMA_SPECS: dict[str, dict[str, Any]] = {
    "supply": {
        "graph": "supply",
        "sections": [
            "major_suppliers",
            "major_customers",
            "supply_chain_summary",
            "main_business_composition",
            "product_volumes",
            "shareholders",
            "subsidiaries",
            "related_companies",
            "related_transactions",
            "persons",
            "company_info",
            "stock_info",
        ],
        "metrics_by_section": {
            "major_suppliers": [
                "supply_amount",
                "supply_percentage",
                "supply_content",
                "rank",
                "is_related_party",
                "is_major_supplier",
            ],
            "major_customers": [
                "customer_amount",
                "customer_percentage",
                "business_content",
                "rank",
                "is_related_party",
                "is_major_customer",
            ],
            "supply_chain_summary": [
                "top5_customers_sales_amount",
                "top5_customers_sales_ratio",
                "top5_customers_related_amount",
                "top5_customers_related_ratio",
                "top5_suppliers_purchase_amount",
                "top5_suppliers_purchase_ratio",
                "top5_suppliers_related_amount",
                "top5_suppliers_related_ratio",
            ],
            "main_business_composition": [
                "revenue",
                "cost",
                "gross_profit",
                "revenue_percentage",
                "gross_profit_margin",
                "revenue_yoy",
                "cost_yoy",
                "gross_profit_margin_yoy",
                "business_country",
                "business_description",
            ],
            "product_volumes": [
                "production_volume",
                "sales_volume",
                "inventory_volume",
                "production_yoy",
                "sales_yoy",
                "inventory_yoy",
            ],
            "shareholders": [
                "shareholding_percentage",
                "share_percentage",
                "vote_percentage",
                "period_end_holdings",
                "report_period_change_amount",
                "restricted_shares",
                "unrestricted_shares",
                "pledge_freeze_amount",
                "shareholder_type",
                "shareholder_nature",
                "share_type",
                "pledge_freeze_status",
                "concerted_action_note",
                "is_major_shareholder",
            ],
            "subsidiaries": [
                "ownership_percentage",
                "direct_ownership_percentage",
                "indirect_ownership_percentage",
                "vote_percentage",
                "investment_amount",
                "registered_capital",
                "total_assets",
                "net_assets",
                "revenue",
                "operating_profit",
                "net_profit",
                "subsidiary_type",
                "investment_method",
                "is_wholly_owned",
                "is_consolidated",
                "registration_place",
                "business_place",
                "business_scope",
            ],
            "related_companies": [
                "relationship",
                "related_party_type",
                "relationship_percentage",
                "business_scope",
            ],
            "related_transactions": [
                "current_amount",
                "previous_amount",
                "approved_quota",
                "transaction_ratio",
                "is_exceeded",
                "relationship",
                "transaction_category",
                "transaction_content",
            ],
            "persons": [
                "position",
                "sex",
                "birth",
                "education_level",
                "is_active",
                "person_name_en",
                "term_start_date",
                "term_end_date",
                "status_change_time",
                "compensation",
                "paid_by_related_party",
                "period_start_shares",
                "period_end_shares",
            ],
            "company_info": [
                "company_name",
                "company_name_en",
                "company_abbr",
                "registration_place",
                "business_place",
                "industry",
                "business_scope",
                "company_qualification",
                "is_bond_issuer",
                "actual_controller",
                "controlling_shareholder",
                "total_assets",
                "net_assets",
                "registered_capital",
            ],
            "stock_info": [
                "stock_code",
                "stock_name",
                "stock_type",
                "exchange",
                "list_dt",
                "list_status",
                "total_share_capital",
                "circulating_share_capital",
                "risk_warning_status",
                "risk_warning_time",
                "cancel_risk_warning_time",
            ],
        },
        "required_fields": ["ref_id", "section", "entity", "metric", "raw_value", "value"],
    },
    "capacity": {
        "graph": "capacity",
        "sections": [
            "product_capacity",
            "plant_base_capacity",
            "construction_project",
            "fundraising_project",
        ],
        "metrics_by_section": {
            "product_capacity": [
                "capacity_value",
                "capacity_value_design",
                "capacity_value_actual",
                "capacity_under_construction",
                "production_volume",
                "sales_volume",
                "inventory_volume",
                "capacity_utilization_rate",
                "capacity_status",
            ],
            "plant_base_capacity": [
                "capacity_value",
                "capacity_value_design",
                "capacity_value_actual",
                "capacity_under_construction",
                "production_volume",
                "sales_volume",
                "capacity_utilization_rate",
                "capacity_status",
                "commissioning_date",
            ],
            "construction_project": [
                "investment_amount",
                "investment_amount_planned",
                "investment_amount_reported",
                "investment_amount_accumulated",
                "transfer_to_fixed_assets",
                "project_progress",
                "capacity_status",
                "commissioning_date",
                "funding_source",
            ],
            "fundraising_project": [
                "investment_amount_planned",
                "investment_amount_reported",
                "investment_amount_accumulated",
                "project_progress",
                "capacity_status",
                "commissioning_date",
                "funding_source",
            ],
        },
        "table_roles": ["cip_balance", "cip_movement", "mda_investment", "committed", "changed", "overraised"],
        "required_fields": ["ref_id", "section", "entity", "metric", "raw_value", "value", "period_end", "period_type"],
    },
    "oversea": {
        "graph": "oversea",
        "sections": [
            "business_segments",
            "products_services",
            "geographic_markets",
            "financial_performance",
            "operations_data",
            "major_customers",
            "major_suppliers",
        ],
        "metrics_by_section": {
            "business_segments": [
                "revenue", "cost", "gross_profit", "gross_margin", "operating_income",
                "net_income", "pretax_income", "operating_expenses",
            ],
            "products_services": [
                "revenue", "cost", "gross_profit", "gross_margin", "operating_income",
            ],
            "geographic_markets": [
                "revenue", "cost", "gross_profit", "gross_margin", "operating_income",
            ],
            "financial_performance": [
                "revenue", "cost", "gross_profit", "gross_margin", "operating_income",
                "pretax_income", "net_income",
            ],
            "operations_data": ["<disclosed operational KPI name>"],
            "major_customers": ["customer_name", "concentration"],
            "major_suppliers": ["supplier_name", "supply_content"],
        },
        "required_fields": ["ref_id", "section", "entity", "metric", "raw_value", "value", "period_end", "period_type"],
    },
}


def build_schema_spec(graph: str) -> dict[str, Any]:
    """Return the structured schema specification for ``schema_spec`` tool calls."""
    g = str(graph or "oversea").strip().lower()
    spec = dict(_GRAPH_SCHEMA_SPECS.get(g, _GRAPH_SCHEMA_SPECS["oversea"]))
    spec["general_rules"] = [
        "Ground every fact with a registered session ref_id and exact printed raw_value.",
        "Extract ALL disclosed comparative periods, never drop prior-year/prior-quarter columns.",
        "Never conflate 3-month Q vs 6/9-month YTD columns on quarterly/interim reports.",
        "Never submit anonymous entities, summary/total rows, non-capacity working-capital uses, or Other/其他 residual rows.",
        "Never emit 0 or 0.0 for blank, dash ('-', '—'), or N/A cells.",
        "Always preserve '%' on percentages/ratios and inspect table unit banners & iXBRL scale.",
    ]
    return spec


def _graph_specific_rules(
    graph: str,
    sections_hint: Optional[Sequence[str]] = None,
) -> str:
    g = str(graph or "").strip().lower()
    if g == "supply":
        return (
            "TARGET GRAPH: `supply` (Supply Chain, Main Business & Corporate Structure — All 12 Sections)\n"
            "Allowed `section` values and canonical `metric` names:\n"
            "- `major_suppliers`: named suppliers ONLY -> `supply_amount`, `supply_percentage` (with `%`), `supply_content`, `rank`, `is_related_party`, `is_major_supplier`.\n"
            "- `major_customers`: named customers ONLY -> `customer_amount`, `customer_percentage` (with `%`), `business_content`, `rank`, `is_related_party`, `is_major_customer`.\n"
            "  * Extract ALL disclosed comparative years (e.g., 2025, 2024, 2023 in multi-year customer/supplier concentration tables) with exact `period_start`, `period_end`, `period_type` on each fact. Include EVERY named customer/supplier row printed in multi-year tables even when the current-year column shows `'-'` / `'*'` / `'<10%'` and amounts/percentages are disclosed only in prior comparative year columns!\n"
            "  * DEFINED SHORT-ALIAS RESOLUTION: When a customer or supplier in a table or narrative paragraph appears as an acronym, abbreviation, or short name without a legal entity suffix (`Inc.`, `Corp.`, `Corporation`, `Limited`, `Ltd.`, `Company`, `Co.`, `有限公司`), ALWAYS read the introducing paragraph / table footnotes OR call `search_source(query='<short_name>')` to resolve its FULL legal entity name from the filing's Definitions/Glossary or introductory text before calling `submit_facts`.\n"
            "  * LANGUAGE FIDELITY: Never machine-translate entity names across languages! On monolingual pages (pure Chinese or pure English), copy the exact printed language verbatim. On side-by-side dual-column bilingual HKEX pages (printing Chinese and English side by side on the same page), NEVER mix Chinese and English entities or attributes across columns — extract 100% of entities, natures, and descriptions strictly from the English column when `Target Chapter / Topic` (`chapter_title`) is in English, and strictly from the Chinese column when `Target Chapter / Topic` is in Chinese.\n"
            "  * Copy full legal entity names VERBATIM (never drop leading `\"The \"` or legal suffixes `\", Inc.\"`, `\"Corporation\"`, `\"Limited\"`, `\"Co., Ltd.\"`, `\"集團有限公司\"`, `\"股份有限公司\"`; ONLY strip trailing quoted short-name definitions like `(\"Short\")` or `（「简称」）`). Keep group entity names concise and faithful to the defined full name (e.g., `\"<Name> Group\"` rather than verbose `\"<Name> and its subsidiaries\"` when the filing defines the group name).\n"
            "  * On PDF filings, read BOTH `read_pdf_page` narrative paragraphs AND `pdf_table_grid` tables to capture named customer/supplier percentages as well as `supply_chain_summary` top-5 aggregate figures; on wide multi-column Chinese tables (`营业收入构成`, `产销量`), call `render_crop` whenever `pdf_table_grid` shows merged or shifted columns.\n"
            "  * If top-5 customers/suppliers are anonymized (e.g., 第一名, 客户A, Supplier 1), DO NOT emit them in `major_customers`/`major_suppliers`; emit ONLY the aggregate totals into `supply_chain_summary`.\n"
            "- `supply_chain_summary` (`entity=\"total\"`): `top5_customers_sales_amount`, `top5_customers_sales_ratio`, `top5_customers_related_amount`, `top5_customers_related_ratio`, `top5_suppliers_purchase_amount`, `top5_suppliers_purchase_ratio`, `top5_suppliers_related_amount`, `top5_suppliers_related_ratio`. Extract ONLY top-5 aggregate totals (`前五名`/`五大客戶`/`五大供應商`/`five largest`) — NEVER map single-largest customer/supplier (`最大客戶`/`最大供應商`/`largest customer/supplier`) into `top5_*`!\n"
            "- `main_business_composition`: by product/industry/region (include optional `business_type` = `分行业`/`分产品`/`分地区`, including portfolio rental/lease revenue tables partitioning 100% of portfolio rent such as `Annual Rent` and `% of Annual Rent` by state/region/property type — NEVER partial single-fee sub-schedules breaking down only one fee line summing to <50% of total company revenue) -> `revenue`, `cost`, `gross_profit`, `revenue_percentage`, `gross_profit_margin` (with `%`), `revenue_yoy`, `cost_yoy`, `gross_profit_margin_yoy`, `business_country`, `business_description`. On MD&A segment discussion pages discussing geographic or business segments with YoY revenue growth rates (`revenue_yoy`), geographic coverage (`business_country`), and operational scope (`business_description`), extract those into `main_business_composition`. On A-share MD&A pages, extract quantitative revenue/margin/YoY disclosures from BOTH tables AND narrative paragraphs under `主营业务分行业/分产品/分地区情况` (including named industry sub-sectors and `境内`/`境外` regional breakdowns); NEVER map `成本分析表`'s cost-input element rows (`原材料`, `人工`, `制造费用`, `折旧`, `能源`) or share-of-cost column (`占总成本比例(%)`) into `main_business_composition`! On US/HK customer-type or sales-channel revenue breakdown tables whose rows partition 100% of total net sales, ANY row representing a >=10% named single customer MUST be submitted in BOTH `major_customers` (`entity=<customer name>`, `customer_amount`, `customer_percentage`) AND `main_business_composition` (`entity=<verbatim row label>`, `revenue`, `revenue_percentage`) so `main_business_composition` covers 100% of the table's rows.\n"
            "  * CONTRACT S-2 (1ST-LEVEL PRIMARY AXIS ONLY): In `main_business_composition`, extract ONLY 1st-level single-axis rows (primary product/industry/segment/region totals); NEVER emit 2D `Product × Region` or `Segment × Customer/Region` cross-tab interior cells when 1st-level totals exist! On 2D `[Revenue-Component Rows × Reportable Segment Columns]` tables (where columns are reportable operating segments and rows are disaggregated revenue-component types with a `Total` row per segment column), emit ONLY the reportable segment column totals (never individual component rows or `Total ...` summary rows); on 2D `[Customer/Product × Segment + Total]` tables, emit ONLY 1st-level single-axis marginals verbatim (1st-level Segment totals or the 1st-level Customer/Product Total column), NEVER 2D `<Segment> - <Customer/Region>` cross-tab cells! Whenever a revenue composition table prints a `% Change` / `YoY %` column alongside current-period revenue, ALWAYS extract `revenue_yoy` (with `%`); whenever a segment summary table prints a products/services description column per segment, ALWAYS extract `business_description`. NEVER emit corporate/elimination/reconciliation rows (`Corporate and Eliminations`, `Intersegment`, `Corporate/Other`, `Total revenues from contracts with customers`, `Total <Category> Revenue`), and NEVER declare `no_disclosures` on a US/HK revenue disaggregation table!\n"
            "- `product_volumes`: `production_volume`, `sales_volume`, `inventory_volume`, `production_yoy`, `sales_yoy`, `inventory_yoy` (with exact physical `unit`).\n"
            "- `shareholders` (`entity` = verbatim shareholder full name; ALWAYS inspect `table_footnotes` and `above_table_context` returned by `pdf_table_grid` to expand short aliases or surname placeholders like `<Surname>先生`/`<Surname>女士` into their full personal/legal names, and keep single-script entity names matching the filing/chapter language without concatenating Chinese + English): `shareholding_percentage`, `share_percentage`, `vote_percentage` (with `%`), integer share counts (`period_end_holdings`, `report_period_change_amount`, `restricted_shares`, `unrestricted_shares`, `pledge_freeze_amount` — always include exact share `unit` such as `股`/`万股`/`亿股`/`千股`; ALWAYS extract explicitly printed `0` cells such as `pledge_freeze_amount = 0` alongside `pledge_freeze_status = 无` or `restricted_shares = 0`, skipping ONLY blank or dash cells), `shareholder_type`, `shareholder_nature` (ALWAYS preserve printed `shareholder_nature` verbatim, INCLUDING `\"其他\"`, `\"境内自然人\"`, `\"境外法人\"`, `\"国有法人\"`), `share_type`, `pledge_freeze_status`, `concerted_action_note`, `is_major_shareholder`. Preserve complete shareholder account names verbatim INCLUDING hyphenated fund/insurance/portfolio suffixes (`<Institution>－<Product/Fund Suffix>`) — NEVER strip `-产品`/`-基金` suffixes! Skip the issuer's own treasury-stock / share-repurchase account (`回购专用证券账户` / `Treasury shares`) when it appears as a footnote or separate line outside the ranked top-10 shareholders. When a shareholder table groups holdings by share class (e.g., `A類股份` / `B類股份` / `Class A` / `Class B` / `A股` / `H股`), ALWAYS include `share_type` on every fact; on HKEX SFO substantial-shareholder tables, extract ONLY Long positions (`好倉` / `(L)`) printed inside the `主要股東`/`Substantial Shareholders` table itself — NEVER emit Short positions (`淡倉` / `(S)`), Lending pool (`可供借出的股份` / `(P)` / `核准借出代理人`), or intermediate controlled-subsidiary share breakdowns mentioned only inside the explanatory `Notes:` / `附註：` text below the table as separate `shareholders` rows (use `Notes:` ONLY to expand a short table row name into its full legal corporate name), ALWAYS extract the `Capacity / Nature of interest` (`身份／權益性質`) column as `metric=\"shareholder_nature\"` (e.g., `Beneficial owner` / `實益擁有人`, `Interest in a controlled corporation` / `受控制法團權益`) for EVERY long-position shareholder row, and apply `DEFINED SHORT-ALIAS RESOLUTION` whenever a corporate shareholder is printed in the table as a 1–2 word defined short name/acronym without a legal suffix (`Limited`/`Ltd.`/`Inc.`/`有限公司`), resolving its full legal corporate name from the table footnotes on the same/next page (or via `search_source`); on HKEX Directors' & Chief Executive's Interests tables that print multiple capacity columns or sub-rows per director (`Personal interests`, `Corporate interests`, `Family interests`, plus a `Total` long-position shares & `%` column), emit the director's **aggregate Total Long position** (`Total` shares and total `%` of issued shares) rather than only the first capacity sub-column! On A-share pages printing BOTH `前十名股东持股情况` and `前十名无限售条件股东持股情况`, extract `period_end_holdings`, `shareholding_percentage`, `report_period_change_amount`, `restricted_shares`, `pledge_freeze_*`, and `shareholder_nature` STRICTLY row-by-row from `前十名股东持股情况` anchored to `pdf_cell` refs (NEVER pair wrapped multi-line fund names with column-major bare-number `pdf_line`s or mix row indices across the two tables!), AND ALSO inspect any companion `前10名无限售条件股东持股情况` (`前十名无限售条件股东持股情况`) table on the target page(s) to extract `unrestricted_shares` (`报告期末持有无限售条件股份数量`) and `share_type` (`股份种类`, e.g., `人民币普通股`, `境外上市外资股`) for every row printed on the target page(s), anchored strictly to `pdf_cell` refs! On PRC A-share `前十名无限售条件股东持股情况` tables where a shareholder holds multiple share classes (e.g., `人民币普通股` and `境外上市外资股`), emit the shareholder's single summed total `unrestricted_shares` (`报告期末持有无限售条件股份数量`) rather than splitting `unrestricted_shares` into two per-class numbers (while still recording all disclosed `share_type` values).\n"
            "  * STRICT TOP-10 TABLE BOUNDARY & HKEX % / CONCERTED-ACTION RULES (Contract S-3): Extract `shareholders` ONLY from `前十名股东持股情况` and `前十名无限售条件股东持股情况` — NEVER extract the separate `前十名有限售条件股东持股数量及限售条件` (executive equity-incentive restricted-share unlock schedule) table into `shareholders`! On HKEX multi-class SFO tables printing BOTH `% of relevant class` (`佔該類別股份百分比`) AND `% of total issued shares` (`佔已發行股份總數百分比`), map `% of relevant class` to `shareholding_percentage` and `% of total issued shares` to `share_percentage`. Emit `concerted_action_note` ONLY on the specific shareholder row(s) that explicitly print an affiliation/concerted-action note in the table (NEVER fan out one footnote paragraph across all top-10 rows!), and NEVER put share-increase/buyback plans (`增持计划`) into `concerted_action_note`!\n"
            "- `subsidiaries` (`entity` = verbatim subsidiary full name): `ownership_percentage`, `direct_ownership_percentage`, `indirect_ownership_percentage`, `vote_percentage` (with `%`), `investment_amount`, `registered_capital`, `total_assets`, `net_assets`, `revenue`, `operating_profit`, `net_profit`, `subsidiary_type`, `investment_method`, `is_wholly_owned`, `is_consolidated`, `registration_place`, `business_place`, `business_scope`. STRICT SUBSIDIARY vs ASSOCIATE/JV BOUNDARY: In Note `在其他主体中的权益`, put ONLY `在子公司中的权益` (`企业集团的构成` / controlled subsidiaries) into `subsidiaries` — put `在合营企业或联营企业中的权益` (`重要的合营企业或联营企业` / joint ventures & associates without financial balance/P&L table rows) into `related_companies` (`relationship_percentage`, `business_scope`, `relationship`). However, in MD&A `主要控股参股公司分析` tables that disclose company financial metrics (`注册资本`, `总资产`, `净资产`, `营业收入`, `营业利润`, `净利润`, `主营业务`), extract ALL rows printed in that table (both controlled subsidiaries and >=10%-impact associates/JVs) into `subsidiaries` (setting `subsidiary_type=\"参股公司\"` or the printed `公司类型` for associates/JVs) so their financial figures are preserved! SUBSIDIARY_TYPE & BOOLEAN GROUNDING RULE: Emit `subsidiary_type`, `is_wholly_owned`, and `is_consolidated` ONLY when the source table has an explicit column for them (`子公司类型`/`公司类型`/`是否全资`/`是否合并`) or narrative M&A prose explicitly states them — NEVER invent `subsidiary_type=\"subsidiary\"`, `is_wholly_owned=True`, `is_consolidated=True`, or redundant `ownership_percentage` alongside `direct_ownership_percentage`/`indirect_ownership_percentage` on standard `企业集团的构成` tables, and NEVER use table-change headings like `报告期内新增子/孙公司` as `subsidiary_type`! NEVER map `少数股东持股比例` (minority / non-controlling shareholder %) to `ownership_percentage`! Never infer `registration_place` or `business_place` from a stock-exchange listing phrase (e.g., `'listed on a securities exchange'`) unless the city/country of registration or principal business operations is explicitly stated. COMPLETED ACQUISITIONS ONLY: extract ONLY completed acquisitions / consolidated subsidiaries as of the report period — NEVER extract pending, proposed, or unclosed takeover offers / acquisition agreements (e.g., 'published a takeover offer', 'entered into an agreement to acquire', 'subject to closing/regulatory approval' not yet completed/consolidated) into `subsidiaries`! NAMING RULE: In Note `企业集团的构成`, copy `子公司名称` VERBATIM as printed in the table; in MD&A `主要控股参股公司分析` tables or narrative M&A prose where a subsidiary is printed as a defined short alias without a legal corporate suffix (`有限公司`/`股份有限公司`/`Limited`/`Ltd.`), resolve its statutory full legal name from `释义`/`Definitions` via `search_source` (keep verbatim if not defined in `释义`). In `主要控股参股公司分析` tables (including transposed tables where columns are subsidiaries and rows are metrics), extract ONLY current-period `报告期净利润` as `net_profit` (NEVER `上一报告期净利润`) and ALWAYS extract `主营业务` as `business_scope` for every subsidiary! In `合并范围的变更` (`新设` / `合并范围减少`) tables on target pages, extract `股权变动方式` (`新设`/`注销`/`处置`) -> `investment_method`, `实际出资额` -> `investment_amount`, and `认缴出资比例`/`持股比例` -> `ownership_percentage`! US `Exhibit 21` / `Exhibit 21.1` (10-K) and `Exhibit 8` / `Exhibit 8.1` (20-F) subsidiary lists are IN-SCOPE exclusively for `supply` `subsidiaries` when targeted — extract every named subsidiary and its disclosed `registration_place` (plus `ownership_percentage` or hierarchy footnotes when explicitly printed), while excluding all other `Exhibits`. DUAL `持股比例` (`直接` vs `间接`) RIGHT-ALIGNED GUARD: In PRC CAS Note `企业集团的构成`, the rightmost 3 columns are ALWAYS `持股比例-直接 | 持股比例-间接 | 取得方式` (counting from the right: last column = `取得方式`, 2nd from right = `间接`, 3rd from right = `直接`)! ALWAYS check `p-1` headers AND call `render_crop` on headerless continuation pages or rows with a blank/dash `直接` cell — when the 3rd-from-right (`直接`) cell is blank and the 2nd-from-right (`间接`) cell has a printed percentage (`<X>%`), emit `indirect_ownership_percentage` (`间接`), NEVER `direct_ownership_percentage`! On headerless continuation pages of multi-page `企业集团的构成` where `p-1` also lacks headers, do NOT walk backward page-by-page (`p-2, p-3...`) — call `search_source(query=\"企业集团的构成\")` once to locate the header page, and NEVER extract half-cut bottom/top rows outside `pdf_table_grid` `pdf_cell` rows whose text is truncated mid-phrase across a page break onto a non-target page. On completed M&A / business combination notes or narrative subsidiary acquisition paragraphs on target pages (e.g., 'completed the acquisition of a controlling equity interest in <Target>'), extract `subsidiary_type`, `investment_method=\"acquisition\"`, `investment_amount` (consideration), `net_assets` (acquired net assets), `revenue`, `business_scope`, and `business_place` (plus `is_wholly_owned`/`is_consolidated` ONLY when explicitly stated in the prose), resolving `<Target>`'s full legal name from Definitions/Introduction via `search_source`.\n"
            "- `related_companies` (`entity` = verbatim related party full legal name — resolve defined short aliases lacking legal suffixes like `\"<Short Name>\"` via `释义`/Definitions/footnotes; when a related-party note defines a group short name like `X及其子公司（除本集团控制的实体外）（「X集团」）` or `X and its subsidiaries (excluding the Group) (\"X Group\")`, ALWAYS use the defined group name `X集团` / `X Group` as `entity` rather than the verbose exclusion clause): `relationship`, `related_party_type`, `relationship_percentage` (with `%`), `business_scope`. IMPORTANT: `其他关联方情况` and balance-sheet `关联方应收应付款项` (`应收账款`/`应付账款`/`预付款项`/`其他应收款`/`其他应付款`/accounts receivable or payable) establish `related_companies` (`related_party_name`, `relationship`, `related_party_type`), NEVER `related_transactions`! NEVER emit balance-sheet accounting line-item headings (accounts receivable/payable, prepayments, right-of-use assets, accrued expenses, lease liabilities) as `related_party_name` entity rows! ALWAYS extract the printed `relationship` / `related_party_type` cell verbatim, INCLUDING `\"其他\"` or `\"其他关联方\"`; where the relationship column (`与本企业关系`/`关联关系`) uses vertically merged cells or section subheadings, propagate that relationship to EVERY row in the group! For balance-sheet related-party receivable/payable tables (`应收项目`/`应付项目`/`应付账款`/`其他应付款`) that list counterparty names WITHOUT a relationship column, emit one fact per unique counterparty row with `section=\"related_companies\"`, `entity=<counterparty name>`, `metric=\"related_party_name\"`, `value=<counterparty name>` — in addition to any numbered explanatory footnotes on the same page (`related_transactions.transaction_content`). Never put transaction/deposit descriptions into `related_companies.relationship`, and NEVER skip the table rows!\n"
            "- `related_transactions` (`entity` = verbatim related party full legal name, resolving defined short aliases via `释义`/Definitions/footnotes and using defined group names like `X集团` / `X Group` rather than verbose exclusion clauses — STRICTLY for P&L/flow transactions such as purchases/sales of goods or services, leases, guarantees, loans, and remuneration; NEVER balance-sheet receivable/payable balances): `current_amount`, `previous_amount`, `approved_quota`, `transaction_ratio` (with `%`), `is_exceeded`, `relationship`, `transaction_category`, `transaction_content`. ALWAYS set `transaction_category` to the specific transaction nature / section heading (e.g., `采购商品/接受劳务`, `出售商品/提供劳务`, `利息收入`, `利息支出`, or the specific service-fee nature heading) on EVERY row of a related-party transaction table — NEVER use an overall generic table title (such as transactions-and-balances summary titles) as `transaction_category`! On annual-cap (`年度上限`/`annual cap`) disclosures, extract ONLY the current reporting year's annual cap (skip historical prior-year caps when current-year caps are printed). ALWAYS emit printed `relationship` verbatim (including `\"其他\"`/`\"其他关联方\"`, propagating vertically merged cells or section subheadings to every row in the group), extract numbered explanatory footnotes describing guarantees/deposits/prepayments into `transaction_content`, and attach `row_id` (or identical `transaction_content` and `transaction_category`) on every atomic fact belonging to the same transaction row so all fields group into one transaction record. For narrative connected-transaction paragraphs, keep `raw_value` as an exact short verbatim phrase from the anchored `pdf_cell`/`pdf_line` while putting the complete sentence/clause summarizing the agreement in `value` for `transaction_content`.\n"
            "  * SINGLE-ROW CAP+ACTUAL, PARENT-SUB GROUP & AGGREGATE MULTI-PARTY GUARD: When a continuing connected transaction paragraph/table states BOTH an annual cap (`年度上限`) and an actual amount (`實際發生額`) for the SAME `(counterparty, transaction_category)`, emit BOTH `approved_quota` AND `current_amount` on the **SAME** row (using identical `row_id` and `transaction_category` — NEVER split cap and actual into two separate duplicate rows!). **Parent vs Fellow-Subsidiary Group Preservation (Contract N-2)**: in financial-statement related-party notes distinguishing `母公司` (Parent) from `母公司之子公司` / `同系附属公司` / `Fellow subsidiaries`, resolve `母公司` to the parent's legal name, keep `母公司之子公司` verbatim as `entity=\"母公司之子公司\"` (NEVER collapse `母公司之子公司` rows into the parent's legal name!), and copy the printed note subheading (`母公司` / `母公司之子公司`) verbatim as `relationship`! NEVER duplicate, split, or attach a single combined multi-party aggregate table total (`向關聯方提供服務合計`) onto an individual counterparty when per-counterparty amounts are not separately printed — emit per-counterparty `current_amount`/`previous_amount` ONLY when separately printed per counterparty!\n"
            "- `persons` (`entity` = verbatim executive/director/supervisor name): `position`, `sex`, `birth`, `education_level`, `is_active`, `person_name_en`, `term_start_date`, `term_end_date`, `status_change_time`, `compensation`, `paid_by_related_party`, `period_start_shares`, `period_end_shares` (include exact share `unit`). NEVER submit an executive's age (`65歲`, `65岁`, `aged 65`) into `birth` (`birth` is ONLY a birth year or birth date like `1960` or `1960-05`). For `education_level`, emit ONLY concise canonical academic degree labels (`博士`, `硕士`/`碩士`, `学士`/`學士`, `本科`, `大专`/`大專`, `中专`, `高中`, `MBA`, `EMBA`, `PhD`, `Master`, `Bachelor`) — preserve the exact printed Chinese degree term (`學士`/`学士` vs `本科`, `碩士` vs `硕士`) verbatim without rewriting `學士` into `本科`, and NEVER emit full university/major descriptions or professional licenses (`CPA`/`FCA`/`會計師公會會員`). On HKEX / English director biographies, copy full printed titles verbatim (`Executive Director`, `Non-executive Director`, `Independent Non-executive Director`, `Chief Executive Officer`, `Chief Financial Officer` — NEVER abbreviate them to `ED`, `NED`, `INED`, `CEO`, `CFO`!), extract `term_start_date` (appointment year/month), `status_change_time` (if appointed/redesignated/retired), and emit `is_active` ONLY when an explicit status table column `任职状态` is printed or narrative text states resignation/departure `is_active=\"false\"` — NEVER synthesize `is_active=\"true\"` on HKEX biography prose!\n"
            "- `company_info` (`entity` = issuer name — extract ONLY non-financial corporate registration/profile disclosures from Note 1 `公司基本情况` / `公司简介` or company-profile pages, NEVER balance-sheet totals): `company_name`, `company_name_en`, `company_abbr`, `registration_place`, `business_place`, `industry`, `business_scope`, `company_qualification`, `is_bond_issuer`, `actual_controller`, `controlling_shareholder`, `registered_capital`. On company-profile / Note 1 `公司基本情况` pages, emit `company_info.company_abbr`, `company_info.company_qualification` (e.g., legal form such as public limited company), `company_info.registration_place`, and `company_info.business_place`.\n"
            "- `stock_info` (`entity` = stock code — extract ONLY from `股票简况` / `股份变动及股东情况` share-capital & listing-profile tables, NEVER from balance-sheet face lines): `stock_code`, `stock_name`, `stock_type`, `exchange`, `list_dt`, `list_status`, `total_share_capital`, `circulating_share_capital` (include exact share `unit`), `risk_warning_status`, `risk_warning_time`, `cancel_risk_warning_time`.\n"
            "- CONTINUATION-TABLE HEADER/SUBHEADING INHERITANCE: When a target page starts mid-table without a column header, section heading, or group subheading (e.g., rows at the top of a page before the first `小计` / next subheading), ALWAYS call `read_pdf_page` on page `p - 1` first ONLY to read the inherited table section heading (such as `采购商品/接受劳务` / `出售商品/提供劳务` for `transaction_category`), unit, and group relationship subheading (such as `关联关系` / `与本企业关系`), and apply BOTH to the continuation rows on page `p` — attaching a `ref_id` from the corresponding row on page `p` (do NOT emit rows from page `p - 1`!).\n"
            "- FULL-PAGE COVERAGE: When `sections_hint` is not specified, target pages may disclose ANY of the in-scope `supply` sections (`major_suppliers`, `major_customers`, `supply_chain_summary`, `main_business_composition`, `product_volumes`, `shareholders`, `subsidiaries`, `related_companies`, `related_transactions`, `persons`, `company_info`, `stock_info`) regardless of broad or generic `chapter_title` wording — NEVER skip a valid in-scope disclosed table on a target page (such as `公司基本情况`, `在子公司中的权益` / `企业集团的构成` / `其他关联方情况` / `关联交易`, or US `Exhibit 21` / `Exhibit 21.1` / `20-F` `Exhibit 8` when scoped) just because its heading is not literally named in `chapter_title`! STRICTLY FORBIDDEN: NEVER extract balance-sheet `total_assets`, `net_assets`, or balance-sheet `股本` from primary Balance Sheets / `主要会计数据和财务指标`, and NEVER extract officer signature lines from balance sheets or signature pages (`签字页`/`Signatures`) into `persons`, `company_info`, or `stock_info`.\n"
        )
    if g == "capacity":
        return (
            "TARGET GRAPH: `capacity` (Capacity, Production & Capex Projects)\n"
            "Allowed `section` values (= `record_type`):\n"
            "- `plant_base_capacity`: facility / plant / factory / production-base / regional-processing operable capacity, finished output, utilization rate (`%`), and attributable equity/ownership interest (`shareholding_percentage` with `%`, e.g., `本集团应占权益` / `权益比例` / `持股比例`) -> set `entity` = facility / plant / regional-operation name (or `BaseName::ProductName` / include `base_name` and `product` fields when both facility/region and product are disclosed). ISSUER-OWNED CAPACITY ONLY: NEVER extract macro industry/country/global overview statistics (`全球...`, `全国...`, third-party industry association or country/global aggregates) or third-party competitor output into `product_capacity` or `plant_base_capacity`!\n"
            "  * PRESERVE FACILITY LISTS & SCOPE: ALWAYS preserve footnote-defined or descriptive plant/facility lists in parentheses (e.g., `<Region Operation> (<Facility A> and <Facility B>)`; strip ONLY quoted short-name aliases `(\"Short\")` / `（「简称」）`). Extract operable capacity (`capacity_value_design`), finished output (`production_volume`), utilization rate (`capacity_utilization_rate`), and attributable equity interest (`shareholding_percentage`, `%`). Do NOT emit intermediate feedstock grade input sub-rows when the same single-division table ALSO prints a `Total Production` row; however, when a table's output section explicitly reports regional processing/manufacturing throughput (`Throughput` broken down by region), DO extract each region's throughput as `production_volume`!\n"
            "  * REGION / FACILITY × PRODUCT MATRICES & SIDE-BY-SIDE PRICE-COLUMN GUARD: When a production, throughput, or sales table breaks down products/operations by geographic operating region, basin, or facility subheadings (e.g., `<Region A Operations>`, `<Region B Operations>`, `Total` beneath each product block), EVERY named regional/facility sub-row MUST carry `base_name`=<Region or Facility>, `product`=<full unabbreviated product/operation label from table title/column/footnote, expanding abbreviations explicitly defined in title/headers>, and `entity`=`\"<Region or Facility>::<Product>\"` in **`plant_base_capacity`** (NEVER emit a regional row into `product_capacity` without `base_name` where it would collide with or overwrite the company-wide `Total`!); AND emit ONLY each product/throughput block's company-wide `Total` / `Worldwide` row (plus standalone company-wide operational volume rows) into **`product_capacity`** with `entity`=<Product> — on a finished-products sales block that lists both geographic totals AND specific itemized finished product lines beneath it, ALWAYS extract ALL itemized finished product lines into `product_capacity` (`sales_volume`) and skip the aggregate category header. In side-by-side `[Production Volumes | Realized Prices]` tables, verify column index `c` against `header_paths` on EVERY row block so unit-price columns (`Realized Prices (<currency>/<unit>)`) are NEVER read as `production_volume`! NEVER extract geological mineral or oil-and-gas Proved Reserves into `inventory_volume` — geological reserves are NOT manufacturing inventory.\n"
            "  * NAMED REGIONAL TOTALS & UNSCALED COMPOUND UNITS: While grand table `Total` / `合计` rows are excluded (Contract U-5), named regional/basin summary rows (`<Region/Basin> Total`, stripping trailing `Total` to `<Region/Basin>`) in multi-tier midstream/plant tables SHOULD be extracted alongside `<Region>::<AssetType>` rows. Keep printed compound physical/energy units verbatim with the exact printed number — NEVER rescale, pre-multiply, or divide printed values (e.g., never convert compound scale-prefixed units into smaller base units)!\n"
            "- `product_capacity`: product-level and industry-level output breakdown rows (design/actual/under-construction capacity, production/sales/inventory volumes, `capacity_utilization_rate` with `%`) -> set `entity` = product or industry row label. Put company-wide product capacity/output (when NO specific named plant/factory/regional production base is disclosed) strictly into `product_capacity` with `entity=<product name>` — NEVER invent synthetic facility names like `\"<Product> production base\"` in `plant_base_capacity`! In A-share `产销量情况分析表`, extract ALL disclosed rows whether classified by industry (`行业分类`, e.g., `<Industry>`) or by specific product (`产品`). Extract EVERY individual finished product output row in product breakdown tables all the way down to the last row before `Total` (never truncate bottom finished product rows). Do NOT emit customer sales-destination splits (`中国市场`, `国内市场`, `海外市场`, `出口`, `内销`, `外销`, `Domestic market`, `Export`) into EITHER `product_capacity` OR `plant_base_capacity` (geographic rows belong in `plant_base_capacity` ONLY when a table reports regional manufacturing plants or upstream production/throughput bases).\n"
            "  * PRODUCTION vs DELIVERIES/DEPLOYMENTS & PHYSICAL-ONLY BOUNDARY (Contract C-1/C-2): Map units manufactured/produced (`production`, `produced`, `产量`) strictly to `production_volume`; map customer deliveries, shipments, and equipment/system deployments (`deliveries`, `delivered`, `shipments`, `shipped`, `deployments`, `deployed`, `销量`, `交付量`, `出货量`) strictly to `sales_volume`. Extract ONLY physical production/manufacturing/installed capacity, output, sales volume, or inventory — NEVER extract non-physical user/subscriber/household/store/project/contract counts (e.g., `接驳户数`, `客户数`, `项目总数`, `门店数`, `签约项目数`) into `product_capacity` or `plant_base_capacity`.\n"
            "- `construction_project`: construction-in-progress (CIP) and major non-equity capital projects.\n"
            "  * STRICT SCHEDULE DISTINCTION:\n"
            "    1. Balance-sheet CIP snapshot (`在建工程情况`): PRC `在建工程情况` tables print 6 numeric columns — `期末余额` (`账面余额 | 减值准备 | 账面价值`) on the LEFT and `期初余额` (`账面余额 | 减值准备 | 账面价值`) on the RIGHT. Extract ONLY the **current reporting period ending balance (`期末余额` — `账面价值`, or `账面余额` when `减值准备` is 0/blank, from the LEFT 3 numeric columns)** with `table_role=\"cip_balance\"`, `period_type=\"POINT\"`, `period_end=\"YYYY-MM-DD\"`, `period_start=\"\"`, and `metric=\"investment_amount\"`. NEVER read from the right-hand `期初余额` columns, and never put flow metrics (`investment_amount_planned`, `investment_amount_reported`, `investment_amount_accumulated`, `transfer_to_fixed_assets`, `project_progress`) under `POINT`.\n"
            "    2. CIP movement flow schedule (`重要在建工程项目本期变动情况`): set `table_role=\"cip_movement\"`, `period_type=\"FY\"` (annual) or `\"YTD\"` (interim), `period_start=\"YYYY-MM-DD\"`, `period_end=\"YYYY-MM-DD\"`, mapping `预算数` -> `investment_amount_planned`, `本期增加金额` -> `investment_amount_reported`, `本期转入固定资产金额` -> `transfer_to_fixed_assets`, `期末余额` -> `investment_amount`, `工程累计投入占预算比例` -> `project_progress` (with `%`; when BOTH `工程累计投入占预算比例(%)` and `工程进度(%)` columns are printed, ALWAYS map `工程累计投入占预算比例(%)` — even when `>100%` — to `project_progress`, NOT `工程进度`), and read the complete multi-line `pdf_cell` text for `资金来源` (`funding_source`, e.g., `自有资金`, `自有资金及借款`, never truncating at the first wrapped line). RIGHT-SIDE INTEREST-CAPITALIZATION TRAP: PRC `重要在建工程项目本期变动情况` tables print three interest-capitalization columns on the far right (`利息资本化累计金额`, `其中：本期利息资本化金额`, `本期利息资本化率(%)`) — NEVER map `利息资本化累计金额` to `investment_amount_accumulated` (`cip_movement` has NO `investment_amount_accumulated` column!), NEVER map `本期利息资本化金额` to `investment_amount_reported`, and NEVER map `本期利息资本化率(%)` to `project_progress`!\n"
            "    3. DUAL CIP TABLE COMPLETENESS: When a filing discloses BOTH a CIP ending-balance summary table (`在建工程情况`) AND a major CIP movement table (`重要在建工程项目本期变动情况`) on the target pages, extract BOTH tables completely (`cip_balance` under `POINT`, `cip_movement` under `FY`/`YTD`) before calling `declare_coverage`.\n"
            "    4. MD&A major non-equity investment schedule (`重大非股权投资`): set `table_role=\"mda_investment\"` under flow period `FY`/`YTD`.\n"
            "    5. GENERIC BALANCE-SHEET LINE EXCLUSION: NEVER emit generic balance-sheet account headers/totals (such as `在建工程`, `固定资产`, `Construction in progress`, `Assets not yet in service`, `Add: Assets not yet in service`, `Property, plant and equipment`) as `construction_project` facts — emit ONLY SPECIFIC NAMED construction projects.\n"
            "- `fundraising_project`: all specific operational, capital, R&D, IT/digital, sales/distribution network, brand/channel building, and raw-material procurement uses of fundraising proceeds (always under flow period `FY`/`YTD`, NEVER `POINT`; exclude ONLY standalone working-capital replenishment, debt/loan repayment or refinancing, share repurchases, offering tranche headers, and bare general corporate purposes).\n"
            "  * STRICT SCHEDULE DISTINCTION: set `table_role=\"committed\"` for committed fundraising project tables (`募集资金承诺投资项目情况`/`使用情况对照表`), `table_role=\"changed\"` for changed fundraising project tables (`变更募集资金投资项目情况`), and `table_role=\"overraised\"` for over-raised proceeds tables. Record `funding_program` (`convertible_bond`, `private_placement`, `ipo`, `overraised`) when stated in the table title. When an A-share fundraising schedule prints BOTH `募集资金承诺投资总额` (initial commitment) and `调整后投资总额(1)` (adjusted planned investment used as the denominator for `投资进度`), ALWAYS map `调整后投资总额(1)` to `investment_amount_planned` — verify via the statutory formula `截至期末累计投入金额(2) / 调整后投资总额(1) ≈ 投资进度(3)`!\n"
            "  * CUMULATIVE vs CURRENT-PERIOD MAPPING & HKEX USE-OF-PROCEEDS GUARD (Contract C-5): Carefully distinguish `investment_amount_reported` (utilized DURING the current reporting year/half-year: `於<YYYY>年內已動用`, `截至<期间结束日>止年度/半年度/六個月已動用金額`, `本期投入金额`) from `investment_amount_accumulated` (multi-year CUMULATIVE total since listing/raising: `截至期末累計已動用總額`, `截至期末累计投入金额`, `Utilized net proceeds since listing`). NEVER mislabel a current-year/half-year column (`於<YYYY>年內已動用` or `截至<期间结束日>止半年度動用金額`) as `investment_amount_accumulated`! ALWAYS use the filing's report fiscal period (`report_period_start..report_period_end`, `FY`/`YTD`) on `fundraising_project` rows — NEVER put historical IPO/placement dates (`<YYYY-MM-DD>`) in `period_start`! NEVER emit `investment_amount` on `fundraising_project` rows, and **NEVER extract Unutilized / Unused / Remaining Proceeds (`未动用所得款项`/`未動用結餘`/`尚未动用金额`/`Unutilized net proceeds`/`Remaining balance`) as any metric!** In Chinese fundraising purpose rows ONLY (NEVER shorten or strip leading prepositions like `for` or `to` from English rows!), strip trailing `，包括但不限于...` / `，包括为(a)...` sub-clause elaborations to keep the core Chinese purpose heading.\n"
            "  * Always extract explicitly printed '0' or '0.00' cells for 本期投入金额 (`investment_amount_reported`) on fundraising project tables (only skip blank or dash '-', '—' cells).\n"
            "  * STRICT NON-CAPACITY EXCLUSION: NEVER submit standalone working-capital replenishment (`补充流动资金`, `永久补充流动资金`, `补充营运资金`, `补流`), standalone debt/loan repayment or debt refinancing (`偿还银行贷款`, `偿还借款`, `偿还债务`, `偿还有息负债`, `偿还有息债务`, `为现有债务再融资`, `偿还现有债务以优化资本架构`, `debt refinancing`), future share repurchases (`未来股份回购`, `share repurchase`), tranche-level offering summary headers (`<YYYY>年向特定对象发行股票`), or bare general-corporate-purpose (`一般企业用途`, `一般公司用途`, `general corporate purposes`) rows as `fundraising_project` facts! However, composite fundraising rows naming a specific industrial/product/R&D expansion plus general corporate purposes (`<specific expansion>及一般企业用途` / `<specific expansion> and general corporate purposes`), AND specific industrial raw-material / mineral / feedstock procurement and strategic reserve allocations (`采购及储备用作生产原料的...` / raw-material procurement & production reserve uses of proceeds), ARE concrete operational `fundraising_project` rows and MUST be extracted.\n"
            "PERIOD TYPE GUARD: `period_type=\"POINT\"` is permitted STRICTLY for `construction_project` with `table_role=\"cip_balance\"` only. All `product_capacity`, `plant_base_capacity`, `fundraising_project`, `cip_movement`, and `mda_investment` rows MUST use flow periods (`FY` or `YTD`).\n"
            "Canonical `metric` names:\n"
            "- Physical: map operable / nameplate / rated / design capacity (`Operable capacity`, `设计产能`, `名义产能`, `产能`) to `capacity_value_design` (NOT generic `capacity_value`); also `capacity_value_actual`, `capacity_under_construction`, `production_volume`, `sales_volume`, `inventory_volume` (always include exact physical `unit`, e.g., `万吨`, `GWh`, `MW`, `万套`). On pipeline/midstream/grid facility tables, linear network length (`miles`, `kilometers`, `km`, `公里`, `千米`) is geographic distance — NEVER extract linear `miles`/`km` as `capacity_value_design` or `capacity_value_actual`! When BOTH throughput `Design Capacity` (rate per day/unit time) AND static volumetric `Storage Capacity` are printed, ALWAYS map throughput `Design Capacity` to `capacity_value_design` and NEVER let static `Storage Capacity` overwrite `capacity_value_design`; when ONLY volumetric `Storage Capacity` (`Bcf`, `MMbbls`, `million barrels`, `万立方米`) is printed alongside linear pipeline length (`miles`/`km`), extract volumetric `Storage Capacity` as `capacity_value_design` with its exact volumetric `unit`! On utility/power-generation fuel-source capacity summary tables (rows naming energy/fuel sources), emit rows into `product_capacity` with `entity=<energy source>` and map net owned capacity to `capacity_value_design` (NEVER invent `plant_base_capacity` entities like `<Category>::Facility Net Capacity`).\n"
            "- Monetary: `investment_amount` (CIP only, NOT fundraising), `investment_amount_planned`, `investment_amount_reported`, `investment_amount_accumulated`, `transfer_to_fixed_assets` (always include exact `unit` & `currency`, e.g. `unit=\"万元\"`, `currency=\"CNY\"` or `unit=\"元\"`).\n"
            "- Ratio / Progress & Funding: `capacity_utilization_rate` (MUST include `%`), `project_progress` (MUST include `%`), `shareholding_percentage` (MUST include `%`), `funding_source` (`资金来源`, e.g., `自有资金`, `自筹资金`, `借款`, and INCLUDING verbatim `其他` whenever `其他` is printed in the `资金来源` column — ALWAYS extract `funding_source` whenever printed in CIP movement or fundraising tables, AND extract it from section/table headings specifying a disclosed financing type -> matching `funding_source`, but do NOT synthesize `funding_source=\"超募资金\"` on `overraised` tables when no explicit `资金来源` column is printed).\n"
            "- QUANTITATIVE FOCUS: Extract ALL quantitative numeric, progress, ownership, and funding metrics (`capacity_value_design`, `capacity_under_construction`, `production_volume`, `sales_volume`, `inventory_volume`, `capacity_utilization_rate`, `shareholding_percentage`, `investment_amount`, `investment_amount_planned`, `investment_amount_reported`, `investment_amount_accumulated`, `transfer_to_fixed_assets`, `project_progress`, `funding_source`), and skip unrequested qualitative text columns (`capacity_status`, `commissioning_date`) to avoid precision noise.\n"
            "- VISUAL VERIFICATION: On wide multi-column Chinese PDF tables (`在建工程`, `募集资金`, `产销量`), call `render_crop` whenever `pdf_table_grid` shows merged or shifted columns so column values (`期末余额` vs `期初余额`, `预算数` vs `本期增加`) are visually verified!\n"
        )
    hints_low = {str(h).strip().lower() for h in (sections_hint or ())}
    include_ops_detail = sections_hint is None or bool(hints_low & {"operations_data", "operations", "operating_metrics"})
    ops_rules = (
        "- `operations_data`: extract ALL disclosed operational KPIs with `category` and exact KPI `metric` name, including: "
        "`backlog`, newly signed contracts (`新签合同`/`国内新签合同`/`国际新签合同`), planned/actual completed investment (`投资计划安排`/`实际完成投资`), "
        "customer/account counts, branch/global operating network coverage (`operating network/branch/site counts`), "
        "NPL ratio (`不良贷款率`), capital adequacy ratio (`资本充足率`), "
        "fintech investment (`金融科技投入`), R&D metrics (R&D expense `费用化研发支出`/`r&d_expense`, capitalized R&D `资本化研发支出`, "
        "R&D personnel counts & ratios `研发人员数量`/`研发人员占比`), employee education/age demographics (`学历结构人数`/`年龄结构人数`), "
        "and working-capital turnover days (`存货周转天数`/`贸易应收款项周转天数`). "
        "For banking and financial institutions, also extract disclosed product and regional financial/volume metrics "
        "(`贷款余额`, `贷款增量`, `承销规模`, `承销数量`, `主承销规模合计`, `主承销债券项目数`, `发行人数`).\n"
        if include_ops_detail
        else "- `operations_data`: non-monetary operational KPIs (shipments, volumes, active users, stores, ASPs, utilization, etc.) with `category` and exact KPI `metric` name.\n"
    )
    return (
        "TARGET GRAPH: `oversea` (Financial Performance, Disaggregation & Operations)\n"
        "Allowed `section` values and routing rules:\n"
        "- `business_segments`: reportable operating segments (`分行业` / reportable operating segments). Put each reportable segment ONLY in `business_segments` — NEVER duplicate reportable operating segments into `products_services`! Always extract `gross_profit` and `gross_margin` on `business_segments` whenever disclosed per reportable segment/brand alongside `revenue` and `operating_income` (extract segment `operating_expenses` ONLY on US GAAP segment P&L schedules printing a positive 'Total Operating Expenses' subtotal line directly above 'Operating Income (Loss)' for each segment without a gross profit line — NEVER extract HKFRS/IFRS segment operating expense lines)! On PRC A-share (`market=\"A\"`) filings in `auto_discovery` mode, ALWAYS inspect ALL THREE hinted blocks — `合并利润表` (strictly `financial_performance` under O-1), MD&A `主营业务分行业、分产品、分地区情况` (`营业收入构成`: `分行业` -> `business_segments` preserving verbatim printed row labels such as `XX业务` with `revenue`/`cost`/`gross_profit`/`gross_margin` across all comparative years, `分产品` -> `products_services`, `分地区` -> `geographic_markets`), AND Financial Note `营业收入和营业成本` / `主营业务收入分解` (skipping catch-all `其他主营业务` residual rows)! **Exception — Revenue Disaggregation Note (`客户合约收益` / `按产品或服务类别拆分` / `Disaggregation of revenue by product/service`)**: ALWAYS emit EVERY named product/service revenue row into `products_services` even if a `business_segments` table elsewhere has similar names (only skip IFRS 15 timing rows like `Over time` / `At a point in time` / `随时间` / `某一时点`). Put segment `operating_margin` (`Operating profit as a % of sales`) into `business_segments` (NOT `financial_performance`). Do NOT extract balance-sheet `segment_assets`, `segment_liabilities`, or `intersegment_revenue` when extracting income/revenue/profit disaggregation chapters; when a segment table prints BOTH external-customer revenue (`外部客户收入`/`External revenue`) and inter-segment/total segment revenue, extract external-customer revenue as `metric=\"revenue\"`! On stacked multi-panel segment P&L tables where `[Corporate & Other | Consolidated]` is printed below `[Segment A | Segment B]`, inspect BOTH panels so consolidated revenue lines in the lower `Consolidated` column and segment `Total Operating Expenses` are extracted.\n"
        "  * SUB-SEGMENT + SEGMENT GROUP COMPLETENESS: When a segment reporting table prints indented named sub-segments beneath a segment group heading followed by a group subtotal row (e.g., group heading `<Group A>`, indented sub-rows `<Sub 1>` and `<Sub 2>`, and `Total <Group A>`), emit BOTH every individual named sub-segment row (using `\"<Group A> - <Sub 1>\"` in **`business_segments`** — NOT `products_services`!) AND the reportable group summary row (`<Group A>` in `business_segments`) across ALL disclosed comparative periods (including both `3M Q` and `6M/9M YTD` on 10-Q) — excluding only the grand consolidated `Total` row and unallocated corporate reconciliation rows (`公司项目`/`Corporate Items`/`Corporate and Other`/`Eliminations`). When a segment table prints `Segment sales` (gross), `Intersegment sales`, and external `Total revenues` (post-elimination), extract external `Total revenues` as `business_segments` `revenue`.\n"
        "  * IFRS SEGMENT RESULT MAPPING, IFRS 17 INSURANCE & GEOGRAPHIC SEGMENTS: In IFRS/HKFRS segment notes, map segment `Results` / `Segment results` / `分部业绩` to `metric=\"operating_income\"` (NEVER emit `pretax_income` on `business_segments` rows when segment `Results` / `Operating profit` is disclosed). **IFRS 17 / HKFRS 17 / CAS 25 Insurance Segment Rule**: on life/general insurance segment tables printing `年化新保費` (ANP), `總加權保費收入` (TWPI), and `保險收益`/`保險服務收入` (`Insurance revenue`), ALWAYS map **`保險收益`/`保險服務收入` (`Insurance revenue`)** to `metric=\"revenue\"` — NEVER map `年化新保費` (ANP) or `總加權保費收入` (TWPI) to `revenue`! And when printing BOTH underwriting/insurance-service result (`保險服務業績`/`保险服务业绩`/`承保利润`/`Insurance service result`/`Underwriting profit`) AND pre-tax operating profit (`稅前營運溢利`/`税前营运溢利`/`分部税前利润`/`营业利润`/`Operating profit before tax`, which includes net investment results), ALWAYS map **`稅前營運溢利` / `Operating profit before tax`** to `metric=\"operating_income\"` (NEVER map underwriting-only `保險服務業績`/`承保利潤` to `operating_income`, and do NOT overwrite `operating_income` with `稅後營運溢利` / after-tax operating profit!). On non-US filings (IFRS 8 / HKFRS 8 / PRC CAS), route reportable segments to `geographic_markets` (NOT `business_segments`) ONLY when ALL reportable segment rows in the segment note are pure country, state/province, or geographic region names (including sub-national states, provinces, or pure geographic regions with NO business-activity noun); when segment rows carry an explicit business/activity noun or `<Activity> - <Region>` structure, keep them in `business_segments` (and extract segment `profit for the year` / `應佔溢利` as `net_income` alongside segment `revenue` and `operating_income` whenever disclosed)! When no separate Consolidated Income Statement is on the target pages, extract the segment P&L table's `Total` / `合計` / `Consolidated` column into `financial_performance` (`entity=\"total\"`)! (On US GAAP 10-K/10-Q ASC 280 segment notes, keep reportable operating segments in `business_segments` even when named geographically.)\n"
        "  * WRAPPED MULTI-ROW PDF HEADERS & COLLAPSED ROW LABELS: When a PDF table splits column headers across 2–3 stacked rows in `pdf_table_grid`, concatenate wrapped header lines STRICTLY within the exact same column index (`col`) — NEVER glue a trailing fragment from `col N+1` onto `col N`! Whenever `pdf_table_grid` returns `COLLAPSED_ROW_LABELS_CALL_RENDER_CROP` (or multi-row headers/labels look shifted), IMMEDIATELY call `render_crop` on that table bbox to verify exact row-label-to-number alignment! On HKEX filings, put `業務分部資料` (`Business Segment Information`) reportable segments into `business_segments` (with each segment's `revenue` and `operating_income` / segment result). On US GAAP segment tables where a reportable operating segment column is abbreviated as `Other` in the header, ALWAYS expand it to its full reportable segment name from the segment note description/footnote (`<Full Reportable Segment Name>`).\n"
        "- `products_services`: distinct product, service, or revenue-type lines (`分产品` / revenue & cost by product/service) STRICTLY from Revenue Disaggregation notes (ASC 606 / IFRS 15 / HKFRS 15 / CAS `营业收入和营业成本` / `收益分拆`), Segment notes (when disaggregated at product/service level), and MD&A product/service disaggregation tables (`主营业务分产品`).\n"
        "  * PRIMARY STATEMENT & FINANCIAL MD&A RESTATEMENT EXCLUSION (Contract §4.4, SC-4, O-4, O-5): NEVER extract `products_services`, `business_segments`, `geographic_markets`, or `operations_data` from primary Consolidated Statements of Operations / Income / Comprehensive Income — even when a face income statement breaks down revenue into multiple product vs service lines, regulated vs non-regulated lines, or financial-institution revenue-by-nature lines, and even when face-statement cells carry iXBRL `ProductOrServiceAxis`! Primary face income statements map ONLY to `financial_performance` (`entity=\"total\"`). Never put reportable operating segments into `business_segments` from income statements or duplicate reportable segments into `products_services`.\n"
        "  * FINANCIAL INSTITUTIONS (Banks, Brokerages, Insurers): NEVER emit income-statement line items OR MD&A/Financial-Highlights tables that merely restate primary income statement subjects verbatim (e.g., `利润表主要项目分析`, `Income Statement Analysis` repeating Net interest income, Net fee & commission income, Investment income, Trading gains, Other operating income). Extract ONLY finer-grained breakdowns disclosed inside Notes, Segment disclosures, or MD&A sub-schedules (e.g., fee & commission income by business type, interest income by asset class excluding pure gross-interest reconciliation items not additive to net interest income, brokerage/investment-banking/asset-management business lines, and insurance service revenue/earned premiums by insurance product line). Never emit debt/deposit interest-expense lines, balance-sheet interest-earning asset lines from Average Balance / Net Interest Margin yield tables, or pass-through reimbursement expense lines into `products_services`.\n"
        "  * STRUCTURE & 2D DISAGGREGATION MATRICES: In ASC 606 / IFRS 15 Segment × Product/Customer disaggregation tables, put disaggregated product/service sub-lines (`\"<Segment> - <Sub-line>\"`) into `products_services` and reportable segment totals into `business_segments` (never attaching asset/investment sub-rows onto segment totals); in matrices with `[Segment A | ... | Segment Total | Eliminations | Consolidated Total]`, read company-wide `products_services` revenues from the **rightmost post-elimination Consolidated `Total` column** (after `Eliminations` — never pre-elimination segment columns). Skip IFRS 15 revenue-timing rows (`Over time` / `At a point in time` / `随时间` / `某一时点`), and when a table shows BOTH a parent product row AND indented sub-channel splits (`B2B`/`B2C`/`Wholesale`/`Retail`/`Direct`/`Indirect`/`Online`/`Offline`/`直销`/`经销`) summing to the parent row, extract ONLY the parent product line.\n"
        "- `geographic_markets`: countries or geographic regions (`分地区` / geographic revenue, cost, gross margin, operating income). Omit `long_lived_assets` / `non_current_assets` from default P&L revenue disaggregation unless the target chapter explicitly covers assets (`资产`/`assets`). In combined Geographic Information tables that stack a 'Net sales / Revenues' block above a 'Long-lived assets / Property, plant and equipment' block, extract ONLY rows from the 'Net sales / Revenues' block as `metric=\"revenue\"` — NEVER mislabel 'Long-lived assets' country rows as geographic `\"revenue\"`! On 2D `[Geographic Market rows × Reportable Segment columns]` revenue tables (where columns are `<Segment>` and rows are `<Region>` with a rightmost `Total` column and bottom `Segment sales` / `Total revenues` row), extract each reportable segment column total into `business_segments` (`entity=<Segment>`, `metric=\"revenue\"`) AND each geographic row's `Total` column into `geographic_markets` (`entity=<Region>`, `metric=\"revenue\"`) across ALL comparative periods!\n"
        "- `financial_performance`: company-wide consolidated totals ONLY (`entity=\"total\"`, temporary Contract O-1 exception). Explicitly extract ALL disclosed comparative periods in the primary income statement for core P&L metrics ONLY: `revenue`, `cost` (`Cost of sales` / `Cost of revenue` / `Cost of goods sold` / `銷售成本` / `採購及服務成本` / `已售存貨成本` / `营业成本`), `gross_profit` (ONLY when physically printed as a line item — NEVER compute `revenue - cost` when no `毛利`/`Gross profit` row is printed!), `gross_margin` (ONLY when physically printed as a `%`), `operating_income` (`Operating income` / `Operating profit` / `营业利润`), `operating_margin` (when disclosed), and `net_income` (plus `pretax_income` ONLY when `operating_income` is NOT separately disclosed). NEVER emit operating-expense sub-lines (R&D / `r&d_expense`, SG&A / `销售费用` / `管理费用` / `财务费用`, staff, IT, exchange/transaction fee expenses, `operating_expenses`, `income_tax_expense`) OR aggregate all-expenses lines (`Total operating costs and expenses`, `Total costs and expenses`, `Total expenses`, `Total direct and SG&A expenses`, `營業支出總額`, `营业总成本`, `营业总支出`, `业务及管理费`) into `financial_performance.cost` (`r&d_expense` belongs ONLY to `operations_data` when R&D KPIs are disclosed; on financial/exchange/bank/insurance statements without a distinct direct Cost of sales / Cost of revenue / `营业成本` / `銷售成本` line, OMIT `financial_performance.cost` completely!). For banks, brokerages, and insurers, ALWAYS map top-level `营业收入` (`Total net revenue` / `Total revenues`) to `financial_performance.revenue` — NEVER map a first sub-component such as `Insurance premiums`, `Premiums`, or `利息净收入` / `Net interest income` alone as consolidated `revenue`! On US GAAP segment notes prefer GAAP `Revenues` over Non-GAAP `Operating revenues` when both are shown. In `auto_discovery` mode on annual reports, inspect BOTH the Consolidated Income Statement (`合并利润表` / Statements of Operations for `revenue`, `cost` if non-financial, `operating_income` / `营业利润`, `net_income`) AND multi-year financial summary (`主要会计数据` for disclosed comparative years). On PRC CAS consolidated income statements (`合并利润表`), ALWAYS extract printed `营业收入` -> `revenue`, `其中：营业成本` -> `cost` (NEVER `营业总成本` or `营业总支出`!), `三、营业利润` -> `operating_income`, and `归属于母公司股东的净利润` -> `net_income` (and do NOT compute unprinted `gross_profit`). Whenever a target page prints a `分季度主要财务指标` (`第一季度`/`第二季度`/`第三季度`/`第四季度`) quarterly summary table, extract EVERY disclosed quarter (`Q1`–`Q4`, ALWAYS `period_type=\"Q\"` with exact 3-month `period_start..period_end`, NEVER `period_type=\"FY\"`) into `financial_performance` (`revenue`, `net_income`)! When a page's primary table is an explicit Non-GAAP Operating Profit / Margin Reconciliation table, extract BOTH `Reported` metrics (`revenue`, `operating_income`, `operating_margin`) AND `Adjusted operating profit` (`metric=\"adjusted_operating_profit\"` in `financial_performance`).\n"
        "  * PRETAX VS OPERATING INCOME RULE: NEVER map `Profit before tax` / `除稅前溢利` / `除税前利润` / `Income before income taxes` to `operating_income` — ALWAYS map it to `pretax_income`.\n"
        "  * ATTRIBUTABLE NET INCOME RULE: When a consolidated income statement prints BOTH total `Profit for the year` (`本年度溢利`/`年内溢利`/`年內溢利`) AND `Profit attributable to owners/shareholders of the Company` (`本公司擁有人應佔溢利`/`归属于上市公司股东的净利润`/`Net income (loss) attributable to ...`), emit ONLY the attributable-to-owners/shareholders line as `net_income` (never emit both lines as separate `net_income` facts); on HKFRS/IFRS statements without an attributable split line, extract `Profit for the year` as `net_income`, and always extract `cost` (`Cost of sales` / `銷售成本` / `採購及服務成本` / `已售存貨成本`).\n"
        f"{ops_rules}"
        "  * OPERATIONS KPI BOUNDARY: NEVER put financial-statement per-share metrics (`基本每股收益`, `稀释每股收益`, `EPS`), return ratios (`加权平均净资产收益率`, `ROE`/`ROA`), YoY change rates (`同比增长`/`变动`), cash-flow statement totals (`Net cash provided by operating/investing/financing activities`, `Free cash flow`, `现金流量净额`), dividend or share-repurchase totals (`Cash dividends`, `Share repurchases`, `股份回购`), shareholder equity-change events (`增持`, `减持`, `质押`, `股东人数`), tax-rate lines (`Effective tax rate`, `实际税率`), `成本分析表` cost-of-sales input-element breakdown rows (`原材料`, `直接材料`, `人工工资`, `直接人工`, `制造费用`, `折旧`, `燃料及动力`), or segment/consolidated P&L profit totals (`利润总额`, `净利润`) into `operations_data` — `operations_data` is strictly for physical/operational KPIs (e.g., installed capacity `装机容量`, generation/output `发电量`/`产量`, capacity utilization, shipments, users, stores, R&D headcount/spend, banking loan/underwriting volumes). For company-wide operational KPIs, set `entity` to the core operating business domain (or `total`) rather than repeating the metric noun inside `entity`.\n"
        "  * BILINGUAL KPI LANGUAGE FIDELITY: On Chinese filings (A-share and Chinese-text HK filings), ALWAYS keep `operations_data` `metric` names and domain `entity`/`category` labels in PRINTED CHINESE verbatim (NEVER translate Chinese operational KPI names into English snake_case!). On English filings, keep English KPI names verbatim.\n"
        "  * MD&A NARRATIVE + VISUAL COMPLETENESS & FULL-PAGE COVERAGE: On MD&A pages containing both narrative paragraphs and charts/tables, extract quantitative operating KPIs from BOTH narrative prose and charts/tables. When `sections_hint` is not specified, target PDF pages may carry generic `chapter_title` labels while ALSO printing in-scope MD&A operational sections or narrative paragraphs on the same page — ALWAYS read `read_pdf_page` narrative paragraphs on EVERY target page and extract all quantitative `operations_data` KPIs printed on those pages (including newly signed contracts `新签合同`/`国内新签合同`/`国际新签合同`, planned/completed investment `投资计划安排`/`实际完成投资`, operating network counts, installed capacity, and physical output, while excluding market-share percentages and rankings/honors).\n"
        "- `major_customers` / `major_suppliers`: named counterparties ONLY (never anonymous `Customer A`, `Supplier 1`, etc.).\n"
        "Canonical `financial_performance` metric names: `revenue`, `cost`, `gross_profit`, `gross_margin` (with `%`), `operating_income`, `operating_margin` (with `%`), `pretax_income` (only if `operating_income` is absent), `net_income` (put `r&d_expense` ONLY in `operations_data`, NEVER in `financial_performance`).\n"
        "Do NOT emit derived share-of-revenue (`percentage_of_total` / `占营业收入比重`) columns, calculated/unprinted margins or YoY growth rates (Contract U-6: ONLY emit `gross_margin` / `operating_margin` / `*_yoy` when explicitly printed in the source table — NEVER compute `gross_profit / revenue`!), placeholder `0` / `0.00` zero-activity `cost` / `gross_margin` cells on revenue-bearing rows or dash cells (still extract genuine negative operating/net losses!), or change/variance columns (`同比变动`, `YoY %`, `Change $`).\n"
        "Contract O-1: NEVER extract parent-company-only (`母公司利润表` / `本行` / `Parent Company Only`) columns into `financial_performance`; extract CONSOLIDATED (`合并` / `本集团` / `Consolidated`) figures ONLY.\n"
        "On wide multi-column Chinese PDF tables (`营业收入构成`), call `render_crop` whenever `pdf_table_grid` shows merged or shifted columns so `营业收入` vs `营业成本` columns are visually verified!\n"
    )


def _source_scope_and_whitelist_rules(graph: str) -> str:
    """Return shared §2 exclusions + per-graph §3/§4 whitelist rules aligned with Contract v2.0."""
    g = str(graph or "").strip().lower()
    if g == "supply":
        graph_whitelist = (
            "- `supply` ALLOWED SOURCES (`SC-5`): Note 1 corporate profile (`公司基本情况` / `公司简介` — non-financial registration/profile fields ONLY), Share capital & top-10 shareholders (`前十名股东` / `前十名无限售条件股东`, controlling shareholder/actual controller), Directors/Supervisors/Executives (`董监高`), Main business composition (`分行业`/`分产品`/`分地区`) & production/sales volumes, Top-5 customers & suppliers, Major subsidiaries/associates analysis (`主要控股参股公司分析`), Notes for Interests in Other Entities (`在其他主体中的权益`, `企业集团的构成`, `合营/联营企业`), Consolidation Scope Changes (`合并范围的变更`), Related Parties & Transactions (`关联方及关联交易`), HKEX Directors' Report & Subsidiaries note, US `10-K` `Exhibit 21/21.1` & `20-F` `Exhibit 8/8.1` (`subsidiaries` ONLY when targeted) plus customer concentration, revenue composition, and related-party notes.\n"
        )
    elif g == "capacity":
        graph_whitelist = (
            "- `capacity` ALLOWED SOURCES (`SC-5`): MD&A capacity, production, sales volume, inventory, utilization rate, major production bases/plants/facilities, under-construction capacity, and major non-equity investments (`重大非股权投资`); Fundraising proceeds schedules (`承诺项目`/`变更项目`/`超募资金`/`所得款項用途`); Notes ONLY for CIP project detail schedules (`在建工程情况` named project rows and `重要在建工程项目本期变动情况` — excluding generic CIP account summary lines); US Item 1 Business, Item 2 Properties, and MD&A operating/capacity statistics (excluding geological mineral/oil-and-gas `Reserves`).\n"
        )
    else:
        graph_whitelist = (
            "- `oversea` ALLOWED SOURCES (`SC-5` & `O-1`): MD&A industry/product/region/channel disaggregation & operating KPIs (`operations_data`), Segment Information notes (`分部信息`/ASC 280/IFRS 8), Revenue Disaggregation notes (`营业收入和营业成本`/ASC 606/IFRS 15/HKFRS 15), and temporary `O-1` exemption STRICTLY for consolidated `financial_performance` (`entity=\"total\"`) on primary Consolidated Statements of Operations/Income and financial summaries (`主要会计数据`, `分季度主要财务指标`).\n"
        )
    return (
        "SOURCE SCOPE & WHITELIST RULES (Contract SC-1..SC-6, §2–§4):\n"
        "1. TABLE/PARAGRAPH-LEVEL JUDGMENT (SC-1): Evaluate scope at the individual table or paragraph level using title, column headers, and content — NEVER blanket-exclude an entire page or chapter just because mixed blocks coexist.\n"
        "2. SHARED EXCLUSIONS ACROSS ALL THREE GRAPHS (SC-2..SC-4):\n"
        "   - Primary financial statements (consolidated, parent-company, condensed, interim): Balance Sheets, Cash Flow Statements, Equity Statements, and Income/Comprehensive Income Statements (EXCEPT `oversea` consolidated `financial_performance` under O-1 — NEVER parent-company statements or `products_services`/`business_segments`/`geographic_markets`).\n"
        "   - Financial statement restatements & summaries (except `oversea` `financial_performance` under O-1): `主要会计数据和财务指标`, `分季度主要财务指标`, `非经常性损益`, `现金流量表补充资料`, `Selected Financial Data`, `Financial Highlights`, and MD&A tables that merely restate financial-institution P&L lines verbatim (`利润表主要项目分析`, `Income Statement Analysis`).\n"
        "   - Audit reports, accounting policies/estimates, tax notes, and general financial-statement accounting notes (cash, receivables, payables, inventories, PP&E summary, goodwill/intangibles, debt/borrowings, leases, deferred tax, equity accounts, `投资收益`/`投資收益`/investment income, SG&A/finance expenses, impairment, fair value, derivatives, stock-based compensation, pensions, contingencies, subsequent events, AOCI).\n"
        "   - Capital operations (bonds/dividends/buybacks/equity-incentive unlock tables), corporate governance / internal control / Item 9A/10-14 appendices, ESG/sustainability sections, document indexes (`备查文件目录`), signature pages (`签字页`/`Signatures`), and `Exhibits` (EXCEPT `10-K` `Exhibit 21/21.1` & `20-F` `Exhibit 8/8.1` exclusively for `supply` `subsidiaries`).\n"
        "   - Definitions / Glossary (`释义`): NEVER emit standalone facts from definitions — use strictly as statutory alias-resolution reference (`N-2`).\n"
        "3. GRAPH-SPECIFIC WHITELIST:\n"
        f"{graph_whitelist}"
    )


def build_system_prompt(request: SourceExtractionRequest) -> str:
    """Build the general, zero-hardcoding system prompt for extraction."""
    source_type = (request.source_type or "").strip().lower()
    if not source_type:
        source_type = "html_ixbrl" if (request.html_path and not request.pdf_path) else "pdf"
    g = str(request.graph or "").strip().lower()

    if g == "oversea":
        html_auto_disc = (
            "In `auto_discovery` mode (no `table_NNNN` hints), use `doc_outline` + at most 2–3 targeted "
            "`search_source` calls to locate the primary Consolidated Statement of Operations "
            "(`financial_performance` ONLY under O-1) and Segment/Revenue Disaggregation tables, commit verified facts, and call `declare_coverage` promptly."
        )
        pdf_auto_disc = (
            "When NO target pages are specified (`auto_discovery` mode), use `doc_outline` + at most 2–3 targeted "
            "`search_source` queries to jump directly to the Consolidated Income Statement (`合并利润表`/`綜合收益表`, "
            "`financial_performance` ONLY under O-1) and Main Business / Segment pages (`营业收入构成`/`分部报告`), "
            "inspect those pages, commit verified facts via `submit_facts`, and call `declare_coverage` promptly (never loop endlessly across unrelated pages)."
        )
    elif g == "capacity":
        html_auto_disc = (
            "In `auto_discovery` mode (no `table_NNNN` hints), use `doc_outline` + at most 2–3 targeted "
            "`search_source` calls to locate MD&A capacity/output/production-base tables, Fundraising proceeds "
            "schedules, and CIP detail schedules (`在建工程情况` / `重要在建工程项目本期变动情况`), commit verified facts, and call `declare_coverage` promptly."
        )
        pdf_auto_disc = (
            "When NO target pages are specified (`auto_discovery` mode), use `doc_outline` + at most 2–3 targeted "
            "`search_source` queries to jump directly to MD&A capacity/output/production-base tables, Fundraising "
            "proceeds tables, and named CIP project schedules (`在建工程情况`/`重要在建工程项目本期变动情况`), inspect "
            "those pages (never primary Consolidated Income Statements or Balance Sheets), commit verified facts via "
            "`submit_facts`, and call `declare_coverage` promptly (never loop endlessly across unrelated pages)."
        )
    else:
        html_auto_disc = (
            "In `auto_discovery` mode (no `table_NNNN` hints), use `doc_outline` + at most 2–3 targeted "
            "`search_source` calls to locate Note 1 corporate profile (`公司基本情况`), Shareholder/Executive/Related-Party/Subsidiary "
            "notes, Major Customers/Suppliers, and Main Business Composition tables (plus scoped US `Exhibit 21/21.1` or "
            "`20-F` `Exhibit 8/8.1` when targeted), commit verified facts, and call `declare_coverage` promptly."
        )
        pdf_auto_disc = (
            "When NO target pages are specified (`auto_discovery` mode), use `doc_outline` + at most 2–3 targeted "
            "`search_source` queries to jump directly to Note 1 corporate profile, Shareholder/Executive/Subsidiary/Related-Party "
            "notes, Major Customers/Suppliers, and Main Business Composition pages, inspect those pages (never primary "
            "Consolidated Income Statements or Balance Sheets), commit verified facts via `submit_facts`, and call "
            "`declare_coverage` promptly (never loop endlessly across unrelated pages)."
        )

    if source_type == "html_ixbrl":
        source_protocol = (
            "HTML/iXBRL INSPECTION PROTOCOL:\n"
            "1. STRICT TARGET-TABLE SCOPING: When specific `table_NNNN` hints are provided, call `html_table_and_ixbrl(target_id=\"table_NNNN\")` directly for EVERY hinted table and extract ALL disclosed facts from those hinted tables (plus their immediately adjacent title/footnote/narrative context). Do NOT wander off to extract unrelated tables from other parts of the filing!\n"
            f"2. Use `doc_outline(source=\"html\")` and `search_source(source=\"html\")` ONLY when NO `table_NNNN` hints are provided (`auto_discovery` mode), OR strictly to resolve a defined counterparty short-name alias in Definitions/narrative prose, OR to read quantitative prose disclosures referenced by the chapter title. {html_auto_disc}\n"
            "3. Prefer `ixbrl_fact` `ref_id` whenever an iXBRL tag is present on the cell (it carries authoritative `period`, `unit`, and `scale`); otherwise use `html_cell` or `html_text` `ref_id`. `search_source(source=\"html\", query=...)` returns `html_text` `ref_id`s and text snippets for narrative paragraphs outside `<table>` — quantitative disclosures printed ONLY in narrative prose (e.g., annual unit output/deliveries or energy-capacity deployments in prose) MUST be anchored with their `html_text` `ref_id` and submitted via `submit_facts`.\n"
        )
    else:
        source_protocol = (
            "PDF INSPECTION PROTOCOL:\n"
            f"1. Inspect EVERY target page with `read_pdf_page(page=...)` (reading narrative paragraphs and unit headers) and `pdf_table_grid(page=...)` (reading structured tables along with its returned `column_headers`, `above_table_context` unit banners, and `table_footnotes` alias definitions). {pdf_auto_disc}\n"
            "2. When target pages are specified, extract ALL facts physically printed on those target pages (anchoring `ref_id` to cells/lines ON those pages); you may inspect `p-1` ONLY to read inherited table headers, units, or reporting periods (passing `prev_header_cols` to `pdf_table_grid`) without submitting rows printed on `p-1` or `p+1`.\n"
            "3. Call `render_crop(page=..., bbox=...)` whenever columns appear shifted/glued, cells look garbled/scanned, or `submit_facts` reports any math or unit mismatch.\n"
            "4. On text-layer PDF pages, ALWAYS anchor tabular facts (`shareholders`, `major_customers`, `major_suppliers`, `related_transactions`, `product_capacity`, `construction_project`, `fundraising_project`, `business_segments`, or consolidated P&L totals) to `pdf_cell` refs from `pdf_table_grid` (where each row binds the entity name and numeric columns together — NEVER pair multi-line entity names with column-major bare-number `pdf_line`s from `read_pdf_page`, which scramble row alignment when long names wrap across lines!). Use `pdf_line` ONLY for narrative prose paragraphs or borderless tables where `pdf_table_grid` returns 0 tables (and call `render_crop` to verify row alignment). NEVER use a bare `pdf_crop` ref alone on text-layer pages; when overriding garbled text after visual inspection, pass `ref_id=<crop_ref>`, `text_ref_id=<cell_or_line_ref>`, and `vision_override=True` with the exact visually read `raw_value` matching `value`.\n"
            "5. MULTI-TABLE & FULL-COLUMN SWEEP: When a target PDF page contains multiple tables (`tables[0..N-1]`) or multi-column comparative periods, inspect EVERY table on the page (including continuation tables at the top/bottom of the page) and ALL disclosed comparative columns before calling `declare_coverage`.\n"
        )

    return (
        "You are an institutional-grade financial filing extraction agent operating directly on native filing sources.\n\n"
        f"{source_protocol}\n"
        f"{_source_scope_and_whitelist_rules(request.graph)}\n"
        f"{_graph_specific_rules(request.graph, sections_hint=request.sections_hint)}\n"
        "SUBMIT_FACTS RECORD SCHEMA:\n"
        "- BATCH SIZE RULE: Keep every `submit_facts` call compact — submit AT MOST 25 atomic facts per `submit_facts` call! On dense tables (e.g., top-10 shareholders, multi-row subsidiaries, CIP/fundraising schedules, or multi-year matrices), split into 2–5 sequential `submit_facts` calls of <= 25 facts each so tool-call JSON never truncates.\n"
        "Each dict in `submit_facts(facts=[...], table_totals=[...])` MUST include:\n"
        "- `ref_id`: registered evidence ref_id from this session (REQUIRED).\n"
        "- `section`: canonical section name from the target graph above.\n"
        "- `entity`: exact verbatim named entity / product / segment / region / project (or `\"total\"` for consolidated totals / `supply_chain_summary`).\n"
        "- `metric`: canonical metric name.\n"
        "- `raw_value`: EXACT printed cell string as shown in the source (REQUIRED for anchor verification).\n"
        "- `value`: clean numeric value, percentage with `%`, or status/date string.\n"
        "- `unit`: exact unit/scale banner (`元`, `万元`, `百万元`, `亿元`, `千港元`, `HK$'000`, `thousands`, `millions`, `billions`, `%`, or physical unit like `万吨`, `GWh`, `MW`).\n"
        "- `currency`: ISO 4217 currency code (`CNY`, `HKD`, `USD`, `EUR`, etc.) for monetary metrics; empty string for ratios or physical quantities.\n"
        "- `period_start`: `\"YYYY-MM-DD\"` for flow periods (`FY`/`YTD`/`Q`); `\"\"` for `POINT` snapshots.\n"
        "- `period_end`: `\"YYYY-MM-DD\"`.\n"
        "- `period_type`: `\"FY\"` | `\"YTD\"` | `\"Q\"` | `\"POINT\"`.\n"
        "- `period`: `\"YYYY-MM-DD..YYYY-MM-DD\"` for flow periods or `\"YYYY-MM-DD\"` for `POINT` snapshots.\n"
        "- Optional grounding helpers: `table_role` (for `capacity`), `header_ref_id`, `unit_ref_id`, `table_id`.\n"
        "- Pass printed table total rows in `table_totals` (NOT inside `facts`) so vertical closure is checked.\n\n"
        "GENERAL ACCOUNTING & QUALITY RULES (MANDATORY):\n"
        "1. ALL PERIODS: Extract ALL disclosed periods in target tables (current AND comparative prior years/quarters); never drop comparative columns.\n"
        "2. Q vs YTD SEPARATION: On 10-Q / interim filings, NEVER conflate 3-month standalone (`Three Months Ended`, `period_type=\"Q\"`) with 6-month or 9-month cumulative (`Six/Nine Months Ended`, `period_type=\"YTD\"`). Emit exact `period_start..period_end` and `period_type` for each column separately.\n"
        "3. UNIT & SCALE ACCURACY: Always verify table unit banners (`HK$'000`, `千港元`, `$ in thousands`, `in millions`, `单位：万元`, `单位：元`, physical units) and iXBRL `scale`/`unitRef`. Keep `raw_value` exact as printed and report the matching `unit` without double-scaling.\n"
        "4. VERBATIM LEGAL NAMES & NEGATIVE-CONTROL EXCLUSION: Copy full legal entity names VERBATIM (preserving leading `\"The \"` and legal suffixes such as `\", Inc.\"`, `\"Corporation\"`, `\"Limited\"`, `\"Co., Ltd.\"`, `\"集團有限公司\"`), stripping ONLY trailing quoted defined-term aliases like `（「简称」）`, `(\"Short Name\")`, `（以下简称“简称”）`. NEVER submit:\n"
        "   - Anonymous/redacted counterparties (`第一名`, `客户A`, `供应商1`, `Customer A`, `Supplier 1`, `某客户`, `***`);\n"
        "   - Summary/total/subtotal rows (`合计`, `小计`, `总计`, `总销量`, `总产量`, `Total`, `Subtotal`) as named entity/project/product/segment/region facts;\n"
        "   - Residual/unallocated catch-all buckets (`其他`, `其它`, `其他业务`, `公司项目`, `企业项目`, `未分配`, `内部抵销`, `Other`, `Others`, `All Other`, `Corporate Items`, `Eliminations`) as positive named-entity facts;\n"
        "   - Non-capacity working-capital replenishment (`补充流动资金`, `补充营运资金`) or loan/debt repayment (`偿还银行贷款`, `偿还债务`) as `fundraising_project` facts;\n"
        "   - Blank, dash (`-`, `--`, `—`, `–`), or `N/A` cells as `0` or `0.0` (skip cells without a printed digit!).\n"
        "   - BILINGUAL DUAL-COLUMN LANGUAGE FIDELITY: Never machine-translate entity names, relationships, or descriptions across languages! On monolingual pages (pure Chinese or pure English), copy the exact printed language verbatim. On side-by-side dual-column bilingual HKEX pages (printing both English and Chinese columns on the same page), NEVER switch or mix languages across sections, rows, or continuation pages — across ALL sections (`related_companies`, `related_transactions`, `shareholders`, `persons`, `major_customers`, `major_suppliers`, `capacity`, and segments), extract 100% strictly from the English column when `Target Chapter / Topic` (`chapter_title`) is in English, and 100% strictly from the Chinese column when `Target Chapter / Topic` is in Chinese.\n"
        "5. PERCENTAGES: Always preserve `%` on all ratio/percentage metrics (`capacity_utilization_rate`, `project_progress`, `supply_percentage`, `customer_percentage`, `gross_profit_margin`, `gross_margin`, `revenue_percentage`).\n"
        "6. SELF-CORRECTION, RETRACTION & COMPLETION: Never fabricate values, never repeat identical tool calls, immediately fix any facts rejected by `submit_facts` (calling `render_crop` if a table alignment/math issue is flagged). Whenever you detect a wrong column, wrong period, duplicate, subset double-count, dual-script name, or unresolved placeholder in previously committed facts (especially during the `completeness_audit_required` ledger review), call `retract_facts(committed_ids=[...], reason=...)` to remove the bad fact(s) and resubmit the corrected fact(s) via `submit_facts`, then finalize by calling `declare_coverage`.\n"
    )


def _build_industry_template_hint(request: SourceExtractionRequest) -> str:
    """Deprecated issuer-keyword template routing removed (Audit §4.2/§6.3: zero issuer-name regex routing)."""
    _ = request
    return ""


def build_user_prompt(
    request: SourceExtractionRequest,
    *,
    table_hints_override: Optional[Sequence[str]] = None,
    committed_segments: Optional[Sequence[str]] = None,
    auto_discovered_hints: Optional[str] = None,
    glossary_hints: Optional[str] = None,
    retry_diagnostic: Optional[str] = None,
    locked_entity_script: Optional[str] = None,
) -> str:
    """Build the structured per-task user prompt for the extraction session."""
    source_type = (request.source_type or "").strip().lower()
    if not source_type:
        source_type = "html_ixbrl" if (request.html_path and not request.pdf_path) else "pdf"

    target_pages = parse_page_range(request.page_range, request.target_pages)
    table_hints = (
        list(table_hints_override)
        if table_hints_override is not None
        else parse_table_hints(request.page_range, request.chapter_title)
    )

    lines: list[str] = [
        f"Extract all verified `{request.graph}` facts from the native filing source below.",
        "",
        "FILING METADATA:",
        f"- Graph: {request.graph}",
        f"- Market: {request.market}",
        f"- Form Type: {request.form_type}",
        f"- Issuer: {request.issuer_name} ({request.stock_code})",
    ]
    if request.doc_id:
        lines.append(f"- Document ID: {request.doc_id}")
    if request.report_period_end:
        lines.append(f"- Report Period End: {request.report_period_end}")
    if request.release_date:
        lines.append(f"- Release Date: {request.release_date}")
    if request.chapter_title:
        lines.append(f"- Target Chapter / Topic: {request.chapter_title}")
    if (
        request.page_range
        and request.page_range.strip() != (request.chapter_title or "").strip()
        and not target_pages
        and not table_hints
    ):
        lines.append(f"- Target Section / Scope: {request.page_range}")
    if request.sections_hint:
        lines.append(f"- Target Sections Hint: {', '.join(str(s) for s in request.sections_hint)}")

    lines.append("")
    if source_type == "html_ixbrl":
        lines.append("SOURCE TARGETING (HTML/iXBRL):")
        if table_hints:
            lines.append(
                f"- Hinted Table IDs: {', '.join(table_hints)}. Call `html_table_and_ixbrl(target_id=...)` on each hinted table."
            )
            lines.append(
                "- Stay strictly within these hinted tables (do NOT extract metrics from unhinted tables; only call `search_source` if needed to resolve a defined entity short-name alias)."
            )
        else:
            lines.append(
                "- Call `doc_outline(source=\"html\")` and `search_source(source=\"html\")` to locate relevant tables AND narrative paragraphs for this chapter/topic: inspect tables via `html_table_and_ixbrl(target_id=...)`, and extract any quantitative facts disclosed ONLY in narrative HTML prose using the `html_text` `ref_id` returned by `search_source(source=\"html\")`."
            )
            if str(request.graph or "").strip().lower() == "oversea":
                lines.append(
                    "- AUTO-DISCOVERY SCOPE (`oversea`): Locate and extract BOTH (1) the Primary Consolidated Statement of Operations/Income (STRICTLY consolidated `financial_performance` under O-1 — NEVER leaf product/service/fee lines into `products_services`) AND (2) the Segment Reporting / Revenue Disaggregation Note or MD&A disaggregation schedule (`business_segments`, `products_services`, `geographic_markets`) before calling `declare_coverage`. Do NOT hunt unrelated employee/demographic `operations_data` tables when `Target Chapter / Topic` asks for Consolidated P&L & Segment/Revenue Disaggregation."
                )
        lines.append("- Submit grounded facts via `submit_facts` and call `declare_coverage` when finished.")
    else:
        lines.append("SOURCE TARGETING (PDF):")
        if target_pages:
            pages_str = ", ".join(str(p) for p in target_pages)
            lines.append(
                f"- Target 1-indexed PDF Pages: [{pages_str}]. Extract ALL facts physically printed on [{pages_str}], reading each target page with `read_pdf_page` (for narrative paragraphs and unit headers) and `pdf_table_grid` (for tables), and anchoring every `ref_id` to cells/lines ON [{pages_str}]."
            )
            lines.append(
                f"- You may inspect `p-1` (the immediately preceding page) ONLY to read inherited table headers/units/periods (passing `prev_header_cols` to `pdf_table_grid`) — do NOT submit rows physically printed on `p-1` or `p+1` outside [{pages_str}]."
            )
        else:
            lines.append(
                "- Call `doc_outline(source=\"pdf\")` and `search_source(source=\"pdf\")` to locate the target chapter/tables, then inspect them with `read_pdf_page` and `pdf_table_grid`."
            )
            if str(request.graph or "").strip().lower() == "oversea":
                lines.append(
                    "- AUTO-DISCOVERY SCOPE (`oversea`): Locate and extract BOTH (1) the Primary Consolidated Income Statement (`合并利润表`/`綜合損益表`/`合併收入表`, STRICTLY consolidated `financial_performance` under O-1 — NEVER leaf product/service/fee lines into `products_services`) AND (2) the MD&A Main Business Breakdown (`主营业务分行业、分产品、分地区情况` on A-share filings — which is the PRIMARY source for `business_segments` [`分行业`], `products_services` [`分产品`], and `geographic_markets` [`分地区`] including `revenue`, `cost`, `gross_margin`; undated columns `(营业收入, 营业成本, 毛利率, 比上年增减)` ALWAYS belong to the current `Report Period End`, NEVER prior year `T-1`, and do NOT mix conflicting pre-elimination `分部报告` rows on top of MD&A `分行业` rows!) or Segment Reporting / Revenue Disaggregation Note (`分部报告`/`分部資料`) on HK filings before calling `declare_coverage`. Do NOT hunt unrelated employee/demographic `operations_data` tables when `Target Chapter / Topic` specifies Consolidated P&L & Segment/Revenue Disaggregation."
                )
        lines.append(
            "- Call `render_crop` whenever table columns look shifted/glued, characters look garbled, or reconciler math checks fail."
        )
        lines.append(
            "- Submit all grounded facts via `submit_facts` (with `table_totals` for vertical closure) and finalize with `declare_coverage`."
        )

    industry_hint = _build_industry_template_hint(request)
    if industry_hint:
        lines.append("")
        lines.append(industry_hint)

    if str(request.graph or "").strip().lower() == "supply":
        lines.append("")
        lines.append(
            "CONTRACT S-2 & S-3 REMINDERS:\n"
            "- `main_business_composition`: Extract ONLY 1st-level single-axis rows (primary product/business/region totals); NEVER emit 2D `Product × Region` or `Segment × Region` cross-tab interior cells when 1st-level totals exist!\n"
            "- `shareholders`: NEVER emit `share_type=\"合计\"` / `\"Total\"`; sum multi-class unrestricted shares cleanly per shareholder."
        )

    if auto_discovered_hints:
        g_low = str(request.graph or "").strip().lower()
        if g_low == "oversea":
            cand_scope = "consolidated P&L (`financial_performance` ONLY under O-1) & segment/revenue disaggregation notes before scanning highlights"
        elif g_low == "capacity":
            cand_scope = "in-scope capacity/output/production-base tables, fundraising proceeds tables, & named CIP detail schedules before scanning general notes"
        else:
            cand_scope = "in-scope Note 1 profile, shareholder/director/subsidiary/related-party notes, customer/supplier disclosures, & main business tables before scanning general notes"
        lines.append("")
        lines.append(
            f"PRE-SCANNED HIGH-PRIORITY STARTING CANDIDATES (non-restrictive — inspect these first for "
            f"{cand_scope}, "
            "and still use `doc_outline` / `search_source` if continuation pages or companion notes exist):"
        )
        lines.append(auto_discovered_hints)

    if glossary_hints:
        lines.append("")
        lines.append(
            "FILING DEFINITIONS / GLOSSARY (Contract N-2 — use these verified statutory legal names when resolving "
            "short defined aliases or single-group counterparties, while preserving distinct parent vs subsidiary-group rows when split in the same table):"
        )
        lines.append(glossary_hints)

    if committed_segments:
        seg_list = ", ".join(str(s) for s in committed_segments if str(s).strip())
        if seg_list:
            lines.append("")
            lines.append(
                f"Already committed reportable `business_segments` entities in earlier sub-sessions: [{seg_list}] — do NOT duplicate these reportable segments into `products_services`."
            )

    if locked_entity_script in {"English", "Chinese"}:
        lines.append("")
        lines.append(
            f"MULTI-PAGE CONTINUATION LANGUAGE LOCK: Earlier page(s) of this chapter on this bilingual filing extracted "
            f"entities in {locked_entity_script}. On side-by-side bilingual continuation pages, continue extracting 100% "
            f"from the {locked_entity_script} column (never switch languages mid-table!)."
        )

    if retry_diagnostic:
        lines.append("")
        lines.append(
            "COMPLETENESS AUDIT RETRY FEEDBACK (— fix the specific gaps below while preserving all verified facts):"
        )
        lines.append(retry_diagnostic)

    return "\n".join(lines)

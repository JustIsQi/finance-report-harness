"""Conservative placeholder filtering for named entities."""
from __future__ import annotations

import re
import unicodedata
from typing import Any

_CHINESE_NUMBER = r"[一二三四五六七八九十百零〇两\d]+"
_PLACEHOLDER_CODE = r"(?:[A-Za-z甲乙丙丁戊己庚辛壬癸]|\d+|[一二三四五六七八九十]+)"
_CHINESE_PLACEHOLDER = re.compile(
    rf"^(?:第{_CHINESE_NUMBER}(?:名|大)?(?:客户|供应商)?|"
    rf"(?:前{_CHINESE_NUMBER}名)?(?:客户|供应商|单位|公司|企业|关联方|自然人|法人)\s*{_PLACEHOLDER_CODE}?|"
    rf"(?:客户|供应商)第{_CHINESE_NUMBER}(?:名|大)?|"
    rf"[一-鿿]{{1,12}}(?:客户|供应商){_PLACEHOLDER_CODE}|"
    rf"{_PLACEHOLDER_CODE}\s*(?:公司|客户|供应商|集团|企业|单位)|"
    r"(?:股份)?有限(?:责任)?公司|"
    rf"前{_CHINESE_NUMBER}(?:名|大)?(?:客户|供应商)?(?:合计|小计)?|"
    r".*(?:合计|小计|总计)|其他(?:客户|供应商|关联方|关联人)?|无|不适用|未(?:披露|明确|列明|提供|公开).*|保密|匿名)$",
    re.IGNORECASE,
)
# Source filings redact names with these marks, so what remains is not an identity.
_MASKED_NAME = re.compile(r"\*{2,}|[一-鿿]\*[一-鿿]|某|(?:^|[一-鿿])[xX×]{2,}(?:$|[一-鿿])|[○●□■]{2,}")
_MARKDOWN_BOLD = re.compile(r"^\*\*(.+)\*\*$")
# A masked ID number in parentheses follows a real person's name: 黄浩(4203****3419).
_MASKED_ID_SUFFIX = re.compile(r"\s*[(（][\dA-Za-z*]+[)）]$")
# Stars after a complete legal name are footnote marks, not redaction.
_FOOTNOTE_MARK = re.compile(r"(?<=公司)\*+$|(?<=合伙\))\*+$")
_ENGLISH_PLACEHOLDER = re.compile(
    r"^(?:(?:customer|client|supplier|vendor|company|entity|partner)\s*[-:#№]?\s*(?:[a-z]|\d+|[ivx]{1,5})|"
    r"(?:[a-z]|\d+)\s+(?:company|customer|supplier|vendor)|"
    r"(?:significant|major|unnamed|certain|various|multiple|other|top\s*\d*|primary|key|single|sole|"
    r"sole[\s-]*source|single[\s-]*source|individual|third[\s-]*party|contract|raw material|"
    r"commercial|government|direct|indirect|oem|odm|global|domestic|foreign|international)\s+"
    r"(?:customers?|suppliers?|vendors?|clients?|partners?|providers?|manufacturers?|distributors?|resellers?)|"
    r"customers?|suppliers?|vendors?|clients?|distributors?|resellers?|contract manufacturers?|"
    r"supply chain|total|subtotal|others?|none|null|n/?a|not (?:disclosed|applicable)|undisclosed|anonymous)$",
    re.IGNORECASE,
)
_DECORATION = re.compile(r"[\s*#()（）【】\[\]\"'“”‘’]+")
_TRADITIONAL_PLACEHOLDER = str.maketrans({
    '戶': '户', '應': '应', '業': '业', '聯': '联', '計': '计', '總': '总',
    '實': '实', '體': '体', '對': '对', '響': '响', '股': '股', '東': '东',
    '員': '员', '關': '关', '係': '系', '親': '亲', '屬': '属', '貸': '贷',
})
_DESCRIPTIVE_PLACEHOLDER = re.compile(
    rf'^(?:(?:最大|主要|第{_CHINESE_NUMBER}大|(?:前)?{_CHINESE_NUMBER}大)(?:客户|供应商)|'
    r'(?:the\s+)?(?:(?:five|ten|three|two|\d+)\s+)?largest\s+(?:customers?|suppliers?|vendors?))$', re.I)
_CHINESE_CATEGORY_PLACEHOLDER = re.compile(
    r"^(?:人民币普通股|(?:境内|境外)?(?:自然人|国有法人|法人|上市的外资|其他内资)持股|"
    r"(?:无限售|有限售)条件(?:流通)?股份|(?:境内|境外)上市的外资股|截至报告期末.*股东总数|"
    r"具名股东信息不在.*|(?:\d{4}年)?(?:第[一二三四五六七八九十\d]+类)?(?:限制性股票|股票期权|股权)?激励对象.*|"
    r"关键管理人员|(?:董事、)?(?:监事、)?高级管理人员.*|董事家庭成员|(?:其他)?关联(?:自然人|法人|人)|"
    r"(?:各|相关)关联方(?:贷款方.*)?|关联方[（(].*[)）]|(?:合营|联营)(?:及(?:合营|联营))?企业|本行主要股东|"
    r"主要股东所属集团.*|实际控制人(?:合营方)?|(?:公司)?(?:实际控制人|关联自然人)控制的其他(?:下属)?企业|"
    r"母公司最终控制方的?关系密切的家庭成员|(?:由)?直接控股公司(?:控制|对其具有重大影响)的实体|"
    r"股东及行政管理人员对其有重大影响力之实体|"
    r"本集团非全资附属公司的非控股股东|受.{2,20}(?:共同)?控制|受.{2,20}重大影响|"
    r"由.*?(?:执行主席|董事长|董事|实际控制人|高管)拥有的实体|(?:[A-Za-z .]+|自然人|董事|高管)的关联方|"
    r"[\u4e00-\u9fff]{2,5}家族|轮胎制造商[（(]通过前述关联公司.*[)）]|"
    r"少数股东|非控股股东|一致行动人|其他股东)$",
    re.I,
)
_ENGLISH_CATEGORY_PLACEHOLDER = re.compile(
    r"^(?:related parties|related companies|related[\s-]*party (?:vendors|customers|entities|suppliers|transactions)|"
    r"(?:vendors|customers|suppliers|entities) that are related parties|"
    r"a related (?:company|party|entity)|an? (?:associate|director|officer|joint venture|affiliate)|"
    r"certain (?:officers|directors|shareholders|related parties).*|"
    r"facilities owned or managed by .*|unconsolidated jvs|"
    r"an entity (?:controlled by|with a director|with common directors).*|"
    r"entities controlled by .*|key management personnel|directors and .*|associates|joint ventures)$",
    re.I,
)
ENTITY_FILTER_VERSION = 'entity-filter-v2'


def is_counterparty_aggregate(name: Any) -> bool:
    """An unnamed concentration disclosure is evidence, but never an entity."""
    if not isinstance(name, str):
        return False
    comparison = unicodedata.normalize('NFKC', name).strip().translate(_TRADITIONAL_PLACEHOLDER)
    return bool(_DESCRIPTIVE_PLACEHOLDER.fullmatch(comparison)
                or _DESCRIPTIVE_PLACEHOLDER.fullmatch(_DECORATION.sub('', comparison)))


def normalize_entity_name(name: Any) -> str:
    """NFKC/casefold/whitespace comparison key; no substring/alias inference."""
    if not isinstance(name, str):
        return ""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", name)).strip().casefold()


def is_anonymous_entity(name: Any) -> bool:
    if not isinstance(name, str) or not name.strip():
        return True
    normalized = unicodedata.normalize("NFKC", name).strip()
    if normalized in {"-", "--", "—", "–", "/"}:
        return True
    unmarked = _FOOTNOTE_MARK.sub("", _MASKED_ID_SUFFIX.sub("", _MARKDOWN_BOLD.sub(r"\1", normalized)))
    if _MASKED_NAME.search(unmarked):
        return True
    comparison = normalized.translate(_TRADITIONAL_PLACEHOLDER)
    compact = _DECORATION.sub("", comparison)
    if not compact or len(compact) <= 1:
        return True
    # English token boundaries matter: compacting 'Customer A' first would also
    # hide named entities. Only short letter/ordinal codes are placeholders.
    english = re.sub(r"[()\[\]\"'“”‘’*#]", " ", normalized)
    english = re.sub(r"\s+", " ", english).strip()
    return bool(
        _CHINESE_PLACEHOLDER.fullmatch(compact)
        or _ENGLISH_PLACEHOLDER.fullmatch(english)
        or _DESCRIPTIVE_PLACEHOLDER.fullmatch(compact)
        or _DESCRIPTIVE_PLACEHOLDER.fullmatch(english)
        or _CHINESE_CATEGORY_PLACEHOLDER.fullmatch(comparison)
        or _ENGLISH_CATEGORY_PLACEHOLDER.fullmatch(english)
    )


def is_professional_adviser(name: Any) -> bool:
    """Separate business-scope exclusion, deliberately not called 'anonymous'."""
    return isinstance(name, str) and bool(re.search(r"会计师事务所|律师事务所|资信评估|资产评估.*事务所", name))


is_anonymous_entity_name = is_anonymous_entity
is_anonymous_oversea_entity = is_anonymous_entity

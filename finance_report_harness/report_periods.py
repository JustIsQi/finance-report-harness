"""Source-backed fiscal/report/fact windows. Pure; dates never use filing year.

Document metadata is separate from a fact's window. Relative fiscal labels need
matching source context; explicit calendar dates retain their literal meaning.
Unknown starts stay NULL (not January 1), including week-based fiscal calendars.
"""
import calendar
import contextvars
from datetime import date, timedelta
import json
import re

_ENHANCED_PERIOD_NORM: contextvars.ContextVar[bool] = contextvars.ContextVar('_ENHANCED_PERIOD_NORM', default=True)

VERSION = 'report-periods-v10'
MONTHS = {name: index for index, name in enumerate(
    ('january', 'february', 'march', 'april', 'may', 'june', 'july', 'august',
     'september', 'october', 'november', 'december'), 1)}
MONTHS.update({name[:3]: index for name, index in list(MONTHS.items())})
MONTHS['sept'] = 9
# One fiscal year is at most 53 weeks; a longer "year" window (e.g. a five-year
# total-return period) is a multi-year range, never an annual period.
MAX_FISCAL_YEAR_DAYS = 371
MONTH_WORD = '(?:' + '|'.join(sorted(MONTHS, key=len, reverse=True)) + r')\.?'
DATE_TEXT = (rf'(?<!\d)(?:20\d{{2}}[-/]\d{{1,2}}[-/]\d{{1,2}}|20\d{{2}}年\d{{1,2}}月\d{{1,2}}日|'
             rf'{MONTH_WORD}\s*\d{{1,2}}(?:st|nd|rd|th)?(?:\s*,\s*|\s+)20\d{{2}}|'
             rf'\d{{1,2}}(?:st|nd|rd|th)?\s+{MONTH_WORD}(?:\s*,\s*|\s+)20\d{{2}})(?!\d)')
DATE_RE = re.compile(DATE_TEXT, re.I)
RANGE_RE = re.compile(rf'(?P<start>{DATE_TEXT})\s*(?:to|through|until|至|到|[–—~～－/-])\s*(?P<end>{DATE_TEXT})', re.I)
FY_RE = re.compile(r'\b(?:FY\s*|(?:fiscal|financial)\s+(?:year\s+)?)(20\d{2}(?:\s*[/–-]\s*(?:20)?\d{2})?)\b|'
                   r'(20\d{2}(?:[/–-](?:20)?\d{2})?)\s*(?:财政年度|財政年度|财年|財年)', re.I)
WEEK_RE = re.compile(r'\b(?:52|53|fifty[- ]two|fifty[- ]three)[- ]*weeks?\b|(?:52|53)\s*[周週]', re.I)
CURRENT = frozenset({
    '本期', '本报告期', '报告期', '报告期内', '本报告期内', '本年度', '当期', '本期发生额', '本期金额', '本年累计',
    'current period', 'reporting period', 'current year',
})
CURRENT_POINT = frozenset({
    '本报告期末', '报告期末', '截至报告期末', '截至本报告期末',
})
DOCUMENT_FIELDS = {
    'report_period_start': 'date', 'report_period_end': 'date', 'report_type': 'string',
    'report_period_kind': 'string', 'report_fiscal_period': 'string',
    'report_period_months': 'int64', 'report_period_weeks': 'int64',
    'report_fiscal_year_label': 'string', 'report_fiscal_year_start': 'date', 'report_fiscal_year_end': 'date',
    'fiscal_calendar_basis': 'string',
}
FACT_FIELDS = {
    'period_start': 'date', 'period_end': 'date', 'period_type': 'string', 'period_months': 'int64',
    'period_weeks': 'int64',
    'fiscal_year_label': 'string', 'fiscal_year_start': 'date', 'fiscal_year_end': 'date',
    'fiscal_period': 'string', 'calendar_year_start': 'int64', 'calendar_year_end': 'int64',
    'period_basis': 'string',
}


def iso_date(raw):
    value = str(raw or '').strip().lower().replace(',', ' ').replace('.', '')
    value = re.sub(r'(?<=\d)(?:st|nd|rd|th)\b', '', value)
    value = re.sub(rf'({MONTH_WORD})(?=\d)', r'\1 ', value, flags=re.I)
    match = re.fullmatch(r'(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})日?', value)
    if match:
        return date(*(int(part) for part in match.groups())).isoformat()
    parts = value.split()
    if len(parts) == 3:
        if parts[0] in MONTHS:
            return date(int(parts[2]), MONTHS[parts[0]], int(parts[1])).isoformat()
        if parts[1] in MONTHS:
            return date(int(parts[2]), MONTHS[parts[1]], int(parts[0])).isoformat()
    raise ValueError('invalid period date')


_FULLWIDTH_DIGITS = str.maketrans('０１２３４５６７８９', '0123456789')
_SPLIT_ZH_HDR_RE = re.compile(
    r'截至\s*(\d{1,2}\s*月\s*\d{1,2}\s*日)\s*止\s*'
    r'(年度|全年|財政年度|财政年度|财年|財年|(?:十二|九|六|三|12|9|6|3)[个個]月|中期|半年度|季度)'
    r'(?!\s*[（(]?\s*20\d{2})'
)
_SPLIT_EN_COMPOUND_HDR_RE = re.compile(
    rf'\b(three|six|nine|3|6|9)\s+and\s+(three|six|nine|3|6|9)\s+months?\s+ended\s+'
    rf'((?:\d{{1,2}}(?:st|nd|rd|th)?\s+{MONTH_WORD}|{MONTH_WORD}\s+\d{{1,2}}(?:st|nd|rd|th)?))'
    rf'(?!\d)(?!\s*,?\s*20\d{{2}})',
    re.I,
)
_SPLIT_EN_HDR_RE = re.compile(
    rf'(?:for\s+the\s+)?(?:(?:fiscal|financial)\s+)?'
    rf'(?:year|six\s+months|three\s+months|nine\s+months|twelve\s+months)\s+ended\s+'
    rf'(?:\d{{1,2}}(?:st|nd|rd|th)?\s+{MONTH_WORD}|{MONTH_WORD}\s+\d{{1,2}}(?:st|nd|rd|th)?)'
    rf'(?!\d)(?!\s*,?\s*20\d{{2}})',
    re.I,
)
_BARE_CN_YEAR_MAP = dict(zip('〇○零一二三四五六七八九', '000123456789'))


def inspect_source_readability(source: str) -> dict:
    """Classify markdown readability without modifying period_context fingerprints."""
    text = str(source or '')
    md_images = len(re.findall(r'!\[[^\]]*\]\([^)]*\)', text))
    stripped = re.sub(r'!\[[^\]]*\]\([^)]*\)', ' ', text)
    html_images = len(re.findall(r'<img\b[^>]*>', stripped, flags=re.I))
    image_count = md_images + html_images
    stripped = re.sub(r'<[^>]+>', ' ', stripped)
    stripped = re.sub(r'https?://\S+', ' ', stripped, flags=re.I)
    stripped = re.sub(r'[|\-:=#*`~_]+', '', stripped)
    stripped = re.sub(r'\s+', '', stripped)
    readable_chars = len(stripped)
    return {
        'image_count': image_count,
        'readable_chars': readable_chars,
        'image_only': bool(image_count > 0 and readable_chars <= 50),
        'empty_text': bool(image_count == 0 and readable_chars == 0),
    }


def _normalize_source(source):
    # Preserve paragraph boundaries and support Chinese cover dates.
    enhanced_norm = _ENHANCED_PERIOD_NORM.get()
    source = source.replace('\x00', ' ')
    if enhanced_norm:
        source = source.translate(_FULLWIDTH_DIGITS)
    source = re.sub(r'!\[[^\]]*\]\([^)]*\)', ' ', source)
    source = re.sub(r'</(?:p|div|tr|h[1-6])\s*>|<br\s*/?>', '\n', source, flags=re.I)
    source = re.sub(r'<[^>]+>', ' ', source)
    source = re.sub(r'\b(fiscal|financial)(years?|months?|quarters?)\b', r'\1 \2', source, flags=re.I)
    source = re.sub(r'\b(years?|months?|periods?|quarters?)ended\b', r'\1 ended', source, flags=re.I)
    source = re.sub(rf'\b(ended)({MONTH_WORD}|\d)', r'\1 \2', source, flags=re.I)
    source = re.sub(r'([A-Za-z0-9)])(For\s+the\b|As\s+at\b)', r'\1 \2', source)
    digits = dict(zip('〇○零一二三四五六七八九' if enhanced_norm else '〇零一二三四五六七八九',
                      '000123456789' if enhanced_norm else '00123456789'))

    def chinese_number(match):
        token = match[0]
        if '十' in token:
            left, _, right = token.partition('十')
            return str(int(digits.get(left, '1')) * 10 + int(digits.get(right, '0')))
        return ''.join(digits.get(ch, ch) for ch in token)

    cn_pat = r'[〇○零一二三四五六七八九十]+(?=\s*[年月日])' if enhanced_norm else r'[〇零一二三四五六七八九十]+(?=\s*[年月日])'
    source = re.sub(cn_pat, chinese_number, source)
    source = re.sub(r'(\d)\s+([年月日])', r'\1\2', source)
    source = re.sub(r'([年月])\s+(?=\d)', r'\1', source)
    source = re.sub(
        r'[（(]\s*(?:未经审计|未經審計|未经审核|未經審核|经审计|經審計|经审核|經審核|unaudited|audited)\s*[)）]',
        ' ',
        source,
        flags=re.I,
    )
    source = re.sub(
        r'[（(]\s*(?:(?:expressed|stated)\s+in\b|in\s+(?:thousands|millions)\b|'
        r'以(?:[^()（）\n]|[（(][^()（）\n]*[)）]){1,40}?(?:列示|計值|计值|為單位|为单位))'
        r'(?:[^()（）\n]|[（(][^()（）\n]*[)）])*[)）]',
        ' ',
        source,
        flags=re.I,
    )
    return source


def _normalize_period_text(source):
    source = _normalize_source(source)
    # Normalize underscore ISO date ranges from model capacity/period keys (e.g. 2026-01-01_to_2026-06-30_6M)
    source = re.sub(
        r'(20\d{2})\s*(?:H1|年半年度|年上半年)\s*\(\s*(20\d{2}-\d{1,2}-\d{1,2}\s*/\s*20\d{2}-\d{1,2}-\d{1,2})\s*\)',
        r'Six months: \2',
        source,
        flags=re.I,
    )
    source = re.sub(
        r'(20\d{2}-\d{1,2}-\d{1,2})\s*(?:_to_|_)\s*(20\d{2}-\d{1,2}-\d{1,2})(?:\s*_\s*(\d+)\s*(?:M|个月|個月))?',
        lambda m: f"{m[1]}/{m[2]}" + (f" ({m[3]} months)" if m[3] else ""),
        source,
        flags=re.I,
    )
    source = re.sub(r'[（(]\s*(?:未经审计|未經審計|经审计|經審計|unaudited|audited)\s*[)）]', '', source, flags=re.I)
    _month_end_days = {'3': '3月31日三个月', '6': '6月30日六个月', '9': '9月30日九个月', '12': '12月31日十二个月'}
    source = re.sub(
        r'(20\d{2})\s*年\s*1\s*[-~至—]\s*(12|[369])\s*月(?!\s*\d)',
        lambda m: f"{m[1]}年1月1日至{m[1]}年{_month_end_days[m[2]]}",
        source,
    )
    source = re.sub(
        r'(20\d{2})\s*年\s*(\d{1,2}\s*月\s*\d{1,2}\s*日)\s*(至|到|[–—~～－/-])\s*(\d{1,2}\s*月\s*\d{1,2}\s*日)',
        r'\1年\2\3\1年\4',
        source,
    )
    source = re.sub(
        r'截至\s*(\d{1,2}\s*月\s*\d{1,2}\s*日)\s*(?:止\s*)?(年度|全年|财年|財年|(?:十二|九|六|三|12|9|6|3)[个個]月|中期|半年度|季度)\s*[（(]\s*(20\d{2})\s*年?\s*[)）]',
        r'截至\3年\1止\2',
        source,
    )
    source = re.sub(
        r'截至\s*(\d{1,2}\s*月\s*\d{1,2}\s*日)\s*(?:止\s*)?(年度|全年|财年|財年|(?:十二|九|六|三|12|9|6|3)[个個]月|中期|半年度|季度)\s+(20\d{2})\s*年?(?!\s*年?\s*20\d{2})',
        r'截至\3年\1止\2',
        source,
    )
    source = re.sub(r'(?:截至\s*)?(20\d{2})\s*年(?:度)?(?:期末|末|底)', r'\1年12月31日', source)
    source = re.sub(r'(?:截至\s*)?(20\d{2})\s*年(?:度)?初', r'\1年1月1日', source)
    return source


def fiscal_label(raw):
    match = FY_RE.search(str(raw or ''))
    if match:
        value = re.sub(r'\s+', '', match[1] or match[2]).replace('–', '/').replace('-', '/')
        parts = value.split('/')
        if len(parts) == 2 and len(parts[1]) == 4 and int(parts[1]) == int(parts[0]) + 1:
            value = parts[0] + '/' + parts[1][-2:]
        return 'FY' + value
    return None


def duration(raw):
    value = str(raw).lower()
    if WEEK_RE.search(value):
        return 'FY', None
    if re.search(r'\b(?:13|thirteen)[- ]weeks?\b', value):
        return 'Q', None
    for count, word, zh in ((12, 'twelve', '十二'), (9, 'nine', '九'), (6, 'six', '六'), (3, 'three', '三')):
        if re.search(rf'(?<!every\s)(?<!over\s)(?<!within\s)(?<!than\s)(?<!first\s)(?<!last\s)(?<!next\s)(?<!past\s)(?<!initial\s)\b(?:{count}|{word})\s+months?\b|(?<![每超逾前頭头後后首])(?:{count}|{zh})\s*[个個]月', value):
            return ('FY' if count == 12 else 'Q' if count == 3 else 'YTD'), count
    if re.search(r'\b(?:quarter|quarterly)\b|\bquarters\s+ended\b|季度', value):
        return 'Q', None
    if re.search(r'\b(?:half[- ]year|interim|h[12]|[12]h)\b|中期|半年度|上半年', value):
        return 'YTD', None
    if re.search(r'\b(?:fiscal year|year|annual|fy\d{4})\b|\b(?:fiscal\s+|financial\s+)?years\s+ended\b|年度|全年|财年|財年', value):
        return 'FY', None
    return 'POINT', None


def week_duration(raw):
    match = re.search(r'\b(13|26|39|52|53|thirteen|twenty[- ]six|thirty[- ]nine|fifty[- ]two|fifty[- ]three)'
                      r'[- ]*weeks?\b', str(raw), re.I)
    if not match:
        return None
    token = match[1].lower().replace('-', ' ')
    return int(token) if token.isdigit() else {
        'thirteen': 13, 'twenty six': 26, 'thirty nine': 39, 'fifty two': 52, 'fifty three': 53}[token]


def _fiscal_declarations(source):
    """Only explicit issuer label-to-end declarations, including comparative lists."""
    text = re.sub(r'\s+', ' ', _normalize_source(source))
    declarations = []
    single = re.compile(rf'\b(?:fiscal|financial)\s+(?:year\s+)?(?P<year>20\d{{2}})\s+ended\s+(?:on\s+)?'
                        rf'(?P<end>{DATE_TEXT})', re.I)
    for match in single.finditer(text):
        weeks_clause = re.match(r'\s+and\s+(?:included|comprised|consisted of)\s+((?:52|53)\s+weeks)\b',
                                text[match.end():], re.I)
        try:
            end_iso = iso_date(match['end'])
        except ValueError:
            continue
        declarations.append({'label': 'FY' + match['year'], 'end': end_iso,
                             'weeks': week_duration(weeks_clause[1]) if weeks_clause else None,
                             'quote': match[0] + (weeks_clause[0] if weeks_clause else '')})
    parallel = re.compile(r'references to\s*(?P<labels>.{1,300}?)\s*(?:are references to|relate to)\s+'
                          r'.{0,100}?(?:fiscal\s*)?years?\s*ended\s+(?P<ends>.{1,250}?)\s*,?\s*respectively', re.I)
    for match in parallel.finditer(text):
        years = re.findall(r'\b20\d{2}\b', match['labels'])
        ends = DATE_RE.findall(match['ends'])
        if years and len(years) == len(ends) and len(years) == len(set(years)):
            try:
                parsed_pairs = [(year, iso_date(end)) for year, end in zip(years, ends)]
            except ValueError:
                continue
            declarations.extend({'label': 'FY' + year, 'end': end_iso, 'quote': match[0]}
                                for year, end_iso in parsed_pairs)
    for match in re.finditer(r'\bfiscal\s+(?:year\s+)?(20\d{2})\s+included\s+(52|53)\s*weeks\b', text, re.I):
        for item in declarations:
            if item['label'] == 'FY' + match[1]:
                if item.get('weeks') and item['weeks'] != int(match[2]):
                    raise ValueError('conflicting fiscal week counts')
                item['weeks'] = int(match[2])
                item['quote'] += '; ' + match[0]
    return declarations


def _span_days(start, end):
    return (date.fromisoformat(end) - date.fromisoformat(start)).days + 1


def _exceeds_fiscal_year(item):
    start, end = item.get('period_start'), item.get('period_end')
    return bool(start and end and _span_days(start, end) > MAX_FISCAL_YEAR_DAYS)


def _annual_periods(periods):
    """Persisted contexts may still type a multi-year span as FY; read it as RANGE."""
    return [{**item, 'period_type': 'RANGE'} if item.get('period_type') == 'FY' and _exceeds_fiscal_year(item)
            else item for item in periods or []]


def _month_start(end, months):
    """A disclosed N-calendar-month span ending on a month end, inclusive."""
    end = date.fromisoformat(end)
    if end.day != calendar.monthrange(end.year, end.month)[1]:
        return None
    index = end.year * 12 + end.month - months
    return date(index // 12, index % 12 + 1, 1).isoformat()


def window(raw, *, week_based=False):
    original = str(raw or '').strip()
    value = re.sub(r'\s+', ' ', _normalize_source(original))
    kind, months = duration(value)
    weeks = week_duration(value)
    if weeks:
        kind = 'FY' if weeks in (52, 53) else 'Q' if weeks == 13 else 'YTD'
    match = RANGE_RE.search(value)
    dates = list(DATE_RE.finditer(value))
    span_match = match or (dates[-1] if len({iso_date(d[0]) for d in dates}) == 1 else None)
    f_label = fiscal_label(original)
    if span_match and len(value) > 80:
        left = max(0, span_match.start() - 60)
        right = min(len(value), span_match.end() + 60)
        prefix = re.split(r'[。；;，,]', value[left:span_match.start()])[-1]
        suffix = re.split(r'[。；;，,]|\b(?:with|and|under|pursuant)\b', value[span_match.end():right], flags=re.I)[0]
        clause = f'{prefix} {span_match[0]} {suffix}'
        kind, months = duration(clause)
        weeks = week_duration(clause)
        if weeks:
            kind = 'FY' if weeks in (52, 53) else 'Q' if weeks == 13 else 'YTD'
        if not match:
            f_label = fiscal_label(clause)
    start = iso_date(match['start']) if match else None
    end = iso_date(match['end']) if match else iso_date(dates[-1][0]) if len({iso_date(d[0]) for d in dates}) == 1 else None
    basis = 'source_range' if match else 'source_end' if end else 'label_only'
    if start and end and start > end:
        if re.search(r'comparison|compared|years\s*ended', value, re.I):
            start = end = None  # A comparison lists end dates; it is not one reversed interval.
        else:
            raise ValueError('period starts after end')
    if start and end and weeks and (date.fromisoformat(end) - date.fromisoformat(start)).days + 1 != weeks * 7:
        raise ValueError('declared weeks conflict with explicit dates')
    if start and end and kind == 'POINT' and start != end:
        kind = 'RANGE'
    if kind == 'FY' and start and end and _span_days(start, end) > MAX_FISCAL_YEAR_DAYS:
        kind = 'RANGE'
    if start and end:
        a, b = date.fromisoformat(start), date.fromisoformat(end)
        if a.day == 1 and b.day == calendar.monthrange(b.year, b.month)[1]:
            actual_months = (b.year - a.year) * 12 + b.month - a.month + 1
            if months and months != actual_months:
                raise ValueError('declared months conflict with explicit dates')
            if not week_based:
                months = months or actual_months
    if not start and end and months and not week_based:
        start = _month_start(end, months)
        if start:
            basis = 'disclosed_month_duration'
    if not start and end and weeks:
        start = (date.fromisoformat(end) - timedelta(days=weeks * 7 - 1)).isoformat()
        basis = 'disclosed_week_duration'
    return {'period_start': start, 'period_end': end, 'period_type': kind, 'period_months': months,
            'period_weeks': weeks,
            'period_basis': basis, 'raw': original.replace('\x00', '\\u0000'),
            'fiscal_year_label': f_label}


def _resolve_document_period_impl(task, source, *, _enhanced: bool = False):
    """Return a new task and hold reason, including structured period_context."""
    resolved = dict(task)
    form = str(task.get('form_type') or '').strip().upper().removesuffix('/A')
    published = str(task.get('published_at') or task.get('filing_date') or task.get('release_date') or '')[:10]
    normalized = _normalize_source(source)
    cover = normalized[:12000]
    compact_cover = re.sub(r'\s+', ' ', cover)
    week_based = bool(WEEK_RE.search(normalized))
    report_type = ('QUARTERLY' if form == '10-Q' else 'INTERIM' if form in {'INTRM', 'INTERIM'}
                   else 'ANNUAL' if form in {'10-K', '20-F', '40-F', 'ARS', 'ANNUAL'} else 'UNKNOWN')
    # SEC templates print both headings; only the checked alternative or an
    # actual transition report without a regular cover period selects this type.
    checked_transition = re.search(r'(?:☒|☑|\[x\])\s*transition report', cover, re.I)
    checked_regular = re.search(r'(?:☒|☑|\[x\])\s*(?:annual|quarterly)\s+report', cover, re.I)
    regular_cover = re.search(
        r'(?:for\s+the\s+(?:(?:fiscal|financial)\s+)?(?:year|quarterly\s+period|quarter|six\s+months)\s+ended|'
        r'(?:fiscal|financial)\s+year\s+ended|quarterly\s+period\s+ended|截至.*?日\s*止)',
        cover,
        re.I,
    )
    if checked_transition or (
        not checked_regular
        and not regular_cover
        and re.search(r'(?im)^[\s#*]*(?:transition report|过渡报告|過渡報告)\b', cover)
        and not re.search(r'transition\s+period\s+from\s+to\b', compact_cover, re.I)
    ):
        report_type = 'TRANSITION'
    context = {'version': VERSION, 'report_type': report_type, 'fiscal_year_label': None,
               'fiscal_year_start': None, 'fiscal_year_end': None, 'fiscal_period': None,
               'fiscal_calendar_basis': 'week_based' if week_based else 'unknown',
               'report_period_start': None, 'report_period_end': None,
               'report_period_kind': None, 'report_period_months': None, 'report_period_weeks': None, 'periods': [], 'evidence': [],
               'fiscal_years': []}
    resolved['period_context'] = context
    covers, report_ranges, fiscal_ranges, declarations_on_cover, announcements = [], [], [], [], []
    statement_covers = []
    statement_heading_re = re.compile(
        r'(?:^|\b|subsidiaries|company|inc\.?|corp\.?|ltd\.?|llc)(?:unaudited\s+)?(?:interim\s+)?(?:condensed\s+)?consolidated\s+'
        r'(?:statements?\s+of\s+(?:profit\s+or\s+loss|comprehensive\s+income|'
        r'operations|income|cash\s+flows)|income\s+statements?|cash\s+flows?\s+statements?|financial\s+statements)|'
        r'^notes\s+to\s+(?:the\s+)?(?:unaudited\s+)?(?:interim\s+)?(?:condensed\s+)?consolidated\s+(?:financial\s+statements|interim\s+financial)|'
        r'^(?:未经审核|未經審核|未经审计|未經審計)?(?:中期)?(?:合并|合併|简明综合|簡明綜合|综合|綜合)(?:损益|損益|利润|利潤|全面收益|收益表|现金流量|現金流量|财务报表|財務報表)',
        re.I,
    )
    definition_period_re = re.compile(
        rf'^(?:["“「『]?(?:the\s+)?(?:year|reporting\s+period|current\s+year|financial\s+year|本年度|報告期[间間]?|报告期[间間]?)["”」』]?)'
        rf'\s*\|\s*(?:the\s+)?(?:for\s+the\s+)?(?:(?:fiscal|financial)\s+)?'
        rf'(?:year|six\s+months|three\s+months|nine\s+months|twelve\s+months|period)\s+ended\s+{DATE_TEXT}\s*\|?$',
        re.I,
    )
    self_scope_re = re.compile(
        rf'(?:本[報报]告所[載载].{{0,24}}截至\s*{DATE_TEXT}\s*止\s*(?:年度|全年|(?:十二|九|六|三|12|9|6|3)[个個]月)|'
        rf'截至\s*{DATE_TEXT}\s*止\s*(?:年度|全年|(?:十二|九|六|三|12|9|6|3)[个個]月)\s*[（(]\s*[「『"“]?(?:本期間|本期|報告期|报告期|有關期間|本年度)[」』"”]?\s*[)）]\s*[之的]?(?:中期|年度|全年|半年度)?(?:業績|业绩)?[報报]告|'
        rf'for\s+the\s+(?:(?:fiscal|financial)\s+)?(?:year|six\s+months|three\s+months|nine\s+months|twelve\s+months)\s+ended\s+{DATE_TEXT}\s+contained\s+in\s+this\s+report|'
        rf'^截至\s*{DATE_TEXT}\s*止\s*(?:年度|全年|(?:十二|九|六|三|12|9|6|3)[个個]月)[之的](?:未[經经][審审]核)?(?:中期)?(?:[簡简]明)?[綜综]合[財财][務务](?:[資资]料|[報报]表)乃根[據据])',
        re.I,
    )
    comparative_cover_re = re.compile(
        r'(?:本期間|本期|the\s+period)\s*(?:及|與|与|and|or)\s*(?:the\s+)?(?:for\s+the\s+)?(?:six|three|nine|twelve|\d+)?\s*(?:months?|years?)?\s*(?:ended|截至)|'
        r'截至\s*20\d{2}\s*年(?:度)?\s*(?:及|與|与|和)\s*20\d{2}\s*年|'
        r'(?:較|较|相比|對比|对比|而)\s*截至.*?日\s*止|'
        r'(?:由|從|从)\s*截至.*?日\s*止.*?(?:至|到)\s*(?:20\d{2}\s*年\s*)?同期|'
        + (r'(?:由|從|从)\s*截至.*?日\s*止.*?(?:至|到|增加|減少|减少|上升|下降).*?(?:本期間|本期|報告期|报告期)|' if _enhanced else '') +
        r'\bcompar(?:ed|ing)\s+(?:to|with)\s+(?:the\s+)?(?:for\s+the\s+)?(?:(?:fiscal|financial)\s+)?(?:year|six\s+months|three\s+months|nine\s+months|twelve\s+months|quarter|period)\s+ended\b|'
        r'截至.*?日\s*止[^。；\n]{0,20}?(?:之|的)\s*比較(?:數字|資料|數據)|'
        + (r'截至.*?日\s*止[^。；\n]{0,45}?(?:作為|作为|列作|載入).*?比較(?:資料|數據|数字)|' if _enhanced else '') +
        r'(?:去年|上年)同期\s*[（(]?\s*截至.*?日\s*止|'
        r'[(（]\s*(?:for\s+the\s+[^)）\n]*?ended|截至[^)）\n]*?日\s*止)(?:[^()（）\n]|[（(][^()（）\n]*[)）])*[:：]|'
        r'(?:與|与)(?:編製|编制)?(?:本集團|本公司|本集团)?截至.*?日\s*止.*?(?:一併閱讀|一并阅读|一致|相同)|'
        + (r'(?:應與|应与|連同|连同|須與|须与).{0,55}?截至.*?日\s*止.*?(?:一併閱讀|一并阅读|閱讀|阅读)|' if _enhanced else '') +
        r'有關截至.*?日\s*止.*?為比較資料|將反映於.*?截至.*?日\s*止|'
        r'(?:誠如|诚如).*?截至.*?日\s*止.*?(?:報告|报告)所披露|'
        r'\bas\s+disclosed\s+in\s+(?:the\s+)?(?:group[\'’]s\s+|company[\'’]s\s+)?(?:interim|annual|quarterly)\s+report\b|'
        r'read\s+in\s+conjunction\s+with|consistent\s+with\s+those\s+followed\s+in.*?\bfor\s+the\b',
        re.I,
    )
    equity_heading_re = re.compile(
        r'^(?!.*\d\s*$)(?:(?:^|\b|subsidiaries|company|inc\.?|corp\.?|ltd\.?|llc)(?:unaudited\s+)?(?:interim\s+)?(?:condensed\s+)?consolidated\s+statements?\s+of\s+(?:changes\s+in\s+)?'
        r'(?:(?:redeemable\s+convertible\s+preferred\s+stock\s+and\s+)?(?:stockholders|shareholders|shareowners|owners)[\'’]?\s+)?(?:equity|deficit)\b|'
        r'(?:未经审核|未經審核|未经审计|未經審計)?(?:中期)?(?:合并|合併|简明综合|簡明綜合|综合|綜合)(?:股东|股東)?(?:权益变动|權益變動))',
        re.I,
    )

    def _split_header_templates(raw_line_text):
        templates = []
        raw_norm = re.sub(r'\s+', ' ', _normalize_source(raw_line_text.strip().lstrip('#*☒☐(（ '))).strip()
        if not raw_norm:
            return templates
        for cell in raw_norm.split('|'):
            cell_norm = cell.strip()
            if not cell_norm or DATE_RE.search(cell_norm):
                continue
            for m in _SPLIT_ZH_HDR_RE.finditer(cell_norm):
                md, dur = m.group(1), m.group(2)
                templates.append(lambda yr, md=md, dur=dur: f'截至{yr}年{md}止{dur}')
            compound_spans = []
            for m in _SPLIT_EN_COMPOUND_HDR_RE.finditer(cell_norm):
                compound_spans.append(m.span())
                first, second, md = m.group(1), m.group(2), m.group(3)
                templates.append(lambda yr, first=first, md=md: f'{first} months ended {md}, {yr}')
                templates.append(lambda yr, second=second, md=md: f'{second} months ended {md}, {yr}')
            for m in _SPLIT_EN_HDR_RE.finditer(cell_norm):
                if any(cs <= m.start() and m.end() <= ce for cs, ce in compound_spans):
                    continue
                phrase = m.group(0).strip()
                templates.append(lambda yr, phrase=phrase: f'{phrase}, {yr}')
        return templates

    def _split_header_years(start_idx):
        checked_rows = 0
        for look_raw in lines[start_idx + 1:start_idx + 5]:
            look_norm = re.sub(r'\s+', ' ', _normalize_source(look_raw)).strip()
            if not look_norm or re.fullmatch(r'[\s|:\-]+', look_norm):
                continue
            if re.search(r'截至.*?日\s*止|\bended\b', look_norm, re.I) and '|' not in look_raw:
                break
            checked_rows += 1
            if '|' in look_raw:
                found_years = []
                has_non_year_number = False
                for raw_cell in look_norm.split('|'):
                    cell_text = raw_cell.strip()
                    if not cell_text:
                        continue
                    if re.fullmatch(r'二[〇○零][〇○零一二三四五六七八九]{2}年?', cell_text):
                        cell_text = ''.join(_BARE_CN_YEAR_MAP.get(ch, ch) for ch in cell_text)
                    ym = re.fullmatch(r'(20\d{2})\s*年?', cell_text)
                    if ym:
                        found_years.append(ym.group(1))
                    elif re.fullmatch(r'[-+]?\d[\d,.]*%?', cell_text):
                        has_non_year_number = True
                if found_years and not has_non_year_number:
                    return list(dict.fromkeys(found_years))
            if checked_rows >= 2:
                break
        return []

    try:
        plain = re.sub(r'!\[[^\]]*\]\([^)]*\)', ' ', source)
        plain = re.sub(r'</(?:p|div|tr|h[1-6])\s*>|<br\s*/?>', '\n', plain, flags=re.I)
        plain = re.sub(r'</(?:td|th)\s*>', ' | ', plain, flags=re.I)
        plain = re.sub(r'<[^>]+>', ' ', plain)
        lines = plain.splitlines()
        cover_line_limit = max(1, len(plain[:12000].splitlines()))
        early_line_limit = max(1, len(plain[:4000].splitlines()))
        body_intro_limit = max(1, len(plain[:45000].splitlines()))
        early_formal_covers, decl_indices = [], []
        after_statement_heading = 0
        after_equity_heading = 0
        had_invalid_cover_date = False
        for index, original in enumerate(lines):
            raw_line = original
            original = original.strip().lstrip('#*☒☐(（ ')
            if (re.match(r'(?:for\s+the\b|(?:fiscal|financial)\s+year\s+ended\b|quarterly\s+period\s+ended\b|截至)', original, re.I)
                    and not re.search(r'transition\s+period\s+from\b', original, re.I)
                    and not DATE_RE.search(_normalize_source(original))):
                following = [ln.strip() for ln in lines[index + 1:index + 7] if ln.strip()][:3]
                candidate = '\n'.join([original, *following]).strip()
                if not DATE_RE.search(_normalize_source(candidate)) and index < 80:
                    early_dates = [
                        ln.strip() for ln in lines[:min(index, 15)]
                        if re.fullmatch(DATE_TEXT, _normalize_source(ln.strip().lstrip('#*☒☐(（ ')), re.I)
                    ]
                    if len(early_dates) == 1:
                        candidate = f'{original} {early_dates[0]}'
                original = candidate
            normalized_line = _normalize_source(original)
            line = re.sub(r'\s+', ' ', normalized_line).strip()
            in_cover = index < cover_line_limit
            if not line:
                continue
            is_equity_heading = bool(
                equity_heading_re.search(line)
                or (
                    '|' in original
                    and re.search(r'(?:^|\b|\s)股本(?:\b|\s|$)|\bshare\s+capital\b', line, re.I)
                    and re.search(r'儲備|储备|股份溢價|股份溢价|\breserves?\b|\bshare\s+premium\b', line, re.I)
                )
            )
            is_heading = bool(statement_heading_re.search(line)) and not is_equity_heading
            if is_equity_heading:
                after_equity_heading = 45
                after_statement_heading = 0
            elif is_heading:
                after_statement_heading = 2
                after_equity_heading = 0
            is_forward_looking = bool(re.search(
                r'展望\s*截至|\blooking\s+(?:ahead|forward)\b|\bfor\s+the\s+(?:(?:fiscal|financial)\s+)?year\s+ending\b|'
                + (
                    r'足以應付|足以应付|足夠應付|足够应付|\bsufficient\s+(?:working\s+capital|to\s+meet)\b|'
                    r'未交付訂單|未交付订单|在手訂單|在手订单|未完成合約|未完成合约|'
                    r'最後實際可行日期|最后实际可行日期|\bunfulfilled\s+orders?\b|\blatest\s+practicable\s+date\b|'
                    if _enhanced else ''
                )
                + r'截至.*?日\s*止[^。；\n]{0,25}?(?:(?:本集團|本公司|本集团|我們|我们)\s*(?:計劃|计划|預計|预计|預期|预期)|將不會|将不会)',
                line, re.I))
            is_year_specific_glossary = bool(re.match(
                r'^["“「『]?\s*(?:20\d{2}\s*年|(?:1H|2H|H1|H2|Q[1-4]|FY)\s*20\d{2}|20\d{2}\s*(?:H1|H2|1H|2H))[^"”」』|]*["”」』]?\s*(?:\|\s*)?(?:指|means\b)',
                line, re.I))
            is_cover = bool(
                re.search(r'(?<![A-Za-z])(?:for\s+the\s+.*?ended\b|(?:fiscal|financial)\s+year\s+ended\b|quarterly\s+period\s+ended\b)|截至.*?日\s*止', line, re.I)
                and not is_forward_looking
                and not is_year_specific_glossary
            )
            is_comparative_cover = bool(comparative_cover_re.search(line)) or after_equity_heading > 0
            if _enhanced:
                split_templates = _split_header_templates(raw_line)
                if split_templates and not is_forward_looking:
                    split_years = _split_header_years(index)
                    if split_years:
                        raw_line_norm = re.sub(r'\s+', ' ', _normalize_source(raw_line)).strip()
                        raw_is_comp = bool(comparative_cover_re.search(raw_line_norm)) or after_equity_heading > 0
                        for yr in split_years:
                            for tmpl in split_templates:
                                try:
                                    split_item = window(tmpl(yr), week_based=week_based)
                                except ValueError:
                                    continue
                                if split_item['period_end']:
                                    context['periods'].append(split_item)
                                    if (after_statement_heading > 0 or not covers) and not raw_is_comp:
                                        statement_covers.append(split_item)
            is_statement_sub = bool(after_statement_heading > 0 and re.fullmatch(
                rf'(?:for\s+the\s+)?(?:(?:fiscal|financial)\s+)?(?:year|six\s+months|three\s+months|nine\s+months|twelve\s+months)\s+ended\s+{DATE_TEXT}'
                rf'(?:\s*截至\s*{DATE_TEXT}\s*止\s*(?:年度|全年|财年|財年|(?:十二|九|六|三|12|9|6|3)[个個]月|中期|半年度|季度))?|'
                rf'截至\s*{DATE_TEXT}\s*止\s*(?:年度|全年|财年|財年|(?:十二|九|六|三|12|9|6|3)[个個]月|中期|半年度|季度)',
                line, re.I))
            try:
                is_self_scope = bool(self_scope_re.search(line) and len({iso_date(m[0]) for m in DATE_RE.finditer(line)}) == 1)
            except ValueError:
                if in_cover:
                    had_invalid_cover_date = True
                is_self_scope = False
            is_report = bool(re.search(
                r'reporting period|report period|transition period|报告期(?:间)?(?![末初底])|報告期(?:間)?(?![末初底])',
                line, re.I,
            ))
            is_fiscal = bool(re.search(r'fiscal year|financial year|财政年度|財政年度|财年|財年', line, re.I))
            is_def_period = bool(definition_period_re.match(line))
            # Headers can carry current and comparative windows in separate
            # cells. Retain each explicit window rather than only the cover.
            for cell in original.split('|'):
                if DATE_RE.search(_normalize_source(cell)) and (duration(cell)[0] != 'POINT' or RANGE_RE.search(cell)):
                    try:
                        item = window(cell, week_based=week_based)
                    except ValueError:
                        if in_cover:
                            had_invalid_cover_date = True
                        continue
                    if item['period_end']:
                        context['periods'].append(item)
            # All explicitly stated windows can resolve comparative facts; only
            # cover declarations choose the document's main reporting window.
            if not (is_cover or is_statement_sub or is_self_scope or is_report or is_fiscal or is_def_period):
                if not is_heading and after_statement_heading > 0:
                    if re.search(r'\(continued\)|[（(][續续][)）]', line, re.I) or '|' in original:
                        after_statement_heading = 0
                    else:
                        after_statement_heading -= 1
                if not is_equity_heading and after_equity_heading > 0:
                    after_equity_heading -= 1
                continue
            window_source = re.sub(
                r'[，,]\s*(?:連同|连同|together\s+with\s+(?:the\s+)?(?:unaudited\s+|audited\s+)?comparative\b).*$',
                '',
                original,
                flags=re.I,
            )
            try:
                item = window(window_source, week_based=week_based)
            except ValueError:
                if in_cover:
                    had_invalid_cover_date = True
                continue
            if item['period_end']:
                context['periods'].append(item)
            if ((after_statement_heading > 0 and (is_statement_sub or (is_cover and is_heading))) or
                    is_def_period or is_self_scope) and item['period_end']:
                statement_covers.append(item)
            if is_heading and is_cover:
                after_statement_heading = 0
            elif not is_heading and after_statement_heading > 0:
                after_statement_heading -= 1
            if not is_equity_heading and after_equity_heading > 0:
                after_equity_heading -= 1
            is_announcement = bool(
                re.search(
                    r'(?:欣然|謹此|谨此|謹借|谨借|本人謹|本人谨|向各位股東|向各位股东).{0,35}(?:呈列|提呈|呈報|呈报|宣佈|宣布|公佈|公布)|'
                    r'(?:pleased|delighted)\s+to\s+present\s+the\s+(?:annual|interim|quarterly)\s+report|'
                    r'^(?:本公司及其附屬公司|本公司及其附属公司|本集團|本集团|本公司)[^。；\n]{0,35}?截至\s*' + DATE_TEXT + r'\s*止[^。；\n]{0,35}?(?:業績|业绩)[，,]\s*(?:連同|连同)',
                    line,
                    re.I,
                )
            )
            if (in_cover or (index < body_intro_limit and (is_announcement or is_self_scope))) and (is_cover or is_self_scope) and not is_comparative_cover and ('|' not in original or is_def_period) and item['period_end']:
                covers.append(item)
                # A report's own title/declaration outranks references to a
                # previous annual report in its notes or risk disclosures.
                explicit = (re.match(r'(?:for\s+the\b|(?:fiscal|financial)\s+year\s+ended\b|quarterly\s+period\s+ended\b)', line, re.I) or
                            re.search(r'(?:^|\b|[xX]\s*)(?:annual|quarterly)\s+report\s+(?:pursuant\b|under\s+section\b)|^form\s+10-[KQ]\s+for\s+the', line, re.I) or
                            is_announcement or is_self_scope or
                            re.fullmatch(rf'截至\s*{DATE_TEXT}\s*止\s*(?:年度|全年|(?:十二|九|六|三|12|9|6|3)[个個]月)(?:\s*[之的]?\s*(?:中期|半年度|年度|全年|季度)?(?:業績|业绩)?(?:報告|报告|公告))?', line))
                if explicit:
                    declarations_on_cover.append(item)
                    decl_indices.append((index, item))
                    is_formal_line = bool(
                        '|' not in original
                        and index < early_line_limit
                        and (
                            re.match(
                                r'(?:for\s+the\b|(?:fiscal|financial)\s+year\s+ended\b|quarterly\s+period\s+ended\b|'
                                r'form\s+10-[kq]\s+for\s+the\b|(?:☒|☑|\[x\])\s*(?:annual|quarterly)\s+report\b)',
                                line,
                                re.I,
                            )
                            or re.fullmatch(
                                rf'截至\s*{DATE_TEXT}\s*止\s*(?:年度|全年|(?:十二|九|六|三|12|9|6|3)[个個]月)(?:\s*[之的]?\s*(?:中期|半年度|年度|全年|季度)?(?:業績|业绩)?(?:報告|报告|公告))?',
                                line,
                            )
                        )
                    )
                    if is_formal_line:
                        early_formal_covers.append(item)
                if is_announcement:
                    announcements.append(item)
            if in_cover and is_report and item['period_start'] and item['period_end']:
                if (date.fromisoformat(item['period_end']) - date.fromisoformat(item['period_start'])).days <= 375:
                    report_ranges.append(item)
            if is_fiscal and item['period_start'] and item['period_end']:
                span_days = (date.fromisoformat(item['period_end']) - date.fromisoformat(item['period_start'])).days
                if (
                    350 <= span_days <= 375
                    and item.get('period_type') in {'FY', 'RANGE'}
                    and item.get('period_months') in {None, 12}
                ):
                    fiscal_ranges.append(item)
        preferred_kind = {'ANNUAL': 'FY', 'INTERIM': 'YTD', 'QUARTERLY': 'Q'}.get(report_type)
        if declarations_on_cover:
            if announcements:
                covers = announcements
            else:
                early_ends = {it['period_end'] for it in early_formal_covers}
                if (
                    len(early_ends) == 1
                    and (not preferred_kind or early_formal_covers[0]['period_type'] == preferred_kind)
                ):
                    early_end = next(iter(early_ends))
                    if all(
                        idx >= early_line_limit or it['period_end'] <= early_end
                        for idx, it in decl_indices
                        if it['period_end'] != early_end
                    ):
                        covers = early_formal_covers
                    else:
                        covers = declarations_on_cover
                else:
                    covers = declarations_on_cover
        preferred_covers = [item for item in covers if item['period_type'] == preferred_kind]
        if preferred_covers and not declarations_on_cover:
            covers = preferred_covers

        def _unknown_period_hold():
            if not _enhanced:
                return resolved, 'report_period_unknown'
            readability = inspect_source_readability(source)
            resolved['source_readability'] = readability
            return resolved, ('source_image_only' if readability['image_only'] else 'report_period_unknown')

        def _collapse_comparative_season_covers(items, *, allow_any_kind=False):
            ends_set = {it['period_end'] for it in items if it.get('period_end')}
            if len(ends_set) <= 1 or not published:
                return items
            try:
                pub_dt = date.fromisoformat(published)
            except ValueError:
                return items
            kinds = {it.get('period_type') for it in items}
            months_set = {it.get('period_months') for it in items}
            month_days = {('02-28' if e[5:] == '02-29' else e[5:]) for e in ends_set} if _enhanced else {e[5:] for e in ends_set}
            if len(kinds) != 1 or len(months_set) != 1 or len(month_days) != 1:
                return items
            if not allow_any_kind and preferred_kind and next(iter(kinds)) != preferred_kind:
                return items
            max_end = max(ends_set)
            max_dt = date.fromisoformat(max_end)
            if max_dt > pub_dt or (pub_dt - max_dt).days > 365:
                return items
            if all((max_dt - date.fromisoformat(e)).days >= 330 for e in ends_set if e != max_end):
                return [it for it in items if it.get('period_end') == max_end]
            return items

        covers = _collapse_comparative_season_covers(covers)
        if _enhanced and preferred_kind in {'YTD', 'Q'} and covers and {it.get('period_type') for it in covers} == {'Q', 'YTD'}:
            q_collapsed = _collapse_comparative_season_covers(
                [it for it in covers if it.get('period_type') == 'Q'], allow_any_kind=True
            )
            ytd_collapsed = _collapse_comparative_season_covers(
                [it for it in covers if it.get('period_type') == 'YTD'], allow_any_kind=True
            )
            q_ends = {it['period_end'] for it in q_collapsed if it.get('period_end')}
            ytd_ends = {it['period_end'] for it in ytd_collapsed if it.get('period_end')}
            q_months = {it.get('period_months') for it in q_collapsed if it.get('period_months') is not None}
            ytd_months = {it.get('period_months') for it in ytd_collapsed if it.get('period_months') is not None}
            if len(q_ends) == 1 and q_ends == ytd_ends and len(q_months) <= 1 and len(ytd_months) <= 1:
                chosen = ytd_collapsed if preferred_kind == 'YTD' else q_collapsed
                covers = sorted(chosen, key=lambda it: 0 if it.get('period_months') else 1)
        context['evidence'] = [{'kind': 'source_period', 'quote': item['raw'][:600]} for item in covers[:12]]
        hint_dates = [iso_date(match[0]) for match in DATE_RE.finditer(str(task.get('date_range') or ''))]
        hint = tuple(hint_dates) if len(hint_dates) == 2 and hint_dates[0] <= hint_dates[1] else None
        selection_kind = 'source_cover'
        stale_hint_overridden = False
        if not covers and hint:
            # Image-only covers can still be resolved from statement headers.
            # Metadata selects a candidate; it is not itself period evidence.
            from finance_report_harness.period_evidence import _source_windows
            _, witnessed = _source_windows(source)
            preferred = {'ANNUAL': 'FY', 'INTERIM': 'YTD', 'QUARTERLY': 'Q'}.get(report_type)
            is_6m_hint = bool(_enhanced and preferred == 'YTD' and _month_start(hint[1], 6) == hint[0])
            matching = [
                item for item in witnessed
                if item['period_end'] == hint[1]
                and item['period_type'] == preferred
                and (
                    item.get('period_start') == hint[0]
                    or (preferred == 'FY' and item.get('period_start') is None)
                    or (is_6m_hint and item.get('period_start') is None and item.get('period_months') in (None, 6))
                )
            ]
            if matching:
                if _enhanced:
                    matching.sort(key=lambda it: 0 if it.get('period_start') == hint[0] else 1)
                    chosen = dict(matching[0])
                    if is_6m_hint and chosen.get('period_start') is None:
                        chosen['period_start'] = hint[0]
                        chosen['period_months'] = 6
                    covers = [chosen]
                    context['periods'].append(chosen)
                else:
                    covers = [matching[0]]
                    context['periods'].append(matching[0])
                selection_kind = 'source_statement_period'
            else:
                if _enhanced:
                    try:
                        pub_dt = date.fromisoformat(published) if published else None
                    except ValueError:
                        pub_dt = None
                    lag_days = (pub_dt - date.fromisoformat(hint[1])).days if pub_dt else -1
                    stale_limit = 220 if preferred in {'YTD', 'Q'} else 400
                    recent_limit = 210 if preferred in {'YTD', 'Q'} else 365
                    pool_candidates = None
                    if preferred and pub_dt and hint[1] <= published and lag_days > stale_limit:
                        pool_candidates = statement_covers or witnessed
                    elif preferred and pub_dt and statement_covers:
                        pool_candidates = statement_covers
                    if pool_candidates:
                        stmt_pool = [
                            item for item in pool_candidates
                            if item.get('period_type') == preferred and item.get('period_end')
                            and item['period_end'] <= published
                            and (pub_dt - date.fromisoformat(item['period_end'])).days <= recent_limit
                        ]
                        stmt_pool = _collapse_comparative_season_covers(stmt_pool)
                        if len({it['period_end'] for it in stmt_pool}) == 1:
                            stmt_pool = sorted(stmt_pool, key=lambda it: 0 if it.get('period_start') else 1)
                            covers = list(stmt_pool)
                            context['periods'].extend(stmt_pool[:4])
                            selection_kind = 'source_statement_period'
                            stale_hint_overridden = True
                else:
                    lag_days = (date.fromisoformat(published) - date.fromisoformat(hint[1])).days if published else -1
                    stale_limit = 220 if preferred in {'YTD', 'Q'} else 400
                    recent_limit = 210 if preferred in {'YTD', 'Q'} else 365
                    if preferred and published and hint[1] <= published and lag_days > stale_limit:
                        stmt_pool = [
                            item for item in (statement_covers or witnessed)
                            if item.get('period_type') == preferred and item.get('period_end')
                            and item['period_end'] <= published
                            and (date.fromisoformat(published) - date.fromisoformat(item['period_end'])).days <= recent_limit
                        ]
                        stmt_pool = _collapse_comparative_season_covers(stmt_pool)
                        if len({it['period_end'] for it in stmt_pool}) == 1:
                            covers = [stmt_pool[0]]
                            context['periods'].extend(stmt_pool[:4])
                            selection_kind = 'source_statement_period'
                            stale_hint_overridden = True
                if not covers:
                    return _unknown_period_hold()
        elif not covers and statement_covers:
            preferred = {'ANNUAL': 'FY', 'INTERIM': 'YTD', 'QUARTERLY': 'Q'}.get(report_type)
            matching = [item for item in statement_covers if not preferred or item['period_type'] == preferred]
            matching = _collapse_comparative_season_covers(matching)
            if matching:
                covers = matching
                selection_kind = 'source_statement_period'
        if not covers and not hint and preferred_kind and published:
            from finance_report_harness.period_evidence import _source_windows
            _, witnessed = _source_windows(source)
            matching = [
                item for item in witnessed
                if item.get('period_type') == preferred_kind and item.get('period_end') and item['period_end'] <= published
            ]
            matching = _collapse_comparative_season_covers(matching)
            if len({it['period_end'] for it in matching}) > 1:
                recent_limit = 210 if preferred_kind in {'YTD', 'Q'} else 330
                recent = [
                    it for it in matching
                    if (date.fromisoformat(published) - date.fromisoformat(it['period_end'])).days <= recent_limit
                ]
                if len({it['period_end'] for it in recent}) == 1:
                    matching = recent
            if len({it['period_end'] for it in matching}) == 1:
                covers = [matching[0]]
                context['periods'].extend(matching[:4])
                selection_kind = 'source_statement_period'
        ends = {item['period_end'] for item in covers}
        if len(ends) > 1:
            return resolved, 'report_period_conflict'
        supplied_end = task.get('report_period_end')
        end = next(iter(ends), None) or supplied_end
        if not end and report_ranges:
            end = report_ranges[0]['period_end']
        if not end:
            return (resolved, 'report_period_invalid') if had_invalid_cover_date else _unknown_period_hold()
        if not published or date.fromisoformat(end) > date.fromisoformat(published):
            return (resolved, 'report_period_after_publication') if published else _unknown_period_hold()
        preferred_kind = {'ANNUAL': 'FY', 'INTERIM': 'YTD', 'QUARTERLY': 'Q'}.get(report_type)
        main = next((item for item in covers if item['period_type'] == preferred_kind),
                    covers[0] if covers else window(end))
        starts = {
            item['period_start'] for item in [*covers, *report_ranges]
            if item['period_end'] == end and item['period_start'] and (
                (item in covers and item['period_type'] == main['period_type'])
                or (
                    item in report_ranges
                    and (
                        not main.get('period_months')
                        or not item.get('period_months')
                        or item['period_months'] == main['period_months']
                    )
                )
            )
        }
        # Q and YTD were filtered separately above; conflicting starts within
        # the same report kind must not be resolved by source order.
        supplied_start = task.get('report_period_start')
        if len(starts) > 1:
            return resolved, 'report_period_conflict'
        start = next(iter(starts), None)
        if not start and hint and hint[1] == end:
            from finance_report_harness.period_evidence import _source_windows
            _, witnessed = _source_windows(source)
            corroborated = [item for item in witnessed if item['period_end'] == end and
                            item.get('period_start') == hint[0] and item['period_type'] == main['period_type']]
            if corroborated:
                start = hint[0]
                main['period_months'] = corroborated[0]['period_months']
                main['period_weeks'] = corroborated[0].get('period_weeks')
                context['periods'].append(corroborated[0])
                report_ranges.append(corroborated[0])
        if start and date.fromisoformat(start) > date.fromisoformat(end):
            return resolved, 'report_period_invalid'
        declarations = _fiscal_declarations(source)
        context['fiscal_years'] = declarations
        declared_weeks = {item['weeks'] for item in declarations if item['end'] == end and item.get('weeks')}
        if len(declared_weeks) > 1:
            return resolved, 'report_period_conflict'
        if report_type == 'ANNUAL' and declared_weeks:
            count = next(iter(declared_weeks))
            supported_start = (date.fromisoformat(end) - timedelta(days=count * 7 - 1)).isoformat()
            if start and start != supported_start:
                return resolved, 'report_period_conflict'
            start = supported_start
            main['period_weeks'] = count
            week_based = True
            context['fiscal_calendar_basis'] = 'week_based'
        labels = {item['label'] for item in declarations if item['end'] == end}
        if len(labels) > 1:
            return resolved, 'report_period_conflict'
        if not labels:
            unanchored = {fiscal_label(line) for line in cover[:3000].splitlines() if fiscal_label(line)}
            if len(unanchored) == 1:
                labels = unanchored
        context['fiscal_year_label'] = next(iter(labels), None)
        # Fiscal-calendar definitions can live in accounting notes, beyond the
        # cover. Select the range containing this report, never a prior FY.
        fiscal_ranges = [item for item in fiscal_ranges if item['period_start'] <= end <= item['period_end'] and
                         (not context['fiscal_year_label'] or not fiscal_label(item['raw']) or
                          fiscal_label(item['raw']) == context['fiscal_year_label'])]
        if not context['fiscal_year_label']:
            range_labels = {fiscal_label(item['raw']) for item in fiscal_ranges if fiscal_label(item['raw'])}
            if len(range_labels) > 1:
                return resolved, 'report_period_conflict'
            context['fiscal_year_label'] = next(iter(range_labels), None)
        if len({(item['period_start'], item['period_end']) for item in fiscal_ranges}) > 1:
            return resolved, 'report_period_conflict'
        if fiscal_ranges:
            context.update(fiscal_year_start=fiscal_ranges[0]['period_start'], fiscal_year_end=fiscal_ranges[0]['period_end'])
            if report_type == 'ANNUAL' and not start and end == fiscal_ranges[0]['period_end']:
                start = fiscal_ranges[0]['period_start']
        elif report_type == 'ANNUAL':
            if start and end:
                if 350 <= (date.fromisoformat(end) - date.fromisoformat(start)).days <= 375 or bool(declared_weeks & {52, 53}):
                    context.update(fiscal_year_start=start, fiscal_year_end=end)
            elif end and main.get('period_type') == 'FY':
                context['fiscal_year_end'] = end
        is_a_share_cal = bool(
            not week_based
            and end
            and (
                (report_type == 'INTERIM' and end.endswith('-06-30'))
                or (report_type == 'ANNUAL' and end.endswith('-12-31'))
            )
            and (
                str(task.get('market') or '').upper() == 'A'
                or re.search(r'\.(?:SH|SZ|BJ)$', str(task.get('s_info_windcode') or task.get('ticker') or ''), re.I)
                or re.search(rf'{end[:4]}\s*年\s*(?:半年度|年度)\s*报告', cover)
            )
        )
        if is_a_share_cal:
            cal_start = f'{end[:4]}-01-01'
            cal_fy_end = f'{end[:4]}-12-31'
            if not start:
                start = cal_start
            if not main['period_months']:
                main['period_months'] = 6 if report_type == 'INTERIM' else 12
            if not context.get('fiscal_year_start') and not context.get('fiscal_year_end'):
                context.update(fiscal_year_start=cal_start, fiscal_year_end=cal_fy_end)
            elif not context.get('fiscal_year_start') and context.get('fiscal_year_end') == cal_fy_end:
                context['fiscal_year_start'] = cal_start
        context.update(report_period_start=start, report_period_end=end,
                       report_period_kind=main['period_type'] if covers else
                       {'ANNUAL': 'FY', 'INTERIM': 'YTD', 'QUARTERLY': 'Q', 'TRANSITION': 'TRANSITION'}.get(report_type, 'UNKNOWN'),
                       report_period_months=main['period_months'], report_period_weeks=main.get('period_weeks'))
        quarter = re.search(r'\bQ([1-4])\b|\b([1-4])Q\b|第([一二三四1-4])季度', cover[:3000], re.I)
        if (report_type == 'INTERIM' and main['period_months'] == 6 and start and
                start == context.get('fiscal_year_start')):
            context['fiscal_period'] = 'H1'
        elif quarter:
            token = quarter[1] or quarter[2] or quarter[3]
            context['fiscal_period'] = 'Q' + (str('一二三四'.index(token) + 1) if token in '一二三四' else token)
        context['fiscal_period'] = report_fiscal_period(context)
        fy_start, fy_end = context['fiscal_year_start'], context['fiscal_year_end']
        if fy_start and fy_end:
            if not fy_start <= (start or end) <= end <= fy_end:
                return resolved, 'report_period_conflict'
            fy_span_days = (date.fromisoformat(fy_end) - date.fromisoformat(fy_start)).days
            if not week_based and 350 <= fy_span_days <= 375:
                context['fiscal_calendar_basis'] = ('calendar' if fy_start[5:] == '01-01' and
                    fy_end[5:] == '12-31' and fy_start[:4] == fy_end[:4] else 'non_calendar')
        evidence = (covers + report_ranges + fiscal_ranges)
        context['evidence'] = [{'kind': 'source_period', 'quote': item['raw'][:600]} for item in evidence[:12]]
        context['evidence'].extend({'kind': 'fiscal_label', 'quote': item['quote'][:600]}
                                   for item in declarations if item['end'] == end)
        unique = {}
        for item in context['periods']:
            key = tuple(item.get(key) for key in ('period_start', 'period_end', 'period_type', 'period_months', 'period_weeks', 'fiscal_year_label'))
            unique.setdefault(key, item)
        context['periods'] = list(unique.values())
        resolved.update(published_at=published, report_period_end=end, period_context=context,
                        fiscal_year_label=context['fiscal_year_label'])
        resolved.pop('report_period_start', None)
        if start:
            resolved['report_period_start'] = start
        resolved['period_evidence'] = {'kind': selection_kind if covers else 'source_metadata',
                                      'quote': covers[0]['raw'] if covers else task.get('date_range') or task.get('title')}
        conflicts = []
        cal_annual_start = _month_start(end, 12) if (week_based and report_type == 'ANNUAL' and end) else None

        def _week_cal_start_approx(candidate):
            if not (week_based and candidate and start and end and str(candidate).endswith('-01')):
                return False
            if cal_annual_start and candidate == cal_annual_start:
                return True
            return bool(main.get('period_weeks') and abs((date.fromisoformat(candidate) - date.fromisoformat(start)).days) <= 31)

        if supplied_end and supplied_end != end:
            conflicts.append({'source': 'report_period_end', 'value': supplied_end, 'source_end': end})
        if supplied_start and start and supplied_start != start:
            if not (_week_cal_start_approx(supplied_start) and (not supplied_end or supplied_end == end)):
                conflicts.append({'source': 'report_period_start', 'value': supplied_start, 'source_start': start})
        if hint and (hint[1] != end or (start and hint[0] != start)):
            if not (hint[1] == end and _week_cal_start_approx(hint[0])):
                conflicts.append({'source': 'date_range', 'value': task['date_range'],
                                  'source_start': start, 'source_end': end})
        if conflicts:
            corroborated_body = False
            if published and end and 0 <= (date.fromisoformat(published) - date.fromisoformat(end)).days <= 365:
                if stale_hint_overridden:
                    corroborated_body = True
                elif selection_kind == 'source_cover':
                    stmt_hit = any(
                        sc.get('period_end') == end and sc.get('period_type') == main['period_type']
                        for sc in statement_covers
                    )
                    if stmt_hit:
                        corroborated_body = True
                    elif len(normalized) > 12000:
                        from finance_report_harness.period_evidence import _source_windows
                        _, body_witnessed = _source_windows(source[len(source) // 4:])
                        corroborated_body = any(
                            w.get('period_end') == end and w.get('period_type') == main['period_type']
                            for w in body_witnessed
                        )
            if corroborated_body:
                context['overridden_metadata_conflicts'] = conflicts
                return resolved, None
            context['metadata_conflicts'] = conflicts
            return resolved, 'report_period_conflict'
        return resolved, None
    except (ValueError, TypeError, KeyError, IndexError):
        return resolved, 'report_period_invalid'


def resolve_document_period(task, source):
    """Return a new task and hold reason, including structured period_context."""
    token = _ENHANCED_PERIOD_NORM.set(False)
    try:
        resolved, hold = _resolve_document_period_impl(task, source, _enhanced=False)
    finally:
        _ENHANCED_PERIOD_NORM.reset(token)
    if hold is None:
        return resolved, None
    token = _ENHANCED_PERIOD_NORM.set(True)
    try:
        return _resolve_document_period_impl(task, source, _enhanced=True)
    finally:
        _ENHANCED_PERIOD_NORM.reset(token)


def report_fiscal_period(context):
    if context.get('fiscal_period'):
        return context['fiscal_period']
    kind, months = context.get('report_period_kind'), context.get('report_period_months')
    if kind == 'FY':
        return 'FY'
    if kind == 'YTD':
        return {3: 'Q1', 6: 'H1', 9: '9M', 12: 'FY'}.get(months)
    # Three months alone can be any quarter. Its ordinal needs a stated FY start.
    if (kind == 'Q' and months == 3 and context.get('report_period_start') and
            context.get('report_period_start') == context.get('fiscal_year_start')):
        return 'Q1'
    return None


def sanitize_period_context(context):
    """Strip non-annual fiscal_year_start/end bounds and stale non_calendar basis from cached contexts."""
    if not isinstance(context, dict) or not context:
        return {}
    fy_start, fy_end = context.get('fiscal_year_start'), context.get('fiscal_year_end')
    basis = context.get('fiscal_calendar_basis')
    valid_fy_bounds = False
    if fy_start and fy_end:
        try:
            span_days = (date.fromisoformat(str(fy_end)) - date.fromisoformat(str(fy_start))).days
            valid_fy_bounds = 350 <= span_days <= 375
        except ValueError:
            valid_fy_bounds = False
    needs_sanitize = (bool(fy_start) and not valid_fy_bounds) or (
        basis == 'non_calendar' and not valid_fy_bounds
    )
    if not needs_sanitize:
        return context
    cleaned = {
        **context,
        'fiscal_year_start': None,
        'fiscal_year_end': None,
        'fiscal_calendar_basis': 'week_based' if basis == 'week_based' else 'unknown',
    }
    old_fp = context.get('fiscal_period')
    keep_explicit_fp = old_fp in {'Q2', 'Q3', 'Q4', 'H2'} or (
        old_fp == 'Q1'
        and context.get('report_period_kind') == 'Q'
        and any(
            isinstance(ev, dict) and re.search(r'\bQ1\b|\b1Q\b|第[一1]季度', str(ev.get('quote') or ''), re.I)
            for ev in (context.get('evidence') or [])
        )
    )
    cleaned['fiscal_period'] = old_fp if keep_explicit_fp else None
    cleaned['fiscal_period'] = report_fiscal_period(cleaned)
    return cleaned


def document_fields(context):
    context = sanitize_period_context(context)
    result = {key: context.get(key.replace('report_fiscal_', 'fiscal_')) for key in DOCUMENT_FIELDS}
    result['report_fiscal_period'] = report_fiscal_period(context)
    return result


def prompt_context(context):
    if not context:
        return ''
    return ('\n[Source reporting periods; preserve comparative and quarter/YTD windows separately; '
            'never map H1/Q1 to calendar months without evidence. When known, use the explicit '
            'start/end date range AND duration in each period/time_period/capacity_data key; '
            'do not shorten a fiscal or interim window to a calendar year]\n' +
            json.dumps(context, ensure_ascii=False, sort_keys=True) + '\n')


def context_from(data):
    return sanitize_period_context(
        data.get('period_context') or (data.get('other_info') or {}).get('period_context') or {}
    )


def fact_window(raw, context=None):
    """Resolve a fact independently; do not attach the current FY to comparatives."""
    context = sanitize_period_context(context)
    if any(item.get('period_type') == 'FY' and _exceeds_fiscal_year(item) for item in context.get('periods') or []):
        context = {**context, 'periods': _annual_periods(context['periods'])}
    value = str(raw or '').strip()
    comparison = value.casefold()
    if comparison in {'上期发生额', '上期金额', '上年同期', '上年同期发生额', '上年度', '上期', 'prior period', 'prior year period'}:
        # Only reuse comparative windows actually stated by this source. A
        # subtraction of 365 days is wrong for 52/53-week and non-calendar FYs.
        candidates = [item for item in context.get('periods', [])
                      if item.get('period_end') and item.get('period_start')
                      and item['period_end'] < (context.get('report_period_end') or '')
                      and item.get('period_type') == context.get('report_period_kind')
                      and item.get('period_months') == context.get('report_period_months')
                      and (item.get('period_weeks') == context.get('report_period_weeks') or
                           (item.get('period_type') == 'FY' and item.get('period_weeks') in {52, 53}
                            and context.get('report_period_weeks') in {52, 53}))]
        if comparison in {'上年同期', '上年同期发生额', '上年度', 'prior year period'} or context.get('report_period_kind') == 'FY':
            candidates = [item for item in candidates if 330 <= (
                date.fromisoformat(context['report_period_end']) - date.fromisoformat(item['period_end'])).days <= 400]
        ranges = {(item['period_start'], item['period_end']) for item in candidates}
        if len(ranges) == 1:
            start, end = next(iter(ranges))
            return fact_window(f'{start} to {end}', context)
        return None
    result = window(_normalize_period_text(value), week_based=context.get('fiscal_calendar_basis') == 'week_based')
    result['raw'] = value
    label = fiscal_label(value)
    year_only = re.fullmatch(
        r'(?:FY\s*)?(20\d{2})\s*(?:年度|年(?:度|全年)?|全年)?(?:\s*\(as of period reported[^)]*\))?',
        value, re.I,
    )
    if not label and year_only:
        label = 'FY' + year_only[1]
        result['period_type'] = 'FY'
    zh_q = re.fullmatch(r'(20\d{2})\s*年\s*第?\s*([一二三四1-4])\s*季度', value)
    relative = re.fullmatch(
        r'(?:(?:FY)?\s*(20\d{2}(?:/\d{2,4})?)\s*(?:年)?\s*(H[12]|[12]H|中期(?:报告|報告)?|半年度?(?:报告|報告)?|上半年|下半年|第?[一二三四1-4]季度|Q[1-4])|'
        r'(H[12]|[12]H|Q[1-4])\s*(20\d{2}))',
        value,
        re.I,
    )
    month_span_year = re.fullmatch(
        r'(?:(?P<m>3|6|9|12)\s*M\s*(?P<y>20\d{2})|(?P<y2>20\d{2})\s*(?:年)?\s*(?P<m2>3|6|9|12)\s*M)',
        value,
        re.I,
    )
    if zh_q and context.get('fiscal_calendar_basis') == 'calendar':
        q_idx = '一二三四'.index(zh_q[2]) + 1 if zh_q[2] in '一二三四' else int(zh_q[2])
        q_starts = {1: '01-01', 2: '04-01', 3: '07-01', 4: '10-01'}
        q_ends = {1: '03-31', 2: '06-30', 3: '09-30', 4: '12-31'}
        result.update(period_start=f"{zh_q[1]}-{q_starts[q_idx]}", period_end=f"{zh_q[1]}-{q_ends[q_idx]}",
                      period_type='Q', period_months=3, period_basis='calendar_quarter')
    elif month_span_year:
        months = int(month_span_year['m'] or month_span_year['m2'])
        year = month_span_year['y'] or month_span_year['y2']
        kind = 'FY' if months == 12 else 'Q' if months == 3 else 'YTD'
        ranges = {
            (item['period_start'], item['period_end'])
            for item in context.get('periods', [])
            if item.get('period_months') == months
            and str(item.get('period_end') or '').startswith(year)
            and item.get('period_start')
            and item.get('period_end')
        }
        if (
            not ranges
            and context.get('report_period_months') == months
            and str(context.get('report_period_end') or '').startswith(year)
            and context.get('report_period_start')
        ):
            ranges = {(context['report_period_start'], context['report_period_end'])}
        if len(ranges) != 1:
            return None
        start, end = next(iter(ranges))
        result.update(period_start=start, period_end=end, period_type=kind, period_months=months, period_basis='source_window')
    elif relative:
        year = relative[1] or relative[4]
        raw_tok = (relative[2] or relative[3]).upper()
        token = re.sub(r'报告|報告', '', raw_tok)
        q_match = re.fullmatch(r'第?([一二三四1-4])季度', token)
        if q_match:
            q_char = q_match[1]
            token = 'Q' + (str('一二三四'.index(q_char) + 1) if q_char in '一二三四' else q_char)
        expected_label = fiscal_label('FY' + year)
        half = token in {'H1', '1H', '中期', '半年', '半年度', '上半年'}
        second_half = token in {'H2', '2H', '下半年'}
        kind = 'RANGE' if second_half else ('YTD' if half else 'Q')
        matches = (not second_half and context.get('fiscal_year_label') == expected_label and
                   context.get('report_period_kind') == kind and
                   ((half and context.get('fiscal_period') == 'H1') or token == context.get('fiscal_period')))
        if matches:
            result.update(period_start=context.get('report_period_start'), period_end=context.get('report_period_end'),
                          period_type=kind, period_months=context.get('report_period_months'),
                          period_weeks=context.get('report_period_weeks'), period_basis='document_fiscal_label')
            label = expected_label
        elif (not second_half and '/' not in year and context.get('fiscal_year_label') is None and
              str(context.get('report_period_end') or '').startswith(year) and
              context.get('report_period_kind') == kind and
              ((half and context.get('fiscal_period') == 'H1') or token == context.get('fiscal_period'))):
            result.update(period_start=context.get('report_period_start'), period_end=context.get('report_period_end'),
                          period_type=kind, period_months=context.get('report_period_months'),
                          period_weeks=context.get('report_period_weeks'), period_basis='document_fiscal_label')
        elif ('/' not in year and (
            context.get('fiscal_calendar_basis') == 'calendar' or (
                context.get('report_period_start') == f"{str(context.get('report_period_end') or '')[:4]}-01-01" and
                str(context.get('report_period_end') or '')[5:] in {'03-31', '06-30', '09-30', '12-31'}
            )
        )):
            if half:
                result.update(period_start=f'{year}-01-01', period_end=f'{year}-06-30',
                              period_type='YTD', period_months=6, period_basis='calendar_half')
            elif second_half:
                result.update(period_start=f'{year}-07-01', period_end=f'{year}-12-31',
                              period_type='RANGE', period_months=6, period_basis='calendar_half')
            elif token in {'Q1', 'Q2', 'Q3', 'Q4'}:
                q_starts = {'Q1': '01-01', 'Q2': '04-01', 'Q3': '07-01', 'Q4': '10-01'}
                q_ends = {'Q1': '03-31', 'Q2': '06-30', 'Q3': '09-30', 'Q4': '12-31'}
                result.update(period_start=f'{year}-{q_starts[token]}', period_end=f'{year}-{q_ends[token]}',
                              period_type='Q', period_months=3, period_basis='calendar_quarter')
            else:
                return None
        else:
            return None
    elif value.casefold() in CURRENT:
        result.update(period_start=context.get('report_period_start'), period_end=context.get('report_period_end'),
                      period_type=context.get('report_period_kind'), period_months=context.get('report_period_months'),
                      period_weeks=context.get('report_period_weeks'),
                      period_basis='document_current_period')
        label = context.get('fiscal_year_label')
    elif value.casefold() in CURRENT_POINT and context.get('report_period_end'):
        result.update(period_start=None, period_end=context.get('report_period_end'),
                      period_type='POINT', period_months=None, period_weeks=None,
                      period_basis='document_current_point')
    elif label and not result['period_end'] and label == context.get('fiscal_year_label'):
        result.update(period_start=context.get('fiscal_year_start'), period_end=context.get('fiscal_year_end'),
                      period_type='FY', period_basis='document_fiscal_label')
    if label and not result['period_start'] and not result['period_end']:
        stated = [item for item in context.get('periods', []) if item.get('fiscal_year_label') == label and
                  item.get('period_type') == 'FY' and item.get('period_start') and item.get('period_end')]
        ranges = {(item['period_start'], item['period_end']) for item in stated}
        if len(ranges) == 1:
            start, end = next(iter(ranges))
            result.update(period_start=start, period_end=end, period_type='FY', period_basis='source_fiscal_range')
    if not result['period_end'] and not label:
        return None
    if result['period_end']:
        if result['period_type'] == 'RANGE':
            types = {item['period_type'] for item in context.get('periods', []) if
                     item.get('period_start') == result['period_start'] and item.get('period_end') == result['period_end']
                     and item.get('period_type') not in {'RANGE', 'POINT'}}
            if len(types) == 1:
                result['period_type'] = next(iter(types))
        # Explicit single-quarter / YTD evidence beats the main report window.
        matches = [item for item in context.get('periods', []) if item.get('period_end') == result['period_end']
                   and item.get('period_type') == result['period_type'] and
                   item.get('period_months') == result['period_months'] and
                   item.get('period_weeks') == result.get('period_weeks') and item.get('period_start')]
        starts = {item['period_start'] for item in matches}
        basis = result['period_basis']
        if not result['period_start'] and len(starts) == 1:
            result.update(period_start=next(iter(starts)), period_basis='source_window')
        # An inherited start (report/fiscal-year context) must not stretch an
        # annual fact across years; the explicit raw range was retyped in window().
        if result['period_type'] == 'FY' and _exceeds_fiscal_year(result):
            result.update(period_start=None, period_months=None, period_weeks=None,
                          period_basis=basis if basis != 'source_window' else 'source_end')
    start, end = result['period_start'], result['period_end']
    if start and end:
        a, b = date.fromisoformat(start), date.fromisoformat(end)
        days = (b - a).days + 1
        if context.get('fiscal_calendar_basis') == 'week_based':
            if not result.get('period_weeks') and days % 7 == 0:
                result['period_weeks'] = days // 7
        elif not result['period_months'] and a.day == 1 and b.day == calendar.monthrange(b.year, b.month)[1]:
            result['period_months'] = (b.year - a.year) * 12 + b.month - a.month + 1
    if end and result['period_type'] == 'FY':
        labels = {item['label'] for item in context.get('fiscal_years', []) if item['end'] == end}
        if len(labels) > 1 or (label and labels and label not in labels):
            raise ValueError('conflicting issuer fiscal label')
        if not label:
            label = next(iter(labels), None)
        if not label and end == context.get('fiscal_year_end'):
            label = context.get('fiscal_year_label')
        week_counts = {item['weeks'] for item in context.get('fiscal_years', []) if item['end'] == end and item.get('weeks')}
        if len(week_counts) > 1:
            raise ValueError('conflicting issuer fiscal duration')
        if not start and week_counts:
            result['period_weeks'] = next(iter(week_counts))
            start = (date.fromisoformat(end) - timedelta(days=result['period_weeks'] * 7 - 1)).isoformat()
            result.update(period_start=start, calendar_year_start=int(start[:4]), period_basis='source_fiscal_weeks')
    in_fy = bool(start and end and context.get('fiscal_year_start') and context.get('fiscal_year_end') and
                 context['fiscal_year_start'] <= start <= end <= context['fiscal_year_end'])
    if in_fy and not label:
        label = context.get('fiscal_year_label')
    same_fy = bool(label and label == context.get('fiscal_year_label'))
    full_fy = bool(label and result['period_type'] == 'FY' and start and end)
    result.update(fiscal_year_label=label, fiscal_year_start=context.get('fiscal_year_start') if same_fy else start if full_fy else None,
                  fiscal_year_end=context.get('fiscal_year_end') if same_fy else end if full_fy else None,
                  fiscal_period=context.get('fiscal_period') if same_fy and start == context.get('report_period_start')
                  and end == context.get('report_period_end') else None,
                  calendar_year_start=int(start[:4]) if start else None, calendar_year_end=int(end[:4]) if end else None)
    return {key: result.get(key) for key in FACT_FIELDS}


def fact_key(fields):
    return '|'.join(str(fields.get(key) or '') for key in
                    ('period_start', 'period_end', 'period_type', 'period_months', 'period_weeks', 'fiscal_year_label'))


def annotate_periods(data, context):
    """Persist queryable fact fields in JSON as well as in graph compilation."""
    if isinstance(data, dict):
        raw = data.get('period') or data.get('time_period')
        if isinstance(raw, str) and any(key in data for key in ('value', 'periods', 'data_points')):
            try:
                fields = fact_window(raw, context)
            except ValueError:
                fields = None
            if fields:
                data.update(fields)
        for key, value in list(data.items()):
            if key not in {'period_context', 'other_info'}:
                annotate_periods(value, context)
    elif isinstance(data, list):
        for item in data:
            annotate_periods(item, context)
    return data

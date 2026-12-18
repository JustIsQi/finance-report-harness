import re

import unicodedata

MISSING = frozenset(
    {"", "null", "none", "nan", "无", "不适用", "未知", "未披露", "-", "--", "—"}
)


def text(value):
    if value is None:
        return ""
    result = unicodedata.normalize("NFKC", str(value)).strip()
    result = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", result)
    return "" if result.lower() in MISSING else result


_TRAD_PAIRS = (
    "萬万 億亿 與与 專专 業业 東东 絲丝 兩两 嚴严 喪丧 個个 豐丰 臨临 為为 麗丽 舉举 麼么 義义 烏乌 樂乐 "
    "喬乔 習习 鄉乡 書书 買买 亂乱 乾干 爭争 於于 虧亏 雲云 亞亚 產产 畝亩 親亲 僅仅 從从 倉仓 價价 眾众 "
    "優优 夥伙 會会 偉伟 傳传 傷伤 倫伦 偽伪 體体 傭佣 併并 俠侠 侶侣 偵侦 側侧 僑侨 儂侬 修修 俱俱 債债 "
    "值值 傾倾 假假 諾诺 設设 課课 調调 談谈 論论 請请 諸诸 誠诚 證证 識识 警警 譯译 議议 護护 譽誉 讀读 "
    "變变 讓让 讚赞 國国 團团 實实 開开 發发 資资 際际 電电 氣气 車车 網网 絡络 數数 領领 創创 醫医 藥药 "
    "療疗 環环 節节 機机 械械 製制 農农 貿贸 築筑 裝装 飾饰 飲饮 遊游 廣广 視视 娛娱 訓训 諮咨 詢询 務务 "
    "證证 銀银 險险 託托 貨货 賃赁 擔担 當当 賣卖 進进 運运 輸输 儲储 鐵铁 熱热 風风 氫氢 鋰锂 銅铜 鋁铝 "
    "鋼钢 礦矿 診诊 養养 殖殖 漁渔 紡纺 織织 紙纸 膠胶 輪轮 儀仪 導导 顯显 訊讯 計计 軟软 聯联 據据 動动 "
    "軍军 華华 長长 粵粤 灣湾 區区 門门 慶庆 頭头 陽阳 關关 遠远 遼辽 寧宁 龍龙 蘇苏 廣广 貴贵 陝陕 肅肃 "
    "內内 無无 錫锡 鎮镇 揚扬 鹽盐 遷迁 連连 溫温 興兴 紹绍 麗丽 蕪芜 馬马 黃黄 廈厦 贛赣 撫抚 饒饶 濟济 "
    "島岛 棗枣 莊庄 營营 煙烟 濰潍 濱滨 澤泽 鄭郑 頂顶 鶴鹤 許许 峽峡 駐驻 漢汉 荊荆 岡冈 隨随 懷怀 婁娄 "
    "貢贡 瀘泸 綿绵 樂乐 賓宾 達达 壩坝 涼凉 盤盘 順顺 畢毕 節节 寶宝 雞鸡 蘭兰 隴陇 吳吴 衛卫 魯鲁 齊齐 "
    "瑪玛 瀋沈 錦锦 嶺岭 蘆芦 邊边 爾尔 崗岗 雙双 鴨鸭 綏绥 烏乌 貝贝 彥彦 賀贺 來来 薩萨 則则 權权 屬属 "
    "參参 處处 購购 銷销 採采 勞劳 應应 預预 賬账 壞坏 準准 舊旧 攤摊 減减 損损 匯汇 兌兑 遞递 稅税 負负 "
    "積积 餘余 潤润 總总 費费 財财 淨净 綜综 現现 籌筹 響响 額额 審审 報报 註注 關关 聯联 質质 訴诉 訟讼 "
    "裁裁 諾诺 項项 後后 終终 際际 董董 監监 級级 員员 獨独 轉转 勵励 劃划 執执 構构 障障 職职 組组 戶户 "
    "辦办 廳厅 學学 協协 黨党 賓宾 館馆 場场 鎖锁 廠厂 間间 碼码 橋桥 樑梁 庫库 園园 廈厦 鎮镇 號号 樓楼 層层 "
    "勲勋 勳勋 麥麦 鑄铸 艷艳 鉅钜 穎颖 敘叙 託托 團团 時时 鄰邻 恆恒 鴻鸿 鵬鹏 鷹鹰 駿骏 騰腾 藍蓝 綠绿 "
    "紅红 鐘钟 鍾钟 陳陈 張张 劉刘 楊杨 趙赵 孫孙 謝谢 韓韩 馮冯 鄧邓 蕭萧 蔣蒋 葉叶 閻阎 盧卢 呂吕 韋韦 "
    "鳳凤 鮑鲍 鄒邹 顧顾 龔龚 譚谭 陸陆 賈贾 賴赖 歐欧 凱凯 勝胜 傑杰 輝辉 榮荣 謙谦 謹谨 禮礼 軒轩 銘铭 "
    "鋒锋 銳锐 潔洁 濤涛 瀾澜 臺台 鈦钛 鎂镁 鋅锌 鎳镍 鈷钴 鎢钨 釹钕 鉑铂 鉀钾 鈉钠 鈣钙 鉛铅 鉻铬 錳锰 銻锑"
)

_TRAD_MAP = str.maketrans(
    {
        pair[0]: pair[1]
        for pair in _TRAD_PAIRS.split()
        if len(pair) == 2 and pair[0] != pair[1]
    }
)

_FOOTNOTE_RE = re.compile(
    r"(?:\s*(?:[(\[（](?!(?:19|20)\d{2}[)）])[\d|l\s]{0,6}?\d[\d|l\[\]()（）\s]{0,12}?[\])）|]"
    r"|l\d[\d|l\[\]()]{0,10}[\])|]"
    r"|(?<=[)）\u4e00-\u9fff\s])\d{1,2}[\])）]"
    r"|(?<=公司)\*+|(?<=合伙\))\*+|(?<=合伙）)\*+|†+|‡+))+$"
)


def strip_footnotes(value):
    s = text(value)
    return _FOOTNOTE_RE.sub("", s).strip()


def known_shareholder_kind(row, name):
    raw_name = text(name)
    nature = (
        text(row.get("shareholder_nature")) + " " + text(row.get("related_party_type"))
    ).translate(_TRAD_MAP)
    kind = text(row.get("shareholder_type")).translate(_TRAD_MAP)
    rel = text(row.get("relationship")).translate(_TRAD_MAP)
    note = text(row.get("concerted_action_note")).translate(_TRAD_MAP)
    scope = text(row.get("business_scope")).translate(_TRAD_MAP)
    content = text(row.get("transaction_content")).translate(_TRAD_MAP)

    stripped = strip_footnotes(raw_name)
    no_paren = re.sub(r"\s*(?:[（(][^（）()]*[)）])+$", "", stripped).strip()
    zh_stripped = stripped.translate(_TRAD_MAP)
    zh_no_paren = no_paren.translate(_TRAD_MAP)

    is_corp_name = bool(
        re.search(
            r"公司|企业|集团|控股|股份|法团|合伙|银行|支行|分行|信用社|合作社|联社|联合会|协会|学会|商会|基金会|委员会|工会|党校|"
            r"大学|学院|学校|医院|门诊部|防治院|设计院|研究院|研究所|事务所|管理局|财政厅|财政局|国资委|人民政府|"
            r"电视台|广播电视台|报社|出版社|招待所|大酒店|酒店|宾馆|经营部|业务部|服务部|营业部|清算组|总队|"
            r"水厂|电厂|气厂|总厂|分厂|工厂|农场|林场|牧场|盐场|矿山|煤矿|金矿|铜矿|铁矿|水电站|变电站|加油站|加气站|"
            r"产业园|科技园|创业园|工业园|物流园|软件园|开发区|合作区|专卖店|免税店|超市|商场|百货|俱乐部|"
            r"投资中心|管理中心|服务中心|发展中心|研究中心|交易中心|结算中心|储备中心|基金|计划|组合|专户|账户|"
            r"\b(?:Ltd|Ltda|Lda|Limited|LLC|Inc|Incorporated|Corp|Corporation|Company|Group|Holdings|Fund|Trust|Foundation|"
            r"Bank|University|Institute|Center|Centre|Ventures|Partners|Partnership|Capital|Management|Investments|"
            r"Technologies|Technology|Biosciences|Biologics|Pharmaceuticals|Therapeutics|Enterprises|International|"
            r"Global|Services|Solutions|GmbH|PLC|LLP|SpA|Sarl|SRL|DMCC|Pte|Pty|Tbk)\b|"
            r"(?:^|[\s,.)\]/])(?:Co\.|L\.P\.|L\.L\.C\.|L\.L\.P\.|S\.A\.|B\.V\.|N\.V\.)",
            zh_stripped,
            re.I,
        )
        or (
            len(zh_no_paren) >= 5
            and zh_no_paren.endswith(("厂", "中心", "研究院", "设计院"))
        )
    )

    if not is_corp_name:
        if re.search(
            r"[(（]自然人[)）]|关联自然人|(?:^|\s)(?:自然人|个人)(?:\s|$)|配偶权益|\bIndividual\b",
            nature + " " + kind + " " + rel,
            re.I,
        ):
            return "Person"
        if "自然人" in nature + kind and not re.search(
            r"非自然人|企业|公司|法人", nature + kind
        ):
            return "Person"
        if re.search(r"(?:先生|女士|小姐|夫妇|夫妻)$", zh_no_paren):
            return "Person"
        if re.match(r"^(?:Mr|Ms|Mrs|Miss|Dr|Prof)\.?\s+[A-Z]", no_paren) or re.search(
            r",\s*(?:M\.?D\.?|Ph\.?D\.?|Jr\.?|Sr\.?|Esq\.?)$", no_paren, re.I
        ):
            return "Person"
        if re.fullmatch(
            r"(?:本公司|公司|本集团)?(?:董事长|副董事长|董事|独立董事|执行董事|非执行董事|监事|监事会主席|总经理|副总经理|总裁|副总裁|财务总监|董事会秘书|关键管理人员|高级管理人员|高管|核心技术人员|法定代表人|原董事|前董事|离任董事|一名董事)"
            r"(?:(?:之|的|及)?(?:配偶|子女|父亲|母亲|父母|兄弟|姐妹|亲属|家庭成员|近亲属|一致行动人))*|"
            r"(?:本公司|公司|本集团)?(?:实际控制人|控股股东)(?:(?:之|的|及)(?:配偶|子女|父亲|母亲|父母|兄弟|姐妹|亲属|家庭成员|近亲属))+",
            rel,
        ):
            return "Person"
        if re.fullmatch(r"[\u4e00-\u9fff]{2,4}", zh_no_paren) and re.fullmatch(
            r"(?:本公司|公司|本集团)?实际控制人(?:(?:之|的|及)?一致行动人)?", rel
        ):
            return "Person"
        if re.search(
            r"^(?:Spouse|Child|Children|Father|Mother|Brother|Sister|Close family member)\s+of\b|"
            r"\b(?:Chief Executive Officer|Chief Financial Officer|Chief Operating Officer|Chairman of the Board|Executive Director|Independent Non-executive Director|Non-executive Director|Eligible Director|member of the Board of Directors|director and chief executive officer|one of .* directors)\b|"
            r"provided guarantees with their personal property",
            rel + " " + note + " " + content,
            re.I,
        ) and not re.search(
            r"\b(?:entity|company|corporation|enterprise|partnership|controlled by|ultimately controlled)\b",
            rel,
            re.I,
        ):
            return "Person"
        if re.fullmatch(r"[\u4e00-\u9fff]{2,4}", zh_no_paren) and re.search(
            r"(?:父子|母子|父女|母女|夫妻|配偶|兄弟|姐妹|姐弟|兄妹|叔侄|甥舅|一致行动人及夫妻|亲属)关系|辞去(?:公司)?(?:董事|监事|.*总经理|总裁|高管)|为公司(?:实际控制人|董事长|董事|监事|高级管理人员|高管)",
            rel + " " + note,
        ):
            return "Person"

    if kind in {
        "投资基金",
        "机构投资者",
        "法人",
        "国有法人",
        "境内非国有法人",
        "境外法人",
    }:
        return "Company"
    if re.search(
        r"法人|企业|公司|受控(?:制)?法团(?:的)?权益|^法团$|受托人|\bTrustee\b|^国家$|^国有$|地方国有|其他关联法人|同受.*控制",
        nature + " " + kind,
        re.I,
    ):
        return "Company"
    if scope and not re.fullmatch(
        r"(?:个人|自然人|无|不适用|未披露|未知|none|n/?a|null|[-—/]+)", scope, re.I
    ):
        return "Company"
    if re.search(
        r"(?:公司|企业|集团|合伙企业|有限合伙|持股平台|委员会|基金会|中心|银行|研究院|研究所|设计院|医院|大学|学院|事务所)$|"
        r"\b(?:subsidiary|subsidiaries|joint venture|associate(?:d)?(?: company)?|affiliated?(?: company)?|related company|parent company|holding company|fellow subsidiary|investee|partnership|limited partnership|co-investment fund|post-employment benefit plan|controlled trust|an entity|a company|an enterprise|an investee)\b|"
        r"(?:同受|受同一).*(?:控制|重大影响)|(?:联营|合营|参股|全资附属|非全资附属|控股子|全资子|下属子)(?:公司|企业)|"
        r"由.*(?:控制的实体|拥有大多数股权)|"
        r"^(?:母公司|关联法人|其他关联法人)$",
        rel,
        re.I,
    ):
        return "Company"
    if content and re.search(
        rf"(?:全资|控股|下属|参股)?子公司\s*{re.escape(zh_no_paren)}", content, re.I
    ):
        return "Company"
    if note and re.search(
        rf"{re.escape(zh_no_paren)}(?:为|系|是).*(?:企业|公司|合伙|平台|基金|中心|机构)|"
        rf"(?:担任|为|系|作为)[^。；;]*?{re.escape(zh_no_paren)}[^。；;]*?(?:的|之)?(?:唯一)?(?:普通合伙人|执行事务合伙人|有限合伙人|基金管理人|管理人)|"
        rf"{re.escape(zh_no_paren)}由.*(?:全资拥有|控股|控制|持有)|员工持股平台|非盈利机构|非营利机构",
        note,
    ):
        return "Company"
    if (
        note
        and re.search(r"Beneficial owner|实益拥有人|实益权益", nature, re.I)
        and re.search(
            r"(?:担任|作为).{2,20}的(?:唯一)?(?:执行事务合伙人|普通合伙人)", note
        )
    ):
        return "Company"
    if re.search(
        r"有限公司|股份公司|合伙企业|有限合伙|集团公司|个体工商户|受托人|\b(?:Ltd|Limited|Inc|Corp|LLC|PLC|GmbH)\b",
        zh_stripped,
        re.I,
    ):
        return "Company"
    if re.search(
        r"(?:及其|及同受).*(?:关联方|下属企业|关联企业|控制的企业|控制的.*企业|所属单位|相关方|附属公司|子公司)|\band its (?:subsidiaries|affiliates)\b",
        zh_stripped,
        re.I,
    ):
        return "Company"
    if re.search(
        r"[-－—]自有资金$|(?:回购|破产.*|客户信用交易担保|约定购回.*|融资融券.*)?(?:专用)?证券账户$|专用账户$|专户$|"
        r"(?:集合|单一)?资金信托(?:计划)?$|信托计划$|持股计划$|(?:社保基金|养老保险基金|企业年金|职业年金|基本养老).*?组合|"
        r"(?:公司|银行)[-－—].*(?:客户资金|专户|分红|汇入)$|"
        r"(?:人寿|财产|养老|健康)?保险(?:股份|有限)?(?:责任)?公司[-－—]|(?:基金|证券|期货|信托|资产管理|投资管理).*(?:公司|有限)[-－—]",
        zh_no_paren,
    ):
        return "Company"
    if (
        re.search(
            r"(?:公司|集团|控股|股份|法团|银行|支行|分行|信用社|合作社|联社|联合社|联合会|协会|学会|商会|基金会|委员会|工会|党校|"
            r"大学|学院|学校|医院|门诊部|防治院|设计院|研究院|研究所|管理局|财政厅|财政局|国资委|人民政府|"
            r"电视台|广播电视台|报社|出版社|招待所|大酒店|酒店|宾馆|经营部|业务部|服务部|营业部|清算组|事务所|总队|"
            r"水厂|电厂|气厂|采气.*厂|总厂|分厂|工厂|农场|林场|牧场|盐场|矿山|煤矿|金矿|铜矿|铁矿|水电站|变电站|加油站|加气站|"
            r"产业园|科技园|创业园|工业园|物流园|软件园|免税店|专卖店|超市|商场|百货|俱乐部|合作区|开发区|"
            r"有限合伙|合伙企业|投资中心|基金|资产管理计划)$",
            zh_no_paren,
        )
        or (len(zh_no_paren) >= 4 and zh_no_paren.endswith(("厂", "中心")))
        or (
            len(zh_no_paren) >= 5
            and re.search(
                r"(?:电站|粮库|水库|油库|港口|码头|机场|铁路|高速|高速公路|大桥|大厦|广场|园区)$",
                zh_no_paren,
            )
        )
    ):
        return "Company"
    if re.search(
        r"(?:\b|[a-z0-9]&?)(?:Ltd\.?|Limited\.?|Corporation|Company|Group|Holdings?|Bank|Capital|International|"
        r"Global|Technologies|Technology|Biosciences?|Biologics?|Biotech|Pharmaceuticals?|Therapeutics?|"
        r"Semiconductor|Microelectronics?|Telecom|Enterprises?|Ventures?)$|"
        r"(?:^|[\s,.)\]/])(?:Ltda\.?|Lda\.?|LLC|L\.L\.C\.?|Inc\.?|Incorporated|Corp\.?|Co\.|Fund|Funds|Trust|"
        r"Foundation|University|Institute|Laboratory|Center|Centre|District|Association|Society|Committee|"
        r"National\s+Association|N\.A\.|Joint\s+Venture|Partners?|Partnership|Management|Investments?|Investor|Investors|"
        r"Diagnostics?|Medical|Healthcare|Systems?|Networks?|Communications?|Electronics?|"
        r"Electric(?:\s+Power)?|Energy|Solar|Lithium|Resources?|Minerals?|Mining|Materials?|Chemicals?|Metals?|"
        r"Logistics|Transport|Transportation|Shipping|Airlines?|Airways|Aviation|Properties|Property|Realty|"
        r"Acquisition|Acquisitions|Farms?|Foods?|Media|Entertainment|Services?|Solutions?|Consulting|"
        r"Engineering|Construction|Manufacturing|Industries|Industrial|Platform|"
        r"GmbH|PLC\.?|L\.P\.?|L\.L\.P\.?|LLP|S\.A\.(?:\s+de\s+C\.?V\.?)?|S\.A\.B\.(?:\s+de\s+C\.?V\.?)?|"
        r"S\s+A|S\.A\.M\.?|S\.p\.A\.?|Sdn\.?\s+Bhd\.?|Berhad|Bhd\.?|Sarl|S\.R\.L\.?|B\.V\.|N\.V\.|"
        r"K\.K\.?|Kabushiki\s+Kaisha|A/S|Oyj|ASA|s\.r\.o\.?|d\.o\.o\.?|e\.s\.a\.?|j\.s\.a\.?|GbR|OHG|e\.V\.?|"
        r"DMCC|SAECA|O\.P\.C\.?|PJSC|OJSC|CJSC|ZAO|PAO|Pte\.?|Pty\.?|Tbk\.?)$|"
        r"^(?:PT|CV)\s+|^(?:Gruppo|State\s+of|Government\s+of|Ministry\s+of|Department\s+of|Bank\s+of|University\s+of)\s+|"
        r"^\(株\)|\(株\)$|株式会社|有限会社|合同会社|合資会社",
        no_paren,
        re.I,
    ):
        return "Company"
    if re.search(
        r"(?:^|[\s,.)\]/])(?:LP|AG|SE|SAS|SA|BV|NV|AB|AS|OY|Oy|KG|JSC|TOO|OOO)$|"
        r"^(?:TOO|OOO|JSC|PJSC|OJSC|CJSC)\s+[A-Z]",
        no_paren,
    ):
        return "Company"
    return None

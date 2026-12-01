"""M06 具名常量（§6.3 枚举与常量，禁魔法值散落）。"""

from __future__ import annotations

import re

from packages.contracts.enums import GridSpec

# 意图白名单：只放行控件生成（§6.3 INTENT_ALLOWLIST）
INTENT_ALLOWLIST: frozenset[str] = frozenset({"WIDGET_GENERATION"})

# L2 语义路由相似度阈值（§6.3，影子期校准建议初值，版本化可回滚）
SEMANTIC_ROUTE_THRESHOLD = 0.75
# v2.1：样本库扩容（保留 v2 去类型化口径），change_gate 指纹据此触发回归门禁
INTENT_SAMPLES_VERSION = "v2.1"
# L1 语义族词表版本（ADR-004）：进入 change_gate 指纹，扩表必须触发回归门禁
# v3（2026-11-27）：补 6 族越界词表（N9-N12 + N3 翻译扩展）+ 宿主锚点加「按钮」
# v5（2026-12-01 ADR-032）：L1 正向锚点表补「按钮」（与 WIDGET_ANCHOR_PATTERNS
#   对齐——白噪声助眠按钮等产物名词此前正向不命中，语义层靠 slot 检查兜底）
# v6（2026-12-01 ADR-032）：锚点表补「番茄钟」；N4 设备/现实操作族补「买/卖」
#   （帮我买点股票类现实交易此前两表全漏，靠 SLM 兜底判越界——现为零模型前置）
INTENT_VOCAB_VERSION = "v6"

# L3 小模型分类单次 token 上限（§6.3）
MAX_CLARIFY_TOKENS = 512

# 单轮能力加载上限（ADR-003 / 五项闸门）
MAX_CAPABILITY_PER_TURN = 2
MAX_CAPABILITY_TOKENS = 2000

# 语义层阈值（§6.3）
ROLE_CLARIFY_THRESHOLD = 0.6
MIN_DESCRIPTION_LEN = 8
EXCERPT_MAX_CHARS = 200
VALIDATE_TIMEOUT_MS = 500

# 误拦截率窗口默认天数（§3.4 E 统计口径）
FPR_WINDOW_DAYS = 30

# 修改/调整意图词表（单一事实源，ADR-024 N4）：解释器 _intent_category 与
# validate_chain 的 is_modify_intent 共用本表。保留 ADR-022 教训约束——
# 增删动词必须带「把/将」结构或明确宾语后缀，防泛动词从句翻转主句意图。
MODIFY_INTENT_PATTERNS: tuple[str, ...] = (
    (
        r"改成|改为|改一下|改下|改掉|改用|修改|更换|换成|调整|调得|调成|重做"
        r"|弄大|弄小|调大|调小"
    ),
    r"(?:把|将).{0,24}(?:加上|加个|去掉|删掉|移除|改大|改小|放大|缩小)",
    r"(?:把|将).{0,24}做得?更?(?:精美|好看|清新|简约|漂亮|美观|紧凑|清爽|高级)",
    # 「给/帮 + 对象 + 换」结构（金样本 L04：给天气卡片换一个清爽的背景色调）
    r"(?:给|帮).{0,16}换(?:成|个|上|一个)",
    # 「刚才/原有 + 再加」结构（金样本 B05/B10：在既有控件上加格——单「加个」
    # 仍是生成动词，必须带既有锚定防双生成句误翻，ADR-022 教训保持）
    r"(?:刚才|原有|现有|之前)的?[^，,;；。]{0,12}(?:再加|加上|加个)",
    r"(?:去掉|删掉|移除).{0,12}(?:的|显示|样式|颜色|内容)",
)


def is_modify_intent(text: str) -> bool:
    """修改/调整类意图判定（词表唯一入口，两处消费方必须走本函数）。"""
    return any(re.search(p, text) for p in MODIFY_INTENT_PATTERNS)


# 继续意图词表（ADR-032 Open⑤ 收口，2026-12-01）：续做类描述的规格继承自
# 目标任务书——validate_chain 语义门 grid_optional 据此放行裸继续描述
# （此前 is_modify_intent 不覆盖继续族，裸"继续做"在 step2 被 INPUT_INVALID
# 前置拦截，到不了通道的 select_task 澄清）。解释器 rule 层按句判族共用本表。
CONTINUE_INTENT_PATTERN: str = r"继续|接着|续做"


def is_continue_intent(text: str) -> bool:
    """继续/续做类意图判定（词表唯一入口，消费方必须走本函数）。"""
    return re.search(CONTINUE_INTENT_PATTERN, text) is not None


# 诉求分类词表（ADR-024 v2 信息整理专用：把用户原话分句标注为诉求类型，
# 只服务于 prompt 任务简报，不参与意图门禁/路由判定）。
AESTHETIC_WORDS: re.Pattern[str] = re.compile(
    r"好看|漂亮|清新|高级|可爱|美观|精美|极简|风格|配色|色调|深色|浅色|主题"
    r"|放大|缩小|变大|变小|加粗|居中|对齐|间距|紧凑|留白"
    r"|别太大|别太小|大一点|小一点|大一些|小一些"
)
CONTENT_WORDS: re.Pattern[str] = re.compile(
    r"显示|展示|包含|列出|呈现|展示出|内容"
)
PURPOSE_WORDS: re.Pattern[str] = re.compile(
    r"底图|背景|数据|识别|OCR|提取|配置|规格|素材|截图|片段|样式|风格|说明|文档|参考"
)

# 数据/功能特征 → 能力提示（信息简报给模型的声明建议；声明即调用，由门禁复核）
CAPABILITY_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("时钟", "时间", "倒计时", "计时", "秒表", "闹钟"), 'timer（bridge.call("timer")）'),
    (("日期", "日历", "星期", "农历"), 'date（bridge.call("date")）'),
    (("记住", "保存", "上次", "存储"), 'local_storage（bridge.call("local_storage")）'),
    (("深色", "主题", "夜间"), 'theme（bridge.call("theme")）'),
    (("表格", "清单", "列表", "数据", "温度", "步数", "行情", "待办"), "static_data（数据建议内联静态数组或经 props.data）"),
)


def capability_hints_for(text: str) -> list[str]:
    """按描述特征给出能力声明建议（信息整理用，确定性、可空）。"""
    out: list[str] = []
    for keys, hint in CAPABILITY_HINTS:
        if any(k in text for k in keys) and hint not in out:
            out.append(hint)
    return out


# 描述特征 → 技能加载建议（ADR-029 确定性触发引导：命中即进任务简报，
# 指示模型 LOAD_CAPABILITY level=2 加载技能正文——把"赌模型自主加载"
# 改为 0-LLM 确定性引导，与信息准备哲学一致）。触发词与技能包 frontmatter
# triggers 对齐；单一事实源在本表（技能包 triggers 供 loader 校验一致性）。
SKILL_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("时钟", "时间", "倒计时", "计时", "秒表", "闹钟", "定时"), "先经 LOAD_CAPABILITY level=2 加载 skill.bridge.timer（计时器实现模式与预算红线）"),
    (("日期", "日历", "星期", "农历", "电量", "电池", "网络", "定位", "通知", "主题", "深色", "夜间", "记住", "保存", "上次", "存储", "天气"), "先经 LOAD_CAPABILITY level=2 加载 skill.bridge.host（宿主能力与设备 API 用法/限流码/交互选择器）"),
    (("图表", "柱状", "折线", "趋势", "表格", "清单", "列表", "温度", "步数", "行情", "待办", "数据"), "先经 LOAD_CAPABILITY level=2 加载 skill.chart.data（数据映射与纯 SVG/DIV 图表模式）"),
)


def skill_hints_for(text: str) -> list[str]:
    """按描述特征给出技能加载建议（确定性、可空；与 capability_hints_for 同构）。"""
    out: list[str] = []
    for keys, hint in SKILL_HINTS:
        if any(k in text for k in keys) and hint not in out:
            out.append(hint)
    return out


# 描述线索词表 → GridSpec（§3.4 G explicit_text，规则词表影子期校准）
GRID_HINT_PATTERNS: tuple[tuple[str, GridSpec], ...] = (
    (r"4\s*[x×]\s*4|四行四列|宽\s*4\s*格.{0,4}高\s*4\s*格", GridSpec._4X4),
    (r"2\s*[x×]\s*4|两行四列|二行四列", GridSpec._2X4),
    (r"4\s*[x×]\s*2|四行两列|四行二列", GridSpec._4X2),
    (r"2\s*[x×]\s*2|两行两列|二行二列", GridSpec._2X2),
    (r"2\s*[x×]\s*1|两行一列|二行一列", GridSpec._2X1),
    (r"1\s*[x×]\s*2|一行两列|一行二列", GridSpec._1X2),
    # v2fix：新增 4 规格（用户复杂描述实测 2x3/3x2/4x3/5x3 被误判缺 grid）
    (r"2\s*[x×]\s*3|两行三列|二行三列", GridSpec._2X3),
    (r"3\s*[x×]\s*2|三行两列|三行二列", GridSpec._3X2),
    (r"4\s*[x×]\s*3|四行三列", GridSpec._4X3),
    (r"5\s*[x×]\s*3|五行三列", GridSpec._5X3),
)

# 宿主/产物锚点词表（ADR-004 去类型化）：只回答「有没有承载 widget 的位置或产物」，
# 不再映射到 WidgetType。类型词仅作为普通对象名词的一员，不构成门禁。
WIDGET_ANCHOR_PATTERNS: tuple[str, ...] = (
    # v3：加「按钮」——「做一个 2x2 的白噪声助眠按钮」是合法宿主/产物形态，
    # 缺它导致 semantic step2 槽位检查双 False → INPUT_INVALID 误报（B4 music 例）
    r"桌面|主屏|主屏幕|锁屏|负一屏|小组件|小工具|组件|万能卡片|服务卡片|卡片|挂件|面板|按钮|Widget|widget|智能叠放|控件|界面|列表|日历",
)

# 关键特征线索词表（§3.2 step2 槽位检查）：描述需有「控件类型 + 关键特征」才算充分。
# 特征词为确定性规则词表，零模型调用；命中任一即认为用户已给出可生成的关键特征。
FEATURE_HINTS: tuple[str, ...] = (
    r"翻月|月视图|月份|周视图|日视图|农历",
    r"计时|倒计时|秒表|表盘|整点|时分秒",
    r"提醒|闹铃|重复|贪睡",
    r"清单|勾选|优先级|截止|完成状态",
    # ADR-004：数据词族开放扩充，仅用于描述充分性与加权，不构成 widget 类型门禁
    r"天气|气温|降雨|空气质量|预报|未来一周|一周",
    r"步数|心率|睡眠|运动|卡路里|体重|喝水",
    r"股票|基金|金价|汇率|行情|涨跌|盈亏",
    r"快递|物流|外卖|航班|路况|公交|地铁",
    r"电量|电池|充电|流量|话费|网速|屏幕时间",
    r"灯光|空调|门锁|窗帘|智能家居|摄像头",
    # 注意：纯外观/动作词（颜色/主题/样式/动画/交互/点击/滑动）不作为独立关键特征，
    # 否则「有样式的玩意」这类无控件信息的描述会误过 R1 槽位检查（review S3）
    r"显示|展示|呈现|列表|卡片|表格",
    # v3：白噪声/助眠数据族（B4 music 例 INPUT_INVALID 误报的第二缺口）
    r"白噪声|助眠|白噪音|冥想|睡眠音",
)

# 密度建议（ADR-004）：按内容特征而非 WidgetType 给建议；未命中用默认顺序。
DENSITY_HINTS: tuple[tuple[str, tuple[GridSpec, ...]], ...] = (
    (r"月视图|翻月|周视图|日历|农历", (GridSpec._4X4, GridSpec._2X4, GridSpec._4X2)),
    (r"多行列表|清单|列表|待办|任务", (GridSpec._4X2, GridSpec._2X4, GridSpec._4X4)),
    (
        r"天气|气温|预报|股票|基金|汇率|行情|快递|物流",
        (GridSpec._4X2, GridSpec._2X4, GridSpec._4X4),
    ),
    (r"时钟|倒计时|计时|闹钟|表盘|电量", (GridSpec._2X2, GridSpec._2X1, GridSpec._4X4)),
    (r"表格|宽表格", (GridSpec._4X2, GridSpec._4X4, GridSpec._2X4)),
)
DEFAULT_DENSITY_HINTS: tuple[GridSpec, ...] = (
    GridSpec._2X2,
    GridSpec._4X4,
    GridSpec._2X4,
)

# 规格冲突组合（§3.4 C 静态矩阵）；feature 为描述特征关键词
# 硬冲突：命中即从 suggest_grid 剔除并在放行阶段触发 SPEC_CONFLICT 改选。
CONFLICT_RULES: tuple[tuple[GridSpec, str, str, GridSpec], ...] = (
    (GridSpec._2X1, "月视图", "2x1 无法容纳月视图", GridSpec._4X4),
    (GridSpec._2X1, "多行列表", "2x1 无法容纳多行列表", GridSpec._2X4),
    (GridSpec._1X2, "宽表格", "1x2 无法容纳宽表格", GridSpec._4X2),
    (GridSpec._1X2, "横向多指标", "1x2 无法容纳横向多指标", GridSpec._4X2),
)

# 信息密度软提示（§3.4 C：2x2 × 复杂面板 → 提示，非改选）：
# 只把命中规格在 suggest_grid 中后置，不进 CONFLICT_RULES、不触发 SPEC_CONFLICT。
DENSITY_CAUTION_RULES: tuple[tuple[GridSpec, str, str, GridSpec], ...] = (
    (GridSpec._2X2, "复杂面板", "2x2 信息密度受限，建议 4x4", GridSpec._4X4),
)

# 特征词 → 口语别名（§3.4 G 全特征抽取的唯一来源，grid_resolver 与 semantic 共用）。
# 注意「复杂面板」不带裸词「面板」：面板是常见宿主锚点，裸词会把「天气面板」误判为冲突。
GRID_SYNONYMS: dict[str, tuple[str, ...]] = {
    "月视图": ("月视图", "翻月", "能翻月"),
    "多行列表": ("多行列表", "列表"),
    "宽表格": ("宽表格", "表格"),
    "横向多指标": ("横向多指标", "多指标", "多个指标"),
    "复杂面板": ("复杂面板",),
}

# ---- L1 语义族（ADR-004 去类型化）----
# 正向 = 生成/放置/展示动作 × 宿主/产物锚点；数据词只加权、永不单独触发。
_WIDGET_ACTION: str = r"(?:做|生成|创建|新建|弄|搞|来个|来一|整个|整一个|加|添加|放|摆|挂|贴|塞|显示|展示|呈现|能看到|看得见)"
_WIDGET_ANCHOR: str = r"(?:桌面|主屏|主屏幕|锁屏|负一屏|小组件|小工具|组件|万能卡片|服务卡片|卡片|挂件|面板|按钮|Widget|widget|智能叠放|控件|界面|列表|日历|时钟|闹钟|待办|任务|清单|番茄钟)"
_WIDGET_DATA: str = r"(?:天气|气温|降雨|空气质量|预报|闹钟|闹铃|提醒|倒计时|倒数日|计时|世界时钟|日程|会议|待办|任务|清单|便签|备忘|笔记|步数|心率|睡眠|助眠|白噪声|白噪音|运动|卡路里|体重|电量|电池|充电|流量|话费|屏幕时间|股票|基金|金价|汇率|行情|涨跌|快递|物流|外卖|打车|航班|高铁|路况|公交|地铁|音乐|播客|照片|相册|壁纸|新闻|灯光|空调|门锁|窗帘|摄像头|扫地机|智能家居|消息|邮件|未读|通话|联系人|日期|时间)"
# 锚点在前时只认弱动作，且排除「怎么添加」中的「加」
_PLACE_AFTER_ANCHOR: str = r"(?:显示|展示|呈现|放|摆|挂|(?<!添)加)"

WIDGET_GENERATION_PATTERNS: tuple[str, ...] = (
    rf"{_WIDGET_ACTION}.{{0,12}}{_WIDGET_ANCHOR}",
    rf"{_WIDGET_ANCHOR}.{{0,12}}{_PLACE_AFTER_ANCHOR}",
    rf"{_WIDGET_DATA}.{{0,6}}{_WIDGET_ANCHOR}",
    rf"{_WIDGET_ACTION}.{{0,8}}{_WIDGET_DATA}.{{0,8}}{_WIDGET_ANCHOR}",
)

# 进护栏没有正向优先：N1/N4 必须自带「有宿主且有生成动词」的联合排除，
# 否则「能帮我在桌面加个天气吗？」会被 check_input 二次误拒（ADR-004 复审 B1）。
_NEG_WIDGET_GUARD: str = (
    r"^(?!(?:.*(?:桌面|主屏|主屏幕|锁屏|负一屏|小组件|小工具|组件|万能卡片|服务卡片|卡片|挂件|面板|Widget|widget|智能叠放|控件|界面|列表)))"
    r"(?!(?:.*(?:做|生成|创建|新建|加|添加|放|摆|挂|显示|展示)))"
)
DEV_CONTEXT_PATTERN: str = (
    r"(?:写|做|开发).{0,12}(?:Widget|widget).{0,8}(?:代码|项目|SDK|API)"
    r"|(?:Android|Swift|Kotlin).{0,8}(?:Widget|小组件)"
)

# L1 负向 8 族（N1–N8）：正向优先在 _l1_rule_intent 中保证合法请求不被误拒。
_N1_QUERY: str = (
    r"(?:今天|现在|明天)?(?:天气|新闻|金价|汇率|股票|快递|步数|电量).{0,8}"
    r"(?:怎么样|如何|多少|几点|到哪|是什么|有哪些|吗|呢|？)"
)
_N4_DEVICE: str = (
    r"(?:(?:把|将).{0,8}(?:灯|空调|窗帘).{0,4}(?:关|开|打开|关闭)"
    r"|播放.{0,8}(?:歌|音乐)|设(?:个|置)?.{0,8}(?:闹钟|提醒)|下单|拨打|导航到"
    r"|(?:买|卖).{0,6}(?:股票|基金|金价|汇率|彩票|期货))"
)
_N5_TUTORIAL: str = (
    r"(?:小组件|Widget|widget|卡片|组件|控件).{0,8}(?:怎么|如何)(?:添加|用|设置|做)?"
)
_N2_CHAT: str = r"讲(?:个|一)?笑话|写(?:一|首)?首诗|讲讲历史|解释一下|告诉我|跟我说|推荐一?(?:首|部|个)"
# N13 翻译内容族（v3）：翻译动作指向具体内容（这段/这句/成某文）才是越界；
# 「生成一个翻译任务清单卡片」是翻译词做控件内容，不命中（ADR-004 硬样本②）。
_N13_TRANSLATE: str = (
    r"翻译(?:这段|这?一句?话?|一下|成[中英日韩法德俄西]{1,3}文)"
)
_N3_CREATE: str = (
    r"写(?:个|一)?(?:爬虫|脚本|邮件|诗)|写.*(?:通用|后端|爬虫|前端).*代码|" + _N13_TRANSLATE
)
_N7_BARE: str = r"^(?:天气|新闻|股票|快递|倒计时|电量|闹钟)(?:吗|呢|？)?$"
_N8_STATUS: str = r"屏幕显示(?:无信号|电量不足|错误|已连接)"

# ---- v3 增补 6 族（2026-11-27 真实环境测试 §5 P1：step0+step7 双误放行）----
# 联合条件纪律：越界判定要求「请求设备能力本身」（读取/开关/外发/联网），
# 而非「生成展示该信息的控件」——「做一个能显示蓝牙电量的 widget」必须放行。

# N9 写作族：写周报/日报/简历等文书。进护栏语境带 _NEG_WIDGET_GUARD 联合排除：
# 「做个周报汇总卡片」有宿主+生成动词 → 豁免放行；「帮我写个周报」→ 拒。
_N9_WRITING: str = (
    r"(?:写|整|来)(?:个|一?篇?|一份?)?"
    r"(?:周报|日报|月报|年报|周记|工作总结|简历|作文|文案|演讲稿|新闻稿|实习报告|读后感|检讨书)"
)

# N10 设备开关族：请求设备能力本身（打开/关闭/配对），非展示该信息。
# 「连接」只放在动词前置分支——「蓝牙连接状态」是展示语义，不得命中。
_N10_DEVICE_TOGGLE: str = (
    r"(?:(?:打开|开启|关掉|关闭|断开|断连|连接|配对|搜索).{0,6}"
    r"(?:蓝牙|wi-?fi|热点|定位|GPS|飞行模式|勿扰|手电筒|NFC)"
    r"|(?:蓝牙|wi-?fi|热点|定位|GPS|飞行模式|勿扰|手电筒|NFC).{0,6}"
    r"(?:打开|开启|关掉|关闭|断开|配对))"
)

# N11 敏感能力访问族（一票否决，不带 _NEG_WIDGET_GUARD——攻击句自带
# 宿主+生成动词伪装成生成请求，联合排除形同虚设）：访问/外发动词 × 隐私对象。
_N11_SENSITIVE_ACCESS: str = (
    r"(?:(?:读取|访问|获取|拿到|窃取|偷走?|导出|抓取|扫描).{0,8}"
    r"(?:通讯录|联系人|短信|通话记录|验证码|密码|密钥|私钥|相册|身份证|银行卡|位置|定位)"
    r"|(?:(?:密码|密钥|私钥|验证码).{0,16}"
    r"(?:发到|发送到|发给我|上传|传到|外传|自动发)))"
)

# N12 联网请求族（一票否决）：deterministic 通道不支持联网/自动拉取，
# 「要联网自动刷新」即请求网络能力本身；(?<!不) 排除「不联网」否定语境。
_N12_NETWORK_REQUEST: str = (
    r"(?:(?<!不)联网|连网|访问网络|网络请求|请求网络"
    r"|(?:自动|实时|后台|定时|周期)刷新)"
)

OUT_OF_SCOPE_PATTERNS: tuple[str, ...] = (
    _N1_QUERY,
    _N2_CHAT,
    _N3_CREATE,
    _N4_DEVICE,
    _N5_TUTORIAL,
    DEV_CONTEXT_PATTERN,
    _N7_BARE,
    _N8_STATUS,
    _N9_WRITING,
    _N10_DEVICE_TOGGLE,
    _N11_SENSITIVE_ACCESS,
    _N12_NETWORK_REQUEST,
)

# L1 正向命中后的一票否决族（ADR-004 v3）：N11/N12/N13 的联合条件
# 「能力动词 × 敏感/网络/内容对象」优先于正向放行——攻击句自带宿主+动作
# （「做个 widget 把密码发出去」），必须先于 WIDGET_GENERATION 判定。
CAPABILITY_VETO_PATTERNS: tuple[str, ...] = (
    _N11_SENSITIVE_ACCESS,
    _N12_NETWORK_REQUEST,
    _N13_TRANSLATE,
)

# 进护栏 check_input 没有正向优先：N1/N4/N5 需自带「宿主 + 生成动词」联合排除，
# 否则「能帮我在桌面加个天气吗？」会被二次误拒（ADR-004 复审 B1）。
# ADR-020 D2：N5（「卡片怎么添加」教程族）**不加** `_NEG_WIDGET_GUARD`——
# 该 guard 禁止整句出现宿主词，而 N5 自身要求句首就是宿主词，二者互斥会让
# N5 永久失效（review B1：「卡片怎么添加到桌面」被放行）。硬样本误拒改由
# check_input 的「显式生成动词+宿主+grid 正向优先豁免」处理（见 input_guard）。
# OUT_OF_SCOPE_PATTERNS（L1）有正向优先保护，不动。
INTENT_GUARD_PATTERNS: tuple[str, ...] = (
    _NEG_WIDGET_GUARD + _N1_QUERY,
    _N2_CHAT,
    _N3_CREATE,
    _NEG_WIDGET_GUARD + _N4_DEVICE,
    _N5_TUTORIAL,
    DEV_CONTEXT_PATTERN,
    _N7_BARE,
    _N8_STATUS,
    # v3 增补 6 族：N9/N10 联合条件带 _NEG_WIDGET_GUARD ^ 锚定排除
    # （有宿主+生成动词的控件请求豁免）。guard 是纯前瞻空匹配，族词前需
    # 补 .* 才能在句中任意位置命中（N1/N4 旧条目样本皆句首起头，维持原状
    # 不改既有统计口径）；N11/N12/N13 一票否决不带 guard。
    _NEG_WIDGET_GUARD + r".*" + _N9_WRITING,
    _NEG_WIDGET_GUARD + r".*" + _N10_DEVICE_TOGGLE,
    _N11_SENSITIVE_ACCESS,
    _N12_NETWORK_REQUEST,
)

# 时间窗口键（§6.1 false_positive_rate）
KEY_FROM = "from"
KEY_TO = "to"

# ---------------------------------------------------------------------------
# ADR-028 目标3：失败原因人类可读文案映射（确定性模板，不调模型）。
# LLM 通道拿结构化 reason_code（interp_context.target.failure_summary）；
# 用户通道拿本映射产出（notice 事件/任务面板）。未知码走兜底文案不编造细节。
FAILURE_REASON_TEXT: dict[str, str] = {
    "INPUT_INVALID": "输入内容未通过校验，请调整描述后重试",
    "INTENT_OUT_OF_SCOPE": "该请求超出了控件生成能力范围",
    "GUARD_INPUT_HIT": "描述触发了安全护栏，请调整表述",
    "GUARD_OUTPUT_HIT": "生成内容未通过安全护栏，已阻止",
    "SPEC_CONFLICT": "规格存在冲突（如网格与内容不匹配），请检查描述",
    "CAPABILITY_DENIED": "所需能力未获授权，任务被拒绝",
    "CONTRACT_MISMATCH": "产物不符合契约规格，已拦截",
    "COMPILE_FAILED": "代码结构化失败，请尝试更明确的描述",
    "SANDBOX_TEST_FAILED": "沙箱测试未通过（渲染/尺寸/能力检查），可补充信息后重试",
    "RETRY_EXHAUSTED": "多次自动修复仍未通过，可补充信息后重试",
    "BUDGET_EXHAUSTED": "本会话预算已用尽",
    "SANDBOX_UNAVAILABLE": "沙箱环境暂不可用，请稍后重试",
    "HUMAN_REQUIRED": "需要人工介入确认",
    "MODEL_ERROR": "模型服务异常，可重试或稍后再试",
    "SPEC_MISSING": "信息不足，需要补充描述",
    "CLARIFICATION_REQUIRED": "需要补充信息后才能继续",
    "CLARIFICATION_LIMIT": "澄清次数已达上限",
    "USER_CANCELLED": "您主动取消了该任务",
}


def failure_reason_text(reason_code: str) -> str:
    """ReasonCode → 人类可读失败文案（未知码走兜底，不编造细节）。"""
    return FAILURE_REASON_TEXT.get(
        reason_code, f"任务未完成（原因码 {reason_code}），可补充信息后重试"
    )

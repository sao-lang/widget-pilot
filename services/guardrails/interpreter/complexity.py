"""复杂度路由器（ADR-032 决策2）：解析之前的唯一分流判定。

只回答一个问题：**这条描述能否由简易路径一次性完整解析**。只看三个正交维度：
1. 实例数：是否恰好一个 widget 实例 / 一个目标；
2. 目标确定性：修改/继续/取消的目标是否唯一可解析（需 DB 枚举/推断 → 复杂）；
3. 槽位显式度：intent / grid / host / content / 附件 role 是否都能从输入直接
   取得（任一需要推断 → 复杂）。

纪律：
- 不设长度阈值，不按词表堆判定——超长、混排、教程等形态自然导致三维中
  至少一维不满足，走 LOCAL_MODEL_PATH 即可，不另立分支；
- 路由器不产 IntentIR、不查库、不产 CLARIFY/REJECT；
- ``ComplexityVerdict.reasons`` 仅作可观测（进 COMPLEXITY_ROUTE span）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from services.guardrails.constants import (
    GRID_HINT_PATTERNS,
    WIDGET_GENERATION_PATTERNS,
    is_modify_intent,
)


class ComplexityRoute(StrEnum):
    """分流结论：简易关键词路径 / 本地小模型路径。"""

    SIMPLE_PATH = "SIMPLE_PATH"
    LOCAL_MODEL_PATH = "LOCAL_MODEL_PATH"


@dataclass(slots=True, frozen=True)
class ComplexityVerdict:
    """路由结论；reasons 只作可观测，不参与下游判定。"""

    route: ComplexityRoute
    reasons: tuple[str, ...] = ()


# ── 维度信号（正交、可独立测试；只识别信号，不做语义结论）─────────────────

# 显式多实例：数量词（生成动词 + 数字/中文数 + 量词），以及
# 「那两个任务/三个清单」指代型数量 + 控件名词（继续/修改多目标信号）
_COUNT_MULTI = re.compile(
    r"(?:做|生成|创建|放|来|整|加|弄|摆|挂)\s*(?:[二两三四五六七八九十\d]+)\s*(?:个|块|张|款|组)"
    r"|(?:那|这)?\s*(?<!第)[二两三四五六七八九十\d]+\s*个[^，。；]{0,8}?(?:任务|清单|卡片|控件|widget|日历|时钟|面板)"
)
# 多目标范围词：需与控件对象/处置动词共现（「卡片都」「都改成」）——
# 「都按文件里的来」这类范围副词噪声不误判
_RANGE_WORDS = re.compile(
    r"(?:卡片|控件|组件|小组件|挂件|面板|按钮|任务|清单|日历|Widget|widget)\s*(?:都|全部|所有)"
    r"|(?:都|全部|分别|各自)\s*(?:改成|改为|换成|删|取消|重做|调整)"
)
# 宿主位置词（每位置承载一个 widget；同位置多产物名词不算多实例）
_LOCATION_WORDS = re.compile(r"桌面|主屏|主屏幕|锁屏|负一屏")
# 创建动词（分句级实例信号；显示/展示/呈现是内容修饰，不算）
# 创建动词（分句级实例信号；显示/展示/呈现是内容修饰，不算；
# 否定语境「不做了/别做了」是取消词不是创建信号）
_CREATE_VERB = re.compile(r"(?<![不别])做(?!得)|生成|创建|画|来个|来一|放个|放一|建个|装个|加个|加上|整一个|整个|再要")
# 控件对象名词（连接词并列信号；内容数据词不算对象）
_WIDGET_OBJECT_NOUN = re.compile(
    r"时钟|日历|闹钟|待办|清单|倒计时|杯垫|按钮|挂件|面板|组件|小组件|卡片|Widget|widget|控件"
)
# 多宿主连接（「A和B」「A跟B」「A、B」两个宿主锚点）
_CONNECTOR_SPLIT = re.compile(r"[和与跟、,，;；]|然后再|再放个|再加个|再来个|再做个")
# 模糊指代（目标/内容需要推断的信号）
_VAGUE_REFERENCE = re.compile(r"那个|这个|刚才那|之前那|原来那|旧的|上面那|它")
# 显式目标锚定：任务引用 / 序数定位（唯一可解析的强信号）
_EXPLICIT_TASK_REF = re.compile(r"任务\s*[:：]?\s*[A-Za-z0-9][A-Za-z0-9_-]{2,60}")
_ORDINAL_TARGET = re.compile(r"第\s*[一二两三四五六七八九十\d]+\s*(?:个|张|块)")
_EXPLICIT_NAME_TARGET = re.compile(r"(?:把|将|给)\s*[\u4e00-\u9fa5A-Za-z0-9]{1,12}(?:卡片|控件|组件|挂件|面板|日历|时钟|闹钟|待办|清单|天气)")
_BARE_CANCEL = re.compile(r"^\s*(?:取消|算了取消|撤销|不做了|别做了|先别做|停掉)[吧了呗]?\s*$")
_BARE_CONTINUE = re.compile(r"^\s*(?:继续|接着|续做)[吧了下呗]?\s*$")
_CONTINUE_INTENT = re.compile(r"继续|接着|续做")
_CANCEL_INTENT = re.compile(r"取消(?!按钮|键|栏)|撤销|不做了|别做了|先别做|停掉")

# 内容/宿主显式信号（复用守门词表：宿主锚点 + 数据/内容特征词）
_CONTENT_HINT = re.compile(
    r"日历|时钟|闹钟|待办|任务|清单|天气|日期|时间|倒计时|秒表|计时|新闻|股票|基金|快递"
    r"|步数|心率|电量|日程|备忘|笔记|白噪声|助眠|番茄|杯垫|照片|音乐|汇率|金价"
    r"|卡片|组件|挂件|面板|按钮|Widget|widget|控件"
)
_HOST_HINT = re.compile(
    r"桌面|主屏|主屏幕|锁屏|负一屏|万能卡片|服务卡片|智能叠放"
)
# 附件显式角色（用途词紧邻附件指称；说明/样式/风格/数据/规格等用途词同样算显式）
_ATTACHMENT_PURPOSE = re.compile(
    r"(?:附件|这张图|这个视频|这份表|这个CSV|这份文件|这张照片|这个文件)"
    r".{0,6}(?:当|做|作为|用作|是)"
    r"|底图|背景图|数据源|样式参考|配置文件|素材"
    r"|说明文件|说明书|文档|规格|数据|配置|样式|风格|配色"
    r"|上传的(?:图|表|文件|CSV)"
)
# 附件角色已确认（澄清重入：用户回答过 role，如 {"css1":"style_reference"} 或 css1:style_reference）
_ROLE_CONFIRMED = re.compile(r'"[^"]+"\s*:\s*"[a-z_]+"|[\w-]+\s*[:：]\s*[a-z_]+')


def _grid_explicit(text: str, *, grid_inherited: bool) -> bool:
    """grid 槽位显式：描述带 grid token；修改/继续/取消族规格继承目标（视为显式）。"""
    if grid_inherited:
        return True
    return any(re.search(p, text, re.IGNORECASE) for p, _ in GRID_HINT_PATTERNS)


def _single_instance(text: str) -> tuple[bool, str]:
    """维度①：是否恰好一个实例。

    信号三层（正交、各自独立可证伪）：
    a) 显式数量词 >1（生成动词 + 数字/中文数 + 量词）；
    b) 多目标范围词（都/全部/分别/各自/每一个）；
    c) 多实例结构：≥2 个不同宿主位置词（每位置一个 widget），或 ≥2 个
       含生成动作的分句（连接词/标点切分后逐句判）。
    """
    m = _COUNT_MULTI.search(text)
    if m is not None:
        num = re.search(r"[二两三四五六七八九十\d]+", m.group(0))
        raw = num.group(0) if num else ""
        table = {"二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
                 "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
        n = table.get(raw, int(raw) if raw.isdigit() else 1)
        if n > 1:
            return False, f"instance_count: explicit count={n} ({m.group(0)})"
    if _RANGE_WORDS.search(text):
        return False, "instance_count: range word (都/全部/分别)"
    locations = {m.group(0) for m in _LOCATION_WORDS.finditer(text)}
    if len(locations) >= 2:
        return False, f"instance_count: {len(locations)} host locations"
    # 继续/取消族：多实例信号不适用（目标是既有任务，实例语义由下游 fanout 承载）
    if not (_CANCEL_INTENT.search(text) or _CONTINUE_INTENT.search(text)):
        # 生成动作分句：只认**创建动词**分句（显示/展示是内容修饰不是实例信号）
        gen_clauses = [
            clause for clause in re.split(r"[,，;；。!！?？\n]|然后|顺便|另外", text)
            if clause.strip() and _CREATE_VERB.search(clause)
            and not _ATTACHMENT_PURPOSE.search(clause)
        ]
        if len(gen_clauses) >= 2:
            return False, f"instance_count: {len(gen_clauses)} creation clauses"
        # 连接词并列对象：「时钟和日历」「天气、日历、倒计时三个」——枚举连接符
        # （和/与/跟/、）切段后逐段数控件对象名词（内容修饰如「天气和温度卡片」
        # 不误判；标点分句不算枚举——「清单，显示待办」是内容补充）。
        if sum(
            1 for seg in re.split(r"[和与跟、]", text)
            if seg.strip() and _WIDGET_OBJECT_NOUN.search(seg)
        ) >= 2:
            return False, "instance_count: conjoined widget objects"
        # 多 grid 生成（非修改族）：≥2 个不同 grid 字面 → 多实例
        # （修改族「4x4…换成2x2」是新旧规格，不算多实例——由维度②/③处理）。
        grids_found = {
            m.group(0).lower()
            for pat, _ in GRID_HINT_PATTERNS
            for m in re.finditer(pat, text, re.IGNORECASE)
        }
        if len(grids_found) >= 2 and not is_modify_intent(text):
            return False, f"instance_count: {len(grids_found)} distinct grids"
    return True, ""


def _target_resolvable(text: str) -> tuple[bool, str]:
    """维度②：修改/继续/取消的目标是否唯一可解析（文本级，不查库）。

    纪律（ADR-032 决策2）：**可枚举候选由路径内部澄清，不在路由器下结论**——
    会话任务/控件列表是可枚举候选，继续/取消（含裸取消）走 SIMPLE 由路径澄清；
    显式引用（任务号/序数/具名对象）恒 SIMPLE；只有修改族**完全无对象锚点**
    （候选集无法从文本收敛）才落 LOCAL。
    """
    has_target_intent = bool(
        is_modify_intent(text) or _CANCEL_INTENT.search(text) or _CONTINUE_INTENT.search(text)
    )
    if not has_target_intent:
        return True, ""
    if _EXPLICIT_TASK_REF.search(text):
        return True, ""
    if _ORDINAL_TARGET.search(text):
        return True, ""
    if _EXPLICIT_NAME_TARGET.search(text):
        return True, ""
    # 继续/取消：候选集 = 会话任务列表（可枚举）→ 路径内部 select_task/cancel 澄清
    if _CONTINUE_INTENT.search(text) or _CANCEL_INTENT.search(text):
        return True, ""
    if not _CONTENT_HINT.search(text) and not _HOST_HINT.search(text):
        return False, "target: modify intent without object anchor"
    return True, ""


def _slots_explicit(
    text: str, attachments_hint: tuple, session_hint: dict | None = None,
) -> tuple[bool, str]:
    """维度③：intent/grid/host/content/附件 role 是否都能从输入直接取得。

    host 未提及不算推断（产品固定默认桌面卡片）；generate/modify 缺 grid 需要
    用户补充（不是推断可得）→ 复杂；continue/cancel 族 grid 继承目标且不需要
    content（决策7：取消/继续不需要规格）→ 只要求意图动词显式。
    """
    grid_inherited = bool(
        is_modify_intent(text) or _CANCEL_INTENT.search(text) or _CONTINUE_INTENT.search(text)
    )
    intent_ok = bool(
        any(re.search(p, text, re.IGNORECASE) for p in WIDGET_GENERATION_PATTERNS)
        or _CREATE_VERB.search(text)
        or grid_inherited
    )
    if not intent_ok:
        return False, "slots: intent verb not explicit"
    if grid_inherited:
        # 混排（取消/继续 + 生成子句并存）：主诉求可能是生成，规格不可继承——
        # 交给正常 grid 判定（缺失 → LOCAL，由本地层判主意图）。
        # 生成子句判据排除含继续/取消词的子句（「继续做」「别做了」里的"做"
        # 不是创建动作）。
        gen_mixed = any(
            clause.strip()
            and _CREATE_VERB.search(clause)
            and not _ATTACHMENT_PURPOSE.search(clause)
            and not _CANCEL_INTENT.search(clause)
            and not _CONTINUE_INTENT.search(clause)
            for clause in re.split(
                r"[,，;；。!！?？\n]|然后|顺便|另外|之余|再(?=做个|做一|放个|放一|生成|建个|来个)",
                text,
            )
        )
        if not gen_mixed:
            # continue/cancel：不需要 grid/content（规格与现状继承目标）
            return True, ""
    if not _CONTENT_HINT.search(text):
        return False, "slots: content/object not explicit"
    if not _grid_explicit(text, grid_inherited=False):
        # E 类豁免：文本/表格附件 + 显式用途 → 规格可由路径内附件处理确定性
        # 取得（规格写在文件里），不算"需要用户补充"（ADR-032 决策2 口径：
        # 维度问的是"能否一次性解析"，DB/附件取数属路径内部能力）。
        if _attachment_spec_source(text, attachments_hint):
            return True, ""
        return False, "slots: grid missing (needs user input)"
    # 澄清重入：附件角色已确认（用户回答过 role）→ role 显式
    confirmed = bool(
        session_hint
        and _ROLE_CONFIRMED.search(str(session_hint.get("clarification_answer") or ""))
    )
    for att in attachments_hint:
        kind = att if isinstance(att, str) else getattr(att, "kind", "")
        if (
            str(kind or "") in ("image", "csv", "video", "text")
            and not _ATTACHMENT_PURPOSE.search(text)
            and not confirmed
        ):
            return False, "slots: attachment role not explicit"
    return True, ""


def _attachment_spec_source(text: str, attachments_hint: tuple) -> bool:
    """文本/表格附件 + 显式用途 → 规格可由附件处理取得（E 类豁免判据）。"""
    has_purpose = bool(_ATTACHMENT_PURPOSE.search(text))
    if not has_purpose:
        return False
    for att in attachments_hint:
        kind = att if isinstance(att, str) else getattr(att, "kind", "")
        if str(kind or "") in ("text", "csv"):
            return True
    return False


def route_complexity(
    description: str,
    attachments_hint: tuple = (),
    session_hint: dict | None = None,
) -> ComplexityVerdict:
    """复杂度路由器（ADR-032 决策2）：三维正交判定，零模型、零 DB。

    Args:
        description: 用户描述。
        attachments_hint: 附件视图序列（鸭子：有 kind 属性的对象或 str）。
        session_hint: 会话提示（预留；路由器不查库，仅透传可观测）。

    Returns:
        ComplexityVerdict(route, reasons)；三维全「显式且唯一」→ SIMPLE_PATH。
    """
    # session_hint 只透传给维度③（澄清重入的附件角色确认）；路由器本身不查库
    reasons: list[str] = []
    ok1, why1 = _single_instance(description)
    ok2, why2 = _target_resolvable(description)
    ok3, why3 = _slots_explicit(description, attachments_hint, session_hint)
    if not ok1:
        reasons.append(why1)
    if not ok2:
        reasons.append(why2)
    if not ok3:
        reasons.append(why3)
    if reasons:
        return ComplexityVerdict(ComplexityRoute.LOCAL_MODEL_PATH, tuple(reasons))
    return ComplexityVerdict(ComplexityRoute.SIMPLE_PATH, ("all-dimensions-explicit",))


__all__ = ["ComplexityRoute", "ComplexityVerdict", "route_complexity"]

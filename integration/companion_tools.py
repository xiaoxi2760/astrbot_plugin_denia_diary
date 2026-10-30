"""陪伴内核的日记/生活工具源（契约 tool_source 的实现支撑）。

- ``TOOL_SPECS``：每个工具的名称、描述（**行为规范**，与 llm_tool 文案保持同一口径）、
  JSON Schema 参数与私聊限定标记；
- ``allowed_tool_names(conversation_kind)``：按会话形态给出获准工具（纯函数，可离线测）；
- ``build_tool_set``：构造 AstrBot ``ToolSet``（``astrbot.core.agent.tool``），每个
  FunctionTool 闭包绑定 Actor 的会话与运行时，实际执行复用 main.py 的工具体方法
  ——**不出现第二个写入者**。

内核 config 的 ``max_tool_steps`` / ``turn_timeout_seconds`` 由 A 的执行器消费；
本模块只提供工具集合。 astrbot 不可用（离线单测）时 ``build_tool_set`` 抛
``ToolSetUnavailable``，测试以桩模块替换 ``astrbot.core.agent.tool`` 验证接线。
"""
from __future__ import annotations

import json
from typing import Any

TOOL_SPECS: dict[str, dict[str, Any]] = {
    "diary_write": {
        "kind": "_diary_write_body",
        "private_only": False,
        "description": (
            "写日记（你自己的本子）。把值得记的一天、某个人说的话、你自己的一点情绪私下记下来。"
            "日期时间自动记下，别自己写日期、别排版。两条铁律：写日记不能代替回话——写完（或决定不写）"
            "都要照常回她刚才那句话；少写、精写——一天一两段就很好，没有值得记的就别写。"
            "写你自己的话：第一人称、口语，可以有情绪和吐槽；别写成工作汇报，也别把路径、令牌、别人的隐私写进去。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "日记正文。分段就直接换行，别打字面 \\n。"},
                "mood": {"type": "string", "description": "可选，一两个词的心情（如\"有点开心\"）。"},
                "date": {"type": "string", "description": "可选，写到哪一天（YYYY-MM-DD），默认今天。"},
                "valence": {"type": "string", "description": "可选，愉悦度打分 -2~2 的整数（开心为正、难受为负）。"},
                "arousal": {"type": "string", "description": "可选，激活度打分 -2~2 的整数（精力充沛为正、疲惫为负）。"},
            },
            "required": ["text"],
        },
    },
    "diary_read": {
        "kind": "_diary_read_body",
        "private_only": True,
        "description": (
            "翻自己的本子。只翻得到写给眼前这个人的那些——日记是按人分的。"
            "看最近写的：直接调（默认最近 20 条）；看某一天：给 date；看整本：all=true；找写过什么：给 q。"
            "只在私聊里翻得动；恋爱日记只在这本子主人自己的私聊里翻得到。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "哪一天（YYYY-MM-DD）。"},
                "q": {"type": "string", "description": "搜关键词。"},
                "tail": {"type": "string", "description": "最近多少条，默认 20，最多 200。"},
                "all": {"type": "boolean", "description": "true＝从头读整本（太长会被截断）。"},
                "scope": {"type": "string", "description": "group＝只看群聊，private＝只看私人；不填＝全部。"},
                "book": {"type": "string", "description": "love＝只看恋爱日记，normal＝只看普通日记；不填＝两本都算。"},
            },
        },
    },
    "diary_list": {
        "kind": "_diary_list_body",
        "private_only": True,
        "description": (
            "翻日记目录（哪天写了、几段、每段开头一句）。只列写给眼前这个人的那些。"
            "想不起哪天写过什么时先用它。只在私聊里翻得动。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {"type": "string", "description": "最多列多少天，默认 7，最多 60。"},
            },
        },
    },
    "diary_edit": {
        "kind": "_diary_edit_body",
        "private_only": True,
        "description": (
            "改或删你自己写的日记段（写错了、后悔了、不想留了）。三条边界：只能动最近这些天的段落；"
            "开头那行不动，只改正文；每次改/删原文都会自动备份。"
            "action：list（看有哪些段、哪些还能改）/ rewrite（要带 text）/ delete。"
            "用 match 指定哪一段（正文里几个字就行；不填＝最后一段）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "list / rewrite / delete，默认 list。"},
                "book": {"type": "string", "description": "normal 或 love；一般不用传。"},
                "match": {"type": "string", "description": "正文里的几个字，用来指定哪一段；不填＝最后一段。"},
                "text": {"type": "string", "description": "rewrite 用的新正文（开头那行会自动保留）。"},
            },
        },
    },
    "note_add": {
        "kind": "_note_add_body",
        "private_only": False,
        "description": (
            "往小本本上记一条。只记两类：promise＝约定（答应对方的事、约好一起做什么，可带期限）；"
            "fact＝关于对方的重要事实（生日、喜好、工作、身体）。不填 about 就是记给眼前这个人。"
            "日常闲聊、情绪、玩笑一律不记——每人每类有条数上限，满了先 note_forget 删几条旧的。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "description": "fact＝重要事实；promise＝约定。"},
                "text": {"type": "string", "description": "要记的一句话，越短越好。"},
                "about": {"type": "string", "description": "关于谁（对方的用户 id）。不填＝眼前这个人。"},
                "due": {"type": "string", "description": "只在记约定时用：期限（YYYY-MM-DD），没有就空着。"},
            },
            "required": ["kind", "text"],
        },
    },
    "note_list": {
        "kind": "_note_list_body",
        "private_only": False,
        "description": (
            "翻小本本：看看记了哪些、id 是什么（完成或删除都要用 id）。"
            "私聊里看得到关于眼前这个人的事实与约定；群聊里只报数、不念内容。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "description": "fact＝只看事实；promise＝只看约定；不填＝都看。"},
            },
        },
    },
    "note_complete": {
        "kind": "_note_complete_body",
        "private_only": False,
        "description": "把一条约定销账。只有约定能「完成」，事实没有这个说法（要删用 note_forget）。id 从 note_list 里取。",
        "parameters": {
            "type": "object",
            "properties": {
                "note_id": {"type": "string", "description": "条目 id（note_list 里每条方括号里那串）。"},
            },
            "required": ["note_id"],
        },
    },
    "note_forget": {
        "kind": "_note_forget_body",
        "private_only": False,
        "description": "删掉小本本上的一条（记错了、过时了、要合并几条时用）。删掉的条目进回收站。id 从 note_list 里取。",
        "parameters": {
            "type": "object",
            "properties": {
                "note_id": {"type": "string", "description": "条目 id（note_list 里每条方括号里那串）。"},
            },
            "required": ["note_id"],
        },
    },
    "mood_report": {
        "kind": "_mood_report_body",
        "private_only": False,
        "description": (
            "记下你此刻的心情（给自己记账，不是发给别人看）。感觉变了、聊完一轮、睡前盘点，想到就报一次。"
            "valence＝愉悦度（-2 很难受 ~ +2 很开心），arousal＝激活度（-2 疲惫 ~ +2 精力充沛），"
            "都是可选的整数打分；分数不展示给任何人。不打分就只记心情原词。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "word": {"type": "string", "description": "此刻心情的原话，一两个词（如：有点烦 / 超开心）。"},
                "valence": {"type": "string", "description": "可选，愉悦度 -2~2 的整数；不填＝不动坐标。"},
                "arousal": {"type": "string", "description": "可选，激活度 -2~2 的整数；不填＝不动坐标。"},
            },
        },
    },
    "sleep_check": {
        "kind": "_sleep_check_body",
        "private_only": True,
        "description": (
            "查眼前这个人的作息记录：他哪天几点说的晚安/早安、睡了多久、连续多少天。"
            "他聊到自己没睡好、起了大早，或者你想关心他作息的时候用。"
            "记录来自他跟你道早晚安——记不到的就说没有，别编。作息是私事，只在私聊里翻得动。"
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    "life_today": {
        "kind": "_life_today_body",
        "private_only": False,
        "description": (
            "查看你自己的公开日常：今天的安排、当前活动、下一项及确认过的结果。"
            "这是角色自己的虚拟生活。elapsed 只表示时段已过，不能说完成了现实操作。"
            "不要把查看计划当作与对方聊天的替代。需要改动时先取 date/timezone/revision。"
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    "life_replan": {
        "kind": "_life_replan_body",
        "private_only": True,
        "description": (
            "调整你今天尚未开始的公开活动，仅在主人私聊可用。先用 life_today 查看当前修订。"
            "不删除已经开始或确认过的经历。不要写入主人私事、恋爱日记或他人个人信息。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "activities": {"type": "string", "description": "完整未来列表的 JSON，每项含 start/end（HH:MM）、title、location；过去活动不用传。"},
                "date": {"type": "string", "description": "life_today 返回的日期。"},
                "timezone": {"type": "string", "description": "life_today 返回的时区。"},
                "revision": {"type": "string", "description": "life_today 返回的 revision，不要猜测。"},
            },
        },
    },
    "life_progress": {
        "kind": "_life_progress_body",
        "private_only": True,
        "description": (
            "记录当前或过去活动的简短公开结果，仅在主人私聊可用。先用 life_today 读取 id 与修订。"
            "只记录角色自己的虚拟经历，不代表实际执行外部操作或兑现承诺；不要写主人私事。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "activity_id": {"type": "string", "description": "life_today 返回的活动 id。"},
                "outcome": {"type": "string", "description": "简短公开结果，最多160字，不凭空捏造现实操作。"},
                "status": {"type": "string", "description": "done 确认结果，或 skipped 跳过。"},
                "date": {"type": "string", "description": "life_today 返回的日期。"},
                "timezone": {"type": "string", "description": "life_today 返回的时区。"},
                "revision": {"type": "string", "description": "life_today 返回的 revision。"},
            },
        },
    },
}

PRIVATE_ONLY = frozenset(name for name, spec in TOOL_SPECS.items() if spec["private_only"])

READ_ONLY = frozenset({
    "diary_read", "diary_list", "note_list", "sleep_check", "life_today",
})
"""只读工具（A 执行器按工具对象上的 ``denia_write`` 标记分类写操作；
未携带一律按写保守处理，所以这里显式给只读工具设 False，其余工具保持默认=写）。"""


def allowed_tool_names(conversation_kind: str) -> list[str]:
    """按会话形态给出获准工具：群聊不授予私聊限定的工具（权限与 QQ 同一判定）。"""
    if conversation_kind == "group":
        return [name for name in TOOL_SPECS if name not in PRIVATE_ONLY]
    return list(TOOL_SPECS)


class ToolSetUnavailable(RuntimeError):
    """宿主没有 astrbot（离线单测 / 打包自检）：无法构造真实 ToolSet。"""


def build_tool_set(plugin, actor, session, turn_id: str, ensure_active=None):
    """构造该 Actor 获准的 AstrBot ToolSet（需要宿主 astrbot 可导入）。

    ``ensure_active`` 是回合授权复核（内核提供）：**写工具在实际写入前**
    再复核一次——设备被撤销等情况下，工具不再落盘。
    """
    try:
        from astrbot.core.agent.tool import FunctionTool, ToolSet
    except Exception as error:  # noqa: BLE001 - 离线环境没有 astrbot
        raise ToolSetUnavailable("astrbot is unavailable; cannot build ToolSet") from error

    from .companion_records import field_of  # noqa: PLC0415 - 叶模块，避免循环

    scope_id = str(field_of(actor, "scope_id") or "")
    runtime = plugin._manager.resolve(scope_id)
    if runtime is None:
        raise LookupError("scope_unavailable")

    tools = []
    for name in allowed_tool_names(str(field_of(actor, "conversation_kind") or "private")):
        spec = TOOL_SPECS[name]
        invoke = _make_invoker(
            plugin, runtime, str(spec["kind"]), session,
            ensure_active=ensure_active if name not in READ_ONLY else None,
            actor=actor, turn_id=turn_id,
        )
        tools.append(_make_function_tool(FunctionTool, spec, name, invoke))
    return ToolSet(list(tools))


def _make_invoker(plugin, runtime, body_attr: str, session, *, ensure_active=None, actor=None, turn_id=None):
    body = getattr(plugin, body_attr)

    async def invoke(**kwargs):
        if ensure_active is not None:
            try:
                await ensure_active(actor, turn_id)
            except Exception as error:  # noqa: BLE001 - 授权失效＝不写入
                code = str(getattr(error, "code", "") or "forbidden")
                return json.dumps(
                    {"ok": False, "error": f"工具未执行：本回合授权已失效（{code}）"},
                    ensure_ascii=False,
                )
        with plugin._bind_runtime(runtime):
            return await body(session=session, **kwargs)

    return invoke


def _make_function_tool(FunctionTool, spec, name, invoke):
    """FunctionTool 实例 + 闭包调用。dataclass 可能是 frozen 的，属性用安全写法。"""
    tool = FunctionTool(
        name=name,
        description=str(spec["description"]),
        parameters=dict(spec["parameters"]),
    )
    try:
        tool.__dict__["_invoke"] = invoke
    except Exception:  # noqa: BLE001 - frozen dataclass 等实现差异
        object.__setattr__(tool, "_invoke", invoke)
    if name in READ_ONLY:
        try:
            tool.__dict__["denia_write"] = False
        except Exception:  # noqa: BLE001
            object.__setattr__(tool, "denia_write", False)

    async def call(context, **kwargs):
        return await object.__getattribute__(tool, "_invoke")(**kwargs)

    try:
        tool.__dict__["call"] = call
    except Exception:  # noqa: BLE001
        object.__setattr__(tool, "call", call)
    return tool


def tool_names_of(tool_set) -> list[str]:
    """从 ToolSet 取名字（不同宿主版本用 names() 或 func_list）。"""
    names = getattr(tool_set, "names", None)
    if callable(names):
        return list(names())
    func_list = getattr(tool_set, "func_list", None)
    if func_list is not None:
        return [getattr(item, "name", "") for item in func_list]
    return [getattr(item, "name", "") for item in getattr(tool_set, "tools", []) or []]


__all__ = [
    "PRIVATE_ONLY",
    "TOOL_SPECS",
    "ToolSetUnavailable",
    "allowed_tool_names",
    "build_tool_set",
    "tool_names_of",
]

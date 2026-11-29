# -*- coding: utf-8 -*-
"""核心工具常驻 —— 只做一件必要的事：把名字写进 `_HERMES_CORE_TOOLS`。

「插件工具进不了模型表」有两道**独立**的门，各只需满足一条：

**① 不被折叠。** `tools/tool_search.py:153`：

    if name in _core_tool_names(): return False

而 `_core_tool_names()` 每次调用都 `from toolsets import _HERMES_CORE_TOOLS`
**重新取**（不是 import 期拷贝），所以运行时 append 立即生效。← 本模块负责这条

**② 被选中。** `_select_tool_names` 取会话冻结的 enabled 集合的 `resolve_toolset()`
并集，而 `resolve_toolset → get_toolset(include_registry=True)` 是：

    merged = static_tools | registry.get_tool_names_for_toolset(name)

即 registry 里的工具**自动合并**进来。← 由 `register_tool(toolset=...)` 决定

② 踩过一次大坑：注册挂 `toolset="memory"`，而桌面会话冻结的启用集合里一个 memory
工具都没有。判据是会话 pin 本身 —— 里面 `read_file` / `patch` / `write_file` /
`search_files` 四个齐全，那是 `file`。改挂 `file` 后 pin 21 项 → 25 项。**选 toolset
只看 pin，不看 config.yaml**（后者写着启用 ≠ 会话里启用，policy 是启动时冻结的）。

**历史补丁层（2026-11-29 全部删除，别再写回来）**：遍历 54 份 bundle 补名字、从
平台门控 toolset 里剔残留、读 config 的 `disabled_toolsets` 跳过同名。三条都在绕
② —— 只在 bundle 数据上打转，而 bundle 只喂 `_select_tool_names` 的静态部分。注册
对了之后它们全无必要，且每层都单独给过「假绿灯」，叠着时「哪层在生效」无法判断。

★ **绝不 import `tools.tool_search`**：首次 import 建 BM25 延迟目录，插件加载门禁
（约 10s）判超时 → `register_tool` 被丢弃 + 钩子整条静默失效，日志照绿。要判据就
从 `sys.modules` 取，没加载就跳过那一条。
"""

import sys
from typing import Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

from .plugin_common import logger

_CORE_ATTR = "_HERMES_CORE_TOOLS"

# 本进程已 pin 成功的名字（插入序）。它同时是「这次加载是否第一次 pin」的标志：
# 热重载会把它清空，而 `toolsets` 里的 core 名单不会 —— 靠这个差值决定要不要清缓存。
_pinned: Dict[str, None] = {}


def pinned_names() -> List[str]:
    """本进程已成功 pin 的名字，按首次进表的顺序。"""
    return list(_pinned)


def _clear_caches(label: str) -> None:
    """core 名单变了，两件事必须做，否则活进程一直用旧表。

    · **registry generation 前推一格**：`tools/mcp_tool_agent.py` 的判冻条件是
      `built_generation == published_gen and selection 相同`。pin 只改 core、不碰
      registry ⇒ 每轮判 frozen ⇒ `tools[]` 沿用上一份，补进来的名字永远进不了模型。
    · `model_tools._tool_defs_cache`：它的 key 里没有 core 名单，不清就一直命中旧表。

    `toolsets._resolve_toolset_memo` 不用管：key 含 generation，而 `registry.register`
    自己会推进一格（pin 后紧接着就是注册）。

    只动**已加载**模块：`import model_tools` 会重入插件加载、二次注册，把装好的
    dispatch 包装换到别的实例上。
    """
    try:
        from tools.registry import registry  # 主干已 import 过，无加载门禁风险

        registry._generation = int(getattr(registry, "_generation", 0)) + 1
    except Exception as exc:  # noqa: BLE001
        logger.warning("[%s] registry generation 前推失败：%s", label, exc)

    mt = sys.modules.get("model_tools")
    clear = getattr(mt, "_clear_tool_defs_cache", None)
    if callable(clear):
        try:
            clear()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] tool defs 缓存清理失败：%s", label, exc)


def pin_core_tools(names: Iterable[str], *, label: str = "KB") -> List[str]:
    """把 *names* 写进 `_HERMES_CORE_TOOLS`，幂等；返回落定的名字。

    幂等靠「不在才加」，不靠标志位 —— 标志位会被热重载留下，挡住下一版。
    """
    _names = [str(n) for n in names if n]
    if not _names:
        return []

    try:
        import toolsets  # 便宜；贵的是 tools.tool_search，见模块 docstring
    except Exception as exc:  # noqa: BLE001
        logger.error("[%s] toolsets 不可用，%s 无法常驻：%s", label, _names, exc)
        return []

    core = getattr(toolsets, _CORE_ATTR, None)
    if not isinstance(core, list):
        # 上游把名单换成 tuple / frozenset / 改名时不能静默：静默等于工具悄悄
        # 退回可延迟，模型侧什么时候没有它都看不出来。
        logger.error("[%s] toolsets.%s 形态变了（%s），常驻失效，需适配：%s",
                     label, _CORE_ATTR, type(core).__name__, _names)
        return []

    added = [n for n in _names if n not in core]
    if added:
        core.extend(added)
    # 「本次新增」和「本次加载的第一次 pin」都要清：前者数据变了；后者说明重载前
    # 那一版没带上（`_pinned` 归零），活进程里可能还压着旧表。
    if added or not _pinned:
        _clear_caches(label)

    for n in _names:
        _pinned.setdefault(n, None)
    logger.info("[%s] 常驻注入 %s（本次新增 %d，核心名单 %d 项）",
                label, " + ".join(_names), len(added), len(core))
    return _names


def _session_scope(label: str = "KB") -> "Optional[Tuple[List[str], List[str]]]":
    """对账取样：本平台会话的 ``(enabled, disabled)``；**读不到就返回 None**。

    enabled 取平台集合 + 客户端 surface —— 桌面会话会把 project/catalog/desktop_ui
    并进去，少一家就可能把「其实取得到」误判成失败。

    disabled 必须一起取：`_select_tool_names` 的最后一步是
    `difference_update(resolve_toolset(name))`，**在 `registry.get_definitions`
    之外**。不传进去就测不出「名字补进去了、又被整份减掉」（2026-11-29，
    `config.agent.disabled_toolsets: [skills]`）。

    **读不到返回 None，绝不退化成「全量 toolset 都启用」**：那样第 3 层会拿宽松
    集合去测，测出来永远是绿的。2026-11-29 自检正是这么全绿过一次，而真实会话
    里工具压根没出来。宁可报「本轮未核」，不要报假通过。
    """
    try:
        from hermes_cli.config import load_config_readonly
        from hermes_cli.tools_config import _get_platform_tools

        cfg = load_config_readonly() or {}
        enabled = sorted(set(_get_platform_tools(cfg, "cli"))
                         | {"project", "catalog", "desktop_ui"})
        disabled = sorted(str(n) for n in
                          (((cfg.get("agent") or {}).get("disabled_toolsets")) or ()) if n)
        return enabled, disabled
    except Exception as exc:  # noqa: BLE001
        logger.warning("[%s] 会话 toolset 读取失败，第 3 层（toolset 归属）本轮未核：%s",
                       label, exc)
        return None


class Check(NamedTuple):
    """一次常驻对账的结果 —— 状态靠字段表达，不靠日志措辞。

    四种情况：核过并通过 / 发现问题 / 未核（有 model_tools 但 scope 取不到）/
    不适用（无 model_tools，本进程不装配工具表）。`bool()` 沿用旧语义「没发现
    实测问题」，`if check(...)` 的调用方不用改；想知道是否真核过读 `verified`。
    """

    problems: Tuple[str, ...] = ()
    scope_checked: bool = True
    scope_applicable: bool = True

    def __bool__(self) -> bool:
        return not self.problems

    @property
    def verified(self) -> bool:
        """该查的都查了、且没有问题。`bool(self)` 只代表没发现问题。"""
        return not self.problems and (self.scope_checked or not self.scope_applicable)

    def describe(self) -> str:
        if self.problems:
            return "常驻自检失败（%d 项）：%s" % (len(self.problems), "；".join(self.problems))
        if not self.scope_applicable:
            return "未折叠；toolset 归属：本进程不适用（无 model_tools）"
        return "未折叠、出口齐全" if self.scope_checked else "未折叠；未核：toolset 归属"


def _defer_problems(names: Sequence[str], label: str) -> List[str]:
    """「会不会被折叠」的唯一核对入口 —— 只报一条，不重复列同一个故障。

    真判据是 `tools/tool_search.py:153` 的 `is_deferrable_tool_name`，它第一句
    就是 `name in _core_tool_names()`；所以「查判据」和「查 core 名单」是同一件事
    的两种说法，分成两层报错只会让人多猜一次。

    优先级：模块已加载 → 用真判据（顺带覆盖 core 检查逻辑被改的未来）；
    没加载 → 退到 core 数据核对。**绝不 import `tools.tool_search`**：首次 import
    建 BM25 目录，插件加载门禁约 10s 判超时，注册和钩子会一起静默失效。
    """
    fn = getattr(sys.modules.get("tools.tool_search"), "is_deferrable_tool_name", None)
    if callable(fn):
        try:
            still = [n for n in names if fn(n)]
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] 常驻判据核对失败（%s），退回核对核心名单", label, exc)
        else:
            return ["仍被判可延迟：%s" % still] if still else []

    try:
        import toolsets

        core = set(getattr(toolsets, _CORE_ATTR, []) or [])
    except Exception as exc:  # noqa: BLE001
        return ["toolsets 不可用，无法核对核心名单：%s" % exc]
    absent = [n for n in names if n not in core]
    return ["不在核心名单：%s" % absent] if absent else []


def check_core_tools(names: Optional[Sequence[str]] = None, *, label: str = "KB") -> Check:
    """三层对账，每层对应一个真出过的故障。

    1. **不会被折叠**（`_defer_problems`）—— 被折叠就只剩一个 `tool_search` 桥
    2. **registry 出口** —— 真吐得出 schema
    3. **toolset 归属** —— 喂真实 enabled/disabled 跑 `get_tool_definitions`。
       前两层都像「注册好了」，而注册的 toolset 不在会话启用集合里 ⇒ 一条都带不
       出来（2026-11-29：挂 `memory`，桌面根本没有 memory）。取样失败时记成
       「本轮未核」，**不拿宽松集合冒充通过**。

    时机铁律：必须在所有 `ctx.register_tool()` **之后**。之前跑第 2 层恒为空，会把
    注册失败伪装成常驻失败。

    返回 `Check`：`bool()` 为真 = 没实测到问题（旧调用方不用改）；`verified` 为真
    = 该查的都查了。两者的差别就是「没报错」和「真核过」。
    """
    _names = [str(n) for n in (names if names is not None else pinned_names()) if n]
    if not _names:
        return Check()

    problems = _defer_problems(_names, label)

    got = _registry_names(_names, label=label)
    if got is not None:
        miss = [n for n in _names if n not in got]
        if miss:
            problems.append("registry 出口缺：%s" % miss)

    scope_checked = True
    scope_applicable = True
    mt = sys.modules.get("model_tools")
    gd = getattr(mt, "get_tool_definitions", None) if mt else None
    if not callable(gd):
        # 不是会话进程（gateway / CLI 工具 / 后台脚本）：本进程不装配工具表，
        # 第 3 层**不适用**。和「有 model_tools 但取样失败」是两回事。
        scope_applicable = False
    elif (scope := _session_scope(label)) is None:
        scope_checked = False
    else:
        enabled, disabled = scope
        try:
            defs = gd(enabled_toolsets=enabled, disabled_toolsets=disabled,
                      quiet_mode=True)
            reachable = {t["function"]["name"] for t in defs if t.get("function")}
            lost = [n for n in _names if n not in reachable]
            if lost:
                problems.append("会话启用集合里取不到（注册时的 toolset 不在其中）：%s" % lost)
        except Exception as exc:  # noqa: BLE001
            problems.append("出口探测失败：%s" % exc)

    result = Check(tuple(problems), scope_checked, scope_applicable)
    if not result:
        logger.error("[%s] %s", label, result.describe())
        return result

    try:
        import toolsets

        core_len = len(getattr(toolsets, _CORE_ATTR, []) or [])
    except Exception:  # noqa: BLE001
        core_len = 0
    logger.info("[%s] 工具已常驻：%s（核心名单 %d 项、%s）",
                label, " + ".join(_names), core_len, result.describe())
    return result


def _registry_names(names: Sequence[str], *, label: str = "KB") -> Optional[List[str]]:
    """registry 出口实测。None = 无法核对（registry 未加载），不算失败。"""
    mod = sys.modules.get("tools.registry")
    reg = getattr(mod, "registry", None) if mod is not None else None
    if reg is None or not hasattr(reg, "get_definitions"):
        return None
    try:
        defs = reg.get_definitions(list(names)) or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("[%s] registry 出口核对失败：%s", label, exc)
        return None
    return [(d.get("function") or {}).get("name") for d in defs if isinstance(d, dict)]

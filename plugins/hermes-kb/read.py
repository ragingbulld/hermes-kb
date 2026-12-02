"""`read_knowledge`：读知识库正文，不经过可切换的执行后端。

`read_file` 读的是「当前会话后端那台机器」。后端切到远端之后，清单里的服务器
路径在那边不存在 —— 坐标给了，正文打不开。知识本来就住在服务器上，读它不该
借道执行后端，所以这里在插件进程里直接读盘。

可读范围不另立一份路径清单：直接用知识库自己索引的语料根
（`~/.hermes/hermes_kb/config.json` 的 `watch_dirs`）——
**索引得到的地方就读得到，索引不到的地方也读不到**。配置改了不用改这里。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .plugin_common import logger

MAX_BYTES = 2 * 1024 * 1024
MAX_LINES = 2000
MAX_LINE_CHARS = 2000
DEFAULT_LIMIT = 200

READ_KB_SCHEMA = {
    "name": "read_knowledge",
    "description": (
        "读知识库正文，路径抄 search_knowledge 清单里的那个。"
        "**它不经过执行后端**：读的是服务器本地文件，后端切到哪台机器都读得到。"
        "可读范围与知识库索引的语料根一致；单文件 ≤ 2 MB。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "清单里给的绝对路径。",
            },
            "offset": {
                "type": "integer",
                "description": "起始行（1 起算，默认 1）。",
                "default": 1,
            },
            "limit": {
                "type": "integer",
                "description": f"读多少行（默认 {DEFAULT_LIMIT}，最大 {MAX_LINES}）。",
                "default": DEFAULT_LIMIT,
            },
        },
        "required": ["path"],
    },
}


def kb_roots() -> list[Path]:
    """知识库索引的语料根。配置读不出来就抛 —— 不编一份 fallback 路径顶替。"""
    from hermes_kb.config import get_config

    return [Path(p).expanduser().resolve() for p in get_config()["watch_dirs"]]


def _locate(raw: str, roots: list[Path]) -> tuple[Path | None, str]:
    """清单路径 → (真实文件, 原因)。越界 / 不是文件 / 太大 各说各的，别混成一句。"""
    if not raw:
        return None, "路径为空"
    try:
        real = Path(os.path.abspath(os.path.expanduser(raw))).resolve()
    except (OSError, RuntimeError) as exc:
        return None, f"路径解析失败：{exc}"
    if not any(real == root or root in real.parents for root in roots):
        return None, f"不在知识库语料根内：{raw!r}"
    try:
        if not real.is_file():
            return None, f"不是普通文件：{raw!r}"
        size = real.stat().st_size
    except OSError as exc:
        return None, f"读不了这个路径：{exc}"
    if size > MAX_BYTES:
        return None, f"文件太大（{size / 1048576:.1f} MB，上限 2 MB）：{raw!r}"
    return real, ""


def _window(args: dict[str, Any]) -> tuple[int, int]:
    try:
        start = max(1, int(args.get("offset") or 1))
        limit = min(MAX_LINES, max(1, int(args.get("limit") or DEFAULT_LIMIT)))
    except (TypeError, ValueError):
        return 1, DEFAULT_LIMIT
    return start, limit


def _render(path: Path, lines: list[str], args: dict[str, Any]) -> str:
    """行窗口 → 与 read_file 同形的 JSON。

    超长行按 `MAX_LINE_CHARS` 截断，但**只报数、不改行**：在 `content` 里插省略号
    会让「第几行」与真实文件错位，模型也没法照抄。多出来的 `long_lines_cut`
    只在真截断时出现，正常读卡不多一个字。
    """
    start, limit = _window(args)
    window = lines[start - 1 : start - 1 + limit]
    end = start + len(window) - 1 if window else start - 1
    payload: dict[str, Any] = {
        "path": str(path),
        "content": "\n".join(
            f"{start + i}|{line[:MAX_LINE_CHARS]}" for i, line in enumerate(window)
        ),
        "total_lines": len(lines),
        "range": f"{start}~{end}" if window else "空",
        "truncated": end < len(lines),
    }
    cut = sum(1 for line in window if len(line) > MAX_LINE_CHARS)
    if cut:
        payload["long_lines_cut"] = cut
    return json.dumps(payload, ensure_ascii=False)


def _fail(message: str, roots: list[Path] | None = None) -> str:
    payload: dict[str, Any] = {"error": message}
    if roots:
        payload["roots"] = [str(root) for root in roots]
    return json.dumps(payload, ensure_ascii=False)


def read_knowledge_handler(args: dict[str, Any], **_: Any) -> str:
    args = args or {}
    try:
        roots = kb_roots()
    except Exception as exc:  # noqa: BLE001 —— 配置坏了要明说，别装作「路径不对」
        logger.warning("[read_knowledge] 读不到知识库配置：%s", exc)
        return _fail(f"读不到知识库配置（watch_dirs）：{exc}")

    raw = str(args.get("path") or "").strip()
    path, why = _locate(raw, roots)
    if path is None:
        return _fail(why, roots)

    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return _fail(f"读取失败：{exc}")
    return _render(path, text.splitlines(), args)

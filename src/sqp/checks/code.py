"""Code rules: no trading before allowed stage, no fund moving ever, no verdict overrides."""

from __future__ import annotations

import ast
import re
from pathlib import PurePosixPath

from sqp.checks import Violation
from sqp.config import Governance
from sqp.repo import Repo

_VERDICT_OVERRIDE_KWARGS = frozenset({"protocol_path", "repo_root"})
_PRODUCTION_CODE_PREFIXES = ("src/", "scripts/")


def _verdict_override_violations(path: str, text: str) -> list[Violation]:
    if not path.startswith(_PRODUCTION_CODE_PREFIXES) or not path.endswith(".py"):
        return []
    if path == "src/sqp/research/verdict.py":
        return []
    try:
        tree = ast.parse(text, filename=path)
    except SyntaxError:
        return []
    aliases = {"adjudicate_protocol"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "adjudicate_protocol":
                    aliases.add(alias.asname or alias.name)
    found: list[Violation] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func
        is_verdict_call = (isinstance(callee, ast.Name) and callee.id in aliases) or (
            isinstance(callee, ast.Attribute) and callee.attr == "adjudicate_protocol"
        )
        if not is_verdict_call:
            continue
        for kw in node.keywords:
            if kw.arg is None:
                found.append(
                    Violation(
                        "verdict-override",
                        path,
                        f"第 {node.lineno} 行：生产代码调用 adjudicate_protocol "
                        "不允许使用 **kwargs 拆包（防绕过冻结规程路径）",
                    )
                )
            elif kw.arg in _VERDICT_OVERRIDE_KWARGS:
                found.append(
                    Violation(
                        "verdict-override",
                        path,
                        f"第 {node.lineno} 行：生产代码调用 adjudicate_protocol "
                        f"不允许覆盖 {kw.arg}（必须使用仓库冻结文件）",
                    )
                )
    return found


def check(repo: Repo, cfg: Governance, paths: list[str]) -> list[Violation]:
    stage = (repo.text(cfg.stage_file) or "").strip()
    trading_allowed = cfg.stage_index(stage) >= cfg.stage_index(cfg.order_code_from) >= 0
    order = [(p.name, re.compile(p.regex)) for p in cfg.order_patterns]
    never = [(p.name, re.compile(p.regex)) for p in cfg.never_patterns]
    found = []
    for path in paths:
        if PurePosixPath(path).suffix.lower() not in cfg.code_extensions:
            continue
        data = repo.read(path)
        if data is None:
            continue
        text = data.decode("utf-8", "ignore")
        for number, line in enumerate(text.splitlines(), start=1):
            for name, pattern in never:
                if pattern.search(line):
                    found.append(
                        Violation(
                            "never-code",
                            path,
                            f"第 {number} 行：{name}。这类代码在任何阶段都不允许",
                        )
                    )
            if trading_allowed:
                continue
            for name, pattern in order:
                if pattern.search(line):
                    found.append(
                        Violation(
                            "order-code",
                            path,
                            f"第 {number} 行：{name}。当前阶段 {stage or '未知'}，"
                            f"{cfg.order_code_from} 之前不允许",
                        )
                    )
        found.extend(_verdict_override_violations(path, text))
    return found

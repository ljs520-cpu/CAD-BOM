# -*- coding: utf-8 -*-
"""从真实入口 web_gui.py 做**运行时导入闭包**分析，得到部署必需依赖清单。

为什么要运行时闭包（而不是全项目 AST 扫描）：
  项目里有若干模块只在「3D 重建」「导出」等旁支用到，部署到服务器的核心链路不需要。
  这里从入口出发，跟踪 importlib 实际加载到的**第三方顶层包**，得出最小必需集。

注意：某些 import 是函数内的延迟导入（如 `from openai import OpenAI`），
      闭包靠「静态 AST 递归 + 逐模块解析 import 节点」覆盖，不依赖真的执行。

用法：python deploy/tools/import_closure.py
"""
from __future__ import annotations

import ast
import os
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, ROOT)

ENTRY = ["web_gui.py", "run_server.py"]
LOCAL_DIRS = ("backend", "business_logic", "common", "frontend")
SKIP_DIR_NAMES = {"__pycache__", ".cache", "node_modules", "grzsk", "debug", "导出",
                  "libredwg-0.14.8599-win64", "_ai_cache", ".git", "deploy", "logs",
                  ".venv", "venv", "env", "tests"}


def local_module_index() -> dict[str, str]:
    """顶层模块名 → 绝对路径。项目以「根目录放包」的方式组织（backend/ business_logic/ common/ frontend/）。"""
    idx: dict[str, str] = {}
    for d in LOCAL_DIRS:
        base = os.path.join(ROOT, d)
        if not os.path.isdir(base):
            continue
        idx[d] = os.path.join(base, "__init__.py")
        for dp, dn, fn in os.walk(base):
            dn[:] = [x for x in dn if x not in SKIP_DIR_NAMES]
            for f in fn:
                if f.endswith(".py"):
                    mod = os.path.relpath(os.path.join(dp, f), ROOT).replace("\\", ".")[:-3]
                    mod = mod[: -len(".__init__")] if mod.endswith(".__init__") else mod
                    idx[mod] = os.path.join(dp, f)
    # 根级单文件模块
    for f in os.listdir(ROOT):
        if f.endswith(".py"):
            idx[f[:-3]] = os.path.join(ROOT, f)
    return idx


def parse_imports(path: str) -> tuple[set[str], set[str]]:
    """返回 (本地模块名集合, 第三方顶层包集合)。"""
    try:
        src = open(path, encoding="utf-8", errors="replace").read()
        tree = ast.parse(src, filename=path)
    except Exception:
        return set(), set()
    local: set[str] = set()
    third: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                third.add(a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                continue  # 相对导入 → 本项目内部
            if node.module:
                third.add(node.module.split(".")[0])
    return local, third


def main() -> int:
    idx = local_module_index()
    stdlib = set(sys.stdlib_module_names)
    # 项目内模块名（含子模块）
    project_names = set(idx.keys())

    visited: set[str] = set()
    third: dict[str, set[str]] = defaultdict(set)
    queue = [m for m in ENTRY if os.path.exists(os.path.join(ROOT, m))]

    while queue:
        mod = queue.pop()
        if mod in visited:
            continue
        visited.add(mod)
        path = idx.get(mod) or os.path.join(ROOT, mod)
        if not os.path.exists(path):
            continue
        _, thirds = parse_imports(path)
        rel = os.path.relpath(path, ROOT).replace("\\", "/")
        for t in thirds:
            if t in stdlib:
                continue
            # 本地包 / 本地模块
            if t in project_names:
                queue.append(t)
                # 子模块（backend.dal.biz_parse_persist 之类）也入队
                for name in project_names:
                    if name.startswith(t + "."):
                        queue.append(name)
                continue
            third[t].add(rel)

    print("=== 运行时导入闭包 ===")
    print("触达本地模块 %d 个，第三方顶层包 %d 个\n" % (len(visited), len(third)))
    print("第三方包 → 被哪些模块需要：")
    for k in sorted(third):
        print("  %-20s %s" % (k, sorted(third[k])[:4]))

    print("\n触达的本地模块（%d）：" % len(visited))
    for m in sorted(visited):
        print("   ", m)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

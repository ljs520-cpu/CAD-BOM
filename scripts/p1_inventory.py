# -*- coding: utf-8 -*-
"""P1 盘点基线生成（可重复运行，只读源码，不导入业务模块）。

产出两份基线：
  · tests/baselines/p1/routes.json        路由清单（方法 / 路径 / 域 tags / 函数名）
  · tests/baselines/p1/exception_taxonomy.json  全库 except 分级埋点统计

用法：python scripts/p1_inventory.py
"""
from __future__ import annotations

import ast
import collections
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(ROOT, "tests", "baselines", "p1")

SCAN_DIRS = ("backend", "business_logic", "common")
HTTP_METHODS = ("get", "post", "put", "delete", "patch")


# ------------------------------------------------------------------ 路由盘点

#: 真实路由分布在 web_api 内联 + backend/routers/*.py 两处。
#: 只扫 web_api 会得出「26 条路由」的假象，而 `app.openapi()` 实测 179 条（2026-11-14 已增到 180 条，口径以 tests/test_p1_inventory.py 的 OPENAPI_ROUTE_COUNT 为准） ——
#: 153 条早已拆进 7 个子 router，拆分进度与「26 条全在 web_api 里」的前提完全相反。
def _route_files():
    files = ["backend/web_api.py"]
    d = os.path.join(ROOT, "backend", "routers")
    if os.path.isdir(d):
        files += ["backend/routers/" + f for f in sorted(os.listdir(d))
                  if f.endswith(".py") and not f.startswith("__")]
    return files


ROUTE_FILES = _route_files()

#: 装饰器宿主变量白名单：`@app.get` 是内联路由，`@router.get` 是子 router。
ROUTE_OWNERS = ("app", "router")


def _module_router_meta(tree):
    """读 `router = APIRouter(prefix="/api", tags=["X"])` 的域标签与前缀。

    子 router 的域和前缀都是统一声明在 APIRouter 上的，不是逐条写在装饰器里；
    只读装饰器会把 153 条子路由记成「无标签 + 丢前缀」，与运行时 schema 对不上。
    """
    meta = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        tgt = node.targets[0]
        if not isinstance(tgt, ast.Name) or not isinstance(node.value, ast.Call):
            continue
        fname = getattr(node.value.func, "id", "") or getattr(node.value.func, "attr", "")
        if fname != "APIRouter":
            continue
        tags, prefix = [], ""
        for kw in node.value.keywords:
            if kw.arg == "tags" and isinstance(kw.value, (ast.List, ast.Tuple)):
                tags = [str(e.value) for e in kw.value.elts if isinstance(e, ast.Constant)]
            elif kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                prefix = str(kw.value.value)
        meta[tgt.id] = {"tags": tags, "prefix": prefix}
    return meta


#: 解析失败（语法错 / 编码坏）的文件 —— 盘点会整份漏掉它们，必须显式登记。
#: 旧写法 `open(encoding="utf-8")` + `except SyntaxError: continue`：带 BOM 的 .py
#: 在 utf-8 下读出来首字符是 \ufeff，ast.parse 当场 SyntaxError → 整份文件从盘点里
#: **静默消失**（实测 business_logic/biz_cabinet_expand.py、biz_dim_chain.py 两份
#: 共 2 处宽捕获就这样不见了，闸门随之失真）。
UNPARSED = []


def _read_tree(path):
    """返回 (tree|None, src)。编码按 utf-8-sig 读（BOM 要吃得下），解析失败登记后返回 None。"""
    with open(path, encoding="utf-8-sig") as f:
        src = f.read()
    try:
        return ast.parse(src), src
    except SyntaxError as e:
        UNPARSED.append({"path": os.path.relpath(path, ROOT).replace("\\", "/"),
                         "error": "%s: %s" % (type(e).__name__, e)})
        return None, src


def collect_routes():
    routes = []
    UNPARSED.clear()
    for rel in ROUTE_FILES:
        path = os.path.join(ROOT, rel)
        tree, _src = _read_tree(path)
        if tree is None:                        # 已登记进 UNPARSED，不静默丢
            continue
        defaults = _module_router_meta(tree)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call):
                    continue
                fn = dec.func
                attr = getattr(fn, "attr", "")
                if attr not in HTTP_METHODS:
                    continue
                owner = getattr(fn.value, "id", "")
                if owner not in ROUTE_OWNERS:
                    continue
                p = ""
                if dec.args and isinstance(dec.args[0], ast.Constant):
                    p = str(dec.args[0].value)
                tags = []
                for kw in dec.keywords:
                    if kw.arg == "tags" and isinstance(kw.value, (ast.List, ast.Tuple)):
                        tags = [str(e.value) for e in kw.value.elts
                                if isinstance(e, ast.Constant)]
                m = defaults.get(owner) or {}
                prefix = m.get("prefix", "")
                full_path = (prefix + p) if (prefix and p.startswith("/")) else p
                routes.append({
                    "method": attr.upper(), "path": full_path, "func": node.name,
                    "tags": tags or list(m.get("tags") or []), "line": node.lineno,
                    "source": rel.replace("\\", "/"), "owner": owner,
                })
    return routes


# ------------------------------------------------------------------ 异常埋点

def _is_bare_handler(h):
    """handler 体内除了 pass/注释之外什么都没做 → 裸吞。"""
    body = [b for b in h.body if not isinstance(b, ast.Pass)]
    return len(body) == 0


def _has_logging(h):
    for node in ast.walk(h):
        if isinstance(node, ast.Call):
            fn = getattr(node.func, "attr", "") or getattr(node.func, "id", "")
            if fn in ("print", "warning", "warn", "info", "error", "debug",
                      "exception", "exception_", "critical", "write"):
                return True
    return False


def _handler_type(h):
    if h.type is None:
        return "bare"
    if isinstance(h.type, ast.Name):
        return h.type.id
    if isinstance(h.type, ast.Tuple):
        return "+".join(sorted(getattr(t, "id", "?") for t in h.type.elts))
    return "other"


def collect_exceptions():
    stats = {}
    UNPARSED.clear()
    for d in SCAN_DIRS:
        for dirpath, _, files in os.walk(os.path.join(ROOT, d)):
            if "__pycache__" in dirpath:
                continue
            for fn in sorted(files):
                if not fn.endswith(".py"):
                    continue
                path = os.path.join(dirpath, fn)
                rel = os.path.relpath(path, ROOT).replace("\\", "/")
                tree, src = _read_tree(path)
                if tree is None:                # 已登记进 UNPARSED（见 _read_tree 注释）
                    continue
                lines = src.splitlines()
                broad = 0          # except Exception / BaseException
                bare = 0           # 裸 except:
                swallowed = 0      # 宽捕获且无日志
                tagged = 0         # 有 silent-by-design 标注
                for node in ast.walk(tree):
                    if not isinstance(node, ast.ExceptHandler):
                        continue
                    typ = _handler_type(node)
                    is_broad = typ in ("Exception", "BaseException", "Exception+BaseException")
                    if typ == "bare":
                        bare += 1
                    if is_broad:
                        broad += 1
                        if not _has_logging(node):
                            swallowed += 1
                    end = getattr(node, "end_lineno", node.lineno)
                    blk = "\n".join(lines[node.lineno - 1:min(end + 2, len(lines))])
                    if "silent-by-design" in blk:
                        tagged += 1
                if broad or bare:
                    stats[rel] = {
                        "except_broad": broad, "except_bare": bare,
                        "swallowed": swallowed, "tagged": tagged,
                    }
    return stats


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    routes = collect_routes()
    by_tag = collections.Counter()
    for r in routes:
        for t in (r["tags"] or ["<无标签>"]):
            by_tag[t] += 1
    by_source = collections.Counter(r["source"] for r in routes)
    inline = sum(1 for r in routes if r["source"] == "backend/web_api.py")

    with open(os.path.join(OUT_DIR, "routes.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump({
            "meta": {"file": ", ".join(ROUTE_FILES), "route_count": len(routes),
                     "inline_in_web_api": inline,
                     "note": "由 scripts/p1_inventory.py 生成；含 web_api 内联 + routers/* 子路由"
                             "；tags 即 T1.4 拆分域依据；与 openapi_contract.json 的条数交叉校验（口径见 tests/test_p1_inventory.py::OPENAPI_ROUTE_COUNT）"},
            "domains": dict(sorted(by_tag.items())),
            "by_source": dict(sorted(by_source.items())),
            "routes": sorted(routes, key=lambda r: (r["path"], r["method"])),
        }, f, ensure_ascii=False, indent=2, sort_keys=True)

    exc = collect_exceptions()
    totals = {
        "files_with_broad": len(exc),
        "except_broad": sum(v["except_broad"] for v in exc.values()),
        "except_bare": sum(v["except_bare"] for v in exc.values()),
        "swallowed": sum(v["swallowed"] for v in exc.values()),
        "tagged": sum(v["tagged"] for v in exc.values()),
    }
    with open(os.path.join(OUT_DIR, "exception_taxonomy.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump({
            "meta": {"note": "T1.6 埋点基线：宽捕获/裸吞/已标注数量，收紧前先看这份数",
                     "scope": "backend / business_logic / common（不含 tests、不含裸 except:）",
                     "except_broad_口径": "except Exception / BaseException / (Exception, X) 元组",
                     "swallowed_口径": "宽捕获且 handler 内无 print/log 调用",
                     "scan_dirs": list(SCAN_DIRS),
                     "unparsed_files": list(UNPARSED)},
            "totals": totals,
            "files": dict(sorted(exc.items())),
        }, f, ensure_ascii=False, indent=2, sort_keys=True)

    print("路由 %d 条（web_api 内联 %d 条），域 tags %d 个" % (len(routes), inline, len(by_tag)))
    print("域分布:", dict(sorted(by_tag.items(), key=lambda kv: -kv[1])))
    print("来源分布:", dict(sorted(by_source.items(), key=lambda kv: -kv[1])))
    print("异常埋点:", totals)


if __name__ == "__main__":
    main()

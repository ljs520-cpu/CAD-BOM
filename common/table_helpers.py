"""通用表格渲染 helper —— 分页、列定义、树化。

给 Jinja2 模板和 FastAPI 路由用。

核心设计决策（从经验踩过的坑来）：
1. 列定义用单一 columns 列表 —— Thead 和 tbody 都从它生成，天然不会错位
   （之前的 bug：表头 N 列、tbody 不小心 N+1 列 → 操作按钮跑到下一列）
2. 列定义里带 key（字段名）、title（表头显示）、width、align、render 函数 —— 一处定义全流程用
3. 分页用 SQLAlchemy 的 .offset().limit() + 同 query .count() —— 最朴素也最稳
4. 树化用 parent → children dict 递归，不用递归 CTE —— 简单够用，bom_tree 一般几百行
"""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any, Callable, Optional


@dataclass
class Column:
    """列定义 —— 表头和行渲染的唯一来源。"""
    key: str                              # 数据字典里的字段 key
    title: str                            # 表头显示文字
    width: Optional[str] = None           # CSS width，如 "120px" / "1fr"
    align: str = "left"                   # left / center / right
    render: Optional[Callable] = None     # 自定义渲染函数，接收 (value, row) → str
    sortable: bool = False                # 是否可排序
    cls: str = ""                         # 额外 CSS class


@dataclass
class Pagination:
    page: int = 1
    size: int = 20
    total: int = 0
    items: list[dict[str, Any]] = field(default_factory=list)

    @property
    def pages(self) -> int:
        return max(1, (self.total + self.size - 1) // self.size)

    @property
    def has_prev(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page < self.pages

    @property
    def start_idx(self) -> int:
        return (self.page - 1) * self.size

    def page_range(self, window: int = 2) -> list[Optional[int]]:
        """返回页码列表，中间省略号用 None 表示。"""
        if self.pages <= 7:
            return list(range(1, self.pages + 1))
        out = [1]
        for p in range(max(2, self.page - window), min(self.pages, self.page + window) + 1):
            if p - out[-1] > 1:
                out.append(None)
            out.append(p)
        if out[-1] != self.pages:
            out.append(None)
            out.append(self.pages)
        return out


def paginate_query(q, page: int, size: int) -> Pagination:
    """对 SQLAlchemy query 执行分页，返回 Pagination。"""
    total = q.count()
    items = q.offset((page - 1) * size).limit(size).all()
    return Pagination(page=page, size=size, total=total, items=[_to_dict(r) for r in items])


def _to_dict(row) -> dict:
    """SQLAlchemy Row / Model → dict。"""
    if hasattr(row, "_mapping"):
        return dict(row._mapping)
    if hasattr(row, "__dict__"):
        return {k: v for k, v in row.__dict__.items() if not k.startswith("_")}
    return dict(row)


def build_tree(flat_rows: list[dict], id_key: str = "id", parent_key: str = "parent_id",
               children_key: str = "children", root_parent: Any = None) -> list[dict]:
    """扁平行 → 树形结构（带 children 嵌套）。

    不用递归 CTE，因为 bom_tree 也就几百行，在 Python 里一次遍历搞定更简单。
    """
    by_id = {r[id_key]: dict(r) for r in flat_rows if r.get(id_key) is not None}
    roots = []
    for node in by_id.values():
        pid = node.get(parent_key)
        if pid == root_parent or pid not in by_id:
            roots.append(node)
        else:
            by_id[pid].setdefault(children_key, []).append(node)
    return roots


def flatten_tree(tree_nodes: list[dict], id_key: str = "id",
                 children_key: str = "children", depth: int = 0,
                 parent_id: Any = None) -> list[dict]:
    """嵌套树 → 扁平列表，每行加 depth / parent_id / has_children / _uid。

    这是 Jinja2 + Alpine.js 树表需要的格式：所有 tr 扁平在同一 tbody，
    Alpine.js 用 x-show 基于 parent 链判断显隐。

    ★ 重要：必须 pop 掉 children 嵌套 —— 不然 Jinja2 |tojson 会序列化到
    嵌套列表里的 Timestamp/NaN 等非 JSON-safe 类型。
    """
    out = []
    for i, node in enumerate(tree_nodes):
        uid = str(node.get(id_key) or node.get("part_no") or f"root_{i}")
        n = dict(node)
        ch = n.pop(children_key, None) or []   # ★ pop 掉嵌套 children
        n["depth"] = depth
        n["parent_id"] = parent_id
        n["has_children"] = len(ch) > 0
        n["_uid"] = uid
        n["is_group"] = depth == 0 or node.get("node_type") in ("assembly", "product", "project")
        out.append(n)
        if ch:
            out.extend(flatten_tree(ch, id_key, children_key, depth + 1, uid))
    return out

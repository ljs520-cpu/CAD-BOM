# -*- coding: utf-8 -*-
"""块级包围盒（AABB）统一实现 —— 2026-11-03 从 frontend/biz_frame_render.py 抽出来。

ezdxf 的 `_ezbb.extents(blk)` 对嵌套 INSERT **重复完整展开**（实测 RJTT 这种
「块内再插大块」的结构单条就要 42s），所以自己递归 + 按块名缓存后，每个唯一块
只付出一次实体级 extents 成本，42s 级块降到秒级。

两处调用者：
  · frontend/biz_frame_render.py 渲染裁剪（541 条 INSERT 用它算 bbox）
  · backend/cad_dxf.py 解析层文本 BOM 提取（名字含 bom/spec/frame 的少数 INSERT 用它）
共享一份实现，避免漂移。

用法：
    cache = {}
    mn3, mx3 = block_aabb(doc, "MyBlock", _cache=cache)     # 返回 (min_xyz, max_xyz) 或 None
    # 再用 INSERT.matrix44 把这两个角点变换到模型空间
"""


def block_aabb(doc, block_name, _cache=None):
    """递归求块级（未放置）AABB，按块名缓存。

    :param doc:       ezdxf document
    :param block_name: 块名（字符串）
    :param _cache:    可选 dict，跨调用共享缓存（调用方通常用同一份 cache 覆盖整个
                       ezdxf 会话，避免嵌套块重复计算）
    :return:          (mn3, mx3) 三元组对，或 None（块不存在 / 没图元）
    """
    if _cache is None:
        _cache = {}
    if block_name in _cache:
        return _cache[block_name]
    try:
        blk = doc.blocks.get(block_name)
    except Exception:
        blk = None
    if blk is None:
        _cache[block_name] = None
        return None
    _inf = float("inf")
    mn = [_inf, _inf, _inf]
    mx = [-_inf, -_inf, -_inf]
    ok = False
    try:
        for e2 in blk:
            t2 = e2.dxftype()
            if t2 == "INSERT":
                sub = block_aabb(doc, str(e2.dxf.name), _cache=_cache)
                if sub is None:
                    continue
                try:
                    m = e2.matrix44() if callable(getattr(e2, "matrix44", None)) else e2.matrix44
                    smn, smx = sub
                    for ax in (smn[0], smx[0]):
                        for ay in (smn[1], smx[1]):
                            for az in (smn[2], smx[2]):
                                p = m.transform((ax, ay, az))
                                if p.x < mn[0]: mn[0] = p.x
                                if p.y < mn[1]: mn[1] = p.y
                                if p.z < mn[2]: mn[2] = p.z
                                if p.x > mx[0]: mx[0] = p.x
                                if p.y > mx[1]: mx[1] = p.y
                                if p.z > mx[2]: mx[2] = p.z
                    ok = True
                except Exception:                              # noqa: BLE001
                    continue
            else:
                try:
                    box = e2.bbox()
                    if box is None or not box.has_data:
                        continue
                    exmin, exmax = box.extmin, box.extmax
                    for ax in (exmin.x, exmax.x):
                        if ax < mn[0]: mn[0] = ax
                        if ax > mx[0]: mx[0] = ax
                    for ay in (exmin.y, exmax.y):
                        if ay < mn[1]: mn[1] = ay
                        if ay > mx[1]: mx[1] = ay
                    for az in (exmin.z, exmax.z):
                        if az < mn[2]: mn[2] = az
                        if az > mx[2]: mx[2] = az
                    ok = True
                except Exception:                              # noqa: BLE001
                    continue
    except Exception:                                          # noqa: BLE001
        _cache[block_name] = None
        return None
    if not ok:
        _cache[block_name] = None
        return None
    _cache[block_name] = (tuple(mn), tuple(mx))
    return tuple(mn), tuple(mx)


def insert_bbox(doc, insert_entity, _cache=None):
    """INSERT 实体 → 模型空间 AABB（把 block_aabb 的块级 AABB 用 INSERT.matrix44 变换过去）。

    :return: [xmin, ymin, xmax, ymax]（2D 矩形，与 cad_dxf / frame_render 的输出对齐）
             或 None
    """
    try:
        bname = str(insert_entity.dxf.name)
        aabb = block_aabb(doc, bname, _cache=_cache)
        if aabb is None:
            return None
        mn3, mx3 = aabb
        m = insert_entity.matrix44() if callable(getattr(insert_entity, "matrix44", None)) else insert_entity.matrix44
        xs, ys = [], []
        for ax in (mn3[0], mx3[0]):
            for ay in (mn3[1], mx3[1]):
                p = m.transform((ax, ay, mn3[2]))
                xs.append(p.x); ys.append(p.y)
        if not xs:
            return None
        return [min(xs), min(ys), max(xs), max(ys)]
    except Exception:                                          # noqa: BLE001
        return None


__all__ = ["block_aabb", "insert_bbox"]

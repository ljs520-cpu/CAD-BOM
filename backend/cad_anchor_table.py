# -*- coding: utf-8 -*-
"""方法层 F：人工锚定表（业务数据外置，算法可复用）。

## 定位与既有模块的区别

- `cad_dim_anchor.py`：几何贴边证据 —— 回答「**这个数值属于哪块板**」，
  靠的是轮廓边缘重合。失效条件是图里没有对应轮廓。
- `cad_dim_chain.py`：共线 + 算术证据 —— 回答「**一条标注线上怎么成链**」。
  失效条件是标注本身没画。
- 本模块：**人给证据** —— 回答「**这条链是不是第 3 段墙**」。

前两者都是算法，本模块承载的是**业务判断**（哪段墙、第几个柜、叫什么名字）。
它不猜：人工给一条锚点（图框 / 投影轴 / 基线位置），本模块去链集合里找到那条链，
再把分段值**从图纸自动取回**。手填的只有"这是哪段墙"，尺寸一个都不手填 ——
这样每个数字都能回溯到某条 DIMENSION，审计时查得动。

## 为什么锚定表要外置成 JSON 而不是写进代码

亚振那份 SPEC 表里的 10 条墙段坐标是**这一单业务的**，不是算法常量。
写进代码 → 换一个项目就变成脏数据；写成 JSON 配置 → 同一套算法服务所有项目。

## 锚定表必须通过的两道校验

1. **基线对齐**：锚点的 base 与链的 base 必须在 `base_tol` 内 —— 不然锁的是别的墙。
2. **缺口必须为 0**：人工锚定过的墙段，图纸必须画全。若该链 `gap != 0`，
   说明这段墙本身漏画了标注，**报出来交人处理**，绝不自动补 ——
   F 阶段的价值就是「人工确认过的段不允许算法再猜」。
"""
import json
import os

DEFAULT_BASE_TOL = 2.0      # 与 cad_dim_chain.BASE_TOL_MM 同口径


def load_table(path):
    """读取锚定表 JSON。文件不存在返回 []（锚定是可选步骤，缺了不能阻断主流程）。

    文件格式（数组，每条一个墙段）：
      [{"name": "W-C1 左墙", "frame_idx": 3, "axis": 90, "base": 122940.92,
        "note": "SPEC表第1条"}]

    `base` 是标注线位置（水平标注=标注线 y；垂直标注=标注线 x），必须给。
    """
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except Exception as e:                                  # noqa: BLE001
        print("[锚定表] 读取失败 %s: %s" % (path, str(e)[:80]))
        return []
    if isinstance(data, dict):
        data = data.get("anchors") or data.get("segments") or []
    out = []
    for i, a in enumerate(data or []):
        if not isinstance(a, dict):
            continue
        try:
            base = float(a.get("base"))
        except (TypeError, ValueError):
            continue                                        # 没有 base 的锚点无法定位，丢弃
        out.append({"name": str(a.get("name") or ("锚点#%d" % (i + 1))),
                    "frame_idx": a.get("frame_idx"),
                    "axis": a.get("axis"),
                    "base": base,
                    "note": str(a.get("note") or "")})
    return out


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def match_chain(chain, anchor, base_tol=DEFAULT_BASE_TOL):
    """这条链是不是这个锚点。三项都必须对得上：

    ① 图框编号一致（不同图框的同一坐标不是一段墙）
    ② 投影轴一致（水平/垂直是两套尺寸，混了会张冠李戴）
    ③ 基线位置在 base_tol 内

    ★ 2026-11-17 修（"给了才比"的漏洞）：旧实现在链侧字段为 None 时**跳过该项检查**
    （`if af is not None and chain.frame_idx is not None`），于是锚点写了 frame_idx=3、
    而链压根归不到框（frame_idx=None）时，这条链反而**更容易**被认领 ——
    「锚点越具体，判定越松」，与 docstring 写的"三项都必须对得上"自相矛盾。
    现在：锚点给了该项，链侧就必须给得出相同值；给不出 = 对不上。
    """
    if not chain or not anchor:
        return False
    cb = _num(chain.get("base"))
    ab = _num(anchor.get("base"))
    if cb is None or ab is None or abs(cb - ab) > base_tol:
        return False
    af = anchor.get("frame_idx")
    if af is not None:
        cf = chain.get("frame_idx")
        if cf is None or int(af) != int(cf):
            return False
    aa = anchor.get("axis")
    if aa is not None:
        ca = chain.get("axis")
        if ca is None or int(aa) != int(ca):
            return False
    return True


def apply(chains, anchors, base_tol=DEFAULT_BASE_TOL):
    """把锚定表套到链集合上。

    返回：
      matched           [{anchor, chain_key, segments:[{lo,hi,value,cls}], span,
                         covered, gap, gap_ok}]  —— 分段值全部来自图纸，未手填
      unmatched_anchors [anchor]                   —— 图上找不到这条链（标注漏画/锚点写错）
      unmatched_chains  [chain_key]                —— 人工没认领的链（不作废，只是没有业务名）
      gap_alerts        [{anchor, chain_key, gap}] —— 锚定链有缺口，必须交人
    """
    chains = list(chains or [])
    matched, unmatched_anchors = [], []
    used = set()
    for a in (anchors or []):
        hit = None
        for c in chains:
            if c.get("key") in used:
                continue
            if match_chain(c, a, base_tol):
                hit = c
                break
        if hit is None:
            unmatched_anchors.append(a)
            continue
        used.add(hit.get("key"))
        gap = round(float(hit.get("span") or 0.0) - float(hit.get("covered") or 0.0), 2)
        matched.append({
            "anchor": a,
            "chain_key": hit.get("key"),
            "frame_idx": hit.get("frame_idx"),
            "axis": hit.get("axis"),
            "base": hit.get("base"),
            "span": round(float(hit.get("span") or 0.0), 2),
            "covered": round(float(hit.get("covered") or 0.0), 2),
            "gap": gap,
            "gap_ok": abs(gap) <= base_tol,
            # 分段值原样取回：每个数字都能追到某条 DIMENSION
            "segments": [{"lo": s.get("lo"), "hi": s.get("hi"),
                          "value": s.get("value"), "cls": s.get("cls"),
                          "text": s.get("text")} for s in (hit.get("segs") or [])],
        })
    gap_alerts = [{"anchor": m["anchor"], "chain_key": m["chain_key"], "gap": m["gap"]}
                  for m in matched if not m["gap_ok"]]
    unmatched_chains = [c.get("key") for c in chains if c.get("key") not in used]
    return {"matched": matched, "unmatched_anchors": unmatched_anchors,
            "unmatched_chains": unmatched_chains, "gap_alerts": gap_alerts,
            "n_matched": len(matched), "n_gap_alert": len(gap_alerts)}

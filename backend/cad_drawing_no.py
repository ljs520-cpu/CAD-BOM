# -*- coding: utf-8 -*-
"""图号 = 来源记录（★ 2026-11-09 重写口径）。

核心口径
------------------------------------------------
图号不是产品编号，而是「这个部件从哪个图框抓出来的」来源记录：
  · 图框有真图号（含多个图框共用同一号）→ 直接用，不再重编。
    来源相同号就相同，图号可重复。
  · 图框没有图号 → 用产品名（name）生成图号，目的仍是记录来源；
    产品名重复加 -2/-3；产品名也没有用「未编号」。
  · 部件行的 drawing_no 直接继承所属图框的 drawing_no。

历史口径（2026-10-29，已废弃）
------------------------------------------------
旧逻辑用订单号+序号（TS2026010312-01）或 GEN-01 补号，并把共用编号重编。
这把图号当成了产品编号，与「图号=来源记录」的业务口径不符，已重做。
"""
import re

# 标题栏里「能当批次基号」的栏位名（值必须是字母+数字形态，中文工程名不要）
_ORDER_LABELS = ("订单号", "订单编号", "客户订单号", "合同号", "合同编号",
                 "工程编号", "工程号", "项目编号", "项目号", "任务号", "批次号")
# 字母前缀 + 6~14 位数字：TS2026010312 / SO2026001 / PO12345678
# ★ 2026-10-29 边界口径修正：**不能用 \b**。中文字符在 Unicode 里算「单词字符」，
#   「门TS2026010312无锡…」这种文件名里 \b 根本不成立 → 旧写法只抓到尾巴数字
#   2026010312（丢字母前缀），补出来的图号与图纸上的订单号对不上。
#   改成「左右都不挨 ASCII 字母数字」的环视：中文/标点都算边界。
_ORDER_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,4}\d{6,14})(?![A-Za-z0-9])")
# 纯数字长串（无锡26040271 这种没有字母前缀的工程号）
# 同样不用 \b；但要求左右不挨 ASCII 字母数字 —— 否则 "TS2026010312" 会退化成
# 只有数字段的 "2026010312"（丢前缀=与图纸印的号不一致）。
_DIGITS_TOKEN_RE = re.compile(r"(?<![\dA-Za-z])(\d{7,14})(?![\dA-Za-z])")
# 整条文字就是一个编号（TS2026010312 / FBSA2A24006 / 2-2-102 这类不算：见 _value_token）
_PURE_CODE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:[-_/][A-Za-z0-9]+)*$")
# YYYYMMDD —— 标题栏日期栏的值，绝不能当工程号/订单号
_DATE8_RE = re.compile(r"^(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])$")
# 我们补出来的图号基于产品名（见 mint_from_products），不再用 GEN 前缀


def _norm(s):
    """栏位名归一：去空白、去尾部冒号（图森标题栏「订单号：」带全角冒号）。"""
    return re.sub(r"\s+", "", str(s or "")).rstrip("：:").strip()


def _value_token(s):
    """把标题栏「值」压成一个能当基号的 ASCII 串；不像编号返回 ""。

    实测门单标题栏：订单号：无锡26040271（中文前缀 + 工程号）、
    文件名 门TS2026010312无锡26040271…（字母前缀订单号）。
    取值优先级：字母前缀+长数字（TS2026010312）→ 整条就是一个编号
    （FBSA2A24006）→ 中文前缀里的 7~14 位数字段（无锡26040271 → 26040271）。
    刻意不收的：中文工程名（建发青江悦府2-2-102 的「2-2-102」是楼户号不是编号）、
    日期（20261029）、尺寸（2400）。
    """
    t = str(s or "").strip()
    if not t:
        return ""
    m = _ORDER_TOKEN_RE.findall(t)
    if m:
        return max(m, key=len)
    if _PURE_CODE_RE.match(t) and len(t) >= 5 \
            and sum(ch.isdigit() for ch in t) >= 3 and not _DATE8_RE.match(t):
        return t
    d = _DIGITS_TOKEN_RE.findall(t)
    if len(d) == 1 and not _DATE8_RE.match(d[0]):
        return d[0]
    return ""


def pos_items(texts):
    """layer2 / 图框文字 → [(x, y, 文本), ...]（无坐标的记 None，仍参与纯文本判据）。

    坐标口径同 cad_frame_role.text_xy：preprocess 后的文字只有 pos=[x,y]，
    没有 x/y/cx 这些键 —— 按 x/y 取值会恒空。
    """
    try:
        from backend.cad_frame_role import text_xy as _txy
    except Exception:                                       # noqa: BLE001
        _txy = None
    out = []
    for t in texts or []:
        if isinstance(t, dict):
            s = str(t.get("text") or t.get("content") or "").strip()
            xy = _txy(t) if _txy else None
        else:
            s = str(t or "").strip()
            xy = None
        if s:
            out.append((xy[0] if xy else None, xy[1] if xy else None, s))
    return out


def _triples(items):
    """统一成 [(x, y, 文本), ...]：接受 (x,y,文本) 三元组、layer2 文字 dict、或纯字符串。"""
    out = []
    for it in items or []:
        if isinstance(it, (list, tuple)) and len(it) >= 3:
            out.append((it[0], it[1], str(it[2] or "").strip()))
        elif isinstance(it, dict):
            out.extend(pos_items([it]))
        else:
            s = str(it or "").strip()
            if s:
                out.append((None, None, s))
    return [t for t in out if t[2]]


def _looks_like_label(s):
    """这串文字像不像「栏目标签」（命中栏位名表或以冒号结尾）——用于竖排配对时判断
    「标签与值之间是否夹了别的栏目」（口径同 cad_frames._is_label_like）。"""
    t = str(s or "").strip()
    return bool(t) and (_norm(t) in _ORDER_LABELS or t.endswith(("：", ":")))


def order_no_from_items(items):
    """从「带坐标的标题栏文字」里认批次基号 —— 支持图森那种**值在标签正下方**的竖排写法。

    ★ 坐标系坑（2026-10-29 修正）：CAD 的 y 向上，「值写在标签下方」意味着
      **值的 y 更小**，所以竖向距离必须算成 `dy = ly - vy`（正值才是在下方）。
      曾经写成 `dy = y - ly` → 竖排永远配不上，只能退到「唯一 token」兜底。
      配对口径与 cad_frames._pair_value_below 同源：不向左越界（-20）、向右不超过
      栏宽、标签与值之间不夹别的栏目标签（夹住说明那是下一栏的值）。
    横排（值在标签右侧同一行）也认。全都没坐标 → 退化成「有标签 + 框内唯一编号 token」。
    """
    its = _triples(items)
    labs = [(x, y, s) for (x, y, s) in its if _norm(s) in _ORDER_LABELS]
    for lx, ly, lab in labs:
        if lx is None or ly is None:
            continue
        best = None
        for x, y, s in its:
            if x is None or y is None or _looks_like_label(s):
                continue
            tok = _value_token(s)
            if not tok:
                continue
            dx = x - lx
            dy = ly - y                             # 正值 = 值在标签下方（CAD y 向上）
            # 竖排：值在标签正下方，且中间不夹别的栏目标签
            vert = (-20.0 <= dx <= 300.0 and 0 < dy <= 800.0
                    and not any(y < iy < ly and -20.0 <= ix - lx <= 300.0
                                and _looks_like_label(is_)
                                for (ix, iy, is_) in its))
            # 横排：值在标签右侧、同一行
            horiz = (0.0 <= dx <= 1200.0 and abs(dy) <= 60.0)
            if not (vert or horiz):
                continue
            score = (0 if vert else 1, dy if vert else abs(dy))
            if best is None or score < best[0]:
                best = (score, tok)
        if best:
            return best[1]
    # 无坐标兜底：标签在 + 全框只有一个像编号的 token。
    # ★ 只在**这条输入根本没有坐标**时用（例如逐帧 VLM 现场拼的纯文字列表）。
    #   有坐标却没配上，说明「标签与值之间夹了别的栏目」或值不在栏位附近 ——
    #   这时再按「唯一 token」硬给，等于把下一栏的值偷来当订单号（与
    #   cad_frames._pair_value_below 的「不跨栏」铁律相悖），宁可返回空。
    if labs and not any(x is not None and y is not None for (x, y, _s) in its):
        toks = {_value_token(s) for (_x, _y, s) in its}
        toks.discard("")
        if len(toks) == 1:
            return toks.pop()
    return ""


def mint_from_products(products, src_path="", log=None):
    """★ 2026-11-09 重写：图号本质是「来源记录」，不是产品编号。

    规则：
    1. 图框有真图号（含多个图框共用同一号）→ 一律保留，不再重编。
       部件从哪个图框抓出来就挂那个图框的号；来源相同号就相同，图号可重复。
    2. 图框无图号 → 用产品名（name）生成图号，目的仍是记录来源。
    3. 产品名重复 → 加序号 -2/-3...
    4. 产品名也没有 → 用「未编号」+序号。

    幂等：补过的行带 drawing_no_generated 标，再跑不重编。
    """
    if not products:
        return products
    kept = [p for p in products
            if p.get("_not_product") is not True
            and p.get("is_product", True) is not False]
    if not kept:
        return products

    # 收集所有已占用的图号（真号 + 已补号）
    used = set()
    for p in products:
        no = str(p.get("drawing_no") or "").strip()
        if no:
            used.add(no)

    todo = []
    for p in products:
        if p.get("drawing_no_generated") and str(p.get("drawing_no") or "").strip():
            continue  # 已补过，幂等
        no = str(p.get("drawing_no") or "").strip()
        if no:
            continue  # 真图号，保留（含共用）
        if p in kept:
            todo.append(p)

    if not todo:
        return products

    assigned = []
    for p in todo:
        nm = str(p.get("name") or "").strip()
        base = nm or "未编号"
        # 清理文件名/图号里不安全的字符
        base = re.sub(r'[\\/:*?"<>|]', "", base).strip() or "未编号"
        cand = base
        n = 1
        while cand in used:
            n += 1
            cand = f"{base}-{n}"
        p["drawing_no"] = cand
        p["drawing_no_generated"] = True
        p["drawing_no_src"] = "产品名兜底(来源记录)"
        used.add(cand)
        assigned.append((cand, p.get("name") or ""))

    if log is not None:
        log.append("[补图号] %d 个产品图框无图号 → 按产品名补来源号：%s"
                   % (len(assigned),
                      "、".join(no for no, _ in assigned[:6])
                      + ("…" if len(assigned) > 6 else "")))
    return products


def frame_texts_of(frame, texts, with_pos=False):
    """按图框裁出框内文字。with_pos=False → 字符串列表；True → [(x, y, 文本), ...]。

    给「拼 products 同构列表 + 认标题栏基号」用（biz_cad_recognize 逐帧 VLM 那条路）。
    口径同 cad_frame_role.frame_texts（pos=[x,y] 优先），惰性导入避免循环依赖；
    导入失败时退化成「不按框过滤、只把文字收下来」，坐标记 None（仍可走无坐标兜底判据）。
    """
    try:
        from backend.cad_frame_role import frame_texts as _ft
        trs = [(x, y, s) for (x, y, s) in _ft(texts, frame)]
    except Exception:                                       # noqa: BLE001
        trs = [(None, None, str(t.get("text") or t.get("content") or "").strip())
               for t in (texts or []) if isinstance(t, dict)]
        trs = [t for t in trs if t[2]]
    return trs if with_pos else [s for (_x, _y, s) in trs]

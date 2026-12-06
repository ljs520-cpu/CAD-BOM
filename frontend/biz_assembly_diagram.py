# -*- coding: utf-8 -*-
"""总装图三维示意图 —— DWG 总装 BOM → OpenCASCADE 搭建 → AI 补缺 → 三种示意图。

为什么单独成模块
----------------
BOM 页（总装图）此前只有树表和图纸大图，**看不到「这些东西装起来长什么样」**。
本模块把已解析的总装图 BOM 变成可看的结构示意：

    ① 读库：cad_parse_result 的部件行 + 装配结构（含 product_prefix / 层级 / 规格）；
    ② 归一：规格串（1621x157x14）与 outline_mm/thickness_mm → 长宽厚；按产品去重；
    ③ AI 补缺：**只补缺失尺寸与板件朝向**，已有尺寸绝不改写，补不到就留空不建模；
    ④ 布局：按装配层级分层、层内货架式排布，确定性（同一 BOM 必得同一张图）；
    ⑤ OpenCASCADE 搭建：CadQuery/OCP 逐件实体/圆管 → Compound → 导出 STEP + STL；
    ⑥ 渲染：PIL 画轴测 / 爆炸 / 三视图（带件号图例、材料色、AI 标记）；
    ⑦ 复用 biz_3d_reconstruct 导出 GLB + 自包含 three.js 预览页（可旋转/爆炸/显隐）。

性能
----
· 结果按「BOM 内容 + 源图 mtime + 是否用 AI + 模型」签名落盘，重复点按钮毫秒级命中；
· 同一签名并发请求单飞（一个线程搭 OpenCASCADE，其余等结果），不会重复起 OCCT；
· OpenCASCADE 只搭一次（STEP/STL 已存在即复用），三种示意图共用同一份布局；
· AI 结果随签名缓存，BOM 不变不会重复调模型。

兼容
----
纯新增模块；不改任何既有解析 / 算价 / 三维重建链路。OpenCASCADE 或 VLM 不可用时
分别降级为「轻量渲染」与「仅确定性布局」，并在结果里如实标注，不静默造假。
"""
import os
import re
import io
import sys
import glob
import json
import math
import time
import shutil
import hashlib
import logging
import tempfile
import threading
import subprocess

_log = logging.getLogger(__name__)

from common.num_parse import to_finite
from common.app_paths import UPLOAD_DIR

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

try:
    from common.app_config import export_dir as _export_dir
    OUT_DIR = os.path.join(_export_dir(), "装配示意图")
except Exception:                                            # noqa: BLE001 —— 配置异常回落原布局
    OUT_DIR = os.path.join(HERE, "导出", "装配示意图")
os.makedirs(OUT_DIR, exist_ok=True)

# 布局/轮廓口径版本。缓存命中必须同时比对 BOM 签名与本版本号：
# 只比文件是否存在会把旧代码/旧 BOM 出的图继续端给前端（底板/轮廓改动永远不生效）。
# v23（2026-11-27）：软体沙发按产品级品类走软包语义布局，不再误入柜体板件布局。
# v25（2026-11-28）：上下铁架床补梯子/楼梯（BTT1174-15 普通文字明细表 → 2 立管 + 2 横管）。
# v26（2026-11-28）：梯子按图面改为前侧框内侧、跨上下床面；不再落地面/床尾正中。
# v27（2026-11-28）：梯子外移到床尾前侧（X=L-260），仍沿 XZ 平面。
# v28（2026-11-28）：恢复床尾端 YZ 平面（横管跨床宽），底端仍落上下床面。
# v29（2026-11-29）：材料行「刨花板 t=18 / 封边条」不再重复建盒；8 扇门副本归位为 2 扇。
# v30（2026-11-29）：`材料` 分类按用户口径整体不建模；仅保留功能五金，且强制用示意截面。
ASM_VERSION = "asm-v30"

__all__ = ["build", "load_record", "resolve_drawing", "parse_dims", "normalize_parts",
           "layout", "OUT_DIR", "VIEWS", "_is_soft_sofa", "_layout_upholstered_sofa"]

VIEWS = {
    "iso": "轴测示意图",
    "explode": "爆炸示意图",
    "threeview": "三视图",
}

# 输出文件名只含 ASCII：md5(key) + 内容签名，避免中文/空格进 URL
_FILE_EXT = (".png", ".json", ".glb", ".glb.gz", ".html", ".step", ".stl", ".geom.json")

# ── 部件筛选 ─────────────────────────────────────────────────────────
_SKIP_CATS = {"材料", "原材料", "标准件", "外购标准件"}
# ★ 2026-11-29（用户口径「材料不会被弄进来，它都是加工的材料，尺寸都会很大」）：
#   BOM 的 `材料` 分类是下料/加工用的原板、封边条、包装等，不是柜体实体；
#   哪怕名字里带「板」、尺寸像 1500×550×18，也不能进 3D —— 大板会把柜体拉长。
#   唯一例外：铰链/拉手/门吸等功能五金（BOM 也归材料），由
#   `_accessory_schematic` 用示意截面保留，用户仍能在三维里看到。
#   成品板件（顶板/侧板/门板/层板…）在 BOM 里是「板件」分类，不受此规则影响。
# 纯紧固件：图纸不标外形、3D 无可示意几何，无尺寸时直接跳过（不计入缺尺寸板件）。
_FASTENER_RE = re.compile(r"(螺钉|螺栓|螺母|垫圈|铆钉|销轴|卡簧|挡圈|脚套|管塞|管套|"
                          r"弹簧|垫块|扎带|胶水|胶条|标牌)", re.I)
# ★ 2026-11-24（用户实报「加的五金都消失了」）：柜体功能五金（铰链/拉手/门吸/滑轨…）
#   在 BOM 里只有名称+数量、图纸不标尺寸，但它们是要在 3D 上看得到的装配件 ——
#   不再当紧固件丢弃，改由 `_accessory_schematic` 补示意截面后进柜体布局摆位。
_HW_FITTING_RE = re.compile(
    r"(拉手|铰链|合页|门吸|滑轨|导轨|底脚|脚垫|脚钉|层板托|层板夹|隔板托|"
    r"三合一|连接件|角码|预埋五金|预埋件|连接铁片|吊码|衣通|拉直器|五金)", re.I)

# ── 尺寸解析 ─────────────────────────────────────────────────────────
_DIM_RE = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:x|X|×|\*)\s*(\d+(?:\.\d+)?)"
    r"(?:\s*(?:x|X|×|\*)\s*(\d+(?:\.\d+)?))?(?![\d.])")
# ★ 2026-11-06（Module Sofa-Seat 实测）：管/型材规格是「截面×截面×壁厚t×长度L」，
#   例如 `20*30*1.2t*660L`（矩形管 20×30、壁 1.2、长 660）、`%%C50*30L`（Ø50 长 30）。
#   旧实现只抓前 3 个数字 → 660L 被整条丢掉，再把 1.2 当「数量」补成 18mm 厚，
#   一根 660mm 的管变成 30×20×18 的小方块 —— 整张沙发塌成一堆碎砖。
#   所以先单独认「带单位后缀」的三个数：L=长度轴、t=壁厚/板厚、%%C/Ø=直径。
_LEN_RE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*[Ll](?![A-Za-z])")
_THK_RE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*[Tt](?![A-Za-z])")
_DIA_RE = re.compile(r"(?:%%[cC]|[Øø∅φΦϕ⌀])\s*(\d+(?:\.\d+)?)")
_ROD_RE = re.compile(r"(圆棒|丝杆|螺杆|轴|管|杆|棒|钢丝绳)", re.I)
_UPRIGHT_RE = re.compile(r"(立柱|立板|侧板|前板|后板|挡板|门板|围板|背板|竖板|"
                         r"支腿|腿|支架|肋板|隔板|夹板|连接板|筋板)", re.I)
# 名称明确是「水平铺开」的板：即使长宽比很大也不立起来（台面、底板、搁板…）
_FLAT_RE = re.compile(r"(台面|面板|底板|底座|顶板|搁板|层板|床板|座板|托盘|横梁|横板|"
                      r"盖板|垫板)", re.I)

_MAX_DIM = 20000.0
_MIN_DIM = 0.2
# ★ 2026-11-23（用户报「3D 尺寸跟图纸对不上」）：家具单块板件单边极难超过 6m。
#   实测 test001 图纸 DB 里是干净的 723×454×18，但 3D 树显示成 7318×454×P218
#   —— 数字与材质码粘连时 parse_dims 会忠实接受 7318（< _MAX_DIM 20000 不拦）。
#   这里加一道**宽松**护栏：超 6m 的裸值视为可疑，拒绝该分支回退 outline/标缺尺寸；
#   不影响真·大板（<6m）与明确型材 L 后缀（那些走 parse_profile_spec 分支）。
_PLAUSIBLE_PANEL_MAX = 6000.0
# ★ 2026-10-30：规格串第三值是「数量」时（整装订单常见），厚度缺省按 18mm 示意。
#   只在 thick_note 里如实说明，不冒充图纸标注的厚度。
_DEFAULT_THICK = 18.0


def _norm(s):
    return re.sub(r"\s+", "", str(s or "")).strip().upper()


def _num(v, default=None):
    """转 float 且必须有限（inf/nan → default）。

    ★ 2026-11-11 收口到 common/num_parse.to_finite；几何坐标里混进 inf/nan
      会让后续所有 BBox 计算静默变成 nan，必须在入口挡掉。
    """
    return to_finite(v, default)


def _obj_field(v):
    """字段容错：dict 原样返回；JSON 字符串解析成 dict；其余（含说明文字）返回 {}。

    ★ 2026-11-27（用户实报「图片没法生成示意图和交互三维」）：
      图片/VLM 链路的 `dim_evidence` 是**人读的尺寸依据说明字符串**
      （如「单张照片无绝对比例尺…」），而 CAD 链路是 dict（带 axes）。
      normalize_parts 旧代码一律当成 dict 调 `.get("axes")` →
      AttributeError: 'str' object has no attribute 'get'，示意图和 3D 全部 8% 失败。
      这里统一容错；字符串说明仍作为证据参与圆角规则，不直接丢弃。
    """
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v.strip():
        try:
            obj = json.loads(v)
            return obj if isinstance(obj, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def parse_profile_spec(spec):
    """型材/管件规格串 → {"dims":[...], "thick":t, "length":L, "dia":D}（认不出留 None）。

    ★ 2026-11-06（Module Sofa-Seat 实测，用户报「连沙发的形状都没」）：
      这份图的核心件全是管/板混排的工艺规格：
        `20*30*1.2t*660L`  矩形管 截面20×30 壁1.2 长660
        `20*20*0.8t*715L`  方管   截面20×20 壁0.8 长715
        `115*115*3.0t`     钣金板 115×115 厚3.0
        `%%C50*30L`        圆管   Ø50 长30（%%C 是 AutoCAD 的 ⌀ 转义）
      旧 parse_dims 只吃前 3 个裸数字 → 长度 660L 整条丢掉、`1.2` 又被当「数量」
      补成 18mm 厚 → 660mm 长的管变成 30×20×18 的小方块，整张沙发塌成碎砖。
      本函数把 L / t / ⌀ 单独认出来，交给调用方拼 [截面1, 截面2, 长度] 的真实包围盒。
    返回的 length/thick/dia 是「规格里写明的」，没写就是 None（绝不猜）。
    """
    s = str(spec or "").strip()
    out = {"dims": [], "thick": None, "length": None, "dia": None}
    if not s:
        return out
    m = _DIA_RE.search(s)
    if m:
        out["dia"] = _num(m.group(1))
    m = _THK_RE.search(s)
    if m:
        out["thick"] = _num(m.group(1))
    m = _LEN_RE.search(s)
    if m:
        out["length"] = _num(m.group(1))
    # 裸数字：只取不在 L/t/⌀ 后缀里的（避免 660L 又进 dims）
    rest = _LEN_RE.sub(" ", _THK_RE.sub(" ", _DIA_RE.sub(" ", s)))
    for tok in _DIM_RE.finditer(rest):
        for g in tok.groups():
            v = _num(g)
            if v is not None:
                out["dims"].append(v)
    return out


def parse_dims(spec, name="", outline=None, thickness=None):
    """规格 → (raw_dims, complete)；解析不出返回 (None, False)。

    raw_dims 口径统一为 [长, 宽, 厚]（长度取平面内较大者），方便后续按朝向换轴：
      · 规格串三值「1621x157x14」优先（BOM 标题栏口径，借图时也以本件规格为准）；
      · outline_mm {L,W} + thickness_mm 次之（解析期几何量算，缺规格时兜底）；
      · 两值「10x858.5」只在名称像棒/管时成立（直径×长度），否则厚度留空等 AI 补。
    complete=False 表示还缺「厚」，AI 只允许补这一空位。

    ★ 2026-11-06：管/型材规格（`20*30*1.2t*660L` / `115*115*3.0t` / `%%C50*30L`）
      先走 parse_profile_spec —— 这条分支认「截面 + 壁厚 + 长度」四段式，
      输出 [截面长, 截面宽, 长度]（长度进第三位，物流上就是「管长」那一维）。
      不这样做会把 660L 丢掉、把 1.2 当数量补 18mm，管件直接消失。
    """
    s = str(spec or "").strip()
    if s:
        prof = parse_profile_spec(s)
        # 明确写了长度 L 的（管/型材/棒）→ 第三维是长度，不是厚度
        if prof["length"] and prof["length"] >= 1.0 and _sane([prof["length"]]):
            sec = [v for v in prof["dims"] if v and _sane([v])]
            if prof["dia"] and _sane([prof["dia"]]):
                # 圆管：截面 = 直径（外径），长度进第三位
                d = prof["dia"]
                return [d, d, prof["length"]], True
            if len(sec) >= 2:
                a, b = sec[0], sec[1]
                return [max(a, b), min(a, b), prof["length"]], True
            if len(sec) == 1:
                # `33.4*185L` 这种单截面 + 长度：截面按方形示意
                d = sec[0]
                return [d, d, prof["length"]], True
        # 只有壁厚 t（钣金/板）：截面两维 + 厚度
        if prof["thick"] and prof["thick"] >= 0.5 and len(prof["dims"]) >= 2:
            a, b = prof["dims"][0], prof["dims"][1]
            if _sane([a, b, prof["thick"]]):
                return [max(a, b), min(a, b), prof["thick"]], True
    if s and not re.match(r"^[A-Za-z]", s):
        m = _DIM_RE.search(s)
        if m:
            vals = [float(x) for x in m.groups() if x]
            # ★ 2026-11-23：数字与材质码粘连会产生 7318 这类假值（真实板材 723）。
            #   板件单边 >6m 视为不可信 → 不走本分支，回落 outline / 标缺尺寸（宁缺勿错）。
            if any(v > _PLAUSIBLE_PANEL_MAX for v in vals):
                vals = []
            if len(vals) == 3 and _sane(vals):
                a, b, c = vals
                return [max(a, b), min(a, b), c], True
            if len(vals) == 2 and _sane(vals):
                a, b = vals
                if _ROD_RE.search(name or ""):
                    d = min(a, b)
                    return [max(a, b), d, d], True
                return [max(a, b), min(a, b), None], False

    L = _num(outline.get("L")) if isinstance(outline, dict) else None
    W = _num(outline.get("W")) if isinstance(outline, dict) else None
    T = _num(thickness)
    if L and W and T and _sane([L, W, T]):
        return [max(L, W), min(L, W), T], True
    return None, False


def _sane(vals):
    for v in vals:
        v = _num(v)
        if v is None or v < _MIN_DIM or v > _MAX_DIM:
            return False
    return True


def _apply_orient(raw, orient):
    """[长,宽,厚] + 朝向 → 三维尺寸 [x, y, z]（z 向上）。

    flat=平放板（厚在 z）、upright=立板（长边立起 → 高=长、宽=原宽、厚=进深）、
    rod=棒料沿 x。
    ★ 2026-10-22：upright 旧实现 [a, c, b] 把长边留在 X、只把宽度抬到 Z，985×91 的
      立柱板被画成「985 宽 × 91 高」的横条，和总装图（985 高、竖立）完全对不上。
      立板必须让**长边进 Z**：[宽, 厚, 长]。
    """
    a, b, c = (_num(raw[0]), _num(raw[1]), _num(raw[2]))
    if not (a and b and c) or not _sane([a, b, c]):
        return None
    a, b, c = max(a, b), min(a, b), c
    o = str(orient or "").lower()
    if o == "rod":
        # 长度 = 三值最大；截面取另两值的最小
        d = min(a, b, c)
        return [max(a, b, c), d, d]
    if o == "upright" and c <= 0.75 * b:
        return [b, c, a]
    return [a, b, c]


def _guess_orient(name, raw):
    n = name or ""
    if _ROD_RE.search(n):
        return "rod"
    a = _num(raw[0]) if len(raw) > 0 else None
    b = _num(raw[1]) if len(raw) > 1 else None
    c = _num(raw[2]) if len(raw) > 2 else None
    if not (a and b and c):
        return "flat"
    a, b = max(a, b), min(a, b)
    if _UPRIGHT_RE.search(n) and c <= 0.75 * b:
        return "upright"
    # 形态兜底（不看名字也能判）：长宽比 ≥4 且厚度薄 → 长条板立着用。
    # 总装图里的前/后夹板、连接板等多为此类；台面/底板等由 _FLAT_RE 优先压回平放。
    if not _FLAT_RE.search(n) and c <= 0.6 * b and a >= 4.0 * b:
        return "upright"
    return "flat"


# ── 颜色：材料优先（不锈钢银灰 / 橡胶深灰 / 尼龙米白），未知按序取色 ──
_MAT_COLORS = [
    ("不锈钢", "#C3C8CF"), ("316", "#C3C8CF"), ("304", "#CBD0D7"),
    ("碳钢", "#8E969F"), ("Q235", "#8E969F"), ("铁", "#7F878F"),
    ("铝", "#D9DDE2"), ("AL", "#D9DDE2"),
    ("橡胶", "#41454B"), ("TPR", "#474B51"), ("硅胶", "#5A6068"),
    ("尼龙", "#E4D8BE"), ("PA6", "#E4D8BE"), ("PE", "#EDEDED"), ("POM", "#F2F2F2"),
    ("铜", "#C08A4E"), ("黄铜", "#C9A238"),
]
_PALETTE = ["#8FA9C4", "#A8BDD1", "#C9A227", "#C98E5A", "#9BB59A",
            "#B39BC4", "#7FA8A3", "#C78686", "#9C9C9C", "#6F8FAF"]


def _color_for(material, idx):
    m = _norm(material)
    for k, c in _MAT_COLORS:
        if k.upper() in m:
            return c
    return _PALETTE[idx % len(_PALETTE)]


def _hex_rgb(h):
    h = (h or "#999999").lstrip("#")
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    try:
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except Exception:                                        # noqa: BLE001
        return 153, 153, 153


def _shade(rgb, k):
    return tuple(max(0, min(255, int(v * k))) for v in rgb)


# ── 读记录 / 找源图 ──────────────────────────────────────────────────
def load_record(key):
    from backend.dal.biz_parse_persist import db_load_parse
    return db_load_parse(key) or {}


def resolve_drawing(key, rec):
    """找源 DWG/DXF：记录 pdf_path → result_root 同名文件 → 上传目录。找不到返回 ''。"""
    cand = str((rec or {}).get("pdf_path") or "").strip().strip('"')
    if cand and os.path.isfile(cand) and cand.lower().endswith((".dwg", ".dxf", ".pdf")):
        return cand
    stems = [key]
    s2 = re.sub(r"\.(dwg|dxf)$", "", key, flags=re.I)
    if s2 and s2 != key:
        stems.append(s2)
    try:
        from backend import engine_bom as _m
        root = _m.CONFIG.get("result_root", "")
        if root and os.path.isdir(root):
            from business_logic.biz_cad_recognize import find_dwg_source
            got = find_dwg_source(key, stems, root)
            if got:
                return got
    except Exception:                                        # noqa: BLE001
        pass
    for d in (UPLOAD_DIR, os.path.join(tempfile.gettempdir(), "cad_bom_uploads")):
        if not (d and os.path.isdir(d)):
            continue
        for st in stems:
            # ★ 2026-11-08（用户实报 M25 铁架棚斜撑/铁管位置不对）：篷房/钢架源文件是 PDF，
            #   旧列表只找 .dwg/.dxf → 上传目录里的 PDF 找不到 → 框架装配桥失效、回退家具布局。
            for ext in (".dwg", ".dxf", ".pdf"):
                p = os.path.join(d, st + ext)
                if os.path.isfile(p):
                    return p
    return ""


# ── 归一：筛选 / 去重 / 层级 / 深度 ─────────────────────────────────
def _is_product_container(p, rec, name, raw):
    """判断一行是不是「产品/柜体外形」容器，而不是一块真实板件。

    实测：`test` 的 BOM 第一行是「餐边柜 600×280×1450」，part_no 正好是
    整张记录的 product_no；它不是板，而是整柜外形。旧 normalize 把它当
    普通部件建盒，同时把没有 product_prefix 的真板件归到「通用」，于是
    同一套餐边柜被拆成 K03 + 通用两套、并排出现两个三维体。
    """
    if not name or not raw or len(raw) < 3:
        return False
    # ★ 2026-11-26：`镜柜柜体 / 地柜柜体` 这类「整柜外形行」一律当容器（只作包络，不建盒）——
    #   它的三维就是整柜外框，建盒会把里面所有真实板件盖住（三维只剩两个大盒子，跟图对不上）。
    #   旧判据要求 name == product_name，但这类 BOM 的 product_name 是空的 → 判不出来。
    if re.search(r"(柜体|柜身)$", name):
        return True
    pn = _norm(str(rec.get("product_name") or ""))
    if not pn or _norm(name) != pn:
        return False
    if str(p.get("parent") or "").strip():
        return False
    if str(p.get("category") or "").strip() in ("板件", "部件", "五金", "材料", "原材料"):
        return False
    pno = str(p.get("part_no") or "").strip()
    rno = str(rec.get("product_no") or "").strip()
    if pno and rno and pno != rno:
        return False
    return True


def _doc_text(rows):
    """把整份 BOM 的备注/说明拼起来，供「对称件」规则找上下文。

    ★ 2026-11-23（test 实测）：连接铁片本行只写「不锈钢色」，真正说明
      「后方增加预埋件，增加左右组合连接铁片」写在**侧板**行。只在单行找，
      就会把左右两片漏成一片。这里允许从整份 BOM 的备注取上下文，但只用于
      **明确写了左右/两侧/对称** 的件，不按同名件瞎推。
    """
    out = []
    for p in (rows or []):
        for k in ("remark", "spec_note", "detail", "name", "spec", "part_no"):
            v = p.get(k)
            if v:
                out.append(str(v))
        ex = p.get("extra_json")
        if isinstance(ex, dict):
            out.append(json.dumps(ex, ensure_ascii=False)[:1200])
    return "\n".join(out)


def _symmetry_count(name, text):
    """只在图面/备注**明确写了对称**时返回 2；否则 None。

    支持的用户口径（「相同东西不需要重复标注」）：
      · 左右 / 两侧 / 对称 / 双面 / 各一；
      · 数量前缀 2-M6、2×、2 件、左右组合。
    没有这些字样的同名件一律不自动翻倍 —— 宁可少画一片，也不凭空造第二片。
    """
    t = str(text or "")
    n = str(name or "")
    if n and n in t:
        # 只取「这件名称」附近 60 字，避免整份 BOM 里别处的「左右」误命中。
        near = []
        for m in re.finditer(re.escape(n), t):
            near.append(t[max(0, m.start() - 60):m.end() + 60])
        t = "\n".join(near) or t
    if re.search(r"(?<!\d)2\s*[-*×xX]\s*(?:M|m)\s*\d", t):
        return 2
    if re.search(r"(左右|两侧|双边|对称|双面|各一|左右组合)", t):
        return 2
    return None


def _round_rect_profile(u_len, v_len, r, corners, n=8):
    """指定角位倒圆的矩形轮廓 → part_profile dict。

    面内 u∈[0,U]、v∈[0,V]，逆时针；corners 为需倒圆的角位集合，取值
    ``u0v0 / u1v0 / u1v1 / u0v1``（u0=左/下沿，u1=右/上沿，v0=下/后沿，
    v1=右/前沿，具体指向由调用角色按面内轴序确定）。轮廓不可用 → None。
    """
    import math
    U, V = float(u_len), float(v_len)
    r = float(r or 0)
    if U <= 1e-6 or V <= 1e-6 or r <= 1e-6:
        return None
    r = min(r, U / 2.0, V / 2.0)
    c = set(corners or [])

    def _arc(cu, cv, a0, a1):
        seg = []
        for i in range(n + 1):
            t = a0 + (a1 - a0) * i / n
            seg.append([round(cu + r * math.cos(t), 2),
                        round(cv + r * math.sin(t), 2)])
        return seg

    pts = []
    # 底边 v=0：左 → 右
    pts.append([r if "u0v0" in c else 0.0, 0.0])
    pts.append([U - r if "u1v0" in c else U, 0.0])
    if "u1v0" in c:
        pts += _arc(U - r, r, -math.pi / 2.0, 0.0)          # 右下
    # 右边 u=U：下 → 上
    pts.append([U, V - r if "u1v1" in c else V])
    if "u1v1" in c:
        pts += _arc(U - r, V - r, 0.0, math.pi / 2.0)      # 右上
    # 顶边 v=V：右 → 左
    pts.append([r if "u0v1" in c else 0.0, V])
    if "u0v1" in c:
        pts += _arc(r, V - r, math.pi / 2.0, math.pi)      # 左上
    # 左边 u=0：上 → 下
    pts.append([0.0, r if "u0v0" in c else 0.0])
    if "u0v0" in c:
        pts += _arc(r, r, math.pi, math.pi / 2.0)          # 左下
    clean = []
    for q in pts:
        if clean and abs(clean[-1][0] - q[0]) <= 1e-6 and abs(clean[-1][1] - q[1]) <= 1e-6:
            continue
        clean.append(q)
    try:
        from common.part_profile import from_points
        return from_points(clean, source="rule_round_corner", has_arc=True)
    except Exception:                                # noqa: BLE001
        return None


def _radius_from_text(*texts):
    """从备注/规格/证据串里提取 R 标注半径（mm），取不到 None。"""
    for t in texts:
        if not t:
            continue
        m = re.search(r"R\s*(\d+(?:\.\d+)?)", str(t))
        if m:
            return float(m.group(1))
    return None


# 内部隔断/层板虽被角色归到 side，但外形不倒前角（只切外侧立板）
_SIDE_INNER_RE = re.compile(r"中隔|隔板|层板|中侧|背板")


def _round_corner_info(role, part_name, texts, product_name=""):
    """判定板件是否带图纸前圆弧，并取 R 半径（行内无 R 时按产品名兜底 R60）。

    返回 ``{"role","r"}``；内部隔断/层板/背板、或无圆弧依据 → None。
    轮廓推迟到布局阶段按真实布局轴序生成（见 ``_round_profile_for_sz``），
    避免归一与布局之间的轴序置换把圆角画到错误的边/角。
    """
    role = str(role or "")
    name = str(part_name or "")
    # ★ 2026-11-24（用户实报「轮廓对不上，只有顶板有弧度」）：俯视图只标
    #   「R60 前圆弧×2」——圆弧是**柜体前脸截面的两个角**（顶板/底板体现），
    #   侧板（490×900）与门板（730.5×860）在图上是矩形。旧实现连侧板、门板
    #   也倒 R60，侧板前端整块被切、门板底角缺角，轮廓反而与图纸不符。
    if role == "top":
        pass
    else:
        # ★ 2026-11-25（用户实报「只有顶板有弧度」）：R60 是俯视图里顶板前脸的
        #   两个圆角；底板缩在柜体内（1464×490），没有圆弧依据，不能一起倒角，
        #   否则底板前角被切、与门板/侧板之间出现缺口。
        return None
    r = _radius_from_text(*texts)
    if not r:
        if re.search(r"圆弧|圆角|切角", str(product_name or "")):
            r = 60.0                               # 本图固定前圆弧 R60 兜底
        else:
            return None
    return {"role": role, "r": float(r)}


def _round_profile_for_sz(info, sz):
    """按布局后标准轴序生成倒圆角轮廓。

    布局轴序：top=[宽,深,厚]、side=[厚,深,高]、door=[宽,厚,高]；
    角位对齐前侧（深端）与下沿（低 z）。轮廓不可用 → None。
    """
    if not info or not sz or len(sz) < 3:
        return None
    role = str(info.get("role") or "")
    r = float(info.get("r") or 0)
    # ★ 2026-11-24：top 与 bottom 轴序相同（[宽,深,厚]），前角两端 R60 与俯视图
    #   「R60 前圆弧×2」一致；侧板/门板按图纸为矩形，不再倒角。
    if role in ("top", "bottom"):
        U, V, corners = sz[0], sz[1], ("u0v1", "u1v1")
    else:
        return None
    return _round_rect_profile(U, V, r, corners)


def _accessory_schematic(name, spec, text, qty):
    """配件没有完整三轴尺寸时的**预览示意规则**（不改 BOM）。

    返回 {"size", "qty", "schematic", "dims_note", "symmetry", "qty_basis"} 或 None。
    · 隔板托：按图纸「铝框门 2 扇 × 每扇 2 个」→ 4；截面 20×20×10 示意；
    · 灯带：只取图纸标注长度 480；截面 8×8 示意，1 根；
    · 连接铁片/预埋件：图纸原话「左右组合连接铁片」→ 左右各 1，共 2；
      截面 40×20×3 示意。
    """
    n = str(name or "")
    t = "%s %s" % (spec or "", text or "")

    if any(k in n for k in ("隔板托", "层板夹")):
        q = int(qty) if qty and int(qty) > 0 else (
            4 if re.search(r"(2\s*扇|两扇|每扇\s*2|2\s*个)", t) else 1)
        return {"size": [20.0, 20.0, 10.0], "qty": max(1, min(q, 8)),
                "schematic": True, "dims_note": "隔板托按 20×20×10 示意",
                "qty_basis": "BOM 数量" if qty else "图纸层板夹布局"}

    if any(k in n for k in ("灯带", "灯条")):
        m = re.search(r"(\d+(?:\.\d+)?)\s*(?:mm|毫米)", "%s %s" % (n, t), re.I)
        length = float(m.group(1)) if m else None
        if not length or length < 50 or length > 3000:
            return None
        return {"size": [length, 8.0, 8.0], "qty": 1,
                "schematic": True, "dims_note": "灯带按图纸长度 %gmm、截面 8×8 示意" % length,
                "qty_basis": "图纸一处长度标注 → 1 根"}

    if any(k in n for k in ("连接铁片", "预埋件", "预埋五金")):
        sym = _symmetry_count(n, text)
        q = int(qty) if qty and int(qty) > 0 else (sym or 1)
        if sym and q < sym:
            q = sym
        return {"size": [40.0, 20.0, 3.0], "qty": max(1, min(q, 8)),
                "schematic": True, "dims_note": "连接铁片按 40×20×3 示意",
                "symmetry": ("x" if sym else ""),
                "role": "plate",
                "qty_basis": ("图纸左右/2-M 对称，左右各 1" if sym
                              else "图纸只有一处标注，按 1 片")}

    # ── 柜体功能五金（2026-11-24 用户实报「加的五金都消失了」）──────────────
    # BOM 只有名称+数量、图面不标外形；给常规示意截面进 3D 摆位，不写回 BOM。
    def _hw(size, role, note, cap=16):
        q = int(qty) if qty and int(qty) > 0 else 1
        return {"size": [float(v) for v in size], "qty": max(1, min(q, cap)),
                "schematic": True, "role": role, "dims_note": note,
                "qty_basis": "BOM 数量（截面为惯例示意）"}

    if any(k in n for k in ("铰链", "合页")):
        return _hw([40.0, 30.0, 15.0], "support", "铰链/合页按 40×30×15 示意")
    if "门吸" in n:
        return _hw([30.0, 30.0, 25.0], "support", "门吸按 30×30×25 示意")
    if any(k in n for k in ("滑轨", "导轨", "拖底")):
        return _hw([450.0, 30.0, 15.0], "drawer", "滑轨/导轨按 450×30×15 示意")
    if any(k in n for k in ("底脚", "脚垫", "脚钉", "可调脚", "调节脚")):
        return _hw([40.0, 40.0, 60.0], "kick", "柜脚按 40×40×60 示意")
    if any(k in n for k in ("三合一", "角码", "连接件", "吊码", "衣通", "拉直器")):
        return _hw([30.0, 30.0, 15.0], "plate", "连接件/角码按 30×30×15 示意")
    if "拉手" in n:
        return _hw([30.0, 20.0, 120.0], "other", "嵌入式竖拉手按 30×20×120 示意")
    return None


def _pull_handle_profile(depth, height):
    """嵌入式竖拉手的**侧视 U 形**示意轮廓（面内 Y-Z）。

    旧版拉手就是一个 30×20×120 的实心方块，转到 3/4 视角像一块木条，
    和「门板中缝旁的暗拉手」完全不像。这里把截面改成开口朝门板的 U 形：
    两根短臂贴门、外端一根竖向握杆，中间留空；沿 X 拉伸 30mm 后，
    正面仍是 30×120 的窄条，但侧视能明显看出「拉手」的挂接关系。

    只用于 3D 预览，不写回 BOM；尺寸不可信时返回 None，调用方回退长方体。
    """
    d, h = float(depth), float(height)
    if d < 12.0 or h < 40.0:
        return None
    bar = max(3.0, min(6.0, d * 0.30))       # 外端竖握杆厚度
    arm = max(6.0, min(12.0, h * 0.10))      # 上下贴门短臂高度
    if d <= bar + 3.0 or h <= 2.0 * arm + 4.0:
        return None
    inner_d = d - bar
    pts = [
        [0.0, 0.0], [d, 0.0], [d, h], [0.0, h],
        [0.0, h - arm], [inner_d, h - arm],
        [inner_d, arm], [0.0, arm],
    ]
    try:
        from common.part_profile import from_points
        prof = from_points(pts, source="handle_schematic")
    except Exception:                                      # noqa: BLE001
        return None
    return prof if isinstance(prof, dict) and prof.get("points") else None


def normalize_parts(rec):
    """把 parts + assemblies 收敛成「可建模的唯一部件」列表（确定性）。

    返回 {"parts": [...], "missing": [...], "skipped": {...}}：
      · parts：有尺寸或可交给 AI 补的件；字段含 raw/size/orient/depth/product/color；
      · missing：最终仍缺尺寸、**不建模**的件（如实上报，不臆造）；
      · skipped：因标准件/原材料/紧固件被排除的数量（只做统计）。
    """
    rows = []
    for src in ("parts", "assemblies"):
        for p in (rec.get(src) or []):
            if not isinstance(p, dict):
                continue
            d = dict(p)
            d["_src"] = src
            rows.append(d)

    skip = {"原材料": 0, "标准件/紧固件": 0, "无尺寸容器": 0, "重复": 0
            , "产品框架": 0}
    picked, seen = [], {}
    envelope = None
    _doc = _doc_text(rows)
    for p in rows:
        name = str(p.get("name") or "").strip()
        cat = str(p.get("category") or "").strip()
        if cat == "\u96f6\u4ef6": cat = "部件"
        # ★ 2026-10-30（WPDZ 实测）：`_frame_placeholder` 是「图框判成产品、但没读出构件」
        #   时补的产品容器行（spec 常是整柜外形 1850x2445x600）。它是 BOM 的一个产品节点，
        #   不是板件；当部件建模会按 spec 造出一块盖住整柜的巨型板，把真板件全挡在里面。
        if p.get("_frame_placeholder"):
            skip["无尺寸容器"] += 1
            continue
        # ★ 2026-11-28（用户实报「新增了很多材料和部件，3D 建模数据错乱」）：
        #   界面「+ 新增材料 / + 新增部件」生成的是 BOM 成本/层级占位行，
        #   不是图纸实体。旧逻辑只要规格像板（1500×550×18）就当成品板建盒，
        #   多条新增材料会被按 qty 展开成一排 4 块，包络从 1500 变成 6574；
        #   新增部件带尺寸时还会变成盖住整柜的大盒。这里按「人工新增占位行」
        #   直接排除，子件仍按自己的真实行建模。用户把行改回真实件名后不再命中。
        _manual_placeholder = (
            str(p.get("_manual_added") or "").strip().lower() == "true"
            and name.startswith("新增")
        )
        if _manual_placeholder and cat in ("材料", "原材料", "部件", ""):
            skip["原材料" if cat in ("材料", "原材料") else "无尺寸容器"] += 1
            continue
        if cat in _SKIP_CATS or p.get("_is_standard"):
            if cat == "材料":
                # ★ 2026-11-29（用户口径「材料不会被弄进来，它都是加工的材料，尺寸都会很大」）：
                #   `材料` 分类是下料/加工用的原板、封边条、包装等，不是柜体实体；
                #   无论名字里有没有「板」、尺寸像不像板，一律不进 3D，避免大板把柜体拉长。
                #   唯一例外是铰链/拉手/门吸等功能五金 —— 它们在 BOM 里也归材料，
                #   但用户要在三维里看得到，由 `_accessory_schematic` 用示意截面保留。
                _keep_hw = _accessory_schematic(name, p.get("spec"), _doc, p.get("qty"))
                if _keep_hw:
                    # 五金行即使被上游塞了「父板尺寸」，也只用示意截面建盒，
                    # 不拿 2440×1220×25 这种大板尺寸去撑柜体。
                    p["_hw_schematic"] = _keep_hw
                else:
                    skip["原材料"] += 1
                    continue
            else:
                skip["原材料" if cat == "原材料" else "标准件/紧固件"] += 1
                continue
        if _FASTENER_RE.search(name) and not parse_dims(p.get("spec"), name)[0]:
            skip["标准件/紧固件"] += 1
            continue
        # ★ 2026-10-29（cad_recognize 图框几何补强直接产出 size）：
        #   先吃原生 size（来自 CAD 实测，口径 [长, 厚, 高]），parse_dims 作为规格串兜底。
        # ★ 2026-10-30：记下尺寸来源。CAD 实测尺寸的轴序已经是「板面内长边 / 厚度 / 高度」，
        #   柜体布局不能再按「规格串 = 长宽厚」二次旋转（WPDZ 的门板被转成 18×1876×390）。
        raw, complete = None, False
        _from_cad = False
        _from_bom = False
        # ★ 2026-11-24（用户口径「3D 建模不需要重新 AI 解析尺寸，按 BOM 确认尺寸进行」）：
        #   BOM 确认页的净尺寸（net_l/net_w/net_h = 净长/净宽/净厚，产品行是净长/净宽/净高）
        #   优先于图纸实测与 AI 读图 —— 3D 只按已确认的数字搭盒，不再二次推断。
        #   口径对齐 CAD 实测的 [板面内长边, 厚度, 高]：raw = [net_l, net_h, net_w]。
        _nl, _nw, _nh = p.get("net_l"), p.get("net_w"), p.get("net_h")
        _net_ok = bool(_nl and _nw and _nh and
                       str(p.get("net_src") or "").strip().lower() not in ("", "missing"))
        # 口径与 parse_dims 一致：[长, 宽, 厚]。先认确认页上显示的规格串（用户核对的就是它），
        # 规格为空才退回净长/净宽/净厚三列。
        if str(p.get("spec") or "").strip() and _net_ok:
            _sp, _spok = parse_dims(p.get("spec"), name,
                                    p.get("outline_mm"), p.get("thickness_mm"))
            if _spok and _sp:
                raw, complete, _from_bom = [float(x) for x in _sp[:3]], True, True
        if not raw and _net_ok:
            try:
                _fbom = [float(_nl), float(_nw), float(_nh)]
                if _sane(_fbom):
                    raw, complete, _from_bom = _fbom, True, True
            except (TypeError, ValueError):
                pass
        _pre_size = None if _from_bom else p.get("size")
        if isinstance(_pre_size, (list, tuple)) and len(_pre_size) >= 3:
            try:
                _f = [float(x) for x in _pre_size[:3]]
                if _sane(_f):
                    raw = _f
                    complete = True
                    _from_cad = True
            except (TypeError, ValueError):
                pass
        if not raw:
            raw, complete = parse_dims(p.get("spec"), name,
                                       p.get("outline_mm"), p.get("thickness_mm"))
        # ★ 2026-10-30 修复「示意图不像柜子」的第二个主因：
        #   整装订单的规格串第三个数常是**数量**而非厚度 —— WPDZ 实测逐条吻合：
        #   「门板 1876*390*3」qty=3、「顶线 50*600*2」qty=2、「见光板 2390*600*2」qty=2。
        #   被当厚度后：门板变成 1876宽×3厚×390高 → 柜子高只剩 390、进深 3mm，
        #   整张图摊成一排薄片。判据：第三值 == qty（且是常规厚度量级）→ 按数量处理，
        #   厚度补 18mm 并在 thick_note 里如实标注「示意图尺寸」。
        thick_note = ""
        _q_int = _qty(p.get("qty"))
        _thk_in = float(raw[2]) if (raw and complete and len(raw) >= 3 and raw[2]) else 0.0
        # ★ 2026-10-31（WPDZ 实测）：见光板「2390x600x2」、顶线「50x600x2」的第三值
        #   也是**数量**，但 qty 是合并出来的 1，跟第三值对不上，于是留下 2mm 薄片，
        #   预览里门旁像贴着一层纸。真板件不可能薄于 5mm（背板 5/9mm 另算）。
        # ★ 2026-11-06（Module Sofa-Seat 实测）：规格里**写明**了壁厚/板厚
        #   （`115*115*3.0t` 的 3.0t、`20*30*1.2t` 的 1.2t）时，这个薄值是真厚度，
        #   不是数量。旧逻辑一律按「< 6mm 就是数量」补成 18mm → 3mm 钣金变 18mm 砖块。
        _explicit_thk = bool(re.search(r"\d\s*[Tt](?![A-Za-z])", str(p.get("spec") or "")))
        _thin_qty = bool(_thk_in and _thk_in < 6 and "背板" not in name
                         and not _explicit_thk)
        if (raw and complete and len(raw) >= 3 and _thk_in and
                ((_thk_in < 50 and abs(_thk_in - float(_q_int)) < 0.01) or _thin_qty)):
            _was = _thk_in
            raw = [raw[0], raw[1], _DEFAULT_THICK]
            thick_note = "规格第三值 %g 是数量，厚度按 %gmm 示意" % (_was, _DEFAULT_THICK)
        # ★ 2026-11-23（配件建模）：隔板托/灯带/连接铁片通常只有名称、数量或长度，
        #   parse_dims 给不出三轴尺寸。按「图纸标注 + 常规截面示意」补一个预览尺寸；
        #   `schematic=True` 只影响 3D 预览，**不写回 BOM**，也绝不冒充实测尺寸。
        # ★ 2026-11-29（材料行口径）：功能五金即使上游给了 BOM 大板尺寸，
        #   也改用 `_hw_schematic` 的示意截面；未识别五金才走原 BOM 尺寸。
        _acc = p.get("_hw_schematic") or (None if _from_bom else
                                          _accessory_schematic(name, p.get("spec"),
                                                               _doc, p.get("qty")))
        if _acc:
            raw = [float(x) for x in _acc["size"]]
            complete = True
            _from_cad = False
            thick_note = _acc["dims_note"]
        # 「部件」只是层级容器：没有可解析尺寸时不当实体（不让 AI 凭空造外形）
        if cat == "部件" and not raw:
            skip["无尺寸容器"] += 1
            continue
        if not raw and not name:
            continue
        # ★ 2026-10-29（cad_recognize 图框几何补强写 product 而非 product_prefix）：
        #   product_prefix → product → part_no regex → 通用，全字段覆盖。
        prod = str(p.get("product_prefix") or p.get("product") or "").strip()
        if not prod:
            m = re.match(r"^([A-Za-z]+\d{2,})", str(p.get("part_no") or ""))
            prod = m.group(1) if m else "通用"
        dk = (prod, _norm(name), _norm(p.get("spec")),
              _norm(p.get("material")))
        if dk in seen:
            old = seen[dk]
            try:
                old["qty"] = max(int(old.get("qty") or 1), int(p.get("qty") or 1))
            except (TypeError, ValueError):
                pass
            skip["重复"] += 1
            continue
        _is_product_row = _is_product_container(p, rec, name, raw)
        if _is_product_row:
            skip["产品框架"] += 1
        item = {
            "id": str(p.get("part_no") or p.get("node_key") or name),
            "part_no": str(p.get("part_no") or ""),
            "name": name or "未命名件",
            "spec": str(p.get("spec") or ""),
            # ★ 2026-10-28：保留翻译规格 —— 门扇 spec 常是洞口/占位尺寸（1150x2435），
            #   spec_translated 才是真实门扇尺寸（790x2330）；_leaf_dims 靠它兜底。
            "spec_translated": str(p.get("spec_translated") or ""),
            "material": str(p.get("material") or ""),
            "category": cat or "部件",
            "make_type": str(p.get("make_type") or ""),
            "parent": str(p.get("parent") or "").strip(),
            "qty": _qty(p.get("qty")),
            "product": prod,
            "product_name": str(p.get("product_name") or ""),
            "raw": raw,
            "dims_known": bool(raw and complete),
            "dims_src": ("bom" if _from_bom
                         else ("cad" if _from_cad else "spec")),
            "ai": False,
            "thick_note": thick_note,
            "source": ("BOM 确认净尺寸" if _from_bom
                       else ("库内尺寸(厚度示意)" if thick_note
                             else ("库内尺寸" if raw else "缺尺寸"))),
        }
        # ★ 2026-10-30（异形件）：真实轮廓随件带下去 → 3D 按轮廓拉伸（无则仍建盒）
        if isinstance(p.get("profile"), dict) and p["profile"].get("points"):
            item["profile"] = p["profile"]
        item["orient"] = _guess_orient(name, raw) if raw else "flat"
        # ★ 2026-11-24：BOM 确认尺寸已写明「净长/净宽/净厚」，不再按名称猜朝向旋转
        #   （旧逻辑把 08门板 1464×860×18 猜成竖立 → 变成 860 宽 × 1464 高，与原单不符）。
        item["size"] = (([float(x) for x in raw[:3]] if _from_bom
                        else _apply_orient(raw, item["orient"]))
                       if (raw and complete) else None)
        # ★ 2026-11-24：图面 R60 前圆弧 —— 记下角色与半径，轮廓在布局阶段按
        #   真实布局轴序生成（_box_of → _round_profile_for_sz），避免轴序置换错角。
        if item.get("size") and not item.get("profile"):
            _role0 = _classify_role(name)
            _de0 = p.get("dim_evidence")
            _raw0 = _obj_field(_obj_field(p.get("extra_json")).get("cad_bom")).get("raw")
            _raw0 = _raw0 if isinstance(_raw0, dict) else {}
            _axes0 = _obj_field(_obj_field(_de0).get("axes"))
            _ev0 = [p.get("remark"), _raw0.get("evidence"), p.get("spec_note"),
                    *list(_axes0.values())]
            if isinstance(_de0, str) and _de0.strip():
                _ev0.append(_de0)          # 图片链路：说明文字本身也是尺寸证据
            _info0 = _round_corner_info(
                _role0, name, _ev0,
                rec.get("product_name"))
            if _info0:
                item["_round"] = _info0
        if _acc:
            # 示意配件不做朝向旋转，尺寸就是视觉体的 x/y/z；数量按规则覆盖。
            item["qty"] = int(_acc.get("qty") or item.get("qty") or 1)
            item["size"] = [float(x) for x in _acc["size"]]
            item["raw"] = [float(x) for x in _acc["size"]]
            item["dims_known"] = True
            item["dims_src"] = "rule"
            item["schematic"] = True
            item["orient"] = "flat"
            item["dims_note"] = _acc.get("dims_note") or ""
            item["qty_basis"] = _acc.get("qty_basis") or ""
            item["symmetry"] = _acc.get("symmetry") or ""
            if _acc.get("role"):
                item["role"] = _acc["role"]
            item["source"] = "图纸标注/示意"
        if _is_product_row:
            item["_product_container"] = True
            # ★ 2026-11-24：产品行的净尺寸是「净长/净宽/净高」（不是板件的厚），
            #   直接当整柜包络 W/D/H 用 —— 3D 外形按 BOM 确认识别，不再由板件取 max 猜。
            _env_size = None
            if _nl and _nw and _nh:
                try:
                    _env_size = [float(_nl), float(_nw), float(_nh)]
                except (TypeError, ValueError):
                    _env_size = None
            if not _env_size:
                _env_size = item.get("size") or [float(x) for x in raw[:3]]
            envelope = {"product": prod, "name": name, "spec": item["spec"],
                        "size": [float(x) for x in _env_size],
                        "src": "bom" if _from_bom else "derived"}
        seen[dk] = item
        picked.append(item)

    if envelope:
        # 只有「一个产品框架 + 一堆未归属(通用)板件」时，通用板件就是该产品的
        # 真实板件，不能再各自成一套并排。出现第二个明确产品代码时保持原分组，
        # 避免把多套订单的通用件错并到某一套。
        _primary = str(envelope.get("product") or "").strip()
        _other_products = {str(p.get("product") or "").strip()
                           for p in picked
                           if not p.get("_product_container")
                           and str(p.get("product") or "").strip() not in ("", "通用")}
        if _primary and not _other_products:
            for p in picked:
                if str(p.get("product") or "").strip() == "通用":
                    p["product"] = _primary
                    p["product_name"] = envelope.get("name") or p.get("product_name")

    _assign_depth(picked)

    for i, p in enumerate(picked):
        p["color"] = _color_for(p.get("material"), i)
        if p.get("schematic"):
            _role = _classify_role(p.get("name"), p.get("part_no"))
            p["color"] = {"support": "#94a3b8", "led": "#f59e0b",
                          "plate": "#60a5fa"}.get(_role, p["color"])
        p["group"] = p.get("category") or p.get("make_type") or "部件"
        p["label"] = p["spec"] or ("×".join("%g" % v for v in (p.get("size") or [])))

    return {"parts": picked, "parts_all": picked,
            "skip": skip, "source_rows": len(rows), "envelope": envelope}


def _qty(v):
    try:
        n = int(float(v or 1))
        return max(1, min(n, 99))
    except (TypeError, ValueError):
        return 1


def _assign_depth(parts):
    """按 parent(父件图号) 算装配深度；父件不在可建模集合里 → 根层(0)。"""
    by_no = {}
    for p in parts:
        no = str(p.get("part_no") or "").strip()
        if no:
            by_no[no] = p
    memo = {}

    def depth(p, guard=0):
        pid = id(p)
        if pid in memo:
            return memo[pid]
        if guard > 12:
            return 0
        q = by_no.get(p.get("parent") or "")
        d = 0 if (not q or q is p) else depth(q, guard + 1) + 1
        memo[pid] = d
        return d

    for p in parts:
        p["depth"] = depth(p)


# ── AI：只补缺失尺寸 + 朝向 ──────────────────────────────────────────
_AI_PROMPT = """你是资深机械装配工艺工程师。下面是一份总装图 BOM 的部件清单（JSON）。
任务：只补「缺失」的数据，并判断板件朝向。铁律：
1) 已有尺寸绝不修改；只给缺尺寸的件补 size=[长, 宽, 厚]（mm），无法确定就填 null，禁止编造。
2) orient 只能取 flat（平放板）、upright（立板/立柱）、rod（棒料沿长向）。
3) 紧固件/标准件已剔除，不要新增部件。
4) 只输出 JSON，不要代码块、不要解释。

输入字段：id/name/spec/material/category/dims（null=缺尺寸）。
输出格式：
{"parts":[{"id":"原样返回","size":[长,宽,厚]或null,"orient":"flat|upright|rod","confidence":0.0-1.0,"note":"依据"}]}
"""


def _build_ai_client(model=None):
    """构造补缺用 OpenAI 客户端 —— 与 DWG 解析链**同一个配置源**。

    DWG 解析走 `common.vlm_client.chat`，取 key 的口径是
    `CONFIG['vlm']['api_key']` 优先、`api_key_env` 环境变量兜底；而
    `biz_3d_vlm_extract._build_client(None)` 只读 config_overlay.json（文件可能与
    运行中生效的 DB 默认模型/Key 不一致）→ 这就是「总装示意图 401、DWG 正常」的根因。
    这里复制 DWG 的口径；只有显式指定 model（模型选择器）时才查库。
    """
    if not model:
        try:
            from backend import engine_bom as _E
            vlm = (_E.CONFIG or {}).get("vlm") or {}
            key = (vlm.get("api_key") or "").strip()
            if not key:
                key = (os.getenv(vlm.get("api_key_env") or "DATA_API_KEY", "") or "").strip()
            base = (vlm.get("base_url") or "").strip()
            mdl = (vlm.get("model") or "").strip()
            if key and base and mdl:
                from openai import OpenAI
                return OpenAI(api_key=key, base_url=base,
                              max_retries=0, timeout=540.0), mdl, ""
        except Exception:                                    # noqa: BLE001 —— 回落文件配置
            pass
    from frontend.biz_3d_vlm_extract import _build_client
    return _build_client(model)


# ★ 2026-10-31（A12 实测）：本机 deepseek-v4.1-flash 只认顶层 thinking.type ——
#   只发 enable_thinking=False 时 3000 token 全烧在 reasoning 上（finish=length、
#   正文空、解析 0 件）。
# ★ 2026-11-02 收口：三种写法的唯一出口是 common.vlm_client.thinking_flags
#   （本地 vLLM 认 chat_template_kwargs、云端 qwen 认 enable_thinking、
#    ark 与本机推理模型认 thinking.type；未知端点忽略未知字段）。
#   这条事实 10-31 在 3D 两处、11-02 在解析主链路各自「重新发现」了一次 ——
#   各处手抄一份就会漏抄，别再手抄。
def _no_think():
    from common.vlm_client import thinking_flags
    return thinking_flags(False)


def _client_with_timeout(client, timeout):
    """给已经构造好的 OpenAI client 套一个本次调用的硬超时。

    `_build_ai_client` 的底层默认是 540s（给整套 DWG 视觉解析留的余量），
    但总装示意图是**可降级的预览**：AI 结构补不到就按名称确定性建盒，不能
    让一个模型请求把三个视角的页面卡到几分钟。测试里的 fake client 可能没有
    with_options，这里容错返回原 client，不影响纯逻辑单测。
    """
    if client is None or not timeout:
        return client
    try:
        return client.with_options(timeout=float(timeout))
    except Exception:                                        # noqa: BLE001
        return client


def ai_supplement(parts, model=None, timeout=90, log=None):
    """调一次 VLM（纯文本）补空位。返回 {"ok", "filled":[...], "oriented":[...], "reason"}。

    ★ 只填空白：已有尺寸逐位保留；缺厚度的件只用 AI 的第三值；AI 失败不阻断出图。
    """
    log = log or (lambda *_: None)
    # ★ 2026-10-22：只送「确实缺尺寸」的件。旧写法 `(not dims_known) or raw`
    #   把已解析出尺寸的件也全量送审 —— 37 件的图纸每次都要多花约 9s 的文本调用，
    #   却只能改朝向（`AI 补 0 项`）。尺寸齐全时直接返回，不调模型。
    todo = [p for p in parts if not p.get("dims_known")]
    if not todo:
        return {"ok": True, "filled": [], "oriented": [], "reason": "尺寸齐全，无需补缺"}
    pack = []
    for p in todo[:60]:
        raw = p.get("raw") or [None, None, None]
        pack.append({
            "id": p["id"], "name": p["name"], "spec": p.get("spec") or "",
            "material": p.get("material") or "", "category": p.get("category") or "",
            # 已解析出的位原样给出、缺的位给 null（AI 只补 null 位）
            "dims": [round(float(x), 2) if _num(x) else None for x in raw[:3]],
        })
    try:
        client, real_model, err = _build_ai_client(model)
    except Exception as e:                                   # noqa: BLE001
        return {"ok": False, "filled": [], "oriented": [], "reason": "%s: %s" % (type(e).__name__, e)}
    if client is None:
        return {"ok": False, "filled": [], "oriented": [], "reason": err or "VLM 未配置"}
    client = _client_with_timeout(client, timeout)

    log("🤖 AI 补缺：送审 %d 件（只填空白，已有尺寸不改）" % len(pack))
    msgs = [{"role": "user", "content": _AI_PROMPT + "\n输入：\n"
             + json.dumps(pack, ensure_ascii=False)}]
    kw = dict(model=real_model, messages=msgs, max_tokens=2600, temperature=0.0)
    try:
        try:
            resp = client.chat.completions.create(
                **kw, extra_body=_no_think())
        except TypeError:
            resp = client.chat.completions.create(**kw)
        raw = (resp.choices[0].message.content or "") if resp and resp.choices else ""
    except Exception as e:                                   # noqa: BLE001
        return {"ok": False, "filled": [], "oriented": [],
                "reason": "%s: %s" % (type(e).__name__, str(e)[:160])}
    try:
        from common.json_utils import extract_json
        data = extract_json(raw) or {}
    except Exception:                                        # noqa: BLE001
        data = {}
    items = data.get("parts") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return {"ok": False, "filled": [], "oriented": [],
                "reason": "AI 未返回可解析 JSON（已忽略，使用确定性布局）"}

    by_id = {p["id"]: p for p in parts}
    filled, oriented = [], []
    for it in items:
        if not isinstance(it, dict):
            continue
        p = by_id.get(str(it.get("id") or ""))
        if not p:
            continue
        try:
            conf = float(it.get("confidence") or 0)
        except (TypeError, ValueError):
            conf = 0.0
        sz = it.get("size")
        if not p.get("dims_known") and isinstance(sz, (list, tuple)) and len(sz) >= 3:
            vals = [_num(x) for x in sz[:3]]
            if all(v and _sane([v]) for v in vals) and conf >= 0.45:
                raw = p.get("raw") or [None, None, None]
                # 只补空位：已解析出的长/宽原样保留，AI 只贡献缺的那一位
                merged = [raw[0] if _num(raw[0]) else vals[0],
                          raw[1] if _num(raw[1]) else vals[1],
                          raw[2] if (_num(raw[2]) and p.get("dims_known")) else vals[2]]
                if all(_sane([v]) for v in merged):
                    p["raw"] = [float(v) for v in merged]
                    p["dims_known"] = True
                    p["ai"] = True
                    p["source"] = "AI 补缺"
                    p["ai_note"] = str(it.get("note") or "")[:120]
                    filled.append({"id": p["id"], "name": p["name"],
                                   "size": [round(float(v), 1) for v in merged],
                                   "confidence": round(conf, 2),
                                   "note": p["ai_note"]})
        o = str(it.get("orient") or "").lower()
        if o in ("flat", "upright", "rod") and conf >= 0.5:
            p["orient"] = o
            oriented.append({"id": p["id"], "name": p["name"], "orient": o})
    # 应用朝向（含 AI 覆盖）→ size
    for p in parts:
        if p.get("raw") and p.get("dims_known"):
            p["size"] = _apply_orient(p["raw"], p.get("orient"))
    log("🤖 AI 完成：补尺寸 %d 件 · 判朝向 %d 件" % (len(filled), len(oriented)))
    return {"ok": True, "filled": filled, "oriented": oriented,
            "reason": "", "model": real_model}


# ── 无明细 BOM：AI 直接读总装图拆结构（只补结构，不改 BOM）────────────
_STRUCT_PROMPT = """你是资深家具结构工程师。这是家具总装图/三视图（含轴测图与尺寸标注）。
这份 BOM 只有整体外形，没有部件明细；请从图上读出真实结构，输出可直接搭积木的部件清单。
铁律：
1) 只按图上真实结构拆（腿、望板/横档、面板、软包等），图上看不到的一律不加。
2) 尺寸单位 mm；坐标：地面中心为原点，x 向右、y 向里（进深）、z 向上，pos 是部件几何中心。
3) 图上读不到的尺寸填 null，绝不编造；每个实体单独一行（4 条腿就写 4 行，不要用数量合并）。
4) 只输出 JSON，不要代码块、不要解释：
{"parts":[{"name":"","size":[x,y,z],"pos":[x,y,z],"note":"依据"}],"overall":[W,D,H]}
"""


_IMG_EXT = (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff")


def _drawing_images(rec):
    """解析记录 → 已渲染的图纸图片（按可用性排序）。

    ★ 2026-10-31（A12 实报「没有可用图纸图片」）：DWG/DXF 走「图框出图」，
      图片落在 <解析结果>/<stem>解析结果/dwg_img/frames/frame_XX.png，
      而记录里的 img_dir 很可能是空串；旧实现只翻 img_dir 顶层，于是明明
      有 8 张图仍报「img_dir / PDF 均缺失」。现在按四层找：
        ① 记录显式 frames（解析时勾选的图框）→ ② img_dir 及其 frames/ai_frames
        → ③ 由 pdf_name 派的 dwg_img 及其 frames → ④ PDF 首页现渲（调用方兜底）。
    """
    dirs = []

    def _add(d):
        d = str(d or "").strip()
        if d and os.path.isdir(d) and d not in dirs:
            dirs.append(d)

    d0 = str(rec.get("img_dir") or "").strip()
    if d0:
        _add(d0)
        _add(os.path.join(d0, "frames"))
        _add(os.path.join(d0, "ai_frames"))
    stem = str(rec.get("pdf_name") or rec.get("product_name") or "").strip()
    if stem:
        try:
            from backend.bom_paths import resolve_result_dir
            base = os.path.join(resolve_result_dir(stem), "dwg_img")
            _add(base)
            _add(os.path.join(base, "frames"))
        except Exception:                                    # noqa: BLE001
            pass
    out = []
    for fr in (rec.get("frames") or []):
        p = fr.get("img") if isinstance(fr, dict) else fr
        p = str(p or "").strip()
        if p and os.path.isfile(p) and p not in out:
            out.append(p)
    for d in dirs:
        try:
            fs = sorted(f for f in os.listdir(d) if f.lower().endswith(_IMG_EXT))
        except OSError:
            continue
        for f in fs:
            p = os.path.join(d, f)
            if p in out:
                continue
            try:
                if os.path.getsize(p) > 20000:
                    out.append(p)
            except OSError:
                continue
    return out


def _drawing_image(rec):
    """找一张可读的原图：优先解析期已渲染的图框/页面 PNG，其次 PDF 首页现渲。"""
    imgs = _drawing_images(rec)
    if imgs:
        return imgs[0]
    src = str(rec.get("pdf_path") or "").strip().strip('"')
    if src.lower().endswith(".pdf") and os.path.isfile(src):
        try:
            try:
                import pymupdf
            except Exception:                                # noqa: BLE001
                import fitz as pymupdf
            doc = pymupdf.open(src)
            try:
                pix = doc[0].get_pixmap(dpi=150)
                p = os.path.join(tempfile.gettempdir(), "asm_page_%s.png"
                                 % hashlib.md5(src.encode("utf-8")).hexdigest()[:10])
                pix.save(p)
                return p
            finally:
                doc.close()
        except Exception:                                    # noqa: BLE001
            return ""
    return ""


def _vlm_image_part(path):
    """图纸图片 → 多模态 part；超大图在内存里降到像素上限内（不落盘）。

    ★ 2026-10-31（A12 实测 HTTP 400「Image exceeds the maximum allowed total
      pixels」）：图框渲图可达 100+ Mpx，原样 base64 直传会被服务端拒收。
      `common.image_utils.image_part` 未超限原图直传、超限在内存等比降到 24Mpx
      转 JPEG —— 不产生中间图，与全项目「中间图不落盘」口径一致。"""
    try:
        from common.image_utils import image_part
        return image_part(path)
    except Exception as e:                                   # noqa: BLE001
        print("[assembly] 图纸图片编码失败：%s: %s" % (type(e).__name__, e))
        return None


def ai_structure(rec, log=None, timeout=90):
    """BOM 无明细时，让 VLM 读总装图拆出结构件（名称/尺寸/位置）。

    ★ 只用于「BOM 里没有可建模明细」的情况；结果在界面明确标为 AI 推测，
      不写回 BOM、不冒充图纸明细。读不出 ≥3 件就如实失败并回退原 BOM 出图。
    """
    log = log or (lambda *_: None)
    img = _drawing_image(rec)
    if not img:
        return {"ok": False, "parts": [], "reason": "没有可用图纸图片（img_dir / PDF 均缺失）"}
    pic = _vlm_image_part(img)
    if pic is None:
        return {"ok": False, "parts": [], "reason": "读取图纸图片失败：%s" % img}
    client, model, err = _build_ai_client(None)
    if client is None:
        return {"ok": False, "parts": [], "reason": err or "VLM 未配置"}
    client = _client_with_timeout(client, timeout)
    log("🤖 BOM 结构不足 → AI 读总装图拆结构（%s）" % os.path.basename(img))
    msgs = [{"role": "user", "content": [
        {"type": "text", "text": _STRUCT_PROMPT},
        pic,
    ]}]
    kw = dict(model=model, messages=msgs, max_tokens=3000, temperature=0.0)
    try:
        try:
            resp = client.chat.completions.create(
                **kw, extra_body=_no_think())
        except TypeError:
            resp = client.chat.completions.create(**kw)
        raw = (resp.choices[0].message.content or "") if resp and resp.choices else ""
    except Exception as e:                                   # noqa: BLE001
        return {"ok": False, "parts": [],
                "reason": "%s: %s" % (type(e).__name__, str(e)[:160])}
    try:
        from common.json_utils import extract_json
        data = extract_json(raw) or {}
    except Exception:                                        # noqa: BLE001
        data = {}
    items = data.get("parts") if isinstance(data, dict) else None
    out = []
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        sz = it.get("size")
        if not isinstance(sz, (list, tuple)) or len(sz) < 3:
            continue
        vals = [_num(x) for x in sz[:3]]
        if not all(vals) or not _sane(vals):
            continue
        pos = it.get("pos") if isinstance(it.get("pos"), (list, tuple)) else None
        # x=0 / y=0 是合法坐标（地面中心原点），只有 null/非法值才回退到底面中心
        pv = [_num(x) for x in (list(pos or [])[:3])]
        if len(pv) < 3 or any(v is None for v in pv):
            pv = [0.0, 0.0, vals[2] / 2.0]
        out.append({"name": str(it.get("name") or "部件")[:40],
                    "size": [float(v) for v in vals],
                    "pos": [float(v) for v in pv],
                    "note": str(it.get("note") or "")[:140]})
    if len(out) < 3:
        return {"ok": False, "parts": [],
                "reason": "AI 未拆出足够结构（有效 %d 件）" % len(out), "model": model}
    log("🤖 AI 读图结构：%d 件（仅供示意，不改 BOM）" % len(out))
    return {"ok": True, "parts": out, "reason": "", "model": model, "image": img}


def _trim_under_top(boxes):
    """把与顶板重叠的支撑件收到顶板底面。

    VLM 读图常把「腿高」读成含台面的总高（如 390H 的茶几把腿读成 390），
    腿顶会穿出台面。按几何关系把腿/侧板/围板截到顶板底面，只改 AI 推测结构。
    """
    if len(boxes) < 2:
        return
    ztop = max(b["pos"][2] + b["size"][2] / 2.0 for b in boxes)
    zbot = min(b["pos"][2] - b["size"][2] / 2.0 for b in boxes)
    h_all = ztop - zbot
    if h_all <= 0:
        return
    xs = [v for b in boxes for v in (b["pos"][0] - b["size"][0] / 2.0,
                                     b["pos"][0] + b["size"][0] / 2.0)]
    ys = [v for b in boxes for v in (b["pos"][1] - b["size"][1] / 2.0,
                                     b["pos"][1] + b["size"][1] / 2.0)]
    w_all, d_all = max(xs) - min(xs), max(ys) - min(ys)
    tol = max(1.0, 0.01 * h_all)
    panels = [b for b in boxes
              if b["size"][2] <= 0.15 * h_all
              and b["pos"][2] + b["size"][2] / 2.0 >= ztop - tol
              and b["size"][0] * b["size"][1] >= 0.30 * w_all * d_all]
    if not panels:
        return
    panel_ids = {id(p) for p in panels}
    for b in boxes:
        if id(b) in panel_ids:
            continue
        bx0, bx1 = b["pos"][0] - b["size"][0] / 2.0, b["pos"][0] + b["size"][0] / 2.0
        by0, by1 = b["pos"][1] - b["size"][1] / 2.0, b["pos"][1] + b["size"][1] / 2.0
        bz0, bz1 = b["pos"][2] - b["size"][2] / 2.0, b["pos"][2] + b["size"][2] / 2.0
        for p in panels:
            px0, px1 = p["pos"][0] - p["size"][0] / 2.0, p["pos"][0] + p["size"][0] / 2.0
            py0, py1 = p["pos"][1] - p["size"][1] / 2.0, p["pos"][1] + p["size"][1] / 2.0
            if min(bx1, px1) - max(bx0, px0) <= 1.0 or min(by1, py1) - max(by0, py0) <= 1.0:
                continue
            pz0 = p["pos"][2] - p["size"][2] / 2.0
            if bz1 <= pz0 + 0.5:
                continue
            nh = pz0 - bz0
            if nh >= max(2.0, 0.15 * b["size"][2]):
                b["size"][2] = nh
                b["pos"][2] = bz0 + nh / 2.0
            break


def _struct_layout(items, explode=False):
    """把 AI 拆出的结构件转成渲染/OpenCASCADE 用的 boxes（保留 AI 给的绝对位置）。"""
    boxes = []
    for i, it in enumerate(items):
        size = [float(v) for v in it["size"]]
        pos = [float(v) for v in it["pos"]]
        boxes.append({
            "id": "AI%02d" % (i + 1), "name": it["name"], "spec": "AI 读图",
            "material": "", "group": "AI推测结构",
            "color": _PALETTE[i % len(_PALETTE)], "qty": 1,
            "size": size, "pos": pos, "depth": 0, "ai": True, "ai_src": "struct",
            "product": "",
        })
    _trim_under_top(boxes)
    if explode:
        # 爆开：沿 X/Y 径向拉开，顶部件再抬高（腿/望板/面板分层可见）
        for b in boxes:
            b["pos"][0] *= 1.35
            b["pos"][1] *= 1.35
            if b["pos"][2] > b["size"][2]:
                b["pos"][2] += 120.0
    xs, ys, zs = [], [], []
    for b in boxes:
        x, y, z = b["pos"]
        w, d, h = b["size"]
        xs += [x - w / 2.0, x + w / 2.0]
        ys += [y - d / 2.0, y + d / 2.0]
        zs += [z - h / 2.0, z + h / 2.0]
    minx, miny, minz = min(xs), min(ys), min(zs)
    for b in boxes:
        b["pos"][0] -= minx
        b["pos"][1] -= miny
        b["pos"][2] -= minz
    spec = {"W": max(xs) - minx, "D": max(ys) - miny, "H": max(zs) - minz}
    return {"boxes": boxes, "spec": spec,
            "products": [{"name": "AI 读图结构", "parts": len(boxes), "spec": spec}]}


# ── 布局：四腿框架 + 软包/面板叠放（BOM 明细分件）────────────────────
_LEG_RE = re.compile(r"(方腿|腿|脚|立柱|支脚)", re.I)
_RAIL_RE = re.compile(r"(横档|望板|横梁|拉档|横撑|围板|牙板|枨)", re.I)
_PANEL_RE = re.compile(r"(坐垫底板|座垫底板|坐垫板|底板|座板|面板|台面|顶板)", re.I)
_SOFT_RE = re.compile(r"(海绵|软包|面料|皮革|布料|棉花)", re.I)


def _rail_dims(p):
    """横档按名称判方向：左右/侧 → 长边沿 Y；其余沿 X。返回 (x, y, z)。"""
    x, y, z = [float(v) for v in p["size"][:3]]
    if re.search(r"(左右|侧)", p["name"] or ""):
        if x > y:
            x, y = y, x
    elif y > x:
        x, y = y, x
    return x, y, z


def _four_legs(parts):
    legs = [p for p in parts if p.get("size") and _LEG_RE.search(p["name"] or "")
            and p["size"][2] >= 1.6 * max(p["size"][0], p["size"][1])]
    if not legs:
        return None
    if sum(_qty(p.get("qty")) for p in legs) < 4:
        return None
    return max(legs, key=lambda p: p["size"][2])


def _layout_frame(parts, explode=False):
    """四腿 + 横档（+ 面板/软包）：按装配关系摆，而不是货架平铺。

    返回与 layout() 同构的 dict；识别不出返回 None（交给通用货架布局）。
    """
    ps = [p for p in parts if p.get("size")]
    leg = _four_legs(ps)
    if not leg:
        return None
    legs = [p for p in ps if _LEG_RE.search(p["name"] or "")]
    rails = [p for p in ps if p not in legs and _RAIL_RE.search(p["name"] or "")]
    if not rails:
        return None
    panels = [p for p in ps if p not in legs and p not in rails
              and _PANEL_RE.search(p["name"] or "")
              and p["size"][2] <= 0.5 * min(p["size"][0], p["size"][1])]
    softs = [p for p in ps if p not in legs and p not in rails and p not in panels
             and _SOFT_RE.search(p["name"] or "")]
    lw, ld, h_all = [float(v) for v in leg["size"][:3]]

    xs = [_rail_dims(r)[0] for r in rails if not re.search(r"(左右|侧)", r["name"] or "")]
    ys = [_rail_dims(r)[1] for r in rails if re.search(r"(左右|侧)", r["name"] or "")]
    w = (max(xs) + 2 * lw) if xs else 0.0
    d = (max(ys) + 2 * ld) if ys else 0.0
    if not w:
        w = (max(_rail_dims(r)[0] for r in rails) + 2 * lw)
    if not d:
        d = (max(_rail_dims(r)[1] for r in rails) + 2 * ld)
    # 榫卯会让前后/左右档长度略有差异（如 520/566），近似方形时按方形出图
    if w and d and max(w, d) / min(w, d) < 1.12:
        w = d = min(w, d)

    board = max(panels, key=lambda p: p["size"][0] * p["size"][1]) if panels else None
    t = float(board["size"][2]) if board else 0.0
    leg_h = h_all - t if t else h_all
    rail_top = leg_h
    boxes = []

    def _add(p, size, pos, group=""):
        boxes.append({
            "id": p.get("id") or "", "name": p.get("name") or "部件",
            "spec": p.get("spec") or "", "material": p.get("material") or "",
            "group": group or p.get("group") or "",
            "color": p.get("color") or "#999999", "qty": p.get("qty") or 1,
            "size": [float(v) for v in size], "pos": [float(v) for v in pos],
            "depth": int(p.get("depth") or 0), "ai": bool(p.get("ai")),
            "product": "", "ai_src": p.get("ai_src") or "",
        })

    # 4 条腿在四角（外皮与框架平齐；有座板时腿截到板底）
    for sx in (-1, 1):
        for sy in (-1, 1):
            _add(leg, [lw, ld, leg_h],
                 [w / 2.0 + sx * (w / 2.0 - lw / 2.0),
                  d / 2.0 + sy * (d / 2.0 - ld / 2.0), leg_h / 2.0],
                 group="框架")
    # 横档：插在腿上沿（顶板下），前后沿 X / 左右沿 Y
    for r in rails:
        rx, ry, rh = _rail_dims(r)
        n = min(_qty(r.get("qty")), 4)
        sides = []
        if re.search(r"(左右|侧)", r["name"] or ""):
            sides = [(-1, 0), (1, 0)][:max(1, n)]
        else:
            sides = [(0, -1), (0, 1)][:max(1, n)]
        if n >= 4:
            sides = [(-1, 0), (1, 0), (0, -1), (0, 1)]
        for sx, sy in sides:
            _add(r, [rx, ry, rh],
                 [w / 2.0 + sx * (w / 2.0 - rx / 2.0),
                  d / 2.0 + sy * (d / 2.0 - ry / 2.0),
                  rail_top - rh / 2.0 if rail_top > rh else rh / 2.0])
    # 坐垫底板：盖在框架上（顶面与腿顶平齐，腿会被截到板底）
    if board:
        _add(board, [float(v) for v in board["size"][:3]],
             [w / 2.0, d / 2.0, h_all - t / 2.0], group="软包坐垫")
    # 软包层（海绵/面料等）叠在座面上
    z = h_all
    for p in sorted(softs, key=lambda q: -q["size"][0] * q["size"][1]):
        pw, pd, ph = [float(v) for v in p["size"][:3]]
        _add(p, [pw, pd, ph], [w / 2.0, d / 2.0, z + ph / 2.0], group="软包坐垫")
        z += ph
    _trim_under_top(boxes)
    if explode:
        for b in boxes:
            b["pos"][0] = w / 2.0 + (b["pos"][0] - w / 2.0) * 1.35
            b["pos"][1] = d / 2.0 + (b["pos"][1] - d / 2.0) * 1.35
            if b["pos"][2] > 0.5 * h_all:
                b["pos"][2] += 100.0
    xs2, ys2, zs2 = [], [], []
    for b in boxes:
        x, y, zz = b["pos"]
        bw, bd, bh = b["size"]
        xs2 += [x - bw / 2.0, x + bw / 2.0]
        ys2 += [y - bd / 2.0, y + bd / 2.0]
        zs2 += [zz - bh / 2.0, zz + bh / 2.0]
    minx, miny, minz = min(xs2), min(ys2), min(zs2)
    for b in boxes:
        b["pos"][0] -= minx
        b["pos"][1] -= miny
        b["pos"][2] -= minz
    spec = {"W": max(xs2) - minx, "D": max(ys2) - miny, "H": max(zs2) - minz}
    return {"boxes": boxes, "spec": spec,
            "products": [{"name": "四腿框架", "parts": len(boxes), "spec": spec}]}


# ── 布局：钢架沙发座模块（管框 + 钣金座面 + 角码/平簧）─────────────────
# ★ 2026-11-06（用户实报：「Module Sofa-Seat module.dwg 产生示意图和 3d 建模时，
#   连沙发的形状都没」）：这张图的 BOM 全是**工艺规格命名** —— `20*30*1.2t*660L`
#   矩形管、`20*20*0.8t*225L` 方管、`755*229.5*3.0t` 钣金 —— 一个「腿 / 横档 /
#   座板」都没有。靠名称判角色的 _layout_frame 必然落空，最后掉进通用货架平铺：
#   13 件摊成一排、包络 755×614×715，沙发直接消失。
#
#   真实装配关系从图面 BOM 表的「数量」列能读全（Frame 1 那张表）：
#     20*20*0.8t*225L  ×4 → 四条腿（225 = 座高，不是最长的管，是最短的「较高的」）
#     20*20*0.8t*715L  ×4 → 沿 X 的前后档（上下各一对，双档）
#     20*30*1.2t*660L  ×2 → 沿 Y 的左右主梁（截面 20×30 加高）
#     20*20*0.8t*660L  ×2 → 沿 Y 的左右下档
#     20*20*0.8t*185L  ×4 → 腿间短撑（前后各 2）
#     430*20*4.5t / 485*20*4.5t 各 ×2 → 框内扁钢横撑（长度介于进深与座宽之间）
#     755/706*229.5*3.0t ×4 → 座面板条（229.5 宽 × 3 条 = 688.5 ≈ 座深 700）
#     115*115*3.0t ×4 / 135*135*4.5t ×4 → 角码（焊在腿顶）
#     33.4*185*2.0t ×9 → 沙发平簧（铺在座面下）
#   所以这里改按**尺寸形态**认角色，完全不看名称；判不准一律返回 None。
_SOFA_SECTION_MAX = 60.0       # 管截面上限（方管/矩形管）
_SOFA_DECK_AREA = 40000.0      # 200×200 以上才算座面板条
_SOFA_GUSSET_AREA = 8000.0     # 100×80 以上、近方形 → 角码
_SOFA_PLATE_T = 6.0            # 钣金/板件厚度上限


def _sofa_dims(p):
    """→ (长, 宽, 第三维)；判不出返回 None。

    ★ parse_dims 对管/型材把「长度 L」放进第三位、截面放前两位；钣金件则是
      「长 × 宽 × 板厚」。两者形状上都能读，区别只在第三维语义 —— 由调用方判断。
    """
    raw = list(p.get("raw") or [])
    if len(raw) < 3:
        return None
    try:
        vals = [float(v) for v in raw[:3]]
    except (TypeError, ValueError):
        return None
    if min(vals) <= 0:
        return None
    return vals[0], vals[1], vals[2]


def _sofa_groups(parts):
    """按形态分桶：管 / 座面 / 扁钢撑 / 平簧 / 角码；座框族不成立返回 None。

    全部只看几何，不看名称（这类图纸件名就是规格串本身）：
      · 管：第三维（长度）≥4× 截面最大边且截面 ≤60
      · 座面：板面 ≥40000mm²、厚 ≤6
      · 扁钢撑：厚 2~8、宽 12~40、长 250~650（430*20*4.5t 这种）
      · 平簧：厚 ≤3、宽 ≤45、长 100~300（33.4*185*2.0t）
      · 角码：近方形、边长 100~200、厚 ≤6
    """
    tubes, decks, bars, clips, gussets = [], [], [], [], []
    for p in parts:
        if not p.get("size"):
            continue
        d = _sofa_dims(p)
        if not d:
            continue
        a, b, c = max(d[0], d[1]), min(d[0], d[1]), d[2]
        if c >= 4.0 * b and b <= _SOFA_SECTION_MAX and c >= 100.0:
            tubes.append({"p": p, "len": c, "sa": a, "sb": b})
        elif b >= 3.0 and c <= _SOFA_PLATE_T and a * b >= _SOFA_DECK_AREA:
            decks.append({"p": p, "len": a, "w": b, "t": c})
        elif 2.0 <= c <= 8.0 and 12.0 <= b <= 40.0 and 250.0 <= a <= 650.0:
            bars.append({"p": p, "len": a, "w": b, "t": c})
        elif c <= 3.0 and b <= 45.0 and 100.0 <= a <= 300.0:
            clips.append({"p": p, "len": a, "w": b, "t": c})
        elif 80.0 <= b and 100.0 <= a <= 220.0 and b <= 220.0 and c <= _SOFA_PLATE_T:
            gussets.append({"p": p, "len": a, "w": b, "t": c})
        # ★ 余下判不出角色的小件（如 `%%C50*30L` ⌀50×30 圆垫，图面数量仅 1）
        #   一律**不参与布局**：数量不明时硬放到四角会凭空造出 3 件不存在的部件，
        #   比不画更失真。它们仍完整保留在 BOM 明细里，只是不进示意图。
    if len(tubes) < 3 or not decks:
        return None
    lens = sorted({round(t["len"]) for t in tubes}, reverse=True)
    if len(lens) < 2 or lens[0] < 2.0 * lens[-1]:
        return None
    return {"tubes": tubes, "decks": decks, "bars": bars,
            "clips": clips, "gussets": gussets}


def _layout_sofa_seat(parts, explode=False):
    """钢架沙发座模块：4 腿落地 → 上下档围框 → 座面铺板 → 平簧/角码。

    分层（自下而上）：
      0 .. leg_h    四条腿（短管里**最长**的那批，225 = 座高）
      0 .. 40       沿 Y 的下档（左右各一）
      leg_h-40..leg_h 沿 Y 的主梁（截面加高的那根）+ 沿 X 的前后上档
      0.45·leg_h    腿间短撑 + 框内扁钢横撑（内部加强）
      leg_h         角码贴在四条腿顶
      frame_top     座面板条铺满框口（真实板宽，超出则按能铺下的条数居中）
      +t            平簧铺在座面上（示意弹簧层）
    返回与 layout() 同构的 dict；判不出返回 None（交回原布局）。
    """
    g = _sofa_groups(parts)
    if not g:
        return None
    tubes, decks, gussets = g["tubes"], g["decks"], g["gussets"]
    bars, clips = g["bars"], g["clips"]

    # ── 管件排序：短→腿，长→框 ──────────────────────────────────────
    tubes.sort(key=lambda t: t["len"])
    max_len = tubes[-1]["len"]
    short = [t for t in tubes if t["len"] <= 0.55 * max_len]
    longs = [t for t in tubes if t["len"] > 0.55 * max_len]
    if not short or not longs:
        return None
    leg = max(short, key=lambda t: t["len"])            # 短管里最高的一批 = 腿
    leg_h = leg["len"]
    braces = [t for t in short if t is not leg]          # 185L 那种腿间短撑

    # ── 长管按长度**分组**分 X / Y（阈值会被 660 vs 715 这种近似长度骗到）──
    #    最长那组沿 X（前后档），次长那组沿 Y（左右梁）。
    W = max_len
    rail_x, rail_y = [], []
    for t in longs:
        # 与最长长度相差 3% 以内 → 同一方向（榫卯/公差导致的微小差异）
        if t["len"] >= 0.97 * W:
            rail_x.append(t)
        else:
            rail_y.append(t)
    if not rail_x or not rail_y:
        return None
    Dy = max(t["len"] for t in rail_y) + 2.0 * max(t["sb"] for t in rail_y)
    D = max(Dy, sum(d["w"] for d in decks[:3]))

    boxes = []

    def _add(p, size, pos, group=""):
        boxes.append({
            "id": p.get("id") or "", "name": p.get("name") or "部件",
            "spec": p.get("spec") or "", "material": p.get("material") or "",
            "group": group or p.get("group") or "",
            "color": p.get("color") or "#999999", "qty": max(1, min(_qty(p.get("qty")), 8)),
            "size": [float(v) for v in size], "pos": [float(v) for v in pos],
            "depth": int(p.get("depth") or 0), "ai": bool(p.get("ai")),
            "product": "", "ai_src": p.get("ai_src") or "",
        })

    # ── 1. 四条腿（四角，外皮与框平齐）─────────────────────────────
    lw, ld = min(leg["sa"], leg["sb"]), max(leg["sa"], leg["sb"])
    for sx in (-1, 1):
        for sy in (-1, 1):
            _add(leg["p"], [lw, ld, leg_h],
                 [W / 2.0 + sx * (W / 2.0 - lw / 2.0),
                  D / 2.0 + sy * (D / 2.0 - ld / 2.0), leg_h / 2.0], group="腿")

    # ── 2+3. 座框围合：rail_y 只有一组（左右梁），上主梁 + 下档各一对 ──────
    #    ★ 每根管只落一次「左右两根」，绝不按 qty 再乘 —— BOM 的 qty 常被
    #      AI 归成 1（实测这份图 5 根管都写成 qty=1），按 qty 摆会漏件或重件。
    low_z = 20.0
    frame_top = leg_h
    if rail_y:
        # 截面最高的那根当上主梁，其余（截面矮的）当下档
        main = max(rail_y, key=lambda t: t["sa"])
        lower = [t for t in rail_y if t is not main]
        for t in lower:                       # 下档：只在低处放一对
            w, h = min(t["sa"], t["sb"]), max(t["sa"], t["sb"])
            for sx in (-1, 1):
                _add(t["p"], [w, t["len"], h],
                     [W / 2.0 + sx * (W / 2.0 - w / 2.0), D / 2.0, low_z + h / 2.0],
                     group="下档")
        w, h = min(main["sa"], main["sb"]), max(main["sa"], main["sb"])
        for sx in (-1, 1):                    # 上主梁：贴腿顶
            _add(main["p"], [w, main["len"], h],
                 [W / 2.0 + sx * (W / 2.0 - w / 2.0), D / 2.0, leg_h + h / 2.0],
                 group="座框")
        frame_top = leg_h + h

    # 沿 X 的档：概念上前后各一根；BOM 里 qty=4 的（715L×4）表示上下双档
    for t in rail_x:
        w, h = min(t["sa"], t["sb"]), max(t["sa"], t["sb"])
        zs = ([low_z + h / 2.0, leg_h + h / 2.0]
              if max(1, min(_qty(t["p"].get("qty")), 4)) >= 4
              else [leg_h + h / 2.0])
        for z in zs:
            for sy in (-1, 1):
                _add(t["p"], [t["len"], w, h],
                     [W / 2.0, D / 2.0 + sy * (D / 2.0 - w / 2.0), z], group="座框")
        frame_top = max(frame_top, leg_h + h)

    # ── 4. 腿间短撑（沿 Y，左右各前后两根）+ 框内扁钢横撑（沿 X）──────
    mid_z = 0.45 * leg_h
    # 腿间短撑：沿 Y 方向连前后腿（左右各一根）；数量 4 → 左右各上下两根
    for t in braces:
        w, h = min(t["sa"], t["sb"]), max(t["sa"], t["sb"])
        for sx in (-1, 1):
            _add(t["p"], [w, t["len"], h],
                 [W / 2.0 + sx * (W / 2.0 - w / 2.0), D / 2.0, mid_z],
                 group="短撑")
    # 框内扁钢横撑：沿 X 方向架在左右梁之间（按件各放一根，前后分开）
    for i, t in enumerate(bars[:4]):
        sy = -1 if i % 2 == 0 else 1
        _add(t["p"], [t["len"], t["w"], t["t"]],
             [W / 2.0, D / 2.0 + sy * (D / 2.0 - lw - t["w"] / 2.0), mid_z],
             group="横撑")

    # ── 5. 角码：贴在四条腿顶（近方形小板）─────────────────────────
    for p in gussets[:2]:
        d = _sofa_dims(p["p"])
        gw, gt = min(d[0], d[1]), d[2]
        for sx in (-1, 1):
            for sy in (-1, 1):
                _add(p["p"], [gw, gw, gt],
                     [W / 2.0 + sx * (W / 2.0 - lw / 2.0 - gw / 2.0 + 2.0),
                      D / 2.0 + sy * (D / 2.0 - ld / 2.0 - gw / 2.0 + 2.0),
                      leg_h - gt / 2.0], group="角码")

    # ── 6. 座面板条：按真实板宽沿 Y 铺满框口（**不拉伸**）────────────
    #    ★ 实测这份图只有 2 条板（755/706 × 229.5），而座深 ≈700 —— 差 240mm。
    #      图纸 BOM 里 229.5 宽的板共 4 块（755×2 + 706×2），是「3 条铺满 +
    #      1 条余料」。这里按板宽算该铺几条（700/229.5 ≈ 3），把同规格件重复铺，
    #      绝不把板宽拉成 350 去凑数（会把 229.5 的板画变形）。
    strips = sorted(decks, key=lambda d: -d["len"])
    if strips:
        mw = sorted(d["w"] for d in strips)[len(strips) // 2] or 1.0
        n_fit = max(1, int(round(D / mw)))
        y = (D - n_fit * mw) / 2.0
        for i in range(n_fit):
            d = strips[i % len(strips)]
            # ★ 板长用**真实值**：755×229.5 的座面板比 715 的框长 40mm（前沿出边），
            #   夹到框宽会把板画短；包络由末尾统一按实际盒子重算。
            _add(d["p"], [d["len"], mw, d["t"]],
                 [W / 2.0, y + mw / 2.0, frame_top + d["t"] / 2.0], group="座面板")
            y += mw
        deck_top = frame_top + max(d["t"] for d in strips)
    else:
        deck_top = frame_top

    # ── 7. 平簧：铺在座面板**下方**（技术要求：沙发用平簧，两端回弯防脱落）──
    #    沿 X 均分若干根，每根沿 Y 拉长到接近座深 —— 这才是弹簧层的样子。
    if clips:
        cp = clips[0]
        n = min(max(len(clips), 3), 9)
        spring_len = min(max(cp["len"], D * 0.9), D * 0.94)
        sz = frame_top - cp["t"] / 2.0
        for i in range(n):
            x = W * (i + 0.5) / n
            _add(cp["p"], [max(cp["w"], 30.0), spring_len, cp["t"]],
                 [x, D / 2.0, sz], group="平簧")

    if explode:
        for b in boxes:
            b["pos"][0] = W / 2.0 + (b["pos"][0] - W / 2.0) * 1.4
            b["pos"][1] = D / 2.0 + (b["pos"][1] - D / 2.0) * 1.4
            if b["pos"][2] > 0.55 * deck_top:
                b["pos"][2] += 110.0

    xs2, ys2, zs2 = [], [], []
    for b in boxes:
        x, yv, z = b["pos"]
        w2, d2, h2 = b["size"]
        xs2 += [x - w2 / 2.0, x + w2 / 2.0]
        ys2 += [yv - d2 / 2.0, yv + d2 / 2.0]
        zs2 += [z - h2 / 2.0, z + h2 / 2.0]
    minx, miny, minz = min(xs2), min(ys2), min(zs2)
    for b in boxes:
        b["pos"][0] -= minx
        b["pos"][1] -= miny
        b["pos"][2] -= minz
    spec = {"W": max(xs2) - minx, "D": max(ys2) - miny, "H": max(zs2) - minz}
    return {"boxes": boxes, "spec": spec,
            "products": [{"name": "沙发座模块", "parts": len(boxes), "spec": spec}]}


# ── 布局：软体沙发（座垫 / 靠背 / 扶手 / 木框）─────────────────────────
_SOFT_SOFA_RE = re.compile(r"(沙发|sofa|couch)", re.I)
_SOFA_FRAME_RE = re.compile(r"(主体框架|沙发框架|木架|内框架)", re.I)
_SOFA_SEAT_RE = re.compile(r"(座垫|坐垫|座包|坐包)", re.I)
_SOFA_BACK_RE = re.compile(r"(靠背|背垫|靠垫)", re.I)
_SOFA_ARM_RE = re.compile(r"(扶手)", re.I)
_SOFA_APRON_RE = re.compile(r"(围板|裙板)", re.I)
_SOFA_BOARD_RE = re.compile(r"(座面支撑板|坐面支撑板|座板|承托板)", re.I)


def _is_soft_sofa(parts, product_name="", log=None):
    """产品级品类判定：复用品类专家，别让软包件被柜体角色表劫持。"""
    try:
        from business_logic.biz_skill_dispatch import classify_product
        cats, _ = classify_product(list(parts or []), str(product_name or ""))
        return "沙发" in cats
    except Exception as e:                                    # noqa: BLE001
        (log or (lambda *_: None))(
            "⚠ 产品品类判定失败，按软包件名兜底：%s: %s" % (type(e).__name__, str(e)[:120]))
        return bool(_SOFT_SOFA_RE.search(str(product_name or ""))) or any(
            _SOFT_SOFA_RE.search(str(p.get("name") or "")) for p in (parts or []))


def _sofa_prior_profile(W, H, seat_top, back_h, arm_w, arm_h):
    """沙发**正视剖面**（X-Z，mm，原点左下）—— 品类先验，图不可用时的兜底。

    ★ 2026-11-27（用户实报「3D 跟图片不像，轮廓都没」）：旧布局把座垫/靠背/扶手
      各摆成轴对齐长方体，产出的东西没有任何「沙发剪影」——而人认沙发靠的正是
      正视轮廓：**两侧扶手低、中间靠背高**的阶梯形。

    剖面点序（逆时针）：
        (0,0) → (0,arm_h) → (arm_w,arm_h) → (arm_w,back_h) → (W-arm_w,back_h)
        → (W-arm_w,arm_h) → (W,arm_h) → (W,0)
    """
    W, H = float(W), float(H)
    arm_w = max(1.0, min(float(arm_w), W * 0.4))
    arm_h = max(1.0, min(float(arm_h), H))
    back_h = max(arm_h, min(float(back_h), H))
    seat_top = max(1.0, min(float(seat_top), back_h))
    pts = [[0.0, 0.0], [0.0, arm_h], [arm_w, arm_h], [arm_w, back_h],
           [W - arm_w, back_h], [W - arm_w, arm_h], [W, arm_h], [W, 0.0]]
    try:
        from common.part_profile import from_points
        return from_points(pts, source="sofa_prior")
    except Exception as e:                                  # noqa: BLE001
        _log.warning("沙发先验剖面生成失败（软包回退长方体）：%s: %s",
                     type(e).__name__, e, exc_info=True)
        return None


def _profile_heights(prof, W):
    """正视剖面 → (arm_h, back_h)：最高点=靠背顶，**最外侧 2% 宽度**的最高点=扶手顶。

    ★ 2026-11-27：一开始用「两侧 15% 宽度带」取最高点，实测把靠背两侧的顶角
      算成了扶手顶（三人位沙发的靠背往往占到全宽 75%，15% 带宽必然吃进靠背
      边缘）→ 扶手被建成和靠背一样高，轮廓信息全丢。扶手只可能出现在**轮廓
      最外侧的竖直边上**，取 2% 足够且不会碰到靠背。

    实景/白底产品图都可能是「靠背横贯整个宽度」的沙发，此时最外侧最高点就等于
    靠背顶 —— 这不是错误，只是说明这排沙发没有独立外露的扶手顶线，扶手按
    back_h 建也仍然与图片一致（宁可与图一致，也不硬造台阶）。
    """
    if not isinstance(prof, dict):
        return None
    pts = prof.get("points") or []
    if len(pts) < 4:
        return None
    try:
        qs = [(float(q[0]), float(q[1])) for q in pts]
    except (TypeError, ValueError, IndexError):
        return None
    zs = [q[1] for q in qs]
    back_h = max(zs)
    x0 = min(q[0] for q in qs)
    x1 = max(q[0] for q in qs)
    span = x1 - x0
    if span <= 1e-9:
        return None
    tol = span * 0.02
    side = [q[1] for q in qs if q[0] <= x0 + tol or q[0] >= x1 - tol]
    arm_h = max(side) if side else back_h * 0.72
    return max(1.0, min(arm_h, back_h)), back_h


def _arm_front_profile(arm_w, arm_h):
    """扶手**正视剖面**（X-Z）：竖直板 + **顶部两角倒圆**（外翻扶手的真实剖面）。

    ★ 2026-11-27（自己踩的坑）：最初按「L 形」写剖面
      `[0,0]→[0,ah]→[inner,ah]→[aw,ah-r]→[aw,seat_top]→[aw,0]`，但后三点在
      u=aw 上共线，多边形退化成「顶部右侧斜切的梯形」，`seat_top` 完全没生效，
      而且从几何上讲扶手也不是 L 形 —— L 是「扶手 + 座垫侧向空隙」被误当成
      一个件。扶手本身是宽 arm_w、高 arm_h 的竖直板，造型全在**顶部圆角**上。

    半径取 min(35% 高, 55% 宽)：既保证顶部明显圆润（去掉硬边直角），又不会
    把窄扶手削成半圆。
    """
    aw, ah = float(arm_w), float(arm_h)
    if aw <= 0 or ah <= 0:
        return None
    r = max(6.0, min(ah * 0.35, aw * 0.55))
    return _round_rect_profile(aw, ah, min(r, min(aw, ah) / 2.0),
                               ("u0v1", "u1v1"), n=6)


def _upholstery_profile(u, v, r_ratio=0.28, r_max=70.0):
    """软包件圆角轮廓（四角倒圆 = 枕头/鼓包形）——去掉硬边直角。

    座垫/靠背的「饱满感」全在圆角上：方盒软包一眼是泡沫块，倒圆后才是软包。

    ★ 2026-11-27 半径收敛：一开始按短边 35%（上限 90）倒圆，实测靠背 468 高
      被倒成 R140，正视像三块「墓碑」。软包圆角是**边缘鼓包**而不是整体椭化，
      半径应远小于件尺寸：默认 28% 短边、上限 70mm（座垫）/ 80mm（靠背）。
    """
    try:
        u, v = float(u), float(v)
    except (TypeError, ValueError):
        return None
    if u <= 1e-6 or v <= 1e-6:
        return None
    r = max(6.0, min(float(r_max), min(u, v) * float(r_ratio)))
    corners = ("u0v0", "u1v0", "u1v1", "u0v1")
    return _round_rect_profile(u, v, min(r, min(u, v) / 2.0), corners, n=6)


def _image_front_profile(rec, W, H):
    """解析记录 → 可信**正视剖面**（mm profile）；没有可信轮廓 → None。

    只认 `contour_valid=True` 的产物。实景照片（背景过杂）在 `biz_image_geometry`
    里就被判为不可信，这里拿不到东西，布局自动回退品类先验剖面 —— 绝不拿
    一张「画布矩形」当产品外形去拉伸 3D。
    """
    W, H = float(W or 0), float(H or 0)
    if W <= 0 or H <= 0:
        return None
    try:
        from backend.biz_image_geometry import load_geometry, front_profile_mm
    except Exception as e:                                  # noqa: BLE001
        _log.warning("图片几何模块不可用：%s: %s", type(e).__name__, e, exc_info=True)
        return None
    for img in (_drawing_images(rec) or [])[:4]:
        try:
            geo = load_geometry(os.path.dirname(img))
        except Exception as e:                              # noqa: BLE001
            _log.warning("读取 %s 的 ai_geometry 失败：%s: %s",
                         img, type(e).__name__, e, exc_info=True)
            continue
        if not geo:
            continue
        prof = front_profile_mm(geo, W, H)
        if isinstance(prof, dict) and prof.get("points"):
            return prof
    return None


# ── 布局：上下铁架床（立管 + 上下床框 + 床板横管 + 护栏）──────────────
# ★ 2026-11-28（用户实报「上下铁架床，生成示意图和三维建模一点都不像」）：
#   BTT1174 的 BOM 是真实床架（BTT1174-01..19），但 normalize_parts 把
#   「Ø45x1.0」「Ø5/8"x0.7」这类管件判成无尺寸而丢弃，只剩下包装箱；
#   通用货架布局再把包装铺成一排盒子 → 3D 包络 1452×227.5×2120，完全不是床。
#   这里按装配名识别上下床，直接使用原始 BOM 的管件规格搭床架；包装/五金不参与。
_BUNK_HINT = re.compile(r"(上下床|上下铺|高低床|雙層床|双层床|BUNK|子母床)", re.I)
_BUNK_TUBE = re.compile(r"(立管|橫管|横管|方管|弧管|床板)", re.I)
_BUNK_SKIP = re.compile(r"(包装|包裝|PE袋|外箱|內盒|内盒|保丽龙|紙板|纸板|护角|護角|"
                       r"束带|波浪纸|說明書|说明书|扳手|螺絲|螺丝|華司|华司|拉帽|管塞|內套牙|内套牙)", re.I)


def _bunk_asm_names(assemblies):
    return " ".join(str(a.get("name") or "") for a in (assemblies or []))


def _is_bunk_bed(parts, assemblies):
    """上下床判据：装配名同时出现上床/下床，且至少 3 组立管；或产品名带高低床。"""
    names = _bunk_asm_names(assemblies)
    if not names:
        return False
    if _BUNK_HINT.search(names):
        return True
    return ("上床" in names and "下床" in names
            and sum(1 for a in (assemblies or [])
                    if "立管" in str(a.get("name") or "")) >= 3)


def _frac_mm(s):
    """英寸分数/小数 → mm：5/8" → 15.875；1.0 → 1.0（无引号按 mm）。"""
    s = str(s or "").strip().replace("”", '"').replace("“", '"')
    inch = '"' in s or "英寸" in s
    s = s.replace('"', "").replace("英寸", "").strip()
    try:
        if "/" in s:
            a, b = s.split("/", 1)
            v = float(a) / float(b)
        else:
            v = float(s)
    except Exception:                                        # noqa: BLE001
        return None
    return v * 25.4 if inch else v


def _bunk_round_tube(p):
    """从「Ø45x1.0 / Ø5/8"x0.7 / Ø3/4"x0.8」取 (外径, 壁厚)，单位 mm。"""
    spec = str((p or {}).get("spec") or "")
    m = re.search(r"(?:Ø|⌀|%%C|D)\s*([0-9./\"]+)\s*(?:[x×*]\s*([0-9.]+))?", spec, re.I)
    if not m:
        return None
    d = _frac_mm(m.group(1))
    wall = None
    try:
        wall = float(m.group(2)) if m.group(2) else None
    except (TypeError, ValueError):
        wall = None
    if not d or d <= 0:
        return None
    if wall is None or wall <= 0 or wall >= d / 2.0:
        wall = 1.0
    return round(d, 3), round(wall, 3)


def _bunk_dims(src, parts):
    """床体包络：优先用图纸 specs（BTT1174 = 2118×985×1586），其次按常见上下床兜底。"""
    L, W, H = 2026.0, 985.0, 1586.0
    try:
        from frontend.biz_brep_build import extract_dxf_constraints
        dxf = extract_dxf_constraints(src) if src else {}
        # 图框 specs 前三个就是整床外形（实测 BTT1174：2118 / 985 / 1586）。
        sv = [float(v) for v in (dxf.get("specs") or [])[:3]
              if isinstance(v, (int, float))]
        if len(sv) >= 3:
            a, b, c = sorted(sv[:3])
            if 700.0 <= a <= 1300.0 and 1300.0 <= b <= 1900.0 and 1500.0 <= c <= 2600.0:
                L, W, H = c, a, b
        else:
            vals = [float(v) for v in ((dxf.get("dims") or []))
                    if isinstance(v, (int, float))]
            lv = [v for v in vals if 1950.0 <= v <= 2150.0]
            wv = [v for v in vals if 900.0 <= v <= 1100.0]
            hv = [v for v in vals if 1450.0 <= v <= 1700.0]
            if lv:
                L = max(lv)
            if wv:
                W = sorted(wv)[len(wv) // 2]
            if hv:
                H = sorted(hv)[len(hv) // 2]
    except Exception:                                        # noqa: BLE001
        pass
    return round(L, 2), round(W, 2), round(H, 2)


def _bunk_ladder_rows(parts, src=None):
    """取 BTT1174-15 楼梯明细：优先 BOM 行，解析器没补到时回读普通文字表。

    ★ 2026-11-28（用户实报「图纸上有个梯子，模型还是没有」）：
      梯子是独立子装配图（BTT1174-15 樓梯平面圖），总装轴测图本身没画；
      旧 `_layout_bunk` 又只写死床架/护栏，所以 BOM 有梯子也不会建模。
      这里把梯子作为**独立装配**接进布局，而不是伪装成护栏横管。
    """
    def _name(p):
        return str((p or {}).get("name") or "")

    rows = []
    for p in (parts or []):
        if not isinstance(p, dict):
            continue
        parent = str(p.get("parent") or p.get("parent_code")
                     or p.get("_parent_code") or "")
        source = str(p.get("source") or "")
        if (parent.startswith("BTT1174-15") or parent.endswith("-15")
                or "梯" in parent or "梯" in source):
            rows.append(p)
    if rows:
        return rows
    if not src:
        return []
    try:
        from backend.cad_text_bom import table_for_code, tables_from_dxf
        table = table_for_code(tables_from_dxf(str(src)), "BTT1174-15")
        if table:
            return list(table.get("rows") or [])
    except Exception:                                        # noqa: BLE001
        return []
    return []


def _bunk_len_mm(p, default=0.0):
    """取管件下料长度：850 / 310+6 / 935+10 → 850 / 310 / 935。"""
    for key in ("cut_length_raw", "finished", "length", "spec"):
        s = str((p or {}).get(key) or "")
        m = re.search(r"([0-9]+(?:\.[0-9]+)?)", s)
        if m:
            try:
                return float(m.group(1))
            except ValueError:
                pass
    return float(default)


def _layout_bunk(parts, assemblies=None, src=None, explode=False):
    """上下铁架床专用布局：4 立管 + 上下床框 + 44 根床板横管 + 前后护栏。

    仅使用真实 BOM 的管件规格（Ø45x1.0 / Ø3/4"x0.8 / Ø5/8"x0.7 / 20x40x1.0），
    包装、五金、螺丝、说明书一律不建模。返回与 layout() 同构的 dict；
    不是上下床返回 None，交回原链路。
    """
    if not _is_bunk_bed(parts, assemblies):
        return None
    L, W, H = _bunk_dims(src, parts)
    raw = [p for p in (parts or []) if isinstance(p, dict)]
    asm = [a for a in (assemblies or []) if isinstance(a, dict)]

    def _by_asm(*prefixes):
        out = []
        for p in raw:
            parent = str(p.get("parent") or p.get("part_no") or "")
            if any(parent.startswith(x) for x in prefixes):
                if not _BUNK_SKIP.search(str(p.get("name") or "")):
                    out.append(p)
        return out

    def _pick(prefixes, name_kw=None):
        cand = _by_asm(*prefixes)
        if name_kw:
            cand = [p for p in cand if name_kw in str(p.get("name") or "")]
        return cand[0] if cand else None

    post = _pick(("BTT1174-01", "BTT1174-02", "BTT1174-03"), "立管")
    if not post:
        post = next((p for p in raw if "立管" in str(p.get("name") or "")), None)
    post_tube = _bunk_round_tube(post) or (45.0, 1.0)

    # 床架/护栏的圆管样本（3/4" = 19.05，5/8" = 15.875）
    rail16 = _pick(("BTT1174-04", "BTT1174-05", "BTT1174-06", "BTT1174-08"), "橫管")
    slat = _pick(("BTT1174-14",), "床板橫管") or _pick(("BTT1174-14",), "橫管")
    guard_post = _pick(("BTT1174-06", "BTT1174-08"), "立管")
    rect = _pick(("BTT1174-09", "BTT1174-10", "BTT1174-11"), "方管")

    rail_tube = _bunk_round_tube(rail16) or (19.05, 0.8)
    slat_tube = _bunk_round_tube(slat) or (15.875, 0.7)
    guard_tube = _bunk_round_tube(guard_post) or (19.05, 0.8)
    rect_w, rect_h, rect_t = 20.0, 40.0, 1.0
    if rect:
        m = re.search(r"([0-9.]+)\s*[x×*]\s*([0-9.]+)\s*[x×*]\s*([0-9.]+)",
                      str(rect.get("spec") or ""))
        if m:
            rect_w, rect_h, rect_t = [float(x) for x in m.groups()[:3]]

    boxes = []
    steel = _color_for("铁", 0)
    light = _color_for("不锈钢", 0)

    def _add(p, size, pos, tube=None, group="", color=None):
        size = [round(float(v), 2) for v in size]
        pos = [round(float(v), 2) for v in pos]
        b = {
            "id": str((p or {}).get("part_no") or (p or {}).get("name") or group),
            "name": str((p or {}).get("name") or group),
            "spec": str((p or {}).get("spec") or ""),
            "material": str((p or {}).get("material") or "铁"),
            "group": group, "qty": 1,
            "color": color or steel,
            "size": size, "pos": pos, "depth": 0, "ai": False,
            "product": "", "_bunk": True,
        }
        if tube:
            b["tube"] = dict(tube)
        boxes.append(b)
        return b

    def _round_size(d, length, axis):
        d = round(float(d), 2)
        length = round(float(length), 2)
        if axis == "x":
            return [length, d, d]
        if axis == "y":
            return [d, length, d]
        return [d, d, length]

    def _round_tube(d, wall, axis):
        return {"kind": "round", "d": round(float(d), 2),
                "wall": round(float(wall), 2), "axis": axis}

    # ── 1. 四根 Ø45 立管（外皮落地，高度 = 整床 H）────────────────────
    pd = float(post_tube[0])
    for x in (pd / 2.0, L - pd / 2.0):
        for y in (pd / 2.0, W - pd / 2.0):
            _add(post, _round_size(pd, H, "z"),
                 [x, y, H / 2.0], _round_tube(pd, post_tube[1], "z"), "立管")

    lower_z = round(H * 0.29, 2)          # 下床面 ≈ 460（1586 床）
    upper_z = round(H * 0.72, 2)          # 上床面 ≈ 1142
    guard_top = round(H - 35.0, 2)

    # ── 2. 上下床侧框：沿 X 的 Ø3/4" 圆管（左右各一）────────────────
    rail_d = float(rail_tube[0])
    for z in (lower_z, upper_z):
        for y in (rail_d / 2.0, W - rail_d / 2.0):
            _add(rail16, _round_size(rail_d, L - pd, "x"),
                 [L / 2.0, y, z], _round_tube(rail_d, rail_tube[1], "x"), "床框")

    # ── 3. 上下床板前后方管（20×40×1.0），沿 Y 封住床头/床尾 ─────────
    for z in (lower_z, upper_z):
        for x in (pd + rect_w / 2.0, L - pd - rect_w / 2.0):
            _add(rect, [rect_w, W - pd, rect_h],
                 [x, W / 2.0, z], None, "床框")

    # ── 4. 床板横管（44 根，上下各 22 根，沿 Y 铺满床宽）─────────────
    sd = float(slat_tube[0])
    n_each = 22
    for z in (lower_z, upper_z):
        for i in range(n_each):
            x = pd + 25.0 + (L - 2.0 * pd - 50.0) * i / float(n_each - 1)
            _add(slat, _round_size(sd, W - pd, "y"),
                 [x, W / 2.0, z], _round_tube(sd, slat_tube[1], "y"), "床板横管")

    # ── 5. 上床护栏：前后/左右顶管 + 竖向短管（真实上下床的护栏）─────
    gd = float(guard_tube[0])
    for y in (gd / 2.0, W - gd / 2.0):
        _add(guard_post, _round_size(gd, L - pd, "x"),
             [L / 2.0, y, guard_top], _round_tube(gd, guard_tube[1], "x"), "护栏")
    for x in (gd / 2.0, L - gd / 2.0):
        _add(guard_post, _round_size(gd, W - pd, "y"),
             [x, W / 2.0, guard_top], _round_tube(gd, guard_tube[1], "y"), "护栏")
    # 护栏立柱：沿长边每 1/4 处一根，从床面到护栏顶
    for y in (gd / 2.0, W - gd / 2.0):
        for i in range(1, 4):
            x = L * i / 4.0
            _add(guard_post, _round_size(gd, guard_top - upper_z, "z"),
                 [x, y, (guard_top + upper_z) / 2.0],
                 _round_tube(gd, guard_tube[1], "z"), "护栏")

    # ── 6. 下床连管/小方管 + 左右扁鐵（床板下方的加强件）─────────────
    for z in (lower_z - 35.0, upper_z - 35.0):
        for y in (W * 0.38, W * 0.62):
            _add(rect, [L - 2.0 * pd, rect_w, rect_h],
                 [L / 2.0, y, z], None, "床板加强")
    for z in (lower_z - 12.0, upper_z - 12.0):
        for x in (L * 0.28, L * 0.5, L * 0.72):
            _add(_pick(("BTT1174-19",), "扁鐵"), [20.0, W - 2.0 * pd, 3.0],
                 [x, W / 2.0, z], None, "床板加强")

    # 小方管作为下床板中部的纵向连接（10×20×0.8）
    small = _pick(("BTT1174-18",), "小方管")
    if small:
        for y in (W * 0.5,):
            _add(small, [L - 2.0 * pd, 10.0, 20.0],
                 [L / 2.0, y, lower_z - 55.0], None, "床板加强")

    # ── 7. 梯子（BTT1174-15）：2 立管 Ø19.05×850 + 2 横管 Ø19.05×310 ──
    #   图面判读：上床前后护栏占满两侧长边（BTT1174-06/08），只有床尾端
    #   没有护栏，梯子只能装在床尾端。梯子平面沿床宽（YZ），两根立管在
    #   Y 向分开 329（中心距），横管沿 Y 跨 310；底端落在下床面 lower_z，
    #   850 高向上跨过上床面。旧版错在 z=0 从地面起步，且横管沿 X 放反。
    ladder = _bunk_ladder_rows(raw, src)
    if ladder:
        lad_post = next(
            (p for p in ladder if "立管" in str(p.get("name") or "")), None)
        lad_rung = next(
            (p for p in ladder
             if ("横管" in str(p.get("name") or "")
                 or "橫管" in str(p.get("name") or ""))),
            None)
        lad_tube = _bunk_round_tube(lad_post) or _bunk_round_tube(lad_rung) or (19.05, 1.0)
        lad_d, lad_wall = float(lad_tube[0]), float(lad_tube[1])
        lad_h = _bunk_len_mm(lad_post, 850.0) or 850.0
        lad_clear = _bunk_len_mm(lad_rung, 310.0) or 310.0
        lad_span = lad_clear + lad_d          # 图注 329 中心距 = 310 净宽 + Ø19
        lad_base = lower_z                    # 梯子底端：下床面（不是地面）
        lad_z1 = round(lad_base + 271.0, 2)   # 图注 271 / 290 / 289
        lad_z2 = round(lad_base + 561.0, 2)
        lad_x = L - 90.0                      # 床尾端，避开床尾方管
        lad_y = W / 2.0                       # 床宽居中，梯子平面沿 YZ
        for y in (lad_y - lad_span / 2.0, lad_y + lad_span / 2.0):
            _add(lad_post, _round_size(lad_d, lad_h, "z"),
                 [lad_x, y, lad_base + lad_h / 2.0],
                 _round_tube(lad_d, lad_wall, "z"), "梯子")
        for z in (lad_z1, lad_z2):
            _add(lad_rung, _round_size(lad_d, lad_clear, "y"),
                 [lad_x, lad_y, z],
                 _round_tube(lad_d, lad_wall, "y"), "梯子")

    if explode:
        for b in boxes:
            z = b["pos"][2]
            b["pos"][2] = z + (90.0 if z < upper_z else 0.0)
            b["pos"][1] = W / 2.0 + (b["pos"][1] - W / 2.0) * 1.18

    # 归一：按真实包络从 0 起算，避免出现负坐标
    xs, ys, zs = [], [], []
    for b in boxes:
        x, y, z = b["pos"]
        w, d, h = b["size"]
        xs += [x - w / 2.0, x + w / 2.0]
        ys += [y - d / 2.0, y + d / 2.0]
        zs += [z - h / 2.0, z + h / 2.0]
    minx, miny, minz = min(xs), min(ys), min(zs)
    for b in boxes:
        b["pos"][0] -= minx
        b["pos"][1] -= miny
        b["pos"][2] -= minz
    spec = {"W": round(max(xs) - minx, 2), "D": round(max(ys) - miny, 2),
            "H": round(max(zs) - minz, 2)}
    return {"boxes": boxes, "spec": spec,
            "products": [{"name": "上下铁架床", "parts": len(boxes), "spec": spec}],
            "notes": ["上下铁架床：立管 Ø%g / 床板横管 Ø%g / 护栏 Ø%g"
                      % (pd, sd, gd)]}


def _layout_upholstered_sofa(parts, envelope=None, explode=False, product_name="",
                             front_profile=None):
    """软体沙发：按产品外形包络 + BOM 数量摆座垫 / 靠背 / 扶手 / 框架。

    ★ 2026-11-27（用户实报「示意图和 3D 都不是沙发」）：`图片1` 的 BOM 是
      「沙发主体框架 2000×850×750 + 座垫软包 ×3 + 靠背软包 ×3 + 扶手软包 ×2」
      这类**部件级**行，不是柜体板件。旧实现 `_classify_role("座垫软包")="door"`
      → `_is_cabinet=True` → `_layout_cabinet` 把软包沿 X 排成一排，实际包络
      W=4000（BOM 确认 2100），B-Rep 闸门拒绝、回退 OpenCASCADE 后仍是一排长方体。
      这里按产品级品类先截住，用软包语义摆位；原料行（胶合板等）不建盒。
    """
    ps = [p for p in (parts or []) if p.get("size") and not p.get("_product_container")]
    if len(ps) < 3:
        return None
    env = None
    if isinstance(envelope, (list, tuple)) and len(envelope) >= 3:
        env = list(envelope[:3])
    elif isinstance(envelope, dict) and envelope.get("size"):
        env = list(envelope["size"][:3])
    if not env:
        # 无产品行包络时以 BOM 最大件兜底（不臆造图纸未标的净尺寸）
        env = [max(float(p["size"][0]) for p in ps),
               max(float(p["size"][1]) for p in ps),
               max(float(p["size"][2]) for p in ps)]
    W, D, H = [float(v) for v in env[:3]]
    if min(W, D, H) <= 0:
        return None

    def _pick(pattern):
        return [p for p in ps if pattern.search(str(p.get("name") or ""))]

    frames, seats = _pick(_SOFA_FRAME_RE), _pick(_SOFA_SEAT_RE)
    backs, arms = _pick(_SOFA_BACK_RE), _pick(_SOFA_ARM_RE)
    aprons, boards = _pick(_SOFA_APRON_RE), _pick(_SOFA_BOARD_RE)
    # 至少两类软包语义才走这里；只有框架/围板的仍是普通部件图。
    if sum(bool(g) for g in (seats, backs, arms)) < 2:
        return None

    def _dims(p):
        d = _sofa_dims(p) or p.get("size")
        a, b, c = [float(v) for v in d[:3]]
        return max(a, b), min(a, b), c

    def _first(pattern, default):
        got = _pick(pattern)
        return _dims(got[0]) if got else default

    seat_t = _first(_SOFA_SEAT_RE, (600.0, 600.0, 150.0))[2]
    back_a, _back_b, back_t = _first(_SOFA_BACK_RE, (600.0, 600.0, 100.0))
    arm_a, arm_b, arm_h = _first(_SOFA_ARM_RE, (600.0, 200.0, 500.0))
    arm_w, arm_d = min(arm_a, arm_b), max(arm_a, arm_b)
    _fa, _fb, _fc = _first(_SOFA_FRAME_RE, (W, D, H * 0.22))
    # 框架行是部件级包络（750mm 高），整块画会盖住全部软包 → 只画座面下承托体。
    frame_h = min(max(80.0, float(_fc) if _fc < H else H * 0.22), H * 0.25)
    board_t = _first(_SOFA_BOARD_RE, (W * 0.9, D * 0.6, 18.0))[2]

    # ★ 2026-11-27：没有座面支撑板这一行时不能凭空预留 18mm —— 实测座垫会
    #   悬空在框架之上 18mm（轴测图里垫子飘起来、底下透光）。
    _deck_t = board_t if boards else 0.0
    seat_top = frame_h + _deck_t + seat_t
    back_h = max(120.0, min(back_a, H - seat_top))

    # ★ 2026-11-27（用户实报「3D 跟图片不像，轮廓都没」）：形状不再由 BOM 尺寸各自
    #   猜，改由**正视剖面**统一决定 —— 靠背顶高、扶手顶高都从产品剪影读。
    #   来源优先级：真实图片轮廓（contour_valid）> 沙发品类先验阶梯剖面。
    prof_src = "sofa_prior"
    front = None
    if isinstance(front_profile, dict) and front_profile.get("points"):
        front = front_profile
        prof_src = str(front.get("source") or "image_contour")
    else:
        front = _sofa_prior_profile(W, H, seat_top, seat_top + back_h, arm_w, arm_h)
        prof_src = "sofa_prior"
    _ph = _profile_heights(front, W) if front else None
    if _ph:
        img_arm_h, img_back_total = _ph
        # 靠背总高（含座面以下）收敛到产品外形 H 内，且必须高过座面
        back_total = max(seat_top + 120.0, min(H, img_back_total))
        if prof_src != "sofa_prior":
            # 图片轮廓给出的扶手顶高优先；夹在 [座面 80%, 靠背顶] 之间防止极端值
            arm_h = max(seat_top * 0.8, min(back_total, img_arm_h))
        back_h = max(120.0, back_total - seat_top)
    inner_w = max(200.0, W - 2.0 * arm_w)
    x0 = (W - inner_w) / 2.0

    boxes = []

    def _add(p, size, pos, group, prof=None, axis=None):
        b = {
            "id": p.get("id") or "", "name": p.get("name") or "部件",
            "spec": p.get("spec") or "", "material": p.get("material") or "",
            "group": group, "color": p.get("color") or "#999999",
            "qty": max(1, min(_qty(p.get("qty")), 9)),
            "size": [float(v) for v in size], "pos": [float(v) for v in pos],
            "depth": int(p.get("depth") or 0), "ai": bool(p.get("ai")),
            "product": p.get("product") or "", "ai_src": p.get("ai_src") or "",
        }
        if isinstance(prof, dict) and prof.get("points"):
            try:
                from common.part_profile import prism_of
                pr = prism_of([float(v) for v in size], prof, axis=axis)
                if pr:
                    b["prism"] = pr
            except Exception as e:                          # noqa: BLE001
                _log.warning("软包轮廓生成失败（回退长方体）：%s: %s",
                             type(e).__name__, e, exc_info=True)
        boxes.append(b)

    if frames:
        p = frames[0]
        fw, fd, _ = _dims(p)
        _add(p, [min(fw, W), min(fd, D), frame_h],
             [W / 2.0, D / 2.0, frame_h / 2.0], "沙发框架")
    if boards:
        p = boards[0]
        bw, bd, bt = _dims(p)
        _add(p, [min(bw, W), min(bd, D), bt],
             [W / 2.0, D * 0.5, frame_h + bt / 2.0], "座面支撑板")
    if aprons:
        p = aprons[0]
        aw, at, ah = _dims(p)
        _add(p, [min(aw, W), min(at, D), min(ah, frame_h)],
             [W / 2.0, min(at, D) / 2.0, min(ah, frame_h) / 2.0], "底座围板")
    if seats:
        p = seats[0]
        sw, sd, st = _dims(p)
        n = max(1, min(_qty(p.get("qty")), 9))
        # ★ 2026-11-27：BOM 给的垫宽可能大于扶手之间的实际槽宽（实测 600 垫塞
        #   580 槽 → 三块垫互相重叠 20mm，正视出现穿模白缝）。按槽宽均分收敛。
        sw_u = min(sw, inner_w / n)
        # 座垫：俯视看得到的是「圆角方垫」——轮廓在 (X,Y)，厚度轴自动落到 st
        _sp = _upholstery_profile(sw_u, min(sd, D), 0.28, 70.0)
        for i in range(n):
            cx = x0 + inner_w * (i + 0.5) / n
            _add(p, [sw_u, sd, st], [cx, D * 0.38, frame_h + _deck_t + st / 2.0],
                 "座垫软包", prof=_sp)
    if backs:
        p = backs[0]
        bw, _bd, bt = _dims(p)
        n = max(1, min(_qty(p.get("qty")), 9))
        bw_u = min(bw, inner_w / n)
        # 靠背：正视看得到的是「圆角鼓包」——轮廓在 (X,Z)，厚度轴自动落到 bt
        _bp = _upholstery_profile(bw_u, back_h, 0.12, 80.0)
        for i in range(n):
            cx = x0 + inner_w * (i + 0.5) / n
            _add(p, [bw_u, bt, back_h], [cx, D - bt / 2.0, seat_top + back_h / 2.0],
                 "靠背软包", prof=_bp)
    if arms:
        p = arms[0]
        aH = min(arm_h, H)
        aD = min(arm_d, D)
        # 扶手：正视剖面（竖直板 + 顶部倒圆），沿进深 Y 拉伸。
        # 必须显式 axis=1 —— 扶手最小边是宽度 180，自动选轴会把剖面翻到侧面去。
        _ap = _arm_front_profile(arm_w, aH)
        for cx in (arm_w / 2.0, W - arm_w / 2.0):
            _add(p, [arm_w, aD, aH], [cx, D / 2.0, aH / 2.0],
                 "扶手软包", prof=_ap, axis=1)

    if explode:
        for b in boxes:
            b["pos"][0] = W / 2.0 + (b["pos"][0] - W / 2.0) * 1.08
            b["pos"][1] = D / 2.0 + (b["pos"][1] - D / 2.0) * 1.08
            b["pos"][2] *= 1.06

    xs, ys, zs = [], [], []
    for b in boxes:
        x, yv, z = b["pos"]
        w, d, h = b["size"]
        xs += [x - w / 2.0, x + w / 2.0]
        ys += [yv - d / 2.0, yv + d / 2.0]
        zs += [z - h / 2.0, z + h / 2.0]
    minx, miny, minz = min(xs), min(ys), min(zs)
    for b in boxes:
        b["pos"][0] -= minx
        b["pos"][1] -= miny
        b["pos"][2] -= minz
    spec = {"W": max(xs) - minx, "D": max(ys) - miny, "H": max(zs) - minz}
    label = str(product_name or "").strip() or "软体沙发"
    _shape_src = ("真实图片轮廓" if prof_src == "image_contour"
                  else "沙发品类先验剖面")
    return {"boxes": boxes, "spec": spec,
            "products": [{"name": label, "parts": len(boxes), "spec": spec}],
            # ★ 2026-11-27：剖面随布局一起返回 —— build 会写进 meta，换视角重排时
            #   直接复用同一剖面，保证 iso / threeview 的 3D 造型完全一致。
            "front_profile": front,
            "profile_source": prof_src,
            "notes": ["产品级品类判为沙发：座垫/靠背/扶手按 BOM 数量与产品外形包络摆位",
                      "正视轮廓来源：%s（扶手 L 形剖面 / 软包圆角，沿进深拉伸）" % _shape_src,
                      "靠背高度收敛到产品外形内；原料行（胶合板等）不建盒，仍在 BOM 明细"]}


# ── 布局：顶开收纳柜（翻转盖板 + 正立面软包靠背）──────────────────────
_LID_RE = re.compile(r"(翻转门|翻门|上翻门|揭盖|顶盖板)", re.I)
_SIDE_RE = re.compile(r"(侧板|旁板|侧帮)", re.I)
_DIV_RE = re.compile(r"(立板|隔板|竖板)", re.I)
_BACK_RE = re.compile(r"(背板|后背板)", re.I)


def _raw_lwt(p):
    """BOM 原始三围 [长, 宽/深, 厚]（mm）。缺项返回 None。

    柜体/面板规格的口径稳定为「长*宽*厚」（侧板=高*深*厚）；归一后的
    size 会被朝向启发式改写（翻转门会被立起来），这里只认原始口径。
    """
    vals = [_num(x) for x in list(p.get("raw") or [])[:3]]
    if len(vals) < 3 or any(v is None or v <= 0 for v in vals):
        return None
    return vals


def _lid_doors(parts):
    """顶开柜的翻转门（盖板）：qty≥2，且 BOM 里至少有一块 ≥800 的长板。"""
    doors = [p for p in parts if _raw_lwt(p) and _LID_RE.search(p.get("name") or "")]
    if not doors or sum(_qty(p.get("qty")) for p in doors) < 2:
        return None
    if not any(max(_raw_lwt(p)[:2]) >= 800 for p in parts if _raw_lwt(p)):
        return None
    return doors


def _lid_base_hint(struct_items):
    """图纸里底座/踢脚的高度（VLM 读图给的 z 尺寸），没有就 0。"""
    h = 0.0
    for it in (struct_items or []):
        if not re.search(r"(踢脚|底座|脚|腿)", it.get("name") or ""):
            continue
        sz = it.get("size") or []
        if len(sz) >= 3 and _num(sz[2]):
            h = max(h, float(sz[2]))
    return h


def _layout_lidbox(parts, base_h=0.0, explode=False):
    """顶开收纳柜：柜体（侧板/顶底板/背板/隔板）+ 顶部翻转盖板 + 正立面软包。

    用品类事实摆位，不再让 VLM 猜：
      · 翻转门是「盖板」→ 只在柜顶沿进深平铺，绝不立起来当门；
      · 软包/靠背 → 正面竖向分格，高度 = 总高 − 底座高 − 顶板厚；
      · 侧板高 = 总高，顶/底板长 = 内宽，底座以下留空（内收）。
    识别不出返回 None（交给其他布局）。
    """
    ps = [p for p in parts if p.get("size")]
    doors = _lid_doors(ps)
    if not doors:
        return None
    side = next((p for p in ps if _SIDE_RE.search(p.get("name") or "") and _raw_lwt(p)), None)
    if not side:
        return None
    sh, sd, st = _raw_lwt(side)
    t = st
    W, D, H = 0.0, sd, sh
    boards = [p for p in ps if _raw_lwt(p) and _PANEL_RE.search(p.get("name") or "")
              and not _SOFT_RE.search(p.get("name") or "")
              and not _LID_RE.search(p.get("name") or "")]
    if boards:
        W = max(_raw_lwt(p)[0] for p in boards) + 2 * t
    if not W:
        wid = [max(_raw_lwt(p)[:2]) for p in ps if _raw_lwt(p)]
        W = max(wid) if wid else 0.0
    if W <= 0:
        return None
    back = next((p for p in ps if _raw_lwt(p) and _BACK_RE.search(p.get("name") or "")), None)
    divs = [p for p in ps if _raw_lwt(p) and _DIV_RE.search(p.get("name") or "")]
    has_soft = any(_SOFT_RE.search(p.get("name") or "") for p in ps)
    bn, bt = (_raw_lwt(back)[0], _raw_lwt(back)[2]) if back else (W - 2 * t, 5.0)
    if not base_h:
        # 没读到图纸底座高度时，用盖板进深近似下沿内收高度（两者在图纸上同级）
        base_h = max(_raw_lwt(p)[1] for p in doors if _raw_lwt(p))
    base_h = max(0.0, min(float(base_h or 0.0), 0.45 * H))
    wi = W - 2 * t
    boxes = []

    def _add(name, spec, size, pos, color, qty=1, group="柜体", ai=False, ai_src=""):
        boxes.append({
            "id": "", "name": name, "spec": spec, "material": "", "group": group,
            "color": color or "#b9c4cf", "qty": qty,
            "size": [float(v) for v in size], "pos": [float(v) for v in pos],
            "depth": 0, "ai": ai, "product": "", "ai_src": ai_src,
        })

    # 侧板（通高）+ 顶/底板（内宽）
    for x in (t / 2.0, W - t / 2.0):
        _add(side["name"], side.get("spec") or "", [t, D, H], [x, D / 2.0, H / 2.0],
             side.get("color"), _qty(side.get("qty")))
    if boards:
        nb = sum(_qty(p.get("qty")) for p in boards)
        if nb >= 2:
            _add(boards[-1]["name"], boards[-1].get("spec") or "", [wi, D, t],
                 [W / 2.0, D / 2.0, t / 2.0], boards[-1].get("color"), 1)
        _add(boards[0]["name"], boards[0].get("spec") or "", [wi, D, t],
             [W / 2.0, D / 2.0, H - 1.5 * t], boards[0].get("color"), 1)
    # 背板贴后（高度按 BOM，超内高就截到内高）
    if back:
        bh = min(_raw_lwt(back)[1], H - 2 * t)
        _add(back["name"], back.get("spec") or "", [min(bn, wi), bt, bh],
             [W / 2.0, D - bt / 2.0, t + bh / 2.0], back.get("color"))
    # 竖向隔板：均分柜内（数量按 BOM）
    gap = 6.0
    n_div = sum(_qty(p.get("qty")) for p in divs) if divs else 0
    for k in range(1, n_div + 1):
        p = divs[0]
        dh = min(_raw_lwt(p)[0], H - 2 * t)
        _add(p["name"], p.get("spec") or "", [t, D - bt, dh],
             [t + wi * k / (n_div + 1.0), (D - bt) / 2.0, t + dh / 2.0],
             p.get("color"), 1, "柜体")
    # 顶部翻转盖板：沿进深平铺、按件宽并排（不立起来）
    n_lid = sum(_qty(p.get("qty")) for p in doors)
    lw = [max(2.0, _raw_lwt(p)[0]) for p in doors for _ in range(_qty(p.get("qty")))]
    lw = lw[:n_lid]
    total = sum(lw) + gap * (n_lid - 1)
    if total > wi and total > 0:
        lw = [w * (wi - gap * (n_lid - 1)) / sum(lw) for w in lw]
        total = wi
    x = (W - total) / 2.0
    for i, w in enumerate(lw):
        p = doors[i] if i < len(doors) else doors[-1]
        d = min(_raw_lwt(p)[1], D)
        th = _raw_lwt(p)[2]
        _add(p["name"], p.get("spec") or "", [w, d, th],
             [x + w / 2.0, d / 2.0, H - th / 2.0], p.get("color"), 1,
             "翻转盖板", bool(p.get("ai")))
        if explode:
            boxes[-1]["pos"][2] += 90.0
        x += w + gap
    # 正立面软包：按盖板件数分格；高度取图纸推定（总高 − 底座 − 顶板）
    if has_soft:
        n = max(1, min(n_lid, 6))
        fw = (wi - gap * (n - 1)) / n
        fh = max(2 * t, H - base_h - t)
        fth = t
        soft_color = next((p.get("color") for p in ps
                           if _SOFT_RE.search(p.get("name") or "") and p.get("color")),
                          "#9caf88")
        for i in range(n):
            _add("软包靠背", "按图推定", [fw, fth, fh],
                 [t + i * (fw + gap) + fw / 2.0, fth / 2.0, base_h + fh / 2.0],
                 soft_color, 1, "软包", ai_src="draw")
            if explode:
                boxes[-1]["pos"][1] -= 130.0
    # 爆炸：背板后退、隔板抬升，侧板/顶底板不动
    if explode:
        for b in boxes:
            if _BACK_RE.search(b["name"] or ""):
                b["pos"][1] += 60.0
            elif _DIV_RE.search(b["name"] or ""):
                b["pos"][2] += 40.0
    xs, ys, zs = [], [], []
    for b in boxes:
        x, y, z = b["pos"]
        bw, bd, bh = b["size"]
        xs += [x - bw / 2.0, x + bw / 2.0]
        ys += [y - bd / 2.0, y + bd / 2.0]
        zs += [z - bh / 2.0, z + bh / 2.0]
    minx, miny, minz = min(xs), min(ys), min(zs)
    for b in boxes:
        b["pos"][0] -= minx
        b["pos"][1] -= miny
        b["pos"][2] -= minz
    spec = {"W": max(xs) - minx, "D": max(ys) - miny, "H": max(zs) - minz}
    return {"boxes": boxes, "spec": spec,
            "products": [{"name": "顶开收纳柜", "parts": len(boxes), "spec": spec}]}


# ------------------------------------------------------------------
# 门类立面布局（2026-10-26 无锡26040271 混油门单实测新增）
# ------------------------------------------------------------------
# 实测问题：门单 BOM（门扇 + 竖套/横套 + 套线/门档）走进 _layout_cabinet 被按
# 「柜体板件角色」建盒 → 画出来是一个柜子，不是单开门。门类几何是确定的：
# 门框（左右竖套立柱 + 顶横套过梁）U 形包住洞口，门扇竖立嵌在洞口内，
# 套线再包在门框外圈——完全由 BOM 规格决定，不需要 VLM 猜。
_DOOR_LEAF_RE = re.compile(r"(门扇)")
_DOOR_V_RE = re.compile(r"(竖套|门梃|边梃|立梃)")
_DOOR_H_RE = re.compile(r"(横套|门头|上框|顶套)")
_DOOR_TRIM_RE = re.compile(r"(套线|线条|收口|压条)")
_DOOR_STOP_RE = re.compile(r"(门档|门挡|止口条)")
_DOOR_FRAME_ANY_RE = re.compile(
    r"(竖套|横套|门套|套板|门框|套线|线条|门档|门挡|门梃|收口)")


def _door_assemblies(parts):
    """门类判定：按 product 分组，组内有门扇 + ≥2 个门框件 → 门洞装配。垭口组
    （只有框没有扇）也返回（leafs=[]），布局时画成空洞口。返回装配列表或 []。
    ★ 2026-10-28：门扇按**名字**认即可（尺寸可在布局期兜底）—— 实测门单门扇 spec 只有
      2 维（1150x2435，缺厚度）→ size=None → 旧逻辑 `if not size: continue` 把门扇整体
      滤掉 → 找不到扇 → 门洞=0 → _layout_door 不触发，示意图走 fallback 不成门形。"""
    groups = {}
    prod_names = {}                       # 图号 → 该组所有行名（含无尺寸的产品名行）
    for p in (parts or []):
        n = p.get("name") or ""
        prod = str(p.get("product") or "").strip() or "门"
        prod_names.setdefault(prod, []).append(n)
        if not p.get("size") and not _DOOR_LEAF_RE.search(n):
            continue                      # 无尺寸且非门扇 → 跳过；门扇靠名字保留
        groups.setdefault(prod, []).append(p)
    out = []
    for prod, ps in groups.items():
        leafs = [p for p in ps if _DOOR_LEAF_RE.search(p.get("name") or "")]
        frames = [p for p in ps if p.get("size") and _DOOR_FRAME_ANY_RE.search(p.get("name") or "")]
        if leafs and len(frames) >= 2:
            out.append({"product": prod, "leafs": leafs, "frames": frames})
        elif not leafs and len(frames) >= 2:
            # ★ 2026-10-29（无锡26040271-04 双面垭口）：无门扇 + 有 ≥2 框件 = 典型垭口
            #   结构（只有 U 形框，没有扇）。不再依赖产品名里的「垭口」关键词 ——
            #   cad_recognize 的图框几何补强 parts 里只写产品前缀（26040271-04），
            #   部件行名也只是"门套竖板/门套横板"，根本看不到"垭口"字样。
            #   靠结构判定更稳：只有框（门套/套板/套线/竖套/横套/收口…）没有扇 → 垭口。
            _extra = [p for p in ps if p not in frames
                      and re.search(r"(顶板|横板|上板|帽头)", p.get("name") or "")]
            frames = frames + _extra
            if len(frames) >= 2:
                out.append({"product": prod, "leafs": [], "frames": frames})
    return out


def _door_split_frames(frames, ref_h=None, ref_w=None):
    """门框件分类：竖套/横套/套线/门档。名称优先；名称认不出朝向时按几何兜底：
    长度 ≈ 门框高（±20%）→ 竖套；长度 ≈ 洞口宽（±25%）→ 横套；
    仍分不出时细长件（长 ≥1.6×次边）默认竖套。ref_h/ref_w 由门扇给出。"""
    vs, hs, trims, stops = [], [], [], []
    # 组内最长杆基准（无扇组没有 ref_h）：垭口顶板(1150) 明显短于 套板(2435)
    # → 归横件过梁；无此基准时 1150≥1.6×135 会被误判成第二根竖套。
    _maxL = 0.0
    for p in frames:
        sz = sorted([float(v) for v in p["size"][:3]], reverse=True)
        _maxL = max(_maxL, sz[0])
    for p in frames:
        n = p.get("name") or ""
        sz = sorted([float(v) for v in p["size"][:3]], reverse=True)
        if _DOOR_TRIM_RE.search(n):
            trims.append(p)
        elif _DOOR_STOP_RE.search(n):
            stops.append(p)
        elif _DOOR_H_RE.search(n):
            hs.append(p)
        elif _DOOR_V_RE.search(n):
            vs.append(p)
        else:
            L = sz[0]
            if ref_h and abs(L - ref_h) <= 0.20 * ref_h:
                vs.append(p)
            elif ref_w and abs(L - ref_w) <= 0.25 * ref_w:
                hs.append(p)
            elif L >= 1.6 * sz[1] and L >= 0.70 * _maxL:
                vs.append(p)
            else:
                hs.append(p)
    return vs, hs, trims, stops


def _door_box(p, x, y, z, size=None, color=None):
    b = _box_of(p, x, y, z, size=size)
    if color:
        b["color"] = color
    b.setdefault("group", "门")
    return b


def _layout_door(parts, explode=False, src=None):
    """门类立面：每个门洞一组——门框（竖套×2 立柱 + 横套过梁）+ 门扇嵌中 +
    门档贴内缘 + 套线外包；多门洞沿 x 并排。全几何由 BOM 规格决定。

    src：源图（.dwg/.dxf）路径，用于抽取门扇真实轮廓（含 bulge 弧）→ 复刻门的弧度。
    """
    asm_list = _door_assemblies(parts)
    if not asm_list:
        return None
    # 门扇真实轮廓（一次抽取，整张图复用）
    leaf_outline_cache = {}
    def _outline_for(lw, lh):
        if lw <= 0 or lh <= 0 or not src:
            return None
        key = (round(lw), round(lh))
        if key not in leaf_outline_cache:
            leaf_outline_cache[key] = _leaf_outline(src, lw, lh)
        return leaf_outline_cache[key]
    boxes = []
    products = []
    x_cursor = 0.0
    for asm in asm_list:
        leafs, frames = asm["leafs"], asm["frames"]

        def _bar(p):
            sz = sorted([float(v) for v in p["size"][:3]], reverse=True)
            return {"p": p, "L": sz[0], "W": sz[1], "T": sz[2]}  # 长/截面宽/厚

        # 门扇：取面积最大的一块 → [高, 宽, 厚]
        # ★ 2026-10-28：门扇 size 可能缺（spec 只 2 维、无厚度）→ 从 spec/spec_translated
        #   兜底取高宽，厚度缺则 0（下方 `if not lh` 用洞口-横套 兜底高，lt 用竖套厚）。
        def _leaf_dims(q):
            sz = q.get("size")
            if sz and len(sz) >= 2 and all(float(v) > 0 for v in sz[:2]):
                v = [float(x) for x in list(sz)[:3]] + [0.0] * 3
                return sorted(v[:3], reverse=True)          # [长, 宽, 厚]
            for key in ("spec_translated", "spec"):
                m = re.search(r"(\d+(?:\.\d+)?)\s*[×xX*]\s*(\d+(?:\.\d+)?)",
                              str(q.get(key) or ""))
                if m:
                    a, b = float(m.group(1)), float(m.group(2))
                    if a > 0 and b > 0:
                        return sorted([a, b, 0.0], reverse=True)
            return [0.0, 0.0, 0.0]
        leaf = None
        if leafs:
            leaf = max(leafs, key=lambda q: (lambda d: d[0] * d[1])(_leaf_dims(q)))
            lsz = _leaf_dims(leaf)
            lh, lw, lt = lsz[0], lsz[1], lsz[2]
        else:
            lh, lw, lt = 0.0, 0.0, 0.0
        vs, hs, trims, stops = _door_split_frames(frames, ref_h=lh or None,
                                                  ref_w=lw or None)
        v_bars = [_bar(p) for p in vs]
        h_bars = [_bar(p) for p in hs]
        jamb = max(v_bars, key=lambda b: b["L"]) if v_bars else None
        # 洞口几何：门扇优先，垭口（无扇）退回竖套长度
        open_h = jamb["L"] if jamb else (lh or 2100.0)
        open_w = (lw + 16.0) if lw else (
            (h_bars[0]["L"] - 2.0 * (jamb["W"] if jamb else 40.0))
            if h_bars else 800.0)
        jw = jamb["W"] if jamb else 40.0     # 竖套截面宽（洞口向）
        jt = jamb["T"] if jamb else 30.0     # 竖套厚（进深向）
        hh = h_bars[0]["W"] if h_bars else min(140.0, max(40.0, jw))  # 横套高
        ht = h_bars[0]["T"] if h_bars else jt                        # 横套厚
        if not lh:
            lh = open_h - hh                 # 垭口：扇区高度 = 框高 − 横套
            lt = jt
        # ★ 2026-10-28：门扇 spec 只有 2 维时厚度为 0 → makeBox(w,0,h) 直接抛
        #   "width of box too small"（建实体失败 → 整图降级轻量几何）。
        #   厚度来源优先级：门扇自身 > 竖套厚 > 横套厚 > 40mm（常规门扇厚）。
        #   这是**同装配内相邻件推导**，不是凭空猜料；在 box 上标注来源供界面说明。
        _lt_src = "门扇规格"
        if lt <= 0:
            for _cand, _tag in ((jt, "门套竖板厚"), (ht, "门套横板厚")):
                if _cand and _cand > 0:
                    lt, _lt_src = float(_cand), _tag
                    break
            else:
                lt, _lt_src = 40.0, "常规门扇厚(推定)"
        D = max(jt, ht, lt, 25.0)
        cy = D / 2.0
        cx = x_cursor + open_w / 2.0 + jw    # 本门洞中轴（洞口中心）
        # 门扇：嵌洞口内
        if leafs:
            _lb = _door_box(leaf, cx, cy, lh / 2.0,
                            size=[lw, lt, lh], color="#c9a877")
            _lb["outline"] = _outline_polygon(_outline_for(lw, lh), lw, lh)
            if _lt_src != "门扇规格":
                _lb["thick_note"] = "厚度 %g mm 按%s推定" % (lt, _lt_src)
            boxes.append(_lb)
        # 竖套 ×2：洞口两侧立柱（全高，含与横套搭接段）。
        # BOM 惯例一行 qty=2 → 同一部件左右各摆一根。
        v_place = list(v_bars[:2])
        if len(v_place) == 1 and int(v_place[0]["p"].get("qty") or 1) >= 2:
            v_place = [v_place[0], v_place[0]]
        for k, b in enumerate(v_place):
            xx = cx + (-open_w / 2.0 - jw / 2.0 if k == 0 else open_w / 2.0 + jw / 2.0)
            boxes.append(_door_box(b["p"], xx, cy, open_h / 2.0,
                                   size=[jw, max(jt, 15.0), open_h],
                                   color="#8fa3b8"))
        # 横套：门顶过梁（多余横套不重复画）
        boxes.append(_door_box((h_bars[0]["p"] if h_bars else
                                (v_bars[0]["p"] if v_bars else frames[0])),
                               cx, cy, open_h + hh / 2.0,
                               size=[open_w + 2.0 * jw, max(ht, 15.0), hh],
                               color="#8fa3b8"))
        # 门档 ×2：贴洞口内缘
        for k, b in enumerate([_bar(stops[0])] * min(2, len(stops)) if stops else []):
            t = max(15.0, b["T"])
            xx = cx + (-open_w / 2.0 + t / 2.0 if k == 0 else open_w / 2.0 - t / 2.0)
            boxes.append(_door_box(b["p"], xx, cy, lh / 2.0,
                                   size=[t, max(b["T"], 12.0), lh],
                                   color="#b7c2cd"))
        # 套线：包在门框外圈（左右竖线 + 可选顶横线）；一行 qty=2 → 左右各一根
        t_bars = [_bar(p) for p in trims]
        v_t = [b for b in t_bars if b["L"] >= open_h * 0.7]
        h_t = [b for b in t_bars if b not in v_t]
        if len(v_t) == 1 and int(v_t[0]["p"].get("qty") or 1) >= 2:
            v_t = [v_t[0], v_t[0]]
        for k, b in enumerate(v_t[:2]):
            t = max(8.0, b["W"])
            xx = cx + (-open_w / 2.0 - jw - t / 2.0 if k == 0
                       else open_w / 2.0 + jw + t / 2.0)
            boxes.append(_door_box(b["p"], xx, cy, (open_h + hh) / 2.0,
                                   size=[t, max(b["T"], 8.0), open_h + hh],
                                   color="#a8b2bd"))
        for b in h_t[:1]:
            t = max(8.0, b["W"])
            boxes.append(_door_box(b["p"], cx, cy, open_h + hh + t / 2.0,
                                   size=[open_w + 2.0 * jw + 2.0 * t,
                                         max(b["T"], 8.0), t],
                                   color="#a8b2bd"))
        # 加固板等非框件：贴在门扇背后（薄层），不占立面视觉主体
        _frame_ids = {id(p) for p in vs + hs + trims + stops}
        for p in frames:
            if id(p) in _frame_ids:
                continue
            sz = sorted([float(v) for v in p["size"][:3]], reverse=True)
            if max(sz) > max(lh, open_h):
                continue                          # 异常大件不画，防毁图
            boxes.append(_door_box(p, cx, cy + lt / 2.0 + sz[2] / 2.0 + 2.0,
                                   min(sz[0], lh) / 2.0,
                                   size=[min(sz[1], lw * 0.6 or 300.0),
                                         sz[2], min(sz[0], lh)],
                                   color="#d0d6dd"))
        products.append({"name": asm["product"] or "门洞",
                         "parts": len(leafs) + len(frames),
                         "spec": {"W": open_w + 2.0 * jw, "D": D, "H": open_h + hh}})
        x_cursor += (open_w + 2.0 * jw) + 400.0   # 洞口间距
    if not boxes:
        return None
    if explode:
        for b in boxes:
            b["pos"][0] *= 1.25
    # 平移到原点（沿用既有口径）
    xs, ys, zs = [], [], []
    for b in boxes:
        x, y, z = b["pos"]
        bw, bd, bh = b["size"]
        xs += [x - bw / 2.0, x + bw / 2.0]
        ys += [y - bd / 2.0, y + bd / 2.0]
        zs += [z - bh / 2.0, z + bh / 2.0]
    minx, miny, minz = min(xs), min(ys), min(zs)
    for b in boxes:
        b["pos"][0] -= minx
        b["pos"][1] -= miny
        b["pos"][2] -= minz
    spec = {"W": max(xs) - minx, "D": max(ys) - miny, "H": max(zs) - minz}
    return {"boxes": boxes, "spec": spec, "products": products}


def _layout_hybrid(struct_items, bom_parts, explode=False):
    """图纸结构（VLM 拆的腿/望板/横档/面板）为主 + BOM 软包层叠在最上面。

    用于「BOM 有明细但结构不全（档料/面板缺尺寸或标估计）」的场合：
    结构以总装图为准，软包以 BOM 为准，两者都不臆造。
    """
    lay = _struct_layout(struct_items, explode=explode)
    boxes, spec = lay["boxes"], lay["spec"]
    has_panel = any(_PANEL_RE.search(b["name"] or "") for b in boxes)
    has_soft = any(_SOFT_RE.search(b["name"] or "") for b in boxes)
    softs = [] if has_soft else [
        p for p in bom_parts if p.get("size") and _SOFT_RE.search(p["name"] or "")
        and not _PANEL_RE.search(p["name"] or "")]
    if has_panel:
        softs = [p for p in softs if not _PANEL_RE.search(p["name"] or "")]
    z = spec["H"] + (40.0 if explode else 0.0)
    for i, p in enumerate(sorted(softs, key=lambda q: -q["size"][0] * q["size"][1])):
        w, d, h = [float(v) for v in p["size"][:3]]
        boxes.append({
            "id": "BOM-%02d" % (i + 1), "name": p["name"], "spec": p.get("spec") or "",
            "material": p.get("material") or "", "group": "BOM 软包",
            "color": p.get("color") or _PALETTE[i % len(_PALETTE)],
            "qty": p.get("qty") or 1, "size": [w, d, h],
            "pos": [spec["W"] / 2.0, spec["D"] / 2.0, z + h / 2.0],
            "depth": 0, "ai": False, "product": "", "ai_src": "",
        })
        z += h
    xs, ys, zs = [], [], []
    for b in boxes:
        x, y, zz = b["pos"]
        bw, bd, bh = b["size"]
        xs += [x - bw / 2.0, x + bw / 2.0]
        ys += [y - bd / 2.0, y + bd / 2.0]
        zs += [zz - bh / 2.0, zz + bh / 2.0]
    minx, miny, minz = min(xs), min(ys), min(zs)
    for b in boxes:
        b["pos"][0] -= minx
        b["pos"][1] -= miny
        b["pos"][2] -= minz
    spec = {"W": max(xs) - minx, "D": max(ys) - miny, "H": max(zs) - minz}
    names = [b["name"] for b in boxes]
    return {"boxes": boxes, "spec": spec,
            "products": [{"name": "总装（结构 + 软包）", "parts": len(boxes),
                          "spec": spec, "names": names}]}


def _needs_structure(parts):
    """BOM 是否「结构信息不足」，需要 AI 读总装图补结构。

    · 只有整体外形（≤2 件可建模）→ 必然要读图；
    · 小批量 BOM（≤12 件）且规格带「估/约」→ 档料/面板尺寸不可靠，也读图；
    · 明细齐全的大 BOM 不读图（保持 BOM 驱动，避免覆盖既有逻辑）。
    """
    n = sum(1 for p in parts if p.get("size"))
    if n <= 2:
        return True
    if n > 12:
        return False
    return any(("估" in (p.get("spec") or "")) or ("约" in (p.get("spec") or ""))
               for p in parts)


# ── 布局：按装配深度分层，层内货架排布（确定性）────────────────────
def _shelf(items, hgap):
    """一层内的货架排布：返回 [(item, cx, cy)]，宽超过目标宽换行。"""
    area = sum(max(1.0, p["size"][0]) * max(1.0, p["size"][1]) for p in items)
    row_max = max([max((p["size"][0] for p in items), default=1.0),
                   math.sqrt(area) * 1.35])
    rows, cur, x = [], [], 0.0
    for p in items:
        w = p["size"][0]
        if cur and x + w > row_max:
            rows.append(cur)
            cur, x = [], 0.0
        cur.append(p)
        x += w + hgap
    if cur:
        rows.append(cur)
    out, y = [], 0.0
    for row in rows:
        row_d = max(p["size"][1] for p in row)
        row_w = sum(p["size"][0] for p in row) + hgap * (len(row) - 1)
        x = -row_w / 2.0
        for p in row:
            out.append((p, x + p["size"][0] / 2.0, y + row_d / 2.0))
            x += p["size"][0] + hgap
        y += row_d + hgap
    return out, (y - hgap if rows else 0.0)


def _box_of(p, x, y, z, size=None):
    sz = size if size else p["size"]
    b = {
        "id": p["id"], "name": p["name"], "spec": p.get("spec") or "",
        "spec_translated": p.get("spec_translated") or "",
        "material": p.get("material") or "", "group": p.get("group") or "",
        "color": p.get("color") or "#999999", "qty": p.get("qty") or 1,
        "size": [float(v) for v in sz],
        "pos": [float(x), float(y), float(z)],
        "depth": int(p.get("depth") or 0), "ai": bool(p.get("ai")),
        "product": p.get("product") or "",
        "product_name": p.get("product_name") or "",
    }
    for _k in ("schematic", "dims_note", "qty_basis", "symmetry"):
        if p.get(_k):
            b[_k] = p[_k]
    if p.get("thick_note"):
        b["thick_note"] = p["thick_note"]
    # ★ 2026-10-30（异形件）：带真实轮廓的板件 → 拉伸参数（STEP/STL/GLB 共用）。
    #   轮廓不可信/尺寸异常 → 不加 prism，OpenCASCADE 与 GLB 都按长方体建（老行为）。
    _prof = p.get("profile")
    _axis = p.get("profile_axis")
    _is_pull = (p.get("schematic") and "拉手" in str(p.get("name") or "")
                and len(sz) >= 3)
    if _is_pull:
        # ★ 2026-11-29（用户实报「拉手形状都不像」）：拉手不再用实心方块，
        #   改用侧视 U 形截面（面内 Y-Z、沿 X 拉伸），见 `_pull_handle_profile`。
        _prof = _pull_handle_profile(float(sz[1]), float(sz[2]))
        _axis = 0
        if _prof:
            b["color"] = "#4B5563"       # 深石墨金属色，和板件拉开
    if not (isinstance(_prof, dict) and _prof.get("points")) and p.get("_round"):
        # 规则前圆弧：按布局后轴序现场生成轮廓（见 _round_profile_for_sz）。
        _prof = _round_profile_for_sz(p["_round"], sz)
        _axis = p.get("profile_axis")
    if isinstance(_prof, dict) and _prof.get("points"):
        try:
            from common.part_profile import prism_of
            # profile_axis：软包件/拉手显式锁定拉伸轴；不填则沿用
            # 「最小维度 = 厚度轴」的老口径。
            pr = prism_of(sz, _prof, axis=_axis)
            if pr:
                b["prism"] = pr
                b["_profile_kind"] = "pull_handle_u" if _is_pull else "part_profile"
        except Exception as e:                                # noqa: BLE001
            _log.warning("轮廓拉伸参数生成失败（回退长方体）：%s: %s",
                         type(e).__name__, e, exc_info=True)
    return b


def _clamped_pair(parts):
    """识别「双立板夹持」结构：≥2 块同高的细高长条板。

    总装图（如双板立柱-双边）的典型形态：两片 985×91×10 立柱板竖直对夹，
    中间塞连接板/前后夹板/垫片/套筒。按这个结构摆放才像图，而不是货架式平铺。
    返回 (plates, rest, H) 或 None（识别不出就交给通用分层布局）。
    """
    ups = []
    for p in parts:
        sz = p.get("size") or []
        if len(sz) < 3 or p.get("orient") != "upright":
            continue
        w, t, h = [float(v) for v in sz[:3]]
        if h >= 3.0 * max(w, 1e-6) and t <= 0.75 * w:
            ups.append(p)
    if len(ups) < 2:
        return None
    h0 = max(p["size"][2] for p in ups)
    cand = [p for p in ups if abs(p["size"][2] - h0) <= 0.06 * h0]
    if len(cand) < 2:
        return None
    cand.sort(key=lambda p: (-p["size"][2], -p["size"][0], p["name"], p["id"]))
    plates = cand[:2]
    keep = {id(p) for p in plates}
    rest = [p for p in parts if id(p) not in keep and p.get("size")]
    return plates, rest, h0


def _layout_clamped(parts, explode):
    """双立板夹持布局：外两片竖板对夹，内层板贴缝层叠，小件落在上部夹持区。"""
    got = _clamped_pair(parts)
    if not got:
        return None
    plates, rest, H = got
    tmax = max(p["size"][1] for p in plates)
    # 夹缝 ≈ 板厚 2.5 倍（10 厚 → 25，接近图纸 (26)）；爆炸视图对半拉开
    gap = max(20.0, min(120.0, tmax * 2.5)) * (2.0 if explode else 1.0)
    boxes = []
    for i, p in enumerate(sorted(plates, key=lambda q: (q["name"], q["id"]))):
        y = (-1 if i == 0 else 1) * (gap / 2.0 + p["size"][1] / 2.0)
        boxes.append(_box_of(p, 0.0, y, p["size"][2] / 2.0))

    inner = [p for p in rest if p["orient"] == "upright" and p["size"][2] >= 0.45 * H]
    inner.sort(key=lambda p: (-p["size"][2], p["name"], p["id"]))
    n = len(inner)
    for j, p in enumerate(inner):
        # 在夹缝内按 Y 均匀分层；宽度/高度取真实值，Z 从底齐平（与图纸立柱同高起步）
        yy = 0.0 if n == 1 else (j - (n - 1) / 2.0) * (gap / max(2.0, n - 1)) * 0.55
        boxes.append(_box_of(p, 0.0, yy, p["size"][2] / 2.0))
    inner_ids = {id(p) for p in inner}

    small = [p for p in rest if id(p) not in inner_ids]
    small.sort(key=lambda p: (-p["size"][2], -p["size"][0], p["name"], p["id"]))
    for k, p in enumerate(small):
        w, d, h = [float(v) for v in p["size"][:3]]
        if p.get("orient") == "rod":
            # 棒料横穿夹缝：长度放到 Y 向（取不超过夹缝的值，保证仍在两板之间）
            ln, sec = max(w, d, h), min(w, d, h)
            w = h = sec
            d = min(ln, max(gap, sec))
        z = min(H - h / 2.0, H * (0.86 - 0.05 * (k // 2)))
        z = max(h / 2.0, z)
        yy = (gap * 0.3) * (1 if k % 2 == 0 else -1) if explode else 0.0
        xx = (w * 0.6) * ((k // 2) % 3 - 1)
        boxes.append(_box_of(p, xx, yy, z, size=[w, d, h]))

    xs = [b["pos"][0] + s * b["size"][0] / 2.0 for b in boxes for s in (-1, 1)]
    ys = [b["pos"][1] + s * b["size"][1] / 2.0 for b in boxes for s in (-1, 1)]
    zs = [b["pos"][2] + s * b["size"][2] / 2.0 for b in boxes for s in (-1, 1)]
    return boxes, max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs)


def _layout_product(parts, explode):
    """单个产品：优先「双立板夹持」装配布局，否则 depth 分层货架排布。
    返回 (boxes, W, D, H)。"""
    clamped = _layout_clamped(parts, explode)
    if clamped:
        return clamped
    layers = {}
    for p in parts:
        layers.setdefault(int(p.get("depth") or 0), []).append(p)
    vgap = 120.0 if explode else 16.0
    hgap = 70.0 if explode else 10.0
    groups, z = [], 0.0
    max_half_w = max_d = 0.0
    for depth in sorted(layers):
        items = sorted(layers[depth],
                       key=lambda p: (-(p["size"][0] * p["size"][1]), p["name"], p["id"]))
        placed, layer_d = _shelf(items, hgap)
        layer_w = 0.0
        for p, cx, cy in placed:
            layer_w = max(layer_w, abs(cx) + p["size"][0] / 2.0)
        layer_h = max((p["size"][2] for p in items), default=0.0)
        boxes = []
        for p, cx, cy in placed:
            boxes.append({
                "id": p["id"], "name": p["name"], "spec": p.get("spec") or "",
                "material": p.get("material") or "", "group": p.get("group") or "",
                "color": p.get("color") or "#999999", "qty": p.get("qty") or 1,
                "size": [float(v) for v in p["size"]],
                "pos": [cx, cy, z + p["size"][2] / 2.0],
                "depth": int(p.get("depth") or 0), "ai": bool(p.get("ai")),
                "product": p.get("product") or "",
            })
        groups.append((layer_w, layer_d, boxes))
        max_half_w = max(max_half_w, layer_w)
        max_d = max(max_d, layer_d)
        z += layer_h + vgap
    # ★ 窄层（尤其「一层只有一根圆棒」）默认从 x=0 起排，投影后在角上孤立成一条线。
    #   这里把每层相对最宽层 / 最深居中，既不改变层内相对位置，也让整堆看起来是一套产品。
    boxes = []
    for layer_w, layer_d, bxs in groups:
        dx = max_half_w - layer_w
        dy = (max_d - layer_d) / 2.0
        for b in bxs:
            b["pos"][0] += dx
            b["pos"][1] += dy
            boxes.append(b)
    h = max(0.0, z - vgap)
    return boxes, max_half_w * 2.0, max_d, h


def layout(parts, explode=False):
    """全部产品并排（沿 X），返回 {"boxes", "spec", "products"}。

    多产品并排而不是叠在一起：一张总装记录常含多套产品（product_prefix 不同），
    并排能让用户一眼分清「哪套是哪套」，也不会互相遮挡。
    ★ 2026-10-22：改沿 X 排 —— 总装件多为高瘦立板，沿 Y 排时轴测投影里前后重叠，
      看起来像同一套被复制了几份；沿 X 排后每套独立可辨，三视图主视图也不重叠。
    """
    groups = {}
    for p in parts:
        if p.get("_product_container"):
            continue
        if not p.get("size"):
            continue
        groups.setdefault(p.get("product") or "通用", []).append(p)
    if not groups:
        return {"boxes": [], "spec": {"W": 0, "D": 0, "H": 0}, "products": []}
    # 产品过多时不再分组，避免图无限拉宽
    if len(groups) > 6:
        groups = {"全部产品": [p for ps in groups.values() for p in ps]}

    all_boxes, products = [], []
    x_off = 0.0
    for prod, ps in sorted(groups.items(), key=lambda kv: str(kv[0])):
        boxes, w, d, h = _layout_product(ps, explode)
        for b in boxes:
            b["pos"][0] += x_off + w / 2.0
        all_boxes.extend(boxes)
        products.append({"name": prod, "parts": len(boxes), "spec": {"W": w, "D": d, "H": h}})
        x_off += w + (360.0 if explode else 160.0)

    xs, ys, zs = [], [], []
    for b in all_boxes:
        x, y, z = b["pos"]
        w, d, h = b["size"]
        xs += [x - w / 2.0, x + w / 2.0]
        ys += [y - d / 2.0, y + d / 2.0]
        zs += [max(0.0, z - h / 2.0), z + h / 2.0]
    minx, miny, minz = min(xs), min(ys), min(zs)
    for b in all_boxes:
        b["pos"][0] -= minx
        b["pos"][1] -= miny
        b["pos"][2] -= minz
    spec = {"W": max(xs) - minx, "D": max(ys) - miny, "H": max(zs) - minz}
    return {"boxes": all_boxes, "spec": spec, "products": products}


# ── OpenCASCADE（CadQuery / OCP）搭建：实体 / 圆管 → STEP + STL ────────
# ★ 2026-11-28：用户要求把三维建模从 FreeCAD 切到 OpenCASCADE 并卸载 FreeCAD。
#   项目虚拟环境已有 cadquery / OCP，本脚本在独立子进程里建 B-Rep：
#   · 普通板件 → cq.Solid.makeBox
#   · 异形板 → 轮廓拉伸（保留 prism / basis）
#   · 圆管 → 外圆柱 - 内圆柱（真实空心，不是细棍/实心盒）
_OCCT_SCRIPT = r'''# -*- coding: utf-8 -*-
import sys, json
import cadquery as cq

p = sys.argv[-1]
with open(p, "r", encoding="utf-8") as f:
    spec = json.load(f)

shapes = []
skipped = []
for i, b in enumerate(spec.get("boxes") or []):
    sz = [float(x) for x in b["size"]]
    pos = [float(x) for x in b["pos"]]
    if min(sz) <= 1e-6:
        skipped.append(str(b.get("name") or ("P%03d" % i)))
        continue
    sh = None
    tube = b.get("tube")
    if isinstance(tube, dict) and str(tube.get("kind") or "") == "round":
        axis = str(tube.get("axis") or "z")
        ai = {"x": 0, "y": 1, "z": 2}.get(axis, 2)
        d = float(tube.get("d") or sz[ai] or 0.0)
        wall = float(tube.get("wall") or 0.0)
        length = float(sz[ai])
        pnt = list(pos)
        pnt[ai] -= length / 2.0
        dv = [0.0, 0.0, 0.0]
        dv[ai] = 1.0
        if d > 0 and length > 0:
            outer = cq.Solid.makeCylinder(
                d / 2.0, length, cq.Vector(pnt[0], pnt[1], pnt[2]),
                cq.Vector(dv[0], dv[1], dv[2]))
            if 0.0 < wall < d / 2.0:
                inner = cq.Solid.makeCylinder(
                    d / 2.0 - wall, length, cq.Vector(pnt[0], pnt[1], pnt[2]),
                    cq.Vector(dv[0], dv[1], dv[2]))
                sh = outer.cut(inner)
            else:
                sh = outer
    if sh is None:
        pr = b.get("prism")
        if isinstance(pr, dict) and len(pr.get("points") or []) >= 3 and float(pr.get("t") or 0) > 0:
            pts = [(float(q[0]), float(q[1])) for q in pr["points"]]
            sh = cq.Workplane("XY").polyline(pts).close().extrude(float(pr["t"])).val()
            if pr.get("basis") is not None:
                bm = pr["basis"]
                mat = cq.Matrix([
                    [float(bm[0][0]), float(bm[1][0]), float(bm[2][0]), 0.0],
                    [float(bm[0][1]), float(bm[1][1]), float(bm[2][1]), 0.0],
                    [float(bm[0][2]), float(bm[1][2]), float(bm[2][2]), 0.0],
                    [0.0, 0.0, 0.0, 1.0]])
                sh = sh.transformGeometry(mat)
            else:
                ax = int(pr.get("axis") if pr.get("axis") is not None else 2)
                if ax == 1:
                    sh = sh.rotate(cq.Vector(0, 0, 0), cq.Vector(1, 0, 0), 90)
                elif ax == 0:
                    sh = sh.transformGeometry(cq.Matrix([
                        [0.0, 0.0, 1.0, 0.0],
                        [1.0, 0.0, 0.0, 0.0],
                        [0.0, 1.0, 0.0, 0.0],
                        [0.0, 0.0, 0.0, 1.0]]))
            bb = sh.BoundingBox()
            sh = sh.translate((pos[0] - (bb.xmin + bb.xmax) / 2.0,
                               pos[1] - (bb.ymin + bb.ymax) / 2.0,
                               pos[2] - (bb.zmin + bb.zmax) / 2.0))
    if sh is None:
        sh = cq.Solid.makeBox(
            sz[0], sz[1], sz[2],
            cq.Vector(pos[0] - sz[0] / 2.0, pos[1] - sz[1] / 2.0,
                      pos[2] - sz[2] / 2.0))
    shapes.append(sh)

comp = cq.Compound.makeCompound(shapes)
cq.exporters.export(comp, spec["step"])
cq.exporters.export(comp, spec["stl"])
print("===OCCTJSON===" + json.dumps({"ok": bool(shapes), "n": len(shapes),
                                    "skipped": skipped}) + "===END===")
'''


def _occt_script_path():
    raw = _OCCT_SCRIPT.encode("utf-8")
    h = hashlib.sha1(raw).hexdigest()[:12]
    p = os.path.join(tempfile.gettempdir(), "occt_asm_%s.py" % h)
    if not os.path.isfile(p):
        tmp = "%s.%d.tmp" % (p, os.getpid())
        with io.open(tmp, "w", encoding="utf-8") as f:
            f.write(_OCCT_SCRIPT)
        try:
            os.replace(tmp, p)
        except OSError:
            p = tmp
    return p


def _fresh(path, sig_src=""):
    try:
        if not os.path.isfile(path) or os.path.getsize(path) < 128:
            return False
        if sig_src and os.path.isfile(sig_src):
            return os.path.getmtime(path) >= os.path.getmtime(sig_src)
        return True
    except OSError:
        return False


def ensure_occt(boxes, base, timeout=240, cancel=None, log=None, force=False):
    """OpenCASCADE（CadQuery/OCP）搭实体 → STEP + STL。

    返回 {"ok", "step", "stl", "reason", "secs", "engine"}。
    · 与旧 FreeCAD 路径一样走纯 ASCII 临时目录，成功后再搬回中文导出目录；
    · 布局指纹 `<base>.occt.sig` 与 B-Rep 共用 `layout_signature`，
      BOM 尺寸/位置变化时旧模型不复用。
    """
    log = log or (lambda *_: None)
    step, stl = base + ".step", base + ".stl"
    sig_path = base + ".occt.sig"
    layout_sig = ""
    try:
        from frontend.biz_brep_build import layout_signature
        layout_sig = layout_signature(boxes)
    except Exception as e:                                   # noqa: BLE001
        log("⚠ OCCT 缓存指纹不可用（按旧口径复用）：%s: %s" % (type(e).__name__, e))
    if not force and _fresh(step) and _fresh(stl):
        old_sig = ""
        try:
            with io.open(sig_path, "r", encoding="utf-8") as f:
                old_sig = (f.read() or "").strip()
        except OSError:
            pass
        if not layout_sig or old_sig == layout_sig:
            log("♻ OCCT 模型已存在，直接复用（不重复搭建）")
            return {"ok": True, "step": step, "stl": stl, "cached": True,
                    "secs": 0.0, "engine": "occt"}
        log("♻ OCCT 缓存与当前 BOM 布局不一致（%s ≠ %s），按当前布局重建"
            % (old_sig[:12] or "旧版无指纹", layout_sig[:12]))
    tok = hashlib.md5(base.encode("utf-8")).hexdigest()[:10]
    tmp_step = os.path.join(tempfile.gettempdir(), "occt_asm_%s.step" % tok)
    tmp_stl = os.path.join(tempfile.gettempdir(), "occt_asm_%s.stl" % tok)
    tmp_json = os.path.join(tempfile.gettempdir(), "occt_asm_%s.occt" % tok)
    payload = {"step": tmp_step, "stl": tmp_stl, "boxes": boxes}
    with io.open(tmp_json, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    t0 = time.time()
    script = _occt_script_path()
    log("🧱 OpenCASCADE (CadQuery/OCP) 搭建：%d 件" % len(boxes))
    try:
        if getattr(sys, "frozen", False):
            # 冻结 exe 通过可终止的 worker 子进程执行，避免 OCCT 卡死主服务。
            from frontend.runner_exec import run_script_isolated
            if cancel is not None and cancel.is_set():
                return {"ok": False, "step": "", "stl": "", "reason": "用户取消",
                        "engine": "occt"}
            text, _rc = run_script_isolated(script, [tmp_json], cwd=HERE,
                                            timeout=timeout, cancel=cancel)
            if _rc == 125:
                return {"ok": False, "step": "", "stl": "", "reason": "用户取消",
                        "engine": "occt"}
            if _rc == 124:
                return {"ok": False, "step": "", "stl": "",
                        "reason": "OpenCASCADE 超时（%.0fs）" % timeout,
                        "engine": "occt"}
        else:
            pr = subprocess.Popen([sys.executable, script, tmp_json],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            out = b""
            while True:
                if cancel is not None and cancel.is_set():
                    pr.kill()
                    return {"ok": False, "step": "", "stl": "", "reason": "用户取消",
                            "engine": "occt"}
                if pr.poll() is not None:
                    out = pr.stdout.read() if pr.stdout else b""
                    break
                if time.time() - t0 > timeout:
                    pr.kill()
                    return {"ok": False, "step": "", "stl": "",
                            "reason": "OpenCASCADE 超时（%.0fs）" % timeout,
                            "engine": "occt"}
                time.sleep(0.2)
            text = (out or b"").decode("utf-8", "replace")
        if not (_fresh(tmp_step) and _fresh(tmp_stl)):
            tail = "\n".join(text.strip().splitlines()[-6:])
            return {"ok": False, "step": "", "stl": "",
                    "reason": "OpenCASCADE 未产出模型：%s" % (tail[:400] or "无输出"),
                    "engine": "occt"}
        try:
            shutil.move(tmp_step, step)
            shutil.move(tmp_stl, stl)
            if layout_sig:
                with io.open(sig_path, "w", encoding="utf-8") as f:
                    f.write(layout_sig)
        except OSError as e:
            return {"ok": False, "step": "", "stl": "",
                    "reason": "模型搬运/指纹写入失败：%s: %s" % (type(e).__name__, e),
                    "engine": "occt"}
    except Exception as e:                                   # noqa: BLE001
        return {"ok": False, "step": "", "stl": "",
                "reason": "%s: %s" % (type(e).__name__, str(e)[:160]),
                "engine": "occt"}
    finally:
        try:
            os.remove(tmp_json)
        except OSError:
            pass
    secs = round(time.time() - t0, 2)
    _skipped = []
    try:
        _m = re.search(r"===OCCTJSON===(.*?)===END===", text, re.S)
        if _m:
            _skipped = list((json.loads(_m.group(1)) or {}).get("skipped") or [])
    except Exception:                                        # noqa: BLE001
        _skipped = []
    if _skipped:
        log("⚠ OpenCASCADE 跳过 %d 个退化盒（尺寸≤0，无法建体）：%s"
            % (len(_skipped), "、".join(_skipped[:5])))
    log("🧱 OpenCASCADE 完成：STEP + STL（%.1fs）" % secs)
    return {"ok": True, "step": step, "stl": stl, "cached": False, "secs": secs,
            "skipped": _skipped, "engine": "occt"}


# ── 渲染（PIL 本地、零 API）────────────────────────────────────────
_FONTS = [r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf",
          r"C:\Windows\Fonts\arialuni.ttf", r"C:\Windows\Fonts\simsun.ttc"]
_FONT_BOLD = [r"C:\Windows\Fonts\msyhbd.ttc", r"C:\Windows\Fonts\simhei.ttf"]
_FONT_CACHE = {}


def _font(size, bold=False):
    key = (int(size), bool(bold))
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    from PIL import ImageFont
    for p in (_FONT_BOLD if bold else _FONTS):
        if os.path.isfile(p):
            try:
                f = ImageFont.truetype(p, int(size), index=0)
                _FONT_CACHE[key] = f
                return f
            except Exception:                                # noqa: BLE001
                continue
    f = ImageFont.load_default()
    _FONT_CACHE[key] = f
    return f


def _ellipsis(draw, text, font, max_w):
    text = str(text or "")
    if draw.textlength(text, font=font) <= max_w:
        return text
    while text and draw.textlength(text + "…", font=font) > max_w:
        text = text[:-1]
    return text + "…"


_INK = (32, 38, 46)
_SUB = (110, 118, 128)
_PAPER = (247, 249, 251)
_LINE = (214, 219, 225)


def _iso_pt(x, y, z):
    # ★ 2026-10-22：v 必须随 z 增大而增大（屏幕 y = oy - v*sc → z 越大越高）。
    #   原式 (x+y)*0.5 - z 把 z 反号，整张轴测图上下颠倒：立板顶面画在底部。
    return (x - y) * 0.8660254, z - (x + y) * 0.5


def _iso_faces(b):
    x, y, z = b["pos"]
    w, d, h = b["size"]
    x0, x1 = x - w / 2.0, x + w / 2.0
    y0, y1 = y - d / 2.0, y + d / 2.0
    z0, z1 = z - h / 2.0, z + h / 2.0
    # ★ 2026-11-03（用户口径「产生示意图按三维重建的逻辑走」）：斜梁 / 斜撑 / 抗风钢缆
    #   带真实轮廓（points+axis+t，与 OCCT 脚本、GLB、预览页同一口径）。
    #   旧版只会画轴对齐长方体，斜构件全被画成平盒 —— 同一张框架图，示意图看着
    #   就是比三维重建矮一截、屋顶是平的。这里按轮廓生成棱柱，只留相机能看见的面。
    prism = _prism_faces(b)
    if prism:
        return prism
    # 相机在 (+x,+y,+z)：只画看得见的 +X / +Y / +Z 三个面
    return [
        ([(x1, y0, z0), (x1, y1, z0), (x1, y1, z1), (x1, y0, z1)], 0.80, (x1, y, z), True),
        ([(x0, y1, z0), (x1, y1, z0), (x1, y1, z1), (x0, y1, z1)], 0.64, (x, y1, z), True),
        ([(x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)], 1.00, (x, y, z1), True),
    ]


# 厚度轴 → 轮廓所在平面的另外两轴（与 biz_3d_vlm_extract / 导出GLB / _OCCT_SCRIPT 一致）
_PRISM_PLANES = {0: (1, 2), 1: (0, 2), 2: (0, 1)}
# 外法线主导轴 → 明度（沿用上面三面：+X 0.80 / +Y 0.64 / +Z 1.00）
_PRISM_SHADE = {0: 0.80, 1: 0.64, 2: 1.00}


def _prism_faces(b):
    """带轮廓的件 → 棱柱可见面 [(顶点, 明度, 中心)]；不是棱柱或轮廓不合法 → None。"""
    pr = b.get("prism")
    if not isinstance(pr, dict):
        return None
    pts = pr.get("points") or []
    try:
        t = float(pr.get("t") or 0.0)
        ax = int(pr.get("axis") or 0)
    except (TypeError, ValueError):
        return None
    basis = pr.get("basis")
    if basis is not None:
        try:
            b0 = [float(q) for q in basis[0]]
            b1 = [float(q) for q in basis[1]]
            b2 = [float(q) for q in basis[2]]
        except (TypeError, ValueError, IndexError):
            return None
    plane = _PRISM_PLANES.get(ax)
    if basis is None and plane is None:
        return None
    if t <= 0 or len(pts) < 3:
        return None
    try:
        edges = [(float(u), float(v)) for u, v in pts]
    except (TypeError, ValueError):
        return None
    # ★ 2026-11-24（用户实报「轮廓对不上」）：prism_of/face_points 的轮廓原点是
    #   **左下角**，而这里按 b["pos"]（盒体中心）叠加 → 每块带轮廓的板整体偏半块板
    #   （顶板/侧板/门板都往外挪，柜体轮廓散开）。统一先中心化再叠加，历史 meta 也自洽。
    _cu = (min(e[0] for e in edges) + max(e[0] for e in edges)) / 2.0
    _cv = (min(e[1] for e in edges) + max(e[1] for e in edges)) / 2.0
    edges = [(u - _cu, v - _cv) for u, v in edges]
    ctr = [float(v) for v in b["pos"]]
    ring = []
    for u, v in edges:
        if basis is not None:
            # 通用棱柱：局部 (u,v) 沿 b0,b1，厚度 t 沿 b2（任意朝向，如坡面内斜杆）
            a = [ctr[i] + u * b0[i] + v * b1[i] - (t / 2.0) * b2[i] for i in range(3)]
            c = [ctr[i] + u * b0[i] + v * b1[i] + (t / 2.0) * b2[i] for i in range(3)]
        else:
            a = list(ctr)
            c = list(ctr)
            a[plane[0]] += u
            a[plane[1]] += v
            c[plane[0]] += u
            c[plane[1]] += v
            a[ax] -= t / 2.0
            c[ax] += t / 2.0
        ring.append((a, c))
    n = len(ring)
    faces = [[ring[i][0], ring[(i + 1) % n][0], ring[(i + 1) % n][1], ring[i][1]]
             for i in range(n)]
    faces.append([r[0] for r in ring])                 # 两端截面
    faces.append([r[1] for r in ring][::-1])
    normals = [_face_normal(f, ctr) for f in faces]

    def _smooth_side(i):
        """相邻侧面法线接近 → 同属一段曲面（圆弧/倒角），不该描内部边线。

        ★ 2026-11-27（实测扶手顶面全是细条纹）：倒圆角轮廓在弧段处每条短边都被
          当成一个独立面并单独描边，15 点轮廓画出来像被切成十几条木板。
          法线夹角 < 12° 视为同一曲面，只保留曲面边界线。
        """
        ni = normals[i]
        if ni is None:
            return False
        for j in ((i - 1) % n, (i + 1) % n):
            nj = normals[j]
            if nj is None:
                continue
            if ni[0] * nj[0] + ni[1] * nj[1] + ni[2] * nj[2] >= 0.978:
                return True
        return False

    out = []
    for i, f in enumerate(faces):
        # ★ 2026-11-24：可见性改按**面法线**判，别再用「顶点均值-中心」求和 ——
        #   轮廓点密集在圆角处，均值会被拉偏（实测左侧板两端大面 sum=-146/-128
        #   被判为背面而整块消失，只剩两条窄边）。Newell 法算外法线最稳。
        nrm = normals[i]
        if nrm is None:
            continue
        if nrm[0] + nrm[1] + nrm[2] <= 0.0:            # 背向相机（+x+y+z）→ 不画
            continue
        cx = sum(v[0] for v in f) / len(f)
        cy = sum(v[1] for v in f) / len(f)
        cz = sum(v[2] for v in f) / len(f)
        k = max(range(3), key=lambda i: abs(nrm[i]))
        edge = True if i >= n else (not _smooth_side(i))
        out.append((f, _PRISM_SHADE[k] if nrm[k] > 0 else 0.52,
                    (cx, cy, cz), edge))
    return out or None


def _face_normal(f, ctr):
    """多边形面外法线（Newell 法）→ (nx,ny,nz)；退化/朝向不明 → None。

    方向统一成「背离盒体中心」：用面质心减中心与法线点积校正符号，
    这样轮廓点序无论是顺时针还是逆时针都不会算出反向法线。
    """
    n = len(f)
    if n < 3:
        return None
    nx = ny = nz = 0.0
    for i in range(n):
        x1, y1, z1 = f[i]
        x2, y2, z2 = f[(i + 1) % n]
        nx += (y1 - y2) * (z1 + z2)
        ny += (z1 - z2) * (x1 + x2)
        nz += (x1 - x2) * (y1 + y2)
    if abs(nx) + abs(ny) + abs(nz) <= 1e-9:
        return None
    cx = sum(v[0] for v in f) / n
    cy = sum(v[1] for v in f) / n
    cz = sum(v[2] for v in f) / n
    if nx * (cx - ctr[0]) + ny * (cy - ctr[1]) + nz * (cz - ctr[2]) < 0.0:
        nx, ny, nz = -nx, -ny, -nz
    return (nx, ny, nz)


def _prism_view_poly(b, axes, mp):
    """带轮廓的件在该视图里投影出的真实多边形；轮廓平面与该视图不平行 → None。"""
    pr = b.get("prism")
    if not isinstance(pr, dict):
        return None
    try:
        basis = pr.get("basis")
        plane = _PRISM_PLANES.get(int(pr.get("axis") or 0))
        pts = [(float(u), float(v)) for u, v in (pr.get("points") or [])]
        base = [float(v) for v in b["pos"]]
    except (TypeError, ValueError):
        return None
    if len(pts) < 3:
        return None
    # ★ 2026-11-24：与 _prism_faces 同一口径 —— 轮廓原点左下角 → 先中心化
    _cu = (min(q[0] for q in pts) + max(q[0] for q in pts)) / 2.0
    _cv = (min(q[1] for q in pts) + max(q[1] for q in pts)) / 2.0
    pts = [(u - _cu, v - _cv) for u, v in pts]
    if basis is not None:
        try:
            b0 = [float(q) for q in basis[0]]
            b1 = [float(q) for q in basis[1]]
        except (TypeError, ValueError, IndexError):
            return None
        world = [[base[i] + u * b0[i] + v * b1[i] for i in range(3)] for u, v in pts]
        return [mp((p[axes[0]], p[axes[1]])) for p in world]
    if plane is None or tuple(axes) != plane:
        return None
    return [mp((base[axes[0]] + u, base[axes[1]] + v)) for u, v in pts]


def _view_map(pts, area, margin=36):
    us = [p[0] for p in pts]
    vs = [p[1] for p in pts]
    minu, maxu = min(us), max(us)
    minv, maxv = min(vs), max(vs)
    bw = max(1e-6, maxu - minu)
    bh = max(1e-6, maxv - minv)
    l, t, r, b = area
    sc = min((r - l - margin * 2) / bw, (b - t - margin * 2) / bh)
    ox = l + (r - l - bw * sc) / 2.0 - minu * sc
    oy = t + (b - t - bh * sc) / 2.0 + maxv * sc

    def mp(p):
        return (ox + p[0] * sc, oy - p[1] * sc)
    return mp, sc


def _top_hidden(b, boxes):
    """顶面被同心的上层件完全盖住（如面板被海绵垫盖住）→ 不再画件号，免得叠字。"""
    bz = b["pos"][2] + b["size"][2] / 2.0
    bx0, bx1 = b["pos"][0] - b["size"][0] / 2.0, b["pos"][0] + b["size"][0] / 2.0
    by0, by1 = b["pos"][1] - b["size"][1] / 2.0, b["pos"][1] + b["size"][1] / 2.0
    for o in boxes:
        if o is b:
            continue
        oz = o["pos"][2] - o["size"][2] / 2.0
        if oz < bz - 1.0:
            continue
        if (abs(o["pos"][0] - b["pos"][0]) > 0.08 * max(o["size"][0], b["size"][0])
                or abs(o["pos"][1] - b["pos"][1]) > 0.08 * max(o["size"][1], b["size"][1])):
            continue
        ox = max(0.0, min(bx1, o["pos"][0] + o["size"][0] / 2.0)
                 - max(bx0, o["pos"][0] - o["size"][0] / 2.0))
        oy = max(0.0, min(by1, o["pos"][1] + o["size"][1] / 2.0)
                 - max(by0, o["pos"][1] - o["size"][1] / 2.0))
        if ox * oy >= 0.95 * b["size"][0] * b["size"][1]:
            return True
    return False


def _draw_iso(draw, boxes, spec, area):
    polys = []
    for idx, b in enumerate(boxes, 1):
        for verts, sh, ctr, edge in _iso_faces(b):
            pts = [_iso_pt(*v) for v in verts]
            depth = (ctr[0] + ctr[1] + ctr[2])
            polys.append((depth, pts, b, sh, idx, _iso_pt(*ctr), edge))
    if not polys:
        return
    pts_all = [p for _, ps, _, _, _, _, _ in polys for p in ps]
    mp, sc = _view_map(pts_all, area)
    # ★ 2026-10-31：画家算法按「x+y+z」统一排深度，会把高处的层板判成比门板/侧板更近 ——
    #   层板透过门面冒出粉色三角、层板端头压在侧板上、层板面盖住顶板（鞋柜/阳台柜）。
    #   按「相机在 +x/+y/+z」的结构顺序分层（背→底→层→侧→顶→门面），同层内再排深度。
    def _draw_layer(b):
        nm = b.get("name") or ""
        # 2026-11-23：隔板托/灯带/连接铁片是示意配件，体积小、常被侧板/门面
        # 按画家算法盖住。放到最后画，保证用户在轴测 PNG 里一眼能看到它们；
        # 真实深度仍以交互三维（GLB/HTML）为准。
        if b.get("schematic"):
            return 6
        if any(k in nm for k in ("门板", "门扇", "抽面", "抽前板", "抽屉面",
                                 "柜门", "踢脚", "顶线", "收口")):
            return 5
        if "背板" in nm:
            return 0
        if "底板" in nm:
            return 1
        if "顶板" in nm or "台面" in nm:
            return 4
        if "侧板" in nm or "见光" in nm or "立板" in nm:
            return 3
        return 2

    polys.sort(key=lambda t: (_draw_layer(t[2]), t[0]))
    for depth, pts, b, sh, idx, ctr, edge in polys:
        rgb = _shade(_hex_rgb(b["color"]), sh)
        xy = [mp(p) for p in pts]
        if edge:
            draw.polygon(xy, fill=rgb, outline=(70, 78, 88))
            draw.line(xy + [xy[0]], fill=(55, 62, 72), width=1)
        else:
            # 弧段/倒角面：只填色不描边，否则圆角被切成一条条窄面（细条纹）
            draw.polygon(xy, fill=rgb)
    # ★ 门扇真实轮廓（含 bulge 弧）：在 +Y 正面（宽×高）覆画真实形状，复刻弧度
    for b in boxes:
        ol = b.get("outline")
        if not ol:
            continue
        x, y, z = b["pos"]
        w, d, h = b["size"]
        yf = y + d / 2.0
        front = [(x + px, yf, z + py) for (px, py) in ol]
        xy = [mp(_iso_pt(*v)) for v in front]
        if len(xy) < 3:
            continue
        rgb = _shade(_hex_rgb(b["color"]), 0.90)
        draw.polygon(xy, fill=rgb, outline=(48, 54, 64))
        draw.line(xy + [xy[0]], fill=(40, 46, 56), width=1)
    # 件号标签（顶面中心；太小则跳过，避免糊成一团）
    for depth, pts, b, sh, idx, ctr, _edge in polys:
        if sh < 0.99 or _top_hidden(b, boxes):
            continue
        cx, cy = mp(ctr)
        if sc * min(b["size"][0], b["size"][1]) < 34:
            continue
        rr = 10
        draw.ellipse((cx - rr, cy - rr, cx + rr, cy + rr),
                     fill=(252, 252, 252), outline=(70, 78, 88), width=1)
        f = _font(11, True)
        txt = str(idx)
        tw = draw.textlength(txt, font=f)
        draw.text((cx - tw / 2.0, cy - 7), txt, font=f, fill=_INK)


def _draw_threeview(draw, boxes, spec, area):
    """三视图按「主视图 + 俯视图在左、侧视图在右」摆，三格共用同一比例尺。

    各视图独立缩放会把 1500×828 的产品画成小方块、250 深的侧视图拉满整格，
    与图纸对不上；统一 sc 后各视图比例一致。
    """
    l, t, r, b = area
    head, gap = 34, 40
    W, D, H = [max(1.0, float(spec.get(k) or 1.0)) for k in ("W", "D", "H")]
    colw = (r - l - gap * 3) / 2.0
    left_w, right_w = colw * 1.42, colw * 0.58
    avail_h = (b - t - head) - gap
    sc = min(left_w / W, right_w / D, max(1.0, avail_h - gap) / (H + D))
    fw, fh, td = W * sc, H * sc, D * sc
    y0 = t + head + max(0.0, (avail_h - (fh + gap + td)) / 2.0)
    front_pa = (l, y0, l + fw, y0 + fh)
    top_pa = (l, y0 + fh + gap, l + fw, y0 + fh + gap + td)
    side_pa = (r - td, y0, r, y0 + fh)

    def _panel(pa, title, axes, mark):
        draw.rectangle(pa, fill=(255, 255, 255), outline=_LINE)
        draw.text((pa[0], pa[1] - 26), title, font=_font(14, True), fill=_INK)
        rects = []
        for idx, bx in enumerate(boxes, 1):
            x0 = bx["pos"][0] - bx["size"][0] / 2.0
            y0_ = bx["pos"][1] - bx["size"][1] / 2.0
            z0 = bx["pos"][2] - bx["size"][2] / 2.0
            x1 = bx["pos"][0] + bx["size"][0] / 2.0
            y1 = bx["pos"][1] + bx["size"][1] / 2.0
            z1 = bx["pos"][2] + bx["size"][2] / 2.0
            if axes == (0, 2):
                (u0, v0), (u1, v1), depth = (x0, z0), (x1, z1), bx["pos"][1]
            elif axes == (0, 1):
                (u0, v0), (u1, v1), depth = (x0, y0_), (x1, y1), bx["pos"][2]
            else:
                (u0, v0), (u1, v1), depth = (y0_, z0), (y1, z1), bx["pos"][0]
            rects.append((depth, idx, (u0, v0), (u1, v1), bx))
        if not rects:
            return
        us = [p[0] for r_ in rects for p in (r_[2], r_[3])]
        vs = [p[1] for r_ in rects for p in (r_[2], r_[3])]
        minu, maxu, minv, maxv = min(us), max(us), min(vs), max(vs)
        ox = pa[0] + (pa[2] - pa[0] - (maxu - minu) * sc) / 2.0 - minu * sc
        oy = pa[1] + (pa[3] - pa[1] - (maxv - minv) * sc) / 2.0 + maxv * sc

        def mp(p):
            return (ox + p[0] * sc, oy - p[1] * sc)

        rects.sort(key=lambda x: x[0])
        for depth, idx, a, c2, bx in rects:
            xa, ya = mp(a)
            xb, yb = mp(c2)
            box = (min(xa, xb), min(ya, yb), max(xa, xb), max(ya, yb))
            # ★ 2026-11-03：斜梁 / 斜撑 / 抗风钢缆的轮廓平面正好与该视图平行时，
            #   投影就是真实斜形，**只画真实形**、不再画包围盒（否则一根斜撑会把
            #   整个开间涂成灰方块，侧视图也会被屋顶包围盒看成平屋顶）。
            poly = _prism_view_poly(bx, axes, mp)
            if poly:
                draw.polygon(poly, fill=_shade(_hex_rgb(bx["color"]), 0.94),
                             outline=(48, 54, 64))
            else:
                draw.rectangle(box, fill=_shade(_hex_rgb(bx["color"]), 0.88),
                               outline=(68, 76, 86))
            # ★ 门扇真实轮廓（含 bulge 弧）：主视图（宽×高）覆画真实形状，复刻弧度
            if axes == (0, 2) and bx.get("outline"):
                bxc, byc, bzc = bx["pos"]
                bw, _, bh = bx["size"]
                ol_xy = []
                for (px, py) in bx["outline"]:
                    ol_xy.append(mp((bxc + px, bzc + py)))
                if len(ol_xy) >= 3:
                    draw.polygon(ol_xy, fill=_shade(_hex_rgb(bx["color"]), 0.94),
                                 outline=(48, 54, 64))
            # ★ 2026-11-03：斜梁 / 斜撑 / 抗风钢缆的轮廓平面正好与该视图平行时，
            #   投影就是真实斜形，不能再按包围盒画成轴对齐矩形（否则侧视图像个平屋顶）。
            poly = _prism_view_poly(bx, axes, mp)
            if poly:
                draw.polygon(poly, fill=_shade(_hex_rgb(bx["color"]), 0.94),
                             outline=(48, 54, 64))
        if mark:  # 只在主视图标件号，其余视图不重复标
            for depth, idx, a, c2, bx in rects:
                cx, cy = mp(((a[0] + c2[0]) / 2.0, (a[1] + c2[1]) / 2.0))
                if sc * min(abs(c2[0] - a[0]), abs(c2[1] - a[1])) < 30:
                    continue
                draw.ellipse((cx - 9, cy - 9, cx + 9, cy + 9),
                             fill=(252, 252, 252), outline=(70, 78, 88))
                s2 = str(idx)
                f2 = _font(10, True)
                draw.text((cx - draw.textlength(s2, font=f2) / 2.0, cy - 6),
                          s2, font=f2, fill=_INK)

    _panel(front_pa, "主视图（宽×高）", (0, 2), True)
    _panel(top_pa, "俯视图（宽×深）", (0, 1), False)
    _panel(side_pa, "侧视图（深×高）", (1, 2), False)
    draw.text((area[0] + 4, area[3] + 8),
              "三视图同一比例尺 · 总包络：%.0fW × %.0fD × %.0fH mm"
              % (spec["W"], spec["D"], spec["H"]),
              font=_font(13), fill=_SUB)


def _legend_key(b):
    """图例归并键：同名同规格同色的**连续**件算一组（颜色/来源不同必须分行）。"""
    return (b.get("name"), b.get("color"),
            b.get("spec_translated") or b.get("spec"),
            b.get("ai_src"), bool(b.get("ai")))


def _legend_rows(boxes, max_rows=18):
    """件号清单的行：返回 [(件号文字, 代表 box, 件数)]。

    ★ 2026-11-03：结构图一张图 72 件（12 根一模一样的承重柱），旧的「一件一行」
      只能列出前 18 行 —— 全是重复名字，反而把「有哪些构件」挤掉了。同名连续件合并
      成一行，件号写成区间（模型上画的编号仍是逐件的，区间对得上）。
      件数不超过一屏时**不合并**，保持原有逐件清单口径不变。
    """
    n = len(boxes)
    if n <= max_rows:
        return [(str(i), b, b.get("qty") or 1) for i, b in enumerate(boxes, 1)]
    runs = []
    for i, b in enumerate(boxes, 1):
        k = _legend_key(b)
        if runs and runs[-1][0] == k:
            runs[-1][2].append(i)
            runs[-1][3] += (b.get("qty") or 1)
        else:
            runs.append([k, b, [i], (b.get("qty") or 1)])
    if len(runs) >= n:                                   # 全不重复 → 逐件列
        return [(str(i), b, b.get("qty") or 1) for i, b in enumerate(boxes, 1)]
    out = []
    for _, b, idxs, qty in runs:
        num = str(idxs[0]) if len(idxs) == 1 else "%d–%d" % (idxs[0], idxs[-1])
        out.append((num, b, qty))
    return out


def render_png(view, boxes, spec, path, meta=None):
    """渲染一张示意图（轴测 / 爆炸 / 三视图）。返回 path。"""
    from PIL import Image, ImageDraw
    width, height = 1800, 1100
    img = Image.new("RGB", (width, height), _PAPER)
    draw = ImageDraw.Draw(img)
    meta = meta or {}
    label = VIEWS.get(view, "示意图")
    draw.text((44, 30), "总装三维示意图", font=_font(30, True), fill=_INK)
    draw.text((46, 73), "%s · %s" % (meta.get("key") or "", label),
              font=_font(17), fill=(60, 70, 82))
    f = _font(13)
    builder = "OpenCASCADE 搭建" if meta.get("freecad_ok", True) else "轻量几何（OCCT 降级）"
    ai_s = int(meta.get("ai_struct_n") or 0)
    draw.text((46, 104),
              "%s %d 件 · AI 补缺 %d 项%s · %d 套产品 · 尺寸单位 mm"
              % (builder, len(boxes), int(meta.get("ai_n") or 0),
                 (" · AI 读图结构 %d 件" % ai_s) if ai_s else "",
                 int(meta.get("n_products") or 1)),
              font=f, fill=_SUB)

    # 画布：左侧模型区，右侧件号图例
    model_area = (34, 142, 1288, 1030)
    legend_area = (1312, 142, 1766, 1030)
    if view == "threeview":
        _draw_threeview(draw, boxes, spec, model_area)
    else:
        _draw_iso(draw, boxes, spec, model_area)

    # 图例
    lx, ly, lr, lb = legend_area
    draw.rounded_rectangle(legend_area, radius=10, fill=(255, 255, 255), outline=_LINE)
    draw.text((lx + 16, ly + 12), "件号清单", font=_font(16, True), fill=_INK)
    fn = _font(13)
    fs = _font(11)
    y = ly + 46
    max_rows = 18
    rows = _legend_rows(boxes, max_rows)
    shown = 0
    for num, b, n in rows:
        rgb = _hex_rgb(b["color"])
        draw.rounded_rectangle((lx + 16, y + 3, lx + 34, y + 21), radius=4,
                               fill=rgb, outline=(70, 78, 88))
        draw.text((lx + 41, y), num + ". " + _ellipsis(draw, b["name"], fn, 268),
                  font=fn, fill=_INK)
        if b.get("ai_src") == "struct":
            ai_tag = " · AI推测"
        elif b.get("ai_src") == "draw":
            ai_tag = " · 按图"
        elif b.get("ai"):
            ai_tag = " · AI补"
        else:
            ai_tag = ""
        # ★ 2026-10-28：门扇 spec 可能是洞口尺寸（1150x2435），真实扇尺寸在
        #   spec_translated；有翻译规格优先展示，避免图例与实体尺寸自相矛盾。
        detail = "%s · ×%d%s" % (b.get("spec_translated") or b.get("spec") or "—",
                                 n, ai_tag)
        draw.text((lx + 41, y + 18), _ellipsis(draw, detail, fs, 392),
                  font=fs, fill=_SUB)
        shown += 1
        y += 42
        if y > lb - 30:
            break
    extra = sum(r[2] for r in rows[shown:])
    if extra:
        draw.text((lx + 16, lb - 24),
                  "另有 %d 件未列出（见交互三维模型）" % extra, font=fs, fill=_SUB)

    # 底部说明：把「不臆造」的口径写清楚
    note = meta.get("note") or ("示意图由 BOM 尺寸驱动；缺尺寸件不建模（不臆造）；"
                                "几何细节以 DWG 总装图为准。")
    draw.text((44, height - 42), note, font=_font(12), fill=_SUB)
    if not meta.get("freecad_ok", True):
        draw.text((44, height - 62),
                  "⚠ OpenCASCADE 未就绪：已用轻量几何渲染降级（布局与尺寸不受影响）",
                  font=_font(12, True), fill=(166, 86, 30))
    img.save(path)
    return path


# ── GLB / 交互预览（复用既有三维重建导出）───────────────────────────
def _export_preview(result, base, log=None, force=False):
    log = log or (lambda *_: None)
    glb, html = base + ".glb", base + ".html"
    try:
        from frontend.biz_3d_reconstruct import 导出GLB, 生成预览HTML
        if force or not _fresh(glb):
            info = 导出GLB(result, glb)
        else:
            info = {"glb": glb}
        if force or not _fresh(html):
            生成预览HTML(result, html, title=result.get("name"))
        return {"ok": True, "glb": glb, "html": html,
                "mesh_opt": info if isinstance(info, dict) else {}}
    except Exception as e:                                   # noqa: BLE001
        log("⚠ 交互模型导出失败（不影响示意图）：%s: %s" % (type(e).__name__, e))
        return {"ok": False, "glb": "", "html": "", "reason": str(e)[:160]}


# ── 签名 / 缓存 / 单飞 ──────────────────────────────────────────────
_INFLIGHT = {}
_LOCK = threading.Lock()

# ★ 2026-11-23：三个视角（轴测/爆炸/三视图）是同一份 BOM 的同一套结构，
#   AI 骨架结果原本每个视角各跑一次（d3 页并行提交 → 3 个 _assembly_worker
#   同时等同一个 VLM）。这里按 BOM 签名做一次进程内单飞 + 结果复用：
#   第一个视角算完，另外两个直接拿结果，不再各自占用一次几十秒的模型请求。
_AI_SKEL_CACHE = {}
_AI_SKEL_INFLIGHT = {}
_AI_SKEL_LOCK = threading.Lock()
_AI_SKEL_FAIL_TTL = 120.0       # 失败结果只短暂复用，避免一次网络抖动永久卡住重试


def _signature(key, rec, use_ai, model, product=""):
    rows = {"parts": rec.get("parts") or [], "assemblies": rec.get("assemblies") or []}
    digest = hashlib.sha1(json.dumps(rows, sort_keys=True, ensure_ascii=False,
                                     default=str).encode("utf-8")).hexdigest()[:14]
    sm = ""
    src = resolve_drawing(key, rec)
    try:
        st = os.stat(src)
        sm = "%d_%d" % (st.st_size, int(st.st_mtime))
    except OSError:
        pass
    # ★ 2026-10-28：product 纳入签名 → 同一份 BOM 逐产品出图各自独立缓存
    # ★ 2026-10-30 v14：多产品并排布局 / 正面朝向 / 自适应镜头 —— 旧缓存必须失效
    # ★ 2026-10-31 v15：图纸实测外形 + qty 展开 + 分角色摆放 —— 旧缓存必须失效
    # ★ 2026-11-23 v17：产品框架行不再建盒 / 通用件并入唯一产品 —— 旧双产品缓存必须失效
    # ★ 2026-11-24 v19：板件尺寸改用 BOM 确认净尺寸（不再 AI 读图定尺寸）—— 旧缓存必须失效
    # ★ 2026-11-25 v20：板件轴序按标注+闭合轮廓重算；侧板/背板/门板 z 对齐、
    #   层板中间留中侧板 18、门板上下 2mm 门缝 —— 旧布局缓存全部失效
    # ★ 2026-11-26 v21：三视角共用布局快照 / AI 结果 / 一份 B-Rep 工程产物 ——
    #   旧缓存按视角各建一份，必须失效，否则看不到「换视角 0 重排」
    # ★ 2026-11-27 v22：软体沙发按正视剖面建 3D（扶手 L 形剖面 / 软包圆角 /
    #   图片轮廓优先）—— 旧缓存是纯长方体拼的，必须失效才看得到新造型
    # ★ 2026-11-27 v23：剖面进 meta（换视角复用）+ 图片轮廓诚实化（假轮廓作废）
    raw = "asm-v23|%s|%s|%s|%s|%s|%s" % (key, digest, sm, bool(use_ai), model or "", product or "")
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12], src


def _group_products(parts, assemblies=None):
    """按 product_prefix 把部件聚成「这份图纸有哪些产品」（用于前端决定逐产品出图）。

    返回 [{product_prefix, product_name, count, placeholder}]，count 是落在该产品下的
    可建模部件数。无 product 的件（product_prefix 空）不计 —— 这类是「通用/未归属」，不单独出图。

    ★ 2026-10-29（用户口径：没明细栏就得判断图纸是不是产品总装图）：
      ②d 判成「产品总装图」但 VLM 一个构件都没读出的图框，cad_recognize 会补一条
      **部件口占位行**（`_frame_placeholder=True`，金额恒 0）。只按 parts 聚合时这种
      产品不会出现在逐产品清单里 → 界面上「产品凭空少一个」，与用户看到的图纸不符。
      这里把占位行也聚进来（count=0、placeholder=True），前端据此显示「未读出构件 ·
      待人工补录」的卡片，而不是干脆不出现或报「生成失败」。
    """
    out = {}
    for p in parts:
        if p.get("_product_container"):
            continue
        pp = str(p.get("product") or "").strip()
        if not pp or pp == "通用":        # 「通用」是未归属兜底桶，不单独出图
            continue
        d = out.setdefault(pp, {"product_prefix": pp, "product_name": "", "count": 0})
        d["count"] += 1
        if not d["product_name"]:
            d["product_name"] = str(p.get("product_name") or "").strip()
    for a in (assemblies or []):
        if not a.get("_frame_placeholder"):
            continue
        pp = str(a.get("product_prefix") or a.get("product") or "").strip()
        if not pp or pp == "通用":
            continue
        d = out.setdefault(pp, {"product_prefix": pp, "product_name": "", "count": 0})
        if not d["product_name"]:
            d["product_name"] = str(a.get("product_name") or a.get("name") or "").strip()
    for d in out.values():
        d["placeholder"] = (d["count"] == 0)      # 只有占位行、没有可建模部件 → 待补录
    return list(out.values())


# ── 门扇真实轮廓（含 LWPOLYLINE bulge 弧）提取 ───────────────────────
# 解决「示意图没有门的弧度，形状没有复刻上去」：门类图纸若有弧度/圆角/拱形，
# 全部由 LWPOLYLINE 的 bulge（凸度）表达 → 这里从 DXF 抽闭合多段线轮廓、
# 按 bulge 采样弧段 → 覆画到门扇正面，还原真实形状。
# ★ 实测口径（2026-10-28 全量复扫 无锡26040271 混油门单 _lrdwg.dxf）：
#   本单 4 套门立面全是**方角矩形**（92 条闭合轮廓 bulge 全 0）；13 条带 bulge
#   的 LWPOLYLINE 是 2 点退化线（12/48mm 铰链小弧，剖面细部）；真正的弧段
#   （58 条带 bulge、101 段弧）在「图标」块里=图森 LOGO，与门形无关。
#   早期注释误记「245 条带 bulge 多段线、417 段弧」即把 LOGO 块计入，已更正。
#   → 本单门扇轮廓复刻出来就是矩形（与图纸一致）；弧度复刻机制对**真有弧度**
#   的门单（拱形/圆角门扇）生效。
_OUTLINE_CACHE = {}


def _poly_area2(pts):
    a = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i][:2]
        x2, y2 = pts[(i + 1) % n][:2]
        a += x1 * y2 - x2 * y1
    return a / 2.0


def _dxf_closed_outlines(dxf_path):
    """从 DXF 抽所有「闭合」轮廓——整合 polygonize 链覆盖 LINE/LWPOLYLINE/POLYLINE/ARC/CIRCLE。

    ★ 2026-10-29 重写：原实现只看闭合 LWPOLYLINE/POLYLINE（25 条），漏掉 ARC/CIRCLE+LINE 拼的
      闭合环（实测 001.dxf 漏掉 2177 条！导致示意图形状缺失、弧度丢失）。

      新实现：所有几何图元统一收集 → LWPOLYLINE bulge 展开 → ARC/CIRCLE 角度离散 →
      unary_union + polygonize 析出闭合环 → 结果格式与旧版兼容（pts 里 bulge 全为 0，
      因为弧段已离散成折线）。
    """
    if not dxf_path or not os.path.isfile(dxf_path):
        return []
    # .dwg 经 LibreDWG 转 DXF（带进程内缓存，已转过的图秒回）
    if dxf_path.lower().endswith(".dwg"):
        try:
            from backend.cad_dxf import resolve_dxf
            _dxf = resolve_dxf(dxf_path)
        except Exception:                                   # noqa: BLE001
            _dxf = None
        if not _dxf or not os.path.isfile(_dxf):
            return []
        dxf_path = _dxf
    if dxf_path in _OUTLINE_CACHE:
        return _OUTLINE_CACHE[dxf_path]
    out = []
    try:
        import ezdxf
        from shapely.geometry import LineString
        from shapely.ops import polygonize, unary_union
        doc = ezdxf.readfile(dxf_path)
        msp = doc.modelspace()
    except Exception:                                       # noqa: BLE001
        _OUTLINE_CACHE[dxf_path] = out
        return out

    # ★ 统一收集所有几何图元为折线段
    # 不过滤辅助层！cad_geometry._filter_aux 会踢掉辅助层里的闭合 polyline
    # （实测混油门单门扇画在"++++非产品辅助线"层，被 cad_geometry 过滤掉）——
    # 但 _dxf_closed_outlines 只用于"挑门扇轮廓"，需要所有可能的闭合环。
    # 图层过滤交给上层（渲染/绑定）自行判断。
    segs = []
    try:
        for e in msp:
            t = e.dxftype()

            if t == "LINE":
                try:
                    s = (float(e.dxf.start.x), float(e.dxf.start.y))
                    en = (float(e.dxf.end.x), float(e.dxf.end.y))
                    segs.append(LineString([s, en]))
                except Exception:                          # noqa: BLE001
                    continue

            elif t in ("LWPOLYLINE", "POLYLINE"):
                try:
                    if t == "LWPOLYLINE":
                        _raw = e.get_points("xyb")
                    else:
                        _raw = [(float(v.dxf.location.x), float(v.dxf.location.y),
                                 float(getattr(v, "bulge", 0.0) or 0.0))
                                for v in e.vertices]
                    closed = bool(getattr(e, "closed", False))
                except Exception:                          # noqa: BLE001
                    continue
                if len(_raw) < 2:
                    continue
                # 闭合 polyline 需把首尾顶点也纳入循环（段数 = 顶点数）
                _n = len(_raw)
                _end = _n if closed else _n - 1
                _pts_abs = []    # bulge 展开后的绝对坐标点
                for _i in range(_end):
                    _p1 = _raw[_i]
                    _p2 = _raw[(_i + 1) % _n] if closed else _raw[_i + 1]
                    _b = float(_p1[2]) if len(_p1) > 2 else 0.0
                    _arc_pts = _bulge_arc_points(_p1, _p2, _b, n=16)
                    if _pts_abs and len(_arc_pts) >= 2:
                        _pts_abs.extend(_arc_pts[1:])      # 避免相邻段重复端点
                    elif len(_arc_pts) >= 2:
                        _pts_abs.extend(_arc_pts)
                if len(_pts_abs) >= 2:
                    segs.append(LineString(_pts_abs))

            elif t == "ARC":
                try:
                    cx, cy = float(e.dxf.center.x), float(e.dxf.center.y)
                    r = float(e.dxf.radius)
                    a0 = math.radians(float(e.dxf.start_angle))
                    a1 = math.radians(float(e.dxf.end_angle))
                except Exception:                          # noqa: BLE001
                    continue
                if r < 1e-9:
                    continue
                # ezdxf 角度可能跨越 360°（如 start=350°, end=10° → da=-340°）
                da = a1 - a0
                if da < -math.pi:
                    da += 2 * math.pi                       # 短弧修复
                elif da > math.pi:
                    da -= 2 * math.pi
                _n = max(16, int(abs(da) / math.pi * 16))   # 大弧自适应加密
                pts = [(cx + r * math.cos(a0 + da * i / _n),
                        cy + r * math.sin(a0 + da * i / _n))
                       for i in range(_n + 1)]
                if len(pts) >= 2:
                    segs.append(LineString(pts))

            elif t == "CIRCLE":
                try:
                    cx, cy = float(e.dxf.center.x), float(e.dxf.center.y)
                    r = float(e.dxf.radius)
                except Exception:                          # noqa: BLE001
                    continue
                if r < 1e-9:
                    continue
                ring = [(cx + r * math.cos(2 * math.pi * i / 32),
                         cy + r * math.sin(2 * math.pi * i / 32))
                        for i in range(32)]
                ring.append(ring[0])
                segs.append(LineString(ring))

            elif t == "ELLIPSE":
                try:
                    cx, cy = float(e.dxf.center.x), float(e.dxf.center.y)
                    rx = float(e.dxf.major_axis.x) - cx
                    ry = float(e.dxf.major_axis.y) - cy
                    ratio = float(getattr(e.dxf, "axis_ratio", 1.0) or 1.0)
                except Exception:                          # noqa: BLE001
                    continue
                if abs(rx) < 1e-9 or abs(ry) < 1e-9:
                    continue
                _n = 48
                ring = [(cx + rx * math.cos(2 * math.pi * i / _n)
                         - ry * ratio * math.sin(2 * math.pi * i / _n),
                         cy + rx * math.sin(2 * math.pi * i / _n)
                         + ry * ratio * math.cos(2 * math.pi * i / _n))
                        for i in range(_n)]
                ring.append(ring[0])
                segs.append(LineString(ring))
    except Exception:                                       # noqa: BLE001
        pass

    if not segs:
        _OUTLINE_CACHE[dxf_path] = out
        return out

    # ★ polygonize 析出闭合环（与 cad_geometry._group_contours 同口径）
    try:
        polys = list(polygonize(unary_union(segs)))
    except Exception:                                       # noqa: BLE001
        _OUTLINE_CACHE[dxf_path] = out
        return out

    for p in polys:
        if p.is_empty or p.area < 1e-6:
            continue
        # ★ polygonize 产出的是「带洞多边形」——interior 就是被包围的部件（门扇、窗扇、内隔板）
        # 原来只取 exterior 导致门洞内的门扇/窗扇被漏掉！
        # 1) exterior（外边界，净面积=外框-内洞）
        xs, ys = p.exterior.coords.xy
        minx, maxx = min(xs), max(xs)
        miny, maxy = min(ys), max(ys)
        w, h = maxx - minx, maxy - miny
        if w >= 0.5 and h >= 0.5:
            ext = [(float(c[0]), float(c[1]), 0.0) for c in p.exterior.coords]
            out.append({"pts": ext, "bbox": (minx, miny, maxx, maxy),
                        "w": float(w), "h": float(h),
                        "area": float(p.area),
                        "cx": float((minx + maxx) / 2.0),
                        "cy": float((miny + maxy) / 2.0)})
        # 2) interiors（内洞——独立闭合环，原始面积，就是被包含的部件）
        for hole in (p.interiors or []):
            hx, hy = hole.coords.xy
            h_minx, h_maxx = min(hx), max(hx)
            h_miny, h_maxy = min(hy), max(hy)
            hw, hh = h_maxx - h_minx, h_maxy - h_miny
            if hw < 0.5 or hh < 0.5:
                continue
            # 内洞的面积 ≈ 这个洞口（原始部件）的面积
            try:
                h_area = abs(_poly_area2(list(hole.coords)))
            except Exception:                             # noqa: BLE001
                h_area = float(hw * hh)
            if h_area < 1e-6:
                continue
            h_pts = [(float(c[0]), float(c[1]), 0.0) for c in hole.coords]
            out.append({"pts": h_pts,
                        "bbox": (h_minx, h_miny, h_maxx, h_maxy),
                        "w": float(hw), "h": float(hh),
                        "area": h_area,
                        "cx": float((h_minx + h_maxx) / 2.0),
                        "cy": float((h_miny + h_maxy) / 2.0)})
    _OUTLINE_CACHE[dxf_path] = out
    return out


def _leaf_outline(dxf_path, lw, lh):
    """在 DXF 闭合轮廓里挑最像门扇的那条：bbox 与门扇 (lw,lh) 同向、尺度接近、
    面积最大；凸度弧段占比>0（有弧度/圆角/拱形）加权优先。找不到 → None。"""
    outs = _dxf_closed_outlines(dxf_path)
    if not outs:
        return None
    best, best_score = None, -1.0
    for o in outs:
        w, h = o["w"], o["h"]
        if w < 50 or h < 50:
            continue
        rt = max(lw, lh) / max(1.0, min(lw, lh))
        ro = max(w, h) / max(1.0, min(w, h))
        if abs(rt - ro) / max(1.0, rt) > 0.5:
            continue
        if not (min(lw, lh) * 0.55 <= min(w, h) <= max(lw, lh) * 1.7
                and max(lw, lh) * 0.55 <= max(w, h) <= max(lw, lh) * 1.7):
            continue
        bulged = sum(1 for p in o["pts"] if abs(p[2]) > 1e-3)
        # ★ 2026-10-28：改「面积最大」为「面积最接近目标门扇」—— 旧口径会拿
        #   门洞外框大矩形冒充门扇（895×2390 > 790×2330），真门扇带弧时弧被丢掉。
        #   有 bulge 弧的轮廓加权优先（拱形/圆角门扇）。
        tgt = max(lw * lh, 1.0)
        score = -abs(math.log(max(o["area"], 1.0) / tgt)) + (0.8 if bulged else 0.0)
        if score > best_score:
            best_score, best = score, o
    return best


def _bulge_arc_points(p1, p2, bulge, n=16):
    """把一段 bulge 弧采样成折线点（含端点），直线段(bulge≈0)退化为 [p1,p2]。

    ★ 2026-10-29 修符号 bug（与 cad_dxf._bulge_arc_pts 同根）：原实现
      R = c/(2*sin(θ/2)) 随 bulge 变号 → d*sg 抵消 → 正负 bulge 圆心相同！
      修复：R 恒正（用 |θ| 算），凸向单独由 sign=±1 控制。
    """
    b = float(bulge)
    x1, y1 = p1[0], p1[1]
    x2, y2 = p2[0], p2[1]
    if abs(b) < 1e-4:
        return [(x1, y1), (x2, y2)]
    dx, dy = x2 - x1, y2 - y1
    c = math.hypot(dx, dy)
    if c < 1e-9:
        return [(x1, y1), (x2, y2)]
    abs_theta = abs(4.0 * math.atan(b))        # |θ| 保证 R 恒正
    s = math.sin(abs_theta / 2.0)
    if abs(s) < 1e-9:
        return [(x1, y1), (x2, y2)]
    R = c / (2.0 * s)                           # 正半径
    mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    nx, ny = -dy / c, dx / c                    # 弦左侧法线单位向量
    d = R * math.cos(abs_theta / 2.0)
    sign = 1.0 if b > 0 else -1.0               # 凸向由 sign 单独控制
    cx = mx + nx * d * sign
    cy = my + ny * d * sign
    a1 = math.atan2(y1 - cy, x1 - cx)
    a2 = math.atan2(y2 - cy, x2 - cx)
    if b > 0:
        while a2 < a1:
            a2 += 2 * math.pi
    else:
        while a2 > a1:
            a2 -= 2 * math.pi
    pts = []
    for i in range(n + 1):
        a = a1 + (a2 - a1) * i / n
        pts.append((cx + R * math.cos(a), cy + R * math.sin(a)))
    return pts


def _outline_polygon(outline, lw, lh, n_arc=16):
    """把 DXF 闭合轮廓转成「以中心为原点、按门扇 (lw,lh) 等比缩放」的 2D 多边形点序列
    （XY 平面，X=宽、Y=高，已含弧采样）。返回 [(x,y),...]。lw/lh 为目标门扇尺寸。"""
    if not outline:
        return None
    pts = outline["pts"]
    cx, cy = outline["cx"], outline["cy"]
    ow, oh = outline["w"], outline["h"]
    if ow < 1e-6 or oh < 1e-6:
        return None
    sc = min(lw / ow, lh / oh)                 # 等比缩放，保形状
    poly = []
    m = len(pts)
    for i in range(m):
        p1 = pts[i]
        p2 = pts[(i + 1) % m]
        seg = _bulge_arc_points(p1, p2, p1[2], n_arc)
        for j, (x, y) in enumerate(seg):
            if i > 0 and j == 0:
                continue                       # 避免段间重复点
            poly.append(((x - cx) * sc, (y - cy) * sc))
    return poly


def _base_of(key, sig):
    return os.path.join(OUT_DIR, "%s_%s" % (hashlib.md5(key.encode("utf-8")).hexdigest()[:10], sig))


def _load_meta(base):
    p = base + ".json"
    if not os.path.isfile(p):
        return None
    try:
        with io.open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:                                        # noqa: BLE001
        return None


def _key_hash_of(key):
    """解析记录 key → 产物文件名前缀（与 build 的 base 口径一致）。"""
    return hashlib.md5(str(key or "").encode("utf-8")).hexdigest()[:10]


def _product_suffix(product=""):
    """逐产品出图的后缀；空产品 = 整图。"""
    _p = str(product or "").strip()
    return ("_" + hashlib.md5(_p.encode("utf-8")).hexdigest()[:6]) if _p else ""


def _view_base(key, view, product=""):
    """单个视角的 PNG/meta base；B-Rep 等工程产物改用 _engine_base。"""
    return os.path.join(OUT_DIR, "%s_%s%s"
                        % (_key_hash_of(key), view, _product_suffix(product)))


def _find_layout_meta(key, sig, product="", exclude_view=""):
    """找同一份 BOM/签名的另一视角 meta，复用归一 + AI + 布局结果。

    三个视角以前各自 `_load_meta(<view>.json)`，换了视角必然 miss → 同一份 BOM
    把 normalize_parts / AI 读图 / 柜体布局再跑一遍。这里只在同一 key、同一签名、
    同一产品下扫描其它视角，命中即把布局快照交给 `build` 的「换视角只补渲染」分支。
    """
    for _v in ("iso", "threeview", "explode"):
        if _v == exclude_view:
            continue
        _m = _load_meta(_view_base(key, _v, product))
        if not _m:
            continue
        if str(_m.get("sig") or "") != str(sig or ""):
            continue
        if str(_m.get("version") or "") != ASM_VERSION:
            continue
        if str(_m.get("product") or "") != str(product or ""):
            continue
        if not _m.get("parts") or not _m.get("layout_mode"):
            continue
        return _v, _m
    return "", None


def _engine_base(key, product="", layout_sig="", prefer_existing=True):
    """B-Rep/FreeCAD 的工程产物 base —— 与视角无关，三个视角共用一份。

    旧实现 `<key>_iso.step` / `<key>_threeview.step` 各建一份，几何完全相同却
    重复跑 CadQuery/OCP、重复导出 GLB/HTML。现在优先复用当前布局签名下
    已经存在的任意 `*.brep.json`（兼容老 iso/threeview 产物），否则落到
    `<key>_brep[_product]` 这一个唯一工程 base。
    """
    _canon = os.path.join(OUT_DIR, "%s_brep%s" % (_key_hash_of(key), _product_suffix(product)))
    if not prefer_existing or not layout_sig:
        return _canon
    try:
        from frontend.biz_brep_build import load_brep_meta
        for _f in glob.glob(os.path.join(OUT_DIR, "%s_*%s.brep.json"
                                        % (_key_hash_of(key), _product_suffix(product)))):
            _b = _f[:-len(".brep.json")]
            _m = load_brep_meta(_b) or {}
            if str(_m.get("layout_sig") or "") != str(layout_sig or ""):
                continue
            if _m.get("ok") and os.path.isfile(_m.get("step") or "") \
                    and os.path.isfile(_m.get("stl") or ""):
                return _b
    except Exception:                                        # noqa: BLE001
        pass
    return _canon


def _save_meta(base, meta):
    p = base + ".json"
    # ★ 2026-11-04：在写 iso.json 前注入 ERP 字段映射（源头对齐）
    #   CAD 解析出来的 parts 只有 name/material/group/qty/spec —— 这里统一补 ERP 字典值
    _enrich_erp_fields(meta)
    tmp = "%s.%d.tmp" % (p, os.getpid())
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    try:
        os.replace(tmp, p)
    except OSError:
        pass


def _load_erp_unit_map():
    """读 ERP 单位字典 → {unitname: unitcode}。
    ★ 2026-11-06：改读 SQL Server 的 erp_dict_unit（原 data/erp_dict.db 已废弃）。
    查不到/表为空 → 返回 None（让调用方走默认值），与旧行为一致。"""
    try:
        from business_logic import biz_erp_dict as _dict
        m = _dict.unit_name_to_code()
        return m or None
    except Exception:                                            # noqa: BLE001
        return None


# 单位字段名 → CAD 解析后会产出的中文值（从 unit_dict 查 code；查不到用 fallback）
_CAD_UNIT_CANDIDATES = {
    "部件/标准件": ["个", "PCS", "件", "只", "支", "块"],    # CAD 部件最常用
    "\u96f6\u4ef6/标准件": ["个", "PCS", "件", "只", "支", "块"],  # 旧数据兼容键
    "板件":       ["块", "张", "片", "块"],
    "框架/桁架":   ["套", "件"],
    "材料":       ["米", "公斤", "千克", "吨", "平方米", "M", "KG"],
}


def _enrich_erp_fields(meta):
    """在 meta.parts / meta.products 上注入 ERP 字典字段（源头 BOM 解析就对齐）。

    单位映射优先走 SQLite erp_dict_unit（前端「🔄 同步单位字典」拉的）：
      - 读不到 DB → 用 2026-11-04 从 soonfor.com 反推的硬编码默认值兜底
    """
    if not isinstance(meta, dict): return
    if meta.get("_erp_enriched"): return  # 防缓存复用重复注入
    meta["_erp_enriched"] = True

    # ★ 动态从 SQLite 读 ERP 单位字典
    unit_map = _load_erp_unit_map()  # {funitname: funitcode}
    if unit_map:
        # 按 CAD 常见候选名查 ERP 编码
        def _find_unit_code(candidates):
            for cand in candidates:
                if cand in unit_map: return unit_map[cand]
            return None
        # 部件单位（CAD 解析后部件 qty 的单位通常是"个"）
        ERP_UNIT_PART = _find_unit_code(["PCS", "个", "件", "只"]) or "S99"
        # 板件单位（顶板/背板/侧板是"块"或"张"）
        ERP_UNIT_PANEL = _find_unit_code(["块", "S024"]) or "S024"
        # 框架/成品单位（"套"最常用）
        ERP_UNIT_SET = _find_unit_code(["套", "SET"]) or "SET"
        # 材料单位（长度）
        ERP_UNIT_LEN = _find_unit_code(["米", "M"]) or "M"
        # 材料单位（重量）
        ERP_UNIT_WT = _find_unit_code(["公斤", "KG", "千克"]) or "KG"
    else:
        # 兜底默认值（2026-11-04 实测 soonfor.com Pt 表 643 条反推）
        ERP_UNIT_PART = "S99"   # CAD「PCS」→ ERP funitcode "S99"
        ERP_UNIT_PANEL = "S024" # CAD「块」→ ERP funitcode "S024"
        ERP_UNIT_SET = "SET"    # CAD「套」→ ERP funitcode "SET"
        ERP_UNIT_LEN = "M"
        ERP_UNIT_WT = "KG"

    ERP_BUS = "SET"       # ERP 交易单位（Pt 表 476/643 用 SET）
    ERP_SRC = "1"         # 1=自制
    ERP_PUR = "P"         # fPurFlag 订单别需求分析
    ERP_STD_TO_BUS = 1

    # 部件名 → 分类编码（fSortCode）
    SORT_MAP = [
        (("承重柱", "侧柱", "钢柱", "柱顶支撑管", "柱", "桁架", "屋架"), "T1"),
        (("斜梁", "屋檐方管", "屋面方管", "梁", "屋面交叉支撑", "框架"), "102001"),
        (("底板", "基座", "边墙基座", "山墙基座"), "T1"),
        (("标准件", "螺丝", "螺栓", "垫片", "紧固件", "六角", "螺母"), "Z"),
    ]
    # 材质 → ERP 材质编码（fRmQltCode）
    MAT_MAP = [
        ("方管", "FG"),
        ("钢板", "GB"),
        ("角钢", "JG"),
        ("标准件", "ST"),
        ("钢管", "FG"),
    ]

    parts = meta.get("parts") or []
    for p in parts:
        if not isinstance(p, dict): continue
        # fSortCode（按部件名关键词）
        p["erp_sort_code"] = ""
        for kws, code in SORT_MAP:
            if any(k in str(p.get("name", "")) for k in kws):
                p["erp_sort_code"] = code
                break
        # fRmQltCode（材质编码）
        mat = str(p.get("material", ""))
        p["erp_material_code"] = ""
        for kw, code in MAT_MAP:
            if kw in mat:
                p["erp_material_code"] = code
                break
        # ★ 单位按 group 动态选（从 SQLite unit_map 查 ERP 编码）
        group = str(p.get("group", ""))
        name = str(p.get("name", ""))
        if group in ("五金", "标准件", "配件") or any(k in name for k in ["螺栓","螺丝","六角","螺母","垫片"]):
            p["erp_std_unit"] = ERP_UNIT_PART
        elif group in ("板件", "板材", "板") or any(k in name for k in ["板", "背板", "侧板", "顶板", "底板"]):
            p["erp_std_unit"] = ERP_UNIT_PANEL
        elif group in ("部件", "制品"):
            # 框架类 → SET，其余 → PCS
            if any(k in name for k in ["框架", "屋架", "桁架"]):
                p["erp_std_unit"] = ERP_UNIT_SET
            else:
                p["erp_std_unit"] = ERP_UNIT_PART
        else:
            p["erp_std_unit"] = ERP_UNIT_PART
        # 统一 ERP 字段（源头对齐）
        p["erp_business_unit"] = ERP_BUS
        p["erp_src_type"] = ERP_SRC
        p["erp_pur_flag"] = ERP_PUR
        p["erp_std_to_bus_unit"] = ERP_STD_TO_BUS
        # goods_type 3=部件 4=标准件
        if group in ("五金", "标准件") or any(k in name for k in ["螺栓","螺丝","六角","螺母"]):
            p["erp_goods_type"] = "4"  # 标准件
        else:
            p["erp_goods_type"] = "3"  # 部件

    # products 注入 ERP 字段（成品单位用 SET）
    prods = meta.get("products") or []
    for prod in prods:
        if not isinstance(prod, dict): continue
        prod["erp_std_unit"] = ERP_UNIT_SET     # 成品：套
        prod["erp_business_unit"] = ERP_BUS
        prod["erp_src_type"] = ERP_SRC
        prod["erp_pur_flag"] = ERP_PUR
        prod["erp_std_to_bus_unit"] = ERP_STD_TO_BUS
        prod["erp_goods_type"] = "1"             # 成品
        prod["erp_sort_code"] = ""               # 成品 sort_code ERP 字典没配 → 空串过滤
    meta["erp_synced_at"] = int(time.time())


def _gc(keep=30):
    """按 meta 文件 mtime 保留最近 N 套，其余整套删除（防导出目录无限增长）。"""
    try:
        metas = [os.path.join(OUT_DIR, f) for f in os.listdir(OUT_DIR)
                 if f.endswith(".json") and not f.endswith(
                     (".geom.json", ".brep.json", ".brep.constraints.json"))]
    except OSError:
        return
    metas.sort(key=lambda p: os.path.getmtime(p) if os.path.isfile(p) else 0, reverse=True)
    for p in metas[keep:]:
        base = p[:-5]
        # .brep.json / .brep.constraints.json 不在 _FILE_EXT 里（避免被当成 meta 扫到），
        # 但它们同样带 base 前缀，淘汰旧套时必须一并删，否则会永久残留。
        for ext in _FILE_EXT + (".brep.json", ".brep.constraints.json"):
            fp = base + ext
            try:
                if os.path.isfile(fp):
                    os.remove(fp)
            except OSError:
                pass


def _render_note(meta):
    """图底口径：BOM 驱动 / AI 读图推测 / 混合，三种来源必须说清楚。"""
    mode = meta.get("layout_mode")
    if mode == "bunk":
        return ("上下铁架床：按 BOM 真实管件规格建 4 根立管、上下床框、44 根床板横管与护栏；"
                "包装/五金/螺丝不参与建模，缺尺寸件不臆造。")
    if mode == "struct":
        return ("BOM 无明细 → 结构由 AI 读总装图推测（仅供示意，不改 BOM）；"
                "图上读不到的细节未建模。")
    if mode == "hybrid":
        return ("结构件按总装图 + BOM 推定，软包层按 BOM 叠放（仅供示意，不改 BOM）；"
                "缺尺寸件未建模。")
    if mode == "lidbox":
        return ("柜体/翻转盖板按 BOM 尺寸，软包靠背按图纸分格与高度推定"
                "（仅供示意，不改 BOM）；缺尺寸件未建模。")
    if mode == "door":
        return ("门类图纸：门框（竖套×2 + 横套）× 门扇按 BOM 规格确定性搭建；"
                "门扇正面轮廓取自源图闭合轮廓（含 bulge 弧段）；缺厚度件按相邻件推定。")
    if mode == "cabinet":
        # ★ 2026-10-30：整装订单的柜体骨架常由 AI 从明细推断（BOM 里叫「见光板/
        #   柜体板件」，名称推不出侧/顶/底板）——必须在图底如实说清来源。
        _sk = meta.get("ai_skeleton") or {}
        _n_ai = sum(1 for b in (meta.get("parts") or []) if b.get("ai"))
        _n_sch = sum(1 for b in (meta.get("parts") or []) if b.get("schematic"))
        _sch = ("；%d 件配件按图纸标注+常规截面示意（不改 BOM）" % _n_sch
                if _n_sch else "")
        _head = ("%d 件缺尺寸未建模 · " % len(meta.get("missing") or [])
                 if meta.get("missing") else "")
        if _sk.get("ok"):
            return (_head + "按产品分组建柜；外形与缺失的侧/顶/底/背板由 AI 从 BOM 明细推断"
                    "（冷灰色为 AI 骨架 %d 件，仅供示意，不改 BOM）；板件尺寸取自 BOM%s。"
                    % (_n_ai, _sch))
        _dimtxt = ("尺寸全部取自 BOM 确认净尺寸（%d 件），未调模型读图/补尺寸"
                   % int(meta.get("dims_bom_n") or 0)
                   if meta.get("dims_basis") else "板件尺寸取自 BOM")
        return _head + ("按产品分组建柜：侧/顶/底/背/层/门/抽 位置按板件名称角色确定性推定"
                        "（BOM 驱动，仅供示意）；%s；缺尺寸件不建模%s。"
                        % (_dimtxt, _sch))
    if mode == "sofa":
        # ★ 2026-11-06：这类图 BOM 全是规格串（无「腿/横档/座板」语义），
        #   角色靠尺寸形态判定 —— 图底必须说清「哪些是推测的」。
        _head = ("%d 件缺尺寸未建模 · " % len(meta.get("missing") or [])
                 if meta.get("missing") else "")
        return (_head + "管框座模块：腿/座框/座面板按 BOM 管长与截面形态判定摆位，"
                        "座面板条按板宽沿座深均分（条数不足时按同规格补铺，不改板宽）；"
                        "平簧层为示意图（BOM 数量见图纸明细）；仅供示意，不改 BOM。")
    if mode == "soft_sofa":
        _head = ("%d 件缺尺寸未建模 · " % len(meta.get("missing") or [])
                 if meta.get("missing") else "")
        return (_head + "软体沙发：产品级品类判为沙发，座垫/靠背/扶手按 BOM 数量与产品外形包络摆位；"
                        "框架只画座面以下承托体，靠背高度收敛到外形内；"
                        "原料行（胶合板等）不建盒、不改 BOM。")
    if mode == "frame3d":
        # ★ 2026-11-03（用户口径「产生示意图按三维重建的逻辑走」）：摆位来自同一份装配核心，
        #   柱位/屋面/五金数量都是图纸规则算出来的，图底必须说清哪些尺寸是示意值。
        _fr = meta.get("frame_ref") or {}
        _rf = meta.get("roof_ref") or {}
        _hw = meta.get("hardware") or []
        _n_ai = sum(1 for b in (meta.get("parts") or []) if b.get("ai"))
        _head = ("%d 件缺尺寸未建模 · " % len(meta.get("missing") or [])
                 if meta.get("missing") else "")
        return (_head + "按图纸规则摆位（与三维重建同一份装配）：%s 榀柱位、%d 根斜梁 / %d 根檩条双坡；"
                        "五金 %d 种按图纸数量；图面未标尺寸的配件 %d 件借同图截面示意。"
                        % (_fr.get("frames") or "?", int(_rf.get("rafters") or 0),
                           int(_rf.get("purlins") or 0), len(_hw), _n_ai))
    head = ("%d 件缺尺寸未建模 · " % len(meta.get("missing") or [])
            if meta.get("missing") else "")
    return head + "示意图由 BOM 尺寸驱动；缺尺寸件不建模（不臆造）；几何细节以 DWG 为准。"


# ── 主入口 ─────────────────────────────────────────────────────────
# ── 布局：定制柜体「按板件角色建盒」────────────────────────────────────
# 普通柜体 BOM 明细齐全，旧链路却走 depth 分层货架排布（_layout_product→_shelf），
# 把侧/顶/底/背板像货架一样平铺，根本不成「柜子」。本组函数在 BOM 尺寸准确的前提下，
# 用「板件角色（侧/顶/底/背/层/门/抽）+ 朝向」把柜体重建为真实盒体；
# 角色优先来自大模型读图理解（ai_cabinet_understand），理解不到则回退名称判定。
_CABINET_PROMPT = """你是资深定制家具结构工程师。这是一份定制柜体的 CAD 总装图（含三视图/轴测图与尺寸标注）。
已知该柜体 BOM 板件清单如下（名称 - 规格mm）：
%s
请理解该柜体的真实装配结构，输出 JSON（不要代码块、不要解释）：
{
  "W": 柜体总宽(mm), "D": 柜体总深(mm), "H": 柜体总高(mm),
  "panels":[{"name":"与BOM一致的名称","role":"side/top/bottom/back/shelf/door/drawer/kick/trim/other","orient":"flat/upright/facefront","note":"依据"}]
}
铁律：
1) W/D/H 按图纸外框实测，单位 mm，读不到填 null，绝不编造；
2) role 取值：side(左右侧板/中立板)、top(顶板/台面/顶封板)、bottom(底板/底封板)、back(背板)、shelf(层板/活层/搁板)、door(门板)、drawer(抽面/抽前板/抽后板/抽侧板/抽底板/抽屉框)、kick(踢脚/脚)、trim(收口/封板)、other；
3) orient：flat=平放薄板(厚在Z)、upright=立板(长边竖直)、facefront=正面朝外的门/抽面；
4) 只输出 BOM 中存在的板件，数量须与 BOM 一致；name 必须与上面清单完全一致；
5) 只输出 JSON。
"""


_CAB_ROLE = [
    # ★ 配件类（2026-11-23）：隔板托/灯带/连接铁片在 BOM 里常只有名称、
    #   数量或长度，没有完整三轴尺寸。这里先认角色，尺寸由
    #   `_accessory_schematic()` 按「图纸标注 + 常规截面示意」补；
    #   不写回 BOM，只在三维预览里显示。
    ("隔板托", "support"), ("层板夹", "support"),
    ("灯带", "led"), ("灯条", "led"),
    ("连接铁片", "plate"), ("预埋件", "plate"), ("预埋五金", "plate"),
    # ★ 柜体功能五金（2026-11-24）：铰链/门吸挂门侧、拉手在门前缘、滑轨归抽屉、
    #   柜脚归踢脚、角码/三合一归连接件贴片。
    ("铰链", "support"), ("合页", "support"), ("门吸", "support"),
    ("滑轨", "drawer"), ("导轨", "drawer"),
    ("底脚", "kick"), ("脚垫", "kick"), ("脚钉", "kick"), ("调节脚", "kick"), ("可调脚", "kick"),
    ("三合一", "plate"), ("角码", "plate"), ("连接件", "plate"), ("吊码", "plate"),
    ("拉手", "other"),
    # ★ 抽屉类必须排在通用「侧板/底板/背板」之前：否则「抽侧板」会先命中「侧板」、
    # 「抽底板」会先命中「底板」，被错判成柜体侧/底板而非抽屉件。
    ("抽面", "drawer"), ("抽屉面", "drawer"),
    ("抽前板", "drawer"), ("抽后板", "drawer"), ("抽侧板", "drawer"),
    ("抽底板", "drawer"), ("拖底", "drawer"), ("抽屉框", "drawer"),
    # ★ 2026-10-31：「抽屉侧板/抽屉底板」带「屉」字，旧关键字匹配不到 → 被当成
    #   柜体侧板/底板摆成中立板（次卧衣柜凭空多出 4 片立板）。补全抽屉件关键字。
    ("抽屉侧板", "drawer"), ("抽屉底板", "drawer"), ("抽屉后板", "drawer"),
    # ★ 2026-11-26（B12217 三视图）：BOM 把抽屉做成**一个组合件**
    #   「抽屉盒(侧板/底板/背板)」，旧规则先命中括号里的「背板」→ 判成柜体背板，
    #   3 个抽屉盒被当背板沿宽拼接，柜宽撑到 2045（图纸 1500）、盒子甩到柜外。
    #   含「抽屉」的整件先整体归抽屉，不许被括号里的子件名劫持。
    ("抽屉", "drawer"),
    ("背板", "back"), ("后背", "back"),
    ("顶板", "top"), ("顶封板", "top"), ("台面", "top"), ("台面板", "top"),
    ("底板", "bottom"), ("底封板", "bottom"), ("底座", "bottom"),
    ("侧板", "side"), ("中立板", "side"), ("中竖板", "side"), ("竖板", "side"),
    ("中隔板", "side"), ("立板", "side"),
    ("层板", "shelf"), ("活层", "shelf"), ("搁板", "shelf"),
    ("见光板", "side"), ("见光", "side"),
    ("门板", "door"), ("柜门", "door"),
    # ★ 2026-11-26（B12217 三视图）：软包床靠的「软包衬板 497×570×18」是贴在
    #   正面的三块软包单元，旧规则判成 other → 平铺在柜底（宽 570 深 250 厚 18），
    #   三维里成了一块躺着的板。按面板（门面）角色竖立、沿宽横排。
    ("软包", "door"), ("衬板", "door"),
    ("踢脚", "kick"), ("脚", "kick"),
    ("收口", "trim"), ("封板", "trim"), ("顶线", "trim"), ("面板", "top"),
]


def _classify_role(name, part_no=None):
    n = "%s|%s" % (name or "", part_no or "") if part_no else (name or "")
    # ★ 2026-11-24：BOM 名称常带空格/换行（`门 板`、`背 板`、`层 板`）——去空白后再认角色，
    #   否则这类真板件会被当成 other 摊平（实测 test001 的门/背板被画成柜深厚的砖块）。
    n = re.sub(r"\s+", "", n)
    for kw, role in _CAB_ROLE:
        if kw in n:
            return role
    return "other"


def _cab_size(raw, role):
    """[max,min,thk] + 角色 → [x=宽, y=进深, z=高]（z 向上）。
    · side：立板（厚在X、进深在Y、高在Z）
    · top/bottom/shelf/trim：平放（宽X、进深Y、厚Z）
    · back/door/drawer：立壁/门面（宽X、厚Y、高Z）
    ★ 2026-10-30 修复：back/door/drawer 原写 [a, c, b] —— 把最长边(a)当宽度、
      最短边(b)当高度，门板直接躺倒（1876×390 的门变成 1876宽×390高），
      柜体高度只能取到 390，整张示意图摊平成一条。正确是 [b, c, a]：
      短边=宽、厚=厚、长边=高。
    """
    if not raw or len(raw) < 3:
        return None
    a, b, c = [float(v) for v in raw[:3]]   # max, min, thk
    if a <= 0 or b <= 0 or c <= 0:
        return [a, b, c]
    if role == "side":
        return [c, b, a]
    # ★ 2026-10-31（WPDZ 次卧衣柜/鞋柜）：踢脚线「60x782x18」、顶线「50x600x18」的
    #   第一位是**高度**、第二位是长度 —— 旧实现把 60 当进深、18 当高度，柜脚只剩
    #   18mm 一条薄片。踢脚/顶线统一按「长度X / 厚度Y / 高度Z」摆放。
    if role in ("kick", "trim"):
        return [a, c, b]
    if role in ("top", "bottom", "shelf"):
        return [a, b, c]
    # ★ 2026-11-26（用户实报「又出现跟 PDF 不一致的形状」）：这里只做「厚=c 固定」的
    #   粗排；长边到底横铺还是竖立，由布局端 `face_size` 拿柜体 W/H 联合判定。
    #   B12217 背板 1464×800×5 曾按门扇口径排成「宽 800 × 高 1464」，柜高从 828 顶到
    #   1464、顶板与中隔板一起悬空 —— 示意图/交互三维同时错。
    if role in ("back", "door", "drawer"):
        return [b, c, a]
    return [a, b, c]


def _cabinet_core_roles_complete(parts):
    """柜体侧/顶/底/背四类核心板都已存在 → 不需要再让 AI 猜骨架。

    否则真实板件已经齐全时仍调一次 16k-token 的骨架推理，既会重复补出
    同名 AI 板（旧逻辑的 K03/通用两套里就叠着 5 块 AI 骨架），又把预览
    卡在模型排队。这里只跳过“骨架”；AI 补缺仍按原逻辑只补空白尺寸。
    """
    ps = [p for p in (parts or []) if p.get("size")]
    roles = {_classify_role(p.get("name")) for p in ps}
    return all(r in roles for r in ("side", "top", "bottom", "back"))


def _is_cabinet(parts):
    """BOM 是否像「定制柜体」（有侧/顶/底/背等箱体板件）。"""
    ps = [p for p in (parts or []) if p.get("size")]
    if len(ps) < 4:
        return False
    role_cnt = sum(1 for p in ps if _classify_role(p.get("name")) != "other")
    has_box = any(_classify_role(p.get("name")) in ("side", "top", "bottom", "back")
                  for p in ps)
    return role_cnt >= 3 and has_box


def ai_cabinet_understand(rec, parts, log=None, timeout=90):
    """柜体 BOM 明细齐全，但需「理解结构」才能正确建盒：让 VLM 读总装图，
    给出柜体外形 W/D/H 与每个板件的角色/朝向（修正 _guess_orient 的误判）。
    返回 {ok, env:{W,D,H}, roles:{name:role}, orients:{name:orient}, reason, model, image}。
    解析不到足够信息 → ok=False（调用方回退名称角色确定性建盒）。"""
    log = log or (lambda *_: None)
    img = _drawing_image(rec)
    if not img:
        return {"ok": False, "env": None, "roles": {}, "orients": {},
                "reason": "无可用图纸图片", "model": "", "image": ""}
    client, model, err = _build_ai_client(None)
    if client is None:
        return {"ok": False, "env": None, "roles": {}, "orients": {},
                "reason": err or "VLM 未配置", "model": "", "image": ""}
    client = _client_with_timeout(client, timeout)
    bom = "\n".join("- %s（%s）" % (p.get("name") or "?", p.get("spec") or "")
                    for p in parts if p.get("size"))
    pic = _vlm_image_part(img)
    if pic is None:
        return {"ok": False, "env": None, "roles": {}, "orients": {},
                "reason": "读取图纸图片失败：%s" % img, "model": "", "image": img}
    log("🤖 柜体结构理解：AI 读总装图确定外形与板件角色（%s）" % os.path.basename(img))
    msgs = [{"role": "user", "content": [
        {"type": "text", "text": (_CABINET_PROMPT % bom)},
        pic,
    ]}]
    kw = dict(model=model, messages=msgs, max_tokens=3000, temperature=0.0)
    try:
        try:
            resp = client.chat.completions.create(
                **kw, extra_body=_no_think())
        except TypeError:
            resp = client.chat.completions.create(**kw)
        raw = (resp.choices[0].message.content or "") if resp and resp.choices else ""
    except Exception as e:                       # noqa: BLE001
        return {"ok": False, "env": None, "roles": {}, "orients": {},
                "reason": "%s: %s" % (type(e).__name__, str(e)[:160]),
                "model": model, "image": img}
    try:
        from common.json_utils import extract_json
        data = extract_json(raw) or {}
    except Exception:                            # noqa: BLE001
        data = {}
    env = None
    W, D, H = _num(data.get("W")), _num(data.get("D")), _num(data.get("H"))
    if W and D and H:
        env = {"W": float(W), "D": float(D), "H": float(H)}
    roles, orients = {}, {}
    for it in (data.get("panels") or []):
        if not isinstance(it, dict):
            continue
        nm = str(it.get("name") or "").strip()
        if not nm:
            continue
        r = str(it.get("role") or "").strip().lower()
        if r in ("side", "top", "bottom", "back", "shelf", "door",
                 "drawer", "kick", "trim", "other"):
            roles[nm] = r
        o = str(it.get("orient") or "").strip().lower()
        if o in ("flat", "upright", "facefront", "backwall"):
            orients[nm] = o
    if not env and not roles:
        return {"ok": False, "env": None, "roles": {}, "orients": {},
                "reason": "AI 未返回可用结构（外形/板件角色均缺失）",
                "model": model, "image": img}
    log("🤖 柜体结构理解：外形 %s · 角色 %d 件（仅供示意，不改 BOM）"
        % (("%gx%gx%g" % (W, D, H)) if env else "推导", len(roles)))
    return {"ok": True, "env": env, "roles": roles, "orients": orients,
            "reason": "", "model": model, "image": img}


# ── AI 骨架推断（P1：无图纸也能让 AI 参与，不依赖 VLM 读图）───────────
_AI_SKEL_PROMPT = """你是定制家具结构工程师。下面是一份整装订单里按产品分组的 BOM 明细。

重要前提：
· 规格串形如「1876*390*3」，第三个数是**数量**不是厚度（厚度未标按 18mm 计）；
· 名称里的数字就是尺寸（mm）；同一产品的多块门板按开向分组；
· 这些明细同属一个订单，但**分属不同产品**，请分别判断。

任务：为每个产品推断「柜体骨架」，用于画三维示意图（不写回 BOM）：
1) env：柜体外形 W(宽) D(深) H(高)，单位 mm。
   - 有侧板/立板 → H 取其长边、D 取其短边；
   - 只有门板 → H 取该产品门板的最长边；W 取该产品所有门板宽度之和（不是单块）；
   - 柜子不能比明细里最大的板件还小。
2) missing：BOM 里**没有**、但画柜体必需的结构板，只能从 side(左右侧板)、top(顶板)、
   bottom(底板)、back(背板) 中选；BOM 已有对应件（名称含侧板/立板/顶板/底板/背板）就不要列。
3) **每个产品都必须给出 env**（粗略也行，按最大板件推）；只有明细完全无法判断才省略，
   禁止返回空数组。
4) 只输出 JSON，不要解释、不要代码块：
{"products":[{"name":"GEN-01","env":{"W":2390,"D":600,"H":2400},
  "missing":["side","top","bottom","back"]}]}

BOM 明细：
%s
"""


def _skeleton_bom_text(groups, limit=10):
    """把分组后的 BOM 压成紧凑清单。

    每产品**只给最大的 limit 件**（面积降序）—— 推理模型的思考 token 会吃满
    max_tokens，明细一多正文就为空（WPDZ 实测：4 件/批全空、2 件/批才出）。
    最大的板件恰好是判断柜高/宽/深的关键（侧板、门板、台面）。
    """
    lines = []
    for prod in sorted(groups):
        ps = sorted(groups[prod],
                    key=lambda p: -((p.get("size") or [0, 0, 0])[0]
                                    * (p.get("size") or [0, 0, 0])[1]))
        lines.append("【%s】（共 %d 件，下列为最大 %d 件）"
                     % (prod, len(ps), min(limit, len(ps))))
        for p in ps[:limit]:
            sz = p.get("size")
            sz_s = ("%gx%gx%g" % tuple(sz[:3])) if sz else "?"
            lines.append("- %s | %s | 数量%s | 尺寸%s"
                         % (p.get("name") or "?", p.get("spec") or "-",
                            p.get("qty") or 1, sz_s))
        if len(ps) > limit:
            rest = "、".join(str(p.get("name") or "?")[:10] for p in ps[limit:limit + 3])
            lines.append("  …另有 %d 件（%s 等）" % (len(ps) - limit, rest))
    return "\n".join(lines)


def ai_cabinet_skeleton(parts, model=None, log=None, timeout=90):
    """LLM 从 BOM 明细推断「柜体骨架」：每产品的外形 + 缺失的结构板。

    与 `ai_cabinet_understand` 的区别：**不需要图纸图片**。整装订单的图框
    常常不可访问（WPDZ 实测 img_dir 不在工作区），而仅靠 BOM 规则又推不出
    「侧板/顶板/底板」——名称写成「见光板」「柜体板件」，角色判定落空，
    于是柜子只剩门板悬空。这里让 LLM 补这一步。

    返回 {ok, per_product:{prod:{env,missing}}, reason, model}。
    结果只用于示意图骨架，不写回 BOM，界面标注「AI 骨架」。
    """
    log = log or (lambda *_: None)
    groups = {}
    for p in (parts or []):
        if not p.get("size"):
            continue
        groups.setdefault(str(p.get("product") or "").strip() or "柜体", []).append(p)
    if not groups:
        return {"ok": False, "per_product": {}, "reason": "没有可建模的部件"}
    client, mdl, err = _build_ai_client(model)
    if client is None:
        return {"ok": False, "per_product": {}, "reason": err or "VLM 未配置",
                "model": ""}
    client = _client_with_timeout(client, timeout)

    out, last_err = {}, ""
    names = sorted(groups)
    for i in range(0, len(names), 1):            # 每次 1 个产品：推理模型的思考 token
        batch = {k: groups[k] for k in names[i:i + 1]}   # 会吃满上限，多产品批正文为空
        log("🤖 AI 推断柜体骨架：%s" % "、".join(sorted(batch)))
        msgs = [{"role": "user",
                 "content": _AI_SKEL_PROMPT % _skeleton_bom_text(batch)}]
        kw = dict(model=mdl, messages=msgs, max_tokens=16000, temperature=0.0)
        data, raw, resp = {}, "", None
        # ★ 2026-10-30（WPDZ GEN-01 实测）：推理模型偶发把 16000 token 全用在思考上
        #   （finish=length、正文为空）→ 同一请求原样再试一次基本都能出 JSON。
        for _try in range(2):
            try:
                try:
                    resp = client.chat.completions.create(
                        **kw, extra_body=_no_think())
                except TypeError:
                    resp = client.chat.completions.create(**kw)
                raw = (resp.choices[0].message.content or "") if resp and resp.choices else ""
            except Exception as e:                # noqa: BLE001
                last_err = "%s: %s" % (type(e).__name__, str(e)[:160])
                log("⚠ AI 骨架推断失败：%s" % last_err)
                continue
            try:
                from common.json_utils import extract_json
                data = extract_json(raw) or {}
            except Exception:                     # noqa: BLE001
                data = {}
            if isinstance(data, dict) and data.get("products"):
                break
            _fr = getattr(resp.choices[0], "finish_reason", "?") if (resp and resp.choices) else "?"
            _tk = getattr(getattr(resp, "usage", None), "completion_tokens", "?")
            log("⚠ AI 骨架原始响应不可解析（finish=%s tokens=%s）：%r"
                % (_fr, _tk, (raw or "")[:200]))
        if not (isinstance(data, dict) and data.get("products")):
            continue
        for it in (data.get("products") or []):
            if not isinstance(it, dict):
                continue
            nm = str(it.get("name") or "").strip()
            if nm not in batch:
                continue
            env = it.get("env") or {}
            W, D, H = _num(env.get("W")), _num(env.get("D")), _num(env.get("H"))
            if not (W and D and H) or not _sane([W, D, H]):
                continue
            miss = [str(x).strip().lower() for x in (it.get("missing") or [])]
            miss = [m for m in miss if m in ("side", "top", "bottom", "back")]
            out[nm] = {"env": {"W": float(W), "D": float(D), "H": float(H)},
                       "missing": sorted(set(miss))}
    if not out:
        return {"ok": False, "per_product": {},
                "reason": last_err or "AI 未返回可用骨架", "model": mdl}
    log("🤖 AI 骨架：%d 个产品（%s）· 仅供示意图，不改 BOM"
        % (len(out), "、".join("%s→%s" % (k, "/".join(v["missing"]) or "无缺失")
                              for k, v in sorted(out.items()))))
    return {"ok": True, "per_product": out, "reason": "", "model": mdl}


def _ai_shared(kind, cache_key, fn, log=None, wait_label="AI 结果", timeout=180):
    """三维链路共用一次 AI 结果（进程内单飞）。

    `_INFLIGHT` 只按 (BOM 签名, view) 去重，iso/explode/threeview 是三个 key，
    同一份 BOM 的 ai_structure / ai_cabinet_understand / ai_supplement / 骨架
    会被并发各调一次。这里按 `kind + 签名` 做单飞：第一个视角真实调模型，
    其余视角等同一结果；成功长期复用，失败短期复用。
    """
    log = log or (lambda *_: None)
    ck = "%s|%s" % (str(kind or "ai"), str(cache_key or ""))
    now = time.time()
    with _AI_SKEL_LOCK:
        hit = _AI_SKEL_CACHE.get(ck)
        if hit:
            ts, cached = hit
            if cached.get("ok") or (now - ts) < _AI_SKEL_FAIL_TTL:
                log("♻ 复用%s结果（同一份 BOM 的另一视角已完成）" % wait_label)
                return cached
        ev = _AI_SKEL_INFLIGHT.get(ck)
        leader = ev is None
        if leader:
            ev = threading.Event()
            _AI_SKEL_INFLIGHT[ck] = ev

    if not leader:
        log("⏳ 同一份 BOM 的%s正在计算，等待另一视角复用…" % wait_label)
        ev.wait(timeout=timeout)
        with _AI_SKEL_LOCK:
            hit = _AI_SKEL_CACHE.get(ck)
        if hit:
            log("♻ 复用%s结果（等待结束）" % wait_label)
            return hit[1]
        return {"ok": False, "reason": "同一份 BOM 的%s等待超时" % wait_label}

    try:
        try:
            res = fn()
        except Exception as e:                              # noqa: BLE001
            res = {"ok": False, "reason": "%s: %s"
                   % (type(e).__name__, str(e)[:160])}
        with _AI_SKEL_LOCK:
            _AI_SKEL_CACHE[ck] = (time.time(), res)
        return res
    finally:
        with _AI_SKEL_LOCK:
            _AI_SKEL_INFLIGHT.pop(ck, None)
        ev.set()


def _ai_cabinet_skeleton_shared(cache_key, parts, model=None, log=None):
    """三个视角共用一次 AI 骨架推断（进程内单飞）。"""
    return _ai_shared("skel", cache_key,
                      lambda: ai_cabinet_skeleton(parts, model=model, log=log),
                      log=log, wait_label="AI 骨架")


def _ai_structure_shared(cache_key, rec, log=None):
    """三个视角共用一次 AI 读图补结构。"""
    return _ai_shared("struct", cache_key,
                      lambda: ai_structure(rec, log=log),
                      log=log, wait_label="AI 读图结构")


def _ai_cabinet_understand_shared(cache_key, rec, parts, log=None):
    """三个视角共用一次柜体结构理解。"""
    return _ai_shared("cab-under", cache_key,
                      lambda: ai_cabinet_understand(rec, parts, log=log),
                      log=log, wait_label="柜体结构理解")


def _ai_supplement_shared(cache_key, parts, model=None, log=None):
    """三个视角共用一次 AI 补缺。"""
    return _ai_shared("supplement", cache_key,
                      lambda: ai_supplement(parts, model=model, log=log),
                      log=log, wait_label="AI 补缺")


def _skel_box(name, size, pos):
    """AI 骨架盒：只用于示意图；冷灰配色 + ai=True，与 BOM 件明确区分。"""
    return {"id": "ai:" + name, "name": name, "spec": "AI 骨架（示意图）",
            "spec_translated": "", "material": "", "group": "AI骨架",
            "color": "#9fb0bd", "qty": 1,
            "size": [float(v) for v in size],
            "pos": [float(v) for v in pos],
            "depth": 9, "ai": True, "product": ""}


def _cab_raw(p):
    r = p.get("raw")
    if isinstance(r, (list, tuple)) and len(r) >= 3 and all(_num(x) for x in r[:3]):
        return [float(x) for x in r[:3]]
    s = p.get("size") or []
    if len(s) >= 3 and all(_num(x) for x in s):
        vs = sorted(s, reverse=True)
        return [vs[0], vs[1], vs[2]]
    return None


def _drawing_envs(rec):
    """从 assemblies 的 spec 取「图框几何补强」量出来的每个产品外形。

    ★ 2026-10-31（用户实报：三维跟图纸不匹配）：cad_recognize 会把每张总装图的
      外框尺寸写进 assemblies[].spec（WPDZ 实测 GEN-02 1850x2445x600 /
      GEN-03 860x600x2230 / GEN-04 2450x1000x400 / GEN-06 1400x2400x500）。
      这是图纸本身量出来的，比 AI 从 BOM 猜的外形可靠；三维布局却一直没吃它，
      六套柜子里有三套被 AI 统一猜成 1850×600×2445。
    三值轴序各家不一（W×H×D / W×D×H 都见过）→ 这里只取原始三元组，
    轴向交给 `_fit_env_triple` 按板件推的外形对齐。
    """
    out = {}
    for a in (rec.get("assemblies") or []):
        pp = str(a.get("product_prefix") or a.get("product") or "").strip()
        if not pp or pp == "通用":
            continue
        vals = re.findall(r"\d+(?:\.\d+)?", str(a.get("spec") or ""))
        if len(vals) < 3:
            continue
        try:
            triple = [float(v) for v in vals[:3]]
        except ValueError:
            continue
        if min(triple) < 50 or max(triple) > 20000:
            continue
        out.setdefault(pp, triple)
    return out


def _fit_env_triple(vals, base=None):
    """把图纸量出的三值对齐成 {W,D,H}（六种轴序都试，取最合理的一档）。

    base 有值（板件推出的外形可信）时按「跟板件最接近」打分；没有时靠柜体先验
    （进深 250~900、高 800~3500）。仅负责对齐轴序，是否采用由调用方按容差决定。
    """
    if isinstance(vals, dict):
        try:
            return {k: float(vals[k]) for k in ("W", "D", "H")}
        except (KeyError, TypeError, ValueError):
            return None
    try:
        a, b, c = [float(v) for v in vals[:3]]
    except (TypeError, ValueError):
        return None
    if min(a, b, c) <= 0:
        return None
    best = None
    for W, D, H in ((a, b, c), (a, c, b), (b, a, c), (b, c, a), (c, a, b), (c, b, a)):
        score = 0.0
        if base:
            for ax, v in (("W", W), ("D", D), ("H", H)):
                bv = float(base.get(ax) or 0)
                if bv:
                    score += min(abs(v - bv) / bv, 1.5)
        score += max(0.0, D - 900.0) / 900.0 + max(0.0, 250.0 - D) / 250.0
        score += max(0.0, 800.0 - H) / 800.0 + max(0.0, H - 3500.0) / 3500.0
        if best is None or score < best[0]:
            best = (score, {"W": W, "D": D, "H": H})
    return best[1]


def _cab_units(ps, cap=24):
    """按 qty 把板件行展开成「一块一块的板」——示意图要看得见数量。

    展开后的每个副本代表单件，盒上 qty 置 1（原始行数量存 line_qty），
    避免清单把同一行的数量在每个副本上重复累加（如 4 只柜脚被算成 ×16）。
    """
    out = []
    for p in (ps or []):
        n = min(max(_qty(p.get("qty")), 1), cap)
        for _ in range(n):
            qp = dict(p)
            qp["line_qty"] = qp.get("qty")
            qp["qty"] = 1
            out.append(qp)
    return out


def _template_info(parts, draw_envs=None):
    """找出「板件明细被模板复制」的产品，返回 (可疑产品, 可直接听图纸的产品, 模板板规格)。

    ★ 2026-10-31（WPDZ 实测）：重解析后 GEN-02/03/05/06 的顶板全写成
      「1850x600x18」、侧板全写成「2445x600x18」—— 模板复制，而图纸实测宽度
      分别是 1850 / 860 / 840 / 1400。判据：一套产品的箱体板（侧/顶/底/背）
      「角色+长+宽」组合是另一套的**子集**，但两套图纸实测外形对不上 ——
      同款板不可能长在两种外形上，明细就是被模板复制进去的。

    返回三个集合：
      · suspects：板件尺寸不可当外形依据的产品（有图纸实测的也在这里面）；
      · forced：其中还有图纸实测外形可替换的产品（外形直接听图纸）；
      · sigs：这些多套共用的板规格 `(role, 长, 宽)` —— 布局里当「模板件」跳过。
    """
    owners = {}
    for p in (parts or []):
        nm = "%s|%s" % (p.get("name") or "", p.get("part_no") or "")
        if "见光" in nm:                 # 见光是收口面板，不代表柜体骨架
            continue
        role = _classify_role(nm)
        if role not in ("side", "top", "bottom", "back", "shelf"):
            continue
        try:
            s = sorted([float(v) for v in (p.get("size") or [])[:3]], reverse=True)
        except (TypeError, ValueError):
            continue
        prod = str(p.get("product") or "").strip()
        if len(s) < 3 or not prod:
            continue
        owners.setdefault((role, round(s[0]), round(s[1])), set()).add(prod)
    sig = {}
    for k, prods in owners.items():
        for n in prods:
            sig.setdefault(n, set()).add(k)
    draw_envs = draw_envs or {}
    names = [n for n, v in sig.items() if v]
    suspects, forced = set(), set()
    for a in names:
        for b in names:
            if a == b or not sig[a] <= sig[b]:
                continue
            ea, eb = draw_envs.get(a), draw_envs.get(b)
            if ea and eb:
                if tuple(ea) != tuple(eb):
                    suspects.add(a)
                    forced.add(a)
                    break
            elif ea or eb:
                suspects.add(a)          # 同款明细、一套有实测一套没有：没实测的那套也可疑
                break
    tpl_sigs = set()
    for k, prods in owners.items():
        if len(prods) < 2:
            continue
        envs = {tuple(draw_envs[n]) for n in prods if draw_envs.get(n)}
        if len(envs) >= 2:
            tpl_sigs.add(k)
        elif not envs and len(prods) >= 2:
            # 全都量不到外形、明细又完全同款：按模板件处理，别再信板件取 max
            tpl_sigs.add(k)
    return suspects, forced, tpl_sigs


def _cab_span_env(groups, size_of):
    """按「沿柜宽排布的件」估柜宽：门/抽面按高度档求和，踢脚求和，顶线取单根，
    同宽满铺层板取单块。板件被模板复制时靠它兜底，别把单扇门的宽度当柜宽。"""
    def _sum_by_h(ps):
        by_h = {}
        for p in ps:
            s = size_of(p)
            if not s:
                continue
            by_h.setdefault(round(s[2], 0), 0.0)
            by_h[round(s[2], 0)] += s[0]
        return max(by_h.values()) if by_h else 0.0

    w = 0.0
    w = max(w, _sum_by_h(_cab_units(groups.get("door") or [])))
    w = max(w, _sum_by_h(_cab_units(groups.get("drawer") or [])))
    ks = [size_of(p) for p in _cab_units(groups.get("kick") or [])]
    w = max(w, sum(s[0] for s in ks if s))
    tr = [size_of(p) for p in (groups.get("trim") or [])
          if "收口" not in (p.get("name") or "") and "封边" not in (p.get("name") or "")]
    w = max(w, max([s[0] for s in tr if s] or [0.0]))
    sh = [s for s in (size_of(p) for p in _cab_units(groups.get("shelf") or [])) if s]
    if len(sh) >= 2 and len({round(s[0], 0) for s in sh}) == 1:
        w = max(w, sh[0][0])
    return {"W": w}


def _is_container_part(p):
    """BOM/装配里的「柜体」总成行不是板件，不能按整柜包络建一个大实心盒。

    ★ 2026-11-25（用户实报「底板消失」）：圆弧切角柜的 assemblies 里有一行
      「柜体 1500×550×900」，normalize 只把 product_name 同名的 CJ-002 标成
      _product_container，这一行漏网 → 3D 先画一个 1500×550×900 的实心盒，
      把底板/层板/背板全罩在里面，看起来就是「底板没了」。
      判据：名称是通用总成词，且三轴最小边 ≥100mm（板件厚度不可能这么厚）。
    """
    if _norm(str(p.get("name") or "")) not in ("柜体", "柜身", "整柜", "柜子",
                                              "产品", "总成", "总装", "部件"):
        return False
    s = p.get("size") or []
    if len(s) < 3:
        return False
    try:
        return min(float(s[0]), float(s[1]), float(s[2])) >= 100.0
    except (TypeError, ValueError):
        return False


def _layout_cabinet(parts, understanding=None, explode=False):
    """按 **产品** 分组：每个产品单独建柜，再沿 X 并排。

    ★ 2026-10-30 修复「示意图不像柜子」的主因：
      整装订单（WPDZ-2022-12.28 等）一份记录含 6 套柜子（GEN-01…GEN-06），
      旧实现把 34 块板当成**一个**柜子排 → 产出 9302mm 宽的一条，既没有柜体
      轮廓、门板也散在一侧，看起来完全不像柜子。
      现在先按 product 分组，每组内部走 `_layout_cabinet_one`（侧/顶/底/背/
      层/门/抽的真实位置），再像 `layout()` 一样沿 X 并排，最后统一归零。
    """
    ps = [p for p in (parts or []) if p.get("size") and not p.get("_product_container")
          and not _is_container_part(p)]
    if len(ps) < 3:
        return None
    und = understanding or {}
    per = und.get("per_product") or {}
    skel = und.get("skeleton") or {}
    groups = {}
    for p in ps:
        key = str(p.get("product") or "").strip() or "柜体"
        groups.setdefault(key, []).append(p)

    def _und_for(name):
        d = dict(per.get(name) or und)
        if name in skel:
            d["skel"] = skel[name]      # AI 骨架（env + 缺失结构板）
        _de = (und.get("drawing_env") or {}).get(name)
        if _de:
            d["drawing_env"] = _de      # 图框几何实测外形（轴序在布局里对齐）
        d["tpl_sig"] = und.get("tpl_sig") or set()   # 多套共用的模板板规格
        if name in (und.get("tpl_suspects") or ()):
            d["tpl_clone"] = True       # 板件明细像模板复制件 → 不信板件外形
        if name in (und.get("tpl_forced") or ()):
            d["force_drawing_env"] = True   # 有图纸实测外形 → 直接听图纸
        return d

    if len(groups) <= 1:
        name = next(iter(groups)) if groups else "柜体"
        one = _layout_cabinet_one(ps, _und_for(name), explode)
        if one:
            _label = next((str(p.get("product_name") or "").strip() for p in ps
                           if str(p.get("product_name") or "").strip()), "")
            one["products"] = [{"name": _label or name, "parts": len(one["boxes"]),
                                "spec": one["spec"]}]
        return one

    all_boxes, products, x_off = [], [], 0.0
    for name in sorted(groups):
        one = _layout_cabinet_one(groups[name], _und_for(name), explode)
        if not one or not one.get("boxes"):
            continue
        w = float(one["spec"]["W"])
        # ★ 2026-10-30：_layout_cabinet_one 返回的盒子已归零到 x=0（最小边贴 0），
        #   并排时只能加 x_off；再补 w/2 会让每个产品右移半个身位、六套互相压住。
        for b in one["boxes"]:
            b["pos"][0] += x_off
        all_boxes.extend(one["boxes"])
        _label = next((str(p.get("product_name") or "").strip() for p in groups[name]
                       if str(p.get("product_name") or "").strip()), "")
        products.append({"name": _label or name, "code": name,
                         "parts": len(one["boxes"]), "spec": one["spec"]})
        x_off += w + (360.0 if explode else 160.0)
    if not all_boxes:
        return None
    xs = [b["pos"][0] + s * b["size"][0] / 2.0 for b in all_boxes for s in (-1, 1)]
    ys = [b["pos"][1] + s * b["size"][1] / 2.0 for b in all_boxes for s in (-1, 1)]
    zs = [b["pos"][2] + s * b["size"][2] / 2.0 for b in all_boxes for s in (-1, 1)]
    minx, miny, minz = min(xs), min(ys), min(zs)
    for b in all_boxes:
        b["pos"][0] -= minx
        b["pos"][1] -= miny
        b["pos"][2] -= minz
    spec = {"W": max(xs) - minx, "D": max(ys) - miny, "H": max(zs) - minz}
    return {"boxes": all_boxes, "spec": spec, "products": products}


def _layout_cabinet_one(parts, understanding=None, explode=False):
    """按板件角色把**单个**柜体建为真实盒体（而非货架平铺）。
    尺寸取自 BOM（准确）；角色优先 VLM 理解，回退名称判定；
    外形 W/D/H 优先 VLM，回退由板件推导。返回 {boxes,spec,products} 或 None。"""
    ps = [p for p in (parts or []) if p.get("size")]
    und = understanding or {}
    skel = und.get("skel") or {}          # AI 骨架：{env:{W,D,H}, missing:[role…]}
    # ★ 有 AI 骨架时，1~2 件也能建柜（骨架板由 env 补齐）——否则整装订单里
    #   件数少的产品会被整组丢掉（WPDZ 的 GEN-03/GEN-06 就是这样消失的）。
    _has_skel = bool((skel.get("env") or {}).get("W")) and bool(skel.get("missing"))
    if len(ps) < 3 and not _has_skel:
        return None
    roles_in = und.get("roles") or {}
    env = und.get("env") or {}
    # 产品身份随骨架板/板件带进盒子：预览页按它分组，才能一眼看出「这是哪套柜子」。
    _prod = next((str(p.get("product") or "") for p in ps if p.get("product")), "")
    _prod_name = next((str(p.get("product_name") or "") for p in ps
                       if p.get("product_name")), "")

    def role_of(p):
        # ★ 2026-11-24：示意五金的角色由 schematic 规则显式指定（铰链=support…），
        #   优先采用，避免名称关键词把它错判成板件。
        if p.get("role"):
            return p["role"]
        # ★ 2026-10-31：门板/抽面的 name 常是「材质+颜色+门板」这种长描述，
        #   真正的件名在 part_no（抽屉面板）里 —— 只看 name 会把抽面当成柜门。
        nm = "%s|%s" % (p.get("name") or "", p.get("part_no") or "")
        return roles_in.get(p.get("name") or "") or _classify_role(nm)

    def size_of(p):
        # ★ 2026-10-30：CAD 实测尺寸已是 [板面内长边, 厚, 高]（WPDZ ROW69 = 387/18/1876），
        #   直接按 x=宽、y=厚、z=高 使用；只有规格串推导的尺寸才需要按角色转轴。
        # ★ 2026-11-24：BOM 确认尺寸走下面的「[长,宽,厚] → 按角色换轴」分支
        #   （与规格串推导同一套口径），不再按 CAD 实测的 [长边,厚,高] 直用。
        if p.get("dims_src") == "cad" and p.get("size"):
            s = [float(v) for v in p["size"][:3]]
            role = role_of(p)
            if role == "side":
                return [s[1], s[0], s[2]]       # 厚度进 X，板面进深进 Y
            if role in ("top", "bottom", "shelf"):
                return [s[0], s[2], s[1]]       # 宽 X、进深 Y、厚 Z
            return s
        raw = _cab_raw(p)
        if not raw:
            return None
        return _cab_size(raw, role_of(p))

    groups = {k: [] for k in ("side", "top", "bottom", "back", "shelf",
                              "door", "drawer", "kick", "trim",
                              "support", "led", "plate", "other")}
    for p in ps:
        groups[role_of(p)].append(p)

    def dim(p, axis):
        s = size_of(p)
        return s[axis] if s else 0.0

    def face_size(s):
        """门/背板/抽面：拿柜体 W/H **联合**判定长边是横铺还是竖立。

        ★ 2026-11-24（BOM 确认尺寸口径）：BOM 规格串的宽高顺序各家不一
          （test002 08门板 `1464×860×18` 是「宽×高×厚」，07背板 `864×1464×18` 是「高×宽」），
          旧 `_cab_size` 一律把长边当高 → 背板/门板高 1464 把柜体包络顶到 1464。
        ★ 2026-11-26（用户实报「又出现跟 PDF 不一致的形状」）：只看「离 H 更近」
          对横铺大板会失效 —— B12217 背板 1464×800×5 被判成高 1464（图纸柜高 828），
          柜高被撑到 1464，顶板/中隔板悬在半空。改为两条候选一起打分：
            ①宽=a、高=c（竖长门扇）；②宽=c、高=a（横铺面板）
          取 |宽-W|/W + |高-H|/H 更小的一组；B12217 选中②，test002/WPDZ 选中①。
        """
        if not s:
            return s
        a, b, c = float(s[0]), float(s[1]), float(s[2])
        if a <= 0 or c <= 0 or not (W and H):
            return s
        # 骨架（顶/底/层板给宽深、侧板给高）没齐时，W/H 本身就是拿这些面件凑的，
        # 再用它打分等于自己给自己定轴 → 退回「只看高」的旧规则。
        _w_ok = bool(groups["top"] or groups["bottom"] or groups["shelf"]) or _bom_fix
        _h_ok = bool(groups["side"]) or _bom_fix
        if not (_w_ok and _h_ok):
            return s if abs(c - H) <= abs(a - H) else [c, b, a]
        _w = max(1.0, W)
        _h = max(1.0, H)
        e1 = abs(a - _w) / _w + abs(c - _h) / _h     # 宽=a、高=c
        e2 = abs(c - _w) / _w + abs(a - _h) / _h     # 宽=c、高=a
        return s if e1 <= e2 else [c, b, a]

    # ── 外形：板件 → 沿柜宽排布的件 → 图纸实测 → AI 只补空轴 ────────────
    # ★ 2026-10-31（用户实报「三维跟图纸不匹配」）：
    #   ① 旧实现让 AI 骨架外形**无条件覆盖**板件推出的外形 —— WPDZ 实测 AI 把
    #      客厅衣柜（图纸 860 宽）、鞋柜（840）、阳台柜（1400）全答成 1850×600×2445，
    #      六套里三套变成同一个尺寸。现在 AI 只补板件和图纸都推不出的轴。
    #   ② 图框几何补强量到的 assemblies[].spec 一直没被用上；现在按板件外形对齐
    #      轴序后采用 —— 模板复制件的板件尺寸是假的，必须以图纸实测为准。
    #   ③ 模板复制件（重解析后 GEN-02/03/05/06 明细全同款）：板件外形、AI 照抄
    #      模板的答案都不信，柜宽改按门/抽面/踢脚这些「沿宽排布」的件估。
    # ★ 2026-11-26：柜体外形分「骨架件」和「面件」两级推，不再一锅 max。
    #   骨架件（顶/底/层板给宽深、侧板给高）轴序稳定；面件（门/背板/抽面）厚度只有
    #   十几毫米，一旦某块板轴序判错（如背板被当竖高），就会把柜高/柜深顶到错误值
    #   （B12217：背板长边被抬到 Z，柜高 828 → 1464，顶板连同中隔板一起悬空）。
    #   面件只在骨架缺该轴时兜底。
    W = max([dim(p, 0) for p in groups["top"] + groups["bottom"]
             + groups["shelf"]] or [0.0])
    D = max([dim(p, 1) for p in groups["top"] + groups["bottom"]
             + groups["shelf"]] or [0.0])
    H = max([dim(p, 2) for p in groups["side"]] or [0.0])
    if not W:
        W = max([dim(p, 0) for p in groups["door"] + groups["back"]] or [0.0])
    if not H:
        H = max([dim(p, 2) for p in groups["door"] + groups["back"]] or [0.0])
    if not W:
        W = max([dim(p, 0) for p in ps], default=0.0)
    if not D:
        # 进深只能从「有板面进深」的件推：门/抽面/顶线的 18mm 厚度不是柜深，
        # 拿它兜底会把 AI 补的进深挡住（只剩门板的产品永远进深 18）
        D = max([dim(p, 1) for p in ps
                 if role_of(p) in ("side", "top", "bottom", "shelf", "back")]
                or [0.0])
    if not H:
        H = max([dim(p, 2) for p in ps], default=0.0)
    _board = {"W": W, "D": D, "H": H}
    _tpl_sig = und.get("tpl_sig") or set()
    _no_board = bool(und.get("tpl_clone"))
    _force_draw = bool(und.get("force_drawing_env"))

    def _is_tpl(p):
        s = size_of(p)
        if not s:
            return False
        try:
            v = sorted([float(x) for x in s[:3]], reverse=True)
            return (role_of(p), round(v[0]), round(v[1])) in _tpl_sig
        except (TypeError, ValueError):
            return False

    # 「不是模板件」的横板/顶线量到的宽和深 —— 图纸值再离谱也不能比真板还小
    _floorW = _floorD = 0.0
    for p in ps:
        if _is_tpl(p):
            continue
        s = size_of(p)
        if not s:
            continue
        r, nm = role_of(p), (p.get("name") or "")
        if r in ("top", "bottom", "shelf", "other") or \
                (r in ("trim", "kick") and "收口" not in nm and "封边" not in nm):
            _floorW = max(_floorW, s[0])
            _floorD = max(_floorD, s[1])

    # 「箱体板」够两类、且不是模板复制件，板件外形才可信
    _trusted = (sum(1 for _k in ("side", "top", "bottom", "back")
                    if any("见光" not in (q.get("name") or "") for q in groups[_k])) >= 2
                and not _no_board)
    _span = _cab_span_env(groups, size_of)
    _cur = dict(_board)
    # ★ 2026-11-24（用户口径「3D 建模按 BOM 确认尺寸进行」）：BOM 产品行的净尺寸
    #   （净长×净宽×净高）就是整柜外形，板件取 max 只能补缺 —— 不能反过来把产品
    #   撑大（test002 背板「864×1464」是宽高反写，旧逻辑据此把柜高拉到 1464，
    #   与 BOM 确认的 1500×550×900 不符）。
    _bom_env = und.get("bom_env") or {}
    _bom_fix = all(_num(_bom_env.get(_ax)) for _ax in ("W", "D", "H"))
    if _bom_fix:
        _cur = {"W": float(_bom_env["W"]), "D": float(_bom_env["D"]),
                "H": float(_bom_env["H"])}
    if not _bom_fix and (_no_board or not _trusted) and _span.get("W"):
        # 模板复制件 / 只有门或见光板的产品：单扇门的宽度不是柜宽，按整排件估
        _cur["W"] = _span["W"]
    # AI 只补还空着的轴；模板复制件连「照抄模板」的轴也不要
    for _src in (env, skel.get("env")):
        for _ax in ("W", "D", "H"):
            _v = _num((_src or {}).get(_ax))
            if not _v or _v <= 0 or _cur.get(_ax):
                continue
            if _no_board and _board.get(_ax) and \
                    abs(_v - _board[_ax]) <= 0.02 * _board[_ax]:
                continue
            _cur[_ax] = float(_v)
    # 图纸实测：有实测就以图纸为准（模板件不再按 ±15% 跟假板件对表）
    # ★ 2026-11-24：BOM 确认外形已定时不再让图纸实测改写（同一张图两套尺寸只会打架）。
    _draw = und.get("drawing_env")
    if _draw and not _bom_fix:
        _fit = _fit_env_triple(_draw, _cur or _board)
        if _fit:
            for _ax in ("W", "D", "H"):
                _v = float(_fit[_ax])
                _b = float(_cur.get(_ax) or 0)
                if _force_draw:
                    # 下限挡住「把 1000 当柜宽 / 把 1000 当柜高」这类错轴
                    _lo = {"W": max(300.0, _floorW * 0.85),
                           "D": max(150.0, _floorD * 0.85),
                           "H": 1200.0}[_ax]
                    if _v >= _lo:
                        _cur[_ax] = _v
                elif not _b:
                    _cur[_ax] = _v
                else:
                    _tol = 0.35 if _ax == "D" else 0.15
                    if abs(_v - _b) <= _tol * max(_b, 1.0):
                        _cur[_ax] = _v
    for _ax in ("W", "D", "H"):          # 仍空着的轴：退回板件（模板值也比没有强）
        if not _cur.get(_ax):
            _cur[_ax] = _board.get(_ax) or 0.0
    if not _cur.get("D"):
        _cur["D"] = 600.0                # 只有门/抽面的产品推不出进深 → 按常规柜深示意
    W, D, H = _cur["W"], _cur["D"], _cur["H"]
    if not (W and D and H):
        return None

    boxes = []
    t_top = min(dim(groups["top"][0], 2), H * 0.25) if groups["top"] else 18.0
    t_bot = min(dim(groups["bottom"][0], 2), H * 0.25) if groups["bottom"] else 18.0
    # ★ 2026-11-25（用户实报「左右侧板/门板都是矩形、轮廓对不上」）：
    #   俯视图的 R60 是**顶/底板的整块外形**（1500×550），柜体本身只有
    #   1464×490（虚线内框）：前沿比顶板缩进 R60。旧布局把侧板/门板/层板
    #   全部按 D/2 居中，门面与顶板前沿齐平 → 门板在圆角缺角处戳出方形轮廓。
    #   这里统一把「柜体/门/层板」从前沿缩回 `_front_set`，顶底板仍铺满 D。
    _front_set = 0.0
    _rr = next((p.get("_round") for p in (groups["top"] + groups["bottom"])
                if isinstance(p.get("_round"), dict)
                and float(p["_round"].get("r") or 0) > 0), None)
    if _rr:
        _front_set = min(float(_rr.get("r") or 0), D * 0.30)
    _body_front = D / 2.0 - _front_set
    _back_t = max([(size_of(p) or [0, 0, 0])[1] for p in groups["back"]] or [18.0])
    _back_t = max(1.0, min(_back_t, 40.0))

    def _back_y(depth, back_off=0.0):
        """按背板贴后沿摆放：depth 深度、back_off 从后沿再内缩（层板让背板）。"""
        d = max(1.0, min(float(depth or 0), D))
        return -D / 2.0 + back_off + d / 2.0


    # ★ 2026-10-31：所有摆放都按 qty 展开（旧实现一扇门只画一扇、层板 qty=5 只画 1 块），
    #   并且都裁进柜体包络 —— 板件不能比柜子还大，否则六套并排会互相压住。
    _acc = 0.0
    for p in _cab_units(groups["top"], cap=6):
        s = size_of(p)
        if s is None:
            continue
        t = min(s[2], H * 0.25)
        _td = min(s[1], D)
        boxes.append(_box_of(p, 0, _back_y(_td), H - _acc - t / 2.0,
                             size=[min(s[0], W), _td, t]))
        _acc += t * 1.05
    _acc = 0.0
    for p in _cab_units(groups["bottom"], cap=6):
        s = size_of(p)
        if s is None:
            continue
        t = min(s[2], H * 0.25)
        _bd = min(s[1], D)
        boxes.append(_box_of(p, 0, _back_y(_bd), _acc + t / 2.0,
                             size=[min(s[0], W), _bd, t]))
        _acc += t * 1.05
    # 立板：1 块靠左、2 块左右各一、≥3 块按名称定位（左/右 贴边，其余在中间均分）
    # ★ 2026-11-24（用户实报「轮廓对不上」）：原「≥3 块沿宽均分」把
    #   「02左侧板/03右侧板/04中侧板」按顺序排成 左/中/右 —— 右侧板摆到柜心、
    #   中侧板顶到柜右沿，整个柜体轮廓散架。有 左/右 命名时按名称定位。
    _sides = _cab_units(groups["side"])
    _n_side = len(_sides)
    _side_nm = [str(p.get("name") or "") for p in _sides]
    _has_lr = any(("左" in nm) or ("右" in nm) for nm in _side_nm)
    # 只有图里明确给了左/右命名时，「没有左右字」的那块才是中侧板；
    # 通用图纸两块都叫「侧板」时不能把两块都当中间板（会把侧板前沿推后 18）。
    if _has_lr:
        _mid_list = [k for k, nm in enumerate(_side_nm)
                     if ("左" not in nm) and ("右" not in nm)]
    else:
        _mid_list = [k for k, nm in enumerate(_side_nm)
                     if any(w in nm for w in ("中", "隔", "立"))]
    # ★ 2026-11-26（B12217 三视图）：柜内有 N 块软包衬板时，中隔板就是软包块之间的
    #   竖向分格条 —— 按柜宽均分会把它们甩到柜子右半边（实测 x=973/1455）。
    _panel_n = sum(1 for q in _cab_units(groups["door"])
                   if "软包" in (str(q.get("name") or "")))
    for i, p in enumerate(_sides):
        s = size_of(p)
        if s is None:
            continue
        t = max(1.0, min(s[0], W / 4.0))
        d = min(s[1], D) if s[1] else D
        if _panel_n >= 2 and i in _mid_list:
            # 软包分格条要让开面板：否则 250 深的隔板从 18 厚软包面里捅出 5mm，
            # 三维上看是两条黄柱压在软包上（图纸里只是 2.5mm 分格缝）。
            d = min(d, max(30.0, D - 25.0))
        h = min(s[2], H) if s[2] else H
        nm = _side_nm[i]
        if _has_lr:
            if "左" in nm:
                x = -(W / 2.0 - t / 2.0)
            elif "右" in nm:
                x = (W / 2.0 - t / 2.0)
            elif _mid_list:
                k = _mid_list.index(i)
                x = -W / 2.0 + (k + 1) * W / (len(_mid_list) + 1)
            else:
                x = 0.0
        elif _n_side <= 1:
            x = -(W / 2.0 - t / 2.0)
        elif _n_side == 2:
            x = -(W / 2.0 - t / 2.0) if i == 0 else (W / 2.0 - t / 2.0)
        else:
            if _panel_n >= 2 and i in _mid_list:
                k = _mid_list.index(i)
                x = -W / 2.0 + (k + 1) * W / _panel_n
            else:
                x = -W / 2.0 + t / 2.0 + i * (W - t) / (_n_side - 1)
        # 上下定位：左右侧板通高到底（882 高 → z 0~882，顶板 18 压在上面）；
        # 中侧板夹在顶底板之间（864 高 → z 18~882），不能贴地。
        # 进深定位：左右侧板 490 贴后半段；中侧板 454 再让 18 背板，正好落在
        # 背板内侧~门板内侧（-257~197），不会穿到门面。
        _is_mid = i in _mid_list
        _z = H / 2.0 if _is_mid else h / 2.0
        _y = _back_y(d, _back_t) if _is_mid else _back_y(d)
        boxes.append(_box_of(p, x, _y, _z, size=[t, d, h]))
    _backs = _cab_units(groups["back"])
    if _backs:
        # 多块背板且总宽装得下 → 沿宽拼接；单块（BOM 常只写一块）→ 铺满柜宽示意
        _bw = sum(min((size_of(q) or [0, 0, 0])[0], W) for q in _backs)
        _tile_back = len(_backs) > 1 and _bw <= W * 1.05
        _bx = -W / 2.0
        for p in _backs:
            s = face_size(size_of(p))
            if s is None:
                continue
            bt = min(s[1], D)
            bh = min(s[2], H)
            if _bom_fix:
                # ★ 2026-11-24：BOM 确认尺寸的背板按自身长宽建盒，不「铺满柜宽」改尺寸
                # ★ 2026-11-25：864 高必须夹在底板面(18)与顶板底(882)之间，
                #   旧实现按 bh/2 居中 → z 0~864，顶部落 18 缝、底部压进底板。
                bw = min(s[0], W)
                bh = min(bh, max(1.0, H - t_bot - t_top))
                boxes.append(_box_of(p, 0, -(D / 2.0 - bt / 2.0),
                                     t_bot + bh / 2.0, size=[bw, bt, bh]))
                continue
            if _tile_back:
                bw = min(s[0], W)
                boxes.append(_box_of(p, _bx + bw / 2.0,
                                     -(D / 2.0 - bt / 2.0), bh / 2.0,
                                     size=[bw, bt, bh]))
                _bx += bw
            else:
                boxes.append(_box_of(p, 0, -(D / 2.0 - bt / 2.0),
                                     H / 2.0, size=[W, bt, H]))
    _sh = _cab_units(groups["shelf"])
    _shelf_levels = []          # 配件（隔板托/灯带）挂靠层板用，单位 mm
    _shelf_front_y = None
    if _sh:
        # 同宽的短板正好能并排铺满柜宽 → 同一层左右各一块（次卧衣柜 873×2）；
        # 铺不满的仍按「一层一块」上下均分（鞋柜 5 块层板 = 5 层）。
        # ★ 2026-10-31：层板必须夹在两片侧板之间 —— 铺满柜宽时端头会从侧板外侧
        #   冒出来（鞋柜右侧露出一排粉色板端），可用宽 = 柜宽 - 2×侧板厚。
        _st = max([(size_of(p) or [0, 0, 0])[0] for p in groups["side"]] or [0.0])
        _avail = max(50.0, W - 2.0 * min(_st, 40.0))
        _ssz = [size_of(p) for p in _sh]
        _sw = [s[0] for s in _ssz if s]
        _cols = 1
        if _sw and len({round(v, 0) for v in _sw}) == 1 \
                and _sw[0] < 0.8 * _avail and _sw[0] * 2 <= _avail * 1.05:
            _cols = max(1, int(_avail / _sw[0] + 1e-6))
        _levels = [_sh[i:i + _cols] for i in range(0, len(_sh), _cols)]
        # ★ 2026-11-25：两仓各一块层板时，中间要留中侧板厚（18），
        #   旧实现按「两块拼满」无间隙 → 左层层板右端压进中侧板 9mm、右层左端也压 9mm。
        _row_gap = (_st if (_cols > 1 and len(groups["side"]) > 2) else 0.0)
        z0, z1 = t_bot, H - t_top
        for j, row in enumerate(_levels):
            z = z0 + (z1 - z0) * (j + 1) / (len(_levels) + 1)
            _shelf_levels.append(z)
            _row_w = (sum(min((size_of(q) or [0, 0, 0])[0], _avail) for q in row)
                      + _row_gap * max(0, len(row) - 1))
            _x = -_row_w / 2.0
            for p in row:
                s = size_of(p)
                if s is None:
                    continue
                _w = min(s[0], _avail)
                # ★ 2026-10-31：层板前沿必须比门板缩进 20mm —— 直接铺满柜深时
                #   前沿和门面共面，渲染时透过门板冒出粉色横条三角（鞋柜/阳台柜）。
                # ★ 2026-11-25：圆弧柜门面已缩到 _body_front，层板按「背板后沿 +
                #   背厚」定位，前沿再留 10mm，不能穿到门板外面。
                _sd = max(50.0, min(s[1], _body_front + D / 2.0 - _back_t - 10.0))
                _sy = _back_y(_sd, _back_t)
                boxes.append(_box_of(p, _x + _w / 2.0, _sy, z,
                                     size=[_w, _sd, s[2]]))
                _shelf_front_y = _sy + _sd / 2.0
                _x += _w + _row_gap
    _short_doors = []
    _door_boxes = []          # 已摆放的通高门盒，供铰链/拉手/门吸挂靠
    _doors = [(p, face_size(size_of(p))) for p in _cab_units(groups["door"])]
    _doors = [(p, s) for p, s in _doors if s]
    if _doors:
        _thk = max(1.0, min(30.0, sum(s[1] for _, s in _doors) / len(_doors)))
        # 门面与柜体前沿齐平，但柜体前沿已从 D/2 缩进 _front_set：
        # 圆弧柜门板必须退到圆角切线内，否则方形门角会从顶板圆角缺角戳出来。
        _y = _body_front - _thk / 2.0
        _by_w = {}
        for p, s in _doors:
            _by_w.setdefault(round(s[0], 1), []).append((p, s))
        _hs = sorted({round(s[2], 1) for _, s in _doors})
        # 两档门高正好叠成柜高（L 型衣柜：1876 高 + 446 高）→ 按列上下叠放
        _stack = (len(_hs) == 2 and abs(sum(_hs) - H) <= H * 0.15)
        if _stack:
            _per_h = {}
            for w, lst in _by_w.items():
                _d = _per_h.setdefault(w, {})
                for p, s in lst:
                    _d.setdefault(round(s[2], 1), []).append((p, s))
            _copies = {w: max(len(v) for v in d.values()) for w, d in _per_h.items()}
            _x0 = -sum(w * _copies[w] for w in _per_h) / 2.0
            for w in sorted(_per_h):
                for c in range(_copies[w]):
                    items = []
                    for h, lst in _per_h[w].items():
                        items.append(lst[c % len(lst)])
                    items.sort(key=lambda ps_: -ps_[1][2])      # 高的在上
                    _z = H - t_top
                    # ★ 2026-10-31：同宽门有多列时每列要沿 X 错开（旧实现 3 扇
                    #   1876×390 门全叠在同一个 x 上，L 型衣柜正面只剩 1 列门）
                    _cx = _x0 + c * w + w / 2.0
                    for p, s in items:
                        _z -= s[2]
                        boxes.append(_box_of(p, _cx, _y,
                                             _z + s[2] / 2.0,
                                             size=[min(s[0], W), s[1], s[2]]))
                _x0 += w * _copies[w]
        else:
            _tall = [(p, s) for p, s in _doors if s[2] >= 0.55 * H]
            _short_doors = [(p, s) for p, s in _doors if s[2] < 0.55 * H]
            # ★ 2026-11-24（用户实报「门板没有分成左右闭合起来，跟图纸不一致」）：
            #   BOM 把门写成整宽一块（门宽≈柜宽、qty=1），实物却是左右双开门 →
            #   沿中缝对半成两扇，左右闭合；门宽不足柜宽 90% 视为单门，不拆。
            _t_side = 18.0
            if _sides:
                _ss = [size_of(p) for p in _sides]
                _t_side = min([float(s[0]) for s in _ss if s] or [18.0])
            _mid_t = 0.0
            for _k in _mid_list:
                _ms = size_of(_sides[_k])
                if _ms:
                    _mid_t = max(_mid_t, float(_ms[0]))
            if len(_tall) == 1:
                _p0, _s0 = _tall[0]
                if _s0[0] >= 0.90 * W and _s0[2] >= 0.55 * H:
                    # 整宽一块 → 按「柜内空扣中侧板」拆两扇：本图 (1464-18)/2=723，
                    # 不能直接 W/2=732（会压进中侧板 9mm、两侧各留 9mm 黑缝）。
                    _avail = max(1.0, W - 2.0 * _t_side - _mid_t)
                    _half = _avail / 2.0
                    _tall = [(_p0, [_half, _s0[1], _s0[2]]),
                             (_p0, [_half, _s0[1], _s0[2]])]
            # ★ 2026-10-31：BOM 常只记 1 扇门、柜宽却是门宽的 N 倍（图纸每列一扇）→
            #   按柜宽补成能排下的整排，并把这一排门拉齐到柜宽，否则 1850 宽的柜子
            #   只挂一扇 400 宽的门、或留一条 250 宽的黑缝。
            # ★ 2026-11-24：BOM 确认尺寸时不补门、不把门宽拉齐到柜宽 —— 尺寸按明细原样
            _ws = set() if _bom_fix else {round(s[0], 1) for _, s in _tall}
            _hs1 = {round(s[2], 1) for _, s in _tall}
            if len(_ws) == 1 and len(_hs1) == 1:
                w = next(iter(_ws))
                _fit_n = max(1, int(W / max(w, 1.0) + 1e-6))
                if _fit_n > len(_tall):
                    _tall = [_tall[0]] * _fit_n
                if _fit_n * w < 0.95 * W:
                    _dw = W / len(_tall)
                    _tall = [(p, [min(_dw, W), s[1], s[2]]) for p, s in _tall]
            if _tall:
                # ★ 2026-11-25：两扇平开门必须各占一个仓：左扇贴左内沿、右扇贴右内沿，
                #   中间 18mm 留给中侧板。旧实现按两扇总宽居中，1464 内空扣掉 18 中板后
                #   两扇 723 总共 1446 → 两侧各剩 9mm、中缝叠在 750，模型看起来没闭合。
                if len(_tall) == 2 and _mid_t > 0:
                    _inner_l = -(W / 2.0 - _t_side)
                    _inner_r = (W / 2.0 - _t_side)
                    _x_list = [_inner_l + _tall[0][1][0] / 2.0,
                               _inner_r - _tall[1][1][0] / 2.0]
                    _x0 = None
                    _total = sum(s[0] for _, s in _tall)
                else:
                    _total = sum(s[0] for _, s in _tall)
                    _x0 = -_total / 2.0
                    _x_list = []
                # ★ 2026-11-26（B12217）：下部有抽屉时，软包/矮面板要压在抽屉上方，
                #   不能按柜高中点居中 —— 旧实现软包底 129 扎进抽屉顶 218。
                _dr_front_h = 0.0
                for _q in _cab_units(groups["drawer"]):
                    _qn = str(_q.get("name") or "")
                    if "面" not in _qn and "前" not in _qn:
                        continue
                    _qq = size_of(_q)
                    if _qq:
                        _vs = sorted([float(v) for v in _qq], reverse=True)
                        _dr_front_h = max(_dr_front_h, _vs[1])
                for _di, (p, s) in enumerate(_tall):
                    # ★ 2026-11-25：门板 860 高，上下各留 2mm 门缝；不能顶到顶板底
                    #   （旧实现 z=H-t_top-h/2 → 门顶 882 顶死、门底 22 悬空）。
                    _gap = max(0.0, (H - t_top - t_bot - s[2]) / 2.0)
                    _z = t_bot + _gap + s[2] / 2.0
                    # 矮面板（软包/上柜门）且下方有抽屉：贴抽屉顶往上叠
                    if (_dr_front_h and s[2] <= H * 0.75
                            and (s[2] + _dr_front_h) <= (H - t_bot - t_top)):
                        _z = t_bot + _dr_front_h + 2.0 + s[2] / 2.0
                    _cx = _x_list[_di] if _x_list else _x0 + s[0] / 2.0
                    _b = _box_of(p, _cx, _y, _z,
                                 size=[min(s[0], W), s[1], s[2]])
                    boxes.append(_b)
                    _door_boxes.append(_b)
                    if not _x_list:
                        _x0 += s[0]
            if _short_doors:                # 矮门（抽面/上柜门）沿底部分格
                _total = sum(s[0] for _, s in _short_doors)
                _x0 = -_total / 2.0
                for p, s in _short_doors:
                    boxes.append(_box_of(p, _x0 + s[0] / 2.0, _y,
                                         t_bot + s[2] / 2.0,
                                         size=[min(s[0], W), s[1], s[2]]))
                    _x0 += s[0]
    # 抽屉：矮抽面已经摆过就当抽面用，不再叠一套抽屉盒
    # ★ 2026-10-31：这里传**原始抽屉行**（不预先按 qty 展开）—— _cab_add_drawer
    #   内部会按 qty 展开，外面再展一次等于 qty 平方（4 块抽侧板变 16 块、
    #   次卧衣柜被摆出 8 个抽屉、柜宽撑到 2415）。
    if groups["drawer"] and not _short_doors:
        _cab_add_drawer(boxes, groups["drawer"], W, D, H, t_bot,
                        front=_body_front)
    # 柜脚（底脚/脚垫/脚钉）是柜底四角的短柱，与前脸踢脚长条分开摆。
    def _is_leg(nm):
        return any(k in nm for k in ("底脚", "脚垫", "脚钉", "调节脚", "可调脚"))
    _kick_raw = _cab_units(groups["kick"])
    _legs = [p for p in _kick_raw if _is_leg(p.get("name") or "")]
    # 踢脚线：贴地、贴前脸；多根按长度首尾相接，总长超过柜宽再沿宽均分
    _ks = [(p, size_of(p)) for p in _kick_raw if not _is_leg(p.get("name") or "")]
    _ks = [(p, s) for p, s in _ks if s]
    if _ks:
        _ktot = sum(min(s[0], W) for _, s in _ks)
        _kx = -_ktot / 2.0
        _kspread = _ktot > W * 1.02 and len(_ks) > 1
        for i, (p, s) in enumerate(_ks):
            kw = min(s[0], W)
            x = (-W / 2.0 + (i + 0.5) * W / len(_ks)) if _kspread else _kx + kw / 2.0
            boxes.append(_box_of(p, x, _body_front - s[1] / 2.0, s[2] / 2.0,
                                 size=[kw, min(s[1], D), s[2]]))
            if not _kspread:
                _kx += kw
    # 收口条（竖贴侧边）/ 顶线（横铺柜顶）：按名称定朝向，多根沿宽排开，
    # 超宽换行（旧实现 6 根全叠在 x=0，看起来像一块悬空板）
    _trims = [(p, size_of(p)) for p in _cab_units(groups["trim"])]
    _trims = [(p, s) for p, s in _trims if s]
    _vert_i, _hrow, _hlvl = 0, 0.0, 0.0
    for p, s in _trims:
        nm = p.get("name") or ""
        _vertical = ("收口" in nm or "封边" in nm or
                     (not any(k in nm for k in ("顶", "上", "台")) and
                      abs(s[0] - H) < abs(s[0] - W) and s[2] <= 0.2 * H))
        if _vertical:
            boxes.append(_box_of(p, (W / 2.0 - s[2] / 2.0) * (1 if _vert_i else -1),
                                 _body_front - min(s[1], D) / 2.0, H / 2.0,
                                 size=[s[2], min(s[1], D), min(s[0], H)]))
            _vert_i += 1
            continue
        tw, th = min(s[0], W), s[2]
        if _hrow + tw > W * 1.02 and _hrow > 0:
            _hrow, _hlvl = 0.0, _hlvl + th + 2.0
        boxes.append(_box_of(p, -W / 2.0 + _hrow + tw / 2.0,
                             _body_front - min(s[1], D) / 2.0, H - _hlvl - th / 2.0,
                             size=[tw, min(s[1], D), th]))
        _hrow += tw
    # ── 配件示意（2026-11-23）：隔板托 / 灯带 / 连接铁片 ─────────────────
    # ★ 这些件在 BOM 里常只有名称 + 数量/长度，没有三轴尺寸；normalize 已按
    #   图纸标注补了示意尺寸，这里只负责摆到语义正确的位置：
    #   · 隔板托：活动层板下方四角（按 qty 展开）；
    #   · 灯带：活动层板前沿下方，长度取图纸 480；
    #   · 连接铁片：柜体后侧、左右各一片（图纸只写一次「左右组合」）。
    _side_t = max([(size_of(p) or [0, 0, 0])[0] for p in groups["side"]] or [18.0])
    _side_t = max(1.0, min(_side_t, 40.0))
    _shelf_t = max([(size_of(q) or [0, 0, 0])[2] for q in _sh] or [18.0]) if _sh else 18.0
    _shelf_t = max(1.0, min(_shelf_t, 40.0))
    _levels = _shelf_levels or [H * 0.5]

    def _is_door_hw(nm):
        return any(k in nm for k in ("铰链", "合页", "门吸"))
    # 铰链/合页/门吸归门五金段（挂门扇侧边），不当隔板托摆到层板四角。
    _sups = [p for p in _cab_units(groups["support"], cap=8)
             if not _is_door_hw(p.get("name") or "")]
    for i, p in enumerate(_sups):
        s = size_of(p) or [20.0, 20.0, 10.0]
        sx, sy, sz = min(s[0], 30.0), min(s[1], 30.0), min(s[2], 12.0)
        lv = _levels[min(i // 4, len(_levels) - 1)]
        left = (i % 4) < 2
        front = (i % 2) == 0
        x = (-(W / 2.0 - _side_t - sx / 2.0 - 2.0) if left
             else (W / 2.0 - _side_t - sx / 2.0 - 2.0))
        y = ((_body_front - 28.0 - sy / 2.0) if front
             else -(D / 2.0 - 28.0 - sy / 2.0))
        z = max(t_bot + sz / 2.0, lv - _shelf_t / 2.0 - sz / 2.0 - 2.0)
        boxes.append(_box_of(p, x, y, z, size=[sx, sy, sz]))

    _leds = _cab_units(groups["led"], cap=4)
    for i, p in enumerate(_leds):
        s = size_of(p) or [10.0, 8.0, 8.0]
        ln = max(50.0, min(s[0], W - 2.0 * _side_t - 4.0))
        lv = _levels[min(i, len(_levels) - 1)]
        y = (_shelf_front_y - 24.0 if _shelf_front_y is not None
             else _body_front - 30.0)
        z = max(t_bot + 8.0, lv - _shelf_t / 2.0 - 8.0)
        boxes.append(_box_of(p, 0.0, y, z, size=[ln, 8.0, 8.0]))

    _plates = _cab_units(groups["plate"], cap=8)
    for i, p in enumerate(_plates):
        s = size_of(p) or [40.0, 20.0, 3.0]
        # 原始示意是 [面内长40, 进深20, 厚3]；竖向贴侧板时交换成
        # [厚3, 进深20, 高40]，不能横着当垫片。
        pw, pd, ph = min(s[2], 10.0), min(s[1], 30.0), min(s[0], 60.0)
        # 贴片竖向贴在左右侧板后侧：厚度进 X，深度进 Y，高度进 Z。
        left = (i % 2) == 0
        x = (-(W / 2.0 - _side_t - pw / 2.0) if left
             else (W / 2.0 - _side_t - pw / 2.0))
        y = -(D / 2.0 - 14.0 - pd / 2.0)
        lv = _levels[min(i // 2, len(_levels) - 1)]
        z = max(ph / 2.0 + t_bot, lv)
        boxes.append(_box_of(p, x, y, z, size=[pw, pd, ph]))

    # ── 门五金：铰链/合页/门吸/拉手 挂靠门扇（2026-11-24 用户实报五金消失）──
    def _nm(p):
        return p.get("name") or ""
    # groups 存的是原始行，先按 BOM 数量展开成单件再分派槽位。
    _sup_u = _cab_units(groups["support"], cap=16)
    _hinges = [p for p in _sup_u
               if ("铰链" in _nm(p) or "合页" in _nm(p))]
    _stops = [p for p in _sup_u if "门吸" in _nm(p)]
    _pulls = [p for p in _cab_units(groups["other"], cap=8) if "拉手" in _nm(p)]

    if _door_boxes and _hinges:
        # 槽位制：左扇靠左竖边、右扇靠右竖边；先上后下，铰链按件数取前 N 个槽位，
        # 避免多只铰链全堆在同一扇门上。
        slots = []
        # 槽位顺序：先各门上沿、再各门下沿（左→右），少量铰链先平分到左右扇。
        for zf in (0.25, 0.75):
            for di, b in enumerate(_door_boxes):
                cx, cy, cz = b["pos"]
                dw, dt, dh = b["size"]
                side_left = di < len(_door_boxes) / 2.0
                ex = (cx - dw / 2.0) if side_left else (cx + dw / 2.0)
                slots.append((b, ex, zf, side_left))
        for hi, p in enumerate(_hinges):
            if hi >= len(slots):
                break
            b, ex, zf, side_left = slots[hi]
            cy, cz = b["pos"][1], b["pos"][2]
            dt, dh = b["size"][1], b["size"][2]
            s = size_of(p) or [40.0, 30.0, 15.0]
            _hw = min(s[0], 40.0)
            # ★ 2026-11-25：铰链宽 40，不能把「门边 x」当成铰链中心 —— 左扇会伸出
            #   柜宽 2mm、右扇伸出 4mm，包络被撑到 1504，整个柜体平移 2mm。
            _hx = ex + _hw / 2.0 if side_left else ex - _hw / 2.0
            boxes.append(_box_of(
                p, _hx, cy - dt / 2.0 - min(s[1], 30.0) / 2.0,
                cz - dh / 2.0 + dh * zf,
                size=[_hw, min(s[1], 30.0), min(s[2], 15.0)]))
    if _door_boxes and _stops:
        si = 0
        for di, b in enumerate(_door_boxes):
            if si >= len(_stops):
                break
            p = _stops[si]
            si += 1
            cx, cy, cz = b["pos"]
            dw, dt, dh = b["size"]
            s = size_of(p) or [30.0, 30.0, 25.0]
            side_left = di < len(_door_boxes) / 2.0
            ex = (cx - dw / 2.0) if side_left else (cx + dw / 2.0)
            _sw = min(s[0], 30.0)
            _sx = ex + _sw / 2.0 if side_left else ex - _sw / 2.0
            boxes.append(_box_of(
                p, _sx, cy - dt / 2.0 - min(s[1], 30.0),
                cz - dh / 2.0 + min(s[2], 25.0) / 2.0,
                size=[_sw, min(s[1], 30.0), min(s[2], 25.0)]))
    if _door_boxes and _pulls:
        # 图纸（主视图）：暗/嵌入式小竖拉手贴中缝两侧、位于门高中上部；
        # 左扇靠中缝右缘、右扇靠中缝左缘，不再摆在门扇正中。
        pi = 0
        for di, b in enumerate(_door_boxes):
            if pi >= len(_pulls):
                break
            p = _pulls[pi]
            pi += 1
            cx, cy, cz = b["pos"]
            dw, dt, dh = b["size"]
            side_left = di < len(_door_boxes) / 2.0
            px = cx + (dw * 0.32 if side_left else -dw * 0.32)
            pz = cz + dh * 0.18
            s = size_of(p) or [30.0, 20.0, 120.0]
            boxes.append(_box_of(
                p, px, cy + dt / 2.0 + min(s[1], 20.0) / 2.0, pz,
                size=[min(s[0], 30.0), min(s[1], 20.0), min(s[2], 120.0)]))

    # ── 柜脚：柜底四角短柱（与前脸踢脚长条分开）──────────────────────────
    if _legs:
        li = 0
        _leg_inset = 40.0          # 离侧板/前脸内缩，避免藏进侧板轮廓里看不到
        for sx, sy in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
            if li >= len(_legs):
                break
            p = _legs[li]
            li += 1
            # 柜脚示意截面直接用 schematic 原始尺寸，不再按 kick 规则转轴。
            s = p.get("size") or size_of(p) or [40.0, 40.0, 60.0]
            lx, ly, lz = min(s[0], 50.0), min(s[1], 50.0), min(s[2], 60.0)
            x = sx * (W / 2.0 - _leg_inset - lx / 2.0)
            y = sy * (D / 2.0 - _leg_inset - ly / 2.0)
            b = _box_of(p, x, y, lz / 2.0, size=[lx, ly, lz])
            b["color"] = "#6B7280"   # 金属深灰，与板件区分、斜视角可见
            boxes.append(b)

    _others = [p for p in _cab_units(groups["other"]) if "拉手" not in _nm(p)]
    for i, p in enumerate(_others):
        s = size_of(p)
        if s is None:
            continue
        n = max(len(_others), 1)
        x = 0.0 if n == 1 else (-W / 2.0 + (i + 0.5) * W / n)
        boxes.append(_box_of(p, x, 0, min(s[2], H) / 2.0,
                             size=[min(s[0], W), min(s[1], D), min(s[2], H)]))

    # ★ AI 骨架：BOM 里缺、但柜体必需的结构板。尺寸由 env 几何确定性推导，
    #   颜色用冷灰 + ai=True 明确区分 —— 只出现在示意图里，不写回 BOM。
    # ★ 2026-11-25（用户实报「底板消失」）：BOM 明细常只列顶板/侧板/背板/门板，
    #   漏掉底板（圆弧切角柜图纸实测只有 7 行，底板只在俯视图里以虚线表达）。
    #   BOM 尺寸齐全时旧逻辑会跳过 AI 层，于是骨架也不补 → 3D 永远没有底板。
    #   柜体已经有顶板+侧板、又缺底板时，按包络确定性补一块（与顶板同圆角），
    #   仍标 ai=True / 冷灰，绝不写回 BOM。
    _skel_missing = list(skel.get("missing") or [])
    if (_bom_fix and groups["top"] and groups["side"]
            and not groups["bottom"] and "bottom" not in _skel_missing):
        _skel_missing.append("bottom")

    def _add_skel(name, size, pos):
        b = _skel_box(name, size, pos)
        b["product"] = _prod
        b["product_name"] = _prod_name
        boxes.append(b)

    for role in _skel_missing:
        if role == "side" and not groups["side"]:
            for _x in (-(W / 2.0 - _DEFAULT_THICK / 2.0),
                       W / 2.0 - _DEFAULT_THICK / 2.0):
                _add_skel("侧板（AI 骨架）",
                          [_DEFAULT_THICK, D, H], [_x, 0.0, H / 2.0])
        elif role == "top" and not groups["top"]:
            _add_skel("顶板（AI 骨架）",
                      [W, D, _DEFAULT_THICK],
                      [0.0, 0.0, H - _DEFAULT_THICK / 2.0])
        elif role == "bottom" and not groups["bottom"]:
            _bt = max(1.0, min(t_bot, H * 0.25))
            _bp = {"id": "skel:bottom", "name": "底板（结构补全）",
                   "spec": "结构补全（BOM 未列）", "spec_translated": "",
                   "material": "", "group": "结构补全", "color": "#9fb0bd",
                   "qty": 1, "size": [W, D, _bt], "ai": True, "role": "bottom",
                   "product": _prod, "product_name": _prod_name}
            # 与顶板同前圆弧：底板是同一块板型，不能顶板圆角、底板直角。
            _tr = next((p.get("_round") for p in groups["top"] if p.get("_round")), None)
            if _tr:
                _bp["_round"] = dict(_tr, role="bottom")
            _b = _box_of(_bp, 0.0, 0.0, _bt / 2.0, size=[W, D, _bt])
            boxes.append(_b)
        elif role == "back" and not groups["back"]:
            _add_skel("背板（AI 骨架）",
                      [W, _DEFAULT_THICK, H],
                      [0.0, -(D / 2.0 - _DEFAULT_THICK / 2.0), H / 2.0])

    if explode:
        for b in boxes:
            b["pos"][0] *= 1.3
            b["pos"][1] *= 1.3
    xs = [b["pos"][0] + s * b["size"][0] / 2.0 for b in boxes for s in (-1, 1)]
    ys = [b["pos"][1] + s * b["size"][1] / 2.0 for b in boxes for s in (-1, 1)]
    zs = [b["pos"][2] + s * b["size"][2] / 2.0 for b in boxes for s in (-1, 1)]
    if not xs:
        return None
    minx, miny, minz = min(xs), min(ys), min(zs)
    for b in boxes:
        b["pos"][0] -= minx
        b["pos"][1] -= miny
        b["pos"][2] -= minz
    # ★ 2026-11-24：BOM 确认外形（产品行净尺寸）就是包络，不再由盒子 BBox 反推
    spec = ({"W": W, "D": D, "H": H} if _bom_fix else
            {"W": max(xs) - minx, "D": max(ys) - miny, "H": max(zs) - minz})
    return {"boxes": boxes, "spec": spec,
            "products": [{"name": "柜体", "parts": len(boxes), "spec": spec}]}


def _cab_add_drawer(boxes, drawer_parts, W, D, H, t_bot, front=None):
    """抽屉组：抽数取「抽底板」件数（两抽柜就摆两个），从前到后搭抽面/抽底/抽侧。

    ★ 2026-10-31（WPDZ 次卧衣柜）：旧实现只搭 1 个抽屉，而且把 400 长的抽侧板
      当成 400 高的抽面，抽屉从柜底一直顶到柜腰。现在按「长 / 高 / 厚」取尺寸：
      抽面高 = 中间值（150），抽宽 ≤ 柜宽 92%，抽深 ≤ 柜深 90%。
    """
    def _nm(p):
        return p.get("name") or ""

    def _sizes(p):
        vs = sorted([float(v) for v in (p.get("size") or [0, 0, 0])[:3]], reverse=True)
        return vs if len(vs) == 3 else [0.0, 0.0, 0.0]

    bottoms = _cab_units([p for p in drawer_parts if "底" in _nm(p)])
    fronts = _cab_units([p for p in drawer_parts if "面" in _nm(p) or "前" in _nm(p)])
    sides = _cab_units([p for p in drawer_parts if "侧" in _nm(p)])
    n = min(max(len(bottoms), len(fronts), (len(sides) + 1) // 2, 1), 6)
    sizes = [_sizes(p) for p in fronts + bottoms + sides]
    dh = next((d[1] for d in sizes if d[1] > 20), 150.0)
    dw = min(max([d[0] for d in sizes] or [W * 0.9]), W * 0.92)
    dd = min(max([d[0] for d in sizes] or [D * 0.85]), D * 0.9)
    _t = 18.0
    _gap = 3.0
    _cw = dw
    # ★ 2026-11-26（用户实报「又出现跟 PDF 不一致的形状」）：B12217 三视图是
    #   **三个抽屉横向并排**（473/482/473 各一行明细，总宽≈柜内宽、离地 200 高），
    #   旧实现不区分「多行明细」与「一行 qty 展开」，一律沿 Z 往上叠 → 三个抽屉
    #   竖着摞成 654 高，跟图纸完全两样。
    #   判据：抽面有 ≥2 条独立明细行，且各行宽度合计装得下柜宽 → 横排（同高一行）；
    #   一行明细靠 qty 展开（衣柜两抽）仍走竖叠。
    _row_w = [min(_sizes(p)[0] or 0.0, W) for p in fronts]
    # 判据二：把 n 个抽面**竖着叠**会占掉柜高一半以上 → 图纸上本来就是并排一排
    #   （B12217：3×218=654 > 828×0.55；WPDZ 衣柜 2×168=336 < 2395×0.55 → 仍旧竖叠）。
    _row_mode = (n >= 2 and all(_row_w)
                 and sum(_row_w) <= W * 1.02
                 and n * (dh + _t) > H * 0.55)
    if _row_mode:
        _gapx = min(2.0, max(0.0, (W - sum(_row_w)) / max(1, len(_row_w) - 1)))
        _cx0 = -(sum(_row_w) + _gapx * (len(_row_w) - 1)) / 2.0
        _cx_list = []
        for _w in _row_w:
            _cx_list.append(_cx0 + _w / 2.0)
            _cx0 += _w + _gapx
        _cw = max(_row_w)
        # 横排时抽数由抽面明细行数决定 —— 旧算法还拿抽屉盒件数参与，
        # 组合件（一个「抽屉盒」拆出侧/底/背）会把 n 撑大，_cx_list 越界。
        n = len(_row_w)
    elif n >= 2 and n * dw < 0.5 * W:      # 抽面规格太小（模板值）→ 按柜宽分格拉宽
        _cw = max(60.0, (W - _gap * (n + 1)) / n)
        _cx_list = []
    else:
        _cx_list = []
    _front = float(front) if front is not None else D / 2.0
    _x0 = -(_cw * n + _gap * (n - 1)) / 2.0
    for i in range(n):
        z = (t_bot + dh / 2.0 if _row_mode
             else t_bot + i * (dh + _t) + dh / 2.0)
        x = ((_cx_list[i] if i < len(_cx_list) else _cx_list[-1]) if _row_mode
             else _x0 + i * (_cw + _gap) + _cw / 2.0)
        _fw = (_row_w[i] if (_row_mode and i < len(_row_w)) else _cw)
        p = (fronts[i] if i < len(fronts) else
             (bottoms[i] if i < len(bottoms) else
              (sides[0] if sides else drawer_parts[0])))
        boxes.append(_box_of(p, x, _front - _t / 2.0, z, size=[_fw, _t, dh]))
        if i < len(bottoms):
            boxes.append(_box_of(bottoms[i], x, _front - dd / 2.0,
                                 z - dh / 2.0 + 5.0, size=[_fw * 0.96, dd, 9.0]))
        for k in range(2):
            j = 2 * i + k
            if j < len(sides):
                _sx = (x - (_fw / 2.0 - 15.0 / 2.0)) if k == 0 else \
                      (x + _fw / 2.0 - 15.0 / 2.0)
                boxes.append(_box_of(sides[j], _sx, _front - dd / 2.0, z,
                                     size=[15.0, dd, dh]))


def _frame_bridge(rec, src, log=None, explode=False):
    """结构图（门式钢架 / 篷房）→ 直接借用三维重建那一份装配摆位；判不准 → None。

    ★ 2026-11-03（用户实报「产生示意图和三维重建不一样，按三维重建的逻辑改造」）：
      示意图以前只认家具/门/柜，25 米框架图被摊平成四腿盒子；三维重建那边却按图纸
      规则落柱、基座、双坡。同一个口径不该写两遍 —— 这里把 BOM 行 + 图面标注交给
      三维重建的核心（biz_3d_frame_asm → assemble_vlm_model(export=False)）。
      只用图纸能确定的量（①属性 ②几何/规则），不调模型，所以不必先跑三维重建。
    """
    log = log or (lambda *_: None)
    try:
        from frontend import biz_3d_frame_asm as _fa
        rows = [r for r in (rec.get("parts") or []) if isinstance(r, dict)]
        if not rows or not _fa.is_frame_rows(rows):
            return None
        pdf = str((rec or {}).get("pdf_path") or src or "")
        # 外形 / 榀位 / 檩条根数全部由装配桥现读图纸（与三维语义链路同一批函数），
        # 这里只负责「要不要走这条路」和如实记日志。
        lay = _fa.build_from_drawing(rows, pdf, explode=explode)
        if lay:
            log("🏗 结构图装配：按图纸 %d 榀落柱/基座、屋面按 %d 根檩条数摆、双坡拟合"
                "（与三维重建同一份摆位代码）· %d 件"
                % ((lay.get("frame") or {}).get("frames") or 0,
                   (lay.get("roof") or {}).get("purlins") or 0,
                   len(lay["boxes"])))
        else:
            log("⚠ 结构图装配未成立（图面尺寸读不到或构件族不符）→ 回退原布局")
        return lay
    except Exception as e:                                       # noqa: BLE001
        log("⚠ 结构图装配桥跳过（回退原布局）：%s: %s"
            % (type(e).__name__, str(e)[:120]))
        return None


def build(key, view="iso", use_ai=True, model=None, force=False, product=None,
          cancel=None, log=None, progress=None):
    """生成/复用一张总装示意图。返回 dict（ok/png/urls/spec/stats/ai/freecad…）。

    · 同签名已产出且非 force → 直接复用（毫秒级）；
    · 同签名并发 → 单飞，只搭一次 OCCT / 只调一次 AI；
    · OpenCASCADE / VLM 任一不可用 → 降级但照常出图，并在 stats 里如实标注。
    · force=True → 跳过缓存、重新生成并覆盖同名产物；但**不先删除旧产物**，
      避免 CadQuery/服务重启中断时把界面上还能看的图清空（旧图保留到新图写成功）。
    """
    log = log or (lambda *_: None)
    progress = progress or (lambda *a, **k: None)
    view = view if view in VIEWS else "iso"
    if not key:
        return {"ok": False, "reason": "缺少图纸名（key）"}

    # ★ 2026-11-25：force 不再先清空 base.*。旧实现「先删后建」在 CadQuery/服务重启中断时
    #   会把三视图之类已有产物直接删没，用户点「生成当前页」后反而变空。
    #   现在 force 只跳过 meta 缓存并让各阶段重新写文件；新图写成功前旧图仍然可用。
    _key_hash = hashlib.md5(key.encode("utf-8")).hexdigest()[:10]
    _prod = (product or "").strip()
    # ★ 2026-11-13：逐产品出图必须有独立 base —— 旧实现 product 只进签名、不进文件名，
    #   三套产品共用同一个 <key>_iso.png，谁最后跑完谁覆盖：总装图被产品图顶掉、
    #   产品卡片拿到的是别人的图。现在产品图落 <key>_iso_<md5(product)[:6]>.*。
    _key_hash = _key_hash_of(key)
    _psuf = _product_suffix(product)
    base = _view_base(key, view, product)
    png = "%s.png" % base

    progress(3, "读取解析记录")
    rec = load_record(key)
    if not rec or not (rec.get("parts") or rec.get("assemblies")):
        return {"ok": False, "reason": "没有「%s」的解析记录（请先解析该总装图）" % key}

    sig, src = _signature(key, rec, use_ai, model, product=(product or ""))
    # ★ 2026-11-04（唯一键：一文件名一条记录）：base 只用 key（取前 10 字符 md5）+ view，
    #   不再拼 sig（BOM 内容哈希）。之前 base 带 sig → BOM 解析结果稍有变化（role 推断、
    #   OCR score 微变）→ sig 变 → 新文件名 → 磁盘堆积多个同 key 的 PNG/JSON/STEP。
    #   现在 base 固定 → 同 key 同 view 重复 build 覆盖同一组文件（force=True 主动清）。
    #   sig 仍保留给锁键 (sig, view) 和 _signature_meta 用于检测"内容是否真的变了"。
    # ★ 2026-11-13：base 已在函数开头（force 清缓存之前）按 key+view+product 算好。

    with _LOCK:
        ev = _INFLIGHT.get((sig, view))
        leader = ev is None
        if leader:
            ev = threading.Event()
            _INFLIGHT[(sig, view)] = ev

    if not leader:
        log("⏳ 同一份 BOM 正在生成，等待并行任务完成…")
        ev.wait(timeout=600)
        meta = _load_meta(base)
        if meta:
            return _result(meta, view, base, from_cache=True)
        return {"ok": False, "reason": "并行生成失败（可重试一次）"}

    t0 = time.time()
    try:
        meta = None if force else _load_meta(base)
        _layout_from = ""
        # ★ 2026-11-25（用户实报「底板消失 / 轮廓全是矩形」）：缓存只认文件名存在，
        #   把 BOM 改动和布局代码升级前的旧 PNG/JSON 继续复用 → 无论怎么重解析都
        #   看不到新底板/新轮廓。命中必须同时满足「BOM 签名一致 + 布局版本一致」。
        if meta and (meta.get("sig") != sig or meta.get("version") != ASM_VERSION):
            log("♻ 缓存已过期（BOM 或布局版本变化），按当前记录重建")
            meta = None
        # ★ 2026-11-26（3D 步骤去重）：当前视角没有有效 meta 时，再找同一份 BOM
        #   的另一视角 meta。三个视角共用归一 / AI 读图 / 布局结果，只重绘当前 PNG；
        #   不再每个视角都把 normalize_parts、ai_structure、_layout_* 重跑一遍。
        #   放在版本校验之后：旧视角 meta 过期时也能回退到另一个已验证的视角。
        if not meta and not force:
            _mv, _mm = _find_layout_meta(key, sig, product=(product or ""),
                                         exclude_view=view)
            if _mm:
                meta = dict(_mm)
                _layout_from = _mv
                log("♻ 复用同一份 BOM 的布局（来源「%s」）→ 跳过部件归一 / AI 读图 / "
                    "重排，只补渲染「%s」" % (VIEWS.get(_mv, _mv), VIEWS[view]))
        if meta and os.path.isfile(png) and not _layout_from:
            log("♻ 命中缓存：同一份 BOM 已生成过（%s）" % os.path.basename(png))
            progress(100, "缓存命中")
            meta["cache_hits"] = int(meta.get("cache_hits") or 0) + 1
            _save_meta(base, meta)
            return _result(meta, view, base, from_cache=True)
        if meta and meta.get("parts"):
            # 同签名换了视角：布局可复用，只补渲染这一张（不重搭 FreeCAD / 不重调 AI）
            log("♻ 复用已有布局，补渲染「%s」" % VIEWS[view])
            progress(60, "渲染 %s" % VIEWS[view])
            # ★ 2026-11-26：非爆炸视角布局完全相同，直接复用布局快照；
            #   不再走 _layout_cabinet/_frame_bridge 等重排（结构图还会重读 PDF）。
            if meta.get("layout_boxes") and (view != "explode"
                                             or meta.get("layout_mode") == "frame3d"):
                lay = {"boxes": [dict(b) for b in (meta.get("layout_boxes") or [])],
                       "spec": meta.get("spec") or {},
                       "products": meta.get("products") or [],
                       "hardware": meta.get("hardware") or [],
                       "notes": meta.get("frame_notes") or [],
                       "frame": meta.get("frame_ref") or {},
                       "roof": meta.get("roof_ref") or {}}
                if view == "explode":
                    # 结构图的爆炸视角只把 x/y 乘 1.08（biz_3d_frame_asm 同一口径），
                    # 不必为重读 PDF 再跑一次 build_from_drawing。
                    for _b in lay["boxes"]:
                        _pos = _b.get("pos") or [0, 0, 0]
                        _pos[0] = float(_pos[0]) * 1.08
                        _pos[1] = float(_pos[1]) * 1.08
                        _pos[2] = float(_pos[2]) * 1.12
                        _b["pos"] = _pos
                log("♻ 布局快照命中：%d 件直接复用（0 重排 / 0 读图）"
                    % len(lay["boxes"]))
                render_png(view, lay["boxes"], lay["spec"], png,
                           meta={"key": key,
                                 "ai_n": len((meta.get("ai") or {}).get("filled") or []),
                                 "ai_struct_n": int((meta.get("ai_struct") or {}).get("parts") or 0),
                                 "n_products": len(lay["products"]),
                                 "freecad_ok": bool((meta.get("freecad") or {}).get("ok")),
                                 "note": _render_note(meta)})
                meta["view"] = view
                meta["png_name"] = os.path.basename(png)
                if _layout_from:
                    meta["layout_from"] = _layout_from
                meta["elapsed"] = round(time.time() - t0, 2)
                _save_meta(base, meta)
                progress(100, "完成")
                return _result(meta, view, base, from_cache=True)
            mode = meta.get("layout_mode")
            if mode in ("struct", "hybrid"):
                items = meta.get("struct_parts") or []
                if mode == "hybrid":
                    lay = _layout_hybrid(items, meta.get("bom_soft") or [],
                                         explode=(view == "explode"))
                else:
                    lay = _struct_layout(items, explode=(view == "explode"))
            elif mode == "lidbox":
                lay = (_layout_lidbox(meta.get("lid_parts") or [],
                                      base_h=float(meta.get("lid_base_h") or 0),
                                      explode=(view == "explode"))
                       or layout(meta["parts"], explode=(view == "explode")))
            elif mode == "cabinet":
                # 模板复制件判定是确定性的：按缓存的板件 + 图纸实测外形重算，
                # 不把集合类中间结果写进 meta（换视角复用同一套外形口径）
                _sus, _forced, _tpl_sigs = _template_info(
                    meta.get("cabinet_parts") or [],
                    meta.get("cabinet_drawing_env") or {})
                lay = (_layout_cabinet(meta.get("cabinet_parts") or [],
                                       {"ok": bool(meta.get("cabinet_env")),
                                        "env": meta.get("cabinet_env"),
                                        "roles": {}, "orients": {},
                                        "skeleton": meta.get("cabinet_skeleton") or {},
                                        "drawing_env": meta.get("cabinet_drawing_env") or {},
                                        "tpl_suspects": _sus,
                                        "tpl_forced": _forced,
                                        "tpl_sig": _tpl_sigs},
                                       explode=(view == "explode"))
                       or layout(meta["parts"], explode=(view == "explode")))
            elif mode == "door":
                lay = (_layout_door(meta["parts"], explode=(view == "explode"), src=src)
                       or layout(meta["parts"], explode=(view == "explode")))
            elif mode == "bunk":
                # 上下铁架床：布局快照优先；没有快照则按原始 BOM 重建（毫秒级）
                lay = _layout_bunk(rec.get("parts"), rec.get("assemblies"), src,
                                   explode=(view == "explode")) \
                    or layout(meta["parts"], explode=(view == "explode"))
            elif mode == "sofa":
                # 钢架沙发座模块：纯尺寸形态判定，换视角按同一份部件重算（毫秒级）
                lay = (_layout_sofa_seat(meta["parts"], explode=(view == "explode"))
                       or layout(meta["parts"], explode=(view == "explode")))
            elif mode == "soft_sofa":
                # 软体沙发：用首次建图时存下的产品包络重算，换视角口径一致
                lay = (_layout_upholstered_sofa(
                           meta["parts"], envelope=meta.get("envelope"),
                           explode=(view == "explode"),
                           product_name=meta.get("product_name") or "",
                           # ★ 2026-11-27：沿用首次建图时的正视剖面，
                           #   保证 iso / threeview / explode 的 3D 造型完全一致
                           front_profile=meta.get("front_profile"))
                       or layout(meta["parts"], explode=(view == "explode")))
            elif mode == "frame":
                lay = (_layout_frame(meta["parts"], explode=(view == "explode"))
                       or layout(meta["parts"], explode=(view == "explode")))
            elif mode == "frame3d":
                # 结构图：换视角按同一份图纸规则现算（确定性、毫秒级），
                # 判据失效才退回缓存盒子摊平，不会把框架画成家具。
                lay = (_frame_bridge(rec, src, log=log, explode=(view == "explode"))
                       or layout(meta["parts"], explode=(view == "explode")))
            else:
                lay = layout(meta["parts"], explode=(view == "explode"))
            render_png(view, lay["boxes"], lay["spec"], png,
                       meta={"key": key, "ai_n": len((meta.get("ai") or {}).get("filled") or []),
                             "ai_struct_n": int((meta.get("ai_struct") or {}).get("parts") or 0),
                             "n_products": len(lay["products"]),
                             "freecad_ok": bool((meta.get("freecad") or {}).get("ok")),
                             "note": _render_note(meta)})
            meta["png_name"] = os.path.basename(png)
            meta["elapsed"] = round(time.time() - t0, 2)
            _save_meta(base, meta)
            progress(100, "完成")
            return _result(meta, view, base, from_cache=True)

        progress(8, "部件归一（规格 / 层级 / 去重）")
        norm = normalize_parts(rec)
        parts = norm["parts"]
        # ★ 2026-11-23：`餐边柜 600×280×1450` 这种「产品框架行」不是板件，
        #   不能建盒；它只作为整柜外形/包络，否则同一套柜被拆成 K03 + 通用两套。
        _frame = next((p for p in parts if p.get("_product_container")), None)
        if _frame:
            parts = [p for p in parts if not p.get("_product_container")]
            log("🧭 产品框架行「%s」%s 仅作整柜包络，不参与板件建盒"
                % (_frame.get("name") or "", _frame.get("spec") or ""))
        envelope = norm.get("envelope") or None
        # ★ 2026-10-28 按 product_prefix 汇总「这份图纸有哪些产品」（用于前端决定
        #   逐产品出多张独立 PNG，还是单图概述）。在过滤前算，保证全量。
        # ★ 2026-10-29 连 assemblies 一起聚：②d 判成总装图但 VLM 没读出构件的产品，
        #   靠部件口占位行（_frame_placeholder）出现在清单里（count=0 / placeholder=True），
        #   前端显示「未读出构件 · 待人工补录」而不是凭空少一张卡片。
        distinct_products_list = _group_products(parts, rec.get("assemblies"))
        # ★ 2026-10-28 逐产品出图（门单 4 图框 → 4 张独立 PNG）：按 product_prefix 过滤，
        #   只渲染指定的那一套产品；不过滤时渲染全部（多产品并排 / 概述）。
        if product:
            _fp = str(product)
            parts = [p for p in parts if str(p.get("product") or "").strip() == _fp]
            if not parts:
                _ph = any(str(a.get("product_prefix") or a.get("product") or "").strip()
                          == _fp and a.get("_frame_placeholder")
                          for a in (rec.get("assemblies") or []))
                return {"ok": False,
                        "placeholder": True,
                        "reason": ("该产品（%s）图框已判为产品总装图，但 VLM 未读出下级构件 "
                                   "→ 待人工补录，暂无可建模部件" % _fp) if _ph
                                  else "该产品（%s）没有可建模的部件" % _fp}
        log("📋 BOM 归一：来源 %d 行 → 可建模 %d 件（去重 %d · 跳过标准件/原材料 %d）"
            % (norm["source_rows"], len(parts), norm["skip"]["重复"],
               norm["skip"]["标准件/紧固件"] + norm["skip"]["原材料"]))
        if not parts:
            return {"ok": False, "reason": "该 BOM 没有可建模的部件（全部为标准件/原材料或缺尺寸）"}

        ai = {"ok": None, "filled": [], "oriented": [], "reason": "未启用 AI"}
        struct = {"ok": False, "parts": [], "reason": "未启用 AI"}
        cab_under = {"ok": False, "env": None, "roles": {}, "orients": {},
                     "reason": "非柜体 / 未启用 AI", "model": "", "image": ""}
        # 顶开柜（翻转门 + 长柜板）几何完全由 BOM 决定，不依赖读图：
        # 图纸只是三视图，VLM 读它既慢又容易把软包立面当成竖门板，直接跳过。
        lid_ready = bool(_lid_doors([p for p in parts if p.get("size")]))
        # ★ 门类图纸（2026-10-26）：门框/门扇几何确定，同样不需要 VLM 猜结构；
        #   走 _layout_door 确定性立面，避免被 _is_cabinet 误当柜体建盒。
        # ★ 2026-10-28 修复：这里**不能**先按 size 过滤 —— 门扇 spec 常只 2 维
        #   （1150x2435 缺厚度）→ size=None，预过滤会把门扇错杀 → 找不到扇 →
        #   门洞=0 → _layout_door 不触发（实测门单走了通用摊平布局，不成门形）。
        #   _door_assemblies 自己会按名字认门扇、只要求框件有尺寸。
        door_groups = _door_assemblies(parts)
        door_ready = bool(door_groups)
        # ★ 2026-11-03（用户口径「产生示意图按三维重建的逻辑走」）：结构图先判，
        #   判中就借用三维重建那份装配（图纸规则现算，不调模型、不依赖先跑三维）。
        # ★ 2026-11-28：上下铁架床几何完全由 BOM 管件决定，不读图、不调 VLM。
        bunk_ready = _is_bunk_bed(rec.get("parts"), rec.get("assemblies"))
        frame_lay = None
        if not lid_ready and not door_ready and not product and not bunk_ready:
            progress(14, "结构图判定 → 与三维重建共用装配口径")
            frame_lay = _frame_bridge(rec, src, log=log, explode=(view == "explode"))
        # ★ 2026-11-24（用户口径「3D 建模不需要重新 AI 解析尺寸，按 BOM 确认尺寸进行」）：
        #   BOM 净尺寸已覆盖绝大多数可建模件 → 直接按确认尺寸搭盒，**不再让 AI 读图/补尺寸**。
        #   只有 BOM 净尺寸本来就缺的图纸，才保留原来的 AI 兜底（不牺牲存量图纸）。
        _bom_n = sum(1 for p in parts if p.get("dims_src") == "bom")
        _sized_n = sum(1 for p in parts if p.get("size"))
        _bom_ready = bool(_bom_n and _bom_n >= max(3, int(_sized_n * 0.8)))
        if use_ai and _bom_ready:
            log("🧊 尺寸取自 BOM 确认（%d/%d 件），按确认尺寸搭盒 —— 跳过 AI 读图 / 补尺寸"
                % (_bom_n, _sized_n))
            use_ai = False
        # ★ 2026-11-26：三个视角共用同一份 AI 结果（结构/柜体理解/补缺/骨架），
        #   不再因为 view 不同把同一份 BOM 的模型调用重复 3 次。
        _ai_key = "%s|force=%d" % (sig, 1 if force else 0)
        if use_ai and not lid_ready and not door_ready and not frame_lay and not bunk_ready:
            # BOM 结构不足（只有整体外形 / 档料标「估」）→ 先让 VLM 读总装图补结构；
            # 结构够用时才走纯补缺（只填空白，避免 AI 覆盖 BOM 既有尺寸）。
            if _needs_structure(parts):
                progress(16, "BOM 结构不足 → AI 读总装图补结构")
                struct = _ai_structure_shared(_ai_key, rec, log=log)
                if not struct.get("ok"):
                    log("⚠ AI 读图补结构未完成：%s（按 BOM 出图）" % struct.get("reason"))
            # 柜体 BOM 明细齐全但需「理解结构」才能正确建盒：让 VLM 读图给出
            # 外形 W/D/H 与每块板件角色（修正 _guess_orient 误判）；理解不到则回退名称角色。
            elif _is_cabinet(parts):
                progress(16, "柜体结构理解 → AI 读图确定外形与板件角色")
                cab_under = _ai_cabinet_understand_shared(_ai_key, rec, parts, log=log)
                if not cab_under.get("ok"):
                    log("⚠ 柜体结构理解未完成：%s（按板件名称角色确定性建盒）"
                        % cab_under.get("reason"))
            if not struct.get("ok") and not cab_under.get("ok"):
                progress(18, "AI 补缺（只填空白）")
                ai = _ai_supplement_shared(_ai_key, parts, model=model, log=log)
                if not ai.get("ok"):
                    log("⚠ AI 补缺未完成：%s（继续用确定性布局）" % ai.get("reason"))
        elif lid_ready:
            log("📐 顶开柜按 BOM 出图（盖板/柜板/软包位置确定，无需读图）")
        elif door_ready:
            log("📐 门类图纸按 BOM 出图（门框 U 形 + 门扇立面几何确定，无需读图）")
        elif bunk_ready:
            log("🛏 上下铁架床按 BOM 管件出图（立管/床框/床板横管/护栏，无需读图）")
        elif frame_lay:
            log("🏗 结构图按图纸规则出图（榀位/基座/双坡由图面标注推算，无需读图）")
        if cancel is not None and cancel.is_set():
            return {"ok": False, "reason": "__CANCELLED__"}

        built = [p for p in parts if p.get("size")]
        missing = [{"id": p["id"], "name": p["name"], "spec": p.get("spec") or "",
                    "reason": "缺尺寸（AI 未补到）" if use_ai else "缺尺寸"}
                   for p in parts if not p.get("size")]
        if not built and not struct.get("ok") and not frame_lay:
            return {"ok": False,
                    "reason": "所有部件都缺外形尺寸，无法搭建（已让 AI 补缺，仍无可用尺寸）"}

        progress(30, "确定性布局（按装配层级）")
        soft_bom = [{"name": p["name"], "size": p["size"], "spec": p.get("spec") or "",
                     "qty": p.get("qty") or 1, "color": p.get("color") or "#999999",
                     "material": p.get("material") or ""}
                    for p in built if _SOFT_RE.search(p["name"] or "")
                    and not _PANEL_RE.search(p["name"] or "")]
        lid_base = _lid_base_hint(struct.get("parts") or [])
        lay, mode = None, ""
        # ★ 2026-11-28：上下铁架床必须用原始 BOM（含 Ø 管件）建床，不能走
        #   normalize_parts 后的 built —— 管件会因「无三轴尺寸」被丢掉，只剩包装。
        _bunk_lay = _layout_bunk(rec.get("parts"), rec.get("assemblies"), src,
                                 explode=(view == "explode"))
        if _bunk_lay:
            lay, mode = _bunk_lay, "bunk"
            log("🛏 识别为上下铁架床：4 立管 + 上下床框 + %d 根床板横管 + 护栏"
                % sum(1 for b in lay["boxes"] if b.get("group") == "床板横管"))
        skel = {"ok": False, "per_product": {}, "reason": "未启用 AI"}
        # ★ 2026-10-31：图框几何补强量到的每产品外形（图纸实测）带进柜体布局，
        #   用来校准/确认板件推出的包络 —— 见 _drawing_envs 的说明。
        draw_envs = _drawing_envs(rec)
        if envelope and envelope.get("size"):
            _env_key = str(envelope.get("product") or "").strip() or "柜体"
            draw_envs.setdefault(_env_key, [float(x) for x in envelope["size"][:3]])
        # 品类事实优先：有「翻转门 + 长柜板」→ 顶开收纳柜（盖板在顶、软包在正面）。
        # 这类图纸 VLM 极易把软包立面读成竖向门板，不能把结构交给它猜。
        if frame_lay:
            # ★ 2026-11-03：门式钢架/篷房总装图 —— 摆位来自三维重建那一份装配核心
            lay, mode = frame_lay, "frame3d"
        if not lay and _lid_doors(built):
            lay = _layout_lidbox(built, base_h=lid_base, explode=(view == "explode"))
            if lay:
                mode = "lidbox"
                log("📐 识别为顶开收纳柜：翻转盖板在柜顶，软包按正立面分格")
        if not lay and door_ready:
            # 传全量 parts（不按 size 滤）：门扇可无尺寸（spec 2 维），_leaf_dims
            # 会从 spec_translated/spec 兜底取高宽；框件由 _door_assemblies 保证有尺寸。
            lay = _layout_door(parts, explode=(view == "explode"), src=src)
            if lay:
                mode = "door"
                log("📐 识别为门类图纸：门框（竖套/横套）+ 门扇立面搭建（%d 个门洞）"
                    % len(door_groups))
        # ★ 2026-11-27（用户实报「图片1 示意图/3D 都不是沙发」）：产品名判为沙发时，
        #   软包件不能被 _CAB_ROLE 的「软包→door」劫持成柜体板件。品类判定优先于柜体。
        if not lay and _is_soft_sofa(built, rec.get("product_name") or "", log=log):
            # ★ 2026-11-27：形状优先取**真实图片轮廓**（仅当轮廓可信 + 视角一致）。
            #   实景照片拿不到可信轮廓时给 None，布局自动回退「沙发品类先验剖面」。
            _es = (envelope or {}).get("size") if isinstance(envelope, dict) else None
            _fprof = (_image_front_profile(rec, _es[0], _es[2])
                      if (_es and len(_es) >= 3) else None)
            lay = _layout_upholstered_sofa(built, envelope=envelope,
                                           explode=(view == "explode"),
                                           product_name=rec.get("product_name") or "",
                                           front_profile=_fprof)
            if lay:
                mode = "soft_sofa"
                log("🛋 识别为软体沙发：按产品包络摆座垫/靠背/扶手（%d 件，轮廓来源：%s）"
                    % (len(lay["boxes"]),
                       "真实图片轮廓" if lay.get("profile_source") == "image_contour"
                       else "沙发品类先验剖面"))
        if not lay and _is_cabinet(built):
            # ★ 2026-10-30：AI 骨架推断（**不需要图纸图片**）。整装订单的图框常不可
            #   访问（WPDZ 实测 img_dir 不在工作区），而 BOM 名称写成「见光板/柜体板件」
            #   推不出侧板/顶板/底板 → 柜子只剩门板悬空、完全不像柜子。
            #   这里让 LLM 读明细给「外形 + 缺哪些结构板」，骨架板由 env 几何确定性生成。
            if use_ai:
                if _cabinet_core_roles_complete(built):
                    log("✅ 柜体侧/顶/底/背核心板已齐全，跳过 AI 骨架（不重复补板/不排队等模型）")
                else:
                    progress(20, "AI 推断柜体骨架（外形 + 缺失结构板）")
                    skel_key = "%s|force=%s" % (sig, "1" if force else "0")
                    skel = _ai_cabinet_skeleton_shared(skel_key, built, model=model, log=log)
                    if not skel.get("ok"):
                        log("⚠ AI 骨架未完成：%s（按板件名称角色确定性建盒）"
                            % skel.get("reason"))
            und_cab = dict(cab_under) if cab_under.get("ok") else {}
            if skel.get("ok"):
                und_cab["skeleton"] = skel["per_product"]
            if draw_envs:
                und_cab["drawing_env"] = draw_envs
            # ★ 2026-11-24（用户口径「按 BOM 确认尺寸进行」）：BOM 产品行的净尺寸
            #   （净长×净宽×净高）直接作整柜外形；单产品才用，多套并排时不套同一外形。
            if (envelope and envelope.get("size") and envelope.get("src") == "bom"
                    and len(distinct_products_list or []) <= 1):
                try:
                    _ev = [float(x) for x in envelope["size"][:3]]
                    und_cab["bom_env"] = {"W": _ev[0], "D": _ev[1], "H": _ev[2]}
                    log("📦 整柜外形取自 BOM 确认：%.0f×%.0f×%.0f mm" % (_ev[0], _ev[1], _ev[2]))
                except (TypeError, ValueError):
                    pass
            # ★ 2026-10-31：板件明细是模板复制的产品（重解析后 GEN-02/03/05/06
            #   明细全同款）→ 外形改听图纸实测，不信板件取 max / AI 照抄模板
            _sus, _forced, _tpl_sigs = _template_info(built, draw_envs)
            if _sus:
                und_cab["tpl_suspects"] = _sus
                und_cab["tpl_forced"] = _forced
                und_cab["tpl_sig"] = _tpl_sigs
            lay = _layout_cabinet(built, und_cab or None,
                                 explode=(view == "explode"))
            if lay:
                mode = "cabinet"
                _srcs = []
                if skel.get("ok"):
                    _srcs.append("AI 骨架")
                if cab_under.get("ok"):
                    _srcs.append("AI 结构理解")
                log("📐 识别为定制柜体：按板件角色建盒（侧/顶/底/背/层/门/抽）· %s"
                    % (" + ".join(_srcs) if _srcs else "名称角色判定"))
        if not lay:
            if struct.get("ok"):
                if sum(1 for p in parts if p.get("size")) <= 2:
                    lay = _struct_layout(struct["parts"], explode=(view == "explode"))
                    mode = "struct"
                else:
                    lay = _layout_hybrid(struct["parts"], built, explode=(view == "explode"))
                    mode = "hybrid"
            else:
                # ★ 2026-11-06：钢架沙发座模块（管框 + 钣金座面）先试 —— 这类图的
                #   BOM 全是规格串命名，_layout_frame 的四腿/横档名称判据必然落空，
                #   会摊成「一排碎砖」。_layout_sofa_seat 只看尺寸形态，判不出返回 None。
                lay = _layout_sofa_seat(built, explode=(view == "explode"))
                if lay:
                    mode = "sofa"
                    log("🛋 识别为钢架沙发座模块：4 腿 + 管框围合 + 座面板 "
                        "（按管长/截面形态判角色，不看件名）")
                if not lay:
                    lay = _layout_frame(built, explode=(view == "explode"))
                    mode = "frame" if lay else "bom"
                if not lay:
                    lay = layout(built, explode=(view == "explode"))
        if not lay["boxes"]:
            return {"ok": False, "reason": "布局失败（无有效几何）"}
        if mode in ("door", "frame3d"):
            # 门扇靠 spec 兜底建模（size=None 但 _leaf_dims 可取高宽）→ 不再误报缺尺寸；
            # 结构图同理：配件行（基座/屋脊角）图面本就不标尺寸，摆位长度由代码推出。
            _placed = {str(b.get("name") or "") for b in lay["boxes"]}
            missing = [m for m in missing if str(m.get("name") or "") not in _placed]
        log("📐 布局完成：%d 件 / %d 套产品 · 包络 %.0f×%.0f×%.0f mm"
            % (len(lay["boxes"]), len(lay["products"]),
               lay["spec"]["W"], lay["spec"]["D"], lay["spec"]["H"]))

        # ★ 2026-10-31：优先 CadQuery/B-Rep 参数化重建（DXF 约束 → 实体 → 尺寸/
        #   拓扑闭合/装配关联三道校验），校验不过或模块异常才回退 OpenCASCADE 搭盒。
        #   旧字段（png/step/stl/glb/html/freecad）原义保留，前端无感。
        #   爆炸视图不重建装配体：STEP/STL 必须是「装好的」工程模型，爆炸几何
        #   只服务本视角的 PNG/预览；已建成的装配实体直接复用。
        # ★ 2026-11-26（3D 去重）：B-Rep/OpenCASCADE 是「同一套装配」的工程产物，不能按
        #   视角各建一份。先算布局签名，再找同签名已有的 *.brep.json；没有才落到
        #   唯一的 <key>_brep base。iso/threeview 共用 STEP/STL/GLB/HTML，explode 只读。
        brep, brep_ok = None, False
        _lay_sig = ""
        try:
            from frontend import biz_brep_build as _brepm
            _lay_sig = _brepm.layout_signature(lay["boxes"], lay["spec"], lay["products"],
                                               key=key)
        except Exception:                                    # noqa: BLE001
            _lay_sig = ""
        _engine = _engine_base(key, product=(product or ""), layout_sig=_lay_sig,
                               prefer_existing=True)
        _fc_base = _engine if view != "explode" else base
        if view == "explode":
            try:
                _bm = _brepm.load_brep_meta(_engine) or {}
                if _bm and _bm.get("layout_sig") != _lay_sig:
                    log("♻ 爆炸视图 B-Rep 缓存与当前 BOM 尺寸不一致（%s ≠ %s），按当前布局重建"
                        % (str(_bm.get("layout_sig") or "旧版无指纹")[:12], str(_lay_sig)[:12]))
                    _bm = {}
                if _bm.get("ok") and os.path.isfile(_engine + ".step"):
                    brep = {"ok": True, "reused": True,
                            "engine": _bm.get("engine") or "cadquery-brep",
                            "mode": "复用装配实体", "secs": 0,
                            "step": _engine + ".step",
                            "stl": _engine + ".stl" if os.path.isfile(_engine + ".stl") else "",
                            "glb": _engine + ".glb" if os.path.isfile(_engine + ".glb") else "",
                            "html": _engine + ".html" if os.path.isfile(_engine + ".html") else "",
                            "report": _bm.get("report") or {},
                            "dxf": _bm.get("dxf") or {},
                            "version": _bm.get("version") or ""}
            except Exception:                                # noqa: BLE001
                brep = None
        else:
            progress(40, "CadQuery/B-Rep 参数化重建 + 几何校验")
            try:
                brep = _brepm.build_brep(
                    lay["boxes"], lay["spec"], lay["products"], _engine,
                    key=key,
                    dxf_path=(src if str(src).lower().endswith((".dwg", ".dxf")) else ""),
                    vlm="repair", model=model, force=force,
                    cancel=cancel, log=log, progress=progress, exploded=False,
                    preview={"name": "%s · 总装三维示意" % key,
                             "title": "%s · 总装三维示意" % key,
                             # ★ 2026-11-24：尺寸来源如实传到交互三维预览页
                             "dims_basis": ("BOM 确认净尺寸" if _bom_ready else ""),
                             "hardware": lay.get("hardware") or [],
                             "source_pdf": src})
            except Exception as e:                           # noqa: BLE001
                brep = {"ok": False, "reason": "B-Rep 模块异常：%s: %s"
                        % (type(e).__name__, str(e)[:200])}
            if not brep.get("ok"):
                log("⚠ B-Rep 未通过：%s → 回退 OpenCASCADE (CadQuery/OCP) 搭实体"
                    % (brep.get("reason") or "未知"))
        brep_ok = bool(brep and brep.get("ok"))
        if brep_ok:
            fc = {"ok": True, "reason": "", "secs": brep.get("secs") or 0,
                  "step": os.path.basename(brep.get("step") or ""),
                  "stl": os.path.basename(brep.get("stl") or ""),
                  "engine": brep.get("engine") or "occt"}
            if not brep.get("reused"):
                log("🧩 B-Rep 实体就绪（%s · %.1fs）"
                    % (brep.get("mode") or "cadquery", float(brep.get("secs") or 0)))
        else:
            progress(44, "OpenCASCADE 搭建（CadQuery/OCP → STEP/STL）")
            # ★ 2026-11-28：FreeCAD 已从三维链路移除，回退也统一走项目内 CadQuery/OCP。
            fc = ensure_occt(lay["boxes"], _fc_base, cancel=cancel, log=log, force=force)
            if not fc.get("ok"):
                log("⚠ OpenCASCADE 未完成：%s" % fc.get("reason"))

        progress(64, "渲染 %s" % VIEWS[view])
        # ★ 2026-11-24：柜体功能五金（铰链/拉手/门吸/柜脚/连接件…）按名称汇总进
        #   hardware 清单，与结构图同口径，前端预览页/清单可直接消费。
        cab_hw = []
        if mode == "cabinet":
            _hw_map = {}
            for b in lay["boxes"]:
                nm = b.get("name") or ""
                if not _HW_FITTING_RE.search(nm):
                    continue
                ent = _hw_map.setdefault(
                    nm, {"name": nm, "spec": b.get("spec") or "",
                         "material": b.get("material") or "",
                         "qty": 0, "size": b.get("size") or [],
                         "schematic": bool(b.get("schematic"))})
                ent["qty"] += 1          # 每个摆出的五金盒计 1 件（盒上 qty 是行数量）
            cab_hw = list(_hw_map.values())
        meta = {
            "ok": True, "key": key, "sig": sig, "view": view,
            # ★ 2026-11-13：逐产品产物要能区分（前端卡片、下载名、缓存都靠它）
            "product": _prod,
            "drawing": src,
            # ★ 2026-11-24（用户口径）：尺寸来源写实话 —— BOM 净尺寸齐全时全部按确认值，
            #   前端不必再显示「三视图矢量实测 / AI 补缺」这类与事实不符的来源。
            "dims_basis": ("BOM 确认净尺寸" if _bom_ready else ""),
            "dims_bom_n": _bom_n,
            "dims_sized_n": _sized_n,
            "source": ("上下铁架床：立管 + 上下床框 + 床板横管 + 护栏（BOM 管件规格）"
                       if mode == "bunk" else
                       "BOM 确认尺寸 + 按角色建盒（定制柜体）"
                       if (mode == "cabinet" and _bom_ready) else
                       "大模型理解结构 + 按角色建盒（定制柜体）" if mode == "cabinet" else
                       "BOM 柜体 + 图纸软包（顶开柜）" if mode == "lidbox" else
                       "AI 读总装图推测结构（BOM 无明细）" if mode == "struct" else
                       "AI 读图结构 + BOM 软包（混合）" if mode == "hybrid" else
                       "图纸规则榀位/双坡（与三维重建同一装配）" if mode == "frame3d" else
                       "管框座模块按尺寸形态装配（腿/框/座面/弹簧）" if mode == "sofa" else
                       "软包沙发按产品包络与 BOM 数量摆位（座垫/靠背/扶手）"
                       if mode == "soft_sofa" else
                       ("PDF 总装图" if src.lower().endswith(".pdf") else
                        ("DWG 总装图" if src.lower().endswith(".dwg")
                         else ("DXF 总装图" if src else "BOM 库（未找到源图）")))),
            "spec": lay["spec"], "products": lay["products"], "parts": lay["boxes"],
            # ★ 2026-11-27：软体沙发换视角重排要用首次的产品包络（避免只靠盒反推）
            "envelope": envelope, "product_name": rec.get("product_name") or "",
            # ★ 2026-11-27：正视剖面（真实图片轮廓或品类先验）—— 换视角重排时
            #   直接复用同一剖面，保证三个视角的 3D 造型一致；非沙发为 None。
            "front_profile": (lay.get("front_profile") if mode == "soft_sofa" else None),
            "profile_source": (lay.get("profile_source") if mode == "soft_sofa" else ""),
            # ★ 2026-11-26：非爆炸视角的布局快照 —— 换视角（iso↔threeview）直接复用，
            #   不再重跑 normalize/AI/_layout_*；爆炸视角按 explode=True 现算，快照留空。
            "layout_boxes": ([dict(b) for b in lay["boxes"]]
                             if view != "explode" else []),
            "layout_from": _layout_from,
            # ★ 2026-11-03：结构图的五金（数量按图纸规则）与摆位口径说明，
            #   前端与预览页都直接消费；非结构图为空，不影响既有字段。
            "hardware": ((lay.get("hardware") or []) if mode == "frame3d"
                         else cab_hw),
            "frame_notes": ([str(n) for n in (lay.get("notes") or [])]
                            if mode == "frame3d" else []),
            "frame_ref": (lay.get("frame") or {}) if mode == "frame3d" else {},
            "roof_ref": (lay.get("roof") or {}) if mode == "frame3d" else {},
            "layout_mode": mode,
            # ★ 2026-10-28 这份图纸的全部产品（按 product_prefix 分组）；前端据此
            #   决定「逐产品出 4 张独立 PNG」还是「单图概述」。
            "distinct_products": distinct_products_list,
            "cabinet_parts": built if mode == "cabinet" else [],
            "cabinet_env": (cab_under.get("env") if (mode == "cabinet" and cab_under.get("ok")) else None),
            # ★ AI 骨架（按产品）——缓存复用示意图时必须带上，否则换视角会退回无骨架版本
            "cabinet_skeleton": (skel.get("per_product") if (mode == "cabinet" and skel.get("ok")) else {}),
            # ★ 图框几何实测外形（按产品）——换视角重排柜体时必须沿用同一外形
            "cabinet_drawing_env": (draw_envs if mode == "cabinet" else {}),
            "ai_skeleton": {"ok": bool(skel.get("ok")),
                            "model": skel.get("model") or "",
                            "reason": skel.get("reason") or "",
                            "products": sorted((skel.get("per_product") or {}).keys())},
            "ai_cabinet": {"ok": bool(cab_under.get("ok")),
                           "model": cab_under.get("model") or "",
                           "reason": cab_under.get("reason") or "",
                           "image": os.path.basename(cab_under.get("image") or "")},
            "struct_parts": (struct.get("parts") or []) if mode in ("struct", "hybrid") else [],
            "bom_soft": soft_bom if mode == "hybrid" else [],
            "lid_parts": built if mode == "lidbox" else [],
            "lid_base_h": lid_base if mode == "lidbox" else 0,
            "ai": {"ok": ai.get("ok"), "filled": ai.get("filled") or [],
                   "oriented": ai.get("oriented") or [],
                   "reason": ai.get("reason") or ""},
            "ai_struct": {"ok": bool(struct.get("ok")),
                          "parts": len(struct.get("parts") or []),
                          "model": struct.get("model") or "",
                          "reason": struct.get("reason") or "",
                          "image": os.path.basename(struct.get("image") or "")},
            "missing": missing,
            "occt": {"ok": bool(fc.get("ok")), "reason": fc.get("reason") or "",
                        "engine": fc.get("engine") or "occt",
                        "step": os.path.basename(fc.get("step") or ""),
                        "stl": os.path.basename(fc.get("stl") or ""),
                        "secs": fc.get("secs") or 0},
            # 兼容既有前端字段名；内容已经是 OpenCASCADE，不再是 FreeCAD。
            "freecad": {"ok": bool(fc.get("ok")), "reason": fc.get("reason") or "",
                        "engine": fc.get("engine") or "occt",
                        "step": os.path.basename(fc.get("step") or ""),
                        "stl": os.path.basename(fc.get("stl") or ""),
                        "secs": fc.get("secs") or 0},
            # ★ 2026-10-31 B-Rep 校验摘要（完整报告在 <base>.brep.json）：
            #   gates 四道闸门 / counts 实体数 / dxf 证据口径，界面与排障共用。
            "brep": ({"ok": True, "engine": brep.get("engine") or "",
                      "mode": brep.get("mode") or "",
                      "version": brep.get("version") or "",
                      "secs": brep.get("secs") or 0,
                      "reused": bool(brep.get("reused")),
                      "gates": (brep.get("report") or {}).get("gates") or {},
                      "counts": (brep.get("report") or {}).get("counts") or {},
                      "dxf": brep.get("dxf") or {},
                      "constraints": os.path.basename(brep.get("constraints_path") or "")}
                     if brep_ok else
                     {"ok": False, "reason": (brep or {}).get("reason") or "未执行"}),
            "engine": "cadquery-brep" if brep_ok else "occt",
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "version": ASM_VERSION,
        }
        render_png(view, lay["boxes"], lay["spec"], png,
                   meta={"key": key, "ai_n": len(ai.get("filled") or []),
                         "ai_struct_n": int(meta["ai_struct"].get("parts") or 0),
                         "n_products": len(lay["products"]),
                         "freecad_ok": bool(fc.get("ok")),
                         "note": _render_note(meta)})
        meta["png_name"] = os.path.basename(png)

        ex = {}
        if brep_ok and all(os.path.isfile(brep.get(k) or "") for k in ("glb", "html")):
            # B-Rep 成功时外观网格与实体同源（三角化 + PBR 材质），不再重复搭盒子预览。
            # 爆炸视图也复用装配版 GLB/HTML（爆炸只是 PNG 视角；交互页自带爆开滑杆，
            # 若用爆炸盒重导会把工程预览覆盖成「散开」的，切回轴测就错位了）。
            ex = {"glb": brep.get("glb"), "html": brep.get("html")}
            log("🎨 外观网格：B-Rep 三角化 + PBR 材质（GLB / 预览）")
        else:
            progress(82, "导出 GLB / 交互预览")
            # ★ 2026-11-26：iso/threeview 布局完全一致，预览 GLB/HTML 共用一份；
            #   爆炸视角落回本视角 base（爆炸盒不能覆盖工程预览）。
            _preview_base = _fc_base
            r3d = {"spec": lay["spec"], "parts": lay["boxes"],
                   "hardware": lay.get("hardware") or [],
                   "name": "%s · 总装三维示意" % key,
                   "source_pdf": src,
                   "route": ("上下铁架床：4 立管 + 上下床框 + 床板横管 + 护栏" if mode == "bunk"
                             else "大模型理解结构 + 按角色建盒 + OpenCASCADE 搭盒" if mode == "cabinet"
                             else ("AI 读总装图拆结构 + OpenCASCADE 搭盒" if mode in ("struct", "hybrid")
                                   else ("顶开柜柜体 + 翻转盖板 + 软包靠背" if mode == "lidbox"
                                         else ("图纸规则榀位 + 双坡装配（同三维重建）" if mode == "frame3d"
                                               else ("四腿框架装配 + OpenCASCADE 搭盒" if mode == "frame"
                                                     else "总装 BOM + OpenCASCADE 搭盒 + AI 补缺")))))}
            # ★ 2026-11-13（用户口径「最近一次重建的模型要能正确加载并展示」）：
            #   走到这里说明布局/B-Rep 是**本次重新算出来的**，交互预览必须同步重写；
            #   旧实现只在 force 时才重写，于是改了模型仍加载到上一次的 HTML（看起来"没更新"）。
            ex = _export_preview(r3d, _preview_base, log=log, force=True)
        meta["glb"] = os.path.basename(ex.get("glb") or "")
        meta["html"] = os.path.basename(ex.get("html") or "")

        meta["ok"] = True
        meta["view"] = view
        meta["layout_from"] = _layout_from
        meta["elapsed"] = round(time.time() - t0, 2)
        _save_meta(base, meta)
        _gc()
        progress(100, "完成")
        log("✅ 完成：%s · %d 件 · AI 补 %d 项 · %s %s · %.1fs"
            % (VIEWS[view], len(lay["boxes"]), len(ai.get("filled") or []),
               "B-Rep" if brep_ok else "OpenCASCADE",
               "OK" if fc.get("ok") else "降级", time.time() - t0))
        return _result(meta, view, base, from_cache=False)
    finally:
        with _LOCK:
            _INFLIGHT.pop((sig, view), None)
        ev.set()


def _parts_table_rows(parts):
    """把摆放盒聚合成** BOM 行**，供部件板表格消费。

    2026-11-25 用户实报「多了个拉手数量 1 的数据重复了」：`09拉手` BOM 数量 2，
    3D 要在左右门各摆一根拉手 → `_cab_units` 展开成两个 box，都是 qty=1；
    部件板表格直接把 box 逐条列出来，就成了两行「09拉手 ×1」。
    这不是多了一根拉手，而是同一条 BOM 行被摆成两个可见单元。表格必须按
    id+name+spec+product 归并、数量相加，3D 仍保留每个 box 的真实坐标。
    """
    rows, by_key = [], {}
    for b in (parts or []):
        if not isinstance(b, dict):
            continue
        key = (str(b.get("id") or ""), str(b.get("name") or ""),
               str(b.get("spec") or ""), str(b.get("product") or ""),
               str(b.get("group") or ""))
        row = by_key.get(key)
        if row is None:
            row = {
                "name": b.get("name") or "",
                "spec": b.get("spec") or "",
                "material": b.get("material") or "",
                "group": b.get("group") or "",
                "color": b.get("color") or "#b9c4cf",
                "qty": 0,
                "units": 0,
                "size": list(b.get("size") or []),
                "pos": list(b.get("pos") or []),
                "product": b.get("product") or "",
                "ai": bool(b.get("ai")),
            }
            for _k in ("schematic", "qty_basis", "dims_note", "symmetry"):
                if b.get(_k):
                    row[_k] = b[_k]
            by_key[key] = row
            rows.append(row)
        try:
            q = int(float(b.get("qty") or 1))
        except (TypeError, ValueError):
            q = 1
        row["qty"] += max(1, q)
        row["units"] += 1
    return rows, sum(r["qty"] for r in rows)


def _result(meta, view, base, from_cache=False):
    """把落盘 meta 转成前端可直接消费的响应（含 URL、统计）。

    2026-11-04 前端加了"部件板视图"需要完整 parts 数组 —— 从 meta["parts"]（每个
    box 有 name/spec/size/pos/color/qty/group/material/product/ai）带出去。
    为了不让响应体爆炸，每个 box 只挑前端需要的字段（去掉冗余）。
    """
    # ★ 2026-11-04：精简 parts —— 每个 box 只保留前端需要的字段
    # ★ 2026-11-25：按 BOM 行聚合，避免 qty=2 的拉手/门板/层板在部件板里显示成
    #   两行「×1」；3D meta["parts"] 仍是逐盒坐标，不受影响。
    _parts_out, _pieces = _parts_table_rows(meta.get("parts") or [])
    png_name = os.path.basename(base) + ".png"
    if not os.path.isfile(os.path.join(OUT_DIR, png_name)):
        return {"ok": False, "reason": "示意图文件缺失（请重新生成）"}
    # ★ 2026-11-13：交互预览页可能只存在于 <base>.html（B-Rep 那一路写的不进 meta["html"]），
    #   这里按磁盘现状兜底取最新的一份，并把 mtime 当版本号带出去 —— 前端拿它给
    #   img / iframe 加 ?v=，避免浏览器缓存旧图旧页（「明明重建了却还是老模型」）。
    _html = meta.get("html") or ""
    _html_path = os.path.join(OUT_DIR, _html) if _html else ""
    if not (_html and os.path.isfile(_html_path)):
        _alt = os.path.basename(base) + ".html"
        _html = _alt if os.path.isfile(os.path.join(OUT_DIR, _alt)) else ""
        _html_path = os.path.join(OUT_DIR, _html) if _html else ""
    _ts = 0
    try:
        if _html_path and os.path.isfile(_html_path):
            _ts = int(os.path.getmtime(_html_path))
        _png_path = os.path.join(OUT_DIR, png_name)
        _ts = max(_ts, int(os.path.getmtime(_png_path)))
    except OSError:
        _ts = 0
    ai = meta.get("ai") or {}
    fc = meta.get("freecad") or {}
    return {
        "ok": True, "key": meta.get("key"), "view": view, "label": VIEWS.get(view, view),
        "product": meta.get("product") or "",
        "png": "/api/assembly/file/" + png_name,
        "png_name": png_name,
        "glb": ("/api/assembly/file/" + meta["glb"]) if meta.get("glb") else "",
        "preview": ("/api/assembly/file/" + _html) if _html else "",
        "ts": _ts,
        "step": ("/api/assembly/file/" + fc["step"]) if fc.get("step") else "",
        "stl": ("/api/assembly/file/" + fc["stl"]) if fc.get("stl") else "",
        "spec": meta.get("spec") or {},
        "products": meta.get("products") or [],
        "parts": _parts_out,
        "parts_n": len(_parts_out),
        "parts_rows": len(_parts_out),
        "pieces_n": _pieces,
        "stats": {
            "parts": len(meta.get("parts") or []),
            "products": len(meta.get("products") or []),
            "ai_filled": len(ai.get("filled") or []),
            "missing": len(meta.get("missing") or []),
            "freecad": bool(fc.get("ok")),
            "cache": bool(from_cache),
            "secs": fc.get("secs") or 0,
        },
        "ai": ai,
        "ai_struct": meta.get("ai_struct") or {},
        "layout_mode": meta.get("layout_mode") or "",
        # ★ 2026-10-28 这份图纸的全部产品（按 product_prefix 分组）；前端据此
        #   决定「逐产品出多张独立 PNG」还是「单图概述」。
        "distinct_products": meta.get("distinct_products") or [],
        "missing": meta.get("missing") or [],
        # ★ 2026-11-03 结构图：五金清单（按图纸数量）与摆位口径说明；非结构图为空
        "hardware": meta.get("hardware") or [],
        "frame_notes": meta.get("frame_notes") or [],
        "freecad": fc,
        # 新口径：三维引擎是 OpenCASCADE（CadQuery/OCP）；freecad 字段仅为兼容旧前端。
        "occt": meta.get("occt") or fc,
        # ★ 2026-10-31 三维引擎口径：B-Rep（CadQuery 参数化实体 + 几何校验）或 OCCT 回退
        "engine": meta.get("engine") or "occt",
        "brep": meta.get("brep") or {},
        "source": meta.get("source") or "",
        # ★ 2026-11-24：尺寸来源（BOM 确认净尺寸时非空）——前端据此显示，不再写「三视图矢量实测」
        "dims_basis": meta.get("dims_basis") or "",
        "dims_bom_n": int(meta.get("dims_bom_n") or 0),
        "dims_sized_n": int(meta.get("dims_sized_n") or 0),
        "drawing": meta.get("drawing") or "",
        "created": meta.get("created") or "",
        "from_cache": bool(from_cache),
    }


if __name__ == "__main__":
    import sys
    k = sys.argv[1] if len(sys.argv) > 1 else "A项目图纸"
    v = sys.argv[2] if len(sys.argv) > 2 else "iso"
    r = build(k, view=v, use_ai=True,
              log=lambda s: print(s), progress=lambda p, s="": print("  %3d%% %s" % (p, s)))
    print(json.dumps({x: r.get(x) for x in ("ok", "png", "step", "glb", "spec",
                                            "stats", "reason")},
                     ensure_ascii=False, indent=1))

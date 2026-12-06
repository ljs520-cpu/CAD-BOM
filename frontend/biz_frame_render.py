# -*- coding: utf-8 -*-
"""biz_frame_render —— 图框渲染管线（① 前端区）。

阶段二（2026-10-15）：**正文已从 backend/engine_bom.py 迁入本模块**。
引擎内保留同名「薄包装」入口（同签名/同行为），调用方无感。
本模块**不再**向引擎做属性转发（阶段一的 __getattr__ 转发壳已下线），故不会重复加载引擎副本。

业务逻辑链（四段）
------------------
[输入]     图纸页（PDF / DWG→DXF）+ 图框候选
[业务规则] 阅读顺序排序（_sort_frames_reading_order）；图框指纹复用（_render_frame_sig，命中即免渲）；
           无图框降级视图聚类（_cad_fallback_view_frames）；中文字体换 simhei（_fix_dxf_text_fonts）
[核心计算] 图框原生渲染（_cad_render_frames_vector → _render_frames_vector_crop
           → backend/cadrender_native.py，直接 cadrender PNG）；
           页面图降采样（_shrink_image_for_vlm → common/image_utils）
[输出]     构件级页面图列表（_cad_render_frame_images）+ 页面 PDF（render_pdf）

依赖注入（引擎侧入口传入，避免按中文名 import 引擎得到第二份副本）
--------------------------------------------------------------------
· engine ：引擎「依赖门面」（types.SimpleNamespace），提供本模块用到的引擎内部件：
            _ttf_has_cjk / cad_img_dir_for / file_digest / find_same_content /
            _frame_file_names / _cad_dwg_to_dxf / _safe_drawing_no / _frame_drawing_nos。
            由引擎侧 12 个「薄包装」入口逐次注入（`biz_frame_render.m = _j_bset()`）——
            web_gui.py 用 spec_from_file_location("cad_bom_core") 加载引擎，若本模块再
            `from backend import engine_bom` 会得到**第二份引擎副本**（CONFIG / 主数据缓存各存一份）；
            门面只在引擎实例内部构建，故任何加载方式下都指向同一份实例。
            惰性兜底 `_engine()`（同其余 biz 模块）仅用于诊断脚本 / 独立运行。
"""

import hashlib
import io
import json
import os
import re
import time

from common.cad_text_codec import decode_cad_text, has_mif_escape, has_unicode_escape
from common.cad_render_mono import compose_png

# --- 依赖注入（2026-10-15）：引擎「依赖门面」由引擎侧入口注入，避免顶层 import 引擎生成第二份副本 ---
m = None


def _engine():
    """取引擎依赖门面：优先用注入的，未注入则惰性加载一次（兜底，零行为变更）。"""
    global m
    if m is None:
        from backend import engine_bom as _fallback
        m = _fallback
    return m


# ---- 随迁常量 / 缓存（单一事实来源；引擎按名回引仅用于薄包装默认值）----
def _file_sha256(fp):
    """源图纸整文件指纹（跨上传路径复用渲染中间件）。

    ★ 2026-11-25（用户实报「检查与出图很慢」）：渲染副本、矢量回放缓存此前都按
      「绝对路径 + mtime + size」做键 —— 同一份 DWG 重新上传一次，路径/mtime 全变，
      缓存全 miss、50s+ 回放重付一遍。改按**文件内容**做键：同一份图纸重传 → 直接命中。
    """
    import hashlib
    h = hashlib.sha256()
    with open(fp, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


_AI_IMG_MAX_BYTES = 3 * 1024 * 1024      # 单张喂给 VLM 的体积上限，超了先降采样
_AI_IMG_MAX_SIDE = 1800                  # 降采样后的最长边（px），保证明细表文字仍可辨
_FRAME_RENDER_LOCK = None        # 惰性初始化的 threading.Lock（防后台全量渲染与解析期渲染互踩）
_RENDER_SIG_VER = "r20-invert-bg"    # ★ 2026-12-01 r19→r20：黑底渲染+反相，修 ACI7 白线白底丢失
                                          #   r19（2026-12-01）：cadrender-core 接入 SHX 笔画字体
                                          #   r15（2026-11-26）：图框坐标契约修复（frames 为 mm，子进程须归一到 mm）。
                                          #   r14 的旧产物可能「按框裁空 → 逐框 Importer 兜底」，必须失效。
# ★ 2026-11-16 r7→r8→r9：渲染前把 \U+XXXX 转义还原成真汉字（见 _fix_dxf_text_fonts）。
#   r8 = 顶层 TEXT/MTEXT；r9 = 再补 INSERT 的 ATTRIB（标题栏/材料说明栏）。
#   必须 bump 版本号：旧 PNG 画的是字面「\U+7ACB」，与新技术栈不是同一张图，
#   不 bump 会让 _render_frame_sig 命中旧缓存 —— 改了代码却"看起来没生效"，
#   视觉模型继续读转义串（用户视角就是"明明修了还是错"）。
#
# ★ 2026-11-16 同一类坑的第二处：图框级缓存原来只认「源文件路径+大小+mtime」。
#   源 DWG 没动、渲染逻辑改了 → 照样命中「源指纹短路」，一张都不重渲。
#   现场就是这样：ATTRIB 解码改完连跑两次，两次都回「图框图复用已有 N 张」。
#   现在把渲染版本一起烧进指纹：改渲染内核/文字处理只需改这一处，两处缓存同失效。
_FRAME_CACHE_VER = "vec15-mono"       # 2026-11-26 坐标契约修复只 bump `_RENDER_SIG_VER`（r15）：
                                      #   `_src_ok()` 已把 r15 烧进指纹，旧图框记录会整批失效；
                                      #   不动 vec15 是为了不改变 `_work_crop` 渲染副本路径，
                                      #   否则 `.cache/cad_vector` 里已回放好的矢量 PDF 全部 miss，
                                      #   一次检查又多付 30s 冷回放。
                                      #   vec14（2026-11-25）：plain 细线线宽地板，原色/背景不改。


def _native_render_version():
    """出图后端版本（图框清单落库/校验共用，避免各处硬编码两个值）。"""
    try:
        from backend.cadrender_native import _BACKEND_VERSION as _v
        return str(_v or "")
    except Exception:                        # noqa: BLE001
        return "cadrender-native-v8"
_FRAMELESS_MAX_VIEWS = 8        # 0 图框时最多出几张图（2026-10-14：4 → 8，
MAX_W = 8192                    # default raster width; callers may provide a lower cap
_FRAMELESS_MIN_ENTITIES = 8     # 视图图元少于此数 = 碎屑，不值得单独出图
_FRAMELESS_VIEW_CACHE = {}      # {(path, mtime, size): [虚拟框...]} 同一次解析别重复聚类


# ============ 1 输入 / 业务规则（图纸页 → 降采样 / 阅读顺序 / 字体 / 指纹复用） ============

def _shrink_image_for_vlm(path, max_side=_AI_IMG_MAX_SIDE, max_bytes=_AI_IMG_MAX_BYTES):
    """图片过大时降采样/压缩，返回可直接用的文件路径（原图够小则原样返回）。

    ★ 2026-10-15（B2 通用区去重）：实现已抽入 common/image_utils.shrink_image_for_vlm，
      本函数仅作「薄包装」委托（仍用本模块 _AI_IMG_MAX_SIDE/_AI_IMG_MAX_BYTES 作默认，行为不变）。
      原始说明见该模块 docstring。"""
    from common.image_utils import shrink_image_for_vlm as _impl
    return _impl(path, max_side, max_bytes)


def _sort_frames_reading_order(frames):
    """图框按「从上往下、从左往右」的阅读顺序排序（用户 2026-10-13 明确口径）。

    为什么要排：detect_frames 按 (x0,y0) 排——同一行从左到右没问题，但多行图框会
    变成「整行扫描」，喂给 VLM 的顺序就不是人看图纸的顺序。
    规则：CAD 的 y 轴向上 → 先按 y 中心聚成「行」（同一行 = y 中心差 < 中位框高×0.6），
    行间按 y 从大到小（上面的行先读），行内按 x0 从小到大（左边的先读）。
    单框 / 空列表原样返回。"""
    frs = [f for f in (frames or [])
           if (float(f.get("x1", 0)) - float(f.get("x0", 0))) > 0]
    if len(frs) <= 1:
        return frs
    _hs = sorted(float(f.get("y1", 0)) - float(f.get("y0", 0)) for f in frs)
    _tol = max(_hs[len(_hs) // 2] * 0.6, 1.0)
    frs.sort(key=lambda f: -((float(f["y0"]) + float(f["y1"])) / 2.0))
    rows, cur, cur_y = [], [], None
    for f in frs:
        _yc = (float(f["y0"]) + float(f["y1"])) / 2.0
        if cur_y is None or abs(_yc - cur_y) <= _tol:
            cur.append(f)
            cur_y = _yc if cur_y is None else (cur_y + _yc) / 2.0
        else:
            rows.append(cur)
            cur, cur_y = [f], _yc
    if cur:
        rows.append(cur)
    out = []
    for r in rows:
        r.sort(key=lambda f: float(f.get("x0", 0)))
        out.extend(r)
    return out


def _frame_render_lock():
    global _FRAME_RENDER_LOCK
    if _FRAME_RENDER_LOCK is None:
        import threading
        _FRAME_RENDER_LOCK = threading.Lock()
    return _FRAME_RENDER_LOCK


def _fix_dxf_text_fonts(doc):
    """按“该样式是否真的出现中文”修字体，保留纯拉丁 SHX 样式。

    以前是把所有空字体 / *.shx·*.shp / 带 bigfont 的样式一律换 simhei.ttf，
    这样 cadrender 的 SHX 通道永远用不上。现在：
      · 样式文本里有中文，且主字体为空 / SHX / 带 bigfont / TTF 缺中文 → simhei；
      · 纯拉丁的 SHX 样式原样保留，交给 cadrender-core 用内置 Hershey SHX；
      · 纯拉丁的 TTF / 空字体原样保留，走 TTF 回退。
    MTEXT 内联 SHX 字体码只在实体含中文时换 SimSun。"""
    _re_cjk = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

    def _mleader_text(e):
        try:
            return str(e.context.mtext.default_content or "")
        except Exception:                          # noqa: BLE001
            return ""

    def _text_of(e):
        try:
            _dt = e.dxftype()
            if _dt == "MTEXT":
                _t = str(e.text or "")
            elif _dt == "MULTILEADER":
                _t = _mleader_text(e)
            elif _dt in _TEXT_TYPES:
                _t = str(e.dxf.text or "")
            else:
                return ""
            try:
                if has_unicode_escape(_t) or has_mif_escape(_t):
                    _t = decode_cad_text(_t)
            except Exception:                      # noqa: BLE001
                pass
            return _t
        except Exception:                          # noqa: BLE001
            return ""

    _cjk_styles = set()

    def _mark(container):
        for e in container:
            try:
                _dt = e.dxftype()
            except Exception:                      # noqa: BLE001
                continue
            if _dt == "INSERT":
                try:
                    for _a in (e.attribs or []):
                        if _re_cjk.search(_text_of(_a)):
                            _cjk_styles.add(str(_a.dxf.style or "").upper())
                except Exception:                  # noqa: BLE001
                    pass
                continue
            # MULTILEADER 的文字样式不在 _TEXT_TYPES 里：它引用 Standard（txt），
            # 内联又写死 \fSimSun。cadrender 对 MLEADER 不做中文字体回退，
            # 结果只留下「01??」。这里把它的样式也标成含中文，交给下面的
            # 样式修复换成 simhei.ttf；内联字体在 _walk 里一并去掉。
            if _dt == "MULTILEADER":
                if _re_cjk.search(_text_of(e)):
                    try:
                        _st = doc.styles.get_entry_by_handle(
                            str(getattr(e.dxf, "text_style_handle", "") or ""))
                        if _st is not None:
                            _cjk_styles.add(str(_st.dxf.name or "").upper())
                    except Exception:              # noqa: BLE001
                        pass
                continue
            if _dt in _TEXT_TYPES and _re_cjk.search(_text_of(e)):
                _cjk_styles.add(str(getattr(e.dxf, "style", "") or "").upper())

    try:
        _mark(doc.modelspace())
        for _lo in doc.layouts:
            _mark(_lo)
        for _b in doc.blocks:
            _mark(_b)
    except Exception:                              # noqa: BLE001
        pass

    for st in doc.styles:
        f = (st.dxf.font or "").strip()
        try:
            _big = str(st.dxf.get("bigfont", "") or "").strip()
        except Exception:                              # noqa: BLE001
            _big = ""
        _is_shx = f.lower().endswith((".shx", ".shp"))
        _has_cjk = str(st.dxf.name or "").upper() in _cjk_styles
        _ttf_lacks_cjk = bool(f) and not _is_shx and not _engine()._ttf_has_cjk(f)
        # 只有该样式确实出现中文时才换黑体；纯拉丁 SHX 留给 cadrender 的
        # Hershey 笔画字体，避免把 CAD 单线体硬换成黑体。
        if _has_cjk and ((not f) or _is_shx or _big or _ttf_lacks_cjk):
            st.dxf.font = "simhei.ttf"
            try:
                st.dxf.discard("bigfont")
            except Exception:                          # noqa: BLE001
                pass
    # MTEXT 内联 SHX 字体码：仅在实体含中文时换 SimSun；纯拉丁内联字体
    # 交给 cadrender-core 的 SHX 面（core 的 MTEXT 不切 face，但至少不破坏样式）。
    _re_inline = re.compile(r"(\\[fF])([^;|]+)((?:\|[^;]*)*;)")
    _done = set()

    def _decode_one(e):
        """单个文本实体：\\U+XXXX → 真汉字（在写回实体上）。

        覆盖 MTEXT / TEXT / ATTRIB / ATTDEF —— ezdxf drawing 前端绘制 INSERT 时
        画的是 **attribs 里的属性值**，标题栏（名称/编号/内容/比例）和材料说明栏
        （材质/面料/五金/油漆颜色）全都是 ATTRIB，只处理 modelspace 顶层文本
        会漏掉它们（实测：图面主体已是「厨房A立面图」，标题栏还是
        「01A\\U+7ACB\\U+9762\\U+56FE」）。
        """
        try:
            _dt = e.dxftype()
        except Exception:                              # noqa: BLE001
            return
        if _dt not in _TEXT_TYPES:
            return
        try:
            if _dt == "MTEXT":
                _t = str(e.text or "")
                if has_unicode_escape(_t) or has_mif_escape(_t):
                    e.text = decode_cad_text(_t)
            else:
                _t = str(e.dxf.text or "")
                if has_unicode_escape(_t) or has_mif_escape(_t):
                    e.dxf.text = decode_cad_text(_t)
        except Exception:                              # noqa: BLE001
            return

    def _walk(container):
        for e in container:
            try:
                _dt = e.dxftype()
            except Exception:                          # noqa: BLE001
                continue
            # INSERT 的属性值（标题栏/材料说明栏）先解码，再继续看它是不是 MTEXT
            if _dt == "INSERT":
                try:
                    for _a in (e.attribs or []):
                        _decode_one(_a)
                except Exception:                      # noqa: BLE001
                    pass
                continue
            if _dt == "MULTILEADER":
                _h = str(getattr(e.dxf, "handle", "") or "")
                if _h in _done:
                    continue
                if _h:
                    _done.add(_h)
                _txt = _mleader_text(e)
                try:
                    if has_unicode_escape(_txt) or has_mif_escape(_txt):
                        _txt = decode_cad_text(_txt)
                except Exception:                      # noqa: BLE001
                    pass
                if not _re_cjk.search(_txt):
                    continue
                # MLEADER 内容形如 {\fSimSun|b0|i0|c134|p2;01顶板}。
                # cadrender 的 MLEADER 分支不认内联字体里的中文，只输出
                # 「01??」；去掉内联字体声明后，统一走上面已修成 simhei
                # 的 Standard 样式。
                _new = _re_inline.sub("", _txt)
                if _new.startswith("{") and _new.endswith("}"):
                    _new = _new[1:-1]
                if _new != _txt:
                    try:
                        e.context.mtext.default_content = _new
                    except Exception:              # noqa: BLE001
                        pass
                continue
            if _dt not in _TEXT_TYPES:
                continue
            if e.dxf.handle in _done:
                continue
            _done.add(e.dxf.handle)
            # 先把 \\U+XXXX 还原成真汉字，再改字体。
            _decode_one(e)
            if _dt != "MTEXT":
                continue
            _txt = str(e.text or "")
            if "\\F" not in _txt and "\\f" not in _txt:
                continue
            _inline_cjk = bool(_re_cjk.search(_txt))

            def _sub(m):
                _fam = m.group(2)
                # 含中文时，内联 SHX / 非 ASCII 字体名一并换 SimSun。
                if not _inline_cjk:
                    return m.group(0)
                if _fam.lower().endswith((".shx", ".shp")) or not _fam.isascii():
                    return m.group(1) + "SimSun" + m.group(3)
                return m.group(0)

            e.text = _re_inline.sub(_sub, _txt)

    try:
        _walk(doc.modelspace())
        for _b in doc.blocks:
            _walk(_b)
    except Exception:                                  # noqa: BLE001
        pass

def _render_frame_sig(src_path, fr, px_w, px_h, min_lw=None):
    """图框成图的指纹：源 DXF(名+mtime+size) + 图框 bbox + 成图像素 + 染色参数。

    ★ 2026-10-21：必须把染色参数（开关 / 线宽地板 / 抗锯齿档）也算进指纹 ——
      否则用户调了 CAD_DYE_THIN=0 或 CAD_MIN_LW 之后，成图仍命中旧缓存，
      看上去像"改了代码没生效"（这类"假不生效"最耗排障时间）。
    ★ 2026-11-16：线宽地板现在是**按图自适应**算出来的（不再等于 CAD_MIN_LW
      环境变量），必须把实算值 min_lw 一起入指纹，否则「同一张图两次不同线宽」
      会互相命中缓存（亚振实测踩过：3.06mm 的糊图被 0.42mm 的参数复用）。
    """
    try:
        _st = os.stat(src_path)
        _raw = "%s|%s|%d|%d|%.4f,%.4f,%.4f,%.4f|%.2fx%.2f|dye=%s,lw=%s,aa=%s" % (
            _RENDER_SIG_VER, os.path.basename(src_path), int(_st.st_mtime), int(_st.st_size),
            float(fr.get("x0", 0)), float(fr.get("y0", 0)),
            float(fr.get("x1", 0)), float(fr.get("y1", 0)),
            float(px_w), float(px_h),
            os.environ.get("CAD_DYE_THIN") or "1",
            ("%.2f" % float(min_lw)) if min_lw is not None
            else (os.environ.get("CAD_MIN_LW") or "5.0"),
            os.environ.get("CAD_FRAME_AA") or str(_AA_LEVEL))
        return hashlib.md5(_raw.encode("utf-8")).hexdigest()
    except Exception:                                    # noqa: BLE001
        return ""


# ---- 逐帧渲染指纹：<frames>/<图名>.png.sig → app_cache(ns='frame_sig') ----
#   它决定「这张成图能不能直接复用」（省 1.2s/帧，全量 32 帧 ≈ 40s）——属复用决策状态，
#   按用户决策「本地状态一律入库」改存库表。成图 PNG 本身仍落磁盘（前端按路径直读）。
#   键用「成图绝对路径的 sha1」：app_cache.cache_key 是 VARCHAR(256)，Windows 长路径会超。
_SIG_NS = "frame_sig"


def _sig_dbkey(fp):
    """成图文件 → 库内缓存键（绝对路径 sha1[:24]，长度固定不超列宽）。"""
    try:
        return hashlib.sha1(os.path.abspath(str(fp)).encode("utf-8")).hexdigest()[:24]
    except Exception:                                    # noqa: BLE001
        return ""


def _sig_load(fp):
    """读该成图的渲染指纹；无记录/无表/异常 → ""（视作没有指纹）。"""
    _k = _sig_dbkey(fp)
    if not _k:
        return ""
    try:
        from backend.dal.biz_parse_persist import db_cache_get as _impl
        v = _impl(_SIG_NS, _k)
        return str(v) if isinstance(v, str) else ""
    except Exception:                                    # noqa: BLE001
        return ""


def _sig_save(fp, sig):
    """写该成图的渲染指纹（失败静默 —— 丢指纹只是下次重渲这张图）。"""
    _k = _sig_dbkey(fp)
    if not _k or not sig:
        return
    try:
        from backend.dal.biz_parse_persist import db_cache_put as _impl
        _impl(_SIG_NS, _k, sig)
    except Exception:                                    # noqa: BLE001
        pass


def _sig_del(fp):
    """删该成图的渲染指纹（图被清理时同步删，避免下次误判复用）。"""
    _k = _sig_dbkey(fp)
    if not _k:
        return
    try:
        from backend.dal.biz_parse_persist import db_cache_del as _impl
        _impl(_SIG_NS, _k)
    except Exception:                                    # noqa: BLE001
        pass


def _same_content_frames_dir(out_dir, path):
    """同内容（SHA1 相同）图纸的图框目录 —— 仅供诊断/查询，**出图不再跨副本复制**。

    ★ 2026-10-16（用户口径）：「所有解析文件不共用图片」。
      出图链路已删除「从同内容副本 shutil.copyfile 复制图片」那段逻辑，
      每份图纸都渲自己 frames/ 目录下的图，互不串用；本函数因此不再被出图调用。

    **内容一致性判断本身保留**：`file_digest` + `find_same_content` 这套判定仍在
    `backend/dal/biz_content_reuse.py` 承担主责 —— 用于复用**解析结果**
    （web_api.py 解析成功后登记「内容 → 结果键」，同名/改名副本下次直接复用），
    那是另一条链路，不受本次改动影响。

    为什么不再共用图片：不同副本各自持有一份图，改了任何一份都不会污染另一份，
    排查「看到的图与当前图纸对不上」这类串档问题时也无需怀疑跨目录引用。
    代价是同内容图纸重跑会重新渲染（约 1.2s/帧），换取结果隔离。

    找不到 / 源目录不存在一律返回 None（绝不硬失败）。"""
    try:
        # 2026-10-15：排障/基准开关。子进程是 spawn 出来的，父进程里的 monkey patch
        # 传不进去，只能用环境变量统一关掉「同内容直接复制」，强制走真实渲染路径。
        if os.environ.get("CAD_DISABLE_SAME_CONTENT_COPY") == "1":
            return None
        _dg = _engine().file_digest(path)
        if not _dg:
            return None
        # out_dir = <root>/<stem>解析结果/dwg_img/frames → 往回两级剥出 stem
        _stem = os.path.basename(os.path.dirname(os.path.dirname(str(out_dir))))
        if _stem.endswith("解析结果"):
            _stem = _stem[: -len("解析结果")]
        _hit = _engine().find_same_content(_dg, exclude_key=_stem)
        if not _hit:
            return None
        _d = os.path.join(_engine().cad_img_dir_for(str(_hit[0])), "frames")
        return _d if os.path.isdir(_d) else None
    except Exception:                                  # noqa: BLE001
        return None


# ============ 2 核心计算（图框向量渲染 · 多进程分块 · 无图框降级视图） ============

# ★ 2026-10-21 光栅化提速（K03 实测）：图纸是黑底白线的单色图，光栅化成 RGB 是
#   3 倍内存、3 倍编码量的浪费（80MP 一帧：RGB 240MB vs GRAY 80MB —— 这才是
#   「2 进程出图把 16G 内存打到换页」的根因）。这里把 MuPDF 输出固定成灰度。
#   抗锯齿级别由 CAD_FRAME_AA 覆盖（0~8，默认 4：线稿视觉无差、比 8 快约 1/3）。
_AA_LEVEL = 4
_GRAY_BK_CLS = None
_COLOR_BK_CLS = None

# ============================================================================
# ★ 2026-10-21（用户需求）：细线染鲜艳色
# ----------------------------------------------------------------------------
# 问题实测（A0 图纸截图）：黑底 + MONOCHROME_DARK_BG 把所有线压成同一种白，
#   0.15/0.18mm 的细线光栅化不足 1px，抗锯齿后成暗灰，贴黑底基本看不见，
#   整张图糊成一片（细线是分件轮廓/剖面线/木纹排线，恰好是判件最关键的信息）。
#
# 解决思路（不靠模型、纯确定性）：
#   ① 保留图纸原有颜色（ColorPolicy.COLOR）+ RGB 输出 → 原有黄/红/洋红标注线
#      自然是鲜艳的，不再被压成白；
#   ② 白/黑/近灰（ACI 7、BYLAYER 落到白、TrueColor 0xFFFFFF，本图占 5%+）在黑底上
#      无法与细线区分 → 按**线宽**映射到高饱和色：越细越艳（青/品红/亮橙），
#      粗线留白。这样人眼和 VLM 都能一眼分出「构件外形」vs「内部排线」；
#   ③ min_lineweight 兜底：极细线至少占 1px，避免整条消失。
# 只改观感，不改任何几何/图层语义 —— 输出的像素尺寸、图框裁剪、命名全不变。
# ============================================================================

# 细线强调色板 —— 选色铁律：**亮度优先，其次色相区分**（黑底上细线必须够亮）
# 实测教训（2026-10-21 两轮翻车）：
#   ① 首版用品红 #FF00E5 / 天蓝 #00A2FF：「鲜艳」但相对亮度只有 0.28/0.33，
#      细线亚像素抗锯齿混黑底后亮度掉到 85（改前白光 140）→ 反而更糊。
#   ② 次版全用青 #00FFFF：亮度 179 尚可，但青色系单一，层次分不开。
# 正解：按 Rec.601 亮度排序取色，黄(226) > 柠檬(219) > 亮绿(187) > 亮青(179)
#   > 亮橙(173) > 青绿(170)。全部 ≥170，抗锯齿后仍显著亮于黑底，且色相拉得开。
_THIN_PALETTES = [
    "#FFFF00",   # 亮黄  226 —— 最细档（0.13mm 及以下），黑底最醒目
    "#7CFF00",   # 亮绿  187 —— 0.15mm
    "#00FFFF",   # 亮青  179 —— 0.18mm
    "#FFA500",   # 亮橙  173 —— 0.25mm
]
# 线宽分档（单位 mm）：<= 该值即用对应档颜色；超出所有档 → 保持白（主体/粗线）
# 实测本图纸线宽分布（3613 实体）：DEFAULT/BYLAYER 3124、0.18mm 262、0.09mm 95、
#   0.13mm 57、0.15mm 56、0.50mm 10、0.30mm 8、0.20mm 1。
# ★ 档位上限只到 0.25mm：0.30mm 及以上是**构件外形/图框**（结构线），必须留白，
#   否则整张图全是彩色、层次反而更乱（首版把 0.30mm 也染了，图框变绿，实拍确认）。
_THIN_BANDS = (0.13, 0.15, 0.18, 0.25)
# ★ 纯文字类实体不染色 —— 文字是 FILLING 渲染，染成彩色会连带字色改变，
#   而文字（明细栏/技术要求）本来靠"白字最大对比"才读得清。只染线/弧/块。
_TEXT_TYPES = frozenset(("MTEXT", "TEXT", "ATTRIB", "ATTDEF"))
# ★ 彩色线提亮：本图实测有一批暗红/暗蓝线（ACI 1/5，亮度仅 104~105），
#   COLOR 策略原样输出会比旧的"压成白"更糊 —— 保色相把它拉到 _BRIGHTEN_MIN 以上。
_BRIGHTEN_MIN = 110.0

# ★ 2026-11-13（用户报错）`skipping MTEXT(#None) - Internal error - not enough space!?` 的真正出处：
#   ezdxf 出图前端 ezdxf/addons/drawing/frontend.py:460 —— 复杂 MTEXT（多栏 / 表格样式）
#   走 draw_complex_mtext → ezdxf/tools/text_layout.py:1266 的 MultiColumn 排到第 101 栏还放不下
#   → 抛 LayoutError("Internal error - not enough space!?") → 原生代码直接 print 并**整条 MTEXT 不画**。
#   后果是两重的：① 明细栏 / 技术要求这类多行 MTEXT 从图里消失；② print 进了解析日志（实测 67 条刷屏）。
#   本工厂返回的 Frontend 子类把这条路径改成：排版无解 → 退回 simple 渲染（只丢栏/表排版，
#   文字一个不丢），并且只计数、不逐条打印。
_QUIET_FE_CLS = None


def _quiet_frontend():
    """返回「MTEXT 排版失败可降级」的 Frontend 子类；ezdxf 懒加载，全局只建一次。"""
    global _QUIET_FE_CLS
    if _QUIET_FE_CLS is not None:
        return _QUIET_FE_CLS
    from ezdxf.addons.drawing import Frontend
    from ezdxf.addons.drawing.config import TextPolicy
    from ezdxf.addons.drawing.frontend import is_complex_mtext, is_spatial_text
    from ezdxf.math import Vec3
    from ezdxf.tools import text_layout as _tl

    class _QuietFrontend(Frontend):
        mtext_downgraded = 0          # 累计：排版失败后退回纯文本的 MTEXT 条数
        mtext_downgrade_hs = []       # 前 8 个 handle —— 收尾一次性报告，不刷屏
        bad_entities = 0              # 累计：单条实体画不出来被隔离的条数（★ 2026-11-13）
        bad_hs = []                   # 前 8 个「类型(handle)」样本

        def draw_entity(self, entity, properties):           # noqa: D102 —— 覆盖父类分发器
            """单实体异常隔离：一条画不出来，不让整张图报废。

            实测（YD108B）HATCH 边界的畸形样条抛
            `ValueError: 10 knot values required, got 16.`，父类没有逐条兜底 →
            draw_layout/draw_entities 整体失败 → MuPDF 快路径 + 按框裁剪全废，
            退回 152s+ 的全图 artist 兜底。这里把它降级成「跳过这一条」。
            """
            try:
                return super().draw_entity(entity, properties)
            except Exception:                                # noqa: BLE001
                cls = type(self)
                cls.bad_entities += 1
                if len(cls.bad_hs) < 8:
                    try:
                        cls.bad_hs.append("%s(%s)" % (entity.dxftype(), entity.dxf.handle))
                    except Exception:                        # noqa: BLE001
                        cls.bad_hs.append("?")
                return None

        def draw_mtext_entity(self, entity, properties):     # noqa: D102 —— 覆盖父类同名方法
            if self.config.text_policy == TextPolicy.IGNORE:
                return
            try:
                if is_spatial_text(Vec3(entity.dxf.extrusion)):
                    self.skip_entity(entity, "3D MTEXT not supported")
                    return
                if is_complex_mtext(entity):
                    try:
                        self.draw_complex_mtext(entity, properties)
                        return
                    except _tl.LayoutError:                  # 排版无解 → 降级，不丢字
                        cls = type(self)
                        cls.mtext_downgraded += 1
                        if len(cls.mtext_downgrade_hs) < 8:
                            cls.mtext_downgrade_hs.append(
                                str(getattr(entity.dxf, "handle", None) or "None"))
                self.draw_simple_mtext(entity, properties)
            except Exception:                                # noqa: BLE001
                cls = type(self)
                cls.bad_entities += 1
                if len(cls.bad_hs) < 8:
                    cls.bad_hs.append("MTEXT(%s)" % entity.dxf.handle)


    _QUIET_FE_CLS = _QuietFrontend
    return _QUIET_FE_CLS


def _thin_color_for_lineweight(lw_mm: float) -> str:
    """按线宽挑一个鲜艳色；粗线（> 0.25mm）返回空串 = 保持原色（白）。

    档位越细越靠前 → 0.13mm 拿亮度最高的亮黄，0.25 拿亮橙。
    这样「越细越醒目」而非「越细越暗」——细线是分件轮廓/剖面排线，最需要看清。
    """
    if lw_mm <= 0:
        return ""                       # 线宽算不出（真 -3 BYBLOCK）→ 不猜，保持白
    for i, hi in enumerate(_THIN_BANDS):
        if lw_mm <= hi:
            return _THIN_PALETTES[i % len(_THIN_PALETTES)]
    return ""


def _luminance(rgb) -> float:
    """Rec.601 相对亮度（0~255）。"""
    return 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]


def _brighten_rgb(rgb, target=_BRIGHTEN_MIN, max_white=0.35):
    """保色相抬亮度：先拉满明度，再最多掺 35% 白（掺多了就发粉/发灰）。

    ★ 为什么不是"直接乘系数"：暗红 (104,0,0) 乘 2.45 → (255,0,0)，色相对了但
      Rec.601 亮度只有 76 —— 蓝/红的权重低，纯色天生不亮。
    ★ 为什么不是"直接往白里大量混"：混到亮度 190 时 (104,0,0)→(211,181,181)，
      已经变成粉白色，"鲜艳"彻底丢了（第一版实测就是这样）。
    正解是两步：① 等比拉到 max 通道 = 255（保住饱和度，红就是纯红）；
              ② 再二分找**最小**掺白量，只补到 110 亮度，且掺白不超过 35%。
    实测：(104,0,0)→(255,48,48) 亮红；(0,0,104)→(89,89,255) 亮蓝；
          (76,76,0)→(255,255,0) 纯亮黄（本来就达标，零掺白）。
    """
    _r, _g, _b = float(rgb[0]), float(rgb[1]), float(rgb[2])
    _mx = max(_r, _g, _b)
    if _mx <= 0:
        return (255, 255, 255)
    _k = 255.0 / _mx                                # ① 拉到满明度，色相/饱和度不变
    _r, _g, _b = _r * _k, _g * _k, _b * _k
    if _luminance((_r, _g, _b)) >= target:
        return (int(round(_r)), int(round(_g)), int(round(_b)))
    _lo, _hi = 0.0, float(max_white)                # ② 最小掺白，封顶 35%
    for _ in range(12):
        _m = (_lo + _hi) / 2.0
        _c = (_r + (255 - _r) * _m, _g + (255 - _g) * _m, _b + (255 - _b) * _m)
        if _luminance(_c) < target:
            _lo = _m
        else:
            _hi = _m
    _m = _hi
    return (int(round(_r + (255 - _r) * _m)),
            int(round(_g + (255 - _g) * _m)),
            int(round(_b + (255 - _b) * _m)))


def _aa_level():
    try:
        _v = int(str(os.environ.get("CAD_FRAME_AA") or "").strip())
        return max(0, min(_v, 8))
    except Exception:                                        # noqa: BLE001
        return _AA_LEVEL


def _color_pixmap_backend():
    """返回「RGB 输出」版 MuPDF 后端类（懒建一次，进程内复用）。

    ★ 2026-10-21（用户要求「很细的线换鲜艳颜色」）：RGB 输出，保留图纸原有颜色。
    旧版固定 csGRAY：所有色调被压成同一灰度，黄/红/洋红标注线跟白线在灰度上
    几乎同值 → 细线（0.15~0.18mm，光栅化不足 1px）又被抗锯齿成暗灰，贴黑底
    就糊成一片看不见。改 RGB 后颜色是独立通道，细线即便只占部分像素，
    混色后的色相仍然可辨（青/橙/品红在黑底上远比 50% 灰显眼）。
    """
    global _COLOR_BK_CLS
    if _COLOR_BK_CLS is not None:
        return _COLOR_BK_CLS
    from ezdxf.addons.drawing.pymupdf import PyMuPdfBackend
    import pymupdf

    try:
        pymupdf.TOOLS.set_aa_level(_aa_level())
    except Exception:                                        # noqa: BLE001
        pass

    class _C(PyMuPdfBackend):
        def get_pixmap(self, dpi, alpha=False):
            return self.page.get_pixmap(dpi=dpi, alpha=alpha, colorspace=pymupdf.csRGB)

    _COLOR_BK_CLS = _C
    return _COLOR_BK_CLS


def _render_frames_vector_crop(work, frames, out_dir, log, names, frame_nos,
                               need_scale, unit_mm, px_cap, max_w, max_pixels, min_lw,
                               limit=None, idx_off=0, idx_map=None, keep_dark=False,
                               text_only=False, progress_cb=None, cancel_cb=None,
                               prog_write=None, t0=None, count_in_frame=None, doc=None,
                               doc_unit_mm=1.0):
    """生产入口：cadrender 原生 PNG（一次读 DXF/一次保存/每框一个临时布局）。

    中文和 %%c 等符号由 `cadrender.open(font=ARIALUNI.TTF)` 直接渲染，不再走
    SVG 占位回填 + resvg；纯纸面图例/标题栏把纸面实体复制进模型空间一次，
    再用 VIEWPORT 定位到 bbox 渲染（不再每框复制整页）。
    旧 ezdxf→PDF→PyMuPDF 矢量裁图链路已删除，不存在 `CAD_RENDER_LEGACY` 回退。
    """
    def _safe_no(no):
        try:
            return _engine()._safe_drawing_no(no)
        except Exception:                            # noqa: BLE001
            return str(no or "")

    try:
        from backend import cadrender_native as _cn
        return _cn.render_frames(
            work, frames, out_dir, log=log, names=names, frame_nos=frame_nos,
            idx_off=idx_off, idx_map=idx_map, limit=limit,
            max_w=int(px_cap or max_w or MAX_W), px_cap=px_cap,
            progress_cb=progress_cb, cancel_cb=cancel_cb, t0=t0,
            sig_load=_sig_load, sig_save=_sig_save, sig_del=_sig_del,
            safe_no=_safe_no)
    except InterruptedError:
        raise
    except Exception as _e_cn:                       # noqa: BLE001
        log.append("[cad] cadrender-native 入口异常（%s: %s）→ 旧后端已禁用"
                   % (type(_e_cn).__name__, str(_e_cn)[:100]))
        return []


def _cad_render_frames_vector(path, frames, out_dir, log, max_w=8192, limit=None,
                              frame_nos=None, frame_names=None, _idx_off=0,
                              _no_parallel=False, px_cap=None, keep_dark=False,
                              _idx_map=None, progress_cb=None, cancel_cb=None,
                              _prog_file=None, text_only=False,
                              doc=None, work=None, doc_unit_mm=None):
    """按图框出图的唯一调度入口：直接走 `cadrender` 原生 PNG。

    旧 matplotlib / ezdxf-PDF / MuPDF 实现已删除；本函数只负责把 DWG 转 DXF、
    按图号生成文件名，然后交给 `_render_frames_vector_crop`。
    """
    _work = work or path
    try:
        if str(_work).lower().endswith(".dwg"):
            _work = _engine()._cad_dwg_to_dxf(_work)
    except Exception as _e:                       # noqa: BLE001
        log.append("[cad] DWG→DXF 失败（%s: %s）" % (type(_e).__name__, str(_e)[:80]))
        return []
    _names = frame_names
    if _names is None and frame_nos:
        try:
            _names = _engine()._frame_file_names(frame_nos)
        except Exception:                        # noqa: BLE001
            _names = None
    try:
        return _render_frames_vector_crop(
            _work, frames, out_dir, log, _names, frame_nos,
            need_scale=1.0, unit_mm=1.0, px_cap=px_cap, max_w=max_w,
            max_pixels=None, min_lw=0, limit=limit, idx_off=_idx_off,
            idx_map=_idx_map, keep_dark=keep_dark, text_only=text_only,
            progress_cb=progress_cb, cancel_cb=cancel_cb, prog_write=None,
            t0=time.time(), count_in_frame=None, doc=doc,
            doc_unit_mm=doc_unit_mm or 1.0)
    except InterruptedError:
        raise
    except Exception as _e:                       # noqa: BLE001
        log.append("[cad] cadrender 原生出图异常（%s: %s）" % (type(_e).__name__, str(_e)[:100]))
        return []


def _cad_fallback_view_frames(dxf_path, log, max_views=_FRAMELESS_MAX_VIEWS):
    """图纸里**没有图框块**时，按「视图聚类」造虚拟图框，让 AI 语义层有图可看。

    触发场景（实测 Module Sofa-Seat module.dwg）：图框块只在块定义表里、从未 INSERT，
    或图框是用普通线条画的、或英文图纸块名不含「图框」→ detect_frames 正确返回 0。
    后果链：0 图框 → 按图框出图跳过 → AI 补缺「退回纯文本推理」→ 图面信息全丢。

    为什么不恢复整图渲染：用户 2026-10-13 已明确删除（12000px 慢 + 明细栏文字 <1px）。
    按视图出图 = 与按图框出图同一套「按框裁剪」渲染，每视图独占一张画布，文字同样可读。
    cluster_views 已按实体数降序（成员最多的通常是主视图），取前 max_views 个。

    ★ 2026-10-19（性能）：聚类算法本体已下沉 backend/cad_parser.fallback_view_frames
       （①解析层 _analyze_impl 走同一函数、用已在手的 raw 就地算，两处口径一致）；
       本函数保留「只有 dxf 路径」的独立调用方形态：自己 read_cad + 进程内缓存。
       正常解析链路不再走这里（cad_recognize 直接用 analyze 产出的 view_frames）。
    """
    try:
        _st = os.stat(dxf_path)
        _ck = (str(dxf_path), int(_st.st_mtime), int(_st.st_size))
    except Exception:                                            # noqa: BLE001
        _ck = None
    if _ck and _ck in _FRAMELESS_VIEW_CACHE:
        return list(_FRAMELESS_VIEW_CACHE[_ck])
    try:
        from backend import cad_parser as _cl
        raw = _cl.read_cad(dxf_path)
        out = _cl.fallback_view_frames(raw, log=log, max_views=max_views) or []
    except Exception as _e:                                      # noqa: BLE001
        (log.append(f"[cad] 视图聚类兜底失败（不出图）：{type(_e).__name__}: {str(_e)[:80]}")
         if log is not None else None)
        return []
    if _ck:
        _FRAMELESS_VIEW_CACHE[_ck] = list(out)
    return out


# ============ 3 输出（构件级页面图 / 页面 PDF） ============

def _prune_stale_frames(out_dir, frames, log=None):
    """出图目录对账：删掉不在「本次帧清单」里的历史残留图（含其 .sig 指纹）。

    ★ 2026-10-17（「A项目图纸-V3 出现 79 张」根因修复）：
      帧文件名随版本演进 —— frame_XX.png（没识别出图号）→ 图号.png（vec6 起）
      → 图号_02.png（图号重名时加序号）。渲染逻辑只写不删，于是同一个目录里
      堆了三代产物：V3 实测 32 张有效图 + 46 张历史残留 = 78 张，
      前端画廊又把目录里所有 png 列出来 → 界面上看到 79 张。

      调用点（两处，缺一不可）：
        ① `_cad_render_frame_images` 命中「指纹复用」早退分支 —— 早退直接 return，
           渲染前的清理根本没机会跑，这是残留最主要的来源；
        ② 渲染完成、写完图框清单（drawing_frame_meta, kind='frames'）之后 —— 兜住其他路径写进来的杂图。
      只在**全量**清单时对账（partial 只渲了子集，删会误伤未渲的框），
      因此 partial 由调用方判断后再调。"""
    try:
        _listing = None
        _keep = set()
        for _x in (frames or []):
            _f = str((_x or {}).get("file") or "")
            if _f:
                _bn = os.path.basename(_f)
                _keep.add(_bn)
                # ★ 2026-10-18：传输版 `<stem>.ai{N}.jpg` 必须一起保留。
                #   它以 .jpg 结尾且不在 _keep 里 → 会被当残留删光，导致
                #   「复用早退」分支先删传输版、再由 _preseed_transfer_copies 全量重压，
                #   每轮白做 32 次 LANCZOS（实测被安全删除守卫拦下 550 次删除请求）。
                #   判据：把 _keep 里每个原图的 stem 拼出 .ai*.jpg 变体一并保命。
                _stem = os.path.splitext(_bn)[0]
                if _stem != _bn:
                    if _listing is None:
                        _listing = os.listdir(out_dir)
                    for _sfx in _listing:
                        if _sfx.startswith(_stem + ".ai") and _sfx.lower().endswith(
                                (".jpg", ".jpeg")):
                            _keep.add(_sfx)
        if not _keep:
            return 0
        _pruned = 0
        for _fn in os.listdir(out_dir):
            if not _fn.lower().endswith((".png", ".jpg", ".jpeg")):
                continue
            if _fn in _keep:
                continue
            # 带内容身份的高清文件可能仍被并行模型请求持有。
            # 画廊通过清单选图，渲染调用不能把其他质量/选择的产物删掉。
            if re.search(r"_[0-9a-f]{16}(?:\.ai\d+)?\.(?:png|jpe?g)$", _fn, re.I):
                continue
            try:
                os.remove(os.path.join(out_dir, _fn))
                _pruned += 1
            except BaseException:                        # noqa: BLE001
                pass
            # ★ 2026-10-20：指纹已改存库表 app_cache(ns='frame_sig')，
            #   图删了就把它的库内指纹一并清掉，避免下次误判复用（残留键无害，
            #   但清了更干净；库不可用时静默跳过）。
            _sig_del(os.path.join(out_dir, _fn))
        if _pruned and log is not None:
            log.append(f"[cad] 出图目录对账：清理 {_pruned} 张历史残留图"
                       f"（本次 {len(_keep)} 张）")
        return _pruned
    except Exception:                                    # noqa: BLE001
        return 0


def _preseed_transfer_copies(frames, max_side=1600, log=None):
    """★ 2026-10-19 用户口径变更：**本函数已停用（不再产生传输版）**。

    原职责：渲染完 PNG 后顺手并存 `<name>.ai{N}.jpg` 传输版（治 VLM 视觉 token 爆炸）。
    用户要求中间图彻底不再产生（A项目图纸-V3.ai1600.jpg 等），且全局改为原图直传，
    故此处不再调用 shrink_for_vlm_side，直接返回 0（无传输版生成）。
    保留签名以兼容调用方（frontend/biz_frame_render 三处调用点无需改动）。"""
    return 0


# ============ 3c 图纸空间整页出图（模型空间没有图框块时的兜底） ============
# ★ 2026-10-31（用户报「按图框来生成图纸图片不准确」）：
#   A12.dwg 模型空间确实没有图框块 → 旧兜底「视图聚类」出 8 张局部大样，而用户在
#   CAD 里看到的是一册 6 张 A3 图纸（图框 + 标题条 + 视口）。真实分张信息在图纸空间：
#   标题条按 420mm 等距排开、12 个视口各指一块模型区域。这里按「标题条 = 一张图纸」，
#   把纸面层（标题栏/说明/标注）与各视口的模型内容合成整页图 —— 与 CAD 里看到的一致。
#   检测在 backend/cad_paper_frames.py（纯计算）；本段只负责渲染合成与缓存。
_PAPER_SHEET_VER = "paper4"       # 渲染口径版本：改像素密度/合成方式必须升（旧图自动失效）
                                  # paper4：MULTILEADER 中文字体修复，旧纸面图必须重渲
#   ★ paper1→paper2（2026-10-31）：修 VIEWPORT 属性读取（view_twist 不存在的 DXF 版本会
#     整条跳过 → 全部视口丢失），paper1 的负缓存/成图必须失效。
_SHEET_MAX_SIDE = 8192            # 单边上限 = VLM 8192 限制
try:
    _SHEET_MAX_PIXELS = float(str(os.environ.get("CAD_RENDER_MAX_MP") or "48").strip() or 48) * 1e6
except Exception:                                      # noqa: BLE001
    _SHEET_MAX_PIXELS = 48e6


def _sheet_px_per_mm():
    """图纸空间出图的像素密度（px/mm）。8 ≈ 203dpi：2mm 小字约 16px，清晰可读。"""
    try:
        _v = float(str(os.environ.get("CAD_SHEET_PPM") or "8.0").strip() or 8.0)
    except Exception:                                        # noqa: BLE001
        _v = 8.0
    return max(2.0, min(_v, 24.0))


def _drop_bad_splines(doc, log=None):
    """剔除会让整个出图引擎抛错的畸形几何（样条）。

    ★ 2026-11-13 实测真凶（YD108B 8.6MB 整装图）：
      不是 SPLINE 实体，而是某个 **HATCH 边界路径里的 spline 边**
      （16 个 knot vs 需要的 10 个）→ ezdxf/path/converter.py:401 抛
      `ValueError: 10 knot values required, got 16.` → MuPDF 出图、按框裁剪、
      逐框出图三条快路径**整体**失效，退回全图 artist 兜底（152s+/次）。
      现场日志：`MuPDF 出图失败 → 改用 matplotlib` / `按框裁剪失败 → 退回全图渲染`
      / `按图框出图得到 0 张` / `语义层出图 633.6s（0 张）`。

    做法（判据零改动，只删「画不出来且与 BOM 无关」的填充/样条）：
      · SPLINE 实体：construction_tool() 抛错的删除；
      · HATCH：边界里只要有一条 spline 边走不通 converter.spline()，整个 HATCH 删除
        （填充面不参与 BOM、图框判定与文字识别）。
    返回删除条数；任何异常都不阻断出图。
    """
    n = 0
    try:
        from ezdxf.path import converter as _path_conv
    except Exception:                                # noqa: BLE001
        _path_conv = None
    try:
        db = doc.entitydb
        for e in list(db.values()):
            try:
                _t = e.dxftype()
            except Exception:                        # noqa: BLE001
                continue
            if _t == "SPLINE":
                try:
                    e.construction_tool()            # 合法样条不抛错
                    continue
                except Exception:                    # noqa: BLE001
                    pass
                try:
                    e.destroy()
                    n += 1
                except Exception:                    # noqa: BLE001
                    pass
                continue
            if _t != "HATCH" or _path_conv is None:
                continue
            _bad = False
            try:
                for _p in e.paths:
                    _edges = getattr(_p, "edges", None) or ()
                    for _ed in _edges:
                        if getattr(_ed, "type", None) != 4:   # 4 = spline 边
                            continue
                        try:
                            _path_conv.spline(_ed)           # 与出图同一条构造路径
                        except Exception:                    # noqa: BLE001
                            _bad = True
                            break
                    if _bad:
                        break
            except Exception:                        # noqa: BLE001
                continue
            if _bad:
                try:
                    e.destroy()
                    n += 1
                except Exception:                    # noqa: BLE001
                    pass
    except Exception:                                # noqa: BLE001
        return 0
    # ★ 2026-11-13（出图提速）：填充面（poché/阴影）不参与 BOM/图框/文字/量算，
    #   但它的曲线填充是 MuPDF 出图的主力开销（py-spy：draw_bezier → draw_filled_paths）。
    #   默认出图跳过；CAD_RENDER_KEEP_HATCH=1 可保留旧视觉。
    if str(os.environ.get("CAD_RENDER_KEEP_HATCH") or "0").strip() not in ("1", "true", "True", "on"):
        _h = 0
        _s = 0
        try:
            for e in list(db.values()):
                try:
                    _t = e.dxftype()
                except Exception:                    # noqa: BLE001
                    continue
                if _t != "HATCH" and _t != "SOLID":
                    continue
                try:
                    e.destroy()
                    if _t == "HATCH":
                        _h += 1
                    else:
                        _s += 1
                except Exception:                    # noqa: BLE001
                    continue
        except Exception:                            # noqa: BLE001
            _h = 0
            _s = 0
        if (_h or _s) and log is not None:
            log.append(f"[cad] 出图跳过 {_h} 个 HATCH + {_s} 个 SOLID 实心块"
                       f"（填充不参与 BOM/图框/文字，只为省掉曲线填充的渲染开销；"
                       f"CAD_RENDER_KEEP_HATCH=1 可保留）")
    if n and log is not None:
        log.append(f"[cad] 剔除 {n} 个畸形样条几何（HATCH 样条边/SPLINE 的 knot 数不匹配，"
                   f"会让出图引擎整体抛错 → 退回 152s+ 的全图渲染）")
    return n


def _prepare_doc_for_render(doc, log=None):
    """把一份已读入的 DXF 修到「可出图」状态（字体 + 畸形样条 + audit），幂等。

    ★ 2026-11-26：体检与出图共用同一份 doc 后，修复只做一次；用属性打标，
      避免 `_paper_load_doc` 与 `_cad_render_frames_vector` 各修一遍。
    """
    if getattr(doc, "_cad_render_prepped", False):
        return doc
    _fix_dxf_text_fonts(doc)
    _drop_bad_splines(doc, log)
    try:
        doc.audit()
    except Exception:                                # noqa: BLE001
        pass
    doc._cad_render_prepped = True
    return doc


def _paper_load_doc(path, log):
    """DWG→DXF + 读入 + 中文字体修复（供检测与渲染复用同一份 doc）。"""
    import ezdxf
    work = path
    if str(path).lower().endswith(".dwg"):
        work = _engine()._cad_dwg_to_dxf(path)
    doc = ezdxf.readfile(work)
    return _prepare_doc_for_render(doc, log), work


_PAPER_MAX_INSERT_ENTS = 20000     # 纸面层单个 INSERT 展开后的图元上限（超过就不画）


def _paper_entity_boxes(container, doc, max_block_ents=None):
    """[(entity, (x0,y0,x1,y1)|None)] —— 与逐框渲染同款：INSERT 块级缓存 + 矩阵变换。

    max_block_ents= —— 递归展开图元数超过该值的 INSERT 直接排除（给纸面层用）。
      ★ 2026-10-31 实测 A12：「KEY PLAN」块递归展开 25.3 万条线（是个样板范围缩略图），
        画进纸面层后 MuPDF 光栅化要 10+ 分钟 —— 而它只占图纸 60×60mm。纸面层宁缺勿慢：
        超过 2 万图元的块一律不画（模型视口层不受此限）。
    """
    from ezdxf import bbox as _ezbbox
    cache = {}
    _blk_ents = {}

    def _block_ents(name, _stack=()):
        if name in _blk_ents:
            return _blk_ents[name]
        if name in _stack:                                 # 循环引用保护
            return 0
        blk = doc.blocks.get(name)
        if blk is None:
            _blk_ents[name] = 0
            return 0
        n = 0
        try:
            for e2 in blk:
                n += 1
                if e2.dxftype() == "INSERT":
                    n += _block_ents(str(e2.dxf.name), _stack + (name,))
                    if max_block_ents and n > max_block_ents:
                        break                              # 已超限，不用继续数
        except Exception:                                  # noqa: BLE001
            pass
        _blk_ents[name] = n
        return n

    def _block_extent(bn):
        if bn in cache:
            return cache[bn]
        blk = doc.blocks.get(bn)
        if blk is None:
            cache[bn] = None
            return None
        mn = [float("inf")] * 3
        mx = [float("-inf")] * 3
        ok = False
        try:
            for e2 in blk:
                if e2.dxftype() == "INSERT":
                    sub = _block_extent(str(e2.dxf.name))
                    if sub is None:
                        continue
                    try:
                        mm2 = e2.matrix44() if callable(getattr(e2, "matrix44", None)) \
                            else e2.matrix44
                        for ax in (sub[0][0], sub[1][0]):
                            for ay in (sub[0][1], sub[1][1]):
                                for az in (sub[0][2], sub[1][2]):
                                    p = mm2.transform((ax, ay, az))
                                    mn = [min(mn[0], p.x), min(mn[1], p.y), min(mn[2], p.z)]
                                    mx = [max(mx[0], p.x), max(mx[1], p.y), max(mx[2], p.z)]
                        ok = True
                    except Exception:                        # noqa: BLE001
                        continue
                else:
                    try:
                        b = _ezbbox.extents([e2])
                        if b is not None and b.has_data:
                            mn = [min(mn[0], b.extmin.x), min(mn[1], b.extmin.y),
                                  min(mn[2], b.extmin.z)]
                            mx = [max(mx[0], b.extmax.x), max(mx[1], b.extmax.y),
                                  max(mx[2], b.extmax.z)]
                            ok = True
                    except Exception:                        # noqa: BLE001
                        continue
        except Exception:                                    # noqa: BLE001
            pass
        cache[bn] = (tuple(mn), tuple(mx)) if ok else None
        return cache[bn]

    def _insert_bbox(e):
        sub = _block_extent(str(e.dxf.name))
        if sub is None:
            return None
        try:
            mm2 = e.matrix44() if callable(getattr(e, "matrix44", None)) else e.matrix44
            xs, ys = [], []
            for ax in (sub[0][0], sub[1][0]):
                for ay in (sub[0][1], sub[1][1]):
                    for az in (sub[0][2], sub[1][2]):
                        p = mm2.transform((ax, ay, az))
                        xs.append(float(p.x))
                        ys.append(float(p.y))
            return (min(xs), min(ys), max(xs), max(ys))
        except Exception:                                    # noqa: BLE001
            return None

    out = []
    for e in container:
        try:
            t = e.dxftype()
            if t == "INSERT":
                if max_block_ents and _block_ents(str(e.dxf.name)) > max_block_ents:
                    bb = (1e30, 1e30, 1e30, 1e30)   # 数值同 OLE2FRAME：永不与任何框相交
                else:
                    bb = _insert_bbox(e)
            elif t == "OLE2FRAME":
                bb = (1e30, 1e30, 1e30, 1e30)     # 与逐框渲染同口径：不参与出图
            else:
                r = _ezbbox.extents([e])
                bb = (r.extmin.x, r.extmin.y, r.extmax.x, r.extmax.y) \
                    if (r is not None and r.has_data) else None
            out.append((e, bb))
        except Exception:                                    # noqa: BLE001
            out.append((e, None))
    return out


def _paper_sel(ents_boxes, rect, pad=0.0):
    """取与 rect 相交的图元（求不出包围盒的一律保留 —— 宁多画不漏画）。"""
    x0, y0, x1, y1 = rect
    sel = []
    for e, b in ents_boxes:
        if b is None:
            sel.append(e)
            continue
        if b[2] < x0 - pad or b[0] > x1 + pad or b[3] < y0 - pad or b[1] > y1 + pad:
            continue
        sel.append(e)
    return sel


def _paper_render_png(doc, ents, box, px_w, px_h, cfg):
    """把一组图元按 box（世界坐标）光栅化成 PNG 字节（黑底、像素尺寸精确）。"""
    from ezdxf.addons.drawing import RenderContext, layout as _layout
    from ezdxf.math import BoundingBox2d
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        raise ValueError("空渲染区域")
    if not ents:
        raise ValueError("区域内无图元")
    px_w = max(16, int(round(px_w)))
    px_h = max(16, int(round(px_h)))
    bk = _color_pixmap_backend()()
    if str(os.environ.get("CAD_RENDER_PLAIN") or "1").strip() not in ("0", "false", "False", "off"):
        bk.set_background("#FFFFFF")               # 2026-11-17：白纸底，不刷黑底
    else:
        bk.set_background("#000000")
    _quiet_frontend()(RenderContext(doc), bk, config=cfg).draw_entities(ents)
    dpi = int(round(px_w * 25.4 / w))
    dpi = max(24, min(dpi, 9600))
    page = _layout.Page(px_w / dpi * 25.4, px_h / dpi * 25.4)
    data = bk.get_pixmap_bytes(page=page, dpi=dpi, fmt="png", alpha=False,
                               settings=_layout.Settings(output_layers=False),
                               render_box=BoundingBox2d([(x0, y0), (x1, y1)]))
    if not data:
        raise ValueError("MuPDF 返回空图")
    return data


def _paper_model_has_frame_blocks(doc):
    """模型空间里是否已有「图框块」——只按块名判断，不算包围盒。

    ★ 完整 detect_frames 在 A12（12 万图元）上要分钟级：它逐 INSERT 求包围盒，
      0 框时还会再跑「整张图纸块」扫描 + 作废框分段。这里只需要一个「让不让路」的
      布尔值，块名命中就够（真有图框块的图纸，块名一定命中 cad_frames 的正则）。"""
    try:
        from backend import cad_frames as _cf
        _re = getattr(_cf, "_FRAME_NAME_RE", None)
    except Exception:                                        # noqa: BLE001
        return False
    if _re is None:
        return False
    try:
        for e in doc.modelspace():
            try:
                if e.dxftype() == "INSERT" and _re.search(str(e.dxf.name or "")):
                    return True
            except Exception:                                # noqa: BLE001
                continue
    except InterruptedError:
        raise
    except Exception:                                        # noqa: BLE001
        pass
    return False


def _paper_render_cadrender_fast(path, sheets, out_dir, max_w, log, limit=None):
    """用 cadrender 一次渲染整张 Layout1，再按图框边界裁成 N 张。

    A12 实测：旧 `_paper_render_png` 每张纸都把 15.7 万模型图元用 ezdxf+MuPDF
    重新回放一遍，6 张要 5~10 分钟；cadrender 的 Rust 内核渲染整张布局只要 0.1s。
    这里只在「检测到清晰的纸张边框线」时走快路，检测/贴图失败自动返回 None，
    旧逐张合成路径原样兜底。
    """
    try:
        import cadrender
        import cv2
        import numpy as np
        from PIL import Image
    except Exception as _e:                                  # noqa: BLE001
        log.append("[cad] 图纸空间快路依赖缺失（%s）→ 逐张兜底" % type(_e).__name__)
        return None
    try:
        from backend.cad_dxf import resolve_dxf
        _dxf = path if str(path).lower().endswith(".dxf") else (resolve_dxf(path) or "")
        if not _dxf:
            return None
        _sheets = list(sheets or [])
        if not _sheets:
            return None
        _groups = {}
        for _i, _sh in enumerate(_sheets):
            _groups.setdefault(str(_sh.get("layout") or "Layout1"), []).append((_i, _sh))
        _out = []
        for _lay, _items in _groups.items():
            _per = max(1000, min(int(max_w or 4096), 2000))
            _full_w = max(1200, min(16000, _per * len(_items) + 80))
            try:
                from backend import cadrender_native as _crn_font
                _font = _crn_font._font_path() or None
            except Exception:                                # noqa: BLE001
                _crn_font = None
                _font = None
            try:
                # 纸面快路也不能直接 open 源 DXF：MULTILEADER 的中文/内联
                # SimSun 只有走修复副本才会换成 simhei，否则预览仍是「01??」。
                _cdoc = (_crn_font.open_fixed(_dxf, _font) if _crn_font
                         else cadrender.open(_dxf, font=_font))
            except Exception as _fe:                         # noqa: BLE001
                log.append("[cad] 图纸空间快路字体修复失败，回退原图：%s: %s"
                           % (type(_fe).__name__, str(_fe)[:100]))
                _cdoc = cadrender.open(_dxf, font=_font)
            _fast_w = os.path.join(out_dir, "_fast_%s.png" % _lay)
            _res = _cdoc.render_to(
                _lay, _fast_w,
                width=_full_w, format="png", color="mono", background="white",
                full_detail=True, preset="none", frame="extents", margin=0.0)
            _img_path = (_res.get("files") or [""])[0]
            if not _img_path or not os.path.isfile(_img_path):
                log.append("[cad] 图纸空间快路：cadrender 输出为空（%s）" % _lay)
                return None
            # 2026-12-01：ACI7 白线在白底上会消失（BTT1174 货架实测）。
            # 再渲一张黑底，只取两边的深色特征合成白纸黑线；黑底失败则保留白底。
            try:
                _fast_b = os.path.join(out_dir, "_fast_%s_b.png" % _lay)
                _res_b = _cdoc.render_to(
                    _lay, _fast_b,
                    width=_full_w, format="png", color="mono", background="black",
                    full_detail=True, preset="none", frame="extents", margin=0.0)
                _bp = (_res_b.get("files") or [""])[0]
                if _bp and os.path.isfile(_bp):
                    with open(_img_path, "rb") as _fw, open(_bp, "rb") as _fb:
                        _merged = compose_png(_fw.read(), _fb.read())
                    with open(_img_path, "wb") as _fw:
                        _fw.write(_merged)
            except Exception:                                # noqa: BLE001
                pass
            with Image.open(_img_path) as _im:
                _im = _im.convert("RGB")
                _im.load()
            _w, _h = _im.size
            if _w < 200 or _h < 100:
                return None
            # 找纸张边框：只认贯穿至少 35% 画幅的长直线，避免把图内长线当纸边。
            _gray = cv2.cvtColor(np.array(_im), cv2.COLOR_RGB2GRAY)
            _bw = cv2.threshold(_gray, 160, 255, cv2.THRESH_BINARY_INV)[1]
            _ls = cv2.HoughLinesP(_bw, 1, np.pi / 180, threshold=50,
                                  minLineLength=max(80, int(_h * 0.30)),
                                  maxLineGap=8)
            if _ls is None:
                return None
            _vx, _hy = [], []
            for _x1, _y1, _x2, _y2 in _ls.reshape(-1, 4):
                if abs(_x2 - _x1) < 7 and abs(_y2 - _y1) > _h * 0.35:
                    _vx.append((min(_x1, _x2) + max(_x1, _x2)) / 2.0)
                if abs(_y2 - _y1) < 7 and abs(_x2 - _x1) > _w * 0.08:
                    _hy.append((min(_y1, _y2) + max(_y1, _y2)) / 2.0)
            if len(_vx) < 2 or len(_hy) < 2:
                return None
            _left, _right = float(min(_vx)), float(max(_vx))
            _top, _bottom = float(min(_hy)), float(max(_hy))
            _ux0 = min(float(s["x0"]) for _, s in _items)
            _ux1 = max(float(s["x1"]) for _, s in _items)
            _uy0 = min(float(s["y0"]) for _, s in _items)
            _uy1 = max(float(s["y1"]) for _, s in _items)
            if _ux1 <= _ux0 or _uy1 <= _uy0:
                return None
            _sx = (_right - _left) / (_ux1 - _ux0)
            _sy = (_bottom - _top) / (_uy1 - _uy0)
            _vx_sorted = sorted(_vx)
            _hy_sorted = sorted(_hy)

            def _nearest(v, values, tol):
                if not values:
                    return v
                _n = min(values, key=lambda t: abs(t - v))
                return _n if abs(_n - v) <= tol else v

            for _i, _sh in _items:
                if limit and len(_out) >= int(limit):
                    break
                _px0 = _left + (float(_sh["x0"]) - _ux0) * _sx
                _px1 = _left + (float(_sh["x1"]) - _ux0) * _sx
                _py0 = _top + (_uy1 - float(_sh["y1"])) * _sy
                _py1 = _top + (_uy1 - float(_sh["y0"])) * _sy
                _px0 = _nearest(_px0, _vx_sorted, max(10, abs(_sx) * 22))
                _px1 = _nearest(_px1, _vx_sorted, max(10, abs(_sx) * 22))
                _py0 = _nearest(_py0, _hy_sorted, max(8, abs(_sy) * 22))
                _py1 = _nearest(_py1, _hy_sorted, max(8, abs(_sy) * 22))
                _box = (max(0, int(round(_px0)) - 2), max(0, int(round(_py0)) - 2),
                        min(_w, int(round(_px1)) + 2), min(_h, int(round(_py1)) + 2))
                if _box[2] - _box[0] < 20 or _box[3] - _box[1] < 20:
                    return None
                _crop = _im.crop(_box)
                _fn = "sheet_%02d.png" % (_i + 1)
                _fp = os.path.join(out_dir, _fn)
                _crop.save(_fp)
                _out.append({"index": _i, "file": _fp,
                             "name": str(_sh.get("name") or ("图纸%d" % (_i + 1))),
                             "w": _crop.width, "h": _crop.height,
                             "drawing_no": _engine()._safe_drawing_no(
                                 str(_sh.get("drawing_no") or ""))})
                _crop.close()
            try:
                os.remove(_img_path)
            except OSError:
                pass
            if limit and len(_out) >= int(limit):
                break
        if not _out:
            return None
        log.append("[cad] 图纸空间快路：cadrender 整页裁图 %d/%d 张（%.1fs）"
                   % (len(_out), len(_sheets), 0.0))
        return _out
    except InterruptedError:
        raise
    except Exception as _e:                                  # noqa: BLE001
        log.append("[cad] 图纸空间快路失败（%s: %s）→ 逐张兜底"
                   % (type(_e).__name__, str(_e)[:80]))
        return None


def _cad_render_paper_sheets(path, key, log, max_w=4000, limit=None, doc=None):
    """模型空间无图框时，按图纸空间「标题条 + 视口」还原整页图纸。

    返回 [{"index","file","w","h","name","drawing_no"}]；
    不适用（无标题条/无视口/模型空间有真图框）→ None，调用方继续旧兜底。
    """
    from backend import cad_paper_frames as _cpf
    _own_doc = doc is None
    if not _cpf.enabled():
        return None
    from common.cad_region_images import render_policy_signature
    _quality_sig = render_policy_signature(max_w)
    out_dir = os.path.join(_engine().cad_img_dir_for(key), "frames")
    try:
        _st = os.stat(path)
        _src_sig = "%s|%d|%d|%s|%s" % (os.path.abspath(path), int(_st.st_size),
                                       int(_st.st_mtime_ns), _FRAME_CACHE_VER,
                                       _RENDER_SIG_VER) + "|" + _quality_sig
    except Exception:                                        # noqa: BLE001
        _src_sig = ""
    # —— 缓存（含负缓存：本图不适用也记下来，下次不再白读 100MB DXF）——
    try:
        _old = _frame_meta_load(key, "paper_frames") or {}
        _cached = str(_old.get("sig") or "").startswith(_PAPER_SHEET_VER)
        if _cached and _src_sig and _old.get("src_sig") == _src_sig:
            _sheets0 = _old.get("sheets") or []
            _frames0 = _old.get("frames") or []
            _files0 = [x.get("file") for x in _frames0]
            if not _sheets0:
                log.append("[cad] 图纸空间兜底：本图无可用标题条/视口（缓存）→ 沿用视图聚类")
                return None
            _enough = (not _old.get("partial")) or (limit and len(_files0) >= int(limit))
            if _enough and _files0 and all(os.path.isfile(p) for p in _files0) \
                    and min(os.path.getmtime(p) for p in _files0) >= os.path.getmtime(path):
                log.append(f"[cad] 图纸空间整页图复用 {len(_files0)} 张"
                           f"（源指纹命中，跳过检测/渲染）：{out_dir}")
                _prune_stale_frames(out_dir, _frames0, log)
                return _frames0
    except Exception:                                        # noqa: BLE001
        pass
    # —— 读图（一次）+ 检测 ——
    try:
        if doc is None:
            doc, _work = _paper_load_doc(path, log)
    except Exception as _e:                                  # noqa: BLE001
        log.append(f"[cad] 图纸空间兜底：DXF 读入失败（{type(_e).__name__}: {str(_e)[:80]}）")
        return None
    # 模型空间有真图框 → 出图权交给既有「按图框出图」链路（不能拿纸面视口顶掉它）
    if _paper_model_has_frame_blocks(doc):
        log.append("[cad] 图纸空间兜底让路：模型空间已有图框块 → 按图框出图")
        return None
    try:
        _sheets = _cpf.detect_paper_sheets(doc, log)
    except Exception as _e:                                  # noqa: BLE001
        log.append(f"[cad] 图纸空间检测失败（{type(_e).__name__}: {str(_e)[:80]}）→ 视图聚类")
        return None
    if not _sheets:
        _frame_meta_save(key, "paper_frames",
                         {"sig": _PAPER_SHEET_VER + "|none", "sheets": [],
                          "frames": [], "src_sig": _src_sig})
        log.append("[cad] 图纸空间未发现「标题条 + 视口」→ 沿用视图聚类兜底")
        return None
    # —— 快路：cadrender 一次渲染整张布局，再按纸边裁成 N 张 ——
    try:
        _fast = _paper_render_cadrender_fast(
            locals().get("_work") or path, _sheets, out_dir, max_w, log, limit=limit)
    except InterruptedError:
        raise
    except Exception as _e:                                  # noqa: BLE001
        _fast = None
        log.append(f"[cad] 图纸空间快路异常（{type(_e).__name__}: {str(_e)[:80]}）→ 逐张兜底")
    if _fast:
        _partial = bool(limit and len(_fast) < len(_sheets))
        _frame_meta_save(key, "paper_frames",
                         {"sig": _PAPER_SHEET_VER + "|" + ("partial" if _partial else "full"),
                          "sheets": _sheets, "frames": _fast,
                          "partial": _partial, "src_sig": _src_sig})
        if not _partial:
            _prune_stale_frames(out_dir, _fast, log)
        log.append(f"[cad] 图纸空间整页图（快路）{len(_fast)}/{len(_sheets)} 张：{out_dir}")
        return _fast
    try:
        from ezdxf.addons.drawing.config import Configuration, ColorPolicy, BackgroundPolicy
        from PIL import Image, ImageChops
    except Exception as _e:                                  # noqa: BLE001
        log.append(f"[cad] 图纸空间出图依赖缺失（{type(_e).__name__}: {str(_e)[:80]}）")
        return None
    # ★ 2026-11-17：_PLAIN（默认）下不刷背景色、配色黑白对调；
    #   2026-11-25 起只加细线线宽地板（不改原色）。
    #   要回旧口径：CAD_RENDER_PLAIN=0（+ CAD_DYE_THIN=1）。
    _PLAIN = str(os.environ.get("CAD_RENDER_PLAIN") or "1").strip() not in (
        "0", "false", "False", "off")
    _DYE_THIN = (not _PLAIN) and str(
        os.environ.get("CAD_DYE_THIN") or "1").strip() not in ("0", "false", "False")
    # 细线只做线宽地板，不改原色、不染细线。
    _MIN_LW = float(str(os.environ.get("CAD_MIN_LW") or "5.0").strip() or 5.0)
    _KEEP_BG = str(os.environ.get("CAD_RENDER_KEEP_BG") or "0").strip() in ("1", "true", "True", "on")
    _cfg = Configuration(
        color_policy=(ColorPolicy.COLOR_SWAP_BW if _PLAIN else
                      (ColorPolicy.COLOR if _DYE_THIN else ColorPolicy.MONOCHROME_DARK_BG)),
        min_lineweight=(_MIN_LW if _MIN_LW > 0 else None),
        lineweight_scaling=1.0,
        background_policy=(BackgroundPolicy.WHITE if _PLAIN else
                           (BackgroundPolicy.DEFAULT if _KEEP_BG else BackgroundPolicy.OFF)),
    )
    os.makedirs(out_dir, exist_ok=True)
    try:
        _t0 = time.time()
        _msp_boxes = _paper_entity_boxes(doc.modelspace(), doc)
        log.append(f"[cad] 图纸空间出图：模型图元包围盒 {len(_msp_boxes)} 个预处理 "
                   f"{time.time() - _t0:.1f}s（一次性，各视口复用）")
        _lay_cache = {}
        _ppm = _sheet_px_per_mm()
        _cap = min(float(max_w or 4000) * 1.0, float(_SHEET_MAX_SIDE))
        _cap = max(_cap, 1200.0)
        out = []
        _t_all = time.time()
        for _i, _sh in enumerate(_sheets):
            if limit and len(out) >= int(limit):
                break
            try:
                _sx0, _sy0 = float(_sh["x0"]), float(_sh["y0"])
                _sx1, _sy1 = float(_sh["x1"]), float(_sh["y1"])
                _sw, _shh = _sx1 - _sx0, _sy1 - _sy0
                if _sw <= 0 or _shh <= 0:
                    continue
                _px_w = min(_sw * _ppm, _cap)
                _px_h = _px_w * (_shh / _sw)
                if _px_w * _px_h > _SHEET_MAX_PIXELS:
                    _k = (_SHEET_MAX_PIXELS / (_px_w * _px_h)) ** 0.5
                    _px_w *= _k
                    _px_h *= _k
                _ppw = _px_w / _sw                  # 实际 px/mm（被上限压过）
                _ln = str(_sh.get("layout") or "")
                if _ln not in _lay_cache:
                    _lay = doc.layouts.get(_ln) or doc.layouts.get("Layout1")
                    if _lay is None:
                        _lay_cache[_ln] = None
                    else:
                        _p_ents = [e for e in _lay if e.dxftype() not in
                                   ("VIEWPORT", "OLE2FRAME", "HATCH")]
                        _lay_cache[_ln] = _paper_entity_boxes(
                            _p_ents, doc, max_block_ents=_PAPER_MAX_INSERT_ENTS)
                        _n_skip = sum(1 for _e2, _b2 in _lay_cache[_ln]
                                      if _b2 is not None and _b2[0] >= 1e29)
                        if _n_skip:
                            log.append(f"[cad] 图纸空间：纸面层跳过 {_n_skip} 个超大块 INSERT"
                                       f"（展开 >{_PAPER_MAX_INSERT_ENTS} 图元，纯视觉缩略图，"
                                       f"画它要 10+ 分钟）")
                _p_boxes = _lay_cache.get(_ln)
                _t_sheet = time.time()
                _p_sel = _paper_sel(_p_boxes, (_sx0, _sy0, _sx1, _sy1)) if _p_boxes else []
                if _p_sel:
                    _base = Image.open(io.BytesIO(
                        _paper_render_png(doc, _p_sel, (_sx0, _sy0, _sx1, _sy1),
                                          _px_w, _px_h, _cfg))).convert("RGB")
                else:
                    _base = Image.new("RGB", (int(_px_w), int(_px_h)), (0, 0, 0))
                _nv = 0
                for _vp in (_sh.get("viewports") or []):
                    _vx0, _vy0, _vx1, _vy1 = [float(v) for v in _vp["paper"]]
                    _mx0, _my0, _mx1, _my1 = [float(v) for v in _vp["model"]]
                    _vw = max(8, int(round((_vx1 - _vx0) * _ppw)))
                    _vh = max(8, int(round((_vy1 - _vy0) * _ppw)))
                    _ox = int(round((_vx0 - _sx0) * _ppw))
                    _oy = int(round((_sy1 - _vy1) * _ppw))
                    _sel = _paper_sel(_msp_boxes, (_mx0, _my0, _mx1, _my1))
                    if not _sel:
                        continue
                    try:
                        _vp_img = Image.open(io.BytesIO(
                            _paper_render_png(doc, _sel, (_mx0, _my0, _mx1, _my1),
                                              _vw, _vh, _cfg))).convert("RGB")
                    except Exception as _ev:                 # noqa: BLE001
                        log.append(f"[cad] 图纸{_i + 1} 视口 vp{_vp.get('id')} 渲染失败"
                                   f"（{type(_ev).__name__}: {str(_ev)[:60]}）→ 跳过该视口")
                        continue
                    _cv = Image.new("RGB", _base.size, (0, 0, 0))
                    _cv.paste(_vp_img, (_ox, _oy))
                    # lighter：黑底取亮，纸面标注（标题栏/说明）不会被视口内容盖掉
                    _base = ImageChops.lighter(_base, _cv)
                    _cv.close()
                    _vp_img.close()
                    _nv += 1
                _fn = "sheet_%02d.png" % (_i + 1)
                _fp = os.path.join(out_dir, _fn)
                _base.save(_fp)
                _w, _h = _base.size
                _base.close()
                out.append({"index": _i, "file": _fp,
                            "name": str(_sh.get("name") or ("图纸%d" % (_i + 1))),
                            "w": _w, "h": _h,
                            "drawing_no": _engine()._safe_drawing_no(
                                str(_sh.get("drawing_no") or ""))})
                log.append(f"[cad] 图纸{_i + 1}/{len(_sheets)} 合成 {_nv} 个视口 → "
                           f"{_w}x{_h}px（{time.time() - _t_sheet:.0f}s）")
            except Exception as _e:                          # noqa: BLE001
                log.append(f"[cad] 图纸{_i + 1} 合成失败（{type(_e).__name__}: {str(_e)[:80]}）")
                continue
        if not out:
            return None
        _partial = bool(limit and len(out) < len(_sheets))
        try:
            _frame_meta_save(key, "paper_frames",
                             {"sig": _PAPER_SHEET_VER + "|"
                                     + json.dumps([[round(float(s["x0"]), 1),
                                                    round(float(s["y0"]), 1),
                                                    round(float(s["x1"]), 1),
                                                    round(float(s["y1"]), 1)]
                                                   for s in _sheets]),
                              "sheets": _sheets, "frames": out,
                              "partial": _partial, "src_sig": _src_sig, "auto": True})
        except Exception:                                    # noqa: BLE001
            pass
        # ★ 2026-10-31：另存一份旧键 kind='frames' —— 前端画廊（web_api）只认这个键，
        #   不写它的话：库里残留的旧 frame_XX.png 清单非空 → 画廊按清单列出已被删掉的文件，
        #   新生成的 sheet_XX.png 反而一张都不显示。
        try:
            _frame_meta_save(key, "frames",
                             {"sig": _PAPER_SHEET_VER + "|"
                                     + json.dumps([[round(float(s["x0"]), 1),
                                                    round(float(s["y0"]), 1),
                                                    round(float(s["x1"]), 1),
                                                    round(float(s["y1"]), 1)]
                                                   for s in _sheets]),
                              "frames": out, "partial": _partial,
                              "renderer": "cadrender-native",
                              "renderer_version": _native_render_version(),
                              "src_sig": _src_sig, "auto": True})
        except Exception:                                    # noqa: BLE001
            pass
        if not _partial:
            _prune_stale_frames(out_dir, out, log)
        log.append(f"[cad] 图纸空间整页出图完成：{len(out)}/{len(_sheets)} 张"
                   f"耗时 {time.time() - _t_all:.0f}s → {out_dir}")
        return out
    except Exception as _e:                                  # noqa: BLE001
        log.append(f"[cad] 图纸空间整页出图失败（{type(_e).__name__}: {str(_e)[:100]}）"
                   f"→ 沿用视图聚类兜底")
        return None
    finally:
        if _own_doc:
            try:
                doc.close()
            except Exception:                                # noqa: BLE001
                pass


def _frame_meta_disk_path(key, kind):
    try:
        return os.path.join(_engine().cad_img_dir_for(key), "frames",
                            "_meta_%s.json" % str(kind))
    except Exception:                                        # noqa: BLE001
        return ""


def _frame_meta_load(key, kind):
    """读图框元数据（kind='frames' / 'frame_nos'）；无记录 → None（按「无缓存」处理）。

    ★ 2026-10-20：原 _frames.json / _frame_nos.json 本地文件属**业务状态**
      （决定能不能复用渲染、图号怎么命名），按用户决策改为落库
      drawing_frame_meta（见 backend.dal.biz_parse_persist.db_load_frame_meta）。
    读库失败一律返回 None，绝不阻断出图主流程（代价只是重算一次）。

    ★ 2026-12-01：先读 frames/_meta_<kind>.json（本地缓存，0.1ms），没有才查库；
      缓存命中时彻底不碰 ERP SQL Server。A12 实测：库里元数据只是图框清单，查库
      遇到 ERP 同步锁会卡 5 分钟，而它只影响「复用旧图」——绝不能因此卡上传。"""
    _p = _frame_meta_disk_path(key, kind)
    if _p:
        try:
            with open(_p, encoding="utf-8") as _f:
                _d = json.load(_f)
            if isinstance(_d, dict):
                return _d
        except Exception:                                    # noqa: BLE001
            pass
    try:
        from backend.dal.biz_parse_persist import db_load_frame_meta as _impl
        _d = _impl(key, kind)
        if isinstance(_d, dict) and _p:
            try:
                os.makedirs(os.path.dirname(_p), exist_ok=True)
                _tmp = _p + ".tmp"
                with open(_tmp, "w", encoding="utf-8") as _f:
                    json.dump(_d, _f, ensure_ascii=False)
                os.replace(_tmp, _p)
            except Exception:                                # noqa: BLE001
                pass
        return _d
    except Exception:                                        # noqa: BLE001
        return None


def _frame_meta_save(key, kind, payload):
    """写图框元数据：先落本地（下次秒读），再写库；库失败静默。"""
    _p = _frame_meta_disk_path(key, kind)
    if _p and isinstance(payload, dict):
        try:
            os.makedirs(os.path.dirname(_p), exist_ok=True)
            _tmp = _p + ".tmp"
            with open(_tmp, "w", encoding="utf-8") as _f:
                json.dump(payload, _f, ensure_ascii=False)
            os.replace(_tmp, _p)
        except Exception:                                    # noqa: BLE001
            pass
    try:
        from backend.dal.biz_parse_persist import db_save_frame_meta as _impl
        return bool(_impl(key, kind, payload))
    except Exception:                                        # noqa: BLE001
        return False


def _cad_render_frame_images(path, key, log, frames=None, max_w=8192, limit=None,
                             tb_meta=None, progress_cb=None, cancel_cb=None,
                             doc=None, doc_path=None, no_parallel=False,
                             reuse_cached=False):
    """★ 2026-10-13（用户明确要求）：**按图框出图** —— 一个图框一张清晰图，不再整图铺满。

    用户口径（附截图）：图片要清晰到「能读明细栏每一行」的程度，传给 VLM 和前端预览都用它。
    整图出图的算术死结：viewBox 宽 ~5.4 万单位、明细栏文字 ~20 单位 → 整图喂 VLM 文字 <1px；
    按图框渲染后，一个图框独占一张 4000px 级的图 → 文字几十 px，明细表逐行可读。

    实现（两级，零新依赖）：
      ① detect_frames 拿每个图框的模型空间包围盒（LibreDWG→DXF 有缓存）；
         「会签栏」框直接跳过（签名栏没有 BOM 信息，纯浪费 VLM token）；
      ② 图框出图走 `_cad_render_frames_vector` → `backend/cadrender_native.py`
         直接渲染 PNG（中文/符号由 ARIALUNI 字体解析，不再走 PDF/MuPDF/SVG）；
      ③ 空白框（几乎无线条）跳过 —— 喂给 VLM 的每一张都必须有内容。

    limit= 只渲前 N 个有效框就收工；limit=None（默认）渲染**全部选中框**——
    2026-10-16f 起取消「VLM 只要 4 张」妥协，同产品所有图一起喂模型提高准确度。
    前端全量图由解析收尾的后台线程补齐（仅界面画廊展示，与 AI 喂图无关）。
    no_parallel=True 禁用多进程（体检出图专用：实测 MP 子进程重载+抢 DXF 锁反而更慢）。
    reuse_cached=True（体检专用）：源指纹 + 全量图框记录命中时直接返回已落盘图，
      跳过 doc 预备/图号识别/矢量回放/逐框裁剪（2026-11-27 卡慢根治，见下）。
    frames= 传入 analyze 出的图框列表（含 x0/y0/x1/y1）；None=自动 detect_frames。
    返回 [{"index","file","w","h","name"}]；失败返回 []（绝不影响解析主链路）。"""
    from common.cad_region_images import render_policy_signature
    _quality_sig = render_policy_signature(max_w)
    out_dir = os.path.join(_engine().cad_img_dir_for(key), "frames")
    if frames:
        # 子集渲染使用独立目录，避免逐产品补图清理/覆盖其他产品的待发送图片。
        import hashlib
        _selection = json.dumps([frames, _quality_sig, _RENDER_SIG_VER,
                                 _native_render_version()],
                                sort_keys=True, default=str)
        out_dir = os.path.join(out_dir, "selection_" + hashlib.sha256(
            _selection.encode()).hexdigest()[:16])
    # ★ 2026-11-26（B12217 实测）：3DSOLID 三维 DWG 走 OpenCADStudio 整图出图。
    #   LibreDWG→DXF 丢 ACIS，旧 matplotlib 只画二维线 → 预览只剩图框；
    #   OCS 能按图纸空间 + 视口还原完整图纸（含三维模型和标题栏）。
    #   这是独立渲染分支，不依赖 detect_frames（三维图往往没有二维图框块）。
    try:
        # ★ 2026-11-27：三维探测要解析整份 DWG；体检快路径（缓存命中）前不做，
        #   否则「缓存全命中」仍白烧一次三维检测。未命中仍走下面原链路正常探测。
        from backend import cad_solid3d as _s3d
        if not reuse_cached and _s3d.has_3d_solids(path, doc=doc):
            # ★ 2026-12-01（A12 实测）：A12 是 6 张 Layout1 图纸 + 3DSOLID。
            #   原逻辑直接走 OpenCADStudio 整图 capture（max_dimension 2400），
            #   把 6 个视图压成一张 3358×2374 的浅灰总览 —— 既糊又慢。
            #   先按图纸空间拆张（每张 2000px 裁切，黑线白底）；只有单张/无纸张时
            #   才退回 OCS 整图。
            try:
                _paper_out = _cad_render_paper_sheets(
                    path, key, log, max_w=max_w, limit=limit, doc=doc)
                if _paper_out and len(_paper_out) > 1:
                    log.append("[cad] 三维图优先按图纸空间拆张：%d 张（跳过 OCS 总览）"
                               % len(_paper_out))
                    return _paper_out
            except Exception as _pfe:                      # noqa: BLE001
                log.append("[cad] 三维图纸张拆张失败（%s: %s）→ OCS 整图"
                           % (type(_pfe).__name__, str(_pfe)[:80]))
            _out_png = os.path.join(out_dir, "sheet_01.png")
            _rec = _s3d.render_sheet(path, _out_png, log)
            if _rec:
                _tb = tb_meta or {}
                _rec["drawing_no"] = str(_tb.get("drawing_no") or "").strip()
                if not _rec["drawing_no"]:
                    _rec["drawing_no"] = _engine()._safe_drawing_no(
                        os.path.splitext(os.path.basename(path))[0])
                try:
                    _st0 = os.stat(path)
                    _ssig = "%s|%d|%d" % (os.path.abspath(path), int(_st0.st_size),
                                          int(_st0.st_mtime_ns))
                except Exception:                        # noqa: BLE001
                    _ssig = ""
                _payload = {"frames": [_rec], "partial": False, "auto": True,
                            "src_sig": _ssig, "kind": "solid3d"}
                try:
                    _frame_meta_save(key, "frames", _payload)
                except Exception:                        # noqa: BLE001
                    pass
                try:
                    with io.open(os.path.join(out_dir, "render_manifest.json"),
                                 "w", encoding="utf-8") as _mf:
                        json.dump(_payload, _mf, ensure_ascii=False, indent=1)
                except Exception:                        # noqa: BLE001
                    pass
                log.append("[cad] 三维实体整图出图：OpenCADStudio 渲染 1 张"
                           "（%dx%d）→ %s" % (_rec.get("w") or 0,
                                              _rec.get("h") or 0, _out_png))
                return [_rec]
    except Exception as _s3r:                            # noqa: BLE001
        log.append("[cad] 三维实体整图出图异常（%s: %s）→ 沿用旧链路"
                   % (type(_s3r).__name__, str(_s3r)[:100]))
    # ★ 2026-11-26（用户实报「已经提前产生图框了又重新产生」）：
    #   缓存键只认「源文件 + 图框布局 + 渲染口径」，**不再把 out_dir 算进指纹**。
    #   旧写法把输出目录拼进 _src_sig：第①步图纸检查走 auto → 落 frames/，
    #   解析语义层传选中图框 → 落到 frames/selection_xxx/，同一批框只因输出目录不同
    #   就判缓存 miss，每次都把已经出好的图重新光栅化。现在两处共用同一份缓存，
    #   子集请求按坐标从全量记录里取图，不再重渲。
    _auto = not frames
    try:
        _st0 = os.stat(path)
        _src_sig = "%s|%d|%d|%s|%s" % (os.path.abspath(path), int(_st0.st_size),
                                       int(_st0.st_mtime_ns), _FRAME_CACHE_VER,
                                       _RENDER_SIG_VER) + "|" + _quality_sig
        _src_mtime = os.path.getmtime(path)
    except Exception:                                        # noqa: BLE001
        _src_sig = ""
        _src_mtime = 0.0
    _old_meta = _frame_meta_load(key, "frames") or {}

    # ★ 2026-12-02（NameError 根治）：`_shared_doc` 原来定义在函数尾部，但下面
    #   `_field_frames()` 在 L1838 就调用它 → 每次必抛 NameError，
    #   「按栏位大外框切图」这条兜底从上线起一次都没跑成（日志里就是
    #   "栏位大外框检测异常（NameError）→ 沿用视图聚类"）。定义上移到首次调用之前。
    _doc = None
    _doc_path = doc_path

    def _shared_doc():
        nonlocal _doc, _doc_path
        if _doc is None:
            if doc is not None:
                # 体检已读过的同一份 doc：只做一次出图前修复，不再 readfile
                _doc = _prepare_doc_for_render(doc, log)
                if _doc_path is None:
                    _doc_path = path
            else:
                _doc, _doc_path = _paper_load_doc(path, log)
        return _doc

    # ★ 2026-10-31：模型空间没有图框（自动检测口径 / 上游传的就是「视图聚类」兜底框）
    #   → 先试「图纸空间整页出图」：标题条 + 视口还原真实图纸。
    #   只在「没有真图框」时参与：模型空间有图框块时 _cad_render_paper_sheets 直接返回
    #   None，出图权仍归既有按图框链路（口径零改动）。
    _is_view_fb = bool(frames) and all(
        "无图框兜底" in str((f or {}).get("name") or "") for f in frames)
    # ★ 2026-11-09（用户实报 275G11C18）：「其实只有俩个图片，右下角有栏位，
    #   你得按栏位来切图片」。没有标准图框块时，旧链路退化成「视图聚类」的
    #   4 个小框，全挤在第二张图内部还重复 2 张，第一张图整个漏掉。
    #   → 图纸空间整页出图（上面）不适用后，先按「闭合大外框 + 框内栏位文字」
    #   还原真实图纸数；只有 ≥2 张大外框才接管，否则返回 [] 沿用原链路。
    #   A12 那类「图纸空间一册多张 A3」由 paper_sheets 优先出图，且本检测
    #   见到 VIEWPORT 会主动让路，绝不抢。
    def _field_frames(_tag):
        try:
            from backend.cad_field_sheets import detect_field_sheets as _dfs  # 懒加载
            _fs = _dfs(path, doc=_shared_doc()) or []
            if _fs:
                log.append("[cad] 按栏位大外框切图（%s）：%d 张完整图纸 %s"
                           % (_tag, len(_fs),
                              "、".join("%s %.0f×%.0f(栏位%d)"
                                        % (f["name"], f["x1"] - f["x0"],
                                           f["y1"] - f["y0"],
                                           f.get("field_texts") or 0) for f in _fs)))
            return _fs
        except Exception as _e_fs:                           # noqa: BLE001
            log.append("[cad] 栏位大外框检测异常（%s）→ 沿用视图聚类"
                       % type(_e_fs).__name__)
            return []

    if _is_view_fb:
        _fs = _field_frames("视图聚类兜底")
        if _fs:
            frames = _fs                 # 短路 sig 比对会按新布局走 → 必然重渲

    def _fboxes(_fl):
        """帧布局指纹（逐框 x0/y0/x1/y1 + 所在布局）——判「传入 frames 与存储记录是否同一批框」。"""
        _r = []
        for _f in (_fl or []):
            try:
                _r.append([round(float(_f.get("x0", 0)), 1), round(float(_f.get("y0", 0)), 1),
                           round(float(_f.get("x1", 0)), 1), round(float(_f.get("y1", 0)), 1),
                           str((_f or {}).get("layout") or "Model")])
            except Exception:                                # noqa: BLE001
                return None
        return _r or None

    def _src_ok(_old):
        """源指纹是否同一份文件；兼容旧记录尾部还带 `|out_dir` 的格式。"""
        _osrc = str((_old or {}).get("src_sig") or "")
        return bool(_src_sig and _osrc and (
            _osrc == _src_sig or _osrc.startswith(_src_sig + "|")))

    def _fresh(_records):
        _files = [str((x or {}).get("file") or "") for x in (_records or [])]
        return bool(_files) and all(os.path.isfile(p) for p in _files) \
            and min(os.path.getmtime(p) for p in _files) >= _src_mtime

    def _cache_map(_old, _requested, _limit=None):
        """按坐标把缓存记录映射到本次请求：返回 (命中下标→记录, 未命中下标列表)。"""
        _rq = list(_requested or [])
        if _limit is not None:
            _rq = _rq[:max(0, int(_limit))]
        _n = len(_rq)
        _miss_all = list(range(_n))
        # ★ 2026-11-30：库里的图框清单必须带当前出图后端版本。旧记录只有
        #   vector_crop/cadrender-v2 的 5012px 图，src_mtime 仍可能比源文件新，
        #   单看「文件存在」会把旧图直接复用。版本不符一律当无缓存，强制重渲。
        if str((_old or {}).get("renderer") or "") != "cadrender-native" \
                or str((_old or {}).get("renderer_version") or "") != _native_render_version():
            return {}, _miss_all
        if not _old or not _src_ok(_old) or _old.get("partial"):
            return {}, _miss_all
        _recs = list(_old.get("frames") or [])
        _boxes = list(_old.get("frame_boxes") or [])
        if not _recs or len(_boxes) != len(_recs):
            return {}, _miss_all
        _req_boxes = _fboxes(_rq)
        if not _req_boxes:
            return {}, _miss_all
        _used = set()
        _hits = {}
        _miss = []
        for _i, _b in enumerate(_req_boxes):
            _hit_i = None
            for _j, _jb in enumerate(_boxes):
                if _j in _used:
                    continue
                if _jb == _b:
                    _hit_i = _j
                    break
            if _hit_i is None:
                _miss.append(_i)
                continue
            _used.add(_hit_i)
            _rec = dict(_recs[_hit_i])
            _rec["index"] = _i          # 返回下标必须相对本次请求，调用方按它映射产品
            _hits[_i] = _rec
        if _hits and not _fresh(list(_hits.values())):
            return {}, _miss_all
        return _hits, _miss

    def _cache_records(_old, _requested, _limit=None):
        """取齐才返回整批记录；有缺口返回 None（由调用方走补渲合并）。"""
        _hits, _miss = _cache_map(_old, _requested, _limit)
        if _miss or not _hits:
            return None
        return [_hits[i] for i in sorted(_hits)]

    # ★ 2026-12-02（体检热路径重复动作根治）：缓存短路必须放在 `_shared_doc()` 之前。
    #   旧版这段在 `_cache_map` 定义之前调用 → NameError 被 except 吞掉，从未生效；
    #   结果每次体检都先 `_prepare_doc_for_render` 修复整份 DXF（BTT1174 实测 5.16s），
    #   再在下方命中 25/25 张图。这里用现成的 `_cache_records` 取齐即返回，
    #   不读 doc、不修字体、不检测图框；仅 `reuse_cached`（体检）走这条。
    if reuse_cached and frames and _old_meta and not _old_meta.get("partial"):
        try:
            _out_all = _cache_records(_old_meta, frames, limit)
            if _out_all:
                log.append(f"[cad] 体检出图快路径：{len(_out_all)}/{len(frames)} 张"
                           "命中已落盘全量图框（跳过 doc/图号/回放/裁剪，0 重渲）")
                _preseed_transfer_copies(_out_all, log=log)
                return _out_all
        except Exception:                                    # noqa: BLE001
            pass  # 快路径失败一律回退原链路，绝不阻断出图

    def _layout_ok(_old):
        """缓存是否带**完整版式**（帧数/框数/页码/图框类型对齐）。

        ★ 2026-11-28（BTT1174 实测）：根 manifest 只有 4 帧、`partial:true`，
          但旧 DB meta 被写成 auto/full 且源指纹命中 → 快路径把 4 帧当全量，
          真相是 24 页（19 部件页 + A1–A5 物料表页）。缺 `frame_boxes`/`sheets`
          的缓存一律视为**不完整**，必须回退去读 DXF 重新检测图框。
        """
        _recs = list((_old or {}).get("frames") or [])
        if not _recs:
            return False
        _n = len(_recs)
        _seen_layout = False
        for _key in ("frame_boxes", "sheets", "kinds"):
            _v = (_old or {}).get(_key)
            if isinstance(_v, (list, tuple)) and _v:
                _seen_layout = True
                if len(_v) != _n:
                    return False
        if not _seen_layout:
            return False
        _boxes = list((_old or {}).get("frame_boxes") or [])
        if _boxes and len(_boxes) != _n:
            return False
        return True

    # 自动检测口径的极速短路：全量缓存命中时连 DXF 都不读（原设计保留）。
    if _auto and _old_meta and _src_ok(_old_meta) and not _old_meta.get("partial") \
            and (_old_meta.get("auto") or _old_meta.get("full")) \
            and _layout_ok(_old_meta):
        _recs0 = list(_old_meta.get("frames") or [])
        if _fresh(_recs0):
            _out0 = _recs0[:max(0, int(limit))] if limit is not None else _recs0
            log.append(f"[cad] 图框图复用已有 {len(_out0)} 张"
                       f"（源指纹命中，跳过图框检测/图号/渲染）：{out_dir}")
            _preseed_transfer_copies(_out0, log=log)
            return _out0
    # ★ 2026-11-25（用户实报「图纸检查与出图很慢」·根因 ②）：
    #   旧链路为本请求读了 4 次同一份 DXF（图纸空间兜底、图框检测、图号识别、出图回放），
    #   J3577 单次 2.5~3s，四次就是 10s+ 纯重复解析。这里**只读一次**：
    #     doc  → 图纸空间让路判断 / 图框检测 / 图号识别（后续出图仍走自带 _DOC_CACHE）
    #   读 doc 放在「图框图复用」短 circuit **之后**：命中缓存时一行都不多读。
    # ★ 2026-12-02：`_shared_doc` 已上移到 `_field_frames` 之前（原来定义在这里，
    #   但 `_field_frames` 在它上面就调用了 → 恒抛 NameError，"栏位大外框"兜底从未生效）。
    # ★ 2026-11-26（体检出图 809s 根因）：上游（检查阶段）已经把 frames 和 doc 一起算好
    #   传进来，但旧代码只在 `_auto` 分支里调 `_shared_doc()`；frames 非空时 `_doc`
    #   一直是 None → 出图子进程重新 readfile 原始 DXF（未做 mm 归一），而 frames 是
    #   mm 坐标 → 按框裁切区域全部落在页外 → 退化为 29 框 × 15~20s 的 Importer 兜底。
    #   这里无论 frames 是否传入，先把共享 doc 落地（有缓存时零成本）。
    try:
        _shared_doc()
    except Exception as _e_doc0:                         # noqa: BLE001
        log.append("[cad] 共享 doc 预解析失败（%s: %s）→ 出图按原链路自读"
                   % (type(_e_doc0).__name__, str(_e_doc0)[:80]))

    # 模型空间没有图框（自动检测口径 / 上游给的就是「视图聚类」兜底框）→ 先试图纸空间整页出图。
    # 模型空间已有图框块时直接让路，不再为同一句判断多读一遍 DXF。
    if _auto or _is_view_fb:
        try:
            if _paper_model_has_frame_blocks(_shared_doc()):
                log.append("[cad] 图纸空间兜底让路：模型空间已有图框块 → 按图框出图"
                           "（复用已读 doc，省一次 DXF 解析）")
            else:
                _ps_out = _cad_render_paper_sheets(path, key, log, max_w=max_w,
                                                   limit=limit, doc=_shared_doc())
                if _ps_out:
                    return _ps_out
        except Exception as _e_ps:                       # noqa: BLE001
            log.append(f"[cad] 图纸空间兜底异常（{type(_e_ps).__name__}: "
                       f"{str(_e_ps)[:80]}）→ 沿用视图聚类")
    try:
        # —— 图框列表：外部没给就自己检测（DXF 转换与 readfile 都有 mtime 缓存）——
        if not frames:
            try:
                from backend import cad_parser as _cl
                _dxf = _doc_path or _cl.resolve_dxf(path)
                frames = _cl.detect_frames(_dxf, doc=_shared_doc()) if _dxf else []
                # ★ 2026-10-14 兜底：图纸没放图框块（或图框是普通线条 / 英文块名）
                #   → 按「视图聚类」造虚拟框出图，保证 AI 语义层有图可看。
                #   实测 Module Sofa-Seat module.dwg：图框块只在块定义表、从未 INSERT
                #   → detect_frames 返回 0 是**正确**的，缺的是出图兜底。
                if not frames and _dxf:
                    frames = _cad_fallback_view_frames(_dxf, log)
                    # auto 路径同样按栏位大外框还原（本图 DB 里 auto=true 走的就是这里）
                    if frames:
                        _fs = _field_frames("自动检测")
                        if _fs:
                            frames = _fs
            except Exception:                        # noqa: BLE001
                frames = []
        if not frames:
            log.append("[cad] 未检测到图框 → 按图框出图跳过")
            return []
        # 保留请求下标，过滤会签栏/限量后返回 index 也不能移位。
        frames = [{**f, "_request_index": i} for i, f in enumerate(frames)]
        # 会签栏 / 签字栏：没有 BOM 信息，跳过（不渲、不喂 VLM、不进前端列表）
        frames = [f for f in frames
                  if not any(k in str(f.get("name") or "") for k in ("会签", "签字"))]
        if not frames:
            log.append("[cad] 图框全是会签栏 → 按图框出图跳过")
            return []
        _render_expected = len(frames)
        # ★ 2026-11-17 出图张数护栏：任何来源把帧数放大（实测 1609 个图内分格框）都会
        #   变成「逐框全渲」。真册子 ≤ CAD_RENDER_FRAME_CAP（默认 60）；超出按面积取前 N。
        #   必须在下面算 _nos 之前裁 —— 图号/文件名/记录 index 的口径才保持一一对应。
        try:
            _fcap = int(str(os.environ.get("CAD_RENDER_FRAME_CAP") or "60").strip() or 60)
        except Exception:                            # noqa: BLE001
            _fcap = 60
        if _fcap > 0 and len(frames) > _fcap:
            def _fa(_f):
                try:
                    return (abs(float(_f.get("x1", 0)) - float(_f.get("x0", 0)))
                            * abs(float(_f.get("y1", 0)) - float(_f.get("y0", 0))))
                except Exception:                    # noqa: BLE001
                    return 0.0
            _keep_i = sorted(range(len(frames)), key=lambda i: _fa(frames[i]),
                             reverse=True)[:_fcap]
            log.append("[cad] 图框数 %d 超护栏 %d → 按面积取前 %d 框出图"
                       "（CAD_RENDER_FRAME_CAP 可调；正常收敛在 detect_frames 完成）"
                       % (len(frames), _fcap, len(_keep_i)))
            frames = [frames[i] for i in sorted(_keep_i)]
        # ★ 2026-11-26：语义层/逐帧 VLM 传的是「选中图框」时，先按坐标从同一份
        #   全量缓存里取图。取齐 → 0 重渲；只中一部分 → 命中的直接用，缺的才补渲。
        _cache_hit, _cache_miss = _cache_map(_old_meta, frames, limit)
        if _cache_hit and not _cache_miss:
            log.append(f"[cad] 图框图复用已有 {len(_cache_hit)}/{len(frames)} 张"
                       f"（源指纹命中，按坐标取出，0 帧重渲）：{out_dir}")
            # 自动检测路径命中即证明这份记录就是当前全量框：补写 auto/full，
            # 下一轮图纸检查无需再跑图框检测。
            try:
                if _auto and _old_meta and (
                        not _old_meta.get("auto") or not _old_meta.get("full")
                        or _old_meta.get("src_sig") != _src_sig):
                    _old_meta["auto"] = True
                    _old_meta["full"] = True
                    _old_meta["src_sig"] = _src_sig
                    _frame_meta_save(key, "frames", _old_meta)
            except Exception:                            # noqa: BLE001
                pass
            _preseed_transfer_copies(list(_cache_hit.values()), log=log)
            return [_cache_hit[i] for i in sorted(_cache_hit)]
        if _cache_hit:
            log.append(f"[cad] 图框图部分复用：命中 {len(_cache_hit)} 张，"
                       f"补渲 {len(_cache_miss)} 张（不再整批重渲）：{out_dir}")
        _req_n = min(max(0, int(limit)), len(frames)) if limit is not None else len(frames)
        if _cache_hit:
            _render_frames = [frames[i] for i in _cache_miss]
            _render_idx_map = list(_cache_miss)
            _render_limit = None
        else:
            _render_frames = frames
            _render_idx_map = None
            _render_limit = limit
        os.makedirs(out_dir, exist_ok=True)
        # ★ 2026-10-20：图框清单已改落库 drawing_frame_meta，不再需要本地 _frames.json 路径
        # ★ 2026-10-14（用户要求）：先算「图框 → 图号」，出图文件名按图号命名
        _nos = _engine()._frame_drawing_nos(path, frames, tb_meta, log, doc=_doc)
        _n_ok = sum(1 for x in _nos if x)
        log.append(f"[cad] 图框-图号：{_n_ok}/{len(frames)} 框拿到图号"
                   f"（出图按图号命名，前端可按图号过滤）")
        # sig 绑定「图框布局 + 渲染模式」：布局没变且成品比源 DWG 新 → 直接复用。
        #   vec8 = vec7 + 渲染内核换 MuPDF + 多进程并行（2026-10-15，画质不变、提速 4~8×）
    #   vec7 = vec6 + 0 图框兜底改为「总装图优先」（旧缓存只有 4 张且漏总装图，必须失效）
        #   vec6 = vec5 + 按图号命名（vec5 及更早是 frame_XX.png，文件名里没有图号）
        #   vec5 = vec4 + 中文字体根治（_fix_dxf_text_fonts，旧 vec4 图里明细栏是豆腐块）
        #   vec4 = 单色黑 + 按框裁剪 + 无裁边 + 会签栏过滤
        #   vec3 = 旧版（全量 artist + 渲完 PIL 裁边），成图一样但慢 10×，不复用
    #   ★ 2026-10-15 升 vec8：图框出图内核换成 MuPDF（见 _cad_render_frames_vector），
    #   旧 vec7 产物是 matplotlib 渲的 → 必须整批重渲，不能混。
    #   ★ 2026-10-24 升 vec9：*D 尺寸块增强（染亮青 + 抬线宽，治「虚线太淡」），
    #   旧 vec8 产物里尺寸线是 0.05mm 淡青 → 语义变了，必须整批重渲。
        #   ★ 2026-11-16 升 vec10：渲染前把 \U+XXXX 还原成真汉字（顶层 TEXT/MTEXT +
        #   INSERT 的 ATTRIB）。旧 vec9 图里标题栏是「01A\U+7ACB\U+9762\U+56FE」字面转义，
        #   视觉模型照抄转义串 → 图号/名称全错。产物语义变了，必须整批重渲。
        #   ⚠ 这里是**本函数据己的**版本键，与模块级 _RENDER_SIG_VER（r9）是两套，
        #   改渲染内核/文字处理必须两处同步 bump，否则「改了代码仍复用旧图」。
        _sig = _src_sig + "|" + json.dumps([[float(f.get("x0", 0)), float(f.get("y0", 0)),
                                      float(f.get("x1", 0)), float(f.get("y1", 0))]
                                     for f in frames], ensure_ascii=False)
        try:
            _old = _frame_meta_load(key, "frames") or {}
            if _old:
                _files = [x.get("file") for x in (_old.get("frames") or [])]
                # partial=True 表示上次只渲了 VLM 要的前几张 —— 只有当本次要的
                # 数量已被覆盖时才允许复用，否则照样重渲（把全量补齐）
                _enough = (not _old.get("partial")) or (
                    limit and len(_files) >= int(limit))
                if _old.get("sig") == _sig and _enough and _files and all(
                        os.path.isfile(p) for p in _files) \
                        and min(os.path.getmtime(p) for p in _files) >= os.path.getmtime(path):
                    log.append(f"[cad] 图框图复用已有 {len(_files)} 张：{out_dir}")
                    # ★ 2026-10-19：顺手把 src_sig/auto 补写进图框清单（已落库）——
                    #   否则「指纹复用」早退永远没机会写它，入口的源指纹短 circuit
                    #   将永远 miss（旧记录一直是缺键状态）。
                    try:
                        if _old.get("src_sig") != _src_sig or not _old.get("auto"):
                            _old["src_sig"] = _src_sig
                            _old["auto"] = _auto
                            _frame_meta_save(key, "frames", _old)
                    except Exception:                            # noqa: BLE001
                        pass
                    # ★ 2026-10-17：复用早退同样要对账 —— 这正是 V3 残留 46 张的元凶：
                    #   早退直接 return，下面的渲染前清理根本没机会跑，历史命名的图永久留着。
                    _prune_stale_frames(out_dir, _old.get("frames") or [], log)
                    # ★ 2026-10-18：复用分支也补传输版（历史产物可能是 10-18 前渲的，
                    #   没有 .ai1600.jpg → 首次传输仍要现场压图）。
                    _preseed_transfer_copies(_old.get("frames") or [], log=log)
                    return _old.get("frames") or []
        except Exception:                            # noqa: BLE001
            pass
        # 产物使用原子写；不在渲染前清空目录，防止并行模型请求读到缺失文件。
        # —— 首选：matplotlib 逐框矢量渲染（加锁：防解析期渲染与后台全量渲染互踩）——
        try:
            _lk = _frame_render_lock()
        except Exception:                            # noqa: BLE001
            _lk = None
        if _lk:
            with _lk:
                out = _cad_render_frames_vector(path, _render_frames, out_dir, log,
                                                max_w=max_w, limit=_render_limit, frame_nos=_nos,
                                                _idx_map=_render_idx_map,
                                                progress_cb=progress_cb, cancel_cb=cancel_cb,
                                                doc=_doc, work=_doc_path,
                                                _no_parallel=no_parallel)
        else:
            out = _cad_render_frames_vector(path, _render_frames, out_dir, log,
                                            max_w=max_w, limit=_render_limit, frame_nos=_nos,
                                            _idx_map=_render_idx_map,
                                            progress_cb=progress_cb, cancel_cb=cancel_cb,
                                            doc=_doc, work=_doc_path,
                                            _no_parallel=no_parallel)
        _indexed = []
        for record in out:
            local = record.get("index")
            if not isinstance(local, int) or not 0 <= local < len(frames):
                log.append("[cad] 渲染记录缺有效 index，不能确认图框归属")
                continue
            record["index"] = frames[local].get("_request_index", local)
            _indexed.append(record)
        if _cache_hit:
            # 命中记录按「本次请求下标」合并进来；渲染记录 index 已是全量下标，
            # 统一按 frames[i] 的 _request_index 回写，和原整批出图口径一致。
            _merged = []
            for _i in range(_req_n):
                _rec = _cache_hit.get(_i)
                if _rec is None:
                    continue
                _rec = dict(_rec)
                _rec["index"] = frames[_i].get("_request_index", _i)
                _merged.append(_rec)
                _cache_hit.pop(_i, None)
            for _rec in _indexed:
                _merged.append(_rec)
            # 按本次请求顺序重排（补渲记录可能后到）
            _by_req = {}
            for _rec in _merged:
                try:
                    _ri = int(_rec.get("index"))
                except Exception:                        # noqa: BLE001
                    continue
                _by_req[_ri] = _rec
            out = [_by_req[_i] for _i in sorted(_by_req)]
            out = out[:_req_n]
        else:
            out = _indexed
        _partial = len(out) < _render_expected
        if not out:
            log.append("[cad] 按图框出图得到 0 张（图框全空白？）→ 退回整图/瓦片")
            return []
        # ★ 2026-10-18：渲染出口即并存「传输版」（1600px JPEG）——
        #   后续 VLM 喂图零现场处理（口径见 _preseed_transfer_copies）。
        _preseed_transfer_copies(out, log=log)
        # 这是渲染产物清单；数据库暂不可用时画廊仍能定位子目录里的高清 PNG。
        try:
            from common.cad_region_images import atomic_write
            _artifact = json.dumps({"frames": out, "partial": _partial,
                                    "frame_boxes": _fboxes(frames),
                                    "renderer": "cadrender-native",
                                    "renderer_version": _native_render_version()},
                                   ensure_ascii=False).encode("utf-8")
            atomic_write(os.path.join(out_dir, "render_manifest.json"), _artifact)
            atomic_write(os.path.join(_engine().cad_img_dir_for(key), "frames", "render_manifest.json"), _artifact)
        except OSError as _manifest_error:
            log.append("[cad] 渲染产物清单写入失败：%s" % _manifest_error)
        try:
            # ★ 2026-10-19：src_sig/auto 供入口的「源指纹短 circuit」判定
            #   （src_sig=源文件指纹，auto=本次 frames 是否为自动检测产物）
            # ★ 2026-10-20：改落库 drawing_frame_meta（kind='frames'）
            # ★ 2026-11-26：full=本次记录是否覆盖已知全量框；子集补渲不得覆盖
            #   第①步的全量记录，否则下一轮解析又只能看到 4 张、再重渲。
            _old_n = len(_old_meta.get("frames") or []) if _old_meta else 0
            _full = bool(_auto or not _old_meta or len(out) >= _old_n)
            _keep_full = bool(_old_meta and _old_meta.get("auto") and not _auto
                              and len(out) < _old_n)
            if _keep_full:
                log.append("[cad] 本次是图框子集（%d/%d）→ 不覆盖已有全量出图缓存"
                           % (len(out), _old_n))
            else:
                _frame_meta_save(key, "frames", {
                    "sig": _sig, "frames": out, "partial": _partial,
                    "renderer": "cadrender-native",
                    "renderer_version": _native_render_version(),
                    "src_sig": _src_sig, "auto": bool(_auto or _old_meta.get("auto")),
                    "full": _full, "frame_boxes": _fboxes(frames)})
        except Exception:                            # noqa: BLE001
            pass
        # ★ 2026-10-17 出图目录对账（「V3 出现 79 张」根因修复）：
        #   帧文件名随版本演进（frame_XX.png → 图号.png → 图号_02.png），而渲染只写不删，
        #   旧命名的图会永久残留；渲染前的清理（上面）只在走完整重渲路径时执行，
        #   一旦命中「指纹复用」早退分支就跳过 → 历史残留再也没人清。
        #   这里在**渲染完成后**按库内图框清单对账：不在本次清单里的 png/jpg 一律删除。
        if not _partial:
            _prune_stale_frames(out_dir, out, log)
        log.append(f"[cad] 按图框出图完成：{len(out)}/{len(frames)} 框 → {out_dir}"
                   f"（首张 {out[0]['w']}x{out[0]['h']}px）")
        return out
    except InterruptedError:
        # ★ 2026-11-09：取消必须穿透到调用方（否则被这里吞成「失败返回 []」，取消按钮无效）
        raise
    except Exception as e:                           # noqa: BLE001
        log.append(f"[cad] 按图框出图失败（{type(e).__name__}: {str(e)[:100]}）")
        return []


def _prune_stale_pages(out_dir, keep_paths, log=None):
    """页图目录对账：删掉不在「本次页清单」里的历史残留 `page_XX.*`。

    ★ 2026-11-02（用户实报「图纸大图 1/2 生成了俩个重复图片」）：
      `解析结果/<图纸>/pdf_img` 这个目录**跨次复用且只写不删**，于是
        · 上次多页解析留下的 page_01.png（本图实测是 10-31 那次的）；
        · 另一条链路（`backend/pdf_bom_build._render_review_image` 的矢量复核图）
          历史上也往这里写过 1 基的 page_01.png；
      都会一直挂在界面「图纸大图」的翻页里 —— 1 页的 PDF 显示成 2 页、两张还不一样。
      与 2026-10-17「V3 出现 79 张」是同一个病（那边已有 `_prune_stale_frames` 先例），
      这里按同一口径对账：**只认 page_ 前缀**，别的文件（3D 渲染图、导出件）一概不碰。
      删除失败（被占用/无权限）静默跳过，绝不打断解析。"""
    try:
        _keep = {os.path.basename(str(p)) for p in (keep_paths or []) if p}
        if not _keep or not out_dir or not os.path.isdir(out_dir):
            return 0
        _pruned = 0
        for _fn in os.listdir(out_dir):
            _low = _fn.lower()
            if not _low.startswith("page_"):
                continue
            if not _low.endswith((".png", ".jpg", ".jpeg", ".webp")):
                continue
            if _fn in _keep:
                continue
            try:
                os.remove(os.path.join(out_dir, _fn))
                _pruned += 1
            except BaseException:                        # noqa: BLE001
                pass
        if _pruned and log is not None:
            log.append("[渲染] 清掉 %d 张历史残留页图（本次 %d 页）" % (_pruned, len(_keep)))
        return _pruned
    except BaseException:                                # noqa: BLE001
        return 0


def render_pdf(pdf_path, out_dir=None, dpi=130):
    import tempfile
    import pymupdf as fitz   # PyMuPDF 官方推荐写法；原 import fitz 已弃用会告警
    if out_dir is None:
        out_dir = tempfile.mkdtemp(prefix="cad_pdf_")   # 默认不落盘，用完即弃
    os.makedirs(out_dir, exist_ok=True)
    doc = fitz.open(pdf_path)
    paths = []
    from common import cancel_ctx as _cx      # 2026-10-21：逐页渲染也响应取消
    for i, page in enumerate(doc):
        _cx.check_cancelled()
        pix = page.get_pixmap(dpi=dpi)
        p = os.path.join(out_dir, f"page_{i:02d}.png")
        pix.save(p); paths.append(p)
    # ★ 2026-11-02：临时目录本来就是空的，对账只在**复用目录**上有意义（同一路径两次
    #   解析之间会留残留）；失败静默，不影响本次渲染结果。
    _prune_stale_pages(out_dir, paths)
    return paths

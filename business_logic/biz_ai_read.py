# -*- coding: utf-8 -*-
"""biz_ai_read —— AI 读图调度 + 图纸图片收集（零模型成本的确定性调度）。

2026-10-20 自 business_logic/biz_bom_pipeline.py 拆出：_ai_read_frames（像素预算拆批 / LPT 提交序 /
AIMD 自适应并发 / EWMA 自适应超时 / 跨轮次缓存 / 档位阶梯，算法口径见 biz_airead_sched）、
_collect_ai_images、export_to_dwg_img、_frame_img_part、_vlm_chat_hb、_is_timeout_err。

2026-10-20 monolith split：正文自 business_logic/biz_bom_pipeline.py 按职责迁出，
门面 biz_bom_pipeline 保留全量同名 re-export，调用方无感。
"""
# 自举：直接 import 本模块（测试/工具）时项目根可能不在 sys.path
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"), _os.path.join(_ROOT, "common")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)


from business_logic import biz_airead_sched as _AS
from common.vlm_prompt_bits import VISION_FIRST_RULE
import concurrent.futures as _cf
import contextvars as _cv
import threading as _th
import json
import os
import shutil
import time

def pdf_img_dir_for(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_frame_map.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "pdf_img_dir_for", spy) 即生效
    （与引擎侧 _l_bset().pdf_img_dir_for() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp.pdf_img_dir_for(*_a, **_k)


def _apply_gap_fix(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_gap_fix.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "_apply_gap_fix", spy) 即生效
    （与引擎侧 _l_bset()._apply_gap_fix() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._apply_gap_fix(*_a, **_k)


def _engine():
    """引擎依赖门面：委托 business_logic.biz_bom_pipeline._engine()。

    注入状态（m）只存在于门面一份（backend.engine_bom._l_bset 注入）；
    子模块不 import 门面顶层，避免 spec_from_file_location 双载时状态分裂。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._engine()


# ★ 2026-10-13 用户口径：**一个产品 = 一次调用**（5 个产品就调 5 次）。
#   旧行为按 6 张/批切 → 19 帧的 FBSA2A24001 被切成 4 次，模型看不到完整产品。
#   0 = 不限制（全部图片随该产品一次给模型）；需要限流时可在 vlm.max_imgs_per_call 配正整数。
_AI_IMGS_PER_CALL = 0


def export_to_dwg_img(src_path, parse_key, prefix=""):
    """把一张图复制进 dwg_img（<result_root>/<stem>解析结果/dwg_img）。

    ★ 2026-10-16（用户口径）：**图片识别模式（img）的图也要存在这个路径**
      D:\\Desktop\\工作内容\\9月\\{文件名}解析结果\\dwg_img —— 与 CAD 出图、genbom 爆炸图
      同目录，人工翻看/对照只用这一个文件夹，不用再到处找图。

    复制失败不影响识别结果（只影响能否在 dwg_img 里翻看），故一律吞异常并返回 ""。
    返回：目标目录（成功）/ ""（失败）。"""
    try:
        d = _engine().cad_img_dir_for(parse_key or "")
        if not d:
            return ""
        os.makedirs(d, exist_ok=True)
        if not (src_path and os.path.isfile(src_path)):
            return d
        name = str(prefix or "") + os.path.basename(str(src_path))
        dst = os.path.join(d, name)
        # 同源同路径不必自拷贝（上传文件本身就在 dwg_img 里时）
        if os.path.abspath(dst) != os.path.abspath(str(src_path)):
            shutil.copy2(src_path, dst)
        return d
    except Exception as _ce:                          # noqa: BLE001
        print(f"[img] 复制图片到 dwg_img 失败（不影响识别）：{type(_ce).__name__}: {_ce}")
        return ""


def _collect_ai_images(pdf_path=None, parse_key="", limit=None, log=None, render_cad=True,
                       frames=None, tb_meta=None, page_images=None, region_crop=None):
    """挑出「本次解析对应的图纸图片」，供 AI 识别喂图。

    为什么需要（2026-10-13）：之前 AI 补缺是纯文本调用，模型只能看见字段，
    看不见图纸 → 图框里没写的规格/技术要求一律返回空 → 树形 BOM 那几列全空；工序由规则库另行回填。
    现在把图纸本身一起送进去，让模型按图面视图、尺寸标注、明细表、材料表做工程推断。

    ★ 2026-10-13（用户明确口径）：图片是给 AI 识别解析的，**不能异步、必须同步渲染，
      前台等待**；且只渲「前台勾选的大分区/图框」（勾了生产图纸 32 张就出 32 张）。
      frames= 传入过滤后的图框列表（tb_meta["frames"]）→ 全量同步渲染，limit 失效；
      frames=None → 旧行为：自动检测图框、渲前 limit 张。

    挑选顺序（谁有图用谁）：
      img 模式：源文件本身就是图片 → 直接用；
      vlm 模式：pdf_img/ 下的 page_00.png…；
      cad 模式：按图框出图 dwg_img/frames/frame_XX.png（同步渲染全部勾选框）。
    拿不到图就返回空列表 → 调用方自动退回纯文本，任何模式都不会因缺图而崩。

    ★ 2026-11-02：`page_images=` 传入**本次真正渲染出来的页图清单**时优先用它。
      原实现按 `pdf_img/{key}/page_*.png` 通配整个目录，而该目录是**复用**的：
      同一图纸名上次解析留下的页图不会被清掉。实测 M25x25-框架图(250)（加密）.pdf
      本次只渲出 1 页（page_00.png，今天），目录里还躺着上次的 page_01.png（10-31），
      于是日志出现「1 页的 PDF → [AI补缺] 送 2 张图纸」——把**过期页**一起喂给模型，
      它可能按那张旧图补出根本不存在的部件（直接进钱）。故 vlm 路径改为按本次页图送。
      不传（img/cad/genbom 与兼容入口）＝ 原行为，零回归。"""
    out = []
    try:
        key = (parse_key or "").strip()
        src = str(pdf_path or "")
        if not key and src:
            key = _engine().parse_key_of(src)
        _ext = os.path.splitext(src)[1].lower()
        # ① 源文件本身就是图片（img 模式 / 直接上传的图纸照片）
        if _ext in (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff"):
            if os.path.isfile(src):
                out.append(_engine()._shrink_image_for_vlm(src))
            return out[:limit] if limit else out
        # ② vlm：PDF 渲染页图（★ 2026-11-02：给了本次页图清单就用它，别扫目录吃陈图）
        _cands = [str(x) for x in (page_images or []) if x and os.path.isfile(str(x))]
        if not _cands:
            _pdir = pdf_img_dir_for(key) if key else ""
            if _pdir and os.path.isdir(_pdir):
                _cands = sorted(_engine()._glob.glob(os.path.join(_pdir, "page_*.png")))
        for _p in (_cands[:limit] if limit else _cands):
            out.append(_engine()._shrink_image_for_vlm(_p))
        if out:
            return out[:limit] if limit else out
        # ③ cad：★ 按图框出图（一个图框独占 4000px 级画布，明细栏逐行可读）。
        #    frames= 勾选过滤后的图框 → **同步渲染全部**（用户明确：给 AI 的图不能异步）。
        _log = (log if log is not None else [])
        # ★ 2026-10-14：整图预览已下线（用户要求删），兜底不再现渲 {key}_preview.png。
        #   图纸图片只走按图框出图；一张都没渲出来就退回纯文本推理，绝不再烧整图渲染。
        _is_cad_src = (src and os.path.isfile(src)
                       and os.path.splitext(src)[1].lower() in (".dwg", ".dxf"))
        if _is_cad_src:
            if not out:
                try:
                    _frames_r = _engine()._cad_render_frame_images(
                        src, key, _log, frames=frames, tb_meta=tb_meta,
                        limit=(limit if frames is None else None))
                    for _fi in _frames_r:
                        out.append(_fi.get("file"))
                except Exception as _fe:                         # noqa: BLE001
                    _log.append(f"[cad] 按图框出图异常（退预览图）：{type(_fe).__name__}: {str(_fe)[:80]}")
        # —— 兜底：整图预览已于 2026-10-14 下线，渲不出图就退回纯文本推理 ——
    except Exception as _e:                                      # noqa: BLE001
        try:
            (log if log is not None else []).append(
                f"[AI补缺] 取图纸预览图失败（退回纯文本推理）：{type(_e).__name__}: {str(_e)[:100]}")
        except Exception:                                        # noqa: BLE001
            pass
    return out[:limit] if limit else out

# ============ 2. 核心计算（AI 读图框 → 缺口补全 → 物料/要求落库 → 规则回填工序 → VLM 收尾归一）============


# ============ ★ 2026-10-17（AI读图提速三件套）→ 2026-10-18 深夜（调度反馈控制化）============
# 实跑症状（A项目 DWG 连跑）：日志停在「[AI读图] 第1/N 组 → 正在识别…」数分钟不动、
# 进度条钉在 84%；V2 连跑 77 分钟、V5 等到用户取消（截图：单组 200s+ 心跳刷屏）。
# 2026-10-17 四件套（降采样/心跳/并发/进度）只治了「无声」，没治「慢」与「浪费」——
# 固定档位/固定并发/固定超时都是拍脑袋规则，端点甜点随负载漂移；超时后原样重发
# 3 次 = 600s×3 = 30 分钟白等；逐帧兜底组在多产品图纸里被重复提交 N 次（白烧调用）。
# 2026-10-18 起改成反馈控制（算法正文见 business_logic/biz_airead_sched.py）：
#   ① 喂图口径（用户口径：不用降样直接给 AI）：img_max_side=0 → 原图直传；
#      像素预算 read_pixel_budget 内不拆批，超了自动拆 chunk 并发跑
#      （_apply_gap_fix 只补空 → 拆批结果天然并集合并不冲突）。
#   ② 自适应超时：EWMA 实测延迟 ×k 动态定单次超时；超时不再原样重发 →
#      多帧组拆批重试 / 单帧组自动降档（0→1600→1200）。
#   ③ AIMD 并发：成功加法增大、超时/网络错乘性减半，自动探端点甜点；
#      read_workers=1 冻结串行（本地端点排队严重时的自保开关）。
#   ④ LPT 提交序：按「像素 + 候选件数」估算成本降序提交（墙钟 ≈ 最慢批）。
#   ⑤ 跨轮次缓存：prompt 全文 + 帧(路径/大小/mtime) + 档位全键命中 →
#      零调用复用上次结果（用户反复迭代同一张图时，二轮起秒完成）。
# 配置键（「配置」页 vlm 区）：img_max_side(0=原图直传) / read_pixel_budget /
# read_workers / read_max_workers / read_timeout / read_timeout_floor /
# read_hb_every / read_cache / read_auto_degrade / max_imgs_per_call。
_AI_READ_DEFAULT_TIER = 0            # ★ 2026-10-18 用户口径：AI读图默认原图直传（0=不降采样）
_AI_READ_IMG_MAX_SIDE = 0            # ★ 2026-10-19 用户口径：彻底不再降采样、不写 .ai{N}.jpg 传输版（原图直传）
_AI_READ_PIXEL_BUDGET = 16_000_000   # 单次调用像素预算（≈1 张 4000px 图框），超了自动拆批
_AI_READ_WORKERS = 2                 # 初始并发（AIMD 从此起步；=1 冻结串行自保）
_AI_READ_MAX_WORKERS = 6             # AIMD 并发上限（云端端点甜点通常 4~8）
_AI_READ_TIMEOUT = 600               # 单次超时帽（自适应超时的上界）
_AI_READ_TIMEOUT_FLOOR = 180         # 单次超时底（再快的端点也不低于它，防误杀慢调用）
_AI_READ_HB_EVERY = 20.0


def _frame_img_part(path, max_side):
    """图框 → 多模态消息 part：按最长边降采样再编码（_ai_read_frames 专用，2026-10-17）。

    ★ 2026-10-18（用户口径：**不用降样直接给 AI**）—— max_side=0/None 即原图直传：
      不缩放、不转码，按扩展名猜 mime 直接 base64 上传（猜不出回退 image/png），
      失败（文件不可读）再退 _image_to_dataurl。像素预算/超时反馈/降档全由上层
      调度负责（biz_airead_sched），这里只保证「发得出去、一次都不丢」。
    ★ 2026-10-18（用户口径：**按存储图片传输**，max_side>0 时）—— 传输版优先：
      ① 先查「传输版」`<path>.ai{N}.jpg`（渲染时并存 / 上次解析已生成，mtime ≥ 源图）
         → 找到就直接 base64 编码上传，**零 PIL 现场处理**。传输版就是「存在 frames
         目录里的、给模型看的那一张」，传它即「按存储图片传输」。
      ② 没有传输版才走降采样兜底（image_part → shrink_for_vlm_side 自带 mtime
         缓存，同一张图也只压一次；PIL 缺失/文件损坏回退原图 —— 宁可慢，不能丢图：
         缺图的补全是错的，慢只是等的）。

    为什么 max_side>0 时仍保留降采样兜底（算法口径）：VLM 视觉 token ∝ 像素面积，
    图框原图 4000~6000px 是 1600px 的 6~14 倍面积 → 直传原图预填充以分钟计（实测
    32 张原图 22MB base64 → 单次 726s）；1600px 下图框独占整图，明细栏文字仍逐行可辨。
    注意这条兜底现在是**降档阶梯的第二级**：原图直传超时由调度降档到 1600/1200。
    """
    if not max_side:
        try:
            from common.image_utils import file_to_dataurl as _f2d
            return {"type": "image_url", "image_url": {"url": _f2d(path)}}
        except Exception:                                     # noqa: BLE001
            return {"type": "image_url",
                    "image_url": {"url": _engine()._image_to_dataurl(path)}}
    try:
        _tx = "%s.ai%d.jpg" % (os.path.splitext(path)[0], int(max_side))
        if os.path.isfile(_tx) and os.path.getmtime(_tx) >= os.path.getmtime(path):
            from common.image_utils import file_to_dataurl as _f2d
            return {"type": "image_url",
                    "image_url": {"url": _f2d(_tx, "image/jpeg")}}
    except Exception:                                         # noqa: BLE001
        pass
    from common.image_utils import image_part as _impl
    try:
        return _impl(path, max_side=max_side)
    except Exception:                                         # noqa: BLE001
        return {"type": "image_url",
                "image_url": {"url": _engine()._image_to_dataurl(path)}}


def _vlm_chat_hb(cfg, messages, timeout, max_tokens, temperature,
                 hb_tag="", hb_detail="", hb_every=_AI_READ_HB_EVERY, retries=3):
    """`_vlm_chat` + 心跳日志：长阻塞调用期间定时报「还活着、已等多久、会不会超时」。

    为什么：本地 27B 单组实测 285s、云端慢时也要分钟级 —— 旧行为调用期间零日志，
    界面只有一条「正在识别…」，用户侧视为卡死、排查侧无从下手。daemon 线程每
    hb_every 秒一条；调用结束/异常即停。返回/抛异常语义与 `_vlm_chat` 完全一致。

    ★ 上下文传播：心跳线程内的 print 要经 web_api._RoutingWriter 按 task_id 路由到
      前端日志，而新线程默认不带 contextvars → 在调用方线程内 copy_context() 取一份
      （含 task_id），让心跳线程 `ctx.run` 进入。每调用一份独立拷贝，不与工作线程
      正在使用的 Context 对象共用（同一对象不能被多线程同时进入，P0#1 同款教训）。

    ★ retries（2026-10-18）：AI读图路径传 1 —— 重试策略上移到调度器（超时→拆批
      重试 / 降档重试）。底层「原样重发 3 次」在超时时只会把 600s 乘 3（30 分钟白等），
      对慢端点是纯浪费；其它调用方默认 3 次退避重试，行为不变。
    """
    _vlm_chat = _engine()._get_vlm_chat()
    _stop = _th.Event()

    def _hb():
        _t0 = time.time()
        while not _stop.wait(hb_every):
            _el = time.time() - _t0
            print(f"{hb_tag} 已等待 {_el:.0f}s / 上限 {timeout}s（{hb_detail}）"
                  f"——模型仍在生成，未卡死")
            if timeout and _el >= timeout * 0.8:
                print(f"{hb_tag} 已用掉单次超时 80%（{_el:.0f}s/{timeout}s）→ 再不返回"
                      f"将触发超时重试；持续超时请减小喂图张数或换更快的端点")

    _ctx = _cv.copy_context()
    _th.Thread(target=_ctx.run, args=(_hb,), daemon=True).start()
    _t0 = time.time()
    try:
        return _vlm_chat(cfg, messages, timeout=timeout, max_tokens=max_tokens,
                         temperature=temperature, retries=retries)
    finally:
        _stop.set()
        print(f"{hb_tag} 调用返回，用时 {time.time() - _t0:.1f}s（{hb_detail}）")


def _is_timeout_err(e):
    """超时类异常判定（调度器据此决定「拆批重试」而不是「原样重发」）。

    urllib 侧三种形态都要兜住：socket.timeout（3.10+ 与 TimeoutError 同类）、
    URLError(reason=TimeoutError)、以及部分网关返回的文案（timed out / timeout）。
    4xx 能力的拒绝（HTTP Error 400）在调用方先判，不走这里。
    """
    if isinstance(e, TimeoutError):
        return True
    _r = getattr(e, "reason", None)
    if isinstance(_r, TimeoutError):
        return True
    _s = str(e).lower()
    return "timed out" in _s or "timeout" in _s


def _ai_read_frames(parts, tb_meta=None, cfg=None, log=None, frame_files=None, frames=None,
                    assemblies=None, frame_products=None, progress_cb=None):
    """★ 2026-10-13（用户明确）：图框图片必须**逐张**喂给模型识别，不能 4 张一锅烩。

    用户口径：图纸里明明画了部件尺寸、技术要求，VLM 之前没识别到 ——
    旧版把 4 张图塞进一次补缺调用，模型根本看不过来。现在按「从上往下、从左往右」
    的阅读顺序（frame_files 与 frames 同序，来自 _sort_frames_reading_order），
    一张图框一次调用，让模型专门读这一张：部件尺寸标注、技术要求框（工序不由 AI 输出）。

    回填规则（与 _ai_supplement_bom 一致，权威数据不被覆盖）：
      · spec：原规格为空 / parse_spec 解析不出时才写；已确定的不动；
      · **不再接收 AI 工序**：工序只由 craft_rules 在解析末尾统一回填；
      · tech/process_requirements：并集去重挂到部件；图框级要求合并进 tb_meta["requirements"]；
      · 按图推断的内容必须以「〔AI推断〕」开头，可审计。
    ★ 回填匹配口径（2026-10-13 用户明确）：**按名称，不按图号**。
      图上写着的名称（引出标注 / 明细栏 / 标题栏）才是 AI 能读到且与 BOM 行对齐的键；
      图号在不少图纸里缺失或写法不统一（无图号即外购件），拿它当主键会漏补整排行。
      实现：模型返回 name → _norm_name 归一化 → 精确匹配 → 包含匹配（容错 OCR）→
      图号兜底（仅名称实在对不上时）。同名多行（多产品共用件）全部回填。
    帧 → 部件候选：tb_meta["multi_products"] 每个产品带 frame bbox（与 frames 同源），
    按 bbox 匹配产品；图号只用来排优先级（本产品件在前），【不再硬过滤】——
    图号对不上的行靠名称兜回来。单帧失败只跳过该帧，不中断整轮。返回统计 dict。

    ★ 2026-10-17 提速四件套：喂图降采样 / 长调用心跳 / 产品组间并发 / 84→94 进度。

    ★ 2026-10-18 深夜：调度从「固定规则」改成「反馈控制」（治「AI读图一直卡住」；
      算法正文与实测口径见模块头注释区 + business_logic/biz_airead_sched.py）：
      ① 原图直传（用户口径：不用降样直接给 AI），像素预算内不拆批，超了自动拆 chunk；
      ② 自适应超时（EWMA×k），超时不再原样重发 → 多帧组拆批重试 / 单帧组自动降档；
      ③ AIMD 自适应并发（成功 +1、超时/网络错减半），read_workers=1 冻结串行；
      ④ LPT 提交序（重的先发，墙钟 ≈ 最慢批）；⑤ 跨轮次结果缓存（迭代改图二轮起秒完成）。
      同时修旧 bug：逐帧兜底组在多产品图纸里被重复提交 N 次（_tasks += singles 写在
      for 循环体内，见下方 _raw_groups 注释）。
    配置键均在「配置」页 vlm 区可覆盖；read_workers=1 退化为串行自保行为。
    """
    log = log if log is not None else []
    parts = list(parts or [])
    cfg = cfg or _engine().CONFIG.get("vlm", {}) or {}
    stat = {"frames": 0, "specs": 0, "requirements": 0, "skipped": 0,
            "nomatch": 0, "dispatch_errors": 0, "cached": 0, "splits": 0,
            "degraded": 0, "retried": 0}
    if not (cfg.get("base_url") and cfg.get("model")):
        stat["skipped"] = "no_vlm"
        return stat
    _files = [f for f in (frame_files or []) if f and os.path.isfile(str(f))]
    if not _files:
        stat["skipped"] = "no_images"
        return stat
    # ★ 2026-11-16：喂图前先确认模型**真能读图**（详见 common/vlm_client.model_supports_vision）。
    #   触发这次改动的现场证据（亚振无锡项目图纸）：默认模型 deepseek-ai/DeepSeek-V4.1-Flash
    #   是纯文本 LLM，`use_ai` 只看 base_url+model 存在就判「配了 VLM」→ 2 张图框照发，
    #   日志还一路「✅ VLM 返回、结构归一 26 行」。实测同一端点拿到图只回空字符串，
    #   图注/标题栏/明细栏一个字都没读到 —— 表面成功、实际全在文本里猜。
    #   这里不改既有流程（图仍按原口径送），只把「看不见图」这件事**说到明面上**，
    #   并把可读图的替代模型点出来，避免用户以为 AI 在看图。
    _vision_ok = None
    if _files:
        try:
            from common.vlm_client import model_supports_vision
            _vision_ok = model_supports_vision(cfg, log=log)
        except InterruptedError:
            raise
        except Exception as _ve:                             # noqa: BLE001
            log.append("[AI读图] 视觉能力探测异常（%s: %s）→ 按未知处理"
                       % (type(_ve).__name__, str(_ve)[:80]))
            _vision_ok = None
        if _vision_ok is False:
            stat["vision"] = False
            log.append("[AI读图] ⚠ 当前模型（%s @ %s）**无视觉能力**：图片会被端点静默忽略，"
                       "本轮图注/标题栏/明细栏实际读不到，名称与规格只能来自文本 —— "
                       "要真正读图请把 vlm 配置换成视觉模型"
                       "（实测可用：qwen3.8-flash-next-iq3_s / Qwen/Qwen3-VL-8B-Instruct / "
                       "glm-4v-plus / doubao-seed-1-6-vision-250815）。"
                       "（可用环境变量 CAD_VLM_VISION=1 强制跳过探测）"
                       % (cfg.get("model"), cfg.get("base_url")))
        elif _vision_ok is True:
            stat["vision"] = True

    # ---------- 调度旋钮（vlm 区同名键可覆盖；口径见模块头注释区） ----------
    def _cfg_int(_k, _d):
        _v = cfg.get(_k)
        if _v is None or _v == "":
            _v = _d
        try:
            return int(_v)
        except (TypeError, ValueError):
            return int(_d)

    # ★ 2026-10-19（用户口径）：降采样已停用 —— `img_max_side` 配置一律忽略，
    #   喂给 VLM 的永远是原图（图框 PNG 本身 4000px 级，明细栏小字才读得清）。
    #   原配置值只留在日志里，方便用户看到「配了也不生效」这件事（避免误以为没生效）。
    _tier_cfg = max(0, _cfg_int("img_max_side", _AI_READ_DEFAULT_TIER))
    _tier0 = 0                          # 实际喂图档位：0 = 原图直传（不可配置）
    _budget = max(0, _cfg_int("read_pixel_budget", _AI_READ_PIXEL_BUDGET))
    _workers0 = max(1, _cfg_int("read_workers", _AI_READ_WORKERS))
    _wmax = max(_workers0, _cfg_int("read_max_workers", _AI_READ_MAX_WORKERS))
    _timeout = max(10, _cfg_int("read_timeout", _AI_READ_TIMEOUT))
    _tfloor = min(max(10, _cfg_int("read_timeout_floor", _AI_READ_TIMEOUT_FLOOR)), _timeout)
    _hb_every = float(cfg.get("read_hb_every") or _AI_READ_HB_EVERY)
    _per_call = max(0, _cfg_int("max_imgs_per_call", _AI_IMGS_PER_CALL))
    _use_cache = str(cfg.get("read_cache", "1")).strip().lower() not in (
        "0", "false", "no", "off", "")
    _auto_deg = str(cfg.get("read_auto_degrade", "1")).strip().lower() not in (
        "0", "false", "no", "off", "")
    # ★ 2026-10-18（用户口径：调度模式）：候选件按品类分桶 → prompt 只装配实际出现的
    #   品类规则段 → 回填后按桶校验（详见 business_logic/biz_skill_dispatch.py）。
    #   配置页 vlm 区 dispatch_skills=0 可关（退回全家桶单提示词旧行为）。
    _dispatch = str(cfg.get("dispatch_skills", "1")).strip().lower() not in (
        "0", "false", "no", "off", "")
    _sched = _AS.Aimd(init=_workers0, hi=_wmax, enabled=(_workers0 > 1))
    _tmo = _AS.EwmaTimeout(init=_timeout, lo=_tfloor, hi=_timeout)

    # ★ 一对多映射（2026-10-13 实跑踩到的真根因）：
    #   同一图号在 BOM 里会出现【多行】——一张 DWG 含多个产品，各产品下都有「立柱板1」
    #   FBSA2A24001-1。旧版 setdefault 只留住第一行 → 修复后 35 个自制部件仍只补到 14 个
    #   （明细里同图号的第 2、3 行全是「（缺）」）。同图号 = 同一件 = 同一工艺，必须全补。
    # ★ 2026-10-13 再改（用户口径）：**回填以「名称」为主键，图号只作兜底**。
    #   图号在不少图纸里缺失或写法不统一（无图号即外购件），只按图号匹配 →
    #   图号不规范的行永远补不上；而名称是图上写着的（引出标注/明细栏/标题栏），AI 读得到。
    by_ref, by_name = {}, {}
    for p in parts:
        _ref = str(p.get("part_no") or p.get("drawing_no") or p.get("name") or "").strip()
        if _ref:
            by_ref.setdefault(_ref, []).append(p)
        _nm = _engine()._norm_name(p.get("name"))
        if _nm and len(_nm) >= 2:
            by_name.setdefault(_nm, []).append(p)
    # ★ 2026-10-13 深夜补：**自制部件（assemblies）也要进逐帧读图**——
    #   实跑 A项目图纸：部件行也有规格/技术要求缺口，而旧清单只送了 parts（部件），
    #   35 个自制部件一个没喂 → 模型想补也没对象。工序不在这里补，由规则库回填。
    asm_by_ref = {}
    for a in (assemblies or []):
        _ref = str(a.get("part_no") or a.get("name") or "").strip()
        if _ref:
            asm_by_ref.setdefault(_ref, []).append(a)
        _nm = _engine()._norm_name(a.get("name"))
        if _nm and len(_nm) >= 2:
            by_name.setdefault(_nm, []).append(a)
    # 图号兜底表并入（名称对不上时才用）
    for _r, _lst in asm_by_ref.items():
        by_ref.setdefault(_r, []).extend(_lst)
    log.append(f"[AI读图] 回填索引：名称 {len(by_name)} 组 / 图号 {len(by_ref)} 组"
               f"（部件 {len(parts)}，含 {len(assemblies or [])} 个装配结构）")

    # 产品 ↔ 图框：按 bbox 匹配（extract_multi_products 的 product["frame"] 与 detect_frames 同源）
    products = (tb_meta or {}).get("multi_products") or []
    _key = lambda f: (round(float(f.get("x0", 0)), 3), round(float(f.get("y0", 0)), 3),
                      round(float(f.get("x1", 0)), 3), round(float(f.get("y1", 0)), 3))
    prod_by_frame = {}
    for _pd in products:
        _fr = _pd.get("frame") or {}
        if _fr:
            prod_by_frame.setdefault(_key(_fr), _pd)

    _n = len(_files)
    # ★ 2026-10-13（用户口径）：**按产品成组喂图**——同一产品的全部图框一起给模型，
    #   候选项也只限该产品 → 模型不会拿别家产品的图纸去补这家的件（"乱分析"的根因）。
    #   旧「一张图框一次调用」时，每帧的候选清单里混着 5 个产品的件，模型只能瞎配。
    _fps = list(frame_products or [])
    while len(_fps) < _n:
        _fps.append(None)
    _gbuckets, _singles = {}, []
    for _i in range(_n):
        _k = _fps[_i] or None
        if _k is None:
            _singles.append(_i)                            # 归属不明的帧：保留逐帧跑
        else:
            _gbuckets.setdefault(_k, []).append(_i)
    # ★ 修 bug（2026-10-18）：旧版 `_tasks += [(None, [_i]) for _i in _singles]` 写在
    #   产品分组的 for 循环**体内** → 逐帧兜底组被重复追加「产品组数」次，多产品图纸
    #   白烧 N-1 倍 VLM 调用（这正是「一直卡住」的隐形放大器）。现在只追加一次。
    _raw_groups = [(k, list(v)) for k, v in _gbuckets.items()] \
        + [(None, [_i]) for _i in _singles]

    def _is_owned(part_no, source):
        """该件是否已有「自己的产品组」。有主的事就不要到别人组里串门。"""
        _pn = str(part_no or "").strip()
        _src = str(source or "").strip()
        return any((_pn and _pn.startswith(k)) or _src == k for k in _gbuckets.keys())

    _dead = [False]          # ★ 2026-10-14：模型不支持图片（4xx）→ 剩余组不再白传
    _dead_lock = _th.Lock()  # _dead 跨线程读写保护（并发提交时判定早退）

    def _group_meta(_idxs):
        """组 → (dno, dname)：按该组首帧 bbox 匹配产品（确定性，调用/回填两侧算得同值）。"""
        _fr = (frames or [{}] * _n)[_idxs[0]] if frames else {}
        _pd = prod_by_frame.get(_key(_fr)) if _fr else None
        return (str((_pd or {}).get("drawing_no") or "").strip(),
                str((_pd or {}).get("name") or "").strip())

    def _plan_group(_k, _idxs):
        """（主线程·确定性）一组的候选件清单 + 品类桶 + 组元信息 —— chunk 之间共享。

        ★ 候选件：图号只用于「排队优先级」，不再当硬门槛（用户口径：按名称匹配）。
          旧版 `source!=_dno and not part_no.startswith(_dno) → continue` 会把图号写法
          不规范的行整排挡在门外，模型想补也补不到。现在：本产品的件排前面，
          其余有缺口的件补位（图号对不上时靠名称兜回来）。
        成组模式【严格限定本产品】+ 例外带**孤儿件**（图号不属于任何已知产品组）；
        逐帧兜底模式（没取到产品归属）才完全放宽，靠名称兜。
        部件同样只补规格/技术要求（AI 不再返回工序）。"""
        _dno, _dname = _group_meta(_idxs)
        _in_prod, _out_prod = [], []
        for p in parts:
            _ref = str(p.get("part_no") or p.get("drawing_no") or p.get("name") or "").strip()
            _nm = str(p.get("name") or "").strip()
            if not _ref and not _nm:
                continue
            if str(p.get("spec") or "").strip() \
                    and (p.get("tech_requirements") or p.get("process_requirements")):
                continue                                   # 规格+要求都有，不占 token
            _x = {"ref": _ref, "name": _nm,
                  "spec": str(p.get("spec") or ""),
                  "material": str(p.get("material") or ""),
                  "make_type": str(p.get("make_type") or "")}
            _in_frame = (not _dno) or str(p.get("source") or "").strip() == _dno \
                or str(p.get("part_no") or "").startswith(_dno)
            _x["_own"] = _is_owned(p.get("part_no"), p.get("source"))
            (_in_prod if _in_frame else _out_prod).append(_x)
        # 自制部件：只补规格/技术要求，工序由 craft_rules 回填
        for _aref, _alist in asm_by_ref.items():
            a = _alist[0]
            if str(a.get("spec") or "").strip() \
                    and (a.get("tech_requirements") or a.get("process_requirements")):
                continue
            if str(a.get("make_type") or "").strip() not in ("", "自制"):
                continue
            _x = {"ref": _aref, "name": str(a.get("name") or ""),
                  "spec": str(a.get("spec") or ""),
                  "material": str(a.get("material") or ""),
                  "make_type": "自制",
                  "kind": "assembly"}
            _x["_own"] = _is_owned(_aref, a.get("source"))
            _in_frame = (not _dno) or str(a.get("source") or "").strip() == _dno \
                or _aref.startswith(_dno)
            (_in_prod if _in_frame else _out_prod).append(_x)

        def _dedup(pool):
            _seen, _u = set(), []
            for _x in pool:
                _k = _engine()._norm_name(_x["name"]) or str(_x["ref"]).strip()
                if not _k or _k in _seen:
                    continue
                _seen.add(_k)
                _u.append(_x)
            return _u

        _strict = bool(_k)
        if _strict:
            _uniq_items = _dedup(_in_prod + [x for x in _out_prod if not x.get("_own")])
        else:
            _uniq_items = _dedup(_in_prod + _out_prod)
        _uniq_items.sort(key=lambda _x: 0 if _x.get("kind") == "assembly" else 1)
        _items = _uniq_items[:30]
        # 品类分桶（专家团模式）：prompt 只装配实际出现的品类规则段，prompt 更短、
        # 规则不互斥；回填后按同一分桶校验（_apply_result）。
        # 统一委托 cad_skill_expert.gapfill_classify —— 与 CAD 结构图 VLM 阶段
        # expert_block 复用同一套分桶/品类判定逻辑（biz_skill_dispatch 是底层实现，
        # cad_skill_expert 是统一入口）。
        _buckets = {}
        # ★ 2026-10-20：产品级品类归类（件级桶之外的正交一轴）。
        #   件级桶回答「这件按什么材质口径算」，品类回答「这产品该怎么拆」——
        #   沙发/卫浴/门窗这类整装口径专家（必须拆成木架+海绵+面料、不许只拆
        #   一行成品）挂在品类轴上，件级桶装不下这些整表级机检。
        #   判定信号 = 产品名（图号名）+ 候选件名/材质。
        _cats = []
        _cat_detail = ""
        if _dispatch and _items:
            try:
                from backend import cad_skill_expert as _EX
                _buckets, _cats, _cat_detail = _EX.gapfill_classify(
                    _items, _dname or "", log=log)
            except Exception as _ce:                        # noqa: BLE001 —— 分桶异常不阻断
                print(f"[cad·gapfill] 专家团分桶异常（退回单提示词）：{type(_ce).__name__}: {str(_ce)[:80]}")
                _buckets = {}
                _cats = []
        return {"key": _k, "idxs": list(_idxs), "dno": _dno, "dname": _dname,
                "items": _items, "buckets": _buckets,
                "cats": _cats, "cat_detail": _cat_detail}

    # ---------- 任务编排：产品组 → 像素预算拆批（阅读序定 seq，提交序按 LPT） ----------
    _px = {}

    def _pix(_i):
        if _i not in _px:
            _px[_i] = _AS.pixels_of(_files[_i])
        return _px[_i]

    _plans = [_plan_group(_k, _idxs) for _k, _idxs in _raw_groups]
    _tasks = []
    for _pl in _plans:
        # ① 像素预算拆批：VLM 视觉 token ∝ 像素面积，超预算就切 chunk（并发跑，
        #    _apply_gap_fix 只补空 → 多 chunk 结果天然并集合并，不互相覆盖）。
        _chunks = _AS.split_by_budget(_pl["idxs"],
                                       {i: _pix(i) for i in _pl["idxs"]}, _budget)
        # ② 显式每批张数上限（vlm.max_imgs_per_call）再切一刀
        if _per_call > 0:
            _cc = []
            for _c in _chunks:
                for _s in range(0, len(_c), _per_call):
                    _cc.append(_c[_s:_s + _per_call])
            _chunks = _cc or _chunks
        _m = len(_chunks)
        for _ki, _c in enumerate(_chunks, 1):
            _tasks.append({"seq": len(_tasks) + 1, "plan": _pl, "idxs": list(_c),
                           "part_k": _ki, "part_m": _m, "tier": _tier0, "attempts": 0,
                           "prio": 0, "timeout": _timeout,
                           "cost": _AS.task_cost(sum(_pix(i) for i in _c),
                                                 len(_pl["items"]))})
    _ntask = len(_tasks)
    # ★ 2026-10-19：降采样/传输版已停用，AI 喂图始终原图直传（img_max_side 配置已忽略）
    _tier_txt0 = "原图直传（降采样已停用 · img_max_side=%s 已忽略）" % (_tier_cfg,)
    log.append("[AI读图] 开始识别：%d 张图框 → %d 批（%s）；%s · 像素预算 %.1fMpx/次"
               "（超了自动拆批）· 并发 %d→%d（AIMD 自适应%s）· 单次超时 %ds~%ds（自适应）"
               "· 缓存%s · 超时降档%s"
               % (_n, _ntask,
                  ("按产品分成 %d 组：%s" % (
                      len(_gbuckets),
                      "、".join("%s(%d帧)" % (k, len(v)) for k, v in _gbuckets.items())))
                  if _gbuckets else "未取到产品归属，逐帧兜底 %d 批" % _ntask,
                  _tier_txt0, _budget / 1e6, _workers0, _wmax,
                  ("" if _workers0 > 1 else "·已冻结"),
                  _tfloor, _timeout, ("开" if _use_cache else "关"),
                  ("开" if _auto_deg else "关")))

    def _build_prompt(_pl, _idxs, _t):
        """（工作线程）本批 prompt：基础提示词 + 图面要求 + 品类调度规则段。

        拆批感知：part_m>1 时明确告诉模型「这只是该产品的第 k/m 批」，
        否则模型会以为手里这组图就是全部信息，对缺失的件乱编。"""
        _dno, _dname = _pl["dno"], _pl["dname"]
        _items = _pl["items"]
        # 图框级技术要求（确定性抽取已有的给模型复核补漏）
        _req0 = (tb_meta or {}).get("requirements") or {}
        _req_hint = ""
        if _req0.get("tech_requirements") or _req0.get("process_requirements"):
            _req_hint = ("已抽取的图纸要求（请对照本图补全遗漏，返回完整合并列表）："
                         + " / ".join(str(t)[:50] for t in
                                      (_req0.get("tech_requirements") or [])[:8]
                                      + (_req0.get("process_requirements") or [])[:8]))
        _img_no = "、".join(os.path.basename(_files[i]) for i in _idxs)
        if _t["part_m"] > 1:
            _frame_note = ("★ 该产品图框较多，分 %d 批传输，本批是第 %d 批（共 %d 张）："
                           "请只基于**本批图面**能确认的内容补全；本批看不到的件不要猜、"
                           "不要编（其余批次各自只读各的，返回会由系统并集合并）。\n"
                           % (_t["part_m"], _t["part_k"], len(_idxs)))
        else:
            _frame_note = ("这些图合起来才是这件产品的完整信息：可能有总装图、部件图、"
                           "下料图、工艺路线。\n")
        prompt = (
            VISION_FIRST_RULE + "\n"
            + f"你是资深家具/机械制图审图员。下面 {len(_idxs)} 张图属于**同一件产品**"
            + (f"（图号 {_dno}" + (f" 名称 {_dname}" if _dname else "") + "）" if _dno else "")
            + f"，是从整张 DWG 按图框切出来的（第 {_t['seq']}/{_ntask} 批，阅读顺序：从上往下、从左往右）：\n"
            + _img_no + "\n"
            + _frame_note
            + (_req_hint + "\n" if _req_hint else "")
            + "★ 重要：下面待补的清单**只包含本产品的件**，请把注意力放在这批图上，"
            "不要把别张图上的内容套过来。请仔细读视图、尺寸标注、引出说明、工艺路线栏、"
            "技术要求框和明细栏/标题栏。\n"
            + "\n【匹配口径 · 最重要】系统按【名称】回填，不按图号：\n"
            "  · 请从图上（视图引出标注 / 明细栏 / 标题栏）读出该件的名称，原样写进 name 字段；\n"
            "  · name 与清单里的 name 对齐即可（空格、连字符、全角半角差异系统会自己抹平）；\n"
            "  · ref 只是系统内部编号，图上通常没有，**不要把图号当名称填进 name**；\n"
            "    实在读不到名称时才把清单里的 ref 原样回传，作为兜底；\n"
            "  · 图上有、但清单里找不到的件，也照样返回（写清 name），系统会按名称匹配；\n"
            "  · 清单里的件在这批图上看不到 → 不要返回，不要编造。\n"
            + "\n任务：逐件补全下面清单里的缺口（现有值为空 = 还没识别到）：\n"
            "  · spec：图上标注的规格/下料尺寸。**只写尺寸数字，不要写材质名、不要写单位**，\n"
            "    数字之间固定用半角 x 连接，例：985x91x10、25x10、M8x50、Ø25x10\n"
            "    （不要写成 985mm×91mm×10mm，也不要写「316L不锈钢板 …」）；\n"
            "  · tech_requirements / process_requirements：图上「技术要求/工艺要求」框的逐条文本；\n"
            "    图上没有的按工程推断补，每条必须以「〔AI推断〕」开头；严禁编造具体标准号/数值。\n"
            "  · ★ 工序（processes / 工艺路线）由系统规则库统一生成，**你不要返回任何工序字段**；\n"
            "    图上看到的工序步骤只作为技术/工艺要求文本返回，不要写成 processes。\n"
            "  · 另外，若你能从这批图直接判断，也请一并补全下列【全局补缺项】（看不出来就省略，严禁猜）：\n"
            "    - unit_fixes：某件用量单位不合理或缺少「用量↔采购」换算；每项 {\"ref\":<名称/图号>,\"usage_unit\":<合理用量单位>,\"conv_unit\":<采购单位>,\"conv_factor\":<数值>}\n"
            "    - spec_translations：把图上口语化规格标准化（如「厚18」→「18」）；每项 {\"ref\":<名称/图号>,\"spec_translated\":<标准化规格>}\n"
            "    - price_fixes / bought_price_fixes：你较有把握的材料/外购件单价（⚠ 仅供估算·待核价）；\n"
            "      {\"material\":<材质名>,\"unit_price\":<数值>,\"price_unit\":<单位>} / {\"ref\":<外购件名称/图号>,\"unit_price\":<数值>,\"price_unit\":<单位>}\n"
            + (json.dumps(_items, ensure_ascii=False) if _items else "（这批图没有待补的部件，只提取图纸要求）")
            + "\n\n严格只输出一个 JSON 对象，不要解释、不要 ``` 围栏：\n"
            '{"part_enrich":[{"name":<图上读到的名称>,"ref":<兜底，可省略>,"spec":<规格>,'
            '"tech_requirements":[<逐条>],"process_requirements":[<逐条>]}],'
            '"requirements":{"tech_requirements":[<本批图技术要求逐条>],"process_requirements":[<本批图工艺要求逐条>]},'
            '"unit_fixes":[{"ref":<名称/图号>,"usage_unit":<合理用量单位>,"conv_unit":<采购单位>,"conv_factor":<数值>}],'
            '"spec_translations":[{"ref":<名称/图号>,"spec_translated":<标准化规格>}],'
            '"price_fixes":[{"material":<材质名>,"unit_price":<数值>,"price_unit":<单位>}],'
            '"bought_price_fixes":[{"ref":<外购件名称/图号>,"unit_price":<数值>,"price_unit":<单位>}]}\n'
            "规则：清单里没有的部件不要编造；拿不准的项留在数组外；只写有图面依据的内容。"
        )
        # ★ 2026-10-18（用户口径：调度模式）—— 候选件先分类，prompt 只装配**实际出现的
        #   品类**的专属规则段：没有玻璃件就不把玻璃规则写进 prompt（更短更快），
        #   五金专家的「禁止开料/封边」也不会再误判板件的正常工序（规则按品类隔离）。
        if _dispatch and (_pl["buckets"] or _pl.get("cats")):
            try:
                from backend import cad_skill_expert as _EX
                prompt, _dkinds = _EX.gapfill_dispatch_prompt(prompt, _pl["buckets"],
                                                               categories=_pl.get("cats"))
                if _dkinds:
                    # 用 cad_skill_expert.gapfill_classify 已在 _plan_group 打过分桶摘要日志，
                    # 这里只打印本批次装配结果（避免重复）。
                    _dmsg = ("[cad·gapfill] 专家团装配 第 %d/%d 组候选 %d 件 → 已装配 %s"
                             % (_t["seq"], _ntask, len(_items), "、".join(_dkinds)))
                    if _pl.get("cats"):
                        _dmsg += "；产品归类：%s" % (_pl.get("cat_detail") or "、".join(_pl["cats"]))
                    log.append(_dmsg)
                    print(_dmsg)
            except Exception as _de:                        # noqa: BLE001 —— 装配异常不阻断主流程
                print(f"[cad·gapfill] 专家团装配异常（退回原提示词）：{type(_de).__name__}: {str(_de)[:80]}")
        return prompt

    def _run_task(_t):
        """（工作线程）建 prompt → 缓存命中即返回 → 按档位喂图 → 带心跳调用 VLM。
        **只调用、不回填**（回填由主线程 _apply_result 按任务序执行，确定性优先）。
        返回 (task, status, data|None, err|None, sent_mb, elapsed)；
        status ∈ ok / cache / timeout / dead4xx / nonjson / error。"""
        _pl = _t["plan"]
        _seq, _idxs, _tier = _t["seq"], _t["idxs"], _t["tier"]
        _items = _pl["items"]
        prompt = _build_prompt(_pl, _idxs, _t)
        # —— 跨轮次缓存（prompt 全文 + 帧身份 + 档位全键命中 → 零调用复用）——
        _ck = None
        if _use_cache:
            try:
                _ck = _AS.cache_key(
                    cfg.get("model") or "", cfg.get("base_url") or "", prompt,
                    [(str(_files[i]), os.path.getsize(_files[i]),
                      os.path.getmtime(_files[i])) for i in _idxs], _tier)
                _hit = _AS.cache_get(_ROOT, _ck)
            except Exception:                                # noqa: BLE001 —— 缓存异常不阻断
                _ck, _hit = None, None
            if _hit is not None:
                stat["cached"] += 1
                print(f"[AI读图] {_seq}/{_ntask} 缓存命中（{_ck[:8]}）→ 跳过 VLM 调用"
                      f"（{len(_idxs)} 张图 · {len(_items)} 候选件 · "
                      f"{'原图直传' if not _tier else '%dpx 档' % _tier}）")
                return (_t, "cache", _hit, None, 0.0, 0.0)
        _content = [{"type": "text", "text": prompt}]
        _raw_b = _sent_b = 0
        _tx_hit = _tx_new = 0
        for i in _idxs:
            _fp = str(_files[i])
            try:
                _raw_b += os.path.getsize(_fp)
            except OSError:
                pass
            # ★ 2026-10-18：传输版命中统计（「按存储图片传输」可验证：命中 = 零现场处理，
            #   直接把 frames 目录里存好的 .ai{N}.jpg 编码上传；未命中才现场降采样）。
            if _tier:
                try:
                    _tx = "%s.ai%d.jpg" % (os.path.splitext(_fp)[0], int(_tier))
                    if os.path.isfile(_tx) and os.path.getmtime(_tx) >= os.path.getmtime(_fp):
                        _tx_hit += 1
                    else:
                        _tx_new += 1
                except OSError:
                    pass
            _part = _frame_img_part(_fp, _tier)
            _sent_b += len(_part["image_url"]["url"]) * 3 // 4    # base64 → bytes 近似值
            _content.append(_part)
        _raw_mb, _sent_mb = _raw_b / 1048576.0, _sent_b / 1048576.0
        _msgs = [{"role": "system",
                  "content": "你是资深 CAD 图纸审图助手。回答前必须先逐张查看随附图纸图像，"
                             "理解图框、标题栏、明细栏、视图和尺寸标注；图面优先于文字清单。"
                             "只输出一个 JSON 对象，不要解释、不要围栏。"},
                 {"role": "user", "content": _content}]
        _hb_tag = f"[AI读图] {_seq}/{_ntask} 组"
        _tier_txt = "原图直传（降采样已停用）"
        _hb_detail = (f"{len(_idxs)} 张图 · 原图 {_raw_mb:.1f}MB → {_tier_txt}")
        _t0 = time.time()
        try:
            # ★ retries=1：超时后的重试策略上移到调度器（拆批 / 降档）——
            #   底层「原样重发 3 次」在慢端点上等于 600s×3 的白等。
            resp = _vlm_chat_hb(cfg, _msgs, timeout=_t["timeout"], max_tokens=8192,
                                temperature=0.0, hb_tag=_hb_tag, hb_detail=_hb_detail,
                                hb_every=_hb_every, retries=1)
            txt = (resp.get("choices") or [{}])[0].get("message", {}).get("content") or ""
        except Exception as _e:                              # noqa: BLE001
            _el = time.time() - _t0
            # ★ 2026-10-14：4xx（400/415/422）= 请求本身被拒，多半是模型不支持图片。
            #   这种情况下其余组再传一遍几 MB 的图也是同一个结果 → 标记后整轮早退。
            #   网络类错误（超时/5xx）不算 —— 那种重试别的组可能还有救。
            _code = getattr(_e, "code", None)
            _is4xx = isinstance(_code, int) and 400 <= int(_code) < 500
            if not _is4xx:
                _s = str(_e).lower()
                _is4xx = ("http error 4" in _s) or ("bad request" in _s) or ("unsupported" in _s)
            if _is4xx:
                return (_t, "dead4xx", None, _e, _sent_mb, _el)
            if _is_timeout_err(_e):
                return (_t, "timeout", None, _e, _sent_mb, _el)
            return (_t, "error", None, _e, _sent_mb, _el)
        _el = time.time() - _t0
        data = _engine()._extract_json(txt)
        if not isinstance(data, dict):
            # ★ 2026-10-18：截断类失败不重试（原样重发仍会截断）。失败记账统一走
            #   _fail（主线程），这里只回状态，避免同一原因在 log 里出现两条。
            return (_t, "nonjson", None, ValueError("返回非 JSON：%s" % str(txt)[:120]),
                    _sent_mb, _el)
        if _use_cache and _ck:
            _AS.cache_put(_ROOT, _ck, data)
        return (_t, "ok", data, None, _sent_mb, _el)

    def _apply_result(_seq, _pl, data, _sent_mb):
        """（主线程）按任务序回填一组的识别结果（多 chunk 先并集合并）——
        施加顺序与旧串行版完全一致。"""
        _dno = _pl["dno"]
        # ★ 2026-10-16f：统一经 _apply_gap_fix 回填（名称优先、图号兜底、同名多行全补；
        #   覆盖 part_enrich + requirements + unit_fixes + spec_translations +
        #   price_fixes + bought_price_fixes；AI 工序字段一律丢弃）—— 与旧 _ai_supplement_bom
        #   覆盖项完全一致，但按【产品成组】一次调用，不再二次喂图（收敛单入口）。
        _gf = _apply_gap_fix(parts, tb_meta, data, cfg, log, by_name=by_name, by_ref=by_ref)
        for _k in ("specs", "requirements", "units", "convs", "prices"):
            if _gf.get(_k):
                stat[_k] = stat.get(_k, 0) + _gf[_k]
        if _gf.get("unmatched"):        # ★ 旧代码把 unmatched 写进了 stat["unmatched"]
            stat["nomatch"] = stat.get("nomatch", 0) + _gf["unmatched"]   # 而日志读的是 nomatch
        # ★ 2026-10-18（调度模式）：回填后按桶校验模型输出 —— 每个桶只过该品类技能的
        #   checks（板件行不会被五金规则误判），error 级问题进复问计划（见 plan_repair）。
        _bk = _pl["buckets"]
        if _bk and _dispatch:
            try:
                from backend import cad_skill_expert as _EX
                _rows = list((data or {}).get("part_enrich") or [])
                # ★ 2026-11-25：校验前先剥掉模型可能残留的工序字段，
                #   否则 require_proc/bought_no_proc 会拿 AI 工序报假错并触发复问。
                _rows = [{k: v for k, v in (_r or {}).items()
                          if k not in ("processes", "procs", "process")}
                         for _r in _rows]
                if _rows:
                    # 机检统一走 cad_skill_expert.gapfill_validate —— 确保与 CAD 侧
                    # expert_block 复用同一套机检口径（底层 biz_skill_dispatch.validate_buckets）。
                    _rep = _EX.gapfill_validate(_bk, _rows, categories=_pl.get("cats"))
                    if _rep["issues"]:
                        stat["dispatch_errors"] = stat.get("dispatch_errors", 0) + _rep["stats"]["errors"]
                        _msg = ("[cad·gapfill] 专家团校验 第 %d/%d 组：%d 错 / %d 警（%s）"
                                % (_seq, _ntask, _rep["stats"]["errors"], _rep["stats"]["warns"],
                                   "；".join("%s·%s" % (i.get("kind") or "?",
                                                      str(i.get("msg") or "")[:36])
                                            for i in _rep["issues"][:4])))
                        log.append(_msg)
                        print(_msg)
                        # 复问计划统一走 cad_skill_expert.gapfill_plan_repair ——
                        # 候选件清单在 _pl 里（_items 是 _run_task 局部变量，这里取不到）。
                        _plan = _EX.gapfill_plan_repair(_bk, _rep, items=_pl.get("items") or [],
                                                        categories=_pl.get("cats"))
                        if _plan:
                            print("[cad·gapfill] 专家团复问计划 第 %d 组待定点复问品类：%s"
                                  % (_seq, "、".join("%s(%d行)" % (k, len(v["items"]))
                                                     for k, v in _plan.items())))
            except Exception as _ve:                        # noqa: BLE001 —— 校验异常不阻断回填
                print(f"[cad·gapfill] 专家团校验异常（跳过）：{type(_ve).__name__}: {str(_ve)[:80]}")
        # ★ 2026-10-14：原来只 print → 界面看不到进度（用户反馈「日志不打印了」）。
        #   改为 print + log.append 双写。
        _msg1 = (f"[AI读图] {_seq}/{_ntask} " + (f"[{_dno}] " if _dno else "")
                 + f"{len(_pl['idxs'])}张图：补 {_gf.get('specs',0)+_gf.get('requirements',0)} 处"
                   f"（规格 {stat['specs']} / 要求 {stat['requirements']} 累计；工序由规则库回填）")
        log.append(_msg1)
        print(_msg1)

    def _start_line(_t):
        _pl = _t["plan"]
        _s = (f"[AI读图] 第 {_t['seq']}/{_ntask} 组：{len(_t['idxs'])} 张图"
              + (f"（产品 {_pl['key']}）" if _pl["key"] else "（逐帧兜底）")
              + (f"［第 {_t['part_k']}/{_t['part_m']} 批］" if _t["part_m"] > 1 else ""))
        _tier_txt = "原图直传（降采样已停用）"
        if _sched.limit > 1:
            return _s + (f" → 排队/识别中（并发 {_sched.limit} · 超时上限 {_t['timeout']}s"
                         f" · {_tier_txt}）")
        return _s + f" → 正在识别…（超时上限 {_t['timeout']}s · {_tier_txt}）"

    # ---------- 进度（84→94）：按「已完成组」计数，只增不减 ----------
    def _prog_read(_done, _ntot):
        if not progress_cb:
            return
        try:
            progress_cb(84 + 10 * _done // max(1, _ntot), f"AI 读图 {_done}/{_ntot} 组")
        except Exception:                                    # noqa: BLE001
            pass

    _seq_done = set()

    def _mark_seq_done(_seq):
        """一组（含其所有 chunk/重试子批）出结果或判定失败 → 推一次进度。"""
        if _seq in _seq_done:
            return
        _seq_done.add(_seq)
        _prog_read(len(_seq_done), _ntask)

    # ---------- 执行：AIMD 并发 + LPT 提交 + 滑窗 + 超时拆批/降档 ----------
    _results = {}           # seq -> [data, ...]（多 chunk/多子批，最后并集合并）
    _failed = {}            # seq -> 失败原因
    _sent_by_seq = {}       # seq -> 实发 MB（仅日志用）
    _unsent = list(_tasks)  # 动态 LPT：子批重入后按 lpt_key 重排（子批 prio=1 优先）
    _tier_now = [_tier0]    # 全局喂图档位（单帧超时 → 降档，未提交的任务同步跟随）
    _dead_logged = [False]

    def _fail(_t, _reason):
        _failed[_t["seq"]] = _reason
        _m = f"[AI读图] {_t['seq']}/{_ntask} 调用失败（{_reason}，跳过该组）"
        log.append(_m)
        print(_m)
        _mark_seq_done(_t["seq"])

    def _retry_child(_t, _idxs, **kw):
        """派生子批（同 seq，结果并入本组）：prio=1 → 优先补位。"""
        _c = dict(_t)
        _c["idxs"] = list(_idxs)
        _c["attempts"] = int(_t["attempts"]) + 1
        _c["prio"] = 1
        _c.update(kw)
        _unsent.append(_c)
        return _c

    def _handle(_r):
        """（主线程）消化一个在飞任务的结果：成功入库 / 失败重排 / 早退 / 降档。"""
        _t, _st, _data, _err, _sent, _el = _r
        _seq = _t["seq"]
        _sent_by_seq[_seq] = _sent_by_seq.get(_seq, 0.0) + float(_sent or 0.0)
        if _st in ("ok", "cache"):
            _results.setdefault(_seq, []).append(_data)
            stat["frames"] += len(_t["idxs"])
            _sched.on_success()
            if _st == "ok":
                _tmo.observe(_el)          # 缓存命中不参与 EWMA（不反映端点真实速度）
            _mark_seq_done(_seq)
            return
        if _st == "dead4xx":
            with _dead_lock:
                _dead[0] = True
            return                          # 4xx 是能力拒绝：不压并发、不重试
        if _st == "timeout":
            _sched.on_fail()
            _idxs = list(_t["idxs"])
            # ① 多帧组：拆批重试（同一时间预算换更小的问法，绝不原样重发同一载荷）
            if len(_idxs) > 1 and int(_t["attempts"]) < 2:
                _half = (len(_idxs) + 1) // 2
                _cost_items = len(_t["plan"]["items"])
                for _part in (_idxs[:_half], _idxs[_half:]):
                    if _part:
                        _retry_child(_t, _part,
                                     cost=_AS.task_cost(sum(_pix(i) for i in _part),
                                                        _cost_items))
                stat["splits"] += 1
                _m = (f"[AI读图] {_seq}/{_ntask} 组 {len(_idxs)} 张图调用超时"
                      f"（{_t['timeout']}s）→ 拆成 2 批并发重试（不原样重发）")
                log.append(_m)
                print(_m)
                return
            # ② 单帧组：自动降档（0 原图 → 1600 → 1200），后续未提交批次同步跟随
            if _auto_deg and int(_t["attempts"]) < 2:
                _nt = _AS.next_tier(_tier_now[0])
                if _nt is not None:
                    _tier_now[0] = _nt
                    _retry_child(_t, _t["idxs"], tier=_nt)
                    stat["degraded"] += 1
                    _m = (f"[AI读图] {_seq}/{_ntask} 组单帧调用超时（{_t['timeout']}s）"
                          f" → 自动降档到 {_nt}px 重试（后续批次同步降档；"
                          f"vlm.read_auto_degrade=0 可关闭降档，强制原图）")
                    log.append(_m)
                    print(_m)
                    return
            _fail(_t, f"拆批/降档重试后仍超时（{_t['timeout']}s）")
            return
        if _st == "error":                  # 网络类非超时：给一次原批重试
            _sched.on_fail()
            if int(_t["attempts"]) < 1:
                _retry_child(_t, _t["idxs"])
                stat["retried"] += 1
                _m = (f"[AI读图] {_seq}/{_ntask} 组网络类失败"
                      f"（{type(_err).__name__}）→ 原批重试 1 次")
                log.append(_m)
                print(_m)
                return
            _fail(_t, f"{type(_err).__name__}: {str(_err)[:80]}")
            return
        if _st == "nonjson":                # 返回非 JSON 不重试：
            _fail(_t, str(_err)[:140] if _err else "返回非 JSON")
            return

    _t_read = time.time()
    with _cf.ThreadPoolExecutor(max_workers=max(1, _wmax),
                                thread_name_prefix="airead") as _pool:
        _inflight = {}
        while True:
            # 提交：窗口 = AIMD 当前上限；4xx 置位后不再提交（未提交的组不白传图）
            while len(_inflight) < _sched.limit and _unsent and not _dead[0]:
                _unsent.sort(key=_AS.lpt_key)             # 动态 LPT：重试子批优先，其余重者先发
                _t = _unsent.pop(0)
                _t["tier"] = _tier_now[0]                 # 提交时定格档位（在飞的不受影响）
                _t["timeout"] = _tmo.timeout_for()       # 提交时定格自适应超时
                print(_start_line(_t))
                # 提交必带上下文：池线程里的 print 要经 web_api 按 task_id 路由到前端
                _inflight[_pool.submit(_cv.copy_context().run, _run_task, _t)] = _t
            if not _inflight:
                break
            _done, _ = _cf.wait(list(_inflight), return_when=_cf.FIRST_COMPLETED)
            for _fut in _done:
                _t = _inflight.pop(_fut)
                try:
                    _r = _fut.result()
                except Exception as _be:                   # noqa: BLE001 —— worker 崩不拖垮整轮
                    _r = (_t, "error", None, _be, 0.0, 0.0)
                    _emsg = (f"[AI读图] {_t['seq']}/{_ntask} 执行器异常（跳过该组）："
                             f"{type(_be).__name__}: {str(_be)[:100]}")
                    log.append(_emsg)
                    print(_emsg)
                _handle(_r)
            if _dead[0] and not _dead_logged[0] and _unsent:
                _dead_logged[0] = True
                _emsg = (f"[AI读图] 判定该模型不支持图片（有组被 4xx 拒绝）→ "
                         f"跳过尚未提交的 {len(_unsent)} 组，不再重复上传图框。"
                         f"想要 AI 读图请换成具备视觉能力的多模态模型。")
                log.append(_emsg)
                print(_emsg)
    # ---------- 按任务序回填（与串行旧行为同一施加顺序）；多 chunk 先并集合并 ----------
    for _t in _tasks:
        _seq = _t["seq"]
        _ds = _results.get(_seq)
        if _ds:
            _apply_result(_seq, _t["plan"],
                          _ds[0] if len(_ds) == 1 else _AS.merge_results(_ds),
                          _sent_by_seq.get(_seq, 0.0))
        _mark_seq_done(_seq)          # 4xx 早退被跳过的组也要走完进度，否则进度条停在半路
    print(f"[AI读图] 本轮 {_ntask} 组识别耗时 {time.time() - _t_read:.1f}s"
          f"（初始并发 {_workers0} · AIMD 峰值 {_sched.peak} · {_tier_txt0}"
          f" · 自适应超时 {_tmo.timeout_for()}s · 缓存命中 {stat['cached']}"
          f" · 拆批 {stat['splits']} · 降档 {stat['degraded']} · 网络重试 {stat['retried']}）")
    log.append(f"[AI读图] 逐帧识别完成：读了 {stat['frames']}/{_n} 帧，"
               f"补规格 {stat['specs']} · 要求 {stat['requirements']} 条"
               f"（工序不在 AI 输出内，统一由规则库回填）"
               f"（单位 {stat.get('units',0)} · 换算 {stat.get('convs',0)} · 单价 {stat.get('prices',0)}）；"
               f"未匹配 {stat.get('nomatch', 0)}"
               + (f"；调度校验 error {stat.get('dispatch_errors', 0)}" if _dispatch else "")
               + (f"；缓存复用 {stat['cached']}" if stat["cached"] else "")
               + (f"；拆批重试 {stat['splits']} · 降档 {stat['degraded']}" if (stat["splits"] or stat["degraded"]) else ""))
    return stat

# -*- coding: utf-8 -*-
"""VLM 调度与 JSON 打捞（提示词、对话降级、缓存、语义抽取、文本表单赋域）

★ 2026-10-20 单体拆分（阶段三）：本模块自 backend/cad_parser.py 按职责拆出，
  正文原样搬迁（含注释），行为零变更；cad_parser.py 现为门面，按名 re-export。
"""

import json
import os
import re
import threading
import time

from backend.cad_dxf import (
    resolve_dxf,
)
from common import cancel_ctx as _cx      # 2026-10-21：语义层 VLM 调用可被取消
from common.vlm_prompt_bits import VISION_FIRST_RULE


# ★ 2026-11-16（用户口径「调用啥工具、调大模型的操作，都要前端可以看到」）：
#   本模块的过程信息原先只 print 到控制台，前端的解析日志面板收不到 ——
#   用户只能看到百分比在动，看不到「喂了几张图 / 调了哪个模型 / 耗时多少 / 降级重试」。
#   加线程级日志回调：调用方 set_log_sink(fn) 后，_emit 的消息同时进前端日志。
#   用 threading.local 而不是全局变量 —— 逐帧 VLM 是多线程并发，各产品各记各的。
_LOG_LOCAL = threading.local()


def set_log_sink(fn):
    """注册日志回调（None 取消）。回调只在该线程内生效。"""
    _LOG_LOCAL.fn = fn


def _emit(msg):
    """过程消息：同时写前端日志（若已注册回调）与控制台。"""
    try:
        _fn = getattr(_LOG_LOCAL, "fn", None)
        if _fn:
            _fn(str(msg))
    except Exception:                                     # noqa: BLE001
        pass                                              # 日志失败绝不影响解析
    print(msg)


# ③ AI 语义推理层：DeepSeek / 任意 OpenAI 兼容多模态 VLM
# ==========================================================================
# ★ 2026-10-31：载荷口径版本。轮廓/几何已移出 AI 载荷（用户口径「干扰项」），
#   必须让旧缓存失效 —— 否则同一张图会直接命中「带轮廓时代」的旧结果，
#   看起来像改动没生效。改动载荷/提示词口径时同步升这个值。
# ★ 2026-11-10：提示词新增「层级与 parent 契约」+ 输出证据约束 → 缓存键必须换版，
#   否则同一张图直接命中旧缓存、看起来像改动没生效。
# ★ 2026-11-17：schema 缺口回补（confidence/evidence 诚实条款此前没装配进任何提示词）
#   → 缓存键再换版，否则旧结果里 confidence 全是空/1.0，看不出修复。
_AI_PAYLOAD_VER = "2026-11-18-hd-annotations-manifest"
# ★ 2026-11-26：提示词版本单独进缓存 tag。改 AI_SYSTEM / AI_TASK(_VISION) 后，
#   不复用旧提示词产出的 AI 结果，否则「改了提示词但界面没变化」。
_AI_PROMPT_VER = "2026-11-26-vision-first-b"

# ==========================================================================
# ★ 2026-11-09：提示词全部磁盘化 —— 从 skills/system/references/*.md 读取
#   改提示词只改 md 文件，不改代码；mtime 缓存即时生效，无需重启。
# ==========================================================================
from business_logic import biz_skill_files as _skf

def _sys_prompt(name):
    # ★ 2026-11-26：skills/system 下部分提示词是「单行 + 字面 \n」写法，
    #   直接拼进 messages 会让模型看到反斜杠 n 而不是换行，弱化分节与优先级。
    #   这里统一还原为真实换行；文件本就多行的内容不受影响。
    _txt = _skf.read_skill_file('system', 'references/%s.md' % name) or ''
    return _txt.replace('\\n', '\n')

AI_SYSTEM         = _sys_prompt('ai_system')
_BOM_SCHEMA       = _sys_prompt('bom_schema')
_BOM_RULES        = _sys_prompt('bom_rules')
AI_TASK           = _sys_prompt('ai_task')
AI_TASK_VISION    = _sys_prompt('ai_task_vision')
AI_ENRICH_APPEND  = _sys_prompt('ai_enrich_append')


def _confirmed_knowledge_block():
    """已采纳的确认知识（skills/system/references/confirmed_knowledge.md）→ system 片段。

    ★ 2026-11-20（用户口径「缺口确认完后，需要进行用模型提炼知识沉淀到技能中」）：
      知识沉淀的**生效口**就这一处 —— 没在这里拼进 system，采纳了也不影响模型。
      文件开头是说明头（自我描述），真正的条目从第一个 `## ` 分节开始；
      只取正文：空文件 / 全是说明头 → 返回 ""，system 一个字符不加（缓存键不变）。
      每次调用按 mtime 读（biz_skill_files 缓存），采纳后下一次调用即生效，无需重启。
    """
    try:
        txt = _sys_prompt('confirmed_knowledge') or ''
    except Exception:                                        # noqa: BLE001
        return ''
    i = txt.find('\n## ')
    if i < 0:
        return ''
    return ("【已采纳的确认知识（人工逐条采纳，来自真实图纸的确认结果；"
            "与 bom_rules 硬规则冲突时以硬规则为准）】" + txt[i:]).strip()


def _schema_sections(text=None):
    """把 bom_schema.md 按【…】段首切段（段首行即该段身份）。"""
    blocks, cur = [], []
    for ln in str(text if text is not None else (_BOM_SCHEMA or "")).splitlines():
        if ln.startswith("【") and cur:
            blocks.append("\n".join(cur).strip())
            cur = [ln]
        else:
            cur.append(ln)
    if cur:
        blocks.append("\n".join(cur).strip())
    return [b for b in blocks if b]


def _task_with_schema(task):
    """把 schema 里**任务提示词尚未内联**的段落补到任务提示词尾部。

    ★ 2026-11-17（实测缺口）：提示词磁盘化后，`ai_task.md` / `ai_task_vision.md` 已内联
      输出对象 / 示例 / 层级契约 / 证据约束，但 bom_schema.md 的
      【confidence / evidence 必须诚实】那一段**没有任何装配点** ——
      而「低置信行单独送人工复核」全靠模型诚实给 confidence，
      这段不发出去等于复核环节失效（旧结果 confidence 全空/全 1.0 即此法）。
      按段首行去重补入：已内联的段落不重复发，schema 以后新增段落也自动带上。
    """
    _t = str(task or "")
    _extra = [b for b in _schema_sections() if b.splitlines()[0] not in _t]
    if not _extra:
        return _t
    _tail = "只返回 JSON 数组。"
    # 收尾契约必须留在最后一行（模型按「最后一句」定输出形态），补段插在它前面
    if _t.rstrip().endswith(_tail):
        _body = _t.rstrip()[:-len(_tail)].rstrip()
        return _body + "\n\n" + "\n\n".join(_extra) + "\n\n" + _tail
    return (_t.rstrip() + "\n\n" + "\n\n".join(_extra) + "\n\n" + _tail)


def _vlm_chat(cfg, messages, timeout=600, max_tokens=32768, retries=3, retry_delay=2.0,
              temperature=None, deadline=None):
    """调用 OpenAI 兼容 /chat/completions（百炼 / DeepSeek / 本地 vLLM 均适用）。

    ★ 2026-10-15（B2 通用区去重）：**实现已抽入 [common/vlm_client.py] chat**，
      本函数仅作「薄包装」委托 —— 参数、返回值、超时/重试/关思考等行为**完全不变**
      （关 thinking、指数退避重试、4xx 直接抛出的原始设计与实测记录见该模块 docstring）。
      temperature：显式温度，None 时取 cfg['temperature']，缺省 0.0。

    ★ 2026-11-09（算法体检 D2）：新增 deadline（time.time() 绝对时间戳）。
      逐帧 VLM 的单帧预算由此硬性保证 —— 交给 common.vlm_client.chat 后，
      每次 socket timeout 被切成「不超过剩余预算」，且看门线程到点即置 abort，
      从而不会出现「上层已放弃、后台请求仍在跑」的僵尸（旧口径单帧最坏 840s）。
      整图合并路径不传 → 行为与旧版完全一致。
    """
    from common.vlm_client import chat as _impl
    return _impl(cfg, messages, timeout, max_tokens, retries, retry_delay, temperature,
                 cancel_event=_cx.current_cancel_event(), deadline=deadline)


def _salvage_truncated_array(s):
    """抢救被截断的 JSON 数组：截到最后一个完整对象 + 补 ]。

    模型输出长 BOM 时很容易撞上 max_tokens —— 数组最后一个对象写了一半就停，
    json.loads 直接失败 → 整份结果全丢（44 行 → 0 行）。这里退而求其次：
    丢掉最后那半行，把前面完整的行保下来。
    """
    s = str(s or "").strip()
    if not s.startswith("["):
        return None
    idx = s.rfind("}")
    if idx <= 0:
        return None
    try:
        d = json.loads(s[:idx + 1] + "]")
    except Exception:
        return None
    return d if isinstance(d, list) and d else None


def _img_part(path, max_side=None, max_pixels=None):
    """局部截图 → base64 data url（多模态输入）。

    ★ 2026-10-15（B2 通用区去重）：实现已抽入 common/image_utils.image_part，
      本函数仅作「薄包装」委托；仍按扩展名猜 mime、猜不出回退 image/png（行为不变）。

    ★ 2026-10-16：新增 max_side —— 给值时先按最长边降采样再编码（见
      image_utils.shrink_for_vlm_side）。喂 VLM 前必须给，否则万级像素的图框
      PNG 会让模型预填充几分钟（实测 32 张 → 22MB → 726s）。

    ★ 2026-10-26：新增 max_pixels —— 单图总像素硬上限（内存级降采样，不落盘）。
      治「默认模型切 doubao-seed（单图 3600 万 px 上限）后 8000 万 px 图框直接
      HTTP 400 → 纯文本兜底 0 部件」。None=用 image_utils.DEFAULT_MAX_PIXELS，
      0=显式不设限（原图直传），与 ai_img_max_side 同语义。"""
    from common.image_utils import image_part as _impl
    if max_pixels is None:
        from common.image_utils import DEFAULT_MAX_PIXELS as _DP
        max_pixels = _DP
    return _impl(path, max_side=max_side, max_pixels=max_pixels)


# ---- 2026-10-16 提速：AI 喂图的规模上限（可用 vlm 配置同名键覆盖）----
#   ★ 2026-10-19（用户口径「降解析 1600 给 AI 不合理」，与 2026-10-18「不用降样直接
#   给 AI」同源）：语义层喂图默认**原图直传**（0=不降采样，与 AI 读图
#   _AI_READ_DEFAULT_TIER=0 同口径）。旧默认 1600px 是「32 张原图 726s」事故的
#   止血阀 —— 但那次考验的是 32 张 × 最长 10637px 的极端图；常规图纸 5~8 张
#   4000px 级图框，1600px 会把明细栏小字压糊，读图质量才是第一优先级。
#   防爆炸改由两层兜底：①张数上限 AI_IMG_MAX_COUNT；②喂图处的「总像素防御阀」
#   （超 1 亿 px 自动退 2400px 档并留日志）。真要限：vlm 配置键 ai_img_max_side
#   显式给值（0 也是显式值 = 原图直传，不能被 or 吞掉）。
AI_IMG_MAX_SIDE = 0


#   ★ 2026-11-19：默认 0 = **不设张数上限（保留全部视图）**。
#     逐帧链路每产品只送 1 张图，上限对它没意义；语义链路一旦「限图」就会命中
#     ~2057 行「配置的图片张数上限会遗漏 N 张图，停止不完整读图」——整次读图直接判失败，
#     比慢更糟（漏一张图 → BOM 缺项）。防爆交给像素预算/拆批与 2400 万像素防御阀；
#     真要限图必须显式配 ai_img_max_count，并在审计里标 complete=false。
AI_IMG_MAX_COUNT = 0


#   两轮调用的超时：第①轮给足（图多），第②轮已降级（图少或纯文本）给短一点。
#   ★ 2026-10-26：150/110 是按百炼 qwen 的节奏调的；实测默认模型切 doubao-seed
#   （ark，生成完整 BOM JSON 明显更慢）后两轮全超时 → 纯文本兜底 0 部件。
#   放宽到 360/240，并可用 vlm 配置键 ai_timeout_main / ai_timeout_degrade 覆盖。
AI_TIMEOUT_MAIN = 360
AI_TIMEOUT_DEGRADE = 240


def _loads_loose(s):
    """宽松 json.loads：先严格试；失败则去掉 `]`/`}` 前的尾随逗号再试。

    模型极高频的小动作就是多写一个逗号（[...,] / {...,}）——严格模式直接拒，
    而这数据其实是好的，扔掉整份结果太冤。返回 (list|dict) 或 None。

    ★ 2026-10-20 去重（通用区）：正文已迁到 common/json_utils.loads_loose，
      本函数仅作「薄包装」委托；入口的 str() 兜底原样保留（行为不变）。
    """
    from common.json_utils import loads_loose as _impl
    return _impl(str(s or ""))


def _salvage_json_any(s):
    """抢救被截断的 JSON（**数组或对象**都救）：截到最后一个完整结构再补闭锁。

    旧 `_salvage_truncated_array` 只救裸数组（要求 startswith "["）——而 BOM 主路径
    的返回是 {"components":[...]}，被 max_tokens 截断时旧口径直接判死 → 0 部件。
    对象截断形如 {"components": [{...}, {...  → 截到最后那个 } 再补 ]}。
    """
    s = str(s or "").strip()
    if not s or s[0] not in "[{":
        return None
    _cands = []
    for _ch in ("}", "]"):
        _i = s.rfind(_ch)
        if _i > 0:
            _head = s[:_i + 1]
            # 数组补 ]；对象先补 ]}（components 数组开着）再补 }（嵌套对象开着）
            _cands.append(_head + ("]" if s[0] == "[" else "]}"))
            _cands.append(_head + ("]" if s[0] == "[" else "}"))
    _t = s.rstrip().rstrip(",")
    if _t and _t != s and _t[0] in "[{":
        _cands.append(_t + ("]" if _t[0] == "[" else "}"))
    for _c in _cands:
        _d = _loads_loose(_c)
        if _d is not None:
            return _d
    return None


def _is_empty_json_answer(txt):
    """模型是否只回了一个空容器（[] / {}）。

    ★ 2026-10-31：BOM 硬规则 9 明确允许「已全覆盖 → 返回空数组 []（返回空正确，
      不是失败）」。但 loads_loose 对空容器恒返回 None → 旧口径把这种**合法答案**
      报成「AI 未返回可解析的 JSON」，日志分不清「模型判空」还是「模型坏了」。
      实测（B12217 无轮廓 A/B）：模型 6 次里 4 次只回 `[]`，全被记成解析失败。
    """
    t = re.sub(r"^```[a-zA-Z0-9_+-]*\s*", "", str(txt or "").strip())
    t = re.sub(r"\s*```$", "", t).strip()
    return t in ("[]", "{}")


def _extract_json_region(txt):
    r"""从模型输出里**稳健**提取 JSON：围栏 / 解释文字 / 尾随逗号 / 截断全兼容。

    旧口径是贪婪正则 r"(\{[\s\S]*\}|\[[\s\S]*\])"：从第一个 { 匹配到**最后一个** }，
    模型在 JSON 前后写的说明文字里只要含一个 } 或 ] 就连带吞入 → json.loads 必失败
    （「AI 未返回 JSON / JSON 解析失败」高发，直接 0 部件）。四级提取：
      ① 剥 Markdown 围栏（```json … ```）后整串直试；
      ② 括号**配平**扫描（尊重字符串与转义）收集全部顶层区域，逐个试解析；
      ③ 截断抢救（_salvage_json_any，数组/对象都救）；
      ④ 贪婪正则兜底（旧行为，保底不回归）。
    返回 (data, how)；失败 (None, "")。
    """
    s = str(txt or "").strip()
    if not s:
        return None, ""
    # ① 剥围栏：行首 ``` / ```json 与行尾 ```
    s = re.sub(r"^```[a-zA-Z0-9_+-]*\s*", "", s)
    s = re.sub(r"\s*```\s*$", "", s).strip()
    if not s:
        return None, ""
    try:
        _d = _loads_loose(s)
        if _d is not None:
            return _d, "whole"
    except Exception:
        pass
    # ② 配平扫描：只统计**字符串外**的括号，拿到全部顶层完整区域
    _regions, _depth, _start, _in_str, _esc = [], 0, -1, False, False
    for _i, _ch in enumerate(s):
        if _in_str:
            if _esc:
                _esc = False
            elif _ch == "\\":
                _esc = True
            elif _ch == '"':
                _in_str = False
            continue
        if _ch == '"':
            _in_str = True
        elif _ch in "{[":
            if _depth == 0:
                _start = _i
            _depth += 1
        elif _ch in "}]" and _depth > 0:
            _depth -= 1
            if _depth == 0 and _start >= 0:
                _regions.append(s[_start:_i + 1])
                _start = -1
    for _r in _regions[:6]:                       # 前 6 个区域够了，防病态长文
        _d = _loads_loose(_r)
        if _d is not None:
            return _d, "balanced"
    # ③ 截断抢救：配平没闭合（输出被 max_tokens 砍了）→ 截到最后完整结构补闭锁
    for _r in (_regions[:1] or [s]):
        _d = _salvage_json_any(_r)
        if _d is not None:
            return _d, "salvaged"
    # ④ 贪婪正则兜底（与旧行为一致，保底不回归）
    _m = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", s)
    if _m:
        _d = _loads_loose(_m.group(0))
        if _d is not None:
            return _d, "greedy"
        _d = _salvage_json_any(_m.group(0))
        if _d is not None:
            return _d, "salvaged"
    return None, ""


def _repair_json_round(cfg, raw_txt, max_tokens=8192):
    """模型输出不是合法 JSON 时的「修复轮」：把它自己写的内容回喂，只许整理格式。

    为什么不原样重发全图：BOM 数据大概率已经在那段文本里了（围栏/解释/尾随逗号/
    截断只是格式病），整理一遍就行 —— 纯文本不带图，一次调用几秒，比重发 8 张图
    （实测 90s+）便宜一个数量级。硬规则：数据原样，禁止增删改。
    """
    _task = ("下面这段内容本应是一份 JSON（图纸 BOM 提取结果），但格式坏了"
             "（可能带 Markdown 围栏、解释文字、尾随逗号，或被截断）。"
             "请只做整理：保持数据原样，输出合法 JSON —— 优先 "
             "{\"components\":[...]}，其次裸数组 [...]。"
             "不要添加、删除、修改任何条目；结尾不完整的那条直接丢掉。"
             "只输出 JSON，不要任何解释。\n\n待整理内容：\n"
             + str(raw_txt or "")[:12000])
    _res = _vlm_chat(cfg, [{"role": "system",
                            "content": "你是 JSON 修复器。只输出合法 JSON。"},
                           {"role": "user", "content": _task}],
                     timeout=AI_TIMEOUT_DEGRADE, max_tokens=max_tokens, retries=1)
    _txt = ""
    try:
        _txt = (_res.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    except Exception:
        _txt = ""
    return _extract_json_region(_txt)


def _select_images_for_ai(imgs, limit):
    """按图幅面积降序挑 Top-N 张喂模型。返回 (选中列表, 被剔张数)。

    为什么按面积排：大图框 = 总装图 / 主视图 / 带明细表的那张，信息密度最高；
    小图框多半是局部放大、剖面、会签栏。限量时先保大的，掉的是局部细节，
    而 BOM 主干（件号/名称/数量/材料）都在大图框上。

    只读图片头拿尺寸（不解码像素），32 张耗时可忽略。失败一律「保留原序」
    —— 宁可顺序不优也不能丢图。
    """
    imgs = [str(p or "") for p in (imgs or []) if p]
    if not limit or len(imgs) <= int(limit):
        return imgs, 0
    scored = []
    for i, p in enumerate(imgs):
        area = 0
        try:
            from PIL import Image
            with Image.open(p) as im:
                w, h = im.size
                area = w * h
        except Exception:                                # noqa: BLE001
            area = 0
        scored.append((area, i, p))
    # 面积降序；读不到尺寸的（area=0）排最后，但仍保留（可能就是有效图）
    scored.sort(key=lambda t: (-t[0], t[1]))
    picked = [p for _, _, p in scored[:int(limit)]]
    return picked, len(imgs) - len(picked)


def _dedup_images_by_hash(imgs, log_tag="[cad·AI]"):
    """按**图片内容**去重（算法体检 D6）。返回 (去重后列表, 去掉张数)。

    ★ 2026-11-09（D6 · 重复帧白烧 token）：
      逐帧 VLM 的 images 来自「按图框渲染」，而真实图纸里**同内容帧很常见**：
        · 一个产品的立面/侧立面被切成两个几乎一样的图框；
        · 图纸里同一张详图被复用两次（复制粘贴的块）；
        · 渲染时同一图框因并入关系被取到两次。
      这些图 **字节级相同**（同一份 PNG），喂进模型等于把同一张图编码两遍
      —— 视觉 token 直接翻倍，既慢又可能把模型绕晕（同一部件被数两次）。
      去重判据用**文件内容 sha1**（不是文件名/尺寸）：文件名可能因重渲而变，
      只有内容全同才敢合并。图片通常 0.3~1.2MB，sha1 开销可忽略。
    读文件失败/空文件 → 原样保留（绝不因为去重把图丢了）。
    """
    import hashlib
    out, seen, dropped = [], set(), 0
    for _p in (imgs or []):
        _p = str(_p or "")
        if not _p:
            continue
        _h = ""
        try:
            with open(_p, "rb") as _fh:
                _raw = _fh.read()
            if _raw:
                _h = hashlib.sha1(_raw).hexdigest()
        except Exception:                                    # noqa: BLE001
            _h = ""
        if _h and _h in seen:
            dropped += 1
            continue
        if _h:
            seen.add(_h)
        out.append(_p)
    if dropped:
        print("%s 重复图去重：%d 张 → %d 张（同内容帧不再重复喂模型）"
              % (log_tag, len(imgs), len(out)))
    return out, dropped


def _first_content(res):
    """取 choices[0].message.content（空串兜底，绝不抛）。"""
    try:
        return str((res.get("choices") or [{}])[0].get("message", {}).get("content") or "")
    except Exception:                                        # noqa: BLE001
        return ""


def _first_finish(res):
    """取 finish_reason（length = 输出被 max_tokens/思考过程吃光）。"""
    try:
        return str((res.get("choices") or [{}])[0].get("finish_reason") or "")
    except Exception:                                        # noqa: BLE001
        return ""


def _vlm_call_checked(cfg, msgs, timeout, tag, deadline=None):
    """调一次 VLM，并把「HTTP 200 但其实没返回内容」当场判失败。

    ★ 2026-10-29（用户实报「每张图都失败、日志只说 HTTP 400」后的同类坑）：
      有些端点（尤其开思考的模型）会 200 返回 `content=""` + `finish_reason="length"`
      —— 内容全在 reasoning_content 里。旧口径会把它当成功往下走 → JSON 解析不到 →
      「AI 返回结构异常 / 0 部件」，日志完全看不出是**输出被思考吃光**。
      这里直接抛 RuntimeError，让降级链和最终 reason 都能说清原因。

    ★ 2026-11-09（D2）：deadline 透传给 common.vlm_client.chat，把单帧总预算
      压在「剩余帧预算」以内（见 _ai_chat_with_degrade 的预算切分）。
    """
    res = _vlm_chat(cfg, msgs, timeout=timeout, retries=1, deadline=deadline)
    _txt = _first_content(res)
    if not _txt.strip():
        _fin = _first_finish(res)
        _err = ""
        try:
            _err = str((res or {}).get("error") or "")[:200]
        except Exception:                                    # noqa: BLE001
            _err = ""
        raise RuntimeError(
            "%s 返回空内容（finish_reason=%s%s）；若是 length，说明输出被思考过程/长度上限"
            "吃光 —— 请在配置里关闭思考或调大 max_tokens"
            % (tag, _fin or "?", ("，服务端：%s" % _err) if _err else ""))
    return res


def _shrink_img_parts(parts, budget_px=4_000_000):
    """把 data-url 图片 parts 在内存里缩到 budget_px 以内（PNG 无损编码）。

    ★ 2026-10-29：降级第②轮原来只是「少给几张图」——只有 1 张图时等于没降级
      （实测逐帧 VLM 就是 1 张/次，第②轮和第①轮一模一样）。现在同时压像素：
      「图太大导致 400 / 预填充太慢」这类失败，第②轮才真的换了变量。
      纯计算、失败原样返回，绝不影响调用。
    """
    import base64
    import io

    out = []
    for c in (parts or []):
        try:
            _u = ((c or {}).get("image_url") or {}).get("url") or ""
            if not isinstance(_u, str) or not _u.startswith("data:image/") or "," not in _u:
                out.append(c)
                continue
            _head, _b64 = _u.split(",", 1)
            _raw = base64.b64decode(_b64)
            from PIL import Image
            with Image.open(io.BytesIO(_raw)) as im:
                w, h = im.size
                if w * h <= int(budget_px):
                    out.append(c)
                    continue
                k = (float(budget_px) / float(w * h)) ** 0.5
                im2 = im.convert("RGB").resize(
                    (max(1, int(w * k)), max(1, int(h * k))), Image.LANCZOS)
            _buf = io.BytesIO()
            im2.save(_buf, "PNG")
            out.append({"type": "image_url", "image_url": {
                "detail": "high", "url": "data:image/png;base64,"
                       + base64.b64encode(_buf.getvalue()).decode()}})
        except Exception:                                    # noqa: BLE001
            out.append(c)
    return out


def _ai_chat_with_degrade(cfg, content, deadline=None, cache_prefix=False):
    """视觉请求重试保留全部视图，只缩小内存传输副本，使用无损 PNG。

    视觉请求两轮都失败时显式报错；只有原本无图的任务才能继续纯文本重试。
    deadline 限定整个调用的绝对预算，cache_prefix 保留逐产品共享文本前缀。
    """
    _sys_msg = {"role": "system", "content": AI_SYSTEM}
    # ★ 2026-11-17（用户口径「有些规则我要自己定义和添加」）：
    #   把「解析规则」页里用户勾了「并入解析提示词」的自定义规则拼进 system。
    #   一条都没勾 → prompt_block() 返回空串 → 这里一个字符都不加（零影响、缓存键不变）。
    #   读取走 biz_rule_store 的进程内缓存（保存即 rules_gen()+1 清缓存），不构成热点开销。
    try:
        from backend import rule_custom as _rcust
        _cust = _rcust.prompt_block()
    except Exception:                                        # noqa: BLE001
        _cust = ""
        _emit("[cad·AI] 自定义规则读取失败，本次按无自定义规则执行")
    if _cust:
        _sys_msg["content"] = AI_SYSTEM + "\n" + _cust
        _emit("[cad·AI] 已并入用户自定义规则 %d 字符" % len(_cust))
    # ★ 2026-11-20（知识沉淀生效口）：已采纳的确认知识拼进 system。
    #   用当前 content 追加（不是裸 AI_SYSTEM）——否则刚并入的自定义规则会被覆盖。
    #   文件里一条采纳条目都没有 → 空串 → 零影响、缓存键不变。
    _kn = _confirmed_knowledge_block()
    if _kn:
        _sys_msg["content"] = _sys_msg["content"] + "\n\n" + _kn
        _emit("[cad·AI] 已并入已采纳的确认知识 %d 字符" % len(_kn))
    _user_parts = list(content or [])
    _prefix_used = False
    if cache_prefix and _user_parts:
        _p0 = _user_parts[0]
        try:
            _ptxt = str((_p0 or {}).get("text") or "")
        except Exception:                                    # noqa: BLE001
            _ptxt = ""
        # 阈值 1024 字符：太短的文本挪过去反而增加一次消息解析，收益为负
        if (_p0 or {}).get("type") == "text" and len(_ptxt) >= 1024:
            # 用当前 content 拼（不是裸 AI_SYSTEM）——否则上面刚并入的自定义规则会被覆盖丢失
            _sys_msg["content"] = _sys_msg["content"] + "\n\n" + _ptxt
            _user_parts = _user_parts[1:]
            _prefix_used = True
            _emit("[cad·AI] 前缀缓存：共享载荷 %d 字符下沉至 system（逐帧同前缀，"
                  "prefill 可命中）" % len(_ptxt))
    msgs = [_sys_msg, {"role": "user", "content": _user_parts}]
    # ★ 2026-10-26：超时可按 vlm 配置键覆盖（doubao 等慢模型不用改代码就能再放宽）
    try:
        _t_main = int(cfg.get("ai_timeout_main") or AI_TIMEOUT_MAIN)
        _t_deg = int(cfg.get("ai_timeout_degrade") or AI_TIMEOUT_DEGRADE)
    except (TypeError, ValueError):
        _t_main, _t_deg = AI_TIMEOUT_MAIN, AI_TIMEOUT_DEGRADE

    def _left():
        """剩余帧预算（秒）。None = 不限。"""
        return None if deadline is None else float(deadline) - time.time()

    def _enough(_need):
        """剩余预算够不够跑一轮 _need 秒（留 2s 收尾余量）。"""
        _l = _left()
        return _l is None or _l > 2.0 + min(2.0, _need * 0.05)

    def _invoke(config, messages, *args, **kwargs):
        result = _vlm_call_checked(config, messages, *args, **kwargs)
        from common.image_utils import image_part_manifest
        actual = [image_part_manifest(p) for m in messages
                  for p in (m.get("content") if isinstance(m.get("content"), list) else [])
                  if p.get("type") == "image_url"]
        if isinstance(result, dict):
            result = dict(result)
            result["_transmission_audit"] = {"sent": len(actual), "images": actual}
        return result

    try:
        return _invoke(cfg, msgs, _t_main, "第①轮", deadline=deadline)
    except InterruptedError:
        raise                                            # 2026-10-21：取消不降级重试
    except Exception as e1:                              # noqa: BLE001
        # 2026-10-29：错误信息带上服务端原话（HTTP 400 的响应体现在会带出来，
        # 见 common/vlm_client._http_error_detail），否则「每张都 400」无从排查。
        _emit("[cad·AI] 第①轮失败（%s: %s）→ 降级重试" %
              (type(e1).__name__, str(e1)[:300]))
    # ★ 2026-11-09（D2）：预算已耗尽就别再起降级轮 —— 旧口径会让降级轮把总耗时
    #   顶到 840s（上层已判超时、这里还在发请求）。直接抛上一轮的错。
    if not _enough(_t_deg):
        raise TimeoutError("AI 调用超出本帧总预算（剩余 %.0fs，放弃降级轮）"
                           % max(0.0, _left() or 0.0))
    # —— 第②轮：保留全部图片 + 在内存里把图压到 400 万像素内 ——
    # ★ 2026-11-09（D5）：拆分对象是 `_user_parts`（已剔掉下沉到 system 的前缀），
    #   否则第②轮会把共享载荷再粘回 user 消息里 → 前功尽弃且重复 token。
    _img_parts = [c for c in _user_parts if c.get("type") == "image_url"]
    _txt_parts = [c for c in _user_parts if c.get("type") != "image_url"]
    if _img_parts:
        _keep = _img_parts
        # ★ 2026-10-29：图片太小/太大都要有个「真降级」。只有 1 张图时旧口径
        #   「图 1 → 1 张」等于原样重发；现在同时压像素（治图太大 400 / 预填充慢）。
        _keep2 = _shrink_img_parts(_keep)
        _emit("[cad·AI] 降级：图 %d → %d 张%s" % (
            len(_img_parts), len(_keep2),
            "（像素压到 ≤400 万/张）" if _keep2 != _keep else ""))
        _it = iter(_keep2)
        _degraded_parts = [next(_it) if c.get("type") == "image_url" else c
                           for c in _user_parts]
        from common.image_utils import image_part_manifest
        # 重试图像变小后，紧邻图片的身份说明和像素坐标必须同步更新。
        # 否则模型收到的宽高/哈希及 cadToPixel 仍属于第一轮大图。
        for _i, _part in enumerate(_degraded_parts):
            if _part.get("type") != "image_url" or _i == 0:
                continue
            _label = _degraded_parts[_i - 1]
            _prefix = "图像身份（只用于归属核对）："
            _text = _label.get("text", "")
            if _label.get("type") != "text" or not _text.startswith(_prefix):
                continue
            _entry = json.loads(_text[len(_prefix):])
            _actual = image_part_manifest(_part, _entry.get("file", ""))
            _kx = _actual["width"] / _entry["width"]
            _ky = _actual["height"] / _entry["height"]
            if _entry.get("cadToPixel"):
                _a, _b, _c, _d, _tx, _ty = _entry["cadToPixel"]
                _entry["cadToPixel"] = [_a*_kx, _b*_ky, _c*_kx, _d*_ky, _tx*_kx, _ty*_ky]
            _entry.update(_actual)
            _degraded_parts[_i - 1] = {"type": "text", "text": _prefix +
                json.dumps(_entry, ensure_ascii=False)}
        _degraded_parts.append({"type": "text", "text": "本轮实际传输图像清单：" +
            json.dumps([image_part_manifest(p) for p in _keep2], ensure_ascii=False)})
        _degraded_parts.append({"type": "text", "text":
            "本轮图像已降低像素密度；细小标注读不清时请留空并标记待复核，禁止猜测。"})
        try:
            return _invoke(
                cfg, [msgs[0], {"role": "user", "content": _degraded_parts}],
                _t_deg, "第②轮", deadline=deadline)
        except InterruptedError:
            raise                                        # 2026-10-21：取消不进入纯文本兜底
        except Exception as e2:                          # noqa: BLE001
            raise RuntimeError("图像两轮调用均失败，停止视觉提取，不能把无图结果视为完整 BOM") from e2
    if not _enough(_t_deg):
        raise TimeoutError("AI 调用超出本帧总预算（剩余 %.0fs，跳过纯文本兜底）"
                           % max(0.0, _left() or 0.0))
    # —— 第③轮：纯文本（无图），保底不空手而归 ——
    return _invoke(cfg, [msgs[0], {"role": "user", "content": _txt_parts}],
                             _t_deg, "纯文本兜底", deadline=deadline)


# 标题栏/图签固定字样：不是构件名，喂给模型只会让它把「ZINUS」「S.H.Jang」当部件名
_TITLE_BLOCK_NOISE = (
    "drawing", "approved", "checked", "date", "scale", "sht", "client", "title",
    "rev", "no.", "dwg", "by", "page", "sheet", "model", "item", "qty", "remark",
    "zinus", "jang", "ass`y", "assy", "ass'y", "규격", "품번", "품명", "비고",
    "재질", "수량", "비    고", "제조", "도면", "scale:", "date:",
    # ⚠ 别把方向词/视图词加进来：UPPER 1、LEG 1、BRACKET 是真实构件名，
    # 加进去会把图纸里唯一的构件名线索过滤掉（图纸上确实写着 UPPER 1 / LEG 1）
)

# 「短代号碎片」过滤的**白名单**：长度 ≤3 但确有其义的缩写。
#   为什么需要：_clean 会丢掉「B1/C1/N1/A1」这类明细表行标签（它们是纯噪声），
#   但同一判据会误杀 PE（聚乙烯）、ABS（塑料）、MDF（中纤板）、PVC 这些**真材质词**，
#   以及 304/316（不锈钢牌号）—— 那是材质判定的关键线索，绝不能丢。
_SHORT_TEXT_KEEP = {
    "PE", "PP", "ABS", "PVC", "MDF", "HPL", "PU", "UV", "PS", "PC",   # 材料缩写
    "304", "316", "201", "430", "6061", "6063",                      # 不锈钢/铝牌号
    "BR", "SC", "SS", "AL", "MS",                                     # 材质/工艺简写
}

# 「图纸明确写出的部件规格串」判据 —— 用于 texts 配额**优先占位**。
#
# ★ 2026-10-21：texts 原来按「文件顺序取前 120 条」，实测这是**线索丢失的真因**：
#     Module Sofa-Seat 21 条规格串只有 3 条进得了名额（18 条排在 120 之后被砍）；
#     KAI 53 条只进 9 条（44 条被砍）。被砍的恰是 `□20*40*0.78t*888`、`25*35*2.5t`、
#     `706*229.5*3.0t` 这种**下游算价直接依赖的规格**。

#    而留在名额里的大多是标题栏碎片 / 视图片名 —— 信息密度天壤之别。
#   现口径：先按此判据把规格串全部挑出（不受顺序影响），剩余名额才按原顺序补普通文字。
_SPEC_TEXT_RE = re.compile(
    r"(\d+(?:\.\d+)?\s*[*×xX]\s*\d+(?:\.\d+)?"      # 25*12.5 / 84×64.3 / 20*40
    r"|\d+(?:\.\d+)?\s*[tT]\b"                       # 3.0t / 0.9T / 2.0t 单独厚度
    r"|\d+\s*[lL]\b"                                 # 2709L / 660L 长度
    r"|%%[cC]\d+|Ø\d+|φ\d+|Φ\d+"                     # Ø50 / %%C19 直径
    r"|[□▭■])"                                       # □20*40 方管前缀
)


# 零语义图层名：CAD 默认图层与 AutoLISP/审计噪声。
#   实测 KAI 图 40 个图层里 `0/1/3/4/5/Defpoints/HIDDEN/CENTER/$AUDIT_BAD_LAYER1`
#   这类占掉 1/3 名额，而它们对「这属于五金还是软包」毫无提示价值。
#   ⚠ 只白名单化**确定无义**的名字（纯数字、AutoCAD 固定名、$AUDIT 前缀），
#     绝不做「猜哪个图层有用」的推断 —— `6文字层`/`粗实线`/`BOM`/`1轮廓实线层`
#     这类中文明细必须留下（它们确实提示结构范畴）。
_LAYER_NOISE = {
    "0", "defpoints", "hidden", "center", "cent er", "centre", "hidd en",
    "visible outline", "etc.", "etc.01", "thin", "text",
}


def _clean_layers(layers, limit=40):
    """喂给模型的图层清单：剔掉零语义图层（纯数字层 / CAD 固定层 / 审计残留层）。

    ★ 2026-10-21：实测 6 份图纸 layers 一律顶到 40 条（354~462 字符），
    但其中纯数字层（0/1/2/3/4/5）、Defpoints、HIDDEN、CENTER、
    `$AUDIT_BAD_LAYER1` 等既不是结构信息也不含材质线索 —— 模型看了也没法用。
    剔掉后名额让给 `BOM`/`新钣金U`/`粗实线`/`6文字层` 这些真带语义的层。
    """
    out, seen = [], set()
    for L in layers or []:
        s = str(L or "").strip()
        if not s:
            continue
        low = s.lower()
        if low in _LAYER_NOISE:
            continue
        if re.fullmatch(r"[\d\.\s]+", s):        # 纯数字层名（0/1/3.1…）
            continue
        if low.startswith("$audit") or low.startswith("*"):
            continue
        if s in seen:
            continue
        seen.add(s)
        out.append(s)
        if len(out) >= limit:
            break
    return out


# —— 2026-10-26：原内联在 _ai_semantic_impl 的两个过滤函数抽为模块级，
#    供 backend/llm_payload.py 的「LLM 友好格式」转换器复用，避免两份一模一样的
#    过滤逻辑日后漂移（本项目已踩过「改 A 漏 B」的坑）。行为逐字一致。
def _clean_texts(seq, limit):
    """过滤 + **规格串优先占名额**（与 _ai_semantic_impl 原内联逻辑一致）。

    旧版按文件顺序填满 limit 就 break —— 实测这是线索丢失的真因：
    Module 21 条规格串只进 3 条、KAI 53 条只进 9 条，被砍的全是
    `□20*40*0.78t*888` / `25*35*2.5t` / `706*229.5*3.0t` 这类算价硬依据。
    现口径：先整段过滤去噪，再把通过的行分成「含规格串」与「普通文字」两池，
    规格池优先入队、普通池补满，同为规格串保序。**不增加 limit，只改谁进来**。
    """
    kept = []
    for t in seq or []:
        s = str(t.get("text") or "").strip()
        if len(s) < 2 or not any(ch.isalnum() for ch in s):
            continue
        low = s.lower()
        if not re.search(r"[^\d\s\.\-]", s) and s.upper() not in _SHORT_TEXT_KEEP:
            continue
        if "http://" in low or "https://" in low or "www." in low:
            continue
        if len(s) <= 3 and re.fullmatch(r"[A-Za-z0-9.]+", s) \
                and s.upper() not in _SHORT_TEXT_KEEP:
            continue
        if any(k in low for k in _TITLE_BLOCK_NOISE) and len(s) <= 24:
            continue
        kept.append(s)
    seen, specs, plain = set(), [], []
    for s in kept:
        if s in seen:
            continue
        seen.add(s)
        (specs if _SPEC_TEXT_RE.search(s) else plain).append(s)
    return (specs + plain)[:limit]


def _format_dimension_chain(seq, limit=60):
    """把带真实数值的尺寸标注整理成「尺寸链」喂给模型（与 _ai_semantic_impl 原内联一致）。

    输出形如 "828,570,250,1440" 的紧凑串，并按出现次数标注重复件线索。
    ⚠ 不能用 _clean_texts 处理 dims：会把纯数字尺寸值全滤掉，模型只能凭像素猜。
    """
    vals, order = [], {}
    for d in seq or []:
        v = d.get("value")
        if v is None:
            continue
        try:
            v = round(float(v), 3)
        except Exception:
            continue
        if int(v) == v:
            v = int(v)
        if v not in order:
            order[v] = 0
            vals.append(v)
        order[v] += 1
    if not vals:
        return None
    uniq = sorted(set(vals), reverse=True)[:limit]
    return ", ".join(("%g×%d" % (v, order[v])) if order[v] > 1 else "%g" % v
                     for v in uniq)


def _format_chain_groups(dim_chains, limit=8, max_vals=10):
    """把尺寸链重建结果（cad_dim_chain）整理成「共线链分组」喂给模型。

    与 `_format_dimension_chain`（扁平值串）的分工 —— 两者回答的不是同一个问题：
      · dimensions_mm      ：图上有这些数值（模型不知道哪几个属于同一段）
      · dimension_chain_groups：这些数值共线成一条标注线、跨度多少、闭合差多少
                              （模型据此判断哪几个数构成一件板/一段墙的轮廓，
                                而不是把不相干的数值拼在一起）

    实测动机：亚振图 1085 个标注里，不带链时模型只能看到一串扁平数字；
    带上链后「16 段 / 跨度 2701.7 / 闭合」这种结构能直接支持「这是一段完整柜宽」的判断。

    ⚠ 与 dimensions_mm_note 同一条铁律：链只作核对，**禁止据链拼 spec**。
    """
    if not isinstance(dim_chains, dict):
        return None
    rows = []
    for c in (dim_chains.get("chains") or [])[:limit]:
        vals = [v for v in (c.get("values") or []) if v is not None]
        if not vals:
            continue
        vals_s = ",".join("%g" % round(float(v), 2) for v in vals[:max_vals])
        try:
            gap = float(c.get("gap") or 0.0)
        except (TypeError, ValueError):
            gap = 0.0
        closed = "闭合" if abs(gap) <= 0.5 else "差%g" % round(gap, 2)
        rows.append("框%s/%s/基%g：%s段 跨%g %s 值%s"
                    % (c.get("frame_idx"),
                       "垂" if c.get("axis") == 90 else "平",
                       round(float(c.get("base") or 0), 1),
                       c.get("n_seg") or 0,
                       round(float(c.get("span") or 0), 2),
                       closed, vals_s))
    return "\n".join(rows) if rows else None


def _frame_idx_min_of(pos, frames):
    """点落**最小包含框**的下标；无框/无坐标 → None。

    为什么不能复用 `_frame_id_of`：那个取「第一个包含框」，而亚振图 14 个图框
    互相重叠（13996 宽的框横跨旁边 8957 的框），第一个命中往往是外层大框，
    标注会被归到隔壁视图。取面积最小的才符合「标注跟着它所在的图」。
    与 `cad_dim_chain.frame_of_point` 同口径（那边是链重建用的判据）。
    """
    if not pos or not frames:
        return None
    try:
        x, y = float(pos[0]), float(pos[1])
    except (TypeError, ValueError, IndexError):
        return None
    best, best_area = None, None
    for i, f in enumerate(frames):
        try:
            x0, x1 = sorted((float(f["x0"]), float(f["x1"])))
            y0, y1 = sorted((float(f["y0"]), float(f["y1"])))
        except (KeyError, TypeError, ValueError):
            continue
        if x0 <= x <= x1 and y0 <= y <= y1:
            a = (x1 - x0) * (y1 - y0)
            if best_area is None or a < best_area:
                best, best_area = i, a
    return best


def _index_dims_by_frame(prepared, frames=None):
    """把尺寸标注按图框索引成 {frame_idx: [dim, ...]}（frame_idx 为 frames 下标）。

    逐帧 VLM 的每次调用都吃同一份全图预构建载荷，模型手上只有本产品那几张图，
    却看到全图 60 个扁平尺寸值 —— 它无从知道哪几个属于眼前这张图。

    ⚠ **frames 必须由调用方显式传入，且与逐帧用的 `_fids` 同一份列表**：
      frame_idx 只有在同一套编号下才等于图框下标。prepared 里没有 frames 键
      （实测 analyze 的 layer2 只有 dims），从那里读会拿到 0 个框、整段失效。
    """
    frames = frames or (prepared or {}).get("frames") or []
    dims = (prepared or {}).get("dims") or []
    if not frames or not dims:
        return {}
    out = {}
    for d in dims:
        p = d.get("defpoint") or d.get("pos")
        fi = _frame_idx_min_of(p, frames)
        if fi is None:
            continue
        out.setdefault(fi, []).append(d)
    return out


def _format_frame_dims(dims_by_frame, dim_chains, fids, limit=40, max_chains=4,
                       max_vals=10):
    """本产品图框的尺寸证据（扁平值串 + 本框共线链）。

    与全图 `dimensions_mm` 的区别是**范围**：这里只含本产品这批图框内的标注。
    模型据此能把「图上量到的尺寸」和「手上这张图看到的构件」对上。

    ⚠ 仍是核对用证据：禁止据尺寸拼 spec（与 dimensions_mm_note 同一铁律）。
    """
    fids = [int(i) for i in (fids or []) if isinstance(i, int) or str(i).isdigit()]
    if not fids:
        return None
    lines = []
    for fi in fids:
        ds = (dims_by_frame or {}).get(fi) or []
        if not ds:
            continue
        order, uniq = {}, []
        for d in ds:
            v = d.get("value")
            if v is None:
                continue
            try:
                v = round(float(v), 3)
            except (TypeError, ValueError):
                continue
            if v <= 0:
                continue
            if int(v) == v:
                v = int(v)
            if v not in order:
                order[v] = 0
                uniq.append(v)
            order[v] += 1
        if not uniq:
            continue
        uniq = sorted(uniq, reverse=True)[:limit]
        vs = ", ".join(("%g×%d" % (v, order[v])) if order[v] > 1 else "%g" % v
                       for v in uniq)
        lines.append("图框 %d 内标注 %d 个：%s" % (fi + 1, len(ds), vs))
        # 本框的共线链（跨度/闭合差比单值更有用）
        chs = [c for c in ((dim_chains or {}).get("chains") or [])
               if c.get("frame_idx") == fi][:max_chains]
        for c in chs:
            vals = [v for v in (c.get("values") or []) if v is not None]
            if not vals:
                continue
            try:
                gap = float(c.get("gap") or 0.0)
            except (TypeError, ValueError):
                gap = 0.0
            closed = "闭合" if abs(gap) <= 0.5 else "差%g" % round(gap, 2)
            lines.append("  · %s线 基%g：%s段 跨%g %s 值%s"
                         % ("垂" if c.get("axis") == 90 else "平",
                            round(float(c.get("base") or 0), 1), c.get("n_seg") or 0,
                            round(float(c.get("span") or 0), 2), closed,
                            ",".join("%g" % round(float(v), 2) for v in vals[:max_vals])))
    return "\n".join(lines) if lines else None


def _frame_id_of(pos, frames):
    """返回包含点 (x,y) 的图框下标；无图框 / 无坐标 / 不在任何框内 → None。

    用于把 texts / blocks 归属到具体图框，模型据此能判断「标签-值」邻近配对，
    不被扁平字符串打乱（275G11C18 的 壁龛内尺 标签与 189*889 值分离即此害）。
    """
    if not pos or not frames:
        return None
    try:
        x, y = float(pos[0]), float(pos[1])
    except (TypeError, ValueError, IndexError):
        return None
    for i, f in enumerate(frames):
        try:
            xs = (f.get("x0"), f.get("x1"))
            ys = (f.get("y0"), f.get("y1"))
            x0, x1 = min(xs), max(xs)
            y0, y1 = min(ys), max(ys)
        except (TypeError, ValueError):
            continue
        if x0 <= x <= x1 and y0 <= y <= y1:
            return i
    return None


def _clean_texts_with_pos(seq, limit, frames=None, only_frames=None):
    """_clean_texts 的「坐标保留」版：返回 [{text, pos, frame_id}]。

    过滤 / 规格串优先占名额 的口径与 _clean_texts 逐字一致，仅额外携带
    pos（原始坐标）与 frame_id（所属图框），让模型能按坐标判断「标签-值」邻近
    配对，而不是被扁平字符串顺序打乱。frame_id 仅在 prepared 带 frames 时计算。

    ★ 2026-11-17：`only_frames` 必须**在 120 条名额截断之前**生效 —— 旧写法先在
      全图 120 条里截断、再按图框过滤，框一多（14 个产品）前面的框就把名额吃光，
      后面的产品一条本框文字都拿不到（只能看图猜）。
    """
    kept = []
    for t in seq or []:
        s = str(t.get("text") or "").strip()
        if len(s) < 2 or not any(ch.isalnum() for ch in s):
            continue
        low = s.lower()
        if not re.search(r"[^\d\s\.\-]", s) and s.upper() not in _SHORT_TEXT_KEEP:
            continue
        if "http://" in low or "https://" in low or "www." in low:
            continue
        if len(s) <= 3 and re.fullmatch(r"[A-Za-z0-9.]+", s) \
                and s.upper() not in _SHORT_TEXT_KEEP:
            continue
        if any(k in low for k in _TITLE_BLOCK_NOISE) and len(s) <= 24:
            continue
        kept.append(t)
    if frames and only_frames is not None:
        # 本框文字 + 无坐标的图纸级说明（后者由调用方限量），其余框一律不进载荷
        _scoped = []
        for t in kept:
            _fid = _frame_id_of(t.get("pos"), frames)
            if _fid is None or _fid in only_frames:
                t = dict(t)
                t["_frame_id"] = _fid
                _scoped.append(t)
        kept = _scoped
    seen, specs, plain = set(), [], []
    for t in kept:
        s = str(t.get("text") or "").strip()
        if s in seen:
            continue
        seen.add(s)
        rec = {"text": s, "pos": t.get("pos")}
        if "_frame_id" in t:
            rec["frame_id"] = t["_frame_id"]
        (specs if _SPEC_TEXT_RE.search(s) else plain).append(rec)
    out = (specs + plain)[:limit]
    if frames:
        for r in out:
            if "frame_id" not in r:
                r["frame_id"] = _frame_id_of(r.get("pos"), frames)
    return out


def _centroid_of(c):
    # 少数轮廓缺 centroid（碎线/点实体），退回 bbox 中心；没有它就进不了中标，
    # 整轮循环少一个候选 —— 宁可近似也不要缺席统计。
    p = c.get("centroid")
    if p and len(p) >= 2:
        return (p[0], p[1])
    b = c["bbox"]
    return ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0)


def _is_frame_like(c, frame_w, frame_h, frame_area):
    """图框判定：占满图幅（宽高各 ≥80%）或面积达图幅一半 —— 与旧版同口径，只是外提成一个谓词。"""
    x0, y0, x1, y1 = c["bbox"]
    w, h = x1 - x0, y1 - y0
    return (w >= frame_w * 0.8 and h >= frame_h * 0.8) or (c.get("area") or 0) >= frame_area * 0.5


def _is_number(v):
    """能用 float() 转出来即合法数值 —— dim_values 里会混进 None / 空串，不能让它进载荷。"""
    try:
        float(v)
    except (TypeError, ValueError):
        return False
    return True


def _slim_for_ai(prepared, max_contours=20, min_area_ratio=0.02):
    """挑出「值得喂给模型」的轮廓：剔图框 → 剔碎屑 → 去重合并(带 count) → 按面积降序。

    三道过滤，缺一不可（每一道都对应一次实测事故）：
      · 不剔图框：60 个名额被图框/标题栏格子占满，真部件连上下文都进不去；
      · 不剔碎屑：一份图纸 2074 个封闭轮廓里绝大多数是孔/倒角/剖面线，
        喂 60 个进去模型就老实给 60 行噪声，耗时还飙到 127s；
      · 不去重：同一件的多视图会被算成多个部件。
    min_area_ratio 与 材料算价主函数._MIN_AREA_RATIO 同口径（≥ 最大**部件** 2%）。

    ⚠ 顺序是本函数的生命线：图框必须**先于**面积阈值剔除。若拿全图最大轮廓当基准，
    图纸外框会把阈值顶高到「真部件也算碎屑」的程度，最终模型收到空 contours
    ——明明图上画满了部件，AI 却一行都出不来。上面的实测就是这一幕。
    """
    # 只取封闭轮廓 —— 与 材料算价主函数._cad_filter_frames 同口径。
    # 曾对 contours（= closed + open_chains）整体算质心占比：1991 条开放链的质心
    # 散落全图，把「图框包围质心」的分母稀释掉，真部件被误剔（8 个只剩 4 个）。
    allc = list(prepared.get("contours") or [])
    cs = allc[:prepared.get("closed_count") or len(allc)] or allc
    if not cs:
        return [], 0
    xs0 = min(c["bbox"][0] for c in cs)
    ys0 = min(c["bbox"][1] for c in cs)
    xs1 = max(c["bbox"][2] for c in cs)
    ys1 = max(c["bbox"][3] for c in cs)
    fw, fh = max(xs1 - xs0, 1e-9), max(ys1 - ys0, 1e-9)
    farea = max(fw * fh, 1e-9)
    max_area = max((c.get("area") or 0) for c in cs)      # 图纸级尺度：容器判据的基准
    cents = [_centroid_of(c) for c in cs]
    total = max(len(cents), 1)

    # ⚠ 必须**先**认出图框再算面积基准：「碎屑」的定义是「相对最大**部件**太小」，
    #   不是「相对最大**轮廓**太小」。图纸外框永远是全图最大轮廓，把它算进基准时
    #   min_area 会被顶到它的 2%，真部件集体落入碎屑区间 —— 实测一组
    #   （外框 2464 万 / 最大部件 47 万）会把 4 个部件全剔光。
    frame_like = [_is_frame_like(c, fw, fh, farea) for c in cs]
    part_areas = [(c.get("area") or 0) for c, f in zip(cs, frame_like) if not f]
    largest_part_area = max(part_areas) if part_areas else 0.0
    min_area = largest_part_area * min_area_ratio
    # 两个判据用**不同**基准，别混为一谈：
    #   碎屑 → 相对「最大部件」（见上）；
    #   容器 → 相对「图纸级尺度」（含图框的最大值），因为要识别的是视图框/分区框这类
    #          图面级大块。若把这条也改成相对最大部件，最大的那个真部件会自己满足
    #          「面积够大」并把自己+附近碎屑的质心数到 ≥40%，反被误判成容器剔掉。

    keep, dropped = [], 0
    for idx, c in enumerate(cs):
        area = c.get("area") or 0
        if frame_like[idx]:
            dropped += 1
            continue
        # 容器型：一个轮廓兜住了 ≥40% 的质心，那它是视图框/分区框而不是部件
        if area >= max_area * 0.1:          # max_area = 图纸级最大（含图框）
            x0, y0, x1, y1 = c["bbox"]
            inside = sum(1 for (px, py) in cents if x0 <= px <= x1 and y0 <= py <= y1)
            if inside / total >= 0.40:
                dropped += 1
                continue
        if area < min_area:               # 碎屑：孔/倒角/剖面线/标题栏格子
            dropped += 1
            continue
        keep.append((idx, c))

    # 去重合并：同一件在多个视图/镜像里重复出现 → 合并成一行，count 即数量线索
    merged, sig = [], {}
    for idx, c in keep:
        x0, y0, x1, y1 = c["bbox"]
        key = (round(x0, 1), round(y0, 1), round(x1, 1), round(y1, 1),
               round(float(c.get("area") or 0), 1))
        if key in sig:
            sig[key]["count"] += 1
            continue
        d = dict(c)
        d["count"] = 1
        # 保留原始下标：模型回填的 contour_ref 要能指回 prepared['contours']，
        # 否则上层 _cad_parts_from_ai 按 contour_ref 取几何时会错位（拿到别的部件）
        d["_src_index"] = idx
        sig[key] = d
        merged.append(d)
    merged.sort(key=lambda d: float(d.get("area") or 0), reverse=True)
    return merged[:max_contours], dropped


def _is_noise_block(nm, attdef_tags=None):
    """块名判「图框/符号/标题栏/匿名」—— 这类块不是部件，喂给模型只会稀释名额。

    ★ 2026-10-21 实测（用户口径「只做收益的事」）：A项目 40 个聚合块里 23 个（58%）、
    FHLBS 8 个里 5 个（62%）是这类噪声。它们不但占名额，还会让模型把
    「坚朗标题栏」「ZN图框-会签栏」当成构件名写进 BOM（历史事故同源）。

    逐类核过实体构成，全部无部件语义：
      · `_ArchTick`/`_Dot`/`_ClosedBlank` —— AutoCAD 标注箭头/点符号（1~3 个 LINE/LWPOLYLINE）
      · `*U229`/`*U3672`… —— 匿名块：实测是「纹路方向」标注符号（MTEXT+SOLID）或纯线条
      · `ZwmFrameMain_*_工程类1_B` —— 中望图框明细行块的**容器**（明细数据在 ATTRIB 里，
                                       已由 ②b 直读成 known，AI 再看一遍纯属重复）
      · 含「图框/标题栏/会签栏/bom_spec/temp_sheet」 —— 图框与明细表模板

    ⚠ **不能按名字一律滤 `*U*` 或「带横杠的块」**：实测 KAI 图里 `C1-1`(42 实体 ARC+LINE+
    SPLINE)、`C1-2`(49 实体)、`M815L-2`(23 实体) 全是**家具部件轮廓**，误删等于丢掉真部件。
    故这里只按「名称里明确的图框/模板词」与「匿名块/符号块前缀」判定，不碰形状疑似件。
    """
    n = str(nm or "").strip()
    if not n:
        return True
    low = n.lower()
    if n.startswith("_") or n.startswith("*"):
        return True
    if low.startswith("zwmframe") or "工程类" in n:
        return True
    for kw in ("图框", "标题栏", "会签栏", "图签", "frame", "titleblock", "title_block",
               "bom_spec", "temp_sheet", "drawform"):
        if kw in low:
            return True
    return False


def summarize_blocks(blocks, limit=40):
    """把逐条 INSERT 聚合成「块名 → 出现次数」，滤掉图框/符号块后按次数降序取前 limit 个。

    为什么不直接喂 prepared['blocks'][:40]：
      · 那是**逐条 INSERT 原始记录**（含 pos/rotation/attribs），同一块名重复几十次，
        40 个名额瞬间被同一个块的副本占满，其它块连出现的机会都没有；
      · 取前 40 条是**文件顺序**，跟重要性无关；
      · 数量（出现次数）恰恰是 BOM 里最硬的线索，藏在逐条记录里模型数不出来。
    聚合后模型看到的是 [{"block_name":"XXX","count":12}]，直接可当 qty 用。

    ★ 2026-10-21：聚合**之前**先剔噪声块（见 _is_noise_block）。实测 A项目 40 个名额里
    23 个被 `_ArchTick`(86 次)/`*U229`/`ZwmFrameMain_*`/`坚朗标题栏` 占掉，真部件块
    （`M6对拧螺钉CF1` 54 次、`HJTL08侧`、`GC-FT100X50X4-H`）被挤到边缘。
    """
    agg = {}
    for b in blocks or []:
        nm = str((b or {}).get("block_name") or (b or {}).get("name") or "").strip()
        if not nm:
            continue
        if _is_noise_block(nm):
            continue
        agg[nm] = agg.get(nm, 0) + 1
    ranked = sorted(agg.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return [{"block_name": nm, "count": cnt} for nm, cnt in ranked]


def _attrib_blocks(blocks, frames=None, limit=40):
    """把带 ATTRIB 的块以 {block_name, attribs, frame_id, count} 原样注入载荷。

    ★ 2026-11-10（载荷缺陷修复#1）：summarize_blocks 聚合时把 ATTRIB 全丢了 —— 而
      ATTRIB 正是「标签=值」的权威配对（电商专用块 17 个 ATTRIB：写上内尺=189*889 /
      写上外尺=207*907 / 墙洞尺寸=195*895*195 …）。模型靠它才能拿到真实规格，而不是
      从像素里瞎编。按 (block_name, attrib 签名) 去重，count 记重复件数。
    frame_id 仅在 prepared 带 frames 时计算（标记该块落在哪张图框）。
    """
    sigs = {}
    for b in blocks or []:
        nm = str((b or {}).get("block_name") or (b or {}).get("name") or "").strip()
        if not nm or _is_noise_block(nm):
            continue
        at = (b or {}).get("attribs") or {}
        if not at:
            continue
        sig = json.dumps(at, ensure_ascii=False, sort_keys=True)
        key = (nm, sig)
        if key not in sigs:
            sigs[key] = {
                "block_name": nm,
                "attribs": {str(k): str(v) for k, v in at.items()},
                "frame_id": _frame_id_of(b.get("pos"), frames),
                "count": 0,
            }
        sigs[key]["count"] += 1
    return sorted(sigs.values(), key=lambda d: -d["count"])[:limit]


# —— AI 语义层结果缓存（2026-10-12 修「解析不稳定」）——
# 无属性块图纸（英文外单图）的 BOM 全靠 AI 视觉主提取。旧版单发无重试、无缓存：
#   同一文件连跑三次 36 → 0 → 0 行（本地 vLLM 偶发超时/连接重置实测复现）。
# 现在：结果按「DXF 路径+大小+mtime+模型+轮廓/文字数」落库（app_cache, ns='ai_semantic'），
#   · 命中 → 直接复用（同一文件重复解析秒出，且结果与首次完全一致，不再抖动）
#   · 本次失败但缓存有成功结果 → 回退上次成功结果（**失败绝不把好结果洗成 0 行**）
#   · 本次成功 → 覆盖写缓存
# ★ 2026-10-20（用户要求）：原先写本地 _ai_cache/<md5>.json，属「决定复用的业务状态」
#   （丢了要重调模型 ~60s，且多机各算各的）→ 改入库表 app_cache。
_AI_CACHE_NS = "ai_semantic_v2_20261130"
_AI_CACHE_MAX_N = 300          # 同名空间只留最近 300 条（等价于原磁盘 GC 上限）


def _ai_cache_get(key):
    """读 AI 语义层缓存；无记录/无表/异常 → None（照常调模型）。"""
    try:
        from backend.dal.biz_parse_persist import db_cache_get as _impl
        return _impl(_AI_CACHE_NS, key)
    except Exception:                                    # noqa: BLE001
        return None


def _ai_cache_put(key, payload):
    """写 AI 语义层缓存（失败静默 —— 丢缓存只是下次重调模型）。"""
    try:
        from backend.dal.biz_parse_persist import db_cache_put as _impl
        return bool(_impl(_AI_CACHE_NS, key, payload, keep_max=_AI_CACHE_MAX_N))
    except Exception:                                    # noqa: BLE001
        return False


def _sig_bytes(value):
    """摘要用字节串：先删孤立代理码位再编码，绝不因图面脏字符抛 UnicodeEncodeError。

    ★ 2026-11-20 实测崩溃：`UnicodeEncodeError: 'utf-8' codec can't encode characters
      in position 63291006-63291008: surrogates not allowed` —— skill_prompt /
      extra_context / confirmed_samples 里带进了孤立代理字符（D800-DFFF），
      `.encode("utf-8")` 直接炸，整条 AI 语义层 0 行。缓存键只求稳定摘要，
      剔除这些码位不改变「同图同参 → 同键」的语义。
    """
    from common.cad_text_codec import strip_surrogates
    s = strip_surrogates(str(value))
    try:
        return s.encode("utf-8")
    except UnicodeEncodeError:                           # 理论上不会再有，兜底不崩
        return s.encode("utf-8", "ignore")


def _ai_cache_key(prepared, cfg, images=None, tag=""):
    """缓存键。

    ★ 2026-10-14：把「喂了几张图」也计入 —— 否则给语义层加上喂图后，
    旧缓存（纯文本时期产出的结果）照样命中，用户看到的就是「改完没生效」。
    （本项目已踩过同类坑：缓存分层没清干净 → 误以为代码改错。）
    ★ 2026-10-16：cad_merge 模式产出的输出结构不同（多一个 enrich），
    必须用 tag 区分，否则旧纯组件缓存被当成「改完没生效」。
    """
    import hashlib
    from pathlib import Path
    # ★ 2026-10-19：优先按**源文件**（用户上传的 DWG/DXF 原路径）算指纹。
    #   prepared["dxf_path"] 是 LibreDWG 转出的中间 DXF，每轮重转 mtime 必变，
    #   拿它当键 → 缓存永远 miss（实测复解析照调模型 62.5s）。src_path 由
    #   _analyze_impl 在 preprocess 之后写入；独立调用方（无 src_path）退回旧口径。
    dxf = str(prepared.get("src_path") or prepared.get("dxf_path") or "")
    try:
        st = os.stat(dxf)
        sig = "%s|%d|%d" % (os.path.abspath(dxf), st.st_size, int(st.st_mtime))
    except Exception:
        sig = dxf
    sig += "|%s" % (cfg.get("model") or "")
    sig += "|%d|%d" % (len(prepared.get("contours") or []),
                       len(prepared.get("texts") or []))
    if images:
        fingerprints = []
        for image_path in images:
            try:
                fingerprints.append(hashlib.sha256(Path(image_path).read_bytes()).hexdigest())
            except OSError:
                fingerprints.append("missing:" + str(image_path))
        sig += "|img:" + json.dumps(fingerprints)
    # ★ 2026-11-20：DXF 文本可能含孤立代理字符（\ud800 等），写 UTF-8 会
    #   UnicodeEncodeError 把整条语义层打崩；缓存键只求稳定摘要，
    #   ensure_ascii=True（代理字符转 \uXXXX 转义）+ ascii 编码即可，跨机一致。
    sig += "|payload:" + hashlib.sha256(json.dumps(prepared, sort_keys=True,
        default=str, ensure_ascii=True).encode("ascii")).hexdigest()
    sig += "|image_policy:" + json.dumps({k: cfg.get(k) for k in (
        "ai_img_max_side", "ai_img_max_pixels", "ai_img_max_count")}, sort_keys=True)
    if tag:
        # tag 可能极长（实测 60MB+ 的提示词拼接）且可能带脏字符 → 先摘要再入键
        sig += "|tag:%s" % hashlib.md5(_sig_bytes(tag)).hexdigest()
    return hashlib.md5(_sig_bytes(sig)).hexdigest()


def ai_semantic(prepared, cfg=None, image_path=None, max_contours=20, known=None,
                freecad_geom=None, use_cache=True, images=None, cad_merge=False,
                skill_prompt="", confirmed_samples=None, use_llm_friendly=False,
                _text_prebuilt=None, _vision_prebuilt=None, extra_context="",
                vision_primary_override=None, deadline=None):
    """③ AI 语义推理层入口（**辅路径**）：只补矢量解析够不到的构件。

    2026-10-12 起带缓存与回退（见 _AI_CACHE_NS 注释）：同一份图纸重复解析结果一致，
    偶发失败也不会把上次的好结果洗掉。
    ★ 2026-10-16（合并工序）：cad_merge=True 时，单次调用除 components 外还要求模型
    顺带产出 enrich（数据补全），返回 dict 带 "enrich" 键；缓存键加 cad_merge tag
    避免与旧纯组件调用串结果。
    ★ 2026-10-22：skill_prompt = 技能系统按图纸内容装配的专家口径（无明细栏结构图用）。
    只作为附加规则拼在任务尾部；其内容进缓存 tag，避免命中旧无规则缓存。
    ★ 2026-10-23：confirmed_samples = 人工确认过的同类图纸口径样本（AI 反馈闭环）。
    只注入「写法/口径」，尺寸与数量仍要求模型按本图实测重算；样本内容进缓存 tag，
    否则「样本更新了但缓存没变」→ 改完没生效。
    ★ 2026-10-29 算法优化：_text_prebuilt + _vision_prebuilt 为内部参数——逐帧 VLM
      场景下由调用方先调 _ai_build_text_content 预构建一次，循环里每个产品复用，
      省掉 N-1 次 payload 重算 + N-1 次重复日志。
    ★ 2026-11-09（算法体检 D1）：预构建**不再跳过缓存**。旧口径认为「逐帧 images
      每次不同，缓存键必然 miss，省一次哈希」——但 _ai_cache_key 已含 images 文件名
      与 tag(ctx: extra_context 摘要)，逐帧每帧键天然唯一、不会串产品；省的是一次
      微秒级 md5 + 一次 DB 读，丢的却是整层结果复用与「失败回退上次成功结果」。
    ★ 2026-10-31：extra_context = 「本批图属于哪个产品、要一次性合并输出」的
      逐次附加说明，插在主载荷与图之间；其摘要进缓存 tag，逐帧按产品隔离。
    """
    _tag = ("cad_merge" if cad_merge else "") + "|pv:%s" % _AI_PAYLOAD_VER
    _tag += "|prompt:%s" % _AI_PROMPT_VER
    # ★ 2026-11-20 恢复开关：本地 VLM 端点超时/退化时，允许人工指定一条
    #   已成功的 AI 缓存（app_cache.ns='ai_semantic'）回放，保证整条 CAD 链路
    #   仍只走一次 AI 结果，且不会把上次好 BOM 洗成通用占位行。
    #   未设环境变量时行为完全不变。
    _replay_key = str(os.environ.get("CAD_BOM_AI_REPLAY_CACHE_KEY") or "").strip()
    if _replay_key:
        _rep = _ai_cache_get(_replay_key)
        if isinstance(_rep, dict) and _rep.get("ok") and _rep.get("components"):
            _rep = dict(_rep)
            _rep["cached"] = True
            _rep["reason"] = "人工指定 AI 缓存回放（%s）" % _replay_key[:12]
            print("[cad] AI 语义层缓存回放：%d 个构件（key=%s）"
                  % (len(_rep.get("components") or []), _replay_key[:12]))
            return _rep
        print("[cad] ⚠ 指定的 AI 缓存回放未命中/无构件：%s" % _replay_key[:12])

    # ★ 2026-10-26：vlm 配置键 use_llm_friendly=true 也可开启 LLM 友好载荷
    #   （代码参数优先）。治「doubao 等慢端点对大 payload 预填充超时」——
    #   同等线索压缩 token，prefill 时间成比例下降。
    if not use_llm_friendly and (cfg or {}).get("use_llm_friendly"):
        use_llm_friendly = True
    # ★ 2026-10-24：锚定层改变载荷与提示词 → 必须进缓存 tag，否则「改完没生效」：
    #   同一张图旧缓存（无 dimension_anchors 时期产出）会被直接命中返回。
    if prepared.get("dim_anchors"):
        _tag += "|dima"
    if skill_prompt:
        import hashlib as _hl
        _tag += "|skill:%s" % _hl.md5(_sig_bytes(skill_prompt)).hexdigest()[:10]
    if confirmed_samples:
        import hashlib as _hl2
        _tag += "|cfm:%s" % _hl2.md5(
            json.dumps(confirmed_samples, ensure_ascii=True, sort_keys=True,
                       default=str).encode("ascii")).hexdigest()[:10]
    if extra_context:
        import hashlib as _hl3
        _tag += "|ctx:%s" % _hl3.md5(_sig_bytes(extra_context)).hexdigest()[:10]
    # ★ 2026-11-09 算法体检修复 D1：逐帧 VLM 恢复「结果缓存 + 失败回退」。
    #   旧写法 `key = None if _prebuilt else ...` 的理由是「逐帧 images 每次不同、
    #   缓存键必然 miss，省一次哈希」——但 _ai_cache_key 已含 images 文件名 +
    #   tag(ctx: extra_context 摘要)，逐帧每帧的键天然唯一，根本不会串产品；
    #   省掉的是一次微秒级 md5 + 一次 DB 读，丢掉的却是整层结果复用与失败回退：
    #     · 同一张图重跑 N 个产品 → N 次模型调用全部重烧；
    #     · 某帧模型抖动 → 没有「回退上次成功结果」，该产品直接 0 部件
    #       （与讲解文档 S21「绝不把好 BOM 洗成 0 行」的承诺相反）。
    #   _text_prebuilt 只决定「载荷是否现算」，不应改变缓存语义。
    key = (_ai_cache_key(prepared, cfg or {},
                         images=([image_path] if image_path else []) + list(images or []), tag=_tag)
           if use_cache else None)
    if key:
        hit = _ai_cache_get(key)
        if isinstance(hit, dict) and hit.get("ok") and hit.get("components"):
            hit = dict(hit)
            hit["cached"] = True
            hit["reason"] = "命中 AI 结果缓存（同一图纸复用，未再调模型）"
            print("[cad] AI 语义层命中缓存：%d 个构件" % len(hit["components"]))
            return hit
    out = _ai_semantic_impl(prepared, cfg=cfg, image_path=image_path,
                            max_contours=max_contours, known=known,
                            freecad_geom=freecad_geom, images=images,
                            cad_merge=cad_merge, skill_prompt=skill_prompt,
                            confirmed_samples=confirmed_samples,
                            use_llm_friendly=use_llm_friendly,
                            _text_prebuilt=_text_prebuilt,
                            _vision_prebuilt=_vision_prebuilt,
                            extra_context=extra_context,
                            vision_primary_override=vision_primary_override,
                            deadline=deadline)
    if key:
        if out.get("ok") and out.get("components"):
            _ai_cache_put(key, out)                # 成功才写：失败不许覆盖好结果
        elif not out.get("ok"):
            # 失败且有旧缓存 → 回退，别让一次抖动把用户上一版 BOM 洗成 0 行
            hit = _ai_cache_get(key)
            if isinstance(hit, dict) and hit.get("ok") and hit.get("components"):
                print("[cad] ⚠ AI 调用失败（%s）→ 回退上次成功结果 %d 行"
                      % (str(out.get("reason"))[:60], len(hit["components"])))
                hit = dict(hit)
                hit["cached"] = True
                hit["reason"] = ("AI 本次失败（%s）→ 已回退上次成功结果"
                                 % str(out.get("reason"))[:80])
                return hit
    return out


#: 提示词里的【载荷字段】清单段（到下一个【】小节之前）。仅在标准载荷格式下保留。
_PAYLOAD_FIELDS_SEC_RE = re.compile(r'(?s)【载荷字段】.*?(?=【[^】]+】)')


def _strip_payload_fields(task):
    """LLM 友好格式下摘掉【载荷字段】旧清单，只保留里面的 ⚠ 警示行。

    2026-11-16：字段名在 friendly 格式里已全部重命名（texts→drawing_text_clues 等），
    再把旧清单发出去，模型会按旧名去找不存在的键。
    """
    m = _PAYLOAD_FIELDS_SEC_RE.search(task or "")
    if not m:
        return task
    gone = m.group(0)
    keep = "\n".join(x for x in gone.split("\n")
                     if x.strip().startswith("⚠"))
    head = task[:m.start()]
    tail = task[m.end():]
    return (head + keep + tail) if keep.strip() else (head + tail)


def _as_frame_scope(frame_scope):
    """把调用方给的图框范围规范成 set[int]；None/空 → None（= 不过滤，旧行为）。"""
    if not frame_scope:
        return None
    try:
        _s = {int(i) for i in frame_scope}
    except (TypeError, ValueError):
        return None
    return _s or None


def _scope_digest(texts, limit=20):
    """本框无法按坐标归属时的「图纸级摘要」：只留标题栏/材质/表面处理类文字。

    ★ 2026-11-17 实测（A项目 0/1701、YD108B 0/26449 条文字能落进任何图框 ——
      `texts.pos` 与 `detect_frames` 的图框边界不在同一坐标空间，多半是块内
      局部坐标未按 INSERT 变换）。既然按点归属不可靠，就**不退回全量**：
      退回全量正是用户看到的那条「31178 字符 × N 产品」，模型照着别框写，
      BOM 行跨产品重复。这里只给一份短摘要（材质/表面处理/技术要求这类
      全图通用口径），构件名与规格交给本框裁图去读。
    """
    _kw = ("材质", "表面", "技术要求", "说明", "图号", "比例", "名称",
           "厚度", "五金", "台面", "封边", "刨花", "中纤", "多层", "钢", "铝")
    out, seen = [], set()
    for t in texts or []:
        s = str(t.get("text") or "").strip()
        if not s or s in seen:
            continue
        if any(k in s for k in _kw):
            seen.add(s)
            out.append({"text": s, "frame_id": None})
        if len(out) >= limit:
            break
    return out


def _scope_payload_to_frames(payload, scope, keep_global_texts=15):
    """把整份图纸载荷按图框收敛：只留本产品图框内的 texts / attrib_blocks。

    ★ 2026-11-17（用户实报「跟踪日志发现重复传递内容给大模型 → 数据重复」）：
      旧口径逐帧 VLM 每个产品都把**整份图纸**的载荷（实测 31178 字符）原样发一遍，
      后果有两层：
        ① 成本/延迟 —— N 个产品 × 3 万字符 prefill，逐帧 360s 超时的直接推手；
        ② 正确性 —— 每个产品的模型都看见**别框**的构件名/规格，照着写 →
           BOM 里同一件板在多个产品下重复出现（用户看到的「数据重复」）。
      这里按 `frame_id` 收敛；无坐标（frame_id=None）的图纸级说明只保留少量。

    回退规则：收敛后 texts 少于 8 条（多半是整张图纸坐标缺失、frame_id 全 None），
    此时**保留原载荷** —— 宁可多传，也不能让模型无字可读把产品读成 0 部件。
    """
    payload = dict(payload)
    _a0 = list(payload.get("attrib_blocks") or [])
    payload["attrib_blocks"] = [b for b in _a0 if b.get("frame_id") in scope
                                 or b.get("frame_id") is None]
    info = {"scope": sorted(scope), "attrib_before": len(_a0),
            "attrib_after": len(payload["attrib_blocks"])}
    _t0 = list(payload.get("texts") or [])
    _t_scoped = [r for r in _t0 if r.get("frame_id") in scope]
    _t_glob = [r for r in _t0 if r.get("frame_id") is None][:keep_global_texts]
    info["texts_before"], info["texts_global"] = len(_t0), len(_t_glob)
    if not _t_scoped and len(_t0) >= 8:
        # 本框一条可归属文字都没有（坐标空间与图框不一致 / 整图坐标缺失）：
        # **不退回全量**（全量正是「31178 字符 × N 产品」的重复传递源头），
        # 改发短摘要 + 一句口径说明；构件名与规格由本框裁图承担。
        _dig = _scope_digest(_t0)
        payload = dict(payload)
        payload["texts"] = _dig
        payload["scope_note"] = ("本产品图框内没有可定位的文字条目，"
                                 "构件名/规格/数量请**只依据随附的本框图像**；"
                                 "texts 里的图纸级摘要仅供材质/表面处理口径参考，"
                                 "严禁把其他图框的构件写进本产品。")
        info.update({"texts_after": len(_dig), "fallback": "digest"})
        return payload, info
    if _t_scoped or _t_glob:
        payload = dict(payload)
        # 本框文字在前、图纸级说明在后（模型顺序读，先看本产品再看全局口径）
        payload["texts"] = _t_scoped + _t_glob
    info["texts_after"] = len(payload.get("texts") or [])
    return payload, info


def _ai_build_text_content(prepared, cfg=None, known=None,
                            cad_merge=False, skill_prompt="",
                            confirmed_samples=None, use_llm_friendly=False,
                            has_images=False, log_payload=True,
                            vision_primary_override=None, frame_scope=None):
    """构建 ai_semantic 调用的「文本部分」content list（不含 images）。

    ★ 2026-10-29 算法优化：逐帧 VLM 场景下同一 prepared 被调 N 次 ai_semantic，
      只有 images（每个产品自己的图框）不同，payload/task/content 每次重算一遍纯属浪费——
      用本函数预构建一次，循环里只换 images 再调 VLM，省掉 N-1 次轮廓精简 + 载荷组装 +
      JSON 序列化 + 打印的开销（实测 4 产品图纸省约 3-4s + 3 次重复日志）。

    返回: (content_list, vision_primary_bool)
      content_list = [{'type': 'text', 'text': '...'}] — 不含 image_url items，
        调用方追加 images 后即可直接喂给 _ai_chat_with_degrade。
      vision_primary = bool — ATTRIB 为空且有图时为 True（VLM 主提取模式）。

    log_payload=False 时跳过载荷规模打印与落盘（预构建时打印一次足够，循环里别重复）。

    ★ 2026-10-31（用户口径「轮廓和几何都不能作为判断依据，他们是干扰项」）：
      载荷只保留**图面文字与块信息**（texts/blocks/layers/drawing_meta/dimensions_mm/
      already_confirmed/file_clue）。contours（含 bbox/面积/实测分量）、dimension_anchors、
      freecad_geometry 一律不再发给模型 —— 模型不接触几何量测，就不会拿它当部件依据。
      ★ 2026-11-13：max_contours / freecad_geom 已从本函数签名删除（两者本就只喂几何，
        而几何不进载荷）。外层 ai_semantic 的同名形参保留，仅兼容旧调用方，内部不消费。
    """
    cfg = cfg or {}
    # ★ 2026-11-10（载荷缺陷修复#1/#2）：prepared 可能已带 frames（调用方在 recognize
    #   入口注入），用于给 texts / blocks / attrib_blocks 算 frame_id，保住「标签-值」
    #   按图框配对的语义。无 frames 时 frame_id 一律为 None（不报错）。
    _frames = prepared.get("frames") or []
    # 全图文字/标注是「名称/材质」的唯一来源，必须一起喂（旧版只喂轮廓，
    # 模型没线索就只能编名字 → 出现一堆 P1/P2 或块名垃圾行）。
    # 过滤掉纯数字/单字符/纯符号 —— 1296 条文字里大半是标题栏碎片，留着只会稀释注意力。
    # ★ 2026-11-13：原 `_clean` / `format_dimension_chain` 两个内部薄包装已删除 ——
    #   `_clean` 在函数体内**没有任何调用点**（死代码）；`format_dimension_chain`
    #   仅剩一处调用，已直接改用模块级 `_format_dimension_chain`（逻辑零变化）。
    # ⚠ 这里**不能**用清洗函数处理 dims：`_clean_texts` 会丢掉纯数字片段，而尺寸值全是纯数字，
    #   处理完恒为空 —— 模型拿不到任何尺寸只能凭像素猜。全图尺寸统一由
    #   dimensions_mm（_format_dimension_chain）承担。
    # ★ 2026-11-17：逐帧/逐产品调用按图框收敛载荷（只带本产品框内文字）。
    #   收敛必须在 texts 120 条名额截断**之前**生效（见 _clean_texts_with_pos）。
    _scope = _as_frame_scope(frame_scope)
    _scope_info = None
    if _scope is not None and _frames and _scope & set(range(len(_frames))):
        # 作用范围覆盖全部图框（单产品整张图纸）→ 没有可去重的东西，
        # 收敛只会把本产品真正要读的文字换成摘要 → 不收敛，保持原载荷。
        if set(range(len(_frames))) <= _scope:
            _scope = None
    payload = {"blocks": summarize_blocks(prepared.get("blocks"), limit=40),
               "layers": _clean_layers(prepared.get("layers"), limit=40),
               # ★ 2026-11-10 修复#2：texts 保留 pos + frame_id（见 _clean_texts_with_pos），
               #   让模型能按坐标判断「标签-值」邻近配对，不再被扁平字符串打乱。
               "texts": _clean_texts_with_pos(prepared.get("texts"), 120, _frames,
                                              only_frames=_scope),
               # ★ 2026-11-10 修复#1：带 ATTRIB 的块原样注入（标签=值权威配对），
               #   summarize_blocks 聚合时这些 ATTRIB 被丢了，模型只能瞎编规格。
               "attrib_blocks": _attrib_blocks(prepared.get("blocks"), _frames)}
    if _scope is not None:
        payload, _scope_info = _scope_payload_to_frames(payload, _scope)
    # 图纸身份 + 真实尺寸链：这是模型唯一能拿到「这是什么产品、多大」的权威入口
    _tb = prepared.get("titleblock") or {}
    if _tb:
        payload["drawing_meta"] = {k: v for k, v in _tb.items()
                                   if k in ("drawing_no", "spec", "width_mm",
                                            "depth_mm", "height_mm", "drawing_type",
                                            "tech_notes", "material_lines",
                                            "process_lines", "hardware_lines")}
    # ★ 2026-10-26：文件名线索。门柜木饰面行业惯例把饰面写进文件名
    #   （「无锡26040271建发青江悦府2-2-102混油门单.dwg」）——图面无材质标注时，
    #   这是**合法材质线索**（订单命名规则），不是编造。配合 skill 铁律 6.5：
    #   file_clue 里的饰面字样（混油/清油/烤漆…）可进 material；基材（多层板等）
    #   图面没有就留空，绝不猜牌号。
    _src = str(prepared.get("src_path") or prepared.get("dxf_path") or "")
    if _src:
        payload["file_clue"] = os.path.splitext(os.path.basename(_src))[0]
    # 原尺寸标注逐条保留文字、数值和坐标，不经过纯文本去数字清洗。
    _annotations = []
    for _dim in prepared.get("dims") or []:
        _pos = _dim.get("pos") or _dim.get("defpoint")
        _fid = _frame_idx_min_of(_pos, _frames)
        if _scope is not None and _fid not in _scope:
            continue
        _annotations.append({**{k: _dim[k] for k in (
            "text", "value", "pos", "defpoint", "layer", "type", "handle", "layout") if k in _dim},
            "frame_id": _fid})
    payload["dimension_annotations"] = _annotations
    payload["annotation_audit"] = {"source_count": len(prepared.get("dims") or []),
        "sent_count": len(_annotations), "frame_scope": sorted(_scope) if _scope is not None else None,
        "unlocated_count": sum(1 for d in prepared.get("dims") or []
            if _frame_idx_min_of(d.get("pos") or d.get("defpoint"), _frames) is None)}
    _dp = _format_dimension_chain(_annotations)
    if _dp:
        payload["dimensions_mm"] = _dp
        # ★ 2026-11-10（载荷缺陷修复#3）：尺寸链只作核对，严禁拼成规格。
        #   275G11C18 实测：模型把 dims 裸数链 905.8,604.8,… 与材料「0.6漆板」
        #   拼出 208.8×207×0.6 这种图上根本不存在的规格。载荷里钉死警示。
        payload["dimensions_mm_note"] = (
            "仅用于与构件图面文字 / attrib_blocks 核对；禁止直接拼成 spec，"
            "spec 必须来自 texts 或 attrib_blocks 的明确写法")
    # ★ 2026-11-17（方法层 C/D/E 接入）：把「共线链分组」也喂给模型。
    #   与 dimensions_mm 的扁平值串不同，链说明「哪些值属于同一条标注线、跨度多少、
    #   闭合差多少」——模型据此能判断哪几个数构成一件板/一段墙，而不是把不相干的
    #   数值拼在一起。链来自 cad_dim_chain（纯确定性，零额外 I/O）。
    #   铁律同 dimensions_mm_note：链只作核对，禁止据链拼 spec。
    _chains = prepared.get("dim_chains")
    if _scope is not None and isinstance(_chains, dict):
        _chains = {**_chains, "chains": [c for c in _chains.get("chains", [])
                                      if c.get("frame_idx") in _scope]}
    _dcg = _format_chain_groups(_chains)
    if _dcg:
        payload["dimension_chain_groups"] = _dcg
        payload["dimension_chain_note"] = (
            "共线链分组：每行 = 同一图框、同一投影轴、同一基线的一串标注。"
            "「跨」=链首末坐标跨度，「闭合」= Σ分段值 == 跨度，「差N」= 链内有 N 的缺口。"
            "仅用于核对构件轮廓；禁止据链拼 spec（同 dimensions_mm_note 铁律）。")
    # ★ 2026-10-31：dimension_anchors 是「标注→面板」的几何锚定（面板实测尺寸/投影分量），
    #   按用户口径属于干扰项，不再进载荷；锚定铁律也一并不追加。
    if known:
        # 主路径（属性块直读）已确认的部件：让模型知道这些不用管，别重复输出
        payload["already_confirmed"] = [
            {k: v for k, v in r.items() if k in
             ("block_name", "name", "code", "material", "spec", "qty")}
            for r in known[:60]]
    # ★ 2026-10-31：freecad_geometry（FreeCAD/OCCT 实测外廓/面积/孔位）属几何量测，
    #   按用户口径是干扰项 —— 不再写进载荷，也不追加「必须以其为准」的提示。
    # ★ 视觉主提取模式（Req 12）：ATTRIB 抽不到明细表（known 为空）且有图纸渲染图时，
    #   VLM 从「辅路径补缺口」升格为「主提取器」，直接读图像把图纸拆成 BOM。
    # ★ 2026-10-29：has_images 由调用方预传入（逐帧 VLM 场景下 images 在 payload
    #   构建之后才确定，不能在这里去算）。默认 False（整图合并路径从 _ai_semantic_impl
    #   调用时会自动传入 True/False，不受影响）。
    # ★ 2026-11-10（载荷缺陷修复#4）：有确定性文字 / ATTRIB 时不强制视觉主提取。
    #   旧逻辑 (not known) and has_images 在「known 空但有大量图面文字」时仍强制
    #   vision_primary → 模型被迫纯靠像素猜，反而从 dims 链瞎编规格
    #   （275G11C18 实测凭空造出 208.8×207×0.6）。图面若有文字 / ATTRIB 证据，
    #   应走文本优先（fill_gap）模式，让模型以文字为准、图像仅作辅助。
    #   vision_primary_override 供逐帧 VLM 显式锁定视觉主提取（其设计本就靠读图，
    #   不应被本闸门翻成文本模式）；整图合并路径传 None → 走本闸门。
    if vision_primary_override is not None:
        vision_primary = bool(vision_primary_override)
    else:
        _has_deterministic = bool(payload.get("texts")) or bool(payload.get("attrib_blocks"))
        vision_primary = (not known) and has_images and not _has_deterministic
    task = AI_TASK_VISION if vision_primary else AI_TASK
    task = _task_with_schema(task)
    if cad_merge:
        # 合并工序：覆盖底部「只返回 JSON 数组」，改为要求返回含 components + enrich 的对象
        task = task.replace("只返回 JSON 数组。", "")
        task = (task.rstrip() + AI_ENRICH_APPEND)
    if skill_prompt:
        # ★ 2026-10-22：技能系统装配的专家口径（无明细栏结构图）。
        #   只追加规则，不改原有输出契约 —— 模型仍按 AI_TASK(_VISION) 的结构出 JSON。
        task = (task.rstrip() + "\n\n" + str(skill_prompt).strip())
    # ★ 2026-10-23（AI 反馈闭环）：把「人工确认过的同类图纸口径」喂给模型 ——
    #   只给写法与口径（命名 / 规格格式 / 材质键 / 单位），尺寸数量仍按本图实测重算。
    _cfm_payload = []
    if confirmed_samples:
        try:
            from business_logic import biz_confirm as _cfm
            _cfm_payload = _cfm.prompt_payload(confirmed_samples)
            _rules = _cfm.prompt_rules(confirmed_samples)
            if _rules:
                task = (task.rstrip() + "\n\n" + _rules)
        except Exception as _ce:                     # noqa: BLE001
            print("[cad] 确认样本注入失败（不阻断）：%s: %s"
                  % (type(_ce).__name__, str(_ce)[:100]))
            _cfm_payload = []
    if vision_primary:
        payload["extraction_mode"] = "vision_primary"
    elif known:
        payload["extraction_mode"] = "fill_gap"
    if _cfm_payload:
        payload["human_confirmed_samples"] = _cfm_payload
    # ★ 2026-10-31：尺寸锚定铁律随锚定载荷一起下线（几何不再作为判断依据）。
    # ★ 2026-10-26（LLM 友好格式）：把标准载荷重表达为自描述结构（见 backend/llm_payload.py）。
    #   纯 reshape、不增删线索，standard 路径零改动；默认关闭，由调用方显式开启。
    #   开启后提示词里的【载荷字段】旧说明被 payload 内 how_to_read 图例覆盖，输出契约不变。
    if use_llm_friendly:
        from backend import llm_payload as _llm
        payload = _llm.to_llm_friendly(payload, prepared)
        # ★ 2026-11-16 ③「两套字段说明二选一」：旧版把提示词里的【载荷字段】清单和
        #   payload 里的 how_to_read 图例同时发出去，再补一句「以图例为准（覆盖上方
        #   旧说明）」—— 等于先教一套错字段名再让模型忽略它，白烧字符还干扰注意力。
        #   现在直接**删掉旧清单**，只留 how_to_read 一套；「载荷不含几何」那句警示保留。
        task = _strip_payload_fields(task)
        task = (task.rstrip()
                + "\n\n⚠ 本轮预处理结果已采用「LLM 友好结构」：字段已自描述并重命名，"
                  "字段含义以 payload 内的 how_to_read 图例为唯一依据。"
                  "你输出的 BOM JSON 字段契约不变。")

    # ★ 2026-11-26：放在所有技能/确认样本规则**之后**再重申一次。
    #   提示词里后出现的指令更容易压过前文；否则 skill_prompt 里一句「以文字为准」
    #   就能把看图前提顶掉（实测多产品逐帧路径正是 skill_prompt 最后拼接）。
    if has_images:
        task = task.rstrip() + "\n\n" + VISION_FIRST_RULE

    content = [{"type": "text", "text": task + "\n\n预处理结果：\n" +
                json.dumps(payload, ensure_ascii=False)}]
    # ★ 2026-10-26：载荷规模可见化 + 可选落盘（WB_AI_PAYLOAD_DUMP=1），便于诊断
    #   「换慢端点（doubao）后预填充超时」类问题——先看 payload 有多大再定对策。
    # ★ 2026-10-29：log_payload=False 时跳过（预构建场景下只打印一次足够）。
    if log_payload:
        _emit("[cad·AI] 载荷文本 %d 字符（use_llm_friendly=%s）"
              % (len(content[0]["text"]), bool(use_llm_friendly)))
    if _scope_info is not None:
        # 收敛证据（逐帧 VLM 每产品一行；用户口径「重复传递内容要能在日志里看见」）
        _emit("[cad·AI] 载荷按图框收敛：texts %d→%d、attrib %d→%d，载荷 %d 字符"
              "（图框 %s%s）"
              % (_scope_info.get("texts_before", 0), _scope_info.get("texts_after", 0),
                 _scope_info.get("attrib_before", 0), _scope_info.get("attrib_after", 0),
                 len(content[0]["text"]), ",".join(str(i + 1) for i in _scope_info["scope"]),
                 "；本框无可归属文字→改发图纸级摘要" if _scope_info.get("fallback") else ""))
    if log_payload and os.environ.get("WB_AI_PAYLOAD_DUMP"):
        try:
            _dump = os.path.join(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))), "debug", "ai_payload_last.txt")
            with open(_dump, "w", encoding="utf-8") as _fh:
                _fh.write(content[0]["text"])
            _emit("[cad·AI] 载荷已落盘 %s" % _dump)
        except Exception:                                # noqa: BLE001
            pass
    # ★ _ai_build_text_content 返回：content（不含 images）+ vision_primary。
    #   调用方追加 image_url items 后即可调 _ai_chat_with_degrade。
    return content, vision_primary


# ★ 2026-11-09：AI 输出结构归一 —— 模型返回的 components 必须落到
#   ai_task_vision.md【输出对象】的**同一份契约**上（键齐全、类型/枚举一致）。
#   否则下游 _normalize_list_row 会拿到 "2" / "部件" / null 这类值，各按各的口径猜。
_AI_COMP_STR_KEYS = ("parent", "category", "name", "code", "material", "spec",
                     "unit", "edge", "texture", "remark", "make_type")
_AI_LEVEL_MAP = {"产品": 0, "总成": 0, "整机": 0,
                 "部件": 1, "组件": 1, "总件": 1,
                 "子部件": 2, "五金": 2, "配件": 2}


def _ai_level_int(v):
    """level 归一到 0/1/2 整数；认不出返回 None（不臆造层级）。"""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        _i = int(v)
        return _i if 0 <= _i <= 2 else None
    _s = str(v or "").strip()
    if _s.isdigit() and 0 <= int(_s) <= 2:
        return int(_s)
    return _AI_LEVEL_MAP.get(_s)


def _ai_qty_num(v):
    """数量：数字串转数值；不可解析保持原值（不臆造数量）。"""
    if isinstance(v, bool) or isinstance(v, (int, float)):
        return v
    _s = str(v or "").strip().replace(",", "")
    if not _s:
        return v
    try:
        _f = float(_s)
        return int(_f) if _f == int(_f) else _f
    except ValueError:
        return v


def _ai_procs_list(v):
    """processes 归一成字符串数组（模型常写成 "开料/封边" 单串）。"""
    if isinstance(v, (list, tuple)):
        return [str(x).strip() for x in v if str(x).strip()]
    if isinstance(v, str) and v.strip():
        return [x.strip() for x in re.split(r"[·、,，/|;；]+", v) if x.strip()]
    return []


def _normalize_ai_comps(comps):
    """把 components 归一成【输出对象】契约。返回 (rows, 剔除条数, 改值处数)。

    · 非 dict 行剔除（原口径会原样传到下游，最终也只是被丢掉）；
    · 键齐全：缺的字符串键补 ""、processes 补 []（纯结构，不臆造内容）；
    · level 统一 0/1/2；category 只「板件 / 其他」；make_type 只「自制 / 外购」；
    · qty 数字串转数值；processes 字符串按分隔符拆数组。
    """
    rows, _bad, _fix = [], 0, 0
    for _r in comps or []:
        if not isinstance(_r, dict):
            _bad += 1
            continue
        _row = dict(_r)
        for _k in _AI_COMP_STR_KEYS:
            _v = _row.get(_k)
            _nv = "" if _v is None else str(_v).strip()
            if _nv != _v:
                _row[_k] = _nv
                _fix += 1
        _lv = _ai_level_int(_row.get("level"))
        if "level" not in _row or _lv != _row.get("level"):
            _row["level"] = _lv
            _fix += 1
        _cat = str(_row.get("category") or "").strip()
        if _cat:
            _nc = "板件" if "板" in _cat else "其他"
            if _nc != _cat:
                _row["category"] = _nc
                _fix += 1
        _mk = str(_row.get("make_type") or "").strip()
        if _mk:
            if any(k in _mk for k in ("外购", "采购", "标准", "成品", "外协")):
                _nm = "外购"
            elif any(k in _mk for k in ("自制", "自产", "下料", "加工", "焊接", "开料")):
                _nm = "自制"
            else:
                _nm = _mk
            if _nm != _mk:
                _row["make_type"] = _nm
                _fix += 1
        _q = _ai_qty_num(_row.get("qty"))
        if _q is not _row.get("qty") and _q != _row.get("qty"):
            _row["qty"] = _q
            _fix += 1
        _pr = _ai_procs_list(_row.get("processes"))
        if _pr != _row.get("processes"):
            _row["processes"] = _pr
            _fix += 1
        rows.append(_row)
    return rows, _bad, _fix


# ★ 2026-11-10：AI 三级层级契约的**落地**（275G11C18.dwg 实测真因）
# ---------------------------------------------------------------------
# 模型其实完全按 bom_schema.md 给了 level 0/1/2 + parent（缓存原文可查），
# 但旧链路只把 comps 拍成一堆平级 parts：assemblies 恒为空，而
# `_clean_ghost_parents` 的判据「parent 值同时是某个部件的 name 且不是 assembly
# → 部件不能当父」把 5 行 parent 全清空 → 落库 level=1/node_type=P、部件 0 个。
# 也就是说：**不是模型没输出结构，是输出契约没有被翻译成内部结构**。
# 本函数把「被 level=2 行引用的 level=1 结构行」提升为显式 assembly，
# 并告诉调用方把这些本体行从 parts 移出（避免同名两层，与
# attach_materials_to_parts 的「本体提升」同口径）。
# ⚠ 闸门很紧：只在完整三级 + parent 全部指向数组内真实名字时才启用，
#   其余图纸（二级树 / 无 parent / 属性块直读）逐字段保持旧行为，零回归面。
def ai_structural_assemblies(comps, log=None):
    """AI 输出 comps → (assemblies, drop_names, applied)。

    assemblies —— level=1 结构行提升出的部件清单（node_type='A'）；
    drop_names —— 应从 parts 移除的同名本体行；
    applied    —— 是否命中闸门（False 表示不适用，调用方必须原样放行）。
    """
    rows = [r for r in (comps or []) if isinstance(r, dict)]
    by_level = {}
    for r in rows:
        lv = _ai_level_int(r.get("level"))
        if lv is not None:
            by_level.setdefault(lv, []).append(r)
    # ① 必须同时存在 产品(0) / 上层部件(1) / 子部件(2) 三层
    # ★ 判据保持原样（0/1/2 三层齐全才启用），避免扩大闸门带来回归；
    #   只是把「缺哪层」说出来。
    if not (by_level.get(0) and by_level.get(1) and by_level.get(2)):
        if log is not None:
            _miss = [str(l) for l in (0, 1, 2) if not by_level.get(l)]
            log.append("[cad·AI] 三级层级契约未命中：缺少 level=%s 行（现有 %s）"
                       "→ 不提升部件，整棵树会没有部件层"
                       % ("/".join(_miss),
                          "、".join("level%s×%d" % (k, len(v))
                                   for k, v in sorted(by_level.items())) or "空"))
        return [], set(), False
    names = {str(r.get("name") or "").strip() for r in rows}
    names.discard("")
    non_root = list(by_level[1]) + list(by_level[2])
    # ② 所有非根行的 parent 非空，且指向本数组里真实存在的一行
    #    （不存在的父名 = 模型编的，整份契约作废，绝不提升）
    _orphan = [str(r.get("name") or "?").strip()[:12] for r in non_root
               if str(r.get("parent") or "").strip() not in names]
    if _orphan:
        if log is not None:
            log.append("[cad·AI] 三级层级契约未命中：%d 行 parent 指向不存在的父名"
                       "（模型编的名，不会替它猜）→ 不提升部件：%s"
                       % (len(_orphan), "、".join(_orphan[:6])
                          + ("…" if len(_orphan) > 6 else "")))
        return [], set(), False
    lv1_names = {str(r.get("name") or "").strip() for r in by_level[1]}
    # ③ 至少一行 level=2 指向某个 level=1 —— 证明这是真树，不是碰巧填了 level
    if not any(str(r.get("parent") or "").strip() in lv1_names for r in by_level[2]):
        if log is not None:
            log.append("[cad·AI] 三级层级契约未命中：没有一条 level=2 行的 parent "
                       "指向 level=1 行（%d 个部件名都对不上任何一个部件）"
                       "→ 不提升部件" % len(lv1_names))
        return [], set(), False

    # ★ 2026-11-12 缺陷修复（用户实报「275G11C18 解析后 BOM 缺失部件」的真因）：
    #   **没有真子件的 level=1 行不得提升为部件。**
    #   实测该图模型输出 9 条 comps，其中 4 条 level=1 里只有 1 条（201材料折型展开）
    #   真有子件；另外 3 条（顶板 / 底板 / 不带灯层板）模型把**同一个板件写了两遍**：
    #      {level:1, name:顶板, parent:定制壁龛}
    #      {level:2, name:顶板, parent:顶板}   ← parent 指向自己，是自环，不是子件
    #   旧实现把这 3 条也提成 assembly 并加进 drop_names：
    #     · 提成 assembly → 从 parts 移出 → 变成一个**0 子件空容器**，金额 0、不可见；
    #     · 且同名同规格的 level=2 那行在 `_cad_parts_from_ai` 防呆① 已被判重复丢弃
    #       → **该板件在 parts 和 assemblies 里都不复存在**。
    #   实测结果：9 条 comps → 落库只剩 2 行（定制壁龛 + 侧板/背板组合件），
    #   顶板/底板/不带灯层板三个真实板件整批消失。
    #   判据：「真子件 = level=2 且 parent 指向它 且 名字不等于它自己」（排除自环）。
    #   0 真子件的 level=1 行 = 模型把叶子件误标的层级，**当部件保留**最安全
    #   （宁可多一行部件，绝不把板件变成空部件）。
    _real_kids = {}
    for r in by_level[2]:
        _p = str(r.get("parent") or "").strip()
        _n = str(r.get("name") or "").strip()
        if _p and _p != _n:                    # 自环（顶板 → 顶板）不算子件
            _real_kids.setdefault(_p, []).append(_n)

    out, drop = [], set()
    _kept_leaf = []
    for r in by_level[1]:
        nm = str(r.get("name") or "").strip()
        if not nm or nm in drop:
            continue
        if not _real_kids.get(nm):
            # 模型把叶子件标成了 level=1 → 不提层，继续当部件（绝不造空部件）
            _kept_leaf.append(nm)
            continue
        drop.add(nm)
        code = str(r.get("code") or "").strip()
        # part_no 绝不能留空：group_parts_by_assembly 会把「在 assemblies 里但
        # part_no 为空」的部件当占位符删掉，部件随之并进「未分类」→ 树塌平。
        out.append({
            "name": nm,
            "part_no": code or nm,
            "qty": r.get("qty") or 1,
            "parent": "",                 # 顶层部件，直接挂产品节点下
            "category": "部件",
            "node_type": "A",
            "level": 1,
            "make_type": str(r.get("make_type") or "自制").strip() or "自制",
            "material": str(r.get("material") or "").strip(),
            "spec": str(r.get("spec") or "").strip(),
            "unit": str(r.get("unit") or "件").strip() or "件",
            "processes": list(r.get("processes") or []),
            "remark": str(r.get("remark") or "").strip(),
            "_ai_structural": True,
            "detail": "AI 层级契约：level=1 结构行提升为部件节点（程序口径，可人工改）",
        })
    if log is not None and out:
        log.append("[cad·AI] 三级层级契约命中 → 提升 %d 个部件：%s"
                   % (len(out), "、".join(a["name"] for a in out)))
    if log is not None and _kept_leaf:
        log.append("[cad·AI] %d 条 level=1 行无真子件（模型把叶子件标成了部件层，"
                   "或子件 parent 指向自身）→ 不提层，保留为部件：%s"
                   % (len(_kept_leaf), "、".join(_kept_leaf)))
    return out, drop, True


def ai_flat_assemblies(comps, product_name="", log=None):
    """AI 只给「扁平 parent 表」（没有任何 level 字段）时，从 parent 反推部件级。

    背景（用户口径 2026-11-20「产品下面要有上下柜、层板这些部件」）：
      `ai_structural_assemblies` 的三级契约要求 level 0/1/2 齐全；而 VLM 经常
      只返回 name/part_no/parent 三列、不写 level。旧链路此时 assemblies=0，
      上柜/下柜两条结构行被当普通部件，`_clean_ghost_parents` 又把 parent 当
      「部件名冒充父」清空 → 整棵树塌平，产品下面直接挂 20 个部件。
    本函数只做**确定性的结构提升**，不猜名、不造行：
      · 前提：一行 level 都没有（有 level 就交给三级契约，绝不抢）；
      · 被别的行 parent 指向的那一行 = 部件（真子件数 ≥1，且 parent ≠ 自己）；
      · parent 为空的唯一一行 = 产品根，绝不当部件；
      · 部件本体行从 parts 移出（drop_names），避免同一名字出现两层。

    返回 (assemblies, drop_names, applied)。
    """
    rows = [r for r in (comps or []) if isinstance(r, dict)]
    if not rows:
        return [], set(), False
    if any(_ai_level_int(r.get("level")) is not None for r in rows):
        return [], set(), False                      # 有 level → 走三级契约，不抢
    refs = {}
    for r in rows:
        _p = str(r.get("parent") or "").strip()
        _n = str(r.get("name") or "").strip()
        if _p and _n and _p != _n:
            refs.setdefault(_p, []).append(_n)
    if not refs:
        return [], set(), False
    by_name = {}
    for r in rows:
        nm = str(r.get("name") or "").strip()
        if nm and nm not in by_name:
            by_name[nm] = r
    # 产品根 = parent 为空的唯一一行（多个顶层行时不敢判断，交给上层）
    _tops = [r for r in rows if not str(r.get("parent") or "").strip()]
    _root_name = str(_tops[0].get("name") or "").strip() if len(_tops) == 1 else ""
    out, drop = [], set()
    for pname, kids in refs.items():
        _kids = [k for k in kids if k != pname]
        if not _kids:
            continue                                 # 只有自环，不是部件
        r = by_name.get(pname)
        if r is None:
            continue                                 # 父名不在本表里（外部父），不造节点
        if _root_name and pname == _root_name:
            continue                                 # 产品根不下沉为部件
        if product_name and pname == str(product_name).strip():
            continue
        drop.add(pname)
        code = str(r.get("part_no") or r.get("code") or "").strip()
        out.append({
            "name": pname,
            "part_no": code or pname,
            "qty": r.get("qty") or 1,
            "parent": "",
            "category": "部件",
            "node_type": "A",
            "level": 1,
            "make_type": str(r.get("make_type") or "自制").strip() or "自制",
            "material": str(r.get("material") or "").strip(),
            "spec": str(r.get("spec") or "").strip(),
            "unit": str(r.get("unit") or "件").strip() or "件",
            "processes": list(r.get("processes") or []),
            "remark": str(r.get("remark") or "").strip(),
            "_ai_structural": True,
            "_flat_parent": True,
            "detail": "AI 扁平 parent 表：被 2 级行引用的父名提升为部件（程序口径，可人工改）",
        })
    if log is not None and out:
        log.append("[cad·AI] 扁平 parent 表 → 从父名反推 %d 个部件：%s"
                   "（模型没给 level，部件层级不再丢失）"
                   % (len(out), "、".join(a["name"] for a in out)))
    return out, drop, bool(out)


def merge_structural_assemblies(ai_asms, grouped_asms):
    """合并「AI 结构部件」与「材质归组按 parent 生成的部件」，**AI 行优先**。

    为什么优先级有讲究：两者同名（都是壁龛主体）时，若让归组行占住名字，
    带 `_ai_structural` 豁免标记的那条会被去重掉；而归组行没有 product/图号归属，
    随后在 cad_recognize 的 orphan assembly 清理里被当孤儿丢弃 → 部件重新归零。
    """
    ai_names = {str(a.get("name") or "").strip() for a in (ai_asms or [])}
    return list(ai_asms or []) + [a for a in (grouped_asms or [])
                                  if str(a.get("name") or "").strip() not in ai_names]


def _ai_semantic_impl(prepared, cfg=None, image_path=None, max_contours=20, known=None,
                      freecad_geom=None, images=None, cad_merge=False, skill_prompt="",
                      confirmed_samples=None, use_llm_friendly=False,
                      _text_prebuilt=None, _vision_prebuilt=None, extra_context="",
                      vision_primary_override=None, deadline=None):
    """③ AI 语义推理层实现：payload 构建 → 喂图 → VLM 调用 → JSON 解析。

    ★ 2026-10-29 算法优化：新增 _text_prebuilt + _vision_prebuilt 参数——逐帧 VLM
      场景下由调用方先调 _ai_build_text_content 预构建一次，再把 text content 传入
      本函数，省掉 N-1 次 payload 重算。不传则行为与原来完全一致（整图合并路径零改动）。
    """
    cfg = cfg or {}
    if not cfg.get("base_url") or not cfg.get("model"):
        return {"ok": False, "reason": "未配置 VLM base_url/model（DeepSeek 或百炼）",
                "components": []}
    if _text_prebuilt is not None:
        # 预构建路径：连同每个 item 一起浅拷贝 —— 下方会往 content[0]["text"] 追加
        # 「随附 N 张图」提示，直接改共享 item 会让预构建内容在 N 个产品间越滚越长。
        content = [dict(it) for it in _text_prebuilt]
        vision_primary = bool(_vision_prebuilt)
    else:
        # 原位构建路径（整图合并等单调用场景，行为零改动）
        _has_img = bool(images) or bool(image_path and os.path.isfile(image_path))
        content, vision_primary = _ai_build_text_content(
            prepared, cfg=cfg, known=known,
            cad_merge=cad_merge, skill_prompt=skill_prompt,
            confirmed_samples=confirmed_samples, use_llm_friendly=use_llm_friendly,
            has_images=_has_img, log_payload=True,
            vision_primary_override=vision_primary_override)
    # ★ 2026-10-31：逐产品上下文（这批图属于同一产品 / 一次性合并输出）插在
    #   主载荷与图之间 —— 让模型「先看清归属，再看图」，而不是读完全部图才被告知。
    if extra_context:
        content.insert(1, {"type": "text", "text": str(extra_context).strip()})
    # ★ 2026-10-14：逐张附加图纸图（image_path 与 images 去重），
    #   让模型**看见图纸**再分析 —— 图号/规格/工序/技术要求都从图面上读，
    #   不再依赖「标题栏在哪个坐标」的确定性猜测（画法一变位置就失效）。
    _requested = ([str(image_path)] if image_path else []) + [str(p) for p in (images or []) if p]
    _missing = [p for p in _requested if not os.path.isfile(p)]
    if _missing:
        return {"ok": False, "components": [], "reason": "图像文件缺失，停止不完整读图",
                "image_audit": {"requested": len(_requested), "missing": _missing}}
    _imgs = list(dict.fromkeys(_requested))
    _n_path_dup = len(_requested) - len(_imgs)
    # ★ 2026-11-09（D6）：按内容 sha1 去重 —— 同内容的「重复帧」不再编码两遍。
    #   逐帧路径尤其常见（一个产品的两个立面被切成两个近乎相同的图框）。
    #   整图合并路径也适用（明细/详图被复用），且零风险（只合并字节全同的图）。
    _imgs, _n_dup = _dedup_images_by_hash(_imgs)
    _n_dup += _n_path_dup
    # ===== ★ 2026-10-16 提速：喂图「限量 + 降采样 + 计时」 =====
    #   【实测事故】A项目图纸-V4（32 个图框）单次解析 726s：
    #     32 张图框 PNG 最长边 4087~10637px，单张最大仅 1.2MB —— 全部低于
    #     image_utils.DEFAULT_MAX_BYTES(3MB)，旧的「按字节数压缩」一张都不压，
    #     base64 后总请求体 22MB。模型视觉编码器按 patch 切图、token 数 ∝ 像素面积，
    #     预填充就要几分钟 → 180s 超时 × 3 次重试 ≈ 546s，占掉总耗时的 3/4。
    #   【算法】两步降规模，画质/可读性不降（明细表文字仍清晰）：
    #     ① 限量：按图幅面积降序取 Top-N（大图框=总装图/主视图，信息密度最高）；
    #     ② 降采样档位：默认 0=原图直传（2026-10-19 用户口径），vlm.ai_img_max_side
    #        可覆盖；总像素超 1 亿自动退 2400px 防御档。
    _t0 = time.time()
    # ★ 注意不能用 `or`：0 是合法显式值（原图直传），`cfg.get(..) or 默认` 会把 0 吞成旧档
    _raw_side = cfg.get("ai_img_max_side")
    try:
        _max_side = AI_IMG_MAX_SIDE if _raw_side in (None, "") else max(0, int(_raw_side))
    except (TypeError, ValueError):
        _max_side = AI_IMG_MAX_SIDE
    _max_cnt = max(0, int(cfg.get("ai_img_max_count") or AI_IMG_MAX_COUNT))
    _imgs, _n_drop = _select_images_for_ai(_imgs, _max_cnt)
    # 原图直传防御阀：总像素超 1 亿（≈6 张 4000×4200）时单次调用预填充会爆炸
    # （2026-10-16 实测 32 张原图 726s）→ 自动退 2400px 档（明细栏文字仍可辨）。
    # 仅在用户**没显式配置** ai_img_max_side 时生效，尊重显式配置。
    _auto_degraded = False
    if _max_side == 0 and _raw_side in (None, "") and _imgs:
        _tot_px = 0
        for _p in _imgs:
            try:
                from PIL import Image as _PILImage
                with _PILImage.open(_p) as _im0:
                    _tot_px += int(_im0.size[0]) * int(_im0.size[1])
            except Exception:                                # noqa: BLE001
                pass
        if _tot_px > 100_000_000:
            _max_side = 2400
            _auto_degraded = True
    _raw_px = cfg.get("ai_img_max_pixels")
    try:
        # None/"" → 走 image_utils.DEFAULT_MAX_PIXELS（2400 万，doubao-seed
        # 3600 万上限留余量）；0 → 显式不设限（原图直传）。
        _max_pixels = None if _raw_px in (None, "") else max(0, int(_raw_px))
    except (TypeError, ValueError):
        _max_pixels = None
    _n_bytes = 0
    _manifest = []
    from common.image_utils import image_part_manifest
    for _p in _imgs:
        try:
            _part = _img_part(_p, max_side=_max_side, max_pixels=_max_pixels)
            _entry = image_part_manifest(_part, _p)
            _entry["image_index"] = len(_manifest) + 1
            _map_path = _p + ".map.json"
            if os.path.isfile(_map_path):
                try:
                    with open(_map_path, encoding="utf-8") as _mf:
                        _mapping = json.load(_mf)
                    _entry["coordinateSpace"] = "source_dxf_drawing_units"
                    _entry["bounds"] = _mapping.get("bounds")
                    _source_map = _mapping.get("cadToPixel")
                    if _source_map:
                        from PIL import Image
                        with Image.open(_p) as _original:
                            _ow, _oh = _original.size
                        _kx, _ky = _entry["width"] / _ow, _entry["height"] / _oh
                        _a, _b, _c, _d, _tx, _ty = _source_map
                        _entry["sourceCadToPixel"] = _source_map
                        _entry["cadToPixel"] = [_a*_kx, _b*_ky, _c*_kx, _d*_ky, _tx*_kx, _ty*_ky]
                except (OSError, ValueError):
                    _entry["mapping_warning"] = "图片坐标映射文件无效"
            content.append({"type": "text", "text": "图像身份（只用于归属核对）："
                            + json.dumps(_entry, ensure_ascii=False)})
            content.append(_part)
            _manifest.append(_entry)
            _n_bytes += _entry["bytes"]
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "components": [], "reason":
                    "图像编码失败，停止不完整读图：%s: %s" % (type(exc).__name__, str(exc)[:200]),
                    "image_audit": {"requested": len(_requested), "encoded": len(_manifest)}}
    _image_audit = {"requested": len(_requested), "sent": len(_manifest),
                    "duplicates_removed": _n_dup, "excluded_by_limit": _n_drop,
                    "complete": _n_drop == 0, "images": _manifest}
    if _n_drop:
        return {"ok": False, "components": [], "needs_review": True,
                "reason": "配置的图片张数上限会遗漏 %d 张图，停止不完整读图；请分批或提高 ai_img_max_count" % _n_drop,
                "image_audit": _image_audit}
    _shrink_s = time.time() - _t0
    if _imgs:
        _side_txt = "原图直传" if _max_side == 0 else "最长边≤%dpx" % _max_side
        if _auto_degraded:
            _side_txt += "（总像素超 1 亿防御阀 → 自动降档）"
        if _max_pixels is None:
            from common.image_utils import DEFAULT_MAX_PIXELS as _DP
            _max_pixels = _DP
        _px_txt = ("单图≤%d万像素（超限内存降采样）" % (_max_pixels // 10000)
                   if _max_pixels else "单图像素不设限")
        _emit("[cad·AI] 喂图 %d 张（限 %d，剔 %d%s）%s，%s，载荷 %.2fMB，"
              "预处理 %.1fs" % (len(_imgs), _max_cnt, _n_drop,
                                "，含重复去重 %d" % _n_dup if _n_dup else "",
                                _side_txt, _px_txt, _n_bytes / 1048576.0, _shrink_s))
    if len(_imgs) > 1:
        content[0]["text"] += ("\n\n⚠ 随附 %d 张图纸图（按图框/视图切出），请逐张读："
                               "拼在一起看完整 BOM，不要只描述第一张。" % len(_imgs))
    try:
        _emit("[cad·AI] 🚀 调用 VLM（%s），超时 %ds …"
              % (cfg.get("model") or "?", cfg.get("ai_timeout_main", AI_TIMEOUT_MAIN)))
        _t0_ai = time.time()
        # ★ 2026-11-09（D5）：逐帧路径（_text_prebuilt 非空 + extra_context 存在）
        #   才开启前缀缓存下沉 —— 这一类调用的 content[0] 在 N 帧间**逐字节相同**，
        #   挪进 system 后正好成为可命中的长前缀；整图合并单调用挪了没收益。
        _use_prefix = bool(_text_prebuilt is not None and extra_context)
        res = _ai_chat_with_degrade(cfg, content, deadline=deadline,
                                    cache_prefix=_use_prefix)
        _image_audit["transmission"] = res.get("_transmission_audit")
        _emit("[cad·AI] ✅ VLM 返回（耗时 %.1fs，模型 %s）"
              % (time.time() - _t0_ai, cfg.get("model") or "?"))
    except InterruptedError:
        raise                                            # 2026-10-21：取消必须上抛
    except Exception as e:                               # noqa: BLE001
        return {"ok": False, "reason": "AI 调用失败：%s: %s" % (type(e).__name__, e),
                "components": []}
    try:
        txt = res["choices"][0]["message"]["content"]
    except Exception:
        # vLLM 出错时返回 {"error": {...}} 而非 choices —— 把服务端原话带进原因，
        # 否则日志只有一句「结构异常」，分不清是该查模型还是查图纸。
        _err = ""
        try:
            _err = str((res or {}).get("error") or "")[:200]
        except Exception:
            _err = ""
        return {"ok": False,
                "reason": "AI 返回结构异常" + (("（服务端：%s）" % _err) if _err else ""),
                "components": []}
    # 兼容三种返回：{"components":[...]} / {"rows":[...]} / 裸 JSON 数组
    txt_s = (txt or "").strip()
    # ★ 2026-10-19：贪婪正则从第一个 { 匹配到最后一个 } —— 模型写在 JSON 前后的
    #   说明文字里只要含一个 } 就连带吞入 → 必解析失败 → 0 部件（「非 JSON 错误」高发）。
    #   现改用配平扫描提取（围栏/解释/截断全兼容），见 _extract_json_region。
    data, _how = _extract_json_region(txt_s)
    if data is None and txt_s:
        # 修复轮：把模型自己写的内容回喂，只许整理格式不改数据（纯文本，几秒一轮）。
        # 原口径这里直接判死；实测围栏+解释、尾随逗号、对象被截断都能一轮救回。
        _emit("[cad·AI] 返回非合法 JSON → 修复轮（整理格式，数据不改）")
        try:
            data, _how = _repair_json_round(cfg, txt_s)
        except Exception as _re2:                     # noqa: BLE001
            _emit("[cad·AI] 修复轮失败（%s: %s）"
                  % (type(_re2).__name__, str(_re2)[:80]))
            data = None
    if data is None:
        if _is_empty_json_answer(txt_s):
            # 空容器是模型给出的**合法答案**（本图没有可补的部件），不是解析事故。
            # 仍按未命中返回 —— 保留上层「有旧缓存就回退」这层安全网，只把原因说清楚。
            _emit("[cad·AI] 模型返回空结果（[]/{}）：判定本图无新增部件")
            return {"ok": False, "components": [], "raw": txt_s[:800],
                    "empty_answer": True,
                    "reason": "模型返回空结果（[]/{}，判定本图无新增部件）"}
        return {"ok": False, "reason": "AI 未返回可解析的 JSON（已试修复轮）",
                "raw": txt_s[:800], "components": []}
    if _how == "salvaged":
        print("[cad] ⚠ 模型输出不完整，已抢救解析（建议调大 max_tokens）")
    if isinstance(data, list):
        comps = data
    else:
        comps = (data.get("components") or data.get("rows")
                 or data.get("parts") or data.get("bom") or [])
    if not isinstance(comps, list):
        return {"ok": False, "reason": "AI 返回的 components 不是数组",
                "raw": txt_s[:800], "components": []}
    # ★ 2026-11-09：输出结构归一 —— 键齐全 / 类型 / 枚举对齐提示词契约。
    comps, _n_bad, _n_fix = _normalize_ai_comps(comps)
    if comps or _n_bad:
        _emit("[cad·AI] 结构归一：%d 行（剔除非对象 %d 行，补/改字段 %d 处）"
              % (len(comps), _n_bad, _n_fix))
    # ★ 2026-10-16 合并工序：cad_merge 时模型应顺带返回 enrich（数据补全）；
    #   解析不到 / 非 dict 一律置 None → 上层回退旧 _ai_supplement_bom + _ai_read_frames。
    enrich = None
    if cad_merge and isinstance(data, dict):
        _e = data.get("enrich")
        if isinstance(_e, dict):
            enrich = _e
    return {"ok": True, "components": comps, "raw": txt_s[:2000],
            "mode": "vision_primary" if vision_primary else "fill_gap",
            "enrich": enrich, "image_audit": _image_audit,
            "needs_review": bool(_n_drop)}


# ==========================================================================
# ②e 文字栅格回退：标题栏不是属性块时，用「标签位置 + 右邻值」定位
# ==========================================================================
# 为什么必须有这一层（2026-10-11 用户拿 001(1).dwg 追问）：
#   有一大类图纸（ZINUS 这类英文/外单图）的标题栏**不是 ATTRIB 属性块**，而是用线和
#   散文字「画」出来的：左侧是字段名（TITLE: / DWG. / DATE: / SCALE: / CLIENT:），
#   右侧紧邻就是值。实测 001(1).dwg：
#     · 带属性 INSERT = 0 个  → ②b 属性块主路径（extract_block_attributes）直接 0 行
#     · 检出图框块     = 0 个  → ②d 按图框切我们也做不了
#     · 但独立文字有 1296 条、标签锚点 28 组（“TITLE”出现 28 次）= **28 张拼版图纸**
#   → 必须有一条不依赖属性块、不依赖图框块的**文字栅格**切分路径。
#
# ★ 本层是**确定性**的，不需要 AI 定位：
#     字段名字有限且已知（中英双语），值与标签的相邻关系是画图写死的（CAD 排版不会
#     把 CLIENT 的值画到另一张图上）。用「标签 → 右侧最近的非标签文字」即可 100% 命中。
#     AI 定位反而会把 A 图的 SUPPLIER 张冠李戴给 B 图 —— 坐标是确定性的，何必拿概率换。
#     只有当**连字段名都前所未见**（陌生外文的自定义栏）时，才轮到 AI 兜底。
_TEXT_LABEL_MAP = (
    ("drawing_no", ("dwg no", "dwg.no", "dwg", "drawing no", "drawingno", "drawing",
                    "图号", "代号", "件号", "部件号", "sht no", "sheet no", "part no", "no")),
    ("name", ("title", "name", "part name", "description", "图名", "名称", "品名", "标题", "部件名称")),
    ("client", ("client", "customer", "project", "客户", "工程项目", "项目名称")),
    ("date", ("date", "日期", "制图日期")),
    ("scale", ("scale", "比例")),
    ("sheet", ("sht", "sheet", "页码", "页数", "第页")),
    ("material", ("material", "matl", "mat", "材料", "材质")),
    ("qty", ("qty", "quantity", "数量", "件数")),
    ("remark", ("remark", "note", "备注", "说明")),
    ("surface_treatment", ("surface", "finish", "surface treatment", "表面处理", "处理")),
    ("weight", ("weight", "wt", "重量")),
    ("drawn_by", ("drawn by", "drawn", "design", "设计", "制图")),
    ("approved_by", ("approved by", "approved", "check", "checked", "审核", "批准")),
)


# 「只看字段名不出值」时用于排优先级：DWG 号优先于裸 No（后者常是页码）
_DRAWNO_PREF = ("dwg no", "dwg.no", "dwg", "drawing no", "drawingno", "drawing", "图号", "代号")


def _text_label_field(s):
    """把一条短文字判定为「字段名」，返回标准字段名；不是字段则 ""。"""
    t = re.sub(r"[\s:：\.。、,，\-_（）()\[\]]+", "", str(s or "")).strip().lower()
    if not t or len(t) > 20:
        return ""
    for field, kws in _TEXT_LABEL_MAP:
        for k in kws:
            kk = re.sub(r"[\s:：\.。、,，\-_（）()\[\]]+", "", k).lower()
            if not kk:
                continue
            # 短 key（≤4 字符，如 no/dwg/date）必须整体精确命中，否则 No 会抢走 Note
            if len(kk) <= 4:
                if t == kk:
                    return field
            elif t.startswith(kk) or kk in t:
                return field
    return ""


# 「宁缺毋滥」校验：按字段类型判定一个值**像不像**这个字段该有的样子。
#   为什么必须有：实测确定性版把「比例=ZINUS」、AI 版把「图号=1 / 客户=SBF-STR-1」都塞进来了 ——
#   位置相邻 ≠ 语义正确。错值比空值危险得多（会直接进 BOM 与报价），所以宁可留空标缺。
_FV_PAT = {
    "date": re.compile(r"\d{4}\s*[./\-年]\s*\d{1,2}\s*[./\-月]?\s*\d{0,2}"),
    "scale": re.compile(r"^\d+(?:\.\d+)?\s*[:：/]\s*\d+(?:\.\d+)?$|^\d+(?:\.\d+)?%?$"),
    "qty": re.compile(r"^\d+(?:\.\d+)?$"),
    "weight": re.compile(r"^\d+(?:\.\d+)?\s*(kg|g|t|KG|KG)?$", re.I),
}


def _field_value_ok(field, value):
    """值是不是「像」这个字段：不像就当没抽到（留空），绝不硬塞。"""
    v = str(value or "").strip()
    if not v or len(v) > 60:
        return False
    p = _FV_PAT.get(field)
    if p is not None and not p.search(v):
        return False
    if field == "drawing_no":
        if len(v) < 3:                                   # 纯 1~2 位数字不是图号
            return False
        if not (re.search(r"[A-Za-z一-龥]", v) or re.fullmatch(r"\d{3,}", v)):
            return False
    if field in ("name", "client", "material", "remark", "surface_treatment"):
        if re.fullmatch(r"[\d\W_]+", v):                # 纯数字/纯符号
            return False
        if re.fullmatch(r"\d{1,2}", v):
            return False
    return True


def _ai_assign_text_fields(cfg, unresolved):
    """AI 兜底：**只做值的归属判断，绝不做定位**（定位已由坐标确定性完成）。

    用在哪：某个字段名右边排着好几个候选文字，规则排不出哪个才是它的值
    （实测 001(1).dwg 的 CLIENT 全军覆没就是卡在这 —— 值不在紧邻位）。
    做法：喂给模型「字段名 + 它附近**尚未被认领**的候选值(带相对坐标 dx/dy)」，
    让它从候选里挑一个。**不许凭空造值** —— 模型只能选候选，不能返回候选以外的字符串。

    unresolved = [{i, label, x, y, candidates:[{text, dx, dy}]}]
    返回 {i: value}；未配置/失败/模型乱答 → 空 dict（主逻辑照样返回已确定的部分）。
    """
    cfg = cfg or {}
    if not unresolved or not cfg.get("base_url") or not cfg.get("model"):
        return {}
    for u in unresolved:
        u["candidates"] = (u.get("candidates") or [])[:8]
    task = (
        "下面是 CAD 图纸里「画出来的标题栏」：左侧是字段名，右侧是它的值。"
        "程序已按坐标确定了字段名的位置，但有些字段名旁边排着多个候选文字，"
        "分不清哪个才是它的值。请你只做这一件事：给每个字段从它的候选里挑一个最合适的值。\n\n"
        "输入：[{i, label(字段名), candidates:[{text, dx, dy}]}]"
        "，dx/dy 是候选相对字段名的位移（dx>0=在右，dy>0=在上；单位与图纸一致）。\n\n"
        "输出：JSON 数组，形如 [{\"i\":0,\"value\":\"ZINUS\"}]。\n"
        "硬规则：\n"
        "1) value 必须**原样照抄**某个候选的 text，一个字都不能改，更不能凭空造；\n"
        "2) 判断依据优先看同行对齐（|dy| 最小的优先），再看最近（dx 最小）；\n"
        "3) 字段名是 DATE 就选日期格式的值，SCALE 选比例(如 1:1)，CLIENT 选客户名，"
        "   TITLE/NAME 选部件名，DWG/No 选图号；\n"
        "4) 拿不准就**不要输出**这一条，别硬猜；\n"
        "5) 只输出 JSON 数组，不加解释、不加围栏。")
    try:
        res = _vlm_chat(cfg, [{"role": "system",
                               "content": "你是 CAD 图纸结构化助手。只输出 JSON 数组。"},
                              {"role": "user",
                               "content": task + "\n\n待判定字段：\n" +
                               json.dumps(unresolved, ensure_ascii=False)}],
                        timeout=120, max_tokens=2048)
        txt = (res.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    except Exception:
        return {}
    # ★ 2026-10-19：与主提取同口径 —— 配平扫描提取，围栏/解释文字不再误伤
    #   （旧贪婪正则从第一个 [ 匹配到最后一个 ]，模型多写一句解释就整批丢 → {}）。
    _d, _how = _extract_json_region(txt)
    arr = _d if isinstance(_d, list) else None
    if not arr:
        return {}
    allowed = {}
    unresolved_lb = {}
    for u in unresolved:
        allowed[int(u.get("i") or -1)] = {str(c.get("text") or "") for c in u.get("candidates") or []}
        unresolved_lb[int(u.get("i") or -1)] = str(u.get("field") or "")
    out = {}
    for it in arr:
        if not isinstance(it, dict):
            continue
        try:
            i = int(it.get("i"))
        except Exception:
            continue
        v = str(it.get("value") or "").strip()
        # ★ 双重把关：① 必须是候选之一（杜绝幻觉）；② 必须像这个字段（杜绝乱填）
        if i in allowed and v in allowed[i]:
            lb = unresolved_lb.get(i)
            if lb and _field_value_ok(lb, v):
                out[i] = v
    return out


def extract_text_sheets(dxf_path, radius=None, ai_cfg=None):
    """文字栅格回退：从「画出来的标题栏」里抽出每张图纸的身份（图号/名称/客户/日期/比例…）。

    适用于属性块为 0、图框块为 0 的那类图纸（外单/英文图、手写传承)。
    三步：
      ① 认字段名：短文字且命中 _TEXT_LABEL_MAP（中英双语）；
      ② 找它右边的那个值（同一行 band 内、最近的非标签文字；右边没有就看正下方）；
      ③ 以「名称(TITLE/名称)」类标签为锚，按半径聚类 → 一簇 = 一张图纸。

    返回 [{drawing_no, name, client, date, scale, sheet, material, qty, remark,
           surface_treatment, weight, anchor:[x,y], fields:{原始字段:值}}]，按坐标排序。
    """
    if not dxf_path or not os.path.exists(dxf_path):
        return []
    _p = resolve_dxf(dxf_path)          # ★ .dwg → DXF（否则 ezdxf 直接抛，静默返回空）
    if not _p:
        return []
    try:
        import ezdxf
        doc = ezdxf.readfile(_p)
    except Exception:
        return []

    items = []
    try:
        for e in doc.modelspace():
            if e.dxftype() not in ("TEXT", "MTEXT"):
                continue
            try:
                s = e.plain_text() if e.dxftype() == "MTEXT" else (e.dxf.text or "")
            except Exception:
                s = ""
            s = str(s or "").strip()
            if not s:
                continue
            try:
                x, y = float(e.dxf.insert.x), float(e.dxf.insert.y)
                h = float(e.dxf.height) or 0.0
            except Exception:
                continue
            items.append({"x": x, "y": y, "h": h, "text": s,
                          "field": _text_label_field(s)})
    except Exception:
        return []
    if not items:
        return []

    # ★ 容差基准必须用「标签自身的字高」，不能用全图中位数 —— 这是本函数最容易踩的坑：
    #   本图全图字高中位数只有 4.64（大量尺寸标注在 1~5），而标题栏标签字高是 28。
    #   若用全图中位数 → 取值窗口被压到 ~185，可真正的 TITLE 值却画在右边 301 处，
    #   直接取不到；反过来若把窗口开到能装下 301，又会顺手把邻图的 ZINUS 抓进来。
    labels = [it for it in items if it["field"]]
    if not labels:
        return []
    lb_hs = [it["h"] for it in labels if it["h"] > 0]
    h_lb = (sorted(lb_hs)[len(lb_hs) // 2] if lb_hs else 1.0) or 1.0

    # ① 构造候选：【标签 → 其右侧(或正下方)的非标签文字】，容差按该标签自身字高缩放
    cands = []
    for li, lb in enumerate(labels):
        hh0 = max(lb["h"] or h_lb, 1.0)
        for vi, it in enumerate(items):
            if it["field"]:                       # 另一个标签不能当值
                continue
            dx = it["x"] - lb["x"]
            dy = it["y"] - lb["y"]
            hh = max(lb["h"] or h_lb, it["h"] or h_lb, 1.0)
            if 0 <= dx <= 20.0 * hh and abs(dy) <= 1.8 * hh:
                # 同一行右侧：越近越像它的值（dy 偏移权重加倍，优先同行对齐的）
                cands.append((dx + 2.0 * abs(dy), li, vi))
            elif abs(dx) <= 8.0 * hh0 and 0 < (lb["y"] - it["y"]) <= 4.0 * hh0:
                # 正下方（双层标题栏常见）：优先级低于同行右侧，故加惩罚
                cands.append((2.0 * (lb["y"] - it["y"]) + abs(dx) + 5000.0, li, vi))
    if not cands:
        return []
    cands.sort(key=lambda c: c[0])

    # ★ 一一对应全局贪心：一个值只能被**离它最近**的那个字段拿走，用完即止。
    #   不互斥就会「多个标签抢同一个值」——实测 SCALE: 把客户名 ZINUS 抓走，
    #   结果变成 比例=ZINUS、客户=空。按距离从小到大分配，每个值自然归给最贴身的标签。
    used_l, used_v, pairs = set(), set(), []
    for score, li, vi in cands:
        if li in used_l or vi in used_v:
            continue
        # 相邻只是位置关系，不等于语义对得上（实测 SCALE: 把客户名 ZINUS 当成了比例）。
        # 值不像这个字段就跳过，把名额留给下一个候选。
        if not _field_value_ok(labels[li]["field"], items[vi]["text"]):
            continue
        used_l.add(li)
        used_v.add(vi)
        pairs.append({"field": labels[li]["field"], "value": items[vi]["text"],
                      "label": labels[li]["text"],
                      "x": labels[li]["x"], "y": labels[li]["y"]})

    # ①b 规则排不出的字段（如 CLIENT 值不在紧邻位）→ **可选** AI 归属兜底。
    #     只把「还没被认领的候选值 + 相对坐标」交给模型挑，模型只能选不能造；
    #     未配置模型则完全跳过，行为与纯确定性一致（默认不走 AI）。
    if ai_cfg:
        unresolved = []
        for li, lb in enumerate(labels):
            if li in used_l:
                continue
            cands = []
            for vi, it in enumerate(items):
                if it["field"] or vi in used_v:
                    continue
                dx, dy = it["x"] - lb["x"], it["y"] - lb["y"]
                if abs(dx) <= 60.0 * h_lb and abs(dy) <= 20.0 * h_lb:
                    cands.append({"text": it["text"], "dx": round(dx, 1), "dy": round(dy, 1)})
            if cands:
                cands.sort(key=lambda c: abs(c["dy"]) + abs(c["dx"]) * 0.5)
                unresolved.append({"i": li, "label": lb["text"], "field": lb["field"],
                                   "x": lb["x"], "y": lb["y"], "candidates": cands})
        for li, val in (_ai_assign_text_fields(ai_cfg, unresolved) or {}).items():
            if 0 <= li < len(labels):
                lb = labels[li]
                pairs.append({"field": lb["field"], "value": val, "label": lb["text"],
                              "x": lb["x"], "y": lb["y"], "_ai": True})

    if not pairs:
        return []

    # ② 归属：把每个 pair 划给**离它最近的那个 TITLE 锚点**（Voronoi 划分）。
    #    为什么不用固定半径聚类：片内标签最远相隔 ~1200，而跨图最近距离 ~3000，
    #    固定半径要么切碎（25×字高=700 实测切成 33 簇，一张标题栏的 NAME/SCALE 被拆开），
    #    要么连错。TITLE 是每张图纸唯一且必有的锚，按最近归属天然把同图字段收拢到一起。
    #    上限 Cap 自适应：取 TITLE 锚点之间的典型间距(中位数最近邻) × 0.6，
    #    超过该距离的 pair 不硬塞给任何 TITLE，单独成簇（保守，不错配）。
    anchors = [p for p in pairs if p["field"] == "name"]
    sheets = []
    if anchors:
        cap = None
        if len(anchors) >= 2:
            nns = []
            for i, a in enumerate(anchors):
                best = min(
                    ((a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2) ** 0.5
                    for j, b in enumerate(anchors) if j != i)
                nns.append(best)
            nns.sort()
            _S = nns[len(nns) // 2]
            cap = _S * 0.6
        for a in anchors:
            sheets.append({"anchor": [a["x"], a["y"]], "_pairs": [a]})
        for p in pairs:
            if p["field"] == "name":
                continue
            best, bd = None, None
            for s in sheets:
                d = ((p["x"] - s["anchor"][0]) ** 2 + (p["y"] - s["anchor"][1]) ** 2) ** 0.5
                if bd is None or d < bd:
                    best, bd = s, d
            if best is not None and (cap is None or bd <= cap):
                best["_pairs"].append(p)
            else:
                sheets.append({"anchor": [p["x"], p["y"]], "_pairs": [p]})
    else:
        # 没有 TITLE 锚点：整图兜底算一张（保守，不凭空拆）
        sheets.append({"anchor": [pairs[0]["x"], pairs[0]["y"]], "_pairs": list(pairs)})

    # ③ 每簇合并成一张图纸的身份（同字段取优先级更高的那个）
    out = []
    for s in sheets:
        fields = {}
        for p in s["_pairs"]:
            f, v = p["field"], str(p["value"] or "").strip()
            if not v:
                continue
            if f not in fields:
                fields[f] = (v, p["label"])
            else:
                # 图号：优先 DWG 系标签，别让裸 "No:"（常是页码）抢了位
                if f == "drawing_no":
                    cur_label = str(fields[f][1] or "").lower()
                    new_label = str(p["label"] or "").lower()
                    cur_good = any(k in cur_label for k in _DRAWNO_PREF)
                    new_good = any(k in new_label for k in _DRAWNO_PREF)
                    if new_good and not cur_good:
                        fields[f] = (v, p["label"])
        rec = {"drawing_no": fields.get("drawing_no", ("", ""))[0],
               "name": fields.get("name", ("", ""))[0],
               "client": fields.get("client", ("", ""))[0],
               "date": fields.get("date", ("", ""))[0],
               "scale": fields.get("scale", ("", ""))[0],
               "sheet": fields.get("sheet", ("", ""))[0],
               "material": fields.get("material", ("", ""))[0],
               "qty": fields.get("qty", ("", ""))[0],
               "remark": fields.get("remark", ("", ""))[0],
               "surface_treatment": fields.get("surface_treatment", ("", ""))[0],
               "weight": fields.get("weight", ("", ""))[0],
               "anchor": s["anchor"],
               "fields": {k: v[0] for k, v in fields.items()}}
        if any((rec[k] or "").strip() for k in ("drawing_no", "name", "client", "scale")):
            out.append(rec)
    out.sort(key=lambda r: (-r["anchor"][1], r["anchor"][0]))
    return out

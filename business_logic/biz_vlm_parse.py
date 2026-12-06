# -*- coding: utf-8 -*-
"""biz_vlm_parse —— VLM 逐页解析 / 归一（⑦ 业务逻辑区）。

阶段二（2026-10-15）：**正文已从 backend/engine_bom.py 迁入本模块**（20 个函数 + 提示词常量 + 三份缓存）。
引擎内保留同名「薄包装」入口（同签名 / 同行为），调用方无感。
本模块**不再**向引擎做属性转发（已无未迁入属性），故不会重复加载引擎副本。

业务逻辑链（四段）
------------------
[输入]     页面图路径 + 提示词素材 + 兼容 OpenAI 的 client；cfg = CONFIG["vlm"]（端点/模型/密钥）
[业务规则] _vlm_timeout_for 按页数放大批量超时；_VLM_PAGE_BATCH 分批发送；缓存命中即复用
           （prompt + 各图 sha256）；连通性探测结果缓存 30s；enable_thinking 按配置开关
[核心计算] _call_vlm* 超时 + 指数退避重试；_extract_json / _rescue_json_array 抗截断抢救；
           _normalize_vlm_part 归一（processes 的 dict/旧数组两种写法 + type 白名单）
[输出]     {type, evidence, data}（单页）· [(ptype, pdata)]（多页）· 归一后的部件 dict

依赖注入（引擎侧入口传入，避免按中文名 import 引擎得到第二份副本）
--------------------------------------------------------------------
· m ：引擎「依赖门面」（types.SimpleNamespace），提供 CONFIG（vlm 配置 / material_alias）。
      由引擎侧各「薄包装」入口逐次注入（`biz_vlm_parse.m = _vlm_env()`）——web_gui.py 用
      spec_from_file_location("cad_bom_core") 加载引擎，若本模块再 `from backend import engine_bom`
      会得到**第二份引擎副本**（CONFIG 各存一份）；门面只在引擎实例内部构建，故任何加载方式
      下都指向同一份 CONFIG。惰性兜底 `_engine()` 仅用于诊断脚本 / 独立运行。

**单一事实来源（缓存）**
----------------------------------------------------
_VLM_CACHE / _VLM_IMG_CACHE / _VLM_ONLINE_CACHE 三份进程内缓存定义在本模块；引擎改为「按名导入」
同一个 dict 对象，因此引擎 clear_all_caches 的 stat 统计与既有 monkeypatch（测试 / 补丁脚本仍直接
摸引擎符号）作用在同一份缓存上——这是本批次最易发生行为回归的点，已与搬迁同批处理。

跨模块复用
----------
· validate_part_list / validate_page_result ← vlm_models（结构校验；失败回退原 dict）
· retry / timed / handle_errors ← generic_decorator（超时 + 退避重试 + 兜底）
· bytes_to_dataurl / guess_mime_type / shrink_image_for_vlm ← common.image_utils

未随本批次搬迁（暂留引擎，理由见 重构方案_七区归类_20261015.md）
--------------------------------------------------------------
· _ai_supplement_bom / _ai_upsert_material_price / _ai_upsert_bought_price / _ai_proc_filter /
  _norm_ai_spec / _build_vlm_tb_meta / _finalize_vlm_parse / _collect_ai_images / pdf_img_dir_for
  → 依赖 缺口检测(check_data_gaps) / 物料建档(ensure_master) / 落库(db_save_parse) 等引擎与
    数据访问部件，属「AI 补缺 + 落库收尾」，随 3.L biz_bom_pipeline 编排批次一并处理。

源函数映射（原 backend/engine_bom.py 行号）
--------------------------------------
常量/缓存 L55-73 · _VLM_CHAT_FN L282 · _get_vlm_chat L284 · 探测注释 L431-435 ·
_VLM_ONLINE_CACHE L437 · check_vlm_online L439 · _extract_json L7565 · _rescue_json_array L7601 ·
_as_result_list L7652 · _image_to_dataurl L7669 · _vlm_cache_key L7680 ·
_call_vlm_once L7701（2026-10-20 收敛双客户端：注入的 SDK client 优先，client=None 才回落 common.vlm_client.chat）· _call_vlm L7738 · _call_vlm_multi L7755 · _vlm_timeout_for L7771 ·
_VLM_RULES L7781 · vlm_parse_part L7826 · vlm_parse_page L7845 · _IMG_* L7938-8031 ·
vlm_parse_drawing_image L8034 · vlm_parse_pages L8077 · _normalize_vlm_part L8230
"""

import concurrent.futures as _cf
import contextvars as _cv
import hashlib
import json
import math
import os
import re
import sys
import threading as _th
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "business_logic"), os.path.join(_ROOT, "common")):
    if _p not in sys.path:
        sys.path.insert(0, _p)


# ============ 依赖注入（2026-10-15 阶段二 3.H）：门面由引擎侧入口注入 ============
m = None


def _engine():
    """取引擎依赖门面：优先用注入的，未注入则惰性加载一次（兜底，零行为变更）。"""
    global m
    if m is None:
        from backend import engine_bom as _fallback
        m = _fallback
    return m

from common.generic_decorator import retry, timed, handle_errors
from common.vlm_client import normalize_base_url
from common import cancel_ctx as _cx      # 2026-10-21：取消上下文（VLM 调用前后快速退出）
from common.vlm_models import validate_part_list, validate_page_result
# 2026-11-02：明细清单「第二来源」口径收进共享常量（单页/多页模板与技能 prompt 共用，防漂移）
from common.vlm_prompt_bits import SECOND_SOURCE_RULE, ensure_vision_first
from common.json_utils import (  # noqa: F401  （2026-10-20 去重：按名 re-export，单一事实来源在 common/json_utils.py）
    extract_json as _extract_json,
    extract_json_strict as _extract_json_strict,
    loads_loose as _loads_loose,
    normalize_zh_punct as _normalize_zh_punct,
    rescue_json_array as _rescue_json_array,
    salvage_malformed as _salvage_malformed,
)


# ============ 1. 输入 / 业务规则（探测 · 超时·分批·缓存 · 图片编码）============

# —— 大模型调用优化（省费 / 降超时 / 抗抖动）——
#   超时：单次调用超过该秒数即判失败重试；重试：指数退避最多 _VLM_MAX_RETRY 次；
#   缓存：同 (prompt + 各图 sha256) 已算过则直接复用，绝不重复调大模型。
# 2026-10-16 实测（HLBT15.png 首解析 1395.9s 复盘）：本地 qwen38-27b-fp8 开思考时
#   单图阶段①冷跑 90.7s / 阶段②③ 300s 级 —— 180s 会把「慢但能成功」的调用掐断，
#   白跑 180s 后整段重算（wall = 180 + T），是最贵的一种失败。单次超时按 600s 取，
#   与 common/vlm_client.chat 的默认值对齐；重试只留给真正的网络错误。
# 2026-10-17：开放环境变量 CAD_BOM_VLM_TIMEOUT 覆盖单次调用超时上限（秒）。
#   默认 600。若你的模型/端点明显更快，可设小（如 120）以快速失败、避免长时间空等；
#   若模型很慢（本地 27B），切勿低于实际单次耗时，否则会白跑后重试、反而更慢。
_VLM_TIMEOUT = int(os.environ.get("CAD_BOM_VLM_TIMEOUT", "600") or 600)
_VLM_MAX_RETRY = 3
_VLM_BACKOFF = 1.0

# ★ 2026-11-27：思考调用的**完成额度**（不是「思考额度」）。
#   火山方舟 DeepSeek-V4.1-Flash 的 `max_tokens` 同时约束「思维链 + 正文」
#   （官方文档：默认 131072，超出后不报错只截断思考）。旧代码给 4096，
#   实测思考段 8k~12k 字就触发 finish=length，正文为空 → 再关思考重试，
#   等于用两次调用买一个「没思考」的答案。这里给思考留足完成额度：
#   初始 16k，仍截断再抬到 32k；只有两档都失败才关思考兜底。
#   可用环境变量覆盖（换小输出模型时把上限一起调低即可）。
_THINK_MIN_TOKENS = int(os.environ.get("CAD_BOM_VLM_THINK_MIN_TOKENS", "16384") or 16384)
_THINK_MAX_TOKENS = int(os.environ.get("CAD_BOM_VLM_THINK_MAX_TOKENS", "32768") or 32768)
_THINK_EFFORT = (os.environ.get("CAD_BOM_VLM_REASONING_EFFORT") or "").strip()
# 2026-10-10 实测（001(1).pdf，14 页，本地 qwen38-27b-fp8）：
#   第 1 批 4 页耗时 285.8s，而旧的单次超时只有 120s —— 第 1 次请求在 120s 被掐断、
#   白跑一趟后重试才成功。单个超时必须大于「批量实际耗时」，否则重试只是在浪费时间。
# 批量超时 = max(_VLM_TIMEOUT, 每页 60s + 120s 启动余量)；单页仍用 _VLM_TIMEOUT。
_VLM_TIMEOUT_PER_PAGE = 60
_VLM_TIMEOUT_BASE = 120
# ★ 2026-10-18：像素段的经验吞吐（8 Mpx/s 保守值），只用于把超大图批次的超时顶上去。
_VLM_PX_PER_SEC = float(os.environ.get("VLM_PX_PER_SEC") or 8.0)
# 分批发送页面图：一次请求里塞 12 页会把请求撑到好几 MB，模型极慢或直接超时，
# 而且期间完全没有进度反馈（用户反馈「卡住了、日志太少、进度太短」的根因）。
# 每批 _VLM_PAGE_BATCH 页发一次请求：请求更小更快、失败只影响该批、每批都有进度。
# 设为 0 = 不分批，恢复「所有页一次调用」的旧行为。
_VLM_PAGE_BATCH = 4
# ★ 2026-10-18（P1）单次调用的像素预算（0 = 关闭，退回固定页数分批）。
#   实测 PDF 页 3.3 Mpx/张 → 8 Mpx 约合 2~3 页一批，比旧口径固定 4 页（13 Mpx）
#   稳得多；仍受 `_VLM_PAGE_BATCH` 与超时放大兜底保护。
_VLM_BATCH_PX_BUDGET = int(os.environ.get("VLM_BATCH_PX_BUDGET") or 8_000_000)
# ★ 2026-10-17（P0·解析提速）：各批之间并发发送到 VLM 端点（云端端点稳赚；本地 27B 端点内部
#   自行排队、并发不恶化体验）。上限取 min(批数, 本值)；单批自身仍由 _vlm_timeout_for 限流，
#   故整本墙钟≈最慢单批耗时，而非串行累加。设为 1 即退化为原串行行为。
_VLM_BATCH_WORKERS = 3
_VLM_CACHE = {}        # (指纹+prompt+图hash) -> 解析结果（进程内缓存）
_VLM_IMG_CACHE = {}    # 绝对路径 -> 原始 bytes（避免重复读盘+编码）
# ★ 2026-11-23（VLM 减负 P0-3）：已编码 multimodal part 缓存 —— 修活"只写不读"的图缓存。
#   _img_part 原来每次都读盘+PIL decode+base64；阶段①②/失败降级同图重送时重复付这笔开销。
#   键 = (绝对路径, mtime_ns, 档位)，命中返回拷贝（调用方可能改 part，绝不共享引用）。
from collections import OrderedDict as _OrderedDict             # noqa: E402
_VLM_PART_CACHE = _OrderedDict()
_VLM_PART_CACHE_MAX = 128
# ★ 2026-11-16（P0-1）：结果缓存加**上限 + FIFO 淘汰**，并允许环境变量一键关闭做 A/B。
#   旧实现只写不淘汰 —— 长跑进程（web_gui 常驻）里每份新图纸都留一份完整解析结果，
#   内存单调增长且无感。上限默认 64 份（单份几十 KB 级，64 份 < 10MB）。
_VLM_CACHE_MAX = int(os.environ.get("CAD_BOM_VLM_CACHE_MAX", "64") or 64)
_VLM_CACHE_ORDER = []  # 与 _VLM_CACHE 同步维护的写入顺序（FIFO 淘汰用）
# ★ 2026-11-16（P0-2）：本次解析的审计结果旁路（_audit_vlm_vs_bom + _sk_validate）。
#   放模块级而非返回值，是为了不动 vlm_parse_pages 的返回契约（list[(type,data)]）。
#   多线程解析同一进程内并发时由 _AUDIT_LOCK 串行化，后写覆盖先写（按 parse_key 区分更细的留待后续）。
_LAST_AUDIT = None
_AUDIT_LOCK = _th.Lock()
# ★ 2026-11-16（P1-1）：per-call 结构化 trace（耗时/输入规模/输出字符/模型/路径）。
#   只保留最近 200 条，供 pop_vlm_trace() 取走算「成本/延迟」指标。
from collections import deque as _deque                     # noqa: E402
_VLM_TRACE = _deque(maxlen=200)

# P0 T0.4：三组 VLM 进程缓存登记到统一门面元信息表（只登记，读写路径不变）。
from common.cache_registry import register_meta as _register_meta

_register_meta(
    "vlm_result", layer="vlm", owner="business_logic.biz_vlm_parse",
    ttl=None, max_size=None, cross_process=False,
    invalidate_on=("提示词版本变更", "模型/端点变更", "进程重启"),
    implementation="模块级 dict _VLM_CACHE，键 = 配置指纹(模型/端点/思考开关/像素预算/分批) "
                   "+ prompt 全文 + 图片 sha256；FIFO 上限 _VLM_CACHE_MAX",
    note="跨轮次复用；2026-11-16 起键含模型指纹（换模型不再命中旧结果）+ 有上限"
         "（默认 64，CAD_BOM_VLM_CACHE_MAX 可调）；CAD_BOM_VLM_CACHE=0 可整体关闭做 A/B",
)
_register_meta(
    "vlm_image", layer="vlm", owner="business_logic.biz_vlm_parse",
    ttl=None, max_size=None, cross_process=False,
    invalidate_on=("图片文件 mtime 变化", "进程重启"),
    implementation="模块级 dict _VLM_IMG_CACHE，键 = 图片绝对路径 → 原始 bytes",
    note="纯读盘缓存，体积大；迁 LRU 需按字节计量而非条数",
)
_register_meta(
    "vlm_image_part", layer="vlm", owner="business_logic.biz_vlm_parse",
    ttl=None, max_size=_VLM_PART_CACHE_MAX, cross_process=False,
    invalidate_on=("图片文件 mtime 变化", "像素档位变化", "进程重启"),
    implementation="模块级 dict _VLM_PART_CACHE，键=(绝对路径,mtime_ns,档位) → 已编码 part；FIFO 上限 128",
    note="修活原只写不读的图缓存：阶段①②/失败降级同图重送时跳过重复读盘+PIL+base64",
)


_VLM_CHAT_FN = None


def _get_vlm_chat():
    """懒加载 CAD图层解析._vlm_chat（OpenAI 兼容 /chat/completions，纯 urllib，
    不依赖 SDK、兼容本地 vLLM）。缓存到模块级，避免每次补数据都重跑整个解析模块。"""
    global _VLM_CHAT_FN
    if _VLM_CHAT_FN is not None:
        return _VLM_CHAT_FN
    import importlib.util, os as _os
    _p = _os.path.join(_ROOT, "backend", "cad_parser.py")
    _spec = importlib.util.spec_from_file_location("cad_bom_layers_vlm_sup", _p)
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    _VLM_CHAT_FN = _mod._vlm_chat
    return _VLM_CHAT_FN


# 2026-10-13：解析开始前的「模型连通性探测」——用户硬约束：
#   「代码一定要 AI 辅助；解析开始就检查模型有没有链接成功，没成功不进行下一步」。
#   只发一条极小 ping（max_tokens=4），不消耗业务额度；结果缓存 30s，
#   避免 web 层与引擎层在同一次解析里各 ping 一次。
# ---------------------------------------------------------------------------
_VLM_ONLINE_CACHE = {"ok": None, "detail": "", "ts": 0.0}
_register_meta(
    "vlm_online", layer="vlm", owner="business_logic.biz_vlm_parse",
    ttl=30, max_size=1, cross_process=False,
    invalidate_on=("30s TTL 到期", "模型端点配置变更"),
    implementation="单条 dict _VLM_ONLINE_CACHE（ok/detail/ts），ts=0 表示失败不缓存",
    note="解析开始前的连通性探测结果，失败不写缓存避免掩盖恢复后的可用状态",
)


def check_vlm_online(cfg=None, timeout=None, cache_ttl=30.0):
    """解析开始前真正探测视觉模型是否连通（不只是配置字段存在）。

    返回 (ok:bool, detail:str)。ok=False 时 detail 给出可读原因
    （未配置 / 鉴权失败 / 限流或服务端错误 / 网络不可达）。
    注意：本函数不抛异常，调用方据此决定是否中止解析。

    ★ 2026-10-26 修正（用户实报「未识别出任何部件」·内网 qwen3.8-flash 端点）：
      旧口径把「**探活超时**」与「**连不上**」一视同仁 → 都判 ok=False → 解析**直接中止**。
      但内网自建端点实测：`ping`（max_tokens=4）就要 **52 秒**（单图 98~276s），
      而探活 timeout 只有 15s → 每次解析都在 15 秒处被判「无法连接模型」而中止，
      一次都没真跑过（用户看到的却是「未识别出任何部件」）。
      现在区分三类：
        · 连不上（DNS/连接被拒）→ 真不可用 → ok=False（中止）
        · 鉴权/参数错（401/403/404/400）→ ok=False（中止，提示改配置）
        · **只是慢（TimeoutError）→ 端点活着，只是慢** → ok=True + 明示「端点慢，本次解析会很久」
      探活预算 15s → **60s**（可用 cfg['vlm_ping_timeout'] 覆盖），
      并**只缓存成功结果**（旧口径把失败也缓存 30s → 一次超时连锁中止后续解析）。
    """
    import time as _time
    cfg = cfg or (_engine().CONFIG.get("vlm") or {})
    base = (cfg.get("base_url") or "").strip()
    model = (cfg.get("model") or "").strip()
    if not base or not model:
        return False, "未配置 VLM（请在「配置」页填写 base_url 与 model）"
    if timeout is None:
        try:
            timeout = int(cfg.get("vlm_ping_timeout") or 60)
        except (TypeError, ValueError):
            timeout = 60
    timeout = max(5, int(timeout))
    _now = _time.time()
    if _VLM_ONLINE_CACHE["ok"] and (_now - _VLM_ONLINE_CACHE["ts"]) < cache_ttl:
        return True, _VLM_ONLINE_CACHE["detail"]
    import json as _json
    import urllib.error as _ue
    import urllib.request as _ur
    url = base.rstrip("/") + "/chat/completions"
    key = cfg.get("api_key") or os.environ.get(cfg.get("api_key_env") or "DATA_API_KEY", "")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    body = {"model": model,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 4, "temperature": 0.0}
    # 2026-10-16：探测只验连通性，与任务用的思考开关无关 —— 固定关思考。
    #   实测（HLBT15 首解析 1395.9s 复盘）：开思考探测要把 max_tokens 抬到 512、
    #   生成 10s+，15s 超时走钢丝（慢一点就误报「模型未连接」整场中止）；
    #   关思考 0.2s 返回，404/401/断连一样暴露。
    #   2026-11-02：三种关思考写法统一走 thinking_flags（原来只发 chat_template_kwargs，
    #   DeepSeek/方舟系根本不认 → 探测时思考照开 → 慢且假）。
    from common.vlm_client import thinking_flags
    body.update(thinking_flags(False))
    data = _json.dumps(body).encode("utf-8")
    ok, detail = False, ""
    # slow 未使用（pyflakes 警告），移除
    try:
        req = _ur.Request(url, data=data, headers=headers)
        with _ur.urlopen(req, timeout=timeout) as _r:
            _ = _r.read()
        ok, detail = True, f"已连接（{model} @ {base}）"
    except _ue.HTTPError as e:
        try:
            _body = e.read().decode("utf-8", "ignore")[:200]
        except Exception:
            _body = ""
        if 400 <= e.code < 500 and e.code != 429:
            ok, detail = False, f"模型返回 {e.code}（api_key 或 model 不正确？）：{_body}"
        else:
            ok, detail = False, f"模型返回 {e.code}（限流或服务端错误，请稍后重试）"
    except Exception as e:
        # ★ 2026-10-26：超时 ≠ 连不上。TimeoutError 说明**连上了、只是慢**
        #   （内网自建端点常见：52s 才回一个 ping）。判成「不可用」会让解析一次都跑不起来，
        #   用户只看到「未识别出任何部件」。这里放行并明示「慢」；真正的断连/拒连
        #   （URLError/ConnectionRefused）仍按不可用处理。
        _name = type(e).__name__
        if "timeout" in _name.lower() or isinstance(e, TimeoutError):
            ok, detail = True, (f"⚠ 端点较慢：探活 {timeout}s 内未返回（已连上，只是慢）——"
                                f"{model} @ {base}；本次解析可能耗时很长")
        else:
            ok, detail = False, f"无法连接模型（{_name}: {str(e)[:120]}）"
    # 只缓存成功结果：失败（旧口径也缓存 30s）会让一次超时连锁中止后续解析
    if ok:
        _VLM_ONLINE_CACHE.update(ok=True, detail=detail, ts=_now)
    else:
        _VLM_ONLINE_CACHE.update(ok=False, detail=detail, ts=0.0)
    return ok, detail


_VISION_PROBE_CACHE = {"ok": False, "ts": 0.0, "detail": "", "model": ""}


def probe_vision(cfg=None, timeout=None, cache_ttl=60.0):
    """探测「这个模型真的能读图吗」：发一张内嵌小图（白底黑字编号）让模型念出编号。

    ★ 2026-12-02：check_vlm_online 只发文字 ping，**测不出视觉能力**。实测
      deepseek-ai/DeepSeek-V4.1-Flash-1017 接图片返回 200 + 空内容，文字 ping 照样通过；
      选成默认后整场解析只剩几何层（A12 部件 26→11、14 行只有 3 行有规格、示意图全废），
      267 秒后看结果才发现不对。本函数把「能读图」变成可验证的前提。
    返回 (ok, detail)，不抛异常；只缓存成功结果。
    """
    import time as _time
    cfg = cfg or (_engine().CONFIG.get("vlm") or {})
    base = (cfg.get("base_url") or "").strip()
    model = (cfg.get("model") or "").strip()
    if not base or not model:
        return False, "未配置 VLM（请在「配置」页填写 base_url 与 model）"
    if timeout is None:
        try:
            timeout = int(cfg.get("vlm_ping_timeout") or 60)
        except (TypeError, ValueError):
            timeout = 60
    _now = _time.time()
    if (_VISION_PROBE_CACHE["ok"] and _VISION_PROBE_CACHE["model"] == model
            and (_now - _VISION_PROBE_CACHE["ts"]) < cache_ttl):
        return True, _VISION_PROBE_CACHE["detail"]

    import base64 as _b64
    import io as _io
    import json as _json
    import re as _re
    import urllib.error as _ue
    import urllib.request as _ur
    _CODE = "A7K2291"
    try:
        from PIL import Image as _Img, ImageDraw as _Draw
        _im = _Img.new("RGB", (360, 140), "white")
        _d = _Draw.Draw(_im)
        _d.rectangle([8, 8, 352, 132], outline="black", width=3)
        _d.text((30, 58), _CODE, fill="black")
        _buf = _io.BytesIO()
        _im.save(_buf, "PNG")
        _b64s = _b64.b64encode(_buf.getvalue()).decode()
    except Exception as e:                                    # noqa: BLE001
        return True, "⚠ 视觉探测跳过（生成测试图失败：%s）" % type(e).__name__

    key = cfg.get("api_key") or os.environ.get(cfg.get("api_key_env") or "DATA_API_KEY", "")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    body = {"model": model, "max_tokens": 32, "temperature": 0.0,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "图中写的编号是什么？只回编号本身。"},
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64," + _b64s}}]}]}
    from common.vlm_client import thinking_flags
    body.update(thinking_flags(False))
    try:
        req = _ur.Request(base.rstrip("/") + "/chat/completions",
                          data=_json.dumps(body).encode("utf-8"), headers=headers)
        with _ur.urlopen(req, timeout=timeout) as _r:
            _j = _json.loads(_r.read().decode("utf-8", "ignore"))
        _ans = ((_j.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    except _ue.HTTPError as e:
        try:
            _b = e.read().decode("utf-8", "ignore")[:160]
        except Exception:                                     # noqa: BLE001
            _b = ""
        return False, f"视觉探测失败：模型返回 {e.code}：{_b}"
    except Exception as e:                                    # noqa: BLE001
        _name = type(e).__name__
        if "timeout" in _name.lower() or isinstance(e, TimeoutError):
            return True, "⚠ 视觉探测超时（端点慢），按可用放行"
        return False, f"视觉探测无法连接：{_name}: {str(e)[:120]}"

    _norm = _re.sub(r"[^A-Za-z0-9]", "", _ans).upper()
    if _CODE in _norm:
        detail = f"✅ 视觉能力通过（{model} 读出测试图编号 {_CODE}）"
        _VISION_PROBE_CACHE.update(ok=True, ts=_now, detail=detail, model=model)
        return True, detail
    if not _ans.strip():
        return False, (f"模型接受图片但返回空内容（{model}）——它不是视觉模型，"
                       f"请换「对话/视觉模型」；继续解析只会得到纯几何结果")
    return False, (f"模型读图结果不符（{model} 返回「{_ans.strip()[:40]}」，"
                   f"期望 {_CODE}）——疑似不支持图片输入")


def _vlm_cache_fingerprint():
    """缓存指纹：模型 + 端点 + 思考开关 + 图像像素预算 + 分批口径。

    ★ 2026-11-16（P0-1）：旧键只有 prompt + 图片 sha256，**不含任何模型信息** ——
      换 model / 改 enable_thinking / 改像素档位后仍命中旧缓存，表现得像「改了配置完全
      没生效」，是最容易被误判成「模型不行」的坑。这里把影响输出的开关全部并入键。
      注：本函数在调用时求值（_IMG_PX_BUDGET 定义在本函数之后），故不构成前向引用问题。
    """
    try:
        cfg = (_engine().CONFIG.get("vlm") or {})
    except Exception:                                        # noqa: BLE001
        cfg = {}
    return "|".join([
        str(cfg.get("model") or ""),
        str(cfg.get("base_url") or ""),
        str(bool(cfg.get("enable_thinking"))),
        str(_IMG_PX_BUDGET),
        str(_VLM_PAGE_BATCH),
        str(_VLM_BATCH_PX_BUDGET),
    ])


def _vlm_cache_key(image_paths, prompt_text, fingerprint=None):
    """缓存键 = 指纹 + prompt + 各图 sha256。内容一致且配置一致才复用上次结果。"""
    h = hashlib.sha256()
    h.update(str(fingerprint if fingerprint is not None
                 else _vlm_cache_fingerprint()).encode("utf-8"))
    h.update(b"\x00")
    h.update(hashlib.sha256(prompt_text.encode("utf-8")).digest())
    for ip in image_paths:
        try:
            h.update(hashlib.sha256(open(ip, "rb").read()).digest())
        except Exception:
            h.update(str(ip).encode("utf-8"))
    return h.hexdigest()


def _cache_get(key):
    """读结果缓存。CAD_BOM_VLM_CACHE=0 → 一律视为未命中（调优/复现问题用）。"""
    if os.environ.get("CAD_BOM_VLM_CACHE", "1") == "0":
        return None
    return _VLM_CACHE.get(key)


def _cache_put(key, data):
    """写结果缓存 + FIFO 淘汰（超出 _VLM_CACHE_MAX 时丢最旧的）。"""
    if os.environ.get("CAD_BOM_VLM_CACHE", "1") == "0":
        return
    if key in _VLM_CACHE_ORDER:
        _VLM_CACHE_ORDER.remove(key)
    _VLM_CACHE[key] = data
    _VLM_CACHE_ORDER.append(key)
    while len(_VLM_CACHE_ORDER) > _VLM_CACHE_MAX:
        _VLM_CACHE.pop(_VLM_CACHE_ORDER.pop(0), None)


def _vlm_timeout_for(n_images, px=0):
    """按图片张数放大单次超时：本地 27B 模型处理 4 页实测要 285s，
    固定 120s 会把第一次请求掐断后白跑重试。

    ★ 2026-10-18 增 `px`（该批总像素面积）：预填充耗时 ∝ 像素面积，同为 3 页
    「2 Mpx 空白页」与「10 Mpx 满页」差数倍，只按页数给超时会把重批误判为超时而白等
    重试。口径：以 `_VLM_PX_PER_SEC`（经验值，8 Mpx/s 保守）估算像素段耗时，
    再与按页数的老口径取**较大者** —— 老口径保持不变（单页/小图行为零变化），
    只在像素明显更大时把超时顶上去。
    """
    try:
        n = max(1, int(n_images or 1))
    except Exception:      # noqa: BLE001
        n = 1
    _base = max(_VLM_TIMEOUT, _VLM_TIMEOUT_BASE + _VLM_TIMEOUT_PER_PAGE * n)
    try:
        _px = int(px or 0)
        if _px > _VLM_BATCH_PX_BUDGET:
            _need = int(_px / float(_VLM_PX_PER_SEC))
            return max(_base, _need + _VLM_TIMEOUT_BASE)
    except Exception:      # noqa: BLE001
        pass
    return _base


def _image_to_dataurl(image_path):
    """把图片读成 data URL（base64，前缀固定 image/png）。同一文件加缓存，避免重复读盘+编码。

    ★ 2026-10-15（B2 通用区去重）：base64 编码已抽入 common/image_utils.bytes_to_dataurl，
      本函数保留本模块 `_VLM_IMG_CACHE` 写入副作用后再委托（行为不变）。"""
    raw = open(image_path, "rb").read()
    _VLM_IMG_CACHE[os.path.abspath(image_path)] = raw
    from common.image_utils import bytes_to_dataurl as _impl
    return _impl(raw, "image/png")


# —— 图片 / PDF / 渲染图 模式的送图档位（0 = 原图直传，关闭像素预算）——
_IMG_TIER = int(os.environ.get("VLM_IMG_TIER") or 0)
_IMG_PX_BUDGET = int(os.environ.get("VLM_IMG_PX_BUDGET") or 2_000_000)
# ★ 2026-11-16（P2-2）：调优常量的 profile 统一覆盖在**文件末尾**执行（见 __all__ 之前）——
#   那里全部常量都已定义，profile 才能覆盖到 _FACTS_ONLY_MAX_PAGES 这类后置常量。

# 1×1 透明 PNG（读不到图时的占位图）——保证单页读图失败不会把整批拖挂。
_BLANK_PNG_DATAURL = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _img_part(image_path, max_side=None, stats=None, tag=""):
    """图片/PDF 页 → 多模态 part，**原图直传**（★ 2026-10-19 起降采样/传输版已停用）。

    为什么不直接用 `_image_to_dataurl`（原图直传）：
      视觉 token 数 ∝ 像素面积，而字节数完全不是好指标 —— 实测 dwg_img 下存在
      12000×5265（**63 Mpx**）的图，PNG 只有 1.2MB，远低于 3MB 字节阈值，
      按字节判断「一张都不会压」；而 `vlm_parse_drawing_image` 的阶段①描述与
      阶段②抽取**各送一次原图** = 2× 超大预填充，这是四个模式里最重的一处。

    口径：
      · `max_side` 显式给值 → 直接按该档位（沿用 shrink_for_vlm_side 的 mtime 缓存）；
      · 否则按 `_IMG_PX_BUDGET`（默认 2.0 Mpx）自动选档，未超预算的原样直传；
      · 一切失败回退原图 —— 宁可慢，不能丢图。
    档位 0（环境变量 VLM_IMG_TIER=0）→ 原图直传，用于 A/B 对照。
    """
    _ms = _IMG_TIER if max_side is None else int(max_side)
    try:
        if not _ms:
            from common.image_utils import pixel_budget
            _ms = pixel_budget(image_path, budget_px=_IMG_PX_BUDGET,
                               max_side=0 if _IMG_PX_BUDGET else 1800)
    except Exception:                                            # noqa: BLE001
        _ms = 0
    # ★ 2026-11-23（P0-3）：已编码 part 缓存（修活原只写不读的图缓存）。
    #   同一步解析里阶段①②、失败降级、逐页补齐会反复送同一张图，避免重复读盘+PIL+base64。
    #   键含 mtime_ns + 档位：文件被替换 / 档位变化即自然失效；命中返回浅拷贝（part 是简单 dict，
    #   调用方只读取 url，拷贝 image_url 一层即可彻底隔离修改）。
    from common.image_utils import image_part as _impl
    _ckey = None
    try:
        _abs = os.path.abspath(image_path)
        _mt = os.path.getmtime(image_path)
        _ckey = (_abs, _mt, _ms)
        _hit = _VLM_PART_CACHE.get(_ckey)
        if _hit is not None:
            _VLM_PART_CACHE.move_to_end(_ckey)
            return {"type": "image_url", "image_url": dict(_hit["image_url"])}
    except Exception:                                            # noqa: BLE001
        _ckey = None                     # 文件读不到 mtime → 不缓存，走原路径（下方会塞占位图）
    # ★ 2026-10-29 修：common.image_utils.vlm_image_part 已被另一条链路清理删除
    #   （与 image_part 重复），这里改用**留下的唯一实现** image_part。
    #   max_pixels=0 = 关闭内存级重编码 → 与旧 vlm_image_part 逐字一致的「原图直传」
    #   （重编码成 JPEG 反而可能把体积做大：实拍图未必，合成/纯色图会翻倍）。
    #   max_side 仍是兼容参数（2026-10-19 起不做落盘降采样）。
    try:
        _part = _impl(image_path, max_side=_ms, max_pixels=0)
    except Exception as exc:                                     # noqa: BLE001
        # 缺文件 / 图损坏：宁可这一页没结果，也不能让整批读图挂掉 → 塞占位图继续。
        try:
            print("[送图] ⚠ %s：%s 读取失败（%s）→ 用占位图继续"
                  % (tag or "页", os.path.basename(str(image_path)), type(exc).__name__))
        except Exception:                                        # noqa: BLE001
            pass
        _part = {"type": "image_url", "image_url": {"url": _BLANK_PNG_DATAURL}}
    if _ckey is not None:
        _VLM_PART_CACHE[_ckey] = _part
        _VLM_PART_CACHE.move_to_end(_ckey)
        while len(_VLM_PART_CACHE) > _VLM_PART_CACHE_MAX:
            _VLM_PART_CACHE.pop(next(iter(_VLM_PART_CACHE)))
    if tag and _ms:
        try:
            print("[送图] %s：%s → 原图直传（降采样已停用，档位参数 %d 已忽略）"
                  % (tag, os.path.basename(image_path), _ms))
        except Exception:                                        # noqa: BLE001
            pass
    return _part


# ============ 2. 核心计算（调用重试 · 抗截断 JSON 抽取 / 抢救）============

def _vlm_retry_note(attempt, exc, wait):
    """重试可见化（2026-10-10）：SDK 快路径的重试装饰器原本完全静默 —— 一次 12 页调用失败
    会静默重试 3 次 × 120s，界面上表现为「卡死且不知道为什么」。这里把每次失败与
    等待时长打印出来（print 会被 web 界面转发到前端日志）。"""
    print(f"[重试] 第 {attempt} 次调用失败：{type(exc).__name__}: {str(exc)[:160]}"
          f" → {wait:.0f}s 后重试（单次超时按页数放大 120+60×页数 s，最多 {_VLM_MAX_RETRY} 次）")


@retry(max_attempts=_VLM_MAX_RETRY, backoff=_VLM_BACKOFF, exceptions=(Exception,),
       on_retry=_vlm_retry_note)
def _sdk_chat_create(client, model, messages, max_tokens, timeout, extra_body):
    """单次 OpenAI SDK chat 调用（2026-10-20 收敛：从 _call_vlm_once 拆出）。

    为什么拆：@retry 必须**只贴在这一步**上 —— _call_vlm_once 整体再挂 @retry 会与
    common.vlm_client.chat（urllib 路径自带重试）叠加成 3×3=9 次，即 2026-10-15
    修过的「1395.9s 事故放大器」同源问题。两条路径退避口径相同
    （同 _VLM_MAX_RETRY / _VLM_BACKOFF），互不叠加。
    调用方传入的 client 由 build_vlm_client() 以 max_retries=0 构建，SDK 层同样不许多试。"""
    # 2026-10-21：每次（含 @retry 的每次重试）发起前先看取消。用 BaseException 子类
    # 是为了不被上面的 retry 当成普通失败再等 1s+2s；_call_vlm_once 会转回 InterruptedError。
    if _cx.is_cancelled():
        raise _cx.CancelSignal()
    return client.chat.completions.create(
        model=model,
        messages=messages,
        max_tokens=max_tokens,
        timeout=timeout,
        extra_body=extra_body,
    )


def _think_evidence(resp):
    """从响应里抠出「为什么没正文」的证据：finish_reason + 思考段字数。

    SDK 对象与裸 HTTP dict 两种形态都吃；任何异常都吞成 ("", 0) —— 这只是诊断信息，
    绝不能因为它自己炸掉而盖住真正的失败原因。
    为什么要它：2026-11-02 那次「0 部件」，旧文案只能猜「思考或已耗尽 max_tokens」，
    分不清是「思考把额度吃光」还是「模型正常结束但就是不吐正文」，运维无从下手。
    """
    try:
        if isinstance(resp, dict):
            ch = (resp.get("choices") or [{}])[0]
            msg = ch.get("message") or {}
            return (ch.get("finish_reason") or "",
                    len(msg.get("reasoning_content") or msg.get("reasoning") or ""))
        ch = resp.choices[0]
        msg = getattr(ch, "message", None) or {}
        rc = (getattr(msg, "reasoning_content", None)
              or getattr(msg, "reasoning", None) or "")
        return (getattr(ch, "finish_reason", "") or "", len(rc))
    except Exception:                                               # noqa: BLE001
        return ("", 0)


def _call_vlm_once(client, content, max_tokens, timeout=None, _think_fallback=True,
                   _think=None, _effort=None, _budget_retry=True,
                   _answer_max_tokens=None):
    """单次真实调用（2026-10-20 收敛 · 双客户端）。

    **注入的 client 必须被使用**：web_api 解析入口 _build_vlm_client() 建出 OpenAI
    SDK client 后逐层传下（process_one_pdf → vlm_parse_pages → _call_vlm_multi →
    本函数），测试亦注入假 client（_FakeClient）。两条路径：
      · client 带 `.chat.completions`（SDK 形态）→ _sdk_chat_create（与 web_api
        「连接测试」同一调用形态；@retry 提供退避重试）；
      · client=None / 非 SDK 形态（cad 模式补缺口等内部调用）→ common.vlm_client.chat
        （urllib，全项目唯一裸 HTTP 实现，自带网络/429/5xx 退避重试）。
    两条路径的思考开关都由 common.vlm_client.thinking_flags 出（三种写法并存，
    2026-11-02 收口 —— 本函数曾只发其中两种，导致内网网关上「关思考」空转、0 部件）。
    历史教训：早期「统一走 urllib」改写把 client 当死参丢掉 → 测试注入的假 client
    被无视 → 假调用真 HTTP → 「未配置 VLM base_url」直接炸（3 红根因）。
    timeout 不传时用 _VLM_TIMEOUT；批量调用会按页数传入更长的超时。
    返回模型文本（已去 reasoning/思考段）。

    _think：None=跟随 CONFIG；False=本调用明确不要思考（描述/标题栏等简单任务用）。
    _effort：reasoning_effort（low/high/max）；None 时取环境变量或 CONFIG，缺省 high。
    _think_fallback：思考调用没正文时是否允许保思考加预算 / 最终关思考重试（内部递归用）。
    _budget_retry：是否还允许「保留思考、抬高 max_tokens」这一档（内部递归用）。

    ★ 2026-11-27：旧版一见空正文就关思考重试，根因判断是错的。火山方舟
    DeepSeek-V4.1-Flash 的 `max_tokens` 同时限制思维链+正文，4096 只够思考段
    就被 finish=length 截断；真正该做的是先给足完成额度、必要时降 reasoning_effort，
    最后才关思考。"""
    # 2026-10-21：取消检查点 —— 调用前、返回后都看一眼。在途 HTTP 无法真正掐断，
    # 但结果直接丢弃，上层随即退出，不再等下一批/下一次重试。
    _cx.check_cancelled()
    _t0 = time.time()          # ★ 2026-11-16（P1-1）per-call trace 计时起点
    from common.vlm_client import chat as _vlm_http_chat, thinking_flags
    _cfg = _engine().CONFIG.get("vlm", {}) or {}
    _cfg_think = bool(_cfg.get("enable_thinking"))
    # 本次调用实际是否开思考：显式 _think 优先；_think_fallback=False 是「关思考重试」
    _think_on = (_cfg_think if _think is None else bool(_think)) and _think_fallback
    _effort = (_effort or _THINK_EFFORT
               or str(_cfg.get("reasoning_effort") or "high")).strip().lower() or "high"
    # 关思考后的「正文额度」要记住最初调用方给的值，不能被预算重试的 32768 污染。
    _answer_mt = int(_answer_max_tokens or 0) or int(max_tokens or 0)
    # 思考调用给足「思维链 + 正文」的完成额度；非思考调用仍按调用方原值（不白给）。
    _mt = max(int(max_tokens or 0), _THINK_MIN_TOKENS) if _think_on else max_tokens
    messages = [{"role": "user", "content": content}]
    # 思考开关**三种写法一起发**（common.vlm_client.thinking_flags，2026-11-02 收口）：
    #   本地 vLLM 认 chat_template_kwargs、阿里云端认顶层 enable_thinking、
    #   DeepSeek/火山方舟认顶层 thinking.type。
    # ★ 这里以前只发前两种 —— 实测内网网关 deepseek-v4.1-flash **根本不关思考**
    #   （重试仍烧 18552 字 reasoning / 28s），于是「思考耗尽 → 自动关思考重试」是空转，
    #   两次都空 → 抛错 → 整份图纸 0 部件（用户实报 M25x25-框架图(250)（加密））。
    #   补发第三种后同图 reasoning 0 字 / 418 token / 2.9s。
    #   ★ 2026-11-27：同时带 reasoning_effort（DeepSeek 支持 low/high/max），
    #   思考强度与完成额度分开控制，不再用「关思考」当预算补丁。
    _extra_body = thinking_flags(_think_on, _effort if _think_on else None)
    # ★ 2026-11-23（P2-8）：配置开启 json_mode 时，SDK 路径同样下发 response_format
    #   （与 common.vlm_client.chat 的 urllib 路径同口径，两条路不漂移）。
    if _cfg.get("json_mode"):
        _extra_body["response_format"] = {"type": "json_object"}
    if client is not None and hasattr(client, "chat") and hasattr(
            getattr(client, "chat", None), "completions"):
        # ★ SDK 快路径：用调用方注入的 client（自带 api_key/base_url 约定），不再无视注入。
        try:
            resp = _sdk_chat_create(client, _cfg.get("model") or "", messages,
                                    _mt, timeout or _VLM_TIMEOUT, _extra_body)
        except _cx.CancelSignal:
            raise InterruptedError(_cx.CANCEL_MESSAGE)
        # 取 content（SDK 对象形态 resp.choices[0].message.content）
        try:
            _txt = getattr(getattr(resp.choices[0], "message", None),
                           "content", "") or ""
        except (AttributeError, IndexError, TypeError):
            _txt = ""
    else:
        # urllib 唯一裸 HTTP 实现：重试(网络/429/5xx 退避 · 4xx 立即抛) / 思考开关双写法
        # 均在 A 内处理；与 SDK 路径同一退避口径，互不叠加。
        resp = _vlm_http_chat(
            _cfg, messages,
            timeout=timeout or _VLM_TIMEOUT,
            max_tokens=_mt,
            retries=_VLM_MAX_RETRY, retry_delay=_VLM_BACKOFF,
            temperature=None,
            cancel_event=_cx.current_cancel_event(),
            reasoning_effort=_effort if _think_on else None,
        )
        # 取 content（与 SDK 的 resp.choices[0].message.content 等价；A 返回完整响应 dict）
        try:
            _msg = (resp or {}).get("choices", [{}])[0].get("message") or {}
            _txt = _msg.get("content") or ""
        except (AttributeError, KeyError, IndexError, TypeError):
            _txt = ""
    # 调用期间被取消 → 结果丢弃，立即退出（不再进入思考兜底/上层归一化）
    _cx.check_cancelled()
    if not _txt.strip():
        _fin, _rlen = _think_evidence(resp)
        if _think_on and _think_fallback:
            # 开了思考却没正文 —— 先确认是不是「完成额度不够」，而不是直接否掉思考。
            # 绝不静默返回空（静默返空在上层会被当成「模型没提取到」→ 0 部件 → 按 0 计价）。
            if _budget_retry and int(_mt or 0) < _THINK_MAX_TOKENS:
                _next = min(_THINK_MAX_TOKENS,
                            max(int(_mt or 0) * 2, int(_mt or 0) + 4096))
                print("[VLM] 思考段 %s 字用满 %s token（finish=%s）→ 保留思考，"
                      "预算抬到 %s 且 reasoning_effort=low 重试一次"
                      % (_rlen, _mt, _fin or "?", _next))
                return _call_vlm_once(client, content, _next, timeout,
                                      _think_fallback=True, _think=True,
                                      _effort="low", _budget_retry=False,
                                      _answer_max_tokens=_answer_mt)
            print("[VLM] 思考模式预算 %s 仍无正文（思考段 %s 字｜finish=%s）"
                  "→ 关闭思考重试一次" % (_mt, _rlen, _fin or "?"))
            return _call_vlm_once(client, content, _answer_mt, timeout,
                                  _think_fallback=False, _think=False,
                                  _effort=None, _budget_retry=False,
                                  _answer_max_tokens=_answer_mt)
        if _think_fallback is False:
            raise RuntimeError(
                "模型在关闭思考后仍未返回正文（max_tokens=%s；"
                "响应：思考段 %s 字｜finish=%s）。"
                "思考段>0 = 该端点没执行关思考参数，只能调大输出上限或换模型；"
                "思考段=0 且 finish=length = 正文本身超出输出上限，同样要调大上限。"
                % (_mt, _rlen, _fin or "?"))
    # ★ 2026-11-16（P1-1）：记录本次调用（模型/思考/耗时/输出字符/路径）。
    #   埋点失败绝不影响主流程 —— 它只服务指标，不参与解析。
    try:
        _VLM_TRACE.append({
            "model": _cfg.get("model") or "",
            "thinking": bool(_think_on),
            "max_tokens": int(_mt or 0),
            "out_chars": len(_txt or ""),
            "ms": int((time.time() - _t0) * 1000),
            "path": ("sdk" if (client is not None and hasattr(client, "chat")
                              and hasattr(getattr(client, "chat", None), "completions"))
                     else "urllib"),
        })
    except Exception:                                        # noqa: BLE001
        pass
    return _txt


def _call_vlm(client, image_path, prompt_text, _max_tokens=4096, part=None, _think=None):
    """调用 Qwen3-VL-Plus 等视觉模型（单图）。
       优化点：① 本地结果缓存（同 prompt+同图不再重复调用）② 超时+指数退避重试
       ③ 失败抛异常交由上层兜底（绝不静默返回空，避免「静默按 0 计价」类事故）。

    `part`（2026-10-18 新增）：调用方已算好送图 part 时直接传入，避免重复算档
    / 重复读盘（如图片模式阶段①②复用同一张图的 part）。不给 = 内部按像素预算现算。
    `_think`（2026-11-27）：None 跟随配置；False 用于标题栏/简单字段抽取等
    不需要思维链的任务，避免用思考额度换一次空正文。"""
    prompt_text = ensure_vision_first(prompt_text)
    cache_key = _vlm_cache_key([image_path], prompt_text)
    _hit = _cache_get(cache_key)
    if _hit is not None:
        return _hit
    content = [
        {"type": "text", "text": prompt_text},
        (part if part is not None else _img_part(image_path)),
    ]
    text = _call_vlm_once(client, content, _max_tokens, _think=_think)
    data = _extract_json(text)
    _cache_put(cache_key, data)
    return data


def _call_vlm_multi(client, image_paths, prompt_text, _max_tokens=8192, timeout=None):
    """与 _call_vlm 相同，但把多张图一次性塞进一条消息（多图多模态），只产生 1 次调用。
       同样带缓存 + 超时重试。timeout / max_tokens 不传时都按页数自动放大（见 vlm_parse_pages）。"""
    prompt_text = ensure_vision_first(prompt_text)
    cache_key = _vlm_cache_key(image_paths, prompt_text)
    _hit = _cache_get(cache_key)
    if _hit is not None:
        return _hit
    content = [{"type": "text", "text": prompt_text}]
    # ★ 2026-10-18：按像素预算送图（PDF 页实测 2150×1521 = 3.3 Mpx/张，4 页/批
    #   就是 13 Mpx 预填充）。与 CAD 模式同一套「传输版优先 + mtime 缓存」。
    _st = {}
    for ip in image_paths:
        content.append(_img_part(ip, stats=_st, tag="pdf批次" if len(image_paths) > 1 else "pdf单页"))
    # 2026-10-16 优化：多页批次输出 JSON 常被固定 8192 截断 → 触发 vlm_parse_pages 降级逐页重发
    #   （同一批图被 AI 看两次）。按页数放大 max_tokens（每页≈4096，与单页 _call_vlm 对齐），让批次尽量
    #   一次出全；下限保 8192，上限 32768（防 _VLM_PAGE_BATCH=0 整本发送时请求过大）。
    _mt = max(int(_max_tokens or 8192), 4096 * len(image_paths))
    if _mt > 32768:
        _mt = 32768
    text = _call_vlm_once(client, content, _mt,
                          timeout=timeout or _vlm_timeout_for(len(image_paths)))
    data = _extract_json(text)
    _cache_put(cache_key, data)
    return data


def _as_result_list(obj):
    """把模型返回值统一成「按页结果数组」。

    模型返回的非标准形态一律在此收敛，避免上层只会喊「未返回数组」然后整份降级：
      · 顶层就是数组 → 直接用
      · 返回 {"pages":[...]} / {"results":[...]} / {"data":[...]} 这类包壳 → 掀掉外壳取内层数组
    返回 list 或 None。"""
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for k in ("pages", "results", "result", "data", "parts", "items"):
            v = obj.get(k)
            if isinstance(v, list):
                return v
    return None
# ============ 3. 页面解析（提示词素材 · 单页 / img 两阶段 / 多页分批）============

# —— 单页 / 多页提示词共用的「静态规则」（单一事实来源，避免两处漂移）——
# 这部分只讲通用判图规则，不随页数变化；单页/多页提示词只在外层壳与输出格式上不同。
_VLM_RULES = """【加工特征规则 — 必须逐条核对】
- ★ 工序由系统规则库统一生成，**不要输出 processes/工序字段**。
- 你只需在 features 里**原样列全**加工特征（每个 ∅ 孔、每条折弯线、每处焊缝各写一条）；
  视觉小模型数数易错且费 token，程序数 ∅/折弯/焊缝 100% 准确。
- 下料方式只作为判定自制/外购的依据（钢板/管 → 激光切割；棒料/塑料 → 机加工）；
  紧固件 make_type="外购"。

【自制/外购铁律】
- 有部件图的 = 自制件（需本厂加工）；只在总装图明细栏出现、无部件图的 = 外购件

【spec 规则 — purchased 必填】
- 只填外形尺寸串，绝不混入图号/Ø符号/材质/数量
- 图号本身就是规格时（M6*50L、16*32*2t、D12.5*d7*15L），spec 直接填图号，不许留空

【parent 规则 — 必填】
- 优先用**标题栏图名**（若图名不是 ASS'Y/总装）
- 其次：part_no 形如「A1-4」「L2-3」时，横杠前那段就是所属部件代号，parent 必须填它（A1 / L2）
- 标题栏/图框上写了所属部件名的，优先填部件名
- 实在看不出才留空，绝不瞎猜

【material 规则】
- 板件/管材/型材/棒料（有外形尺寸、需下料加工的）填**材质牌号**（Q235 / SUS304 / SS401 / PA6 / PE / EVA），
  绝不填「内六角螺丝」这类标准件名——那是紧固件专用
- 只有紧固件/标准件（螺丝 / 螺栓 / 螺母 / 铆钉 / 垫圈 / 脚套 / 管塞 / 管套）才填**物料名**，
  它们按「个/盒」计价，填材质牌号会按重量算错

【自制/外购 — purchased 只放标准件】
- purchased 里只放：螺丝、螺栓、螺母、铆钉、垫圈、脚套、管塞、管套、塑料件这类**无部件图、整件外购**的东西
- 带长度的管材/型材（如 25*12.5*0.9t*2709L、19*1.0t*325L）**不属于 purchased**：
  它们要下料切割，是自制件，必须走 part 类型且 make_type="自制"

【part_no / name 规则】
- part_no = 图号，name = 部件名称，两者不得错位（出现 name 里是尺寸串、part_no 里是牌号即为错位）
- name 只填部件本身的名字；图面上的标记文字（「有圖紙」「품번」「SEE DRAWING」等）**不是部件名**，
  遇到就填 part_no，绝不拿标记当名称
- name 读不清时填 part_no，不要留空也不要臆造

【反幻觉铁律】
- **图名 / 页号 / 型号 / 比例 / 版本 / 尺寸标注 都不是部件**，绝不能写进 parts / purchased
- 不照抄示例；图面看不清填空字符串
- qty/times 必须是整数
- type 只能是 assembly/part/other 之一"""


def vlm_parse_part(image_path, client):
    prompt = ("这是一张部件图。请返回 JSON 数组，元素含："
              "part_no(取右下角图框的图号标识), parent(所属部件/图号), name, spec, "
              "material, qty, make_type(需本厂加工填'自制'，外购成品/标准件填'外购'), "
              "sort_code(数夫分类编号：仅当图框/明细里**真的印着**「分类编号/类别代号/物料分类」"
              "这一项才原样抄，没有就填空字符串，绝不自己编), "
              "features(含孔∅/需焊接/需折弯)。**不要输出 processes/工序字段**（工序由系统规则库统一生成）。\n"
              "注意：凡有部件图的都代表一个需要加工的部件(make_type 多为'自制')。"
              "spec 只填外形尺寸串(如 25*12.5*0.9t*2709L)，不要把图号、∅孔符、材质写进 spec。"
              "若规格含专业缩写/特殊符号（如 刨花/双面/M11暖白/4*8/材质代号/表面处理符），请在 spec 中【同时给出人话解读】，"
              "但【必须原样保留所有尺寸数字与单位】（18mm/0.9t/2709L/Ø50/4*8 等），程序要靠这些数字算材料用量。"
              "例：'18mm刨花双面/M11暖白/4*8' 应写成 '18mm 双面刨花板·M11暖白三聚氰胺封边·4×8尺板料(1220×2440)'。"
              "【务必先分析你看到的这张图片，再依据图面实际内容输出，绝不凭记忆或臆造；"
              "图面看不清的项返回空字符串或省略该字段。】"
              "只返回 JSON。")
    data = _call_vlm(client, image_path, prompt)
    return validate_part_list(data) if isinstance(data, list) else []


@handle_errors(fallback=("other", None))
def vlm_parse_page(image_path, client):
    """单次调用返回 {type, data}。type=assembly/part/other。

    相比「先分类再解析」两步调用，这里把页面判定与内容提取合并进一次请求，
    **每页只调 1 次大模型**（页数越多省得越多），同时让分类与解析共享同一份图面理解，
    避免两次看图给出互相矛盾的结论。"""
    # ★ 2026-11-23（VLM 减负 P1-5）：删掉「从 goods_sort 拉全量分类表塞进 prompt 让模型猜
    #   sort_code」。理由：① 每次单页解析都查一次库 + prompt 膨胀（几十~几百行）；
    #   ② 与多页模板口径冲突（那里明确"图面没有就空、绝不自己编"）；
    #   ③ 猜错会污染 ERP 主数据。现统一口径：图面真的印着分类编号才原样抄，否则空字符串，
    #   ERP 分类匹配交给落库后的主数据规则，不让视觉模型做语义猜号。

    prompt = """你是机械 CAD 图纸分析专家。请完成两件事。

【规格翻译铁律】“spec”字段若含专业缩写/特殊符号（如 刨花/双面/M11暖白/4*8/材质代号/表面处理符），请【同时给出人话解读】，但【必须原样保留所有尺寸数字与单位】（18mm/0.9t/2709L/Ø50/4*8 等）——程序要靠这些数字算材料用量。例：'18mm刨花双面/M11暖白/4*8' 应写成 '18mm 双面刨花板·M11暖白三聚氰胺封边·4×8尺板料(1220×2440)'，不要只留原文、也不要把数字丢掉。

【分类编号铁律】“sort_code” = 数夫 ERP 的**分类编号**（明细栏里可能叫 分类编号 / 类别代号 / 物料分类 / SORTCODE）。
- 只有图面**真的印着这一列或这个字段**时才原样抄进 sort_code（保留前导 0，如 00101）；
- 图面没有就填**空字符串** —— 严禁根据名称 / 材质 / 用途自己编一个编号，程序要靠它去 ERP 取新编码，编错会污染主数据。
- 你不负责从分类列表里"选最匹配"——那是落库后由 ERP 主数据规则做的事，不是看图能可靠判断的。

【先认清这套图纸的标准版式（必须先在图面上找到这几块，再开始解析）】
1) 左上角 = 页号（PAGE / SHEET，如 1/6）：只用于确认这是第几页，**不是部件**。
2) 右上角 = 明细清单（BOM 表）：列通常是 序号 / 代号(图号) / 名称 / 数量 / 材料 / 备注，
   有的图纸还带「分类编号 / 类别代号 / 物料分类」列。
""" + SECOND_SOURCE_RULE + """
3) 右下角 = 标题栏：含 **图名** / 产品名称 / 订单号 / 型号 / 比例 / 版本 / 图号 等字段
   （标签常是中文、英文或韩文：图名 / DWG NAME / TITLE / 产品名称 / PRODUCT NAME /
   订单号 / ORDER NO / MODEL / 型号 / SCALE / REV / 版本）。
   注意「图名」与「产品名称」是**两个不同的字段**：图名描述这张图画的是什么
   （如 ASS'Y / LEG / 前腿），产品名称才是这台产品的名字（如 二层次卧床头柜），
   订单号是客户的单号（如 无锡26040277）——三者不要互相冒充。
4) 图形区（中间大片）：视图与尺寸标注。尺寸标注（如 ∅8.2、R5、25×12.5×0.9t×2709L）
   是**某个部件的规格或加工特征**，不是独立的部件行。

【图名的正确用法——最容易出错，务必照做】
标题栏里的「图名」描述的是**这一张图画的是什么**，它给的是层级信息，**绝不是一个部件**：
· 图名含 ASS'Y / ASSY / 总装图 → 本页是**总装图**：type=assembly，图名本身**不输出为部件**。
· 图名是某个部件名（如 LEG / LEG ASS'Y / FRAME / BRACKET / 前腿）→ 本页画的就这个部件，
  把它填进部件的 parent（所属部件）；同样**不要把图名单独输出成一个部件行**。
· 图名也可能同时出现在明细清单的某一行里：那是正常的明细行，
  **有明细清单时**只有清单里的行才算部件/物料；整页确实没有明细清单时，
  按上面「第二来源」口径登记（带引线/带编号的部件标注 + 截面表）。
· **product（产品名）优先取标题栏「产品名称」字段原样**；只有该字段不存在时才用图名代替，
  绝不能用尺寸标注、型号或订单号冒充产品名。

【第一步】判断页面类型
- assembly：有明细清单且行数≥2，或 图名含 ASS'Y/总装（有多个子部件）
- part：部件图（图区只有一套视图，没有明细清单）
- other：封面/目录/说明页
【第二步】按类型输出 data
=== 若 type=assembly，data 格式 ===
{
"drawing_title": "标题栏图名原样（如 ASS'Y）",
"page_no": "左上角页号",
"model": "型号",
"scale": "比例",
"rev": "版本",
"product": "标题栏「产品名称」字段原样（没有该字段才用图名，如 办公椅）",
"product_no": "产品图号",
"order_no": "标题栏「订单号/合同号」原样（如 无锡26040277；没有就空字符串）",
"assemblies": [
{"name": "部件代号", "part_no": "部件图号", "qty": 1}
],
"purchased": [
{"part_no": "图号/标准号", "name": "名称", "material": "物料名",
"qty": 8, "spec": "规格", "parent": "所属部件", "sort_code": "分类编号(图面没有就空字符串)"}
]
}
=== 若 type=part，data 格式（推荐带包壳，也接受纯数组）===
{
"drawing_title": "标题栏图名原样（如 LEG）",
"page_no": "左上角页号",
"parts": [
{
"part_no": "图号", "parent": "所属部件", "name": "部件名",
"spec": "外形尺寸串", "material": "材质", "qty": 4,
"unit": "用量单位(BOM计量口径,照图面判定: 个/kg/m/根/套/张)",
"make_type": "自制/外购",
"sort_code": "数夫分类编号（图面没有这一列就填空字符串，绝不自己编）",
"features": ["∅6.3孔×2", "折弯"]
}
]
}
=== 若 type=other，data 为 null ===
【最终输出格式】严格返回单个 JSON 对象：
{
"type": "assembly | part | other",
"evidence": "你在这张图上真实看到的判定依据",
"data": { ... 或 [...] 或 null }
}
""" + _VLM_RULES + """
【示例 — 仅作格式参考，绝不可照抄，必须按你看到的真实图面输出】
某办公椅 PDF 第 1 页为总装图（标题栏图名 ASS'Y，明细清单 4 行），则输出：
{
"type": "assembly",
"evidence": "标题栏图名 ASS'Y，右上角明细清单 4 行，符合 assembly",
"data": {"drawing_title": "ASS'Y", "page_no": "1/6", "product": "办公椅", "product_no": "OC-001",
"assemblies": [{"name": "A1", "part_no": "OC-A1", "qty": 2}],
"purchased": [{"part_no": "6003-2RS", "name": "轴承", "material": "轴承钢", "qty": 8, "spec": "6003-2RS", "parent": "A1"}]}
}
先分析图面，再按格式输出。只返回 JSON。"""
    raw = _call_vlm(client, image_path, prompt)
    data = validate_page_result(raw)
    if isinstance(data, dict) and data.get("type") in ("assembly", "part", "other"):
        return data.get("type"), data.get("data")
    return "other", None


# —— img 模式（以图识别BOM结构）的两阶段提示词素材 ——
# 2026-10-09：本地小模型（qwen3-8b-fp8）一次出 JSON 极不稳定，把「看懂图」与「按格式填空」拆开。
_IMG_DESC_PROMPT = (
    "请仔细阅读这张 CAD/产品图纸（可能是总装图、部件图或现场照片），用中文逐条列出你看到的内容：\n"
    "1) 产品名称 / 型号 / 图号 / 订单号（标题栏里的字段，没有就写「未标注」）；\n"
    "2) 所有可见的部件，按功能分组（如 立柱组件 / 扶手组件 / 玻璃组件 / 连接紧固件）；\n"
    "3) 每个上层部件下有哪些子部件或物料：名称、材质（如 304不锈钢 / 夹胶玻璃）、规格尺寸、数量，"
    "以及它是否像需要本厂加工的部件（图上有板厚 / 折弯 / 焊接 / 拉丝这类标注）；\n"
    "4) 图上标注的关键尺寸（高度、管径、板厚、玻璃厚度等）。\n"
    "只做客观描述，看不清就写「未标注」。**不要输出 JSON**，也不要凭记忆编造没看到的东西。"
)

_RENDER_INFER_DESC_PROMPT = (
    "这是一张**产品外观渲染图 / 效果图**，不是工程图纸，图上通常看不到内部结构。"
    "请基于产品的外观（外壳形态、可见接口 / 开孔、尺寸比例、材质质感、产品类型）"
    "**推测其内部可能由哪些部件组成**，例如：外壳 / 面板、内部支架 / 框架、驱动 / 电机、"
    "控制板 / 线路板、电源、管线 / 线缆、紧固件 / 连接件等。"
    "只列你较有把握的，并给每条一个「不确定度」(高 / 中 / 低) 与推测依据；"
    "严禁把猜测当作确定事实，也不要输出 JSON。"
)

# —— 渲染效果图 →「推测版 BOM」的少样本 + 规则（genbom 用，2026-10-16）——
# 背景：工程图模板（_IMG_FEW_SHOT/_IMG_BOM_RULES）把「非工程图纸」一律判成 type=other，
# 于是渲染效果图永远 0 件。这里给渲染图一套**专用**模板：明确「只要图里有产品实体，
# 一律按 assembly 输出推测 BOM」，并把「不确定度 + 依据」写进 assumptions，供人工核对。
_RENDER_FEW_SHOT = """
【示例 — 一张浴室柜渲染效果图的正确「推测 BOM」（仅照格式与判法，勿照抄到别的产品）】
{"type":"assembly","evidence":"渲染图：镜柜(镜面门+开放格+灯带)+台面+地柜(平开门+抽屉)，典型浴室柜组合，无工程标注","data":{
 "product":"现代浴室柜（镜柜+地柜组合）","product_no":"YSG-001",
 "assemblies":[
   {"name":"镜柜组件","part_no":"YSG-001-A1","qty":1},
   {"name":"地柜组件","part_no":"YSG-001-A2","qty":1},
   {"name":"台面盆组件","part_no":"YSG-001-A3","qty":1},
   {"name":"五金电气附件","part_no":"YSG-001-A4","qty":1}],
 "purchased":[
   {"part_no":"YSG-001-A1-1","name":"镜柜柜体","material":"多层板","qty":1,"spec":"约800*440*150mm(估)","parent":"镜柜组件","make_type":"自制"},
   {"part_no":"YSG-001-A1-2","name":"镜门","material":"银镜+铝框","qty":2,"spec":"约400*440mm(估)","parent":"镜柜组件","make_type":"外购"},
   {"part_no":"YSG-001-A2-1","name":"地柜柜体","material":"多层板","qty":1,"spec":"约800*540*450mm(估)","parent":"地柜组件","make_type":"自制"},
   {"part_no":"YSG-001-A2-2","name":"柜门","material":"木饰面门板","qty":1,"spec":"约400*540mm(估)","parent":"地柜组件","make_type":"自制"},
   {"part_no":"YSG-001-A2-3","name":"抽屉","material":"多层板+木饰面","qty":2,"spec":"约400*260mm(估)","parent":"地柜组件","make_type":"自制"},
   {"part_no":"YSG-001-A3-1","name":"台面","material":"石英石/岩板","qty":1,"spec":"约800*500*20mm(估)","parent":"台面盆组件","make_type":"外购"},
   {"part_no":"YSG-001-A3-2","name":"台下盆","material":"陶瓷","qty":1,"spec":"约500*400mm(估)","parent":"台面盆组件","make_type":"外购"},
   {"part_no":"YSG-001-A3-3","name":"水龙头","material":"不锈钢/铜","qty":1,"spec":"单孔冷热","parent":"台面盆组件","make_type":"外购"},
   {"part_no":"YSG-001-A4-1","name":"铰链","material":"不锈钢阻尼铰链","qty":2,"spec":"","parent":"五金电气附件","make_type":"外购"},
   {"part_no":"YSG-001-A4-2","name":"抽屉滑轨","material":"三节阻尼滑轨","qty":4,"spec":"","parent":"五金电气附件","make_type":"外购"},
   {"part_no":"YSG-001-A4-3","name":"LED灯带","material":"LED灯带+驱动","qty":1,"spec":"柜体周边一圈(估)","parent":"五金电气附件","make_type":"外购"}],
 "assumptions":["镜柜内部层板按可见开放格推测为3层（不确定度：中）","柜体板材厚度按行业常规18mm假设（不确定度：中）"],
 "data_gaps":["镜柜层板数量与五金孔位需厂家图纸确认","下水/角阀/电源位置需水电图确认","所有尺寸为按外观比例的估算值，需以实测替换"]}}
【示例结束】"""

_RENDER_BOM_RULES = """你面对的是**产品外观渲染图 / 效果图 / 实拍照片**（不是工程图纸）：图上常常没有图号、
球标、明细表、剖面和尺寸标注。业务上需要一份**「推测版」BOM** 供前期估价，请基于外观**推测内部组成**后输出 BOM JSON。

【第一步 判定 type（最关键）】
- 只要图里是一台/一件**产品实体**（家具、柜体、栏杆、设备、灯具……），无论有没有工程标注，
  **一律输出 type="assembly"**，并按外观推测其部件。渲染图 / 照片**绝不允许**判成 other。
- 只有当图确实是**封面 / 目录 / 纯文字说明页 / 与产品完全无关**时才输出 other（data 为 null）。

【第二步 按 type=assembly 输出 data】
{"product":"标题栏「产品名称」原样（没有该字段才用图名/外观判定，不要用型号冒充）","product_no":"编号(可空)",
 "order_no":"标题栏「订单号/合同号」原样（没有就空字符串）",
 "overall_dims":{"length_mm":0,"depth_mm":0,"height_mm":0,"confidence":"高/中/低","basis":"尺寸依据"},
 "assemblies":[{"name":"部件名(按功能分组)","part_no":"编号","qty":1}],
 "purchased":[{"part_no":"编号","name":"部件名","material":"材质或物料名","qty":1,
   "spec":"外形规格串或估算尺寸","parent":"所属部件名","make_type":"自制或外购",
   "sort_code":"数夫分类编号（图面没有这一列就填空字符串，绝不自己编）"}],
 "assumptions":["推断依据 + 不确定度(高/中/低)"],"data_gaps":["需人工/厂家确认项"]}

【BOM 结构铁律 — 必须照做】
- 层级：产品 → 上层部件（assemblies，按功能分组）→ 子部件（purchased，每行 parent 指回部件名）。
- 图号规则：部件 part_no 用「产品编号-A序号」合成（如 YSG-001-A1）；部件 part_no = 所属部件 part_no + "-序号"
  （如 YSG-001-A1-1）。不这么做，部件会被拍平挂到产品下，部件层级就丢了。
- 自制/外购：需要下料 / 开料 / 封边 / 钻孔 / 折弯 / 焊接的 → 自制；
  整件买来直接装的（五金 / 玻璃 / 陶瓷盆 / 成品管件 / 灯具 / 石材台面）→ 外购。
  **不要输出 processes/工序字段** —— 工序由系统规则库统一生成。
- qty / times 用整数；单位非「个」时用小数（如 1.2 米填 1.2）。
- spec 只填外形尺寸串；尺寸没有就写「约…(估)」，**绝不臆造精确值**。
- overall_dims：整件产品长/深/高（mm）。渲染图/照片没有比例尺，只能按品类常规外廓估算，
  confidence 填「低」，basis 写「单图无比例尺，按品类估算」；三轴都猜不出就填 0。
- 渲染图/照片没有可见图号时，product_no 与所有 part_no 一律留空，系统统一编号；
  **严禁照抄示例中的 YSG-001**（示例只提供格式，不提供内容）。
- assumptions 必须写清「推测依据 + 不确定度」，方便人工核对。
- data_gaps 列出单图无法确定、必须人工 / 厂家资料补充的项。
【反幻觉】图名 / 水印 / 品牌 logo 不是部件；看不清就不要写。
只返回单个 JSON 对象：{"type":"assembly","evidence":"判定依据","data":{...}}。"""

_IMG_FEW_SHOT = """
【示例 — 另一张真实图纸（单板立柱玻璃栏杆 HLBD15）的正确输出】
⚠ 只供你**照格式与判法**参考，严禁把示例内容抄到别的图纸上；你必须按自己看到的真实图面输出。
{
"type": "assembly",
"evidence": "总装图：一张图画出立柱+扶手+玻璃+底部膨胀螺栓，带球标引线与明细",
"data": {
  "product": "单板立柱玻璃栏杆 HLBD15",
  "product_no": "HLBD15",
  "assemblies": [
    {"name":"立柱组件","part_no":"HLBD15-A1","qty":1},
    {"name":"扶手组件","part_no":"HLBD15-A2","qty":1},
    {"name":"玻璃组件","part_no":"HLBD15-A3","qty":1},
    {"name":"连接紧固件","part_no":"HLBD15-A4","qty":1}
  ],
  "purchased": [
    {"part_no":"HLBD15-A1-1","name":"单边立柱","material":"SUS304","qty":1,"spec":"板厚T6 拉丝","parent":"立柱组件","make_type":"自制"},
    {"part_no":"HLBD15-A2-1","name":"不锈钢扶手管","material":"SUS304","qty":1.2,"spec":"Ø50*1.5","parent":"扶手组件","make_type":"外购"},
    {"part_no":"HLBD15-A2-2","name":"弯头","material":"弯头","qty":1,"spec":"Ø50","parent":"扶手组件","make_type":"外购"},
    {"part_no":"HLBD15-A3-1","name":"钢化夹胶玻璃","material":"夹胶玻璃","qty":1,"spec":"5+5 PVB","parent":"玻璃组件","make_type":"外购"},
    {"part_no":"HLBD15-A3-2","name":"不锈钢玻璃夹件","material":"SUS304","qty":2,"spec":"43*90","parent":"玻璃组件","make_type":"外购"},
    {"part_no":"HLBD15-A4-1","name":"固定套","material":"固定套","qty":1,"spec":"","parent":"连接紧固件","make_type":"外购"},
    {"part_no":"HLBD15-A4-2","name":"膨胀螺栓","material":"膨胀螺栓","qty":4,"spec":"M12","parent":"连接紧固件","make_type":"外购"}
  ],
  "assumptions": ["以 1 根立柱 + 1.2m 标准栏杆段 为 1 个标准单元计算用量"],
  "data_gaps": ["玻璃分格尺寸需平面布置图确认","夹胶玻璃配置(5+5/6+6)需按设计确认"]
}
}
【示例结束】"""

_IMG_BOM_RULES = """你现在要按**这个图的真实内容**输出 BOM 结构 JSON（参考上面示例的格式与判法）。

【第一步】判断页面类型 type：
- assembly：总装图 / 产品图（画了整个产品，或有多个部件、球标引线、明细清单）
- part：单一部件图（只有一套视图、没有部件层级）
- other：封面 / 纯说明页 / 与产品无关

【第二步】按 type=assembly 输出 data
=== type=assembly 时 ===
{"product":"标题栏「产品名称」原样（没有该字段才用图名）","product_no":"图号(可空)",
 "order_no":"标题栏「订单号/合同号」原样（没有就空字符串）",
 "overall_dims":{"length_mm":0,"depth_mm":0,"height_mm":0,"confidence":"高/中/低","basis":"尺寸依据"},
 "assemblies":[{"name":"部件名（按功能分组，如 立柱组件/扶手组件/玻璃组件/连接紧固件）","part_no":"部件图号(可空)","qty":1}],
 "purchased":[{"part_no":"图号/型号(可空)","name":"名称","material":"材质牌号或物料名","qty":1,
               "spec":"外形规格串","parent":"所属部件名","make_type":"自制或外购",
               "sort_code":"数夫分类编号（图面没有这一列就填空字符串，绝不自己编）"}],
 "tech_requirements":["图纸「技术要求」框里的逐条文字（原样抄录，没有就空数组 []）"],
 "process_requirements":["图纸「工艺要求」框里的逐条文字（原样抄录，常在右上角/右下角标题栏附近，没有就空数组 []）"],
 "assumptions":["量化基准假设……"],"data_gaps":["人兜底缺口……"]}
=== type=part 时 ===
{"drawing_title":"标题栏图名",
 "parts":[{"part_no":"图号","parent":"所属部件","name":"部件名","spec":"外形尺寸串","material":"材质",
           "qty":1,"unit":"个/kg/m/根/套/张","make_type":"自制或外购",
           "features":["∅6.3孔×2","折弯"]}],
 "tech_requirements":["本部件图「技术要求」框里的逐条文字（原样抄录，没有就空数组 []）"],
 "process_requirements":["本部件图「工艺要求」框里的逐条文字（原样抄录，没有就空数组 []）"]}

【BOM 结构铁律 — 必须照做】
- 层级：产品 → 上层部件（assemblies，按功能分组）→ 子部件（purchased 每行用 parent 指回所属部件名）。
- **图号规则（决定层级，最关键）**：系统靠「图号前缀」自动推导 BOM 层级，所以
  ① 每个部件必须有 part_no：有图面代号就照抄（如 HLBD15-HJTL01），
     图面没有就**用「产品图号-A序号」合成**（A1 / A2 / A3…，如 HLBD15-A2）；
  ② 每个子部件的 part_no 必须以所属上层部件的 part_no 开头再加「-序号」
     （如部件 HLBD15-A2 → 部件 HLBD15-A2-1、HLBD15-A2-2）。
     不这么做，部件会被拍平挂到产品下，部件层级就丢了。
- 自制/外购（最关键）：图上有**板厚标注 / 折弯 / 焊接 / 拉丝 / 需下料长度**的部件 = 自制
  （make_type="自制"）；整件买来直接装的（玻璃 / 五金 / 标准件 / 成品管件）
  = 外购（make_type="外购"）。**不要输出 processes/工序字段**，工序由系统规则库统一生成。
- qty / times 必须是整数；单位不是「个」时用小数（如扶手管 1.2 米填 1.2）。
- spec 只填外形尺寸串（如 Ø50*1.5、25*12.5*0.9t*2709L、5+5 PVB），绝不混入图号/材质/数量。
- overall_dims：整件产品的长/深/高（mm）。图上有多视图/尺寸标注时按标注；只有照片/效果图时
  按品类常规外廓估算，`confidence` 如实填「低」并在 `basis` 写「单图无比例尺，按品类估算」；
  三轴一个都猜不出就填 0，绝不编精确数。
- 照片/效果图没有可见图号时，product_no 与所有 part_no 一律留空，系统会统一编号；
  **严禁照抄示例中的 YSG-001 / HLBD15**（示例只用于格式，不用于内容）。
- material：板 / 管 / 型材填材质牌号（Q235 / SUS304）；玻璃 / 五金 / 标准件填物料名（夹胶玻璃 / 膨胀螺栓 / 固定套）。
- assumptions：写出你量化时用的基准假设（如「以 1 根立柱 + 1.2m 段为 1 个标准单元」），让人工可核对。
- data_gaps：列出单图无法确定、必须人工/厂家资料补充的项（分格尺寸、内部部件图、安装方式、单价等）。
【反幻觉】图名 / 页号 / 型号 / 比例 / 尺寸标注 **不是部件**，绝不写进 purchased / parts；
看不清就填空字符串，绝不臆造。
只返回单个 JSON 对象：{"type":"assembly|part|other","evidence":"判定依据","data":{...}}。"""

# 模型写不出来时的确定性兜底（保证日志里一定有「量化假设」与「人兜底缺口」两段，
# 这两段是「以图识别BOM结构」输出逻辑的固定部分，不该依赖小模型的写作能力）
_IMG_FALLBACK_ASSUMPTIONS = ["以 1 个主构件 + 1.2m 标准段 为 1 个标准单元估算用量（按实际工程量调整）"]
_IMG_FALLBACK_GAPS = [
    "部件用量 / 采购单价需用 ERP 价格主数据替换参考价",
    "主构件内部部件图（板料展开、焊缝）需厂家资料或实测补充",
    "分格 / 排布尺寸与安装方式需现场或平面布置图确认",
]


@handle_errors(fallback=("other", None, [], []))
def vlm_parse_drawing_image(image_path, client, progress_cb=None, skill_prompt2=""):
    """单张图纸/照片 → BOM 结构。返回 (ptype, pdata, assumptions, data_gaps)。

    skill_prompt2：技能系统注入的「阶段②抽取」提示词（完整自包含）；为空则用默认模板。

    2026-10-09 为本地小模型（qwen3-8b-fp8 这类）改成 **两阶段**：
      ① 描述阶段：只要求中文逐条描述图面（不要求 JSON）——
         小模型「描述」远比「一次吐结构化 JSON」稳定；
      ② 抽取阶段：把 ①的描述 + HLBD15 少样本示例一起喂进去，模型只做「按格式填空」。
    再叠加确定性兜底，小模型写不出来的内容由引擎补齐：
      · make_type：以模型给的为准，没给才按 外购 兜底（见 _finalize_vlm_parse）；
      · assumptions / data_gaps：模型没给时用 _IMG_FALLBACK_* 模板。

    progress_cb(pct, stage)：2026-10-16 优化 —— 把「阶段①图面描述 / 阶段② BOM 抽取」等节点
      实时推给界面。原先这两个长耗时 VLM 调用之间没有任何进度点，单次调用超时 _VLM_TIMEOUT=600s，
      等待期间进度条与日志都静止在初始「3% 准备中」，看起来像卡死；现在阶段文案会变，
      用户能区分「在等模型」和「真卡死」。
    """
    def _prog(pct, stage):
        if callable(progress_cb):
            try:
                progress_cb(max(0, min(100, int(pct))), stage)
            except Exception:      # noqa: BLE001
                pass
    _prog(8, "视觉大模型识别中（单图）")
    # ★ 2026-10-18：一次算档、两阶段复用 —— 阶段①②送的是同一张图，档位与
    #   `<stem>.ai{N}.jpg` 缓存都只付一次代价（否则超大图要压两遍）。
    _stats = {}
    _try_ms = None
    try:
        from common.image_utils import pixel_budget
        _try_ms = pixel_budget(image_path, budget_px=_IMG_PX_BUDGET,
                               max_side=0 if _IMG_PX_BUDGET else 1800)
    except Exception:                                            # noqa: BLE001
        _try_ms = 0
    _p1 = _img_part(image_path, max_side=_try_ms, stats=_stats, tag="img阶段①")
    # ★ 2026-11-23（VLM 减负 P1-6）：两阶段默认合并为一次抽取 —— 同一张图不再送 2 次。
    #   阶段①（中文描述）是 2026-10-09 为本地 8B 小模型设计的兜底：先描述再填空，
    #   对主流 VL 模型（qwen3-vl / doubao / deepseek-vl）不必要，纯多付一次预填充。
    #   需要时设 CAD_VLM_IMG_TWO_STAGE=1 一键回退到原两阶段（小模型调试用）。
    _two_stage = os.environ.get("CAD_VLM_IMG_TWO_STAGE", "0") == "1"
    # ---------- 阶段①：中文描述（可选，默认跳过） ----------
    desc = ""
    if client is not None and _two_stage:
        _prog(12, "阶段① 图面描述 · 等待模型返回")
        try:
            c1 = [
                {"type": "text", "text": _IMG_DESC_PROMPT},
                _p1,
            ]
            desc = str(_call_vlm_once(client, c1, 2048, _think=False) or "").strip()
        except InterruptedError:
            raise                      # 2026-10-21：取消必须上抛，不能被「兜底改用原图」吞掉
        except Exception as e:                                       # noqa: BLE001
            print(f"[img] 阶段①图面描述失败（改用原图直接抽取）：{type(e).__name__}: {e}")
    if desc:
        print(f"[img] 阶段①图面描述 {len(desc)} 字 → 进入阶段②结构化抽取")

    # ---------- 阶段②：按格式抽取（少样本 + 描述 + 原图） ----------
    _prog(35, "阶段② BOM 结构抽取 · 等待模型返回")
    # ★ 2026-10-16c（技能系统）：skill_prompt2 非空 → 用它替换默认抽取模板
    prompt = (skill_prompt2 or (_IMG_FEW_SHOT + "\n" + _IMG_BOM_RULES))
    if desc:
        prompt += "\n\n【你对这张图已完成的描述（以它为准，不要引入描述以外的东西）】\n" + desc[:4000]
    raw = _call_vlm(client, image_path, prompt, _max_tokens=4096, part=_p1)
    data = validate_page_result(raw)
    _prog(55, "视觉大模型识别完成")
    if isinstance(data, dict) and data.get("type") in ("assembly", "part", "other"):
        d = data.get("data")
        asm = (d or {}).get("assumptions") or [] if isinstance(d, dict) else []
        gap = (d or {}).get("data_gaps") or [] if isinstance(d, dict) else []
        # 确定性兜底：小模型常写不出这两段，用模板补上（人工仍可在 BOM 页调整）
        asm = [str(x).strip() for x in asm if str(x).strip()] or list(_IMG_FALLBACK_ASSUMPTIONS)
        gap = [str(x).strip() for x in gap if str(x).strip()] or list(_IMG_FALLBACK_GAPS)
        return data.get("type"), d, asm, gap
    return "other", None, list(_IMG_FALLBACK_ASSUMPTIONS), list(_IMG_FALLBACK_GAPS)


def vlm_infer_render_bom(image_path, client, skill_prompt=""):
    """genbom / 渲染图专用：对**渲染效果图（外观图）**做「推测内部部件」推理。

    skill_prompt：技能系统注入的「推测 BOM」提示词（完整自包含）；为空则用默认渲染模板。

    渲染图本身没有可制造 BOM（这就是之前「效果图」0 件、估价 404 的根因）。这里让 VLM
    基于外观**推测**内部可能的组成部件，输出与 vlm_parse_drawing_image 同构的
    (ptype, pdata, assumptions, data_gaps)，但内容明确是「推测」、需人工确认。

    ★ 2026-10-16 关键修复：旧实现复用了**工程图纸**模板（_IMG_FEW_SHOT/_IMG_BOM_RULES），
      其规则把「非工程图纸」判成 type=other → 渲染图永远 0 件（实测模型回复：
      「这是渲染图，非工程图纸……无法转化为标准 BOM」）。现改用渲染图专用模板
      （_RENDER_FEW_SHOT/_RENDER_BOM_RULES），要求「图中有产品实体就必须输出 assembly」；
      若第一次仍返回 other，再用一句更强硬的指令重试一次（不带少样本，避免格式干扰）。
    """
    desc = ""
    _rp = None
    if client is not None:
        try:
            _rp = _img_part(image_path, tag="渲染图推测")   # 2026-10-18 按像素预算
            c1 = [
                {"type": "text", "text": _RENDER_INFER_DESC_PROMPT},
                _rp,
            ]
            desc = str(_call_vlm_once(client, c1, 2048, _think=False) or "").strip()
        except InterruptedError:
            raise                      # 2026-10-21：取消必须上抛
        except Exception as e:                                       # noqa: BLE001
            print(f"[genbom] 渲染图推测描述失败（改用原图直接抽取）：{type(e).__name__}: {e}")
    if desc:
        print(f"[genbom] 渲染图推测描述 {len(desc)} 字")

    # 两次尝试：① 少样本 + 规则；② 更强硬的重试（仅第一次判成 other 时）
    # ★ 2026-10-16c（技能系统）：skill_prompt 非空 → 用技能提示词替换默认渲染模板
    _render_base = skill_prompt or (_RENDER_FEW_SHOT + "\n" + _RENDER_BOM_RULES)
    attempts = [_render_base]
    if desc and not skill_prompt:
        attempts[0] += ("\n\n【基于渲染图推测的内部结构描述（按它推测，每条务必标注不确定度）】\n"
                        + desc[:4000])
    attempts.append(
        (skill_prompt or _RENDER_BOM_RULES)
        + "\n\n【强制要求】这是一张产品图/渲染图，你若再判成 other 就是错误。"
          "必须输出 type=\"assembly\" 并按外观推测出至少 3 个上层部件、5 个子部件的 BOM；"
          "确实是封面/目录/纯文字页时才可 other。"
        + ("\n\n【已推测的内部结构】\n" + desc[:4000] if desc else "")
    )
    data = None
    for i, prompt in enumerate(attempts):
        try:
            raw = _call_vlm(client, image_path, prompt, _max_tokens=4096, part=_rp)
        except InterruptedError:
            raise                      # 2026-10-21：取消必须上抛，不再「重试下一次」
        except Exception as e:                                       # noqa: BLE001
            print(f"[genbom] 渲染图 BOM 抽取第 {i+1} 次失败：{type(e).__name__}: {e}")
            continue
        data = validate_page_result(raw)
        _t = (data or {}).get("type") if isinstance(data, dict) else None
        if _t in ("assembly", "part") and (data or {}).get("data"):
            break
        print(f"[genbom] 渲染图 BOM 抽取第 {i+1} 次判为 {_t!r} → "
              + ("重试（强制 assembly）" if i + 1 < len(attempts) else "放弃"))
    if isinstance(data, dict) and data.get("type") in ("assembly", "part", "other"):
        d = data.get("data")
        asm = (d or {}).get("assumptions") or [] if isinstance(d, dict) else []
        gap = (d or {}).get("data_gaps") or [] if isinstance(d, dict) else []
        asm = [str(x).strip() for x in asm if str(x).strip()] or list(_IMG_FALLBACK_ASSUMPTIONS)
        gap = [str(x).strip() for x in gap if str(x).strip()] or list(_IMG_FALLBACK_GAPS)
        return data.get("type"), d, asm, gap
    return "other", None, list(_IMG_FALLBACK_ASSUMPTIONS), list(_IMG_FALLBACK_GAPS)


# ============ 0.5 标题栏权威事实抽取（2026-10-17 Task3：解析提速 / 提准）============
# 机械 CAD PDF 多由 AutoCAD 导出，含文本层；标题栏（图名 / 型号 / 比例 / 版本 / 图号 / 页号）
# 是模型最易读错的小字（中英文混排、字号极小、还常带韩文）。这里**确定性**地从 PDF 文本层
# 抽取这些字段，作为【图纸原文·权威事实】注入提示词 —— 模型直接采用、不必从图中重读小字、
# 也不必自行换算单位，既少出错又少花 token（解析更快）。无文本层（扫描件）→ 返回空 → 不注入，
# 行为零风险回退到原样。
# ★ 2026-11-14 已删除 _TITLE_RULES：全仓 0 引用（本文件只定义不读），
#   标题栏字段识别实际走下面的 _TITLE_LABEL_WORDS（位置感知，比纯正则稳）。
#   留着会让后来者以为改这里能改抽取口径 —— 实际改了不生效（误导型死规则）。
# 这些词出现在「值」里说明命中的是 BOM 表头（图号 名称 数量 …）而非标题栏，必须丢弃，
# 否则会把整行表头当成一个图号塞给模型。
_TITLE_VALUE_REJECT = ("名称", "材料", "数量", "规格", "备注", "序号", "单位", "工艺", "表面", "处理")
# 位置感知抽取用的「标签词 → 字段」映射（小写匹配），比纯正则更稳：
# 标题栏标签与值常是**相邻文本词**，get_text("text") 会把整行拼一起导致「图名=TITLE」把标签当值。
# ★ 2026-10-22（用户反馈「订单号没抓取到」）：补 order_no —— 图森标题栏「订单号：」与值
#   「无锡26040277」上下竖排（右带恒空），靠下方竖带兜底取值（见 _title_vals_vband）。
_TITLE_LABEL_WORDS = {
    "drawing_title": ("图名", "图纸名称", "dwgname", "title", "图纸标题"),
    "model":         ("型号", "机型", "model"),
    "scale":         ("比例", "比例尺", "scale"),
    "rev":           ("版本", "版次", "rev", "revision"),
    "drawing_no":    ("图号", "drawingno", "dwgno", "代号"),
    "page_no":       ("页号", "页码", "page", "sheet"),
    "order_no":      ("订单号", "定单号", "合同号", "生产单号", "工单号",
                      "指令单号", "任务单号", "订单编号", "orderno", "pono"),
    # ★ 2026-10-22（用户反馈「产品名称（总装图名称）没抓取到」）：图森标题栏
    #   「产品名称：」与值「二层次卧床头柜」上下竖排，与订单号同款右带恒空。
    #   ⚠ 不收裸「品名/名称」——那是 BOM 表头词，会抢注成产品名。
    "product_name":  ("产品名称", "productname", "product_name"),
    "project_name":  ("工程名称", "项目名称", "工程名", "projectname", "project_name"),
}
# 任何字段标签词本身都不能当值（如占位符 TITLE / SCALE / 图名）。
_TITLE_LABEL_TOKEN_SET = set()
for _w in _TITLE_LABEL_WORDS.values():
    _TITLE_LABEL_TOKEN_SET.update(_w)
# 值若以这些前缀开头，基本是又抓到了标签词（占位符 TITLE / 误抓 DWG. / SCALE 等），必须丢弃。
_TITLE_VALUE_BAD_PREFIX = ("dwg", "drawing", "title", "scale", "model", "page", "sheet",
                           "rev", "name", "no", "图", "比", "型", "代", "版")
_TITLE_FIELD_ZH = {"drawing_title": "图名", "model": "型号", "scale": "比例",
                   "rev": "版本", "drawing_no": "图号", "page_no": "页号",
                   "order_no": "订单号", "product_name": "产品名称",
                   "project_name": "工程名称"}

# ============ 明细清单（BOM 表）确定性抽取（2026-10-17 解析提速 #2）============
# 模型最高频错在 数量(qty)/材料/图号，而这些常是文本层里的规整表格。检测到表头就抓后续
# 表格行原文，作为权威事实注入，模型直接采用、不必从图中重读小字 → 更准且更快。
#
# ★ 2026-10-17（P0#2 升级·位置感知）：初版按纯文本行抽取，列与列的对应关系全靠模型
#   自己悟；现改用 get_text("words") 坐标（Task3 标题栏同款思路）——y 聚类成行、行内
#   按 x 排序、再按**表头列锚点**把每个词归入对应列，渲染成「列名=值」对齐行。
#   于是 qty/材料/图号是确定性对齐的，不再依赖模型猜列位。ASCII 列名一律词边界匹配
#   （防 "no" 命中 "name" 之类误报）。聚类失败（无文本层/异形表）→ 回退纯文本行版本。
_BOM_HEADER_RX = re.compile(
    r"(明细\s*清单|明细表|BILL\s*OF\s*MATERIAL|\bBOM\b|序号|ITEM\s*NO|项次)", re.IGNORECASE)
_BOM_COL_TOKENS = ("序号", "编号", "项目号", "item", "itemno", "no", "no.",
                   "图号", "代号", "件号", "partno", "part_no", "part", "dwg", "drawing",
                   "名称", "品名", "部件名", "描述", "name", "description", "desc",
                   "数量", "件数", "用量", "qty", "quantity", "count",
                   "材料", "材质", "牌号", "material", "mat",
                   "备注", "注释", "remark", "note", "notes", "comment", "comments")
# 撞到这些短标题栏标签行即认为明细表结束（避免把标题栏吞进明细）
_BOM_STOP_LABEL_RX = re.compile(
    r"^\s*(图名|型号|比例|版本|图号|MODEL|TITLE|SCALE|REV|DW[GG]\s*NAME|PAGE|SHEET)\b",
    re.IGNORECASE)
_BOM_MAX_ROWS = 60
_BOM_MAX_CHARS = 1600
_BOM_MAX_INJECT_ROWS = 40      # 注入提示词时最多展示的行数（避免 prompt 过长）
_BOM_ROW_Y_TOL = 2.5           # 同一表格行的 y 容差（pt）：取行距一半以下，防同行被切断
_BOM_COL_GAP_FACTOR = 2.5      # 行间隔 > 中位行距×该系数 → 判定表格结束
# 表头列名 → 归一到哪个概念列（渲染与结构化核对共用同一套锚点）
_BOM_COL_CONCEPT = (
    ("seq",      ("序号", "编号", "项目号", "项次", "item", "itemno", "no", "no.")),
    ("part_no",  ("图号", "代号", "件号", "partno", "part_no", "part", "dwg", "drawing")),
    ("name",     ("名称", "品名", "部件名", "描述", "name", "description", "desc")),
    ("qty",      ("数量", "件数", "用量", "qty", "quantity", "count")),
    ("material", ("材料", "材质", "牌号", "material", "mat")),
    # ★ 2026-10-29 数夫分类编号 SortCode：明细栏带这一列时抽出来，直接喂给 ERP 取号。
    #   放在 material 之后、remark 之前：表头「分类编号」同时含「编号」，seq 锚点先建
    #   先得（_bom_header_cols 里 dict 顺序 = 概念顺序），不会被这里抢走序号列。
    ("sort_code", ("分类编号", "类别编号", "类别代号", "物料分类", "分类码",
                   "sortcode", "sort_code", "sort code")),
    ("remark",   ("备注", "注释", "remark", "note", "notes", "comment", "comments")),
    ("spec",     ("规格", "spec", "specification", "size")),
)
_BOM_COL_ZH = {"seq": "序号", "part_no": "图号", "name": "名称", "qty": "数量",
               "material": "材料", "remark": "备注", "spec": "规格",
               "sort_code": "分类编号"}


def _bom_col_hits(low):
    """一行文本命中的列名概念集合（中文按子串；ASCII 按词边界，防 "no" 命中 "name"）。"""
    hits = set()
    for concept, toks in _BOM_COL_CONCEPT:
        for t in toks:
            if t.isascii():
                if re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", low):
                    hits.add(concept)
                    break
            elif t in low:
                hits.add(concept)
                break
    return hits


def _cluster_rows(words, y_tol=_BOM_ROW_Y_TOL):
    """get_text("words") → 按 y 聚类成表格行（位置感知；Task3 标题栏思路的下放）。

    入参 words：[(x0,y0,x1,y1,text,block,line,word_no), ...]（PyMuPDF words 元组）。
    返回 [(y, [(x0,x1,text), ...] 按 x 升序), ...] 按 y 升序。
    同行词基线参差用运行均值吸收，避免一行被切成两行。
    """
    items = []
    for w in words or []:
        try:
            x0, y0, x1, _, txt = w[0], w[1], w[2], w[3], w[4]
        except Exception:                     # noqa: BLE001 —— 元素形状异常直接跳过
            continue
        if not str(txt).strip():
            continue
        items.append((float(y0), float(x0), float(x1), str(txt)))
    items.sort(key=lambda t: (t[0], t[1]))
    rows = []
    for y0, x0, x1, txt in items:
        if rows and abs(y0 - rows[-1][0]) <= y_tol:
            rows[-1][1].append((x0, x1, txt))
            rows[-1][2] += 1
            rows[-1][0] = (rows[-1][0] * (rows[-1][2] - 1) + y0) / rows[-1][2]
        else:
            rows.append([y0, [(x0, x1, txt)], 1])
    out = []
    for y, ws, _n in rows:
        ws.sort(key=lambda t: t[0])
        out.append((y, ws))
    return out


def _bom_header_cols(row_words):
    """在表头行里定位各概念列的 x 锚点：返回 {concept: x_center}（<2 列则不认）。"""
    anchors = {}
    for concept, toks in _BOM_COL_CONCEPT:
        for x0, x1, txt in row_words:
            tl = str(txt).strip().lower()
            if not tl:
                continue
            for t in toks:
                if t.isascii():
                    if re.fullmatch(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", tl):
                        anchors[concept] = (x0 + x1) / 2.0
                        break
                elif t in tl:
                    anchors[concept] = (x0 + x1) / 2.0
                    break
            if concept in anchors:
                break
    return anchors if len(anchors) >= 2 else {}


def _bom_row_cells(row_words, anchors, x_lo, x_hi):
    """把一行的词按 x 归入最近列锚点，返回 {concept: 值}；无锚点时返回 {"raw": 原文}。"""
    if not anchors:
        return {"raw": " ".join(t for _x0, _x1, t in row_words).strip()}
    cells = {}
    for x0, x1, txt in row_words:
        cx = (x0 + x1) / 2.0
        if cx < x_lo or cx > x_hi:
            continue                          # 表格左右边界外的词（侧栏注释）不进列
        near = min(anchors, key=lambda c: abs(anchors[c] - cx))
        cells[near] = (cells.get(near, "") + " " + str(txt)).strip()
    return cells


def _extract_bom_table(words):
    """位置感知抽取明细清单表；返回 (注入文本, 列对齐数据行) 或 ("", [])。

    流程：y 聚类成行 → 找表头行（列名概念 ≥2）→ 记录列锚点与表格 x 范围 → 向下抓
    数据行、词按 x 归列。停止条件：标题栏短标签行 / 行间隔骤增（表已结束）/ 行数上限。
    无文本层（扫描件）→ ("", [])，调用方回退纯文本行版本，零风险。
    """
    rows = _cluster_rows(words)
    if not rows:
        return "", []
    hdr_i, anchors = -1, {}
    for i, (_y, ws) in enumerate(rows):
        joined = " ".join(str(t) for _x0, _x1, t in ws)
        if not _BOM_HEADER_RX.search(joined):
            continue
        if len(_bom_col_hits(joined.lower())) >= 2:
            hdr_i, anchors = i, _bom_header_cols(ws)
            break
    if hdr_i < 0:
        return "", []
    hdr_y, hdr_ws = rows[hdr_i]
    xs = [c for w in hdr_ws for c in (w[0], w[1])]
    x_lo, x_hi = min(xs) - 8, max(xs) + 8      # 表格左右边界（留 8pt 容差）
    data, pitches, prev_y = [], [], hdr_y
    for y, ws in rows[hdr_i + 1: hdr_i + 2 + _BOM_MAX_ROWS]:
        joined = " ".join(str(t) for _x0, _x1, t in ws).strip()
        if not joined:
            continue
        if _BOM_STOP_LABEL_RX.match(joined) and len(joined) < 30:
            break                              # 撞到标题栏短标签 → 表结束
        if data and y - prev_y > _BOM_COL_GAP_FACTOR * (sum(pitches) / len(pitches)):
            break                              # 行间隔骤增 → 表格已结束
        cells = _bom_row_cells(ws, anchors, x_lo, x_hi)
        if anchors and not any(cells.values()):
            continue                           # 整行都在表格边界外（侧栏文字）→ 不是表行
        data.append(cells)
        pitches.append(max(y - prev_y, 1.0))
        prev_y = y
    if not data:
        return "", []
    # 渲染：有列锚点 → 「列名=值」对齐行；无锚点 → 原文行（同样可注入，模型自行对列）
    lines = []
    for cells in data:
        if "raw" in cells and len(cells) == 1:
            lines.append(cells["raw"])
            continue
        seg = ["%s=%s" % (_BOM_COL_ZH.get(k, k), v) for k, v in cells.items() if v]
        if seg:
            lines.append(" | ".join(seg))
    text = "\n".join(lines).strip()
    if len(text) > _BOM_MAX_CHARS:
        text = text[:_BOM_MAX_CHARS].rstrip() + " …(截断)"
    return text, data


def _bom_struct_rows(data):
    """把列对齐的数据行收敛成结构化 {part_no,name,qty,material}（供确定性核对用）。"""
    out = []
    for cells in data or []:
        if "raw" in cells and len(cells) == 1:
            continue                            # 无锚点的原文行无法结构化，跳过
        def _g(k, _cells=cells):
            return str(_cells.get(k, "") or "").strip()
        pn = _g("part_no") or _g("seq")
        if not pn and not _g("name"):
            continue
        qty = None
        mq = re.search(r"\d+(?:\.\d+)?", _g("qty").replace(",", ""))
        if mq:
            try:
                qty = float(mq.group(0))
            except ValueError:
                qty = None
        out.append({"part_no": pn, "name": _g("name"), "qty": qty,
                    "material": _g("material")})
    return out


def _extract_bom_text(txt_lines):
    """（回退路径）从纯文本行里确定性抓明细清单（BOM 表）原文；返回拼接文本或 ""。

    位置感知抽取（_extract_bom_table）拿不到坐标或聚类失败时的兜底，行为同初版：
    检测到表头（含 ≥2 个列名，或显式 明细/BOM）→ 抓取后续表格行，直到空白间隔后撞到
    标题栏短标签行（图名/型号…）即停。无表头 / 非矢量文本层 → ""（零风险回退）。"""
    if not txt_lines:
        return ""
    hdr = -1
    for li, line in enumerate(txt_lines):
        ls = line.strip()
        if not ls:
            continue
        if _BOM_HEADER_RX.search(ls):
            low = ls.lower()
            cols = sum(1 for c in _BOM_COL_TOKENS if c in low)
            if cols >= 2 or "明细" in low or "bom" in low:
                hdr = li
                break
    if hdr < 0:
        return ""
    rows = []
    for line in txt_lines[hdr + 1: hdr + 1 + _BOM_MAX_ROWS]:
        ls = line.strip()
        if not ls:
            continue
        if _BOM_STOP_LABEL_RX.match(ls) and len(ls) < 30:
            break                                   # 撞到标题栏短标签 → 表结束
        rows.append(ls)
    if not rows:
        return ""
    text = "\n".join(rows).strip()
    if len(text) > _BOM_MAX_CHARS:
        text = text[:_BOM_MAX_CHARS].rstrip() + " …(截断)"
    return text


# ============ P1#3 尺寸标注确定性抽取（矢量层 · 2026-10-17）============
# 部件 spec（如 25*12.5*0.9t*2709L）过去全靠 VLM 从视图里估读——误差大且慢。
# 这里把 3D 链路已验证的「数字标签 + 两端带箭头的标注线配对」算法（见
# frontend/biz_3d_reconstruct._scale_from_dims，**改需同步**）搬到解析流：
# 只有配对成功的数字才是真尺寸（页码/数量/图号数字不会混进来），连同比例尺一起
# 作为权威参考注入提示词——spec 优先采用，模型不必再从图中估读小字。
# 注意：只回答「这页有哪些尺寸值」，不替代模型判断「哪个尺寸属于哪个部件」。
_DIM_MAX_VALUES = 30               # 注入提示词的尺寸值个数上限（防 prompt 过长）
_DIM_MAX_SPECS = 10                # 尺寸串条数上限
_DIM_SEG_MAX = 20000               # 矢量线段数上限（超过则放弃，保速度）
# 尺寸串：25*12.5*0.9t*2709L / 800*440*150 / ∅8.2 这类「多数+分隔符」原文。
# 每个数后面都可带 t/L（板厚/长度后缀），否则 "0.9t*2709L" 会被截成 "0.9t"。
_DIM_SPEC_RX = re.compile(
    r"\d+(?:\.\d+)?[tTlL]?(?:[xX*×]\d+(?:\.\d+)?[tTlL]?)+")


def _page_dim_facts(pg, drawings):
    """从矢量层确定性抽取尺寸标注事实；返回 dict 或 None（扫描件/无尺寸 → None）。

    入参 drawings 由调用方预先取好（_extract_page_facts 顺带算矢量密度，避免重复开图）。
    箭头兼容两种 item：qu（AutoCAD 导出的实心箭头）与 ≤12pt 的实心 re（其它导出器，
    也让测试可合成）；图框级大矩形不会被误收。
    """
    segs, arrows = [], []
    for d in (drawings or []):
        for it in (d.get("items") or []):
            if it[0] == "l":
                p, q = it[1], it[2]
                segs.append((p.x, p.y, q.x, q.y, d.get("width") or 0.0))
            elif it[0] in ("qu", "re"):
                # qu 的 it[1] 是 Quad（有 .rect）；re 的 it[1] 本身就是 Rect
                # （Rect 没有 .rect 属性，直接取会 AttributeError → 曾被 except
                # 静默吞掉，PyMuPDF 合成的实心小方块箭头全丢，教训：见 #P1#3 修复）
                r = it[1].rect if it[0] == "qu" else it[1]
                try:
                    if (r.x1 - r.x0) <= 12 and (r.y1 - r.y0) <= 12:
                        arrows.append(((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2))
                except Exception:                     # noqa: BLE001
                    continue
    if len(segs) < 30 or len(segs) > _DIM_SEG_MAX:
        return None                                  # 矢量太少=扫描件/纯文字页；太多=放弃
    labels = []
    try:
        for b in pg.get_text("dict")["blocks"]:
            if b.get("type") != 0:
                continue
            for ln in b.get("lines", []):
                for sp in ln.get("spans", []):
                    t = (sp.get("text") or "").strip()
                    if re.fullmatch(r"\d{1,5}(?:\.\d+)?", t):
                        v = float(t)
                        if 5 <= v <= 10000:
                            bb = sp["bbox"]
                            labels.append(((bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2, v))
    except Exception:                             # noqa: BLE001
        return None
    if not labels:
        return None
    # 空间网格：标注线只查邻近格，避免 2 万段×上千标签的千万次 hypot（实测会到 10s 级）
    _cell = 26.0
    _grid = {}
    for lx, ly, v in labels:
        _grid.setdefault((int(lx // _cell), int(ly // _cell)), []).append((lx, ly, v))

    def _near_label(mx, my, R):
        cx, cy = int(mx // _cell), int(my // _cell)
        out = []
        for gx in (cx - 1, cx, cx + 1):
            for gy in (cy - 1, cy, cy + 1):
                out.extend(_grid.get((gx, gy), ()))
        best, bd = None, R
        for lx, ly, v in out:
            d = math.hypot(lx - mx, ly - my)
            if d < bd:
                best, bd = v, d
        return best

    _acell = 4.0
    _agrid = {}
    for ax, ay in arrows:
        _agrid.setdefault((int(ax // _acell), int(ay // _acell)), []).append((ax, ay))

    def _arrow_near(ex, ey):
        cx, cy = int(ex // _acell), int(ey // _acell)
        for gx in (cx - 1, cx, cx + 1):
            for gy in (cy - 1, cy, cy + 1):
                for ax, ay in _agrid.get((gx, gy), ()):
                    if abs(ax - ex) <= 4 and abs(ay - ey) <= 4:
                        return True
        return False

    dims, ratios = [], []

    def _pair(min_len, best_d, need_arrow, width=None):
        for x0, y0, x1, y1, w in segs:
            if width is not None and abs(w - width) > 0.02:
                continue
            L = math.hypot(x1 - x0, y1 - y0)
            if L < min_len:
                continue
            if need_arrow and not (_arrow_near(x0, y0) or _arrow_near(x1, y1)):
                continue
            v = _near_label((x0 + x1) / 2, (y0 + y1) / 2, best_d)
            if v:
                dims.append(v)
                ratios.append(L / v)

    _pair(15, 26.0, True)                       # 一轮：标注线两端/单端带箭头
    if len(dims) < 3:                           # 二轮：导出丢箭头 → 细线 + 标签紧贴
        thin = sorted({round(s[4], 2) for s in segs})
        _pair(25, 14.0, False, thin[0] if thin else 0.0)
    if not dims:
        return None
    uniq = sorted({round(d, 2) for d in dims})
    ratios.sort()
    return {"dims": uniq[:_DIM_MAX_VALUES],
            "scale_pt_mm": ratios[len(ratios) // 2],
            "n_lines": len(dims)}


def _extract_dim_spec_strings(txt_lines):
    """文本层里的尺寸串（25*12.5*0.9t*2709L / 800*440*150mm…）确定性抽取，去重保序。"""
    out, seen = [], set()
    for l in (txt_lines or [])[:200]:
        for m in _DIM_SPEC_RX.finditer(l or ""):
            s = m.group(0).strip()
            if s and s not in seen and len(s) <= 40:
                seen.add(s)
                out.append(s)
            if len(out) >= _DIM_MAX_SPECS:
                return out
    return out


# ============ P1#4 轻量预分类：跳过非工程页（2026-10-17）============
# 封面/目录/纯说明页过去也要各吃一次 VLM（返回 other 才丢弃）。这里用文本层/矢量层
# 信号做二分类（零模型成本）：只把真工程页送 VLM，其余按 ("other", None) 占位。
# 判据刻意保守——漏判一页只是多花一次调用，误杀一页会丢部件：
#   · 有明细表表头 / ≥2 个标题栏标签 / ≥2 个尺寸样式文本 → 工程页；
#   · 矢量线段≥20 或文本词≥25 → 仍当工程页（目录页文字多、TOC 表头像明细表，都不拦）；
#   · 其余「又没字又没图又没信号」才跳过；无文本层（扫描件）→ None=不判定（保留）。
_DIM_TEXT_RX = re.compile(
    r"∅|Ø|ø|⌀|\bR\s*\d|\d+(?:\.\d+)?\s*[xX*×]\s*\d+"
    r"|\d+(?:\.\d+)?\s*[tT](?![a-zA-Z])|\bL\s*\d{2,}\b")


def _page_engineering(words, txt_lines, seg_count):
    """判断一页是否工程图页。返回 True/False；无文本层 → None（调用方保留该页）。"""
    if not words and not txt_lines:
        return None                              # 扫描件：无法分类，绝不能误杀
    n_title = 0
    for (x0, y0, x1, y1, w, *_rest) in words:
        wl = (w or "").strip().rstrip("：:；;").strip().lower()
        if wl and any(wl in toks or wl.rstrip(":：") in toks
                      for toks in _TITLE_LABEL_WORDS.values()):
            n_title += 1
    n_dim = sum(1 for l in (txt_lines or [])[:200] if _DIM_TEXT_RX.search(l or ""))
    has_bom = any(_BOM_HEADER_RX.search(l or "") for l in (txt_lines or [])[:120])
    # ≥1 个尺寸文本即保留：判错方向要偏「多送一次 VLM」（浪费一次调用），
    # 绝不能偏「跳过真工程页」（丢部件）。
    if has_bom or n_title >= 2 or n_dim >= 1:
        return True
    if seg_count >= 20 or len(words) >= 25:
        return True                              # 有图/有字 → 保守当工程页
    return False


def _expand_skipped_results(keep, results, n):
    """P1#4：把「只送工程页」的识别结果展开回全页长度（跳过页按 ("other", None) 占位），
    保证与 imgs / page_facts 按全局页号对齐。keep 为空 → 原样返回。
    results 短于保留页数时按位补 other（防御；vlm_parse_pages 正常会等长）。"""
    if not keep:
        return list(results or [])
    it = iter(results or [])
    out = []
    for k in keep:
        out.append(next(it, ("other", None)) if k else ("other", None))
    while len(out) < n:
        out.append(("other", None))
    return out


def _extract_page_facts(pdf_path, n_pages):
    """从 PDF 文本层**确定性**抽取每页标题栏/明细表权威事实。

    返回与页数**等长**的 list，无事实的页为 None —— 调用方按全局页号 page_facts[gi]
    取用，长度绝不压缩（2026-10-17 修复：初版跳过无事实页 → 后续页事实整体前移、
    张冠李戴注入到错误页的提示词里）。无文本层（扫描件）/ 解析失败 → 全 None list，
    调用方据此跳过注入，绝不抛出，保证解析主流程不受影响。

    方法（位置感知，避开「图名=TITLE」把标签当值的坑）：用 get_text("words") 拿到带坐标的词，
    每发现一个标签词（图名/TITLE/比例/SCALE …），取其**右侧同一条水平带**的相邻词作为值；
    值若是标签词本身（占位符 TITLE）或 BOM 表头词则丢弃。明细清单另走 _extract_bom_table
    的列锚点对齐抽取（见该函数注释）。

    ★ 2026-10-17（P1#3/#4）同页顺带产出（都是文本/矢量层确定性抽取，零模型成本）：
      · dims / scale_pt_mm：尺寸标注值 + 比例尺（_page_dim_facts，标注线配对算法）；
      · dim_specs：文本层尺寸串（25*12.5*0.9t*2709L…）；
      · engineering：是否工程图页（_page_engineering）——False 的页不送 VLM（P1#4）。
    每页只开一次图：words / text / drawings 三件套一次取齐，分类与尺寸抽取共用。"""
    out = [None] * max(int(n_pages or 0), 0)
    try:
        import pymupdf  # PyMuPDF
    except Exception:           # noqa: BLE001
        return out
    try:
        doc = pymupdf.open(pdf_path)
    except Exception:           # noqa: BLE001
        return out
    try:
        n = min(int(n_pages or 0), len(doc))
        for i in range(n):
            try:
                words = doc[i].get_text("words") or []
            except Exception:     # noqa: BLE001
                words = []
            try:
                txt_lines = (doc[i].get_text("text") or "").splitlines()
            except Exception:     # noqa: BLE001
                txt_lines = []
            try:
                drawings = doc[i].get_drawings() or []
            except Exception:     # noqa: BLE001
                drawings = []
            seg_count = sum(1 for d in drawings for it in (d.get("items") or [])
                            if it[0] == "l")
            if not words and not txt_lines:
                # 无文本层（扫描件）→ 该页留 None；但仍记录工程页判定（None=保留）
                if _page_engineering(words, txt_lines, seg_count) is False:
                    out[i] = {"engineering": False}
                continue
            # 标签词 → 候选坐标列表（每字段最多 4 个）。★ 2026-10-17：不能只取「首次出现」——
            #   BOM 表头里的「代号」会抢注 drawing_no，而它右边全是表头标签词、取不到值；
            #   真正的标题栏「图号」排在后面。改为多候选 + 「第一个能取到合法值的候选」胜出。
            #   ★ 2026-10-22：候选改存整词 bbox (x0,y0,x1,y1)——竖排兜底要标签的左边界与底边。
            cands = {}   # field -> [(x0, y0, x1, y1), ...]
            for (x0, y0, x1, y1, w, *_rest) in words:
                wl = (w or "").strip().rstrip("：:；;").strip().lower()
                if not wl:
                    continue
                for field, toks in _TITLE_LABEL_WORDS.items():
                    if wl in toks or wl.rstrip(":：") in toks:
                        cands.setdefault(field, [])
                        if len(cands[field]) < 4:
                            cands[field].append((x0, y0, x1, y1))
                        break
            facts = {}

            def _title_vals(lx1, ly0, _words=words):
                """标签右侧同一水平带的相邻词（最多 4 个），跳过标签词/纯标点/表头词。"""
                vals = []
                for (x0, y0, x1, y1, w, *_rest) in _words:
                    if abs(y0 - ly0) > 5:
                        continue
                    if x0 < lx1 - 1:
                        continue
                    tw = (w or "").strip()
                    if not tw:
                        continue
                    tl = tw.lower()
                    if tl in _TITLE_LABEL_TOKEN_SET or tl.rstrip(":：") in _TITLE_LABEL_TOKEN_SET:
                        continue                                   # 跳过其他标签词
                    if re.fullmatch(r"[\s;；,，。:：/／|·]+", tw):
                        continue                                   # 纯标点词跳过
                    if any(k in tw for k in _TITLE_VALUE_REJECT):
                        continue
                    vals.append(tw)
                    if len(vals) >= 4:
                        break
                return " ".join(vals).strip().strip(";；,，。:：").strip()

            def _title_vals_vband(lx0, ly0, lx1, ly1, _words=words):
                """★ 2026-10-22（用户反馈「订单号没抓取到」）：标签**下方同竖带**最近一行的词。

                图森标题栏竖排写法——「订单号：」在上、值「无锡26040277」在正下方，
                右侧同水平带恒空 → 原逻辑整字段丢失。坐标单位 pt：
                  行带 0 < (值顶 y0 - 标签底 ly1) ≤ max(字高×10, 60)（约 1~6 行）；
                  横带 词中心 ∈ [lx0 - max(字高×2,40), lx1 + max(字高×2,40)]。
                过滤规则与 _title_vals 一致；取最近一行按 x 序的前 2 个词拼接。"""
                _lh = max(ly1 - ly0, 1.0)
                _vmax, _hmax = max(_lh * 10, 60.0), max(_lh * 2, 40.0)
                _cand = []
                for (x0, y0, x1, y1, w, *_rest) in _words:
                    if not (0 < (y0 - ly1) <= _vmax):
                        continue
                    if not (lx0 - _hmax <= (x0 + x1) / 2.0 <= lx1 + _hmax):
                        continue
                    _cand.append((y0, x0, (w or "").strip()))
                if not _cand:
                    return ""
                _ymin = min(c[0] for c in _cand)
                _ws = [w for (_y, _x, w) in sorted(c for c in _cand if c[0] - _ymin <= 3.0)][:2]
                vals = []
                for tw in _ws:
                    if not tw:
                        continue
                    tl = tw.lower()
                    if tl in _TITLE_LABEL_TOKEN_SET or tl.rstrip(":：") in _TITLE_LABEL_TOKEN_SET:
                        continue
                    if re.fullmatch(r"[\s;；,，。:：/／|·]+", tw):
                        continue
                    if any(k in tw for k in _TITLE_VALUE_REJECT):
                        continue
                    vals.append(tw)
                return " ".join(vals).strip().strip(";；,，。:：").strip()

            for field, clist in cands.items():
                for lx0, ly0, lx1, ly1 in clist:
                    val = _title_vals(lx1, ly0)
                    if (not val or len(val) > 40) and field in (
                            "order_no", "product_name", "project_name"):
                        # 右带取不到 → 竖排标题栏兜底（标签在上、值在正下方）。
                        # 只对这三个字段开竖带：它们是「标签-值一对一」的业务字段；
                        # 图号/图名等若开竖带，会撞上 BOM 表头下方第一行数据而误注入。
                        val = _title_vals_vband(lx0, ly0, lx1, ly1)
                    if not val or len(val) > 40:
                        continue                            # 该候选取不到值 → 试下一个
                    # 字段级强校验：比例 / 页号必须长得像，避免把无关词塞成权威事实误导模型
                    if field == "scale" and not re.search(r"\d+\s*[:：xX*×]\s*\d+", val) \
                            and not re.search(r"1\s*/\s*\d+", val):
                        continue
                    if field == "page_no" and not re.search(r"\d+\s*[/／]\s*\d+", val) \
                            and not re.fullmatch(r"\d+", val):
                        continue
                    # ★ 2026-10-22：订单号归一 + 强校验——去空白（右带/竖带可能把
                    #   「无锡 26040277」拆成两个词），必须含数字、长度 3~40，
                    #   滤掉「以合同为准」类中文说明与占位符。
                    if field == "order_no":
                        val = re.sub(r"\s+", "", val)
                        if not (3 <= len(val) <= 40) or not re.search(r"\d", val):
                            continue
                    # 值本身不能是标签词 / 以标签前缀开头（占位符 TITLE / 误抓的 DWG.）
                    vlow = val.lower()
                    if any(vlow.startswith(t) or vlow == t for t in _TITLE_VALUE_BAD_PREFIX):
                        continue
                    facts[field] = val
                    break                                   # 取到即止，不再试后续候选
            # ★ 2026-10-22：订单号**合并写法**兜底——「订单号:无锡26040277」挤在一个文本
            #   run 里时 words 不拆词，上面三路位置感知全取不到；按行正则补最后一路
            #   （仅位置感知无结果时启用；值须含数字，防「合同号见附件」类说明文字）。
            if not facts.get("order_no"):
                for _ln in txt_lines:
                    _m = re.search(
                        r"(?:订单号|定单号|合同号|生产单号|工单号|指令单号|任务单号|订单编号)"
                        r"\s*[:：]?\s*([^\s:：，,;；|]{3,40})", _ln)
                    if _m and re.search(r"\d", _m.group(1)):
                        facts["order_no"] = _m.group(1)
                        break
            # ★ 2026-10-17（P0#2·位置感知）：明细清单优先用 words 坐标聚类抽「列对齐」行
            #   （qty/材料/图号确定性归列）；聚类失败（异形表/无坐标）退回纯文本行版本。
            bom_text, bom_rows = _extract_bom_table(words)
            if not bom_text:
                bom_text = _extract_bom_text(txt_lines)
                bom_rows = []
            if bom_text:
                facts["bom"] = bom_text
            if bom_rows:
                facts["bom_rows"] = _bom_struct_rows(bom_rows)   # 结构化供事后核对用
            # ★ 2026-10-17（P1#3）：尺寸标注 / 尺寸串确定性抽取（spec 权威参考）
            _df = _page_dim_facts(doc[i], drawings)
            if _df:
                if _df.get("dims"):
                    facts["dims"] = _df["dims"]
                if _df.get("scale_pt_mm"):
                    facts["scale_pt_mm"] = _df["scale_pt_mm"]
            _specs = _extract_dim_spec_strings(txt_lines)
            if _specs:
                facts["dim_specs"] = _specs
            # ★ 2026-10-17（P1#4）：工程页判定（False → 不送 VLM；None=扫描件不判定）
            _eng = _page_engineering(words, txt_lines, seg_count)
            if _eng is not None:
                facts["engineering"] = _eng
            if facts:
                out[i] = facts                # 等长占位：无事实页保持 None，保证 gi 对齐
    finally:
        try:
            doc.close()
        except Exception:       # noqa: BLE001
            pass
    return out


_FACTS_ONLY_PROMPT = """只做一件事：读出这张图纸**标题栏**的字段，不要解析部件、不要列 BOM 明细、
不要判断页面类型。严格返回 JSON，取不到的字段给空字符串（严禁猜测、严禁编造）：
{"drawing_title":"","product":"","order_no":"","model":"","scale":"","rev":"","part_no":""}
字段含义：drawing_title=图名；product=产品名称；order_no=订单号；model=型号/规格；
scale=比例；rev=版本/版次；part_no=图号。"""

# 扫描件补事实的页数上限：标题栏通常在前 1~2 页（总图/首页），不必每页都发一次小请求。
_FACTS_ONLY_MAX_PAGES = int(os.environ.get("CAD_BOM_FACTS_ONLY_MAX_PAGES", "2") or 2)


def vlm_facts_only(image_path, client, max_tokens=600):
    """无文本层（扫描件）页的「标题栏小任务」补事实（P1-2）。

    为什么需要：`_extract_page_facts` 依赖 PDF 文本层，扫描件/加密 PDF 直接给出全 None
    → 提示词里零权威事实，模型只能从小字里硬读图名/型号/比例/订单号 —— 这几项恰是
    扫描件错得最多的地方。

    做法：一次**只读标题栏**的短请求（7 个字段、输出上限 600 token，约为整页识图的 1/8 成本），
    产出与 `_extract_page_facts` 同构的 facts（只填标题栏字段，不伪造 bom/dims）。
    结果带 `facts_source="vlm_title_bar"`，让下游能区分「文本层原文」与「模型读的标题栏」。
    失败/空结果 → 返回 None，调用方按「无事实」处理，绝不抛出。
    """
    if not image_path or client is None:
        return None
    try:
        data = _call_vlm(client, image_path, _FACTS_ONLY_PROMPT, _max_tokens=max_tokens,
                         _think=False)
    except Exception as _e:                                  # noqa: BLE001
        print(f"[扫描件事实] 标题栏补读失败（{type(_e).__name__}），该页按无事实处理")
        return None
    if not isinstance(data, dict):
        return None
    facts = {}
    for _k in ("drawing_title", "product", "order_no", "model", "scale", "rev", "part_no"):
        _v = str(data.get(_k) or "").strip()
        if _v:
            facts[_k] = _v
    if not facts:
        return None
    facts["facts_source"] = "vlm_title_bar"
    facts["engineering"] = True          # 模型能读出标题栏 → 必是工程图页，不该被预分类跳过
    return facts


def _facts_block_for_batch(page_facts, idxs):
    """把本批各页的标题栏事实拼成权威事实段（批次内页号从 1 起，与 sub_prompt 的 __N__ 对齐）。

    page_facts 与整份 image_paths 同序；idxs 是本批在整份里的下标。返回 "" 表示无事实可注入。"""
    if not page_facts:
        return ""
    lines = []
    for k, gi in enumerate(idxs, 1):
        f = page_facts[gi] if (0 <= gi < len(page_facts)) else None
        if not f:
            continue
        parts = ["%s=%s" % (zh, f[key]) for key, zh in _TITLE_FIELD_ZH.items() if f.get(key)]
        seg = []
        # ★ 2026-11-16（P1-2）：扫描件补读出来的标题栏不是文本层原文，措辞必须降级，
        #   否则模型会把「猜出来的图名」当权威照抄。
        _by_vlm = (f.get("facts_source") == "vlm_title_bar")
        if parts:
            seg.append("· 第%d页 标题栏%s：%s"
                       % (k, "（模型读图·仅供参考，与图面文字冲突时以图为准）" if _by_vlm else "",
                          "；".join(parts)))
        # 明细清单（BOM 表）原文：模型最高频错在 数量/材料/图号，直接给文本层原文（已按
        # 表头列锚点对齐成「列名=值」）让其采用，不必从图中重读小字
        bom = f.get("bom")
        if bom:
            seg.append("· 第%d页 明细清单(文本层原文，已按列对齐；各行的 图号/数量/材料 "
                       "请直接采用，不要从图中重读、不要自行换算)：" % k)
            for bl in bom.splitlines()[:_BOM_MAX_INJECT_ROWS]:
                seg.append("    " + bl)
        # ★ 2026-10-17（P1#3）：尺寸标注确定性抽取（矢量层·标注线配对）+ 文本层尺寸串。
        #   spec 是模型从视图估读的第二大误差源——直接给权威数值，不必再估。
        dims = f.get("dims")
        if dims:
            _s = f.get("scale_pt_mm")
            _st = "，比例尺 1mm=%.2fpt" % _s if _s else ""
            seg.append("· 第%d页 尺寸标注(矢量层确定性抽取，共 %d 个%s)：%s"
                       % (k, len(dims), _st,
                          "、".join(("%g" % d) for d in dims)))
        specs = f.get("dim_specs")
        if specs:
            seg.append("· 第%d页 尺寸串(文本层原文，部件 spec 请直接采用，不要自行换算)：%s"
                       % (k, "；".join(specs)))
        if seg:
            lines.extend(seg)
    if not lines:
        return ""
    return ("\n\n【图纸原文·权威事实（取自 PDF 文本层/矢量层，100% 准确，请直接采用，"
            "不要从图中重读小字、不要自行换算单位；标注为「模型读图」的标题栏除外，仅作参考）】\n"
            + "\n".join(lines) +
            "\n（以上标题栏、明细清单、尺寸标注均来自文本层/矢量层原文：图名/型号/比例/版本/"
            "图号、明细各行的数量/材料/图号、部件外形尺寸(spec)请直接采用；你只负责层级 / "
            "结构 / 部件行解析，不必再辨读小字或推算比例。）")


@timed(label="vlm_parse_pages")
def vlm_parse_pages(image_paths, client, progress_cb=None, skill_prompt="", skill_ids=None,
                    page_facts=None):
    """按批请求大模型识别所有页面，模型按页序自行解析。

    skill_prompt：技能系统注入的多页解析提示词（含 __N__ 占位符，由本函数替换）；
    为空则用默认工程图解析模板。

    2026-10-10 改为**分批发送**（每批 _VLM_PAGE_BATCH 页，默认 4）：
      旧实现把整本 PDF 的所有页图塞进**一条**消息（12 页时请求好几 MB），
      模型极慢或超时，且期间零进度反馈 —— 用户反馈「卡住了 / 日志太少 / 进度太短」的根因。
      分批后：请求更小更快、每批完成都有日志与进度、某批失败只影响该批（自动降级逐页）。
    代价：模型单次看不到全部页，跨页部件归属的一致性略降（可用 _VLM_PAGE_BATCH=0 恢复旧行为）。

    progress_cb(pct, stage)：可选回调，用于把进度实时推给界面。
    返回 list[(ptype, pdata)]，顺序与 image_paths 一一对应（下标 i = 第 i+1 页）。

    ★ 2026-10-21：批间并发 + 每批可达数分钟 → 取消时必须能**立刻返回**（不再等
    executor 里在途的 HTTP 跑完）：检查取消 → cancel_futures + shutdown(wait=False)
    → 抛 InterruptedError，由 worker 收尾释放文件锁。在途批的结果直接丢弃。"""
    _cx.check_cancelled()
    n = len(image_paths)
    if n == 0:
        return []
    if client is None:
        return [("part", None)] * n
    # ★ 2026-11-16 Agentic Loop 接管（用户口径「VLM 识图得考虑 Agentic Loop，固定思考逻辑」）：
    #   固定四阶段（ORIENT → TITLEBAR → BOM → 程序校验 → 缺口补读）× 有限轮次，
    #   由 business_logic.biz_vlm_agentic 实现。它返回 None 视为「不接管」——
    #   开关关闭、模型/网络不可用、S1 就失败 —— 此时原样走下面的旧一次性路径，
    #   行为不倒退（CAD_VLM_AGENTIC=0 可强制关）。
    try:
        from . import biz_vlm_agentic as _agm
        if _agm._enabled():
            _ag = _agm.agentic_parse_pages(image_paths, client, progress_cb=progress_cb,
                                          skill_prompt=skill_prompt, skill_ids=skill_ids,
                                          page_facts=page_facts)
            if _ag is not None:
                return _ag
            print("[agentic] 未接管（阶段一未通过或已关闭）→ 回落一次性整页解析")
    except Exception as _eag:                            # noqa: BLE001
        print("[agentic] 接管异常 %s: %s → 回落一次性整页解析"
              % (type(_eag).__name__, str(_eag)[:100]))
    # ★ 2026-10-16c（技能系统）：skill_prompt 非空 → 用技能提示词替换默认模板（占位符 __N__ 仍由下替换）
    prompt = (skill_prompt or """你是机械 CAD 图纸分析专家。下面一次性给出同一份 PDF 图纸的 __N__ 张页面图，
按页码顺序排列（第 1 张 = 第 1 页，依次类推）。请对【每一页】独立完成解析，
最后严格返回一个 **长度为 __N__ 的 JSON 数组**，下标 i 对应第 i+1 页。

【分类编号铁律】“sort_code” = 数夫 ERP 的**分类编号**（明细栏里可能叫 分类编号 / 类别代号 / 物料分类 / SORTCODE）。
只有图面**真的印着这一列或这个字段**时才原样抄进 sort_code（保留前导 0，如 00101）；
图面没有就填**空字符串** —— 严禁根据名称/材质自己编一个编号，程序要靠它去 ERP 取新编码，编错会污染主数据。

【先认清这套图纸的标准版式（必须先在图面上找到这几块，再开始解析）】
1) 左上角 = 页号（PAGE / SHEET，如 1/6）：只用于确认这是第几页，**不是部件**。
2) 右上角 = 明细清单（BOM 表）：列通常是 序号 / 代号(图号) / 名称 / 数量 / 材料 / 备注。
""" + SECOND_SOURCE_RULE + """
3) 右下角 = 标题栏：含 **图名** / 产品名称 / 订单号 / 型号 / 比例 / 版本 / 图号 等字段
   （标签常是中文、英文或韩文：图名 / DWG NAME / TITLE / 产品名称 / PRODUCT NAME /
   订单号 / ORDER NO / MODEL / 型号 / SCALE / REV / 版本）。
   注意「图名」与「产品名称」是**两个不同的字段**：图名描述这张图画的是什么
   （如 ASS'Y / LEG / 前腿），产品名称才是这台产品的名字（如 二层次卧床头柜），
   订单号是客户的单号（如 无锡26040277）——三者不要互相冒充。
4) 图形区（中间大片）：视图与尺寸标注。尺寸标注（如 ∅8.2、R5、25×12.5×0.9t×2709L）
   是**某个部件的规格或加工特征**，不是独立的部件行。

【图名的正确用法——最容易出错，务必照做】
标题栏里的「图名」描述的是**这一张图画的是什么**，它给的是层级信息，**绝不是一个部件**：
· 图名含 ASS'Y / ASSY / ASSY总装 / 总装图 → 该页是**总装图**：type=assembly；
  图名本身**不输出为部件**，只把它当作产品名。
· 图名是某个部件名（如 LEG / LEG ASS'Y / FRAME / BRACKET / 前腿）→ 该页画的就是**这个部件**，
  把它填进该页部件的 parent（所属部件）；同样**不要把图名单独输出成一个部件行**。
· 图名也可能同时出现在明细清单的某一行里：那是正常的明细行，**有明细清单时**只有清单里的行才算部件/物料；
  整页确实没有明细清单时，按上面「第二来源」口径登记（带引线/带编号的部件标注 + 截面表）。
· **product（产品名）优先取标题栏「产品名称」字段原样**；只有该字段不存在时才用图名代替，
  绝不能用尺寸标注、型号或订单号冒充产品名。

【第一步】判断页面类型（每页只取其一）
- assembly：有明细清单且行数≥2，或 图名含 ASS'Y/总装（有多个子件）
- part：单一部件的图纸（图区只有一套视图，没有明细清单）
- other：封面 / 目录 / 纯说明页（data 填 null）

【第二步】按类型输出该页的 data（与单页解析完全一致）
=== type=assembly 时 data 格式 ===
{
"drawing_title": "图名原样（如 ASS'Y）",
"page_no": "左上角页号",
"model": "型号",
"scale": "比例",
"rev": "版本",
"product": "标题栏「产品名称」字段原样（没有该字段才用图名）",
"product_no": "产品图号",
"order_no": "标题栏「订单号/合同号」原样（如 无锡26040277；没有就空字符串）",
"assemblies": [{"name": "部件代号", "part_no": "部件图号", "qty": 1}],
"purchased": [{"part_no": "图号/标准号", "name": "名称", "material": "物料名", "qty": 8, "spec": "规格", "parent": "所属部件", "sort_code": "分类编号(图面没有就空字符串)"}],
"tech_requirements": ["图纸「技术要求」框里的逐条文字（原样抄录，看不清填空字符串，没有就空数组 []）"],
"process_requirements": ["图纸「工艺要求」框里的逐条文字（原样抄录，常在右上角/右下角标题栏附近，没有就空数组 []）"]
}
=== type=part 时 data 格式（推荐带包壳，也接受纯数组）===
{
"drawing_title": "标题栏图名原样（如 LEG）",
"page_no": "左上角页号",
"parts": [
{
"part_no": "图号", "parent": "所属部件", "name": "部件名", "spec": "外形尺寸串", "material": "材质", "qty": 4,
"unit": "用量单位(BOM计量口径,照图面判定: 个/kg/m/根/套/张)",
"make_type": "自制/外购",
"sort_code": "数夫分类编号（图面没有这一列就填空字符串，绝不自己编）",
"features": ["∅6.3孔×2", "折弯"]
}
],
"tech_requirements": ["本部件图「技术要求」框里的逐条文字（原样抄录，没有就空数组 []）"],
"process_requirements": ["本部件图「工艺要求」框里的逐条文字（原样抄录，没有就空数组 []）"]
}
=== type=other 时 data 为 null ===

""" + _VLM_RULES + """
- 不照抄示例；图面看不清填空字符串
- qty/times 必须是整数
- 每页 type 只能是 assembly/part/other 之一
- 数组长度必须等于 __N__；若空间不够，优先保证前面页元素完整

【最终输出格式】严格返回一个 JSON 数组，长度 __N__，每个元素是：
{"type": "assembly | part | other", "evidence": "你在该页真实看到的判定依据（含图名、明细清单行数等）", "data": { ... 或 [...] 或 null }}
先逐页分析图面（找到页号、标题栏图名、明细清单），再按格式输出。只返回 JSON。""")

    # =====================================================================
    # 分批发送（2026-10-10）：一次塞 12 页会把请求撑到数 MB，模型极慢或超时，
    # 且全程零进度反馈。按批发送后：请求更小、每批完成都有日志和进度、失败只影响该批。
    # =====================================================================
    def _report(pct, stage):
        if progress_cb:
            try:
                progress_cb(pct, stage)
            except Exception:      # noqa: BLE001
                pass

    # 并发下的单调进度：各批完成顺序不定，按批号上报会回退（2/3 完成→37% 后又报 1/3→23%）。
    # 改为「已完成批数」计数：done 只增不减，pct 随之单调推进；多线程调用由锁串行化。
    _done_lock = _th.Lock()
    _done_n = [0]

    def _report_batch_done():
        with _done_lock:
            _done_n[0] += 1
            _d = _done_n[0]
        _report(10 + int(40 * _d / max(len(chunks), 1)), f"识图完成 {_d}/{len(chunks)} 批")

    # ★ 2026-10-18（P1）：分批从「固定页数」改为「**像素预算**」。
    #   旧口径每批固定 _VLM_PAGE_BATCH(4) 页，忽略了页与页的面积差异 ——
    #   实测 PDF 页 2150×1521 = 3.3 Mpx，4 页 = 13 Mpx 预填充；而「1 大图 + 3 空白页」
    #   与「4 张满页」批次负载天差地别却同等对待。视觉 token ∝ 像素面积，
    #   所以预算必须按 px 算。复用 CAD 模式已验证的 `split_by_budget`（同一算法）。
    #   `batch<=0` 或预算关闭 → 退回旧的固定页数行为（可一键回到旧口径做 A/B）。
    _px = {}
    try:
        from PIL import Image as _PILImage
        for _i, _p in enumerate(image_paths):
            try:
                with _PILImage.open(_p) as _im:
                    _px[_i] = int(_im.size[0]) * int(_im.size[1])
            except Exception:                                # noqa: BLE001
                _px[_i] = 0
    except Exception:                                        # noqa: BLE001
        _px = {}
    batch = int(_VLM_PAGE_BATCH or 0)
    _budget = int(_VLM_BATCH_PX_BUDGET or 0)
    if _budget > 0 and _px:
        from business_logic.biz_airead_sched import split_by_budget as _split
        chunks = _split(list(range(n)), _px, _budget)
        chunks = chunks or [list(range(n))]
        _why = "像素预算 %.1fMpx/批" % (_budget / 1e6)
    elif batch <= 0 or n <= batch:
        chunks = [list(range(n))]
        _why = "整本一批（未分批）"
    else:
        chunks = [list(range(i, min(i + batch, n))) for i in range(0, n, batch)]
        _why = "固定每批 %d 页" % batch
    _loads = ["%d页/%.1fMpx" % (len(c), sum(_px.get(i, 0) for i in c) / 1e6)
              for c in chunks[:6]]
    print(f"[识图] 共 {n} 页 → 分 {len(chunks)} 批（{_why}）；并发批数上限 "
          f"{_VLM_BATCH_WORKERS}；各批负载 {_loads}{' …' if len(chunks) > 6 else ''}")

    def _run_one_batch(ci, idxs):
        """单批：发送 VLM + 解析归一 + 失败逐页降级。返回 (ci, 与 idxs 对齐的结果list)。

        内部吞掉所有异常，绝不让单批崩溃拖垮整本；缺失/失败项以 ("other", None) 兜底，
        保证返回 list 长度 == len(idxs)，便于外层按批顺序拼装。
        例外：取消（InterruptedError）必须上抛 —— 否则会逐页降级把剩下的页继续跑完。"""
        _cx.check_cancelled()
        sub = [image_paths[i] for i in idxs]
        p0 = time.time()
        _sub_px = sum(_px.get(i, 0) for i in idxs)
        # ★ 2026-10-18：超时按**页数与像素共同**放大 —— 同为 3 页，一批 2 Mpx 与
        #   一批 10 Mpx 的预填充耗时差数倍，只按页数给超时会让重批被误判为超时。
        to = _vlm_timeout_for(len(sub), px=_sub_px)
        print(f"[识图] 第 {ci}/{len(chunks)} 批：页面 {idxs[0]+1}~{idxs[-1]+1}"
              f"（{len(sub)} 页 / {_sub_px/1e6:.1f}Mpx）→ 请求模型中…（超时上限 {to}s）")
        # 并发下各批完成顺序不定，启动时的按批号百分比会回退 → 只打日志；
        # 进度统一走 _report_batch_done（按「已完成批数」单调推进，与完成顺序无关）。
        sub_prompt = prompt.replace("__N__", str(len(sub)))
        # ★ 2026-10-17（Task3·解析提速/提准）：把标题栏权威事实（确定性抽取）注入本批提示词，
        #   模型直接采用、不必从图中重读小字/换算单位 —— 更准且更快（少花 token 在辨读小字上）。
        if page_facts:
            _fb = _facts_block_for_batch(page_facts, idxs)
            if _fb:
                sub_prompt = sub_prompt + _fb
                print(f"[识图] 第 {ci}/{len(chunks)} 批已注入标题栏权威事实（{len(sub)} 页）")
        # 2026-11-19：默认值带「识别失败」标记（不是 None）—— 只有模型真的返回 other 才覆盖成 None，
        # 这样超时/网关失败的页能一路带到缺口与审计，不会被当成「封面页」静默丢明细。
        res = [("other", {"_parse_failed": True})] * len(sub)
        try:
            obj = _call_vlm_multi(client, sub, sub_prompt, timeout=to)
        except InterruptedError:
            raise                      # 2026-10-21：取消直接上抛，不进入逐页降级
        except Exception as e:      # noqa: BLE001
            print(f"❌ 第 {ci}/{len(chunks)} 批识图失败：{type(e).__name__}: {str(e)[:200]}"
                  f"（用时 {time.time()-p0:.1f}s）→ 降级：先半批重试，仍失败再逐页")
            # ★ 2026-11-16（P0-3）：新增「半批」中间档。
            #   旧实现整批失败直接逐页 = 同一批图被送两次（成本≈2×），且逐页 N 次串行
            #   在小图上完全没必要。半批请求更小，多数失败（超时/截断/网关 5xx）
            #   在这一档就能收回；只有半批也失败的那几页才落到单页。
            _left = list(range(len(idxs)))
            if len(idxs) > 1:
                _mid = len(idxs) // 2
                for _half in (list(range(_mid)), list(range(_mid, len(idxs)))):
                    _cx.check_cancelled()
                    _hk = [idxs[k] for k in _half]
                    _hp = prompt.replace("__N__", str(len(_half)))
                    if page_facts:
                        _hfb = _facts_block_for_batch(page_facts, _hk)
                        if _hfb:
                            _hp = _hp + _hfb
                    try:
                        _hobj = _call_vlm_multi(
                            client, [image_paths[i] for i in _hk], _hp,
                            timeout=_vlm_timeout_for(len(_hk),
                                                     px=sum(_px.get(i, 0) for i in _hk)))
                        _harr = _as_result_list(_hobj)
                    except InterruptedError:
                        raise
                    except Exception as _he:                     # noqa: BLE001
                        print(f"[半批] 第 {ci} 批 · {len(_half)} 页重试失败："
                              f"{type(_he).__name__}: {str(_he)[:120]}")
                        continue
                    if isinstance(_harr, list) and len(_harr) >= len(_half):
                        for _j, _k in enumerate(_half):
                            _el = validate_page_result(_harr[_j])
                            if isinstance(_el, dict) and _el.get("type") in ("assembly", "part", "other"):
                                res[_k] = (_el.get("type"), _el.get("data"))
                                if _k in _left:
                                    _left.remove(_k)
                        print(f"[半批] 第 {ci} 批 · {len(_half)} 页重试成功")
            # 半批没收回来的那几页才逐页（原逐页路径保持不变）
            for k in _left:
                _cx.check_cancelled()          # 逐页降级也可能很长 → 每页前看取消
                i = idxs[k]
                try:
                    res[k] = vlm_parse_page(image_paths[i], client)
                except InterruptedError:
                    raise
                except Exception as e2:  # noqa: BLE001
                    print(f"❌ 第 {i+1} 页逐页解析也失败：{type(e2).__name__}: {str(e2)[:120]}")
            return ci, res
        _cx.check_cancelled()          # 模型返回时用户已取消 → 结果丢弃
        print(f"✅ 第 {ci}/{len(chunks)} 批返回（用时 {time.time()-p0:.1f}s）")
        arr = _as_result_list(obj)      # 兼容 {"pages":[...]} 之类的包壳
        if arr is None:
            print(f"[警告] 第 {ci}/{len(chunks)} 批未返回数组（收到 {type(obj).__name__}）"
                  f"→ 该批降级逐页解析")
            for k, i in enumerate(idxs):
                _cx.check_cancelled()
                try:
                    res[k] = vlm_parse_page(image_paths[i], client)
                except InterruptedError:
                    raise
                except Exception:  # noqa: BLE001
                    pass
            return ci, res
        if len(arr) < len(sub):
            print(f"[提示] 第 {ci}/{len(chunks)} 批只返回 {len(arr)}/{len(sub)} 页"
                  f"（多半被 token 上限截断）→ 缺失页降级逐页补齐")
        for k, el in enumerate(arr[:len(sub)]):
            el = validate_page_result(el)
            if isinstance(el, dict) and el.get("type") in ("assembly", "part", "other"):
                res[k] = (el.get("type"), el.get("data"))
            # else 保持默认 ("other", None)
        for k in range(len(arr), len(sub)):
            _cx.check_cancelled()
            i = idxs[k]
            try:
                res[k] = vlm_parse_page(image_paths[i], client)
            except InterruptedError:
                raise
            except Exception:  # noqa: BLE001
                pass
        _report_batch_done()
        return ci, res

    # ★ 2026-10-17（P0·解析提速）：批间并发。单批数量少、各自带超时，故并发安全；
    #   整本墙钟 ≈ 最慢单批（而非批数×单批）。批数=1 时退化为原串行、零额外开销。
    # ★ 2026-10-17（P0#1 加固）：每个提交 future 各复制一份提交线程的 contextvars
    #   （web_api 用 ContextVar 携带 task_id）——否则池线程里 _log/_progress 找不到
    #   任务，批内日志与进度会被静默丢弃（界面表现：卡住、日志太少）。同一个 Context
    #   对象不能被多个线程同时进入，故必须每 future 一份 copy_context()。
    ordered = [None] * len(chunks)
    if len(chunks) <= 1:
        if chunks:
            ordered[0] = _run_one_batch(1, chunks[0])
    else:
        _workers = max(1, min(len(chunks), _VLM_BATCH_WORKERS))
        # ★ 2026-10-21：不再用 `with ThreadPoolExecutor(...)` —— 它的 __exit__ 会
        #   shutdown(wait=True)，取消时仍要等在途 HTTP 跑完（单批超时可达数分钟）。
        #   改为手动管理：取消 → cancel 未开始的 future + 非阻塞 shutdown，立即返回。
        _ex = _cf.ThreadPoolExecutor(max_workers=_workers, thread_name_prefix="vlmpar")
        _futs = {_ex.submit(_cv.copy_context().run, _run_one_batch, ci, idxs): ci
                 for ci, idxs in enumerate(chunks, 1)}
        _abort = False
        try:
            _pending = set(_futs)
            while _pending:
                if _cx.is_cancelled():
                    _abort = True
                    for _f in _pending:
                        _f.cancel()
                    raise InterruptedError(_cx.CANCEL_MESSAGE)
                # 带超时等待：保证取消检查 ≤0.25s 一次（as_completed 会一直阻塞到有批完成）
                _done, _pending = _cf.wait(_pending, timeout=0.25,
                                           return_when=_cf.FIRST_COMPLETED)
                for _f in _done:
                    _ci = _futs[_f]
                    try:
                        _r = _f.result()      # _run_one_batch 已吞批内异常，正常到不了这
                    except InterruptedError:
                        _abort = True
                        raise
                    except Exception as _be:      # noqa: BLE001 —— 防御：worker 整体崩也不拖垮整本
                        print(f"❌ 第 {_ci}/{len(chunks)} 批执行器异常（{type(_be).__name__}: "
                              f"{str(_be)[:120]}）→ 该批按 other 占位")
                        _r = (_ci, [("other", {"_parse_failed": True})] * len(chunks[_ci - 1]))
                    ordered[_ci - 1] = _r
        finally:
            try:
                _ex.shutdown(wait=not _abort, cancel_futures=_abort)
            except TypeError:                     # Python 3.8 无 cancel_futures
                _ex.shutdown(wait=not _abort)
    all_results = []
    for _item in ordered:
        if not _item:                         # 理论不可达（上面已全覆盖）；防御性跳过
            continue
        _ci, _res = _item
        all_results.extend(_res)
    _report(55, "识图完成，正在整理结果")
    # 兜底：长度与页数不一致时补齐，保证与 imgs 顺序对齐
    # 2026-11-19：失败页必须带「识别失败」标记 —— 旧代码补 ("other", None) 等于把「没读到」
    # 伪装成「封面/说明页」：整页产品与明细消失、缺口表无记录，下游还会按「全页 other」去猜 BOM。
    while len(all_results) < n:
        all_results.append(("other", {"_parse_failed": True, "page": len(all_results) + 1}))
    # ★ 2026-10-17（P0#2·事后机检）：识别结果 vs 明细表原文确定性核对（只告警，绝不改写）。
    #   注入提示词是「事前防错」，这里是「事后兜底」——qty/材料对不上当场写日志，
    #   人工在 BOM 确认页一眼能看到该信谁。无明细表 / 无文本层 → 静默跳过。
    # ★ 2026-11-16（P0-2）：核对/机检的返回**不再丢弃** —— 装进 _LAST_AUDIT 旁路，
    #   由编排层 process_one_pdf 用 pop_last_audit() 取走挂到 product["audit"]。
    #   刻意不改本函数返回契约（仍是 list[(type,data)]）：6+ 处测试与
    #   _expand_skipped_results 都按这个形状解包。
    _audit_st = {}
    try:
        _audit_st = _audit_vlm_vs_bom(page_facts, all_results[:n]) or {}
    except Exception as _ae:      # noqa: BLE001 —— 核对绝不能影响主流程
        print(f"[BOM核对] 跳过（{type(_ae).__name__}: {str(_ae)[:120]}）")
    # ★ 2026-10-16c（技能系统 · 输出后机检）：按所选专家的方法论确定性复核一遍。
    #   提示词只能"降低违规概率"，机检才能"保证下限"——把该外购的编了工序、
    #   该分层的合并成一行这类结构性问题当场抓出来并写进日志，避免静默算错钱。
    _sk_res = None
    try:
        _sk_res = _sk_validate(skill_ids, all_results[:n], _report)
    except Exception as _ske:     # noqa: BLE001
        print(f"[技能机检] 跳过（{type(_ske).__name__}）")
    # 2026-11-19：把「识别失败的页」单独留痕（页号）—— 失败页的明细缺失必须可追，
    # 不能因为页码判 other 就从缺口清单里消失。
    _failed_pages = [i + 1 for i, (_t, _d) in enumerate(all_results[:n])
                     if isinstance(_d, dict) and _d.get("_parse_failed")]
    _store_audit(_audit_st, _sk_res, failed_pages=_failed_pages)
    return all_results[:n]


def _store_audit(cross_st, skill_res, failed_pages=None):
    """把本次解析的审计结果放进模块级旁路（下一次 pop_last_audit 取走）。"""
    global _LAST_AUDIT
    with _AUDIT_LOCK:
        _LAST_AUDIT = {"cross_check": cross_st or {},
                       "skill_check": _skill_check_dict(skill_res),
                       "parse_failed_pages": list(failed_pages or [])}


def _skill_check_dict(res):
    if not isinstance(res, dict):
        return {}
    st = res.get("stats") or {}
    return {"rows": int(st.get("rows") or 0),
            "errors": int(st.get("errors") or 0),
            "warns": int(st.get("warns") or 0),
            "issues": (res.get("issues") or [])[:20]}


def pop_last_audit():
    """取走并清空本次解析的审计结果（旁路，不参与返回契约）。

    调用方：biz_pdf_pipeline.process_one_pdf 在 vlm_parse_pages 之后调用，
    结果并入 product["audit"]。取不到（未跑 VLM / 非本进程）→ 返回空 dict。
    """
    global _LAST_AUDIT
    with _AUDIT_LOCK:
        _a, _LAST_AUDIT = _LAST_AUDIT, None
    return _a or {}


def pop_vlm_trace():
    """取走并清空 per-call trace（P1-1）。返回 [{model,thinking,ms,out_chars,path}, ...]。"""
    with _AUDIT_LOCK:
        _out = list(_VLM_TRACE)
        _VLM_TRACE.clear()
    return _out


def _sk_validate(skill_ids, results, report=None):
    """按技能方法论的 checks 复核 VLM 抽出结果；只记录告警，绝不改写数据。"""
    ids = [str(x) for x in (skill_ids or []) if x]
    if not ids:
        return None
    rows = []
    for _t, d in (results or []):
        if not isinstance(d, dict):
            continue
        for p in (d.get("parts") or d.get("bom") or d.get("rows") or []):
            if isinstance(p, dict):
                rows.append(p)
    if not rows:
        return None
    try:
        from business_logic import biz_skills as _SK
        res = _SK.validate_output(ids, rows)
    except Exception as e:                       # 机检绝不能影响主流程
        print("[技能机检] 跳过（%s）" % e)
        return None
    st = res.get("stats") or {}
    if not (res.get("issues") or []):
        if report:
            report(56, "✅ 技能机检通过（%d 行 / %d 位专家）" % (st.get("rows", 0), len(ids)))
        return res
    print("[技能机检] %d 行 · 错误 %d · 告警 %d"
          % (st.get("rows", 0), st.get("errors", 0), st.get("warns", 0)))
    for i in (res.get("issues") or [])[:12]:
        print("   [%s] %s" % (i.get("level"), i.get("msg")))
    if report:
        report(56, "⚠ 技能机检：错误 %d / 告警 %d（详见日志）"
               % (st.get("errors", 0), st.get("warns", 0)))
    return res
# ============ 4. 输出（归一：类型白名单 · 规格/证据就地修正）============

# ★ 2026-11-25（用户口径「工序只能从规则出来」）：
#   原 `_times_from_features`（∅孔/折弯/焊缝数 → 工序次数）已删除；
#   工序与次数统一由 craft_rules 的 match_process_rules 落值。



def _normalize_vlm_part(p, alias):
    """把大模型返回的部件/外购件归一成建树与计费所需字段。

    ★ 2026-11-25：工序不再由模型决定（processes/procs 一律置空，由 craft_rules 统一落值）。
    """
    p["source"] = p.get("parent") or p.get("source") or "未分类"
    # ★ 2026-11-25（用户口径「工序只能从规则出来，其他入口代码都得删除」）：
    #   模型给的工序、features 推导的次数（孔/折弯/焊缝）都不再作为工序来源。
    #   工序统一由 biz_vlm_finalize.apply_rule_processes / bom_rules.apply_rule_fields
    #   按 craft_rules 落值；规则没命中就留空。这里只保留空初始化，
    #   避免旧的 p["processes"] 残留进建树。
    p["processes"] = []
    p["procs"] = []
    p["raw"] = p.get("raw") or " ".join(str(f) for f in (p.get("features") or []))
    if p.get("material"):
        # 识别出的材质名杂乱，归一为材料库键名（如 Q235B→Q235、不锈钢→SUS304）
        p["material"] = alias.get(p["material"], p["material"])
    # qty 保留小数（1.2 件 / 0.4 块 / 0.25 KG 都是合法用量）。
    # 注意 `or 1` 的 falsy 陷阱：qty=0 会被兜成 1 —— 上面已不再产生 0，
    # 这里用 is None 显式判断，避免任何来源的 0 被悄悄改成 1（静默乱计价）。
    _q = p.get("qty")
    # ★ 2026-11-02（放开明细清单铁律的配套闸门）：模型按新口径「图上没写数量就省略 qty」，
    #   这里仍按 1 兜底（保持既有金额口径不动），但**打一个标记**让缺口检测把它列成
    #   「数量图纸未标 · 待人工确认」——缺数据必须可见，绝不静默按 1 算完就报价。
    if _q is None or (isinstance(_q, str) and not _q.strip()):
        p["qty_unmarked"] = True
    # 2026-11-19：模型常把数量写成 "2件"/"2套"/"1.5m" —— 旧代码 float() 抛异常后静默按 1 计，
    # 且不打 qty_unmarked，缺口表也看不到，材料费/人工费直接少算一半。改为抽数字 + 打标记。
    try:
        _f = float(1 if _q is None else _q)
    except (ValueError, TypeError):
        _m = re.search(r"-?\d+(?:\.\d+)?", str(_q))
        _f = float(_m.group()) if _m else 1.0
        p["qty_unmarked"] = True
    # 2026-11-19：负数/超大数量一律拦下（负数量会算出负材料费，合计判负也兜不住单行）。
    if _f < 0 or _f > 100000:
        p["qty_unmarked"] = True
        _f = 0.0
    p["qty"] = int(_f) if float(_f).is_integer() else round(_f, 4)
    return p


def vlm_err_hint(e):
    """把平台原始报错翻译成「去哪、做什么」的中文动作。

    2026-10-14：用户魔搭配置的真实报错是 HTTP 401 + A0211 "user token expired"，
    含义是**访问令牌过期**（不是没额度、不是没实名），不看这段根本不知道该去重新生成令牌。
    """
    s = str(e) or ""
    try:                                      # openai 异常常把平台原始 JSON 放在 body / response 里
        b = getattr(e, "body", None)
        if b:
            s += " " + (json.dumps(b, ensure_ascii=False) if isinstance(b, (dict, list)) else str(b))
    except Exception:                         # noqa: BLE001
        pass
    low = s.lower()
    # 2026-10-14：阿里云百炼（dashscope / *.maas.aliyuncs.com 工作空间网关）—— 必须放在最前：
    #   百炼 "The model xxx does not exist" 会被下面的魔搭分支抢先命中，给出「要带组织前缀」的
    #   误导提示；而 ws- 工作空间网关恰恰是**另一套规则**（只认本空间 Key + 本空间已开通模型）。
    _is_ali = ("maas.aliyuncs.com" in low or "dashscope" in low
               or "model-studio" in low or "aliyun.com/zh/model-studio" in low)
    if _is_ali:
        if "invalid_api_key" in low or "incorrect api key" in low or "invalid api-key" in low:
            return ("百炼 API Key 无效（invalid_api_key）→ ① ws- 开头的是**工作空间专属网关**，"
                    "只认该工作空间自己的 Key：百炼控制台 → 对应工作空间 → API Key；"
                    "拿主账号 sk- Key 打工作空间网关必然失败；② 复制别带空格/换行；"
                    "③ 刚创建的 Key 等 1~2 分钟再测")
        if ("model not found" in low or "does not exist" in low or "not authorized" in low
                or "model_access_denied" in low or "unauthorized model" in low):
            return ("该模型在这个工作空间里不可用 → ws- 工作空间网关只能调用**本空间已开通/部署**的模型，"
                    "公共模型名（qwen-plus / qwen3-vl-plus）不一定在列。"
                    "去百炼控制台 → 工作空间 → 模型管理，用实际列出的模型 ID 填到 model 栏；"
                    "也可 curl <base_url>/models 带上 Key 拉一次真实清单")
        if "insufficient_quota" in low or "arrearage" in low or "欠费" in s or "out of quota" in low:
            return ("百炼额度用尽 / 账号欠费 → 控制台 → 费用与账单，充值或换免费额度内的模型")
        if "throttling" in low or "rate limit" in low or "flow limit" in low:
            return ("百炼触发限流（RPM/TPM 上限）→ 降低并发或换更高配额的模型；"
                    "本系统图纸解析是逐图串行调用，通常只需等待重试")
        if "404" in low or "not found" in low:
            return ("百炼地址 404 → base_url 应为 https://<网关>/compatible-mode/v1（结尾不要多斜杠）；"
                    "工作空间网关请从控制台「调用信息」里整段复制")
        return ("百炼调用失败 → 核对三点：① base_url 整段从控制台复制（工作空间网关 ≠ dashscope 公共端点）；"
                "② api_key 是该工作空间的 Key；③ model 填本空间已开通的模型 ID")

    if "a0211" in low or "token expired" in low or "令牌过期" in s:
        return ("魔搭访问令牌已过期 → 打开 modelscope.cn/my/myaccesstoken，"
                "删掉旧令牌并新建一个（有效期务必选「长期有效」），把新的 ms- 开头令牌填回 api_key 再测")
    if "bind your alibaba cloud" in low or "please bind" in low or "real-name" in low or "实名" in s:
        return ("魔搭账号未绑定阿里云 / 云账号未实名（硬性门槛，无绕过）→ "
                "modelscope.cn 头像 → 绑定阿里云账号，并在阿里云完成个人实名认证")
    if "invalid_model" in low or "invalid model id" in low or "model does not exist" in low:
        return ("模型 ID 错或已下架 → 必须带组织前缀（如 Qwen/Qwen3.8-27B），"
                "并用 curl <base_url>/models 确认当天在列（魔搭清单会动态下架）")
    if "429" in low or "rate limit" in low or "quota" in low or "超出" in s:
        return ("当日额度用完 → 魔搭 2000 次/天、单模型常 ≤200（大模型更紧）；换模型或等次日 0 点重置")
    if "401" in low or "unauthorized" in low or "authentication" in low or "invalid token" in low:
        return ("鉴权失败 → 检查 api_key 是否完整复制（魔搭为 ms- 开头，OpenAI 兼容模式保留前缀；"
                "Anthropic 模式才需去掉 ms-）")
    if "403" in low or "forbidden" in low:
        return ("无权限 → 检查账号是否完成邮箱验证 / 实名认证，或该模型未对你所在区域开放")
    if "404" in low or "not found" in low:
        return ("地址 404 → base_url 写法不对（魔搭是 /v1，不是 /compatible-mode/v1/；百炼才是 /compatible-mode/v1）")
    if "timed out" in low or ("timeout" in low and "connection" not in low):
        # 2026-10-26 实测事故：数夫内网 chat 探测 Request timed out，界面却提示
        # 「连不上 → 检查网络/代理」，用户明明 TCP 通、Key 对、模型 ID 对，被误导去查网络。
        # 读超时（服务收到请求但没在时限内返回）≠ 连不上（TCP 层失败），必须分开给动作。
        return ("读超时 ≠ 连不上：端口是通的，服务收到了请求但没在时限内吐出结果 → "
                "多为推理服务正忙（推理槽位被别的请求占着）或首次调用在加载模型；"
                "稍候点「测试」重试，或到服务所在机器确认是否有长任务 / 卡死的请求在排队")
    if "connection" in low:
        return ("连不上 → 检查网络/代理；本机直连魔搭通常 1 秒内响应")
    return "检查 base_url / model / api_key 三者是否属于同一平台（在「免费通道」下拉里选一个可自动填对）"


def build_vlm_client(cfg=None):
    """按引擎约定构造 OpenAI 客户端：**配置里的 api_key 优先，环境变量（api_key_env）兜底**。

    ★ 2026-11-26（PNG 上传解析 0 部件 · 根因治理）：旧口径是「env 优先、配置兜底」，
      与 `check_vlm_online()`（配置优先、env 兜底）**方向相反** —— 于是出现
      「解析前探活绿灯（用配置 key），真正跑图却 401/连接失败（用 env 里的旧平台 key）」，
      用户看到的是「上传了图、一解析 0 个部件」。
      实测：env `DATA_API_KEY` 里是旧魔搭 key（sk-ws- 开头），配置写的是方舟 key（ark- 开头），
      换平台只改「配置」页 → env 一直把配置压住，模型所有调用都鉴权失败。
      现在统一为「显式配置 > 环境变量」：配置里有 key 就用它，只有配置没填才回落 env
      （内网网关等「key 只放环境变量」的用法仍然可用）。

    2026-10-26：新增可选 cfg —— 传入即用传入配置建 client（模型明细行「🔌 测试」
    逐套探测用），不传维持原行为（读全局 CONFIG）。探测用的临时 client **绝不写回
    CONFIG / overlay**，测完即弃。"""
    vlm = cfg if cfg is not None else _engine().CONFIG.get("vlm", {})
    key = (vlm.get("api_key") or "").strip()
    if not key:
        env_name = vlm.get("api_key_env", "") or ""
        key = os.getenv(env_name, "") if env_name else ""
    base = normalize_base_url((vlm.get("base_url") or "").strip())
    if not key or not base:
        hint = f"请在「配置」页填写 base_url/model，并确保环境变量 {env_name} 已设置 api_key"
        return None, hint
    try:
        from openai import OpenAI
        # max_retries=0：SDK 内置重试（默认 2）会与 biz_vlm_parse._sdk_chat_create 的
        # @retry(3) 叠加成 2×3=6 次（2026-10-15「1395.9s 事故放大器」同源问题），
        # 重试统一由那一层显式管理，SDK 层不许多试。
        # 本 client 两条用途：① web_api「连接测试」探针；② 解析入口逐层传下的 BOM
        # 抽取注入 client（_call_vlm_once SDK 快路径；client=None 的内部调用仍走
        # common.vlm_client.chat urllib 路径）。
        return OpenAI(api_key=key, base_url=base, max_retries=0), None
    except Exception as e:                                   # noqa: BLE001
        return None, f"构造 VLM 客户端失败：{type(e).__name__}: {e}"


# ============ 诊断 · 配置页「🔌 连接测试」用（2026-10-15 阶段二 步18 自 backend/web_api 下沉）============
#   原 web_api 中这三个函数只返回响应 dict、不碰 HTTPException / 会话态，属无状态纯函数，
#   按既有判据「无状态纯函数 → 可迁 biz」下沉本模块；web_api 只留同名转发壳。
#   `_brief` / `_tcp_reach` 经全项目引用核查**仅被这三个函数使用**，故一并随迁（web_api 侧删除）。

def _brief(e):
    """异常 → 单行短文本（截 160 字），给用户看的诊断摘要。"""
    s = str(e)
    return s[:160] if s else type(e).__name__


def _tcp_reach(base, timeout=5):
    """探 base_url 的 host:port 是否可达（TCP 层）。

    2026-10-14：真实故障案例 —— base_url 填错成 <VLM_SERVER>（该主机有网关，
    但后端挂了，返回 502 upstream connect failed），界面只显示「超时」，根本无法定位。
    连不通时先探 TCP，能分清「主机/端口不可达」和「连上了但服务报错」两种完全不同的问题。
    """
    try:
        from urllib.parse import urlparse
        u = urlparse(base)
        host = u.hostname or ""
        port = u.port or (443 if u.scheme == "https" else 80)
        if not host:
            return None
        import socket
        s = socket.create_connection((host, port), timeout=timeout)
        s.close()
        return True, "%s:%s" % (host, port)
    except Exception as e:                               # noqa: BLE001
        return False, "%s:%s（%s）" % (host, port, type(e).__name__)


def vlm_probe_client(cfg=None):
    """配置页「连接测试」的前置：读配置 → 建探测用 client → 把探测超时压到 15s。

    2026-10-26：新增可选 cfg —— 传入即按该套配置探测（模型明细行逐套测试），
    不传维持原行为（读全局 CONFIG['vlm']）。探测不写 CONFIG。

    返回 (client, vlm, early)：`early` 非 None 时表示不可探测（未配置 base_url/model、或建
    client 失败），调用方应**原样把它返回给前端**。`vlm` 供调用方读取 enable_thinking 等开关。
    """
    vlm = (cfg if cfg is not None else _engine().CONFIG.get("vlm", {})) or {}
    model = (vlm.get("model") or "").strip()
    base = (vlm.get("base_url") or "").strip()
    if not (base and model):
        return None, vlm, {"ok": False, "configured": False,
                "detail": "未配置 base_url / model（请在「配置」页填写；未配置不影响 CAD 矢量解析）"}
    client, err = build_vlm_client(vlm)
    if err:
        return None, vlm, {"ok": False, "configured": True, "model": model, "detail": err}
    try:
        client._client.timeout = 15          # 探测最多等 15s，别卡住按钮
    except Exception:                         # noqa: BLE001
        pass
    return client, vlm, None


def vlm_list_models(client, model):
    """① models.list —— 只用于诊断（有哪些模型、ID 对不对），**不作为通过依据**。

    ★ 2026-10-14：models.list **不校验** chat 的 model id —— 列表拉得到 ≠ 模型可用。
      实测：model 填错（MOSS-VL-Instruct）时 list 照样成功 → 旧版报「✅ 已连通」假绿灯，
      用户点「开始解析」才炸 400 Invalid model id。所以列表里没有该模型时必须再发
      一个极小 chat 探测，并明确报出「模型 ID 不在可用列表」+ 给可用模型示例。
    ★ 2026-10-14 二修：实测不带 Authorization 打魔搭 /v1/models 照样 200 返回完整清单，
      所以「列表拉得到 / 模型在列表里」完全不能证明 key 有效、账号可用。
      旧版命中列表就直接 return ok → 用户 token 早已过期却一直显示绿灯，
      直到「开始解析」才炸 401 A0211 user token expired。现在一律以真实 chat 为准。

    返回 (names, list_err, inlist_txt)：模型 id 清单 / 拉取失败原因 / 给用户看的「在不在列表」提示。
    """
    names, list_err = [], ""
    try:
        lst = client.models.list()
        names = [getattr(x, "id", "") for x in (lst.data or [])]
    except Exception as e1:                   # noqa: BLE001
        list_err = _brief(e1)
        names = []
    inlist_txt = ("；模型 ID 在可用列表中（共 %d 个）" % len(names)) if (names and model in names) else (
        "；⚠️ 模型 ID 不在可用列表（共 %d 个）" % len(names) if names else "")
    return names, list_err, inlist_txt


def vlm_chat_fail_detail(e2, names, base, list_err, inlist_txt):
    """② 真实 chat 探测失败时的诊断详情。

    拼「备选视觉模型提示 + TCP 预检（分清「服务没起」还是「模型/鉴权/配额」）+ 常见原因」。
    """
    _vis_kw = ("vl", "vision", "-s1", "internvl", "minicpm", "glm-4v", "ernie-4.5-vl")
    _vis = [x for x in names if any(k in x.lower() for k in _vis_kw)][:6]
    _alt = (f"｜该平台可用视觉模型：{'、'.join(_vis)}" if _vis else
            (f"｜可用模型示例：{'、'.join(names[:6])}" if names else ""))
    _tcp = _tcp_reach(base)
    _tcp_txt = ""
    if _tcp is not None and not _tcp[0]:
        _tcp_txt = ("\n🔌 TCP 预检：%s **连不上**（主机不可达 / 端口未监听）"
                    "—— 请核对 base_url 的 IP 与端口，确认模型服务已启动" % _tcp[1])
    elif _tcp is not None:
        _tcp_txt = "\n🔌 TCP 预检：%s 可连通（服务在跑，问题出在模型/鉴权/配额）" % _tcp[1]
    return (f"❌ 真实调用失败：{_brief(e2)}{inlist_txt}"
            + (f"｜models.list 也失败：{list_err}" if list_err else "")
            + _alt + _tcp_txt + "\n👉 " + vlm_err_hint(e2))


# 图像生成模型（不是 chat/VLM）识别：这类模型打 /chat/completions 必 400/404，
# 但打 /images/generations 是通的。测试按钮必须按能力选端点，不能拿 chat 一概而论。
_IMAGE_MODEL_HINTS = (
    "qwen-image", "image-edit", "gpt-image", "dall-e", "imagen",
    "flux", "diffusion", "sdxl", "stable-diffusion", "kolors",
    "seedream", "wanx", "image-gen", "text-to-image",
)


def is_image_model(model):
    """模型名像图像生成/图像编辑模型 → 只测 images 端点，不测 chat。"""
    name = (model or "").strip().lower()
    return any(k in name for k in _IMAGE_MODEL_HINTS)


def vlm_probe_image_cfg(cfg):
    """图像生成模型专用探测：POST `<base>/images/generations`，HTTP 2xx 即通过。

    2026-11-27（魔搭 Qwen-Image-2.1-Turbo 测试 404 的真根）：
      · base 少 `/v1` → 连 `/chat/completions` 都是 404 page not found；
      · 补 `/v1` 后 chat 仍 400「has no provider supported」，因为它根本不是 chat 模型；
      · 同 Key 打 `/v1/images/generations` 返回 200（task_status=SUCCEED）。
    这里只验证「地址 + Key + 模型 ID + 生图路由」，不等待图片生成完；
    同时明确标注该模型**不能**用于图纸解析 VLM。
    """
    vlm = cfg or {}
    model = (vlm.get("model") or "").strip()
    base = normalize_base_url((vlm.get("base_url") or "").strip())
    if not (base and model):
        return {"ok": False, "configured": False, "model": model,
                "detail": "未配置 base_url / model"}
    key = (vlm.get("api_key") or "").strip()
    if not key:
        env_name = vlm.get("api_key_env", "") or ""
        key = os.getenv(env_name, "") if env_name else ""
    url = base.rstrip("/") + "/images/generations"
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    payload = {"model": model, "prompt": "a red apple on a white background", "n": 1}
    t0 = time.perf_counter()
    try:
        import requests
        r = requests.post(url, headers=headers, json=payload, timeout=45)
        # 魔搭部分生图模型要求异步头；带同步请求时返回 400 明确提示，补一次头再测。
        if r.status_code == 400 and "async-mode" in (r.text or "").lower():
            headers["X-ModelScope-Async-Mode"] = "true"
            r = requests.post(url, headers=headers, json=payload, timeout=45)
        ms = int((time.perf_counter() - t0) * 1000)
        if 200 <= int(r.status_code) < 300:
            _task = ""
            try:
                _j = r.json()
                _task = str(_j.get("task_status") or _j.get("status") or "")
            except Exception:                            # noqa: BLE001
                pass
            return {"ok": True, "configured": True, "model": model, "kind": "image",
                    "latency_ms": ms, "probe": "image-generations", "models": [],
                    "detail": (f"✅ 图像生成接口通过（HTTP {r.status_code}；{ms}ms；"
                               f"POST {url}；{('task_status=' + _task + '；') if _task else ''}"
                               f"base={base}）"
                               "｜⚠️ 这是图像生成模型，不能用作图纸解析 VLM；"
                               "图纸识别请选用对话/视觉模型")}
        _body = (r.text or "")[:220]
        _hint = ""
        if r.status_code in (401, 403):
            _hint = "→ Key 无效/过期：魔搭控制台重新生成访问令牌"
        elif r.status_code == 404:
            _hint = ("→ 路径不存在：魔搭 Base URL 应为 "
                     "https://api-inference.modelscope.cn/v1（当前请求 %s）" % url)
        elif r.status_code == 400:
            _hint = "→ 模型 ID 或生图路由不被该平台支持；核对模型是否已开通"
        return {"ok": False, "configured": True, "model": model, "kind": "image",
                "latency_ms": ms, "probe": "image-generations", "models": [],
                "detail": (f"❌ 图像生成测试失败：HTTP {r.status_code}：{_body}"
                           + (f"\n👉 {_hint}" if _hint else ""))}
    except Exception as e:                               # noqa: BLE001
        ms = int((time.perf_counter() - t0) * 1000)
        return {"ok": False, "configured": True, "model": model, "kind": "image",
                "latency_ms": ms, "probe": "image-generations", "models": [],
                "detail": (f"❌ 图像生成测试失败：{_brief(e)}"
                           f"\n👉 请核对 Base URL（魔搭必须是 https://api-inference.modelscope.cn/v1）"
                           f"与网络连通性")}


def vlm_probe_cfg(cfg):
    """按**传入配置**做完整连通探测（模型明细行「🔌 测试」按钮用；2026-10-26）。

    与全局 /api/vlm/ping 同一套判定口径：models.list 仅诊断 → **极小真实 chat 为准**，
    开思考时校验正文非空防假绿灯。cfg 取自前端行数据（base_url/model/api_key/
    api_key_env/enable_thinking），**只读探测、绝不写 CONFIG / overlay / 数据库**。
    返回 dict：{ok, configured, model, detail, models}。
    """
    _raw = cfg if cfg is not None else (_engine().CONFIG.get("vlm", {}) or {})
    if is_image_model((_raw.get("model") or "")):
        return vlm_probe_image_cfg(_raw)
    client, vlm, early = vlm_probe_client(cfg)
    if early is not None:
        return early
    model = (vlm.get("model") or "").strip()
    base = (vlm.get("base_url") or "").strip()
    names, list_err, _inlist = vlm_list_models(client, model)
    _think = bool(vlm.get("enable_thinking"))
    _mt = 256 if _think else 1
    from common.vlm_client import thinking_flags          # 三种写法一起发，见其 docstring
    _extra = thinking_flags(_think)
    try:
        # timeout=45（原 20）：2026-10-26 实测数夫内网 strata 服务排队可达 ~32s
        # （推理仅 ~3s，其余在槽位排队），20s 会把「忙但能用」误报成「连接失败」。
        _resp = client.chat.completions.create(
            model=model, messages=[{"role": "user", "content": "ping"}],
            max_tokens=_mt, timeout=45, extra_body=_extra)
        _txt = (getattr(_resp.choices[0].message, "content", "") or "").strip()
        if _think and not _txt:
            return {"ok": False, "configured": True, "model": model,
                    "detail": (f"⚠️ 模型能连通，但开启思考模式后没返回正文"
                               f"（思考过程耗尽了探测预算 {_mt} token）{_inlist}"
                               f"\n👉 请关闭该套配置的思考模式，或换用输出上限更大的模型"),
                    "models": names[:30]}
        return {"ok": True, "configured": True, "model": model,
                "detail": (f"✅ 真实调用通过（base={base}；思考模式：{'开' if _think else '关'}）{_inlist}"
                           "｜ 注：模型列表免 Key 也能拉取，故以真实 chat 探测为准"),
                "models": names[:30]}
    except Exception as e2:                   # noqa: BLE001
        return {"ok": False, "configured": True, "model": model,
                "detail": vlm_chat_fail_detail(e2, names, base, list_err, _inlist),
                "models": names[:30]}


# ============ 快速探测（2026-10-27）：把「点测试」从秒级压到百毫秒级 ============
#   分段实测（_scratch/probe_bench.py，同一套配置各跑一遍）：
#     数夫内网   models.list 101ms · 非流式 chat 1727ms · 流式首字  131ms
#     魔搭API    models.list 1461ms · 非流式 chat  409ms · 流式首字  591ms
#     错 Key 套  models.list 202ms(401) · 非流式 100ms(401) · 流式 103ms(401)
#   两个白等的地方：
#     ① models.list 本来就不参与通过判定（见 vlm_list_models 两条 ★ 教训），却先花 0.1~1.5s
#        → 挪到**失败分支**只做诊断（失败时才需要「平台有哪些模型」）；
#     ② 非流式 chat 要等整条回复生成完，而连通性在**第一个增量**就已证明（鉴权过、模型 ID
#        有效、路由通）→ 改流式，拿到首字即断开。
#   判定口径不变：仍以「真实调用」为准，401 / 400 / 模型 ID 不存在一律红。

_PROBE_CLIENTS = {}          # (base_url, key签名) → OpenAI client：复用 httpx 连接池，省掉每次 TLS 握手
_PROBE_CLIENT_MAX = 8


def _probe_client(cfg):
    """探测专用客户端（同 base_url+key 复用一份）。只读探测用，绝不写 CONFIG / overlay。"""
    base = (cfg.get("base_url") or "").strip()
    ck = (base, (cfg.get("api_key") or "") + "|" + (cfg.get("api_key_env") or ""))
    c = _PROBE_CLIENTS.get(ck)
    if c is not None:
        return c, None
    c, err = build_vlm_client(cfg)
    if err:
        return None, err
    if len(_PROBE_CLIENTS) >= _PROBE_CLIENT_MAX:      # 配置改多了就整池丢掉重建，避免拿旧 key 探测
        _PROBE_CLIENTS.clear()
    _PROBE_CLIENTS[ck] = c
    return c, None


def _probe_fail(client, e, model, base, t0):
    """快速探测失败 → 补一次 models.list 做诊断，复用旧版 vlm_chat_fail_detail 的完整口径
    （备选视觉模型 / TCP 预检 / 常见原因），保证「变快」不以「变模糊」为代价。

    401/403 这类鉴权失败**跳过** models.list：同一个错 Key 再打一次列表也还是 401，
    白送一个来回（实测外网千问 401 时 list 多花 ~300ms）。"""
    _sc = getattr(e, "status_code", None)
    if _sc in (401, 403):
        names, list_err, inlist = [], "鉴权失败，未再拉模型列表（免 Key 也能拉列表，无诊断价值）", ""
    else:
        names, list_err, inlist = vlm_list_models(client, model)
    return {"ok": False, "configured": True, "model": model,
            "detail": vlm_chat_fail_detail(e, names, base, list_err, inlist),
            "models": names[:30],
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "probe": "stream-first-token"}


def vlm_probe_cfg_fast(cfg, first_timeout=6.0, grace_ms=1200):
    """流式「首字即判定」的快速连通探测（模型明细行 ⚡ 测试用；2026-10-27）。

    与 vlm_probe_cfg 同一判定口径、同一返回契约，另加 `latency_ms` / `probe` 两个字段
    给前端显示「响应时间 xx ms」。端点不支持流式、或抛出非接口类异常时**自动回退旧的
    完整探测**（vlm_probe_cfg），所以最坏情况等于现在的行为，不会更差。
    """
    vlm = cfg or {}
    model = (vlm.get("model") or "").strip()
    base = normalize_base_url((vlm.get("base_url") or "").strip())
    if not (base and model):
        return {"ok": False, "configured": False,
                "detail": "未配置 base_url / model（请在「配置」页填写；未配置不影响 CAD 矢量解析）"}
    # ★ 图像生成模型不走 chat：Qwen-Image 打 /chat/completions 必 400/404，
    #   统一改测 /images/generations（2026-11-27 魔搭 404 修复）。
    if is_image_model(model):
        return vlm_probe_image_cfg(vlm)
    # ① 主机不通就别让 SDK 干等一轮超时（旧版只在失败后才做 TCP 预检，等于白等）
    tcp = _tcp_reach(base, timeout=2.0)
    if tcp is not None and not tcp[0]:
        return {"ok": False, "configured": True, "model": model, "models": [], "latency_ms": 0,
                "probe": "tcp-precheck",
                "detail": ("❌ 服务不可达：TCP 预检 %s 连不上（主机不可达 / 端口未监听）"
                           "\n👉 请核对 base_url 的 IP 与端口，确认模型服务已启动" % tcp[1])}
    client, err = _probe_client(dict(vlm))
    if err:
        return {"ok": False, "configured": True, "model": model, "detail": err, "models": []}
    _think = bool(vlm.get("enable_thinking"))
    from common.vlm_client import thinking_flags          # 三种写法一起发，见其 docstring
    _extra = thinking_flags(_think)
    t0 = time.perf_counter()
    try:
        st = client.chat.completions.create(
            model=model, messages=[{"role": "user", "content": "ping"}],
            max_tokens=256 if _think else 8, timeout=first_timeout,
            extra_body=_extra, stream=True)
    except Exception as e:                                   # noqa: BLE001
        return _probe_fail(client, e, model, base, t0) if getattr(e, "status_code", None) \
            else vlm_probe_cfg(cfg)                          # 非接口类异常（不认 stream 等）→ 回退旧探测
    t_first, got_content, got_reason = 0.0, False, False
    try:
        for ch in st:
            d = ch.choices[0].delta if getattr(ch, "choices", None) else None
            if d is None:
                continue
            c = getattr(d, "content", None)
            rc = getattr(d, "reasoning_content", None)
            if not c and not rc:
                continue
            # ★ 第一个增量到手就收工：鉴权过、模型 ID 有效、路由通，连通性已经证明。
            #   （早先这里想「再等一下看有没有正文」，结果服务端只推思考增量时，
            #     下一次 read 会一直阻塞到读超时 —— 内网套实测卡到 7s，反而比旧版慢。）
            t_first = time.perf_counter()
            got_content, got_reason = bool(c), bool(rc) and not c
            break
    except Exception as e2:                                  # noqa: BLE001
        try:
            st.close()
        except Exception:                                    # noqa: BLE001
            pass
        if not (t_first or got_content or got_reason):
            return _probe_fail(client, e2, model, base, t0) if getattr(e2, "status_code", None) \
                else vlm_probe_cfg(cfg)
    finally:
        try:
            st.close()
        except Exception:                                    # noqa: BLE001
            pass
    if not (t_first or got_content or got_reason):
        return vlm_probe_cfg(cfg)                            # 流开完却一个增量没有 → 交回旧探测给权威结论
    ms = int(((t_first or time.perf_counter()) - t0) * 1000)
    _inlist = ""                                             # 快速路径不再拉列表（省 0.1~1.5s）
    if got_content:
        detail = ("✅ 真实调用通过（首字 %dms；base=%s；思考模式：%s）"
                  % (ms, base, "开" if _think else "关"))
    elif _think:
        detail = ("⚠️ 模型能连通（首个思考增量 %dms；base=%s），但探测窗口内只见到思考增量、"
                  "还没出正文 —— 思考模式链路长，正式解析的输出额度系统已预留，"
                  "若解析仍报空，请关闭该套配置的思考模式" % (ms, base))
    else:
        detail = ("✅ 真实调用通过（首个增量 %dms，该模型先出思考再出正文；base=%s；思考模式：关）"
                  % (ms, base))
    return {"ok": True, "configured": True, "model": model, "detail": detail + _inlist,
            "models": [], "latency_ms": ms, "probe": "stream-first-token"}


def _norm_pn(s):
    """图号归一：去空白与常见分隔符、统一大写，供明细表与识别结果对键。"""
    return re.sub(r"[\s\-_/．.、,，]", "", str(s or "")).upper()


def _audit_vlm_vs_bom(page_facts, results, report=None):
    """确定性核对：识别结果的 图号/数量/材料 vs 明细表原文（只告警，绝不改写数据）。

    2026-10-17（P0#2）：明细表是「图纸原文·权威事实」，而 qty/材料正是模型最高频错处。
    注入提示词是事前防错，这里是事后机检——对得上皆大欢喜，对不上当场写日志，人工在
    BOM 确认页一眼能看到该信谁。无明细表 / 无文本层 → 静默返回。
    注意「疑漏件」是启发式：整台汇总行可能分布在多页，可人工忽略。

    ★ 2026-11-16（P0-2）：**新增结构化返回值**（统计 dict），供 AuditReport 采集。
      旧实现只 print → 核对结果没有任何出口，「结果验证通过率」无法计算。
      返回 {"table_rows","qty","material","missing","total_warn"}；
      数据仍一字不改，行为与旧版逐条一致。
    """
    _st = {"table_rows": 0, "qty": 0, "material": 0, "missing": 0, "total_warn": 0}
    if not page_facts or not results:
        return _st
    table = {}
    for f in page_facts:
        if not f:
            continue
        for r in (f.get("bom_rows") or []):
            pn = _norm_pn(r.get("part_no"))
            if pn and pn not in table:
                table[pn] = r
    if not table:
        return _st
    _st["table_rows"] = len(table)
    seen, n_warn = set(), 0
    for _pt, pd in (results or []):
        if not isinstance(pd, dict):
            continue
        rows = ((pd.get("parts") or []) + (pd.get("purchased") or [])
                + (pd.get("assemblies") or []))
        for row in rows:
            if not isinstance(row, dict):
                continue
            pn = _norm_pn(row.get("part_no") or row.get("partno") or row.get("dwg_no"))
            if not pn or pn not in table:
                continue
            seen.add(pn)
            tr = table[pn]
            _pn_show = row.get("part_no") or tr.get("part_no") or pn
            # —— 数量核对（明细表原文是权威事实）——
            try:
                vq = float(row.get("qty"))
            except (TypeError, ValueError):
                vq = None
            if vq is not None and tr.get("qty") is not None and abs(vq - tr["qty"]) > 1e-6:
                print(f"[BOM核对] ⚠ 图号 {_pn_show} 数量不一致：识别 {row.get('qty')} vs "
                      f"明细表原文 {tr['qty']:g}（以明细表为准，请人工复核）")
                n_warn += 1
                _st["qty"] += 1
            # —— 材料核对（双向包含才算一致：模型可能写 Q235B、表里写 Q235）——
            vm = re.sub(r"[\s\-]", "", str(row.get("material") or "")).upper()
            tm = re.sub(r"[\s\-]", "", str(tr.get("material") or "")).upper()
            if vm and tm and vm != tm and vm not in tm and tm not in vm:
                print(f"[BOM核对] ⚠ 图号 {_pn_show} 材料不一致：识别 {row.get('material')} vs "
                      f"明细表原文 {tr['material']}（以明细表为准，请人工复核）")
                n_warn += 1
                _st["material"] += 1
    # —— 明细表里有的行，识别结果里没有 → 疑漏件（启发式，可人工忽略）——
    for pn, tr in table.items():
        if pn not in seen and (tr.get("name") or tr.get("qty") is not None):
            print(f"[BOM核对] ⚠ 明细表行「{tr.get('part_no') or pn} {tr.get('name') or ''} "
                  f"数量{tr.get('qty')}」未在识别结果中找到对应图号（疑漏件；"
                  f"若为整台汇总行/分布于多页，可忽略）")
            n_warn += 1
            _st["missing"] += 1
    _st["total_warn"] = n_warn
    if n_warn:
        print(f"[BOM核对] 共 {n_warn} 处与明细表原文不一致（仅告警，数据未改动；"
              f"请在 BOM 确认页人工复核）")
    else:
        print(f"[BOM核对] 识别结果与明细表原文一致（{len(table)} 行 · 图号/数量/材料全部对上）")
    return _st


# ★ 2026-11-16（P2-2）：调优常量收口到 config/vlm_profiles.json（语义键）。
#   优先级 环境变量 > profile > 代码默认值；profile 由 CAD_BOM_VLM_PROFILE 选择。
#   放在文件末尾执行：此前所有常量（含 _FACTS_ONLY_MAX_PAGES）都已定义完毕，
#   函数在调用时读到的一定是最终生效值。
try:
    from common.vlm_profile import apply_vlm_profile as _apply_vlm_profile
    _APPLIED_PROFILE = _apply_vlm_profile(globals())
    if _APPLIED_PROFILE:
        print("[VLM] 已应用 profile 覆盖：%s"
              % ", ".join("%s=%s" % (k, v) for k, v in _APPLIED_PROFILE.items()))
except Exception:      # noqa: BLE001
    # silent-by-design: profile 只是调优开关，配置坏掉不能让解析起不来（退回代码默认值）
    _APPLIED_PROFILE = {}


__all__ = [
    "_VLM_CACHE", "_VLM_IMG_CACHE", "_VLM_PART_CACHE", "_VLM_ONLINE_CACHE",
    "check_vlm_online", "_get_vlm_chat", "_vlm_timeout_for", "_vlm_cache_key",
    "_image_to_dataurl", "_call_vlm_once", "_call_vlm",
    "_call_vlm_multi", "_extract_json", "_rescue_json_array", "_as_result_list",
    "vlm_parse_part", "vlm_parse_page", "vlm_parse_drawing_image", "vlm_parse_pages",
    "_normalize_vlm_part", "vlm_err_hint", "build_vlm_client",
    "vlm_probe_client", "vlm_list_models", "vlm_chat_fail_detail", "vlm_probe_cfg",
    "_extract_page_facts", "_extract_bom_table", "_audit_vlm_vs_bom",
    "_page_dim_facts", "_page_engineering", "_expand_skipped_results",
    "_extract_dim_spec_strings",
    # 2026-11-16（P0-1/P0-2/P1-1）：缓存控制 + 审计旁路 + per-call trace
    "_VLM_CACHE_MAX", "_VLM_CACHE_ORDER", "_cache_get", "_cache_put",
    "_vlm_cache_fingerprint", "pop_last_audit", "pop_vlm_trace",
]

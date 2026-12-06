# -*- coding: utf-8 -*-
"""biz_airead_sched —— AI读图调度算法（2026-10-18 深夜 · 治「AI读图一直卡住」）。

背景（用户实跑 A项目图纸-V5.dwg）：cad 模式日志每 20s 一条心跳、单组 200s+，
14 分钟等到用户取消（更早的 V2 连跑 77 分钟）。旧调度是**固定规则**：
固定 1600px 降采样 / 固定 2 并发 / 固定 600s 超时 / 超时后原样重发 3 次
（600s×3 = 30 分钟白等）/ 逐帧兜底组在多产品图纸里被重复提交 N 次。
本模块把调度改成**反馈控制**，全部确定性算法、零模型成本、可单测：

  ① 像素预算拆批 split_by_budget：VLM 视觉 token ∝ 像素面积，单次调用的总像素
     超预算就把该产品组的图框切成多个 chunk（并发跑，_apply_gap_fix 只补空 →
     拆批结果天然并集合并）；单帧是原子单元，再超也独占一批。
  ② LPT 提交序 task_cost / lpt_key：按「像素 + 候选件数」估算成本降序提交
     （经典 list scheduling，墙钟 ≈ 最慢批，消尾延迟）。
  ③ AIMD 自适应并发 Aimd：成功加法增大（每满一窗口 +1）、超时/网络错误乘性
     减半 —— 自动探端点甜点（云端 6+ 稳赚，本地端点自保回 1），不用猜。
  ④ 自适应超时 EwmaTimeout：EWMA 实测延迟 ×k 动态定单次超时（[lo, hi] 夹逼）；
     超时不再原样重发，由调用方拆批/降档重试（见 biz_bom_pipeline._ai_read_frames）。
  ⑤ 跨轮次结果缓存 cache_key/get/put：prompt 全文 + 帧(路径/大小/mtime) + 档位
     全键命中 → 零调用复用上次结果（用户反复迭代同一张图时二轮起秒完成）。
     键里含 CACHE_VER：提示词/口径一改，全局自动失效，不会喂旧结果。
  ⑥ 档位阶梯 next_tier：自 2026-10-19 起收敛为仅原图一档(0) —— 降采样/传输版已停用，
    TIER_LADDER=(0,)，单帧超时由调用方拆批/降分辨率重试，不再逐级降像素档。

线程安全：Aimd/EwmaTimeout 由主线程单点读写；cache_put 有模块锁；
img_pixels 只在主线程规划期调用。纯函数部分无共享状态。
"""

import hashlib
import json
import os
import threading
import time

# 缓存口径版本：提示词结构 / 回填语义一变就 bump，旧缓存整体失效（绝不喂旧结果）
CACHE_VER = "airead-2026-10-18.2"

# 读不到图片尺寸时的保守估计（≈1 张 4000×3000 图框），保证拆批仍然发生
FALLBACK_PIXELS = 12_000_000

# 档位阶梯：0 = 原图直传（用户口径：不用降样直接给 AI）
# ★ 2026-10-19 变更：仅保留 0 一档 —— 降采样传输版 (.ai{N}.jpg) 已停用，
#   不再降档到 1600/1200（用户要求中间图彻底不再产生，全局改为原图直传）。
TIER_LADDER = (0,)

# 缓存子目录名：根目录读配置（common/app_config.py → storage.cache_dir，默认 .cache），
# 这里只管末级子目录「AI读图」，避免「.cache/.cache/AI读图」双层拼接。
_CACHE_SUBDIR = "AI读图"
_CACHE_MAX_FILES = 300
_cache_lock = threading.Lock()
_px_mem = {}          # (abspath, size, mtime) -> (w, h) 进程内尺寸缓存


# ---------------------------------------------------------------- ① 像素预算拆批
def img_pixels(path):
    """图片像素尺寸 (w, h)——只读文件头不解码全图（PIL open 即停），带进程内缓存。

    读不出（损坏/非图片/无 PIL）→ (0, 0)，由调用方按 FALLBACK_PIXELS 保守处理。
    """
    try:
        _ap = os.path.abspath(str(path))
        _st = os.stat(_ap)
        _key = (_ap, _st.st_size, _st.st_mtime_ns)
    except OSError:
        return (0, 0)
    if _key in _px_mem:
        return _px_mem[_key]
    _wh = (0, 0)
    try:
        from PIL import Image
        with Image.open(_ap) as _im:
            _wh = (int(_im.size[0]), int(_im.size[1]))
    except Exception:                                        # noqa: BLE001
        _wh = (0, 0)
    _px_mem[_key] = _wh
    return _wh


def pixels_of(path):
    """该图的像素面积；读不出按 FALLBACK_PIXELS 计（保守：宁可拆批）。"""
    _w, _h = img_pixels(path)
    return _w * _h if (_w and _h) else FALLBACK_PIXELS


def split_by_budget(idxs, px, budget):
    """把一组帧号按「单次调用像素预算」切成连续 chunk 列表。

    idxs：帧号列表（保持阅读序）；px：{帧号: 像素面积}；budget：总像素上限（0=不拆）。
    单帧超预算也独占一个 chunk（帧是理解原子单元，不对单帧再降分辨率——
    真要降档由 next_tier 在上层超时反馈里做）。返回 [[帧号...], ...]，至少一批。
    """
    _idxs = list(idxs or [])
    if not _idxs:
        return []
    if not budget or int(budget) <= 0:
        return [_idxs]
    _budget = int(budget)
    _chunks, _cur, _cur_px = [], [], 0
    for _i in _idxs:
        _p = int(px.get(_i, 0) or 0)
        if _cur and _cur_px + _p > _budget:
            _chunks.append(_cur)
            _cur, _cur_px = [], 0
        _cur.append(_i)
        _cur_px += _p
    if _cur:
        _chunks.append(_cur)
    return _chunks


# ---------------------------------------------------------------- ② LPT 提交序
def task_cost(px_sum, n_items):
    """批成本估算（用于 LPT 降序提交）：像素面积 + 候选件数权重。

    权重口径：1Mpx ≈ 1 个成本单位；1 个候选件 ≈ 0.35（输出压力：件数驱动生成长度，
    而生成长度才是慢端点的主成本）。只影响提交顺序，不影响结果正确性。
    """
    return (float(px_sum or 0) / 1e6) + 0.35 * max(0, int(n_items or 0))


def lpt_key(task):
    """动态 LPT 排序键：重试子任务(prio=1)最优先 → 成本降序 → seq 升序（稳定）。"""
    return (-int(task.get("prio") or 0), -float(task.get("cost") or 0.0),
            int(task.get("seq") or 0))


# ---------------------------------------------------------------- ③ AIMD 自适应并发
class Aimd(object):
    """加法增大 / 乘性减小并发控制器（TCP 拥塞控制同款思路）。

    on_success：连续成功数 +1，满「当前上限」个就 +1（加法增大，峰值记 self.peak）；
    on_fail：上限减半、清连续计数（超时/限流/网络错误都算fail，4xx 能力性拒绝不算——
    那种由调用方走早退，不该压并发）。
    enabled=False 时冻结在初始值（read_workers=1 的自保开关语义）。
    只由主线程读写，无锁。
    """

    def __init__(self, init=2, hi=6, lo=1, enabled=True):
        self.lo = max(1, int(lo))
        self.hi = max(self.lo, int(hi))
        self._limit = max(self.lo, min(self.hi, int(init or 1)))
        self.enabled = bool(enabled)
        self._streak = 0
        self.peak = self._limit
        self.fails = 0

    @property
    def limit(self):
        return self._limit

    def on_success(self):
        if not self.enabled:
            return
        self._streak += 1
        if self._streak >= self._limit:
            if self._limit < self.hi:
                self._limit += 1
                self.peak = max(self.peak, self._limit)
            self._streak = 0

    def on_fail(self):
        self.fails += 1
        if not self.enabled:
            return
        self._streak = 0
        if self._limit > self.lo:
            self._limit = max(self.lo, self._limit // 2)


# ---------------------------------------------------------------- ④ 自适应超时
class EwmaTimeout(object):
    """EWMA 实测延迟 → 单次超时（治「600s×3 原样重发 = 30 分钟白等」）。

    timeout_for() = clamp(k × EWMA, lo, hi)：端点快就敢用小超时（快速失败 →
    拆批重试，不干等）；端点慢就自动放宽（不误杀慢但健康的调用）。
    只由主线程读写，无锁。
    """

    def __init__(self, init=600, lo=180, hi=600, k=2.2, alpha=0.3):
        self.ewma = float(init or 600)
        self.lo = max(1, int(lo or 1))
        self.hi = max(self.lo, int(hi or self.lo))
        self.k = float(k or 2.0)
        self.alpha = min(1.0, max(0.05, float(alpha or 0.3)))

    def observe(self, seconds):
        """一次成功调用的实测耗时进 EWMA（缓存命中/失败不观测）。"""
        try:
            _s = float(seconds or 0)
        except (TypeError, ValueError):
            return
        if _s > 0:
            self.ewma = (1.0 - self.alpha) * self.ewma + self.alpha * _s

    def timeout_for(self):
        return int(max(self.lo, min(self.hi, self.k * self.ewma)))


# ---------------------------------------------------------------- ⑤ 跨轮次结果缓存
def cache_key(model, base_url, prompt, frames, tier, ver=CACHE_VER):
    """结果缓存键：口径版本 + 模型/端点 + **prompt 全文** + 帧身份 + 喂图档位。

    prompt 全文进键 = 候选件/图框清单/品类规则段任何变化都自动失效（最稳的口径）；
    帧身份 = (路径, 大小, mtime_ns) —— 图纸一改缓存即失效。
    """
    _h = hashlib.sha1()
    _h.update(str(ver).encode("utf-8"))
    _h.update(b"\x00")
    _h.update(str(model or "").encode("utf-8"))
    _h.update(b"\x00")
    _h.update(str(base_url or "").encode("utf-8"))
    _h.update(b"\x00")
    _h.update(str(prompt or "").encode("utf-8"))
    _h.update(b"\x00")
    _h.update(json.dumps([list(map(str, f)) for f in (frames or [])],
                         ensure_ascii=False).encode("utf-8"))
    _h.update(b"\x00")
    _h.update(str(int(tier or 0)).encode("utf-8"))
    return _h.hexdigest()[:24]


def _cache_dir(root):
    """★ 2026-10-20：本地缓存目录已废止（AI 读图结果改为入库 app_cache, ns='ai_read'）。

    保留本函数仅为**诊断/兼容**：返回历史目录路径，供人工查看旧缓存或清理。
    业务代码不再往这里写任何东西。"""
    base = str(root or ".")
    try:
        from common.app_config import load_app_config as _lac
        _cd = str(((_lac().get("storage") or {}).get("cache_dir")) or ".cache").strip()
    except Exception:                                        # noqa: BLE001 —— 配置异常回落原布局
        _cd = ".cache"
    if not _cd:
        _cd = ".cache"
    base = os.path.normpath(_cd) if os.path.isabs(_cd) else os.path.join(base, _cd)
    return os.path.join(base, _CACHE_SUBDIR)


# ---- AI 读图结果缓存：.cache/AI读图/<key>.json → app_cache(ns='ai_read') ----
#   决定「要不要再调一次 VLM」（单次 ~30-60s），丢了就得重付 —— 属业务状态，
#   多机/多人共享时各调各的更浪费。故按用户决策「本地状态一律入库」改为库表。

_CACHE_NS = "ai_read"


def cache_get(root, key):
    """读缓存；不存在/损坏 → None（缓存永远不阻断主流程）。

    ★ 2026-10-20：数据源改为库表 app_cache(ns='ai_read')；root 参数保留仅为
    兼容旧调用签名（不再决定存储位置，隔离靠 cache_key 本身）。"""
    if not key:
        return None
    try:
        from backend.dal.biz_parse_persist import db_cache_get as _impl
        _d = _impl(_CACHE_NS, key)
        return _d if isinstance(_d, dict) else None
    except Exception:                                        # noqa: BLE001
        return None


def cache_put(root, key, data):
    """写缓存（库表 + FIFO GC 到 _CACHE_MAX_FILES 份）。任何异常都静默。"""
    if not isinstance(data, dict) or not key:
        return
    with _cache_lock:
        try:
            from backend.dal.biz_parse_persist import db_cache_put as _impl
            _impl(_CACHE_NS, key, {"ts": time.time(), "data": data},
                  keep_max=_CACHE_MAX_FILES)
        except Exception:                                    # noqa: BLE001
            pass


# ---------------------------------------------------------------- ⑥ 档位阶梯
def next_tier(tier):
    """超时反馈降档：取**下一档**（更低分辨率）；已无更低档 → None（放弃）。

    ★ 2026-10-19：降采样传输版停用后 TIER_LADDER 只剩 (0,)，即恒无更低档。
      旧实现在**未知/已废弃档位**（如 1600）上返回 TIER_LADDER[-1]（=0），等于告诉
      上层「已降档到原图」—— 可实际档位没变：stat['degraded'] 虚高、日志打出
      「自动降档到 0px」这种自相矛盾的话，且同档重试空转一轮白等超时。
      故未知档位一律 None（没有更低档 = 无处可降）。
    """
    try:
        _i = TIER_LADDER.index(int(tier or 0))
    except (ValueError, TypeError):
        return None
    return TIER_LADDER[_i + 1] if _i + 1 < len(TIER_LADDER) else None


# ---------------------------------------------------------------- 结果合并（拆批并集）
def merge_results(datas):
    """同一产品组多个 chunk 的 VLM 返回合并为一个 dict（并集语义）。

    为什么安全：_apply_gap_fix 的回填是「只补空/不覆盖权威值」，拆批各看一部分
    图面，返回叠加不存在互相覆盖的问题；list 段直接拼接，dict 段（requirements）
    逐键并集。顺序 = chunk 完成顺序（调用方按阅读序传）。
    """
    _out = {}
    _pe = []
    for _d in (datas or []):
        if not isinstance(_d, dict):
            continue
        for _k, _v in _d.items():
            if _k == "part_enrich":
                if isinstance(_v, list):
                    _pe.extend(_v)
            elif isinstance(_v, list):
                _out.setdefault(_k, []).extend(_v)
            elif isinstance(_v, dict):
                _base = _out.setdefault(_k, {})
                for _kk, _vv in (_v or {}).items():
                    if isinstance(_vv, list):
                        _base.setdefault(_kk, []).extend(_vv)
                    else:
                        _base.setdefault(_kk, _vv)
            else:
                _out.setdefault(_k, _v)
    if _pe:
        _out["part_enrich"] = _pe
    return _out

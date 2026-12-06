# -*- coding: utf-8 -*-
"""⑤ 通用区 · 落盘配置读写（config_overlay）。

`config_overlay.json` 是**运行时配置的单一事实来源**（与 backend/engine_bom.py 同目录）：
  · `overhead` —— 费用比例（销售/管理/财务/损耗率），计费基数 = (材料费 + 人工费)；
  · `vlm`      —— 视觉模型连接凭证（base_url/model/api_key/api_key_env/enable_thinking），
                  以及多套模型「选中即落盘」的当前生效套。

运行时改动先写回 CONFIG 再落盘，**下次启动自动合并**，避免「配置页填了、重启即丢」。

去重来源（2026-10-15 · B2 通用区去重）
--------------------------------------
  · backend/engine_bom.py  `_load_overhead_overlay` L10405 / `save_overhead` L10422
                       `_load_vlm_overlay`      L10453 / `save_vlm_config` L10473
  · web_gui.py          `_overlay_set_thinking` L1899

调用方保留原函数名/签名做「薄包装」委托，**零行为变更**。所有函数把 CONFIG dict 与
overlay 路径作为**入参**传入，故本模块不持有任何全局状态、可被多处复用。
"""

import json
import os

DEFAULT_FILENAME = "config_overlay.json"

# Web 服务监听端口（单一事实来源；run_server.py / web_api.py 都从这里取，避免两处硬编码漂移）。
# ★ 2026-11-29 用户口径：端口只能是 8011，不再跟随 WEB_PORT 环境变量切换。
WEB_PORT = 8011


def overlay_path(root):
    """overlay 文件路径：root/config_overlay.json（root 由调用方传入，通常为项目根）。"""
    return os.path.join(root or "", DEFAULT_FILENAME)


def read_overlay(path):
    """读 overlay → dict。文件缺失/损坏/非 dict 一律返回 {}（绝不抛）。"""
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
            if isinstance(data, dict):
                return data
    except Exception:                                            # noqa: BLE001
        pass
    return {}


def write_overlay(path, data):
    """原子写 overlay（自动建父目录，中文不转义、2 空格缩进）。

    ★ 2026-11-07 架构审计 G2：原实现 `open(path, "w")` 是**截断式直写** —— 进程在
      json.dump 中途崩溃/断电/磁盘满，会留下半截 JSON。而 `read_overlay()` 对损坏文件
      是「静默返回 {}」（配置问题不拖垮服务的设计），于是 VLM 凭证、费率、AI读图档位
      整组凭空消失，且当前进程内存里还在 → 现象要等下次重启才暴露，极难定位。
      改为「同目录 .tmp 写完整 → os.replace 原子替换」；写失败保留原文件、清掉 .tmp。
    """
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = str(path) + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


# ============ 费用比例 overhead ============
def apply_overhead(cfg, path):
    """启动时把落盘的 overlay['overhead'] 合并进 cfg['overhead']（逐值 float 化）。

    与原实现等价：**文件不存在时不做任何 setdefault**（不凭空创建 overhead 键）。"""
    if not os.path.isfile(path):
        return cfg.get("overhead")
    data = read_overlay(path)
    oh = data.get("overhead", {})
    if isinstance(oh, dict):
        cfg.setdefault("overhead", {})
        for k, v in oh.items():
            try:
                cfg["overhead"][k] = float(v)
            except (TypeError, ValueError):
                pass
    return cfg.get("overhead")


def save_overhead(cfg, path, rates):
    """把费用比例写回 cfg 并落盘 overlay['overhead']，后续 cost_summary 实时生效。

    ★ 2026-11-07 架构审计 G1（P0 静默数据丢失）：原实现写的是
      `write_overlay(path, {"overhead": oh})` —— **整文件覆盖**。按钮
      「保存费用比例」「保存综合损耗率」一按，config_overlay.json 里的
      `vlm`（api_key / base_url / model / enable_thinking）、AI读图调度档位、
      hi3d 配置全被抹掉。当前进程 CONFIG 里还留着旧值，界面短期毫无异常；
      等重启 `_load_vlm_overlay()` 读到空，整本 PDF 的 VLM 解析直接失效。
      `save_vlm()` 本来就是「先读再合并」的正确写法，这里与它对齐：只改
      overhead 一段，其余段原样保留。
    """
    oh = dict(cfg.get("overhead", {}) or {})
    for k in ("waste_rate", "sales", "admin", "finance"):
        if rates and k in rates and rates[k] is not None:
            try:
                oh[k] = float(rates[k])
            except (TypeError, ValueError):
                pass
    cfg["overhead"] = oh
    try:
        data = read_overlay(path)
        if not isinstance(data, dict):
            data = {}
        data["overhead"] = oh
        write_overlay(path, data)
    except Exception as e:                                       # noqa: BLE001
        raise RuntimeError(f"写费用比例配置失败：{e}")
    return oh


# ============ VLM 连接配置 vlm ============
# ★ 2026-10-18：AI读图调度旋钮（business_logic.biz_airead_sched）—— 数值型，
#   键名与 biz_bom_pipeline._ai_read_frames 读取的 cfg 键一一对应。它们必须能落盘，
#   否则用户调好的并发/预算/档位一重启就丢（这正是「配置页填了重启即丢」的老毛病）。
#   img_max_side 的 0 是合法值（原图直传），故按「键存在」而不是「真值」写入。
VLM_SCHED_INT_KEYS = (
    "img_max_side",            # 喂图档位，0=原图直传（用户口径）
    "read_pixel_budget",       # 单次调用像素预算
    "read_workers",            # AIMD 初始并发（1=冻结串行）
    "read_max_workers",        # AIMD 并发上限
    "read_timeout",            # 自适应超时上限
    "read_timeout_floor",      # 自适应超时下限
    "read_hb_every",           # 心跳间隔秒
    "max_imgs_per_call",       # 单次调用最大图框数
    "ai_img_max_pixels",       # 2026-10-26：单图总像素硬上限（0=不设限）
    "ai_timeout_main",         # 2026-10-26：语义层第①轮超时秒
    "ai_timeout_degrade",      # 2026-10-26：语义层降级轮超时秒
)
VLM_SCHED_FLAG_KEYS = (        # "1"/"0" 开关（与 _cfg_int 之外的 falsy 判定一致）
    "read_cache",
    "read_auto_degrade",
    "dispatch_skills",
    "use_llm_friendly",        # 2026-10-26：语义层 LLM 友好载荷（token 压缩）
)


def apply_vlm(cfg, path):
    """启动时把落盘 overlay['vlm'] 合并进 cfg['vlm']（字符串字段非空才写；
    enable_thinking 单独按 bool 读，避免 str 判断把 False 漏掉 → 「关思考」重启失效）；
    ★ 2026-10-18 调度旋钮按「键存在」写入（0 也要写：img_max_side=0 是原图直传）。"""
    if not os.path.isfile(path):
        return cfg.get("vlm")
    data = read_overlay(path)
    v = data.get("vlm", {})
    if isinstance(v, dict):
        c = cfg.setdefault("vlm", {})
        for k in ("api_key", "base_url", "model", "api_key_env"):
            val = v.get(k)
            if isinstance(val, str) and val.strip():
                c[k] = val.strip()
        # bool 字段单独读：str 判断会把 False 漏掉，导致「关思考」重启后失效
        if "enable_thinking" in v:
            c["enable_thinking"] = bool(v.get("enable_thinking"))
        # 调度旋钮：键存在即生效（含 0 / False 这类 falsy 合法值）
        for k in VLM_SCHED_INT_KEYS:
            if k in v and v[k] is not None and v[k] != "":
                c[k] = v[k]
        for k in VLM_SCHED_FLAG_KEYS:
            if k in v and v[k] is not None:
                c[k] = v[k]
    return cfg.get("vlm")


def save_vlm(cfg, path, base_url=None, model=None, api_key=None, enable_thinking=None):
    """把 VLM 连接配置写回 cfg 并落盘 overlay['vlm']（保留已有 overhead，不清掉）。

    只覆盖显式传入且非空的字段；enable_thinking 单独处理（False 是有效值，不能按「非空才写」）。
    返回当前生效的 vlm 配置。"""
    c = cfg.setdefault("vlm", {})
    for k, v in (("base_url", base_url), ("model", model), ("api_key", api_key)):
        if isinstance(v, str) and v.strip():
            c[k] = v.strip()
    if enable_thinking is not None:
        c["enable_thinking"] = bool(enable_thinking)
    try:
        data = read_overlay(path)
        ov = data.get("vlm") or {}
        if not isinstance(ov, dict):
            ov = {}
        for k in ("base_url", "model", "api_key"):
            if c.get(k):
                ov[k] = c[k]
        if "enable_thinking" in c:          # bool：显式落盘，重启后保持
            ov["enable_thinking"] = bool(c["enable_thinking"])
        # ★ 2026-10-18：调度旋钮一并落盘（键存在即写，保住 0 = 原图直传这个合法值）
        for k in VLM_SCHED_INT_KEYS + VLM_SCHED_FLAG_KEYS:
            if k in c and c[k] is not None and c[k] != "":
                ov[k] = c[k]
        data["vlm"] = ov
        write_overlay(path, data)
    except Exception as e:                                       # noqa: BLE001
        raise RuntimeError(f"写 VLM 配置失败：{e}")
    return c


def set_vlm_thinking(path, on):
    """只落盘「思考模式」开关（不动 base_url/model/api_key）；失败静默（与界面原实现一致）。"""
    try:
        data = read_overlay(path)
        ov = data.get("vlm") or {}
        if not isinstance(ov, dict):
            ov = {}
        ov["enable_thinking"] = bool(on)
        data["vlm"] = ov
        write_overlay(path, data)
    except Exception:                                            # noqa: BLE001
        pass

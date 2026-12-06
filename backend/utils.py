# -*- coding: utf-8 -*-
"""工具函数：VLM客户端、数据缺口补全、日志路径等。

从 web_api.py 提取出来。
"""
import os
import importlib

from backend.task_manager import _log as task_log, current_filename


def build_vlm_client(m):
    """构建 VLM 客户端。"""
    _z = importlib.import_module("business_logic.biz_vlm_parse")
    _z.m = m
    return _z.build_vlm_client()


def provision_gaps_after_parse(m, key):
    """解析落库后，自动把该图纸的数据缺口补进本地基础数据。

    只维护本地主数据，不调用 ERP GetAutoCodeValue，也不分配 ERP 编号。
    """
    try:
        rec = m.db_load_parse(key) or {}
        parts = rec.get("parts") or []
        rep = m.provision_drawing_gaps(parts, owner_code=key, owner_type="drawing", derive_first=True)
        n_m = int(rep.get("materials", 0) or 0)
        n_u = int(rep.get("units", 0) or 0)
        n_p = int(rep.get("processes", 0) or 0)
        if (n_m or n_u or n_p):
            task_log(f"🩹 数据缺口已自动补入基础数据：物料 {n_m} · 换算 {n_u} · 工序 {n_p}"
                     f"（已标红，请到「基础数据」补全单价 / 工时 / 换算系数）")
        else:
            task_log("✔ 未发现新的数据缺口（基础数据已覆盖该图纸）")
        return rep
    except Exception as e:
        # ★ 2026-11-13：只打一行日志时，真正的门面漏项（如 provision_drawing_gaps
        #   未 re-export）会被当成"小事"长期潜伏。完整 traceback 落到
        #   logs/provision_gaps_traceback.log（与解析崩溃的 evidence 同一目录）。
        import traceback
        task_log(f"⚠️ 自动补数据缺口失败：{type(e).__name__}: {e}")
        try:
            from common import parse_log as _pl
            if not _pl.write_traceback(
                    current_filename(), traceback.format_exc(),
                    "provision_gaps_traceback"):
                with open(tb_log_path("provision_gaps_traceback"), "w",
                          encoding="utf-8") as _f:
                    _f.write(traceback.format_exc())
        except Exception:                                    # noqa: BLE001
            pass
        return None


def tb_log_path(name="parse_traceback", here="."):
    """traceback / 打点日志路径。"""
    try:
        from common.app_config import log_path as _lp
        return _lp(name)
    except Exception:
        return os.path.join(here, "logs", "%s.log" % name)

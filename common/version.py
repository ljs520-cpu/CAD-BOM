# -*- coding: utf-8 -*-
"""应用版本号单一来源。

版本以仓库根的 VERSION 文件为准（人类可编辑，也是增量包脚本的基线依据）。
本模块在 common 包内，供 backend/web_api.py 等任意位置导入，读不到 VERSION 时
回退到占位值，绝不抛异常（读文件失败不应阻断服务启动）。
"""
import os

# <root>/common/version.py -> <root>/VERSION
_VERSION_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "VERSION"
)

APP_VERSION = "unknown"
BASELINE = ""
RELEASE_DATE = ""

try:
    with open(_VERSION_PATH, "r", encoding="utf-8") as _f:
        for _line in _f:
            _line = _line.strip()
            if not _line or _line.startswith("#"):
                continue
            if "=" not in _line:
                continue
            _k, _v = _line.split("=", 1)
            _k = _k.strip()
            _v = _v.strip()
            if _k == "WELCOMESCREEN_VERSION":
                APP_VERSION = _v
            elif _k == "BASELINE_TAG":
                BASELINE = _v
            elif _k == "RELEASE_DATE":
                RELEASE_DATE = _v
except FileNotFoundError:
    pass
except Exception:
    # 任何异常都不应影响启动
    pass


def banner() -> str:
    """一行可读的版本横幅，用于启动日志。"""
    return "WelcomeScreen %s (baseline %s, released %s)" % (
        APP_VERSION, BASELINE or "-", RELEASE_DATE or "-",
    )


def as_dict() -> dict:
    """结构化版本信息，供 /api/app-config 返回。"""
    return {
        "app_version": APP_VERSION,
        "baseline": BASELINE,
        "release_date": RELEASE_DATE,
    }

# -*- coding: utf-8 -*-
"""项目路径常量（2026-11-13 P1 T1.3 依赖下沉第一步）。

为什么要抽出来：`backend/web_api.py` 里 `WEB_DIR`/`UPLOAD_DIR` 被路由实现直接读，
而 router 模块又不能 `import web_api`（会循环导入）。常量下沉到 common 后，
router 可以自己算路径，实现函数才能跟着搬出 web_api —— 否则「搬路由」只能搬声明，
函数体仍留在 9500 行的主文件里，等于没瘦身。

This module exposes path helpers and compatibility snapshots;
runtime-configured paths must be obtained from common.app_config getters.
  HERE = 项目根（backend/ 的上一级），WEB_DIR = <根>/web。
"""
import os

#: 项目根（common/ 的上一级）
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: 前端静态资源目录（index.html / sofor-logo.png / user-icon.svg 都在这里）
WEB_DIR = os.path.join(ROOT, "web")

#: 上传原始图纸持久目录。取值走配置口径（storage.upload_dir > 环境变量
#   CAD_BOM_UPLOAD_DIR > result_root/uploads），见 common.app_config.upload_dir。
#   旧版写死系统 Temp，会被临时文件清理清空，2026-11-13 收口到配置。
# Snapshot note: UPLOAD_DIR is evaluated at import; new code must call upload_dir().
from common.app_config import upload_dir as _upload_dir

UPLOAD_DIR = _upload_dir()

#: 运行日志目录
LOGS_DIR = os.path.join(ROOT, "logs")

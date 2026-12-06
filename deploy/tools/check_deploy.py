# -*- coding: utf-8 -*-
"""部署自检脚本 —— 部署完成后在服务器上跑一遍，确认环境就绪。

检查项（全部有明确 PASS / FAIL / WARN，不做模糊判断）：
  A. Python 版本与解释器
  B. 必需第三方包可 import（含版本）
  C. 配置文件存在性与关键字段（含密钥脱敏显示）
  D. 数据库连通性
  E. 数据库表齐全度（对照 deploy/sql/01_create_tables.sql 声明的表）
  F. 主数据种子是否已灌入（抽查 material_master 行数）
  G. LibreDWG（DWG→DXF 转换器）可用性
  H. 存储目录可写性（result_root / cache_dir / logs）
  I. 服务端口占用情况

退出码：0 = 全部关键项通过；1 = 有 FAIL。

用法：
    python deploy/tools/check_deploy.py
    python deploy/tools/check_deploy.py --skip-db     # 离线环境检查
    python deploy/tools/check_deploy.py --json out.json
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import socket
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

OK, FAIL, WARN, SKIP = "PASS", "FAIL", "WARN", "SKIP"
results: list[tuple[str, str, str, str]] = []   # (分组, 状态, 项, 详情)


def rec(group: str, status: str, item: str, detail: str = "") -> None:
    results.append((group, status, item, detail))
    icon = {OK: "✓", FAIL: "✗", WARN: "!", SKIP: "-"}.get(status, "?")
    print("  %s %-46s %s" % (icon, item, detail))


# ───────────────────────── A. Python ─────────────────────────
def check_python() -> None:
    print("\n[A] Python 运行环境")
    v = sys.version_info
    rec("A", OK if v >= (3, 10) else FAIL, "Python 版本",
        "%d.%d.%d（要求 >= 3.10，推荐 3.13）" % (v.major, v.minor, v.micro))
    rec("A", OK, "解释器路径", sys.executable)


# ───────────────────────── B. 依赖 ─────────────────────────
REQUIRED_PKGS = [
    ("fastapi", "fastapi"), ("uvicorn", "uvicorn"), ("pydantic", "pydantic"),
    ("python_multipart", "python-multipart"),
    ("sqlalchemy", "sqlalchemy"), ("pyodbc", "pyodbc"),
    ("ezdxf", "ezdxf"), ("shapely", "shapely"), ("numpy", "numpy"),
    ("PIL", "pillow"), ("fitz", "pymupdf"), ("cv2", "opencv-python"),
    ("openpyxl", "openpyxl"), ("openai", "openai"),
    ("matplotlib", "matplotlib"), ("fontTools", "fonttools"),
]


def check_pkgs() -> None:
    print("\n[B] 必需第三方依赖")
    import importlib.metadata as md
    missing = []
    for mod, dist in REQUIRED_PKGS:
        try:
            importlib.import_module(mod)
        except Exception as e:                       # noqa: BLE001
            rec("B", FAIL, "import %s" % mod, "失败：%s" % str(e)[:80])
            missing.append(dist)
            continue
        try:
            ver = md.version(dist)
        except Exception:
            ver = "?"
        rec("B", OK, "import %s" % mod, ver)
    if missing:
        rec("B", FAIL, "缺失汇总", " ".join(missing))


# ───────────────────────── C. 配置 ─────────────────────────
def check_config() -> None:
    print("\n[C] 配置文件")
    legacy = os.path.join(ROOT, "config_app.json")
    dom = [os.path.join(ROOT, f) for f in
           ("config_db.json", "config_storage.json", "config_erp.json")]
    ov = os.path.join(ROOT, "config_overlay.json")
    for p, label in ((dom[0], "config_db.json（数据库）"),
                     (dom[1], "config_storage.json（目录）"),
                     (dom[2], "config_erp.json（ERP）"),
                     (ov, "config_overlay.json（运行级）")):
        if os.path.isfile(p):
            rec("C", OK, label, "存在")
        elif os.path.isfile(legacy):
            rec("C", OK, label, "沿用旧 config_app.json（兼容回退）")
        else:
            rec("C", FAIL, label, "缺失 → 从 deploy/config/*.example.json 复制")

    try:
        from common.app_config import describe
        d = describe()
        rec("C", OK, "配置自描述", "db=%s" % (d.get("db") or {}).get("server"))
        for k, v in (d.get("storage") or {}).items():
            rec("C", OK, "storage.%s" % k, str(v))
        rec("C", OK, "logs_dir", d.get("logs_dir") or "")
    except Exception as e:                          # noqa: BLE001
        rec("C", FAIL, "配置加载", str(e)[:100])

    # VLM 配置（密钥脱敏）
    try:
        from common.config_overlay import read_overlay
        v = (read_overlay(ov) or {}).get("vlm") or {}
        rec("C", OK if v.get("base_url") else WARN, "VLM base_url", v.get("base_url") or "未配置")
        rec("C", OK if v.get("model") else WARN, "VLM model", v.get("model") or "未配置")
        key = v.get("api_key") or ""
        env_name = v.get("api_key_env") or ""
        env_val = os.environ.get(env_name, "") if env_name else ""
        if key:
            rec("C", OK, "VLM api_key", "已配置（%s****，来源 config_overlay.json）" % key[:4])
        elif env_val:
            rec("C", OK, "VLM api_key", "来自环境变量 %s（%s****）" % (env_name, env_val[:4]))
        else:
            rec("C", WARN, "VLM api_key",
                "未配置 → AI 读图/语义解析不可用（设 %s 环境变量或写 api_key）" % (env_name or "api_key"))
    except Exception as e:                          # noqa: BLE001
        rec("C", WARN, "VLM 配置", str(e)[:100])


# ───────────────────────── D/E/F. 数据库 ─────────────────────────
def expected_tables() -> list[str]:
    f = os.path.join(ROOT, "deploy", "sql", "01_create_tables.sql")
    if not os.path.isfile(f):
        return []
    import re
    return sorted(set(re.findall(r"CREATE TABLE dbo\.(\w+)", open(f, encoding="utf-8").read())))


def check_db(skip: bool) -> None:
    print("\n[D] 数据库连通性")
    if skip:
        rec("D", SKIP, "数据库检查", "--skip-db")
        return
    try:
        from common.db_common import engine
        from sqlalchemy import inspect, text
        eng = engine()
        with eng.connect() as c:
            name = c.execute(text("SELECT DB_NAME()")).scalar()
            ver = c.execute(text("SELECT @@VERSION")).scalar()
        rec("D", OK, "连接成功", "库=%s / %s" % (name, str(ver).splitlines()[0][:60]))

        print("\n[E] 表齐全度")
        exp = expected_tables()
        have = set(inspect(eng).get_table_names())
        missing = [t for t in exp if t not in have]
        if missing:
            rec("E", FAIL, "缺表", "%d 张缺失：%s" % (len(missing), ", ".join(missing)))
            rec("E", FAIL, "修复方式", "执行 deploy/sql/01_create_tables.sql（幂等，可重复跑）")
        else:
            rec("E", OK, "表齐全", "%d/%d 张齐全" % (len(have), len(exp)))

        print("\n[F] 主数据种子")
        # 基线来自生产库实测（2026-10-17），低于基线说明种子没灌全
        baseline = {
            "material_master": 260, "unit_conversion": 62, "routing_master": 12,
            "routing_detail": 73, "material_density": 24, "unit_alias": 21,
        }
        try:
            with eng.connect() as c:
                for t, base in baseline.items():
                    n = c.execute(text("SELECT COUNT(*) FROM %s" % t)).scalar() or 0
                    if n == 0:
                        st, note = FAIL, "空表"
                    elif n < base * 0.8:
                        st, note = WARN, "低于基线 %d 行（可能没灌全）" % base
                    else:
                        st, note = OK, ""
                    rec("F", st, "%s 行数" % t, "%d%s" % (n, (" · " + note) if note else ""))
            rec("F", OK if True else FAIL, "修复方式", "执行 python -m common.db_seed（幂等，可重复跑）")
        except Exception as e:                      # noqa: BLE001
            rec("F", FAIL, "主数据种子", str(e)[:100])
    except Exception as e:                          # noqa: BLE001
        rec("D", FAIL, "数据库连接", "%s: %s" % (type(e).__name__, str(e)[:120]))


# ───────────────────────── G. LibreDWG ─────────────────────────
def check_libredwg() -> None:
    print("\n[G] LibreDWG（DWG→DXF 转换器）")
    try:
        from backend.cad_dxf import find_libredwg
        name, path = find_libredwg()
        if path and os.path.isfile(path):
            rec("G", OK, "转换器可用", "%s → %s" % (name, path))
        else:
            rec("G", FAIL, "转换器缺失", "未找到 dwg2dxf/dwgread → DWG 无法解析")
            rec("G", FAIL, "修复方式", "把 libredwg-0.14.8599-win64/ 整个目录放到项目根，或装到 PATH")
    except Exception as e:                          # noqa: BLE001
        rec("G", WARN, "检测异常", str(e)[:100])


# ───────────────────────── H. 存储 ─────────────────────────
def check_storage() -> None:
    print("\n[H] 存储目录可写性")
    try:
        from common.app_config import describe, result_root, cache_dir, logs_dir
        d = describe()
        checks = [("result_root", result_root()), ("cache_dir", cache_dir()), ("logs_dir", logs_dir())]
        for name, p in checks:
            if not p:
                rec("H", WARN, name, "未配置")
                continue
            if not os.path.isdir(p):
                # 缓存/日志目录首次运行会自动创建；能建出来就不算阻塞项
                try:
                    os.makedirs(p, exist_ok=True)
                    rec("H", OK, name, "%s（已自动创建）" % p)
                except Exception as e:              # noqa: BLE001
                    rec("H", FAIL, name, "%s 不存在且无法创建：%s" % (p, str(e)[:60]))
                continue
            probe = os.path.join(p, "._write_probe")
            try:
                with open(probe, "w", encoding="utf-8") as f:
                    f.write("ok")
                os.remove(probe)
                rec("H", OK, name, "%s（可写）" % p)
            except Exception as e:                  # noqa: BLE001
                rec("H", FAIL, name, "%s 不可写：%s" % (p, str(e)[:60]))
    except Exception as e:                          # noqa: BLE001
        rec("H", FAIL, "存储配置", str(e)[:100])


# ───────────────────────── I. 端口 ─────────────────────────
def check_port() -> None:
    print("\n[I] 服务端口")
    try:
        from common.config_overlay import WEB_PORT
    except Exception:
        WEB_PORT = 8011
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(1.5)
    try:
        r = s.connect_ex(("127.0.0.1", WEB_PORT))
        if r == 0:
            rec("I", OK, "端口 %d" % WEB_PORT, "已被监听（服务在跑）")
        else:
            rec("I", OK, "端口 %d" % WEB_PORT, "空闲（可启动服务）")
    finally:
        s.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-db", action="store_true", help="跳过数据库检查")
    ap.add_argument("--json", default=None, help="结果另存 JSON")
    a = ap.parse_args()

    print("=" * 78)
    print("CAD->BOM 部署自检   项目根: %s" % ROOT)
    print("=" * 78)

    check_python()
    check_pkgs()
    check_config()
    check_db(a.skip_db)
    check_libredwg()
    check_storage()
    check_port()

    fails = [r for r in results if r[1] == FAIL]
    warns = [r for r in results if r[1] == WARN]
    print("\n" + "=" * 78)
    print("汇总: %d 项检查 · PASS %d · WARN %d · FAIL %d · SKIP %d"
          % (len(results),
             len([r for r in results if r[1] == OK]),
             len(warns), len(fails),
             len([r for r in results if r[1] == SKIP])))
    if fails:
        print("\n❌ 存在必须修复项：")
        for r in fails:
            print("   · [%s] %s —— %s" % (r[0], r[2], r[3]))
    elif warns:
        print("\n⚠️  有可选项待确认（不阻塞启动）：")
        for r in warns:
            print("   · [%s] %s —— %s" % (r[0], r[2], r[3]))
    else:
        print("\n✅ 全部通过，可以启动服务。")
    print("=" * 78)

    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump([{"group": r[0], "status": r[1], "item": r[2], "detail": r[3]}
                       for r in results], f, ensure_ascii=False, indent=2)
        print("结果已写 %s" % a.json)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())

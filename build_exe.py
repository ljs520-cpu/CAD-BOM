# -*- coding: utf-8 -*-
r"""
build_exe.py —— 全量 exe 打包兼容入口（2026-11-30 收敛）

早期这个脚本单独维护过一份 `CAD2BOM` 的 --add-data / --hidden-import 清单，
与 `deploy/exe/build_exe.spec` 分叉后漏掉了 backend/common/frontend 源码、
templates、config、libredwg、OpenCADStudio、Redis、CadQuery/OCP、VTK 等，
打出来的包会在现场静默降级或直接 import 失败。

现在只保留一个入口：统一调用 `deploy/exe/build_exe.spec`，不再维护第二份清单。
产物仍是单目录 `dist/CAD_BOM_Server/CAD_BOM_Server.exe`；启动脚本和部署说明
随包发布。

用法：
    .venv\Scripts\python.exe build_exe.py
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent.resolve()
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
SPEC = ROOT / "deploy" / "exe" / "build_exe.spec"
DIST_DIR = ROOT / "dist"
WORK_DIR = ROOT / "_scratch" / "build_exe_root"


def _selfcheck(dist_dir: Path) -> list:
    """打包产物自检：**exe 里冻的后端** 与 **随包的 web** 必须是同一代。

    2026-12-04 实测事故：现场更新包后第③步没有 BOR 页签，而 dist 里的
    business_logic/*.py 是新的 —— 因为 exe 是前一次构建冻结的，改完源码只
    拷贝 .py 不会进 exe。判据不能用「grep exe 里的字符串」：PyInstaller 的
    PKG 是压缩的，明文 token 本来就搜不到（实测新 exe 也搜不到 bor_structure）。
    可靠判据只有两条：exe 的 mtime 必须晚于随包 .py，web 必须是带 BOR 页签的那版。
    """
    app = dist_dir / "CAD_BOM_Server"
    exe = app / "CAD_BOM_Server.exe"
    html = app / "web" / "workbench.html"
    problems = []
    if not exe.is_file():
        return ["exe 缺失：%s" % exe]
    exe_ts = exe.stat().st_mtime
    # 比的是**仓库源码**，不是 dist 里的 .py 副本：PyInstaller 的 COLLECT 阶段在
    # 打完 exe 之后才拷 datas，副本必然比 exe 晚几秒，拿它比会 100% 误报。
    for rel in ("backend/web_api.py", "business_logic/biz_erp_push.py"):
        src = ROOT / rel
        if src.is_file() and src.stat().st_mtime > exe_ts + 1:
            problems.append(
                "exe 比源码 %s 旧 %d 秒 —— 后端代码没冻进 exe（改完源码要重打，不能只拷 .py）"
                % (rel, int(src.stat().st_mtime - exe_ts)))
    if not html.is_file():
        problems.append("web/workbench.html 缺失")
    else:
        text = html.read_text(encoding="utf-8", errors="ignore")
        if "data-bom-view" not in text:
            problems.append("web/workbench.html 没有 BOM/BOR 页签 —— 前端是旧文件")
    return problems


def main():
    if not VENV_PY.is_file():
        print(f"❌ 找不到 Python: {VENV_PY}")
        return 1
    if not SPEC.is_file():
        print(f"❌ 找不到 spec: {SPEC}")
        return 1

    cmd = [
        str(VENV_PY), "-m", "PyInstaller", str(SPEC),
        "--noconfirm",
        "--workpath", str(WORK_DIR),
        "--distpath", str(DIST_DIR),
    ]
    print("🚀 使用唯一打包清单:", SPEC)
    print("   " + " ".join(cmd))
    result = subprocess.run(cmd, cwd=str(ROOT))
    if result.returncode != 0:
        print("❌ 打包失败")
        return result.returncode

    exe = DIST_DIR / "CAD_BOM_Server" / "CAD_BOM_Server.exe"
    problems = _selfcheck(DIST_DIR)
    if problems:
        print("❌ 打包产物自检不通过：")
        for p in problems:
            print("   · " + p)
        return 3
    print("✅ 打包完成：%s（自检通过：exe 内含 BOR 后端，web 含 BOM/BOR 页签）" % exe)
    return 0


if __name__ == "__main__":
    sys.exit(main())

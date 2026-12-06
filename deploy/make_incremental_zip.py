# -*- coding: utf-8 -*-
"""打「exe 模式增量包」：新 exe + 全套随包源码，解压即覆盖服务器安装目录。

和 deploy/pack_incremental.py 的分工（两种服务器，别拿错包）：
  · pack_incremental.py      服务器装了 Python、跑盘上 .py  → 只发变更的 .py；
  · make_incremental_zip.py  服务器是 PyInstaller 单目录 exe（本脚本）。
    build_exe.spec 里对 backend/business_logic/common/frontend/docs 做了
    collect_submodules → **这些 .py 全冻进了 exe**，普通 import 命中的是冻结副本，
    盘上那份只在 spec_from_file_location 按路径加载时才生效。
    ★ 所以只覆盖 .py 不重打 exe = 大部分改动不生效，还可能一半新一半旧。

包里有什么：
  ① CAD_BOM_Server.exe          —— 现打的新 exe（内含本次全部代码改动）
  ② 全套源码：4 个包的 .py + web/ + docs/ + VERSION + CHANGELOG.md
                                 —— 必须和 exe 里的冻结代码同一版本，整批发，不猜差集
  ③ 停止服务.bat / 启动服务.bat  —— 一键停/启（GBK + CRLF）
  ④ 部署说明.txt                —— 正文由 CHANGELOG 当前版本小节自动带入，不手写
  ⑤ INCREMENTAL_MANIFEST.txt

★ 不含：config_app.json / config_overlay.json（服务器的真 api_key 和库配置必须原样留着）、
        __pycache__、skills/（运行期「磁盘权威」，覆盖上去会丢客户在页面上改过的技能）。
★ **本包不是独立可运行的程序**：单目录 exe = 引导器 + 冻在里面的 python 代码，
        CPython 运行时（python313.dll、base_library.zip、VC 运行库）是**目录里另外的文件**。
        头两个和 exe 死死绑定，本脚本会自动随包；但 numpy/opencv 等几十个第三方 .dll
        仍然不全 —— 所以本包只能**覆盖到已经装过完整 exe 的安装目录**。
        实测：把它解到空目录双击 → `[PYI-xxxx:ERROR] Failed to load Python DLL python313.dll`。
        新机器 / 目录被删过 → 用整目录分发（deploy/exe/README_exe.md）。
★ 本次构建**新增**的第三方二进制（例：OCR 的 onnxruntime + rapidocr 模型）要用 --bin 带进包；
        不带也不会崩 —— 新 exe 里 import 失败就走回退分支，功能是「静默降级」，最难查。

用法：
  python deploy/make_incremental_zip.py \
      --exe dist_20261102/CAD_BOM_Server/CAD_BOM_Server.exe \
      --out dist_incremental/xxx.zip \
      [--bin 新构建目录里要带的文件/目录,逗号分隔] [--extra 仓库内额外文件,逗号分隔]
"""
import argparse
import datetime
import hashlib
import os
import shutil
import sys
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 随包的「代码」目录：.py 全量（exe 里冻的就是这批，必须同版本）
SRC_DIRS = ("backend", "business_logic", "common", "frontend")
# 随包的「资源」目录：运行期按磁盘路径读，不受 exe 冻结影响
ASSET_DIRS = ("web", "docs")
# 随包的根文件
ROOT_FILES = ("VERSION", "CHANGELOG.md", "deploy/requirements-deploy.txt")

SKIP_DIR_PARTS = ("__pycache__", ".cache")
SKIP_FILES = ("config_app.json", "config_overlay.json")

BAT_STOP = """@echo off
chcp 936 >nul
REM 停止服务器上的 CAD_BOM_Server.exe（exe 在运行时会锁住 .pyd/.dll，必须先停再覆盖）
taskkill /IM CAD_BOM_Server.exe /F /T >nul 2>nul
timeout /t 2 /nobreak >nul
echo [OK] 已停止 CAD_BOM_Server.exe（若提示未找到，说明本来就没在运行）
exit /b 0
"""

BAT_START = """@echo off
chcp 936 >nul
REM 启动本目录下的 CAD_BOM_Server.exe（cwd 必须是本目录：配置/静态资源/libredwg 都在这层）
cd /d "%~dp0"
start "" CAD_BOM_Server.exe
echo [OK] 已启动，浏览器访问 http://127.0.0.1:8010/
REM 端口可用环境变量覆盖：set WEB_PORT=8011 && CAD_BOM_Server.exe
exit /b 0
"""

README = """CAD_BOM_Server 增量包（exe 模式 · {version} · {stamp}）
========================================

【先决条件 —— 这条不满足就别往下做】
----------------------------------------
  ★★ 本包**不是**一个独立可运行的程序。CAD_BOM_Server.exe 只是引导器 + 冻结的 python 代码，
     真正的运行时（python313.dll 和几百个 .dll/.pyd）在**安装目录里**，靠上一次全量部署带过去。
     实测：把本包解压到一个空目录再双击 exe →
        [PYI-xxxx:ERROR] Failed to load Python DLL '...\\python313.dll'
  · 所以本包只能**覆盖到已有的安装目录**（上面已经有 CAD_BOM_Server.exe 的那个目录）。
  · 新机器 / 目录被删过 → 请用整目录分发（deploy/exe/README_exe.md），别用本包。
  · 覆盖前在安装目录里确认对面那份运行时和本构建同一次 Python（本次为 {pyver}）：
        dir python313.dll
    不一致就别混着用（新 exe + 旧运行时 = 随机崩，比代码报错难查），改走整目录替换。

【部署步骤】务必按顺序，别跳步
----------------------------------------
  1) 先停服务：双击【停止服务.bat】（或 taskkill /IM CAD_BOM_Server.exe /F /T）
     ★ 必须先停！exe 运行中会锁住 .pyd/.dll，直接解压会「覆盖失败」，
       造成新 exe + 旧 .pyd 混版本（上次那个 ImportError 就是这么来的）。
  2) 把本包里的文件解压到**服务器安装目录**（覆盖同名文件）。
     例：D:\\CAD演示\\
     ★ 本包**不含** config_app.json / config_overlay.json —— 你的真 key 和库配置保持原样。
     ★ 服务器上**不需要**装 Python、不需要 pip、不需要重新 build_exe —— exe 自带运行时。
  3) 双击【启动服务.bat】（或直接双击 CAD_BOM_Server.exe）
  4) 验证真的换成新版本了 —— **两条都要看，别只看一条**：
     ① 二进制真的被替换（这条才是「代码换没换」的证据）：
            certutil -hashfile CAD_BOM_Server.exe SHA256
        应等于：{exe_sha}
        （exe 大小约 {exe_mb} MB。对不上 = 解压时 exe 还在运行、文件被锁住没覆盖成功。）
     ② 服务能起、版本号对：浏览器访问 http://127.0.0.1:8010/api/app-config，
        看 version.app_version = {version}
        ⚠ 这个号是**安装目录里 VERSION 文本文件**读出来的，不是 exe 里的代码 ——
          只覆盖 VERSION 也会报新版本，所以它只能证明「文本文件换了」，
          必须配合 ① 才算证据齐。也可看 exe 控制台开头的 [版本] 行。
        首页界面**不显示**版本号，别拿首页当证据。

【本包内容】
----------------------------------------
{exe_line}
  · 代码与资源（共 {n_files} 个文件，明细见 INCREMENTAL_MANIFEST.txt）：
{payload_lines}
{bin_block}
【本次改动说明】
----------------------------------------
{changes}

【上面是写给「装 Python 跑源码」的机器的，本机是 exe —— 怎么对应落地】
----------------------------------------
  · 「pip install -r requirements-deploy.txt」→ **不用做**。exe 自带运行时，目标机没装 Python 也能跑。
  · 「重新 build_exe」→ **也不用做**，本包里的 CAD_BOM_Server.exe 就是打好的新版。
  · 「python -m common.db_seed」（补列 / 幂等 upsert）→ 服务启动时**不会**自动跑，
    exe 机器上也没有 Python。请在**开发机**上用同一份 db 连接（指向服务器那个库）执行：
        .venv\\Scripts\\python.exe -m common.db_seed
    若本次改动不涉及表结构/基础数据（看上一节），可跳过。
{bin_steps}
【本包里没有什么（有意为之）】
----------------------------------------
  · config_app.json / config_overlay.json —— 库连接配置和真 api_key，保持服务器原样。
  · skills/  —— 技能方法论文件运行期以磁盘为准，覆盖上去会丢客户在页面上改过的内容；
              缺文件时程序会自己按内置种子补写。
  · __pycache__ / .venv / 解析结果 / logs —— 都是本机产物，不该进包。

【排障】
----------------------------------------
  · 起不来报 bind 10013 → 端口被占（8010）。先停旧进程，或 set WEB_PORT=8011。
  · 报 IM002 未指定默认驱动程序 → 目标机缺 **Microsoft ODBC Driver 18 for SQL Server**，
    到微软官网下载安装。
  · 图纸 OCR（只有「文字被画成曲线」的 PDF 才走）到底用上了没：解析一份这种 PDF，
    控制台/日志里应出现「[pdf矢量] 整页 OCR：N 条」；若出现
    「[pdf矢量] 剖面规格跳过（OCR 不可用）」= OCR 的 .dll/模型没到位，
    此时不报错、自动回退整页识图（慢、规格靠运气），属于**静默降级**。
  · 端口：exe 只认环境变量 WEB_PORT（默认 8010），没有命令行参数。
  · /api/app-config 里版本还是旧号 → 说明解压时 exe 被占用没覆盖成功（回到第 1 步），
    或浏览器缓存了接口结果，加个 ?v=1 再看。
  · ⚠ 反过来更阴的坑：**版本号是新的是假象**。app_version 读的是安装目录里的 VERSION
    文本文件；只要那个文件覆盖了，旧 exe 也会报新版本。看 exe 文件本身的「修改时间」
    不靠谱（解压会保留包内记录的旧 mtime，看着像没换）—— 要确认就比上面那条 SHA256。
"""

MANIFEST = """CAD_BOM_Server 增量包清单（exe 模式 · {version} · {stamp}）
==================================================================
生成方：deploy/make_incremental_zip.py

【这份包是给哪种服务器的】
  PyInstaller 单目录 exe 部署（安装目录里就是 CAD_BOM_Server.exe + 一堆 .dll/.pyd）。
  ★ 这种部署下代码是**冻在 exe 里**的，只覆盖 .py 不重打 exe = 改动不生效。
    （对照：装了 Python、直接跑源码的服务器请用 deploy/pack_incremental.py。）
  ★★ 本包**不是独立可运行的程序**：exe 只是引导器，python313.dll 等运行时不在包里，
     必须覆盖到**已经装过完整 exe 的安装目录**。空目录/新机器请用全量分发。

【部署说明】
  1) 先停 CAD_BOM_Server.exe（双击【停止服务.bat】）—— exe 运行中锁文件，
     直接解压会覆盖失败 → 新 exe + 旧二进制混版本。
  2) 把本包解压到服务器安装目录并覆盖同名文件（如 D:\\CAD演示\\）。
  3) 双击【启动服务.bat】启动，浏览器访问 http://127.0.0.1:8010/；
     版本核对：http://127.0.0.1:8010/api/app-config 的 version.app_version。
  ★ 本包不含 config_app.json / config_overlay.json（服务器真 key / 库配置保持原样）。
  ★ 本包不含 skills/（运行期磁盘权威，覆盖会丢客户改动）。

【关键校验（覆盖成功后目标机上执行）】
  certutil -hashfile CAD_BOM_Server.exe SHA256
    应等于 {exe_sha}
  http://127.0.0.1:8010/api/app-config 的 version.app_version
    应等于 {version}   （注意：这一条读的是 VERSION 文本文件，不能单独当证据）
{bin_note}
【文件清单（已写入包内的仓库根相对路径）】
{listing}
"""


def read_version():
    """从根目录 VERSION 读当前发布号（打包要在说明里写死版本号，别让人自己猜）。"""
    vp = os.path.join(ROOT, "VERSION")
    ver = ""
    if os.path.isfile(vp):
        with open(vp, encoding="utf-8") as f:
            for ln in f:
                if ln.startswith("WELCOMESCREEN_VERSION="):
                    ver = ln.split("=", 1)[1].strip()
    return ver or "未知版本"


def sha256_of(path):
    """exe 的 SHA256 —— 运维在目标机上比对用，证明二进制真被替换过。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


_GBK_FALLBACK = str.maketrans({"⚠": "【注意】", "✓": "[v]", "✗": "[x]",
                               "•": "·", "“": '"', "”": '"', "‘": "'", "’": "'"})


def write_gbk(path, text):
    """服务器上的记事本按 GBK 开才不乱码 —— 但 GBK 里没有 ⚠/✓ 这类符号，
    直接 .encode("gbk") 会 UnicodeEncodeError（实测炸过一次）。先替换再兜底。"""
    data = text.replace("\n", "\r\n").translate(_GBK_FALLBACK).encode("gbk", "replace")
    with open(path, "wb") as f:
        f.write(data)


def changes_from_changelog(version):
    """取 CHANGELOG.md 里当前版本那一小节当「本次改动说明」。

    原来这段是**手写死在脚本里**的（还留着上一版的 IM002 修复和「355 个 .pyd/.dll
    内容一致」），换个版本再打就把运维误导到上一条发布记录上。现在跟着 CHANGELOG 走。
    """
    cp = os.path.join(ROOT, "CHANGELOG.md")
    if not os.path.isfile(cp):
        return "  · （仓库里没有 CHANGELOG.md，未取到改动说明）"
    with open(cp, encoding="utf-8") as f:
        lines = f.read().splitlines()
    out, hit = [], False
    key = version.split("-")[0]                        # v1.2
    for ln in lines:
        if ln.startswith("## "):
            if hit:
                break
            hit = key in ln
            continue
        if hit and ln.strip():
            # txt 是给运维看的：markdown 的加粗/行内代码符号去掉，标题降级成分隔行
            s = ln.strip().replace("**", "").replace("`", "")
            if s.startswith("### "):
                s = "\n—— " + s[4:] + " " + "—" * 12
            out.append("  " + s)
    if not out:
        return "  · （CHANGELOG.md 里找不到 %s 这一节，请补写后再打包）" % version
    return "\n".join(out[:60])


def walk_files(top, exts=None):
    """某目录下的随包文件（跳过 __pycache__ 等），返回仓库根相对路径（正斜杠）。"""
    base = os.path.join(ROOT, top)
    if not os.path.isdir(base):
        return []
    res = []
    for dp, dns, fns in os.walk(base):
        dns[:] = [d for d in dns if d not in SKIP_DIR_PARTS]
        for fn in fns:
            if fn.endswith(".pyc"):
                continue
            if exts and not fn.endswith(exts):
                continue
            rel = os.path.relpath(os.path.join(dp, fn), ROOT)
            if os.path.basename(rel) in SKIP_FILES:
                continue
            res.append(rel.replace(os.sep, "/"))
    return sorted(res)


def payload_files():
    """包里要带的仓库文件 —— 整批发，不再猜差集。

    以前这里是「源 mtime > dist/CAD_BOM_Server 副本 mtime」。两个问题：
      ① 本机没留 dist/CAD_BOM_Server 副本时（打包机重装/清目录），差集退化成「全部」；
         留了旧副本且 robocopy /COPY:DAT 把 mtime 一起覆盖过时，又退化成「一个都不发」
         —— 打出来的包名不同但内容都不对，而且**没有任何报错**；
      ② exe 模式要求盘上那份 .py 和 exe 里冻的代码是同一版本，按 mtime 挑一半发
         正好制造「新 exe + 旧 .py」混版本。
    139 个 .py + web + docs 一共几 MB，比猜便宜，也比猜可靠。
    """
    out = []
    for d in SRC_DIRS:
        out += [(r, "代码") for r in walk_files(d, (".py",))]
    for d in ASSET_DIRS:
        out += [(r, "资源") for r in walk_files(d)]
    for r in ROOT_FILES:
        if os.path.isfile(os.path.join(ROOT, r)):
            out.append((r, "根文件"))
    return out


def exe_is_stale(exe_path, files):
    """exe 比要随包的源码旧 → 说明改完代码没重新打包，发出去等于白改。"""
    e = os.stat(exe_path).st_mtime
    newest = [(os.stat(os.path.join(ROOT, r.replace("/", os.sep))).st_mtime, r)
              for r, _ in files if r.endswith(".py")]
    if not newest:
        return None
    ts, rel = max(newest)
    return (rel, ts) if ts > e else None


def group_lines(files):
    """按顶层目录汇总成几行 —— 部署说明里不要贴 160 行文件名，没人看。"""
    g = {}
    for rel, kind in files:
        key = rel.split("/")[0] + ("/" if "/" in rel else "")
        g.setdefault(key, [0, 0, kind])
        g[key][0] += 1
        g[key][1] += os.path.getsize(os.path.join(ROOT, rel.replace("/", os.sep)))
    return "\n".join("      - %-34s %3d 个  %6.1f MB" % (k, v[0], v[1] / 1024 / 1024)
                     for k, v in sorted(g.items()))


def bin_block_lines(bins, files):
    """「本包带不带二进制」这一段 —— 带了就列明，没带就把静默降级的风险说清楚。"""
    if bins:
        tot = sum(os.path.getsize(p) for _, p in bins)
        head = "\n".join("      · %s" % r for r, _ in bins[:30])
        more = "\n      · …另 %d 个" % (len(bins) - 30) if len(bins) > 30 else ""
        return ("  · 二进制/运行时（共 %d 个，%.1f MB；含与 exe 绑定的 python313.dll、"
                "base_library.zip、VC 运行库，以及 --bin 指定的新依赖）：\n%s%s\n"
                % (len(bins), tot / 1024 / 1024, head, more))
    return ("  · （本包没带任何 .dll/.pyd —— 那 exe 起不来。）\n"
            "    正常情况 python313.dll / base_library.zip 会自动随包，这里为空说明"
            "构建目录传错了，别发这个包。\n")


def core_runtime_files(exe_dir):
    """和 exe 死死绑在一起的那几个文件 —— 自动随包，不靠人记得加 --bin。

    为什么必须带（2026-11-02 实测）：单目录 exe = 「引导器 + 冻住的 python 代码」，
    **CPython 运行时是目录里的 python313.dll / base_library.zip**。把它们留在服务器上
    用上一版的，就等于「新 exe + 旧运行时」，属于最容易出、最难查的一类崩；
    这俩文件加起来才 7 MB，没有理由不带。VC 运行库（msvcp140/vcruntime140）同理。
    """
    want = ["python%d%d.dll" % sys.version_info[:2], "base_library.zip"]
    vc = ("msvcp140.dll", "msvcp140_1.dll", "vcruntime140.dll", "vcruntime140_1.dll",
          "vcomp140.dll")
    have = {}
    for fn in os.listdir(exe_dir):
        have.setdefault(fn.lower(), fn)
    for name in vc:
        if name in have:
            want.append(have[name])
    out = []
    for name in want:
        p = os.path.join(exe_dir, have.get(name.lower(), name))
        if os.path.isfile(p):
            out.append((os.path.basename(p).replace(os.sep, "/"), p))
        else:
            print("[警告] 构建目录里没有 %s —— 目标机若也缺，exe 起不来" % name)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", required=True, help="新打的 exe 路径")
    ap.add_argument("--out", required=True, help="输出 zip")
    ap.add_argument("--extra", default="", help="额外要带的文件（逗号分隔，相对项目根）")
    ap.add_argument("--bin", default="",
                    help="要一并覆盖的二进制文件/目录（逗号分隔，相对 exe 构建目录）；"
                         "本次构建新增了第三方 .dll/.pyd/模型时必须用，否则新功能静默降级")
    ap.add_argument("--allow-stale", action="store_true",
                    help="允许 exe 比源码旧（默认拒绝 —— 那是「代码改了但没重打包」）")
    args = ap.parse_args()

    if not os.path.isfile(args.exe):
        print("[错误] exe 不存在:", args.exe)
        return 2
    version = read_version()
    files = payload_files()
    for e in [x for x in args.extra.split(",") if x.strip()]:
        rel = e.strip().replace("\\", "/")
        if os.path.isfile(os.path.join(ROOT, rel)):
            files.append((rel, "手工指定"))

    stale = exe_is_stale(args.exe, files)
    if stale:
        print("[错误] exe 比源码旧：exe 时间 %s，而 %s 改到了 %s"
              % (datetime.datetime.fromtimestamp(os.stat(args.exe).st_mtime).strftime("%m-%d %H:%M"),
                 stale[0],
                 datetime.datetime.fromtimestamp(stale[1]).strftime("%m-%d %H:%M")))
        print("       exe 里冻的是旧代码 —— 这个包装上去不会生效。先重打："
              "deploy/exe/build_exe.bat（或 .venv/Scripts/pyinstaller.exe deploy/exe/build_exe.spec）")
        if not args.allow_stale:
            return 4
        print("       （已用 --allow-stale 强行继续）")

    # 要一并覆盖的二进制（新构建目录里挑出来的）
    bins = []
    if args.bin:
        broot = os.path.dirname(os.path.abspath(args.exe))
        for e in [x for x in args.bin.split(",") if x.strip()]:
            rel = e.strip().replace("\\", "/")
            p = os.path.join(broot, rel) if not os.path.isabs(e.strip()) else e.strip()
            if os.path.isfile(p):
                bins.append((rel, p))
            elif os.path.isdir(p):
                for dp, _dns, fns in os.walk(p):
                    for fn in fns:
                        q = os.path.join(dp, fn)
                        bins.append((os.path.relpath(q, broot).replace(os.sep, "/"), q))
            else:
                print("[错误] --bin 指定的东西在 exe 构建目录里找不到:", rel)
                return 5
    seen = {r for r, _ in bins}
    for rel, p in core_runtime_files(os.path.dirname(os.path.abspath(args.exe))):
        if rel not in seen:
            bins.append((rel, p))
            seen.add(rel)
    print("[信息] 版本 %s | 随包文件 %d 个 | 二进制/运行时 %d 个"
          % (version, len(files), len(bins)))

    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    tmp = tempfile.mkdtemp(prefix="incpkg_")
    try:
        # exe
        shutil.copy2(args.exe, os.path.join(tmp, "CAD_BOM_Server.exe"))
        # .py（保持相对目录结构，解压即覆盖）
        for rel, _ in files:
            dst = os.path.join(tmp, rel.replace("/", os.sep))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(os.path.join(ROOT, rel.replace("/", os.sep)), dst)
        # 额外二进制（--bin 挑出来的），保持相对构建目录的结构，解压即覆盖
        for rel, src in bins:
            dst = os.path.join(tmp, rel.replace("/", os.sep))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
        # bat（GBK + CRLF）
        for name, body in (("停止服务.bat", BAT_STOP), ("启动服务.bat", BAT_START)):
            write_gbk(os.path.join(tmp, name), body)
        # 说明（GBK，中文记事本不乱码）
        exe_line = "  · CAD_BOM_Server.exe（%.1f MB，%s 的现构建，内含本次全部代码改动）" % (
            os.path.getsize(args.exe) / 1024 / 1024, version)
        exe_sha = sha256_of(args.exe)
        payload_lines = group_lines(files)
        bin_block = bin_block_lines(bins, files)
        txt = README.format(stamp=stamp, version=version, exe_line=exe_line,
                            exe_sha=exe_sha,
                            pyver="%d.%d.%d" % sys.version_info[:3],
                            exe_mb="%.1f" % (os.path.getsize(args.exe) / 1024 / 1024),
                            n_files=len(files), payload_lines=payload_lines,
                            bin_block=bin_block,
                            bin_steps=("\n  · 上面「补依赖」那条：新依赖的二进制/模型已随本包带上，"
                                        "解压覆盖即生效，无需 pip。\n" if bins else
                                        "\n  · 上面「补依赖」那条：本包**没带**任何 .dll/.pyd/模型。"
                                        "新 exe 找不到就自动走回退分支（不报错、功能降级）；"
                                        "要真启用，请用 --bin 重打包，或把新构建目录整目录覆盖过去。\n"),
                            changes=changes_from_changelog(version))
        write_gbk(os.path.join(tmp, "部署说明.txt"), txt)
        # 清单（沿用既有增量包惯例的文件名 INCREMENTAL_MANIFEST.txt）
        _all = ["CAD_BOM_Server.exe"] + [r for r, _ in files] + \
               [r for r, _ in bins] + [
                "停止服务.bat", "启动服务.bat", "部署说明.txt", "INCREMENTAL_MANIFEST.txt"]
        listing = "\n".join("  %3d  %s" % (i + 1, n) for i, n in enumerate(_all))
        bin_note = ("  本包另带 %d 个二进制/模型文件（见清单），一并覆盖。\n" % len(bins)
                    if bins else
                    "  ★ 本包不含 .dll/.pyd/模型：若本次构建新增了第三方二进制，这些文件不在包里，\n"
                    "     相关功能会在服务器上**静默回退**旧实现（不报错）。要启用请重新用 --bin 打包，\n"
                    "     或把新构建目录整目录覆盖过去（deploy/exe/README_exe.md §6）。\n")
        write_gbk(os.path.join(tmp, "INCREMENTAL_MANIFEST.txt"),
                  MANIFEST.format(stamp=stamp, version=version, listing=listing,
                                  exe_sha=exe_sha, bin_note=bin_note))

        # 打包（zipfile，不用 Compress-Archive —— 会静默丢根目录文件）
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        if os.path.exists(args.out):
            os.remove(args.out)
        with zipfile.ZipFile(args.out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for dp, dns, fns in os.walk(tmp):
                for fn in fns:
                    p = os.path.join(dp, fn)
                    z.write(p, os.path.relpath(p, tmp).replace(os.sep, "/"))

        # ---- 校验：解压到临时目录核对 ----
        with zipfile.ZipFile(args.out) as z:
            names = z.namelist()
            bad = z.testzip()
            if bad:
                print("[错误] zip 损坏:", bad)
                return 3
            for must in ("CAD_BOM_Server.exe", "部署说明.txt", "停止服务.bat", "启动服务.bat",
                         "INCREMENTAL_MANIFEST.txt"):
                if must not in names:
                    print("[错误] zip 缺少:", must)
                    return 3
            for n in names:
                if n in SKIP_FILES:
                    print("[错误] zip 里出现了必须保留的配置:", n)
                    return 3
                if "__pycache__" in n:
                    print("[错误] zip 里混进了 __pycache__:", n)
                    return 3
            n_py = sum(1 for n in names if n.endswith(".py"))
            print("[OK] zip 校验通过：%d 个条目（其中 .py %d 个），%.1f MB"
                  % (len(names), n_py, os.path.getsize(args.out) / 1024 / 1024))
            print("[OK] 顶层内容：%s" % ", ".join(sorted({n.split("/")[0] for n in names})))
            if stale:
                print("[警告] 本包是在 exe 落后于源码的情况下强打的（--allow-stale）。")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n[完成] %s" % os.path.abspath(args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())

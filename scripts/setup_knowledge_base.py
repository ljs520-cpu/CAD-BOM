# -*- coding: utf-8 -*-
"""知识库部署脚本：DINOv2 ViT-S/14 + FAISS。

用法：
  python scripts/setup_knowledge_base.py --install   # 安装 CPU torch / faiss
  python scripts/setup_knowledge_base.py             # 拉模型 + 建历史索引
  python scripts/setup_knowledge_base.py --no-build  # 只拉模型

模型、权重、索引都会落在项目 data/knowledge_base/，不写全局 Torch 缓存。
"""
import argparse
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend import knowledge_base as kb  # noqa: E402


def _install():
    print("[1/3] 安装 CPU torch / faiss-cpu …")
    subprocess.check_call([
        sys.executable, "-m", "pip", "install", "--no-cache-dir",
        "-r", os.path.join(ROOT, "requirements-kb.txt"),
    ])
    print("[1/3] 依赖安装完成")


def _model():
    print("[2/3] 准备 DINOv2 仓库 + 官方权重 …")
    repo = kb._ensure_repo()
    print("  repo:", repo)
    model = kb._load_model()
    n = sum(p.numel() for p in model.parameters()) / 1e6
    print("  model: DINOv2 ViT-S/14 · %.1fM params" % n)


def _build():
    print("[3/3] 扫描历史图纸并建索引（后台线程 + 轮询）…")
    kb.start_rebuild(force=True)
    last = None
    for _ in range(600):
        st = kb.status(auto_start=False)
        cur = (st["processed"], st["total"], st["building"])
        if cur != last:
            print("  progress: %s / %s" % (st["processed"], st["total"]))
            last = cur
        if not st["building"]:
            print("  done:", {k: st.get(k) for k in
                             ("count", "history_count", "manual_count",
                              "upload_count", "built_at", "error")})
            return 0 if not st.get("error") else 1
        time.sleep(1)
    print("  timeout: 索引仍在后台构建，请打开知识库页面查看进度")
    return 2


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--install", action="store_true", help="安装 torch/faiss 依赖")
    parser.add_argument("--no-build", action="store_true", help="只准备模型，不建索引")
    args = parser.parse_args()
    if args.install:
        _install()
    _model()
    if not args.no_build:
        raise SystemExit(_build())
    print("模型准备完成；打开工作台 → 设置 → 知识库 → 重建历史索引")


if __name__ == "__main__":
    main()

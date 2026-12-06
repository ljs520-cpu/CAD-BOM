# -*- coding: utf-8 -*-
"""genbom 模式「揭示内部部件」的可插拔生图后端。

设计目标：把「一张渲染效果图 → 若干更易抽 BOM 的内部结构图（爆炸图 / 剖切图 / 部件标注图）」
这一步抽象成适配器，前端 / 产品代码不关心底层是 ComfyUI+FLUX 还是 FreeCAD，甚至无后端时
直接回退到 VLM 对原图做「推测内部部件」推理。

适配器选择（get_image_gen_adapter，按 CONFIG["image_gen"]）：
  - backend=="comfyui" 或 auto 且配了 comfyui.url  → ComfyUIFluxAdapter
  - backend=="freecad"  或 auto 且配了 freecad.cmd → FreeCADAdapter
  - backend=="none" / 未配置 / 后端不可用            → DirectVLMInferAdapter（不生图，回退推理）

新增后端只需继承 ImageGenAdapter 并实现 generate()。

★ ComfyUI+FLUX 算法优化（2026-10-16，面向「爆炸图要能看清内部部件」）
------------------------------------------------------------------
原实现只是「提交一次工作流 → 下载 SaveImage」，存在三个工程问题：
  ① 只出 1 张图：单一视角的爆炸图必然遮挡部分内部部件，BOM 推测信号不足；
  ② 不可复现：seed 随机或写死，同一次输入两次跑出两张不同的图，无法人工复核、无法缓存；
  ③ 重复烧 GPU：同图重解析又重新排队生成。
本版按 CAD 后端算法口径重写：
  ① **多视角并行生成**：一次提交 variants 个变体（不同 seed + 轻微 denoise 抖动），
     并行轮询取回 → 得到 N 张不同视角/拆法的内部结构图，BOM 推测信号成倍增加；
  ② **内容哈希确定性种子**：seed = f(sha256(图片字节))，同图同工作流必得同结果，
     可复现、可人工复核，也让缓存有意义；
  ③ **生成缓存**：key = sha256(图片 + 工作流 + 参数 + 变体数)，命中则直接复用已出图，
     不再重复排队（省 GPU / 省等待）；
  ④ **自适应采样**：按图片像素量抬 steps（大图给更多步，细节更够），并按变体微调 denoise，
     在「保留原产品形态」与「充分重绘内部结构」之间取多样性；
  ⑤ **图结构校验 + 正向提示词注入**：提交前校验工作流含 取图/采样 节点（早失败、早提示）；
     并沿 KSampler.positive 链路**按图找到正向 CLIPTextEncode**，把爆炸图指令拼到用户原
     提示词前面（不覆盖原提示、不动负向提示）；
  ⑥ **/view 二进制下载**：旧实现用 JSON 解析 /view 返回值（PNG 是二进制）必崩，改为取字节流；
  ⑦ **重试 + backoff**：提交/轮询遇瞬时网络错误自动重试，不把一次抖动当成后端故障。
"""
from __future__ import annotations

import abc
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional

from backend import engine_bom as _eng


class ImageGenError(Exception):
    """生图后端基类异常。"""


class NotConfigured(ImageGenError):
    """后端未配置（如 ComfyUI 没给 url）。"""


class NotApplicable(ImageGenError):
    """后端对当前输入不适用（如 FreeCAD 需要 .FCStd 模型，但输入是纯效果图）。"""


# 爆炸图指令（拼到用户原正向提示词前面；FLUX/SD 系提示词用英文更稳）
_EXPLODE_HINT = (
    "exploded assembly view, internal components separated and spread apart along the axis, "
    "cutaway cross-section revealing inner parts, technical product illustration, "
    "clean neutral background, sharp edges, high detail, orthographic"
)


class ImageGenAdapter(abc.ABC):
    """把「一张效果图」转成「若干更易抽 BOM 的图」。

    generate() 返回生成的图片本地路径列表；返回 [] 表示「没生成图」（调用方走回退推理）。
    """

    name = "base"

    @abc.abstractmethod
    def generate(self, image_path: str, out_dir: str, **opts) -> List[str]:
        ...

    def available(self) -> bool:
        return True


class DirectVLMInferAdapter(ImageGenAdapter):
    """回退适配器：不生图，generate 返回 []，由 genbom 管线直接对原图做「推测内部部件」推理。

    无任何外部依赖，始终可用。
    """

    name = "vlm-fallback"

    def available(self) -> bool:
        return True

    def generate(self, image_path: str, out_dir: str, **opts) -> List[str]:
        return []


class ComfyUIFluxAdapter(ImageGenAdapter):
    """ComfyUI + FLUX 图生图 / inpaint：把效果图转成爆炸图 / 剖切 / 部件标注图。

    通过 ComfyUI 的 HTTP API 提交工作流：
      POST /upload/image        上传输入图，拿到服务端文件名
      POST /prompt              提交工作流（LoadImage 节点指向上传图，SaveImage 节点出图）
      GET  /history/{pid}       轮询取回 SaveImage 输出
      GET  /view?filename=...   下载生成的图到本地（二进制，非 JSON）
    工作流约定：含一个 LoadImage 节点（本适配器把效果图喂给它）+ 一个 SaveImage 节点（出图）。

    算法要点见本模块 docstring「★ ComfyUI+FLUX 算法优化」。
    """

    name = "comfyui-flux"

    def __init__(self, cfg: Optional[dict] = None):
        self.cfg = cfg or {}
        self.url = (self.cfg.get("url") or "").rstrip("/")
        self.workflow = self.cfg.get("workflow") or {}
        self.workflow_path = self.cfg.get("workflow_path") or ""
        self.params = self.cfg.get("params") or {}
        self.timeout = int(self.cfg.get("timeout") or 180)
        # 多视角变体数（一次出几张爆炸/剖切图）——核心：单视角必遮挡内部部件
        self.variants = max(1, int(self.cfg.get("variants") or 4))
        self.use_cache = bool(self.cfg.get("cache", True))
        # 正向提示词注入（prompts.inject=False 关闭；prompts.positive 覆盖默认爆炸指令）
        _pr = self.cfg.get("prompts") or {}
        self.inject_prompt = bool(_pr.get("inject", True))
        self.positive_text = (_pr.get("positive") or "").strip() or _EXPLODE_HINT

    def available(self) -> bool:
        return bool(self.url)

    # ---- 算法：内容指纹 / 图片规模 ----
    @staticmethod
    def _image_sha256(path: str) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    @staticmethod
    def _image_megapixels(path: str) -> float:
        try:
            from PIL import Image                      # noqa: PLC0415
            with Image.open(path) as im:
                return (im.size[0] * im.size[1]) / 1e6
        except Exception:                              # noqa: BLE001
            try:    # 无 PIL 时按字节量粗估（压缩后约 1~3 字节/像素）
                return max(0.05, os.path.getsize(path) / 2.0e6)
            except Exception:                          # noqa: BLE001
                return 1.0

    def _seed_for(self, digest: str, idx: int) -> int:
        """确定性种子：同图同工作流 → 同结果（可复现、可缓存）。

        变体间用大质数步长拉开距离，避免不同变体采到几乎一样的 latent 轨迹。"""
        base = int(digest[:8], 16) if digest else 0
        return (base + idx * 7919) % (2 ** 32)

    def _adaptive_steps(self, image_path: str) -> int:
        """自适应采样步数：图越大给越多步（细节更够），但设上限防止排队太久。"""
        base = int(self.params.get("steps") or 25)
        mp = self._image_megapixels(image_path)
        if mp >= 4.0:
            return min(base + 10, 45)
        if mp >= 2.0:
            return min(base + 5, 40)
        return base

    def _denoise_for(self, idx: int) -> float:
        """变体间轻微抖动 denoise：低值保留原形态、高值更充分重绘内部结构。

        ±0.05 阶梯，始终夹在 [0.35, 1.0]，既出多样性又不至于变成另一件产品。"""
        base = float(self.params.get("denoise") or 0.85)
        v = base + (idx - (self.variants - 1) / 2.0) * 0.05
        return max(0.35, min(1.0, round(v, 3)))

    # ---- 算法：工作流图结构处理 ----
    def _graph(self, wf: dict) -> dict:
        """取节点字典（兼容 {prompt:{...}} 与裸 {...} 两种工作流写法）。"""
        g = wf.get("prompt", wf)
        return g if isinstance(g, dict) else {}

    def _validate_graph(self, wf: dict) -> None:
        """提交前校验工作流：缺关键节点早失败，别等排队两分钟才报错。"""
        g = self._graph(wf)
        if not g:
            raise NotConfigured("ComfyUI 工作流为空（image_gen.comfyui.workflow / workflow_path）")
        has_img = any("image" in (n.get("inputs") or {}) for n in g.values()
                      if isinstance(n, dict))
        if not has_img:
            raise NotConfigured("工作流里没有可喂图的节点（缺 LoadImage / image 输入）")
        has_sampler = any(("ksampler" in (n.get("class_type") or "").lower()
                           or "sampler" in (n.get("class_type") or "").lower())
                          for n in g.values() if isinstance(n, dict))
        if not has_sampler:
            # 不是致命问题（可能是纯 API 出图工作流），但爆炸图通常需要采样器 → 提示一下
            print("[genbom] 提示：工作流里没找到 KSampler 节点，"
                  "爆炸图通常需要采样器才能重绘内部结构")

    @staticmethod
    def _set_load_image_node(wf: dict, filename: str) -> None:
        """找到 LoadImage 类节点，把 images 指向上传后的文件名。"""
        prompt = wf.get("prompt", wf)
        for node in prompt.values():
            cls = (node.get("class_type") or "").lower()
            if "loadimage" in cls or "load_image" in cls:
                node.setdefault("inputs", {})["image"] = filename
                return
        for node in prompt.values():
            if isinstance(node.get("inputs"), dict) and "image" in node["inputs"]:
                node["inputs"]["image"] = filename
                return
        raise NotConfigured("工作流里没有 LoadImage 节点，无法喂入效果图")

    def _find_positive_prompt_node(self, wf: dict):
        """按图结构定位「正向提示词」CLIPTextEncode：KSampler.positive 指向的那个节点。

        为什么非要沿图找：直接改所有 CLIPTextEncode 会把**负向提示词**一起改掉（常见翻车点）。
        ComfyUI 的连线在节点 inputs 里存成 ["<node_id>", <out_index>]，据此可精确命中正向支路。"""
        g = self._graph(wf)
        for node in g.values():
            if not isinstance(node, dict):
                continue
            cls = (node.get("class_type") or "").lower()
            if "ksampler" not in cls and "sampler" not in cls:
                continue
            ref = (node.get("inputs") or {}).get("positive")
            if isinstance(ref, list) and len(ref) == 2:
                tgt = g.get(str(ref[0]))
                if isinstance(tgt, dict) and "text" in (tgt.get("inputs") or {}):
                    return tgt
        return None

    def _apply_prompt(self, wf: dict) -> None:
        """把爆炸图指令拼到**用户原正向提示词前面**（不覆盖、不动负向）。找不到就跳过。"""
        if not self.inject_prompt:
            return
        node = self._find_positive_prompt_node(wf)
        if not node:
            return
        ins = node.setdefault("inputs", {})
        old = str(ins.get("text") or "").strip()
        if self.positive_text and self.positive_text not in old:
            ins["text"] = (self.positive_text + ", " + old) if old else self.positive_text

    def _apply_params(self, wf: dict, seed: int, steps: int, denoise: float) -> None:
        p = self.params or {}
        g = self._graph(wf)
        for node in g.values():
            if not isinstance(node, dict):
                continue
            cls = (node.get("class_type") or "").lower()
            if "ksampler" in cls or "sampler" in cls:
                ins = node.setdefault("inputs", {})
                ins["seed"] = int(seed)
                if steps:
                    ins["steps"] = int(steps)
                if denoise is not None:
                    ins["denoise"] = float(denoise)
                for k in ("cfg",):                    # 其余配置项沿用工作流原值
                    if k in p:
                        try:
                            ins[k] = p[k]
                        except (TypeError, ValueError):
                            pass

    # ---- 内部 HTTP 辅助（带重试 / backoff）----
    def _request(self, req, timeout=None, retries=3):
        last = None
        for i in range(retries):
            try:
                with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                    return r.read()
            except urllib.error.HTTPError as e:      # 4xx/5xx 不重试（配置错重试也没用）
                raise ImageGenError("ComfyUI HTTP %s：%s" % (e.code, str(e.reason)[:200]))
            except Exception as e:                  # noqa: BLE001 —— 瞬时网络抖动才重试
                last = e
                if i < retries - 1:
                    time.sleep(0.6 * (i + 1))
        raise ImageGenError("ComfyUI 请求失败（已重试 %d 次）：%s" % (retries, last))

    def _post(self, path, payload=None, raw=None, headers=None, timeout=None):
        url = self.url + path
        data = None
        hdrs = {"Accept": "application/json"}
        if headers:
            hdrs.update(headers)
        if raw is not None:
            data = raw
        elif payload is not None:
            data = json.dumps(payload).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
        return json.loads(self._request(req, timeout=timeout).decode("utf-8"))

    def _get(self, path, params=None, timeout=None):
        url = self.url + path
        if params:
            url += ("?" if "?" not in url else "&") + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        return json.loads(self._request(req, timeout=timeout).decode("utf-8"))

    def _get_bytes(self, path, params=None, timeout=None) -> bytes:
        """取二进制（/view 出图是 PNG 字节流，旧实现按 JSON 解析必崩）。"""
        url = self.url + path
        if params:
            url += ("?" if "?" not in url else "&") + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"Accept": "*/*"})
        return self._request(req, timeout=timeout)

    def _upload_image(self, image_path: str) -> str:
        # ComfyUI 上传接口接受 multipart/form-data（字段名 "image"），返回 {"name": "<filename>"}
        boundary = "----genbomboundary7Q3k"
        with open(image_path, "rb") as f:
            raw = f.read()
        body = (b"--" + boundary.encode() + b"\r\n"
                + b'Content-Disposition: form-data; name="image"; filename="'
                + os.path.basename(image_path).encode("utf-8") + b'"\r\n'
                + b"Content-Type: application/octet-stream\r\n\r\n"
                + raw + b"\r\n--" + boundary.encode() + b"--\r\n")
        hdr = {"Content-Type": "multipart/form-data; boundary=" + boundary}
        resp = self._post("/upload/image", raw=body, headers=hdr, timeout=60)
        name = resp.get("name")
        if not name:
            raise ImageGenError("ComfyUI 上传图片失败：%r" % (resp,))
        return name

    def _load_workflow(self) -> dict:
        wf = self.workflow
        if not wf and self.workflow_path and os.path.isfile(self.workflow_path):
            with open(self.workflow_path, "r", encoding="utf-8") as f:
                wf = json.load(f)
        if not wf:
            raise NotConfigured("ComfyUI 工作流未配置（image_gen.comfyui.workflow / workflow_path）")
        return json.loads(json.dumps(wf))  # 深拷贝，避免改到原始配置

    # ---- 算法：生成缓存（同图同工作流不再重复烧 GPU）----
    def _cache_key(self, digest: str, wf: dict) -> str:
        payload = json.dumps({"img": digest, "wf": wf, "p": self.params,
                              "v": self.variants}, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    # ★ 2026-10-20（用户要求）：出图缓存由本地 <out_dir>/.genbom_cache.json 改为库表
    #   app_cache(ns='genbom')。它决定「要不要重烧一次 GPU」（出图动辄几十秒到几分钟，
    #   属业务状态而非像素缓存）。成图本身（PNG）仍落磁盘 —— 前端要按路径直读。
    _CACHE_NS = "genbom"

    def _cache_dbkey(self, out_dir: str, key: str) -> str:
        """库内缓存键 = 出图目录 + 算图键（原 JSON 一个文件管一个 out_dir 的全部键）。"""
        try:
            _d = os.path.abspath(str(out_dir))
        except Exception:                                    # noqa: BLE001
            _d = str(out_dir)
        return "%s|%s" % (_d, key)

    def _read_cache(self, out_dir: str, key: str):
        try:
            from backend.dal.biz_parse_persist import db_cache_get as _impl
            paths = _impl(self._CACHE_NS, self._cache_dbkey(out_dir, key))
            if isinstance(paths, list) and paths and all(os.path.isfile(p) for p in paths):
                return paths
        except Exception:                                    # noqa: BLE001 —— 缓存坏了就当没命中
            pass
        return None

    def _write_cache(self, out_dir: str, key: str, paths) -> None:
        try:
            from backend.dal.biz_parse_persist import db_cache_put as _impl
            _impl(self._CACHE_NS, self._cache_dbkey(out_dir, key), list(paths))
        except Exception:                                    # noqa: BLE001 —— 缓存写失败不影响出图
            pass

    # ---- 生成主流程 ----
    def generate(self, image_path: str, out_dir: str, **opts) -> List[str]:
        if not self.url:
            raise NotConfigured("ComfyUI 地址未配置（image_gen.comfyui.url）")
        os.makedirs(out_dir, exist_ok=True)
        digest = self._image_sha256(image_path)
        wf = self._load_workflow()
        self._validate_graph(wf)

        # ① 缓存命中 → 直接复用（同图同工作流同参数）
        key = self._cache_key(digest, wf)
        if self.use_cache:
            hit = self._read_cache(out_dir, key)
            if hit:
                return hit

        fname = self._upload_image(image_path)
        steps = self._adaptive_steps(image_path)

        # ② 多视角并行提交：每个变体 seed 不同（确定性派生）+ denoise 轻微抖动
        jobs = []
        for i in range(self.variants):
            wf_i = json.loads(json.dumps(wf))
            self._set_load_image_node(wf_i, fname)
            self._apply_prompt(wf_i)
            self._apply_params(wf_i, seed=self._seed_for(digest, i),
                               steps=steps, denoise=self._denoise_for(i))
            prompt_graph = wf_i.get("prompt", wf_i)
            client_id = "genbom-%s-v%d" % (digest[:8], i)
            resp = self._post("/prompt", {"prompt": prompt_graph, "client_id": client_id})
            pid = resp.get("prompt_id")
            if pid:
                jobs.append((pid, i))
        if not jobs:
            raise ImageGenError("ComfyUI 提交工作流失败：%d 个变体都没拿到 prompt_id" % self.variants)

        # ③ 并行轮询 + 取回（多张图并发拉，不串行等）
        saved = self._collect_all(jobs, out_dir, digest)
        self._write_cache(out_dir, key, saved)
        return saved

    def _collect_all(self, jobs, out_dir: str, digest: str) -> List[str]:
        all_saved = []
        with ThreadPoolExecutor(max_workers=max(1, len(jobs))) as ex:
            futs = {ex.submit(self._wait_history, pid): (pid, i) for pid, i in jobs}
            for fu in futs:
                _pid, i = futs[fu]
                try:
                    hist = fu.result()
                    all_saved += self._download_saves(hist, out_dir, digest, i)
                except Exception as e:               # noqa: BLE001 —— 单个变体失败不拖垮其他
                    print("[genbom] 变体 v%d 出图失败（跳过）：%s" % (i, str(e)[:160]))
        if not all_saved:
            raise ImageGenError("ComfyUI 未产出任何图（工作流是否含 SaveImage 节点？）")
        return all_saved

    def _wait_history(self, pid: str, interval: float = 1.5):
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            try:
                hist = self._get("/history/" + pid, timeout=10)
            except Exception:                        # noqa: BLE001
                hist = {}
            if pid in hist:
                return hist[pid]
            time.sleep(interval)
        raise ImageGenError("ComfyUI 生成超时（%ds）" % int(self.timeout))

    def _download_saves(self, hist_item: dict, out_dir: str, digest: str, idx: int) -> List[str]:
        saved = []
        outputs = (hist_item or {}).get("outputs", {})
        n = 0
        for node_out in outputs.values():
            for im in (node_out.get("images") or []):
                fn = im.get("filename")
                if not fn:
                    continue
                params = {"filename": fn,
                          "subfolder": im.get("subfolder") or "",
                          "type": im.get("type") or "output"}
                try:
                    data = self._get_bytes("/view", params=params, timeout=60)
                except Exception as e:               # noqa: BLE001
                    raise ImageGenError("ComfyUI 下载生成图失败：%s" % e)
                n += 1
                dst = os.path.join(out_dir, "explode_%s_v%d_%02d_%s"
                                   % (digest[:6], idx, n, os.path.basename(fn)))
                with open(dst, "wb") as f:
                    f.write(data)
                saved.append(dst)
        return saved


class FreeCADAdapter(ImageGenAdapter):
    """FreeCAD 从 .FCStd 模型渲染爆炸图 / 剖视图。

    仅当输入是「某 .FCStd 模型 + 想看内部」时适用；纯效果图（无模型）不适用 → 抛 NotApplicable 回退。
    出图由一个自定义脚本完成（image_gen.freecad.script，绝对路径），该脚本负责从模型
    生成爆炸/剖视 PNG 到 out_dir。这样本适配器不臆造复杂的 headless 渲染逻辑，留有清晰扩展点。
    """

    name = "freecad"

    def __init__(self, cfg: Optional[dict] = None):
        self.cfg = cfg or {}
        self.cmd = (self.cfg.get("cmd") or "").strip()
        self.script = (self.cfg.get("script") or "").strip()

    def available(self) -> bool:
        return bool(self.cmd)

    def generate(self, image_path: str, out_dir: str, **opts) -> List[str]:
        model_path = opts.get("model_path")
        if not model_path or not str(model_path).lower().endswith(".fcstd"):
            raise NotApplicable("FreeCAD 需要 .FCStd 模型才能出图；纯效果图请改用 ComfyUI 或 VLM 回退")
        if not self.cmd:
            raise NotConfigured("FreeCAD 命令行未配置（image_gen.freecad.cmd）")
        if not self.script or not os.path.isfile(self.script):
            raise NotApplicable("FreeCAD 已配置但未提供渲染脚本（image_gen.freecad.script），"
                                "请配置一个从 .FCStd 出爆炸/剖视 PNG 的脚本")
        os.makedirs(out_dir, exist_ok=True)
        # ★ 2026-10-16：out_dir 现为共享的 dwg_img（可能与 CAD 出图同目录），
        #   故先记下「跑之前已有哪些图」，只把本次新产出的图当作爆炸图返回，
        #   否则会把目录里原有的 CAD 预览图误当成生图结果喂给 VLM。
        _before = set(os.listdir(out_dir))
        # 调用：freecadcmd --run <script> --model <fcstd> --out <dir>
        import subprocess
        proc = subprocess.run(
            [self.cmd, "--run", self.script, "--model", model_path, "--out", out_dir],
            capture_output=True, text=True, timeout=int(self.cfg.get("timeout") or 300))
        if proc.returncode != 0:
            raise ImageGenError("FreeCAD 出图失败（rc=%d）：%s" % (proc.returncode, proc.stderr[:400]))
        outs = [os.path.join(out_dir, f) for f in os.listdir(out_dir)
                if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
                and f not in _before]
        if not outs:
            raise ImageGenError("FreeCAD 脚本执行成功但未在输出目录产生图片")
        return outs


def get_image_gen_adapter(cfg: Optional[dict] = None) -> ImageGenAdapter:
    """按配置选择生图适配器。

    cfg 缺省取 engine_bom.CONFIG["image_gen"]。backend=auto 时按可用性自动选：
      comfyui.url 配了 → ComfyUI；否则 freecad.cmd 配了 → FreeCAD；否则 VLM 回退。
    """
    cfg = cfg if cfg is not None else (_eng.CONFIG.get("image_gen") or {})
    backend = (cfg.get("backend") or "auto").lower()
    comfy = cfg.get("comfyui") or {}
    free = cfg.get("freecad") or {}
    if backend == "none":
        return DirectVLMInferAdapter()
    if backend == "comfyui" or (backend == "auto" and comfy.get("url")):
        return ComfyUIFluxAdapter(comfy)
    if backend == "freecad" or (backend == "auto" and free.get("cmd")):
        return FreeCADAdapter(free)
    return DirectVLMInferAdapter()

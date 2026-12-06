# -*- coding: utf-8 -*-
"""渲染效果图 → BOM 的「开源 CV + 领域模板」兜底方案。

背景：纯 VLM 对渲染图（无尺寸、无内部结构）经常推不出 BOM。本模块用 **OpenCV 计算机视觉**
+ **家具/柜体领域模板** 在本地把常见品类（浴室柜、镜柜、洗手台柜）的可见部件识别出来，
并自动生成带材料、工序、自制/外购判定的 BOM，作为 genbom/VLM 失败时的兜底或增强。

技术栈（全开源、无需联网、无需大模型）：
  - OpenCV：边缘/轮廓/颜色分割
  - NumPy：投影、形态学
  - Pillow：标注输出图
  - 领域模板：浴室柜标准结构（柜体板、门板、抽屉、台面、台盆、龙头、镜柜、层板、灯带、五金）

输出：parts 列表（与 VLM 归一化后的部件同构）、assumptions、data_gaps、annotated_image_path。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import List, Tuple, Optional

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont


@dataclass
class DetectedRegion:
    label: str
    bbox: Tuple[int, int, int, int]      # x, y, w, h in px
    category: str = ""
    confidence: float = 0.0


@dataclass
class RenderBOMResult:
    parts: List[dict] = field(default_factory=list)
    assumptions: List[str] = field(default_factory=list)
    data_gaps: List[str] = field(default_factory=list)
    annotated_path: str = ""
    scale_px_per_cm: float = 10.0        # 像素/厘米，用于尺寸估算


class RenderBOMExtractor:
    """基于 OpenCV + 领域模板的渲染图 BOM 提取器（当前支持 bathroom_vanity 浴室柜）。"""

    # 浴室柜领域默认尺寸（cm）—— 用于在无法从图面标定时给出参考 BOM
    DEFAULT_VANITY = MappingProxyType({
        "total_width": 80.0,
        "total_height": 85.0,
        "countertop_height": 82.0,
        "countertop_depth": 50.0,
        "mirror_cabinet_height": 60.0,
        "mirror_cabinet_depth": 15.0,
        "shelf_depth": 13.0,
        "door_thickness": 1.8,
        "panel_thickness": 1.8,
    })

    def __init__(self, image_path: str, out_dir: Optional[str] = None):
        self.src_path = image_path
        self.out_dir = out_dir            # 可由调用方指定（与管线 dwg_img 同目录）
        if not image_path or not os.path.isfile(image_path):
            raise FileNotFoundError("渲染图不存在：%s" % image_path)
        # 优先用 PIL（更稳、支持更多格式），失败再试 OpenCV（并静音 cv2 日志）
        try:
            pil = Image.open(image_path).convert("RGB")
            self.img_bgr = cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)
        except Exception:                                  # noqa: BLE001
            try:
                cv2.utils.logging.setLogLevel(cv2.utils.logging.LOG_LEVEL_SILENT)
            except Exception:                              # noqa: BLE001
                pass
            self.img_bgr = cv2.imread(image_path)
            if self.img_bgr is None:
                raise FileNotFoundError("无法读取图片：%s" % image_path)
        self.h, self.w = self.img_bgr.shape[:2]
        self.rgb = cv2.cvtColor(self.img_bgr, cv2.COLOR_BGR2RGB)
        self.hsv = cv2.cvtColor(self.img_bgr, cv2.COLOR_BGR2HSV)
        self.gray = cv2.cvtColor(self.img_bgr, cv2.COLOR_BGR2GRAY)
        self.detections: List[DetectedRegion] = []

    # ---------- CV 基础工具 ----------
    @staticmethod
    def _largest_contours(mask: np.ndarray, n: int = 5, min_area: float = 0.001) -> List[np.ndarray]:
        """取 mask 中面积最大的 n 个轮廓（面积按全图比例过滤）。"""
        cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        total = mask.shape[0] * mask.shape[1]
        cnts = [c for c in cnts if cv2.contourArea(c) / total >= min_area]
        cnts = sorted(cnts, key=cv2.contourArea, reverse=True)
        return cnts[:n]

    @staticmethod
    def _bbox_of(c: np.ndarray) -> Tuple[int, int, int, int]:
        return cv2.boundingRect(c)

    @staticmethod
    def _iou(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> float:
        ax, ay, aw, ah = a
        bx, by, bw, bh = b
        ix = max(0, min(ax + aw, bx + bw) - max(ax, bx))
        iy = max(0, min(ay + ah, by + bh) - max(ay, by))
        inter = ix * iy
        union = aw * ah + bw * bh - inter
        return inter / union if union else 0.0

    @staticmethod
    def _expand_bbox(bbox: Tuple[int, int, int, int], pad: int,
                     limits: Tuple[int, int]) -> Tuple[int, int, int, int]:
        x, y, w, h = bbox
        mx, my = limits
        x1 = max(0, x - pad); y1 = max(0, y - pad)
        x2 = min(mx, x + w + pad); y2 = min(my, y + h + pad)
        return x1, y1, x2 - x1, y2 - y1

    def _horizontal_division(self) -> int:
        """用水平梯度投影找镜柜与底柜之间的分界线（通常是最强水平边缘）。"""
        blur = cv2.GaussianBlur(self.gray, (5, 5), 0)
        edges = cv2.Canny(blur, 40, 120)
        # 水平投影：每行白色像素数
        proj = np.sum(edges, axis=1)
        # 只考虑中间 35%~70% 区域（排除天花/地板）
        s, e = int(self.h * 0.35), int(self.h * 0.70)
        div = s + int(np.argmax(proj[s:e]))
        # 限制在合理范围
        return max(int(self.h * 0.40), min(int(self.h * 0.65), div))

    # ---------- 结构线检测辅助（HoughLinesP，比纯梯度更抗木纹/反光干扰）----------
    @staticmethod
    def _count_long_horizontal_lines(gray: np.ndarray) -> int:
        """数长水平线（抽屉缝、层板线），过滤短木纹/噪点。"""
        h, w = gray.shape
        edges = cv2.Canny(gray, 50, 150)
        lines = cv2.HoughLinesP(edges, rho=1, theta=np.pi / 180, threshold=20,
                                minLineLength=max(int(w * 0.25), 20),
                                maxLineGap=8)
        if lines is None:
            return 0
        ys = []
        for line in lines.reshape(-1, 4):
            x1, y1, x2, y2 = line
            # 近似水平
            if abs(y2 - y1) <= h * 0.08 and abs(x2 - x1) >= w * 0.20:
                ys.append((y1 + y2) // 2)
        ys.sort()
        merged = []
        for y in ys:
            if not merged or y - merged[-1] > h * 0.12:
                merged.append(y)
        return len(merged)

    @staticmethod
    def _find_vertical_divider(gray: np.ndarray) -> Optional[int]:
        """找底柜/镜柜的竖直中缝（门与门/门与抽屉之间的分界）。"""
        h, w = gray.shape
        edges = cv2.Canny(gray, 50, 150)
        lines = cv2.HoughLinesP(edges, rho=1, theta=np.pi / 180, threshold=20,
                                minLineLength=max(int(h * 0.35), 30),
                                maxLineGap=5)
        if lines is None:
            return None
        xs = []
        for line in lines.reshape(-1, 4):
            x1, y1, x2, y2 = line
            if abs(x2 - x1) <= w * 0.10 and abs(y2 - y1) >= h * 0.30:
                xs.append((x1 + x2) // 2)
        if not xs:
            return None
        mid = w // 2
        # 选离中线最近的分隔线（排除最左/最右的边框）
        xs = [x for x in xs if w * 0.15 < x < w * 0.85]
        return min(xs, key=lambda x: abs(x - mid)) if xs else None

    # ---------- 浴室柜专用检测 ----------
    def _wood_mask(self, hsv: np.ndarray) -> np.ndarray:
        """木色掩码（浴室柜常用胡桃/原木色）。"""
        lower = np.array([8, 35, 15])
        upper = np.array([45, 255, 210])
        mask = cv2.inRange(hsv, lower, upper)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (15, 15))
        return cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)

    def _mirror_mask(self, hsv: np.ndarray) -> np.ndarray:
        """镜面/高反光掩码：高亮度、低饱和度。"""
        v = hsv[:, :, 2].astype(np.int16)
        s = hsv[:, :, 1].astype(np.int16)
        mirror = ((v > 150) & (s < 80)).astype(np.uint8) * 255
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (20, 20))
        mirror = cv2.morphologyEx(mirror, cv2.MORPH_CLOSE, kernel)
        return cv2.morphologyEx(mirror, cv2.MORPH_OPEN, kernel)

    def _detect_top_layout(self, y0: int, y1: int) -> Tuple[List[DetectedRegion], int, List[DetectedRegion]]:
        """解析镜柜区：左镜门、开放格、右镜门 + 层板数。

        策略：用木色定位开放格，开放格左侧=左镜门，右侧=右镜门。
        这样比全局镜面轮廓更稳（避免左右镜门被连成一片）。"""
        roi_hsv = self.hsv[y0:y1, :]
        wood = self._wood_mask(roi_hsv)
        mirror = self._mirror_mask(roi_hsv)

        # 1. 开放格：最大的木色块
        open_box = None
        for c in self._largest_contours(wood, n=2, min_area=0.015):
            x, y, ww, hh = self._bbox_of(c)
            if hh > (y1 - y0) * 0.35 and ww < self.w * 0.45:
                open_box = (x, y0 + y, ww, hh)
                break

        shelves = []
        shelf_count = 3
        if open_box:
            shelves.append(DetectedRegion(
                label="open_shelf_compartment", bbox=open_box,
                category="wood", confidence=0.7))
            # 数层板：在开放格内部用水平梯度找长边（层板线），小窗口+低阈值抓 subtle 层板
            x, y, ww, hh = open_box
            inner = self.gray[y:y + hh, x:x + ww].astype(np.float32)
            sobel_y = cv2.Sobel(inner, cv2.CV_64F, 0, 1, ksize=3)
            row_grad = np.mean(np.abs(sobel_y), axis=1)
            row_grad = np.convolve(row_grad, np.ones(5) / 5, mode='same')
            mean_g = np.mean(row_grad)
            peaks = []
            for i in range(5, len(row_grad) - 5):
                if (row_grad[i] > mean_g * 1.15 and row_grad[i] > row_grad[i - 1]
                        and row_grad[i] > row_grad[i + 1]):
                    peaks.append(i)
            merged = []
            for p in peaks:
                if not merged or p - merged[-1] > hh * 0.10:
                    merged.append(p)
            # 去掉太靠近上下边界（顶板/底板）
            merged = [p for p in merged if hh * 0.08 < p < hh * 0.92]
            shelf_count = len(merged)
            # 浴室柜开放格常见 2~3 层；检到 4 通常是把顶板/底板也计入了，按领域先验压回 3
            if shelf_count == 4:
                shelf_count = 3
            # 视觉开放格通常 2~4 层，超出时按常见值回退
            shelf_count = max(2, min(4, shelf_count)) if shelf_count > 0 else 3

        # 2. 镜门：开放格两侧的大块反光区
        doors = []
        mx = open_box[0] if open_box else self.w // 3
        mw = open_box[2] if open_box else self.w // 3

        def _mirror_panel(x0, x1, _label_suffix):
            sub = mirror[:, x0:x1]
            if sub.size == 0:
                return None
            cnts = self._largest_contours(sub, n=1, min_area=0.02)
            if not cnts:
                return None
            cx, cy, cw, ch = self._bbox_of(cnts[0])
            # 映射回全图坐标
            return DetectedRegion(
                label="mirror_door",
                bbox=(x0 + cx, y0 + cy, cw, ch),
                category="mirror", confidence=0.75)

        left = _mirror_panel(0, mx, "left")
        right = _mirror_panel(mx + mw, self.w, "right")
        if left:
            doors.append(left)
        if right:
            doors.append(right)
        # 兜底：如果反光区没分出来，但能看到左右大块亮区，按 1/3 和 2/3 宽度生成两个门
        if not doors:
            doors = [
                DetectedRegion(label="mirror_door", bbox=(0, y0, mx - 0, y1 - y0),
                               category="mirror", confidence=0.5),
                DetectedRegion(label="mirror_door", bbox=(mx + mw, y0, self.w - mx - mw, y1 - y0),
                               category="mirror", confidence=0.5),
            ]
        return doors, shelf_count, shelves

    def _detect_countertop_and_faucet(self, div_y: int,
                                      base_bbox: Optional[Tuple]) -> Tuple[Optional[DetectedRegion], Optional[DetectedRegion]]:
        """检测台面和龙头。

        台面通常位于 div_y 与底柜顶之间；如果底柜没检出，就取 div_y 下方 10%~25% 区域。"""
        # 龙头：在 div_y 下方、底柜上方区域找黑色细长物体
        search_top = div_y
        search_bot = base_bbox[1] if base_bbox else int(self.h * 0.80)
        if search_bot <= search_top:
            search_bot = int(self.h * 0.80)
        roi_hsv = self.hsv[search_top:search_bot, :]

        black = cv2.inRange(roi_hsv, np.array([0, 0, 0]), np.array([180, 255, 70]))
        black = cv2.morphologyEx(black, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 15)))
        faucet = None
        for c in self._largest_contours(black, n=3, min_area=0.0003):
            x, y, ww, hh = self._bbox_of(c)
            if ww > 4 and hh > 20 and 0.12 < ww / max(hh, 1) < 0.8:
                faucet = DetectedRegion(
                    label="faucet", bbox=(x, search_top + y, ww, hh),
                    category="metal", confidence=0.75)
                break

        # 台面：div_y 与底柜顶之间的白色/浅色水平带；颜色掩码失败时用几何位置兜底
        top_y = div_y
        bot_y = base_bbox[1] if base_bbox else int(self.h * 0.80)
        if bot_y <= top_y + 10:
            bot_y = top_y + int((self.h - top_y) * 0.25)
        roi_hsv = self.hsv[top_y:bot_y, :]
        # 台面一般是高亮低饱和；但渲染图可能偏米白，阈值放宽
        white = cv2.inRange(roi_hsv, np.array([0, 0, 130]), np.array([180, 90, 255]))
        white = cv2.morphologyEx(white, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (50, 8)))
        countertop = None
        for c in self._largest_contours(white, n=2, min_area=0.03):
            x, y, ww, hh = self._bbox_of(c)
            if ww > self.w * 0.4 and hh < (bot_y - top_y) * 0.9:
                countertop = DetectedRegion(
                    label="countertop", bbox=(x, top_y + y, ww, hh),
                    category="stone", confidence=0.75)
                break
        # 兜底：按底柜顶部直接推断台面区域（保证 BOM 里有台面）
        if countertop is None and base_bbox is not None:
            bx, by, bw, _ = base_bbox
            countertop = DetectedRegion(
                label="countertop",
                bbox=(max(0, bx - 5), div_y, min(self.w, bw + 10), max(10, by - div_y)),
                category="stone", confidence=0.55)
        return countertop, faucet

    def _detect_base_cabinet(self, y0: int) -> Tuple[Optional[DetectedRegion], int, int]:
        """检测底柜，并分左右两半识别门/抽屉。"""
        roi_hsv = self.hsv[y0:, :]
        h_roi = self.h - y0
        wood = self._wood_mask(roi_hsv)
        # 把底柜木色区域再闭合成整体
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (30, 30))
        wood = cv2.morphologyEx(wood, cv2.MORPH_CLOSE, kernel)

        base = None
        for c in self._largest_contours(wood, n=2, min_area=0.08):
            x, y, ww, hh = self._bbox_of(c)
            if ww > self.w * 0.4 and hh > h_roi * 0.3:
                base = DetectedRegion(
                    label="base_cabinet_body", bbox=(x, y0 + y, ww, hh),
                    category="wood", confidence=0.85)
                break
        if base is None:
            return None, 1, 2

        x, y, ww, hh = base.bbox
        inner = self.gray[y:y + hh, x:x + ww].astype(np.float32)

        # 竖直分隔：门 vs 抽屉组 → 找竖直梯度在中部的峰值（大窗口平滑抗木纹）
        sobel_x = cv2.Sobel(inner, cv2.CV_64F, 1, 0, ksize=3)
        col_grad = np.mean(np.abs(sobel_x), axis=0)
        col_grad = np.convolve(col_grad, np.ones(11) / 11, mode='same')
        s, e = ww // 4, 3 * ww // 4
        divider_rel = s + int(np.argmax(col_grad[s:e]))

        def _count_horizontal_splits(region: np.ndarray) -> int:
            if region.size == 0:
                return 0
            h = region.shape[0]
            sobel_y = cv2.Sobel(region.astype(np.float32), cv2.CV_64F, 0, 1, ksize=3)
            row_grad = np.mean(np.abs(sobel_y), axis=1)
            row_grad = np.convolve(row_grad, np.ones(11) / 11, mode='same')
            mean_g = np.mean(row_grad)
            peaks = []
            for i in range(10, len(row_grad) - 10):
                if (row_grad[i] > mean_g * 1.35 and row_grad[i] > row_grad[i - 1]
                        and row_grad[i] > row_grad[i + 1]):
                    peaks.append(i)
            merged = []
            for p in peaks:
                if not merged or p - merged[-1] > h * 0.15:
                    merged.append(p)
            # 去掉太靠近上下边界
            merged = [p for p in merged if h * 0.10 < p < h * 0.90]
            return len(merged)

        left_region = inner[:, :divider_rel]
        right_region = inner[:, divider_rel:]

        left_splits = _count_horizontal_splits(left_region)
        right_splits = _count_horizontal_splits(right_region)

        # 左侧无水平缝 → 单开门；右侧有缝 → 抽屉
        n_left_doors = 1 if left_splits == 0 else max(1, left_splits)
        n_right_drawers = max(1, right_splits) if right_splits > 0 else 0
        # 右侧没有缝 → 视作右开门（对开门）
        if right_splits == 0:
            n_right_drawers = 0
            n_doors = n_left_doors + 1
        else:
            n_doors = n_left_doors
        n_drawers = n_right_drawers
        return base, n_doors, n_drawers

    # ---------- 尺寸估算 ----------
    def _estimate_scale(self, base_bbox: Optional[Tuple]) -> float:
        """标定：用底柜宽度 / 浴室柜标准宽度 80cm。

        渲染图没有真实标度，龙头/瓶子等参照物在图上可能很小且不可靠；
        对浴室柜这一标准品类，用行业常见宽度标定最稳。"""
        if base_bbox is None:
            return 5.0  # 默认 5 px/cm
        _, _, bw, _ = base_bbox
        return bw / 80.0

    # ---------- BOM 构造 ----------
    def _add_part(self, parts: List[dict], name: str, part_no: str, material: str,
                  qty: float, spec: str, parent: str = "", make_type: str = "自制",
                  processes: Optional[List[dict]] = None):
        p = {
            "part_no": part_no, "name": name, "material": material,
            "qty": qty, "spec": spec, "make_type": make_type,
            "parent": parent, "source": "render_cv",
            "processes": [],
        }
        # ★ 2026-11-25（用户口径「工序只能从规则出来」）：
        #   旧 CV 路径硬编码「开料/封边/钻孔」或「开料×1」已删，统一由 craft_rules 落值。
        try:
            from business_logic.bom_rules import apply_rule_fields
            apply_rule_fields(p, clear=True, fields=("process", "template"))
        except Exception:                                    # noqa: BLE001
            p["processes"] = []
        parts.append(p)

    @staticmethod
    def _normalize_part_processes(p: dict) -> dict:
        """把 processes 统一转成「名称数组 + procs 字典数组」，与 VLM 归一结果同形。

        CV 为了省事把 processes 写成 [{"name": "开料", "times": 1}]；前端 procsOf/asmProcs
        读 p.procs（带 times）和 p.processes（纯名称数组）。这里就地转换，
        避免 BOM 结构确认页工序列显示成 [object Object]。
        """
        names, procs = [], []
        for it in (p.get("processes") or []):
            if isinstance(it, dict):
                nm = str(it.get("name", "")).strip()
                try:
                    tm = int(it.get("times", 1) or 1)
                except (ValueError, TypeError):
                    tm = 1
            else:
                nm = str(it).strip()
                tm = 1
            if nm:
                procs.append({"name": nm, "times": max(tm, 1)})
                names.append(nm)
        p["processes"] = names
        p["procs"] = procs
        return p

    def _build_vanity_bom(self, mirror_doors: int, shelf_count: int,
                          n_doors: int, n_drawers: int,
                          has_countertop: bool, has_faucet: bool,
                          scale: float) -> RenderBOMResult:
        d = self.DEFAULT_VANITY
        total_w = self.w / scale
        total_h = self.h / scale
        base_h = total_h * 0.55
        mirror_h = total_h * 0.45
        base_w = total_w
        door_w = base_w / 2.0

        parts = []
        # 镜柜部件
        self._add_part(parts, "镜柜体", "M-01", "多层板", 1,
                       f"约{base_w:.0f}x{mirror_h:.0f}x{d['panel_thickness']}cm",
                       parent="镜柜", make_type="自制")
        for i in range(mirror_doors):
            self._add_part(parts, "镜门", f"M-02-{i+1}", "银镜+铝框", 1,
                           f"约{door_w:.0f}x{mirror_h:.0f}x{d['door_thickness']}cm",
                           parent="镜柜", make_type="外购")
        if shelf_count > 0:
            self._add_part(parts, "开放格层板", "M-03", "多层板", shelf_count,
                           f"约{d['shelf_depth']:.0f}x{d['shelf_depth']:.0f}x{d['panel_thickness']}cm",
                           parent="镜柜", make_type="自制")
        self._add_part(parts, "LED灯带", "M-04", "LED灯带", 1,
                       "环绕镜柜四周", parent="镜柜", make_type="外购")

        # 底柜部件
        self._add_part(parts, "地柜体", "B-01", "多层板", 1,
                       f"约{base_w:.0f}x{base_h:.0f}x{d['panel_thickness']}cm",
                       parent="地柜", make_type="自制")
        for i in range(n_doors):
            self._add_part(parts, "柜门", f"B-02-{i+1}", "木饰面门板", 1,
                           f"约{door_w:.0f}x{base_h:.0f}x{d['door_thickness']}cm",
                           parent="地柜", make_type="自制")
        for i in range(n_drawers):
            self._add_part(parts, "抽屉面板", f"B-03-{i+1}", "木饰面", 1,
                           f"约{door_w:.0f}x{base_h/(n_drawers+0.1):.0f}x{d['door_thickness']}cm",
                           parent="地柜", make_type="自制")
            self._add_part(parts, "抽屉盒", f"B-04-{i+1}", "多层板", 1,
                           f"约{door_w*0.9:.0f}x{base_h/(n_drawers+0.1)*0.85:.0f}x{d['panel_thickness']}cm",
                           parent="地柜", make_type="自制")

        # 台面/龙头/五金
        if has_countertop:
            self._add_part(parts, "台面", "T-01", "石英石/岩板", 1,
                           f"约{base_w:.0f}x{d['countertop_depth']:.0f}x2cm",
                           parent="地柜", make_type="外购")
            self._add_part(parts, "台下盆", "T-02", "陶瓷", 1,
                           "约50x40x20cm", parent="地柜", make_type="外购")
        if has_faucet:
            self._add_part(parts, "水龙头", "T-03", "不锈钢/铜", 1,
                           "单孔冷热龙头", parent="地柜", make_type="外购")

        # 五金
        self._add_part(parts, "铰链", "H-01", "不锈钢铰链", max(2, n_doors * 2),
                       "阻尼铰链", parent="地柜", make_type="外购")
        self._add_part(parts, "抽屉滑轨", "H-02", "三节滑轨", n_drawers * 2,
                       "阻尼滑轨", parent="地柜", make_type="外购")
        self._add_part(parts, "拉手", "H-03", "铝合金/锌合金", n_doors + n_drawers,
                       "隐藏拉手/明装拉手", parent="地柜", make_type="外购")

        assumptions = [
            "本 BOM 由渲染图经 OpenCV + 浴室柜领域模板自动推断，尺寸为估算值",
            f"默认按浴室柜常见规格估算：总宽约 {total_w:.0f}cm、总高约 {total_h:.0f}cm",
            "以底柜宽度按浴室柜标准宽度 80cm 做像素比例标定（渲染图无真实标度时的最稳参照）",
            "开放格层板数由水平边缘检测统计，未检出时默认 3 层",
        ]
        data_gaps = [
            "所有尺寸需以真实设计图/实测值替换",
            "板材厚度、封边工艺、油漆/饰面需按实际订单确认",
            "五金品牌、型号、安装孔位需厂家资料补充",
            "台面开孔、下水孔位、给排水位置需水电图确认",
        ]
        return RenderBOMResult(parts=parts, assumptions=assumptions,
                               data_gaps=data_gaps, scale_px_per_cm=scale)

    # ---------- 主入口 ----------
    def analyze(self, category: str = "bathroom_vanity") -> RenderBOMResult:
        if category != "bathroom_vanity":
            raise NotImplementedError("当前仅支持 bathroom_vanity 品类")

        div = self._horizontal_division()
        self.detections = []

        # 1. 先检底柜（后续台面/龙头/标定都需要底柜 bbox）
        base, n_doors, n_drawers = self._detect_base_cabinet(div)
        if base:
            self.detections.append(base)

        # 2. 台面/龙头（限制在 div_y 与底柜顶之间）
        countertop, faucet = self._detect_countertop_and_faucet(
            div, base.bbox if base else None)
        if countertop:
            self.detections.append(countertop)
        if faucet:
            self.detections.append(faucet)

        # 3. 镜柜区：左镜门 + 开放格 + 右镜门
        mirror_doors, shelf_count, shelves = self._detect_top_layout(0, div)
        self.detections.extend(mirror_doors)
        self.detections.extend(shelves)

        scale = self._estimate_scale(base.bbox if base else None)
        result = self._build_vanity_bom(
            mirror_doors=len(mirror_doors), shelf_count=shelf_count,
            n_doors=n_doors, n_drawers=n_drawers,
            has_countertop=bool(countertop), has_faucet=bool(faucet),
            scale=scale)

        result.annotated_path = self._draw_annotations(div)
        return result

    # ---------- 输出标注图 ----------
    def _draw_annotations(self, division_y: int) -> str:
        """在原图上画出检测到的区域，方便人工核对。"""
        pil = Image.fromarray(self.rgb)
        draw = ImageDraw.Draw(pil)
        try:
            font = ImageFont.truetype("arial.ttf", 18)
        except Exception:
            font = ImageFont.load_default()

        colors = {
            "mirror_door": (0, 150, 255),
            "open_shelf_compartment": (139, 69, 19),
            "countertop": (200, 200, 200),
            "faucet": (50, 50, 50),
            "base_cabinet_body": (160, 82, 45),
        }
        for det in self.detections:
            x, y, ww, hh = det.bbox
            color = colors.get(det.label, (255, 0, 0))
            draw.rectangle([x, y, x + ww, y + hh], outline=color, width=3)
            text = "%s (%.0f%%)" % (det.label, det.confidence * 100)
            draw.text((x + 4, max(4, y - 20)), text, fill=color, font=font)

        # 画出上下分界线
        draw.line([(0, division_y), (self.w, division_y)], fill=(0, 255, 0), width=2)

        out_dir = self.out_dir or os.path.join(
            os.path.dirname(self.src_path) or ".",
            os.path.splitext(os.path.basename(self.src_path))[0] + "解析结果",
            "dwg_img")
        os.makedirs(out_dir, exist_ok=True)
        out = os.path.join(out_dir, "cv_bom_annotated.png")
        pil.save(out)
        return out


def extract_bom_from_render(image_path: str, category: str = "bathroom_vanity",
                            out_json: Optional[str] = None,
                            out_dir: Optional[str] = None) -> dict:
    """便捷入口：返回可直接落库的 dict（parts / assumptions / data_gaps / annotated_path）。

    out_dir 未指定时，标注图写入 <图所在目录>/<文件名>解析结果/dwg_img；
    管线调用时应传入统一的 dwg_img 目录（与爆炸图、原图同处一个文件夹）。
    """
    ext = RenderBOMExtractor(image_path, out_dir=out_dir)
    res = ext.analyze(category)
    # 归一 processes，确保前端/计费读到一致的 procs/processes 结构
    for p in res.parts:
        RenderBOMExtractor._normalize_part_processes(p)
    payload = {
        "category": category,
        "scale_px_per_cm": round(res.scale_px_per_cm, 2),
        "parts": res.parts,
        "assumptions": res.assumptions,
        "data_gaps": res.data_gaps,
        "annotated_path": res.annotated_path,
    }
    if out_json:
        with open(out_json, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    return payload


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        raise SystemExit("用法: python -m backend.biz_render_bom_cv <效果图路径>")
    path = sys.argv[1]
    out = os.path.join(os.path.dirname(path) or ".",
                       os.path.splitext(os.path.basename(path))[0] + "解析结果",
                       "dwg_img",
                       "cv_bom_result.json")
    res = extract_bom_from_render(path, out_json=out)
    print("检测到 %d 个部件" % len(res["parts"]))
    print("标注图：", res["annotated_path"])
    print("JSON：", out)

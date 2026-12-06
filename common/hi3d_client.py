# -*- coding: utf-8 -*-
"""hi3d_client —— 图生3D / BOM增强 客户端（provider 适配层，provider-agnostic）。

把「一张/多张图 → 高保真 3D 网格(glb)」或「BOM 盒规格 → 带造型网格(glb)」接入
CAD→BOM 的示意图 / 三维模型链路，与确定性 m3d 盒模型并排对比展示。

★ 2026-10-28 用户口径：「Hi3D 如果需要密钥就找平替」。
   故默认 provider = **procedural**（本地、零密钥、零 GPU、trimesh 已装），
   真正的「免费平替」链路；腾讯云 hi3d（需密钥）降为可选。
   另有 triposr（本地开源图生3D，Apache-2.0，免密钥，需装包+GPU）作为升级路径。

Provider 一览
-------------
  procedural    （默认）本地 BOM 增强：盒规格 → 带门板/边框造型的 trimesh 网格。零密钥零GPU。
  triposr       （平替升级）本地开源图生3D：输入渲染图 → 真实 AI 网格。免密钥，但需 pip install triposr + 权重 + GPU。
  mock          自测占位：生成一个标准单位门扇盒 glb，证明「输入 → glb → 预览」编排链路通畅。
  tencent_hi3d  （可选）腾讯云 hi3d-3.0/2.1 图生3D，流程 API Key→Token→CreateTask→轮询→下载。**需密钥**。

配置（config_app.json → hi3d 段 + config_overlay.json → hi3d 段；env 最高优先级）
--------------------------------------------------------------------------------
  enabled        bool      是否启用（false 时非 mock/triposr/procedural 直接报错）
  provider       str       procedural | triposr | mock | tencent_hi3d
  base_url       str       （tencent_hi3d 用）
  api_key        str       （tencent_hi3d 用，真值只落 config_overlay.json，gitignored）
  api_key_env    str       CAD_BOM_HI3D_KEY
  base_url_env   str       CAD_BOM_HI3D_URL
  model          str       hi3d-3.0
  timeout/retries/retry_delay
  poll_interval/max_poll
环境变量：CAD_BOM_HI3D_URL / CAD_BOM_HI3D_KEY / CAD_BOM_HI3D_MODEL
"""

import io
import json
import os
import sys
import time

import urllib.error
import urllib.request

# 允许直接 `python common/hi3d_client.py` 运行
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

HERE = os.path.dirname(os.path.abspath(__file__))
VENDOR = os.path.join(os.path.dirname(HERE), "web", "vendor")
OUT = os.path.join(os.path.dirname(HERE), "outputs", "hi3d")  # hi3d 默认产物目录


# ---------------------------------------------------------------- 几何工具
def _shaded(color, k):
    """把 0xRRGGBB 按系数 k 调暗，返回 (r,g,b,255) 数组。"""
    return [int(((color >> 16) & 255) * k), int(((color >> 8) & 255) * k),
            int((color & 255) * k), 255]


_LEAF_WORDS = ("门扇", "门芯", "leaf", "扇")
_FRAME_WORDS = ("套", "框", "竖板", "横板", "门档", "套线", "梃", "帽头", "线条")


def _is_leaf(name):
    """门扇/门芯 判定：含 leaf 词且不含 框/套/竖板 等门框词（避免把门套当门扇挤出造型）。"""
    n = (name or "").lower()
    if any(w in n for w in _FRAME_WORDS):
        return False
    return any(w in name for w in _LEAF_WORDS)


def _extrude_shapely(poly, thick, color, np, trimesh):
    """挤出 shapely Polygon（支持带孔 interior）→ 局部帧 mesh（X=宽, Y=高, Z=厚度, 居中）。

    返回 (mesh, ok)。失败 → (None, False)。trimesh.extrude_polygon 内部走 earcut，
    支持多边形挖孔（门芯板造型线脚 = 外框 Polygon 挖内圈）。
    """
    try:
        from trimesh.creation import extrude_polygon
        if not poly.is_valid:
            poly = poly.buffer(0)
        if poly.is_empty or poly.area < 1e-3:
            return None, False
        m = extrude_polygon(poly, height=float(thick))
        zb = m.bounding_box.bounds
        m.apply_translation(-(zb[0] + zb[1]) / 2.0)          # 中心原点
        m.visual.face_colors = np.array(_shaded(color, 1.0), dtype=np.uint8)
        return m, True
    except Exception:                                         # noqa: BLE001
        return None, False


def _extrude_profile_local(profile, thick, color, np, trimesh):
    """把 2D 点序轮廓转 shapely Polygon 后挤出。返回 (mesh, ok)。"""
    try:
        from shapely.geometry import Polygon
        poly = Polygon([(float(x), float(y)) for x, y in profile])
        return _extrude_shapely(poly, thick, color, np, trimesh)
    except Exception:                                         # noqa: BLE001
        return None, False


def _align_to_thin(mesh, thin_axis, np, trimesh):
    """把局部帧的 Z(厚度轴) 对齐到 size 的 thin_axis（0/1/2）。"""
    if thin_axis == 1:                                       # Z → Y
        import trimesh.transformations as tf
        mesh.apply_transform(tf.rotation_matrix(np.pi / 2.0, [1, 0, 0]))
    elif thin_axis == 0:                                     # Z → X
        import trimesh.transformations as tf
        mesh.apply_transform(tf.rotation_matrix(np.pi / 2.0, [0, 1, 0]))
    # thin_axis == 2：Z 已是厚度轴，无需旋转


class Hi3dError(RuntimeError):
    """网络 / HTTP / 业务失败统一异常，便于上层一次性捕获并翻译成人话。"""


# ---------------------------------------------------------------- 配置
def _env(*names):
    """按顺序取第一个非空环境变量。"""
    for n in names:
        v = os.environ.get(n)
        if v is not None and str(v).strip() != "":
            return str(v).strip()
    return ""


def _cfg():
    """读取 hi3d 配置段（config_app.json[hi3d] 合并 config_overlay.json[hi3d]）。

    缺失时返回 {}，绝不抛——配置问题不能拖垮服务。env 优先级最高。
    """
    cfg = {}
    try:
        from common.app_config import load_app_config
        ac = load_app_config() or {}
        if isinstance(ac.get("hi3d"), dict):
            cfg.update(ac["hi3d"])
    except Exception:                                            # noqa: BLE001
        pass
    try:
        from common.config_overlay import read_overlay
        ov = read_overlay(os.path.join(_ROOT, "config_overlay.json"))
        if isinstance(ov.get("hi3d"), dict):
            cfg.update(ov["hi3d"])
    except Exception:                                            # noqa: BLE001
        pass
    # env 覆盖（仅当非空）
    u = _env(cfg.get("base_url_env") or "CAD_BOM_HI3D_URL")
    if u:
        cfg["base_url"] = u
    k = _env(cfg.get("api_key_env") or "CAD_BOM_HI3D_KEY")
    if k:
        cfg["api_key"] = k
    m = _env("CAD_BOM_HI3D_MODEL")
    if m:
        cfg["model"] = m
    if not cfg.get("provider"):
        cfg["provider"] = "procedural"
    return cfg


def _vendor(name):
    """读取 web/vendor 下的静态资源（three.min.js / OrbitControls.js）。"""
    p = os.path.join(VENDOR, name)
    if os.path.isfile(p):
        with io.open(p, "r", encoding="utf-8") as f:
            return f.read()
    return ""


# ---------------------------------------------------------------- 底层 HTTP
def _decode(raw):
    for enc in ("utf-8", "utf-8-sig", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _post_json(url, payload, headers=None, cfg=None, timeout=None, retries=None):
    cfg = cfg or {}
    timeout = float(timeout if timeout is not None else (cfg.get("timeout") or 60))
    retries = int(retries if retries is not None else (cfg.get("retries") or 3))
    delay = float(cfg.get("retry_delay") or 1.0)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    hdrs = {"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    last = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(_decode(resp.read()))
        except urllib.error.HTTPError as e:
            txt = _safe_read(e)
            if e.code == 401:
                raise Hi3dError("认证失败（401）：请检查 hi3d api_key") from e
            last = Hi3dError("HTTP %s %s：%s" % (e.code, e.reason, (txt or "")[:300]))
            if e.code < 500 and e.code != 429:
                raise last from e
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last = Hi3dError("网络错误：%s: %s" % (type(e).__name__, e))
        if attempt < retries:
            time.sleep(delay * (attempt + 1))
    raise last or Hi3dError("调用失败（未知原因）")


def _get_bytes(url, headers=None, cfg=None, timeout=None, retries=None):
    cfg = cfg or {}
    timeout = float(timeout if timeout is not None else (cfg.get("timeout") or 120))
    retries = int(retries if retries is not None else (cfg.get("retries") or 3))
    delay = float(cfg.get("retry_delay") or 1.0)
    hdrs = {}
    if headers:
        hdrs.update(headers)
    last = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=hdrs, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            txt = _safe_read(e)
            if e.code == 401:
                raise Hi3dError("认证失败（401）：请检查 hi3d api_key") from e
            last = Hi3dError("HTTP %s %s：%s" % (e.code, e.reason, (txt or "")[:300]))
            if e.code < 500 and e.code != 429:
                raise last from e
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last = Hi3dError("网络错误：%s: %s" % (type(e).__name__, e))
        if attempt < retries:
            time.sleep(delay * (attempt + 1))
    raise last or Hi3dError("下载失败（未知原因）")


def _safe_read(e):
    try:
        return _decode(e.read())
    except Exception:                                          # noqa: BLE001
        return ""


# ---------------------------------------------------------------- Provider 抽象
class _Provider:
    name = ""

    def submit(self, images, cfg, meta):
        raise NotImplementedError

    def wait(self, task, cfg, cancel_event, progress):
        raise NotImplementedError

    def fetch(self, result, out_glb, cfg):
        raise NotImplementedError

    # procedural / triposr 不走 图→任务 模式，直接实现 generate
    def generate(self, images, boxes, out_glb, cfg, title, cancel_event, progress):
        raise NotImplementedError


# ============================================================= 本地：procedural
class _ProceduralProvider(_Provider):
    """（默认）本地 BOM 增强：**轮廓挤出 + 轻量造型**，零密钥零 GPU、低内存。

    ★ 关键技术（2026-10-28，算法工程师视角，可行性/资源优先）：
      ① 轮廓挤出（Profile Extrusion）：门扇若有真实 2D 轮廓（含弧顶/异形，取自
         示意图/图纸闭合轮廓 outline_pts），用 shapely+trimesh 把轮廓沿厚度方向挤出，
         得到与图面一致的异形门扇——直接补齐「门弧度」缺失，且完全本地、零算力开销。
      ② 轻量造型（Panel/Bevel/五金占位）：门扇正面加居中造型板、门套保持型材感，
         锁孔/合页用细圆柱体轻量占位；全部**几何体叠加、零 CSG 布尔**，避免重计算。
    ⚠ 不采用重 diffusion 图生3D（TripoSR/Zero123）：需 GPU+权重+分钟级推理，
      本机不可行/不经济，仅留薄适配层待 GPU 环境。
    """
    name = "procedural"

    def generate(self, images, boxes, out_glb, cfg, title, cancel_event, progress):
        try:
            import numpy as np
            import trimesh
        except Exception as e:                                       # noqa: BLE001
            raise Hi3dError("procedural 需要 trimesh/numpy（项目应已安装）：%s" % e)
        if not boxes:
            raise Hi3dError("procedural 需要 boxes（BOM 盒规格），未提供")
        if progress:
            progress(10, "procedural：轮廓挤出 + 帧门造型")
        scene = trimesh.Scene()
        gi = 0
        for i, p in enumerate(boxes):
            size = [float(x) for x in p["size"][:3]]
            pos = [float(x) for x in p["pos"][:3]]
            color = int(str(p.get("color", "#b08d57")).lstrip("#"), 16)
            name = str(p.get("name") or ("P%03d" % i))
            # —— 关键技术①：有真实轮廓(profile/outline) → 挤出异形门扇；否则长方体
            mesh = self._leaf_from_profile(trimesh, np, p, size, color, name)
            if mesh is None:
                mesh = self._base_box(trimesh, np, size, color)
            # —— 关键技术②：帧门造型。有真实门扇轮廓 → 用真实门芯板/五金；
            #    都没有（纯平板门，如混油木饰面门）→ 不加假造型板；无轮廓的通用盒 → _detail 兜底。
            is_leaf = _is_leaf(name)
            has_outline = bool(p.get("profile") or p.get("outline"))
            if is_leaf and has_outline:
                extras = self._frame_door_extras(trimesh, np, p, size, color, name)
            else:
                extras = self._detail(trimesh, np, mesh, size, color, name)
            # 摆位：整组（门扇+内嵌板+五金）union 中心对齐 pos（与 m3d box 摆位一致）
            part_meshes = [mesh] + extras
            union = trimesh.util.concatenate(part_meshes)
            center = union.bounding_box.center_mass
            shift = np.asarray(pos, dtype=float) - center
            for m in part_meshes:
                m.apply_translation(shift)
                gname = "geo_%d" % gi
                gi += 1
                scene.add_geometry(m, node_name="%02d_%s" % (i, name),
                                   geom_name=gname)
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("用户取消")
        if progress:
            progress(70, "procedural：导出 GLB")
        scene.export(out_glb)
        if progress:
            progress(100, "完成（procedural）")
        return out_glb

    @staticmethod
    def _base_box(trimesh, np, size, color):
        m = trimesh.creation.box(extents=size)
        m.visual.face_colors = np.array(_shaded(color, 1.0), dtype=np.uint8)
        return m

    @staticmethod
    def _leaf_from_profile(trimesh, np, p, size, color, name):
        """关键技术①：用真实 2D 轮廓(profile/outline)挤出异形门扇（含弧顶/弧度）。
        无轮廓 / 非门扇 / 失败 → None。"""
        prof = p.get("profile") or p.get("outline")
        if not prof or len(prof) < 3:
            return None
        if not _is_leaf(name):
            return None
        thin_axis = int(np.argmin(np.asarray(size, dtype=float)))   # 厚度方向
        m, ok = _extrude_profile_local(prof, float(size[thin_axis]), color, np, trimesh)
        if not ok or m is None:
            return None
        _align_to_thin(m, thin_axis, np, trimesh)
        return m

    @staticmethod
    def _frame_door_extras(trimesh, np, p, size, color, name):
        """关键技术②b：用真实门芯板轮廓 + 五金占位做帧门造型（零 CSG）。

        · 门芯板(panel_profile)：内嵌多边形挤出成薄板，前表面比门扇前表面凸 1mm →
          形成「外框 + 内嵌板」的层次（木饰面门标准 5-piece / 平板嵌板外观），不靠布尔。
        · 五金(hardware)：沿厚度轴的细圆柱，放在门扇相对坐标 (x,y) 前表面，作合页/锁孔占位。
        返回附加几何列表（空列表 → 由 _detail 兜底）。
        """
        out = []
        thin = min(size)
        if thin < 6.0:
            return out
        thin_axis = int(np.argmin(np.asarray(size, dtype=float)))
        D = float(size[thin_axis])
        # —— 门芯板：复刻真实嵌板外形
        pp = p.get("panel_profile")
        if pp and len(pp) >= 3:
            pt = max(6.0, D * 0.5)
            pm, ok = _extrude_profile_local(pp, pt, color, np, trimesh)
            if ok and pm is not None:
                zb = pm.bounding_box.bounds
                t = float(zb[1][2] - zb[0][2])
                cur_cz = float((zb[0][2] + zb[1][2]) / 2.0)
                target_cz = (D / 2.0 + 1.0) - t / 2.0          # 前表面凸 1mm
                pm.apply_translation([0.0, 0.0, target_cz - cur_cz])
                pm.visual.face_colors = np.array(_shaded(color, 0.78), dtype=np.uint8)
                _align_to_thin(pm, thin_axis, np, trimesh)
                out.append(pm)
            # —— 造型线 / 浮雕：门芯板外围一圈凸起线脚（外框 Polygon 挖内圈，零 CSG）。
            #    经典 5-piece / 平板嵌板门：外框(门扇) + 内嵌板 + 板边一圈线脚，层次清晰。
            try:
                from shapely.geometry import Polygon
                outer = Polygon([(float(x), float(y)) for x, y in pp])
                if outer.is_valid and outer.area > 1e-2:
                    inner = outer.buffer(-14.0)          # 内缩 14mm 得线脚宽度
                    if (not inner.is_empty) and inner.geom_type == "Polygon" \
                            and inner.area > 1e-2:
                        ring = outer.difference(inner)   # 环形线脚（带孔）
                        if (not ring.is_empty) and ring.geom_type == "Polygon":
                            rm, ok = _extrude_shapely(ring, 3.0, color, np, trimesh)
                            if ok and rm is not None:
                                zb = rm.bounding_box.bounds
                                rt = float(zb[1][2] - zb[0][2])
                                cur_cz = float((zb[0][2] + zb[1][2]) / 2.0)
                                target_cz = (D / 2.0 + 2.5) - rt / 2.0   # 略高于门芯板
                                rm.apply_translation([0.0, 0.0, target_cz - cur_cz])
                                rm.visual.face_colors = np.array(
                                    _shaded(color, 0.70), dtype=np.uint8)
                                _align_to_thin(rm, thin_axis, np, trimesh)
                                out.append(rm)
            except Exception:                              # noqa: BLE001
                pass
        # —— 五金：合页 / 锁孔圆柱占位
        # 注意：hardware 的 (x,y) 由 door_geometry 产出，已是「门扇局部中心坐标」
        # （x,y 相对门扇中心，X∈[-w/2,w/2]、Y∈[-h/2,h/2]），与 leaf mesh 局部帧一致，直接用量。
        for hwi in (p.get("hardware") or []):
            try:
                x = float(hwi.get("x", 0.0))
                y = float(hwi.get("y", 0.0))
                r = max(8.0, float(hwi.get("r", 12.0)))
                ch = D * 1.15
                cyl = trimesh.creation.cylinder(radius=r, height=ch, sections=14)
                cb = cyl.bounding_box.bounds
                cur_c = (np.asarray(cb[0]) + np.asarray(cb[1])) / 2.0
                # 局部帧：圆柱默认沿 Z(厚度) → 直接平移到 (x, y, 前表面+1)
                target = np.array([x, y, D / 2.0 + 1.0], dtype=float)
                cyl.apply_translation(target - cur_c)
                cyl.visual.face_colors = np.array([110, 112, 120, 255], dtype=np.uint8)
                _align_to_thin(cyl, thin_axis, np, trimesh)
                out.append(cyl)
            except Exception:                                  # noqa: BLE001
                pass
        return out

    @staticmethod
    def _detail(trimesh, np, mesh, size, color, name):
        """兜底轻量造型——门扇居中造型板 + 锁孔圆柱占位（无真实门芯板时）。零 CSG。"""
        out = []
        if not _is_leaf(name):
            return out
        thin = min(size)
        if thin < 6.0:
            return out
        ext = np.asarray(mesh.bounding_box.extents, dtype=float)
        ctr = (np.asarray(mesh.bounding_box.bounds[0]) + np.asarray(mesh.bounding_box.bounds[1])) / 2.0
        thin_axis = int(np.argmin(ext))
        inset = ext * 0.82
        panel = trimesh.creation.box(extents=inset.tolist())
        panel.visual.face_colors = np.array(_shaded(color, 0.85), dtype=np.uint8)
        pc = (np.asarray(panel.bounding_box.bounds[0]) + np.asarray(panel.bounding_box.bounds[1])) / 2.0
        off = ctr.copy()
        off[thin_axis] = ctr[thin_axis] + thin * 0.5 * 0.6
        panel.apply_translation(off - pc)
        out.append(panel)
        cyl_r = max(thin * 0.25, 12.0)
        cyl_h = thin * 1.1
        lock = trimesh.creation.cylinder(radius=cyl_r, height=cyl_h, sections=16)
        lock.visual.face_colors = np.array([120, 120, 130, 255], dtype=np.uint8)
        if thin_axis == 1:
            import trimesh.transformations as tf
            lock.apply_transform(tf.rotation_matrix(np.pi / 2.0, [1, 0, 0]))
        elif thin_axis == 0:
            import trimesh.transformations as tf
            lock.apply_transform(tf.rotation_matrix(np.pi / 2.0, [0, 1, 0]))
        lc = ctr.copy()
        others = [k for k in range(3) if k != thin_axis]
        lc[others[0]] = ctr[others[0]] + ext[others[0]] * 0.42
        lc[others[1]] = ctr[others[1]]
        lc2 = (np.asarray(lock.bounding_box.bounds[0]) + np.asarray(lock.bounding_box.bounds[1])) / 2.0
        lock.apply_translation(lc - lc2)
        out.append(lock)
        return out


# ============================================================= 本地：triposr（平替升级）
class _TripoSRProvider(_Provider):
    """本地开源图生3D（Stability AI TripoSR，Apache-2.0，免密钥）。

    真正的「图片 → 高保真网格」平替。需：pip install triposr + 下载权重 + GPU（CPU 极慢）。
    适配层懒导入，未安装时给出明确安装指引，不拖垮服务。
    """
    name = "triposr"

    def generate(self, images, boxes, out_glb, cfg, title, cancel_event, progress):
        if not images:
            raise Hi3dError("triposr 需要输入图（渲染的示意图/门立面 PNG）")
        try:
            import triposr  # noqa: F401
        except Exception:                                           # noqa: BLE001
            raise Hi3dError(
                "triposr 未安装。免密钥平替步骤：pip install triposr，"
                "并按官方说明下载权重（需 GPU；CPU 不可用/极慢）")
        if progress:
            progress(10, "triposr：加载图像")
        try:
            from PIL import Image
        except Exception as e:                                     # noqa: BLE001
            raise Hi3dError("triposr 需要 Pillow：%s" % e)
        img = Image.open(images[0]).convert("RGB")
        if progress:
            progress(30, "triposr：推理（本地 GPU）")
        # 真实推理入口随 triposr 版本不同（sfm / runner）；此处留出唯一调用点
        try:
            mesh = triposr.run(img)  # 用户按实际 triposr 版本替换此行
        except Exception as e:                                       # noqa: BLE001
            raise Hi3dError("triposr 推理失败（请核对本地 triposr 版本调用方式）：%s" % e)
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("用户取消")
        if progress:
            progress(80, "triposr：导出 GLB")
        mesh.export(out_glb)
        if progress:
            progress(100, "完成（triposr）")
        return out_glb


# ============================================================= 自测：mock
class _MockProvider(_Provider):
    """自测占位：生成一个标准门扇盒 glb，证明「输入 → glb → 预览」编排链路通畅。"""
    name = "mock"

    def generate(self, images, boxes, out_glb, cfg, title, cancel_event, progress):
        try:
            import numpy as np
            import trimesh
        except Exception as e:                                       # noqa: BLE001
            raise Hi3dError("mock 需要 trimesh/numpy：%s" % e)
        W, D, H = 800.0, 40.0, 2330.0
        res = {
            "name": title or "Hi3D-Mock",
            "spec": {"W": W, "D": D, "H": H},
            "parts": [{"group": "门扇", "name": "门扇-1", "material": "混油多层板",
                       "color": 0xb08d57, "size": [W, D, H],
                       "pos": [W / 2.0, D / 2.0, H / 2.0]}],
        }
        try:
            from frontend import biz_3d_reconstruct as m3d
            r = m3d.导出GLB(res, out_glb, use_draco=False, gzip_out=False)
            return r.get("glb") or out_glb
        except Exception:                                           # noqa: BLE001
            # 回落：直接用 trimesh 造盒
            m = trimesh.creation.box(extents=[W, D, H])
            m.visual.face_colors = np.array([0xb0, 0x8d, 0x57, 255], dtype=np.uint8)
            m.export(out_glb)
            return out_glb


# ============================================================= 可选：腾讯云 hi3d（需密钥）
class _TencentHi3dProvider(_Provider):
    """（可选）腾讯云 hi3d-3.0/2.1 图生3D，流程 API Key→Token→CreateTask→轮询→下载。

    ⚠ 需密钥，非默认。URL/字段按公开文档实现，若与实际端点不同，改下方常量即可。
    """
    name = "tencent_hi3d"
    TOKEN_URL = "{base}/api/v1/auth/token"        # TODO 按实际端点核对
    TASK_URL = "{base}/api/v1/tasks"              # TODO
    STATUS_URL = "{base}/api/v1/tasks/{task_id}"  # TODO

    def _token(self, cfg):
        url = self.TOKEN_URL.format(base=(cfg.get("base_url") or "").rstrip("/"))
        r = _post_json(url, {"api_key": cfg.get("api_key") or ""}, cfg=cfg)
        tok = (r.get("token") or r.get("data", {}).get("token")
               or r.get("access_token") or "")
        if not tok:
            raise Hi3dError("获取 hi3d token 失败：%s" % json.dumps(r, ensure_ascii=False)[:200])
        return tok

    def submit(self, images, cfg, meta):
        token = self._token(cfg)
        url = self.TASK_URL.format(base=(cfg.get("base_url") or "").rstrip("/"))
        # 多视图：把每张图按 file 字段上传；单视图只传第一张
        fields = {"model": cfg.get("model") or "hi3d-3.0"}
        files = [("image", open(images[0], "rb"))]
        hdrs = {"Authorization": "Bearer %s" % token}
        # TODO: 端点若要求 multipart 不同字段名，改这里
        data = _post_multipart(url, fields, files, headers=hdrs, cfg=cfg)
        tid = (data.get("task_id") or data.get("data", {}).get("task_id")
               or data.get("id") or "")
        if not tid:
            raise Hi3dError("提交 hi3d 任务未返回 task_id：%s" % json.dumps(data, ensure_ascii=False)[:200])
        return {"task_id": tid, "state": "pending"}

    def wait(self, task, cfg, cancel_event, progress):
        tid = task["task_id"]
        url = self.STATUS_URL.format(base=(cfg.get("base_url") or "").rstrip("/"), task_id=tid)
        token = self._token(cfg)
        hdrs = {"Authorization": "Bearer %s" % token}
        interval = float(cfg.get("poll_interval") or 3.0)
        max_poll = int(cfg.get("max_poll") or 120)
        for _ in range(max_poll):
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("用户取消")
            r = _get_json(url, hdrs, cfg)
            st = str(r.get("state") or r.get("status") or r.get("data", {}).get("state") or "")
            if progress:
                progress(min(95, 10 + _ * 80 // max(1, max_poll)), "hi3d 轮询：%s" % st)
            if st.lower() in ("succeeded", "success", "done", "completed"):
                return {"state": "succeeded",
                        "url": r.get("result_url") or r.get("url")
                        or r.get("data", {}).get("result_url")}
            if st.lower() in ("failed", "error"):
                raise Hi3dError("hi3d 任务失败：%s" % json.dumps(r, ensure_ascii=False)[:200])
            time.sleep(interval)
        raise Hi3dError("hi3d 轮询超时（%d 次）" % max_poll)

    def fetch(self, result, out_glb, cfg):
        url = result.get("url")
        if not url:
            raise Hi3dError("hi3d 完成但未返回结果下载地址")
        data = _get_bytes(url, cfg=cfg)
        with io.open(out_glb, "wb") as f:
            f.write(data)
        return out_glb


def _post_multipart(url, fields, files, headers=None, cfg=None, timeout=None, retries=None):
    """极简 multipart/form-data POST（用于上传图片）。返回解析后的 dict。"""
    import uuid as _uuid
    cfg = cfg or {}
    boundary = "----hi3d_%s" % _uuid.uuid4().hex
    parts = []
    for k, v in (fields or {}).items():
        parts.append(("--%s" % boundary).encode())
        parts.append(('Content-Disposition: form-data; name="%s"\r\n\r\n' % k).encode())
        parts.append(("%s\r\n" % v).encode())
    for name, fp in files:
        data = fp.read() if hasattr(fp, "read") else open(fp, "rb").read()
        parts.append(("--%s" % boundary).encode())
        parts.append(('Content-Disposition: form-data; name="%s"; filename="img.png"\r\n' % name).encode())
        parts.append(b"Content-Type: image/png\r\n\r\n")
        parts.append(data)
        parts.append(b"\r\n")
    parts.append(("--%s--\r\n" % boundary).encode())
    body = b"".join(parts)
    hdrs = {"Content-Type": "multipart/form-data; boundary=%s" % boundary}
    if headers:
        hdrs.update(headers)
    last = None
    for attempt in range((retries or 3) + 1):
        req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout or 60) as resp:
                return json.loads(_decode(resp.read()))
        except urllib.error.HTTPError as e:
            txt = _safe_read(e)
            if e.code == 401:
                raise Hi3dError("认证失败（401）：请检查 hi3d api_key") from e
            last = Hi3dError("HTTP %s %s：%s" % (e.code, e.reason, (txt or "")[:300]))
            if e.code < 500 and e.code != 429:
                raise last from e
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last = Hi3dError("网络错误：%s: %s" % (type(e).__name__, e))
        time.sleep(1.0 * (attempt + 1))
    raise last or Hi3dError("multipart 上传失败")


def _get_json(url, headers, cfg):
    return json.loads(_decode(_get_bytes(url, headers=headers, cfg=cfg)))


# ---------------------------------------------------------------- 注册表
_PROVIDERS = {
    "procedural": _ProceduralProvider(),
    "triposr": _TripoSRProvider(),
    "mock": _MockProvider(),
    "tencent_hi3d": _TencentHi3dProvider(),
}


# ---------------------------------------------------------------- 对外入口
def generate(images=None, boxes=None, out_glb=None, title=None, provider=None,
             cfg=None, cancel_event=None, progress=None, timeout=None):
    """图生3D / BOM增强 总入口。

    参数
    ----
    images   list[str]  输入图路径（triposr / tencent_hi3d 用；可空）
    boxes    list[dict] BOM 盒规格（procedural 用；每项 size/pos/color/name）
    out_glb  str        输出 glb 路径（必填）
    title    str        模型标题
    provider str        覆盖配置里的 provider
    cfg      dict       覆盖配置
    cancel_event threading.Event  取消信号
    progress callable(pct, stage) 进度回调
    返回
    ----
    dict{ok, glb, provider, title}
    """
    cfg = _cfg() if cfg is None else (cfg or {})
    provider = provider or cfg.get("provider") or "procedural"
    p = _PROVIDERS.get(provider)
    if p is None:
        raise Hi3dError("未知 hi3d provider: %s（可选：%s）"
                        % (provider, "/".join(_PROVIDERS)))
    if not out_glb:
        raise Hi3dError("out_glb 必填")
    images = [i for i in (images or []) if i and os.path.isfile(i)]
    boxes = boxes or []
    # 启用校验：mock/procedural/triposr 不强制 enabled（本地免密钥）；tencent 需 enabled
    if provider == "tencent_hi3d" and not cfg.get("enabled"):
        raise Hi3dError("tencent_hi3d 需密钥，且需在 config_overlay.json 的 /hi3d/enabled=true")
    if progress:
        progress(2, "Hi3D 启动（%s）" % provider)
    final = p.generate(images, boxes, out_glb, cfg, title, cancel_event, progress)
    if not final or not os.path.isfile(final):
        raise Hi3dError("Hi3D 未产出 glb：%s" % final)
    return {"ok": True, "glb": final, "provider": provider, "title": title}


# ---------------------------------------------------------------- DXF → 帧门 便捷入口
def generate_from_dxf(dxf_path, out_glb=None, title=None, provider=None, cfg=None,
                      thickness=42.0, cancel_event=None, progress=None):
    """DXF/DWG → 帧门 3D（procedural）：抽门扇+门芯板+五金 → 轮廓挤出 → GLB。

    直接把用户的门单图纸（如 26040272 木饰面门单 .dwg/.dxf）转成带「外框+内嵌板+五金」
    的 3D 网格，全程本地、零密钥、零 GPU、可离线复现。返回同 generate() 的 dict，
    并附 leaves_n / boxes_n。
    """
    try:
        from common.door_geometry import extract_door_leaves, door_leaves_to_boxes
    except Exception:                                            # noqa: BLE001
        try:
            from door_geometry import extract_door_leaves, door_leaves_to_boxes
        except Exception as e:                                   # noqa: BLE001
            raise Hi3dError("door_geometry 模块缺失：%s" % e)
    if not dxf_path or not os.path.isfile(dxf_path):
        raise Hi3dError("dxf_path 不存在：%s" % dxf_path)
    leaves = extract_door_leaves(dxf_path, thickness=thickness)
    if not leaves:
        raise Hi3dError("DXF 未识别到门扇轮廓（矩形配对失败）：%s" % dxf_path)
    boxes = door_leaves_to_boxes(leaves, thickness=thickness)
    os.makedirs(OUT, exist_ok=True)
    if not out_glb:
        safe = "".join(c for c in os.path.splitext(os.path.basename(dxf_path))[0]
                       if c.isalnum() or c in "-_") or "door"
        out_glb = os.path.join(OUT, "%s_dxf.glb" % safe)
    if progress:
        progress(4, "DXF 已抽 %d 扇门（含门芯板/五金）" % len(leaves))
    r = generate(boxes=boxes, out_glb=out_glb, title=title or "DXF门扇帧门",
                 provider=provider, cfg=cfg, cancel_event=cancel_event, progress=progress)
    r["leaves_n"] = len(leaves)
    r["boxes_n"] = len(boxes)
    return r


# ---------------------------------------------------------------- 预览 HTML（离线 GLB 查看器）
def 生成预览HTML(glb_path, out_html, title=None):
    """生成自包含 GLB 预览页（内联 GLB 解析，无需 GLTFLoader / 网络）。"""
    three = _vendor("three.min.js")
    orbit = _vendor("OrbitControls.js")
    if not three:
        raise RuntimeError("缺少 web/vendor/three.min.js")
    glb_name = os.path.basename(glb_path)
    title = title or "Hi3D 高保真模型"
    html = (_HI3D_HTML
            .replace("__THREE__", three)
            .replace("__ORBIT__", orbit)
            .replace("__GLB__", glb_name)
            .replace("__TITLE__", _esc(title)))
    with io.open(out_html, "w", encoding="utf-8") as f:
        f.write(html)
    return out_html


def _esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


# 离线 GLB 解析 + 查看器（标准 glTF 2.0；支持 POSITION/NORMAL/indices/节点变换/多 primitive）
_HI3D_HTML = r"""<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title><style>
*{margin:0;padding:0;box-sizing:border-box}
html,body{height:100%;background:#14161a;color:#e7ebf0;font:14px/1.5 system-ui,"Microsoft YaHei",sans-serif}
#view{position:fixed;inset:0}
.bar{position:fixed;top:0;left:0;right:0;display:flex;gap:8px;align-items:center;
  padding:10px 14px;background:linear-gradient(#14161aee,#14161a00);z-index:5}
.bar h1{font-size:15px;font-weight:600;margin-right:auto}
.bar button{background:#23272e;color:#e7ebf0;border:1px solid #333a44;border-radius:6px;
  padding:5px 10px;cursor:pointer}
.bar button.on{background:#2f6df0;color:#fff;border-color:#2f6df0}
#hint{position:fixed;bottom:10px;left:14px;color:#8a93a0;font-size:12px;z-index:5}
</style></head>
<body>
<div class="bar"><h1>__TITLE__</h1>
<button id="spin" class="on">自动旋转</button>
<button id="wire">线框</button>
<button id="reset">复位</button>
</div>
<div id="view"></div>
<div id="hint">拖拽旋转 · 滚轮缩放 · Hi3D 高保真网格（与 BOM 确定性盒模型并排对比）</div>
<script>__THREE__</script>
<script>__ORBIT__</script>
<script>
let scene,camera,renderer,controls,mesh,box;
const GLB="__GLB__";
function loadGLB(buf){
  const dv=new DataView(buf);
  if(dv.getUint32(0,true)!==0x46546C67) throw new Error("not glb");
  const len=dv.getUint32(8,true); let off=12; const chunks=[];
  while(off<len){const cl=dv.getUint32(off,true),ct=dv.getUint32(off+4,true);
    chunks.push({type:ct,data:buf.slice(off+8,off+8+cl)});off+=8+cl;}
  const g=JSON.parse(new TextDecoder().decode(chunks[0].data));
  return {json:g,bin:chunks[1].data};
}
function accessor(g,buf,idx){
  const a=g.accessors[idx];const b=g.bufferViews[a.bufferView];
  const ar=new Uint8Array(buf,b.byteOffset+(b.byteOffset||0),b.byteLength);
  const C=a.componentType, N=a.type.replace("VEC",""), S=(C===5126)?4:(C===5123?2:(C===5125?4:1));
  return {arr:ar,count:a.count,comp:N,stride:S*N};
}
function build(){
  fetch(GLB).then(r=>r.arrayBuffer()).then(buf=>{
    const {json:g,bin}=loadGLB(buf);
    const container=new THREE.Group();
    (g.nodes||[]).forEach((n,i)=>{
      const m=n.mesh; if(m===undefined) return;
      const mesh=g.meshes[m];
      const local=new THREE.Matrix4();
      if(n.matrix){local.fromArray(n.matrix);}
      else{const t=n.translation||[0,0,0],s=n.scale||[1,1,1],q=n.rotation||[0,0,0,1];
        const mm=new THREE.Matrix4().makeRotationFromQuaternion(new THREE.Quaternion(...q));
        local.compose(new THREE.Vector3(...t),new THREE.Quaternion(...q),new THREE.Vector3(...s));}
      mesh.primitives.forEach(pr=>{
        const pos=accessor(g,bin,pr.attributes.POSITION);
        const f32=new Float32Array(pos.arr.buffer,pos.arr.byteOffset,pos.count*pos.comp);
        const geo=new THREE.BufferGeometry();
        geo.setAttribute("position",new THREE.BufferAttribute(f32,pos.comp));
        if(pr.attributes.NORMAL){const nm=accessor(g,bin,pr.attributes.NORMAL);
          geo.setAttribute("normal",new THREE.BufferAttribute(
            new Float32Array(nm.arr.buffer,nm.arr.byteOffset,nm.count*nm.comp),nm.comp));}
        else geo.computeVertexNormals();
        if(pr.indices!==undefined){const ix=accessor(g,bin,pr.indices);
          geo.setIndex(new THREE.BufferAttribute(
            new Uint32Array(ix.arr.buffer,ix.arr.byteOffset,ix.count),1));}
        const mat=new THREE.MeshStandardMaterial({color:0xb08d57,roughness:.62,metalness:.02,
          side:THREE.DoubleSide});
        const me=new THREE.Mesh(geo,mat); me.applyMatrix4(local);
        me.castShadow=true;me.receiveShadow=true;
        me.add(new THREE.LineSegments(new THREE.EdgesGeometry(geo),
          new THREE.LineBasicMaterial({color:0x0e0f12,transparent:true,opacity:.25})));
        container.add(me);
      });
    });
    // 居中
    const bb=new THREE.Box3().setFromObject(container);
    const ctr=bb.getCenter(new THREE.Vector3());
    container.position.sub(ctr);
    scene.add(container); mesh=container;
    box=bb.getSize(new THREE.Vector3());
    const cam=Math.max(box.x,box.z)*1.6+box.y;
    camera.position.set(cam*0.7,cam*0.55,cam*0.9);
    controls.target.set(0,0,0); controls.update();
  }).catch(e=>{document.getElementById("hint").textContent="GLB 加载失败："+e;});
}
function init(){
  scene=new THREE.Scene();scene.background=new THREE.Color(0x14161a);
  scene.fog=new THREE.Fog(0x14161a,45,120);
  camera=new THREE.PerspectiveCamera(42,innerWidth/innerHeight,.1,500);
  renderer=new THREE.WebGLRenderer({antialias:true});
  renderer.setPixelRatio(Math.min(devicePixelRatio,2));
  renderer.shadowMap.enabled=true;renderer.shadowMap.type=THREE.PCFSoftShadowMap;
  document.getElementById("view").appendChild(renderer.domElement);
  controls=new THREE.OrbitControls(camera,renderer.domElement);
  controls.enableDamping=true;controls.autoRotate=true;controls.autoRotateSpeed=1.1;
  controls.maxPolarAngle=Math.PI*0.52;
  scene.add(new THREE.HemisphereLight(0xdfe6ee,0x2a2620,0.9));
  const key=new THREE.DirectionalLight(0xfff2dd,1.05);key.position.set(16,24,14);
  key.castShadow=true;key.shadow.mapSize.set(2048,2048);
  const c=key.shadow.camera;c.left=-20;c.right=20;c.top=20;c.bottom=-20;c.near=1;c.far=70;
  scene.add(key);
  const fill=new THREE.DirectionalLight(0xbcd0ff,.35);fill.position.set(-14,9,-12);scene.add(fill);
  const g=new THREE.Mesh(new THREE.PlaneGeometry(200,200),
    new THREE.ShadowMaterial({opacity:.32}));g.rotation.x=-Math.PI/2;g.receiveShadow=true;scene.add(g);
  const grid=new THREE.GridHelper(80,80,0x3a4048,0x24282e);grid.position.y=-0.002;scene.add(grid);
  build();
  document.getElementById("spin").onclick=function(){controls.autoRotate=!controls.autoRotate;
    this.classList.toggle("on",controls.autoRotate)};
  document.getElementById("wire").onclick=function(){const w=!this.classList.contains("on");
    this.classList.toggle("on",w);if(mesh)mesh.traverse(o=>{if(o.material)o.material.wireframe=w})};
  document.getElementById("reset").onclick=()=>{if(mesh){const cc=new THREE.Vector3();
    new THREE.Box3().setFromObject(mesh).getCenter(cc);mesh.position.sub(cc);}
    controls.target.set(0,0,0);controls.update()};
  addEventListener("resize",onResize);onResize();animate();
}
function onResize(){camera.aspect=innerWidth/innerHeight;camera.updateProjectionMatrix();
  renderer.setSize(innerWidth,innerHeight)}
function animate(){requestAnimationFrame(animate);controls.update();renderer.render(scene,camera)}
init();
</script></body></html>"""


# ---------------------------------------------------------------- 命令行自检
if __name__ == "__main__":
    import argparse
    import tempfile as _tf
    ap = argparse.ArgumentParser(description="hi3d_client 自检")
    ap.add_argument("--provider", default=None, help="procedural|triposr|mock|tencent_hi3d")
    ap.add_argument("--out", default=os.path.join(_tf.gettempdir(), "hi3d_selfcheck.glb"),
                    help="输出 glb 路径")
    ap.add_argument("--title", default="自测门扇")
    a = ap.parse_args()
    out = a.out if os.path.isabs(a.out) else os.path.join(_tf.gettempdir(), a.out)
    prov = a.provider or _cfg().get("provider") or "procedural"
    # 合成一个门扇盒组做自测
    boxes = [{"name": "门扇-1", "color": "#b08d57",
              "size": [790.0, 40.0, 2330.0], "pos": [395.0, 20.0, 1165.0]},
             {"name": "门套竖板-L", "color": "#c8a06a",
              "size": [40.0, 40.0, 2530.0], "pos": [0.0, 20.0, 1265.0]},
             {"name": "门套竖板-R", "color": "#c8a06a",
              "size": [40.0, 40.0, 2530.0], "pos": [790.0, 20.0, 1265.0]},
             {"name": "门套横板", "color": "#c8a06a",
              "size": [830.0, 40.0, 40.0], "pos": [415.0, 20.0, 2510.0]}]
    try:
        r = generate(boxes=boxes, out_glb=out, title=a.title, provider=prov)
        print("ok :", r["ok"], "| provider", r["provider"], "| glb", r["glb"],
              "| bytes", os.path.getsize(r["glb"]))
    except Exception as e:                                        # noqa: BLE001
        print("FAIL:", type(e).__name__, e)

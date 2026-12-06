"""Cached display copies of drawing images; source pixels/files remain untouched."""
import contextlib
import hashlib
import os
import tempfile
import threading
import time
from pathlib import Path

from PIL import Image, ImageStat

from common.app_paths import ROOT

_VERSION = "drawing-preview-2"
_LOCKS = [threading.Lock() for _ in range(16)]
_SIZES = (160, 320, 640, 1024, 2048, 4096)
_MAX_EDGE = _SIZES[-1]
_STRIP_ROWS = 256
# 图纸超过这个像素数时不再按原始分辨率出图，自动压到 _MAX_EDGE 长边
#（实测 8190x5792=47MP 的全分辨率渲染只要 2~3s，100MP 级要 6s 以上且峰值内存 ~1GB）。
_CLAMP_PIXELS = 128_000_000
# 同时在飞的渲染数：一张 8K 图纸解码后是 ~190MB 位图，并发放开会把内存打爆。
# ★ 2026-11-19 实测：两个大档（4096 + 原始像素）同时在飞时，抽屉首屏要的 1024 档要排
#   5.4s 才拿到槽位（它自己渲一份只要 0.4s）—— 用户看到的正是「图纸加载不出来」；
#   而且两张 8K 并发互相抢 CPU（4096 2.0s→4.9s、原始像素 5.3s→9.5s），并发没换来吞吐。
#   口径：总槽位仍是 2，但大档（长边 >1024，含 size=0）最多占 1 个，另一个留给小档；
#   峰值内存同时从「2×~450MB」降到「~450MB + 小档 ~205MB」。
_RENDER = threading.BoundedSemaphore(2)
_RENDER_BIG = threading.BoundedSemaphore(1)
_SMALL_EDGE = 1024
# 预览缓存的上限：以前只写不清，一次会话就堆到 9MB/52 个文件，长期跑没人收。
_CACHE_KEEP_FILES = 400
_CACHE_KEEP_BYTES = 600 * 1024 * 1024
_CACHE_EVERY_WRITES = 16
_cache_writes = 0
_cache_writes_lock = threading.Lock()


def _render_palette(pixels, invert_lightness, theme):
    """按颜色（不是按像素）跑一遍对比度换算。pixels: (n,3) int16 -> (n,3) uint8."""
    import numpy as np

    if invert_lightness:
        offset = 255 - pixels.max(axis=1) - pixels.min(axis=1)
        pixels = pixels + offset[:, None]
    if theme == "dark":
        # Bring dark colored ink up to readable screen brightness.
        hi, lo = pixels.max(axis=1), pixels.min(axis=1)
        boost = np.where((hi - lo >= 16) & (hi > 0),
                         np.maximum(1.0, 208.0 / np.maximum(hi, 1)), 1.0)
        return np.minimum(255, pixels * boost[:, None]).astype(np.uint8)
    return np.repeat(pixels.min(axis=1)[:, None], 3, axis=1).astype(np.uint8)


def _display_colors(image, theme):
    """Change contrast at native resolution, retaining antialiasing and CAD hues.

    Inverting HSL lightness swaps the background without turning CAD colors into
    their complements. White print mode maps colored ink to its darkest channel,
    so yellow/cyan dimension lines also remain visible on a white background.

    换算公式只依赖一个像素的 RGB 三元组，所以先按条带取「唯一颜色」再查表：
    实测图纸只有 ~2700 种颜色，逐像素浮点乘法（47M 像素 × 3 通道的 float64 临时
    数组）换成 2700 行小表 + 一次 gather。8190x5792 暗色实测 9.2s -> 2.4s，
    峰值内存 630MB -> 285MB，输出逐像素等价（tests/test_drawing_preview.py 守住）。
    """
    sample = image.copy() if max(image.size) <= 64 else image.resize((64, 64))
    light_background = ImageStat.Stat(sample.convert("L")).median[0] >= 128
    sample.close()
    invert_lightness = light_background == (theme == "dark")
    import numpy as np

    pixels = np.asarray(image, dtype=np.uint8)
    height, width = pixels.shape[:2]
    out = Image.new("RGB", image.size)
    for top in range(0, height, _STRIP_ROWS):
        bottom = min(top + _STRIP_ROWS, height)
        strip = pixels[top:bottom]
        packed = ((strip[:, :, 0].astype(np.uint32) << 16)
                  | (strip[:, :, 1].astype(np.uint32) << 8)
                  | strip[:, :, 2].astype(np.uint32))
        keys, inverse = np.unique(packed, return_inverse=True)
        keys = keys.astype(np.uint32)
        palette = np.stack([(keys >> 16) & 255, (keys >> 8) & 255, keys & 255],
                           axis=1).astype(np.int16)
        rendered = np.ascontiguousarray(
            _render_palette(palette, invert_lightness, theme)[inverse]
            .reshape(bottom - top, width, 3))
        strip_image = Image.fromarray(rendered)
        out.paste(strip_image, (0, top))
        strip_image.close()
    return out


def _prune_cache(folder):
    """按 mtime 淘汰最旧的预览副本，保住文件数与总字节两个上限。

    只认「64 位十六进制 + .png」的缓存文件，进程被杀留下的临时文件按 6 小时
    之外的旧文件清掉，绝不误删别人的东西。
    """
    keep, total, stale = [], 0, []
    deadline = time.time() - 6 * 3600
    try:
        entries = list(folder.iterdir())
    except OSError:
        return
    for path in entries:
        name = path.name
        if not name.endswith(".png"):
            continue
        stem = name[:-4]
        try:
            st = path.stat()
        except OSError:
            continue
        if len(stem) == 64 and all(c in "0123456789abcdef" for c in stem):
            keep.append((st.st_mtime_ns, st.st_size, path))
            total += st.st_size
        elif st.st_mtime < deadline:
            stale.append(path)
    keep.sort()
    index = 0
    while index < len(keep) and (len(keep) - index > _CACHE_KEEP_FILES
                                 or total > _CACHE_KEEP_BYTES):
        total -= keep[index][1]
        try:
            keep[index][2].unlink()
        except OSError:
            pass
        index += 1
    for path in stale:
        try:
            path.unlink()
        except OSError:
            pass


@contextlib.contextmanager
def _render_slot(edge):
    """渲染槽位准入：人人都要总槽位，大档另外先占一个大档名额。

    大档的名额在总槽位之前取：这样排在总槽位外面的大档手里没有总槽位，
    小档永远能在剩下的那个槽位里开工，首屏出图不再被原始像素档压住。
    """
    # edge == 0 是「原始像素」档：出的是全分辨率（实测 8191x5793：渲 4.2s、位图最大），
    # 必须算大档。以前只按 edge > 1024 判断，size=0 被漏成小档，于是它能绕过大档名额
    # 直接占用总槽位 —— 实测两张 8K 同时在飞时，抽屉首屏要的 1024 档又排回 2.2s。
    big = not edge or edge > _SMALL_EDGE
    if big:
        _RENDER_BIG.acquire()
    try:
        with _RENDER:
            yield
    finally:
        if big:
            _RENDER_BIG.release()


def _after_write(folder):
    global _cache_writes
    with _cache_writes_lock:
        _cache_writes += 1
        due = _cache_writes % _CACHE_EVERY_WRITES == 0
    if due:
        _prune_cache(folder)


def drawing_preview(source, size=0, theme="original", cache_dir=None):
    """Return a cached PNG path, or the original path for an unmodified request.

    Size zero retains every source pixel; thumbnails use a small fixed set of
    sizes. Cache identity includes the source path/stat, theme and algorithm.
    Writes are atomic and concurrent requests for one variant share a lock.
    """
    if theme not in ("original", "dark", "light"):
        raise ValueError("Invalid drawing theme")
    if isinstance(size, bool) or not isinstance(size, int) or not 0 <= size <= _MAX_EDGE:
        raise ValueError("Invalid drawing preview size")
    source = Path(source)
    if not size and theme == "original":
        return str(source)
    try:
        with Image.open(source) as probe:
            width, height = probe.size
    except Image.DecompressionBombError as exc:
        raise ValueError("图纸像素过大，无法生成预览") from exc
    edge = next((n for n in _SIZES if n >= size), _MAX_EDGE) if size else 0
    if not edge and width * height > _CLAMP_PIXELS:
        # 巨型图纸的 size=0 不能再全量出图：压到最大档位，让前端至少能看到清晰大图，
        # 而不是整条链路报错、界面上只剩「图纸加载失败」。
        edge = _MAX_EDGE
    stat = source.stat()
    identity = (_VERSION, str(source.resolve()), stat.st_size, stat.st_mtime_ns,
                edge, theme)
    key = hashlib.sha256(repr(identity).encode("utf-8")).hexdigest()
    folder = Path(cache_dir) if cache_dir else Path(ROOT) / ".cache" / "drawing_preview"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / (key + ".png")
    # 锁顺序固定为「key 锁 → 大档名额 → 总渲染槽位」，三处都在持 key 锁时才抢，
    # 不会出现持有信号量再等 key 锁的环形等待。大档先占自己的名额再排总槽位，
    # 于是「等总槽位」永远不会被一个已握大档名额的线程挡住，小档也就不会被挤出局。
    with _LOCKS[int(key[:2], 16) % len(_LOCKS)]:
        if target.is_file():
            return str(target)
        with _render_slot(edge):
            with Image.open(source) as opened:
                if edge:
                    opened.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                if opened.mode == "RGBA" or "transparency" in opened.info:
                    rgba = opened.convert("RGBA")
                    image = Image.new("RGB", rgba.size, "white")
                    image.paste(rgba, mask=rgba.getchannel("A"))
                    rgba.close()
                else:
                    image = opened.convert("RGB")
            try:
                if theme != "original":
                    colored = _display_colors(image, theme)
                    image.close()
                    image = colored
                descriptor, temporary = tempfile.mkstemp(dir=folder, suffix=".png")
                os.close(descriptor)
                try:
                    image.save(temporary, format="PNG", compress_level=1)
                    os.replace(temporary, target)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
            finally:
                image.close()
    _after_write(folder)
    return str(target)

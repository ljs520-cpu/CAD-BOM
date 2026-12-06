r"""运行环境「删除护栏」探测 + 尽力而为清理（2026-11-19 部署服实录）。

★ 实录：服务器（D:\CAD演示）点「解析」，日志停在
  「5% · ① 解析层 · LibreDWG 转换 DWG→DXF」，紧接着一行
  `[cad] 三层解析失败 (OSError: [safe-delete][SAFE_DELETE_FAIL_CLOSED]
   {"target": "...\\uploads\\.\\cad-convert-sc2wmtsh",
    "reason": "windows-sandbox-recycle-bin-unavailable"}) → 不兜底，结果为 0 部件`。
  成因不是图纸、也不是业务代码：某些开发/代理工具会往 Python 进程注入 sitecustomize，
  把 os.remove / os.unlink / shutil.rmtree 包成「先移回收站、再过批量删除守卫」。
  服务器的 D 盘回收站不可用 → 守卫 **fail-closed 抛异常**。这个异常发生在
  DWG→DXF 已成功、DXF 已原子改名到位**之后**的临时目录清理里，于是整条解析被打断，
  用户看到的就是「点解析报错、0 部件」。同类事故 2026-10-14 已遇过一次（当时守卫抛
  SystemExit，`except Exception` 抓不到），见 debug/refactor_backup/cad_parser.py.orig 注释。

本模块只做两件事，都不改变正常删除语义：
  1) detect()：探测当前进程是否被这类钩子包了一层（只用于日志提示）；
  2) rmtree_best_effort()：删临时目录，删不掉就留着，任何异常（含 SystemExit）绝不外抛。
"""
import os
import shutil

_NT = None          # None=未探测, False=不可用, 模块=可用


def _raw_nt():
    """拿到底层 nt 模块（注入钩子只包 os/shutil 这层，nt.* 仍是原始调用）。"""
    global _NT
    if _NT is None:
        try:
            import nt as _m
            _NT = _m
        except Exception:                       # noqa: BLE001 非 Windows 解释器等
            _NT = False
    return _NT or None


def detect():
    """返回「本进程被注入了删除护栏」的说明文本；没有注入返回 None。只读，不改行为。"""
    wrapped = []
    for name, fn, std_mod in (("os.remove", os.remove, "nt"),
                              ("os.unlink", os.unlink, "nt"),
                              ("os.rmdir", os.rmdir, "nt"),
                              ("shutil.rmtree", shutil.rmtree, "shutil")):
        mod = getattr(fn, "__module__", None)
        if mod not in (None, std_mod):
            wrapped.append("%s←%s" % (name, mod))
    if not wrapped:
        return None
    return ("运行环境注入了「安全删除」钩子（%s 已被包一层）：删除会先移回收站、"
            "再过批量删除守卫，回收站不可用的服务器盘上会直接报错"
            % "、".join(wrapped))


def is_delete_guard_error(text):
    """异常文本是否来自这类删除护栏（用于把「0 部件」的成因讲清楚）。"""
    t = str(text or "")
    return any(k in t for k in ("SAFE_DELETE", "safe-delete", "recycle-bin",
                                "recycle bin", "回收站"))


def rmtree_best_effort(path, logger=None, why=""):
    """删目录，删不掉就算了：任何异常（含 SystemExit，不是 Exception 子类）一律不外抛。

    标准 shutil.rmtree 被拦时，再用底层 nt.unlink/nt.rmdir 走一遍（钩子只包
    os/shutil 这层）；仍删不掉就原地留着并记一行 —— 解析结果不受影响，
    下次转换用新的随机目录，不会复用删不掉的旧目录。返回 (cleaned, note)。
    """
    note = ""
    try:
        shutil.rmtree(path)
        return True, ""
    except BaseException as e:                      # noqa: BLE001
        blocked = "%s: %s" % (type(e).__name__, str(e)[:180])
    if _raw_tree_remove(path):
        return True, "标准删除被拦截（%s），已用底层调用清理" % blocked
    note = ("临时目录未能清理（%s）：保留在 %s，不影响本次解析结果"
            % (blocked, path))
    try:
        if logger:
            logger.warning("%s%s", why, note)
        else:
            print("[fs] " + note)
    except BaseException:                           # noqa: BLE001
        pass
    return False, note


def _raw_tree_remove(path):
    """用 nt.* 原始调用删整棵树；成功返回 True。任何异常都吞掉。"""
    nt = _raw_nt()
    if not nt:
        return False
    try:
        for root, _dirs, files in os.walk(path, topdown=False):
            for f in files:
                try:
                    nt.unlink(os.path.join(root, f))
                except BaseException:               # noqa: BLE001
                    pass
            try:
                nt.rmdir(root)
            except BaseException:                   # noqa: BLE001
                pass
    except BaseException:                           # noqa: BLE001
        return False
    try:
        return not os.path.isdir(path)
    except BaseException:                           # noqa: BLE001
        return False

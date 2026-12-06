# -*- coding: utf-8 -*-
"""工作台五步流程：顺序锁 + 进度落库（文件名唯一键）。

用户口径（2026-11-25）：
  1) **步骤不能跳着点** —— 第 N 步必须等第 N-1 步完成才能进入；已完成的步骤可以回退
     查看或修改（第一步不能直接点第三、第四步，只能先进第二步）。
  2) **进度存后台 + 数据库** —— 哪步已完成、当前停在第几步落库，刷新页面 / 换机器都能恢复，
     不是只活在前端内存里。

单一事实来源在后端：允许进入到第几步（allow_max）、每步是否完成（flags）、当前步骤（cur）
全部由本模块算，前端只渲染，不再自己判断能不能点。

表（幂等建表，已存在则跳过，不占用既有业务表）：
    workbench_step(pdf_name PK, s1..s5 TINYINT, cur_step TINYINT, updated_at)
"""
import os as _zone_os, sys as _zone_sys
_zone_root = _zone_os.path.dirname(_zone_os.path.dirname(_zone_os.path.abspath(__file__)))
if _zone_root not in _zone_sys.path:
    _zone_sys.path.insert(0, _zone_root)

import datetime as dt

from sqlalchemy import text as _sqltext

from common.db_common import engine
from common.generic_decorator import db_session
# 复用图纸状态模块已有的「先 UPDATE 后 INSERT 兜并发」写法，避免两套 upsert 口径
from business_logic.biz_drawing_status import _safe_upsert

STEPS = (1, 2, 3, 4, 5)
STEP_TITLES = {1: "图纸体检", 2: "AI解析", 3: "BOM校验", 4: "生成BOM", 5: "撤回BOM"}

_DDL = ("CREATE TABLE workbench_step ("
        " pdf_name NVARCHAR(255) NOT NULL PRIMARY KEY,"
        " s1 TINYINT NOT NULL DEFAULT 0,"
        " s2 TINYINT NOT NULL DEFAULT 0,"
        " s3 TINYINT NOT NULL DEFAULT 0,"
        " s4 TINYINT NOT NULL DEFAULT 0,"
        " s5 TINYINT NOT NULL DEFAULT 0,"
        " cur_step TINYINT NULL,"
        " updated_at DATETIME NULL)")


def ensure_tables():
    """幂等建表；失败静默（不拖垮服务启动，前端按「都未完成」渲染）。"""
    try:
        from sqlalchemy import inspect as _sa_inspect
        if "workbench_step" in set(_sa_inspect(engine()).get_table_names()):
            return True

        @db_session(begin=True)
        def _run(conn=None):
            conn.execute(_sqltext(_DDL))

        _run()
        return True
    except Exception:                                            # noqa: BLE001
        return False


_DRAWING_EXTS = (".dwg", ".dxf", ".pdf", ".png", ".jpg", ".jpeg", ".webp", ".bmp")


def _key_variants(pdf_name):
    """图纸键的两套写法：原样 + 去扩展名。

    ★ 2026-11-25（用户实报「解析中切到第①步就回不去第②步」）：
      体检接口落库时用的是不带扩展名的 key（J3577生产图纸R6(1)），前端当前文件
      key 却带后缀（J3577生产图纸R6(1).dwg），于是 /api/workbench/flow 查不到行、
      flags 全 False、allow_max 卡 1 —— 第②步解析还在跑却被当成「未解锁」。
      读写一律按这两种写法找，写库统一落到去扩展名的那一种（与解析记录同口径）。
    """
    k = str(pdf_name or "").strip()
    if not k:
        return []
    base, ext = _zone_os.path.splitext(k)
    if str(ext or "").lower() in _DRAWING_EXTS:
        return [k, base]
    return [k]


def _canonical_key(pdf_name):
    """写库用的键：优先不带上限扩展名的那一种（与 cad_parse_result.pdf_name 一致）。"""
    vs = _key_variants(pdf_name)
    return vs[-1] if vs else str(pdf_name or "").strip()


def _flags(conn, pdf_name):
    """读一行的完成标记；无行/读失败 → 全 False（视为从第一步开始）。"""
    out = {s: False for s in STEPS}
    if not pdf_name:
        return out
    for _k in _key_variants(pdf_name):
        try:
            r = conn.execute(_sqltext(
                "SELECT s1, s2, s3, s4, s5 FROM workbench_step WHERE pdf_name=:k"),
                {"k": _k}).first()
        except Exception:                                        # noqa: BLE001
            return out
        if r:
            for i, s in enumerate(STEPS):
                out[s] = bool(int(r[i] or 0))
            return out
    return out


def _allowed_max(flags):
    """允许进入的最远步骤 = 连续已完成前缀的下一步（s5 是终点，需 s4 完成）。

    s1 未完成 → 1；s1 完成 → 2；s1,s2 完成 → 3 …… s1..s4 完成 → 5。
    """
    m = 1
    for s in STEPS[:-1]:
        if not flags.get(s):
            break
        m = s + 1
    return min(m, 5)


def _backfill(conn, pdf_name, flags):
    """进度表启用前的历史图纸按**库里已有事实**补标，避免被锁在第①步。

    只补有可靠落库证据的三步：
      s2/s1 ← cad_parse_result 有行（解析已入库，解析前必然体检过）
      s3    ← cad_bom_version 有「人工修订」版本（说明在 BOM 校验页保存过）
    **s4 绝不补** —— 写入成功必须以推送接口返回 ok 为准；用留痕倒推就又会出现
    用户实报的「只到第③步、第④步却显示已生成」。
    返回是否发生了补标（True 才回写库）。
    """
    changed = False
    # ★ 2026-11-26：已有进度行时，库里的显式状态优先，不能再按历史事实补标。
    #   否则第③步被统一入口撤销后，_backfill 又看到「人工修订版本」把它补回 true，
    #   出现「页面 8 条缺口、流程却放行第④步」。补标只面向**完全没有进度行**的老图纸。
    # ★ 2026-12-01：但 s1 例外 —— 已有行且 s2 已完成，说明解析必然发生、体检必然做过。
    #   旧行若因写入失败 s1=0，会让 allow_max 卡 1（解析完反而回第①步），这里按事实补 s1。
    _has_row = False
    try:
        for _vk in _key_variants(pdf_name):
            if conn.execute(_sqltext(
                    "SELECT 1 FROM workbench_step WHERE pdf_name=:k"),
                    {"k": _vk}).first():
                _has_row = True
                break
    except Exception:                                        # noqa: BLE001
        pass
    try:
        if not flags.get(2):
            hit = conn.execute(_sqltext(
                "SELECT 1 FROM cad_parse_result WHERE pdf_name=:k"),
                {"k": _canonical_key(pdf_name)}).first()
            if hit:
                flags[1] = True
                flags[2] = True
                changed = True
        elif not flags.get(1):
            flags[1] = True
            changed = True
        if (not _has_row) and flags.get(2) and not flags.get(3):
            v = conn.execute(_sqltext(
                "SELECT 1 FROM cad_bom_version WHERE pdf_name=:k AND note LIKE :n"),
                {"k": pdf_name, "n": "%人工修订%"}).first()
            if v:
                flags[3] = True
                changed = True
    except Exception:                                            # noqa: BLE001
        return False
    return changed


def _save_flags(conn, pdf_name, flags, cur=None):
    """把完成标记整行回写（mark / 补标共用）。

    ★ 2026-12-03（用户口径「切换不该把步骤改掉，下次加载要回到具体步骤」）：
      cur_step 是**用户上次停留的位置**，只由用户点步骤条写入；旧实现在这里按
      allow_max 钳一次再写库，任何一次 mark/补标都会把「停在第④步」永久压回第③步
      —— 步骤就自己变了，刷新也回不去。这里只保证 1~5 合法，不拿 allow 改写记忆。
    """
    cur = _clamp_cur(cur if cur not in (None, "", 0) else _read_cur(conn, pdf_name))
    cols = ", ".join("s%d=:s%d" % (s, s) for s in STEPS)
    vals = {"k": _canonical_key(pdf_name), "t": dt.datetime.now(), "c": cur}
    for s in STEPS:
        vals["s%d" % s] = 1 if flags.get(s) else 0
    _safe_upsert(
        conn,
        "UPDATE workbench_step SET " + cols + ", cur_step=:c, updated_at=:t WHERE pdf_name=:k",
        "INSERT INTO workbench_step (pdf_name, " + ", ".join("s%d" % s for s in STEPS)
        + ", cur_step, updated_at) VALUES (:k, "
        + ", ".join(":s%d" % s for s in STEPS) + ", :c, :t)",
        vals)
    return _flow_dict(pdf_name, flags, cur)


def _read_cur(conn, pdf_name):
    for _k in _key_variants(pdf_name):
        try:
            r = conn.execute(_sqltext(
                "SELECT cur_step FROM workbench_step WHERE pdf_name=:k"),
                {"k": _k}).first()
        except Exception:                                        # noqa: BLE001
            return None
        if r and r[0] is not None:
            return int(r[0])
    return None


def _clamp_cur(cur):
    """cur_step 只做 1~5 合法性收敛；不按 allow_max 改记忆位置（见 _save_flags）。"""
    try:
        n = int(cur or 1)
    except (TypeError, ValueError):
        n = 1
    return max(1, min(n, 5))


def _flow_dict(pdf_name, flags, cur):
    allow = _allowed_max(flags)
    # cur = 记忆位置（原样返回，供下次加载还原）；
    # open = 本次页面实际能停留的位置（记忆越界时只截到 allow，页面不展示未解锁内容）。
    cur = _clamp_cur(cur)
    open_step = min(cur, allow)
    steps = []
    for s in STEPS:
        done = bool(flags.get(s))
        steps.append({
            "step": s, "title": STEP_TITLES[s], "done": done,
            "enterable": s <= allow,
            "state": "已完成" if done else ("可进入" if s <= allow else "未解锁"),
        })
    todo = next((s for s in STEPS if s > 1 and not flags.get(s - 1)), None)
    msg = "" if allow >= 5 or not todo else (
        "第%d步「%s」完成后才能进入第%d步" % (todo - 1, STEP_TITLES[todo - 1], todo))
    return {"ok": True, "key": pdf_name, "steps": steps,
            "flags": {str(s): bool(flags.get(s)) for s in STEPS},
            "cur": cur, "open": open_step, "allow_max": allow, "msg": msg}


@db_session(begin=True)
def get_flow(pdf_name, conn=None):
    """读某张图纸的五步进度（前端渲染 + 顺序锁判断的唯一来源）。

    顺带对历史图纸做一次事实补标（s1/s2/s3，见 _backfill），补标发生过才回写。
    """
    key = str(pdf_name or "").strip()
    flags = _flags(conn, key)
    if key and _backfill(conn, key, flags):
        _save_flags(conn, key, flags)
    return _flow_dict(key, flags, _read_cur(conn, key))


@db_session(begin=True)
def mark(pdf_name, step, conn=None):
    """标记第 step 步已完成（只升不降、幂等）。

    调用点都在**后端真实动作成功之后**（体检出报告 / 解析落库成功 / BOM 保存成功 /
    ERP 写入成功），前端不参与打标 —— 前端说“我完成了”不算数。
    """
    key = str(pdf_name or "").strip()
    n = int(step)
    if not key or n not in STEPS:
        return {"ok": False, "msg": "参数非法"}
    flags = _flags(conn, key)
    _backfill(conn, key, flags)
    flags = dict(flags)
    # ★ 2026-12-01（用户实报「解析完跑到第一步」）：能标记第 N 步，说明前面的
    #   步骤在业务上必然已经发生；旧实现只置 flags[n]，若第①步因早先数据库
    #   写入失败而漏标，allow_max 会被卡在 1，解析完成后又被推回第①步。
    #   这里把 1..n 一并补齐（只升不降，仍是后端真实动作成功后才调用）。
    for _p in range(1, n):
        flags[_p] = True
    flags[n] = True
    # cur_step 只跟随用户「点进哪一步」（enter 写入），打标不偷偷把页面推走
    return _save_flags(conn, key, flags)


@db_session(begin=True)
def unmark(pdf_name, step, conn=None):
    """撤销某一步的完成标记（只用于「校验重新发现缺口」这种事实回退）。

    典型场景：第③步曾按旧的 0 缺口打标，之后统一入口判出图号/分类缺口，
    不能再让已亮的 s3 放行第④步；否则页面提示有缺口、流程却继续往下走。
    """
    key = str(pdf_name or "").strip()
    n = int(step)
    if not key or n not in STEPS:
        return {"ok": False, "msg": "参数非法"}
    flags = _flags(conn, key)
    if not flags.get(n):
        return {"ok": True, "changed": False}
    flags = dict(flags)
    flags[n] = False
    # 后续步骤也一并撤销：s3 失效时 s4/s5 不可能仍然成立。
    for _k in STEPS:
        if _k > n:
            flags[_k] = False
    return _save_flags(conn, key, flags)


@db_session(begin=True)
def enter(pdf_name, step, conn=None):
    """进入第 step 步：顺序不满足就抛 ValueError（前端 toast 后端这句话）。"""
    key = str(pdf_name or "").strip()
    n = int(step)
    if n not in STEPS:
        raise ValueError("步骤只能是 1~5")
    flags = _flags(conn, key)
    _backfill(conn, key, flags)
    allow = _allowed_max(flags)
    if n > allow:
        prev = max(1, n - 1)
        raise ValueError("第%d步「%s」要等第%d步「%s」完成后才能进入"
                         % (n, STEP_TITLES[n], prev, STEP_TITLES[prev]))
    # 回退也允许（已完成的步骤可查看/修改）；顺带把补标结果一起落库，
    # 保证「接口读到的 flags」和「库里存的」永远一致（否则界面会拿内存补标值显示完成）
    flags = dict(flags)
    return _save_flags(conn, key, flags, cur=n)


@db_session(begin=True)
def reset(pdf_name, conn=None):
    """清掉某张图纸的进度（重解析 / 记录被撤回删除时调用）。"""
    key = str(pdf_name or "").strip()
    if not key:
        return 0
    total = 0
    for _k in _key_variants(key):
        try:
            r = conn.execute(_sqltext("DELETE FROM workbench_step WHERE pdf_name=:k"),
                             {"k": _k})
            total += int(getattr(r, "rowcount", 0) or 0)
        except Exception:                                        # noqa: BLE001
            continue
    return total


if __name__ == "__main__":
    print("ensure_tables:", ensure_tables())
    print(get_flow(""))

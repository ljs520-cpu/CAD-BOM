# -*- coding: utf-8 -*-
"""不变量：**同名 → 同一个 file_id**，绝不重复造 id。

用户口径（2026-12-04）：「相同名字它的文件 id 是一样的，不重复产生文件 id」。
这里把这条口径钉成回归测试：以后任何人改 file_key，重复造 id 就红。
"""
import threading
import uuid

import pytest
from sqlalchemy import text

from common import file_key
from common.db_common import engine

PFX = "__fidtest_%s__" % uuid.uuid4().hex[:8]


def _cnt(name):
    with engine().connect() as c:
        return int(c.execute(text(
            "SELECT COUNT(*) FROM file_master WHERE pdf_name=:n"), {"n": name}).scalar())


@pytest.fixture(scope="module", autouse=True)
def _clean():
    yield
    with engine().begin() as c:
        c.execute(text("DELETE FROM file_master WHERE pdf_name LIKE :p"), {"p": PFX + "%"})
    file_key.reset_cache()


def test_same_name_same_id_repeat():
    nm = PFX + "repeat"
    ids = [file_key.ensure(nm) for _ in range(10)]
    assert len(set(ids)) == 1 and ids[0] > 0
    assert _cnt(nm) == 1


def test_case_and_space_variants_same_id():
    nm = PFX + "Variant"
    fid = file_key.ensure(nm)
    for v in (nm.lower(), "  " + nm + "  ", nm.upper()):
        assert file_key.ensure(v) == fid
    assert _cnt(nm) == 1


def test_second_process_like_lookup_same_id():
    """清掉进程内缓存，模拟另一个进程/重启：仍必须命中同一个 id。"""
    nm = PFX + "coldcache"
    fid = file_key.ensure(nm)
    file_key.reset_cache()
    assert file_key.ensure(nm) == fid
    assert _cnt(nm) == 1


def test_concurrent_ensure_one_row():
    nm = PFX + "race"
    out, err = [], []

    def w():
        try:
            out.append(file_key.ensure(nm))
        except Exception as e:                                    # noqa: BLE001
            err.append(e)

    ts = [threading.Thread(target=w) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not err, err
    assert len(set(out)) == 1 and out[0] > 0
    assert _cnt(nm) == 1


def test_different_names_different_id():
    a, b = file_key.ensure(PFX + "a"), file_key.ensure(PFX + "b")
    assert a != b and a and b


def test_rename_keeps_id():
    nm, new = PFX + "before", PFX + "after"
    fid = file_key.ensure(nm)
    assert file_key.rename(nm, new)
    assert file_key.ensure(new) == fid
    assert file_key.id_of(nm) == 0
    assert _cnt(new) == 1 and _cnt(nm) == 0


def test_merge_keeps_one_id():
    """一份图纸两个名字 → 并成一个 id（dst 的 id 保留，src 的登记行消失）。"""
    a, b = PFX + "draw.dwg", PFX + "draw"
    fa = file_key.ensure(a)
    fb = file_key.ensure(b)
    assert fa != fb
    file_key.merge(a, b)
    assert file_key.id_of(a) == 0
    assert file_key.ensure(b) == fb
    assert _cnt(a) == 0 and _cnt(b) == 1

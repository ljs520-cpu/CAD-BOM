# -*- coding: utf-8 -*-
"""2026-12-01 订单附图共享目录转发：跳过口径、订单号清洗、复制覆盖。"""
import os

from business_logic import biz_image_share as bs


class _StubEngine:
    def __init__(self, img_dir):
        self._img_dir = img_dir

    def cad_img_dir_for(self, key):
        return self._img_dir

    def key_variants(self, key):
        return [key]


def _setup(monkeypatch, eng_dir, cfg):
    frames = os.path.join(eng_dir, "frames")
    os.makedirs(frames, exist_ok=True)
    monkeypatch.setattr(bs, "_cfg", lambda: cfg)
    monkeypatch.setattr(bs, "_engine", lambda: _StubEngine(eng_dir))
    monkeypatch.setattr("common.app_config.api_section_enabled", lambda _s: True)
    return frames


def _touch(frames, name, data="x"):
    with open(os.path.join(frames, name), "w", encoding="utf-8") as f:
        f.write(data)


def test_skip_when_path_empty(monkeypatch, tmp_path):
    frames = _setup(monkeypatch, str(tmp_path / "eng"), {"enabled": True, "path": "", "username": "", "password": ""})
    _touch(frames, "sheet_01.png")
    r = bs.sync_order_images("k", "ORD-1")
    assert r["skipped"] and r["copied"] == 0 and r["ok"]


def test_skip_when_no_order_no(monkeypatch, tmp_path):
    frames = _setup(monkeypatch, str(tmp_path / "eng"), {"enabled": True, "path": str(tmp_path / "out"), "username": "", "password": ""})
    _touch(frames, "sheet_01.png")
    r = bs.sync_order_images("k", "")
    assert r["skipped"] and r["copied"] == 0


def test_order_no_sanitized_and_copy_overwrite(monkeypatch, tmp_path):
    eng = str(tmp_path / "eng")
    out = str(tmp_path / "out")
    frames = _setup(monkeypatch, eng, {"enabled": True, "path": out, "username": "", "password": ""})
    _touch(frames, "sheet_01.png", "v1")
    _touch(frames, "sheet_02.png", "v1")
    _touch(frames, "_ai.png", "ignore")  # AI 轮廓不转

    # 非法字符 \ / : * ? " < > | 清洗为 _
    r1 = bs.sync_order_images("k", "ORD/001:2026")
    assert r1["ok"] and r1["copied"] == 2
    target = os.path.join(out, "ORD_001_2026")
    assert os.path.isdir(target)
    assert sorted(os.listdir(target)) == ["sheet_01.png", "sheet_02.png"]
    assert not os.path.exists(os.path.join(target, "_ai.png"))

    # 二次触发：同名覆盖，不累积副本
    _touch(frames, "sheet_01.png", "v2")
    r2 = bs.sync_order_images("k", "ORD/001:2026")
    assert r2["copied"] == 2
    assert sorted(os.listdir(target)) == ["sheet_01.png", "sheet_02.png"]
    with open(os.path.join(target, "sheet_01.png"), encoding="utf-8") as f:
        assert f.read() == "v2"


def test_skip_when_no_frames(monkeypatch, tmp_path):
    eng = str(tmp_path / "eng")
    _setup(monkeypatch, eng, {"enabled": True, "path": str(tmp_path / "out"), "username": "", "password": ""})
    r = bs.sync_order_images("k", "ORD-1")
    assert r["skipped"] and r["copied"] == 0


def test_ftp_target_parse():
    assert bs._ftp_target("ftp://192.0.2.254") == ("192.0.2.254", 21, "")
    assert bs._ftp_target("ftp://host:2121/CADPicture") == ("host", 2121, "CADPicture")
    assert bs._ftp_target("\\\\server\\share\\x") is None
    assert bs._ftp_target("D:/local/dir") is None


class _FakeFTP:
    def __init__(self):
        self.stored, self.cwd_calls, self.calls = [], [], []
        self.pasv = None

    def connect(self, host, port, timeout=20):
        self.calls.append(("connect", host, port))

    def login(self, user, pwd):
        self.calls.append(("login", user, pwd))

    def set_pasv(self, flag):
        self.pasv = flag

    def mkd(self, path):
        self.cwd_calls.append(path)

    def cwd(self, path):
        self.cwd_calls.append(path)

    def storbinary(self, cmd, fh):
        self.stored.append(cmd.split(" ", 1)[1])

    def quit(self):
        self.calls.append(("quit",))

    def close(self):
        pass


def test_ftp_push_uploads_overwrite(monkeypatch, tmp_path):
    frames = os.path.join(tmp_path, "frames")
    os.makedirs(frames)
    _touch(frames, "sheet_01.png", "v1")
    _touch(frames, "sheet_02.png", "v1")

    fake = _FakeFTP()
    import ftplib
    monkeypatch.setattr(ftplib, "FTP", lambda: fake)

    copied, failures, target = bs._ftp_push(
        frames, ["sheet_01.png", "sheet_02.png"], "h", 21, "", "ORD/001:2026", "u", "p")
    assert copied == 2 and failures == []
    assert fake.pasv is True
    assert fake.stored == ["sheet_01.png", "sheet_02.png"]
    assert "ORD_001_2026" in target
    # 非法字符订单号在远端目录名里被清洗
    assert "ORD/001:2026" not in target


def test_sync_routes_to_ftp(monkeypatch, tmp_path):
    frames = _setup(monkeypatch, str(tmp_path / "eng"),
                    {"enabled": True, "path": "ftp://192.0.2.254", "username": "put", "password": "x"})
    _touch(frames, "sheet_01.png")
    seen = {}

    def fake_ftp_push(*a, **k):
        seen["v"] = a
        return (1, [], "ftp://h/ORD-1")

    def fake_fs_push(*a, **k):
        seen["fs"] = a
        return (0, [], "")

    monkeypatch.setattr(bs, "_ftp_push", fake_ftp_push)
    monkeypatch.setattr(bs, "_fs_push", fake_fs_push)

    r = bs.sync_order_images("k", "ORD-1")
    assert r["ok"] and r["copied"] == 1
    assert "v" in seen and "fs" not in seen

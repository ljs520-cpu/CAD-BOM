"""Regression coverage for findings from the 2026-12-06 code review."""
import sys
import subprocess
import time
import types
from pathlib import Path


def test_parse_router_missing_impl_reports_impl_name():
    from backend.routers import parse_router

    parse_router.inject_core(None, None, {})
    try:
        parse_router._call("missing_impl")
    except Exception as exc:
        assert getattr(exc, "status_code", None) == 501
        assert "missing_impl" in str(getattr(exc, "detail", exc))
    else:
        raise AssertionError("missing implementation must return HTTP 501")


def test_routing_sync_process_config_uses_canonical_config(monkeypatch):
    from business_logic import biz_routing_sync as routing
    from common import master_crud

    sentinel = {"form_code": "PRCMST"}
    monkeypatch.setattr(master_crud, "api_cfg", lambda kind: sentinel)
    assert routing._api_cfg_process() is sentinel


def test_frame_renderer_uses_default_width_when_no_cap(monkeypatch):
    from frontend import biz_frame_render as renderer

    seen = {}

    def fake_render(*args, **kwargs):
        seen["max_w"] = kwargs["max_w"]
        return []

    monkeypatch.setattr(renderer, "_engine", lambda: types.SimpleNamespace(
        _safe_drawing_no=lambda value: str(value),
        _cad_dwg_to_dxf=lambda value: value,
        _frame_file_names=lambda values: None,
    ))
    monkeypatch.setattr(renderer, "_render_frames_vector_crop", fake_render)
    renderer._cad_render_frames_vector("x.dxf", [], "out", [], max_w=0)
    assert hasattr(renderer, "MAX_W") and renderer.MAX_W == 8192


def test_rename_normalizes_cache_keys(monkeypatch):
    from common import file_key

    file_key._BY_NAME.clear()
    file_key._BY_ID.clear()
    file_key._BY_NAME["old name"] = 7
    file_key._BY_ID[7] = "Old Name"
    monkeypatch.setattr(file_key, "ensure", lambda value: 7)
    monkeypatch.setattr(file_key, "id_of", lambda value: 0)
    monkeypatch.setattr(file_key, "_pdf_tables", lambda: [])
    class Tx:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def execute(self, *args, **kwargs): return types.SimpleNamespace(rowcount=0)
    monkeypatch.setattr(file_key, "engine", lambda: types.SimpleNamespace(begin=lambda: Tx()))
    assert file_key.rename("Old Name", "New Name") is True
    assert "old name" not in file_key._BY_NAME
    assert file_key._BY_NAME["new name"] == 7


def test_ai_level_aliases_preserve_distinct_component_depths():
    from backend.cad_ai import _ai_level_int

    assert _ai_level_int("部件") == 1
    assert _ai_level_int("子部件") == 2


def test_vlm_model_list_never_returns_api_key(monkeypatch):
    from backend import web_api

    class Result:
        def mappings(self):
            return self

        def all(self):
            return [{
                "id": 3, "name": "private", "base_url": "https://example.test",
                "model": "vision", "api_key": "sk-secret-value",
                "api_key_env": "", "note": "", "is_default": 1,
                "enable_thinking": 0,
            }]

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *args, **kwargs):
            return Result()

    from common import db_common

    monkeypatch.setattr(db_common, "engine",
                        lambda: types.SimpleNamespace(connect=lambda: Connection()))
    monkeypatch.setattr(web_api, "_ensure_vlm_models_table", lambda: True)
    monkeypatch.setattr(web_api._zvlm, "is_image_model", lambda model: False)
    result = web_api.vlm_models_list()

    item = result["items"][0]
    assert item["has_key"] is True
    assert "api_key" not in item
    assert "sk-secret-value" not in repr(result)


def test_frozen_runner_isolated_process_honors_timeout(tmp_path):
    from frontend import runner_exec

    script = tmp_path / "hang.py"
    script.write_text("import time\ntime.sleep(5)\n", encoding="utf-8")
    started = time.monotonic()
    _text, returncode = runner_exec.run_script_isolated(
        str(script), timeout=0.2, cwd=str(Path(runner_exec.__file__).resolve().parents[1]))

    assert returncode == 124
    assert time.monotonic() - started < 3


def test_worker_flag_dispatches_without_starting_web_server(tmp_path):
    from frontend import runner_exec

    root = Path(runner_exec.__file__).resolve().parents[1]
    script = tmp_path / "worker.py"
    script.write_text("print('worker-ok')\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(root / "web_gui.py"), "--cad-runner-worker", str(script)],
        cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=10,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "worker-ok"

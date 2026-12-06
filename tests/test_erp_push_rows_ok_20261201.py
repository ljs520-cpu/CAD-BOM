import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from business_logic import biz_erp_push_rows as pr


def _fake_item(args, code, goods_type=None):
    return {"fGoodsCode": code, "fGoodsName": args.get("name", ""),
            "fGoodsType": goods_type or "3", "fSortCode": args.get("sort_code", "")}


def test_partial_failure_is_not_ok_and_returns_retry_rows(monkeypatch):
    from business_logic import biz_erp_material_save as ms
    from common import sfapi_client as sf

    monkeypatch.setattr(ms, "inter_item", _fake_item)
    monkeypatch.setattr(ms, "verify_codes", lambda codes, cfg=None: {
        "ok": True, "found": ["A-OK"], "missing": ["B-FAIL"], "message": ""})
    monkeypatch.setattr(ms, "post_inter", lambda items, cfg=None: {
        "failed": [{"code": "B-FAIL", "reason": "ERP 拒绝"}], "message": ""})
    monkeypatch.setattr(sf, "ensure_reachable", lambda: None)

    rows = [
        {"uid": "u1", "name": "好件", "tab": "assembly", "code": "A-OK",
         "sort_code": "TY01", "make_type": "自制"},
        {"uid": "u2", "name": "坏件", "tab": "assembly", "code": "B-FAIL",
         "sort_code": "TY01", "make_type": "自制"},
    ]
    out = pr.push_rows(rows, bind=False, verify=True, auto_code=False)
    assert out["ok"] is False
    assert out["stats"]["failed"] == 1
    assert [r["uid"] for r in out["retry_rows"]] == ["u2"]

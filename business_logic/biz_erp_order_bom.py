# -*- coding: utf-8 -*-
"""订单 BOM 柜类接口（OrdBOM_CabinetsInter）报文构造 + 字段体检。

用户口径（2026-11-20）：
  · ERP 复核弹窗里加订单 BOM 的多个入口（字段体检 / 报文预览 / 推送）；
  · 当前 BOM 映射不到的字段必须逐项列出来，标清「当前值 / 来源 / 建议怎么取」，
    由用户判断从 ERP、图纸、人工还是其它系统补，程序不猜。

设计红线：
  1. 只使用 cad_parse_parts / 树节点里真实存在的字段；没有就留空并在 audit 里标 missing。
  2. 不从文件名、part_no 或名称里臆造拆单批次号、产品尺寸、颜色、品牌、价格等业务字段。
  3. 必填字段缺失时 push 直接拦截，不把半截报文发给 ERP。

接口文档：D:\\Desktop\\01_工作与流程\\工作内容\\ERP对接\\订单BOM柜类接口接口文档-v1.html
  POST /sfapi/action?code=OrdBOM_CabinetsInter
  顶层：fordno(必填) / Datas(object) / DataId(必填、唯一)
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any, Dict, Iterable, List, Optional, Tuple

ORDER_BOM_PATH = "/sfapi/action?code=OrdBOM_CabinetsInter"
ORDER_BOM_CODE = "OrdBOM_CabinetsInter"

# ---------------------------------------------------------------- 字段定义
# required 按接口文档「必填」列；source 是当前代码里真实取值来源，空串表示没有来源。
FIELD_DEFS: List[Dict[str, Any]] = []


def _f(group: str, field: str, label: str, required: bool = False,
       source: str = "", suggestion: str = "") -> None:
    FIELD_DEFS.append({
        "group": group,
        "field": field,
        "label": label,
        "required": bool(required),
        "source": source,
        "suggestion": suggestion,
    })


# 顶层
_f("顶层", "fordno", "拆单批次", True, "drawing_master.order_no / 树 order_no",
   "当前两者都为空；需从 ERP 拆单批次、订单号或人工录入取，不能拿文件名代替")
_f("顶层", "Datas", "数据内容", False, "本模块组装", "自动")
_f("顶层", "DataId", "数据同步ID", True, "每次生成 UUID", "自动生成；同批次重推是否允许重复由 ERP 侧确认")

# FgItem 产品
_f("FgItem", "fId", "自身ID", True, "bom_tree.id（本图产品行）",
   "自动；取库里主键，不再按名称现编")
_f("FgItem", "fOrdNo", "拆单批次", True, "同顶层 fordno", "同顶层缺口")
_f("FgItem", "fProducType", "产品类型", False, "产品 sort_code",
   "ERP 产品类型；当前树产品行未带 sort_code，可从产品主档/类别补")
_f("FgItem", "fGoodsCode", "产品编码", False, "bom_tree.erp_code（ERP 取号回填）",
   "该列为空时退解析行 erp_material_code；两者都空说明还没取号建档")
_f("FgItem", "fGoodsName", "产品名称", True, "产品 sort_name/name", "自动")
_f("FgItem", "fW", "成品宽度", True, "产品节点 fW / spec 第一段",
   "当前 tree 无产品尺寸；需产品三视图/图纸标题栏或 ERP 产品主档回传")
_f("FgItem", "fD", "成品深度", True, "产品节点 fD / spec 第二段", "同上")
_f("FgItem", "fH", "成品高度", True, "产品节点 fH / spec 第三段", "同上")
_f("FgItem", "fQty", "数量", True, "产品节点 qty，缺省 1", "自动")
_f("FgItem", "fRmQltCode", "材质代号", False, "", "ERP 产品主档材质")
_f("FgItem", "fRmQltName", "材质名称", False, "", "ERP 产品主档材质")
_f("FgItem", "fClrCode", "颜色代号", False, "", "ERP 花色/订单颜色")
_f("FgItem", "fClrName", "颜色名称", False, "", "ERP 花色/订单颜色")
_f("FgItem", "fBrandCode", "品牌代号", False, "", "ERP 产品主档品牌")
_f("FgItem", "fBrandName", "品牌名称", False, "", "ERP 产品主档品牌")
_f("FgItem", "fKitCode", "系列代号", False, "", "ERP 产品主档系列")
_f("FgItem", "fKitName", "系列名称", False, "", "ERP 产品主档系列")
_f("FgItem", "fStyleCode", "款式代号", False, "", "ERP 产品主档/订单款式")
_f("FgItem", "fStyleName", "款式名称", False, "", "ERP 产品主档/订单款式")
_f("FgItem", "fRetailPrice", "零售价", False, "", "ERP 价格表/订单")
_f("FgItem", "fFactoryPrice", "经销价", False, "", "ERP 价格表/订单")
_f("FgItem", "fBuyUnit", "计价单位", False, "产品 usage_unit", "自动；当前是「个」")
_f("FgItem", "fBuyUnitQty", "计价单位数量", False, "", "ERP 计价规则")
_f("FgItem", "fSetUpLocation", "安装位置", False, "", "订单安装明细/人工")
_f("FgItem", "fRoomNo", "房间号", False, "", "订单安装明细/人工")
_f("FgItem", "fRemark", "备注", False, "产品节点 note", "自动；当前为空")

# PtItem 板件
_f("PtItem", "fPId", "父件ID", True, "bom_tree.parent_id",
   "自动；库里父阶主键，原样下发")
_f("PtItem", "fid", "自身ID", True, "bom_tree.id", "自动；库里主键")
_f("PtItem", "fOrdNo", "拆单批次", True, "同顶层 fordno", "同顶层缺口")
_f("PtItem", "fgoodscode", "板件代号", True, "bom_tree.erp_code",
   "订单 BOM 必填；空/ERP 主档查不到会在缺口检查里拦下，可人工新增或选历史")
_f("PtItem", "fgoodsname", "板件名称", True, "name", "自动")
_f("PtItem", "fSizeDesc", "规格描述", False, "spec", "自动")
_f("PtItem", "fProdReq", "加工要求", False, "note / 工序", "当前部分行有备注，未结构化")
_f("PtItem", "fqty", "数量", True, "qty",
   "当前不少行 qty=0（图纸数量待核对）；需人工确认或图纸数量标注")
_f("PtItem", "fPartType", "板件类型", False, "sort_name / part_type", "自动")
_f("PtItem", "fBarCode", "正面条码", False,
   "drawing_no_db / drawing_no（图号）",
   "自动：图号写入 fBarCode；图号为空时退回原 barcode 字段")
_f("PtItem", "fBackBarCode", "背面条码", False, "", "ERP/生产条码系统")
_f("PtItem", "fdoortype", "门型代号", False, "", "CAD 门板节点/ERP 门型库")
_f("PtItem", "fGlueFaceType", "贴面类型", False, "", "ERP 工艺/图纸标注")
_f("PtItem", "fLinesDir", "纹路方向", False, "", "ERP 材质规则/图纸标注")
_f("PtItem", "fBasicMaterial", "板件基材", False, "material", "自动")
_f("PtItem", "fClrCode", "正面颜色代号", False, "", "ERP 花色/订单")
_f("PtItem", "fClrName", "正面颜色名称", False, "", "ERP 花色/订单")
_f("PtItem", "fBClrCode", "背面颜色代号", False, "", "ERP 花色/订单")
_f("PtItem", "fBClrName", "背面颜色名称", False, "", "ERP 花色/订单")
_f("PtItem", "fFL", "净长度", False, "net_l", "自动；为 0 的行需补板件尺寸")
_f("PtItem", "fFW", "净宽度", False, "net_w", "自动；为 0 的行需补板件尺寸")
_f("PtItem", "fFT", "净厚度", False, "net_h",
   "当前多数 net_h=0；需从板厚标注/材质规格取（不能拿净宽代替）")
_f("PtItem", "fCL", "开料长度", False, "", "开料优化/ERP 工艺；当前无开料尺寸")
_f("PtItem", "fCW", "开料宽度", False, "", "开料优化/ERP 工艺")
_f("PtItem", "fCT", "开料厚度", False, "", "开料优化/ERP 工艺")
_f("PtItem", "fAear", "板件面积", False, "net_l × net_w 计算", "自动（按净尺寸，单位 m²）")
_f("PtItem", "fWeight", "重量", False, "", "ERP 材质密度/板件重量规则")
_f("PtItem", "fGirth", "周长", False, "2×(net_l+net_w) 计算", "自动")
_f("PtItem", "fvolume", "体积", False, "net_l×net_w×net_h 计算", "厚度为 0 时算不出")
_f("PtItem", "fIfPfef", "是否封边", False, "封边行/备注推断",
   "当前封边行没有四边明细，只能按存在封边材料标 1；精确边号需拆 PrefInfo")
_f("PtItem", "fNotchRemark", "开槽说明", False, "note 含「开槽/锯口」时提取", "图纸标注/人工确认")
_f("PtItem", "fIfCornerCut", "是否切角", False, "note/工序推断", "图纸标注/CNC 文件")
_f("PtItem", "fCutRemark", "切角说明", False, "note 含「切角」时提取", "图纸标注/人工确认")
_f("PtItem", "fIfMoistProof", "是否防潮板", False, "", "ERP 材质属性")
_f("PtItem", "fIfPaint", "是否需油漆加工", False, "note/工序含「油漆」推断", "工序路线/图纸标注")
_f("PtItem", "fIfBroach", "是否需钻孔", False, "note/工序含「钻孔/孔」推断", "孔位几何/CAD 解析")
_f("PtItem", "fIfCnc", "是否需CNC加工", False, "工序含「CNC/雕刻」推断", "工序路线/CAD 解析")
_f("PtItem", "fIfMetalInstallation", "是否有预埋安装五金", False,
   "note/工序含「预埋/铁片」推断", "图纸标注/五金清单")
_f("PtItem", "fIfNStandard", "是否非标件", False, "", "订单非标清单/人工")
_f("PtItem", "fDrillType", "钻孔方式", False, "", "孔位几何/CNC 文件")
_f("PtItem", "fArtDes", "打孔工艺说明", False, "", "孔位几何/工艺")
_f("PtItem", "ffIsHinge", "是否需钻铰链孔", False, "门板/铰链推断", "门板五金清单")
_f("PtItem", "fFaceDrill1Qty", "正面孔数量", False, "", "孔位几何/CAD 解析")
_f("PtItem", "fFaceDrill2Qty", "背面孔数量", False, "", "孔位几何/CAD 解析")
_f("PtItem", "fFaceDrill3Qty", "侧面孔数量", False, "", "孔位几何/CAD 解析")
_f("PtItem", "fGroove1", "拉槽1类型", False, "", "槽几何/CAD 解析")
_f("PtItem", "fGroove1Size", "拉槽1尺寸", False, "", "槽几何/CAD 解析")
_f("PtItem", "fGroove2", "拉槽2类型", False, "", "槽几何/CAD 解析")
_f("PtItem", "fGroove2Size", "拉槽2尺寸", False, "", "槽几何/CAD 解析")
_f("PtItem", "fhandType", "拉手类型", False, "名称/备注含拉手时", "五金清单/图纸标注")
_f("PtItem", "fprefHnadleName", "封边形拉手名称", False, "", "门板工艺/五金清单")
_f("PtItem", "fprefHnadleH", "封边形拉手高度", False, "", "门板工艺/五金清单")
_f("PtItem", "fHoleSize", "拉手两孔间距", False, "", "五金规格/ERP 主档")
_f("PtItem", "fHandleQty", "拉手数量", False, "", "五金清单/图纸数量")
_f("PtItem", "fPaintDesc", "油漆方式", False, "", "ERP 工艺/图纸标注")
_f("PtItem", "fPaintArea", "涂装面积", False, "", "涂装工艺/面积计算")
_f("PtItem", "fcheckSum1", "特征码", False, "", "ERP 特征码规则")
_f("PtItem", "fIsSide", "是否调侧板", False, "名称含「侧板」推断", "自动；仅名称推断")
_f("PtItem", "fDaoType", "刀型", False, "", "ERP 刀型库/工艺")
_f("PtItem", "fDoorFaceRouting", "门板表面工艺", False, "", "门板工艺/ERP")
_f("PtItem", "fIfNeedDoorHelp", "是否需门板拉直器", False, "备注含「拉直器」推断", "图纸标注")
_f("PtItem", "fDoorHelpqty", "门板拉直器数量", False, "", "五金清单/图纸数量")
_f("PtItem", "fIffNoTBPPart", "是否薄背板", False, "名称含「背板」+厚度推断", "板厚确认")
_f("PtItem", "fRetailPrice", "零售价", False, "", "ERP 价格表")
_f("PtItem", "fFactoryPrice", "经销价", False, "", "ERP 价格表")
_f("PtItem", "fRemark", "备注", False, "note", "自动；当前多数行有中文标注")

# HwItem 五金
_f("HwItem", "fid", "自身ID", True, "bom_tree.id", "自动；库里主键")
_f("HwItem", "fPid", "父件ID", True, "bom_tree.parent_id", "自动；库里父阶主键，原样下发")
_f("HwItem", "fmaterialId", "素材ID", False, "", "ERP 五金主档")
_f("HwItem", "fOrdNo", "拆单批次", True, "同顶层 fordno", "同顶层缺口")
_f("HwItem", "fsubgoodscode", "五金编码", False, "bom_tree.erp_code",
   "为空说明该五金还没取号建档或 ERP 主档无此编码")
_f("HwItem", "fsubgoodsname", "五金名称", True, "name", "自动")
_f("HwItem", "fL", "长度", False, "net_l", "五金规格未识别；需 ERP 主档/规格")
_f("HwItem", "fw", "宽度", False, "net_w", "同上")
_f("HwItem", "fh", "高度", False, "net_h", "同上")
_f("HwItem", "fqty", "数量", True, "qty",
   "当前五金 qty=0（数量待核对）；需图纸/五金清单确认")
_f("HwItem", "funit", "单位", False, "usage_unit", "自动")
_f("HwItem", "fStcPropName", "结构属性", False, "", "ERP 主档/工艺")
_f("HwItem", "fRmQltCode", "材质代号", False, "", "ERP 五金主档")
_f("HwItem", "fRmQltName", "材质名称", False, "material", "自动；当前多数为空")
_f("HwItem", "fClrCode", "颜色代号", False, "", "ERP 主档/订单")
_f("HwItem", "fClrName", "颜色名称", False, "", "ERP 主档/订单")
_f("HwItem", "fBrandName", "品牌", False, "名称含品牌时", "ERP 五金主档")
_f("HwItem", "fRetailPrice", "零售价", False, "", "ERP 价格表")
_f("HwItem", "fFactoryPrice", "经销价", False, "", "ERP 价格表")
_f("HwItem", "fIfYm", "是否预埋五金", True, "名称/备注含「预埋/铁片」推断",
   "普通五金默认 0；预埋件需人工确认")
_f("HwItem", "fMaterielType", "物料分类", False, "sort_name", "自动；当前多为空")
_f("HwItem", "fHardwaretype", "五金分类", False, "part_type", "自动；当前多为空")
_f("HwItem", "fPidType", "所属类分类", False, "", "父件分类/ERP")
_f("HwItem", "fremark", "备注", False, "note", "自动")

# PrefInfo 封边
_f("PrefInfo", "ID", "自身ID", True,
   "bom_tree.id（宿主板件下的封边材料行，多边加 #S边号）",
   "同名封边料按宿主板件归属取行，不按顺序猜")
_f("PrefInfo", "fPId", "父阶ID", True,
   "认领到的板件 bom_tree.id；认不到取树里封边行的 parent_id/宿主板件 id，绝不发中文名",
   "同名板件或缺 _host_key 时会同时匹配多块板，需人工指定所属板件")
_f("PrefInfo", "fOrdNo", "拆单批次", True, "同顶层 fordno", "同顶层缺口")
_f("PrefInfo", "fSNO", "边", True, "", "封边行未拆四边；需按边拆成 1~4 条")
_f("PrefInfo", "fClrCode", "颜色代号", False, "", "ERP 封边花色")
_f("PrefInfo", "fClrName", "颜色名称", False, "", "ERP 封边花色")
_f("PrefInfo", "fL", "封边长度", False, "", "按板件边长/封边边号计算；当前无四边明细")
_f("PrefInfo", "fW", "板材厚度", False, "", "板厚标注/材质规格")
_f("PrefInfo", "fT", "封边条厚度", False, "名称「1.5t」解析", "自动")
_f("PrefInfo", "fEdgeType", "封边方式", False, "名称「3D」", "自动")

# 几何/属性子表：当前没有结构化来源，逐项列出避免漏项
for _field, _label in [
    ("fordno", "拆单批次"), ("fpid", "父ID"), ("GAPINDEX", "GAPINDEX"),
    ("GAPPOS", "GAPPOS"), ("GAPSHAPE", "GAPSHAPE"), ("GAPOFFSET", "GAPOFFSET"),
    ("GAPSIZEX", "GAPSIZEX"), ("GAPSIZEZ", "GAPSIZEZ"),
    ("ROUNDRECTR1", "ROUNDRECTR1"), ("ROUNDRECTR2", "ROUNDRECTR2"),
    ("ROUNDRECTR3", "ROUNDRECTR3"), ("ROUNDRECTR4", "ROUNDRECTR4"),
    ("GAPOFFSETX", "GAPOFFSETX"), ("GAPOFFSETY", "GAPOFFSETY"),
]:
    _f("gap", _field, _label, False, "", "当前无板件缺口几何；需从 CAD/CNC 解析")

for _field, _label in [
    ("fordno", "拆单批次"), ("fPId", "父ID"), ("GROOVECNCTYPE", "GROOVECNCTYPE"),
    ("GROOVEINDEX", "GROOVEINDEX"), ("FACEINDEX", "FACEINDEX"),
    ("INDEXOFFACE", "INDEXOFFACE"), ("STARTX", "STARTX"), ("STARTY", "STARTY"),
    ("ENDX", "ENDX"), ("ENDY", "ENDY"), ("DEPTH", "DEPTH"), ("WIDTH", "WIDTH"),
]:
    _f("groove", _field, _label, False, "", "当前无板件槽几何；需从 CAD/CNC 解析")

for _field, _label in [
    ("fordno", "拆单批次"), ("fPId", "父ID"), ("HOLECNCTYPE", "HOLECNCTYPE"),
    ("HOLEINDEX", "HOLEINDEX"), ("FACEINDEX", "FACEINDEX"),
    ("INDEXOFFACE", "INDEXOFFACE"), ("DRILLTYPE", "DRILLTYPE"),
    ("DRILLMODEVERT", "DRILLMODEVERT"), ("DRILLMODEHORZ", "DRILLMODEHORZ"),
    ("STARTX", "STARTX"), ("STARTY", "STARTY"), ("STARTZ", "STARTZ"),
    ("holecount", "holecount"), ("SPACING", "SPACING"), ("DIAM", "DIAM"),
    ("DEPTH", "DEPTH"), ("ANGLE", "ANGLE"),
]:
    _f("hole", _field, _label, False, "", "当前无板件孔几何；需从 CAD/CNC 解析")

for _field, _label in [
    ("fID", "中间表ID"), ("fColumnName", "属性名称"), ("fColumnValue", "属性值"),
]:
    _f("PropertyItem", _field, _label, False, "", "当前无属性明细；需 ERP/图纸补充")

GROUP_LABELS = {
    "顶层": "顶层",
    "FgItem": "FgItem 产品",
    "PtItem": "PtItem 板件",
    "HwItem": "HwItem 五金",
    "PrefInfo": "PrefInfo 封边",
    "gap": "gap 板件缺口",
    "groove": "groove 板件槽",
    "hole": "hole 板件孔",
    "PropertyItem": "PropertyItem 属性",
}


# ---------------------------------------------------------------- 基础工具
def _s(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _num(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _filled(v: Any) -> bool:
    """0 视为未知/未填；接口必填尺寸/数量里 0 没有业务意义。"""
    if v is None:
        return False
    if isinstance(v, str):
        return v.strip() != ""
    if isinstance(v, (int, float)):
        return float(v) != 0.0
    return True


def _first(*vals: Any) -> Any:
    for v in vals:
        if _filled(v):
            return v
    return None


_DIM_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:×|x|X|\*)\s*(\d+(?:\.\d+)?)\s*(?:×|x|X|\*)\s*(\d+(?:\.\d+)?)")


def _parse_dims(text: Any) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    m = _DIM_RE.search(_s(text))
    if not m:
        return None, None, None
    return _num(m.group(1)), _num(m.group(2)), _num(m.group(3))


def _extra_val(p: Dict[str, Any], key: str) -> Any:
    """从解析行 extra_json 取字段（旧库也保存了 length/width/thickness）。"""
    ex = (p or {}).get("extra_json")
    if isinstance(ex, str):
        try:
            ex = json.loads(ex or "{}")
        except (TypeError, ValueError):
            ex = {}
    return ex.get(key) if isinstance(ex, dict) else None


def _row_dim(p: Dict[str, Any], net_key: str, extra_key: str) -> Optional[float]:
    """净尺寸优先 net_*，为 0/空时退回 extra_json 的 length/width/thickness。"""
    v = _num((p or {}).get(net_key))
    if v:
        return v
    v = _num(_extra_val(p, extra_key))
    return v if v else None


_EDGE_CODE_RE = re.compile(r"边\s*([01]{2,4})")


def _edge_sides(note: Any) -> List[int]:
    """从封边备注「边1011×1件」解析四边标记，返回 fSNO 列表（1~4）。

    位序：1/2=前后（板长），3/4=左右（板宽）。没有标记返回空，不默认 1。
    """
    m = _EDGE_CODE_RE.search(_s(note))
    if not m:
        return []
    code = m.group(1)
    return [i + 1 for i, ch in enumerate(code) if ch == "1"]


def _process_names(p: Dict[str, Any]) -> str:
    raw = p.get("processes_json")
    if not raw:
        return ""
    if isinstance(raw, list):
        names = []
        for it in raw:
            if isinstance(it, dict):
                names.append(_s(it.get("name") or it.get("proc_name") or it.get("code")))
            else:
                names.append(_s(it))
        return ";".join(x for x in names if x)
    if isinstance(raw, str):
        try:
            val = json.loads(raw)
            return _process_names({"processes_json": val})
        except Exception:                                            # noqa: BLE001
            return raw
    return _s(raw)


def _walk(node: Any) -> Iterable[Dict[str, Any]]:
    if not isinstance(node, dict):
        return
    yield node
    for ch in (node.get("children") or []):
        yield from _walk(ch)


def _find_product_node(tree: Dict[str, Any]) -> Dict[str, Any]:
    """找「产品」节点：优先 type=product，其次 goods_type=1 且有 sort_code。"""
    nodes = list(_walk(tree or {}))
    for n in nodes:
        if _s(n.get("type")) == "product":
            return n
    for n in nodes:
        if n.get("goods_type") == 1 and _s(n.get("sort_code")):
            return n
    return {}


def _product_dims(product: Dict[str, Any]) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    """产品尺寸只认结构化字段或产品 spec；不从板件反推。

    ★ 2026-11-30（BTT1174 实报 FgItem.fW/fD/fH 为空）：树产品节点现在由
      `bom_view.products` 回填 `net_l/net_w/net_h`，规格可能为空；净尺寸就是
      产品三视图/标题栏的成品外廓，必须与 spec 同源参与报价，不能再只认 fW/fD/fH。
    """
    w = _num(_first(product.get("fW"), product.get("product_w"), product.get("width"),
                    product.get("net_l")))
    d = _num(_first(product.get("fD"), product.get("product_d"), product.get("depth"),
                    product.get("net_w")))
    h = _num(_first(product.get("fH"), product.get("product_h"), product.get("height"),
                    product.get("net_h")))
    if w and d and h:
        return w, d, h
    return _parse_dims(product.get("spec"))


# ---------------------------------------------------------------- 分类
_EDGE_TOKENS = ("封边条", "封边带", "edge band", "封边")
# 封边条被物料主档改写成 ERP 点分编码时的形态（1.05.01.0770 / 02.03.001）
_EDGE_CODE_RE = re.compile(r"^\d+(\.\d+){2,}$")
_HW_TOKENS = (
    "滑轨", "导轨", "铰链", "合页", "门吸", "拉手", "拉直器", "调节脚", "支撑脚",
    "连接铁片", "铁片", "预埋", "膨胀", "螺丝", "螺母", "电源", "触摸开关", "灯带",
    "变压器", "插座", "五金",
)
_BOARD_TOKENS = (
    "侧板", "顶板", "底板", "背板", "层板", "门板", "面板", "台面", "横条", "竖条",
    "木块", "抽屉", "板", "面", "条", "档", "框",
)
_MATERIAL_TOKENS = ("水曲柳", "松木", "岩板", "多层板", "密度板", "颗粒板", "中纤板", "夹板")


def _is_edge(p: Dict[str, Any]) -> bool:
    """是不是封边条行（判据只认封边语义，不再拿 part_no 后缀猜）。

    ★ 2026-12-02（用户实报「订单 BOM 传部件中横管/下横管/横管，父阶 id 和本身 id 对不上」）：
      旧兜底是 `<板件>-M2 + 材料 + 按米计量` 就算封边条 —— 而 M1/M2/M3 只是图纸里的
      材料序号，管材（中橫管 04-M2、下橫管 05-M2、橫管 13-M2/17-M2）全部被误判成封边，
      于是它们不走材料段、改走封边段，ID 退回解析行的件号（BTT1174-04-M2），
      父阶也退回件号（BTT1174-04）—— ERP 里两个 ID 都不存在。
      派生封边行的名称本来就是「封边条」（或该料在物料库里的展示名），
      名称被物料主档改写成点分编码时也能靠 code 形态识别，不需要猜后缀。
    """
    name = _s(p.get("name")) + " " + _s(p.get("material"))
    if any(t in name.lower() for t in _EDGE_TOKENS):
        return True
    # 派生标记（biz_analysis_materials 派生封边行会写 _mat_kind / remark）
    if _s(p.get("_mat_kind")) == "edge":
        return True
    if _s(p.get("remark")).startswith("分析材料·封边"):
        return True
    # 名称/材质被物料主档改写成 ERP 点分编码（如 1.05.01.0770）→ 仍是封边条
    if _s(p.get("category")).startswith("材料") and _s(p.get("usage_unit")) == "m":
        for v in (_s(p.get("name")), _s(p.get("material"))):
            if _EDGE_CODE_RE.match(v):
                return True
    return False


def _is_product_row(p: Dict[str, Any]) -> bool:
    """产品行判定（口径来源：本模块 `_is_board` 原有的 guard —— 产品行已在
    FgItem 单独处理）。

    ★ 2026-11-21 审查补修：`_is_hardware` 原来没有这道 guard，外购成品产品
    （make_type=外购）会同时进 FgItem 和 HwItem，同一件推两遍。
    """
    return bool(p.get("_is_product_row")) or p.get("goods_type") == 1 \
        or _s(p.get("type")) == "product"


def _is_process_row(p: Dict[str, Any]) -> bool:
    """工序行判定：工序不是货品，绝不能进订单 BOM 的 PtItem/HwItem。

    口径来源：`common/bom_type_dict`（用户口径「我加了个 10=工序」、
    「工序不是货品 → 准入闸 is_procurable_material 会因 !=2 挡住」）；
    `biz_cad_recognize.py:6433/6481-6482` 工序行 category/node_type 写「工序件」且
    make_type=自制（旧判定会把它当「自制件默认是板件」推进 PtItem）；
    `business_logic/biz_erp_match.py:429` 已按 node_type==process 排除。
    """
    if p.get("_is_process"):
        return True
    if p.get("goods_type") == 10:
        return True
    return (_s(p.get("category")).startswith("工序")
            or _s(p.get("node_type")).startswith("工序"))


def _is_material_row(p: Dict[str, Any]) -> bool:
    if p.get("_selfmat") or _s(p.get("kind")) == "mat":
        return True
    if _s(p.get("category")).startswith("材料"):
        return True
    # ★ 2026-11-21 审查补修（口径来源：`biz_cad_recognize.py:6623-6634` 几何量算出来的
    #   采购原材料行写 category/node_type="原材料"、make_type=外购、
    #   part_no="RAW-<材质>"，名字还是 "%s板"（如「多层板板」））：旧判定只认
    #   category=="材料"，这类行会掉进 `_is_board` 的「板」词分支 →
    #   2440×1220×18 的**采购板材**被当柜体成品板件推给 ERP PtItem。
    if (_s(p.get("category")).startswith("原材料")
            or _s(p.get("node_type")).startswith("原材料")
            or _s(p.get("part_no")).startswith("RAW-")):
        return True
    return False


def _is_board(p: Dict[str, Any]) -> bool:
    # _build_tree_for() 的 parts 里混着产品行（_is_product_row / goods_type=1），
    # 它不是板件；产品行已在 FgItem 单独处理，必须在这里排除，否则会被当成
    # 600×280×1450 的「板件」混进 PtItem。
    if _is_product_row(p) or _is_process_row(p):
        return False
    if _is_edge(p) or _is_material_row(p):
        return False
    name = _s(p.get("name"))
    if any(t in name for t in _BOARD_TOKENS):
        return True
    # 自制件默认是板件；外购件没有板材词就不算
    return _s(p.get("make_type")) == "自制" and not any(t in name for t in _HW_TOKENS)


def _is_hardware(p: Dict[str, Any]) -> bool:
    if _is_product_row(p) or _is_process_row(p):
        return False
    if _is_edge(p) or _is_material_row(p) or _is_board(p):
        return False
    name = _s(p.get("name"))
    if any(t in name for t in _HW_TOKENS):
        return True
    return _s(p.get("make_type")) == "外购"


# ---------------------------------------------------------------- bom_tree 主键映射
# ★ 2026-11-24 用户口径（附 bom_tree 表截图）：
#   「推送订单BOM接口，得传我数据库存的 id 就是本身 id，然后 parent_id 就是父级 id，
#     fGoodsCode 就是 erp 编号」
#   报文自身 ID / 父阶 ID / 货品编码一律取表里的事实，不在报文侧凭名称现编：
#     FgItem.fId        = bom_tree.id（本图产品行）
#     PtItem.fid        = bom_tree.id          PtItem.fPId   = bom_tree.parent_id
#     HwItem.fid        = bom_tree.id          HwItem.fPid   = bom_tree.parent_id
#     *.fgoodscode / fsubgoodscode / FgItem.fGoodsCode = bom_tree.erp_code
#   id 是 IDENTITY，parent_id 由落库时 `biz_bom_sheet_export._backfill_parent_id`
#   按 level_path 回填（"1.1.2" 的父是 "1.1"），两者都是库里的真实层级事实。
_BT_ID_COLS = ("seq", "id", "parent_id", "level_path", "goods_type", "node_type",
               "name", "part_no", "spec", "parent", "erp_code", "drawing_no")

_FOREIGN_SUFFIX_RE = re.compile(r"[（(]\s*外购\s*[）)]")


def _bt_key(s: Any) -> str:
    """bom_tree 行匹配键：去「（外购）」后缀、去全部空白、大写。"""
    t = _FOREIGN_SUFFIX_RE.sub("", _s(s))
    t = re.sub(r"\s+", "", t).replace("\u3000", "")
    return t.upper()


# 柜体板件构件簇：复核绑定时可能把同一物理板件写成同义词（隔板/侧板/中板/立板），
# 精确键对不上时，按「位置前缀 + 构件簇」归并；簇外的词保持原样，不强行合并。
_PANEL_POS = ("左", "右", "中", "前", "后", "上", "下", "内", "外")
_PANEL_CLUSTERS = (
    ("竖板", ("侧板", "隔板", "中板", "立板", "旁板")),
    ("门", ("门板", "门扇")),
    ("层板", ("层板", "搁板")),
    ("顶板", ("顶板", "上盖")),
    ("底板", ("底板",)),
    ("背板", ("背板",)),
)


def _panel_parts(name: Any) -> tuple:
    """拆成 (位置前缀, 构件簇, 归一原串)；识别不出簇时 cluster 为空。"""
    t = _bt_key(name)
    pos = ""
    for p in _PANEL_POS:
        if t.startswith(p):
            pos = p
            break
    cluster = ""
    for cl, words in _PANEL_CLUSTERS:
        if any(w in t for w in words):
            cluster = cl
            break
    return pos, cluster, t


def _bom_tree_index(key: str) -> Dict[str, Any]:
    """读本图 bom_tree 全部主键行 → {rows, by_key, product}。读不到返回空结构，不抛。"""
    out: Dict[str, Any] = {"rows": [], "by_key": {}, "product": None}
    try:
        from sqlalchemy import text
        try:
            from common.master_crud import engine as _bt_eng
        except Exception:                                          # noqa: BLE001
            from common import db_common as _dbc_mod
            _bt_eng = _dbc_mod.engine
        with _bt_eng().connect() as c:
            rows = c.execute(text(
                "SELECT " + ",".join(_BT_ID_COLS) + " FROM bom_tree "
                "WHERE pdf_name=:k ORDER BY seq"), {"k": key}).mappings().all()
        out["rows"] = [dict(r) for r in rows]
    except Exception:                                              # noqa: BLE001
        return out
    idx: Dict[str, List[Dict[str, Any]]] = {}
    for r in out["rows"]:
        for k in (_bt_key(r.get("name")), _bt_key(r.get("part_no"))):
            if not k:
                continue
            bucket = idx.setdefault(k, [])
            if not any(x.get("id") == r.get("id") for x in bucket):
                bucket.append(r)
    out["by_key"] = idx
    for r in out["rows"]:
        if _s(r.get("node_type")) == "product":
            out["product"] = r
            break
    if out["product"] is None:       # 没有 product 行时，按 level_path 顶层下一级兜底
        for r in out["rows"]:
            if _s(r.get("level_path")) == "1.1":
                out["product"] = r
                break
    return out


def _bom_link_index(key: str) -> Dict[str, Dict[str, str]]:
    """读本图 erp_bom_link 已映射编码 → {p:{归一part_no:code}, n:{归一name:code}}。

    板件/五金的 ERP 编码在复核绑定后只落在 link 表，解析行 erp_material_code 与
    bom_tree.erp_code 常为空；推送报文必须回查这张表兜底，否则 fgoodscode 全空。
    approved 优先：先放非 approved，approved 后写覆盖；读不到返回空索引，不抛。
    """
    idx: Dict[str, Any] = {"p": {}, "n": {}, "rows": []}
    if not key:
        return idx
    try:
        from sqlalchemy import text
        try:
            from common.master_crud import engine as _eng
        except Exception:                                          # noqa: BLE001
            from common import db_common as _dbc_mod
            _eng = _dbc_mod.engine
        with _eng().connect() as c:
            rows = c.execute(text(
                "SELECT part_no, name, material_code, match_status FROM erp_bom_link "
                "WHERE pdf_name=:k AND ISNULL(material_code,'')<>''"),
                {"k": key}).mappings().all()
        for r in rows:
            code = _s(r.get("material_code"))
            if not code:
                continue
            approved = _s(r.get("match_status")) == "approved"
            pn_raw, nm_raw = _s(r.get("part_no")), _s(r.get("name"))
            pn, nm = _bt_key(pn_raw), _bt_key(nm_raw)
            if pn:
                if approved or pn not in idx["p"]:
                    idx["p"][pn] = code
            if nm:
                if approved or nm not in idx["n"]:
                    idx["n"][nm] = code
            idx["rows"].append({
                "code": code, "pn_raw": pn_raw, "nm_raw": nm_raw,
                "pk": pn, "nk": nm,
                "pp": _panel_parts(pn_raw), "np": _panel_parts(nm_raw),
            })
    except Exception:                                              # noqa: BLE001
        pass
    return idx


def _same_panel(a: tuple, b: tuple) -> bool:
    """同构件簇且位置前缀一致（含「都无位置」）；簇为空不参与归并。"""
    return bool(a[1]) and a[1] == b[1] and a[0] == b[0]


def _link_code(idx: Dict[str, Any], part_no: Any, name: Any) -> str:
    """取 link 表编码：part_no 优先、name 兜底；精确键 → 构件簇+位置同义归并。"""
    if not idx:
        return ""
    pn, nm = _bt_key(part_no), _bt_key(name)
    if pn and pn in idx["p"]:
        return idx["p"][pn]
    if nm and nm in idx["n"]:
        return idx["n"][nm]
    # 复核规范名与解析同义词（隔板/侧板、门板/门扇）对不上时，按位置+构件簇归并。
    qp, qn = _panel_parts(part_no), _panel_parts(name)
    cands = []
    for row in idx.get("rows", []):
        if (qp[1] and _same_panel(qp, row["pp"])) or (qn[1] and _same_panel(qn, row["np"])):
            cands.append(row)
    if not cands:
        return ""
    codes = {c["code"] for c in cands}
    if len(codes) == 1:
        return cands[0]["code"]
    # 多义时优先总成/组件候选；仍不唯一则留空，不猜编码。
    assembly = [c for c in cands if any(kw in (c["pn_raw"] + c["nm_raw"])
                                        for kw in ("组件", "总成"))]
    if assembly and len({c["code"] for c in assembly}) == 1:
        return assembly[0]["code"]
    return ""


def _merge_erp_codes_from_views(key: str, parts: List[Dict[str, Any]]) -> int:
    """把已落库的 bom_view / assemblies 编码并回 parts，统一订单 BOM 的取值入口。

    2026-11-30 用户实报「材料部件 ERP 编号都有、已保存，订单 BOM 还报空」：
    页面可写的位置不止 `cad_parse_parts.erp_material_code`，历史数据还可能落在
    `bom_view.parts[node_key].erp_material_code` 或 `assemblies_json[].erp_material_code`。
    旧实现只读当前 parts + bom_tree 快照，导致「界面有码、报文没码」。
    这里只做只读合并：已存在 parts 的码优先，空码才从另外两个视图取，绝不覆盖人工值。
    """
    if not parts:
        return 0
    idx: Dict[str, str] = {}
    try:
        from sqlalchemy import text
        from common import db_common as _dbc
        with _dbc.engine().connect() as c:
            row = c.execute(text(
                "SELECT TOP 1 bom_view_json, assemblies_json, parts_json FROM cad_parse_result "
                "WHERE pdf_name=:k ORDER BY updated_at DESC"
            ), {"k": key}).mappings().first()
        if not row:
            return 0

        def _put(raw: Any, code: Any) -> None:
            _k, _c = _bt_key(raw), _s(code)
            if _k and _c:
                idx.setdefault(_k, _c)

        try:
            view = json.loads(row.get("bom_view_json") or "{}")
        except Exception:                                      # noqa: BLE001
            view = {}
        for vk, vp in ((view.get("parts") or {}) if isinstance(view, dict) else {}).items():
            if not isinstance(vp, dict):
                continue
            code = _s(vp.get("erp_material_code")) or _s(vp.get("erp_code"))
            _put(vk, code)
            _put(vp.get("node_key"), code)
            _put(vp.get("part_no"), code)
        try:
            asms = json.loads(row.get("assemblies_json") or "[]")
        except Exception:                                      # noqa: BLE001
            asms = []
        for a in (asms if isinstance(asms, list) else []):
            if not isinstance(a, dict):
                continue
            code = _s(a.get("erp_material_code"))
            _put(a.get("node_key"), code)
            _put(a.get("part_no"), code)
        try:
            saved_parts = json.loads(row.get("parts_json") or "[]")
        except Exception:                                      # noqa: BLE001
            saved_parts = []
        for p in (saved_parts if isinstance(saved_parts, list) else []):
            if not isinstance(p, dict):
                continue
            code = _s(p.get("erp_material_code"))
            _put(p.get("node_key"), code)
            _put(p.get("part_no"), code)
        # ★ 2026-11-30：BOM 树读接口会用 erp_bom_link 做「只补空」的展示回填；
        #   订单 BOM 旧实现只对产品行查 link，部件/材料行仍读 parts → 页面有码、
        #   报文没码。这里把 link 的已批准码也并进 parts，读侧只保留一个入口。
        try:
            with _dbc.engine().connect() as c:
                _links = c.execute(text(
                    "SELECT part_no, name, material_code FROM erp_bom_link "
                    "WHERE pdf_name=:k AND LTRIM(RTRIM(ISNULL(material_code,'')))<>'' "
                    "ORDER BY CASE WHEN match_status='approved' THEN 0 ELSE 1 END, updated_at DESC"
                ), {"k": key}).mappings().all()
            for lk in _links:
                code = _s(lk.get("material_code"))
                _put(lk.get("part_no"), code)
                _put(lk.get("name"), code)
        except Exception:                                      # noqa: BLE001
            pass
    except Exception:                                          # noqa: BLE001
        return 0

    filled = 0
    for p in parts:
        if not isinstance(p, dict) or _s(p.get("erp_material_code")):
            continue
        for raw in (p.get("node_key"), p.get("part_no")):
            code = idx.get(_bt_key(raw))
            if code:
                p["erp_material_code"] = code
                filled += 1
                break
    if filled:
        print("[订单BOM] 从 bom_view/assemblies 回填 ERP 编码 %d 行" % filled, flush=True)
    return filled


def _material_master_code(mats: List[Dict[str, Any]]) -> Dict[str, str]:
    """批量给材料行取 ERP 材料品号（与标准 BOM 推送完全同口径）。

    材料行（刨花板基材、辅料）的编码只存在物料主档 material_master 的
    match_key 上（按 part_no → material → name 依次认），所以先按材质键批量
    预热 `biz_erp_push` 的主档缓存，再逐行取 `material_code` 并做 M- 前缀归一
    （数夫材料档号带 `M-`，见 biz_erp_push._erp_code）。取不到返回空，不抛。
    """
    out: Dict[str, str] = {}
    if not mats:
        return out
    try:
        from business_logic import biz_erp_push as _ep
    except Exception:                                              # noqa: BLE001
        return out
    keys: List[str] = []
    for p in mats:
        for kf in ("part_no", "material", "name"):
            k = _s(p.get(kf))
            if k:
                keys.append(k)
    try:
        _ep._preload_master_codes(list(dict.fromkeys(keys)))
    except Exception:                                              # noqa: BLE001
        pass
    for p in mats:
        for kf in ("part_no", "material", "name"):
            k = _s(p.get(kf))
            if not k:
                continue
            try:
                mc = _ep._master_code_by_key(k)
            except Exception:                                      # noqa: BLE001
                mc = ""
            if mc:
                try:
                    out[id(p)] = _ep._erp_code(mc)
                except Exception:                                  # noqa: BLE001
                    out[id(p)] = mc
                break
    return out


def _bt_take(bt: Dict[str, Any], used: set, *keys: Any) -> Optional[Dict[str, Any]]:
    """按名称/图号键取第一条未被占用的 bom_tree 行（同名多行按 seq 顺序发）。"""
    idx = bt.get("by_key") or {}
    for k in keys:
        k = _bt_key(k)
        if not k:
            continue
        for r in (idx.get(k) or []):
            if r.get("id") in used:
                continue
            used.add(r.get("id"))
            return r
    return None


def _bt_lookup(bt: Dict[str, Any], *keys: Any) -> Optional[Dict[str, Any]]:
    """只查不占位：取名称/图号命中的第一条（结构行优先）。给「先找宿主行」用。"""
    for k in keys:
        k = _bt_key(k)
        if not k:
            continue
        rows = (bt.get("by_key") or {}).get(k) or []
        for r in rows:
            if _s(r.get("node_type")) == "part":
                return r
        if rows:
            return rows[0]
    return None


def _bt_take_child(bt: Dict[str, Any], used: set, parent_id: Any,
                   *keys: Any) -> Optional[Dict[str, Any]]:
    """只在指定父行（bom_tree.parent_id）的子行里按名称/图号取，未命中返回 None。

    封边行专用：同名封边料在每个板件下都有一条（01顶板-M2 / 02左侧板-M2…），
    全局按 seq 配对容易错位；先认宿主板件、再在它的子行里取，才是真事实。
    """
    pid = _s(parent_id)
    if not pid:
        return None
    for k in keys:
        k = _bt_key(k)
        if not k:
            continue
        for r in ((bt.get("by_key") or {}).get(k) or []):
            if r.get("id") in used or _s(r.get("parent_id")) != pid:
                continue
            used.add(r.get("id"))
            return r
    return None


def _bt_edge_host(bt: Dict[str, Any], p: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """封边行所属板件在 bom_tree 里的那一行（只查不占位）。

    解析行的 parent 是板件**名称**（如「01顶板」），part_no 形如「01-M2」；
    宿主键优先 _host_key/_mat_of，其次去掉 -M2/-E2 后缀的 part_no，最后才是
    parent/parent_name。命中的必须是 part 行，不能是封边条自己。
    """
    raw_keys = []
    for k in ("_host_key", "_mat_of"):
        v = _s(p.get(k))
        if v:
            raw_keys.append(v)
    pn = re.sub(r"-(M|E)\d+$", "", _s(p.get("part_no")))
    if pn:
        raw_keys.append(pn)
    for k in ("parent", "parent_name"):
        v = _s(p.get(k))
        if v:
            raw_keys.append(v)
    for k in raw_keys:
        r = _bt_lookup(bt, k)
        if not r or _s(r.get("node_type")) != "part":
            continue
        if "封边" in _bt_key(r.get("name")):
            continue
        return r
    return None


def _bt_edge_child(bt: Dict[str, Any], parent_id: Any, p: Dict[str, Any],
                   used: Optional[set] = None) -> Optional[Dict[str, Any]]:
    """在宿主板件下取这条封边对应的 bom_tree 材料行。

    树里的封边行名称是「封边条(1.05.01.0770)（外购）」、part_no 是 ERP 编号
    「1.05.01.0770」，解析行却是 name=封边条、part_no=01-M2 —— 精确键永远对不上。
    这里按「同父 + 封边语义 + ERP 编码/名称前缀」匹配，命中即可复用树里的 id/parent_id。
    """
    pid = _s(parent_id)
    if not pid:
        return None
    code = _s(p.get("erp_material_code"))
    pname = _bt_key(p.get("name"))
    pno = _bt_key(p.get("part_no"))
    cands = []
    for r in (bt.get("rows") or []):
        if _s(r.get("parent_id")) != pid or _s(r.get("node_type")) != "part":
            continue
        if used is not None and r.get("id") in used:
            continue
        rn = _bt_key(r.get("name"))
        rp = _bt_key(r.get("part_no"))
        rc = _s(r.get("erp_code"))
        is_edge_name = ("封边" in rn) or ("封边" in pname)
        if not is_edge_name:
            continue
        score = 0
        if code and rc and code == rc:
            score += 4
        if pname and rn and (rn.startswith(pname) or pname.startswith(rn)):
            score += 2
        if pno and rp and pno == rp:
            score += 1
        if score:
            cands.append((score, r))
    if not cands:
        return None
    cands.sort(key=lambda x: -x[0])
    r = cands[0][1]
    if used is not None:
        used.add(r.get("id"))
    return r


# ---------------------------------------------------------------- 树加载
def _load_tree_saved(key: str) -> Optional[Dict[str, Any]]:
    """订单 BOM 专用：直接读已落库的 cad_parse_parts，不重建树/不做材料派生。

    2026-11-23 用户口径：页面加载/体检不得再调 ERP、也不该重跑解析链路；
    解析结果与产品编码都已经保存好，这里只做只读拼装。
    """
    try:
        from backend import engine_bom as _m
        rec = _m.db_load_parse(key) or {}
        parts = rec.get("parts") or []
        if not parts:
            return None
        prod = next((p for p in parts if _is_product_row(p)), None) or {}
        if not prod:
            return None
        product = dict(prod)
        product["type"] = "product"
        product["children"] = []
        product["product_name"] = _s(rec.get("product_name") or prod.get("name") or key)
        product["product_no"] = _s(rec.get("product_no") or prod.get("part_no"))
        # 产品编码：解析行有就用解析行；没有就取已落库的 ERP 编号回填表。
        code = _s(prod.get("erp_material_code"))
        if not code:
            # ★ 2026-11-30：bom_view.products 也是产品身份的已落库入口；
            #   _load_tree_saved 旧实现只回查 erp_bom_link，产品码存在视图里时
            #   会判空。按 prefix/part_no/name 命中后只补空，不覆盖行值。
            try:
                _bv = (rec.get("bom_view") or {})
                _bps = (_bv.get("products") or {}) if isinstance(_bv, dict) else {}
                _pv = _bps.get(str(prod.get("product_prefix") or "").strip()) or {}
                if not _pv:
                    _pv = next((x for x in _bps.values()
                                if isinstance(x, dict)
                                and (_s(x.get("part_no")) == _s(prod.get("part_no"))
                                     or _s(x.get("name")) == _s(prod.get("name")))), {})
                code = _s((_pv or {}).get("erp_material_code"))
            except Exception:                                      # noqa: BLE001
                code = ""
        if not code:
            try:
                from sqlalchemy import text
                from common import db_common as _dbc
                with _dbc.engine().connect() as c:
                    code = _s(c.execute(text(
                        "SELECT TOP 1 material_code FROM erp_bom_link "
                        "WHERE pdf_name=:k AND (part_no=:p OR name=:n) "
                        "AND material_code<>'' "
                        "ORDER BY CASE WHEN match_status='approved' THEN 0 ELSE 1 END"
                    ), {"k": key, "p": _s(prod.get("part_no")), "n": _s(prod.get("name"))}).scalar())
            except Exception:                                      # noqa: BLE001
                code = ""
        if code:
            product["erp_material_code"] = code
        order = ""
        try:
            from backend.bom_text import load_drawing_order_no
            order = _s(load_drawing_order_no(key))
        except Exception:                                          # noqa: BLE001
            order = ""
        return {
            "ok": True,
            "product": product,
            "parts": parts,
            "order_no": order,
            "product_name": _s(product.get("product_name")),
            "_saved": True,
        }
    except Exception:                                              # noqa: BLE001
        return None


def _load_tree(key: str) -> Dict[str, Any]:
    """与标准 BOM/BOR 同一条建树链路；失败时退回 parts/tree 接口。

    说明：标准链路 `_build_tree_for` 需要解析记录（cad_parse / bom_tree）。
    `api_cad_parse_parts_tree` 在解析记录缺失时仍会返回已落库的 cad_parse_parts
    （可能没有产品行/产品尺寸），所以只能作为降级数据源；降级时产品尺寸、
    产品编码会按缺口列出，绝不冒充正常数据。
    """
    fast = _load_tree_saved(key)
    if fast:
        return fast
    try:
        from business_logic import biz_erp_push as _ep
        tree = _ep._load_tree(key)
    except Exception as e:                                            # noqa: BLE001
        tree = {"ok": False, "msg": "读取层级树失败：%s: %s" % (type(e).__name__, e)}
    if tree.get("ok"):
        # 标准 _load_tree 只带 product/parts，没有 order_no；订单 BOM 的
        # fordno / fOrdNo 就是订单号，直接读 drawing_master.order_no。
        # ★ 2026-11-23：旧代码走 web_api._load_parse_record 拿 order_no，但
        #   db_load_parse 根本不返回该字段 → 整张订单BOM 拆单批次恒空；
        #   且 import web_api 会拖慢/卡住审计接口。改用 bom_text 的既有单口号读取。
        try:
            from backend.bom_text import load_drawing_order_no
            order = _s(load_drawing_order_no(key))
            if order:
                tree["order_no"] = order
        except Exception:                                              # noqa: BLE001
            pass
        return tree

    # 降级：直接读 cad_parse_parts / tree 接口（不重建树，保留旧库真实字段）
    try:
        from backend import web_api as _wa
        api = _wa.api_cad_parse_parts_tree(key) or {}
        if api.get("ok") and api.get("parts"):
            root = api.get("tree") or {}
            if isinstance(root, dict):
                root["product_name"] = _s(api.get("product_name"))
                # 直查接口的 tree 产品节点没有 spec/net_*；真正的产品行在
                # assemblies 里（600×280×1450 等三视图尺寸就在那里）。
                # 把它补进产品节点，避免 FgItem 尺寸被误报为「无来源」。
                prod_asm = next(
                    (a for a in (api.get("assemblies") or [])
                     if isinstance(a, dict)
                     and (a.get("_is_product_row") or a.get("goods_type") == 1)),
                    None,
                )
                if prod_asm:
                    for node in _walk(root):
                        if node.get("type") == "product" or node.get("_is_product_row"):
                            for fld in ("spec", "net_l", "net_w", "net_h",
                                        "erp_material_code", "material", "qty",
                                        "note", "remark", "sort_name", "sort_code"):
                                if not _filled(node.get(fld)) and _filled(prod_asm.get(fld)):
                                    node[fld] = prod_asm.get(fld)
                            break
            return {
                "ok": True,
                "product": root,
                "parts": api.get("parts") or [],
                "order_no": _s(api.get("order_no")),
                "product_name": _s(api.get("product_name")),
                "_degraded": True,
                "_degraded_msg": tree.get("msg") or "",
            }
    except Exception as e:                                            # noqa: BLE001
        return {"ok": False, "msg": "%s（降级读 parts/tree 也失败：%s: %s）"
                                  % (tree.get("msg") or "读取 BOM 树失败", type(e).__name__, e)}
    return {"ok": False, "msg": tree.get("msg") or "读取 BOM 树失败"}


def _resolve_order_no(tree: Dict[str, Any], order_no: Any = None) -> str:
    """拆单批次号：调用方显式传入 > 树 order_no；不拿文件名当批次号。"""
    return _s(_first(order_no, tree.get("order_no")))


# ---------------------------------------------------------------- 报文构造
# PtItem 完整字段模板（五金/材料/部件行用它起底，缺的留空，字段集与板件行一致）
_PT_BLANK: Dict[str, Any] = {
    "fPId": "", "fid": "", "fOrdNo": "", "fgoodscode": "", "fgoodsname": "",
    "fSizeDesc": "", "fProdReq": "", "fqty": None, "fPartType": "", "fBarCode": "",
    "fBackBarCode": "", "fdoortype": "", "fGlueFaceType": "", "fLinesDir": "",
    "fBasicMaterial": "", "fClrCode": "", "fClrName": "", "fBClrCode": "", "fBClrName": "",
    "fFL": None, "fFW": None, "fFT": None, "fCL": None, "fCW": None, "fCT": None,
    "fAear": None, "fWeight": None, "fGirth": None, "fvolume": None, "fIfPfef": "",
    "fNotchRemark": "", "fIfCornerCut": "", "fCutRemark": "", "fIfMoistProof": "",
    "fIfPaint": "", "fIfBroach": "", "fIfCnc": "", "fIfMetalInstallation": "",
    "fIfNStandard": "", "fDrillType": "", "fArtDes": "", "ffIsHinge": "",
    "fFaceDrill1Qty": None, "fFaceDrill2Qty": None, "fFaceDrill3Qty": None,
    "fGroove1": "", "fGroove1Size": "", "fGroove2": "", "fGroove2Size": "",
    "fhandType": "", "fprefHnadleName": "", "fprefHnadleH": None, "fHoleSize": "",
    "fHandleQty": None, "fPaintDesc": "", "fPaintArea": None, "fcheckSum1": "",
    "fIsSide": "", "fDaoType": "", "fDoorFaceRouting": "", "fIfNeedDoorHelp": "",
    "fDoorHelpqty": None, "fIffNoTBPPart": "", "fRetailPrice": None,
    "fFactoryPrice": None, "fRemark": "",
}


def _pt_row(**kw: Any) -> Dict[str, Any]:
    r = dict(_PT_BLANK)
    r.update(kw)
    return r


def _bar_code_of(row: Dict[str, Any], fallback: Any = "") -> str:
    """订单 BOM 的 fBarCode：按用户口径优先传图号。

    图号有两个来源：`drawing_no_db` 是解析落库的源值，`drawing_no` 是展示归一值；
    老数据只有 drawing_no 时也能覆盖。行上没有图号时退回产品级图号，最后才退回
    原有 barcode，避免把历史条码能力直接抹掉。
    """
    return _s(_first(row.get("drawing_no_db"),
                     row.get("drawing_no"),
                     fallback,
                     row.get("barcode")))


def _promote_uncoded_tree_groups(pt_rows: List[Dict[str, Any]],
                                 root_id: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    """把「bom_tree 里补出来、解析行里没有」的无编码分组行从 PtItem 里摘掉，
    子件改挂到它的父阶。

    2026-11-26 用户实报「订单 BOM 推送报 PtItem.fgoodscode 没传」：
      `五金配件` 是铰链/门吸的隐式分组，biz_erp_order_bom 为了不让子件父ID悬空，
      把 bom_tree 里这条父行补进 PtItem；但这条分组行本来就没有 ERP 货品编码
      （cad_parse_parts 无落库行、erp_bom_link 无映射），于是推送前被 fgoodscode
      硬校验拦住。分组行不是 ERP 货品，不能为它凭空造号；正确做法是把它的子件
      提升到父阶（通常是产品 FgItem），分组行本身不下发。

    只处理「fRemark 标记为 bom_tree 树里有、解析行里没有」的部件行，普通解析
    出来的真实部件缺编码仍然保留缺口，继续报给用户，不静默丢弃。
    """
    children: Dict[str, List[Dict[str, Any]]] = {}
    for r in pt_rows or []:
        pid = _s(r.get("fPId"))
        if pid:
            children.setdefault(pid, []).append(r)
    parent_of = {_s(r.get("fid")): _s(r.get("fPId")) for r in (pt_rows or [])
                 if _s(r.get("fid"))}
    drop = set()
    for r in (pt_rows or []):
        fid = _s(r.get("fid"))
        if not fid or _s(r.get("fgoodscode")):
            continue
        if str(r.get("fPartType") or "") != "部件":
            continue
        if not str(r.get("fRemark") or "").startswith("bom_tree 树里有、解析行里没有"):
            continue
        # 树里有、解析行里没有的部件行，本质上只是补父阶的占位；
        # 没有 ERP 货品编码就不下发，子件（如果有）由下面的 _owner 提升到父阶。
        drop.add(fid)

    def _owner(pid: str) -> str:
        seen = set()
        while pid in drop and pid not in seen:
            seen.add(pid)
            pid = parent_of.get(pid) or ""
        return pid or root_id

    kept: List[Dict[str, Any]] = []
    dropped: List[str] = []
    for r in (pt_rows or []):
        fid = _s(r.get("fid"))
        if fid in drop:
            dropped.append(_s(r.get("fgoodsname")) or fid)
            continue
        pid = _s(r.get("fPId"))
        if pid in drop:
            r["fPId"] = _owner(pid)
        kept.append(r)
    return kept, dropped


def build_order_bom(key: str, order_no: Any = None, data_id: Any = None) -> Dict[str, Any]:
    """构造订单 BOM 柜类报文。返回 {ok, payload, fg, pt, hw, pref, rows, warnings, ...}。"""
    tree = _load_tree(key)
    if not tree.get("ok"):
        return {"ok": False, "msg": tree.get("msg") or "读取 BOM 树失败"}

    product = tree.get("product") or {}
    parts = tree.get("parts") or []
    # ★ 2026-11-30：统一取值入口 —— bom_view / assemblies 已保存的编码先并回 parts，
    #   后面的板件、材料、产品全部只认 parts.erp_material_code，bom_tree 只作旧快照兜底。
    _merge_erp_codes_from_views(key, parts)
    product_node = _find_product_node(product)
    # 产品级图号：用于 bom_tree 合成的分组行（门板组件/五金配件）没有行级图号时兜底，
    # 保证 PtItem.fBarCode 始终是本产品图号，而不是空串。
    _pdn = _s(_first(product_node.get("drawing_no_db"),
                     product_node.get("drawing_no"),
                     product.get("drawing_no")))
    # `frame_0` 是建树内部前缀，不是图号；当成空值走来源文件兜底，避免 fBarCode
    # 出现 frame_0 这种不可追溯的值。
    if _pdn.startswith("frame_"):
        _pdn = ""
    order = _resolve_order_no(tree, order_no)
    # ★ bom_tree 主键（本图）：产品行 id → FgItem.fId；各部件行 id/parent_id →
    #   PtItem/HwItem 的自身/父阶 ID；erp_code → fGoodsCode/fgoodscode。
    bt = _bom_tree_index(key)
    link = _bom_link_index(key)
    bt_prod = bt.get("product") or {}
    _bt_used: set = set()
    if _filled(bt_prod.get("id")):
        _bt_used.add(bt_prod.get("id"))
    _bt_pt_hit = 0
    _bt_hw_hit = 0
    # ★ 2026-11-24：产品名优先取节点名/产品名；sort_name 是**分类名**（实测会取到
    #   「产品」两个字，报文 FgItem.fGoodsName 就变成「产品」），只能垫底。
    pname = _s(_first(product_node.get("name"), product.get("product_name"),
                      tree.get("product_name"), product.get("name"),
                      product_node.get("sort_name"), key))
    pkey = _s(_first(bt_prod.get("id"),
                     product_node.get("node_key"), product_node.get("part_no"),
                     product_node.get("fid"), product.get("node_key"), pname, key))
    # ★ 2026-11-30（用户实报「订单 BOM 没把图号推送 fBarCode」）：
    #   树读接口 `api_cad_parse_parts_tree` 会用 `unify_single_drawing_no` 把标题栏/
    #   来源文件名补成 drawing_no，但这份归一值只活在页面响应里，`cad_parse_parts`
    #   可能仍是空；订单 BOM 读落库行时不能另起一套，直接复用同一个函数补齐。
    #   只在单产品时统一（函数自身对多产品返回 0），已有的真图号不会被覆盖。
    try:
        from business_logic.biz_erp_types import unify_single_drawing_no
        _dn_prod = _s(_first(product_node.get("drawing_no"),
                             product.get("drawing_no")))
        if _dn_prod.startswith("frame_"):
            _dn_prod = ""
        _ptree = ([{"name": pname,
                    "drawing_no": _dn_prod,
                    "is_product": True}] if pname else [])
        unify_single_drawing_no(parts, [], product_tree=_ptree,
                                source_file=key, product_name=pname)
    except Exception as _dn_e:                                  # noqa: BLE001
        print("[订单BOM] 图号统一跳过：%s: %s" % (type(_dn_e).__name__, _dn_e))
    pw, pd, ph = _product_dims(product_node or product)
    # ★ 2026-12-02（用户实报订单 BOM 报错 FgItem.fW/fD/fH 为空）：
    #   树节点/产品 spec 都取不到时，读图纸级成品外廓（缺口面板里人工填的那份）。
    if not (pw and pd and ph):
        try:
            from backend.dal.biz_parse_persist import db_load_product_dims as _load_dims
            _dw, _dd, _dh = _load_dims(key)
            pw = pw or _dw
            pd = pd or _dd
            ph = ph or _dh
        except Exception:                                      # noqa: BLE001
            pass

    fg = {
        "fId": pkey,
        "fOrdNo": order,
        "fProducType": _s(product_node.get("sort_code")),
        "fGoodsCode": _s(_first(product_node.get("erp_material_code"),
                                product.get("erp_material_code"),
                                bt_prod.get("erp_code")))
                       or _link_code(link, product_node.get("part_no"),
                                     product_node.get("name") or product.get("name")),
        "fGoodsName": pname,
        "fW": pw,
        "fD": pd,
        "fH": ph,
        "fQty": _num(_first(product_node.get("qty"), product.get("qty"), 1)) or 1,
        "fRmQltCode": "",
        "fRmQltName": _s(product_node.get("material")),
        "fClrCode": _s(product_node.get("color_code")),
        "fClrName": _s(product_node.get("color_name")),
        "fBrandCode": _s(product_node.get("brand_code")),
        "fBrandName": _s(product_node.get("brand_name")),
        "fKitCode": _s(product_node.get("kit_code")),
        "fKitName": _s(product_node.get("kit_name")),
        "fStyleCode": _s(product_node.get("style_code")),
        "fStyleName": _s(product_node.get("style_name")),
        "fRetailPrice": _num(product_node.get("retail_price")),
        "fFactoryPrice": _num(product_node.get("factory_price")),
        "fBuyUnit": _s(_first(product_node.get("usage_unit"), "个")),
        "fBuyUnitQty": _num(product_node.get("buy_unit_qty")),
        "fSetUpLocation": _s(product_node.get("setup_location")),
        "fRoomNo": _s(product_node.get("room_no")),
        "fRemark": _s(_first(product_node.get("note"), product.get("note"))),
    }

    boards = [p for p in parts if _is_board(p)]
    hardware = [p for p in parts if _is_hardware(p)]
    edges = [p for p in parts if _is_edge(p)]
    # ★ 2026-11-27（用户实报「请求订单 BOM 没有传封边条的 ERP 编号」）：
    #   旧口径把封边条从材料段排掉（「已由 PrefInfo 描述」），但 PrefInfo 只有
    #   ID/fPId/fSNO/fClrCode/fL/fW/fT/fEdgeType —— **没有任何物料编码字段**，
    #   于是封边条的 ERP 编号在整份报文里彻底丢失，ERP 认不出用的是哪卷封边。
    #   PrefInfo 描述的是「哪块板哪条边多长」，PtItem 材料行描述的是「用了什么料」，
    #   两者不是重复；封边条按材料行进 PtItem，编码走 fgoodscode。
    materials = [p for p in parts
                 if _is_material_row(p) and p not in boards and p not in hardware]

    # ★ 2026-11-21 审查补修（口径来源：`business_logic/biz_analysis_materials.py:1344-1356`
    #   派生封边行写的是 `"parent": parent, "source": parent`，而那个 parent 是**板件的
    #   父节点**（建树时材料行挂在板件的父节点下，见 `backend/bom_tree.py:968-984`
    #   「派生材料行在树里没有 parent」），真正指名板件的键是 `_host_key`
    #   （板件 node_key/part_no/name）与 `_mat_of`（板件名/图号）。
    #   旧实现只认 parent/source：真实图纸的派生封边行永远认领不到板件 →
    #   PtItem.fIfPfef 全为 0，ERP 收不到「这块板有封边」这个事实；
    #   再往前那版还把板件自己的父节点当认领键 → 同层每块兄弟板都被标 1。
    #   现在分层认领：有 `_host_key` 就只按它认（同名兄弟板不会都被标），
    #   没有 `_host_key` 才退回 `_mat_of`/parent/source 按名称/图号认。
    _edge_keys: List[set] = []
    for _e in edges:
        _hk = _s(_e.get("_host_key"))
        if _hk:
            _edge_keys.append({_hk})
        else:
            _edge_keys.append({x for x in (_s(_e.get("_mat_of")), _s(_e.get("parent")),
                                           _s(_e.get("source"))) if x})
    # 每条封边行被哪些板件认领（fid 列表）→ 同时给 PtItem.fIfPfef 和 PrefInfo.fPId 用
    _edge_owner: List[List[str]] = [[] for _ in edges]

    pt: List[Dict[str, Any]] = []
    hw: List[Dict[str, Any]] = []
    pref: List[Dict[str, Any]] = []
    pref_notes: List[Dict[str, Any]] = []

    board_by_id: Dict[str, Dict[str, Any]] = {}
    for i, p in enumerate(boards):
        l = _row_dim(p, "net_l", "length")
        w = _row_dim(p, "net_w", "width")
        t = _row_dim(p, "net_h", "thickness")
        note = _s(_first(p.get("note"), p.get("remark"), p.get("spec_note")))
        procs = _process_names(p)
        flagsrc = note + " " + procs
        # ★ 2026-11-24：自身ID/父阶ID/编码取 bom_tree 里存的那一行（id / parent_id / erp_code）；
        #   表里匹配不到（这张图还没落树 / 名称改过）才退回报文侧旧口径。
        _bt_r = _bt_take(bt, _bt_used, p.get("name"), p.get("part_no"))
        if _bt_r:
            row_id = _s(_bt_r.get("id"))
            parent = _s(_bt_r.get("parent_id"))
            # ★ 2026-11-26 用户实报「推送订单 BOM 时 fgoodscode 没传」：
            #   bom_tree.erp_code 是建树时的快照，可能早于后续补号；解析行
            #   cad_parse_parts 已回填的 erp_material_code 必须优先兜底，
            #   否则 01顶板 等行明明有号，报文里仍是空串。
            # ★ 2026-11-30：唯一入口是 parts.erp_material_code；bom_tree.erp_code
            #   只是建树旧快照，排后面，不能覆盖后来人工补的码。
            _code = _s(p.get("erp_material_code")) or _s(_bt_r.get("erp_code"))
            _bt_pt_hit += 1
        else:
            row_id = _s(_first(p.get("node_key"), p.get("fid"), "PT_%d" % (i + 1)))
            parent = _s(_first(p.get("parent"), p.get("parent_name"), pkey))
            _code = _s(p.get("erp_material_code"))
        # 编码兜底：行/树都没回填时，回查本图 erp_bom_link 已 approved 的映射编码。
        if not _code:
            _code = _link_code(link, p.get("part_no"), p.get("name"))
        board_by_id[row_id] = p
        qty = _num(p.get("qty"))
        # ★ 2026-11-24 用户实报「刨花板 数量 1 / 用量 0.4542 平方」：
        #   材料行按面积/长度/重量计量时，数量必须等于耗量（否则 PtItem.fqty 推 1，
        #   与 BOM 页用量 0.4542 不一致）。封边条本来就是 qty=usage=长度，不受影响。
        if str(p.get("category") or "") == "材料" and \
                _s(p.get("usage_unit")) in ("m2", "m", "kg"):
            _mu = _num(p.get("usage"))
            if _mu and _mu > 0:
                qty = _mu
        # 五金/外购件数量未标时，解析行仍保留了用量（usage=1 piece）；先按用量落地，
        # 备注里的「数量未标·待核对」原样带进 fProdReq，避免凭空造 0 或跳过。
        if qty is None and _s(p.get("usage_unit")) in ("piece", "pcs", "个", "件", "套"):
            qty = _num(p.get("usage"))
        # ★ 2026-11-30（BTT1174 实报 PtItem.fqty 空）：旧逻辑只补 qty=None，
        #   但解析行把「数量待核对」写成 0，`_num(0)=0` 不是 None → 永远补不上。
        #   0 与空同义；用量是图纸上真实的件数/耗量，为 0 时才保留 0 让体检报缺口。
        if not qty:
            _uq = _num(p.get("usage"))
            if _uq and _uq > 0:
                qty = _uq
        # 认领封边行：只认「能指名这块板」的键（node_key / 名称 / 图号）；
        # 板件的父节点**不是**认领键，否则同层兄弟板会一起被标 fIfPfef=1。
        _bid = {x for x in (row_id, _s(p.get("name")), _s(p.get("part_no"))) if x}
        _claims = [k for k, _ks in enumerate(_edge_keys) if _bid & _ks]
        for _k in _claims:
            _edge_owner[_k].append(row_id)
        has_edge = bool(_claims)
        # ★ 2026-11-24 用户口径：「分类只有 部件 / 材料 / 工序，统一叫部件」。
        #   解析行的 sort_name / part_type 是板件-五金细分（门板/铰链/拉手…），
        #   直接推给 ERP 会变成一堆「拉手」「其他五金」的杂类；这里统一收敛成两类：
        #   材料行 → 材料，其余（板件 / 五金 / 外购件 / 组装件）→ 部件。
        #   工序不进报文（工序是行属性，不是 BOM 行）。
        _raw_type = _s(_first(p.get("sort_name"), p.get("part_type")))
        if str(p.get("category") or "") == "材料" or _raw_type == "材料":
            _part_type = "材料"
        else:
            _part_type = "部件"
        pt.append({
            "fPId": parent,
            "fid": row_id,
            "fOrdNo": order,
            "fgoodscode": _code,
            "fgoodsname": _s(_first(p.get("name"), p.get("part_no"))),
            "fSizeDesc": _s(p.get("spec")),
            "fProdReq": note,
            "fqty": qty,
            "fPartType": _part_type,
            "fBarCode": _bar_code_of(p, _pdn),
            "fBackBarCode": _s(p.get("back_barcode")),
            "fdoortype": _s(p.get("door_type")),
            "fGlueFaceType": _s(p.get("glue_face_type")),
            "fLinesDir": _s(p.get("grain_dir")),
            "fBasicMaterial": _s(p.get("material")),
            "fClrCode": _s(p.get("color_code")),
            "fClrName": _s(p.get("color_name")),
            "fBClrCode": _s(p.get("back_color_code")),
            "fBClrName": _s(p.get("back_color_name")),
            "fFL": l,
            "fFW": w,
            "fFT": t,
            "fCL": _num(p.get("cut_l")),
            "fCW": _num(p.get("cut_w")),
            "fCT": _num(p.get("cut_t")),
            "fAear": round(l * w / 1_000_000.0, 4) if l and w else None,
            "fWeight": _num(p.get("weight")),
            "fGirth": round(2 * (l + w), 2) if l and w else None,
            "fvolume": round(l * w * t / 1_000_000_000.0, 6) if l and w and t else None,
            # 封边：只有「有封边材料行」这一个事实，四边明细没有
            "fIfPfef": "1" if has_edge else "",
            "fNotchRemark": note if any(x in flagsrc for x in ("开槽", "锯口", "槽")) else "",
            "fIfCornerCut": "1" if "切角" in flagsrc else "",
            "fCutRemark": note if "切角" in flagsrc else "",
            "fIfMoistProof": "",
            "fIfPaint": "1" if any(x in flagsrc for x in ("油漆", "喷漆", "烤漆")) else "",
            "fIfBroach": "1" if any(x in flagsrc for x in ("钻孔", "打孔", "孔位")) else "",
            "fIfCnc": "1" if any(x in flagsrc.lower() for x in ("cnc", "雕刻", "镂铣")) else "",
            "fIfMetalInstallation": "1" if any(x in flagsrc for x in ("预埋", "铁片")) else "",
            "fIfNStandard": "",
            "fDrillType": "",
            "fArtDes": "",
            "ffIsHinge": "1" if ("铰链" in flagsrc or "合页" in flagsrc) else "",
            "fFaceDrill1Qty": None,
            "fFaceDrill2Qty": None,
            "fFaceDrill3Qty": None,
            "fGroove1": "",
            "fGroove1Size": "",
            "fGroove2": "",
            "fGroove2Size": "",
            "fhandType": "拉手" if "拉手" in flagsrc else "",
            "fprefHnadleName": "",
            "fprefHnadleH": None,
            "fHoleSize": "",
            "fHandleQty": None,
            "fPaintDesc": "",
            "fPaintArea": None,
            "fcheckSum1": "",
            "fIsSide": "1" if "侧板" in _s(p.get("name")) else "",
            "fDaoType": "",
            "fDoorFaceRouting": "",
            "fIfNeedDoorHelp": "1" if "拉直器" in flagsrc else "",
            "fDoorHelpqty": None,
            "fIffNoTBPPart": "1" if ("背板" in _s(p.get("name")) and t and t <= 9) else "",
            "fRetailPrice": _num(p.get("retail_price")),
            "fFactoryPrice": _num(p.get("factory_price")),
            "fRemark": note,
        })

    # ★ 2026-11-26 用户口径（附订单 BOM 推送报错截图）：
    #   「五金是可以不传的，API 里面」——订单 BOM 只发板件/材料/封边，
    #   五金行（含 `五金配件` 这类隐式分组、铰链/门吸/拉手/五金底脚）不再并入
    #   PtItem，HwItem 本来就是空段。此前把五金塞进 PtItem，才会让没有 ERP
    #   货品编码的分组行把整张订单 BOM 拦住。
    #   五金物料仍保留在标准 BOM / BOR 与页面树中，订单 BOM 侧按下发口径省略。

    # ★ 2026-11-24 用户口径「fsubgoodscode 是材料的 ERP 编号，也要传」：
    #   材料行（基材/辅料）并入 HwItem 子件段，编码走
    #   解析行自带号 → erp_bom_link 绑定 → material_master 主档反查（M- 归一）。
    _mat_codes = _material_master_code(materials)
    for i, p in enumerate(materials):
        note = _s(_first(p.get("note"), p.get("remark"), p.get("spec_note")))
        _is_edge_row = _is_edge(p)
        # ★ 材料行按宿主板件取上部树行：part_no 形如「<板件>-M1」，同名「刨花板 t=18」
        #   在每块板下都有一条，全局按 seq 配会把父阶挂到别的板/副本行上。
        _host = re.sub(r"-(M|E)\d+$", "", _s(p.get("part_no"))) or _s(p.get("parent"))
        _host_row = (_bt_edge_host(bt, p) if _is_edge_row else
                     (_bt_lookup(bt, _host) if _host else None))
        _bt_r = None
        _tree_name = ""
        if _host_row:
            if _is_edge_row:
                # ★ 2026-12-01 用户实报「订单 BOM 封边条父阶 ID 传的是中文」：
                #   树里每块板下都有一条封边材料行（名称带 ERP 编号、part_no=编号），
                #   解析行是「封边条 / 01-M2」，旧 _bt_take_child 按精确名永远匹配不到，
                #   于是父阶退回解析行的 parent（中文板件名）。改为按「同父 + 封边语义
                #   + ERP 编码/名称前缀」认领树行，直接复用树里的 id/parent_id。
                _bt_r = _bt_edge_child(bt, _host_row.get("id"), p, used=_bt_used)
                # 用户口径「按树形表是啥就是啥」：封边条名称用树里的原名
                # （如「封边条(1.05.01.0770)（外购）」），不拿解析行的短名覆盖。
                if _bt_r:
                    _tree_name = _s(_bt_r.get("name"))
            else:
                _bt_r = _bt_take_child(bt, _bt_used, _host_row.get("id"),
                                       p.get("name"), p.get("part_no"))
        if _bt_r is None and not _is_edge_row:
            _bt_r = _bt_take(bt, _bt_used, p.get("name"), p.get("part_no"))
        if _bt_r:
            row_id = _s(_bt_r.get("id"))
            parent = _s(_bt_r.get("parent_id"))
            # 2026-11-27 用户实报「缺口 0，但订单 BOM 报 PtItem.fgoodscode 为空」：
            # 材料行先命中 bom_tree 行时，树里的 erp_code 可能是建树旧快照；
            # 解析行已回填的 erp_material_code 必须像板件分支一样兜底，否则 09拉手/
            # 10五金底脚明明有 ERP 编码，报文仍为空。
            # ★ 2026-11-30：唯一入口是 parts.erp_material_code；bom_tree.erp_code
            #   只是建树旧快照，排后面，不能覆盖后来人工补的码。
            _code = _s(p.get("erp_material_code")) or _s(_bt_r.get("erp_code"))
            _bt_hw_hit += 1
        else:
            row_id = _s(_first(p.get("node_key"), p.get("fid"), "MT_%d" % (i + 1)))
            # 宿主板件已认到时，父阶必须是它库里的主键；退中文名称 ERP 用不了。
            parent = (_s(_host_row.get("id")) if _host_row
                      else _s(_first(p.get("parent"), p.get("parent_name"), pkey)))
            _code = _s(p.get("erp_material_code"))
        if not _code:
            # 材料行不查 erp_bom_link：link 按「位置+构件簇」归并（左侧板-M1 会撞成
            # 左侧板 BLNBJ021），材料只能认物料主档的材质键。
            _code = _s(_mat_codes.get(id(p)))
        # 材料按面积/长度计量，子件数量就是耗量（不是「1 件」）
        # ★ 2026-11-30（BTT1174）：耗量算不出来时 usage=0，旧逻辑 `_num(0)` 不是
        #   None，fqty 就永远是 0；0 与空同义，退回解析行的件数 qty（2/4 件），
        #   不能把真实图纸数量也丢掉。
        mqty = _num(p.get("usage"))
        if not mqty:
            mqty = _num(p.get("qty"))
        # ★ 2026-11-24 用户口径「父阶和子阶都传 PtItem」：材料行进 PtItem，
        #   编码走 fgoodscode（原 fsubgoodscode 同一件事，段名换掉而已）。
        pt.append(_pt_row(
            fPId=parent,
            fid=row_id,
            fOrdNo=order,
            fgoodscode=_code,
            fgoodsname=_tree_name or _s(_first(p.get("name"), p.get("part_no"))),
            fSizeDesc=_s(p.get("spec")),
            fProdReq=note,
            fqty=mqty,
            fPartType="材料",
            fBarCode=_bar_code_of(p, _pdn),
            fBasicMaterial=_s(p.get("material")),
            fClrCode=_s(p.get("color_code")),
            fClrName=_s(p.get("color_name")),
            fFL=_num(p.get("net_l")),
            fFW=_num(p.get("net_w")),
            fFT=_num(p.get("net_h")),
            fRetailPrice=_num(p.get("retail_price")),
            fFactoryPrice=_num(p.get("factory_price")),
            fRemark=note,
        ))
    _mat_coded = sum(1 for x in pt[len(pt) - len(materials):] if _s(x.get("fgoodscode")))

    for i, p in enumerate(edges):
        note = _s(_first(p.get("note"), p.get("remark"), p.get("spec_note")))
        # ★ 2026-11-24：封边记录 ID 也取库里 bom_tree 材料行的 id（用户已确认）。
        #   匹配顺序：宿主板件（_mat_of/_host_key/parent/source）→ 它下面的同名材料行
        #   → 全局同名行；都对不上才退回报文侧现编的「封边行键#序号」。
        # ★ 2026-12-01：宿主板件与封边树行统一走 _bt_edge_host/_bt_edge_child，
        #   树里的封边名称带 ERP 编号、part_no 是编号，精确名永远配不上。
        _host_row = _bt_edge_host(bt, p)
        _bt_e = (_bt_edge_child(bt, _host_row.get("id"), p)
                 if _host_row else None)
        if _bt_e is None and _host_row:
            _bt_e = _bt_take_child(bt, _bt_used, _host_row.get("id"),
                                   p.get("name"), p.get("part_no"))
        if _bt_e is None:
            _bt_e = _bt_take(bt, _bt_used, p.get("name"), p.get("part_no"))
        if _bt_e:
            row_id = _s(_bt_e.get("id"))
        else:
            row_id = _s(_first(p.get("node_key"), p.get("fid"), "EDGE_%d" % (i + 1)))
            # 同一块板的封边行键可能重复，拼序号保证 ID 唯一
            if not row_id or row_id in {x["ID"] for x in pref}:
                row_id = "%s#%d" % (row_id or "EDGE", i + 1)
        # PrefInfo.fPId（父阶ID、必填）：封边记录描述的是**某块板**的边
        # （同表 fW 就是「板材厚度」），父阶应是板件本身；派生封边行的 parent 是
        # 板件的父节点，直接当 fPId 会把封边挂到部件/产品层 → 用上面认领到的板件 fid。
        # 认领不到或有歧义时：树里封边行的 parent_id → 宿主板件 id → 原 parent（仅数字）。
        # ★ 2026-12-01：任何情况下不再把中文板件名当父阶 ID 下发（ERP 无法使用）。
        _own = sorted({x for x in (_edge_owner[i] if i < len(_edge_owner) else []) if x})
        _tree_parent = _s((_bt_e or {}).get("parent_id")) or _s((_host_row or {}).get("id"))
        if len(_own) == 1:
            parent = _own[0]
        elif _tree_parent:
            parent = _tree_parent
        else:
            _raw_parent = _s(_first(p.get("parent"), p.get("parent_name")))
            parent = _raw_parent if _raw_parent.isdigit() else pkey
        thickness = None
        m = re.search(r"(\d+(?:\.\d+)?)\s*(?:t|mm|毫米)", _s(p.get("name")), re.I)
        if m:
            thickness = _num(m.group(1))
        spec_dims = _parse_dims(p.get("spec"))
        owner = board_by_id.get(parent) or {}
        owner_l = _row_dim(owner, "net_l", "length")
        owner_w = _row_dim(owner, "net_w", "width")
        sides = _edge_sides(note)
        # 解析备注里本来就写了四边标记（如「边1011×1件=1.98m」）：按位序拆成
        # PrefInfo 的多行，每行一个 fSNO。1/2=前后取板长，3/4=左右取板宽；
        # 只有按板尺寸算出的总长与解析用量吻合时才填 fL，避免把错的边长带进 ERP。
        if sides:
            edge_total = _num(p.get("usage")) if _s(p.get("usage_unit")) == "m" else None
            calc_total = None
            if owner_l and owner_w:
                calc_total = sum(owner_l if s in (1, 2) else owner_w for s in sides)
            use_len = bool(calc_total and (not edge_total or abs(calc_total - edge_total) <= max(0.02, edge_total * 0.05)))
            for sno in sides:
                sid = "%s#S%d" % (row_id, sno)
                side_l = None
                if use_len:
                    side_l = owner_l if sno in (1, 2) else owner_w
                pref.append({
                    "ID": sid,
                    "fPId": parent,
                    "fOrdNo": order,
                    "fSNO": sno,
                    "fClrCode": _s(p.get("color_code")),
                    "fClrName": _s(p.get("color_name")),
                    "fL": side_l,
                    "fW": spec_dims[2],
                    "fT": thickness,
                    "fEdgeType": "3D" if "3D" in _s(p.get("name")).upper() else "",
                })
                pref_notes.append({"ID": sid, "note": note, "owner": parent})
        else:
            pref.append({
                "ID": row_id,
                "fPId": parent,
                "fOrdNo": order,
                "fSNO": None,                   # 没有四边明细，不能默认 1
                "fClrCode": _s(p.get("color_code")),
                "fClrName": _s(p.get("color_name")),
                "fL": None,                     # net_l 是板长，不是封边长度
                "fW": spec_dims[2],
                "fT": thickness,
                "fEdgeType": "3D" if "3D" in _s(p.get("name")).upper() else "",
            })
            pref_notes.append({"ID": row_id, "note": note, "owner": parent})
        # ★ 2026-11-21 审查补修（载荷卫生）：接口文档 PrefInfo 只有 ID/fPId/fOrdNo/fSNO/
        #   fClrCode/fClrName/fL/fW/fT/fEdgeType，而 `common/sfapi_client.post_json` 是原样
        #   json.dumps 发送（不剥下划线字段）→ 备注挪到 built["pref_notes"] 诊断里，
        #   报文只带文档字段。

    # ★ 2026-11-24 用户实报「组装拉手没传过去」：`组装拉手` 在库里是 assembly 行，
    #   解析结果（cad_parse_parts）里没有这条 —— 只按解析行出报文就整条丢失，它的子件
    #   （门吸/铰链）fPId 悬空。用户口径「父阶和子阶都传 PtItem」：把 bom_tree 里有、
    #   **报文里还没出**的部件行按树事实补进 PtItem（数量/尺寸如实留空，不猜）。
    # ★ 2026-12-02（用户实报「订单 BOM 传部件中横管/下横管/横管，父阶 id 和本身 id 对不上」）：
    #   旧写法按**名称**判重，而父装配行常与它下面的材料行同名（「床板橫管」「扁鐵」），
    #   父行被当成「已经有这条」跳过 → 子行 fPId=77666/77694 指向报文里不存在的行。
    #   改为按**引用关系**补：只补「被某行当 fPId 引用、自己却不在报文里」的树行，
    #   并沿父链一路补齐到产品，父子 ID 就都落在报文里了。
    _pt_ids = {_s(x["fid"]) for x in pt}
    _bt_by_id = {_s(r.get("id")): r for r in (bt.get("rows") or [])}
    _pending = {_s(x["fPId"]) for x in pt
                if _s(x["fPId"]) and _s(x["fPId"]) not in _pt_ids}
    _pending.discard(pkey)
    while _pending:
        _pid = _pending.pop()
        if not _pid or _pid in _pt_ids:
            continue
        r = _bt_by_id.get(_pid)
        if not r:
            continue
        _ppid = _s(r.get("parent_id")) or pkey
        pt.append(_pt_row(
            fPId=_ppid,
            fid=_pid,
            fOrdNo=order,
            # ★ 2026-12-02：结构行编码以 erp_bom_link（复核页人工确认、approved 优先）为准，
            #   bom_tree.erp_code 只是建树快照，可能被图纸代号污染（BTT1174-14 的 M-1
            #   就是这样覆盖掉真实装配件编码 BLNBJ420 的）。link 没绑定时才退回树快照。
            fgoodscode=_link_code(link, r.get("part_no"), r.get("name")) or _s(r.get("erp_code")),
            fgoodsname=_s(r.get("name")),
            fSizeDesc=_s(r.get("spec")),
            # ★ 2026-11-24 用户口径：分类只有「部件 / 材料 / 工序」，统一叫「部件」
            fPartType="部件",
            fqty=1,
            fBarCode=_bar_code_of(r, _pdn),
            fRemark="bom_tree 结构行（被下级引用、解析行里没有）：数量/尺寸待补",
        ))
        _pt_ids.add(_pid)
        _bt_pt_hit += 1        # 这行 ID 就是库里 bom_tree 的，不算「报文侧现编」
        if _ppid and _ppid not in _pt_ids and _ppid != pkey:
            _pending.add(_ppid)

    # ★ 2026-11-26 用户口径「五金是可以不传的，API 里面」：
    #   树里有、解析行里没有的无编码占位部件（如「五金配件」）不进入订单 BOM；
    #   它是子件的父阶占位，不是 ERP 货品，不能为它编造 fgoodscode。
    pt, _dropped_groups = _promote_uncoded_tree_groups(pt, pkey)

    # ★ 2026-11-21 审查补修（口径来源：接口文档 Datas 只有 FgItem/PtItem/HwItem/PrefInfo/
    #   gap/groove/hole/PropertyItem —— 没有「部件」子表）：挂在部件下的板件 fPId、五金 fPid、
    #   封边 fPId 指的是部件 node_key，而部件不进这份报文 → 必填字段有值却引用到报文里
    #   不存在的 ID（ERP 挂空），字段体检只看空/非空查不出来。
    #   只在「父ID 确实不在本报文任何行 ID 里」时才回落到产品 fId：有效的父子引用不动，
    #   并如实报出丢失的层级，不假装结构传过去了。
    _known = {pkey}
    _known |= {x["fid"] for x in pt}
    _known |= {x["ID"] for x in pref}
    _lost = {"PtItem": 0, "HwItem": 0, "PrefInfo": 0}
    _dangling = {"PtItem": 0, "HwItem": 0, "PrefInfo": 0}
    # ★ 2026-11-24 用户口径变更：parent_id 是库里的父阶主键，**原样下发**。
    #   只在父ID 为空时才回落产品 fId；「父ID 指向报文里没有的行」（部件层不在本接口里）
    #   只如实计数 + 报警告，不再静默改写成产品 ID（那会让 ERP 侧永远收不到真实父阶）。
    for x in pt:
        if not _s(x["fPId"]):
            x["fPId"] = pkey
            _lost["PtItem"] += 1
        elif x["fPId"] not in _known:
            _dangling["PtItem"] += 1
    for x in hw:
        if not _s(x["fPid"]):
            x["fPid"] = pkey
            _lost["HwItem"] += 1
        elif x["fPid"] not in _known:
            _dangling["HwItem"] += 1
    for x in pref:
        if not _s(x["fPId"]):
            x["fPId"] = pkey
            _lost["PrefInfo"] += 1
        elif x["fPId"] not in _known:
            _dangling["PrefInfo"] += 1

    payload = {
        "fordno": order,
        "Datas": {
            "FgItem": [fg],
            "PtItem": pt,
            # ★ 2026-11-24 用户口径「父阶和子阶都传 PtItem，不传封边信息和五金信息了」：
            #   五金/材料已并入 PtItem，HwItem / PrefInfo 按空数组下发。
            "HwItem": [],
            "PrefInfo": [],
            "gap": [],
            "groove": [],
            "hole": [],
            "PropertyItem": [],
        },
        "DataId": _s(data_id) or uuid.uuid4().hex,
    }

    warnings = []
    _lost_n = sum(_lost.values())
    _dang_n = sum(_dangling.values())
    if _dang_n:
        warnings.append(
            "父阶 ID 按 bom_tree.parent_id 原样下发：其中 %d 行的父 ID 在本报文里没有对应行 "
            "（部件层未落进树时要先在复核页建树落库）。"
            % _dang_n)
    if _lost_n:
        warnings.append(
            "有 %d 行父ID 为空，已回落到产品 fId=%s。" % (_lost_n, pkey))
    if _dropped_groups:
        warnings.append(
            "已略过 %d 行无 ERP 编码的占位部件（%s）：它们不是 ERP 货品，子件已挂到其父阶。"
            % (len(_dropped_groups), "、".join(_dropped_groups[:8])))
    if bt.get("rows"):
        _bt_miss = len(pt) - _bt_pt_hit - _bt_hw_hit
        if _bt_miss > 0:
            warnings.append(
                "bom_tree 里没有匹配到 %d 行（同名行按 seq 顺序配对），这部分行 ID "
                "仍是报文侧生成，可能与库里的 id 不一致 —— 确认这张图的树是否已落库、名称是否改过。"
                % _bt_miss)
    else:
        warnings.append(
            "bom_tree 表里没有这张图的树 —— 本报文 ID 只能按报文侧规则生成；"
            "要按库里 id/parent_id 推送，先在复核页建树落库。")
    if materials and _mat_coded < len(materials):
        warnings.append(
            "材料行已并入 PtItem（共 %d 行，其中 %d 行没取到 ERP 材料号）——"
            "缺号的行去复核页绑定品号或在物料主档补号，否则 ERP 会报子件品号无效。"
            % (len(materials), len(materials) - _mat_coded))
    _orphan = sum(1 for ow in _edge_owner if not ow)
    _ambig = sum(1 for ow in _edge_owner if len({x for x in ow if x}) > 1)
    if _orphan:
        warnings.append(
            "有 %d 条封边行没有认领到任何板件 —— 对应 PtItem.fIfPfef 不会标 1，"
            "PrefInfo.fPId 退回该行 parent；需确认这些封边行的宿主板件（_host_key）。"
            % _orphan)
    if _ambig:
        warnings.append(
            "有 %d 条封边行同时匹配到多块板（同名板件且缺 _host_key）—— "
            "PrefInfo.fPId 不自动挂，需人工指定所属板件。" % _ambig)
    # ★ 2026-11-21 审查补修（不猜、不冒充）：一份报文只有一个 FgItem，而 `parts`
    #   是整张图纸的全部行。多产品图纸（实测 26 张图里 8 张是多产品，见
    #   `biz_erp_push._product_code_report` 注释）会把别的产品的板件挂到第 1 个
    #   产品下 → 报文能发、ERP 归集错。这里先把事实说清楚，不静默混装。
    _prod_nodes = [n for n in _walk(product or {})
                   if _s(n.get("type")) == "product" or n.get("_is_product_row")]
    if len(_prod_nodes) > 1:
        warnings.append(
            "本图有 %d 个产品节点，订单 BOM 只按第 1 个（%s）出 FgItem —— "
            "其余产品的板件/五金会挂在它下面，需按产品分别推送或先拆分 BOM。"
            % (len(_prod_nodes), _s(product_node.get("name")) or "未命名产品"))
    if not order:
        warnings.append("拆单批次号 fordno/fOrdNo 为空 —— 订单 BOM 必填，需补 ERP 拆单批次/订单号。")
    if not any(_filled(fg.get(k)) for k in ("fW", "fD", "fH")):
        warnings.append("产品成品尺寸 fW/fD/fH 未取到 —— 当前 tree 没有产品行尺寸，需补产品三视图/ERP 产品主档。")
    if not _s(fg.get("fGoodsCode")):
        warnings.append("产品编码 fGoodsCode 为空 —— 订单 BOM 可发，但 ERP 侧无法按产品编码归集。")
    if not order:
        warnings.append("所有板件/五金/封边的 fOrdNo 也随之为空。")

    return {
        "ok": True,
        "key": key,
        "order_no": order,
        "product_code": _s(fg.get("fGoodsCode")),
        "product": fg,
        "pt": pt,
        # ★ 2026-11-24 用户口径「不传封边信息和五金信息了」：报文与体检口径一致，
        #   HwItem / PrefInfo 两段都是 0 行（封边/五金已并入 PtItem）。
        "hw": [],
        "pref": [],
        "pref_notes": pref_notes,
        "payload": payload,
        "warnings": warnings,
    }


# ---------------------------------------------------------------- 字段体检
def _targets(built: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    return {
        "顶层": [built.get("payload") or {}],
        "FgItem": [built.get("product") or {}],
        "PtItem": built.get("pt") or [],
        "HwItem": built.get("hw") or [],
        "PrefInfo": built.get("pref") or [],
        "gap": [],
        "groove": [],
        "hole": [],
        "PropertyItem": [],
    }


def _sample(v: Any) -> str:
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)[:120]
    text = _s(v)
    return text[:120] if text else "—"


def _erp_codes_by_name(names: List[str]) -> Dict[str, str]:
    """按货品名批量回查 material_master 里**已申报**的 ERP 编码（只认唯一命中）。

    ★ 2026-12-02（用户实报「处理缺口还是有问题，调用订单 BOM 报错 M-1」）：
      解析规则可能把本地占位行的图纸代号（M-1）当成 ERP 编码写进 fgoodscode，
      这种行在缺口面板是 matched、根本不可见，却在推送时被 ERP 主档校验拦死。
      这里按名称兜底：同一名称在物料库里只有一个 erp_goods_code 时，直接用它。
      多候选（同名不同规格/颜色）不猜，仍按缺口拦下。
    """
    keys = {_bt_key(n): _s(n) for n in (names or []) if _s(n)}
    if not keys:
        return {}
    out: Dict[str, str] = {}
    try:
        from sqlalchemy import text as _txt
        try:
            from common.master_crud import engine as _eng
        except Exception:                                      # noqa: BLE001
            from common import db_common as _dbc_mod
            _eng = _dbc_mod.engine
        with _eng().connect() as c:
            rows = c.execute(_txt(
                "SELECT name, erp_goods_code FROM material_master "
                "WHERE ISNULL(erp_goods_code,'')<>''"), {}).mappings().all()
    except Exception:                                          # noqa: BLE001
        return {}
    bucket: Dict[str, set] = {}
    for r in rows:
        k = _bt_key(r.get("name"))
        code = _s(r.get("erp_goods_code"))
        if k and code:
            bucket.setdefault(k, set()).add(code)
    for k, raw in keys.items():
        got = bucket.get(k) or set()
        if len(got) == 1:
            out[k] = next(iter(got))
    return out


def _erp_code_gaps(pt_rows: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """订单 BOM 的 fgoodscode 硬校验：空值、ERP 主档不存在都算缺口。

    ★ 2026-11-26：编码存在性判定与第③步异常提醒共用
      business_logic.biz_row_gap.erp_code_context，不再各写一套 code_exists2；
      同一行如果 BOM 页已判「查不到」，订单 BOM 体检也必须拦住。
    ★ 2026-12-02：查不到但物料库有同名唯一 erp_goods_code 时**就地纠正**
      （只改报文行，不写库），返回 meta.fixed 供体检/推送提示。
    """
    from business_logic.biz_row_gap import erp_code_context, erp_code_state

    rows = [r for r in (pt_rows or []) if isinstance(r, dict)]
    ctx = erp_code_context(rows, code_key="fgoodscode")
    gaps = []
    fixed = []
    _fixable = []
    for i, r in enumerate(rows):
        gap, state, code = erp_code_state(r, ctx, code_key="fgoodscode")
        if gap and state == "not_found":
            _fixable.append((i, r, code))
    if _fixable:
        _by_name = _erp_codes_by_name([r.get("fgoodsname") for _, r, _ in _fixable])
        for i, r, code in _fixable:
            good = _by_name.get(_bt_key(r.get("fgoodsname")))
            if good and good != code:
                r["fgoodscode"] = good            # 就地改：payload 的 PtItem 是同一批 dict
                fixed.append({"index": i, "name": _s(r.get("fgoodsname")),
                              "from": code, "to": good})
    # 同一物料的多行（如结构行 + 材料行同名）只报一条，带行数，免得体检里刷屏
    if fixed:
        _agg: Dict[tuple, Dict[str, Any]] = {}
        for f in fixed:
            k = (f["name"], f["from"], f["to"])
            slot = _agg.setdefault(k, {"name": f["name"], "from": f["from"],
                                       "to": f["to"], "count": 0})
            slot["count"] += 1
        fixed = list(_agg.values())
    for i, r in enumerate(rows):
        gap, state, code = erp_code_state(r, ctx, code_key="fgoodscode")
        if not gap:
            continue
        gaps.append({
            "index": i,
            "fid": _s(r.get("fid")),
            "name": _s(r.get("fgoodsname") or r.get("name")),
            "code": code if state == "not_found" else "",
            "reason": state,
            "label": "ERP 编码为空" if state == "empty" else "ERP 主档查不到",
        })
    meta = {"checked": bool(ctx.get("checked")), "codes": int(ctx.get("codes") or 0),
            "missing": len(gaps), "error": _s(ctx.get("error")), "fixed": fixed}
    return gaps, meta


def audit_order_bom(key: str, order_no: Any = None) -> Dict[str, Any]:
    """逐字段体检：返回 ok/partial/missing/n/a + 当前值样例 + 来源 + 建议。

    status 口径：
      ok      该子表所有目标行都有值
      partial 部分行有值
      missing 全部为空
      n/a     该子表当前没有目标行（如 gap/groove/hole 无几何明细）
    """
    built = build_order_bom(key, order_no=order_no)
    if not built.get("ok"):
        return {"ok": False, "msg": built.get("msg") or "构造订单 BOM 失败"}

    targets = _targets(built)
    items: List[Dict[str, Any]] = []
    counts = {"ok": 0, "partial": 0, "missing": 0, "optional": 0, "n/a": 0}
    by_group: Dict[str, Dict[str, int]] = {}

    for d in FIELD_DEFS:
        group = d["group"]
        rows = targets.get(group) or []
        total = len(rows)
        vals = [r.get(d["field"]) for r in rows]
        filled = sum(1 for v in vals if _filled(v))
        sample = ""
        for v in vals:
            if _filled(v):
                sample = _sample(v)
                break
        if total == 0:
            status = "n/a"
            detail = "当前子表无数据"
        elif filled == total:
            status = "ok"
            detail = "全部已取到"
        elif filled > 0:
            status = "partial"
            detail = "%d/%d 行有值" % (filled, total)
        else:
            status = "missing"
            detail = "0/%d 行有值" % total
        # ★ 2026-11-24 用户口径（附体检弹窗截图）：
        #   「这里数据不是必须传给erp的，不应该校验，直接推给erp就行了」
        #   非必填字段（材质/花色/品牌/系列/款式/价格/安装位置/房间号/备注/编码等，
        #   多数只能从 ERP 主档或人工补）**一律不算缺口**：报文字段照常留空下发，
        #   体检里单列为 optional（可选未传），既不红叉也不进 ✗ 统计/blocking。
        if not d["required"] and status in ("missing", "partial"):
            status = "optional"
            detail = "可选字段，未取到也照常推送（%d/%d 行有值）" % (filled, total)

        counts[status] = counts.get(status, 0) + 1
        gg = by_group.setdefault(group, {"ok": 0, "partial": 0, "missing": 0,
                                        "optional": 0, "n/a": 0, "total": 0})
        gg[status] = gg.get(status, 0) + 1
        gg["total"] = gg.get("total", 0) + 1

        items.append({
            "group": group,
            "group_label": GROUP_LABELS.get(group, group),
            "field": d["field"],
            "label": d["label"],
            "required": d["required"],
            "rows": total,
            "filled": filled,
            "status": status,
            "detail": detail,
            "sample": sample,
            "source": d["source"] or "无",
            "suggestion": d["suggestion"] or "需人工判断来源",
        })

    # n/a = 该子表当前没有行（HwItem/PrefInfo 按用户口径已不下发）→ 不算缺口
    required_missing = [x for x in items
                        if x["required"] and x["status"] in ("missing", "partial")]
    blocking = []
    warn = list(built.get("warnings") or [])
    for x in required_missing:
        blocking.append("%s.%s（%s）" % (x["group"], x["field"], x["label"]))
    # ★ 2026-11-26：fgoodscode 不能只看“填没填”，还要确认 ERP 主档真的存在。
    code_gaps, code_meta = _erp_code_gaps(built.get("pt") or [])
    if code_meta.get("codes") and not code_meta.get("checked"):
        # ★ 2026-11-27 用户实报「我推送过订单 BOM 应该也能继续推送」：
        #   ERP 主档查询接口临时无响应 ≠ 当前编码无效。之前这条数据已经成功
        #   推送过，重推时仍然被“校验未完成”一刀切拦死，用户没有继续入口。
        #   这里只把“没查成”降级为警告；空值 / 明确查不到的编码仍由下面的
        #   code_gaps 硬拦，不能把未经确认的号当有效号带进 ERP 写入。
        warn.append("ERP 编码主档校验未完成（%s），本次仍允许重推；"
                    "空值或明确查不到的编码仍会拦截。"
                    % (code_meta.get("error") or "ERP 接口无响应"))
    for g in code_gaps:
        code_txt = g.get("code") or "空"
        blocking.append("PtItem.fgoodscode（%s）%s：%s"
                        % (g.get("name") or "第%d行" % (g.get("index", 0) + 1),
                           g.get("label"), code_txt))

    if required_missing:
        warn.append("必填字段有 %d 项未全部取到；真实推送会被拦截。" % len(required_missing))
    if code_gaps:
        warn.append("ERP 编码缺口 %d 行；请先人工新增建档或选择历史号。" % len(code_gaps))
    for _fx in (code_meta.get("fixed") or []):
        warn.append("PtItem.fgoodscode 已按物料库已申报编码纠正：%s %s → %s%s"
                    % (_fx.get("name"), _fx.get("from"), _fx.get("to"),
                       ("（%d 行）" % _fx["count"]) if int(_fx.get("count") or 0) > 1 else ""))
    if code_meta.get("error"):
        warn.append("ERP 编码存在性校验失败（%s），本次只校验空值。" % code_meta["error"])

    return {
        "ok": True,
        "key": key,
        "order_no": built.get("order_no") or "",
        "product_code": built.get("product_code") or "",
        "summary": {
            "fields": len(items),
            "ok": counts.get("ok", 0),
            "partial": counts.get("partial", 0),
            "missing": counts.get("missing", 0),
            "optional": counts.get("optional", 0),
            "n/a": counts.get("n/a", 0),
            "required_missing": len(required_missing),
            "blocking": len(blocking),
            "code_gaps": len(code_gaps),
            "rows": {
                "FgItem": len(built.get("product") and [built["product"]] or []),
                "PtItem": len(built.get("pt") or []),
                "HwItem": len(built.get("hw") or []),
                "PrefInfo": len(built.get("pref") or []),
            },
            "by_group": by_group,
        },
        "items": items,
        "blocking": blocking,
        "code_gaps": code_gaps,
        "code_check": code_meta,
        # ★ 2026-12-02：产品成品外廓（宽/深/高 mm）—— 缺口面板用它回显/编辑；
        #   来源跟 FgItem.fW/fD/fH 同一份（树节点 / spec / drawing_master）。
        "product_dims": {k: (built.get("product") or {}).get(k) for k in ("fW", "fD", "fH")},
        "warnings": warn,
        "payload": built.get("payload") or {},
        "built": built,
    }


def order_bom_preview(key: str, order_no: Any = None) -> Dict[str, Any]:
    """预览：不发送 ERP，返回 audit + payload + can_push。"""
    audit = audit_order_bom(key, order_no=order_no)
    if not audit.get("ok"):
        return audit
    audit["dry_run"] = True
    audit["can_push"] = not audit.get("blocking")
    audit["sent"] = False
    audit["msg"] = ("预览：订单 BOM 柜类报文已构造，未发送。"
                    + (" 必填缺口 %d 项，真实推送会被拦截。" % len(audit.get("blocking") or [])
                       if audit.get("blocking") else " 必填字段齐全，可推送。"))
    return audit


def order_bom_push(key: str, order_no: Any = None) -> Dict[str, Any]:
    """推送订单 BOM 柜类接口。必填字段缺失直接拦截，不把半截报文发给 ERP。

    ★ 2026-11-26（用户口径「允许重推，dry-run 不知道干嘛也不需要」）：
      本函数只有「推送」一种行为，不再有 dry_run 分支 —— 免得同一份报文
      在 writeAll 里被组两遍，也免得「预览」和「推送」两个入口语义打架。
      要看报文或字段明细，走 audit_order_bom（字段体检）/ order_bom_preview（报文预览），
      这两个是用户在 ERP 复核弹窗里主动点的入口，跟写 BOM 这一步无关。
      重推允许：DataId 每次新 UUID，同批次再推由 ERP 侧按它自己的规则处理。
    """
    audit = audit_order_bom(key, order_no=order_no)
    if not audit.get("ok"):
        return audit

    # 兼容仍在读这个键的旧前端：恒 False 表示本次是真推、不是演练。
    audit["dry_run"] = False
    audit["can_push"] = not audit.get("blocking")

    if audit.get("blocking"):
        audit["sent"] = False
        audit["ok"] = False
        audit["msg"] = ("订单 BOM 必填字段未齐全，已拦截，不发送 ERP。缺 %d 项：%s"
                        % (len(audit["blocking"]), "；".join(audit["blocking"][:8])
                           + ("…" if len(audit["blocking"]) > 8 else "")))
        return audit

    payload = audit.get("payload") or {}
    try:
        from common import sfapi_client as sf
        resp = sf.post_json(payload, path=ORDER_BOM_PATH)
    except Exception as e:                                            # noqa: BLE001
        audit["ok"] = False
        audit["sent"] = False
        audit["erp_response"] = None
        audit["msg"] = "推送 %s 失败：%s: %s" % (ORDER_BOM_CODE, type(e).__name__, e)
        return audit

    audit["erp_response"] = resp
    audit["sent"] = True
    try:
        from business_logic.biz_erp_push import _resp_ok
        ok, detail = _resp_ok(resp)
    except Exception:                                                 # noqa: BLE001
        ok = bool(resp.get("Succeed") in (True, "True", "true", 1, "1"))
        detail = _s(resp.get("ErrorMessage") or resp.get("Status"))
    audit["ok"] = bool(ok)
    # 推送成功后把帧图按订单号转发到共享目录；转发失败不回写推送结论，仅在
    # audit["image_share"] 里带提示（附图是附带动作，不能拖垮已成功的 BOM 推送）。
    if audit["ok"]:
        try:
            from business_logic import biz_image_share as _ish
            audit["image_share"] = _ish.sync_order_images(
                key, audit.get("order_no") or order_no)
        except Exception as _ie:  # noqa: BLE001
            audit["image_share"] = {"ok": False, "copied": 0,
                                    "msg": "附图转发异常：%s: %s" % (type(_ie).__name__, _ie)}
    audit["msg"] = ("✅ 推送 %s 成功（%s）" % (ORDER_BOM_CODE, detail) if ok
                    else "❌ 推送 %s 失败：%s" % (ORDER_BOM_CODE, detail))
    return audit


def field_defs() -> List[Dict[str, Any]]:
    """给前端/测试用的字段定义副本。"""
    return [dict(x) for x in FIELD_DEFS]

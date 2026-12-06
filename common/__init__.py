# -*- coding: utf-8 -*-
"""⑤ 通用区（common）。

公共工具函数 / 基础组件 / 跨模块复用的代码：db_common、generic_decorator、vlm_models、
vlm_client、master_data_crud、generic_table_api、freecad_geom、db_seed、config_overlay。

通用区去重产物（2026-10-17 起，调用方保留原函数名做「薄包装」委托，零行为变更）：
  · iter_utils   保序去重 uniq / dedup_by（原 engine_bom._uniq 等）
  · image_utils  图片→dataurl / VLM 送图降采样（原 cad_ai._img_part 等）
  · json_utils   模型输出→JSON 容错链（2026-10-20，原 biz_vlm_parse._extract_json 链）
  · geom_utils   纯数学几何小算法（2026-10-20，原 cad_frames/frame_quick_scan._poly_area）
"""

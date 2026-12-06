# -*- coding: utf-8 -*-
"""API 路由拆分模块。

按业务域拆分路由，避免单文件过大：
- config_router: 系统配置、VLM模型、参数配置
- erp_router: ERP 对接相关接口
- master_data_router: 主数据（用户、物料/工序/工艺路线、产品类别、单位、部件模板、单价）
- bom_router: BOM 管理、记录操作
- parse_router: 图纸解析、上传、预览
- visual_router: 3D/可视化（模型3D、Hi3D、装配示意图）
- misc_router: 图片、文档、通用表格、费用/损耗、规则、状态、登录
"""

from fastapi import APIRouter

# 主路由（聚合所有子路由）
api_router = APIRouter()

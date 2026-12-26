#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""workbench_paths.py —— 科研工作台路径与配置的单一事实来源。

所有脚本（daily_watch / harvest / harvest_sources / refresh_inventory /
link_check / dep_health / migrate_zotero）统一从这里取路径，
不再各自硬编码 D:/ 绝对路径。配置读 config.json 的 meta.bases。

用法：
    import workbench_paths as wp
    wp.BASE          # 工作台根目录
    wp.DEST_ROOT     # 文献库根目录
    wp.SETTINGS_INI  # StudyLab settings.ini（DeepXiv token 等）
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent

if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import paths  # noqa: E402  (工作台自带的相对路径解析器)


def load_config() -> dict:
    """读 config.json（缺失时返回空 dict，不抛异常）。"""
    cfg_file = BASE / "config.json"
    try:
        return json.loads(cfg_file.read_text(encoding="utf-8"))
    except Exception:
        return {}


def bases() -> dict:
    """解析后的 bases 绝对路径字典。"""
    try:
        return paths.resolve_config(load_config())["meta"]["bases"]
    except Exception:
        return {}


_B = bases()


def _p(key: str, fallback: str = "") -> Path:
    v = _B.get(key) or fallback
    return Path(v) if v else Path(fallback or ".")


# 工作台
WORKBENCH = _p("workbench", str(BASE))
CONFIG_JSON = WORKBENCH / "config.json"
STATE_DIR = WORKBENCH / "tasks_state"

# 文献库
DEST_ROOT = _p("literature_lib")

# StudyLab
STUDY = _p("study")
LOG_DIR = STUDY / "literature" / "logs"
REPORT_DIR = STUDY / "literature" / "reports"
INBOX_DIR = STUDY / "literature" / "inbox"
SETTINGS_INI = STUDY / "config" / "settings.ini"

# HermesSci 雷达
RADAR_DIR = _p("hermes") / "radar"
RADAR_JSON = RADAR_DIR / "radar.json"
ZOTERO_EXPORT_PY = RADAR_DIR / "zotero_export.py"

# Zotero
ZOTERO_SW = _p("zotero_sw")
ZOTERO_DATA = ZOTERO_SW / "Zoterodates" if str(ZOTERO_SW) != "." else Path(".")
ZOTERO_DB = ZOTERO_DATA / "zotero.sqlite"

# 状态文件
STATE_HARVEST = STATE_DIR / "harvest_state.json"
STATE_DAILY = STATE_DIR / "daily_watch_state.json"
STATE_PENDING_ZOTERO = STATE_DIR / "pending_zotero.json"
STATE_SHARED_SEEN = STATE_DIR / "shared_seen_ids.json"
STATE_LINK_CHECK = STATE_DIR / "link_check_state.json"
STATE_DEP_HEALTH = STATE_DIR / "dep_health.json"
STATE_ZOTERO_INV = STATE_DIR / "zotero_pdf_inventory.json"

# 清理目录（无 PDF 的元数据卡片 / 隔离待核）
META_ONLY_DIR = "_仅元数据无PDF"
QUARANTINE_DIR = "_隔离待核"


def zotero_mcp_script() -> Path:
    """定位 daily-paper-zotero 技能里的 mcp_call.py（Zotero MCP 桥）。"""
    cand = Path.home() / ".workbuddy" / "skills" / "daily-paper-zotero" / "scripts" / "mcp_call.py"
    return cand


if __name__ == "__main__":
    print(f"WORKBENCH      = {WORKBENCH}")
    print(f"DEST_ROOT      = {DEST_ROOT}")
    print(f"LOG_DIR        = {LOG_DIR}")
    print(f"REPORT_DIR     = {REPORT_DIR}")
    print(f"RADAR_JSON     = {RADAR_JSON}")
    print(f"SETTINGS_INI   = {SETTINGS_INI}")
    print(f"STATE_DIR      = {STATE_DIR}")
    print(f"ZOTERO_DATA    = {ZOTERO_DATA}")
    print(f"mcp_call.py    = {zotero_mcp_script()}")

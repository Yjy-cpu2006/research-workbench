# -*- coding: utf-8 -*-
"""科研工作台 · 写作流水线定义与门禁计算（单一事实来源）。

此前 18 个阶段（10 主线 + 论文 X 光 8 问 + 2 道门禁）硬编码在 index.html 里，
后端只存任意布尔键，既不知道哪些键合法，也无法判断门禁是否真的满足。
本模块把阶段表、门禁依赖与进度计算收到后端：

- 前端通过 GET /api/workflow 取定义，不再各自维护一份；
- GET /api/pipeline 额外返回 progress 与 gates（只读计算结果）；
- 每阶段的「证据 / 备注」随课题存进 state.json 的 notes 字段（可选）。

只依赖标准库，纯函数，不碰文件系统。
"""
from __future__ import annotations

import copy

# 阶段表顺序即页面展示顺序：主线 → X 光 8 问 → 两道门禁（与 2026-12-04 起的口径一致）
_STAGES = [
    # ── 主线 ──
    {"id": "s1", "name": "1 定问题", "note": "可证伪、挂 project", "group": "main"},
    {"id": "s2", "name": "2 定检索式", "note": "可复查", "group": "main"},
    {"id": "s3", "name": "3 筛选文献", "note": "用评分卡", "group": "main"},
    {"id": "s4", "name": "4 精读成卡", "note": "文件名 = citekey", "group": "main"},
    # ── 论文 X 光 8 问：4 精读 → 5 写前门禁之间的质量闸门 ──
    {"id": "x1", "name": "X ① 真问题", "note": "卡在哪一步", "group": "xray"},
    {"id": "x2", "name": "X ② 隐含前提", "note": "c 类穷举", "group": "xray"},
    {"id": "x3", "name": "X ③ 创新点层级", "note": "A/B/C + 文献号", "group": "xray"},
    {"id": "x4", "name": "X ④ 结论-证据", "note": "D1~D4 映射", "group": "xray"},
    {"id": "x5", "name": "X ⑤ 失效场景", "note": "指到图表号", "group": "xray"},
    {"id": "x6", "name": "X ⑥ 审稿质疑", "note": "主质疑 ≤3", "group": "xray"},
    {"id": "x7", "name": "X ⑦ 后续方向", "note": "有 MVP 才算", "group": "xray"},
    {"id": "x8", "name": "X ⑧ 迁移课题", "note": "说清不能迁移", "group": "xray"},
    # ── 门禁 A：写前 ──
    {
        "id": "g5", "name": "5 GATE 写前", "note": "门禁 A", "group": "gate", "gate": True,
        "requires": ["s1", "s2", "s3", "s4",
                     "x1", "x2", "x3", "x4", "x5", "x6", "x7", "x8"],
    },
    # ── 主线续 ──
    {"id": "s6", "name": "6 搭提纲", "note": "论点—证据映射", "group": "main"},
    {"id": "s7", "name": "7 写初稿", "note": "不覆盖旧稿", "group": "main"},
    # ── 门禁 B + C：成文 ──
    {"id": "g8", "name": "8 GATE 成文", "note": "门禁 B + C", "group": "gate", "gate": True,
     "requires": ["g5", "s6", "s7"]},
    # ── 主线收尾 ──
    {"id": "s9", "name": "9 审稿修订", "note": "门禁 D + 重跑 B/C", "group": "main"},
    {"id": "s10", "name": "10 定稿归档", "note": "图号/引用/备份", "group": "main"},
]

WORKFLOW = {
    "version": 1,
    "title": "写作任务进度 · 10 阶段 + 论文 X 光 8 问",
    "stages": _STAGES,
}

STAGE_IDS = tuple(s["id"] for s in _STAGES)
STAGE_NAMES = {s["id"]: s["name"] for s in _STAGES}
GATE_STAGES = tuple(s for s in _STAGES if s.get("gate"))
_GATE_BY_ID = {s["id"]: s for s in GATE_STAGES}

_NOTE_MAX_KEYS = 40
_NOTE_MAX_LEN = 1000


def workflow_definition():
    """返回阶段表的独立副本，调用方改不到模块内常量。"""
    return copy.deepcopy(WORKFLOW)


def progress(stages):
    """计算勾选进度。未知键不计入（旧数据里的脏键不影响分母）。"""
    stages = stages if isinstance(stages, dict) else {}
    done = sum(1 for sid in STAGE_IDS if stages.get(sid) is True)
    return {"done": done, "total": len(STAGE_IDS)}


def _stage_complete(sid, stages):
    """某阶段是否算真正完成：普通阶段看勾选；门禁还要求它的前置全部完成。"""
    if stages.get(sid) is not True:
        return False
    gate = _GATE_BY_ID.get(sid)
    if gate is None:
        return True
    return all(_stage_complete(rid, stages) for rid in gate["requires"])


def gate_status(stages):
    """按 requires 计算每道门禁是否满足，返回缺哪些前置阶段。

    只做「软门禁」：不阻止保存（旧状态里已勾的门禁不会让接口报错），
    但把「差哪几项」明确算出来，页面直接展示。
    前置若本身是门禁（g8 依赖 g5），要求它「勾选且自身前置齐全」才算满足，
    避免「g5 硬勾上但前置没做」让 g8 误显示已满足。
    """
    stages = stages if isinstance(stages, dict) else {}
    out = []
    for g in GATE_STAGES:
        missing = [rid for rid in g["requires"] if not _stage_complete(rid, stages)]
        out.append({
            "id": g["id"],
            "name": g["name"],
            "ready": not missing,
            "missing": missing,
            "missing_names": [STAGE_NAMES.get(rid, rid) for rid in missing],
        })
    return out


def enforce_gates(prev_stages, new_stages):
    """硬门禁校验：新勾选某道门禁但前置不满足时抛 ValueError。

    规则（2027-01-01，与报告第 293 行约定一致）：
    - 只拦「新勾」：prev 未勾、new 勾了、且前置不满足 → 拒绝；
    - 放行旧数据：prev 已经勾了（哪怕是历史脏数据）→ 允许保持，不 brick；
    - 取消勾选永远允许；
    - 前置判断与 gate_status 相同（门禁前置要求自身前置递归齐全）。
    软门禁模式下（config.meta.hard_gates 非 true）调用方不调用本函数。
    """
    prev_stages = prev_stages if isinstance(prev_stages, dict) else {}
    new_stages = new_stages if isinstance(new_stages, dict) else {}
    for g in GATE_STAGES:
        gid = g["id"]
        if new_stages.get(gid) is not True or prev_stages.get(gid) is True:
            continue
        missing = [rid for rid in g["requires"]
                   if not _stage_complete(rid, new_stages)]
        if missing:
            raise ValueError(
                "硬门禁未满足，无法勾选「%s」：还差 %s"
                % (g["name"], "、".join(STAGE_NAMES.get(r, r) for r in missing)))


def clean_notes(notes):
    """严格校验写入的备注：dict[str, str]，只认已知阶段 id，单条 ≤1000 字。"""
    if notes is None:
        return {}
    if not isinstance(notes, dict):
        raise ValueError("notes 必须是对象")
    if len(notes) > _NOTE_MAX_KEYS:
        raise ValueError("备注数量超过上限 %d" % _NOTE_MAX_KEYS)
    out = {}
    for k, v in notes.items():
        key = str(k)
        if key not in STAGE_NAMES:
            raise ValueError("未知阶段键: " + key)
        if not isinstance(v, str):
            raise ValueError("备注必须是字符串: " + key)
        text = v.strip()
        if len(text) > _NOTE_MAX_LEN:
            raise ValueError("备注过长（上限 %d 字）: %s" % (_NOTE_MAX_LEN, key))
        if text:
            out[key] = text
    return out


def normalize_notes(raw):
    """读取时的容错归一：坏数据一律丢弃，不让页面 500。"""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        key = str(k)
        if key in STAGE_NAMES and isinstance(v, str) and v.strip():
            out[key] = v.strip()[:_NOTE_MAX_LEN]
    return out

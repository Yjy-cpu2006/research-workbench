# -*- coding: utf-8 -*-
r"""
科研工作台 · 路径解析（脱敏基础设施）

config.json / daily_watch.py 里的本机路径不写死 D:\...，改用
${hermes}/radar/daily_radar.py 这样的占位符：

  - 同名环境变量最高优先级（跨机器换位置不改配置文件）；
  - 其次取 config.json meta.bases 里的默认值；
  - 仍找不到则抛 KeyError，让启动时立刻报错而不是静默找不到文件。

公开仓库里 config.json 只含占位与 meta.bases 默认值，不泄露目录结构。
"""
import os
import re
from pathlib import Path

BASE = Path(__file__).resolve().parent
_VAR_RE = re.compile(r"\$\{([^}]+)\}")
# Windows 盘符路径（D:\、C:/）在 POSIX 上 is_absolute() 返回 False，
# 但它们语义上就是绝对路径——跨平台判定不能只靠 is_absolute。
_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _is_abs(p: str) -> bool:
    """跨平台的绝对路径判定：POSIX 绝对 / Windows 盘符 / UNC 都算。"""
    return p.startswith(("/", "\\")) or bool(_DRIVE_RE.match(p)) or p.startswith("\\\\")


def _lookup_var(key, bases):
    """查环境变量（不区分大小写：HERMES / hermes 都认），再回退 bases。

    Windows 专属变量（LOCALAPPDATA 等）在 Linux 上不存在时，回落到
    POSIX 等价物，让 ${LOCALAPPDATA} 这类占位在两类机器上都能展开。
    """
    val = os.environ.get(key)
    if val:
        return val
    for k, v in os.environ.items():
        if k.lower() == key.lower() and v:
            return v
    posix_eq = {
        "localappdata": os.path.expanduser("~/.local/share"),
        "appdata": os.path.expanduser("~/.config"),
        "userprofile": os.path.expanduser("~"),
        "systemroot": "/",
    }
    low = key.lower()
    if low in posix_eq:
        return posix_eq[low]
    return bases.get(key)


def _resolve_one(value, bases):
    """单个值做占位替换。

    以 ${var} 开头当纯路径处理（normpath + 相对补绝对）；变量夹在散文
    中间（如 desc「库在 ${obsidian}；已装插件」）只做替换不拼 BASE——
    否则「知识中枢，库在 …」会被当相对路径拼出奇怪字符串。
    """
    if not isinstance(value, str) or "${" not in value:
        return value

    def sub(match):
        key = match.group(1).strip()
        val = _lookup_var(key, bases)
        if not val:
            raise KeyError(
                "路径变量 %s 未定义：请设置同名环境变量或在 config.json "
                "meta.bases 中给出默认值" % key)
        return str(val)

    is_pure_path = value.startswith("${")
    out = _VAR_RE.sub(sub, value)
    if not is_pure_path:
        return out
    out = os.path.normpath(out)
    if not _is_abs(out):   # 跨平台判定，Windows 盘符在 Linux 上也算绝对
        out = str((BASE / Path(out)).resolve())
    return out


def _resolve_bases(raw_bases):
    """解析 bases 自身：允许 bases 之间互相引用，迭代至收敛。

    bases 内部还含占位符时直接给 ops 展开，会查到未展开的原始值——
    多轮迭代收敛后再交给 _resolve_one，保证 bases 书写顺序无关。
    收敛后相对路径（如 ../StudyLab）相对于仓库根补成绝对路径，
    这样 config.json 可以只写相对位置，公开不泄露盘符布局。
    """
    bases = dict(raw_bases)
    for _ in range(8):
        changed = False
        for k, v in list(bases.items()):
            if isinstance(v, str) and "${" in v:
                new_v = _resolve_one(v, bases)
                if new_v != v:
                    bases[k] = new_v
                    changed = True
        if not changed:
            break
    # 相对路径相对仓库根补绝对：bases 的语义是「目录位置」，
    # 相对写法（../StudyLab）在加载时就该变成可用的绝对路径。
    # 用 _is_abs 而非 is_absolute()：D:\... 在 Linux 上也要视为绝对，
    # 否则会被错误拼上 BASE。
    for k, v in list(bases.items()):
        if isinstance(v, str) and v and not v.startswith("${"):
            if not _is_abs(v):
                bases[k] = str((BASE / Path(v)).resolve())
    return bases


def resolve_config(cfg):
    """递归展开配置中所有 ${var} 占位符，返回一份新配置。

    meta.bases 自身会被解析并替换为展开后的绝对路径（供 daily_watch
    等模块直接取用），其余值只做占位替换。
    """
    bases = _resolve_bases(dict(cfg.get("meta", {}).get("bases", {}) or {}))

    def walk(v):
        if isinstance(v, dict):
            return {k: walk(val) for k, val in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return _resolve_one(v, bases)

    resolved = walk(cfg)
    resolved["meta"]["bases"] = bases
    return resolved


if __name__ == "__main__":
    # 自检：打印展开后的 bases 与若干关键路径，方便换机器时核对
    import json
    cfg = resolve_config(json.load(open("config.json", encoding="utf-8")))
    print("ops:", json.dumps(cfg["meta"]["ops"], ensure_ascii=False))
    for t in cfg["tools"]:
        print(f"  {t['id']:20s} {t['kind']:14s} {t['path']}")

# -*- coding: utf-8 -*-
r"""
paths.py 单元测试

paths.py 是路径脱敏的核心：config.json 只存 ${var} 占位与相对路径，
本机位置零硬编码。这里钉死它的关键行为：

- 环境变量优先于 bases，且大小写不敏感（HERMES/hermes 都认）；
- 未定义变量抛 KeyError，不静默留空（启动时报错而非找不到文件）；
- ${var} 开头当纯路径（normpath + 相对补绝对），散文中的变量只替换；
- bases 相对路径（../StudyLab）相对仓库根展开；
- bases 之间的引用迭代收敛，与书写顺序无关；
- resolve_config 不修改原配置、bases 替换为展开后的值。

全部用 mock 的 cfg，不依赖真实 config.json 的具体内容。

运行：
    python -m unittest test_paths -v
"""
import json
import os
import unittest
from pathlib import Path
from unittest import mock

import paths


class TestLookupVar(unittest.TestCase):
    """_lookup_var：环境变量 > bases，大小写不敏感。"""

    def test_env_beats_base(self):
        with mock.patch.dict(os.environ, {"HERMES": "E:/hermes-alt"}, clear=False):
            self.assertEqual(paths._lookup_var("hermes", {"hermes": "D:/hermes"}),
                             "E:/hermes-alt")

    def test_base_as_fallback(self):
        env = {k: v for k, v in os.environ.items()
               if k.lower() != "hermes"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(paths._lookup_var("hermes", {"hermes": "D:/hermes"}),
                             "D:/hermes")

    def test_case_insensitive_env(self):
        with mock.patch.dict(os.environ, {"Study": "E:/study"}, clear=False):
            self.assertEqual(paths._lookup_var("study", {}), "E:/study")

    def test_undefined_returns_none(self):
        self.assertIsNone(paths._lookup_var("nope_var_xyz", {}))


class TestResolveOne(unittest.TestCase):
    """_resolve_one：占位替换 + 纯路径/散文的区分。"""

    def setUp(self):
        self.bases = {"hermes": str(paths.BASE / "opt" / "hermes"),
                      "study": str(paths.BASE.parent / "StudyLab")}

    def test_pure_path_normalized(self):
        # ${hermes}/radar → normpath 后的绝对路径
        out = paths._resolve_one("${hermes}/radar", self.bases)
        self.assertTrue(Path(out).is_absolute())
        self.assertEqual(out, str(Path(self.bases["hermes"]) / "radar"))

    def test_prose_var_not_path_joined(self):
        # 散文「库在 ${hermes}；已装插件」只替换，不能被当相对路径拼 BASE
        out = paths._resolve_one("知识中枢，库在 ${hermes}；已装插件", self.bases)
        self.assertEqual(out, "知识中枢，库在 %s；已装插件" % self.bases["hermes"])
        self.assertNotIn(str(paths.BASE), out.split(self.bases["hermes"])[0])

    def test_no_var_untouched(self):
        self.assertEqual(paths._resolve_one("plain string", self.bases),
                         "plain string")
        self.assertIsNone(paths._resolve_one(None, self.bases))
        self.assertEqual(paths._resolve_one(42, self.bases), 42)

    def test_relative_after_var_resolved_against_base(self):
        # 变量值本身是相对路径时，相对仓库根补绝对
        bases = {"rel": "../somewhere"}
        out = paths._resolve_one("${rel}/sub", bases)
        self.assertEqual(Path(out), (paths.BASE.parent / "somewhere" / "sub"))

    def test_undefined_var_raises(self):
        with self.assertRaises(KeyError) as ctx:
            paths._resolve_one("${nope}/x", {})
        self.assertIn("nope", str(ctx.exception))


class TestResolveBases(unittest.TestCase):
    """_resolve_bases：相对路径展开 + bases 间引用收敛。"""

    def test_relative_made_absolute(self):
        out = paths._resolve_bases({"study": "../StudyLab"})
        self.assertTrue(Path(out["study"]).is_absolute())
        self.assertEqual(Path(out["study"]), paths.BASE.parent / "StudyLab")

    def test_env_var_value_kept(self):
        # 变量值经 normpath 统一为本机分隔符（/ → \），路径语义不变
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": "C:/x/y"}, clear=False):
            out = paths._resolve_bases({"localappdata": "${LOCALAPPDATA}"})
            self.assertEqual(out["localappdata"], str(Path("C:/x/y")))

    def test_cross_reference_order_independent(self):
        # hermes 引用 study，无论书写顺序，都应完全展开
        a = paths._resolve_bases({"study": "../StudyLab",
                                  "hermes": "${study}/hermes"})
        b = paths._resolve_bases({"hermes": "${study}/hermes",
                                  "study": "../StudyLab"})
        self.assertEqual(a["hermes"], b["hermes"])
        self.assertTrue(Path(a["hermes"]).is_absolute())

    def test_absolute_value_untouched(self):
        out = paths._resolve_bases({"abs": "D:/fixed/path"})
        self.assertEqual(out["abs"], "D:/fixed/path")


class TestResolveConfig(unittest.TestCase):
    """resolve_config：整配置递归 + 不变性。"""

    def _cfg(self):
        return {
            "meta": {
                "bases": {"hermes": "../HermesSci", "study": "../StudyLab"},
                "ops": {"radar_dir": "${hermes}/radar",
                        "plain": "text-value"},
            },
            "tools": [
                {"id": "a", "kind": "python_script",
                 "path": "${study}/lit/x.py"},
                {"id": "b", "kind": "url", "path": "https://example.com"},
            ],
            "compass": {"note": "库在 ${hermes}，无路径语义"},
        }

    def test_nested_expansion(self):
        r = paths.resolve_config(self._cfg())
        self.assertEqual(r["meta"]["ops"]["radar_dir"],
                         str(paths.BASE.parent / "HermesSci" / "radar"))
        self.assertEqual(r["tools"][0]["path"],
                         str(paths.BASE.parent / "StudyLab" / "lit" / "x.py"))
        # url 不含变量，原样
        self.assertEqual(r["tools"][1]["path"], "https://example.com")
        # 散文里的变量被替换
        self.assertNotIn("${", r["compass"]["note"])

    def test_input_not_mutated(self):
        cfg = self._cfg()
        snapshot = json.dumps(cfg, sort_keys=True)
        paths.resolve_config(cfg)
        self.assertEqual(json.dumps(cfg, sort_keys=True), snapshot)

    def test_bases_replaced_with_expanded(self):
        r = paths.resolve_config(self._cfg())
        self.assertTrue(Path(r["meta"]["bases"]["hermes"]).is_absolute())

    def test_no_bases_tolerated(self):
        # 没有 meta.bases 的旧配置不应崩
        r = paths.resolve_config({"meta": {"ops": {"a": "plain"}},
                                  "tools": []})
        self.assertEqual(r["meta"]["ops"]["a"], "plain")

    def test_missing_var_in_ops_raises(self):
        cfg = {"meta": {"bases": {}, "ops": {"x": "${undefined}/p"}}}
        with self.assertRaises(KeyError):
            paths.resolve_config(cfg)


class TestRealConfig(unittest.TestCase):
    """对仓库里真实的 config.json 做脱敏不变量检查（公开前的回归门）。"""

    def setUp(self):
        self.cfg_path = paths.BASE / "config.json"
        if not self.cfg_path.is_file():
            self.skipTest("config.json 不存在")

    def test_no_plaintext_absolute_paths(self):
        """公开门禁：config 全文（含 bases）不应有明文绝对路径。

        url 的 http(s):// 是 scheme 不是路径；${var} 占位允许。
        """
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))

        def scan(node):
            if isinstance(node, str):
                if "${" not in node and \
                        not node.startswith(("http://", "https://")) and \
                        Path(node.replace("/", "\\")).drive:
                    yield node
            elif isinstance(node, dict):
                for v in node.values():
                    yield from scan(v)
            elif isinstance(node, list):
                for v in node:
                    yield from scan(v)

        found = list(scan(cfg))
        self.assertEqual(found, [],
                         "config.json 含明文绝对路径，公开前必须脱敏: %r" % found)

    def test_resolve_roundtrip_all_tools_resolve(self):
        """所有非 url 工具的路径展开后必须是绝对路径（运行时可用）。"""
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        resolved = paths.resolve_config(cfg)
        for t in resolved["tools"]:
            if t["kind"] == "url":
                continue
            self.assertTrue(Path(t["path"]).is_absolute(),
                            f"{t['id']} 展开后不是绝对路径: {t['path']}")

    def test_bases_all_relative_or_env(self):
        """bases 的原始值只允许相对路径或 ${标准环境变量}。"""
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        for k, v in cfg["meta"]["bases"].items():
            self.assertTrue(
                v.startswith("${") or not Path(v.replace("/", "\\")).drive,
                f"bases.{k}={v!r} 不是相对路径也不是环境变量占位")


if __name__ == "__main__":
    unittest.main(verbosity=2)

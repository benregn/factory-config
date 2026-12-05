import json
import shutil
import subprocess
import sys
import tempfile
import unittest

from factory_job_test_support import *


class RepoResourcesTest(unittest.TestCase):
    """`fjob repo-resources` resolves .factory/ into per-node arg paths."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name) / "ws"
        self.ws.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _resolve(self):
        return subprocess.run(
            [sys.executable, "-m", IMPL, "repo-resources", str(self.ws)],
            capture_output=True,
            text=True,
            check=False,
        )

    def _skill(self, rel: str, frontmatter: str = "") -> Path:
        d = self.ws / rel
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(frontmatter or "---\nname: x\n---\n")
        return d

    def _manifest(self, data: dict) -> None:
        (self.ws / ".factory").mkdir(exist_ok=True)
        (self.ws / ".factory" / "factory.json").write_text(json.dumps(data))

    def test_no_factory_dir_empty(self):
        p = self._resolve()
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)
        self.assertEqual(
            out, {"worker": [], "acceptance": [], "code": [], "extensions": []}
        )

    def test_auto_skill_defaults_to_all(self):
        skill = self._skill(".factory/skills/foo")
        out = json.loads(self._resolve().stdout)
        for node in ("worker", "acceptance", "code"):
            self.assertEqual(out[node], [str(skill.resolve())])

    def test_frontmatter_flow_list_targets(self):
        skill = self._skill(
            ".factory/skills/foo",
            "---\nmetadata:\n  factory.nodes: [worker, reviewers]\n---\n",
        )
        out = json.loads(self._resolve().stdout)
        s = str(skill.resolve())
        self.assertEqual(out["worker"], [s])
        self.assertEqual(out["acceptance"], [s])
        self.assertEqual(out["code"], [s])

    def test_frontmatter_csv_and_block_list(self):
        a = self._skill(
            ".factory/skills/a",
            "---\nmetadata:\n  factory.nodes: acceptance, code\n---\n",
        )
        b = self._skill(
            ".factory/skills/b", "---\nmetadata:\n  factory.nodes:\n    - worker\n---\n"
        )
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["acceptance"], [str(a.resolve())])
        self.assertEqual(out["code"], [str(a.resolve())])
        self.assertEqual(out["worker"], [str(b.resolve())])

    def test_manifest_targets_any_path_and_wins(self):
        # A skill under .agents/skills named by the manifest: no copy into
        # .factory/, no frontmatter edits (bar's own frontmatter says
        # reviewers but the manifest pins it to worker).
        skill = self._skill(
            ".agents/skills/bar", "---\nmetadata:\n  factory.nodes: reviewers\n---\n"
        )
        self._manifest(
            {"skills": [{"path": ".agents/skills/bar", "nodes": ["worker"]}]}
        )
        out = json.loads(self._resolve().stdout)
        s = str(skill.resolve())
        self.assertEqual(out["worker"], [s])
        self.assertEqual(out["acceptance"], [])
        self.assertEqual(out["code"], [])

    def test_manifest_and_discovery_dedupe(self):
        skill = self._skill(".factory/skills/foo")
        self._manifest(
            {"skills": [{"path": ".factory/skills/foo", "nodes": ["worker"]}]}
        )
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["worker"], [str(skill.resolve())])
        self.assertEqual(out["acceptance"], [])

    def test_manifest_extension_and_auto_extensions(self):
        ext = self.ws / "tools" / "x.ts"
        ext.parent.mkdir(parents=True)
        ext.write_text("// ext")
        auto = self.ws / ".factory" / "extensions"
        auto.mkdir(parents=True)
        (auto / "y.ts").write_text("// auto")
        self._manifest({"extensions": ["tools/x.ts"]})
        out = json.loads(self._resolve().stdout)
        self.assertEqual(
            out["extensions"],
            sorted([str(ext.resolve()), str((auto / "y.ts").resolve())]),
        )

    def test_unknown_target_fails_naming_path(self):
        self._skill(
            ".factory/skills/foo",
            "---\nmetadata:\n  factory.nodes: [worker, bogus]\n---\n",
        )
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("bogus", p.stderr)
        self.assertIn("SKILL.md", p.stderr)

    def test_path_escape_fails(self):
        outside = self.ws.parent / "outside"
        outside.mkdir()
        (outside / "SKILL.md").write_text("---\nname: x\n---\n")
        self._manifest({"skills": [{"path": "../outside"}]})
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("escapes", p.stderr)

    def test_manifest_missing_path_fails(self):
        self._manifest({"skills": [{"path": ".agents/skills/ghost"}]})
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("SKILL.md", p.stderr)

    def test_stray_file_in_skills_fails(self):
        d = self.ws / ".factory" / "skills"
        d.mkdir(parents=True)
        (d / "loose.txt").write_text("x")
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("loose.txt", p.stderr)

    def test_manifest_without_nodes_falls_to_frontmatter(self):
        # Middle precedence tier: a manifest entry naming the path but
        # omitting `nodes` must let the skill's own frontmatter decide.
        skill = self._skill(
            ".factory/skills/foo",
            "---\nmetadata:\n  factory.nodes: [acceptance]\n---\n",
        )
        self._manifest({"skills": [{"path": ".factory/skills/foo"}]})
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["acceptance"], [str(skill.resolve())])
        self.assertEqual(out["worker"], [])

    def test_manifest_null_nodes_falls_to_frontmatter(self):
        skill = self._skill(
            ".factory/skills/foo", "---\nmetadata:\n  factory.nodes: [code]\n---\n"
        )
        self._manifest({"skills": [{"path": ".factory/skills/foo", "nodes": None}]})
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["code"], [str(skill.resolve())])
        self.assertEqual(out["worker"], [])

    def test_nested_metadata_factory_nodes_yaml(self):
        # The natural YAML spelling — nested maps, not a dotted literal.
        skill = self._skill(
            ".factory/skills/foo",
            "---\nname: x\nmetadata:\n  factory:\n    nodes: [worker]\n---\n",
        )
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["worker"], [str(skill.resolve())])
        self.assertEqual(out["acceptance"], [])

    def test_block_scalar_text_cannot_self_declare(self):
        # A `factory.nodes:` example inside a literal block scalar is
        # documentation, not a declaration — the skill stays at `all`.
        skill = self._skill(
            ".factory/skills/foo",
            "---\nname: x\ndescription: |\n  usage example:\n"
            "    factory.nodes: [worker]\n---\nbody\n",
        )
        out = json.loads(self._resolve().stdout)
        for node in ("worker", "acceptance", "code"):
            self.assertEqual(out[node], [str(skill.resolve())])

    def test_same_indent_block_list_and_comment(self):
        skill = self._skill(
            ".factory/skills/foo",
            "---\nmetadata:\n  factory.nodes:  # scoped\n"
            "  - worker  # why\n  - reviewers\n---\n",
        )
        out = json.loads(self._resolve().stdout)
        s = str(skill.resolve())
        self.assertEqual([s], out["worker"])
        self.assertEqual([s], out["acceptance"])
        self.assertEqual([s], out["code"])

    def test_bom_and_trailing_comment_tolerated(self):
        skill = self._skill(
            ".factory/skills/foo",
            "﻿---\nmetadata:\n  factory.nodes: [worker] # note\n---\n",
        )
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["worker"], [str(skill.resolve())])
        self.assertEqual(out["acceptance"], [])

    def test_unterminated_frontmatter_fails(self):
        self._skill(
            ".factory/skills/foo", "---\nmetadata:\n  factory.nodes: [worker]\n"
        )
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("unterminated", p.stderr)

    def test_falsy_nonlist_manifest_keys_fail(self):
        for bad in (
            {"skills": False},
            {"skills": 0},
            {"skills": "x"},
            {"extensions": True},
            {"extensions": {}},
            [1, 2],
        ):
            self._manifest(bad)  # ty: ignore[invalid-argument-type] — deliberate bad input
            p = self._resolve()
            self.assertEqual(p.returncode, 1, bad)
            self.assertIn("factory.json", p.stderr, bad)
            self.assertNotIn("Traceback", p.stderr)
            (self.ws / ".factory" / "factory.json").unlink()

    def test_manifest_nodes_wrong_type_fails(self):
        self._skill(".factory/skills/foo")
        self._manifest({"skills": [{"path": ".factory/skills/foo", "nodes": 5}]})
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("nodes", p.stderr)
        self.assertIn("skills[0]", p.stderr)

    def test_absolute_in_tree_path_fails(self):
        self._skill(".factory/skills/foo")
        self._manifest(
            {"skills": [{"path": str((self.ws / ".factory/skills/foo").resolve())}]}
        )
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("absolute path", p.stderr)

    def test_root_resolving_path_fails(self):
        (self.ws / "SKILL.md").write_text("---\nname: x\n---\n")
        for bad in (".", ""):
            self._manifest({"skills": [{"path": bad}]})
            p = self._resolve()
            self.assertEqual(p.returncode, 1, bad)
            self.assertIn("checkout root", p.stderr)

    def test_factory_dirs_as_files_fail(self):
        (self.ws / ".factory").mkdir()
        (self.ws / ".factory" / "skills").write_text("x")
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("skills", p.stderr)

    def test_symlink_escape_fails(self):
        outside = self.ws.parent / "outside-skill"
        outside.mkdir()
        (outside / "SKILL.md").write_text("---\nname: x\n---\n")
        d = self.ws / ".factory" / "skills"
        d.mkdir(parents=True)
        (d / "evil").symlink_to(outside)
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("escapes", p.stderr)

    def test_missing_workspace_fails(self):
        p = subprocess.run(
            [sys.executable, "-m", IMPL, "repo-resources", str(self.ws / "gone")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p.returncode, 1)
        self.assertIn("not a directory", p.stderr)

    def test_non_ts_extension_fails(self):
        d = self.ws / ".factory" / "extensions"
        d.mkdir(parents=True)
        (d / "x.js").write_text("// no")
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("x.js", p.stderr)

    def test_commented_context_lines_still_scope(self):
        # A trailing `# comment` on a context line is legal YAML — the
        # nested declaration must still resolve, not widen to all nodes.
        skill = self._skill(
            ".factory/skills/foo",
            "---\nmetadata:  # provenance\n  factory:  # audience\n"
            "    nodes: [worker]\n---\n",
        )
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["worker"], [str(skill.resolve())])
        self.assertEqual(out["acceptance"], [])
        self.assertEqual(out["code"], [])

    def test_bare_factory_map_scopes(self):
        # `factory:` is the audience namespace wherever the map sits — a
        # nested nodes under it resolves like the metadata-wrapped shape.
        skill = self._skill(
            ".factory/skills/foo", "---\nfactory:\n  nodes: [acceptance]\n---\n"
        )
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["acceptance"], [str(skill.resolve())])
        self.assertEqual(out["worker"], [])
        self.assertEqual(out["code"], [])

    def test_inline_flow_audience_fails_closed(self):
        # Flow maps are outside the small parser's grammar — a nodes-ish
        # key hidden inside an inline value must fail loudly, never widen.
        for body in (
            "metadata: {factory: {nodes: [worker]}}",
            "factory: {nodes: [worker]}",
        ):
            self._skill(".factory/skills/foo", f"---\n{body}\n---\n")
            p = self._resolve()
            self.assertEqual(p.returncode, 1, body)
            self.assertIn("factory.nodes", p.stderr)
            shutil.rmtree(self.ws / ".factory/skills/foo")

    def test_stray_nodes_key_fails_closed(self):
        # `nodes:` outside a `factory:` mapping looks like an audience
        # declaration the parser cannot attribute — reject, never widen.
        for body in ("nodes: [worker]", "metadata:\n  nodes: [worker]"):
            self._skill(".factory/skills/foo", f"---\n{body}\n---\n")
            p = self._resolve()
            self.assertEqual(p.returncode, 1, body)
            self.assertIn("factory:", p.stderr)
            shutil.rmtree(self.ws / ".factory/skills/foo")

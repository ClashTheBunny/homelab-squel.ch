import ast
import importlib.machinery
import importlib.util
import json
import pathlib
import subprocess
import tempfile
import unittest

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


class UniqueKeyLoader(yaml.SafeLoader):
    """YAML SafeLoader that rejects duplicate keys within any mapping."""


def _construct_unique_mapping(loader, node, deep=False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ValueError(
                f"duplicate YAML key {key!r} at line {key_node.start_mark.line + 1}"
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def _load_helm_diff_module():
    script_path = REPO_ROOT / "scripts" / "helm-diff"
    loader = importlib.machinery.SourceFileLoader("helm_diff_script", str(script_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class TestBaselineCI(unittest.TestCase):
    def test_yaml_files_parse_without_duplicate_keys(self):
        checked = 0
        for path in sorted(REPO_ROOT.rglob("*")):
            if ".git" in path.parts or ".jj" in path.parts or "templates" in path.parts:
                continue
            if path.name == "mkdocs.yml" or path.suffix not in (".yaml", ".yml"):
                continue
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            with self.subTest(file=str(path.relative_to(REPO_ROOT))):
                list(yaml.load_all(text, Loader=UniqueKeyLoader))
                checked += 1
        self.assertGreater(checked, 0)

    def test_helm_charts_define_required_metadata(self):
        charts = sorted(REPO_ROOT.rglob("Chart.yaml"))
        self.assertGreater(len(charts), 0)
        for chart_path in charts:
            rel = str(chart_path.relative_to(REPO_ROOT))
            with self.subTest(chart=rel):
                data = yaml.safe_load(chart_path.read_text(encoding="utf-8"))
                self.assertIsInstance(data, dict)
                self.assertEqual(data.get("apiVersion"), "v2")
                self.assertTrue(data.get("name"))
                self.assertIn("version", data)
                for dep in data.get("dependencies") or []:
                    self.assertTrue(dep.get("name"))
                    self.assertTrue(dep.get("version"))
                    self.assertTrue(dep.get("repository"))

    def test_woodpecker_workflows_valid_v3_schema(self):
        wp_dir = REPO_ROOT / ".woodpecker"
        self.assertTrue(wp_dir.is_dir())
        workflows = sorted(wp_dir.glob("*.yaml"))
        self.assertIn(wp_dir / "ci.yaml", workflows)

        for wf_path in workflows:
            rel = str(wf_path.relative_to(REPO_ROOT))
            with self.subTest(workflow=rel):
                data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
                self.assertIsInstance(data, dict)
                when_block = data.get("when")
                self.assertIsInstance(when_block, list, "Woodpecker v3 requires list `when:` with explicit `event`")
                self.assertTrue(when_block)
                for clause in when_block:
                    self.assertIn("event", clause)
                    if "path" in clause:
                        self.assertIsInstance(clause["path"], dict)
                steps = data.get("steps")
                self.assertIsInstance(steps, dict)
                self.assertTrue(steps)
                for step_name, step_cfg in steps.items():
                    self.assertTrue(step_cfg.get("image"), f"step {step_name} missing image")
                    for step_when in step_cfg.get("when") or []:
                        if "path" in step_when:
                            self.assertIsInstance(step_when["path"], dict)

        ci_wf = yaml.safe_load((wp_dir / "ci.yaml").read_text(encoding="utf-8"))
        events = set()
        for clause in ci_wf["when"]:
            ev = clause["event"]
            if isinstance(ev, list):
                events.update(ev)
            else:
                events.add(ev)
        self.assertIn("pull_request", events)
        self.assertIn("push", events)

    def test_scripts_syntax_valid(self):
        candidates = sorted((REPO_ROOT / "scripts").glob("*")) + sorted(
            (REPO_ROOT / "bootstrap").glob("*/apply.sh")
        )
        self.assertGreater(len(candidates), 0)
        for script in candidates:
            if not script.is_file():
                continue
            rel = str(script.relative_to(REPO_ROOT))
            text = script.read_text(encoding="utf-8")
            shebang = text.splitlines()[0] if text else ""
            with self.subTest(script=rel):
                if "python" in shebang:
                    ast.parse(text, filename=rel)
                elif "sh" in shebang:
                    res = subprocess.run(
                        ["sh", "-n", str(script)],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(res.returncode, 0, res.stderr)

    def test_renovate_config_valid_json(self):
        data = json.loads((REPO_ROOT / "renovate.json5").read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict)

    def test_helm_diff_handles_changed_charts_and_non_helm_dirs(self):
        mod = _load_helm_diff_module()
        with tempfile.TemporaryDirectory() as tmpd:
            tmp = pathlib.Path(tmpd)
            src = tmp / "src"
            tgt = tmp / "tgt"
            for base in (src, tgt):
                (base / "system" / "unchanged").mkdir(parents=True)
                (base / "system" / "unchanged" / "Chart.yaml").write_text(
                    "apiVersion: v2\nname: unchanged\nversion: 0.0.0\n",
                    encoding="utf-8",
                )
                (base / "system" / "changed").mkdir(parents=True)
                (base / "system" / "changed" / "values.yaml").write_text(
                    "a: 1\n", encoding="utf-8"
                )
                (base / "system" / "k8up-operator").mkdir(parents=True)
                (base / "system" / "k8up-operator" / "kustomization.yaml").write_text(
                    "apiVersion: kustomize.config.k8s.io/v1beta1\n",
                    encoding="utf-8",
                )
            (src / "system" / "changed" / "values.yaml").write_text(
                "a: 2\n", encoding="utf-8"
            )

            changed = mod.changed_charts(str(src), str(tgt), "system")
            self.assertEqual(changed, ["changed"])

            rendered = tmp / "rendered.yaml"
            mod.render_helm_chart(
                str(src / "system" / "k8up-operator"),
                "k8up-operator",
                "k8up-operator",
                str(rendered),
            )
            self.assertEqual(rendered.read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main()

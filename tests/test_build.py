"""Offline checks for the registry build. No credentials or external services are required."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import build


class BuildTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.artifacts = self.work / "artifacts"
        self.out = self.work / "candidate"
        self.manifest = self.artifacts / "demo" / "provider.toml"
        self.manifest.parent.mkdir(parents=True)
        self.manifest.write_text(
            'schema_version = 1\nid = "demo"\nversion = "1.0.0"\nname = "Demo"\n'
            'description = "Example provider"\nroot_url = "https://example.org"\n'
        )
        self.item = dict(id="demo", kind="provider", version="1.0.0", publisher="Fixture",
                         source="nuo-ext-demo", commit="f" * 40, digest="a" * 64,
                         files={"provider.toml": build.sha(self.manifest.read_bytes())})
        self.registry = dict(schema=1, target="linux-x86_64", package=[self.item])

    def run_build(self):
        return build.build(build.validate(self.registry), "unused", self.out, 2, 14,
                           artifacts=self.artifacts)

    def test_data_packages_are_verified_without_running_code(self):
        self.registry.update(schema=2, package=[])
        for kind, name, filename, declaration in (
            ("skill", "docs", "SKILL.md",
             b"---\nname: docs\ndescription: Read this\nmetadata:\n  version: '1.0.0'\n---\nHello."),
            ("bundle", "suite", "bundle.toml",
             b'schema_version=1\nid="suite"\nname="Suite"\nversion="1.0.0"\ndescription="Docs"\n'
             b'[members]\nskills=["docs"]'),
        ):
            folder = self.artifacts / name
            folder.mkdir()
            (folder / filename).write_bytes(declaration)
            files = {filename: build.sha(declaration)}
            if kind == "skill":
                (folder / "scripts").mkdir()
                script = b"raise AssertionError()"
                (folder / "scripts/check.py").write_bytes(script)
                files["scripts/check.py"] = build.sha(script)
            self.registry["package"].append(dict(
                self.item, id=name, kind=kind, target="any", files=files,
                digest=build.catalog.content_digest(kind, files)))
        with patch.object(build, "server_receipt", side_effect=AssertionError):
            self.run_build()
        result = json.loads((self.out / "catalog.json").read_bytes())
        self.assertEqual(result["schema"], 3)
        for entry in result["entries"]:
            self.assertEqual(entry["target"], "any")
            self.assertEqual(entry["provides"], {"skills": ["docs"]})
            self.assertEqual(entry["exports"], [])
            self.assertEqual(entry["dependencies"], [])

    def test_skill_wasm_resources_require_exact_source_pins(self):
        self.assertTrue(build.source_asset("skill", "assets/app.wasm"))
        self.assertFalse(build.rebuildable("skill", "assets/app.wasm"))
        self.assertTrue(build.rebuildable("workflow", "app.wasm"))
        self.assertFalse(build.source_asset("provider", "plugin.wasm"))
        self.assertFalse(build.rebuildable("provider", "plugin.wasm"))

    def test_sources_and_server_use_the_same_layout(self):
        org = self.work / "runnuo"
        binary = Path("target/debug/nuo-server")
        (org / "main/nuo-server").mkdir(parents=True)
        (org / "nuo-server").mkdir()
        self.assertEqual(build.workspace_defaults(org), (org, org / "nuo-server" / binary))
        workspace = org / "workspace"
        workspace.mkdir()
        # A missing local binary must not select the old server or the main checkout.
        self.assertEqual(build.workspace_defaults(org),
                         (workspace, workspace / "nuo-server-local" / binary))

    def test_rejects_workspace_link_to_main(self):
        org = self.work / "runnuo"
        (org / "main").mkdir(parents=True)
        (org / "workspace").symlink_to("main", target_is_directory=True)
        with self.assertRaises(build.Invalid):
            build.workspace_defaults(org)

    @unittest.skipUnless(build.DEFAULT_REGISTRY.is_file(), "requires the sibling registry")
    def test_reviewed_registrations_round_trip(self):
        registry = build.read_registry(build.DEFAULT_REGISTRY)
        self.assertEqual(registry, tomllib.loads(build.render_registry(registry)))
        by_id = {p["id"]: p for p in registry["package"]}
        self.assertEqual(by_id["review"]["kind"], "workflow")
        if registry["schema"] == 1:
            self.assertEqual(by_id["scout"]["kind"], "extension")
            self.assertIn("workflows/quick-check/plugin.toml", by_id["preflight"]["files"])
            self.assertNotIn("workflows/quick-check/app.wasm", by_id["preflight"]["files"])
            return
        self.assertEqual(by_id["scout"]["kind"], "agent")
        self.assertEqual(by_id["scout-monitor"]["kind"], "workflow")
        self.assertEqual(by_id["quick-check"]["kind"], "workflow")
        self.assertIn("plugin.toml", by_id["quick-check"]["files"])
        self.assertNotIn("app.wasm", by_id["quick-check"]["files"])
        for name in ("scout-suite", "preflight-suite"):
            self.assertEqual(by_id[name]["kind"], "bundle")
            self.assertIn("bundle.toml", by_id[name]["files"])
        self.assertEqual(by_id["release-review"]["kind"], "skill")
        self.assertIn("SKILL.md", by_id["release-review"]["files"])

    def test_invalid_pins_duplicate_ids_and_extra_paths_fail_closed(self):
        for field, bad in (("source", "../repo"), ("digest", "0" * 63), ("commit", "main"),
                           ("kind", "unknown"), ("publisher", ""), ("id", "invalid/name")):
            altered = deepcopy(self.registry)
            altered["package"][0][field] = bad
            with self.subTest(field=field), self.assertRaises(build.Invalid):
                build.validate(altered)
        for path in ("../escape", "/absolute", "credentials.toml", ".env", "hook.js",
                     "bin/nuo-tool-demo", "agents/a/agent.toml", "foo\\bar"):
            altered = deepcopy(self.registry)
            altered["package"][0]["files"][path] = "a" * 64
            with self.subTest(path=path), self.assertRaises(build.Invalid):
                build.validate(altered)
        self.registry["package"].append(deepcopy(self.item))
        with self.assertRaises(build.Invalid):
            build.validate(self.registry)

    def test_changed_files_are_rejected_even_in_a_pin_proposal(self):
        self.manifest.write_text('id = "changed"')
        with self.assertRaisesRegex(build.Invalid, "changed artifact"):
            self.run_build()
        with self.assertRaisesRegex(build.Invalid, "changed artifact"):
            build.propose_pins(self.registry, self.artifacts, "unused")
        self.assertFalse(self.out.exists())

    def test_artifacts_must_be_exact_and_regular(self):
        stray = self.manifest.with_name("extra.toml")
        stray.write_text("unrelated")
        with self.assertRaisesRegex(build.Invalid, "unexpected release content"):
            self.run_build()
        stray.unlink()
        other = self.manifest.rename(self.work / "manifest")
        self.manifest.symlink_to(other)
        with self.assertRaises(build.Invalid):
            self.run_build()
        self.assertFalse(self.out.exists())
        for name in ("..", "../fixture", "/tmp", "path/../fixture", "foo//bar"):
            with self.subTest(name=name), self.assertRaises(build.Invalid):
                build.regular(self.work, name, 12)

    def test_private_information_is_refused_before_publication(self):
        for example in [b"/home/example/.cargo/cache", b"/Users/example/projects/test",
                        b"/data/projects/sample", b"/build/home/personal/project",
                        b"-----BEGIN PRIVATE KEY-----", b"user_" + b"x" * 64]:
            with self.assertRaises(build.Invalid):
                build.inspect_file("prompt.md", example)
        for example in [b'/build/home/.rustup/toolchains', b'/build/home/.cargo/registry',
                        b'/build/projects/extensions']:
            build.inspect_file("prompt.md", example)
        with self.assertRaises(build.Invalid):
            build.inspect_file("provider.toml", b'[auth.oauth]\nclient_secret="private"')

    def test_only_clean_catalog_and_objects_are_exported(self):
        receipt = dict(kind="provider", id="demo", digest=self.item["digest"], dependencies={})
        verified = {"ok": True, "package": {"digest": self.item["digest"]}}
        with patch.object(build, "server_receipt", side_effect=[receipt, verified]), \
                patch.object(build.time, "time", return_value=1800000000):
            digest = self.run_build()
        raw = (self.out / "catalog.json").read_bytes()
        self.assertEqual(build.sha(raw), digest)
        index = json.loads(raw)
        self.assertEqual(index["version"], 2)
        self.assertEqual(index["schema"], 2)
        self.assertEqual(index["expires"], 1800000000 + 14 * 86400)
        entry, = index["entries"]
        self.assertEqual(entry["id"], "demo")
        self.assertEqual(entry["publisher"], "Fixture")
        self.assertNotIn("source", entry)
        self.assertNotIn("commit", entry)
        self.assertEqual({p.name for p in self.out.iterdir()}, {"catalog.json", "objects"})
        obj, = (self.out / "objects").iterdir()
        self.assertEqual(obj.name, entry["files"][0]["sha256"])
        self.assertEqual(obj.read_bytes(), self.manifest.read_bytes())
        with self.assertRaises(build.Invalid):
            self.run_build()
        self.assertEqual(raw, (self.out / "catalog.json").read_bytes())

    def test_host_digest_and_dependency_checks_precede_publication(self):
        receipt = dict(kind="provider", id="demo", digest="b" * 64, dependencies={})
        with patch.object(build, "server_receipt", return_value=receipt), \
                self.assertRaisesRegex(build.Invalid, "package digest changed"):
            self.run_build()
        receipt.update(digest=self.item["digest"], dependencies={"tools": ["missing"]})
        with patch.object(build, "server_receipt", return_value=receipt), \
                self.assertRaisesRegex(build.Invalid, "required tool is missing"):
            self.run_build()
        self.assertFalse(self.out.exists())

    def test_digest_proposal_preserves_files_and_normal_review_policy(self):
        receipt = dict(kind="provider", id="demo", digest="b" * 64, dependencies={})
        candidate = deepcopy(self.item)
        objects = self.work / "objects"
        objects.mkdir()
        with patch.object(build, "server_receipt", return_value=receipt):
            with self.assertRaisesRegex(build.Invalid, "package digest changed"):
                build.propose_pins(self.registry, self.artifacts, "unused")
            entry = build.stage(candidate, self.manifest.parent, self.work, objects, "unused",
                                propose_digest=True)
            self.assertEqual(entry["digest"], receipt["digest"])
            self.assertEqual(candidate["files"], self.item["files"])
            self.assertEqual((objects / self.item["files"]["provider.toml"]).read_bytes(),
                             self.manifest.read_bytes())
            self.manifest.write_text("changed")
            with self.assertRaisesRegex(build.Invalid, "changed artifact"):
                build.stage(candidate, self.manifest.parent, self.work / "another", objects,
                            "unused", propose_digest=True)

    def test_version_and_expiry_limits(self):
        for version, days in [(1, 14), (2**64, 14), (2, 0), (2, 91)]:
            with self.subTest(version=version, days=days), self.assertRaises(build.Invalid):
                build.build(self.registry, "unused", self.out, version, days, self.artifacts)

    def test_workflow_assets_follow_the_declared_strategy_and_preset(self):
        wasm = dict(orchestration={"abi": 2}, preset=True)
        parallel = dict(orchestration={"strategy": "parallel"})
        self.assertEqual(build.expected_files("workflow", wasm, self.work),
                         {"plugin.toml", "app.wasm", "example.toml"})
        self.assertEqual(build.expected_files("workflow", parallel, self.work), {"plugin.toml"})
        for path in ("workflows/../../escape", "agents/obj/prompt.md", "agents/sub/extra.toml",
                     "workflows/example/helper.wasm", "workflows/example/debug.log"):
            altered = deepcopy(self.registry)
            altered["package"][0].update(kind="extension",
                                         files={"plugin.toml": "a" * 64, path: "b" * 64})
            with self.subTest(path=path), self.assertRaises(build.Invalid):
                build.validate(altered)

    def test_proposal_preserves_registration_and_never_publishes(self):
        workflow = self.artifacts / "sample"
        workflow.mkdir()
        spec = b'id = "sample"\nversion = "1"\nname = "Sample"\ndescription = "Sample"\n[orchestration]\nabi = 2\n'
        (workflow / "plugin.toml").write_bytes(spec)
        module = b"\x00asm\x01\x00\x00\x00"
        (workflow / "app.wasm").write_bytes(module)
        self.item.update(id="sample", source="nuo-ext-sample", kind="workflow", version="1",
                         files={"plugin.toml": build.sha(spec), "app.wasm": "0" * 64})
        before = deepcopy(self.registry)
        receipt = dict(kind="bundle", id="sample", digest="b" * 64, dependencies={},
                       provides={"workflows": ["sample"]})
        with patch.object(build, "server_receipt", return_value=receipt):
            candidate = build.propose_pins(self.registry, self.artifacts, "unused")
        before["package"][0]["digest"] = receipt["digest"]
        before["package"][0]["files"]["app.wasm"] = build.sha(module)
        self.assertEqual(tomllib.loads(candidate), before)
        self.assertFalse(self.out.exists())

    @unittest.skipUnless(build.DEFAULT_SERVER.is_file() and build.DEFAULT_ARTIFACTS.is_dir(),
                         "requires the prepared local artifacts and server")
    def test_real_release_tree_against_local_host(self):
        registered = build.read_registry(build.DEFAULT_REGISTRY)["package"]
        for p in registered:
            if not all((build.DEFAULT_ARTIFACTS / p["id"] / path).exists() for path in p["files"]):
                self.skipTest("the local release tree is incomplete")
        result = subprocess.run([sys.executable, "-IB", ROOT / "build.py", "--version", "2", "--days", "14",
                                 "--artifacts", build.DEFAULT_ARTIFACTS, "--out", self.out],
                                cwd=self.work, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        entries = json.loads((self.out / "catalog.json").read_bytes())["entries"]
        canonical = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()
        reviewed = (build.REGISTRY / "entries.sha256").read_text(encoding="ascii").strip()
        self.assertEqual(build.sha(canonical), reviewed)
        self.assertEqual([(e["id"], e["digest"]) for e in entries],
                         [(p["id"], p["digest"]) for p in registered])


if __name__ == "__main__":
    unittest.main()

"""Exercise pinned source preparation in isolated local Git repositories."""

from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import rebuild


class PinnedSources(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.repo = self.base / "nuo-ext-sample"
        self.repo.mkdir()
        self.sdk = self.base / "nuo-lib/crates"
        (self.sdk / "nuo-app-sdk").mkdir(parents=True)
        (self.sdk / "nuo-tool-sdk").mkdir()
        self.work = self.base / "build"
        self.work.mkdir()
        self.git("init", "--quiet", "--initial-branch=main", "--object-format=sha1")

    def test_reuse_is_bound_to_both_source_and_approved_binary(self):
        binary = b"reviewed"
        package = dict(id="sample", kind="workflow", commit="a" * 40,
                       files={"app.wasm": rebuild.sha(binary)})
        previous = {"sample": package}
        artifact = self.work / "sample/app.wasm"
        artifact.parent.mkdir()
        artifact.write_bytes(binary)
        self.assertEqual(rebuild.reusable_code(package, previous, self.work), binary)
        changed = dict(package, commit="b" * 40)
        self.assertIsNone(rebuild.reusable_code(changed, previous, self.work))
        artifact.write_bytes(b"unreviewed")
        with self.assertRaisesRegex(ValueError, "binary changed"):
            rebuild.reusable_code(package, previous, self.work)

    def git(self, *args, data=b""):
        return subprocess.check_output(
            ["git", "-C", self.repo, *args], input=data,
            env={"HOME": str(self.base), "GIT_CONFIG_NOSYSTEM": "1",
                 "PATH": os.environ["PATH"]},
        ).decode().strip()

    def fixture(self, sdk="../nuo-lib", mode="100644"):
        manifest = f'[dependencies]\nnuo-app-sdk = {{ path = "{sdk}/crates/nuo-app-sdk" }}\n'
        blob = self.git("hash-object", "-w", "--stdin", data=manifest.encode())
        tree = self.git("mktree", data=f"{mode} blob {blob}\tCargo.toml\n".encode())
        identity = "Test <fixture@example.invalid> 1700000000 +0000"
        obj = f"tree {tree}\nauthor {identity}\ncommitter {identity}\n\nTest\n"
        pin = self.git("hash-object", "-w", "-t", "commit", "--stdin", data=obj.encode())
        return pin, manifest

    def prepare(self, revision, kind="workflow"):
        return rebuild.prepare_source(self.repo, {"kind": kind, "commit": revision}, self.work)

    def test_workspace_move_keeps_logical_build_paths(self):
        org = self.base / "runnuo"
        flags = rebuild.remap_flags(org / "workspace").split()
        self.assertIn(f"--remap-path-prefix={org}/workspace=/build/projects/runnuo", flags)
        self.assertIn(f"--remap-path-prefix={ROOT}=/build/projects/runnuo-hub/builder", flags)
        self.assertIn(f"--remap-path-prefix={org.parent}=/build/projects",
                      rebuild.remap_flags(org).split())

    def test_old_pin_ignores_new_head_local_changes_and_replacement_refs(self):
        old, manifest = self.fixture("../../nuo-lib")
        current, _ = self.fixture()
        self.git("update-ref", "refs/heads/main", current)
        self.git("update-ref", "refs/replace/" + old, current)
        dirty = self.repo / "Cargo.toml"
        dirty.write_text("local edits")
        (self.repo / "build.rs").write_text("untracked file")
        copy = self.prepare(old)
        self.assertEqual(copy.parent, self.work / "extensions")
        self.assertEqual((copy / "Cargo.toml").read_text(),
                         manifest.replace("../../nuo-lib", str(self.sdk.parent)))
        self.assertFalse((copy / "build.rs").exists())
        self.assertEqual(dirty.read_text(), "local edits")
        self.assertEqual(self.git("rev-parse", "HEAD"), current)

    def test_flat_pin_relocates_only_the_sdk_path_in_the_copy(self):
        revision, manifest = self.fixture()
        copy = self.prepare(revision, "extension")
        self.assertEqual(copy.parent, self.work)
        self.assertEqual((copy / "Cargo.toml").read_text(),
                         manifest.replace("../nuo-lib", str(self.sdk.parent)))
        self.assertEqual(rebuild.git_source(self.repo, revision, "Cargo.toml", self.work),
                         manifest.encode())

    def test_rejects_source_symlink(self):
        with self.assertRaisesRegex(rebuild.Invalid, "link or submodule"):
            self.prepare(self.fixture(mode="120000")[0])

    def test_rejects_unexpected_sdk_path(self):
        with self.assertRaisesRegex(rebuild.Invalid, "unexpected SDK path"):
            self.prepare(self.fixture("../../../untrusted")[0])

    def test_only_workspace_sdk_patches_are_accepted(self):
        config = self.repo / ".cargo/config.toml"
        config.parent.mkdir()
        sdk = self.sdk / "nuo-tool-sdk"
        config.write_text(f'[patch.crates-io]\nnuo-tool-sdk = {{ path = "{sdk}" }}\n')
        copy = self.prepare(self.fixture()[0], "tool")
        self.assertEqual((copy / ".cargo/config.toml").read_bytes(), config.read_bytes())

    def test_rejects_local_cargo_commands(self):
        config = self.repo / ".cargo/config.toml"
        config.parent.mkdir()
        config.write_text('[build]\nrustc-wrapper = "unreviewed"\n')
        with self.assertRaisesRegex(rebuild.Invalid, "SDK path patches"):
            self.prepare(self.fixture()[0], "tool")

    def test_rejects_sdk_override_outside_workspace(self):
        config = self.repo / ".cargo/config.toml"
        config.parent.mkdir()
        config.write_text('[patch.crates-io]\nnuo-tool-sdk = { path = "/tmp/nuo-tool-sdk" }\n')
        with self.assertRaisesRegex(rebuild.Invalid, "unexpected SDK path"):
            self.prepare(self.fixture()[0], "tool")


if __name__ == "__main__":
    unittest.main()

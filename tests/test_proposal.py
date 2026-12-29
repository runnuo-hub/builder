"""Exercise publication proposals with a disposable Git repository and release channel."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import proposal
from proposal import Invalid, build, sha


AGENT = b'''schema_version = 5
id = "demo"
name = "Demo"
version = "1.0.0"
description = "Fixture"
prompt_file = "prompt.md"
workspace = "bound"

[permissions]
confined = true
'''
IDENTITY = "io.github.runnuo.Demo"
TARGET = "linux-x86_64"


class ProposalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.repo = self.base / "nuo-ext-demo"
        self.recipe = self.base / IDENTITY
        self.registry = self.base / "registry"
        self.channel = self.registry / "target/pages/stable" / TARGET
        self.package = self.base / "demo"
        self.out = self.base / "proposal"
        for folder in (self.recipe, self.repo, self.package, self.channel / "objects", self.out):
            folder.mkdir(parents=True)
        self.git("init", "--quiet", "--object-format=sha1")
        self.files = {"agent.toml": AGENT, "prompt.md": b"A demonstration"}
        self.setup_baseline()
        self.files["agent.toml"] = AGENT.replace(b"1.0.0", b"1.1.0")
        self.files["prompt.md"] = b"Updated advice"
        self.revision = self.commit()
        self.server = self.base / "nuo-server"
        self.server.write_text(f"""#!{sys.executable}
import hashlib, json, sys
from pathlib import Path
assert sys.argv[1:3] == ['plugin', 'check']
path = Path(sys.argv[3])
data = b''.join(f.read_bytes() for f in sorted(path.iterdir()))
print(json.dumps(dict(id='demo', kind='role', dependencies={{}}, digest=hashlib.sha256(data).hexdigest())))
""")
        self.server.chmod(0o700)

    def test_skill_archive_rejects_unlisted_local_files(self):
        skill = self.base / "guide"
        skill.mkdir()
        (skill / "SKILL.md").write_text(
            "---\nname: guide\ndescription: A guide\nversion: '1.0.0'\n---\nRead it.")
        (skill / ".local").write_text("private")
        with self.assertRaises(Invalid):
            proposal.archive(skill, self.base / "guide.tar.gz")
        self.assertFalse((self.base / "guide.tar.gz").exists())

    def git(self, *args, data=b""):
        return subprocess.check_output(
            ["git", "-C", self.repo, *args], input=data,
            env={"HOME": str(self.base), "GIT_CONFIG_NOSYSTEM": "1", "PATH": os.environ["PATH"]},
        ).decode().strip()

    def commit(self, link=False):
        entries = []
        for name, data in self.files.items():
            (self.package / name).write_bytes(data)
            oid = self.git("hash-object", "-w", "--stdin", data=data)
            mode = "120000" if link and name == "agent.toml" else "100644"
            entries.append(f"{mode} blob {oid}\t{name}\n")
        tree = self.git("mktree", data="".join(entries).encode())
        identity = "Fixture <test@example.invalid> 1700000000 +0000"
        obj = f"tree {tree}\nauthor {identity}\ncommitter {identity}\n\nTest\n"
        return self.git("hash-object", "-w", "-t", "commit", "--stdin", data=obj.encode())

    def setup_baseline(self):
        files = {name: sha(data) for name, data in self.files.items()}
        for data in self.files.values():
            (self.channel / "objects" / sha(data)).write_bytes(data)
        package = dict(id="demo", kind="agent", target="any", publisher="Runnuo", version="1.0.0",
                       source=self.repo.name, commit=self.commit(), digest="a" * 64, files=files)
        registry = dict(schema=2, target=TARGET, package=[package])
        (self.registry / "registry.toml").write_text(build.render_registry(registry))
        entry = dict(id="demo", kind="agent", target="any", publisher="Runnuo", version="1.0.0",
                     provides={"agents": ["demo"]}, exports=[],
                     name="Demo", description="Fixture", endpoint="", static_key=False,
                     permissions=["Workspace confined"], dependencies=[], digest=package["digest"],
                     files=[dict(path=k, sha256=pin, size=len(self.files[k])) for k, pin in files.items()])
        catalog = dict(schema=3, target=TARGET, entries=[entry], version=2, expires=1800000000)
        (self.channel / "catalog.json").write_text(json.dumps(catalog))
        canonical = json.dumps([entry], sort_keys=True, separators=(",", ":")).encode()
        (self.registry / "entries.sha256").write_text(sha(canonical))
        (self.recipe / "package.toml").write_text(f'''schema = 1
id = "{IDENTITY}"
runtime_id = "demo"
kind = "agent"
version = "1.0.0"
target = "any"
digest = "{package['digest']}"
[files]
"agent.toml" = "{files['agent.toml']}"
"prompt.md" = "{files['prompt.md']}"
''')
        (self.recipe / "metainfo.toml").write_text(f'''schema = 1
id = "{IDENTITY}"
name = "Demo"
summary = "Fixture"
developer = "io.github.runnuo"
''')
        recipe = {p.name: sha(p.read_bytes()) for p in self.recipe.iterdir()}
        website = {path: "f" * 64 for path in proposal.distributions.ASSETS}
        pins = ["schema = 1"]
        for section, assets in (("website", website), ("packages.demo", recipe)):
            pins.extend([f"[{section}]", 'revision = "' + "b" * 40 + '"'])
            if assets == recipe:
                pins.append(f'id = "{IDENTITY}"')
            pins.append("files = { " + ", ".join(f'"{p}" = "{h}"' for p, h in assets.items()) + " }")
        (self.registry / "distributions.toml").write_text("\n".join(pins))

    def prepare(self):
        return proposal.prepare(self.package, self.repo, self.revision, self.server,
                                self.registry, self.out)

    def test_proposes_only_hashes_and_version_with_reproducible_private_tar(self):
        (self.repo / "agent.toml").write_text("uncommitted changes")
        (self.repo / "secret.txt").write_text("never export")
        report = self.prepare()
        self.assertEqual(report, dict(id=IDENTITY, runtime_id="demo", version="1.1.0",
                                      digest=sha(b"".join(self.files.values()))))
        self.assertEqual({p.name for p in self.out.iterdir()}, {"package.toml", "artifact.tar.gz"})
        old = tomllib.loads((self.recipe / "package.toml").read_text())
        new = tomllib.loads((self.out / "package.toml").read_text())
        self.assertEqual(new, dict(old, version="1.1.0", digest=report["digest"],
                                   files={k: sha(v) for k, v in self.files.items()}))
        asset = self.out / "artifact.tar.gz"
        self.assertEqual(asset.read_bytes()[3:8], bytes(5))
        with tarfile.open(asset) as tar:
            self.assertEqual(tar.getnames(), ["demo/agent.toml", "demo/prompt.md"])
            for item in tar:
                self.assertTrue(item.isfile())
                self.assertEqual((item.uid, item.gid, item.mtime, item.uname, item.gname, item.mode),
                                 (0, 0, 0, "", "", 0o644))
                self.assertEqual(tar.extractfile(item).read(), self.files[Path(item.name).name])
        os.utime(self.package / "agent.toml", (1, 1))
        again = self.base / "repeat.tar.gz"
        proposal.archive(self.package, again)
        self.assertEqual(asset.read_bytes(), again.read_bytes())
        with self.assertRaises(FileExistsError):
            proposal.archive(self.package, again)
        with self.assertRaises(Invalid):
            self.prepare()

    @unittest.skipUnless(build.DEFAULT_SERVER.is_file(), "requires a matching local host")
    def test_real_server_round_trip(self):
        self.server = build.DEFAULT_SERVER
        report = self.prepare()
        unpacked = self.base / "unpacked"
        with tarfile.open(self.out / "artifact.tar.gz") as tar:
            tar.extractall(unpacked, filter="data")
        receipt = build.server_receipt(self.server, self.base, "check", unpacked / "demo")
        self.assertEqual(receipt["digest"], report["digest"])

    def test_version_and_settings_require_review(self):
        for version in (b"1.0.0", b"0.9.9", b"1.1.0-rc", b"2", b"1.01.0"):
            with self.subTest(version=version), self.assertRaises(Invalid):
                self.files["agent.toml"] = AGENT.replace(b"1.0.0", version)
                self.revision = self.commit()
                self.prepare()
        for old, new in ((b"Demo", b"Other"), (b"Fixture", b"New description"),
                         (b"true", b"false"), (b"bound", b"any")):
            with self.subTest(setting=old), self.assertRaisesRegex(Invalid, "manual review"):
                self.files["agent.toml"] = AGENT.replace(b"1.0.0", b"2.0.0").replace(old, new)
                self.revision = self.commit()
                self.prepare()
        self.assertFalse(any(self.out.iterdir()))

    def test_commit_must_match_each_file_and_forbids_symlinks(self):
        for name in self.files:
            with self.subTest(name=name), self.assertRaisesRegex(Invalid, "source commit"):
                path = self.package / name
                path.write_bytes(self.files[name] + b"\n")
                self.prepare()
            path.write_bytes(self.files[name])
        self.revision = self.commit(link=True)
        with self.assertRaisesRegex(Invalid, "links"):
            self.prepare()
        self.revision = "HEAD"
        with self.assertRaisesRegex(Invalid, "commit"):
            self.prepare()

    def test_drift_in_baseline_fails_before_output(self):
        for path in (self.registry / "entries.sha256", self.recipe / "metainfo.toml",
                     self.recipe / "package.toml", self.channel / "objects" / sha(AGENT)):
            with self.subTest(file=path.name), self.assertRaises(Invalid):
                data = path.read_bytes()
                path.write_bytes(data + b"#")
                self.prepare()
            path.write_bytes(data)
        self.assertFalse(any(self.out.iterdir()))

    def test_sensitive_and_unexpected_assets_are_never_packed(self):
        extra = self.package / ".env"
        extra.write_text("unexpected")
        for check in (self.prepare, lambda: proposal.archive(self.package, self.out / "test.tar.gz")):
            with self.assertRaises(Invalid):
                check()
        extra.unlink()
        link = self.package / "prompt.md"
        link.unlink()
        link.symlink_to(self.package / "agent.toml")
        with self.assertRaises(Invalid):
            self.prepare()
        link.unlink()
        self.files["prompt.md"] += b"user_" + b"x" * 64
        self.revision = self.commit()
        with self.assertRaisesRegex(Invalid, "Private build data"):
            self.prepare()
        with self.assertRaises(Invalid):
            proposal.archive(self.package, self.out / "unsafe.tar.gz")
        self.assertFalse(any(self.out.iterdir()))

    def test_personal_contact_details_do_not_reach_release_assets_or_errors(self):
        self.files["prompt.md"] = b"Contact author@example.invalid"
        self.revision = self.commit()
        with self.assertRaisesRegex(Invalid, "Personal addresses") as caught:
            self.prepare()
        self.assertNotIn("author@example.invalid", str(caught.exception))
        self.assertFalse(any(self.out.iterdir()))

    def test_archive_preserves_native_entrypoint_without_host_modes(self):
        (self.package / "agent.toml").unlink()
        (self.package / "prompt.md").unlink()
        (self.package / "tool.toml").write_text(
            'id = "demo"\nruntime = "stdio"\ncommand = ["bin/nuo-tool-demo"]\n')
        (self.package / "bin").mkdir()
        native = self.package / "bin/nuo-tool-demo"
        native.write_bytes(b"\x7fELF\x02\x01" + bytes(12) + b"\x3e\x00")
        native.chmod(0o600)
        asset = self.out / "artifact.tar.gz"
        proposal.archive(self.package, asset)
        with tarfile.open(asset) as tar:
            self.assertEqual(tar.getnames(), ["demo/bin/nuo-tool-demo", "demo/tool.toml"])
            self.assertEqual(tar.getmember("demo/bin/nuo-tool-demo").mode, 0o755)

    def test_host_rejection_and_changed_dependencies_stop_publication(self):
        script = self.server.read_text()
        self.server.write_text(script.replace("dependencies={}", "dependencies={'tools': ['shell']}"))
        with self.assertRaisesRegex(Invalid, "dependencies"):
            self.prepare()
        self.server.write_text(f"#!{sys.executable}\nraise SystemExit('untrusted text')")
        with self.assertRaisesRegex(Invalid, "Server rejected") as caught:
            self.prepare()
        self.assertNotIn("untrusted text", str(caught.exception))
        self.assertFalse(any(self.out.iterdir()))


if __name__ == "__main__":
    unittest.main()

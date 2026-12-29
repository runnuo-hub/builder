"""Exercise GitHub publication with no credentials or external writes."""
import base64
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import publish


class PublicationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        self.recipe = b'schema = 1\nversion = "1.2.3"\n'
        (self.out / "package.toml").write_bytes(self.recipe)
        self.asset = b"PRIVATE_PACKAGE_CONTENT"
        (self.out / publish.ASSET).write_bytes(self.asset)
        self.identity = "io.github.runnuo.Test"
        self.version = "1.2.3"
        self.commit = "d" * 40
        self.base = "e" * 40
        self.info = dict(runtime_id="test", id=self.identity, version=self.version, digest="a"*64)
        self.pins = dict(revision=self.base, id=self.identity)
        source = "runnuo/nuo-ext-test"
        target = "runnuo-hub/" + self.identity

        def repo(name, vis, sha):
            return dict(nameWithOwner=name, visibility=vis, isFork=False, isArchived=False,
                        viewerPermission="WRITE", defaultBranchRef=dict(name="main", target=dict(oid=sha)))

        self.private = dict(repo(source, "PRIVATE", self.commit), tag=None, release=None)
        self.public = dict(repo(target, "PUBLIC", self.base), branch=None, pullRequests=dict(nodes=[]))
        self.created_pr = dict(
            html_url="public.example/1", state="open",
            head=dict(ref="release-v1.2.3", sha="head", repo=dict(full_name=target)),
            base=dict(ref="main", sha=self.base, repo=dict(full_name=target)),
        )
        self.actions = []
        self.writes = []
        self.fail_pr = False
        self.hash = hashlib.sha256(self.asset).hexdigest()
        fake = patch.object(publish, "gh", self.gh)
        fake.start()
        self.addCleanup(fake.stop)

    def gh(self, *args, payload=None):
        if args[:2] == ("api", "graphql"):
            self.assertEqual(payload["variables"]["recipe"], self.identity)
            return json.dumps(dict(data=dict(source=self.private, recipe=self.public)))
        if args[:2] == ("release", "create"):
            self.actions.append("private")
            self.assertEqual(args[2], "v1.2.3")
            self.assertEqual(args[args.index("-R")+1], self.private["nameWithOwner"])
            self.assertEqual(args[args.index("--target")+1], self.commit)
            self.private.update(tag=dict(target=dict(oid=self.commit)), release=dict(
                isDraft=False, isPrerelease=False, url="private.example"))
            return ""
        self.assertEqual(args[0], "api")
        path = args[1]
        if path.startswith("repos/runnuo/"):
            self.assertIsNone(payload)
            self.assertTrue(path.endswith("/releases/tags/v1.2.3"))
            return json.dumps(dict(assets=[dict(name=publish.ASSET, size=len(self.asset),
                                                digest="sha256:"+self.hash)]))
        self.assertTrue(path.startswith("repos/runnuo-hub/" + self.identity + "/"))
        if payload is not None:
            self.writes.append(payload)
        return json.dumps(self.public_api(path, payload))

    def public_api(self, path, data):
        if path.endswith("/git/commits/" + self.base):
            return dict(tree=dict(sha="current"))
        if path.endswith("/git/trees"):
            self.actions.append("tree")
            self.assertEqual(data["base_tree"], "current")
            self.assertEqual(data["tree"], [dict(path="package.toml", mode="100644", type="blob",
                                                 content=self.recipe.decode())])
            return dict(sha="updated")
        if path.endswith("/git/commits"):
            self.assertEqual(data["parents"], [self.base])
            return dict(sha="head")
        if path.endswith("/git/refs"):
            self.assertEqual(data, dict(ref="refs/heads/release-v1.2.3", sha="head"))
            self.public["branch"] = dict(target=dict(oid="head"))
            return {}
        if path.endswith("/pulls"):
            if self.fail_pr:
                raise publish.Invalid("network interrupted")
            self.actions.append("pr")
            self.assertEqual(data["head"], "release-v1.2.3")
            self.assertEqual(data["base"], "main")
            self.public["pullRequests"]["nodes"] = [
                dict(url="public.example/1", state="OPEN", headRefOid="head",
                     baseRefOid=self.base, isCrossRepository=False)]
            return self.created_pr
        if path.endswith("/commits/head"):
            return dict(parents=[dict(sha=self.base)], files=[dict(filename="package.toml", status="modified")])
        if path.endswith("/contents/package.toml?ref=head"):
            return dict(content=base64.b64encode(self.recipe).decode())
        self.fail("Unexpected API call")

    def run_release(self, apply=True, seed=False):
        publish.publish(self.info, self.commit, self.pins, self.out, seed, apply)

    def test_seed_all_only_releases_dedicated_sources(self):
        packages = [dict(id="test", source="nuo-ext-test"),
                    dict(id="scout", source="nuo-ext-scout", subdir="agents/scout"),
                    dict(id="scout-suite", source="nuo-ext-scout"),
                    dict(id="quick", source="nuo-ext-quick", subdir="workflows/quick"),
                    dict(id="docs", source="nuo-lib", subdir="examples/skills/docs"),
                    dict(id="suite", source="nuo-ext-suite"),
                    dict(id="other", source="nuo-ext-suite", subdir="agents/other")]
        with patch("builtins.print") as output:
            self.assertEqual(publish.release_sources(packages, None), {"test": packages[0]})
        self.assertEqual(output.call_count, len(packages) - 1)
        for package in packages[1:]:
            with self.subTest(package=package), self.assertRaisesRegex(publish.Invalid, "per-package"):
                publish.release_sources(packages, package["id"])
        self.assertEqual(publish.release_sources(packages, "test"), {"test": packages[0]})
        self.assertEqual(self.actions, [])

    def test_preview_read_only_then_retry_without_duplicate(self):
        with patch.dict(self.public, viewerPermission="READ"), patch.dict(self.private, viewerPermission="READ"):
            self.run_release(apply=False)
        self.assertEqual(self.actions, [])
        self.run_release()
        self.private["viewerPermission"] = "READ"
        self.public["viewerPermission"] = "READ"
        self.run_release()
        self.assertEqual(self.actions, ["private", "tree", "pr"])
        for secret in [self.commit, "PRIVATE_PACKAGE_CONTENT", "private.example", "nuo-ext-test"]:
            self.assertNotIn(secret, json.dumps(self.writes))

    def test_resume_pr_after_partial_publication(self):
        self.fail_pr = True
        with self.assertRaisesRegex(publish.Invalid, "network interrupted"):
            self.run_release()
        self.fail_pr = False
        self.private["viewerPermission"] = "READ"
        self.run_release()
        self.assertEqual(self.actions, ["private", "tree", "pr"])
        self.public["pullRequests"]["nodes"][0]["state"] = "CLOSED"
        with self.assertRaises(publish.Invalid):
            self.run_release()

    def test_seed_no_public_writes_and_mismatched_replay(self):
        self.public["viewerPermission"] = "READ"
        self.run_release(seed=True)
        self.private["viewerPermission"] = "READ"
        self.run_release(seed=True)
        self.assertEqual(self.actions, ["private"])
        self.assertEqual(self.writes, [])
        self.hash = "f"*64
        with self.assertRaisesRegex(publish.Invalid, "content mismatch"):
            self.run_release(seed=True)

    def test_created_pr_must_match_the_reviewed_repository_and_refs(self):
        self.run_release(seed=True)
        for side in ("head", "base"):
            for edits in ({"sha": "0" * 40}, {"ref": "other"}, {"repo": {"full_name": "other/repo"}}):
                for reuse in (True, False):
                    self.public["branch"] = dict(target=dict(oid="head")) if reuse else None
                    self.public["pullRequests"]["nodes"] = []
                    with self.subTest(side=side, edits=edits, reuse=reuse), \
                            patch.dict(self.created_pr[side], edits), \
                            self.assertRaisesRegex(publish.Invalid, "Created pull request differs"):
                        self.run_release()

    def test_existing_pr_with_wrong_base_is_not_reused(self):
        self.run_release()
        self.public["pullRequests"]["nodes"][0]["baseRefOid"] = "0" * 40
        with self.assertRaisesRegex(publish.Invalid, "closed or changed"):
            self.run_release()
        self.assertEqual(self.actions, ["private", "tree", "pr"])

    def test_lost_recipe_access_after_private_release_stops_before_public_writes(self):
        def revoke(*args, **kwargs):
            data = self.gh(*args, **kwargs)
            if args[:2] == ("release", "create"):
                self.public["viewerPermission"] = "READ"
            return data

        with patch.object(publish, "gh", revoke), self.assertRaisesRegex(publish.Invalid, "Write access"):
            self.run_release()
        self.assertEqual(self.actions, ["private"])
        self.assertEqual(self.writes, [])

    def test_never_publish_over_a_conflict(self):
        self.private["tag"] = dict(target=dict(oid="0"*40))
        with self.assertRaisesRegex(publish.Invalid, "Tag already"):
            self.run_release()
        self.private["tag"] = None
        self.public["defaultBranchRef"]["target"]["oid"] = "0"*40
        with self.assertRaisesRegex(publish.Invalid, "has changed"):
            self.run_release()
        self.assertEqual(self.actions, [])

    def test_wrong_repository_or_permissions_stop_before_writes(self):
        for record, edits in [
            (self.private, {"visibility": "PUBLIC"}),
            (self.private, {"nameWithOwner": "another/test"}),
            (self.private, {"viewerPermission": "READ"}),
            (self.public, {"viewerPermission": "READ"}),
            (self.public, {"viewerPermission": "TRIAGE"}),
            (self.public, {"isFork": True}), (self.public, {"isArchived": True}),
        ]:
            with self.subTest(edits=edits), patch.dict(record, edits), self.assertRaises(publish.Invalid):
                self.run_release()
        self.assertEqual(self.actions, [])

#!/usr/bin/env python3
"""Publish one private release and propose the public recipe update for human review."""
import argparse
import base64
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
REGISTRY = ROOT.parent / "registry"
sys.path[:0] = [str(ROOT), str(REGISTRY)]
import release
from build import DEFAULT_SERVER, DEFAULT_SOURCES
from distributions import pins, check_inputs
from review import ID, Invalid, read_registry, regular, require

ASSET = "artifact.tar.gz"
WRITE_ROLES = {"WRITE", "MAINTAIN", "ADMIN"}
READ_ROLES = WRITE_ROLES | {"READ", "TRIAGE"}
QUERY = """
query($source:String!, $recipe:String!, $tag:String!, $tagRef:String!, $branch:String!, $branchRef:String!) {
  source:repository(owner:"runnuo", name:$source) {
    nameWithOwner visibility isFork isArchived viewerPermission
    defaultBranchRef {name target {oid}}
    tag:ref(qualifiedName:$tagRef){ target {oid ... on Tag {target {oid}}} }
    release(tagName:$tag){isDraft isPrerelease url}
  }
  recipe:repository(owner:"runnuo-hub", name:$recipe) {
    nameWithOwner visibility isFork isArchived viewerPermission
    defaultBranchRef {name target {oid}}
    branch:ref(qualifiedName:$branchRef){target {oid}}
    pullRequests(first:10,headRefName:$branch,baseRefName:"main",orderBy:{field:CREATED_AT,direction:DESC}){
      nodes{url state isCrossRepository headRefOid baseRefOid}
    }
  }
}
"""


def gh(*args, payload=None):
    # Never use a remote or repository selector supplied by the package.
    env = dict(os.environ, GH_HOST="github.com", GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
    cmd = ["gh", *args]
    if payload is not None:
        cmd += ["--input", "-"]
    result = subprocess.run(cmd, cwd=ROOT, input=json.dumps(payload) if payload is not None else "",
                            capture_output=True, text=True, env=env, timeout=180)
    if result.returncode:
        raise Invalid(f"GitHub {args[0]} failed. Check authentication, permissions and network, then retry.")
    return result.stdout


def api(endpoint, payload=None):
    return json.loads(gh("api", endpoint, payload=payload))


def source_commit(repo):
    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True, timeout=30).strip()
    require(git("branch", "--show-current") == "main", "Use the source main branch")
    require(not git("status", "--porcelain", "--", ".", ":(exclude)README.md",
                    ":(exclude)README.zh.md"), "Commit code changes before publishing")
    return git("rev-parse", "HEAD")


def state(source, recipe, tag, branch):
    variables = dict(source=source, recipe=recipe, tag=tag, branch=branch,
                     tagRef="refs/tags/" + tag, branchRef="refs/heads/" + branch)
    reply = api("graphql", dict(query=QUERY, variables=variables))
    require(not reply.get("errors"), "Could not verify GitHub repositories")
    private, public = reply["data"]["source"], reply["data"]["recipe"]
    for item, name, visibility in [(private, "runnuo/" + source, "PRIVATE"),
                                   (public, "runnuo-hub/" + recipe, "PUBLIC")]:
        require(item and item["nameWithOwner"] == name and item["visibility"] == visibility
                and not item["isFork"] and not item["isArchived"]
                and item["viewerPermission"] in READ_ROLES
                and item["defaultBranchRef"]["name"] == "main",
                f"Unexpected repository identity, visibility or permissions for {name}")
    return private, public


def require_write(repo):
    require(repo["viewerPermission"] in WRITE_ROLES,
            f"Write access required for {repo['nameWithOwner']}")


def existing_release(private, tag, commit, archive):
    ref = private["tag"]
    if ref:
        target = ref["target"]
        require(target.get("target", target)["oid"] == commit, "Tag already points at another commit")
    current = private["release"]
    if not current:
        return None
    require(ref and not current["isDraft"] and not current["isPrerelease"],
            "Inspect the existing draft, pre-release or missing tag before retrying")
    url = "repos/" + private["nameWithOwner"] + "/releases/tags/" + tag
    assets = api(url)["assets"]
    require(len(assets) == 1 and assets[0]["name"] == ASSET
            and assets[0]["size"] == archive.stat().st_size,
            "Unexpected release assets. Existing releases cannot be overwritten")
    expected = hashlib.sha256(archive.read_bytes()).hexdigest()
    actual = assets[0].get("digest")
    if not actual:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ASSET
            gh("release", "download", tag, "-R", private["nameWithOwner"],
               "--pattern", ASSET, "--output", str(path))
            actual = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    require(actual == "sha256:" + expected, "Release content mismatch. Use a new version")
    return current["url"]


def check_branch(public, base, recipe):
    require(public["defaultBranchRef"]["target"]["oid"] == base,
            "Distribution main has changed. Review and synchronize the registry pins")
    prs = [p for p in public["pullRequests"]["nodes"] if not p["isCrossRepository"]]
    if not public["branch"]:
        require(not prs, "An earlier proposal for this version exists. Review it manually")
        return None
    head = public["branch"]["target"]["oid"]
    path = "repos/" + public["nameWithOwner"]
    info = api(path + "/commits/" + head)
    files = info["files"]
    require([p["sha"] for p in info["parents"]] == [base] and len(files) == 1
            and files[0]["filename"] == "package.toml" and files[0]["status"] == "modified",
            "Existing proposal branch has unrelated changes")
    content = api(path + "/contents/package.toml?ref=" + head)
    require(base64.b64decode(content["content"]) == recipe, "Existing proposal bytes differ")
    if prs:
        require(len(prs) == 1 and prs[0]["state"] == "OPEN"
                and prs[0]["headRefOid"] == head and prs[0]["baseRefOid"] == base,
                "A proposal was closed or changed. Review it manually")
        return prs[0]["url"]
    return None


def propose(public, base, branch, content, title, package_digest):
    path = "repos/" + public["nameWithOwner"]
    if public["branch"]:
        head = public["branch"]["target"]["oid"]
    else:
        tree = api(path + "/git/commits/" + base)["tree"]["sha"]
        updated = api(path + "/git/trees", dict(base_tree=tree, tree=[
            dict(path="package.toml", mode="100644", type="blob", content=content.decode("utf-8"))
        ]))
        commit = api(path + "/git/commits", dict(message=title, tree=updated["sha"], parents=[base]))
        head = commit["sha"]
        api(path + "/git/refs", dict(ref="refs/heads/" + branch, sha=head))
    body = ("Update the official distribution recipe.\n\n"
            f"Package digest `{package_digest}`\n\n"
            "Review the artifact, permissions and file hashes before approving. "
            "A separate signed registry release is required for distribution.")
    pr = api(path + "/pulls", dict(title=title, base="main", head=branch, body=body))
    # GitHub creates the PR by branch name. Both refs can move after preflight.
    for side, ref, sha in (("head", branch, head), ("base", "main", base)):
        actual = pr.get(side) or {}
        require(pr.get("state") == "open" and actual.get("ref") == ref and actual.get("sha") == sha
                and (actual.get("repo") or {}).get("full_name") == public["nameWithOwner"],
                "Created pull request differs from the reviewed proposal. Inspect it manually")
    return pr["html_url"]


def publish(info, revision, registration, output, seed, apply):
    runtime, recipe, version = info["runtime_id"], info["id"], info["version"]
    require(re.fullmatch(ID, runtime) and re.fullmatch(r"io\.github\.runnuo\.[A-Z][A-Za-z0-9]*", recipe)
            and recipe == registration["id"] and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
            and re.fullmatch("[0-9a-f]{40}", revision) and re.fullmatch("[0-9a-f]{64}", info["digest"]),
            "Unexpected official release identity")
    tag = "v" + version
    branch = "release-" + tag
    source = "nuo-ext-" + runtime
    base = registration["revision"]
    archive = output / ASSET
    package = None if seed else regular(output, "package.toml", 65536)

    def inspect_targets():
        private, public = state(source, recipe, tag, branch)
        if seed:
            require(public["defaultBranchRef"]["target"]["oid"] == base, "Unreviewed recipe revision")
            return private, public, None
        require(private["defaultBranchRef"]["target"]["oid"] == revision,
                "Push the reviewed commit to the private main branch first")
        pr = check_branch(public, base, package)
        # Check all planned public writes before creating a private release.
        if apply and not pr:
            require_write(public)
        return private, public, pr

    private, public, pr = inspect_targets()
    existing = existing_release(private, tag, revision, archive)
    title = f"Update {recipe} to {version}"
    if not apply:
        print(f"{runtime} {tag} · preview · private release {'present' if existing else 'planned'}"
              + (" · already registered" if seed else " · review PR " + (pr or "planned")))
        return
    if not existing:
        require_write(private)
        gh("release", "create", tag, str(archive), "-R", private["nameWithOwner"],
           "--target", revision, "--title", runtime + " " + tag,
           "--notes", "Reviewed Nuo package. Digest `" + info["digest"] + "`.")
        private, public, pr = inspect_targets()
        existing = existing_release(private, tag, revision, archive)
        require(existing, "Release publication has not completed. Retry the same command")
    if seed:
        print(f"{runtime} {tag} · verified private release · already registered", flush=True)
        return
    if not pr:
        pr = propose(public, base, branch, package, title, info["digest"])
    print(f"{runtime} {tag} · verified private release · {pr}", flush=True)


def release_sources(packages, selected):
    """A repository-wide version tag may only represent one dedicated package."""
    counts = Counter(p["source"] for p in packages)
    require(selected is None or any(p["id"] == selected for p in packages),
            "Unknown runtime ID")
    sources = {}
    for package in packages:
        runtime, source = package["id"], package["source"]
        if selected is not None and selected != runtime:
            continue
        if source != "nuo-ext-" + runtime or "subdir" in package or counts[source] != 1:
            require(selected is None, "Use per-package review for shared sources")
            print(f"{runtime} · skipped private release · per-package review required", flush=True)
            continue
        sources[runtime] = package
    return sources


def seed_releases(selected, apply):
    from proposal import archive
    site = REGISTRY / "target/pages"
    index = release.verify(lambda name, size: regular(site, name, size))
    check_inputs(REGISTRY, index)
    packages = release_sources(read_registry(REGISTRY / "registry.toml")["package"],
                               None if selected == "all" else selected)
    approved = pins(REGISTRY)["packages"]
    for entry in index["entries"]:
        runtime = entry["id"]
        if runtime not in packages:
            continue
        record = approved[runtime]
        pkg = packages[runtime]
        commit = pkg["commit"]
        # The pin may precede workspace-only layout changes on main.
        subprocess.run(["git", "-C", DEFAULT_SOURCES / pkg["source"], "merge-base", "--is-ancestor",
                        commit, "origin/main"], check=True, timeout=15)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            folder = output / runtime
            for f in entry["files"]:
                data = regular(site / release.CHANNEL / "objects", f["sha256"], f["size"])
                require(hashlib.sha256(data).hexdigest() == f["sha256"], "Changed package object")
                dest = folder / f["path"]
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            archive(folder, output / ASSET)
            publish(dict(id=record["id"], runtime_id=runtime, version=pkg["version"],
                         digest=pkg["digest"]), commit, record, output, True, apply)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--package", type=Path, help="Prepared directory named after the runtime ID")
    inputs.add_argument("--seed", help="Import a signed, existing release by runtime ID or all")
    parser.add_argument("--server", type=Path, default=DEFAULT_SERVER)
    parser.add_argument("--apply", action="store_true", help="Allow GitHub release and PR creation")
    args = parser.parse_args()
    if args.seed:
        seed_releases(args.seed, args.apply)
        return
    from proposal import prepare
    runtime = args.package.name
    require(re.fullmatch(ID, runtime), "Invalid package ID")
    package = release_sources(read_registry(REGISTRY / "registry.toml")["package"], runtime)[runtime]
    registration = pins(REGISTRY)["packages"][runtime]
    source = DEFAULT_SOURCES / package["source"]
    commit = source_commit(source)
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp)
        info = prepare(args.package, source, commit, args.server.resolve(), REGISTRY, output)
        require(info["runtime_id"] == runtime, "Source and package disagree")
        publish(info, commit, registration, output, False, args.apply)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        sys.exit(f"Publication stopped. {error}")

#!/usr/bin/env python3
"""Rebuild the reviewed native tools and workflow modules in a trusted local workspace.

This invokes Cargo on the maintainer's prepared extension sources. No registry
signing credentials are needed. Providers and standalone agents must have their
reviewed dist/ assets available before this command runs.
"""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from build import (
    DEFAULT_REGISTRY, DEFAULT_SERVER, DEFAULT_SOURCES, PACKAGE_LIMIT, Invalid, directory,
    git_read, git_source, read_registry, regular, require, sha, source_package, source_path, stage, verify_dependencies,
)

WASM = "wasm32-unknown-unknown"
# The pinned web sources predate the prepared SDK's SemVer and SPDX dependencies.
# Allow only this exact offline lock transition, and only in the disposable copy.
WEB_LOCK = "92fe66c7e70421fc4dd9523761372bf6c0c84026424d75e8ba9c644cabe9f680"
WEB_SDK_LOCK = "6275b61d4d3cbd8f0fee4141ef363ef33e3369a7ecb5971854efdf522274ed58"


def pinned_source(repo, revision, work):
    """Copy only the reviewed tree. Skip checkout filters and archive substitutions."""
    require(git_read(repo, work, "cat-file", "-t", revision) == b"commit\n",
            f"{repo.name}: expected a pinned commit")
    tree = git_read(repo, work, "ls-tree", "-rzl", "--full-tree", revision)
    root = work / repo.name
    root.mkdir()
    remaining = PACKAGE_LIMIT
    for record in tree.rstrip(b"\0").split(b"\0"):
        info, name = record.split(b"\t", 1)
        mode, kind, oid, size = info.split()
        require(mode in (b"100644", b"100755") and kind == b"blob",
                f"{repo.name}: unsupported source link or submodule")
        relative = name.decode("utf-8")
        path = Path(relative)
        require(not path.is_absolute() and not {"..", ".git"}.intersection(path.parts)
                and str(path) == relative and "\\" not in relative,
                f"{repo.name}: invalid source path")
        remaining -= int(size)
        require(remaining >= 0, f"{repo.name}: oversized source tree")
        data = git_read(repo, work, "cat-file", "blob", oid.decode("ascii"))
        require(len(data) == int(size), f"{repo.name}: source size changed")
        dest = root / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("xb") as f:
            f.write(data)
        if mode == b"100755":
            dest.chmod(0o755)
    return root


def prepare_source(repo, item, work):
    workspace = repo.parent
    source = pinned_source(repo, item["commit"], work)
    if item["kind"] == "tool":
        # Local Cargo overrides are generated separately from extension sources.
        # Only permit direct SDK path patches, never arbitrary Cargo configuration.
        config = regular(repo, ".cargo/config.toml", 256 * 1024)
        settings = tomllib.loads(config.decode())
        patch = settings.get("patch")
        patches = patch.get("crates-io") if isinstance(patch, dict) else None
        require(isinstance(patches, dict) and patches and settings == {"patch": {"crates-io": patches}},
                f"{repo.name}: expected SDK path patches")
        for crate, spec in patches.items():
            require(isinstance(spec, dict) and set(spec) == {"path"}
                    and isinstance(spec["path"], str) and re.fullmatch("nuo-[a-z0-9-]+", crate),
                    f"{repo.name}: invalid SDK override")
            sdk = Path(spec["path"])
            require(sdk.is_relative_to(workspace)
                    and re.fullmatch(r"(?:nuo-lib|target/extension-sdk/[a-f0-9]{40})/crates/" + crate,
                                     str(sdk.relative_to(workspace)))
                    and sdk == directory(sdk).resolve(),
                    f"{repo.name}: unexpected SDK path")
        (source / ".cargo").mkdir()
        (source / ".cargo/config.toml").write_bytes(config)
    else:
        # Cargo includes the SDK's logical path in crate metadata. A link under
        # a random temporary directory can change the generated WASM bytes.
        raw = regular(source, "Cargo.toml", 256 * 1024).decode()
        manifest = tomllib.loads(raw)
        sdk = manifest["dependencies"]["nuo-app-sdk"]["path"]
        if sdk == "../../nuo-lib/crates/nuo-app-sdk":
            legacy = work / "extensions" / repo.name
            legacy.parent.mkdir(exist_ok=True)
            source = source.rename(legacy)
        else:
            require(sdk == "../nuo-lib/crates/nuo-app-sdk", f"{repo.name}: unexpected SDK path")
        app = directory(workspace / "nuo-lib/crates/nuo-app-sdk")
        require(app.resolve() == app and raw.count(json.dumps(sdk)) == 1,
                f"{repo.name}: ambiguous SDK relocation")
        relocated = raw.replace(json.dumps(sdk), json.dumps(str(app), ensure_ascii=False))
        manifest["dependencies"]["nuo-app-sdk"]["path"] = str(app)
        require(tomllib.loads(relocated) == manifest, f"{repo.name}: unexpected manifest change")
        (source / "Cargo.toml").write_text(relocated, encoding="utf-8")
    return source


def prepare_web_lock(copy, env):
    lock = copy / "Cargo.lock"
    require(sha(lock.read_bytes()) == WEB_LOCK, "Unexpected web source lock")
    subprocess.run(["cargo", "metadata", "--offline", "--format-version", "1"], cwd=copy,
                   env=env, check=True, stdout=subprocess.DEVNULL)
    require(sha(lock.read_bytes()) == WEB_SDK_LOCK, "Review the changed web dependency lock")


def remap_flags(workspace):
    projects = workspace.parent
    require(projects != Path(projects.anchor), "Provide the prepared project workspace")
    # Keep the SDK's original logical path when source checkouts move one level down.
    if workspace.parts[-2:] == ("runnuo", "workspace"):
        prefix, destination = workspace, "/build/projects/runnuo"
    else:
        prefix, destination = projects, "/build/projects"
    flags = (f"--remap-path-prefix={Path.home()}=/build/home "
             f"--remap-path-prefix={prefix}={destination}")
    if not ROOT.is_relative_to(prefix):
        flags += f" --remap-path-prefix={ROOT}=/build/projects/runnuo-hub/builder"
    return flags


def compile_package(item, repo, work, jobs):
    name = item["id"]
    wasm = item["kind"] in {"workflow", "extension"}
    cache = ROOT / "target" / ("workflows" if wasm else "tools-web" if name == "web" else "tools")
    flags = remap_flags(repo.parent)
    sources = work / name
    sources.mkdir()
    env = dict(os.environ, RUSTFLAGS=flags, CARGO_TARGET_DIR=str(cache), GIT_NO_LAZY_FETCH="1")
    env.pop("CARGO_ENCODED_RUSTFLAGS", None)
    repo = prepare_source(repo, item, sources)
    if name == "web":
        prepare_web_lock(repo, env)
    command = ["cargo", "build", "--release", "--locked", "--offline", "-j", str(jobs)]
    if wasm:
        command.extend(["--target", WASM])
    subprocess.run(command, cwd=repo, env=env, check=True)
    artifact = f"{WASM}/release/nuo_app_{item['source'].removeprefix('nuo-ext-').replace('-', '_')}.wasm" if wasm else f"release/nuo-tool-{name}"
    return regular(directory(cache), artifact, PACKAGE_LIMIT)


def reusable_code(package, previous, artifacts):
    """Carry unchanged binaries forward only across identical reviewed source and file pins."""
    old = previous.get(package["id"])
    if not old or any(old.get(key) != package.get(key) for key in
                      ("kind", "source", "subdir", "commit", "version", "files", "digest")):
        return None
    paths = [path for path in old["files"] if path.startswith("bin/") or path == "app.wasm"]
    if len(paths) != 1:
        return None
    path = paths[0]
    code = regular(artifacts / old["id"], path, PACKAGE_LIMIT)
    require(sha(code) == old["files"][path], "Previous approved binary changed")
    return code


def rebuild(extensions, out, jobs, server, registry=DEFAULT_REGISTRY, reuse=None):
    require(1 <= jobs <= 256, "Invalid parallel job count")
    require(not out.is_symlink() and (not out.exists() or (out.is_dir() and not any(out.iterdir()))),
            "Use a new or empty output directory")
    sources = directory(extensions).resolve()
    packages = read_registry(registry)["package"]
    previous = {}
    if reuse is not None:
        require(registry.resolve() != DEFAULT_REGISTRY.resolve(),
                "Provide the candidate registration separately from the approved one")
        directory(reuse)
        previous = {p["id"]: p for p in read_registry(DEFAULT_REGISTRY)["package"]}
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ROOT / "target") as temp, \
            tempfile.TemporaryDirectory(dir=out.parent) as stage_dir:
        work = Path(temp)
        tree = Path(stage_dir) / "artifacts"
        entries = []
        for item in packages:
            name = item["id"]
            repo = directory(sources / item["source"])
            dest = tree / name
            rebuild_code = any(p.startswith("bin/") or p.endswith("app.wasm") for p in item["files"])
            if rebuild_code:
                binary = reusable_code(item, previous, reuse)
                if binary is None:
                    binary = compile_package(item, repo, work, jobs)
            else:
                prepared = source_package(item, sources, work)
            if rebuild_code and item["kind"] in {"extension", "workflow"}:
                source_package(item, sources, work)
            for path in item["files"]:
                if not rebuild_code:
                    data = regular(prepared, path, PACKAGE_LIMIT)
                elif path.startswith("bin/") or path.endswith("app.wasm"):
                    data = binary
                else:
                    data = git_source(repo, item["commit"], source_path(item, path), work)
                file = dest / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(data)
                if path.startswith("bin/"):
                    file.chmod(0o755)
            # A changed executable needs explicit digest review before it may be published.
            entries.append(stage(item, dest, work, None, server, propose=True))
        verify_dependencies(entries, server, work)
        os.replace(tree, out)
    print(f"Prepared {len(entries)} packages. Verify against the reviewed pins with build.py.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reuse-approved", type=Path, metavar="DIR",
                        help="Reuse unchanged pinned binaries from the active approved artifact tree")
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--extensions", type=Path, default=DEFAULT_SOURCES)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=7)
    parser.add_argument("--server", type=Path, default=DEFAULT_SERVER)
    args = parser.parse_args()
    (ROOT / "target").mkdir(exist_ok=True)
    rebuild(args.extensions, args.out, args.jobs, args.server.resolve(strict=True), args.registry, args.reuse_approved)


if __name__ == "__main__":
    try:
        main()
    except Invalid as exc:
        sys.exit(str(exc))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        sys.exit(f"Rebuild failed ({type(exc).__name__}). Check the offline workspace and toolchain.")

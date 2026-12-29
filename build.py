#!/usr/bin/env python3
"""Assemble an unsigned, reviewed Nuo catalog from prebuilt extension artifacts."""

import argparse
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
REGISTRY = ROOT.parent / "registry"
DEFAULT_REGISTRY = REGISTRY / "registry.toml"
REGISTRY_TARGET = REGISTRY / "target"
DEFAULT_ARTIFACTS = REGISTRY_TARGET / "clean"

# Use the exact same registration and asset checks as the release verifier.
if not (REGISTRY / "review.py").is_file():
    raise ImportError("Check out the trusted Nuo registry at ../registry before running the builder.")
sys.path.insert(0, str(REGISTRY))
try:
    import catalog
    from artwork import validate_png
    from review import (
        ID, INDEX_LIMIT, MANIFEST, PACKAGE_LIMIT, Invalid, directory, inspect_file,
        read_registry, regular, render_registry, require, sha, validate, validate_paths,
    )
finally:
    sys.path.pop(0)


def workspace_defaults(org):
    """Select one layout for both sources and verifier, without searching main/."""
    workspace = org / "workspace"
    if workspace.exists() or workspace.is_symlink():
        return directory(workspace), workspace / "nuo-server-local/target/debug/nuo-server"
    return org, org / "nuo-server/target/debug/nuo-server"


DEFAULT_SOURCES, DEFAULT_SERVER = workspace_defaults(ROOT.parents[1] / "runnuo")


def rebuildable(kind, path):
    """Only executable entry points are produced by the local Cargo rebuild."""
    return ((kind == "tool" and path.startswith("bin/"))
            or (kind == "workflow" and path == "app.wasm")
            or (kind == "extension" and path.endswith("/app.wasm")))


def source_asset(kind, path):
    return not (rebuildable(kind, path) or (kind == "provider" and path == "plugin.wasm"))


def expected_files(kind, spec, root):
    files = {MANIFEST[kind]}
    if spec.get("icon"):
        require(spec["icon"] == "icon.png", "Expected the native icon.png")
        files.add("icon.png")
    if kind == "skill":
        # The prevalidated file list is the resource declaration for a Skill.
        files.update(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
    if kind == "provider" and "wasm" in spec:
        require(spec["wasm"]["module"] == "plugin.wasm", "Invalid provider module")
        files.add("plugin.wasm")
    elif kind in {"agent", "role"} and "prompt_file" in spec:
        require(spec["prompt_file"] == "prompt.md", "Invalid agent prompt")
        files.add("prompt.md")
    elif kind == "tool":
        binary = "bin/nuo-tool-" + spec["id"]
        require(spec["runtime"] == "stdio" and spec["command"] == [binary],
                "Unsupported native tool")
        files.add(binary)
    elif kind == "workflow":
        if "strategy" not in spec["orchestration"]:
            files.add("app.wasm")
        if spec.get("preset"):
            files.add("example.toml")
    elif kind == "extension":
        provides = spec["provides"]
        require(set(provides) <= {"agents", "workflows"}, "Unsupported extension capability")
        for group, members in provides.items():
            for member in members:
                require(re.fullmatch(ID, member), "Invalid extension member")
                child = root / group / member
                child_kind = "workflow" if group == "workflows" else "role"
                manifest = tomllib.loads((child / MANIFEST[child_kind]).read_text(encoding="utf-8"))
                require(manifest["id"] == member, "Inconsistent member ID")
                files.update(f"{group}/{member}/{f}" for f in expected_files(child_kind, manifest, child))
    return files


def permissions(spec):
    labels = {"exec": "Execute commands", "fs_read": "Read files", "fs_write": "Write files",
              "network": "Network access", "config": "Tool configuration"}
    grants = []
    for key, value in sorted(spec.get("permissions", {}).items()):
        if key == "confined":
            grants.append("Workspace confined" if value else "Outside workspace allowed")
        elif key == "allow_domains":
            grants.extend(f"Network: {domain}" for domain in value)
        elif value:
            require(key in labels, f"Unsupported permission: {key}")
            grants.append(labels[key])
    if hooks := spec.get("wasm", {}).get("hooks"):
        grants.append("WASM: " + ", ".join(hooks))
    if calls := spec.get("capabilities", {}).get("tools"):
        grants.append("Tools: " + ", ".join(calls))
    if spec.get("runtime") == "stdio":
        grants.append("Native program running as the server user")
    return grants


def server_receipt(server, work, *args):
    run = subprocess.run([server, "plugin", *args], cwd=work, capture_output=True,
                         env={"HOME": str(work), "NUO_HOME": str(work)}, timeout=45)
    # Plugin failures may include arbitrary input text. Do not relay it to publication logs.
    require(run.returncode == 0, f"Server rejected {args[1].name} during {args[0]}")
    return json.loads(run.stdout)


def stage(package, source, work, objects, server, propose=False, *, propose_digest=False):
    name, kind = package["id"], package["kind"]
    snapshot = work / "packages" / name
    snapshot.mkdir(parents=True)
    files = []
    remaining = PACKAGE_LIMIT
    for path, pin in package["files"].items():
        data = regular(source, path, remaining)
        remaining -= len(data)
        actual = sha(data)
        if propose and rebuildable(kind, path):
            package["files"][path] = actual
        else:
            require(actual == pin, f"{name}: changed artifact {path}")
        inspect_file(path, data)
        dest = snapshot / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        if path.startswith("bin/"):
            dest.chmod(0o755)
        if not propose:
            (objects / actual).write_bytes(data)
        files.append(dict(path=path, size=len(data), sha256=actual))
    spec = catalog.manifest(kind, (snapshot / MANIFEST[kind]).read_bytes())
    if "icon.png" in package["files"]:
        validate_png((snapshot / "icon.png").read_bytes())
    require(spec["id"] == name and spec["version"] == package["version"],
            f"{name}: registration and manifest disagree")
    require(expected_files(kind, spec, snapshot) == set(package["files"]),
            f"{name}: asset list disagrees with manifest")
    if kind in {"skill", "bundle"}:
        digest = catalog.content_digest(kind, package["files"])
        dependencies = {}
    else:
        receipt = server_receipt(server, work, "check", snapshot)
        expected_kind = {"workflow": "bundle", "agent": "role"}.get(kind, kind)
        require(receipt["id"] == name and receipt["kind"] == expected_kind
                and re.fullmatch("[0-9a-f]{64}", receipt["digest"]), f"{name}: invalid receipt")
        dependencies = receipt["dependencies"]
        digest = receipt["digest"]
    if propose_digest or (propose and kind in {"tool", "workflow", "extension"}):
        package["digest"] = digest
    require(digest == package["digest"], f"{name}: package digest changed")
    endpoint = spec.get("root_url", "")
    if kind == "provider":
        parsed = urlsplit(endpoint)
        require(parsed.scheme == "https" and parsed.hostname and parsed.username is None
                and not parsed.query and not parsed.fragment, f"{name}: invalid provider URL")
    entry = dict(id=name, kind=kind, name=spec["name"], version=spec["version"],
                 description=spec["description"], publisher=package["publisher"],
                 endpoint=endpoint, static_key=kind == "provider" and "oauth" not in spec.get("auth", {}),
                 permissions=permissions(spec), dependencies=dependencies.get("tools", []),
                 files=files, digest=package["digest"])
    if "target" in package:
        entry.update(target=package["target"], **catalog.surface(kind, spec))
    if kind in {"workflow", "extension"}:
        entry["required_agents"] = dependencies.get("agents", [])
        grants = entry["permissions"]
        for member in receipt["provides"].get("agents", []):
            agent = snapshot / "agents" / member / "agent.toml"
            details = permissions(tomllib.loads(agent.read_text(encoding="utf-8")))
            grants.append(f"Agent: {member} · " + " · ".join(details))
        grants.extend(f"Workflow: {w}" for w in receipt["provides"]["workflows"])
        grants.extend(f"Required agent: {agent}" for agent in entry["required_agents"])
    require(len(entry["permissions"]) <= 64 and all(len(g.encode()) <= 1024 for g in entry["permissions"]),
            f"{name}: permission description too large")
    return entry


def artifact_tree(root, package):
    """Reject surprises in release inputs. Source repositories use a separate path."""
    source = directory(root / package["id"])
    expected = set(package["files"])
    folders = {parent for path in expected for parent in Path(path).parents}
    for item in source.rglob("*"):
        relative = item.relative_to(source)
        valid = (relative in folders and item.is_dir()) or str(relative) in expected
        require(valid and not item.is_symlink(), f"{package['id']}: unexpected release content")
    return source


def git_read(repo, work, *args):
    result = subprocess.run(["git", "-C", repo, *args],
                            capture_output=True, timeout=20,
                            env={"HOME": str(work), "GIT_CONFIG_NOSYSTEM": "1",
                                 "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1",
                                 "GIT_NO_REPLACE_OBJECTS": "1", "GIT_ALLOW_PROTOCOL": ""})
    require(result.returncode == 0, f"{repo.name}: missing reviewed source")
    return result.stdout


def git_source(repo, revision, relative, work):
    return git_read(repo, work, "cat-file", "blob", f"{revision}:{relative}")


def source_path(package, path):
    return package["subdir"] + "/" + path if "subdir" in package else path


def source_package(package, extensions, work):
    repo = directory(extensions / package["source"])
    for path, digest in package["files"].items():
        if source_asset(package["kind"], path):
            require(sha(git_source(repo, package["commit"], source_path(package, path), work)) == digest,
                    f"{package['id']}: registered files differ from the pinned revision")
    if package["kind"] in {"workflow", "extension"}:
        cases = work / (package["id"] + ".json")
        data = git_source(repo, package["commit"], "cases.json", work)
        if "subdir" in package:
            subset = [c for c in json.loads(data) if c.get("workflow") == package["id"]]
            require(subset, "Missing member verification cases")
            data = json.dumps(subset).encode()
        cases.write_bytes(data)
        return repo / package.get("subdir", "")
    if "subdir" in package or package["kind"] in {"bundle", "skill"}:
        return repo / package.get("subdir", "")
    return directory(directory(repo / "dist") / package["id"])


def verify_dependencies(entries, server, work):
    closure = catalog.resolve(entries)
    for entry in entries:
        if entry["kind"] in {"bundle", "skill"}:
            continue
        name = entry["id"]
        args = ["verify", work / "packages" / name]
        for dep in closure[name]:
            args.extend(["--dependency", work / "packages" / dep])
        cases = work / (name + ".json")
        if cases.exists():
            args.extend(["--cases", cases])
        report = server_receipt(server, work, *args)
        require(report["ok"] and report["package"]["digest"] == entry["digest"],
                f"{name}: package verification did not match review")


def propose_pins(registry, artifacts, server):
    """Print a candidate for code review. Never write or sign release assets."""
    directory(artifacts)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        for item in registry["package"]:
            source = artifacts / item["id"]
            if source.exists():
                stage(item, artifact_tree(artifacts, item), work, None, server, propose=True)
    return render_registry(validate(registry))


def write_catalog(registry, entries, out, version, days):
    require(2 <= version < 2**64 and 1 <= days <= 90, "Invalid revision or expiration")
    data = {"schema": registry["schema"] + 1, "target": registry["target"], "version": version,
            "expires": int(time.time()) + days * 86400, "entries": entries}
    raw = (json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n").encode()
    require(len(raw) <= INDEX_LIMIT, "Catalog exceeds the client limit")
    (out / "catalog.json").write_bytes(raw)
    return raw


def build(registry, server, out, version, days, artifacts=None, extensions=DEFAULT_SOURCES):
    require(2 <= version < 2**64 and 1 <= days <= 90, "Invalid revision or expiration")
    require(not out.is_symlink() and (not out.exists() or (out.is_dir() and not any(out.iterdir()))),
            "Choose a new or empty output directory")
    directory(artifacts if artifacts is not None else extensions)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        work = Path(tmp).resolve()
        objects = work / "release" / "objects"
        objects.mkdir(parents=True)
        entries = []
        for item in registry["package"]:
            source = (artifact_tree(artifacts, item) if artifacts is not None
                      else source_package(item, extensions, work))
            entries.append(stage(item, source, work, objects, server))
        verify_dependencies(entries, server, work)
        raw = write_catalog(registry, entries, objects.parent, version, days)
        os.replace(objects.parent, out)
    return sha(raw)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--server", type=Path, default=DEFAULT_SERVER)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--artifacts", type=Path,
                        help="Package tree, one directory per ID (default: ../registry/target/clean if present)")
    source.add_argument("--extensions", type=Path, help="Extension source repository parent")
    source.add_argument("--propose-pins", type=Path, metavar="DIR",
                        help="Print a proposed registry for review after rebuilding native and WASM files")
    parser.add_argument("--out", type=Path, help="Fresh directory for the unsigned catalog and objects")
    parser.add_argument("--version", type=int, help="Strictly increasing release revision, starting at 2")
    parser.add_argument("--days", type=int, default=14)
    args = parser.parse_args()
    require(platform.system() == "Linux" and platform.machine() == "x86_64",
            "The reviewed artifacts require Linux x86_64")
    registry = read_registry(args.registry)
    server = args.server.resolve(strict=True)
    if args.propose_pins:
        require(args.out is None and args.version is None, "Review changes before building a release")
        sys.stdout.write(propose_pins(registry, args.propose_pins, server))
        return
    if args.out is None or args.version is None:
        parser.error("building a catalog requires --out and --version")
    artifacts = args.artifacts
    if artifacts is None and args.extensions is None and DEFAULT_ARTIFACTS.exists():
        artifacts = DEFAULT_ARTIFACTS
    digest = build(registry, server, args.out, args.version, args.days, artifacts,
                   args.extensions or DEFAULT_SOURCES)
    print(f"Unsigned revision {args.version} with {len(registry['package'])} packages")
    print(f"Catalog SHA-256 {digest}")


if __name__ == "__main__":
    try:
        main()
    except Invalid as exc:
        sys.exit(str(exc))
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"Catalog build failed ({type(exc).__name__}). Check registered inputs and server.")

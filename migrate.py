#!/usr/bin/env python3
"""Produce a review candidate from the last composite Hub release. Never publish."""

import argparse
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import build
import proposal

# Distribution identities are reviewed separately from the package manifests.
NEW = {"scout": "ArticleScout", "discoverer": "Discoverer", "reviewer": "Reviewer",
       "auditor": "PreflightAuditor", "scout-monitor": "ScoutMonitor",
       "scout-discover": "ScoutDiscover", "preflight": "PreflightGate",
       "quick-check": "QuickCheck", "release-review": "ReleaseReview"}


def recipe(root, entry, public):
    folder = root / public
    folder.mkdir()
    (folder / "package.toml").write_bytes(proposal._recipe(public, entry, entry["target"]))
    old = build.REGISTRY.parent / public
    if (old / "metainfo.toml").exists():
        for filename in ("metainfo.toml", "icon.png"):
            if (old / filename).exists():
                (folder / filename).write_bytes(build.regular(old, filename, 65536))
    else:
        meta = dict(schema=1, id=public, name=entry["name"], summary=entry["description"],
                    developer=public.rsplit(".", 1)[0])
        (folder / "metainfo.toml").write_text("".join(
            f"{key} = {json.dumps(value, ensure_ascii=False)}\n" for key, value in meta.items()))


def migrate(out, sources, server, artifacts, revision, rebuilt=None):
    previous = build.read_registry(build.DEFAULT_REGISTRY)
    build.require(previous["schema"] == 1 and not out.exists(), "Use a fresh candidate directory")
    pins = proposal.distributions.pins(build.REGISTRY)["packages"]
    registry = dict(schema=2, target=previous["target"], package=[])
    links, pending = {}, {}
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        work = Path(tmp).resolve()
        candidate = work / "candidate"
        recipes = candidate / "recipes"
        recipes.mkdir(parents=True)
        tree = candidate / "artifacts"
        objects = candidate / "catalog" / "objects"
        objects.mkdir(parents=True)
        entries = []

        def add(item, public, data, migrated=False):
            name = item["id"]
            build.require(name not in links and public not in links.values(), "Duplicate package")
            links[name] = public
            if migrated:
                repo = sources / item["source"]
                head = build.git_read(repo, work, "rev-parse", "HEAD").decode().strip()
                item.update(commit=head, files={path: build.sha(raw) for path, raw in data.items()})
                # Draft-only pending revisions cannot pass the registry parser.
                for path, raw in data.items():
                    if path.endswith(".wasm"):
                        continue
                    try:
                        if build.git_source(repo, head, build.source_path(item, path), work) == raw:
                            continue
                    except build.Invalid:
                        pass
                    pending[name] = item["source"]
            source = tree / name
            for path, raw in data.items():
                target = source / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw)
            entry = build.stage(item, source, work, objects, server, propose_digest=migrated)
            registry["package"].append(item)
            entries.append(entry)
            recipe(recipes, entry, public)

        def native(kind, repo, subdir, data, public=None):
            spec = build.catalog.manifest(kind, data[build.MANIFEST[kind]])
            name = spec["id"]
            item = dict(id=name, kind=kind, source=repo, publisher="Runnuo", version=spec["version"],
                        target=previous["target"] if kind == "workflow" else "any")
            if subdir:
                item["subdir"] = subdir
            if kind == "workflow":
                cases = json.loads(build.regular(sources / repo, "cases.json", build.INDEX_LIMIT))
                cases = [c for c in cases if c["workflow"] == name]
                build.require(cases, f"No cases for workflow {name}")
                (work / f"{name}.json").write_text(json.dumps(cases))
            add(item, public or "io.github.runnuo." + NEW[name], data, migrated=True)

        for package in previous["package"]:
            old = build.artifact_tree(artifacts, package)
            data = {path: build.regular(old, path, build.PACKAGE_LIMIT) for path in package["files"]}
            build.require(all(build.sha(raw) == package["files"][path] for path, raw in data.items()),
                          "The previous release tree differs from registry pins")
            public = pins[package["id"]]["id"]
            if package["kind"] != "extension":
                kind = "agent" if package["kind"] == "role" else package["kind"]
                add(dict(package, kind=kind, target=previous["target"]), public, data)
                continue
            repo = package["source"]
            bundle = build.regular(sources / repo, "bundle.toml", 65536)
            groups = build.catalog.manifest("bundle", bundle)["members"]
            for group, members in groups.items():
                for name in members:
                    subdir = f"{group}/{name}"
                    previous_id = "scout" if name == "scout-monitor" else name
                    prefix = f"{group}/{previous_id}/"
                    files = {path.removeprefix(prefix): raw for path, raw in data.items()
                             if path.startswith(prefix)}
                    for filename in files:
                        if filename == "app.wasm" and rebuilt is not None:
                            files[filename] = build.regular(rebuilt / name, filename, build.PACKAGE_LIMIT)
                        elif not filename.endswith(".wasm"):
                            files[filename] = build.regular(sources / repo / subdir, filename, 1024 * 1024)
                    native(build.catalog.GROUPS[group], repo, subdir, files)
            native("bundle", repo, "", {"bundle.toml": bundle}, public)

        skill = "examples/skills/release-review"
        native("skill", "nuo-lib", skill,
               {"SKILL.md": build.regular(sources / "nuo-lib" / skill, "SKILL.md", 1024 * 1024)})
        build.validate(registry)
        build.verify_dependencies(entries, server, work)
        build.write_catalog(registry, entries, objects.parent, revision, 14)
        canonical = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()
        (candidate / "entries.sha256").write_text(build.sha(canonical) + "\n")
        for package in registry["package"]:
            if package["id"] in pending:
                package["commit"] = "pending"
        (candidate / "registry.toml").write_text(build.render_registry(registry))
        (candidate / "distributions.json").write_text(json.dumps(
            dict(schema=1, packages=dict(sorted(links.items()))), indent=2) + "\n")
        os.replace(candidate, out)
    print(f"Unsigned candidate with {len(entries)} entries. Pending source commits: {sorted(pending)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--version", type=int, required=True)
    parser.add_argument("--sources", type=Path, default=build.DEFAULT_SOURCES)
    parser.add_argument("--server", type=Path, default=build.DEFAULT_SERVER)
    parser.add_argument("--rebuilt", type=Path, help="Use newly compiled split workflow modules")
    parser.add_argument("--artifacts", type=Path, default=build.DEFAULT_ARTIFACTS)
    args = parser.parse_args()
    try:
        migrate(args.out, args.sources, args.server.resolve(strict=True), args.artifacts, args.version, args.rebuilt)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as err:
        sys.exit(f"Migration refused: {err}")

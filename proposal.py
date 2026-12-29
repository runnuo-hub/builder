"""Prepare a reviewable public package pin and a separate private release asset."""

import gzip
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
import tarfile
import tempfile
import tomllib

import build
from build import (INDEX_LIMIT, MANIFEST, PACKAGE_LIMIT, Invalid, directory, regular,
                   require, sha)

# Load only trusted verifier code, never Python from a caller-supplied checkout.
sys.path.insert(0, str(build.REGISTRY))
try:
    import distributions
finally:
    sys.path.pop(0)


def _version(text):
    number = r"(?:0|[1-9][0-9]{0,19})"
    require(isinstance(text, str) and re.fullmatch(rf"{number}\.{number}\.{number}", text),
            "Expected a numeric x.y.z release version")
    return tuple(map(int, text.split(".")))


def _baseline(root, name):
    registry = build.read_registry(root / "registry.toml")
    packages = {p["id"]: p for p in registry["package"]}
    require(name in packages, "New packages require manual review")
    package = packages[name]
    channel = root
    for component in ("target", "pages", "stable", registry["target"]):
        channel = directory(channel / component)
    catalog = json.loads(regular(channel, "catalog.json", INDEX_LIMIT))
    entries = catalog["entries"]
    canonical = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()
    require(sha(canonical) == regular(root, "entries.sha256", 128).decode().strip(),
            "Reviewed entries and deployed catalog differ")
    require(catalog["schema"] == registry["schema"] + 1 and catalog["target"] == registry["target"]
            and len(entries) == len(packages) and {e["id"] for e in entries} == packages.keys(),
            "Unexpected catalog target or package list")
    entry = next(e for e in entries if e["id"] == name)
    require(all(entry[k] == package[k] for k in ("kind", "publisher", "version", "digest"))
            and len(entry["files"]) == len(package["files"])
            and {f["path"]: f["sha256"] for f in entry["files"]} == package["files"],
            "Registered package does not match the reviewed catalog")
    distributions.check_inputs(root, catalog)
    identity = distributions.pins(root)["packages"][name]["id"]
    require(re.fullmatch(r"io\.github\.runnuo\.[A-Za-z][A-Za-z0-9]*", identity),
            "Unexpected distribution identity")
    return identity, package, entry, registry["target"], directory(channel / "objects")


def _source_files(repo, revision, work):
    require(re.fullmatch("[0-9a-f]{40}", revision)
            and build.git_read(repo, work, "cat-file", "-t", revision) == b"commit\n",
            "Expected a full source commit ID")
    tree = build.git_read(repo, work, "ls-tree", "-rzl", "--full-tree", revision)
    sizes = {}
    for record in tree.rstrip(b"\0").split(b"\0"):
        info, name = record.split(b"\t", 1)
        mode, kind, _, size = info.split()
        require(mode in (b"100644", b"100755") and kind == b"blob",
                "Source links and submodules require manual review")
        sizes[name.decode()] = int(size)
    return sizes


def _check_manifest(old, new):
    before, after = (tomllib.loads(raw.decode()) for raw in (old, new))
    version = after.pop("version")
    require(_version(version) >= _version(before.pop("version")),
            "Component downgrades require manual review")
    # Compare typed values, including settings not displayed by the catalog.
    require(json.dumps(before, sort_keys=True) == json.dumps(after, sort_keys=True),
            "Manifest settings changed and require manual review")
    return version


def _inspect(path, data):
    build.inspect_file(path, data)
    require(not any(marker in data for marker in (b"/root/", b":\\Users\\", b"github_pat_",
                                                  b"sk-proj-", b"sk-svcacct-")),
            "Private build data in release input")
    if path.endswith((".toml", ".md")):
        require(not re.search(rb"[\w.+-]{1,64}@[\w.-]{1,255}\.[a-zA-Z]{2,}\b", data)
                and not re.search(rb"(?i)\bBearer\s+[\w.+/=-]{24,}", data),
                "Personal addresses and credentials require manual review")


def _candidate(package, source, revision, work, objects, package_dir):
    build.artifact_tree(package_dir.parent, package)
    require(directory(source).name == package["source"] and not (source / ".git").is_symlink()
            and (source / ".git").exists(), "Wrong source repository")
    sizes = _source_files(source, revision, work)
    remaining = PACKAGE_LIMIT
    files = {}
    root = MANIFEST[package["kind"]]
    version = package["version"]
    for path, pin in package["files"].items():
        data = regular(package_dir, path, remaining)
        remaining -= len(data)
        _inspect(path, data)
        # A checked-in build product can predate the remapped release build.
        if not (path.startswith("bin/") or path.endswith(".wasm")):
            require(sizes.get(build.source_path(package, path)) == len(data)
                    and build.git_source(source, revision, build.source_path(package, path), work) == data,
                    "Release files differ from the specified source commit")
        if path == "SKILL.md":
            version = build.catalog.skill_manifest(data)["version"]
        elif Path(path).name in MANIFEST.values():
            old = regular(objects, pin, PACKAGE_LIMIT)
            require(sha(old) == pin, "Unverified baseline manifest")
            proposed = _check_manifest(old, data)
            if path == root:
                version = proposed
        files[path] = sha(data)
    require(_version(version) > _version(package["version"]),
            "The proposed package must be newer than the reviewed package")
    return dict(package, files=files, version=version, commit=revision)


def _archive_paths(root):
    name = directory(root).name
    require(re.fullmatch(build.ID, name) and len(name) <= 64, "Invalid package ID")
    for file in root.rglob("*"):
        info = file.lstat()
        require(stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode)
                and 0 < info.st_size <= (1024 * 1024 if file.suffix == ".toml" else PACKAGE_LIMIT)),
                "Expected a bounded release tree without links or special files")
    manifests = [m for m in set(MANIFEST.values()) if (root / m).exists()]
    require(len(manifests) == 1, "Expected exactly one package manifest")
    manifest = manifests[0]
    raw = regular(root, manifest, 1024 * 1024)
    spec = build.catalog.skill_manifest(raw) if manifest == "SKILL.md" else tomllib.loads(raw.decode())
    require(spec["id"] == name, "Package directory and manifest ID disagree")
    kind = next(k for k, m in MANIFEST.items() if m == manifest)
    if manifest == "plugin.toml":
        kind = "extension" if "provides" in spec else "workflow"
    paths = build.expected_files(kind, spec, root)
    build.validate_paths(name, kind, paths)
    build.artifact_tree(root.parent, {"id": name, "files": paths})
    return sorted(paths)


def archive(package_dir: Path, destination: Path):
    """Pack only reviewed release files, without host paths, owners or timestamps."""
    paths = _archive_paths(package_dir)
    remaining = PACKAGE_LIMIT
    with destination.open("xb") as raw:
        try:
            os.fchmod(raw.fileno(), 0o600)
            with gzip.GzipFile(filename="", fileobj=raw, mode="wb", compresslevel=9, mtime=0) as gz, \
                    tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as tar:
                for path in paths:
                    data = regular(package_dir, path, remaining)
                    remaining -= len(data)
                    _inspect(path, data)
                    info = tarfile.TarInfo(f"{package_dir.name}/{path}")
                    info.mode = 0o755 if path.startswith("bin/") else 0o644
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
        except BaseException:
            destination.unlink()
            raise


def _recipe(identity, entry, target):
    data = dict(id=identity, runtime_id=entry["id"], kind=entry["kind"],
                version=entry["version"], target=entry.get("target", target), digest=entry["digest"])
    lines = ["schema = 1", *(f"{key} = {json.dumps(value)}" for key, value in data.items()),
             "", "[files]"]
    lines.extend(f'{json.dumps(f["path"])} = "{f["sha256"]}"' for f in entry["files"])
    return ("\n".join(lines) + "\n").encode()


def prepare(package_dir: Path, source: Path, revision: str, server: Path,
            registry_root: Path, output: Path) -> dict:
    """Propose a version-only update without modifying any checkout or contacting a service."""
    require(not output.is_symlink() and (not output.exists()
            or (output.is_dir() and not any(output.iterdir()))), "Expected an empty output directory")
    identity, package, baseline, target, objects = _baseline(registry_root, package_dir.name)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        work = Path(tmp).resolve()
        blobs = work / "objects"
        blobs.mkdir()
        candidate = _candidate(package, source, revision, work, objects, package_dir)
        entry = build.stage(candidate, package_dir, work, blobs, server.resolve(strict=True),
                            propose_digest=True)
        require(entry == dict(baseline, files=entry["files"], digest=entry["digest"],
                              version=entry["version"]),
                "Catalog settings or dependencies changed and require manual review")
        result = work / "proposal"
        result.mkdir(mode=0o700)
        (result / "package.toml").write_bytes(_recipe(identity, entry, target))
        archive(work / "packages" / entry["id"], result / "artifact.tar.gz")
        os.replace(result, output)
    return dict(id=identity, runtime_id=entry["id"], version=entry["version"],
                digest=entry["digest"])

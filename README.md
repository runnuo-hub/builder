# Nuo Hub builder

Build an unsigned Linux x86-64 catalog from reviewed native packages. The builder checks the registered file hashes, asks the local Nuo server to validate host packages and verifies dependencies before writing a catalog. Keep signing keys and publication credentials off the build host. See [the registry signing key guide](../registry/README.md#stage-the-next-release) for the offline Ed25519 key convention (`~/.config/nuo-registry/stable.pem`) and signing steps.

See [Publishing an official extension update](PUBLISHING.md) for the separate maintainer command that creates a private release and a public recipe pull request.

The [agent validation workflow](.github/workflows/verify-agent.yml) runs in each official agent's source repository with read-only access. It checks the repository ID, manifest and prompt against the published schema v5 SDK. CI uses the protocol validator directly on `agent.toml`. The local release check uses the matching Nuo server to verify the actual package.

## Native packages

Registration schema 2 builds a schema 3 catalog. Supply the reviewed registration to both `rebuild.py --registry FILE` and `build.py --registry FILE`. PyYAML 6 must be available to isolated Python when reviewing Skills. The builder reads native manifests, verifies host packages and workflow cases, derives operation and membership lists and resolves the typed dependency graph. Skills and declarative bundles are data packages. Neither their instructions nor scripts execute during packaging.

`migrate.py` is a one-time migration tool. It requires the revision 4 registration, distribution pins and approved artifact tree in a separate checkout. Routine schema 3 builds use `build.py` directly. The unsigned migration output contains proposed inputs, split artifacts, recipes and the website link map. An uncommitted native declaration produces a pending source pin which cannot enter a release. Follow the [registry review guide](../registry/candidates/schema3/README.md) to review the split and independently rebuild it before release.

## Workspace

Place a trusted local checkout of the Nuo registry at `../registry` before running the builder or tests. Both the builder and the release verifier import its `review.py` module. Review that checkout as executable code. The `--registry` option selects a registration file and leaves the module location unchanged.

Run the commands below from the builder checkout. Paths used as defaults are relative to the checkout, even when running from another directory.

| Path | Purpose |
| --- | --- |
| `../registry/review.py` | Shared registration, file and content checks |
| `../registry/registry.toml` | Reviewed package IDs, publishers, source revisions, versions and content hashes |
| `../registry/entries.sha256` | Registry approval of the complete ordered entry list |
| `../registry/target/clean/<id>/` | Prepared package directories |
| `target/tools`, `target/tools-web`, `target/workflows` | Builder-local Cargo caches used for source rebuilds |
| `../../runnuo/workspace/nuo-server-local/target/debug/nuo-server` | Compatible package verifier |
| `../../runnuo/workspace/nuo-ext-*/` | Trusted source checkouts for rebuilding packages |
| `../../runnuo/workspace/nuo-lib`, `../../runnuo/workspace/target/extension-sdk/<commit>/` | Prepared local SDK dependencies |

The builder and publisher use the same source and verifier defaults. When `../../runnuo/workspace/` is absent, both support the original flat layout under `../../runnuo/` with the verifier in `nuo-server/`. Neither searches `../../runnuo/main/`. If the workspace exists, prepare its verifier or supply `--server PATH`. Use absolute paths to the current SDK in local Cargo overrides.

The registry owns the review records and release process. The builder writes its results to the directory supplied with `--out`. Use a new or empty directory for each build.

## Test locally

Use Python 3.12 or newer. The synthetic tests run without extension checkouts, vendor credentials or network access. The integration test is skipped when the complete local package tree or compatible server is unavailable. The full integration test checks the generated entries against the registry's approval digest.

```sh
python3 -IB -m unittest discover -s tests -v
```

## Build from prepared packages

With the reviewed registry, a matching server and the prepared packages, this step works without Git or extension source repositories. Supply `--server PATH` or `--registry FILE` for a different local verifier or registration file. Choose a revision higher than the published revision. This example uses revision 6.

```sh
python3 -IB build.py --artifacts ../registry/target/clean \
  --out target/r6 --version 6 --days 89
python3 -m json.tool target/r6/catalog.json
```

The output contains `catalog.json` and `objects/<sha256>`. Shared files are stored once. Expiry may range from 1 to 90 days. The registry verifies the reviewed entry list and signs the exact catalog bytes in a separate release step.

To compare the candidate with a local Pages checkout when renewing a release, compare the entries and all referenced objects. Revision and expiry are expected to differ.

```sh
python3 -IB - <<'PY'
import hashlib
import json
from pathlib import Path

published = Path("../registry/target/pages/stable/linux-x86_64")
candidate = Path("target/r6")
entries = json.loads((candidate / "catalog.json").read_bytes())["entries"]
assert entries == json.loads((published / "catalog.json").read_bytes())["entries"]
data = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()
assert hashlib.sha256(data).hexdigest() == Path("../registry/entries.sha256").read_text().strip()
objects = {f["sha256"] for entry in entries for f in entry["files"]}
for digest in objects:
    assert (candidate / "objects" / digest).read_bytes() == (published / "objects" / digest).read_bytes()
print(f"Matched {len(entries)} entries and {len(objects)} objects")
PY
```

## Rebuild native tools and workflow modules

Only run this step on a trusted build host. Cargo can execute code from the approved sources and dependencies. Prepare the registered source revisions, their local SDK overrides, the matching server, Rust toolchains, native build dependencies, the `wasm32-unknown-unknown` target and an offline Cargo cache. Providers and dedicated agents need prepared packages under `dist/<id>/`. Shared-source members use the registered `subdir`. Skills and reference bundles preserve their native files. Use `--extensions PATH` to select a different workspace containing sibling `nuo-ext-*` and `nuo-lib` checkouts.

The builder reads the registered commits directly from each local Git object store. The working branch may have moved on and local edits can remain in place. Each native tool or workflow is compiled in a disposable source tree. The original workflow revisions use the nested layout inside that tree. Revisions with sibling SDK paths use the flat layout. In both cases the builder rewrites only the copied workflow manifest's `nuo-app-sdk` path to the prepared SDK's absolute location. This keeps Cargo's crate metadata independent of random temporary directories. Native tools use the generated `.cargo/config.toml` from each checkout, restricted to local Nuo SDK path patches.

```sh
python3 -IB rebuild.py --out target/rebuilt --jobs 7
python3 -IB build.py --propose-pins target/rebuilt > target/candidate.toml
diff -u ../registry/registry.toml target/candidate.toml
```

The rebuild uses offline Cargo builds, remaps local build paths and runs workflow verification cases from the registered commits. For the Web tool, the script permits one reviewed Cargo lock update inside a temporary source copy and checks the lock digest before and after the update. The proposal command prints candidate executable hashes and package digests for review. It leaves the registry unchanged.

To reproduce revision 2, retain its registered commits and prepared SDK versions. After rebuilding, run the regular catalog checks with the original registration file, then use the comparison above with `candidate = Path("target/replayed-r2")`. An exact replay matches all 22 entries and 53 distinct objects. The newly calculated expiration time changes the unsigned catalog bytes.

```sh
python3 -IB build.py --artifacts target/rebuilt \
  --out target/replayed-r2 --version 2 --days 14
```

Review changed files, source provenance, permissions and release rights before accepting new pins in the registry. Replacing released package contents requires a new package version. Use `--artifacts target/rebuilt` for the subsequent catalog build.

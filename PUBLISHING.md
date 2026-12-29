# Publish an official extension update

## First submissions

Follow [Hub intake](https://github.com/runnuo-hub/hub#official-first-submissions). With owner authorization, maintainers may accept new official packages, including split members, directly into the individual recipe repositories on `main` without an intake PR. Verify the Runnuo source repository, pinned commit and subdirectory, exact artifact inventory and digest, permissions, dependencies, redistribution rights and notices. Check each recipe against the candidate catalog and pin its committed files in the registry. Signing and runtime grants remain separate decisions. External publishers submit one intake PR per new distribution.

## Updates to registered packages

`publish.py --package` handles version updates for existing official distributions with a dedicated source repository. Repository-wide tags require a sole registered package at the root of `nuo-ext-<runtime-id>`. For shared sources, review each package at its pinned path and commit its recipe separately under the [official intake procedure](https://github.com/runnuo-hub/hub#official-first-submissions). The `--seed` mode imports existing signed releases only. Neither mode provisions recipe repositories.

A maintainer runs one local command to create a private GitHub Release and open a pull request in the public recipe repository. The release command has no background process, stored tokens, webhooks or automatic merge. Use a trusted workstation with Python 3.12 or newer, Git, OpenSSL 3 and GitHub CLI authenticated to github.com. Keep the registry signing key separate from the publication process.

## Prepare

1. Update the package version in the source manifest and commit to the private `runnuo/nuo-ext-<runtime-id>` repository. Push and check the reviewed main commit. Use three numeric version components and a version newer than the current registration.
2. Build the release on a trusted build host. Transfer the resulting package directory to the maintainer workstation. Use the runtime ID as the last directory component. For compiled assets, check build provenance separately. Verification of the manifest and package digest cannot prove which code produced a binary.
3. Use trusted sibling checkouts of [registry](https://github.com/runnuo-hub/registry) and its pinned distribution repositories. In the registry checkout, use `git worktree add target/pages gh-pages` for the deployed channel. The matching Nuo server and official source checkouts are under `../../runnuo/workspace/` relative to this builder. For the [original flat layout](README.md#workspace), omit `workspace/` in the examples below. All paths except the package directory and explicit server override are resolved from the checkout.

From this directory, preview the update. The command reads GitHub metadata, validates the candidate using the builder and performs no remote writes.

```sh
python3 -IB publish.py --package ../../runnuo/workspace/nuo-ext-commandcode-goat/dist/commandcode-goat
```

After reviewing the candidate, run the same command with `--apply`.

```sh
python3 -IB publish.py --package ../../runnuo/workspace/nuo-ext-commandcode-goat/dist/commandcode-goat --apply
```

Use `--server /path/to/nuo-server` to select a compatible verifier. Authenticate GitHub CLI with read access to both repositories. The publisher checks the repository roles for each planned operation before writing. Credentials must also allow the corresponding API requests. No repository deletion permission is required.

| Operation | Private source | Public recipe |
| --- | --- | --- |
| Preview or verify an existing release and matching open PR | Read | Read |
| Import with `--seed --apply` | Write for a missing release, otherwise read | Read |
| Publish with `--package DIR --apply` | Write for a missing release, otherwise read | Write for a new branch or PR, otherwise read |

## What gets published

- **Private source repository** — a release tagged `vX.Y.Z` at the reviewed source commit with one reproducible `artifact.tar.gz` asset. The archive contains only the approved package paths beneath the runtime ID. The command checks the uploaded asset against the local archive.
- **Public recipe repository** — a change to `package.toml` on a `release-vX.Y.Z` branch and a pull request against `main`. The public proposal contains the version, package digest and approved file hashes. The source tree, archive, private release URL, release notes and internal source revision stay out of the PR.
- **Stable channel** — the installed version remains available. Reviewers verify the source and artifact, review and merge the recipe, then separately update the [registry pins and signed catalog](https://github.com/runnuo-hub/registry#register-and-review-changes).

Changes to permissions, endpoints, dependencies, file lists or other declared settings require manual review. Use the [Hub review process](https://github.com/runnuo-hub/hub) for those changes. A metadata match does not replace review of code or runtime behavior.

## Retry and recovery

Rerun the identical command with the same prepared bytes and commit after a network interruption. Existing releases, branches and open pull requests are reused only when their identities and contents agree. A mismatched tag, altered asset, closed PR, conflicting branch, changed registry pin or unexpected repository visibility stops publication. Review any unfinished GitHub draft before retrying. No tag, branch or asset is overwritten or deleted by this command.

After creating a private release, the publisher checks the recipe repository and required access again. After GitHub opens a PR, the publisher compares both repositories, branch names and commit IDs with the reviewed proposal. If a branch moved during creation, the PR may already exist. Inspect it manually before retrying or merging.

## Import an existing signed release

During migration, use `python3 -IB publish.py --seed commandcode-goat` or `--seed all` to check existing registrations. Bulk import verifies the complete signed channel and all registered recipes, then reports and skips packages without dedicated sources. An explicit request for one of these packages stops before any remote operation. Add `--apply` to create missing private releases for eligible packages. This path checks the signed channel, the pinned source revisions, reviewed object hashes and registered recipes. An existing registration needs no public update PR. The tag points at the source commit recorded in the registry, even when a later commit has changed the workspace layout.

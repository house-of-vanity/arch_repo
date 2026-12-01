# Central OpenArtifact publisher

Projects publish immutable GitHub Releases. This repository imports their Arch
and Windows packages into OpenArtifact without a producer PAT, webhook secret,
OpenArtifact token or signing certificate. The publisher reuses `winget/catalog.py`
and the existing Microsoft index build/sign tools.

`.github/workflows/publish-winget.yml` is the single serialized writer for both
formats. It polls every five minutes, accepts an exact `repository` + `tag` through
`workflow_dispatch`, and retains the older `repository_dispatch: new_package`
contract. Missed dispatches are recovered by polling all pages of all registered
projects' releases. GitHub scheduling is best effort; five minutes is not a
publication deadline. Manual dispatch is available when scheduling is delayed.

The old Arch Pages updater remains independent and unchanged. It still handles
Tsunagi's legacy Pages repository. Central publication targets OpenArtifact, not
the Pages branch; Tsunagi's existing direct OpenArtifact upload can coexist during
migration because existing package bytes are compared after HTTP 409.

## Register a project

Register WinGet metadata and GitHub installer URL templates in
`winget/packages.json`, then declare the required Arch assets in
`publisher/projects.json`:

```json
{
  "house-of-vanity/dk2b": {
    "pacman_repository": "hexor-pacman",
    "pacman": [
      {
        "asset": "dk2b-{arch_version}-1-x86_64.pkg.tar.zst",
        "package": "dk2b",
        "architecture": "x86_64"
      }
    ]
  }
}
```

Both formats are required by this contract. There are no project-name conditions
in workflow code: registration is data only. OpenArtifact's service-account RBAC
must also authorize the new package name and architecture. Homelab intentionally
limits the publishing identity to the registered package names, rather than
granting arbitrary package writes. Adding a project therefore requires a matching
declarative permission update, without new credentials or publisher logic.

Tags are `vMAJOR.MINOR.PATCH` with an optional letter-led prerelease suffix such
as `-rc1`, `-rc.33`, or `-beta2`. Numeric-only suffixes, build metadata, path
characters and inner hyphens are rejected. Templates support `{tag}`, `{version}`
(without `v`) and `{arch_version}` (without `v` or the prerelease hyphen).
Thus `v0.1.0-rc1` maps to application version `0.1.0-rc1` and Arch version
`0.1.0rc1`. Pacman `pkgrel` defaults to `1`; an entry can set
`"package_version": "{arch_version}-2"` when its asset template also uses `-2-`.
Project `arch_version_overrides` maps exact historical tags to their actual Arch
version, for both asset names and `.PKGINFO` validation. Tsunagi's
`v0.1.0-rc.26` through `v0.1.0-rc.38` use `0.1.0_rc.N`; later `rc1` tags
keep the default spelling. Database verification accepts both spellings.
Project `excluded_releases` maps reviewed historical tags to a reason for excluding
them from joint publication. Tsunagi releases predating its Windows installer are
excluded: scheduled scans skip them quietly, and exact-tag requests print the
reason. New incomplete releases still report missing assets and remain retryable.

Project `allowed_epochs` defaults to `[0]`; Tsunagi permits `[0, 1]` to preserve
historical and current packages. Upload filenames retain the actual `.PKGINFO`
epoch, even when GitHub release asset names omit it.

An optional `pacman_testing_repository` routes prereleases to another authorized
hosted pacman repository. Otherwise stable and prereleases share `hexor-pacman`.
OpenArtifact indexes the newest version, so a future-version RC can become the
default install in a shared repository. Older versions remain downloadable by URL.

## Validation, recovery and completion

The Ubuntu discovery job reads metadata and completion receipts; it reserves a
Windows runner only if publication is pending. Release lists are paginated with
100 items per page and a defensive 100-page limit (exceeding it fails rather than
silently omitting history). A run publishes at most five complete releases,
oldest first. Subsequent polls continue the backlog. Incomplete releases remain
pending and do not prevent other complete releases from being selected.

Required files must be fully uploaded at their exact registered GitHub URLs.
Each downloaded asset is checked against GitHub's byte size and SHA-256 digest
when supplied. Historical assets without GitHub digests produce a warning and
record the computed SHA-256; their checksum has no independent upstream digest
to compare. Assets are limited to 1 GiB each. `.PKGINFO` is streamed from `tar`
without extracting archive paths, with a time and metadata-size limit. Package
name, version, epoch and architecture must match the registry.

Every old catalog manifest is restored and checksum-verified before adding new
versions. Existing installer/manifest bytes are immutable; conflicting content
fails. The shared WinGet indexes are built, signed and switched using the existing
publisher, then verified using native `winget show` and `winget download` for every
selected version. Pacman uploads use OpenArtifact's native PUT endpoint. HTTP 409
is accepted only when the existing download has identical bytes. The generated
pacman database is polled for up to 120 seconds and must list the requested package
version or a newer version, architecture and valid file SHA-256; that indexed file
is also downloaded and checked. This handles older releases already superseded by
a newer database entry. Requested historical package files are checked by their
own URL as well.

Only after both formats pass verification is a completion receipt written to:

```text
https://repo.hexor.cy/repos/raw/hexor-winget/release-receipts/OWNER/REPO/TAG.json
```

The schema is version `1`, with `repository`, `tag`, GitHub `release_id`,
`completed_at`, per-asset `sha256`/`size`/`github_digest`, and
`formats.pacman.status` + `formats.winget.status` both set to `verified`.
Receipts are immutable and checked against the raw inventory checksum and current
release identity. Deleting/recreating a release or changing a known digest fails
instead of silently accepting a different version. Partial publication writes no
receipt for the failed release; the next poll repeats the missing work while
preserving all previously published installers and manifests. A signed WinGet
source may be visible before Arch publication finishes; the receipt is the
cross-format completion boundary, not a claim of atomic multi-format uploads.

## Producer completion check

After publishing the GitHub Release, a producer can wait for confirmation without
credentials. Pin the action to a reviewed immutable commit from this repository:

```yaml
  publication:
    needs: release
    runs-on: ubuntu-latest
    timeout-minutes: 40
    permissions:
      contents: read
    steps:
      - uses: house-of-vanity/arch_repo/.github/actions/wait-publication@COMMIT_SHA
        with:
          repository: ${{ github.repository }}
          tag: ${{ github.ref_name }}
          release-id: ${{ needs.release.outputs.release_id }}
```

Expose the numeric REST release ID from the producer with
`gh api "repos/$GITHUB_REPOSITORY/releases/tags/$TAG" --jq .id`.
The action defaults to a 30-minute timeout and 30-second polling interval;
`server`, `timeout` and `interval` can be overridden. It validates both format
statuses, asset hash structure, producer, tag and release ID. Wrong, malformed,
missing or transiently unavailable receipts are retried; timeout fails the producer
workflow. No custom secret or OIDC permission is required in the producer.

## Central credentials and identity

Only `arch_repo` keeps `WINGET_PFX_BASE64` and `WINGET_PFX_PASSWORD`. Its established
OpenArtifact OIDC policy remains `github-winget-publish`, with the same workflow
ref `.github/workflows/publish-winget.yml@refs/heads/main`. Homelab must authorize
`schedule`, `workflow_dispatch` and `repository_dispatch`, the raw `hexor-winget`
repository, registered pacman package paths and read-only generated database paths.
Tokens are acquired after signing, just before writes, and masked. The final
receipt stage refreshes the short-lived token after native WinGet verification.

PR checks have no OIDC permission, repository signing secrets or publish step.
They run offline Python fixtures, generate a genuine Zstandard Arch fixture and
local Windows EXE fixture, build both actual Microsoft WinGet indexes, sign with
a disposable certificate and verify the source with the Windows client. The
existing SHA-256 pin on the Microsoft index-generation tool remains enforced.

Local checks:

```sh
python -m unittest discover -s publisher -p 'test_*.py' -v
```

The workflow retains `queue: max` for its single write group so cron/manual/dispatch
runs do not overlap or replace each other. GitHub supports this since
[May 2026](https://github.blog/changelog/2026-05-07-github-actions-concurrency-groups-now-allow-larger-queues/);
older actionlint releases may need this known syntax diagnostic filtered.

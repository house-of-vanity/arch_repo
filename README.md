# Arch Linux repository and OpenArtifact publisher

The [central publisher](publisher/README.md) imports registered projects' GitHub
Releases into OpenArtifact for **Arch Linux and WinGet**. Producers publish release
assets and need no OpenArtifact secret or cross-repository PAT. Scheduled polling
recovers missed notifications; an optional pinned completion-check action keeps a
producer workflow pending until both formats have been verified. Register projects
in `publisher/projects.json` and `winget/packages.json`, plus matching server RBAC.

The instructions below describe the existing **legacy Arch Pages repository**.
Its Tsunagi updater remains unchanged; the centralized publisher writes to
OpenArtifact instead of the Pages branch.

This repository also publishes the [Hexor WinGet source](winget/README.md) to OpenArtifact.
Windows users can [add the source with one PowerShell command](#windows-setup-with-winget).

Packages are hosted by GitHub Pages. Package archives and pacman databases live
in the `repo` branch; automation lives in `main`.

## Install

Add this to `/etc/pacman.conf`:

```ini
[btwiusearch.net]
SigLevel = Optional TrustAll
Server = https://btwiusearch.net/arch_repo/$arch/
```

```sh
sudo pacman -Syu tsunagi
# Or install the desktop/tray variant (x86_64 only):
sudo pacman -Syu tsunagi-gui
```

`tsunagi` is available for `x86_64`, `aarch64`, and `armv7h`. The GUI package
replaces/conflicts with the headless package. Existing users receive upgrades
with `sudo pacman -Syu`. Packages currently retain the repository's existing
unsigned-package policy.

## Windows setup with WinGet

After the first WinGet release, open **PowerShell as Administrator** on a PC with
WinGet installed and paste this line. It downloads the public certificate from
OpenArtifact, checks its SHA-256 before trusting it, and adds the `hexor` source.

```powershell
& { $ErrorActionPreference='Stop'; $repo='https://repo.hexor.cy/repos/raw/hexor-winget'; $cert=Join-Path $env:TEMP "hexor-$(New-Guid).cer"; Invoke-WebRequest "$repo/hexor-winget.cer" -UseBasicParsing -OutFile $cert; if ((Get-FileHash $cert -Algorithm SHA256).Hash -ne 'ece00f44476bc6500bc502777109d0ace977f2607b3e9e8cff90037ad8d28071') { throw 'SHA-256 сертификата Hexor не совпал' }; Import-Certificate -FilePath $cert -CertStoreLocation Cert:\LocalMachine\TrustedPeople | Out-Null; Remove-Item $cert; winget source add --name hexor --arg $repo --type Microsoft.PreIndexed.Package --accept-source-agreements }
```

Run `winget source list --name hexor` to confirm the source was added.

## GitHub setup

1. In **arch_repo → Settings → Pages → Build and deployment**, set **Source**
   to **GitHub Actions**. Keep the existing domain configuration.
2. If the `github-pages` environment has deployment branch restrictions, allow
   `main` in **Settings → Environments → github-pages**. Remove required reviewers
   for this environment if fully automatic publication is wanted.
3. Create a **fine-grained personal access token**: choose resource owner
   `house-of-vanity`, select only `arch_repo`, and grant repository permission
   **Contents: Read and write**. Approve it in the organization if required.
4. Store it in **tsunagi → Settings → Secrets and variables → Actions** as the
   repository secret **`ARCH_REPO_TOKEN`**. Renew this secret when the token expires.
5. Ensure Actions are enabled in both repositories and organization policy allows
   the `actions/*` actions and the workflow's declared token permissions. The
   `repo` branch must permit pushes by this repository's workflow.

For the legacy Pages updater, no custom secret is required in `arch_repo`: its own `GITHUB_TOKEN` updates the
`repo` branch and deploys Pages with the permissions declared in the workflow.

## Publication

After all assets for a `v*` tag have been uploaded, `tsunagi` sends a
`repository_dispatch` event to this repository:

```json
{
  "event_type": "new_package",
  "client_payload": {
    "repository": "house-of-vanity/tsunagi",
    "tag": "v0.1.0-rc.33"
  }
}
```

The updater downloads that exact release, including prereleases, validates its
complete set of Arch assets, size, SHA-256 when provided by GitHub, and `.PKGINFO`.
It updates each architecture's database with `repo-add`, commits the result to
`repo`, and explicitly deploys a Pages artifact containing packages and databases.
The `.db` and `.files` aliases are regular files because Pages artifacts cannot
contain symlinks. Existing `rexec` packages remain available.

Updates and deployments are serialized. `vercmp` prevents older releases from
replacing newer packages. When Tsunagi rebuilds the same version, the updater
compares the archived files, permissions and package metadata. If only the
packaging order, compression or build timestamps differ, it keeps the published
archive and its checksum. Changes to the installed files or package metadata
require a new version. Old archives remain downloadable for clients with cached
databases.

New tsunagi packages use epoch `1` and the prerelease spelling `0.1.0rc.33`.
This makes RC → stable upgrades work with pacman and upgrades installations using
the old `0.1.0_rc.33` spelling. Historical release assets remain importable.

The nightly job and pushes to `main` reconcile the newest complete `tsunagi`
release (including prereleases) and the newest stable `rexec` release with an
Arch package. Releases containing only standalone executables are skipped.
This also recovers missed dispatches. To retry a particular tag without rebuilding,
use **Actions → Publish Arch repository → Run workflow**, select `main`, and enter
its tag. Leave it empty to reconcile both projects. If Pages deployment alone
fails, rerun its failed job. Check the `arch_repo` workflow for the final
publication status after a release dispatch.

## Validation

Run inside Arch Linux with `python`, `pacman`, `libarchive`, and `zstd` installed:

```sh
python -m unittest discover -s tests -v
```

Tests build real package fixtures, update databases using `repo-add`, and load the
published repository using `pacman`. They also cover prereleases, incomplete
releases, repeat runs, rollback prevention, metadata mismatch, and changed bytes.

# Hexor WinGet

OpenArtifact serves a preindexed WinGet source at `https://repo.hexor.cy/repos/raw/hexor-winget`. The central publisher polls registered GitHub Releases, including prereleases, and retains the legacy `new_package` notification contract. See the central publisher documentation for registration and cross-format completion receipts.

## Signing setup

Run once in a local checkout, on macOS or Linux with OpenSSL. Choose a new private directory outside Git for the backup.

```sh
bash winget/create-signing-key.sh "$HOME/hexor-winget-signing"
cd "$HOME/hexor-winget-signing"
openssl base64 -A -in hexor-winget.pfx | gh secret set WINGET_PFX_BASE64 -R house-of-vanity/arch_repo
gh secret set WINGET_PFX_PASSWORD -R house-of-vanity/arch_repo < pfx-password
gh workflow run publish-winget.yml -R house-of-vanity/arch_repo -f repository=house-of-vanity/tsunagi -f tag=v1.0.3
```

Keep the password and encrypted PFX in your private backup. The five-year RSA certificate has the Code Signing EKU and subject `CN=Hexor WinGet`, matching the source MSIX publisher. Record the printed SHA-256 of the public DER certificate for client enrollment. Preserve the same publisher on renewal and distribute the replacement certificate before using it to sign. The job exports the public certificate to OpenArtifact. Its upload identity comes from GitHub OIDC and the `github-winget-publish` policy on OpenArtifact.

## Add a Windows client

Copy `hexor-winget.cer` from the administrator, or download it from the source and compare its SHA-256 with the value supplied separately by the administrator. In elevated PowerShell, run:

```powershell
Get-FileHash .\hexor-winget.cer -Algorithm SHA256
Import-Certificate -FilePath .\hexor-winget.cer -CertStoreLocation Cert:\LocalMachine\TrustedPeople
winget source add --name hexor --type Microsoft.PreIndexed.Package --arg https://repo.hexor.cy/repos/raw/hexor-winget
winget install --source hexor --id Hexor.Tsunagi --exact
winget upgrade --source hexor --id Hexor.Tsunagi --exact
```

## Publish from another CI

The [central OpenArtifact publisher](../publisher/README.md) polls registered GitHub
Releases and publishes WinGet installers. Combined producers can also register
Arch assets; producers with direct Arch publication such as dk2b opt into
`winget_only: true`, so the catalog never waits for Arch. Register the project in
`publisher/projects.json` and `winget/packages.json`. Producers need no catalog
publishing token or certificate. An optional pinned completion-check action
verifies the public receipt for the registered formats (`format: winget` for
WinGet-only projects; default `both` for combined producers).

The existing `new_package` repository dispatch and exact manual `repository`/`tag`
workflow inputs remain compatible. Dispatch is optional: scheduled polling recovers
missed events and processes historical complete releases. The Windows job is started
only when metadata discovery finds an unpublished complete release.

The catalog mirrors each installer by SHA-256, retains prior versions, and rejects
different bytes under a published version. One serialized publisher uploads manifests
and WinGet v2 metadata before switching the signed indexes. The OpenArtifact raw
repository must permit replacing `source.msix` and `source2.msix` at their fixed URLs.
Only the central repository needs its existing signing secrets and OIDC trust.

The publisher uses Python's standard library, PowerShell and the Windows SDK on a GitHub-hosted Windows runner. The Microsoft index generator comes from a SHA-256-pinned build of winget-cli. [Index generator source](https://github.com/microsoft/winget-cli/blob/v1.29.240/src/WinGetSourceCreator/WinGetLocalSource.cs) · [Pinned tool release](https://github.com/pl4nty/winget-pkgs-selfhost/releases/tag/v1.29.240)

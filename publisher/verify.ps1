param([Parameter(Mandatory)][string] $Work, [switch] $Preview)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$source = if ($Preview) { Join-Path $Work 'cache' } else { 'https://repo.hexor.cy/repos/raw/hexor-winget' }
winget source add --name hexor --type Microsoft.PreIndexed.Package --arg $source --accept-source-agreements
$plan = Get-Content (Join-Path $Work 'plan.json') -Raw | ConvertFrom-Json
foreach ($item in $plan) {
    winget show --source hexor --id $item.package --exact --version $item.version --accept-source-agreements
    if (!$Preview) {
        $download = Join-Path $Work "verify/$($item.package)-$($item.version)"
        winget download --source hexor --id $item.package --exact --version $item.version --skip-dependencies --accept-package-agreements --accept-source-agreements --download-directory $download
    }
}

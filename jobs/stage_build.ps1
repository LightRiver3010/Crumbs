[CmdletBinding()]
param(
    [string]$OutputPath = (Join-Path (Resolve-Path (Join-Path $PSScriptRoot "..")).Path "jobs-bundle"),
    [string]$ImageUri = "",
    [switch]$Submit
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

if (Test-Path -LiteralPath $OutputPath) {
    throw "Output path already exists; choose a new staging directory or remove the old one first."
}

$bundleRoot = [System.IO.Path]::GetFullPath($OutputPath)
New-Item -ItemType Directory -Path $bundleRoot -Force | Out-Null

# Stage only the batch job's code/config/dbt assets (never .env, credentials, frontend, airflow, or caches).
foreach ($directory in @("config", "jobs", "menu_ingestion", "shared", "sql")) {
    $sourceRoot = Join-Path $repoRoot $directory
    if (-not (Test-Path -LiteralPath $sourceRoot)) { continue }
    Get-ChildItem -LiteralPath $sourceRoot -File -Recurse | Where-Object {
        $_.Extension -in @(".py", ".json", ".sql", ".yml", ".yaml", ".txt", ".dockerignore") -or $_.Name -eq "Dockerfile"
    } | Where-Object {
        $_.FullName -notmatch "[\\/]__pycache__[\\/]"
    } | ForEach-Object {
        $relative = $_.FullName.Substring($repoRoot.Length).TrimStart('\', '/')
        $destination = Join-Path $bundleRoot $relative
        New-Item -ItemType Directory -Path (Split-Path $destination) -Force | Out-Null
        Copy-Item -LiteralPath $_.FullName -Destination $destination
    }
}

$dbtRoot = Join-Path $bundleRoot "dbt"
$dbtSourceRoot = Join-Path $repoRoot "dbt"
New-Item -ItemType Directory -Path $dbtRoot -Force | Out-Null
foreach ($file in @("dbt_project.yml", "profiles.yml")) {
    Copy-Item -LiteralPath (Join-Path $dbtSourceRoot $file) -Destination $dbtRoot
}
foreach ($directory in @("models", "tests", "macros", "seeds")) {
    $sourceRoot = Join-Path $dbtSourceRoot $directory
    if (-not (Test-Path -LiteralPath $sourceRoot)) { continue }
    Get-ChildItem -LiteralPath $sourceRoot -File -Recurse | Where-Object {
        $_.Extension -in @(".sql", ".yml", ".yaml", ".csv")
    } | ForEach-Object {
        $relative = $_.FullName.Substring($dbtSourceRoot.Length).TrimStart('\', '/')
        $destination = Join-Path $dbtRoot $relative
        New-Item -ItemType Directory -Path (Split-Path $destination) -Force | Out-Null
        Copy-Item -LiteralPath $_.FullName -Destination $destination
    }
}

# Copy job-specific ignore rules as both .dockerignore and .gcloudignore inside the staged build context.
$ignoreSource = Join-Path $repoRoot "jobs/Dockerfile.dockerignore"
Copy-Item -LiteralPath $ignoreSource -Destination (Join-Path $bundleRoot ".dockerignore")
Copy-Item -LiteralPath $ignoreSource -Destination (Join-Path $bundleRoot ".gcloudignore")

# Cloud Build expects Dockerfile at the root when using `gcloud builds submit --tag`.
Copy-Item -LiteralPath (Join-Path $repoRoot "jobs/Dockerfile") -Destination (Join-Path $bundleRoot "Dockerfile")

Write-Output "Cloud Run Jobs build bundle staged at $bundleRoot"

if ($Submit) {
    if (-not $ImageUri) {
        throw "Provide -ImageUri (e.g. us-east4-docker.pkg.dev/hackumass26/crumbs-jobs/crumbs-pipeline:latest) when using -Submit."
    }
    gcloud builds submit $bundleRoot --tag $ImageUri
    if ($LASTEXITCODE -ne 0) {
        throw "Cloud Build failed with exit code $LASTEXITCODE."
    }
}

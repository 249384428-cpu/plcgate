#Requires -Version 5.1
<#
.SYNOPSIS
    Prepare and optionally publish the plcgate repository to GitHub.

.DESCRIPTION
    Replaces the OWNER placeholder in tracked documents with the real GitHub
    user, runs the tests, creates the first commit and the v0.1.0 tag, then
    pushes to GitHub. Without -Push it only prepares the local repository and
    prints the commands to run.

.EXAMPLE
    .\scripts\publish.ps1 -GitHubUser yourname

.EXAMPLE
    .\scripts\publish.ps1 -GitHubUser yourname -Push
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$GitHubUser,
    [string]$Repo = "plcgate",
    [ValidateSet("public", "private")][string]$Visibility = "public",
    [switch]$NoTests,
    [switch]$Push
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$utf8 = New-Object System.Text.UTF8Encoding($false)

Push-Location $root
try {
    Write-Host "== rewriting OWNER placeholders =="
    $files = Get-ChildItem -Path $root -Recurse -File |
        Where-Object { $_.Extension -in ".md", ".toml", ".json", ".yml", ".yaml" } |
        Where-Object { $_.FullName -notmatch '\\\.venv\\|\\\.git\\' }
    $rewritten = 0
    foreach ($file in $files) {
        $text = [System.IO.File]::ReadAllText($file.FullName)
        if ($text.Contains("github.com/OWNER/plcgate")) {
            $text = $text.Replace("github.com/OWNER/plcgate", "github.com/$GitHubUser/$Repo")
            [System.IO.File]::WriteAllText($file.FullName, $text, $utf8)
            Write-Host ("  " + $file.FullName.Substring($root.Length + 1))
            $rewritten++
        }
    }
    Write-Host "  $rewritten file(s) updated"

    if (-not $NoTests) {
        Write-Host "== tests =="
        python -m unittest discover -s tests
        if ($LASTEXITCODE -ne 0) { throw "tests failed, not touching git" }
        $ruff = Get-Command ruff -ErrorAction SilentlyContinue
        if ($ruff) {
            ruff check src tests
            if ($LASTEXITCODE -ne 0) { throw "ruff failed" }
        } else {
            Write-Warning "ruff is not installed, skipping the lint gate"
        }
    }

    Write-Host "== git =="
    if (-not (Test-Path (Join-Path $root ".git"))) {
        git init -b main | Out-Null
        Write-Host "  initialised a new repository on main"
    }
    if (-not (git config user.name)) { git config user.name $GitHubUser }
    if (-not (git config user.email)) { git config user.email "$GitHubUser@users.noreply.github.com" }

    git add -A
    if (git status --porcelain) {
        git commit -m "plcgate 0.1.0" | Out-Null
        Write-Host "  committed the working tree"
    } else {
        Write-Host "  nothing to commit"
    }
    if (-not (git tag --list "v0.1.0")) {
        git tag -a v0.1.0 -m "plcgate 0.1.0"
        Write-Host "  tagged v0.1.0"
    }

    Write-Host ""
    Write-Host "Repository ready at $root"

    if (-not $Push) {
        Write-Host "Not pushing. Create the repository, then push:"
        Write-Host "  gh repo create $GitHubUser/$Repo --$Visibility --source . --remote origin --push"
        Write-Host "  git push --tags"
        Write-Host "Or create it in the browser, then:"
        Write-Host "  git remote add origin https://github.com/$GitHubUser/$Repo.git"
        Write-Host "  git push -u origin main; git push --tags"
        return
    }

    $remote = $null
    try { $remote = git remote get-url origin 2>$null } catch { $remote = $null }
    $gh = Get-Command gh -ErrorAction SilentlyContinue
    if ($gh) {
        gh auth status | Out-Null
        if (-not $remote) {
            gh repo create "$GitHubUser/$Repo" "--$Visibility" --source . --remote origin --push
        } else {
            git push -u origin main
        }
        git push --tags
    } else {
        if (-not $remote) {
            git remote add origin "https://github.com/$GitHubUser/$Repo.git"
        }
        Write-Host "gh is not installed, pushing over HTTPS (credentials required)"
        git push -u origin main
        git push --tags
    }

    Write-Host ""
    Write-Host "Done: https://github.com/$GitHubUser/$Repo"
    Write-Host "Suggested repository settings:"
    Write-Host "  description: Safety-gated MCP bridge for Modbus/PLC devices with a fault-injecting simulator"
    Write-Host "  topics: modbus, plc, scada, mcp, llm, industrial-automation, python, simulator, agent"
}
finally {
    Pop-Location
}

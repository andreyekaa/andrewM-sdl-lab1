$ErrorActionPreference = "Stop"

function Invoke-Docker {
    param(
        [Parameter(Mandatory = $true, ValueFromRemainingArguments = $true)]
        [string[]]$Arguments
    )

    & docker @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "docker $($Arguments -join ' ') failed with exit code $LASTEXITCODE"
    }
}

function Show-PingerStatus {
    param(
        [Parameter(Mandatory = $true)][string]$Title,
        [Parameter(Mandatory = $true)][int]$Tail
    )

    Write-Host $Title
    $logs = & docker compose logs --tail $Tail pinger
    if ($LASTEXITCODE -ne 0) {
        throw "docker compose logs --tail $Tail pinger failed with exit code $LASTEXITCODE"
    }
    $logs | Select-String -Pattern "OK: PostgreSQL|FAIL:" | ForEach-Object { $_.Line }
}

function Get-EnvValue {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$Default
    )

    $line = Get-Content .env | Where-Object { $_ -match "^$Name=" } | Select-Object -First 1
    if (-not $line) {
        return $Default
    }

    return ($line -split "=", 2)[1].Trim()
}

$mount = Get-EnvValue -Name "VAULT_KV_MOUNT" -Default "secret"
$secretName = Get-EnvValue -Name "VAULT_SECRET_NAME" -Default "postgres-pinger"
$dbUser = Get-EnvValue -Name "POSTGRES_USER" -Default "postgres"
$intervalRaw = Get-EnvValue -Name "PINGER_INTERVAL" -Default "5"
$interval = 5
[int]::TryParse($intervalRaw, [ref]$interval) | Out-Null

Invoke-Docker compose up -d --build
Start-Sleep -Seconds ($interval + 5)

Show-PingerStatus -Title "=== Correct secret: expected OK ===" -Tail 80

$badPassword = "wrong-password-for-demo"
$badSecretCommand = "VAULT_TOKEN=`$(tr -d '\r\n' < /run/secrets/vault_token) vault kv put '$mount/$secretName' username='$dbUser' password='$badPassword'"
Invoke-Docker compose exec -T vault /bin/sh -c $badSecretCommand
Start-Sleep -Seconds ($interval + 5)

Show-PingerStatus -Title "=== Wrong Vault password: expected FAIL: auth_failed ===" -Tail 120

Invoke-Docker compose up --force-recreate --no-deps vault-init
Start-Sleep -Seconds ($interval + 5)

Show-PingerStatus -Title "=== Restored secret: expected OK ===" -Tail 80

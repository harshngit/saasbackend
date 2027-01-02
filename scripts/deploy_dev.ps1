# Deploy or configure the DEV server ONLY: worker "crm-saas-backend-dev".
#
# The dev worker lives in the SAME Cloudflare account as production (crm-saas-backend) and
# the bsmart workers (bsmart-backend, bsmart-backend-dev). An account check cannot tell them
# apart, so this script guards on the worker NAME instead. Before ANY wrangler command it:
#   1. refuses unless the current git branch is "dev";
#   2. refuses unless wrangler.dev.jsonc exists, parses it as JSON (comments stripped) and
#      requires its "name" to be exactly crm-saas-backend-dev (and never crm-saas-backend,
#      bsmart-backend or bsmart-backend-dev), plus the dev entry file, dev class, no routes,
#      no cron except the approved keep-warm (triggers.crons exactly ["*/20 3-14 * * *"], the
#      production schedule), no "env" sections, no MSG91 OTP / push configuration (WhatsApp: allowed vars only);
#   3. runs "npx wrangler whoami", prints the account and the worker name, and waits for
#      you to type DEV.
# Every wrangler command passes -c wrangler.dev.jsonc. The config path is fixed: the script
# cannot be pointed at the root wrangler.jsonc (production).
#
#   .\scripts\deploy_dev.ps1 -Check                 all guards + "wrangler deploy --dry-run" (nothing uploaded)
#   .\scripts\deploy_dev.ps1 -Secret DATABASE_URL   set one dev secret (value typed at a hidden prompt;
#                                                   for DATABASE_URL, $env:DEV_DB_USERNAME must be set)
#   .\scripts\deploy_dev.ps1 -GenerateSecret JWT_SECRET
#   .\scripts\deploy_dev.ps1 -GenerateSecret FIELD_ENCRYPTION_KEY [-ReplaceExisting]
#                                                   generate a random value and upload it; it is never
#                                                   shown, never on the clipboard or the command line.
#                                                   FIELD_ENCRYPTION_KEY is refused if it already exists,
#                                                   unless -ReplaceExisting (old encrypted data is lost)
#   .\scripts\deploy_dev.ps1 -DeleteSecret RAZORPAY_WEBHOOK_SECRET
#                                                   delete one dev secret (allowlist: webhook secret only);
#                                                   after DEV you type the secret's name again to confirm
#   .\scripts\deploy_dev.ps1 -ListSecrets           names of the dev worker's secrets
#   .\scripts\deploy_dev.ps1 -Deploy                deploy the committed code of branch "dev", then wait for /health
#   .\scripts\deploy_dev.ps1 -Deploy -AllowDirty    same, with uncommitted changes (tagged "-dirty")
#   .\scripts\deploy_dev.ps1 -Health                only GET /health and /docs on the dev URL (no wrangler)
#
# -Deploy writes .deploy-marker ("<tag> <time>", kept out of git through .git/info/exclude),
# so /health "build" shows the dev tag, and it waits until /health reports that build.
# If wrangler asks to import a configuration that "differs from remote", answer n.
param(
    [switch]$Check,
    [switch]$Deploy,
    [switch]$AllowDirty,
    [switch]$ListSecrets,
    [switch]$Health,
    [string]$Secret,
    [string]$GenerateSecret,
    [string]$DeleteSecret,
    [switch]$ReplaceExisting,
    [int]$HealthTimeoutSec = 300
)
# Guards use throw (always stops). Not $ErrorActionPreference = "Stop" globally: PowerShell
# 5.1 would treat wrangler's progress output on stderr as a failure.

# ---- Fixed values (deliberately not parameters) -------------------------------------------
$DevWorker = "crm-saas-backend-dev"
$DevClass = "CrmSaasBackendDev"
$DevMain = "worker/src/dev.js"
$DevUrl = "https://crm-saas-backend-dev.bsmart.workers.dev"
$DevBranch = "dev"
$Config = "wrangler.dev.jsonc"
# The ONE trigger dev may have: production's keep-warm schedule (wrangler.jsonc), approved for
# dev in commit 5de72d1. Anything else under "triggers" stops every mode.
$ApprovedDevCrons = @("*/20 3-14 * * *")
$ProtectedWorkers = @("crm-saas-backend", "bsmart-backend", "bsmart-backend-dev")
# A dev DATABASE_URL's username must equal $env:DEV_DB_USERNAME exactly (set in the shell;
# not secret, but kept out of the repo). Same rule as scripts/dev_db_guard.py.
$DevDbSchemes = @("postgresql", "postgres")
$SetDevDbUsernameHelp = 'In PowerShell: $env:DEV_DB_USERNAME = "<role username from PlanetScale Settings > Roles>"'
$DevBucket = "crm-saas-dev-files"
# Hosts of the production web app / API: a dev secret must never point at them.
$ProdHosts = @("crm-saas.asynk.in", "api.asynk.in", "crm-saas-backend.bsmart.workers.dev")

# Secrets the dev worker may have. Values are never printed. Not here on purpose:
# MSG91_OTP_* (no OTP SMS; MSG91_AUTH_KEY + MSG91_WHATSAPP_NUMBER are allowed for WhatsApp,
# 2026-12-30), FIREBASE_* (no push), SMTP_* / EMAIL_* (no real email;
# EXPOSE_RESET_TOKEN=true instead), and everything set as a plain var in wrangler.dev.jsonc
# (a name cannot be both a var and a secret).
$AllowedSecrets = @(
    "DATABASE_URL", "JWT_SECRET", "FIELD_ENCRYPTION_KEY",
    "FRONTEND_URL", "FRONTEND_RESET_URL",
    "SUPER_ADMIN_EMAIL", "SUPER_ADMIN_PASSWORD", "SUPER_ADMIN_NAME",
    "R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME",
    "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET",
    "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REDIRECT_URI",
    "CLIENT_IP_HEADER", "LOG_LEVEL",
    "MSG91_AUTH_KEY", "MSG91_WHATSAPP_NUMBER",
    # DEV safety net: comma-separated numbers customer WhatsApp may go to (client points 1229).
    "WHATSAPP_TEST_ALLOWLIST"
)
$ForbiddenSecretPrefixes = @("MSG91_", "FIREBASE_", "WHATSAPP_", "PUSH_")
# Secrets -GenerateSecret may create. Formats: see New-DevSecretValue.
$GeneratableSecrets = @("JWT_SECRET", "FIELD_ENCRYPTION_KEY")
# Secrets -DeleteSecret may remove. Deliberately tiny: deleting DATABASE_URL, JWT_SECRET,
# FIELD_ENCRYPTION_KEY or R2_* would break dev or lose encrypted data.
$DeletableSecrets = @("RAZORPAY_WEBHOOK_SECRET")
# Names that must not appear anywhere in the parsed wrangler.dev.jsonc (vars, bindings, ...).
$ForbiddenConfigPrefixes = @("MSG91_", "FIREBASE_", "WHATSAPP_")
# Customer WhatsApp on dev (2026-12-30): these plain vars only (templates, as production).
$AllowedConfigNames = @("WHATSAPP_ENABLED", "MSG91_WA_NAMESPACE", "MSG91_WA_LANGUAGE",
    "MSG91_WA_INVOICE_TEMPLATE", "MSG91_WA_INVOICE_BODY_VARS",
    "MSG91_WA_RECEIPT_TEMPLATE", "MSG91_WA_RECEIPT_BODY_VARS",
    "MSG91_WA_BILL_TEMPLATE", "MSG91_WA_BILL_BODY_VARS")

Set-Location (Split-Path -Parent $PSScriptRoot)

# ---- Helpers ------------------------------------------------------------------------------
function ConvertFrom-Jsonc([string]$Text) {
    # Strip // and /* */ comments outside strings, then trailing commas, then parse as JSON.
    $sb = New-Object System.Text.StringBuilder
    $i = 0; $n = $Text.Length; $inString = $false
    while ($i -lt $n) {
        $c = $Text[$i]
        if ($inString) {
            [void]$sb.Append($c)
            if ($c -eq [char]'\' -and $i + 1 -lt $n) { [void]$sb.Append($Text[$i + 1]); $i += 2; continue }
            if ($c -eq [char]'"') { $inString = $false }
            $i++; continue
        }
        if ($c -eq [char]'"') { $inString = $true; [void]$sb.Append($c); $i++; continue }
        if ($c -eq [char]'/' -and $i + 1 -lt $n -and $Text[$i + 1] -eq [char]'/') {
            while ($i -lt $n -and $Text[$i] -ne [char]"`n") { $i++ }
            continue
        }
        if ($c -eq [char]'/' -and $i + 1 -lt $n -and $Text[$i + 1] -eq [char]'*') {
            $end = $Text.IndexOf("*/", $i + 2)
            if ($end -lt 0) { throw "$Config has an unclosed /* comment. Stopping." }
            $i = $end + 2; continue
        }
        [void]$sb.Append($c); $i++
    }
    $json = [regex]::Replace($sb.ToString(), ',(\s*[}\]])', '$1')
    try { return ($json | ConvertFrom-Json) } catch { throw "$Config is not valid JSON(C): $($_.Exception.Message) Stopping." }
}

function Has-Property($Object, [string]$Name) {
    return ($null -ne $Object) -and ($Object.PSObject.Properties.Name -contains $Name)
}

function Assert-DevBranch {
    $current = (git rev-parse --abbrev-ref HEAD 2>$null)
    if (-not $current) { throw "Not a git checkout: cannot tell which branch is being used. Stopping." }
    if ($current -ne $DevBranch) { throw "On branch '$current'. The dev server is only touched from branch '$DevBranch'. Stopping." }
}

function Test-ForbiddenConfigName([string]$Name) {
    if ($AllowedConfigNames -ccontains $Name) { return $false }
    $upper = $Name.ToUpperInvariant()
    foreach ($p in $ForbiddenConfigPrefixes) { if ($upper.StartsWith($p)) { return $true } }
    return $false
}

function Find-ForbiddenConfigNames($Node, [string]$Path) {
    # Walks the PARSED config (comments are already gone): every property name and every
    # string value, at any depth -- vars, binding names, secret lists, anything wrangler reads.
    $found = @()
    if ($null -eq $Node) { return $found }
    if ($Node -is [string]) {
        if (Test-ForbiddenConfigName $Node) { $found += "$Path = '$Node'" }
        return $found
    }
    if ($Node -is [System.Management.Automation.PSCustomObject]) {
        foreach ($p in $Node.PSObject.Properties) {
            $child = if ($Path) { "$Path.$($p.Name)" } else { $p.Name }
            if (Test-ForbiddenConfigName $p.Name) { $found += $child }
            $found += @(Find-ForbiddenConfigNames $p.Value $child)
        }
        return $found
    }
    if ($Node -is [System.Collections.IEnumerable]) {
        $i = 0
        foreach ($item in $Node) { $found += @(Find-ForbiddenConfigNames $item "$($Path)[$i]"); $i++ }
    }
    return $found
}

function Get-DevConfig {
    if (-not (Test-Path -LiteralPath $Config -PathType Leaf)) { throw "$Config not found in $(Get-Location). Stopping (never fall back to wrangler.jsonc)." }
    if ((Split-Path -Leaf (Resolve-Path -LiteralPath $Config)) -ne $Config) { throw "Unexpected config path. Stopping." }
    $cfg = ConvertFrom-Jsonc (Get-Content -LiteralPath $Config -Raw)
    Assert-DevConfigObject $cfg
    return $cfg
}

function Assert-DevTriggers($Triggers) {
    # Only the approved keep-warm cron: a "triggers" object with exactly one key, "crons",
    # whose list is exactly $ApprovedDevCrons. Any other trigger type, schedule, extra or
    # missing entry stops.
    $keys = @($Triggers.PSObject.Properties.Name)
    if ($keys.Count -ne 1 -or $keys[0] -cne "crons") { throw "$Config has triggers other than the approved keep-warm cron ($($keys -join ', ')). Stopping." }
    $crons = @($Triggers.crons | ForEach-Object { [string]$_ })
    if ($crons.Count -ne $ApprovedDevCrons.Count) { throw "$Config has $($crons.Count) cron(s); only the approved keep-warm '$($ApprovedDevCrons -join ', ')' is allowed. Stopping." }
    for ($i = 0; $i -lt $crons.Count; $i++) {
        if ($crons[$i] -cne $ApprovedDevCrons[$i]) { throw "$Config has cron '$($crons[$i])'; only the approved keep-warm '$($ApprovedDevCrons -join ', ')' is allowed. Stopping." }
    }
    Write-Host "Dev keep-warm cron present: $($ApprovedDevCrons -join ', ') UTC"
}

function Assert-DevConfigObject($cfg) {
    # Every check works on the parsed config only; comments in the file never matter.
    # The worker name, as wrangler reads it.
    $name = [string]$cfg.name
    if ($ProtectedWorkers -contains $name) { throw "$Config names the protected worker '$name'. Stopping: only '$DevWorker' may be touched." }
    if ($name -cne $DevWorker) { throw "$Config names worker '$name', not '$DevWorker'. Stopping." }

    # "env" sections can rename the worker with -e / CLOUDFLARE_ENV: not allowed here.
    if (Has-Property $cfg "env") { throw "$Config has an 'env' section (it could change the worker name). Stopping." }
    if ($cfg.main -ne $DevMain) { throw "$Config main is '$($cfg.main)', expected '$DevMain'. Stopping." }
    if ((Has-Property $cfg "routes") -or (Has-Property $cfg "route")) { throw "$Config has routes; dev uses only its workers.dev URL. Stopping." }
    if (Has-Property $cfg "triggers") { Assert-DevTriggers $cfg.triggers }
    if ($cfg.keep_vars -eq $true) { throw "$Config has keep_vars true; dev must set exactly its own vars. Stopping." }

    foreach ($c in @($cfg.containers)) {
        if ($c.class_name -cne $DevClass) { throw "$Config container class is '$($c.class_name)', expected '$DevClass'. Stopping." }
    }
    $bindings = @($cfg.durable_objects.bindings)
    if ($bindings.Count -lt 1) { throw "$Config has no Durable Object binding. Stopping." }
    foreach ($b in $bindings) {
        if ($b.class_name -cne $DevClass) { throw "$Config Durable Object binding uses class '$($b.class_name)', expected '$DevClass'. Stopping." }
        if (Has-Property $b "script_name") { throw "$Config binds a Durable Object of another worker (script_name). Stopping." }
    }

    # No MSG91 OTP / Firebase configuration on dev; WhatsApp only through $AllowedConfigNames.
    $forbidden = @(Find-ForbiddenConfigNames $cfg "")
    if ($forbidden.Count -gt 0) { throw "$Config configures MSG91 / Firebase / WhatsApp, which dev never uses: $($forbidden -join '; '). Stopping." }
    $vars = $cfg.vars
    if (@("true", "false") -cnotcontains [string]$vars.WHATSAPP_ENABLED) { throw "WHATSAPP_ENABLED must be ""true"" or ""false"" on dev. Stopping." }
    if ([string]$vars.PUSH_NOTIFICATIONS_ENABLED -ne "false") { throw "PUSH_NOTIFICATIONS_ENABLED must be ""false"" on dev. Stopping." }
    if ([string]$vars.PUBLIC_BASE_URL -ne $DevUrl) { throw "PUBLIC_BASE_URL must be $DevUrl. Stopping." }
}

function Confirm-DevTarget($Cfg) {
    Write-Host "Checking the Cloudflare login (npx wrangler whoami -c $Config) ..."
    $who = (& npx wrangler whoami -c $Config) | Out-String
    if ($LASTEXITCODE -ne 0) { throw "wrangler whoami failed (exit $LASTEXITCODE). Run 'npx wrangler login' first. Stopping." }
    $accountId = [string]$Cfg.account_id
    $accountLine = $null
    if ($accountId) {
        $accountLine = ($who -split "`r?`n" | Where-Object { $_ -match [regex]::Escape($accountId) } | Select-Object -First 1)
        if (-not $accountLine) { throw "The account_id in $Config is not one of the accounts this login can see. Stopping." }
    }
    Write-Host ""
    Write-Host "=================================================================="
    if ($accountLine) { Write-Host "Account : $(($accountLine -replace '[\u2502|]', ' ').Trim())" }
    else { Write-Host "Account : (no account_id in $Config; wrangler will use the login's account)"; Write-Host $who }
    Write-Host "Worker  : $DevWorker   (config: $Config)"
    Write-Host "URL     : $DevUrl"
    Write-Host "Never   : $($ProtectedWorkers -join ', ')"
    Write-Host "=================================================================="
    $answer = Read-Host "Type DEV to continue"
    if ($answer -cne "DEV") { throw "Stopped: you did not type DEV." }
}

function Test-DevHealth {
    foreach ($path in "/health", "/docs") {
        try {
            $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 60 -Uri "$DevUrl$path"
            $body = if ($path -eq "/health") { $r.Content } else { "(page, $($r.Content.Length) bytes)" }
            Write-Host "GET $path -> $($r.StatusCode) $body"
        } catch {
            Write-Host "GET $path -> FAILED: $($_.Exception.Message)"
        }
    }
}

function Get-DevDbUsername {
    $u = [string]$env:DEV_DB_USERNAME
    if (-not $u.Trim()) { throw "DEV_DB_USERNAME is not set in this shell (or is empty). $SetDevDbUsernameHelp" }
    return $u.Trim()
}

function Get-DevDatabaseUrlProblem([string]$Url, [string]$DevUsername) {
    # Returns $null if $Url is the dev database, else a message holding no part of the URL.
    # Parsed like Python's urlsplit: authority = text after "scheme://" up to the first / ? #;
    # userinfo = authority up to its LAST "@"; username = userinfo up to its first ":".
    $m = [regex]::Match($Url.Trim(), '^(?<scheme>[A-Za-z][A-Za-z0-9+.\-]*)://(?<authority>[^/?#]*)')
    if (-not $m.Success) { return "DATABASE_URL must start with postgresql:// or postgres://." }
    if ($DevDbSchemes -cnotcontains $m.Groups['scheme'].Value.ToLowerInvariant()) {
        return "DATABASE_URL must start with postgresql:// or postgres://."
    }
    $authority = $m.Groups['authority'].Value
    $at = $authority.LastIndexOf('@')
    if ($at -lt 0) { return "DATABASE_URL has no username." }
    $userinfo = $authority.Substring(0, $at)
    $colon = $userinfo.IndexOf(':')
    $rawUser = if ($colon -ge 0) { $userinfo.Substring(0, $colon) } else { $userinfo }
    try { $user = [System.Uri]::UnescapeDataString($rawUser) } catch { return "DATABASE_URL's username could not be decoded." }
    if ($user -cne $DevUsername) { return "DATABASE_URL's username does not match DEV_DB_USERNAME." }
    return $null
}

function New-SecureRandomBytes([int]$Count) {
    # Cryptographically secure RNG (Windows PowerShell 5.1 and PowerShell 7).
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $bytes = New-Object byte[] $Count
        $rng.GetBytes($bytes)
        return , $bytes
    } finally { $rng.Dispose() }
}

function ConvertTo-UrlSafeBase64([byte[]]$Bytes, [bool]$Padding) {
    $s = [Convert]::ToBase64String($Bytes).Replace('+', '-').Replace('/', '_')
    if (-not $Padding) { $s = $s.TrimEnd('=') }
    return $s
}

function New-DevSecretValue([string]$Name) {
    # JWT_SECRET: 48 random bytes, url-safe base64 without padding (64 chars); used as the
    #   HS256 key (app/core/security.py).
    # FIELD_ENCRYPTION_KEY: a Fernet key, exactly as cryptography's Fernet.generate_key() makes
    #   it: 32 random bytes, url-safe base64 WITH padding (44 chars). The app passes it to
    #   Fernet(...) (app/core/encryption.py), which needs exactly that.
    switch -CaseSensitive ($Name) {
        "JWT_SECRET" { $n = 48; $pad = $false; $len = 64 }
        "FIELD_ENCRYPTION_KEY" { $n = 32; $pad = $true; $len = 44 }
        default { throw "'$Name' cannot be generated. Allowed: $($GeneratableSecrets -join ', ')." }
    }
    $bytes = New-SecureRandomBytes $n
    try { $value = ConvertTo-UrlSafeBase64 $bytes $pad } finally { [Array]::Clear($bytes, 0, $bytes.Length) }
    if ($value.Length -ne $len -or $value -cnotmatch '^[A-Za-z0-9_-]+=*$') { throw "Generated $Name has the wrong format. Nothing was set." }
    return $value
}

function Resolve-CmdExe {
    # Full path of cmd.exe. $env:ComSpec is not always set (it was empty in one shell), so
    # it is only one of the candidates.
    $candidates = @($env:ComSpec, "$env:SystemRoot\System32\cmd.exe", "$env:windir\System32\cmd.exe")
    foreach ($c in $candidates) { if ($c -and (Test-Path -LiteralPath $c -PathType Leaf)) { return (Resolve-Path -LiteralPath $c).Path } }
    $cmd = Get-Command cmd.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd -and $cmd.Source) { return $cmd.Source }
    throw "cmd.exe was not found (ComSpec, SystemRoot\System32, PATH). Nothing was sent."
}

function Resolve-AppPath([string]$Name) {
    # Full path of an application on PATH, e.g. npx.cmd or node.exe (never a .ps1 shim).
    $cmd = Get-Command $Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd -and $cmd.Source -and (Test-Path -LiteralPath $cmd.Source -PathType Leaf)) { return $cmd.Source }
    $where = @(& where.exe $Name 2>$null) | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) } | Select-Object -First 1
    if ($where) { return [string]$where }
    throw "$Name was not found on PATH. Install Node.js (it provides $Name) or open a new shell after installing it. Nothing was sent."
}

function Invoke-WithStdin([string]$ExePath, [string]$Arguments, [string]$Value) {
    # Runs "$ExePath $Arguments" through cmd.exe (so a .cmd such as npx.cmd works) and writes
    # EXACTLY the bytes of $Value to its stdin: no newline, no BOM. "$Value | npx ..." would
    # add CR LF, and "wrangler secret put" stores stdin as is, so the newline would become
    # part of the secret. stdout/stderr are not redirected: the output shows in the console.
    # Returns the exit code (an int). The value is never on the command line, in the
    # environment or printed. $ExePath and $Arguments must not contain secrets.
    if (-not $ExePath -or -not (Test-Path -LiteralPath $ExePath -PathType Leaf)) { throw "Program not found: '$ExePath'. Nothing was sent." }
    $cmdExe = Resolve-CmdExe
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $cmdExe
    # /s: cmd removes only the outermost quotes, so the quoted program path (which may
    # contain spaces, e.g. C:\Program Files\nodejs\npx.cmd) survives.
    $psi.Arguments = "/d /s /c `"`"$ExePath`" $Arguments`""
    $psi.UseShellExecute = $false
    $psi.RedirectStandardInput = $true
    $psi.WorkingDirectory = (Get-Location).Path
    if (-not $psi.FileName) { throw "Internal error: no program to start (cmd.exe path is empty). Nothing was sent." }

    $bytes = [System.Text.Encoding]::UTF8.GetBytes($Value)
    $p = $null
    # .NET Framework writes Console.InputEncoding's BOM into a redirected stdin. Use UTF-8
    # without BOM while the process starts, then restore.
    $oldEncoding = $null
    try { $oldEncoding = [Console]::InputEncoding; [Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false) } catch { $oldEncoding = $null }
    try {
        try { $p = [System.Diagnostics.Process]::Start($psi) }
        catch {
            $why = if ($_.Exception.InnerException) { $_.Exception.InnerException.Message } else { $_.Exception.Message }
            throw "Could not start '$cmdExe' to run '$ExePath': $why Nothing was sent."
        }
        finally { if ($oldEncoding) { try { [Console]::InputEncoding = $oldEncoding } catch { } } }
        if (-not $p) { throw "Could not start '$cmdExe' to run '$ExePath' (no process). Nothing was sent." }
        $stream = $p.StandardInput.BaseStream
        $stream.Write($bytes, 0, $bytes.Length)
        $stream.Flush()
        $p.StandardInput.Close()
        $p.WaitForExit()
        return [int]$p.ExitCode
    } finally {
        [Array]::Clear($bytes, 0, $bytes.Length)
        if ($p) { $p.Dispose() }
    }
}

function Send-DevSecret([string]$Name, [string]$Value) {
    # $Name is always from $AllowedSecrets, so it is safe on the command line.
    $npx = Resolve-AppPath "npx.cmd"
    Write-Host "Sending $Name to wrangler on stdin ($npx wrangler secret put $Name -c $Config) ..."
    $code = Invoke-WithStdin $npx "wrangler secret put $Name -c $Config" $Value
    Write-Host "wrangler secret put $Name exit code: $code"
    return $code
}

function Test-DevSecretExists([string]$Name) {
    # Names only; wrangler never lists values. Throws if the list cannot be read.
    $list = (& npx wrangler secret list -c $Config) | Out-String
    if ($LASTEXITCODE -ne 0) { throw "wrangler secret list failed (exit $LASTEXITCODE), so it is unknown whether $Name exists. Nothing was set." }
    return ($list -cmatch "(?<![A-Za-z0-9_])$([regex]::Escape($Name))(?![A-Za-z0-9_])")
}

function Assert-DevSecretValue([string]$Name, [string]$Value) {
    # Never print $Value. Refuse values that look like production.
    if (-not $Value) { throw "Empty value. Nothing was set." }
    if ($Value -match "crm_backend") { throw "The value contains 'crm_backend' (the production database role). Nothing was set." }
    if ($Value -match "rzp_live_") { throw "The value contains a Razorpay LIVE key. Dev uses TEST keys only. Nothing was set." }
    foreach ($h in $ProdHosts) {
        if ($Value -match [regex]::Escape($h)) { throw "The value points at production ($h). Nothing was set." }
    }
    switch ($Name) {
        "DATABASE_URL" {
            # Same rule as scripts/dev_db_guard.py ("crm_backend" was refused above for every value).
            $problem = Get-DevDatabaseUrlProblem $Value (Get-DevDbUsername)
            if ($problem) { throw "$problem Nothing was set." }
            Write-Host "DATABASE_URL accepted: username matches DEV_DB_USERNAME."
        }
        "RAZORPAY_KEY_ID" {
            if (-not $Value.StartsWith("rzp_test_")) { throw "RAZORPAY_KEY_ID must be a TEST key (rzp_test_...). Nothing was set." }
        }
        "R2_BUCKET_NAME" {
            if ($Value -cne $DevBucket) { throw "R2_BUCKET_NAME must be '$DevBucket'. Nothing was set." }
        }
    }
}

# ---- Modes --------------------------------------------------------------------------------
$modes = @($Check, $Deploy, $ListSecrets, $Health, [bool]$Secret, [bool]$GenerateSecret, [bool]$DeleteSecret) | Where-Object { $_ }
if (@($modes).Count -ne 1) { Write-Host "Use exactly one of: -Check, -Secret NAME, -GenerateSecret NAME, -DeleteSecret NAME, -ListSecrets, -Deploy, -Health."; exit 1 }
if ($ReplaceExisting -and $GenerateSecret -cne "FIELD_ENCRYPTION_KEY") { Write-Host "-ReplaceExisting is only for -GenerateSecret FIELD_ENCRYPTION_KEY."; exit 1 }

if ($Health) { Test-DevHealth; exit 0 }   # plain HTTPS GETs to the dev URL; no wrangler

# Every mode below runs wrangler: all guards first.
Assert-DevBranch
$cfg = Get-DevConfig

if ($Secret) {
    # Name checks first, before any login check or prompt.
    foreach ($p in $ForbiddenSecretPrefixes) {
        if ($Secret.StartsWith($p) -and $AllowedSecrets -cnotcontains $Secret) { throw "'$Secret' is not allowed on dev ($($p)* is never configured on dev). Stopping." }
    }
    if ($AllowedSecrets -cnotcontains $Secret) { throw "'$Secret' is not an allowed dev secret. Allowed: $($AllowedSecrets -join ', ')." }
    if (Has-Property $cfg.vars $Secret) { throw "'$Secret' is a plain var in $Config; change it there, not as a secret. Stopping." }
    # Checked before the prompt, so the URL is not typed in vain.
    if ($Secret -ceq "DATABASE_URL") { [void](Get-DevDbUsername) }
}
if ($GenerateSecret) {
    if ($GeneratableSecrets -cnotcontains $GenerateSecret) { throw "-GenerateSecret only accepts: $($GeneratableSecrets -join ', '). Stopping." }
    if ($AllowedSecrets -cnotcontains $GenerateSecret) { throw "'$GenerateSecret' is not an allowed dev secret. Stopping." }
    if (Has-Property $cfg.vars $GenerateSecret) { throw "'$GenerateSecret' is a plain var in $Config; remove it there first. Stopping." }
}
if ($DeleteSecret) {
    # Name check first, before any login check or prompt.
    if ($DeletableSecrets -cnotcontains $DeleteSecret) { throw "-DeleteSecret only accepts: $($DeletableSecrets -join ', '). '$DeleteSecret' is refused. Stopping." }
}

Confirm-DevTarget $cfg

if ($DeleteSecret) {
    Write-Host "Checking whether $DeleteSecret exists (npx wrangler secret list -c $Config) ..."
    if (-not (Test-DevSecretExists $DeleteSecret)) { Write-Host "$DeleteSecret is not set on $DevWorker. Nothing to delete."; exit 0 }
    # wrangler's own prompt defaults to YES (Enter deletes), so ask here instead, explicitly.
    $answer = Read-Host "Delete $DeleteSecret from $DevWorker? Type the secret name to confirm"
    if ($answer -cne $DeleteSecret) { throw "Stopped: you did not type $DeleteSecret. Nothing was deleted." }
    # wrangler has no --force flag. With stdin a pipe (not a terminal) it does not prompt and
    # uses its non-interactive answer "yes"; the confirmation above is the real one. Nothing
    # secret is sent: stdin is empty.
    $npx = Resolve-AppPath "npx.cmd"
    $code = Invoke-WithStdin $npx "wrangler secret delete $DeleteSecret -c $Config" ""
    if ($code -ne 0) { Write-Host "FAILED: wrangler secret delete $DeleteSecret exited with $code."; exit $code }
    Write-Host "Deleted $DeleteSecret from $DevWorker. Check with: .\scripts\deploy_dev.ps1 -ListSecrets"
    exit 0
}

if ($GenerateSecret) {
    if ($GenerateSecret -ceq "FIELD_ENCRYPTION_KEY") {
        Write-Host "Checking whether FIELD_ENCRYPTION_KEY already exists (npx wrangler secret list -c $Config) ..."
        if (Test-DevSecretExists "FIELD_ENCRYPTION_KEY") {
            if (-not $ReplaceExisting) {
                throw "FIELD_ENCRYPTION_KEY already exists on $DevWorker. Replacing it makes everything encrypted with the old key unreadable. Nothing was set. Pass -ReplaceExisting only if you accept that."
            }
            Write-Host "FIELD_ENCRYPTION_KEY exists and -ReplaceExisting was given: data encrypted with the old key will be unreadable."
        }
    }
    # JWT_SECRET may be replaced freely: it only logs everyone out.
    $value = New-DevSecretValue $GenerateSecret
    try {
        $chars = $value.Length
        $code = Send-DevSecret $GenerateSecret $value
    } finally { $value = $null }
    if ($code -ne 0) { Write-Host "FAILED: wrangler secret put $GenerateSecret exited with $code. The generated value was discarded."; exit $code }
    Write-Host "Generated and uploaded $GenerateSecret ($chars chars)"
    exit 0
}

if ($Secret) {
    $secure = Read-Host "Value for $Secret on $DevWorker (hidden)" -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try {
        $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
        Assert-DevSecretValue $Secret $plain
        # Sent to wrangler on stdin (exact bytes, no added newline), so it never appears on
        # the command line or the screen.
        $code = Send-DevSecret $Secret $plain
    } finally {
        $plain = $null
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
    exit $code
}

if ($ListSecrets) { & npx wrangler secret list -c $Config; exit $LASTEXITCODE }

# CORS_ORIGINS must be filled in and must not name a production domain.
$corsProblem = $null
$cors = [string]$cfg.vars.CORS_ORIGINS
if ($cors -match "PLACEHOLDER") { $corsProblem = "CORS_ORIGINS in $Config is still a PLACEHOLDER." }
elseif ($cors -match "asynk\.in") { $corsProblem = "CORS_ORIGINS in $Config names a production domain (asynk.in)." }

if ($Check) {
    # All guards above have run (branch, parsed config, whoami + typed DEV). Dry run only:
    # wrangler builds the bundle into .wrangler-dev-dryrun and uploads nothing.
    if ($corsProblem) { Write-Host "Note: $corsProblem -Deploy will refuse." }
    & npx wrangler deploy -c $Config --dry-run --outdir .wrangler-dev-dryrun
    exit $LASTEXITCODE
}

if ($Deploy) {
    if ($corsProblem) { throw "$corsProblem Stopping." }
    $commit = (git rev-parse --short HEAD 2>$null)
    if (-not $commit) { throw "Not a git checkout: cannot tell which code is being deployed." }
    # Keep the marker out of git, as the production script does, so it never makes the tree dirty.
    $exclude = ".git/info/exclude"
    if (-not (Select-String -Path $exclude -Pattern "^\.deploy-marker$" -Quiet -ErrorAction SilentlyContinue)) {
        Add-Content -Path $exclude -Value ".deploy-marker"
    }
    $dirty = (git status --porcelain 2>$null)
    if ($dirty -and -not $AllowDirty) { throw "Uncommitted changes. Commit them locally first, or pass -AllowDirty." }
    $tag = "dev-$commit" + $(if ($dirty) { "-dirty" } else { "" })
    # /health reads the first word of /app/.deploy-marker before BUILD_TAG, so a stale marker
    # would show the wrong build: write it fresh every time.
    Set-Content -Path ".deploy-marker" -Value "$tag $(Get-Date -Format 'yyyyMMdd-HHmmss')" -Encoding ascii
    Write-Host "Deploying $DevWorker (dev), build $tag. Not touched: $($ProtectedWorkers -join ', ')."
    Write-Host "If wrangler asks to import a configuration that differs from remote, answer n."
    & npx wrangler deploy -c $Config --containers-rollout immediate --var "BUILD_TAG:$tag"
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    Write-Host "Waiting for $DevUrl/health to report build $tag (up to $HealthTimeoutSec s)..."
    $deadline = (Get-Date).AddSeconds($HealthTimeoutSec)
    $ok = $false
    while ((Get-Date) -lt $deadline) {
        try {
            $h = Invoke-RestMethod -TimeoutSec 60 -Uri "$DevUrl/health"
            Write-Host "  build=$($h.build) database=$($h.database)"
            if ($h.build -eq $tag -and $h.database -eq "ok") { $ok = $true; break }
        } catch {
            Write-Host "  not ready: $($_.Exception.Message)"
        }
        Start-Sleep -Seconds 15
    }
    Test-DevHealth
    if (-not $ok) { Write-Host "FAILED: /health did not report build $tag with database ok in $HealthTimeoutSec s."; exit 1 }
    Write-Host "OK: dev runs build $tag."
    exit 0
}

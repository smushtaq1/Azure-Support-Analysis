<#
.SYNOPSIS
  Deploys (or updates) the monthly Azure support ticket report job.

.DESCRIPTION
  Idempotent. Creates in the resource group:
    - user-assigned managed identity     (job identity)
    - private StorageV2 account + container (reports; Entra ID access only)
    - Automation account with a Python 3.10 runtime environment, the runbook and a schedule
      (first Tuesday of every month, 09:00 America/Chicago)
  Grants the identity Reader on the subscriptions you can administer in the home tenant and Storage Blob Data
  Contributor on the storage account, and grants you Storage Blob Data Reader so you can open the reports.
  Creates a multi-tenant app registration with a federated credential that trusts the identity, so the job can
  read tickets in other tenants once an admin there adds the app and grants it Reader.

  Requires Azure CLI signed in (az login) as an Owner / User Access Administrator of the target subscription.

.EXAMPLE
  .\deploy.ps1            # deploy or update
  .\deploy.ps1 -RunNow    # deploy, then start a job for the previous month and wait for it
#>
[CmdletBinding()]
param(
    [string]$SubscriptionId = 'f29d2791-b1d7-4781-8f09-08903ccdd5b5',
    [string]$ResourceGroup = 'nv-wus-navitaire-azresourcemonitor-rg',
    [string]$Location = 'westus',
    [string]$HomeTenant = 'e473d3aa-de23-4825-8c89-799a719cbe9b',
    [string[]]$OtherTenants = @('df722068-5fa4-4ebb-9e7f-1aa5ffa6b96f'),
    [string]$IdentityName = 'nv-wus-supportreport-id',
    [string]$StorageAccount = 'nvwussupportreports',
    [string]$Container = 'support-ticket-reports',
    [string]$AutomationAccount = 'nv-wus-supportreport-aa',
    [string]$RuntimeEnvironment = 'Python310-SupportReport',
    [string]$RunbookName = 'Monthly-Support-Ticket-Report',
    [string]$ScheduleName = 'First-Tuesday-0900-Central',
    [string]$ScheduleStart = '2027-01-05T09:00:00-06:00',
    [string]$AppName = 'Navitaire Support Ticket Report (cross-tenant reader)',
    [int]$LookbackMonths = 12,
    [switch]$RunNow
)
$ErrorActionPreference = 'Stop'
$arm = 'https://management.azure.com'
$rgId = "/subscriptions/$SubscriptionId/resourceGroups/$ResourceGroup"
$roles = @{
    Reader                      = 'acdd72a7-3385-48ef-bd42-f606fba81ae7'
    StorageBlobDataContributor  = 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
    StorageBlobDataReader       = '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'
}

$script:tokens = @{}
function Get-Token([string]$Tenant = $HomeTenant, [string]$Resource = "$arm/") {
    $key = "$Tenant|$Resource"
    $cached = $script:tokens[$key]
    if ($cached -and $cached.Expires -gt (Get-Date).AddMinutes(5)) { return $cached.Token }
    for ($i = 0; $i -lt 5; $i++) {
        $raw = az account get-access-token --tenant $Tenant --resource $Resource -o json --only-show-errors 2>$null
        if ($LASTEXITCODE -eq 0 -and $raw) {
            $data = $raw | ConvertFrom-Json
            $script:tokens[$key] = @{ Token = $data.accessToken; Expires = (Get-Date).AddMinutes(30) }
            return $data.accessToken
        }
        Start-Sleep -Seconds 3
    }
    throw "Could not get a token for $Resource in tenant $Tenant. Run az login."
}

# ARM / Graph call with retries for throttling and network resets. Returns @{Status; Body}.
function Invoke-Api {
    param([string]$Method, [string]$Uri, $Body, [string]$Tenant = $HomeTenant, [string]$Resource = "$arm/",
          [string]$ContentType = 'application/json', [int[]]$Ok = @(200, 201, 202, 204))
    $payload = if ($null -eq $Body) { $null } elseif ($Body -is [string]) { $Body } else { $Body | ConvertTo-Json -Depth 20 -Compress }
    for ($i = 0; $i -lt 8; $i++) {
        try {
            $headers = @{ Authorization = 'Bearer ' + (Get-Token $Tenant $Resource) }
            $response = Invoke-WebRequest -Method $Method -Uri $Uri -Headers $headers -Body $payload `
                -ContentType $ContentType -SkipHttpErrorCheck -UseBasicParsing -TimeoutSec 120
            $status = [int]$response.StatusCode
            $content = if ($response.Content -is [byte[]]) { [Text.Encoding]::UTF8.GetString($response.Content) } else { $response.Content }
            $json = $null
            if ($content) { try { $json = $content | ConvertFrom-Json -Depth 50 } catch { } }
            if ($status -in 429, 500, 502, 503, 504) { Start-Sleep -Seconds ([Math]::Min(60, 3 * ($i + 1))); continue }
            if ($Ok -notcontains $status) {
                return [pscustomobject]@{ Status = $status; Body = $json; Text = $content; Failed = $true }
            }
            return [pscustomobject]@{ Status = $status; Body = $json; Text = $content; Failed = $false }
        } catch {
            if ($i -eq 7) { throw }
            Start-Sleep -Seconds ([Math]::Min(30, 2 * ($i + 1)))
        }
    }
    throw "Too many retries for $Method $Uri"
}

function Assert-Ok($Result, [string]$What) {
    if ($Result.Failed) { throw "$What failed (HTTP $($Result.Status)): $($Result.Text)" }
    $Result.Body
}

function Wait-Provisioned([string]$Uri) {
    for ($i = 0; $i -lt 60; $i++) {
        $r = Invoke-Api GET $Uri -Ok 200, 404
        $state = $r.Body.properties.provisioningState
        if ($r.Status -eq 200 -and ($null -eq $state -or $state -eq 'Succeeded')) { return $r.Body }
        if ($state -eq 'Failed') { throw "Provisioning failed: $Uri" }
        Start-Sleep -Seconds 5
    }
    throw "Timed out waiting for $Uri"
}

function Grant-Role([string]$Scope, [string]$RoleId, [string]$PrincipalId, [string]$PrincipalType, [string]$Tenant = $HomeTenant) {
    $body = @{ properties = @{ roleDefinitionId = "$Scope/providers/Microsoft.Authorization/roleDefinitions/$RoleId"
                               principalId = $PrincipalId; principalType = $PrincipalType } }
    for ($i = 0; $i -lt 10; $i++) {
        $uri = "$arm$Scope/providers/Microsoft.Authorization/roleAssignments/$([guid]::NewGuid())?api-version=2022-04-01"
        $r = Invoke-Api PUT $uri $body -Tenant $Tenant -Ok 200, 201
        if (-not $r.Failed) { return 'granted' }
        if ($r.Text -match 'RoleAssignmentExists') { return 'already granted' }
        if ($r.Text -match 'PrincipalNotFound') { Start-Sleep -Seconds 10; continue }
        return "failed (HTTP $($r.Status) $($r.Body.error.code))"
    }
    'failed (principal not replicated yet; re-run deploy.ps1)'
}

Write-Host "== Resource group $ResourceGroup"
$rg = Assert-Ok (Invoke-Api GET "$arm$rgId`?api-version=2021-04-01") 'Read resource group'
$tags = @{}
if ($rg.tags) { $rg.tags.PSObject.Properties | ForEach-Object { $tags[$_.Name] = $_.Value } }
$tags['Description'] = 'Monthly Azure support ticket resolution report'

Write-Host "== Managed identity $IdentityName"
$idUri = "$arm$rgId/providers/Microsoft.ManagedIdentity/userAssignedIdentities/$IdentityName`?api-version=2023-01-31"
$identity = Assert-Ok (Invoke-Api PUT $idUri @{ location = $Location; tags = $tags } -Ok 200, 201) 'Create identity'
$principalId = $identity.properties.principalId
$clientId = $identity.properties.clientId
Write-Host "   principalId $principalId clientId $clientId"

Write-Host "== Storage account $StorageAccount"
$saId = "$rgId/providers/Microsoft.Storage/storageAccounts/$StorageAccount"
$saBody = @{ location = $Location; tags = $tags; kind = 'StorageV2'; sku = @{ name = 'Standard_LRS' }
             properties = @{ accessTier = 'Hot'; allowBlobPublicAccess = $false; allowSharedKeyAccess = $false
                             defaultToOAuthAuthentication = $true; minimumTlsVersion = 'TLS1_2'
                             supportsHttpsTrafficOnly = $true } }
$null = Assert-Ok (Invoke-Api PUT "$arm$saId`?api-version=2023-05-01" $saBody) 'Create storage account'
$null = Wait-Provisioned "$arm$saId`?api-version=2023-05-01"
$null = Assert-Ok (Invoke-Api PUT "$arm$saId/blobServices/default/containers/$Container`?api-version=2023-05-01" `
    @{ properties = @{ publicAccess = 'None' } } -Ok 200, 201) 'Create container'

Write-Host "== Role assignments"
$me = az ad signed-in-user show --query id -o tsv --only-show-errors
Write-Host "   Blob Data Contributor (identity): $(Grant-Role $saId $roles.StorageBlobDataContributor $principalId 'ServicePrincipal')"
Write-Host "   Blob Data Reader (you):           $(Grant-Role $saId $roles.StorageBlobDataReader $me 'User')"
$homeSubs = (Assert-Ok (Invoke-Api GET "$arm/subscriptions?api-version=2022-12-01") 'List subscriptions').value |
    Where-Object { $_.tenantId -eq $HomeTenant -and $_.state -eq 'Enabled' }
$readerGaps = @()
foreach ($sub in $homeSubs) {
    $result = Grant-Role "/subscriptions/$($sub.subscriptionId)" $roles.Reader $principalId 'ServicePrincipal'
    Write-Host "   Reader on $($sub.displayName): $result"
    if ($result -like 'failed*') { $readerGaps += $sub.displayName }
}

Write-Host "== Cross-tenant app registration"
$graph = 'https://graph.microsoft.com'
$apps = Assert-Ok (Invoke-Api GET "$graph/v1.0/applications?`$filter=displayName eq '$AppName'" -Resource "$graph/") 'Find app'
if ($apps.value.Count) { $app = $apps.value[0] } else {
    $app = Assert-Ok (Invoke-Api POST "$graph/v1.0/applications" @{ displayName = $AppName; signInAudience = 'AzureADMultipleOrgs'
        notes = "Used by Automation account $AutomationAccount (identity $IdentityName) to read support tickets." } `
        -Resource "$graph/") 'Create app'
    Start-Sleep -Seconds 10
}
$appClientId = $app.appId
$fics = Assert-Ok (Invoke-Api GET "$graph/v1.0/applications/$($app.id)/federatedIdentityCredentials" -Resource "$graph/") 'List federated credentials'
if (-not ($fics.value | Where-Object { $_.subject -eq $principalId })) {
    $null = Assert-Ok (Invoke-Api POST "$graph/v1.0/applications/$($app.id)/federatedIdentityCredentials" @{
        name = 'automation-managed-identity'; issuer = "https://login.microsoftonline.com/$HomeTenant/v2.0"
        subject = $principalId; audiences = @('api://AzureADTokenExchange')
        description = "Managed identity $IdentityName" } -Resource "$graph/" -Ok 200, 201) 'Create federated credential'
}
Write-Host "   App (client) id $appClientId"
$crossTenant = @{}
foreach ($tenant in $OtherTenants) {
    $status = 'admin action required'
    try {
        $sp = Invoke-Api GET "$graph/v1.0/servicePrincipals?`$filter=appId eq '$appClientId'" -Tenant $tenant -Resource "$graph/"
        if (-not $sp.Failed -and $sp.Body.value.Count) { $status = 'service principal exists' } else {
            $created = Invoke-Api POST "$graph/v1.0/servicePrincipals" @{ appId = $appClientId } -Tenant $tenant -Resource "$graph/" -Ok 200, 201
            $status = if ($created.Failed) { "service principal not created (HTTP $($created.Status) $($created.Body.error.code))" } else { 'service principal created' }
        }
    } catch { $status = "not reachable: $($_.Exception.Message)" }
    $crossTenant[$tenant] = $status
    Write-Host "   Tenant $tenant`: $status"
}

Write-Host "== Automation account $AutomationAccount"
$aaId = "$rgId/providers/Microsoft.Automation/automationAccounts/$AutomationAccount"
$identityId = "$rgId/providers/Microsoft.ManagedIdentity/userAssignedIdentities/$IdentityName"
$null = Assert-Ok (Invoke-Api PUT "$arm$aaId`?api-version=2023-11-01" @{
    location = $Location; tags = $tags
    identity = @{ type = 'UserAssigned'; userAssignedIdentities = @{ $identityId = @{} } }
    properties = @{ sku = @{ name = 'Basic' }; publicNetworkAccess = $true; disableLocalAuth = $true } } -Ok 200, 201) 'Create Automation account'
$null = Wait-Provisioned "$arm$aaId`?api-version=2023-11-01"

$envUri = "$arm$aaId/runtimeEnvironments/$RuntimeEnvironment`?api-version=2024-10-23"
$null = Assert-Ok (Invoke-Api PUT $envUri @{ location = $Location; properties = @{
    runtime = @{ language = 'Python'; version = '3.10' }; description = 'Python 3.10, standard library only' } } -Ok 200, 201) 'Create runtime environment'

Write-Host "== Runbook $RunbookName"
$config = [ordered]@{
    home_tenant = $HomeTenant
    tenants = @(@{ id = $HomeTenant; name = 'Navitaire Azure Active Directory' }) + @($OtherTenants | ForEach-Object { @{ id = $_; name = 'Navitaire' } })
    managed_identity_client_id = $clientId; cross_tenant_app_client_id = $appClientId
    storage_account = $StorageAccount; container = $Container; lookback_months = $LookbackMonths
} | ConvertTo-Json -Depth 5 -Compress
$source = Get-Content -Raw -Encoding utf8 (Join-Path $PSScriptRoot 'support_ticket_report.py')
$marker = "_RAW_CONFIG = r'''{}'''"
if (-not $source.Contains($marker)) { throw 'Config marker not found in support_ticket_report.py' }
$source = $source.Replace($marker, "_RAW_CONFIG = r'''$config'''")
$rbUri = "$arm$aaId/runbooks/$RunbookName"
$null = Assert-Ok (Invoke-Api PUT "$rbUri`?api-version=2024-10-23" @{ location = $Location; tags = $tags; properties = @{
    runbookType = 'Python'; runtimeEnvironment = $RuntimeEnvironment; logProgress = $false; logVerbose = $false
    description = 'Monthly Azure support ticket resolution report. Source: Azure-Support-Analysis/monthly-report' } } -Ok 200, 201) 'Create runbook'
$null = Assert-Ok (Invoke-Api PUT "$rbUri/draft/content?api-version=2024-10-23" $source -ContentType 'text/powershell' -Ok 200, 201, 202) 'Upload runbook'
$null = Assert-Ok (Invoke-Api POST "$rbUri/publish?api-version=2024-10-23" $null -Ok 200, 202) 'Publish runbook'

Write-Host "== Schedule $ScheduleName (first Tuesday, 09:00 America/Chicago)"
$scheduleUri = "$arm$aaId/schedules/$ScheduleName`?api-version=2023-11-01"
$existing = Invoke-Api GET $scheduleUri -Ok 200, 404
if ($existing.Status -eq 200 -and $existing.Text -match '"startTime":"([^"]+)"' -and
    [DateTimeOffset]::Parse($Matches[1]) -ne [DateTimeOffset]::Parse($ScheduleStart)) {
    # Schedule start times cannot be changed in place; deleting also removes the runbook link, recreated below.
    $null = Assert-Ok (Invoke-Api DELETE $scheduleUri -Ok 200, 204) 'Delete outdated schedule'
}
$null = Assert-Ok (Invoke-Api PUT $scheduleUri @{ name = $ScheduleName; properties = @{
    description = 'First Tuesday of each month at 09:00 Central'; startTime = $ScheduleStart; timeZone = 'America/Chicago'
    frequency = 'Month'; interval = 1; advancedSchedule = @{ monthlyOccurrences = @(@{ occurrence = 1; day = 'Tuesday' }) } } } -Ok 200, 201) 'Create schedule'
$links = (Assert-Ok (Invoke-Api GET "$arm$aaId/jobSchedules?api-version=2023-11-01") 'List job schedules').value
if (-not ($links | Where-Object { $_.properties.schedule.name -eq $ScheduleName -and $_.properties.runbook.name -eq $RunbookName })) {
    $null = Assert-Ok (Invoke-Api PUT "$arm$aaId/jobSchedules/$([guid]::NewGuid())?api-version=2023-11-01" @{ properties = @{
        schedule = @{ name = $ScheduleName }; runbook = @{ name = $RunbookName }; runOn = '' } } -Ok 200, 201) 'Link schedule'
}
$schedule = (Assert-Ok (Invoke-Api GET $scheduleUri) 'Read schedule')
$nextRun = if ($schedule -and ((Invoke-Api GET $scheduleUri).Text -match '"nextRun":"([^"]+)"')) { $Matches[1] } else { '?' }
Write-Host "   Next run: $nextRun ($($schedule.properties.timeZone))"

if ($RunNow) {
    Write-Host "== Test job"
    $jobId = [guid]::NewGuid()
    $null = Assert-Ok (Invoke-Api PUT "$arm$aaId/jobs/$jobId`?api-version=2023-11-01" @{ properties = @{ runbook = @{ name = $RunbookName } } } -Ok 200, 201) 'Start job'
    do {
        Start-Sleep -Seconds 20
        $job = (Assert-Ok (Invoke-Api GET "$arm$aaId/jobs/$jobId`?api-version=2023-11-01") 'Read job').properties
        Write-Host "   $(Get-Date -Format HH:mm:ss) $($job.status)"
    } while ($job.status -notin 'Completed', 'Failed', 'Stopped', 'Suspended')
    $output = Invoke-Api GET "$arm$aaId/jobs/$jobId/output?api-version=2023-11-01" -ContentType 'text/plain'
    Write-Host $output.Text
    $streams = (Invoke-Api GET "$arm$aaId/jobs/$jobId/streams?api-version=2023-11-01&`$filter=properties/streamType eq 'Error'").Body.value
    $streams | ForEach-Object { Write-Host "   ERROR: $($_.properties.summary)" }
    if ($job.status -ne 'Completed') { throw "Test job $jobId ended with status $($job.status)" }
}

Write-Host ''
Write-Host 'Deployment complete.'
Write-Host "Reports: https://$StorageAccount.blob.core.windows.net/$Container/latest/Azure-Support-Ticket-Report.html (Entra ID sign-in)"
if ($readerGaps) { Write-Host "Ask a subscription owner to grant Reader to identity $IdentityName ($principalId) on: $($readerGaps -join ', ')" }
foreach ($tenant in $crossTenant.Keys) {
    Write-Host (("Tenant {0}: {1}. A Global Admin / Cloud Application Admin there must consent to app {2} " +
        "(https://login.microsoftonline.com/{0}/adminconsent?client_id={2}) and grant it Reader on the subscriptions to scan.") -f
        $tenant, $crossTenant[$tenant], $appClientId)
}

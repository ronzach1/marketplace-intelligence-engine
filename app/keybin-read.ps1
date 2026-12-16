#Requires -Version 7.4
param([switch] $Check, [switch] $Stream)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$WarningPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$webSession = New-Object Microsoft.PowerShell.Commands.WebRequestSession

if ($Check) {
    [Console]::WriteLine('Keybin PowerShell transport ready')
    exit 0
}

function Invoke-KeybinRead([string] $RequestLine) {
    # The token is supplied through stdin. Only fixed read-only routes are accepted.
    $status = 'Keybin transport error'
    $body = $null
    $retryAfter = $null
    $edgeBlock = $false
    $rayId = $null
    try {
        $inputData = $RequestLine | ConvertFrom-Json
        if ($inputData.token -isnot [string] -or [string]::IsNullOrWhiteSpace($inputData.token)) {
            throw 'Invalid request input'
        }
        $maxBytes = 20000000
        $route = $inputData.route
        $query = $inputData.query
        $header = $inputData.header
        if ($route -isnot [string] -or $route -cnotmatch '^/[A-Za-z0-9_./-]+$' -or
            $route.StartsWith('//') -or $route.Contains('..') -or $query -isnot [string] -or
            $query -cnotmatch '^[A-Za-z0-9_.=&%+-]*$' -or $header -isnot [string] -or
            $header -cnotmatch '^[A-Za-z0-9-]{1,64}$' -or $header -in @('Host','Accept','Content-Length','Cookie')) {
            throw 'Invalid request input'
        }
        $uri = 'https://api.keybin.net' + $route
        if ($query) { $uri += '?' + $query }
        $headers = @{ 'Accept' = 'application/json' }
        $headers[$header] = $inputData.token
        $response = Invoke-WebRequest -Uri $uri -Method Get -Headers $headers -WebSession $webSession -MaximumRedirection 0 -SkipHttpErrorCheck -ConnectionTimeoutSeconds 12 -OperationTimeoutSeconds 20
        $status = [int] $response.StatusCode
        if ($response.Headers.ContainsKey('Retry-After')) {
            $retryAfter = $response.Headers['Retry-After'] | Select-Object -First 1
        }
        if ($status -eq 403 -and ('{0}' -f ($response.Headers['Content-Type'] | Select-Object -First 1)) -match 'text/html') {
            $edgeBlock = [bool]($response.Content -match 'Cloudflare|Sorry, you have been blocked|Access denied \|')
            if ($edgeBlock) {
                $ray = $response.Headers['CF-Ray'] | Select-Object -First 1
                if ($ray -cmatch '^[0-9a-fA-F]{12,32}(?:-[A-Z]{3})?$') {
                    $rayId = $ray
                }
            }
        }
        if ($status -eq 200) {
            if ($response.RawContentLength -gt $maxBytes) {
                $status = 'Keybin response exceeds size limit'
            } else {
                $body = $response.Content
            }
        }
    } catch {
        if ($null -ne $_.Exception.Response.StatusCode) {
            $status = [int] $_.Exception.Response.StatusCode
        }
    }
    [Console]::WriteLine((@{status = $status; body = $body; retryAfter = $retryAfter;
        edgeBlock = $edgeBlock; rayId = $rayId} | ConvertTo-Json -Compress))
}

if ($Stream) {
    while ($null -ne ($line = [Console]::In.ReadLine())) {
        Invoke-KeybinRead $line
    }
} else {
    Invoke-KeybinRead ([Console]::In.ReadToEnd())
}

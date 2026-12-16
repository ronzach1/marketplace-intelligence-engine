param([switch] $StatusOnly, [switch] $LayoutCheck, [string] $FixtureScreenshot)

$ErrorActionPreference = 'Stop'
if (($FixtureScreenshot -and !$LayoutCheck) -or ($LayoutCheck -and $StatusOnly)) {
    throw 'Fixture screenshots require LayoutCheck without StatusOnly.'
}
$publicationEnabled = $true
$workbook = 'https://docs.google.com/spreadsheets/d/layout_fixture_workbook/edit'
if (!$LayoutCheck) {
    $config = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'desktop-config.json') -Raw | ConvertFrom-Json
    $publicationEnabled = if ($null -eq $config.publication_enabled) { [bool]$config.workbook_id }
        elseif ($config.publication_enabled -is [bool]) { $config.publication_enabled }
        else { throw 'publication_enabled must be a JSON boolean.' }
    if (($publicationEnabled -and $config.workbook_id -notmatch '^[A-Za-z0-9_-]{15,150}$') -or
        $config.ssh_target -notmatch '^[a-zA-Z_][a-zA-Z0-9_-]*@[a-zA-Z0-9][a-zA-Z0-9._-]*$') {
        throw 'Invalid workbook or SSH target configuration.'
    }
    $workbook = 'https://docs.google.com/spreadsheets/d/' + $config.workbook_id + '/edit'
    $ssh = (Get-Command ssh.exe -CommandType Application | Select-Object -First 1).Source
    $identity = [Environment]::ExpandEnvironmentVariables([string] $config.identity_file)
    if (!$identity -or !(Test-Path -LiteralPath $identity -PathType Leaf)) {
        throw 'Set identity_file to an existing operator key in desktop-config.json.'
    }
    $identity = (Resolve-Path -LiteralPath $identity).Path
}
$options = @('-F','ssh_config','-T','-i',$identity,$config.ssh_target)
if ($StatusOnly) {
    Push-Location -LiteralPath $PSScriptRoot
    try { & $ssh @options 'status quick-refresh'; $status = $LASTEXITCODE }
    finally { Pop-Location }
    exit $status
}

Add-Type -AssemblyName System.Windows.Forms,System.Drawing
[Windows.Forms.Application]::EnableVisualStyles()
$modes = [ordered]@{
    'quick-refresh' = 'Quick Refresh'
    'incremental-scan' = 'Full Scan'
    'complete-scan' = 'Complete Scan'
    'promotion-scan' = 'Promotion Scan'
}
$statusModes = @($modes.Keys) + @('retry-publication')
$workloads = @{
    'quick-refresh' = 'Rechecks tracked opportunities and saves the results.'
    'incremental-scan' = 'Checks tracked products and a limited set of discovery candidates.'
    'complete-scan' = 'Scans the full catalog and rechecks the shortlist. An administrator starts this operation.'
    'promotion-scan' = 'Checks promotions and tracked products, then saves the results.'
}
$stageNames = @{
    authorization='Checking authorization'; lock='Acquiring scanner lock'; scanner_setup='Preparing scanner';
    marketplace_credentials='Reading scanner credentials'; powershell_keybin='Preparing supplier connection';
    marketplace_preflight='Checking marketplace access'; evaluation='Checking products and prices';
    structural_catalog='Checking the structural catalog'; ranked_demand='Reading 30-day demand';
    discovery_pricing='Evaluating discovery candidates'; final_recheck='Rechecking profitable and tracked products';
    display_demand='Reading 7-day and 90-day sales'; archive_and_commit='Saving results and audit history';
    catalog_and_evaluation='Reading catalog and evaluating prices'; history_commit='Saving scan history';
    google_credentials='Preparing Google connection'; sheets_write='Publishing to Google Sheets';
    sheets_read_back='Verifying both managed tabs'; starting='Starting'; systemd_startup_or_interruption='Service did not finish'
}
$outcomeNames = @{
    verified_results_published='Published and verified on Action Sheet and Supplier Details';
    scan_completed='Scan completed and saved locally'; partial_scan='Partial scan saved locally';
    publication_failed='Publication failed or could not be verified'; marketplace_denied='Marketplace access was denied';
    blocked='Start rejected'; rejected='Start rejected'; busy='Another scan has the scanner lock'; failed='Job failed'
}
$reasonNames = @{
    administrator_approval_required='Complete Scan must be authorized and started by an administrator.';
    marketplace_authorization_required='This server profile lacks marketplace approval.';
    production_publication_authorization_required='This server profile lacks spreadsheet publication approval.';
    approved_workbook_missing='The approved spreadsheet is missing from the server configuration.';
    scanner_busy='Another scanner job is active.'; operator_command_not_allowed='This job is outside the enrolled operator role.';
    command_not_allowed='This command is unavailable on the server.'; systemd_start_failed='The server service rejected the start.';
    status_or_start_unavailable='The server could not read the job status or start the service.';
}

$form = New-Object Windows.Forms.Form
$form.Text = 'Marketplace Intelligence Engine'
$form.ClientSize = New-Object Drawing.Size(716,620)
$form.FormBorderStyle = 'FixedDialog'
$form.MaximizeBox = $false
$form.StartPosition = 'CenterScreen'
$form.Font = New-Object Drawing.Font('Segoe UI',9)
$form.BackColor = [Drawing.Color]::White

function Label($text,$left,$top,$width,$height,$bold=$false) {
    $label = New-Object Windows.Forms.Label
    $label.Text=$text; $label.SetBounds($left,$top,$width,$height)
    if ($bold) { $label.Font = New-Object Drawing.Font('Segoe UI Semibold',11) }
    $form.Controls.Add($label)
    return $label
}
function Button($text,$left,$top,$width,$height) {
    $button = New-Object Windows.Forms.Button
    $button.Text=$text; $button.SetBounds($left,$top,$width,$height); $form.Controls.Add($button)
    return $button
}

$null = Label 'Marketplace Intelligence Engine' 22 18 670 26 $true
$scanButtons = @()
$y = 60
foreach ($mode in $modes.Keys) {
    $control = Button $modes[$mode] 22 $y 185 34
    $control.Tag = $mode
    $control.Add_Click({ param($sender,$eventArgs) Start-Mode ([string] $sender.Tag) })
    $scanButtons += $control
    $null = Label $workloads[$mode] 225 ($y+1) 467 38
    $y += 45
}
$null = Label 'Scanner status' 22 247 670 23 $true
$currentLabel = Label 'Checking server status...' 22 275 670 80
$null = Label 'Last completed scan' 22 365 670 24 $true
$lastLabel = Label 'Waiting for receipts...' 22 393 670 56
$null = Label 'Last verified spreadsheet publication' 22 455 670 24 $true
$publicationLabel = Label 'Waiting for publication status...' 22 483 670 42
$statusButton = Button 'Check status' 22 549 112 34
$lastButton = Button 'Refresh results' 143 549 111 34
$openButton = Button 'Open workbook' 263 549 203 34
$retryButton = Button 'Retry publication' 477 549 117 34
$exitButton = Button 'Exit' 605 549 87 34
$openWorkbook = { param($url) Start-Process $url }
$closeWindow = { $form.Close() }
$confirmScan = {
    param($mode)
    [Windows.Forms.MessageBox]::Show($form, $workloads[$mode] + "`r`n`r`nStart this scan?",
        $modes[$mode], 'YesNo', 'Question') -eq 'Yes'
}
$openButton.Add_Click({ & $openWorkbook $workbook })
$exitButton.Add_Click({ & $closeWindow })

$script:queue = New-Object Collections.Queue
$script:receipts = @{}
$script:running = $null
$script:watch = $null
$script:nextPoll = [datetime]::UtcNow
$script:pending = $false
$script:refreshErrors = 0
$script:collecting = 0
$script:refreshComplete = $null

function Display-Receipt($row) {
    if (!$row) { return 'No completed job is available.' }
    $title = $modes[[string] $row.operation]
    if ($row.operation -eq 'retry-publication') { $title = 'Retry publication' }
    if (!$title) { $title = $row.operation }
    $description = $outcomeNames[[string] $row.outcome]
    if (!$description) { $description = $stageNames[[string] $row.stage] }
    if (!$description) { $description = $row.stage }
    $lines = @("$title - $description")
    if ($row.state -or $row.scan -or $row.publication) {
        $execution = switch ($row.state) { 'running' {'Running'} 'finished' {'Finished'} 'rejected' {'Start rejected'} default {'Pending'} }
        $coverage = switch ($row.scan) { 'complete' {'Complete'} 'partial' {'Partial'} 'failed' {'Failed'} default {'Not available'} }
        $publication = switch ($row.publication) {
            'verified' {'Verified'} 'failed' {'Failed, retry available'} 'attempting' {'In progress'}
            'preserved_prior_snapshot' {'Prior workbook preserved'} 'nothing_pending' {'Nothing pending'}
            'superseded' {'Newer publication retained'} default {'Not requested'}
        }
        $lines += "Execution: $execution   Coverage: $coverage   Publication: $publication"
    }
    if ($null -ne $row.checked) { $lines += "Products checked: $($row.checked)   Marketplace attempts: $($row.marketplace_attempts)" }
    if ($row.finished_at) { $lines += 'Finished ' + ([DateTimeOffset]::Parse($row.finished_at).ToLocalTime().ToString('g')) }
    elseif ($row.started_at) { $lines += 'Started ' + ([DateTimeOffset]::Parse($row.started_at).ToLocalTime().ToString('t')) }
    if ($row.reason) {
        $reason = $reasonNames[[string] $row.reason]
        if (!$reason) { $reason = $stageNames[[string] $row.reason] }
        if (!$reason) { $reason = $row.reason }
        $lines += $reason
    }
    return ($lines -join "`r`n")
}
function Update-Controls {
    $idle = !$script:pending -and !$script:watch -and !$script:running -and $script:queue.Count -eq 0
    foreach ($button in $scanButtons) { $button.Enabled = $idle }
    $retryButton.Enabled = $idle -and $publicationEnabled
    $openButton.Enabled = $publicationEnabled
    $statusButton.Enabled = !$script:pending -and !$script:running -and $script:queue.Count -eq 0
}
function Queue-Command($text,$done) {
    $script:queue.Enqueue([pscustomobject]@{Text=$text; Done=$done})
    Update-Controls
}
function Refresh-Last {
    Queue-Command 'status desktop-summary' ${function:Receive-Summary}
}
function Receive-Summary($reply,$request) {
    if (!$reply -or $reply.state -ne 'summary') {
        $publicationLabel.Text = 'Spreadsheet publication status could not be checked.'
        return
    }
    $scan = $reply.last_completed_scan
    if ($scan) {
        $completed = if ($scan.scan_finished_at) { $scan.scan_finished_at } else { $scan.finished_at }
        $when = [DateTimeOffset]::Parse($completed).ToLocalTime().ToString('g')
        $result = if ($scan.scan -eq 'partial') { 'Partial scan saved' } else { 'Scan saved' }
        $lastLabel.Text = "$($modes[[string] $scan.operation]) - $result`r`n$when   Products checked: $($scan.checked)"
    } else { $lastLabel.Text = 'No completed scan receipt is available.' }
    if (!$publicationEnabled) {
        $publicationLabel.Text = 'Publication is disabled in this desktop configuration.'
        return
    }
    $published = $reply.last_verified_publication
    if ($published) {
        $stamp = if ($published.published_at) { $published.published_at } else { $published.finished_at }
        $when = [DateTimeOffset]::Parse($stamp).ToLocalTime().ToString('g')
        $publicationLabel.Text = "$when - Action Sheet and Supplier Details verified"
    } else { $publicationLabel.Text = 'No verified publication receipt is available.' }
}
function Set-Watch($mode,$previous,$alreadyRunning) {
    $script:watch = @{ Mode=$mode; Previous=$previous; Seen=$alreadyRunning; Deadline=[datetime]::UtcNow.AddSeconds(60) }
    $script:nextPoll = [datetime]::UtcNow.AddSeconds(2)
    Update-Controls
}
function Receive-Status($reply,$request) {
    $mode = ($request.Text -split ' ',2)[1]
    if ($reply) { $script:receipts[$mode]=$reply } else { $script:refreshErrors++ }
    $script:collecting--
    if ($script:collecting -gt 0) { return }
    $active = $script:receipts.Values | Where-Object { $_.state -eq 'running' } | Select-Object -First 1
    if ($active -and !$script:watch) { Set-Watch $active.operation $null $true }
    if ($script:refreshErrors) { $currentLabel.Text = 'Status check incomplete. Check the SSH key, Windows ssh-agent, and connection.' }
    elseif ($active) { $currentLabel.Text = Display-Receipt $active }
    elseif (!$script:watch) { $currentLabel.Text = 'Connected. No scanner job is running.' }
    if ($script:refreshComplete) { & $script:refreshComplete $active $script:refreshErrors }
    Update-Controls
}
function Refresh-All($after=$null) {
    $script:collecting = $statusModes.Count
    $script:refreshErrors = 0
    $script:refreshComplete = $after
    foreach ($mode in $statusModes) { Queue-Command "status $mode" ${function:Receive-Status} }
    Refresh-Last
}
function Receive-Watch($reply,$request) {
    $watch = $script:watch
    if (!$watch) { return }
    if (!$reply) { $currentLabel.Text = 'Connection interrupted. Waiting for status. The launcher will not start another job.'; return }
    if ($reply.state -eq 'running') {
        $watch.Seen = $true
        $currentLabel.Text = Display-Receipt $reply
    } elseif ($reply.state -eq 'finished' -and ($watch.Seen -or $reply.job_id -ne $watch.Previous)) {
        $script:receipts[$watch.Mode] = $reply
        $script:watch = $null
        $currentLabel.Text = Display-Receipt $reply
        Refresh-Last
    } elseif (!$watch.Seen -and [datetime]::UtcNow -ge $watch.Deadline) {
        $script:watch = $null
        $currentLabel.Text = 'No new receipt was found. Check system status before starting another scan.'
    }
    Update-Controls
}
function Start-Mode($mode) {
    if ($mode -eq 'retry-publication' -and !$publicationEnabled) { return }
    if ($mode -in @('incremental-scan','promotion-scan') -and !(& $confirmScan $mode)) {
        return
    }
    $script:requested = $mode
    $script:pending = $true
    $currentLabel.Text = 'Checking for other scanner jobs...'
    Refresh-All {
        param($active,$errors)
        $script:pending = $false
        if ($active -or $errors) { return }
        $mode = $script:requested
        $prior = $script:receipts[$mode]
        $script:priorId = if ($prior) { $prior.job_id } else { $null }
        $currentLabel.Text = 'Sending one start request...'
        Queue-Command $mode {
            param($reply,$request)
            if ($reply -and $reply.state -eq 'rejected') {
                $reply | Add-Member -NotePropertyName outcome -NotePropertyValue rejected -Force
                if (!$reply.operation) {
                    $reply | Add-Member -NotePropertyName operation -NotePropertyValue $request.Text -Force
                }
                $currentLabel.Text = Display-Receipt $reply
                return
            }
            if (!$reply -or $reply.state -notin @('accepted','running')) {
                $currentLabel.Text = 'Start was not confirmed. Checking status without resending the request.'
            } else { $currentLabel.Text = 'Start accepted. Waiting for the scanner receipt...' }
            Set-Watch $request.Text $script:priorId ($reply -and $reply.already_running)
        }
    }
}

function Pump-Commands {
    if ($script:running) {
        $work = $script:running
        if (!$work.Process.HasExited -and [datetime]::UtcNow -lt $work.Expires) { return }
        $reply = $null
        try {
            if (!$work.Process.HasExited) { $work.Process.Kill() }
            else { $reply = $work.Output.GetAwaiter().GetResult() | ConvertFrom-Json }
        } catch { $reply = $null }
        finally { $work.Process.Dispose(); $script:running = $null }
        & $work.Request.Done $reply $work.Request
    }
    if ($script:queue.Count -eq 0 -and $script:watch -and [datetime]::UtcNow -ge $script:nextPoll) {
        $script:nextPoll = [datetime]::UtcNow.AddSeconds(3)
        Queue-Command ('status ' + $script:watch.Mode) ${function:Receive-Watch}
    }
    if ($script:queue.Count -gt 0) {
        $request = $script:queue.Dequeue()
        try {
            $info = New-Object Diagnostics.ProcessStartInfo
            $info.FileName=$ssh
            $info.WorkingDirectory=$PSScriptRoot
            # These fixed command names and Windows paths contain no quotation marks.
            $info.Arguments = ((@($options) + @($request.Text)) | ForEach-Object { '"' + $_ + '"' }) -join ' '
            $info.UseShellExecute=$false; $info.CreateNoWindow=$true
            $info.RedirectStandardOutput=$true; $info.RedirectStandardError=$true; $info.RedirectStandardInput=$true
            $process = [Diagnostics.Process]::Start($info)
            $process.StandardInput.Close()
            $script:running = @{ Process=$process; Output=$process.StandardOutput.ReadToEndAsync();
                Errors=$process.StandardError.ReadToEndAsync(); Request=$request; Expires=[datetime]::UtcNow.AddSeconds(18) }
        } catch { & $request.Done $null $request }
    }
    Update-Controls
}

$statusButton.Add_Click({ Refresh-All })
$lastButton.Add_Click({ Refresh-Last })
$retryButton.Add_Click({ Start-Mode 'retry-publication' })
if ($LayoutCheck) {
    function Click-Fixture($button) {
        $method = [Windows.Forms.Control].GetMethod('OnClick', [Reflection.BindingFlags]'Instance,NonPublic')
        [void] $method.Invoke($button, @([EventArgs]::Empty))
    }
    function Send-StatusFixture($active='') {
        foreach ($mode in $statusModes) {
            $request = $script:queue.Dequeue()
            if ($request.Text -ne "status $mode") { throw 'Unexpected pre-start command.' }
            $state = if ($mode -eq $active) { 'running' } else { 'idle' }
            & $request.Done ([pscustomobject]@{state=$state;operation=$mode;stage='final_recheck'}) $request
        }
        Send-SummaryFixture
    }
    function Send-SummaryFixture {
        $request = $script:queue.Dequeue()
        if ($request.Text -ne 'status desktop-summary') { throw 'Expected a read-only summary request.' }
        $scan = [pscustomobject]@{operation='incremental-scan';scan='partial';checked=7;scan_finished_at='2026-12-03T11:00:00Z'}
        $pub = [pscustomobject]@{published_at='2026-12-02T10:00:00Z';publication='verified'}
        & $request.Done ([pscustomobject]@{state='summary';last_completed_scan=$scan;last_verified_publication=$pub}) $request
    }
    if ($scanButtons.Count -ne 4 -or ($statusModes -join ',') -ne 'quick-refresh,incremental-scan,complete-scan,promotion-scan,retry-publication') { throw 'Launcher layout invalid.' }
    $script:confirmed = @()
    $confirmScan = { param($mode) $script:confirmed += $mode; $true }
    foreach ($button in $scanButtons) {
        Click-Fixture $button
        Send-StatusFixture
        $request = $script:queue.Dequeue()
        $mode = $button.Tag
        if ($request.Text -ne $mode -or $script:queue.Count) { throw "Expected one start for $mode." }
        if ($mode -eq 'complete-scan') {
            & $request.Done ([pscustomobject]@{state='rejected';reason='administrator_approval_required'}) $request
            if ($script:watch -or $currentLabel.Text -notmatch 'started by an administrator') {
                throw 'Expected the specific Complete Scan rejection.'
            }
            Update-Controls
            continue
        }
        & $request.Done ([pscustomobject]@{state='accepted'}) $request
        Receive-Watch ([pscustomobject]@{operation=$mode;state='running';stage='discovery_pricing'}) $null
        if ($currentLabel.Text -notmatch 'Evaluating discovery candidates') { throw 'Phase label missing.' }
        Receive-Watch ([pscustomobject]@{operation=$mode;state='finished';job_id='fixture';
            outcome='scan_completed';finished_at='2026-12-03T10:00:00Z';checked=7;marketplace_attempts=183}) $null
        Send-SummaryFixture
        Update-Controls
        if ($script:watch -or $script:queue.Count) { throw "Repeated start for $mode." }
    }
    if (($script:confirmed -join ',') -ne 'incremental-scan,promotion-scan') { throw 'Incorrect confirmation policy.' }
    $confirmScan = { $false }
    foreach ($button in ($scanButtons | Where-Object Tag -in @('incremental-scan','promotion-scan'))) {
        Click-Fixture $button
        if ($script:queue.Count) { throw 'Cancelled confirmation queued a request.' }
    }
    Click-Fixture $scanButtons[0]
    Send-StatusFixture 'complete-scan'
    if ($script:queue.Count -or $script:watch.Mode -ne 'complete-scan') { throw 'Overlap safeguard failed.' }
    $script:watch = $null
    Update-Controls
    Click-Fixture $statusButton
    Send-StatusFixture
    Click-Fixture $lastButton
    Send-SummaryFixture
    Click-Fixture $retryButton
    Send-StatusFixture
    if ($script:queue.Dequeue().Text -ne 'retry-publication') { throw 'Publication retry started the wrong operation.' }
    if ($lastLabel.Text -notmatch 'Partial scan saved' -or $publicationLabel.Text -notmatch 'Supplier Details verified') {
        throw 'Independent scan and publication summaries were not shown.'
    }
    $openWorkbook = { param($url) $script:fixtureUrl = $url }
    $closeWindow = { $script:closedWindow = $true }
    Click-Fixture $openButton
    Click-Fixture $exitButton
    if ($script:fixtureUrl -ne $workbook -or !$script:closedWindow -or $script:queue.Count) {
        throw 'Open workbook or Exit did not invoke its action exactly once.'
    }
    $publicationEnabled = $false
    Click-Fixture $lastButton
    Send-SummaryFixture
    Click-Fixture $retryButton
    if ($script:queue.Count -or $retryButton.Enabled -or $openButton.Enabled -or
        $publicationLabel.Text -notmatch 'Publication is disabled') {
        throw 'Publication-disabled controls or messaging are incorrect.'
    }
    $publicationEnabled = $true
    Click-Fixture $statusButton
    Send-StatusFixture
    if ($FixtureScreenshot) {
        $form.Show()
        $form.PerformLayout()
        $form.Refresh()
        [Windows.Forms.Application]::DoEvents()
        $bitmap = New-Object Drawing.Bitmap($form.Width, $form.Height)
        try {
            $form.DrawToBitmap($bitmap, (New-Object Drawing.Rectangle(0,0,$bitmap.Width,$bitmap.Height)))
            $bitmap.Save($FixtureScreenshot, [Drawing.Imaging.ImageFormat]::Png)
        } finally { $bitmap.Dispose() }
    }
    $form.Dispose()
    'All nine desktop buttons passed offline fixtures, including Google-only retry, approval, declines, overlap, phase labels and separate receipts.'
    return
}
$timer = New-Object Windows.Forms.Timer
$timer.Interval=150
$timer.Add_Tick({ Pump-Commands })
$form.Add_Shown({ Refresh-All; $timer.Start() })
$form.Add_FormClosed({
    $timer.Stop(); $timer.Dispose()
    if ($script:running) {
        if (!$script:running.Process.HasExited) { $script:running.Process.Kill() }
        $script:running.Process.Dispose()
    }
})
[void] $form.ShowDialog()

param([Parameter(Mandatory)][string]$Source)
$ErrorActionPreference = 'Stop'
Add-Type -Path (Join-Path $PSScriptRoot 'SidebarProvider.cs')
$sourceFile = (Resolve-Path -LiteralPath $Source).Path
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($sourceFile, [ref]$null, [ref]$errors)
if ($errors.Count) { throw "Source parser error: $($errors[0].Message)" }
# Load function bodies only. Get-Window and Get-Cached below are memory-only.
$functions = $ast.FindAll({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst]}, $true)
foreach ($functionDefinition in $functions) {
    if ($functionDefinition.Name -notin 'Of-Type','Get-Window','Get-Cached') {
        . ([scriptblock]::Create($functionDefinition.Extent.Text))
    }
}
function Get-Window { $fixtureWindow }
function Get-Cached($root, $condition) { $root.FindAll([TreeScope]::Descendants, $condition) }
function Start-Sleep { param($Milliseconds) }
$blocks = @($ast.FindAll({
    param($n)
    $n -is [Management.Automation.Language.IfStatementAst] -and $n.Clauses[0].Item1.Extent.Text -ceq '$entries.Count'
}, $true))
if ($blocks.Count -ne 1) { throw 'Missing or ambiguous production batch' }
$statements = $blocks[0].Clauses[0].Item2.Statements
$indexes = @(for ($i = 0; $i -lt $statements.Count; $i++) {
    if ($statements[$i].Extent.Text -ceq '$view = @{}') { $i }
})
if ($indexes.Count -ne 1) { throw 'Missing or ambiguous view-start statement' }
$batch = [scriptblock]::Create(($statements[$indexes[0]..($statements.Count - 1)].Extent.Text -join [Environment]::NewLine))
$walker = [RawWalker]::new()
$buttonCondition = [ControlType]::Button
$listCondition = [ControlType]::List
$groupCondition = [ControlType]::Group
$headingCondition = 'recents-toggle'
$uuid = '[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
$rowClass = '(?:^|\s)sidebar-item(?:\s|$)'
$toggleClass = '(?:^|\s)group/section-toggle(?:\s|$)'
$activeClass = '(?:^|\s)(?:is-)?(?:active|selected)(?:\s|$)'
$pinNames = @('Pin chat')
$archiveNames = @('Archive chat')
$unpinNames = @('Unpin chat')

function Add-State($node, $state) {
    if ($state) {
        $pattern = [FakePattern]::new()
        $pattern.ExpandCollapseState = $state
        $node.Patterns['expand'] = $pattern
    }
}
function Add-Section($parent, $label, $state, [switch]$RawHeading, [switch]$RawSection) {
    $owner = [Node]::new($parent, 'Group', '', '')
    $owner.IsControlElement = !$RawSection
    $owner.SuppressLocalHeaderSearch = [bool]$RawSection
    $headingParent = $owner
    if ($RawHeading) {
        $headingParent = [Node]::new($owner, 'Group', '', '')
        $headingParent.IsControlElement = $false
    }
    $header = [Node]::new($headingParent, 'Button', $label, 'group/section-toggle')
    Add-State $header $state
    $list = [Node]::new($owner, 'List', '', '')
    @{ owner = $owner; header = $header; list = $list }
}
function Add-Row($list, $name) {
    $item = [Node]::new($list, 'ListItem', '', '')
    [Node]::new($item, 'Group', $name, 'sidebar-item')
}
function Attach-Actions($row) {
    $pin = [Node]::new($row, 'Button', 'Pin chat', '')
    $pin.Patterns['invoke'] = [FakePattern]::new()
    $archive = [Node]::new($row, 'Button', 'Archive chat', '')
    $archive.Patterns['invoke'] = $archiveCounter
    $archiveCounter.DetachOnInvoke = $row.Parent
}

$expectations = [ordered]@{
    'control-open-unloaded-absent' = 'blocked/0'
    'control-unknown-unloaded-absent' = 'blocked/0'
    'control-closed-unloaded-absent' = 'blocked/0'
    'control-closed-unloaded-sibling-target' = 'removed/1'
    'raw-open-unloaded-absent' = 'blocked/0'
    'raw-unknown-unloaded-absent' = 'blocked/0'
    'raw-closed-unloaded-absent' = 'blocked/0'
    'raw-closed-unloaded-sibling-target' = 'removed/1'
    'raw-closed-mounted-sibling-target' = 'removed/1'
    'navigation-list-and-project-folders' = 'checked/0'
    'navigation-list-mixed-with-unknown-item' = 'blocked/0'
    'project-folder-witness-closed-list' = 'blocked/0'
    'closed-project-wrapped-target' = 'blocked/0'
    'closed-project-wrapped-absent-with-peer' = 'blocked/0'
    'closed-project-wrapped-absent-empty' = 'blocked/0'
    'collapsed-unlabeled-empty-list' = 'blocked/0'
    'navigation-looking-closed-list' = 'blocked/0'
    'open-project-wrapped-target' = 'removed/1'
    'raw-recents-target' = 'removed/1'
    'raw-recents-absent' = 'checked/0'
    'recents-target-and-other-folded-project' = 'removed/1'
    'open-project-target-and-sibling-folded-project' = 'removed/1'
    'patternless-project-readable-absent' = 'checked/0'
    'patternless-project-readable-target' = 'removed/1'
    'patternless-project-empty-absent' = 'blocked/0'
    'project-foreign-native-identity' = 'blocked/0'
    'project-id-only-without-authorized-title' = 'blocked/0'
}

$id = '11111111-1111-1111-1111-111111111111'
$foreign = '22222222-2222-2222-2222-222222222222'
$results = @(foreach ($caseName in $expectations.Keys) {
    $entry = @{ id = $id; tag = "[CT:$id]"; title = "[CT:$id] Synthetic target"; short = $null }
    $entries = @($entry)
    $targets = @{$id = $entry}
    $removed = @()
    $remaining = @()
    $archiveCounter = [FakePattern]::new()
    $fixtureWindow = [Node]::new($null, 'Window', 'Fixture', '')
    $sidebarRoot = [Node]::new($fixtureWindow, 'Group', '', 'sidebar-foreground')
    $recentSection = Add-Section $sidebarRoot 'Recents' 'Expanded' -RawSection:($caseName -like 'raw-recents-*')
    $null = Add-Row $recentSection.list 'Recent witness'
    if ($caseName -eq 'raw-recents-target' -or $caseName -eq 'recents-target-and-other-folded-project') {
        Attach-Actions (Add-Row $recentSection.list $entry.title)
    }
    if ($caseName -like '*-unloaded-*' -or $caseName -eq 'raw-closed-mounted-sibling-target') {
        $rail = [Node]::new($sidebarRoot, 'Group', '', '')
        $raw = $caseName.StartsWith('raw')
        $one = Add-Section $rail 'Project 1' 'Expanded' -RawHeading -RawSection:$raw
        $null = Add-Row $one.list 'Project 1 witness'
        if ($caseName.EndsWith('target')) { Attach-Actions (Add-Row $one.list $entry.title) }
        $secondState = if ($caseName -like '*-open-*') { 'Expanded' } elseif ($caseName -like '*-closed-*') { 'Collapsed' }
        $two = Add-Section $rail 'Project 2' $secondState -RawHeading -RawSection:$raw
        if ($caseName -like '*-unloaded-*') {
            $null = $two.owner.Children.Remove($two.list)
            $two.list.Parent = $null
        }
    } elseif ($caseName -like 'navigation-list-*' -or $caseName -eq 'project-folder-witness-closed-list') {
        $nav = [Node]::new($sidebarRoot, 'List', '', 'flex flex-col')
        $item = [Node]::new($nav, 'ListItem', 'Menu', '')
        $null = [Node]::new($item, 'Button', 'Menu', 'sidebar-item')
        if ($caseName -like '*-mixed-*') { $null = [Node]::new($nav, 'ListItem', '', '') }
        $projects = Add-Section $sidebarRoot 'Projects' $null -RawSection
        $item = [Node]::new($projects.list, 'ListItem', '', '')
        $cwd = [Node]::new($item, 'Group', 'Project', 'group/cwd')
        $null = [Node]::new($cwd, 'Button', 'Project', 'sidebar-item group/folder-row')
        if ($caseName -like '*-closed-list') { Add-State $projects.list 'Collapsed' }
    } elseif ($caseName -like '*project*') {
        $projectParent = [Node]::new($sidebarRoot, 'Group', '', '')
        $state = if ($caseName -like 'closed-project-*' -or $caseName -eq 'recents-target-and-other-folded-project') {
            'Collapsed'
        } elseif ($caseName -notlike 'patternless-*') { 'Expanded' }
        $projectSection = Add-Section $projectParent 'Project 1' $state -RawHeading
        if ($caseName -notlike '*empty*') { $null = Add-Row $projectSection.list 'Project witness' }
        if ($caseName -eq 'open-project-target-and-sibling-folded-project') {
            $otherSection = Add-Section $projectParent 'Project 2' 'Collapsed' -RawHeading
            $null = Add-Row $otherSection.list 'Another project witness'
        }
        if ($caseName -in 'closed-project-wrapped-target','open-project-wrapped-target',
                'open-project-target-and-sibling-folded-project','patternless-project-readable-target',
                'project-foreign-native-identity','project-id-only-without-authorized-title') {
            $row = Add-Row $projectSection.list $entry.title
            if ($caseName -eq 'project-foreign-native-identity') { $row.Parent.AutomationId = "codex://threads/$foreign" }
            if ($caseName -eq 'project-id-only-without-authorized-title') {
                $row.Name = 'Renamed unknown row'
                $row.Parent.AutomationId = "codex://threads/$id"
            }
            Attach-Actions $row
        }
    }
    if ($caseName -in 'collapsed-unlabeled-empty-list','navigation-looking-closed-list') {
        $label = if ($caseName -eq 'navigation-looking-closed-list') { 'Preferences' } else { '' }
        $detachedSection = [Node]::new($sidebarRoot, 'Group', $label, '')
        $mounted = [Node]::new($detachedSection, 'List', $label, '')
        Add-State $mounted 'Collapsed'
        if ($label) { $null = [Node]::new($mounted, 'ListItem', 'General', '') }
    }
    $reason = ''
    try {
        . $batch
        $outcome = if ($removed.Count -eq 1 -and $removed[0] -eq $id -and !$remaining.Count) {
            'removed'
        } elseif (!$removed.Count -and !$remaining.Count) {
            'checked'
        } elseif (!$removed.Count -and $remaining.Count -eq 1 -and $remaining[0] -eq $id) {
            'remaining'
        } else { 'invalid-output' }
    } catch {
        $reason = $_.Exception.Message
        # A missing mock method or another host error cannot satisfy a guard test.
        $outcome = if ($_.TargetObject -is [string] -and $_.FullyQualifiedErrorId -ceq $reason) {
            'blocked'
        } else { 'harness-error' }
    }
    $actual = "$outcome/$($archiveCounter.Calls)"
    [pscustomobject]@{ case = $caseName; expected = $expectations[$caseName]; actual = $actual;
        pass = $actual -ceq $expectations[$caseName]; reason = $reason }
})
$failures = @($results | Where-Object { !$_.pass })
$results | ConvertTo-Json -Depth 4 -Compress
if ($failures.Count) { exit 1 }

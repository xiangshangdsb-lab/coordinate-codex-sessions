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

$RefreshOnly = $false
$RecentsScope = $false
$expectations = [ordered]@{
    'nav-dot-present' = 'checked/0'
    'nav-dot-not-header' = 'blocked/0'
    'nav-dot-not-direct' = 'blocked/0'
    'nav-dot-unknown-item' = 'blocked/0'
    'nav-dot-chat-class' = 'blocked/0'
    'nav-dot-child' = 'blocked/0'
    'nav-dot-target-hint' = 'blocked/0'
    'nav-dot-disabled' = 'blocked/0'
    'nav-dot-foreign-list' = 'blocked/0'
    'project-proxy-empty' = 'checked/0'
    'project-proxy-closed' = 'checked/0'
    'project-proxy-decoration' = 'checked/0'
    'project-proxy-unrelated-decoration' = 'blocked/0'
    'project-proxy-decoration-content' = 'blocked/0'
    'project-proxy-disabled-menu' = 'blocked/0'
    'project-proxy-chats' = 'checked/0'
    'project-proxy-disabled-chats' = 'blocked/0'
    'project-proxy-loading' = 'blocked/0'
    'project-proxy-mixed' = 'blocked/0'
    'project-proxy-orphan' = 'blocked/0'
    'project-proxy-unexpected-sibling' = 'blocked/0'
    'project-proxy-inactive' = 'blocked/0'
    'project-proxy-foreign-control' = 'blocked/0'
    'project-proxy-marked-item' = 'blocked/0'
    'project-proxy-strict-closed' = 'blocked/0'
    'project-proxy-wrong-owner' = 'blocked/0'
    'heading-text-recent-absent' = 'checked/0'
    'heading-text-recent-target' = 'removed/1'
    'heading-text-project-absent' = 'checked/0'
    'heading-text-project-target' = 'removed/1'
    'heading-text-wrong-name' = 'blocked/0'
    'heading-text-extra-child' = 'blocked/0'
    'heading-text-disabled' = 'blocked/0'
    'heading-text-foreign' = 'blocked/0'
    'heading-text-wrong-id' = 'blocked/0'
    'heading-text-collapsed' = 'blocked/0'
    'heading-text-nested' = 'blocked/0'
    'localized-folder-absent' = 'checked/0'
    'localized-folder-target' = 'removed/1'
    'localized-folder-other' = 'blocked/0'
    'localized-folder-wrong-link' = 'blocked/0'
    'localized-folder-closed' = 'blocked/0'
    'localized-folder-empty' = 'blocked/0'
    'named-recents' = 'removed/1'
    'named-project' = 'removed/1'
    'named-conflict' = 'blocked/0'
    'flat-project' = 'checked/0'
    'flat-project-expanded' = 'blocked/0'
    'flat-project-closed' = 'blocked/0'
    'flat-project-wrong-label' = 'blocked/0'
    'flat-project-disabled' = 'blocked/0'
    'flat-project-menu' = 'blocked/0'
    'flat-project-unknown' = 'blocked/0'
    'unsafe-owner-orphan' = 'blocked/0'
    'unsafe-owner-name' = 'blocked/0'
    'unsafe-owner-archive' = 'blocked/0'
    'unsafe-owner-pin' = 'blocked/0'
    'desktop-button-witness' = 'checked/0'
    'desktop-button-target' = 'removed/1'
    'desktop-button-selected' = 'remaining/0'
    'desktop-button-pinned' = 'remaining/0'
    'desktop-button-foreign' = 'blocked/0'
    'desktop-button-no-controls' = 'blocked/0'
    'desktop-button-menu' = 'blocked/0'
    'desktop-button-folder' = 'blocked/0'
    'conflict-list-target' = 'blocked/0'
    'conflict-wrapper-target' = 'blocked/0'
    'conflict-second-list' = 'blocked/0'
    'second-button-target' = 'blocked/0'
    'button-value-only' = 'blocked/0'
    'layout-content-own-label' = 'checked/0'
    'layout-content-foreign-label' = 'blocked/0'
    'layout-folder-explicit' = 'checked/0'
    'layout-folder-explicit-missing' = 'blocked/0'
    'layout-chat-explicit' = 'checked/0'
    'layout-chat-explicit-foreign' = 'blocked/0'
    'three-native-all' = 'checked/0'
    'three-native-one-missing' = 'blocked/0'
    'independent-borrow' = 'blocked/0'
    'independent-borrow-collapsed' = 'blocked/0'
    'independent-single-header-mounted' = 'checked/0'
    'independent-double-header-mounted' = 'checked/0'
    'expanded-folder-native-empty' = 'checked/0'
    'expanded-folder-still-loading' = 'blocked/0'
    'expanded-folder-label-only' = 'blocked/0'
    'expanded-folder-header-mimic' = 'blocked/0'
    'expanded-folder-unmounted' = 'blocked/0'
    'expanded-folder-leaf-control' = 'checked/0'
    'expanded-folder-collapsed-control' = 'blocked/0'
    'pending-header-beside-orphan-chat-list' = 'blocked/0'
    'native-conflict-in-second-row-same-item' = 'blocked/0'
    'foreign-direct-link-control' = 'blocked/0'
    'unloaded-project-and-menu' = 'blocked/0'
    'unloaded-project-and-menu-target' = 'removed/1'
    'collapsed-project-folder' = 'blocked/0'
    'foreign-link-on-target-list-item' = 'blocked/0'
    'nested-outer-closed' = 'blocked/0'
    'leaf-project-folder' = 'checked/0'
    'closed-folder-with-mounted-target' = 'blocked/0'
    'open-folder-with-mounted-target' = 'removed/1'
    'unloaded-project-and-menu-closed-target' = 'removed/1'
    'unloaded-project-and-folder-list' = 'blocked/0'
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
    $witness = Add-Row $recentSection.list 'Recent witness'
    $RecentsScope = $caseName -like 'project-proxy-*' -and $caseName -ne 'project-proxy-strict-closed'
    if ($caseName -like 'nav-dot-*') {
        $where = $sidebarRoot
        if ($caseName -eq 'nav-dot-not-direct') { $where = [Node]::new($where, 'Group', '', '') }
        $header = [Node]::new($where, 'Group', '', 'relative gap-(--sidebar-navigation-header-gap) flex')
        $menu = [Node]::new($header, 'List', '', 'flex flex-col')
        $item = [Node]::new($menu, 'ListItem', 'dot', '')
        $button = [Node]::new($item, 'Button', '', 'sidebar-item')
        switch ($caseName) {
            'nav-dot-not-header' { $header.ClassName = 'relative flex' }
            'nav-dot-unknown-item' { $item.Name = 'other' }
            'nav-dot-child' { $null = [Node]::new($button, 'Text', 'Unknown', '') }
            'nav-dot-chat-class' { $button.ClassName += ' data-[app-action-sidebar-thread-selected=true]:bg-hover' }
            'nav-dot-target-hint' { $button.AutomationId = $id }
            'nav-dot-disabled' { $button.IsEnabled = $false }
            'nav-dot-foreign-list' { $menu.LabeledBy = $recentSection.header }
        }
    }
    if ($caseName -like 'project-proxy-*') {
        $area = Add-Section $sidebarRoot 'Projects' 'Expanded'
        $item = [Node]::new($area.list, 'ListItem', 'Project', 'touch-pan-y')
        $folder = [Node]::new($item, 'Group', '', 'group/cwd relative')
        $folder.IsControlElement = $false
        if ($caseName -in 'project-proxy-decoration','project-proxy-unrelated-decoration','project-proxy-decoration-content') {
            $decoration = [Node]::new($folder, 'Group', '', 'pointer-events-none absolute')
            $decoration.IsControlElement = $false
            if ($caseName -eq 'project-proxy-unrelated-decoration') { $decoration.ClassName = 'other' }
            if ($caseName -eq 'project-proxy-decoration-content') { $null = [Node]::new($decoration, 'Button', 'Other', '') }
        }
        $front = [Node]::new($folder, 'Group', '', 'contents')
        $toggle = [Node]::new($front, 'Button', 'Project', 'sidebar-item group/folder-row')
        $null = [Node]::new($toggle, 'Button', 'More', '')
        if ($caseName -eq 'project-proxy-empty') {
            Add-State $toggle 'Expanded'
            $back = [Node]::new($folder, 'Group', '', 'contents')
            $hint = [Node]::new($back, 'Group', '', 'text-codex-description')
            $hint.IsControlElement = $false
            $null = [Node]::new($hint, 'Text', 'No chats yet', '')
        } elseif ($caseName -in 'project-proxy-chats','project-proxy-disabled-chats') {
            Add-State $toggle 'Expanded'
            $back = [Node]::new($folder, 'Group', '', 'contents')
            $list = [Node]::new($back, 'List', '', '')
            $chat = Add-Row $list 'Existing chat'
            if ($caseName -eq 'project-proxy-disabled-chats') { $chat.IsEnabled = $false }
        } elseif ($caseName -eq 'project-proxy-loading') {
            Add-State $toggle 'Expanded'
        } else { Add-State $toggle 'Collapsed' }
        switch ($caseName) {
            'project-proxy-disabled-menu' { $toggle.Children[0].IsEnabled = $false }
            'project-proxy-mixed' { $null = [Node]::new($item, 'Group', '', 'contents') }
            'project-proxy-orphan' { $folder.ClassName = 'relative' }
            'project-proxy-inactive' { $front.IsEnabled = $false }
            'project-proxy-marked-item' { $item.AutomationId = "codex://threads/$id" }
            'project-proxy-unexpected-sibling' { $null = [Node]::new($folder, 'Group', '', 'contents') }
            'project-proxy-foreign-control' { $null = [Node]::new($front, 'Button', 'Other', '') }
            'project-proxy-wrong-owner' { $area.header.Name = 'Other section' }
        }
    }
    if ($caseName -like 'desktop-button-*') {
        $css = 'sidebar-item row-example data-[app-action-sidebar-thread-selected=true]:bg-secondary-ghost-hover'
        $witness.ControlType = [ControlType]::Button
        $witness.ClassName = $css
        if ($caseName -eq 'desktop-button-menu') { $witness.ClassName = 'sidebar-item' }
        if ($caseName -eq 'desktop-button-folder') { $witness.ClassName += ' group/folder-row' }
        if ($caseName -notin 'desktop-button-witness','desktop-button-menu','desktop-button-folder') {
            $row = Add-Row $recentSection.list $entry.title
            $row.ControlType = [ControlType]::Button
            $row.ClassName = $css
            if ($caseName -eq 'desktop-button-foreign') { $row.AutomationId = $foreign }
            if ($caseName -eq 'desktop-button-selected') { $row.ClassName += ' selected' }
            if ($caseName -ne 'desktop-button-no-controls') {
                $container = [Node]::new($row, 'Group', '', 'flex')
                $container.IsControlElement = $false
                Attach-Actions $container
                $archiveCounter.DetachOnInvoke = $row.Parent
                if ($caseName -eq 'desktop-button-pinned') { $container.Children[0].Name = 'Unpin chat' }
            }
        }
    }
    if ($caseName -eq 'raw-recents-target' -or $caseName -eq 'recents-target-and-other-folded-project') {
        Attach-Actions (Add-Row $recentSection.list $entry.title)
    }
    if ($caseName -like 'unloaded-project-and-*') {
        $rail = [Node]::new($sidebarRoot, 'Group', '', '')
        $one = Add-Section $rail 'Project 1' 'Expanded' -RawHeading
        $null = Add-Row $one.list 'Project 1 witness'
        if ($caseName.EndsWith('target')) { Attach-Actions (Add-Row $one.list $entry.title) }
        $twoState = if ($caseName -like '*-closed-target') { 'Collapsed' } else { 'Expanded' }
        $two = Add-Section $rail 'Project 2' $twoState -RawHeading -RawSection
        $null = $two.owner.Children.Remove($two.list)
        $two.list.Parent = $null
        $nav = [Node]::new($rail, 'List', '', 'flex flex-col')
        $item = [Node]::new($nav, 'ListItem', 'Menu', '')
        if ($caseName -like '*-folder-list') {
            $cwd = [Node]::new($item, 'Group', 'Project', 'group/cwd')
            $null = [Node]::new($cwd, 'Button', 'Project', 'sidebar-item group/folder-row')
        } else { $null = [Node]::new($item, 'Button', 'Menu', 'sidebar-item') }
    } elseif ($caseName -eq 'nested-outer-closed') {
        $outer = Add-Section $sidebarRoot 'Outer' 'Collapsed' -RawHeading
        $null = Add-Row $outer.list 'Outer witness'
        $inner = Add-Section $outer.owner 'Inner' 'Expanded'
        $null = Add-Row $inner.list 'Inner witness'
        Attach-Actions (Add-Row $inner.list $entry.title)
    } elseif ($caseName -like '*project-folder' -or $caseName -like '*-folder-with-mounted-target') {
        $projects = Add-Section $sidebarRoot 'Projects' $null -RawSection
        $item = [Node]::new($projects.list, 'ListItem', '', '')
        $cwd = [Node]::new($item, 'Group', 'Project', 'group/cwd')
        $toggle = [Node]::new($cwd, 'Button', 'Project', 'sidebar-item group/folder-row')
        $state = if ($caseName -like 'leaf-*') { 'LeafNode' } elseif ($caseName -like 'open-*') { 'Expanded' } else { 'Collapsed' }
        Add-State $toggle $state
        if ($caseName -like '*-folder-with-mounted-target') {
            $nested = [Node]::new($cwd, 'List', '', '')
            $null = Add-Row $nested 'Folder witness'
            Attach-Actions (Add-Row $nested $entry.title)
        }
    } elseif ($caseName -eq 'foreign-link-on-target-list-item') {
        $row = Add-Row $recentSection.list $entry.title
        $link = [Node]::new($row.Parent, 'Hyperlink', 'Open chat', '')
        $link.AutomationId = "codex://threads/$foreign"
        Attach-Actions $row
    } elseif ($caseName -like '*-unloaded-*' -or $caseName -eq 'raw-closed-mounted-sibling-target') {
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
    } elseif ($caseName -like '*project*' -and $caseName -notlike 'project-proxy-*') {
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
    if ($caseName -like 'expanded-folder-*') {
        $projects = Add-Section $sidebarRoot 'Projects' $null -RawSection
        $projectItem = [Node]::new($projects.list, 'ListItem', '', '')
        $cwd = [Node]::new($projectItem, 'Group', 'Project', 'group/cwd')
        $folder = [Node]::new($cwd, 'Button', 'Project', 'sidebar-item group/folder-row')
        $state = if ($caseName -like '*leaf-control') { 'LeafNode' } elseif ($caseName -like '*collapsed-control') { 'Collapsed' } else { 'Expanded' }
        Add-State $folder $state
        if ($caseName -in 'expanded-folder-native-empty','expanded-folder-still-loading',
            'expanded-folder-label-only','expanded-folder-header-mimic') {
            $wrapper = [Node]::new($cwd, 'Group', '', 'contents')
            $owner = if ($caseName -eq 'expanded-folder-header-mimic') { $folder } else { $wrapper }
            $klass = if ($caseName -eq 'expanded-folder-label-only') { '' } else { 'text-codex-description opacity-50' }
            $description = [Node]::new($owner, 'Group', '', $klass)
            $value = if ($caseName -eq 'expanded-folder-still-loading') { 'Loading' } else { -join [char[]](0x6682,0x65e0,0x804a,0x5929) }
            $null = [Node]::new($description, 'Text', $value, '')
        }
    } elseif ($caseName -eq 'pending-header-beside-orphan-chat-list') {
        $rail = [Node]::new($sidebarRoot, 'Group', '', '')
        $missing = Add-Section $rail 'Unloaded project' 'Expanded' -RawHeading
        $null = $missing.owner.Children.Remove($missing.list)
        $missing.list.Parent = $null
        $second = [Node]::new($rail, 'Group', 'Other branch', '')
        $otherList = [Node]::new($second, 'List', '', '')
        $null = Add-Row $otherList 'Other witness'
    } elseif ($caseName -eq 'native-conflict-in-second-row-same-item' -or $caseName -eq 'foreign-direct-link-control') {
        $target = Add-Row $recentSection.list $entry.title
        Attach-Actions $target
        $linkParent = $target.Parent
        if ($caseName -eq 'native-conflict-in-second-row-same-item') {
            $linkParent = [Node]::new($target.Parent, 'Group', 'Second chat', 'sidebar-item')
        }
        $wrong = [Node]::new($linkParent, 'Hyperlink', 'Open chat', '')
        $wrong.AutomationId = "codex://threads/$foreign"
    }
    if ($caseName -like 'independent-*') {
        $rail = [Node]::new($sidebarRoot, 'Group', 'Project sections', '')
        if ($caseName -like '*borrow*') {
            $pending = Add-Section $rail 'Waiting for project One' 'Expanded' -RawSection
            $pending.owner.Name = 'Waiting for project One'
            $null = $pending.owner.Children.Remove($pending.list)
            $pending.list.Parent = $null
            if ($caseName -like '*collapsed*') { Add-State $pending.owner 'Collapsed' }
            $outside = [Node]::new($rail, 'List', 'Project Two chats', '')
            $null = Add-Row $outside 'Project Two witness'
        } else {
            $good = Add-Section $rail 'Loaded section' 'Expanded' -RawHeading
            if ($caseName -like '*double*') {
                $inner = $good.header.Parent
                $null = $inner.Children.Remove($good.header)
                $extra = [Node]::new($inner, 'Group', '', '')
                $extra.IsControlElement = $false
                $good.header.Parent = $extra
                $extra.Children.Add($good.header)
            }
            $null = Add-Row $good.list 'Readable witness'
        }
    }

    if ($caseName -like 'three-native-*') {
        $projects = Add-Section $sidebarRoot 'Projects' $null -RawSection
        for ($k=0;$k -lt 3;$k++) {
            $item = [Node]::new($projects.list, 'ListItem', '', '')
            $body = [Node]::new($item, 'Group', "Project $k", 'group/cwd')
            $toggle = [Node]::new($body, 'Button', "Project $k", 'sidebar-item group/folder-row')
            Add-State $toggle 'Expanded'
            if ($caseName -eq 'three-native-all' -or $k -ne 1) {
                $wrap = [Node]::new($body, 'Group', '', 'contents')
                $descr = [Node]::new($wrap, 'Group', '', 'text-codex-description')
                $null = [Node]::new($descr, 'Text', (-join [char[]](0x6682,0x65e0,0x804a,0x5929)), '')
            }
        }
    }

    if ($caseName -in 'layout-folder-explicit','layout-folder-explicit-missing') {
        $projects = Add-Section $sidebarRoot 'Projects' 'Expanded' -RawHeading
        $projects.list.Name = $projects.header.Name
        $projects.list.LabeledBy = $projects.header
        for ($k=0; $k -lt 3; $k++) {
            $item = [Node]::new($projects.list, 'ListItem', '', '')
            $body = [Node]::new($item, 'Group', "Project $k", 'group/cwd')
            $toggle = [Node]::new($body, 'Button', "Project $k", 'sidebar-item group/folder-row')
            Add-State $toggle 'Expanded'
            if ($caseName -eq 'layout-folder-explicit' -or $k -ne 1) {
                $wrap = [Node]::new($body, 'Group', '', 'contents')
                $descr = [Node]::new($wrap, 'Group', '', 'text-codex-description')
                $null = [Node]::new($descr, 'Text', (-join [char[]](0x6682,0x65e0,0x804a,0x5929)), '')
            }
        }
    }
    if ($caseName -in 'layout-chat-explicit','layout-chat-explicit-foreign') {
        $known = Add-Section $sidebarRoot 'Current' 'Expanded' -RawHeading
        $owner = $known.owner
        $mounted = $known.list
        $null = $owner.Children.Remove($mounted)
        $content = [Node]::new($owner, 'Group', 'Chat history', '')
        $mounted.Parent = $content
        $content.Children.Add($mounted)
        $mounted.Name = $known.header.Name
        $mounted.LabeledBy = if ($caseName -eq 'layout-chat-explicit') { $known.header } else { $recentSection.header }
        $null = Add-Row $mounted 'Readable chat'
    }

    if ($caseName -in 'layout-content-own-label','layout-content-foreign-label') {
        $rail = [Node]::new($sidebarRoot, 'Group', 'Project sections', '')
        $one = Add-Section $rail 'Project One' 'Expanded' -RawSection
        $null = $one.owner.Children.Remove($one.list)
        $one.list.Parent = $null
        $content = [Node]::new($rail, 'Group', '', '')
        $content.IsControlElement = $false
        $content.LabeledBy = if ($caseName -eq 'layout-content-own-label') { $one.header } else { $recentSection.header }
        $list = [Node]::new($content, 'List', '', '')
        $null = Add-Row $list 'Readable chat'
    }

    if ($caseName -like 'conflict-*') {
        $part = Add-Section $sidebarRoot 'Work' 'Expanded'
        $null = Add-Row $part.list 'Witness'
        if ($caseName -eq 'conflict-second-list') {
            $other = [Node]::new($part.owner, 'List', '', '')
            $other.LabeledBy = $recentSection.header
            $null = Add-Row $other 'Another witness'
        } else {
            Attach-Actions (Add-Row $part.list $entry.title)
            if ($caseName -eq 'conflict-wrapper-target') {
                $null = $part.owner.Children.Remove($part.list)
                $wrapper = [Node]::new($part.owner, 'Group', '', '')
                $wrapper.LabeledBy = $recentSection.header
                $part.list.Parent = $wrapper
                $wrapper.Children.Add($part.list)
            } else { $part.list.LabeledBy = $recentSection.header }
        }
    } elseif ($caseName -eq 'second-button-target') {
        $row = Add-Row $recentSection.list $entry.title
        Attach-Actions $row
        $button = [Node]::new($row.Parent, 'Button', 'Other', 'sidebar-item')
        $button.AutomationId = "codex://threads/$foreign"
    } elseif ($caseName -eq 'button-value-only') {
        $item = [Node]::new($recentSection.list, 'ListItem', '', '')
        $button = [Node]::new($item, 'Button', 'Other', 'sidebar-item')
        $pattern = [FakePattern]::new()
        $pattern.Value = "codex://threads/$id"
        $button.Patterns['value'] = $pattern
    }
    if ($caseName -like 'unsafe-owner-*') {
        $list = $recentSection.list
        if ($caseName -eq 'unsafe-owner-orphan') {
            $list = [Node]::new($sidebarRoot, 'List', '', '')
            $list.LabeledBy = $recentSection.header
        }
        if ($caseName -eq 'unsafe-owner-name') { $list.Name = 'Other section' }
        $row = Add-Row $list $entry.title
        Attach-Actions $row
        if ($caseName -eq 'unsafe-owner-pin') { $row.Children[0].AutomationId = $foreign }
        if ($caseName -eq 'unsafe-owner-archive') { $row.Children[1].AutomationId = $foreign }
    }
    if ($caseName -like 'named-*') {
        $area = $recentSection
        if ($caseName -eq 'named-project') {
            $area = Add-Section $sidebarRoot 'Projects' 'Expanded'
            $null = Add-Row $area.list 'Existing chat'
        }
        $area.list.Name = if ($caseName -eq 'named-recents') { 'Recent chats' } else { 'Project chats' }
        Attach-Actions (Add-Row $area.list $entry.title)
    } elseif ($caseName -like 'flat-project*') {
        $area = Add-Section $sidebarRoot 'Projects' 'Expanded'
        $item = [Node]::new($area.list, 'ListItem', 'Fixture', '')
        $button = [Node]::new($item, 'Button', 'Fixture', 'sidebar-item group/folder-row')
        $null = [Node]::new($button, 'Button', 'More', '')
        switch ($caseName) {
            'flat-project-expanded' { Add-State $button 'Expanded' }
            'flat-project-closed' { Add-State $button 'Collapsed' }
            'flat-project-wrong-label' { $button.LabeledBy = $recentSection.header }
            'flat-project-disabled' { $button.IsEnabled = $false }
            'flat-project-menu' { $button.ClassName = 'sidebar-item' }
            'flat-project-unknown' { $null = [Node]::new($item, 'Text', 'Unknown', '') }
        }
    }
    if ($caseName -like 'localized-folder-*') {
        $area = Add-Section $sidebarRoot 'Projects' $null -RawSection
        $item = [Node]::new($area.list, 'ListItem', '', '')
        $folder = [Node]::new($item, 'Group', 'Demo [1]', 'group/cwd')
        $toggle = [Node]::new($folder, 'Button', $folder.Name, 'sidebar-item group/folder-row')
        $state = if ($caseName -eq 'localized-folder-closed') { 'Collapsed' } else { 'Expanded' }
        Add-State $toggle $state
        $prefix = if ($caseName -eq 'localized-folder-other') { 'Demo [2]' } else { $toggle.Name }
        $nested = [Node]::new($folder, 'List', ($prefix + ' ' + (-join [char[]](0x4e2d,0x7684,0x804a,0x5929))), '')
        if ($caseName -eq 'localized-folder-wrong-link') { $nested.LabeledBy = $recentSection.header }
        if ($caseName -ne 'localized-folder-empty') { $null = Add-Row $nested 'Folder witness' }
        if ($caseName -notin 'localized-folder-absent','localized-folder-empty') {
            Attach-Actions (Add-Row $nested $entry.title)
        }
    }
    if ($caseName -like 'heading-text-*') {
        $area = $recentSection
        if ($caseName -like 'heading-text-project-*') {
            $area = Add-Section $sidebarRoot 'Projects' 'Expanded' -RawSection
            $null = Add-Row $area.list 'Project witness'
        }
        $null = $area.owner.Children.Remove($area.header)
        $wrapper = [Node]::new($area.owner, 'Text', $area.header.Name, 'flex min-w-0 flex-1')
        if ($caseName -eq 'heading-text-nested') {
            $wrapper = [Node]::new($wrapper, 'Text', $area.header.Name, 'flex min-w-0 flex-1')
        }
        $wrapper.Children.Add($area.header)
        $area.header.Parent = $wrapper
        switch ($caseName) {
            'heading-text-wrong-name' { $wrapper.Name = 'Different' }
            'heading-text-extra-child' { $null = [Node]::new($wrapper, 'Button', 'More', '') }
            'heading-text-disabled' { $wrapper.IsEnabled = $false }
            'heading-text-foreign' { $wrapper.LabeledBy = $sidebarRoot }
            'heading-text-wrong-id' { $wrapper.AutomationId = $foreign }
            'heading-text-collapsed' { Add-State $wrapper 'Collapsed' }
        }
        if (!$caseName.EndsWith('absent')) { Attach-Actions (Add-Row $area.list $entry.title) }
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
$results += @(foreach ($scenario in 'late-target','still-mounted','closed','empty','absent',
        'other-folded','other-loading','other-folded-with-list','other-folded-disabled',
        'other-folded-no-refresh','seen-before','other-folded-target','issued','protected',
        'delayed-collapse','delayed-expand','other-delayed-both','no-scroll-provider',
        'occluded-collapse','occluded-expand','stalled-provider') {
    $RefreshOnly = $true
    $RecentsScope = $scenario -like 'other-*'
    $recentsOnly = $false
    $retryable = @()
    if ($scenario -eq 'other-folded-no-refresh') { $RefreshOnly = $false }
    $refreshed = $false
    $entry = @{ id = $id; tag = "[CT:$id]"; title = "[CT:$id] Synthetic target"; short = $null }
    $entries = @($entry)
    $targets = @{$id = $entry}
    $removed = @()
    $remaining = @()
    $archiveCounter = [FakePattern]::new()
    $fixtureWindow = [Node]::new($null, 'Window', 'Fixture', '')
    $sidebarRoot = [Node]::new($fixtureWindow, 'Group', '', 'sidebar-foreground')
    $section = Add-Section $sidebarRoot 'Recents' 'Expanded'
    $null = Add-Row $section.list 'Recent witness'
    if ($scenario -in 'issued','protected') {
        $RefreshOnly = $false
        $stillHere = Add-Row $section.list $entry.title
        Attach-Actions $stillHere
        $archiveCounter.DetachOnInvoke = $null
        if ($scenario -eq 'protected') { $stillHere.ClassName += ' selected' }
    }
    if ($RecentsScope) {
        $projects = Add-Section $sidebarRoot 'Projects' 'Expanded'
        $projectItem = [Node]::new($projects.list, 'ListItem', '', '')
        $folder = [Node]::new($projectItem, 'Group', 'Other project', 'group/cwd')
        $folderButton = [Node]::new($folder, 'Button', 'Other project', 'sidebar-item group/folder-row')
        $folderState = if ($scenario -eq 'other-loading') { 'Expanded' } else { 'Collapsed' }
        Add-State $folderButton $folderState
        if ($scenario -eq 'other-folded-disabled') { $folderButton.IsEnabled = $false }
        if ($scenario -eq 'other-folded-with-list') {
            $nested = [Node]::new($folder, 'List', '', '')
            $null = Add-Row $nested 'Hidden'
        }
        $foreignToggle = $folderButton.Patterns['expand']
    }
    $toggle = $section.header.Patterns['expand']
    $toggle.Owner = $section.owner
    $toggle.ListNode = $section.list
    $toggle.KeepMounted = $scenario -eq 'still-mounted'
    $toggle.DeferCollapse = $scenario -in 'delayed-collapse','other-delayed-both'
    $toggle.DeferExpand = $scenario -in 'delayed-expand','other-delayed-both','no-scroll-provider'
    if ($scenario -eq 'occluded-collapse') { $toggle.DeferCollapse = $true; $toggle.MissedLayoutUpdates = 1 }
    if ($scenario -eq 'occluded-expand') { $toggle.DeferExpand = $true; $toggle.MissedLayoutUpdates = 2 }
    if ($scenario -eq 'stalled-provider') { $toggle.DeferExpand = $true; $toggle.MissedLayoutUpdates = 50 }
    if ($scenario -ne 'no-scroll-provider') { $section.header.Patterns['scroll'] = $toggle }
    if ($scenario -eq 'closed') {
        $toggle.ExpandCollapseState = 'Collapsed'
        $null = $section.owner.Children.Remove($section.list)
        $section.list.Parent = $null
    }
    if ($scenario -in 'late-target','empty','seen-before','other-folded-target') {
        $toggle.Replacement = [Node]::new($null, 'List', '', '')
        if ($scenario -in 'late-target','other-folded-target') {
            $null = Add-Row $toggle.Replacement 'Recent witness'
            Attach-Actions (Add-Row $toggle.Replacement $entry.title)
        }
        if ($scenario -eq 'seen-before') {
            Attach-Actions (Add-Row $section.list $entry.title)
            $null = Add-Row $toggle.Replacement 'Recent witness'
        }
    }
    $reason = ''
    $status = 'returned'
    try { . $batch } catch {
        $reason = $_.Exception.Message
        $status = if ($_.TargetObject -is [string] -and $_.FullyQualifiedErrorId -ceq $reason) {
            'blocked'
        } else { 'harness-error' }
    }
    $pass = $status -ne 'harness-error' -and !$archiveCounter.Calls -and !$removed.Count
    if ($RecentsScope) {
        $pass = $pass -and !$foreignToggle.Collapses -and !$foreignToggle.Expands -and
            $foreignToggle.ExpandCollapseState.ToString() -eq $folderState
    }
    if ($scenario -in 'issued','protected') {
        $issued = [int]($scenario -eq 'issued')
        $pass = $status -eq 'returned' -and !$toggle.Collapses -and !$toggle.Expands -and
            !$removed.Count -and $remaining.Count -eq 1 -and $remaining[0] -ceq $id -and
            $archiveCounter.Calls -eq $issued -and $retryable.Count -eq $issued -and
            (!$issued -or $retryable[0] -ceq $id)
    } elseif (!$RefreshOnly) {
        $pass = $pass -and !$toggle.Collapses -and !$toggle.Expands -and
            $status -eq 'returned' -and !$remaining.Count -and $recentsOnly
    } elseif ($scenario -eq 'stalled-provider') {
        $pass = $pass -and $status -eq 'blocked' -and $toggle.Scrolls -eq 3 -and
            $toggle.Collapses -eq 1 -and $toggle.Expands -eq 1
    } elseif ($scenario -eq 'no-scroll-provider') {
        $pass = $pass -and $status -eq 'blocked' -and !$toggle.Scrolls -and
            $toggle.Collapses -eq 1 -and $toggle.Expands -eq 1
    } elseif ($scenario -eq 'closed') {
        $pass = $pass -and !$toggle.Collapses -and !$toggle.Expands -and !$toggle.Scrolls -and
            $toggle.ExpandCollapseState -eq 'Collapsed' -and !$section.list.Parent
    } else {
        $pass = $pass -and $toggle.Collapses -eq 1 -and $toggle.Expands -eq 1 -and
            $toggle.ExpandCollapseState -eq 'Expanded' -and $toggle.ListNode.Parent -eq $section.owner -and
            $section.owner.Children.Contains($toggle.ListNode)
    }
    if ($scenario -like '*delayed-*' -or $scenario -like 'occluded-*') {
        $expectedScrolls = if ($scenario -eq 'occluded-expand') { 3 }
            elseif ($scenario -in 'other-delayed-both','occluded-collapse') { 2 } else { 1 }
        $pass = $pass -and $toggle.Scrolls -eq $expectedScrolls -and $status -eq 'returned' -and
            $refreshed -is [bool] -and $refreshed -and !$remaining.Count
    } elseif ($scenario -in 'late-target','absent','other-folded','seen-before','other-folded-target') {
        $pass = $pass -and $status -eq 'returned' -and $refreshed -is [bool] -and $refreshed
        if ($scenario -eq 'other-folded') { $pass = $pass -and $recentsOnly }
        if ($scenario -in 'late-target','seen-before','other-folded-target') {
            $pass = $pass -and $remaining.Count -eq 1 -and $remaining[0] -ceq $id
        } else { $pass = $pass -and !$remaining.Count }
    } else { $pass = $pass -and !$refreshed }
    [pscustomobject]@{ case = "refresh-$scenario"; pass = $pass; reason = $reason
        status = $status; refreshed = $refreshed; remaining = $remaining; removed = $removed
        collapse = $toggle.Collapses; expand = $toggle.Expands; scroll = $toggle.Scrolls; archive = $archiveCounter.Calls }
})
$failures = @($results | Where-Object { !$_.pass })
$results | ConvertTo-Json -Depth 4 -Compress
if ($failures.Count) { exit 1 }

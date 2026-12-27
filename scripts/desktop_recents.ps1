using namespace System.Windows.Automation
param([switch]$RefreshOnly, [switch]$RecentsScope)
$ErrorActionPreference = 'Stop'
$WarningPreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'
$script:PSModuleAutoLoadingPreference = 'None'

function Of-Type($type) {
    [PropertyCondition]::new([AutomationElement]::ControlTypeProperty, $type)
}

function Get-Window {
    $conditions = @(foreach ($process in Get-Process -Name ChatGPT -ErrorAction SilentlyContinue) {
        if ([string]::Equals($process.Path, $exe, 'OrdinalIgnoreCase')) {
            [PropertyCondition]::new([AutomationElement]::ProcessIdProperty, $process.Id)
        }
    })
    if (!$conditions.Count) { throw 'window' }
    $condition = $conditions[0]
    if ($conditions.Count -gt 1) { $condition = [OrCondition]::new([Condition[]]$conditions) }
    $windows = [AutomationElement]::RootElement.FindAll([TreeScope]::Children, $condition)
    if ($windows.Count -ne 1) { throw 'window' }
    $info = $windows[0].Current
    if (!$info.NativeWindowHandle -or $info.IsOffscreen -or !$info.IsEnabled -or
        ![string]::Equals((Get-Process -Id $info.ProcessId).Path, $exe, 'OrdinalIgnoreCase')) { throw 'window' }
    $window = [AutomationElement]::FromHandle([IntPtr]$info.NativeWindowHandle)
    if (![Automation]::Compare($window, $windows[0])) { throw 'window changed' }
    if ($RefreshOnly) {
        $client = Get-Process -Id $info.ProcessId -ErrorAction Stop
        $started = $client.StartTime.ToFileTimeUtc()
        if ($started -le 0 -or $client.HasExited -or
            ![string]::Equals($client.Path, $exe, 'OrdinalIgnoreCase') -or
            $window.Current.ProcessId -ne $client.Id -or
            $window.Current.NativeWindowHandle -ne $info.NativeWindowHandle) { throw 'client changed' }
        $identity = $client.Id.ToString([Globalization.CultureInfo]::InvariantCulture) + '/' +
            $started.ToString([Globalization.CultureInfo]::InvariantCulture)
        if ($view.instance -and ($view.instance -cne $identity -or
            ![Automation]::Compare($view.originalWindow, $window))) { throw 'client changed' }
        if (!$view.instance) {
            $view.instance = $identity
            $view.originalWindow = $window
        }
    }
    $window
}

function Get-Cached($root, $condition) {
    $scope = $cache.Activate()
    try { $root.FindAll([TreeScope]::Descendants, $condition) }
    finally { $scope.Dispose() }
}

function Find-Node($nodes, $element, $type) {
    foreach ($node in $nodes) {
        if ($node.Cached.ControlType -eq $type -and [Automation]::Compare($node, $element)) { return $node }
    }
}

function Test-ChatRow($info) {
    if ($info.ClassName -cnotmatch $rowClass -or $info.ClassName -cmatch '(?:^|\s)group/folder-row(?:\s|$)') { return $false }
    $info.ControlType -eq [ControlType]::Group -or
        ($info.ControlType -eq [ControlType]::Button -and
         $info.ClassName -cmatch '(?:^|\s)data-\[app-action-sidebar-thread-selected=true\]:')
}

function Get-RowElements($root) {
    # Cache both row types in one provider call, including offscreen rows.
    foreach ($node in Get-Cached $root ([Condition]::TrueCondition)) {
        $info = $node.Cached
        if ($info.ClassName -cmatch $rowClass -and (Test-ChatRow $info)) {
            if ([string]::IsNullOrWhiteSpace($info.Name)) { throw 'unreadable row' }
            $node
        }
    }
}

function Test-Active($element, $info) {
    $selection = $null
    $info.HasKeyboardFocus -or $info.ClassName -match $activeClass -or
        ($element.TryGetCurrentPattern([SelectionItemPattern]::Pattern, [ref]$selection) -and $selection.Current.IsSelected)
}

function Get-Branch($row, $protect, $targetId = $null) {
    $parent = $walker.GetParent($row)
    $owner = $null
    $item = $null
    $node = $parent
    while ($node -and ![Automation]::Compare($node, $view.anchors[1])) {
        $info = $node.Current
        if ($info.ClassName -cmatch $rowClass) { throw 'nested row' }
        if ($protect -and (Test-Active $node $info)) { return }
        if ($targetId -and !$owner -and $info.ControlType -eq [ControlType]::Hyperlink) {
            $route = Get-LinkId $node
            if ($route -and $route -ine $targetId) { throw 'foreign enclosing thread link' }
        }
        if (!$owner -and $info.ControlType -eq [ControlType]::List) { $owner = $node }
        if (!$owner -and $info.ControlType -eq [ControlType]::ListItem) {
            if ($item) { throw 'nested list item' }
            $item = $node
        }
        $node = $walker.GetParent($node)
    }
    if (!$node) { throw 'detached row' }
    @{ owner = $owner; item = $item }
}

function Test-OwnedRow($row, $owner) {
    $branch = Get-Branch $row $false
    $branch.item -and $branch.owner -and [Automation]::Compare($branch.owner, $owner)
}

# A control inside another ListItem or sidebar row cannot act for its outer row.
function Test-InRow($node, $row) {
    while ($node) {
        if ([Automation]::Compare($node, $row)) { return $true }
        $info = $node.Current
        if ($info.ControlType -eq [ControlType]::ListItem -or $info.ControlType -eq [ControlType]::List -or
            $info.ClassName -cmatch $rowClass) { break }
        $node = $walker.GetParent($node)
    }
    $false
}

function Get-LinkId($link) {
    $value = $null
    $ids = @($link.Current.AutomationId)
    if ($link.TryGetCurrentPattern([ValuePattern]::Pattern, [ref]$value)) { $ids += $value.Current.Value }
    $id = $null
    foreach ($hint in $ids) {
        if ($hint -imatch "\A(?:codex://threads/)?($uuid)\z") {
            if ($id -and $id -ine $Matches[1]) { throw 'thread identity' }
            $id = $Matches[1]
        } elseif ($hint -like 'codex://threads/*') { throw 'thread link' }
    }
    $id
}

# Desktop may wrap a section toggle in a single, identically named Text node.
function Get-HeadingRoot($button) {
    $parent = $walker.GetParent($button)
    if (!$parent -or $parent.Current.ControlType -ne [ControlType]::Text) { return $button }
    $info = $parent.Current
    $state = $null
    $children = $parent.FindAll([TreeScope]::Children, [Condition]::TrueCondition)
    if (!$info.IsEnabled -or [string]::IsNullOrWhiteSpace($info.Name) -or !$info.Name.Equals($button.Current.Name) -or
        $info.LabeledBy -or $info.AutomationId -or $info.ClassName -cmatch $rowClass -or
        $parent.TryGetCurrentPattern([ExpandCollapsePattern]::Pattern, [ref]$state) -or
        $children.Count -ne 1 -or ![Automation]::Compare($children[0], $button) -or
        $walker.GetParent($parent).Current.ControlType -ne [ControlType]::Group) { throw 'ambiguous heading wrapper' }
    $parent
}

function Get-SidebarNodes($final = $false) {
    $window = Get-Window
    $heads = @(Get-Cached $window $headingCondition | Where-Object { $_.Cached.ClassName -cmatch $toggleClass })
    if ($heads.Count -ne 1 -or !$heads[0].Current.IsEnabled) { throw 'heading' }
    $head = $heads[0]
    $expand = $null
    if ($head.TryGetCurrentPattern([ExpandCollapsePattern]::Pattern, [ref]$expand) -and
        $expand.Current.ExpandCollapseState -ne [ExpandCollapseState]::Expanded) { throw 'collapsed' }
    $headingRoot = Get-HeadingRoot $head
    $section = $walker.GetParent($headingRoot)
    if (!$section -or $section.Current.ControlType -ne [ControlType]::Group -or !$section.Current.IsEnabled) { throw 'section' }
    $toggles = @(Get-Cached $section $buttonCondition | Where-Object { $_.Cached.ClassName -cmatch $toggleClass })
    # The raw parent may be a layout group omitted by UIA's control view.
    # Require a matching header when the section does expose its own controls.
    if ($toggles.Count -gt 1 -or ($toggles.Count -eq 0 -and $section.Current.IsControlElement) -or
        ($toggles.Count -eq 1 -and ![Automation]::Compare($head, $toggles[0]))) { throw 'ambiguous section' }
    $sidebar = $walker.GetParent($section)
    while ($sidebar -and ![Automation]::Compare($sidebar, $window)) {
        if ($sidebar.Current.ControlType -eq [ControlType]::Group -and
            $sidebar.Current.ClassName -cmatch '(?:^|\s)sidebar-foreground(?:\s|$)') { break }
        $sidebar = $walker.GetParent($sidebar)
    }
    if (!$sidebar -or [Automation]::Compare($sidebar, $window) -or $sidebar.Current.IsOffscreen -or
        !$sidebar.Current.IsEnabled) { throw 'sidebar' }

    $lists = $section.FindAll([TreeScope]::Descendants, $listCondition)
    $anchors = @($window, $sidebar, $section, $head, $headingRoot) + @($lists | ForEach-Object { $_ })
    if ($view.anchors) {
        if ($anchors.Count -ne $view.anchors.Count) { throw 'lists changed' }
        for ($i = 0; $i -lt $anchors.Count; $i++) {
            if (![Automation]::Compare($anchors[$i], $view.anchors[$i])) { throw 'view changed' }
        }
    }
    $view.anchors = $anchors
    # A section header or an empty list shell cannot attest that Recents loaded.
    if (!$lists.Count) { throw 'no Recents list' }
    $proofs = @(foreach ($list in $lists) {
        $readable = $null
        if (!$list.Current.IsEnabled) { throw 'disabled list' }
        foreach ($row in Get-RowElements $list) {
            if (Test-OwnedRow $row $list) { $readable = $row; break }
        }
        if (!$readable) { throw 'no readable Recents items' }
        @{ list = $list; row = $readable }
    })

    if ($final) {
        $mountedLists = @(Get-Cached $sidebar $listCondition)
        foreach ($prior in $invoked.Values) {
            if (!$prior.witness -or !(Find-Node $mountedLists $prior.owner ([ControlType]::List))) { continue }
            $prior.mounted = Get-RowElements $prior.owner | Where-Object {
                [Automation]::Compare($_, $prior.witness) -and (Test-OwnedRow $_ $prior.owner)
            } | Select-Object -First 1
        }
    }
    # Class and control type can change during archive. Classify the last mounted tree.
    $nodes = @(Get-Cached $sidebar ([Condition]::TrueCondition))
    if (!(Find-Node $nodes $head ([ControlType]::Button)) -or
        ![Automation]::Compare((Get-HeadingRoot $head), $headingRoot) -or
        ![Automation]::Compare($walker.GetParent($headingRoot), $section) -or
        ($section.Current.IsControlElement -and !(Find-Node $nodes $section ([ControlType]::Group)))) { throw 'view changed' }
    foreach ($proof in $proofs) {
        $row = Find-Node $nodes $proof.row $proof.row.Cached.ControlType
        if (!(Find-Node $nodes $proof.list ([ControlType]::List)) -or !$row -or !(Test-ChatRow $row.Cached) -or
            [string]::IsNullOrWhiteSpace($row.Cached.Name) -or !(Test-OwnedRow $row $proof.list)) { throw 'no readable Recents items' }
    }
    $view.sections = @(foreach ($node in $nodes) {
        if ($node.Cached.ControlType -ne [ControlType]::Button) { continue }
        if ($node.Cached.ClassName -cmatch '(?:^|\s)group/folder-row(?:\s|$)') {
            $owner = $walker.GetParent($node)
            while ($owner -and ![Automation]::Compare($owner, $sidebar)) {
                $info = $owner.Current
                if ($info.ControlType -eq [ControlType]::Group -and $info.ClassName -cmatch '(?:^|\s)group/cwd(?:\s|$)') {
                    @{ header = $node; owner = $owner; folder = $true }
                    break
                }
                if ($info.ControlType -in [ControlType]::ListItem, [ControlType]::List) { break }
                $owner = $walker.GetParent($owner)
            }
            continue
        }
        if ($node.Cached.ClassName -cnotmatch $toggleClass) { continue }
        $rawOwner = $walker.GetParent((Get-HeadingRoot $node))
        $owner = $rawOwner
        # UIA can project a header through header-only layout groups. A layout
        # group containing its own list is already the section boundary.
        while ($owner -and ![Automation]::Compare($owner, $section) -and ![Automation]::Compare($owner, $sidebar)) {
            if ($owner.Current.IsControlElement -or $owner.FindAll([TreeScope]::Descendants, $listCondition).Count) { break }
            $owner = $walker.GetParent($owner)
        }
        if (!$owner) { throw 'unmounted section heading' }
        @{ header = $node; owner = $owner; projected = ![Automation]::Compare($rawOwner, $owner) }
    })
    # A projected header needs a list in the same branch. A sibling project's
    # list can reach the same layout container after passing its own section.
    foreach ($list in $nodes) {
        if ($list.Cached.ControlType -ne [ControlType]::List) { continue }
        $parent = $walker.GetParent($list)
        while ($parent) {
            $bindings = @($view.sections | Where-Object { [Automation]::Compare($_.owner, $parent) })
            if ($bindings.Count) {
                foreach ($binding in $bindings) {
                    if ($binding.projected) {
                        # Navigation beside an unmounted section cannot prove that its chat list loaded.
                        $chat = Get-RowElements $list | Where-Object { Test-OwnedRow $_ $list } | Select-Object -First 1
                        if (!$chat) {
                            $label = $list.Current.LabeledBy
                            if (!$label -or ![Automation]::Compare($label, $binding.header)) { continue }
                        }
                    }
                    $binding.ownsList = $true
                }
                break
            }
            if ([Automation]::Compare($parent, $sidebar)) { break }
            $parent = $walker.GetParent($parent)
        }
    }
    $view.links = @{}
    foreach ($link in $nodes) {
        if ($link.Cached.ControlType -ne [ControlType]::Hyperlink) { continue }
        $id = Get-LinkId $link
        if (!$id -or !$targets.ContainsKey($id)) { continue }
        $parent = $walker.GetParent($link)
        while ($parent -and ![Automation]::Compare($parent, $sidebar)) {
            if (Test-ChatRow $parent.Current) { break }
            $parent = $walker.GetParent($parent)
        }
        if (!$parent -or [Automation]::Compare($parent, $sidebar)) {
            # A native link can wrap one chat row within its own list item.
            $wrapped = @(Get-RowElements $link | Where-Object { Test-InRow ($walker.GetParent($_)) $link })
            if ($wrapped.Count -ne 1) { throw 'ambiguous thread link' }
            $parent = $wrapped[0]
        } elseif (!(Test-InRow $link $parent)) { throw 'foreign thread link' }
        if ($view.links[$id] -and ![Automation]::Compare($view.links[$id], $parent)) { throw 'ambiguous thread link' }
        $view.links[$id] = $parent
    }
    $nodes
}

function Find-Target($nodes, $entry) {
    if ($entry.ambiguous) { throw 'ambiguous title' }
    $hit = $null
    $threadUri = "codex://threads/$($entry.id)"
    $hints = @(foreach ($node in $nodes) {
        $info = $node.Cached
        $sidebarItem = $info.ClassName -cmatch $rowClass
        $isChat = $sidebarItem -and (Test-ChatRow $info)
        if ($isChat -and [string]::IsNullOrWhiteSpace($info.Name)) { throw 'unreadable sidebar row' }
        $valueMatches = $false
        if ($info.ControlType -eq [ControlType]::ListItem -or $sidebarItem) {
            $value = $node.GetCachedPropertyValue([ValuePattern]::ValueProperty, $true)
            $valueMatches = $value -is [string] -and ($value -ieq $entry.id -or $value -ieq $threadUri)
        }
        if (([string]$info.Name).IndexOf($entry.tag, [StringComparison]::OrdinalIgnoreCase) -lt 0 -and
            $info.AutomationId -ine $entry.id -and $info.AutomationId -ine $threadUri -and !$valueMatches) { continue }
        if ($isChat) {
            if ($hit -or !($entry.title.Equals($info.Name) -or $info.Name.Equals($entry.short))) { throw 'ambiguous title' }
            $hit = $node
        }
        $node
    })
    $linked = $view.links[$entry.id]
    if ($linked -and (!$hit -or ![Automation]::Compare($linked, $hit))) { throw 'thread link changed' }
    if (!$hit -and $hints.Count) { throw 'unverified marked item' }
    if ($hit -and $hints.Count -gt 1) {
        $branch = Get-Branch $hit $false
        foreach ($hint in $hints) {
            if ($branch.item -and [Automation]::Compare($hint, $branch.item)) { continue }
            if ($linked -and $hint.Cached.ControlType -eq [ControlType]::Hyperlink -and
                (Get-LinkId $hint) -ieq $entry.id -and (Test-InRow ($walker.GetParent($hit)) $hint)) { continue }
            if (!(Test-InRow $hint $hit)) { throw 'ambiguous title' }
        }
    }
    $known = $entry.row
    if ($known -and (!$hit -or ![Automation]::Compare($hit, $known))) {
        foreach ($node in $nodes) {
            if ([Automation]::Compare($node, $known)) { throw 'row renamed' }
        }
    }
    $hit
}

function Assert-NotCollapsed($element, $allowLeaf = $false) {
    if (!$element.Current.IsEnabled) { throw 'disabled list or section' }
    $state = $null
    if ($element.TryGetCurrentPattern([ExpandCollapsePattern]::Pattern, [ref]$state) -and
        $state.Current.ExpandCollapseState -ne [ExpandCollapseState]::Expanded -and
        !($allowLeaf -and $state.Current.ExpandCollapseState -eq [ExpandCollapseState]::LeafNode)) { throw 'closed section' }
}

# Desktop also exposes navigation buttons and project folders as lists.
# Recognize their concrete controls only after checking every ancestor.
function Test-DirectChildren($parent, $expected, $allowDecoration = $false) {
    $raw = $walker.GetFirstChild($parent)
    if ($allowDecoration -and $raw -and !$raw.Current.IsControlElement) {
        $info = $raw.Current
        if ($info.ControlType -ne [ControlType]::Group -or !$info.IsEnabled -or $info.Name -or
            $info.AutomationId -or $info.LabeledBy -or $walker.GetFirstChild($raw) -or
            $info.ClassName -cnotmatch '(?:^|\s)pointer-events-none(?:\s|$)' -or
            $info.ClassName -cnotmatch '(?:^|\s)absolute(?:\s|$)') { return $false }
        $raw = $walker.GetNextSibling($raw)
    }
    foreach ($child in $expected) {
        if (!$raw -or ![Automation]::Compare($raw, $child)) { return $false }
        $raw = $walker.GetNextSibling($raw)
    }
    return !$raw
}

function Test-ProjectedFolder($item, $groups, $cwd, $nearest) {
    if (!$nearest -or $nearest.folder -or $nearest.header.Current.Name -cnotin 'Projects', (-join [char[]](0x9879,0x76ee)) -or
        $item.Current.AutomationId -or $item.Current.LabeledBy -or
        $cwd.Current.ControlType -ne [ControlType]::Group -or
        !$cwd.Current.IsEnabled -or $cwd.Current.AutomationId -or $cwd.Current.LabeledBy -or
        !(Test-DirectChildren $item @($cwd)) -or $groups.Count -notin 1,2 -or !(Test-DirectChildren $cwd $groups $true)) { return $false }
    foreach ($group in $groups) {
        $info = $group.Current
        if ($info.ControlType -ne [ControlType]::Group -or $info.ClassName -cnotmatch '(?:^|\s)contents(?:\s|$)' -or
            $info.Name -or $info.AutomationId -or $info.LabeledBy -or !$info.IsEnabled) { return $false }
    }
    foreach ($control in $cwd.FindAll([TreeScope]::Descendants, [Condition]::TrueCondition)) {
        if (!$control.Current.IsEnabled) { return $false }
    }
    $button = $walker.GetFirstChild($groups[0])
    if (!$button -or !$button.Current.IsControlElement -or $walker.GetNextSibling($button) -or
        $button.Current.ControlType -ne [ControlType]::Button -or
        $button.Current.ClassName -cnotmatch $rowClass -or $button.Current.ClassName -cnotmatch '(?:^|\s)group/folder-row(?:\s|$)' -or
        [string]::IsNullOrWhiteSpace($button.Current.Name) -or $button.Current.LabeledBy -or $button.Current.AutomationId) { return $false }
    if ($groups.Count -eq 2) {
        $body = @($groups[1].FindAll([TreeScope]::Children, [Condition]::TrueCondition))
        if ($body.Count -ne 1) { return $false }
        if ($body[0].Current.ControlType -eq [ControlType]::List) {
            $chat = Get-RowElements $body[0] | Where-Object { Test-OwnedRow $_ $body[0] } | Select-Object -First 1
            if (!$chat) { return $false }
            Assert-OpenList $body[0]
        } elseif ($body[0].Current.ControlType -ne [ControlType]::Text -or !(Test-EmptyFolder $groups[1])) { return $false }
    }
    return $true
}

function Get-NavigationListKind($list, $nearest) {
    $kind = 'navigation'
    $items = @($list.FindAll([TreeScope]::Children, [Condition]::TrueCondition))
    if (!$items.Count) { return }
    foreach ($item in $items) {
        if ($item.Current.ControlType -ne [ControlType]::ListItem -or !$item.Current.IsEnabled) { return }
        $children = @($item.FindAll([TreeScope]::Children, [Condition]::TrueCondition))
        $raw = $walker.GetFirstChild($item)
        if ($raw -and !$raw.Current.IsControlElement -and $raw.Current.ClassName -cmatch '(?:^|\s)group/cwd(?:\s|$)') {
            if (![Automation]::Compare($walker.GetParent($item), $list) -or
                !(Test-ProjectedFolder $item $children $raw $nearest)) { return }
            # Reuse the ordinary folder and nested row checks on the raw owner.
            $children = @($raw)
        }
        if ($children.Count -ne 1) { return }
        $cell = $children[0].Current
        if (!$cell.IsEnabled) { return }
        # Newer Desktop exposes a project shortcut directly under its ListItem.
        if ($cell.ControlType -eq [ControlType]::Button -and $cell.ClassName -cmatch $rowClass -and
            $cell.ClassName -cmatch '(?:^|\s)group/folder-row(?:\s|$)') {
            if (!$nearest -or $nearest.folder -or [string]::IsNullOrWhiteSpace($cell.Name) -or
                $item.Current.Name -cne $cell.Name -or
                ($cell.LabeledBy -and ![Automation]::Compare($cell.LabeledBy, $nearest.header))) { return }
            $state = $null
            if ($children[0].TryGetCurrentPattern([ExpandCollapsePattern]::Pattern, [ref]$state) -and
                $state.Current.ExpandCollapseState -ne [ExpandCollapseState]::LeafNode) { return }
            $kind = 'folders'
            continue
        }
        if ($cell.ControlType -eq [ControlType]::Button -and $cell.ClassName -cmatch $rowClass -and
            !(Test-ChatRow $cell) -and $cell.ClassName -cnotmatch '(?:^|\s)group/folder-row(?:\s|$)') {
            if (![string]::IsNullOrWhiteSpace($cell.Name)) { continue }
            if ($nearest -or $items.Count -ne 1 -or $item.Current.Name -cne 'dot' -or $cell.Name -or
                $list.Current.Name -or $list.Current.LabeledBy -or $list.Current.AutomationId -or
                $item.Current.LabeledBy -or $item.Current.AutomationId -or $cell.LabeledBy -or $cell.AutomationId -or
                !(Test-DirectChildren $list $items) -or !(Test-DirectChildren $item $children) -or
                $walker.GetFirstChild($children[0])) { return }
            $header = $walker.GetParent($list)
            if ($header.Current.ControlType -eq [ControlType]::Group -and
                $header.Current.ClassName -cmatch '(?:^|\s)gap-\(--sidebar-navigation-header-gap\)(?:\s|$)' -and
                [Automation]::Compare($walker.GetParent($header), $view.anchors[1])) { return 'navigation' }
            return
        }
        if ($cell.ControlType -ne [ControlType]::Group -or $cell.ClassName -cnotmatch '(?:^|\s)group/cwd(?:\s|$)') { return }
        $folder = @($children[0].FindAll([TreeScope]::Descendants, $buttonCondition) | Where-Object {
            $_.Current.ClassName -cmatch $rowClass -and $_.Current.ClassName -cmatch '(?:^|\s)group/folder-row(?:\s|$)'
        })
        if ($folder.Count -ne 1 -or !$folder[0].Current.IsEnabled) { return }
        foreach ($row in Get-RowElements $children[0]) {
            $branch = Get-Branch $row $false
            if (!$branch.item -or !$branch.owner -or [Automation]::Compare($branch.owner, $list)) { return }
        }
        $kind = 'folders'
    }
    return $kind
}

function Test-EmptyFolder($owner) {
    # An expanded folder may show a native empty-state label instead of a list.
    $emptyNames = 'No chats', 'No chats yet', (-join [char[]](0x6682,0x65e0,0x804a,0x5929))
    $labels = @($owner.FindAll([TreeScope]::Descendants, [Condition]::TrueCondition) | Where-Object {
        $_.Current.ControlType -eq [ControlType]::Text -and $_.Current.Name -cin $emptyNames
    })
    if ($labels.Count -ne 1) { return $false }
    $part = $walker.GetParent($labels[0])
    if (!$part -or $part.Current.ClassName -cnotmatch '(?:^|\s)text-codex-description(?:\s|$)') { return $false }
    while ($part -and ![Automation]::Compare($part, $owner)) {
        $info = $part.Current
        if (!$info.IsEnabled -or $info.ControlType -ne [ControlType]::Group -or $info.ClassName -cmatch $rowClass -or
            $info.ClassName -cmatch '(?:^|\s)group/cwd(?:\s|$)') { return $false }
        $part = $walker.GetParent($part)
    }
    return $null -ne $part
}

# Only an explicitly bound list can cross a named Chat history container.
function Get-LayoutBranch($node, $binding, $explicit = $false) {
    $owner = $binding.owner
    while ($node) {
        $parent = $walker.GetParent($node)
        if (!$parent) { return }
        if ([Automation]::Compare($parent, $owner)) { return $node }
        $info = $parent.Current
        $state = $null
        $label = $info.LabeledBy
        if ($label -and ![Automation]::Compare($label, $binding.header)) { throw 'foreign layout label' }
        $history = $explicit -and $info.Name -ceq 'Chat history'
        if ($info.ControlType -ne [ControlType]::Group -or !$info.IsEnabled -or
            (!$history -and (($binding.projected -and $info.IsControlElement) -or ![string]::IsNullOrWhiteSpace($info.Name))) -or
            ![string]::IsNullOrWhiteSpace($info.AutomationId) -or
            $info.ClassName -cmatch '(?:^|\s)(?:group/cwd|sidebar-item)(?:\s|$)' -or
            $parent.TryGetCurrentPattern([ExpandCollapsePattern]::Pattern, [ref]$state)) { return }
        $node = $parent
    }
}

function Get-OpenSection($list) {
    Assert-NotCollapsed $list
    $nearest = $null
    $parent = $walker.GetParent($list)
    while ($parent) {
        Assert-NotCollapsed $parent
        $owners = @(foreach ($binding in $view.sections) {
            if (![Automation]::Compare($binding.owner, $parent)) { continue }
            if ($binding.projected -and !$binding.ownsList) {
                if (!$nearest) { throw 'unverified list owner' }
                continue
            }
            $binding
        })
        if ($owners.Count -gt 1) { throw 'ambiguous list owner' }
        if ($owners.Count) {
            $binding = $owners[0]
            $label = $parent.Current.LabeledBy
            if ($label -and ![Automation]::Compare($label, $binding.header)) { throw 'foreign section label' }
            Assert-NotCollapsed $binding.header
            if (!$nearest) { $nearest = $binding }
        }
        if ([Automation]::Compare($parent, $view.anchors[1])) { break }
        $parent = $walker.GetParent($parent)
    }
    if (!$parent) { throw 'unmounted section' }
    $nearest
}

function Assert-OpenList($list, $absence = $false) {
    $nearest = Get-OpenSection $list
    if ($absence) {
        $readable = Get-RowElements $list | Where-Object { Test-OwnedRow $_ $list } | Select-Object -First 1
        $navigation = if (!$readable) { Get-NavigationListKind $list $nearest }
        if (!$readable -and !$navigation) { throw 'unverified list' }
        if (!$nearest -or (!$readable -and ($nearest.folder -or $navigation -ne 'folders'))) { return }
    }
    if ($nearest) {
        $name = $list.Current.Name
        $label = $list.Current.LabeledBy
        if ($label) {
            if (![Automation]::Compare($label, $nearest.header)) { throw 'foreign list label' }
        } elseif (![string]::IsNullOrWhiteSpace($name) -and $name -cne $nearest.header.Current.Name) {
            $title = $nearest.header.Current.Name
            if ($nearest.folder) {
                # Desktop localizes a folder's chat list as "<project> <suffix>".
                $suffix = ' ' + (-join [char[]](0x4e2d,0x7684,0x804a,0x5929))
                if ([string]::IsNullOrWhiteSpace($title) -or !$name.Equals($title + $suffix)) { throw 'foreign folder name' }
            } elseif ($nearest.projected -or
                !(($title -ceq 'Recents' -and $name -ceq 'Recent chats') -or
                  ($title -ceq 'Projects' -and $name -ceq 'Project chats'))) { throw 'foreign list name' }
        }
        $content = Get-LayoutBranch $list $nearest ([bool]$label)
        $headingNode = if ($nearest.folder) { $nearest.header } else { Get-HeadingRoot $nearest.header }
        $heading = Get-LayoutBranch $headingNode $nearest
        if (!$content -or !$heading -or [Automation]::Compare($heading, $content)) { throw 'unverified list layout' }
        if ($nearest.projected) {
            if ($absence -and !$readable -and !$label) { throw 'unbound folder list' }
            # An anonymous list in a shared container cannot attest to an unmounted section.
            if (!$label -and [string]::IsNullOrWhiteSpace($name)) {
                for ($part = $walker.GetFirstChild($nearest.owner); $part; $part = $walker.GetNextSibling($part)) {
                    if ([Automation]::Compare($part, $heading) -or [Automation]::Compare($part, $content)) { continue }
                    if ($part.Current.ControlType -notin [ControlType]::Group, [ControlType]::List, [ControlType]::ListItem) { continue }
                    $section = $view.sections | Where-Object { [Automation]::Compare($_.owner, $part) } | Select-Object -First 1
                    if (!$section) { throw 'ambiguous list layout' }
                }
            }
        }
        if ($absence) { $nearest.checked = $true }
    } else { throw 'unverified list owner' }
}

function Sync-RecentsHeader($original) {
    # An occluded Desktop window can stop publishing UIA layout changes.
    # Ask only the same authenticated Recents header to bring itself into view.
    $window = Get-Window
    $heads = @(Get-Cached $window $headingCondition | Where-Object { $_.Cached.ClassName -cmatch $toggleClass })
    if ($heads.Count -ne 1 -or ![Automation]::Compare($window, $original[0]) -or
        ![Automation]::Compare($heads[0], $original[3]) -or !$heads[0].Current.IsEnabled -or
        ![Automation]::Compare((Get-HeadingRoot $heads[0]), $original[4]) -or
        ![Automation]::Compare($walker.GetParent($original[4]), $original[2])) { throw 'view changed' }
    $ancestor = $walker.GetParent($original[2])
    while ($ancestor -and ![Automation]::Compare($ancestor, $window) -and
           ![Automation]::Compare($ancestor, $original[1])) {
        $ancestor = $walker.GetParent($ancestor)
    }
    if (!$ancestor -or ![Automation]::Compare($ancestor, $original[1]) -or
        !$original[1].Current.IsEnabled -or $original[1].Current.IsOffscreen -or
        !$original[2].Current.IsEnabled) { throw 'sidebar changed' }
    $scroll = $null
    if ($heads[0].TryGetCurrentPattern([ScrollItemPattern]::Pattern, [ref]$scroll)) {
        $scroll.ScrollIntoView()
    }
}

function Update-Recents {
    $original = $view.anchors
    $section = $original[2]
    $pattern = $null
    if (!$original[3].TryGetCurrentPattern([ExpandCollapsePattern]::Pattern, [ref]$pattern) -or
        $pattern.Current.ExpandCollapseState -ne [ExpandCollapseState]::Expanded) { throw 'not expanded' }
    try {
        $pattern.Collapse()
        for ($attempt = 0; $attempt -lt 40; $attempt++) {
            if ($pattern.Current.ExpandCollapseState -eq [ExpandCollapseState]::Collapsed -and
                !$section.FindAll([TreeScope]::Descendants, $listCondition).Count) { break }
            if ($attempt -in 4,12,24) { Sync-RecentsHeader $original }
            Start-Sleep -Milliseconds 50
        }
        if ($attempt -eq 40) { throw 'Recents still mounted' }
    } finally {
        $pattern.Expand()
    }

    for ($attempt = 0; $attempt -lt 40; $attempt++) {
        if ($pattern.Current.ExpandCollapseState -eq [ExpandCollapseState]::Expanded) {
            $lists = $section.FindAll([TreeScope]::Descendants, $listCondition)
            $ready = $lists.Count -gt 0
            foreach ($list in $lists) {
                if (!(Get-RowElements $list | Where-Object { Test-OwnedRow $_ $list } | Select-Object -First 1)) {
                    $ready = $false
                    break
                }
            }
            if ($ready) { break }
        }
        if ($attempt -in 4,12,24) { Sync-RecentsHeader $original }
        Start-Sleep -Milliseconds 50
    }
    if ($attempt -eq 40) { throw 'Recents not loaded' }
    Start-Sleep -Milliseconds 300
    # Lists may be replaced. Reauthenticate the entire tree and compare its fixed anchors.
    $view.anchors = $null
    $fresh = @(Get-SidebarNodes)
    for ($i = 0; $i -lt 5; $i++) {
        if (![Automation]::Compare($original[$i], $view.anchors[$i])) { throw 'view changed' }
    }
    if ($pattern.Current.ExpandCollapseState -ne [ExpandCollapseState]::Expanded) { throw 'collapsed' }
    $fresh
}

function Get-Action($row, $entry) {
    $branch = Get-Branch $row $true $entry.id
    if (!$branch) { return }
    $info = $row.Current
    if (!$branch.item -or !$branch.owner -or !$branch.item.Current.IsEnabled -or !$branch.owner.Current.IsEnabled -or
        !$info.IsEnabled -or !(Test-ChatRow $info)) { throw 'detached row' }
    Assert-OpenList $branch.owner
    $itemId = Get-LinkId $branch.item
    if ($itemId -and $itemId -ine $entry.id) { throw 'foreign list item' }
    foreach ($node in $branch.item.FindAll([TreeScope]::Descendants, [Condition]::TrueCondition)) {
        if ($node.Current.ClassName -cmatch $rowClass -and
            ![Automation]::Compare($node, $row)) { throw 'multiple chats in one list item' }
        if ($node.Current.ControlType -ne [ControlType]::Hyperlink) { continue }
        $route = Get-LinkId $node
        if ($route -and $route -ine $entry.id) { throw 'foreign list item link' }
    }
    $pin = $null
    $archive = $null
    $children = $row.FindAll([TreeScope]::Descendants, [Condition]::TrueCondition)
    foreach ($element in @($row) + @($children | ForEach-Object { $_ })) {
        $info = $element.Current
        if (Test-Active $element $info) { return }
        if ([Automation]::Compare($element, $row)) {
            $native = Get-LinkId $row
            if ($native -and $native -ine $entry.id) { throw 'thread identity' }
        } elseif ($info.ClassName -cmatch $rowClass) { throw 'nested row' }
        if ($info.ControlType -eq [ControlType]::Hyperlink) {
            $id = Get-LinkId $element
            if ($id -and ($id -ine $entry.id -or !(Test-InRow $element $row))) { throw 'thread link' }
        }
        if ($info.ControlType -ne [ControlType]::Button) { continue }
        if ([array]::IndexOf($unpinNames, $info.Name) -ge 0) { return }
        if ([array]::IndexOf($pinNames, $info.Name) -ge 0) {
            if ($pin) { throw 'ambiguous pin' }
            $pin = $element
        }
        if ([array]::IndexOf($archiveNames, $info.Name) -ge 0) {
            if ($archive) { throw 'ambiguous archive' }
            $archive = $element
        }
    }
    if (!$pin -or !$archive -or !$pin.Current.IsEnabled -or !$archive.Current.IsEnabled -or
        [array]::IndexOf($pinNames, $pin.Current.Name) -lt 0 -or
        [array]::IndexOf($archiveNames, $archive.Current.Name) -lt 0) { throw 'controls' }
    foreach ($button in $pin, $archive) {
        if (!(Test-InRow $button $row)) { throw 'foreign control' }
        $route = Get-LinkId $button
        if ($route -and $route -ine $entry.id) { throw 'foreign control identity' }
    }
    $null = $pin.GetCurrentPattern([InvokePattern]::Pattern)
    $invoke = $archive.GetCurrentPattern([InvokePattern]::Pattern)
    $name = $row.Current.Name
    if (!($entry.title.Equals($name) -or $name.Equals($entry.short))) { throw 'title changed' }
    @{ owner = $branch.owner; item = $branch.item; pin = $pin; archive = $archive; invoke = $invoke }
}

try {
    if (![Console]::IsInputRedirected) { throw 'stdin' }
    $raw = [IO.StreamReader]::new([Console]::OpenStandardInput(), [Text.Encoding]::UTF8).ReadToEnd().Trim()
    if (!$raw.StartsWith('{') -or !$raw.EndsWith('}')) { throw 'object' }
    Import-Module "$PSHOME\Modules\Microsoft.PowerShell.Utility\Microsoft.PowerShell.Utility.psd1"
    $titles = ConvertFrom-Json -InputObject $raw
    $uuid = '[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
    $targets = @{}
    $entries = @(foreach ($prop in $titles.PSObject.Properties) {
        $id = $prop.Name
        $tag = "[CT:$id]"
        $title = $prop.Value
        if ($id -cnotmatch "\A$uuid\z" -or $title -isnot [string] -or !$title.StartsWith("$tag ", 'Ordinal') -or
            [string]::IsNullOrWhiteSpace($title.Substring($tag.Length))) { throw 'target' }
        # Match Python's character slicing, including titles containing non-BMP text.
        $chars = [regex]::Matches($title, '[\uD800-\uDBFF][\uDC00-\uDFFF]|(?s:.)')
        $short = $null
        if ($chars.Count -gt 80) { $short = $title.Substring(0, $chars[79].Index) + [char]0x2026 }
        $targets[$id] = @{ id = $id; tag = $tag; title = $title; short = $short }
        $targets[$id]
    })
    # Windows PowerShell's JSON decoder silently coalesces duplicate keys.
    $tokens = [regex]::Matches($raw, '"(?:\\.|[^"\\])*"\s*(:)?')
    if (@($tokens | Where-Object { $_.Groups[1].Success }).Count -ne $entries.Count) { throw 'keys' }

    if ($RefreshOnly -and !$entries.Count) { throw 'empty refresh' }
    $removed = @()
    $remaining = @()
    $retryable = @()
    if ($entries.Count) {
        Import-Module "$PSHOME\Modules\Microsoft.PowerShell.Management\Microsoft.PowerShell.Management.psd1"
        Import-Module "$PSHOME\Modules\Appx\Appx.psd1"
        Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
        $package = @(Get-AppxPackage -Name OpenAI.Codex)
        if ($package.Count -ne 1 -or $package[0].Name -cne 'OpenAI.Codex' -or $package[0].SignatureKind -ne 'Store' -or
            $package[0].IsDevelopmentMode -or !$package[0].InstallLocation) { throw 'package' }
        $exe = Join-Path $package[0].InstallLocation 'app\ChatGPT.exe'
        # ASCII source also works with the Windows PowerShell 5.1 script decoder.
        $chat = -join [char[]](0x804a,0x5929)
        $pinNames = 'Pin chat', ((-join [char[]](0x7f6e,0x9876)) + $chat)
        $unpinNames = 'Unpin chat', ((-join [char[]](0x53d6,0x6d88)) + $pinNames[1])
        $archiveNames = 'Archive chat', ((-join [char[]](0x5f52,0x6863)) + $chat)
        $recentNames = [OrCondition]::new(
            [PropertyCondition]::new([AutomationElement]::NameProperty, 'Recents'),
            [PropertyCondition]::new([AutomationElement]::NameProperty, (-join [char[]](0x6700,0x8fd1))))
        $buttonCondition = Of-Type ([ControlType]::Button)
        $headingCondition = [AndCondition]::new($buttonCondition, $recentNames)
        $toggleClass = '(?:^|\s)group/section-toggle(?:\s|$)'
        $listCondition = Of-Type ([ControlType]::List)
        $rowClass = '(?:^|\s)sidebar-item(?:\s|$)'
        $activeClass = '(?:^|\s)(?:is-)?(?:active|selected)(?:\s|$)'
        $walker = [TreeWalker]::RawViewWalker
        $cache = [CacheRequest]::new()
        foreach ($property in 'ControlTypeProperty', 'ClassNameProperty', 'NameProperty', 'AutomationIdProperty') {
            $cache.Add([AutomationElement]::$property)
        }
        $cache.Add([ValuePattern]::ValueProperty)

        $view = @{}
        $invoked = @{}
        $recentsOnly = $false
        $nodes = @(Get-SidebarNodes)
        if ($RefreshOnly) {
            foreach ($entry in $entries) {
                $entry.seen = [bool](Find-Target $nodes $entry)
            }
            $nodes = @(Update-Recents)
        }
        # Remember each initially marked row, including protected rows later in the batch.
        foreach ($node in $nodes) {
            $info = $node.Cached
            if (!(Test-ChatRow $info) -or
                $info.Name -inotmatch "\A\[CT:($uuid)\]") { continue }
            $entry = $targets[$Matches[1]]
            if ($entry) {
                if ($entry.row) { $entry.ambiguous = $true }
                $entry.row = $node
            }
        }
        foreach ($entry in $entries) {
            if ($RefreshOnly) { break }
            $row = Find-Target $nodes $entry
            if (!$row -or !$entry.row) { continue }
            if (![Automation]::Compare($entry.row, $row)) { throw 'row changed' }
            $before = Get-Action $row $entry
            if (!$before) { continue }
            $witness = Get-RowElements $before.owner | Where-Object {
                ($_.Cached.Name -inotmatch "\[CT:($uuid)\]" -or !$targets.ContainsKey($Matches[1])) -and
                    (Test-OwnedRow $_ $before.owner)
            } | Select-Object -First 1
            $nodes = @(Get-SidebarNodes)
            $fresh = Find-Target $nodes $entry
            if (!$fresh -or ![Automation]::Compare($row, $fresh)) { throw 'row changed' }
            $action = Get-Action $fresh $entry
            if (!$action) { continue }
            foreach ($key in 'owner', 'item', 'pin', 'archive') {
                if (![Automation]::Compare($before[$key], $action[$key])) { throw 'control changed' }
            }
            $action.invoke.Invoke()
            $invoked[$entry.id] = @{ owner = $action.owner; witness = $witness }
        }
        if ($invoked.Count) {
            Start-Sleep -Milliseconds 200
            $nodes = @(Get-SidebarNodes $true)
        }
        foreach ($entry in $entries) {
            $row = Find-Target $nodes $entry
            if ($row) {
                $remaining += $entry.id
                # Only an issued, still eligible action can be reconsidered after
                # a separate refresh. A pinned or selected row stays protected.
                if (!$RefreshOnly -and $invoked.ContainsKey($entry.id) -and (Get-Action $row $entry)) {
                    $retryable += $entry.id
                }
                continue
            }
            if ($RefreshOnly -and $entry.seen) { $remaining += $entry.id }
            if (!$invoked.ContainsKey($entry.id)) {
                if (!$view.absenceChecked) {
                    foreach ($mounted in $nodes) {
                        if ($mounted.Cached.ControlType -eq [ControlType]::List) { Assert-OpenList $mounted $true }
                    }
                    foreach ($binding in $view.sections) {
                        if ($binding.checked) { continue }
                        if (!$binding.folder) { throw 'unverified section' }
                        # A folder without a child list may be an explicit leaf.
                        $part = $binding.header
                        $state = $null
                        if ($part.TryGetCurrentPattern([ExpandCollapsePattern]::Pattern, [ref]$state)) {
                            $folderState = $state.Current.ExpandCollapseState
                            if ($RecentsScope -and $folderState -eq [ExpandCollapseState]::Collapsed -and
                                $part.Current.IsEnabled -and !$binding.ownsList -and
                                !$binding.owner.FindAll([TreeScope]::Descendants, $listCondition).Count -and
                                !(Get-RowElements $binding.owner)) {
                                # Never open a user's folded project to certify Recents.
                                # Its unmounted contents are outside the narrower claim.
                                $recentsOnly = $true
                                $part = $walker.GetParent($part)
                            } elseif ($folderState -ne [ExpandCollapseState]::LeafNode -and
                                      !($folderState -eq [ExpandCollapseState]::Expanded -and
                                        (Test-EmptyFolder $binding.owner))) { throw 'folder list missing' }
                        }
                        while ($part -and ![Automation]::Compare($part, $binding.owner)) {
                            Assert-NotCollapsed $part ([Automation]::Compare($part, $binding.header))
                            $part = $walker.GetParent($part)
                        }
                        if (!$part) { throw 'folder changed' }
                        $null = Get-OpenSection $binding.owner
                    }
                    $view.absenceChecked = $true
                }
                continue
            }
            $prior = $invoked[$entry.id]
            Assert-OpenList $prior.owner
            if (!$prior.mounted) { throw 'list unloaded' }
            $peer = Find-Node $nodes $prior.witness $prior.witness.Cached.ControlType
            if (!$peer -or !(Test-ChatRow $peer.Cached) -or [string]::IsNullOrWhiteSpace($peer.Cached.Name) -or
                !(Test-OwnedRow $peer $prior.owner)) { throw 'list unloaded' }
            $removed += $entry.id
        }
        if ($RefreshOnly) { $refreshed = $true }
    }
    if ($RefreshOnly) {
        if (!$view.instance) { throw 'missing client' }
        $null = Get-Window
        $reply = @{refreshed=$refreshed; remaining=$remaining; instance=$view.instance}
    } else {
        $reply = @{removed=$removed; remaining=$remaining}
        if ($retryable.Count) { $reply.retryable = $retryable }
    }
    if ($recentsOnly) { $reply.scope = 'recents' }
    [Console]::Out.WriteLine((ConvertTo-Json -Compress $reply))
} catch { exit 1 }

using System;
using System.Collections.Generic;

public enum ControlType { Window, Button, List, ListItem, Hyperlink, Group, Text }
public enum TreeScope { Children, Descendants }
public enum ExpandCollapseState { Collapsed, Expanded, PartiallyExpanded, LeafNode }
public class ExpandCollapsePattern { public const string Pattern = "expand"; }
public class ScrollItemPattern { public const string Pattern = "scroll"; }
public class InvokePattern { public const string Pattern = "invoke"; }
public class ValuePattern { public const string Pattern = "value", ValueProperty = "value"; }
public class SelectionItemPattern { public const string Pattern = "selection"; }
public class Condition { public const string TrueCondition = "*"; }
public class Automation {
    public static bool Compare(Node left, Node right) { return Object.ReferenceEquals(left, right); }
}
public class RawWalker {
    public Node GetParent(Node node) { return node.Parent; }
    public Node GetFirstChild(Node node) { return node.Children.Count == 0 ? null : node.Children[0]; }
    public Node GetNextSibling(Node node) {
        if (node.Parent == null) return null;
        var siblings = node.Parent.Children;
        int next = siblings.IndexOf(node) + 1;
        return next == siblings.Count ? null : siblings[next];
    }
}
public class FakePattern {
    public FakePattern Current { get { return this; } }
    public ExpandCollapseState ExpandCollapseState;
    public bool IsSelected = false;
    public string Value = "";
    public int Calls;
    public Node DetachOnInvoke;
    public Node Owner, ListNode, Replacement;
    public bool KeepMounted;
    public int Collapses, Expands, Scrolls;
    public int MissedLayoutUpdates;
    public bool DeferCollapse, DeferExpand;
    private Action publish;
    public void ScrollIntoView() {
        Scrolls++;
        if (MissedLayoutUpdates > 0) { MissedLayoutUpdates--; return; }
        var next = publish;
        publish = null;
        if (next != null) next();
    }
    public void Collapse() {
        Collapses++;
        if (DeferCollapse) { publish = ApplyCollapse; return; }
        ApplyCollapse();
    }
    private void ApplyCollapse() {
        ExpandCollapseState = ExpandCollapseState.Collapsed;
        if (!KeepMounted) {
            Owner.Children.Remove(ListNode);
            ListNode.Parent = null;
        }
    }
    public void Expand() {
        Expands++;
        if (DeferExpand) { publish = ApplyExpand; return; }
        ApplyExpand();
    }
    private void ApplyExpand() {
        ExpandCollapseState = ExpandCollapseState.Expanded;
        if (ListNode.Parent == null) {
            ListNode = Replacement ?? ListNode;
            ListNode.Parent = Owner;
            Owner.Children.Add(ListNode);
        }
    }
    public void Invoke() {
        Calls++;
        if (DetachOnInvoke != null) {
            DetachOnInvoke.Parent.Children.Remove(DetachOnInvoke);
            DetachOnInvoke.Parent = null;
        }
    }
}
public class Node {
    public readonly List<Node> Children = new List<Node>();
    public readonly Dictionary<string, FakePattern> Patterns = new Dictionary<string, FakePattern>();
    public Node Current { get { return this; } }
    public Node Cached { get { return this; } }
    public Node Parent, LabeledBy;
    public ControlType ControlType;
    public string Name, ClassName, AutomationId = "";
    public bool IsEnabled = true, IsControlElement = true, HasKeyboardFocus, IsOffscreen;
    public bool SuppressLocalHeaderSearch;
    public Node(Node parent, ControlType type, string name, string css) {
        Parent = parent;
        if (parent != null) parent.Children.Add(this);
        ControlType = type;
        Name = name;
        ClassName = css;
    }
    public bool TryGetCurrentPattern(string pattern, out object value) {
        FakePattern data;
        bool present = Patterns.TryGetValue(pattern, out data);
        value = data;
        return present;
    }
    public FakePattern GetCurrentPattern(string pattern) { return Patterns[pattern]; }
    public object GetCachedPropertyValue(string property, bool ignoreDefault) {
        FakePattern data;
        return property == "value" && Patterns.TryGetValue("value", out data) ? (object)data.Value : new object();
    }
    public bool Matches(object condition) {
        string key = condition.ToString();
        if (key == "recents-toggle") return ControlType == ControlType.Button && Name == "Recents";
        return key == "*" || key == ControlType.ToString();
    }
    public Node[] FindAll(TreeScope scope, object predicate) {
        var result = new List<Node>();
        Visit(this, scope, predicate, result);
        if (SuppressLocalHeaderSearch && predicate.ToString() == "Button")
            result.RemoveAll(n => n.Name == "Recents");
        return result.ToArray();
    }
    private static void Visit(Node parent, TreeScope scope, object predicate, List<Node> result) {
        foreach (var child in parent.Children) {
            if (child.IsControlElement && child.Matches(predicate)) result.Add(child);
            if (scope == TreeScope.Descendants || !child.IsControlElement) Visit(child, scope, predicate, result);
        }
    }
}

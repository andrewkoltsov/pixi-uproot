"""Hand-built graphs: expected sets and paths are explicit, independent of report text."""

from pixi_uproot.analyze import Target, analyze_pair
from pixi_uproot.model import Declaration, Graph, Node


def graph(edges: dict[str, list[str]], extra_nodes=()) -> Graph:
    g = Graph()
    names = set(edges) | {b for bs in edges.values() for b in bs} | set(extra_nodes)
    for n in names:
        g.nodes[("conda", n)] = Node("conda", n, "1.0")
    for a, bs in edges.items():
        for b in bs:
            g.add_edge(("conda", a), ("conda", b))
    return g


def roots(*names: str) -> dict:
    return {
        ("conda", n): [Declaration("conda", n, "default", "dependencies", None, f"dependencies.{n}")]
        for n in names
    }


def names(nodes) -> set[str]:
    return {n.name for n in nodes}


def test_chain():
    g = graph({"a": ["b"], "b": ["c"]})
    r = analyze_pair("default", "linux-64", g, roots("a"), [Target.parse("c")])
    assert names(r.affected) == {"a", "b", "c"}
    assert [h.node for h in r.roots_hit] == [("conda", "a")]
    assert r.roots_hit[0].paths == [[("conda", "a"), ("conda", "b"), ("conda", "c")]]


def test_orphan_baseline():
    g = graph({"a": ["x", "s", "u"], "b": ["s"]}, extra_nodes=["z"])
    r = analyze_pair("default", "linux-64", g, roots("a", "b"), [Target.parse("x")])
    assert names(r.affected) == {"a", "x"}
    assert [h.node[1] for h in r.roots_hit] == ["a"]
    assert names(r.orphans) == {"u"}
    baseline = [d for d in r.diagnostics if d.code == "unreachable_baseline"]
    assert len(baseline) == 1 and baseline[0].nodes == (("conda", "z"),)
    assert baseline[0] not in r.blocking


def test_direct_and_transitive():
    g = graph({"app": ["adapter"], "adapter": ["libfoo"]})
    r = analyze_pair("default", "linux-64", g, roots("app", "libfoo"), [Target.parse("libfoo")])
    assert {h.node[1] for h in r.roots_hit} == {"app", "libfoo"}
    direct = next(h for h in r.roots_hit if h.node[1] == "libfoo")
    assert direct.paths == [[("conda", "libfoo")]]
    assert any("through app" in n for n in r.notes)


def test_target_unreachable():
    g = graph({"a": ["b"]}, extra_nodes=["x"])
    r = analyze_pair("default", "linux-64", g, roots("a"), [Target.parse("x")])
    codes = {d.code for d in r.blocking}
    assert "target_unreachable" in codes
    assert r.roots_hit == []


def test_cycle_terminates():
    g = graph({"a": ["b"], "b": ["c"], "c": ["b"]})
    r = analyze_pair("default", "linux-64", g, roots("a"), [Target.parse("c")])
    assert names(r.affected) == {"a", "b", "c"}


def test_no_orphans_flag():
    g = graph({"a": ["b"]})
    r = analyze_pair("default", "linux-64", g, roots("a"), [Target.parse("b")], count_orphans=False)
    assert r.orphans is None

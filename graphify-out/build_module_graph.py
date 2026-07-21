"""Rebuild graphify dashboard at MODULE (file) granularity.

Symbol-level graph (7860 nodes / 615 communities) is an unreadable hairball.
This collapses it to one node per source file, edges = cross-file dependencies,
communities = subsystem (directory). Result: ~287 nodes, ~20 named groups.
"""
import json
import re
from pathlib import Path
from collections import Counter, defaultdict

import networkx as nx
from graphify.export import to_html, to_json

OUT = Path(".")
data = json.loads((OUT / "graph.symbol-level.json.bak").read_text())
nodes = data["nodes"]
links = data["links"]

KEEP = ("backend/", "scripts/", "alembic/")


def keep(sf):
    return bool(sf) and sf.startswith(KEEP)


# map every symbol-id -> its source file (only clean scope)
id2file = {}
for n in nodes:
    sf = n.get("source_file") or ""
    if keep(sf):
        id2file[n["id"]] = sf

files = sorted(set(id2file.values()))


def file_id(f):
    return "f_" + re.sub(r"[^a-z0-9]+", "_", f.lower()).strip("_")


# subsystem assignment + friendly group label
def subsys_key(f):
    p = f.split("/")
    if p[0] == "backend" and len(p) > 2:
        return f"backend/{p[1]}"
    if p[0] == "alembic":
        return "alembic"
    if p[0] == "scripts":
        return "scripts"
    return p[0]


GROUP_LABELS = {
    "backend/services": "Services · бизнес-логика",
    "backend/routers": "Routers · HTTP-эндпоинты",
    "backend/models": "Models · ORM/БД",
    "backend/templates": "Templates · Jinja/LaTeX",
    "backend/static": "Frontend · JS/CSS",
    "backend/documents": "Documents · генерация док-в",
    "backend/api": "JSON API",
    "backend/config": "Config · типы/статусы",
    "backend/constants": "Constants",
    "backend/utils": "Utils",
    "backend/schemas": "Schemas · Pydantic",
    "backend/repositories": "Repositories · доступ к БД",
    "backend/web": "Web",
    "backend/generated": "Generated · артефакты",
    "backend/tests": "Tests",
    "backend": "backend/* (корень: app, auth, db)",
    "alembic": "Migrations · alembic",
    "scripts": "Scripts · обслуживание",
}

# build module graph
G = nx.Graph()
file_subsys = {}
for f in files:
    fid = file_id(f)
    sk = subsys_key(f)
    file_subsys[fid] = sk
    G.add_node(
        fid,
        label=f.split("/")[-1],
        file_type="code",
        source_file=f,
        source_location=None,
        metadata={"path": f, "subsystem": sk},
    )

# aggregate cross-file edges
pair_w = Counter()
pair_rel = defaultdict(Counter)
for l in links:
    a = id2file.get(l["source"])
    b = id2file.get(l["target"])
    if a and b and a != b:
        fa, fb = file_id(a), file_id(b)
        key = tuple(sorted((fa, fb)))
        pair_w[key] += 1
        pair_rel[key][l.get("relation", "related")] += 1

for (fa, fb), w in pair_w.items():
    rel = pair_rel[(fa, fb)].most_common(1)[0][0]
    G.add_edge(fa, fb, weight=float(w), relation=rel, confidence="EXTRACTED", confidence_score=1.0)

# communities by subsystem -> contiguous int keys
subsys_to_files = defaultdict(list)
for fid, sk in file_subsys.items():
    subsys_to_files[sk].append(fid)

# order groups by size (biggest first) for stable colors
ordered = sorted(subsys_to_files.items(), key=lambda kv: -len(kv[1]))
communities = {}
community_labels = {}
for i, (sk, fids) in enumerate(ordered):
    communities[i] = fids
    community_labels[i] = GROUP_LABELS.get(sk, sk)

member_counts = {i: len(fids) for i, fids in communities.items()}

print(f"module graph: {G.number_of_nodes()} nodes, {G.number_of_edges()} edges, {len(communities)} groups")
print("groups:")
for i in communities:
    print(f"  [{i:2}] {community_labels[i]:34} {member_counts[i]:3} files")

to_json(G, communities, str(OUT / "graph.json"), force=True)
to_html(G, communities, str(OUT / "graph.html"), community_labels=community_labels, member_counts=member_counts)

# labels file for consistency with skill tooling
(OUT / ".graphify_labels.json").write_text(
    json.dumps({str(k): v for k, v in community_labels.items()}, ensure_ascii=False, indent=2)
)
print("\nwrote graph.json, graph.html, .graphify_labels.json")

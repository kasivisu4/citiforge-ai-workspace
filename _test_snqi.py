import json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from server.lib.vectorstore import SchemaVectorStore
from server.lib.schema_linker import COL_SCHEMAS

data_dir = Path("server/data")
meanings = json.loads(
    (data_dir / "alien_column_meaning_base.json").read_text(encoding="utf-8")
)
kb = [
    json.loads(l)
    for l in (data_dir / "alien_kb.jsonl").read_text(encoding="utf-8").splitlines()
    if l.strip()
]
schema_text = (data_dir / "alien_schema.txt").read_text(encoding="utf-8")

vs = SchemaVectorStore(meanings, kb, schema_text=schema_text)
print(f"schema_tables: {vs._backend.count(COL_SCHEMAS)} docs")
print(f"FK adjacency: {dict((k, list(v)) for k,v in vs._fk_adjacency.items())}\n")

# Check sample enriched document
sample = vs._backend.get(COL_SCHEMAS, ids=["observatories"])
if sample.documents:
    print("=== observatories document (first 300 chars) ===")
    print(sample.documents[0][:300])
    print()

QUERY = "Classify signals by TOLS Category, and for each group, show the category name, signal count, average Bandwidth-to-Frequency Ratio, and the standard deviation of the anomaly score."

print(f"Query: {QUERY[:80]}...\n")
hybrid = vs._build_hybrid_query(QUERY)
print(f"Hybrid query (first 200): {hybrid[:200]}\n")

results = vs.link_schemas(QUERY)
print(f"{'TABLE':<30} {'SIM':>6}  CLUSTER")
print("-" * 45)
for r in sorted(results, key=lambda x: -x["similarity"]):
    tag = " [bridge]" if r["cluster"] == -1 else ""
    print(f"{r['table']:<30} {r['similarity']:>6.3f}  [{r['cluster']}]{tag}")
print(
    f"\nFinal tables: {', '.join(r['table'] for r in sorted(results, key=lambda x: -x['similarity']))}"
)

"""Byte-compare two probe outputs (plugin_status excluded). Exit 1 on any difference."""
import json
import sys

ref, cand = (json.load(open(p, encoding="utf-8")) for p in sys.argv[1:3])
ref.pop("plugin_status", None)
cand.pop("plugin_status", None)
bad = 0
total = 0
for bucket in sorted(ref):
    items = ref[bucket] if isinstance(ref[bucket], dict) else {"": ref[bucket]}
    other = cand.get(bucket) if isinstance(cand.get(bucket), dict) else {"": cand.get(bucket)}
    for key in sorted(items):
        total += 1
        a = json.dumps(items[key], ensure_ascii=False, sort_keys=True).encode()
        b = json.dumps(other.get(key), ensure_ascii=False, sort_keys=True).encode()
        if a != b:
            bad += 1
            print(f"DIFF {bucket}/{key}")
print(f"compared {total} cases: {total - bad} identical, {bad} different")
sys.exit(1 if bad else 0)

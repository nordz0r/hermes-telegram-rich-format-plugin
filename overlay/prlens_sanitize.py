"""Schema-driven sanitizer for PR Lens graph.json written by models.

Uses @coldtea/pr-lens-schema json-schema/graph-doc.schema.json (draft 2020-12 subset):
drops unknown keys where additionalProperties is false, coerces primitive types, fixes enums/const,
clamps lengths and array sizes, slugifies ids to the pattern, fills required fields with defaults,
and repairs references (node.lane, edge from/to, flow participants/messages)."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Optional

_SCHEMA_REL = "node_modules/@coldtea/pr-lens-schema/json-schema/graph-doc.schema.json"


def _account_home() -> Path:
    """Home of the account the process runs as, even when $HOME was redirected (a profile home)."""
    try:
        import pwd
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except Exception:  # noqa: BLE001 - no pwd module or no passwd entry
        return Path.home()


def _schema_candidates() -> tuple:
    override = os.environ.get("PR_LENS_DIAGRAMS_CACHE")  # directory that holds node_modules/
    dirs = ([Path(override)] if override else []) + [
        Path.home() / ".cache/pr-lens-diagrams",
        _account_home() / ".cache/pr-lens-diagrams",  # same directory as the old fixed path on dd
    ]
    return tuple(d / _SCHEMA_REL for d in dirs)


SCHEMA_CANDIDATES = _schema_candidates()
ZERO_SHA = "0" * 40
_ID_BAD = re.compile(r"[^A-Za-z0-9._:/-]+")
_ENUM_DEFAULT = {"delta": "unchanged", "kind": "other", "emphasis": "normal"}
_DROP = object()


def load_schema(path: Optional[str | Path] = None) -> dict:
    for p in ([Path(path)] if path else list(SCHEMA_CANDIDATES)):
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
    raise FileNotFoundError("graph-doc.schema.json not found")


def slug(value: Any, fallback: str = "x") -> str:
    s = _ID_BAD.sub("-", str(value or "").strip()).strip("-._:/")
    if not s or not s[0].isalnum() or not s[0].isascii():
        s = f"{fallback}-{s}" if s else fallback
    return s[:128]


class Sanitizer:
    def __init__(self, schema: dict):
        self.root = schema
        self.changes: list[str] = []

    def _res(self, sch: dict) -> dict:
        while isinstance(sch, dict) and "$ref" in sch:
            ref = sch["$ref"]
            node: Any = self.root
            for part in ref.lstrip("#/").split("/"):
                node = node[part]
            sch = {**node, **{k: v for k, v in sch.items() if k != "$ref"}}
        return sch

    def _note(self, path: str, what: str) -> None:
        if len(self.changes) < 200:
            self.changes.append(f"{path}: {what}")

    def walk(self, v: Any, sch: dict, path: str, key: str = "") -> Any:
        sch = self._res(sch or {})
        if "anyOf" in sch or "oneOf" in sch:
            return v  # leave unions as is
        if "const" in sch and v != sch["const"]:
            self._note(path, "const"); return sch["const"]
        t = sch.get("type")
        if t == "object":
            if not isinstance(v, dict):
                self._note(path, "not object → dropped"); return _DROP
            props = sch.get("properties") or {}
            addl = sch.get("additionalProperties", True)
            out = {}
            for k, val in v.items():
                if k in props:
                    nv = self.walk(val, props[k], f"{path}.{k}", k)
                    if nv is not _DROP:
                        out[k] = nv
                elif addl is False:
                    self._note(path, f"unknown key {k!r} removed")
                elif isinstance(addl, dict):
                    nv = self.walk(val, addl, f"{path}.{k}", k)
                    if nv is not _DROP:
                        out[k] = nv
                else:
                    out[k] = val
            return out
        if t == "array":
            if not isinstance(v, list):
                v = [v] if v not in (None, "") else []
                self._note(path, "wrapped into array")
            items = sch.get("items") or {}
            out = [x for x in (self.walk(x, items, f"{path}[{i}]", key) for i, x in enumerate(v)) if x is not _DROP]
            mx = sch.get("maxItems")
            if mx is not None and len(out) > mx:
                out = out[:mx]; self._note(path, f"truncated to {mx}")
            return out
        if t == "string":
            if isinstance(v, (dict, list)) or v is None:
                self._note(path, "non-string dropped"); return _DROP
            s = str(v) if not isinstance(v, bool) else ("true" if v else "false")
            enum = sch.get("enum")
            if enum and s not in enum:
                low = {e.lower(): e for e in enum}
                d = _ENUM_DEFAULT.get(key)
                s2 = low.get(s.lower()) or (d if d in enum else None) or (
                    sch.get("default") if sch.get("default") in enum else ("other" if "other" in enum else enum[0]))
                self._note(path, f"enum {s!r}→{s2!r}"); s = s2
            pat = sch.get("pattern")
            if pat and "A-Za-z0-9._:/-" in pat and not re.match(pat, s):
                s = slug(s, key or "id"); self._note(path, "id slugified")
            mx = sch.get("maxLength")
            if mx and len(s) > mx:
                s = s[:mx]
            if sch.get("minLength") and not s:
                return _DROP
            return s
        if t == "integer":
            try:
                n = int(float(v))
            except (TypeError, ValueError):
                self._note(path, "bad integer dropped"); return _DROP
            if "minimum" in sch: n = max(n, sch["minimum"])
            if "maximum" in sch: n = min(n, sch["maximum"])
            return n
        if t == "number":
            try:
                return float(v)
            except (TypeError, ValueError):
                return _DROP
        if t == "boolean":
            if isinstance(v, str):
                return v.strip().lower() in ("1", "true", "yes", "да")
            return bool(v)
        return v


def sanitize(doc: Any, schema: Optional[dict] = None) -> tuple[dict, list[str]]:
    schema = schema or load_schema()
    sz = Sanitizer(schema)
    if not isinstance(doc, dict):
        raise ValueError("graph root is not an object")
    doc = dict(doc)
    # Rescue per-node layout hints before the walk removes them (node.layout.rank → layout.rank).
    ranks = {}
    for n in doc.get("nodes") or []:
        if isinstance(n, dict) and isinstance(n.get("layout"), dict) and "rank" in n["layout"] and n.get("id"):
            ranks[slug(n["id"], "id")] = n["layout"]["rank"]
    if ranks:
        lay = doc.get("layout") if isinstance(doc.get("layout"), dict) else {}
        doc["layout"] = {**lay, "rank": {**ranks, **(lay.get("rank") or {})}}
    out = sz.walk(doc, schema, "$")
    ch = sz.changes
    # required top-level defaults
    out.setdefault("schemaVersion", "0.2.0")
    if not re.match(r"^0\.(1|2)\.\d+$", str(out["schemaVersion"])):
        out["schemaVersion"] = "0.2.0"; ch.append("$.schemaVersion reset")
    out["kind"] = "graph"
    out.setdefault("title", "Схема")
    nodes = [n for n in out.get("nodes") or [] if isinstance(n, dict)]
    lanes = [l for l in out.get("lanes") or [] if isinstance(l, dict) and l.get("id")]
    for l in lanes:
        l.setdefault("label", l["id"])
    lane_ids = [l["id"] for l in lanes]
    seen = set()
    for i, n in enumerate(nodes):
        n["id"] = n.get("id") or slug(n.get("label"), f"n{i}")
        if n["id"] in seen:
            n["id"] = f"{n['id']}-{i}"; ch.append(f"$.nodes[{i}] duplicate id")
        seen.add(n["id"])
        n.setdefault("label", n["id"]); n.setdefault("kind", "other"); n.setdefault("delta", "unchanged")
        if not n.get("lane"):
            n["lane"] = lane_ids[0] if lane_ids else "main"; ch.append(f"$.nodes[{i}].lane defaulted")
        if n["lane"] not in lane_ids:
            lanes.append({"id": n["lane"], "label": n["lane"]}); lane_ids.append(n["lane"]); ch.append(f"lane {n['lane']!r} added")
    if not nodes:
        raise ValueError("graph has no nodes")
    out["nodes"], out["lanes"] = nodes, lanes
    ids = set(seen)
    edges = []
    for i, e in enumerate(out.get("edges") or []):
        if not isinstance(e, dict) or e.get("from") not in ids or e.get("to") not in ids:
            ch.append(f"$.edges[{i}] dangling → removed"); continue
        e.setdefault("id", f"e{i}"); e.setdefault("kind", "call"); e.setdefault("delta", "unchanged")
        edges.append(e)
    if "edges" in out or edges:
        out["edges"] = edges
    flows = []
    for i, f in enumerate(out.get("flows") or []):
        if not isinstance(f, dict):
            continue
        parts = [p for p in f.get("participants") or [] if isinstance(p, dict) and p.get("node") in ids]
        pids = {p["node"] for p in parts}
        msgs = []
        for j, m in enumerate(f.get("messages") or []):
            if isinstance(m, dict) and m.get("from") in pids and m.get("to") in pids:
                m.setdefault("id", f"m{j}"); m.setdefault("label", m["id"]); m.setdefault("delta", "unchanged")
                msgs.append(m)
        if len(parts) < 2 or not msgs:
            ch.append(f"$.flows[{i}] unusable → removed"); continue
        f.update(participants=parts, messages=msgs)
        f.setdefault("id", f"flow{i}"); f.setdefault("title", f["id"])
        flows.append(f)
    if flows:
        out["flows"] = flows
    else:
        out.pop("flows", None)
    lenses = [l for l in out.get("lenses") or [] if l in ("architecture", "data-flow")]
    if not flows and "data-flow" in lenses:
        lenses.remove("data-flow")
    out["lenses"] = lenses or (["architecture", "data-flow"] if flows else ["architecture"])
    prov = out.get("provenance") or {}
    prov.setdefault("repo", {"owner": "hermes", "name": "diagram"})
    prov.setdefault("base", {"sha": ZERO_SHA}); prov.setdefault("head", {"sha": ZERO_SHA})
    out["provenance"] = prov
    lay = out.get("layout")
    if isinstance(lay, dict) and isinstance(lay.get("rank"), dict):
        lay["rank"] = {k: v for k, v in lay["rank"].items() if k in ids}
    order = ["schemaVersion", "kind", "id", "generatedAt", "title", "summary", "lenses", "layout",
             "provenance", "lanes", "nodes", "edges", "flows"]
    return {k: out[k] for k in order if k in out} | {k: v for k, v in out.items() if k not in order}, ch


def sanitize_file(src: Path, dst: Path, schema: Optional[dict] = None) -> list[str]:
    doc, changes = sanitize(json.loads(Path(src).read_text(encoding="utf-8")), schema)
    Path(dst).write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return changes

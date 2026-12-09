"""PR Lens placeholder: send text now with «схема готовится…», render MP4 in the gateway,
then edit the same rich message so the MP4 sits inside the text (or drop the note on failure).

Marker the model emits (own line, outside code):  PRLENS_GRAPH:/abs/<profile>/cache/scratch/x.graph.json "подпись"
The model only WRITES graph.json (file tool) — no shell needed, so sandboxed profiles
(goldfinches) can get diagrams. Rendering runs trusted gateway code with a fixed argv.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Optional

_LOG = logging.getLogger("prlens_placeholder")

PLACEHOLDER = "> ⏳ _Схема готовится…_"
# Models sometimes glue the marker to the previous sentence: match it anywhere in a line, then
# put the replacement on its own block.
GRAPH_RE = re.compile(
    r"PRLENS_GRAPH:(/[^\s`<>\"']+\.graph\.json)(?:[ \t]+\"([^\"\r\n]{1,200})\")?[ \t]*",
    re.IGNORECASE)
MAX_GRAPH_BYTES = 256 * 1024
DEFAULT_TIMEOUT = 180.0

# Explicit visual request → diagram ALWAYS (independent of Codiv thresholds).
_EXPLICIT = re.compile(
    r"(схем|диаграм|нарисуй|визуализ|картин|изображени|иллюстрац|инфограф|\blens\b|pr[ -]?lens|"
    r"\bdiagram|\bchart\b|\bpicture|\bimage|\bvisuali[sz])", re.IGNORECASE)
_NEGATED = re.compile(r"(без|не\s+(надо|нужн\w*|добавляй|рисуй))\s+(схем|диаграм|картин|изображ)", re.IGNORECASE)


def explicit_visual_request(user_text: str) -> bool:
    t = (user_text or "")[:2000]
    return bool(_EXPLICIT.search(t)) and not _NEGATED.search(t)


@dataclass(frozen=True)
class GraphMarker:
    start: int
    end: int
    path: str
    caption: str


def _in_code(text: str, pos: int) -> bool:
    return text[:pos].count("```") % 2 == 1


def find_markers(text: str) -> list[GraphMarker]:
    return [GraphMarker(m.start(), m.end(), m.group(1), (m.group(2) or "Схема").replace('"', "'"))
            for m in GRAPH_RE.finditer(text or "") if not _in_code(text, m.start())]


def _replace(text: str, markers: list[GraphMarker], repl: Callable[[GraphMarker], str]) -> str:
    out, cur = [], 0
    for mk in markers:
        r = repl(mk)
        out.append(text[cur:mk.start]); out.append(f"\n\n{r}\n\n" if r else "\n"); cur = mk.end
    out.append(text[cur:])
    joined = re.sub(r"[ \t]+\n", "\n", "".join(out))
    return re.sub(r"\n{3,}", "\n\n", joined).strip()


def placeholder_text(text: str) -> str:
    return _replace(text, find_markers(text), lambda mk: PLACEHOLDER)


def final_text(text: str, results: dict[str, Optional[str]]) -> str:
    """results: graph path -> rendered mp4 path (None = failed; marker and note are removed)."""
    def repl(mk: GraphMarker) -> str:
        mp4 = results.get(mk.path)
        return f'PRLENS:{mp4} "{mk.caption}"' if mp4 else ""
    return _replace(text, find_markers(text), repl)


def safe_graph_path(path: str, profile_home: str | Path) -> Path:
    """Graph must live under <profile>/cache/scratch, be a regular non-symlink small JSON graph doc."""
    scratch = (Path(profile_home) / "cache" / "scratch").resolve(strict=True)
    p = Path(path)
    if p.is_symlink():
        raise ValueError("symlink")
    rp = p.resolve(strict=True)
    if scratch not in rp.parents or not rp.is_file():
        raise ValueError("outside scratch")
    if rp.stat().st_size > MAX_GRAPH_BYTES:
        raise ValueError("too big")
    doc = json.loads(rp.read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or doc.get("kind") != "graph" or not doc.get("nodes"):
        raise ValueError("not a graph")
    return rp


Renderer = Callable[[Path], Awaitable[Optional[str]]]


def make_build_renderer(build_script: str | Path, *, timeout: float = DEFAULT_TIMEOUT,
                        env_extra: Optional[dict] = None, schema_path: Optional[str] = None) -> Renderer:
    """Fixed argv: bash <skill>/scripts/pr-lens-build.sh <graph> <outdir>; returns architecture.mp4 path."""
    async def render(graph: Path) -> Optional[str]:
        stem = graph.name[: -len(".graph.json")]
        out = graph.parent / (stem + "-out")
        out.mkdir(exist_ok=True)
        try:  # models often add unknown keys (e.g. nodes[].layout): clean by the PR Lens schema first
            from . import prlens_sanitize as _san
        except ImportError:
            import prlens_sanitize as _san
        try:
            clean = graph.parent / (stem + ".sanitized.graph.json")
            changes = _san.sanitize_file(graph, clean, _san.load_schema(schema_path) if schema_path else None)
            if changes:
                _LOG.info("PR Lens graph sanitized: %d change(s)", len(changes))
            graph = clean
        except Exception as exc:
            _LOG.warning("PR Lens sanitize failed (%s), building original", type(exc).__name__)
        env = {**os.environ, **(env_extra or {})}
        proc = await asyncio.create_subprocess_exec(
            "bash", str(build_script), str(graph), str(out),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, env=env)
        try:
            rc = await asyncio.wait_for(proc.wait(), timeout)
        except asyncio.TimeoutError:
            proc.kill(); await proc.wait()
            _LOG.warning("pr-lens build timeout")
            return None
        mp4 = out / "architecture.mp4"
        return str(mp4) if rc == 0 and mp4.is_file() and mp4.stat().st_size > 0 else None
    return render


async def deliver_with_placeholder(
    text: str, *, profile_home: str | Path,
    send: Callable[[str], Awaitable[Optional[str]]],
    edit: Callable[[str, str], Awaitable[bool]],
    render: Renderer,
    send_fallback: Optional[Callable[[str], Awaitable[object]]] = None,
) -> dict:
    """send(text)->message_id; edit(message_id, text)->ok. Returns a receipt (no message text)."""
    markers = find_markers(text)
    rec = {"markers": len(markers), "placeholder": False, "rendered": 0, "failed": 0, "edited": False}
    if not markers:
        rec["message_id"] = await send(text)
        return rec
    mid = await send(placeholder_text(text))
    rec.update(placeholder=True, message_id=mid)
    results: dict[str, Optional[str]] = {}
    for mk in markers:
        try:
            results[mk.path] = await render(safe_graph_path(mk.path, profile_home))
        except Exception as exc:
            _LOG.warning("PR Lens placeholder render failed (%s)", type(exc).__name__)
            results[mk.path] = None
    rec["rendered"] = sum(1 for v in results.values() if v)
    rec["failed"] = len(results) - rec["rendered"]
    final = final_text(text, results)
    ok = False
    if mid is not None:
        try:
            ok = bool(await edit(mid, final))
        except Exception as exc:
            _LOG.warning("PR Lens placeholder edit failed (%s)", type(exc).__name__)
    rec["edited"] = ok
    if not ok and send_fallback and rec["rendered"]:
        await send_fallback(final)  # rich edit refused (e.g. first message went legacy): send result anew
        rec["fallback_sent"] = True
    return rec

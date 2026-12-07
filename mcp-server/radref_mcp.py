#!/usr/bin/env python3
"""radref MCP server: lets AI tools (Claude, Claude Code, others) query the radref base.

    python3 radref_mcp.py                       # stdio (Claude Code, Claude Desktop, local agents)
    python3 radref_mcp.py --http --port 8790    # Streamable HTTP for a remote connector (claude.ai)

Environment:
    RADREF_ROOT               radref checkout to serve (default: the repository this file is in)
    RADREF_MCP_TOKEN          optional; if set, HTTP requests need "Authorization: Bearer <token>"
                              or "?key=<token>" (the /health endpoint stays open)
    RADREF_MCP_ALLOWED_HOSTS  optional, comma-separated public host names (e.g. radref.example.org);
                              turns on DNS-rebinding protection for those hosts

Read-only: no tool writes anything. Works with the MCP Python SDK 1.x (FastMCP) and 2.x (MCPServer).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from radref_core import RadrefBase  # noqa: E402

try:  # MCP Python SDK 2.x
    from mcp.server.mcpserver import MCPServer as _Server
    SDK_V2 = True
except ImportError:  # SDK 1.x
    from mcp.server.fastmcp import FastMCP as _Server
    SDK_V2 = False
from mcp.types import ToolAnnotations  # noqa: E402

ROOT = Path(os.environ.get("RADREF_ROOT") or Path(__file__).resolve().parent.parent)
BASE = RadrefBase(ROOT)
AREAS = ["abdomen", "pelvis-obstetrics", "breast", "thyroid-neck", "chest", "neuro", "vascular",
         "msk-spine", "pediatrics", "oncology", "general"]

INSTRUCTIONS = """radref: source-checked summaries of radiology classification systems, reference
measurements and guideline recommendations, written for AI reporting assistants. Entries are in
English; queries may be in Portuguese or English.

How to use: search (or list_entries) -> get_entry (all sections, or only the ones you need,
e.g. ["scope", "criteria", "does not say"]) -> cite for the Vancouver strings.

Rules (from docs/for-tools.md):
1. Only entries with status "verified" may support a category, threshold or recommendation;
   "draft" entries are background reading only.
2. Cite exactly: copy the Vancouver string returned by `cite`; print only references with
   printable = true. Never rebuild a citation from memory.
3. Check the entry's Scope first. Out of scope: describe the finding without the category and say why.
4. Do not attribute to a source anything listed in "What the source does not say".
5. If an entry has superseded_by, use the newer entry.
6. The physician's dictation prevails; flag inconsistencies instead of changing them.
7. Record the radref commit returned with each answer (auditability).
8. No patient data is sent to or stored by this server; do not include it in queries."""

server = _Server("radref", instructions=INSTRUCTIONS)
RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)


def _version() -> dict:
    BASE.refresh()
    return dict(BASE.version)


@server.tool(annotations=RO)
def about() -> dict:
    """Version of the radref base being served (commit, date), entry and reference counts,
    the areas, and the rules for using it. Call this first if you have not used radref before."""
    BASE.refresh()
    entries = BASE.list_entries()
    by_area: dict[str, int] = {}
    for e in entries:
        by_area[e["area"]] = by_area.get(e["area"], 0) + 1
    return {
        "radref": _version(),
        "entries": len(entries),
        "verified": sum(1 for e in entries if e["status"] == "verified"),
        "references": len(BASE.refs),
        "references_reviewed": sum(1 for r in BASE.refs.values() if r.get("vancouver_reviewed")),
        "entries_by_area": by_area,
        "site": "https://winroque.github.io/radref/",
        "rules": INSTRUCTIONS.split("Rules (from docs/for-tools.md):", 1)[1].strip(),
    }


@server.tool(annotations=RO)
def list_entries(area: Optional[str] = None, type: Optional[str] = None,
                 status: Optional[str] = None) -> dict:
    """List radref entries (id, title, area, type, modalities, population, status, source version).

    area: one of abdomen, pelvis-obstetrics, breast, thyroid-neck, chest, neuro, vascular,
          msk-spine, pediatrics, oncology, general.
    type: classification, scale, reference-values, guideline or terminology.
    status: verified or draft."""
    return {"radref": _version(), "entries": BASE.list_entries(area, type, status)}


@server.tool(annotations=RO)
def search(query: str, area: Optional[str] = None, limit: int = 8) -> dict:
    """Search the entries by words (English or Portuguese), e.g. "thyroid nodule FNA threshold",
    "volume ovariano", "renal artery stenosis PSV", "Bosniak IIF". Returns the best entries with
    matching lines and the section each line is in. Then open an entry with get_entry."""
    if area and area not in AREAS:
        return {"error": f"unknown area '{area}'", "areas": AREAS}
    res = BASE.search(query, area, limit)
    out = {"radref": _version(), "query": query, "results": res}
    if not res:
        out["hint"] = "No match. Try other words (English works best) or list_entries(area=...)."
    return out


@server.tool(annotations=RO)
def get_entry(entry_id: str, sections: Optional[list[str]] = None) -> str:
    """Read one entry as Markdown: metadata (status, scope of population, source version, sources,
    related entries) plus the text. `sections` optionally limits the text to some sections, by
    number or name: "1"/"scope", "2"/"definitions", "3"/"criteria", "4"/"management",
    "5"/"pitfalls", "6"/"does not say", "7"/"disagreements", "8"/"how to cite", "9"/"change log".
    Without `sections` the whole entry is returned."""
    eid = BASE.resolve_id(entry_id)
    if not eid:
        hits = BASE.search(entry_id, limit=5)
        alts = ", ".join(h["id"] for h in hits) or "none"
        return f"Entry '{entry_id}' not found. Closest ids: {alts}"
    e = BASE.entries[eid]
    m = e.meta
    v = _version()
    lines = []
    if m.get("status") != "verified":
        lines.append(f"> WARNING: status is '{m.get('status')}'. Background reading only; do not use it to "
                     "support a category, threshold or recommendation in a report.\n")
    if m.get("superseded_by"):
        lines.append(f"> SUPERSEDED by `{m['superseded_by']}`: use that entry instead.\n")
    lines.append(f"# {m.get('title')}\n")
    meta_rows = [
        ("id", eid), ("status", m.get("status")), ("area", m.get("area")), ("type", m.get("type")),
        ("modalities", ", ".join(m.get("modalities") or [])), ("population", m.get("population")),
        ("source version", m.get("source_version")), ("verified on", m.get("verified_on") or "—"),
        ("last reviewed", m.get("last_reviewed")), ("sources (reference ids)", ", ".join(m.get("sources") or [])),
        ("related entries", ", ".join(m.get("related") or []) or "—"),
        ("supersedes", ", ".join(m.get("supersedes") or []) or "—"),
        ("radref commit", f"{v.get('commit')} ({v.get('commit_date', '?')})"),
        ("file", e.path),
    ]
    lines += [f"- **{k}:** {val}" for k, val in meta_rows]
    lines.append("")
    picked = BASE.pick_sections(e, sections)
    if not sections and e.lead:
        lines += [e.lead, ""]
    if sections and not picked:
        lines.append(f"(No section matched {sections}. Sections: "
                     + "; ".join(f"{s.number}. {s.title}" for s in e.sections) + ")")
    for s in picked:
        lines += [f"## {s.number}. {s.title}", "", s.text, ""]
    lines.append("Reference keys in [brackets] are ids for `cite`; get the Vancouver strings there.")
    return "\n".join(lines)


@server.tool(annotations=RO)
def cite(entry_id: Optional[str] = None, reference_ids: Optional[list[str]] = None) -> dict:
    """Vancouver strings to print in a report, exactly as reviewed. Give an entry id (returns all its
    sources) and/or reference ids (the keys in [brackets] inside the entries). Only references with
    printable = true may be printed."""
    if not entry_id and not reference_ids:
        return {"error": "give entry_id and/or reference_ids"}
    return {"radref": _version()} | BASE.cite(entry_id, reference_ids)


@server.tool(annotations=RO)
def get_reference(reference_id: str) -> dict:
    """Full metadata of one reference: DOI, journal, year, volume, pages, Vancouver string,
    review status and notes (e.g. which version of the paper was read)."""
    BASE.refresh()
    r = BASE.refs.get(reference_id.strip())
    if not r:
        cands = [k for k in BASE.refs if reference_id.lower() in k][:10]
        return {"error": f"reference '{reference_id}' not found", "closest": cands}
    used_by = [eid for eid, e in BASE.entries.items() if reference_id in (e.meta.get("sources") or [])]
    return {"radref": _version(), "reference": r, "cited_by_entries": used_by}


# ---------------- HTTP ----------------

def _auth_wrapper(app, token: str):
    """ASGI middleware: bearer token or ?key=, except /health. Lifespan events pass through."""
    from urllib.parse import parse_qs

    async def wrapped(scope, receive, send):
        if scope["type"] != "http" or scope.get("path") == "/health":
            return await app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        qs = parse_qs(scope.get("query_string", b"").decode())
        given = headers.get("authorization", "").removeprefix("Bearer ").strip() or (qs.get("key") or [""])[0]
        if given != token:
            body = b'{"error":"unauthorized"}'
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"www-authenticate", b"Bearer")]})
            await send({"type": "http.response.body", "body": body})
            return
        return await app(scope, receive, send)

    return wrapped


def build_http_app(path: str = "/mcp", allowed_hosts: list[str] | None = None, token: str | None = None):
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    ts = None
    try:
        from mcp.server.transport_security import TransportSecuritySettings
        if allowed_hosts:
            hosts = allowed_hosts + ["127.0.0.1:*", "localhost:*"]
            origins = [f"https://{h}" for h in allowed_hosts]
            ts = TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                           allowed_hosts=hosts, allowed_origins=origins)
        else:
            ts = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    except ImportError:
        pass

    if SDK_V2:
        kw = dict(streamable_http_path=path, stateless_http=True, json_response=True)
        if ts is not None:
            kw["transport_security"] = ts
        app = server.streamable_http_app(**kw)
    else:
        server.settings.streamable_http_path = path
        server.settings.stateless_http = True
        server.settings.json_response = True
        if ts is not None and hasattr(server.settings, "transport_security"):
            server.settings.transport_security = ts
        app = server.streamable_http_app()

    async def health(_request):
        return JSONResponse({"ok": True, "radref": _version(), "entries": len(BASE.entries)})

    app.router.routes.append(Route("/health", health))
    return _auth_wrapper(app, token) if token else app


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--http", action="store_true", help="serve Streamable HTTP instead of stdio")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--path", default=os.environ.get("RADREF_MCP_PATH", "/mcp"))
    ap.add_argument("--selftest", action="store_true", help="print about() and a sample search, then exit")
    a = ap.parse_args(argv)
    if a.selftest:
        print(json.dumps(about(), indent=1, ensure_ascii=False))
        print(json.dumps(search("renal artery stenosis", limit=3), indent=1, ensure_ascii=False)[:1500])
        return
    if not a.http:
        server.run()  # stdio
        return
    import uvicorn
    hosts = [h.strip() for h in os.environ.get("RADREF_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    app = build_http_app(a.path, hosts, os.environ.get("RADREF_MCP_TOKEN") or None)
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning", proxy_headers=True)


if __name__ == "__main__":
    main()

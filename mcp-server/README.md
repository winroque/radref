# radref MCP server

Lets AI tools query radref through the [Model Context Protocol](https://modelcontextprotocol.io):
Claude (claude.ai and the apps, as a custom connector), Claude Code, Claude Desktop, and any
other MCP client. Read-only; it serves the checkout it runs from and reloads itself after a
`git pull`.

## Tools

| Tool | What it returns |
|---|---|
| `about` | radref commit and date being served, counts, areas, the usage rules |
| `list_entries(area?, type?, status?)` | id, title, area, type, modalities, population, status, source version |
| `search(query, area?, limit?)` | best entries for the words (English or Portuguese), with the matching lines and their sections |
| `get_entry(entry_id, sections?)` | the entry in Markdown with its metadata; optionally only some sections (`"scope"`, `"criteria"`, `"does not say"`, or numbers) |
| `cite(entry_id?, reference_ids?)` | the reviewed Vancouver strings, each with `printable` true/false |
| `get_reference(reference_id)` | full metadata of one reference and which entries cite it |

Every answer carries the radref commit, so a report can record which version of the base it
used (see `docs/for-tools.md`). The server's instructions repeat the contract: verified entries
only, cite exactly, respect the scope and "What the source does not say", dictation prevails.

## Run

```bash
pip install -r mcp-server/requirements.txt      # mcp (1.x or 2.x), pyyaml, uvicorn
python3 mcp-server/radref_mcp.py                 # stdio
python3 mcp-server/radref_mcp.py --http --port 8790   # Streamable HTTP on 127.0.0.1:8790/mcp
python3 mcp-server/radref_mcp.py --selftest      # prints about() and a sample search
python3 -m unittest mcp-server/test_radref_mcp.py
```

Environment: `RADREF_ROOT` (checkout to serve; default this repository), `RADREF_MCP_TOKEN`
(optional; HTTP then needs `Authorization: Bearer <token>` or `?key=<token>`; `/health` stays
open), `RADREF_MCP_ALLOWED_HOSTS` (public host names behind the reverse proxy; enables
DNS-rebinding protection), `RADREF_MCP_PATH` (default `/mcp`).

## Connect

**Claude Code** — the repository's `.mcp.json` already starts the server over stdio when Claude
Code is opened in this folder. Elsewhere:

```bash
claude mcp add radref -- python3 /path/to/radref/mcp-server/radref_mcp.py
# or the remote server:
claude mcp add --transport http radref https://radref.example.org/mcp --header "Authorization: Bearer <token>"
```

**claude.ai / Claude apps** — Settings → Connectors → Add custom connector, URL
`https://radref.example.org/mcp?key=<token>` (custom connectors take no static header, so the
token goes in the URL; leave the token unset if you prefer the server open, the content is the
same as the public site).

**Claude Desktop / other clients** — stdio:

```json
{"mcpServers": {"radref": {"command": "python3", "args": ["/path/to/radref/mcp-server/radref_mcp.py"]}}}
```

## Deploy behind Caddy (systemd)

`deploy/radref-mcp.service` and `deploy/Caddyfile.snippet` are templates. Keep the checkout
updated with a timer or cron (`git -C /opt/radref pull --ff-only`); the server notices the new
commit on the next request, no restart needed.

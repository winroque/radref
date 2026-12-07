"""Tests for the radref MCP server.

    python3 -m unittest mcp-server/test_radref_mcp.py     (from the repository root)

The HTTP and stdio tests start the real server in a subprocess and speak raw JSON-RPC, so they
work with either major version of the MCP Python SDK.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from radref_core import RadrefBase, expand_query  # noqa: E402


class CoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.b = RadrefBase(ROOT)

    def test_loads_every_entry_in_index(self):
        idx = json.loads((ROOT / "index.json").read_text())
        self.assertEqual(set(self.b.entries), {e["id"] for e in idx["entries"]})

    def test_sections_parsed(self):
        e = self.b.entries["bosniak-2019"]
        titles = [s.title for s in e.sections]
        self.assertTrue(any("does not say" in t for t in titles), titles)
        self.assertEqual([s.number for s in e.sections][:3], ["1", "2", "3"])

    def test_pick_sections_by_name_and_number(self):
        e = self.b.entries["bosniak-2019"]
        got = self.b.pick_sections(e, ["scope", "6"])
        self.assertEqual([s.number for s in got], ["1", "6"])

    def test_search_english_and_portuguese(self):
        cases = {"Bosniak IIF": "bosniak-2019", "TI-RADS": "acr-tirads-2017",
                 "líquido amniótico": "amniotic-fluid-volume", "EMI carótida": "carotid-imt-reference-values",
                 "pólipo vesícula": "sru-gallbladder-polyps-2022", "MTA Scheltens": "mta-scheltens-1992"}
        for q, want in cases.items():
            ids = [r["id"] for r in self.b.search(q, limit=3)]
            self.assertIn(want, ids, f"{q} -> {ids}")

    def test_search_area_filter(self):
        for r in self.b.search("volume", area="pediatrics"):
            self.assertEqual(r["area"], "pediatrics")

    def test_expand_query(self):
        self.assertIn("thyroid", expand_query("nódulo de tireoide"))

    def test_cite_entry_only_reviewed_printable(self):
        res = self.b.cite("bosniak-2019")
        self.assertTrue(res["references"])
        for r in res["references"]:
            ref = self.b.refs[r["id"]]
            self.assertEqual(r["printable"], bool(ref.get("vancouver_reviewed")))
            if r["printable"]:
                self.assertEqual(r["vancouver"], ref["vancouver"])

    def test_cite_unknown(self):
        res = self.b.cite(reference_ids=["nope-1900"])
        self.assertFalse(res["references"][0]["printable"])

    def test_resolve_id_variants(self):
        self.assertEqual(self.b.resolve_id("entries/abdomen/bosniak-2019.md"), "bosniak-2019")
        self.assertIsNone(self.b.resolve_id("does-not-exist"))

    def test_reload_when_checkout_changes(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            for d in ("entries", "references"):
                shutil.copytree(ROOT / d, tmp / d)
            shutil.copy(ROOT / "index.json", tmp / "index.json")
            b = RadrefBase(tmp)
            n = len(b.entries)
            src = tmp / "entries" / "abdomen" / "bosniak-2019.md"
            text = src.read_text().replace("id: bosniak-2019", "id: bosniak-copy")
            (tmp / "entries" / "abdomen" / "bosniak-copy.md").write_text(text)
            time.sleep(0.01)
            (tmp / "index.json").write_text((tmp / "index.json").read_text() + "\n")  # mtime changes
            self.assertEqual(len(b.list_entries()), n + 1)
        finally:
            shutil.rmtree(tmp)


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class HttpServerTests(unittest.TestCase):
    TOKEN = "test-token-123"

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        env = dict(os.environ, RADREF_MCP_TOKEN=cls.TOKEN, RADREF_ROOT=str(ROOT))
        cls.proc = subprocess.Popen([sys.executable, str(HERE / "radref_mcp.py"), "--http", "--port", str(cls.port)],
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{cls.port}/health", timeout=1)
                break
            except (urllib.error.URLError, ConnectionError):
                time.sleep(0.2)
        else:
            cls.proc.kill()
            raise RuntimeError(cls.proc.stderr.read().decode())

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.proc.stdout.close()
        cls.proc.stderr.close()

    def rpc(self, method, params=None, token=TOKEN, rid=1):
        body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if rid is not None:
            body["id"] = rid
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/mcp", data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                     "MCP-Protocol-Version": "2025-06-18",
                     **({"Authorization": f"Bearer {token}"} if token else {})})
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read().decode()
        if not raw.strip():
            return None
        if raw.lstrip().startswith("{"):
            return json.loads(raw)
        data = [l[5:].strip() for l in raw.splitlines() if l.startswith("data:")]
        return json.loads(data[-1])

    def call(self, name, args):
        res = self.rpc("tools/call", {"name": name, "arguments": args})
        self.assertNotIn("error", res, res)
        return res["result"]

    def test_health_open(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=5) as r:
            self.assertTrue(json.loads(r.read())["ok"])

    def test_requires_token(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.rpc("tools/list", token="wrong")
        self.assertEqual(cm.exception.code, 401)

    def test_initialize_and_list_tools(self):
        init = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                       "clientInfo": {"name": "test", "version": "0"}})
        self.assertIn("radref", json.dumps(init["result"]))
        names = {t["name"] for t in self.rpc("tools/list")["result"]["tools"]}
        self.assertEqual(names, {"about", "list_entries", "search", "get_entry", "cite", "get_reference"})

    def test_search_and_get_entry(self):
        res = self.call("search", {"query": "Bosniak IIF", "limit": 2})
        text = json.dumps(res)
        self.assertIn("bosniak-2019", text)
        entry = self.call("get_entry", {"entry_id": "bosniak-2019", "sections": ["scope", "does not say"]})
        body = entry["content"][0]["text"]
        self.assertIn("## 1. Scope", body)
        self.assertIn("does not say", body)
        self.assertNotIn("## 3.", body)
        self.assertIn("radref commit", body)

    def test_cite(self):
        res = self.call("cite", {"entry_id": "acr-tirads-2017"})
        self.assertIn("Tessler", json.dumps(res))


class StdioServerTests(unittest.TestCase):
    def test_stdio_roundtrip(self):
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "get_entry", "arguments": {"entry_id": "fleischner-2017", "sections": ["1"]}}},
        ]
        proc = subprocess.Popen([sys.executable, str(HERE / "radref_mcp.py")], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                env=dict(os.environ, RADREF_ROOT=str(ROOT)))
        out_lines = []
        try:
            for m in msgs:
                proc.stdin.write(json.dumps(m) + "\n")
                proc.stdin.flush()
                if "id" in m:
                    out_lines.append(json.loads(proc.stdout.readline()))
        finally:
            proc.kill()
            proc.wait()
            for f in (proc.stdin, proc.stdout, proc.stderr):
                f.close()
        self.assertEqual(out_lines[1]["id"], 2)
        self.assertIn("## 1. Scope", out_lines[1]["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()

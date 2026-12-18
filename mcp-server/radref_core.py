"""Read-only access to a radref checkout: entries, sections, references, search.

No MCP dependency here, so it can be tested and reused on its own. The MCP server
(radref_mcp.py) only wraps these functions.

The base is reloaded automatically when the checkout changes (git pull), so a running
server always answers from the commit it reports in `version`.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import threading
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import yaml

SECTION_RE = re.compile(r"^## (\d+)\.\s*(.+?)\s*$", re.M)

# Portuguese words a Brazilian user (or Claude answering one) is likely to type, mapped to the
# English vocabulary of the entries. Only expands the query; English queries are untouched.
PT_EN = {
    "tireoide": "thyroid", "tiroide": "thyroid", "nodulo": "nodule", "nodulos": "nodule",
    "rim": "kidney renal", "rins": "kidney renal", "renal": "renal kidney",
    "figado": "liver hepatic", "hepatico": "liver hepatic", "esteatose": "steatosis fat liver",
    "mama": "breast", "mamas": "breast", "pulmao": "lung pulmonary", "pulmonar": "lung pulmonary",
    "ovario": "ovary ovarian adnexal", "ovarios": "ovary ovarian adnexal", "anexial": "adnexal",
    "utero": "uterus uterine", "endometrio": "endometrium endometrial", "prostata": "prostate",
    "baco": "spleen splenic", "vesicula": "gallbladder", "biliar": "biliary bile",
    "pancreas": "pancreas pancreatic", "suprarrenal": "adrenal", "adrenal": "adrenal",
    "carotida": "carotid", "carotidas": "carotid", "vertebral": "vertebral", "aorta": "aorta aortic",
    "aneurisma": "aneurysm", "estenose": "stenosis", "trombose": "thrombosis",
    "cisto": "cyst cystic", "cistos": "cyst cystic", "linfonodo": "lymph node", "linfonodos": "lymph node",
    "gestacao": "pregnancy gestation", "gravidez": "pregnancy", "fetal": "fetal fetus", "feto": "fetal fetus",
    "liquido": "fluid", "amniotico": "amniotic", "colo": "cervix cervical", "crescimento": "growth",
    "peso": "weight", "volume": "volume", "medida": "measurement", "medidas": "measurement",
    "criancas": "children pediatric", "crianca": "children pediatric", "pediatrico": "pediatric children",
    "dilatacao": "dilation", "hidronefrose": "hydronephrosis dilation", "trauma": "trauma injury",
    "lesao": "lesion injury", "atrofia": "atrophy", "demencia": "dementia", "avc": "stroke",
    "substancia": "matter", "branca": "white", "coluna": "spine", "disco": "disc", "hernia": "herniation",
    "coronaria": "coronary", "calcio": "calcium", "fibrose": "fibrosis", "intersticial": "interstitial",
    "incidental": "incidental", "incidentaloma": "incidental", "seguimento": "follow-up surveillance",
    "conduta": "management", "classificacao": "classification", "valores": "values", "normal": "normal",
    "referencia": "reference", "indice": "index", "resistividade": "resistive", "transplante": "transplant",
    "espessura": "thickness", "intima": "intima", "polipo": "polyp", "polipos": "polyp",
    "elastografia": "elastography", "rastreamento": "screening", "resposta": "response",
    "tumor": "tumor", "doppler": "doppler", "velocidade": "velocity", "pico": "peak",
    "ovariano": "ovary ovarian", "ovariana": "ovary ovarian", "uterino": "uterus uterine",
    "emi": "intima media thickness imt", "paaf": "fna fine needle aspiration biopsy",
    "tireoidiano": "thyroid", "tireoidiana": "thyroid", "hepatica": "liver hepatic",
    "esplenico": "spleen splenic", "pelve": "pelvis pelvic", "abdome": "abdomen abdominal",
    "torax": "chest thoracic", "cerebro": "brain", "encefalo": "brain", "parede": "wall",
    "timoma": "thymoma thymic", "timo": "thymus thymic", "timico": "thymic thymus",
    "mesotelioma": "mesothelioma", "pleura": "pleura pleural", "pleural": "pleural pleura",
    "estadiamento": "staging tnm stage", "estadio": "stage staging", "metastase": "metastasis",
    "metastases": "metastasis", "orofaringe": "oropharynx oropharyngeal", "nasofaringe": "nasopharynx",
    "colo-retal": "colorectal", "reto": "rectum rectal", "linfoma": "lymphoma",
    "espessamento": "thickening", "derrame": "effusion", "massa": "mass", "calcificacao": "calcification",
}

STOP = set("""a an and are as at be by for from in into is it of on or the to with without
de da do das dos e em no na nos nas o os um uma para por com sem que se""".split())


def norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


def tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9][a-z0-9\-\.]*[a-z0-9]|[a-z0-9]", norm(text)) if t not in STOP]


def expand_query(q: str) -> list[str]:
    out = []
    for t in tokens(q):
        out.append(t)
        out.extend(tokens(PT_EN.get(t, "")))
    seen, uniq = set(), []
    for t in out:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq


@dataclass
class Section:
    number: str
    title: str
    text: str  # body of the section, heading excluded


@dataclass
class Entry:
    meta: dict
    path: str
    lead: str  # text between the H1 and the first numbered section (summary box)
    sections: list[Section] = field(default_factory=list)

    @property
    def id(self) -> str:
        return self.meta["id"]


def _front_matter(text: str) -> tuple[dict, str]:
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    if not m:
        raise ValueError("missing YAML front matter")
    meta = yaml.safe_load(m.group(1)) or {}
    meta = {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in meta.items()}
    return meta, text[m.end():]


def parse_entry(path: Path, root: Path) -> Entry:
    meta, body = _front_matter(path.read_text(encoding="utf-8"))
    matches = list(SECTION_RE.finditer(body))
    lead = body[: matches[0].start()] if matches else body
    lead = re.sub(r"^# .*\n", "", lead.strip() + "\n", count=1).strip()
    sections = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        sections.append(Section(m.group(1), m.group(2), body[m.end():end].strip()))
    return Entry(meta, str(path.relative_to(root)), lead, sections)


class RadrefBase:
    """A radref checkout loaded in memory, reloaded when the files or the git HEAD change."""

    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self._lock = threading.Lock()
        self._signature = None
        self.entries: dict[str, Entry] = {}
        self.refs: dict[str, dict] = {}
        self.version: dict = {}
        self._df: dict[str, int] = {}
        self._docs: dict[str, dict[str, list[str]]] = {}
        self.refresh()

    # ---------- loading ----------
    def _git_head(self) -> str:
        head = self.root / ".git" / "HEAD"
        try:
            txt = head.read_text().strip()
        except OSError:
            return ""
        if txt.startswith("ref: "):
            ref = txt[5:]
            f = self.root / ".git" / ref
            if f.exists():
                return f.read_text().strip()
            packed = self.root / ".git" / "packed-refs"
            if packed.exists():
                for line in packed.read_text().splitlines():
                    if line.endswith(" " + ref):
                        return line.split()[0]
            return ""
        return txt

    def _signature_now(self):
        files = [self.root / "index.json", self.root / "references" / "references.json"]
        return (self._git_head(),) + tuple(f.stat().st_mtime_ns if f.exists() else 0 for f in files)

    def refresh(self, force: bool = False) -> None:
        sig = self._signature_now()
        if not force and sig == self._signature:
            return
        with self._lock:
            if not force and sig == self._signature:
                return
            entries = {}
            for p in sorted((self.root / "entries").glob("*/*.md")):
                e = parse_entry(p, self.root)
                entries[e.id] = e
            refs = {r["id"]: r for r in json.loads((self.root / "references" / "references.json").read_text())}
            self.entries, self.refs = entries, refs
            self.version = self._read_version(sig[0])
            self._build_search_index()
            self._signature = sig

    def _read_version(self, head: str) -> dict:
        v = {"commit": head[:12] if head else os.environ.get("RADREF_VERSION", "unknown")}
        try:
            out = subprocess.run(["git", "-C", str(self.root), "log", "-1", "--format=%cs|%s"],
                                 capture_output=True, text=True, timeout=5)
            if out.returncode == 0 and "|" in out.stdout:
                v["commit_date"], v["commit_subject"] = out.stdout.strip().split("|", 1)
            tag = subprocess.run(["git", "-C", str(self.root), "describe", "--tags", "--exact-match"],
                                 capture_output=True, text=True, timeout=5)
            if tag.returncode == 0:
                v["tag"] = tag.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        return v

    # ---------- search ----------
    def _fields(self, e: Entry) -> dict[str, list[str]]:
        m = e.meta
        head = " ".join([m.get("id", ""), m.get("title", ""), m.get("area", ""), m.get("type", ""),
                         " ".join(m.get("modalities") or []), m.get("source_version", ""), m.get("population", "")])
        return {"title": tokens(m.get("id", "").replace("-", " ") + " " + m.get("title", "")),
                "head": tokens(head), "lead": tokens(e.lead),
                "body": tokens(" ".join(s.title + " " + s.text for s in e.sections))}

    def _build_search_index(self) -> None:
        self._docs = {eid: self._fields(e) for eid, e in self.entries.items()}
        df: dict[str, int] = {}
        for f in self._docs.values():
            for t in set(f["title"]) | set(f["head"]) | set(f["lead"]) | set(f["body"]):
                df[t] = df.get(t, 0) + 1
        self._df = df
        self._avg = {k: (sum(len(f[k]) for f in self._docs.values()) / max(len(self._docs), 1)) or 1
                     for k in ("title", "head", "lead", "body")}

    def search(self, query: str, area: str | None = None, limit: int = 8) -> list[dict]:
        self.refresh()
        q = expand_query(query)
        raw = tokens(query)
        if not q:
            return []
        n = max(len(self.entries), 1)
        weights = {"title": 3.0, "head": 1.0, "lead": 1.5, "body": 1.0}
        bigrams = list(zip(q, q[1:]))
        k1, b = 1.2, 0.75
        results = []
        for eid, f in self._docs.items():
            e = self.entries[eid]
            if area and e.meta.get("area") != area:
                continue
            score, matched = 0.0, set()
            for t in q:
                idf = math.log(1 + (n - self._df.get(t, 0) + 0.5) / (self._df.get(t, 0) + 0.5))
                for name, w in weights.items():
                    tf = f[name].count(t)
                    if tf:
                        dl = len(f[name]) / self._avg[name]
                        score += w * idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl))
                        matched.add(t)
            if not score:
                continue
            title = f["title"]
            pairs = set(zip(title, title[1:]))
            score += 2.0 * sum(1 for bg in bigrams if bg in pairs)  # phrase in the title
            if raw and set(raw) <= set(tokens(eid.replace("-", " "))):
                score += 10.0  # every typed word is in the entry id: it is the entry about that
            score *= 0.5 + len(matched) / len(q)  # reward entries that match more of the query
            results.append((score, eid, matched))
        results.sort(key=lambda r: (-r[0], r[1]))
        out = []
        for score, eid, matched in results[: max(1, min(limit, 25))]:
            e = self.entries[eid]
            out.append({
                "id": eid, "title": e.meta.get("title"), "area": e.meta.get("area"),
                "type": e.meta.get("type"), "status": e.meta.get("status"),
                "superseded_by": e.meta.get("superseded_by") or None,
                "score": round(score, 2), "snippets": self._snippets(e, matched),
            })
        return out

    def _snippets(self, e: Entry, terms: set[str], max_snips: int = 3) -> list[dict]:
        snips = []
        for s in e.sections:
            for line in s.text.splitlines():
                lt = set(tokens(line))
                hits = len(lt & terms)
                if hits:
                    snips.append((hits, f"{s.number}. {s.title}", line.strip()[:300]))
        snips.sort(key=lambda x: -x[0])
        seen, out = set(), []
        for _, sec, line in snips:
            if line in seen:
                continue
            seen.add(line)
            out.append({"section": sec, "text": line})
            if len(out) == max_snips:
                break
        return out

    # ---------- lookups ----------
    def resolve_id(self, entry_id: str) -> str | None:
        self.refresh()
        key = entry_id.strip().removesuffix(".md").split("/")[-1]
        if key in self.entries:
            return key
        cand = [i for i in self.entries if norm(key) in i]
        return cand[0] if len(cand) == 1 else None

    def list_entries(self, area=None, type=None, status=None) -> list[dict]:
        self.refresh()
        out = []
        for e in self.entries.values():
            m = e.meta
            if (area and m.get("area") != area) or (type and m.get("type") != type) or (status and m.get("status") != status):
                continue
            out.append({k: m.get(k) for k in ("id", "title", "area", "type", "modalities", "population",
                                               "status", "source_version", "last_reviewed")}
                       | {"superseded_by": m.get("superseded_by") or None})
        return sorted(out, key=lambda x: (x["area"], x["id"]))

    def pick_sections(self, e: Entry, wanted: list[str] | None) -> list[Section]:
        if not wanted:
            return e.sections
        picked = []
        for w in wanted:
            wn = norm(str(w)).strip().rstrip(".")
            for s in e.sections:
                if s in picked:
                    continue
                if wn == s.number or (wn and wn in norm(s.title)):
                    picked.append(s)
        return picked

    def cite(self, entry_id: str | None = None, reference_ids: list[str] | None = None) -> dict:
        self.refresh()
        ids: list[str] = []
        warning = None
        if entry_id:
            eid = self.resolve_id(entry_id)
            if not eid:
                return {"error": f"entry '{entry_id}' not found"}
            e = self.entries[eid]
            ids += list(e.meta.get("sources") or [])
            if e.meta.get("status") != "verified":
                warning = f"entry '{eid}' is {e.meta.get('status')}: background reading only, do not cite it in a report"
        ids += list(reference_ids or [])
        out = []
        for rid in dict.fromkeys(ids):
            r = self.refs.get(rid)
            if not r:
                out.append({"id": rid, "printable": False, "note": "unknown reference id"})
                continue
            ok = bool(r.get("vancouver_reviewed"))
            out.append({"id": rid, "printable": ok, "vancouver": r.get("vancouver"),
                        "doi": r.get("doi") or None,
                        "note": "" if ok else "NOT REVIEWED: do not print this citation in a report"})
        res = {"references": out}
        if warning:
            res["warning"] = warning
        return res

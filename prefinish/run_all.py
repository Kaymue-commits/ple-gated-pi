#!/usr/bin/env python3
"""Prefinish verification for the PLE harness (stdlib only, runs in the task container).

Usage:
  python3 run_all.py --manifest deliverables.json [--constraints constraints.json]
                     [--mcp-log mcp_log.json] [--checkpoint checkpoint.json]
                     [--baseline baseline.json] [--report report.json]

deliverables.json:
  {"deliverables": [{"path": "/abs/or/name.zip", "required": true,
                     "members": ["a.csv", ...],          # zip: required members
                     "min_entities": {"IFCWALL": 3},      # ifc: entity counts
                     "sheets": ["Sheet1"],                # xlsx: required sheets
                     "run": true}]}                       # py: execute it (solution.py)
constraints.json:
  {"constraints": [{"id": "C001", "type": "numeric_upper_bound", "value": 20.1,
                    "limit": 25.0, "unit": "mm", "value_unit": "mm", "severity": "hard"}, ...]}
  types: numeric_upper_bound, numeric_lower_bound, equality, unit_consistency,
         material_match, required_file, required_zip_member
mcp_log.json: [{"op": "file_document", "required": true, "confirmed": true}, ...]

Every check returns PASS, FAIL, UNKNOWN or NOT_RUN. UNKNOWN never counts as PASS.

Exit codes: 0 all mandatory checks PASS; 1 hard validation failure;
2 missing or invalid deliverable; 3 unresolved UNKNOWN; 4 internal checker error.
"""
import argparse
import ast
import csv
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

ROOTS = ["/filesystem", "/app", "/app/files", "/home", "/tmp"]
PASS, FAIL, UNKNOWN, NOT_RUN = "PASS", "FAIL", "UNKNOWN", "NOT_RUN"

# length factors to mm, mass to kg (only same-dimension conversions)
UNITS = {
    "mm": ("len", 1.0), "cm": ("len", 10.0), "m": ("len", 1000.0),
    "km": ("len", 1e6), "in": ("len", 25.4), "ft": ("len", 304.8),
    "kg": ("mass", 1.0), "g": ("mass", 0.001), "lb": ("mass", 0.45359237),
    "n": ("force", 1.0), "kn": ("force", 1000.0), "kip": ("force", 4448.2216),
    "pa": ("press", 1.0), "kpa": ("press", 1e3), "mpa": ("press", 1e6),
    "psi": ("press", 6894.757), "ksi": ("press", 6894757.0),
}


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def find(cand):
    if cand.startswith("/") and os.path.isfile(cand):
        return cand
    if cand.startswith("/") and os.path.isfile("/filesystem" + cand):
        return "/filesystem" + cand  # some tasks mount the world under /filesystem/filesystem
    name = os.path.basename(cand.rstrip("/"))
    hits = []
    for root in ROOTS:
        if not os.path.isdir(root):
            continue
        for depth in range(1, 7):
            pat = os.path.join(root, *(["*"] * depth), name)
            import glob
            hits += [p for p in glob.glob(pat) if os.path.isfile(p)]
    if not hits:
        return None
    hits = sorted(set(hits), key=os.path.getmtime, reverse=True)
    if cand.startswith("/"):
        WRONG_PLACE[cand] = hits[0]
        return None
    return hits[0]


WRONG_PLACE = {}


# ---------- format checks ----------

def check_zip(path):
    if not zipfile.is_zipfile(path):
        return FAIL, "not a valid zip archive"
    try:
        with zipfile.ZipFile(path) as z:
            bad = z.testzip()
            if bad:
                return FAIL, "corrupt member %s" % bad
            if not z.namelist():
                return FAIL, "archive has no members"
    except Exception as e:
        return FAIL, "cannot read zip: %s" % e
    return PASS, ""


def xlsx_info(path):
    """Returns (sheet names, number of non-empty cells) using stdlib XML."""
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(path) as z:
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        sheets = [s.get("name") for s in wb.iter("{%s}sheet" % ns["m"])]
        cells = 0
        for n in z.namelist():
            if n.startswith("xl/worksheets/") and n.endswith(".xml"):
                root = ET.fromstring(z.read(n))
                for c in root.iter("{%s}c" % ns["m"]):
                    if any(ch.tag in ("{%s}v" % ns["m"], "{%s}is" % ns["m"], "{%s}f" % ns["m"]) for ch in c):
                        cells += 1
    return sheets, cells


def docx_text_len(path):
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml")
    root = ET.fromstring(xml)
    return sum(len(t.text or "") for t in root.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t"))


def check_format(path):
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext in (".zip", ".docx", ".xlsx", ".pptx"):
            st, why = check_zip(path)
            if st != PASS:
                return st, why
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
            if ext == ".docx" and "word/document.xml" not in names:
                return FAIL, "docx lacks word/document.xml"
            if ext == ".xlsx" and "xl/workbook.xml" not in names:
                return FAIL, "xlsx lacks xl/workbook.xml"
            return PASS, ""
        if ext == ".json":
            with open(path, encoding="utf-8", errors="replace") as f:
                json.load(f)
            return PASS, ""
        if ext == ".py":
            with open(path, "rb") as f:
                ast.parse(f.read(), path)
            return PASS, ""
        if ext == ".ifc":
            with open(path, "rb") as f:
                data = f.read()
            if b"ISO-10303-21" not in data[:200]:
                return FAIL, "IFC is not ISO-10303-21 STEP text"
            if b"END-ISO-10303-21" not in data[-200:]:
                return FAIL, "IFC truncated (no END-ISO-10303-21)"
            return PASS, ""
        if ext == ".pdf":
            with open(path, "rb") as f:
                data = f.read()
            if not data.startswith(b"%PDF"):
                return FAIL, "PDF lacks %PDF header"
            if b"%%EOF" not in data[-2048:]:
                return FAIL, "PDF truncated (no EOF marker)"
            return PASS, ""
        if ext == ".dxf":
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                txt = f.read()
            if "SECTION" not in txt or "EOF" not in txt[-100:]:
                return FAIL, "DXF lacks SECTION or EOF"
            return PASS, ""
        if ext == ".csv":
            with open(path, newline="", encoding="utf-8", errors="replace") as f:
                rows = list(csv.reader(f))
            if not rows:
                return FAIL, "CSV has no rows"
            return PASS, ""
        return PASS, ""  # other types: existence/non-empty only
    except SyntaxError as e:
        return FAIL, "python does not compile: %s" % e
    except Exception as e:
        return FAIL, "cannot parse: %s" % e


def check_content(path, spec):
    """Content checks beyond format. Returns list of (status, message)."""
    out = []
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == ".zip":
            with zipfile.ZipFile(path) as z:
                names = set(z.namelist()) | {os.path.basename(n) for n in z.namelist()}
                for m in spec.get("members", []):
                    if m not in names:
                        out.append((FAIL, "zip lacks required member %s" % m))
                # export reopen recheck: extract to a clean dir and re-validate each member
                tmp = tempfile.mkdtemp(prefix="ple_reopen_")
                try:
                    z.extractall(tmp)
                    for n in z.namelist():
                        p = os.path.join(tmp, n)
                        if os.path.isfile(p):
                            st, why = check_format(p)
                            if st == FAIL:
                                out.append((FAIL, "zip member %s: %s" % (n, why)))
                            elif os.path.getsize(p) == 0:
                                out.append((FAIL, "zip member %s is empty" % n))
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)
        elif ext == ".xlsx":
            sheets, cells = xlsx_info(path)
            if cells == 0:
                out.append((FAIL, "xlsx has no populated cells"))
            for s in spec.get("sheets", []):
                if s not in sheets:
                    out.append((FAIL, "xlsx lacks sheet %s" % s))
        elif ext == ".docx":
            if docx_text_len(path) == 0:
                out.append((FAIL, "docx has no text"))
        elif ext == ".ifc":
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                txt = f.read().upper()
            n_prod = len(re.findall(r"=\s*IFC(WALL|BEAM|COLUMN|SLAB|PIPE|DUCT|CABLECARRIER|FLOW|BUILDINGELEMENT|MEMBER|PLATE|FOOTING|SPACE|SITE)", txt))
            if n_prod == 0:
                out.append((FAIL, "IFC contains no building/MEP elements"))
            for ent, need in (spec.get("min_entities") or {}).items():
                got = len(re.findall(r"=\s*%s\s*\(" % ent.upper(), txt))
                if got < need:
                    out.append((FAIL, "IFC has %d %s, expected at least %d" % (got, ent, need)))
        elif ext == ".py" and spec.get("run"):
            tmp = tempfile.mkdtemp(prefix="ple_pyrun_")
            try:
                outp = os.path.join(tmp, "out.ifc")
                r = subprocess.run([sys.executable, path, outp], cwd=os.path.dirname(path) or ".",
                                   capture_output=True, text=True, timeout=spec.get("run_timeout", 600))
                if r.returncode != 0:
                    out.append((FAIL, "script exits %d: %s" % (r.returncode, (r.stderr or "")[-300:])))
                else:
                    produced = [os.path.join(tmp, f) for f in os.listdir(tmp)]
                    produced += [os.path.join(os.path.dirname(path), f) for f in ("model.ifc",)]
                    good = [p for p in produced if os.path.isfile(p) and os.path.getsize(p) > 0]
                    if not good:
                        out.append((FAIL, "script ran but produced no output file"))
                    for p in good:
                        st, why = check_format(p)
                        if st == FAIL:
                            out.append((FAIL, "script output %s: %s" % (os.path.basename(p), why)))
            except subprocess.TimeoutExpired:
                out.append((FAIL, "script timed out"))
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
    except Exception as e:
        out.append((UNKNOWN, "content check error: %s" % e))
    return out


# ---------- constraints ----------

def conv(value, src, dst):
    if src is None or dst is None or src.lower() == (dst or "").lower():
        return value, True
    a, b = UNITS.get(src.lower()), UNITS.get((dst or "").lower())
    if not a or not b or a[0] != b[0]:
        return None, False
    return value * a[1] / b[1], True


def num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def check_constraint(c):
    t = c.get("type")
    if t in ("numeric_upper_bound", "numeric_lower_bound", "equality"):
        v, lim = num(c.get("value")), num(c.get("limit"))
        if v is None or lim is None:
            return UNKNOWN, "value or limit missing/not numeric"
        vu, lu = c.get("value_unit"), c.get("unit")
        if (vu is None) != (lu is None):
            return UNKNOWN, "unit missing on one side"
        v2, ok = conv(v, vu, lu)
        if not ok:
            return FAIL, "incompatible units %s vs %s" % (vu, lu)
        tol = num(c.get("tolerance")) or 0.0
        if t == "numeric_upper_bound":
            return (PASS, "") if v2 <= lim + tol else (FAIL, "%s=%s %s exceeds limit %s %s" % (c.get("variable", "value"), v, vu or "", lim, lu or ""))
        if t == "numeric_lower_bound":
            return (PASS, "") if v2 >= lim - tol else (FAIL, "%s=%s %s below minimum %s %s" % (c.get("variable", "value"), v, vu or "", lim, lu or ""))
        return (PASS, "") if abs(v2 - lim) <= tol else (FAIL, "%s=%s differs from %s" % (c.get("variable", "value"), v2, lim))
    if t == "unit_consistency":
        vu, lu = c.get("value_unit"), c.get("unit")
        v = num(c.get("value"))
        if vu is None or lu is None or v is None:
            return UNKNOWN, "unit or value missing"
        v2, ok = conv(v, vu, lu)
        if not ok:
            return FAIL, "incompatible units %s vs %s" % (vu, lu)
        exp = num(c.get("expected_in_unit"))
        if exp is None:
            return UNKNOWN, "no expected value to compare"
        tol = num(c.get("tolerance")) or abs(exp) * 1e-6
        return (PASS, "") if abs(v2 - exp) <= tol else (FAIL, "%s %s = %s %s, expected %s %s" % (v, vu, v2, lu, exp, lu))
    if t == "material_match":
        a, b = c.get("value"), c.get("expected")
        if a is None or b is None:
            return UNKNOWN, "material value missing"
        norm = lambda s: re.sub(r"[\s\-_]", "", str(s)).lower()
        return (PASS, "") if norm(a) == norm(b) else (FAIL, "material %r differs from %r" % (a, b))
    if t == "required_file":
        p = c.get("path")
        if not p:
            return UNKNOWN, "no path"
        f = find(p)
        return (PASS, "") if f and os.path.getsize(f) > 0 else (FAIL, "required file %s missing or empty" % p)
    if t == "required_zip_member":
        z, m = find(c.get("path", "")), c.get("member")
        if not z or not m:
            return UNKNOWN if not m else FAIL, "zip or member not found"
        if not zipfile.is_zipfile(z):
            return FAIL, "not a zip"
        with zipfile.ZipFile(z) as zz:
            names = set(zz.namelist()) | {os.path.basename(n) for n in zz.namelist()}
        return (PASS, "") if m in names else (FAIL, "zip lacks %s" % m)
    return UNKNOWN, "unsupported constraint type %r" % t


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--constraints")
    ap.add_argument("--mcp-log")
    ap.add_argument("--checkpoint")
    ap.add_argument("--require-mcp", action="store_true")
    ap.add_argument("--initial", help="snapshot of deliverable sha256 before the agent started")
    ap.add_argument("--snapshot", help="write the current deliverable sha256 here and exit 0")
    ap.add_argument("--baseline", help="previous report.json; flags deliverables whose sha256 changed")
    ap.add_argument("--report")
    a = ap.parse_args()

    if a.snapshot:
        man = json.load(open(a.manifest))
        snap = {}
        for d in man.get("deliverables", []):
            p = find(d["path"])
            snap[d["path"]] = sha256(p) if p else None
        json.dump(snap, open(a.snapshot, "w"))
        print(json.dumps(snap))
        return 0
    initial = {}
    if a.initial and os.path.isfile(a.initial):
        try:
            initial = json.load(open(a.initial))
        except Exception:
            initial = {}

    rep = {"checks": {}, "deliverables": [], "failures": [], "unknowns": [], "changed_since_baseline": []}
    try:
        man = json.load(open(a.manifest))
    except Exception as e:
        rep["checks"]["manifest"] = FAIL
        rep["failures"].append({"id": "manifest", "reason": "cannot read manifest: %s" % e})
        return finish(rep, a, 2)
    dels = man.get("deliverables", [])
    rep["checks"]["manifest"] = PASS if dels else UNKNOWN
    if not dels:
        rep["unknowns"].append({"id": "manifest", "reason": "no deliverables listed"})

    missing_or_invalid = False
    fmt_bad = False
    for d in dels:
        req = d.get("required", True)
        ent = {"requested": d["path"], "required": req}
        p = find(d["path"])
        if not p:
            ent["status"] = FAIL
            ent["reason"] = "missing"
            if d["path"] in WRONG_PLACE:
                ent["reason"] = "missing at required path; a file with that name is at %s, move/copy it to %s" % (WRONG_PLACE[d["path"]], d["path"])
            if req:
                missing_or_invalid = True
                rep["failures"].append({"id": d["path"], "reason": ent["reason"] if ent["reason"] != "missing" else "missing deliverable"})
            rep["deliverables"].append(ent)
            continue
        ent.update(path=p, size=os.path.getsize(p), sha256=sha256(p))
        if initial.get(d["path"]) and initial.get(d["path"]) == ent["sha256"]:
            ent["status"], ent["reason"] = FAIL, "unchanged since task start (starter/placeholder file)"
            if req:
                missing_or_invalid = True
                rep["failures"].append({"id": d["path"], "reason": ent["reason"]})
            rep["deliverables"].append(ent)
            continue
        if ent["size"] == 0:
            ent["status"], ent["reason"] = FAIL, "empty file"
            if req:
                missing_or_invalid = True
                rep["failures"].append({"id": d["path"], "reason": "empty file"})
            rep["deliverables"].append(ent)
            continue
        st, why = check_format(p)
        probs = [] if st == PASS else [(st, why)]
        if st == PASS:
            probs += check_content(p, d)
        fails = [m for s, m in probs if s == FAIL]
        unks = [m for s, m in probs if s == UNKNOWN]
        ent["status"] = FAIL if fails else (UNKNOWN if unks else PASS)
        ent["reason"] = "; ".join(fails + unks)
        if fails and req:
            missing_or_invalid = True
            rep["failures"] += [{"id": d["path"], "reason": m} for m in fails]
        rep["unknowns"] += [{"id": d["path"], "reason": m} for m in unks]
        rep["deliverables"].append(ent)
        fmt_bad = fmt_bad or bool(fails)

    sts = [e["status"] for e in rep["deliverables"]]
    rep["checks"]["deliverables"] = FAIL if FAIL in sts else (UNKNOWN if UNKNOWN in sts or not sts else PASS)

    if a.baseline and os.path.isfile(a.baseline):
        try:
            base = {e.get("requested"): e.get("sha256") for e in json.load(open(a.baseline)).get("deliverables", [])}
            for e in rep["deliverables"]:
                b = base.get(e.get("requested"))
                if b and e.get("sha256") and b != e["sha256"]:
                    rep["changed_since_baseline"].append(e.get("requested"))
        except Exception:
            pass

    # constraints
    hard_fail = False
    if a.constraints and os.path.isfile(a.constraints):
        try:
            cons = json.load(open(a.constraints)).get("constraints", [])
        except Exception as e:
            cons = None
            rep["checks"]["constraints"] = UNKNOWN
            rep["unknowns"].append({"id": "constraints", "reason": "registry unreadable: %s" % e})
        if cons is not None:
            res = []
            for c in cons:
                st, why = check_constraint(c)
                res.append(st)
                item = {"id": c.get("id"), "status": st, "reason": why, "severity": c.get("severity", "hard")}
                rep.setdefault("constraints", []).append(item)
                if st == FAIL and c.get("severity", "hard") == "hard":
                    hard_fail = True
                    rep["failures"].append({"id": c.get("id"), "reason": why})
                if st == UNKNOWN and c.get("severity", "hard") == "hard":
                    rep["unknowns"].append({"id": c.get("id"), "reason": why})
            rep["checks"]["constraints"] = FAIL if hard_fail else (UNKNOWN if (UNKNOWN in res or not res) else PASS)
    else:
        rep["checks"]["constraints"] = UNKNOWN
        rep["unknowns"].append({"id": "constraints", "reason": "no constraint registry written"})

    # MCP operations
    if a.mcp_log and os.path.isfile(a.mcp_log):
        try:
            ops = json.load(open(a.mcp_log))
            bad = [o for o in ops if o.get("required") and not o.get("confirmed")]
            rep["checks"]["mcp"] = FAIL if bad else PASS
            rep["failures"] += [{"id": "mcp:" + str(o.get("op")), "reason": "required app operation not confirmed"} for o in bad]
        except Exception as e:
            rep["checks"]["mcp"] = UNKNOWN
            rep["unknowns"].append({"id": "mcp", "reason": str(e)})
    elif a.require_mcp:
        rep["checks"]["mcp"] = UNKNOWN
        rep["unknowns"].append({"id": "mcp", "reason": "task uses project apps but no MCP confirmation log was written"})
    else:
        rep["checks"]["mcp"] = NOT_RUN

    if a.checkpoint:
        rep["checks"]["checkpoint"] = PASS if os.path.isfile(a.checkpoint) else UNKNOWN

    if missing_or_invalid:
        code = 2
    elif hard_fail or rep["checks"].get("mcp") == FAIL:
        code = 1
    elif rep["unknowns"]:
        code = 3
    else:
        code = 0
    return finish(rep, a, code)


def finish(rep, a, code):
    rep["exit_code"] = code
    rep["completion_status"] = {0: "COMPLETE", 1: "BLOCKED", 2: "BLOCKED", 3: "UNVERIFIED", 4: "ERROR"}[code]
    rep["repair_required"] = code != 0
    txt = json.dumps(rep, indent=1)
    if a.report:
        with open(a.report, "w") as f:
            f.write(txt)
    print(txt)
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        print(json.dumps({"exit_code": 4, "error": repr(e)}))
        sys.exit(4)

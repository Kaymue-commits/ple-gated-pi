#!/usr/bin/env python3
"""Deliverable gate for the PLE harness (runs INSIDE the task container).

Usage: python3 gate.py '<json list of candidate deliverable paths/names>'

For each candidate it looks for the file (absolute path, or by name under the
usual roots), then checks that it is non-empty and can be opened in its format:
zip archives (incl. docx/xlsx/pptx) must pass a CRC test, JSON must parse,
Python must compile, IFC must be STEP text, PDFs must have a header and EOF.
It prints one JSON object: {"checked": [...], "problems": [...]}.
Only format/existence is checked here; engineering correctness is not.
"""
import glob
import json
import os
import sys
import zipfile

ROOTS = ["/filesystem", "/app", "/app/files", "/home", "/tmp"]
OFFICE = {".docx", ".xlsx", ".pptx", ".zip"}


def find(cand):
    if cand.startswith("/") and os.path.isfile(cand):
        return [cand]
    name = os.path.basename(cand.rstrip("/"))
    hits = []
    for root in ROOTS:
        if not os.path.isdir(root):
            continue
        for depth in ("*", "*/*", "*/*/*", "*/*/*/*", "*/*/*/*/*", "*/*/*/*/*/*"):
            hits += [p for p in glob.glob(os.path.join(root, depth, name)) if os.path.isfile(p)]
    # de-duplicate, keep order
    seen, out = set(), []
    for h in hits:
        rp = os.path.realpath(h)
        if rp not in seen:
            seen.add(rp)
            out.append(h)
    return out


def check_file(p):
    probs = []
    try:
        size = os.path.getsize(p)
    except OSError as e:
        return ["cannot stat: %s" % e]
    if size == 0:
        return ["empty file"]
    ext = os.path.splitext(p)[1].lower()
    try:
        if ext in OFFICE:
            if not zipfile.is_zipfile(p):
                return ["not a valid zip/office file"]
            with zipfile.ZipFile(p) as z:
                bad = z.testzip()
                if bad:
                    probs.append("corrupt member %s" % bad)
                names = z.namelist()
                if not names:
                    probs.append("archive has no members")
                if ext == ".docx" and "word/document.xml" not in names:
                    probs.append("docx lacks word/document.xml")
                if ext == ".xlsx" and "xl/workbook.xml" not in names:
                    probs.append("xlsx lacks xl/workbook.xml")
        elif ext == ".json":
            with open(p, encoding="utf-8", errors="replace") as f:
                json.load(f)
        elif ext == ".py":
            with open(p, "rb") as f:
                compile(f.read(), p, "exec")
        elif ext == ".ifc":
            with open(p, "rb") as f:
                head = f.read(200)
            if b"ISO-10303-21" not in head:
                probs.append("IFC file is not ISO-10303-21 STEP text")
        elif ext == ".pdf":
            with open(p, "rb") as f:
                data = f.read()
            if not data.startswith(b"%PDF"):
                probs.append("PDF lacks %PDF header")
            elif b"%%EOF" not in data[-2048:]:
                probs.append("PDF lacks EOF marker")
    except SyntaxError as e:
        probs.append("python does not compile: %s" % e)
    except ValueError as e:
        probs.append("does not parse: %s" % e)
    except Exception as e:  # unreadable
        probs.append("cannot open: %s" % e)
    return probs


def main():
    cands = json.loads(sys.argv[1]) if len(sys.argv) > 1 else []
    checked, problems = [], []
    for c in cands:
        hits = find(c)
        if not hits:
            problems.append({"deliverable": c, "problem": "missing: no such file found"})
            continue
        # Prefer the newest copy if several exist.
        hits.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        p = hits[0]
        pr = check_file(p)
        entry = {"deliverable": c, "path": p, "size": os.path.getsize(p), "copies": len(hits)}
        if os.path.splitext(p)[1].lower() == ".zip" and zipfile.is_zipfile(p):
            with zipfile.ZipFile(p) as z:
                entry["members"] = z.namelist()[:50]
        checked.append(entry)
        for x in pr:
            problems.append({"deliverable": c, "path": p, "problem": x})
    print(json.dumps({"checked": checked, "problems": problems}))


if __name__ == "__main__":
    main()

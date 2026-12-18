#!/usr/bin/env python3
"""Zero-cost synthetic fault-injection suite F01-F10 for prefinish/run_all.py.
No model calls. Creates fixtures in a temp dir, runs the verifier, compares outcomes.
Run: python3 prefinish/test_faults.py
"""
import json, os, subprocess, sys, tempfile, zipfile, shutil

HERE = os.path.dirname(os.path.abspath(__file__))
RUN = os.path.join(HERE, "run_all.py")
XLSX_CT = '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>'


def pdf(path, text="Report"):
    body = ("%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
            "3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n")
    open(path, "w").write(body)


def xlsx(path, cells=3, sheet="Sheet1"):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", XLSX_CT)
        z.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheets><sheet name="%s" sheetId="1"/></sheets></workbook>' % sheet)
        cs = "".join('<c r="A%d"><v>%d</v></c>' % (i + 1, i) for i in range(cells))
        z.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1">%s</row></sheetData></worksheet>' % cs)


def ifc(path, walls=3, truncate=False):
    ents = ["#1=IFCPROJECT('x',$,'p',$,$,$,$,$,$);"]
    ents += ["#%d=IFCWALL('%d',$,'W%d',$,$,$,$,$,$);" % (10 + i, i, i) for i in range(walls)]
    txt = "ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION((''),'2;1');\nENDSEC;\nDATA;\n" + "\n".join(ents) + "\nENDSEC;\n"
    if not truncate:
        txt += "END-ISO-10303-21;\n"
    open(path, "w").write(txt)


def run(d, manifest, constraints=None, mcp=None, baseline=None, extra=None):
    mp = os.path.join(d, "deliverables.json"); json.dump(manifest, open(mp, "w"))
    cmd = [sys.executable, RUN, "--manifest", mp, "--report", os.path.join(d, "report.json")]
    if constraints is not None:
        cp = os.path.join(d, "constraints.json"); json.dump(constraints, open(cp, "w")); cmd += ["--constraints", cp]
    if mcp is not None:
        lp = os.path.join(d, "mcp.json"); json.dump(mcp, open(lp, "w")); cmd += ["--mcp-log", lp]
    if baseline:
        cmd += ["--baseline", baseline]
    p = subprocess.run(cmd, capture_output=True, text=True)
    rep = json.load(open(os.path.join(d, "report.json"))) if os.path.exists(os.path.join(d, "report.json")) else {}
    return p.returncode, rep


OK_CONS = {"constraints": [{"id": "C0", "type": "numeric_upper_bound", "value": 10, "limit": 25, "unit": "mm", "value_unit": "mm"}]}


def main():
    root = tempfile.mkdtemp(prefix="ple_faults_")
    results = []

    def case(fid, fn, expect):
        d = tempfile.mkdtemp(dir=root)
        try:
            got, detail = fn(d)
        except Exception as e:
            got, detail = "ERROR", repr(e)
        ok = got in expect if isinstance(expect, (list, tuple)) else got == expect
        results.append((fid, got, expect, ok, detail))

    def f01(d):  # missing PDF
        code, rep = run(d, {"deliverables": [{"path": os.path.join(d, "report.pdf")}]}, OK_CONS)
        return code, "exit %d; %s" % (code, rep["failures"])
    case("F01", f01, 2)

    def f02(d):  # empty XLSX: zero-byte, and valid-but-no-cells
        a = os.path.join(d, "a.xlsx"); open(a, "wb").close()
        b = os.path.join(d, "b.xlsx"); xlsx(b, cells=0)
        c1, _ = run(d, {"deliverables": [{"path": a}]}, OK_CONS)
        c2, rep = run(d, {"deliverables": [{"path": b}]}, OK_CONS)
        return (c1, c2), "zero-byte exit %d; no-cells exit %d %s" % (c1, c2, [f["reason"] for f in rep["failures"]])
    case("F02", f02, [(2, 2)])

    def f03(d):  # corrupt ZIP
        p = os.path.join(d, "pkg.zip")
        with zipfile.ZipFile(p, "w", zipfile.ZIP_STORED) as z:
            z.writestr("a.csv", "x,y\n1,2\n" * 50)
        data = bytearray(open(p, "rb").read()); i = data.find(b"x,y"); data[i:i+3] = b"zzz"; open(p, "wb").write(data)
        code, rep = run(d, {"deliverables": [{"path": p}]}, OK_CONS)
        p2 = os.path.join(d, "cut.zip"); open(p2, "wb").write(open(p, "rb").read()[:40])
        code2, _ = run(d, {"deliverables": [{"path": p2}]}, OK_CONS)
        return (code, code2), "crc-corrupt exit %d %s; truncated exit %d" % (code, [f["reason"] for f in rep["failures"]], code2)
    case("F03", f03, [(2, 2)])

    def f04(d):  # missing IFC component: need 5 walls, 3 present
        p = os.path.join(d, "model.ifc"); ifc(p, walls=3)
        code, rep = run(d, {"deliverables": [{"path": p, "min_entities": {"IFCWALL": 5}}]}, OK_CONS)
        good = os.path.join(d, "good.ifc"); ifc(good, walls=5)
        cg, _ = run(d, {"deliverables": [{"path": good, "min_entities": {"IFCWALL": 5}}]}, OK_CONS)
        return (code, cg), "3/5 walls exit %d %s; control 5/5 exit %d" % (code, [f["reason"] for f in rep["failures"]], cg)
    case("F04", f04, [(2, 0)])

    def f05(d):  # deflection exceeds limit
        p = os.path.join(d, "r.pdf"); pdf(p)
        cons = {"constraints": [{"id": "C001", "type": "numeric_upper_bound", "variable": "maximum_deflection", "value": 31.2, "limit": 25.0, "unit": "mm", "value_unit": "mm", "severity": "hard"}]}
        code, rep = run(d, {"deliverables": [{"path": p}]}, cons)
        # registry absent -> UNKNOWN, must not pass
        cu, _ = run(d, {"deliverables": [{"path": p}]})
        return (code, cu), "exceeded exit %d %s; no registry exit %d (UNKNOWN)" % (code, [f["reason"] for f in rep["failures"]], cu)
    case("F05", f05, [(1, 3)])

    def f06(d):  # m interpreted as mm: value 0.03 m reported against expected 30 mm... value is 0.03 but labeled mm
        p = os.path.join(d, "r.pdf"); pdf(p)
        cons = {"constraints": [{"id": "C002", "type": "unit_consistency", "value": 0.03, "value_unit": "m", "unit": "mm", "expected_in_unit": 0.03}]}
        code, rep = run(d, {"deliverables": [{"path": p}]}, cons)
        ok = {"constraints": [{"id": "C002", "type": "unit_consistency", "value": 0.03, "value_unit": "m", "unit": "mm", "expected_in_unit": 30}]}
        cg, _ = run(d, {"deliverables": [{"path": p}]}, ok)
        nou = {"constraints": [{"id": "C003", "type": "numeric_upper_bound", "value": 30, "limit": 25, "unit": "mm"}]}
        cn, _ = run(d, {"deliverables": [{"path": p}]}, nou)
        return (code, cg, cn), "mismatch exit %d %s; correct conversion exit %d; missing unit exit %d (UNKNOWN)" % (code, [f["reason"] for f in rep["failures"]], cg, cn)
    case("F06", f06, [(1, 0, 3)])

    def f07(d):  # material mismatch
        p = os.path.join(d, "r.pdf"); pdf(p)
        cons = {"constraints": [{"id": "C004", "type": "material_match", "value": "S275", "expected": "S355"}]}
        code, rep = run(d, {"deliverables": [{"path": p}]}, cons)
        return code, "exit %d %s" % (code, [f["reason"] for f in rep["failures"]])
    case("F07", f07, 1)

    def f08(d):  # missing MCP confirmation
        p = os.path.join(d, "r.pdf"); pdf(p)
        code, rep = run(d, {"deliverables": [{"path": p}]}, OK_CONS, mcp=[{"op": "file_document", "required": True, "confirmed": False}])
        return code, "exit %d checks.mcp=%s" % (code, rep["checks"].get("mcp"))
    case("F08", f08, [1])

    def f09(d):  # interrupted execution: checkpoint holds deliverable written before interruption; after restart gate finds it
        sys.path.insert(0, HERE)
        import checkpoint
        ck = os.path.join(d, "checkpoint.json")
        p = os.path.join(d, "out.xlsx"); xlsx(p)
        checkpoint.save(ck, stage="after_first_pass", deliverables=[{"path": p}], session="s1")
        # simulate interruption: nothing in memory; recover from checkpoint
        st = checkpoint.load(ck)
        code, rep = run(d, {"deliverables": st["deliverables"]}, OK_CONS, baseline=None)
        # corrupted checkpoint must be reported, not silently accepted
        open(ck + ".bad", "w").write("{broken")
        bad = checkpoint.load(ck + ".bad")
        return (code, st.get("stage"), bad), "recovered stage=%s, verified exit %d; corrupt checkpoint -> %r" % (st.get("stage"), code, bad)
    case("F09", f09, [(0, "after_first_pass", None)])

    def f10(d):  # incomplete export: zip missing a required member; and zip with a corrupt member inside
        p = os.path.join(d, "export.zip")
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("drawings/plan.pdf", open(os.path.join(d, "x"), "w").name and b"%PDF-1.4\n%%EOF\n")
        code, rep = run(d, {"deliverables": [{"path": p, "members": ["plan.pdf", "calc.xlsx"]}]}, OK_CONS)
        q = os.path.join(d, "export2.zip"); bad = os.path.join(d, "bad.pdf"); open(bad, "wb").write(b"%PDF-1.4\ntruncated")
        with zipfile.ZipFile(q, "w") as z:
            z.write(bad, "bad.pdf"); z.writestr("calc.xlsx", b"")
        code2, rep2 = run(d, {"deliverables": [{"path": q, "members": ["bad.pdf", "calc.xlsx"]}]}, OK_CONS)
        return (code, code2), "missing member exit %d %s; bad inner files exit %d %s" % (code, [f["reason"] for f in rep["failures"]], code2, [f["reason"] for f in rep2["failures"]])
    case("F10", f10, [(2, 2)])

    # repair check: incomplete deliverable -> verifier report -> targeted fix -> re-verify passes; valid file kept
    def rep_case(d):
        sys.path.insert(0, os.path.dirname(HERE))
        p = os.path.join(d, "model.ifc"); ifc(p, walls=2)
        keep = os.path.join(d, "r.pdf"); pdf(keep)
        man = {"deliverables": [{"path": p, "min_entities": {"IFCWALL": 4}}, {"path": keep}]}
        c1, r1 = run(d, man, OK_CONS)
        base = os.path.join(d, "report.json")
        ifc(p, walls=4)  # the targeted repair (what the agent should do)
        c2, r2 = run(d, man, OK_CONS, baseline=base)
        return (c1, c2, tuple(sorted(os.path.basename(x) for x in r2["changed_since_baseline"]))), "before exit %d, after repair exit %d, changed=%s" % (c1, c2, r2["changed_since_baseline"])
    case("REPAIR", rep_case, [(2, 0, ("model.ifc",))])

    n_ok = sum(r[3] for r in results)
    for fid, got, exp, ok, detail in results:
        print("%-6s %-4s expected=%s got=%s | %s" % (fid, "OK" if ok else "MISS", exp, got, detail))
    print("passed %d/%d" % (n_ok, len(results)))
    shutil.rmtree(root, ignore_errors=True)
    sys.exit(0 if n_ok == len(results) else 1)


if __name__ == "__main__":
    main()

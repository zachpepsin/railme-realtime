#!/usr/bin/env python3
"""Three-reader agreement check and the "publish what is printed" typo rule for one parsed PATCO PDF.

patco_hourly.py (in its parse child process) uses it like this:
    _FAMILY = parser.hue_family                     (set once, before compare)
    agreement = compare(grid_pymupdf, grid_plumber, grid_layout)
    parse = apply_rule(raw_parse, agreement, parser, grid_pymupdf)
The three grids come from patco_pdf_parse_v3.py (PyMuPDF text + vector fills), v3_grid_plumber.py (pdfplumber
words + a pdfium raster) and v3_grid_layout.py (poppler pdftotext -layout). The three readers share no code.

1. Agreement (compare). Tables are paired by (page, direction, n-th table of that direction on the page). Rows are
   paired with difflib on their printed tokens (no row is assumed to exist). Then:
     PyMuPDF vs pdfplumber: every (station, printed token) cell, each row's highlighted flag and, per cell,
                            highlighted or not and the hue family. Exact hex colours differ between MuPDF vector
                            fills and a pdfium raster, so they are listed (highlight_colour_pairs), not compared;
     PyMuPDF vs pdftotext:  a full row (as many tokens as stations) is compared cell by cell by column index; a
                            shorter row (an empty cell somewhere) only by its token sequence, because layout text
                            does not say which column is empty (pdfplumber settles the column for those).
   agree = no difference of any kind. Every difference is listed (kind, table, row, station, both readings).
2. Typo rule (apply_rule; the owner's rule: "show the data that we are given"):
     readers disagree              -> confidence "fail" and human_check = true (the builder then publishes an alert
                                      only and sends a human-check notification).
     agree, and only content       -> publish what is printed: exact duplicate rows are collapsed to one
       anomalies (duplicate_row,      (highlighted if any copy is); the rows of a table with a row-order anomaly
       row_order,                     are stably sorted by projected departure and renumbered (printed_row keeps
       nonmonotonic_trip,             the printed number). Times are never changed: a non-monotonic trip keeps its
       implausible_run_time)          printed times. The content warnings move to parse_flags (severity info,
                                      notify true) and the confidence is recomputed from the remaining warnings
                                      with the parser's own SERIOUS_RE / REVIEW_RE.
     structural problems (errors or any other serious warning) -> unchanged: the parser's "fail" stands.
   When rows were collapsed or re-sorted, highlight_windows, highlight_summary and skip_summary are recomputed, and a
   column time that is still not later than the one in the row above is flagged row_order_residual (published as
   printed).
   Output: the parse, with the keys the builder reads, plus "parse_flags", "typo_rule" (applied, not_needed,
   disagreement, blocked_disagreement or blocked_structural), "agreement" and "human_check".

Command line: a batch check of a test corpus (the hourly job does not use it):
    python -I patco_pdf_agree_v3.py BASE_DIR RAW_DIR OUT_DIR
  BASE_DIR holds scripts/patco_pdf_parse_v3.py and patco/corpus/INDEX.json (the list of PDFs). For each entry,
  key = <source>__<file name without extension>, and RAW_DIR holds:
    <key>.json               the patco_pdf_parse_v3 parse (builder format, without _grid)
    <key>.grid_pymupdf.json  the printed cell grid of that parse
    <key>.grid_plumber.json  the v3_grid_plumber grid
    <key>.grid_layout.json   the v3_grid_layout grid
  Writes OUT_DIR/<key>.json and OUT_DIR/_summary.json (one entry per PDF). The output depends only on the inputs (no
  clock, no randomness), so two runs give identical bytes.
"""
import collections
import copy
import difflib
import importlib.util
import json
import os
import re
import statistics
import sys

CONTENT_RE = r"times not increasing along trip|not after previous row|looks implausible"
ANOMALY_KINDS = ("duplicate_row", "row_order", "nonmonotonic_trip", "implausible_run_time")


def load_parser(S):
    spec = importlib.util.spec_from_file_location("patco_pdf_parse_v3", os.path.join(S, "scripts", "patco_pdf_parse_v3.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def hm(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def fmt(v):
    return None if v is None else "%02d:%02d" % (v // 60, v % 60)


def toks(cell):
    return [] if cell is None else cell.split("|")


def keyed(tables):
    n = collections.Counter()
    out = collections.OrderedDict()
    for t in tables:
        k = (t["page"], t["direction"])
        out[(t["page"], t["direction"], n[k])] = t
        n[k] += 1
    return out


def align(a, b):
    """difflib pairing of two row-signature lists -> [(i|None, j|None)] in order."""
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    pairs = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        n = min(i2 - i1, j2 - j1) if tag != "equal" else i2 - i1
        if tag in ("delete", "insert"):
            n = 0
        pairs += list(zip(range(i1, i1 + n), range(j1, j1 + n)))
        pairs += [(i, None) for i in range(i1 + n, i2)] + [(None, j) for j in range(j1 + n, j2)]
    return pairs


# ------------------------------------------------------------------------------------------------ agreement
_FAMILY = None   # the parser's hue_family; the caller sets it before compare()


def fam(hx):
    """Hue family of '#rrggbb' with the parser's own hue_family (the same function on both readings)."""
    if hx is None:
        return None
    return _FAMILY(tuple(int(hx[i:i + 2], 16) / 255.0 for i in (1, 3, 5)))


def compare(gm, gp, gl):
    dis = []
    st_p = {"tables": 0, "rows_paired": 0, "cells_compared": 0, "cells_agree": 0, "rows_highlight_compared": 0,
            "rows_highlight_agree": 0, "highlight_cells_pymupdf": 0, "highlight_cells_pdfplumber": 0}
    st_l = {"tables": 0, "rows_paired": 0, "rows_full": 0, "cells_compared_by_column": 0, "cells_agree_by_column": 0,
            "rows_sequence_only": 0, "rows_sequence_agree": 0}
    M, P_, L = keyed(gm["tables"]), keyed(gp["tables"]), keyed(gl["tables"])
    hexpairs = collections.Counter()
    for k in sorted((set(P_) | set(L)) - set(M)):
        if k not in M:
            dis.append({"kind": "table_missing_in_pymupdf", "page": k[0], "direction": k[1], "n": k[2],
                        "in": [x for x, D in (("pdfplumber", P_), ("pdftotext", L)) if k in D]})
    for k, tm in M.items():
        ctx = {"page": k[0], "direction": k[1], "table": tm.get("table")}
        stations = tm["stations"]
        rows_m = tm["rows"]
        # ---- pdfplumber
        tp = P_.get(k)
        if tp is None:
            dis.append(dict(ctx, kind="table_missing", extractor="pdfplumber"))
        elif tp["stations"] != stations:
            dis.append(dict(ctx, kind="stations_differ", extractor="pdfplumber", pymupdf=stations, other=tp["stations"]))
        else:
            st_p["tables"] += 1
            sa = [tuple(r["cells"].get(s) for s in stations) for r in rows_m]
            sb = [tuple(r["cells"].get(s) for s in stations) for r in tp["rows"]]
            for i, j in align(sa, sb):
                if i is None or j is None:
                    r = rows_m[i] if j is None else tp["rows"][j]
                    dis.append(dict(ctx, kind="row_unmatched", extractor="pdfplumber",
                                    only_in="pymupdf" if j is None else "pdfplumber", row=r["row"],
                                    tokens=[c for s in stations for c in toks(r["cells"].get(s))]))
                    continue
                st_p["rows_paired"] += 1
                rm, rp = rows_m[i], tp["rows"][j]
                for s in stations:
                    st_p["cells_compared"] += 1
                    a, b = rm["cells"].get(s), rp["cells"].get(s)
                    if a == b:
                        st_p["cells_agree"] += 1
                    else:
                        dis.append(dict(ctx, kind="cell", extractor="pdfplumber", row=rm["row"], station=s,
                                        pymupdf=a, other=b))
                st_p["rows_highlight_compared"] += 1
                st_p["highlight_cells_pymupdf"] += len(rm["highlight"])
                st_p["highlight_cells_pdfplumber"] += len(rp["highlight"])
                # presence per cell + hue family (exact hex differs between MuPDF fills and a pdfium raster)
                fm = {s_: fam(c) for s_, c in rm["highlight"].items()}
                fp = {s_: fam(c) for s_, c in rp["highlight"].items()}
                if rm["highlighted"] == rp["highlighted"] and fm == fp:
                    st_p["rows_highlight_agree"] += 1
                    for s_ in fm:
                        hexpairs[(rm["highlight"][s_], rp["highlight"][s_])] += 1
                else:
                    dis.append(dict(ctx, kind="highlight", extractor="pdfplumber", row=rm["row"],
                                    pymupdf={"highlighted": rm["highlighted"], "cells": rm["highlight"]},
                                    other={"highlighted": rp["highlighted"], "cells": rp["highlight"]}))
        # ---- pdftotext -layout
        tl = L.get(k)
        if tl is None:
            dis.append(dict(ctx, kind="table_missing", extractor="pdftotext"))
            continue
        if tl["ncols"] != len(stations):
            dis.append(dict(ctx, kind="column_count_differs", extractor="pdftotext", pymupdf=len(stations),
                            other=tl["ncols"]))
            continue
        st_l["tables"] += 1
        sa = [tuple(c for s in stations for c in toks(r["cells"].get(s))) for r in rows_m]
        sb = [tuple(r["tokens"]) for r in tl["rows"]]
        for i, j in align(sa, sb):
            if i is None or j is None:
                dis.append(dict(ctx, kind="row_unmatched", extractor="pdftotext",
                                only_in="pymupdf" if j is None else "pdftotext",
                                row=rows_m[i]["row"] if j is None else tl["rows"][j]["row"],
                                tokens=list(sa[i] if j is None else sb[j])))
                continue
            st_l["rows_paired"] += 1
            rm, rl = rows_m[i], tl["rows"][j]
            if rl["cells"] is not None:
                st_l["rows_full"] += 1
                for ci, s in enumerate(stations):
                    st_l["cells_compared_by_column"] += 1
                    a, b = rm["cells"].get(s), rl["cells"][ci]
                    if a == b:
                        st_l["cells_agree_by_column"] += 1
                    else:
                        dis.append(dict(ctx, kind="cell", extractor="pdftotext", row=rm["row"], station=s,
                                        pymupdf=a, other=b))
            else:
                st_l["rows_sequence_only"] += 1
                if list(sa[i]) == rl["tokens"]:
                    st_l["rows_sequence_agree"] += 1
                else:
                    dis.append(dict(ctx, kind="row_tokens", extractor="pdftotext", row=rm["row"],
                                    pymupdf=list(sa[i]), other=rl["tokens"]))
    for prob in gp.get("problems", []):
        dis.append({"kind": "extractor_problem", "extractor": "pdfplumber", "text": prob})
    for prob in gl.get("problems", []):
        dis.append({"kind": "extractor_problem", "extractor": "pdftotext", "text": prob})
    st_p["highlight_colour_pairs"] = [{"pymupdf_fill": a, "pdfium_raster": b, "cells": n}
                                      for (a, b), n in sorted(hexpairs.items())]
    return {"agree": not dis, "pymupdf_vs_pdfplumber": st_p, "pymupdf_vs_pdftotext": st_l,
            "disagreement_count": len(dis), "disagreements": dis}


# ------------------------------------------------------------------------------------------------ typo rule
def served(t, stations):
    return [hm(t["times"][s]) for s in stations if t["times"].get(s)]


def windows_of(directions):
    """The parser's highlight-window rule (patco_pdf_parse_v3.parse_pdf, 'highlight windows'), recomputed from the
    trips after the typo rule: for each run of highlighted trips, start = the earliest first printed time of its trips
    and end = the latest last printed time (in travel order)."""
    out = []
    for D in directions:
        run = []
        for t in D["trips"] + [None]:
            if t is not None and t["highlighted"]:
                run.append(t)
                continue
            if run:
                fl = [served(x, D["stations"]) for x in run]
                fl = [(v[0], v[-1]) for v in fl if v]
                out.append({"direction": D["direction"], "table": D["table"],
                            "start": fmt(min(a for a, _ in fl)), "end": fmt(max(b for _, b in fl)),
                            "trips": len(run),
                            "first_trip_departure": fmt(served(run[0], D["stations"])[0]) if served(run[0], D["stations"]) else None,
                            "last_trip_departure": fmt(served(run[-1], D["stations"])[0]) if served(run[-1], D["stations"]) else None,
                            "rows": [run[0]["row"], run[-1]["row"]]})
                run = []
    return out


def projected_departure(D):
    """Sort key per trip: the first-station departure implied by the trip's printed times (median over its stations
    of time - median offset of that station from the first station, offsets taken from the table itself)."""
    st = D["stations"]
    offs = collections.defaultdict(list)
    for t in D["trips"]:
        if not t["times"].get(st[0]):
            continue
        b = hm(t["times"][st[0]])
        for s in st:
            if t["times"].get(s):
                offs[s].append(hm(t["times"][s]) - b)
    med = {s: statistics.median(v) for s, v in offs.items()}
    keys = []
    for t in D["trips"]:
        est = [hm(t["times"][s]) - med[s] for s in st if t["times"].get(s) and s in med]
        if est:
            keys.append(statistics.median(est))
        else:
            v = served(t, st)
            keys.append(v[0] if v else 0)
    return keys


def column_order_problems(D):
    out = []
    last = {}
    for t in D["trips"]:
        for s in D["stations"]:
            v = t["times"].get(s)
            if not v:
                continue
            if s in last and hm(v) <= last[s]:
                out.append({"row": t["row"], "station": s, "time": v, "previous": fmt(last[s])})
            last[s] = hm(v)
    return out


def apply_rule(raw, agreement, P, grid=None):
    res = copy.deepcopy(raw)
    anomalies = res.get("anomalies", [])
    content_w = [w for w in res["warnings"] if re.search(CONTENT_RE, w)]
    serious = [w for w in res["warnings"] if re.search(P.SERIOUS_RE, w)]
    structural = list(res["errors"]) + [w for w in serious if not re.search(CONTENT_RE, w)]
    flags = []
    res["human_check"] = False
    if not agreement["agree"]:
        res["warnings"].append("extractor disagreement: %d differences between the PyMuPDF, pdfplumber and "
                               "pdftotext readings of the printed cells (see agreement.disagreements)"
                               % agreement["disagreement_count"])
        res["parse_ok"] = False
        res["confidence"] = "fail"
        res["human_check"] = True
        rule = "blocked_disagreement" if (anomalies or content_w) else "disagreement"
    elif not (anomalies or content_w):
        rule = "not_needed"
    elif structural:
        rule = "blocked_structural"
    else:
        rule = "applied"
        changed = set()
        dropped = set()     # (page, direction, table, printed row) removed as duplicates
        for D in res["directions"]:
            tk = (D["page"], D["direction"], D["table"])
            an = [a for a in anomalies if (a["page"], a["direction"], a["table"]) == tk]
            by_row = {t["row"]: t for t in D["trips"]}
            drop = set()
            for a in an:
                if a["kind"] != "duplicate_row":
                    continue
                keep = by_row[a["rows"][0]]
                copies = [by_row[r] for r in a["rows"]]
                if any(c["times"] != keep["times"] for c in copies):
                    continue    # printed cells equal but times differ (cannot happen: times derive from cells)
                hl_any = any(c["highlighted"] for c in copies)
                keep["printed_rows"] = list(a["rows"])
                if hl_any != keep["highlighted"]:
                    keep["highlighted"] = hl_any
                drop |= set(a["rows"][1:])
                flags.append({"kind": "duplicate_row", "severity": "info", "notify": True, "action": "collapsed",
                              "page": D["page"], "direction": D["direction"], "table": D["table"],
                              "printed_rows": list(a["rows"]), "kept_printed_row": a["rows"][0],
                              "first_cell": a.get("first_cell"), "highlighted": hl_any})
            reorder = any(a["kind"] == "row_order" for a in an)
            if not drop and not reorder:
                continue
            changed.add(tk)
            dropped |= {tk + (r,) for r in drop}
            trips = [t for t in D["trips"] if t["row"] not in drop]
            if reorder:
                D2 = dict(D, trips=trips)
                ks = projected_departure(D2)
                order = sorted(range(len(trips)), key=lambda i: (ks[i], i))
                trips = [trips[i] for i in order]
            for n, t in enumerate(trips, start=1):
                t.setdefault("printed_rows", [t["row"]])
                t["printed_row"] = t["printed_rows"][0]
                t["row"] = n
            D["trips"] = trips
            D["trip_count"] = len(trips)
            D["highlighted_trip_count"] = sum(1 for t in trips if t["highlighted"])
            moved = [(t["printed_row"], t["row"]) for t in trips]
            if reorder:
                flags.append({"kind": "row_order", "severity": "info", "notify": True,
                              "action": "rows sorted by projected departure and renumbered",
                              "page": D["page"], "direction": D["direction"], "table": D["table"],
                              "printed_rows_out_of_order": sorted(a["row"] for a in an if a["kind"] == "row_order"),
                              "moved": [{"printed_row": p, "row": r} for p, r in moved if p != r][:40]})
            # skip summary in the new order (same rule as the parser)
            ss = []
            for s in D["stations"]:
                rs = [t for t in trips if s in t["skipped"]]
                if rs:
                    ss.append({"station": s, "trips": len(rs),
                               "first_trip_start": fmt(served(rs[0], D["stations"])[0]) if served(rs[0], D["stations"]) else None,
                               "last_trip_start": fmt(served(rs[-1], D["stations"])[0]) if served(rs[-1], D["stations"]) else None})
            D["skip_summary"] = ss
            for p in column_order_problems(D):
                flags.append({"kind": "row_order_residual", "severity": "info", "notify": True,
                              "action": "published as printed", "page": D["page"], "direction": D["direction"],
                              "table": D["table"], **p})
        for a in anomalies:
            if a["kind"] in ("nonmonotonic_trip", "implausible_run_time"):
                D = next(D for D in res["directions"] if (D["page"], D["direction"], D["table"]) ==
                         (a["page"], a["direction"], a["table"]))
                t = next(t for t in D["trips"] if t.get("printed_row", t["row"]) == a["row"])
                f = {"kind": a["kind"], "severity": "info", "notify": True, "action": "published as printed",
                     "page": a["page"], "direction": a["direction"], "table": a["table"], "row": t["row"],
                     "printed_row": a["row"]}
                for k in ("printed", "culprits", "minutes"):
                    if k in a:
                        f[k] = a[k]
                flags.append(f)
        if changed:
            res["highlight_windows"] = windows_of(res["directions"])
            hs = res["highlight_summary"]
            hs["total_trips"] = sum(D["trip_count"] for D in res["directions"])
            hs["highlighted_trips"] = sum(D["highlighted_trip_count"] for D in res["directions"])
            hs["mode"] = ("all" if hs["total_trips"] and hs["highlighted_trips"] == hs["total_trips"]
                          else "partial" if hs["highlighted_trips"] else "none")
            if grid is not None and dropped:
                # colour statistics without the collapsed duplicate rows (same definition as the parser)
                cc = {}
                for G in grid["tables"]:
                    for gr in G["rows"]:
                        if (G["page"], G["direction"], G["table"], gr["row"]) in dropped:
                            continue
                        for hx in gr["highlight"].values():
                            c = cc.setdefault(hx, {"colour": hx, "cells": 0, "rows": set(), "pages": set()})
                            c["cells"] += 1
                            c["rows"].add((G["direction"], G["table"], gr["row"]))
                            c["pages"].add(G["page"])
                fam_old = {c["colour"]: c["family"] for c in hs["colours"]}
                hs["colours"] = [{"colour": k, "cells": cc[k]["cells"], "rows": len(cc[k]["rows"]),
                                  "pages": sorted(cc[k]["pages"]), "family": fam_old.get(k) or fam(k)}
                                 for k in sorted(cc)]
        res["warnings"] = [w for w in res["warnings"] if not re.search(CONTENT_RE, w)]
        res["parse_ok"] = not res["errors"] and not [w for w in res["warnings"] if re.search(P.SERIOUS_RE, w)]
        review = [w for w in res["warnings"] if re.search(P.REVIEW_RE, w)]
        res["confidence"] = "fail" if not res["parse_ok"] else ("review" if review else "high")
        flags.append({"kind": "content_warnings_moved", "severity": "info", "notify": True,
                      "action": "moved from warnings (printed data published as given)", "warnings": content_w})
    res["parse_flags"] = flags
    res["typo_rule"] = rule
    res["agreement"] = agreement
    return res


def main():
    S, RAW, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
    P = load_parser(S)
    global _FAMILY
    _FAMILY = P.hue_family
    os.makedirs(OUT, exist_ok=True)
    idx = json.load(open(os.path.join(S, "patco/corpus/INDEX.json")))["entries"]
    summary = []
    for e in idx:
        key = e["source"] + "__" + os.path.splitext(os.path.basename(e["file"]))[0]
        raw = json.load(open(os.path.join(RAW, key + ".json")))
        g = {m: json.load(open(os.path.join(RAW, "%s.grid_%s.json" % (key, m)))) for m in ("pymupdf", "plumber", "layout")}
        ag = compare(g["pymupdf"], g["plumber"], g["layout"])
        res = apply_rule(raw, ag, P, g["pymupdf"])
        with open(os.path.join(OUT, key + ".json"), "w") as f:
            f.write(json.dumps(res, indent=1))
        base = json.load(open(e["parsed_json"])) if e.get("parsed_json") and os.path.exists(e["parsed_json"]) else None
        hs = res["highlight_summary"]
        summary.append({
            "key": key, "source_file": res["source_file"], "service_date": res["service_date"],
            "title": res["title"],
            "parse_status": {"confidence": res["confidence"], "parse_ok": res["parse_ok"],
                             "parser_confidence": raw["confidence"], "human_check": res["human_check"],
                             "v2_baseline_confidence": base["confidence"] if base else None,
                             "errors": len(res["errors"]), "warnings": len(res["warnings"])},
            "highlight": {"mode": hs["mode"], "highlighted_trips": hs["highlighted_trips"],
                          "total_trips": hs["total_trips"],
                          "colours": [{"colour": c["colour"], "family": c["family"], "cells": c["cells"],
                                       "rows": c["rows"]} for c in hs["colours"]],
                          "windows": [[w["direction"], w["start"], w["end"], w["trips"]] for w in res["highlight_windows"]],
                          "v2_baseline_mode": base["highlight_summary"]["mode"] if base else None,
                          "v2_baseline_highlighted_trips": base["highlight_summary"]["highlighted_trips"] if base else None},
            "agreement": {"agree": ag["agree"], "disagreements": ag["disagreement_count"],
                          "pdfplumber_cells": "%d/%d" % (ag["pymupdf_vs_pdfplumber"]["cells_agree"],
                                                         ag["pymupdf_vs_pdfplumber"]["cells_compared"]),
                          "pdfplumber_highlight_rows": "%d/%d" % (ag["pymupdf_vs_pdfplumber"]["rows_highlight_agree"],
                                                                  ag["pymupdf_vs_pdfplumber"]["rows_highlight_compared"]),
                          "pdftotext_cells_by_column": "%d/%d" % (ag["pymupdf_vs_pdftotext"]["cells_agree_by_column"],
                                                                  ag["pymupdf_vs_pdftotext"]["cells_compared_by_column"]),
                          "pdftotext_rows_sequence_only": "%d/%d" % (ag["pymupdf_vs_pdftotext"]["rows_sequence_agree"],
                                                                     ag["pymupdf_vs_pdftotext"]["rows_sequence_only"]),
                          "kinds": dict(sorted(collections.Counter(d["kind"] for d in ag["disagreements"]).items()))},
            "typo": {"rule": res["typo_rule"],
                     "anomalies": dict(sorted(collections.Counter(a["kind"] for a in raw.get("anomalies", [])).items())),
                     "flags": [f["kind"] + ":" + f["action"] for f in res["parse_flags"]]},
        })
        print(key, raw["confidence"], "->", res["confidence"], "agree=%s(%d)" % (ag["agree"], ag["disagreement_count"]),
              res["typo_rule"], hs["mode"])
    with open(os.path.join(OUT, "_summary.json"), "w") as f:
        f.write(json.dumps({"generated_from": "patco/corpus/INDEX.json (%d PDFs), parser today=2026-12-24" % len(idx),
                            "pdfs": summary}, indent=1))


if __name__ == "__main__":
    main()

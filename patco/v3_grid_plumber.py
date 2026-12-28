#!/usr/bin/env python3
"""Cell-grid reader 2 of 3 for PATCO schedule PDFs: pdfplumber (pdfminer.six) words, plus a pdfium raster for colour.

usage: python -I v3_grid_plumber.py INPUT.pdf OUT_GRID.json

patco_pdf_agree_v3.py compares this reader's cells with the other two readers (patco_pdf_parse_v3.py with PyMuPDF,
v3_grid_layout.py with pdftotext). It shares no code with them and does not use PyMuPDF.

How a page is read:
  * words: pdfplumber extract_words(x_tolerance=1.5, y_tolerance=2, keep_blank_chars=False, use_text_flow=False).
    Tokens are H:MM[A|P] times and the Wingdings skip arrow (written "->");
  * "12:06" followed by a lone "A"/"P" word on the same line (gap <= 6 pt) is one token (2023-24 PDFs print
    "12:06 A");
  * U+25BA "►" is dropped from words: the 2024-25 OpenSans PDFs contain it as text without a glyph (next to the
    visible Wingdings arrow), so it is not printed content;
  * tables: every page; one table per WESTBOUND / EASTBOUND header (the next word on its line must be "TO"). Its
    region is the header's half of the page, from the header down to the next header in that half;
  * station columns come from the rotated header labels (chars with upright == False), mapped to station names by
    their letters and digits. A two-line label ("8TH &" / "MARKET") is two adjacent groups, joined here;
  * rows: tokens are bucketed by centre y in 3-pt steps, and adjacent buckets are merged. A row without any time
    token (e.g. the legend arrow under a table) is not a trip and is dropped (listed in "notes");
  * a token goes to the nearest column centre: the median of a cluster of token x-centres when there is one cluster
    per station label, otherwise the label centre (reported as a problem). Several tokens in one cell are joined
    with "|";
  * highlight: the page is rendered by pdfium (pdfplumber.to_image, pypdfium2) at 144 dpi. A cell is highlighted
    when >= 50% of the light (non-ink) pixels in its word box are tinted (max-min channel >= 16); its colour is the
    per-channel median of those pixels. pdfplumber's own rect colours are not used: pdfminer reads a 3-operand fill
    such as "0.851 0.91 0.961 scn" (in TW_2026-12-05_SilverSleigh) as the single value 0.961, and converts CMYK
    differently from MuPDF (e.g. #ffd400 vs #ffd101). A row is highlighted when >= 50% of its non-empty cells are.

Output: {"method", "tables": [{page, direction, stations, column_method, rows: [{row, cells: {station: token|None},
         highlight: {station: "#rrggbb"}, highlighted}]}], "problems": [...], "notes"?: [...]}
The PDF is data: its text is only matched against fixed patterns.
"""
import collections
import json
import re
import statistics
import sys

import pdfplumber

TIME = re.compile(r"^(\d{1,2}):(\d{2})([AaPp])([^\w\s]*)$")
BARE = re.compile(r"^\d{1,2}:\d{2}$")
ARROWS = {"\u00e0", "\uf0e0", "\u2192", "\u279c", "\u2794", "\u27a1"}
INVISIBLE = "\u25ba"   # "►" has no glyph in the OpenSans PDFs (prints nothing): dropped from words
RES = 144              # raster resolution (dpi) for the highlight check
TINT_MIN = 16
WB = ["Lindenwold", "Ashland", "Woodcrest", "Haddonfield", "Westmont", "Collingswood", "Ferry Avenue", "Broadway",
      "City Hall", "Franklin Square", "8th & Market", "9/10th & Locust", "12/13th & Locust", "15/16th & Locust"]
KEYS = {"LINDENWOLD": "Lindenwold", "ASHLAND": "Ashland", "WOODCREST": "Woodcrest", "HADDONFIELD": "Haddonfield",
        "WESTMONT": "Westmont", "COLLINGSWOOD": "Collingswood", "FERRYAVENUE": "Ferry Avenue",
        "FERRYAVE": "Ferry Avenue", "BROADWAY": "Broadway", "CITYHALL": "City Hall",
        "FRANKLINSQUARE": "Franklin Square", "FRANKLINSQ": "Franklin Square", "8THMARKET": "8th & Market",
        "8THMARKETST": "8th & Market", "910THLOCUST": "9/10th & Locust", "1213THLOCUST": "12/13th & Locust",
        "1516THLOCUST": "15/16th & Locust"}


def key(s):
    return re.sub(r"[^A-Z0-9]", "", s.upper())


def norm_tok(t):
    if t in ARROWS or (t and all(c in ARROWS for c in t)):
        return "->"
    m = TIME.match(t)
    return "%d:%s%s%s" % (int(m.group(1)), m.group(2), m.group(3).upper(), m.group(4))


def merge_ampm(words):
    words = sorted(words, key=lambda w: (round(w["top"]), w["x0"]))
    out, i = [], 0
    while i < len(words):
        w = words[i]
        if BARE.match(w["text"]):
            # the next word on the same line to the right
            cy = (w["top"] + w["bottom"]) / 2
            nxt = [u for u in words if u is not w and re.match(r"^[AaPp]$", u["text"])
                   and abs((u["top"] + u["bottom"]) / 2 - cy) < 3 and -1 <= u["x0"] - w["x1"] <= 6]
            if nxt:
                u = min(nxt, key=lambda u: u["x0"])
                m = dict(w, text=w["text"] + u["text"].upper(), x1=u["x1"], bottom=max(w["bottom"], u["bottom"]),
                         top=min(w["top"], u["top"]))
                out.append(m)
                u["_used"] = True
                i += 1
                continue
        if not w.get("_used"):
            out.append(w)
        i += 1
    return [w for w in out if not w.get("_used")]


def rotated_labels(page):
    """Rotated (non-upright) chars -> station labels. Chars are grouped by x0 and then split into vertical runs
    (a gap > 3 pt starts a new label), so labels of two tables stacked on one page stay apart. Only labels that
    name a station are returned, each with its station name."""
    cols = collections.defaultdict(list)
    for c in page.chars:
        if not c.get("upright", True):          # spaces kept: they bridge the words of one label
            cols[round(c["x0"])].append(c)
    groups = []
    for x in sorted(cols):
        cs = sorted(cols[x], key=lambda c: c["top"])
        runs = [[cs[0]]]
        for c in cs[1:]:
            if c["top"] - runs[-1][-1]["bottom"] > 3:
                runs.append([c])
            else:
                runs[-1].append(c)
        for run in runs:
            # vertical-up text: the bottom char reads first
            run = sorted((c for c in run if c["text"].strip()), key=lambda c: -c["top"])
            if not run:
                continue
            groups.append({"x0": min(c["x0"] for c in run), "x1": max(c["x1"] for c in run),
                           "top": min(c["top"] for c in run), "bottom": max(c["bottom"] for c in run),
                           "text": "".join(c["text"] for c in run)})
    groups.sort(key=lambda g: (g["x0"], g["top"]))
    # two-line labels: two unknown fragments, side by side (< 25 pt apart), overlapping vertically
    used = set()
    out = []
    for i, p in enumerate(groups):
        if i in used:
            continue
        if key(p["text"]) not in KEYS:
            for j in range(i + 1, len(groups)):
                g = groups[j]
                if j in used or g["x0"] - p["x0"] >= 25:
                    continue
                if g["top"] > p["bottom"] or p["top"] > g["bottom"]:
                    continue
                if key(g["text"]) not in KEYS and key(p["text"] + g["text"]) in KEYS:
                    p = dict(p, x1=max(p["x1"], g["x1"]), text=p["text"] + " " + g["text"],
                             top=min(p["top"], g["top"]), bottom=max(p["bottom"], g["bottom"]))
                    used.add(j)
                    break
        out.append(p)
    return [dict(g, station=KEYS[key(g["text"])]) for g in out if key(g["text"]) in KEYS]


def is_header(w, words):
    """A direction header is WESTBOUND/EASTBOUND whose next word on the line is "TO" ("... 12:45 AM EASTBOUND TRAIN ..."
    banners are not headers)."""
    if w["text"] not in ("WESTBOUND", "EASTBOUND"):
        return False
    right = [u for u in words if u is not w and abs(u["top"] - w["top"]) < 10 and u["x0"] >= w["x1"] - 1]
    if not right:
        return False
    nxt = min(right, key=lambda u: u["x0"])     # the next word on that line (often in a larger font, offset)
    return nxt["text"].upper() == "TO"


def extract(path):
    res = {"method": "pdfplumber (v3_grid_plumber, critic_recheck method generalised)", "tables": [], "problems": []}
    with pdfplumber.open(path) as pdf:
        for pno, page in enumerate(pdf.pages, start=1):
            W = page.width
            words = page.extract_words(keep_blank_chars=False, use_text_flow=False, x_tolerance=1.5, y_tolerance=2)
            words = [dict(w, text=w["text"].replace(INVISIBLE, "")) for w in words]
            words = [w for w in words if w["text"]]
            words = merge_ampm(words)
            heads = [w for w in words if is_header(w, words)]
            if not heads:
                continue
            labels = rotated_labels(page)
            toks = [w for w in words if TIME.match(w["text"]) or all(c in ARROWS for c in w["text"])]
            img = page.to_image(resolution=RES).original.convert("RGB")
            px = img.load()
            IW, IH = img.size
            sc = RES / 72.0
            ox, oy = page.bbox[0], page.bbox[1]

            def tint(w, pad=1.0):
                """(share of light pixels that are tinted, median colour of the tinted ones) inside the word box."""
                x0, x1 = int((w["x0"] - pad - ox) * sc), int((w["x1"] + pad - ox) * sc)
                y0, y1 = int((w["top"] - pad - oy) * sc), int((w["bottom"] + pad - oy) * sc)
                light = 0
                tinted = []
                for y in range(max(0, y0), min(IH, y1 + 1), 2):
                    for x in range(max(0, x0), min(IW, x1 + 1), 2):
                        r, g, b = px[x, y]
                        if r + g + b < 260:
                            continue
                        light += 1
                        if max(r, g, b) - min(r, g, b) >= TINT_MIN:
                            tinted.append((r, g, b))
                if not light:
                    return 0.0, None
                col = None
                if tinted:
                    col = "#%02x%02x%02x" % tuple(int(statistics.median(c[i] for c in tinted)) for i in range(3))
                return len(tinted) / light, col
            for h in sorted(heads, key=lambda w: (w["top"], w["x0"])):
                side_left = (h["x0"] + h["x1"]) / 2 < W / 2
                x_lo, x_hi = (0, W / 2) if side_left else (W / 2, W)
                below = [u for u in heads if u is not h and ((u["x0"] + u["x1"]) / 2 < W / 2) == side_left
                         and u["top"] > h["bottom"] + 5]
                y_hi = min([u["top"] for u in below] + [page.height])
                direction = "westbound" if h["text"] == "WESTBOUND" else "eastbound"
                tt = [t for t in toks if x_lo <= (t["x0"] + t["x1"]) / 2 < x_hi and h["bottom"] < t["top"] < y_hi]
                labs = sorted([l for l in labels if x_lo <= (l["x0"] + l["x1"]) / 2 < x_hi and h["bottom"] < l["top"] < y_hi
                               and (not tt or l["bottom"] <= min(t["top"] for t in tt) + 2)], key=lambda l: l["x0"])
                stations = [l["station"] for l in labs]
                exp = WB if direction == "westbound" else list(reversed(WB))
                it_ = iter(exp)
                if not stations or len(set(stations)) != len(stations) or not all(s in it_ for s in stations):
                    res["problems"].append("p%d %s: station labels %s not in travel order" % (pno, direction, stations))
                # rows: 3-pt buckets of the token centre y, adjacent buckets merged
                buckets = collections.defaultdict(list)
                for t in tt:
                    buckets[round((t["top"] + t["bottom"]) / 2 / 3)].append(t)
                rows = []
                for k in sorted(buckets):
                    if rows and k - rows[-1][0] <= 1:
                        rows[-1] = (k, rows[-1][1] + buckets[k])
                    else:
                        rows.append((k, list(buckets[k])))
                kept = [(k, rt) for k, rt in rows if any(TIME.match(t["text"]) for t in rt)]
                if len(kept) != len(rows):
                    res.setdefault("notes", []).append("p%d %s: %d row(s) without a time token dropped: %s" % (
                        pno, direction, len(rows) - len(kept),
                        [[norm_tok(t["text"]) for t in rt] for k, rt in rows if (k, rt) not in kept]))
                rows = kept
                tt = [t for _, rt in rows for t in rt]
                # columns: x-centre clusters
                xs = sorted((t["x0"] + t["x1"]) / 2 for t in tt)
                clusters = []
                if xs:
                    wmed = statistics.median(t["x1"] - t["x0"] for t in tt)
                    cur = [xs[0]]
                    for x in xs[1:]:
                        if x - cur[-1] > 0.5 * wmed:
                            clusters.append(cur)
                            cur = [x]
                        else:
                            cur.append(x)
                    clusters.append(cur)
                    clusters = [c for c in clusters if len(c) >= 2]
                if len(clusters) == len(stations):
                    centres = [statistics.median(c) for c in clusters]
                    col_method = "token-x-clusters"
                else:
                    centres = [(l["x0"] + l["x1"]) / 2 for l in labs]
                    col_method = "label-centres"
                    res["problems"].append("p%d %s: %d token clusters for %d station labels; nearest label used"
                                           % (pno, direction, len(clusters), len(stations)))
                out_rows = []
                for ri, (k, rt) in enumerate(rows, start=1):
                    cells = {s: [] for s in stations}
                    hlc = {}
                    for t in sorted(rt, key=lambda t: t["x0"]):
                        cx = (t["x0"] + t["x1"]) / 2
                        if not centres:
                            continue
                        j = min(range(len(centres)), key=lambda j: abs(centres[j] - cx))
                        cells[stations[j]].append(norm_tok(t["text"]))
                        frac, col = tint(t)
                        if frac >= 0.5:
                            hlc[stations[j]] = col
                    cl = {s: ("|".join(v) if v else None) for s, v in cells.items()}
                    n = sum(1 for v in cl.values() if v)
                    out_rows.append({"row": ri, "cells": cl, "highlight": hlc,
                                     "highlighted": bool(n) and len(hlc) / n >= 0.5})
                res["tables"].append({"page": pno, "direction": direction, "stations": stations,
                                      "column_method": col_method, "rows": out_rows})
    return res


if __name__ == "__main__":
    r = extract(sys.argv[1])
    with open(sys.argv[2], "w") as f:
        json.dump(r, f, indent=1, sort_keys=True)
    print("%s: tables=%s problems=%d" % (sys.argv[1].rsplit("/", 1)[-1],
                                         [(t["page"], t["direction"], len(t["rows"])) for t in r["tables"]],
                                         len(r["problems"])), file=sys.stderr)

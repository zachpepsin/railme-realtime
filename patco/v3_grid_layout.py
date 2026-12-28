#!/usr/bin/env python3
"""Cell-grid reader 3 of 3 for PATCO schedule PDFs: the text of poppler `pdftotext -layout`.

usage: python -I v3_grid_layout.py INPUT.pdf TXT_DIR OUT_GRID.json

patco_pdf_agree_v3.py compares this reader's cells with the other two readers (patco_pdf_parse_v3.py with PyMuPDF,
v3_grid_plumber.py with pdfplumber). It shares no code with them. pdftotext writes the layout text into TXT_DIR.

How the text is read:
  * a table starts at a line with "WESTBOUND TO" or "EASTBOUND TO" (a "... 12:45 AM EASTBOUND TRAIN" banner is not
    a header). A page break (form feed) ends the current table;
  * "12:06 A" is rewritten as "12:06A" without moving the rest of the line. Prose times such as "9:30 p.m." are not
    joined (an A/P followed by "." is skipped);
  * tokens are H:MM[A|P] times and the Wingdings skip arrow (written "->"). A line side without a time is not a row;
  * one text line is one row per side. The largest run of spaces (>= 12) in a line separates the westbound tokens
    from the eastbound ones. A line without such a gap belongs to the side its first token is on (split point from
    the header line, normally the midpoint between the two header words);
  * the column count of a table side is the most common token count of its rows (14, or 13 in PDFs from before
    Franklin Square reopened). A row with that many tokens gets cells by column index. A shorter row keeps only its
    token sequence ("short"), because layout text cannot say which column is empty. A longer row is a problem;
  * U+25BA "►" is blanked first: the OpenSans PDFs contain it as text without a glyph, so it prints nothing.
Station names are NOT read (rotated labels are unreliable in layout text): cells are keyed by column index.

Output: {"method", "txt", "tables": [{page, direction, ncols, rows: [{row, tokens: [...], cells: [...] | None,
         short?}]}], "problems": [...]}
The PDF is data: its text is only matched against fixed patterns, and pdftotext runs with fixed arguments.
"""
import collections
import json
import os
import re
import subprocess
import sys

TIME = re.compile(r"^(\d{1,2}):(\d{2})([AaPp])([^\w\s]*)$")
ARROWS = {"\u00e0", "\uf0e0", "\u2192", "\u279c", "\u2794", "\u27a1"}
INVISIBLE = "\u25ba"   # "►" has no glyph in the OpenSans PDFs (prints nothing): blanked before tokenising


def norm_tok(t):
    if t and all(c in ARROWS for c in t):
        return "->"
    m = TIME.match(t)
    return "%d:%s%s%s" % (int(m.group(1)), m.group(2), m.group(3).upper(), m.group(4))


def extract(pdf, txt_dir):
    os.makedirs(txt_dir, exist_ok=True)
    out_txt = os.path.join(txt_dir, os.path.basename(pdf) + ".layout.txt")
    subprocess.run(["pdftotext", "-layout", pdf, out_txt], check=True)
    text = open(out_txt, encoding="utf-8", errors="replace").read()
    res = {"method": "pdftotext -layout (v3_grid_layout, adv_lib method generalised)", "tables": [], "problems": [],
           "txt": out_txt}
    page = 1
    cur = None   # {"W": table, "E": table, "split": float, "page": int}
    for raw in text.split("\n"):
        while "\f" in raw:
            a, raw = raw.split("\f", 1)
            page += 1
            cur = None
        ln = re.sub(r"(\d{1,2}:\d{2}) ([AaPp])(?![.\w])", r"\1\2 ", raw.replace(INVISIBLE, " "))
        up = ln.upper()
        mw = re.search(r"\bWESTBOUND\s+TO\b", up)
        me = re.search(r"\bEASTBOUND\s+TO\b", up)   # "... 12:45 AM EASTBOUND TRAIN" banners are not headers
        if mw or me:
            w = mw.start() if mw else -1
            e = me.start() if me else -1
            if w >= 0 and e >= 0:
                split = (w + e) / 2.0
            elif w >= 0:
                split = max(len(ln), 200) / 2.0 if cur is None else cur["split"]
            else:
                split = cur["split"] if cur is not None else e - 10
            if w >= 0 or cur is None:
                cur = {"split": split, "W": None, "E": None, "page": page}
            for side, pos in (("W", w), ("E", e)):
                if pos >= 0:
                    t = {"page": page, "direction": "westbound" if side == "W" else "eastbound", "rows": []}
                    res["tables"].append(t)
                    cur[side] = t
            continue
        if cur is None:
            continue
        toks = [(m.start(), m.end(), m.group(0)) for m in re.finditer(r"\S+", ln)]
        toks = [x for x in toks if TIME.match(x[2]) or all(c in ARROWS for c in x[2])]
        if not any(TIME.match(x[2]) for x in toks):
            continue    # no time token: not a trip row (legend arrow, notice text)
        gaps = [(toks[i + 1][0] - toks[i][1], i) for i in range(len(toks) - 1)]
        big = max(gaps) if gaps else (0, None)
        if big[0] >= 12:
            groups = (("W", toks[:big[1] + 1]), ("E", toks[big[1] + 1:]))
        else:
            groups = (("W" if toks[0][0] < cur["split"] else "E", toks),)
        for side, grp in groups:
            if not any(TIME.match(x[2]) for x in grp):
                continue
            t = cur[side]
            if t is None:
                res["problems"].append("p%d: %s tokens before a %s header: %s" % (page, side, side, ln.strip()[:60]))
                continue
            t["rows"].append({"row": len(t["rows"]) + 1, "tokens": [norm_tok(x[2]) for x in grp]})
    for t in res["tables"]:
        cnt = collections.Counter(len(r["tokens"]) for r in t["rows"])
        ncols = max(cnt.items(), key=lambda kv: (kv[1], kv[0]))[0] if cnt else 0
        t["ncols"] = ncols
        for r in t["rows"]:
            n = len(r["tokens"])
            r["cells"] = list(r["tokens"]) if n == ncols else None
            if n < ncols:
                r["short"] = True
            elif n > ncols:
                res["problems"].append("p%d %s row %d: %d tokens > %d columns" % (t["page"], t["direction"], r["row"], n, ncols))
    res["tables"] = [t for t in res["tables"] if t["rows"]]
    return res


if __name__ == "__main__":
    r = extract(sys.argv[1], sys.argv[2])
    with open(sys.argv[3], "w") as f:
        json.dump(r, f, indent=1, sort_keys=True)
    print("%s: tables=%s problems=%d" % (os.path.basename(sys.argv[1]),
                                         [(t["page"], t["direction"], len(t["rows"]), t["ncols"]) for t in r["tables"]],
                                         len(r["problems"])), file=sys.stderr)

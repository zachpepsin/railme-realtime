#!/usr/bin/env python3
"""Parser for PATCO timetable / special-schedule PDFs (parser v3, PyMuPDF). Reader 1 of the three that
patco_pdf_agree_v3.py compares.

Usage:  python -I patco_pdf_parse_v3.py INPUT.pdf [--out OUT.json] [--today YYYY-MM-DD] [--no-pixel-check]
                                            [--grid-out GRID.json]
patco_hourly.py calls parse_pdf(path, today=..., pixel_check=True) in a child process.

How a PDF is read:
  * tables: one per WESTBOUND / EASTBOUND header, inside its coloured band; a table runs down to the next band below
    it. Its label is the large text (>= 20 pt) above the band; the first label is the PDF title, which gives the
    service date (weekday + M/D; the date in the file name is a fallback). A timetable book (an "EFFECTIVE" date and
    several table labels) gets no service date.
  * station columns: bold rotated labels under the band. If fewer than 10 are found, rotated spans whose text is a
    PATCO station label (or a known two-line fragment) are accepted whatever their font (the mid-2025 PDFs print the
    labels in "OpenSans-Regular"). A header in PATCO's travel order with whole stations missing (e.g. Franklin Square
    before it reopened) is accepted when it still has at least 10 stations, and the missing ones are treated as not
    served.
  * cells: time tokens (H:MM A/P; a "12:06 A" split in two is joined) and the Wingdings skip arrow. Column edges come
    from clusters of token left edges, cross-checked with the vertical rules (fallbacks: the rules, then the label
    midpoints). Rows come from the tokens' vertical centres.
  * highlight, whatever the colour: a cell is highlighted when its token centre lies in a visible (clip-aware,
    item-level) filled shape whose colour is not table chrome; Highlight/Square annotations count too. Chrome =
    grayscale fills (max-min channel < CHROME_SAT: black rules, white, gray zebra shading) and the direction-header
    band colour. The topmost such fill gives the colour, but there is no occlusion test (whether something is painted
    over it): the pixel check (tinted background pixels, also colour-agnostic) catches a fill that is painted over,
    and a vector/pixel disagreement is a serious warning. A row is highlighted when >= 50% of its non-empty cells
    are. Highlight colours are reported in highlight_summary; legend swatch colours and colour words in legends[].
  * printed-data anomalies (a row printed twice, rows out of order, times not increasing inside a row, an implausible
    run time) are listed in "anomalies" with the exact cells. Their warnings keep the confidence at "fail", so this
    parser on its own never publishes them: patco_pdf_agree_v3.py decides.
  * --grid-out / result["_grid"]: the printed cell grid (direction, row, station, printed token, highlight colour)
    for the three-reader agreement check. "_grid" is never written into the main JSON.
  * confidence: "high" = safe to publish trip updates automatically; "review" = the tables parsed but something is
    unusual (cell highlight, empty cell, markers); "fail" = do not trust the trip data. SERIOUS_RE and REVIEW_RE (at
    the end of this file) sort the warnings into these classes.

Output JSON:
  {source_file, service_date, title, tables[], effective_date, parse_ok, confidence, errors[], warnings[],
   legends[], notes[],
   directions:[{direction, headsign, table, page, stations[], gtfs_stop_ids[], column_method, rule_deviation_pt,
                trips:[{row, times:{station:'HH:MM'|None}, highlighted, skipped[], missing[],
                        highlighted_stations[], markers{} (only with footnote markers)}],
                trip_count, highlighted_trip_count, skip_summary[]}],
   highlight_windows:[{direction, table, start, end, trips, first_trip_departure, last_trip_departure, rows}],
   highlight_summary:{...}, anomalies[]}

Times are service-day relative "HH:MM" (24h). Arrivals after midnight on a trip that started
the previous evening are written 24:xx / 25:xx (GTFS convention). Rows at the top of a table
that start at 12:xxA-4:xxA are early-morning trips of the same service day (00:xx-04:xx).

Treat the PDF as untrusted data: nothing in it is executed or followed; text is only matched
against fixed patterns.
"""
import argparse
import datetime as dt
import json
import os
import re
import statistics
import sys

import fitz  # PyMuPDF

# ---------------------------------------------------------------- constants
# PATCO's 14 stations in westbound travel order (Lindenwold first); eastbound is the reverse.
# (label as printed in PDF header, canonical name, GTFS stop_id in PATCO's feed)
STATIONS_WB = [
    ("LINDENWOLD", "Lindenwold", "1"),
    ("ASHLAND", "Ashland", "2"),
    ("WOODCREST", "Woodcrest", "3"),
    ("HADDONFIELD", "Haddonfield", "4"),
    ("WESTMONT", "Westmont", "5"),
    ("COLLINGSWOOD", "Collingswood", "6"),
    ("FERRY AVENUE", "Ferry Avenue", "7"),
    ("BROADWAY", "Broadway", "8"),
    ("CITY HALL", "City Hall", "9"),
    ("FRANKLIN SQUARE", "Franklin Square", "10"),
    ("8TH & MARKET", "8th & Market", "11"),
    ("9/10TH & LOCUST", "9/10th & Locust", "12"),
    ("12/13TH & LOCUST", "12/13th & Locust", "13"),
    ("15/16TH & LOCUST", "15/16th & Locust", "14"),
]
LABEL2CANON = {lbl: (canon, sid) for lbl, canon, sid in STATIONS_WB}
# alias keys (letters and digits only) for older header wording, e.g. 2023-24 "FERRY AVE"
def _label_key(s):
    return re.sub(r"[^A-Z0-9]", "", s.upper())
LABEL_KEYS = {_label_key(lbl): (canon, sid) for lbl, canon, sid in STATIONS_WB}
LABEL_KEYS.update({"FERRYAVE": ("Ferry Avenue", "7"), "FERRYAVENUE": ("Ferry Avenue", "7"),
                   "8THMARKETST": ("8th & Market", "11"), "FRANKLINSQ": ("Franklin Square", "10")})
EXPECTED_ORDER = {
    "westbound": [c for _, c, _ in STATIONS_WB],
    "eastbound": [c for _, c, _ in reversed(STATIONS_WB)],
}
DIRECTION_WORDS = {"WESTBOUND": "westbound", "EASTBOUND": "eastbound"}
WEEKDAYS = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"]

TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})\s?([AaPp])[Mm]?([^\w\s]*)$")
ARROW_CHARS = {"\u00e0", "\uf0e0", "\u2192", "\u279c", "\u2794", "\u27a1"}  # Wingdings 'à' == right arrow
SYMBOL_FONTS = ("wingdings", "symbol", "dingbat", "webdings")

# A "highlight" fill: saturated yellow/orange (PATCO uses (1,.82,0); banners use (1,.77,.15)).
def is_yellow_fill(rgb):
    if not rgb or len(rgb) < 3:
        return False
    r, g, b = rgb[:3]
    return r >= 0.9 and 0.55 <= g <= 0.95 and b <= 0.45


def is_yellow_px(r, g, b):
    return r >= 190 and g >= 110 and b <= 130 and (r - b) >= 100


# colour-agnostic highlight ----------------------------------------------------------------------------------
CHROME_SAT = 0.06          # fills with max(rgb)-min(rgb) below this are grayscale table chrome
PX_TINT_MIN = 16           # pixel: max-min channel >= this (0-255) counts as a tinted (highlighted) background
FRAG = {"8TH", "MARKET", "8THMARKET", "910TH", "1213TH", "1516TH", "LOCUST", "FERRY", "AVENUE", "FRANKLIN", "SQUARE"}


def rgb_sat(rgb):
    return max(rgb[:3]) - min(rgb[:3])


def colour_hex(rgb):
    return "#%02x%02x%02x" % tuple(int(round(max(0.0, min(1.0, v)) * 255)) for v in rgb[:3])


def hue_family(rgb):
    """Coarse colour name of an RGB fill (0..1 floats): gray / red / orange / yellow / green / blue / purple."""
    r, g, b = rgb[:3]
    mx, mn = max(r, g, b), min(r, g, b)
    if mx - mn < CHROME_SAT:
        return "gray"
    d = mx - mn
    if mx == r:
        h = (60 * ((g - b) / d)) % 360
    elif mx == g:
        h = 60 * ((b - r) / d) + 120
    else:
        h = 60 * ((r - g) / d) + 240
    if h < 15 or h >= 330:
        return "red"
    if h < 40:
        return "orange"
    if h < 70:
        return "yellow"
    if h < 170:
        return "green"
    if h < 260:
        return "blue"
    return "purple"


COLOUR_WORDS = {"yellow": "yellow", "orange": "orange", "green": "green", "blue": "blue", "red": "red",
                "purple": "purple", "pink": "red", "gold": "yellow", "violet": "purple", "teal": "green"}


def _subpath_rects(items):
    """Item-level rectangles of a filled path: each 're'/'qu' item, and the bbox of every connected run of
    'l'/'c' segments (a new subpath starts where a segment does not begin at the previous end point)."""
    out, pts, last = [], [], None
    for it in items:
        k = it[0]
        if k == "re":
            out.append(fitz.Rect(it[1]))
            continue
        if k == "qu":
            out.append(it[1].rect)
            continue
        p = list(it[1:]) if k == "c" else [it[1], it[2]]
        start = p[0]
        if last is not None and (abs(start.x - last.x) > 0.01 or abs(start.y - last.y) > 0.01) and pts:
            out.append(fitz.Rect(min(q.x for q in pts), min(q.y for q in pts), max(q.x for q in pts), max(q.y for q in pts)))
            pts = []
        pts.extend(p)
        last = p[-1]
    if pts:
        out.append(fitz.Rect(min(q.x for q in pts), min(q.y for q in pts), max(q.x for q in pts), max(q.y for q in pts)))
    return out


def visible_fill_shapes(page):
    """Filled shapes with their visible rect (clipped by every enclosing clip path), colour and paint order."""
    shapes, stack = [], []
    for d in page.get_drawings(extended=True):
        lvl = d.get("level", 0)
        while stack and stack[-1][0] >= lvl:
            stack.pop()
        if d["type"] == "clip":
            stack.append((lvl, fitz.Rect(d["scissor"])))
            continue
        if d["type"] == "group":
            stack.append((lvl, None))
            continue
        f = d.get("fill")
        if f is None or len(f) < 3 or not (d.get("fill_opacity") is None or d.get("fill_opacity") > 0.2):
            continue
        clip = None
        for _, sc in stack:
            if sc is not None:
                clip = fitz.Rect(sc) if clip is None else clip & sc
        for r in _subpath_rects(d["items"]):
            v = fitz.Rect(r) if clip is None else (fitz.Rect(r) & clip)
            if v.is_empty or v.width <= 0 or v.height <= 0:
                continue
            shapes.append({"rect": v, "fill": tuple(f[:3]), "seqno": d.get("seqno", 0)})
    return shapes


# ---------------------------------------------------------------- helpers
def fmt_hhmm(minutes):
    if minutes is None:
        return None
    return "%02d:%02d" % (minutes // 60, minutes % 60)


def to_minutes(h, m, ap):
    h = int(h) % 12
    if ap.upper() == "P":
        h += 12
    return h * 60 + int(m)


def norm_label(s):
    s = s.upper().replace("\u2019", "'").replace("\u2013", "-")
    s = re.sub(r"\s+", " ", s).strip()
    s = s.replace(" AND ", " & ")
    return s


def rect_center(b):
    return ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0)


def inside(pt, r, pad=0.0):
    return r[0] - pad <= pt[0] <= r[2] + pad and r[1] - pad <= pt[1] <= r[3] + pad


def x_overlap(a0, a1, b0, b1):
    return max(0.0, min(a1, b1) - max(a0, b0))


# ---------------------------------------------------------------- extraction
def extract_tokens(page):
    """Split rawdict spans into whitespace-separated tokens with per-token bbox and font."""
    raw = page.get_text("rawdict")
    tokens = []
    spans = []
    for b in raw["blocks"]:
        if b.get("type") != 0:
            continue
        for line in b["lines"]:
            ldir = tuple(round(v, 2) for v in line["dir"])
            for s in line["spans"]:
                text = "".join(ch["c"] for ch in s["chars"])
                spans.append({"text": text, "bbox": tuple(s["bbox"]), "font": s["font"], "size": s["size"],
                              "flags": s["flags"], "color": s["color"], "dir": ldir})
                cur, cb = [], None
                symbol = any(f in s["font"].lower() for f in SYMBOL_FONTS)

                def flush():
                    if cur:
                        tokens.append({"text": "".join(cur), "bbox": tuple(cb), "font": s["font"],
                                       "size": s["size"], "flags": s["flags"], "color": s["color"],
                                       "dir": ldir, "symbol": symbol})

                for ch in s["chars"]:
                    c = ch["c"]
                    if c.isspace():
                        flush()
                        cur, cb = [], None
                        continue
                    if cb is None:
                        cb = list(ch["bbox"])
                    else:
                        cb = [min(cb[0], ch["bbox"][0]), min(cb[1], ch["bbox"][1]),
                              max(cb[2], ch["bbox"][2]), max(cb[3], ch["bbox"][3])]
                    cur.append(c)
                flush()
    return tokens, spans


def merge_split_ampm(tokens):
    """'12:06' followed (same line, <= 6 pt gap) by a lone 'A'/'P' token (not 'AM': banner text) -> '12:06A'."""
    out, i = [], 0
    bare = re.compile(r"^\d{1,2}:\d{2}$")
    while i < len(tokens):
        t = tokens[i]
        if (i + 1 < len(tokens) and bare.match(t["text"]) and t["dir"] == (1.0, 0.0)
                and re.match(r"^[AaPp]$", tokens[i + 1]["text"])):  # lone letter only: banners say "4:30 AM"
            u = tokens[i + 1]
            same_line = abs((t["bbox"][1] + t["bbox"][3]) / 2 - (u["bbox"][1] + u["bbox"][3]) / 2) < 3
            gap = u["bbox"][0] - t["bbox"][2]
            if same_line and -1 <= gap <= 6:
                m = dict(t)
                m["text"] = t["text"] + u["text"][0].upper()
                m["bbox"] = (t["bbox"][0], min(t["bbox"][1], u["bbox"][1]), u["bbox"][2], max(t["bbox"][3], u["bbox"][3]))
                out.append(m)
                i += 2
                continue
        out.append(t)
        i += 1
    return out


def printed_token(t):
    """Grid cell text: the printed text of one cell token, normalized: '4:30A' (hour without leading zero, A/P upper,
    footnote marker kept), '->' for the skip arrow, 'GLYPH:<text>' for anything else."""
    k = classify_token(t)
    if k == "arrow":
        return "->"
    if k == "time":
        m = TIME_RE.match(t["text"])
        return "%d:%s%s%s" % (int(m.group(1)), m.group(2), m.group(3).upper(), m.group(4) or "")
    return "GLYPH:" + t["text"]


def classify_token(t):
    if t["dir"] != (1.0, 0.0):
        return "other"
    if t["symbol"] or t["text"] in ARROW_CHARS:
        return "arrow" if all(c in ARROW_CHARS for c in t["text"]) else "glyph"
    if TIME_RE.match(t["text"]):
        return "time"
    return "other"


def find_direction_tables(page, spans, drawings, warnings):
    """Locate WESTBOUND/EASTBOUND headers and the coloured band each sits in."""
    tables = []
    fills = [d for d in drawings if d.get("fill") is not None and d["rect"].width > 100]
    for s in spans:
        word = norm_label(s["text"])
        if word not in DIRECTION_WORDS or s["dir"] != (1.0, 0.0):
            continue
        c = rect_center(s["bbox"])
        band = None
        band_fill = None
        for d in fills:
            r = d["rect"]
            if inside(c, (r.x0, r.y0, r.x1, r.y1)) and r.height < 80:
                if band is None or r.width * r.height < band.width * band.height:
                    band = r
                    band_fill = tuple(d["fill"][:3])
        if band is None:
            warnings.append("direction header %r at %s has no coloured band; using text extent" %
                            (word, [round(v) for v in s["bbox"]]))
            band = fitz.Rect(s["bbox"][0] - 20, s["bbox"][1] - 4, s["bbox"][2] + 300, s["bbox"][3] + 4)
        tables.append({"direction": DIRECTION_WORDS[word], "header_span": s, "band": band, "band_fill": band_fill})
    # headsign ("TO PHILADELPHIA, PA") = other white text inside band
    for t in tables:
        hs = [s["text"].strip() for s in spans
              if s is not t["header_span"] and s["dir"] == (1.0, 0.0)
              and inside(rect_center(s["bbox"]), tuple(t["band"])) and s["text"].strip()]
        t["headsign"] = " ".join(hs).strip() or None
    return tables


def station_headers(t, spans, warnings):
    """Rotated bold station labels below a direction band; merges split spans (same x0)."""
    band = t["band"]
    cands = [s for s in spans if s["dir"] == (0.0, -1.0) and "bold" in s["font"].lower()
             and band.x0 - 2 <= rect_center(s["bbox"])[0] <= band.x1 + 2
             and s["bbox"][1] >= band.y1 - 2 and s["bbox"][3] <= band.y1 + 220]
    if not cands:
        return []
    # keep only the first header group below the band (labels share a common baseline y1)
    y1s = sorted(round(s["bbox"][3]) for s in cands)
    base = statistics.median(y1s)
    cands = [s for s in cands if abs(s["bbox"][3] - base) < 40 or s["bbox"][3] < base + 5]
    groups = []
    for s in sorted(cands, key=lambda s: s["bbox"][0]):
        if groups and abs(groups[-1][0]["bbox"][0] - s["bbox"][0]) < 1.5:
            groups[-1].append(s)
        else:
            groups.append([s])
    # a two-line rotated label ("8TH &" / "MARKET", "9/10TH" / "& LOCUST") is two span groups
    # ~11-16 pt apart in x. Merge neighbours when neither is a station alone but the pair is.
    def _glabel(g):
        return norm_label(" ".join(s["text"] for s in sorted(g, key=lambda s: -s["bbox"][3])))
    merged = []
    for g in groups:
        if merged:
            prev = merged[-1]
            a, b = _glabel(prev), _glabel(g)
            gap = min(s["bbox"][0] for s in g) - min(s["bbox"][0] for s in prev)
            if (gap < 25 and _label_key(a) not in LABEL_KEYS and _label_key(b) not in LABEL_KEYS
                    and _label_key(a + " " + b) in LABEL_KEYS):
                merged[-1] = prev + [dict(s, _line2=True) for s in g]
                continue
        merged.append(g)
    groups = merged
    out = []
    for g in groups:
        if any(s.get("_line2") for s in g):
            first = [s for s in g if not s.get("_line2")]
            second = [s for s in g if s.get("_line2")]
            g = sorted(first, key=lambda s: -s["bbox"][3]) + sorted(second, key=lambda s: -s["bbox"][3])
        else:
            g = sorted(g, key=lambda s: -s["bbox"][3])  # vertical-up text: bottom piece reads first
        label = norm_label(" ".join(s["text"] for s in g))
        bb = (min(s["bbox"][0] for s in g), min(s["bbox"][1] for s in g),
              max(s["bbox"][2] for s in g), max(s["bbox"][3] for s in g))
        canon = LABEL2CANON.get(label)
        if canon is None:
            # tolerate "15/16TH  & LOCUST", missing ampersand spacing, the alias keys ("FERRY AVE")
            canon = LABEL_KEYS.get(_label_key(label))
        if canon is None:
            warnings.append("unknown station header label %r" % label)
            canon = (label.title(), None)
        out.append({"label": label, "name": canon[0], "stop_id": canon[1], "bbox": bb})
    return out


_station_headers_bold = station_headers   # the bold-only reader; station_headers below adds the non-bold fallback


def station_headers(t, spans, warnings):
    """Station labels: bold rotated labels first (_station_headers_bold). If fewer than 10 are found, rotated spans
    whose text is a PATCO station label or a known two-line fragment (FRAG) are accepted whatever their font, and that
    result is used when it finds more labels (warning "lenient: ..."). Municipality labels ("CITY OF CAMDEN",
    "HADDON TOWNSHIP") share the font but never match a station key, so they stay excluded."""
    out = _station_headers_bold(t, spans, warnings)
    if len(out) >= 10:
        return out
    marked = []
    n = 0
    for s in spans:
        k = _label_key(s["text"])
        if s["dir"] == (0.0, -1.0) and "bold" not in s["font"].lower() and k and (k in LABEL_KEYS or k in FRAG):
            marked.append(dict(s, font=s["font"] + "-AssumedBold"))
            n += 1
        else:
            marked.append(s)
    out2 = _station_headers_bold(t, marked, warnings)
    if len(out2) > len(out):
        warnings.append("lenient: accepted %d non-bold rotated station labels by text (font %r)" %
                        (n, sorted(set(s["font"] for s in spans if s["dir"] == (0.0, -1.0)))[:3]))
        return out2
    return out


def column_boundaries(table_rect, stations, time_tokens, vlines, warnings, ctx):
    """Column edges: preferred = clusters of left-aligned time-token x0; cross-check with
    vertical rules; fallback = rules, then label positions."""
    n = len(stations)
    x0s = sorted(t["bbox"][0] for t in time_tokens)
    clusters = []
    if x0s:
        size = statistics.median(t["size"] for t in time_tokens)
        thr = max(1.5, 0.5 * size)
        cur = [x0s[0]]
        for x in x0s[1:]:
            if x - cur[-1] > thr:
                clusters.append(cur)
                cur = [x]
            else:
                cur.append(x)
        clusters.append(cur)
        # drop tiny clusters (stray tokens) for the purpose of boundary estimation
        big = [c for c in clusters if len(c) >= max(2, 0.05 * len(x0s) / max(n, 1))]
        clusters = big
    bounds = None
    method = None
    if len(clusters) == n:
        lefts = [min(c) for c in clusters]
        rights = []
        for c in clusters:
            lo, hi = min(c), max(c)
            ws = [t["bbox"][2] for t in time_tokens if lo - 0.1 <= t["bbox"][0] <= hi + 0.1]
            rights.append(max(ws))
        bounds = [table_rect[0] - 3]
        for i in range(1, n):
            bounds.append((rights[i - 1] + lefts[i]) / 2.0)
        bounds.append(table_rect[2] + 3)
        method = "token-x0-clusters"
    else:
        warnings.append("%s: found %d time-token x clusters for %d stations; falling back" %
                        (ctx, len(clusters), n))
    # vertical rules inside the table
    vx = sorted(set(round(x, 1) for x in vlines if table_rect[0] + 3 < x < table_rect[2] - 3))
    if bounds is None and len(vx) == n - 1:
        bounds = [table_rect[0] - 3] + vx + [table_rect[2] + 3]
        method = "vertical-rules"
    if bounds is None:
        cx = [rect_center(s["bbox"])[0] for s in stations]
        bounds = [table_rect[0] - 3] + [(cx[i - 1] + cx[i]) / 2 for i in range(1, n)] + [table_rect[2] + 3]
        method = "label-midpoints"
        warnings.append("%s: column bounds from header label midpoints (least reliable)" % ctx)
    # cross-check with rules
    if method == "token-x0-clusters" and len(vx) == n - 1:
        worst = max(abs(a - b) for a, b in zip(bounds[1:-1], vx))
        lefts = [min(c) for c in clusters]
        for i, x in enumerate(vx):
            if not (lefts[i] < x < lefts[i + 1]):
                warnings.append("%s: vertical rule at x=%.1f does not separate token columns %d/%d" %
                                (ctx, x, i, i + 1))
        ctx_rules = worst
    else:
        ctx_rules = None
    # each station label centre should sit inside its column
    for i, s in enumerate(stations):
        cxs = rect_center(s["bbox"])[0]
        if not (bounds[i] - 2 <= cxs <= bounds[i + 1] + 2):
            warnings.append("%s: header %r centre x=%.1f outside its column [%.1f, %.1f]" %
                            (ctx, s["label"], cxs, bounds[i], bounds[i + 1]))
    return bounds, method, ctx_rules


def cluster_rows(tokens, size):
    """Group tokens into rows by vertical centre."""
    if not tokens:
        return []
    thr = 0.5 * size
    toks = sorted(tokens, key=lambda t: rect_center(t["bbox"])[1])
    rows = [[toks[0]]]
    for t in toks[1:]:
        cy = rect_center(t["bbox"])[1]
        ref = statistics.mean(rect_center(x["bbox"])[1] for x in rows[-1])
        if cy - ref > thr:
            rows.append([t])
        else:
            rows[-1].append(t)
    return rows


# ---------------------------------------------------------------- highlight helpers
class PixelSampler:
    def __init__(self, page, zoom=2.0):
        self.zoom = zoom
        self.pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
        self.w, self.h, self.n = self.pix.width, self.pix.height, self.pix.n
        self.buf = memoryview(self.pix.samples)

    def yellow_fraction(self, bbox, pad=1.0, grid=7):
        x0, y0, x1, y1 = bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad
        yel = light = 0
        for i in range(grid):
            for j in range(grid):
                x = int((x0 + (x1 - x0) * (i + 0.5) / grid) * self.zoom)
                y = int((y0 + (y1 - y0) * (j + 0.5) / grid) * self.zoom)
                if not (0 <= x < self.w and 0 <= y < self.h):
                    continue
                k = (y * self.w + x) * self.n
                r, g, b = self.buf[k], self.buf[k + 1], self.buf[k + 2]
                if r + g + b < 260:  # glyph ink
                    continue
                light += 1
                if is_yellow_px(r, g, b):
                    yel += 1
        return (yel / light) if light else 0.0

    def tinted_fraction(self, bbox, pad=1.0, grid=7):
        """Share of light (non-ink) sample pixels whose colour is tinted (max-min channel >= PX_TINT_MIN),
        whatever the hue."""
        x0, y0, x1, y1 = bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad
        tint = light = 0
        for i in range(grid):
            for j in range(grid):
                x = int((x0 + (x1 - x0) * (i + 0.5) / grid) * self.zoom)
                y = int((y0 + (y1 - y0) * (j + 0.5) / grid) * self.zoom)
                if not (0 <= x < self.w and 0 <= y < self.h):
                    continue
                k = (y * self.w + x) * self.n
                r, g, b = self.buf[k], self.buf[k + 1], self.buf[k + 2]
                if r + g + b < 260:  # glyph ink
                    continue
                light += 1
                if max(r, g, b) - min(r, g, b) >= PX_TINT_MIN:
                    tint += 1
        return (tint / light) if light else 0.0


# ---------------------------------------------------------------- date / title
def parse_title_date(title, filename, today, warnings):
    m = re.search(r"(MONDAY|TUESDAY|WEDNESDAY|THURSDAY|FRIDAY|SATURDAY|SUNDAY)\W+(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?",
                  title.upper())
    fm = re.search(r"(20\d\d)[-_](\d\d)[-_](\d\d)", os.path.basename(filename))
    fdate = None
    if fm:
        try:
            fdate = dt.date(int(fm.group(1)), int(fm.group(2)), int(fm.group(3)))
        except ValueError:
            fdate = None
    if not m:
        if fdate:
            warnings.append("no weekday+M/D in title; service_date taken from filename")
            return fdate.isoformat()
        return None
    wd, mo, da, yr = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4)
    cands = []
    if yr:
        y = int(yr)
        cands = [y + 2000 if y < 100 else y]
    elif fdate:
        cands = [fdate.year, fdate.year + 1, fdate.year - 1]
    else:
        cands = [today.year, today.year + 1, today.year - 1]
    best = None
    for y in cands:
        try:
            d = dt.date(y, mo, da)
        except ValueError:
            continue
        if WEEKDAYS[d.weekday()] == wd:
            if best is None or abs((d - (fdate or today)).days) < abs((best - (fdate or today)).days):
                best = d
    if best is None:
        warnings.append("title weekday %s does not match %d/%d in candidate years %s" % (wd, mo, da, cands))
        return fdate.isoformat() if fdate else None
    if fdate and fdate != best:
        warnings.append("title date %s != filename date %s" % (best, fdate))
    return best.isoformat()


# ---------------------------------------------------------------- main parse
def parse_pdf(path, today=None, pixel_check=True):
    today = today or dt.date.today()
    warnings, errors, legends, notes = [], [], [], []
    doc = fitz.open(path)
    directions = []
    titles = []
    unassigned_time_tokens = 0
    yellow_rects_all = []
    anomalies = []        # printed-data anomalies (typos) with exact cells
    grid_tables = []      # printed cell grid
    colour_cells = {}     # highlight colour hex -> {"colour", "cells", "rows", "pages"} ("family" added at the end)
    other_fills = {}      # non-chrome colours that cover no time cell (legend swatches, banners, art)
    px_used = pixel_check
    for pno, page in enumerate(doc):
        tokens, spans = extract_tokens(page)
        tokens = merge_split_ampm(tokens)
        drawings = page.get_drawings()
        vlines = []
        for d in drawings:
            for it in d["items"]:
                if it[0] == "l":
                    p1, p2 = it[1], it[2]
                    if abs(p1.x - p2.x) < 0.5 and abs(p1.y - p2.y) > 100:
                        vlines.append((p1.x, min(p1.y, p2.y), max(p1.y, p2.y)))
            r = d["rect"]
            if d["type"] in ("f", "fs") and abs(r.width) < 0.8 and r.height > 100:
                vlines.append(((r.x0 + r.x1) / 2, r.y0, r.y1))
        yellow = [d["rect"] for d in drawings if d.get("fill") is not None and is_yellow_fill(d["fill"])
                  and (d.get("fill_opacity") is None or d.get("fill_opacity") > 0.2)]
        # annotations used as highlights (Acrobat "Highlight" tool) -> treat the same way
        for a in page.annots() or []:
            if a.type[1] in ("Highlight", "Square"):
                col = (a.colors or {}).get("fill") or (a.colors or {}).get("stroke")
                if col and is_yellow_fill(col):
                    yellow.append(a.rect)
                    warnings.append("page %d: yellow %s annotation used as highlight" % (pno + 1, a.type[1]))
        sampler = PixelSampler(page) if pixel_check else None

        # tables first (no warnings depend on the order), so the header-band colour is known as chrome
        dtables = find_direction_tables(page, spans, drawings, warnings)
        band_cols = sorted(set(T["band_fill"] for T in dtables if T.get("band_fill")))

        def _is_chrome(rgb):
            return rgb_sat(rgb) < CHROME_SAT or any(max(abs(a - b) for a, b in zip(rgb, bc)) < 0.01 for bc in band_cols)

        hl_shapes, chrome_shapes = [], []
        for sh in visible_fill_shapes(page):
            if _is_chrome(sh["fill"]):
                if sh["rect"].width >= 4 and sh["rect"].height >= 4:   # thin rules cannot cover a time token
                    chrome_shapes.append(sh)
            else:
                hl_shapes.append(sh)
        for a in page.annots() or []:
            if a.type[1] in ("Highlight", "Square"):
                col = (a.colors or {}).get("fill") or (a.colors or {}).get("stroke")
                if col and len(col) >= 3 and not _is_chrome(tuple(col[:3])) and not is_yellow_fill(col):
                    hl_shapes.append({"rect": fitz.Rect(a.rect), "fill": tuple(col[:3]), "seqno": 10 ** 9})
                    warnings.append("page %d: %s %s annotation used as highlight" % (pno + 1, colour_hex(col), a.type[1]))
                elif col and is_yellow_fill(col):
                    hl_shapes.append({"rect": fitz.Rect(a.rect), "fill": tuple(col[:3]), "seqno": 10 ** 9})
        BUCKET = 24.0

        def _index(shs):
            idx = {}
            for i_, sh in enumerate(shs):
                for b_ in range(int(sh["rect"].y0 // BUCKET), int(sh["rect"].y1 // BUCKET) + 1):
                    idx.setdefault(b_, []).append(i_)
            return idx
        hl_idx, ch_idx = _index(hl_shapes), _index(chrome_shapes)
        hl_used = set()

        def cell_highlight(bbox):
            """Colour (rgb tuple) of the visible non-chrome fill under the token centre, or None."""
            cx, cy = rect_center(bbox)
            b_ = int(cy // BUCKET)
            cands = [hl_shapes[i_] for i_ in hl_idx.get(b_, ()) if inside((cx, cy), tuple(hl_shapes[i_]["rect"]))]
            if not cands:
                return None
            top = max(cands, key=lambda sh: sh["seqno"])
            # No paint-order occlusion test: compound "frame" paths (outer + inner rect, even-odd) would look like
            # opaque covers. A fill that is hidden or painted over is caught by the colour-agnostic pixel check
            # instead (vector/pixel disagreement -> serious warning -> confidence fail).
            hl_used.add(id(top))
            return top["fill"]

        # legends / notes (horizontal text that is not a time and not inside a table)
        for s in spans:
            txt = s["text"].strip()
            if not txt:
                continue
            low = txt.lower()
            if "highlighted" in low or "indicates" in low or "adjusted" in low or "will not stop" in low:
                legend = {"text": txt, "page": pno + 1}
                swatch = [r for r in yellow if inside(rect_center(s["bbox"]), (r.x0, r.y0, r.x1, r.y1), 1)]
                if swatch:
                    legend["yellow_swatch"] = True
                sw = [sh for sh in hl_shapes if inside(rect_center(s["bbox"]), tuple(sh["rect"]), 1)]
                if sw:
                    top = max(sw, key=lambda sh: sh["seqno"])
                    legend["swatch_colour"] = colour_hex(top["fill"])
                    legend["swatch_family"] = hue_family(top["fill"])
                mcol = re.search(r"highlighted in (\w+)", low)
                if mcol:
                    legend["named_colour"] = mcol.group(1)
                legends.append(legend)
            elif re.search(r"\bCLOSED\b|\bRESUMES\b|\bSHUTTLE\b|\bBUS\b|\bSINGLE.TRACK|\bNO SERVICE\b|\bDELAY", txt.upper()):
                notes.append({"text": txt, "page": pno + 1})

        if not dtables:
            continue
        # big titles (>= 20pt, horizontal, dark) outside bands
        bigs = [s for s in spans if s["dir"] == (1.0, 0.0) and s["size"] >= 20 and s["text"].strip()
                and s["color"] != 0xFFFFFF and not any(inside(rect_center(s["bbox"]), tuple(t["band"])) for t in dtables)]
        bigs.sort(key=lambda s: (round(s["bbox"][1] / 10), s["bbox"][0]))

        kinds = [(t, classify_token(t)) for t in tokens]
        time_like = [t for t, k in kinds if k in ("time", "arrow", "glyph")]
        used_ids = set()
        for ti, T in enumerate(dtables):
            band = T["band"]
            ctx = "p%d %s" % (pno + 1, T["direction"])
            stations = station_headers(T, spans, warnings)
            names = [s["name"] for s in stations]
            exp = EXPECTED_ORDER[T["direction"]]
            # a header that is the canonical order with whole stations missing (e.g. Franklin Square
            # before its reopening, or a closed station) is parseable; absent stations = not served.
            it_ = iter(exp)
            is_subseq = all(n in it_ for n in names)
            if len(stations) != 14 and is_subseq and len(stations) >= 10 and len(set(names)) == len(names):
                absent = [n for n in exp if n not in names]
                warnings.append("%s: station column(s) absent from header: %s (treated as not served)"
                                % (ctx, absent))
            elif len(stations) != 14:
                errors.append("%s: expected 14 station columns, found %d: %s" % (ctx, len(stations), names))
            if names != exp and not (is_subseq and len(stations) >= 10):
                if sorted(names) == sorted(exp):
                    errors.append("%s: station order differs from expected travel order: %s" % (ctx, names))
                elif len(stations) == 14:
                    errors.append("%s: station set differs from PATCO's 14 stations: %s" % (ctx, names))
            hdr_bottom = max([s["bbox"][3] for s in stations] + [band.y1])
            # table vertical extent: until the next band below that overlaps horizontally
            y_end = page.rect.y1
            for U in dtables:
                if U is T:
                    continue
                if U["band"].y0 > band.y1 + 5 and x_overlap(U["band"].x0, U["band"].x1, band.x0, band.x1) > 50:
                    y_end = min(y_end, U["band"].y0)
            trect = (band.x0, hdr_bottom, band.x1, y_end)
            # table label: big text lines above the band and below the previous table above
            prev_bottom = 0
            for U in dtables:
                if U is not T and U["band"].y1 < band.y0 and x_overlap(U["band"].x0, U["band"].x1, band.x0, band.x1) > 50:
                    prev_bottom = max(prev_bottom, U["band"].y1 + 50)
            label_spans = [s for s in bigs if rect_center(s["bbox"])[1] < band.y0
                           and rect_center(s["bbox"])[1] > prev_bottom - 60]
            # order: visual lines (centre-y within half the font size), then left to right
            lines_ = []
            for s_ in sorted(label_spans, key=lambda s_: rect_center(s_["bbox"])[1]):
                cy = rect_center(s_["bbox"])[1]
                if lines_ and abs(cy - lines_[-1][0]) < 0.5 * s_["size"]:
                    lines_[-1][1].append(s_)
                else:
                    lines_.append([cy, [s_]])
            tlabel = " ".join(" ".join(x["text"].strip() for x in sorted(l[1], key=lambda x: x["bbox"][0]))
                              for l in lines_) or None
            tlabel = re.sub(r"\s+", " ", tlabel).strip() if tlabel else None
            if tlabel and tlabel not in titles:
                titles.append(tlabel)

            cell_toks = [t for t in time_like if id(t) not in used_ids
                         and band.x0 - 3 <= rect_center(t["bbox"])[0] <= band.x1 + 3
                         and hdr_bottom - 1 <= rect_center(t["bbox"])[1] <= y_end]
            for t in cell_toks:
                used_ids.add(id(t))
            times_only = [t for t in cell_toks if classify_token(t) == "time"]
            if not times_only:
                errors.append("%s: no time tokens found under the header" % ctx)
                continue
            size = statistics.median(t["size"] for t in times_only)
            bounds, method, rule_dev = column_boundaries(trect, stations, times_only,
                                                          [v[0] for v in vlines if v[2] > hdr_bottom and v[1] < y_end],
                                                          warnings, ctx)
            # dominant style of time tokens (to detect bold/coloured exceptions)
            styles = {}
            for t in times_only:
                k = (t["font"], t["color"])
                styles[k] = styles.get(k, 0) + 1
            dom_style = max(styles.items(), key=lambda kv: kv[1])[0]

            # rows are defined by time tokens; arrows/glyphs then join the nearest row
            rows = cluster_rows(times_only, size)
            if len(rows) > 1:
                cys = [statistics.mean(rect_center(x["bbox"])[1] for x in r) for r in rows]
                pitch = statistics.median(b - a for a, b in zip(cys, cys[1:]))
                for t in cell_toks:
                    if classify_token(t) == "time":
                        continue
                    cy = rect_center(t["bbox"])[1]
                    j = min(range(len(rows)), key=lambda k: abs(cys[k] - cy))
                    if abs(cys[j] - cy) <= 0.6 * pitch:
                        rows[j].append(t)
                    # else: symbol outside the grid (e.g. legend arrow) -> ignore
            trips = []
            g_rows = []
            styled_count = 0
            prev_start = None
            day_offset = 0
            col_last = [None] * len(stations)
            for ri, row in enumerate(rows):
                cells = [[] for _ in stations]
                for t in row:
                    cx = rect_center(t["bbox"])[0]
                    col = None
                    for i in range(len(stations)):
                        if bounds[i] <= cx < bounds[i + 1]:
                            col = i
                            break
                    if col is None:
                        warnings.append("%s row %d: token %r at x=%.1f outside columns" % (ctx, ri + 1, t["text"], cx))
                        continue
                    cells[col].append(t)
                trip = {"row": ri + 1, "times": {}, "highlighted": False, "skipped": [], "missing": [],
                        "highlighted_stations": [], "markers": {}}
                naive = []
                hl_vec, hl_px = [], []
                g_cells, g_cols = {}, {}   # printed grid: station -> normalized printed token / highlight colour
                for i, st in enumerate(stations):
                    c = cells[i]
                    if len(c) > 1:
                        warnings.append("%s row %d: %d tokens in %s cell: %s" %
                                        (ctx, ri + 1, len(c), st["name"], [x["text"] for x in c]))
                    if not c:
                        trip["missing"].append(st["name"])
                        naive.append(None)
                        g_cells[st["name"]] = None
                        continue
                    g_cells[st["name"]] = "|".join(printed_token(x) for x in c)
                    t = c[0]
                    k = classify_token(t)
                    cen = rect_center(t["bbox"])
                    hcol = cell_highlight(t["bbox"])   # colour-agnostic, clip-aware; the topmost fill gives the colour
                    hv = hcol is not None
                    hl_vec.append(hv)
                    if hv:
                        g_cols[st["name"]] = colour_hex(hcol)
                    if sampler is not None:
                        hl_px.append(sampler.tinted_fraction(t["bbox"]) >= 0.5)
                    if hv:
                        trip["highlighted_stations"].append(st["name"])
                    if k == "arrow":
                        trip["skipped"].append(st["name"])
                        naive.append(None)
                        continue
                    if k == "glyph":
                        warnings.append("%s row %d: unknown glyph %r (font %s) in %s cell" %
                                        (ctx, ri + 1, t["text"], t["font"], st["name"]))
                        naive.append(None)
                        continue
                    m = TIME_RE.match(t["text"])
                    if m.group(4):
                        trip["markers"][st["name"]] = m.group(4)
                    if (t["font"], t["color"]) != dom_style:
                        styled_count += 1
                        trip.setdefault("styled_stations", []).append(st["name"])
                    naive.append(to_minutes(m.group(1), m.group(2), m.group(3)))
                # after-midnight handling inside a trip (monotone in travel order)
                vals = []
                wrap = 0
                last = None
                for v in naive:
                    if v is None:
                        vals.append(None)
                        continue
                    v2 = v + wrap
                    if last is not None and v2 < last - 360:
                        wrap += 1440
                        v2 = v + wrap
                    vals.append(v2)
                    last = v2
                first = next((v for v in vals if v is not None), None)
                # rows continue past midnight at the bottom of a table -> +24h
                if first is not None and prev_start is not None and first + day_offset < prev_start - 720:
                    day_offset += 1440
                vals = [None if v is None else v + day_offset for v in vals]
                first = next((v for v in vals if v is not None), None)
                prev_start = first if first is not None else prev_start
                for i, st in enumerate(stations):
                    trip["times"][st["name"]] = fmt_hhmm(vals[i])
                # checks
                served = [v for v in vals if v is not None]
                if any(b < a for a, b in zip(served, served[1:])):
                    warnings.append("%s row %d: times not increasing along trip: %s" %
                                    (ctx, ri + 1, [fmt_hhmm(v) for v in vals]))
                    anomalies.append({"kind": "nonmonotonic_trip", "page": pno + 1, "direction": T["direction"],
                                      "table": tlabel, "row": ri + 1, "_vals": list(vals),
                                      "_stations": [x["name"] for x in stations]})
                if served:
                    dur = served[-1] - served[0]
                    full = vals[0] is not None and vals[-1] is not None
                    if full and not (18 <= dur <= 45):
                        warnings.append("%s row %d: end-to-end run time %d min looks implausible" % (ctx, ri + 1, dur))
                        anomalies.append({"kind": "implausible_run_time", "page": pno + 1, "direction": T["direction"],
                                          "table": tlabel, "row": ri + 1, "minutes": dur})
                    trip["_first"], trip["_last"] = served[0], served[-1]
                else:
                    warnings.append("%s row %d: row has no times" % (ctx, ri + 1))
                ro = []
                for i, v in enumerate(vals):
                    if v is None:
                        continue
                    if col_last[i] is not None and v <= col_last[i]:
                        warnings.append("%s row %d: %s time %s not after previous row's %s" %
                                        (ctx, ri + 1, stations[i]["name"], fmt_hhmm(v), fmt_hhmm(col_last[i])))
                        ro.append(stations[i]["name"])
                    col_last[i] = v
                if ro:
                    anomalies.append({"kind": "row_order", "page": pno + 1, "direction": T["direction"], "table": tlabel,
                                      "row": ri + 1, "stations": ro})
                if trip["missing"]:
                    warnings.append("%s row %d: empty cells (train may not serve) at %s" %
                                    (ctx, ri + 1, trip["missing"]))
                if trip["markers"]:
                    warnings.append("%s row %d: footnote markers on times %s" % (ctx, ri + 1, trip["markers"]))
                # highlight decision
                n_hl = sum(hl_vec)
                if hl_vec:
                    frac = n_hl / len(hl_vec)
                    trip["highlighted"] = frac >= 0.5
                    if 0 < frac < 1:
                        trip["partial_highlight"] = True
                        warnings.append("%s row %d: partial (cell-level) highlight on %s" %
                                        (ctx, ri + 1, trip["highlighted_stations"]))
                    if hl_px:
                        px_frac = sum(hl_px) / len(hl_px)
                        trip["_px_highlight"] = px_frac >= 0.5
                if not trip["markers"]:
                    del trip["markers"]
                trips.append(trip)
                g_rows.append({"row": ri + 1, "cells": g_cells, "highlight": g_cols,
                               "highlighted": trip["highlighted"]})

            # pixel vs vector disagreement
            dis = [t["row"] for t in trips if "_px_highlight" in t and t["_px_highlight"] != t["highlighted"]]
            if dis:
                warnings.append("%s: vector/pixel highlight disagreement on rows %s" % (ctx, dis[:20]))
            if styled_count:
                warnings.append("%s: %d time cells use a non-dominant font/colour (possible special meaning)" %
                                (ctx, styled_count))
            # station skip summary
            skip_summary = []
            for st in stations:
                rs = [t for t in trips if st["name"] in t["skipped"]]
                if rs:
                    skip_summary.append({"station": st["name"], "trips": len(rs),
                                         "first_trip_start": fmt_hhmm(rs[0].get("_first")),
                                         "last_trip_start": fmt_hhmm(rs[-1].get("_first"))})
            directions.append({
                "direction": T["direction"], "headsign": T["headsign"], "table": tlabel, "page": pno + 1,
                "stations": names, "gtfs_stop_ids": [s["stop_id"] for s in stations],
                "column_method": method, "rule_deviation_pt": None if rule_dev is None else round(rule_dev, 2),
                "trips": trips, "trip_count": len(trips),
                "highlighted_trip_count": sum(1 for t in trips if t["highlighted"]),
                "skip_summary": skip_summary,
            })
            grid_tables.append({"page": pno + 1, "direction": T["direction"], "table": tlabel, "stations": names,
                                "rows": g_rows})
            for gr in g_rows:
                for stn, hx in gr["highlight"].items():
                    cc = colour_cells.setdefault(hx, {"colour": hx, "cells": 0, "rows": set(), "pages": set()})
                    cc["cells"] += 1
                    cc["rows"].add((T["direction"], tlabel, gr["row"]))
                    cc["pages"].add(pno + 1)
        # time tokens on the page that no table claimed
        stray = [t for t in time_like if id(t) not in used_ids and classify_token(t) == "time"]
        unassigned_time_tokens += len(stray)
        if stray:
            warnings.append("page %d: %d time tokens outside any table, e.g. %s" %
                            (pno + 1, len(stray), [t["text"] for t in stray[:5]]))
        yellow_rects_all += [{"page": pno + 1, "rect": [round(v, 1) for v in (r.x0, r.y0, r.x1, r.y1)]} for r in yellow]
        for sh in hl_shapes:
            if id(sh) in hl_used:
                continue
            hx = colour_hex(sh["fill"])
            of = other_fills.setdefault(hx, {"colour": hx, "family": hue_family(sh["fill"]), "shapes": 0,
                                             "pages": set()})
            of["shapes"] += 1
            of["pages"].add(pno + 1)

    # highlight windows (contiguous runs of highlighted trips)
    windows = []
    for D in directions:
        run = []
        for t in D["trips"] + [None]:
            if t is not None and t["highlighted"]:
                run.append(t)
                continue
            if run:
                windows.append({"direction": D["direction"], "table": D["table"],
                                "start": fmt_hhmm(min(x["_first"] for x in run if "_first" in x)),
                                "end": fmt_hhmm(max(x["_last"] for x in run if "_last" in x)),
                                "trips": len(run),
                                "first_trip_departure": fmt_hhmm(run[0].get("_first")),
                                "last_trip_departure": fmt_hhmm(run[-1].get("_first")),
                                "rows": [run[0]["row"], run[-1]["row"]]})
                run = []
    total = sum(D["trip_count"] for D in directions)
    total_hl = sum(D["highlighted_trip_count"] for D in directions)
    has_hl_legend = any("highlight" in l["text"].lower() for l in legends)
    if total and total_hl == total:
        hl_mode = "all"
        warnings.append("every trip in every table is highlighted: highlight gives no time window; "
                        "diff against static GTFS to find real changes")
    elif total_hl:
        hl_mode = "partial"
    else:
        hl_mode = "none"
        if not has_hl_legend:
            warnings.append("no highlight legend and no highlighted trips: treat the whole day as special "
                            "(holiday-style PDF) unless this is the regular timetable")
    if total_hl and not has_hl_legend:
        warnings.append("highlighted trips found but no 'highlighted in yellow' legend text")

    # strip private fields
    for D in directions:
        for t in D["trips"]:
            t.pop("_first", None)
            t.pop("_last", None)
            t.pop("_px_highlight", None)

    # exact duplicate printed rows, and the cell(s) that break a non-monotonic row
    for G, D in zip(grid_tables, directions):
        seen = {}
        for gr in G["rows"]:
            key = tuple(sorted((k, v) for k, v in gr["cells"].items()))
            seen.setdefault(key, []).append(gr["row"])
        for key, rws in sorted(seen.items(), key=lambda kv: kv[1][0]):
            if len(rws) > 1 and any(v for _, v in key):
                anomalies.append({"kind": "duplicate_row", "page": G["page"], "direction": G["direction"],
                                  "table": G["table"], "rows": rws,
                                  "first_cell": next(v for k_, v in [(n, dict(key).get(n)) for n in G["stations"]] if v)})
    for an in anomalies:
        if an["kind"] != "nonmonotonic_trip":
            continue
        D = next(D for G, D in zip(grid_tables, directions) if G["page"] == an["page"] and G["direction"] == an["direction"]
                 and G["table"] == an["table"])
        st_names = an.pop("_stations")
        vals = an.pop("_vals")
        bad_rows = {a["row"] for a in anomalies if a["kind"] == "nonmonotonic_trip" and a["page"] == an["page"]
                    and a["direction"] == an["direction"]}
        offs = {}
        f0 = st_names[0]
        for t in D["trips"]:
            if t["row"] in bad_rows or not t["times"].get(f0):
                continue
            b = _hm_v3(t["times"][f0])
            for stn in st_names:
                if t["times"].get(stn):
                    offs.setdefault(stn, []).append(_hm_v3(t["times"][stn]) - b)
        med = {k: statistics.median(v) for k, v in offs.items()}
        refs = [v - med[stn] for stn, v in zip(st_names, vals) if v is not None and stn in med]
        ref = statistics.median(refs) if refs else None
        devs = []
        for stn, v in zip(st_names, vals):
            if v is None or stn not in med or ref is None:
                continue
            devs.append((abs(v - (ref + med[stn])), stn, v, ref + med[stn]))
        mx = max(d[0] for d in devs) if devs else 0
        an["printed"] = [fmt_hhmm(v) for v in vals]
        an["stations"] = st_names
        an["culprits"] = [{"station": stn, "printed": fmt_hhmm(v), "profile_time": fmt_hhmm(int(round(e))),
                           "deviation_min": int(round(v - e))}
                          for d, stn, v, e in sorted(devs, key=lambda x: st_names.index(x[1])) if d == mx and d >= 3]
    for v in colour_cells.values():
        v["family"] = hue_family(tuple(int(v["colour"][i:i + 2], 16) / 255.0 for i in (1, 3, 5)))
        v["rows"] = len(v["rows"])
        v["pages"] = sorted(v["pages"])
    for v in other_fills.values():
        v["pages"] = sorted(v["pages"])

    title = titles[0] if titles else None
    effective = None
    for page in doc:
        m = re.search(r"EFFECTIVE\s+(\d{1,2})/(\d{1,2})/(\d{4})", page.get_text("text").upper())
        if m:
            effective = "%s-%02d-%02d" % (m.group(3), int(m.group(1)), int(m.group(2)))
            break
    if effective and len(set(titles)) > 1:
        service_date = None  # a full timetable book (several day types), not a one-day special
    else:
        service_date = parse_title_date(title or "", path, today, warnings) if directions else None
    if not directions:
        errors.append("no WESTBOUND/EASTBOUND tables found (layout change or image-only PDF?)")
        if not any(page.get_text("text").strip() for page in doc):
            errors.append("PDF has no text layer (scanned/image-only) - needs OCR/vision fallback")
    # legends vs colour-agnostic highlight colours (colour word or legend swatch fill)
    fam_of = {}
    for hx in colour_cells:
        fam_of[hx] = hue_family(tuple(int(hx[i:i + 2], 16) / 255.0 for i in (1, 3, 5)))
    used_fams = sorted(set(fam_of.values()))
    any_hl_cell = any(t["highlighted"] or t.get("partial_highlight") for D in directions for t in D["trips"])
    legend_fams = set()
    for lg in legends:
        fams = set()
        if lg.get("named_colour"):
            fams.add(COLOUR_WORDS.get(lg["named_colour"], lg["named_colour"]))
        if lg.get("swatch_family"):
            fams.add(lg["swatch_family"])
        if "highlighted" not in lg["text"].lower():
            continue
        legend_fams |= fams
        hit = sorted(fams & set(used_fams))
        lg["matched_highlight_families"] = hit
        if directions and not any_hl_cell:
            if px_used:
                warnings.append("highlight legend text present but no cell is highlighted (colour-agnostic vector "
                                "and pixel checks agree): %r" % lg["text"])
            else:
                warnings.append("highlight legend present but no highlighted trip detected")
        elif directions and not hit:
            warnings.append("highlight legend colour %s matches no highlighted cell (highlight colours found: %s): %r"
                            % (sorted(fams), used_fams, lg["text"]))
        elif lg.get("named_colour") and COLOUR_WORDS.get(lg["named_colour"]) not in used_fams:
            warnings.append("highlight legend names %r but its swatch and the highlighted cells are %s: %r"
                            % (lg["named_colour"], hit, lg["text"]))
    for hx in sorted(colour_cells):
        if fam_of[hx] not in legend_fams:
            warnings.append("highlight colour %s (%s) on %d cells has no legend naming that colour"
                            % (hx, fam_of[hx], colour_cells[hx]["cells"]))
    dirs_found = sorted(set(D["direction"] for D in directions))
    if directions and dirs_found != ["eastbound", "westbound"]:
        errors.append("only found directions %s" % dirs_found)
    for D in directions:
        if D["trip_count"] < 20:
            warnings.append("%s %s: only %d trips (unusually few)" % (D["table"], D["direction"], D["trip_count"]))

    serious = [w for w in warnings if re.search(SERIOUS_RE, w)]
    parse_ok = not errors and not serious
    review = [w for w in warnings if re.search(REVIEW_RE, w)]
    # high  : safe to publish TripUpdates automatically
    # review: tables parsed but something unusual (cell highlight, empty cell, markers) -> alert-only or human check
    # fail  : do not trust trip data; alert-only fallback
    confidence = "fail" if not parse_ok else ("review" if review else "high")
    return {
        "source_file": os.path.basename(path),
        "service_date": service_date,
        "title": title,
        "tables": titles,
        "effective_date": effective,
        "parse_ok": parse_ok,
        "confidence": confidence,
        "errors": errors,
        "warnings": warnings,
        "legends": legends,
        "notes": notes,
        "highlight_summary": {"mode": hl_mode, "highlighted_trips": total_hl, "total_trips": total,
                              "yellow_fill_rects": yellow_rects_all,
                              "detector": "v3 colour-agnostic (non-chrome visible fills; pixel check %s)"
                                          % ("tinted-background" if px_used else "off"),
                              "colours": [colour_cells[k] for k in sorted(colour_cells)],
                              "other_colour_fills": [other_fills[k] for k in sorted(other_fills)]},
        "highlight_windows": windows,
        "directions": directions,
        "anomalies": anomalies,
        "_grid": {"method": "pymupdf (patco_pdf_parse_v3)", "tables": grid_tables},
    }


# warning classes -> confidence (module level so that patco_pdf_agree_v3.py applies the very same rules)
SERIOUS_RE = (r"not increasing|outside columns|tokens in|unknown glyph|"
              r"implausible|not after previous|falling back|label midpoints|"
              r"time tokens outside|disagreement|outside its column|"
              r"does not separate")
REVIEW_RE = (r"partial \(cell-level\)|empty cells|footnote markers|"
             r"non-dominant font|unusually few|annotation used|"
             r"title date .* != filename|does not match|"
             r"absent from header|non-yellow highlight|legend present but no highlighted|"
             r"matches no highlighted cell")


def _hm_v3(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf")
    ap.add_argument("--out")
    ap.add_argument("--today")
    ap.add_argument("--no-pixel-check", action="store_true")
    ap.add_argument("--grid-out")
    a = ap.parse_args()
    today = dt.date.fromisoformat(a.today) if a.today else None
    res = parse_pdf(a.pdf, today=today, pixel_check=not a.no_pixel_check)
    grid = res.pop("_grid")
    if a.grid_out:
        with open(a.grid_out, "w") as f:
            json.dump(grid, f, indent=1, sort_keys=True)
    js = json.dumps(res, indent=1)
    if a.out:
        with open(a.out, "w") as f:
            f.write(js)
    else:
        sys.stdout.write(js + "\n")
    print("%s: confidence=%s parse_ok=%s date=%s title=%r trips=%s hl=%s windows=%s errors=%d warnings=%d" % (
        res["source_file"], res["confidence"], res["parse_ok"], res["service_date"], res["title"],
        [(d["table"], d["direction"], d["trip_count"]) for d in res["directions"]],
        res["highlight_summary"]["mode"],
        [(w["direction"], w["start"], w["end"], w["trips"]) for w in res["highlight_windows"]],
        len(res["errors"]), len(res["warnings"])), file=sys.stderr)


if __name__ == "__main__":
    main()

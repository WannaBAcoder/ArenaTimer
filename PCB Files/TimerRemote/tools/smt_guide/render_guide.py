r"""Render a colour-coded, page-per-part-family SMT assembly guide PDF.

Two steps, because pcbnew only lives in KiCad's python and reportlab only in
the system one.  From PCB Files/TimerRemote:

  & "C:\Program Files\KiCad\10.0\bin\python.exe" tools\smt_guide\extract_board.py TimerRemote.kicad_pcb board.json
  python tools\smt_guide\render_guide.py board.json production\TimerRemote_SMT_Assembly_Guide.pdf

Needs: pip install reportlab
"""
import json, os, re, sys, datetime
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import letter
from reportlab.lib.colors import Color, HexColor

MM = 72.0 / 25.4
PAGE_W, PAGE_H = letter                      # portrait 612 x 792 pt
PW, PH = PAGE_W / MM, PAGE_H / MM            # 215.9 x 279.4 mm

# ---------- layout (mm) ----------
MARGIN = 9.0
HEADER_H = 14.0
FOOTER_H = 7.0
BOARD_X0, BOARD_X1 = MARGIN, 158.0
BOARD_Y0, BOARD_Y1 = MARGIN + 4.0, PH - HEADER_H - 3.0
LEG_X0, LEG_X1 = 162.0, PW - MARGIN
LEG_Y1 = BOARD_Y1

# ---------- styling ----------
INK = HexColor("#1A1A1A")
SOFT = HexColor("#6B6B6B")
PCB_FILL = HexColor("#F7F5EF")
PCB_EDGE = HexColor("#3A3A3A")
PAD_GREY = HexColor("#C9C9C9")
CY_GREY = HexColor("#D9D9D9")
SILK_GREY = HexColor("#E2DED2")
DNP_GREY = HexColor("#9A9A9A")
DNP_RED = HexColor("#B22222")
RULE = HexColor("#C9C4B8")
BAND = HexColor("#F0EDE4")

PALETTE = ["#0072B2", "#D55E00", "#009E73", "#CC79A7", "#56B4E9",
           "#E69F00", "#7F3FBF", "#B22222", "#117733", "#882255",
           "#1F6F8B", "#A0522D"]

CAT_COLOR = {
    "res": "#0072B2", "cap": "#D55E00", "ic": "#009E73", "semi": "#CC79A7",
    "rf": "#7F3FBF", "sw": "#E69F00", "conn": "#B22222", "misc": "#117733",
    "mech": "#8C8C8C",
}


def darker(hexstr, f=0.62):
    c = HexColor(hexstr)
    return Color(c.red * f, c.green * f, c.blue * f)


# ---------- part classification ----------
def prefix(ref):
    return re.match(r"^[A-Za-z]+", ref).group(0)


def category(p):
    pre = prefix(p["ref"])
    if pre in ("X", "RA", "RB"):
        return "rf"
    return {"R": "res", "C": "cap", "U": "ic", "D": "semi", "Q": "semi",
            "SW": "sw", "J": "conn", "H": "mech", "TP": "mech"}.get(pre, "misc")


def pkg(p):
    f = p["fpid"].split(":")[-1]
    f = re.sub(r"_1005Metric$", "", f)
    f = re.sub(r"_1608Metric$", "", f)
    f = re.sub(r"^[RCL]_", "", f)
    f = re.sub(r"^LED_", "", f)
    f = re.sub(r"^D_", "", f)
    return f


def refkey(r):
    m = re.match(r"^([A-Za-z]+)(\d*)", r)
    return (m.group(1), int(m.group(2) or 0))


GENERIC_TOK = re.compile(
    r"^(SW|Push|1P1T|NO|NC|Receptacle|Connector|Pin|Header|SMD|SMT|Horizontal|"
    r"Vertical|TopMnt|Metric|.*Metric|\d+x[\dx.-]*|P[\d.]+mm.*|\d+P|\d+MP|"
    r"D[\d.]+mm|L[\d.]+|WT)$", re.I)

NOUN = {"R": "Resistor", "C": "Capacitor", "U": "IC", "D": "Diode / LED",
        "Q": "Transistor", "SW": "Tactile switch", "J": "Connector",
        "X": "RF part", "RA": "RF part", "RB": "RF part"}

LEDCOL = {"red": "#C1272D", "green": "#117733", "blue": "#0072B2",
          "yellow": "#E6A700", "amber": "#E69F00", "orange": "#D55E00",
          "white": "#808080"}


def pkg_hint(s):
    toks = [t for t in re.split(r"[_\s]+", s) if t]
    keep = [t for t in toks if not GENERIC_TOK.match(t)]
    return " ".join(keep[:3]) if keep else s


def is_placeholder(val, pk):
    v = (val or "").strip()
    return v in ("", "~") or v.lower() in pk.lower()


def fit(c, txt, font, size, width_mm):
    if c.stringWidth(txt, font, size) / MM <= width_mm:
        return txt
    while txt and c.stringWidth(txt + "...", font, size) / MM > width_mm:
        txt = txt[:-1]
    return txt + "..."


# ---------- geometry transform ----------
class View:
    def __init__(self, bbox, x0, x1, y0, y1):
        bx, by, bw, bh = bbox
        self.s = min((x1 - x0) / bw, (y1 - y0) / bh)
        self.bx, self.by, self.bw, self.bh = bx, by, bw, bh
        dw, dh = bw * self.s, bh * self.s
        self.ox = x0 + ((x1 - x0) - dw) / 2.0
        self.oy_top = y0 + ((y1 - y0) - dh) / 2.0 + dh

    def t(self, x, y):
        return ((self.ox + (x - self.bx) * self.s) * MM,
                (self.oy_top - (y - self.by) * self.s) * MM)

    def ts(self, mm_len):
        return mm_len * self.s * MM


# ---------- drawing primitives ----------
def poly_path(c, v, pts, close=True):
    p = c.beginPath()
    p.moveTo(*v.t(*pts[0]))
    for px, py in pts[1:]:
        p.lineTo(*v.t(px, py))
    if close:
        p.close()
    return p


def draw_polys(c, v, polys, fill=None, stroke=None, lw_mm=0.12, alpha=1.0):
    for pts in polys:
        if len(pts) < 2:
            continue
        p = poly_path(c, v, pts)
        c.saveState()
        if fill is not None:
            c.setFillColor(fill)
            c.setFillAlpha(alpha)
        if stroke is not None:
            c.setStrokeColor(stroke)
            c.setStrokeAlpha(1.0)
            c.setLineWidth(max(0.25, lw_mm * MM))
        c.drawPath(p, stroke=1 if stroke is not None else 0,
                   fill=1 if fill is not None else 0)
        c.restoreState()


def halo_text(c, x, y, txt, size=4.0, color=INK, bold=True, anchor="center",
              halo=HexColor("#FFFFFF"), halo_w=1.1):
    font = "Helvetica-Bold" if bold else "Helvetica"
    c.saveState()
    w = c.stringWidth(txt, font, size)
    tx = x - w / 2.0 if anchor == "center" else (x - w if anchor == "right" else x)
    c.setStrokeColor(halo)
    c.setLineWidth(halo_w)
    t = c.beginText(tx, y)
    t.setFont(font, size)
    t.setTextRenderMode(1)
    t.textOut(txt)
    t.setTextRenderMode(0)      # Tr survives ET, so clear it here
    c.drawText(t)
    c.setFillColor(color)
    t2 = c.beginText(tx, y)
    t2.setFont(font, size)
    t2.textOut(txt)
    c.drawText(t2)
    c.restoreState()


def hatch_clip(c, v, polys, color, spacing_mm=0.6, lw=0.3):
    for pts in polys:
        if len(pts) < 3:
            continue
        c.saveState()
        c.clipPath(poly_path(c, v, pts), stroke=0, fill=0)
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        c.setStrokeColor(color)
        c.setLineWidth(lw)
        n = int(((x1 - x0) + (y1 - y0)) / spacing_mm) + 2
        for i in range(n):
            sx = x0 + i * spacing_mm
            a = v.t(sx, y0)
            b = v.t(sx - (y1 - y0), y1)
            c.line(a[0], a[1], b[0], b[1])
        c.restoreState()


# ---------- board context ----------
def draw_board_base(c, v, data, skip_refs, show_silk=True):
    b = data["board"]
    for o in b["outlines"]:
        p = poly_path(c, v, o["outline"])
        c.saveState()
        c.setFillColor(PCB_FILL)
        c.setStrokeColor(PCB_EDGE)
        c.setLineWidth(0.9)
        c.drawPath(p, stroke=1, fill=1)
        c.restoreState()
        for h in o["holes"]:
            draw_polys(c, v, [h], fill=HexColor("#FFFFFF"), stroke=PCB_EDGE, lw_mm=0.2)

    if show_silk:
        c.saveState()
        c.setStrokeColor(SILK_GREY)
        for it in b["silk"]:
            c.setLineWidth(max(0.3, it.get("w", 0.12) * v.s * MM))
            if it["t"] == "line":
                a = v.t(*it["p"][0]); bb = v.t(*it["p"][1])
                c.line(a[0], a[1], bb[0], bb[1])
            elif it["t"] == "circle":
                cx, cy = v.t(*it["c"])
                c.circle(cx, cy, v.ts(it["r"]), stroke=1, fill=0)
            elif it["t"] == "poly":
                c.drawPath(poly_path(c, v, it["p"], close=it.get("closed", False)),
                           stroke=1, fill=0)
        c.restoreState()

    for p in data["parts"]:
        if p["ref"] in skip_refs:
            continue
        draw_polys(c, v, p["courtyard"], fill=None, stroke=CY_GREY, lw_mm=0.10)
        for pad in p["pads"]:
            draw_polys(c, v, pad["poly"], fill=PAD_GREY, stroke=None)
            if pad["drill"][0] > 0:
                cx, cy = v.t(*pad["pos"])
                c.saveState(); c.setFillColor(HexColor("#FFFFFF"))
                c.setStrokeColor(HexColor("#AFAFAF")); c.setLineWidth(0.3)
                c.circle(cx, cy, v.ts(pad["drill"][0] / 2.0), stroke=1, fill=1)
                c.restoreState()


def pad1(p):
    for pad in p["pads"]:
        if str(pad["name"]).strip() in ("1", "A", "A1", "K"):
            return pad
    return None


def draw_highlight(c, v, p, hexcol, mark_pin1=False):
    col = HexColor(hexcol)
    draw_polys(c, v, p["courtyard"], fill=col, stroke=None, alpha=0.18)
    draw_polys(c, v, p["courtyard"], fill=None, stroke=col, lw_mm=0.30)
    for pad in p["pads"]:
        draw_polys(c, v, pad["poly"], fill=col, stroke=None, alpha=0.78)
        if pad["drill"][0] > 0:
            cx, cy = v.t(*pad["pos"])
            c.saveState(); c.setFillColor(HexColor("#FFFFFF"))
            c.setStrokeColor(col); c.setLineWidth(0.4)
            c.circle(cx, cy, v.ts(pad["drill"][0] / 2.0), stroke=1, fill=1)
            c.restoreState()
    if mark_pin1:
        pd = pad1(p)
        if pd:
            cx, cy = v.t(*pd["pos"])
            c.saveState()
            c.setFillColor(darker(hexcol, 0.3))
            c.circle(cx, cy, 1.7, stroke=0, fill=1)
            c.restoreState()


def draw_dnp(c, v, p, ring=None):
    draw_polys(c, v, p["courtyard"], fill=HexColor("#FFFFFF"), stroke=None, alpha=0.88)
    hatch_clip(c, v, p["courtyard"], DNP_GREY, spacing_mm=0.55, lw=0.3)
    draw_polys(c, v, p["courtyard"], fill=None, stroke=ring or DNP_GREY,
               lw_mm=0.35 if ring else 0.25)


# ---------- label placement ----------
class Labeller:
    def __init__(self):
        self.taken = []

    def block(self, v, parts, pad_mm=0.15):
        """Treat these footprints as no-go areas for labels."""
        for p in parts:
            bx, by, bw, bh = p["bbox"]
            a = v.t(bx - pad_mm, by - pad_mm)
            b = v.t(bx + bw + pad_mm, by + bh + pad_mm)
            self.taken.append((min(a[0], b[0]), min(a[1], b[1]),
                               max(a[0], b[0]), max(a[1], b[1])))

    @staticmethod
    def _hit(a, b):
        return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])

    def place(self, c, v, p, txt, size=4.2, color=INK, avoid=True):
        bx, by, bw, bh = p["bbox"]
        cx, cy = bx + bw / 2.0, by + bh / 2.0
        w = c.stringWidth(txt, "Helvetica-Bold", size) + 1.4
        h = size + 0.8
        gap = 0.8
        wmm = w / (v.s * MM)
        cands = []
        for dx, dy in ((0, -(bh / 2.0 + gap)), (0, bh / 2.0 + gap),
                       (bw / 2.0 + gap + wmm / 2, 0), (-(bw / 2.0 + gap + wmm / 2), 0),
                       (0, -(bh / 2.0 + gap + 1.8)), (0, bh / 2.0 + gap + 1.8),
                       (bw / 2.0 + gap + wmm / 2, -1.6), (-(bw / 2.0 + gap + wmm / 2), -1.6),
                       (0, 0)):
            cands.append(v.t(cx + dx, cy + dy))
        for px, py in cands:
            box = (px - w / 2, py - h / 2, px + w / 2, py + h / 2)
            if not avoid or not any(self._hit(box, t) for t in self.taken):
                self.taken.append(box)
                halo_text(c, px, py - size * 0.36, txt, size=size, color=color)
                return
        px, py = cands[0]
        self.taken.append((px - w / 2, py - h / 2, px + w / 2, py + h / 2))
        halo_text(c, px, py - size * 0.36, txt, size=size, color=color)


# ---------- chrome ----------
def header(c, title, subtitle, page_no, total, board_name):
    c.saveState()
    c.setFillColor(BAND)
    c.rect(0, (PH - HEADER_H) * MM, PAGE_W, HEADER_H * MM, stroke=0, fill=1)
    c.setStrokeColor(RULE); c.setLineWidth(0.7)
    c.line(0, (PH - HEADER_H) * MM, PAGE_W, (PH - HEADER_H) * MM)
    c.setFillColor(INK)
    c.setFont("Helvetica-Bold", 14)
    c.drawString(MARGIN * MM, (PH - 8.8) * MM, title)
    c.setFont("Helvetica", 7.6)
    c.setFillColor(SOFT)
    c.drawString(MARGIN * MM, (PH - 12.2) * MM, subtitle)
    c.setFont("Helvetica-Bold", 9)
    c.setFillColor(INK)
    c.drawRightString((PW - MARGIN) * MM, (PH - 8.8) * MM, "%d / %d" % (page_no, total))
    c.setFont("Helvetica", 7)
    c.setFillColor(SOFT)
    c.drawRightString((PW - MARGIN) * MM, (PH - 12.2) * MM, board_name + "  -  TOP VIEW")
    c.restoreState()


def footer(c, left, right=""):
    c.saveState()
    c.setFont("Helvetica", 6.4)
    c.setFillColor(SOFT)
    c.drawString(MARGIN * MM, 4.6 * MM, left)
    if right:
        c.drawRightString((PW - MARGIN) * MM, 4.6 * MM, right)
    c.restoreState()


def wrap(c, txt, font, size, width_mm):
    out, line = [], ""
    for tok in txt.split():
        while c.stringWidth(tok, font, size) / MM > width_mm:   # token too long alone
            cut = len(tok)
            while cut > 1 and c.stringWidth(tok[:cut], font, size) / MM > width_mm:
                cut -= 1
            if line:
                out.append(line); line = ""
            out.append(tok[:cut])
            tok = tok[cut:]
        trial = (line + " " + tok) if line else tok
        if c.stringWidth(trial, font, size) / MM > width_mm and line:
            out.append(line); line = tok
        else:
            line = trial
    if line:
        out.append(line)
    return out


def legend_panel(c, title, rows, note_lines=(), y_top=None):
    """rows: dict(color, label, sub, qty, refs, desc)"""
    y = y_top if y_top else LEG_Y1
    W = LEG_X1 - LEG_X0
    c.saveState()
    c.setFont("Helvetica-Bold", 9.5)
    c.setFillColor(INK)
    c.drawString(LEG_X0 * MM, y * MM, title)
    y -= 2.2
    c.setStrokeColor(INK); c.setLineWidth(0.8)
    c.line(LEG_X0 * MM, y * MM, LEG_X1 * MM, y * MM)
    y -= 5.4
    for r in rows:
        sw = 4.4
        c.saveState()
        if r["color"] is None:
            c.setFillColor(HexColor("#FFFFFF")); c.setStrokeColor(DNP_GREY)
            c.setLineWidth(0.7)
            c.rect(LEG_X0 * MM, (y - 0.7) * MM, sw * MM, sw * MM, stroke=1, fill=1)
            c.setLineWidth(0.5)
            c.line(LEG_X0 * MM, (y - 0.7) * MM, (LEG_X0 + sw) * MM, (y - 0.7 + sw) * MM)
            c.line(LEG_X0 * MM, (y - 0.7 + sw) * MM, (LEG_X0 + sw) * MM, (y - 0.7) * MM)
        else:
            col = HexColor(r["color"])
            c.setFillColor(col); c.setFillAlpha(0.20)
            c.setStrokeColor(col); c.setLineWidth(1.1)
            c.rect(LEG_X0 * MM, (y - 0.7) * MM, sw * MM, sw * MM, stroke=1, fill=1)
            c.setFillAlpha(1.0); c.setFillColor(col)
            c.rect((LEG_X0 + 1.05) * MM, (y + 0.35) * MM, (sw - 2.1) * MM, (sw - 2.1) * MM,
                   stroke=0, fill=1)
        c.restoreState()

        tx = LEG_X0 + sw + 2.2
        qty = r.get("qty") or ""
        qw = c.stringWidth(qty, "Helvetica-Bold", 8.5) / MM
        c.setFillColor(INK if r["color"] else DNP_GREY)
        lbl = r["label"]
        avail = LEG_X1 - tx - qw - 2
        fs = 9.0
        for cand in (9.0, 8.4, 7.8, 7.2):
            fs = cand
            if c.stringWidth(lbl, "Helvetica-Bold", cand) / MM <= avail:
                break
        c.setFont("Helvetica-Bold", fs)
        c.drawString(tx * MM, y * MM, fit(c, lbl, "Helvetica-Bold", fs, avail))
        if qty:
            c.setFont("Helvetica-Bold", 8.5)
            c.drawRightString(LEG_X1 * MM, y * MM, qty)
        y -= 3.5
        if r.get("sub"):
            c.setFont("Helvetica", 7.2)
            c.setFillColor(SOFT)
            for ln in wrap(c, r["sub"], "Helvetica", 7.2, LEG_X1 - tx):
                c.drawString(tx * MM, y * MM, ln)
                y -= 3.1
        if r.get("pkgline"):
            c.setFont("Helvetica", 6.6)
            c.setFillColor(HexColor("#949494"))
            for ln in wrap(c, r["pkgline"].replace("_", " "), "Helvetica", 6.6,
                           LEG_X1 - tx):
                c.drawString(tx * MM, y * MM, ln)
                y -= 2.9
        y -= 0.6
        c.setFont("Helvetica", 8)
        c.setFillColor(HexColor("#2E2E2E") if r["color"] else DNP_GREY)
        line = ""
        for tok in r["refs"]:
            trial = (line + "   " + tok) if line else tok
            if c.stringWidth(trial, "Helvetica", 8) / MM > (LEG_X1 - tx) and line:
                c.drawString(tx * MM, y * MM, line); y -= 3.5
                line = tok
            else:
                line = trial
        if line:
            c.drawString(tx * MM, y * MM, line); y -= 3.5
        y -= 2.4
    if note_lines:
        y -= 1.2
        c.setStrokeColor(RULE); c.setLineWidth(0.5)
        c.line(LEG_X0 * MM, (y + 2.6) * MM, LEG_X1 * MM, (y + 2.6) * MM)
        y -= 1.4
        c.setFont("Helvetica", 7.0)
        c.setFillColor(SOFT)
        for raw in note_lines:
            for ln in wrap(c, raw, "Helvetica", 7.0, W):
                c.drawString(LEG_X0 * MM, y * MM, ln)
                y -= 3.2
    c.restoreState()
    return y


# ---------- main ----------
def main(jpath, outpath):
    data = json.load(open(jpath, encoding="utf-8"))
    parts = data["parts"]
    for p in parts:
        p["cat"] = category(p)
        p["pkg"] = pkg(p)
        p["lcsc"] = (p["props"].get("LCSC") or "").strip()
        p["desc"] = (p["props"].get("Description") or "").strip()

    bbox = data["board"]["bbox"]
    board_name = os.path.splitext(os.path.basename(data["board"]["file"]))[0]
    today = datetime.date.today().isoformat()

    dnp_all = sorted([p for p in parts if p["dnp"]], key=lambda p: refkey(p["ref"]))
    placeable = [p for p in parts if p["cat"] != "mech" and not p["dnp"]]

    CATS = [
        ("res", "Resistors", "every resistor, grouped by value"),
        ("cap", "Capacitors", "every capacitor, grouped by value"),
        ("ic", "ICs & Modules", "active silicon and the LoRa module"),
        ("semi", "Diodes, LEDs & Transistors", "polarised parts - watch orientation"),
        ("rf", "RF Matching & Jumpers", "X / RA / RB positions"),
        ("sw", "Switches & Buttons", "tactile switches"),
        ("conn", "Connectors", "USB-C, battery and programming headers"),
        ("misc", "Other Parts", "everything not covered on another page"),
    ]

    def groups_for(cat):
        """One group per purchased part (LCSC number), falling back to value."""
        buckets = {}
        for p in placeable:
            if p["cat"] != cat:
                continue
            key = ("L", p["lcsc"], p["pkg"]) if p["lcsc"] else ("V", p["value"], p["pkg"])
            buckets.setdefault(key, []).append(p)
        out = []
        for key, lst in buckets.items():
            lst.sort(key=lambda q: refkey(q["ref"]))
            pk = key[2]
            vals = sorted(set(q["value"] for q in lst))
            mixed = len(vals) > 1
            if mixed or is_placeholder(vals[0], pk):
                label = pkg_hint(pk)
                noun = NOUN.get(prefix(lst[0]["ref"]), "")
            else:
                label = vals[0]
                noun = ""
            refs = []
            for q in lst:
                if mixed and not is_placeholder(q["value"], pk):
                    refs.append("%s (%s)" % (q["ref"], q["value"]))
                else:
                    refs.append(q["ref"])
            out.append({"key": key, "parts": lst, "label": label, "noun": noun,
                        "pkg": pk, "lcsc": lst[0]["lcsc"], "refs": refs,
                        "sort": (-len(lst), label.lower())})
        return sorted(out, key=lambda g: g["sort"])

    def group_colors(gs):
        """Give LED groups their own colour; palette for the rest."""
        cols = [None] * len(gs)
        used = set()
        for i, g in enumerate(gs):
            vals = " ".join(q["value"] for q in g["parts"])
            m = re.search(r"\b(red|green|blue|yellow|amber|orange|white)\b", vals, re.I)
            if m and "led" in vals.lower():
                col = LEDCOL[m.group(1).lower()]
                if col not in used:
                    cols[i] = col
                    used.add(col)
        pal = [p for p in PALETTE if p not in used]
        k = 0
        for i in range(len(gs)):
            if cols[i] is None:
                cols[i] = pal[k % len(pal)]
                k += 1
        return cols

    pages = [("cover", None), ("overview", None)]
    for cat, title, sub in CATS:
        if groups_for(cat):
            pages.append(("cat", (cat, title, sub)))
    if dnp_all:
        pages.append(("dnp", None))
    pages.append(("bom", None))
    total = len(pages)

    catpage = {}
    for i, (kind, payload) in enumerate(pages, start=1):
        if kind == "cat":
            catpage[payload[0]] = i
        elif kind == "dnp":
            catpage["dnp"] = i

    c = canvas.Canvas(outpath, pagesize=(PAGE_W, PAGE_H))
    c.setTitle("%s - SMT Assembly Guide" % board_name)
    c.setSubject("Colour-coded placement guide generated from %s"
                 % os.path.basename(data["board"]["file"]))

    foot = "%s  -  generated %s  -  all parts on the TOP (F.Cu) side" % (
        os.path.basename(data["board"]["file"]), today)

    for pageno, (kind, payload) in enumerate(pages, start=1):

        # ---------------- cover ----------------
        if kind == "cover":
            header(c, "%s - SMT Assembly Guide" % board_name,
                   "colour-coded placement guide, one part family per page",
                   pageno, total, board_name)
            v = View(bbox, 116.0, PW - MARGIN, BOARD_Y0, BOARD_Y0 + 152)
            draw_board_base(c, v, data, set(), show_silk=True)
            for p in parts:
                if p["cat"] == "mech" or p["dnp"]:
                    continue
                draw_polys(c, v, p["courtyard"],
                           fill=HexColor(CAT_COLOR.get(p["cat"], "#888888")),
                           stroke=None, alpha=0.6)
            for p in dnp_all:
                draw_dnp(c, v, p)

            x = MARGIN
            y = BOARD_Y1 - 4
            c.setFont("Helvetica-Bold", 11); c.setFillColor(INK)
            c.drawString(x * MM, y * MM, "How to use this guide")
            y -= 6
            c.setFont("Helvetica", 8.4); c.setFillColor(HexColor("#333333"))
            for ln in [
                "One page per part family. Each page shows the whole board",
                "from the top with only that family highlighted in colour;",
                "everything else stays grey for context.",
                "",
                "The colour key lists, for each colour, the value, package,",
                "LCSC number, quantity and the exact designators that take it.",
                "Work one colour at a time: open that reel or bag, place every",
                "designator listed beside it, then move to the next row.",
                "",
                "Every highlighted part is also labelled with its designator",
                "on the board view, so you can go either direction.",
            ]:
                c.drawString(x * MM, y * MM, ln); y -= 4.0

            y -= 4
            c.setFont("Helvetica-Bold", 11); c.setFillColor(INK)
            c.drawString(x * MM, y * MM, "This board")
            y -= 5.6
            c.setFont("Helvetica", 8.4); c.setFillColor(HexColor("#333333"))
            n_mech = len([p for p in parts if p["cat"] == "mech"])
            for k, val in [
                ("Outline", "%.1f x %.1f mm" % (bbox[2], bbox[3])),
                ("To populate", "%d placements" % len(placeable)),
                ("Do not populate", "%d placements" % len(dnp_all)),
                ("Sides", "top side only - nothing on the bottom"),
                ("Not placed", "%d mounting holes / test pads" % n_mech),
            ]:
                c.setFont("Helvetica", 8.4); c.setFillColor(SOFT)
                c.drawString(x * MM, y * MM, k)
                c.setFillColor(HexColor("#222222"))
                c.drawString((x + 27) * MM, y * MM, val)
                y -= 4.2

            y -= 4
            c.setFont("Helvetica-Bold", 11); c.setFillColor(INK)
            c.drawString(x * MM, y * MM, "Pages")
            y -= 5.8
            for i, (k, pl) in enumerate(pages, start=1):
                if k == "cover":
                    continue
                col = None
                if k == "overview":
                    lbl, cnt = "Board map - every designator labelled", ""
                elif k == "cat":
                    cat, title, sub = pl
                    gs = groups_for(cat)
                    lbl = title
                    cnt = "%d parts / %d distinct" % (
                        sum(len(g["parts"]) for g in gs), len(gs))
                    col = CAT_COLOR.get(cat)
                elif k == "dnp":
                    lbl, cnt = "Do not populate", "%d positions" % len(dnp_all)
                else:
                    lbl, cnt = "Full parts list", ""
                if col:
                    c.saveState()
                    cc = HexColor(col)
                    c.setFillColor(cc); c.setFillAlpha(0.25)
                    c.setStrokeColor(cc); c.setLineWidth(0.9)
                    c.rect(x * MM, (y - 0.6) * MM, 3.3 * MM, 3.3 * MM, stroke=1, fill=1)
                    c.restoreState()
                elif k == "dnp":
                    c.saveState()
                    c.setStrokeColor(DNP_GREY); c.setLineWidth(0.6)
                    c.rect(x * MM, (y - 0.6) * MM, 3.3 * MM, 3.3 * MM, stroke=1, fill=0)
                    c.line(x * MM, (y - 0.6) * MM, (x + 3.3) * MM, (y + 2.7) * MM)
                    c.line(x * MM, (y + 2.7) * MM, (x + 3.3) * MM, (y - 0.6) * MM)
                    c.restoreState()
                c.setFont("Helvetica-Bold", 8.4); c.setFillColor(INK)
                c.drawString((x + 5.0) * MM, y * MM, "%d." % i)
                c.setFont("Helvetica", 8.4)
                c.drawString((x + 10.0) * MM, y * MM, lbl)
                c.setFont("Helvetica", 7.4); c.setFillColor(SOFT)
                c.drawRightString(111.0 * MM, y * MM, cnt)
                y -= 4.4

            footer(c, foot, "page 1 of %d" % total)
            c.showPage()
            continue

        # ---------------- overview ----------------
        if kind == "overview":
            header(c, "Board Map", "every designator, coloured by part family",
                   pageno, total, board_name)
            v = View(bbox, BOARD_X0, BOARD_X1, BOARD_Y0, BOARD_Y1)
            draw_board_base(c, v, data, set(p["ref"] for p in parts), show_silk=True)
            for p in parts:
                if p["dnp"]:
                    draw_dnp(c, v, p)
                else:
                    draw_highlight(c, v, p, CAT_COLOR.get(p["cat"], "#888888"))
            lab = Labeller()
            lab.block(v, [p for p in parts if p["bbox"][2] * p["bbox"][3] > 8.0])
            for p in sorted(parts, key=lambda q: q["bbox"][2] * q["bbox"][3], reverse=True):
                if prefix(p["ref"]) == "H":
                    continue
                col = DNP_GREY if p["dnp"] else darker(CAT_COLOR.get(p["cat"], "#888888"), 0.55)
                lab.place(c, v, p, p["ref"], size=4.0, color=col)

            rows = []
            for cat, title, sub in CATS:
                if not groups_for(cat):
                    continue
                refs = sorted([p["ref"] for p in placeable if p["cat"] == cat], key=refkey)
                rows.append({"color": CAT_COLOR[cat], "label": title,
                             "sub": "page %d" % catpage[cat],
                             "qty": "%d" % len(refs), "refs": refs})
            if dnp_all:
                rows.append({"color": None, "label": "Do not populate",
                             "sub": "page %d" % catpage["dnp"],
                             "qty": "%d" % len(dnp_all),
                             "refs": [p["ref"] for p in dnp_all]})
            mech = sorted([p["ref"] for p in parts if p["cat"] == "mech"], key=refkey)
            legend_panel(c, "Part families", rows, note_lines=[
                "Grey copper on the following pages is context only.",
                "Bare pads / holes, nothing to fit: " + ", ".join(mech) + ".",
            ])
            footer(c, foot, "page %d of %d" % (pageno, total))
            c.showPage()
            continue

        # ---------------- do not populate ----------------
        if kind == "dnp":
            header(c, "Do Not Populate", "leave these %d positions empty" % len(dnp_all),
                   pageno, total, board_name)
            v = View(bbox, BOARD_X0, BOARD_X1, BOARD_Y0, BOARD_Y1)
            draw_board_base(c, v, data, set(p["ref"] for p in dnp_all), show_silk=True)
            lab = Labeller()
            for p in dnp_all:
                draw_dnp(c, v, p, ring=DNP_RED)
            for p in dnp_all:
                lab.place(c, v, p, p["ref"], size=4.8, color=DNP_RED)
            rows = [{"color": None, "label": p["ref"],
                     "sub": p["value"] if not is_placeholder(p["value"], p["pkg"]) else "",
                     "pkgline": p["pkg"], "qty": "DNP", "refs": []} for p in dnp_all]
            legend_panel(c, "Marked DNP in the board file", rows, note_lines=[
                "These pads stay bare. They are footprint options kept for "
                "rework or alternate builds and are flagged do-not-populate "
                "in the KiCad board file.",
            ])
            footer(c, foot, "page %d of %d" % (pageno, total))
            c.showPage()
            continue

        # ---------------- full parts list ----------------
        if kind == "bom":
            header(c, "Full Parts List", "everything to populate, in page order",
                   pageno, total, board_name)
            x = MARGIN
            y = BOARD_Y1
            colx = [x, x + 7, x + 52, x + 105, x + 123, x + 134]
            c.setFont("Helvetica-Bold", 8)
            c.setFillColor(INK)
            for lbl, cx in zip(["Pg", "Value", "Package", "LCSC", "Qty", "Designators"], colx):
                c.drawString(cx * MM, y * MM, lbl)
            y -= 1.8
            c.setStrokeColor(INK); c.setLineWidth(0.8)
            c.line(x * MM, y * MM, (PW - MARGIN) * MM, y * MM)
            y -= 4.6
            total_qty = 0
            for cat, title, sub in CATS:
                gs = groups_for(cat)
                if not gs:
                    continue
                c.saveState()
                cc = HexColor(CAT_COLOR[cat])
                c.setFillColor(cc); c.setFillAlpha(0.13)
                c.rect(x * MM, (y - 1.4) * MM, (PW - 2 * MARGIN) * MM, 4.6 * MM,
                       stroke=0, fill=1)
                c.restoreState()
                c.setFont("Helvetica-Bold", 8.2); c.setFillColor(darker(CAT_COLOR[cat], 0.6))
                c.drawString((x + 1) * MM, y * MM, title)
                c.setFont("Helvetica", 7.2); c.setFillColor(SOFT)
                c.drawRightString((PW - MARGIN - 1) * MM, y * MM, "page %d" % catpage[cat])
                y -= 5.4
                for g in gs:
                    refs = g["refs"]
                    total_qty += len(refs)
                    c.setFont("Helvetica", 7.4); c.setFillColor(SOFT)
                    c.drawString(colx[0] * MM, y * MM, str(catpage[cat]))
                    c.setFont("Helvetica-Bold", 8); c.setFillColor(INK)
                    c.drawString(colx[1] * MM, y * MM,
                                 fit(c, g["label"], "Helvetica-Bold", 8,
                                     colx[2] - colx[1] - 2))
                    c.setFont("Helvetica", 7.4); c.setFillColor(HexColor("#333333"))
                    c.drawString(colx[2] * MM, y * MM,
                                 fit(c, g["pkg"], "Helvetica", 7.4, colx[3] - colx[2] - 2))
                    c.setFillColor(SOFT)
                    c.drawString(colx[3] * MM, y * MM, g["lcsc"] or "-")
                    c.setFont("Helvetica-Bold", 8); c.setFillColor(INK)
                    c.drawRightString((colx[4] + 5) * MM, y * MM, str(len(refs)))
                    c.setFont("Helvetica", 7.4); c.setFillColor(HexColor("#333333"))
                    lines = wrap(c, ", ".join(refs), "Helvetica", 7.4,
                                 PW - MARGIN - colx[5])
                    for i, ln in enumerate(lines):
                        c.drawString(colx[5] * MM, (y - i * 3.3) * MM, ln)
                    y -= 4.2 + 3.3 * (len(lines) - 1)
                y -= 1.4
            if dnp_all:
                c.saveState()
                c.setFillColor(DNP_GREY); c.setFillAlpha(0.10)
                c.rect(x * MM, (y - 1.4) * MM, (PW - 2 * MARGIN) * MM, 4.6 * MM,
                       stroke=0, fill=1)
                c.restoreState()
                c.setFont("Helvetica-Bold", 8.2); c.setFillColor(DNP_GREY)
                c.drawString((x + 1) * MM, y * MM, "Do not populate")
                c.setFont("Helvetica", 7.2)
                c.drawRightString((PW - MARGIN - 1) * MM, y * MM, "page %d" % catpage["dnp"])
                y -= 5.4
                c.setFont("Helvetica", 7.4); c.setFillColor(DNP_GREY)
                c.drawString(colx[0] * MM, y * MM, str(catpage["dnp"]))
                c.drawString(colx[1] * MM, y * MM, "leave bare")
                c.drawString(colx[5] * MM, y * MM, ", ".join(p["ref"] for p in dnp_all))
                y -= 5.4
            c.setStrokeColor(RULE); c.setLineWidth(0.6)
            c.line(x * MM, (y + 1.6) * MM, (PW - MARGIN) * MM, (y + 1.6) * MM)
            c.setFont("Helvetica-Bold", 8.6); c.setFillColor(INK)
            c.drawString(colx[1] * MM, (y - 3) * MM, "%d placements to populate" % total_qty)
            footer(c, foot, "page %d of %d" % (pageno, total))
            c.showPage()
            continue

        # ---------------- category page ----------------
        cat, title, sub = payload
        gs = groups_for(cat)
        cols = group_colors(gs)
        n = sum(len(g["parts"]) for g in gs)
        header(c, title, "%s  -  %d placements, %d distinct parts" % (sub, n, len(gs)),
               pageno, total, board_name)
        hl = set()
        for g in gs:
            hl |= set(p["ref"] for p in g["parts"])
        fam_dnp = [p for p in dnp_all if p["cat"] == cat]
        v = View(bbox, BOARD_X0, BOARD_X1, BOARD_Y0, BOARD_Y1)
        draw_board_base(c, v, data, hl | set(p["ref"] for p in fam_dnp), show_silk=True)
        mark1 = cat in ("ic", "semi", "conn")
        rows = []
        for i, g in enumerate(gs):
            col = cols[i]
            for p in g["parts"]:
                draw_highlight(c, v, p, col, mark_pin1=mark1)
            bits = [b for b in (g["pkg"].replace("_", " "), g["noun"], g["lcsc"]) if b]
            one = "   ".join(bits)
            avail = LEG_X1 - (LEG_X0 + 6.6)
            if c.stringWidth(one, "Helvetica", 7.2) / MM <= avail:
                sub, pkgline = one, None
            else:
                sub = "   ".join(b for b in (g["noun"], g["lcsc"]) if b)
                pkgline = g["pkg"]
            rows.append({"color": col, "label": g["label"], "sub": sub,
                         "pkgline": pkgline,
                         "qty": "x%d" % len(g["parts"]), "refs": g["refs"]})
        lab = Labeller()
        lab.block(v, [p for g in gs for p in g["parts"]] + fam_dnp)
        for i, g in enumerate(gs):
            col = darker(cols[i], 0.55)
            for p in g["parts"]:
                lab.place(c, v, p, p["ref"], size=4.6, color=col)
        for p in fam_dnp:
            draw_dnp(c, v, p)
            lab.place(c, v, p, p["ref"], size=4.2, color=DNP_GREY)
        if fam_dnp:
            rows.append({"color": None, "label": "do not populate",
                         "sub": "leave bare - see page %d" % catpage["dnp"],
                         "qty": "x%d" % len(fam_dnp),
                         "refs": [p["ref"] for p in fam_dnp]})
        notes = []
        if mark1:
            notes.append("The dark dot marks footprint pad 1.")
        if cat == "semi":
            notes.append("D1, D10, D11 and D14 are polarised: in KiCad's diode and "
                         "LED footprints pad 1 is the cathode. Check it against the "
                         "silkscreen polarity mark before placing.")
        if cat == "rf":
            notes.append("X1-X5 / RA1 / RB1 are the RA-08H antenna matching network "
                         "and strap options. The values are not interchangeable even "
                         "though the footprints are identical.")
        if cat == "res":
            notes.append("0 ohm links (X1, X5) are on the RF page, not here.")
        if cat == "cap":
            notes.append("The 4.7 pF RF caps (X2, X4) are on the RF page, not here.")
        legend_panel(c, "Colour key", rows, note_lines=notes)
        footer(c, foot, "page %d of %d" % (pageno, total))
        c.showPage()

    c.save()
    print("wrote", outpath, "pages", total)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])


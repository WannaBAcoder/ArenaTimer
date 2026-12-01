#!/usr/bin/env python3
"""Generates a STEP (AP214, faceted B-rep, coloured) model of the Kinghelm KH-12X12X<H>H-SMT-D tactile switch.

Dimensions (mm) come from the Kinghelm 12x12 4-pin SMD tact switch approval sheet (LCSC C18186488):
12.0 x 12.0 body, 5.0 mm pin pitch, 15.2 mm outer pin span, 1.0 mm pin width, total height H measured from
the PCB surface to the top of the button (the part number's "12H" = 12.0 mm), button diameter 6.0 mm for
H >= 10.5 (6.5 mm for H 6-10, 6.8 mm for H <= 5.5). The body (base + steel cover) is ~3.3 mm tall; the button
stem rises to H.

Model frame = KiCad footprint frame: origin at the switch centre, z = 0 at the PCB surface, pins along X,
matching SW_Push_1P1T_NO_CK_PTS125Sx43SMTR at rotation 0. Use offset 0, scale 1, rotation 0 in KiCad.

Usage: python make_kinghelm_step.py [H_mm] [output.step]
Pure Python, no CAD libraries needed.
"""
import math
import sys

H = float(sys.argv[1]) if len(sys.argv) > 1 else 12.0
OUT = sys.argv[2] if len(sys.argv) > 2 else "KH-12X12X12H-SMT-D.step"

BODY = 12.0
BASE_Z0, BASE_Z1 = 0.19, 2.95        # black base
COVER_Z1 = 3.27                       # steel cover top
BTN_D = 6.0 if H >= 10.5 else (6.5 if H >= 6.0 else 6.8)
LEG_W, LEG_T = 1.0, 0.3
PITCH = 5.0
OUTER = 15.2


class Solid:
    """Closed polyhedron: vertex list + faces (vertex index lists, CCW seen from outside)."""
    def __init__(self, color):
        self.v, self.f, self.color = [], [], color

    def prism(self, ring, z0, z1):
        n = len(ring); b = len(self.v)
        self.v += [(x, y, z0) for x, y in ring] + [(x, y, z1) for x, y in ring]
        for i in range(n):
            j = (i + 1) % n
            self.f.append([b + i, b + j, b + n + j, b + n + i])
        self.f.append([b + n - 1 - i for i in range(n)])
        self.f.append([b + n + i for i in range(n)])
        return self

    def box(self, x0, x1, y0, y1, z0, z1):
        return self.prism([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], z0, z1)

    def loft(self, rings):
        """Rings [(points_xy, z), ...] with equal point counts, closed with caps at both ends."""
        n = len(rings[0][0]); b = len(self.v)
        for pts, z in rings:
            self.v += [(x, y, z) for x, y in pts]
        for k in range(len(rings) - 1):
            for i in range(n):
                j = (i + 1) % n
                self.f.append([b + k * n + i, b + k * n + j, b + (k + 1) * n + j, b + (k + 1) * n + i])
        self.f.append([b + n - 1 - i for i in range(n)])
        self.f.append([b + (len(rings) - 1) * n + i for i in range(n)])
        return self


def chamfered_square(half, c):
    h = half
    return [(-h + c, -h), (h - c, -h), (h, -h + c), (h, h - c), (h - c, h), (-h + c, h), (-h, h - c), (-h, -h + c)]


def circle(r, n=48):
    return [(r * math.cos(2 * math.pi * i / n), r * math.sin(2 * math.pi * i / n)) for i in range(n)]


solids = []
s = Solid((0.10, 0.10, 0.11)).prism(chamfered_square(BODY / 2, 1.0), BASE_Z0, BASE_Z1); solids.append(s)
s = Solid((0.78, 0.78, 0.80)).prism(chamfered_square(BODY / 2 - 0.25, 1.1), BASE_Z1, COVER_Z1); solids.append(s)
r, cap = BTN_D / 2, 0.4
s = Solid((0.16, 0.16, 0.17)).loft([(circle(r), COVER_Z1 - 0.3), (circle(r), H - cap), (circle(r - cap), H)]); solids.append(s)

x_out = OUTER / 2
foot0 = x_out - 1.5
for sx in (-1, 1):
    for sy in (-1, 1):
        yc = sy * PITCH / 2
        y0, y1 = yc - LEG_W / 2, yc + LEG_W / 2
        for (xa, xb, za, zb) in ((foot0, x_out, 0.0, LEG_T),                        # foot on the pad
                                 (foot0, foot0 + LEG_T, 0.0, 1.1),                  # riser up the body side
                                 (BODY / 2 - 0.9, foot0 + LEG_T, 0.8, 1.1)):        # tab into the base
            lo, hi = sorted((sx * xa, sx * xb))
            solids.append(Solid((0.85, 0.85, 0.87)).box(lo, hi, y0, y1, za, zb))


# ---------------------------------------------------------------------------------------------
# STEP writer
# ---------------------------------------------------------------------------------------------
class Step:
    def __init__(self):
        self.lines = []

    def add(self, text):
        self.lines.append(text)
        return len(self.lines)          # entity id (1-based)

    def ref(self, i):
        return "#%d" % i


def fmt(x):
    return ("%.6f" % x).rstrip("0").rstrip(".") if abs(x) > 1e-12 else "0."


def norm(v):
    l = math.sqrt(sum(c * c for c in v)); return tuple(c / l for c in v)


def cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def sub(a, b):
    return tuple(x - y for x, y in zip(a, b))


st = Step()
A = st.add
pt = lambda p: A("CARTESIAN_POINT('',(%s,%s,%s));" % tuple(fmt(c) + ("." if "." not in fmt(c) else "") for c in p))
dr = lambda d: A("DIRECTION('',(%s,%s,%s));" % tuple(fmt(c) + ("." if "." not in fmt(c) else "") for c in d))

# Placeholder ids reserved for the header entities (written last but referenced first)
app_ctx = A("APPLICATION_CONTEXT('core data for automotive mechanical design processes');")
A("APPLICATION_PROTOCOL_DEFINITION('international standard','automotive_design',2000,#%d);" % app_ctx)
prod_ctx = A("PRODUCT_CONTEXT('',#%d,'mechanical');" % app_ctx)
prod = A("PRODUCT('KH-12X12X%gH-SMT-D','KH-12X12X%gH-SMT-D','',(#%d));" % (H, H, prod_ctx))
pdf = A("PRODUCT_DEFINITION_FORMATION('','',#%d);" % prod)
pdc = A("PRODUCT_DEFINITION_CONTEXT('part definition',#%d,'design');" % app_ctx)
pd = A("PRODUCT_DEFINITION('design','',#%d,#%d);" % (pdf, pdc))
pds = A("PRODUCT_DEFINITION_SHAPE('','',#%d);" % pd)

lu = A("(LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.));")
au = A("(NAMED_UNIT(*) PLANE_ANGLE_UNIT() SI_UNIT($,.RADIAN.));")
su = A("(NAMED_UNIT(*) SI_UNIT($,.STERADIAN.) SOLID_ANGLE_UNIT());")
unc = A("UNCERTAINTY_MEASURE_WITH_UNIT(LENGTH_MEASURE(1.E-04),#%d,'distance_accuracy_value','confusion accuracy');" % lu)
ctx = A("(GEOMETRIC_REPRESENTATION_CONTEXT(3) GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT((#%d)) GLOBAL_UNIT_ASSIGNED_CONTEXT((#%d,#%d,#%d)) REPRESENTATION_CONTEXT('Context3D','3D'));" % (unc, lu, au, su))

o_pt = pt((0, 0, 0)); o_z = dr((0, 0, 1)); o_x = dr((1, 0, 0))
origin = A("AXIS2_PLACEMENT_3D('',#%d,#%d,#%d);" % (o_pt, o_z, o_x))

brep_ids, style_ids = [], []
for sol in solids:
    vid = []
    for p in sol.v:
        c = pt(p); vid.append(A("VERTEX_POINT('',#%d);" % c))
    edges = {}                                   # (min,max) -> edge_curve id
    def edge(a, b):
        key = (min(a, b), max(a, b))
        if key not in edges:
            p0, p1 = sol.v[key[0]], sol.v[key[1]]
            d = sub(p1, p0); length = math.sqrt(sum(c * c for c in d))
            dd = dr(norm(d)); vec = A("VECTOR('',#%d,%s);" % (dd, fmt(length) + ("." if "." not in fmt(length) else "")))
            ln = A("LINE('',#%d,#%d);" % (pt(p0), vec))
            edges[key] = A("EDGE_CURVE('',#%d,#%d,#%d,.T.);" % (vid[key[0]], vid[key[1]], ln))
        return edges[key], (a == min(a, b))      # (edge id, traversed forward?)
    faces = []
    for f in sol.f:
        # Newell normal
        nx = ny = nz = 0.0
        for i in range(len(f)):
            p, q = sol.v[f[i]], sol.v[f[(i + 1) % len(f)]]
            nx += (p[1] - q[1]) * (p[2] + q[2]); ny += (p[2] - q[2]) * (p[0] + q[0]); nz += (p[0] - q[0]) * (p[1] + q[1])
        n = norm((nx, ny, nz))
        e0 = sub(sol.v[f[1]], sol.v[f[0]])
        ref = norm(sub(e0, tuple(c * sum(a * b for a, b in zip(e0, n)) for c in n)))
        plane = A("PLANE('',#%d);" % A("AXIS2_PLACEMENT_3D('',#%d,#%d,#%d);" % (pt(sol.v[f[0]]), dr(n), dr(ref))))
        oes = []
        for i in range(len(f)):
            a, b = f[i], f[(i + 1) % len(f)]
            eid, fwd = edge(a, b)
            oes.append("#%d" % A("ORIENTED_EDGE('',*,*,#%d,%s);" % (eid, ".T." if fwd else ".F.")))
        loop = A("EDGE_LOOP('',(%s));" % ",".join(oes))
        bound = A("FACE_OUTER_BOUND('',#%d,.T.);" % loop)
        faces.append("#%d" % A("ADVANCED_FACE('',(#%d),#%d,.T.);" % (bound, plane)))
    shell = A("CLOSED_SHELL('',(%s));" % ",".join(faces))
    brep = A("MANIFOLD_SOLID_BREP('',#%d);" % shell)
    brep_ids.append(brep)
    col = A("COLOUR_RGB('',%s,%s,%s);" % tuple(fmt(c) for c in sol.color))
    fac = A("FILL_AREA_STYLE_COLOUR('',#%d);" % col)
    fas = A("FILL_AREA_STYLE('',(#%d));" % fac)
    sfa = A("SURFACE_STYLE_FILL_AREA(#%d);" % fas)
    ssd = A("SURFACE_SIDE_STYLE('',(#%d));" % sfa)
    ssu = A("SURFACE_STYLE_USAGE(.BOTH.,#%d);" % ssd)
    psa = A("PRESENTATION_STYLE_ASSIGNMENT((#%d));" % ssu)
    style_ids.append(A("STYLED_ITEM('',(#%d),#%d);" % (psa, brep)))

rep = A("ADVANCED_BREP_SHAPE_REPRESENTATION('',(#%d,%s),#%d);" % (origin, ",".join("#%d" % b for b in brep_ids), ctx))
A("SHAPE_DEFINITION_REPRESENTATION(#%d,#%d);" % (pds, rep))

with open(OUT, "w") as f:
    f.write("ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('Kinghelm KH-12X12X%gH-SMT-D tactile switch'),'2;1');\n" % H)
    f.write("FILE_NAME('%s','2026-11-18T00:00:00',(''),(''),'make_kinghelm_step.py','','');\n" % OUT.split("/")[-1].split("\\")[-1])
    f.write("FILE_SCHEMA(('AUTOMOTIVE_DESIGN { 1 0 10303 214 1 1 1 1 }'));\nENDSEC;\nDATA;\n")
    for i, text in enumerate(st.lines, start=1):
        f.write("#%d=%s\n" % (i, text))
    f.write("ENDSEC;\nEND-ISO-10303-21;\n")
print("wrote %s  H=%g  button D=%g  solids=%d  entities=%d" % (OUT, H, BTN_D, len(solids), len(st.lines)))

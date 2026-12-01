"""Extract geometry + part data from a KiCad PCB into JSON (run with KiCad's python)."""
import pcbnew, sys, json, math

IU = 1e6  # nm per mm


def pts_from_outline(ol):
    return [[ol.CPoint(i).x / IU, ol.CPoint(i).y / IU] for i in range(ol.PointCount())]


def polyset_to_list(ps):
    out = []
    for i in range(ps.OutlineCount()):
        out.append(pts_from_outline(ps.Outline(i)))
    return out


def main(path, outpath):
    b = pcbnew.LoadBoard(path)

    # --- board outline ---
    ps = pcbnew.SHAPE_POLY_SET()
    try:
        b.GetBoardPolygonOutlines(ps, True)
    except TypeError:
        b.GetBoardPolygonOutlines(ps)
    outlines = []
    for i in range(ps.OutlineCount()):
        outlines.append({
            "outline": pts_from_outline(ps.Outline(i)),
            "holes": [pts_from_outline(ps.Hole(i, h)) for h in range(ps.HoleCount(i))],
        })

    parts = []
    for f in b.GetFootprints():
        # courtyard
        cy = []
        for lay in (pcbnew.F_CrtYd, pcbnew.B_CrtYd):
            try:
                c = f.GetCourtyard(lay)
                if c.OutlineCount():
                    cy = polyset_to_list(c)
                    break
            except Exception:
                pass
        if not cy:
            bb = f.GetBoundingBox(False, False)
            cy = [[[bb.GetLeft() / IU, bb.GetTop() / IU],
                   [bb.GetRight() / IU, bb.GetTop() / IU],
                   [bb.GetRight() / IU, bb.GetBottom() / IU],
                   [bb.GetLeft() / IU, bb.GetBottom() / IU]]]

        pads = []
        for p in f.Pads():
            poly = None
            for lay in (pcbnew.F_Cu, pcbnew.B_Cu):
                try:
                    sp = p.GetEffectivePolygon(lay)
                    if sp.OutlineCount():
                        poly = polyset_to_list(sp)
                        break
                except Exception:
                    continue
            if poly is None:
                sz = p.GetSize()
                pos = p.GetPosition()
                hw, hh = sz.x / 2 / IU, sz.y / 2 / IU
                cx, cy2 = pos.x / IU, pos.y / IU
                poly = [[[cx - hw, cy2 - hh], [cx + hw, cy2 - hh],
                         [cx + hw, cy2 + hh], [cx - hw, cy2 + hh]]]
            drill = p.GetDrillSize()
            pads.append({
                "name": p.GetPadName() if hasattr(p, "GetPadName") else p.GetNumber(),
                "poly": poly,
                "drill": [drill.x / IU, drill.y / IU],
                "pos": [p.GetPosition().x / IU, p.GetPosition().y / IU],
            })

        props = {}
        try:
            props = dict(f.GetFieldsShownText()) if hasattr(f, "GetFieldsShownText") else {}
        except Exception:
            props = {}
        if not props:
            try:
                for fld in f.GetFields():
                    props[fld.GetName()] = fld.GetText()
            except Exception:
                pass

        pos = f.GetPosition()
        bb = f.GetBoundingBox(False, False)
        attrs = f.GetAttributes()
        parts.append({
            "ref": f.GetReference(),
            "value": f.GetValue(),
            "fpid": f.GetFPIDAsString(),
            "layer": f.GetLayerName(),
            "pos": [pos.x / IU, pos.y / IU],
            "rot": f.GetOrientationDegrees(),
            "dnp": bool(f.IsDNP()),
            "no_bom": bool(attrs & pcbnew.FP_EXCLUDE_FROM_BOM),
            "no_pos": bool(attrs & pcbnew.FP_EXCLUDE_FROM_POS_FILES),
            "th": bool(attrs & pcbnew.FP_THROUGH_HOLE),
            "courtyard": cy,
            "pads": pads,
            "props": props,
            "bbox": [bb.GetLeft() / IU, bb.GetTop() / IU, bb.GetWidth() / IU, bb.GetHeight() / IU],
        })

    # --- silkscreen / edge graphics for context ---
    def seg_of_shape(s, layer):
        items = []
        st = s.GetShape()
        if st == pcbnew.SHAPE_T_SEGMENT:
            items.append({"t": "line", "p": [[s.GetStart().x / IU, s.GetStart().y / IU],
                                             [s.GetEnd().x / IU, s.GetEnd().y / IU]],
                          "w": s.GetWidth() / IU})
        elif st == pcbnew.SHAPE_T_CIRCLE:
            c = s.GetCenter()
            items.append({"t": "circle", "c": [c.x / IU, c.y / IU],
                          "r": s.GetRadius() / IU, "w": s.GetWidth() / IU,
                          "fill": False})
        elif st == pcbnew.SHAPE_T_RECT:
            x0, y0 = s.GetStart().x / IU, s.GetStart().y / IU
            x1, y1 = s.GetEnd().x / IU, s.GetEnd().y / IU
            items.append({"t": "poly", "p": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]],
                          "w": s.GetWidth() / IU, "closed": True})
        else:
            try:
                pts = []
                nseg = 24
                if st == pcbnew.SHAPE_T_ARC:
                    c = s.GetCenter()
                    r = s.GetRadius() / IU
                    a0 = math.atan2(s.GetStart().y - c.y, s.GetStart().x - c.x)
                    a1 = math.atan2(s.GetEnd().y - c.y, s.GetEnd().x - c.x)
                    ang = s.GetArcAngle().AsDegrees()
                    a1 = a0 + math.radians(ang)
                    for i in range(nseg + 1):
                        a = a0 + (a1 - a0) * i / nseg
                        pts.append([c.x / IU + r * math.cos(a), c.y / IU + r * math.sin(a)])
                elif st in (pcbnew.SHAPE_T_POLY, pcbnew.SHAPE_T_BEZIER):
                    sp = s.GetPolyShape()
                    if sp.OutlineCount():
                        pts = pts_from_outline(sp.Outline(0))
                if pts:
                    items.append({"t": "poly", "p": pts, "w": s.GetWidth() / IU,
                                  "closed": st != pcbnew.SHAPE_T_ARC})
            except Exception:
                pass
        for it in items:
            it["layer"] = layer
        return items

    silk = []
    edge = []
    for d in b.GetDrawings():
        if not isinstance(d, pcbnew.PCB_SHAPE):
            continue
        ln = d.GetLayerName()
        if ln == "Edge.Cuts":
            edge += seg_of_shape(d, ln)
        elif ln in ("F.Silkscreen", "B.Silkscreen"):
            silk += seg_of_shape(d, ln)
    for f in b.GetFootprints():
        for d in f.GraphicalItems():
            if isinstance(d, pcbnew.PCB_SHAPE):
                ln = d.GetLayerName()
                if ln in ("F.Silkscreen", "B.Silkscreen"):
                    silk += seg_of_shape(d, ln)
                elif ln == "Edge.Cuts":
                    edge += seg_of_shape(d, ln)

    bbx = b.GetBoardEdgesBoundingBox()
    data = {
        "board": {
            "file": path,
            "bbox": [bbx.GetLeft() / IU, bbx.GetTop() / IU, bbx.GetWidth() / IU, bbx.GetHeight() / IU],
            "outlines": outlines,
            "edge": edge,
            "silk": silk,
        },
        "parts": parts,
    }
    with open(outpath, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    print("wrote", outpath, "parts", len(parts), "outlines", len(outlines),
          "silk", len(silk), "edge", len(edge))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])

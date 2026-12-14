"""Move only existing label stubs and text using actual SVG ink."""
from collections import defaultdict

from shapely.affinity import translate
from shapely.geometry import LineString, Point, box
from shapely.strtree import STRtree

from . import sexp
from .schematic import parse_schematic

def key(at):
    return tuple(round(v,4) for v in at[1:3])


def adjust_stubs(source,rendered):
    tree=sexp.parse(source)
    wires=sexp.children(tree,"wire")
    segment={i:[p for p in sexp.children(sexp.child(w,"pts"),"xy")] for i,w in enumerate(wires)}
    wire_lines={i:LineString([key(a),key(b)]) for i,(a,b) in segment.items()}
    by_end=defaultdict(list)
    for i,(a,b) in segment.items():
        by_end[key(b)].append(i)
    flags={key(sexp.child(s,"at")) for s in sexp.children(tree,"symbol")
           if sexp.child(s,"lib_id")[1]=="power:PWR_FLAG"}
    label_nodes=sexp.children(tree,"label")+sexp.children(tree,"global_label")
    glyphs=list(rendered.text)
    ink=[g.buffer(.09) for _,g in glyphs]
    ids=defaultdict(list)
    for i,(name,g) in enumerate(glyphs): ids[name].append(i)
    potential=[]
    for li,lab in enumerate(label_nodes):
        x,y=key(sexp.child(lab,"at"))
        if (x,y) in flags or len(by_end[x,y])!=1:
            continue
        p=Point(x,y)
        for gi in ids[lab[1]]:
            distance=ink[gi].distance(p)
            if distance<2.5:
                potential.append((distance,li,gi))
    indexed={}
    taken=set()
    for distance,li,gi in sorted(potential):
        if li not in indexed and gi not in taken:
            indexed[li]=gi
            taken.add(gi)
    static=[g for i,g in enumerate(ink) if i not in taken]
    fixed=STRtree(static)
    original_lines=list(wire_lines.values())
    initial=STRtree(original_lines)
    altered={}
    nc=STRtree([Point(key(at)) for n in sexp.children(tree,"no_connect") if (at:=sexp.child(n,"at"))])
    x1,y1,x2,y2=rendered.bounds
    safest=box(x1+9,y1+9,x2-9,y2-9)
    page_count=0

    def cost(shape,other):
        score=0
        for peer in other:
            if not shape.intersects(peer):continue
            overlap=shape.intersection(peer).area
            if overlap>=.14 and overlap>=.08*min(shape.area,peer.area):
                score+=1+overlap
        return score

    def obstacles(shape,gi):
        return [static[i] for i in fixed.query(shape,predicate="intersects")]+[
            ink[i] for i in taken if i!=gi and ink[i].intersects(shape)]

    def v(q):
        dx,dy=q
        return (0 if abs(dx)<.001 else 1 if dx>0 else -1,0 if abs(dy)<.001 else 1 if dy>0 else -1)

    for _ in range(3):
        order=sorted(indexed,key=lambda li: (-cost(ink[indexed[li]],obstacles(ink[indexed[li]],indexed[li])),li))
        for li in order:
            gi=indexed[li]
            base=ink[gi]
            base_score=cost(base,obstacles(base,gi))
            if not base_score: continue
            lab=label_nodes[li]
            endpoint=sexp.child(lab,"at")
            original_end=key(endpoint)
            choices=[i for i,(a,b) in segment.items() if key(b)==original_end]
            if len(choices)!=1:continue
            index=choices[0]
            aa,bb=segment[index]
            anchor=key(aa)
            dx,dy=v((original_end[0]-anchor[0],original_end[1]-anchor[1]))
            if abs(dx)+abs(dy)!=1:continue
            best=(base_score,None)
            for steps in range(2,21):
                candidate_end=(round(anchor[0]+dx*1.27*steps,4),round(anchor[1]+dy*1.27*steps,4))
                if candidate_end==original_end:continue
                shifted=translate(base,candidate_end[0]-original_end[0],candidate_end[1]-original_end[1])
                if not safest.covers(shifted):continue
                trial=LineString([anchor,candidate_end]).buffer(.001)
                if len(nc.query(trial,predicate="intersects")):continue
                if any(k!=index and wire_lines[k].intersects(trial) for k in initial.query(trial,predicate="intersects")):
                    continue
                if any(k!=index and g.intersects(trial) for k,g in altered.items()):continue
                score=cost(shifted,obstacles(shifted,gi))+.01*steps
                if score+1e-4<best[0]:
                    best=(score,(candidate_end,shifted))
            if best[1] is None:continue
            p,ink[gi]=best[1]
            bb[1:3]=p
            endpoint[1:3]=p
            altered[index]=LineString([anchor,p])
            page_count+=1
    return parse_schematic(sexp.dumps(tree)),page_count

def loc(at):return tuple(round(v,4) for v in at[1:3])
def adjust_text(source,view):
    tree=sexp.parse(source)
    fields=[]
    for s in sexp.children(tree,"symbol"):
        for item in sexp.children(s,"property"):
            if item[1] not in {"Reference","Value"} or item[2].startswith("#"):continue
            f=sexp.child(item,"effects") or []
            if sexp.Symbol("hide") in f or sexp.child(f,"hide"):continue
            fields.append(("field",item[2],sexp.child(item,"at")))
    for g in sexp.children(tree,"global_label"):
        if g[1]:
            at=sexp.child(g,"at")
            fields.append(("label",g[1],at))
    texts=list(view.text)
    ink=[p.buffer(.09) for _,p in texts]
    glyphs=defaultdict(list)
    for i,(t,g) in enumerate(texts):glyphs[t].append(i)
    dist=[]
    for i,(kind,t,at) in enumerate(fields):
        x,y=loc(at);q=Point(x,y)
        for j in glyphs[t]:
            d=ink[j].distance(q)
            if d<2.8:dist.append((d,i,j))
    pairs={}
    used=set()
    for d,i,j in sorted(dist):
        if i not in pairs and j not in used:
            pairs[i]=j;used.add(j)
    templates={}
    for i,j in pairs.items():
        kind,t,at=fields[i]
        if kind=="label":
            x,y=loc(at);templates.setdefault(t,{}).setdefault(int(at[3]),translate(ink[j],-x,-y))
    changes=0
    xmin,ymin,xmax,ymax=view.bounds;inside=box(xmin+7,ymin+7,xmax-7,ymax-7)
    def cost(shape,idx):
        total=0
        for j,o in enumerate(ink):
            if j==idx or not shape.intersects(o):continue
            a=shape.intersection(o).area
            if a>=.14 and a>=min(shape.area,o.area)*.08:total+=1+a
        return total
    for _ in range(2):
        for i,j in sorted(pairs.items(),key=lambda z:(-cost(ink[z[1]],z[1]),z[0])):
            now=cost(ink[j],j)
            if not now:continue
            kind,t,at=fields[i]; x,y=loc(at)
            if kind=="label":
                if len(templates[t])<2:continue
                options=[(translate(q,x,y),(x,y,ang),.05) for ang,q in templates[t].items() if ang!=int(at[3])]
            else:
                offsets=[(dx,dy) for dx in range(-18,19,3) for dy in range(-18,19,3) if dx or dy]
                options=[(translate(ink[j],dx,dy),(x+dx,y+dy,at[3]),.02*(abs(dx)+abs(dy))) for dx,dy in offsets]
            first=(now,None,None)
            for shape,at_new,pen in options:
                if not inside.covers(shape):continue
                v=cost(shape,j)+pen
                if v<first[0]:first=(v,shape,at_new)
            if first[1] is not None:
                _,ink[j],xyz=first
                at[1:4]=xyz;changes+=1
    return parse_schematic(sexp.dumps(tree)),changes

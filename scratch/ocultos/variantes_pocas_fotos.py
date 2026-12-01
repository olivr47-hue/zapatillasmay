import json, urllib.request
from collections import defaultdict
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
B = "https://zapatillasmay-production.up.railway.app"
get = lambda p: json.load(urllib.request.urlopen(urllib.request.Request(B + p, headers={"User-Agent": "t"}), timeout=90))
prods = {p["id"]: p for p in get("/productos/") if p.get("activo")}
stock = defaultdict(int)
for r in get("/inventario/"):
    stock[r["variante_id"]] += r.get("cantidad") or 0
g = defaultdict(lambda: {"fotos": set(), "pares": 0, "tallas": 0})
for v in get("/variantes/"):
    if v.get("activa") is False or v["producto_id"] not in prods or not (v.get("color") or "").strip():
        continue
    k = (v["producto_id"], v["color"].strip().upper())
    d = g[k]
    d["pares"] += stock[v["id"]]
    if stock[v["id"]] > 0: d["tallas"] += 1
    if v.get("foto_url"): d["fotos"].add(v["foto_url"])
    for u in v.get("imagenes") or []:
        if u: d["fotos"].add(u)
filas = []
for (pid, color), d in g.items():
    if d["pares"] > 0 and len(d["fotos"]) <= 1:
        p = prods[pid]
        filas.append((p.get("nombre") or "", p.get("sku_interno") or "", p.get("categoria") or "", color, d["pares"], d["tallas"], len(d["fotos"])))
filas.sort(key=lambda r: -r[4])
wb = Workbook(); ws = wb.active; ws.title = "Variantes por foto"
ws.append(["Modelo", "SKU", "Categoría", "Color", "Pares en stock", "Tallas con stock", "Fotos del color"])
for c in ws[1]:
    c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="C8967A")
rojo = PatternFill("solid", fgColor="FDE2E2")
for r in filas:
    ws.append(list(r))
    if r[6] == 0:
        for c in ws[ws.max_row]: c.fill = rojo
for col, w in zip("ABCDEFG", (62, 14, 14, 22, 14, 16, 15)): ws.column_dimensions[col].width = w
ws.freeze_panes = "A2"; ws.auto_filter.ref = ws.dimensions
out = r"C:\Users\User\Desktop\ERP Zapatillas May\variantes_pocas_fotos_por_existencia.xlsx"
wb.save(out)
print(len(filas), "colores;", sum(1 for r in filas if r[6]==0), "sin foto;", sum(r[4] for r in filas), "pares")

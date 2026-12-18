"""Respaldo local de TODAS las fotos originales de Cloudinary que usa el sistema.
Uso: python -I scratch/respaldo_fotos.py   (reanudable: salta lo ya descargado)
Descarga el original sin transformar (no gasta transformaciones). Salida: Desktop/respaldo_fotos_cloudinary/
"""
import os, re, json, sys, time, pathlib, concurrent.futures as cf
import requests

RAIZ = pathlib.Path(__file__).resolve().parent.parent
DESTINO = pathlib.Path.home() / "Desktop" / "respaldo_fotos_cloudinary" / "originales"
DESTINO.mkdir(parents=True, exist_ok=True)

env = {}
for linea in (RAIZ / ".env").read_text(encoding="utf-8", errors="ignore").splitlines():
    if "=" in linea and not linea.lstrip().startswith("#"):
        k, v = linea.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")

RE_CLD = re.compile(r"https://res\.cloudinary\.com/dybdtehhs/image/upload/(?:[^/\s\"']+/)*?(v\d+/[^\s\"'?]+)")
API = "https://zapatillasmay-production.up.railway.app"
claves = set()
for ruta in ("/productos/", "/variantes/"):
    r = requests.get(API + ruta, timeout=120)
    r.raise_for_status()
    for m in RE_CLD.finditer(r.text):
        claves.add(m.group(1))
print("fotos originales distintas:", len(claves), flush=True)
(DESTINO.parent / "manifiesto.json").write_text(json.dumps(sorted(claves), indent=0), encoding="utf-8")

def bajar(clave):
    ruta = DESTINO / clave.replace("/", "__")
    if ruta.exists() and ruta.stat().st_size > 0:
        return "ya", 0
    for intento in range(3):
        try:
            r = requests.get(f"https://res.cloudinary.com/dybdtehhs/image/upload/{clave}", timeout=60)
            if r.status_code == 200:
                tmp = ruta.with_suffix(ruta.suffix + ".part")
                tmp.write_bytes(r.content)
                tmp.replace(ruta)
                return "ok", len(r.content)
            if r.status_code in (404, 410):
                return f"http{r.status_code}", 0
            time.sleep(2 * (intento + 1))
        except Exception:
            time.sleep(2 * (intento + 1))
    return "fallo", 0

res = {"ok": 0, "ya": 0, "fallo": 0}
fallos, total_b = [], 0
t0 = time.time()
with cf.ThreadPoolExecutor(6) as ex:
    futs = {ex.submit(bajar, c): c for c in sorted(claves)}
    for i, f in enumerate(cf.as_completed(futs), 1):
        est, b = f.result()
        res[est] = res.get(est, 0) + 1
        total_b += b
        if est not in ("ok", "ya"):
            fallos.append((futs[f], est))
        if i % 100 == 0 or i == len(futs):
            print(f"{i}/{len(futs)} {res} {total_b/1e6:.0f} MB {time.time()-t0:.0f}s", flush=True)
(DESTINO.parent / "fallos.json").write_text(json.dumps(fallos, indent=1), encoding="utf-8")
print("LISTO", res, "fallos:", len(fallos), flush=True)

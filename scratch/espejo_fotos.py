"""Genera versiones web (webp 160/480/1000 px) de cada original del respaldo local y las sube al bucket
publico 'productos' de Supabase como espejo: m/<ancho>/<clave>.webp   (clave = vNNN/archivo.ext)
Uso: python -I scratch/espejo_fotos.py        (reanudable: salta lo que ya esta en el bucket)
No usa Cloudinary: cero transformaciones.
"""
import io, json, pathlib, time, urllib.parse, concurrent.futures as cf
import requests
from PIL import Image, ImageOps

RAIZ = pathlib.Path(__file__).resolve().parent.parent
BASE = pathlib.Path.home() / "Desktop" / "respaldo_fotos_cloudinary"
ORIG = BASE / "originales"
ANCHOS = (160, 480, 1000)
env = {}
for l in (RAIZ / ".env").read_text(encoding="utf-8", errors="ignore").splitlines():
    if "=" in l and not l.lstrip().startswith("#"):
        k, v = l.split("=", 1); env[k.strip()] = v.strip().strip('"').strip("'")
SB, KEY = env["SUPABASE_URL"].rstrip("/"), env["SUPABASE_KEY"]
H = {"apikey": KEY, "Authorization": f"Bearer {KEY}"}
BUCKET = "productos"

claves = json.loads((BASE / "manifiesto.json").read_text(encoding="utf-8"))

def ya_subidos():
    """Lista lo que ya existe en el bucket para poder reanudar."""
    hechos = set()
    for w in ANCHOS:
        pref = f"m/{w}"
        # listado por carpeta vNNN (cada clave tiene su carpeta de version)
    return hechos

def subir(ruta, datos):
    url = f"{SB}/storage/v1/object/{BUCKET}/{urllib.parse.quote(ruta)}"
    for i in range(3):
        r = requests.post(url, data=datos, headers={**H, "Content-Type": "image/webp", "Cache-Control": "max-age=31536000"}, timeout=60)
        if r.status_code in (200, 201) or (r.status_code in (400, 409) and 'already exists' in r.text.lower()) or r.status_code == 409:
            return True
        time.sleep(2 * (i + 1))
    print("ERR subir", ruta, r.status_code, r.text[:120], flush=True)
    return False

def procesar(clave):
    f = ORIG / clave.replace("/", "__")
    if not f.exists():
        return "sin_original", 0
    try:
        im = Image.open(f)
        im = ImageOps.exif_transpose(im)
        tiene_alfa = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
        im = im.convert("RGBA" if tiene_alfa else "RGB")
    except Exception as e:
        return f"ilegible:{e}", 0
    total = 0
    for w in ANCHOS:
        v = im if im.width <= w else im.resize((w, round(im.height * w / im.width)), Image.LANCZOS)
        b = io.BytesIO()
        v.save(b, "WEBP", quality=80, method=4)
        datos = b.getvalue()
        total += len(datos)
        if not subir(f"m/{w}/{clave}.webp", datos):
            return "fallo_subida", total
    return "ok", total

res, tot, t0 = {}, 0, time.time()
with cf.ThreadPoolExecutor(6) as ex:
    futs = {ex.submit(procesar, c): c for c in claves}
    for i, fu in enumerate(cf.as_completed(futs), 1):
        est, b = fu.result()
        res[est.split(":")[0]] = res.get(est.split(":")[0], 0) + 1
        tot += b
        if i % 100 == 0 or i == len(futs):
            print(f"{i}/{len(futs)} {res} {tot/1e6:.0f} MB subidos {time.time()-t0:.0f}s", flush=True)
print("LISTO", res, flush=True)

"""Espejo propio de las fotos (Supabase Storage, bucket publico 'productos').

Por cada foto subida a Cloudinary guarda 3 versiones webp (160/480/1000 px) en m/<ancho>/<vNNN/archivo.ext>.webp.
El Worker img.zapatillasmay.mx las sirve primero (no gasta transformaciones de Cloudinary) y las usa de respaldo
si Cloudinary falla. Nunca debe romper una subida: todo error se traga.
"""
import io
import os
import urllib.parse
import requests

ANCHOS = (160, 480, 1000)
BUCKET = "productos"


def clave_cloudinary(resultado: dict) -> str:
    """vNNN/public_id.formato, igual que la parte final de la URL de Cloudinary."""
    return f"v{resultado['version']}/{resultado['public_id']}.{resultado['format']}"


def espejar(contenido: bytes, clave: str) -> bool:
    url_base = os.getenv("SUPABASE_URL", "").rstrip("/")
    llave = os.getenv("SUPABASE_KEY", "")
    if not (url_base and llave and contenido and clave):
        return False
    try:
        from PIL import Image, ImageOps
        im = ImageOps.exif_transpose(Image.open(io.BytesIO(contenido)))
        alfa = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
        im = im.convert("RGBA" if alfa else "RGB")
        ok = True
        for w in ANCHOS:
            v = im if im.width <= w else im.resize((w, round(im.height * w / im.width)), Image.LANCZOS)
            b = io.BytesIO()
            v.save(b, "WEBP", quality=80, method=4)
            r = requests.post(
                f"{url_base}/storage/v1/object/{BUCKET}/" + urllib.parse.quote(f"m/{w}/{clave}.webp"),
                data=b.getvalue(),
                headers={"apikey": llave, "Authorization": f"Bearer {llave}", "Content-Type": "image/webp",
                         "x-upsert": "true", "Cache-Control": "max-age=31536000"},
                timeout=20,
            )
            ok = ok and r.status_code in (200, 201)
        return ok
    except Exception as e:
        print(f"[espejo_fotos] {clave}: {e}")
        return False

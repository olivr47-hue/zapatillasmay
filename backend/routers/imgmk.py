"""Recortes de fotos para marketplaces (Walmart, SHEIN, TikTok, catalogos) generados con Pillow, SIN gastar transformaciones de Cloudinary.

Antes cada marketplace pedia su recorte a Cloudinary (c_fill, c_pad, f_jpg...) y cada recorte de cada foto contaba como una transformacion.
Ahora la URL que se manda al marketplace apunta a este endpoint, que baja el ORIGINAL de Cloudinary (solo descarga, sin transformar),
lo recorta con Pillow y lo devuelve como JPEG. Si algo falla (Pillow, red, foto rara) redirige a la URL vieja de Cloudinary: nunca deja sin foto.

  GET /img-mk/<tipo>/<vNNN/archivo.ext>.jpg        tipos: wm, sh_det, sh_sq, sh_sw, sh_jpg, tt, cat
Interruptor de emergencia: variable IMGMK_OFF=1 en Railway (las URLs vuelven a ser de Cloudinary).
"""
import io
import os
import re
import threading
from collections import OrderedDict

import requests
from fastapi import APIRouter
from fastapi.responses import RedirectResponse, Response

router = APIRouter(prefix="/img-mk", tags=["Imagenes marketplace"])

CLD = "https://res.cloudinary.com/dybdtehhs/image/upload/"
API_PUBLICA = os.getenv("PUBLIC_API_URL", "https://zapatillasmay-production.up.railway.app").rstrip("/")
_RE_CLAVE = re.compile(r"/image/upload/(?:[^/]+/)*?(v\d+/[^?#]+)")
_RE_CLAVE_OK = re.compile(r"^v\d{6,}/[A-Za-z0-9_./%\-]+$")

# tipo -> (transformacion de Cloudinary equivalente para el respaldo)
_RESPALDO = {
    "wm": "c_fill,g_auto,w_2200,h_2200/",
    "sh_det": "c_pad,b_white,w_1500,h_2000/",
    "sh_sq": "c_fill,g_auto,w_1500,h_1500/",
    "sh_sw": "c_fill,g_auto,w_80,h_80/",
    "sh_jpg": "f_jpg,q_auto/",
    "tt": "w_1200,h_1200,c_limit,q_auto,f_jpg/",
    "cat": "w_1300,q_88,f_jpg/",
}


def clave_de(url: str):
    m = _RE_CLAVE.search(url or "")
    return m.group(1) if m else None


def url_mk(tipo: str, url: str, respaldo: str):
    """URL que se manda al marketplace. `respaldo` es la URL vieja de Cloudinary (se usa si esto esta apagado o no se puede resolver)."""
    if os.getenv("IMGMK_OFF") == "1" or not url or "res.cloudinary.com/dybdtehhs" not in url:
        return respaldo
    k = clave_de(url)
    if not k or not _RE_CLAVE_OK.match(k) or tipo not in _RESPALDO:
        return respaldo
    return f"{API_PUBLICA}/img-mk/{tipo}/{k}.jpg"


# ── caches pequenos en memoria (Railway) ──────────────────────────────────────
class _LRU:
    def __init__(self, n):
        self.n, self.d, self.l = n, OrderedDict(), threading.Lock()

    def get(self, k):
        with self.l:
            if k in self.d:
                self.d.move_to_end(k)
                return self.d[k]

    def put(self, k, v):
        with self.l:
            self.d[k] = v
            self.d.move_to_end(k)
            while len(self.d) > self.n:
                self.d.popitem(last=False)


_ORIG = _LRU(12)
_SALIDA = _LRU(40)
_SEM = threading.Semaphore(3)


def _original(clave):
    b = _ORIG.get(clave)
    if b is not None:
        return b
    try:
        r = requests.get(CLD + clave, timeout=30)
        r.raise_for_status()
        datos = r.content
        if len(datos) > 15 * 1024 * 1024:
            raise ValueError("foto demasiado grande")
    except Exception as e:
        # Cloudinary caido, sin cupo o suspendido: se usa la copia propia (webp de 1000 px en Supabase). Sale menos nitida, pero sale.
        base = os.getenv("SUPABASE_URL", "").rstrip("/")
        if not base:
            raise
        r2 = requests.get(f"{base}/storage/v1/object/public/productos/m/1000/{clave}.webp", timeout=30)
        r2.raise_for_status()
        datos = r2.content
        print(f"[img-mk] Cloudinary fallo ({e}); se usa la copia de Supabase para {clave}")
    _ORIG.put(clave, datos)
    return datos


def _sobre_blanco(im):
    from PIL import Image
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        fondo = Image.new("RGBA", im.size, (255, 255, 255, 255))
        fondo.alpha_composite(im)
        return fondo.convert("RGB")
    return im.convert("RGB")


def _lienzo(im, ancho, alto):
    """Foto entera, escalada para caber en ancho x alto, centrada sobre blanco (no recorta el producto)."""
    from PIL import Image
    esc = min(ancho / im.width, alto / im.height)
    nuevo = im.resize((max(1, round(im.width * esc)), max(1, round(im.height * esc))), Image.LANCZOS)
    fondo = Image.new("RGB", (ancho, alto), (255, 255, 255))
    fondo.paste(nuevo, ((ancho - nuevo.width) // 2, (alto - nuevo.height) // 2))
    return fondo


def _generar(tipo, datos):
    from PIL import Image, ImageOps
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(datos)))
    im = _sobre_blanco(im)
    calidad = 88
    if tipo == "wm":
        out = _lienzo(im, 2200, 2200)
    elif tipo == "sh_det":
        out = _lienzo(im, 1500, 2000)
    elif tipo == "sh_sq":
        out = _lienzo(im, 1500, 1500)
    elif tipo == "sh_sw":
        out = ImageOps.fit(im, (80, 80), Image.LANCZOS)
    elif tipo == "tt":
        out = im.copy()
        out.thumbnail((1200, 1200), Image.LANCZOS)
        calidad = 85
    elif tipo == "cat":
        out = im.copy()
        out.thumbnail((1300, 1300), Image.LANCZOS)
    else:  # sh_jpg: mismas medidas, solo JPEG liviano (SHEIN rechaza > ~3 MB)
        out = im
        calidad = 85
    for _ in range(4):
        b = io.BytesIO()
        out.save(b, "JPEG", quality=calidad, optimize=True)
        if tipo != "sh_jpg" or b.tell() < 2_800_000:
            return b.getvalue()
        calidad -= 8
    return b.getvalue()


@router.get("/{tipo}/{clave:path}")
def recorte(tipo: str, clave: str):
    if clave.endswith(".jpg"):
        clave = clave[:-4]
    if tipo not in _RESPALDO or not _RE_CLAVE_OK.match(clave):
        return Response(status_code=404)
    respaldo = RedirectResponse(CLD + _RESPALDO[tipo] + clave, status_code=302)
    try:
        k = (tipo, clave)
        salida = _SALIDA.get(k)
        if salida is None:
            with _SEM:
                salida = _SALIDA.get(k)
                if salida is None:
                    salida = _generar(tipo, _original(clave))
                    _SALIDA.put(k, salida)
        return Response(content=salida, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})
    except Exception as e:
        print(f"[img-mk] {tipo} {clave}: {e} -> respaldo Cloudinary")
        return respaldo

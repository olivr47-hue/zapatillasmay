from fastapi import APIRouter, UploadFile, File, Depends
from security import require_staff
from fastapi.responses import JSONResponse, Response, RedirectResponse
from storage import subir_imagen, eliminar_imagen, subir_video
import cloudinary.uploader
import urllib.request as _urllib
import urllib.error
import urllib.parse as _up
import os

router = APIRouter(prefix="/imagenes", tags=["Imágenes"])

_SUPABASE_URL = os.getenv("SUPABASE_URL", "")
_SUPABASE_KEY = os.getenv("SUPABASE_KEY", "")


def _subir_pdf_supabase(contenido: bytes, filename: str) -> str:
    """Sube un PDF al bucket wa-media (ya existe) y devuelve la URL pública."""
    if not _SUPABASE_URL or not _SUPABASE_KEY:
        raise RuntimeError("SUPABASE_URL o SUPABASE_KEY no configurados")
    req = _urllib.Request(
        f"{_SUPABASE_URL}/storage/v1/object/wa-media/{filename}",
        data=contenido, method="POST",
        headers={
            "Authorization": f"Bearer {_SUPABASE_KEY}",
            "Content-Type": "application/pdf",
            "x-upsert": "true"
        }
    )
    try:
        with _urllib.urlopen(req, timeout=30) as r:
            r.read()
    except _urllib.error.HTTPError as e:
        raise RuntimeError(f"Supabase Storage {e.code}: {e.read().decode()}")
    return f"{_SUPABASE_URL}/storage/v1/object/public/wa-media/{filename}"


def subir_comprobante(upload: UploadFile):
    """Sube un comprobante de pago (foto/captura o PDF) y devuelve {url, nombre, tipo}. Lo usan el panel y el portal de clientes.
    Lanza ValueError con un mensaje legible si el archivo no sirve."""
    import uuid
    contenido = upload.file.read()
    if not contenido:
        raise ValueError("El archivo está vacío")
    if len(contenido) > 10 * 1024 * 1024:
        raise ValueError("El archivo pesa más de 10 MB")
    ct = (upload.content_type or "").lower()
    nombre = (upload.filename or "comprobante")[:80]
    if ct == "application/pdf" or nombre.lower().endswith(".pdf"):
        url = _subir_pdf_supabase(contenido, f"comprobantes/{uuid.uuid4().hex}.pdf")
        return {"url": url, "nombre": nombre, "tipo": "pdf"}
    if ct.startswith("image/"):
        r = cloudinary.uploader.upload(contenido, folder="comprobantes", transformation=[{"quality": "auto"}, {"fetch_format": "auto"}])
        url = r.get("secure_url", "")
        if not url:
            raise ValueError("No se pudo guardar la imagen")
        return {"url": url, "nombre": nombre, "tipo": "imagen"}
    raise ValueError("Solo se aceptan imágenes (foto o captura) y PDF")


# OJO: estas rutas son `def` (no `async def`): Cloudinary sube de forma síncrona y, dentro de una ruta async, bloqueaba el
# servidor ENTERO durante cada foto (varios segundos): las fotos de un producto se subían una por una y todo el sistema
# se ponía lento mientras tanto. Como `def` corren en hilos y se pueden subir varias a la vez.
@router.post("/subir")
def subir(archivo: UploadFile = File(...), carpeta: str = "productos", limpiar: bool = False, sombra: bool = True, cuadrar: bool = False, _staff=Depends(require_staff)):
    contenido = archivo.file.read()
    extra = {}
    if cuadrar and not limpiar:
        # Foto que no es 1:1: se centra COMPLETA en un cuadrado (sin recortar) para que no se corte el zapato en la tienda, catálogos y marketplaces.
        try:
            from cuadrar_foto import cuadrar_foto
            contenido, cambio = cuadrar_foto(contenido)
            extra = {"cuadrada": bool(cambio)}
        except Exception as e:
            extra = {"cuadrada": False, "motivo": str(e)[:160]}
    if limpiar:
        # Foto de cámara -> fondo blanco parejo + zapato centrado (2000x2000). Si la foto no se presta (fondo no liso,
        # zapato en la orilla...) se sube ORIGINAL y se avisa el motivo: nunca se sube una foto dañada.
        try:
            from limpiar_foto import limpiar_foto
            contenido = limpiar_foto(contenido, lado=2000, ocupa=0.90, sombra=sombra)
            extra = {"limpia": True}
        except Exception as e:
            extra = {"limpia": False, "motivo": str(e)[:160]}
            # no se pudo limpiar: al menos se centra completa en un cuadrado para que no salga recortada en la tienda
            try:
                from cuadrar_foto import cuadrar_foto
                contenido, cambio = cuadrar_foto(contenido)
                extra["cuadrada"] = bool(cambio)
            except Exception:
                pass
    resultado = subir_imagen(contenido, carpeta)
    resultado.update(extra)
    return resultado


@router.post("/cuadrar-existentes")
def cuadrar_existentes(confirmar: bool = False, _staff=Depends(require_staff)):
    """Fotos YA subidas que no son 1:1: sin `confirmar` solo cuenta cuántas son; con `confirmar=true` sube una versión cuadrada de cada una
    (sin recortar) y cambia la dirección en variantes y productos. Corre en segundo plano: ver /imagenes/cuadrar-existentes/estado."""
    from fotos_cuadradas import iniciar_escaneo, iniciar_correccion, ESTADO
    if confirmar:
        if not iniciar_correccion():
            return JSONResponse(status_code=409, content={"error": "no hay una revisión lista o ya hay una corrección en curso"})
        return {"iniciado": True}
    if not iniciar_escaneo():
        return JSONResponse(status_code=409, content={"error": "ya hay una revisión o corrección en curso", "fase": ESTADO["fase"]})
    return {"iniciado": True}


@router.get("/cuadrar-existentes/estado")
def cuadrar_existentes_estado(_staff=Depends(require_staff)):
    from fotos_cuadradas import ESTADO
    return ESTADO


@router.post("/cuadrar-existentes/revertir")
def cuadrar_existentes_revertir(confirmar: bool = False, _staff=Depends(require_staff)):
    from fotos_cuadradas import revertir
    if not confirmar:
        return {"confirmado": False, "aviso": "con confirmar=true regresa las fotos a las originales"}
    return revertir()


@router.post("/limpiar-vista")
def limpiar_vista(archivo: UploadFile = File(...), sombra: bool = True, _staff=Depends(require_staff)):
    """Limpia una foto (fondo blanco, zapato centrado 2000x2000) y la DEVUELVE para que el panel la muestre ANTES de subirla;
    no guarda nada. Si la foto no se presta, 422 con el motivo."""
    contenido = archivo.file.read()
    try:
        from limpiar_foto import limpiar_foto
        return Response(content=limpiar_foto(contenido, lado=2000, ocupa=0.90, sombra=sombra), media_type="image/jpeg")
    except Exception as e:
        return JSONResponse(status_code=422, content={"motivo": str(e)[:160]})


@router.post("/videos/subir")
def subir_video_endpoint(archivo: UploadFile = File(...), carpeta: str = "productos_video", _staff=Depends(require_staff)):
    contenido = archivo.file.read()
    resultado = subir_video(contenido, carpeta)
    return resultado


@router.post("/upload-temp")
def upload_temp(archivo: UploadFile = File(None), file: UploadFile = File(None), _staff=Depends(require_staff)):
    """Sube cualquier archivo (imagen, video, PDF) para enviar por WhatsApp.
    PDFs van a Supabase Storage; imágenes/videos a Cloudinary."""
    try:
        upload = archivo or file
        if not upload:
            return JSONResponse(status_code=422, content={"error": "Se requiere un archivo (campo 'archivo' o 'file')"})
        contenido = upload.file.read()
        content_type = upload.content_type or ""
        archivo = upload

        if content_type.startswith("video/"):
            # WhatsApp solo acepta mp4 H.264 + AAC "normal": los celulares graban HEVC (H.265) y el grabador del navegador saca mp4 fragmentado,
            # y ambos los rechaza (códigos 131053). Cloudinary lo reconvierte al subirlo (síncrono) y se manda esa versión.
            resultado = cloudinary.uploader.upload(
                contenido,
                folder="wa_media",
                resource_type="video",
                eager=[{"format": "mp4", "video_codec": "h264:main:3.1", "audio_codec": "aac",
                        "width": 720, "crop": "limit", "quality": "auto:good"}],
                eager_async=False,
            )
            url = resultado.get("secure_url", "")
            if not url:
                return JSONResponse(status_code=500, content={"error": "Cloudinary no devolvió URL"})
            try:
                eager_url = ((resultado.get("eager") or [{}])[0]).get("secure_url", "")
                if eager_url:
                    url = eager_url
                else:
                    print("[upload-temp] Cloudinary no devolvió la versión convertida del video; se manda el original")
            except Exception as e_eager:
                print(f"[upload-temp] eager video: {e_eager}")
            return {"url": url, "public_url": url, "public_id": resultado.get("public_id", "")}

        elif content_type == "application/pdf" or archivo.filename.lower().endswith(".pdf"):
            import uuid
            safe_name = archivo.filename.replace(" ", "_")
            # Cada envío lleva una dirección propia: antes dos PDFs con el mismo nombre (p. ej. el catálogo sin precios y luego el de precios,
            # el mismo día) se subían a la MISMA dirección, se pisaban, y WhatsApp/la caché seguían entregando el primero.
            guardado = f"{uuid.uuid4().hex[:10]}_{safe_name}"
            url = _subir_pdf_supabase(contenido, guardado)
            return {"url": url, "public_url": url, "public_id": guardado}

        else:
            resultado = cloudinary.uploader.upload(
                contenido,
                folder="wa_media",
                transformation=[{"quality": "auto"}, {"fetch_format": "auto"}]
            )
            url = resultado.get("secure_url", "")
            if not url:
                return JSONResponse(status_code=500, content={"error": "Cloudinary no devolvió URL"})
            return {"url": url, "public_url": url, "public_id": resultado.get("public_id", "")}

    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.get("/pdf-viewer")
def pdf_viewer(url: str):
    """Proxy para PDFs de Cloudinary con fallback a Google Docs Viewer (URLs legacy)."""
    if not url.startswith("https://res.cloudinary.com/"):
        return JSONResponse(status_code=400, content={"error": "URL no permitida"})
    import requests as _req
    try:
        resp = _req.get(url, timeout=15, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/pdf,*/*;q=0.9"
        }, allow_redirects=True)
        resp.raise_for_status()
        return Response(
            content=resp.content,
            media_type="application/pdf",
            headers={"Content-Disposition": "inline", "Cache-Control": "max-age=3600"}
        )
    except Exception:
        return RedirectResponse(
            url=f"https://docs.google.com/viewer?url={_up.quote(url, safe='')}",
            status_code=302
        )


@router.delete("/{public_id:path}")
def eliminar(public_id: str, _staff=Depends(require_staff)):
    return eliminar_imagen(public_id)

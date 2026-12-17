# -*- coding: utf-8 -*-
"""
Router de correo corporativo.

Todo el envío de emails del ERP pasa por email_utils.enviar_email() (ZeptoMail,
API HTTP de Zoho — ya no hay Resend ni SMTP). Ese mismo módulo guarda un registro de cada
intento en la tabla `emails_enviados`; este router solo expone esa tabla al
panel para que se puedan ver los correos enviados (algo que antes no se podía
verificar ni en el proveedor ni en el panel).
"""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from database import supabase_get, supabase_get_all
from security import limiter
from email_utils import diagnostico_smtp, enviar_email, email_contacto_web, NEGOCIO_EMAIL
import zoho_mail

router = APIRouter(prefix="/emails", tags=["Correo corporativo"])


@router.post("/contacto-web")
@limiter.limit("5/minute")
def contacto_web(request: Request, body: dict):
    """Formulario publico de contacto del sitio -- SIEMPRE manda al correo del
    negocio (NEGOCIO_EMAIL), el visitante nunca controla el destinatario."""
    nombre  = (body.get("nombre") or "").strip()[:120]
    correo  = (body.get("correo") or "").strip()[:200]
    mensaje = (body.get("mensaje") or "").strip()[:3000]
    if not nombre or not mensaje:
        return JSONResponse(status_code=400, content={"error": "Falta nombre o mensaje"})
    if not correo or "@" not in correo:
        return JSONResponse(status_code=400, content={"error": "Correo inválido"})

    asunto, html = email_contacto_web(nombre, correo, mensaje)
    ok = enviar_email(NEGOCIO_EMAIL, asunto, html, tipo="contacto_web", reply_to=correo)
    if not ok:
        return JSONResponse(status_code=502, content={"error": "No se pudo enviar el mensaje, intenta de nuevo"})
    return {"ok": True}


@router.post("/prueba")
def enviar_prueba(body: dict):
    """Manda un correo de prueba desde el panel, para confirmar que ZeptoMail
    de verdad está funcionando sin tener que esperar un flujo real."""
    destino = (body.get("destino") or "").strip()
    if not destino or "@" not in destino:
        return JSONResponse(status_code=400, content={"error": "Correo inválido"})
    ok = enviar_email(
        destino,
        "Correo de prueba — Zapatillas May",
        """
        <div style="font-family:Arial,sans-serif;max-width:420px;margin:0 auto;padding:28px">
          <h2 style="color:#0A0A0A">✅ ¡Funciona!</h2>
          <p style="color:#555;font-size:0.9rem;line-height:1.6">
            Este es un correo de prueba enviado desde el panel de administración
            para confirmar que el correo corporativo está configurado correctamente.
          </p>
        </div>""",
        tipo="prueba_panel",
    )
    diag = diagnostico_smtp()
    if not ok:
        return {"ok": False, "error": "El envío falló — revisa el historial para el detalle del error.", "smtp": diag}
    return {"ok": True, "smtp": diag}


@router.get("/historial")
def historial(limit: int = 100, tipo: str = "", q: str = ""):
    """Lista los correos enviados, más reciente primero. Filtros opcionales:
    tipo (categoría del correo) y q (busca en destinatario/asunto)."""
    try:
        filtro = f"emails_enviados?order=created_at.desc&limit={min(limit, 500)}&select=id,destinatario,asunto,exito,error,proveedor,tipo,bcc,created_at"
        if tipo:
            filtro += f"&tipo=eq.{tipo}"
        if q:
            q_like = q.replace(" ", "*")
            filtro += f"&or=(destinatario.ilike.*{q_like}*,asunto.ilike.*{q_like}*)"
        return supabase_get_all(filtro)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


# Correos pensados para el cliente: si uno falla, el panel avisa "no enviado" (los internos no se incluyen)
_TIPOS_CLIENTE = {
    "pedido_confirmado": "Confirmación de pedido", "pedido_enviado": "Aviso de envío",
    "pedido_pendiente_spei": "Pago pendiente", "carrito_abandonado": "Recordatorio de carrito",
    "mayorista_bienvenida": "Bienvenida mayorista",
}


@router.get("/fallidos")
def fallidos(dias: int = 7, tipos: str = ""):
    """Correos a clientes que NO se pudieron enviar en los últimos `dias` días. Si a la misma dirección se le mandó
    después un correo del mismo tipo con éxito, el fallo ya no cuenta (se resolvió). Para el aviso "no enviado" del panel."""
    try:
        import datetime as _d
        desde = (_d.datetime.now(_d.timezone.utc) - _d.timedelta(days=max(1, min(dias, 60)))).isoformat().replace("+00:00", "Z")
        pedidos_tipos = [t for t in (x.strip() for x in tipos.split(",")) if t in _TIPOS_CLIENTE] or list(_TIPOS_CLIENTE)
        filas = supabase_get_all(
            f"emails_enviados?tipo=in.({','.join(pedidos_tipos)})&created_at=gte.{desde}&order=created_at.desc"
            f"&select=destinatario,tipo,asunto,exito,error,created_at"
        ) or []
        resueltos = set()
        salida = []
        for f in filas:   # más reciente primero: si ya vimos un éxito posterior, el fallo viejo se descarta
            clave = ((f.get("destinatario") or "").strip().lower(), f.get("tipo"))
            if f.get("exito"):
                resueltos.add(clave)
            elif clave not in resueltos:
                salida.append({
                    "destinatario": clave[0], "tipo": f.get("tipo"), "nombre": _TIPOS_CLIENTE.get(f.get("tipo"), f.get("tipo")),
                    "asunto": f.get("asunto"), "error": (f.get("error") or "")[:200], "created_at": f.get("created_at"),
                })
                resueltos.add(clave)   # un solo aviso por destinatario y tipo
        return {"total": len(salida), "dias": dias, "fallidos": salida}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.get("/{email_id}")
def detalle(email_id: str):
    """Detalle completo de un correo, incluye el HTML (para verlo tal cual se mandó)."""
    try:
        rows = supabase_get(f"emails_enviados?id=eq.{email_id}&select=*")
        if not rows:
            return JSONResponse(status_code=404, content={"error": "No encontrado"})
        return rows[0]
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.get("/diagnostico/estado")
def diagnostico():
    """Estado de la configuración de ZeptoMail — para saber sin adivinar
    si el correo corporativo está listo o le faltan variables en Railway."""
    return diagnostico_smtp()


# ─── Buzón real (Zoho Mail API) — recibidos y enviados ────────────────────

@router.get("/buzon/diagnostico")
def buzon_diagnostico():
    return zoho_mail.diagnostico()


@router.get("/buzon/inbox")
def buzon_inbox(limit: int = 30, start: int = 1):
    try:
        return {"mensajes": zoho_mail.listar_mensajes("Inbox", limit, start)}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.get("/buzon/no-leidos")
def buzon_no_leidos():
    try:
        return {"count": zoho_mail.contar_no_leidos()}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.get("/buzon/enviados")
def buzon_enviados(limit: int = 30, start: int = 1):
    try:
        return {"mensajes": zoho_mail.listar_mensajes("Sent", limit, start)}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.get("/buzon/mensaje/{folder_id}/{message_id}")
def buzon_mensaje(folder_id: str, message_id: str, request: Request):
    try:
        # Railway termina TLS en su borde y reenvía por HTTP plano al contenedor,
        # así que request.base_url reporta "http://" aunque el panel (https) esté
        # cargando este proxy -- forzar el esquema real via X-Forwarded-Proto evita
        # que el <img> quede como mixed content.
        base_url = str(request.base_url)
        proto = request.headers.get("x-forwarded-proto")
        if proto:
            base_url = base_url.replace("http://", f"{proto}://", 1)
        resultado = zoho_mail.obtener_contenido(message_id, folder_id, base_url)
        try:
            zoho_mail.marcar_visto(message_id)
        except Exception:
            pass  # que un fallo aquí no impida ver el correo
        return resultado
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.get("/buzon/adjunto/{folder_id}/{message_id}/{attachment_id}")
def buzon_adjunto(folder_id: str, message_id: str, attachment_id: str):
    """Proxy de adjuntos (inline o archivo aparte) de un correo del buzón — ver
    obtener_contenido() y _reescribir_imagenes()."""
    try:
        contenido, content_type = zoho_mail.descargar_adjunto(folder_id, message_id, attachment_id)
        return Response(content=contenido, media_type=content_type)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.post("/buzon/enviar")
def buzon_enviar(body: dict):
    """Redacta y manda un correo real desde contacto@zapatillasmay.mx (o responde
    un mensaje del inbox si se pasa responder_a)."""
    para = (body.get("para") or "").strip()
    asunto = (body.get("asunto") or "(sin asunto)").strip()
    html = body.get("html") or ""
    cc = (body.get("cc") or "").strip()
    responder_a = (body.get("responder_a") or "").strip()
    # Si llega el texto plano, se arma con la plantilla de la marca y la firma de quien lo manda
    texto = (body.get("texto") or "").strip()
    if texto:
        from email_utils import email_redactado
        html = email_redactado(texto, body.get("firma_nombre") or "", body.get("firma_cargo") or "")
    if not para or "@" not in para:
        return JSONResponse(status_code=400, content={"error": "Destinatario inválido"})
    if not html.strip():
        return JSONResponse(status_code=400, content={"error": "El cuerpo del correo está vacío"})
    try:
        resultado = zoho_mail.enviar_correo(para, asunto, html, cc, responder_a)
        return {"ok": True, "resultado": resultado}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

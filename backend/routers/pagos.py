from fastapi import APIRouter, Request, Depends
from fastapi.responses import JSONResponse
from database import supabase_get, supabase_patch, supabase_post, inventario_ajustar
from telefonos import a_e164_mx
from cache import cache_get, cache_set, TTL_PUBLICO
from security import require_staff, require_admin
import mercadopago
import os
import hashlib
import hmac
import re
import time
import urllib.request
import json
from dotenv import load_dotenv
from email_utils import (
    enviar_email,
    email_pedido_confirmado,
    email_pedido_pendiente_spei,
    email_nuevo_pedido_negocio,
    NEGOCIO_EMAIL,
)

load_dotenv()

router = APIRouter(prefix="/pagos", tags=["Pagos"])

sdk = mercadopago.SDK(os.getenv("MP_ACCESS_TOKEN"))

# Credenciales de PRUEBA (Checkout Bricks embebido). Si no están, el modo test
# simplemente no funciona y se usa producción.
MP_ACCESS_TOKEN_TEST = os.getenv("MP_ACCESS_TOKEN_TEST", "")
MP_PUBLIC_KEY        = os.getenv("MP_PUBLIC_KEY", "")
MP_PUBLIC_KEY_TEST   = os.getenv("MP_PUBLIC_KEY_TEST", "")
sdk_test = mercadopago.SDK(MP_ACCESS_TOKEN_TEST) if MP_ACCESS_TOKEN_TEST else None


def _sdk(test=False):
    """SDK de MP: el de prueba si test=True y existe, si no el de producción."""
    return sdk_test if (test and sdk_test) else sdk


def _public_key(test=False):
    return MP_PUBLIC_KEY_TEST if (test and MP_PUBLIC_KEY_TEST) else MP_PUBLIC_KEY

META_PIXEL_ID = os.getenv("META_PIXEL_ID")
META_ACCESS_TOKEN = os.getenv("META_ACCESS_TOKEN")
MP_WEBHOOK_SECRET = os.getenv("MP_WEBHOOK_SECRET", "")


def hash_data(value):
    if not value:
        return None
    return hashlib.sha256(value.strip().lower().encode()).hexdigest()


def _validar_firma_mp(request_body: bytes, headers: dict) -> bool:
    """
    Valida la firma HMAC-SHA256 del webhook de Mercado Pago.
    Retorna True si la firma es válida o si no hay secret configurado (modo dev).
    """
    if not MP_WEBHOOK_SECRET:
        return True  # Sin secret: permitir (para desarrollo; en producción siempre configurar)

    signature_header = headers.get("x-signature", "")
    request_id = headers.get("x-request-id", "")

    # Parsear ts y v1 del header x-signature
    ts = ""
    v1 = ""
    for part in signature_header.split(","):
        k, _, v = part.partition("=")
        if k.strip() == "ts":
            ts = v.strip()
        elif k.strip() == "v1":
            v1 = v.strip()

    if not ts or not v1:
        return False

    # El manifest que firma MP: id:{data_id};request-id:{x-request-id};ts:{ts};
    try:
        body_json = json.loads(request_body)
        data_id = str(body_json.get("data", {}).get("id", ""))
    except Exception:
        return False

    manifest = f"id:{data_id};request-id:{request_id};ts:{ts};"
    expected = hmac.new(MP_WEBHOOK_SECRET.encode(), manifest.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, v1)


def enviar_ga4_purchase(pedido, payment):
    """Envía el evento purchase a GA4 vía Measurement Protocol (server-side).
    Captura compras que no pasan por la página de éxito (OXXO/SPEI, links de pago
    pendientes, etc.). Usa el id de pago de MP como transaction_id, igual que el
    evento del navegador, para que GA4 deduplique los pagos con tarjeta."""
    measurement_id = os.getenv("GA4_MEASUREMENT_ID", "G-QX8MK3D4RY")
    api_secret = os.getenv("GA4_API_SECRET", "")
    if not api_secret:
        return  # sin secreto configurado → no-op (no rompe nada)
    try:
        pedido_id = pedido.get("id", "")
        payment_id = str((payment or {}).get("id") or pedido_id)
        total = float(pedido.get("total") or 0)
        items_pedido = pedido.get("pedido_items", []) or []
        ga_items = []
        for it in items_pedido:
            ga_items.append({
                "item_id": str(it.get("variante_id") or it.get("sku") or it.get("id") or ""),
                "item_name": it.get("nombre_producto") or it.get("nombre") or "Calzado",
                "quantity": int(it.get("cantidad") or 1),
                "price": float(it.get("precio_unitario") or it.get("precio") or 0),
            })
        if not ga_items:
            ga_items = [{"item_name": "Pedido", "quantity": 1, "price": total}]
        # client_id: el real de GA si se guardó, si no uno estable derivado del pedido
        client_id = pedido.get("ga_client_id") or f"{pedido_id}.0"
        params = {
            "transaction_id": payment_id,
            "currency": "MXN",
            "value": total,
            "items": ga_items,
            # Sin session_id y engagement_time_msec GA4 deja la compra en «Sin asignar»; con ellos la une a la sesión original.
            "engagement_time_msec": 100,
        }
        sid = str(pedido.get("ga_session_id") or "").strip()
        if sid.isdigit():
            params["session_id"] = int(sid)
        # Fuente de la campaña guardada en el pedido (utm / gclid) para que no se pierda si la sesión ya expiró
        if pedido.get("utm_source"):
            params["campaign_source"] = pedido["utm_source"]
        if pedido.get("utm_medium"):
            params["campaign_medium"] = pedido["utm_medium"]
        if pedido.get("utm_campaign"):
            params["campaign"] = pedido["utm_campaign"]
        # Pedidos del portal de mayoreo: no pasan por la tienda, no traen sesión ni campaña y GA4 los dejaba en «Unassigned».
        # Se etiquetan con un origen propio (medio «referral» para que caigan en el canal Referral, no en Unassigned).
        if pedido.get("canal") == "portal_mayoreo" and not params.get("campaign_source") and "session_id" not in params:
            params["campaign_source"] = "portal_mayoreo"
            params["campaign_medium"] = "referral"
        body = {
            "client_id": client_id,
            "events": [{"name": "purchase", "params": params}],
        }
        url = f"https://www.google-analytics.com/mp/collect?measurement_id={measurement_id}&api_secret={api_secret}"
        req = urllib.request.Request(
            url, data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=8) as r:
            r.read()
    except Exception as e:
        print(f"[ga4] Error enviando purchase: {e}")


def _tel_meta(t) -> str:
    """Teléfono como lo pide Meta: solo dígitos con lada de país (52 + 10 dígitos)."""
    try:
        return a_e164_mx(t)
    except Exception:
        return re.sub(r"\D", "", str(t or ""))


def _atribucion_por_telefono(telefono) -> dict:
    """Datos del clic del anuncio (fbc, fbp, IP, navegador) de quien escribió por WhatsApp desde el sitio. El botón de WhatsApp del sitio deja en el
    mensaje un código corto «(ref: pagina | fuente | CODIGO)» y el sitio guardó esos datos con ese código (tabla atribucion_meta)."""
    try:
        d10 = re.sub(r"\D", "", str(telefono or ""))[-10:]
        if len(d10) < 10:
            return {}
        chats = supabase_get(f"chats_control?telefono=like.*{d10}&select=origen&limit=3") or []
        for c in chats:
            m = re.search(r"\|\s*([A-Z0-9]{4,12})\s*$", str(c.get("origen") or "").strip())
            if m:
                filas = supabase_get(f"atribucion_meta?codigo=eq.{m.group(1)}&select=fbc,fbp,fbclid,client_ip_address,client_user_agent&limit=1") or []
                if filas:
                    return filas[0]
    except Exception as e:
        print(f"[CAPI] no se pudo leer la atribución del chat: {e}")
    return {}


def enviar_evento_meta(event_name, pedido, payment):
    """Manda el evento de compra a Meta (API de conversiones). Devuelve True si Meta lo aceptó."""
    if not META_PIXEL_ID or not META_ACCESS_TOKEN:
        return False
    try:
        total = float(pedido.get("total", 0))
        es_whatsapp = pedido.get("canal") == "whatsapp"
        if es_whatsapp:
            # Compra que se cerró por WhatsApp: no hay navegador, así que se recuperan los datos del clic del anuncio guardados al tocar el botón del sitio
            _at = _atribucion_por_telefono(pedido.get("telefono_cliente"))
            pedido = {**pedido, **{k: v for k, v in _at.items() if v and not pedido.get(k)}}
        email = pedido.get("email_cliente", "")
        telefono = pedido.get("telefono_cliente", "")
        nombre = pedido.get("nombre_cliente", "")
        pedido_id = pedido.get("id", "")
        cliente_id = str(pedido.get("cliente_id", ""))
        items = pedido.get("pedido_items", [])

        # Datos de ubicación del cliente
        ciudad = pedido.get("ciudad_cliente", "")
        estado = pedido.get("estado_cliente", "")
        cp = pedido.get("cp_cliente", "")

        # Parámetros de rastreo del navegador (enviados por el frontend al crear el pedido)
        fbc = pedido.get("fbc", "")   # cookie _fbc de Meta
        fbp = pedido.get("fbp", "")   # cookie _fbp de Meta
        client_ip = pedido.get("client_ip_address", "")
        user_agent = pedido.get("client_user_agent", "")
        # Si no hay cookie _fbc pero sí el fbclid del clic del anuncio, construimos
        # el fbc en formato Meta (fb.1.<ms>.<fbclid>) para mejorar la cobertura de fbc.
        if not fbc:
            fbclid = pedido.get("fbclid", "")
            if fbclid:
                fbc = f"fb.1.{int(time.time() * 1000)}.{fbclid}"

        nombre_parts = nombre.strip().split(" ", 1)
        fn = nombre_parts[0] if nombre_parts else ""
        ln = nombre_parts[1] if len(nombre_parts) > 1 else ""

        # IDs de producto en el mismo formato que el navegador y el catálogo (item_group_id = SKU del modelo, content_type product_group)
        _sku_por_var = {}
        try:
            _vids = [str(i.get("variante_id")) for i in items if i.get("variante_id")]
            if _vids:
                for _v in supabase_get(f"variantes?id=in.({','.join(_vids)})&select=id,productos(sku_interno)") or []:
                    _sku_por_var[str(_v.get("id"))] = ((_v.get("productos") or {}).get("sku_interno") or "")
        except Exception as _e:
            print(f"[CAPI] no se pudo resolver SKU de variantes: {_e}")
        contents = [
            {
                "id": _sku_por_var.get(str(item.get("variante_id")), "") or item.get("variante_id", ""),
                "quantity": item.get("cantidad", 1),
                "item_price": float(item.get("precio_unitario", 0))
            }
            for item in items
        ]

        user_data = {
            "em": [hash_data(email)] if email else [],
            "ph": [hash_data(_tel_meta(telefono))] if telefono else [],
            "fn": [hash_data(fn)] if fn else [],
            "ln": [hash_data(ln)] if ln else [],
            "country": [hash_data("mx")],  # siempre México
        }
        # Parámetros opcionales que suben el match quality score
        if cliente_id:
            user_data["external_id"] = [hash_data(cliente_id)]
        if ciudad:
            user_data["ct"] = [hash_data(ciudad.lower().strip())]
        if estado:
            user_data["st"] = [hash_data(estado.lower().strip())]
        if cp:
            user_data["zp"] = [hash_data(cp.strip())]
        if fbc:
            user_data["fbc"] = fbc        # NO se hashea
        if fbp:
            user_data["fbp"] = fbp        # NO se hashea
        if client_ip:
            user_data["client_ip_address"] = client_ip   # NO se hashea
        if user_agent:
            user_data["client_user_agent"] = user_agent  # NO se hashea

        payload = {
            "data": [
                {
                    "event_name": event_name,
                    "event_time": int(time.time()),
                    "event_id": f"{pedido_id}-{event_name}",
                    "action_source": "chat" if es_whatsapp else "website",
                    "user_data": user_data,
                    "custom_data": {
                        "currency": "MXN",
                        "value": total,
                        "contents": contents,
                        "content_type": "product_group",
                        "order_id": pedido_id,
                        "num_items": sum(i.get("cantidad", 1) for i in items)
                    }
                }
            ]
        }

        # Token como header Authorization, no en la URL
        url = f"https://graph.facebook.com/v21.0/{META_PIXEL_ID}/events"
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url, data=data,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {META_ACCESS_TOKEN}",
            },
            method="POST"
        )
        urllib.request.urlopen(req, timeout=10)
        print(f"[CAPI] Evento {event_name} enviado OK para pedido {pedido.get('id')}")
        return True

    except Exception as e:
        print(f"[CAPI] Error enviando evento {event_name}: {e}")
        return False


_STATUS_COMPRA_WA = ("pagado", "confirmado", "enviado", "entregado")


def enviar_compra_whatsapp_meta(pedido_id: str) -> bool:
    """Pedido de WhatsApp cerrado por el personal (transferencia SPEI, depósito, pedido capturado a mano...): avisa a Meta de la compra, UNA sola vez
    por pedido. Si el pago ya entró por Mercado Pago el aviso salió en el webhook y no se repite. Nunca lanza excepción."""
    try:
        filas = supabase_get(f"pedidos?id=eq.{pedido_id}&select=*,pedido_items(variante_id,cantidad,precio_unitario)&limit=1") or []
        if not filas:
            return False
        p = filas[0]
        if p.get("canal") != "whatsapp" or p.get("meta_purchase_enviado_at") or p.get("status") not in _STATUS_COMPRA_WA:
            return False
        if not enviar_evento_meta("Purchase", p, None):
            return False
        import datetime as _dt
        supabase_patch(f"pedidos?id=eq.{pedido_id}", {"meta_purchase_enviado_at": _dt.datetime.now(_dt.timezone.utc).isoformat()})
        return True
    except Exception as e:
        print(f"[CAPI] compra por WhatsApp no enviada ({pedido_id}): {e}")
        return False


@router.post("/meta/atribucion")
def meta_atribucion(body: dict, request: Request):
    """Lo llama el sitio cuando alguien toca un botón de WhatsApp: guarda los datos del clic del anuncio con el código corto que viaja en el
    mensaje. Si después esa persona compra por WhatsApp, la compra se le avisa a Meta CON el anuncio que la trajo."""
    try:
        codigo = re.sub(r"[^A-Za-z0-9]", "", str(body.get("codigo") or "")).upper()[:12]
        if len(codigo) < 4:
            return {"ok": False}
        ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
              or request.headers.get("x-real-ip", "") or (request.client.host if request.client else ""))
        fbclid = str(body.get("fbclid") or "")[:300]
        fbc = str(body.get("fbc") or "")[:300]
        if not fbc and fbclid:
            fbc = f"fb.1.{int(time.time() * 1000)}.{fbclid}"
        fila = {"codigo": codigo, "fbc": fbc or None, "fbp": str(body.get("fbp") or "")[:300] or None, "fbclid": fbclid or None,
                "client_ip_address": ip[:60] or None, "client_user_agent": (str(body.get("user_agent") or "") or request.headers.get("user-agent", ""))[:400] or None,
                "utm_source": str(body.get("utm_source") or "")[:120] or None, "utm_medium": str(body.get("utm_medium") or "")[:120] or None,
                "utm_campaign": str(body.get("utm_campaign") or "")[:200] or None, "pagina": str(body.get("pagina") or "")[:200] or None}
        supabase_post("atribucion_meta", fila)
        return {"ok": True}
    except Exception as e:
        print(f"[CAPI] atribución no guardada: {e}")
        return {"ok": False}


_CK_EVENTOS = {
    "paso_contacto", "paso_direccion", "paso_pago", "validacion", "pedido_creado", "pedido_error",
    "pago_pantalla_lista", "pago_demora", "pago_brick_error", "pago_rechazado", "pago_aprobado",
    "pago_pendiente", "pago_respaldo", "salio",
}


@router.post("/checkout-evento")
def checkout_evento(body: dict, request: Request):
    """Bitacora anonima del embudo de compra (en que paso se queda la gente y por que falla un pago).
    Sin datos personales: solo un id de sesion al azar, el paso, un motivo corto y el metodo. Nunca lanza."""
    try:
        ev = str(body.get("evento", ""))[:40]
        if ev not in _CK_EVENTOS:
            return {"ok": False}
        sid = str(body.get("sid", ""))[:40]
        # tope por sesion: evita que alguien llene la tabla
        clave = f"ck_{sid or (request.client.host if request.client else 'x')}"
        n = int(cache_get(clave) or 0)
        if n >= 60:
            return {"ok": False}
        cache_set(clave, n + 1, ttl=3600)
        try:
            paso = int(body.get("paso") or 0)
        except (TypeError, ValueError):
            paso = 0
        try:
            total = float(body.get("total") or 0)
        except (TypeError, ValueError):
            total = 0.0
        supabase_post("checkout_eventos", {
            "sid": sid or None,
            "evento": ev,
            "paso": paso,
            "detalle": str(body.get("detalle", ""))[:200] or None,
            "metodo": str(body.get("metodo", ""))[:30] or None,
            "total": total or None,
            "dispositivo": str(body.get("dispositivo", ""))[:12] or None,
            "utm_source": str(body.get("utm_source", ""))[:40] or None,
            "pedido_id": str(body.get("pedido_id", ""))[:40] or None,
        })
        return {"ok": True}
    except Exception as e:
        print(f"[checkout-evento] no guardado: {e}")
        return {"ok": False}


@router.post("/meta/evento")
def meta_evento_frontend(body: dict, request: Request):
    """
    Recibe eventos del frontend (AddToCart, ViewContent, InitiateCheckout, etc.)
    y los reenvía a Meta CAPI con la IP real del cliente extraída del request.
    El frontend ya no puede conocer su propia IP — el backend la añade aquí.
    """
    if not META_PIXEL_ID or not META_ACCESS_TOKEN:
        return JSONResponse({"ok": False, "error": "Meta CAPI no configurado"})

    try:
        event_name       = body.get("event_name", "")
        event_source_url = body.get("event_source_url", "")
        event_id         = body.get("event_id", f"{event_name}-{int(time.time())}")
        value            = float(body.get("value", 0))
        currency         = body.get("currency", "MXN")
        content_ids      = body.get("content_ids", [])
        content_name     = body.get("content_name", "")
        content_type     = body.get("content_type", "product")
        num_items        = int(body.get("num_items", 1))

        # Datos de usuario del frontend
        fbc          = body.get("fbc", "")
        fbp          = body.get("fbp", "")
        user_agent   = body.get("client_user_agent", "")
        email        = body.get("email", "")
        telefono     = body.get("telefono", "")
        nombre       = body.get("nombre", "")
        cliente_id   = body.get("cliente_id", "")
        fbclid       = body.get("fbclid", "")

        # Construir fbc desde fbclid si no hay cookie _fbc
        if not fbc and fbclid:
            fbc = f"fb.1.{int(time.time() * 1000)}.{fbclid}"

        # IP real — el frontend no puede saber la suya; la obtenemos del request
        client_ip = (
            request.headers.get("x-forwarded-for", "").split(",")[0].strip()
            or request.headers.get("x-real-ip", "")
            or (request.client.host if request.client else "")
        )

        nombre_parts = nombre.strip().split(" ", 1)
        fn = nombre_parts[0] if nombre_parts else ""
        ln = nombre_parts[1] if len(nombre_parts) > 1 else ""

        user_data: dict = {
            "country": [hash_data("mx")],
        }
        if email:
            user_data["em"] = [hash_data(email)]
        if telefono:
            user_data["ph"] = [hash_data(telefono)]
        if fn:
            user_data["fn"] = [hash_data(fn)]
        if ln:
            user_data["ln"] = [hash_data(ln)]
        if cliente_id:
            user_data["external_id"] = [hash_data(str(cliente_id))]
        if fbc:
            user_data["fbc"] = fbc
        if fbp:
            user_data["fbp"] = fbp
        if client_ip:
            user_data["client_ip_address"] = client_ip
        if user_agent:
            user_data["client_user_agent"] = user_agent

        payload = {
            "data": [{
                "event_name": event_name,
                "event_time": int(time.time()),
                "event_id": event_id,
                "event_source_url": event_source_url,
                "action_source": "website",
                "user_data": user_data,
                "custom_data": {
                    "currency": currency,
                    "value": value,
                    "content_ids": content_ids,
                    "content_name": content_name,
                    "content_type": content_type,
                    "num_items": num_items,
                }
            }]
        }

        url = f"https://graph.facebook.com/v21.0/{META_PIXEL_ID}/events"
        req_obj = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {META_ACCESS_TOKEN}",
            },
            method="POST"
        )
        urllib.request.urlopen(req_obj)
        print(f"[CAPI] {event_name} enviado desde frontend OK")
        return JSONResponse({"ok": True})

    except Exception as e:
        print(f"[CAPI] Error evento frontend {body.get('event_name')}: {e}")
        return JSONResponse({"ok": False, "error": str(e)})


def _confirmar_pago_whatsapp(pedido: dict):
    try:
        telefono = pedido.get("telefono_cliente", "")
        if not telefono:
            return
        if pedido.get("canal") != "whatsapp":
            return
        wa_token = os.getenv("WHATSAPP_TOKEN", "")
        phone_id = os.getenv("WHATSAPP_PHONE_ID", "")
        if not wa_token or not phone_id:
            return
        nombre = (pedido.get("nombre_cliente") or "").split()[0] or "Clienta"
        total = pedido.get("total", 0)
        notas = pedido.get("notas", "tu pedido")
        tel = a_e164_mx(telefono)
        mensaje = (
            f"✅ *¡Pago confirmado, {nombre}!*\n\n"
            f"Recibimos tu pago de *${total:.0f} MXN* 🎉\n"
            f"📦 {notas.replace('Pedido WhatsApp | ', '')}\n\n"
            f"_Procesamos tu pedido en las próximas 24hrs y te mandamos tu número de rastreo_ 🚚"
        )
        body = json.dumps({
            "messaging_product": "whatsapp",
            "to": tel,
            "type": "text",
            "text": {"body": mensaje}
        }).encode("utf-8")
        req = urllib.request.Request(
            f"https://graph.facebook.com/v25.0/{phone_id}/messages",
            data=body,
            headers={"Authorization": f"Bearer {wa_token}", "Content-Type": "application/json"},
            method="POST"
        )
        urllib.request.urlopen(req)
    except Exception:
        pass


def _precio_piso_producto(producto_id):
    """
    Devuelve el precio MÁS BAJO legítimo del catálogo para un producto
    (el menor entre menudeo/mayoreo/corrida). Sirve como piso anti-fraude:
    nadie debería pagar menos que el precio más barato real del producto.
    Devuelve None si no se puede determinar (en ese caso NO se aplica clamp).
    """
    if not producto_id:
        return None
    ck = f"piso_{producto_id}"
    cached = cache_get(ck)
    if cached is not None:
        return cached
    try:
        prod = supabase_get(
            f"productos?id=eq.{producto_id}"
            "&select=precio_menudeo,precio_mayoreo,precio_mayoreo3,precio_mayoreo6,precio_corrida"
        )
        if not prod:
            return None
        p = prod[0]
        precios = []
        for k in ("precio_menudeo", "precio_mayoreo", "precio_mayoreo3", "precio_mayoreo6", "precio_corrida"):
            v = p.get(k)
            if v is not None:
                try:
                    fv = float(v)
                    if fv > 0:
                        precios.append(fv)
                except (TypeError, ValueError):
                    pass
        piso = min(precios) if precios else None
        if piso is not None:
            cache_set(ck, piso, TTL_PUBLICO)
        return piso
    except Exception:
        return None


def _construir_items_validados(pedido_id, items_cliente):
    """
    Construye la lista de ítems para Mercado Pago usando los precios REALES
    del pedido guardado en la BD, validados contra el catálogo. Si un precio
    viene por debajo del piso legítimo (manipulación), lo corrige al piso.

    A prueba de fallos: si algo no se puede leer/validar, devuelve None para
    que el llamador use el comportamiento original (nunca rompe el checkout).
    """
    try:
        db_items = supabase_get(
            f"pedido_items?pedido_id=eq.{pedido_id}"
            "&select=cantidad,precio_unitario,variante_id,variantes(producto_id,productos(nombre))"
        )
        if not db_items:
            return None

        construidos = []
        # Un "cambio" (devolución de un par a cambio de otro, ver /confirmar)
        # deja un renglón con cantidad NEGATIVA en pedido_items -- Mercado Pago
        # rechaza la preferencia completa si algún item trae quantity < 1
        # ("quantity invalid"), así que un carrito con cambio nunca podía
        # generar link de pago. En ese caso se manda un solo renglón con el
        # neto ya real (nuevos − crédito de lo devuelto) en vez de uno por
        # variante, que es justo lo que ya se le cobra al cliente.
        tiene_cambio = any(int(it.get("cantidad", 1) or 1) < 0 for it in db_items)
        if tiene_cambio:
            neto = sum(
                float(it.get("precio_unitario", 0) or 0) * int(it.get("cantidad", 1) or 1)
                for it in db_items
            )
            if neto > 0:
                construidos.append({
                    "title": "Pedido Zapatillas May (incluye cambio)",
                    "quantity": 1,
                    "unit_price": round(neto, 2),
                    "currency_id": "MXN",
                })
        else:
            for it in db_items:
                cant = int(it.get("cantidad", 1) or 1)
                precio = float(it.get("precio_unitario", 0) or 0)
                var = it.get("variantes") or {}
                # Nota: no aplicamos piso aquí porque precio_corrida puede ser estimado
                # (precio_menudeo - 100) cuando no está en catálogo, y quedaría
                # por debajo del piso calculado con otros tiers → MP cobra de más.
                nombre = "Producto"
                prod = var.get("productos") if isinstance(var, dict) else None
                if isinstance(prod, dict) and prod.get("nombre"):
                    nombre = str(prod["nombre"]).strip() or "Producto"
                construidos.append({
                    "title": nombre[:255],
                    "quantity": cant,
                    "unit_price": precio,
                    "currency_id": "MXN",
                })

        # Extras (envío, cargo adicional de empaque/consolidación, etc.): lo
        # que mande el cajero explícitamente en items_cliente -- no es vector
        # de fraude porque lo captura el staff desde el panel, no el cliente
        # final. Antes solo se reconocía un renglón cuyo nombre contuviera
        # "env" y se descartaba cualquier otro extra (ej. el cargo adicional
        # de Carritos nunca llegaba a Mercado Pago aunque se mostrara en el
        # total en pantalla).
        for it in (items_cliente or []):
            nombre_extra = (it.get("nombre") or "").strip()
            monto_extra = float(it.get("precio", 0) or 0)
            if nombre_extra and 0 < monto_extra <= 5000:
                construidos.append({
                    "title": nombre_extra[:255],
                    "quantity": 1,
                    "unit_price": monto_extra,
                    "currency_id": "MXN",
                })

        return construidos or None
    except Exception as e:
        print(f"[crear_preferencia] No se pudieron validar precios desde BD ({e}); uso items del cliente.")
        return None


def _crear_link_parcial(pedido_id: str, monto: float, saldo: float, cliente: dict):
    """Link de Mercado Pago por una PARTE del pedido (la clienta paga con 2+ tarjetas). La referencia lleva el prefijo «PARC-»: el webhook
    registra cada pago como anticipo del pedido y solo lo confirma cuando lo pagado ya cubre el total."""
    webhook_url = os.getenv("MP_WEBHOOK_URL", "")
    frontend_url = os.getenv("FRONTEND_URL", "https://zapatillasmay.mx")
    pref = {
        "items": [{"title": f"Pago parcial de tu pedido (${monto:,.0f} de ${saldo:,.0f} pendientes)", "quantity": 1,
                   "unit_price": round(monto, 2), "currency_id": "MXN"}],
        "payer": {"name": cliente.get("nombre", ""), "email": cliente.get("email") or "cliente@zapatillasmay.mx"},
        "external_reference": f"PARC-{pedido_id}",
        "back_urls": {"success": frontend_url + "/success", "failure": frontend_url + "/success", "pending": frontend_url + "/success"},
        "auto_return": "approved",
    }
    if webhook_url:
        pref["notification_url"] = webhook_url
    preference = sdk.preference().create(pref)["response"]
    if "id" not in preference:
        print(f"MP error response (parcial): {preference}")
        return JSONResponse(status_code=500, content={"error": str(preference.get("message", preference))})
    from datetime import datetime as _dt, timezone as _tz
    patch = {"mp_preference_id": preference["id"], "status": "checkout_iniciado", "link_pago_at": _dt.now(_tz.utc).isoformat()}
    try:
        supabase_patch(f"pedidos?id=eq.{pedido_id}", patch)
    except Exception as e_col:
        print(f"[link parcial] sin link_pago_at ({e_col})")
        patch.pop("link_pago_at", None)
        supabase_patch(f"pedidos?id=eq.{pedido_id}", patch)
    return {"preference_id": preference["id"], "init_point": preference["init_point"], "sandbox_init_point": preference["sandbox_init_point"],
            "parcial": True, "monto": round(monto, 2), "saldo_antes": round(saldo, 2)}


def _registrar_pago_parcial_mp(pedido_id: str, payment: dict, payment_id, forma: str) -> str:
    """Webhook de un pago hecho con un link PARCIAL. Lo guarda como anticipo del pedido (pedido_pagos, entra a caja con su fecha y forma de pago).
    Devuelve «completo» si con este pago ya se cubrió el total (el webhook sigue entonces con la confirmación normal), «parcial» si aún falta,
    o «duplicado»/«sin_pedido». Es idempotente: el mismo pago no se registra dos veces."""
    nota = f"MP-{payment_id}"
    if supabase_get(f"pedido_pagos?pedido_id=eq.{pedido_id}&nota=eq.{nota}&select=id"):
        return "duplicado"
    ped = supabase_get(f"pedidos?id=eq.{pedido_id}&select=id,status,total,anticipo,sucursal_id")
    if not ped:
        return "sin_pedido"
    p = ped[0]
    monto = round(float(payment.get("transaction_amount") or 0), 2)
    suc = p.get("sucursal_id")
    if not suc:
        s0 = supabase_get("sucursales?activa=eq.true&select=id&limit=1") or []
        suc = s0[0]["id"] if s0 else None
    forma_pp = "spei" if forma == "spei" else ("efectivo" if forma == "oxxo" else "tarjeta")
    supabase_post("pedido_pagos", {"pedido_id": pedido_id, "monto": monto, "forma_pago": forma_pp, "tipo": "anticipo",
                                   "nota": nota, "usuario": "MercadoPago", "sucursal_id": suc})
    pagado = round(sum(float(f.get("monto") or 0) for f in (supabase_get(
        f"pedido_pagos?pedido_id=eq.{pedido_id}&or=(tipo.is.null,tipo.neq.abono_credito)&select=monto") or [])), 2)
    supabase_patch(f"pedidos?id=eq.{pedido_id}", {"anticipo": pagado})
    total = float(p.get("total") or 0)
    try:
        supabase_post("pedido_historial", {"pedido_id": pedido_id, "accion": "anticipo",
                                           "detalle": f"+${monto:,.2f} (tarjeta, link de pago parcial)", "usuario": "MercadoPago"})
    except Exception as e_h:
        print(f"[pago parcial] historial: {e_h}")
    if p.get("status") in ("pagado", "enviado", "confirmado"):
        try:
            from routers.push import enviar_push as _ep
            _ep(titulo="⚠️ Pago extra en pedido ya pagado", cuerpo=f"Pedido {pedido_id[:8]}: llegaron ${monto:,.0f} por link parcial y ya estaba pagado",
                url="/?modulo=pedidos", sitio="panel")
        except Exception:
            pass
        return "duplicado"
    if pagado + 1 >= total:
        return "completo"
    try:
        from routers.push import enviar_push as _ep
        _ep(titulo="💳 Pago parcial recibido", cuerpo=f"Pedido {pedido_id[:8]}: pagó ${monto:,.0f}, faltan ${max(0.0, total - pagado):,.0f}",
            url="/?modulo=pedidos", sitio="panel")
    except Exception as e_push:
        print(f"[pago parcial] push: {e_push}")
    return "parcial"


@router.post("/link-cobro-libre")
def link_cobro_libre(datos: dict, _admin=Depends(require_admin)):
    """Link de Mercado Pago por un monto libre, SOLO administradores. No crea pedido, no toca inventario ni finanzas y no lleva
    notification_url: el negocio no se entera del pago por el ERP (lo ve en su cuenta de Mercado Pago). Sirve para cobrar
    adeudos anteriores al sistema. La referencia es un UUID nuevo sin pedido, así que aunque llegara algún aviso se ignora."""
    import uuid
    try:
        monto = round(float(datos.get("monto")), 2)
    except (TypeError, ValueError):
        return JSONResponse(status_code=400, content={"error": "Monto no válido"})
    if monto < 10 or monto > 100000:
        return JSONResponse(status_code=400, content={"error": "El monto debe estar entre $10 y $100,000"})
    concepto = re.sub(r"\s+", " ", str(datos.get("concepto") or "")).strip()[:120] or "Pago Zapatillas May"
    try:
        result = sdk.preference().create({
            "items": [{"title": concepto, "quantity": 1, "unit_price": monto, "currency_id": "MXN"}],
            "external_reference": str(uuid.uuid4()),
            "statement_descriptor": "ZAPATILLAS MAY",
        })
        pref = result.get("response") or {}
        if "init_point" not in pref:
            return JSONResponse(status_code=502, content={"error": str(pref.get("message") or pref)[:300]})
        return {"ok": True, "link": pref["init_point"], "monto": monto, "concepto": concepto, "preference_id": pref.get("id")}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)[:300]})


@router.post("/crear-preferencia")
def crear_preferencia(datos: dict):
    try:
        pedido_id = datos.get("pedido_id")
        items = datos.get("items", [])
        cliente = datos.get("cliente", {})

        # Solo se genera link de pago para pedidos que siguen por cobrarse. Antes cualquiera con el id de un pedido ya pagado
        # podía volver a pedir un link y el pedido regresaba a «checkout_iniciado» (perdía su estado de pagado).
        _ped_estado = supabase_get(f"pedidos?id=eq.{pedido_id}&select=status,total,anticipo") if pedido_id else []
        if not _ped_estado:
            return JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
        if _ped_estado[0].get("status") not in ("borrador", "apartado", "checkout_iniciado", "pendiente_pago"):
            return JSONResponse(status_code=409, content={"error": "Este pedido ya no está pendiente de pago"})
        _total_guardado = float(_ped_estado[0].get("total") or 0)

        # Link por una parte del pedido (pago con 2 tarjetas): «monto» = lo que cubre ESTE link
        if datos.get("monto") not in (None, ""):
            try:
                _monto_parcial = round(float(datos.get("monto")), 2)
            except (TypeError, ValueError):
                return JSONResponse(status_code=400, content={"error": "Monto no válido"})
            _saldo = round(_total_guardado - float(_ped_estado[0].get("anticipo") or 0), 2)
            if _saldo <= 0.5:
                return JSONResponse(status_code=400, content={"error": "Este pedido ya no tiene saldo por cobrar"})
            if _monto_parcial < 10:
                return JSONResponse(status_code=400, content={"error": "El monto mínimo de un link es $10"})
            if _monto_parcial > _saldo + 0.5:
                return JSONResponse(status_code=400, content={"error": f"El monto (${_monto_parcial:,.2f}) es mayor al saldo pendiente (${_saldo:,.2f})"})
            if _monto_parcial < _saldo - 0.5:
                return _crear_link_parcial(str(pedido_id), _monto_parcial, _saldo, cliente)
            # si el monto es todo el saldo, sigue el link normal (que ya cobra solo el saldo)

        webhook_url = os.getenv("MP_WEBHOOK_URL", "")
        frontend_url = os.getenv("FRONTEND_URL", "https://zapatillasmay.mx")

        # Precios validados contra el catálogo (anti-manipulación de precio).
        # Si no se puede validar, se usan los items del cliente (igual que antes).
        mp_items = _construir_items_validados(pedido_id, items)
        if not mp_items and _total_guardado > 0:
            # sin renglones guardados no hay con qué validar los precios del navegador: se cobra el TOTAL que el servidor ya guardó
            mp_items = [{"title": "Pedido Zapatillas May", "quantity": 1, "unit_price": round(_total_guardado, 2), "currency_id": "MXN"}]
        if not mp_items:
            mp_items = [
                {
                    "title": item.get("nombre", "Producto")[:255],
                    "quantity": int(item.get("cantidad", 1)),
                    "unit_price": float(item.get("precio", 0)),
                    "currency_id": "MXN"
                }
                for item in items
            ]

        # El envío y los extras venían del navegador: quien los omitía pagaba solo los productos. El total del pedido guardado
        # en la base manda: si lo que se cobraría es menos, la diferencia (envío) se agrega como renglón.
        try:
            _cobro = sum(float(i.get("unit_price") or 0) * int(i.get("quantity") or 1) for i in mp_items)
            _falta = round(_total_guardado - _cobro, 2)
            if 0.5 < _falta <= 5000:
                mp_items.append({"title": "Envío", "quantity": 1, "unit_price": _falta, "currency_id": "MXN"})
        except Exception as e_rec:
            print(f"[crear_preferencia] conciliación de total omitida: {e_rec}")

        # Si el pedido ya tiene anticipo recibido (carritos/apartados), el link cobra SOLO el saldo: antes cobraba el total completo
        # y la clienta terminaba pagando dos veces lo del anticipo.
        _anticipo = float(_ped_estado[0].get("anticipo") or 0)
        if _anticipo > 0:
            _cobro_total = sum(float(i.get("unit_price") or 0) * int(i.get("quantity") or 1) for i in mp_items)
            _saldo = round(_cobro_total - _anticipo, 2)
            if _saldo <= 0:
                return JSONResponse(status_code=400, content={"error": f"El anticipo (${_anticipo:,.0f}) ya cubre el total: no hay saldo que cobrar con link."})
            mp_items = [{"title": f"Saldo de tu pedido (anticipo ya recibido ${_anticipo:,.0f})", "quantity": 1, "unit_price": _saldo, "currency_id": "MXN"}]

        preference_data = {
            "items": mp_items,
            "payer": {
                "name": cliente.get("nombre", ""),
                "email": cliente.get("email", "cliente@zapatillasmay.mx")
            },
            "external_reference": str(pedido_id),
            "back_urls": {
                "success": frontend_url + "/success",
                "failure": frontend_url + "/success",
                "pending": frontend_url + "/success"
            },
            "auto_return": "approved",
        }
        if webhook_url:
            preference_data["notification_url"] = webhook_url

        result = sdk.preference().create(preference_data)
        preference = result["response"]

        if "id" in preference:
            # checkout_iniciado = se generó el link y se mandó a MP, pero aún no elige
            # forma de pago ni paga. Si abandona, queda aquí (≠ pendiente_pago real de SPEI/OXXO).
            patch_pedido = {"mp_preference_id": preference["id"], "status": "checkout_iniciado"}
            # Envío del portal mayorista: viene como un item más ("Envío") en
            # vez de un campo aparte -- se guarda también en costo_envio para
            # que el ticket/reportes lo muestren sin tener que adivinar cuál
            # item del link era el envío.
            envio_item = next((i for i in items if (i.get("nombre") or "") == "Envío"), None)
            if envio_item:
                patch_pedido["costo_envio"] = float(envio_item.get("precio", 0) or 0)
            # momento en que se genero el link: el panel lo muestra como «Link enviado» (y no como abandonado) durante unos dias
            from datetime import datetime as _dt, timezone as _tz
            patch_pedido["link_pago_at"] = _dt.now(_tz.utc).isoformat()
            try:
                supabase_patch(f"pedidos?id=eq.{pedido_id}", patch_pedido)
            except Exception as e_col:
                print(f"[crear_preferencia] sin link_pago_at ({e_col}); se guarda sin ese dato")
                patch_pedido.pop("link_pago_at", None)
                supabase_patch(f"pedidos?id=eq.{pedido_id}", patch_pedido)
            return {
                "preference_id": preference["id"],
                "init_point": preference["init_point"],
                "sandbox_init_point": preference["sandbox_init_point"]
            }
        else:
            print(f"MP error response: {preference}")
            return JSONResponse(status_code=500, content={"error": str(preference.get("message", preference))})

    except Exception as e:
        import traceback
        print(f"crear_preferencia exception: {traceback.format_exc()}")
        return JSONResponse(status_code=500, content={"error": str(e)})


_MOTIVOS_RECHAZO_MP = {
    "cc_rejected_insufficient_amount": "fondos o límite insuficiente en la tarjeta",
    "cc_rejected_bad_filled_card_number": "número de tarjeta mal capturado",
    "cc_rejected_bad_filled_date": "fecha de vencimiento mal capturada",
    "cc_rejected_bad_filled_security_code": "código de seguridad (CVV) mal capturado",
    "cc_rejected_bad_filled_other": "datos de la tarjeta mal capturados",
    "cc_rejected_high_risk": "rechazada por el antifraude de Mercado Pago (riesgo alto)",
    "cc_rejected_call_for_authorize": "el banco pide autorizar la compra por teléfono",
    "cc_rejected_card_disabled": "tarjeta inactiva o bloqueada para compras en línea",
    "cc_rejected_card_error": "no se pudo procesar la tarjeta",
    "cc_rejected_duplicated_payment": "pago duplicado",
    "cc_rejected_max_attempts": "demasiados intentos con esa tarjeta",
    "cc_rejected_blacklist": "tarjeta en lista de bloqueo",
    "cc_rejected_invalid_installments": "meses sin intereses no disponibles para esa tarjeta",
    "cc_rejected_other_reason": "el banco la rechazó sin dar motivo",
    "rejected_by_bank": "el banco rechazó el pago",
    "rejected_insufficient_data": "faltaron datos para procesar el pago",
    "cc_amount_rate_limit_exceeded": "monto por encima del límite permitido para la tarjeta",
    "expired": "el pago venció",
}


def _registrar_rechazo_tarjeta(pedido_id, payment, status):
    """Guarda en el historial del pedido por qué Mercado Pago rechazó un intento con tarjeta y avisa al panel. El pedido NO se cancela:
    la clienta puede volver a intentar con otra tarjeta (antes el primer rechazo cancelaba el pedido y en el portal ya no podía pagarlo)."""
    try:
        pid = str(payment.get("id") or "")
        try:
            previo = supabase_get(f"pedido_historial?pedido_id=eq.{pedido_id}&accion=eq.pago_rechazado&detalle=ilike.*pago%20{pid}*&select=id&limit=1") if pid else []
        except Exception:
            previo = []
        if previo:
            return   # Mercado Pago repite el aviso: ya quedó registrado
        det = payment.get("status_detail") or status or ""
        motivo = _MOTIVOS_RECHAZO_MP.get(det, det or "sin motivo")
        tarjeta = payment.get("card") or {}
        quien = " ".join(x for x in [payment.get("payment_method_id"), ("terminación " + tarjeta["last_four_digits"]) if tarjeta.get("last_four_digits") else ""] if x)
        monto = float(payment.get("transaction_amount") or 0)
        detalle = f"Tarjeta rechazada: {motivo}" + (f" · {quien}" if quien else "") + (f" · ${monto:,.0f}" if monto else "") + f" [pago {pid}] ({det})"
        supabase_post("pedido_historial", {"pedido_id": pedido_id, "accion": "pago_rechazado", "detalle": detalle[:500], "usuario": "Mercado Pago"})
        try:
            ped = supabase_get(f"pedidos?id=eq.{pedido_id}&select=nombre_cliente,total,clientes(nombre)") or [{}]
            nombre = ((ped[0].get("clientes") or {}).get("nombre") or ped[0].get("nombre_cliente") or "Una clienta")
            from routers.push import enviar_push
            enviar_push(titulo="💳 Tarjeta rechazada",
                        cuerpo=f"{nombre} — pedido {str(pedido_id)[:8].upper()} (${float(ped[0].get('total') or 0):,.0f}): {motivo}. El pedido sigue abierto; puede reintentar.",
                        url="/?modulo=pedidos", sitio="panel")
        except Exception as e_push:
            print(f"[pagos] aviso de tarjeta rechazada: {e_push}")
    except Exception as e:
        print(f"[pagos] no se pudo registrar el rechazo de tarjeta: {e}")


def _total_validado(pedido_id):
    """Total autoritativo del pedido. Usa el total guardado, pero NUNCA por debajo
    del valor real de los productos (validado contra catálogo) — anti-manipulación."""
    try:
        ped = supabase_get(f"pedidos?id=eq.{pedido_id}&select=total")
        total = float(ped[0]["total"]) if ped and ped[0].get("total") is not None else None
    except Exception:
        total = None
    try:
        items = _construir_items_validados(pedido_id, [])
        floor = sum(float(i["unit_price"]) * int(i["quantity"]) for i in items) if items else None
    except Exception:
        floor = None
    if total is None:
        return floor
    if floor is not None and total < floor:
        return round(floor, 2)
    return round(total, 2)


@router.get("/config")
def pagos_config(test: bool = False):
    """Llave pública de MP para inicializar el Brick embebido en el frontend."""
    pk = _public_key(test)
    return {"public_key": pk, "test_mode": bool(test and MP_ACCESS_TOKEN_TEST), "disponible": bool(pk)}


# ─── TERMINAL POINT (Point Integration API) ────────────────────────
@router.get("/terminal/dispositivos")
def listar_dispositivos_point(_staff=Depends(require_staff)):
    """Diagnostico: lista las terminales Point vinculadas a la cuenta de MP
    y si estan en modo PDV (integrable por API) o STANDALONE (solo manual).
    Paso previo obligatorio antes de poder mandarle el monto a la terminal
    automaticamente desde el POS."""
    try:
        req = urllib.request.Request(
            "https://api.mercadopago.com/point/integration-api/devices",
            headers={"Authorization": f"Bearer {os.getenv('MP_ACCESS_TOKEN')}"}
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
        return data
    except urllib.error.HTTPError as e:
        return JSONResponse(status_code=e.code, content={"error": e.read().decode()})
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


def _mp_point_request(method, path, body=None, idempotency_key=None):
    url = f"https://api.mercadopago.com{path}"
    data = json.dumps(body).encode() if body is not None else None
    headers = {
        "Authorization": f"Bearer {os.getenv('MP_ACCESS_TOKEN')}",
        "Content-Type": "application/json",
    }
    if idempotency_key:
        headers["X-Idempotency-Key"] = idempotency_key
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else {}


@router.post("/terminal/{device_id}/modo")
def cambiar_modo_terminal(device_id: str, datos: dict, _staff=Depends(require_staff)):
    """Cambia el modo de operacion de la terminal: PDV (integrable por API,
    deja de aceptar montos tecleados a mano) o STANDALONE (modo manual,
    como viene por default)."""
    try:
        modo = datos.get("operating_mode", "PDV")
        resultado = _mp_point_request("PATCH", f"/point/integration-api/devices/{device_id}", {"operating_mode": modo})
        return resultado
    except urllib.error.HTTPError as e:
        return JSONResponse(status_code=e.code, content={"error": e.read().decode()})
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.post("/terminal/cobrar")
def cobrar_con_terminal(datos: dict, _staff=Depends(require_staff)):
    """Manda el monto (en pesos MXN) a la terminal fisica para que el
    cliente pague con tarjeta. Requiere que la terminal ya este en modo PDV."""
    try:
        device_id = datos.get("device_id")
        monto = float(datos.get("monto") or 0)
        pedido_id = datos.get("pedido_id", "")
        if not device_id or monto <= 0:
            return JSONResponse(status_code=400, content={"error": "Falta device_id o el monto es invalido"})

        body = {
            "amount": int(round(monto * 100)),  # la API espera centavos
            "additional_info": {
                "external_reference": pedido_id,
                "print_on_terminal": True
            }
        }
        resultado = _mp_point_request(
            "POST", f"/point/integration-api/devices/{device_id}/payment-intents",
            body, idempotency_key=f"pedido-{pedido_id}-{int(time.time())}"
        )
        return resultado
    except urllib.error.HTTPError as e:
        return JSONResponse(status_code=e.code, content={"error": e.read().decode()})
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.get("/terminal/estado/{intent_id}")
def estado_intento_terminal(intent_id: str, _staff=Depends(require_staff)):
    """Consulta el estado del cobro en la terminal: OPEN (esperando
    tarjeta), FINISHED, ERROR o CANCELED.

    OJO: "FINISHED" solo dice que el intento terminó su ciclo -- NO que el
    banco aprobó la tarjeta. Un rechazo del banco (fondos insuficientes,
    tarjeta declinada, etc.) también llega como FINISHED, y antes el
    frontend lo tomaba como pago exitoso y confirmaba la venta igual. Para
    saber el resultado real hay que consultar el pago (misma fuente de
    verdad que usan los webhooks de MP) y revisar su status."""
    try:
        resultado = _mp_point_request("GET", f"/point/integration-api/payment-intents/{intent_id}")
        if resultado.get("state") == "FINISHED":
            payment_id = (
                (resultado.get("payment") or {}).get("id")
                or resultado.get("payment_id")
                or ((resultado.get("payments") or [{}])[0] or {}).get("id")
            )
            if payment_id:
                try:
                    pago = sdk.payment().get(payment_id)["response"]
                    resultado["payment_status"] = pago.get("status")
                    resultado["payment_status_detail"] = pago.get("status_detail")
                except Exception:
                    pass
        return resultado
    except urllib.error.HTTPError as e:
        return JSONResponse(status_code=e.code, content={"error": e.read().decode()})
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.delete("/terminal/{device_id}/cobrar/{intent_id}")
def cancelar_intento_terminal(device_id: str, intent_id: str, _staff=Depends(require_staff)):
    """Cancela un cobro pendiente en la terminal (el cliente se arrepintio
    o el cajero se equivoco de monto)."""
    try:
        resultado = _mp_point_request("DELETE", f"/point/integration-api/devices/{device_id}/payment-intents/{intent_id}")
        return resultado
    except urllib.error.HTTPError as e:
        return JSONResponse(status_code=e.code, content={"error": e.read().decode()})
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.post("/procesar")
def procesar_pago(datos: dict):
    """Cobro embebido (Checkout Bricks / Payments API). El navegador tokeniza la
    tarjeta y aquí se crea el pago server-side. El MONTO se calcula en el servidor
    (no se confía en el cliente). El webhook hace el post-pago igual que Checkout Pro."""
    try:
        test = bool(datos.get("test"))
        pedido_id = datos.get("pedido_id")
        token = datos.get("token")
        payment_method_id = datos.get("payment_method_id")
        if not pedido_id or not payment_method_id:
            return JSONResponse(status_code=400, content={"error": "Faltan datos del pago"})

        monto = _total_validado(pedido_id)
        if not monto or monto <= 0:
            return JSONResponse(status_code=400, content={"error": "No se pudo determinar el total"})

        ped = supabase_get(f"pedidos?id=eq.{pedido_id}&select=email_cliente")
        email = ((ped[0].get("email_cliente") if ped else "") or
                 (datos.get("payer") or {}).get("email") or "cliente@zapatillasmay.mx")

        pago_data = {
            "transaction_amount": float(monto),
            "description": f"Pedido {pedido_id} - Zapatillas May",
            "payment_method_id": payment_method_id,
            "payer": {"email": email},
            "external_reference": str(pedido_id),
        }
        if token:
            pago_data["token"] = token
            pago_data["installments"] = int(datos.get("installments") or 1)
        if datos.get("issuer_id"):
            pago_data["issuer_id"] = datos.get("issuer_id")
        webhook_url = os.getenv("MP_WEBHOOK_URL", "")
        if webhook_url:
            pago_data["notification_url"] = webhook_url

        result = _sdk(test).payment().create(pago_data)
        pago = result.get("response", {}) or {}
        if pago.get("id"):
            supabase_patch(f"pedidos?id=eq.{pedido_id}", {"mp_payment_id": str(pago.get("id"))})

        tdetails = pago.get("transaction_details") or {}
        return {
            "status": pago.get("status"),            # approved / in_process / rejected / pending
            "status_detail": pago.get("status_detail"),
            "id": pago.get("id"),
            "voucher_url": tdetails.get("external_resource_url"),  # OXXO/SPEI
        }
    except Exception as e:
        import traceback
        print(f"procesar_pago: {traceback.format_exc()}")
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.post("/webhook")
async def webhook_mercadopago(request: Request):
    try:
        raw_body = await request.body()
        query = request.query_params

        try:
            body = json.loads(raw_body) if raw_body else {}
        except Exception:
            body = {}

        # Mercado Pago manda dos formatos al mismo webhook:
        # 1) el nuevo, firmado (body JSON con type/data.id + header x-signature).
        # 2) el IPN legado (?id=...&topic=payment o topic=merchant_order), sin
        #    body util (o sin body del todo) — la firma no se puede validar
        #    porque _validar_firma_mp necesita "data.id" del body para armar el
        #    manifest. Confirmado en produccion: MP a veces SI manda el header
        #    x-signature en estas notificaciones (rompiendo la heuristica
        #    original de "legado = sin x-signature"), pero igual sin data.id en
        #    el body, asi que la validacion siempre fallaba con 400 -- el pago
        #    nunca se marcaba como pagado para topic=payment/merchant_order.
        # Es seguro aceptarlo sin firma porque la verdad real no viene del webhook:
        # más abajo volvemos a preguntarle a la API de MP (con NUESTRO access token)
        # el estado del pago antes de tocar cualquier dato.
        tiene_data_id = bool(body.get("data", {}).get("id"))
        es_formato_legado = not tiene_data_id and query.get("topic") and query.get("id")

        if not es_formato_legado and not _validar_firma_mp(raw_body, dict(request.headers)):
            return JSONResponse(status_code=400, content={"error": "Firma invalida"})

        tipo = body.get("type") or query.get("topic")

        if tipo == "payment":
            payment_id = body.get("data", {}).get("id") or query.get("id")
            if payment_id:
                result = sdk.payment().get(payment_id)
                payment = result["response"]
                status = payment.get("status")
                pedido_id = payment.get("external_reference")

                # Pagos del MARKETPLACE (otros vendedores): su referencia empieza con «MP-» y se procesan aparte
                # (tablas mp_*), sin tocar pedidos/inventario/finanzas del negocio.
                if str(pedido_id or "").startswith("MP-"):
                    from routers.marketplace import procesar_pago_marketplace
                    return procesar_pago_marketplace(payment, payment_id)

                # Forma de pago real según el método de MercadoPago. Se calcula una sola
                # vez y se aplica tanto si el pago quedó aprobado como si quedó pendiente
                # (OXXO/SPEI): antes solo se guardaba al aprobar, así que un pedido con
                # voucher de OXXO generado (pero aún sin pagar en tienda) se quedaba
                # mostrando el valor por defecto de la columna ("efectivo"), engañoso.
                _pt = (payment or {}).get("payment_type_id", "")
                _forma = {
                    "credit_card": "tarjeta", "debit_card": "tarjeta", "prepaid_card": "tarjeta",
                    "account_money": "mercadopago", "digital_wallet": "mercadopago",
                    "ticket": "oxxo", "atm": "spei", "bank_transfer": "spei",
                }.get(_pt, "mercadopago")

                # Pago hecho con un link PARCIAL («PARC-<pedido>»): se registra como anticipo y el pedido solo se confirma cuando lo
                # pagado ya cubre el total (la clienta paga con 2 tarjetas). Los pagos no aprobados de un link parcial no cambian nada.
                if str(pedido_id or "").startswith("PARC-"):
                    if status != "approved":
                        return {"ok": True}
                    _real_id = str(pedido_id)[5:]
                    if _registrar_pago_parcial_mp(_real_id, payment, payment_id, _forma) != "completo":
                        return {"ok": True}
                    pedido_id = _real_id   # ya se cubrió el total: sigue la confirmación normal (inventario, avisos, etc.)

                if pedido_id:
                    if status == "approved":
                        pedido = supabase_get(f"pedidos?id=eq.{pedido_id}&select=*,pedido_items(*)")
                        if pedido:
                            p = pedido[0]
                            # Evitar procesar el mismo pago dos veces
                            if p.get("status") in ("pagado", "enviado", "confirmado"):
                                print(f"[webhook] Pedido {pedido_id} ya procesado (status={p.get('status')}), ignorando.")
                                return {"ok": True}
                            # "Reclamar" el pedido de forma atómica ANTES de descontar inventario: el
                            # PATCH solo afecta filas que todavía no están pagadas, así que si MP manda
                            # el webhook dos veces a la vez, solo una de las dos corre el resto.
                            import datetime as _dt
                            reclamado = supabase_patch(
                                f"pedidos?id=eq.{pedido_id}&status=not.in.(pagado,enviado,confirmado)",
                                {
                                    "status": "pagado", "mp_payment_id": str(payment_id), "forma_pago": _forma, "oculto": False,
                                    "confirmado_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
                                }
                            )
                            if not reclamado:
                                print(f"[webhook] Pedido {pedido_id} ya reclamado por otro webhook, ignorando.")
                                return {"ok": True}
                            # Si este pago incluía productos de vendedores del marketplace (carrito único), se confirman sus pedidos.
                            try:
                                from routers.marketplace import on_pedido_negocio_pagado
                                on_pedido_negocio_pagado(pedido_id, payment_id, payment.get("transaction_amount"))
                            except Exception as e_mp:
                                print(f"[webhook] marketplace: {e_mp}")
                            try:
                                monto_pagado = float(payment.get("transaction_amount") or 0)
                                if monto_pagado + 1 < float(p.get("total") or 0) - float(p.get("anticipo") or 0):
                                    from routers.push import enviar_push as _ep
                                    _ep(titulo="⚠️ Pago menor al total",
                                        cuerpo=f"Pedido {str(pedido_id)[:8]}: pagó ${monto_pagado:.0f} de ${float(p.get('total') or 0):.0f}",
                                        url="/?modulo=pedidos", sitio="panel")
                            except Exception as e_monto:
                                print(f"[webhook] Error verificando monto: {e_monto}")
                            items = p.get("pedido_items", [])
                            sucursal_id = p.get("sucursal_id")
                            for item in items:
                                variante_id = item.get("variante_id")
                                cantidad = item.get("cantidad", 1)
                                if not variante_id:
                                    continue
                                # Los items "reservado" ya le bajaron su cantidad al
                                # inventario cuando se aprobó el apartado -- si aquí se
                                # vuelve a descontar, la pieza se resta dos veces.
                                if item.get("reservado"):
                                    continue
                                # Mostrador trae sucursal_id; los pedidos WEB no → descontar
                                # del inventario donde exista la variante (bodega online).
                                if sucursal_id:
                                    inv = supabase_get(f"inventario?variante_id=eq.{variante_id}&sucursal_id=eq.{sucursal_id}")
                                else:
                                    inv = supabase_get(f"inventario?variante_id=eq.{variante_id}&order=cantidad.desc&limit=1")
                                if inv:
                                    inv_suc = inv[0].get("sucursal_id")
                                    # descuento ATÓMICO (función SQL): ventas simultáneas ya no se pisan
                                    _aj = inventario_ajustar(variante_id, inv_suc, -cantidad)
                                    cantidad_anterior = _aj["anterior"] if _aj else inv[0]["cantidad"]
                                    try:
                                        supabase_post("movimientos_inventario", {
                                            "tipo": "venta",
                                            "variante_id": variante_id,
                                            "sucursal_id": inv_suc,
                                            "cantidad": -cantidad,
                                            "cantidad_anterior": cantidad_anterior,
                                            "motivo": f"Pago MercadoPago {payment_id} — pedido {pedido_id}",
                                        })
                                    except Exception as e_mov:
                                        print(f"[webhook MP] Error registrando movimiento de venta: {e_mov}")
                            try:
                                from routers.push import enviar_push
                                nombre_cli = p.get("nombre_cliente") or "Cliente"
                                enviar_push(
                                    titulo="💰 Pago confirmado",
                                    cuerpo=f"{nombre_cli} — ${float(p.get('total') or 0):.0f} MXN",
                                    url="/?modulo=pedidos",
                                    sitio="panel",
                                )
                            except Exception as e_push:
                                print(f"[push] Error avisando pago confirmado: {e_push}")
                            if enviar_evento_meta("Purchase", p, payment):
                                try:
                                    import datetime as _dtm
                                    supabase_patch(f"pedidos?id=eq.{pedido_id}", {"meta_purchase_enviado_at": _dtm.datetime.now(_dtm.timezone.utc).isoformat()})
                                except Exception as _em:
                                    print(f"[CAPI] no se pudo marcar el aviso de compra: {_em}")
                            enviar_ga4_purchase(p, payment)
                            try:
                                from routers.pinterest import enviar_checkout as pinterest_checkout
                                pinterest_checkout(p, payment)
                            except Exception as _pe:
                                print(f"[pagos] Error Pinterest CAPI: {_pe}")
                            _confirmar_pago_whatsapp(p)
                            email_cliente = p.get("email_cliente", "")
                            if email_cliente:
                                try:
                                    subj, html = email_pedido_confirmado(p)
                                    enviar_email(email_cliente, subj, html, tipo="pedido_confirmado")
                                except Exception as e:
                                    print(f"[pagos] Error email confirmación cliente: {e}")
                            try:
                                subj_neg, html_neg = email_nuevo_pedido_negocio(p)
                                enviar_email(NEGOCIO_EMAIL, subj_neg, html_neg, tipo="aviso_negocio")
                            except Exception as e:
                                print(f"[pagos] Error email negocio: {e}")
                            try:
                                from routers.carrito_abandonado import marcar_convertido
                                marcar_convertido(email_cliente)
                            except Exception:
                                pass
                            try:
                                from routers.referidos import otorgar_bono_referidor
                                otorgar_bono_referidor(p.get("cliente_id"))
                            except Exception as e_ref:
                                print(f"[pagos] Error bono referido: {e_ref}")

                    elif status in ["rejected", "cancelled", "expired"]:
                        # "expired": el voucher de OXXO/SPEI venció sin pagarse (~3 días). Sin
                        # este caso el pedido se quedaba en "pendiente_pago" para siempre, sin
                        # que nadie se enterara de que el cliente ya no va a pagar.
                        # Se guarda también forma_pago para que el registro quede completo
                        # (saber que fue un intento de OXXO/SPEI aunque no se haya concretado).
                        # Un webhook viejo (intento anterior rechazado) puede llegar DESPUÉS de uno
                        # aprobado: nunca degradar un pedido ya pagado/confirmado/enviado.
                        if _forma == "tarjeta" and status in ("rejected", "cancelled"):
                            # Un intento con tarjeta rechazado NO cancela el pedido: se registra el motivo y la clienta puede reintentar
                            # (con otra tarjeta, o por transferencia). Antes el primer rechazo lo cancelaba y ya no podía pagarlo.
                            _registrar_rechazo_tarjeta(pedido_id, payment, status)
                        else:
                            supabase_patch(
                                f"pedidos?id=eq.{pedido_id}&status=not.in.(pagado,enviado,confirmado)",
                                {"status": "cancelado", "forma_pago": _forma}
                            )
                            try:
                                from routers.marketplace import on_pedido_negocio_cancelado
                                on_pedido_negocio_cancelado(pedido_id)
                            except Exception as e_mp:
                                print(f"[webhook] marketplace (cancelado): {e_mp}")

                    elif status in ["refunded", "charged_back"]:
                        # Antes ni se enteraba nadie: avisar al panel para revisar el pedido/stock.
                        try:
                            from routers.push import enviar_push
                            enviar_push(
                                titulo="⚠️ Reembolso / contracargo en Mercado Pago" if status == "charged_back" else "⚠️ Pago reembolsado",
                                cuerpo=f"Pedido {str(pedido_id)[:8]} ({status}). Revisa el pedido y el inventario.",
                                url="/?modulo=pedidos", sitio="panel",
                            )
                        except Exception as e_push:
                            print(f"[push] Error avisando reembolso: {e_push}")

                    elif status == "pending":
                        pedido = supabase_get(f"pedidos?id=eq.{pedido_id}&select=*,pedido_items(*)")
                        ya_era_pendiente = pedido and pedido[0].get("status") == "pendiente_pago"
                        if pedido and pedido[0].get("status") not in ("pagado", "enviado", "confirmado"):
                            supabase_patch(f"pedidos?id=eq.{pedido_id}", {"status": "pendiente_pago", "forma_pago": _forma})
                        # Email SPEI/OXXO pendiente al cliente (solo la primera vez)
                        if pedido and not ya_era_pendiente:
                            p = pedido[0]
                            email_cliente = p.get("email_cliente", "")
                            if email_cliente:
                                try:
                                    subj, html = email_pedido_pendiente_spei(p)
                                    enviar_email(email_cliente, subj, html, tipo="pedido_pendiente_spei")
                                except Exception as e:
                                    print(f"[pagos] Error email SPEI/OXXO pendiente: {e}")

        return {"ok": True}
    except Exception:
        return JSONResponse(status_code=500, content={"error": "Error interno del servidor"})


@router.get("/estado/{pedido_id}")
def estado_pago(pedido_id: str):
    try:
        pedido = supabase_get(f"pedidos?id=eq.{pedido_id}")
        if pedido:
            return {"status": pedido[0].get("status"), "pedido_id": pedido_id}
        return JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
    except Exception:
        return JSONResponse(status_code=500, content={"error": "Error interno del servidor"})

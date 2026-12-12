import os
import json
import urllib.request
import re
import urllib.parse as _up
from fastapi import APIRouter, Request, Depends, HTTPException, Body, UploadFile, File, Form
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from database import supabase_get, supabase_get_all, supabase_post, supabase_patch, supabase_delete, inventario_ajustar
from security import (
    require_staff, verify_token, bearer_opcional, es_personal,
    payload_opcional, exigir_personal_o_dueno, limpiar_dict, AUTH_ENFORCE,
)
from cache import cache_get, cache_set, TTL_FEEDS

router = APIRouter(prefix="/pedidos", tags=["Pedidos"])

_UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")

# Campos que solo el personal puede fijar al crear/editar un pedido: pagos, envío,
# marketplaces, apartados, etc. Un cliente (tienda anónima o portal) que los mande
# se ignoran -- antes se guardaban tal cual (ej. status='pagado', total=1).
_CAMPOS_SOLO_STAFF = {
    "id", "created_at", "mp_preference_id", "mp_payment_id", "comprobante_url", "fecha_pago",
    "confirmado_at", "anticipo", "dias_apartado", "apartado_hasta", "paqueteria", "numero_guia",
    "tracking_url", "enviado_at", "ml_order_id", "walmart_order_id", "shein_order_id", "empleado",
    "sucursal_id", "cargo_extra", "cargo_extra_concepto", "pagos_detalle", "monto_credito",
    "recordatorio_pago_enviado_at", "tipo",
}
_STATUS_CLIENTE_OK = {"borrador", "pendiente_pago"}
_CANALES_CLIENTE_OK = {"", "web", "portal_mayoreo"}
_FORMAS_PAGO_CLIENTE_OK = {"transferencia", "tarjeta", "oxxo", "spei", "mercadopago"}
_CAMPOS_ITEM_SOLO_STAFF = {"id", "pedido_id", "reservado", "solicitud_apartar", "solicitud_liberar"}
# Estados en los que el cliente dueño todavía puede tocar/cancelar su pedido.
_STATUS_EDITABLE_CLIENTE = {"borrador", "pendiente_pago", "checkout_iniciado", "apartado"}


def _cliente_de_pedido(pedido_id):
    if not _UUID_RE.match(str(pedido_id or "")):
        return None
    rows = supabase_get(f"pedidos?id=eq.{pedido_id}&select=cliente_id&limit=1")
    return rows[0].get("cliente_id") if rows else None


def _exigir_dueno_pedido(pedido_id, credentials):
    """Personal, o el cliente dueño del pedido. Se llama ANTES del try de cada ruta
    (el `except Exception` de las rutas convertiría el 401/403 en un 500)."""
    if not AUTH_ENFORCE:
        return {"_auth": "disabled"}
    if not credentials:
        raise HTTPException(status_code=401, detail="Autenticacion requerida")
    payload = verify_token(credentials.credentials)   # 401 si es inválido/expirado
    if es_personal(payload):
        return payload                                 # personal: sin consultar la BD
    return exigir_personal_o_dueno(_cliente_de_pedido(pedido_id), credentials)


def _cliente_sin_whatsapp(cliente_id):
    """True si el cliente no tiene un teléfono de 10 dígitos guardado (sin él, un apartado o
    pedido llega al panel sin forma de contactar a la clienta)."""
    if not cliente_id:
        return True
    rows = supabase_get(f"clientes?id=eq.{cliente_id}&select=telefono&limit=1") or [{}]
    d = re.sub(r"\D", "", str(rows[0].get("telefono") or ""))
    return len(d) < 10


_MSG_SIN_WHATSAPP = "Necesitamos tu WhatsApp para continuar. Agrégalo en Mi cuenta e intenta de nuevo."


def _es_staff_cred(credentials):
    p = payload_opcional(credentials)
    return bool(p) and es_personal(p)


def _quien(payload):
    """Nombre legible de quien hizo un cambio (para la bitácora del pedido)."""
    if not payload:
        return "sistema"
    if es_personal(payload):
        return str(payload.get("nombre") or payload.get("email") or "personal")[:60]
    return "cliente"


def _historial(pedido_id, accion, detalle=None, quien=None):
    """Bitácora del pedido: quién cambió qué y cuándo. Nunca debe romper la operación que la llama."""
    try:
        supabase_post("pedido_historial", {
            "pedido_id": pedido_id, "accion": str(accion)[:60],
            "detalle": (str(detalle)[:500] if detalle else None), "usuario": quien,
        })
    except Exception as e:
        print(f"[pedidos] no se pudo guardar el historial: {e}")


def _aviso_envio_activo() -> bool:
    return os.environ.get("WA_AVISO_ENVIO", "").strip() == "1"


def _avisar_envio_whatsapp(p, paqueteria, guia):
    """Plantilla aprobada 'aviso_envio' al cliente. Se manda DESDE EL SERVIDOR: antes la mandaba el panel solo si el pedido traía
    teléfono propio, así que a los mayoristas (cuyo teléfono está en su ficha de cliente) nunca les llegaba, y tampoco
    habría funcionado al marcar varios pedidos a la vez.
    APAGADO por defecto (cada plantilla se cobra): solo se manda si WA_AVISO_ENVIO=1 (Conexiones → WhatsApp)."""
    if not _aviso_envio_activo():
        return False
    try:
        tel = (p.get("telefono_cliente") or "").strip()
        nombre = (p.get("nombre_cliente") or "").strip()
        cid = p.get("cliente_id")
        if cid and (not tel or not nombre):
            c = (supabase_get(f"clientes?id=eq.{cid}&select=nombre,telefono") or [{}])[0]
            tel = tel or (c.get("telefono") or "").strip()
            nombre = nombre or (c.get("nombre") or "").strip()
        if not tel or p.get("canal") in ("mercadolibre", "shein", "walmart", "amazon", "tiktok"):
            return False
        from telefonos import a_e164_mx
        from routers.chatbot import enviar_whatsapp_plantilla
        corto = nombre.split()[0] if nombre else "Cliente"
        pid6 = str(p["id"])[-6:]
        wamid = enviar_whatsapp_plantilla(a_e164_mx(tel), "aviso_envio", "es_MX", [corto, pid6, guia, paqueteria])
        if wamid:
            supabase_post("conversaciones_whatsapp", {
                "telefono": a_e164_mx(tel),
                "mensaje": f"[Sistema]: Aviso de envío #{pid6} — {paqueteria} {guia}",
                "respuesta": None, "tipo": "plantilla_saliente", "wa_message_id": wamid, "leido": True,
            })
        return bool(wamid)
    except Exception as e:
        print(f"[pedidos] aviso de envío por WhatsApp falló: {e}")
        return False


def _pisos_por_variante(variante_ids):
    """variante_id -> precio mínimo legítimo (por par) de su producto: el menor entre
    todos los precios del catálogo y menudeo-100 (la corrida estimada cuando no está
    capturada). Ningún precio legítimo de tienda/portal queda por debajo de esto."""
    ids = [v for v in {str(v) for v in variante_ids if v} if _UUID_RE.match(v)]
    if not ids:
        return {}
    vs = supabase_get(f"variantes?id=in.({','.join(ids)})&select=id,producto_id") or []
    prod_ids = list({v["producto_id"] for v in vs if v.get("producto_id")})
    prods = {}
    if prod_ids:
        for pr in supabase_get(
            f"productos?id=in.({','.join(prod_ids)})"
            "&select=id,precio_menudeo,precio_mayoreo,precio_mayoreo3,precio_mayoreo6,precio_corrida"
        ) or []:
            prods[pr["id"]] = pr
    pisos = {}
    for v in vs:
        pr = prods.get(v.get("producto_id"))
        if not pr:
            continue
        tiers = []
        for k in ("precio_menudeo", "precio_mayoreo", "precio_mayoreo3", "precio_mayoreo6", "precio_corrida"):
            try:
                fv = float(pr.get(k))
                if fv > 0:
                    tiers.append(fv)
            except (TypeError, ValueError):
                pass
        try:
            if float(pr.get("precio_menudeo")) > 100:
                tiers.append(float(pr["precio_menudeo"]) - 100)
        except (TypeError, ValueError):
            pass
        if tiers:
            pisos[v["id"]] = max(1.0, min(tiers))
    return pisos


def _sanear_items_cliente(items):
    """Items de un cliente (no personal): cantidad entera >= 1 y precio nunca por
    debajo del piso del catálogo. Devuelve la lista limpia o lanza ValueError."""
    pisos = _pisos_por_variante([it.get("variante_id") for it in items])
    limpios = []
    for it in items:
        it = {k: v for k, v in dict(it).items() if k not in _CAMPOS_ITEM_SOLO_STAFF}
        vid = it.get("variante_id")
        try:
            cant = int(it.get("cantidad") or 1)
            precio = float(it.get("precio_unitario") or 0)
        except (TypeError, ValueError):
            raise ValueError("Cantidad o precio inválido")
        if cant < 1 or cant > 1000:
            raise ValueError("Cantidad inválida")
        piso = pisos.get(str(vid)) if vid else None
        if piso is None:
            raise ValueError("Producto no encontrado")
        if precio < piso:
            precio = piso
        it = limpiar_dict(it)
        it["cantidad"] = cant
        it["precio_unitario"] = round(precio, 2)
        if "subtotal" in it:
            it["subtotal"] = round(cant * precio, 2)
        limpios.append(it)
    return limpios


def _credito_aplicado_a_pedido(pedido_id):
    try:
        rows = supabase_get(f"clientes_creditos_historial?pedido_id=eq.{pedido_id}&tipo=eq.aplicado_pedido&select=monto") or []
        return -sum(float(r.get("monto") or 0) for r in rows)
    except Exception:
        return 0.0


def _reembolsar_credito(pedido_id, cliente_id):
    """Devuelve al cliente el saldo a favor que se descontó al crear el pedido (una sola
    vez: se marca con un renglón 'reembolso_cancelacion' en el historial)."""
    try:
        if not cliente_id:
            return
        aplicado = _credito_aplicado_a_pedido(pedido_id)
        if aplicado <= 0:
            return
        ya = supabase_get(f"clientes_creditos_historial?pedido_id=eq.{pedido_id}&tipo=eq.reembolso_cancelacion&select=id") or []
        if ya:
            return
        cli = supabase_get(f"clientes?id=eq.{cliente_id}&select=credito_disponible") or [{}]
        saldo = float(cli[0].get("credito_disponible") or 0)
        nuevo = saldo + aplicado
        supabase_patch(f"clientes?id=eq.{cliente_id}", {"credito_disponible": nuevo})
        supabase_post("clientes_creditos_historial", {
            "cliente_id": cliente_id, "monto": aplicado, "tipo": "reembolso_cancelacion",
            "pedido_id": pedido_id, "saldo_despues": nuevo,
        })
    except Exception as e:
        print(f"[pedidos] Error reembolsando crédito de {pedido_id}: {e}")


def _otorgar_bono_referidor(cliente_id):
    try:
        from routers.referidos import otorgar_bono_referidor
        otorgar_bono_referidor(cliente_id)
    except Exception as e:
        print(f"[pedidos] Error bono referido: {e}")


@router.get("/pares-vendidos-total")
def pares_vendidos_total():
    """Total de pedidos reales (sin cancelados/borradores/checkout_iniciado)
    -- usado para el contador de confianza del sitio público ("+X pedidos").
    Se cuenta por pedido y no por par: un solo pedido de mayoreo puede traer
    decenas de pares y dispararía el número de forma poco realista. Cacheado 1h."""
    cache_key = "pedidos_pares_vendidos_total"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        pedidos = supabase_get_all(
            "pedidos?status=not.in.(cancelado,borrador,checkout_iniciado)&select=id"
        )
        resultado = {"total_pedidos": len(pedidos)}
        # Pares REALES vendidos (para el contador de confianza del sitio: antes se inflaba con una cuenta inventada)
        try:
            filas = supabase_get_all(
                "pedido_items?cantidad=gt.0&select=cantidad,pedidos!inner(status)"
                "&pedidos.status=not.in.(cancelado,borrador,checkout_iniciado)"
            )
            resultado["total_pares"] = int(sum(int(f.get("cantidad") or 0) for f in filas))
        except Exception as e_pares:
            print(f"[pedidos] total_pares: {e_pares}")
        cache_set(cache_key, resultado, ttl=TTL_FEEDS)
        return resultado
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


def _enviar_confirmacion_wa(pedido_data, items_data):
    """Envia confirmacion de venta por WhatsApp al cliente. Nunca lanza excepcion al caller.
    APAGADA por defecto (cada plantilla de confirmación se cobra): solo se manda si WA_CONFIRMACION_PEDIDO=1 (Conexiones → WhatsApp)."""
    if os.environ.get("WA_CONFIRMACION_PEDIDO", "").strip() != "1":
        return
    try:
        cliente_id = pedido_data.get("cliente_id")
        if not cliente_id:
            return

        cliente = supabase_get(f"clientes?id=eq.{cliente_id}&select=nombre,telefono")
        if not cliente or not cliente[0].get("telefono"):
            return

        nombre = cliente[0].get("nombre", "")
        telefono = cliente[0]["telefono"].strip().replace(" ", "").replace("-", "").replace("+", "")
        # Asegurar formato internacional Mexico
        if not telefono.startswith("52") and len(telefono) == 10:
            telefono = "52" + telefono

        # Plantilla primero (categoria UTILITY, sin restriccion de ventana de 24h) --
        # el texto libre de mas abajo SOLO se entrega si el cliente escribio en las
        # ultimas 24h, y no hay forma de saberlo de antemano (Meta lo acepta con 200
        # OK al momento y lo rechaza DESPUES via webhook async: error 131047
        # "Re-engagement message" cuando ya paso la ventana). Si no hay plantilla
        # configurada (o Meta aun no la aprueba), sigue igual que antes.
        plantilla = os.environ.get("WA_PEDIDO_CONFIRMADO_TEMPLATE", "").strip()
        if plantilla:
            try:
                from routers.chatbot import enviar_whatsapp_plantilla
                idioma_plantilla = os.environ.get("WA_PEDIDO_CONFIRMADO_TEMPLATE_LANG", "es_MX").strip() or "es_MX"
                nombre_corto_tpl = nombre.split()[0] if nombre else "Cliente"
                pedido_id_corto = str(pedido_data.get("id", ""))[:8].upper()
                total_tpl = pedido_data.get("total", 0)
                wamid = enviar_whatsapp_plantilla(
                    telefono, plantilla, idioma_plantilla,
                    [nombre_corto_tpl, pedido_id_corto, f"{total_tpl:,.0f}"]
                )
                if wamid:
                    print(f"WA confirmacion (plantilla) enviada a {telefono} ({nombre})")
                    try:
                        supabase_post("conversaciones_whatsapp", {
                            "telefono": telefono,
                            "mensaje": f"[Sistema]: Confirmación de pedido #{pedido_id_corto} — plantilla '{plantilla}' (${total_tpl:,.0f})",
                            "respuesta": None,
                            "tipo": "plantilla_saliente",
                            "wa_message_id": wamid,
                            "leido": True,
                        })
                    except Exception as e:
                        print(f"WA confirmacion: no se pudo guardar en conversaciones_whatsapp (no critico): {e}")
                    return
            except Exception as e:
                print(f"WA confirmacion: fallo plantilla, se intenta texto libre: {e}")

        lineas = []
        for item in items_data:
            nombre_prod = ""
            if item.get("variantes") and isinstance(item["variantes"], dict):
                prod = item["variantes"].get("productos")
                if isinstance(prod, dict):
                    nombre_prod = prod.get("nombre", "")
            if not nombre_prod:
                nombre_prod = item.get("nombre_producto", "Producto")
            cantidad = item.get("cantidad", 1)
            precio = item.get("precio_unitario", 0)
            lineas.append(f"  • {nombre_prod} x{cantidad} — ${precio:,.0f}")

        items_txt = "\n".join(lineas) if lineas else "  • Ver detalle en tienda"
        total = pedido_data.get("total", 0)
        nombre_corto = nombre.split()[0] if nombre else "Cliente"

        mensaje = (
            f"¡Hola {nombre_corto}! \U0001f460\n\n"
            f"Tu compra en *Zapatillas May* está confirmada:\n\n"
            f"{items_txt}\n\n"
            f"*Total pagado: ${total:,.0f}*\n\n"
            f"¡Gracias por tu preferencia! \U0001f64f"
        )

        wa_token = os.environ.get("WHATSAPP_TOKEN", "")
        phone_id = os.environ.get("WHATSAPP_PHONE_ID", "")
        if not wa_token or not phone_id:
            print("WA confirmacion: sin credenciales configuradas")
            return

        url = f"https://graph.facebook.com/v25.0/{phone_id}/messages"
        headers = {"Authorization": f"Bearer {wa_token}", "Content-Type": "application/json"}
        body = json.dumps({
            "messaging_product": "whatsapp",
            "to": telefono,
            "type": "text",
            "text": {"body": mensaje}
        }).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req) as r:
            resp = json.loads(r.read())
        wamid = resp.get("messages", [{}])[0].get("id", "")
        print(f"WA confirmacion enviada a {telefono} ({nombre})")
        try:
            supabase_post("conversaciones_whatsapp", {
                "telefono": telefono,
                "mensaje": f"[Sistema]: {mensaje}",
                "respuesta": None,
                "tipo": "texto_saliente",
                "wa_message_id": wamid,
                "leido": True,
            })
        except Exception as e:
            print(f"WA confirmacion: no se pudo guardar en conversaciones_whatsapp (no critico): {e}")
    except Exception as e:
        print(f"WA confirmacion error (no critico): {e}")


_SELECT_PEDIDOS_COMPLETO = "*,clientes(nombre,telefono,email),sucursales(nombre),pedido_items(*)"
# Para pantallas que solo calculan totales/estadísticas (dashboard, CRM, clientes...): sin renglones ni sucursal.
_SELECT_PEDIDOS_LIGERO = (
    "id,cliente_id,status,total,created_at,confirmado_at,canal,forma_pago,mp_preference_id,mp_payment_id,"
    "empleado,nombre_cliente,ml_order_id,shein_order_id,walmart_order_id,clientes(nombre)"
)
# Estados "abiertos": aunque el pedido sea viejo, hay que seguir viéndolo (cobrar, surtir, apartados...).
_ESTADOS_ABIERTOS = "(pendiente_pago,pagado,apartado,checkout_iniciado,borrador)"


@router.get("/")
def listar_pedidos(status: str = None, ligero: bool = False, dias: int = None, cliente_id: str = None, _staff=Depends(require_staff)):
    """Lista de pedidos para el panel.
    - ligero=true: solo los campos para estadísticas (sin renglones): decenas de veces menos datos.
    - dias=N: pedidos de los últimos N días MÁS todos los abiertos (pendiente de pago, pagados por surtir,
      apartados, a crédito) sin importar su antigüedad.
    Antes devolvía TODO con supabase_get (tope silencioso de 1000 filas): con más de 1000 pedidos el panel
    perdía los más viejos sin avisar; ahora pagina completo."""
    try:
        filtro = f"&status=eq.{_up.quote(str(status), safe='')}" if status else ""
        if cliente_id:
            if not _UUID_RE.match(str(cliente_id)):
                return JSONResponse(status_code=400, content={"error": "cliente_id inválido"})
            filtro += f"&cliente_id=eq.{cliente_id}"
        if dias:
            import datetime as _dtm
            corte = (_dtm.datetime.now(_dtm.timezone.utc) - _dtm.timedelta(days=int(dias))).strftime("%Y-%m-%dT%H:%M:%SZ")
            filtro += f"&or=(created_at.gte.{corte},confirmado_at.gte.{corte},status.in.{_ESTADOS_ABIERTOS},forma_pago.eq.credito)"
        sel = _SELECT_PEDIDOS_LIGERO if ligero else _SELECT_PEDIDOS_COMPLETO
        # `oculto`: pedidos repetidos por error que se quitan de la vista sin borrarlos ni cancelarlos.
        # Si la columna aún no está en la caché de PostgREST, se reintenta sin el filtro (nunca deja el panel sin pedidos).
        try:
            filas = supabase_get_all(f"pedidos?order=created_at.desc&oculto=eq.false{filtro}&select={sel}")
        except Exception:
            filas = supabase_get_all(f"pedidos?order=created_at.desc{filtro}&select={sel}")
        # Una venta cuenta el día que se CERRÓ, no el día que se abrió el carrito/apartado: así la venta de hoy sale hasta arriba
        # aunque el apartado tenga semanas. Los días de apartado se siguen contando desde created_at.
        filas.sort(key=lambda r: r.get("confirmado_at") or r.get("created_at") or "", reverse=True)
        if not ligero:
            _marcar_modelo_real(filas)
            _marcar_en_amarres(filas)
        return filas
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


def _marcar_en_amarres(filas):
    """A los renglones de pedidos por surtir les pone en_amarres=True cuando la venta sacó ese par de AMARRES (alerta abierta de esa talla,
    creada alrededor de cuando entró el pedido). Así quien surte sabe dónde buscarlo. Si algo falla, la lista sale igual."""
    try:
        import datetime as _dt
        abiertas = supabase_get_all("alertas_ubicacion?atendida_at=is.null&select=variante_id,created_at") or []
        if not abiertas:
            return
        por_var = {}
        for a in abiertas:
            por_var.setdefault(a["variante_id"], []).append(a["created_at"])

        def _t(s):
            try:
                return _dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
            except Exception:
                return None
        for p in filas:
            if p.get("status") not in ("pagado", "confirmado"):
                continue
            t0 = _t(p.get("confirmado_at") or p.get("created_at"))
            for i in p.get("pedido_items") or []:
                for ts in por_var.get(i.get("variante_id"), []):
                    t1 = _t(ts)
                    if t0 and t1 and abs((t1 - t0).total_seconds()) <= 30 * 60:
                        i["en_amarres"] = True
                        break
    except Exception as e:
        print(f"[pedidos] marca en amarres no disponible: {e}")


def _marcar_modelo_real(filas):
    """En pedidos de marketplace (ML, SHEIN, Walmart, Amazon) el renglon trae el TITULO de la publicacion, que a veces ni lleva el
    codigo. Aqui se agrega a cada renglon el modelo, color y talla REALES de la variante (igual que el ticket) como
    modelo_real / color_real / talla_real. Si algo falla, la lista sale igual (sin esos campos)."""
    try:
        ids = set()
        for p in filas:
            if p.get("canal") in ("mercadolibre", "shein", "walmart", "amazon", "tiktok") and p.get("status") not in ("entregado", "cancelado", "devuelto"):
                for i in p.get("pedido_items") or []:
                    if i.get("variante_id"):
                        ids.add(i["variante_id"])
        if not ids:
            return
        ids = sorted(ids)
        info = {}
        for k in range(0, len(ids), 80):
            lote = ",".join(ids[k:k + 80])
            for v in supabase_get(f"variantes?id=in.({lote})&select=id,color,talla,productos(nombre)") or []:
                nombre = ((v.get("productos") or {}).get("nombre") or "").strip()
                info[v["id"]] = (nombre.split(" ")[0] if nombre else "", v.get("color") or "", v.get("talla") or "")
        for p in filas:
            for i in p.get("pedido_items") or []:
                d = info.get(i.get("variante_id"))
                if d:
                    i["modelo_real"], i["color_real"], i["talla_real"] = d
    except Exception as e:
        print(f"[pedidos] modelo real no disponible: {e}")


_COL_ORDEN_CANAL = {"tiktok": "tiktok_order_id", "shein": "shein_order_id", "mercadolibre": "ml_order_id", "walmart": "walmart_order_id", "amazon": "amazon_order_id", "temu": "temu_order_id"}


@router.post("/guia-impresa")
def registrar_guia_impresa(datos: dict = Body(...), staff=Depends(require_staff)):
    """El panel avisa aquí cada vez que se saca la guía de un pedido de marketplace (el toque en «🖨️ Guía», que en TikTok también
    prepara el envío). Queda en el historial del pedido para poder contar después cuántos pares se prepararon cada día."""
    canal = str(datos.get("canal") or "").strip().lower()
    orden = str(datos.get("order_id") or "").strip()
    col = _COL_ORDEN_CANAL.get(canal)
    if not col or not orden:
        return JSONResponse(status_code=400, content={"error": "canal u orden invalidos"})
    try:
        filas = supabase_get(f"pedidos?{col}=eq.{_up.quote(orden)}&select=id&limit=1")
        if not filas:
            return JSONResponse(status_code=404, content={"error": "pedido no encontrado"})
        supabase_post("pedido_historial", {"pedido_id": filas[0]["id"], "accion": "guia",
                                           "detalle": f"Guía de {canal} sacada desde el panel", "usuario": "panel"})
        return {"ok": True}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)[:200]})


@router.get("/guias-impresas")
def guias_impresas(fecha: str = None, _staff=Depends(require_staff)):
    """Pedidos a los que se les sacó la guía en un día (hora de México; por defecto hoy): un renglón por pedido, con canal y pares.
    El panel lo filtra por plataforma."""
    import datetime as _dt
    try:
        mx = _dt.timezone(_dt.timedelta(hours=-6))
        dia = _dt.date.fromisoformat(fecha) if fecha else _dt.datetime.now(mx).date()
        ini = _dt.datetime.combine(dia, _dt.time.min, tzinfo=mx).astimezone(_dt.timezone.utc)
        fin = ini + _dt.timedelta(days=1)
        hist = supabase_get_all(
            f"pedido_historial?accion=eq.guia&created_at=gte.{_up.quote(ini.isoformat())}&created_at=lt.{_up.quote(fin.isoformat())}"
            "&select=pedido_id,created_at&order=created_at.asc") or []
        primera = {}
        for h in hist:
            primera.setdefault(h["pedido_id"], h["created_at"])
        if not primera:
            return {"fecha": dia.isoformat(), "pedidos": [], "pares_por_canal": {}}
        ids = list(primera)
        pedidos = []
        for k in range(0, len(ids), 60):
            lote = ",".join(ids[k:k + 60])
            pedidos += supabase_get(f"pedidos?id=in.({lote})&select=id,canal,tiktok_order_id,shein_order_id,ml_order_id,pedido_items(cantidad,nombre,color,talla)") or []
        salida, por_canal = [], {}
        for p in pedidos:
            pares = sum(int(i.get("cantidad") or 0) for i in p.get("pedido_items") or [])
            ref = p.get("tiktok_order_id") or p.get("shein_order_id") or p.get("ml_order_id") or p["id"][:6].upper()
            salida.append({"pedido_id": p["id"], "canal": p.get("canal"), "pares": pares, "ref": ref, "hora": primera.get(p["id"]),
                           "items": [f"{i.get('nombre') or ''} {i.get('color') or ''} T{i.get('talla') or ''}".strip() for i in p.get("pedido_items") or []]})
            por_canal[p.get("canal")] = por_canal.get(p.get("canal"), 0) + pares
        salida.sort(key=lambda x: x["hora"] or "")
        return {"fecha": dia.isoformat(), "pedidos": salida, "pares_por_canal": por_canal}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)[:200]})


@router.get("/por-enviar-resumen")
def por_enviar_resumen(_staff=Depends(require_staff)):
    """Solo id, cliente y total de los pedidos pagados online/marketplace pendientes de surtir (lo que
    necesita el badge/aviso del panel). El panel sondeaba cada 30 s `/pedidos/?status=pagado`, que trae
    TODOS los pagados con sus renglones, clientes y sucursales: un payload que crece con el historial."""
    try:
        base = ("pedidos?status=eq.pagado"
                "&or=(mp_preference_id.not.is.null,mp_payment_id.not.is.null,canal.eq.whatsapp,canal.eq.mercadolibre,canal.eq.shein,canal.eq.walmart,canal.eq.amazon,canal.eq.tiktok)"
                "&select=id,nombre_cliente,total,canal&order=created_at.desc")
        try:
            # Los ya empacados (esperando paquetería) no cuentan como «por enviar»
            return supabase_get_all(base + "&empacado_at=is.null")
        except Exception:
            return supabase_get_all(base)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.get("/apartados")
def listar_apartados(_staff=Depends(require_staff)):
    try:
        return supabase_get("pedidos?status=eq.apartado&order=created_at.desc&select=*,clientes(nombre,telefono,email),sucursales(nombre),pedido_items(*,variantes(*,productos(nombre,imagen_principal)))")
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


# OJO: estas rutas de un solo segmento (/solicitudes-*) deben ir ANTES de
# @router.get("/{id}") -- FastAPI hace match por orden de definicion, así
# que si quedan después, "/pedidos/solicitudes-total" se interpreta como
# id="solicitudes-total" y truena con "invalid input syntax for type uuid".
# (Bug real que tuvo el badge de Carritos sin datos hasta este fix.)
@router.get("/solicitudes-liberacion")
def listar_solicitudes_liberacion(_staff=Depends(require_staff)):
    """Ítems apartados que la clienta pidió quitar -- pendientes de aprobar/negar en el panel."""
    try:
        rows = supabase_get(
            "pedido_items?solicitud_liberar=eq.true"
            "&select=*,variantes(*,productos(nombre,imagen_principal)),"
            "pedidos(id,nombre_cliente,cliente_id,clientes(nombre,telefono))"
        ) or []
        return {"solicitudes": rows, "total": len(rows)}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.get("/comprobantes-pendientes")
def comprobantes_pendientes(_staff=Depends(require_staff)):
    """Cuántos comprobantes sin revisar tiene cada pedido (los que suben las clientas desde el portal)."""
    filas = supabase_get("pedido_comprobantes?revisado=eq.false&select=pedido_id&limit=2000") or []
    cuenta = {}
    for f in filas:
        cuenta[f["pedido_id"]] = cuenta.get(f["pedido_id"], 0) + 1
    return cuenta


@router.get("/comprobantes-resumen")
def comprobantes_resumen(_staff=Depends(require_staff)):
    """Todos los comprobantes de pago por pedido, revisados y por revisar: {pedido_id: {"total": n, "pendientes": m}} (para ver el historial)."""
    filas = supabase_get_all("pedido_comprobantes?select=pedido_id,revisado&order=created_at.desc") or []
    res = {}
    for f in filas:
        r = res.setdefault(f["pedido_id"], {"total": 0, "pendientes": 0})
        r["total"] += 1
        if f.get("revisado") is False:
            r["pendientes"] += 1
    return res


@router.get("/carritos-sin-existencia")
def carritos_sin_existencia(_staff=Depends(require_staff)):
    """Carritos (borrador o apartado) con pares SIN apartar que ya no hay en existencia, diciendo cuáles pares son:
    modelo, color, talla, cuántos piden y cuántos hay (suma de todas las sucursales, igual que la pantalla de Carritos)."""
    try:
        pedidos = supabase_get(
            "pedidos?status=in.(borrador,apartado)&order=created_at.desc&limit=400"
            "&select=id,status,clientes(nombre),nombre_cliente,pedido_items(variante_id,cantidad,reservado,variantes(color,talla,productos(nombre,sku_interno)))"
        ) or []
        vids = sorted({i["variante_id"] for p in pedidos for i in (p.get("pedido_items") or [])
                       if i.get("variante_id") and not i.get("reservado") and int(i.get("cantidad") or 0) > 0})
        stock = {}
        for k in range(0, len(vids), 100):
            for r in supabase_get(f"inventario?variante_id=in.({','.join(vids[k:k + 100])})&select=variante_id,cantidad&limit=5000") or []:
                stock[r["variante_id"]] = stock.get(r["variante_id"], 0) + int(r.get("cantidad") or 0)
        salida = []
        for p in pedidos:
            faltan = []
            for i in (p.get("pedido_items") or []):
                pide = int(i.get("cantidad") or 0)
                vid = i.get("variante_id")
                if not vid or i.get("reservado") or pide <= 0:
                    continue
                hay = stock.get(vid, 0)
                if hay < pide:
                    v = i.get("variantes") or {}
                    pr = v.get("productos") or {}
                    faltan.append({"nombre": pr.get("nombre") or "Producto", "sku": pr.get("sku_interno"), "color": v.get("color"),
                                   "talla": v.get("talla"), "pide": pide, "hay": hay})
            if faltan:
                salida.append({"id": p["id"], "estado": p.get("status"), "cliente": (p.get("clientes") or {}).get("nombre") or p.get("nombre_cliente") or "Sin cliente", "faltan": faltan})
        return salida
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.get("/solicitudes-total")
def solicitudes_total(_staff=Depends(require_staff)):
    """Conteo liviano de solicitudes pendientes (apartar + liberar) para el
    badge de "Carritos" en el menú del panel -- se sondea cada rato desde
    cualquier pantalla, así que no trae el detalle completo."""
    try:
        # Solo cuentan las solicitudes de carritos que siguen vivos (borrador o apartado): la pantalla de Carritos no muestra
        # los pedidos cancelados/enviados, y una solicitud huérfana de uno de ellos dejaba el aviso encendido sin nada que atender.
        _vivos = ("borrador", "apartado")
        apartar = supabase_get("pedido_items?solicitud_apartar=eq.true&reservado=eq.false&select=id,pedidos(status)") or []
        liberar = supabase_get("pedido_items?solicitud_liberar=eq.true&reservado=eq.true&select=id,pedidos(status)") or []
        vivas = [r for r in (apartar + liberar) if ((r.get("pedidos") or {}).get("status") in _vivos)]
        return {"total": len(vivas)}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.post("/{id}/confirmar-deposito")
def confirmar_deposito(id: str, datos: dict, _staff=Depends(require_staff)):
    """Convierte un apartado en pedido confirmado y descuenta inventario."""
    try:
        pedido = supabase_get(f"pedidos?id=eq.{id}")
        if not pedido:
            return JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
        if pedido[0].get("status") != "apartado":
            return JSONResponse(status_code=400, content={"error": "Solo se pueden confirmar apartados"})
        items = supabase_get(f"pedido_items?pedido_id=eq.{id}&select=*,variantes(*,productos(nombre))")
        sucursal_id = pedido[0].get("sucursal_id")
        for item in items:
            variante_id = item.get("variante_id")
            cantidad = item.get("cantidad", 1)
            if variante_id and sucursal_id:
                # ajuste ATÓMICO (función SQL ajustar_inventario): dos ventas simultáneas ya no se pisan
                _aj = inventario_ajustar(variante_id, sucursal_id, -cantidad)
                if _aj:
                    supabase_post("movimientos_inventario", {
                        "tipo": "venta",
                        "variante_id": variante_id,
                        "sucursal_id": sucursal_id,
                        "cantidad": -cantidad,
                        "motivo": f"Confirmación apartado {id}"
                    })
        forma_pago = datos.get("forma_pago", pedido[0].get("forma_pago", "efectivo"))
        import datetime as _dt
        supabase_patch(f"pedidos?id=eq.{id}", {
            "status": "confirmado", "forma_pago": forma_pago,
            "confirmado_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        })
        _enviar_confirmacion_wa(pedido[0], items)
        return {"ok": True}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@router.post("/{id}/cerrar-apartado")
def cerrar_apartado(id: str, datos: dict, credentials: HTTPAuthorizationCredentials = Depends(bearer_opcional)):
    """La clienta cierra su apartado desde el portal y elige cómo va a pagar.
    No toca inventario (ya se descontó al aprobar el apartado) -- solo pasa el
    pedido a pendiente_pago con la forma de pago elegida. El pago real se
    confirma aparte: por transferencia el dueño lo checa manual, por tarjeta
    el webhook de MercadoPago lo marca al aprobarse.

    Importante: además quita la marca "[carrito-respaldo]" de notas. Ese
    pedido deja de ser "el carrito en vivo" y se convierte en un pedido real
    cerrado -- si se dejara la marca, el portal lo seguiría tratando como el
    carrito activo (reutilizándolo para lo próximo que agregue la clienta) y
    a la vez el cliente lo vería listado en "Mis pedidos" con status
    desincronizado."""
    _exigir_dueno_pedido(id, credentials)
    try:
        forma_pago = (datos.get("forma_pago") or "").strip()
        if forma_pago not in ("transferencia", "tarjeta"):
            return JSONResponse(status_code=400, content={"error": "forma_pago debe ser 'transferencia' o 'tarjeta'"})
        pedido = supabase_get(f"pedidos?id=eq.{id}")
        if not pedido:
            return JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
        if pedido[0].get("status") != "apartado":
            return JSONResponse(status_code=400, content={"error": "Solo se puede cerrar un pedido que ya está apartado"})
        update = {"status": "pendiente_pago", "forma_pago": forma_pago}
        if pedido[0].get("notas") == "[carrito-respaldo]":
            update["notas"] = None
        supabase_patch(f"pedidos?id=eq.{id}", update)
        return {"ok": True}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.get("/pendientes")
def pedidos_pendientes(_staff=Depends(require_staff)):
    """Pedidos con pago pendiente (OXXO/SPEI) — para el panel de seguimiento."""
    import datetime as _dt
    try:
        _q = ("&select=id,created_at,total,forma_pago,email_cliente,nombre_cliente,telefono_cliente,recordatorio_pago_enviado_at"
              "&order=created_at.desc&limit=200")
        try:   # `oculto`: pedidos repetidos por error que se quitan de la vista (si la columna no está en caché, se reintenta sin filtro)
            rows = supabase_get("pedidos?status=eq.pendiente_pago&oculto=eq.false" + _q) or []
        except Exception:
            rows = supabase_get("pedidos?status=eq.pendiente_pago" + _q) or []
        ahora = _dt.datetime.now(_dt.timezone.utc)
        for p in rows:
            try:
                creado = _dt.datetime.fromisoformat(p["created_at"].replace("Z", "+00:00"))
                p["horas_pendiente"] = round((ahora - creado).total_seconds() / 3600, 1)
            except Exception:
                p["horas_pendiente"] = None
        return {"ok": True, "pedidos": rows, "total": len(rows)}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


def _get_pedido_pendiente(id: str):
    rows = supabase_get(f"pedidos?id=eq.{id}&select=*&limit=1")
    if not rows:
        return None, JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
    p = rows[0]
    if p.get("status") != "pendiente_pago":
        return None, JSONResponse(status_code=400, content={"error": "El pedido no está pendiente de pago"})
    return p, None

def _marcar_recordatorio(id: str):
    import datetime as _dt
    try:
        supabase_patch(f"pedidos?id=eq.{id}", {"recordatorio_pago_enviado_at": _dt.datetime.now(_dt.timezone.utc).isoformat()})
    except Exception:
        pass

@router.post("/{id}/recordatorio-email")
def recordatorio_email(id: str, datos: dict = {}, _staff=Depends(require_staff)):
    """Envía recordatorio de pago por email. Acepta mensaje personalizado en datos.mensaje."""
    try:
        from email_utils import enviar_email, email_pedido_pendiente_spei, _base_html
        p, err = _get_pedido_pendiente(id)
        if err: return err
        email_cliente = p.get("email_cliente", "")
        if not email_cliente:
            return JSONResponse(status_code=400, content={"error": "El pedido no tiene email"})

        msg_personalizado = (datos.get("mensaje") or "").strip()[:600]
        # Misma plantilla que los demás correos (fotos, total, WhatsApp). El mensaje personal va escapado dentro de la plantilla.
        items = supabase_get(f"pedido_items?pedido_id=eq.{id}&select=*,variantes(color,talla,foto_url,productos(nombre,imagen_principal))") or []
        from email_utils import email_resumen_carrito
        subj, html = email_resumen_carrito(p, items, 0.0, "pago", msg_personalizado)

        ok = enviar_email(email_cliente, subj, html, tipo="recordatorio_pago")
        if not ok:
            return JSONResponse(status_code=502, content={"error": "El correo no se pudo enviar — revisa el registro de correo en el panel."})
        _marcar_recordatorio(id)
        return {"ok": True, "enviado_a": email_cliente}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@router.post("/{id}/recordatorio-whatsapp")
def recordatorio_whatsapp(id: str, datos: dict = {}, _staff=Depends(require_staff)):
    """
    Envía recordatorio de pago por WhatsApp usando una plantilla UTILITY aprobada.
    Los mensajes de texto libre fallan con error 131047 si el cliente no respondió en 24h.
    datos.plantilla = nombre de la plantilla a usar (default: recordatorio_pago_pendiente)
    datos.idioma    = código de idioma (default: es_MX)
    """
    try:
        from routers.chatbot import enviar_whatsapp_plantilla
        p, err = _get_pedido_pendiente(id)
        if err: return err
        tel_cliente    = p.get("telefono_cliente", "")
        nombre_cliente = p.get("nombre_cliente", "Cliente")
        metodo = (p.get("forma_pago") or "OXXO/SPEI").upper()
        total  = p.get("total", 0)
        if not tel_cliente:
            return JSONResponse(status_code=400, content={"error": "El pedido no tiene teléfono"})
        tel_limpio = "52" + tel_cliente.replace("+52","").replace("+","").strip().replace(" ","").replace("-","")
        nombre_corto = (nombre_cliente.split()[0] if nombre_cliente else "Cliente").capitalize()

        plantilla = (datos.get("plantilla") or "recordatorio_pago_pendiente").strip()
        idioma    = (datos.get("idioma")    or "es_MX").strip()

        wamid = enviar_whatsapp_plantilla(
            tel_limpio, plantilla, idioma,
            [nombre_corto, f"{float(total):.0f}", metodo]
        )
        if not wamid:
            return JSONResponse(status_code=500, content={
                "error": (
                    f"Meta rechazó el mensaje. Verifica que la plantilla '{plantilla}' "
                    "esté APROBADA en Meta Business. "
                    "Los mensajes de texto libre fallan si han pasado más de 24h desde la última respuesta del cliente (error 131047)."
                ),
                "code": "TEMPLATE_ERROR"
            })
        _marcar_recordatorio(id)
        return {"ok": True, "enviado_a": tel_limpio, "plantilla": plantilla}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

# Mantener endpoint combinado por compatibilidad
@router.post("/{id}/recordatorio-pago")
def enviar_recordatorio_pago(id: str, _staff=Depends(require_staff)):
    try:
        from email_utils import enviar_email, email_pedido_pendiente_spei
        p, err = _get_pedido_pendiente(id)
        if err: return err
        email_cliente = p.get("email_cliente", "")
        if not email_cliente:
            return JSONResponse(status_code=400, content={"error": "El pedido no tiene email"})
        subj, html = email_pedido_pendiente_spei(p)
        ok = enviar_email(email_cliente, subj, html, tipo="pedido_pendiente_spei")
        if not ok:
            return JSONResponse(status_code=502, content={"error": "El correo no se pudo enviar — revisa el registro de correo en el panel."})
        _marcar_recordatorio(id)
        return {"ok": True, "email": email_cliente}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@router.get("/canal/{canal}")
def pedidos_por_canal(canal: str, _staff=Depends(require_staff)):
    try:
        return supabase_get(f"pedidos?canal=eq.{canal}&select=*,clientes(nombre,telefono)")
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@router.get("/{id}")
def obtener_pedido(id: str, credentials: HTTPAuthorizationCredentials = Depends(bearer_opcional)):
    _exigir_dueno_pedido(id, credentials)
    try:
        return supabase_get(f"pedidos?id=eq.{id}&select=*,clientes(nombre,telefono,email),sucursales(nombre),pedido_items(*,variantes(*,productos(nombre,sku_interno,imagen_principal)))")
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@router.post("/")
def crear_pedido(pedido: dict, request: Request):
    from textos import limpiar_campos
    limpiar_campos(pedido, ("nombre_cliente", "telefono_cliente", "direccion_envio", "notas", "ciudad", "colonia", "referencias"))
    _credito_debitado = False   # para devolver el saldo si el pedido no llega a crearse
    _credito_cli_g = None
    _credito_monto_g = 0.0
    _credito_saldo_original = 0.0
    try:
        # Si viene un token de cliente válido (portal mayorista logueado), el
        # cliente_id SIEMPRE se toma del token, nunca de lo que mande el body --
        # si no, un cliente logueado podría armar un pedido a nombre de otro
        # cliente_id con solo cambiar el JSON. El checkout anónimo de la tienda
        # (menudeo, sin login) sigue igual: sin token, se respeta el body tal cual.
        auth_header = request.headers.get("authorization", "")
        _es_staff = False
        _cliente_verificado = False   # cliente_id respaldado por un token válido
        if auth_header.lower().startswith("bearer "):
            try:
                token_payload = verify_token(auth_header[7:])
                _es_staff = es_personal(token_payload)
                if token_payload.get("cliente_id") and not _es_staff:
                    pedido["cliente_id"] = token_payload["cliente_id"]
                    _cliente_verificado = True
            except Exception:
                pass  # token inválido/expirado -> se trata como anónimo, no se bloquea el checkout

        # Un cliente (tienda anónima o portal) nunca fija pagos/envío/marketplaces, ni crea
        # pedidos ya "confirmados", ni se salta el chequeo de stock eligiendo otro canal,
        # ni paga menos que el catálogo: se sanea todo aquí, en el servidor.
        if not _es_staff:
            for _k in list(pedido.keys()):
                if _k in _CAMPOS_SOLO_STAFF:
                    pedido.pop(_k, None)
            if pedido.get("status") not in _STATUS_CLIENTE_OK:
                pedido["status"] = "borrador"
            if (_cliente_verificado and pedido.get("canal") == "portal_mayoreo"
                    and pedido.get("status") == "pendiente_pago" and _cliente_sin_whatsapp(pedido.get("cliente_id"))):
                return JSONResponse(status_code=400, content={"error": _MSG_SIN_WHATSAPP, "code": "TELEFONO_REQUERIDO"})
            if (pedido.get("canal") or "") not in _CANALES_CLIENTE_OK:
                pedido["canal"] = "web"
            if pedido.get("forma_pago") not in _FORMAS_PAGO_CLIENTE_OK:
                pedido.pop("forma_pago", None)
            _items_raw = pedido.pop("items", None)
            pedido.update(limpiar_dict(pedido))
            if _items_raw:
                pedido["items"] = _items_raw
            if pedido.get("items"):
                try:
                    pedido["items"] = _sanear_items_cliente(pedido["items"])
                except ValueError as ve:
                    return JSONResponse(status_code=400, content={"error": str(ve)})
                _suma_items = sum(i["cantidad"] * i["precio_unitario"] for i in pedido["items"])
                # el total puede ser MAYOR (envío) pero nunca menor que la suma real de ítems
                pedido["total"] = round(max(float(pedido.get("total") or 0), _suma_items), 2)
                # La tienda mandaba el envío SOLO dentro del total (costo_envio quedaba en 0): "Mi cuenta" decía "Envío: Gratis"
                # y los reportes de envíos salían incompletos. La diferencia total - ítems es el envío cobrado.
                _envio_cobrado = round(pedido["total"] - _suma_items, 2)
                if _envio_cobrado > 0 and not float(pedido.get("costo_envio") or 0):
                    pedido["costo_envio"] = _envio_cobrado

        # Idempotencia del cierre de pedido del portal mayorista: un doble clic, un reintento o el carrito que reaparece
        # NO deben crear el mismo pedido otra vez (el 2026-10-04 una clienta llegó a tener 5 pedidos idénticos en 90 s).
        # Si ya hay un pedido pendiente de pago del mismo cliente, mismos pares y mismo total, de los últimos 10 minutos,
        # se devuelve ese. Va ANTES de tocar el saldo a favor para no descontarlo dos veces.
        if (pedido.get("canal") == "portal_mayoreo" and pedido.get("status") == "pendiente_pago"
                and pedido.get("cliente_id") and pedido.get("items") and not _es_staff):
            try:
                import datetime as _dt
                _desde = _up.quote((_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(minutes=10)).isoformat())
                _cands = supabase_get(
                    f"pedidos?cliente_id=eq.{pedido['cliente_id']}&canal=eq.portal_mayoreo&status=eq.pendiente_pago"
                    f"&created_at=gte.{_desde}&select=id,total,status,pedido_items(variante_id,cantidad)&order=created_at.desc&limit=5"
                ) or []
                _huella = sorted((str(i.get("variante_id")), int(i.get("cantidad") or 0)) for i in pedido["items"])
                for _c in _cands:
                    _huella_c = sorted((str(i.get("variante_id")), int(i.get("cantidad") or 0)) for i in (_c.get("pedido_items") or []))
                    if _huella_c == _huella:
                        return {"id": _c["id"], "total": _c.get("total"), "status": _c.get("status"), "duplicado_evitado": True}
            except Exception as _e:
                print(f"[pedidos] chequeo de duplicado omitido: {_e}")

        # Aplicar saldo a favor (nota de credito / referidos) si el cliente lo
        # pidio: el monto SIEMPRE se revalida aqui contra credito_disponible
        # real en la BD -- nunca se confia en el numero que mande el frontend,
        # para que nadie pueda descontarse mas credito del que en verdad tiene
        # con solo cambiar el JSON. Antes esto se mostraba en el carrito del
        # portal como descuento pero nunca se restaba del total que se cobraba
        # de verdad -- era puramente decorativo.
        _credito_aplicado = 0.0
        _credito_cliente_id = pedido.get("cliente_id")
        _saldo_real = 0.0
        # Solo con cliente_id respaldado por token (o personal): un anónimo que manda un
        # cliente_id ajeno en el body NO puede gastar el saldo de esa persona.
        if _credito_cliente_id and pedido.get("credito_aplicado") and (_cliente_verificado or _es_staff):
            try:
                _solicitado = float(pedido.get("credito_aplicado") or 0)
                _cli_rows = supabase_get(f"clientes?id=eq.{_credito_cliente_id}&select=credito_disponible")
                _saldo_real = float((_cli_rows[0].get("credito_disponible") if _cli_rows else 0) or 0)
                _credito_aplicado = max(0.0, min(_solicitado, _saldo_real, float(pedido.get("total") or 0)))
                if _credito_aplicado > 0:
                    # Compare-and-swap: solo descuenta si el saldo sigue siendo el que leímos
                    # (dos pedidos simultáneos ya no pueden gastar el mismo saldo dos veces).
                    _cas = supabase_patch(
                        f"clientes?id=eq.{_credito_cliente_id}&credito_disponible=eq.{_saldo_real:.2f}",
                        {"credito_disponible": round(_saldo_real - _credito_aplicado, 2)},
                    )
                    if _cas:
                        _credito_debitado = True
                        _credito_cli_g = _credito_cliente_id
                        _credito_monto_g = _credito_aplicado
                        _credito_saldo_original = _saldo_real
                        pedido["total"] = float(pedido.get("total") or 0) - _credito_aplicado
                    else:
                        _credito_aplicado = 0.0
            except Exception:
                _credito_aplicado = 0.0
        pedido.pop("credito_aplicado", None)  # nunca es columna real de pedidos

        # Idempotencia del carrito-respaldo del portal: si ya existe un borrador
        # de este tipo para el cliente, se reusa en vez de crear uno duplicado.
        # Sin esto, dos dispositivos del mismo cliente que nunca se habían
        # sincronizado entre sí (ej. agrega en la PC y en el celular sin haber
        # cargado antes el portal en el otro) creaban CADA UNO su propio
        # borrador -- cada dispositivo se quedaba escribiendo para siempre en su
        # copia, sin ver nunca lo que agregaba el otro. Es el bug real detrás de
        # "lo que agrego en la PC no aparece en el celular, y viceversa".
        if (pedido.get("status") == "borrador" and pedido.get("canal") == "portal_mayoreo"
                and pedido.get("notas") == "[carrito-respaldo]" and pedido.get("cliente_id")):
            existentes = supabase_get(
                f"pedidos?cliente_id=eq.{pedido['cliente_id']}&status=eq.borrador"
                "&canal=eq.portal_mayoreo&select=id,notas"
            ) or []
            existente = next((p for p in existentes if p.get("notas") == "[carrito-respaldo]"), None)
            if existente:
                return existente

        items = pedido.pop("items", [])
        # Capturar IP real del cliente para CAPI de Meta
        ip = (
            request.headers.get("x-forwarded-for", "").split(",")[0].strip()
            or request.headers.get("x-real-ip", "")
            or (request.client.host if request.client else "")
        )
        if ip and not pedido.get("client_ip_address"):
            pedido["client_ip_address"] = ip
        # Los campos de atribución/rastreo (ga_client_id, fbc, fbp, fbclid, gclid,
        # client_user_agent, client_ip_address, ciudad/estado/cp) ahora SÍ se
        # persisten como columnas, para que el webhook de pago —que relee el pedido
        # desde la BD— pueda reenviarlos en el Purchase server-side (Meta CAPI + GA4 MP)
        # y recuperar la fuente original de la conversión.
        canal = pedido.get("canal") or ""
        status_nuevo = pedido.get("status") or ""
        # Pedidos de tienda online deben traer ítems; si llegan vacíos es un error
        # del cliente. Excepción: los BORRADORES (carritos) pueden nacer vacíos y
        # llenarse con /items después -- es justo lo que hace el respaldo del
        # carrito del portal y el carrito compartido creado desde el panel; sin
        # esto, esos borradores se rechazaban con 400 y el respaldo fallaba callado.
        if not items and canal not in ("sucursal", "whatsapp") and status_nuevo != "borrador":
            return JSONResponse(status_code=400, content={"error": "El pedido no tiene productos"})

        # Validar stock real ANTES de crear el pedido — solo para el checkout web
        # (autoservicio, nadie revisa antes de confirmar). El inventario no se
        # descuenta hasta que el pago quede aprobado (ver pagos.py), así que sin
        # este chequeo se podía comprar una variante agotada días atrás sin que
        # nada lo impidiera (pasó con un pedido real: item sin existencia desde
        # 4 días antes de la compra).
        if canal in ("web", "") and items:
            faltantes = []
            for item in items:
                variante_id = item.get("variante_id")
                if not variante_id:
                    continue
                cantidad_pedida = item.get("cantidad", 1) or 1
                inv_rows = supabase_get(f"inventario?variante_id=eq.{variante_id}&select=cantidad") or []
                disponible = sum(r.get("cantidad", 0) or 0 for r in inv_rows)
                if cantidad_pedida > disponible:
                    etiqueta = f"{item.get('nombre','Producto')} {item.get('color') or ''} talla {item.get('talla') or ''}".strip()
                    faltantes.append(f"{etiqueta} (disponibles: {disponible})")
            if faltantes:
                return JSONResponse(status_code=409, content={
                    "error": "Uno o más productos ya no tienen existencia suficiente: " + "; ".join(faltantes)
                })

        # Upsert cliente web: si no viene cliente_id pero sí email, buscar o crear en clientes
        if not pedido.get("cliente_id") and pedido.get("email_cliente"):
            try:
                email_c = pedido["email_cliente"].strip()
                tel_c   = pedido.get("telefono_cliente", "").strip()
                nombre_c = pedido.get("nombre_cliente", "").strip()
                # Solo se liga a un cliente existente si el correo/teléfono lo identifica de forma ÚNICA: hay 55 mayoristas
                # con el mismo correo genérico del negocio y antes una compra con ese correo se pegaba a uno cualquiera.
                cli_existente = supabase_get(f"clientes?email=eq.{_up.quote(email_c, safe='')}&select=id&limit=2") or []
                if len(cli_existente) != 1:
                    cli_existente = []
                if not cli_existente and tel_c:
                    cli_existente = supabase_get(f"clientes?telefono=eq.{_up.quote(tel_c, safe='')}&select=id&limit=2") or []
                    if len(cli_existente) != 1:
                        cli_existente = []
                    # mismo teléfono escrito distinto (con +52, espacios o guiones): se compara por los últimos 10 dígitos
                    t10_c = "".join(ch for ch in tel_c if ch.isdigit())[-10:]
                    if not cli_existente and len(t10_c) == 10:
                        cand = supabase_get(f"clientes?activo=eq.true&telefono=like.*{t10_c[-4:]}&select=id,telefono&limit=50") or []
                        cand = [x for x in cand if "".join(ch for ch in str(x.get("telefono") or "") if ch.isdigit())[-10:] == t10_c]
                        if len(cand) == 1:
                            cli_existente = [{"id": cand[0]["id"]}]
                if cli_existente:
                    pedido["cliente_id"] = cli_existente[0]["id"]
                else:
                    nuevo_cli = supabase_post("clientes", {
                        "nombre": nombre_c,
                        "email": email_c,
                        "telefono": tel_c,
                        "tipo": "menudeo",
                        "activo": True,
                        "origen": "tienda"
                    })
                    if nuevo_cli:
                        pedido["cliente_id"] = nuevo_cli[0]["id"]
            except Exception as e:
                print(f"[pedidos] Error upsert cliente web: {e}")

        # Los campos de atribución/rastreo son opcionales (analítica Meta CAPI / GA4).
        # Si PostgREST tiene el schema cache desactualizado retorna PGRST204; en ese caso
        # insertamos sin esos campos y luego hacemos PATCH para no perder la atribución.
        ATRIBUCION_KEYS = (
            "ga_client_id", "ga_session_id", "fbc", "fbp", "fbclid", "gclid",
            "client_user_agent", "client_ip_address",
            "ciudad_cliente", "estado_cliente", "cp_cliente",
            "utm_source", "utm_medium", "utm_campaign", "referrer_origen",
        )
        atribucion_para_patch = None
        try:
            resultado = supabase_post("pedidos", pedido)
        except Exception as e:
            msg = str(e)
            if "PGRST204" in msg or "schema cache" in msg:
                atribucion_para_patch = {k: v for k, v in pedido.items() if k in ATRIBUCION_KEYS and v}
                pedido_min = {k: v for k, v in pedido.items() if k not in ATRIBUCION_KEYS}
                print("[pedidos] Cache de esquema desfasado; reintentando sin campos de atribución")
                resultado = supabase_post("pedidos", pedido_min)
            else:
                raise
        if resultado and len(resultado) > 0:
            pedido_id = resultado[0]["id"]
            # Si el insert fue sin atribución (fallback), parchamos ahora para no perderla
            if atribucion_para_patch:
                try:
                    supabase_patch(f"pedidos?id=eq.{pedido_id}", atribucion_para_patch)
                    print(f"[pedidos] Atribución guardada via PATCH para pedido {pedido_id}")
                except Exception as pe:
                    print(f"[pedidos] No se pudo guardar atribución via PATCH: {pe}")
            for item in items:
                item["pedido_id"] = pedido_id
                supabase_post("pedido_items", item)
            # El carrito ya se volvió pedido: se retira el borrador que lo respaldaba. Si no, el carrito reaparece
            # en el portal y la clienta vuelve a cerrar el mismo pedido (así se llegaron a crear 5 iguales).
            # No se toca si algún par ya está reservado/apartado.
            if canal == "portal_mayoreo" and status_nuevo == "pendiente_pago" and pedido.get("cliente_id") and _cliente_verificado:
                try:
                    _bors = supabase_get(
                        f"pedidos?cliente_id=eq.{pedido['cliente_id']}&status=eq.borrador&canal=eq.portal_mayoreo"
                        f"&notas=eq.{_up.quote('[carrito-respaldo]', safe='')}&select=id,pedido_items(reservado)"
                    ) or []
                    for _b in _bors:
                        if any(i.get("reservado") for i in (_b.get("pedido_items") or [])):
                            continue
                        supabase_patch(f"pedidos?id=eq.{_b['id']}", {"status": "cancelado"})
                except Exception as _e_car:
                    print(f"[pedidos] no se pudo retirar el carrito respaldado: {_e_car}")
            if _credito_aplicado > 0:
                try:
                    _nuevo_saldo = round(_saldo_real - _credito_aplicado, 2)
                    supabase_post("clientes_creditos_historial", {
                        "cliente_id": _credito_cliente_id,
                        "monto": -_credito_aplicado,
                        "tipo": "aplicado_pedido",
                        "pedido_id": pedido_id,
                        "saldo_despues": _nuevo_saldo,
                    })
                except Exception as e_credito:
                    print(f"[pedidos] Error aplicando credito: {e_credito}")
            # Aviso push al panel. Los pedidos web (checkout) siempre nacen como
            # "borrador" hasta que el pago se confirma (eso avisa pagos.py); aquí
            # solo interesan los que YA llegan confirmados (mostrador/WhatsApp/
            # mayoreo manual), para no alertar por cada carrito sin pagar.
            status_creado = resultado[0].get("status")
            if status_creado not in ("borrador", "checkout_iniciado"):
                try:
                    from routers.push import enviar_push
                    nombre_cli = resultado[0].get("nombre_cliente") or "Cliente"
                    enviar_push(
                        titulo="🛍️ Nuevo pedido",
                        cuerpo=f"{nombre_cli} — ${float(resultado[0].get('total') or 0):.0f} MXN",
                        url="/?modulo=pedidos",
                        sitio="panel",
                    )
                except Exception as e_push:
                    print(f"[push] Error avisando pedido nuevo: {e_push}")
            _credito_debitado = False  # el pedido existe: el descuento de saldo ya es definitivo
            return resultado[0]
        return JSONResponse(status_code=500, content={"error": "Error creando pedido"})
    except Exception as e:
        if _credito_debitado and _credito_cli_g:
            try:  # el pedido no se creó: devolver el saldo descontado
                supabase_patch(f"clientes?id=eq.{_credito_cli_g}", {"credito_disponible": round(_credito_saldo_original, 2)})
            except Exception as e_dev:
                print(f"[pedidos] No se pudo devolver el crédito a {_credito_cli_g}: {e_dev}")
        print(f"ERROR crear_pedido: {str(e)}")
        import traceback
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"error": str(e)})

@router.patch("/{id}")
def actualizar_pedido(id: str, pedido: dict, credentials: HTTPAuthorizationCredentials = Depends(bearer_opcional)):
    _exigir_dueno_pedido(id, credentials)
    try:
        if _es_staff_cred(credentials) or not credentials:
            # (sin credentials solo llega aquí con AUTH_ENFORCE=0: despliegue seguro)
            if "status" in pedido:
                _ant = (supabase_get(f"pedidos?id=eq.{id}&select=status") or [{}])[0].get("status")
                if _ant != pedido["status"]:
                    _historial(id, "estado", f"{_ant} → {pedido['status']}", _quien(payload_opcional(credentials)))
            _resp = supabase_patch(f"pedidos?id=eq.{id}", pedido)
            if pedido.get("status") in ("pagado", "confirmado", "enviado", "entregado"):
                _avisar_compra_meta_whatsapp(id)
            return _resp
        # Cliente dueño: solo datos de envío/pago de un pedido que aún no se cierra.
        actual = supabase_get(f"pedidos?id=eq.{id}&select=status,costo_envio") or [{}]
        if actual[0].get("status") not in _STATUS_EDITABLE_CLIENTE:
            return JSONResponse(status_code=403, content={"error": "El pedido ya no se puede modificar"})
        permitido = {k: v for k, v in pedido.items() if k in (
            "total", "costo_envio", "envio_pendiente_coordinar", "comentarios",
            "direccion_envio", "notas", "forma_pago")}
        if "forma_pago" in permitido and permitido["forma_pago"] not in _FORMAS_PAGO_CLIENTE_OK:
            permitido.pop("forma_pago")
        if "costo_envio" in permitido:
            try:
                permitido["costo_envio"] = max(0.0, float(permitido["costo_envio"] or 0))
            except (TypeError, ValueError):
                permitido.pop("costo_envio")
        if "total" in permitido:
            # El total nunca baja de (suma real de ítems + envío − crédito ya aplicado).
            items = supabase_get(f"pedido_items?pedido_id=eq.{id}&select=cantidad,precio_unitario") or []
            suma = sum(float(i.get("cantidad") or 0) * float(i.get("precio_unitario") or 0) for i in items)
            envio = float(permitido.get("costo_envio", actual[0].get("costo_envio")) or 0)
            piso = round(suma + envio - _credito_aplicado_a_pedido(id), 2)
            # El total lo manda el servidor: pares + envío − crédito. Antes aceptaba el que mandara el navegador del portal si era MAYOR,
            # y un carrito viejo abierto en el celular de la clienta inflaba el total (ticket de $5,700 con pares que suman $4,560).
            permitido["total"] = piso
        permitido = limpiar_dict(permitido)
        if not permitido:
            return {"ok": True}
        return supabase_patch(f"pedidos?id=eq.{id}", permitido)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

def _avisar_compra_meta_whatsapp(pedido_id: str):
    """En segundo plano (no frena la respuesta): si es un pedido de WhatsApp recién cerrado, se le avisa a Meta de la compra."""
    import threading

    def _hilo():
        try:
            from routers.pagos import enviar_compra_whatsapp_meta
            enviar_compra_whatsapp_meta(pedido_id)
        except Exception as e:
            print(f"[CAPI] aviso de compra por WhatsApp falló: {e}")
    threading.Thread(target=_hilo, daemon=True).start()


def _recalcular_total_pedido(pedido_id):
    """Recalcula pedidos.total/subtotal desde la suma real de pedido_items --
    se llama después de agregar/editar/quitar un ítem para que no se quede
    desincronizado. La tarjeta de la lista general de Carritos (cargarCarritos
    en el panel) lee pedidos.total directo, sin sumar los items en vivo --
    si esto no corre, esa tarjeta se queda mostrando $0 aunque el carrito
    en detalle sí tenga pares (que sí se calcula en vivo ahí)."""
    try:
        items = supabase_get(f"pedido_items?pedido_id=eq.{pedido_id}&select=cantidad,precio_unitario") or []
        total = sum(float(i.get("cantidad") or 0) * float(i.get("precio_unitario") or 0) for i in items)
        supabase_patch(f"pedidos?id=eq.{pedido_id}", {"total": round(total, 2), "subtotal": round(total, 2)})
    except Exception:
        pass

@router.post("/{id}/items")
def agregar_item(id: str, item: dict, credentials: HTTPAuthorizationCredentials = Depends(bearer_opcional)):
    _exigir_dueno_pedido(id, credentials)
    try:
        if not _es_staff_cred(credentials):
            try:
                item = _sanear_items_cliente([item])[0]
            except ValueError as ve:
                return JSONResponse(status_code=400, content={"error": str(ve)})
        item["pedido_id"] = id
        _hist_staff = _es_staff_cred(credentials)
        # El POS mandaba solo variante/cantidad/precio: 963 renglones de sucursal quedaron sin nombre, color ni talla
        # (se veían en blanco en búsquedas, lista de surtido y reportes). Si faltan, se completan desde la variante.
        if item.get("variante_id") and not (item.get("nombre") and item.get("talla")):
            try:
                _v = (supabase_get(f"variantes?id=eq.{item['variante_id']}&select=color,talla,productos(nombre)") or [None])[0]
                if _v:
                    item["nombre"] = item.get("nombre") or ((_v.get("productos") or {}).get("nombre") or "")
                    item["color"] = item.get("color") or (_v.get("color") or "")
                    item["talla"] = item.get("talla") or (_v.get("talla") or "")
            except Exception as _e:
                print(f"[pedidos] no se pudo completar nombre/talla del item: {_e}")
        resultado = supabase_post("pedido_items", item)
        _recalcular_total_pedido(id)
        if _hist_staff:
            _historial(id, "agrego_par", f"{item.get('nombre') or ''} {item.get('color') or ''} T{item.get('talla') or ''} x{item.get('cantidad') or 1}".strip(), _quien(payload_opcional(credentials)))
        return resultado
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@router.get("/{id}/items")
def obtener_items(id: str, credentials: HTTPAuthorizationCredentials = Depends(bearer_opcional)):
    _exigir_dueno_pedido(id, credentials)
    try:
        base = f"pedido_items?pedido_id=eq.{id}&select=*,variantes(*,productos(nombre,sku_interno,imagen_principal))"
        try:
            # En el orden en que se fueron agregando (lo nuevo al final). Sin orden la base los devolvía como le saliera
            # y al agregar un par aparecía en medio de la lista.
            return supabase_get(base + "&order=created_at.asc,id.asc")
        except Exception as e_orden:
            print(f"[pedidos] items sin orden por fecha (¿esquema sin recargar?): {e_orden}")
            return supabase_get(base)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@router.patch("/{id}/items/{item_id}")
def actualizar_item(id: str, item_id: str, datos: dict, _staff=Depends(require_staff)):
    """Modifica cantidad y/o precio de un ítem. Si el pedido está confirmado ajusta inventario."""
    try:
        pedido = supabase_get(f"pedidos?id=eq.{id}")
        if not pedido:
            return JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
        item_actual = supabase_get(f"pedido_items?id=eq.{item_id}&pedido_id=eq.{id}")
        if not item_actual:
            return JSONResponse(status_code=404, content={"error": "Ítem no encontrado"})

        cantidad_anterior = item_actual[0].get("cantidad", 0)
        nueva_cantidad = datos.get("cantidad", cantidad_anterior)
        nuevo_precio = datos.get("precio_unitario", item_actual[0].get("precio_unitario", 0))
        nuevo_subtotal = nueva_cantidad * nuevo_precio

        # Un par ya apartado (reservado) tiene su stock descontado: cambiarle la cantidad debe mover el inventario
        # igual que en un pedido confirmado (antes el apartado quedaba con stock desfasado).
        _descuenta_stock = pedido[0].get("status") in ("confirmado", "pagado") or bool(item_actual[0].get("reservado"))
        _diff = int(nueva_cantidad) - int(cantidad_anterior)
        if _descuenta_stock and _diff > 0 and item_actual[0].get("variante_id") and pedido[0].get("sucursal_id"):
            _inv = supabase_get(
                f"inventario?variante_id=eq.{item_actual[0]['variante_id']}&sucursal_id=eq.{pedido[0]['sucursal_id']}&select=cantidad"
            ) or []
            if (_inv[0]["cantidad"] if _inv else 0) < _diff:
                return JSONResponse(status_code=409, content={"error": "No hay existencia suficiente para aumentar esa cantidad"})

        supabase_patch(f"pedido_items?id=eq.{item_id}", {
            "cantidad": nueva_cantidad,
            "precio_unitario": nuevo_precio,
            "subtotal": nuevo_subtotal
        })

        # Ajustar inventario si el pedido ya estaba confirmado (o el par está apartado)
        if _descuenta_stock:
            variante_id = item_actual[0].get("variante_id")
            sucursal_id = pedido[0].get("sucursal_id")
            diff = nueva_cantidad - cantidad_anterior  # positivo = más pares (descontar), negativo = devolver
            if variante_id and sucursal_id and diff != 0:
                # ajuste ATÓMICO (función SQL ajustar_inventario): dos ventas simultáneas ya no se pisan
                _aj = inventario_ajustar(variante_id, sucursal_id, -diff)
                if _aj:
                    supabase_post("movimientos_inventario", {
                        "tipo": "ajuste",
                        "variante_id": variante_id,
                        "sucursal_id": sucursal_id,
                        "cantidad": -diff,
                        "motivo": f"Edición pedido {id}"
                    })

        _recalcular_total_pedido(id)
        return {"ok": True}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@router.delete("/{id}/items/{item_id}")
def eliminar_item(id: str, item_id: str, forzar: bool = False, credentials: HTTPAuthorizationCredentials = Depends(bearer_opcional)):
    """Elimina un ítem del pedido. Si estaba confirmado o reservado (apartado) devuelve el stock.
    Un ítem ya apartado (reservado=true) no se puede quitar sin pasar forzar=true --
    esa es la autorización del panel; el portal del cliente nunca manda ese flag, así que
    cuando la clienta intenta quitar un par ya apartado, esto la rechaza (409/RESERVADO) y
    el portal debe usar /solicitar-liberacion en su lugar."""
    _exigir_dueno_pedido(id, credentials)
    if forzar and not _es_staff_cred(credentials):
        forzar = False  # solo el personal puede forzar; un cliente nunca
    try:
        pedido = supabase_get(f"pedidos?id=eq.{id}")
        if not pedido:
            return JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
        item_actual = supabase_get(f"pedido_items?id=eq.{item_id}&pedido_id=eq.{id}")
        if not item_actual:
            return JSONResponse(status_code=404, content={"error": "Ítem no encontrado"})

        reservado = bool(item_actual[0].get("reservado"))
        if reservado and not forzar:
            return JSONResponse(status_code=409, content={
                "error": "Este par ya está apartado y no se puede quitar sin autorización.",
                "code": "RESERVADO"
            })

        cantidad = item_actual[0].get("cantidad", 0)
        supabase_delete(f"pedido_items?id=eq.{item_id}")
        if _es_staff_cred(credentials):
            _historial(id, "quito_par", f"{item_actual[0].get('nombre') or ''} {item_actual[0].get('color') or ''} T{item_actual[0].get('talla') or ''} x{cantidad}".strip(), _quien(payload_opcional(credentials)))

        # Devolver stock si ya estaba confirmado/pagado, o si el ítem estaba
        # reservado por un apartado aprobado (el stock se descontó al aprobar).
        if pedido[0].get("status") in ("confirmado", "pagado") or reservado:
            variante_id = item_actual[0].get("variante_id")
            sucursal_id = pedido[0].get("sucursal_id")
            if variante_id and sucursal_id and cantidad > 0:
                # ajuste ATÓMICO (función SQL ajustar_inventario): dos ventas simultáneas ya no se pisan
                _aj = inventario_ajustar(variante_id, sucursal_id, cantidad)
                if _aj:
                    supabase_post("movimientos_inventario", {
                        "tipo": "ajuste",
                        "variante_id": variante_id,
                        "sucursal_id": sucursal_id,
                        "cantidad": cantidad,
                        "motivo": f"Eliminación ítem pedido {id}" + (" (apartado liberado)" if reservado else "")
                    })

        _recalcular_total_pedido(id)
        return {"ok": True}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.post("/{id}/items/solicitar-apartado")
def solicitar_apartado_items(id: str, datos: dict, credentials: HTTPAuthorizationCredentials = Depends(bearer_opcional)):
    """La clienta selecciona pares específicos del carrito y pide que se
    aparten. NO descuenta stock ni reserva nada todavía -- solo marca esos
    ítems para que el dueño los vea agrupados y decida aprobarlos desde el
    panel (aprobar-apartado prioriza los que tengan esta bandera)."""
    _exigir_dueno_pedido(id, credentials)
    if not _es_staff_cred(credentials) and _cliente_sin_whatsapp(_cliente_de_pedido(id)):
        return JSONResponse(status_code=400, content={"error": _MSG_SIN_WHATSAPP, "code": "TELEFONO_REQUERIDO"})
    try:
        item_ids = datos.get("item_ids") or []
        if not item_ids:
            return JSONResponse(status_code=400, content={"error": "No se enviaron ítems"})
        marcados = 0
        for iid in item_ids:
            r = supabase_patch(f"pedido_items?id=eq.{iid}&pedido_id=eq.{id}&reservado=eq.false", {"solicitud_apartar": True})
            if r:
                marcados += 1
        if marcados:
            try:
                from routers.push import enviar_push
                pedido = supabase_get(f"pedidos?id=eq.{id}&select=*,clientes(nombre)")
                nombre_cli = (pedido[0].get("clientes") or {}).get("nombre") if pedido else None
                enviar_push(
                    titulo="🙋 Solicitud de apartado",
                    cuerpo=f"{nombre_cli or 'Una clienta'} pidió apartar {marcados} par(es)",
                    url="/?modulo=carritos",
                    sitio="panel",
                )
            except Exception as e_push:
                print(f"[push] Error avisando solicitud de apartado: {e_push}")
        return {"ok": True, "items": marcados}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.post("/{id}/items/{item_id}/solicitar-liberacion")
def solicitar_liberacion_item(id: str, item_id: str, credentials: HTTPAuthorizationCredentials = Depends(bearer_opcional)):
    """La clienta pide quitar un par ya apartado -- no se borra solo, queda
    marcado para que el dueño lo autorice desde el panel."""
    _exigir_dueno_pedido(id, credentials)
    try:
        item_actual = supabase_get(f"pedido_items?id=eq.{item_id}&pedido_id=eq.{id}")
        if not item_actual:
            return JSONResponse(status_code=404, content={"error": "Ítem no encontrado"})
        supabase_patch(f"pedido_items?id=eq.{item_id}", {"solicitud_liberar": True})
        try:
            from routers.push import enviar_push
            pedido = supabase_get(f"pedidos?id=eq.{id}&select=*,clientes(nombre)")
            nombre_cli = (pedido[0].get("clientes") or {}).get("nombre") if pedido else None
            enviar_push(
                titulo="⚠️ Solicitud de liberación",
                cuerpo=f"{nombre_cli or 'Una clienta'} pidió quitar un par apartado",
                url="/?modulo=carritos",
                sitio="panel",
            )
        except Exception as e_push:
            print(f"[push] Error avisando solicitud de liberación: {e_push}")
        return {"ok": True}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.post("/{id}/items/{item_id}/rechazar-liberacion")
def rechazar_liberacion_item(id: str, item_id: str, _staff=Depends(require_staff)):
    """El dueño niega la solicitud de la clienta -- el par se queda apartado."""
    try:
        supabase_patch(f"pedido_items?id=eq.{item_id}&pedido_id=eq.{id}", {"solicitud_liberar": False})
        return {"ok": True}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})



@router.post("/{id}/aprobar-apartado")
def aprobar_apartado(id: str, datos: dict = {}, _staff=Depends(require_staff)):
    """Reserva de verdad el inventario de los pares del carrito: los descuenta
    de `inventario` y los marca reservado=true en pedido_items. El pedido pasa
    a status='apartado'. Si se llama de nuevo sobre un pedido ya apartado (p.ej.
    la clienta agregó más pares después), solo procesa los ítems nuevos --
    los ya reservados no se vuelven a descontar."""
    try:
        pedido = supabase_get(f"pedidos?id=eq.{id}")
        if not pedido:
            return JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
        p = pedido[0]
        if p.get("status") not in ("borrador", "apartado"):
            return JSONResponse(status_code=400, content={
                "error": "Solo se pueden aprobar carritos en borrador, o agregar más pares a uno ya apartado."
            })

        sucursal_id = p.get("sucursal_id")
        if not sucursal_id:
            suc = supabase_get("sucursales?activa=eq.true&select=id&limit=1") or []
            if not suc:
                return JSONResponse(status_code=400, content={"error": "No hay ninguna sucursal activa configurada"})
            sucursal_id = suc[0]["id"]

        items = supabase_get(f"pedido_items?pedido_id=eq.{id}") or []
        sin_reservar = [it for it in items if not it.get("reservado")]
        # Si la clienta pidió pares específicos ("Enviar para apartar" en el
        # portal), aprobar solo esos -- deja el resto del carrito intacto para
        # que siga decidiendo/agregando. Si no hay ninguna solicitud puntual
        # (ej. un carrito armado a mano en el POS), se aprueba todo lo pendiente
        # como antes.
        solicitados = [it for it in sin_reservar if it.get("solicitud_apartar")]
        nuevos = solicitados if solicitados else sin_reservar

        faltantes = []
        for it in nuevos:
            variante_id = it.get("variante_id")
            if not variante_id:
                continue
            cantidad = it.get("cantidad", 1) or 1
            inv = supabase_get(f"inventario?variante_id=eq.{variante_id}&sucursal_id=eq.{sucursal_id}")
            disponible = inv[0]["cantidad"] if inv else 0
            if cantidad > disponible:
                etiqueta = f"{it.get('nombre','Producto')} {it.get('color') or ''} talla {it.get('talla') or ''}".strip()
                faltantes.append(f"{etiqueta} (disponibles: {disponible})")
        if faltantes:
            return JSONResponse(status_code=409, content={
                "error": "No hay existencia suficiente para apartar: " + "; ".join(faltantes)
            })

        for it in nuevos:
            variante_id = it.get("variante_id")
            cantidad = it.get("cantidad", 1) or 1
            if variante_id:
                # ajuste ATÓMICO (función SQL ajustar_inventario): dos ventas simultáneas ya no se pisan
                _aj = inventario_ajustar(variante_id, sucursal_id, -cantidad)
                if _aj:
                    supabase_post("movimientos_inventario", {
                        "tipo": "apartado",
                        "variante_id": variante_id,
                        "sucursal_id": sucursal_id,
                        "cantidad": -cantidad,
                        "motivo": f"Apartado aprobado {id}"
                    })
            supabase_patch(f"pedido_items?id=eq.{it['id']}", {"reservado": True, "solicitud_apartar": False})

        import datetime as _dt
        update = {"status": "apartado", "sucursal_id": sucursal_id}
        if "anticipo" in datos:
            try:
                update["anticipo"] = float(datos["anticipo"])
            except Exception:
                pass
        dias = datos.get("dias_apartado")
        if dias:
            try:
                dias = int(dias)
                update["dias_apartado"] = dias
                update["apartado_hasta"] = (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(days=dias)).isoformat()
            except Exception:
                pass
        supabase_patch(f"pedidos?id=eq.{id}", update)
        # Avisar YA a MercadoLibre de la nueva existencia (antes esperaba al ciclo de 10 min y ahí podía venderse el mismo par)
        try:
            import threading as _th
            from routers.mercadolibre import empujar_stock_variantes as _ml_ya
            _th.Thread(target=_ml_ya, args=([it.get("variante_id") for it in nuevos],), daemon=True).start()
        except Exception as _e:
            print(f"[apartado] no se pudo avisar a ML: {_e}")
        return {"ok": True, "items_reservados": len(nuevos)}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@router.post("/{id}/confirmar")
def confirmar_pedido(id: str, datos: dict, _staff=Depends(require_staff)):
    try:
        pedido = supabase_get(f"pedidos?id=eq.{id}")
        if not pedido:
            return JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
        # Sin esta guarda, un doble clic (o confirmar otra vez un pedido ya cerrado) volvía a DESCONTAR el stock y cambiaba la
        # fecha de venta; confirmar un pedido cancelado lo "resucitaba" sin reservar nada.
        _estado_actual = pedido[0].get("status")
        if datos.get("validar_stock") and not datos.get("forzar"):
            # Existencia real en servidor para los pares NO apartados (los apartados ya descontaron su stock). El panel puede
            # reintentar con forzar=true si el personal decide vender aunque el sistema diga que no hay (inventario desajustado).
            _suc_val = pedido[0].get("sucursal_id")
            _faltan = []
            if _suc_val:
                for _it in (supabase_get(f"pedido_items?pedido_id=eq.{id}&select=variante_id,cantidad,reservado,nombre,color,talla") or []):
                    _cant = int(_it.get("cantidad") or 0)
                    if _it.get("reservado") or _cant <= 0 or not _it.get("variante_id"):
                        continue
                    _inv = supabase_get(f"inventario?variante_id=eq.{_it['variante_id']}&sucursal_id=eq.{_suc_val}&select=cantidad") or []
                    _disp = int(_inv[0]["cantidad"]) if _inv else 0
                    if _disp < _cant:
                        _faltan.append(f"{_it.get('nombre') or 'Producto'} {_it.get('color') or ''} T{_it.get('talla') or ''} (hay {_disp}, pide {_cant})".replace("  ", " "))
            if _faltan:
                return JSONResponse(status_code=409, content={"error": "Sin existencia suficiente: " + "; ".join(_faltan), "code": "SIN_EXISTENCIA", "faltantes": _faltan})
        if _estado_actual in ("confirmado", "pagado", "enviado", "entregado"):
            return JSONResponse(status_code=409, content={"error": f"Este pedido ya estaba {_estado_actual}: no se vuelve a descontar el stock."})
        if _estado_actual == "cancelado":
            return JSONResponse(status_code=409, content={"error": "Este pedido está cancelado: crea uno nuevo."})
        _historial(id, "confirmado", "Forma de pago: " + str(datos.get("forma_pago") or ("combinado" if datos.get("pagos") else "—")), _quien(_staff))
        # Traer items con nombre de producto para el mensaje de WhatsApp
        items = supabase_get(f"pedido_items?pedido_id=eq.{id}&select=*,variantes(*,productos(nombre))")
        sucursal_id = pedido[0].get("sucursal_id")
        for item in items:
            variante_id = item.get("variante_id")
            cantidad = item.get("cantidad", 1)
            # Los items "reservado" ya le bajaron su cantidad al inventario cuando
            # se aprobó el apartado (ver /{id}/apartar) -- si aquí se vuelve a
            # descontar, la pieza se resta dos veces por la misma venta.
            if item.get("reservado"):
                continue
            if variante_id and sucursal_id:
                # ajuste ATÓMICO (función SQL ajustar_inventario): dos ventas simultáneas ya no se pisan
                _aj = inventario_ajustar(variante_id, sucursal_id, -cantidad)
                if _aj:
                    # Una linea con cantidad negativa es un "cambio" (el cliente
                    # devuelve ese par en vez de comprarlo) — el stock sube en
                    # vez de bajar; se etiqueta distinto para que el historial
                    # de movimientos sea coherente (ver movimientos.py cambio_entrada).
                    es_cambio = cantidad < 0
                    supabase_post("movimientos_inventario", {
                        "tipo": "cambio_entrada" if es_cambio else "venta",
                        "variante_id": variante_id,
                        "sucursal_id": sucursal_id,
                        "cantidad": -cantidad,
                        "motivo": f"Cambio — devolución en pedido {id}" if es_cambio else f"Venta pedido {id}"
                    })
        import datetime as _dt
        # Pago combinado: la clienta paga con más de un método (ej. mitad
        # efectivo, mitad tarjeta). `pagos` es una lista [{forma_pago, monto}, ...]
        # -- si viene un solo renglón se guarda igual que siempre (forma_pago
        # simple); si vienen varios, forma_pago queda como "combinado" y el
        # desglose real se guarda en pagos_detalle para que caja/reportes lo
        # puedan explotar.
        pagos = datos.get("pagos")
        patch_data = {
            "status": "confirmado",
            "confirmado_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        }
        if isinstance(pagos, list) and len(pagos) > 0:
            pagos_limpios = [
                {"forma_pago": p.get("forma_pago"), "monto": float(p.get("monto") or 0)}
                for p in pagos if p.get("forma_pago") and float(p.get("monto") or 0) > 0
            ]
            if len(pagos_limpios) == 1:
                patch_data["forma_pago"] = pagos_limpios[0]["forma_pago"]
                patch_data["pagos_detalle"] = None
            elif len(pagos_limpios) > 1:
                patch_data["forma_pago"] = "combinado"
                patch_data["pagos_detalle"] = pagos_limpios
            else:
                patch_data["forma_pago"] = datos.get("forma_pago", "efectivo")
        else:
            patch_data["forma_pago"] = datos.get("forma_pago", "efectivo")

        # Envío del portal mayorista (calculado por peso, o 0 si es "por
        # cobrar") -- se guarda aparte del total de productos, no como un
        # pedido_item falso (eso rompería el descuento de inventario de
        # arriba, que solo mira items con variante_id real).
        envio = float(datos.get("envio", 0) or 0)
        # Cargo adicional fuera de productos/envío -- ej. cuando llega
        # mercancía de otra parte para empacar/consolidar aquí y se cobra un
        # excedente por ese servicio. Igual que envío, no es un pedido_item
        # real (no debe pasar por el descuento de inventario de arriba).
        cargo_extra = float(datos.get("cargo_extra", 0) or 0)
        cargo_extra_concepto = (datos.get("cargo_extra_concepto") or "").strip()
        total_guardado = float(pedido[0].get("total") or 0)
        try:
            _suma_pares = sum(float(i.get("cantidad") or 0) * float(i.get("precio_unitario") or 0) for i in items)
            _esperado = round(_suma_pares + float(pedido[0].get("costo_envio") or 0) - _credito_aplicado_a_pedido(id), 2)
            if total_guardado > _esperado + 0.5:
                _historial(id, "total_corregido", f"El total guardado (${total_guardado:,.2f}) no coincidía con la suma de los pares; se ajustó a ${_esperado:,.2f}", _quien(_staff))
                patch_data["total"] = _esperado
                total_guardado = _esperado
        except Exception as _e_tot:
            print(f"[confirmar] no se pudo verificar el total del pedido {id}: {_e_tot}")
        if envio > 0 or cargo_extra > 0:
            total_actual = total_guardado
            if envio > 0:
                patch_data["costo_envio"] = envio
            if cargo_extra > 0:
                patch_data["cargo_extra"] = cargo_extra
                patch_data["cargo_extra_concepto"] = cargo_extra_concepto
            patch_data["total"] = total_actual + envio + cargo_extra
        supabase_patch(f"pedidos?id=eq.{id}", patch_data)

        # Enviar confirmacion por WhatsApp si el cliente tiene telefono registrado
        _enviar_confirmacion_wa(pedido[0], items)
        _otorgar_bono_referidor(pedido[0].get("cliente_id"))
        _avisar_compra_meta_whatsapp(id)

        try:
            cliente_id_push = pedido[0].get("cliente_id")
            # Sin cliente_id no hay a quién dirigir el push: enviar_push() cae a
            # mandarlo a TODOS los suscriptores activos (tienda+portal+panel) si no
            # se le pasa cliente_id ni sitio — pasó con pedidos de invitado/manuales
            # y el "pedido confirmado" de un desconocido le llegó a todo mundo.
            if cliente_id_push:
                from routers.push import enviar_push
                enviar_push(
                    "Tu pedido fue confirmado",
                    f"Ya estamos preparando tu pedido #{str(id)[:8]}.",
                    url="/portal",
                    cliente_id=cliente_id_push,
                )
        except Exception as e:
            print(f"[pedidos] Error push confirmacion: {e}")

        return {"ok": True}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

def _marcar_enviado(id, paqueteria, numero_guia, tracking_extra, quien):
    """Devuelve (resultado_dict, status_http). Lo usan el endpoint de un pedido y el de varios a la vez."""
    paqueteria = (paqueteria or "").strip()
    numero_guia = (numero_guia or "").strip()
    if not paqueteria or not numero_guia:
        return {"error": "Faltan paqueteria y numero_guia"}, 400
    pedido = supabase_get(f"pedidos?id=eq.{id}&select=*,pedido_items(*)")
    if not pedido:
        return {"error": "Pedido no encontrado"}, 404
    p = pedido[0]
    if p.get("status") in ("cancelado", "borrador", "checkout_iniciado"):
        return {"error": f"Un pedido {p.get('status')} no se puede marcar como enviado"}, 409

    pak = paqueteria.lower()
    if "fedex" in pak:
        tracking_url = f"https://www.fedex.com/fedextrack/?trknbr={numero_guia}"
    elif "estafeta" in pak:
        tracking_url = f"https://www.estafeta.com/herramientas/rastreo?wayBillType=1&wayBill={numero_guia}"
    elif "dhl" in pak:
        tracking_url = f"https://www.dhl.com/mx-es/home/rastreo.html?tracking-id={numero_guia}"
    else:
        tracking_url = tracking_extra or ""

    import datetime as _dt
    supabase_patch(f"pedidos?id=eq.{id}", {
        "status": "enviado", "paqueteria": paqueteria, "numero_guia": numero_guia, "tracking_url": tracking_url,
        "enviado_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
    })
    _historial(id, "enviado", f"{paqueteria} · guía {numero_guia}", quien)
    _avisar_compra_meta_whatsapp(id)

    email_cliente = p.get("email_cliente", "")
    if email_cliente:
        try:
            from email_utils import enviar_email, email_envio_realizado
            subj, html = email_envio_realizado(p, paqueteria, numero_guia, tracking_url)
            enviar_email(email_cliente, subj, html, tipo="pedido_enviado")
        except Exception as e:
            print(f"[pedidos] Error email tracking: {e}")
    try:
        if p.get("cliente_id"):
            # Sin cliente_id, enviar_push() cae a mandarlo a TODOS los suscriptores activos
            from routers.push import enviar_push
            enviar_push("Tu pedido va en camino", f"Envío con {paqueteria}, guía {numero_guia}.",
                        url=tracking_url or "/", cliente_id=p["cliente_id"])
    except Exception as e:
        print(f"[pedidos] Error push envio: {e}")
    wa = _avisar_envio_whatsapp(p, paqueteria, numero_guia)
    return {"ok": True, "tracking_url": tracking_url, "whatsapp": wa, "whatsapp_apagado": not _aviso_envio_activo()}, 200


@router.post("/{id}/marcar-enviado")
def marcar_enviado(id: str, datos: dict, _staff=Depends(require_staff)):
    """Marca el pedido como enviado, avisa por correo, notificación y WhatsApp, y lo deja en la bitácora."""
    try:
        res, code = _marcar_enviado(id, datos.get("paqueteria"), datos.get("numero_guia"), datos.get("tracking_url"), _quien(_staff))
        return JSONResponse(status_code=code, content=res) if code != 200 else res
    except Exception as e:
        import traceback; traceback.print_exc()
        return JSONResponse(status_code=500, content={"error": str(e)})


# ─── Anticipos / abonos de un apartado: cada uno es un PAGO con fecha y forma de pago (entra a la caja del día) ───
@router.get("/{id}/anticipos")
def listar_anticipos(id: str, _staff=Depends(require_staff)):
    if not _UUID_RE.match(id):
        return JSONResponse(status_code=400, content={"error": "Id inválido"})
    filas = supabase_get(f"pedido_pagos?pedido_id=eq.{id}&or=(tipo.is.null,tipo.neq.abono_credito)&order=created_at.asc") or []
    return {"pagos": filas, "total": round(sum(float(f.get("monto") or 0) for f in filas), 2)}


@router.post("/{id}/anticipos")
def registrar_anticipo(id: str, datos: dict, _staff=Depends(require_staff)):
    if not _UUID_RE.match(id):
        return JSONResponse(status_code=400, content={"error": "Id inválido"})
    try:
        monto = round(float(datos.get("monto") or 0), 2)
    except (TypeError, ValueError):
        monto = 0
    if monto <= 0:
        return JSONResponse(status_code=400, content={"error": "El monto debe ser mayor a 0"})
    forma = str(datos.get("forma_pago") or "efectivo").strip().lower()
    if forma not in ("efectivo", "tarjeta", "transferencia", "spei"):
        return JSONResponse(status_code=400, content={"error": "Forma de pago no válida"})
    ped = supabase_get(f"pedidos?id=eq.{id}&select=id,status,total,anticipo,sucursal_id")
    if not ped:
        return JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
    p = ped[0]
    if p.get("status") not in ("borrador", "apartado", "pendiente_pago", "checkout_iniciado"):
        return JSONResponse(status_code=409, content={"error": "Solo se registra pago en pedidos abiertos (carrito, apartado o con link de pago pendiente)"})
    suc = p.get("sucursal_id")
    if not suc:
        s0 = supabase_get("sucursales?activa=eq.true&select=id&limit=1") or []
        suc = s0[0]["id"] if s0 else None
    creado = supabase_post("pedido_pagos", {
        "pedido_id": id, "monto": monto, "forma_pago": forma, "tipo": "anticipo",
        "nota": (str(datos.get("nota") or "").strip()[:200] or None), "usuario": _quien(_staff), "sucursal_id": suc,
    })
    pago_id = creado[0].get("id") if isinstance(creado, list) and creado else None
    nuevo_total = round(float(p.get("anticipo") or 0) + monto, 2)
    supabase_patch(f"pedidos?id=eq.{id}", {"anticipo": nuevo_total})
    _historial(id, "anticipo", f"+${monto:,.2f} ({forma})", _quien(_staff))
    return {"ok": True, "pago_id": pago_id, "anticipo": nuevo_total, "saldo": max(0.0, round(float(p.get("total") or 0) - nuevo_total, 2))}


@router.delete("/{id}/anticipos/{pago_id}")
def borrar_anticipo(id: str, pago_id: str, _staff=Depends(require_staff)):
    if not (_UUID_RE.match(id) and _UUID_RE.match(pago_id)):
        return JSONResponse(status_code=400, content={"error": "Id inválido"})
    fila = supabase_get(f"pedido_pagos?id=eq.{pago_id}&pedido_id=eq.{id}")
    if not fila:
        return JSONResponse(status_code=404, content={"error": "Pago no encontrado"})
    monto = float(fila[0].get("monto") or 0)
    supabase_delete(f"pedido_pagos?id=eq.{pago_id}")
    ped = supabase_get(f"pedidos?id=eq.{id}&select=anticipo,total") or [{}]
    nuevo = max(0.0, round(float(ped[0].get("anticipo") or 0) - monto, 2))
    supabase_patch(f"pedidos?id=eq.{id}", {"anticipo": nuevo})
    _historial(id, "anticipo_borrado", f"-${monto:,.2f}", _quien(_staff))
    return {"ok": True, "anticipo": nuevo}


# ─── Comprobantes de pago (captura o PDF): se pueden ligar a un pago/anticipo concreto o quedar sueltos en el pedido ───
@router.get("/{id}/comprobantes")
def listar_comprobantes(id: str, _staff=Depends(require_staff)):
    if not _UUID_RE.match(id):
        return JSONResponse(status_code=400, content={"error": "Id inválido"})
    return {"comprobantes": supabase_get(f"pedido_comprobantes?pedido_id=eq.{id}&order=created_at.asc") or []}


@router.post("/{id}/comprobantes")
def subir_comprobante_pedido(id: str, archivo: UploadFile = File(...), pago_id: str = Form(""), monto: str = Form(""),
                             nota: str = Form(""), _staff=Depends(require_staff)):
    if not _UUID_RE.match(id) or (pago_id and not _UUID_RE.match(pago_id)):
        return JSONResponse(status_code=400, content={"error": "Id inválido"})
    if not supabase_get(f"pedidos?id=eq.{id}&select=id"):
        return JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
    from routers.imagenes import subir_comprobante
    try:
        sub = subir_comprobante(archivo)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": f"No se pudo subir el archivo: {e}"})
    try:
        m = round(float(monto), 2) if str(monto).strip() else None
    except ValueError:
        m = None
    fila = {"pedido_id": id, "pago_id": pago_id or None, "url": sub["url"], "nombre": sub["nombre"], "tipo": sub["tipo"],
            "monto": m, "nota": (nota.strip()[:200] or None), "origen": "panel", "subido_por": _quien(_staff), "revisado": True}
    res = supabase_post("pedido_comprobantes", fila)
    _historial(id, "comprobante", f"Comprobante agregado ({sub['tipo']})", _quien(_staff))
    try:
        from comprobantes_ia import analizar_en_fondo
        analizar_en_fondo((res[0] if isinstance(res, list) and res else {}).get("id"))
    except Exception as e:
        print(f"[pedidos] lector de comprobantes: {e}")
    return {"ok": True, "comprobante": res[0] if isinstance(res, list) and res else None}


@router.post("/{id}/comprobantes/{cid}/analizar")
def volver_a_leer_comprobante(id: str, cid: str, _staff=Depends(require_staff)):
    """Vuelve a leer un comprobante con Claude (p. ej. si la primera vez falló por falta de saldo en la API)."""
    if not (_UUID_RE.match(id) and _UUID_RE.match(cid)):
        return JSONResponse(status_code=400, content={"error": "Id inválido"})
    if not supabase_get(f"pedido_comprobantes?id=eq.{cid}&pedido_id=eq.{id}&select=id"):
        return JSONResponse(status_code=404, content={"error": "Comprobante no encontrado"})
    from comprobantes_ia import analizar
    return analizar(cid)


@router.patch("/{id}/comprobantes/{cid}")
def revisar_comprobante(id: str, cid: str, datos: dict, _staff=Depends(require_staff)):
    if not (_UUID_RE.match(id) and _UUID_RE.match(cid)):
        return JSONResponse(status_code=400, content={"error": "Id inválido"})
    cambios = {}
    if "revisado" in datos:
        cambios["revisado"] = bool(datos["revisado"])
    if "pago_id" in datos:
        pid = datos.get("pago_id") or None
        if pid and not _UUID_RE.match(str(pid)):
            return JSONResponse(status_code=400, content={"error": "Id inválido"})
        cambios["pago_id"] = pid
    if not cambios:
        return JSONResponse(status_code=400, content={"error": "Nada que cambiar"})
    supabase_patch(f"pedido_comprobantes?id=eq.{cid}&pedido_id=eq.{id}", cambios)
    return {"ok": True}


@router.delete("/{id}/comprobantes/{cid}")
def borrar_comprobante(id: str, cid: str, _staff=Depends(require_staff)):
    if not (_UUID_RE.match(id) and _UUID_RE.match(cid)):
        return JSONResponse(status_code=400, content={"error": "Id inválido"})
    supabase_delete(f"pedido_comprobantes?id=eq.{cid}&pedido_id=eq.{id}")
    _historial(id, "comprobante_borrado", "Comprobante quitado", _quien(_staff))
    return {"ok": True}


# ─── Abonos de crédito: lo que el cliente va pagando de un pedido a crédito (cuentas por cobrar) ───
# Cada abono es un pago (tabla pedido_pagos, tipo 'abono_credito') con fecha y forma de pago. El saldo del pedido es
# la parte a crédito menos lo abonado. En caja entra como COBRANZA el día que se recibe (no como venta nueva).
def _monto_credito_pedido(p) -> float:
    """Parte del pedido que se vendió a crédito: todo si forma_pago='credito'; solo el renglón a crédito si fue combinado."""
    fp = (p.get("forma_pago") or "").strip().lower()
    if fp == "credito":
        return round(float(p.get("total") or 0), 2)
    if fp == "combinado":
        return round(sum(float(d.get("monto") or 0) for d in (p.get("pagos_detalle") or [])
                         if (d.get("forma_pago") or "").strip().lower() == "credito"), 2)
    return 0.0


def _estado_abonos(id: str, p: dict) -> dict:
    filas = supabase_get(f"pedido_pagos?pedido_id=eq.{id}&tipo=eq.abono_credito&order=created_at.asc") or []
    credito = _monto_credito_pedido(p)
    abonado = round(sum(float(f.get("monto") or 0) for f in filas), 2)
    return {"pagos": filas, "credito": credito, "abonado": abonado, "saldo": max(0.0, round(credito - abonado, 2))}


@router.get("/{id}/abonos")
def listar_abonos(id: str, _staff=Depends(require_staff)):
    if not _UUID_RE.match(id):
        return JSONResponse(status_code=400, content={"error": "Id inválido"})
    ped = supabase_get(f"pedidos?id=eq.{id}&select=id,total,forma_pago,pagos_detalle")
    if not ped:
        return JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
    return _estado_abonos(id, ped[0])


@router.post("/{id}/abonos")
def registrar_abono(id: str, datos: dict, _staff=Depends(require_staff)):
    """Body: {monto, forma_pago, nota?, sucursal_id?} o {liquidar: true, forma_pago} para pagar todo el saldo."""
    if not _UUID_RE.match(id):
        return JSONResponse(status_code=400, content={"error": "Id inválido"})
    ped = supabase_get(f"pedidos?id=eq.{id}&select=id,status,total,forma_pago,pagos_detalle,sucursal_id")
    if not ped:
        return JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
    p = ped[0]
    if p.get("status") not in ("confirmado", "pagado", "enviado", "entregado"):
        return JSONResponse(status_code=409, content={"error": "Solo se abona a pedidos confirmados"})
    est = _estado_abonos(id, p)
    if est["credito"] <= 0:
        return JSONResponse(status_code=409, content={"error": "Este pedido no tiene una parte a crédito"})
    if est["saldo"] <= 0.009:
        return JSONResponse(status_code=409, content={"error": "Este pedido ya está liquidado"})
    if datos.get("liquidar"):
        monto = est["saldo"]
    else:
        try:
            monto = round(float(datos.get("monto") or 0), 2)
        except (TypeError, ValueError):
            monto = 0
    if monto <= 0:
        return JSONResponse(status_code=400, content={"error": "El monto debe ser mayor a 0"})
    if monto > est["saldo"] + 0.01:
        return JSONResponse(status_code=400, content={"error": f"El abono (${monto:,.2f}) es mayor que el saldo (${est['saldo']:,.2f})"})
    forma = str(datos.get("forma_pago") or "efectivo").strip().lower()
    if forma not in ("efectivo", "tarjeta", "transferencia", "spei"):
        return JSONResponse(status_code=400, content={"error": "Forma de pago no válida"})
    suc = datos.get("sucursal_id") or p.get("sucursal_id")
    if not suc:
        s0 = supabase_get("sucursales?activa=eq.true&select=id&limit=1") or []
        suc = s0[0]["id"] if s0 else None
    supabase_post("pedido_pagos", {
        "pedido_id": id, "monto": monto, "forma_pago": forma, "tipo": "abono_credito",
        "nota": (str(datos.get("nota") or "").strip()[:200] or None), "usuario": _quien(_staff), "sucursal_id": suc,
    })
    saldo = max(0.0, round(est["saldo"] - monto, 2))
    _historial(id, "abono_credito", f"+${monto:,.2f} ({forma}); saldo ${saldo:,.2f}" + (" — liquidado" if saldo <= 0.009 else ""), _quien(_staff))
    return {"ok": True, "abonado": round(est["abonado"] + monto, 2), "saldo": saldo, "liquidado": saldo <= 0.009}


@router.delete("/{id}/abonos/{pago_id}")
def borrar_abono(id: str, pago_id: str, _staff=Depends(require_staff)):
    if not (_UUID_RE.match(id) and _UUID_RE.match(pago_id)):
        return JSONResponse(status_code=400, content={"error": "Id inválido"})
    fila = supabase_get(f"pedido_pagos?id=eq.{pago_id}&pedido_id=eq.{id}&tipo=eq.abono_credito")
    if not fila:
        return JSONResponse(status_code=404, content={"error": "Abono no encontrado"})
    monto = float(fila[0].get("monto") or 0)
    supabase_delete(f"pedido_pagos?id=eq.{pago_id}")
    _historial(id, "abono_borrado", f"-${monto:,.2f}", _quien(_staff))
    return {"ok": True}


# ─── Resumen del carrito / apartado por correo (con plantilla) ───
@router.post("/{id}/enviar-resumen")
def enviar_resumen_correo(id: str, datos: dict = Body(default=None), _staff=Depends(require_staff)):
    datos = datos or {}
    if not _UUID_RE.match(id):
        return JSONResponse(status_code=400, content={"ok": False, "error": "Id inválido"})
    try:
        ped = supabase_get(f"pedidos?id=eq.{id}&select=*,clientes(nombre,email,telefono)")
        if not ped:
            return JSONResponse(status_code=404, content={"ok": False, "error": "Pedido no encontrado"})
        p = ped[0]
        destino = str(datos.get("email") or p.get("email_cliente") or (p.get("clientes") or {}).get("email") or "").strip().rstrip(".")
        if "@" not in destino or " " in destino:
            return JSONResponse(status_code=400, content={"ok": False, "error": "Escribe un correo válido para enviarlo"})
        items = supabase_get(f"pedido_items?pedido_id=eq.{id}&select=*,variantes(color,talla,foto_url,productos(nombre,imagen_principal))") or []
        if not items:
            return JSONResponse(status_code=400, content={"ok": False, "error": "El carrito está vacío"})
        pagos = supabase_get(f"pedido_pagos?pedido_id=eq.{id}&select=monto") or []
        anticipo = sum(float(x.get("monto") or 0) for x in pagos) or float(p.get("anticipo") or 0)
        modo = "vencimiento" if datos.get("modo") == "vencimiento" else "resumen"
        from email_utils import enviar_email, email_resumen_carrito
        asunto, html = email_resumen_carrito(p, items, anticipo, modo, str(datos.get("mensaje") or "")[:600])
        if not enviar_email(destino, asunto, html, bcc=None, tipo="resumen_carrito" if modo == "resumen" else "apartado_vencimiento"):
            return JSONResponse(status_code=502, content={"ok": False, "error": "El proveedor de correo rechazó el envío (revisa el historial en Correo corporativo)"})
        _historial(id, "correo_enviado", f"{'Aviso de vencimiento' if modo == 'vencimiento' else 'Resumen'} a {destino}", _quien(_staff))
        return {"ok": True, "enviado_a": destino}
    except Exception as e:
        import traceback; traceback.print_exc()
        return JSONResponse(status_code=500, content={"ok": False, "error": str(e)})


@router.post("/marcar-enviado-lote")
def marcar_enviado_lote(datos: dict, _staff=Depends(require_staff)):
    """Registra la guía de VARIOS pedidos de una vez: {"pedidos": [{"id","paqueteria","numero_guia"}...]}."""
    filas = datos.get("pedidos") or []
    if not isinstance(filas, list) or not filas or len(filas) > 100:
        return JSONResponse(status_code=400, content={"error": "Lista de pedidos inválida (1 a 100)"})
    quien = _quien(_staff)
    resultados = []
    for f in filas:
        pid = str(f.get("id") or "")
        if not _UUID_RE.match(pid):
            resultados.append({"id": pid, "ok": False, "error": "id inválido"})
            continue
        try:
            res, code = _marcar_enviado(pid, f.get("paqueteria"), f.get("numero_guia"), f.get("tracking_url"), quien)
            resultados.append({"id": pid, "ok": code == 200, "error": res.get("error"), "whatsapp": res.get("whatsapp")})
        except Exception as e:
            resultados.append({"id": pid, "ok": False, "error": str(e)})
    return {"ok": all(r["ok"] for r in resultados), "resultados": resultados}


@router.post("/{id}/marcar-entregado")
def marcar_entregado(id: str, _staff=Depends(require_staff)):
    """-> entregado. Desde 'enviado' (llegó por paquetería) o desde 'confirmado'/'pagado' (entrega directa: lo recogió o se lo
    llevaron sin paquetería, como muchas mayoristas de León). Antes ese estado casi no se usaba y los pedidos se quedaban
    'enviados' o 'confirmados' para siempre."""
    p = supabase_get(f"pedidos?id=eq.{id}&select=status")
    if not p:
        return JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
    estado = p[0].get("status")
    if estado not in ("enviado", "confirmado", "pagado"):
        return JSONResponse(status_code=409, content={"error": "Solo un pedido confirmado, pagado o enviado se puede marcar como entregado"})
    supabase_patch(f"pedidos?id=eq.{id}", {"status": "entregado"})
    _historial(id, "entregado", None if estado == "enviado" else "Entrega directa (sin paquetería)", _quien(_staff))
    return {"ok": True}


@router.get("/{id}/historial")
def historial_pedido(id: str, _staff=Depends(require_staff)):
    if not _UUID_RE.match(id):
        return JSONResponse(status_code=400, content={"error": "Id inválido"})
    return supabase_get(f"pedido_historial?pedido_id=eq.{id}&order=created_at.desc&limit=100") or []


def _expirar_link_mp(pref_id: str) -> bool:
    """Hace que el enlace de pago de MercadoPago de un pedido cancelado ya no acepte pagos (lo vence). Si falla no frena la cancelación."""
    try:
        import datetime as _dtx
        from routers.pagos import sdk as _mp_sdk
        ahora = _dtx.datetime.now(_dtx.timezone.utc)
        fmt = lambda d: d.strftime("%Y-%m-%dT%H:%M:%S.000+00:00")
        r = _mp_sdk.preference().update(pref_id, {"expires": True, "expiration_date_from": fmt(ahora - _dtx.timedelta(days=1)), "expiration_date_to": fmt(ahora)})
        ok = (r or {}).get("status") in (200, 201)
        if not ok:
            print(f"[cancelar] no se pudo vencer el link {pref_id}: {str(r)[:200]}")
        return ok
    except Exception as e:
        print(f"[cancelar] error al vencer el link {pref_id}: {e}")
        return False


_LINKS_VENCIDOS = set()   # pedidos cuyo link ya se venció en esta ejecución (el vencimiento es repetible sin daño; esto solo evita repetir llamadas)


def vencer_links_de_pedidos_cancelados_a_mano() -> int:
    """Vence el link de MercadoPago de los pedidos que el PERSONAL canceló (queda su renglón «cancelado» en el historial del pedido) y que no se pagaron.
    Solo esos: un pedido «cancelado» por un pago rechazado o vencido NO se toca, para que la clienta pueda reintentar con el mismo link."""
    import datetime as _dtx
    desde = (_dtx.datetime.now(_dtx.timezone.utc) - _dtx.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    hist = supabase_get(f"pedido_historial?accion=eq.cancelado&usuario=not.is.null&created_at=gte.{desde}&select=pedido_id&limit=200") or []
    ids = sorted({h["pedido_id"] for h in hist if h.get("pedido_id")} - _LINKS_VENCIDOS)
    if not ids:
        return 0
    filas = supabase_get(f"pedidos?id=in.({','.join(ids)})&status=eq.cancelado&mp_preference_id=not.is.null&mp_payment_id=is.null&select=id,mp_preference_id") or []
    n = 0
    for f in filas:
        if _expirar_link_mp(f["mp_preference_id"]):
            _LINKS_VENCIDOS.add(f["id"])
            n += 1
    return n


@router.post("/{id}/cancelar")
def cancelar_pedido(id: str, credentials: HTTPAuthorizationCredentials = Depends(bearer_opcional), datos: dict = Body(default=None)):
    _exigir_dueno_pedido(id, credentials)
    motivo = ((datos or {}).get("motivo") or "").strip()[:300] if isinstance(datos, dict) else ""
    try:
        pedido = supabase_get(f"pedidos?id=eq.{id}")
        if not pedido:
            return JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
        status_actual = pedido[0].get("status")
        if not _es_staff_cred(credentials) and status_actual not in _STATUS_EDITABLE_CLIENTE:
            return JSONResponse(status_code=403, content={"error": "Este pedido ya no se puede cancelar desde aquí. Contáctanos."})
        # OJO: no basta con mirar el status del PEDIDO para saber si hay que
        # devolver stock. Un apartado aprobado puede seguir de largo a
        # pendiente_pago (cerrar-apartado) y luego a checkout_iniciado
        # (crear-preferencia de MercadoPago) SIN que nada le quite la
        # reserva real -- si aquí solo se revisara status=='apartado', un
        # pedido cancelado en cualquiera de esos estados posteriores dejaba
        # el stock descontado para siempre, sin ningún pedido que lo
        # explique (fuga real de inventario, encontrada en producción).
        # `reservado` en cada ítem es la fuente de verdad real de si ese
        # par tiene stock tomado, sin importar en qué status quedó el pedido.
        items = supabase_get(f"pedido_items?pedido_id=eq.{id}")
        sucursal_id = pedido[0].get("sucursal_id")
        hubo_devolucion = False
        for item in items:
            debe_devolver = item.get("reservado") or status_actual in ("confirmado", "pagado")
            if not debe_devolver:
                continue
            variante_id = item.get("variante_id")
            cantidad = item.get("cantidad", 1)
            if variante_id and sucursal_id:
                # ajuste ATÓMICO (función SQL ajustar_inventario): dos ventas simultáneas ya no se pisan
                _aj = inventario_ajustar(variante_id, sucursal_id, cantidad)
                if _aj:
                    supabase_post("movimientos_inventario", {
                        "tipo": "ajuste",
                        "variante_id": variante_id,
                        "sucursal_id": sucursal_id,
                        "cantidad": cantidad,
                        "motivo": f"Cancelacion pedido {id}"
                    })
                    hubo_devolucion = True
        if hubo_devolucion:
            supabase_patch(f"pedido_items?pedido_id=eq.{id}", {"reservado": False, "solicitud_liberar": False})
        if status_actual != "cancelado":
            _reembolsar_credito(id, pedido[0].get("cliente_id"))
        supabase_patch(f"pedidos?id=eq.{id}", {"status": "cancelado"})
        link_apagado = False
        if status_actual not in ("pagado", "confirmado", "enviado", "entregado", "cancelado") and pedido[0].get("mp_preference_id"):
            link_apagado = _expirar_link_mp(pedido[0]["mp_preference_id"])
        _historial(id, "cancelado", (f"Motivo: {motivo}. " if motivo else "") + ("Stock devuelto." if hubo_devolucion else "") + (" Link de pago apagado." if link_apagado else ""), _quien(payload_opcional(credentials)))
        return {"ok": True, "stock_devuelto": hubo_devolucion, "link_apagado": link_apagado}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@router.post("/{id}/volver-a-pendiente")
def volver_a_pendiente(id: str, datos: dict = Body(default=None), _staff=Depends(require_staff)):
    """Regresa un pedido confirmado/pagado a «pendiente de pago» (ej. se confirmó antes de que la clienta pagara).
    El inventario NO se devuelve: los pares quedan APARTADOS (reservado=true) para ese pedido. Así, cuando llegue el pago y se vuelva a confirmar,
    el sistema no los descuenta por segunda vez, y si se cancela sí se devuelven. No se permite si ya salió (enviado/entregado), si tiene pagos
    registrados (anticipo o pago de MercadoPago) o está cancelado."""
    try:
        motivo = ((datos or {}).get("motivo") or "").strip()[:300] if isinstance(datos, dict) else ""
        pedido = supabase_get(f"pedidos?id=eq.{id}")
        if not pedido:
            return JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
        p = pedido[0]
        st = p.get("status")
        if st not in ("confirmado", "pagado"):
            return JSONResponse(status_code=409, content={"error": f"Solo un pedido confirmado o pagado puede volver a pendiente (este está {st})."})
        if float(p.get("anticipo") or 0) > 0 or p.get("mp_payment_id"):
            return JSONResponse(status_code=409, content={"error": "Este pedido ya tiene un pago registrado (anticipo o MercadoPago): no se regresa a pendiente."})
        supabase_patch(f"pedido_items?pedido_id=eq.{id}", {"reservado": True})
        supabase_patch(f"pedidos?id=eq.{id}", {"status": "pendiente_pago", "confirmado_at": None})
        _historial(id, "volvio_a_pendiente", (f"Motivo: {motivo}. " if motivo else "") + "Pares apartados (el inventario no se devolvió).", _quien(_staff))
        return {"ok": True}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@router.post("/{id}/reconfirmar")
def reconfirmar_pedido(id: str, datos: dict, _staff=Depends(require_staff)):
    try:
        pedido = supabase_get(f"pedidos?id=eq.{id}")
        if not pedido:
            return JSONResponse(status_code=404, content={"error": "Pedido no encontrado"})
        if pedido[0].get("status") != "cancelado":
            return JSONResponse(status_code=400, content={"error": "Solo se pueden reconfirmar pedidos cancelados"})
        items = supabase_get(f"pedido_items?pedido_id=eq.{id}&select=*,variantes(*,productos(nombre))")
        sucursal_id = pedido[0].get("sucursal_id")
        for item in items:
            variante_id = item.get("variante_id")
            cantidad = item.get("cantidad", 1)
            if variante_id and sucursal_id:
                # ajuste ATÓMICO (función SQL ajustar_inventario): dos ventas simultáneas ya no se pisan
                _aj = inventario_ajustar(variante_id, sucursal_id, -cantidad)
                if _aj:
                    supabase_post("movimientos_inventario", {
                        "tipo": "venta",
                        "variante_id": variante_id,
                        "sucursal_id": sucursal_id,
                        "cantidad": -cantidad,
                        "motivo": f"Reconfirmacion pedido {id}"
                    })
        import datetime as _dt
        supabase_patch(f"pedidos?id=eq.{id}", {
            "status": "confirmado",
            "forma_pago": datos.get("forma_pago", pedido[0].get("forma_pago", "efectivo")),
            "confirmado_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        })
        return {"ok": True}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

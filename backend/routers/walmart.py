# -*- coding: utf-8 -*-
"""
Router Walmart Marketplace API (MX) — ERP Zapatillas May.

Autenticación: OAuth2 client_credentials, Client ID/Client Secret sacados del
Walmart Developer Portal (Seller Center -> API keys). El access token dura
15 minutos (900s); se cachea en memoria y se renueva solo cuando falta poco
para vencer, mismo patrón que el token de MercadoLibre.

Headers obligatorios en TODAS las llamadas autenticadas (fuera del Token API):
  WM_SEC.ACCESS_TOKEN, WM_QOS.CORRELATION_ID, WM_SVC.NAME, WM_MARKET=mx.
"""

import threading
import os, json, time, uuid, base64, io, shutil
import urllib.request, urllib.error, urllib.parse
from fastapi import APIRouter, HTTPException, Depends
from security import require_admin
from fastapi.responses import StreamingResponse
from database import supabase_get_all, supabase_post, supabase_get, supabase_patch, inventario_ajustar
from cache import cache_get, cache_set

router = APIRouter(prefix="/walmart", tags=["Walmart"])

# ─── Configuración ──────────────────────────────────────────────────────────
WALMART_CLIENT_ID     = os.getenv("WALMART_CLIENT_ID", "")
WALMART_CLIENT_SECRET = os.getenv("WALMART_CLIENT_SECRET", "")
WALMART_BASE          = "https://marketplace.walmartapis.com/v3"
WALMART_MARKET        = "mx"
# Header obligatorio en las APIs V3 (incluye Feeds) que faltaba por completo --
# sin él, Walmart responde REQUEST_CONTENT_DEPRECATED_VERSION.GMP_GATEWAY_API
# ("estás en el flujo de integración deprecado"). Para integradores directos
# (no Solution Provider delegado -- confirmado que esta cuenta es directa,
# API Keys no muestra un Channel Type propio) Walmart documenta este valor
# genérico. Si Walmart llega a asignar uno específico a la cuenta, se puede
# sobreescribir con la env var sin tocar código.
WALMART_CHANNEL_TYPE  = os.getenv("WALMART_CHANNEL_TYPE", "0f3e4dd4-0514-4346-b39d-af0e00ea066d")

_token_cache = {"token": "", "expires_at": 0.0}


def _walmart_get_token() -> str:
    """Token API (POST /v3/token, grant_type=client_credentials). El token
    dura 900s -- se renueva con 60s de margen antes de que venza."""
    now = time.time()
    if _token_cache["token"] and _token_cache["expires_at"] > now + 60:
        return _token_cache["token"]
    if not (WALMART_CLIENT_ID and WALMART_CLIENT_SECRET):
        raise HTTPException(500, "Faltan WALMART_CLIENT_ID / WALMART_CLIENT_SECRET en el entorno")

    basic = base64.b64encode(f"{WALMART_CLIENT_ID}:{WALMART_CLIENT_SECRET}".encode()).decode()
    body  = urllib.parse.urlencode({"grant_type": "client_credentials"}).encode()
    req = urllib.request.Request(
        f"{WALMART_BASE}/token", data=body, method="POST",
        headers={
            "Authorization":          f"Basic {basic}",
            "Content-Type":           "application/x-www-form-urlencoded",
            "Accept":                 "application/json",
            "WM_MARKET":              WALMART_MARKET,
            "WM_SVC.NAME":            "Walmart Marketplace",
            "WM_QOS.CORRELATION_ID":  str(uuid.uuid4()),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            resp = json.loads(r.read())
    except urllib.error.HTTPError as e:
        detalle = e.read().decode(errors="ignore")
        raise HTTPException(e.code, f"Walmart token error: {detalle}")
    except urllib.error.URLError as e:
        raise HTTPException(502, f"Walmart token: no se pudo conectar ({e.reason})")

    _token_cache["token"]      = resp["access_token"]
    _token_cache["expires_at"] = now + int(resp.get("expires_in", 900))
    return _token_cache["token"]


def _walmart_headers(extra: dict = None) -> dict:
    headers = {
        "WM_SEC.ACCESS_TOKEN":       _walmart_get_token(),
        "WM_SVC.NAME":               "Walmart Marketplace",
        "WM_QOS.CORRELATION_ID":     str(uuid.uuid4()),
        "WM_MARKET":                 WALMART_MARKET,
        "WM_CONSUMER.CHANNEL.TYPE":  WALMART_CHANNEL_TYPE,
        # La documentacion "mx-marketplace" (vieja) de Bulk Item Setup no la
        # pide, pero la documentacion "global-marketplace" (Unified Content)
        # del MISMO endpoint (POST /v3/feeds) la marca como requerida --
        # unico valor permitido "3.1". Hipotesis: GMP_GATEWAY_API en el error
        # "REQUEST_CONTENT_DEPRECATED_VERSION.GMP_GATEWAY_API" es literalmente
        # "Global Marketplace Platform Gateway API" y la cuenta ya quedo del
        # lado nuevo del gateway, que exige esta version explicita.
        "WM_GLOBAL_VERSION":         "3.1",
        "Accept":                    "application/json",
    }
    if extra:
        headers.update(extra)
    return headers


def walmart_get(path: str, params: dict = None) -> dict:
    url = f"{WALMART_BASE}{path}"
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    req = urllib.request.Request(url, headers=_walmart_headers())
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        detalle = e.read().decode(errors="ignore")
        raise HTTPException(e.code, f"Walmart API error: {detalle}")


def walmart_post(path: str, data: dict) -> dict:
    body = json.dumps(data).encode()
    req = urllib.request.Request(
        f"{WALMART_BASE}{path}", data=body, method="POST",
        headers=_walmart_headers({"Content-Type": "application/json"}),
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        detalle = e.read().decode(errors="ignore")
        raise HTTPException(e.code, f"Walmart API error: {detalle}")


def walmart_post_file(path: str, params: dict, filename: str, content: bytes,
                       mime: str = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet") -> dict:
    """POST multipart/form-data con un archivo en el campo 'file' -- usado por
    la Feeds API (carga masiva). Se arma el multipart a mano porque el resto
    del proyecto no usa la librería `requests`."""
    boundary = uuid.uuid4().hex
    parts = []
    parts.append(f"--{boundary}\r\n".encode())
    parts.append(
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode()
    )
    parts.append(content)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    body = b"".join(parts)

    url = f"{WALMART_BASE}{path}?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers=_walmart_headers({"Content-Type": f"multipart/form-data; boundary={boundary}"}),
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        detalle = e.read().decode(errors="ignore")
        raise HTTPException(e.code, f"Walmart API error: {detalle}")


@router.get("/ping")
def walmart_ping():
    """Prueba de conexión: pide un token y hace una llamada liviana autenticada
    (Get All Items, 1 resultado) para confirmar que las credenciales funcionan
    de punta a punta."""
    _walmart_get_token()
    try:
        resp = walmart_get("/items", params={"limit": 1})
    except HTTPException as e:
        return {"ok": False, "token_ok": True, "error": e.detail}
    return {"ok": True, "respuesta": resp}


@router.get("/feed/json-preview")
def feed_json_preview(sku_interno: str, solo_con_stock: bool = False, min_fotos: int = 0):
    """Arma el feed JSON en memoria SIN subirlo a Walmart, para revisar
    exactamente qué se va a mandar de un producto."""
    items = [it for it in _variantes_publicables() if it["producto"].get("sku_interno") == sku_interno]
    items = _filtrar_items(items, solo_con_stock, min_fotos)
    if not items:
        raise HTTPException(404, "sin variantes")
    contenido = _generar_feed_json(items)
    return json.loads(contenido.decode("utf-8"))


@router.get("/items")
def walmart_items(limit: int = 50, offset: int = 0):
    """Listado de artículos publicados en Walmart (sku, gtin asignado por
    Walmart, estatus de publicación, precio) -- para ver el estado real y
    para migraciones de SKU."""
    resp = walmart_get("/items", params={"limit": limit, "offset": offset})
    return {
        "total": resp.get("totalItems"),
        "items": [
            {"sku": i.get("sku"), "gtin": i.get("gtin"), "wpid": i.get("wpid"),
             "estatus": i.get("publishedStatus"), "lifecycle": i.get("lifecycleStatus"),
             "precio": (i.get("price") or {}).get("amount"), "nombre": i.get("productName")}
            for i in resp.get("ItemResponse", [])
        ],
    }


@router.get("/items/{sku}")
def walmart_item(sku: str):
    """Un artículo tal como lo tiene Walmart (respuesta cruda), para depurar."""
    return walmart_get(f"/items/{urllib.parse.quote(sku, safe='')}")


@router.delete("/items/{sku}")
def walmart_retirar_item(sku: str, confirmar: bool = False):
    """Retira un artículo del catálogo de Walmart (DELETE /v3/items/{sku}).
    Libera un lugar del límite de 250. Irreversible -> exige confirmar=true."""
    if not confirmar:
        raise HTTPException(400, "Pasa confirmar=true: retirar un artículo en Walmart no se deshace")
    req = urllib.request.Request(
        f"{WALMART_BASE}/items/{urllib.parse.quote(sku, safe='')}", method="DELETE",
        headers=_walmart_headers(),
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        detalle = e.read().decode(errors="ignore")
        raise HTTPException(e.code, f"Walmart API error: {detalle}")


@router.get("/publicados")
def walmart_publicados():
    """Todo lo que ya está en Walmart (estatus y precio reales de allá) cruzado
    con el producto/variante/stock del ERP -- para la pestaña "Publicados"."""
    filas, offset = [], 0
    while True:
        resp = walmart_get("/items", params={"limit": 200, "offset": offset})
        lote = resp.get("ItemResponse") or []
        filas.extend(lote)
        offset += len(lote)
        if not lote or offset >= int(resp.get("totalItems") or 0):
            break
    por_sku = {}
    for it in _variantes_publicables():
        for k in (it["variante"].get("sku"), it["variante"].get("sku_walmart")):
            if k:
                por_sku[k.strip()] = it
    items = []
    for f in filas:
        it = por_sku.get((f.get("sku") or "").strip())
        items.append({
            "sku": f.get("sku"), "gtin": f.get("gtin"), "wpid": f.get("wpid"),
            "estatus": f.get("publishedStatus"),
            "precio": (f.get("price") or {}).get("amount"),
            "nombre_walmart": f.get("productName"),
            "sku_interno": it["producto"].get("sku_interno") if it else None,
            "producto": it["producto"].get("nombre") if it else None,
            "color": it["variante"].get("color") if it else None,
            "talla": it["variante"].get("talla") if it else None,
            "stock": it["stock"] if it else None,
        })
    items.sort(key=lambda x: ((x["producto"] or "~"), str(x["talla"] or "")))
    return {"total": len(items), "items": items}


# ─── Pedidos en vivo desde Walmart (listado + marcar enviado) ───────────────
# La API de Walmart México NO tiene endpoint de etiquetas/guías ni de preguntas
# de clientes (la descarga de guías, individual o masiva, y las preguntas solo
# existen en Seller Center) -- aquí solo lo que sí expone la API: listar
# órdenes y POST /v3/orders/{id}/ship (marca "Shipped" con paquetería y guía).
def _orden_normalizada(o: dict) -> dict:
    envio = (o.get("shippingInfo") or {})
    dir_ = (envio.get("postalAddress") or {})
    lineas = []
    total = 0.0
    for ln in (o.get("orderLines") or {}).get("orderLine", []):
        estatus = ((ln.get("orderLineStatuses") or {}).get("orderLineStatus") or [{}])[0].get("status")
        cantidad = int(float((ln.get("orderLineQuantity") or {}).get("amount") or 0))
        precio = 0.0
        for ch in (ln.get("charges") or {}).get("charge", []):
            if (ch.get("chargeType") or "").upper() == "PRODUCT":
                precio = float((ch.get("chargeAmount") or {}).get("amount") or 0)
        total += precio * cantidad
        lineas.append({"linea": ln.get("lineNumber"), "sku": (ln.get("item") or {}).get("sku"),
                       "nombre": (ln.get("item") or {}).get("productName"),
                       "cantidad": cantidad, "precio": precio, "estatus": estatus})
    return {
        "id": o.get("purchaseOrderId"), "pedido_cliente": o.get("customerOrderId"),
        "fecha": o.get("orderDate"),
        "cliente": dir_.get("name"), "telefono": envio.get("phone"),
        "direccion": ", ".join(x for x in (dir_.get("address1"), dir_.get("address2"), dir_.get("city"),
                                           dir_.get("state"), dir_.get("postalCode")) if x),
        "metodo_envio": envio.get("methodCode"),
        "enviar_antes_de": envio.get("estimatedShipDate"),
        "estatus": lineas[0]["estatus"] if lineas else None,
        "total": round(total, 2), "lineas": lineas,
    }


@router.get("/devoluciones/diagnostico")
def walmart_devoluciones_diagnostico(dias: int = 90, _admin=Depends(require_admin)):
    """SOLO LECTURA. Cómo responde Walmart con las devoluciones de la cuenta (para armar la automatización con datos reales)."""
    import datetime as _dt
    fin = _dt.datetime.utcnow()
    ini = fin - _dt.timedelta(days=max(1, min(dias, 180)))
    salida = {"intentos": []}
    for params in ({"returnCreationStartDate": ini.strftime("%Y-%m-%d"), "returnCreationEndDate": fin.strftime("%Y-%m-%d"), "limit": 50},
                   {"limit": 50}):
        try:
            r = walmart_get("/returns", params)
            salida["intentos"].append({"params": params, "respuesta": r})
            break
        except HTTPException as e:
            salida["intentos"].append({"params": params, "codigo": e.status_code, "detalle": str(e.detail)[:400]})
    return salida


@router.get("/ordenes")
def walmart_ordenes(dias: int = 30, limit: int = 100):
    """Órdenes recientes directo de Walmart (no del ERP)."""
    import datetime as _dt
    desde = (_dt.datetime.utcnow() - _dt.timedelta(days=max(1, min(dias, 180)))).strftime("%Y-%m-%dT00:00:00Z")
    resp = walmart_get("/orders", params={"createdStartDate": desde, "limit": max(1, min(limit, 200))})
    ordenes = ((resp.get("list") or {}).get("elements") or {}).get("order", [])
    return {"total": len(ordenes), "ordenes": [_orden_normalizada(o) for o in ordenes]}


@router.post("/ordenes/{purchase_order_id}/aceptar")
def walmart_aceptar_orden(purchase_order_id: str):
    """Acepta (acknowledge) la orden en Walmart: es el paso previo a comprar la guía en Seller Center.
    No cobra ni envía nada; solo le avisa a Walmart que la orden fue recibida."""
    resp = walmart_post(f"/orders/{urllib.parse.quote(purchase_order_id, safe='')}/acknowledge", {})
    return {"ok": True, "respuesta": resp}


@router.post("/ordenes/{purchase_order_id}/enviar")
def walmart_enviar_orden(purchase_order_id: str, datos: dict):
    """Marca la orden como enviada en Walmart (esto DISPARA EL COBRO al comprador)
    y deja el pedido del ERP como 'enviado'. Body: {paqueteria, numero_guia, tracking_url?}.
    SIN PROBAR contra una orden real todavía (al escribirlo no había ninguna)."""
    paqueteria = (datos.get("paqueteria") or "").strip()
    guia = (datos.get("numero_guia") or "").strip()
    if not paqueteria or not guia:
        raise HTTPException(400, "Faltan paqueteria y numero_guia")
    orden = walmart_get(f"/orders/{urllib.parse.quote(purchase_order_id, safe='')}")
    orden = (orden.get("order") or orden)
    norm = _orden_normalizada(orden)
    if not norm["lineas"]:
        raise HTTPException(404, "La orden no trae líneas")
    import datetime as _dt
    ahora_ms = int(_dt.datetime.now(_dt.timezone.utc).timestamp() * 1000)
    lineas_envio = [{
        "lineNumber": str(ln["linea"]),
        "orderLineStatuses": {"orderLineStatus": [{
            "status": "Shipped",
            "statusQuantity": {"unitOfMeasurement": "EACH", "amount": str(ln["cantidad"])},
            "trackingInfo": {
                "shipDateTime": ahora_ms,
                "carrierName": {"carrier": paqueteria},
                "methodCode": "Standard",
                "trackingNumber": guia,
                "trackingURL": (datos.get("tracking_url") or "").strip(),
            },
        }]},
    } for ln in norm["lineas"] if ln["estatus"] not in ("Shipped", "Cancelled", "Delivered")]
    if not lineas_envio:
        raise HTTPException(400, "Todas las líneas de esta orden ya están enviadas o canceladas")
    resp = walmart_post(f"/orders/{urllib.parse.quote(purchase_order_id, safe='')}/ship",
                        {"orderShipment": {"orderLines": {"orderLine": lineas_envio}}})
    try:
        supabase_patch(f"pedidos?walmart_order_id=eq.{urllib.parse.quote(purchase_order_id, safe='')}", {
            "status": "enviado", "paqueteria": paqueteria, "numero_guia": guia,
            "tracking_url": (datos.get("tracking_url") or "").strip(),
            "enviado_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        })
    except Exception as e:
        print(f"[walmart] Enviado en Walmart pero no se pudo actualizar el pedido del ERP: {e}")
    return {"ok": True, "respuesta": resp}


@router.get("/ordenes/test")
def walmart_ordenes_test():
    """Diagnóstico de solo lectura: confirma si la app tiene el scope de Orders
    habilitado antes de construir la sincronización real de ventas -- no toca
    nada, solo pide 1 orden reciente."""
    try:
        resp = walmart_get("/orders", params={"limit": 1})
        return {"ok": True, "respuesta": resp}
    except HTTPException as e:
        return {"ok": False, "error": e.detail}


# ─── Ventas Walmart → descontar inventario en el ERP ──────────────────────────
# Mismo patrón que _hacer_sync_ventas de mercadolibre.py: buscar órdenes
# recientes, deduplicar contra pedidos.walmart_order_id, descontar inventario
# por SKU y crear el registro de pedido. El SKU que Walmart conoce es
# variantes.sku_walmart (columna D del feed, ver _fila_variante), NO
# variantes.sku -- el sku interno real (ej. "O-FLT-0279-NUD-23_5") excede el
# límite de 15 caracteres que Walmart exige para ese campo (confirmado con un
# reporte de error real: con el sku interno completo, Walmart lo rechazaba
# reportándolo como "'SKU' es un atributo obligatorio", un mensaje engañoso
# que en realidad significa "no pasó validación", no "está vacío"). Por eso
# el match contra pedidos entrantes es por sku_walmart, no por sku.

def _descontar_inventario_variante_walmart(variante_id: str, cantidad: int):
    filas = supabase_get_all(f"inventario?variante_id=eq.{variante_id}&select=sucursal_id,cantidad&order=cantidad.desc")
    if not filas:
        return False
    fila = filas[0]
    # descuento ATÓMICO en la función SQL (la sucursal con más stock se eligió arriba)
    _aj = inventario_ajustar(variante_id, fila['sucursal_id'], -cantidad)
    supabase_post("movimientos_inventario", {
        "cantidad_anterior": (_aj or {}).get("anterior"),
        "variante_id": variante_id, "sucursal_id": fila["sucursal_id"],
        # Negativo: el inventario SI se resto bien arriba, pero este registro
        # quedaba guardado en positivo -- en el historial una "salida" se ve
        # como entrada, igual que "venta"/"apartado" (que si usan negativo).
        "tipo": "salida", "cantidad": -cantidad, "motivo": "Venta Walmart",
    })
    return True


# Una sola sincronización a la vez: el hilo de 10 min, el webhook y el botón manual podían
# correr juntos, ver la misma orden como "nueva" y descontar el inventario dos veces.
_SYNC_VENTAS_LOCK = threading.Lock()


def _estatus_linea_wm(linea: dict) -> str:
    return ((((linea.get("orderLineStatuses") or {}).get("orderLineStatus")) or [{}])[0]).get("status") or ""


def _actualizar_estado_walmart(pedido: dict, orden: dict, order_id: str, resultado: dict):
    """Pone al día un pedido de Walmart del ERP según el estado de sus líneas en Walmart:
    todo cancelado -> 'cancelado' (y regresa el inventario); todo enviado -> 'enviado' (con paquetería y guía si
    Walmart las trae; cubre lo enviado desde Seller Center); todo entregado -> 'entregado'."""
    lineas = (orden.get("orderLines") or {}).get("orderLine", [])
    estatus = [_estatus_linea_wm(l) for l in lineas]
    if not estatus:
        return
    vivos = [(l, e) for l, e in zip(lineas, estatus) if e != "Cancelled"]
    estado = pedido.get("status")
    from routers.mercadolibre import _cancelar_pedido_ml, _hist_ml
    if not vivos:
        if estado in ("pagado", "confirmado"):
            _cancelar_pedido_ml(pedido, order_id, origen="Walmart")
            resultado["cancelados"] += 1
        return
    todas = {e for _, e in vivos}
    if todas == {"Delivered"} and estado in ("pagado", "confirmado", "enviado"):
        supabase_patch(f"pedidos?id=eq.{pedido['id']}", {"status": "entregado"})
        _hist_ml(pedido["id"], "entregado", "Walmart confirmó la entrega al comprador")
        resultado["entregados"] += 1
    elif todas <= {"Shipped", "Delivered"} and estado in ("pagado", "confirmado"):
        info = {}
        try:
            info = (((vivos[0][0].get("orderLineStatuses") or {}).get("orderLineStatus") or [{}])[0].get("trackingInfo")) or {}
        except Exception:
            pass
        datos = {"status": "enviado", "enviado_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()}
        carrier = ((info.get("carrierName") or {}).get("carrier") or info.get("carrierName") or "")
        if isinstance(carrier, str) and carrier:
            datos["paqueteria"] = carrier
        if info.get("trackingNumber"):
            datos["numero_guia"] = str(info["trackingNumber"])
        if info.get("trackingURL"):
            datos["tracking_url"] = str(info["trackingURL"])
        supabase_patch(f"pedidos?id=eq.{pedido['id']}", datos)
        _hist_ml(pedido["id"], "enviado", "Walmart reporta la orden como enviada")
        resultado["enviados"] += 1


def _hacer_sync_ventas_walmart() -> dict:
    if not _SYNC_VENTAS_LOCK.acquire(blocking=False):
        return {"revisadas": 0, "procesadas": 0, "sin_match": [], "errores": [], "omitida": "ya hay una sincronización en curso"}
    try:
        return _hacer_sync_ventas_walmart_inner()
    finally:
        _SYNC_VENTAS_LOCK.release()


def _hacer_sync_ventas_walmart_inner() -> dict:
    resultado = {"revisadas": 0, "procesadas": 0, "sin_match": [], "errores": [], "enviados": 0, "entregados": 0, "cancelados": 0}
    import datetime as _dtw
    # Ventana de 14 días (por defecto Walmart solo regresa los últimos 7): si el servidor se cae unos días
    # no se pierde ninguna orden.
    _desde = (_dtw.datetime.utcnow() - _dtw.timedelta(days=14)).strftime("%Y-%m-%dT00:00:00Z")
    try:
        resp = walmart_get("/orders", params={"limit": 100, "createdStartDate": _desde})
        # La API puede envolver la lista como {"order": [...]} (observado en
        # /ordenes/test) o como {"list": {"elements": {"order": [...]}}} según
        # la versión -- se soportan ambas formas por si acaso.
        ordenes = resp.get("order") or resp.get("list", {}).get("elements", {}).get("order", [])
    except HTTPException as e:
        resultado["errores"].append({"error_general": str(e.detail)})
        return resultado

    # Pedidos de Walmart que el ERP ya tiene y siguen vivos: sirven para dedup y para ponerlos al día
    # (enviado / entregado / cancelado) con lo que diga Walmart.
    _vivos = {}
    try:
        for _p in supabase_get("pedidos?canal=eq.walmart&status=in.(pagado,confirmado,enviado)&select=id,walmart_order_id,status") or []:
            if _p.get("walmart_order_id"):
                _vivos[str(_p["walmart_order_id"])] = _p
    except Exception as e:
        resultado["errores"].append({"error_general": f"no se pudieron leer los pedidos de Walmart del ERP: {e}"})

    for orden in ordenes:
        resultado["revisadas"] += 1
        order_id = str(orden.get("purchaseOrderId") or orden.get("customerOrderId") or "")
        if not order_id:
            continue

        if order_id in _vivos:
            try:
                _actualizar_estado_walmart(_vivos[order_id], orden, order_id, resultado)
            except Exception as e:
                resultado["errores"].append({"orden": order_id, "error": f"no se pudo actualizar el estado: {e}"})
            continue

        ya_existe = supabase_get(f"pedidos?walmart_order_id=eq.{order_id}&select=id")
        if ya_existe:
            continue

        lineas = (orden.get("orderLines") or {}).get("orderLine", [])
        items_pedido = []
        faltante = False
        for linea in lineas:
            if _estatus_linea_wm(linea) == "Cancelled":
                continue   # línea cancelada en Walmart: no se vendió, no se descuenta
            item_info = linea.get("item") or {}
            sku = (item_info.get("sku") or "").strip()
            cantidad = int(float((linea.get("orderLineQuantity") or {}).get("amount") or 0))
            if not sku or cantidad <= 0:
                continue
            # Walmart ahora identifica los artículos por el SKU real del ERP
            # (variantes.sku); los publicados antes de la migración siguen
            # con el código corto (sku_walmart) -- se acepta cualquiera de los dos.
            _q = urllib.parse.quote(sku, safe="")
            variantes = supabase_get_all(f"variantes?or=(sku.eq.{_q},sku_walmart.eq.{_q})&select=id,sku,color,talla,producto_id")
            if not variantes:
                resultado["sin_match"].append({"orden": order_id, "sku": sku})
                faltante = True
                continue
            variante = variantes[0]
            precio = 0.0
            for charge in (linea.get("charges") or {}).get("charge", []):
                if (charge.get("chargeType") or "").upper() == "PRODUCT":
                    precio = float((charge.get("chargeAmount") or {}).get("amount") or 0)
                    break
            items_pedido.append({
                "variante_id": variante["id"], "cantidad": cantidad, "precio_unitario": precio,
                "nombre": item_info.get("productName") or "", "color": variante.get("color") or "",
                "talla": variante.get("talla") or "", "sku": sku,
            })

        if not items_pedido:
            continue

        try:
            # Pedido primero, inventario después (ver comentario en mercadolibre.py).
            total = sum(it["precio_unitario"] * it["cantidad"] for it in items_pedido)
            datos_pedido = {
                # "pagado" (no "confirmado"): Walmart ya cobró al comprador; con "confirmado" el pedido
                # no aparecía en "Por enviar" ni en el badge (mismo caso que ML/SHEIN).
                "walmart_order_id": order_id, "canal": "walmart", "status": "pagado",
                "tipo": "online", "total": total, "subtotal": total, "forma_pago": "walmart",
                "nombre_cliente": "Comprador Walmart",
                "notas": f"Pedido generado automáticamente desde Walmart (orden {order_id})" + (" — faltó match de algún SKU" if faltante else ""),
            }
            fecha_orden = orden.get("orderDate")
            if fecha_orden:
                import datetime as _dt
                try:
                    datos_pedido["created_at"] = _dt.datetime.utcfromtimestamp(int(fecha_orden) / 1000).isoformat()
                except Exception:
                    pass
            try:
                pedido = supabase_post("pedidos", datos_pedido)
            except Exception as e:
                if "PGRST204" in str(e) or "schema cache" in str(e):
                    pedido_min = {k: v for k, v in datos_pedido.items() if k != "walmart_order_id"}
                    pedido = supabase_post("pedidos", pedido_min)
                    if pedido:
                        try:
                            supabase_patch(f"pedidos?id=eq.{pedido[0]['id']}", {"walmart_order_id": order_id})
                        except Exception:
                            pass
                else:
                    raise
            pedido_id = pedido[0]["id"] if pedido else None
            if pedido_id:
                for it in items_pedido:
                    supabase_post("pedido_items", {
                        "pedido_id": pedido_id, "variante_id": it["variante_id"], "cantidad": it["cantidad"],
                        "precio_unitario": it["precio_unitario"], "nombre": it["nombre"],
                        "color": it["color"], "talla": it["talla"],
                    })
                from routers.push import avisar_venta_canal
                avisar_venta_canal("walmart", items_pedido, total, datos_pedido.get("created_at"))
            for it in items_pedido:
                try:
                    _descontar_inventario_variante_walmart(it["variante_id"], it["cantidad"])
                except Exception as e_inv:
                    resultado["errores"].append({"orden": order_id, "error": f"pedido creado pero falló el descuento de inventario ({it.get('sku')}): {e_inv}"})
            resultado["procesadas"] += 1
        except Exception as e:
            resultado["errores"].append({"orden": order_id, "error": str(e)})

    return resultado


@router.post("/sync-ventas")
def sincronizar_ventas_walmart():
    """Trigger manual: descuenta inventario de ventas Walmart no procesadas todavía."""
    return _hacer_sync_ventas_walmart()


@router.get("/ventas")
def listar_ventas_walmart():
    """Pedidos ya sincronizados desde Walmart, para la pestaña Ventas del panel."""
    return supabase_get_all("pedidos?canal=eq.walmart&order=created_at.desc&select=*")


# ─── Feed "Zapatos" — carga sin UPC (folio Walmart 15476267) ──────────────────
# Walmart activó la carga sin UPC solo para la categoría/subcategoría Zapatos y
# confirmó por escrito que "la carga sin UPC se puede realizar únicamente a
# través de la carga masiva" (Feeds API), colocando GTIN como Product ID Type
# y la palabra literal CUSTOM como Product ID. La plantilla oficial (spec
# footwear_other v3.24, hoja "Zapatos") se guardó en backend/data/ tal como la
# entregó Walmart -- se llena por posición de columna, no se reconstruye.
_TEMPLATE_PATH  = os.path.join(os.path.dirname(__file__), "..", "data", "walmart_plantilla_zapatos.xlsx")
_TEMPLATE_SHEET = "Zapatos"
_DATA_START_ROW = 10

# ProductTaxCode: la descripción en inglés de la plantilla habla de "Taxware"
# (motor de impuestos genérico de EE.UU.), pero la traducción al español de la
# propia plantilla MX (fila 9, columna N) aclara que en realidad es la clave
# del Catálogo de Productos y Servicios del SAT (c_ClaveProdServ) -- el mismo
# catálogo que usa cualquier factura CFDI. Verificado contra el catálogo
# oficial (familia 5311 Calzado, anexo 20 v4.0), no contra un resumen de IA.
_SAT_CLAVE_PRODSERV = {
    "tacones":     "53111602",  # Zapatos para mujer
    "flats":       "53111602",  # Zapatos para mujer
    "plataformas": "53111602",  # Zapatos para mujer
    "sandalias":   "53111802",  # Sandalias para mujer
    "botas":       "53111502",  # Botas para mujer
    "botines":     "53111502",  # Botas para mujer (el SAT no distingue botín de bota)
    "tenis":       "53111902",  # Calzado deportivo/atlético para mujer
    "nina":        "53111604",  # Zapatos para niña (default -- esta categoría no distingue tipo de calzado)
    "_default":    "53111600",  # Zapatos (genérico)
}

# Medidas de caja por par, confirmadas por el negocio (cm/kg). La medida más
# larga siempre va en "profundidad" (measure/unit de la columna T/U), como
# exige la plantilla.
_CAJAS = {
    "botas":    {"depth": "60", "width": "35", "height": "12", "weight": "1.8"},
    "botines":  {"depth": "35", "width": "35", "height": "12", "weight": "1.3"},
    "_default": {"depth": "30", "width": "26", "height": "12", "weight": "0.9"},
}

_GENERO_POR_CATEGORIA        = {"nina": "Niña"}          # resto -> "Mujer"
_SHOE_CATEGORY_POR_CATEGORIA = {"nina": "Zapatos de niña"}  # resto -> "Zapatos de mujer"
_AGE_GROUP_POR_CATEGORIA     = {"nina": "Infantil"}       # resto -> "Adulto"

# Normalizado (sin acentos, minúsculas) -> valor de la lista cerrada colorCategory
# de Walmart (Hidden_footwear_other!BN21:BN56). Mismo criterio que _MAIN_COLOR
# de mercadolibre.py, adaptado a las opciones que sí existen en esta lista.
_COLOR_CATEGORY = {
    "negro": "Negro", "black": "Negro",
    "blanco": "Blanco", "white": "Blanco",
    "azul": "Azul", "blue": "Azul",
    "rojo": "Rojo", "red": "Rojo",
    "marron": "Café", "cafe": "Café", "brown": "Café", "camel": "Café", "camello": "Camello",
    "latte": "Beige", "beige": "Beige", "nude": "Beige", "hueso": "Beige",
    "rosa": "Rosa", "pink": "Rosa", "fucsia": "Fucsia",
    "violeta": "Morado", "morado": "Morado", "lila": "Lila", "purpura": "Morado",
    "verde": "Verde", "green": "Verde",
    "naranja": "Anaranjado", "orange": "Anaranjado", "anaranjado": "Anaranjado",
    "amarillo": "Amarillo", "yellow": "Amarillo",
    "gris": "Gris", "gray": "Gris",
    "dorado": "Dorado", "gold": "Dorado", "oro": "Dorado",
    "plateado": "Plateado", "silver": "Plateado", "plata": "Plateado", "inox": "Acero Inox",
    "celeste": "Aqua", "aqua": "Aqua", "turquesa": "Turquesa",
    "transparente": "Transparente", "vino": "Vino", "chocolate": "Chocolate", "tabaco": "Tabaco",
    "multicolor": "Multicolor",
}

# Tallas válidas de la lista cerrada shoeSize (Hidden_footwear_other!BK21:BK59):
# "12 (MX)" .. "31 (MX)" en pasos de 0.5.
_TALLAS_VALIDAS_MX = {f"{n/2:g} (MX)" for n in range(24, 63)}


def _normalizar(s: str) -> str:
    s = (s or "").strip().lower()
    for a, b in (("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u"), ("ñ", "n")):
        s = s.replace(a, b)
    return s


def _cloudinary_cuadrada(url: str, size: int = 2200) -> str:
    marcador = "/image/upload/"
    if not url or marcador not in url:
        return url
    viejo = url.replace(marcador, f"{marcador}c_fill,g_auto,w_{size},h_{size}/", 1)
    if size == 2200:   # recorte propio con Pillow (no gasta transformaciones de Cloudinary); si falla, redirige al de Cloudinary
        from routers.imgmk import url_mk
        return url_mk("wm", url, viejo)
    return viejo


def _talla_display(talla) -> str:
    return str(talla or "").strip().replace("_", ".")


def _gtin14_valido(cuerpo13: str) -> str:
    """Calcula el dígito verificador GS1 (mod 10, pesos 3/1 alternados desde
    la derecha) y regresa un GTIN-14 completo. Un GTIN "al azar" (14 dígitos
    sin este checksum) no es un identificador válido de verdad -- confirmado
    con 2 reportes de error reales de Walmart (2026-07-21) donde números de
    14 dígitos sin checksum daban error inconsistente ('SKU requerido' en
    unas filas, 'Product ID inválido' en otras, misma estructura, sin patrón)."""
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(cuerpo13)))
    digito_verificador = (10 - (total % 10)) % 10
    return f"{cuerpo13}{digito_verificador}"


def _fila_variante(producto: dict, variante: dict, es_primaria: bool) -> dict:
    """Arma un dict {columna_Zapatos: valor} para una variante (talla+color =
    1 SKU). Las columnas están fijas a mano según la plantilla oficial (hoja
    Zapatos, filas 4/5) -- varias columnas repiten el mismo xmlName
    (measure/unit x4, productSecondaryImageURL x4) por lo que no se puede
    resolver por nombre, solo por posición."""
    categoria = producto.get("categoria") or ""
    nombre    = producto.get("nombre") or ""
    sku       = variante.get("sku") or ""
    # El campo "SKU" de Walmart no acepta más de 15 caracteres (confirmado con
    # reporte de error real, 2026-07-21) -- el sku interno (ej.
    # "O-FLT-0279-NUD-23_5") lo excede casi siempre. Se usa un código corto
    # fijo por variante (columna variantes.sku_walmart, generado por
    # migración) en su lugar; el orden de ventas y la sincronización de
    # inventario ya hacen el match contra esta misma columna, no contra sku.
    import hashlib as _hashlib
    sku_walmart = variante.get("sku_walmart")
    if not sku_walmart:
        # Variante creada después de la migración que agregó esta columna --
        # se calcula y se guarda ahora para que quede fijo (la sincronización
        # de inventario y el match de pedidos entrantes dependen de que este
        # valor sea estable, no se puede recalcular distinto cada vez).
        sku_walmart = _hashlib.md5((variante.get("id") or sku).encode()).hexdigest()[:12]
        if variante.get("id"):
            try:
                supabase_patch(f"variantes?id=eq.{variante['id']}", {"sku_walmart": sku_walmart})
            except Exception:
                pass
    color     = variante.get("color") or ""
    talla     = _talla_display(variante.get("talla"))
    caja      = _CAJAS.get(categoria, _CAJAS["_default"])
    clave_sat = _SAT_CLAVE_PRODSERV.get(categoria, _SAT_CLAVE_PRODSERV["_default"])

    fotos = list(variante.get("imagenes") or [])
    if not fotos and variante.get("foto_url"):
        fotos = [variante["foto_url"]]
    if not fotos and producto.get("imagen_principal"):
        fotos = [producto["imagen_principal"]]
    fotos = [f for f in fotos if f]
    imagen_principal = _cloudinary_cuadrada(fotos[0]) if fotos else ""
    # La plantilla oficial trae 4 columnas de foto secundaria (AJ/AK/AL/AM),
    # no 3 -- antes se mandaban solo 3 y se perdía la 4ta foto disponible.
    imagenes_extra    = [_cloudinary_cuadrada(u) for u in fotos[1:5]]

    color_categoria = _COLOR_CATEGORY.get(_normalizar(color), "Multicolor")
    genero          = _GENERO_POR_CATEGORIA.get(categoria, "Mujer")
    shoe_category   = _SHOE_CATEGORY_POR_CATEGORIA.get(categoria, "Zapatos de mujer")
    age_group       = _AGE_GROUP_POR_CATEGORIA.get(categoria, "Adulto")
    material        = producto.get("material") or "Sintético"
    talla_walmart   = f"{talla} (MX)"
    # F ("Product ID") con tipo "GTIN" tiene que ser un GTIN-14 real, con
    # dígito verificador GS1 válido -- un número de 14 dígitos al azar (sin
    # checksum) no basta: Walmart lo procesaba de forma inconsistente ("SKU
    # requerido" en unas filas, "Product ID inválido" en otras, sin patrón,
    # en filas con la misma estructura). Se deriva un cuerpo de 13 dígitos
    # único por variante (hash estable de su id) y se le calcula el dígito
    # verificador real.
    _hash_variante = int(_hashlib.md5((variante.get("id") or sku).encode()).hexdigest(), 16)
    _cuerpo13 = str(_hash_variante % 10**13).zfill(13)
    product_id_corto = _gtin14_valido(_cuerpo13)

    fila = {
        # OJO: Walmart confirmó por escrito (ver comentario junto a
        # _TEMPLATE_PATH) que E="GTIN" es la forma correcta de pedir la carga
        # sin UPC (folio 15476267), pero F ("Product ID"/"Identificador de
        # Producto Adicional") DEBE ser único por fila Y de máximo 14
        # caracteres -- confirmado con dos reportes de error reales de
        # Walmart (2026-07-21): con F="CUSTOM" fijo en las 28 filas, Walmart
        # trataba "CUSTOM" como si fuera el identificador único del artículo
        # ("duplicate items for SKU='CUSTOM'"); al cambiarlo al sku real
        # (único pero >14 caracteres) salió "no puede exceder 14 caracteres".
        # En ambos casos también marcaba 'SKU' como obligatorio/faltante --
        # parece ser un error en cascada del mismo problema, no uno aparte.
        "D": sku_walmart, "E": "GTIN", "F": product_id_corto,
        "G": f"{nombre} {color} Talla {talla} - Marca May"[:200],
        "H": "May",
        "I": imagen_principal,
        "J": f"Calzado {nombre} color {color}; Marca May; talla {talla} (sistema mexicano)"[:4000],
        "K": (producto.get("descripcion") or f"{nombre}. Calzado Marca May, color {color}, talla {talla}.")[:4000],
        # mismo precio que el feed por API: precio del panel + ajuste de maniobra/envío de Walmart
        "L": (round(float(producto.get("precio_menudeo") or 0) + _WM_AJUSTE_PRECIO, 2) if float(producto.get("precio_menudeo") or 0) > 0 else 0.0),
        "M": "May",
        "N": clave_sat,
        "O": "No",
        "P": caja["width"],  "Q": "cm",
        "R": caja["height"], "S": "cm",
        "T": caja["depth"],  "U": "cm",
        "V": caja["weight"], "W": "kg",
        "X": "0",
        "Y": "Garantía de 30 días por defectos de fabricación.",
        "Z": "Aplica por defectos de fabricación bajo uso normal del producto.",
        "AA": "1",
        "AB": "MX - México",
        "AC": "1 par de zapatos",
        "AD": "Nuevo",
        "AE": genero,
        "AF": color_categoria,
        "AG": "1",
        "AH": material,
        "AI": "Uso diario",
        "AQ": "México",
        "BL": shoe_category,
        "BK": age_group,
        "BP": color,
        "DB": f"{producto.get('sku_interno','')}-{_normalizar(color)}",
        "DC": "Talla del Zapato",
        "DD": "Sí" if es_primaria else "No",
        "DE": "Color",
        "DF": imagen_principal,
        "DI": "No",
        "DK": "No",
    }
    if talla_walmart in _TALLAS_VALIDAS_MX:
        fila["BJ"] = talla_walmart
    for letra, url in zip(("AJ", "AK", "AL", "AM"), imagenes_extra):
        fila[letra] = url
    return fila


# ─── Feed JSON (MP_ITEM_INTL) ──────────────────────────────────────────────
# La plantilla XLSX de arriba (_fila_variante) ya NO se acepta -- la cuenta
# quedo del lado del "Global Marketplace Platform" nuevo, que rechaza TODA
# subida de item con feedType="item" (el de la plantilla vieja) con el error
# REQUEST_CONTENT_DEPRECATED_VERSION.GMP_GATEWAY_API, confirmado con 7
# intentos reales fallidos entre julio y octubre 2026 -- cambiar solo el
# feedType a "MP_ITEM" (el de EE.UU.) tampoco sirve, sigue dando el mismo
# error. El formato correcto para la cuenta de Mexico es un FEED JSON con
# feedType="MP_ITEM_INTL", confirmado 3 formas:
#   1. La documentacion mx-marketplace/item-spec-v4x menciona explicitamente
#      "MX_MP_ITEM_INTL_SPEC.json" + feedType=MP_ITEM_INTL para Mexico.
#   2. Al probar POST /v3/items/spec con feedType=MP_ITEM_INTL, Walmart YA NO
#      devuelve el error de flujo obsoleto (si devuelve "no schema found" por
#      el product type, pero eso es un error distinto y esperado al probar
#      con un nombre de product type incorrecto).
#   3. El archivo de schema real se descargo directo de Walmart
#      (https://developer.walmart.com/file/mp/mx/MX_MP_ITEM_INTL_SPEC.json,
#      ~4 MB, guardado como referencia) y de ahi se sacaron TODOS los campos,
#      nombres y listas de valores de abajo -- no son una suposicion de un
#      resumen de documentacion, son el schema real tal como lo entrega
#      Walmart hoy. La version vigente segun ese archivo es "3.19" (no "4.2"
#      ni "5.0", que son de los mercados de EE.UU./Canada, NO de Mexico).
_WM_FEED_VERSION  = "3.19"
_WM_SUBCATEGORY   = "footwear_other"   # unica subcategoria de calzado en el enum real
_WM_PRODUCT_TYPE  = "Zapatos"          # nombre real (en español) de la key dentro de "Visible"


# Pesos que se suman al precio_menudeo del panel para publicar en Walmart (pedido
# del dueño, 2026-10-02): Walmart descuenta costos de maniobra y de envío además
# de la comisión (15% en Zapatos; 19.5% con Premium MSI).
_WM_AJUSTE_PRECIO = 150

_GTIN_AJENO_LAMPARA = "06104895314205"   # el que por error se pego a una lampara real (ver nota de CUSTOM)
_TACON_ESTILO_WM = {"bloque": "Bloque", "aguja": "Stiletto", "plataforma": "Plataforma", "cuna": "Cuña"}
_SHOE_STYLE_WM = {"tacones": "Tacones", "sandalias": "Sandalias", "flats": "Flats", "botas": "Botas",
                  "botines": "Botines", "plataformas": "Plataformas", "tenis": "Tenis", "nina": "Zapatos de niña"}


def _gtins_walmart() -> dict:
    """{sku: gtin} de lo que YA existe en Walmart. Para artículos creados con
    exención de GTIN ("CUSTOM") Walmart les asigna su propio GTIN, y ese es el
    que hay que mandar al actualizarlos o renombrar su SKU (CUSTOM solo vale
    para crear)."""
    mapa, offset = {}, 0
    try:
        while True:
            resp = walmart_get("/items", params={"limit": 200, "offset": offset})
            lote = resp.get("ItemResponse") or []
            for i in lote:
                if i.get("sku") and i.get("gtin"):
                    mapa[i["sku"]] = i["gtin"]
            offset += len(lote)
            if not lote or offset >= int(resp.get("totalItems") or 0):
                break
    except HTTPException:
        pass
    return mapa


def _item_json(producto: dict, variante: dict, es_primaria: bool, gtins: dict = None) -> dict:
    """Arma un objeto MPItem (Orderable + Visible.Zapatos) para una variante,
    usando los nombres de campo reales del schema MX_MP_ITEM_INTL_SPEC.json
    (no los de la plantilla XLSX vieja, que usaba otro feed por completo).

    SKU: el real del ERP (variantes.sku). Los artículos publicados antes con el
    código corto (sku_walmart, un hash de 12 caracteres hecho para el límite de
    15 de la plantilla vieja) se renombran con SkuUpdate="Sí" mandando el GTIN
    que Walmart les asignó -- así conservan su ficha."""
    gtins = gtins or {}
    categoria = producto.get("categoria") or ""
    nombre    = producto.get("nombre") or ""
    sku       = variante.get("sku") or ""

    import hashlib as _hashlib
    sku_walmart = variante.get("sku_walmart")
    if not sku_walmart:
        sku_walmart = _hashlib.md5((variante.get("id") or sku).encode()).hexdigest()[:12]
        if variante.get("id"):
            try:
                supabase_patch(f"variantes?id=eq.{variante['id']}", {"sku_walmart": sku_walmart})
            except Exception:
                pass

    color = " ".join((variante.get("color") or "").split())
    nombre = " ".join(nombre.split())   # el ERP trae espacios sobrantes ("Vino ", nombres con doble espacio)
    talla = _talla_display(variante.get("talla"))
    caja  = _CAJAS.get(categoria, _CAJAS["_default"])
    clave_sat = _SAT_CLAVE_PRODSERV.get(categoria, _SAT_CLAVE_PRODSERV["_default"])

    fotos = list(variante.get("imagenes") or [])
    if not fotos and variante.get("foto_url"):
        fotos = [variante["foto_url"]]
    if not fotos and producto.get("imagen_principal"):
        fotos = [producto["imagen_principal"]]
    fotos = [f for f in fotos if f]
    imagen_principal = _cloudinary_cuadrada(fotos[0]) if fotos else ""
    # Fotos adicionales (hasta 4, igual que la plantilla vieja) -- sin esto
    # Walmart solo mostraba la portada (confirmado por el dueño en vivo).
    imagenes_extra = [_cloudinary_cuadrada(u) for u in fotos[1:5]]

    color_categoria = _COLOR_CATEGORY.get(_normalizar(color), "Multicolor")
    genero          = _GENERO_POR_CATEGORIA.get(categoria, "Mujer")
    shoe_category   = _SHOE_CATEGORY_POR_CATEGORIA.get(categoria, "Zapatos de mujer")
    age_group       = _AGE_GROUP_POR_CATEGORIA.get(categoria, "Adulto")
    material        = producto.get("material") or "Sintético"
    talla_walmart   = f"{talla} (MX)"

    sku_real = (variante.get("sku") or "").strip()
    gtin_existente, renombrar = gtins.get(sku_real), False
    if not gtin_existente:
        g = gtins.get(sku_walmart)
        if g and g != _GTIN_AJENO_LAMPARA:   # el de la lámpara NO se renombra, se crea uno nuevo limpio
            gtin_existente, renombrar = g, True

    orderable = {
        "sku": sku_real,
        # La cuenta YA TIENE aprobada la exencion de GTIN (confirmado por el
        # dueño) -- "CUSTOM" es el valor reservado documentado para eso
        # (productIdType se deja en "GTIN"). Antes se mandaba un GTIN-14
        # inventado con digito verificador valido, pensando que cualquier
        # numero "estructuralmente valido" bastaba: en la practica Walmart lo
        # trato como un GTIN real y enganchó la oferta a la ficha de OTRO
        # producto ya existente en su catalogo (una lampara ajena, con fotos y
        # descripcion rotas) -- confirmado viendo el listado real en vivo.
        # Con exencion de por medio, "CUSTOM" evita precisamente ese riesgo:
        # crea una ficha nueva que el vendedor SI controla (fotos, descripcion,
        # variantes), en vez de pelear por una ficha de catalogo ajena.
        "productIdentifiers": {"productIdType": "GTIN", "productId": gtin_existente or "CUSTOM"},
        "productName": f"{nombre} {color} Talla {talla} - Marca May"[:200],
        "brand": "May",
        "manufacturer": "May",
        "mainImageUrl": imagen_principal,
        "shortDescription": (f"Calzado {nombre} color {color}; Marca May; "
                              f"talla {talla} (sistema mexicano)")[:4000],
        "keyFeatures": [
            f"Color {color}"[:4000],
            f"Talla {talla} (sistema mexicano)"[:4000],
            f"Material: {material}"[:4000],
        ],
        # Precio de menudeo del panel + _WM_AJUSTE_PRECIO: Walmart descuenta
        # comisión, maniobra y envío del pago al vendedor.
        "price": (round(float(producto["_precio_walmart"]), 2) if producto.get("_precio_walmart")
                  else round(float(producto.get("precio_menudeo") or 0) + _WM_AJUSTE_PRECIO, 2)
                  if float(producto.get("precio_menudeo") or 0) > 0 else 0.0),
        "ProductTaxCode": int(clave_sat),
        # OBLIGATORIO: omitirlo hace que Walmart rechace el artículo ("Condición is a
        # required attribute", probado 2026-10-02). La etiqueta "Reacondicionado" que
        # se vio en la página venía de la ficha ajena de la lámpara (variante principal
        # del grupo), no de este valor.
        "condition": "Nuevo",
        "hasNomCertification": "No",
        "hazardousMaterialsInd": "No",
        "msiEligible": "No",
        "shippingDiscount": 0,
        "sellerWarranty": "Garantía de 30 días por defectos de fabricación.",
        "sellerWarrantyCondition": "Aplica por defectos de fabricación bajo uso normal del producto.",
        "sellerWarrantyPeriod": 1,
        "countryOfOriginAssembly": ["MX - México"],
        # "País de Envío" (opcional en el schema, pero la plantilla vieja lo
        # mandaba y el dueño lo pidió): desde donde sale el paquete.
        "shippingCountryOfOrigin": "México",
        "itemsIncluded": "1 par de zapatos",
        "ShippingWeight":           {"measure": float(caja["weight"]), "unit": "kg"},
        "ShippingDimensionsWidth":  {"measure": float(caja["width"]),  "unit": "cm"},
        "ShippingDimensionsHeight": {"measure": float(caja["height"]), "unit": "cm"},
        "ShippingDimensionsDepth":  {"measure": float(caja["depth"]),  "unit": "cm"},
    }
    if imagenes_extra:
        orderable["productSecondaryImageURL"] = imagenes_extra
    if renombrar:
        orderable["SkuUpdate"] = "Sí"

    visible_zapatos = {
        "gender": genero,
        "material": material,
        "colorCategory": [color_categoria],
        "activity": ["Uso diario"],
        "countPerPack": 1,
        "color": [color] if color else [color_categoria],
        "shoeCategory": shoe_category,
        "ageGroup": [age_group],
        "variantGroupId": f"{producto.get('sku_interno','')}-{_normalizar(color)}"[:300],
        "variantAttributeNames": ["Talla del Zapato"],
        "isPrimaryVariant": "Sí" if es_primaria else "No",
    }
    if talla_walmart in _TALLAS_VALIDAS_MX:
        visible_zapatos["shoeSize"] = talla_walmart

    # Temporada y año: mismo criterio que mercadolibre.py -- la que se eligió
    # en el producto (temporada = otono_invierno / primavera_verano); si quedó
    # en "Automático" (vacío), se infiere de la descripción y por defecto es
    # primavera/verano. El año es el actual (igual que en ML).
    temporada = (producto.get("temporada") or "").strip()
    if temporada not in ("otono_invierno", "primavera_verano"):
        desc_lower = (producto.get("descripcion") or "").lower()
        temporada = ("otono_invierno" if any(p in desc_lower for p in ("otoño", "invierno"))
                     else "primavera_verano")
    visible_zapatos["season"] = (["Otoño", "Invierno"] if temporada == "otono_invierno"
                                 else ["Primavera", "Verano"])

    # Datos de calzado que ya están capturados en el producto del ERP.
    suela = _normalizar(producto.get("material_suela") or "")
    if "sintet" in suela:
        visible_zapatos["shoeSoleMaterial"] = "Sintético"
    elif "piel" in suela or "cuero" in suela:
        visible_zapatos["shoeSoleMaterial"] = "Cuero"
    tacon = (producto.get("tipo_tacon") or "").strip().lower()
    if tacon in _TACON_ESTILO_WM:
        visible_zapatos["footwearHeelStyle"] = _TACON_ESTILO_WM[tacon]
    try:
        altura_cm = float(producto.get("altura_tacon") or 0)
    except (TypeError, ValueError):
        altura_cm = 0
    if altura_cm > 0 and tacon != "sin_tacon":
        visible_zapatos["heelHeight"] = {"measure": round(altura_cm * 10, 3), "unit": "mm"}
    ocasiones = [str(o).strip().capitalize() for o in (producto.get("ocasion") or []) if str(o).strip()]
    if ocasiones:
        visible_zapatos["occasion"] = ocasiones
    if categoria in _SHOE_STYLE_WM:
        visible_zapatos["shoeStyle"] = _SHOE_STYLE_WM[categoria]
    import datetime as _dt
    visible_zapatos["seasonYear"] = _dt.datetime.now().year

    return {"Orderable": orderable, "Visible": {_WM_PRODUCT_TYPE: visible_zapatos}}


def _generar_feed_json(items: list) -> bytes:
    gtins = _gtins_walmart()
    mp_items = [_item_json(it["producto"], it["variante"], it["es_primaria"], gtins) for it in items]
    feed = {
        "MPItemFeedHeader": {
            "version": _WM_FEED_VERSION,
            "mart": "WALMART_MEXICO",
            "locale": "es",
            "subset": "EXTERNAL",
            "sellingChannel": "marketplace",
            "processMode": "REPLACE",
            "subCategory": _WM_SUBCATEGORY,
        },
        "MPItem": mp_items,
    }
    return json.dumps(feed, ensure_ascii=False).encode("utf-8")


def _variantes_publicables() -> list:
    """Productos activos (excepto 'accesorios', fuera del alcance de la
    categoría Zapatos aprobada) con sus variantes activas, listas para armar
    el feed. Se agrupa por (producto_id, color) para elegir una variante
    "primaria" por grupo de talla -- Walmart la exige para variantes.

    Cacheado 30 min (mismo TTL que productos/variantes en el resto del
    sistema) -- esta función volvía a jalar productos+variantes+inventario
    completos de Supabase (~2.9 MB) en CADA llamada, y el panel la dispara
    cada 90s solo para el badge de notificación (catalogo-sin-publicar),
    sin importar si el admin está viendo esa sección o no. Sin caché, eso
    solo eran ~1+ GB/día de egress de Supabase por una sola pestaña abierta."""
    cached = cache_get("walmart_variantes_publicables")
    if cached is not None:
        return cached
    productos = supabase_get_all(
        "productos?activo=eq.true&categoria=neq.accesorios"
        "&select=id,sku_interno,nombre,categoria,precio_menudeo,descripcion,material,imagen_principal,temporada,"
        "material_suela,tipo_tacon,altura_tacon,ocasion&order=id"
    )
    # Modelos de uso interno (lotes "OFERTA250", "OFERTA200", etc.) no se publican
    # en ningún canal externo, solo existen para uso interno del ERP.
    productos = [p for p in productos if not _normalizar(p.get("nombre") or "").startswith("oferta")
                 and not _normalizar(p.get("sku_interno") or "").startswith("oferta")]
    if not productos:
        return []
    ids_str   = ",".join(p["id"] for p in productos)
    variantes = supabase_get_all(
        f"variantes?producto_id=in.({ids_str})&activa=eq.true"
        "&select=id,producto_id,sku,sku_walmart,color,talla,foto_url,imagenes&order=id"
    )
    # Sin order=, la paginación de PostgREST puede saltarse o repetir filas entre
    # páginas (el orden físico cambia con cada UPDATE): faltaban ~24 variantes.
    inventario = supabase_get_all("inventario?select=variante_id,cantidad,sucursal_id&order=variante_id,sucursal_id")
    stock_por_variante: dict = {}
    for row in inventario:
        stock_por_variante[row["variante_id"]] = stock_por_variante.get(row["variante_id"], 0) + (row.get("cantidad") or 0)

    productos_por_id = {p["id"]: p for p in productos}
    grupos: dict = {}   # (producto_id, color) -> [variantes]
    for v in variantes:
        grupos.setdefault((v["producto_id"], v.get("color")), []).append(v)

    resultado = []
    for (pid, color), vs in grupos.items():
        producto = productos_por_id.get(pid)
        if not producto or not producto.get("sku_interno"):
            continue
        # Fotos únicas del color (mismo criterio que /ml/catalogo-sin-publicar: se
        # exigen 3+ fotos por color, no solo "alguna" foto).
        fotos_color: set = set()
        for v in vs:
            fotos_color.update(u for u in (v.get("imagenes") or []) if u)
            if v.get("foto_url"):
                fotos_color.add(v["foto_url"])
        if not fotos_color and producto.get("imagen_principal"):
            fotos_color.add(producto["imagen_principal"])
        vs_ordenadas = sorted(vs, key=lambda v: _talla_display(v.get("talla")))
        for i, v in enumerate(vs_ordenadas):
            resultado.append({
                "producto": producto,
                "variante": v,
                "es_primaria": i == 0,
                "stock": stock_por_variante.get(v["id"], 0),
                "num_fotos_color": len(fotos_color),
            })
    cache_set("walmart_variantes_publicables", resultado, ttl=1800)
    return resultado


def _validar_fila(item: dict) -> list:
    """Devuelve la lista de problemas encontrados en un item antes de mandarlo
    a Walmart (no bloquea la generación del preview, solo informa)."""
    problemas = []
    p, v = item["producto"], item["variante"]
    if not v.get("sku"):
        problemas.append("variante sin SKU")
    if not v.get("color"):
        problemas.append("variante sin color")
    if not v.get("talla"):
        problemas.append("variante sin talla")
    # Mismo mínimo que /ml/catalogo-sin-publicar: 3+ fotos por color, no solo "alguna" foto.
    num_fotos = item.get("num_fotos_color", 0)
    if num_fotos == 0:
        problemas.append("sin fotos (ni de la variante ni del producto)")
    elif num_fotos < 3:
        problemas.append(f"solo {num_fotos} foto(s) en este color -- Walmart pide 3+")
    if not float(p.get("precio_menudeo") or 0):
        problemas.append("precio_menudeo vacío o 0")
    talla_w = f"{_talla_display(v.get('talla'))} (MX)"
    if talla_w not in _TALLAS_VALIDAS_MX:
        problemas.append(f"talla '{v.get('talla')}' fuera del rango 12-31 (MX) de Walmart")
    return problemas


def _productos_pendientes_walmart() -> list:
    """Agrupa _variantes_publicables() por producto y excluye los que ya
    tienen un registro exitoso en `walmart_publicaciones` -- mismo patrón que
    _productos_sin_publicar_shein() -- para que "publicar catálogo" solo
    ofrezca modelos nuevos, no reenvíe todo cada vez."""
    items = _variantes_publicables()
    ya_enviados_ids = {
        r["producto_id"] for r in supabase_get_all("walmart_publicaciones?exito=eq.true&select=producto_id")
    }
    por_producto: dict = {}
    for it in items:
        pid = it["producto"]["id"]
        if pid in ya_enviados_ids:
            continue
        grupo = por_producto.setdefault(pid, {"producto": it["producto"], "items": []})
        grupo["items"].append(it)
    return list(por_producto.values())


@router.get("/catalogo-sin-publicar")
def catalogo_sin_publicar():
    """Lista de productos del ERP que todavía no se han enviado (con éxito) a
    Walmart, con el detalle de si están listos o tienen pendientes -- para
    publicar de a uno o varios desde el panel, igual que en MercadoLibre/SHEIN."""
    grupos = _productos_pendientes_walmart()
    resultado = []
    for g in grupos:
        problemas_por_item = [_validar_fila(it) for it in g["items"]]
        listo = all(not p for p in problemas_por_item)
        problemas_unicos = sorted({p for lista in problemas_por_item for p in lista})
        colores = sorted({it["variante"].get("color") for it in g["items"] if it["variante"].get("color")})
        resultado.append({
            "id": g["producto"]["id"],
            "sku_interno": g["producto"].get("sku_interno"),
            "nombre": g["producto"].get("nombre"),
            "precio_menudeo": float(g["producto"].get("precio_menudeo") or 0),
            "precio_walmart": round(float(g["producto"].get("precio_menudeo") or 0) + _WM_AJUSTE_PRECIO, 2),
            "categoria": g["producto"].get("categoria"),
            "num_variantes": len(g["items"]),
            "num_colores": len(colores),
            "listo": listo,
            "problemas": problemas_unicos,
        })
    resultado.sort(key=lambda p: (not p["listo"], p["nombre"] or ""))
    return {"total": len(resultado), "listos": sum(1 for p in resultado if p["listo"]), "productos": resultado}


@router.get("/producto/{sku_interno}/preview")
def producto_preview(sku_interno: str):
    """Detalle de un solo producto (todas sus variantes) para la pestaña
    "Publicar nuevo" -- precio/nombre actuales para prellenar los campos
    editables, y el detalle de qué le falta a cada variante antes de publicar."""
    items = [it for it in _variantes_publicables() if it["producto"].get("sku_interno") == sku_interno]
    if not items:
        raise HTTPException(404, "No se encontraron variantes publicables para ese SKU (¿está activo? ¿es categoría 'accesorios'?)")
    producto = items[0]["producto"]
    variantes = [{
        "sku": it["variante"]["sku"], "color": it["variante"].get("color"), "talla": it["variante"].get("talla"),
        "stock": it["stock"], "problemas": _validar_fila(it),
    } for it in items]
    ya_publicado = bool(supabase_get_all(f"walmart_publicaciones?producto_id=eq.{producto['id']}&exito=eq.true&limit=1"))
    return {
        "id": producto["id"], "sku_interno": producto.get("sku_interno"), "nombre": producto.get("nombre"),
        "precio_menudeo": float(producto.get("precio_menudeo") or 0), "categoria": producto.get("categoria"),
        "precio_walmart": round(float(producto.get("precio_menudeo") or 0) + _WM_AJUSTE_PRECIO, 2),
        "ya_publicado": ya_publicado, "variantes": variantes,
    }


@router.get("/feed/preview")
def feed_preview():
    """Dry-run: arma las filas del feed en memoria SIN tocar Walmart, para
    revisar antes de subir nada. Muestra conteos y qué le falta a cada item."""
    items = _variantes_publicables()
    filas_ok, filas_con_problemas = [], []
    for item in items:
        problemas = _validar_fila(item)
        entrada = {
            "sku": item["variante"].get("sku"),
            "producto": item["producto"].get("nombre"),
            "color": item["variante"].get("color"),
            "talla": item["variante"].get("talla"),
            "stock": item["stock"],
            "problemas": problemas,
        }
        (filas_con_problemas if problemas else filas_ok).append(entrada)
    return {
        "total": len(items),
        "listos_para_walmart": len(filas_ok),
        "con_problemas": len(filas_con_problemas),
        "muestra_listos": filas_ok[:10],
        "items_con_problemas": filas_con_problemas,
    }


def _generar_workbook(items: list) -> bytes:
    import openpyxl
    wb = openpyxl.load_workbook(_TEMPLATE_PATH)
    ws = wb[_TEMPLATE_SHEET]
    row = _DATA_START_ROW
    for item in items:
        fila = _fila_variante(item["producto"], item["variante"], item["es_primaria"])
        for col, val in fila.items():
            ws[f"{col}{row}"] = val
        row += 1
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@router.get("/feed/plantilla")
def feed_plantilla(solo_listos: bool = True, producto_ids: str = None):
    """Genera y descarga la plantilla oficial de Walmart ya llena con el
    catálogo actual -- para revisarla a mano o subirla manualmente desde
    Seller Center si no se quiere usar la API todavía."""
    items = _variantes_publicables()
    if producto_ids:
        p_ids = set(producto_ids.split(","))
        items = [it for it in items if str(it["producto"]["id"]) in p_ids]
    elif solo_listos:
        items = [it for it in items if not _validar_fila(it)]
    if not items:
        raise HTTPException(400, "No hay variantes listas para incluir en el feed")
    contenido = _generar_workbook(items)
    nombre = f"walmart_zapatos_{datetime_now_str()}.xlsx"
    return StreamingResponse(
        io.BytesIO(contenido),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{nombre}"'},
    )


def _filtrar_items(items: list, solo_con_stock: bool, min_fotos: int) -> list:
    """El límite de anuncios de Walmart cuenta SKUs (talla+color): con estos filtros solo
    se publican las variantes que realmente se pueden vender y que tienen fotos propias."""
    if solo_con_stock:
        items = [it for it in items if (it["stock"] or 0) > 0]
    if min_fotos:
        items = [it for it in items if _fotos_variante(it["variante"]) >= min_fotos]
    if solo_con_stock or min_fotos:
        # Walmart exige una variante "primaria" por grupo (producto+color): se recalcula
        # con las que quedaron, porque la original pudo haberse filtrado.
        grupos: dict = {}
        for it in items:
            grupos.setdefault((it["producto"]["id"], it["variante"].get("color")), []).append(it)
        items = []
        for g in grupos.values():
            g.sort(key=lambda x: _talla_display(x["variante"].get("talla")))
            items.extend({**it, "es_primaria": i == 0} for i, it in enumerate(g))
    return items


def _fotos_variante(v: dict) -> int:
    """Fotos distintas propias de la variante (sin contar las del producto)."""
    return len({f for f in list(v.get("imagenes") or []) + [v.get("foto_url")] if f})


def datetime_now_str() -> str:
    import datetime as _dt
    return _dt.datetime.now().strftime("%Y%m%d_%H%M%S")


@router.post("/feed/subir")
def feed_subir(solo_listos: bool = True, confirmar: bool = False, sku_interno: str = None,
                titulo: str = None, precio: float = None, excluir_sku_walmart: str = None,
                precio_walmart: float = None, solo_con_stock: bool = False, min_fotos: int = 0,
                solo_sku: str = None):
    """Sube el feed a Walmart vía Feeds API (POST /v3/feeds?feedType=item,
    multipart). Crea publicaciones REALES en Walmart -- por eso exige
    confirmar=true explícito y no corre solo. Devuelve el feedId para
    consultar el estado con GET /walmart/feed/{feed_id}.

    Pasa sku_interno para limitar la subida a un solo producto (todas sus
    variantes/colores/tallas) -- útil para probar antes de subir el catálogo
    completo. titulo/precio (solo válidos junto con sku_interno) sobreescriben
    el nombre y precio_menudeo del ERP nada más para esta subida, sin tocar
    el producto real."""
    if not confirmar:
        raise HTTPException(400, "Pasa confirmar=true para subir el feed de verdad a Walmart (esto publica productos reales)")
    items = _variantes_publicables()
    if sku_interno:
        items = [it for it in items if it["producto"].get("sku_interno") == sku_interno]
        if not items:
            raise HTTPException(404, f"No se encontraron variantes publicables para sku_interno='{sku_interno}'")
        if titulo or precio or precio_walmart:
            producto_override = dict(items[0]["producto"])
            if titulo:
                producto_override["nombre"] = titulo
            if precio:
                producto_override["precio_menudeo"] = precio   # precio BASE: se le suma el ajuste de Walmart
            if precio_walmart:
                producto_override["_precio_walmart"] = precio_walmart   # precio FINAL exacto, sin más ajuste
            # Copias: items viene de una caché de 30 min; antes se mutaba y el
            # título/precio de una publicación se le quedaban pegados al siguiente.
            items = [{**it, "producto": producto_override} for it in items]
    if solo_sku:
        # Una sola variante (talla+color): cuenta 1 SKU contra el límite de Walmart.
        # Es la primaria de su grupo porque va sola.
        items = [{**it, "es_primaria": True} for it in items if it["variante"].get("sku") == solo_sku]
        if not items:
            raise HTTPException(404, f"No se encontró la variante '{solo_sku}' entre las publicables")
    if excluir_sku_walmart:
        excluir = {s.strip() for s in excluir_sku_walmart.split(",") if s.strip()}
        items = [it for it in items if it["variante"].get("sku_walmart") not in excluir]
    items = _filtrar_items(items, solo_con_stock, min_fotos)
    if solo_listos:
        items = [it for it in items if not _validar_fila(it)]
    if not items:
        raise HTTPException(400, "No hay variantes listas para incluir en el feed")
    # El feed XLSX (feedType "item" o "MP_ITEM") ya no se acepta para esta
    # cuenta -- ver el comentario grande junto a _item_json. Se manda el feed
    # JSON con feedType=MP_ITEM_INTL, el formato real para Mexico.
    contenido = _generar_feed_json(items)
    try:
        resp = walmart_post_file(
            "/feeds", {"feedType": "MP_ITEM_INTL"}, "walmart_zapatos.json", contenido,
            mime="application/json",
        )
    except HTTPException as e:
        _registrar_publicaciones(items, exito=False, feed_id=None, error=str(e.detail)[:2000])
        raise
    feed_id = resp.get("feedId")
    # Registro PERSISTENTE de que estos productos ya se mandaron a Walmart --
    # así "publicar catálogo pendiente" no los vuelve a ofrecer la próxima vez
    # (mismo patrón que shein_publicaciones). "Éxito" aquí es "Walmart aceptó
    # el feed para procesar", no "ya está aprobado" -- eso se confirma aparte
    # con GET /walmart/feed/{feed_id}.
    _registrar_publicaciones(items, exito=True, feed_id=feed_id, error=None)
    return {"total_enviado": len(items), "skus_enviados": [it["variante"]["sku"] for it in items], "respuesta": resp}


def _registrar_publicaciones(items: list, exito: bool, feed_id: str, error: str):
    productos_unicos = {}
    for it in items:
        productos_unicos[it["producto"]["id"]] = it["producto"]
    for pid, producto in productos_unicos.items():
        try:
            supabase_post("walmart_publicaciones", {
                "producto_id": pid,
                "sku_interno": producto.get("sku_interno"),
                "exito": exito,
                "error": error,
                "feed_id": feed_id,
                "origen": "individual" if len(productos_unicos) == 1 else "masivo",
            })
        except Exception as e:
            print(f"[walmart] No se pudo guardar registro de publicacion (no critico): {e}")


@router.get("/feed/{feed_id}")
def feed_estado(feed_id: str):
    """Consulta el estado de un feed subido previamente."""
    return walmart_get(f"/feeds/{feed_id}", params={"includeDetails": "true"})


# ─── Sincronización de inventario ──────────────────────────────────────────
# A diferencia del feed de items (que crea publicaciones y por eso exige
# confirmar=true), esto solo actualiza la cantidad de SKUs que YA existen en
# Walmart -- mismo patrón que /tiktok/sync-stock. Un SKU del ERP que Walmart
# no conozca simplemente no tiene efecto, no genera error de feed completo.

@router.post("/inventario/sincronizar")
def sincronizar_inventario(sku_interno: str = None, solo_publicados: bool = False):
    """Manda a Walmart el stock actual del ERP para todas las variantes
    publicables, vía Feeds API (POST /v3/feeds?feedType=inventory).
    Con sku_interno limita el envío a un solo producto (útil para probar).
    Con solo_publicados manda únicamente los SKUs que ya existen en Walmart."""
    items = _variantes_publicables()
    if sku_interno:
        items = [it for it in items if it["producto"].get("sku_interno") == sku_interno]
    if solo_publicados:
        existentes = set(_gtins_walmart().keys())
        items = [it for it in items if (it["variante"].get("sku") or "").strip() in existentes]
    # sku_walmart, no sku -- Walmart conoce el artículo por el código corto
    # que se le mandó en el feed (columna D), no por el sku interno (ver nota
    # junto a _fila_variante: el sku interno excede su límite de 15 caracteres).
    registros = [
        {"sku": it["variante"]["sku"].strip(), "quantity": {"unit": "EACH", "amount": max(0, int(it["stock"] or 0))}}
        for it in items if it["variante"].get("sku")
    ]
    if not registros:
        return {"total_variantes": 0, "enviados": 0}
    body = {"InventoryHeader": {"version": "1.4"}, "Inventory": registros}
    resp = walmart_post("/feeds?feedType=inventory", body)
    return {"total_variantes": len(items), "enviados": len(registros), "respuesta": resp}


@router.get("/inventario-nodos/{sku}")
def inventario_nodos_sku(sku: str):
    """Inventario por almacén/nodo de envío (shipNode) de un SKU: cantidad
    ingresada, disponible para vender y reservada. Walmart México maneja el
    stock por nodo -- sin un nodo con stock el artículo sale 'Agotado'."""
    return walmart_get("/mx/inventories", params={"sku": sku})


@router.get("/inventario/{sku}")
def inventario_sku(sku: str):
    """Consulta el inventario actual en Walmart para un SKU puntual (útil
    para confirmar que una sincronización sí se aplicó)."""
    return walmart_get("/inventory", params={"sku": sku})


# ─── Prueba de acceso (SOLO LECTURA): que datos de Walmart puede leer esta cuenta ──────────────────────────────────────────────
@router.get("/acceso")
def walmart_acceso(_admin=Depends(require_admin)):
    """Hace una consulta de lectura a cada API de Walmart que podriamos usar (calidad de listados, devoluciones, conciliacion de pagos...)
    y dice a cuales tiene acceso esta cuenta. No escribe ni cambia nada."""
    resultados = []

    def probar(nombre, path, params=None):
        try:
            d = walmart_get(path, params)
            vista = list(d.keys())[:6] if isinstance(d, dict) else f"lista de {len(d)}"
            resultados.append({"funcion": nombre, "ok": True, "http": 200, "vista": vista})
        except HTTPException as e:
            resultados.append({"funcion": nombre, "ok": False, "http": e.status_code, "detalle": str(e.detail)[:200]})
        except Exception as e:
            resultados.append({"funcion": nombre, "ok": False, "http": 0, "detalle": str(e)[:200]})

    probar("Productos (base)", "/items", {"limit": 1})
    probar("Pedidos", "/orders", {"limit": 1, "createdStartDate": "2026-11-01T00:00:00Z"})
    probar("Devoluciones", "/returns", {"limit": 1})
    probar("Calidad de los listados (resumen)", "/insights/items/listingQuality/score")
    probar("Calidad de los listados (por producto)", "/insights/items/listingQuality/items", {"limit": 1})
    probar("Conciliacion de pagos (reportes disponibles)", "/report/reconreport/availableReconFiles", {"reportVersion": "v1"})
    probar("Cargas masivas recientes (feeds)", "/feeds", {"limit": 1})
    probar("Detalle del acceso (token)", "/token/detail")
    probar("Plantillas de envio", "/settings/shippingTemplates")
    return {"con_acceso": [r["funcion"] for r in resultados if r["ok"]], "sin_acceso": [r["funcion"] for r in resultados if not r["ok"]], "detalle": resultados}

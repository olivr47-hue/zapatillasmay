"""Temu (Open API de Temu Partner Platform, tienda local de México).

Qué hace (todo desde el panel, sección Integraciones → Temu):
  · Conexión: la app se configura en Conexiones (TEMU_APP_KEY, TEMU_APP_SECRET, TEMU_ACCESS_TOKEN); /temu/ping la prueba.
  · Productos: lista lo que hay publicado en Temu y lo relaciona con el ERP por el SKU de cada variante.
  · Existencias: cada 30 min (y a mano) manda a Temu el stock del ERP de lo ya publicado (bg.local.goods.stock.edit).
  · Ventas: cada 10 min trae los pedidos de Temu, los registra como pedidos del ERP (canal «temu»), descuenta el inventario y guarda lo que
    Temu le paga a la tienda (estimatedRevenue) para que «Tu utilidad» sea sobre lo que realmente entra, igual que TikTok y MercadoLibre.
  · Envíos: confirma la guía y la paquetería del pedido en Temu (bg.logistics.shipment.confirm).

Firma de cada llamada (documentación de Temu): MD5(app_secret + «llave+valor» de TODOS los parámetros ordenados por llave + app_secret) en mayúsculas;
los valores que no son texto se serializan en JSON compacto. Un solo endpoint (POST) por región: México usa el «global».
Límite inicial de Temu: 20 llamadas por segundo por app (aquí se va muy por debajo).
"""
import os
import json
import time
import hashlib
import threading
import urllib.request
import urllib.error
import urllib.parse
from fastapi import APIRouter, HTTPException, Depends, BackgroundTasks, Request
from security import require_admin
from database import supabase_get_all, supabase_get, supabase_post, supabase_patch, inventario_ajustar
from cache import cache_get, cache_set

router = APIRouter(prefix="/temu", tags=["Temu"])

_HOST_DEFECTO = "https://openapi-b-global.temu.com/openapi/router"
_REGION_MEXICO = 128
# Estados de la orden padre en Temu (bg.order.list.v2.get)
_EST_PARENT = {1: "Pendiente", 2: "Por enviar", 3: "Cancelado", 4: "Enviado", 5: "Recibido", 41: "Enviado parcial", 51: "Recibido parcial"}


def _cfg(clave: str, defecto: str = "") -> str:
    # Se lee en cada llamada: lo que se guarda en Conexiones se aplica en caliente (os.environ)
    return (os.getenv(clave) or defecto).strip()


def configurado() -> bool:
    return bool(_cfg("TEMU_APP_KEY") and _cfg("TEMU_APP_SECRET") and _cfg("TEMU_ACCESS_TOKEN"))


# ── Llamadas firmadas ────────────────────────────────────────────────────────────────────────────

def _firmar(app_secret: str, params: dict) -> str:
    """Firma MD5 según la documentación de Temu (mismo algoritmo que su ejemplo oficial en Python)."""
    partes = []
    for k, v in sorted(params.items()):
        if k == "sign":
            continue
        s = json.dumps(v, ensure_ascii=False, separators=(",", ":"))
        partes.append(str(k) + str(s.strip('"')))
    sin_firma = app_secret + "".join(partes) + app_secret
    return hashlib.md5(sin_firma.encode("utf-8")).hexdigest().upper()


_RITMO = threading.Lock()
_ULTIMA = [0.0]


def temu_call(tipo: str, params: dict = None, timeout: int = 40) -> dict:
    """Llama a un método de la API de Temu y regresa `result`. Lanza HTTPException(502) con el motivo si Temu responde error."""
    if not configurado():
        raise HTTPException(status_code=503, detail="Temu no está configurado: falta TEMU_APP_KEY, TEMU_APP_SECRET o TEMU_ACCESS_TOKEN (Conexiones)")
    with _RITMO:   # ritmo suave: máx. ~8 llamadas por segundo (el límite de Temu es 20)
        espera = 0.12 - (time.time() - _ULTIMA[0])
        if espera > 0:
            time.sleep(espera)
        _ULTIMA[0] = time.time()
    cuerpo = {
        "type": tipo, "app_key": _cfg("TEMU_APP_KEY"), "access_token": _cfg("TEMU_ACCESS_TOKEN"),
        "timestamp": int(time.time()), "data_type": "JSON",
    }
    cuerpo.update(params or {})
    cuerpo["sign"] = _firmar(_cfg("TEMU_APP_SECRET"), cuerpo)
    url = _cfg("TEMU_API_HOST", _HOST_DEFECTO)
    if _cfg("TEMU_SECRET_EN_URL") == "1":   # solo por si Temu lo exigiera (su ejemplo en Python lo trae); por defecto el secreto NO viaja
        url += ("&" if "?" in url else "?") + "app_secret=" + urllib.parse.quote(_cfg("TEMU_APP_SECRET"))
    req = urllib.request.Request(url, data=json.dumps(cuerpo, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            resp = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"Temu HTTP {e.code}: {e.read().decode('utf-8', 'ignore')[:300]}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"No se pudo hablar con Temu: {e}")
    exito = resp.get("success")
    if exito is None:
        exito = resp.get("errorCode") in (None, 0, 1000000)
    if not exito:
        raise HTTPException(status_code=502, detail=f"Temu {tipo}: {resp.get('errorCode')} {resp.get('errorMsg')}"[:400])
    return resp.get("result") or {}


def _dinero(x) -> float:
    """Monto de Temu: viene como {amount, currency}, como número o como texto."""
    if isinstance(x, dict):
        x = x.get("amount")
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


# ── SKU de Temu ↔ variante del ERP ──────────────────────────────────────────────────────────────

def _norm_sku(sku: str) -> str:
    from routers.mercadolibre import _norm_sku as _n
    return _n(sku)


_IDX = {"t": 0.0, "d": {}}


def _indice_variantes() -> dict:
    """SKU normalizado → variante del ERP. Acepta el SKU corto del ERP (M-TAC-0022-NEG-24) y el largo con el color completo (M-TAC-0022-NEGRO-24)."""
    if time.time() - _IDX["t"] < 300 and _IDX["d"]:
        return _IDX["d"]
    idx = {}
    for v in supabase_get_all("variantes?activa=eq.true&select=id,sku,color,talla,producto_id"):
        if not v.get("sku"):
            continue
        idx[_norm_sku(v["sku"])] = v
        partes = v["sku"].split("-")
        if len(partes) >= 3 and v.get("color"):
            idx[_norm_sku("-".join(partes[:-2]) + "-" + str(v["color"]) + "-" + partes[-1])] = v
    _IDX["t"], _IDX["d"] = time.time(), idx
    return idx


def _listar_goods(maximo_paginas: int = 40) -> list:
    """Todos los productos publicados de la tienda en Temu (paginado de 100 en 100)."""
    goods, pag = [], 1
    while pag <= maximo_paginas:
        r = temu_call("bg.local.goods.list.query", {"pageNo": pag, "pageSize": 100, "goodsStatusFilterType": 1})
        lote = r.get("goodsList") or []
        goods.extend(lote)
        if len(lote) < 100:
            break
        pag += 1
    return goods


def _estado_texto(g: dict) -> str:
    return {1: "Activo", 2: "Pausado", 3: "Pausado"}.get(g.get("status4VO"), "En revisión" if g.get("status4VO") in (4, 5) else "Activo")


def _log(clave: str, datos: dict):
    datos["ts"] = time.time()
    cache_set(f"temu_{clave}", datos, ttl=86400)


# ── Pruebas y consultas ─────────────────────────────────────────────────────────────────────────

@router.get("/ping")
def temu_ping():
    """Prueba la conexión: pide a Temu los datos del token (tienda, permisos y vencimiento)."""
    if not configurado():
        return {"ok": False, "motivo": "Falta TEMU_APP_KEY, TEMU_APP_SECRET o TEMU_ACCESS_TOKEN (Conexiones)"}
    try:
        r = temu_call("bg.open.accesstoken.info.get")
        return {"ok": True, "tienda_id": r.get("mallId"), "vence": r.get("expiredTime"), "permisos": len(r.get("apiScopeList") or []),
                "eventos": r.get("appSubscribeEventCodeList")}
    except HTTPException as e:
        return {"ok": False, "motivo": e.detail}


_CONSULTAS_OK = ("bg.local.goods.list.query", "bg.local.goods.sku.list.query", "bg.local.goods.cats.get", "bg.order.list.v2.get", "bg.order.detail.v2.get",
                 "bg.order.amount.query", "bg.order.shippinginfo.v2.get", "bg.logistics.companies.get", "bg.logistics.shippingservices.get",
                 "bg.logistics.warehouse.list.get", "bg.open.accesstoken.info.get", "bg.local.goods.sku.list.price.query", "bg.freight.template.list.query")


@router.post("/consulta")
def temu_consulta(datos: dict, _admin=Depends(require_admin)):
    """SOLO LECTURA (administrador): hace una consulta cruda a Temu para revisar cómo responde. Body: {"tipo": "bg...", "params": {...}}."""
    tipo = str(datos.get("tipo") or "")
    if tipo not in _CONSULTAS_OK:
        raise HTTPException(status_code=400, detail="Consulta no permitida (solo lectura): " + ", ".join(_CONSULTAS_OK))
    return temu_call(tipo, datos.get("params") or {})


@router.get("/resumen")
def temu_resumen():
    ped30 = supabase_get("pedidos?canal=eq.temu&status=neq.cancelado&created_at=gte." + _hace_dias(30) + "&select=id,total,created_at") or []
    hoy = _hace_dias(0)
    ventas_hoy = sum(1 for p in ped30 if str(p.get("created_at") or "") >= hoy)
    out = {"conectado": False, "tienda": "Zapatillas May", "region": "México", "productos": {"total": 0, "activos": 0, "revision": 0, "pausados": 0},
           "pedidos_30d": {"n": len(ped30), "total": round(sum(float(p.get("total") or 0) for p in ped30))}, "ventas_hoy": ventas_hoy,
           "sync": {"stock": cache_get("temu_sync_stock"), "ventas": cache_get("temu_sync_ventas")},
           "auto": {"ventas": _cfg("TEMU_VENTAS_AUTO") == "1", "stock": _cfg("TEMU_STOCK_AUTO") == "1"},
           "claves": {"app_key": bool(_cfg("TEMU_APP_KEY")), "app_secret": bool(_cfg("TEMU_APP_SECRET")), "access_token": bool(_cfg("TEMU_ACCESS_TOKEN"))}}
    if not configurado():
        out["motivo"] = "Falta conectar la app: pega TEMU_APP_KEY, TEMU_APP_SECRET y TEMU_ACCESS_TOKEN en Conexiones."
        return out
    try:
        info = temu_call("bg.open.accesstoken.info.get")
        out["conectado"] = True
        out["token_vence"] = info.get("expiredTime")
        goods = cache_get("temu_goods") or None
        if goods is None:
            goods = _listar_goods(10)
            cache_set("temu_goods", goods, ttl=300)
        act = sum(1 for g in goods if g.get("status4VO") == 1)
        out["productos"] = {"total": len(goods), "activos": act, "revision": sum(1 for g in goods if g.get("status4VO") in (4, 5)), "pausados": len(goods) - act}
    except HTTPException as e:
        out["error"] = e.detail
    return out


def _hace_dias(n: int) -> str:
    import datetime as _dt
    d = _dt.datetime.utcnow() - _dt.timedelta(days=n)
    return d.strftime("%Y-%m-%dT00:00:00Z") if n == 0 else d.strftime("%Y-%m-%dT%H:%M:%SZ")


@router.get("/productos")
def temu_productos():
    """Productos de Temu con su relación con el ERP (cuántos SKU coinciden y cuántos pares hay en el ERP)."""
    if not configurado():
        return {"productos": [], "motivo": "Falta conectar la app en Conexiones"}
    goods = _listar_goods(40)
    cache_set("temu_goods", goods, ttl=300)
    from routers.mercadolibre import _stock_erp
    stock_erp = _stock_erp()
    filas = []
    for g in goods:
        skus = g.get("skuInfoList") or []
        con_erp = [s for s in skus if _norm_sku(s.get("skuSn") or "") in stock_erp]
        filas.append({
            "id": g.get("goodsId"), "titulo": g.get("goodsName") or "", "sku": g.get("outGoodsSn") or "", "estado": _estado_texto(g),
            "precio": _dinero(g.get("price") or g.get("retailPrice")), "skus": len(skus), "skus_en_erp": len(con_erp),
            "stock": sum(int(s.get("stock") or 0) for s in skus), "stock_erp": sum(int(stock_erp.get(_norm_sku(s.get("skuSn") or ""), 0)) for s in con_erp),
            "vistas": 0, "imagen": g.get("thumbUrl") or "",
        })
    return {"productos": filas}


@router.get("/pedidos")
def temu_pedidos(dias: int = 30):
    filas = supabase_get(f"pedidos?canal=eq.temu&created_at=gte.{_hace_dias(dias)}&order=created_at.desc&limit=200"
                         "&select=id,temu_order_id,status,total,canal_neto,created_at,paqueteria,numero_guia,nombre_cliente,pedido_items(nombre,color,talla,cantidad)") or []
    est = {"pagado": "Por enviar", "confirmado": "Por enviar", "enviado": "Enviado", "entregado": "Entregado", "cancelado": "Cancelado"}
    out = []
    for p in filas:
        it = (p.get("pedido_items") or [{}])
        art = f"{it[0].get('nombre') or ''} · {it[0].get('color') or ''} T{it[0].get('talla') or ''}" + (f" (+{len(it) - 1} más)" if len(it) > 1 else "")
        out.append({"id": p.get("temu_order_id") or p["id"][:8], "pedido_id": p["id"], "estado": est.get(p.get("status"), p.get("status")), "articulo": art,
                    "total": float(p.get("total") or 0), "neto": float(p["canal_neto"]) if p.get("canal_neto") is not None else None,
                    "paqueteria": p.get("paqueteria") or "", "guia": p.get("numero_guia") or "", "creado": p.get("created_at"), "cliente": p.get("nombre_cliente") or ""})
    return {"pedidos": out}


# ── Existencias: ERP → Temu ─────────────────────────────────────────────────────────────────────

_LOCK_STOCK = threading.Lock()
_LOCK_VENTAS = threading.Lock()


def _hacer_sync_stock_temu(simular: bool = False) -> dict:
    if not configurado():
        return {"omitida": "Temu no está configurado"}
    if not _LOCK_STOCK.acquire(blocking=False):
        return {"omitida": "ya hay una sincronización en curso"}
    try:
        from routers.mercadolibre import _stock_erp
        goods = _listar_goods(40)
        stock_erp = _stock_erp()
        cambios, iguales, sin_match, errores, aplicados = [], 0, [], [], 0
        for g in goods:
            lista = []
            for s in g.get("skuInfoList") or []:
                sku = _norm_sku(s.get("skuSn") or "")
                if not sku or sku not in stock_erp:
                    sin_match.append({"goods": g.get("goodsId"), "sku": s.get("skuSn")})
                    continue
                nuevo, actual = int(stock_erp[sku]), int(s.get("stock") or 0)
                if nuevo == actual:
                    iguales += 1
                    continue
                lista.append({"skuId": s["skuId"], "stockTarget": nuevo})
                cambios.append({"goods": g.get("goodsId"), "sku": s.get("skuSn"), "antes": actual, "despues": nuevo})
            if lista and not simular:
                try:
                    temu_call("bg.local.goods.stock.edit", {"goodsId": g["goodsId"], "skuStockTargetList": lista})
                    aplicados += len(lista)
                except HTTPException as e:
                    errores.append({"goods": g.get("goodsId"), "error": str(e.detail)[:160]})
        res = {"productos": len(goods), "cambios": len(cambios), "aplicados": aplicados, "sin_cambio": iguales, "sin_match": len(sin_match),
               "errores": errores[:10], "detalle": cambios[:100], "detalle_sin_match": sin_match[:30], "simulacion": simular}
        if not simular:
            _log("sync_stock", {k: res[k] for k in ("productos", "cambios", "aplicados", "sin_cambio", "sin_match")} | {"errores": len(errores)})
        return res
    except HTTPException as e:
        _log("sync_stock", {"error": str(e.detail)[:200]})
        return {"errores": [str(e.detail)]}
    finally:
        _LOCK_STOCK.release()


@router.post("/sync-stock")
def temu_sync_stock(simular: bool = False, _admin=Depends(require_admin)):
    """Manda a Temu el stock del ERP. Con simular=true solo muestra qué cambiaría."""
    return _hacer_sync_stock_temu(simular)


# ── Ventas: Temu → ERP ──────────────────────────────────────────────────────────────────────────

def _descontar(variante_id: str, cantidad: int) -> bool:
    filas = supabase_get_all(f"inventario?variante_id=eq.{variante_id}&select=sucursal_id,cantidad&order=cantidad.desc")
    if not filas:
        return False
    inventario_ajustar(variante_id, filas[0]["sucursal_id"], -cantidad)
    supabase_post("movimientos_inventario", {"variante_id": variante_id, "sucursal_id": filas[0]["sucursal_id"], "tipo": "salida", "cantidad": -cantidad, "motivo": "Venta Temu"})
    return True


def _skus_de(sku_ids: list) -> dict:
    """skuId de Temu → SKU del vendedor (skuSn)."""
    out = {}
    for i in range(0, len(sku_ids), 50):
        r = temu_call("bg.local.goods.sku.list.query", {"pageNo": 1, "pageSize": 100, "skuIdList": sku_ids[i:i + 50]})
        for s in r.get("skuList") or []:
            out[int(s.get("skuId"))] = s.get("skuSn") or ""
    return out


def _crear_pedido_temu(parent: dict, ordenes: list, resultado: dict):
    psn = str(parent.get("parentOrderSn"))
    idx = _indice_variantes()
    sku_por_id = _skus_de(sorted({int(o["skuId"]) for o in ordenes if o.get("skuId")}))
    monto = {}
    try:
        monto = temu_call("bg.order.amount.query", {"parentOrderSn": psn})
    except HTTPException as e:
        resultado["errores"].append({"orden": psn, "error": f"montos: {str(e.detail)[:120]}"})
    pm = (monto.get("parentOrderMap") or {})
    por_orden = {str(o.get("orderSn")): o for o in (monto.get("orderList") or [])}
    items, faltante = [], False
    for o in ordenes:
        sku = sku_por_id.get(int(o.get("skuId") or 0), "")
        v = idx.get(_norm_sku(sku)) if sku else None
        cant = int(o.get("quantity") or 0)
        if cant <= 0 or o.get("orderStatus") == 3:
            continue
        if not v:
            resultado["sin_match"].append({"orden": psn, "sku": sku or o.get("skuId")})
            faltante = True
            continue
        mo = por_orden.get(str(o.get("orderSn"))) or {}
        unit = _dinero(mo.get("unitRetailPriceVatIncl")) or (_dinero(mo.get("retailPriceTotalTaxIncl")) / cant if cant else 0)
        items.append({"variante_id": v["id"], "cantidad": cant, "precio_unitario": round(unit, 2), "nombre": o.get("goodsName") or "", "color": v.get("color") or "",
                      "talla": v.get("talla") or "", "sku": sku})
    if not items:
        return
    total = round(sum(i["precio_unitario"] * i["cantidad"] for i in items), 2)
    neto = _dinero(pm.get("estimatedRevenue")) or None
    # Datos del envío (nombre, teléfono, dirección)
    envio = {}
    try:
        envio = temu_call("bg.order.shippinginfo.v2.get", {"parentOrderSn": psn})
    except HTTPException as e:
        resultado["errores"].append({"orden": psn, "error": f"envío: {str(e.detail)[:120]}"})
    datos = {"temu_order_id": psn, "canal": "temu", "status": "pagado", "tipo": "online", "total": total, "subtotal": total, "forma_pago": "temu",
             "nombre_cliente": (envio.get("receiptName") or "Comprador Temu")[:120],
             "notas": f"Pedido generado automáticamente desde Temu (orden {psn})" + (" — faltó match de algún SKU" if faltante else "")}
    if envio.get("mobile"):
        datos["telefono_cliente"] = str(envio["mobile"])
    if envio.get("mail"):
        datos["email_cliente"] = str(envio["mail"])
    direccion = envio.get("addressLineAll") or " ".join(str(envio.get(k) or "") for k in ("addressLine1", "regionName3", "regionName2", "regionName1")).strip()
    if direccion:
        datos["direccion_envio"] = direccion[:400]
    if neto is not None:
        datos["canal_neto"] = round(neto, 2)
    t = parent.get("parentOrderTime")
    if t:
        import datetime as _dt
        datos["created_at"] = _dt.datetime.utcfromtimestamp(int(t) / (1000 if int(t) > 1e11 else 1)).isoformat()
    try:
        ped = supabase_post("pedidos", datos)
    except Exception as e:
        if "PGRST204" in str(e) or "schema cache" in str(e):   # el esquema de la API aún no ve las columnas nuevas: se guarda lo básico y se completa después
            basicos = {k: v for k, v in datos.items() if k not in ("temu_order_id", "canal_neto", "telefono_cliente", "email_cliente", "direccion_envio")}
            ped = supabase_post("pedidos", basicos)
            if ped:
                try:
                    supabase_patch(f"pedidos?id=eq.{ped[0]['id']}", {"temu_order_id": psn})
                except Exception:
                    pass
        else:
            raise
    pid = ped[0]["id"] if ped else None
    if pid:
        for it in items:
            supabase_post("pedido_items", {"pedido_id": pid, "variante_id": it["variante_id"], "cantidad": it["cantidad"], "precio_unitario": it["precio_unitario"],
                                           "nombre": it["nombre"], "color": it["color"], "talla": it["talla"]})
        try:
            from routers.push import avisar_venta_canal
            avisar_venta_canal("temu", items, total, datos.get("created_at"))
        except Exception:
            pass
    for it in items:
        try:
            _descontar(it["variante_id"], it["cantidad"])
        except Exception as e:
            resultado["errores"].append({"orden": psn, "error": f"pedido creado pero falló el descuento de inventario ({it.get('sku')}): {e}"})
    resultado["procesadas"] += 1


def _actualizar_estado(pedido: dict, parent: dict, resultado: dict):
    est = parent.get("parentOrderStatus")
    estado = pedido.get("status")
    from routers.mercadolibre import _cancelar_pedido_ml, _hist_ml
    psn = str(parent.get("parentOrderSn"))
    if est == 3 and estado in ("pagado", "confirmado"):
        _cancelar_pedido_ml(pedido, psn, origen="Temu")
        resultado["cancelados"] += 1
    elif est == 5 and estado in ("pagado", "confirmado", "enviado"):
        supabase_patch(f"pedidos?id=eq.{pedido['id']}", {"status": "entregado"})
        _hist_ml(pedido["id"], "entregado", "Temu confirmó la recepción del comprador")
        resultado["entregados"] += 1
    elif est == 4 and estado in ("pagado", "confirmado"):
        import datetime as _dt
        supabase_patch(f"pedidos?id=eq.{pedido['id']}", {"status": "enviado", "enviado_at": _dt.datetime.now(_dt.timezone.utc).isoformat()})
        _hist_ml(pedido["id"], "enviado", "Temu reporta la orden como enviada")
        resultado["enviados"] += 1


def _hacer_sync_ventas_temu(dias: int = 4) -> dict:
    resultado = {"revisadas": 0, "procesadas": 0, "sin_match": [], "errores": [], "enviados": 0, "entregados": 0, "cancelados": 0}
    if not configurado():
        resultado["omitida"] = "Temu no está configurado"
        return resultado
    if not _LOCK_VENTAS.acquire(blocking=False):
        resultado["omitida"] = "ya hay una sincronización en curso"
        return resultado
    try:
        ahora = int(time.time())
        pag, total = 1, None
        while True:
            r = temu_call("bg.order.list.v2.get", {"pageNumber": pag, "pageSize": 100, "updateAtStart": ahora - dias * 86400, "updateAtEnd": ahora + 60,
                                                      "sortby": "updateTime", "parentOrderStatus": 0})
            lote = r.get("pageItems") or []
            total = r.get("totalItemNum", total)
            for it in lote:
                resultado["revisadas"] += 1
                parent = it.get("parentOrderMap") or {}
                psn = str(parent.get("parentOrderSn") or "")
                if not psn:
                    continue
                try:
                    ex = supabase_get(f"pedidos?temu_order_id=eq.{urllib.parse.quote(psn)}&select=id,status&limit=1") or []
                    if ex:
                        _actualizar_estado(ex[0], parent, resultado)
                    elif parent.get("parentOrderStatus") not in (1, 3):   # pendiente de pago o ya cancelada: no se registra
                        _crear_pedido_temu(parent, it.get("orderList") or [], resultado)
                except HTTPException as e:
                    resultado["errores"].append({"orden": psn, "error": str(e.detail)[:160]})
                except Exception as e:
                    resultado["errores"].append({"orden": psn, "error": str(e)[:160]})
            if len(lote) < 100 or (total is not None and pag * 100 >= int(total)):
                break
            pag += 1
        _log("sync_ventas", {k: (len(v) if isinstance(v, list) else v) for k, v in resultado.items()})
    except HTTPException as e:
        resultado["errores"].append({"error_general": str(e.detail)})
        _log("sync_ventas", {"error": str(e.detail)[:200]})
    finally:
        _LOCK_VENTAS.release()
    return resultado


@router.post("/sync-ventas")
def temu_sync_ventas(dias: int = 4, _admin=Depends(require_admin)):
    return _hacer_sync_ventas_temu(max(1, min(int(dias), 30)))


@router.post("/webhook")
async def temu_webhook(request: Request, background_tasks: BackgroundTasks):
    """Aviso de Temu (cambio de estado de pedido, cancelaciones, etc.). No se confía en el contenido: solo sirve de señal para
    sincronizar los pedidos ahora mismo con la API (que sí está autenticada)."""
    background_tasks.add_task(_hacer_sync_ventas_temu, 2)
    return {"errorCode": 1000000, "success": True, "errorMsg": ""}


# ── Envío: guía de paquetería a Temu ────────────────────────────────────────────────────────────

@router.get("/paqueterias")
def temu_paqueterias(_admin=Depends(require_admin)):
    """Paqueterías que acepta Temu para confirmar un envío (carrierId)."""
    r = temu_call("bg.logistics.companies.get", {})
    lista = r.get("carriers") or r.get("companies") or r.get("logisticsCompanyList") or r.get("list") or (r if isinstance(r, list) else [])
    return {"paqueterias": lista, "crudo": None if lista else r}


@router.post("/pedidos/{pedido_id}/enviar")
def temu_enviar(pedido_id: str, datos: dict, _admin=Depends(require_admin)):
    """Confirma en Temu el envío de un pedido: body {"guia": "...", "carrier_id": "...", "paqueteria": "Estafeta"}. Marca el pedido como enviado."""
    guia = str(datos.get("guia") or "").strip()
    carrier = str(datos.get("carrier_id") or "").strip()
    if not guia or not carrier:
        raise HTTPException(status_code=400, detail="Falta la guía o la paquetería (carrier_id)")
    ped = (supabase_get(f"pedidos?id=eq.{pedido_id}&canal=eq.temu&select=id,temu_order_id,status") or [None])[0]
    if not ped or not ped.get("temu_order_id"):
        raise HTTPException(status_code=404, detail="Pedido de Temu no encontrado")
    psn = ped["temu_order_id"]
    lista = temu_call("bg.order.list.v2.get", {"pageNumber": 1, "pageSize": 10, "parentOrderSnList": [psn]})
    ordenes = (((lista.get("pageItems") or [{}])[0]).get("orderList")) or []
    if not ordenes:
        raise HTTPException(status_code=404, detail="Temu no devolvió las órdenes de ese pedido")
    envio = [{"trackingNumber": guia, "carrierId": carrier,
              "orderSendInfoList": [{"goodsId": o["goodsId"], "orderSn": o["orderSn"], "parentOrderSn": psn, "quantity": int(o.get("quantity") or 1), "skuId": o["skuId"]}
                                    for o in ordenes if o.get("orderStatus") != 3]}]
    temu_call("bg.logistics.shipment.confirm", {"sendRequestList": envio, "sendType": 0})
    import datetime as _dt
    cambios = {"status": "enviado", "numero_guia": guia, "enviado_at": _dt.datetime.now(_dt.timezone.utc).isoformat()}
    if datos.get("paqueteria"):
        cambios["paqueteria"] = str(datos["paqueteria"])[:60]
    supabase_patch(f"pedidos?id=eq.{pedido_id}", cambios)
    return {"ok": True}

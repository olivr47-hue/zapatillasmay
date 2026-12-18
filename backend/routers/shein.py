# -*- coding: utf-8 -*-
"""
Router SHEIN Open Platform (Seller / SPI, modelo semi-administrado) — ERP Zapatillas May.

El vendedor solo gestiona producto/stock/precio; SHEIN asigna la paquetería y
genera la guía (modelo semi-managed). Por eso este router usa:
  - POST /open-api/gsp/goods/change-inventory   (inventario semi-managed)
  y NO /open-api/goods/stock-update (esa es solo para fully-managed/self-owned).

Autenticación: OAuth-like propio de SHEIN.
  1. Redirigir a https://openapi-sem.sheincorp.com/#/empower?appid=...&redirectUrl=...&state=...
  2. SHEIN redirige de vuelta con tempToken (valido 10 min) + state.
  3. POST /open-api/auth/get-by-token {"tempToken":...} -> {"code":0,"info":{"secretKey":"<cifrado>", "openKeyId":...}}
  4. secretKey viene cifrado con AES-128-CBC (IV fijo "space-station-de", clave = primeros
     16 bytes del appSecret) -> se descifra con shein_crypto.shein_decrypt (Python puro,
     sin cryptography/pycryptodome — ver shein_crypto.py, mismo motivo que google_sa.py:
     esas librerías no se instalan de forma confiable en Railway para este proyecto).

Firma de cada request (headers x-lt-*):
  signStr = f"{openKeyId}&{timestampMs}&{path}"
  signKey = f"{secretKey}{random5}"
  firma   = random5 + base64(hexdigest(HMAC-SHA256(key=signKey, msg=signStr)))
Verificado contra 3 SDKs independientes (PHP oficial, Java oficial, Python comunitario).
"""

import threading
import os, json, time, random, string, hmac, hashlib, base64, secrets, re
import urllib.request, urllib.error, urllib.parse
from fastapi import APIRouter, HTTPException, BackgroundTasks, Request, Depends
from security import require_admin, require_staff, limpiar_texto as limpiar_texto_shein
from fastapi.responses import HTMLResponse, JSONResponse
from database import supabase_get, supabase_get_all, supabase_post, supabase_patch, inventario_ajustar
from cache import cache_get, cache_set
from shein_crypto import shein_decrypt

router = APIRouter(prefix="/shein", tags=["SHEIN"])

# ─── Configuración ──────────────────────────────────────────────────────────
SHEIN_APP_ID     = os.getenv("SHEIN_APP_ID", "")
SHEIN_APP_SECRET = os.getenv("SHEIN_APP_SECRET", "")

# Semi-managed / self-operation -> dominio .com (NO .cn, ese es fully-managed/self-owned)
SHEIN_API_BASE  = "https://openapi.sheincorp.com"
SHEIN_AUTH_BASE = "https://openapi-sem.sheincorp.com"

RAILWAY_URL  = "https://zapatillasmay-production.up.railway.app"
REDIRECT_URI = f"{RAILWAY_URL}/shein/callback"

_pkce_store: dict = {}  # state -> True (solo para validar que el callback corresponde a un /auth nuestro)

# ─── Proxy de IP fija (Railway cambia de IP constantemente, SHEIN exige IP
# fija en whitelist) -- VM propia (Google Cloud Free Tier) corriendo tinyproxy
# con IP externa estatica reservada. Si SHEIN_PROXY_URL no esta configurada,
# las llamadas salen directo (sin proxy) para no romper nada en dev/local.
SHEIN_PROXY_URL = os.getenv("SHEIN_PROXY_URL", "")


def _shein_opener() -> urllib.request.OpenerDirector:
    if SHEIN_PROXY_URL:
        return urllib.request.build_opener(urllib.request.ProxyHandler({
            "http": SHEIN_PROXY_URL, "https": SHEIN_PROXY_URL,
        }))
    return urllib.request.build_opener()


# ─── Almacén del openKeyId/secretKey (tabla configuracion, igual que TikTok) ──

_creds_cache = {"v": None, "t": 0.0}


def _load_creds() -> dict | None:
    # Se firma CADA llamada a SHEIN y antes cada firma hacía 2 consultas a la base (openKeyId y secretKey por
    # separado); en un escaneo de cientos de llamadas eran cientos de consultas. Caché corta de 60 s.
    if _creds_cache["v"] is not None and time.time() - _creds_cache["t"] < 60:
        return _creds_cache["v"]
    try:
        rows = supabase_get("configuracion?clave=eq.shein_token&select=valor")
        if rows and rows[0].get("valor"):
            _creds_cache["v"] = json.loads(rows[0]["valor"])
            _creds_cache["t"] = time.time()
            return _creds_cache["v"]
    except Exception as e:
        print(f"[SHEIN] no se pudieron leer las credenciales: {e}")
    return None


def _save_creds(data: dict):
    _creds_cache["v"] = None
    valor = json.dumps(data)
    try:
        existing = supabase_get("configuracion?clave=eq.shein_token")
        if existing:
            supabase_patch("configuracion?clave=eq.shein_token", {"valor": valor})
        else:
            supabase_post("configuracion", {"clave": "shein_token", "valor": valor})
    except Exception as e:
        print(f"[SHEIN] Error guardando credenciales en Supabase: {e}")


def _open_key_id() -> str:
    creds = _load_creds()
    return (creds or {}).get("openKeyId", "")


def _secret_key() -> str:
    creds = _load_creds()
    return (creds or {}).get("secretKey", "")


# ─── Firma de requests ──────────────────────────────────────────────────────

def _random5() -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(random.choices(alphabet, k=5))


def _firmar(path: str, open_key_id: str, secret_key: str) -> tuple:
    """Devuelve (timestamp_ms_str, firma)."""
    ts = str(int(time.time() * 1000))
    sign_str = f"{open_key_id}&{ts}&{path}"
    r5 = _random5()
    sign_key = f"{secret_key}{r5}"
    hex_digest = hmac.new(sign_key.encode("utf-8"), sign_str.encode("utf-8"), hashlib.sha256).hexdigest()
    firma = r5 + base64.b64encode(hex_digest.encode("utf-8")).decode("utf-8")
    return ts, firma


def _headers(path: str, usar_appid: bool = False) -> dict:
    """
    usar_appid=True: modo APPID (solo para /auth/get-by-token, firmado con appid+appSecret).
    usar_appid=False: modo OPEN_KEY_ID (todas las demas llamadas, firmado con openKeyId+secretKey).
    """
    if usar_appid:
        ts, firma = _firmar(path, SHEIN_APP_ID, SHEIN_APP_SECRET)
        return {
            "x-lt-appid":     SHEIN_APP_ID,
            "x-lt-openKeyId": SHEIN_APP_ID,
            "x-lt-timestamp": ts,
            "x-lt-signature": firma,
            "Content-Type":   "application/json;charset=UTF-8",
            "language":       "es",
        }
    open_key_id = _open_key_id()
    secret_key  = _secret_key()
    ts, firma = _firmar(path, open_key_id, secret_key)
    return {
        "x-lt-appid":     SHEIN_APP_ID,
        "x-lt-openKeyId": open_key_id,
        "x-lt-timestamp": ts,
        "x-lt-signature": firma,
        "Content-Type":   "application/json;charset=UTF-8",
        # Requerido por algunos endpoints de goods (category-tree, brand-list);
        # el resto lo ignora sin problema.
        "language":       "es",
    }


def _shein_request(method: str, path: str, body: dict = None, usar_appid: bool = False) -> dict:
    url = f"{SHEIN_API_BASE}{path}"
    data = json.dumps(body or {}).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=_headers(path, usar_appid), method=method)
    try:
        with _shein_opener().open(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            err = json.loads(raw)
        except Exception:
            err = {"raw": raw.decode(errors="replace")}
        raise HTTPException(status_code=e.code, detail=err)


def shein_get(path: str, params: dict = None) -> dict:
    qs = f"?{urllib.parse.urlencode(params)}" if params else ""
    full_path = f"{path}{qs}"
    url = f"{SHEIN_API_BASE}{full_path}"
    # La firma debe calcularse sobre el path completo, incluyendo el query
    # string, si lo hay -- de lo contrario SHEIN responde "openapi00007"
    # (verificacion de firma fallida) en cualquier GET con parametros.
    req = urllib.request.Request(url, headers=_headers(full_path), method="GET")
    try:
        with _shein_opener().open(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            err = json.loads(raw)
        except Exception:
            err = {"raw": raw.decode(errors="replace")}
        raise HTTPException(status_code=e.code, detail=err)


def shein_post(path: str, body: dict) -> dict:
    return _shein_request("POST", path, body)


# ─── Autorización (flujo tipo OAuth propio de SHEIN) ───────────────────────

@router.get("/auth", response_class=HTMLResponse)
def auth_inicio():
    """
    Paso 1: genera la URL de autorizacion de SHEIN y muestra el boton.
    Abrir en el navegador: https://zapatillasmay-production.up.railway.app/shein/auth
    """
    if not SHEIN_APP_ID:
        return HTMLResponse("<h2>Falta SHEIN_APP_ID en Railway Variables</h2>", status_code=500)

    state = secrets.token_hex(16)
    _pkce_store[state] = True

    redirect_b64 = base64.b64encode(REDIRECT_URI.encode()).decode()
    params = urllib.parse.urlencode({
        "appid":       SHEIN_APP_ID,
        "redirectUrl": redirect_b64,
        "state":       state,
    })
    url = f"{SHEIN_AUTH_BASE}/#/empower?{params}"

    return HTMLResponse(f"""
    <!DOCTYPE html><html><head><meta charset="utf-8">
    <style>body{{font-family:sans-serif;display:flex;align-items:center;justify-content:center;
    height:100vh;margin:0;background:#f5f5f5}}
    .box{{background:white;padding:40px;border-radius:12px;text-align:center;max-width:400px;
    box-shadow:0 4px 20px rgba(0,0,0,.1)}}
    a{{display:inline-block;margin-top:20px;padding:14px 32px;background:#f43f5e;
    color:white;border-radius:8px;text-decoration:none;font-weight:700;font-size:1rem}}</style>
    </head><body><div class="box">
    <h2>Conectar SHEIN</h2>
    <p>Haz clic para autorizar el acceso a tu tienda <strong>ZAPATILLAS MAY</strong></p>
    <a href="{url}">Autorizar con SHEIN</a>
    </div></body></html>
    """)


@router.get("/callback")
def auth_callback(tempToken: str = "", state: str = "", error: str = ""):
    """
    Paso 2: SHEIN redirige aqui con tempToken (valido 10 min). Lo intercambiamos
    por openKeyId + secretKey (cifrada, se descifra con AES-128-CBC puro-Python).
    """
    if error:
        return HTMLResponse(f"<h2>Error SHEIN: {error}</h2>", status_code=400)
    if not tempToken:
        return HTMLResponse("<h2>No se recibio tempToken</h2>", status_code=400)
    if state and state not in _pkce_store:
        return HTMLResponse("<h2>State invalido o expirado. Vuelve a /shein/auth</h2>", status_code=400)
    _pkce_store.pop(state, None)

    try:
        resp = _shein_request("POST", "/open-api/auth/get-by-token", {"tempToken": tempToken}, usar_appid=True)
    except HTTPException as e:
        return HTMLResponse(f"<h2>Error SHEIN: {e.detail}</h2>", status_code=400)

    if resp.get("code") not in (0, "0"):
        return HTMLResponse(f"<h2>Error SHEIN: {resp}</h2>", status_code=400)

    info = resp.get("info", {}) or {}
    secret_key_cifrada = info.get("secretKey", "")
    open_key_id = info.get("openKeyId") or info.get("open_key_id") or SHEIN_APP_ID

    try:
        secret_key = shein_decrypt(secret_key_cifrada, SHEIN_APP_SECRET) if secret_key_cifrada else ""
    except Exception as e:
        return HTMLResponse(f"<h2>Error descifrando secretKey: {e}</h2>", status_code=500)

    _save_creds({"openKeyId": open_key_id, "secretKey": secret_key, "info_raw": info})

    return HTMLResponse(f"""
    <!DOCTYPE html><html><head><meta charset="utf-8">
    <style>body{{font-family:sans-serif;display:flex;align-items:center;justify-content:center;
    height:100vh;margin:0;background:#f5f5f5}}
    .box{{background:white;padding:40px;border-radius:12px;text-align:center;max-width:520px;
    box-shadow:0 4px 20px rgba(0,0,0,.1)}}
    .ok{{color:#22c55e;font-size:2rem}}</style>
    </head><body><div class="box">
    <p class="ok">&#10003;</p>
    <h2>Tienda conectada!</h2>
    <p>openKeyId: <code>{open_key_id}</code></p>
    <p style="margin-top:24px"><a href="{RAILWAY_URL}/shein/ping"
    style="padding:10px 24px;background:#333;color:white;border-radius:8px;text-decoration:none;font-weight:600">
    Verificar conexion</a></p>
    </div></body></html>
    """)


@router.get("/ping")
def ping():
    """Verifica que las credenciales guardadas funcionen."""
    if not _secret_key():
        return {"ok": False, "error": "No hay credenciales guardadas. Ve a /shein/auth"}
    try:
        resp = shein_get("/open-api/msc/warehouse/list")
        return {"ok": resp.get("code") in (0, "0"), "respuesta": resp}
    except HTTPException as e:
        return {"ok": False, "error": e.detail}
    except Exception as e:
        # Sin esto, un fallo de red (proxy caído, tiempo agotado, DNS) tronaba con «Internal Server Error» y el panel solo mostraba
        # un error de JSON sin decir qué pasó.
        motivo = getattr(e, "reason", None) or e
        via = "por el proxy de IP fija (SHEIN_PROXY_URL)" if SHEIN_PROXY_URL else "directo (SHEIN_PROXY_URL no está configurada en Railway)"
        print(f"[SHEIN] ping: {type(e).__name__}: {motivo}")
        return {"ok": False, "error": f"No se pudo comunicar con SHEIN {via}: {type(e).__name__} - {motivo}"}


# ─── Ventas SHEIN → descontar inventario en el ERP ────────────────────────────
# Confirmado contra la documentación real (no adivinado): POST /open-api/order/order-list
# (descubre pedidos por rango de fecha, máx 48h, máx 10,000 resultados) +
# POST /open-api/order/order-detail (detalle completo, hasta 30 pedidos por
# llamada). "Order" = pedido real del comprador (distinto de "Purchase Order",
# que es SHEIN comprándonos a nosotros para reabasto -- no aplica aquí).
# Mismo patrón de dedup/descuento que _hacer_sync_ventas de mercadolibre.py.

def _descontar_inventario_variante_shein(variante_id: str, cantidad: int):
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
        "tipo": "salida", "cantidad": -cantidad, "motivo": "Venta SHEIN",
    })
    return True


def _buscar_variante_por_seller_sku_shein(seller_sku: str, variantes=None):
    """`variantes` permite reusar una lista ya cargada (antes se bajaban TODAS las variantes por cada artículo)."""
    sku_norm = _norm_sku(seller_sku)
    if variantes is None:
        variantes = supabase_get_all("variantes?select=id,sku,color,talla,producto_id")
    for v in variantes:
        if v.get("sku") and _norm_sku(v["sku"]) == sku_norm:
            return v
    return None


def _seller_sku_desde_sku_code_shein(sku_code: str) -> str:
    """Fallback para cuando el pedido no trae sellerSku (confirmado con una venta
    real: SHEIN a veces regresa "sellerSku": "" en orderGoodsInfoList) -- usa el
    mismo mapeo skuCode->supplierSku que ya arma _skus_shein_cached() para el
    catálogo publicado. IMPORTANTE: lee solo la caché ya tibia -- nunca dispara
    el escaneo en frío (_skus_shein() tarda varios minutos y colgaría el sync
    de ventas, que debe correr rápido y seguido). Si la caché no está lista,
    se dispara el calentamiento en background y este pedido queda pendiente
    para la siguiente corrida."""
    if not sku_code:
        return ""
    publicados = _skus_cache_get()
    if publicados is None:
        if not cache_get("shein_skus_escaneando"):
            cache_set("shein_skus_escaneando", True, ttl=600)
            import threading
            threading.Thread(target=_hacer_escaneo_skus_shein, daemon=True).start()
        return ""
    for item in publicados:
        if item.get("skuCode") == sku_code:
            return item.get("supplierSku") or ""
    return ""


# ─── Revisión de SHEIN: rechazados y negociaciones de precio (sección «Revisión» del panel) ─────────────────────
# SHEIN solo deja ver por API lo aprobado en la lista normal; el estado de revisión (aprobado / en revisión / rechazado + motivo) sale de
# query-document-state y las negociaciones de precio de query-discuss-list. Todo se junta aquí para que la dueña lo vea y actúe desde el panel.
_MAX_REINTENTOS_SHEIN = 2
_ESTADOS_REVISION = {-1: "no aceptado", 1: "en revisión", 2: "aprobado", 3: "rechazado", 4: "retirado", 5: "en apelación"}


def _spu_fecha(spu: str):
    """'x2610130520527416' -> 2026-10-13 (el nombre del SPU empieza con la fecha yymmdd)."""
    import datetime as _dt
    m = re.match(r"^[A-Za-z]?(\d{2})(\d{2})(\d{2})", spu or "")
    if not m:
        return None
    try:
        return _dt.date(2000 + int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _tipo_motivo_shein(motivos: list) -> str:
    t = " ".join(motivos or []).lower()
    if "infracci" in t or "derechos de autor" in t or "propiedad intelectual" in t:
        return "infraccion"
    if "precio" in t or "negoci" in t:
        return "precio"
    return "otro"


def _lista_negociaciones_shein(estado: int = None) -> list:
    todas, pagina = [], 1
    while pagina <= 20:
        cuerpo = {"pageNum": pagina, "pageSize": 200}
        if estado:
            cuerpo["discussStatus"] = estado
        r = shein_post("/open-api/goods/discuss/query-discuss-list", cuerpo)
        data = (((r or {}).get("info") or {}).get("data")) or []
        todas += data
        if len(data) < 200:
            break
        pagina += 1
    return todas


def _calcular_revision_shein() -> dict:
    import datetime as _dt
    salida = {"calculado": time.time(), "spus": 0, "por_estado": {}, "negociaciones": [], "rechazados": [], "errores": []}
    # 1) todos los SPU de la tienda
    spus, pagina = {}, 1
    while pagina <= 50:
        try:
            r = shein_post("/open-api/openapi-business-backend/product/query", {"pageNum": pagina, "pageSize": 100})
        except HTTPException as e:
            salida["errores"].append({"lista": pagina, "codigo": e.status_code, "detalle": str(e.detail)[:200]})
            break
        items = ((r or {}).get("info") or {}).get("data") or []
        for it in items:
            if it.get("spuName"):
                spus.setdefault(it["spuName"], set()).add(it.get("skcName"))
        if len(items) < 100:
            break
        pagina += 1
    salida["spus"] = len(spus)
    # 2) estado de revisión de cada SKC
    skcs = []
    nombres = sorted(spus)
    for i in range(0, len(nombres), 10):
        try:
            r = shein_post("/open-api/goods/query-document-state", {"spuList": [{"spuName": n} for n in nombres[i:i + 10]]})
        except HTTPException as e:
            salida["errores"].append({"estado_lote": i, "codigo": e.status_code, "detalle": str(e.detail)[:200]})
            continue
        for spu in (((r or {}).get("info") or {}).get("data")) or []:
            for skc in spu.get("skcList") or []:
                est = skc.get("documentState")
                etiqueta = _ESTADOS_REVISION.get(est, str(est))
                salida["por_estado"][etiqueta] = salida["por_estado"].get(etiqueta, 0) + 1
                skcs.append({"spu": spu.get("spuName"), "skc": skc.get("skcName"), "estado_num": est, "estado": etiqueta,
                             "motivos": [m.get("content") for m in (skc.get("failedReason") or []) if isinstance(m, dict)][:6]})
        time.sleep(0.15)
    # 3) negociaciones de precio
    try:
        negs = _lista_negociaciones_shein()
    except HTTPException as e:
        negs = []
        salida["errores"].append({"negociaciones": e.status_code, "detalle": str(e.detail)[:200]})
    por_sku_interno = {}
    skus_internos = {str(o.get("supplierCode") or "") for o in negs if o.get("supplierCode")}
    # 4) productos del ERP por sku_interno (para nombre, costo y precio)
    rechazados = [s for s in skcs if s["estado_num"] in (3, -1)]
    mapa_spu_sku = {}
    for rz in rechazados[:60]:
        detalle = _spu_info(rz["spu"])
        time.sleep(0.25)
        if detalle and detalle.get("supplierCode"):
            mapa_spu_sku[rz["spu"]] = str(detalle["supplierCode"])
            skus_internos.add(str(detalle["supplierCode"]))
    productos = {}
    if skus_internos:
        for p in supabase_get_all("productos?select=id,sku_interno,nombre,costo,precio_menudeo,precio_mayoreo6"):
            if p.get("sku_interno") in skus_internos:
                productos[p["sku_interno"]] = p
    # 5) negociaciones pendientes (la dueña decide) y recientes
    for o in negs:
        p = productos.get(str(o.get("supplierCode") or ""))
        costo = float(p["costo"]) if p and p.get("costo") is not None else None
        skus = []
        for s in o.get("skuCostPrices") or []:
            hist = s.get("costPriceHistories") or []
            ult = max(hist, key=lambda h: h.get("serialNumber") or 0) if hist else {}
            skus.append({"sku": s.get("skuCode"), "atributos": s.get("saleAttributeValues"), "ultimo": ult.get("costPrice"),
                         "sugerido": s.get("suggestCostPrice"), "moneda": s.get("suggestCostCurrency")})
        sug = skus[0]["sugerido"] if skus else None
        salida["negociaciones"].append({
            "orden": o.get("discussSn"), "estado_num": o.get("discussStatus"), "estado": {1: "pendiente de ti", 2: "en revisión de SHEIN", 3: "aceptada", 4: "no aceptada", 5: "terminada con éxito", 6: "terminada sin éxito"}.get(o.get("discussStatus"), str(o.get("discussStatus"))),
            "spu": o.get("spuName"), "skc": o.get("skcName"), "color": o.get("saleAttributeValue"), "producto": (p or {}).get("nombre") or o.get("productTitle"),
            "sku_interno": o.get("supplierCode"), "producto_id": (p or {}).get("id"), "ronda": o.get("serialNumber"), "intentos": o.get("appealCount"),
            "costo": costo, "sugerido": sug, "ganancia": (round(sug - costo, 2) if (sug is not None and costo is not None) else None),
            "skus": skus,
        })
    # 6) rechazados con su producto, reenvíos y si están ocultos
    ocultos = {r["skc_name"] for r in (supabase_get("shein_revision_ocultos?select=skc_name") or [])}
    pubs = {}
    for r in (supabase_get_all("shein_publicaciones?exito=eq.true&select=producto_id,created_at") or []):
        pubs.setdefault(r["producto_id"], []).append(str(r["created_at"])[:10])
    reint = {}
    for r in (supabase_get_all("shein_reintentos?select=producto_id") or []):
        reint[r["producto_id"]] = reint.get(r["producto_id"], 0) + 1
    for rz in rechazados:
        sku = mapa_spu_sku.get(rz["spu"])
        p = productos.get(sku or "")
        fecha = _spu_fecha(rz["spu"])
        reenviado = None
        if p and fecha:
            posteriores = [d for d in pubs.get(p["id"], []) if d > (fecha + _dt.timedelta(days=1)).isoformat()]
            reenviado = max(posteriores) if posteriores else None
        salida["rechazados"].append({
            "spu": rz["spu"], "skc": rz["skc"], "estado": rz["estado"], "motivos": rz["motivos"], "tipo": _tipo_motivo_shein(rz["motivos"]),
            "sku_interno": sku, "producto_id": (p or {}).get("id"), "producto": (p or {}).get("nombre"),
            "precio_actual": ((float(p["precio_mayoreo6"]) if p.get("precio_mayoreo6") else round(float(p.get("precio_menudeo") or 0) - 70, 2)) if p else None),
            "costo": (float(p["costo"]) if p and p.get("costo") is not None else None),
            "fecha_spu": fecha.isoformat() if fecha else None, "reenviado_el": reenviado,
            "reintentos": reint.get((p or {}).get("id"), 0), "oculto": rz["skc"] in ocultos,
        })
    return salida


@router.get("/revision")
def shein_revision(forzar: bool = False, _staff=Depends(require_staff)):
    """Estado de revisión de SHEIN (rechazados, negociaciones de precio y resumen). Se guarda 10 min: calcularlo toma ~1 minuto."""
    if not forzar:
        c = cache_get("shein_revision")
        if c is not None and time.time() - c.get("calculado", 0) < 600:
            return {**c, "desde_cache": True}
    r = _calcular_revision_shein()
    cache_set("shein_revision", r, ttl=10800)
    return r


_ULT_REFRESCO_REVISION = [0.0]


def _refrescar_revision_shein(forzar: bool = False):
    """Lo llama el hilo de SHEIN cada ~hora: deja lista la revisión para el aviso del dashboard (la consulta tarda ~1 minuto)."""
    if not forzar and time.time() - _ULT_REFRESCO_REVISION[0] < 3300:
        return None
    _ULT_REFRESCO_REVISION[0] = time.time()
    r = _calcular_revision_shein()
    cache_set("shein_revision", r, ttl=10800)
    return r


@router.get("/revision/resumen")
def shein_revision_resumen(_staff=Depends(require_staff)):
    """Conteo rápido para el dashboard (solo lee lo ya calculado; nunca dispara la consulta pesada)."""
    c = cache_get("shein_revision")
    if c is None:
        return {"disponible": False}
    pend = [n for n in c.get("negociaciones") or [] if n.get("estado_num") == 1]
    rech = [r for r in c.get("rechazados") or [] if not r.get("oculto") and not r.get("reenviado_el")]
    return {"disponible": True, "negociaciones_pendientes": len(pend), "rechazados": len(rech), "calculado": c.get("calculado")}


def _buscar_negociacion_shein(discuss_sn: str):
    for o in _lista_negociaciones_shein(1):
        if o.get("discussSn") == discuss_sn:
            return o
    return None


@router.post("/negociaciones/{discuss_sn}/accion")
def shein_negociacion_accion(discuss_sn: str, body: dict = None, _admin=Depends(require_admin)):
    """aceptar (precio que sugiere SHEIN) | abandonar (rechazar y no publicar) | recotizar (ofrecer otro precio: body.precio, mismo en todas las tallas)."""
    body = body or {}
    accion = (body.get("accion") or "").strip()
    o = _buscar_negociacion_shein(discuss_sn)
    if not o:
        return JSONResponse(status_code=409, content={"error": "Esa negociación ya no está pendiente de tu respuesta"})
    if accion == "aceptar":
        cuerpo = {"confirmInfos": [{"discussAuditType": "1", "discussSn": discuss_sn}]}
    elif accion == "abandonar":
        cuerpo = {"confirmInfos": [{"discussAuditType": "2", "discussSn": discuss_sn}]}
    elif accion == "recotizar":
        try:
            precio = round(float(body.get("precio")), 2)
        except (TypeError, ValueError):
            return JSONResponse(status_code=400, content={"error": "Falta el precio que quieres ofrecer"})
        if precio <= 0:
            return JSONResponse(status_code=400, content={"error": "El precio debe ser mayor que cero"})
        infos = []
        for s in o.get("skuCostPrices") or []:
            hist = s.get("costPriceHistories") or []
            ult = max(hist, key=lambda h: h.get("serialNumber") or 0) if hist else {}
            infos.append({"skuCode": s.get("skuCode"), "cost": precio, "currency": ult.get("currency") or s.get("suggestCostCurrency") or "MXN",
                          "lastCost": ult.get("costPrice") or 0, "lastCurrency": ult.get("currency") or s.get("suggestCostCurrency") or "MXN"})
        cuerpo = {"createCostDiscusses": [{"discussSn": discuss_sn, "discussStep": o.get("serialNumber"), "skcName": o.get("skcName"),
                                            "reason": str(body.get("motivo") or "Precio acordado con costo de producción")[:255], "skuCostInfoList": infos}]}
    else:
        return JSONResponse(status_code=400, content={"error": "Acción desconocida"})
    try:
        r = shein_post("/open-api/goods/discuss/process-discuss", cuerpo)
    except HTTPException as e:
        return JSONResponse(status_code=502, content={"error": f"SHEIN respondió con error: {str(e.detail)[:300]}"})
    cache_set("shein_revision", None, ttl=1)
    return {"ok": str((r or {}).get("code")) == "0", "respuesta": r}


@router.post("/revision/volver-a-subir")
def shein_volver_a_subir(body: dict = None, _admin=Depends(require_admin)):
    """Vuelve a subir un producto rechazado como producto NUEVO (mismos datos; precio de siempre salvo que se indique otro). Máximo
    2 reintentos por producto (SHEIN puede penalizar tiendas que repiten operaciones)."""
    body = body or {}
    pid = (body.get("producto_id") or "").strip()
    if not pid:
        return JSONResponse(status_code=400, content={"error": "Falta producto_id"})
    previos = supabase_get(f"shein_reintentos?producto_id=eq.{pid}&select=id") or []
    if len(previos) >= _MAX_REINTENTOS_SHEIN and not body.get("forzar"):
        return JSONResponse(status_code=409, content={"error": f"Este producto ya se reenvió {len(previos)} veces. Revisa el motivo antes de insistir."})
    precio = body.get("precio")
    try:
        res = publicar_producto({"producto_id": pid, "solo_preview": False, "precio": (float(precio) if precio else None), "_origen": "reintento"})
        ok = (res.get("info") or {}).get("success") is True
        spu = (res.get("info") or {}).get("spu_name")
        detalle = None if ok else str(res.get("msg") or res.get("info") or "SHEIN respondió sin éxito")[:300]
    except HTTPException as e:
        ok, spu, detalle = False, None, str(e.detail)[:300]
    except Exception as e:
        ok, spu, detalle = False, None, str(e)[:300]
    try:
        supabase_post("shein_reintentos", {"producto_id": pid, "precio": (float(precio) if precio else None), "exito": ok, "spu_name": spu, "detalle": detalle})
    except Exception as e:
        print(f"[shein] no se pudo guardar el reintento: {e}")
    cache_set("shein_revision", None, ttl=1)
    cache_set("shein_productos_sin_publicar", None, ttl=1)
    if not ok:
        return JSONResponse(status_code=502, content={"error": detalle or "SHEIN no aceptó el producto"})
    return {"ok": True, "spu_name": spu}


@router.post("/revision/ocultar")
def shein_revision_ocultar(body: dict = None, _admin=Depends(require_admin)):
    """Oculta un rechazado de la lista del panel (SHEIN no permite eliminar por API un producto rechazado; esto solo limpia la vista)."""
    skc = ((body or {}).get("skc") or "").strip()
    if not skc:
        return JSONResponse(status_code=400, content={"error": "Falta skc"})
    try:
        supabase_post("shein_revision_ocultos", {"skc_name": skc})
    except Exception:
        pass     # ya estaba oculto
    cache_set("shein_revision", None, ttl=1)
    return {"ok": True}


@router.get("/negociaciones/diagnostico")
def shein_negociaciones_diagnostico(spu: str = "", _admin=Depends(require_admin)):
    """SOLO LECTURA. Órdenes de negociación de precio de costo (POST /open-api/goods/discuss/query-discuss-list): por cada SKC, el precio que
    tú pusiste, el que SHEIN sugiere, la ronda y cuántos intentos quedan. Con `spu=a,b` (nombres de SPU de SHEIN) trae además los datos
    de esos productos para saber cuáles son. No modifica nada (NO acepta ni contraoferta nada)."""
    ESTADOS = {1: "pendiente de tu confirmación", 2: "pendiente de revisión de SHEIN", 3: "negociación aceptada", 4: "negociación no aceptada",
               5: "terminada con éxito", 6: "terminada sin éxito"}
    TIPOS = {0: "producto nuevo", 1: "producto existente", 3: "revisión de precio de producto nuevo"}
    salida = {"total": 0, "por_estado": {}, "ordenes": [], "errores": []}
    pagina = 1
    while pagina <= 20:
        try:
            r = shein_post("/open-api/goods/discuss/query-discuss-list", {"pageNum": pagina, "pageSize": 200})
        except HTTPException as e:
            salida["errores"].append({"pagina": pagina, "codigo": e.status_code, "detalle": str(e.detail)[:250]})
            break
        data = (((r or {}).get("info") or {}).get("data")) or []
        for o in data:
            est = ESTADOS.get(o.get("discussStatus"), str(o.get("discussStatus")))
            salida["por_estado"][est] = salida["por_estado"].get(est, 0) + 1
            skus = []
            for s in o.get("skuCostPrices") or []:
                hist = s.get("costPriceHistories") or []
                skus.append({"sku": s.get("skuCode"), "atributos": s.get("saleAttributeValues"),
                             "tu_precio_inicial": (hist[0].get("costPrice") if hist else None),
                             "tu_ultima_oferta": s.get("latestCostPrice"),
                             "sugerido_por_shein": s.get("suggestCostPrice"), "moneda": s.get("suggestCostCurrency")})
            salida["ordenes"].append({"orden": o.get("discussSn"), "estado": est, "tipo": TIPOS.get(o.get("discussType"), o.get("discussType")),
                                      "spu": o.get("spuName"), "skc": o.get("skcName"), "producto": o.get("productTitle"),
                                      "codigo_tuyo": o.get("supplierCode"), "ronda": o.get("serialNumber"),
                                      "intentos_restantes": o.get("appealCount"), "motivo_shein": o.get("appealReason"), "skus": skus})
        salida["total"] += len(data)
        if len(data) < 200:
            break
        pagina += 1
    nombres = [n.strip() for n in spu.split(",") if n.strip()][:6]
    if nombres:
        salida["productos"] = {}
        for n in nombres:
            d = _spu_info(n)
            time.sleep(0.3)
            salida["productos"][n] = json.dumps(d, ensure_ascii=False)[:2500] if d else None
    return salida


@router.get("/revision/diagnostico")
def shein_revision_diagnostico(_admin=Depends(require_admin)):
    """SOLO LECTURA. Estado de revisión (auditoría) de lo que hay en SHEIN: recorre los productos de la tienda, le pregunta a SHEIN el estado
    de cada SKC (POST /open-api/goods/query-document-state, de 10 en 10) y devuelve cuántos están aprobados, en revisión o rechazados,
    con el motivo de cada rechazo y, si se puede, a qué producto del ERP corresponde. No modifica nada."""
    salida = {"spus_en_tienda": 0, "por_estado": {}, "rechazados": [], "errores": []}
    spus = {}
    page = 1
    while page <= 50:
        try:
            r = shein_post("/open-api/openapi-business-backend/product/query", {"pageNum": page, "pageSize": 100})
        except HTTPException as e:
            salida["errores"].append({"lista": page, "codigo": e.status_code, "detalle": str(e.detail)[:200]})
            break
        items = ((r or {}).get("info") or {}).get("data") or []
        for it in items:
            if it.get("spuName"):
                spus.setdefault(it["spuName"], set()).add(it.get("skcName"))
        if len(items) < 100:
            break
        page += 1
    salida["spus_en_tienda"] = len(spus)
    nombres = sorted(spus)
    ESTADOS = {-1: "no aceptado", 1: "en revisión", 2: "aprobado", 3: "rechazado", 4: "retirado", 5: "en apelación"}
    for i in range(0, len(nombres), 10):
        lote = nombres[i:i + 10]
        try:
            r = shein_post("/open-api/goods/query-document-state", {"spuList": [{"spuName": n} for n in lote]})
        except HTTPException as e:
            salida["errores"].append({"estado_lote": i, "codigo": e.status_code, "detalle": str(e.detail)[:200]})
            continue
        for spu in (((r or {}).get("info") or {}).get("data") or []):
            for skc in spu.get("skcList") or []:
                est = skc.get("documentState")
                etiqueta = ESTADOS.get(est, str(est))
                salida["por_estado"][etiqueta] = salida["por_estado"].get(etiqueta, 0) + 1
                if est in (3, -1):
                    salida["rechazados"].append({
                        "spuName": spu.get("spuName"), "skcName": skc.get("skcName"), "estado": etiqueta,
                        "version": spu.get("version"),
                        "motivos": [m.get("content") for m in (skc.get("failedReason") or []) if isinstance(m, dict)][:6],
                    })
        time.sleep(0.2)
    # a qué producto del ERP corresponde cada rechazo (por el SKU del proveedor)
    try:
        variantes = supabase_get_all("variantes?activa=eq.true&select=sku,producto_id")
        productos = {p["id"]: p for p in supabase_get_all("productos?select=id,nombre,sku_interno")}
        por_sku = {_norm_sku(v["sku"]): v for v in variantes if v.get("sku")}
        for rz in salida["rechazados"][:60]:
            detalle = _spu_info(rz["spuName"])
            time.sleep(0.3)
            for skc in (detalle or {}).get("skcInfoList") or []:
                if skc.get("skcName") != rz["skcName"]:
                    continue
                for sku in skc.get("skuInfoList") or []:
                    v = por_sku.get(_norm_sku(sku.get("supplierSku") or ""))
                    if v and productos.get(v["producto_id"]):
                        p = productos[v["producto_id"]]
                        rz["producto_erp"], rz["sku_interno"] = p.get("nombre"), p.get("sku_interno")
                        break
                    if v is None:
                        continue
    except Exception as e:
        salida["errores"].append({"mapeo_erp": str(e)[:200]})
    return salida


# ─── Devoluciones de SHEIN ────────────────────────────────────────────────────
# Mismo criterio que en Mercado Libre: se detecta cuándo el par devuelto YA llegó (SHEIN lo marca «Recibido» cuando se firma la recepción en
# la dirección del negocio) y se avisa en el panel; el par solo se suma al inventario cuando la dueña lo confirma. NUNCA se firma ni se
# confirma nada del lado de SHEIN desde aquí (eso se hace en SHEIN).
_ULT_SYNC_DEV_SHEIN = [0.0]


def _color_talla_shein(g: dict):
    """'Rojo-MX24' -> ('Rojo', '24')."""
    for a in g.get("commodityAttributeList") or []:
        if a.get("language") == "ES" and a.get("attrName"):
            m = re.match(r"^(.*?)-MX\s*([0-9]+(?:[.,][0-9]+)?)", a["attrName"])
            if m:
                return m.group(1).strip(), m.group(2).replace(",", ".")
    return None, None


def _items_devolucion_shein(det: dict) -> list:
    """Cada renglón devuelto -> variante del ERP. Primero por el SKU del proveedor (cache de SKUs publicados); si no está, por el código
    del modelo (goodsSn) + color + talla que trae el detalle."""
    mapa = _skus_cache_get() or []
    sup_por_code = {m.get("skuCode"): m.get("supplierSku") for m in mapa}
    variantes = supabase_get_all("variantes?activa=eq.true&select=id,sku,color,talla,producto_id,foto_url")
    por_sku = {_norm_sku(v["sku"]): v for v in variantes if v.get("sku")}
    productos = {p["id"]: p for p in supabase_get_all("productos?select=id,nombre,sku_interno,imagen_principal")}
    items = []
    for g in det.get("returnGoodsInfoList") or []:
        v = None
        sup = sup_por_code.get(g.get("sku"))
        if sup:
            v = por_sku.get(_norm_sku(sup))
        if v is None:
            color, talla = _color_talla_shein(g)
            gsn = (g.get("goodsSn") or "").strip().upper()
            if gsn and color and talla:
                for p in productos.values():
                    nombre = (p.get("nombre") or "").upper()
                    if nombre == gsn or nombre.startswith(gsn + " "):
                        for vv in variantes:
                            if vv["producto_id"] == p["id"] and str(vv.get("talla")) in (talla, talla + ".0") and (vv.get("color") or "").lower().startswith(color.lower()):
                                v = vv
                                break
                    if v:
                        break
        p = productos.get(v["producto_id"]) if v else None
        items.append({"variante_id": v["id"] if v else None, "cantidad": 1,
                      "producto": (p.get("nombre") if p else None) or g.get("goodsTitle"),
                      "sku": p.get("sku_interno") if p else None,
                      "color": v.get("color") if v else _color_talla_shein(g)[0],
                      "talla": v.get("talla") if v else _color_talla_shein(g)[1],
                      "foto": (v.get("foto_url") if v else None) or (p.get("imagen_principal") if p else None) or g.get("imageUrl")})
    return items


def _hacer_sync_devoluciones_shein(forzar: bool = False) -> dict:
    """Revisa las devoluciones de SHEIN de los últimos 45 días. Un par con estado «Recibido» (5) o «Completado» (9), con firma de recepción
    del vendedor, queda 'por_confirmar'. Al activarse por primera vez, lo que ya estaba recibido se marca 'historica'."""
    import datetime as _dt
    resultado = {"revisadas": 0, "nuevas": 0, "por_confirmar": 0, "errores": []}
    if not forzar and time.time() - _ULT_SYNC_DEV_SHEIN[0] < 3300:
        resultado["omitido"] = "se revisó hace menos de una hora"
        return resultado
    _ULT_SYNC_DEV_SHEIN[0] = time.time()
    try:
        primera = not (supabase_get("shein_devoluciones?select=return_no&limit=1") or [])
        fmt = "%Y-%m-%d %H:%M:%S"
        ahora = _dt.datetime.utcnow() + _dt.timedelta(hours=8)
        limite = ahora - _dt.timedelta(days=45)
        fin, nos, estados = ahora, [], {}
        while fin > limite:
            ini = max(limite, fin - _dt.timedelta(hours=47))
            pagina = 1
            while pagina <= 5:
                try:
                    r = shein_post("/open-api/return-order/list", {"queryType": 3, "startTime": ini.strftime(fmt), "endTime": fin.strftime(fmt), "page": pagina, "pageSize": 30})
                except HTTPException as e:
                    resultado["errores"].append({"lista": ini.strftime(fmt), "codigo": e.status_code, "detalle": str(e.detail)[:200]})
                    break
                lista = (((r or {}).get("info") or {}).get("returnOrderList")) or []
                for d in lista:
                    if d.get("returnOrderNo") and d.get("returnOrderNo") not in estados:
                        estados[d["returnOrderNo"]] = d.get("returnOrderStatus")
                        nos.append(d["returnOrderNo"])
                if len(lista) < 30:
                    break
                pagina += 1
            fin = ini
        pendientes = []
        for no in nos:
            previa = supabase_get(f"shein_devoluciones?return_no=eq.{urllib.parse.quote(no)}&select=return_no,estado") or []
            if previa and previa[0].get("estado") in ("por_confirmar", "sumada", "descartada", "historica"):
                continue
            if estados.get(no) in (1, 3):      # cerrada o cancelada: no hay par que esperar
                continue
            pendientes.append((no, bool(previa)))
        if pendientes and _skus_cache_get() is None and not cache_get("shein_skus_escaneando"):
            cache_set("shein_skus_escaneando", True, ttl=600)     # para poder ligar el SKU de SHEIN con el del ERP en la próxima revisión
            threading.Thread(target=_hacer_escaneo_skus_shein, daemon=True).start()
        for i in range(0, len(pendientes), 30):
            lote = pendientes[i:i + 30]
            try:
                r = shein_post("/open-api/return-order/details", {"returnOrderNoList": [n for n, _ in lote]})
            except HTTPException as e:
                resultado["errores"].append({"detalle": i, "codigo": e.status_code, "texto": str(e.detail)[:200]})
                continue
            existentes = {n for n, ya in lote if ya}
            for det in (r or {}).get("info") or []:
                no = det.get("returnOrderNo")
                resultado["revisadas"] += 1
                llego = (det.get("returnOrderStatus") in (5, 9) and det.get("receiveType") == 1 and det.get("noReturnGoodsSign") == 0
                         and bool(det.get("sellerSignedTime")))
                estado = ("historica" if primera else "por_confirmar") if llego else "en_camino"
                items = _items_devolucion_shein(det)
                fila = {"return_no": no, "order_no": det.get("orderNo"), "estado": estado, "status_shein": det.get("returnOrderStatus"),
                        "items": items, "varios": len(items) > 1, "actualizada_at": _dt.datetime.utcnow().isoformat() + "Z"}
                if no in existentes:
                    supabase_patch(f"shein_devoluciones?return_no=eq.{urllib.parse.quote(no)}", {k: v for k, v in fila.items() if k != "return_no"})
                else:
                    supabase_post("shein_devoluciones", fila)
                    resultado["nuevas"] += 1
                if estado == "por_confirmar":
                    resultado["por_confirmar"] += 1
            time.sleep(0.3)
    except Exception as e:
        resultado["errores"].append({"error_general": str(e)[:300]})
    return resultado


@router.get("/devoluciones")
def shein_devoluciones_lista(_staff=Depends(require_staff)):
    filas = supabase_get("shein_devoluciones?estado=in.(por_confirmar,en_camino)&order=detectada_at.desc&select=*") or []
    return {"por_confirmar": [f for f in filas if f.get("estado") == "por_confirmar"],
            "en_camino": len([f for f in filas if f.get("estado") == "en_camino"])}


@router.post("/devoluciones/sync")
def shein_devoluciones_sync(_staff=Depends(require_staff)):
    return _hacer_sync_devoluciones_shein(forzar=True)


@router.post("/devoluciones/{return_no}/confirmar")
def shein_devolucion_confirmar(return_no: str, body: dict = None, _staff=Depends(require_staff)):
    """El par llegó bien: se suma al inventario. Estado condicional y previo (no se suma dos veces). No toca nada en SHEIN."""
    import datetime as _dt
    quien = (_staff or {}).get("email") if isinstance(_staff, dict) else None
    ganado = supabase_patch(f"shein_devoluciones?return_no=eq.{urllib.parse.quote(return_no)}&estado=eq.por_confirmar",
                            {"estado": "sumada", "resuelta_at": _dt.datetime.utcnow().isoformat() + "Z", "resuelta_por": quien})
    if not ganado:
        return JSONResponse(status_code=409, content={"error": "Esa devolución ya se resolvió o no está por confirmar"})
    fila = ganado[0]
    sumadas = 0
    for it in fila.get("items") or []:
        vid, cant = it.get("variante_id"), int(it.get("cantidad") or 0)
        if not vid or cant <= 0:
            continue
        filas = supabase_get(f"inventario?variante_id=eq.{vid}&select=sucursal_id,cantidad&order=cantidad.desc")
        if not filas:
            continue
        _aj = inventario_ajustar(vid, filas[0]["sucursal_id"], cant)
        supabase_post("movimientos_inventario", {
            "cantidad_anterior": (_aj or {}).get("anterior"),
            "variante_id": vid, "sucursal_id": filas[0]["sucursal_id"], "tipo": "entrada", "cantidad": cant,
            "motivo": f"Devolución SHEIN ({return_no}, orden {fila.get('order_no')})",
        })
        sumadas += cant
    return {"ok": True, "sumadas": sumadas}


@router.post("/devoluciones/{return_no}/descartar")
def shein_devolucion_descartar(return_no: str, body: dict = None, _staff=Depends(require_staff)):
    import datetime as _dt
    body = body or {}
    quien = (_staff or {}).get("email") if isinstance(_staff, dict) else None
    ok = supabase_patch(f"shein_devoluciones?return_no=eq.{urllib.parse.quote(return_no)}&estado=eq.por_confirmar",
                        {"estado": "descartada", "resuelta_at": _dt.datetime.utcnow().isoformat() + "Z", "resuelta_por": quien,
                         "nota": limpiar_texto_shein(str(body.get("nota") or ""))[:300] or None})
    if not ok:
        return JSONResponse(status_code=409, content={"error": "Esa devolución ya se resolvió o no está por confirmar"})
    return {"ok": True}


@router.get("/devoluciones/diagnostico")
def shein_devoluciones_diagnostico(dias: int = 30, _admin=Depends(require_admin)):
    """SOLO LECTURA. Usa los servicios documentados por SHEIN (POST /open-api/return-order/list y /details): recorre los últimos `dias`
    en ventanas de 47 h (el servicio consulta ~48 h por llamada), junta las devoluciones y trae el detalle de las primeras. No modifica
    nada (NO firma ni confirma recepciones)."""
    import datetime as _dt
    ahora = _dt.datetime.utcnow() + _dt.timedelta(hours=8)
    fmt = "%Y-%m-%d %H:%M:%S"
    salida = {"ventanas": 0, "devoluciones": [], "errores": []}
    fin = ahora
    limite = ahora - _dt.timedelta(days=max(1, min(dias, 90)))
    while fin > limite and salida["ventanas"] < 45:
        ini = max(limite, fin - _dt.timedelta(hours=47))
        salida["ventanas"] += 1
        pagina = 1
        while pagina <= 5:
            try:
                r = shein_post("/open-api/return-order/list", {"queryType": 3, "startTime": ini.strftime(fmt), "endTime": fin.strftime(fmt), "page": pagina, "pageSize": 30})
            except HTTPException as e:
                salida["errores"].append({"ventana": ini.strftime(fmt), "codigo": e.status_code, "detalle": str(e.detail)[:250]})
                break
            except Exception as e:
                salida["errores"].append({"ventana": ini.strftime(fmt), "error": str(e)[:250]})
                break
            info = (r or {}).get("info") or {}
            lista = info.get("returnOrderList") or []
            salida["devoluciones"] += lista
            if len(lista) < 30:
                break
            pagina += 1
        fin = ini
    nos = [d.get("returnOrderNo") for d in salida["devoluciones"] if d.get("returnOrderNo")][:10]
    if nos:
        try:
            salida["detalle"] = shein_post("/open-api/return-order/details", {"returnOrderNoList": nos})
        except HTTPException as e:
            salida["errores"].append({"detalle": True, "codigo": e.status_code, "texto": str(e.detail)[:250]})
    salida["total_encontradas"] = len(salida["devoluciones"])
    return salida


@router.get("/ordenes/diagnostico")
def ordenes_diagnostico():
    """Diagnóstico de solo lectura: trae la orden cruda de las últimas 47h para
    entender por qué una orden se cuenta como "revisada" pero no se procesa
    (ej. sellerSku vacío) -- no modifica nada."""
    import datetime as _dt
    ahora = _dt.datetime.utcnow() + _dt.timedelta(hours=8)
    inicio = ahora - _dt.timedelta(hours=47)
    fmt = "%Y-%m-%d %H:%M:%S"
    lista = shein_post("/open-api/order/order-list", {
        "queryType": 1, "startTime": inicio.strftime(fmt), "endTime": ahora.strftime(fmt),
        "page": 1, "pageSize": 30,
    })
    order_nos = [o["orderNo"] for o in (lista.get("info") or {}).get("orderList", []) if o.get("orderNo")]
    detalle = shein_post("/open-api/order/order-detail", {"orderNoList": order_nos}) if order_nos else None
    return {"lista": lista, "detalle": detalle}


@router.get("/ordenes/estado")
def ordenes_estado(orden: str, _admin=Depends(require_admin)):
    """Solo lectura: lo que SHEIN dice de UNA orden (estado, envío, guía, recolección, fechas), sin datos personales de la compradora
    (nombre, domicilio, teléfono, correo). Sirve para saber por qué un envío «no se ha confirmado»."""
    detalle = shein_post("/open-api/order/order-detail", {"orderNoList": [orden.strip()]})
    infos = detalle.get("info") or []
    if not infos:
        return {"orden": orden, "encontrada": False, "respuesta": {k: v for k, v in detalle.items() if k != "info"}}
    PII = ("name", "address", "phone", "mail", "buyer", "consignee", "receiver", "zip", "postal", "city", "state", "street", "tel", "email", "consumer", "customer")
    def limpio(o, prof=0):
        if isinstance(o, dict):
            salida = {}
            for k, v in o.items():
                kl = str(k).lower()
                # los nombres de PRODUCTO (goodsTitle, skuName...) se dejan; lo personal se quita
                if any(x in kl for x in PII) and not any(y in kl for y in ("goods", "sku", "product", "spu", "skc", "title", "logistic", "express", "carrier", "warehouse", "company")):
                    continue
                salida[k] = limpio(v, prof + 1)
            return salida
        if isinstance(o, list):
            return [limpio(x, prof + 1) for x in o[:30]]
        return o
    o = infos[0]
    return {"orden": orden, "encontrada": True, "campos": sorted(o.keys()), "detalle": limpio(o)}


@router.get("/guia/{orden}")
def shein_guia(orden: str, _s=Depends(require_staff)):
    """PDF de la guía de envío de una orden de SHEIN (paquetería designada por SHEIN, como en México).
    Confirmado en la documentación oficial: POST /open-api/order/print-express-info con orderNo + packageNo[]
    (los números de paquete salen de order-detail -> packageWaybillList). SHEIN regresa un link al PDF que vale
    1 hora; aquí se descarga y se entrega directo para que el panel lo abra sin depender del link."""
    from fastapi import Response
    orden = (orden or "").strip()
    if not orden:
        raise HTTPException(400, "Falta el número de orden de SHEIN")
    det = shein_post("/open-api/order/order-detail", {"orderNoList": [orden]})
    infos = det.get("info") or []
    if not infos:
        raise HTTPException(404, "SHEIN no encontró esa orden")
    o = infos[0]
    paquetes = [p.get("packageNo") for p in (o.get("packageWaybillList") or []) if p.get("packageNo")]
    if not paquetes:
        raise HTTPException(409, "SHEIN todavía no genera el paquete de esta orden; intenta en unos minutos")
    if o.get("orderStatus") not in (1, 2, 7):
        raise HTTPException(409, "SHEIN solo deja imprimir la guía antes de que la recoja la paquetería (esta orden ya salió, se entregó o se canceló)")
    if o.get("printOrderStatus") == 2:
        raise HTTPException(409, "SHEIN marca esta orden como no procesable por ahora (puede estar en revisión de su servicio al cliente)")
    r = shein_post("/open-api/order/print-express-info", {"orderNo": orden, "packageNo": paquetes})
    if str(r.get("code", "0")) not in ("0", ""):
        raise HTTPException(409, f"SHEIN no entregó la guía: {r.get('msg') or r.get('code')}")
    urls = [i.get("filePdfUrl") for i in (r.get("info") or []) if i.get("filePdfUrl")]
    if not urls:
        raise HTTPException(409, "SHEIN no regresó la guía de esta orden; intenta de nuevo en un momento")
    pdfs = []
    for u in urls:
        if not str(u).startswith("https://"):
            continue
        try:
            with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"}), timeout=30) as resp:
                pdfs.append(resp.read())
        except Exception as e:
            raise HTTPException(502, f"No se pudo descargar la guía de SHEIN: {type(e).__name__}")
    if not pdfs:
        raise HTTPException(502, "SHEIN regresó un link de guía no válido")
    contenido = pdfs[0]
    if len(pdfs) > 1:
        try:
            import io
            from pypdf import PdfWriter, PdfReader
            w = PdfWriter()
            for b in pdfs:
                for pg in PdfReader(io.BytesIO(b)).pages:
                    w.add_page(pg)
            buf = io.BytesIO(); w.write(buf); contenido = buf.getvalue()
        except Exception:
            raise HTTPException(500, "La orden trae varios paquetes y no se pudieron unir las guías; imprímelas desde SHEIN")
    from guia_util import cabecera_tokens
    return Response(content=contenido, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="guia_shein_{orden}.pdf"', "X-Guia-Tokens": cabecera_tokens(contenido)})


@router.get("/producto/buscar-skc")
def buscar_skc_en_listado(skc: str):
    """Diagnóstico de solo lectura: recorre SOLO el paginado inicial de
    /product/query (rápido, sin el paso lento de spu-info) buscando un SKC
    puntual, para saber si el problema está en que /product/query no lo trae
    (bug de paginación/filtro) o si sí aparece ahí pero falla después en
    spu-info (ej. "pendiente de revisión")."""
    encontrados = []
    page = 1
    total_items = 0
    while True:
        try:
            resp = shein_post("/open-api/openapi-business-backend/product/query", {"pageNum": page, "pageSize": 100})
        except HTTPException as e:
            return {"error": str(e.detail), "paginas_revisadas": page - 1, "total_items": total_items}
        info = resp.get("info", {}) or {}
        items = info.get("data") or []
        if not items:
            break
        total_items += len(items)
        for prod in items:
            if prod.get("skcName") == skc or skc in (prod.get("skuCodeList") or []):
                encontrados.append(prod)
        if len(items) < 100:
            break
        page += 1
        if page > 50:
            break
    return {"total_items_revisados": total_items, "paginas": page, "encontrados": encontrados}


@router.get("/ordenes/diagnostico-mapeo")
def ordenes_diagnostico_mapeo(sku_code: str = None, goods_sn: str = None):
    """Diagnóstico de solo lectura: revisa el contenido de la caché
    skuCode->supplierSku para entender por qué un skuCode de una orden real
    no hace match contra el catálogo publicado."""
    publicados = _skus_cache_get()
    if publicados is None:
        return {"cache": "fría (None) -- todavía no ha terminado de calentar"}
    resultado = {"total_en_cache": len(publicados), "muestra": publicados[:5]}
    if sku_code:
        resultado["match_sku_code"] = [p for p in publicados if p.get("skuCode") == sku_code]
    if goods_sn:
        resultado["match_spu_name_contiene"] = [p for p in publicados if goods_sn.lower() in (p.get("spuName") or "").lower()]
    return resultado


# Una sola sincronización a la vez: el hilo de 10 min, el webhook y el botón manual podían
# correr juntos, ver la misma orden como "nueva" y descontar el inventario dos veces.
_SYNC_VENTAS_LOCK = threading.Lock()


_PRECIOS_SHEIN_CORREGIDOS = False


def _corregir_precios_shein_existentes() -> int:
    """Pedidos SHEIN creados antes con el precio de lista al comprador: se vuelven a anotar al costo que SHEIN paga (costPrice).
    Idempotente (se salta los que ya dicen «SHEIN pagó (costo)») y corre una sola vez por arranque del servidor."""
    global _PRECIOS_SHEIN_CORREGIDOS
    if _PRECIOS_SHEIN_CORREGIDOS:
        return 0
    peds = supabase_get_all("pedidos?canal=eq.shein&shein_order_id=not.is.null&select=id,shein_order_id,notas") or []
    por_orden = {p["shein_order_id"]: p for p in peds if "SHEIN pagó (costo)" not in (p.get("notas") or "")}
    corregidos = 0
    if por_orden:
        variantes = supabase_get_all("variantes?select=id,sku,color,talla,producto_id")
        nos = list(por_orden)
        for i in range(0, len(nos), 30):
            resp = shein_post("/open-api/order/order-detail", {"orderNoList": nos[i:i + 30]})
            for orden in resp.get("info") or []:
                ped = por_orden.get(orden.get("orderNo"))
                if not ped:
                    continue
                total = venta = 0.0
                for g in orden.get("orderGoodsInfoList") or []:
                    sku = (g.get("sellerSku") or "").strip() or _seller_sku_desde_sku_code_shein(g.get("skuCode") or "")
                    var = _buscar_variante_por_seller_sku_shein(sku, variantes) if sku else None
                    costo = float(g.get("costPrice") or 0)
                    if not var or costo <= 0:
                        continue
                    supabase_patch(f"pedido_items?pedido_id=eq.{ped['id']}&variante_id=eq.{var['id']}", {"precio_unitario": costo})
                    total += costo
                    venta += float(g.get("sellerCurrencyPrice") or 0)
                if total > 0:
                    supabase_patch(f"pedidos?id=eq.{ped['id']}", {
                        "total": total, "subtotal": total,
                        "notas": (ped.get("notas") or "") + f" — Precio al comprador en SHEIN: ${venta:.0f}; SHEIN pagó (costo): ${total:.0f}"})
                    corregidos += 1
    _PRECIOS_SHEIN_CORREGIDOS = True
    return corregidos


def _hacer_sync_ventas_shein() -> dict:
    if not _SYNC_VENTAS_LOCK.acquire(blocking=False):
        return {"revisadas": 0, "procesadas": 0, "sin_match": [], "errores": [], "omitida": "ya hay una sincronización en curso"}
    try:
        r = _hacer_sync_ventas_shein_inner()
        try:
            n = _corregir_precios_shein_existentes()
            if n:
                r["precios_corregidos"] = n
        except Exception as e:
            print(f"[shein] corrección de precios omitida: {e}")
        return r
    finally:
        _SYNC_VENTAS_LOCK.release()


def _hacer_sync_ventas_shein_inner() -> dict:
    import datetime as _dt
    resultado = {"revisadas": 0, "procesadas": 0, "sin_match": [], "errores": []}
    variantes_cache = None

    ahora = _dt.datetime.utcnow() + _dt.timedelta(hours=8)  # SHEIN usa hora de Beijing (UTC+8)
    inicio = ahora - _dt.timedelta(hours=47)  # margen bajo el límite de 48h
    fmt = "%Y-%m-%d %H:%M:%S"

    order_nos = []
    try:
        page = 1
        while True:
            resp = shein_post("/open-api/order/order-list", {
                "queryType": 1, "startTime": inicio.strftime(fmt), "endTime": ahora.strftime(fmt),
                "page": page, "pageSize": 30,
            })
            info = resp.get("info") or {}
            lote = info.get("orderList") or []
            order_nos.extend(o["orderNo"] for o in lote if o.get("orderNo"))
            if len(lote) < 30 or page >= 10:  # tope: 300 pedidos por corrida
                break
            page += 1
    except HTTPException as e:
        resultado["errores"].append({"error_general": str(e.detail)})
        return resultado

    if not order_nos:
        return resultado

    ya_procesados = {
        r["shein_order_id"] for r in supabase_get_all(
            f"pedidos?shein_order_id=in.({','.join(order_nos)})&select=shein_order_id"
        )
    }
    pendientes = [o for o in order_nos if o not in ya_procesados]

    for i in range(0, len(pendientes), 30):
        lote = pendientes[i:i + 30]
        try:
            resp = shein_post("/open-api/order/order-detail", {"orderNoList": lote})
        except HTTPException as e:
            resultado["errores"].append({"lote": lote, "error": str(e.detail)})
            continue

        for orden in resp.get("info") or []:
            resultado["revisadas"] += 1
            order_id = orden.get("orderNo")
            if not order_id:
                continue

            items_pedido = []
            faltante = False
            for g in orden.get("orderGoodsInfoList") or []:
                seller_sku = (g.get("sellerSku") or "").strip()
                if not seller_sku:
                    # Confirmado con una venta real: SHEIN a veces no manda sellerSku
                    # en la orden -- se recupera vía el mapeo skuCode->supplierSku
                    # del catálogo ya publicado (mismo dato, otra vía).
                    seller_sku = _seller_sku_desde_sku_code_shein(g.get("skuCode") or "")
                if not seller_sku:
                    resultado["sin_match"].append({"orden": order_id, "sku": f"(sin sellerSku ni match por skuCode={g.get('skuCode')})"})
                    faltante = True
                    continue
                if variantes_cache is None:
                    variantes_cache = supabase_get_all("variantes?select=id,sku,color,talla,producto_id")
                variante = _buscar_variante_por_seller_sku_shein(seller_sku, variantes_cache)
                if not variante:
                    resultado["sin_match"].append({"orden": order_id, "sku": seller_sku})
                    faltante = True
                    continue
                items_pedido.append({
                    "variante_id": variante["id"], "cantidad": 1,
                    # Lo que SHEIN le PAGA a la vendedora es costPrice (el «costo»); sellerCurrencyPrice es el precio de lista al comprador.
                    # Las ventas se anotan al costo cobrado para que ventas y utilidad reflejen lo que de verdad entra.
                    "precio_unitario": float(g.get("costPrice") or g.get("sellerCurrencyPrice") or 0),
                    "precio_comprador": float(g.get("sellerCurrencyPrice") or 0),
                    "nombre": g.get("goodsTitle") or "", "color": variante.get("color") or "",
                    "talla": variante.get("talla") or "", "sku": seller_sku,
                })

            if not items_pedido:
                continue

            try:
                # Pedido primero, inventario después (ver comentario en mercadolibre.py).
                total = sum(it["precio_unitario"] * it["cantidad"] for it in items_pedido)
                datos_pedido = {
                    "shein_order_id": order_id, "canal": "shein",
                    # "pagado" (no "confirmado"): SHEIN ya le cobro al comprador, asi
                    # que para el ERP equivale a un pedido pagado pendiente de surtir.
                    # Con "confirmado" el pedido quedaba invisible para el badge de
                    # notificaciones, el conteo "Por enviar" y el boton de Enviar,
                    # igual que paso con MercadoLibre (ver frontend/panel/src/panel.js).
                    "status": "pagado",
                    "tipo": "online", "total": total, "subtotal": total, "forma_pago": "shein",
                    "nombre_cliente": "Comprador SHEIN",
                    "notas": f"Pedido generado automáticamente desde SHEIN (orden {order_id})" + (" — faltó match de algún SKU" if faltante else "")
                             + f" — Precio al comprador en SHEIN: ${sum(it['precio_comprador'] for it in items_pedido):.0f}; SHEIN pagó (costo): ${total:.0f}",
                }
                fecha_orden = orden.get("orderTime")
                if fecha_orden:
                    datos_pedido["created_at"] = fecha_orden
                try:
                    pedido = supabase_post("pedidos", datos_pedido)
                except Exception as e:
                    if "PGRST204" in str(e) or "schema cache" in str(e):
                        pedido_min = {k: v for k, v in datos_pedido.items() if k != "shein_order_id"}
                        pedido = supabase_post("pedidos", pedido_min)
                        if pedido:
                            try:
                                supabase_patch(f"pedidos?id=eq.{pedido[0]['id']}", {"shein_order_id": order_id})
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
                    avisar_venta_canal("shein", items_pedido, total, fecha_orden)
                for it in items_pedido:
                    try:
                        _descontar_inventario_variante_shein(it["variante_id"], it["cantidad"])
                    except Exception as e_inv:
                        resultado["errores"].append({"orden": order_id, "error": f"pedido creado pero falló el descuento de inventario ({it.get('sku')}): {e_inv}"})
                resultado["procesadas"] += 1
            except Exception as e:
                resultado["errores"].append({"orden": order_id, "error": str(e)})

    return resultado


@router.post("/sync-ventas")
def sincronizar_ventas_shein():
    """Trigger manual: descuenta inventario de ventas SHEIN no procesadas todavía."""
    return _hacer_sync_ventas_shein()


@router.get("/ventas")
def listar_ventas_shein():
    """Pedidos ya sincronizados desde SHEIN, para la pestaña Ventas del panel."""
    return supabase_get_all("pedidos?canal=eq.shein&order=created_at.desc&select=*")


# ─── Endpoints de diagnóstico (necesarios antes de poder publicar bien) ─────

@router.get("/category-tree")
def category_tree():
    """
    Categorías finales (leaf) habilitadas para esta tienda -- la API no acepta
    parent_id, siempre regresa el árbol completo de categorías del vendedor.
    Ruta real confirmada en el SDK oficial (sin "/category/" de por medio,
    ese segmento de mas es lo que rompia la firma).
    """
    try:
        return shein_post("/open-api/goods/query-category-tree", {})
    except HTTPException as e:
        return {"ok": False, "error": e.detail}


@router.get("/attribute-template/{product_type_id}")
def attribute_template(product_type_id: int):
    """
    Plantilla de atributos requeridos/opcionales para un product_type_id
    (se obtiene del árbol de categorías, /shein/category-tree). Hasta 10
    ids por llamada -- aqui solo se expone uno para simplificar.
    """
    try:
        return shein_post("/open-api/goods/query-attribute-template", {"product_type_id_list": [product_type_id]})
    except HTTPException as e:
        return {"ok": False, "error": e.detail}


@router.get("/colores/{product_type_id}")
def colores_disponibles(product_type_id: int):
    """
    Colores validos de SHEIN (attribute_id=27) para esta categoria -- para el
    selector de "revisar/cambiar color" del panel antes de publicar.
    """
    infos = _attribute_template_cached(product_type_id)
    for a in infos:
        if a.get("attribute_id") == _ATTR_COLOR:
            valores = a.get("attribute_value_info_list") or []
            colores = [{"id": v.get("attribute_value_id"), "nombre": v.get("attribute_value")} for v in valores]
            colores.sort(key=lambda c: c["nombre"] or "")
            return {"colores": colores}
    return {"colores": []}


@router.get("/publish-standard/{category_id}")
def publish_standard(category_id: int):
    """Requisitos de publicacion (idioma, moneda de costo, campos obligatorios) para una categoria."""
    try:
        return shein_post("/open-api/goods/query-publish-fill-in-standard", {"category_id": category_id})
    except HTTPException as e:
        return {"ok": False, "error": e.detail}


@router.get("/brand-list")
def brand_list():
    try:
        return shein_post("/open-api/goods/query-brand-list", {})
    except HTTPException as e:
        return {"ok": False, "error": e.detail}


@router.get("/site-list")
def site_list():
    try:
        return shein_post("/open-api/goods/query-site-list", {})
    except HTTPException as e:
        return {"ok": False, "error": e.detail}


@router.get("/warehouse-list")
def warehouse_list():
    """Lista de almacenes — el warehouse_code se necesita para change-inventory."""
    cached = cache_get("shein_warehouses")
    if cached:
        return cached
    try:
        resp = shein_get("/open-api/msc/warehouse/list")
        cache_set("shein_warehouses", resp, ttl=3600)
        return resp
    except HTTPException as e:
        return {"ok": False, "error": e.detail}


def _default_warehouse_code() -> str:
    """Toma el primer almacen de la lista (la mayoria de vendedores solo tiene uno)."""
    cached = cache_get("shein_warehouse_code")
    if cached:
        return cached
    resp = warehouse_list()
    lista = (resp or {}).get("info") or (resp or {}).get("data") or []
    if isinstance(lista, dict):
        lista = lista.get("list") or lista.get("warehouseList") or []
    code = ""
    if lista:
        primero = lista[0]
        code = primero.get("warehouseCode") or primero.get("warehouse_code") or ""
    if code:
        cache_set("shein_warehouse_code", code, ttl=3600)
    return code


# ─── Imágenes: SHEIN exige alojarlas en su propio CDN (transform-pic) ───────

def _subir_imagen(url_imagen: str, image_type: int = 1, intentos: int = 4) -> tuple[str, str]:
    """
    Sube una imagen (URL de Cloudinary) al CDN de SHEIN. Devuelve (url_shein, error).
    Si todo sale bien, error es "". Si fallan todos los intentos, url_shein es ""
    y error trae el motivo real que dio SHEIN (para no adivinar "rate limit" cuando
    en realidad es, por ejemplo, que la foto no cumple sus requisitos de contenido).
    image_type: 1=principal, 2=detalle, 5=cuadro, 6=color, 7=detalle largo.
    Ruta y campo de respuesta ("transformed") confirmados contra el sandbox real.

    transform-pic tiene limite de velocidad estricto: llamadas seguidas sin pausa
    empiezan a fallar EN SILENCIO (respuesta 200 sin "info", no HTTPException) a
    partir de la ~5a-7a llamada dentro del mismo request -- bug real detectado:
    un modelo con 5 fotos x 3 colores dispara 21 llamadas seguidas y solo la
    primera pasaba, el resto se descartaba sin avisar (fotos faltantes en SHEIN,
    producto quedaba incompleto en borrador). Por eso reintenta con backoff y
    espacia cada llamada exitosa -- PERO si SHEIN responde con un "code" de
    rechazo explicito (ej. 1001001 "la foto no cumple los requisitos"), no tiene
    caso reintentar la MISMA imagen: siempre va a fallar igual, asi que se corta
    de inmediato y se reporta el motivo real.
    """
    ultimo_error = "error desconocido"
    url_imagen = _cloudinary_optimizar(url_imagen)
    for intento in range(intentos):
        try:
            resp = shein_post("/open-api/goods/transform-pic", {"image_type": image_type, "original_url": url_imagen})
            info = resp.get("info", {}) or {}
            url = info.get("transformed") or info.get("url") or ""
            if url:
                time.sleep(0.6)  # pacing: evita saturar el limite de velocidad en la siguiente llamada
                return url, ""
            # SHEIN a veces devuelve code="0"/msg="OK" (nivel superior "exitoso") pero
            # con info.transformed vacio y el motivo real en info.failure_reason -- ej.
            # "Descarga de imagen anormal" cuando el archivo es muy pesado (>3MB, PNG sin
            # comprimir de una foto de 2048x2048). Sin esto el usuario solo veia "OK (code=0)".
            razon = info.get("failure_reason") or ""
            codigo = resp.get("code")
            msg = resp.get("msg") or "sin detalle"
            ultimo_error = f"{razon or msg} (code={codigo})"
            if razon or codigo not in (None, "0", 0):
                # Rechazo explicito de SHEIN (ej. la foto no cumple sus requisitos, o el
                # archivo no se pudo descargar/procesar) -- no es transitorio, reintentar
                # con la misma imagen no cambia el resultado.
                print(f"[SHEIN] transform-pic rechazado (type={image_type}): {ultimo_error}")
                return "", ultimo_error
            print(f"[SHEIN] transform-pic sin url util (intento {intento + 1}/{intentos}, type={image_type}): {resp}")
        except HTTPException as e:
            ultimo_error = f"HTTP {e.status_code}: {e.detail}"
            print(f"[SHEIN] transform-pic error (intento {intento + 1}/{intentos}, type={image_type}): {e.detail}")
        time.sleep(1.2 * (intento + 1))
    return "", ultimo_error


def _cloudinary_optimizar(url_imagen: str) -> str:
    """
    Convierte a JPEG y comprime automaticamente via Cloudinary antes de mandar la
    imagen a SHEIN. Confirmado (log real) que SHEIN rechaza archivos pesados con
    "Descarga de imagen anormal" -- una foto de 2048x2048 en PNG sin comprimir pesaba
    3.27MB, arriba del limite de SHEIN (~3MB). f_jpg tambien aplana transparencia
    sobre fondo blanco (los PNG del catalogo no deberian tener transparencia real,
    pero por si acaso). q_auto reduce el peso sin tocar la resolucion.
    """
    marcador = "/image/upload/"
    if marcador not in url_imagen:
        return url_imagen
    from routers.imgmk import url_mk   # recorte propio con Pillow; respaldo = Cloudinary
    return url_mk("sh_jpg", url_imagen, url_imagen.replace(marcador, f"{marcador}f_jpg,q_auto/", 1))


def _cloudinary_recorte_80x80(url_imagen: str) -> str:
    """
    La imagen de bloque de color (type=6) exige un tamaño EXACTO de 80x80px
    (confirmado contra la API real) -- transform-pic no la genera desde una
    foto normal. En vez de procesar la imagen nosotros mismos (Pillow no se
    instala de forma confiable en Railway para este proyecto -- mismo
    problema historico que cryptography/PyJWT, confirmado con un
    ModuleNotFoundError en produccion), se le pide el recorte directamente
    a Cloudinary via parametros en la URL (ya alojamos ahi las fotos).
    """
    marcador = "/image/upload/"
    if marcador not in url_imagen:
        return url_imagen
    from routers.imgmk import url_mk
    return url_mk("sh_sw", url_imagen, url_imagen.replace(marcador, f"{marcador}c_fill,g_auto,w_80,h_80/", 1))


# Requisitos OFICIALES confirmados directo del portal de SHEIN (texto exacto visto
# en la pantalla de edicion de un producto real):
#   "Imagenes de detalles hasta 11, proporcion entre 3:4 y 1:1, con un tamano de
#    pixeles de 900px-2200px; la imagen cuadrada debe ser de 900px*900px a
#    2200px*2200px; la imagen de bloques de color debe ser de 80px*80px."
# La "imagen principal" (type=1) es en realidad el primer slot de la MISMA columna
# "Imagenes de detalles" -- comparte el mismo requisito 900-2200px, no es un
# requisito aparte (el numero 1340x1785 encontrado antes en una guia externa
# NO aplicaba). Se usa c_fit (no recorta, solo ajusta tamano preservando
# proporcion) para type=1/2, y c_fill (fuerza cuadrado) solo para type=5.

def _cloudinary_ajustar_detalle(url_imagen: str) -> str:
    """Imagen principal (type=1) y de detalle (type=2): RECTANGULAR vertical 3:4 (1500x2000, dentro del rango 900-2200px oficial). SHEIN pidio
    dejar de mandar fotos cuadradas. No se recorta: la foto entera queda centrada y el sobrante se rellena con blanco (las fotos del catalogo
    ya van sobre fondo blanco, asi que no se nota)."""
    marcador = "/image/upload/"
    if marcador not in url_imagen:
        return url_imagen
    from routers.imgmk import url_mk
    return url_mk("sh_det", url_imagen, url_imagen.replace(marcador, f"{marcador}c_pad,b_white,w_1500,h_2000/", 1))


def _cloudinary_ajustar_cuadrada(url_imagen: str) -> str:
    """Imagen cuadrada (type=5): SHEIN exige que sea cuadrada, 900x900 a 2200x2200px."""
    marcador = "/image/upload/"
    if marcador not in url_imagen:
        return url_imagen
    from routers.imgmk import url_mk
    return url_mk("sh_sq", url_imagen, url_imagen.replace(marcador, f"{marcador}c_fill,g_auto,w_1500,h_1500/", 1))


@router.get("/mis-productos")
def mis_productos(page: int = 1):
    """Productos ya publicados en esta tienda (para ver como quedo configurado un modelo real)."""
    try:
        return shein_post("/open-api/openapi-business-backend/product/query", {"pageNum": page, "pageSize": 50})
    except HTTPException as e:
        return {"ok": False, "error": e.detail}


@router.get("/producto/{spu_name}")
def detalle_producto(spu_name: str, language: str = "es"):
    """
    Detalle completo (spu/skc/sku + atributos) de un producto ya publicado, por su spuName.
    Prueba snake_case y camelCase para los nombres de campo -- la API de SHEIN no es
    consistente entre endpoints (unos usan pageNum, otros product_type_id_list).
    """
    variantes = [
        {"language_list": [language], "spu_name": spu_name},
        {"languageList": [language], "spuName": spu_name},
        {"language_list": [language], "spuName": spu_name},
        {"languageList": [language], "spu_name": spu_name},
    ]
    resultados = []
    for v in variantes:
        try:
            resp = shein_post("/open-api/goods/spu-info", v)
        except HTTPException as e:
            resp = {"error": e.detail}
        resultados.append({"body_enviado": v, "respuesta": resp})
        if resp.get("code") in (0, "0"):
            return {"variante_exitosa": v, "respuesta": resp}
    return {"ok": False, "ninguna_variante_funciono": True, "intentos": resultados}


# ─── Stock del ERP (mismo patrón que mercadolibre.py) ───────────────────────

def _norm_sku(sku: str) -> str:
    s = (sku or "").upper().strip()
    s = s.replace("Ñ", "N").replace("ñ", "N")
    partes = s.split("-")
    if partes:
        partes[-1] = partes[-1].replace(".", "_")
    return "-".join(partes)


def _stock_erp() -> dict:
    """SKU normalizado -> cantidad total, igual que en mercadolibre.py."""
    rows = supabase_get_all("inventario?select=variante_id,cantidad")
    por_variante: dict = {}
    for r in rows:
        vid = r.get("variante_id")
        if vid:
            por_variante[vid] = por_variante.get(vid, 0) + (r.get("cantidad") or 0)

    variantes = supabase_get_all("variantes?activa=eq.true&select=id,sku,color,talla")
    stock = {}
    for v in variantes:
        if not v.get("sku"):
            continue
        qty = por_variante.get(v["id"], 0)
        stock[_norm_sku(v["sku"])] = qty
    return stock


# ─── SKUs ya publicados en SHEIN ────────────────────────────────────────────
# Al publicar mandamos supplier_sku = nuestro SKU del ERP (sku_code lo asigna
# SHEIN). /product/query es rapido pero SOLO devuelve el skuCode opaco de
# SHEIN (ej. "I845m8bpegk8") -- NO trae supplierSku, asi que nunca podia
# emparejar contra el SKU del ERP (bug real, confirmado inspeccionando la
# respuesta cruda). El unico endpoint que expone el mapeo supplierSku<->skuCode
# es /goods/spu-info, y SOLO funciona para SPUs ya APROBADOS por SHEIN (para
# los "pendientes de revision" da error "unable to obtain skc information") --
# tambien confirmado: la documentacion de change-inventory dice explicitamente
# que solo se puede modificar inventario de SKUs aprobados. Por eso hay que
# consultar spu-info por cada SPU unico antes de poder sincronizar.

def _spu_info(spu_name: str) -> dict | None:
    """Detalle completo de un SPU (solo funciona si ya fue aprobado por SHEIN).
    Body confirmado contra la API real: languageList/spuName (camelCase)."""
    try:
        resp = shein_post("/open-api/goods/spu-info", {"languageList": ["es"], "spuName": spu_name})
    except HTTPException:
        return None
    if resp.get("code") not in (0, "0"):
        return None
    return resp.get("info") or {}


def _skus_shein() -> list:
    """Devuelve [{"skuCode","supplierSku","skcName","spuName"}] de todos los
    SKUs publicados en SHEIN, consultando spu-info por cada SPU unico (con
    pacing para no saturar el limite de velocidad, mismo motivo que en la
    subida de imagenes)."""
    spu_names = set()
    page = 1
    while True:
        try:
            # Ruta y nombres de parametro (camelCase) confirmados en el SDK oficial --
            # este endpoint vive en el modulo "openapi-business-backend", no en "goods".
            resp = shein_post("/open-api/openapi-business-backend/product/query", {"pageNum": page, "pageSize": 100})
        except HTTPException:
            break
        info = resp.get("info", {}) or {}
        # Forma real confirmada contra el sandbox: info.data = [{"skcName","skuCodeList","spuName"}, ...]
        items = info.get("data") or []
        if not items:
            break
        for prod in items:
            nombre_spu = prod.get("spuName")
            if nombre_spu:
                spu_names.add(nombre_spu)
        if len(items) < 100:
            break
        page += 1
        if page > 50:  # tope de seguridad
            break

    resultado = []
    for spu_name in spu_names:
        detalle = _spu_info(spu_name)
        time.sleep(0.5)
        if not detalle:
            continue
        for skc in detalle.get("skcInfoList") or []:
            for sku in skc.get("skuInfoList") or []:
                supplier_sku = sku.get("supplierSku") or ""
                sku_code = sku.get("skuCode") or ""
                if supplier_sku and sku_code:
                    resultado.append({
                        "skuCode": sku_code, "supplierSku": supplier_sku,
                        "skcName": skc.get("skcName"), "spuName": spu_name,
                    })
    return resultado


_SKUS_SNAP_CLAVE = "shein_skus_snapshot"
_SKUS_SNAP_VIGENCIA = 12 * 3600   # 12 h


def _skus_cache_set(resultado: list):
    """Guarda la lista de SKUs publicados en memoria y en la base: escanear SHEIN tarda minutos y la memoria se pierde en cada deploy."""
    cache_set("shein_skus_publicados", resultado, ttl=3600)
    try:
        valor = json.dumps({"ts": time.time(), "items": resultado})
        if supabase_get(f"configuracion?clave=eq.{_SKUS_SNAP_CLAVE}&select=clave"):
            supabase_patch(f"configuracion?clave=eq.{_SKUS_SNAP_CLAVE}", {"valor": valor})
        else:
            supabase_post("configuracion", {"clave": _SKUS_SNAP_CLAVE, "valor": valor})
    except Exception as e:
        print(f"[shein] no se pudo guardar la lista de SKUs en la base: {e}")


def _skus_cache_get():
    """Lista de SKUs publicados: de memoria, o de la última lectura guardada en la base (si tiene menos de 12 h); None si toca escanear."""
    hit = cache_get("shein_skus_publicados")
    if hit is not None:
        return hit
    try:
        filas = supabase_get(f"configuracion?clave=eq.{_SKUS_SNAP_CLAVE}&select=valor")
        if filas:
            d = json.loads(filas[0]["valor"])
            if time.time() - d["ts"] < _SKUS_SNAP_VIGENCIA:
                cache_set("shein_skus_publicados", d["items"], ttl=3600)
                return d["items"]
    except Exception:
        pass
    return None


def _skus_shein_cached() -> list:
    """_skus_shein() tarda varios minutos (spu-info por cada SPU historico) --
    se cachea para que el listado de "productos sin publicar" y el sync de
    inventario no tengan que recorrer todo de nuevo en cada llamada."""
    cached = _skus_cache_get()
    if cached is not None:
        return cached
    resultado = _skus_shein()
    _skus_cache_set(resultado)
    return resultado


def _hacer_escaneo_skus_shein():
    """Corre _skus_shein() (varios minutos) en background: GET /catalogo-sin-publicar
    no puede esperarlo directamente porque excede el limite de gateway de Railway (5 min,
    confirmado con un 502 real). Se marca "escaneando" mientras corre para no lanzar
    el mismo escaneo dos veces si el panel pregunta de nuevo antes de que termine."""
    try:
        resultado = _skus_shein()
        _skus_cache_set(resultado)
    finally:
        cache_set("shein_skus_escaneando", None, ttl=1)


@router.get("/publicaciones")
def publicaciones():
    """Lista COMPLETA de lo publicado en SHEIN (a diferencia de /mis-productos,
    que solo trae la primera página de 50 vía product/query) -- y ya cruzada
    contra el ERP para mostrar el nombre real del modelo en vez del SKC opaco
    de SHEIN (ej. "I845m8bpegk8"), usando el mismo mapeo supplierSku<->skuCode
    que ya usa la sincronización de stock. Mismo patrón de cache/background
    que /catalogo-sin-publicar: si el cache está frío, dispara el escaneo (que
    tarda varios minutos) y responde escaneando=true para que el panel reintente."""
    publicados = _skus_cache_get()
    if publicados is None:
        if not cache_get("shein_skus_escaneando"):
            cache_set("shein_skus_escaneando", True, ttl=600)
            import threading
            threading.Thread(target=_hacer_escaneo_skus_shein, daemon=True).start()
        return {"escaneando": True}

    variantes = supabase_get_all("variantes?activa=eq.true&select=sku,color,talla,producto_id")
    productos = {p["id"]: p for p in supabase_get_all("productos?select=id,nombre,sku_interno")}
    variante_por_sku_norm = {_norm_sku(v["sku"]): v for v in variantes if v.get("sku")}

    grupos: dict = {}
    for item in publicados:
        clave = (item.get("spuName"), item.get("skcName"))
        grupo = grupos.setdefault(clave, {"spuName": item.get("spuName"), "skcName": item.get("skcName"), "skus": []})
        variante = variante_por_sku_norm.get(_norm_sku(item.get("supplierSku")))
        producto = productos.get(variante["producto_id"]) if variante else None
        grupo["skus"].append({
            "skuCode":     item.get("skuCode"),
            "supplierSku": item.get("supplierSku"),
            "color":       variante.get("color") if variante else None,
            "talla":       variante.get("talla") if variante else None,
            "nombre":      producto.get("nombre") if producto else None,
            "sku_interno": producto.get("sku_interno") if producto else None,
        })

    resultado = list(grupos.values())
    for g in resultado:
        g["nombre_erp"]   = next((s["nombre"] for s in g["skus"] if s["nombre"]), None)
        g["sku_interno"]  = next((s["sku_interno"] for s in g["skus"] if s["sku_interno"]), None)
        g["sin_match"]    = all(not s["nombre"] for s in g["skus"])
    resultado.sort(key=lambda g: (g["sin_match"], g["nombre_erp"] or g["spuName"] or ""))
    return {"total_skc": len(resultado), "total_skus": len(publicados), "grupos": resultado}


# ─── Publicación masiva (mismo patron que /ml/publicar-catalogo) ───────────

def _productos_sin_publicar_shein() -> list:
    """Productos activos del ERP cuyo SKU no aparece en ningun supplierSku ya
    publicado en SHEIN todavia (mismo criterio que _productos_sin_publicar en
    mercadolibre.py: el sku_interno es el SKU completo menos color y talla).

    OJO: la API de SHEIN solo permite ver productos ya APROBADOS (nada
    "pendiente de revision" -- confirmado con SHEIN, no es un bug nuestro).
    Por eso, ademas del escaneo de SKUs aprobados, se excluye tambien
    cualquier producto con un registro exitoso en `shein_publicaciones`
    (nuestro propio historial local) -- si no, cada corrida de "publicar
    catalogo completo" volveria a mandar duplicados de todo lo que sigue
    en cola de revision desde la corrida anterior.

    Cacheado 30 min -- el panel hace poll de esta función cada 90s para el
    badge de notificación (catalogo-sin-publicar), sin importar la sección
    que se esté viendo, y sin caché volvía a jalar el catálogo completo de
    Supabase en cada ciclo (ver el mismo fix en walmart._variantes_publicables)."""
    cached = cache_get("shein_productos_sin_publicar")
    if cached is not None:
        return cached
    productos = supabase_get_all("productos?activo=eq.true&select=id,sku_interno,nombre,categoria,precio_menudeo,precio_mayoreo6")
    # Modelos de uso interno (lotes "OFERTA250", "OFERTA200", etc.) no se publican
    # en marketplaces externos, solo existen para uso interno del ERP.
    productos = [p for p in productos if not (p.get("nombre") or "").strip().lower().startswith("oferta")
                 and not (p.get("sku_interno") or "").strip().lower().startswith("oferta")]
    publicados_norm = set()
    for item in _skus_shein_cached():
        sku = _norm_sku(item.get("supplierSku") or "")
        partes = sku.split("-")
        if len(partes) >= 3:
            publicados_norm.add("-".join(partes[:-2]))

    ya_enviados_ids = {
        r["producto_id"] for r in supabase_get_all("shein_publicaciones?exito=eq.true&select=producto_id")
    }

    sin_publicar = []
    for p in productos:
        sku_interno = (p.get("sku_interno") or "").strip()
        if not sku_interno:
            continue
        if _norm_sku(sku_interno) in publicados_norm:
            continue
        if p["id"] in ya_enviados_ids:
            continue
        sin_publicar.append(p)
    cache_set("shein_productos_sin_publicar", sin_publicar, ttl=1800)
    return sin_publicar


@router.get("/catalogo-sin-publicar")
def catalogo_sin_publicar_shein(background_tasks: BackgroundTasks):
    """Lista de productos del ERP sin publicar en SHEIN, con el conteo de fotos
    por color (SHEIN exige al menos foto principal+cuadrada, usamos 1 como
    minimo de referencia -- a diferencia de ML no requerimos 3).
    Si la cache de SKUs publicados esta fria (recien desplegado o expiro el TTL),
    dispara el escaneo en background y responde de inmediato con "escaneando":true
    en vez de bloquear la request -- el escaneo completo puede tardar varios
    minutos y Railway corta las requests a los 5 min."""
    if _skus_cache_get() is None:
        if not cache_get("shein_skus_escaneando"):
            cache_set("shein_skus_escaneando", True, ttl=600)
            background_tasks.add_task(_hacer_escaneo_skus_shein)
        return {"escaneando": True, "total": 0, "listos": 0, "productos": []}

    productos = _productos_sin_publicar_shein()
    if not productos:
        return {"total": 0, "productos": []}

    # Mismo motivo que _productos_sin_publicar_shein: este endpoint se poll-ea
    # cada 90s desde el panel para el badge de notificación, y sin caché volvía
    # a jalar las variantes (con fotos incluidas) de Supabase en cada ciclo.
    ids_str = ",".join(p["id"] for p in productos)
    ck_variantes = "shein_variantes_sin_publicar"
    variantes = cache_get(ck_variantes)
    if variantes is None:
        variantes = supabase_get_all(f"variantes?producto_id=in.({ids_str})&activa=eq.true&select=producto_id,color,imagenes,foto_url")
        cache_set(ck_variantes, variantes, ttl=1800)

    fotos_por_color: dict = {}
    for v in variantes:
        pid = v.get("producto_id")
        if not pid:
            continue
        color = v.get("color") or "Sin color"
        fotos = list(v.get("imagenes") or [])
        if not fotos and v.get("foto_url"):
            fotos = [v["foto_url"]]
        key = (pid, color)
        fotos_por_color.setdefault(key, set()).update(u for u in fotos if u)

    conteos_por_producto: dict = {}
    for (pid, color), fotos in fotos_por_color.items():
        conteos_por_producto.setdefault(pid, []).append(len(fotos))

    resultado = []
    for p in productos:
        conteos = conteos_por_producto.get(p["id"], [0])
        min_fotos = min(conteos) if conteos else 0
        precio_menudeo = float(p.get("precio_menudeo") or 0)
        precio_mayoreo6 = p.get("precio_mayoreo6")
        precio_sugerido = float(precio_mayoreo6) if precio_mayoreo6 else round(precio_menudeo - 70, 2)
        resultado.append({
            "id": p["id"], "sku_interno": p.get("sku_interno"), "nombre": p.get("nombre"),
            "categoria": p.get("categoria"), "num_colores": len(conteos),
            "num_fotos": min_fotos, "listo": min_fotos >= 1,
            "precio_sugerido": precio_sugerido,
        })
    resultado.sort(key=lambda p: (not p["listo"], -p["num_fotos"]))

    return {
        "total": len(resultado),
        "listos": sum(1 for p in resultado if p["listo"]),
        "productos": resultado,
    }


def _hacer_publicar_catalogo_shein(producto_ids: list, producto_overrides: dict = None):
    """producto_overrides (opcional): {producto_id: {"precio": 220, "titulo": "..."}}
    -- precio/titulo editados a mano por producto en el panel antes de publicar."""
    producto_overrides = producto_overrides or {}
    pendientes = _productos_sin_publicar_shein()
    if producto_ids:
        ids_set = set(producto_ids)
        productos = [p for p in pendientes if p["id"] in ids_set]
    else:
        productos = pendientes

    resumen = {"ts": time.time(), "total_productos": len(productos), "publicados": 0, "con_error": 0, "detalle": [], "en_progreso": True}
    # Guardar el resumen DESPUES DE CADA PRODUCTO (no solo al final): si el proceso
    # se cae a la mitad (redeploy de Railway, reinicio, etc.) el log en cache ya
    # tiene registrado hasta donde se alcanzo a publicar -- antes se perdia TODO
    # el avance porque el cache_set solo corria una vez, al terminar el for.
    cache_set("shein_publicar_catalogo_log", resumen, ttl=3600)
    cache_set("shein_publicar_catalogo_cancelar", False, ttl=21600)  # limpiar cancelacion de una corrida anterior
    for p in productos:
        if cache_get("shein_publicar_catalogo_cancelar"):
            resumen["detalle"].append({"cancelado": True, "nota": "Publicacion masiva cancelada por el usuario"})
            break
        over = producto_overrides.get(p["id"]) or {}
        try:
            res = publicar_producto({
                "producto_id":  p["id"],
                "solo_preview": False,
                "precio":       over.get("precio") or None,
                "nombre":       over.get("titulo") or None,
                "_origen":      "masiva",
            })
            ok = res.get("info", {}).get("success") is True
            if ok:
                resumen["publicados"] += 1
            else:
                resumen["con_error"] += 1
            item_detalle = {
                "sku_interno": p.get("sku_interno"), "nombre": p.get("nombre"),
                "exito": ok, "advertencias_fotos": res.get("_advertencias_fotos") or [],
            }
            if not ok:
                # SHEIN respondio sin exito pero sin lanzar excepcion (distinto a
                # HTTPException de abajo) -- antes esto se guardaba sin motivo,
                # dejando el fallo sin explicacion en el log.
                item_detalle["error"] = res.get("msg") or res.get("info") or "SHEIN respondio sin exito, sin detalle adicional"
            resumen["detalle"].append(item_detalle)
        except HTTPException as e:
            resumen["con_error"] += 1
            resumen["detalle"].append({"sku_interno": p.get("sku_interno"), "nombre": p.get("nombre"), "error": e.detail})
        except Exception as e:
            resumen["con_error"] += 1
            resumen["detalle"].append({"sku_interno": p.get("sku_interno"), "nombre": p.get("nombre"), "error": str(e)})
        cache_set("shein_publicar_catalogo_log", resumen, ttl=3600)
        # Pausa entre modelos -- cada uno ya sube varias fotos con su propio
        # pacing, esto solo evita encimar el arranque de un modelo con el cierre
        # de subida de imagenes del anterior.
        time.sleep(1.5)
    resumen["en_progreso"] = False
    cache_set("shein_publicar_catalogo_log", resumen, ttl=3600)
    cache_set("shein_skus_publicados", None, ttl=1)  # invalidar cache: hay productos nuevos publicados


@router.post("/publicar-catalogo")
def publicar_catalogo_shein(body: dict, background_tasks: BackgroundTasks):
    """
    Publica en SHEIN todos los productos activos del ERP que todavia no tienen
    ninguna publicacion. Se ejecuta en background (una publicacion completa por
    producto, con varias subidas de foto cada una).
    Body: { "producto_ids": ["uuid", ...] (opcional, si no se manda son todos los pendientes),
            "producto_overrides": {"uuid": {"precio": 220, "titulo": "..."}} (opcional,
            precio/titulo editados a mano por producto) }
    """
    producto_ids       = body.get("producto_ids") or None
    producto_overrides = body.get("producto_overrides") or {}
    # No se cuenta aquí lo pendiente: si la lista de SKUs de SHEIN está fría, escanearla tarda minutos y la petición se caía con error
    background_tasks.add_task(_hacer_publicar_catalogo_shein, producto_ids, producto_overrides)
    return {"message": "Publicacion masiva iniciada. Consulta /shein/publicar-catalogo/log en unos minutos."}


@router.get("/publicar-catalogo/log")
def publicar_catalogo_log_shein():
    log = cache_get("shein_publicar_catalogo_log")
    if not log:
        return {"message": "Todavia no hay resultados. ¿Ya iniciaste la publicacion masiva?"}
    return log


@router.post("/publicar-catalogo/cancelar")
def cancelar_publicar_catalogo_shein():
    """Detiene la publicacion masiva en curso antes del siguiente producto (no
    interrumpe a medias una publicacion ya en marcha, para no dejar un producto
    a medio subir). Antes la unica forma de detenerla era forzar un redeploy."""
    cache_set("shein_publicar_catalogo_cancelar", True, ttl=21600)
    return {"ok": True, "message": "Se cancelara antes de procesar el siguiente producto pendiente."}


# ─── Sincronización de inventario (change-inventory, modelo semi-managed) ──

@router.post("/sync")
def sincronizar_inventario(background_tasks: BackgroundTasks):
    """Actualiza el stock en SHEIN de todas las variantes ya publicadas. Corre en background."""
    background_tasks.add_task(_hacer_sync)
    return {"message": "Sincronizacion iniciada. Consulta /shein/sync/log en ~30s"}


def _hacer_sync():
    try:
        publicadas = _skus_shein_cached()
        if not publicadas:
            cache_set("shein_sync_log", {"ts": time.time(), "error": "Sin SKUs publicados en SHEIN todavia"}, ttl=3600)
            return

        stock_erp = _stock_erp()
        warehouse_code = _default_warehouse_code()
        sin_match, errores, actualizados = [], [], []

        # Campos reales confirmados contra la documentacion oficial (Update
        # merchant inventory API v1, open.sheincorp.com/documents/apidoc/detail/3001692):
        # "skuCode" (string) y "warehouseCode" (string) -- NO "skuCodeList"/
        # "warehouseCodeList" (listas). Mandar listas ahi hacia que SHEIN
        # reportara "SKU cannot be empty" en el 100% de las llamadas, porque
        # nunca encontraba el campo "skuCode" que en realidad espera.
        # Tambien confirmado: hasta 100 SKUs por llamada (antes se mandaba
        # uno por request, 941 llamadas para sincronizar todo el catalogo).
        requests_pendientes = []
        for item in publicadas:
            sku_code = item["skuCode"]
            sku_norm = _norm_sku(item["supplierSku"])
            if sku_norm not in stock_erp:
                sin_match.append({"skuCode": sku_code, "supplierSku": item["supplierSku"]})
                continue
            req = {"skuCode": sku_code, "saleInventory": stock_erp[sku_norm]}
            if warehouse_code:
                req["warehouseCode"] = warehouse_code
            requests_pendientes.append(req)

        for i in range(0, len(requests_pendientes), 100):
            lote = requests_pendientes[i:i + 100]
            try:
                resp = shein_post("/open-api/gsp/goods/change-inventory",
                                   {"updateSkuInventoryQuantityRequests": lote})
                info = resp.get("info") or {}
                fallidos = {f.get("skuCode"): f for f in (info.get("failedList") or [])}
                for r in lote:
                    sc = r["skuCode"]
                    if sc in fallidos:
                        errores.append({"skuCode": sc, "error": fallidos[sc]})
                    else:
                        actualizados.append({"skuCode": sc, "inventoryNum": r["saleInventory"]})
            except HTTPException as e:
                for r in lote:
                    errores.append({"skuCode": r["skuCode"], "error": e.detail})
            time.sleep(0.4)  # pacing entre lotes -- mismo motivo que en la subida de imagenes

        cache_set("shein_sync_log", {
            "ts":           time.time(),
            "actualizados": len(actualizados),
            "sin_match":    len(sin_match),
            "errores":      len(errores),
            "detalle_sin_match": sin_match[:20],
            "detalle_errores":   errores[:20],
        }, ttl=3600)
    except Exception as e:
        cache_set("shein_sync_log", {"ts": time.time(), "error": str(e)}, ttl=3600)


@router.get("/sync/log")
def ver_log_sync():
    log = cache_get("shein_sync_log")
    if not log:
        return {"message": "No hay sincronizaciones recientes"}
    return log


# ─── Publicar productos ──────────────────────────────────────────────────────
# Esquema real confirmado contra la documentacion oficial de SHEIN (Postman
# collection oficial) + contra un producto real ya publicado en esta tienda
# (via /shein/producto/{spu_name}). Puntos clave:
#   - site_list (no "publish_site"): [{"main_site":"shein","sub_site_list":["shein-mx"]}]
#   - SKC.image_info = {"image_info_list":[{"image_sort","image_type"(1/2/5/6),"image_url"}]}
#   - SKC.sale_attribute (objeto) = color; SKU.sale_attribute_list (lista) = talla
#   - SKU.supplier_sku = nuestro SKU del ERP; SKU.sku_code se deja "" (lo asigna SHEIN)
#   - product_attribute_list puede ir vacio: attribute_status=3 es lo obligatorio,
#     todo lo visto en /shein/attribute-template para tacones era status=2 (opcional)

SITE_ABBR = "shein-mx"
MONEDA    = "MXN"

# categoria ERP -> (category_id, product_type_id) de SHEIN, descubiertos en
# /shein/category-tree (arbol real de esta tienda, "Zapatos de Mujer")
_CATEGORY_SHEIN = {
    "tacones":     (1750, 1690),  # Zapatos de tacón de mujer
    "sandalias":   (1751, 76),    # Sandalias de tacón para mujer
    "botas":       (1748, 77),    # Botas y Botines de Mujer
    "botines":     (1748, 77),    # Botas y Botines de Mujer
    "flats":       (1881, 83),    # Bailarinas de mujer
    "plataformas": (1749, 1689),  # Cuñas & plataformas de mujer
    "tenis":       (2863, 798),   # Zapatillas de deporte para mujer
}
_CATEGORY_SHEIN_DEFAULT = _CATEGORY_SHEIN["tacones"]

# attribute_id fijos de SHEIN para calzado (confirmados iguales en varias
# categorias de "Zapatos de Mujer"): 27=Color (SKC), 87=Talla (SKU)
_ATTR_COLOR = 27
_ATTR_TALLA = 87


def _default_language_cached(category_id: int) -> str:
    """
    Idioma por defecto de la tienda para esta categoria -- el titulo/descripcion
    multi-idioma DEBEN incluir una entrada en este idioma o SHEIN rechaza el
    publish con "el titulo no puede estar vacio", aunque se haya mandado texto
    en otro idioma (confirmado empiricamente contra el sandbox).
    """
    key = f"shein_default_lang_{category_id}"
    cached = cache_get(key)
    if cached is not None:
        return cached
    try:
        resp = shein_post("/open-api/goods/query-publish-fill-in-standard", {"category_id": category_id})
        idioma = (resp.get("info") or {}).get("default_language") or "es"
    except Exception:
        idioma = "es"
    cache_set(key, idioma, ttl=3600)
    return idioma


def _attribute_template_cached(product_type_id: int) -> list:
    """Plantilla de atributos de una categoria, cacheada 1h (cambia poco)."""
    key = f"shein_attrtpl_{product_type_id}"
    cached = cache_get(key)
    if cached is not None:
        return cached
    resp = shein_post("/open-api/goods/query-attribute-template", {"product_type_id_list": [product_type_id]})
    data = (resp.get("info") or {}).get("data") or []
    infos = data[0].get("attribute_infos", []) if data else []
    cache_set(key, infos, ttl=3600)
    return infos


def _buscar_attribute_value_id(product_type_id: int, attribute_id: int, texto: str) -> int | None:
    """Busca el attribute_value_id cuyo texto coincide (exacto o parcial) con `texto`."""
    if not texto:
        return None
    texto_norm = texto.strip().lower()
    infos = _attribute_template_cached(product_type_id)
    for a in infos:
        if a.get("attribute_id") != attribute_id:
            continue
        valores = a.get("attribute_value_info_list") or []
        # 1) coincidencia exacta
        for v in valores:
            if (v.get("attribute_value") or "").strip().lower() == texto_norm:
                return v.get("attribute_value_id")
        # 2) coincidencia parcial (por si el texto del ERP trae variaciones)
        for v in valores:
            val = (v.get("attribute_value") or "").strip().lower()
            if val and (val in texto_norm or texto_norm in val):
                return v.get("attribute_value_id")
    return None


def _atributos_obligatorios(product_type_id: int) -> list:
    """Atributos de plantilla que SHEIN marca como obligatorios
    (attribute_status=3) para esta categoria. Antes se mandaba
    product_attribute_list SIEMPRE vacio, asumiendo (confirmado en tacones)
    que ninguna categoria de calzado tenia atributos obligatorios -- pero
    "tenis" si trae uno ("Caracteristicas del Producto"), y sin el, SHEIN
    rechaza el publish con "[product attributes] <nombre>: se requiere el
    atributo de plantilla debajo de tipo". Se usa el primer valor disponible,
    preferentemente uno literal "Ninguno"/"None" -- las plantillas de SHEIN a
    veces son genericas de otras categorias (ej. tenis trae opciones de
    wifi/bluetooth que no aplican a calzado)."""
    infos = _attribute_template_cached(product_type_id)
    resultado = []
    for a in infos:
        if a.get("attribute_status") != 3:
            continue
        valores = a.get("attribute_value_info_list") or []
        if not valores:
            continue
        elegido = next(
            (v for v in valores if (v.get("attribute_value") or "").strip().lower() in ("ninguno", "none")),
            valores[0],
        )
        # attribute_input_num > 1 en la plantilla (ej. 10 en "tenis") sugiere que
        # SHEIN espera una lista de valores, no un solo attribute_value_id -- se
        # mandan ambas formas (valor unico + lista de un elemento) porque la
        # documentacion no deja claro cual usa el endpoint publishOrEdit, y un
        # campo extra que SHEIN no lea se ignora sin romper el request.
        resultado.append({
            "attribute_id": a["attribute_id"],
            "attribute_value_id": elegido["attribute_value_id"],
            "attribute_value_id_list": [elegido["attribute_value_id"]],
        })
    return resultado


def _talla_a_attribute_value_id(product_type_id: int, talla: str) -> int | None:
    """SHEIN espera la talla como 'MX{numero}', ej. talla '22.5' -> 'MX22.5'."""
    talla_limpia = (talla or "").replace("_", ".").strip()
    if not talla_limpia:
        return None
    return _buscar_attribute_value_id(product_type_id, _ATTR_TALLA, f"MX{talla_limpia}")


# Sinónimos: el ERP usa terminos coloquiales que SHEIN no siempre tiene
# igual (ej. "Oro"/"Plata" -- SHEIN usa "Dorado"/"Plateado"). Se prueban
# ANTES de la coincidencia parcial generica para evitar falsos positivos
# (ej. "Oro" -> "Oro rosa" por coincidencia de substring, un color distinto).
_COLOR_SINONIMOS = {
    "oro": "Dorado", "dorado": "Dorado", "oro metalico": "Dorado",
    "plata": "Plateado", "plateado": "Plateado",
    "cafe": "Marrón", "café": "Marrón", "marron": "Marrón", "moka": "Marrón",
    "madera": "Marrón", "cafe charol": "Marrón", "cafe serpiente": "Marrón",
    "vino": "Burdeos", "guinda": "Burdeos", "vino charol": "Burdeos",
    "hueso": "Beis", "nude": "Beis", "capuchino": "Beis",
    "latte": "Beis", "miga": "Beis", "beige": "Beis",
    "tang": "Camel", "tan": "Camel", "cognac": "Camel", "cogñac": "Camel",
    "maquillaje": "Caqui", "natural": "Caqui",
    "inox": "Gris",
    "azul marino": "Azul Marino", "aul marino": "Azul Marino",
    "mezclilla": "Azul Índigo", "denim": "Azul Índigo", "jean": "Azul Índigo",
}


# Sinónimos "aprendidos": los que el usuario confirma/cambia desde el editor
# de colores del panel antes de publicar se guardan en Supabase (tabla
# configuracion, clave shein_color_sinonimos) y tienen PRIORIDAD sobre
# _COLOR_SINONIMOS y la coincidencia parcial -- asi no hay que volver a
# preguntar por el mismo color de la misma categoria. Clave = "{product_type_id}:{color en minusculas}".

def _load_color_sinonimos_aprendidos() -> dict:
    try:
        rows = supabase_get("configuracion?clave=eq.shein_color_sinonimos&select=valor")
        if rows and rows[0].get("valor"):
            return json.loads(rows[0]["valor"])
    except Exception:
        pass
    return {}


def _guardar_color_sinonimo_aprendido(product_type_id: int, color_erp: str, attribute_value_id: int):
    color_norm = (color_erp or "").strip().lower()
    if not color_norm or not attribute_value_id:
        return
    clave = f"{product_type_id}:{color_norm}"
    try:
        actuales = _load_color_sinonimos_aprendidos()
        actuales[clave] = attribute_value_id
        valor = json.dumps(actuales)
        existing = supabase_get("configuracion?clave=eq.shein_color_sinonimos")
        if existing:
            supabase_patch("configuracion?clave=eq.shein_color_sinonimos", {"valor": valor})
        else:
            supabase_post("configuracion", {"clave": "shein_color_sinonimos", "valor": valor})
    except Exception as e:
        print(f"[SHEIN] Error guardando sinonimo de color aprendido: {e}")


# Palabras clave que SIEMPRE mapean al color de SHEIN indicado sin importar
# el resto del nombre (ej. "ORO MEDUSA GRABADO" o "Maquillaje charol" -- cada
# producto trae su propio nombre de color compuesto/unico, a diferencia de
# _COLOR_SINONIMOS que solo matchea el nombre completo exacto). Se compara
# por PALABRA completa (no substring), asi "dorado" no coincide con "doradoso"
# por accidente.
_COLOR_PALABRA_CLAVE = {
    "oro": "Dorado",
    "maquillaje": "Caqui",
}


def _color_a_attribute_value_id(product_type_id: int, color: str, aprendidos: dict = None) -> int | None:
    color_norm = (color or "").strip().lower()
    aprendidos = _load_color_sinonimos_aprendidos() if aprendidos is None else aprendidos
    clave = f"{product_type_id}:{color_norm}"
    if clave in aprendidos:
        return aprendidos[clave]
    if color_norm in _COLOR_SINONIMOS:
        encontrado = _buscar_attribute_value_id(product_type_id, _ATTR_COLOR, _COLOR_SINONIMOS[color_norm])
        if encontrado:
            return encontrado
    palabras = color_norm.split()
    for palabra, shein_color in _COLOR_PALABRA_CLAVE.items():
        if palabra in palabras:
            encontrado = _buscar_attribute_value_id(product_type_id, _ATTR_COLOR, shein_color)
            if encontrado:
                return encontrado
    return _buscar_attribute_value_id(product_type_id, _ATTR_COLOR, color)


# Nuestras descripciones (para la tienda) suelen traer emojis -- SHEIN los
# rechaza de plano en titulo/descripcion ("No se pueden ingresar emoticones").
# Se quitan solo para el payload de SHEIN, el texto original de la tienda no
# se toca.
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"  # simbolos/pictogramas, emoticones, transporte, suplementarios
    "\U00002600-\U000027BF"  # simbolos varios y dingbats
    "\U0001F1E6-\U0001F1FF"  # banderas (pares de indicadores regionales)
    "\U00002190-\U000021FF"  # flechas
    "\U0000FE0F"             # variation selector (emoji presentation)
    "]+",
    flags=re.UNICODE,
)


def _quitar_emojis(texto: str) -> str:
    return _EMOJI_RE.sub("", texto or "").strip()


def _build_spu_payload(producto: dict, variantes: list, stock_map: dict,
                        category_id: int, product_type_id: int, overrides: dict = None) -> tuple[dict, list]:
    """
    Construye el payload real de POST /open-api/goods/product/publishOrEdit.
    SPU = modelo, SKC = color, SKU = color+talla (analogo a producto/variante del ERP).
    Devuelve (payload, advertencias) -- advertencias lista las fotos que no se
    pudieron subir a SHEIN tras reintentar, para que el usuario lo sepa en vez
    de que el producto quede incompleto en silencio.

    overrides (opcional, valores editados por el usuario en el panel antes de
    publicar): {"nombre", "descripcion", "precio", "fotos_excluidas": [urls],
    "color_overrides": {"COLOR_ERP": attribute_value_id}}.
    """
    overrides = overrides or {}
    advertencias: list = []
    nombre = _quitar_emojis((overrides.get("nombre") or producto.get("nombre") or "").strip())
    descripcion = _quitar_emojis((overrides.get("descripcion") or producto.get("descripcion") or "").strip()) or nombre
    fotos_excluidas = set(overrides.get("fotos_excluidas") or [])
    color_overrides = overrides.get("color_overrides") or {}
    aprendidos = _load_color_sinonimos_aprendidos()
    # SHEIN semi-managed: el vendedor solo declara UN precio (lo que SHEIN le
    # paga); SHEIN le pone su propio margen al cliente final. Ese precio es
    # el de mayoreo variado 6+ pares (NO precio_corrida, ni el "costo" del
    # ERP -- ese es el costo de compra al proveedor, no debe mandarse a
    # SHEIN). Si el modelo no tiene precio_mayoreo6 capturado, se calcula
    # como precio_menudeo - $70 (formula indicada por el usuario). El usuario
    # puede sobreescribir este calculo desde el panel antes de publicar.
    precio_override = overrides.get("precio")
    if precio_override:
        precio = float(precio_override)
    else:
        precio_menudeo = float(producto.get("precio_menudeo") or 0)
        precio_mayoreo6 = producto.get("precio_mayoreo6")
        precio = float(precio_mayoreo6) if precio_mayoreo6 else round(precio_menudeo - 70, 2)
    # Ajuste opcional (publicacion masiva): igual que en ML, por si se quiere
    # sumar/aumentar el precio declarado a SHEIN de todo un lote de un jalon.
    ajuste_tipo = overrides.get("ajuste_tipo")
    ajuste_valor = overrides.get("ajuste_valor")
    if ajuste_tipo == "fijo" and ajuste_valor:
        precio = round(precio + float(ajuste_valor), 2)
    elif ajuste_tipo == "porcentaje" and ajuste_valor:
        precio = round(precio * (1 + float(ajuste_valor) / 100), 2)
    sku_modelo = (producto.get("sku_interno") or "").strip()

    # Dimensiones/peso de paquete por defecto para calzado (cm/gramos) -- el ERP
    # no captura esto por modelo; son valores tipicos de caja de zapatos.
    # length/width/height son string (cm); weight es numerico (double, gramos)
    # -- confirmado en la documentacion oficial de publishOrEdit.
    DIM_DEFAULT = {"length": "30.50", "width": "18.00", "height": "10.00", "weight": 400}

    por_color: dict = {}
    for v in variantes:
        color = (v.get("color") or "Unico").strip()
        por_color.setdefault(color, []).append(v)

    multi_skc = len(por_color) > 1

    skc_list = []
    for color, vs in por_color.items():
        fotos = []
        for v in vs:
            fotos.extend(v.get("imagenes") or ([v["foto_url"]] if v.get("foto_url") else []))
        fotos_unicas = [u for u in dict.fromkeys(fotos) if u and u not in fotos_excluidas]

        # Minimo exigido por SKC: 1 imagen principal (type=1) + 1 cuadrada (type=5),
        # ambas generadas de la MISMA foto principal (confirmado que type=5
        # convierte bien desde una foto normal de producto). Si hay mas de un
        # color (SKC), tambien exige 1 imagen de bloque de color (type=6) --
        # esa SI requiere una foto ya cuadrada/aislada (80x80), asi que se
        # intenta pero se omite en silencio si SHEIN la rechaza (fallo
        # conocido, pendiente de generar un recorte cuadrado real).
        image_info_list = []
        foto_principal = fotos_unicas[0] if fotos_unicas else None
        if foto_principal:
            for tipo in [1, 5]:
                # type=1 (principal): 900-2200px, respeta proporcion. type=5 (cuadrada):
                # 900x900 a 2200x2200px, debe ser CUADRADA -- confirmado en el texto
                # oficial del portal de SHEIN.
                foto_ajustada = _cloudinary_ajustar_cuadrada(foto_principal) if tipo == 5 else _cloudinary_ajustar_detalle(foto_principal)
                url_shein, error = _subir_imagen(foto_ajustada, image_type=tipo)
                if url_shein:
                    image_info_list.append({"image_sort": len(image_info_list) + 1, "image_type": tipo, "image_url": url_shein})
                else:
                    # type=1 y type=5 son obligatorios -- SHEIN rechaza el SKC completo sin ellos
                    # ("SKC debe tener solo una imagen cuadrada" es su mensaje tanto para 0 como para >1).
                    # Mejor fallar aqui con el motivo REAL de SHEIN que mandar un payload que se sabe invalido.
                    raise HTTPException(502, f"No se pudo subir la foto principal de '{color}' a SHEIN "
                                              f"(type={tipo}): {error}")
            if multi_skc:
                # Recorte 80x80 via Cloudinary (no procesamiento local) + transform-pic normal
                url_swatch, error = _subir_imagen(_cloudinary_recorte_80x80(foto_principal), image_type=6)
                if url_swatch:
                    image_info_list.append({"image_sort": len(image_info_list) + 1, "image_type": 6, "image_url": url_swatch})
                else:
                    advertencias.append(f"{color}: no se pudo subir la imagen de color (swatch 80x80) -- {error}")
        # Fotos adicionales (distintas a la principal) como "detalle" (type=2): 900-2200px
        for i, url in enumerate(fotos_unicas[1:10], start=2):
            url_shein, error = _subir_imagen(_cloudinary_ajustar_detalle(url), image_type=2)
            if url_shein:
                image_info_list.append({"image_sort": len(image_info_list) + 1, "image_type": 2, "image_url": url_shein})
            else:
                advertencias.append(f"{color}: no se pudo subir la foto #{i} de {len(fotos_unicas)} -- {error}")

        color_value_id = color_overrides.get(color) or _color_a_attribute_value_id(product_type_id, color, aprendidos)
        if not color_value_id:
            raise HTTPException(422, f"No se encontro un color de SHEIN equivalente a '{color}' "
                                      f"para esta categoria. Usa el editor de colores en el panel antes de publicar, "
                                      f"o revisa /shein/colores/{product_type_id}.")
        # Se guarda como aprendido (el usuario ya lo confirmo o lo detecto el auto-match) para no volver a preguntar.
        _guardar_color_sinonimo_aprendido(product_type_id, color, color_value_id)

        sku_list = []
        for v in vs:
            talla = str(v.get("talla") or "")
            talla_value_id = _talla_a_attribute_value_id(product_type_id, talla)
            if not talla_value_id:
                raise HTTPException(422, f"No se encontro la talla 'MX{talla}' en SHEIN para esta categoria "
                                          f"(color {color}). Revisa /shein/attribute-template/{product_type_id} "
                                          f"(attribute_id={_ATTR_TALLA}).")
            sku_list.append({
                "sku_code":            "",
                "supplier_sku":        v.get("sku", ""),
                "mall_state":          1,
                "stop_purchase":       1,
                "sale_attribute_list": [{"attribute_id": _ATTR_TALLA, "attribute_value_id": talla_value_id}] if talla_value_id else [],
                "price_info_list":     [{"base_price": precio, "currency": MONEDA, "sub_site": SITE_ABBR}],
                "stock_info_list":     [{"inventory_num": stock_map.get(v["id"], 0)}],
                # cost_info es un OBJETO singular (no lista) -- confirmado en la
                # documentacion oficial de publishOrEdit. cost_price es string.
                # Mismo "precio" que price_info_list -- es lo que SHEIN le paga
                # al vendedor en el modelo semi-managed, NO el costo de compra
                # al proveedor (ese es interno del ERP y no se manda a SHEIN).
                "cost_info":           {"currency": MONEDA, "cost_price": f"{precio:.2f}"},
                "length": DIM_DEFAULT["length"], "width": DIM_DEFAULT["width"],
                "height": DIM_DEFAULT["height"], "weight": DIM_DEFAULT["weight"],
                "image_info":          None,
            })

        skc_entry = {
            "sale_attribute":    {"attribute_id": _ATTR_COLOR, "attribute_value_id": color_value_id} if color_value_id else None,
            "skc_title":         None,
            "sku_list":          sku_list,
            "shelf_require":     "0",
            "shelf_way":         "1",
            "hope_on_sale_date": None,
            "supplier_code":     sku_modelo,
        }
        if image_info_list:
            skc_entry["image_info"] = {"image_info_list": image_info_list}
        skc_list.append(skc_entry)

    idioma = _default_language_cached(category_id)
    payload = {
        "spu_name":                 "",
        "spu_code":                 None,
        "brand_code":               "",
        "category_id":              category_id,
        "product_type_id":          product_type_id,
        "multi_language_name_list": [{"language": idioma, "name": nombre[:100]}],
        "multi_language_desc_list": [{"language": idioma, "name": descripcion[:4000]}],
        "product_attribute_list":   _atributos_obligatorios(product_type_id),
        "site_list":                [{"main_site": "shein", "sub_site_list": [SITE_ABBR]}],
        "size_attribute_list":      [],
        "sale_attribute_sort_list": [],
        "source_system":            "openapi",
        "suit_flag":                0,
        "supplier_code":            "",
        "image_info":               None,
        "is_spu_pic":               False,
        "sample_info":              None,
        "skc_list":                 skc_list,
    }
    return payload, advertencias


@router.post("/publicar")
def publicar_producto(body: dict):
    """
    Body: { "producto_id": "uuid" } o { "sku_interno": "..." }, opcional "solo_preview": true.
    category_id/product_type_id se resuelven solos desde la categoria del ERP (_CATEGORY_SHEIN).
    """
    producto_id  = (body.get("producto_id") or "").strip()
    sku_interno  = (body.get("sku_interno") or "").strip().upper()
    solo_preview = bool(body.get("solo_preview", False))

    if not producto_id and not sku_interno:
        raise HTTPException(400, "Se requiere producto_id o sku_interno")

    if producto_id:
        prods = supabase_get_all(f"productos?id=eq.{producto_id}&select=*&limit=1")
    else:
        prods = supabase_get_all(f"productos?sku_interno=eq.{sku_interno}&select=*&limit=1")
    if not prods:
        raise HTTPException(404, f"Producto no encontrado (sku={sku_interno or producto_id})")
    producto = prods[0]
    producto_id = producto_id or producto.get("id", "")

    cat_key = (producto.get("categoria") or "").lower().strip()
    category_id, product_type_id = _CATEGORY_SHEIN.get(cat_key, _CATEGORY_SHEIN_DEFAULT)

    variantes = supabase_get_all(f"variantes?producto_id=eq.{producto_id}&activa=eq.true&select=*")
    # opcional: publicar solo algunas variantes (por ejemplo un color nuevo como producto aparte)
    solo_ids = set(body.get("variante_ids") or [])
    if solo_ids:
        variantes = [v for v in variantes if v["id"] in solo_ids]
    if not variantes:
        raise HTTPException(404, "Sin variantes activas para este producto")

    vids_str = ",".join(v["id"] for v in variantes)
    inv_rows = supabase_get_all(f"inventario?variante_id=in.({vids_str})&select=variante_id,cantidad")
    stock_map: dict = {}
    for row in inv_rows:
        vid = row.get("variante_id")
        if vid:
            stock_map[vid] = stock_map.get(vid, 0) + (row.get("cantidad") or 0)

    if solo_preview:
        # En preview no subimos imagenes de verdad (evita gastar cuota de transform-pic);
        # solo se listan las URLs ya alojadas en Cloudinary para que el panel las muestre
        # como miniaturas y el usuario pueda excluir las que no quiera mandar.
        precio_menudeo = float(producto.get("precio_menudeo") or 0)
        precio_mayoreo6 = producto.get("precio_mayoreo6")
        precio_shein = float(precio_mayoreo6) if precio_mayoreo6 else round(precio_menudeo - 70, 2)

        por_color: dict = {}
        for v in variantes:
            color = (v.get("color") or "Unico").strip()
            por_color.setdefault(color, []).append(v)

        aprendidos = _load_color_sinonimos_aprendidos()
        colores_info = []
        for color, vs in por_color.items():
            fotos = []
            for v in vs:
                fotos.extend(v.get("imagenes") or ([v["foto_url"]] if v.get("foto_url") else []))
            fotos_unicas = [u for u in dict.fromkeys(fotos) if u]
            tallas_info = [
                {"talla": v.get("talla"), "sku": v.get("sku"), "stock": stock_map.get(v["id"], 0)}
                for v in vs
            ]
            color_shein_id = _color_a_attribute_value_id(product_type_id, color, aprendidos)
            colores_info.append({"color": color, "fotos": fotos_unicas, "tallas": tallas_info, "color_shein_id": color_shein_id})

        return {
            "producto":         producto.get("nombre"),
            "descripcion":      producto.get("descripcion") or producto.get("nombre"),
            "categoria":        cat_key,
            "category_id":      category_id,
            "product_type_id":  product_type_id,
            "variaciones":      len(variantes),
            "colores":          list({(v.get("color") or "Unico") for v in variantes}),
            "colores_info":     colores_info,
            "precio_menudeo":   precio_menudeo,
            "precio_mayoreo6_capturado": bool(precio_mayoreo6),
            "precio_enviado_a_shein": precio_shein,
        }

    overrides = {
        "nombre":          (body.get("nombre") or "").strip() or None,
        "descripcion":     (body.get("descripcion") or "").strip() or None,
        "precio":          body.get("precio") or None,
        "fotos_excluidas": body.get("fotos_excluidas") or [],
        "color_overrides": body.get("color_overrides") or {},
        "ajuste_tipo":     (body.get("precio_ajuste_tipo") or "").strip() or None,
        "ajuste_valor":    body.get("precio_ajuste_valor") or None,
    }
    payload, advertencias = _build_spu_payload(producto, variantes, stock_map, category_id, product_type_id, overrides)
    resultado = shein_post("/open-api/goods/product/publishOrEdit", payload)
    if advertencias:
        resultado["_advertencias_fotos"] = advertencias

    # Registro PERSISTENTE de que este producto ya se mando a SHEIN. Es indispensable
    # porque la API de SHEIN no expone ningun endpoint para consultar productos
    # "pendientes de revision" (solo aprobados) -- sin este registro propio no hay
    # forma de saber, tras un reinicio o dias despues, que un producto ya se publico
    # y evitar volver a mandarlo duplicado mientras sigue en cola de revision.
    try:
        exito = resultado.get("info", {}).get("success") is True
        supabase_post("shein_publicaciones", {
            "producto_id": producto_id,
            "sku_interno": producto.get("sku_interno"),
            "exito": exito,
            "error": None if exito else json.dumps(resultado)[:2000],
            "spu_name": (payload.get("spu_name") or None),
            "origen": body.get("_origen") or "individual",
        })
    except Exception as e:
        print(f"[shein] No se pudo guardar registro de publicacion (no critico): {e}")

    return resultado

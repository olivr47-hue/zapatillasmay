# -*- coding: utf-8 -*-
"""
Router MercadoLibre — ERP Zapatillas May
Gestiona el token, busca publicaciones y sincroniza inventario.
"""

import threading
import os, json, time, secrets, hashlib, base64, urllib.request, urllib.error, urllib.parse
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, HTTPException, BackgroundTasks, Request
from fastapi.responses import JSONResponse, HTMLResponse, RedirectResponse, Response
from security import limpiar_texto, require_admin, require_staff
from fastapi import Depends
from database import supabase_get_all, supabase_get, supabase_post, supabase_patch, inventario_ajustar
from cache import cache_get, cache_set, cache_invalidate

router = APIRouter(prefix="/ml", tags=["MercadoLibre"])

# ─── Configuración ─────────────────────────────────────────────────────────────
ML_BASE       = "https://api.mercadolibre.com"
ML_USER_ID    = os.getenv("ML_USER_ID", "381682237")
ML_APP_ID     = os.getenv("ML_APP_ID", "")
ML_SECRET     = os.getenv("ML_CLIENT_SECRET", "")
ML_TOKEN_ENV  = os.getenv("ML_ACCESS_TOKEN", "")
ML_REFRESH    = os.getenv("ML_REFRESH_TOKEN", "")

# Catálogos de las 3 publicaciones manuales
CATALOGOS = {
    "MLMU4011297427": "Sandalia tacon con plataforma",
    "MLMU4011417333": "Sandalia plataforma corrida / yute",
    "MLMU4024786106": "Sandalia tacon alto para fiesta",
}

# ─── Token management ──────────────────────────────────────────────────────────

_token_cache = {
    "token":      ML_TOKEN_ENV,
    "expires_at": time.time() + 21600 if ML_TOKEN_ENV else 0,  # asume 6h si viene del env
    "refresh":    ML_REFRESH,
    "error":      None,
}
_TOKEN_CLAVE = "ml_token"      # fila de la tabla `configuracion` donde se guarda el token vigente
_token_db_cargado = False
_token_lock = threading.Lock()


def _token_guardar_db():
    """MercadoLibre rota el refresh_token en cada renovación (el anterior deja de servir). Si solo
    vive en memoria, al reiniciar el servidor se pierde y se vuelve a la variable de entorno, que ya
    quedó vieja. Por eso el token vigente se guarda también en la base. Nunca debe romper nada."""
    try:
        valor = json.dumps({
            "token": _token_cache["token"], "expires_at": _token_cache["expires_at"],
            "refresh": _token_cache.get("refresh") or "",
        })
        existe = supabase_get(f"configuracion?clave=eq.{_TOKEN_CLAVE}&select=clave")
        if existe:
            supabase_patch(f"configuracion?clave=eq.{_TOKEN_CLAVE}", {"valor": valor})
        else:
            supabase_post("configuracion", {"clave": _TOKEN_CLAVE, "valor": valor})
    except Exception as e:
        print(f"[ml] no se pudo guardar el token en la base: {e}")


def _token_cargar_db():
    """Carga una sola vez, al primer uso, el token guardado en la base (si existe)."""
    global _token_db_cargado
    if _token_db_cargado:
        return
    _token_db_cargado = True
    try:
        filas = supabase_get(f"configuracion?clave=eq.{_TOKEN_CLAVE}&select=valor")
        if not filas:
            return
        d = json.loads(filas[0].get("valor") or "{}")
        if d.get("refresh"):
            _token_cache["refresh"] = d["refresh"]
        if d.get("token") and float(d.get("expires_at") or 0) > time.time() + 300:
            _token_cache["token"] = d["token"]
            _token_cache["expires_at"] = float(d["expires_at"])
    except Exception as e:
        print(f"[ml] no se pudo leer el token guardado: {e}")


def _renovar_token() -> bool:
    """Renueva el access_token con el refresh_token. Prueba primero el más reciente (el que se rotó
    en la última renovación) y después el de la variable de entorno. Devuelve True si lo logró."""
    if not (ML_APP_ID and ML_SECRET):
        _token_cache["error"] = "Faltan ML_APP_ID / ML_CLIENT_SECRET en Railway"
        return False
    with _token_lock:
        candidatos = []
        for r in (_token_cache.get("refresh"), ML_REFRESH):
            if r and r not in candidatos:
                candidatos.append(r)
        if not candidatos:
            _token_cache["error"] = "No hay refresh_token: vuelve a autorizar en /ml/auth"
            return False
        ultimo_error = ""
        for refresh in candidatos:
            body = urllib.parse.urlencode({
                "grant_type": "refresh_token", "client_id": ML_APP_ID,
                "client_secret": ML_SECRET, "refresh_token": refresh,
            }).encode()
            req = urllib.request.Request(
                f"{ML_BASE}/oauth/token", data=body, method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    resp = json.loads(r.read())
                _token_cache["token"] = resp["access_token"]
                _token_cache["expires_at"] = time.time() + resp.get("expires_in", 21600)
                if resp.get("refresh_token"):
                    _token_cache["refresh"] = resp["refresh_token"]
                _token_cache["error"] = None
                _token_guardar_db()
                return True
            except urllib.error.HTTPError as e:
                try:
                    ultimo_error = f"{e.code}: {e.read().decode(errors='ignore')[:200]}"
                except Exception:
                    ultimo_error = str(e.code)
            except Exception as e:
                ultimo_error = str(e)
        _token_cache["error"] = f"No se pudo renovar el token de MercadoLibre ({ultimo_error}). Vuelve a autorizar en /ml/auth"
        print(f"[ml] {_token_cache['error']}")
        return False


def get_token() -> str:
    """Devuelve el token vigente; lo renueva si venció (o está por vencer)."""
    _token_cargar_db()
    if _token_cache["token"] and _token_cache["expires_at"] > time.time() + 300:
        return _token_cache["token"]
    _renovar_token()
    return _token_cache["token"] or ML_TOKEN_ENV


def ml_headers():
    return {"Authorization": f"Bearer {get_token()}", "Content-Type": "application/json"}


def _ml_abrir(metodo: str, path: str, data=None):
    """Llamada a la API de ML con tiempo límite (antes no había y una llamada colgada trababa el hilo)
    y UN reintento si ML contesta 401 (token vencido antes de lo previsto): renueva y vuelve a intentar."""
    for intento in (1, 2):
        cuerpo = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(f"{ML_BASE}{path}", data=cuerpo, headers=ml_headers(), method=metodo)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 401 and intento == 1:
                _token_cache["expires_at"] = 0
                if _renovar_token():
                    continue
            raise


def _detalle_error(e: urllib.error.HTTPError) -> str:
    try:
        return json.loads(e.read()).get("message", str(e))
    except Exception:
        return str(e)


def ml_get(path: str):
    try:
        return _ml_abrir("GET", path)
    except urllib.error.HTTPError as e:
        raise HTTPException(status_code=e.code, detail=_detalle_error(e))

def ml_put(path: str, data: dict):
    try:
        return _ml_abrir("PUT", path, data)
    except urllib.error.HTTPError as e:
        try:
            body_err = json.loads(e.read())
        except Exception:
            body_err = {}
        return {"error": body_err.get("message", str(e)), "cause": body_err.get("cause")}

def ml_poner_cantidad(item_id: str, cantidad: int, user_product_id: str = None):
    """Cambia el stock de una publicación. Las publicaciones nuevas (modelo de «producto de usuario») no admiten available_quantity:
    ML contesta 'not updatable for multi warehouse seller' y el stock se manda al almacén del vendedor. Prueba primero lo normal."""
    r = ml_put(f"/items/{item_id}", {"available_quantity": cantidad})
    if not (r and "error" in r and "multi warehouse" in json.dumps(r, default=str)):
        return r
    try:
        up = user_product_id or (_ml_abrir("GET", f"/items/{item_id}?attributes=user_product_id") or {}).get("user_product_id")
        if not up:
            return r
        # ML pide la lista de ubicaciones: se lee la que ya tiene el producto y se cambia solo su cantidad
        version = "0"   # sin ubicaciones cargadas aún
        actual = {}
        try:
            rq = urllib.request.Request(f"{ML_BASE}/user-products/{up}/stock", headers=ml_headers(), method="GET")
            with urllib.request.urlopen(rq, timeout=30) as rs:
                version = rs.headers.get("x-version") or version
                actual = json.loads(rs.read()) or {}
        except urllib.error.HTTPError:
            pass   # 404 «stock-locations not found»
        # ML pide la lista de ubicaciones: se lee la que ya tiene el producto y se cambia solo su cantidad
        locs = [dict(l) for l in (actual.get("locations") or []) if isinstance(l, dict)]
        if not locs:
            # Sin ubicaciones cargadas: se usa el almacén del vendedor (el mismo que tienen las publicaciones que ya muestran stock)
            locs = [{"type": "seller_warehouse", "store_id": os.getenv("ML_STORE_ID", "59968646"),
                     "network_node_id": os.getenv("ML_NETWORK_NODE_ID", "MXP381682237N42D"), "quantity": cantidad}]
        for l in locs:
            if l.get("type", "seller_warehouse") == "seller_warehouse":
                l["quantity"] = cantidad
        # ML rechaza los campos de solo lectura (status, country_id...): se manda solo almacén y cantidad
        locs = [{k: l[k] for k in ("store_id", "network_node_id", "quantity") if k in l} for l in locs]
        h = ml_headers(); h["x-version"] = str(version)
        rq = urllib.request.Request(f"{ML_BASE}/user-products/{up}/stock/type/seller_warehouse",
                                    data=json.dumps({"locations": locs}).encode(), headers=h, method="PUT")
        with urllib.request.urlopen(rq, timeout=30) as rs:
            rs.read()
        return {"ok": True, "via": "seller_warehouse"}
    except urllib.error.HTTPError as e:
        try:
            cuerpo = e.read().decode(errors="ignore")[:300]
        except Exception:
            cuerpo = ""
        return {"error": f"stock almacén {e.code}: {cuerpo}"}
    except Exception as e:
        return {"error": f"stock almacén: {e}"}


def ml_post(path: str, data: dict):
    try:
        return _ml_abrir("POST", path, data)
    except urllib.error.HTTPError as e:
        raise HTTPException(status_code=e.code, detail=_detalle_error(e))

# ─── OAuth — obtener / renovar token ──────────────────────────────────────────

RAILWAY_URL = "https://zapatillasmay-production.up.railway.app"

# Almacén temporal del code_verifier (PKCE) — se limpia tras usarse
_pkce_store: dict = {}

def _make_code_verifier() -> str:
    return secrets.token_urlsafe(64)  # 86 chars URL-safe

def _make_code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


@router.get("/auth", response_class=HTMLResponse)
def auth_inicio():
    """
    Paso 1: Genera la URL de autorización de ML con PKCE y muestra el botón.
    Abre en el navegador: https://zapatillasmay-production.up.railway.app/ml/auth
    """
    if not ML_APP_ID:
        return HTMLResponse("<h2>Falta ML_APP_ID en Railway Variables</h2>", status_code=500)

    verifier   = _make_code_verifier()
    challenge  = _make_code_challenge(verifier)
    state      = secrets.token_hex(16)

    # Guardar verifier ligado al state para recuperarlo en el callback
    _pkce_store[state] = verifier

    redirect_uri = f"{RAILWAY_URL}/ml/callback"
    params = urllib.parse.urlencode({
        "response_type":         "code",
        "client_id":             ML_APP_ID,
        "redirect_uri":          redirect_uri,
        "code_challenge":        challenge,
        "code_challenge_method": "S256",
        "state":                 state,
    })
    url = f"https://auth.mercadolibre.com.mx/authorization?{params}"

    return HTMLResponse(f"""
    <!DOCTYPE html><html><head><meta charset="utf-8">
    <style>body{{font-family:sans-serif;display:flex;align-items:center;justify-content:center;
    height:100vh;margin:0;background:#f5f5f5}}
    .box{{background:white;padding:40px;border-radius:12px;text-align:center;max-width:400px;
    box-shadow:0 4px 20px rgba(0,0,0,.1)}}
    a{{display:inline-block;margin-top:20px;padding:14px 32px;background:#FFE600;
    color:#333;border-radius:8px;text-decoration:none;font-weight:700;font-size:1rem}}</style>
    </head><body><div class="box">
    <h2>Conectar MercadoLibre</h2>
    <p>Haz clic para autorizar el acceso a tu cuenta <strong>ZAPATILLAS MAY</strong></p>
    <a href="{url}">Autorizar con MercadoLibre</a>
    </div></body></html>
    """)


@router.get("/callback")
def auth_callback(code: str = "", state: str = "", error: str = ""):
    """
    Paso 2: ML redirige aquí con el código. Lo intercambiamos por access_token + refresh_token.
    """
    if error:
        return HTMLResponse(f"<h2>Error ML: {error}</h2>", status_code=400)
    if not code:
        return HTMLResponse("<h2>No se recibio codigo de autorizacion</h2>", status_code=400)

    # Recuperar el code_verifier por state
    verifier = _pkce_store.pop(state, "")
    if not verifier:
        return HTMLResponse("<h2>State invalido o expirado. Vuelve a /ml/auth</h2>", status_code=400)

    redirect_uri = f"{RAILWAY_URL}/ml/callback"
    body = urllib.parse.urlencode({
        "grant_type":    "authorization_code",
        "client_id":     ML_APP_ID,
        "client_secret": ML_SECRET,
        "code":          code,
        "redirect_uri":  redirect_uri,
        "code_verifier": verifier,
    }).encode()

    req = urllib.request.Request(
        f"{ML_BASE}/oauth/token", data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            resp = json.loads(r.read())
    except urllib.error.HTTPError as e:
        err = json.loads(e.read())
        return HTMLResponse(f"<h2>Error ML: {err}</h2>", status_code=400)

    access_token  = resp.get("access_token", "")
    refresh_token = resp.get("refresh_token", "")
    expires_in    = resp.get("expires_in", 21600)

    _token_cache["token"]      = access_token
    _token_cache["expires_at"] = time.time() + expires_in
    if refresh_token:
        _token_cache["refresh"] = refresh_token
    _token_cache["error"] = None
    _token_guardar_db()

    cache_invalidate("ml_items")

    return HTMLResponse(f"""
    <!DOCTYPE html><html><head><meta charset="utf-8">
    <style>body{{font-family:sans-serif;display:flex;align-items:center;justify-content:center;
    height:100vh;margin:0;background:#f5f5f5}}
    .box{{background:white;padding:40px;border-radius:12px;text-align:center;max-width:520px;
    box-shadow:0 4px 20px rgba(0,0,0,.1)}}
    .token{{background:#f0f0f0;padding:10px;border-radius:6px;font-family:monospace;
    font-size:.72rem;word-break:break-all;text-align:left;margin:12px 0}}
    .ok{{color:#22c55e;font-size:2rem}}</style>
    </head><body><div class="box">
    <p class="ok">&#10003;</p>
    <h2>Cuenta conectada!</h2>
    <p>Token activo por <strong>{expires_in // 3600}h</strong>. El servidor lo usa automaticamente.</p>
    <p style="font-size:.8rem;color:#888">Guarda en Railway Variables como <code>ML_ACCESS_TOKEN</code>
    para que sobreviva reinicios:</p>
    <div class="token">{access_token}</div>
    {"<p style='font-size:.8rem;color:#888'>Guarda como <code>ML_REFRESH_TOKEN</code>:</p><div class='token'>" + refresh_token + "</div>" if refresh_token else ""}
    <p style="margin-top:24px"><a href="{RAILWAY_URL}/ml/ping"
    style="padding:10px 24px;background:#333;color:white;border-radius:8px;text-decoration:none;font-weight:600">
    Verificar conexion</a></p>
    </div></body></html>
    """)


# ─── Endpoints de diagnóstico ──────────────────────────────────────────────────

@router.get("/ping")
def ping():
    """Verifica que el token funcione y muestra info del vendedor."""
    try:
        info = ml_get(f"/users/{ML_USER_ID}")
        return {
            "ok": True,
            "seller": info.get("nickname"),
            "seller_id": info.get("id"),
            "pais": info.get("country_id"),
            "reputacion": info.get("seller_reputation", {}).get("level_id"),
            "token_expira_en_min": max(0, int((_token_cache["expires_at"] - time.time()) / 60)),
        }
    except HTTPException as e:
        return {"ok": False, "error": e.detail, "token_error": _token_cache.get("error"),
                "tip": "Vuelve a autorizar la cuenta en /ml/auth"}


@router.get("/reputacion")
def reputacion():
    """Reputación del vendedor: nivel, métricas de venta, reclamos y cancelaciones."""
    try:
        info = ml_get(f"/users/{ML_USER_ID}")
        rep  = info.get("seller_reputation", {}) or {}
        metricas = rep.get("metrics", {}) or {}
        return {
            "ok":               True,
            "nickname":         info.get("nickname"),
            "nivel":            rep.get("level_id"),
            "power_seller":     rep.get("power_seller_status"),
            "transacciones":    rep.get("transactions", {}),
            "reclamos": {
                "tasa":     (metricas.get("claims") or {}).get("rate"),
                "total":    (metricas.get("claims") or {}).get("value"),
            },
            "cancelaciones": {
                "tasa":  (metricas.get("cancellations") or {}).get("rate"),
                "total": (metricas.get("cancellations") or {}).get("value"),
            },
            "entregas_tarde": {
                "tasa":  (metricas.get("delayed_handling_time") or {}).get("rate"),
                "total": (metricas.get("delayed_handling_time") or {}).get("value"),
            },
            "ventas_completadas": (metricas.get("sales") or {}).get("completed"),
        }
    except HTTPException as e:
        return {"ok": False, "error": e.detail}


@router.get("/mensajes")
def mensajes(dias: int = 15):
    """
    Mensajes pre/post venta pendientes de responder. Revisa las órdenes recientes
    (mismo criterio que sync-ventas) y para cada una consulta si tiene mensajes
    del comprador sin leer.
    """
    try:
        limite_fecha = datetime.now(timezone.utc) - timedelta(days=dias)
        resp = ml_get(f"/orders/search?seller={ML_USER_ID}&sort=date_desc&limit=50")
        ordenes = resp.get("results", [])
        resultado = []
        for orden in ordenes[:30]:
            pack_id = orden.get("pack_id") or orden.get("id")
            order_id = orden.get("id")
            comprador = orden.get("buyer", {}) or {}
            try:
                pack = ml_get(f"/messages/packs/{pack_id}/sellers/{ML_USER_ID}?tag=post_sale&mark_as_read=false")
            except HTTPException:
                continue
            msgs = pack.get("messages", []) or []
            no_leidos = [m for m in msgs if m.get("from", {}).get("user_id") != int(ML_USER_ID) and not m.get("read")]
            if no_leidos:
                ultimo = no_leidos[-1]
                # Ignorar mensajes viejos que ML nunca actualiza como "leidos"
                # (conversaciones ya cerradas/resueltas hace meses).
                fecha_str = ultimo.get("message_date", {}).get("received")
                if fecha_str:
                    try:
                        fecha_msg = datetime.fromisoformat(fecha_str.replace("Z", "+00:00"))
                        if fecha_msg < limite_fecha:
                            continue
                    except ValueError:
                        pass
                texto = ultimo.get("text") or ultimo.get("message") or ""
                if isinstance(texto, dict):
                    texto = texto.get("plain") or texto.get("original") or ""
                resultado.append({
                    "order_id":      order_id,
                    "comprador":     comprador.get("nickname"),
                    "no_leidos":     len(no_leidos),
                    "ultimo_mensaje": (texto or "")[:200],
                    "fecha":         ultimo.get("message_date", {}).get("received"),
                    "pack_id":       pack_id,
                    "link":          (
                        f"https://www.mercadolibre.com.mx/ventas/nueva/mensajeria/{pack_id}"
                        "?source=ml&callbackWording=Ventas"
                        "&callbackUrl=https%3A%2F%2Fwww.mercadolibre.com.mx%2Fventas%2Fomni%2Flistado"
                    ),
                })
        return {"ok": True, "revisadas": len(ordenes[:30]), "con_pendientes": len(resultado), "mensajes": resultado}
    except HTTPException as e:
        return {"ok": False, "error": e.detail}


# ─── Listar todos los items con su SELLER_SKU ────────────────────────────────

def _get_all_item_ids() -> list:
    """Trae todos los IDs de items del vendedor.
    Usa paginacion por scroll_id (search_type=scan): la paginacion normal por
    offset falla con "Invalid limit and offset values" en cuanto offset+limit
    supera 1000, limite duro de la API de busqueda de MercadoLibre."""
    all_ids = []
    scroll_id = None
    while True:
        path = f"/users/{ML_USER_ID}/items/search?search_type=scan&limit=100"
        if scroll_id:
            path += f"&scroll_id={scroll_id}"
        resp = ml_get(path)
        batch = resp.get("results", [])
        if not batch:
            break
        all_ids.extend(batch)
        scroll_id = resp.get("scroll_id")
        if not scroll_id:
            break
    return all_ids

_ITEMS_LOTE_CACHE: dict = {}   # {ids del lote: (momento, respuesta de ML)}: evita repetir consultas cuando se reintenta

def _get_items_with_sku(all_ids: list) -> list:
    """Devuelve lista de line-items con item_id, variation_id (o None), title, status, qty, seller_sku.
    Publicaciones con variaciones (un solo item_id con varios colores/tallas) generan
    un line-item por variación, ya que el SELLER_SKU vive en la variación, no en el item."""
    items = []
    _ATTR = "id,title,status,sub_status,available_quantity,price,attributes,variations"
    for i in range(0, len(all_ids), 20):
        ids_lote = all_ids[i:i+20]
        batch = ",".join(ids_lote)
        ahora = time.time()
        hit = _ITEMS_LOTE_CACHE.get(batch)
        if hit and ahora - hit[0] < 180:
            resp = hit[1]   # lote leído hace menos de 3 min: un reintento no vuelve a pedirlo
        else:
            resp = None
            ultimo = None
            # MercadoLibre contesta 403/429 «recurso obsoleto» cuando recibe muchas consultas seguidas: espera creciente (3, 6, 10, 15 s)
            for intento in (1, 2, 3, 4, 5):
                try:
                    resp = ml_get(f"/items?ids={batch}&attributes={_ATTR}")
                    break
                except HTTPException as e:
                    ultimo = e
                    if e.status_code in (403, 429, 500, 502, 503) and intento < 5:
                        time.sleep((3, 6, 10, 15)[intento - 1])
                        continue
                    break
            if resp is None:
                # Último recurso: pedir los items de este lote uno por uno (a veces el pedido múltiple es el que rechaza ML)
                resp = []
                try:
                    for iid in ids_lote:
                        for intento in (1, 2, 3):
                            try:
                                resp.append({"code": 200, "body": ml_get(f"/items/{iid}?attributes={_ATTR}")})
                                break
                            except HTTPException as e2:
                                if e2.status_code in (403, 429, 500, 502, 503) and intento < 3:
                                    time.sleep(3 * intento)
                                    continue
                                raise
                        time.sleep(0.3)
                except HTTPException as e3:
                    raise HTTPException(e3.status_code, f"{e3.detail} [lote {i // 20 + 1} de {(len(all_ids) + 19) // 20}]")
            _ITEMS_LOTE_CACHE[batch] = (time.time(), resp)
            if len(_ITEMS_LOTE_CACHE) > 400:
                for k in sorted(_ITEMS_LOTE_CACHE, key=lambda k: _ITEMS_LOTE_CACHE[k][0])[:100]:
                    _ITEMS_LOTE_CACHE.pop(k, None)
            time.sleep(0.4)   # ritmo suave entre lotes
        for entry in resp:
            if entry.get("code") != 200:
                continue
            b = entry["body"]
            variaciones = b.get("variations") or []
            if variaciones:
                for v in variaciones:
                    sku = (v.get("seller_custom_field") or "").strip()
                    if not sku:
                        for attr in v.get("attribute_combinations", []):
                            if attr.get("id") == "SELLER_SKU":
                                sku = (attr.get("value_name") or "").strip()
                                break
                    items.append({
                        "item_id":      b["id"],
                        "variation_id": v.get("id"),
                        "title":        b.get("title", ""),
                        "status":       b.get("status", ""),
                        "sub_status":   b.get("sub_status") or [],
                        "qty":          v.get("available_quantity", 0) or 0,
                        "seller_sku":   sku,
                        "price":        b.get("price"),
                    })
            else:
                sku = ""
                for attr in b.get("attributes", []):
                    if attr.get("id") == "SELLER_SKU":
                        sku = (attr.get("value_name") or "").strip()
                        break
                items.append({
                    "item_id":      b["id"],
                    "variation_id": None,
                    "title":        b.get("title", ""),
                    "status":       b.get("status", ""),
                    "sub_status":   b.get("sub_status") or [],
                    "qty":          b.get("available_quantity", 0),
                    "seller_sku":   sku,
                    "price":        b.get("price"),
                })
    return items


# ─── Lista guardada de publicaciones (para no releer todo ML cada vez) ───────────
# Leer las miles de publicaciones de ML tarda minutos. Se guarda la última lectura (memoria + base) y las pantallas de
# "sin publicar" / publicación masiva la usan mientras sea reciente; la sincronización de existencias la renueva sola.
_SNAP_CLAVE = "ml_items_snapshot"
_SNAP_VIGENCIA = 1800   # 30 min
_snap_lock = threading.Lock()


def _snapshot_guardar(items: list):
    compactos = [{k: it.get(k) for k in ("item_id", "variation_id", "status", "sub_status", "seller_sku")} for it in items]
    ts = time.time()
    cache_set(_SNAP_CLAVE, (ts, compactos), ttl=86400)
    try:
        valor = json.dumps({"ts": ts, "items": compactos})
        if supabase_get(f"configuracion?clave=eq.{_SNAP_CLAVE}&select=clave"):
            supabase_patch(f"configuracion?clave=eq.{_SNAP_CLAVE}", {"valor": valor})
        else:
            supabase_post("configuracion", {"clave": _SNAP_CLAVE, "valor": valor})
    except Exception as e:
        print(f"[ml] no se pudo guardar la lista de publicaciones en la base: {e}")


def _snapshot_leer():
    """(momento, items) de la última lectura, de memoria o de la base; None si no hay."""
    hit = cache_get(_SNAP_CLAVE)
    if hit:
        return hit
    try:
        filas = supabase_get(f"configuracion?clave=eq.{_SNAP_CLAVE}&select=valor")
        if filas:
            d = json.loads(filas[0]["valor"])
            cache_set(_SNAP_CLAVE, (d["ts"], d["items"]), ttl=86400)
            return (d["ts"], d["items"])
    except Exception:
        pass
    return None


def _snapshot_agregar(nuevos: list):
    """Suma publicaciones recién creadas a la lista guardada (así 'sin publicar' las ve sin releer ML)."""
    with _snap_lock:
        snap = cache_get(_SNAP_CLAVE)
        if not snap:
            return
        cache_set(_SNAP_CLAVE, (snap[0], snap[1] + nuevos), ttl=86400)


def _items_ml(max_edad: int = _SNAP_VIGENCIA, refrescar: bool = False) -> list:
    """Publicaciones de ML: la lista guardada si es reciente; si no, se lee todo de ML y se guarda."""
    if not refrescar:
        snap = _snapshot_leer()
        if snap and time.time() - snap[0] < max_edad:
            return snap[1]
    items = _get_items_with_sku(_get_all_item_ids())
    _snapshot_guardar(items)
    return items


# ─── Precios: que cada par deje una utilidad fija sobre la corrida ──────────────
# Utilidad por par = precio - comisión de ML (15%) - retenciones (13%/1.16 del precio) - envío que paga el vendedor - corrida.
_ML_COMISION = 0.15
_ML_RETENCION = 0.13 / 1.16
_ML_ENVIO_EST = 90.0   # envío medio que paga el vendedor por par (en las ventas reales va de $75 a $103)


def _precio_ml_para_utilidad(corrida: float, objetivo: float) -> int:
    """Menor precio terminado en 9 con el que el par deja `objetivo` pesos sobre la corrida."""
    k = 1 - _ML_COMISION - _ML_RETENCION
    exacto = (corrida + _ML_ENVIO_EST + objetivo) / k
    n = -(-int(exacto * 100 - 900) // 1000)   # techo((exacto-9)/10) sin flotantes raros
    return max(n, 0) * 10 + 9


def _plan_precios_utilidad(objetivo: float, solo_subir: bool) -> dict:
    items = _get_items_with_sku(_get_all_item_ids())
    prods = supabase_get_all("productos?select=id,sku_interno,nombre,precio_menudeo,precio_corrida")
    por_sku = {(p.get("sku_interno") or "").upper(): p for p in prods if p.get("sku_interno")}
    por_item = {}
    for it in items:
        if it.get("status") not in ("active", "paused"):
            continue
        g = por_item.setdefault(it["item_id"], {"item_id": it["item_id"], "title": it.get("title", ""), "price": it.get("price"), "skus": set(), "variaciones": False})
        if it.get("variation_id"):
            g["variaciones"] = True
        sku = _norm_sku(it.get("seller_sku") or "")
        if sku:
            g["skus"].add("-".join(sku.split("-")[:3]))
    cambios, sin_cambio, sin_match = [], 0, []
    for g in por_item.values():
        precio = float(g["price"] or 0)
        skus = [x for x in g["skus"] if x in por_sku]
        if not skus or precio <= 0:
            sin_match.append({"item": g["item_id"], "title": g["title"][:50], "skus": sorted(g["skus"])})
            continue
        # Si una publicación agrupa varios modelos (raro), se cuida el de corrida más cara
        corrida = max((float(por_sku[x].get("precio_corrida") or 0) or max(float(por_sku[x].get("precio_menudeo") or 0) - 100, 0)) for x in skus)
        nuevo = _precio_ml_para_utilidad(corrida, objetivo)
        actual_util = round(precio * (1 - _ML_COMISION - _ML_RETENCION) - _ML_ENVIO_EST - corrida)
        if solo_subir and nuevo <= precio:
            sin_cambio += 1
            continue
        if nuevo == precio:
            sin_cambio += 1
            continue
        cambios.append({"item": g["item_id"], "title": g["title"][:60], "sku": skus[0], "corrida": round(corrida), "precio_actual": precio, "precio_nuevo": nuevo,
                        "utilidad_actual": actual_util, "variaciones": g["variaciones"]})
    cambios.sort(key=lambda c: c["utilidad_actual"])
    return {"objetivo": objetivo, "publicaciones": len(por_item), "sin_cambio": sin_cambio, "sin_match": sin_match[:30], "n_sin_match": len(sin_match), "cambios": cambios}


def _guardar_historial_precios(filas: list):
    try:
        for i in range(0, len(filas), 100):
            supabase_post("ml_precios_historial", filas[i:i + 100])
    except Exception as e:
        print(f"[ml-precios] no se pudo guardar el historial: {e}")


def _aplicar_precios_utilidad(cambios: list):
    """Cambia los precios en ML uno por uno. El historial se guarda cada 25 cambios (si el servidor se reinicia a medias no se pierde)."""
    ok, fallos, pendientes = [], [], []
    for c in cambios:
        fila = {"item": c["item"], "sku": c.get("sku"), "corrida": c.get("corrida"), "precio_anterior": c["precio_actual"], "precio_nuevo": c["precio_nuevo"],
                "utilidad_anterior": c.get("utilidad_actual")}
        try:
            r = ml_put(f"/items/{c['item']}", {"price": c["precio_nuevo"]})
            if r and "error" in r:
                fallos.append({**c, "error": str(r)[:200]})
                pendientes.append({**fila, "aplicado": False, "error": str(r)[:200]})
            else:
                ok.append(c)
                pendientes.append({**fila, "aplicado": True, "error": None})
        except Exception as e:
            err = str(getattr(e, "detail", e))[:200]
            fallos.append({**c, "error": err})
            pendientes.append({**fila, "aplicado": False, "error": err})
        if len(pendientes) >= 25:
            _guardar_historial_precios(pendientes)
            pendientes = []
        time.sleep(0.4)
        cache_set("ml_precios_log", {"ts": time.time(), "en_curso": True, "aplicados": len(ok), "fallos": len(fallos), "de": len(cambios)}, ttl=86400)
    _guardar_historial_precios(pendientes)
    cache_set("ml_precios_log", {"ts": time.time(), "en_curso": False, "aplicados": len(ok), "fallos": len(fallos), "de": len(cambios), "detalle_fallos": fallos[:60]}, ttl=86400)


@router.post("/precios/utilidad")
def precios_utilidad(background_tasks: BackgroundTasks, objetivo: float = 100, aplicar: bool = False, solo_subir: bool = True, _admin=Depends(require_admin)):
    """Calcula (y con aplicar=true cambia en ML) el precio de cada publicación para que cada par deje `objetivo` pesos sobre la corrida.
    Con solo_subir (por defecto) únicamente sube las que dejan menos; las que ya dejan más no se tocan. Sin aplicar solo muestra el plan."""
    plan = _plan_precios_utilidad(objetivo, solo_subir)
    if aplicar and plan["cambios"]:
        cache_set("ml_precios_log", {"ts": time.time(), "en_curso": True, "aplicados": 0, "fallos": 0, "de": len(plan["cambios"])}, ttl=86400)
        background_tasks.add_task(_aplicar_precios_utilidad, plan["cambios"])
        plan["aplicando"] = True
    return plan


@router.get("/precios/log")
def precios_log(_admin=Depends(require_admin)):
    return cache_get("ml_precios_log") or {"message": "Sin cambios de precio recientes"}


@router.get("/item/{item_id}")
def detalle_item(item_id: str):
    """Devuelve el detalle completo de un item de ML (para ver estructura)."""
    return ml_get(f"/items/{item_id}")


@router.get("/order/{order_id}")
def detalle_orden(order_id: str):
    """Devuelve el detalle completo de una orden de ML (para debug/backfill)."""
    return ml_get(f"/orders/{order_id}")


@router.get("/guia/{order_id}")
def descargar_guia(order_id: str):
    """PDF de la guía de envío de una orden -- resuelve el shipment_id desde
    la orden (orders.shipping.id) y pide el PDF a la Shipment Labels API."""
    orden = ml_get(f"/orders/{order_id}")
    shipment_id = (orden.get("shipping") or {}).get("id")
    if not shipment_id:
        raise HTTPException(404, "Esta orden no tiene envío de MercadoLibre asociado (¿es acordado o retiro en tienda?)")
    req = urllib.request.Request(
        f"{ML_BASE}/shipment_labels?shipment_ids={shipment_id}&response_type=pdf",
        headers=ml_headers(),
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            pdf_bytes = r.read()
    except urllib.error.HTTPError as e:
        detalle = e.read().decode(errors="ignore")
        raise HTTPException(e.code, f"Error al pedir la guía a MercadoLibre: {detalle}")
    from guia_util import cabecera_tokens
    return Response(content=pdf_bytes, media_type="application/pdf",
                     headers={"Content-Disposition": f'inline; filename="guia_{order_id}.pdf"', "X-Guia-Tokens": cabecera_tokens(pdf_bytes)})


# ─── Preguntas (Q&A pre-venta) ─────────────────────────────────────────────

@router.get("/preguntas")
def listar_preguntas(estado: str = "UNANSWERED"):
    """Preguntas de compradores en las publicaciones -- GET /questions/search.
    Por default solo las que faltan por responder."""
    data = ml_get(f"/questions/search?seller_id={ML_USER_ID}&status={estado}&sort_fields=date_created&sort_types=DESC&limit=50")
    preguntas = data.get("questions", [])
    # Título/imagen del item para dar contexto (multiget en lotes de 20, límite de la API)
    item_ids = list({p["item_id"] for p in preguntas if p.get("item_id")})
    info_items: dict = {}
    for i in range(0, len(item_ids), 20):
        lote = item_ids[i:i + 20]
        try:
            resp = ml_get(f"/items?ids={','.join(lote)}&attributes=id,title,thumbnail")
            for r in resp:
                cuerpo = r.get("body") or {}
                if cuerpo.get("id"):
                    info_items[cuerpo["id"]] = {"titulo": cuerpo.get("title"), "imagen": cuerpo.get("thumbnail")}
        except HTTPException:
            pass
    resultado = []
    for p in preguntas:
        info = info_items.get(p.get("item_id"), {})
        resultado.append({
            "id": p["id"], "texto": p.get("text"), "fecha": p.get("date_created"),
            "item_id": p.get("item_id"), "item_titulo": info.get("titulo"), "item_imagen": info.get("imagen"),
            "estado": p.get("status"),
        })
    return {"total": data.get("total", len(resultado)), "preguntas": resultado}


@router.post("/preguntas/{pregunta_id}/responder")
def responder_pregunta(pregunta_id: int, body: dict):
    texto = (body.get("texto") or "").strip()
    if not texto:
        raise HTTPException(400, "Falta el texto de la respuesta")
    try:
        return ml_post("/answers", {"question_id": pregunta_id, "text": texto})
    except HTTPException as e:
        if e.status_code < 500:
            # ML a veces contesta 400/409 "ya respondida" cuando la respuesta sí entró (p. ej. por un doble envío)
            if not _pregunta_ya_respondida(pregunta_id):
                raise
            return {"ok": True, "nota": "La respuesta ya estaba enviada en MercadoLibre"}
        raise
    except Exception as e:
        # Tiempo agotado, respuesta vacía o no-JSON: ML pudo haber recibido la respuesta aunque aquí no se leyó la confirmación.
        # Se confirma preguntándole a ML antes de decirle a la pantalla que falló.
        if _pregunta_ya_respondida(pregunta_id):
            return {"ok": True, "nota": "Enviada (confirmada en MercadoLibre)"}
        raise HTTPException(502, f"No se pudo confirmar el envío a MercadoLibre: {e}")


def _pregunta_ya_respondida(pregunta_id: int) -> bool:
    try:
        q = ml_get(f"/questions/{pregunta_id}")
        return (q.get("status") == "ANSWERED") or bool(q.get("answer"))
    except Exception:
        return False


@router.get("/items")
def listar_items():
    """Devuelve todos los items del vendedor con su SELLER_SKU del ERP."""
    cached = cache_get("ml_items")
    if cached:
        return cached
    all_ids = _get_all_item_ids()
    items   = _get_items_with_sku(all_ids)
    con_sku = [it for it in items if it["seller_sku"]]
    result  = {
        "total":    len(items),
        "con_sku":  len(con_sku),
        "sin_sku":  len(items) - len(con_sku),
        "items":    items,
    }
    cache_set("ml_items", result, ttl=300)
    return result

# ─── Stock del ERP ────────────────────────────────────────────────────────────

def _norm_sku(sku: str) -> str:
    """Normaliza un SKU para comparar ML vs ERP:
    - Mayúsculas
    - Punto decimal de talla → guión bajo  (23.5 → 23_5)
    - Reemplaza Ñ/ñ → N (COGÑAC → COGNAC)
    """
    s = (sku or "").upper().strip()
    s = s.replace("Ñ", "N").replace("ñ", "N")
    # Normalizar talla: último segmento con punto → guión bajo
    partes = s.split("-")
    if partes:
        partes[-1] = partes[-1].replace(".", "_")
    return "-".join(partes)

def _stock_erp() -> dict:
    """
    SKU normalizado → cantidad total.
    Indexa por DOS claves por variante:
      1. SKU abreviado del ERP:  M-TAC-0022-NEG-24
      2. SKU con color completo: M-TAC-0022-NEGRO-24
    Así matchea tanto los items subidos manualmente (nombre completo)
    como los generados por el ERP (código corto).
    """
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
        # Clave 1: SKU abreviado normalizado (como está en el ERP)
        stock[_norm_sku(v["sku"])] = qty
        # Clave 2: SKU con color completo (como puede estar en ML manual)
        # Estructura: {sku_interno}-{cod_color}-{cod_talla}
        # Reconstruir con el nombre completo del color
        partes = v["sku"].split("-")
        if len(partes) >= 3 and v.get("color"):
            sku_base  = "-".join(partes[:-2])     # M-TAC-0022
            cod_talla = partes[-1]                  # 24
            color_completo = _norm_sku(v["color"]) # NEGRO, NUDE, COGNAC
            talla_norm = cod_talla.replace(".", "_")
            clave_full = f"{sku_base}-{color_completo}-{talla_norm}"
            stock[clave_full] = qty
    return stock

def empujar_stock_variantes(variante_ids: list):
    """Manda YA a MercadoLibre la existencia actual de unas variantes (sin esperar al ciclo de 10 min ni leer todo el catálogo).
    Se usa al apartar: un par apartado deja de estar disponible y no debe poder venderse en ML mientras tanto.
    Usa la lista guardada de publicaciones; nunca lanza error (el ciclo normal corrige cualquier cosa que falle aquí)."""
    try:
        ids = [v for v in dict.fromkeys(variante_ids or []) if v]
        if not ids:
            return
        snap = _snapshot_leer()
        if not snap:
            return
        por_sku = {}
        for it in snap[1]:
            if it.get("status") == "active" and it.get("seller_sku"):
                por_sku.setdefault(_norm_sku(it["seller_sku"]), []).append(it)
        lista = ",".join(ids)
        vars_ = supabase_get(f"variantes?id=in.({lista})&select=id,sku,color") or []
        invs = supabase_get(f"inventario?variante_id=in.({lista})&select=variante_id,cantidad") or []
        qty = {}
        for r in invs:
            qty[r["variante_id"]] = qty.get(r["variante_id"], 0) + (r.get("cantidad") or 0)
        for v in vars_:
            if not v.get("sku"):
                continue
            claves = {_norm_sku(v["sku"])}
            partes = v["sku"].split("-")
            if len(partes) >= 3 and v.get("color"):
                claves.add(f"{'-'.join(partes[:-2])}-{_norm_sku(v['color'])}-{partes[-1].replace('.', '_')}")
            nueva = max(0, qty.get(v["id"], 0))
            for k in claves:
                for it in por_sku.get(k, []):
                    if it.get("variation_id"):
                        body = {"variations": [{"id": it["variation_id"], "available_quantity": nueva}]}
                    else:
                        body = {"available_quantity": nueva}
                    r = ml_put(f"/items/{it['item_id']}", body)
                    if r and "error" in r:
                        print(f"[ml-stock-ya] {it['item_id']}: {r.get('error')}")
    except Exception as e:
        print(f"[ml-stock-ya] fallo: {e}")


# ─── Comparar stock ERP vs ML ─────────────────────────────────────────────────

@router.get("/stock")
def ver_stock_ml():
    """Compara stock ERP vs ML para cada item. Muestra diferencias."""
    items_data = listar_items()
    stock_erp  = _stock_erp()
    reporte, sin_match = [], []

    for it in items_data["items"]:
        if it["status"] != "active":
            continue
        sku = _norm_sku(it["seller_sku"])
        if not sku:
            sin_match.append(it.get("variation_id") and f"{it['item_id']}/{it['variation_id']}" or it["item_id"])
            continue
        qty_erp = stock_erp.get(sku)
        reporte.append({
            "item_id":     it["item_id"],
            "variation_id": it.get("variation_id"),
            "seller_sku":  sku,
            "qty_ml":      it["qty"],
            "qty_erp":     qty_erp if qty_erp is not None else "no encontrado",
            "ok":          qty_erp == it["qty"] if qty_erp is not None else False,
        })

    desactualizados = [r for r in reporte if not r["ok"]]
    return {
        "total_items":      len(reporte),
        "desactualizados":  len(desactualizados),
        "sin_sku":          len(sin_match),
        "diferencias":      desactualizados[:50],   # primeras 50
    }

# ─── Sincronización de inventario ─────────────────────────────────────────────

@router.post("/sync")
def sincronizar_inventario(background_tasks: BackgroundTasks):
    """
    Actualiza el stock de todos los items en ML desde el ERP (por SELLER_SKU).
    Se ejecuta en background.
    """
    background_tasks.add_task(_hacer_sync)
    return {"message": "Sincronizacion iniciada. Consulta /ml/sync/log en ~30s"}


# Una sola sincronización de stock a la vez (el ciclo automático y el botón manual podían cruzarse)
_SYNC_STOCK_LOCK = threading.Lock()


def _hacer_sync():
    """Sincroniza available_quantity de cada item activo usando SELLER_SKU → ERP stock."""
    if not _SYNC_STOCK_LOCK.acquire(blocking=False):
        return
    try:
        return _hacer_sync_inner()
    finally:
        _SYNC_STOCK_LOCK.release()


def _hacer_sync_inner():
    paso = "leer los ids de las publicaciones"
    try:
        all_ids   = _get_all_item_ids()
        paso = "leer el detalle de las publicaciones"
        items     = _get_items_with_sku(all_ids)
        _snapshot_guardar(items)   # aprovecha esta lectura completa para renovar la lista guardada
        paso = "leer las existencias del ERP"
        stock_erp = _stock_erp()
        paso = "actualizar publicaciones"
        actualizados, sin_match, errores, iguales, reactivados = [], [], [], [], []

        for it in items:
            if it["status"] != "active":
                # Una publicacion que MercadoLibre pauso por "sin existencias" no se reactiva sola cuando el ERP vuelve a tener pares:
                # se le manda la cantidad y, si sigue pausada por esa causa, se activa. Solo ese motivo: las pausas manuales no se tocan.
                if (it["status"] == "paused" and "out_of_stock" in (it.get("sub_status") or []) and not it.get("variation_id")
                        and len(reactivados) < 60):
                    sku_p = _norm_sku(it["seller_sku"])
                    qty_p = stock_erp.get(sku_p) if sku_p else None
                    if qty_p and qty_p > 0:
                        try:
                            r1 = ml_poner_cantidad(it["item_id"], qty_p)
                            if r1 and "error" in r1:
                                errores.append({"item": it["item_id"], "sku": sku_p, "error": str(r1)})
                                continue
                            est = ml_get(f"/items/{it['item_id']}?attributes=status,sub_status")
                            if est.get("status") == "paused" and "out_of_stock" in (est.get("sub_status") or []):
                                r2 = ml_put(f"/items/{it['item_id']}", {"status": "active"})
                                if r2 and "error" in r2:
                                    errores.append({"item": it["item_id"], "sku": sku_p, "error": "no se pudo reactivar: " + str(r2)})
                                    continue
                            reactivados.append({"item": it["item_id"], "sku": sku_p, "cantidad": qty_p})
                        except Exception as ex:
                            errores.append({"item": it["item_id"], "sku": sku_p, "error": str(getattr(ex, "detail", ex))[:160]})
                continue
            etiqueta = f"{it['item_id']}/{it['variation_id']}" if it.get("variation_id") else it["item_id"]
            sku = _norm_sku(it["seller_sku"])
            if not sku or sku not in stock_erp:
                sin_match.append({"item": etiqueta, "sku": sku or "(vacio)"})
                continue
            nueva_qty = stock_erp[sku]
            if nueva_qty == it["qty"]:
                iguales.append(etiqueta)
                continue
            if it.get("variation_id"):
                body = {"variations": [{"id": it["variation_id"], "available_quantity": nueva_qty}]}
                resultado = ml_put(f"/items/{it['item_id']}", body)
            else:
                resultado = ml_poner_cantidad(it["item_id"], nueva_qty)
            if resultado and "error" not in resultado:
                actualizados.append({"item": etiqueta, "sku": sku, "antes": it["qty"], "despues": nueva_qty})
            else:
                errores.append({"item": etiqueta, "sku": sku, "error": str(resultado)})

        cache_set("ml_sync_log", {
            "ts":           time.time(),
            "actualizados": len(actualizados),
            "reactivados":  len(reactivados),
            "detalle_reactivados": reactivados,
            "sin_cambio":   len(iguales),
            "sin_match":    len(sin_match),
            "errores":      len(errores),
            "detalle_actualizados": actualizados,
            "detalle_errores":      errores,
            "detalle_sin_match":    sin_match[:20],
        }, ttl=3600)
        return {"actualizados": len(actualizados), "reactivados": len(reactivados), "errores": [str(x.get("error"))[:120] for x in errores[:3]] or None}
    except Exception as e:
        cache_set("ml_sync_log", {"ts": time.time(), "error": str(e), "paso": paso}, ttl=3600)
        print(f"[ml-stock] fallo al {paso}: {e}")
        return {"errores": [f"{paso}: {e}"]}


@router.get("/sync/log")
def ver_log_sync():
    """Consulta el resultado de la última sincronización."""
    log = cache_get("ml_sync_log")
    if not log:
        return {"message": "No hay sincronizaciones recientes"}
    return log


# ─── Ventas ML → descontar inventario en el ERP ────────────────────────────────

def _buscar_variante_por_sku(seller_sku: str, variantes=None):
    """Busca la variante del ERP que corresponde a un SELLER_SKU de ML. `variantes` permite
    reusar una lista ya cargada (antes se bajaban TODAS las variantes por cada SKU)."""
    sku_norm = _norm_sku(seller_sku)
    if variantes is None:
        variantes = supabase_get_all("variantes?select=id,sku,color,talla,producto_id,activa")
    for v in variantes:
        if not v.get("sku"):
            continue
        if _norm_sku(v["sku"]) == sku_norm:
            return v
        # También intentar con el color completo (SKU manual: BASE-COLORCOMPLETO-TALLA)
        partes = v["sku"].split("-")
        if len(partes) >= 3 and v.get("color"):
            sku_base  = "-".join(partes[:-2])
            cod_talla = partes[-1].replace(".", "_")
            color_completo = _norm_sku(v["color"])
            if f"{sku_base}-{color_completo}-{cod_talla}" == sku_norm:
                return v
    return None


def _descontar_inventario_variante(variante_id: str, cantidad: int):
    """Resta `cantidad` del inventario de la variante (de la sucursal con más stock;
    si nadie tiene suficiente, se resta de la que tenga más aunque quede en 0)."""
    filas = supabase_get(f"inventario?variante_id=eq.{variante_id}&select=sucursal_id,cantidad&order=cantidad.desc")
    if not filas:
        return False
    fila = filas[0]
    # descuento ATÓMICO en la función SQL (la sucursal con más stock se eligió arriba)
    _aj = inventario_ajustar(variante_id, fila['sucursal_id'], -cantidad)
    supabase_post("movimientos_inventario", {
        "cantidad_anterior": (_aj or {}).get("anterior"),
        "variante_id":  variante_id,
        "sucursal_id":  fila["sucursal_id"],
        # Negativo: el inventario SI se resto bien arriba, pero este registro
        # quedaba guardado en positivo -- en el historial una "salida" se ve
        # como entrada, igual que "venta"/"apartado" (que si usan negativo).
        "tipo":         "salida",
        "cantidad":     -cantidad,
        "motivo":       "Venta MercadoLibre",
    })
    return True


# Una sola sincronización a la vez: el hilo de 10 min, el webhook y el botón manual podían
# correr juntos, ver la misma orden como "nueva" y descontar el inventario dos veces.
_SYNC_VENTAS_LOCK = threading.Lock()


def _hacer_sync_ventas():
    if not _SYNC_VENTAS_LOCK.acquire(blocking=False):
        return {"revisadas": 0, "procesadas": 0, "sin_match": [], "errores": [], "omitida": "ya hay una sincronización en curso"}
    try:
        return _hacer_sync_ventas_inner()
    finally:
        _SYNC_VENTAS_LOCK.release()


def _ml_cargos_orden(orden: dict):
    """(comisión de ML, envío que paga el vendedor) de una orden. La comisión sale de sale_fee de cada artículo (porcentaje + cargo fijo);
    el envío, del costo del envío para el vendedor. Devuelve None si no se pudo leer la comisión (así se reintenta después)."""
    ois = orden.get("order_items") or []
    if not ois or all(oi.get("sale_fee") is None for oi in ois):
        return None
    comision = sum(float(oi.get("sale_fee") or 0) * int(oi.get("quantity") or 1) for oi in ois)
    envio = 0.0
    sid = (orden.get("shipping") or {}).get("id")
    if sid:
        try:
            c = ml_get(f"/shipments/{sid}/costs") or {}
            envio = sum(float(x.get("cost") or 0) for x in (c.get("senders") or []) if isinstance(x, dict))
        except Exception:
            pass
        # Varias órdenes de un mismo comprador pueden viajar en UN solo paquete (pack): ML da el costo de ese envío completo en cada una,
        # y sumarlo en todas lo contaba doble. Se reparte entre las órdenes del paquete.
        pack = orden.get("pack_id")
        if pack and envio:
            try:
                n = len((ml_get(f"/packs/{pack}") or {}).get("orders") or [])
                if n > 1:
                    envio = envio / n
            except Exception:
                pass
    return round(comision, 2), round(envio, 2)


def _ml_completar_cargos(limite: int = 40):
    """Guarda en pedidos de MercadoLibre la comisión y el envío del vendedor (para que «Tu utilidad» use lo que ML realmente paga,
    no el precio de lista). Completa los pedidos que aún no lo tienen, los más recientes primero."""
    hechos = 0
    try:
        pend = supabase_get(f"pedidos?canal=eq.mercadolibre&ml_comision=is.null&ml_order_id=not.is.null&select=id,ml_order_id&order=confirmado_at.desc.nullslast&limit={int(limite)}") or []
        for p in pend:
            try:
                orden = ml_get(f"/orders/{p['ml_order_id']}")
                cargos = _ml_cargos_orden(orden)
                if cargos is None:
                    continue
                supabase_patch(f"pedidos?id=eq.{p['id']}", {"ml_comision": cargos[0], "ml_envio_vendedor": cargos[1]})
                hechos += 1
            except Exception:
                continue
    except Exception:
        pass
    return hechos


def _hacer_sync_ventas_inner():
    """
    Busca órdenes pagadas recientes en ML que no se hayan procesado todavía
    (por ml_order_id en pedidos), descuenta el inventario correspondiente y
    crea un registro de pedido para cada una.
    """
    resultado = {"revisadas": 0, "procesadas": 0, "sin_match": [], "errores": []}
    try:
        offset = 0
        ordenes = []
        while True:
            resp = ml_get(
                f"/orders/search?seller={ML_USER_ID}&order.status=paid"
                f"&sort=date_desc&limit=50&offset={offset}"
            )
            batch = resp.get("results", [])
            ordenes.extend(batch)
            if len(batch) < 50 or offset >= 200:  # tope: últimas 250 órdenes pagadas
                break
            offset += 50

        # Qué órdenes ya existen: una consulta por bloque (antes 1 consulta POR orden, hasta 250
        # cada 10 min).
        ids_ordenes = [str(o.get("id")) for o in ordenes if o.get("id")]
        ya_procesados = set()
        for _i in range(0, len(ids_ordenes), 100):
            for r in supabase_get_all(f"pedidos?ml_order_id=in.({','.join(ids_ordenes[_i:_i + 100])})&select=ml_order_id"):
                ya_procesados.add(str(r.get("ml_order_id")))
        variantes_cache = None

        for orden in ordenes:
            resultado["revisadas"] += 1
            order_id = str(orden.get("id"))

            if order_id in ya_procesados:
                continue

            items_pedido = []
            faltante = False
            for oi in orden.get("order_items", []):
                item_info  = oi.get("item", {}) or {}
                seller_sku = (item_info.get("seller_sku") or "").strip()
                cantidad   = int(oi.get("quantity") or 0)
                if not seller_sku or cantidad <= 0:
                    continue
                if variantes_cache is None:
                    variantes_cache = supabase_get_all("variantes?select=id,sku,color,talla,producto_id,activa")
                variante = _buscar_variante_por_sku(seller_sku, variantes_cache)
                if not variante:
                    resultado["sin_match"].append({"orden": order_id, "sku": seller_sku})
                    faltante = True
                    continue
                items_pedido.append({
                    "variante_id":     variante["id"],
                    "cantidad":        cantidad,
                    "precio_unitario": float(oi.get("unit_price") or 0),
                    "nombre":          item_info.get("title") or "",
                    "color":           variante.get("color") or "",
                    "talla":           variante.get("talla") or "",
                    "sku":             seller_sku,
                })

            if not items_pedido:
                continue

            try:
                # Primero se REGISTRA el pedido y después se descuenta el inventario: antes era al
                # revés, y si el insert del pedido fallaba, la orden seguía "nueva" y en el siguiente
                # ciclo se descontaba otra vez.
                comprador = orden.get("buyer", {}) or {}
                # Fecha real de la venta en ML (no la fecha en que corre la sincronizacion),
                # para que no aparezca como venta "de hoy" en los reportes del ERP.
                fecha_orden = orden.get("date_closed") or orden.get("date_created")
                datos_pedido = {
                    "ml_order_id": order_id,
                    "canal":       "mercadolibre",
                    # "pagado" (no "confirmado"): ML ya cobró al comprador, así que
                    # para el ERP es equivalente a un pedido pagado por nuestro
                    # checkout que sigue pendiente de surtir/enviar. Con
                    # "confirmado" el pedido quedaba invisible para el badge de
                    # notificaciones, el conteo "Por enviar" y el botón de
                    # 🚚 Enviar -- todos esos solo miraban status=pagado, así que
                    # el vendedor se enteraba de la venta por el correo de ML, no
                    # por el panel (ver frontend/panel/src/panel.js, filtros de
                    # "por_enviar" / esPagadoOnline).
                    "status":      "pagado",
                    "tipo":        "online",
                    "total":       float(orden.get("total_amount") or 0),
                    "subtotal":    float(orden.get("total_amount") or 0),
                    "forma_pago":  "mercadolibre",
                    "nombre_cliente": limpiar_texto(comprador.get("nickname") or "Comprador MercadoLibre"),
                    "notas":       f"Pedido generado automáticamente desde MercadoLibre (orden {order_id}){' — faltó match de algún SKU' if faltante else ''}",
                }
                if fecha_orden:
                    datos_pedido["created_at"] = fecha_orden
                _cargos = _ml_cargos_orden(orden)
                if _cargos is not None:
                    datos_pedido["ml_comision"], datos_pedido["ml_envio_vendedor"] = _cargos
                try:
                    pedido = supabase_post("pedidos", datos_pedido)
                except Exception as e:
                    if "PGRST204" in str(e) or "schema cache" in str(e):
                        # Cache de esquema de Supabase desfasado para ml_order_id: insertar
                        # sin ese campo y completarlo despues con un PATCH.
                        pedido_min = {k: v for k, v in datos_pedido.items() if k not in ("ml_order_id", "ml_comision", "ml_envio_vendedor")}
                        pedido = supabase_post("pedidos", pedido_min)
                        if pedido:
                            try:
                                supabase_patch(f"pedidos?id=eq.{pedido[0]['id']}", {"ml_order_id": order_id})
                            except Exception:
                                pass
                    else:
                        raise
                pedido_id = pedido[0]["id"] if pedido else None
                if pedido_id:
                    for it in items_pedido:
                        supabase_post("pedido_items", {
                            "pedido_id":       pedido_id,
                            "variante_id":     it["variante_id"],
                            "cantidad":        it["cantidad"],
                            "precio_unitario": it["precio_unitario"],
                            "nombre":          it["nombre"],
                            "color":           it["color"],
                            "talla":           it["talla"],
                        })
                    from routers.push import avisar_venta_canal
                    avisar_venta_canal("mercadolibre", items_pedido, datos_pedido["total"], fecha_orden)
                for it in items_pedido:
                    try:
                        _descontar_inventario_variante(it["variante_id"], it["cantidad"])
                    except Exception as e_inv:
                        resultado["errores"].append({"orden": order_id, "error": f"pedido creado pero falló el descuento de inventario ({it.get('sku')}): {e_inv}"})
                resultado["procesadas"] += 1
            except Exception as e:
                resultado["errores"].append({"orden": order_id, "error": str(e)})

    except Exception as e:
        resultado["errores"].append({"error_general": str(e)})

    resultado["cargos_completados"] = _ml_completar_cargos()
    return resultado


@router.post("/sync-ventas")
def sincronizar_ventas():
    """Trigger manual: descuenta inventario de ventas ML no procesadas todavía."""
    return _hacer_sync_ventas()


@router.post("/notificaciones")
async def recibir_notificacion(request: Request, background_tasks: BackgroundTasks):
    """
    Recibe las notificaciones push (topics) que configuramos en la app de ML
    (Orders_v2, etc). MercadoLibre solo espera un 200 OK rápido; el trabajo
    pesado (leer la orden y descontar inventario) se hace en background
    reusando la misma sincronización que corre cada 10 min.
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    topic = body.get("topic", "")
    if topic in ("orders_v2", "orders"):
        background_tasks.add_task(_hacer_sync_ventas)
    return {"ok": True}


# ─── Publicar productos en ML ──────────────────────────────────────────────────

# ERP categoria → nombre de calzado para el título
_TIPO_CALZADO = {
    "sandalia": "Sandalia", "sandalias": "Sandalia",
    "tacon": "Tacón", "tacones": "Tacón",
    "botin": "Botín", "botines": "Botines",
    "bota": "Bota", "botas": "Bota", "plataformas": "Plataforma",
    "flat": "Flat", "flats": "Flat",
    "balerina": "Balerina", "balerinas": "Balerina",
    "sneaker": "Tenis", "tenis": "Tenis",
    "plataforma": "Plataforma", "mocasin": "Mocasín",
    "oxford": "Oxford", "mule": "Mule",
}

# ERP categoria → category_id de ML México
# Verificados 2026-06-15 contra /categories/{id}/attributes:
#   MLM192717=Sandalias y Chanclas, MLM193324=Zapatillas y Tacones,
#   MLM192062=Botas y Botines, MLM193197=Flats, MLM6585=Tenis
_CATEGORY_ID = {
    "sandalia": "MLM192717", "sandalias": "MLM192717",
    # Tacones y flats ya tienen guía de tallas propia (creada 2026-09-30,
    # ver _SIZE_GRID) y publican en su categoría real -- antes iban a
    # MLM192717 (Sandalias) porque las categorías "puras" exigían una guía
    # que la cuenta no tenía (cause 2613 invalid.fashion_grid.grid_id.values).
    # Publicar calzado cerrado como si fuera sandalia es justo lo que causó
    # que ML eliminara RX509 y RX1102 por categoría incorrecta.
    "tacon": "MLM193324",    "tacones":   "MLM193324",
    # Botas y botines van a su categoría real (2026-11-25): ML estaba avisando que
    # las movería de Sandalias. Usan la guía estándar de ML 356657 (22 a 26.5 MX).
    "bota": "MLM192062",     "botas":     "MLM192062",
    "botin": "MLM192062",    "botines":   "MLM192062",
    # Plataformas: se quedan en Sandalias (son sandalias de plataforma); si alguna es
    # calzado cerrado, se elige la categoría a mano al publicar.
    "plataforma": "MLM192717", "plataformas": "MLM192717",
    "flat":  "MLM193197",    "flats":     "MLM193197",
    "balerina": "MLM192717", "balerinas": "MLM192717",
    "tenis": "MLM6585",
}
_CATEGORY_DEFAULT = "MLM192717"
_CATS_FABRIC_DESIGN = {"MLM193324", "MLM193197", "MLM192062"}   # categorías donde el diseño que agrupa es FABRIC_DESIGN

# category_id → (value_id, value_name) de FOOTWEAR_TYPE válido en esa categoría.
# Cada categoría acepta SOLO sus propios valores; mandar el texto equivocado
# (ej. "Tacón" en Sandalias) provoca cause_id 3510 invalid.item.attribute.values.
# MLM192062 (Botas y Botines) no tiene el atributo → no aparece aquí.
_FOOTWEAR_BY_CAT = {
    "MLM192717": ("517585",  "Sandalia"),   # Sandalias y Chanclas
    "MLM193324": ("4097913", "Tacos"),      # Zapatillas y Tacones
    "MLM193197": ("4102827", "Flats"),      # Flats
    "MLM6585":   ("517583",  "Tenis"),      # Tenis
}

# Categoría → SIZE_GRID_ID verificado en items existentes.
# Las categorías que NO aparecen aquí publican SIZE como valor directo
# ("23", "24.5") sin grid.
_SIZE_GRID = {
    "MLM192717": "487994",    # Sandalias y Chanclas (también botines, balerinas)
    "MLM192062": "356657",    # Botas y Botines
    "MLM193324": "9285411",   # Zapatillas y Tacones -- guía propia MX_SIZE 22-27 (2026-09-30)
    "MLM193197": "9285271",   # Flats -- guía propia MX_SIZE 22-27 (2026-09-30)
}

# Color ERP → (value_id ML, value_name estándar)
_MAIN_COLOR = {
    "negro": ("2450295","Negro"),    "black": ("2450295","Negro"),
    "blanco":("2450308","Blanco"),   "white": ("2450308","Blanco"),
    "azul":  ("2450293","Azul"),     "blue":  ("2450293","Azul"),
    "rojo":  ("2450307","Rojo"),     "red":   ("2450307","Rojo"),
    "marron":("2450291","Marrón"),   "cafe":  ("2450291","Marrón"),
    "brown": ("2450291","Marrón"),   "camel": ("2450291","Marrón"),
    "latte": ("2450281","Beige"),    "beige": ("2450281","Beige"),
    "nude":  ("2450281","Beige"),    "hueso": ("2450281","Beige"),
    "arenilla": ("2450281","Beige"), "arena": ("2450281","Beige"),
    "rosa":  ("2450312","Rosa"),     "pink":  ("2450312","Rosa"),
    "violeta":("2450311","Violeta"), "morado":("2450311","Violeta"),
    "verde": ("2450314","Verde"),    "green": ("2450314","Verde"),
    "naranja":("2450327","Naranja"), "orange":("2450327","Naranja"),
    "amarillo":("2450296","Amarillo"),"yellow":("2450296","Amarillo"),
    "gris":  ("2450294","Gris"),     "gray":  ("2450294","Gris"),
    "dorado":("2450289","Dorado"),   "gold":  ("2450289","Dorado"),
    "oro":   ("2450289","Dorado"),   "inox":  ("2450303","Plateado"),
    "plateado":("2450303","Plateado"),"silver":("2450303","Plateado"),
    "plata": ("2450303","Plateado"), "celeste":("2450278","Celeste"),
    "multicolor":("46671867","Multicolor"),
}

# Material del corte (FOOTWEAR_MATERIALS, MLM192717) — value_id ML por texto ERP.
# El ERP casi siempre trae "SINTETICO" (con variantes/erratas), de ahi el
# fallback por defecto a Sintetico si no se reconoce nada mas especifico.
_FOOTWEAR_MATERIAL = {
    "charol": "3675718", "corcho": "10869424", "cuero sintetico": "18654879",
    "fomi": "19586002", "gamuza": "3675717", "goma": "3993038", "madera": "3630288",
    "malla": "5167250", "mezclilla": "39073668", "nobuck": "7122115", "pvc": "6802485",
    "piel sintetica": "963343", "piel": "312072", "plastico": "994251",
    "sintetico": "11809863", "tejido": "312073", "yute": "39073669",
}
# Material de la suela (OUTSOLE_MATERIAL, MLM192717).
_OUTSOLE_MATERIAL = {
    "antideslizante": "39073670", "cuero": "39073671", "caucho": "35681084",
    "goma": "930364", "plastico": "930363", "poliuretano": "3560836",
    "pvc": "3189183", "sintetico": "12004923", "tpr": "39073673", "tr": "11351677",
    "corcho": "39073674", "madera": "3632893", "tpu": "11865317",
}
# Tipo de tacon (HEEL_TYPE, MLM192717) — solo tiene 4 opciones validas, no hay
# "Bloque"; se mapea a "Ancho" que es lo mas cercano. "sin_tacon" se omite.
_HEEL_TYPE = {
    "aguja": ("1006229", "Aguja"), "ancho": ("994260", "Ancho"),
    "bloque": ("994260", "Ancho"), "cuna": ("994262", "Cuña"),
    "plataforma": ("994264", "Plataforma"),
}
_RELEASE_SEASON = {"primavera_verano": ("994283", "Primavera/Verano"), "otono_invierno": ("994284", "Otoño/Invierno")}


def _normalizar_material(texto: str) -> str:
    """Quita acentos/espacios extra y pasa a minusculas para emparejar contra
    los diccionarios de arriba, tolerando erratas comunes del formulario."""
    import unicodedata
    t = unicodedata.normalize("NFKD", (texto or "")).encode("ascii", "ignore").decode().lower().strip()
    return t


def _material_a_value_id(texto: str, tabla: dict) -> str | None:
    t = _normalizar_material(texto)
    if not t:
        return None
    if t in tabla:
        return tabla[t]
    # Coincidencia parcial (ej. "sintetico" dentro de "SINTETICOS"/"SINTETIOCO")
    for clave, value_id in tabla.items():
        if clave in t or t in clave:
            return value_id
    # Por defecto, la gran mayoria del catalogo es sintetico.
    if "sintet" in t:
        return tabla.get("sintetico")
    return None


# grid_id → (talla base = row 1, cantidad de rows). Cada grid tiene su propio
# arranque: 487994 (Sandalias, ya existía) arranca en talla 23; las guías
# propias 9285411 (tacones) y 9285271 (flats), creadas 2026-09-30, arrancan
# en 22 -- son el rango real de tallas de mujer del catálogo (22 a 27).
_SIZE_GRID_BASE = {
    "487994":  (23, 20),
    "9285411": (22, 11),
    "9285271": (22, 11),
    "356657":  (22, 10),    # Botas y Botines (guía estándar de ML): 22 a 26.5 MX
}


def _talla_to_row(talla, grid_id: str = "487994") -> str | None:
    """Talla MX → SIZE_GRID_ROW_ID, según la base y el tamaño de cada grid."""
    base, max_rows = _SIZE_GRID_BASE.get(grid_id, (23, 20))
    try:
        t = float(str(talla).replace("_", "."))
        row = int(round((t - base) * 2)) + 1
        if 1 <= row <= max_rows:
            return f"{grid_id}:{row}"
    except Exception:
        pass
    return None


def _build_item(producto: dict, variante: dict, qty: int,
                category_id: str, listing_type: str,
                ajuste_tipo: str = None, ajuste_valor: float = None,
                precio_override: float = None, titulo_override: str = None) -> dict:
    """
    Construye el payload de POST /items para ML.
    Título: "{Tipo} {nombre del producto} Marca May"  (máx 60 chars)
    Marca:  siempre "May"

    ajuste_tipo/ajuste_valor (opcional): ajuste de precio sobre precio_menudeo
    para cubrir flete/comision de ML (el vendedor paga estos costos en ML, a
    diferencia de la tienda propia). "fijo" = se suma un monto en pesos;
    "porcentaje" = se multiplica por (1 + valor/100).

    precio_override/titulo_override (opcional): precio y titulo editados a
    mano por el usuario para ESTE producto en la publicacion masiva -- tienen
    prioridad sobre precio_menudeo/ajuste y sobre el titulo autogenerado.
    """
    cat    = (producto.get("categoria") or "sandalia").lower().strip()
    tipo   = _TIPO_CALZADO.get(cat, "Sandalia")
    nombre = (producto.get("nombre") or "").strip()

    talla_raw     = str(variante.get("talla") or "")
    talla_display = talla_raw.replace("_", ".")
    color_raw     = (variante.get("color") or "").strip()
    # Nombre completo (normalizando espacios) — antes se truncaba a la primera
    # palabra, lo que hacía que colores distintos como "Azul claro" y
    # "Azul marino charol" colisionaran en el mismo valor "Azul" al publicar.
    color_simple  = " ".join(color_raw.split()).title() if color_raw else ""

    # ── Título ML (máx 60 chars, sin color ni talla — ML los agrega solo) ──
    # Usar el nombre del producto para que ML lo asocie al catálogo correcto.
    # Ej: "Sandalia De Tacón Con Plataforma Para Fiesta Marca May"
    if titulo_override and titulo_override.strip():
        title = titulo_override.strip()[:60]
    else:
        title_raw = f"{tipo} {nombre} Marca May".strip() if nombre else f"{tipo} Marca May"
        title     = title_raw[:60].strip()
    family_name = title

    # ── Imágenes (Cloudinary) ──
    fotos = list(variante.get("imagenes") or [])
    if not fotos and variante.get("foto_url"):
        fotos = [variante["foto_url"]]
    if not fotos and producto.get("imagen_principal"):
        fotos = [producto["imagen_principal"]]
    pictures = [{"source": u} for u in fotos[:12] if u]

    # ── Tallas: con grid (sandalias/botas) o valor directo (tacones/heels) ──
    # Si la categoría tiene un size grid válido → "{talla} MX" + grid + row.
    # Si no → SIZE como valor directo ("23", "24.5"), que es lo que acepta
    # MLM-HEELS_AND_WEDGES; mandar un grid ajeno da error 2613.
    grid_id = _SIZE_GRID.get(category_id)
    if grid_id:
        size_value = f"{talla_display} MX"
        row_id     = _talla_to_row(talla_display, grid_id)
    else:
        size_value = talla_display
        row_id     = None

    # ── MAIN_COLOR con value_id estándar de ML ──
    color_key = color_raw.lower().split()[0] if color_raw else ""
    mc_id, mc_name = _MAIN_COLOR.get(color_key, ("46671867", "Multicolor"))

    # ── Temporada: usa el campo del formulario si se eligió; si quedó en
    # "Automático" (vacío), la infiere de la descripción como respaldo. ──
    descripcion  = (producto.get("descripcion") or "").strip()[:4000]
    desc_lower   = descripcion.lower()
    temporada_manual = (producto.get("temporada") or "").strip()
    if temporada_manual in _RELEASE_SEASON:
        season_key = temporada_manual
    else:
        season_key = ("otono_invierno"
                      if any(p in desc_lower for p in ("otoño", "invierno"))
                      else "primavera_verano")
    season_id, season_name = _RELEASE_SEASON[season_key]

    # FOOTWEAR_TYPE válido según la categoría (value_id estándar de ML).
    fw = _FOOTWEAR_BY_CAT.get(category_id)

    # ── Material del corte / suela / tipo de tacón (desde el form del ERP) ──
    material_id  = _material_a_value_id(producto.get("material"), _FOOTWEAR_MATERIAL)
    suela_id     = _material_a_value_id(producto.get("material_suela"), _OUTSOLE_MATERIAL)
    heel = _HEEL_TYPE.get(_normalizar_material(producto.get("tipo_tacon")))

    attrs = [
        {"id": "SELLER_SKU",    "value_name": variante.get("sku", "")},
        {"id": "BRAND",         "value_name": "May"},
        {"id": "GENDER",        "value_name": "Mujer"},
        {"id": "AGE_GROUP",     "value_id": "6725189"},   # Adultos (ML lo pide en MLM193324)
        {"id": "COLOR",         "value_name": color_simple},
        {"id": "MAIN_COLOR",    "value_id": mc_id, "value_name": mc_name},
        {"id": "SIZE",          "value_name": size_value},
        {"id": "RELEASE_YEAR",  "value_name": str(datetime.now().year)},
        {"id": "RELEASE_SEASON","value_id": season_id, "value_name": season_name},
    ]
    if material_id:
        attrs.append({"id": "FOOTWEAR_MATERIALS", "value_id": material_id})
    if suela_id:
        attrs.append({"id": "OUTSOLE_MATERIAL", "value_id": suela_id})
    if heel:
        attrs.append({"id": "HEEL_TYPE", "value_id": heel[0], "value_name": heel[1]})
    # PATTERN_NAME tiene allow_variations+defines_picture en ML: si no lo
    # mandamos, ML lo infiere solo con IA por foto y sale distinto en cada
    # talla, lo que puede partir la publicación en varias fichas separadas.
    # Se manda fijo para que todas las tallas/colores de un modelo coincidan.
    # Solo existe en MLM192717 (categoría a la que siempre publicamos, salvo tenis).
    if category_id == "MLM192717":
        attrs.append({"id": "PATTERN_NAME", "value_name": "Liso"})
    elif category_id in _CATS_FABRIC_DESIGN:
        # En tacones, flats y botas el atributo que define la ficha es FABRIC_DESIGN (no PATTERN_NAME).
        # Si no se manda fijo, ML lo infiere por foto y un mismo modelo se parte en varias agrupaciones.
        attrs.append({"id": "FABRIC_DESIGN", "value_name": "Liso"})
    if fw:
        attrs.append({"id": "FOOTWEAR_TYPE", "value_id": fw[0], "value_name": fw[1]})
    if grid_id:
        attrs.append({"id": "SIZE_GRID_ID", "value_name": grid_id})
    if row_id:
        attrs.append({"id": "SIZE_GRID_ROW_ID", "value_name": row_id})
    if nombre:
        attrs.append({"id": "MODEL", "value_name": nombre})

    if precio_override:
        precio = float(precio_override)
    else:
        precio = float(producto.get("precio_menudeo") or 0)
        if ajuste_tipo == "fijo" and ajuste_valor:
            precio = round(precio + float(ajuste_valor), 2)
        elif ajuste_tipo == "porcentaje" and ajuste_valor:
            precio = round(precio * (1 + float(ajuste_valor) / 100), 2)

    return {
        "family_name":        title,
        "category_id":        category_id,
        "price":              precio,
        "currency_id":        "MXN",
        "available_quantity": max(1, int(qty)),
        "buying_mode":        "buy_it_now",
        "listing_type_id":    listing_type,
        "condition":          "new",
        "catalog_listing":    False,
        # Envío Mercado Envíos me2 + envío gratis, igual que los items que ya
        # tiene publicados el vendedor (sin esto ML da 400 por me1 faltante).
        "shipping":           {"mode": "me2", "local_pick_up": False, "free_shipping": True},
        "description":        {"plain_text": descripcion},
        "pictures":           pictures,
        "attributes":         attrs,
    }


def _build_item_agrupado(producto: dict, variantes: list, stock_map: dict,
                          category_id: str, listing_type: str) -> tuple:
    """
    Construye el payload de POST /items con VARIACIONES NATIVAS de ML: un solo
    item para todo el modelo (todos los colores/tallas), en vez de un item por
    talla. Este es el modelo actual correcto de la API — publicar un item por
    talla y dejar que ML las agrupe despues (metodo viejo) es lo que causaba
    que un mismo modelo quedara partido en 2-3 fichas distintas.

    Devuelve (payload, fotos_por_variante_id) — fotos_por_variante_id se usa
    despues para el PATCH que asigna las fotos correctas a cada variacion.
    """
    cat    = (producto.get("categoria") or "sandalia").lower().strip()
    tipo   = _TIPO_CALZADO.get(cat, "Sandalia")
    nombre = (producto.get("nombre") or "").strip()

    title_raw = f"{tipo} {nombre} Marca May".strip() if nombre else f"{tipo} Marca May"
    title     = title_raw[:60].strip()

    # Fotos: pool de TODAS las fotos de TODOS los colores del modelo.
    fotos_por_variante: dict = {}
    todas_fotos, vistas = [], set()
    for v in variantes:
        fotos = list(v.get("imagenes") or [])
        if not fotos and v.get("foto_url"):
            fotos = [v["foto_url"]]
        if not fotos and producto.get("imagen_principal"):
            fotos = [producto["imagen_principal"]]
        fotos_por_variante[v["id"]] = fotos
        for u in fotos:
            if u and u not in vistas:
                vistas.add(u)
                todas_fotos.append(u)
    pictures = [{"source": u} for u in todas_fotos[:12] if u]

    descripcion = (producto.get("descripcion") or "").strip()[:4000]
    desc_lower  = descripcion.lower()
    temporada_manual = (producto.get("temporada") or "").strip()
    season_key = temporada_manual if temporada_manual in _RELEASE_SEASON else (
        "otono_invierno" if any(p in desc_lower for p in ("otoño", "invierno")) else "primavera_verano")
    season_id, season_name = _RELEASE_SEASON[season_key]
    grid_id = _SIZE_GRID.get(category_id)
    fw      = _FOOTWEAR_BY_CAT.get(category_id)
    precio  = float(producto.get("precio_menudeo") or 0)

    material_id = _material_a_value_id(producto.get("material"), _FOOTWEAR_MATERIAL)
    suela_id    = _material_a_value_id(producto.get("material_suela"), _OUTSOLE_MATERIAL)
    heel        = _HEEL_TYPE.get(_normalizar_material(producto.get("tipo_tacon")))

    attrs = [
        {"id": "BRAND",     "value_name": "May"},
        {"id": "GENDER",    "value_name": "Mujer"},
        {"id": "AGE_GROUP", "value_id": "6725189"},
        {"id": "RELEASE_YEAR",   "value_name": str(datetime.now().year)},
        {"id": "RELEASE_SEASON", "value_id": season_id, "value_name": season_name},
    ]
    if material_id:
        attrs.append({"id": "FOOTWEAR_MATERIALS", "value_id": material_id})
    if suela_id:
        attrs.append({"id": "OUTSOLE_MATERIAL", "value_id": suela_id})
    if heel:
        attrs.append({"id": "HEEL_TYPE", "value_id": heel[0], "value_name": heel[1]})
    if category_id == "MLM192717":
        attrs.append({"id": "PATTERN_NAME", "value_name": "Liso"})
    elif category_id in _CATS_FABRIC_DESIGN:
        # En tacones, flats y botas el atributo que define la ficha es FABRIC_DESIGN (no PATTERN_NAME).
        # Si no se manda fijo, ML lo infiere por foto y un mismo modelo se parte en varias agrupaciones.
        attrs.append({"id": "FABRIC_DESIGN", "value_name": "Liso"})
    if fw:
        attrs.append({"id": "FOOTWEAR_TYPE", "value_id": fw[0], "value_name": fw[1]})
    if grid_id:
        attrs.append({"id": "SIZE_GRID_ID", "value_name": grid_id})
    if nombre:
        attrs.append({"id": "MODEL", "value_name": nombre})

    variations = []
    for v in variantes:
        talla_raw     = str(v.get("talla") or "")
        talla_display = talla_raw.replace("_", ".")
        color_raw     = (v.get("color") or "").strip()
        color_simple  = " ".join(color_raw.split()).title() if color_raw else ""
        color_key     = color_raw.lower().split()[0] if color_raw else ""
        mc_id, mc_name = _MAIN_COLOR.get(color_key, ("46671867", "Multicolor"))

        if grid_id:
            size_value = f"{talla_display} MX"
            row_id     = _talla_to_row(talla_display, grid_id)
        else:
            size_value = talla_display
            row_id     = None

        combo = [
            {"id": "COLOR",      "value_name": color_simple},
            {"id": "MAIN_COLOR", "value_id": mc_id, "value_name": mc_name},
            {"id": "SIZE",       "value_name": size_value},
        ]
        if row_id:
            combo.append({"id": "SIZE_GRID_ROW_ID", "value_name": row_id})

        qty = stock_map.get(v["id"], 0)
        variations.append({
            "attribute_combinations": combo,
            "price":                  precio,
            "available_quantity":     max(1, int(qty)),
            "seller_custom_field":    v.get("sku", ""),
        })

    payload = {
        "title":             title,
        # family_name debe ser generico (no igual al title completo con nombre
        # de modelo) o ML lo rechaza como "invalido con variations".
        "family_name":       f"{tipo} Marca May",
        "category_id":       category_id,
        # NOTA: price/available_quantity a nivel item se omiten a proposito
        # cuando se usan variations — cada variacion ya trae su propio precio
        # y stock, y ML rechaza el payload si se mandan ambos a la vez.
        "currency_id":       "MXN",
        "buying_mode":       "buy_it_now",
        "listing_type_id":   listing_type,
        "condition":         "new",
        "catalog_listing":   False,
        "shipping":          {"mode": "me2", "local_pick_up": False, "free_shipping": True},
        "description":       {"plain_text": descripcion},
        "pictures":          pictures,
        "attributes":        attrs,
        "variations":        variations,
    }
    return payload, fotos_por_variante


@router.post("/publicar-agrupado")
def publicar_producto_agrupado(body: dict):
    """
    NUEVO metodo de publicacion: un solo item con variaciones nativas de ML
    para todo el modelo (todos los colores/tallas juntos), en vez de un item
    por talla. Evita de raiz que la publicacion se parta en varias fichas.

    Body: { "producto_id": "uuid", "listing_type": "gold_special", "solo_preview": true }
    """
    producto_id  = (body.get("producto_id") or "").strip()
    sku_interno  = (body.get("sku_interno") or "").strip().upper()
    listing_type = body.get("listing_type") or "gold_special"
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

    variantes = supabase_get_all(f"variantes?producto_id=eq.{producto_id}&activa=eq.true&select=*")
    if not variantes:
        raise HTTPException(404, "Sin variantes activas para este producto")

    # No republicar si ya existe alguna variante de este producto viva en ML.
    if not solo_preview:
        try:
            items_ml = _get_items_with_sku(_get_all_item_ids())
            vivos = {_norm_sku(it["seller_sku"]) for it in items_ml
                     if it["status"] in ("active", "paused", "under_review") and it["seller_sku"]}
            ya_publicadas = [v.get("sku") for v in variantes if _norm_sku(v.get("sku") or "") in vivos]
            if ya_publicadas:
                return {"error": "Algunas variantes ya tienen publicacion viva en ML, cancela para evitar duplicados.",
                        "skus_ya_publicados": ya_publicadas}
        except Exception:
            pass

    vids_str = ",".join(v["id"] for v in variantes)
    inv_rows = supabase_get_all(f"inventario?variante_id=in.({vids_str})&select=variante_id,cantidad")
    stock_map: dict = {}
    for row in inv_rows:
        vid = row.get("variante_id")
        if vid:
            stock_map[vid] = stock_map.get(vid, 0) + (row.get("cantidad") or 0)

    cat_key     = (producto.get("categoria") or "sandalia").lower().strip()
    category_id = (body.get("category_id") or "").strip() or _CATEGORY_ID.get(cat_key, _CATEGORY_DEFAULT)

    payload, fotos_por_variante = _build_item_agrupado(producto, variantes, stock_map, category_id, listing_type)

    if solo_preview:
        return {"producto": producto.get("nombre"), "categoria": cat_key, "category_id": category_id,
                "variaciones": len(variantes), "preview": payload}

    req_body = json.dumps(payload).encode()
    req = urllib.request.Request(f"{ML_BASE}/items", data=req_body, headers=ml_headers(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            resp = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            err = json.loads(raw)
        except Exception:
            err = {"raw_text": raw.decode(errors="replace")}
        return {"error": err.get("message") or err.get("error") or str(err), "causas": err.get("cause") or [], "ml_raw": err}

    item_id = resp.get("id")

    # Paso 2: asignar a cada variacion las fotos de SU color (ML asigna ids a
    # las fotos del pool general en la respuesta del POST; hay que mapear
    # source -> id y mandarlas de vuelta en un PUT sobre las variations).
    try:
        fotos_creadas = resp.get("pictures", [])
        id_por_source = {}
        for foto in fotos_creadas:
            src = foto.get("source") or foto.get("secure_url") or foto.get("url")
            if src:
                id_por_source[src] = foto.get("id")

        variations_resp = resp.get("variations", [])
        variations_actualizadas = []
        for i, v in enumerate(variantes):
            fotos_de_esta = fotos_por_variante.get(v["id"], [])
            picture_ids = [id_por_source[u] for u in fotos_de_esta if u in id_por_source]
            if picture_ids and i < len(variations_resp):
                variations_actualizadas.append({
                    "id": variations_resp[i].get("id"),
                    "picture_ids": picture_ids,
                })
        if variations_actualizadas:
            ml_put(f"/items/{item_id}", {"variations": variations_actualizadas})
    except Exception as e:
        print(f"[ml publicar-agrupado] no se pudieron asignar fotos por color: {e}")

    return {
        "producto":   producto.get("nombre"),
        "item_id":    item_id,
        "permalink":  resp.get("permalink"),
        "variaciones_publicadas": len(resp.get("variations", [])),
        "status":     resp.get("status"),
    }


@router.post("/publicar-payloads")
def publicar_payloads_raw(body: dict):
    """
    Publica uno o varios payloads editados manualmente desde el panel.
    Body: { "payloads": [ { ...item payload... }, ... ] }
    Devuelve resultado por cada payload.
    """
    payloads = body.get("payloads") or []
    if not payloads:
        raise HTTPException(400, "Se requiere 'payloads' (lista de items a publicar)")

    resultados = []
    for payload in payloads:
        # ML requiere family_name y rechaza title cuando family_name está presente.
        if not payload.get("family_name") and payload.get("title"):
            payload["family_name"] = payload.pop("title")
        elif payload.get("family_name") and "title" in payload:
            del payload["title"]

        sku = ""
        for attr in payload.get("attributes") or []:
            if attr.get("id") == "SELLER_SKU":
                sku = attr.get("value_name", "")
        req_body = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"{ML_BASE}/items", data=req_body, headers=ml_headers(), method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                resp = json.loads(r.read())
                resultados.append({
                    "sku":       sku,
                    "ok":        True,
                    "item_id":   resp.get("id"),
                    "permalink": resp.get("permalink"),
                    "title":     resp.get("title"),
                })
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                err = json.loads(raw)
            except Exception:
                err = {"raw": raw.decode(errors="replace")}
            resultados.append({
                "sku":    sku,
                "ok":     False,
                "codigo": e.code,
                "error":  err.get("message") or str(err),
                "causa":  err.get("cause") or [],
                "ml_raw": err,
            })

    ok  = [r for r in resultados if r["ok"]]
    err = [r for r in resultados if not r["ok"]]
    return {
        "total":      len(resultados),
        "publicados": len(ok),
        "errores":    len(err),
        "resultados": resultados,
    }


@router.post("/test-item")
def test_item_ml(body: dict):
    """
    Envía un payload minimalista a ML para diagnóstico.
    Útil para probar qué campos acepta antes de publicar real.
    Body: el payload exacto que se enviará a POST /items.
    """
    req_body = json.dumps(body).encode()
    req = urllib.request.Request(
        f"{ML_BASE}/items",
        data=req_body,
        headers=ml_headers(),
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return {"ok": True, "response": json.loads(r.read())}
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            err = json.loads(raw)
        except Exception:
            err = {"raw": raw.decode(errors="replace")}
        return {"ok": False, "codigo": e.code, "error": err}


@router.post("/debug-publicar")
def debug_publicar(body: dict):
    """
    Construye el payload de la PRIMERA variante activa del producto y lo envía a ML.
    Devuelve el payload completo + la respuesta/error de ML con el cause array.
    Útil para diagnosticar body.invalid_fields sin tener que publicar todas las variantes.
    Body: { "sku_interno": "O-TAC-0118" }
    """
    sku_interno = (body.get("sku_interno") or "").strip().upper()
    producto_id = (body.get("producto_id") or "").strip()
    listing_type = body.get("listing_type") or "gold_special"

    if not sku_interno and not producto_id:
        raise HTTPException(400, "Se requiere sku_interno o producto_id")

    if producto_id:
        prods = supabase_get_all(f"productos?id=eq.{producto_id}&select=*&limit=1")
    else:
        prods = supabase_get_all(f"productos?sku_interno=eq.{sku_interno}&select=*&limit=1")
    if not prods:
        raise HTTPException(404, "Producto no encontrado")
    producto = prods[0]
    producto_id = producto_id or producto.get("id", "")

    variantes = supabase_get_all(
        f"variantes?producto_id=eq.{producto_id}&activa=eq.true&select=*&limit=1"
    )
    if not variantes:
        raise HTTPException(404, "Sin variantes activas")
    variante = variantes[0]

    cat_key     = (producto.get("categoria") or "sandalia").lower().strip()
    category_id = _CATEGORY_ID.get(cat_key, _CATEGORY_DEFAULT)
    payload     = _build_item(producto, variante, 5, category_id, listing_type)

    # Enviar a ML y devolver error completo
    req_body = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"{ML_BASE}/items", data=req_body, headers=ml_headers(), method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            ml_resp = json.loads(r.read())
            return {"ok": True, "payload_enviado": payload, "ml_response": ml_resp}
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            err = json.loads(raw)
        except Exception:
            err = {"raw": raw.decode(errors="replace")}
        return {
            "ok": False,
            "payload_enviado": payload,
            "ml_error": err,
            "causa_detalle": err.get("cause") or [],
            "mensaje": err.get("message") or "",
        }


@router.post("/cerrar/{item_id}")
def cerrar_item(item_id: str):
    """Pausa, cierra y elimina una publicación de ML (ej. una de prueba)."""
    pasos = {}
    pasos["pausar"] = ml_put(f"/items/{item_id}", {"status": "paused"})
    pasos["cerrar"] = ml_put(f"/items/{item_id}", {"status": "closed"})
    pasos["eliminar"] = ml_put(f"/items/{item_id}", {"deleted": "true"})
    return {"item_id": item_id, "pasos": pasos}


@router.post("/cambiar-categoria/{item_id}")
def cambiar_categoria_item(item_id: str, body: dict, _admin=Depends(require_admin)):
    """Cambia la categoria de UNA publicacion (para las que ML marca 'estaba en una categoria incorrecta').
    Body: { "category_id": "MLM192717" }. Devuelve el estado de la publicacion despues del cambio."""
    cat = (body.get("category_id") or "").strip()
    if not cat.startswith("MLM"):
        return JSONResponse(status_code=400, content={"error": "category_id requerido (MLM...)"})
    try:
        res = ml_put(f"/items/{item_id}", {"category_id": cat})
    except Exception as e:
        return JSONResponse(status_code=400, content={"error": str(getattr(e, "detail", e))[:600]})
    if isinstance(res, dict) and res.get("error"):
        return JSONResponse(status_code=400, content={"error": res.get("error"), "causa": res.get("cause")})
    cache_invalidate("ml_items")
    return {"item_id": item_id, "category_id": res.get("category_id"), "status": res.get("status"), "sub_status": res.get("sub_status")}


@router.post("/stock-item/{item_id}")
def stock_item(item_id: str, body: dict, _admin=Depends(require_admin)):
    """Pone la cantidad de UNA publicación (por la vía que ML admita) y, si sigue pausada por falta de stock, la activa.
    Body: { "cantidad": 4, "activar": true }"""
    try:
        cant = int(body.get("cantidad"))
    except Exception:
        return JSONResponse(status_code=400, content={"error": "cantidad requerida"})
    r1 = ml_poner_cantidad(item_id, cant)
    if isinstance(r1, dict) and r1.get("error"):
        return JSONResponse(status_code=400, content={"paso": "cantidad", "error": r1.get("error"), "causa": r1.get("cause")})
    est = ml_get(f"/items/{item_id}?attributes=status,sub_status,available_quantity")
    if body.get("activar") and est.get("status") == "paused":
        r2 = ml_put(f"/items/{item_id}", {"status": "active"})
        if isinstance(r2, dict) and r2.get("error"):
            return JSONResponse(status_code=400, content={"paso": "activar", "error": r2.get("error"), "causa": r2.get("cause"), "estado": est})
        est = ml_get(f"/items/{item_id}?attributes=status,sub_status,available_quantity")
    return {"item_id": item_id, "cantidad": r1, "estado": est}


@router.post("/actualizar-sku/{item_id}")
def actualizar_sku_item(item_id: str, body: dict):
    """Corrige el SELLER_SKU de una publicacion ya activa (ej. arreglar un
    SKU mal generado como 'None-COG-23' que quedo publicado por error).
    Body: { "sku": "M-SAN-0037-COG-23" }"""
    sku = (body.get("sku") or "").strip()
    if not sku:
        return {"error": "sku requerido"}
    resultado = ml_put(f"/items/{item_id}", {"attributes": [{"id": "SELLER_SKU", "value_name": sku}]})
    return {"item_id": item_id, "sku": sku, "resultado": resultado}


@router.post("/reparar-titulo-color")
def reparar_titulo_color(body: dict):
    """
    Corrige título y atributo COLOR de publicaciones ya activas cuya variante
    tenga colisión de color (bug de color_simple truncado a la 1a palabra) o
    título inconsistente (enriquecido distinto por publicación en ML).
    Body: { "item_ids": ["MLM...", ...] }  (si viene vacío, no hace nada)
    Reconstruye título y color desde la fuente de verdad: producto + variante
    en el ERP, buscados por SELLER_SKU de cada item.
    """
    item_ids = body.get("item_ids") or []
    if not item_ids:
        return {"error": "item_ids requerido"}

    resultados = []
    for item_id in item_ids:
        try:
            item = ml_get(f"/items/{item_id}")
            seller_sku = ""
            for attr in item.get("attributes", []):
                if attr.get("id") == "SELLER_SKU":
                    seller_sku = (attr.get("value_name") or "").strip()
                    break
            if not seller_sku:
                resultados.append({"item_id": item_id, "error": "sin SELLER_SKU"})
                continue

            variantes = supabase_get(f"variantes?sku=eq.{seller_sku}&select=id,color,producto_id")
            if not variantes:
                resultados.append({"item_id": item_id, "seller_sku": seller_sku, "error": "variante no encontrada en ERP"})
                continue
            variante = variantes[0]
            productos = supabase_get(f"productos?id=eq.{variante['producto_id']}&select=nombre,categoria")
            if not productos:
                resultados.append({"item_id": item_id, "seller_sku": seller_sku, "error": "producto no encontrado"})
                continue
            producto = productos[0]

            cat    = (producto.get("categoria") or "sandalia").lower().strip()
            tipo   = _TIPO_CALZADO.get(cat, "Sandalia")
            nombre = (producto.get("nombre") or "").strip()
            title_raw = f"{tipo} {nombre} Marca May".strip() if nombre else f"{tipo} Marca May"
            title_nuevo = title_raw[:60].strip()

            color_raw = (variante.get("color") or "").strip()
            color_nuevo = " ".join(color_raw.split()).title() if color_raw else ""

            # Enviar SOLO los campos a cambiar (no reenviar el array completo de
            # attributes tal como lo devuelve el GET: trae metadatos internos
            # de solo-lectura que ML rechaza con BODY_INVALID_FIELDS en el PUT).
            resp_titulo = ml_put(f"/items/{item_id}", {"title": title_nuevo})
            resp_color  = ml_put(f"/items/{item_id}", {"attributes": [{"id": "COLOR", "value_name": color_nuevo}]})
            ok = "error" not in resp_titulo and "error" not in resp_color
            resultados.append({
                "item_id": item_id, "seller_sku": seller_sku,
                "title_anterior": item.get("title"), "title_nuevo": title_nuevo,
                "color_nuevo": color_nuevo,
                "ok": ok,
                "detalle": {
                    "titulo": {"error": resp_titulo.get("error"), "cause": resp_titulo.get("cause")} if "error" in resp_titulo else None,
                    "color": {"error": resp_color.get("error"), "cause": resp_color.get("cause")} if "error" in resp_color else None,
                } if not ok else None,
            })
        except Exception as e:
            resultados.append({"item_id": item_id, "error": str(e)})

    return {"total": len(item_ids), "reparados": sum(1 for r in resultados if r.get("ok")), "resultados": resultados}


@router.post("/validar")
def validar_publicacion(body: dict):
    """
    Valida en SECO la primera variante activa de un producto contra ML
    (POST /items/validate) — NO crea ninguna publicación.
    Devuelve el payload + el resultado de la validación con su array `cause`.
    Body: { "sku_interno": "M-TAC-0106" } o { "producto_id": "uuid" }
    """
    sku_interno = (body.get("sku_interno") or "").strip().upper()
    producto_id = (body.get("producto_id") or "").strip()
    listing_type = body.get("listing_type") or "gold_special"

    if not sku_interno and not producto_id:
        raise HTTPException(400, "Se requiere sku_interno o producto_id")

    if producto_id:
        prods = supabase_get_all(f"productos?id=eq.{producto_id}&select=*&limit=1")
    else:
        prods = supabase_get_all(f"productos?sku_interno=eq.{sku_interno}&select=*&limit=1")
    if not prods:
        raise HTTPException(404, "Producto no encontrado")
    producto = prods[0]
    producto_id = producto_id or producto.get("id", "")

    variantes = supabase_get_all(
        f"variantes?producto_id=eq.{producto_id}&activa=eq.true&select=*&limit=1"
    )
    if not variantes:
        raise HTTPException(404, "Sin variantes activas")
    variante = variantes[0]

    cat_key     = (producto.get("categoria") or "sandalia").lower().strip()
    category_id = _CATEGORY_ID.get(cat_key, _CATEGORY_DEFAULT)
    payload     = _build_item(producto, variante, 5, category_id, listing_type)

    req_body = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"{ML_BASE}/items/validate", data=req_body, headers=ml_headers(), method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            # 204/200 sin cuerpo = payload válido
            raw = r.read()
            return {"ok": True, "valido": True, "category_id": category_id,
                    "payload_enviado": payload,
                    "ml_response": json.loads(raw) if raw else None}
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            err = json.loads(raw)
        except Exception:
            err = {"raw": raw.decode(errors="replace")}
        return {
            "ok": True, "valido": False, "codigo": e.code,
            "category_id": category_id,
            "payload_enviado": payload,
            "causa_detalle": err.get("cause") or [],
            "mensaje": err.get("message") or "",
            "ml_error": err,
        }


@router.get("/categorias")
def predecir_categoria(q: str = "sandalia mujer"):
    """Llama al predictor de ML para encontrar la category_id correcta."""
    return ml_get(f"/sites/MLM/category_predictor/select?title={urllib.parse.quote(q)}")


@router.get("/size-charts")
def size_charts(cat: str = "MLM193197"):
    """Devuelve las guías de tallas válidas para una categoría de ML."""
    return ml_get(f"/catalog_options/size_chart/search?category_id={cat}&site_id=MLM")


# ─── Sincronizar estatus de envío (despacho a agencia ML) ─────────────────────

def _fue_despachado(shipment: dict) -> bool:
    """True si el vendedor YA entregó el paquete en una agencia/punto de
    MercadoLibre -- substatus 'dropped_off' (o cualquier estado posterior:
    picked_up, in_hub, shipped, delivered...). Este es el evento que le
    manda el correo de confirmación a la tienda, NO cuando el paquete llega
    al cliente final."""
    if shipment.get("status") in ("shipped", "delivered"):
        return True
    if shipment.get("substatus") == "dropped_off":
        return True
    for h in (shipment.get("substatus_history") or []):
        if h.get("substatus") == "dropped_off":
            return True
    return False


def _hist_ml(pedido_id, accion, detalle=None):
    """Bitácora del pedido (misma tabla que usa Pedidos). Nunca rompe la sincronización."""
    try:
        supabase_post("pedido_historial", {
            "pedido_id": pedido_id, "accion": accion[:60],
            "detalle": (detalle or None), "usuario": "MercadoLibre",
        })
    except Exception as e:
        print(f"[ml] no se pudo guardar el historial: {e}")


def _cancelar_pedido_ml(pedido: dict, order_id: str, origen: str = "MercadoLibre") -> int:
    """La orden se canceló en ML antes de despacharla: el pedido pasa a 'cancelado' y las piezas vuelven al
    inventario (al crearse el pedido ya se habían descontado). Devuelve cuántas piezas se regresaron."""
    # Primero se cambia el estado (así, aunque algo falle después, no se regresa el inventario dos veces)
    supabase_patch(f"pedidos?id=eq.{pedido['id']}", {"status": "cancelado"})
    devueltas = 0
    items = supabase_get(f"pedido_items?pedido_id=eq.{pedido['id']}&select=variante_id,cantidad") or []
    for it in items:
        vid, cant = it.get("variante_id"), int(it.get("cantidad") or 0)
        if not vid or cant <= 0:
            continue
        filas = supabase_get(f"inventario?variante_id=eq.{vid}&select=sucursal_id,cantidad&order=cantidad.desc")
        if not filas:
            continue
        _aj = inventario_ajustar(vid, filas[0]["sucursal_id"], cant)
        supabase_post("movimientos_inventario", {
            "cantidad_anterior": (_aj or {}).get("anterior"),
            "variante_id": vid, "sucursal_id": filas[0]["sucursal_id"], "tipo": "entrada",
            "cantidad": cant, "motivo": f"Cancelación {origen} (orden {order_id})",
        })
        devueltas += cant
    _hist_ml(pedido["id"], "cancelado", f"La orden {order_id} se canceló en {origen}; {devueltas} pieza(s) regresaron al inventario")
    return devueltas


def _hacer_sync_entregas() -> dict:
    """
    Mantiene al día el estado de los pedidos de MercadoLibre:
    1) Pendientes (pagado/confirmado = "Por enviar"): en cuanto el vendedor entrega el paquete en una agencia
       de ML (substatus 'dropped_off', el mismo momento del correo de ML) el pedido pasa a 'enviado'.
       Si la orden se canceló en ML antes de despacharla, el pedido se cancela y el inventario se regresa.
    2) Enviados (últimos 60 días): cuando ML marca el envío como 'delivered' el pedido pasa a 'entregado'.
       Es el único canal donde el ERP da seguimiento a la entrega; en pedidos propios basta con 'enviado'.
    """
    resultado = {"revisados": 0, "actualizados": 0, "pedidos": [], "cancelados": 0, "entregados": 0, "errores": []}
    try:
        pendientes = supabase_get(
            "pedidos?canal=eq.mercadolibre&status=in.(pagado,confirmado)"
            "&select=id,ml_order_id,nombre_cliente,status"
        )
        for p in pendientes or []:
            resultado["revisados"] += 1
            order_id = p.get("ml_order_id")
            if not order_id:
                continue
            try:
                orden = ml_get(f"/orders/{order_id}")
                if orden.get("status") == "cancelled":
                    _cancelar_pedido_ml(p, order_id)
                    resultado["cancelados"] += 1
                    continue
                shipment_id = (orden.get("shipping") or {}).get("id")
                if not shipment_id:
                    continue
                shipment = ml_get(f"/shipments/{shipment_id}")
                if _fue_despachado(shipment):
                    fecha_despacho = None
                    for h in (shipment.get("substatus_history") or []):
                        if h.get("substatus") == "dropped_off":
                            fecha_despacho = h.get("date")
                            break
                    fecha_despacho = (
                        fecha_despacho
                        or (shipment.get("status_history") or {}).get("date_shipped")
                        or datetime.now(timezone.utc).isoformat()
                    )
                    supabase_patch(f"pedidos?id=eq.{p['id']}", {
                        "status":      "enviado",
                        "paqueteria":  "Mercado Envíos",
                        "numero_guia": str(shipment_id),
                        "enviado_at":  fecha_despacho,
                    })
                    _hist_ml(p["id"], "enviado", f"Despachado en agencia de Mercado Envíos (envío {shipment_id})")
                    resultado["actualizados"] += 1
                    resultado["pedidos"].append({
                        "orden": order_id, "cliente": p.get("nombre_cliente"),
                        "envio_status": shipment.get("status"),
                        "envio_substatus": shipment.get("substatus"),
                    })
            except Exception as e:
                resultado["errores"].append({"orden": order_id, "error": str(e)})

        # 2) enviados -> entregado (numero_guia guarda el id del envío de ML)
        desde = urllib.parse.quote((datetime.now(timezone.utc) - timedelta(days=60)).isoformat())
        enviados = supabase_get(
            "pedidos?canal=eq.mercadolibre&status=eq.enviado&numero_guia=not.is.null"
            f"&enviado_at=gte.{desde}&select=id,ml_order_id,numero_guia"
        )
        for p in enviados or []:
            try:
                guia = str(p.get("numero_guia") or "").strip()
                if guia.isdigit():
                    envio_id = guia
                else:
                    # pedido marcado como enviado a mano: la guia trae texto («mercado libre 4831...»). El id real del envio sale de la orden.
                    envio_id = None
                    if p.get("ml_order_id"):
                        envio_id = (ml_get(f"/orders/{p['ml_order_id']}").get("shipping") or {}).get("id")
                    if not envio_id:
                        continue
                shipment = ml_get(f"/shipments/{envio_id}")
                if shipment.get("status") == "delivered":
                    supabase_patch(f"pedidos?id=eq.{p['id']}", {"status": "entregado"})
                    _hist_ml(p["id"], "entregado", "MercadoLibre confirmó la entrega al comprador")
                    resultado["entregados"] += 1
            except Exception as e:
                resultado["errores"].append({"orden": p.get("ml_order_id"), "error": str(e)})
    except Exception as e:
        resultado["errores"].append({"error_general": str(e)})
    return resultado


@router.post("/sync-entregas")
def sincronizar_entregas():
    """Trigger manual: marca como 'enviado' los pedidos de ML que el vendedor
    ya despachó en una agencia (substatus 'dropped_off' o posterior)."""
    return _hacer_sync_entregas()






# ─── Devoluciones de MercadoLibre ─────────────────────────────────────────────
# Cuando un comprador devuelve un par, ML lo regresa a la dirección del vendedor. Aquí se detecta que el paquete YA LLEGÓ y se avisa en
# el panel para que la dueña revise el par y confirme con un clic: solo entonces se suma al inventario (un par dañado o que no llega
# no debe aparecer como existencia, porque ese stock se vende en los otros canales).
_ULT_SYNC_DEV = [0.0]


def _fecha_ml(s):
    try:
        return datetime.fromisoformat(str(s))
    except Exception:
        return None


def _items_de_pedido(pedido_id):
    filas = supabase_get(
        f"pedido_items?pedido_id=eq.{pedido_id}&select=variante_id,cantidad,variantes(color,talla,foto_url,productos(nombre,sku_interno,imagen_principal))"
    ) or []
    items = []
    for f in filas:
        v = f.get("variantes") or {}
        p = v.get("productos") or {}
        items.append({"variante_id": f.get("variante_id"), "cantidad": int(f.get("cantidad") or 0), "producto": p.get("nombre"),
                      "sku": p.get("sku_interno"), "color": v.get("color"), "talla": v.get("talla"),
                      "foto": v.get("foto_url") or p.get("imagen_principal")})
    return items


def _hacer_sync_devoluciones(forzar: bool = False) -> dict:
    """Revisa los reclamos de tipo devolución (últimos 90 días). Un paquete de regreso entregado en la dirección del vendedor queda
    'por_confirmar'. Al activarse por primera vez, lo que ya estaba entregado se marca 'historica' (no se vuelve a ofrecer, por si ya se
    había registrado a mano)."""
    resultado = {"revisados": 0, "nuevas": 0, "por_confirmar": 0, "errores": []}
    if not forzar and time.time() - _ULT_SYNC_DEV[0] < 3300:
        resultado["omitido"] = "se revisó hace menos de una hora"
        return resultado
    _ULT_SYNC_DEV[0] = time.time()
    try:
        primera = not (supabase_get("ml_devoluciones?select=claim_id&limit=1") or [])
        limite = datetime.now(timezone.utc) - timedelta(days=90)
        reclamos, vistos_ids = [], set()
        # Una devolución puede venir como reclamo "returns" o como una mediación (disputa) que termina en devolución: se miran los dos tipos
        # y a cada reclamo reciente se le pregunta por su devolución (si no tiene, ML responde 404 y se ignora).
        for tipo in ("returns", "mediations"):
            offset = 0
            while offset < 600:
                try:
                    r = ml_get(f"/post-purchase/v1/claims/search?type={tipo}&limit=30&offset={offset}")
                except HTTPException as e:
                    resultado["errores"].append({"busqueda": f"{tipo}:{offset}", "codigo": e.status_code, "detalle": str(e.detail)[:200]})
                    break
                datos = [c for c in (r.get("data") or []) if isinstance(c, dict)]
                for c in datos:
                    if c.get("id") not in vistos_ids:
                        vistos_ids.add(c.get("id"))
                        reclamos.append(c)
                total = (r.get("paging") or {}).get("total") or 0
                offset += 30
                if not datos or offset >= total:
                    break
                time.sleep(0.4)
        recientes = []
        for c in reclamos:
            f = _fecha_ml(c.get("date_created"))
            if f and f.astimezone(timezone.utc) >= limite and str(c.get("resource")) == "order":
                recientes.append(c)
        for c in recientes:
            claim_id = c.get("id")
            resultado["revisados"] += 1
            previa = supabase_get(f"ml_devoluciones?claim_id=eq.{claim_id}&select=claim_id,estado") or []
            if previa and previa[0].get("estado") in ("por_confirmar", "sumada", "descartada", "historica"):
                continue
            time.sleep(0.4)
            try:
                d = ml_get(f"/post-purchase/v2/claims/{claim_id}/returns")
            except HTTPException as e:
                if e.status_code == 429:
                    # Pausa normal de MercadoLibre (límite de consultas), no una falla: se sigue en la siguiente revisión
                    resultado["en_espera"] = f"ML pidió esperar (reclamo {claim_id}); se continúa en la siguiente revisión"
                    break
                continue          # 404 u otros: ese reclamo no tiene devolución consultable
            envios = [s for s in (d.get("shipments") or []) if isinstance(s, dict) and s.get("type") == "return"]
            llego = any(s.get("status") == "delivered" and ((s.get("destination") or {}).get("name") == "seller_address") for s in envios)
            cancelado = bool(envios) and all(s.get("status") in ("cancelled", "not_delivered") for s in envios)
            if cancelado:
                continue
            estado = ("historica" if primera else "por_confirmar") if llego else "en_camino"
            order_id = str(c.get("resource_id"))
            pedidos = supabase_get(f"pedidos?ml_order_id=eq.{order_id}&select=id,nombre_cliente&limit=1") or []
            pedido_id = pedidos[0]["id"] if pedidos else None
            items = _items_de_pedido(pedido_id) if pedido_id else []
            devueltas = {str(o.get("order_id")): o for o in (d.get("orders") or []) if isinstance(o, dict)}
            if len(items) == 1 and devueltas.get(order_id, {}).get("return_quantity"):
                try:
                    items[0]["cantidad"] = max(1, int(float(devueltas[order_id]["return_quantity"])))
                except (TypeError, ValueError):
                    pass
            fila = {"claim_id": claim_id, "order_id": order_id, "pedido_id": pedido_id, "estado": estado,
                    "shipment_status": (envios[0].get("status") if envios else None), "items": items, "varios": len(items) > 1,
                    "actualizada_at": datetime.now(timezone.utc).isoformat()}
            if previa:
                supabase_patch(f"ml_devoluciones?claim_id=eq.{claim_id}", {k: v for k, v in fila.items() if k != "claim_id"})
            else:
                supabase_post("ml_devoluciones", fila)
                resultado["nuevas"] += 1
            if estado == "por_confirmar":
                resultado["por_confirmar"] += 1
    except Exception as e:
        resultado["errores"].append({"error_general": str(e)[:300]})
    return resultado


@router.get("/devoluciones")
def devoluciones_lista(_staff=Depends(require_staff)):
    filas = supabase_get("ml_devoluciones?estado=in.(por_confirmar,en_camino)&order=detectada_at.desc&select=*") or []
    return {"por_confirmar": [f for f in filas if f.get("estado") == "por_confirmar"],
            "en_camino": len([f for f in filas if f.get("estado") == "en_camino"])}


@router.post("/devoluciones/sync")
def devoluciones_sync(_staff=Depends(require_staff)):
    return _hacer_sync_devoluciones(forzar=True)


@router.post("/devoluciones/{claim_id}/confirmar")
def devolucion_confirmar(claim_id: int, body: dict = None, _staff=Depends(require_staff)):
    """El par llegó bien: se suma al inventario. El estado se cambia ANTES y de forma condicional (solo si seguía 'por_confirmar'),
    así dos clics o dos personas no suman dos veces."""
    body = body or {}
    quien = (_staff or {}).get("email") if isinstance(_staff, dict) else None
    ganado = supabase_patch(f"ml_devoluciones?claim_id=eq.{claim_id}&estado=eq.por_confirmar",
                            {"estado": "sumada", "resuelta_at": datetime.now(timezone.utc).isoformat(), "resuelta_por": quien or body.get("por")})
    if not ganado:
        return JSONResponse(status_code=409, content={"error": "Esa devolución ya se resolvió o no está por confirmar"})
    fila = ganado[0]
    elegidos = body.get("variantes")      # opcional: lista de variante_id a sumar (pedidos con varios productos)
    sumadas = 0
    for it in fila.get("items") or []:
        vid, cant = it.get("variante_id"), int(it.get("cantidad") or 0)
        if not vid or cant <= 0 or (elegidos is not None and vid not in elegidos):
            continue
        filas = supabase_get(f"inventario?variante_id=eq.{vid}&select=sucursal_id,cantidad&order=cantidad.desc")
        if not filas:
            continue
        _aj = inventario_ajustar(vid, filas[0]["sucursal_id"], cant)
        supabase_post("movimientos_inventario", {
            "cantidad_anterior": (_aj or {}).get("anterior"),
            "variante_id": vid, "sucursal_id": filas[0]["sucursal_id"], "tipo": "entrada", "cantidad": cant,
            "motivo": f"Devolución MercadoLibre (reclamo {claim_id}, orden {fila.get('order_id')})",
        })
        sumadas += cant
    if fila.get("pedido_id"):
        _hist_ml(fila["pedido_id"], "devolucion", f"Devolución de ML confirmada (reclamo {claim_id}): {sumadas} pieza(s) regresaron al inventario")
    return {"ok": True, "sumadas": sumadas}


@router.post("/devoluciones/{claim_id}/descartar")
def devolucion_descartar(claim_id: int, body: dict = None, _staff=Depends(require_staff)):
    """El par llegó dañado, no llegó o no corresponde: no se suma nada."""
    body = body or {}
    quien = (_staff or {}).get("email") if isinstance(_staff, dict) else None
    ok = supabase_patch(f"ml_devoluciones?claim_id=eq.{claim_id}&estado=eq.por_confirmar",
                        {"estado": "descartada", "resuelta_at": datetime.now(timezone.utc).isoformat(), "resuelta_por": quien,
                         "nota": limpiar_texto(str(body.get("nota") or ""))[:300] or None})
    if not ok:
        return JSONResponse(status_code=409, content={"error": "Esa devolución ya se resolvió o no está por confirmar"})
    return {"ok": True}


@router.get("/devoluciones/diagnostico")
def devoluciones_diagnostico(orden: str = "", _admin=Depends(require_admin)):
    """SOLO LECTURA. Muestra cómo responde Mercado Libre con los reclamos y devoluciones de la cuenta (para armar la
    automatización de devoluciones con datos reales). No modifica nada."""
    salida = {"reclamos": None, "devoluciones": [], "errores": []}
    if orden.strip():
        # SOLO LECTURA: qué sabe ML de una orden concreta (por qué una devolución no aparece en la búsqueda por tipo)
        oid = urllib.parse.quote(orden.strip())
        o = None
        try:
            o = ml_get(f"/orders/{oid}")
        except HTTPException as e:
            salida["errores"].append({"ruta": f"/orders/{oid}", "codigo": e.status_code, "detalle": str(e.detail)[:200]})
        if isinstance(o, dict):
            salida["orden"] = {k: o.get(k) for k in ("id", "status", "date_created", "date_closed", "tags", "mediations", "shipping")}
        for filtro in (f"resource_id={oid}&resource=order", f"resource_id={oid}"):
            try:
                r = ml_get(f"/post-purchase/v1/claims/search?{filtro}&limit=30")
                salida.setdefault("reclamos_de_la_orden", []).append({"filtro": filtro, "respuesta": r})
            except HTTPException as e:
                salida["errores"].append({"ruta": filtro, "codigo": e.status_code, "detalle": str(e.detail)[:200]})
        ids = [m.get("id") for m in ((o or {}).get("mediations") or []) if isinstance(m, dict)]
        for cid in ids[:3]:
            for ruta in (f"/post-purchase/v1/claims/{cid}", f"/post-purchase/v2/claims/{cid}/returns"):
                try:
                    salida.setdefault("detalle_reclamos", []).append({"ruta": ruta, "respuesta": ml_get(ruta)})
                except HTTPException as e:
                    salida["errores"].append({"ruta": ruta, "codigo": e.status_code, "detalle": str(e.detail)[:200]})
        return salida

    def _intento(ruta):
        try:
            return ml_get(ruta)
        except HTTPException as e:
            salida["errores"].append({"ruta": ruta, "codigo": e.status_code, "detalle": str(e.detail)[:300]})
        except Exception as e:
            salida["errores"].append({"ruta": ruta, "error": str(e)[:300]})
        return None

    # la búsqueda exige al menos un filtro: se prueban los más útiles y se junta lo que responda
    vistos, todos = set(), []
    salida["busquedas"] = {}
    for filtro in ("status=opened", "type=returns", "status=closed", "type=returns&status=opened"):
        r = _intento(f"/post-purchase/v1/claims/search?limit=30&{filtro}")
        if isinstance(r, dict):
            datos = r.get("data") or r.get("results") or []
            salida["busquedas"][filtro] = {"total": (r.get("paging") or {}).get("total"), "recibidos": len(datos)}
            for c in datos:
                if isinstance(c, dict) and c.get("id") not in vistos:
                    vistos.add(c.get("id"))
                    todos.append(c)
    salida["reclamos"] = {"unicos": len(todos), "muestra": [
        {k: c.get(k) for k in ("id", "type", "stage", "status", "reason_id", "resource", "resource_id", "date_created", "related_entities")}
        for c in todos[:15]]}
    con_dev = [c for c in todos if "return" in (c.get("related_entities") or []) or c.get("type") == "returns"]
    for c in con_dev[:5]:
        d = _intento(f"/post-purchase/v2/claims/{c.get('id')}/returns")
        if d is not None:
            salida["devoluciones"].append({"claim_id": c.get("id"), "detalle": d})
    return salida


@router.get("/categoria-attrs/{category_id}")
def categoria_attrs(category_id: str):
    """Lista los atributos validos de una categoria de ML (para debug)."""
    return ml_get(f"/categories/{category_id}/attributes")


# Atributos que MercadoLibre rellena solo, mirando la foto de cada item, y que deciden a que "familia" (publicacion) pertenece:
# si salen distintos entre tallas del mismo modelo, la publicacion se parte. Se igualan con los de un item hermano.
_ATRIBUTOS_FAMILIA = ["PATTERN_NAME", "FOOTWEAR_STYLE", "FABRIC_DESIGN", "HEEL_LEVEL", "SHAFT_TYPE"]


def _attrs_familia(item: dict) -> list:
    """Los atributos de familia (con valor) de un item de ML, listos para mandarlos en otro item."""
    out = []
    for a in (item.get("attributes") or []):
        if a.get("id") in _ATRIBUTOS_FAMILIA and (a.get("value_id") or a.get("value_name")):
            out.append({"id": a["id"], **({"value_id": a["value_id"]} if a.get("value_id") else {"value_name": a.get("value_name")})})
    return out


def _con_attrs(payload: dict, attrs: list) -> dict:
    """Copia del payload con esos atributos puestos (reemplazan los que ya trae)."""
    ids = {a["id"] for a in attrs}
    nuevo = dict(payload)
    nuevo["attributes"] = [a for a in (payload.get("attributes") or []) if a.get("id") not in ids] + list(attrs)
    return nuevo


@router.post("/publicar")
def publicar_producto(body: dict):
    """
    Publica variantes de un producto ERP en ML como items individuales.

    Body:
    {
        "producto_id":  "uuid",
        "variante_ids": ["uuid1", ...],   // opcional; vacío = todas las activas
        "category_id":  "MLM192717",      // opcional; se auto-detecta por categoria ERP
        "listing_type": "free" | "bronze" | "silver" | "gold_pro",
        "solo_preview": true              // true = solo muestra payloads, no publica
    }
    """
    producto_id  = (body.get("producto_id") or "").strip()
    sku_interno  = (body.get("sku_interno") or "").strip().upper()
    variante_ids = body.get("variante_ids") or []
    listing_type = body.get("listing_type") or "gold_special"
    solo_preview = bool(body.get("solo_preview", False))
    # Ajuste de precio para cubrir flete/comision de ML (el vendedor los paga
    # en ML, a diferencia de la tienda propia) -- ver _build_item.
    ajuste_tipo  = (body.get("precio_ajuste_tipo") or "").strip() or None
    ajuste_valor = body.get("precio_ajuste_valor") or None
    # Precio/titulo editados a mano para ESTE producto (publicacion masiva
    # con edicion por producto) -- tienen prioridad sobre ajuste_tipo/valor.
    precio_override = body.get("precio") or None
    titulo_override  = (body.get("titulo") or "").strip() or None

    if not producto_id and not sku_interno:
        raise HTTPException(400, "Se requiere producto_id o sku_interno")

    # Leer producto (por ID o por SKU)
    if producto_id:
        prods = supabase_get_all(f"productos?id=eq.{producto_id}&select=*&limit=1")
    else:
        prods = supabase_get_all(f"productos?sku_interno=eq.{sku_interno}&select=*&limit=1")
    if not prods:
        raise HTTPException(404, f"Producto no encontrado (sku={sku_interno or producto_id})")
    producto = prods[0]
    producto_id = producto_id or producto.get("id", "")  # FIX: usar ID real si se buscó por SKU

    # Leer variantes
    if variante_ids:
        ids_str  = ",".join(variante_ids)
        variantes = supabase_get_all(
            f"variantes?id=in.({ids_str})&activa=eq.true&select=*"
        )
    else:
        variantes = supabase_get_all(
            f"variantes?producto_id=eq.{producto_id}&activa=eq.true&select=*"
        )

    if not variantes:
        raise HTTPException(404, "Sin variantes activas para este producto")

    # Leer stock ERP solo de estas variantes
    vids_str = ",".join(v["id"] for v in variantes)
    inv_rows = supabase_get_all(
        f"inventario?variante_id=in.({vids_str})&select=variante_id,cantidad"
    )
    stock_map: dict = {}
    for row in inv_rows:
        vid = row.get("variante_id")
        if vid:
            stock_map[vid] = stock_map.get(vid, 0) + (row.get("cantidad") or 0)

    # Determinar category_id
    cat_key     = (producto.get("categoria") or "sandalia").lower().strip()
    category_id = (body.get("category_id") or "").strip() or _CATEGORY_ID.get(cat_key, _CATEGORY_DEFAULT)

    # SKUs que ya tienen una publicacion viva en ML: nunca volver a publicar
    # el mismo SKU encima (esto es lo que causo publicaciones duplicadas).
    skus_ya_publicados = set()
    ref_attrs: list = []   # atributos de familia de un item hermano: se copian a lo que se publique para no partir la publicacion
    if not solo_preview:
        try:
            # La publicación masiva ya leyó todas las publicaciones de ML una vez y las manda aquí: releerlas por cada modelo tardaba minutos
            items_ml = body.get("_items_ml")
            if items_ml is None:
                items_ml = _items_ml()
            pref_modelo = _norm_sku(producto.get("sku_interno") or "")
            hermano = None
            for it in items_ml:
                if "forbidden" in (it.get("sub_status") or []):
                    continue   # finalizada por ML (p. ej. categoria incorrecta): esta muerta, se puede republicar
                if it["status"] in ("active", "paused", "under_review") and it["seller_sku"]:
                    skus_ya_publicados.add(_norm_sku(it["seller_sku"]))
                    if hermano is None and pref_modelo and _norm_sku(it["seller_sku"]).startswith(pref_modelo + "-"):
                        hermano = it
            if hermano:
                _ref = ml_get(f"/items/{hermano['item_id']}")
                ref_attrs = _attrs_familia(_ref)
                # Mismo nombre de familia que las tallas ya publicadas (y misma categoria): si el titulo cambia, ML parte el modelo en otra ficha
                _fam = (_ref.get("family_name") or "").strip()
                if _fam and not titulo_override and _ref.get("category_id") == category_id:
                    titulo_override = _fam[:60]
        except Exception:
            pass  # si falla el chequeo, seguir publicando (no bloquear por un error de red)

    # Construir y publicar
    resultados = []
    for idx_v, variante in enumerate(variantes):
        qty     = stock_map.get(variante["id"], 0)
        payload = _build_item(producto, variante, qty, category_id, listing_type, ajuste_tipo, ajuste_valor, precio_override, titulo_override)
        if ref_attrs:
            payload = _con_attrs(payload, ref_attrs)

        if not solo_preview and _norm_sku(variante.get("sku") or "") in skus_ya_publicados:
            resultados.append({
                "sku": variante.get("sku"), "status": "omitido",
                "error": "Este SKU ya tiene una publicacion activa/pausada/en revision en ML. Usa /ml/sync para actualizar su stock, o cierra la publicacion vieja antes de republicar.",
            })
            continue

        if solo_preview:
            resultados.append({
                "sku":     variante.get("sku"),
                "color":   variante.get("color", ""),
                "talla":   variante.get("talla", ""),
                "preview": payload,
            })
            continue

        # POST a ML
        req_body = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"{ML_BASE}/items",
            data=req_body,
            headers=ml_headers(),
            method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                resp = json.loads(r.read())
                resultados.append({
                    "sku":     variante.get("sku"),
                    "item_id": resp.get("id"),
                    "title":   resp.get("title"),
                    "status":  "publicado",
                    "permalink": resp.get("permalink"),
                })
                try:   # que la lista guardada ya la cuente como publicada
                    _snapshot_agregar([{"item_id": resp.get("id"), "variation_id": None, "status": resp.get("status") or "under_review",
                                        "sub_status": [], "seller_sku": variante.get("sku") or ""}])
                except Exception:
                    pass
                # La descripcion embebida en el payload de creacion no siempre
                # la toma ML; se manda tambien por su endpoint dedicado.
                descripcion_item = (producto.get("descripcion") or "").strip()[:4000]
                if descripcion_item and resp.get("id"):
                    try:
                        desc_req = urllib.request.Request(
                            f"{ML_BASE}/items/{resp['id']}/description",
                            data=json.dumps({"plain_text": descripcion_item}).encode(),
                            headers=ml_headers(), method="POST",
                        )
                        with urllib.request.urlopen(desc_req, timeout=30):
                            pass
                    except Exception as e:
                        print(f"[ml publicar] no se pudo mandar descripcion de {resp.get('id')}: {e}")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                err = json.loads(raw)
            except Exception:
                err = {"raw_text": raw.decode(errors="replace")}
            resultados.append({
                "sku":    variante.get("sku"),
                "status": "error",
                "codigo": e.code,
                "error":  err.get("message") or err.get("error") or str(err),
                "causas": err.get("cause") or [],
                "ml_raw": err,   # respuesta completa de ML para debug
            })
        # Pausa entre tallas del mismo modelo. Mas larga justo despues de la
        # PRIMERA talla publicada: cuando el modelo es nuevo, ML tarda unos
        # segundos en indexar la "familia" (family_id) del primer item. Si la
        # siguiente talla se manda antes de que eso termine, ML la asigna a
        # una familia distinta y la publicacion queda partida en varias
        # fichas (mismo titulo, tallas repartidas) — esto es lo que paso con
        # JV30060 y EF1200, aun con PATTERN_NAME correcto en todas.
        if idx_v < len(variantes) - 1:
            time.sleep(8 if idx_v == 0 else 1.5)
            if not ref_attrs and not solo_preview and resultados and resultados[-1].get("item_id"):
                try:
                    ref_attrs = _attrs_familia(ml_get(f"/items/{resultados[-1]['item_id']}"))
                except Exception:
                    pass

    ok  = [r for r in resultados if r.get("status") == "publicado"]
    err = [r for r in resultados if r.get("status") == "error"]

    return {
        "producto":   producto.get("nombre"),
        "categoria":  cat_key,
        "category_id": category_id,
        "total":      len(resultados),
        "publicados": len(ok),
        "errores":    len(err),
        "resultados": resultados,
    }


# ─── Publicar catálogo completo (masivo) ──────────────────────────────────────

def _productos_sin_publicar(items=None) -> list:
    """Productos activos del ERP cuyo SKU no aparece en ninguna publicación
    activa de MercadoLibre todavía. `items`: lista ya leída de ML (evita releerla)."""
    productos = supabase_get_all("productos?activo=eq.true&select=id,sku_interno,nombre,categoria,precio_menudeo")
    # Modelos de uso interno (lotes "OFERTA250", "OFERTA200", etc.) no se publican
    # en marketplaces externos, solo existen para uso interno del ERP.
    productos = [p for p in productos if not (p.get("nombre") or "").strip().lower().startswith("oferta")
                 and not (p.get("sku_interno") or "").strip().lower().startswith("oferta")]
    if items is None:
        items = _items_ml()
    publicados_norm = set()
    for it in items:
        if it["status"] not in ("active", "paused", "under_review"):
            continue
        sku = _norm_sku(it["seller_sku"])
        if sku:
            # El sku_interno es la primera parte antes de "-COLOR-TALLA"
            partes = sku.split("-")
            if len(partes) >= 3:
                publicados_norm.add("-".join(partes[:-2]))

    sin_publicar = []
    for p in productos:
        sku_interno = (p.get("sku_interno") or "").strip()
        if not sku_interno:
            continue
        if _norm_sku(sku_interno) in publicados_norm:
            continue
        sin_publicar.append(p)
    return sin_publicar


@router.get("/catalogo-sin-publicar")
def catalogo_sin_publicar():
    """Lista de productos del ERP que todavía no tienen ninguna publicación en ML,
    con el conteo de fotos POR COLOR para saber cuáles ya están listos para publicar
    (ML pide mínimo unas cuantas fotos por variante; usamos 3 como referencia).
    Un producto solo se marca "listo" si TODOS sus colores tienen 3+ fotos —
    el color con menos fotos es el que manda."""
    productos = _productos_sin_publicar()
    if not productos:
        return {"total": 0, "productos": []}

    ids_str   = ",".join(p["id"] for p in productos)
    variantes = supabase_get_all(f"variantes?producto_id=in.({ids_str})&activa=eq.true&select=producto_id,color,imagenes,foto_url")

    fotos_por_color: dict = {}   # {(producto_id, color): set(urls)}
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

    conteos_por_producto: dict = {}   # {producto_id: [num_fotos_color1, ...]}
    for (pid, color), fotos in fotos_por_color.items():
        conteos_por_producto.setdefault(pid, []).append(len(fotos))

    resultado = []
    for p in productos:
        conteos = conteos_por_producto.get(p["id"], [0])
        min_fotos = min(conteos) if conteos else 0
        resultado.append({
            "id": p["id"], "sku_interno": p.get("sku_interno"), "nombre": p.get("nombre"),
            "categoria": p.get("categoria"), "num_colores": len(conteos),
            "num_fotos": min_fotos, "listo": min_fotos >= 3,
            "precio_sugerido": float(p.get("precio_menudeo") or 0),
        })

    # Los que ya tienen suficientes fotos primero, para verlos de un vistazo.
    resultado.sort(key=lambda p: (not p["listo"], -p["num_fotos"]))

    return {
        "total": len(resultado),
        "listos": sum(1 for p in resultado if p["listo"]),
        "productos": resultado,
    }


def _hacer_publicar_catalogo(listing_type: str, limite: int, producto_ids: list = None,
                              ajuste_tipo: str = None, ajuste_valor: float = None,
                              producto_overrides: dict = None):
    """producto_overrides (opcional): {producto_id: {"precio": 550, "titulo": "..."}}
    -- precio/titulo editados a mano por producto en el panel antes de publicar;
    tienen prioridad sobre ajuste_tipo/ajuste_valor para ese producto."""
    producto_overrides = producto_overrides or {}
    # Se anuncia ya en el log (leer todas las publicaciones de ML tarda minutos) y se lee UNA sola vez para todo el lote
    resumen = {"ts": time.time(), "total_productos": 0, "publicados": 0, "con_error": 0, "detalle": [], "en_progreso": True,
               "fase": "Leyendo las publicaciones actuales de MercadoLibre..."}
    cache_set("ml_publicar_catalogo_log", resumen, ttl=3600)
    try:
        items_ml = _items_ml(max_edad=600)
        pendientes = _productos_sin_publicar(items_ml)
    except Exception as e:
        resumen["en_progreso"] = False
        resumen["fase"] = f"No se pudo leer MercadoLibre: {getattr(e, 'detail', e)}"
        cache_set("ml_publicar_catalogo_log", resumen, ttl=3600)
        return
    if producto_ids:
        ids_set = set(producto_ids)
        productos = [p for p in pendientes if p["id"] in ids_set]
    else:
        productos = pendientes[:limite]
    resumen["total_productos"] = len(productos)
    resumen["fase"] = "Publicando..."
    # Guardar el resumen DESPUES DE CADA PRODUCTO (no solo al final): si el
    # proceso se cae a la mitad (redeploy de Railway, reinicio, etc.) el log
    # en cache ya tiene registrado hasta donde se alcanzo a publicar -- antes
    # se perdia TODO el avance porque el cache_set solo corria una vez, al
    # terminar el for (mismo bug que ya se habia corregido en SHEIN).
    cache_set("ml_publicar_catalogo_log", resumen, ttl=3600)
    ya_publicados_ahora = set()  # sku_interno publicados en esta misma corrida
    for idx, p in enumerate(productos):
        sku_interno = _norm_sku(p.get("sku_interno") or "")
        # Chequeo de seguridad cada 15 productos: si el servidor se reinicio a
        # medio proceso (ej. un deploy) y esta corrida se repite, no publicar
        # de nuevo lo que ya quedo en ML desde antes de este relanzamiento.
        if idx > 0 and idx % 15 == 0:
            pendientes_ahora = {_norm_sku(x.get("sku_interno") or "") for x in _productos_sin_publicar()}
        else:
            pendientes_ahora = None
        if sku_interno in ya_publicados_ahora:
            continue
        if pendientes_ahora is not None and sku_interno not in pendientes_ahora:
            resumen["detalle"].append({"sku_interno": p.get("sku_interno"), "nombre": p.get("nombre"), "omitido": "ya estaba publicado"})
            continue
        over = producto_overrides.get(p["id"]) or {}
        try:
            res = publicar_producto({
                "producto_id":  p["id"],
                "listing_type": listing_type,
                "solo_preview": False,
                "precio_ajuste_tipo":  ajuste_tipo,
                "precio_ajuste_valor": ajuste_valor,
                "precio":  over.get("precio") or None,
                "titulo":  over.get("titulo") or None,
                "_items_ml": items_ml,
            })
            pub = res.get("publicados", 0)
            err = res.get("errores", 0)
            if pub > 0:
                resumen["publicados"] += 1
                ya_publicados_ahora.add(sku_interno)
            if err > 0 and pub == 0:
                resumen["con_error"] += 1
            resumen["detalle"].append({
                "sku_interno": p.get("sku_interno"), "nombre": p.get("nombre"),
                "variantes_publicadas": pub, "variantes_error": err,
            })
        except Exception as e:
            resumen["con_error"] += 1
            resumen["detalle"].append({"sku_interno": p.get("sku_interno"), "nombre": p.get("nombre"), "error": str(e)})
        cache_set("ml_publicar_catalogo_log", resumen, ttl=3600)
        # Pausa entre modelos para no disparar la deteccion de spam/duplicados
        # de MercadoLibre al crear muchas publicaciones parecidas muy seguido.
        time.sleep(2)
    resumen["en_progreso"] = False
    cache_set("ml_publicar_catalogo_log", resumen, ttl=3600)


@router.post("/publicar-catalogo")
def publicar_catalogo(body: dict, background_tasks: BackgroundTasks):
    """
    Publica en MercadoLibre todos los productos activos del ERP que todavía
    no tienen ninguna publicación. Se ejecuta en background por el volumen
    de llamadas a la API de ML (una por producto).
    Body: { "listing_type": "gold_special", "limite": 20, "producto_ids": ["uuid", ...] (opcional),
            "precio_ajuste_tipo": "fijo"|"porcentaje" (opcional), "precio_ajuste_valor": 150 (opcional) }
    Si se manda producto_ids, solo se publican esos (filtrados igual contra
    los pendientes reales); si no, se publican los primeros "limite" pendientes.
    El ajuste de precio (opcional) se suma/aplica sobre precio_menudeo de cada
    producto, para cubrir flete/comision de ML -- ver _build_item.
    """
    listing_type = body.get("listing_type") or "gold_special"
    limite       = int(body.get("limite") or 20)
    producto_ids = body.get("producto_ids") or None
    ajuste_tipo  = (body.get("precio_ajuste_tipo") or "").strip() or None
    ajuste_valor = body.get("precio_ajuste_valor") or None
    producto_overrides = body.get("producto_overrides") or {}
    # No se cuenta aquí lo pendiente: leer todas las publicaciones de ML tarda más que el tiempo límite de la petición y la pantalla marcaba error
    background_tasks.add_task(_hacer_publicar_catalogo, listing_type, limite, producto_ids, ajuste_tipo, ajuste_valor, producto_overrides)
    return {"message": "Publicación masiva iniciada. Consulta /ml/publicar-catalogo/log en unos minutos."}


@router.get("/publicar-catalogo/log")
def publicar_catalogo_log():
    log = cache_get("ml_publicar_catalogo_log")
    if not log:
        return {"message": "Todavía no hay resultados. ¿Ya iniciaste la publicación masiva?"}
    return log


# ─── Actualizar token manualmente ─────────────────────────────────────────────

@router.post("/token")
def actualizar_token(body: dict):
    """
    Actualiza el Access Token sin reiniciar Railway.
    Body: { "access_token": "APP_USR-...", "refresh_token": "..." (opcional) }
    """
    token = body.get("access_token", "").strip()
    if not token:
        raise HTTPException(400, "access_token requerido")
    _token_cache["token"]      = token
    _token_cache["expires_at"] = time.time() + 21600  # asumir 6h
    if body.get("refresh_token"):
        _token_cache["refresh"] = body["refresh_token"]
    _token_cache["error"] = None
    _token_guardar_db()
    cache_invalidate("ml_items")
    return {"ok": True, "message": "Token actualizado (en memoria y en la base)"}


# ─── Prueba de acceso (SOLO LECTURA): que datos de MercadoLibre puede leer esta cuenta ────────────────────────────────────────
@router.get("/acceso")
def ml_acceso(_staff=Depends(require_staff)):
    """Hace una consulta de lectura a cada API de MercadoLibre que podriamos usar (visitas, calidad, promociones, publicidad, competencia...)
    y dice a cuales tiene acceso este token. No escribe ni cambia nada."""
    resultados = []

    def probar(nombre, path, extra_headers=None):
        req = urllib.request.Request(f"{ML_BASE}{path}", headers={**ml_headers(), **(extra_headers or {})}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                d = json.loads(r.read() or b"{}")
            claves = list(d.keys())[:6] if isinstance(d, dict) else f"lista de {len(d)}"
            resultados.append({"funcion": nombre, "ok": True, "http": 200, "vista": claves})
            return d
        except urllib.error.HTTPError as e:
            try:
                det = json.loads(e.read())
                det = f"{det.get('error') or ''} {det.get('message') or ''}".strip()
            except Exception:
                det = ""
            resultados.append({"funcion": nombre, "ok": False, "http": e.code, "detalle": det[:160]})
        except Exception as e:
            resultados.append({"funcion": nombre, "ok": False, "http": 0, "detalle": str(e)[:160]})
        return None

    probar("Cuenta (base)", f"/users/{ML_USER_ID}")
    d = probar("Mis publicaciones", f"/users/{ML_USER_ID}/items/search?limit=1")
    item = ((d or {}).get("results") or [None])[0]
    hoy = datetime.now(timezone.utc)
    desde = (hoy - timedelta(days=30)).strftime("%Y-%m-%dT00:00:00.000-00:00")
    hasta = hoy.strftime("%Y-%m-%dT23:59:59.000-00:00")
    probar("Visitas de toda la cuenta (30 dias)", f"/users/{ML_USER_ID}/items_visits?date_from={desde}&date_to={hasta}")
    if item:
        probar("Visitas por publicacion", f"/items/{item}/visits/time_window?last=30&unit=day")
        probar("Calidad de la publicacion (health)", f"/items/{item}/health")
        probar("Calidad de la publicacion (performance)", f"/item/{item}/performance")
        probar("Precio frente a la competencia (price_to_win)", f"/items/{item}/price_to_win?siteId=MLM&version=v2")
    probar("Promociones y campañas", f"/seller-promotions/users/{ML_USER_ID}?app_version=v2")
    probar("Publicidad (Product Ads)", "/advertising/advertisers?product_id=PADS", {"Api-Version": "1"})
    probar("Pedidos", f"/orders/search?seller={ML_USER_ID}&limit=1")
    probar("Reclamos y devoluciones", "/post-purchase/v1/claims/search?limit=1")
    probar("Tendencias de busqueda en Mexico", "/trends/MLM")
    probar("Metodos de envio del vendedor", f"/users/{ML_USER_ID}/shipping_preferences")
    return {"con_acceso": [r["funcion"] for r in resultados if r["ok"]], "sin_acceso": [r["funcion"] for r in resultados if not r["ok"]], "detalle": resultados}


# ─── Juntar publicaciones partidas: igualar los atributos que MercadoLibre rellena solo ──────────────────────────────────────────


@router.post("/igualar-atributos")
def ml_igualar_atributos(datos: dict, _admin=Depends(require_admin)):
    """Copia a un item los atributos de ficha de otro item del MISMO modelo (el de la publicacion principal) para que MercadoLibre los agrupe.
    datos: {item_id, referencia_id, atributos (opcional, lista de ids), confirmar (bool)}. Sin confirmar solo muestra que cambiaria.
    Solo agrega o corrige valores; nunca borra un atributo."""
    item_id, ref_id = str(datos.get("item_id") or "").strip(), str(datos.get("referencia_id") or "").strip()
    if not item_id or not ref_id or item_id == ref_id:
        return JSONResponse(status_code=400, content={"error": "Indica item_id y referencia_id (distintos)"})
    ids = [a for a in (datos.get("atributos") or _ATRIBUTOS_FAMILIA) if isinstance(a, str)]
    destino, ref = ml_get(f"/items/{item_id}"), ml_get(f"/items/{ref_id}")

    def valores(it):
        return {a.get("id"): a for a in (it.get("attributes") or []) if a.get("id")}
    vd, vr = valores(destino), valores(ref)
    cambios, omitidos = [], []
    for a in ids:
        r = vr.get(a)
        if not r or not (r.get("value_id") or r.get("value_name")):
            if (vd.get(a) or {}).get("value_name"):
                omitidos.append({"atributo": a, "motivo": "la referencia no lo tiene (no se borra)"})
            continue
        d = vd.get(a) or {}
        if (d.get("value_id") or d.get("value_name")) == (r.get("value_id") or r.get("value_name")):
            continue
        nuevo = {"id": a}
        if r.get("value_id"):
            nuevo["value_id"] = r["value_id"]
        else:
            nuevo["value_name"] = r.get("value_name")
        cambios.append({"atributo": a, "de": d.get("value_name"), "a": r.get("value_name"), "payload": nuevo})
    resumen = {"item": item_id, "referencia": ref_id, "familia_antes": destino.get("family_id"), "familia_referencia": ref.get("family_id"),
               "cambios": [{k: v for k, v in c.items() if k != "payload"} for c in cambios], "omitidos": omitidos}
    if not cambios:
        return {**resumen, "hecho": False, "mensaje": "No hay nada que igualar"}
    if not datos.get("confirmar"):
        return {**resumen, "hecho": False, "mensaje": "Vista previa. Pasa confirmar=true para aplicar"}
    r = ml_put(f"/items/{item_id}", {"attributes": [c["payload"] for c in cambios]})
    if r.get("error"):
        return JSONResponse(status_code=502, content={**resumen, "hecho": False, "error": r.get("error"), "causa": r.get("cause")})
    despues = ml_get(f"/items/{item_id}")
    cache_invalidate("ml_items")
    return {**resumen, "hecho": True, "familia_despues": despues.get("family_id"), "ahora_en_la_misma_familia": despues.get("family_id") == ref.get("family_id")}


@router.get("/consulta")
def ml_consulta(ruta: str, _admin=Depends(require_admin)):
    """SOLO LECTURA. Pasa una consulta GET a la API de MercadoLibre y devuelve la respuesta tal cual (para ver su formato).
    Solo rutas de lectura conocidas; nunca escribe."""
    ruta = (ruta or "").strip()
    if not ruta.startswith("/") or ".." in ruta or not any(ruta.startswith(pre) for pre in ("/visits", "/items", "/item/", "/users", "/moderations/infractions", "/moderations/restrictions", "/user-products", "/trends", "/orders/search", "/post-purchase/v1/claims/search")):
        return JSONResponse(status_code=400, content={"error": "Ruta no permitida"})
    try:
        return _ml_abrir("GET", ruta)
    except urllib.error.HTTPError as e:
        return JSONResponse(status_code=e.code, content={"error": _detalle_error(e)})


# ─── Rendimiento: como van las publicaciones (visitas, ventas, calidad y pausadas con existencias) ─────────────────────────────────
_REND = {"datos": None, "calculando": False, "progreso": 0, "total": 0, "inicio": 0.0, "fin": 0.0, "error": ""}
_REND_LOCK = threading.Lock()
_REND_VIGENCIA = 30 * 60   # los datos se reutilizan 30 minutos


def _calidad_item(item_id: str) -> dict:
    """Puntaje de calidad de una publicacion (GET /item/{id}/performance) y las mejoras que MercadoLibre sugiere."""
    try:
        d = ml_get(f"/item/{item_id}/performance")
    except Exception as e:
        return {"error": str(getattr(e, "detail", e))[:120]}
    mejoras, vistos = [], set()
    for bk in d.get("buckets") or []:
        for var in bk.get("variables") or []:
            for r in var.get("rules") or []:
                if r.get("status") == "COMPLETED":
                    continue
                w = r.get("wordings") or {}
                titulo = (w.get("title") or r.get("key") or "").strip()
                if titulo and titulo not in vistos:
                    vistos.add(titulo)
                    mejoras.append({"titulo": titulo, "enlace": w.get("link")})
    return {"puntaje": d.get("score"), "nivel": d.get("level"), "mejoras": mejoras[:4], "pendientes": len(mejoras)}


def _calcular_rendimiento():
    from concurrent.futures import ThreadPoolExecutor
    try:
        _REND.update({"calculando": True, "progreso": 0, "total": 0, "inicio": time.time(), "error": ""})
        items = _get_items_with_sku(_get_all_item_ids())
        # ERP: existencias por SKU y modelo
        productos = {p["id"]: p for p in supabase_get_all("productos?select=id,nombre,sku_interno")}
        variantes = supabase_get_all("variantes?select=id,sku,producto_id")
        stock_var: dict = {}
        for r in supabase_get_all("inventario?select=variante_id,cantidad"):
            stock_var[r["variante_id"]] = stock_var.get(r["variante_id"], 0) + int(r.get("cantidad") or 0)
        stock_sku, prod_de_var = {}, {}
        for v in variantes:
            prod_de_var[v["id"]] = v.get("producto_id")
            if v.get("sku"):
                stock_sku[_norm_sku(v["sku"])] = stock_var.get(v["id"], 0)
        # ventas de los ultimos 30 dias por modelo (pedidos de MercadoLibre registrados en el ERP)
        desde = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        peds = supabase_get_all(f"pedidos?canal=eq.mercadolibre&created_at=gte.{urllib.parse.quote(desde)}&select=id,status") or []
        ids_ok = [x["id"] for x in peds if x.get("status") not in ("cancelado", "borrador")]
        ventas_modelo: dict = {}
        pares_total = 0
        for i in range(0, len(ids_ok), 80):
            lote = ",".join(ids_ok[i:i + 80])
            for pi in supabase_get_all(f"pedido_items?pedido_id=in.({lote})&select=variante_id,cantidad") or []:
                prod = productos.get(prod_de_var.get(pi.get("variante_id")))
                cant = int(pi.get("cantidad") or 0)
                pares_total += cant
                if prod:
                    k = prod.get("sku_interno") or ""
                    ventas_modelo[k] = ventas_modelo.get(k, 0) + cant
        # agrupar items de ML por modelo (primeras 3 partes del SKU)
        modelos: dict = {}
        for it in items:
            partes = (it.get("seller_sku") or "").split("-")
            clave = "-".join(partes[:3]) if len(partes) >= 3 else (it.get("seller_sku") or "?")
            m = modelos.setdefault(clave, {"modelo": clave, "items": 0, "activos": 0, "pausados": 0, "pausados_con_stock": 0, "activos_sin_stock": 0, "stock_erp": 0, "ref": None, "ref_activo": False})
            m["items"] += 1
            stock = stock_sku.get(_norm_sku(it.get("seller_sku") or ""), 0)
            m["stock_erp"] += max(stock, 0)
            if it.get("status") == "active":
                m["activos"] += 1
                if stock <= 0:
                    m["activos_sin_stock"] += 1
                if not m["ref_activo"]:
                    m["ref"], m["ref_activo"] = it["item_id"], True
            elif it.get("status") == "paused":
                m["pausados"] += 1
                if stock > 0:
                    m["pausados_con_stock"] += 1
            if not m["ref"]:
                m["ref"] = it["item_id"]
        nombre_de = {(p.get("sku_interno") or ""): p.get("nombre") for p in productos.values()}
        lista = list(modelos.values())
        _REND["total"] = len(lista)

        def trabajo(m):
            m["nombre"] = nombre_de.get(m["modelo"]) or m["modelo"]
            m["ventas_30d"] = ventas_modelo.get(m["modelo"], 0)
            m["calidad"] = _calidad_item(m["ref"]) if m["ref"] else {}
            _REND["progreso"] += 1
        with ThreadPoolExecutor(max_workers=4) as ex:
            list(ex.map(trabajo, lista))
        # visitas de toda la cuenta (30 dias)
        hoy = datetime.now(timezone.utc)
        try:
            v = ml_get(f"/users/{ML_USER_ID}/items_visits?date_from={(hoy - timedelta(days=30)).strftime('%Y-%m-%d')}&date_to={hoy.strftime('%Y-%m-%d')}")
            visitas = int(v.get("total_visits") or 0)
        except Exception:
            visitas = None
        activos = sum(m["activos"] for m in lista)
        pausados = sum(m["pausados"] for m in lista)
        _REND["datos"] = {
            "generado": datetime.now(timezone.utc).isoformat(),
            "kpis": {"visitas_30d": visitas, "pedidos_30d": len(ids_ok), "pares_30d": pares_total,
                     "conversion": (round(pares_total * 100.0 / visitas, 2) if visitas else None),
                     "items": len(items), "activos": activos, "pausados": pausados,
                     "pausados_con_stock": sum(m["pausados_con_stock"] for m in lista), "activos_sin_stock": sum(m["activos_sin_stock"] for m in lista),
                     "modelos": len(lista)},
            "modelos": sorted([{k: v for k, v in m.items() if k not in ("ref_activo",)} for m in lista],
                              key=lambda x: ((x.get("calidad") or {}).get("puntaje") if (x.get("calidad") or {}).get("puntaje") is not None else 999)),
        }
    except Exception as e:
        _REND["error"] = f"{type(e).__name__}: {str(getattr(e, 'detail', e))[:200]}"
        print(f"[ml-rendimiento] {_REND['error']}")
    finally:
        _REND.update({"calculando": False, "fin": time.time()})


@router.get("/rendimiento")
def ml_rendimiento(refrescar: bool = False, _staff=Depends(require_staff)):
    """Como van las publicaciones: visitas y ventas de 30 dias, calidad por modelo y publicaciones pausadas que si tienen existencias.
    Se calcula en segundo plano (tarda un par de minutos) y se reutiliza 30 minutos."""
    vigente = _REND["datos"] is not None and (time.time() - _REND["fin"]) < _REND_VIGENCIA
    if (refrescar or not vigente) and not _REND["calculando"]:
        with _REND_LOCK:
            if not _REND["calculando"]:
                _REND["calculando"] = True
                threading.Thread(target=_calcular_rendimiento, daemon=True).start()
    return {"calculando": _REND["calculando"], "progreso": _REND["progreso"], "total": _REND["total"], "error": _REND["error"], "datos": _REND["datos"]}

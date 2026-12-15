from fastapi import APIRouter, Request, Depends
from fastapi.responses import JSONResponse, RedirectResponse
import os
import json
import time
import hmac
import hashlib
import urllib.request
import urllib.parse
import urllib.error
from dotenv import load_dotenv
from database import supabase_get, supabase_get_all, supabase_patch, supabase_post
from security import require_staff, require_admin

load_dotenv()

router = APIRouter(prefix="/tiktok", tags=["TikTok Shop"])

TIKTOK_APP_KEY    = os.getenv("TIKTOK_APP_KEY", "")
TIKTOK_APP_SECRET = os.getenv("TIKTOK_APP_SECRET", "")
TIKTOK_REDIRECT_URI = os.getenv(
    "TIKTOK_REDIRECT_URI",
    "https://zapatillasmay-production.up.railway.app/tiktok/callback"
)
# ID del servicio: app "ERP MAY" en el Partner Center → Aplicación y servicio (la anterior, "Zapatillas May ERP" 7641934060004837136, quedó en
# borrador sin aprobar). Se puede cambiar desde el panel (Conexiones → TikTok Shop → Service ID) sin tocar Railway.
TIKTOK_SERVICE_ID = os.getenv("TIKTOK_SERVICE_ID", "7696112354686027541")
TIKTOK_AUTH_URL   = "https://services.tiktokshop.com/open/authorize"          # mercados fuera de EE. UU.
TIKTOK_TOKEN_URL  = "https://auth.tiktok-shops.com/api/v2/token/get"          # GET
TIKTOK_REFRESH_URL = "https://auth.tiktok-shops.com/api/v2/token/refresh"     # GET
TIKTOK_API_BASE   = "https://open-api.tiktokglobalshop.com"
# La escritura de existencias en TikTok queda APAGADA hasta que se pruebe la lectura y se reescriba sync_stock con la API vigente
TIKTOK_SYNC_ACTIVO = os.getenv("TIKTOK_SYNC_STOCK", "") == "1"
# Modo «copia por cliente»: esta copia NO tiene el secreto de la app de TikTok; le pide al servidor central (intermediario) que firme y renueve.
TIKTOK_BROKER_URL = os.getenv("TIKTOK_BROKER_URL", "").rstrip("/")
TIKTOK_CLIENTE_CODIGO = os.getenv("TIKTOK_CLIENTE_CODIGO", "")
TIKTOK_CLIENTE_SECRETO = os.getenv("TIKTOK_CLIENTE_SECRETO", "")


def _modo_copia() -> bool:
    return bool(TIKTOK_BROKER_URL and TIKTOK_CLIENTE_CODIGO and TIKTOK_CLIENTE_SECRETO)


def _al_broker(ruta: str, datos: dict) -> dict:
    import tiktok_broker
    return tiktok_broker.post_firmado(TIKTOK_BROKER_URL + ruta, TIKTOK_CLIENTE_CODIGO, TIKTOK_CLIENTE_SECRETO, datos)

# ── Token storage (Supabase configuracion table con fallback a /tmp) ──────────

def _load_token() -> dict | None:
    """Carga el token de TikTok desde Supabase o /tmp."""
    try:
        rows = supabase_get("configuracion?clave=eq.tiktok_token&select=valor")
        if rows and rows[0].get("valor"):
            return json.loads(rows[0]["valor"])
    except Exception:
        pass
    # Fallback: archivo temporal
    try:
        path = "/tmp/tiktok_token.json"
        if os.path.exists(path):
            with open(path) as f:
                return json.load(f)
    except Exception:
        pass
    return None


def _save_token(data: dict):
    """Guarda el token de TikTok en Supabase y /tmp."""
    valor = json.dumps(data)
    try:
        existing = supabase_get("configuracion?clave=eq.tiktok_token")
        if existing:
            supabase_patch("configuracion?clave=eq.tiktok_token", {"valor": valor})
        else:
            supabase_post("configuracion", {"clave": "tiktok_token", "valor": valor})
    except Exception as e:
        print(f"[TikTok] Error guardando token en Supabase: {e}")
    # Siempre guardar en /tmp como respaldo
    try:
        with open("/tmp/tiktok_token.json", "w") as f:
            f.write(valor)
    except Exception:
        pass


# ── Firma TikTok Open API (HMAC-SHA256 con path + parámetros ordenados + cuerpo, envuelto con el secreto) ──

def _sign(path: str, params: dict, body_str: str = "") -> str:
    """Firma según 'Sign your API request': se excluyen sign y access_token; el token va en el encabezado x-tts-access-token."""
    if _modo_copia():
        r = _al_broker("/tiktok/broker/firmar", {"path": path, "params": {k: str(v) for k, v in params.items() if k not in ("sign", "access_token")}, "body": body_str})
        return r.get("sign", "")
    entrada = path + "".join(f"{k}{v}" for k, v in sorted(params.items()) if k not in ("sign", "access_token"))
    if body_str:
        entrada += body_str
    entrada = TIKTOK_APP_SECRET + entrada + TIKTOK_APP_SECRET
    return hmac.new(TIKTOK_APP_SECRET.encode("utf-8"), entrada.encode("utf-8"), hashlib.sha256).hexdigest()


def _tiktok_api(method: str, path: str, access_token: str,
                body: dict = None, extra_params: dict = None) -> dict:
    """Petición firmada a TikTok Shop Open API (versiones 202309 en adelante)."""
    params = {"app_key": TIKTOK_APP_KEY, "timestamp": str(int(time.time()))}
    if extra_params:
        params.update(extra_params)
    body_str = json.dumps(body, separators=(",", ":")) if body else ""
    params["sign"] = _sign(path, params, body_str)

    url = TIKTOK_API_BASE + path + "?" + urllib.parse.urlencode(params)
    data = body_str.encode("utf-8") if body_str else None
    headers = {"Content-Type": "application/json", "x-tts-access-token": access_token}
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except Exception:
            return {"code": e.code, "message": f"HTTP {e.code}"}


def _pedir_token(url: str, params: dict) -> dict:
    """GET a los endpoints de token (get / refresh). El secreto viaja en la consulta, como lo define TikTok."""
    full = url + "?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(urllib.request.Request(full, method="GET"), timeout=20) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except Exception:
            return {"code": e.code, "message": f"HTTP {e.code}"}


def _vence_en(token: dict) -> int:
    """access_token_expire_in es una marca de tiempo Unix (no segundos de vigencia)."""
    exp = int(token.get("access_token_expire_in", 0) or 0)
    return exp if exp > 10**9 else int(token.get("obtained_at", 0) or 0) + exp


def _token_vigente() -> str:
    """Devuelve un access_token válido; si le queda menos de un día intenta renovarlo con el refresh_token."""
    token = _load_token()
    if not token or not token.get("access_token"):
        return ""
    if time.time() > _vence_en(token) - 86400 and token.get("refresh_token"):
        if _modo_copia():
            res = _al_broker("/tiktok/broker/refrescar", {"refresh_token": token["refresh_token"]})
        else:
            res = _pedir_token(TIKTOK_REFRESH_URL, {
                "app_key": TIKTOK_APP_KEY, "app_secret": TIKTOK_APP_SECRET,
                "refresh_token": token["refresh_token"], "grant_type": "refresh_token",
            })
        if res.get("code") == 0:
            nuevo = res.get("data", {})
            nuevo["obtained_at"] = int(time.time())
            _save_token(nuevo)
            token = nuevo
    return token.get("access_token", "") if time.time() < _vence_en(token) else ""


# ── Endpoints ──────────────────────────────────────────────────────────────

@router.get("/authorize")
def authorize():
    """Devuelve la URL de autorización para conectar tu tienda TikTok Shop (entrar con la cuenta administradora del Seller Center)."""
    params = {"service_id": TIKTOK_SERVICE_ID, "state": ("cli:" + TIKTOK_CLIENTE_CODIGO) if _modo_copia() else "zapatillasmay"}
    url = TIKTOK_AUTH_URL + "?" + urllib.parse.urlencode(params)
    return {
        "auth_url": url,
        "instruccion": "Abre esta URL en tu navegador y autoriza la tienda TikTok Shop."
    }


@router.get("/callback")
def callback(code: str = None, state: str = None, error: str = None):
    """Recibe el código de autorización de TikTok y lo canjea por access_token y refresh_token."""
    if error or not code or code == "null":
        return JSONResponse(
            status_code=400,
            content={"error": f"TikTok devolvio error: {error or 'sin codigo'}"}
        )
    try:
        result = _pedir_token(TIKTOK_TOKEN_URL, {
            "app_key": TIKTOK_APP_KEY, "app_secret": TIKTOK_APP_SECRET,
            "auth_code": code, "grant_type": "authorized_code",
        })
        if state and str(state).startswith("cli:"):
            # Autorizacion de una COPIA de un cliente: se entrega el acceso a SU copia; aqui no se guarda nada
            import tiktok_broker
            cli = tiktok_broker.cliente_por_codigo(str(state)[4:])
            if not cli:
                return JSONResponse(status_code=404, content={"error": "Cliente desconocido: pide un enlace nuevo desde tu panel"})
            if result.get("code") != 0:
                return JSONResponse(status_code=400, content={"error": "No se pudo obtener el token", "detalle": {"code": result.get("code"), "message": result.get("message")}})
            token_data = result.get("data", {})
            token_data["obtained_at"] = int(time.time())
            r = tiktok_broker.post_firmado(cli["url_api"] + "/tiktok/instalar-token", cli["codigo"], cli["secreto"], {"token": token_data})
            if not r.get("ok"):
                return JSONResponse(status_code=502, content={"error": "TikTok autorizo, pero no se pudo entregar el acceso a tu copia del sistema", "detalle": r.get("error")})
            try:
                if token_data.get("open_id"):
                    supabase_patch(f"clientes_sistema?codigo=eq.{urllib.parse.quote(cli['codigo'], safe='')}", {"tiktok_open_id": str(token_data["open_id"])})
            except Exception as e:
                print(f"[tiktok] no se pudo recordar la tienda del cliente: {e}")
            destino = (cli.get("url_panel") or cli["url_api"]) + "/?tiktok_connected=1&shop=" + urllib.parse.quote(str(token_data.get("seller_name") or "TikTok Shop"))
            return RedirectResponse(url=destino, status_code=302)
        if result.get("code") == 0:
            token_data = result.get("data", {})
            token_data["obtained_at"] = int(time.time())
            # El acceso se guarda como el de ESTE sistema solo si es la misma tienda (renovacion) o si todavia no hay ninguna conectada.
            # Si autoriza OTRA tienda (por ejemplo, desde la tienda de apps de TikTok), NO se pisa el acceso del dueno: queda pendiente
            # para asignarla a la copia de ese cliente desde el panel.
            actual = _load_token() or {}
            misma = bool(actual.get("open_id")) and actual.get("open_id") == token_data.get("open_id")
            if actual.get("access_token") and not misma:
                import tiktok_broker
                nombre_tienda = str(token_data.get("seller_name") or token_data.get("open_id") or "")[:200]
                # ¿Esa tienda es de un cliente que ya renta el sistema? Se reconoce por la tienda de TikTok que ya conecto antes.
                cli = None
                try:
                    if token_data.get("open_id"):
                        filas = supabase_get(f"clientes_sistema?tiktok_open_id=eq.{urllib.parse.quote(str(token_data['open_id']), safe='')}&activo=eq.true&limit=1") or []
                        cli = filas[0] if filas else None
                except Exception as e:
                    print(f"[tiktok] no se pudo buscar al cliente por su tienda: {e}")
                if cli:
                    r = tiktok_broker.post_firmado(cli["url_api"] + "/tiktok/instalar-token", cli["codigo"], cli["secreto"], {"token": token_data})
                    if r.get("ok"):
                        return RedirectResponse(url=(cli.get("url_panel") or cli["url_api"]) + "/?tiktok_connected=1&shop=" + urllib.parse.quote(nombre_tienda or "TikTok Shop"), status_code=302)
                    print(f"[tiktok] no se pudo entregar el acceso al cliente {cli.get('codigo')}: {r.get('error')}")
                    return JSONResponse(status_code=502, content={"error": "TikTok autorizo, pero no se pudo entregar el acceso a tu sistema. Escribenos por WhatsApp y lo resolvemos."})
                # No es cliente: NO se guarda su acceso a TikTok (solo queda el aviso de que alguien la probo) y se le manda a conocer / rentar el sistema.
                try:
                    supabase_post("tiktok_autorizaciones_pendientes", {"vendedor": nombre_tienda, "token": {}})
                    from routers.push import enviar_push
                    enviar_push("TikTok: una tienda probo tu app", f"{nombre_tienda or 'Un vendedor'} autorizo ERP MAY pero no es cliente. Se le mando a la pagina para rentar.", url="/?modulo=conexiones", sitio="panel")
                except Exception as e:
                    print(f"[tiktok] no se pudo registrar el aviso de la autorizacion: {e}")
                return RedirectResponse(url="https://zapatillasmay.mx/sistema-para-zapaterias?origen=tiktok&tienda=" + urllib.parse.quote(nombre_tienda[:80]), status_code=302)
            _save_token(token_data)
            seller = token_data.get("seller_name") or token_data.get("open_id", "TikTok Shop")
            return RedirectResponse(
                url=f"https://portal.zapatillasmay.mx/?tiktok_connected=1&shop={urllib.parse.quote(seller)}",
                status_code=302
            )
        return JSONResponse(
            status_code=400,
            content={"error": "No se pudo obtener el token", "detalle": {"code": result.get("code"), "message": result.get("message")}}
        )
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


# ── Intermediario central (solo corre en el servidor central, el que tiene el secreto de la app) ──────────────────────────────
@router.post("/broker/firmar")
async def broker_firmar(request: Request):
    """Una copia pide la firma de una llamada a TikTok. Solo firma: el acceso (token) de la copia nunca pasa por aqui."""
    import tiktok_broker
    cuerpo = await request.body()
    cli, datos, motivo = tiktok_broker.verificar_cliente(request.headers.get("x-cliente", ""), cuerpo, request.headers.get("x-firma", ""))
    if not cli:
        return JSONResponse(status_code=401, content={"error": motivo})
    path = str(datos.get("path") or "")
    if not path.startswith("/") or len(path) > 300 or not isinstance(datos.get("params"), dict):
        return JSONResponse(status_code=400, content={"error": "peticion invalida"})
    return {"sign": _sign(path, {k: str(v) for k, v in datos["params"].items()}, str(datos.get("body") or ""))}


@router.post("/broker/refrescar")
async def broker_refrescar(request: Request):
    """Una copia pide renovar su acceso a TikTok (la renovacion usa el secreto de la app)."""
    import tiktok_broker
    cuerpo = await request.body()
    cli, datos, motivo = tiktok_broker.verificar_cliente(request.headers.get("x-cliente", ""), cuerpo, request.headers.get("x-firma", ""))
    if not cli:
        return JSONResponse(status_code=401, content={"error": motivo})
    rt = str(datos.get("refresh_token") or "")
    if not rt:
        return JSONResponse(status_code=400, content={"error": "falta refresh_token"})
    return _pedir_token(TIKTOK_REFRESH_URL, {"app_key": TIKTOK_APP_KEY, "app_secret": TIKTOK_APP_SECRET, "refresh_token": rt, "grant_type": "refresh_token"})


@router.get("/broker/clientes")
def broker_clientes(_admin=Depends(require_admin)):
    filas = supabase_get("clientes_sistema?select=id,codigo,nombre,url_api,url_panel,activo,notas,creado_at&order=creado_at.desc") or []
    return filas


@router.post("/broker/clientes")
def broker_crear_cliente(datos: dict, _admin=Depends(require_admin)):
    """Da de alta una copia de un cliente. Devuelve su codigo y su secreto UNA sola vez: van en las variables de esa copia."""
    import tiktok_broker
    nombre, url_api = str(datos.get("nombre") or "").strip(), str(datos.get("url_api") or "").strip()
    if not nombre or not url_api.startswith("https://"):
        return JSONResponse(status_code=400, content={"error": "Falta el nombre o la direccion del servidor de la copia (https://...)"})
    return tiktok_broker.crear_cliente(nombre, url_api, str(datos.get("url_panel") or ""))


@router.patch("/broker/clientes/{codigo}")
def broker_cliente_estado(codigo: str, datos: dict, _admin=Depends(require_admin)):
    if "activo" not in datos:
        return JSONResponse(status_code=400, content={"error": "indica activo=true o activo=false"})
    supabase_patch(f"clientes_sistema?codigo=eq.{urllib.parse.quote(codigo, safe='')}", {"activo": bool(datos["activo"])})
    return {"ok": True}


@router.get("/broker/pendientes")
def broker_pendientes(_admin=Depends(require_admin)):
    """Tiendas que autorizaron la app (por ejemplo desde la tienda de apps de TikTok) y todavia no se asignan a la copia de un cliente."""
    return supabase_get("tiktok_autorizaciones_pendientes?asignada_a=is.null&select=id,vendedor,creado_at&order=creado_at.desc") or []


@router.post("/broker/pendientes/{pid}/asignar")
def broker_asignar_pendiente(pid: str, datos: dict, _admin=Depends(require_admin)):
    """Entrega el acceso de esa tienda a la copia del cliente indicado (codigo) y borra el acceso guardado aqui."""
    import tiktok_broker
    cli = tiktok_broker.cliente_por_codigo(str(datos.get("codigo") or ""))
    if not cli:
        return JSONResponse(status_code=404, content={"error": "Cliente desconocido o desactivado"})
    filas = supabase_get(f"tiktok_autorizaciones_pendientes?id=eq.{urllib.parse.quote(pid, safe='')}&asignada_a=is.null&select=id,token&limit=1") or []
    if not filas:
        return JSONResponse(status_code=404, content={"error": "No hay esa autorizacion pendiente"})
    r = tiktok_broker.post_firmado(cli["url_api"] + "/tiktok/instalar-token", cli["codigo"], cli["secreto"], {"token": filas[0]["token"]})
    if not r.get("ok"):
        return JSONResponse(status_code=502, content={"error": "No se pudo entregar el acceso a esa copia", "detalle": r.get("error")})
    supabase_patch(f"tiktok_autorizaciones_pendientes?id=eq.{urllib.parse.quote(pid, safe='')}", {"asignada_a": cli["codigo"], "token": {}})
    return {"ok": True, "entregado_a": cli["nombre"]}


# ── Copia de un cliente: recibe del central el acceso que TikTok autorizo ─────────────────────────────────────────────────
@router.post("/instalar-token")
async def instalar_token(request: Request):
    """Solo en una COPIA: el central entrega aqui el acceso a TikTok recien autorizado (firmado con el secreto de esta copia)."""
    if not _modo_copia():
        return JSONResponse(status_code=404, content={"error": "no disponible"})
    import tiktok_broker, json as _json
    cuerpo = await request.body()
    if request.headers.get("x-cliente", "") != TIKTOK_CLIENTE_CODIGO or not tiktok_broker.firma_valida(TIKTOK_CLIENTE_SECRETO, cuerpo, request.headers.get("x-firma", "")):
        return JSONResponse(status_code=401, content={"error": "firma invalida"})
    try:
        datos = _json.loads(cuerpo or b"{}")
    except Exception:
        return JSONResponse(status_code=400, content={"error": "cuerpo invalido"})
    if abs(time.time() - float(datos.get("ts") or 0)) > tiktok_broker.TOLERANCIA_SEG or not isinstance(datos.get("token"), dict) or not datos["token"].get("access_token"):
        return JSONResponse(status_code=400, content={"error": "peticion vencida o sin acceso"})
    _save_token(datos["token"])
    return {"ok": True}


@router.get("/status")
def status():
    """Verifica si la tienda TikTok Shop esta conectada."""
    token = _load_token()
    if not token:
        return {"connected": False, "message": "No hay tienda TikTok conectada"}
    expires_at = _vence_en(token)
    expired = time.time() > expires_at
    return {
        "connected":  not expired,
        "expired":    expired,
        "shop":       token.get("seller_name", ""),
        "shop_id":    token.get("open_id", ""),
        "expires_at": expires_at,
        "scopes":     token.get("granted_scopes", []),
    }


@router.get("/diagnostico")
def diagnostico(_staff=Depends(require_staff)):
    """Prueba de SOLO LECTURA: confirma que la app tiene acceso (tiendas autorizadas y 3 productos de ejemplo). No escribe nada en TikTok."""
    if not TIKTOK_APP_KEY or not TIKTOK_APP_SECRET:
        return JSONResponse(status_code=500, content={"error": "Faltan TIKTOK_APP_KEY / TIKTOK_APP_SECRET en el servidor"})
    access = _token_vigente()
    if not access:
        return JSONResponse(status_code=401, content={"error": "Sin token vigente: abre /tiktok/authorize y autoriza la tienda"})
    salida = {"scopes_autorizados": (_load_token() or {}).get("granted_scopes", [])}
    try:
        r = _tiktok_api("GET", "/authorization/202309/shops", access)
        salida["tiendas_codigo"] = r.get("code")
        salida["tiendas_mensaje"] = r.get("message")
        tiendas = (r.get("data") or {}).get("shops") or []
        salida["tiendas"] = [{"nombre": s.get("name"), "region": s.get("region"), "tipo": s.get("seller_type"), "id": s.get("id")} for s in tiendas]
        if tiendas:
            cipher = tiendas[0].get("cipher", "")
            p = _tiktok_api("POST", "/product/202309/products/search", access,
                            body={}, extra_params={"page_size": "3", "shop_cipher": cipher})
            salida["productos_codigo"] = p.get("code")
            salida["productos_mensaje"] = p.get("message")
            d = p.get("data") or {}
            salida["productos_total"] = d.get("total_count")
            salida["productos_ejemplo"] = [{"id": x.get("id"), "titulo": (x.get("title") or "")[:60], "estado": x.get("status")} for x in (d.get("products") or [])]
    except Exception as e:
        salida["error"] = str(e)
    return salida


# ── Lectura de TikTok Shop para la pantalla del panel (SOLO LECTURA: nada de esto escribe en TikTok) ──────────────────────────
def _contexto_tienda():
    """((access_token, tienda), None) de la tienda conectada, o (None, JSONResponse con el error)."""
    access = _token_vigente()
    if not access:
        return None, JSONResponse(status_code=401, content={"error": "Sin token vigente de TikTok: autoriza la tienda otra vez"})
    r = _tiktok_api("GET", "/authorization/202309/shops", access)
    tiendas = (r.get("data") or {}).get("shops") or []
    if not tiendas:
        return None, JSONResponse(status_code=502, content={"error": "TikTok no devolvio tiendas", "detalle": r.get("message")})
    return (access, tiendas[0]), None


def _catalogo_tiktok(access, cipher, forzar=False):
    """Todos los productos de TikTok (con SKUs, existencias y precios), paginado, con cache de 30 min (leerlo completo son decenas de consultas a TikTok)."""
    from cache import cache_get, cache_set
    if not forzar:
        c = cache_get("tiktok_catalogo")
        if c is not None:
            return c, None
    productos, token_pag, paginas = [], "", 0
    while True:
        extra = {"page_size": "100", "shop_cipher": cipher}
        if token_pag:
            extra["page_token"] = token_pag
        p = _tiktok_api("POST", "/product/202309/products/search", access, body={}, extra_params=extra)
        if p.get("code") != 0:
            return None, {"codigo": p.get("code"), "mensaje": p.get("message")}
        d = p.get("data") or {}
        productos.extend(d.get("products") or [])
        paginas += 1
        token_pag = d.get("next_page_token") or ""
        if not token_pag or paginas >= 40:
            break
    cache_set("tiktok_catalogo", productos, ttl=1800)
    return productos, None


def _resumen_producto(p):
    skus = p.get("skus") or []
    stock = 0
    precios = []
    sin_sku = 0
    for s in skus:
        stock += sum(int(i.get("quantity") or 0) for i in (s.get("inventory") or []))
        pr = (s.get("price") or {}).get("tax_exclusive_price") or (s.get("price") or {}).get("sale_price")
        try:
            if pr is not None:
                precios.append(float(pr))
        except (TypeError, ValueError):
            pass
        if not (s.get("seller_sku") or "").strip():
            sin_sku += 1
    return {
        "id": p.get("id"), "titulo": p.get("title") or "", "estado": p.get("status") or "",
        "skus": len(skus), "sin_sku": sin_sku, "stock": stock,
        "precio_min": min(precios) if precios else None, "precio_max": max(precios) if precios else None,
        "creado": p.get("create_time"), "actualizado": p.get("update_time"),
        "sku_ejemplo": next(((s.get("seller_sku") or "") for s in skus if s.get("seller_sku")), ""),
    }


@router.get("/resumen")
def tiktok_resumen(refrescar: bool = False, _staff=Depends(require_staff)):
    """Tarjetas de la pantalla: tienda, conexion, productos por estado, SKUs, existencias y pedidos de los ultimos 30 dias."""
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    token = _load_token() or {}
    productos, e = _catalogo_tiktok(access, tienda.get("cipher", ""), forzar=refrescar)
    if productos is None:
        return JSONResponse(status_code=502, content={"error": "TikTok rechazo la lista de productos", **e})
    por_estado, skus, stock, sin_sku = {}, 0, 0, 0
    for p in productos:
        r = _resumen_producto(p)
        por_estado[r["estado"]] = por_estado.get(r["estado"], 0) + 1
        skus += r["skus"]; stock += r["stock"]; sin_sku += r["sin_sku"]
    salida = {
        "conectado": True,
        "tienda": {"nombre": tienda.get("name"), "region": tienda.get("region"), "tipo": tienda.get("seller_type"), "id": tienda.get("id")},
        "token_vence": _vence_en(token), "permisos": len(token.get("granted_scopes") or []),
        "productos": {"total": len(productos), "por_estado": por_estado, "skus": skus, "stock_total": stock, "skus_sin_sku_vendedor": sin_sku},
        "sync_existencias_activa": TIKTOK_SYNC_ACTIVO,
    }
    ahora = int(time.time())
    o = _tiktok_api("POST", "/order/202309/orders/search", access,
                    body={"create_time_ge": ahora - 30 * 86400, "create_time_lt": ahora},
                    extra_params={"page_size": "100", "shop_cipher": tienda.get("cipher", ""), "sort_field": "create_time", "sort_order": "DESC"})
    if o.get("code") == 0:
        ords = (o.get("data") or {}).get("orders") or []
        est = {}
        total = 0.0
        for x in ords:
            est[x.get("status") or "?"] = est.get(x.get("status") or "?", 0) + 1
            try:
                total += float(((x.get("payment") or {}).get("total_amount")) or 0)
            except (TypeError, ValueError):
                pass
        salida["pedidos_30d"] = {"n": len(ords), "hay_mas": bool((o.get("data") or {}).get("next_page_token")), "por_estado": est, "total": round(total, 2)}
    else:
        salida["pedidos_30d"] = {"error": o.get("message"), "codigo": o.get("code")}
    return salida


@router.get("/productos")
def tiktok_productos(q: str = "", estado: str = "", pagina: int = 1, por_pagina: int = 50, refrescar: bool = False, _staff=Depends(require_staff)):
    """Lista de productos de TikTok (filtro por texto/SKU y por estado), con existencias y rango de precios."""
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    productos, e = _catalogo_tiktok(access, tienda.get("cipher", ""), forzar=refrescar)
    if productos is None:
        return JSONResponse(status_code=502, content={"error": "TikTok rechazo la lista de productos", **e})
    filas = [_resumen_producto(p) for p in productos]
    nq = (q or "").strip().lower()
    if nq:
        ids_por_sku = {}
        for p in productos:
            for s in p.get("skus") or []:
                if nq in (s.get("seller_sku") or "").lower():
                    ids_por_sku[p.get("id")] = True
        filas = [f for f in filas if nq in f["titulo"].lower() or f["id"] in ids_por_sku or nq in str(f["id"])]
    if estado:
        filas = [f for f in filas if f["estado"] == estado]
    filas.sort(key=lambda f: f.get("actualizado") or 0, reverse=True)
    por_pagina = max(1, min(int(por_pagina), 200))
    ini = (max(1, int(pagina)) - 1) * por_pagina
    return {"total": len(filas), "pagina": pagina, "por_pagina": por_pagina, "productos": filas[ini:ini + por_pagina]}


@router.get("/producto/{producto_id}")
def tiktok_producto(producto_id: str, crudo: bool = False, _staff=Depends(require_staff)):
    """Detalle de un producto de TikTok (fotos, descripcion, SKUs con existencias y precio) junto con las fotos que tiene el ERP del mismo modelo."""
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    r = _tiktok_api("GET", f"/product/202309/products/{producto_id}", access, extra_params={"shop_cipher": tienda.get("cipher", "")})
    if r.get("code") != 0:
        return JSONResponse(status_code=502, content={"error": "TikTok no entrego el producto", "codigo": r.get("code"), "mensaje": r.get("message")})
    d = r.get("data") or {}
    salida = {
        "id": d.get("id"), "titulo": d.get("title"), "estado": d.get("status"),
        "fotos": [(i.get("urls") or [i.get("thumb_urls", [None])[0]])[0] if isinstance(i, dict) else i for i in (d.get("main_images") or [])],
        "descripcion": (d.get("description") or "")[:600],
        "categoria": [c.get("local_name") or c.get("name") for c in (d.get("category_chains") or [])],
        "skus": [{"id": s.get("id"), "seller_sku": s.get("seller_sku"), "precio": (s.get("price") or {}).get("tax_exclusive_price") or (s.get("price") or {}).get("sale_price"),
                  "existencias": sum(int(i.get("quantity") or 0) for i in (s.get("inventory") or [])),
                  "atributos": [(a.get("name"), a.get("value_name")) for a in (s.get("sales_attributes") or [])]} for s in (d.get("skus") or [])],
    }
    # Fotos del ERP para el mismo modelo (el SKU del vendedor empieza con el sku_interno: LETRA-TIPO-NNNN)
    try:
        sku0 = next(((s.get("seller_sku") or "") for s in (d.get("skus") or []) if s.get("seller_sku")), "")
        partes = sku0.split("-")
        sku_int = "-".join(partes[:3]) if len(partes) >= 3 else ""
        if sku_int:
            prod = supabase_get(f"productos?sku_interno=eq.{urllib.parse.quote(sku_int, safe='')}&select=id,nombre,imagen_principal&limit=1") or []
            if prod:
                vs = supabase_get(f"variantes?producto_id=eq.{prod[0]['id']}&activa=eq.true&select=color,foto_url,imagenes") or []
                fotos_erp = {}
                for v in vs:
                    lista = [u for u in ([v.get("foto_url")] + list(v.get("imagenes") or [])) if u]
                    fotos_erp.setdefault(v.get("color") or "", [])
                    for u in lista:
                        if u not in fotos_erp[v.get("color") or ""]:
                            fotos_erp[v.get("color") or ""].append(u)
                salida["erp"] = {"sku_interno": sku_int, "nombre": prod[0].get("nombre"), "fotos_por_color": fotos_erp,
                                 "total_fotos": sum(len(x) for x in fotos_erp.values())}
    except Exception as e:
        salida["erp_error"] = str(e)[:120]
    if crudo:
        salida["crudo"] = d
    return salida


@router.get("/pedidos")
def tiktok_pedidos(dias: int = 30, estado: str = "", crudo: bool = False, _staff=Depends(require_staff)):
    """Pedidos de TikTok Shop de los ultimos N dias (maximo 100 por consulta)."""
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    ahora = int(time.time())
    cuerpo = {"create_time_ge": ahora - max(1, min(int(dias), 90)) * 86400, "create_time_lt": ahora}
    if estado:
        cuerpo["order_status"] = estado
    o = _tiktok_api("POST", "/order/202309/orders/search", access, body=cuerpo,
                    extra_params={"page_size": "100", "shop_cipher": tienda.get("cipher", ""), "sort_field": "create_time", "sort_order": "DESC"})
    if o.get("code") != 0:
        return JSONResponse(status_code=502, content={"error": "TikTok rechazo la busqueda de pedidos", "codigo": o.get("code"), "mensaje": o.get("message")})
    d = o.get("data") or {}
    filas = []
    for x in d.get("orders") or []:
        pago = x.get("payment") or {}
        items = x.get("line_items") or []
        filas.append({
            "id": x.get("id"), "estado": x.get("status"), "creado": x.get("create_time"),
            "total": pago.get("total_amount"), "moneda": pago.get("currency"),
            "pares": len(items),
            "articulos": [{"producto": (i.get("product_name") or "")[:60], "sku": i.get("seller_sku"), "variante": i.get("sku_name")} for i in items][:6],
            "paqueteria": x.get("shipping_provider"), "guia": x.get("tracking_number"),
            "pago_metodo": x.get("payment_method_name"),
        })
    salida = {"total_en_pagina": len(filas), "hay_mas": bool(d.get("next_page_token")), "pedidos": filas}
    if crudo and d.get("orders"):
        x = dict(d["orders"][0]); x.pop("recipient_address", None); x.pop("buyer_email", None); x.pop("buyer_message", None)
        salida["primer_pedido_crudo"] = x
    return salida


@router.get("/devoluciones")
def tiktok_devoluciones(dias: int = 90, crudo: bool = False, _staff=Depends(require_staff)):
    """Devoluciones y reembolsos de TikTok Shop."""
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    ahora = int(time.time())
    r = _tiktok_api("POST", "/return_refund/202309/returns/search", access,
                    body={"create_time_ge": ahora - max(1, min(int(dias), 180)) * 86400, "create_time_lt": ahora},
                    extra_params={"page_size": "50", "shop_cipher": tienda.get("cipher", "")})
    if r.get("code") != 0:
        return JSONResponse(status_code=502, content={"error": "TikTok rechazo la busqueda de devoluciones", "codigo": r.get("code"), "mensaje": r.get("message")})
    d = r.get("data") or {}
    lista = d.get("return_orders") or d.get("returns") or []
    salida = {"total_en_pagina": len(lista), "devoluciones": [{
        "id": x.get("id") or x.get("return_id"), "pedido": x.get("order_id"), "estado": x.get("status") or x.get("return_status"),
        "tipo": x.get("return_type"), "motivo": x.get("return_reason_text") or x.get("return_reason"), "creado": x.get("create_time"),
        "monto": ((x.get("refund_amount") or {}).get("refund_total") if isinstance(x.get("refund_amount"), dict) else x.get("refund_amount")),
    } for x in lista]}
    if crudo and lista:
        salida["primera_crudo"] = lista[0]
    return salida


# ─── Devoluciones de TikTok por confirmar (igual que Mercado Libre y SHEIN) ──────────────────────────────────────────────────
# Cuando TikTok da por completada una devolución con envío de regreso, el par debe estar en el negocio: aparece en el panel y la dueña revisa el
# par y confirma con un clic. Solo entonces se suma al inventario (un par dañado o que no llega no es existencia). Nunca se suma solo.
_ULT_SYNC_DEV_TK = [0.0]
_DIAS_RECIENTES_PRIMERA_VEZ = 14     # al activarse, lo completado hace más de esto se marca «historica» (probablemente ya se acomodó a mano)


def _items_devolucion_tiktok(x: dict) -> list:
    """Renglones devueltos -> variante del ERP, por el SKU del vendedor (seller_sku = SKU de la variante)."""
    cuenta, nombres = {}, {}
    for li in x.get("return_line_items") or []:
        sku = (li.get("seller_sku") or "").strip()
        cuenta[sku] = cuenta.get(sku, 0) + 1
        nombres.setdefault(sku, (li.get("product_name") or "", li.get("sku_name") or "", li.get("product_image") or {}))
    items = []
    for sku, n in cuenta.items():
        v = None
        if sku:
            filas = supabase_get(f"variantes?sku=ilike.{urllib.parse.quote(sku)}&select=id,sku,color,talla,foto_url,producto_id,productos(nombre,sku_interno,imagen_principal)&limit=1") or []
            v = filas[0] if filas else None
        p = (v or {}).get("productos") or {}
        nom = nombres.get(sku) or ("", "", {})
        foto = (v or {}).get("foto_url") or p.get("imagen_principal") or (nom[2].get("url") if isinstance(nom[2], dict) else None)
        items.append({"variante_id": v["id"] if v else None, "cantidad": n, "producto": p.get("nombre") or nom[0] or sku,
                      "sku": p.get("sku_interno"), "color": (v or {}).get("color"), "talla": (v or {}).get("talla"), "foto": foto})
    return items


def _hacer_sync_devoluciones_tiktok(forzar: bool = False) -> dict:
    resultado = {"revisadas": 0, "nuevas": 0, "por_confirmar": 0, "errores": []}
    if not forzar and time.time() - _ULT_SYNC_DEV_TK[0] < 3300:
        resultado["omitido"] = "se revisó hace menos de una hora"
        return resultado
    _ULT_SYNC_DEV_TK[0] = time.time()
    try:
        ctx, err = _contexto_tienda()
        if err:
            resultado["errores"].append({"detalle": "sin conexión con TikTok"})
            return resultado
        access, tienda = ctx
        primera = not (supabase_get("tiktok_devoluciones?select=return_id&limit=1") or [])
        ahora = int(time.time())
        r = _tiktok_api("POST", "/return_refund/202309/returns/search", access,
                        body={"create_time_ge": ahora - 90 * 86400, "create_time_lt": ahora},
                        extra_params={"page_size": "50", "shop_cipher": tienda.get("cipher", "")})
        if r.get("code") != 0:
            resultado["errores"].append({"codigo": r.get("code"), "mensaje": str(r.get("message"))[:200]})
            return resultado
        lista = (r.get("data") or {}).get("return_orders") or (r.get("data") or {}).get("returns") or []
        for x in lista:
            rid = str(x.get("return_id") or x.get("id") or "")
            if not rid:
                continue
            resultado["revisadas"] += 1
            estado_tk = x.get("return_status") or x.get("status") or ""
            previa = supabase_get(f"tiktok_devoluciones?return_id=eq.{rid}&select=return_id,estado") or []
            if (x.get("return_type") or "") != "RETURN_AND_REFUND":
                if previa and previa[0].get("estado") == "en_camino":
                    # Diagnóstico: una que seguíamos «en camino» cambió de tipo; se deja anotado por qué ya no se procesa.
                    supabase_patch(f"tiktok_devoluciones?return_id=eq.{rid}", {"status_tiktok": f"{estado_tk} | tipo={x.get('return_type')} | rapido={x.get('is_quick_refund')}"[:200]})
                continue          # cambio o reembolso sin devolución: no hay par que sumar. OJO: el «reembolso rápido» de TikTok devuelve el dinero al instante, pero el comprador igual regresa el par
            if previa and previa[0].get("estado") in ("por_confirmar", "sumada", "descartada", "historica"):
                continue
            if estado_tk in ("AWAITING_BUYER_SHIP", "BUYER_SHIPPED_ITEM") or "PENDING" in estado_tk:
                estado = "en_camino"
            elif estado_tk.endswith("COMPLETE") and (x.get("return_tracking_number") or x.get("is_quick_refund") or (previa and previa[0].get("estado") == "en_camino")):
                # Una devolución que ya veníamos siguiendo «en camino» y TikTok marca completada: el comprador sí envió el par, aunque TikTok
                # no traiga el número de guía en ese campo (antes se descartaba en silencio y nunca aparecía para confirmar).
                creada = int(x.get("create_time") or 0)
                reciente = creada >= ahora - _DIAS_RECIENTES_PRIMERA_VEZ * 86400
                estado = "historica" if (primera and not reciente) else "por_confirmar"
            else:
                resultado.setdefault("omitidas", []).append({"return_id": rid, "estado": estado_tk, "con_guia": bool(x.get("return_tracking_number"))})
                if previa and previa[0].get("estado") == "en_camino":
                    supabase_patch(f"tiktok_devoluciones?return_id=eq.{rid}", {"status_tiktok": f"{estado_tk} | omitida | guia={bool(x.get('return_tracking_number'))}"[:200]})
                continue          # cancelada, rechazada o sin guía
            items = _items_devolucion_tiktok(x)
            fila = {"return_id": rid, "order_id": str(x.get("order_id") or ""), "estado": estado, "status_tiktok": estado_tk,
                    "items": items, "varios": len(items) > 1 or sum(i["cantidad"] for i in items) > 1,
                    "actualizada_at": __import__("datetime").datetime.utcnow().isoformat() + "Z"}
            if previa:
                supabase_patch(f"tiktok_devoluciones?return_id=eq.{rid}", {k: v for k, v in fila.items() if k != "return_id"})
            else:
                supabase_post("tiktok_devoluciones", fila)
                resultado["nuevas"] += 1
            if estado == "por_confirmar":
                resultado["por_confirmar"] += 1
    except Exception as e:
        resultado["errores"].append({"error_general": str(e)[:300]})
    return resultado


@router.get("/devoluciones/por-confirmar")
def tiktok_devoluciones_por_confirmar(_staff=Depends(require_staff)):
    filas = supabase_get("tiktok_devoluciones?estado=in.(por_confirmar,en_camino)&order=detectada_at.desc&select=*") or []
    return {"por_confirmar": [f for f in filas if f.get("estado") == "por_confirmar"],
            "en_camino": len([f for f in filas if f.get("estado") == "en_camino"])}


@router.post("/devoluciones/sync")
def tiktok_devoluciones_sync(_staff=Depends(require_staff)):
    return _hacer_sync_devoluciones_tiktok(forzar=True)


@router.post("/devoluciones/{return_id}/confirmar")
def tiktok_devolucion_confirmar(return_id: str, body: dict = None, _staff=Depends(require_staff)):
    """El par llegó bien: se suma al inventario. El estado cambia ANTES y de forma condicional (dos clics no suman dos veces). No toca nada en TikTok."""
    import datetime as _dt
    from database import inventario_ajustar
    quien = (_staff or {}).get("email") if isinstance(_staff, dict) else None
    ganado = supabase_patch(f"tiktok_devoluciones?return_id=eq.{urllib.parse.quote(return_id)}&estado=eq.por_confirmar",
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
            "motivo": f"Devolución TikTok ({return_id}, orden {fila.get('order_id')})",
        })
        sumadas += cant
    return {"ok": True, "sumadas": sumadas}


@router.post("/devoluciones/{return_id}/descartar")
def tiktok_devolucion_descartar(return_id: str, body: dict = None, _staff=Depends(require_staff)):
    import datetime as _dt
    body = body or {}
    quien = (_staff or {}).get("email") if isinstance(_staff, dict) else None
    nota = " ".join(str(body.get("nota") or "").split())[:300] or None
    ok = supabase_patch(f"tiktok_devoluciones?return_id=eq.{urllib.parse.quote(return_id)}&estado=eq.por_confirmar",
                        {"estado": "descartada", "resuelta_at": _dt.datetime.utcnow().isoformat() + "Z", "resuelta_por": quien, "nota": nota})
    if not ok:
        return JSONResponse(status_code=409, content={"error": "Esa devolución ya se resolvió o no está por confirmar"})
    return {"ok": True}


@router.get("/finanzas")
def tiktok_finanzas(crudo: bool = False, _staff=Depends(require_staff)):
    """Estados de cuenta (liquidaciones) recientes de TikTok Shop."""
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    r = _tiktok_api("GET", "/finance/202309/statements", access,
                    extra_params={"shop_cipher": tienda.get("cipher", ""), "sort_field": "statement_time", "sort_order": "DESC", "page_size": "20"})
    if r.get("code") != 0:
        return JSONResponse(status_code=502, content={"error": "TikTok rechazo la consulta de finanzas", "codigo": r.get("code"), "mensaje": r.get("message")})
    d = r.get("data") or {}
    lista = d.get("statements") or []
    salida = {"total_en_pagina": len(lista), "liquidaciones": [{
        "id": x.get("id"), "fecha": x.get("statement_time"), "estado": x.get("payment_status"), "moneda": x.get("currency"),
        "ingresos": x.get("revenue_amount"), "comisiones": x.get("fee_amount"), "ajustes": x.get("adjustment_amount"), "neto": x.get("settlement_amount"),
        "pago_id": x.get("payment_id"),
    } for x in lista]}
    if crudo and lista:
        salida["primera_crudo"] = lista[0]
    return salida


# ── Fotos: llevar a TikTok las fotos que el ERP ya tiene de cada modelo ───────────────────────────────────────────────────────
def _tiktok_subir_imagen(access, contenido: bytes, use_case: str = "MAIN_IMAGE"):
    """Sube UNA imagen a TikTok (multipart) y devuelve su uri. La firma no incluye el cuerpo cuando es multipart."""
    import secrets
    path = "/product/202309/images/upload"
    params = {"app_key": TIKTOK_APP_KEY, "timestamp": str(int(time.time()))}
    params["sign"] = _sign(path, params, "")
    limite = "----zm" + secrets.token_hex(12)
    cuerpo = b"".join([
        f"--{limite}\r\nContent-Disposition: form-data; name=\"data\"; filename=\"foto.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n".encode(),
        contenido, b"\r\n",
        f"--{limite}\r\nContent-Disposition: form-data; name=\"use_case\"\r\n\r\n{use_case}\r\n".encode(),
        f"--{limite}--\r\n".encode(),
    ])
    req = urllib.request.Request(TIKTOK_API_BASE + path + "?" + urllib.parse.urlencode(params), data=cuerpo, method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={limite}", "x-tts-access-token": access})
    try:
        with urllib.request.urlopen(req, timeout=40) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except Exception:
            return {"code": e.code, "message": f"HTTP {e.code}"}


def _fotos_erp_de_modelo(producto, variantes, maximo=9):
    """Fotos del ERP para el modelo: la portada primero y luego una de cada color por turnos (así la galeria muestra todos los colores),
    sin repetir, hasta `maximo` (TikTok acepta 9). Tamano 1200 px como pide TikTok."""
    from routers.tiktok_excel import _resize_cloudinary
    vistas = set()
    salida = []
    def agrega(u):
        if u and u not in vistas and len(salida) < maximo:
            vistas.add(u); salida.append(u)
    agrega(producto.get("imagen_principal"))
    colas = []
    for v in variantes:
        colas.append([x for x in ([v.get("foto_url")] + list(v.get("imagenes") or [])) if x])
    ronda = 0
    while len(salida) < maximo and any(ronda < len(c) for c in colas):
        for c in colas:
            if ronda < len(c):
                agrega(c[ronda])
        ronda += 1
    return [_resize_cloudinary(u) for u in salida]


def _producto_erp_de_tiktok(tk_producto, cargado):
    """Producto del ERP (y sus variantes) que corresponde a un producto de TikTok, por el SKU de vendedor. (None, None) si no hay."""
    from routers.tiktok_excel import _spu_de, _ALIAS_ID
    productos, vars_por_prod, _inv, inv_por_sku = cargado
    for s in tk_producto.get("skus") or []:
        sv = (s.get("seller_sku") or "").strip()
        if not sv:
            continue
        spu, _resto = _spu_de(sv, inv_por_sku)
        if spu is None:
            continue
        clave = _ALIAS_ID.get(spu, spu)
        for p in productos:
            if (p.get("sku_interno") or str(p["id"])) == clave:
                return p, vars_por_prod.get(p["id"], [])
    return None, None


def _erp_cargado():
    """_cargar_erp() con cache de 10 min: el trabajo de fotos procesa cientos de productos y no debe volver a leer todo el ERP en cada uno."""
    from cache import cache_get, cache_set
    c = cache_get("tiktok_erp_cargado")
    if c is not None:
        return c
    from routers.tiktok_excel import _cargar_erp
    c = _cargar_erp()
    cache_set("tiktok_erp_cargado", c, ttl=600)
    return c


def _fotos_hechas():
    """{tiktok_product_id} de los productos cuyas fotos (galeria y color) ya se actualizaron desde el panel."""
    try:
        return {r["tiktok_product_id"] for r in (supabase_get_all("tiktok_fotos_log?error=is.null&select=tiktok_product_id") or [])}
    except Exception:
        return set()


@router.get("/fotos-pendientes")
def tiktok_fotos_pendientes(refrescar: bool = False, _staff=Depends(require_staff)):
    """SOLO LECTURA. Modelos ACTIVOS en TikTok que tienen MENOS fotos que las que ya existen en el ERP (por ejemplo, los que se subieron con una sola foto).
    Consulta el detalle de cada producto activo (cache de 30 min)."""
    from cache import cache_get, cache_set
    if not refrescar:
        c = cache_get("tiktok_fotos_pendientes")
        if c is not None:
            return c
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    cipher = tienda.get("cipher", "")
    productos, e = _catalogo_tiktok(access, cipher)
    if productos is None:
        return JSONResponse(status_code=502, content={"error": "TikTok rechazo la lista de productos", **e})
    activos = [p for p in productos if p.get("status") == "ACTIVATE"]
    cargado = _erp_cargado()
    hechas = _fotos_hechas()
    from concurrent.futures import ThreadPoolExecutor

    def _uno(p):
        try:
            r = _tiktok_api("GET", f"/product/202309/products/{p.get('id')}", access, extra_params={"shop_cipher": cipher})
            if r.get("code") != 0:
                return {"id": p.get("id"), "titulo": p.get("title"), "error": r.get("message")}
            d = r.get("data") or {}
            n_tk = len(d.get("main_images") or [])
            prod, vars_ = _producto_erp_de_tiktok(p, cargado)
            if not prod:
                return {"id": p.get("id"), "titulo": d.get("title"), "fotos_tiktok": n_tk, "sin_modelo_erp": True}
            fotos = _fotos_erp_de_modelo(prod, vars_)
            return {"id": p.get("id"), "titulo": d.get("title"), "sku_interno": prod.get("sku_interno"),
                    "fotos_tiktok": n_tk, "fotos_erp": len(fotos), "portada_tiktok": ((d.get("main_images") or [{}])[0].get("urls") or [""])[0]}
        except Exception as ex:
            return {"id": p.get("id"), "titulo": p.get("title"), "error": str(ex)[:100]}

    with ThreadPoolExecutor(max_workers=5) as ex:
        filas = list(ex.map(_uno, activos))
    # TODOS los modelos activos ligados al ERP que todavia no se actualizan desde el panel (galeria + foto de cada color)
    # También los que ya se actualizaron antes pero que ahora tienen MÁS fotos en el ERP que en TikTok (se les subieron fotos después)
    pendientes = [f for f in filas if f.get("fotos_erp") and (str(f["id"]) not in hechas or f["fotos_erp"] > (f.get("fotos_tiktok") or 0))]
    pendientes.sort(key=lambda f: (f["fotos_tiktok"], -f["fotos_erp"]))
    salida = {
        "activos_revisados": len(filas),
        "ya_actualizados": len([f for f in filas if str(f.get("id")) in hechas and not (f.get("fotos_erp") and f["fotos_erp"] > (f.get("fotos_tiktok") or 0))]),
        "con_una_sola_foto": sum(1 for f in filas if f.get("fotos_tiktok") == 1),
        "pendientes": len(pendientes),
        "sin_modelo_erp": sum(1 for f in filas if f.get("sin_modelo_erp")),
        "con_error": sum(1 for f in filas if f.get("error")),
        "productos": pendientes,
    }
    cache_set("tiktok_fotos_pendientes", salida, ttl=1800)
    return salida


def _fotos_por_color_erp(vs):
    """{clave_color: primera_foto} de las variantes del ERP (la foto con la que TikTok muestra cada color al elegirlo)."""
    from routers.tiktok_excel import _clave_color, _resize_cloudinary
    out = {}
    for v in vs:
        k = _clave_color(v.get("color"))
        if not k or k in out:
            continue
        for u in ([v.get("foto_url")] + list(v.get("imagenes") or [])):
            if u:
                out[k] = _resize_cloudinary(u)
                break
    return out


def _es_color(a):
    """El atributo de color de un SKU: unos productos lo traen con id 100000 y otros con otro id, pero siempre se llama Color."""
    return str(a.get("id")) == "100000" or str(a.get("name") or "").strip().lower() in ("color", "colour")


def _armar_skus_con_foto_color(d, vs, subir):
    """Arma `skus` de la edicion parcial para ponerle a CADA COLOR su propia foto, conservando precio y existencias de cada SKU tal como estan en TikTok.
    Devuelve (skus, mensaje). skus=None si no se puede hacer sin riesgo (color sin foto en el ERP, SKUs mal formados...): entonces solo se cambia la galeria.
    OJO: en la edicion parcial TikTok borra los SKUs que no se mencionan y deja en blanco lo que se omite de cada SKU, por eso se mandan TODOS y completos."""
    from routers.tiktok_excel import _clave_color
    por_color = _fotos_por_color_erp(vs)
    skus_tt = d.get("skus") or []
    if not skus_tt:
        return None, "el producto no tiene SKUs"
    uri_de_clave = {}
    salida = []
    for s in skus_tt:
        attrs = s.get("sales_attributes") or []
        color = next((a for a in attrs if _es_color(a)), None)
        if not color:
            return None, "el producto no tiene atributo de color (se cambia solo la galeria)"
        clave = _clave_color(color.get("value_name"))
        foto = por_color.get(clave) or next((u for k, u in por_color.items() if k and (k.startswith(clave) or clave.startswith(k))), None)
        if not foto:
            return None, f"el color «{color.get('value_name')}» no tiene foto en el ERP (se cambia solo la galeria)"
        if clave not in uri_de_clave:
            uri = subir(foto)
            if not uri:
                return None, f"no se pudo subir la foto del color «{color.get('value_name')}»"
            uri_de_clave[clave] = uri
        precio = (s.get("price") or {})
        monto = precio.get("tax_exclusive_price") or precio.get("sale_price") or precio.get("amount")
        if not monto or not precio.get("currency"):
            return None, "TikTok no entrego el precio de un SKU"
        sku = {"id": s.get("id"), "seller_sku": s.get("seller_sku"),
               "sales_attributes": [], "price": {"amount": str(monto), "currency": precio.get("currency")}}
        for a in attrs:
            x = {"id": a.get("id"), "name": a.get("name"), "value_id": a.get("value_id"), "value_name": a.get("value_name")}
            x = {k: v for k, v in x.items() if v not in (None, "")}
            if a is color:
                x["sku_img"] = {"uri": uri_de_clave[clave]}
            sku["sales_attributes"].append(x)
        inv = [{"warehouse_id": i.get("warehouse_id"), "quantity": int(i.get("quantity") or 0)} for i in (s.get("inventory") or []) if int(i.get("quantity") or 0) >= 1]
        if inv:
            sku["inventory"] = inv
        salida.append(sku)
    return salida, f"{len(uri_de_clave)} color(es) con su foto"


def _iso_ahora():
    import datetime as _d
    return _d.datetime.now(_d.timezone.utc).isoformat()


_JOB_FOTOS = {"en_curso": False, "cancelar": False, "total": 0, "hechos": 0, "con_error": 0, "actual": "", "errores": [], "inicio": None, "fin": None}


def _correr_job_fotos(ids):
    """Procesa uno por uno (con pausa) los productos y deja el avance en _JOB_FOTOS. Si el servidor se reinicia, basta volver a iniciarlo:
    los ya hechos quedan registrados y se saltan."""
    import time as _t
    _JOB_FOTOS.update({"en_curso": True, "cancelar": False, "total": len(ids), "hechos": 0, "con_error": 0, "actual": "", "errores": [], "inicio": _t.time(), "fin": None})
    try:
        for pid in ids:
            if _JOB_FOTOS["cancelar"]:
                break
            _JOB_FOTOS["actual"] = str(pid)
            try:
                r = tiktok_actualizar_fotos(pid, confirmar=True, por_color=True, como_borrador=False, _staff=None)
                if isinstance(r, dict) and r.get("hecho"):
                    _JOB_FOTOS["hechos"] += 1
                else:
                    _JOB_FOTOS["con_error"] += 1
                    cont = getattr(r, "body", b"")
                    try:
                        msg = json.loads(cont).get("error") if cont else str(r)[:120]
                    except Exception:
                        msg = str(r)[:120]
                    _JOB_FOTOS["errores"].append({"id": pid, "error": str(msg)[:160]})
                    try:
                        supabase_post("tiktok_fotos_log", {"tiktok_product_id": str(pid), "error": str(msg)[:300], "actualizado_at": _iso_ahora()})
                    except Exception:
                        pass
            except Exception as ex:
                _JOB_FOTOS["con_error"] += 1
                _JOB_FOTOS["errores"].append({"id": pid, "error": str(ex)[:160]})
            _t.sleep(2)
    finally:
        _JOB_FOTOS.update({"en_curso": False, "fin": __import__("time").time(), "actual": ""})
        try:
            from cache import cache_set
            cache_set("tiktok_fotos_pendientes", None, ttl=1)
        except Exception:
            pass


@router.post("/fotos/actualizar-todo")
def tiktok_fotos_actualizar_todo(confirmar: bool = False, _staff=Depends(require_staff)):
    """ESCRIBE EN TIKTOK. Actualiza, en segundo plano y de uno en uno, la galeria y la foto de cada color de TODOS los modelos activos ligados al ERP
    que todavia no se actualizan desde el panel. Consulta el avance en /tiktok/fotos/progreso."""
    if not confirmar:
        return JSONResponse(status_code=400, content={"error": "Pasa confirmar=true: esto cambia las fotos reales de muchos productos en TikTok"})
    if _JOB_FOTOS["en_curso"]:
        return {"ya_en_curso": True, **{k: v for k, v in _JOB_FOTOS.items() if k != "errores"}}
    lista = tiktok_fotos_pendientes(refrescar=True, _staff=None)
    if not isinstance(lista, dict):
        return lista
    ids = [f["id"] for f in lista.get("productos", [])]
    if not ids:
        return {"iniciado": False, "mensaje": "No hay productos pendientes: todo esta actualizado"}
    import threading as _th
    _th.Thread(target=_correr_job_fotos, args=(ids,), daemon=True).start()
    return {"iniciado": True, "total": len(ids)}


@router.get("/fotos/progreso")
def tiktok_fotos_progreso(_staff=Depends(require_staff)):
    return {k: (v if k != "errores" else v[-8:]) for k, v in _JOB_FOTOS.items()}


@router.post("/fotos/cancelar")
def tiktok_fotos_cancelar(_staff=Depends(require_staff)):
    _JOB_FOTOS["cancelar"] = True
    return {"cancelando": True}


@router.post("/producto/{producto_id}/actualizar-fotos")
def tiktok_actualizar_fotos(producto_id: str, confirmar: bool = False, por_color: bool = True, como_borrador: bool = False, _staff=Depends(require_staff)):
    """ESCRIBE EN TIKTOK (fotos de ESE producto: la galeria y, con por_color=true, la foto de cada color). No cambia titulo ni texto; el precio y las
    existencias se reenvian iguales. Sin confirmar=true solo muestra que se haria. como_borrador=true (solo para un producto en BORRADOR) guarda el cambio
    como borrador y no lo publica. TikTok puede volver a revisar el producto despues de cambiarle las fotos."""
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    cipher = tienda.get("cipher", "")
    r = _tiktok_api("GET", f"/product/202309/products/{producto_id}", access, extra_params={"shop_cipher": cipher})
    if r.get("code") != 0:
        return JSONResponse(status_code=502, content={"error": "TikTok no entrego el producto", "mensaje": r.get("message")})
    d = r.get("data") or {}
    estado = d.get("status")
    if estado != "ACTIVATE" and not (como_borrador and estado == "DRAFT"):
        return JSONResponse(status_code=409, content={"error": f"El producto no esta activo en TikTok (estado {estado})"})
    prod, vars_ = _producto_erp_de_tiktok(d, _erp_cargado())
    if not prod:
        return JSONResponse(status_code=404, content={"error": "No se encontro el modelo en el ERP por el SKU de vendedor"})
    fotos = _fotos_erp_de_modelo(prod, vars_)
    n_tk = len(d.get("main_images") or [])
    colores_erp = _fotos_por_color_erp(vars_)
    resumen = {"producto": d.get("title"), "modelo_erp": prod.get("sku_interno"), "estado_tiktok": estado, "fotos_actuales_tiktok": n_tk,
               "fotos_que_se_subirian": len(fotos), "colores_con_foto_en_erp": len(colores_erp), "fotos": fotos, "por_color": por_color}
    if len(fotos) <= n_tk and not por_color:
        return {**resumen, "hecho": False, "mensaje": "TikTok ya tiene igual o mas fotos que el ERP: no hay nada que actualizar"}
    if not confirmar:
        return {**resumen, "hecho": False, "mensaje": "Vista previa. Pasa confirmar=true para subirlas a TikTok"}

    def subir(url, uso="MAIN_IMAGE"):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30) as resp:
                contenido = resp.read()
            s = _tiktok_subir_imagen(access, contenido, uso)
            return ((s.get("data") or {}).get("uri")) if s.get("code") == 0 else None
        except Exception:
            return None

    uris, fallos = [], []
    for u in fotos:
        uri = subir(u)
        if uri:
            uris.append(uri)
        else:
            fallos.append(u[-50:])
    if len(uris) < min(len(fotos), 2) and len(uris) <= n_tk:
        return JSONResponse(status_code=502, content={**resumen, "hecho": False, "error": "No se pudieron subir suficientes fotos; no se cambio nada en TikTok", "fallos": fallos})
    cuerpo = {"main_images": [{"uri": x} for x in uris]}
    nota_color = "solo galeria"
    if por_color:
        skus, nota_color = _armar_skus_con_foto_color(d, vars_, lambda url: subir(url, "ATTRIBUTE_IMAGE"))
        if skus:
            cuerpo["skus"] = skus
    if como_borrador:
        cuerpo["save_mode"] = "AS_DRAFT"
    e = _tiktok_api("POST", f"/product/202309/products/{producto_id}/partial_edit", access, body=cuerpo, extra_params={"shop_cipher": cipher})
    if e.get("code") != 0:
        return JSONResponse(status_code=502, content={**resumen, "hecho": False, "error": "TikTok rechazo el cambio de fotos", "codigo": e.get("code"), "mensaje": e.get("message"), "fallos": fallos, "por_color_nota": nota_color})
    try:
        if not como_borrador:
            supabase_post("tiktok_fotos_log", {"tiktok_product_id": str(producto_id), "sku_interno": prod.get("sku_interno"), "fotos": len(uris),
                                              "con_foto_por_color": "skus" in cuerpo, "error": None, "actualizado_at": _iso_ahora()},)
    except Exception:
        try:
            supabase_patch(f"tiktok_fotos_log?tiktok_product_id=eq.{producto_id}", {"fotos": len(uris), "con_foto_por_color": "skus" in cuerpo, "error": None, "actualizado_at": _iso_ahora()})
        except Exception as ex:
            print(f"[tiktok-fotos] no se pudo guardar el registro: {ex}")
    from cache import cache_set
    cache_set("tiktok_catalogo", None, ttl=1)
    return {**resumen, "hecho": True, "fotos_subidas": len(uris), "fallos": fallos, "por_color_nota": nota_color, "con_foto_por_color": "skus" in cuerpo,
            "respuesta_tiktok": e.get("data")}


@router.post("/precios/actualizar")
def tiktok_actualizar_precios(confirmar: bool = False, producto_tiktok: str = "", maximo: int = 400, bajar: bool = False, categoria: str = "", _admin=Depends(require_admin)):
    """ESCRIBE EN TIKTOK (solo SUBE precios de lista): pone en cada producto activo el precio de tiktok_precios.precio_tiktok (el de siempre o, si es
    mayor, el mínimo para ganar precio de corrida + $70 con campaña de $30 y afiliado al 5%). Sin confirmar=true solo muestra qué cambiaría.
    producto_tiktok=<id> limita a un producto (para probar). No toca el precio de CAMPAÑA: ese se edita en Marketing > Campañas."""
    from tiktok_precios import precio_tiktok
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    cipher = tienda.get("cipher", "")
    if producto_tiktok:
        # Un solo producto: se lee solo ese (rápido), sin bajar todo el catálogo
        rp = _tiktok_api("GET", f"/product/202309/products/{producto_tiktok}", access, extra_params={"shop_cipher": cipher})
        if rp.get("code") != 0:
            return JSONResponse(status_code=502, content={"error": "TikTok no entrego el producto", "mensaje": rp.get("message")})
        dp = rp.get("data") or {}
        dp.setdefault("id", str(producto_tiktok))
        catalogo = [dp]
    else:
        catalogo, e0 = _catalogo_tiktok(access, cipher, forzar=True)
        if catalogo is None:
            return JSONResponse(status_code=502, content={"error": "TikTok no entrego el catalogo", **(e0 or {})})
    cargado = _erp_cargado()
    cambios, sin_modelo, sin_cambio = [], [], 0
    activos, con_modelo, ejemplos_api = 0, 0, []
    estados = {}
    for tk in catalogo:
        estados[tk.get("status")] = estados.get(tk.get("status"), 0) + 1
        if tk.get("status") != "ACTIVATE" or (producto_tiktok and str(tk.get("id")) != str(producto_tiktok)):
            continue
        activos += 1
        prod, _vars = _producto_erp_de_tiktok(tk, cargado)
        if not prod:
            sin_modelo.append(str(tk.get("title") or tk.get("id"))[:60])
            continue
        if categoria and (prod.get("categoria") or "").strip().lower() != categoria.strip().lower():
            continue   # solo la categoría pedida (p. ej. sandalias)
        con_modelo += 1
        if len(ejemplos_api) < 3:
            sk0 = (tk.get("skus") or [{}])[0]
            ejemplos_api.append({"titulo": str(tk.get("title") or "")[:40], "precio_api": sk0.get("price"), "precio_nuevo": precio_tiktok(prod)})
        nuevo = precio_tiktok(prod)
        if nuevo <= 0:
            continue
        skus_cambio = []
        for s in tk.get("skus") or []:
            pr = s.get("price") or {}
            try:
                actual = float(pr.get("tax_exclusive_price") or pr.get("sale_price") or pr.get("amount") or 0)
            except (TypeError, ValueError):
                continue
            # Normalmente solo sube; con bajar=true también baja los que en TikTok están por encima del precio que les toca hoy (p. ej. tras rebajarlos en el panel)
            if actual and pr.get("currency") and (nuevo > actual + 0.5 or (bajar and nuevo < actual - 0.5)):
                skus_cambio.append({"id": s.get("id"), "actual": actual, "price": {"amount": str(int(nuevo)), "currency": pr.get("currency")}})
        if skus_cambio:
            cambios.append({"producto_tiktok": tk.get("id"), "titulo": str(tk.get("title") or "")[:60], "sku_erp": prod.get("sku_interno"),
                            "precio_actual": min(c["actual"] for c in skus_cambio), "precio_nuevo": nuevo, "skus": skus_cambio})
        else:
            sin_cambio += 1
    cambios = cambios[:max(1, int(maximo))]
    resumen = {"productos_a_subir": len(cambios), "sin_cambio": sin_cambio, "sin_modelo_en_erp": sin_modelo[:20],
               "diagnostico": {"productos_en_catalogo": len(catalogo), "por_estado": estados, "activos": activos, "con_modelo_en_erp": con_modelo, "ejemplos_api": ejemplos_api},
               "subida_promedio": round(sum(c["precio_nuevo"] - c["precio_actual"] for c in cambios) / len(cambios), 1) if cambios else 0,
               "bajan": sum(1 for c in cambios if c["precio_nuevo"] < c["precio_actual"]),
               "muestra": [{k: c[k] for k in ("producto_tiktok", "titulo", "sku_erp", "precio_actual", "precio_nuevo")} for c in (cambios if bajar else cambios[:12])]}
    if not confirmar:
        return {**resumen, "hecho": False, "mensaje": "Vista previa. Pasa confirmar=true para subir los precios en TikTok"}
    import datetime as _dtm
    lote = _dtm.datetime.utcnow().strftime("%Y%m%d-%H%M%S")

    def _aplicar(lista, prog):
        prog["lote"] = lote
        for c in lista:
            body = {"skus": [{"id": s["id"], "price": s["price"]} for s in c["skus"]]}
            try:
                r = _tiktok_api("POST", f"/product/202309/products/{c['producto_tiktok']}/prices/update", access, body=body, extra_params={"shop_cipher": cipher})
            except Exception as ex:
                r = {"code": -1, "message": str(ex)}
            ok = r.get("code") == 0
            # Respaldo de lo que había antes y lo que se puso, para poder regresar el precio si hace falta
            try:
                supabase_post("tiktok_precios_log", {"lote": lote, "producto_tiktok": str(c["producto_tiktok"]), "titulo": c["titulo"], "sku_erp": c.get("sku_erp"),
                                                     "skus": c["skus"], "precio_anterior": c["precio_actual"], "precio_nuevo": c["precio_nuevo"],
                                                     "estado": "ok" if ok else "error", "mensaje": None if ok else str(r.get("message"))[:200]})
            except Exception as ex_log:
                print(f"[tiktok-precios] no se pudo guardar el respaldo: {ex_log}")
            if ok:
                prog["hechos"] += 1
            else:
                prog["fallos"].append({"producto_tiktok": c["producto_tiktok"], "titulo": c["titulo"], "codigo": r.get("code"), "mensaje": str(r.get("message"))[:160]})
            prog["procesados"] += 1
            time.sleep(0.25)
        prog["estado"] = "terminado"
        from cache import cache_set
        cache_set("tiktok_catalogo", None, ttl=1)

    prog = _PRECIOS_PROG
    if len(cambios) <= 3:
        prog.update({"estado": "en_curso", "total": len(cambios), "procesados": 0, "hechos": 0, "fallos": []})
        _aplicar(cambios, prog)
        return {**resumen, "hecho": True, "productos_actualizados": prog["hechos"], "fallos": prog["fallos"][:40], "total_fallos": len(prog["fallos"])}
    if prog.get("estado") == "en_curso":
        return JSONResponse(status_code=409, content={"error": "Ya hay una subida de precios en curso: espera a que termine"})
    prog.clear()
    prog.update({"estado": "en_curso", "total": len(cambios), "procesados": 0, "hechos": 0, "fallos": []})
    import threading
    threading.Thread(target=_aplicar, args=(cambios, prog), daemon=True).start()
    return {**resumen, "hecho": False, "iniciado": True, "total": len(cambios), "mensaje": "Subiendo en segundo plano; consulta /tiktok/precios/progreso"}


_PRECIOS_PROG = {"estado": "libre", "total": 0, "procesados": 0, "hechos": 0, "fallos": []}


@router.post("/precios/revertir")
def tiktok_revertir_precios(lote: str = "", confirmar: bool = False, _admin=Depends(require_admin)):
    """Regresa los precios de un lote (el último si no se indica) a lo que había ANTES, usando el respaldo tiktok_precios_log.
    Sin confirmar=true solo dice cuántos productos regresaría."""
    if not lote:
        u = supabase_get("tiktok_precios_log?select=lote&order=created_at.desc&limit=1") or []
        if not u:
            return JSONResponse(status_code=404, content={"error": "No hay lotes de precios guardados"})
        lote = u[0]["lote"]
    filas = supabase_get_all(f"tiktok_precios_log?lote=eq.{lote}&estado=eq.ok&select=id,producto_tiktok,titulo,skus,precio_anterior,precio_nuevo") or []
    if not confirmar:
        return {"lote": lote, "productos_que_regresarian": len(filas), "muestra": [{"titulo": f["titulo"], "de": f["precio_nuevo"], "a": f["precio_anterior"]} for f in filas[:10]]}
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    cipher = tienda.get("cipher", "")
    hechos, fallos = 0, []
    for f in filas:
        skus = [{"id": s["id"], "price": {"amount": str(int(float(s["actual"]))), "currency": (s.get("price") or {}).get("currency", "MXN")}} for s in f["skus"]]
        r = _tiktok_api("POST", f"/product/202309/products/{f['producto_tiktok']}/prices/update", access, body={"skus": skus}, extra_params={"shop_cipher": cipher})
        if r.get("code") == 0:
            hechos += 1
            supabase_patch(f"tiktok_precios_log?id=eq.{f['id']}", {"estado": "revertido"})
        else:
            fallos.append({"titulo": f["titulo"], "codigo": r.get("code"), "mensaje": str(r.get("message"))[:120]})
        time.sleep(0.25)
    from cache import cache_set
    cache_set("tiktok_catalogo", None, ttl=1)
    return {"lote": lote, "revertidos": hechos, "fallos": fallos[:30]}


@router.get("/precios/progreso")
def tiktok_precios_progreso(_admin=Depends(require_admin)):
    """Avance de la subida de precios que corre en segundo plano."""
    p = _PRECIOS_PROG
    return {"estado": p.get("estado"), "total": p.get("total"), "procesados": p.get("procesados"), "hechos": p.get("hechos"),
            "total_fallos": len(p.get("fallos") or []), "fallos": (p.get("fallos") or [])[:40]}


def _variantes_faltantes(d, prod, vs, inv):
    """Variantes del ERP con existencias que TikTok todavia no tiene como SKU: [(color, talla, cantidad, variante)]."""
    from routers.tiktok_excel import _clave_color, _clave_talla
    tiene = set()
    for s in d.get("skus") or []:
        attrs = s.get("sales_attributes") or []
        c = next((a for a in attrs if _es_color(a)), None)
        tl = next((a for a in attrs if not _es_color(a)), None)
        if c and tl:
            tiene.add((_clave_color(c.get("value_name")), _clave_talla(tl.get("value_name"))))
    faltan, vistos = [], set()
    for v in vs:
        color = (v.get("color") or "Unico").strip()
        talla = str(v.get("talla") or "Unica").strip()
        k = (_clave_color(color), _clave_talla(talla))
        cant = int(inv.get(v["id"], 0) or 0)
        if k in tiene or k in vistos or cant < 1:
            continue
        vistos.add(k)
        faltan.append((color, talla, cant, v))
    return faltan


@router.get("/mensajes/prueba")
def tiktok_mensajes_prueba(conversacion_id: str = "", _staff=Depends(require_staff)):
    """SOLO LECTURA. Prueba si la app tiene permiso de Servicio al cliente: pide las ultimas conversaciones (y, si se da conversacion_id, sus mensajes).
    No escribe ni responde nada."""
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    cipher = tienda.get("cipher", "")
    if conversacion_id:
        r = _tiktok_api("GET", f"/customer_service/202309/conversations/{urllib.parse.quote(conversacion_id, safe='')}/messages", access,
                        extra_params={"shop_cipher": cipher, "page_size": "20"})
    else:
        r = _tiktok_api("GET", "/customer_service/202309/conversations", access, extra_params={"shop_cipher": cipher, "page_size": "10"})
    return {"codigo": r.get("code"), "mensaje": r.get("message"), "datos": r.get("data")}


@router.get("/variantes-faltantes")
def tiktok_variantes_faltantes(refrescar: bool = False, _staff=Depends(require_staff)):
    """SOLO LECTURA. Productos ACTIVOS en TikTok a los que les faltan colores/tallas que el ERP si tiene con existencias."""
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    cipher = tienda.get("cipher", "")
    from cache import cache_get, cache_set
    if refrescar:
        cache_set("tiktok_erp_cargado", None, ttl=1)
        cache_set("tiktok_variantes_faltantes", None, ttl=1)
    else:
        c = cache_get("tiktok_variantes_faltantes")
        if c is not None:
            return c
    productos, e = _catalogo_tiktok(access, cipher, forzar=refrescar)
    if productos is None:
        return JSONResponse(status_code=502, content={"error": "TikTok rechazo la lista de productos", **e})
    activos = [p for p in productos if p.get("status") == "ACTIVATE"]
    cargado = _erp_cargado()
    inv = cargado[2]
    from concurrent.futures import ThreadPoolExecutor

    def _uno(p):
        try:
            r = _tiktok_api("GET", f"/product/202309/products/{p.get('id')}", access, extra_params={"shop_cipher": cipher})
            if r.get("code") != 0:
                return {"id": p.get("id"), "titulo": p.get("title"), "error": r.get("message")}
            d = r.get("data") or {}
            prod, vars_ = _producto_erp_de_tiktok(d, cargado)
            if not prod:
                return {"id": p.get("id"), "titulo": d.get("title"), "sin_modelo_erp": True}
            if not any(_es_color(a) for a in ((d.get("skus") or [{}])[0].get("sales_attributes") or [])):
                return {"id": p.get("id"), "titulo": d.get("title"), "sin_color": True}
            faltan = _variantes_faltantes(d, prod, vars_, inv)
            return {"id": p.get("id"), "titulo": d.get("title"), "sku_interno": prod.get("sku_interno"), "skus_tiktok": len(d.get("skus") or []),
                    "faltan": [{"color": c, "talla": tl, "cantidad": q} for c, tl, q, _v in faltan]}
        except Exception as ex:
            return {"id": p.get("id"), "titulo": p.get("title"), "error": str(ex)[:100]}

    with ThreadPoolExecutor(max_workers=5) as ex:
        filas = list(ex.map(_uno, activos))
    con_faltas = sorted([f for f in filas if f.get("faltan")], key=lambda f: -len(f["faltan"]))
    salida = {"activos_revisados": len(filas), "con_variantes_faltantes": len(con_faltas), "variantes_en_total": sum(len(f["faltan"]) for f in con_faltas),
              "sin_modelo_erp": sum(1 for f in filas if f.get("sin_modelo_erp")), "sin_atributo_color": sum(1 for f in filas if f.get("sin_color")),
              "con_error": sum(1 for f in filas if f.get("error")), "productos": con_faltas}
    cache_set("tiktok_variantes_faltantes", salida, ttl=600)
    return salida


@router.post("/producto/{producto_id}/completar-variantes")
def tiktok_completar_variantes(producto_id: str, confirmar: bool = False, _staff=Depends(require_staff)):
    """ESCRIBE EN TIKTOK (solo con confirmar=true). Agrega al producto los colores/tallas que ya existen con existencias en el ERP pero que
    TikTok no tiene como SKU (por ejemplo, un modelo que se subio cuando solo habia un color). Reenvia TODOS los SKUs actuales (la edicion parcial
    borra los que no se mencionan) y suma los nuevos, con la foto de su color, el mismo precio y las existencias del ERP. Sin confirmar solo muestra que se haria.
    TikTok puede volver a revisar el producto."""
    import tiktok_nuevos
    from routers.tiktok_excel import _clave_color
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    cipher = tienda.get("cipher", "")
    r = _tiktok_api("GET", f"/product/202309/products/{producto_id}", access, extra_params={"shop_cipher": cipher})
    if r.get("code") != 0:
        return JSONResponse(status_code=502, content={"error": "TikTok no entrego el producto", "mensaje": r.get("message")})
    d = r.get("data") or {}
    if d.get("status") != "ACTIVATE":
        return JSONResponse(status_code=409, content={"error": f"El producto no esta activo en TikTok (estado {d.get('status')})"})
    cargado = _erp_cargado()
    prod, vars_ = _producto_erp_de_tiktok(d, cargado)
    if not prod:
        return JSONResponse(status_code=404, content={"error": "No se encontro el modelo en el ERP por el SKU de vendedor"})
    inv = cargado[2]
    faltan = _variantes_faltantes(d, prod, vars_, inv)
    resumen = {"producto": d.get("title"), "modelo_erp": prod.get("sku_interno"), "skus_actuales": len(d.get("skus") or []),
               "se_agregarian": [{"color": c, "talla": tl, "cantidad": q} for c, tl, q, _v in faltan]}
    if not faltan:
        return {**resumen, "hecho": False, "mensaje": "TikTok ya tiene todas las variantes con existencias del ERP"}

    def subir(url, uso="ATTRIBUTE_IMAGE"):
        if not confirmar:
            return "(uri)"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30) as resp:
                contenido = resp.read()
            s = _tiktok_subir_imagen(access, contenido, uso)
            return ((s.get("data") or {}).get("uri")) if s.get("code") == 0 else None
        except Exception:
            return None

    # 1) los SKUs que ya existen, completos (si no se pueden armar sin riesgo, no se toca nada)
    existentes, nota = _armar_skus_con_foto_color(d, vars_, subir)
    if not existentes:
        return JSONResponse(status_code=409, content={**resumen, "hecho": False, "error": f"No se puede reenviar los SKUs actuales sin riesgo: {nota}"})
    base = existentes[0]
    precio = base["price"]
    attrs0 = d["skus"][0].get("sales_attributes") or []
    talla_attr = next((a for a in attrs0 if not _es_color(a)), None)
    color_attr = next((a for a in attrs0 if _es_color(a)), None) or {"id": "100000", "name": "Color"}
    if not talla_attr:
        return JSONResponse(status_code=409, content={**resumen, "hecho": False, "error": "El producto no tiene atributo de talla"})
    almacen = next((i.get("warehouse_id") for s in d["skus"] for i in (s.get("inventory") or []) if i.get("warehouse_id")), tiktok_nuevos.WAREHOUSE_ID)
    fotos_color = _fotos_por_color_erp(vars_)
    # nombre del color tal como ya esta en TikTok (para no duplicarlo con otra escritura)
    nombre_tt = {}
    for s in d["skus"]:
        for a in s.get("sales_attributes") or []:
            if _es_color(a):
                nombre_tt.setdefault(_clave_color(a.get("value_name")), a.get("value_name"))
    uri_color, nuevos = {}, []
    for color, talla, cant, _v in faltan:
        clave = _clave_color(color)
        sa_color = {"id": color_attr.get("id"), "name": color_attr.get("name") or "Color", "value_name": (nombre_tt.get(clave) or color)[:50]}
        foto = fotos_color.get(clave)
        if foto:
            if clave not in uri_color:
                uri_color[clave] = subir(foto)
            if uri_color[clave]:
                sa_color["sku_img"] = {"uri": uri_color[clave]}
        sa_talla = {"id": talla_attr.get("id"), "name": talla_attr.get("name") or "Talla", "value_name": talla[:50]}
        nuevos.append({"seller_sku": tiktok_nuevos._sku_vendedor(prod.get("sku_interno") or str(prod["id"]), color, talla),
                       "sales_attributes": [sa_color, sa_talla], "price": dict(precio),
                       "inventory": [{"warehouse_id": almacen, "quantity": cant}]})
    resumen["precio_nuevos"] = precio.get("amount")
    resumen["ejemplo_sku_nuevo"] = nuevos[0]
    if not confirmar:
        return {**resumen, "hecho": False, "mensaje": "Vista previa. Pasa confirmar=true para agregarlas en TikTok"}
    e = _tiktok_api("POST", f"/product/202309/products/{producto_id}/partial_edit", access, body={"skus": existentes + nuevos}, extra_params={"shop_cipher": cipher})
    if e.get("code") != 0:
        return JSONResponse(status_code=502, content={**resumen, "hecho": False, "error": "TikTok rechazo el cambio", "codigo": e.get("code"), "mensaje": e.get("message"), "detalle": e.get("data")})
    from cache import cache_set
    cache_set("tiktok_catalogo", None, ttl=1)
    cache_set("tiktok_variantes_faltantes", None, ttl=1)
    return {**resumen, "hecho": True, "agregados": len(nuevos), "respuesta_tiktok": e.get("data")}


@router.get("/existencias/plan")
def tiktok_existencias_plan(producto_id: str = "", refrescar: bool = False, _staff=Depends(require_staff)):
    """SOLO LECTURA. Que cambiaria en TikTok para que muestre lo mismo que el ERP (solo productos activos)."""
    import tiktok_sync
    from routers.tiktok_excel import _cargar_erp
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    productos, e = _catalogo_tiktok(access, tienda.get("cipher", ""), forzar=refrescar)
    if productos is None:
        return JSONResponse(status_code=502, content={"error": "TikTok rechazo la lista de productos", **e})
    cambios, r = tiktok_sync.plan_existencias(productos, _cargar_erp(), solo_producto=producto_id or None)
    mas = [c for c in cambios if c["a"] > c["de"]]
    menos = [c for c in cambios if c["a"] < c["de"]]
    relleno = [c for c in cambios if c["de"] >= 9000]
    cambios.sort(key=lambda c: abs(c["a"] - c["de"]), reverse=True)
    return {**r, "cambios": len(cambios), "subirian": len(mas), "bajarian": len(menos), "de_relleno_9000_o_mas": len(relleno),
            "productos_afectados": len({c["producto_id"] for c in cambios}), "ejemplos": cambios[:40],
            "automatico_activo": tiktok_sync.estado_automatico()["existencias"]}


@router.post("/existencias/aplicar")
def tiktok_existencias_aplicar(producto_id: str = "", limite_productos: int = 0, todo: bool = False, confirmar: bool = False, _staff=Depends(require_staff)):
    """ESCRIBE EN TIKTOK (solo existencias de SKUs que difieren del ERP). Exige confirmar=true y alcance explicito:
    producto_id (uno), limite_productos (los primeros N con cambios) o todo=true."""
    import tiktok_sync
    from routers.tiktok_excel import _cargar_erp
    if not confirmar:
        return JSONResponse(status_code=400, content={"error": "Pasa confirmar=true: esto cambia las existencias reales en TikTok"})
    if not (producto_id or limite_productos or todo):
        return JSONResponse(status_code=400, content={"error": "Indica producto_id, limite_productos o todo=true"})
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    productos, e = _catalogo_tiktok(access, tienda.get("cipher", ""), forzar=True)
    if productos is None:
        return JSONResponse(status_code=502, content={"error": "TikTok rechazo la lista de productos", **e})
    cambios, r = tiktok_sync.plan_existencias(productos, _cargar_erp(), solo_producto=producto_id or None)
    if limite_productos:
        ids = []
        for c in cambios:
            if c["producto_id"] not in ids:
                ids.append(c["producto_id"])
        permitidos = set(ids[:limite_productos])
        cambios = [c for c in cambios if c["producto_id"] in permitidos]
    if not cambios:
        return {**r, "cambios": 0, "mensaje": "TikTok ya coincide con el ERP en lo seleccionado"}
    res = tiktok_sync.aplicar_cambios(cambios, access, tienda.get("cipher", ""))
    return {**r, "cambios": len(cambios), **res, "ejemplos": cambios[:15]}


@router.get("/automatico")
def tiktok_automatico(_staff=Depends(require_staff)):
    import tiktok_sync
    return tiktok_sync.estado_automatico()


@router.post("/automatico")
def tiktok_automatico_cambiar(existencias: str = "", ventas: str = "", _admin=Depends(require_admin)):
    """Enciende o apaga las dos sincronizaciones. ventas=on guarda el momento de activacion: solo se importan pedidos creados desde entonces."""
    import tiktok_sync
    if existencias in ("on", "off"):
        tiktok_sync.cfg_set(tiktok_sync.CLAVE_EXISTENCIAS, "1" if existencias == "on" else "0")
    if ventas == "on":
        if not tiktok_sync.estado_automatico()["ventas_desde"]:
            tiktok_sync.sync_utilidad_tiktok()   # primero se cierra la utilidad hasta este momento (esos pedidos no se importan como pedido)
            tiktok_sync.cfg_set(tiktok_sync.CLAVE_VENTAS, str(int(time.time())))
    elif ventas == "off":
        tiktok_sync.cfg_set(tiktok_sync.CLAVE_VENTAS, None)
    return tiktok_sync.estado_automatico()


_ERR_GUIA = {
    21023035: "TikTok todavia no tiene preparado el envio de este pedido: en TikTok toca «Preparar envio» (o «Arrange shipment») y vuelve a intentar",
    21042104: "TikTok todavia no genera la guia de este pedido (el paquete sigue «por preparar»): imprimela una vez en TikTok, eso lo prepara, y desde ahi ya sale tambien aqui",
    21042102: "La paqueteria ya recogio el paquete: la guia ya no se puede imprimir",
    21023046: "El paquete ya fue enviado: la guia ya no se puede imprimir",
    21023059: "El paquete fue cancelado",
    11034037: "La paqueteria todavia esta generando la guia: intenta de nuevo en un minuto",
    11034023: "La guia tardo en generarse: intenta de nuevo en un minuto",
    11034002: "Este pedido no es de envio por TikTok: la guia se imprime fuera de TikTok",
    21008017: "Este pedido no es de envio por TikTok: la guia se imprime fuera de TikTok",
    21008043: "Este paquete lo envia TikTok (FBT): no hay guia que imprimir",
}


@router.get("/paquete/{package_id}")
def tiktok_paquete(package_id: str, _staff=Depends(require_staff)):
    """SOLO LECTURA. Detalle del paquete en TikTok (estado, paqueteria, forma de entrega) para entender por que la guia aun no esta lista."""
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    r = _tiktok_api("GET", f"/fulfillment/202309/packages/{package_id}", access, extra_params={"shop_cipher": tienda.get("cipher", "")})
    return {"codigo": r.get("code"), "mensaje": r.get("message"), "datos": r.get("data")}


@router.get("/paquete/{package_id}/horarios")
def tiktok_paquete_horarios(package_id: str, _staff=Depends(require_staff)):
    """SOLO LECTURA. Horarios de recoleccion / opciones de entrega que TikTok ofrece para este paquete."""
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    r = _tiktok_api("GET", f"/fulfillment/202309/packages/{package_id}/handover_time_slots", access, extra_params={"shop_cipher": tienda.get("cipher", "")})
    return {"codigo": r.get("code"), "mensaje": r.get("message"), "datos": r.get("data")}


def _buscar_horarios(nodo, acum=None):
    """Recorre la respuesta de TikTok y junta todo objeto con start_time y end_time (no se conoce la forma exacta de la respuesta)."""
    acum = [] if acum is None else acum
    if isinstance(nodo, dict):
        if nodo.get("start_time") and nodo.get("end_time"):
            acum.append({"start_time": int(nodo["start_time"]), "end_time": int(nodo["end_time"])})
        else:
            for v in nodo.values():
                _buscar_horarios(v, acum)
    elif isinstance(nodo, list):
        for v in nodo:
            _buscar_horarios(v, acum)
    return acum


@router.post("/preparar-envio/{order_id}")
def tiktok_preparar_envio(order_id: str, confirmar: bool = False, _staff=Depends(require_staff)):
    """Prepara el envio (Ship Package de TikTok) de TODOS los paquetes de un pedido para que la guia ya se pueda bajar. Es lo mismo que el toque
    en «Preparar envio / Imprimir guia» de la app de TikTok. Sin confirmar=true solo muestra lo que haria (no cambia nada).
    Metodo: el que TikTok ya trae en el paquete (PICKUP o DROP_OFF); con PICKUP se toma el primer horario que TikTok ofrece."""
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    cipher = tienda.get("cipher", "")
    d = _tiktok_api("GET", "/order/202309/orders", access, extra_params={"ids": order_id, "shop_cipher": cipher})
    ords = (d.get("data") or {}).get("orders") or [] if d.get("code") == 0 else []
    if not ords:
        return JSONResponse(status_code=404, content={"error": "TikTok no encontro ese pedido"})
    orden = ords[0]
    if orden.get("status") in ("CANCELLED", "COMPLETED", "DELIVERED", "IN_TRANSIT"):
        return JSONResponse(status_code=409, content={"error": f"El pedido ya esta en estado {orden.get('status')}: no hay nada que preparar"})
    paquetes = [p.get("id") for p in (orden.get("packages") or []) if p.get("id")]
    if not paquetes:
        paquetes = list(dict.fromkeys(li.get("package_id") for li in (orden.get("line_items") or []) if li.get("package_id")))
    if not paquetes:
        return JSONResponse(status_code=409, content={"error": "TikTok no regresa paquete para este pedido"})
    plan = []
    for pid in paquetes:
        det = _tiktok_api("GET", f"/fulfillment/202309/packages/{pid}", access, extra_params={"shop_cipher": cipher})
        dd = det.get("data") or {}
        if dd.get("delivery_option") in ("SEND_BY_SELLER", "SELLER_SHIPPING"):
            return JSONResponse(status_code=409, content={"error": "Este pedido lo envias tu con tu paqueteria (necesita numero de guia): no se puede preparar desde aqui", "paquete": pid})
        metodo = dd.get("handover_method") if dd.get("handover_method") in ("PICKUP", "DROP_OFF") else None
        horarios = []
        sl = _tiktok_api("GET", f"/fulfillment/202309/packages/{pid}/handover_time_slots", access, extra_params={"shop_cipher": cipher})
        if sl.get("code") == 0:
            horarios = _buscar_horarios(sl.get("data"))
        if not metodo:
            metodo = "PICKUP" if horarios else "DROP_OFF"
        cuerpo = {"handover_method": metodo}
        if metodo == "PICKUP":
            if not horarios:
                return JSONResponse(status_code=409, content={"error": "TikTok no ofrece horario de recoleccion para este paquete: preparalo una vez en la app de TikTok", "paquete": pid})
            cuerpo["pickup_slot"] = sorted(horarios, key=lambda h: h["start_time"])[0]
        plan.append({"paquete": pid, "estado": dd.get("status"), "cuerpo": cuerpo})
    if not confirmar:
        return {"confirmar_requerido": True, "plan": plan}
    hechos = []
    for p in plan:
        r = _tiktok_api("POST", f"/fulfillment/202309/packages/{p['paquete']}/ship", access, body=p["cuerpo"], extra_params={"shop_cipher": cipher})
        if r.get("code") not in (0, 11006021):   # 11006021 = el paquete ya estaba enviado: sigue siendo exito
            return JSONResponse(status_code=409, content={"error": f"TikTok no preparo el envio: {r.get('message')} [codigo {r.get('code')}, paquete {p['paquete']}]", "hechos": hechos})
        hechos.append(p["paquete"])
    return {"ok": True, "preparados": hechos, "plan": plan}


@router.get("/guia/{order_id}")
def tiktok_guia(order_id: str, _staff=Depends(require_staff)):
    """PDF de la guia de envio (etiqueta A6) de un pedido de TikTok Shop enviado con TikTok Shipping. Solo se puede obtener DESPUES de preparar el
    envio en TikTok y ANTES de que la paqueteria recoja el paquete. Si el pedido trae varios paquetes, se unen en un solo PDF. No cambia nada."""
    from fastapi import Response
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    cipher = tienda.get("cipher", "")
    d = _tiktok_api("GET", "/order/202309/orders", access, extra_params={"ids": order_id, "shop_cipher": cipher})
    if d.get("code") != 0:
        return JSONResponse(status_code=502, content={"error": "TikTok no entrego el pedido", "mensaje": d.get("message")})
    ords = (d.get("data") or {}).get("orders") or []
    if not ords:
        return JSONResponse(status_code=404, content={"error": "TikTok no encontro ese pedido"})
    orden = ords[0]
    if orden.get("status") == "CANCELLED":
        return JSONResponse(status_code=409, content={"error": "El pedido esta cancelado en TikTok"})
    paquetes = [p.get("id") for p in (orden.get("packages") or []) if p.get("id")]
    if not paquetes:   # algunos pedidos traen el paquete solo dentro de los articulos
        paquetes = list(dict.fromkeys(li.get("package_id") for li in (orden.get("line_items") or []) if li.get("package_id")))
    if not paquetes:
        return JSONResponse(status_code=409, content={"error": f"TikTok no regresa paquete para este pedido (estado {orden.get('status')}). Si en TikTok ya puedes imprimir la guia, avisame este numero de pedido: {order_id}",
                                                      "estado": orden.get("status")})
    pdfs = []
    for pid in paquetes:
        r = _tiktok_api("GET", f"/fulfillment/202309/packages/{pid}/shipping_documents", access,
                        extra_params={"document_type": "SHIPPING_LABEL", "document_size": "A6", "document_format": "PDF", "shop_cipher": cipher})
        if r.get("code") != 0:
            msg = _ERR_GUIA.get(r.get("code")) or f"TikTok no entrego la guia: {r.get('message')}"
            msg += f" [codigo {r.get('code')}, paquete {pid}, estado {orden.get('status')}]"
            return JSONResponse(status_code=409, content={"error": msg, "codigo": r.get("code"), "paquete": pid, "estado": orden.get("status")})
        url = ((r.get("data") or {}).get("doc_url") or "")
        if not url.startswith("https://"):
            return JSONResponse(status_code=502, content={"error": "TikTok regreso un enlace de guia no valido"})
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30) as resp:
                pdfs.append(resp.read())
        except Exception as e:
            return JSONResponse(status_code=502, content={"error": f"No se pudo descargar la guia de TikTok: {type(e).__name__}"})
    contenido = pdfs[0]
    if len(pdfs) > 1:
        try:
            import io
            from pypdf import PdfWriter, PdfReader
            w = PdfWriter()
            for b in pdfs:
                for pg in PdfReader(io.BytesIO(b)).pages:
                    w.add_page(pg)
            buf = io.BytesIO()
            w.write(buf)
            contenido = buf.getvalue()
        except Exception:
            return JSONResponse(status_code=500, content={"error": "El pedido trae varios paquetes y no se pudieron unir las guias; imprimelas desde TikTok"})
    from guia_util import cabecera_tokens
    return Response(content=contenido, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="guia_tiktok_{order_id}.pdf"', "X-Guia-Tokens": cabecera_tokens(contenido)})


@router.post("/utilidad/sincronizar")
def tiktok_utilidad_sincronizar(_staff=Depends(require_staff)):
    """Trae los pedidos de TikTok posteriores al ultimo registro y los suma a la utilidad (general y «Tu utilidad»). No mueve inventario."""
    import tiktok_sync
    return tiktok_sync.sync_utilidad_tiktok()


@router.post("/sync-ventas")
def tiktok_sync_ventas(_staff=Depends(require_staff)):
    """Corre ahora la importacion de pedidos de TikTok (solo si el interruptor de ventas esta encendido)."""
    import tiktok_sync
    return tiktok_sync.hacer_sync_ventas_tiktok()


@router.get("/nuevos/preparacion")
def tiktok_nuevos_preparacion(_staff=Depends(require_staff)):
    """SOLO LECTURA. Averigua con TikTok lo necesario para crear productos: requisitos de la tienda, ids de las categorias de calzado,
    sus reglas y atributos obligatorios, la marca, la guia de tallas y la bodega."""
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    cipher = tienda.get("cipher", "")
    sal = {}

    def lee(ruta, extra=None):
        q = {"shop_cipher": cipher}
        q.update(extra or {})
        return _tiktok_api("GET", ruta, access, extra_params=q)

    pre = lee("/product/202309/prerequisites")
    sal["requisitos"] = {"code": pre.get("code"), "message": pre.get("message"), "data": pre.get("data")}
    cat = lee("/product/202309/categories", {"locale": "es-MX", "category_version": "v1"})
    cats = (cat.get("data") or {}).get("categories") or []
    sal["categorias_total"] = len(cats)
    por_id = {c.get("id"): c for c in cats}
    buscadas = {"zapatos de tacón", "sandalias y chanclas", "zapatos planos", "botas", "zapatillas informales", "botas para mujer"}
    halladas = []
    for c in cats:
        nom = (c.get("local_name") or "").strip().lower()
        if nom in buscadas:
            padre = por_id.get(c.get("parent_id")) or {}
            abuelo = por_id.get(padre.get("parent_id")) or {}
            halladas.append({"id": c.get("id"), "nombre": c.get("local_name"), "hoja": c.get("is_leaf"), "padre": padre.get("local_name"), "abuelo": abuelo.get("local_name"),
                             "permiso": c.get("permission_statuses")})
    sal["categorias_calzado"] = halladas
    sal["reglas_y_atributos"] = {}
    for c in halladas:
        if c.get("abuelo") and "mujer" not in str(c.get("abuelo")).lower() and "mujer" not in str(c.get("padre")).lower():
            continue
        if not c.get("hoja"):
            continue
        cid = c["id"]
        reglas = lee(f"/product/202309/categories/{cid}/rules", {"locale": "es-MX"})
        atr = lee(f"/product/202309/categories/{cid}/attributes", {"locale": "es-MX"})
        lista = (atr.get("data") or {}).get("attributes") or []
        sal["reglas_y_atributos"][cid] = {
            "nombre": c["nombre"], "padre": c.get("padre"),
            "reglas": (reglas.get("data") or {}) if reglas.get("code") == 0 else {"error": reglas.get("message")},
            "atributos": [{"id": a.get("id"), "nombre": a.get("name"), "obligatorio": a.get("is_requried") or a.get("is_required"), "tipo": a.get("type"),
                           "multiple": a.get("is_multiple_selection"), "personalizable": a.get("is_customizable"),
                           "valores": [(v.get("id"), v.get("name")) for v in (a.get("values") or [])[:6]]} for a in lista],
            "atributos_codigo": atr.get("code"), "atributos_mensaje": atr.get("message"),
        }
    marcas = lee("/product/202309/brands", {"brand_name": "ZAPATILLAS", "page_size": "20"})
    sal["marcas"] = {"code": marcas.get("code"), "message": marcas.get("message"), "data": (marcas.get("data") or {})}
    bod = lee("/logistics/202309/warehouses")
    sal["bodegas"] = {"code": bod.get("code"), "message": bod.get("message"), "data": bod.get("data")}
    return sal


@router.get("/nuevos/lista")
def tiktok_nuevos_lista(refrescar: bool = False, _staff=Depends(require_staff)):
    """SOLO LECTURA. Modelos del ERP que todavia no estan en TikTok y que les falta para poder subirse."""
    import tiktok_nuevos
    from routers.tiktok_excel import _cargar_erp
    ctx, err = _contexto_tienda()
    if err:
        return err
    access, tienda = ctx
    catalogo, e = _catalogo_tiktok(access, tienda.get("cipher", ""), forzar=refrescar)
    if catalogo is None:
        return JSONResponse(status_code=502, content={"error": "TikTok rechazo la lista de productos", **e})
    lista = tiktok_nuevos.lista_nuevos(catalogo, _cargar_erp())
    return {"total": len(lista), "listos": sum(1 for x in lista if x["listo"]), "modelos": lista}


@router.post("/nuevos/publicar")
def tiktok_nuevos_publicar(sku_interno: str, modo: str = "borrador", titulo: str = "", precio: float = 0, solo_vista: bool = False, _staff=Depends(require_staff)):
    """Sube UN modelo nuevo a TikTok. modo=borrador lo deja como borrador de prueba (no se publica); modo=publicar lo crea publicado (pasa a revision de TikTok).
    solo_vista=true arma el producto sin subir nada. Una llamada por modelo."""
    import tiktok_nuevos
    m = "LISTING" if modo == "publicar" else "AS_DRAFT"
    r = tiktok_nuevos.publicar_modelo(sku_interno, modo=m, titulo=titulo or None, precio=precio or None, solo_vista=solo_vista)
    if not r.get("ok"):
        return JSONResponse(status_code=409, content=r)
    return r


@router.get("/comparar-existencias")
def comparar_existencias(limite_productos: int = 0, crudo: bool = False, _staff=Depends(require_staff)):
    """SOLO LECTURA. Lee de TikTok las existencias de cada SKU publicado y las compara con las del ERP (mismo cruce por SKU de vendedor que
    usa el Excel de existencias). No escribe nada en TikTok ni en el ERP.
    - limite_productos: revisa solo los primeros N productos de TikTok (0 = todos).
    - crudo=true: incluye el JSON del primer producto de TikTok para ver su estructura."""
    from routers.tiktok_excel import _cargar_erp, _buscar_qty
    access = _token_vigente()
    if not access:
        return JSONResponse(status_code=401, content={"error": "Sin token vigente de TikTok"})
    r = _tiktok_api("GET", "/authorization/202309/shops", access)
    tiendas = (r.get("data") or {}).get("shops") or []
    if not tiendas:
        return JSONResponse(status_code=502, content={"error": "TikTok no devolvio tiendas", "detalle": r.get("message")})
    cipher = tiendas[0].get("cipher", "")

    productos_tt, token_pag, paginas = [], "", 0
    while True:
        extra = {"page_size": "100", "shop_cipher": cipher}
        if token_pag:
            extra["page_token"] = token_pag
        p = _tiktok_api("POST", "/product/202309/products/search", access, body={}, extra_params=extra)
        if p.get("code") != 0:
            return JSONResponse(status_code=502, content={"error": "TikTok rechazo la busqueda de productos", "codigo": p.get("code"), "mensaje": p.get("message")})
        d = p.get("data") or {}
        productos_tt.extend(d.get("products") or [])
        paginas += 1
        token_pag = d.get("next_page_token") or ""
        if not token_pag or (limite_productos and len(productos_tt) >= limite_productos) or paginas >= 40:
            break
    if limite_productos:
        productos_tt = productos_tt[:limite_productos]

    salida = {"productos_revisados": len(productos_tt)}
    if crudo and productos_tt:
        salida["primer_producto_crudo"] = productos_tt[0]
    _, _, _, inv_por_sku = _cargar_erp()

    skus_total = sin_inventario = sin_sku = sin_match = iguales = 0
    mas_en_tiktok, menos_en_tiktok = [], []
    for prod in productos_tt:
        if prod.get("status") != "ACTIVATE":
            continue   # borrados, en borrador o desactivados: no se venden, no cuentan
        for s in prod.get("skus") or []:
            skus_total += 1
            sv = (s.get("seller_sku") or "").strip()
            inv = s.get("inventory")
            if inv is None:
                sin_inventario += 1
                continue
            qtt = sum(int(i.get("quantity") or 0) for i in inv)
            if not sv:
                sin_sku += 1
                continue
            qerp = _buscar_qty(sv, inv_por_sku)
            if qerp is None:
                sin_match += 1
                continue
            fila = {"sku": sv, "producto": (prod.get("title") or "")[:40], "tiktok": qtt, "erp": qerp}
            if qtt == qerp:
                iguales += 1
            elif qtt > qerp:
                mas_en_tiktok.append(fila)      # TikTok muestra MAS de lo que hay: riesgo de vender de mas
            else:
                menos_en_tiktok.append(fila)    # TikTok muestra MENOS de lo que hay: ventas perdidas
    mas_en_tiktok.sort(key=lambda f: f["tiktok"] - f["erp"], reverse=True)
    menos_en_tiktok.sort(key=lambda f: f["erp"] - f["tiktok"], reverse=True)
    salida.update({
        "skus_en_tiktok": skus_total, "sin_inventario_en_la_busqueda": sin_inventario, "sin_sku_vendedor": sin_sku,
        "sin_match_en_erp": sin_match, "iguales": iguales,
        "tiktok_muestra_mas_que_erp": len(mas_en_tiktok), "tiktok_muestra_menos_que_erp": len(menos_en_tiktok),
        "pares_de_mas_en_tiktok": sum(f["tiktok"] - f["erp"] for f in mas_en_tiktok),
        "pares_de_menos_en_tiktok": sum(f["erp"] - f["tiktok"] for f in menos_en_tiktok),
        "ejemplos_de_mas": mas_en_tiktok[:25], "ejemplos_de_menos": menos_en_tiktok[:25],
    })
    return salida


@router.post("/sync-stock")
def sync_stock():
    """
    Sincroniza el inventario del ERP a TikTok Shop.
    Busca cada producto de TikTok por seller_sku (debe coincidir con el
    formato usado al importar: SKU_ERP-COLOR-TALLA).
    """
    if not TIKTOK_SYNC_ACTIVO:
        return {"ok": False, "desactivado": True,
                "mensaje": "Sincronizacion de existencias APAGADA: primero hay que probar la lectura y reescribirla con la API vigente (TIKTOK_SYNC_STOCK=1 para activarla)."}
    token = _load_token()
    if not token:
        return JSONResponse(
            status_code=401,
            content={
                "error": "Tienda TikTok no conectada.",
                "action": "Visita GET /tiktok/authorize para obtener la URL de conexion."
            }
        )

    access_token = token.get("access_token", "")
    if not access_token:
        return JSONResponse(status_code=401, content={"error": "Token invalido"})

    try:
        # 1. Cargar inventario del ERP
        variantes  = supabase_get("variantes?activa=eq.true&select=id,producto_id,color,talla,sku_interno")
        productos  = supabase_get("productos?activo=eq.true&select=id,sku_interno")
        inventario = supabase_get("inventario?select=variante_id,cantidad")

        inv_map = {i["variante_id"]: int(i.get("cantidad", 0) or 0) for i in inventario}
        prod_sku = {p["id"]: p.get("sku_interno", "") for p in productos}

        # Mapa: sku_erp_variante -> cantidad
        erp_stock = {}
        for v in variantes:
            color = (v.get("color") or "").upper().replace(" ", "")
            talla = str(v.get("talla") or "").upper().replace(" ", "")
            sku_prod = prod_sku.get(v["producto_id"], "")
            # Formato importado: SKU_PRODUCTO-COLOR-TALLA
            sku_key = f"{sku_prod}-{color}-{talla}"
            cantidad = inv_map.get(v["id"], 0)
            erp_stock[sku_key] = cantidad

        # 2. Obtener productos de TikTok
        tiktok_products = []
        page_token = ""
        while True:
            extra = {"page_size": "100"}
            if page_token:
                extra["page_token"] = page_token
            resp = _tiktok_api("GET", "/api/products/search", access_token, extra_params=extra)
            data = resp.get("data", {})
            tiktok_products.extend(data.get("products", []))
            page_token = data.get("next_page_token", "")
            if not page_token:
                break

        # 3. Por cada SKU de TikTok, actualizar con stock del ERP
        updates_ok  = 0
        updates_err = 0
        not_found   = 0

        for product in tiktok_products:
            product_id = product.get("id")
            for sku in product.get("skus", []):
                sku_id      = sku.get("id")
                seller_sku  = (sku.get("seller_sku") or "").upper().replace(" ", "")

                if not seller_sku or seller_sku not in erp_stock:
                    not_found += 1
                    continue

                nueva_cantidad = erp_stock[seller_sku]
                body = {
                    "product_id": product_id,
                    "skus": [
                        {
                            "id": sku_id,
                            "inventory": [
                                {
                                    "warehouse_type": 3,  # MAIN_WAREHOUSE
                                    "quantity": nueva_cantidad,
                                }
                            ],
                        }
                    ],
                }
                try:
                    result = _tiktok_api("PUT", "/api/products/inventory", access_token, body=body)
                    if result.get("code") == 0:
                        updates_ok += 1
                    else:
                        updates_err += 1
                        print(f"[TikTok] Error actualizando {seller_sku}: {result}")
                except Exception as e:
                    updates_err += 1
                    print(f"[TikTok] Excepcion actualizando {seller_sku}: {e}")

        return {
            "ok": True,
            "actualizados": updates_ok,
            "errores":      updates_err,
            "sin_match":    not_found,
            "total_tiktok": len(tiktok_products),
        }

    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.delete("/disconnect")
def disconnect():
    """Elimina el token de TikTok (desconecta la tienda)."""
    try:
        supabase_patch("configuracion?clave=eq.tiktok_token", {"valor": ""})
    except Exception:
        pass
    try:
        if os.path.exists("/tmp/tiktok_token.json"):
            os.remove("/tmp/tiktok_token.json")
    except Exception:
        pass
    return {"ok": True, "message": "Tienda TikTok desconectada"}


# ── Funcion interna: actualizar stock de items vendidos ───────────────────────

def actualizar_stock_tiktok_tras_venta(items: list, prod_sku_map: dict, inv_map: dict):
    """
    Llamada desde pagos.py despues de confirmar un pago.
    Descuenta en TikTok el stock de los items vendidos.
    items: lista de {variante_id, cantidad}
    prod_sku_map: {variante_id: seller_sku_tiktok}
    inv_map: {variante_id: nueva_cantidad_erp}
    """
    if not TIKTOK_SYNC_ACTIVO:
        return
    token = _load_token()
    if not token or not token.get("access_token"):
        return  # Si no hay conexion, ignorar silenciosamente

    access_token = token["access_token"]

    # Obtener todos los productos TikTok una vez (cache minima)
    try:
        resp = _tiktok_api("GET", "/api/products/search", access_token,
                           extra_params={"page_size": "100"})
        tiktok_products = resp.get("data", {}).get("products", [])
    except Exception as e:
        print(f"[TikTok] Error obteniendo productos: {e}")
        return

    # Indice: seller_sku -> (product_id, sku_id)
    sku_index = {}
    for prod in tiktok_products:
        for sku in prod.get("skus", []):
            s_sku = (sku.get("seller_sku") or "").upper().replace(" ", "")
            if s_sku:
                sku_index[s_sku] = (prod["id"], sku["id"])

    for item in items:
        vid      = item.get("variante_id")
        cantidad = item.get("cantidad", 1)
        s_sku    = (prod_sku_map.get(vid) or "").upper().replace(" ", "")

        if not s_sku or s_sku not in sku_index:
            continue

        product_id, sku_id = sku_index[s_sku]
        nueva_cantidad = max(0, inv_map.get(vid, 0) - cantidad)

        body = {
            "product_id": product_id,
            "skus": [{
                "id": sku_id,
                "inventory": [{"warehouse_type": 3, "quantity": nueva_cantidad}],
            }],
        }
        try:
            _tiktok_api("PUT", "/api/products/inventory", access_token, body=body)
        except Exception as e:
            print(f"[TikTok] Error actualizando stock post-venta {s_sku}: {e}")

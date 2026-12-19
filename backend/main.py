import os
from fastapi import FastAPI, Request, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from security import limiter, require_staff, require_admin, AUTH_ENFORCE, verify_token, es_personal, _aplicar_vigencia
import re as _re
from database import supabase_get
import integraciones_cfg
import sync_estado as _se
integraciones_cfg.cargar_overrides()   # claves capturadas en el panel (Conexiones): deben estar en os.environ ANTES de importar los routers
from cache import cache_stats, cache_invalidate_prefix, cache_cleanup_expired
from routers import productos, sucursales, inventario, clientes, pedidos, imagenes, variantes, movimientos, pagos, auth, crm, finanzas, chatbot
from routers import empleados
from routers import seo
from routers import seo_auditoria
from routers import imgmk
from routers import tiktok
from routers import tiktok_excel
from routers import catalogos
from routers import mercadolibre
from routers import shein
from routers import walmart
from routers import temu
from routers import amazon
from routers import analytics
from routers import searchconsole
from routers import merchant
from routers import businessprofile
from routers import referidos
from routers import carrito_abandonado
from routers import mcp_server
from routers import tiktok as tiktok_router
from routers import resenas
from routers import pinterest
from routers import portal
from routers import marketplace
from routers import demo as demo_router
from routers import conexiones
from routers import sugerencias
from routers import push
from routers import emails

# La documentación interactiva (/docs, /redoc, /openapi.json) listaba las 555 rutas de la API a cualquiera. En producción queda apagada;
# se puede volver a encender con la variable EXPONER_DOCS=1 (en local sigue disponible).
_DOCS_ABIERTAS = os.getenv("EXPONER_DOCS", "") == "1" or os.getenv("RAILWAY_ENVIRONMENT", "") == ""
app = FastAPI(
    title="ERP Zapatillas May",
    description="Sistema de gestión para Zapatillas May",
    version="1.0.0",
    docs_url="/docs" if _DOCS_ABIERTAS else None,
    redoc_url="/redoc" if _DOCS_ABIERTAS else None,
    openapi_url="/openapi.json" if _DOCS_ABIERTAS else None,
)
try:
    from slowapi.errors import RateLimitExceeded
    from slowapi import _rate_limit_exceeded_handler
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
except ImportError:
    pass


# ── Puerta de autenticación (default-deny) para los routers que no protegen cada
# ruta por separado. Todo lo que cae bajo estos prefijos exige token de PERSONAL,
# salvo las excepciones públicas explícitas de abajo (webhooks de Meta/MP/ML,
# OAuth de marketplaces, feeds SEO, endpoints de la tienda pública).
# Se define antes que CORSMiddleware para que las respuestas 401/403 lleven
# cabeceras CORS (si no, el navegador las ve como error de red, no como 401).
# Respeta AUTH_ENFORCE igual que require_staff (despliegue seguro).
_PREFIJOS_PROTEGIDOS = (
    "/chatbot", "/finanzas", "/ml", "/shein", "/walmart", "/amazon", "/tiktok", "/temu", "/analytics",
    "/campanas", "/crm", "/emails", "/catalogos", "/merchant", "/businessprofile",
    "/searchconsole", "/push", "/imagenes", "/sucursales", "/carrito-abandonado",
    "/resenas", "/sugerencias", "/referidos", "/pinterest", "/catalogo",
    "/seo", "/config", "/feed", "/productos/generar-seo", "/productos/ia-desde-fotos", "/pagos/terminal", "/novedades", "/redes",
)
# (método o "*", regex del path completo)
_PUBLICAS = [(m, _re.compile(r)) for m, r in (
    ("*",    r"/chatbot/whatsapp"), ("*", r"/chatbot/meta"),                 # webhooks Meta (validan firma)
    ("*",    r"/ml/(auth|callback)"), ("POST", r"/ml/notificaciones"), ("POST", r"/temu/webhook"),       # OAuth + webhook ML; aviso de Temu (solo dispara una sincronización)
    ("*",    r"/shein/(auth|callback)"), ("*", r"/tiktok/(authorize|callback|instalar-token|broker/firmar|broker/refrescar)"), ("GET", r"/redes/pinterest/callback"),
    ("*",    r"/analytics/(setup|setup/callback)"), ("GET", r"/analytics/producto-popularidad"),
    ("GET",  r"/catalogos(/(?!todos$).*)?"),   # /catalogos/todos (incluye inactivos) solo personal
    ("POST", r"/emails/contacto-web"),
    ("GET",  r"/push/public-key"), ("POST", r"/push/(suscribir|desuscribir)"),
    ("GET",  r"/imagenes/pdf-viewer"),
    ("GET",  r"/sucursales/?"), ("GET", r"/sucursales/[^/]+"),
    ("POST", r"/carrito-abandonado/guardar"), ("GET", r"/carrito-abandonado/recuperar/[^/]+"),
    ("GET",  r"/resenas/producto/[^/]+"), ("POST", r"/resenas/producto/[^/]+"),
    ("GET",  r"/resenas/resumen"), ("GET",  r"/resenas/destacadas"),
    ("POST", r"/referidos/validar"),
    ("POST", r"/pinterest/event"),
    ("GET",  r"/seo/(producto|pagina)/[^/]+"), ("GET", r"/seo/config"),
    ("GET",  r"/config/envio"),
    ("GET",  r"/feed/(meta\.xml|google\.xml|google-local\.xml|tiktok\.json)"),
)]
# Cualquier usuario con token válido (cliente de portal/tienda o personal); la
# propiedad del recurso se valida dentro de la ruta.
_CON_TOKEN = [(m, _re.compile(r)) for m, r in (
    ("GET",  r"/sugerencias/?"), ("POST", r"/sugerencias/?"),
    ("GET",  r"/referidos/(mi-codigo|stats)/[^/]+"),
    ("GET",  r"/config/pago-transferencia"),   # CLABE/titular: solo con sesión (portal), no público
)]


def _coincide(lista, metodo, path):
    return any((m == "*" or metodo in m.split("|")) and rx.fullmatch(path) for m, rx in lista)


# Rutas que solo puede usar el ADMINISTRADOR. Antes el menú del panel ocultaba estos módulos a vendedores/cajeros
# ("soloAdmin"), pero el servidor aceptaba a CUALQUIER empleado con token: bastaba llamar la API directamente.
# Se dejan abiertas a todo el personal las rutas que usan pantallas de vendedor (recibir mercancía, órdenes, etc.).
_SOLO_ADMIN = [(m, _re.compile(r)) for m, r in (
    ("*",   r"/analytics(/.*)?"),
    ("*",   r"/(ml|shein|walmart|amazon|temu)(/.*)?"),
    # TikTok: el personal solo ve el resumen, la lista de productos y "Subir nuevos" (lo que usa un empleado o el revisor de TikTok);
    # todo lo demas (pedidos, finanzas, existencias, Excel, broker...) sigue siendo solo administrador.
    ("*",   r"/tiktok(?!/(resumen|productos|producto/[^/]+|nuevos/lista|nuevos/publicar)$)(/.*)?"),
    ("*",   r"/emails(/.*)?"),                                   # buzón corporativo (contacto-web es público: se evalúa antes)
    ("*",   r"/push/(enviar|suscriptores|lista|historial|diagnostico)"),
    ("*",   r"/finanzas/(reporte|rentabilidad|estado-resultados|flujo|cuentas-por-cobrar|cuentas-por-pagar|valor-inventario|proyeccion|saldo|deudas|gastos|gastos-fijos|exportar-contador|caja)(/.*)?"),
    ("*",   r"/finanzas/ordenes/[^/]+/(abonos|marcar-pagada|marcar-cancelada|editar)"),
    ("POST|PATCH|DELETE", r"/sucursales(/.*)?"),
    ("POST", r"/(seo|config)(/.*)?"),
    ("*",   r"/resenas/admin/.*"),
    ("PATCH", r"/sugerencias(/.*)?"),
    ("POST|PATCH|DELETE", r"/catalogos(/.*)?"),
    ("DELETE", r"/chatbot/chats/[^/]+"),                       # eliminar una conversación para siempre
)]


# Lo de dinero del negocio (reportes, cuentas por pagar/cobrar, deudas, caja...): además de ser administrador, hay que tener el permiso
# «ver Finanzas» (se quita desde Empleados a quien administra pero no debe ver las finanzas).
_SOLO_FINANZAS = [(m, _re.compile(r)) for m, r in (
    ("*",   r"/finanzas/(reporte|rentabilidad|estado-resultados|flujo|cuentas-por-cobrar|cuentas-por-pagar|valor-inventario|proyeccion|saldo|deudas|gastos|gastos-fijos|exportar-contador|caja)(/.*)?"),
    ("*",   r"/finanzas/ordenes/[^/]+/(abonos|marcar-pagada|marcar-cancelada|editar)"),
)]


@app.middleware("http")
async def _puerta_auth(request, call_next):
    if AUTH_ENFORCE and request.method != "OPTIONS":
        path = request.url.path
        if (path.startswith(_PREFIJOS_PROTEGIDOS)
                and path not in ("/feed.json",)
                and not _coincide(_PUBLICAS, request.method, path)):
            auth = request.headers.get("authorization", "")
            if not auth.lower().startswith("bearer "):
                return JSONResponse(status_code=401, content={"detail": "Autenticacion requerida"})
            try:
                payload = verify_token(auth[7:])
            except Exception:
                return JSONResponse(status_code=401, content={"detail": "Token invalido o expirado"})
            try:
                payload = _aplicar_vigencia(payload)   # cuenta desactivada -> 401; rol vigente de la base
            except Exception:
                return JSONResponse(status_code=401, content={"detail": "Cuenta desactivada"})
            if not es_personal(payload) and not _coincide(_CON_TOKEN, request.method, path):
                return JSONResponse(status_code=403, content={"detail": "Se requiere acceso de personal"})
            if es_personal(payload) and payload.get("rol") != "admin" and _coincide(_SOLO_ADMIN, request.method, path):
                return JSONResponse(status_code=403, content={"detail": "Se requiere rol de administrador"})
            if es_personal(payload) and payload.get("ver_finanzas") is False and _coincide(_SOLO_FINANZAS, request.method, path):
                return JSONResponse(status_code=403, content={"detail": "No tienes permiso para ver Finanzas"})
    return await call_next(request)

# Los orígenes de PRODUCCIÓN siempre están presentes (nunca se quitan → cero riesgo
# para el sitio real). Los de localhost solo se agregan fuera de producción: Railway
# define RAILWAY_ENVIRONMENT, así que allí no se incluyen. Forzar con ALLOW_LOCALHOST_CORS=1.
ALLOWED_ORIGINS = [
    "https://zapatillasmay.mx",
    "https://www.zapatillasmay.mx",
    "https://zapatillasmay-panel.vercel.app",
    "https://portal.zapatillasmay.mx",
]
_EN_PROD = os.getenv("RAILWAY_ENVIRONMENT", "") != ""
if not _EN_PROD or os.getenv("ALLOW_LOCALHOST_CORS") == "1":
    ALLOWED_ORIGINS += [
        "http://localhost:5173",
        "http://localhost:4173",
        "http://localhost:3000",
        "http://localhost:5179",
        "http://localhost:5180",
    ]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Request-Id"],
    expose_headers=["X-Guia-Tokens"],   # la estación de empaque compara con estos números el código que se escanea
)

_CSP = (
    "default-src 'self' https: data: blob:; "
    "script-src 'self' 'unsafe-inline' 'unsafe-eval' https:; "
    "style-src 'self' 'unsafe-inline' https:; "
    "img-src 'self' data: blob: https:; "
    "font-src 'self' https: data:; "
    "connect-src 'self' https:; "
    "frame-src 'self' https:; "
    "frame-ancestors 'self'; object-src 'none'; base-uri 'self'"
)

import etag_http as _etag_http


@app.middleware("http")
async def _security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Content-Security-Policy"] = _CSP
    # Catálogo público de la tienda (~450 KB por visita, se pedía completo en cada página): caché corta del navegador,
    # SOLO para peticiones sin sesión. Con token (panel/portal) nunca se cachea, y `Vary` evita que una caché compartida
    # mezcle la versión pública con la de personal (que trae costos).
    if request.method == "GET" and response.status_code == 200 and request.url.path in _CACHE_PUBLICA:
        response.headers["Vary"] = "Authorization"
        if request.headers.get("authorization"):
            response.headers["Cache-Control"] = "private, no-store"
        else:
            response.headers["Cache-Control"] = "public, max-age=30, stale-while-revalidate=60"
    # Variantes e inventario (pesados y iguales para todos): ETag para que el navegador pregunte «¿cambió algo?» y reciba un 304 sin cuerpo.
    if request.method == "GET" and response.status_code == 200 and request.url.path in _etag_http.RUTAS_ETAG:
        return await _etag_http.con_etag(request, response)
    return response

_CACHE_PUBLICA = {"/productos/", "/productos/inicio", "/productos/nuevos", "/variantes/", "/inventario/slim", "/seo/config",
                  "/config/envio", "/catalogos/", "/sucursales/"}

app.include_router(productos.router)
app.include_router(imgmk.router)
app.include_router(marketplace.router)
app.include_router(marketplace.router_vendedor)
app.include_router(demo_router.router)
app.include_router(conexiones.router)
app.include_router(sucursales.router)
app.include_router(inventario.router)
app.include_router(clientes.router)
app.include_router(pedidos.router)
app.include_router(imagenes.router)
app.include_router(variantes.router)
app.include_router(movimientos.router)
app.include_router(pagos.router)
app.include_router(auth.router)
app.include_router(empleados.router)
app.include_router(seo.router)
app.include_router(seo_auditoria.router)
app.include_router(crm.router)
app.include_router(finanzas.router)
app.include_router(chatbot.router)
# campanas.py (envío por WhatsApp NO oficial, vía QR/Evolution) está APAGADO desde 2026-10-04: casi bloquean el número del negocio.
# El archivo se conserva en backend/routers/campanas.py por si algún día se quiere recuperar; para eso basta volver a importarlo e incluirlo aquí.
app.include_router(tiktok.router)
app.include_router(tiktok_excel.router)
app.include_router(catalogos.router)
app.include_router(mercadolibre.router)
app.include_router(shein.router)
app.include_router(walmart.router)
app.include_router(temu.router)
app.include_router(amazon.router)
app.include_router(analytics.router)
app.include_router(searchconsole.router)
app.include_router(merchant.router)
app.include_router(businessprofile.router)
app.include_router(referidos.router)
app.include_router(carrito_abandonado.router)
app.include_router(mcp_server.router)
app.include_router(resenas.router)
app.include_router(pinterest.router)
app.include_router(portal.router)
from routers import buenfin
app.include_router(buenfin.router)
from routers import conteo
app.include_router(conteo.router)


@app.get("/sync-estado")
def sync_estado_endpoint(_staff=Depends(require_staff)):
    """Estado de las tareas automaticas de los canales (cuando corrieron y si fallaron). Lo muestra el panel."""
    return {"tareas": _se.estado()}
app.include_router(sugerencias.router)
app.include_router(push.router)
app.include_router(emails.router)
from routers import novedades
app.include_router(novedades.router)
from routers import redes
app.include_router(redes.router)

# ── Hilo en segundo plano: procesar carritos abandonados cada 15 min ──
import threading, time as _time
import datetime as _dt

def _loop_carritos_abandonados():
    # Espera inicial para no correr justo al arrancar
    _time.sleep(120)
    while True:
        try:
            res = carrito_abandonado.procesar_recordatorios()
            if res.get("enviados"):
                print(f"[carrito-abandonado] Recordatorios enviados: {res['enviados']}")
        except Exception as e:
            print(f"[carrito-abandonado] Error en loop: {e}")
        _time.sleep(15 * 60)  # cada 15 minutos

def _loop_links_cancelados():
    """Cada 5 minutos: vence los links de pago de los pedidos que el personal canceló y no se pagaron (así la clienta ya no puede pagar con un link retirado)."""
    _time.sleep(90)
    while True:
        try:
            n = pedidos.vencer_links_de_pedidos_cancelados_a_mano()
            if n:
                print(f"[links-cancelados] Links de pago vencidos: {n}")
        except Exception as e:
            print(f"[links-cancelados] Error en loop: {e}")
        _time.sleep(5 * 60)

def _loop_alertas_ubicacion():
    """Cada 2 minutos: avisa al celular cuando una venta sacó un par de AMARRES (para saber dónde buscarlo y acomodar el resto)."""
    _time.sleep(100)
    while True:
        try:
            n = inventario.avisar_alertas_ubicacion()
            if n:
                print(f"[alertas-ubicacion] Avisos de pares que salieron de amarres: {n}")
        except Exception as e:
            print(f"[alertas-ubicacion] Error en loop: {e}")
        _time.sleep(2 * 60)

def _loop_catalogos_auto():
    """Los catálogos del panel se arman solos con lo que hay en stock. Corre a las 4 am (hora de México) y SOLO regenera los que cambiaron;
    la primera vez (catálogos que nunca se generaron solos) corre unos minutos después de arrancar."""
    import catalogos_auto
    _time.sleep(240)
    ultimo_dia = None
    while True:
        try:
            ahora = _dt_mx_ahora()
            pendientes = supabase_get("catalogos?auto_activo=eq.true&auto_firma=is.null&select=id&limit=1") or []
            if pendientes or (ahora.hour == 4 and ultimo_dia != ahora.date()):
                ultimo_dia = ahora.date()
                catalogos_auto.actualizar_todos()
        except Exception as e:
            print(f"[catalogos-auto] Error en loop: {e}")
        _time.sleep(30 * 60)

def _dt_mx_ahora():
    import datetime as _d
    return _d.datetime.now(_d.timezone(_d.timedelta(hours=-6)))

def _loop_novedades_wa():
    """Manda el siguiente lote (pocas clientas) de las campañas de novedades por WhatsApp que están en modo automático.
    Se revisa cada 5 min; el envío en sí respeta el horario de 9:00 a 21:00 y el intervalo de cada campaña."""
    _time.sleep(200)
    while True:
        try:
            n = novedades.procesar_automaticas()
            if n:
                print(f"[novedades-wa] Enviados en este ciclo: {n}")
        except Exception as e:
            print(f"[novedades-wa] Error en loop: {e}")
        _time.sleep(5 * 60)

def _loop_ml_ventas():
    """Cada 10 minutos: descuenta del ERP las ventas nuevas de MercadoLibre, manda el stock del ERP a las
    publicaciones, marca como enviados los pedidos despachados en agencia y como entregados los que ML
    confirma entregados (y cancela los que se cancelan allá)."""
    _time.sleep(150)  # espera inicial
    while True:
        try:
            from routers.mercadolibre import _hacer_sync_ventas
            res = _hacer_sync_ventas()
            _se.ok_res("ml", "ventas", res)
            if res.get("procesadas"):
                print(f"[ml-ventas] Pedidos procesados: {res['procesadas']} de {res['revisadas']} revisadas")
        except Exception as e:
            print(f"[ml-ventas] Error en loop: {e}")
            _se.mal("ml", "ventas", e)
        try:
            # Stock ERP -> MercadoLibre. Va DESPUÉS de registrar las ventas (arriba) para que el ERP ya tenga
            # descontado lo que se vendió allá; si no, se le devolvería a ML una cantidad más alta de la real.
            from routers.mercadolibre import _hacer_sync
            res_s = _hacer_sync()
            _se.ok_res("ml", "stock", res_s)
        except Exception as e:
            print(f"[ml-stock] Error en loop: {e}")
            _se.mal("ml", "stock", e)
        try:
            from routers.mercadolibre import _hacer_sync_entregas
            res2 = _hacer_sync_entregas()
            _se.ok_res("ml", "entregas", res2)
            if res2.get("actualizados") or res2.get("entregados") or res2.get("cancelados"):
                print(f"[ml-entregas] enviados: {res2['actualizados']}, entregados: {res2['entregados']}, cancelados: {res2['cancelados']} (de {res2['revisados']} revisados)")
        except Exception as e:
            print(f"[ml-entregas] Error en loop: {e}")
            _se.mal("ml", "entregas", e)
        try:
            # devoluciones: se revisa cada ~hora (la propia función se salta las vueltas intermedias) y solo avisa en el panel
            from routers.mercadolibre import _hacer_sync_devoluciones
            res3 = _hacer_sync_devoluciones()
            _se.ok_res("ml", "devoluciones", res3, 60)
            if res3.get("por_confirmar"):
                print(f"[ml-devoluciones] Por confirmar: {res3['por_confirmar']}")
        except Exception as e:
            print(f"[ml-devoluciones] Error en loop: {e}")
            _se.mal("ml", "devoluciones", e, 60)
        _time.sleep(10 * 60)  # cada 10 minutos

def _loop_walmart_ventas():
    """Cada 10 minutos: registra las ventas nuevas de Walmart (pedido + descuento de inventario) y pone al día
    los pedidos que Walmart marca como enviados, entregados o cancelados. Antes solo corría al oprimir
    "Sincronizar" en el panel, así que una venta de Walmart no aparecía en "Por enviar" hasta entonces."""
    _time.sleep(260)
    while True:
        try:
            from routers.walmart import _hacer_sync_ventas_walmart, WALMART_CLIENT_ID
            if WALMART_CLIENT_ID:
                res = _hacer_sync_ventas_walmart()
                _se.ok_res("walmart", "ventas", res)
                if res.get("procesadas") or res.get("enviados") or res.get("entregados") or res.get("cancelados"):
                    print(f"[walmart-ventas] nuevas: {res['procesadas']}, enviadas: {res['enviados']}, entregadas: {res['entregados']}, canceladas: {res['cancelados']}")
                if res.get("errores"):
                    print(f"[walmart-ventas] errores: {res['errores'][:3]}")
        except Exception as e:
            print(f"[walmart-ventas] Error en loop: {e}")
            _se.mal("walmart", "ventas", e)
        _time.sleep(10 * 60)

def _loop_temu_ventas():
    """Cada 10 minutos: registra las ventas nuevas de Temu (pedido + descuento de inventario + lo que Temu le paga a la tienda) y pone al día
    los pedidos que Temu marca como enviados, entregados o cancelados."""
    _time.sleep(320)
    while True:
        try:
            from routers.temu import _hacer_sync_ventas_temu, configurado, _cfg as _tcfg
            if configurado() and _tcfg("TEMU_VENTAS_AUTO") == "1":
                res = _hacer_sync_ventas_temu()
                _se.ok_res("temu", "ventas", res)
                if res.get("procesadas") or res.get("enviados") or res.get("entregados") or res.get("cancelados"):
                    print(f"[temu-ventas] nuevas: {res['procesadas']}, enviadas: {res['enviados']}, entregadas: {res['entregados']}, canceladas: {res['cancelados']}")
                if res.get("errores"):
                    print(f"[temu-ventas] errores: {res['errores'][:3]}")
        except Exception as e:
            print(f"[temu-ventas] Error en loop: {e}")
            _se.mal("temu", "ventas", e)
        _time.sleep(10 * 60)

def _loop_temu_stock():
    """Cada 30 minutos manda a Temu el stock del ERP de lo ya publicado (igual que SHEIN, Walmart y MercadoLibre)."""
    _time.sleep(1700)
    while True:
        try:
            from routers.temu import _hacer_sync_stock_temu, configurado, _cfg as _tcfg
            if configurado() and _tcfg("TEMU_STOCK_AUTO") == "1":
                res = _hacer_sync_stock_temu()
                _se.ok_res("temu", "stock", res, 30)
        except Exception as e:
            print(f"[temu-stock] Error en loop: {e}")
            _se.mal("temu", "stock", e, 30)
        _time.sleep(30 * 60)

def _loop_shein_stock():
    """Cada 30 minutos manda a SHEIN el stock del ERP de lo ya publicado (igual que Walmart y MercadoLibre):
    antes solo se actualizaba al oprimir "Sincronizar" y un par vendido en otro canal seguía ofreciéndose."""
    _time.sleep(1500)
    while True:
        try:
            from routers.shein import _hacer_sync
            res_s = _hacer_sync()
            _se.ok_res("shein", "stock", res_s, 30)
        except Exception as e:
            print(f"[shein-stock] Error en loop: {e}")
            _se.mal("shein", "stock", e, 30)
        _time.sleep(30 * 60)

def _loop_shein_ventas():
    """Descuenta inventario del ERP por ventas nuevas en SHEIN cada 10 minutos
    (antes solo corria si alguien entraba al panel y le daba clic manual al
    boton de sincronizar -- las ventas se podian quedar sin descontar)."""
    _time.sleep(200)  # espera inicial, escalonada contra los otros hilos
    while True:
        try:
            from routers.shein import _hacer_sync_ventas_shein
            res = _hacer_sync_ventas_shein()
            _se.ok_res("shein", "ventas", res)
            if res.get("procesadas"):
                print(f"[shein-ventas] Pedidos procesados: {res['procesadas']} de {res['revisadas']} revisadas")
            if res.get("sin_match") or res.get("errores"):
                print(f"[shein-ventas] sin_match: {res.get('sin_match')[:3]}, errores: {res.get('errores')[:3]}")
        except Exception as e:
            print(f"[shein-ventas] Error en loop: {e}")
            _se.mal("shein", "ventas", e)
        try:
            # devoluciones de SHEIN: cada ~hora (la función se salta las vueltas intermedias); solo avisa en el panel
            from routers.shein import _hacer_sync_devoluciones_shein
            r2 = _hacer_sync_devoluciones_shein()
            _se.ok_res("shein", "devoluciones", r2, 60)
            if r2.get("por_confirmar"):
                print(f"[shein-devoluciones] Por confirmar: {r2['por_confirmar']}")
        except Exception as e:
            print(f"[shein-devoluciones] Error en loop: {e}")
            _se.mal("shein", "devoluciones", e, 60)
        try:
            # devoluciones de TikTok: cada ~hora (la función se salta las vueltas intermedias); solo avisa en el panel
            from routers.tiktok import _hacer_sync_devoluciones_tiktok
            r3 = _hacer_sync_devoluciones_tiktok()
            if r3.get("por_confirmar"):
                print(f"[tiktok-devoluciones] Por confirmar: {r3['por_confirmar']}")
        except Exception as e:
            print(f"[tiktok-devoluciones] Error en loop: {e}")
        try:
            # estado de revisión de SHEIN (rechazados / negociaciones de precio): se deja calculado para el aviso del dashboard
            from routers.shein import _refrescar_revision_shein
            _refrescar_revision_shein()
            _se.registrar("shein", "revision", True)
        except Exception as e:
            print(f"[shein-revision] Error en loop: {e}")
            _se.mal("shein", "revision", e)
        _time.sleep(10 * 60)  # cada 10 minutos

def _loop_walmart_inventario():
    """Mantiene al día en Walmart el stock de lo que ya está publicado ahí (cada 30 min).
    Sin esto, un par vendido en la tienda/ML/SHEIN seguía ofreciéndose en Walmart."""
    _time.sleep(1200)
    while True:
        try:
            from routers.walmart import sincronizar_inventario, WALMART_CLIENT_ID
            if WALMART_CLIENT_ID:
                res = sincronizar_inventario(solo_publicados=True)
                _se.ok_res("walmart", "inventario", res, 30)
                if res.get("enviados"):
                    print(f"[walmart-inventario] Existencias enviadas: {res['enviados']} SKU(s)")
        except Exception as e:
            print(f"[walmart-inventario] Error en loop: {e}")
            _se.mal("walmart", "inventario", e, 30)
        _time.sleep(30 * 60)

def _loop_amazon_ventas():
    """Trae ventas nuevas de Amazon y descuenta inventario cada 10 minutos. No hace
    nada mientras no estén las variables AMAZON_* en Railway (cuenta sin conectar)."""
    _time.sleep(230)
    while True:
        try:
            from routers.amazon import _hacer_sync_ventas_amazon, _configurado
            if _configurado():
                res = _hacer_sync_ventas_amazon()
                _se.ok_res("amazon", "ventas", res)
                if res.get("procesadas") or res.get("enviados") or res.get("cancelados"):
                    print(f"[amazon-ventas] nuevas: {res['procesadas']} de {res['revisadas']} revisadas, enviadas: {res['enviados']}, canceladas: {res['cancelados']}")
        except Exception as e:
            print(f"[amazon-ventas] Error en loop: {e}")
            _se.mal("amazon", "ventas", e)
        _time.sleep(10 * 60)

def _loop_resenas():
    """Cada 6 horas pide reseña por correo a quien recibió un pedido web hace 7-45 días (una vez por pedido)."""
    _time.sleep(500)
    while True:
        try:
            res = resenas.procesar_solicitudes()
            if res.get("enviados"):
                print(f"[resenas] Solicitudes de reseña enviadas: {res['enviados']}")
        except Exception as e:
            print(f"[resenas] Error en loop: {e}")
        _time.sleep(6 * 60 * 60)


def _loop_restock():
    """Cada 10 minutos avisa por push a quien pidió «avísame cuando haya» de lo que ya volvió a tener existencias."""
    _time.sleep(400)
    while True:
        try:
            from routers.inventario import procesar_restock
            res = procesar_restock()
            if res.get("avisados"):
                print(f"[restock] Avisos enviados: {res['avisados']} ({res['variantes']} variante(s) con stock)")
        except Exception as e:
            print(f"[restock] Error en loop: {e}")
        _time.sleep(10 * 60)

def _loop_amazon_stock():
    """Cada 30 minutos manda a Amazon el stock del ERP de lo ya publicado (solo si la cuenta está activa y no es sandbox)."""
    _time.sleep(1700)
    while True:
        try:
            from routers.amazon import _hacer_sync_stock_amazon
            res = _hacer_sync_stock_amazon()
            _se.ok_res("amazon", "stock", res, 30)
            if res.get("actualizados"):
                print(f"[amazon-stock] Existencias enviadas: {res['actualizados']} de {res['revisados']} publicaciones")
            if res.get("errores"):
                print(f"[amazon-stock] errores: {res['errores'][:3]}")
        except Exception as e:
            print(f"[amazon-stock] Error en loop: {e}")
            _se.mal("amazon", "stock", e, 30)
        _time.sleep(30 * 60)

def _loop_tiktok_sync():
    """Sincroniza inventario con TikTok Shop cada 30 minutos si hay token activo."""
    _time.sleep(180)  # espera 3 min al arrancar
    while True:
        try:
            # Nueva sincronizacion (tiktok_sync.py): solo hace algo si el interruptor «existencias automaticas» esta encendido en el panel
            import tiktok_sync
            res_t = tiktok_sync.sync_existencias_auto()
            _se.ok_res("tiktok", "existencias", res_t, 30)
        except Exception as e:
            print(f"[tiktok-sync] Error en loop: {e}")
            _se.mal("tiktok", "existencias", e, 30)
        _time.sleep(30 * 60)  # cada 30 minutos

def _loop_tiktok_ventas():
    """Cada 10 minutos: registra los pedidos nuevos de TikTok Shop (pedido + descuento de inventario + aviso) y pone al dia los
    existentes. Solo hace algo si el interruptor «registrar pedidos» esta encendido en el panel."""
    _time.sleep(280)
    while True:
        try:
            import tiktok_sync
            res = tiktok_sync.hacer_sync_ventas_tiktok()
            _se.ok_res("tiktok", "ventas", res)
            if res.get("procesadas") or res.get("enviados") or res.get("entregados") or res.get("cancelados"):
                print(f"[tiktok-ventas] nuevas: {res['procesadas']}, enviadas: {res['enviados']}, entregadas: {res['entregados']}, canceladas: {res['cancelados']}")
            if res.get("errores"):
                print(f"[tiktok-ventas] errores: {res['errores'][:3]}")
        except Exception as e:
            print(f"[tiktok-ventas] Error en loop: {e}")
            _se.mal("tiktok", "ventas", e)
        _time.sleep(10 * 60)

def _loop_secuencias_wa():
    """Revisa cada 15 minutos si hay pasos de secuencias de WhatsApp (drip) que
    ya les toca enviarse y los manda."""
    _time.sleep(120)  # espera inicial
    while True:
        try:
            from routers.chatbot import procesar_secuencias_wa
            res = procesar_secuencias_wa()
            if res.get("enviados"):
                print(f"[secuencias-wa] Enviados: {res['enviados']} de {res.get('revisados', 0)} revisados")
        except Exception as e:
            print(f"[secuencias-wa] Error en loop: {e}")
        _time.sleep(15 * 60)  # cada 15 minutos

def _loop_correo_nuevo():
    """Revisa el Inbox de Zoho Mail cada 15 minutos y manda push a los admins
    suscritos (sitio='panel') cuando llega correo nuevo.
    Antes era cada 5 min (8,640 veces/mes) -- se bajó a 15 min (~2,880/mes)
    para reducir el consumo de Memory/Network en Railway, que es lo que
    hace que el plan Hobby de $5 casi siempre termine costando más."""
    _time.sleep(90)  # espera inicial
    while True:
        try:
            import zoho_mail
            from routers.push import enviar_push
            if zoho_mail.configurado():
                nuevos = zoho_mail.verificar_correo_nuevo()
                for m in nuevos:
                    enviar_push(
                        f"📧 Correo nuevo de {m['de']}",
                        m["asunto"],
                        url="/",
                        sitio="panel",
                    )
                if nuevos:
                    print(f"[correo-nuevo] Push enviado por {len(nuevos)} correo(s) nuevo(s)")
        except Exception as e:
            print(f"[correo-nuevo] Error en loop: {e}")
        _time.sleep(15 * 60)  # cada 15 minutos

def _loop_comprobantes_ia():
    """Cada 10 minutos lee con Claude los comprobantes recientes que se quedaron sin semáforo (máx. 5 por vuelta, para cuidar el costo)."""
    _time.sleep(240)
    while True:
        try:
            from comprobantes_ia import analizar_pendientes
            n = analizar_pendientes(5)
            if n:
                print(f"[comprobantes-ia] {n} comprobante(s) leído(s)")
        except Exception as e:
            print(f"[comprobantes-ia] {e}")
        _time.sleep(10 * 60)

def _loop_limpieza_cache():
    """Purga entradas vencidas del caché en memoria cada 10 minutos. El
    caché (cache.py) solo se limpia solo cuando alguien vuelve a pedir la
    MISMA clave vencida -- claves de baja frecuencia (ej. ssr_prod_{sku} por
    cada producto que visita un bot) se quedaban acumuladas en RAM sin
    límite hasta el próximo redeploy, y eso es lo que hacía que el uso de
    Memory en Railway subiera de forma constante durante días (ver Usage:
    Memory era ~75% del costo del plan Hobby)."""
    _time.sleep(300)  # espera inicial
    while True:
        try:
            borradas = cache_cleanup_expired()
            if borradas:
                print(f"[limpieza-cache] {borradas} entrada(s) vencida(s) purgada(s)")
        except Exception as e:
            print(f"[limpieza-cache] Error en loop: {e}")
        _time.sleep(10 * 60)  # cada 10 minutos

def _loop_reporte_semanal():
    """Cada lunes ~9am (hora Mexico, UTC-6) manda un push a los admins del
    panel con el resumen de la semana: sesiones/usuarios de GA4 y gasto/
    compras/ROAS de Meta Ads -- para no tener que entrar al panel a
    revisarlo. Revisa cada 30 min y solo dispara una vez por semana
    (guarda la fecha del último envío en memoria)."""
    _time.sleep(240)
    ultimo_envio = None
    while True:
        try:
            ahora_mx = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=6)
            if ahora_mx.weekday() == 0 and 9 <= ahora_mx.hour < 10 and ultimo_envio != ahora_mx.date():
                semana = analytics.metricas_semana()
                dias = (semana.get("dias") or [])[-7:]
                sesiones_semana = sum(d.get("sesiones", 0) for d in dias)
                usuarios_semana = sum(d.get("usuarios", 0) for d in dias)
                meta = analytics.meta_ads(periodo="last_7d")
                if meta.get("configurado") and not meta.get("error"):
                    gasto   = meta.get("total_gasto", 0)
                    compras = meta.get("total_compras", 0)
                    roas    = meta.get("roas_promedio", 0)
                    cuerpo  = f"{sesiones_semana} sesiones, {usuarios_semana} usuarios · Meta: ${gasto:,.0f} gastados, {compras} compras, ROAS {roas}x"
                else:
                    cuerpo = f"{sesiones_semana} sesiones, {usuarios_semana} usuarios · Meta Ads no disponible"
                push.enviar_push("📊 Resumen semanal", cuerpo, url="/", sitio="panel")
                ultimo_envio = ahora_mx.date()
                print(f"[reporte-semanal] Enviado: {cuerpo}")
        except Exception as e:
            print(f"[reporte-semanal] Error en loop: {e}")
        _time.sleep(30 * 60)  # revisa cada 30 minutos


def _loop_apartados_vencidos():
    """Cada mañana (~9am México) avisa por push al panel cuántos apartados ya vencieron. NO libera nada solo
    (eso lo decide la dueña): antes un apartado vencido solo se marcaba en rojo dentro de Carritos y su stock
    quedaba reservado indefinidamente sin que nadie se enterara."""
    _time.sleep(260)
    ultimo_aviso = None
    while True:
        try:
            ahora_mx = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=6)
            if 9 <= ahora_mx.hour < 10 and ultimo_aviso != ahora_mx.date():
                import urllib.parse as _up
                corte = _up.quote(_dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
                vencidos = supabase_get(f"pedidos?status=eq.apartado&apartado_hasta=lt.{corte}&select=id,nombre_cliente") or []
                ultimo_aviso = ahora_mx.date()
                if vencidos:
                    push.enviar_push(
                        "⏰ Apartados vencidos",
                        f"{len(vencidos)} apartado(s) ya vencieron y siguen reservando stock. Revisa Carritos.",
                        url="/?modulo=carritos", sitio="panel",
                    )
                    print(f"[apartados] aviso: {len(vencidos)} vencido(s)")
        except Exception as e:
            print(f"[apartados] Error en loop: {e}")
        _time.sleep(30 * 60)


def _loop_ritmo_mayoristas():
    """Cada mañana (~9am México) avisa por push qué mayoristas acaban de pasar su tiempo promedio entre pedidos (cada uno se avisa
    una sola vez, el día que cruza su promedio). La lista completa de atrasados está en Clientes → ⏰ Mayoristas."""
    _time.sleep(300)
    ultimo_aviso = None
    while True:
        try:
            ahora_mx = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=6)
            if 9 <= ahora_mx.hour < 10 and ultimo_aviso != ahora_mx.date():
                ultimo_aviso = ahora_mx.date()
                nuevos = [x for x in clientes.calcular_ritmo_mayoristas() if x.get("cruzo_hoy")]
                if nuevos:
                    nombres = ", ".join((x["nombre"] or "").title() for x in nuevos[:3]) + (f" y {len(nuevos) - 3} más" if len(nuevos) > 3 else "")
                    push.enviar_push(
                        "⏰ Mayoristas que ya tocan pedido",
                        f"{nombres} ya pasaron su tiempo promedio sin pedir.",
                        url="/?modulo=clientes", sitio="panel",
                    )
                    print(f"[ritmo-mayoristas] aviso: {len(nuevos)}")
        except Exception as e:
            print(f"[ritmo-mayoristas] Error en loop: {e}")
        _time.sleep(30 * 60)


def resumen_reabasto() -> dict | None:
    """Lo que hay que resurtir según las sugerencias de recompra (las mismas de Análisis → Compras) de la sucursal principal."""
    sucs = supabase_get("sucursales?activa=eq.true&select=id&order=created_at.asc&limit=1") or []
    if not sucs:
        return None
    sug = finanzas.sugerencias_recompra(sucs[0]["id"])
    if not isinstance(sug, list):
        return None
    urgentes = [s for s in sug if s.get("urgente")]
    orden = sorted(sug, key=lambda s: (not s.get("urgente"), s.get("dias_efectivos") if s.get("dias_efectivos") is not None else 9999))
    return {"modelos": len(sug), "urgentes": len(urgentes), "pares": sum(int(s.get("cantidad_sugerida") or 0) for s in sug),
            "top": [((s.get("nombre") or "").split(" ")[0] or s.get("sku") or "") for s in orden[:4]]}


def _loop_reabasto_semanal():
    """Cada lunes (~9am México) avisa por push qué hay que resurtir (Análisis → Compras arma la orden al proveedor con un clic).
    No crea órdenes solo: una orden guardada cuenta como deuda en Cuentas por pagar."""
    _time.sleep(320)
    ultimo_aviso = None
    while True:
        try:
            ahora_mx = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=6)
            if ahora_mx.weekday() == 0 and 9 <= ahora_mx.hour < 10 and ultimo_aviso != ahora_mx.date():
                ultimo_aviso = ahora_mx.date()
                r = resumen_reabasto()
                if r and r["modelos"]:
                    push.enviar_push(
                        "🔁 Reabasto de la semana",
                        f"{r['modelos']} modelo(s) por resurtir ({r['urgentes']} urgentes, ~{r['pares']} pares). "
                        f"Primero: {', '.join(x for x in r['top'] if x)}. Abre Análisis → Compras para armar la orden.",
                        url="/?modulo=analisis", sitio="panel",
                    )
                    print(f"[reabasto] aviso: {r}")
        except Exception as e:
            print(f"[reabasto] Error en loop: {e}")
        _time.sleep(30 * 60)


def _loop_finanzas_avisos():
    """Reportes y avisos de dinero por push (hora de México):
    - diario 9am: registra los gastos fijos del mes y avisa de pares vendidos ayer por debajo del precio de corrida (sin ofertas)
    - lunes 9am: ventas de la semana pasada contra la anterior + productos sin costo
    - día 1, 9am: resumen del mes anterior (ventas, gastos, utilidad, tu utilidad) y aviso del Excel para el contador
    - diario 9pm: ventas del día y «Tu utilidad» del mes en curso"""
    _time.sleep(340)
    hechos = {}
    while True:
        try:
            ahora = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=6)
            hoy = ahora.date()
            sucs = supabase_get("sucursales?activa=eq.true&select=id&order=created_at.asc&limit=1") or []
            sid = sucs[0]["id"] if sucs else None

            def una_vez(clave):
                if hechos.get(clave) == hoy:
                    return False
                hechos[clave] = hoy
                return True

            if sid and 9 <= ahora.hour < 10 and una_vez("manana"):
                finanzas._materializar_gastos_recurrentes(sid)   # gastos fijos del mes: se registran solos aunque nadie abra Finanzas
                al = finanzas.alertas_rentabilidad(sid, hoy - _dt.timedelta(days=1))
                if al["bajo_corrida"]:
                    pares = sum(x["pares"] for x in al["bajo_corrida"])
                    det = ", ".join(f"{x['modelo']} a ${x['precio']:,.0f} (corrida ${x['corrida']:,.0f})" for x in al["bajo_corrida"][:3])
                    push.enviar_push("⚠️ Ventas bajo el precio de corrida",
                                     f"Ayer se vendieron {pares} par(es) por debajo de la corrida: {det}.", url="/?modulo=finanzas", sitio="panel")
                if ahora.weekday() == 0:
                    lun = hoy - _dt.timedelta(days=7)
                    a = finanzas.ventas_rango(sid, finanzas._inicio_dia_mx(lun), finanzas._inicio_dia_mx(hoy))
                    b = finanzas.ventas_rango(sid, finanzas._inicio_dia_mx(lun - _dt.timedelta(days=7)), finanzas._inicio_dia_mx(lun))
                    cambio = f" ({(a['ventas'] - b['ventas']) / b['ventas'] * 100:+.0f}% contra la anterior)" if b["ventas"] else ""
                    extra = f" Ojo: {al['sin_costo']} producto(s) activos sin costo capturado." if al["sin_costo"] else ""
                    push.enviar_push("📈 Tu semana", f"Vendiste ${a['ventas']:,.0f} en {a['pedidos']} pedidos{cambio}.{extra}",
                                     url="/?modulo=finanzas", sitio="panel")
                if hoy.day == 1:
                    prev = (hoy - _dt.timedelta(days=1)).strftime("%Y-%m")
                    r = finanzas.reporte_financiero(sid, prev)
                    if isinstance(r, dict):
                        push.enviar_push(f"🗓️ Cierre de {r.get('mes_etiqueta', prev)}",
                                         f"Ventas ${r.get('total_ventas', 0):,.0f} · gastos ${r.get('total_gastos', 0):,.0f} · utilidad ${r.get('utilidad', 0):,.0f} · "
                                         f"tu utilidad ${r.get('tu_utilidad', 0):,.0f}. El Excel para tu contador está en Finanzas.",
                                         url="/?modulo=finanzas", sitio="panel")
            if sid and 21 <= ahora.hour < 22 and una_vez("noche"):
                d = finanzas.ventas_rango(sid, finanzas._inicio_dia_mx(hoy), finanzas._inicio_dia_mx(hoy + _dt.timedelta(days=1)))
                r = finanzas.reporte_financiero(sid)
                tu = f" · Tu utilidad del mes: ${r.get('tu_utilidad', 0):,.0f}" if isinstance(r, dict) else ""
                canales = ", ".join(f"{c['canal']} ${c['ventas']:,.0f}" for c in d["por_canal"][:3])
                push.enviar_push("📊 Tu día", f"Hoy: ${d['ventas']:,.0f} en {d['pedidos']} pedidos" + (f" ({canales})" if canales else "") + tu,
                                 url="/?modulo=finanzas", sitio="panel")
        except Exception as e:
            print(f"[finanzas-avisos] {e}")
        _time.sleep(20 * 60)


def _loop_redes_cola():
    """Redes automáticas: cada mañana (~8am México) propone publicaciones de modelos nuevos/resurtidos (quedan para aprobar en el panel)
    y cada 15 minutos publica las ya aprobadas cuya hora llegó."""
    from routers import redes as _redes
    _time.sleep(360)
    ultimo = None
    while True:
        try:
            ahora = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=6)
            if 8 <= ahora.hour < 9 and ultimo != ahora.date():
                ultimo = ahora.date()
                n = _redes.generar_propuestas()
                if n:
                    push.enviar_push("📣 Publicaciones para aprobar", f"Te preparé {n} publicación(es) de modelos nuevos. Revísalas en Publicaciones.",
                                     url="/?modulo=redes", sitio="panel")
            _redes.publicar_pendientes_cola()
        except Exception as e:
            print(f"[redes-cola] {e}")
        _time.sleep(15 * 60)


def _loop_chats_sin_responder():
    """Cada mañana (~9am México) avisa por push cuántas clientas llevan más de 24 h sin que nadie (ni Maya) les
    conteste. Hoy hay chats donde la clienta esperó días sin que nadie se enterara."""
    _time.sleep(280)
    ultimo_aviso = None
    while True:
        try:
            ahora_mx = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=6)
            if 9 <= ahora_mx.hour < 10 and ultimo_aviso != ahora_mx.date():
                from database import supabase_rpc
                ahora = _dt.datetime.now(_dt.timezone.utc)
                esperando = 0
                for c in (supabase_rpc("chats_lista", {"p_limite": 400, "p_msgs": 1}) or []):
                    ent, sal = c.get("ult_entrante"), c.get("ult_saliente")
                    if not ent:
                        continue
                    te = _dt.datetime.fromisoformat(ent.replace("Z", "+00:00"))
                    ts = _dt.datetime.fromisoformat(sal.replace("Z", "+00:00")) if sal else None
                    if (ts is None or te > ts) and (ahora - te).total_seconds() > 24 * 3600 and (ahora - te).days < 30:
                        esperando += 1
                ultimo_aviso = ahora_mx.date()
                if esperando:
                    push.enviar_push(
                        "⏳ Clientas sin respuesta",
                        f"{esperando} conversación(es) llevan más de 24 h sin respuesta. Revisa Conversaciones > Sin responder.",
                        url="/?modulo=conversaciones", sitio="panel",
                    )
                    print(f"[chats] aviso: {esperando} chat(s) sin responder")
        except Exception as e:
            print(f"[chats] Error en loop de sin responder: {e}")
        _time.sleep(30 * 60)


def _salud_integraciones():
    """Revisa cada integración y devuelve {nombre: error o None}."""
    res = {}
    try:
        r = mercadolibre.ping()
        res["MercadoLibre"] = None if r.get("ok") else str(r.get("error") or "token inválido")
    except Exception as e:
        res["MercadoLibre"] = str(e)[:120]
    try:
        if os.getenv("SHEIN_OPEN_KEY") or os.getenv("SHEIN_SECRET_KEY") or shein._secret_key():
            r = shein.ping()
            res["SHEIN"] = None if r.get("ok") else str(r.get("error") or "sin respuesta")[:160]
    except Exception as e:
        res["SHEIN"] = str(e)[:120]
    try:
        import urllib.request as _u
        tok = os.environ.get("WHATSAPP_TOKEN", "")
        if tok:
            _u.urlopen(_u.Request(f"https://graph.facebook.com/v25.0/me?access_token={tok}"), timeout=15).read()
            res["WhatsApp"] = None
    except Exception as e:
        res["WhatsApp"] = f"token rechazado o sin respuesta ({str(e)[:80]})"
    return res


def _loop_salud_integraciones():
    """Cada 30 min revisa ML, SHEIN y WhatsApp. Si una falla 2 veces seguidas avisa por push a los admins (máx. 1 aviso cada 12 h por
    integración) y avisa también cuando se recupera. Antes una integración caída pasaba días sin que nadie se enterara."""
    _time.sleep(400)
    fallas, avisado = {}, {}
    while True:
        try:
            for nombre, err in _salud_integraciones().items():
                if err is None:
                    if avisado.pop(nombre, None):
                        push.enviar_push(f"✅ {nombre} volvió a funcionar", "La conexión ya responde con normalidad.", url="/?modulo=conexiones", sitio="panel")
                    fallas[nombre] = 0
                    continue
                fallas[nombre] = fallas.get(nombre, 0) + 1
                print(f"[salud] {nombre} falla ({fallas[nombre]}): {err}")
                if fallas[nombre] >= 2 and (_time.time() - avisado.get(nombre, 0)) > 12 * 3600:
                    avisado[nombre] = _time.time()
                    push.enviar_push(f"⚠️ {nombre} no está conectado", f"{err[:150]}. Revisa Conexiones.", url="/?modulo=conexiones", sitio="panel")
        except Exception as e:
            print(f"[salud] Error en loop: {e}")
        _time.sleep(30 * 60)


@app.on_event("startup")
def _iniciar_hilos():
    # Carrito abandonado
    t1 = threading.Thread(target=_loop_carritos_abandonados, daemon=True)
    t1.start()
    print("[carrito-abandonado] Hilo de recordatorios iniciado (cada 15 min)")
    # Links de pago de pedidos cancelados a mano
    t1b = threading.Thread(target=_loop_links_cancelados, daemon=True)
    t1b.start()
    print("[links-cancelados] Hilo que vence links de pedidos cancelados iniciado (cada 5 min)")
    t1d = threading.Thread(target=_loop_catalogos_auto, daemon=True)
    t1d.start()
    print("[catalogos-auto] Hilo de catálogos automáticos iniciado (4 am, solo si cambió el stock)")
    t1c = threading.Thread(target=_loop_alertas_ubicacion, daemon=True)
    t1c.start()
    print("[alertas-ubicacion] Hilo de avisos 'salió de amarres' iniciado (cada 2 min)")
    # TikTok Shop sync
    t2 = threading.Thread(target=_loop_tiktok_sync, daemon=True)
    t2.start()
    print("[tiktok-sync] Hilo de sincronización de inventario iniciado (cada 30 min)")
    t2v = threading.Thread(target=_loop_tiktok_ventas, daemon=True)
    t2v.start()
    print("[tiktok-ventas] Hilo de pedidos de TikTok iniciado (cada 10 min; apagado hasta encender el interruptor)")
    # MercadoLibre: descontar inventario por ventas nuevas
    t3 = threading.Thread(target=_loop_ml_ventas, daemon=True)
    t3.start()
    print("[ml-ventas] Hilo de sincronización de ventas iniciado (cada 10 min)")
    # SHEIN: descontar inventario por ventas nuevas
    t3b = threading.Thread(target=_loop_shein_ventas, daemon=True)
    t3b.start()
    print("[shein-ventas] Hilo de sincronización de ventas iniciado (cada 10 min)")
    # Walmart: mantener existencias al día
    t3w = threading.Thread(target=_loop_walmart_inventario, daemon=True)
    t3w.start()
    print("[walmart-inventario] Hilo de existencias iniciado (cada 30 min)")
    # Walmart: ventas nuevas y estado de envío (cada 10 min)
    t3wv = threading.Thread(target=_loop_walmart_ventas, daemon=True)
    t3wv.start()
    print("[walmart-ventas] Hilo de ventas iniciado (cada 10 min)")
    # Temu: ventas y existencias (solo hacen algo si Temu está conectado y el interruptor correspondiente está encendido)
    threading.Thread(target=_loop_temu_ventas, daemon=True).start()
    threading.Thread(target=_loop_temu_stock, daemon=True).start()
    print("[temu] Hilos de ventas (10 min) y existencias (30 min) iniciados; apagados hasta encender sus interruptores")
    # SHEIN: mantener existencias al día
    t3bs = threading.Thread(target=_loop_shein_stock, daemon=True)
    t3bs.start()
    print("[shein-stock] Hilo de existencias iniciado (cada 30 min)")
    # Amazon: descontar inventario por ventas nuevas (solo si está configurado)
    t3c = threading.Thread(target=_loop_amazon_ventas, daemon=True)
    t3c.start()
    print("[amazon-ventas] Hilo de sincronización de ventas iniciado (cada 10 min, solo si hay credenciales)")
    # Avisos "volvió el stock" por push
    t3q = threading.Thread(target=_loop_resenas, daemon=True)
    t3q.start()
    print("[resenas] Hilo de solicitud de reseñas iniciado (cada 6 h)")
    t3r = threading.Thread(target=_loop_restock, daemon=True)
    t3r.start()
    print("[restock] Hilo de avisos de stock iniciado (cada 10 min)")
    # Amazon: existencias de lo publicado
    t3d = threading.Thread(target=_loop_amazon_stock, daemon=True)
    t3d.start()
    print("[amazon-stock] Hilo de existencias iniciado (cada 30 min, solo con la cuenta activa)")
    # Correo entrante: avisar a admins del panel
    t4 = threading.Thread(target=_loop_correo_nuevo, daemon=True)
    t4.start()
    print("[correo-nuevo] Hilo de aviso de correo entrante iniciado (cada 15 min)")
    # Secuencias de WhatsApp (drip)
    t5 = threading.Thread(target=_loop_secuencias_wa, daemon=True)
    t5.start()
    print("[secuencias-wa] Hilo de secuencias de WhatsApp iniciado (cada 15 min)")
    # Reporte semanal (GA4 + Meta Ads) por push a los admins del panel
    t6 = threading.Thread(target=_loop_reporte_semanal, daemon=True)
    t6.start()
    print("[reporte-semanal] Hilo de reporte semanal iniciado (lunes 9am)")
    # Salud de integraciones (aviso si se cae ML/SHEIN/WhatsApp)
    threading.Thread(target=_loop_salud_integraciones, daemon=True).start()
    print("[salud] Hilo de salud de integraciones iniciado (cada 30 min)")
    # Aviso diario de clientas sin responder
    t9 = threading.Thread(target=_loop_chats_sin_responder, daemon=True)
    t9.start()
    # Aviso diario de apartados vencidos
    t8 = threading.Thread(target=_loop_apartados_vencidos, daemon=True)
    t8.start()
    # Aviso diario de mayoristas que pasaron su tiempo promedio de pedido
    t10 = threading.Thread(target=_loop_ritmo_mayoristas, daemon=True)
    t10.start()
    # Limpieza periódica del caché en memoria (evita que crezca sin límite)
    t7 = threading.Thread(target=_loop_limpieza_cache, daemon=True)
    t7.start()
    # Redes automáticas (cola con aprobación)
    threading.Thread(target=_loop_redes_cola, daemon=True).start()
    # Reportes y avisos de dinero (gastos fijos, rentabilidad, día/semana/mes)
    threading.Thread(target=_loop_finanzas_avisos, daemon=True).start()
    # Aviso de reabasto cada lunes
    threading.Thread(target=_loop_reabasto_semanal, daemon=True).start()
    # Lectura automática de comprobantes de pago (semáforo, modo «solo sugerir»)
    threading.Thread(target=_loop_comprobantes_ia, daemon=True).start()
    print("[limpieza-cache] Hilo de limpieza de caché iniciado (cada 10 min)")

@app.get("/")
def inicio():
    return {
        "mensaje": "ERP Zapatillas May funcionando",
        "version": "1.0.0",
        "commit": (os.getenv("RAILWAY_GIT_COMMIT_SHA") or "")[:7]   # para saber qué versión está desplegada
    }

@app.get("/salud")
def salud():
    try:
        supabase_get("sucursales")
        return {"estado": "ok", "base_de_datos": "conectada"}
    except Exception as e:
        return JSONResponse(status_code=503, content={"estado": "error", "detalle": "base de datos no disponible"})
        # redeploy finanzas
        
@app.get("/health")
def health():
    return {"ok": True}

@app.get("/utils/cp/{cp}")
def buscar_cp(cp: str):
    """Proxy SEPOMEX: devuelve estado, ciudad y colonias para un CP mexicano."""
    import urllib.request, json, re
    cp = re.sub(r'\D', '', cp)[:5]
    if len(cp) != 5:
        return {"error": "CP inválido"}
    try:
        req = urllib.request.Request(
            f"https://sepomex.nitrostudio.com.mx/api/latest/cp/{cp}.json",
            headers={"User-Agent": "ZapatillasMay/1.0"}
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            data = json.loads(r.read())
        posts = data.get("data", {}).get("postcodes", [])
        if not posts:
            return {"error": "CP no encontrado"}
        estado = (posts[0].get("d_estado") or "").strip()
        ciudad = (posts[0].get("d_mnpio") or posts[0].get("d_ciudad") or "").strip()
        colonias = sorted({(p.get("d_asenta") or "").strip() for p in posts if p.get("d_asenta")})
        return {"estado": estado, "ciudad": ciudad, "colonias": colonias}
    except Exception as e:
        return {"error": str(e)}

@app.get("/cache/stats")
def cache_estado(_staff=Depends(require_staff)):
    """Ver qué hay en caché y cuánto tiempo le queda a cada clave."""
    return cache_stats()

@app.get("/diagnostico/trafico")
def diagnostico_trafico(_admin=Depends(require_admin)):
    """Qué rutas y qué servicios externos mueven más datos, y qué corría cuando subió la memoria (se reinicia en cada deploy)."""
    import medicion_trafico
    return medicion_trafico.resumen()

# Medición pasiva de tráfico/memoria (solo cuenta; si falla no afecta al servidor)
import medicion_trafico as _medicion_trafico
_medicion_trafico.instalar(app)

@app.post("/cache/limpiar")
def cache_limpiar(_staff=Depends(require_staff)):
    """Limpiar todo el caché manualmente (fuerza recarga desde Supabase)."""
    for prefijo in ("productos", "variantes", "inventario", "tpl_", "seo_", "ssr_"):
        cache_invalidate_prefix(prefijo)
    return {"ok": True, "mensaje": "Caché limpiado"}
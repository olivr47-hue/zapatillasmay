import { iniciarMascota } from './portal-mascota.js'
import { zmImg } from './img-cdn.js'
// ─────────────────────────────────────────────────────────────
//  Portal de cliente mayoreo — integrado en el panel
//  Se carga cuando el login detecta un cliente (tipo = zapateria)
// ─────────────────────────────────────────────────────────────

const PC_API        = '/api'
const PC_SESION_KEY = 'pc_sesion'
const PC_CARRITO_KEY = 'pc_carrito'
// Snapshot del carrito tal como quedó la ÚLTIMA VEZ que se confirmó sincronizado
// con éxito contra el servidor -- ver pcRestaurarCarritoDeServidor() y
// pcRefrescarCarritoSiCambio() para por qué existe (evita que un borrado
// reaparezca si se recarga/refresca antes de que el servidor se entere).
const PC_CARRITO_SYNCED_KEY = 'pc_carrito_synced'
// Marca el pedido-borrador que respalda el carrito activo en el servidor, para
// distinguirlo de un pedido real sin importar su status (incluso ya cancelado).
const PC_BORRADOR_MARCA = '[carrito-respaldo]'
const TALLAS_ORDEN  = ['22','22.5','23','23.5','24','24.5','25','25.5','26','26.5','27','Unica']

window._pcModoCompartir = false
window._pcCompartirSeleccion = []

// "Nuevo" se calcula por fecha real de alta (últimos 30 días), no por la
// bandera manual `nuevo` -- no se apagaba sola con el tiempo ni se llenaba
// en todas las vías de alta de producto (ej. import masivo), así que
// modelos genuinamente recientes no aparecían y otros de meses atrás se
// quedaban marcados para siempre. `created_at` sí lo pone siempre la BD.
const esNuevo = (p) => p && p.created_at && (Date.now() - new Date(p.created_at).getTime()) < 30*24*60*60*1000

const money = (n) => '$' + Math.round(parseFloat(n) || 0).toLocaleString('es-MX')
const esc   = (s) => String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;')
// Calcula precio mayoreo con fallback a precio_menudeo - descuento
// Buen Fin: los modelos de la promocion van a precio de corrida aunque la clienta lleve tallas y colores variados (el servidor aplica lo mismo)
const pcEsBF = (id) => !!(typeof pc !== 'undefined' && pc.buenFin && pc.buenFin.activa && pc.buenFin.ids.has(String(id)))
const precioM3 = (p) => pcEsBF(p.id) ? precioCorrida(p) : parseFloat(p.precio_mayoreo3) || Math.max(0, parseFloat(p.precio_menudeo || 0) - 30)
const precioM6 = (p) => pcEsBF(p.id) ? precioCorrida(p) : parseFloat(p.precio_mayoreo6) || Math.max(0, parseFloat(p.precio_menudeo || 0) - 70)
const precioCorrida = (p) => parseFloat(p.precio_corrida) || Math.max(0, parseFloat(p.precio_menudeo || 0) - 100)

// ── Herramientas de venta (precio al público y ganancia) ─────────────────────────────────────
// Precio sugerido al público = el mismo que ve cualquier clienta en zapatillasmay.mx (precio del panel + $80, salvo ofertas).
// La mayorista puede en cambio fijar su propio margen en %, que se guarda en su navegador.
const PC_MARGEN_KEY = 'pc_margen_v2'   // v2: el valor por defecto ahora es costo + 40%
function pcMargen() {
  try {
    const m = JSON.parse(localStorage.getItem(PC_MARGEN_KEY) || 'null')
    if (m && (m.modo === 'sugerido' || m.modo === 'porcentaje')) return { modo: m.modo, pct: Math.min(300, Math.max(1, Number(m.pct) || 40)) }
  } catch {}
  return { modo: 'porcentaje', pct: 40 }   // por defecto: costo + 40%
}
function pcGuardarMargen(m) { try { localStorage.setItem(PC_MARGEN_KEY, JSON.stringify(m)) } catch {} }
const pcPrecioWeb = (p) => p.es_oferta ? (parseFloat(p.precio_menudeo) || 0) : (parseFloat(p.precio_menudeo) || 0) + 80
function pcPrecioPublico(p) {
  const m = pcMargen()
  if (m.modo === 'sugerido') return pcPrecioWeb(p)
  // Costo de la mayorista = precio de 3-5 pares (el mismo que paga en el carrito, también en ofertas)
  return Math.ceil(precioM3(p) * (1 + m.pct / 100) / 10) * 10   // redondeado a la decena
}

// ── Opciones del catálogo PDF (precios de venta, nombre del negocio, WhatsApp) ──────────────────
const PC_CAT_CFG_KEY = 'pc_catalogo_cfg_v1'
function pcCatCfg() {
  try {
    const c = JSON.parse(localStorage.getItem(PC_CAT_CFG_KEY) || 'null')
    if (c) return {
      precio: ['ninguno', 'pct', 'fijo'].includes(c.precio) ? c.precio : 'ninguno',
      pct: Math.min(300, Math.max(1, Number(c.pct) || 40)),
      fijo: Math.min(100000, Math.max(0, Number(c.fijo) || 0)),
      negocio: String(c.negocio || '').slice(0, 40),
      tel: String(c.tel || '').replace(/\D/g, '').slice(0, 13),
    }
  } catch {}
  return { precio: 'ninguno', pct: 40, fijo: 100, negocio: '', tel: String(pc.clienteData?.telefono || '').replace(/\D/g, '').slice(-10) }
}
function pcCatGuardarCfg(c) { try { localStorage.setItem(PC_CAT_CFG_KEY, JSON.stringify(c)) } catch {} }
// Precio que verá su clienta en el PDF: SIEMPRE sobre su costo (precio de 3-5 pares); el costo de mayoreo nunca se imprime
function pcPrecioCatalogo(p, cfg) {
  if (!cfg || cfg.precio === 'ninguno') return null
  const costo = precioM3(p)
  const v = cfg.precio === 'pct' ? costo * (1 + cfg.pct / 100) : costo + cfg.fijo
  return Math.ceil(v / 10) * 10   // redondeado a la decena
}

// ── Estado global ────────────────────────────────────────────
const pc = {
  sesion:   null,
  tab:      localStorage.getItem('pc_active_tab_admin') || 'inicio',
  productos: [],
  variantes: [],
  inventario: [],
  carrito:  [],
  pedidos:  [],
  referido: null,
  clienteData: null,
  filtroCat: '',
  filtroNuevos: false,
  soloBuenFin: false,
  buenFin: { activa: false, ids: new Set(), inicio: '', fin: '' },
  busqueda: '',
  filtroTallas: [],
  filtroColores: [],
  filtrosExpandido: false,
  datosCargados: false,
  masVendidos: [],
  modelosSugeridos: [],
  _borradorServerId: null, // id del pedido status=borrador que respalda el carrito activo en el servidor
}

function pcAuthHeaders() {
  const token = localStorage.getItem('erp_token')
  return token
    ? { 'Content-Type': 'application/json', 'Authorization': `Bearer ${token}` }
    : { 'Content-Type': 'application/json' }
}

// Limpia la sesión inválida/vencida y manda al login -- mismo tratamiento que
// el interceptor global da a un 401, pero disparado aquí para los 403 de
// cliente_autorizado() que ese interceptor no detecta (solo mira 401).
let _pcRelogEnCurso = false
function pcForzarRelogin() {
  if (_pcRelogEnCurso) return
  _pcRelogEnCurso = true
  try {
    localStorage.removeItem('erp_token')
    localStorage.removeItem('pc_sesion')
  } catch (e) {}
  alert('Tu sesión expiró. Inicia sesión de nuevo.')
  location.reload()
}

// ── Tema claro/oscuro ────────────────────────────────────────
// Las variables --pc-* del bloque <style> cambian con el atributo
// data-pc-theme del <html>; aquí solo se alterna ese atributo.
function pcAplicarTema(tema) {
  document.documentElement.setAttribute('data-pc-theme', tema === 'dark' ? 'dark' : 'light')
}
function pcIconoTema(tema) {
  // Muestra el icono del tema al que se CAMBIARÁ (sol si estás en oscuro, luna si estás en claro).
  return tema === 'dark' ? '☀️' : '🌙'
}
window.pcToggleTema = () => {
  const actual = document.documentElement.getAttribute('data-pc-theme') === 'dark' ? 'dark' : 'light'
  const nuevo = actual === 'light' ? 'dark' : 'light'
  pcAplicarTema(nuevo)
  try { localStorage.setItem('pc_tema', nuevo) } catch {}
  document.querySelectorAll('[data-pc-tema-icono]').forEach(el => { el.textContent = pcIconoTema(nuevo) })
}

// ── Entry point ──────────────────────────────────────────────
export function renderPortalCliente(sesionData) {
  pc.sesion = sesionData
  _pcInitAnalytics()
  // Tema: claro por defecto; recuerda la última elección del cliente.
  try { pcAplicarTema(localStorage.getItem('pc_tema') === 'dark' ? 'dark' : 'light') } catch {}
  try { pc.carrito = JSON.parse(localStorage.getItem(PC_CARRITO_KEY) || '[]') } catch { pc.carrito = [] }
  try {
    renderPC()
  } catch(err) {
    const app = document.querySelector('#app')
    const errDiv = document.createElement('div')
    errDiv.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#dc2626;color:white;padding:16px;z-index:9999;font-family:monospace;font-size:13px'
    errDiv.textContent = 'renderPC ERROR: ' + (err?.message || String(err))
    document.body.appendChild(errDiv)
    return
  }
  cargarDatosPC()
  _pcInitPush()
}

// Antes no había ninguna forma de medir cuánta gente entra al portal
// mayorista -- GA4 solo estaba instalado en la tienda pública. Se activa
// aquí (no en el HTML) para que el uso del panel de administración (mismo
// bundle) nunca se mezcle con las métricas de las clientas.
// Avisos de lo que las mayoristas HACEN en el portal (no solo qué pestaña abren): sin ellos Analytics las contaba como «rebote»
// aunque estuvieran armando un pedido. Nunca debe tumbar el portal.
function _pcEvt(nombre, params) {
  try { if (typeof gtag === 'function' && !window.__zmInterno) gtag('event', nombre, params || {}) } catch (e) {}
}
let _pcUltCarritoEvt = ''
let _pcAnalyticsInit = false
function _pcInitAnalytics() {
  if (_pcAnalyticsInit || typeof gtag !== 'function' || window.__zmInterno) return
  _pcAnalyticsInit = true
  try {
    gtag('js', new Date())
    gtag('config', 'G-QX8MK3D4RY', {
      page_title: 'Portal mayorista',
      page_path: '/portal-mayoreo',
    })
  } catch (e) { /* si falla GA4 no debe tumbar el portal */ }
}

// ── Notificaciones push (avisos de pedido/promos, como WhatsApp) ──────
function _pcUrlBase64ToUint8Array(base64String) {
  const padding = '='.repeat((4 - (base64String.length % 4)) % 4)
  const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/')
  const raw = atob(base64)
  const output = new Uint8Array(raw.length)
  for (let i = 0; i < raw.length; ++i) output[i] = raw.charCodeAt(i)
  return output
}

async function _pcSuscribirPush() {
  try {
    const reg = await navigator.serviceWorker.register('/sw-push.js')
    const permiso = await Notification.requestPermission()
    if (permiso !== 'granted') return
    const res = await fetch(`${PC_API}/push/public-key`)
    const { publicKey, configurado } = await res.json()
    if (!configurado) return
    const sub = await reg.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: _pcUrlBase64ToUint8Array(publicKey),
    })
    await fetch(`${PC_API}/push/suscribir`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        subscription: sub.toJSON(), sitio: 'portal',
        cliente_id: pc.sesion?.cliente_id || null, user_agent: navigator.userAgent,
      }),
    })
  } catch (e) { /* silencioso */ }
}

function _pcInitPush() {
  if (!('serviceWorker' in navigator) || !('PushManager' in window)) return
  if (Notification.permission === 'granted') { _pcSuscribirPush(); return }
  if (Notification.permission === 'denied') return
  try { if (localStorage.getItem('pc_push_dismissed')) return } catch (e) {}
  if (document.getElementById('pc-push-banner')) return
  setTimeout(() => {
    const el = document.createElement('div')
    el.id = 'pc-push-banner'
    el.style.cssText = 'position:fixed;bottom:16px;left:16px;right:16px;max-width:380px;margin:0 auto;background:var(--pc-card);border:1px solid var(--pc-border-2);color:var(--pc-text);border-radius:14px;padding:14px 16px;box-shadow:0 8px 24px rgba(0,0,0,0.4);z-index:9999;display:flex;align-items:center;gap:12px'
    el.innerHTML = `
      <span style="font-size:1.6rem;flex-shrink:0">🔔</span>
      <div style="flex:1;min-width:0">
        <p style="margin:0 0 2px;font-size:0.85rem;font-weight:700">Activa avisos</p>
        <p style="margin:0;font-size:0.78rem;color:var(--pc-text-4)">Te avisamos de tu pedido y promociones.</p>
      </div>
      <div style="display:flex;flex-direction:column;gap:4px;flex-shrink:0">
        <button id="pc-push-si" style="background:#E91E8C;color:#fff;border:none;border-radius:8px;padding:6px 12px;font-size:0.78rem;font-weight:700;cursor:pointer">Activar</button>
        <button id="pc-push-no" style="background:transparent;color:var(--pc-text-4);border:none;font-size:0.72rem;cursor:pointer;padding:2px">No, gracias</button>
      </div>`
    document.body.appendChild(el)
    document.getElementById('pc-push-si').onclick = () => { el.remove(); _pcSuscribirPush() }
    document.getElementById('pc-push-no').onclick = () => { el.remove(); try { localStorage.setItem('pc_push_dismissed', '1') } catch (e) {} }
  }, 6000)
}

// ── Render principal ─────────────────────────────────────────
function renderPC() {
  const app = document.querySelector('#app')
  app.innerHTML = `
  <div id="pc-root" style="display:flex;min-height:100vh;width:100%;background:var(--pc-bg);font-family:'DM Sans',sans-serif;color:var(--pc-text)">

    <!-- Overlay de Sidebar en móvil -->
    <div id="pc-sidebar-overlay" onclick="pcToggleSidebar()" style="display:none;position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(0,0,0,0.5);z-index:190;transition:opacity 0.25s"></div>

    <!-- Sidebar -->
    <aside id="pc-sidebar" style="width:220px;flex-shrink:0;background:var(--pc-bg-elev);border-right:1px solid var(--pc-border);display:flex;flex-direction:column;padding:0;transition:width 0.2s">
      <!-- Logo -->
      <div style="padding:24px 20px 20px;border-bottom:1px solid var(--pc-border)">
        <div style="display:flex;align-items:center;gap:8px;margin-bottom:4px">
          <span style="width:8px;height:8px;border-radius:50%;background:#E91E8C;flex-shrink:0"></span>
          <span style="font-size:0.65rem;font-weight:700;letter-spacing:0.14em;text-transform:uppercase;color:#E91E8C">Zapatillas May</span>
        </div>
        <p style="font-size:0.75rem;font-weight:600;color:var(--pc-text-3);margin:0">Portal Mayoreo <span style="font-size:0.6rem;color:var(--pc-muted-2)">v5</span></p>
        <p style="font-size:0.72rem;color:var(--pc-muted);margin:2px 0 0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(pc.sesion?.nombre || '')}</p>
      </div>

      <!-- Nav -->
      <nav style="flex:1;padding:12px 10px;display:flex;flex-direction:column;gap:2px" id="pc-nav">
        ${pcNavItem('inicio',   '🏠', 'Mi resumen')}
        ${pcNavItem('novedades','✨', 'Novedades')}
        ${pcNavItem('catalogo', '👟', 'Productos')}
        ${pcNavItem('catalogos','📥', 'Catálogos')}
        ${pcNavItem('vender',   '💰', 'Vender')}
        ${pcNavItem('registro', '📒', 'Mi registro')}
        ${pcNavItem('carrito',  '🛒', 'Carrito')}
        ${pcNavItem('apartados','🔒', 'Apartados')}
        ${pcNavItem('pedidos',  '📦', 'Mis pedidos')}
        ${pcNavItem('sugerencias','💡', 'Sugerencias')}
        ${pcNavItem('cuenta',   '👤', 'Mi cuenta')}
        ${pc.buenFin.activa ? `<button id="pc-nav-bf" class="pc-nav-item" style="color:#E91E8C;font-weight:700" onclick="pcVerBuenFin()">🏷️ Buen Fin</button>` : ''}
        <a class="pc-nav-item" target="_blank" rel="noopener" style="text-decoration:none" href="https://wa.me/5214792244560?text=${encodeURIComponent('Hola, soy ' + (pc.sesion?.nombre || 'cliente') + ' del portal mayoreo y tengo una pregunta 👋')}">💬 WhatsApp (tu asesora)</a>
      </nav>

      <!-- Tema + Cerrar sesión -->
      <div style="padding:12px 10px;border-top:1px solid var(--pc-border);display:flex;flex-direction:column;gap:8px">
        <button onclick="pcAbrirCalculadora()" style="width:100%;padding:8px 12px;background:transparent;border:1px solid var(--pc-border-2);border-radius:8px;color:var(--pc-text-3);font-family:inherit;font-size:0.78rem;cursor:pointer;text-align:left;transition:all 0.15s;display:flex;align-items:center;gap:8px"
          onmouseover="this.style.borderColor='#E91E8C';this.style.color='#E91E8C'" onmouseout="this.style.borderColor='var(--pc-border-2)';this.style.color='var(--pc-text-3)'">
          <span>🧮</span> Calculadora
        </button>
        <button onclick="pcToggleTema()" style="width:100%;padding:8px 12px;background:transparent;border:1px solid var(--pc-border-2);border-radius:8px;color:var(--pc-text-3);font-family:inherit;font-size:0.78rem;cursor:pointer;text-align:left;transition:all 0.15s;display:flex;align-items:center;gap:8px"
          onmouseover="this.style.borderColor='#E91E8C';this.style.color='#E91E8C'" onmouseout="this.style.borderColor='var(--pc-border-2)';this.style.color='var(--pc-text-3)'">
          <span data-pc-tema-icono>${pcIconoTema(document.documentElement.getAttribute('data-pc-theme') === 'light' ? 'light' : 'dark')}</span> Cambiar tema
        </button>
        <button onclick="pcCerrarSesion()" style="width:100%;padding:8px 12px;background:transparent;border:1px solid var(--pc-border-2);border-radius:8px;color:var(--pc-muted);font-family:inherit;font-size:0.78rem;cursor:pointer;text-align:left;transition:all 0.15s"
          onmouseover="this.style.borderColor='#E91E8C';this.style.color='#E91E8C'" onmouseout="this.style.borderColor='var(--pc-border-2)';this.style.color='var(--pc-muted)'">
          ← Cerrar sesión
        </button>
      </div>
    </aside>

    <!-- Contenido principal -->
    <main id="pc-main" style="flex:1;overflow-y:auto;min-width:0">
      <!-- Topbar móvil -->
      <div id="pc-topbar" style="display:none;align-items:center;justify-content:space-between;padding:14px 16px;background:var(--pc-bg-elev);border-bottom:1px solid var(--pc-border);position:sticky;top:0;z-index:50">
        <div style="display:flex;align-items:center;gap:8px">
          <span style="width:7px;height:7px;border-radius:50%;background:#E91E8C"></span>
          <span style="font-size:0.7rem;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;color:#E91E8C">Portal Mayoreo</span>
        </div>
        <div style="display:flex;align-items:center;gap:4px">
          <button onclick="pcAbrirCalculadora()" title="Calculadora" aria-label="Calculadora" style="background:none;border:none;color:var(--pc-text-3);cursor:pointer;padding:4px;font-size:1.05rem;line-height:1">🧮</button>
          <button onclick="pcToggleTema()" title="Cambiar tema" style="background:none;border:none;color:var(--pc-text-3);cursor:pointer;padding:4px;font-size:1.05rem;line-height:1"><span data-pc-tema-icono>${pcIconoTema(document.documentElement.getAttribute('data-pc-theme') === 'light' ? 'light' : 'dark')}</span></button>
          
          <button onclick="pcIrA('carrito')" title="Ver carrito" style="background:none;border:none;color:var(--pc-text-3);cursor:pointer;padding:4px;position:relative;display:flex;align-items:center;justify-content:center">
            🛒
            <span id="pc-topbar-cart-badge" style="position:absolute;top:-2px;right:-2px;background:#E91E8C;color:#fff;border-radius:100px;min-width:16px;height:16px;display:none;align-items:center;justify-content:center;font-size:0.6rem;font-weight:800;padding:0 3px"></span>
          </button>

          <button onclick="pcToggleSidebar()" style="background:none;border:none;color:var(--pc-text-3);cursor:pointer;padding:4px">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="18" x2="21" y2="18"/></svg>
          </button>
        </div>
      </div>

      <!-- Área de contenido -->
      <div id="pc-content" style="padding:28px 32px;max-width:1200px">
        <div style="text-align:center;padding:60px;color:var(--pc-muted-2)">
          <div style="width:32px;height:32px;border:3px solid #E91E8C;border-top-color:transparent;border-radius:50%;animation:spin 0.8s linear infinite;margin:0 auto 16px"></div>
          Cargando...
        </div>
      </div>
    </main>
  </div>

  <!-- ═══ BOTTOM NAV estilo app (solo móvil) ═══ -->
  <nav id="pc-bottomnav" aria-label="Navegación principal">
    <button class="pc-nav-item pc-bn-item${pc.tab === 'inicio' ? ' activo' : ''}" onclick="pcIrA('inicio')" aria-label="Inicio">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M3 11l9-8 9 8"/><path d="M5 10v10h14V10"/></svg>
      <span>Inicio</span>
    </button>
    <button class="pc-nav-item pc-bn-item${pc.tab === 'catalogo' ? ' activo' : ''}" onclick="pcIrA('catalogo')" aria-label="Productos">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg>
      <span>Productos</span>
    </button>
    <button class="pc-bn-item pc-bn-search" onclick="pcBottomSearch()" aria-label="Buscar">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/></svg>
      <span>Buscar</span>
    </button>
    <button class="pc-nav-item pc-bn-item pc-bn-cart${pc.tab === 'carrito' ? ' activo' : ''}" onclick="pcIrA('carrito')" aria-label="Carrito">
      <span class="pc-bn-cart-wrap">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M6 2L3 6v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6l-3-4z"/><path d="M3 6h18"/><path d="M16 10a4 4 0 0 1-8 0"/></svg>
        <span class="pc-bn-badge" id="pc-bn-cart-badge" style="display:none" aria-hidden="true">0</span>
      </span>
      <span>Carrito</span>
    </button>
    <button class="pc-nav-item pc-bn-item${pc.tab === 'novedades' ? ' activo' : ''}" onclick="pcIrA('novedades')" aria-label="Novedades">
      <span class="pc-bn-cart-wrap">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3z"/><path d="M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8L19 15z"/></svg>
        <span class="pc-bn-badge" id="pc-bn-nov-badge" style="display:none" aria-hidden="true">0</span>
      </span>
      <span>Novedades</span>
    </button>
    <button id="pc-bn-mas" class="pc-nav-item pc-bn-item${['vender', 'registro', 'catalogos', 'apartados', 'pedidos', 'sugerencias', 'cuenta'].includes(pc.tab) ? ' activo' : ''}" onclick="pcToggleSidebar()" aria-label="Más opciones">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="5" cy="12" r="1.6"/><circle cx="12" cy="12" r="1.6"/><circle cx="19" cy="12" r="1.6"/></svg>
      <span>Más</span>
    </button>
  </nav>


  <style>
    /* ── Tema (claro por defecto, oscuro con data-pc-theme="dark") ── */
    :root {
      --pc-bg: #f3f4f9; --pc-bg-elev: #ffffff; --pc-card: #ffffff;
      --pc-border: #e6e8f0; --pc-border-2: #d4d8e4; --pc-hover: #eef0f6;
      --pc-text: #1b1b2c; --pc-text-2: #33334a; --pc-text-3: #52526a;
      --pc-text-4: #6f6f88; --pc-muted: #8a8aa0; --pc-muted-2: #a8a8bc;
      --pc-purple: #7c3aed; --pc-green: #059669;
    }
    :root[data-pc-theme="dark"] {
      --pc-bg: #0f0f1c; --pc-bg-elev: #0c0c17; --pc-card: #161625;
      --pc-border: #1e1e30; --pc-border-2: #2a2a40; --pc-hover: #161625;
      --pc-text: #e2e2f0; --pc-text-2: #c0c0e0; --pc-text-3: #a0a0c0;
      --pc-text-4: #8888aa; --pc-muted: #5a5a7a; --pc-muted-2: #3a3a5c;
      --pc-purple: #b39ddb; --pc-green: #4ade80;
    }
    @keyframes spin { to { transform: rotate(360deg) } }
    #pc-bottomnav { display: none; }
    @media (max-width: 768px) {
      /* El menú queda POR ENCIMA de la barra de abajo (antes esa barra tapaba "Cambiar tema" y "Cerrar sesión") y se desplaza
         si no cabe en pantallas bajas (ahora tiene 10 secciones). */
      #pc-sidebar { position:fixed;left:0;top:0;bottom:0;z-index:230;transform:translateX(-100%);transition:transform 0.25s;
        overflow-y:auto;-webkit-overflow-scrolling:touch;overscroll-behavior:contain;padding-bottom:env(safe-area-inset-bottom); }
      #pc-sidebar.open { transform:translateX(0); }
      #pc-sidebar-overlay { z-index:220 !important; }
      #pc-topbar { display:flex!important; }
      #pc-content { padding:20px 16px!important; }
      .pc-prod-grid { grid-template-columns:repeat(2,1fr)!important; gap:10px!important; }
      .pc-cart-layout { grid-template-columns:1fr!important; }
      .pc-cart-summary { position:static!important; width:100%!important; }

      /* Bottom nav estilo app */
      #pc-bottomnav {
        display: flex;
        position: fixed; left: 0; right: 0; bottom: 0; z-index: 210;
        background: var(--pc-bg-elev);
        backdrop-filter: blur(20px); -webkit-backdrop-filter: blur(20px);
        border-top: 1px solid var(--pc-border);
        padding: 6px 4px calc(6px + env(safe-area-inset-bottom));
        box-shadow: 0 -4px 24px rgba(0,0,0,0.12);
      }
      .pc-bn-item {
        flex: 1; min-width: 0; background: none; border: none; cursor: pointer;
        display: flex; flex-direction: column; align-items: center; gap: 2px;
        padding: 6px 1px; color: var(--pc-muted); font-family: inherit;
        font-size: 0.58rem; font-weight: 600; text-decoration: none;
        transition: color 0.18s, transform 0.18s;
        -webkit-tap-highlight-color: transparent;
      }
      .pc-bn-item span:last-child { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 100%; }
      /* La regla general .pc-nav-item (más abajo) pisaba el tamaño de letra y la separación de estos botones: los textos salían
         grandes y cortados ("Pro…", "Ven…"). Con el id gana siempre. */
      #pc-bottomnav .pc-bn-item { font-size: 0.62rem; gap: 2px; padding: 6px 1px; width: auto; justify-content: flex-start; text-align: center; border-radius: 10px; }
      #pc-bottomnav.pc-bn-compacto .pc-bn-item { font-size: 0.55rem; }
      .pc-bn-item svg { width: 20px; height: 20px; transition: transform 0.2s cubic-bezier(0.34,1.56,0.64,1); }
      .pc-bn-item:active { transform: scale(0.92); }
      .pc-bn-item:active svg { transform: scale(1.12); }
      .pc-bn-item.activo { color: #E91E8C; background: none; }
      /* Botón Buscar destacado (centro) */
      .pc-bn-search svg {
        background: #E91E8C; color: white;
        border-radius: 50%; padding: 6px; width: 32px; height: 32px;
        box-shadow: 0 4px 14px rgba(233,30,140,0.45); margin-top: -13px;
      }
      .pc-bn-search span:last-child { margin-top: 1px; }
      /* Cuando aparece "Apartados" (7 iconos en vez de 6) se achica un poco
         más para que quepan todos sin que "Cuenta" quede apretado -- ver
         _pcActualizarBottomNavApartados, que agrega/quita esta clase. */
      #pc-bottomnav.pc-bn-compacto .pc-bn-item { font-size: 0.52rem; padding: 6px 0; gap: 1px; }
      #pc-bottomnav.pc-bn-compacto .pc-bn-item svg { width: 18px; height: 18px; }
      #pc-bottomnav.pc-bn-compacto .pc-bn-search svg { width: 29px; height: 29px; padding: 5px; margin-top: -11px; }
      .pc-bn-cart-wrap { position: relative; display: inline-flex; }
      .pc-bn-badge {
        position: absolute; top: -6px; right: -8px;
        background: #E91E8C; color: white;
        min-width: 16px; height: 16px; border-radius: 100px; padding: 0 4px;
        font-size: 0.6rem; font-weight: 700; display: flex; align-items: center; justify-content: center;
        box-shadow: 0 2px 6px rgba(233,30,140,0.45);
      }
      /* Espacio para que el bottom-nav no tape contenido ni los flotantes existentes */
      #pc-content { padding-bottom: 76px !important; }
      a[href*="wa.me"][style*="fixed"] { bottom: 84px !important; }
      #pc-bulk-share-bar { bottom: 76px !important; }
    }
    .pc-prod-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(200px,1fr)); gap:14px; }
    .pc-nav-item { display:flex;align-items:center;gap:10px;padding:9px 12px;border-radius:8px;cursor:pointer;
      font-size:0.83rem;font-weight:500;color:var(--pc-text-4);border:none;background:none;
      font-family:inherit;width:100%;text-align:left;transition:all 0.15s; }
    .pc-nav-item:hover { background:var(--pc-hover);color:var(--pc-text-2); }
    .pc-nav-item.activo { background:rgba(233,30,140,0.12);color:#E91E8C; }
    .pc-kpi { background:var(--pc-card);border:1px solid var(--pc-border);border-radius:12px;padding:20px;min-width:0; }
    .pc-kpi-val { font-size:1.6rem;font-weight:800;color:var(--pc-text);margin:4px 0 2px;letter-spacing:-0.02em; }
    .pc-kpi-lbl { font-size:0.7rem;font-weight:600;text-transform:uppercase;letter-spacing:0.1em;color:var(--pc-muted); }
    .pc-kpi-sub { font-size:0.75rem;color:var(--pc-muted); }
    .pc-card { background:var(--pc-card);border:1px solid var(--pc-border);border-radius:12px;padding:20px; }
    .pc-prod-card { background:var(--pc-card);border:1px solid var(--pc-border);border-radius:10px;overflow:hidden;cursor:pointer;transition:border-color 0.15s; }
    .pc-prod-card:hover { border-color:#E91E8C; }
    .pc-badge { display:inline-block;padding:3px 8px;border-radius:100px;font-size:0.65rem;font-weight:700; }
    .pc-btn { padding:10px 20px;border:none;border-radius:8px;font-family:inherit;font-size:0.83rem;font-weight:600;cursor:pointer;transition:all 0.15s; }
    .pc-btn-primary { background:#E91E8C;color:white; }
    .pc-btn-primary:hover { background:#d01a7e; }
    .pc-btn-secondary { background:var(--pc-border);color:var(--pc-text-3);border:1px solid var(--pc-border-2); }
    .pc-btn-secondary:hover { border-color:#E91E8C;color:#E91E8C; }
    .pc-input { width:100%;padding:10px 14px;background:var(--pc-bg);border:1.5px solid var(--pc-border);border-radius:8px;
      color:var(--pc-text);font-family:inherit;font-size:0.85rem;outline:none;box-sizing:border-box;transition:border-color 0.15s; }
    .pc-input:focus { border-color:#E91E8C; }
    .pc-status-chip { display:inline-block;padding:3px 10px;border-radius:100px;font-size:0.68rem;font-weight:700;text-transform:uppercase;letter-spacing:0.05em; }
  </style>`

  // Registrar globales
  window.pcIrA = pcIrA
  window.pcCerrarSesion = pcCerrarSesion
  window.pcToggleSidebar = pcToggleSidebar
  window.pcQuitarDelCarrito = pcQuitarDelCarrito
  window.pcFiltrarCat = (c) => { pc.filtroCat = c; pc.filtroNuevos = false; pc.soloBuenFin = false; renderCatalogo() }
  window.pcFiltrarNuevos = () => { pc.filtroNuevos = !pc.filtroNuevos; pc.filtroCat = ''; pc.soloBuenFin = false; renderCatalogo() }
  window.pcVerBuenFin = () => { pc.soloBuenFin = true; pc.filtroNuevos = false; pc.filtroCat = ''; pcIrA('catalogo') }
  window.pcToggleFiltroTalla = (t) => {
    const i = pc.filtroTallas.indexOf(t)
    if (i === -1) pc.filtroTallas.push(t); else pc.filtroTallas.splice(i, 1)
    renderCatalogo()
  }
  window.pcToggleFiltroColor = (c) => {
    const i = pc.filtroColores.indexOf(c)
    if (i === -1) pc.filtroColores.push(c); else pc.filtroColores.splice(i, 1)
    renderCatalogo()
  }
  window.pcLimpiarFiltrosTC = () => { pc.filtroTallas = []; pc.filtroColores = []; renderCatalogo() }
  window.pcToggleFiltrosPanel = () => { pc.filtrosExpandido = !pc.filtrosExpandido; renderCatalogo() }
  window.pcBuscar = (q) => {
    pc.busqueda = q
    const inputAntes = document.getElementById('pc-search-input')
    const cursor = inputAntes ? inputAntes.selectionStart : null
    renderCatalogo()
    const inputDespues = document.getElementById('pc-search-input')
    if (inputDespues) {
      inputDespues.focus()
      if (cursor != null) inputDespues.setSelectionRange(cursor, cursor)
    }
  }
  window.pcVaciarCarrito = () => { pc.carrito = []; pcGuardarCarrito(true); renderCarrito() }
  window.pcActualizarBadgeCarritoTopbar = pcActualizarBadgeCarritoTopbar
  window.pcBottomSearch = pcBottomSearch

  // Reemplazar spinner de inmediato
  const _initContent = document.getElementById('pc-content')
  if (_initContent) {
    try { renderInicio(_initContent) } catch(e) {
      console.error('[pc] renderInicio init error', e)
      _initContent.innerHTML = `<div style="padding:40px;text-align:center;color:#ef4444">Error al inicializar: ${e.message}</div>`
    }
  }

  if (typeof pcActualizarBadgeCarritoTopbar === 'function') {
    pcActualizarBadgeCarritoTopbar()
  }
}

function pcNavItem(tab, icon, label) {
  const badge = tab === 'novedades' ? '<span id="pc-nov-badge" style="display:none;margin-left:8px;background:#E91E8C;color:#fff;font-size:0.62rem;font-weight:800;padding:2px 7px;border-radius:100px;vertical-align:middle">0</span>' : ''
  return `<button class="pc-nav-item${pc.tab === tab ? ' activo' : ''}" onclick="pcIrA('${tab}')">${icon} ${label}${badge}</button>`
}

function pcIrA(tab, _fromBack) {
  if (!_fromBack && pc.tab && pc.tab !== tab && window._zmPushBack) {
    const prevTab = pc.tab
    window._zmPushBack(() => pcIrA(prevTab, true))
  }
  pc.tab = tab
  try { localStorage.setItem('pc_active_tab_admin', tab) } catch {}
  try { if (typeof gtag === 'function') gtag('event', 'page_view', { page_title: 'Portal mayorista', page_path: '/portal-mayoreo/' + tab }) } catch {}
  // Actualizar nav items
  document.querySelectorAll('.pc-nav-item').forEach(el => {
    const t = el.getAttribute('onclick')?.match(/'(\w+)'/)?.[1]
    el.classList.toggle('activo', t === tab)
  })
  // "Más" (móvil) se ilumina cuando estás en una sección que vive dentro de ese menú
  document.getElementById('pc-bn-mas')?.classList.toggle('activo', ['vender', 'registro', 'catalogos', 'apartados', 'pedidos', 'sugerencias', 'cuenta'].includes(tab))
  const content = document.getElementById('pc-content')
  if (!content) return
  // El polling en vivo del carrito solo debe correr mientras esa pestaña está
  // abierta (evita llamadas de más en el resto del portal).
  if (tab === 'carrito') pcIniciarPollCarrito(); else pcDetenerPollCarrito()
  try {
    switch (tab) {
      case 'inicio':   renderInicio(content); break
      case 'novedades': renderNovedades(content); break
      case 'catalogo': renderCatalogo(content); break
      case 'catalogos': renderCatalogosDescarga(content); break
      case 'vender':   renderVender(content); break
      case 'registro': renderRegistro(content); break
      case 'carrito':  renderCarrito(content); break
      case 'apartados': renderApartados(content); break
      case 'pedidos':  renderMisPedidos(content); break
      case 'sugerencias': renderSugerencias(content); break
      case 'cuenta':   renderMiCuenta(content); break
    }
  } catch(e) {
    console.error('[portal] renderTab error', tab, e)
    content.innerHTML = `<div style="padding:40px;color:#ef4444;text-align:center">Error al cargar sección. <button onclick="pcIrA('${tab}')" style="color:#E91E8C;background:none;border:none;cursor:pointer;text-decoration:underline">Reintentar</button></div>`
  }
  // Cerrar sidebar en móvil
  document.getElementById('pc-sidebar')?.classList.remove('open')
  const overlay = document.getElementById('pc-sidebar-overlay')
  if (overlay) overlay.style.display = 'none'
}

function pcToggleSidebar(_fromBack) {
  const sidebar = document.getElementById('pc-sidebar')
  const overlay = document.getElementById('pc-sidebar-overlay')
  const isOpen = sidebar?.classList.toggle('open')
  if (overlay) {
    overlay.style.display = isOpen ? 'block' : 'none'
  }
  if (isOpen && !_fromBack && window._zmPushBack) {
    window._zmPushBack(() => pcToggleSidebar(true))
  }
}

// Botón "Buscar" del bottom-nav: va a Productos (si no estabas ahí), sube
// hasta arriba y enfoca el buscador -- mismo patrón que zmBottomSearch() en la tienda.
function pcBottomSearch() {
  if (pc.tab !== 'catalogo') pcIrA('catalogo')
  const main = document.getElementById('pc-main')
  if (main) main.scrollTo({ top: 0, behavior: 'smooth' })
  setTimeout(() => {
    const input = document.getElementById('pc-search-input')
    if (input) input.focus()
  }, 300)
}

// ── Carga inicial de datos ───────────────────────────────────
async function cargarDatosPC() {
  // Auto-reparar sesiones viejas guardadas antes de vincular usuario↔cliente:
  // si no tenemos cliente_id pero sí el id del usuario, refrescarlo desde el backend.
  if (!pc.sesion?.cliente_id && pc.sesion?.id) {
    try {
      const res = await fetch(`${PC_API}/auth/perfil/${pc.sesion.id}`)
      if (res.ok) {
        const perfil = await res.json()
        if (perfil.cliente_id) {
          pc.sesion.cliente_id = perfil.cliente_id
          try { localStorage.setItem('pc_sesion', JSON.stringify(pc.sesion)) } catch {}
        }
      }
    } catch (e) {}
  }
  const cid = pc.sesion?.cliente_id
  // Cada fetch se resuelve de forma independiente: si una falla, no debe
  // tumbar a las demás (antes un error en cualquiera dejaba todo sin cargar,
  // incluida la sección de referidos, con el spinner pegado para siempre).
  const _safeFetch = async (url) => {
    try {
      const res = await fetch(url)
      if (!res.ok) return null
      return await res.json()
    } catch (e) {
      console.error('[portal] fetch error', url, e)
      return null
    }
  }
  // Variante para los endpoints ligados al cliente (/auth/pedidos/{cid},
  // /clientes/{cid}), protegidos con cliente_autorizado(): si el token no
  // coincide o venció responden 403 (no 401), que el interceptor global de
  // main.js NO detecta como sesión vencida (solo reacciona a 401) -- ese 403
  // quedaba ignorado en silencio por _safeFetch, y como GUARDAR el carrito no
  // exige el mismo token estricto, el efecto era: cada dispositivo seguía
  // guardando lo suyo, pero ninguno lograba "leer" de vuelta lo que guardó el
  // otro -- el bug real de "lo que agrego en la PC no aparece en el celular".
  const _safeFetchCliente = async (url) => {
    try {
      const res = await fetch(url, { headers: pcAuthHeaders() })
      if (res.status === 401 || res.status === 403) { pcForzarRelogin(); return null }
      if (!res.ok) return null
      return await res.json()
    } catch (e) {
      console.error('[portal] fetch error', url, e)
      return null
    }
  }

  const [prod, vari, inv, ped, cli, masVend, bfEstado] = await Promise.all([
    _safeFetch(`${PC_API}/productos/`),
    // Sin SKU ni fecha de alta de las variantes y con el inventario ligero (solo variante_id + cantidad, que es lo único que el portal lee):
    // la carga inicial baja de ~1.3 MB a ~0.7 MB comprimidos. Un servidor viejo ignora `portal=1` y responde la lista completa; /inventario/slim existe desde hace tiempo.
    _safeFetch(`${PC_API}/variantes/?portal=1`),
    _safeFetch(`${PC_API}/inventario/slim`),
    cid ? _safeFetchCliente(`${PC_API}/auth/pedidos/${cid}`) : Promise.resolve(null),
    cid ? _safeFetchCliente(`${PC_API}/clientes/${cid}`) : Promise.resolve(null),
    _safeFetch(`${PC_API}/productos/mas-vendidos`),
    _safeFetch(`${PC_API}/buen-fin/estado`),
  ])
  if (bfEstado) pc.buenFin = { activa: !!bfEstado.activa, ids: new Set((bfEstado.ids || []).map(String)), inicio: bfEstado.inicio || '', fin: bfEstado.fin || '' }

  if (cli) pc.clienteData = Array.isArray(cli) ? cli[0] : cli
  // Prefijos del nombre del modelo que este cliente en particular no debe
  // ver (ej. "PV") -- se configura por cliente en su ficha del panel admin,
  // campo "Modelos ocultos". No es un filtro global, solo aplica a quien lo
  // tenga configurado.
  const _prefijosOcultos = (pc.clienteData?.prefijos_ocultos || '')
    .split(',').map(s => s.trim().toUpperCase()).filter(Boolean)
  const _tienePrefijoOculto = (p) => _prefijosOcultos.some(pre => (p.nombre || '').toUpperCase().startsWith(pre))

  if (Array.isArray(prod)) {
    // El orden del catálogo se queda tal cual viene del panel (orden_home) --
    // no tocar. La rotación de exposición para modelos menos vistos vive
    // aparte, en la sugerencia de Inicio (ver pc.modelosSugeridos).
    // Modelos de uso interno (lotes "OFERTA250", "OFERTA200", etc.) no se
    // ofrecen a clientes mayoristas, aunque existan en el ERP para otros canales.
    pc.productos = prod.filter(p => p.activo !== false
      && !/^oferta/i.test(p.nombre || '') && !/^oferta/i.test(p.sku_interno || '')
      && !_tienePrefijoOculto(p))
  }
  if (Array.isArray(vari)) pc.variantes = vari
  if (Array.isArray(inv)) pc.inventario = inv
  if (Array.isArray(masVend)) pc.masVendidos = masVend.filter(p =>
    !/^oferta/i.test(p.nombre || '') && !/^oferta/i.test(p.sku_interno || '')
    && !_tienePrefijoOculto(p))
  // Sugerencias de Inicio: mezcla de más vendidos + modelos al azar, para que
  // productos menos vistos también tengan oportunidad de aparecer -- sin
  // tocar el orden real del catálogo (eso se queda como está en el panel).
  {
    const destacadosIds = new Set(pc.masVendidos.slice(0, 4).map(p => p.id))
    const resto = pc.productos.filter(p => !destacadosIds.has(p.id) && pcStockModelo(p) > 0)
    for (let i = resto.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1))
      ;[resto[i], resto[j]] = [resto[j], resto[i]]
    }
    pc.modelosSugeridos = [
      ...pc.masVendidos.slice(0, 4).map(p => ({ ...p, _tag: `${p.pares_vendidos} vendidos` })),
      ...resto.slice(0, 4).map(p => ({ ...p, _tag: null })),
    ]
  }
  if (Array.isArray(ped)) {
    // El borrador que respalda el carrito activo no debe verse como "pedido" --
    // se usa aparte para restaurar el carrito, nunca en Mis pedidos / Inicio.
    try { await pcRestaurarCarritoDeServidor(ped) } catch {}
    // Ocultar de "Mis pedidos" el borrador que respalda el carrito activo --
    // MIENTRAS siga con esa marca sigue siendo "el carrito", así esté en
    // borrador o en apartado (que es una cotización previa al cierre, no un
    // pedido real todavía). Al cerrar un apartado (cerrar-apartado en el
    // backend) esa marca se quita, así que ahí sí se vuelve a ver como
    // pedido real -- por eso este filtro ya no depende del status.
    pc.pedidos = ped.filter(p => p.notas !== PC_BORRADOR_MARCA)
  }

  pc.datosCargados = true
  // El menu se dibuja antes de cargar los datos: si el Buen Fin esta activo, se agrega su boton ahora
  try {
    const nav = document.getElementById('pc-nav')
    if (pc.buenFin.activa && nav && !document.getElementById('pc-nav-bf')) {
      const b = document.createElement('button')
      b.id = 'pc-nav-bf'; b.className = 'pc-nav-item'; b.style.cssText = 'color:#E91E8C;font-weight:700'; b.textContent = '🏷️ Buen Fin'
      b.onclick = () => window.pcVerBuenFin()
      nav.insertBefore(b, nav.querySelector('a.pc-nav-item'))
    }
  } catch {}
  try { pcActualizarBadgeNov() } catch {}
  // Re-renderizar la pestaña activa con datos
  pcIrA(pc.tab)
  try {
    const activeProdId = localStorage.getItem('pc_active_product_id_admin')
    if (activeProdId) {
      pcAbrirProducto(activeProdId)
    }
  } catch {}
}

// ── INICIO ───────────────────────────────────────────────────
function renderInicio(el) {
  el = el || document.getElementById('pc-content')
  if (!el) return
  const pedidos = pc.pedidos || []
  // Solo pedidos realmente comprados (antes sumaba también cancelados y pendientes de pago)
  const pedidosComprados = pedidos.filter(p => ESTADOS_VENTA_PC.includes(p.status))
  const totalGastado = pedidosComprados.reduce((s, p) => s + parseFloat(p.total || 0), 0)
  const pedidosActivos = pedidos.filter(p => ['pendiente_pago', 'confirmado', 'pagado', 'preparando', 'enviado', 'apartado'].includes(p.status)).length
  const credito = parseFloat(pc.clienteData?.credito_disponible || 0)
  const ultimosPedidos = [...pedidos].sort((a,b) => new Date(b.created_at) - new Date(a.created_at)).slice(0,3)

  // Historial: gasto de los últimos 6 meses (pedidos no cancelados) y top 5 modelos.
  const pedidosValidos = pedidosComprados
  const mesesLbl = []
  const mesesTotales = []
  const hoy = new Date()
  for (let i = 5; i >= 0; i--) {
    const d = new Date(hoy.getFullYear(), hoy.getMonth() - i, 1)
    mesesLbl.push(d.toLocaleDateString('es-MX', { month: 'short' }))
    const suma = pedidosValidos
      .filter(p => { const pd = new Date(p.created_at); return pd.getFullYear() === d.getFullYear() && pd.getMonth() === d.getMonth() })
      .reduce((s, p) => s + parseFloat(p.total || 0), 0)
    mesesTotales.push(suma)
  }
  const conteoModelos = {}
  pedidosValidos.forEach(p => (p.pedido_items || []).forEach(i => {
    const nombre = i.variantes?.productos?.nombre || 'Producto'
    conteoModelos[nombre] = (conteoModelos[nombre] || 0) + (i.cantidad || 0)
  }))
  const topModelos = Object.entries(conteoModelos).sort((a,b) => b[1]-a[1]).slice(0,5)
  const hayHistorial = pedidosValidos.length > 0

  el.innerHTML = `
    <div style="margin-bottom:28px">
      <h1 style="font-size:1.5rem;font-weight:800;color:var(--pc-text);margin:0 0 4px;letter-spacing:-0.01em">
        Hola, ${esc(pc.sesion?.nombre?.split(' ')[0] || 'bienvenida')} 👋
      </h1>
      <p style="font-size:0.85rem;color:var(--pc-muted);margin:0">Resumen de tu cuenta mayoreo</p>
    </div>

    ${pcNovStripHTML()}

    <!-- KPIs -->
    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:14px;margin-bottom:28px">
      <div class="pc-kpi">
        <p class="pc-kpi-lbl">Total comprado</p>
        <p class="pc-kpi-val">${money(totalGastado)}</p>
        <p class="pc-kpi-sub">${pedidosComprados.length} pedido${pedidosComprados.length !== 1 ? 's' : ''}</p>
      </div>
      <div class="pc-kpi">
        <p class="pc-kpi-lbl">En proceso</p>
        <p class="pc-kpi-val">${pedidosActivos}</p>
        <p class="pc-kpi-sub">pedido${pedidosActivos !== 1 ? 's' : ''} activo${pedidosActivos !== 1 ? 's' : ''}</p>
      </div>
      <div class="pc-kpi" style="${credito > 0 ? 'border-color:rgba(233,30,140,0.3)' : ''}">
        <p class="pc-kpi-lbl">Crédito disponible</p>
        <p class="pc-kpi-val" style="${credito > 0 ? 'color:#E91E8C' : ''}">${money(credito)}</p>
        <p class="pc-kpi-sub">${credito > 0 ? 'se aplica en tu próximo pedido' : 'sin crédito pendiente'}</p>
      </div>
      <div class="pc-kpi" style="cursor:pointer" onclick="pcIrA('catalogo')">
        <p class="pc-kpi-lbl">Catálogo</p>
        <p class="pc-kpi-val">${pc.productos.length}</p>
        <p class="pc-kpi-sub" style="color:#E91E8C">Ver productos →</p>
      </div>
    </div>

    <!-- Accesos rápidos -->
    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin-bottom:28px">
      ${[
        { icon:'👟', label:'Ver catálogo', tab:'catalogo' },
        { icon:'💰', label:'Vender', tab:'vender' },
        { icon:'📒', label:'Mi registro', tab:'registro' },
        { icon:'📥', label:'Catálogos', tab:'catalogos' },
        { icon:'🛒', label:'Carrito', tab:'carrito' },
        { icon:'📦', label:'Mis pedidos',  tab:'pedidos' },
        { icon:'💡', label:'Sugerencias',  tab:'sugerencias' },
      ].map(a => `
        <button onclick="pcIrA('${a.tab}')" class="pc-btn pc-btn-secondary" style="padding:14px;display:flex;flex-direction:column;align-items:center;gap:6px;border-radius:10px;font-size:0.82rem">
          <span style="font-size:1.5rem">${a.icon}</span>${a.label}
        </button>`).join('')}
    </div>

    <!-- Instrucciones: cómo funciona el portal -->
    <details class="pc-card" style="margin-bottom:28px;padding:16px 20px">
      <summary style="cursor:pointer;font-weight:700;color:var(--pc-text);font-size:0.92rem;list-style:none;display:flex;align-items:center;gap:8px">
        <span>❓</span> Cómo funciona el portal
      </summary>
      <div style="margin-top:16px;font-size:0.83rem;color:var(--pc-text-3);line-height:1.6">

        <p style="font-weight:700;color:var(--pc-text);margin:0 0 6px">🛍️ Agregar pares al carrito</p>
        <p style="margin:0 0 16px">Entra a un producto y toca la talla que quieras — se va guardando en un contador. Puedes tocar varias tallas y colores del mismo modelo antes de confirmar; al darle "Agregar al pedido" te quedas en el mismo producto (no se cierra) para que sigas agregando tallas si quieres. Puedes seguir agregando pares al carrito en cualquier momento, incluso después de mandar apartar algunos.</p>

        <p style="font-weight:700;color:var(--pc-text);margin:0 0 6px">🔒 Apartados</p>
        <p style="margin:0 0 16px">En tu carrito, toca "Apartar pares específicos" para seleccionar exactamente cuáles pares quieres que te reservemos. Al enviarlos, quedan como "esperando aprobación" — nosotros revisamos y aprobamos el apartado; hasta ese momento se reserva el stock de verdad. Una vez aprobado, esos pares dejan de contarse como carrito normal y aparecen resumidos aparte; puedes seguir agregando pares nuevos al carrito y volver a apartar cuantas veces quieras.</p>

        <p style="font-weight:700;color:var(--pc-text);margin:0 0 6px">📦 Ver y cerrar tus apartados</p>
        <p style="margin:0 0 16px">Cuando tienes pares apartados, aparece un acceso a "Apartados" (en el menú, o el banner en tu carrito) donde ves el desglose completo. Desde ahí puedes pedir que se quite un par específico (queda pendiente hasta que lo autoricemos) o darle "Cerrar pedido" cuando ya quieras pagar todo lo apartado — eliges <strong>Transferencia</strong> (te mostramos los datos bancarios) o <strong>Tarjeta</strong> (te generamos un link de pago). Ojo: una vez que cierras con una forma de pago, no se puede cambiar sola desde el portal — si necesitas cambiarla, escríbenos por WhatsApp.</p>

        <p style="font-weight:700;color:var(--pc-text);margin:0 0 6px">⚡ Cerrar pedido directo</p>
        <p style="margin:0 0 16px">Si no quieres apartar por partes, en tu carrito también está el botón "Cerrar pedido" para pagar de una vez todo lo que llevas, sin pasar por la aprobación de apartado.</p>

        <p style="font-weight:700;color:var(--pc-text);margin:0 0 6px">📸 Compartir o descargar fotos</p>
        <p style="margin:0 0 16px">Dentro de la ficha de un producto, toca cualquier foto para verla en grande. Ahí puedes compartir esa foto sola, o activar "seleccionar varias" para elegir varias fotos del mismo modelo y compartirlas o descargarlas juntas de una vez. También puedes compartir las fotos de portada de varios productos sin entrar a cada uno: en el catálogo, selecciona los modelos/colores que quieras y compártelos juntos por WhatsApp. No hay un límite fijo de cuántas fotos puedes seleccionar — el límite real depende de la app a la que las compartas (por ejemplo, WhatsApp).</p>

        <p style="font-weight:700;color:var(--pc-text);margin:0 0 6px">📥 Catálogos para descargar</p>
        <p style="margin:0 0 16px">En "Catálogos" puedes bajar un PDF con las fotos de todos los modelos activos de cada categoría (tacones, sandalias, botas, etc.) — listo para mandarlo directo a tus clientas por WhatsApp, sin tener que armar nada tú misma.</p>

        <p style="font-weight:700;color:var(--pc-text);margin:0 0 6px">💡 Sugerencias</p>
        <p style="margin:0 0 16px">Esta sección no es de productos — es para escribirnos directo si quieres pedir una función nueva, avisar de un error, o darnos cualquier recomendación sobre el portal.</p>

        <p style="font-weight:700;color:var(--pc-text);margin:0">👤 Mi cuenta</p>
        <p style="margin:0">Ahí actualizas tu dirección de envío (necesaria para poder cerrar cualquier pedido), tus datos de contacto y tu crédito disponible si tienes.</p>

      </div>
    </details>

    <!-- Sugerencias: más vendidos del mes + modelos al azar (rotan cada sesión) -->
    ${pc.modelosSugeridos.length ? `
    <div style="margin-bottom:28px">
      <p style="font-size:0.8rem;font-weight:700;color:var(--pc-text);margin:0 0 10px">🔥 Sugerencias para ti</p>
      <div style="display:flex;gap:12px;overflow-x:auto;padding-bottom:6px;scrollbar-width:thin">
        ${pc.modelosSugeridos.map(p => `
          <div onclick="pcAbrirProducto('${p.id}')" style="flex:0 0 130px;min-width:0;cursor:pointer">
            <div style="position:relative;aspect-ratio:1/1;border-radius:10px;overflow:hidden;background:var(--pc-card);margin-bottom:6px">
              <img src="${esc(zmImg(p.imagen_principal||'', 300))}" alt="${esc(p.nombre)}" loading="lazy" style="width:100%;height:100%;object-fit:cover">
              ${p._tag ? `<span style="position:absolute;top:6px;left:6px;background:rgba(233,30,140,0.92);color:white;font-size:0.6rem;font-weight:700;padding:2px 7px;border-radius:100px">${esc(p._tag)}</span>` : ''}
            </div>
            <p style="font-size:0.75rem;color:var(--pc-text-2);margin:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(p.nombre)}</p>
          </div>`).join('')}
      </div>
    </div>` : ''}

    <!-- Historial de compras -->
    ${hayHistorial ? `
    <div class="pc-card" style="margin-bottom:20px">
      <p style="font-weight:700;color:var(--pc-text);margin:0 0 16px">Tu historial de compras</p>
      <div style="display:grid;grid-template-columns:minmax(0,1.4fr) minmax(0,1fr);gap:20px;align-items:start">
        <div>
          <p style="font-size:0.7rem;font-weight:700;text-transform:uppercase;letter-spacing:0.08em;color:var(--pc-muted);margin:0 0 10px">Gasto por mes</p>
          <div style="position:relative;height:160px"><canvas id="pc-chart-gasto"></canvas></div>
        </div>
        <div>
          <p style="font-size:0.7rem;font-weight:700;text-transform:uppercase;letter-spacing:0.08em;color:var(--pc-muted);margin:0 0 10px">Modelos más comprados</p>
          ${topModelos.length ? topModelos.map(([nombre, cant], i) => `
            <div style="display:flex;justify-content:space-between;align-items:center;padding:6px 0;${i<topModelos.length-1?'border-bottom:1px solid var(--pc-border)':''}">
              <span style="font-size:0.8rem;color:var(--pc-text-2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;padding-right:8px">${esc(nombre)}</span>
              <span style="font-size:0.8rem;font-weight:700;color:#E91E8C;flex-shrink:0">${cant} par${cant!==1?'es':''}</span>
            </div>`).join('') : `<p style="font-size:0.8rem;color:var(--pc-muted)">Sin datos aún</p>`}
        </div>
      </div>
    </div>` : ''}

    <!-- Últimos pedidos -->
    ${ultimosPedidos.length ? `
    <div class="pc-card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px">
        <p style="font-weight:700;color:var(--pc-text);margin:0">Últimos pedidos</p>
        <button onclick="pcIrA('pedidos')" style="background:none;border:none;color:#E91E8C;font-size:0.78rem;cursor:pointer;font-family:inherit">Ver todos →</button>
      </div>
      ${ultimosPedidos.map(p => pcPedidoFila(p)).join('')}
    </div>` : `
    <div class="pc-card" style="text-align:center;padding:40px">
      <p style="font-size:2rem;margin:0 0 12px">🛍️</p>
      <p style="color:var(--pc-text-3);font-weight:600;margin:0 0 8px">Aún no tienes pedidos</p>
      <p style="color:var(--pc-muted);font-size:0.83rem;margin:0 0 20px">Explora el catálogo y haz tu primer pedido mayoreo</p>
      <button onclick="pcIrA('catalogo')" class="pc-btn pc-btn-primary">Ver catálogo</button>
    </div>`}
  `

  if (hayHistorial) _pcRenderChartGasto(mesesLbl, mesesTotales)
}

function _pcRenderChartGasto(labels, totales) {
  const canvas = document.getElementById('pc-chart-gasto')
  if (!canvas || !window.Chart) return
  if (canvas._chartInstance) { try { canvas._chartInstance.destroy() } catch {} }
  canvas._chartInstance = new Chart(canvas, {
    type: 'bar',
    data: {
      labels,
      datasets: [{
        data: totales,
        backgroundColor: 'rgba(233,30,140,0.55)',
        borderRadius: 4,
        maxBarThickness: 28,
      }],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: { legend: { display: false }, tooltip: { callbacks: { label: (ctx) => money(ctx.parsed.y) } } },
      scales: {
        x: { grid: { display: false }, ticks: { color: 'var(--pc-muted)', font: { size: 11 } } },
        y: { grid: { color: 'var(--pc-border)' }, ticks: { color: 'var(--pc-muted)', font: { size: 10 }, callback: (v) => money(v) } },
      },
    },
  })
}

function pcPedidoFila(p) {
  const statusColors = {
    pendiente_pago:'#f59e0b', pagado:'#10b981', confirmado:'#10b981', apartado:'#f59e0b', preparando:'#3b82f6',
    enviado:'#8b5cf6', entregado:'#10b981', cancelado:'#ef4444'
  }
  const color = statusColors[p.status] || '#6b7280'
  return `
    <div style="display:flex;align-items:center;justify-content:space-between;padding:12px 0;border-bottom:1px solid var(--pc-border);gap:12px" onclick="pcIrA('pedidos')" style="cursor:pointer">
      <div style="min-width:0">
        <p style="font-size:0.78rem;font-family:monospace;color:var(--pc-text-4);margin:0 0 2px">#${(p.id||'').substring(0,8).toUpperCase()}</p>
        <p style="font-size:0.83rem;color:var(--pc-text-3);margin:0">${new Date(p.created_at).toLocaleDateString('es-MX')}</p>
      </div>
      <span class="pc-status-chip" style="background:${color}20;color:${color};white-space:nowrap">${p.status}</span>
      <p style="font-weight:700;color:var(--pc-text);margin:0;white-space:nowrap">${money(p.total)}</p>
    </div>`
}

// ── CATÁLOGO ─────────────────────────────────────────────────
function renderCatalogo(el) {
  el = el || document.getElementById('pc-content')
  if (!el) return
  const cats = [...new Set(pc.productos.map(p => p.categoria).filter(Boolean))]

  // Tallas y colores disponibles (derivados de las variantes activas)
  const varsActivas = pc.variantes.filter(v => v.activa !== false)
  const tallasDisponibles = TALLAS_ORDEN.filter(t => varsActivas.some(v => v.talla === t))
  const coloresMapa = {}
  varsActivas.forEach(v => {
    if (!v.color) return
    if (!coloresMapa[v.color]) coloresMapa[v.color] = v.color_hex || null
  })
  const coloresDisponibles = Object.entries(coloresMapa).sort((a, b) => a[0].localeCompare(b[0]))

  // Solo modelos con pares disponibles: los agotados no se ofrecen en el catálogo
  let prods = pc.productos.filter(p => pcStockModelo(p) > 0)
  if (pc.soloBuenFin && pc.buenFin.activa) prods = prods.filter(p => pcEsBF(p.id))
  if (pc.filtroNuevos) prods = prods.filter(esNuevo)
  if (pc.filtroCat) prods = prods.filter(p => p.categoria === pc.filtroCat)
  if (pc.busqueda) {
    const q = pc.busqueda.toLowerCase()
    prods = prods.filter(p => p.nombre?.toLowerCase().includes(q) || p.sku_interno?.toLowerCase().includes(q))
  }
  if (pc.filtroTallas.length) {
    prods = prods.filter(p => varsActivas.some(v => v.producto_id === p.id && pc.filtroTallas.includes(v.talla)))
  }
  if (pc.filtroColores.length) {
    prods = prods.filter(p => varsActivas.some(v => v.producto_id === p.id && pc.filtroColores.includes(v.color)))
  }

  const hayFiltrosActivos = pc.filtroTallas.length > 0 || pc.filtroColores.length > 0

  el.innerHTML = `
    <div style="margin-bottom:20px;display:flex;align-items:center;justify-content:space-between;gap:12px;width:100%">
      <h1 style="font-size:1.4rem;font-weight:800;color:var(--pc-text);margin:0">${pc.soloBuenFin && pc.buenFin.activa ? '🏷️ Buen Fin' : 'Productos'}</h1>
      <button onclick="pcToggleModoCompartir()" class="pc-btn" style="padding:6px 12px;font-size:0.75rem;background:${window._pcModoCompartir ? '#25D366' : 'var(--pc-card)'};color:${window._pcModoCompartir ? 'white' : 'var(--pc-text-2)'};border:1.5px solid ${window._pcModoCompartir ? '#25D366' : 'var(--pc-border-2)'};font-weight:700;display:flex;align-items:center;gap:6px;cursor:pointer;border-radius:100px">📲 ${window._pcModoCompartir ? 'Listo' : 'Compartir fotos (sin precios)'}</button>
    </div>

    <!-- Categorías -->
    <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px;align-items:center;width:100%">
      ${pc.buenFin.activa ? `<button onclick="pcVerBuenFin()" class="pc-btn ${pc.soloBuenFin ? 'pc-btn-primary' : 'pc-btn-secondary'}" style="padding:8px 14px;font-size:0.78rem;${pc.soloBuenFin ? '' : 'color:#E91E8C;border-color:#E91E8C'}">🏷️ Buen Fin</button>` : ''}
      <button onclick="pcFiltrarNuevos()" class="pc-btn ${pc.filtroNuevos ? 'pc-btn-primary' : 'pc-btn-secondary'}" style="padding:8px 14px;font-size:0.78rem;${pc.filtroNuevos ? '' : 'color:var(--pc-green);border-color:var(--pc-green)'}">✨ Nuevos</button>
      <button onclick="pcFiltrarCat('')" class="pc-btn ${!pc.filtroCat && !pc.filtroNuevos && !pc.soloBuenFin ? 'pc-btn-primary' : 'pc-btn-secondary'}" style="padding:8px 14px;font-size:0.78rem">Todos</button>
      ${cats.map(c => `<button onclick="pcFiltrarCat('${esc(c)}')" class="pc-btn ${pc.filtroCat === c && !pc.filtroNuevos ? 'pc-btn-primary' : 'pc-btn-secondary'}" style="padding:8px 14px;font-size:0.78rem;text-transform:capitalize">${c}</button>`).join('')}
    </div>

    ${pc.soloBuenFin && pc.buenFin.activa ? `<div style="margin-bottom:12px;padding:10px 14px;border-radius:10px;background:rgba(233,30,140,0.1);border:1px solid rgba(233,30,140,0.35);font-size:0.82rem;color:var(--pc-text)">🏷️ <b>Buen Fin:</b> estos modelos se cobran a <b>precio de corrida en todos los pares</b>, aunque lleves tallas y colores variados.</div>` : ''}
    <!-- Buscador -->
    <div style="margin-bottom:14px">
      <input id="pc-search-input" class="pc-input" style="width:100%" placeholder="🔍 Buscar modelo o SKU..."
        value="${esc(pc.busqueda)}" oninput="pcBuscar(this.value)">
    </div>

    <!-- Filtros: talla y color (colapsable) -->
    ${(tallasDisponibles.length || coloresDisponibles.length) ? `
    <div class="pc-card" style="margin-bottom:20px;padding:0;overflow:hidden">
      <button onclick="pcToggleFiltrosPanel()" style="width:100%;background:none;border:none;padding:14px 20px;display:flex;justify-content:space-between;align-items:center;cursor:pointer;font-family:inherit">
        <span style="display:flex;align-items:center;gap:8px">
          <span style="font-size:0.85rem;font-weight:700;color:var(--pc-text)">🎛️ Filtrar por talla o color</span>
          ${hayFiltrosActivos ? `<span style="background:#E91E8C;color:white;font-size:0.68rem;font-weight:700;border-radius:100px;padding:2px 8px">${pc.filtroTallas.length + pc.filtroColores.length}</span>` : ''}
        </span>
        <span style="color:var(--pc-muted);font-size:0.75rem;display:flex;align-items:center;gap:10px">
          ${hayFiltrosActivos ? `<span onclick="event.stopPropagation();pcLimpiarFiltrosTC()" style="color:#E91E8C;font-weight:600;cursor:pointer">Limpiar</span>` : ''}
          <span style="transition:transform 0.2s;display:inline-block;transform:rotate(${pc.filtrosExpandido ? '180deg' : '0deg'})">▾</span>
        </span>
      </button>

      ${pc.filtrosExpandido ? `
      <div style="padding:4px 20px 18px;border-top:1px solid var(--pc-border)">
        ${tallasDisponibles.length ? `
        <div style="margin-top:14px;margin-bottom:${coloresDisponibles.length ? '14px' : '0'}">
          <p style="font-size:0.68rem;color:var(--pc-muted);margin:0 0 8px">Talla</p>
          <div style="display:flex;flex-wrap:wrap;gap:6px">
            ${tallasDisponibles.map(t => {
              const sel = pc.filtroTallas.includes(t)
              return `<button onclick="pcToggleFiltroTalla('${esc(t)}')"
                style="min-width:40px;padding:6px 10px;border-radius:8px;border:1.5px solid ${sel ? '#E91E8C' : 'var(--pc-border-2)'};background:${sel ? 'rgba(233,30,140,0.15)' : 'var(--pc-bg)'};color:${sel ? '#E91E8C' : 'var(--pc-text-3)'};font-family:inherit;font-size:0.78rem;font-weight:700;cursor:pointer;transition:all 0.15s">${esc(t)}</button>`
            }).join('')}
          </div>
        </div>` : ''}

        ${coloresDisponibles.length ? `
        <div style="margin-top:${tallasDisponibles.length ? '0' : '14px'}">
          <p style="font-size:0.68rem;color:var(--pc-muted);margin:0 0 8px">Color</p>
          <div style="display:flex;flex-wrap:wrap;gap:8px;max-height:160px;overflow-y:auto">
            ${coloresDisponibles.map(([color, hex]) => {
              const sel = pc.filtroColores.includes(color)
              return `<button onclick="pcToggleFiltroColor('${esc(color)}')" title="${esc(color)}"
                style="display:flex;align-items:center;gap:6px;padding:5px 10px 5px 6px;border-radius:100px;border:1.5px solid ${sel ? '#E91E8C' : 'var(--pc-border-2)'};background:${sel ? 'rgba(233,30,140,0.1)' : 'var(--pc-bg)'};cursor:pointer;font-family:inherit;transition:all 0.15s">
                <span style="width:16px;height:16px;border-radius:50%;background:${hex || '#888'};border:1px solid rgba(255,255,255,0.2);flex-shrink:0"></span>
                <span style="font-size:0.75rem;color:${sel ? '#E91E8C' : 'var(--pc-text-3)'};font-weight:${sel ? '700' : '500'};white-space:nowrap">${esc(color)}</span>
              </button>`
            }).join('')}
          </div>
        </div>` : ''}
      </div>` : ''}
    </div>` : ''}

    <!-- Grid productos -->
    ${prods.length === 0 ? `<div style="text-align:center;padding:60px;color:var(--pc-muted)">Sin resultados para "${esc(pc.busqueda)}"</div>` : `
    <div class="pc-prod-grid">
      ${prods.map(p => pcProductoCard(p)).join('')}
    </div>`}

    ${(() => {
      if (window._pcModoCompartir) {
        if (window._pcCompartirSeleccion.length === 0) return ''
        return `
        <div id="pc-bulk-share-bar" style="position:fixed;bottom:20px;left:50%;transform:translateX(-50%);z-index:900;background:var(--pc-card);border:2px solid #25D366;border-radius:18px;padding:12px 20px;display:flex;align-items:center;gap:16px;box-shadow:0 8px 32px rgba(0,0,0,0.5);width:90%;max-width:500px">
          <div style="flex:1;line-height:1.2">
            <p style="margin:0;font-size:0.75rem;color:var(--pc-text-4);font-weight:600">Compartir fotos</p>
            <p style="margin:0;font-size:1rem;font-weight:800;color:var(--pc-text)">${window._pcCompartirSeleccion.length} seleccionados</p>
            <p style="margin:2px 0 0;font-size:0.58rem;color:#10b981;font-weight:600">⚠️ Solo fotos de portada (sin precios)</p>
          </div>
          <div style="display:flex;gap:8px">
            <button onclick="pcCompartirVariosWhatsApp()" id="pc-bulk-share-btn" class="pc-btn" style="padding:10px 14px;font-size:0.8rem;background:#25D366;color:white;border:none;border-radius:8px;font-weight:700;display:flex;align-items:center;gap:6px;cursor:pointer">💬 Compartir</button>
            <button onclick="pcCancelarSeleccionCompartir()" class="pc-btn pc-btn-secondary" style="padding:10px 14px;font-size:0.8rem;cursor:pointer">Cancelar</button>
          </div>
        </div>`
      }
      return ''
    })()}
  `
}

window.pcToggleModoCompartir = () => {
  window._pcModoCompartir = !window._pcModoCompartir
  if (!window._pcModoCompartir) {
    window._pcCompartirSeleccion = []
  }
  renderCatalogo()
}

window.pcToggleSeleccionCompartir = (prodId) => {
  const p = pc.productos.find(x => x.id === prodId)
  if (!p) return
  const vars = pc.variantes.filter(v => v.producto_id === prodId)
  const colores = [...new Set(vars.map(v => v.color).filter(Boolean))]
  
  if (colores.length > 0) {
    const algunColSel = colores.some(c => window._pcCompartirSeleccion.includes(`${prodId}::${c}`))
    if (algunColSel) {
      colores.forEach(c => {
        const idx = window._pcCompartirSeleccion.indexOf(`${prodId}::${c}`)
        if (idx > -1) window._pcCompartirSeleccion.splice(idx, 1)
      })
    } else {
      colores.forEach(c => {
        const item = `${prodId}::${c}`
        if (!window._pcCompartirSeleccion.includes(item)) {
          window._pcCompartirSeleccion.push(item)
        }
      })
    }
  } else {
    const item = `${prodId}::default`
    const idx = window._pcCompartirSeleccion.indexOf(item)
    if (idx > -1) {
      window._pcCompartirSeleccion.splice(idx, 1)
    } else {
      window._pcCompartirSeleccion.push(item)
    }
  }
  renderCatalogo()
}

window.pcToggleSeleccionColorCompartir = (prodId, color) => {
  const item = `${prodId}::${color}`
  const idx = window._pcCompartirSeleccion.indexOf(item)
  if (idx > -1) {
    window._pcCompartirSeleccion.splice(idx, 1)
  } else {
    window._pcCompartirSeleccion.push(item)
  }
  renderCatalogo()
}

window.pcCancelarSeleccionCompartir = () => {
  window._pcModoCompartir = false
  window._pcCompartirSeleccion = []
  renderCatalogo()
}

window.pcCompartirVariosWhatsApp = async () => {
  _pcEvt('compartir_producto', { medio: 'whatsapp_varios', cantidad: (window._pcCompartirSeleccion || []).length })
  const btn = document.getElementById('pc-bulk-share-btn')
  if (!btn) return
  const origTxt = btn.innerHTML
  btn.innerHTML = '⏳ Procesando...'
  btn.disabled = true

  try {
    if (!window._pcCompartirSeleccion.length) {
      alert('Selecciona al menos un producto.')
      return
    }

    const files = []
    const selecInfo = []
    
    for (const item of window._pcCompartirSeleccion) {
      const [prodId, colorName] = item.split('::')
      const p = pc.productos.find(x => x.id === prodId)
      if (!p) continue
      
      const vars = pc.variantes.filter(v => v.producto_id === prodId)
      let fotoUrl = p.imagen_principal || vars[0]?.foto_url
      
      if (colorName !== 'default') {
        const vColor = vars.find(x => x.color === colorName)
        if (vColor?.foto_url) {
          fotoUrl = vColor.foto_url
        }
      }
      
      if (!fotoUrl) continue
      
      try {
        const res = await fetch(fotoUrl)
        const blob = await res.blob()
        const ext = fotoUrl.split('.').pop().split('?')[0] || 'jpg'
        const shortCode = p.nombre.split(' ')[0]
        const label = colorName !== 'default' ? `${shortCode}_${colorName}` : shortCode
        const filename = `Zapatillas_May_${label}_${p.sku_interno || p.id}.${ext}`
        files.push(new File([blob], filename, { type: blob.type }))
        
        selecInfo.push({
          precio: pcPrecioPublico(p),
          nombre: p.nombre,
          sku: p.sku_interno || '',
          color: colorName !== 'default' ? colorName : ''
        })
      } catch (e) {
        console.error('No se pudo descargar imagen:', fotoUrl, e)
      }
    }

    let text = '*Modelos de Calzado* 👠✨\n\n'
    selecInfo.forEach((item, index) => {
      const shortName = item.nombre.split(' ')[0]
      const colorText = item.color ? ` - Color ${item.color}` : ''
      text += `*${index + 1}. Modelo ${shortName}* (${item.sku})${colorText} — ${money(item.precio)}\n\n`
    })

    if (navigator.share && navigator.canShare && navigator.canShare({ files })) {
      await navigator.share({
        files,
        title: 'Modelos de Zapatillas May'
      })
    } else {
      const url = `https://wa.me/?text=${encodeURIComponent(text)}`
      window.open(url, '_blank')
      
      alert('Tu navegador no permite compartir archivos directamente. Se abrirá WhatsApp con los detalles y se descargarán las imágenes seleccionadas a tu dispositivo para que las subas.')
      for (let i = 0; i < files.length; i++) {
        const a = document.createElement('a')
        a.href = URL.createObjectURL(files[i])
        a.download = files[i].name
        document.body.appendChild(a)
        a.click()
        document.body.removeChild(a)
        await new Promise(r => setTimeout(r, 400))
      }
    }
  } catch (err) {
    alert('Error al compartir: ' + err.message)
  } finally {
    btn.innerHTML = origTxt
    btn.disabled = false
    window.pcCancelarSeleccionCompartir()
  }
}

// ── VENDER: herramientas para revender ────────────────────────────────────────────────────────
function renderVender(el) {
  el = el || document.getElementById('pc-content')
  if (!el) return
  const m = pcMargen()
  const conStock = (p) => pc.variantes.some(v => v.producto_id === p.id && pc.inventario.some(i => i.variante_id === v.id && (i.cantidad || 0) > 0))
  const cats = [...new Set(pc.productos.map(p => p.categoria).filter(Boolean))].sort()

  el.innerHTML = `
    <div style="margin-bottom:22px">
      <h1 style="font-size:1.5rem;font-weight:800;color:var(--pc-text);margin:0 0 4px;letter-spacing:-0.01em">💰 Herramientas para vender</h1>
      <p style="font-size:0.85rem;color:var(--pc-muted);margin:0">Fija tu margen, saca tu lista de precios para tus clientas y calcula tu ganancia.</p>
    </div>

    <div class="pc-card" style="margin-bottom:16px">
      <p style="font-weight:700;color:var(--pc-text);margin:0 0 4px">1 · Mi precio de venta</p>
      <p style="font-size:0.78rem;color:var(--pc-muted);margin:0 0 12px">Con esto se calcula el precio que ves en cada producto, lo que compartes por WhatsApp y tu ganancia estimada. Tus clientas nunca ven tu precio de mayoreo.</p>
      <label style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:10px;font-size:0.85rem;color:var(--pc-text-2);cursor:pointer">
        <input type="radio" name="pc-margen-modo" value="porcentaje" ${m.modo === 'porcentaje' ? 'checked' : ''} onchange="pcCambiarMargenModo()">
        <span><strong>Costo + margen</strong> (recomendado 40%): gano</span>
        <input id="pc-margen-pct" type="number" min="1" max="300" step="1" value="${m.pct}" oninput="pcCambiarMargenModo()" style="width:70px;padding:6px 8px;border-radius:8px;border:1px solid var(--pc-border-2);background:var(--pc-bg);color:var(--pc-text);font-family:inherit">
        <span>% sobre mi costo (precio de 3-5 pares)</span>
      </label>
      <label style="display:flex;gap:8px;align-items:flex-start;font-size:0.85rem;color:var(--pc-text-2);cursor:pointer">
        <input type="radio" name="pc-margen-modo" value="sugerido" ${m.modo === 'sugerido' ? 'checked' : ''} onchange="pcCambiarMargenModo()" style="margin-top:3px">
        <span><strong>Precio de la tienda</strong> — el mismo que ven en zapatillasmay.mx (incluye el link al compartir).</span>
      </label>
      <p id="pc-margen-ejemplo" style="font-size:0.78rem;color:var(--pc-muted);margin:12px 0 0"></p>
    </div>

    <div class="pc-card" style="margin-bottom:16px">
      <p style="font-weight:700;color:var(--pc-text);margin:0 0 4px">2 · Lista de precios para mis clientas</p>
      <p style="font-size:0.78rem;color:var(--pc-muted);margin:0 0 12px">Un mensaje listo para mandar por WhatsApp con tus precios de venta (solo modelos con existencias).</p>
      <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:10px">
        <select id="pc-lista-cat" onchange="pcGenerarListaPrecios()" style="padding:8px 10px;border-radius:8px;border:1px solid var(--pc-border-2);background:var(--pc-bg);color:var(--pc-text);font-family:inherit">
          <option value="">Todas las categorías</option>
          ${cats.map(c => `<option value="${esc(c)}">${esc(c.charAt(0).toUpperCase() + c.slice(1))}</option>`).join('')}
        </select>
        <label style="font-size:0.8rem;color:var(--pc-text-3);display:flex;gap:6px;align-items:center;cursor:pointer"><input id="pc-lista-stock" type="checkbox" checked onchange="pcGenerarListaPrecios()"> Solo con existencias</label>
      </div>
      <textarea id="pc-lista-texto" readonly rows="10" style="width:100%;box-sizing:border-box;padding:10px;border-radius:8px;border:1px solid var(--pc-border-2);background:var(--pc-bg);color:var(--pc-text);font-family:inherit;font-size:0.8rem;resize:vertical"></textarea>
      <div style="display:flex;gap:8px;margin-top:10px;flex-wrap:wrap">
        <button onclick="pcCopiarListaPrecios()" class="pc-btn pc-btn-secondary" style="font-size:0.82rem">📋 Copiar</button>
        <button onclick="pcListaPreciosWhatsApp()" class="pc-btn pc-btn-primary" style="font-size:0.82rem;background:#25D366;border-color:#25D366">💬 Mandar por WhatsApp</button>
        <span id="pc-lista-n" style="font-size:0.75rem;color:var(--pc-muted);align-self:center"></span>
      </div>
    </div>

    <div class="pc-card" style="margin-bottom:16px">
      <p style="font-weight:700;color:var(--pc-text);margin:0 0 4px">3 · Calculadora de ganancia</p>
      <p style="font-size:0.78rem;color:var(--pc-muted);margin:0 0 12px">Estimación con el precio promedio de los modelos con existencias.</p>
      <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:12px;font-size:0.85rem;color:var(--pc-text-2)">
        <span>Voy a comprar</span>
        <input id="pc-calc-pares" type="number" min="1" step="1" value="6" oninput="pcCalcularGanancia()" style="width:80px;padding:6px 8px;border-radius:8px;border:1px solid var(--pc-border-2);background:var(--pc-bg);color:var(--pc-text);font-family:inherit">
        <span>pares y los vendo</span>
        <select id="pc-calc-vendo" onchange="pcCalcularGanancia()" style="padding:6px 8px;border-radius:8px;border:1px solid var(--pc-border-2);background:var(--pc-bg);color:var(--pc-text);font-family:inherit">
          <option value="1">todos</option>
          <option value="0.8">el 80%</option>
          <option value="0.5">la mitad</option>
        </select>
      </div>
      <div id="pc-calc-resultado" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px"></div>
      <p style="font-size:0.72rem;color:var(--pc-muted);margin:10px 0 0">Desde 6 pares el precio por par baja (precio 6+). Los pares que no vendas se quedan contigo: la ganancia ya los descuenta.</p>
    </div>
  `
  pcCambiarMargenModo(true)
  pcGenerarListaPrecios()
  pcCalcularGanancia()
}

window.pcCambiarMargenModo = function(soloMostrar) {
  const modo = document.querySelector('input[name="pc-margen-modo"]:checked')?.value || 'sugerido'
  const pct = parseFloat(document.getElementById('pc-margen-pct')?.value) || 40
  if (soloMostrar !== true) pcGuardarMargen({ modo, pct })
  // Ejemplo con un modelo real para que se vea el efecto
  const p = pc.productos.find(x => !x.es_oferta && x.precio_menudeo) || pc.productos[0]
  const ej = document.getElementById('pc-margen-ejemplo')
  if (ej && p) {
    const pub = pcPrecioPublico(p)
    ej.innerHTML = `Ejemplo con <strong>${esc(String(p.nombre || '').split(' ')[0])}</strong>: te cuesta ${money(precioM3(p))} (3-5 pares) → lo vendes a <strong style="color:var(--pc-text)">${money(pub)}</strong> → ganas <strong style="color:#10b981">${money(pub - precioM3(p))}</strong> por par.`
  }
  if (soloMostrar !== true) { pcGenerarListaPrecios(); pcCalcularGanancia() }
}

window.pcGenerarListaPrecios = function() {
  const area = document.getElementById('pc-lista-texto')
  if (!area) return
  const cat = document.getElementById('pc-lista-cat')?.value || ''
  const soloStock = document.getElementById('pc-lista-stock')?.checked !== false
  const tieneStock = (p) => pc.variantes.some(v => v.producto_id === p.id && pc.inventario.some(i => i.variante_id === v.id && (i.cantidad || 0) > 0))
  let lista = pc.productos.filter(p => (!cat || p.categoria === cat) && (!soloStock || tieneStock(p)))
  lista = lista.filter(p => pcPrecioPublico(p) > 0)
  const grupos = {}
  lista.forEach(p => { (grupos[p.categoria || 'otros'] = grupos[p.categoria || 'otros'] || []).push(p) })
  let txt = '*Zapatillas May — Lista de precios* 👠\n'
  Object.keys(grupos).sort().forEach(c => {
    txt += `\n*${c.charAt(0).toUpperCase() + c.slice(1)}*\n`
    grupos[c].forEach(p => { txt += `• ${String(p.nombre || '').trim()} — ${money(pcPrecioPublico(p))}\n` })
  })
  area.value = lista.length ? txt.trim() : 'No hay modelos para mostrar con esos filtros.'
  const n = document.getElementById('pc-lista-n')
  if (n) n.textContent = `${lista.length} modelo${lista.length !== 1 ? 's' : ''}`
}
window.pcCopiarListaPrecios = function() {
  const t = document.getElementById('pc-lista-texto')?.value || ''
  if (!t) return
  navigator.clipboard?.writeText(t).then(() => pcMostrarExito('📋 Lista copiada')).catch(() => { try { document.getElementById('pc-lista-texto').select() } catch {} })
}
window.pcListaPreciosWhatsApp = function() {
  const t = document.getElementById('pc-lista-texto')?.value || ''
  if (!t) return
  window.open(`https://wa.me/?text=${encodeURIComponent(t)}`, '_blank')
}

window.pcCalcularGanancia = function() {
  const out = document.getElementById('pc-calc-resultado')
  if (!out) return
  const pares = Math.max(1, parseInt(document.getElementById('pc-calc-pares')?.value) || 1)
  const vendo = parseFloat(document.getElementById('pc-calc-vendo')?.value) || 1
  const tieneStock = (p) => pc.variantes.some(v => v.producto_id === p.id && pc.inventario.some(i => i.variante_id === v.id && (i.cantidad || 0) > 0))
  const base = pc.productos.filter(p => !p.es_oferta && tieneStock(p) && pcPrecioPublico(p) > 0)
  if (!base.length) { out.innerHTML = '<p style="font-size:0.8rem;color:var(--pc-muted)">Sin datos todavía.</p>'; return }
  const prom = (f) => base.reduce((s, p) => s + f(p), 0) / base.length
  const costoPar = pares >= 6 ? prom(precioM6) : (pares >= 3 ? prom(precioM3) : prom(p => parseFloat(p.precio_menudeo) || 0))
  const pubPar = prom(pcPrecioPublico)
  const inversion = costoPar * pares
  const venta = pubPar * Math.round(pares * vendo)
  const ganancia = venta - inversion
  const caja = (lbl, val, color) => `<div class="pc-kpi"><p class="pc-kpi-lbl">${lbl}</p><p class="pc-kpi-val" style="${color ? 'color:' + color : ''}">${val}</p></div>`
  out.innerHTML =
    caja('Inversión', money(inversion)) +
    caja('Venta estimada', money(venta)) +
    caja('Ganancia', money(ganancia), ganancia >= 0 ? '#10b981' : '#ef4444') +
    caja('Por par', money(costoPar) + ' → ' + money(pubPar))
}

// ── MI REGISTRO: ventas, costo por par y gastos de la mayorista ──────────────────────────────
const _regMes = (f) => String(f || '').slice(0, 7)
function _regHoy() { return new Date(Date.now() - 6 * 3600 * 1000).toISOString().slice(0, 10) }   // hora de México
pc._reg = { filas: [], mes: _regHoy().slice(0, 7), form: null, editId: null, cargando: false }

async function pcRegCargar() {
  pc._reg.cargando = true
  try {
    const res = await fetch(`${PC_API}/portal/registro`, { headers: pcAuthHeaders() })
    if (res.status === 401) { pcForzarRelogin(); return }   // solo 401 = sesión vencida; un 403 no debe sacarla de su cuenta
    const d = await res.json()
    if (!res.ok) throw new Error(d.error || d.detail || 'error')
    pc._reg.filas = Array.isArray(d.filas) ? d.filas : []
  } catch (e) { pc._reg.error = 'No se pudo cargar tu registro. Intenta de nuevo.' }
  pc._reg.cargando = false
}

async function renderRegistro(el) {
  el = el || document.getElementById('pc-content')
  if (!el) return
  if (!pc._reg.cargado) {
    el.innerHTML = '<p style="padding:40px;text-align:center;color:var(--pc-muted)">Cargando tu registro...</p>'
    await pcRegCargar()
    pc._reg.cargado = true
  }
  pcRegPintar(el)
}

function pcRegResumen(filas) {
  let ventas = 0, costo = 0, gastos = 0, pares = 0
  filas.forEach(f => {
    if (f.tipo === 'venta') {
      const n = Number(f.pares) || 0
      ventas += n * (Number(f.precio_par) || 0)
      costo += n * (Number(f.costo_par) || 0)
      pares += n
    } else gastos += Number(f.monto) || 0
  })
  const bruta = ventas - costo
  const neta = bruta - gastos
  return { ventas, costo, gastos, pares, bruta, neta, porPar: pares ? neta / pares : 0, margen: ventas ? neta / ventas * 100 : 0 }
}

// Los pares que la mayorista ya compró (sus pedidos pagados), con lo que PAGÓ por cada uno y cuántos le quedan
// por vender = comprados − vendidos (las ventas del registro ligadas a ese par).
function pcMisPares(excluirFilaId) {
  const mapa = new Map()
  ;(pc.pedidos || []).filter(ped => ESTADOS_VENTA_PC.includes(ped.status)).forEach(ped => {
    ;(ped.pedido_items || []).forEach(it => {
      const id = it.variante_id
      const cant = Number(it.cantidad) || 0
      if (!id || cant <= 0) return
      const v = it.variantes || {}
      const prod = v.productos || {}
      let m = mapa.get(id)
      if (!m) {
        m = { variante_id: id, producto_id: v.producto_id || null, nombre: prod.nombre || it.nombre || 'Producto', foto: v.foto_url || prod.imagen_principal || '',
              color: v.color || it.color || '', talla: v.talla || it.talla || '', comprados: 0, gastado: 0, vendidos: 0 }
        mapa.set(id, m)
      }
      m.comprados += cant
      m.gastado += cant * (Number(it.precio_unitario) || 0)
    })
  })
  ;(pc._reg.filas || []).forEach(f => {
    if (f.tipo === 'venta' && f.variante_id && f.id !== excluirFilaId) {
      const m = mapa.get(f.variante_id)
      if (m) m.vendidos += Number(f.pares) || 0
    }
  })
  return [...mapa.values()].map(m => ({ ...m, costo: m.comprados ? m.gastado / m.comprados : 0, quedan: Math.max(0, m.comprados - m.vendidos) }))
}

function pcRegPintar(el) {
  el = el || document.getElementById('pc-content')
  if (!el) return
  const r = pc._reg
  const delMes = r.filas.filter(f => _regMes(f.fecha) === r.mes)
  const t = pcRegResumen(delMes)
  const caja = (lbl, val, sub, color) => `<div class="pc-kpi"><p class="pc-kpi-lbl">${lbl}</p><p class="pc-kpi-val" style="${color ? 'color:' + color : ''}">${val}</p>${sub ? `<p class="pc-kpi-sub">${sub}</p>` : ''}</div>`
  const ed = r.editId ? r.filas.find(f => f.id === r.editId) : null
  const tipoForm = r.form
  const inp = 'width:100%;box-sizing:border-box;padding:8px 10px;border-radius:8px;border:1px solid var(--pc-border-2);background:var(--pc-bg);color:var(--pc-text);font-family:inherit'
  const lbl = 'font-size:0.72rem;font-weight:700;color:var(--pc-muted);display:block;margin-bottom:4px'

  el.innerHTML = `
    <div style="margin-bottom:18px">
      <h1 style="font-size:1.5rem;font-weight:800;color:var(--pc-text);margin:0 0 4px;letter-spacing:-0.01em">📒 Mi registro de ventas</h1>
      <p style="font-size:0.85rem;color:var(--pc-muted);margin:0">Anota lo que vendes y lo que gastas para saber cuánto ganas de verdad. Solo tú ves esto.</p>
    </div>

    <details class="pc-card" style="margin-bottom:16px;padding:14px 18px">
      <summary style="cursor:pointer;font-weight:700;color:var(--pc-text);font-size:0.88rem;list-style:none">❓ Cómo funciona y qué significa cada cosa</summary>
      <div style="margin-top:12px;font-size:0.82rem;color:var(--pc-text-3);line-height:1.6">
        <p style="margin:0 0 8px"><strong>Venta:</strong> cada vez que vendes pares, anota cuántos, a qué <strong>precio de venta por par</strong> y cuál fue tu <strong>costo por par</strong> (lo que te costó a ti: el precio de mayoreo al que compraste).</p>
        <p style="margin:0 0 8px"><strong>Gasto de operación:</strong> lo que pagas para poder vender y no está en el costo del zapato: envíos, empaque, publicidad, transporte, comisiones, renta del local, etc.</p>
        <p style="margin:0 0 8px"><strong>Ganancia bruta</strong> = lo vendido − el costo de esos pares.<br><strong>Ganancia neta</strong> = ganancia bruta − tus gastos. Esa es la que realmente te queda.</p>
        <p style="margin:0"><strong>Margen</strong> = qué parte de lo que vendes es ganancia neta. Elige el mes arriba para ver su resumen; puedes descargar todo a Excel.</p>
      </div>
    </details>

    <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:14px">
      <label style="font-size:0.8rem;color:var(--pc-text-3)">Mes:
        <input type="month" value="${esc(r.mes)}" onchange="pcRegCambiarMes(this.value)" style="margin-left:6px;${inp};width:auto">
      </label>
      <button onclick="pcRegAbrirForm('venta')" class="pc-btn pc-btn-primary" style="font-size:0.82rem">+ Registrar venta</button>
      <button onclick="pcRegAbrirForm('gasto')" class="pc-btn pc-btn-secondary" style="font-size:0.82rem">+ Registrar gasto</button>
      <button onclick="pcRegDescargarCSV()" class="pc-btn pc-btn-secondary" style="font-size:0.82rem">⬇️ Descargar a Excel</button>
    </div>

    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:18px">
      ${caja('Vendido', money(t.ventas), `${t.pares} par${t.pares !== 1 ? 'es' : ''}`)}
      ${caja('Costo de lo vendido', money(t.costo), 'tu costo por par × pares')}
      ${caja('Gastos', money(t.gastos), 'envíos, publicidad, etc.')}
      ${caja('Ganancia neta', money(t.neta), t.ventas ? `margen ${t.margen.toFixed(0)}%` : '', t.neta >= 0 ? '#10b981' : '#ef4444')}
      ${caja('Ganancia por par', money(t.porPar), 'ya descontando gastos', t.porPar >= 0 ? '#10b981' : '#ef4444')}
    </div>

    ${(() => {
      const mp = pcMisPares()
      if (!mp.length) {
        return `<div class="pc-card" style="margin-bottom:18px"><p style="font-weight:700;color:var(--pc-text);margin:0 0 4px">📦 Mis pares comprados</p>
          <p style="font-size:0.82rem;color:var(--pc-muted);margin:0">Aquí aparecerán solos los pares que compres en el portal, con lo que pagaste por cada uno y cuántos te quedan por vender.</p></div>`
      }
      const porVender = mp.reduce((s, x) => s + x.quedan, 0)
      const invertido = mp.reduce((s, x) => s + x.quedan * x.costo, 0)
      const grupos = {}
      mp.forEach(x => { (grupos[x.nombre] = grupos[x.nombre] || []).push(x) })
      const lista = Object.entries(grupos).map(([nombre, vs]) => ({ nombre, vs, quedan: vs.reduce((s, x) => s + x.quedan, 0), comprados: vs.reduce((s, x) => s + x.comprados, 0) }))
        .sort((a, b) => (b.quedan > 0) - (a.quedan > 0) || a.nombre.localeCompare(b.nombre))
      return `<div class="pc-card" style="margin-bottom:18px">
        <p style="font-weight:700;color:var(--pc-text);margin:0 0 4px">📦 Mis pares comprados</p>
        <p style="font-size:0.78rem;color:var(--pc-muted);margin:0 0 12px;line-height:1.5">Son los pares de tus pedidos pagados. El costo es lo que <strong>tú pagaste</strong> por cada uno. Cuando vendas uno, toca <strong>Vendí</strong>: se llena solo y te descuenta uno de lo que te queda.
          Llevas <strong>${porVender} par${porVender !== 1 ? 'es' : ''}</strong> por vender (${money(invertido)} invertidos).</p>
        ${lista.map(g => `
          <details style="border-top:1px solid var(--pc-border);padding:8px 0" ${g.quedan > 0 && lista.length <= 4 ? 'open' : ''}>
            <summary style="cursor:pointer;display:flex;justify-content:space-between;gap:10px;align-items:center;list-style:none;font-size:0.84rem;color:var(--pc-text-2)">
              <span style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"><strong>${esc(String(g.nombre).trim())}</strong></span>
              <span style="flex-shrink:0;font-size:0.75rem;color:${g.quedan > 0 ? '#10b981' : 'var(--pc-muted)'}">${g.quedan > 0 ? `quedan ${g.quedan}` : 'vendido todo'} · compraste ${g.comprados}</span>
            </summary>
            <div style="margin-top:8px">
              ${g.vs.sort((a, b) => String(a.color).localeCompare(String(b.color)) || (parseFloat(a.talla) || 0) - (parseFloat(b.talla) || 0)).map(x => `
                <div style="display:flex;align-items:center;gap:10px;padding:6px 0;font-size:0.78rem;color:var(--pc-text-3)">
                  ${x.foto ? `<img src="${esc(zmImg(x.foto, 128))}" style="width:34px;height:34px;object-fit:cover;border-radius:6px;flex-shrink:0">` : ''}
                  <span style="flex:1;min-width:0">${esc(x.color)} · talla ${esc(x.talla)}<br><span style="color:var(--pc-muted)">compraste ${x.comprados} · vendiste ${x.vendidos} · te costó ${money(x.costo)} c/u</span></span>
                  <strong style="color:${x.quedan > 0 ? '#10b981' : 'var(--pc-muted)'};flex-shrink:0">quedan ${x.quedan}</strong>
                  <button onclick="pcRegVender('${esc(x.variante_id)}')" class="pc-btn pc-btn-secondary" style="font-size:0.74rem;padding:6px 10px;flex-shrink:0" ${x.quedan <= 0 ? 'disabled' : ''}>Vendí</button>
                </div>`).join('')}
            </div>
          </details>`).join('')}
      </div>`
    })()}

    ${tipoForm ? `
    <div class="pc-card" style="margin-bottom:18px;border-color:rgba(233,30,140,0.35)">
      <p style="font-weight:700;color:var(--pc-text);margin:0 0 12px">${ed ? 'Editar' : 'Nuevo'} ${tipoForm === 'venta' ? 'venta' : 'gasto'}</p>
      ${tipoForm === 'venta' ? `
      <div style="margin-bottom:10px">
        <label style="${lbl}">¿Cuál par vendiste? (de los que ya compraste — se llena el costo y el precio por ti)</label>
        <select id="pc-reg-par" onchange="pcRegElegirModelo()" style="${inp}">
          <option value="">— Otro: lo escribo yo mismo —</option>
          ${pcMisPares(r.editId).filter(x => x.quedan > 0 || x.variante_id === ed?.variante_id).map(x => `<option value="${esc(x.variante_id)}" ${x.variante_id === ed?.variante_id ? 'selected' : ''}>${esc(String(x.nombre).trim().slice(0, 40))} · ${esc(x.color)} · T${esc(x.talla)} (quedan ${x.quedan})</option>`).join('')}
        </select>
        <p id="pc-reg-quedan" style="font-size:0.75rem;color:var(--pc-muted);margin:6px 0 0"></p>
      </div>
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-bottom:10px">
        <div><label style="${lbl}">Fecha</label><input id="pc-reg-fecha" type="date" value="${esc(ed?.fecha || _regHoy())}" style="${inp}"></div>
        <div><label style="${lbl}">¿Qué vendiste / a quién?</label><input id="pc-reg-concepto" maxlength="120" value="${esc(ed?.concepto || '')}" placeholder="Ej: tacones negros a Laura" style="${inp}"></div>
        <div><label style="${lbl}">Pares</label><input id="pc-reg-pares" type="number" min="1" step="1" value="${esc(ed?.pares ?? 1)}" oninput="pcRegCalc()" style="${inp}"></div>
        <div><label style="${lbl}">Precio de venta por par ($)</label><input id="pc-reg-precio" type="number" min="0" step="1" value="${esc(ed?.precio_par ?? '')}" oninput="pcRegCalc()" style="${inp}"></div>
        <div><label style="${lbl}">Mi costo por par ($)</label><input id="pc-reg-costo" type="number" min="0" step="1" value="${esc(ed?.costo_par ?? '')}" oninput="pcRegCalc()" style="${inp}"></div>
      </div>
      <p id="pc-reg-calc" style="font-size:0.8rem;color:var(--pc-muted);margin:0 0 10px"></p>` : `
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-bottom:10px">
        <div><label style="${lbl}">Fecha</label><input id="pc-reg-fecha" type="date" value="${esc(ed?.fecha || _regHoy())}" style="${inp}"></div>
        <div><label style="${lbl}">¿En qué gastaste?</label>
          <input id="pc-reg-concepto" list="pc-reg-gastos-sug" maxlength="120" value="${esc(ed?.concepto || '')}" placeholder="Ej: Envío, publicidad..." style="${inp}">
          <datalist id="pc-reg-gastos-sug"><option value="Envíos"><option value="Empaque"><option value="Publicidad"><option value="Transporte"><option value="Comisiones"><option value="Renta"><option value="Otro"></datalist>
        </div>
        <div><label style="${lbl}">Monto ($)</label><input id="pc-reg-monto" type="number" min="0" step="1" value="${esc(ed?.monto ?? '')}" style="${inp}"></div>
      </div>`}
      <div style="margin-bottom:10px"><label style="${lbl}">Notas (opcional)</label><input id="pc-reg-notas" maxlength="300" value="${esc(ed?.notas || '')}" style="${inp}"></div>
      <p id="pc-reg-err" style="display:none;color:#ef4444;font-size:0.8rem;margin:0 0 10px"></p>
      <div style="display:flex;gap:8px">
        <button onclick="pcRegGuardar()" id="pc-reg-btn" class="pc-btn pc-btn-primary" style="font-size:0.85rem">Guardar</button>
        <button onclick="pcRegCerrarForm()" class="pc-btn pc-btn-secondary" style="font-size:0.85rem">Cancelar</button>
      </div>
    </div>` : ''}

    <div class="pc-card">
      <p style="font-weight:700;color:var(--pc-text);margin:0 0 12px">Movimientos de ${esc(r.mes)}</p>
      ${r.error ? `<p style="color:#ef4444;font-size:0.85rem">${esc(r.error)}</p>` : ''}
      ${delMes.length === 0 ? '<p style="color:var(--pc-muted);font-size:0.85rem;margin:0">Todavía no hay movimientos este mes. Registra tu primera venta o gasto con los botones de arriba.</p>' : delMes.map(f => {
        // Una tarjeta por movimiento (no tabla): en el celular la tabla era más ancha que la pantalla y los botones de editar/borrar
        // quedaban fuera de vista, a la derecha.
        const esV = f.tipo === 'venta'
        const n = Number(f.pares) || 0
        const venta = esV ? n * (Number(f.precio_par) || 0) : 0
        const gan = esV ? venta - n * (Number(f.costo_par) || 0) : -(Number(f.monto) || 0)
        const fecha = String(f.fecha).slice(5).split('-').reverse().join('/')
        const detalle = esV
          ? `${esc(fecha)} · ${n} par${n !== 1 ? 'es' : ''} a ${money(f.precio_par)} c/u · vendido ${money(venta)}`
          : `${esc(fecha)} · gasto de ${money(f.monto)}`
        return `<div style="border-top:1px solid var(--pc-border);padding:12px 0">
          <div style="display:flex;justify-content:space-between;gap:10px;align-items:flex-start">
            <div style="min-width:0">
              <p style="margin:0;font-size:0.88rem;font-weight:600;color:var(--pc-text-2);overflow-wrap:anywhere">${esV ? '🛍️' : '🧾'} ${esc(f.concepto || (esV ? 'Venta' : 'Gasto'))}</p>
              <p style="margin:3px 0 0;font-size:0.75rem;color:var(--pc-muted)">${detalle}</p>
            </div>
            <div style="text-align:right;flex-shrink:0">
              <p style="margin:0;font-size:1rem;font-weight:800;color:${gan >= 0 ? '#10b981' : '#ef4444'}">${gan < 0 ? '−' : ''}${money(Math.abs(gan))}</p>
              <p style="margin:2px 0 0;font-size:0.68rem;color:var(--pc-muted)">${esV ? 'ganancia' : 'gasto'}</p>
            </div>
          </div>
          <div style="display:flex;gap:8px;margin-top:10px">
            <button onclick="pcRegEditar('${esc(f.id)}')" class="pc-btn pc-btn-secondary" style="flex:1;font-size:0.8rem;padding:9px 6px">✏️ Editar</button>
            <button onclick="pcRegBorrar('${esc(f.id)}')" class="pc-btn pc-btn-secondary" style="flex:1;font-size:0.8rem;padding:9px 6px;color:#ef4444">🗑️ Borrar</button>
          </div>
        </div>`
      }).join('')}
    </div>
  `
  if (tipoForm === 'venta') pcRegCalc()
}

window.pcRegCambiarMes = function(m) { if (/^\d{4}-\d{2}$/.test(m)) { pc._reg.mes = m; pcRegPintar() } }
window.pcRegAbrirForm = function(tipo) { pc._reg.form = tipo; pc._reg.editId = null; pcRegPintar(); document.getElementById('pc-reg-fecha')?.scrollIntoView({ behavior: 'smooth', block: 'center' }) }
window.pcRegCerrarForm = function() { pc._reg.form = null; pc._reg.editId = null; pcRegPintar() }
window.pcRegEditar = function(id) {
  const f = pc._reg.filas.find(x => x.id === id)
  if (!f) return
  pc._reg.form = f.tipo; pc._reg.editId = id; pcRegPintar()
  document.getElementById('pc-reg-fecha')?.scrollIntoView({ behavior: 'smooth', block: 'center' })
}
window.pcRegElegirModelo = function() {
  const id = document.getElementById('pc-reg-par')?.value
  const nota = document.getElementById('pc-reg-quedan')
  const set = (i, v) => { const e = document.getElementById(i); if (e) e.value = v }
  const x = id ? pcMisPares(pc._reg.editId).find(m => m.variante_id === id) : null
  if (!x) { if (nota) nota.textContent = ''; return }
  const prod = pc.productos.find(pp => pp.id === x.producto_id)
  const pares = Math.min(Math.max(1, parseInt(document.getElementById('pc-reg-pares')?.value) || 1), Math.max(1, x.quedan))
  set('pc-reg-concepto', `${String(x.nombre).trim()} ${x.color} T${x.talla}`.slice(0, 120))
  set('pc-reg-costo', Math.round(x.costo))        // lo que ella PAGÓ por este par
  if (prod) set('pc-reg-precio', pcPrecioPublico(prod))
  set('pc-reg-pares', pares)
  if (nota) nota.textContent = `Te quedan ${x.quedan} de este par (compraste ${x.comprados}, ya vendiste ${x.vendidos}). Te costó ${money(x.costo)} cada uno.`
  pcRegCalc()
}
window.pcRegVender = function(varianteId) {
  pc._reg.form = 'venta'; pc._reg.editId = null
  pcRegPintar()
  const sel = document.getElementById('pc-reg-par')
  if (sel) { sel.value = varianteId; pcRegElegirModelo() }
  document.getElementById('pc-reg-par')?.scrollIntoView({ behavior: 'smooth', block: 'center' })
}
window.pcRegCalc = function() {
  const out = document.getElementById('pc-reg-calc')
  if (!out) return
  const n = parseInt(document.getElementById('pc-reg-pares')?.value) || 0
  const pv = parseFloat(document.getElementById('pc-reg-precio')?.value) || 0
  const c = parseFloat(document.getElementById('pc-reg-costo')?.value) || 0
  if (!n || !pv) { out.textContent = ''; return }
  const gan = n * (pv - c)
  out.innerHTML = `Vendes ${money(n * pv)} · te costó ${money(n * c)} · ganas <strong style="color:${gan >= 0 ? '#10b981' : '#ef4444'}">${money(gan)}</strong> (antes de gastos)`
}
window.pcRegGuardar = async function() {
  const r = pc._reg
  const v = (id) => document.getElementById(id)?.value ?? ''
  const err = document.getElementById('pc-reg-err')
  const fallo = (m) => { if (err) { err.textContent = m; err.style.display = 'block' } }
  const cuerpo = { tipo: r.form, fecha: v('pc-reg-fecha'), concepto: v('pc-reg-concepto').trim(), notas: v('pc-reg-notas').trim() }
  if (r.form === 'venta') {
    cuerpo.pares = parseInt(v('pc-reg-pares')); cuerpo.precio_par = parseFloat(v('pc-reg-precio')); cuerpo.costo_par = parseFloat(v('pc-reg-costo'))
    cuerpo.variante_id = v('pc-reg-par') || null
    if (!(cuerpo.pares >= 1)) return fallo('Escribe cuántos pares vendiste.')
    if (cuerpo.variante_id) {
      const x = pcMisPares(r.editId).find(m => m.variante_id === cuerpo.variante_id)
      if (x && cuerpo.pares > x.quedan) return fallo(`Solo te quedan ${x.quedan} de este par. Si vendiste más, elige "Otro" y escríbelo tú.`)
    }
    if (!(cuerpo.precio_par >= 0)) return fallo('Escribe el precio de venta por par.')
    if (!(cuerpo.costo_par >= 0)) return fallo('Escribe tu costo por par (lo que te costó a ti).')
  } else {
    cuerpo.monto = parseFloat(v('pc-reg-monto'))
    if (!cuerpo.concepto) return fallo('Escribe en qué fue el gasto.')
    if (!(cuerpo.monto > 0)) return fallo('Escribe el monto del gasto.')
  }
  const btn = document.getElementById('pc-reg-btn')
  if (btn) { btn.disabled = true; btn.textContent = 'Guardando...' }
  try {
    const url = `${PC_API}/portal/registro` + (r.editId ? '/' + r.editId : '')
    const res = await fetch(url, { method: r.editId ? 'PATCH' : 'POST', headers: pcAuthHeaders(), body: JSON.stringify(cuerpo) })
    const d = await res.json().catch(() => ({}))
    if (!res.ok) throw new Error(d.error || d.detail || 'No se pudo guardar')
    r.mes = String(cuerpo.fecha).slice(0, 7) || r.mes   // se muestra el mes de lo que acaba de guardar
    r.form = null; r.editId = null
    await pcRegCargar()
    pcRegPintar()
    pcMostrarExito('Guardado ✅')
  } catch (e) {
    fallo(e.message)
    if (btn) { btn.disabled = false; btn.textContent = 'Guardar' }
  }
}
window.pcRegBorrar = async function(id) {
  if (!confirm('¿Borrar este movimiento? No se puede deshacer.')) return
  try {
    const res = await fetch(`${PC_API}/portal/registro/${id}`, { method: 'DELETE', headers: pcAuthHeaders() })
    if (!res.ok) throw new Error()
    await pcRegCargar(); pcRegPintar()
  } catch (e) { alert('No se pudo borrar. Intenta de nuevo.') }
}
window.pcRegDescargarCSV = function() {
  const filas = pc._reg.filas.filter(f => _regMes(f.fecha) === pc._reg.mes).slice().reverse()
  if (!filas.length) { alert('No hay movimientos este mes para descargar.'); return }
  const celda = (x) => '"' + String(x ?? '').replace(/"/g, '""') + '"'
  const lineas = [['Fecha', 'Tipo', 'Concepto', 'Pares', 'Precio de venta por par', 'Costo por par', 'Vendido', 'Costo', 'Gasto', 'Ganancia', 'Notas'].map(celda).join(',')]
  filas.forEach(f => {
    const esV = f.tipo === 'venta'
    const n = Number(f.pares) || 0
    const venta = esV ? n * (Number(f.precio_par) || 0) : 0
    const costo = esV ? n * (Number(f.costo_par) || 0) : 0
    const gasto = esV ? 0 : (Number(f.monto) || 0)
    lineas.push([f.fecha, esV ? 'Venta' : 'Gasto', f.concepto || '', esV ? n : '', esV ? f.precio_par : '', esV ? f.costo_par : '', venta, costo, gasto, venta - costo - gasto, f.notas || ''].map(celda).join(','))
  })
  const blob = new Blob(['\ufeff' + lineas.join('\r\n')], { type: 'text/csv;charset=utf-8' })
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = `mi_registro_${pc._reg.mes}.csv`
  document.body.appendChild(a); a.click(); document.body.removeChild(a)
  setTimeout(() => URL.revokeObjectURL(a.href), 5000)
}

// ── CATÁLOGOS (descarga PDF por categoría) ────────────────────
const PC_CATEGORIAS_CATALOGO = [
  ['tacones',    '👠', 'Tacones'],
  ['sandalias',  '👡', 'Sandalias'],
  ['botas',      '🥾', 'Botas'],
  ['botines',    '👢', 'Botines'],
  ['flats',      '🥿', 'Flats'],
  ['plataformas','⬆️', 'Plataformas'],
  ['tenis',      '👟', 'Tenis'],
  ['nina',       '🎀', 'Niña'],
  ['accesorios', '👜', 'Accesorios'],
]

function renderCatalogosDescarga(el) {
  el = el || document.getElementById('pc-content')
  if (!el) return

  el.innerHTML = `
    <div style="margin-bottom:24px">
      <h1 style="font-size:1.4rem;font-weight:800;color:var(--pc-text);margin:0 0 4px">📥 Catálogos</h1>
      <p style="font-size:0.83rem;color:var(--pc-muted);margin:0">Descarga un PDF con fotos de los modelos que hay en existencia por categoría, listo para compartir con tus clientes.</p>
    </div>

    <div class="pc-card" style="margin-bottom:18px">
      <p style="font-weight:700;color:var(--pc-text);margin:0 0 4px">Cómo quieres tu catálogo</p>
      <p style="font-size:0.78rem;color:var(--pc-muted);margin:0 0 12px;line-height:1.5">
        Puedes mandar el catálogo <strong>solo con fotos</strong> o <strong>con tus precios de venta</strong>. Los precios que elijas aquí son los que verán tus clientas:
        se calculan sumándole una ganancia a <strong>tu costo</strong> (lo que te cuesta a ti, el precio de 3 a 5 pares) y <strong>tu costo nunca aparece en el PDF</strong>.
        Los precios no incluyen envío. Tus elecciones se quedan guardadas para la próxima vez.
      </p>
      <label style="display:flex;gap:8px;align-items:flex-start;margin-bottom:10px;font-size:0.85rem;color:var(--pc-text-2);cursor:pointer">
        <input type="radio" name="pc-cat-precio" value="ninguno" onchange="pcCatCfgCambio()" style="margin-top:3px">
        <span><strong>Sin precios</strong> — solo fotos y código del modelo.</span>
      </label>
      <label style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:10px;font-size:0.85rem;color:var(--pc-text-2);cursor:pointer">
        <input type="radio" name="pc-cat-precio" value="pct" onchange="pcCatCfgCambio()">
        <span><strong>Con precios — subir un porcentaje a mi costo:</strong> gano</span>
        <input id="pc-cat-pct" type="number" min="1" max="300" step="1" oninput="pcCatCfgCambio()" style="width:70px;padding:6px 8px;border-radius:8px;border:1px solid var(--pc-border-2);background:var(--pc-bg);color:var(--pc-text);font-family:inherit">
        <span>% (lo común es 40%)</span>
      </label>
      <label style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:10px;font-size:0.85rem;color:var(--pc-text-2);cursor:pointer">
        <input type="radio" name="pc-cat-precio" value="fijo" onchange="pcCatCfgCambio()">
        <span><strong>Con precios — sumar una cantidad fija a mi costo:</strong> gano $</span>
        <input id="pc-cat-fijo" type="number" min="0" max="100000" step="10" oninput="pcCatCfgCambio()" style="width:80px;padding:6px 8px;border-radius:8px;border:1px solid var(--pc-border-2);background:var(--pc-bg);color:var(--pc-text);font-family:inherit">
        <span>por par</span>
      </label>
      <p id="pc-cat-ejemplo" style="font-size:0.78rem;color:var(--pc-muted);margin:4px 0 14px"></p>
      <div style="display:flex;gap:10px;flex-wrap:wrap">
        <div style="flex:1 1 230px;min-width:0">
          <label style="font-size:0.72rem;font-weight:700;color:var(--pc-muted);display:block;margin-bottom:4px">Nombre de tu negocio (opcional)</label>
          <input id="pc-cat-negocio" maxlength="40" oninput="pcCatCfgCambio()" placeholder="Ej: Calzado Lupita" style="width:100%;box-sizing:border-box;padding:8px 10px;border-radius:8px;border:1px solid var(--pc-border-2);background:var(--pc-bg);color:var(--pc-text);font-family:inherit">
        </div>
        <div style="flex:1 1 230px;min-width:0">
          <label style="font-size:0.72rem;font-weight:700;color:var(--pc-muted);display:block;margin-bottom:4px">Tu WhatsApp para pedidos (opcional)</label>
          <input id="pc-cat-tel" inputmode="tel" maxlength="16" oninput="pcCatCfgCambio()" placeholder="10 dígitos" style="width:100%;box-sizing:border-box;padding:8px 10px;border-radius:8px;border:1px solid var(--pc-border-2);background:var(--pc-bg);color:var(--pc-text);font-family:inherit">
        </div>
      </div>
      <p style="font-size:0.72rem;color:var(--pc-muted);margin:8px 0 8px">El nombre y el WhatsApp salen grandes en el encabezado y otra vez al pie de cada página. Así saldrá:</p>
      <div id="pc-cat-previa" style="border:1px dashed var(--pc-border-2);border-radius:10px;padding:12px;text-align:center;background:var(--pc-bg)"></div>
    </div>

    <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:14px">
      ${PC_CATEGORIAS_CATALOGO.map(([id, icon, label]) => {
        // Solo cuentan los modelos con al menos un par en existencia (es lo que trae el PDF)
        const _invCat = Array.isArray(pc.inventario) && pc.inventario.length > 0
        const _conStockCat = new Set()
        if (_invCat) {
          const _s = {}; pc.inventario.forEach(i => { _s[i.variante_id] = (_s[i.variante_id] || 0) + (parseFloat(i.cantidad) || 0) })
          pc.variantes.forEach(v => { if (v.activa !== false && (_s[v.id] || 0) > 0) _conStockCat.add(v.producto_id) })
        }
        const total = pc.productos.filter(p => p.categoria === id && p.activo !== false && (!_invCat || _conStockCat.has(p.id))).length
        return `
        <div id="pc-cat-card-${id}" class="pc-card" style="text-align:center;padding:24px 16px;display:flex;flex-direction:column;align-items:center;gap:10px;transition:border-color 0.15s,transform 0.15s"
          onmouseover="this.style.borderColor='#E91E8C';this.style.transform='translateY(-2px)'" onmouseout="this.style.borderColor='var(--pc-border)';this.style.transform='translateY(0)'">
          <div style="width:56px;height:56px;border-radius:50%;background:rgba(233,30,140,0.1);display:flex;align-items:center;justify-content:center;font-size:1.6rem">${icon}</div>
          <div>
            <p style="font-weight:700;color:var(--pc-text);margin:0 0 2px;font-size:0.92rem">${label}</p>
            <p style="font-size:0.72rem;color:var(--pc-muted);margin:0">${total} modelo${total !== 1 ? 's' : ''}</p>
          </div>
          <button onclick="pcDescargarCatalogoPorCategoria('${id}','${icon} ${label}')" class="pc-btn pc-btn-primary" style="width:100%;padding:9px;font-size:0.8rem;margin-top:4px" ${total === 0 ? 'disabled style="opacity:0.4;cursor:not-allowed"' : ''}>
            Descargar PDF
          </button>
          <p class="pc-cat-msg" id="pc-cat-msg-${id}" style="font-size:0.7rem;color:var(--pc-text-3);margin:0;display:none;min-height:14px"></p>
        </div>`
      }).join('')}
    </div>
  `
  pcCatCfgPintar()
}

function pcCatCfgPintar() {
  const c = pcCatCfg()
  document.querySelectorAll('input[name="pc-cat-precio"]').forEach(r => { r.checked = r.value === c.precio })
  const set = (id, v) => { const e = document.getElementById(id); if (e) e.value = v }
  set('pc-cat-pct', c.pct); set('pc-cat-fijo', c.fijo); set('pc-cat-negocio', c.negocio); set('pc-cat-tel', c.tel)
  pcCatEjemplo()
}
window.pcCatCfgCambio = function() {
  const val = (id) => document.getElementById(id)?.value
  pcCatGuardarCfg({
    precio: document.querySelector('input[name="pc-cat-precio"]:checked')?.value || 'ninguno',
    pct: parseFloat(val('pc-cat-pct')) || 40,
    fijo: parseFloat(val('pc-cat-fijo')) || 0,
    negocio: String(val('pc-cat-negocio') || '').trim(),
    tel: String(val('pc-cat-tel') || '').replace(/\D/g, ''),
  })
  pcCatEjemplo()
}
function pcCatPrevia() {
  const el = document.getElementById('pc-cat-previa')
  if (!el) return
  const c = pcCatCfg()
  const tel = c.tel ? (c.tel.length === 10 ? c.tel.replace(/(\d{3})(\d{3})(\d{4})/, '$1 $2 $3') : c.tel) : ''
  if (!c.negocio && !tel) { el.innerHTML = '<span style="font-size:0.78rem;color:var(--pc-muted)">Sin nombre ni WhatsApp: el catálogo saldrá con el encabezado normal.</span>'; return }
  el.innerHTML = (c.negocio ? `<div style="font-weight:800;font-size:1.05rem;color:var(--pc-text);letter-spacing:0.02em;overflow-wrap:anywhere">${esc(c.negocio.toUpperCase())}</div>` : '') +
    `<div style="font-size:0.62rem;letter-spacing:0.25em;color:var(--pc-muted);margin:2px 0 8px">CATÁLOGO DE TACONES</div>` +
    (tel ? `<span style="display:inline-block;background:#25D366;color:#fff;font-weight:700;font-size:0.9rem;padding:6px 16px;border-radius:100px">WhatsApp: ${esc(tel)}</span>` : '')
}
function pcCatEjemplo() {
  pcCatPrevia()
  const el = document.getElementById('pc-cat-ejemplo')
  if (!el) return
  const c = pcCatCfg()
  const p = pc.productos.find(x => x.precio_menudeo) || pc.productos[0]
  if (c.precio === 'ninguno' || !p) { el.textContent = 'El catálogo saldrá solo con fotos.'; return }
  const pub = pcPrecioCatalogo(p, c)
  el.innerHTML = `Ejemplo con <strong>${esc(String(p.nombre || '').split(' ')[0])}</strong>: te cuesta ${money(precioM3(p))} → en el catálogo aparecerá <strong style="color:var(--pc-text)">${money(pub)}</strong> → ganas <strong style="color:#10b981">${money(pub - precioM3(p))}</strong> por par.`
}

function pcProductoCard(p) {
  const m3 = precioM3(p)
  const m6 = precioM6(p)
  const vars = pc.variantes.filter(v => v.producto_id === p.id)
  // Foto por color: primera foto_url encontrada por color
  const coloresMap = {}
  vars.forEach(v => {
    if (!coloresMap[v.color]) coloresMap[v.color] = { hex: v.color_hex, foto: v.foto_url }
    else if (!coloresMap[v.color].foto && v.foto_url) coloresMap[v.color].foto = v.foto_url
  })
  const coloresList = Object.entries(coloresMap) // [[color, {hex, foto}], ...]
  const imgPrincipal = p.imagen_principal || (coloresList[0]?.[1]?.foto) || ''
  const enCarrito = pc.carrito.filter(i => i.producto_id === p.id).reduce((s, i) => s + i.cantidad, 0)
  const seleccionado = window._pcModoCompartir && window._pcCompartirSeleccion.some(x => x.startsWith(p.id + '::'))

  const clickAction = window._pcModoCompartir 
    ? `pcToggleSeleccionCompartir('${p.id}')` 
    : `pcAbrirProducto('${p.id}')`

  return `
    <div class="pc-prod-card" onclick="${clickAction}" style="display:flex;flex-direction:column;position:relative;${seleccionado ? 'border-color:#25D366;box-shadow:0 0 0 2px #25D366;' : ''}">
      <div style="position:relative;aspect-ratio:3/4;overflow:hidden;background:var(--pc-bg-elev)">
        <img id="pc-card-img-${p.id}" src="${esc(zmImg(imgPrincipal, 400))}" alt="${esc(p.nombre)}" loading="lazy"
          style="width:100%;height:100%;object-fit:cover;transition:opacity 0.2s">
        ${pcEsBF(p.id) ? '<span style="position:absolute;top:8px;left:8px;background:#E91E8C;color:white;font-size:0.6rem;font-weight:700;padding:3px 7px;border-radius:100px">BUEN FIN</span>' : p.es_oferta ? '<span style="position:absolute;top:8px;left:8px;background:#E91E8C;color:white;font-size:0.6rem;font-weight:700;padding:3px 7px;border-radius:100px">OFERTA</span>' : ''}
        ${esNuevo(p) ? '<span style="position:absolute;top:8px;right:8px;background:#10b981;color:white;font-size:0.6rem;font-weight:700;padding:3px 7px;border-radius:100px">NUEVO</span>' : ''}
        ${enCarrito > 0 && !window._pcModoCompartir ? `<span style="position:absolute;bottom:8px;right:8px;background:rgba(233,30,140,0.92);color:white;font-size:0.6rem;font-weight:700;padding:3px 8px;border-radius:100px">${enCarrito} par${enCarrito !== 1 ? 'es' : ''}</span>` : ''}
        
        ${window._pcModoCompartir ? `
          <div style="position:absolute;top:8px;left:8px;width:24px;height:24px;border-radius:50%;background:${seleccionado ? '#25D366' : 'rgba(0,0,0,0.5)'};border:2px solid white;display:flex;align-items:center;justify-content:center;z-index:10;color:white;font-weight:bold;font-size:0.8rem;box-shadow:0 2px 6px rgba(0,0,0,0.3)">
            ${seleccionado ? '✓' : ''}
          </div>
        ` : ''}
      </div>
      <!-- Swatches de color -->
      ${coloresList.length > 0 ? `
      <div style="display:flex;gap:5px;padding:8px 10px;background:var(--pc-bg-elev);flex-wrap:wrap" onclick="event.stopPropagation()">
        ${coloresList.slice(0,8).map(([cn, cd]) => {
          if (window._pcModoCompartir) {
            const colorSel = window._pcCompartirSeleccion.includes(p.id + '::' + cn)
            return `
              <div title="${esc(cn)}" onclick="event.stopPropagation();pcToggleSeleccionColorCompartir('${p.id}','${esc(cn)}')"
                style="width:18px;height:18px;border-radius:50%;background:${cd.hex||'#888'};border:2px solid ${colorSel ? '#25D366' : 'var(--pc-border-2)'};cursor:pointer;flex-shrink:0;position:relative;display:flex;align-items:center;justify-content:center;transition:border-color 0.15s">
                ${colorSel ? '<span style="color:#25D366;font-size:0.62rem;font-weight:900">✓</span>' : ''}
              </div>`
          } else {
            return `
              <div title="${esc(cn)}" onclick="pcCardColor('${p.id}','${esc(cd.foto||imgPrincipal)}',this)"
                style="width:18px;height:18px;border-radius:50%;background:${cd.hex||'#888'};border:2px solid var(--pc-border-2);cursor:pointer;flex-shrink:0;transition:border-color 0.15s"
                onmouseover="this.style.borderColor='#E91E8C'" onmouseout="if(!this.dataset.sel)this.style.borderColor='var(--pc-border-2)'">
              </div>`
          }
        }).join('')}
        ${coloresList.length > 8 ? `<span style="font-size:0.62rem;color:var(--pc-muted);align-self:center">+${coloresList.length-8}</span>` : ''}
      </div>` : ''}
      <div style="padding:10px 12px;flex:1;display:flex;flex-direction:column">
        <p style="font-size:0.65rem;color:var(--pc-muted);margin:0 0 2px;font-family:monospace">${esc(p.sku_interno||'')}</p>
        <p style="font-size:0.83rem;font-weight:600;color:var(--pc-text-2);margin:0 0 8px;line-height:1.3;flex:1">${esc(p.nombre)}</p>
        <div style="display:flex;justify-content:space-between;align-items:baseline;margin-bottom:8px">
          ${pcEsBF(p.id) ? `<span style="font-size:0.72rem;color:var(--pc-text-3)">Corrida c/u: <strong style="color:#E91E8C">${money(m3)}</strong></span>` : ''}
          ${!pcEsBF(p.id) && m3 ? `<span style="font-size:0.72rem;color:var(--pc-text-3)">3-5: <strong style="color:var(--pc-text)">${money(m3)}</strong></span>` : ''}
          ${!pcEsBF(p.id) && m6 ? `<span style="font-size:0.72rem;color:var(--pc-text-3)">6+: <strong style="color:#E91E8C">${money(m6)}</strong></span>` : ''}
        </div>
        ${window._pcModoCompartir ? `
          <button class="pc-btn" style="width:100%;padding:7px;font-size:0.78rem;background:${seleccionado ? 'rgba(37,211,102,0.15)' : 'var(--pc-bg-elev)'};color:${seleccionado ? '#25D366' : 'var(--pc-text-3)'};border:1.5px solid ${seleccionado ? '#25D366' : 'var(--pc-border-2)'};font-weight:bold;cursor:pointer">
            ${seleccionado ? '✓ Seleccionado' : 'Seleccionar'}
          </button>
        ` : `
          <button onclick="event.stopPropagation();pcAbrirProducto('${p.id}')" class="pc-btn pc-btn-primary" style="width:100%;padding:7px;font-size:0.78rem">
            ${enCarrito > 0 ? `✓ ${enCarrito} par${enCarrito !== 1 ? 'es' : ''} · Editar` : '+ Seleccionar tallas'}
          </button>
        `}
      </div>
    </div>`
}

// ── NOVEDADES ────────────────────────────────────────────────────────────────────────────
const PC_NOV_KEY = 'pc_novedades_visto'
const PCN_CSS = `
.pcn-hero{position:relative;overflow:hidden;border-radius:22px;padding:30px 26px 26px;margin-bottom:22px;color:#fff;background:linear-gradient(135deg,#E91E8C 0%,#b5176f 55%,#7b1450 100%);box-shadow:0 18px 40px rgba(233,30,140,.28)}
.pcn-hero:before{content:'';position:absolute;right:-70px;top:-70px;width:240px;height:240px;border-radius:50%;background:rgba(255,255,255,.12)}
.pcn-hero:after{content:'';position:absolute;left:-50px;bottom:-90px;width:200px;height:200px;border-radius:50%;background:rgba(255,255,255,.08)}
.pcn-hero>*{position:relative;z-index:1}
.pcn-pill{display:inline-flex;align-items:center;gap:6px;background:rgba(255,255,255,.18);border:1px solid rgba(255,255,255,.32);padding:5px 12px;border-radius:100px;font-size:.66rem;font-weight:700;letter-spacing:.14em;text-transform:uppercase}
.pcn-hero h1{margin:12px 0 6px;font-size:clamp(1.9rem,6vw,2.7rem);font-weight:800;letter-spacing:-.02em;line-height:1.05}
.pcn-hero p.pcn-sub{margin:0 0 18px;font-size:.92rem;opacity:.92;max-width:34em;line-height:1.5}
.pcn-stats{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:18px}
.pcn-stat{background:rgba(255,255,255,.16);border:1px solid rgba(255,255,255,.25);border-radius:14px;padding:10px 16px;min-width:92px;backdrop-filter:blur(4px)}
.pcn-stat b{display:block;font-size:1.45rem;font-weight:800;line-height:1.1}
.pcn-stat span{font-size:.66rem;letter-spacing:.06em;text-transform:uppercase;opacity:.85}
.pcn-actions{display:flex;gap:10px;flex-wrap:wrap}
.pcn-btn{border:none;border-radius:100px;padding:11px 20px;font-family:inherit;font-weight:700;font-size:.82rem;cursor:pointer;transition:transform .15s,box-shadow .15s}
.pcn-btn:active{transform:scale(.96)}
.pcn-btn-w{background:#fff;color:#b5176f;box-shadow:0 6px 18px rgba(0,0,0,.18)}
.pcn-btn-g{background:rgba(255,255,255,.16);color:#fff;border:1px solid rgba(255,255,255,.4)}
.pcn-chips{display:flex;gap:8px;overflow-x:auto;padding:2px 2px 12px;scrollbar-width:none;margin-bottom:6px}
.pcn-chips::-webkit-scrollbar{display:none}
.pcn-chip{flex:0 0 auto;border:1px solid var(--pc-border-2);background:var(--pc-card);color:var(--pc-text-3);border-radius:100px;padding:8px 15px;font-family:inherit;font-size:.78rem;font-weight:600;cursor:pointer;white-space:nowrap}
.pcn-chip.on{background:#E91E8C;border-color:#E91E8C;color:#fff}
.pcn-sec{display:flex;align-items:baseline;justify-content:space-between;gap:10px;margin:26px 0 12px}
.pcn-sec h2{margin:0;font-size:1.15rem;font-weight:800;color:var(--pc-text);letter-spacing:-.01em}
.pcn-sec span{font-size:.75rem;color:var(--pc-muted)}
.pcn-rail{display:flex;gap:14px;overflow-x:auto;scroll-snap-type:x mandatory;padding:4px 2px 16px;margin:0 -2px;-webkit-overflow-scrolling:touch;scrollbar-width:none}
.pcn-rail::-webkit-scrollbar{display:none}
.pcn-spot{flex:0 0 min(272px,76vw);scroll-snap-align:start;position:relative;border-radius:20px;overflow:hidden;cursor:pointer;aspect-ratio:3/4.15;background:var(--pc-card);box-shadow:0 12px 30px rgba(0,0,0,.2);transition:transform .25s,box-shadow .25s;animation:pcnIn .55s cubic-bezier(.2,.8,.2,1) both;animation-delay:calc(var(--i,0)*70ms)}
.pcn-spot:hover{transform:translateY(-5px);box-shadow:0 18px 38px rgba(233,30,140,.28)}
.pcn-spot img{width:100%;height:100%;object-fit:cover;object-position:50% 72%;display:block;transition:transform .7s}
.pcn-spot:hover img{transform:scale(1.06)}
.pcn-shade{position:absolute;inset:0;background:linear-gradient(180deg,rgba(0,0,0,0) 42%,rgba(12,6,14,.88) 100%)}
.pcn-badge{position:absolute;top:12px;left:12px;background:#fff;color:#E91E8C;font-size:.62rem;font-weight:800;letter-spacing:.07em;padding:5px 11px;border-radius:100px;text-transform:uppercase;box-shadow:0 4px 12px rgba(0,0,0,.2)}
.pcn-tallas{position:absolute;top:12px;right:12px;background:rgba(15,10,18,.62);color:#fff;font-size:.62rem;font-weight:700;padding:5px 10px;border-radius:100px;backdrop-filter:blur(4px)}
.pcn-info{position:absolute;left:0;right:0;bottom:0;padding:16px;color:#fff}
.pcn-info h3{margin:0 0 4px;font-size:.92rem;font-weight:700;line-height:1.25;text-shadow:0 2px 8px rgba(0,0,0,.5);display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.pcn-dots{display:flex;gap:5px;margin:6px 0 8px}
.pcn-dots i{width:13px;height:13px;border-radius:50%;border:2px solid rgba(255,255,255,.85);display:block}
.pcn-price{display:flex;align-items:baseline;gap:8px;font-size:.72rem;opacity:.95}
.pcn-price strong{font-size:1.2rem;font-weight:800}
.pcn-cta{margin-top:11px;display:flex;align-items:center;justify-content:center;gap:6px;width:100%;background:#E91E8C;color:#fff;border:none;border-radius:100px;padding:10px 14px;font-family:inherit;font-weight:700;font-size:.78rem;cursor:pointer}
.pcn-mini{flex:0 0 min(188px,50vw);aspect-ratio:3/4}
.pcn-mini .pcn-info{padding:12px}
.pcn-mini .pcn-info h3{font-size:.8rem}
.pcn-mini .pcn-price strong{font-size:1rem}
.pcn-strip{margin:0 0 26px}
.pcn-strip-h{display:flex;align-items:center;justify-content:space-between;margin-bottom:10px}
.pcn-strip-h h2{margin:0;font-size:1.05rem;font-weight:800;color:var(--pc-text);display:flex;align-items:center;gap:8px}
.pcn-strip-h h2 em{font-style:normal;background:#E91E8C;color:#fff;font-size:.6rem;font-weight:800;letter-spacing:.08em;padding:3px 8px;border-radius:100px}
.pcn-strip-h button{font-size:.78rem;font-weight:700;color:#E91E8C;cursor:pointer;background:none;border:none;font-family:inherit;padding:4px 2px}
@keyframes pcnIn{from{opacity:0;transform:translateY(16px)}to{opacity:1;transform:none}}
@media(max-width:600px){.pcn-hero{padding:22px 18px 20px}.pcn-hero p.pcn-sub{font-size:.85rem;margin-bottom:14px}.pcn-stats{flex-wrap:nowrap;gap:8px;margin-bottom:14px}.pcn-stat{flex:1;min-width:0;padding:9px 10px}.pcn-stat b{font-size:1.2rem}.pcn-stat span{font-size:.56rem;letter-spacing:.03em}.pcn-actions .pcn-btn{flex:1;padding:11px 10px;font-size:.76rem}}
@media (prefers-reduced-motion:reduce){.pcn-spot{animation:none}.pcn-spot img{transition:none}}
`

// Existencias totales de un modelo (suma de sus variantes activas); si el inventario no cargó, no se filtra por stock.
function pcStockModelo(p) {
  if (!Array.isArray(pc.inventario) || !pc.inventario.length) return 1
  const ids = new Set((pc.variantes || []).filter(v => v.producto_id === p.id && v.activa !== false).map(v => v.id))
  return pc.inventario.reduce((s, i) => s + (ids.has(i.variante_id) ? (parseFloat(i.cantidad) || 0) : 0), 0)
}

// Modelos nuevos: con foto, con existencias y dados de alta en los últimos `dias` días (más recientes primero)
function pcNovedades(dias) {
  const lim = Date.now() - dias * 86400000
  return (pc.productos || [])
    .filter(p => (p.imagen_principal || '').trim() && p.created_at && new Date(p.created_at).getTime() >= lim && pcStockModelo(p) > 0)
    .sort((a, b) => new Date(b.created_at) - new Date(a.created_at))
}

const pcEdadDias = (p) => Math.floor((Date.now() - new Date(p.created_at).getTime()) / 86400000)
const pcEdadTxt = (p) => { const d = pcEdadDias(p); return d <= 0 ? 'Nuevo · hoy' : d === 1 ? 'Nuevo · ayer' : `Nuevo · hace ${d} días` }

const pcEdadCorto = (p) => { const d = pcEdadDias(p); return d <= 0 ? 'Hoy' : d === 1 ? 'Ayer' : `Hace ${d} d` }

function pcTallasDisp(p) {
  const ids = new Map((pc.variantes || []).filter(v => v.producto_id === p.id && v.activa !== false).map(v => [v.id, v.talla]))
  const tallas = new Set()
  ;(pc.inventario || []).forEach(i => { if (ids.has(i.variante_id) && (parseFloat(i.cantidad) || 0) > 0) tallas.add(ids.get(i.variante_id)) })
  const nums = [...tallas].map(t => parseFloat(t)).filter(n => !isNaN(n)).sort((a, b) => a - b)
  return nums.length ? (nums[0] === nums[nums.length - 1] ? `T${nums[0]}` : `T${nums[0]}–${nums[nums.length - 1]}`) : ''
}

function pcNovTarjeta(p, i, mini) {
  const vars = (pc.variantes || []).filter(v => v.producto_id === p.id && v.activa !== false)
  const colores = []
  vars.forEach(v => { if (v.color && !colores.some(c => c.n === v.color)) colores.push({ n: v.color, h: v.color_hex || '#888' }) })
  const m3 = precioM3(p), m6 = precioM6(p)
  const tallas = pcTallasDisp(p)
  return `
    <div class="pcn-spot${mini ? ' pcn-mini' : ''}" style="--i:${i}" onclick="pcAbrirProducto('${p.id}')">
      <img src="${esc(zmImg(p.imagen_principal, 300))}" alt="${esc(p.nombre)}" loading="lazy">
      <div class="pcn-shade"></div>
      <span class="pcn-badge">${mini ? pcEdadCorto(p) : pcEdadTxt(p)}</span>
      ${tallas ? `<span class="pcn-tallas">${tallas}</span>` : ''}
      <div class="pcn-info">
        <h3>${esc(p.nombre)}</h3>
        ${colores.length ? `<div class="pcn-dots">${colores.slice(0, 6).map(c => `<i title="${esc(c.n)}" style="background:${esc(c.h)}"></i>`).join('')}${colores.length > 6 ? `<span style="font-size:.62rem;opacity:.85;align-self:center">+${colores.length - 6}</span>` : ''}</div>` : ''}
        <div class="pcn-price"><span>6+ pares</span><strong>${money(m6)}</strong>${m3 && !mini ? `<span>· 3-5: ${money(m3)}</span>` : ''}</div>
        ${mini ? '' : '<button class="pcn-cta" onclick="event.stopPropagation();pcAbrirProducto(\'' + p.id + '\')">Armar mi corrida →</button>'}
      </div>
    </div>`
}

// Cuántos modelos nuevos no ha visto esta clienta (desde su última visita a Novedades; la primera vez cuenta la última semana)
function pcNovSinVer() {
  let ultima = 0
  try { ultima = parseInt(localStorage.getItem(PC_NOV_KEY) || '0') || 0 } catch {}
  if (!ultima) ultima = Date.now() - 7 * 86400000
  return pcNovedades(30).filter(p => new Date(p.created_at).getTime() > ultima).length
}

function pcActualizarBadgeNov() {
  const n = pc.tab === 'novedades' ? 0 : pcNovSinVer()
  ;['pc-nov-badge', 'pc-bn-nov-badge'].forEach(id => {
    const b = document.getElementById(id)
    if (!b) return
    b.textContent = n > 9 ? '9+' : String(n)
    b.style.display = n > 0 ? (id === 'pc-bn-nov-badge' ? 'flex' : 'inline-block') : 'none'
  })
}

// Franja "Recién llegados" para el Inicio
function pcNovStripHTML() {
  try {
    const lista = pcNovedades(30).slice(0, 6)
    if (!lista.length) return ''
    return `<style>${PCN_CSS}</style>
    <div class="pcn-strip">
      <div class="pcn-strip-h">
        <h2>Recién llegados <em>NUEVO</em></h2>
        <button onclick="pcIrA('novedades')">Ver todas →</button>
      </div>
      <div class="pcn-rail">${lista.map((p, i) => pcNovTarjeta(p, i, true)).join('')}</div>
    </div>`
  } catch (e) { return '' }
}

function renderNovedades(el) {
  el = el || document.getElementById('pc-content')
  if (!el) return
  let todas = pcNovedades(30)
  let sinFecha = false
  if (!todas.length) { todas = pcNovedades(365).slice(0, 12); sinFecha = true }   // si no hay nada en 30 días, se muestran los últimos agregados
  const semana = todas.filter(p => pcEdadDias(p) <= 7).length
  const cats = [...new Set(todas.map(p => p.categoria).filter(Boolean))]
  const filtro = cats.includes(pc.novCat) ? pc.novCat : ''
  const lista = filtro ? todas.filter(p => p.categoria === filtro) : todas
  const destacados = lista.slice(0, 5)
  const resto = lista.slice(5)
  const grupos = [
    ['Esta semana', resto.filter(p => pcEdadDias(p) <= 7)],
    ['Hace 1 a 2 semanas', resto.filter(p => pcEdadDias(p) > 7 && pcEdadDias(p) <= 14)],
    [sinFecha ? 'Agregados antes' : 'Este mes', resto.filter(p => pcEdadDias(p) > 14)],
  ].filter(([, arr]) => arr.length)

  el.innerHTML = `
    <style>${PCN_CSS}</style>
    <div class="pcn-hero">
      <span class="pcn-pill">✨ Recién llegados</span>
      <h1>Novedades</h1>
      <p class="pcn-sub">${sinFecha
        ? 'Los últimos modelos que agregamos al catálogo. Arma tu corrida antes de que se agoten las tallas.'
        : 'Los modelos más nuevos de la fábrica, directo a tu portal. Arma tu corrida antes de que se agoten las tallas.'}</p>
      <div class="pcn-stats">
        <div class="pcn-stat"><b>${semana}</b><span>Esta semana</span></div>
        <div class="pcn-stat"><b>${todas.length}</b><span>${sinFecha ? 'Últimos modelos' : 'Últimos 30 días'}</span></div>
        <div class="pcn-stat"><b>${cats.length}</b><span>Categorías</span></div>
      </div>
      <div class="pcn-actions">
        <button class="pcn-btn pcn-btn-w" onclick="pcCompartirNovedades()">📲 Compartir novedades</button>
        <button class="pcn-btn pcn-btn-g" onclick="pcIrA('carrito')">🛒 Ver mi carrito</button>
      </div>
    </div>

    ${cats.length > 1 ? `<div class="pcn-chips">
      <button class="pcn-chip${!filtro ? ' on' : ''}" onclick="pcNovCat('')">Todas · ${todas.length}</button>
      ${cats.map(c => `<button class="pcn-chip${filtro === c ? ' on' : ''}" onclick="pcNovCat('${esc(c)}')">${esc(c.charAt(0).toUpperCase() + c.slice(1))} · ${todas.filter(p => p.categoria === c).length}</button>`).join('')}
    </div>` : ''}

    ${destacados.length ? `
    <div class="pcn-sec"><h2>Lo más nuevo</h2><span>Desliza →</span></div>
    <div class="pcn-rail">${destacados.map((p, i) => pcNovTarjeta(p, i, false)).join('')}</div>` : ''}

    ${grupos.map(([titulo, arr]) => `
      <div class="pcn-sec"><h2>${titulo}</h2><span>${arr.length} modelo${arr.length !== 1 ? 's' : ''}</span></div>
      <div class="pc-prod-grid">${arr.map(p => pcProductoCard(p)).join('')}</div>`).join('')}

    <div style="text-align:center;margin:30px 0 10px">
      <button class="pc-btn pc-btn-secondary" onclick="pcFiltrarCat('');pcIrA('catalogo')" style="padding:11px 22px">Ver todo el catálogo →</button>
    </div>
  `
  try { localStorage.setItem(PC_NOV_KEY, String(Date.now())) } catch {}
  pcActualizarBadgeNov()
}

window.pcNovCat = (c) => { pc.novCat = c; renderNovedades() }

// Compartir novedades: abre Productos en modo compartir con todos los modelos nuevos ya seleccionados (solo fotos de portada, sin precios)
window.pcCompartirNovedades = () => {
  const lista = pcNovedades(30).length ? pcNovedades(30) : pcNovedades(365).slice(0, 12)
  const sel = []
  lista.forEach(p => {
    const colores = [...new Set((pc.variantes || []).filter(v => v.producto_id === p.id).map(v => v.color).filter(Boolean))]
    if (colores.length) colores.slice(0, 1).forEach(c => sel.push(`${p.id}::${c}`))   // una foto por modelo
    else sel.push(`${p.id}::default`)
  })
  window._pcModoCompartir = true
  window._pcCompartirSeleccion = sel
  pc.filtroNuevos = true
  pc.filtroCat = ''
  pcIrA('catalogo')
}

window.pcCardColor = function(prodId, fotoUrl, swatchEl) {
  const img = document.getElementById('pc-card-img-' + prodId)
  if (img && fotoUrl) {
    img.style.opacity = '0.5'
    img.src = zmImg(fotoUrl, 400)
    img.onload = () => { img.style.opacity = '1' }
  }
  // Marcar swatch activo
  swatchEl.closest('[onclick*="stopPropagation"]')?.querySelectorAll('div[data-sel]').forEach(d => {
    delete d.dataset.sel; d.style.borderColor = 'var(--pc-border-2)'
  })
  swatchEl.dataset.sel = '1'
  swatchEl.style.borderColor = '#E91E8C'
}

window.pcToggleCompartir = function(prodId) {
  const row = document.getElementById('pc-compartir-' + prodId)
  if (!row) return
  row.style.display = row.style.display === 'none' ? 'flex' : 'none'
}

window.pcCompartirProducto = function(prodId, medio) {
  _pcEvt('compartir_producto', { medio })
  const p = pc.productos.find(x => x.id === prodId)
  if (!p) return
  const link = `https://zapatillasmay.mx/producto/${encodeURIComponent(p.sku_interno || p.id)}`
  // Con precio al público (nunca el de mayoreo). El link solo se agrega con el precio sugerido, porque la página muestra ese precio.
  const mensaje = `¡Mira este modelo! ${p.nombre} 👠\n💰 ${money(pcPrecioPublico(p))}` + (pcMargen().modo === 'sugerido' ? `\n${link}` : '')
  if (medio === 'whatsapp') {
    window.open(`https://wa.me/?text=${encodeURIComponent(mensaje)}`, '_blank')
  } else if (medio === 'facebook') {
    window.open(`https://www.facebook.com/sharer/sharer.php?u=${encodeURIComponent(link)}`, '_blank')
  } else if (medio === 'copiar') {
    navigator.clipboard?.writeText(link).then(() => pcMostrarExito('🔗 Link copiado')).catch(() => pcMostrarExito(link))
  }
}

// Traduce los códigos guardados en tipo_tacon/horma (valores de <select> del
// alta de producto) a una etiqueta legible para el cliente.
function pcEtiquetaTipoTacon(v) {
  return { aguja: 'Aguja', bloque: 'Bloque', cuna: 'Cuña', plataforma: 'Plataforma', sin_tacon: 'Sin tacón' }[v] || v
}
function pcEtiquetaHorma(v) {
  return { normal: 'Normal', reducida: 'Reducida (corre chico)', amplia: 'Amplia (corre grande)' }[v] || v
}

// ── Modal de producto: port del POS (misma lógica, datos de pc.*) ──────────────
window.pcAbrirProducto = function(prodId) {
  if (window._zmPushBack) window._zmPushBack(() => {
    document.getElementById('pc-modal')?.remove()
    try { localStorage.removeItem('pc_active_product_id_admin') } catch {}
  })
  const prev = document.getElementById('pc-modal')
  if (prev) prev.remove()
  try { localStorage.setItem('pc_active_product_id_admin', prodId) } catch {}

  const p = pc.productos.find(x => x.id === prodId)
  if (!p) return

  const varsProd = pc.variantes.filter(v => v.producto_id === prodId)
  const colores = [...new Set(varsProd.map(v => v.color).filter(Boolean))]

  const pMay3    = precioM3(p)
  const pMay6    = precioM6(p)
  const pCorr    = precioCorrida(p)
  const fmtP = n => '$' + Math.round(n).toLocaleString('es-MX')
  const pcPub = pcPrecioPublico(p)

  window._pcBuffer  = {}
  window._pcModo    = 'variado'
  window._pcColores = colores
  window._pcCorridaCantidades = {}

  const modal = document.createElement('div')
  modal.id = 'pc-modal'
  modal.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.8);z-index:9999;display:flex;align-items:center;justify-content:center;padding:1rem'

  modal.innerHTML = `
    <div style="background:var(--pc-card);border:1px solid var(--pc-border-2);border-radius:16px;max-width:640px;width:100%;height:90vh;display:flex;flex-direction:column;overflow:hidden">

      <!-- Header: foto + nombre + precios -->
      <div style="padding:1.25rem 1.5rem 0.85rem;border-bottom:1px solid var(--pc-border-2);flex-shrink:0">
        <div style="display:flex;align-items:flex-start;gap:12px">
          <img id="pc-modal-img" src="${esc(zmImg(p.imagen_principal||'', 128))}" data-orig="${esc(p.imagen_principal||'')}" onclick="abrirLightboxPC(this.dataset.orig || this.src, null, '${esc(String(p.nombre || '').split(' ')[0])}')"
            style="width:64px;height:64px;object-fit:cover;border-radius:10px;flex-shrink:0;cursor:zoom-in;background:var(--pc-bg-elev)">
          <div style="flex:1;min-width:0">
            <p style="font-size:0.65rem;font-family:monospace;color:var(--pc-muted);margin:0 0 2px">${esc(p.sku_interno||'')}</p>
            <p style="font-weight:700;font-size:0.95rem;line-height:1.25;color:var(--pc-text);margin:0">${esc(p.nombre)}</p>
          </div>
          <div style="display:flex;flex-direction:column;align-items:center;gap:6px;flex-shrink:0">
            <button onclick="history.back()" style="background:none;border:none;font-size:1.5rem;cursor:pointer;color:var(--pc-muted);line-height:1">✕</button>
            <button onclick="pcToggleCompartir('${prodId}')" title="Compartir con tus clientes" style="background:none;border:none;font-size:1.1rem;cursor:pointer;color:var(--pc-muted);line-height:1;padding:2px">↗️</button>
          </div>
        </div>
        <div id="pc-compartir-${prodId}" style="display:none;gap:8px;margin-top:8px;padding:8px 0 2px;border-top:1px solid var(--pc-border-2)">
          <button onclick="pcCompartirProducto('${prodId}','whatsapp')" style="flex:1;display:flex;align-items:center;justify-content:center;gap:6px;background:#25D366;color:white;border:none;border-radius:8px;padding:8px;font-size:0.78rem;font-weight:600;cursor:pointer;font-family:inherit">💬 WhatsApp</button>
          <button onclick="pcCompartirProducto('${prodId}','facebook')" style="flex:1;display:flex;align-items:center;justify-content:center;gap:6px;background:#1877F2;color:white;border:none;border-radius:8px;padding:8px;font-size:0.78rem;font-weight:600;cursor:pointer;font-family:inherit">👍 Facebook</button>
          <button onclick="pcCompartirProducto('${prodId}','copiar')" style="flex:0 0 auto;background:var(--pc-bg);border:1px solid var(--pc-border-2);color:var(--pc-text-2);border-radius:8px;padding:8px 12px;font-size:0.78rem;cursor:pointer;font-family:inherit">🔗</button>
        </div>
        <div style="display:flex;gap:6px;margin-top:10px">
          <div style="flex:1;background:var(--pc-bg);border:1px solid var(--pc-border-2);border-radius:9px;padding:6px 4px;text-align:center">
            <p style="font-size:0.6rem;color:var(--pc-muted);font-weight:700;text-transform:uppercase;margin:0 0 2px">Variado 3-5</p>
            <p style="font-size:0.92rem;font-weight:800;color:var(--pc-text);margin:0">${fmtP(pMay3)}</p>
          </div>
          <div style="flex:1;background:var(--pc-bg);border:1px solid var(--pc-border-2);border-radius:9px;padding:6px 4px;text-align:center">
            <p style="font-size:0.6rem;color:var(--pc-muted);font-weight:700;text-transform:uppercase;margin:0 0 2px">Variado 6+</p>
            <p style="font-size:0.92rem;font-weight:800;color:#E91E8C;margin:0">${fmtP(pMay6)}</p>
          </div>
          <div id="pc-tier-corr-container" style="flex:1"></div>
        </div>
        <div style="margin-top:8px;background:var(--pc-bg);border:1px dashed var(--pc-border-2);border-radius:9px;padding:7px 10px;font-size:0.72rem;color:var(--pc-text-3);display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap">
          <span>💰 Véndelo a <strong style="color:var(--pc-text)">${fmtP(pcPub)}</strong>${pcMargen().modo === 'porcentaje' ? ` <span style="color:var(--pc-muted)">(+${pcMargen().pct}% sobre tu costo)</span>` : ''}</span>
          <span>Ganas <strong style="color:${pcPub - pMay3 > 0 ? '#10b981' : '#ef4444'}">${fmtP(pcPub - pMay3)}</strong> (3-5) · <strong style="color:${pcPub - pMay6 > 0 ? '#10b981' : '#ef4444'}">${fmtP(pcPub - pMay6)}</strong> (6+)</span>
        </div>
        <!-- Strip de fotos por color -->
        <div id="pc-modal-foto-strip" style="display:none;gap:6px;flex-wrap:nowrap;overflow-x:auto;padding:8px 0 0;-webkit-overflow-scrolling:touch"></div>
      </div>

      <!-- Scroll area: tabs + colores + tallas -->
      <div id="pc-modal-scroll" style="flex:1;min-height:0;overflow-y:auto;-webkit-overflow-scrolling:touch">

        <div id="pc-mode-tabs-container"></div>

        <!-- Selector de colores -->
        <div style="padding:1rem 1.5rem;border-bottom:1px solid var(--pc-border)">
          <p style="font-size:0.7rem;color:var(--pc-muted);font-weight:700;margin-bottom:8px;text-transform:uppercase;letter-spacing:0.08em">Selecciona color</p>
          <div style="display:flex;gap:8px;flex-wrap:wrap">
            ${colores.map(color => {
              const varsColor = varsProd.filter(v => v.color === color)
              const fotoColor = varsColor.map(x => x.foto_url).find(Boolean)
              const hex = varsColor[0]?.color_hex || '#888'
              const totalStock = varsColor.reduce((sum, v) => {
                return sum + pc.inventario.filter(i => i.variante_id === v.id).reduce((s, i) => s + (i.cantidad || 0), 0)
              }, 0)
              const swatch = fotoColor
                ? `<img src="${esc(zmImg(fotoColor, 128))}" style="width:46px;height:46px;object-fit:cover;border-radius:8px;border:1px solid var(--pc-border-2)">`
                : `<div style="width:46px;height:46px;border-radius:8px;background:${hex};border:1px solid var(--pc-border-2)"></div>`
              return `
                <div onclick="pcSeleccionarColor('${prodId}','${esc(color)}')"
                     id="pc-color-btn-${esc(color.replace(/\s/g,'_'))}"
                     style="display:flex;flex-direction:column;align-items:center;gap:4px;cursor:pointer;padding:6px;border-radius:10px;border:2px solid ${totalStock===0?'var(--pc-border)':'var(--pc-border-2)'};opacity:${totalStock===0?'0.4':'1'};width:74px;transition:border-color 0.15s">
                  ${swatch}
                  <span style="font-size:0.6rem;color:var(--pc-text-4);text-align:center;line-height:1.1;height:2.2em;overflow:hidden">${esc(color)}</span>
                  <span id="pc-color-badge-${esc(color.replace(/\s/g,'_'))}" style="font-size:0.6rem;color:#E91E8C;font-weight:700;display:none"></span>
                </div>`
            }).join('')}
          </div>
        </div>

        <!-- Panel de tallas (se rellena al seleccionar color) -->
        <div id="pc-tallas-panel" style="padding:1rem 1.5rem;border-bottom:1px solid var(--pc-border)">
          <p style="color:var(--pc-muted);font-size:0.85rem">← Selecciona un color para ver las tallas</p>
        </div>

        ${(p.descripcion || p.material || p.material_suela || p.forro || p.tipo_tacon || p.altura_tacon || p.horma) ? `
        <div style="padding:1rem 1.5rem">
          ${p.descripcion ? `
          <p style="font-size:0.7rem;color:var(--pc-muted);font-weight:700;margin:0 0 8px;text-transform:uppercase;letter-spacing:0.08em">Descripción</p>
          <p style="font-size:0.85rem;color:var(--pc-text-2);line-height:1.6;margin:0 0 16px">${esc(p.descripcion)}</p>` : ''}
          ${(p.material || p.material_suela || p.forro || p.tipo_tacon || p.altura_tacon || p.horma) ? `
          <p style="font-size:0.7rem;color:var(--pc-muted);font-weight:700;margin:0 0 8px;text-transform:uppercase;letter-spacing:0.08em">Detalles del producto</p>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
            ${p.material ? `<div><p style="font-size:0.65rem;color:var(--pc-muted);margin:0 0 2px;text-transform:uppercase">Material</p><p style="font-size:0.82rem;color:var(--pc-text);margin:0;text-transform:uppercase">${esc(p.material)}</p></div>` : ''}
            ${p.material_suela ? `<div><p style="font-size:0.65rem;color:var(--pc-muted);margin:0 0 2px;text-transform:uppercase">Suela</p><p style="font-size:0.82rem;color:var(--pc-text);margin:0;text-transform:uppercase">${esc(p.material_suela)}</p></div>` : ''}
            ${p.forro ? `<div><p style="font-size:0.65rem;color:var(--pc-muted);margin:0 0 2px;text-transform:uppercase">Forro</p><p style="font-size:0.82rem;color:var(--pc-text);margin:0;text-transform:uppercase">${esc(p.forro)}</p></div>` : ''}
            ${p.altura_tacon ? `<div><p style="font-size:0.65rem;color:var(--pc-muted);margin:0 0 2px;text-transform:uppercase">Tamaño de tacón</p><p style="font-size:0.82rem;color:var(--pc-text);margin:0">${esc(p.altura_tacon)} cm</p></div>` : ''}
            ${p.tipo_tacon ? `<div><p style="font-size:0.65rem;color:var(--pc-muted);margin:0 0 2px;text-transform:uppercase">Tipo de tacón</p><p style="font-size:0.82rem;color:var(--pc-text);margin:0;text-transform:uppercase">${esc(pcEtiquetaTipoTacon(p.tipo_tacon))}</p></div>` : ''}
            ${p.horma ? `<div><p style="font-size:0.65rem;color:var(--pc-muted);margin:0 0 2px;text-transform:uppercase">Horma</p><p style="font-size:0.82rem;color:var(--pc-text);margin:0;text-transform:uppercase">${esc(pcEtiquetaHorma(p.horma))}</p></div>` : ''}
          </div>` : ''}
        </div>` : ''}

      </div><!-- /scroll -->

      <!-- Resumen selección -->
      <div id="pc-modal-resumen" style="padding:0.75rem 1.5rem;border-bottom:1px solid var(--pc-border);display:none;flex-shrink:0"></div>

      <!-- Footer: botón confirmar -->
      <div id="pc-modal-footer" style="padding:1rem 1.5rem;display:flex;flex-direction:column;gap:8px;flex-shrink:0;border-top:1px solid var(--pc-border-2)">
        <button onclick="pcConfirmarModal('${prodId}')" id="pc-btn-confirmar" disabled
          style="width:100%;padding:14px;background:#E91E8C;color:white;border:none;border-radius:10px;font-family:inherit;font-size:1rem;font-weight:700;cursor:pointer;opacity:0.5">
          Selecciona al menos una talla
        </button>
        <button onclick="history.back(); setTimeout(() => pcIrA('carrito'), 50)"
          style="width:100%;padding:10px;background:transparent;color:var(--pc-muted);border:1px solid var(--pc-border-2);border-radius:10px;font-family:inherit;font-size:0.82rem;cursor:pointer">
          Ver pedido actual →
        </button>
      </div>
    </div>`

  document.body.appendChild(modal)
  modal.addEventListener('click', e => { if (e.target === modal) history.back() })
  window._pcSeleccion = { prodId, color: null }
  window._pcCorridaM = 1

  // Auto-seleccionar primer color
  if (colores.length) pcSeleccionarColor(prodId, colores[0])
}

// ── Helpers del modal de producto (port del POS) ──────────────────────────────

window.pcActualizarTabsModal = (prodId, color) => {
  const p = pc.productos.find(x => x.id === prodId)
  if (!p) return

  const container = document.getElementById('pc-mode-tabs-container')
  const tierContainer = document.getElementById('pc-tier-corr-container')

  const maxM = pcMaxCorridasDisponibles(prodId, color)
  const disponible = maxM >= 1

  if (tierContainer) {
    if (disponible && p.corrida_activa) {
      const pCorr = precioCorrida(p)
      const fmtP = n => '$' + Math.round(n).toLocaleString('es-MX')
      tierContainer.innerHTML = `
        <div style="flex:1;background:rgba(107,27,154,0.1);border:1px solid rgba(107,27,154,0.3);border-radius:9px;padding:6px 4px;text-align:center">
          <p style="font-size:0.6rem;color:var(--pc-purple);font-weight:700;text-transform:uppercase;margin:0 0 2px">Corrida c/u</p>
          <p style="font-size:0.92rem;font-weight:800;color:var(--pc-purple);margin:0">${fmtP(pCorr)}</p>
        </div>`
    } else {
      tierContainer.innerHTML = ''
    }
  }

  if (container) {
    if (p.corrida_activa && disponible) {
      const modo = window._pcModo || 'variado'
      container.innerHTML = `
        <div style="padding:12px 1.5rem 0">
          <div style="display:flex;gap:4px;background:var(--pc-bg-elev);border-radius:12px;padding:4px">
            <button id="pc-modo-variado" onclick="pcCambiarModo('${prodId}','variado')"
              style="flex:1;padding:8px;border:none;border-radius:9px;cursor:pointer;font-family:inherit;font-size:0.82rem;font-weight:700;background:${modo==='variado'?'#E91E8C':'transparent'};color:${modo==='variado'?'white':'var(--pc-muted)'};transition:all 0.15s">
              🧺 Variado
            </button>
            <button id="pc-modo-corrida" onclick="pcCambiarModo('${prodId}','corrida')"
              style="flex:1;padding:8px;border:none;border-radius:9px;cursor:pointer;font-family:inherit;font-size:0.82rem;font-weight:700;background:${modo==='corrida'?'#6a1b9a':'transparent'};color:${modo==='corrida'?'white':'var(--pc-purple)'};transition:all 0.15s">
              📦 Corrida
            </button>
          </div>
          <p id="pc-modo-hint" style="font-size:0.72rem;color:var(--pc-muted);margin:6px 0 0;line-height:1.4">
            ${modo === 'corrida' 
              ? 'Corrida completa: varias tallas del mismo color a precio de corrida. Ajusta la cantidad arriba.' 
              : 'Elige tallas sueltas — precio ajusta según total de pares en tu pedido.'}
          </p>
        </div>`
    } else {
      window._pcModo = 'variado'
      container.innerHTML = ''
    }
  }
}

window.pcCambiarModo = (prodId, modo) => {
  window._pcModo = modo
  const colorActivo = window._pcSeleccion?.color || (window._pcColores && window._pcColores[0])
  pcActualizarTabsModal(prodId, colorActivo)

  const footer = document.getElementById('pc-modal-footer')

  if (modo === 'corrida') {
    if (footer) footer.innerHTML = `
      <button onclick="pcConfirmarCorrida('${prodId}')" id="pc-btn-confirmar-corrida" disabled
        style="width:100%;padding:14px;background:#6a1b9a;color:white;border:none;border-radius:10px;font-family:inherit;font-size:1rem;font-weight:700;cursor:pointer;opacity:0.5">
        Agrega corridas
      </button>`
    if (colorActivo) { 
      _pcHighlightColor(colorActivo,'#6a1b9a','rgba(107,27,154,0.12)')
      pcRenderCorridaTallas(prodId, colorActivo)
      window._pcSeleccion.color = colorActivo 
    }
  } else {
    if (footer) footer.innerHTML = `
      <button onclick="pcConfirmarModal('${prodId}')" id="pc-btn-confirmar" disabled
        style="width:100%;padding:14px;background:#E91E8C;color:white;border:none;border-radius:10px;font-family:inherit;font-size:1rem;font-weight:700;cursor:pointer;opacity:0.5">
        Selecciona al menos una talla
      </button>`
    if (window._pcColores) {
      window._pcColores.forEach(c => {
        pcActualizarBadgeColor(prodId, c)
      })
    }
    if (colorActivo) pcSeleccionarColor(prodId, colorActivo)
  }
}

function _pcHighlightColor(color, border, bg) {
  document.querySelectorAll('[id^="pc-color-btn-"]').forEach(el => { el.style.borderColor='var(--pc-border-2)'; el.style.background='transparent' })
  const el = document.getElementById('pc-color-btn-' + color.replace(/\s/g,'_'))
  if (el) { el.style.borderColor = border; el.style.background = bg }
}

window.pcSeleccionarColor = (prodId, color) => {
  pcActualizarTabsModal(prodId, color)

  const p = pc.productos.find(x => x.id === prodId)
  const varsProd = pc.variantes.filter(v => v.producto_id === prodId)
  const varsColor = varsProd.filter(v => v.color === color)
    .sort((a, b) => TALLAS_ORDEN.indexOf(a.talla) - TALLAS_ORDEN.indexOf(b.talla))

  // Cambiar foto principal y strip de miniaturas
  const todasFotos = []
  varsColor.forEach(v => {
    const imgs = Array.isArray(v.imagenes) && v.imagenes.length ? v.imagenes : (v.foto_url ? [v.foto_url] : [])
    imgs.forEach(u => { if (u && !todasFotos.includes(u)) todasFotos.push(u) })
  })
  const fotoColor = todasFotos[0] || null
  const modalImg = document.getElementById('pc-modal-img')
  if (modalImg && fotoColor) { modalImg.dataset.orig = fotoColor; modalImg.src = zmImg(fotoColor, 128) }
  // Strip de miniaturas
  const strip = document.getElementById('pc-modal-foto-strip')
  if (strip) {
    if (todasFotos.length <= 1) {
      strip.style.display = 'none'
    } else {
      strip.style.display = 'flex'
      window._pcFotosColorActual = todasFotos
      const modelCode = p ? String(p.nombre || '').split(' ')[0] : ''
      strip.innerHTML = todasFotos.map((u, i) => `
        <img src="${esc(zmImg(u, 128))}" data-orig="${esc(u)}" onclick="var m=document.getElementById('pc-modal-img');m.dataset.orig='${esc(u)}';m.src=pcImg('${esc(u)}',128);document.querySelectorAll('#pc-modal-foto-strip img').forEach(el=>el.style.outline='none');this.style.outline='2px solid #E91E8C';abrirLightboxPC('${esc(u)}',window._pcFotosColorActual,'${esc(modelCode)}')"
          style="width:52px;height:52px;object-fit:cover;border-radius:8px;cursor:pointer;flex-shrink:0;outline:${i===0?'2px solid #E91E8C':'none'}">
      `).join('')
    }
  }

  if (window._pcModo === 'corrida') {
    window._pcSeleccion.color = color
    _pcHighlightColor(color, '#6a1b9a', 'rgba(107,27,154,0.12)')
    pcRenderCorridaTallas(prodId, color)
  } else {
    // Guardar buffer del color anterior
    if (window._pcSeleccion && window._pcSeleccion.color && window._pcSeleccion.color !== color) {
      pcGuardarBufferColor(prodId, window._pcSeleccion.color)
    }
    _pcHighlightColor(color, '#E91E8C', 'rgba(233,30,140,0.08)')
    window._pcSeleccion.color = color

    const bufferColor = window._pcBuffer[color] || {}
    const panel = document.getElementById('pc-tallas-panel')
    if (panel) {
      panel.innerHTML = `
        <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px">
          <p style="font-size:0.75rem;color:var(--pc-muted);font-weight:600;margin:0;text-transform:uppercase">Tallas — ${esc(color)}</p>
          <p style="font-size:0.7rem;color:var(--pc-muted-2);margin:0">Toca para agregar</p>
        </div>
        <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(80px,1fr));gap:10px">
          ${varsColor.map(v => {
            const stock = pc.inventario.filter(i => i.variante_id === v.id).reduce((s, i) => s + (i.cantidad||0), 0)
            const qty = bufferColor[v.id] || 0
            return `
              <div style="position:relative">
                <button id="pc-chip-talla-${v.id}"
                  onclick="pcTallaTap('${v.id}','${prodId}','${esc(color)}',${stock})"
                  ${stock===0?'disabled':''}
                  style="width:100%;min-height:62px;border:2px solid ${qty>0?'#E91E8C':'var(--pc-border-2)'};background:${qty>0?'rgba(233,30,140,0.12)':'var(--pc-bg)'};border-radius:12px;cursor:${stock===0?'not-allowed':'pointer'};display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;font-family:inherit;padding:8px 4px;${stock===0?'opacity:0.4':''}">
                  <span style="font-size:1rem;font-weight:800;color:${stock===0?'var(--pc-muted-2)':'var(--pc-text)'}">${esc(v.talla)}</span>
                  <span style="font-size:0.62rem;color:${stock===0?'var(--pc-muted-2)':'var(--pc-green)'}">${stock===0?'Agotado':'Disponible'}</span>
                </button>
                ${stock===0 ? `<button onclick="pcAvisameStock('${v.id}',this)" title="Avísame cuando haya stock" style="position:absolute;top:-7px;left:-7px;background:var(--pc-card);border:1.5px solid var(--pc-border-2);color:var(--pc-muted);border-radius:100px;width:24px;height:24px;display:flex;align-items:center;justify-content:center;font-size:0.8rem;cursor:pointer;padding:0">🔔</button>` : ''}
                <span id="pc-chipbadge-${v.id}" style="position:absolute;top:-7px;right:-7px;background:#E91E8C;color:#fff;border-radius:100px;min-width:22px;height:22px;display:${qty>0?'flex':'none'};align-items:center;justify-content:center;font-size:0.75rem;font-weight:800;padding:0 5px;pointer-events:none">${qty}</span>
                <button id="pc-chipmenos-${v.id}"
                  onclick="pcTallaMenos('${v.id}','${prodId}','${esc(color)}')"
                  style="position:absolute;bottom:-8px;left:50%;transform:translateX(-50%);background:var(--pc-bg);border:1.5px solid #E91E8C;color:#E91E8C;border-radius:100px;width:26px;height:26px;display:${qty>0?'flex':'none'};align-items:center;justify-content:center;font-size:1.1rem;font-weight:800;cursor:pointer;line-height:1;touch-action:manipulation">−</button>
                <input type="hidden" id="pc-qty-modal-${v.id}" value="${qty}">
              </div>`
          }).join('')}
        </div>`
    }
  }
}

window.pcTallaTap = (varId, prodId, color, max) => {
  const input = document.getElementById('pc-qty-modal-' + varId)
  if (!input) return
  const nueva = Math.min(max, (parseInt(input.value)||0) + 1)
  input.value = nueva
  _pcPintarChipTalla(varId, nueva)
  pcActualizarBadgeColor(prodId, color)
}
window.pcAvisameStock = async (varId, btnEl) => {
  if (!pc.sesion?.cliente_id) return
  if (btnEl) { btnEl.disabled = true; btnEl.textContent = '⏳' }
  try {
    const res = await fetch(`${PC_API}/inventario/avisame`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ variante_id: varId, cliente_id: pc.sesion.cliente_id })
    })
    if (btnEl) {
      if (res.ok) { btnEl.textContent = '✅'; btnEl.title = 'Te avisaremos cuando haya stock' }
      else { btnEl.textContent = '🔔'; btnEl.disabled = false }
    }
  } catch (e) {
    if (btnEl) { btnEl.textContent = '🔔'; btnEl.disabled = false }
  }
}

window.pcTallaMenos = (varId, prodId, color) => {
  const input = document.getElementById('pc-qty-modal-' + varId)
  if (!input) return
  const nueva = Math.max(0, (parseInt(input.value)||0) - 1)
  input.value = nueva
  _pcPintarChipTalla(varId, nueva)
  pcActualizarBadgeColor(prodId, color)
}
function _pcPintarChipTalla(varId, val) {
  const chip = document.getElementById('pc-chip-talla-' + varId)
  if (chip) { chip.style.borderColor = val>0?'#E91E8C':'var(--pc-border-2)'; chip.style.background = val>0?'rgba(233,30,140,0.12)':'var(--pc-bg)' }
  const badge = document.getElementById('pc-chipbadge-' + varId)
  if (badge) { badge.textContent = val; badge.style.display = val>0?'flex':'none' }
  const menos = document.getElementById('pc-chipmenos-' + varId)
  if (menos) menos.style.display = val>0?'flex':'none'
}

function pcGuardarBufferColor(prodId, color) {
  const varsColor = pc.variantes.filter(v => v.producto_id === prodId && v.color === color)
  if (!window._pcBuffer[color]) window._pcBuffer[color] = {}
  varsColor.forEach(v => {
    const input = document.getElementById('pc-qty-modal-' + v.id)
    window._pcBuffer[color][v.id] = input ? parseInt(input.value)||0 : 0
  })
  pcActualizarBadgeColor(prodId, color)
}

function pcActualizarBadgeColor(prodId, color) {
  const varsColor = pc.variantes.filter(v => v.producto_id === prodId && v.color === color)
  let total = 0
  varsColor.forEach(v => {
    const input = document.getElementById('pc-qty-modal-' + v.id)
    total += input ? parseInt(input.value)||0 : 0
  })
  const badge = document.getElementById('pc-color-badge-' + color.replace(/\s/g,'_'))
  if (badge) {
    if (total > 0) { badge.textContent = total + ' par' + (total>1?'es':''); badge.style.display = 'block' }
    else badge.style.display = 'none'
  }
  pcActualizarResumenModal(prodId)
}

function pcActualizarResumenModal(prodId) {
  let totalPares = 0
  const lineas = []
  const varsProd = pc.variantes.filter(v => v.producto_id === prodId)

  Object.entries(window._pcBuffer).forEach(([color, cantidades]) => {
    Object.entries(cantidades).forEach(([varId, cant]) => {
      if (cant > 0) { const v = varsProd.find(v => v.id === varId); if (v) { lineas.push({color, talla:v.talla, cantidad:cant}); totalPares += cant } }
    })
  })
  const colorActual = window._pcSeleccion?.color
  if (colorActual && !window._pcBuffer[colorActual]) {
    varsProd.filter(v => v.color === colorActual).forEach(v => {
      const input = document.getElementById('pc-qty-modal-' + v.id)
      const cant = input ? parseInt(input.value)||0 : 0
      if (cant > 0) { lineas.push({color:colorActual, talla:v.talla, cantidad:cant}); totalPares += cant }
    })
  }

  const resumen = document.getElementById('pc-modal-resumen')
  const btn = document.getElementById('pc-btn-confirmar')
  if (totalPares > 0) {
    if (resumen) {
      resumen.style.display = 'block'
      resumen.innerHTML = `<p style="font-size:0.75rem;font-weight:700;color:var(--pc-green);margin-bottom:6px">🛒 ${totalPares} pares seleccionados</p>
        <div style="display:flex;flex-wrap:wrap;gap:5px">
          ${lineas.map(l=>`<span style="background:var(--pc-bg-elev);border:1px solid var(--pc-border-2);border-radius:100px;padding:2px 10px;font-size:0.78rem;color:var(--pc-text-2)"><strong>${esc(l.color)}</strong> T${l.talla} ×${l.cantidad}</span>`).join('')}
        </div>`
    }
    if (btn) { btn.textContent = `✅ Agregar ${totalPares} pares al pedido`; btn.disabled = false; btn.style.opacity = '1' }
  } else {
    if (resumen) resumen.style.display = 'none'
    if (btn) { btn.textContent = 'Selecciona al menos una talla'; btn.disabled = true; btn.style.opacity = '0.5' }
  }
}

window.pcConfirmarModal = (prodId) => {
  const p = pc.productos.find(x => x.id === prodId)
  if (!p) return
  const varsProd = pc.variantes.filter(v => v.producto_id === prodId)

  if (window._pcSeleccion?.color) pcGuardarBufferColor(prodId, window._pcSeleccion.color)

  let agregados = 0
  Object.entries(window._pcBuffer).forEach(([color, cantidades]) => {
    Object.entries(cantidades).forEach(([varId, cantidad]) => {
      if (cantidad <= 0) return
      const v = varsProd.find(v => v.id === varId)
      const foto = v?.foto_url || p.imagen_principal || null
      const existente = pc.carrito.find(i => i.variante_id === varId && !i.es_corrida)
      if (existente) { existente.cantidad += cantidad }
      else {
        const totalDespues = pc.carrito.reduce((s,i)=>s+i.cantidad,0) + cantidad
        pc.carrito.push({ producto_id: prodId, variante_id: varId, nombre: p.nombre, sku: p.sku_interno, imagen: foto, talla: v?.talla||'', color, cantidad, precio_unitario: totalDespues >= 6 ? precioM6(p) : precioM3(p), es_corrida: false })
      }
      agregados++
    })
  })

  if (agregados === 0) { alert('Agrega al menos una talla'); return }
  pcGuardarCarrito()
  // Antes esto cerraba el producto y regresaba al catálogo (history.back())
  // -- molesto para quien quiere agregar varias tallas del mismo modelo, porque
  // tenía que volver a abrir el producto cada vez. Ahora se queda en el mismo
  // producto (buffer limpio, listo para seguir eligiendo) y solo se avisa con
  // un toast que sí se agregó.
  pcMostrarExito(`✅ ${agregados > 1 ? agregados + ' tallas agregadas' : '1 talla agregada'} al carrito`)
  pcAbrirProducto(prodId)
}

// ── Corrida mode ──────────────────────────────────────────────────────────────
window.pcMaxCorridasDisponibles = (prodId, color) => {
  if (!color) return 0
  const vars = pc.variantes.filter(v => v.producto_id === prodId && v.color === color)
  if (!vars.length) return 0

  const tieneMedios = vars.some(v => v.talla && (v.talla.includes('.5') || v.talla.includes('½') || v.talla.includes('/')))

  let maxM = 0
  for (let M = 1; M <= 6; M++) {
    if (tieneMedios) {
      const uniqueSizesWithStock = vars.filter(v => {
        const stock = pc.inventario.filter(i => i.variante_id === v.id).reduce((s,x)=>s+(x.cantidad||0),0)
        return stock >= M
      })
      if (uniqueSizesWithStock.length >= 6) {
        maxM = M
        continue
      }
      let sumEffective = 0
      vars.forEach(v => {
        const stock = pc.inventario.filter(i => i.variante_id === v.id).reduce((s,x)=>s+(x.cantidad||0),0)
        sumEffective += Math.min(stock, 2 * M)
      })
      if (sumEffective >= 6 * M) {
        maxM = M
      } else {
        break
      }
    } else {
      let sumEffective = 0
      vars.forEach(v => {
        const stock = pc.inventario.filter(i => i.variante_id === v.id).reduce((s,x)=>s+(x.cantidad||0),0)
        sumEffective += Math.min(stock, 2 * M)
      })
      if (sumEffective >= 6 * M) {
        maxM = M
      } else {
        break
      }
    }
  }
  return maxM
}

window.pcResolverItemsCorrida = (prodId, color, M) => {
  const vars = pc.variantes
    .filter(v => v.producto_id === prodId && v.color === color)
    .sort((a, b) => TALLAS_ORDEN.indexOf(a.talla) - TALLAS_ORDEN.indexOf(b.talla))

  const tieneMedios = vars.some(v => v.talla && (v.talla.includes('.5') || v.talla.includes('½') || v.talla.includes('/')))
  const qtyMap = {}

  if (tieneMedios) {
    const uniqueSizesWithStock = vars.filter(v => {
      const stock = pc.inventario.filter(i => i.variante_id === v.id).reduce((s,x)=>s+(x.cantidad||0),0)
      return stock >= M
    })
    if (uniqueSizesWithStock.length >= 6) {
      uniqueSizesWithStock.slice(0, 6).forEach(v => {
        qtyMap[v.id] = M
      })
      return qtyMap
    }
  }

  let totalNeeded = 6 * M
  for (const v of vars) {
    const stock = pc.inventario.filter(i => i.variante_id === v.id).reduce((s,x)=>s+(x.cantidad||0),0)
    const aTomar = Math.min(stock, 2 * M, totalNeeded)
    if (aTomar > 0) {
      qtyMap[v.id] = aTomar
      totalNeeded -= aTomar
    }
    if (totalNeeded <= 0) break
  }
  return qtyMap
}

window.__changePCCorridaM = (prodId, color, d) => {
  const maxM = pcMaxCorridasDisponibles(prodId, color)
  window._pcCorridaM = Math.min(maxM, Math.max(1, (window._pcCorridaM || 1) + d))
  pcRenderCorridaTallas(prodId, color)
}

window.pcRenderCorridaTallas = (prodId, color) => {
  const varsProd = pc.variantes.filter(v => v.producto_id === prodId && v.color === color)
    .sort((a,b) => TALLAS_ORDEN.indexOf(a.talla) - TALLAS_ORDEN.indexOf(b.talla))
  const panel = document.getElementById('pc-tallas-panel')
  if (!panel) return

  const maxM = pcMaxCorridasDisponibles(prodId, color)
  if (window._pcCorridaM === undefined || window._pcCorridaM > maxM || window._pcCorridaM < 1) {
    window._pcCorridaM = 1
  }

  panel.innerHTML = `
    <div style="display:flex;flex-direction:column;gap:12px">
      <!-- Selector de cantidad de corridas -->
      <div style="display:flex;align-items:center;justify-content:space-between;padding:10px 0;border-bottom:none">
        <span style="font-weight:800;font-size:1.05rem;color:var(--pc-text)">Corridas a agregar</span>
        <div style="display:flex;align-items:center;gap:8px">
          <button onclick="window.__changePCCorridaM('${prodId}', '${esc(color)}', -1)"
            style="background:var(--pc-bg);border:1px solid var(--pc-border-2);color:var(--pc-text-2);border-radius:8px;width:38px;height:38px;cursor:pointer;font-size:1.2rem;font-weight:700">−</button>
          <span style="min-width:24px;text-align:center;font-weight:800;font-size:1.1rem;color:var(--pc-text)">${window._pcCorridaM}</span>
          <button onclick="window.__changePCCorridaM('${prodId}', '${esc(color)}', 1)"
            style="background:var(--pc-bg);border:1px solid var(--pc-border-2);color:var(--pc-text-2);border-radius:8px;width:38px;height:38px;cursor:pointer;font-size:1.2rem;font-weight:700">+</button>
        </div>
      </div>
      
      <div style="padding: 12px 16px; background: rgba(107,27,154,0.06); border-radius: 8px; color: var(--pc-purple); font-weight: 600; font-size: 0.9rem; text-align: center;">
        Cada corrida incluye 6 pares (sugeridos según stock disponible).
      </div>
    </div>`
  
  pcActualizarBadgesCorrida(prodId)
}

window.pcCorridaQty = () => {}

window.pcActualizarBadgesCorrida = (prodId) => {
  // Ocultar todos los badges de color primero en modo corrida para evitar confusión
  document.querySelectorAll('[id^="pc-color-badge-"]').forEach(b => {
    b.style.display = 'none'
  });

  const color = window._pcSeleccion?.color
  const resolvedQty = pcResolverItemsCorrida(prodId, color, window._pcCorridaM || 1)
  
  let total = Object.values(resolvedQty).reduce((s, x) => s + x, 0)
  
  const badge = document.getElementById('pc-color-badge-' + color.replace(/\s/g,'_'))
  if (badge) {
    if (total > 0) {
      badge.textContent = total + ' pares'
      badge.style.color = 'var(--pc-purple)'
      badge.style.display = 'block'
    } else {
      badge.style.display = 'none'
    }
  }

  const resumen = document.getElementById('pc-modal-resumen')
  const btn = document.getElementById('pc-btn-confirmar-corrida')
  if (total > 0) {
    if (resumen) {
      resumen.style.display = 'block'
      resumen.innerHTML = `<p style="font-size:0.75rem;font-weight:700;color:var(--pc-purple);margin:0">📦 CORRIDA — ${total} pares</p>`
    }
    if (btn) { 
      btn.textContent = `✅ Agregar ${window._pcCorridaM} ${window._pcCorridaM === 1 ? 'corrida' : 'corridas'} (${total} pares)`
      btn.disabled = false
      btn.style.opacity = '1' 
    }
  } else {
    if (resumen) resumen.style.display = 'none'
    if (btn) { btn.textContent = 'Agrega tallas a la corrida'; btn.disabled = true; btn.style.opacity = '0.5' }
  }
}

window.pcSugerirCorrida = () => {}

window.pcConfirmarCorrida = (prodId) => {
  const p = pc.productos.find(x => x.id === prodId)
  if (!p) return
  const color = window._pcSeleccion?.color
  const resolvedQty = pcResolverItemsCorrida(prodId, color, window._pcCorridaM || 1)
  let agregados = 0
  const precio = precioCorrida(p)
  
  Object.entries(resolvedQty).forEach(([varId, cantidad]) => {
    if (cantidad <= 0) return
    const v = pc.variantes.find(v => v.id === varId)
    if (!v) return
    const foto = v.foto_url || p.imagen_principal || null
    const existente = pc.carrito.find(i => i.variante_id === varId && i.es_corrida)
    if (existente) { existente.cantidad += cantidad }
    else pc.carrito.push({ producto_id: prodId, variante_id: varId, nombre: p.nombre, sku: p.sku_interno, imagen: foto, talla: v.talla, color: v.color, cantidad, precio_unitario: precio, es_corrida: true })
    agregados += cantidad
  })
  
  if (agregados === 0) { alert('Agrega al menos una talla'); return }
  history.back()
  window._pcCorridaCantidades = {}
  pcGuardarCarrito()
  renderCatalogo()
}

window.abrirLightboxPC = function(src, fotos, sku) {
  if (!src) return
  const prev = document.getElementById('pc-lightbox')
  if (prev) prev.remove()

  // Recopilar todas las fotos del strip si no se pasan explícitamente
  if (!fotos || !fotos.length) {
    const strip = document.getElementById('pc-modal-foto-strip')
    if (strip && strip.style.display !== 'none') {
      fotos = Array.from(strip.querySelectorAll('img')).map(i => i.dataset.orig || i.src)
    }
    if (!fotos || !fotos.length) fotos = [src]
    if (!fotos.includes(src)) fotos = [src, ...fotos]
  }

  let idx = fotos.indexOf(src)
  if (idx < 0) idx = 0

  // Modo selección múltiple: para compartir varias fotos del mismo modelo
  // de un jalón, en vez de una por una.
  let modoSeleccion = false
  let seleccion = new Set()

  const lb = document.createElement('div')
  lb.id = 'pc-lightbox'
  lb.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.95);z-index:19999;display:flex;flex-direction:column;align-items:center;justify-content:center;touch-action:none;user-select:none'

  let scale = 1;
  let currentX = 0, currentY = 0;
  let startScale = 1;
  let initDistance = 0;

  const resetZoom = () => {
    scale = 1;
    currentX = 0;
    currentY = 0;
    const img = document.getElementById('lb-img')
    if (img) {
      img.style.transform = '';
      img.style.cursor = 'zoom-in';
    }
  }

  const render = () => {
    const total = fotos.length
    const numSel = seleccion.size
    lb.innerHTML = `
      <button onclick="history.back()" style="position:absolute;top:16px;right:16px;background:rgba(255,255,255,0.1);border:none;color:white;font-size:1.4rem;width:44px;height:44px;border-radius:50%;cursor:pointer;z-index:2;display:flex;align-items:center;justify-content:center">✕</button>
      <button onclick="${numSel > 0 ? 'pcCompartirSeleccionLB()' : 'pcCompartirImagenLB()'}" title="${numSel > 0 ? 'Compartir ' + numSel + ' fotos' : 'Compartir esta foto'}" style="position:absolute;top:16px;left:16px;background:rgba(255,255,255,0.15);border:none;color:white;width:44px;height:44px;border-radius:50%;cursor:pointer;z-index:2;display:flex;align-items:center;justify-content:center">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8"></path><polyline points="16 6 12 2 8 6"></polyline><line x1="12" y1="2" x2="12" y2="15"></line></svg>
        ${numSel > 0 ? `<span style="position:absolute;top:-4px;right:-4px;background:#E91E8C;color:white;border-radius:100px;min-width:17px;height:17px;font-size:0.62rem;font-weight:800;display:flex;align-items:center;justify-content:center;padding:0 3px">${numSel}</span>` : ''}
      </button>
      <button onclick="pcDescargarImagenLB()" title="Descargar esta foto" style="position:absolute;top:16px;left:68px;background:rgba(255,255,255,0.15);border:none;color:white;width:44px;height:44px;border-radius:50%;cursor:pointer;z-index:2;display:flex;align-items:center;justify-content:center">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="7 10 12 15 17 10"></polyline><line x1="12" y1="15" x2="12" y2="3"></line></svg>
      </button>
      ${total > 1 ? `<button onclick="pcToggleModoSeleccionLB()" title="${modoSeleccion ? 'Cerrar selección' : 'Seleccionar varias fotos'}" style="position:absolute;top:16px;left:120px;background:${modoSeleccion ? 'rgba(233,30,140,0.55)' : 'rgba(255,255,255,0.15)'};border:none;color:white;width:44px;height:44px;border-radius:50%;cursor:pointer;z-index:2;display:flex;align-items:center;justify-content:center">
        <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="12" height="12" rx="2"/><path d="M8 21h9a2 2 0 0 0 2-2V8"/></svg>
      </button>` : ''}
      ${total > 1 ? `<button id="lb-prev" onclick="lbNav(-1)" style="position:absolute;left:12px;top:50%;transform:translateY(-50%);background:rgba(255,255,255,0.12);border:none;color:white;font-size:1.6rem;width:44px;height:44px;border-radius:50%;cursor:pointer;z-index:2;display:flex;align-items:center;justify-content:center;opacity:${idx===0?0.3:1}">‹</button>` : ''}
      <img id="lb-img" src="${fotos[idx]}" style="max-width:92vw;max-height:82vh;object-fit:contain;border-radius:10px;box-shadow:0 8px 40px rgba(0,0,0,0.8);user-select:none;-webkit-user-drag:none;cursor:zoom-in;transition:transform 0.1s ease-out">
      ${total > 1 ? `<button id="lb-next" onclick="lbNav(1)" style="position:absolute;right:12px;top:50%;transform:translateY(-50%);background:rgba(255,255,255,0.12);border:none;color:white;font-size:1.6rem;width:44px;height:44px;border-radius:50%;cursor:pointer;z-index:2;display:flex;align-items:center;justify-content:center;opacity:${idx===total-1?0.3:1}">›</button>` : ''}
      ${modoSeleccion
        ? `<div style="display:flex;gap:8px;margin-top:16px;z-index:2;max-width:92vw;overflow-x:auto;padding:4px 2px">${fotos.map((f,i)=>`
            <div onclick="pcToggleSeleccionFotoLB(${i})" style="position:relative;flex-shrink:0;cursor:pointer">
              <img src="${zmImg(f, 128)}" style="width:52px;height:52px;object-fit:cover;border-radius:8px;border:2px solid ${seleccion.has(i) ? '#E91E8C' : 'rgba(255,255,255,0.3)'};opacity:${seleccion.has(i) ? 1 : 0.55}">
              ${seleccion.has(i) ? `<span style="position:absolute;top:-5px;right:-5px;background:#E91E8C;color:white;border-radius:50%;width:18px;height:18px;display:flex;align-items:center;justify-content:center;font-size:0.7rem;font-weight:800;border:2px solid rgba(0,0,0,0.9)">✓</span>` : ''}
            </div>`).join('')}</div>
           <p style="color:rgba(255,255,255,0.6);font-size:0.72rem;margin:8px 0 0;z-index:2">Toca las fotos que quieres compartir</p>`
        : (total > 1 ? `<div style="display:flex;gap:6px;margin-top:14px;z-index:2">${fotos.map((_,i)=>`<div onclick="lbGoto(${i})" style="width:${i===idx?'22px':'8px'};height:8px;border-radius:4px;background:${i===idx?'#E91E8C':'rgba(255,255,255,0.3)'};cursor:pointer;transition:all 0.2s"></div>`).join('')}</div>` : '')
      }
    `
  }

  window.pcCompartirImagenLB = async () => {
    const url = fotos[idx]
    if (!url) return
    try {
      const resp = await fetch(url)
      const blob = await resp.blob()
      const ext = (blob.type.split('/')[1] || 'jpg').replace('jpeg', 'jpg')
      const file = new File([blob], `zapatillasmay-${Date.now()}.${ext}`, { type: blob.type })
      if (navigator.canShare && navigator.canShare({ files: [file] })) {
        await navigator.share({ files: [file] })
      } else if (navigator.share) {
        await navigator.share({ url })
      } else {
        window.pcDescargarImagenLB()
      }
    } catch (e) {
      if (e?.name !== 'AbortError' && typeof pcMostrarExito === 'function') pcMostrarExito('No se pudo compartir la imagen')
    }
  }

  window.pcDescargarImagenLB = async () => {
    const url = fotos[idx]
    if (!url) return
    try {
      const resp = await fetch(url)
      const blob = await resp.blob()
      const a = document.createElement('a')
      a.href = URL.createObjectURL(blob)
      const cleanSku = sku ? sku.replace(/[^A-Za-z0-9_-]/g, '') : ''
      a.download = cleanSku ? `Zapatillas_May_${cleanSku}.jpg` : `Zapatillas_May_${Date.now()}.jpg`
      document.body.appendChild(a)
      a.click()
      document.body.removeChild(a)
      URL.revokeObjectURL(a.href)
      if (typeof pcMostrarExito === 'function') pcMostrarExito('Imagen descargada')
    } catch (e) {
      window.open(url, '_blank')
    }
  }

  window.pcToggleModoSeleccionLB = () => {
    modoSeleccion = !modoSeleccion
    if (modoSeleccion) seleccion.add(idx) // arranca con la foto que ya estabas viendo
    else seleccion.clear()
    render()
    addGestures()
  }

  window.pcToggleSeleccionFotoLB = (i) => {
    if (seleccion.has(i)) seleccion.delete(i)
    else seleccion.add(i)
    render()
    addGestures()
  }

  window.pcCompartirSeleccionLB = async () => {
    const urls = [...seleccion].sort((a, b) => a - b).map(i => fotos[i])
    if (!urls.length) return
    try {
      const files = []
      for (const url of urls) {
        const resp = await fetch(url)
        const blob = await resp.blob()
        const ext = (blob.type.split('/')[1] || 'jpg').replace('jpeg', 'jpg')
        files.push(new File([blob], `zapatillasmay-${Date.now()}-${files.length}.${ext}`, { type: blob.type }))
      }
      if (navigator.canShare && navigator.canShare({ files })) {
        await navigator.share({ files, title: 'Zapatillas May' })
      } else if (navigator.share) {
        await navigator.share({ url: urls[0] })
      } else {
        for (const f of files) {
          const a = document.createElement('a')
          a.href = URL.createObjectURL(f)
          a.download = f.name
          document.body.appendChild(a)
          a.click()
          document.body.removeChild(a)
          await new Promise(r => setTimeout(r, 300))
        }
        if (typeof pcMostrarExito === 'function') pcMostrarExito(`${files.length} fotos descargadas`)
      }
    } catch (e) {
      if (e?.name !== 'AbortError' && typeof pcMostrarExito === 'function') pcMostrarExito('No se pudo compartir las fotos')
    }
  }

  window.lbNav = (dir) => {
    if (dir < 0 && idx === 0) return
    if (dir > 0 && idx === fotos.length - 1) return
    idx = Math.max(0, Math.min(fotos.length - 1, idx + dir))
    resetZoom()
    render()
    addGestures()
  }
  window.lbGoto = (i) => { idx = i; resetZoom(); render(); addGestures() }

  const addGestures = () => {
    const img = document.getElementById('lb-img')
    if (!img) return

    let isDragging = false
    let startX = 0, startY = 0
    let lastTap = 0

    img.addEventListener('touchstart', e => {
      if (e.touches.length === 1) {
        const currentTime = new Date().getTime()
        const tapLength = currentTime - lastTap
        if (tapLength < 300 && tapLength > 0) {
          // Doble tap: alternar zoom
          if (scale > 1) {
            resetZoom()
          } else {
            scale = 2.5
            img.style.transform = `scale(${scale})`
            img.style.cursor = 'grab'
          }
          e.preventDefault()
          return
        }
        lastTap = currentTime

        if (scale > 1) {
          isDragging = true
          startX = e.touches[0].clientX - currentX
          startY = e.touches[0].clientY - currentY
        } else {
          startX = e.touches[0].clientX
        }
      } else if (e.touches.length === 2) {
        isDragging = false
        startScale = scale
        initDistance = Math.hypot(
          e.touches[0].clientX - e.touches[1].clientX,
          e.touches[0].clientY - e.touches[1].clientY
        )
      }
    }, { passive: false })

    img.addEventListener('touchmove', e => {
      if (e.touches.length === 1 && scale > 1 && isDragging) {
        e.preventDefault()
        currentX = e.touches[0].clientX - startX
        currentY = e.touches[0].clientY - startY
        img.style.transform = `scale(${scale}) translate(${currentX / scale}px, ${currentY / scale}px)`
      } else if (e.touches.length === 2) {
        e.preventDefault()
        const dist = Math.hypot(
          e.touches[0].clientX - e.touches[1].clientX,
          e.touches[0].clientY - e.touches[1].clientY
        )
        scale = Math.max(1, Math.min(4, startScale * (dist / initDistance)))
        if (scale <= 1) {
          resetZoom()
        } else {
          img.style.transform = `scale(${scale}) translate(${currentX / scale}px, ${currentY / scale}px)`
          img.style.cursor = 'grab'
        }
      }
    }, { passive: false })

    img.addEventListener('touchend', e => {
      if (isDragging) {
        isDragging = false
      } else if (scale === 1 && e.changedTouches.length === 1) {
        const dx = e.changedTouches[0].clientX - startX
        if (Math.abs(dx) > 50) window.lbNav(dx < 0 ? 1 : -1)
      }
    }, { passive: true })

    // Zoom con rueda de mouse (Escritorio)
    img.addEventListener('wheel', e => {
      e.preventDefault()
      const delta = e.deltaY * -0.005
      scale = Math.max(1, Math.min(4, scale + delta))
      if (scale <= 1) {
        resetZoom()
      } else {
        img.style.transform = `scale(${scale}) translate(${currentX / scale}px, ${currentY / scale}px)`
        img.style.cursor = 'grab'
      }
    }, { passive: false })

    // Pan con arrastre de mouse (Escritorio)
    let isMouseDown = false
    let mouseStartX = 0, mouseStartY = 0

    img.addEventListener('mousedown', e => {
      if (scale > 1) {
        isMouseDown = true
        mouseStartX = e.clientX - currentX
        mouseStartY = e.clientY - currentY
        img.style.cursor = 'grabbing'
      }
    })

    window.addEventListener('mousemove', e => {
      if (isMouseDown && scale > 1) {
        currentX = e.clientX - mouseStartX
        currentY = e.clientY - mouseStartY
        img.style.transform = `scale(${scale}) translate(${currentX / scale}px, ${currentY / scale}px)`
      }
    })

    window.addEventListener('mouseup', () => {
      if (isMouseDown) {
        isMouseDown = false
        if (img) img.style.cursor = 'grab'
      }
    })
  }

  lb.addEventListener('click', e => { if (e.target === lb) history.back() })

  const onKey = (e) => {
    if (e.key === 'ArrowRight') window.lbNav(1)
    else if (e.key === 'ArrowLeft') window.lbNav(-1)
    else if (e.key === 'Escape') { history.back() }
  }
  document.addEventListener('keydown', onKey)
  lb.addEventListener('remove', () => document.removeEventListener('keydown', onKey))

  render()
  document.body.appendChild(lb)
  addGestures()

  if (window._zmPushBack) {
    window._zmPushBack(() => {
      const el = document.getElementById('pc-lightbox')
      if (el) el.remove()
      document.removeEventListener('keydown', onKey)
    })
  }
}


function pcGuardarCarrito(inmediato) {
  try { localStorage.setItem(PC_CARRITO_KEY, JSON.stringify(pc.carrito)) } catch {}
  // Quitar un par debe reflejarse en el servidor YA -- si se deja en el debounce
  // normal (1.5s) y el cliente recarga antes de que corra, el borrador del
  // servidor sigue con el item viejo y pcRestaurarCarritoDeServidor lo revive.
  if (inmediato) {
    clearTimeout(_pcSyncTimer)
    pcSincronizarCarritoServidor().catch(() => {})
  } else {
    pcSincronizarCarritoServidorDebounced()
  }
  if (typeof pcActualizarBadgeCarritoTopbar === 'function') {
    pcActualizarBadgeCarritoTopbar()
  }
}

// ── Carrito persistente en servidor: el carrito activo se respalda como un
// pedido status=borrador (canal portal_mayoreo) ligado al cliente, para que no
// se pierda si cambia de dispositivo o borra el navegador. Se filtra de "Mis
// pedidos" (ver cargarDatosPC) para que no se confunda con un pedido real.
let _pcSyncTimer = null
function pcSincronizarCarritoServidorDebounced() {
  try {   // el carrito cambió: se avisa cuántos pares y de cuánto (solo si es distinto al último aviso)
    const pares = (pc.carrito || []).reduce((t, i) => t + (parseInt(i.cantidad) || 0), 0)
    const valor = (pc.carrito || []).reduce((t, i) => t + (parseInt(i.cantidad) || 0) * (parseFloat(i.precio_unitario) || 0), 0)
    const huella = pares + '|' + Math.round(valor)
    if (huella !== _pcUltCarritoEvt) { _pcUltCarritoEvt = huella; _pcEvt('carrito_portal', { pares, value: Math.round(valor), currency: 'MXN' }) }
  } catch (e) {}
  clearTimeout(_pcSyncTimer)
  _pcSyncTimer = setTimeout(() => { pcSincronizarCarritoServidor().catch(() => {}) }, 1500)
}

let _pcSyncEnCurso = false
let _pcSyncPendiente = false
async function pcSincronizarCarritoServidor() {
  if (!pc.sesion?.cliente_id) return
  // Evitar sincronizaciones superpuestas: esta función borra TODOS los items
  // del borrador y los vuelve a crear uno por uno, así que si se ejecutara dos
  // veces en paralelo (o si el poll de 8s lee el borrador justo a medio borrar/
  // recrear) el carrito parpadea -- items que "se agregan y quitan solos".
  if (_pcSyncEnCurso) { _pcSyncPendiente = true; return }
  _pcSyncEnCurso = true
  try {
    await _pcSincronizarCarritoServidorReal()
  } finally {
    _pcSyncEnCurso = false
    if (_pcSyncPendiente) { _pcSyncPendiente = false; pcSincronizarCarritoServidorDebounced() }
  }
}

function _pcMarcarSincronizado() {
  // Snapshot de "esto es lo que el servidor de verdad tiene ahora" -- ver
  // PC_CARRITO_SYNCED_KEY arriba.
  try { localStorage.setItem(PC_CARRITO_SYNCED_KEY, JSON.stringify(pc.carrito)) } catch {}
}

async function _pcSincronizarCarritoServidorReal() {
  if (!pc.carrito.length) {
    // Carrito vacío: cancelar el borrador del servidor si había uno, para no
    // dejar un borrador viejo con items que ya no están.
    if (pc._borradorServerId) {
      const idViejo = pc._borradorServerId
      pc._borradorServerId = null
      try {
        const res = await fetch(`${PC_API}/pedidos/${idViejo}/cancelar`, { method: 'POST' })
        if (res.ok) _pcMarcarSincronizado()
      } catch (e) { /* si falla, PC_CARRITO_SYNCED_KEY se queda vieja y el próximo restore reintenta */ }
    } else {
      // En este dispositivo no se conoce el id del borrador del servidor: antes solo se marcaba "sincronizado" y el
      // borrador seguía con sus pares, así que el carrito "revivía" desde el servidor (con un pedido recién cerrado,
      // la clienta lo volvía a ver y lo cerraba otra vez). Ahora se busca y se cancela.
      try {
        const rp = await fetch(`${PC_API}/auth/pedidos/${pc.sesion.cliente_id}`, { headers: pcAuthHeaders() })
        const ped = rp.ok ? await rp.json() : []
        const viejo = (Array.isArray(ped) ? ped : []).find(x => x.notas === PC_BORRADOR_MARCA && x.status === 'borrador')
        if (viejo && !(viejo.pedido_items || []).some(i => i.reservado)) {
          const res = await fetch(`${PC_API}/pedidos/${viejo.id}/cancelar`, { method: 'POST' })
          if (res.ok) _pcMarcarSincronizado()
        } else {
          _pcMarcarSincronizado()
        }
      } catch (e) { /* se reintenta en la próxima sincronización */ }
    }
    return
  }
  let pedidoId = pc._borradorServerId
  if (!pedidoId) {
    // OJO: "/pedidos" SIN diagonal final -- FastAPI redirige (307) a "/pedidos/",
    // y esa redirección sale del proxy /api de Vercel directo al dominio de
    // Railway, que el navegador bloquea por CORS ("Failed to fetch"), sin
    // ningún error visible más que el catch silencioso de quien llama esta
    // función. Este es el bug real detrás de "el carrito no sincroniza entre
    // dispositivos": el POST para respaldar el carrito en el servidor nunca
    // llegaba a completarse.
    const res = await fetch(`${PC_API}/pedidos/`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ cliente_id: pc.sesion.cliente_id, status: 'borrador', canal: 'portal_mayoreo', total: 0, notas: PC_BORRADOR_MARCA })
    })
    if (!res.ok) return
    const d = await res.json()
    pedidoId = Array.isArray(d) ? d[0]?.id : d?.id
    if (!pedidoId) return
    pc._borradorServerId = pedidoId
  }
  try {
    let huboError = false
    const actuales = await fetch(`${PC_API}/pedidos/${pedidoId}/items`).then(r => r.ok ? r.json() : [])
    // Los ítems ya apartados (reservado=true) o con una solicitud de apartado
    // pendiente (solicitud_apartar=true) NUNCA se tocan aquí -- ni se borran
    // ni se vuelven a crear. Borrarlos y recrearlos en cada sync perdería la
    // reserva de stock o la bandera de "esperando aprobación".
    for (const it of (Array.isArray(actuales) ? actuales : [])) {
      if (it.reservado || it.solicitud_apartar) continue
      const r = await fetch(`${PC_API}/pedidos/${pedidoId}/items/${it.id}`, { method: 'DELETE' }).catch(() => null)
      if (!r || !r.ok) huboError = true
    }
    for (const item of pc.carrito) {
      if (item.reservado || item.solicitud_apartar) continue  // ya existe en el servidor, no duplicar
      const r = await fetch(`${PC_API}/pedidos/${pedidoId}/items`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          variante_id: item.variante_id, cantidad: item.cantidad, precio_unitario: item.precio_unitario,
          subtotal: item.cantidad * item.precio_unitario, nombre: item.nombre, color: item.color,
          talla: item.talla, es_corrida: !!item.es_corrida,
        })
      }).catch(() => null)
      if (!r || !r.ok) huboError = true
    }
    const total = pc.carrito.reduce((s, i) => s + i.cantidad * i.precio_unitario, 0)
    const rTotal = await fetch(`${PC_API}/pedidos/${pedidoId}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ total })
    }).catch(() => null)
    if (!rTotal || !rTotal.ok) huboError = true
    // Solo se marca "confirmado con el servidor" si TODO salió bien -- si algo
    // falló (404/500/red caída), se deja la marca vieja para que el próximo
    // restore/poll detecte la diferencia y reintente el envío en vez de
    // asumir que el servidor ya tiene el estado correcto.
    if (!huboError) _pcMarcarSincronizado()
  } catch (e) { /* silencioso -- el carrito local sigue funcionando aunque falle el respaldo */ }
}

// Restaura el carrito desde el borrador del servidor cuando el local está
// vacío (ej. sesión nueva en otro dispositivo). `pedidosCrudos` es la
// respuesta SIN filtrar de /auth/pedidos/{cliente_id} (incluye borradores).
async function pcRestaurarCarritoDeServidor(pedidosCrudos) {
  // OJO: debe filtrar por status='borrador' o 'apartado' -- son los dos
  // estados en los que ese pedido sigue siendo "el carrito en vivo" (ver
  // cerrar-apartado: solo al cerrarse de verdad se le quita la marca y dejan
  // de contar). Si se restringe solo a 'borrador', en cuanto se aprueba un
  // apartado esta función deja de encontrarlo -- el carrito se ve vacío al
  // recargar aunque en el servidor sigan los pares (aprobados y sin aprobar).
  // Tampoco debe encontrar un carrito-respaldo viejo ya liberado/cancelado
  // (status='cancelado'): si solo se buscara por la marca de texto, ese
  // carrito muerto se seguiría reusando para siempre.
  const borrador = (Array.isArray(pedidosCrudos) ? pedidosCrudos : [])
    .find(p => p.notas === PC_BORRADOR_MARCA && (p.status === 'borrador' || p.status === 'apartado'))
  if (!borrador) {
    // Ya no hay carrito activo en el servidor (la asesora cerró/entregó o canceló el pedido) pero ESTE dispositivo todavía guarda los
    // pares en su memoria. Si lo local es idéntico a lo último que se sincronizó (no hay cambios pendientes del cliente), ese carrito ya
    // quedó atendido: se vacía aquí. Antes se quedaba y, al sincronizar, se volvía a crear un pedido nuevo con los mismos pares
    // («otra vez tengo pares en mi carrito del pedido anterior»). Solo si la lista de pedidos cargó bien (trae algún carrito-respaldo).
    try {
      const snap = localStorage.getItem(PC_CARRITO_SYNCED_KEY)
      const hayRespaldos = (Array.isArray(pedidosCrudos) ? pedidosCrudos : []).some(p => p.notas === PC_BORRADOR_MARCA)
      if (hayRespaldos && pc.carrito.length && snap !== null && snap === JSON.stringify(pc.carrito)) {
        pc.carrito = []
        pc._borradorServerId = null
        localStorage.setItem(PC_CARRITO_KEY, '[]')
        localStorage.setItem(PC_CARRITO_SYNCED_KEY, '[]')
        if (typeof pcActualizarBadgeCarritoTopbar === 'function') pcActualizarBadgeCarritoTopbar()
      }
    } catch {}
    return
  }
  pc._borradorServerId = borrador.id

  // Si el carrito local (cargado de localStorage al iniciar, ANTES de esta
  // función) no coincide con el último snapshot confirmado como sincronizado,
  // hay un cambio local (ej. un "quitar") que el servidor todavía no confirmó
  // -- pisar con lo que diga el servidor en ese momento revivirla justo lo que
  // el cliente acaba de borrar. En ese caso se respeta lo local y se reintenta
  // empujarlo al servidor, en vez de leerlo de vuelta.
  let ultimoSincronizado = null
  try { ultimoSincronizado = localStorage.getItem(PC_CARRITO_SYNCED_KEY) } catch {}
  if (ultimoSincronizado !== null && ultimoSincronizado !== JSON.stringify(pc.carrito)) {
    pcSincronizarCarritoServidorDebounced()
    return
  }

  const items = borrador.pedido_items || []
  // El borrador del servidor es la fuente de verdad del carrito: así, si la
  // asesora arma/edita el carrito del cliente desde el panel de administración,
  // al cliente le aparece al entrar (y viceversa, porque el portal ya respalda
  // sus cambios en este mismo borrador). Solo se conserva el carrito local si
  // el del servidor está vacío -- para no borrar algo que el cliente acaba de
  // agregar y que aún no se sincronizó.
  if (!items.length) return
  const delServidor = []
  items.forEach(i => {
    const v = i.variantes
    if (!v || !v.id) return
    const prod = pc.productos.find(x => x.id === v.producto_id)
    delServidor.push({
      id: i.id, producto_id: v.producto_id, variante_id: v.id, nombre: v.productos?.nombre || i.nombre || 'Producto',
      sku: prod?.sku_interno || null, imagen: v.foto_url || v.productos?.imagen_principal || null,
      talla: v.talla || i.talla, color: v.color || i.color, cantidad: i.cantidad,
      precio_unitario: i.precio_unitario || 0, es_corrida: !!i.es_corrida,
      reservado: !!i.reservado, solicitud_liberar: !!i.solicitud_liberar, solicitud_apartar: !!i.solicitud_apartar,
    })
  })
  if (!delServidor.length) return
  pc.carrito = delServidor
  try { localStorage.setItem(PC_CARRITO_KEY, JSON.stringify(pc.carrito)) } catch {}
  _pcMarcarSincronizado()
  if (typeof pcActualizarBadgeCarritoTopbar === 'function') pcActualizarBadgeCarritoTopbar()
}

// ── Carrito en vivo ───────────────────────────────────────────
// Mismo mecanismo que el lado panel (ver _iniciarPollCarritoActivo en
// panel.js): sin WebSockets, solo refresca mientras la pestaña "Carrito" está
// abierta -- cada pocos segundos y al instante si el cliente vuelve a esta
// pestaña del navegador -- así ve reflejado lo que la asesora le agregue
// desde el panel de administración.
function pcDetenerPollCarrito() {
  if (window._pcCarritoPollInterval) { clearInterval(window._pcCarritoPollInterval); window._pcCarritoPollInterval = null }
  if (window._pcCarritoPollFocusHandler) { window.removeEventListener('focus', window._pcCarritoPollFocusHandler); window._pcCarritoPollFocusHandler = null }
}

function pcIniciarPollCarrito() {
  pcDetenerPollCarrito()
  const refrescar = () => pcRefrescarCarritoSiCambio()
  window._pcCarritoPollInterval = setInterval(refrescar, 8000)
  window._pcCarritoPollFocusHandler = refrescar
  window.addEventListener('focus', window._pcCarritoPollFocusHandler)
}

async function pcRefrescarCarritoSiCambio() {
  if (pc.tab !== 'carrito' || !pc.sesion?.cliente_id) { pcDetenerPollCarrito(); return }
  if (Date.now() < _pcCerrandoHasta) return   // se está cerrando un pedido: no leer un borrador a medio vaciar
  // No interrumpir si el cliente está escribiendo/editando algo en la pantalla
  const activo = document.activeElement
  if (activo && (activo.tagName === 'INPUT' || activo.tagName === 'TEXTAREA')) return
  // No leer el borrador mientras se está sincronizando (borrado+recreado de items):
  // se vería a medio transicionar y ese estado parcial se pintaría como real.
  if (_pcSyncEnCurso) return
  try {
    const resPoll = await fetch(`${PC_API}/auth/pedidos/${pc.sesion.cliente_id}`, { headers: pcAuthHeaders() })
    if (resPoll.status === 401 || resPoll.status === 403) { pcDetenerPollCarrito(); pcForzarRelogin(); return }
    const ped = resPoll.ok ? await resPoll.json() : null
    // Mismo criterio que en pcRestaurarCarritoDeServidor: borrador Y apartado
    // cuentan como "el carrito en vivo" (ver el comentario ahí).
    const borrador = (Array.isArray(ped) ? ped : []).find(p => p.notas === PC_BORRADOR_MARCA && (p.status === 'borrador' || p.status === 'apartado'))
    const itemsServidor = borrador?.pedido_items || []
    const antes = JSON.stringify(pc.carrito.map(i => [i.variante_id, i.cantidad, i.precio_unitario, !!i.reservado, !!i.solicitud_liberar, !!i.solicitud_apartar]))
    const despues = JSON.stringify(itemsServidor.map(i => [i.variantes?.id, i.cantidad, i.precio_unitario, !!i.reservado, !!i.solicitud_liberar, !!i.solicitud_apartar]))
    if (antes === despues) return  // sin cambios, no tocar el DOM
    // Si lo local todavía no se confirmó sincronizado (ej. un "quitar" reciente
    // cuyo DELETE al servidor sigue en camino), no hay que pisarlo con el
    // estado -viejo- que este poll acaba de leer -- solo reintentar el envío.
    let ultimoSincronizado = null
    try { ultimoSincronizado = localStorage.getItem(PC_CARRITO_SYNCED_KEY) } catch {}
    if (ultimoSincronizado !== null && ultimoSincronizado !== JSON.stringify(pc.carrito)) {
      pcSincronizarCarritoServidorDebounced()
      return
    }
    pc._borradorServerId = borrador?.id || null
    pc.carrito = itemsServidor.map(i => {
      const v = i.variantes
      const prod = pc.productos.find(x => x.id === v?.producto_id)
      return {
        id: i.id, producto_id: v?.producto_id, variante_id: v?.id, nombre: v?.productos?.nombre || i.nombre || 'Producto',
        sku: prod?.sku_interno || null, imagen: v?.foto_url || v?.productos?.imagen_principal || null,
        talla: v?.talla || i.talla, color: v?.color || i.color, cantidad: i.cantidad,
        precio_unitario: i.precio_unitario || 0, es_corrida: !!i.es_corrida,
        reservado: !!i.reservado, solicitud_liberar: !!i.solicitud_liberar, solicitud_apartar: !!i.solicitud_apartar,
      }
    })
    try { localStorage.setItem(PC_CARRITO_KEY, JSON.stringify(pc.carrito)) } catch {}
    _pcMarcarSincronizado()
    if (typeof pcActualizarBadgeCarritoTopbar === 'function') pcActualizarBadgeCarritoTopbar()
    if (pc.tab === 'carrito') renderCarrito()
  } catch (e) { /* silencioso -- se reintenta en el siguiente ciclo */ }
}

// ── CARRITO / HACER PEDIDO ───────────────────────────────────
function renderCarrito(el) {
  el = el || document.getElementById('pc-content')
  if (!el) return
  // Recalcular precios desde datos vivos (corrige $0 de localStorage)
  if (pc.productos.length > 0) {
    const totalPares = pc.carrito.reduce((s, i) => s + i.cantidad, 0)
    // OJO: solo guardar/sincronizar si algún precio realmente cambió. Antes
    // esto llamaba a pcGuardarCarrito() en CADA render -- incluyendo los
    // renders que dispara el poll de 8s al traer el carrito del servidor --
    // lo que disparaba una resincronización (borra+recrea todos los items)
    // sin que el cliente hubiera hecho nada. Eso hacía que el poll de OTRO
    // dispositivo pudiera leer el borrador a medio transicionar y lo pintara
    // como real: pares que "se agregan y quitan solos".
    let huboCambioPrecio = false
    pc.carrito.forEach(item => {
      const p = pc.productos.find(x => x.id === item.producto_id)
      if (!p) return
      const nuevo = item.es_corrida ? precioCorrida(p) : (totalPares >= 6 ? precioM6(p) : precioM3(p))
      if (nuevo !== item.precio_unitario) { item.precio_unitario = nuevo; huboCambioPrecio = true }
    })
    if (huboCambioPrecio) pcGuardarCarrito()
  }
  const total = pc.carrito.reduce((s, i) => s + (i.precio_unitario * i.cantidad), 0)
  const totalPares = pc.carrito.reduce((s, i) => s + i.cantidad, 0)
  const credito = parseFloat(pc.clienteData?.credito_disponible || 0)

  if (pc.carrito.length === 0) {
    el.innerHTML = `
      <div style="text-align:center;padding:60px 20px">
        <p style="font-size:3rem;margin:0 0 16px">🛒</p>
        <p style="font-size:1rem;font-weight:700;color:var(--pc-text-3);margin:0 0 8px">Tu pedido está vacío</p>
        <p style="color:var(--pc-muted);font-size:0.83rem;margin:0 0 24px">Agrega productos desde el catálogo</p>
        <button onclick="pcIrA('catalogo')" class="pc-btn pc-btn-primary">Ver catálogo</button>
      </div>`
    return
  }

  el.innerHTML = `
    <div style="margin-bottom:24px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px">
      <div>
        <h1 style="font-size:1.4rem;font-weight:800;color:var(--pc-text);margin:0 0 4px">Carrito</h1>
        <p style="font-size:0.83rem;color:var(--pc-muted);margin:0">${totalPares} par${totalPares !== 1 ? 'es' : ''} · ${money(total)}</p>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        ${pc.carrito.length > 0 ? `
        <button onclick="pcIrA('catalogo')" class="pc-btn pc-btn-secondary" style="font-size:0.78rem">📋 Ver catálogo</button>` : ''}
      </div>
    </div>

    <div class="pc-cart-layout" style="display:grid;grid-template-columns:1fr 340px;gap:20px;align-items:start">

      <!-- Items del carrito -->
      <div>
        ${(() => {
          const apartados = pc.carrito.filter(i => i.reservado)
          const paresApartados = apartados.reduce((s,i)=>s+i.cantidad, 0)
          const totalApartado = apartados.reduce((s,i)=>s+i.cantidad*i.precio_unitario, 0)
          if (!paresApartados) return ''
          return `<button onclick="pcIrA('apartados')" class="pc-card" style="display:flex;align-items:center;justify-content:space-between;width:100%;text-align:left;border:1px solid #fde68a;background:#fffbeb;padding:14px 16px;margin-bottom:14px;cursor:pointer">
            <span style="font-size:0.88rem;font-weight:700;color:#92400e">🔒 ${paresApartados} par${paresApartados!==1?'es':''} apartado${paresApartados!==1?'s':''} · ${money(totalApartado)}</span>
            <span style="font-size:0.78rem;color:#b45309;font-weight:700">Ver detalle →</span>
          </button>`
        })()}
        ${pc.carrito.filter(i=>!i.reservado).length === 0 ? '' : (() => {
          const normales = pc.carrito.filter(i => !i.es_corrida && !i.reservado)
          const corridas = pc.carrito.filter(i => i.es_corrida && !i.reservado)
          // Agrupar corridas por producto+color
          const corridasAgrupadas = {}
          corridas.forEach(i => {
            const key = i.producto_id + '|' + i.color
            if (!corridasAgrupadas[key]) corridasAgrupadas[key] = { nombre: i.nombre, sku: i.sku, color: i.color, producto_id: i.producto_id, imagen: i.imagen || null, tallas: [], subtotal: 0, precio_unitario: i.precio_unitario, pendiente: i.solicitud_apartar }
            corridasAgrupadas[key].tallas.push({ talla: i.talla, cantidad: i.cantidad, variante_id: i.variante_id })
            corridasAgrupadas[key].subtotal += i.cantidad * i.precio_unitario
          })
          const modoSel = !!pc._seleccionApartadoActivo
          const sel = pc._seleccionApartado || new Set()
          return `<div class="pc-card" style="margin-bottom:16px">
          ${normales.map((item) => {
            const idx = pc.carrito.indexOf(item)
            const pendienteLiberar = item.reservado && item.solicitud_liberar
            const pendienteApartar = !item.reservado && item.solicitud_apartar
            const seleccionable = modoSel && !pendienteApartar
            const marcado = sel.has(item.variante_id)
            return `<div style="display:flex;align-items:center;gap:14px;padding:14px 0;border-bottom:1px solid var(--pc-border);${pendienteLiberar || pendienteApartar ? 'opacity:0.55' : ''}">
              ${seleccionable ? `<input type="checkbox" onchange="pcToggleSeleccionApartado('${item.variante_id}')" ${marcado?'checked':''} style="width:20px;height:20px;accent-color:#E91E8C;cursor:pointer;flex-shrink:0">` : ''}
              ${item.imagen ? `<img src="${esc(zmImg(item.imagen, 128))}" onclick="pcAbrirProducto('${item.producto_id}')" title="Ver producto / agregar más pares" style="width:60px;height:60px;object-fit:cover;border-radius:8px;background:var(--pc-bg-elev);flex-shrink:0;cursor:pointer">` : `<div onclick="pcAbrirProducto('${item.producto_id}')" style="width:60px;height:60px;background:var(--pc-bg-elev);border-radius:8px;flex-shrink:0;cursor:pointer"></div>`}
              <div style="flex:1;min-width:0">
                <p style="font-size:0.95rem;font-weight:800;color:var(--pc-text);margin:0 0 4px">${esc(String(item.nombre || '').split(' ')[0])}</p>
                <p style="font-size:0.78rem;color:var(--pc-text-4);margin:0">Talla ${esc(item.talla)} ${item.color ? '· '+esc(item.color) : ''} · ${item.cantidad} par${item.cantidad !== 1 ? 'es' : ''}</p>
                ${pendienteLiberar ? `<p style="font-size:0.72rem;color:#f59e0b;font-weight:700;margin:2px 0 0">Solicitud de liberación enviada — esperando aprobación</p>` : ''}
                ${pendienteApartar ? `<p style="font-size:0.72rem;color:#f59e0b;font-weight:700;margin:2px 0 0">🙋 Pidiendo apartar — esperando aprobación</p>` : ''}
              </div>
              <div style="text-align:right;flex-shrink:0">
                <p style="font-weight:700;color:var(--pc-text);margin:0 0 4px">${money(item.precio_unitario * item.cantidad)}</p>
                <p style="font-size:0.72rem;color:var(--pc-muted);margin:0">${money(item.precio_unitario)} c/u</p>
                ${pendienteLiberar || pendienteApartar || modoSel ? '' : `<button onclick="pcQuitarDelCarrito(${idx})" style="background:none;border:none;color:#ef4444;cursor:pointer;font-size:0.72rem;padding:2px 0;margin-top:4px">✕ quitar</button>`}
              </div>
            </div>`
          }).join('')}
          ${Object.entries(corridasAgrupadas).map(([key, corrida]) => {
            const pendienteApartar = corrida.pendiente
            const seleccionable = modoSel && !pendienteApartar
            const marcado = sel.has('corrida:'+key)
            return `
          <div style="padding:12px 0;border-bottom:1px solid var(--pc-border);background:rgba(107,27,154,0.06);border-radius:8px;padding:12px;margin-bottom:4px;${pendienteApartar ? 'opacity:0.55' : ''}">
            <div style="display:flex;gap:10px;align-items:flex-start">
              ${seleccionable ? `<input type="checkbox" onchange="pcToggleSeleccionApartado('corrida:${key}')" ${marcado?'checked':''} style="width:20px;height:20px;accent-color:#E91E8C;cursor:pointer;flex-shrink:0;margin-top:4px">` : ''}
              ${corrida.imagen ? `<img src="${esc(zmImg(corrida.imagen, 128))}" onclick="pcAbrirProducto('${corrida.producto_id}')" title="Ver producto / agregar más pares" style="width:52px;height:52px;object-fit:cover;border-radius:8px;background:var(--pc-bg-elev);flex-shrink:0;cursor:pointer">` : `<div onclick="pcAbrirProducto('${corrida.producto_id}')" style="width:52px;height:52px;background:var(--pc-bg-elev);border-radius:8px;flex-shrink:0;cursor:pointer"></div>`}
              <div style="flex:1;min-width:0">
                <div style="display:flex;justify-content:space-between;align-items:flex-start">
                  <div style="flex:1;min-width:0">
                    <p style="font-size:0.95rem;font-weight:800;color:var(--pc-text);margin:0 0 4px">${esc(String(corrida.nombre || '').split(' ')[0])}</p>
                    <p style="font-size:0.75rem;color:#a855f7;font-weight:600;margin:0 0 6px">📦 Corrida · ${esc(corrida.color)}</p>
                    ${pendienteApartar ? `<p style="font-size:0.72rem;color:#f59e0b;font-weight:700;margin:0 0 6px">🙋 Pidiendo apartar — esperando aprobación</p>` : ''}
                  </div>
                  ${pendienteApartar || modoSel ? '' : `<button onclick="pcQuitarCorrida('${key}')" style="background:none;border:none;color:#ef4444;cursor:pointer;font-size:1rem;padding:0 4px;flex-shrink:0">✕</button>`}
                </div>
                <div style="display:flex;justify-content:space-between;align-items:center;margin-top:8px">
                  <span style="font-size:0.75rem;color:var(--pc-text-4)">${money(corrida.precio_unitario)} c/u</span>
                  <div style="display:flex;align-items:center;gap:6px">
                    <button onclick="window.__pcQtyGrupoCorrida('${corrida.producto_id}','${esc(corrida.color)}',-1)"
                      style="background:var(--pc-bg);border:1px solid var(--pc-border-2);color:var(--pc-text-2);border-radius:8px;width:30px;height:30px;cursor:pointer;font-size:1.1rem;font-weight:700">−</button>
                    <span style="min-width:20px;text-align:center;font-weight:800;color:var(--pc-text)">${corrida.tallas.reduce((s,t)=>s+t.cantidad,0)}</span>
                    <button onclick="window.__pcQtyGrupoCorrida('${corrida.producto_id}','${esc(corrida.color)}',1)"
                      style="background:var(--pc-bg);border:1px solid var(--pc-border-2);color:var(--pc-text-2);border-radius:8px;width:30px;height:30px;cursor:pointer;font-size:1.1rem;font-weight:700">+</button>
                  </div>
                  <span style="font-weight:700;color:#a855f7">${money(corrida.subtotal)}</span>
                </div>
              </div>
            </div>
          </div>`}).join('')}
        </div>`
        })()}
        ${pc._seleccionApartadoActivo && (pc._seleccionApartado?.size || 0) > 0 ? `
        <div style="position:sticky;bottom:12px;background:#0f172a;border-radius:12px;padding:14px 18px;display:flex;justify-content:space-between;align-items:center;gap:12px;box-shadow:0 8px 24px rgba(0,0,0,0.25)">
          <span style="color:white;font-weight:700;font-size:0.85rem">${pc._seleccionApartado.size} seleccionado${pc._seleccionApartado.size!==1?'s':''}</span>
          <button onclick="pcEnviarParaApartar()" class="pc-btn pc-btn-primary" style="font-size:0.85rem">🔒 Enviar para apartar</button>
        </div>` : ''}
      </div>

      <!-- Resumen del pedido -->
      ${pc.carrito.length > 0 ? `
      <div class="pc-card pc-cart-summary" style="position:sticky;top:20px">
        <p style="font-weight:700;color:var(--pc-text);margin:0 0 16px">Resumen</p>
        <div style="display:flex;justify-content:space-between;margin-bottom:8px">
          <span style="color:var(--pc-text-4);font-size:0.83rem">${totalPares} pares</span>
          <span style="color:var(--pc-text);font-size:0.83rem">${money(total)}</span>
        </div>
        ${credito > 0 ? `
        <div style="display:flex;justify-content:space-between;margin-bottom:8px">
          <span style="color:#10b981;font-size:0.83rem">Crédito</span>
          <span style="color:#10b981;font-size:0.83rem">-${money(credito)}</span>
        </div>
        <div style="display:flex;justify-content:space-between;margin-bottom:16px;padding-top:8px;border-top:1px solid var(--pc-border)">
          <span style="font-weight:700;color:var(--pc-text)">Total</span>
          <span style="font-weight:700;color:#E91E8C">${money(Math.max(0, total - credito))}</span>
        </div>` : `
        <div style="display:flex;justify-content:space-between;margin-bottom:16px;padding-top:8px;border-top:1px solid var(--pc-border)">
          <span style="font-weight:700;color:var(--pc-text)">Total</span>
          <span style="font-weight:700;color:#E91E8C">${money(total)}</span>
        </div>`}
        ${(() => {
          // Ganancia estimada si revende todo al precio al público (sugerido o su margen)
          let venta = 0, costo = 0
          pc.carrito.forEach(i => {
            const prod = pc.productos.find(x => x.id === i.producto_id)
            if (!prod) return
            venta += pcPrecioPublico(prod) * i.cantidad
            costo += i.precio_unitario * i.cantidad
          })
          if (venta <= 0) return ''
          const gan = venta - costo
          return `<div style="margin-bottom:12px;padding:10px 12px;background:rgba(233,30,140,0.06);border:1px solid rgba(233,30,140,0.2);border-radius:8px">
            <p style="font-size:0.7rem;font-weight:700;text-transform:uppercase;letter-spacing:0.08em;color:#E91E8C;margin:0 0 4px">💰 Si lo revendes</p>
            <p style="font-size:0.8rem;color:var(--pc-text-2);margin:0">Vendiendo todo al precio al público (${money(venta)}) ganas <strong style="color:${gan > 0 ? '#10b981' : '#ef4444'}">${money(gan)}</strong>${costo > 0 ? ` · ${Math.round(gan / costo * 100)}% sobre tu inversión` : ''}</p>
            <button onclick="pcIrA('vender')" style="background:none;border:none;color:var(--pc-muted);font-size:0.72rem;cursor:pointer;padding:4px 0 0;text-decoration:underline">Cambiar mi margen</button>
          </div>`
        })()}
        ${(() => {
          const dir = (pc.clienteData?.direccion || '').trim()
          if (dir) {
            return `<div style="margin-bottom:12px;padding:10px 12px;background:rgba(16,185,129,0.08);border:1px solid rgba(16,185,129,0.25);border-radius:8px">
              <p style="font-size:0.7rem;font-weight:700;text-transform:uppercase;letter-spacing:0.08em;color:#10b981;margin:0 0 4px">📍 Se envía a</p>
              <p style="font-size:0.8rem;color:var(--pc-text-2);margin:0">${esc(dir)}${pc.clienteData?.codigo_postal ? ', CP '+esc(pc.clienteData.codigo_postal) : ''}${pc.clienteData?.ciudad ? ', '+esc(pc.clienteData.ciudad) : ''}</p>
              <button onclick="pcIrA('cuenta')" style="background:none;border:none;color:var(--pc-muted);font-size:0.72rem;cursor:pointer;padding:4px 0 0;text-decoration:underline">Cambiar dirección</button>
            </div>`
          }
          return `<div style="margin-bottom:12px;padding:10px 12px;background:rgba(239,68,68,0.08);border:1px solid rgba(239,68,68,0.25);border-radius:8px">
            <p style="font-size:0.8rem;color:#f87171;font-weight:600;margin:0 0 4px">⚠️ Falta tu dirección de envío</p>
            <button onclick="pcIrA('cuenta')" class="pc-btn pc-btn-secondary" style="font-size:0.78rem;padding:6px 12px">Agregar dirección</button>
          </div>`
        })()}
        <div style="margin-bottom:12px">
          <label style="font-size:0.7rem;font-weight:700;text-transform:uppercase;letter-spacing:0.1em;color:var(--pc-muted);display:block;margin-bottom:6px">Notas del pedido</label>
          <textarea id="pc-notas" class="pc-input" style="height:70px;resize:none" placeholder="Color específico, urgencia, instrucciones..."></textarea>
        </div>
        <button onclick="pcToggleModoSeleccionApartado()" class="pc-btn ${pc._seleccionApartadoActivo ? 'pc-btn-secondary' : 'pc-btn-primary'}" style="width:100%;margin-bottom:8px">
          ${pc._seleccionApartadoActivo ? 'Cancelar selección' : '🔒 Apartar pares específicos'}
        </button>
        ${totalPares < 3 ? `
        <p style="font-size:0.75rem;color:var(--pc-muted);margin:0 0 8px;text-align:center">Pedido mínimo para cerrar: 3 pares (llevas ${totalPares})</p>` : ''}
        <div style="display:flex;gap:8px">
          <button onclick="pcCerrarPedidoDirecto()" class="pc-btn pc-btn-secondary" style="flex:1;font-size:0.78rem" ${totalPares < 3 ? 'disabled title="Pedido mínimo: 3 pares"' : ''}>
            Cerrar pedido
          </button>
          <button onclick="if(confirm('¿Vaciar el carrito?'))pcVaciarCarrito()" class="pc-btn pc-btn-secondary" style="flex:1;font-size:0.78rem">
            Vaciar carrito
          </button>
        </div>
        <p id="pc-pedido-err" style="color:#ef4444;font-size:0.78rem;margin-top:8px;display:none"></p>
        <div id="pc-pago-directo-modal"></div>
      </div>` : ''}
    </div>
  `
}

window.pcDescargarCatalogoPorCategoria = async function(cat, label) {
  _pcEvt('descargar_catalogo', { categoria: cat })
  const msg = document.getElementById('pc-cat-msg-' + cat)
  const card = document.getElementById('pc-cat-card-' + cat)
  const btns = card ? card.querySelectorAll('button') : []
  btns.forEach(b => b.disabled = true)
  if (msg) { msg.style.display = 'block'; msg.textContent = `⏳ Cargando productos...` }

  try {
    const productos = pc.productos.filter(p => p.categoria === cat && p.activo !== false)
    const variantes = pc.variantes
    const cfg = pcCatCfg()
    const conPrecio = cfg.precio !== 'ninguno'

    if (!productos.length) {
      if (msg) msg.textContent = `Sin productos activos en ${label}`
      setTimeout(() => { if (msg) msg.style.display = 'none' }, 3000)
      btns.forEach(b => b.disabled = false)
      return
    }

    // Extrae el código del modelo desde el nombre, ej. "Jv160 Flats con tacon..." → "JV160"
    const _codigoModelo = (nombre) => {
      const m = (nombre || '').trim().match(/^([A-Za-z]+\d+)/)
      return m ? m[1].toUpperCase() : (nombre || '').trim().split(/\s+/)[0]?.toUpperCase() || 'S/C'
    }

    // Solo lo que hay en existencia: un color sin un solo par ya no entra al catálogo (si no, se ofrecen modelos que ya no se pueden surtir).
    // Si por algún motivo el inventario no cargó, no se filtra para no dejar el PDF vacío.
    const _invOk = Array.isArray(pc.inventario) && pc.inventario.length > 0
    const _stockVar = {}
    if (_invOk) pc.inventario.forEach(i => { _stockVar[i.variante_id] = (_stockVar[i.variante_id] || 0) + (parseFloat(i.cantidad) || 0) })
    const _colorConStock = (pid, color) => !_invOk || variantes.some(v => v.producto_id === pid && v.activa !== false && (v.color || '').trim().toUpperCase() === color && (_stockVar[v.id] || 0) > 0)

    const items = []
    productos.forEach(p => {
      const codigo = _codigoModelo(p.nombre)
      const productVars = variantes.filter(v => v.producto_id === p.id && v.activa !== false)
      const colorsSeen = new Set()

      productVars.forEach(v => {
        if (!v.color || colorsSeen.has(v.color.trim().toUpperCase())) return
        if (!_colorConStock(p.id, v.color.trim().toUpperCase())) return
        colorsSeen.add(v.color.trim().toUpperCase())
        const imgUrl = v.foto_url || p.imagen_principal
        if (imgUrl) items.push({ sku: codigo, color: v.color.trim().toUpperCase(), imgUrl, precio: pcPrecioCatalogo(p, cfg) })
      })

      // Modelo sin colores capturados: entra como "ÚNICO" solo si tiene algún par en existencia
      const _sinColores = !productVars.some(v => v.color)
      const _algunStock = !_invOk || productVars.some(v => (_stockVar[v.id] || 0) > 0)
      if (colorsSeen.size === 0 && _sinColores && _algunStock && p.imagen_principal) {
        items.push({ sku: codigo, color: 'ÚNICO', imgUrl: p.imagen_principal, precio: pcPrecioCatalogo(p, cfg) })
      }
    })

    if (!items.length) {
      if (msg) msg.textContent = `Sin modelos con existencia en ${label}`
      setTimeout(() => { if (msg) msg.style.display = 'none' }, 3000)
      btns.forEach(b => b.disabled = false)
      return
    }

    if (msg) msg.textContent = `✏️ Generando catálogo PDF (${items.length} variantes)...`

    if (!window.jspdf) {
      // Se prueba cada fuente por turno (con límite de espera): si una está bloqueada o lenta en el celular de la clienta, sigue con la otra
      const fuentes = ['https://cdnjs.cloudflare.com/ajax/libs/jspdf/2.5.1/jspdf.umd.min.js', 'https://cdn.jsdelivr.net/npm/jspdf@2.5.1/dist/jspdf.umd.min.js', 'https://unpkg.com/jspdf@2.5.1/dist/jspdf.umd.min.js']
      for (const src of fuentes) {
        if (window.jspdf) break
        await new Promise((resolve) => {
          const sc = document.createElement('script')
          const fin = () => { clearTimeout(to); resolve() }
          const to = setTimeout(() => { sc.remove(); resolve() }, 15000)
          sc.src = src; sc.onload = fin; sc.onerror = () => { sc.remove(); fin() }
          document.head.appendChild(sc)
        })
      }
      if (!window.jspdf) throw new Error('No se pudo cargar el generador de PDF. Revisa tu internet o desactiva el bloqueador de anuncios y vuelve a intentar.')
    }
    const { jsPDF } = window.jspdf

    const cols = 2, rows = 3
    const itemsPerPage = cols * rows
    const pageW = 1080, pageH = 1440
    // Nombre del negocio y WhatsApp: se imprimen GRANDES (título y pastilla verde) para que se alcancen a ver; el encabezado crece según lo que lleve
    const _tel = cfg.tel ? (cfg.tel.length === 10 ? cfg.tel.replace(/(\d{3})(\d{3})(\d{4})/, '$1 $2 $3') : cfg.tel) : ''
    const marca = !!(cfg.negocio || _tel)
    const marginX = 40, gapX = 24, gapY = 32
    const marginTop = !marca ? 80 : (cfg.negocio ? (_tel ? 176 : 126) : 150)
    const marginBottom = marca ? 96 : 80
    const cellW = (pageW - marginX * 2 - gapX * (cols - 1)) / cols
    const cellH = (pageH - marginTop - marginBottom - gapY * (rows - 1)) / rows
    const imgH = cellH - (conPrecio ? 70 : 50)   // con precio hay una línea más de texto debajo de la foto

    // Mismo token durante toda la sesión: la foto se baja una sola vez (antes cada descarga las pedía todas de nuevo)
    window._pcImgTok = window._pcImgTok || Date.now()
    const _cargarImg = url => new Promise(resolve => {
      if (!url) return resolve(null)
      const img = new Image(); img.crossOrigin = 'anonymous'
      const to = setTimeout(() => resolve(null), 15000)   // una foto lenta no deja el PDF colgado
      img.onload = () => { clearTimeout(to); resolve(img) }
      img.onerror = () => { clearTimeout(to); resolve(null) }
      img.src = url + (url.includes('?') ? '&' : '?') + '_t=' + window._pcImgTok
    })
    // Baja las fotos de varias en varias (antes una por una: con cientos de modelos tardaba minutos)
    const _cargarVarias = async (urls) => {
      const out = new Array(urls.length)
      let i = 0
      await Promise.all(Array.from({ length: 6 }, async () => { while (i < urls.length) { const k = i++; out[k] = await _cargarImg(urls[k]) } }))
      return out
    }

    const _drawContain = (ctx, img, x, y, w, h) => {
      ctx.save()
      ctx.fillStyle = '#FFFFFF'; ctx.fillRect(x, y, w, h)
      if (img) {
        ctx.beginPath(); ctx.rect(x, y, w, h); ctx.clip()
        const ir = img.naturalWidth / img.naturalHeight, cr = w / h
        let dx, dy, dw, dh
        if (ir > cr) { dw = w; dh = w / ir; dx = x; dy = y + (h - dh) / 2 }
        else          { dh = h; dw = h * ir; dy = y; dx = x + (w - dw) / 2 }
        ctx.drawImage(img, dx, dy, dw, dh)
      } else {
        ctx.fillStyle = '#F3F4F6'; ctx.fillRect(x, y, w, h)
        ctx.fillStyle = '#9CA3AF'; ctx.font = '20px sans-serif'; ctx.textAlign = 'center'
        ctx.fillText('Sin imagen', x + w / 2, y + h / 2)
      }
      ctx.restore()
    }

    const pages = []
    for (let i = 0; i < items.length; i += itemsPerPage) pages.push(items.slice(i, i + itemsPerPage))

    const pdf = new jsPDF({ orientation: 'portrait', unit: 'px', format: [pageW, pageH] })
    let primeraPagina = true
    let _lienzo = null
    const catLabelClean = label.replace(/^[^\s]+\s/, '').toUpperCase()

    for (let pIdx = 0; pIdx < pages.length; pIdx++) {
      if (msg) msg.textContent = `✏️ Generando página ${pIdx + 1} de ${pages.length}...`
      const pageItems = pages[pIdx]

      const canvas = _lienzo || (_lienzo = document.createElement('canvas'))   // un solo lienzo para todas las páginas: cuida la memoria del celular
      canvas.width = pageW; canvas.height = pageH
      const ctx = canvas.getContext('2d')
      const _imgsPag = await _cargarVarias(pageItems.map(it => it.imgUrl))

      ctx.fillStyle = '#FAFAF8'; ctx.fillRect(0, 0, pageW, pageH)

      ctx.textAlign = 'center'
      if (marca) {
        let yy = 56
        if (cfg.negocio) {
          ctx.fillStyle = '#2A1A0E'; ctx.font = '700 40px sans-serif'
          let tam = 40
          while (ctx.measureText(cfg.negocio.toUpperCase()).width > pageW - 120 && tam > 22) { tam -= 2; ctx.font = `700 ${tam}px sans-serif` }
          ctx.fillText(cfg.negocio.toUpperCase(), pageW / 2, yy)
          yy += 36
        }
        ctx.fillStyle = '#8A6A55'; ctx.font = '400 20px sans-serif'; ctx.letterSpacing = '4px'
        ctx.fillText(`CATÁLOGO DE ${catLabelClean}`, pageW / 2, yy)
        ctx.letterSpacing = '0px'
        if (_tel) {
          const txt = 'WhatsApp: ' + _tel
          ctx.font = '700 30px sans-serif'
          const w = ctx.measureText(txt).width + 64, h = 50, x = (pageW - w) / 2, y = yy + 14
          ctx.fillStyle = '#25D366'
          ctx.beginPath(); ctx.moveTo(x + h / 2, y); ctx.lineTo(x + w - h / 2, y); ctx.arc(x + w - h / 2, y + h / 2, h / 2, -Math.PI / 2, Math.PI / 2)
          ctx.lineTo(x + h / 2, y + h); ctx.arc(x + h / 2, y + h / 2, h / 2, Math.PI / 2, -Math.PI / 2); ctx.closePath(); ctx.fill()
          ctx.fillStyle = '#FFFFFF'; ctx.fillText(txt, pageW / 2, y + 35)
        }
        ctx.fillStyle = '#C8967A'
        ctx.fillRect(marginX, marginTop - 12, pageW - marginX * 2, 1.5)
      } else {
        ctx.fillStyle = '#2A1A0E'
        ctx.font = '300 20px sans-serif'
        ctx.letterSpacing = '4px'
        ctx.fillText(`CATÁLOGO DE ${catLabelClean}`, pageW / 2, 38)
        ctx.letterSpacing = '0px'
        ctx.fillStyle = '#C8967A'
        ctx.fillRect(marginX, 48, pageW - marginX * 2, 1.5)
      }

      for (let cellIdx = 0; cellIdx < pageItems.length; cellIdx++) {
        const item = pageItems[cellIdx]
        const colIdx = cellIdx % cols
        const rowIdx = Math.floor(cellIdx / cols)
        const cellX = marginX + colIdx * (cellW + gapX)
        const cellY = marginTop + rowIdx * (cellH + gapY)

        _drawContain(ctx, _imgsPag[cellIdx], cellX, cellY, cellW, imgH)

        ctx.fillStyle = '#E8DDD5'; ctx.fillRect(cellX, cellY + imgH, cellW, 1)

        ctx.fillStyle = '#2A1A0E'; ctx.textAlign = 'center'
        ctx.font = '600 18px sans-serif'
        ctx.fillText(`${item.sku} ${item.color}`, cellX + cellW / 2, cellY + imgH + 26)
        if (item.precio) {
          ctx.fillStyle = '#B3125F'; ctx.font = '700 26px sans-serif'
          ctx.fillText('$' + Math.round(item.precio).toLocaleString('es-MX'), cellX + cellW / 2, cellY + imgH + 58)
        }
      }

      ctx.fillStyle = '#C8967A'
      ctx.fillRect(marginX, pageH - (marca ? 78 : 48), pageW - marginX * 2, 1)

      ctx.textAlign = 'center'
      if (marca) {
        // negocio y WhatsApp otra vez al pie, en letra legible
        ctx.fillStyle = '#4A2E1E'; ctx.font = '700 24px sans-serif'
        ctx.fillText([cfg.negocio, _tel ? 'WhatsApp ' + _tel : ''].filter(Boolean).join('   ·   '), pageW / 2, pageH - 46)
      }
      ctx.fillStyle = '#A07860'
      ctx.font = '300 15px sans-serif'
      ctx.fillText([conPrecio ? 'Precios en MXN, no incluyen envío' : '', `Página ${pIdx + 1} de ${pages.length}`].filter(Boolean).join('   |   '), pageW / 2, pageH - (marca ? 20 : 30))

      const dataUrl = canvas.toDataURL('image/jpeg', 0.90)
      if (!primeraPagina) pdf.addPage([pageW, pageH])
      pdf.addImage(dataUrl, 'JPEG', 0, 0, pageW, pageH)
      primeraPagina = false
    }

    const nombreArchivo = `catalogo_${cat}_${new Date().toISOString().slice(0,10)}.pdf`
    const blob = pdf.output('blob')
    const urlPdf = URL.createObjectURL(blob)
    // Dentro de WhatsApp / Instagram / Facebook el navegador integrado no deja descargar: se abre el PDF para guardarlo desde ahí
    const enApp = /FBAN|FBAV|Instagram|WhatsApp|Line\/|MicroMessenger|; wv\)/i.test(navigator.userAgent || '')
    let descargo = false
    if (!enApp) {
      try { const a = document.createElement('a'); a.href = urlPdf; a.download = nombreArchivo; document.body.appendChild(a); a.click(); a.remove(); descargo = true } catch (er) {}
    }
    if (msg) {
      msg.style.display = 'block'
      msg.innerHTML = (descargo ? '✅ ¡Descargado! ' : '✅ ¡Listo! ') + `<a href="${urlPdf}" target="_blank" rel="noopener" download="${nombreArchivo}" style="color:#E91E8C;font-weight:700;text-decoration:underline">Si no se descargó, toca aquí para abrirlo</a>`
    }
    if (!descargo && !enApp) window.open(urlPdf, '_blank')
    setTimeout(() => URL.revokeObjectURL(urlPdf), 10 * 60 * 1000)

  } catch(e) {
    console.error(e)
    if (msg) { msg.style.display = 'block'; msg.textContent = 'No se pudo generar el PDF: ' + ((e && e.message) || 'intenta de nuevo') }
  } finally {
    btns.forEach(b => b.disabled = false)
  }
}

// Un par ya apartado (reservado=true) no se puede quitar directo -- el stock
// ya se descontó al aprobarlo. En vez de borrarlo, se manda una solicitud de
// liberación: el par se queda en el carrito (marcado como "pendiente") hasta
// que la asesora la apruebe o la niegue desde el panel.
window.pcSolicitarLiberacion = async function(item) {
  if (!item || item.solicitud_liberar) return
  item.solicitud_liberar = true
  renderCarrito()
  if (item.id && pc._borradorServerId) {
    try {
      await fetch(`${PC_API}/pedidos/${pc._borradorServerId}/items/${item.id}/solicitar-liberacion`, { method: 'POST' })
    } catch (e) { /* se reintenta solo en el próximo poll si el servidor no quedó marcado */ }
  }
}

window.pcQuitarDelCarrito = function(idx) {
  const item = pc.carrito[idx]
  if (item && item.reservado) { pcSolicitarLiberacion(item); return }
  pc.carrito.splice(idx, 1)
  pcGuardarCarrito(true)
  renderCarrito()
}

window.pcQuitarCorrida = function(key) {
  const [productoId, color] = key.split('|')
  const delGrupo = pc.carrito.filter(i => i.es_corrida && i.producto_id === productoId && i.color === color)
  const reservados = delGrupo.filter(i => i.reservado)
  const libres = delGrupo.filter(i => !i.reservado)
  reservados.forEach(i => pcSolicitarLiberacion(i))
  if (libres.length) {
    pc.carrito = pc.carrito.filter(i => !libres.includes(i))
    pcGuardarCarrito(true)
  }
  renderCarrito()
}

// ── Selección para "Enviar para apartar" ────────────────────────────────
window.pcToggleModoSeleccionApartado = function() {
  pc._seleccionApartadoActivo = !pc._seleccionApartadoActivo
  pc._seleccionApartado = new Set()
  renderCarrito()
}

window.pcToggleSeleccionApartado = function(key) {
  if (!pc._seleccionApartado) pc._seleccionApartado = new Set()
  if (pc._seleccionApartado.has(key)) pc._seleccionApartado.delete(key)
  else pc._seleccionApartado.add(key)
  renderCarrito()
}

// ── WhatsApp obligatorio para apartar / cerrar pedido ─────────────────────
// Las clientas se registran solo con correo; sin teléfono, los carritos/apartados que
// llegan al panel no tienen forma de contactarse. Antes de apartar o cerrar se pide el
// WhatsApp (se guarda en su cuenta y no se vuelve a pedir).
function pcTelefonoLimpio(v) {
  let d = String(v || '').replace(/\D/g, '')
  if (d.length === 13 && d.startsWith('521')) d = d.slice(3)
  else if (d.length === 12 && d.startsWith('52')) d = d.slice(2)
  return d
}
function pcTieneWhatsapp() { return pcTelefonoLimpio(pc.clienteData?.telefono).length === 10 }

// Resuelve true si la clienta ya tiene (o acaba de capturar) un WhatsApp válido; false si cancela.
window.pcAsegurarWhatsapp = function() {
  if (pcTieneWhatsapp()) return Promise.resolve(true)
  return new Promise(resolve => {
    const ov = document.createElement('div')
    ov.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.55);z-index:99999;display:flex;align-items:center;justify-content:center;padding:20px'
    ov.innerHTML = `
      <div style="background:var(--pc-surface,#fff);color:var(--pc-text,#111);border-radius:16px;max-width:380px;width:100%;padding:24px;box-shadow:0 20px 60px rgba(0,0,0,0.35)">
        <p style="font-size:1.05rem;font-weight:800;margin:0 0 6px">📱 ¿A qué WhatsApp te escribimos?</p>
        <p style="font-size:0.83rem;color:var(--pc-muted,#666);margin:0 0 16px;line-height:1.5">Para confirmar tu apartado y coordinar el pago y el envío necesitamos tu número de WhatsApp.</p>
        <input id="pc-wa-input" type="tel" inputmode="tel" maxlength="20" placeholder="10 dígitos, ej. 4791234567" class="pc-input" style="width:100%;box-sizing:border-box;margin-bottom:8px">
        <p id="pc-wa-err" style="display:none;color:#ef4444;font-size:0.78rem;margin:0 0 8px"></p>
        <div style="display:flex;gap:8px;margin-top:8px">
          <button id="pc-wa-cancel" class="pc-btn" style="flex:1">Cancelar</button>
          <button id="pc-wa-ok" class="pc-btn pc-btn-primary" style="flex:1">Guardar y continuar</button>
        </div>
      </div>`
    document.body.appendChild(ov)
    const input = ov.querySelector('#pc-wa-input'), err = ov.querySelector('#pc-wa-err'), ok = ov.querySelector('#pc-wa-ok')
    const cerrar = v => { ov.remove(); resolve(v) }
    ov.querySelector('#pc-wa-cancel').onclick = () => cerrar(false)
    input.focus()
    const guardar = async () => {
      const tel = pcTelefonoLimpio(input.value)
      if (tel.length !== 10) { err.textContent = 'Escribe los 10 dígitos de tu WhatsApp (con lada, sin +52).'; err.style.display = 'block'; return }
      ok.disabled = true; ok.textContent = 'Guardando...'
      try {
        const res = await fetch(`${PC_API}/clientes/${pc.sesion.cliente_id}`, {
          method: 'PATCH', headers: pcAuthHeaders(), body: JSON.stringify({ telefono: tel })
        })
        if (!res.ok) throw new Error('No se pudo guardar')
        pc.clienteData = Object.assign(pc.clienteData || {}, { telefono: tel })
        cerrar(true)
      } catch (e) {
        err.textContent = 'No se pudo guardar tu número. Intenta de nuevo.'; err.style.display = 'block'
        ok.disabled = false; ok.textContent = 'Guardar y continuar'
      }
    }
    ok.onclick = guardar
    input.addEventListener('keydown', e => { if (e.key === 'Enter') guardar() })
  })
}

window.pcEnviarParaApartar = async function() {
  const sel = pc._seleccionApartado
  if (!sel || !sel.size) return
  if (!(await pcAsegurarWhatsapp())) return
  const btns = document.querySelectorAll('[onclick="pcEnviarParaApartar()"]')
  btns.forEach(b => { b.disabled = true; b.textContent = 'Enviando...' })
  try {
    // Asegurar que el carrito esté sincronizado antes de mandar la solicitud
    // -- si algo local todavía no tiene id real del servidor, la solicitud no
    // podría anclarse al ítem correcto.
    await _pcSincronizarCarritoServidorReal()
    const pedidoId = pc._borradorServerId
    if (!pedidoId) throw new Error('No se pudo sincronizar el carrito')
    const frescos = await fetch(`${PC_API}/pedidos/${pedidoId}/items`).then(r => r.ok ? r.json() : [])
    const idsAEnviar = []
    for (const item of pc.carrito) {
      const key = item.es_corrida ? ('corrida:' + item.producto_id + '|' + item.color) : item.variante_id
      if (!sel.has(key)) continue
      const match = (Array.isArray(frescos) ? frescos : []).find(f => f.variantes?.id === item.variante_id && !f.reservado)
      if (match) idsAEnviar.push(match.id)
    }
    if (!idsAEnviar.length) throw new Error('No se encontraron los ítems en el servidor, intenta de nuevo')
    const res = await fetch(`${PC_API}/pedidos/${pedidoId}/items/solicitar-apartado`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ item_ids: idsAEnviar })
    })
    const data = await res.json()
    if (!data.ok) throw new Error(data.error || 'Error al enviar')
    pc._seleccionApartadoActivo = false
    pc._seleccionApartado = new Set()
    // Refrescar desde el servidor para traer la bandera solicitud_apartar real
    const pedRes = await fetch(`${PC_API}/auth/pedidos/${pc.sesion.cliente_id}`, { headers: pcAuthHeaders() })
    const ped = pedRes.ok ? await pedRes.json() : []
    await pcRestaurarCarritoDeServidor(ped)
    renderCarrito()
  } catch (e) {
    alert('Error: ' + e.message)
  } finally {
    btns.forEach(b => { b.disabled = false; b.textContent = '🔒 Enviar para apartar' })
  }
}

// ── Sección "Apartados" ──────────────────────────────────────────────────
async function renderApartados(el) {
  el = el || document.getElementById('pc-content')
  if (!el) return
  el.innerHTML = '<div style="padding:40px;text-align:center;color:var(--pc-muted)">Cargando...</div>'
  try {
    const pedRes = await fetch(`${PC_API}/auth/pedidos/${pc.sesion.cliente_id}`, { headers: pcAuthHeaders() })
    const ped = pedRes.ok ? await pedRes.json() : []
    const borrador = (Array.isArray(ped) ? ped : []).find(p => p.notas === PC_BORRADOR_MARCA && p.status === 'apartado')
    const items = (borrador?.pedido_items || []).filter(i => i.reservado)
    const total = items.reduce((s,i)=>s+i.cantidad*i.precio_unitario, 0)
    const totalPares = items.reduce((s,i)=>s+i.cantidad, 0)

    if (!items.length) {
      el.innerHTML = `
        <div style="text-align:center;padding:60px 20px">
          <p style="font-size:3rem;margin:0 0 16px">🔒</p>
          <p style="font-size:1rem;font-weight:700;color:var(--pc-text-3);margin:0 0 8px">No tienes pares apartados</p>
          <p style="color:var(--pc-muted);font-size:0.83rem;margin:0 0 24px">Selecciona pares en tu carrito y pide que se te aparten</p>
          <button onclick="pcIrA('carrito')" class="pc-btn pc-btn-primary">Ir al carrito</button>
        </div>`
      return
    }

    el.innerHTML = `
      <div style="margin-bottom:20px">
        <h1 style="font-size:1.4rem;font-weight:800;color:var(--pc-text);margin:0 0 4px">🔒 Apartados</h1>
        <p style="font-size:0.83rem;color:var(--pc-muted);margin:0">${totalPares} par${totalPares!==1?'es':''} · ${money(total)}</p>
      </div>
      <div class="pc-card" style="margin-bottom:16px">
        ${items.map(item => {
          const v = item.variantes || {}
          const pr = v.productos || {}
          const pendiente = item.solicitud_liberar
          return `<div style="display:flex;align-items:center;gap:14px;padding:14px 0;border-bottom:1px solid var(--pc-border);${pendiente?'opacity:0.55':''}">
            ${v.foto_url || pr.imagen_principal ? `<img src="${esc(zmImg(v.foto_url || pr.imagen_principal, 128))}" style="width:60px;height:60px;object-fit:cover;border-radius:8px;background:var(--pc-bg-elev);flex-shrink:0">` : `<div style="width:60px;height:60px;background:var(--pc-bg-elev);border-radius:8px;flex-shrink:0"></div>`}
            <div style="flex:1;min-width:0">
              <p style="font-size:0.95rem;font-weight:800;color:var(--pc-text);margin:0 0 4px">${esc(String(pr.nombre || item.nombre || '').split(' ')[0])}</p>
              <p style="font-size:0.78rem;color:var(--pc-text-4);margin:0">Talla ${esc(v.talla || item.talla)} ${item.color ? '· '+esc(item.color) : ''} · ${item.cantidad} par${item.cantidad!==1?'es':''}</p>
              ${pendiente ? `<p style="font-size:0.72rem;color:#f59e0b;font-weight:700;margin:2px 0 0">Solicitud de liberación enviada — esperando aprobación</p>` : ''}
            </div>
            <div style="text-align:right;flex-shrink:0">
              <p style="font-weight:700;color:var(--pc-text);margin:0 0 4px">${money(item.precio_unitario * item.cantidad)}</p>
              ${pendiente ? '' : `<button onclick="pcPedirQuitarApartado('${item.id}')" style="background:none;border:none;color:#ef4444;cursor:pointer;font-size:0.72rem;padding:2px 0">pedir quitar este par</button>`}
            </div>
          </div>`
        }).join('')}
      </div>
      <button onclick="pcAbrirCerrarApartado('${borrador.id}', ${total})" class="pc-btn pc-btn-primary" style="width:100%;font-size:0.95rem;padding:14px">Cerrar pedido — ${money(total)}</button>
      <button onclick="pcAbrirComprobantes('${borrador.id}')" class="pc-btn pc-btn-secondary" style="width:100%;margin-top:10px;font-size:0.85rem">📎 Subir comprobante de pago o anticipo</button>
      <div id="pc-cerrar-apartado-modal"></div>
    `
  } catch (e) {
    el.innerHTML = `<div style="padding:40px;color:#ef4444;text-align:center">Error al cargar apartados</div>`
  }
}

window.pcPedirQuitarApartado = async function(itemId) {
  if (!confirm('¿Pedir que se quite este par de tu apartado?')) return
  try {
    const pedRes = await fetch(`${PC_API}/auth/pedidos/${pc.sesion.cliente_id}`, { headers: pcAuthHeaders() })
    const ped = pedRes.ok ? await pedRes.json() : []
    const borrador = (Array.isArray(ped) ? ped : []).find(p => p.notas === PC_BORRADOR_MARCA && p.status === 'apartado')
    if (!borrador) return
    await fetch(`${PC_API}/pedidos/${borrador.id}/items/${itemId}/solicitar-liberacion`, { method: 'POST' })
    renderApartados()
  } catch (e) { alert('Error: ' + e.message) }
}

window.pcAbrirCerrarApartado = function(pedidoId, total) {
  const modal = document.getElementById('pc-cerrar-apartado-modal')
  if (!modal) return
  modal.innerHTML = `
    <div style="position:fixed;inset:0;background:rgba(0,0,0,0.5);z-index:1000;display:flex;align-items:center;justify-content:center;padding:20px" onclick="if(event.target===this) this.remove()">
      <div class="pc-card" style="max-width:400px;width:100%;padding:24px">
        <h3 style="margin:0 0 6px;font-size:1.1rem;color:var(--pc-text)">Cerrar pedido — ${money(total)}</h3>
        <p style="font-size:0.82rem;color:var(--pc-muted);margin:0 0 18px">¿Cómo vas a pagar?</p>
        <button id="pc-pago-btn-transferencia" onclick="pcCerrarApartadoConPago('${pedidoId}','transferencia')" class="pc-btn pc-btn-secondary" style="width:100%;margin-bottom:10px;text-align:left;padding:14px">🏦 Transferencia o pago en OXXO</button>
        <button id="pc-pago-btn-tarjeta" onclick="pcCerrarApartadoConPago('${pedidoId}','tarjeta')" class="pc-btn pc-btn-secondary" style="width:100%;text-align:left;padding:14px">💳 Tarjeta — te genero un link de pago</button>
        <div id="pc-cerrar-apartado-resultado" style="margin-top:16px"></div>
      </div>
    </div>`
}

window.pcCerrarApartadoConPago = async function(pedidoId, formaPago) {
  const resultado = document.getElementById('pc-cerrar-apartado-resultado')
  if (resultado) resultado.innerHTML = '<p style="text-align:center;color:var(--pc-muted);font-size:0.85rem">Un momento...</p>'
  // Deshabilitar los dos botones de inmediato -- antes se podía dar clic en
  // "Transferencia" DESPUÉS de ya haber cerrado con "Tarjeta" (o viceversa),
  // lo que tronaba con "solo se puede cerrar un pedido que ya está apartado"
  // porque el pedido ya había dejado de estar en status='apartado'.
  ;['pc-pago-btn-transferencia', 'pc-pago-btn-tarjeta'].forEach(id => {
    const b = document.getElementById(id)
    if (b) { b.disabled = true; b.style.opacity = '0.5'; b.style.pointerEvents = 'none' }
  })
  // Los items para MercadoPago se toman ANTES de vaciar pc.carrito más abajo
  // -- si no, se manda un array vacío (el backend igual lo resuelve por
  // pedido_id como respaldo, pero no hay que depender de eso).
  const itemsParaMP = pc.carrito.filter(i => i.reservado).map(i => ({ nombre: i.nombre, cantidad: i.cantidad, precio: i.precio_unitario }))
  try {
    const res = await fetch(`${PC_API}/pedidos/${pedidoId}/cerrar-apartado`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ forma_pago: formaPago })
    })
    const data = await res.json()
    if (!data.ok) {
      if (/ya está apartado/i.test(data.error || '')) {
        if (resultado) resultado.innerHTML = `<p style="font-size:0.85rem;color:var(--pc-text)">Este pedido ya se cerró antes. Si necesitas cambiar la forma de pago, escríbenos por WhatsApp.</p>`
        return
      }
      throw new Error(data.error || 'Error al cerrar el pedido')
    }

    // El pedido que se acaba de cerrar YA NO es "el carrito en vivo" (el
    // backend le quitó la marca de carrito-respaldo) -- si se sigue usando
    // como referencia local, lo próximo que la clienta agregue se mezclaría
    // con un pedido ya cerrado. Se limpia para que el próximo cambio de
    // carrito cree un borrador nuevo desde cero.
    if (pc._borradorServerId === pedidoId) {
      pc.carrito = []
      pc._borradorServerId = null
      try { localStorage.setItem(PC_CARRITO_KEY, JSON.stringify(pc.carrito)) } catch {}
      _pcMarcarSincronizado()
      if (typeof pcActualizarBadgeCarritoTopbar === 'function') pcActualizarBadgeCarritoTopbar()
    }
    if (pc.sesion?.cliente_id) {
      const rp = await fetch(`${PC_API}/auth/pedidos/${pc.sesion.cliente_id}`, { headers: pcAuthHeaders() }).catch(() => null)
      if (rp?.ok) {
        const todos = await rp.json()
        pc.pedidos = Array.isArray(todos) ? todos.filter(p => p.notas !== PC_BORRADOR_MARCA) : todos
      }
    }

    if (formaPago === 'transferencia') {
      const cfg = await fetch(`${PC_API}/config/pago-transferencia`).then(r => r.json()).catch(() => ({}))
      if (!cfg.clabe) {
        if (resultado) resultado.innerHTML = `<p style="font-size:0.85rem;color:var(--pc-text)">Tu pedido quedó marcado como pendiente de pago. Contáctanos por WhatsApp para darte los datos de la transferencia.</p>`
      } else if (resultado) {
        resultado.innerHTML = `
          <div style="background:var(--pc-bg-elev);border-radius:10px;padding:14px">
            <p style="font-size:0.78rem;color:var(--pc-muted);margin:0 0 8px">Transferencia bancaria:</p>
            <p style="font-size:0.85rem;margin:0 0 4px"><strong>Banco:</strong> ${esc(cfg.banco)}</p>
            <p style="font-size:0.85rem;margin:0 0 4px"><strong>CLABE:</strong> ${esc(cfg.clabe)}</p>
            ${cfg.cuenta ? `<p style="font-size:0.85rem;margin:0 0 4px"><strong>Cuenta (sin CLABE):</strong> ${esc(cfg.cuenta)}</p>` : ''}
            <p style="font-size:0.85rem;margin:0 0 10px"><strong>Titular:</strong> ${esc(cfg.titular)}</p>
            ${cfg.tarjeta_oxxo ? `
            <p style="font-size:0.78rem;color:var(--pc-muted);margin:10px 0 8px;border-top:1px solid var(--pc-border);padding-top:10px">O deposita en OXXO a esta tarjeta:</p>
            <p style="font-size:0.85rem;margin:0"><strong>Tarjeta:</strong> ${esc(cfg.tarjeta_oxxo)}</p>
            <p style="font-size:0.85rem;margin:0"><strong>Titular:</strong> ${esc(cfg.titular)}</p>` : ''}
          </div>
          <p style="font-size:0.78rem;color:var(--pc-muted);margin:10px 0 8px">Cuando hagas la transferencia, sube aquí tu comprobante (captura, foto o PDF).</p>
          <button onclick="pcAbrirComprobantes('${pedidoId}')" class="pc-btn pc-btn-primary" style="width:100%;font-size:0.85rem">📎 Subir comprobante</button>`
      }
    } else {
      const mpRes = await fetch(`${PC_API}/pagos/crear-preferencia`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          pedido_id: pedidoId,
          items: itemsParaMP,
          cliente: { nombre: pc.clienteData?.nombre || '', email: pc.clienteData?.email || '' }
        })
      })
      const mpData = await mpRes.json()
      if (mpData.init_point && resultado) {
        resultado.innerHTML = `<a href="${mpData.init_point}" target="_blank" class="pc-btn pc-btn-primary" style="width:100%;text-align:center;display:block">Ir a pagar con MercadoPago →</a>`
      } else if (resultado) {
        resultado.innerHTML = `<p style="font-size:0.85rem;color:#ef4444">No se pudo generar el link de pago. Intenta de nuevo o contáctanos.</p>`
      }
    }
  } catch (e) {
    if (resultado) resultado.innerHTML = `<p style="font-size:0.85rem;color:#ef4444">Error: ${e.message}</p>`
  }
}

// "Cerrar pedido" desde el carrito directo (sin pasar por apartado/aprobación
// manual) -- para la clienta que no quiere apartar par por par, sino pagar
// de una vez todo lo que lleva. Crea el pedido igual que antes, pero en vez
// de solo avisar "te contactaremos" ahora le abre las opciones de pago
// (transferencia/tarjeta) al instante, igual que en Apartados.
let _pcCerrandoHasta = 0   // evita crear el mismo pedido dos veces por doble clic o reintento
window.pcCerrarPedidoDirecto = async function() {
  if (Date.now() < _pcCerrandoHasta) return
  const notas = document.getElementById('pc-notas')?.value?.trim() || ''
  const errEl = document.getElementById('pc-pedido-err')
  if (pc.carrito.length === 0) return
  const totalParesCierre = pc.carrito.reduce((s, i) => s + (i.cantidad || 0), 0)
  if (totalParesCierre < 3) {
    if (errEl) { errEl.textContent = `Pedido mínimo para cerrar: 3 pares (llevas ${totalParesCierre})`; errEl.style.display = 'block' }
    return
  }
  if (!pc.sesion?.cliente_id) { if (errEl) { errEl.textContent = 'Sin sesión activa'; errEl.style.display = 'block' } return }
  if (!(await pcAsegurarWhatsapp())) return
  const direccion = (pc.clienteData?.direccion || '').trim()
  if (!direccion) {
    if (errEl) { errEl.textContent = 'Agrega tu dirección de envío en Mi cuenta antes de cerrar el pedido'; errEl.style.display = 'block' }
    return
  }
  const direccionEnvio = `${direccion}${pc.clienteData?.codigo_postal ? ', CP '+pc.clienteData.codigo_postal : ''}${pc.clienteData?.ciudad ? ', '+pc.clienteData.ciudad : ''}${pc.clienteData?.estado ? ', '+pc.clienteData.estado : ''}`

  const totalBruto = pc.carrito.reduce((s, i) => s + (i.precio_unitario * i.cantidad), 0)
  const creditoDisponible = parseFloat(pc.clienteData?.credito_disponible || 0)
  const creditoAplicado = Math.max(0, Math.min(creditoDisponible, totalBruto))
  const total = totalBruto - creditoAplicado
  const itemsParaMP = pc.carrito.map(i => ({ nombre: i.nombre, cantidad: i.cantidad, precio: i.precio_unitario }))
  const carritoParaEnvio = pc.carrito.map(i => ({ variante_id: i.variante_id, cantidad: i.cantidad }))

  const btn = document.querySelector('[onclick="pcCerrarPedidoDirecto()"]')
  if (btn) { btn.textContent = 'Enviando...'; btn.disabled = true }
  _pcCerrandoHasta = Date.now() + 90000   // 90 s de "ya se está enviando"; se libera solo si falla

  try {
    // OJO: "/pedidos" SIN diagonal final -- ver el comentario en
    // pcSincronizarCarritoServidor. Sin la diagonal, el navegador bloqueaba
    // por CORS al seguir la redirección de FastAPI, y el pedido nunca se
    // llegaba a crear -- aunque el cliente viera "Enviando..." y no un error.
    const res = await fetch(`${PC_API}/pedidos/`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        cliente_id: pc.sesion.cliente_id,
        total,
        credito_aplicado: creditoAplicado,
        status: 'pendiente_pago',
        canal: 'portal_mayoreo',
        comentarios: notas,
        direccion_envio: direccionEnvio,
        items: pc.carrito.map(i => ({
          variante_id: i.variante_id,
          nombre: i.nombre,
          talla: i.talla,
          color: i.color,
          cantidad: i.cantidad,
          precio_unitario: i.precio_unitario,
          subtotal: i.cantidad * i.precio_unitario,
          es_corrida: !!i.es_corrida,
        }))
      })
    })
    if (res.ok) {
      const data = await res.json()
      const nuevoPedidoId = Array.isArray(data) ? data[0]?.id : data?.id
      if (creditoAplicado > 0 && pc.clienteData) {
        pc.clienteData.credito_disponible = Math.max(0, creditoDisponible - creditoAplicado)
      }
      pc.carrito = []
      pcGuardarCarrito(true)
      // Recargar pedidos (filtrando el borrador que respaldaba el carrito)
      if (pc.sesion?.cliente_id) {
        const rp = await fetch(`${PC_API}/auth/pedidos/${pc.sesion.cliente_id}`)
        if (rp.ok) {
          const todos = await rp.json()
          pc.pedidos = Array.isArray(todos) ? todos.filter(p => p.notas !== PC_BORRADOR_MARCA) : todos
        }
      }
      if (nuevoPedidoId) pcAbrirPagoDirecto(nuevoPedidoId, total, itemsParaMP, carritoParaEnvio, 0)
      else pcMostrarExito('¡Pedido enviado! Te contactaremos para coordinar el pago y envío.')
      if (btn) { btn.textContent = 'Cerrar pedido'; btn.disabled = false }
    } else {
      _pcCerrandoHasta = 0
      const d = await res.json()
      if (errEl) { errEl.textContent = d.error || 'Error al enviar el pedido'; errEl.style.display = 'block' }
      if (btn) { btn.textContent = 'Cerrar pedido'; btn.disabled = false }
    }
  } catch(e) {
    _pcCerrandoHasta = 0
    if (errEl) { errEl.textContent = 'Error conectando con el servidor'; errEl.style.display = 'block' }
    if (btn) { btn.textContent = 'Cerrar pedido'; btn.disabled = false }
  }
}

// Entrada única para un pedido recién creado (o uno pendiente que se retoma
// desde "Mis pedidos" vía pcContinuarPago): si todavía no tiene envío
// elegido, primero pregunta envío (calculado por peso o "por cobrar");
// si ya lo tiene (costoEnvioActual > 0), brinca directo a forma de pago.
// Antes esto brincaba siempre directo a "¿cómo vas a pagar?" sin preguntar
// nada de envío -- el envío con costo (calculado o "por cobrar") solo se
// armó del lado del panel admin (Carritos), no en el propio portal del
// cliente, así que una clienta que cerraba su pedido y elegía transferencia
// nunca veía la pregunta de envío y el pedido se quedaba sin cobrarlo.
window.pcAbrirPagoDirecto = function(pedidoId, total, itemsParaMP, carritoItems, costoEnvioActual) {
  window._pcItemsParaMPTemp = itemsParaMP  // evita tener que serializar el array dentro de un onclick
  if (costoEnvioActual > 0) {
    pcMostrarPasoPago(pedidoId, total, itemsParaMP)
  } else {
    pcMostrarPasoEnvio(pedidoId, total, itemsParaMP, carritoItems || [])
  }
}

// Mismo cálculo que el panel admin (ver _pesoTotalCarritoKg/_repartirEnCajas
// en panel.js): peso_gramos de cada producto × cantidad, repartido en cajas
// de hasta el máximo del último escalón, cada caja cobrada con la misma tabla.
function _pcPesoTotalKg(items) {
  if (!items || !pc.variantes || !pc.productos) return 0
  let gramos = 0
  items.forEach(item => {
    if ((item.cantidad || 0) <= 0) return
    const v = pc.variantes.find(vv => vv.id === item.variante_id)
    const prod = v ? pc.productos.find(p => p.id === v.producto_id) : null
    gramos += (prod?.peso_gramos || 0) * item.cantidad
  })
  return gramos / 1000
}

function _pcTarifaPorCajaKg(pesoCajaKg, tiers) {
  const orden = [...tiers].sort((a, b) => a.max_kg - b.max_kg)
  for (const t of orden) {
    if (pesoCajaKg <= t.max_kg) return t.precio
  }
  return orden.length ? orden[orden.length - 1].precio : 0
}

// FedEx no acepta cajas de más de 30kg (a diferencia de Estafeta, que sí
// cubre el escalón de 30-50kg en una sola caja) -- si el pedido pesa más de
// 30kg y se manda por FedEx, se reparte en varias cajas de máximo 30kg cada
// una, cada una cobrada con la misma tabla de tarifas.
const PC_FEDEX_MAX_KG_POR_CAJA = 30

function _pcRepartirEnCajas(pesoTotalKg, tiers, paqueteria) {
  const maxCajaTiers = Math.max(...tiers.map(t => t.max_kg))
  const maxCaja = paqueteria === 'FedEx' ? Math.min(PC_FEDEX_MAX_KG_POR_CAJA, maxCajaTiers) : maxCajaTiers
  let restante = pesoTotalKg
  const cajas = []
  while (restante > 0.001) {
    const pesoCaja = Math.min(restante, maxCaja)
    cajas.push({ peso: pesoCaja, precio: _pcTarifaPorCajaKg(pesoCaja, tiers) })
    restante -= pesoCaja
  }
  return cajas
}

window.pcMostrarPasoEnvio = function(pedidoId, totalProductos, itemsParaMP, carritoItems) {
  window._pcEnvioTemp = { pedidoId, totalProductos, itemsParaMP, carritoItems }
  let modal = document.getElementById('pc-pago-directo-modal')
  if (!modal) { modal = document.createElement('div'); modal.id = 'pc-pago-directo-modal'; document.body.appendChild(modal) }
  modal.innerHTML = `
    <div style="position:fixed;inset:0;background:rgba(0,0,0,0.5);z-index:1000;display:flex;align-items:center;justify-content:center;padding:20px" onclick="if(event.target===this) pcCerrarPagoDirecto()">
      <div class="pc-card" style="max-width:420px;width:100%;padding:24px;max-height:90vh;overflow-y:auto">
        <h3 style="margin:0 0 6px;font-size:1.1rem;color:var(--pc-text)">📦 ¿Cómo quieres tu envío?</h3>
        <p style="font-size:0.82rem;color:var(--pc-muted);margin:0 0 16px">Tu pedido de ${money(totalProductos)} ya quedó guardado -- elige el envío antes de pagar.</p>

        <div style="background:var(--pc-bg-elev);border-radius:10px;padding:14px;margin-bottom:12px">
          <p style="font-size:0.85rem;font-weight:700;color:var(--pc-text);margin:0 0 8px">1. Envío calculado (por peso)</p>
          <div style="display:flex;gap:8px;align-items:center;margin-bottom:8px">
            <select id="pc-envio-paqueteria-calc" class="pc-input" style="flex:1">
              <option value="Estafeta">Estafeta</option>
              <option value="FedEx">FedEx</option>
            </select>
            <button onclick="pcCalcularEnvioDirecto()" class="pc-btn pc-btn-secondary" style="font-size:0.8rem;padding:10px 14px;white-space:nowrap">🧮 Calcular</button>
          </div>
          <p id="pc-envio-calc-resultado" style="font-size:0.78rem;color:var(--pc-muted);margin:0"></p>
          <button id="pc-envio-usar-calc" onclick="pcUsarEnvioCalculadoDirecto()" class="pc-btn pc-btn-primary" style="width:100%;margin-top:10px;display:none">Usar este envío</button>
        </div>

        <div style="background:var(--pc-bg-elev);border-radius:10px;padding:14px;margin-bottom:16px">
          <p style="font-size:0.85rem;font-weight:700;color:var(--pc-text);margin:0 0 8px">2. Enviar por cobrar</p>
          <p style="font-size:0.76rem;color:var(--pc-muted);margin:0 0 8px">Pagas directo a la paquetería cuando llegue -- aquí no se te cobra nada por el envío.</p>
          <div style="display:flex;gap:8px">
            <input id="pc-envio-paqueteria-cobrar" class="pc-input" placeholder="¿Cuál paquetería?" style="flex:1">
            <button onclick="pcUsarEnvioPorCobrarDirecto()" class="pc-btn pc-btn-secondary" style="font-size:0.8rem;padding:10px 14px;white-space:nowrap">Usar</button>
          </div>
        </div>

        <p id="pc-envio-elegido" style="font-size:0.8rem;margin:0 0 14px"></p>

        <button onclick="pcOmitirEnvioDirecto()" style="background:none;border:none;color:var(--pc-muted);font-size:0.76rem;cursor:pointer;text-decoration:underline;width:100%;text-align:center;padding:6px">Coordinar el envío después →</button>
      </div>
    </div>`
}

window.pcCalcularEnvioDirecto = async function() {
  const t = window._pcEnvioTemp
  const resultado = document.getElementById('pc-envio-calc-resultado')
  const btnUsar = document.getElementById('pc-envio-usar-calc')
  if (!t || !resultado || !btnUsar) return
  resultado.style.color = 'var(--pc-muted)'
  resultado.textContent = 'Calculando...'
  btnUsar.style.display = 'none'
  try {
    const cfg = await fetch(`${PC_API}/config/envio`).then(r => r.json())
    const tiers = cfg.mayoreo_tiers
    if (!tiers || !tiers.length) {
      resultado.style.color = '#ef4444'
      resultado.textContent = '❌ No se pudo cargar la configuración de tarifas.'
      return
    }
    const pesoKg = _pcPesoTotalKg(t.carritoItems)
    if (pesoKg <= 0) {
      resultado.style.color = '#ef4444'
      resultado.textContent = '❌ No se pudo calcular el peso de tu pedido. Escríbenos por WhatsApp para calcularlo a mano.'
      return
    }
    const paqueteria = document.getElementById('pc-envio-paqueteria-calc').value
    const cajas = _pcRepartirEnCajas(pesoKg, tiers, paqueteria)
    const total = cajas.reduce((s, c) => s + c.precio, 0)
    t._envioCalcActual = { pesoKg, cajas, total }
    resultado.style.color = 'var(--pc-muted)'
    resultado.innerHTML = `Peso total: <strong>${pesoKg.toFixed(2)}kg</strong> · ${cajas.length} caja${cajas.length !== 1 ? 's' : ''}: ` +
      cajas.map((c, i) => `#${i+1} ${c.peso.toFixed(1)}kg → $${c.precio}`).join(' + ') +
      ` = <strong>$${total} MXN</strong>`
    btnUsar.style.display = ''
  } catch (e) {
    resultado.style.color = '#ef4444'
    resultado.textContent = 'Error calculando el envío.'
  }
}

window.pcUsarEnvioCalculadoDirecto = async function() {
  const t = window._pcEnvioTemp
  if (!t || !t._envioCalcActual) return
  const paqueteria = document.getElementById('pc-envio-paqueteria-calc').value
  await pcConfirmarEnvioDirecto(t._envioCalcActual.total, `✅ Envío calculado por ${paqueteria}: $${t._envioCalcActual.total} MXN.`)
}

window.pcUsarEnvioPorCobrarDirecto = async function() {
  const paqueteria = (document.getElementById('pc-envio-paqueteria-cobrar').value || '').trim()
  if (!paqueteria) { alert('Escribe el nombre de la paquetería.'); return }
  await pcConfirmarEnvioDirecto(0, `📦 Envío por cobrar vía ${paqueteria} -- pagas directo a la paquetería.`, `Envío por cobrar vía ${paqueteria}`)
}

window.pcOmitirEnvioDirecto = async function() {
  const t = window._pcEnvioTemp
  if (!t) return
  // Se marca para que el panel avise que este pedido se quedó sin costo de
  // envío a propósito (la clienta pidió coordinarlo después) y no se
  // confunda con un pedido que simplemente nunca tuvo el paso de envío.
  try {
    await fetch(`${PC_API}/pedidos/${t.pedidoId}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ envio_pendiente_coordinar: true })
    })
  } catch (e) {}
  pcMostrarPasoPago(t.pedidoId, t.totalProductos, t.itemsParaMP)
}

async function pcConfirmarEnvioDirecto(envio, mensaje, comentarios) {
  const t = window._pcEnvioTemp
  if (!t) return
  const elegido = document.getElementById('pc-envio-elegido')
  if (elegido) { elegido.style.color = '#166534'; elegido.textContent = mensaje }
  const nuevoTotal = t.totalProductos + envio
  const patch = { costo_envio: envio, total: nuevoTotal, envio_pendiente_coordinar: false }
  if (comentarios) patch.comentarios = comentarios
  try {
    await fetch(`${PC_API}/pedidos/${t.pedidoId}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(patch)
    })
  } catch (e) {}
  const itemsConEnvio = envio > 0 ? [...t.itemsParaMP, { nombre: 'Envío', cantidad: 1, precio: envio }] : t.itemsParaMP
  setTimeout(() => pcMostrarPasoPago(t.pedidoId, nuevoTotal, itemsConEnvio), 700)
}

// Pantalla de forma de pago (transferencia/tarjeta) para un pedido que ya
// nace en pendiente_pago -- a diferencia de Apartados, aquí no hay que
// llamar cerrar-apartado, solo guardar la forma de pago elegida.
window.pcMostrarPasoPago = function(pedidoId, total, itemsParaMP) {
  _pcEvt('begin_checkout', { value: Math.round(parseFloat(total) || 0), currency: 'MXN' })
  window._pcItemsParaMPTemp = itemsParaMP  // evita tener que serializar el array dentro de un onclick
  let modal = document.getElementById('pc-pago-directo-modal')
  if (!modal) { modal = document.createElement('div'); modal.id = 'pc-pago-directo-modal'; document.body.appendChild(modal) }
  // Cerrar este modal (por la X, el fondo, o "pagar después") manda a "Mis
  // pedidos" en vez de solo desaparecer -- antes, si la clienta se
  // arrepentía de elegir forma de pago y cerraba el modal, su carrito ya
  // estaba vacío (se vació antes de abrir este modal) y no había ninguna
  // pista de que su pedido sí se guardó, solo que ya no estaba en el
  // carrito -- tenía que adivinar que ahora vivía en "Mis pedidos".
  modal.innerHTML = `
    <div style="position:fixed;inset:0;background:rgba(0,0,0,0.5);z-index:1000;display:flex;align-items:center;justify-content:center;padding:20px" onclick="if(event.target===this) pcCerrarPagoDirecto()">
      <div class="pc-card" style="max-width:400px;width:100%;padding:24px">
        <h3 style="margin:0 0 6px;font-size:1.1rem;color:var(--pc-text)">✅ ¡Pedido guardado! — ${money(total)}</h3>
        <p style="font-size:0.82rem;color:var(--pc-muted);margin:0 0 4px">Tu carrito se vació porque este pedido ya quedó registrado -- lo vas a encontrar en <strong>Mis pedidos</strong> aunque cierres esta ventana sin elegir forma de pago todavía.</p>
        <p style="font-size:0.82rem;color:var(--pc-muted);margin:0 0 18px">¿Cómo vas a pagar?</p>
        <button onclick="pcElegirPagoDirecto('${pedidoId}','transferencia')" class="pc-btn pc-btn-secondary" style="width:100%;margin-bottom:10px;text-align:left;padding:14px">🏦 Transferencia o pago en OXXO</button>
        <button onclick="pcElegirPagoDirecto('${pedidoId}','tarjeta')" class="pc-btn pc-btn-secondary" style="width:100%;text-align:left;padding:14px">💳 Tarjeta — te genero un link de pago</button>
        <div id="pc-pago-directo-resultado" style="margin-top:16px"></div>
        <button onclick="pcCerrarPagoDirecto()" class="pc-btn pc-btn-secondary" style="width:100%;margin-top:14px;background:none">Pagar después — ver mi pedido</button>
      </div>
    </div>`
}

window.pcCerrarPagoDirecto = function() {
  const modal = document.getElementById('pc-pago-directo-modal')
  if (modal) modal.remove()
  pcIrA('pedidos')
}

window.pcElegirPagoDirecto = async function(pedidoId, formaPago) {
  const itemsParaMP = window._pcItemsParaMPTemp || []
  const resultado = document.getElementById('pc-pago-directo-resultado')
  if (resultado) resultado.innerHTML = '<p style="text-align:center;color:var(--pc-muted);font-size:0.85rem">Un momento...</p>'
  try {
    await fetch(`${PC_API}/pedidos/${pedidoId}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ forma_pago: formaPago })
    })
    if (formaPago === 'transferencia') {
      const cfg = await fetch(`${PC_API}/config/pago-transferencia`).then(r => r.json()).catch(() => ({}))
      if (!cfg.clabe) {
        if (resultado) resultado.innerHTML = `<p style="font-size:0.85rem;color:var(--pc-text)">Contáctanos por WhatsApp para darte los datos de la transferencia.</p>`
      } else if (resultado) {
        resultado.innerHTML = `
          <div style="background:var(--pc-bg-elev);border-radius:10px;padding:14px">
            <p style="font-size:0.78rem;color:var(--pc-muted);margin:0 0 8px">Transferencia bancaria:</p>
            <p style="font-size:0.85rem;margin:0 0 4px"><strong>Banco:</strong> ${esc(cfg.banco)}</p>
            <p style="font-size:0.85rem;margin:0 0 4px"><strong>CLABE:</strong> ${esc(cfg.clabe)}</p>
            ${cfg.cuenta ? `<p style="font-size:0.85rem;margin:0 0 4px"><strong>Cuenta (sin CLABE):</strong> ${esc(cfg.cuenta)}</p>` : ''}
            <p style="font-size:0.85rem;margin:0 0 10px"><strong>Titular:</strong> ${esc(cfg.titular)}</p>
            ${cfg.tarjeta_oxxo ? `
            <p style="font-size:0.78rem;color:var(--pc-muted);margin:10px 0 8px;border-top:1px solid var(--pc-border);padding-top:10px">O deposita en OXXO a esta tarjeta:</p>
            <p style="font-size:0.85rem;margin:0"><strong>Tarjeta:</strong> ${esc(cfg.tarjeta_oxxo)}</p>
            <p style="font-size:0.85rem;margin:0"><strong>Titular:</strong> ${esc(cfg.titular)}</p>` : ''}
          </div>
          <p style="font-size:0.78rem;color:var(--pc-muted);margin:10px 0 8px">Cuando hagas la transferencia, sube aquí tu comprobante (captura, foto o PDF).</p>
          <button onclick="pcAbrirComprobantes('${pedidoId}')" class="pc-btn pc-btn-primary" style="width:100%;font-size:0.85rem">📎 Subir comprobante</button>`
      }
    } else {
      const mpRes = await fetch(`${PC_API}/pagos/crear-preferencia`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          pedido_id: pedidoId, items: itemsParaMP,
          cliente: { nombre: pc.clienteData?.nombre || '', email: pc.clienteData?.email || '' }
        })
      })
      const mpData = await mpRes.json()
      if (mpData.init_point && resultado) {
        resultado.innerHTML = `<a href="${mpData.init_point}" target="_blank" class="pc-btn pc-btn-primary" style="width:100%;text-align:center;display:block">Ir a pagar con MercadoPago →</a>`
      } else if (resultado) {
        resultado.innerHTML = `<p style="font-size:0.85rem;color:#ef4444">No se pudo generar el link de pago. Intenta de nuevo o contáctanos.</p>`
      }
    }
  } catch (e) {
    if (resultado) resultado.innerHTML = `<p style="font-size:0.85rem;color:#ef4444">Error: ${e.message}</p>`
  }
}

function pcMostrarExito(msg) {
  const toast = document.createElement('div')
  toast.style.cssText = 'position:fixed;bottom:24px;left:50%;transform:translateX(-50%);background:#10b981;color:white;padding:12px 24px;border-radius:10px;font-size:0.88rem;font-weight:600;z-index:99999;box-shadow:0 8px 24px rgba(0,0,0,0.3)'
  toast.textContent = msg
  document.body.appendChild(toast)
  setTimeout(() => toast.remove(), 4000)
}
window.pcMostrarExito = pcMostrarExito

window.pcInvitarWhatsapp = function(codigo, link, bono) {
  const nombre = (pc.sesion?.nombre || '').split(' ')[0] || 'Un cliente de Zapatillas May'
  const mensaje = `Hola! Te comparto mi código para el portal de mayoreo de Zapatillas May 👟\n\nCon él, tú y yo ganamos ${bono} de crédito en nuestro siguiente pedido.\n\n📌 Código: ${codigo}\n🔗 Regístrate aquí: ${link}`
  window.open(`https://wa.me/?text=${encodeURIComponent(mensaje)}`, '_blank')
}

// ── MIS PEDIDOS ──────────────────────────────────────────────
function renderMisPedidos(el) {
  el = el || document.getElementById('pc-content')
  if (!el) return
  const pedidos = [...(pc.pedidos || [])].sort((a,b) => new Date(b.created_at) - new Date(a.created_at))

  el.innerHTML = `
    <div style="margin-bottom:24px">
      <h1 style="font-size:1.4rem;font-weight:800;color:var(--pc-text);margin:0 0 4px">Mis pedidos</h1>
      <p style="font-size:0.83rem;color:var(--pc-muted);margin:0">${pedidos.length} pedido${pedidos.length !== 1 ? 's' : ''} en total</p>
    </div>

    ${pedidos.length === 0 ? `
    <div style="text-align:center;padding:60px;color:var(--pc-muted)">
      <p style="font-size:2rem;margin:0 0 12px">📦</p>
      <p style="color:var(--pc-text-3);font-weight:600;margin:0 0 8px">Sin pedidos aún</p>
      <button onclick="pcIrA('catalogo')" class="pc-btn pc-btn-primary" style="margin-top:16px">Ver catálogo</button>
    </div>` : pedidos.map(p => pcPedidoDetalle(p)).join('')}
  `
}

const STATUS_STEPS = ['pendiente_pago','pagado','preparando','enviado','entregado']
const STATUS_LABELS = { pendiente_pago:'Pendiente de pago', pagado:'Pago confirmado', preparando:'Preparando', enviado:'En camino', entregado:'Entregado', cancelado:'Cancelado', confirmado:'Pedido confirmado', apartado:'Apartado' }
const STATUS_ICONS  = { pendiente_pago:'⏳', pagado:'✅', preparando:'📦', enviado:'🚚', entregado:'🎉', cancelado:'❌', confirmado:'✅', apartado:'🔒' }
// 'confirmado' es el pedido ya pagado (el estado real más común): antes no se reconocía y se veía el texto crudo sin avanzar la línea de tiempo
const STATUS_ALIAS = { confirmado: 'pagado' }
const ESTADOS_VENTA_PC = ['confirmado', 'pagado', 'preparando', 'enviado', 'entregado']

function pcPedidoDetalle(p) {
  const statusColors = { pendiente_pago:'#f59e0b', pagado:'#10b981', confirmado:'#10b981', apartado:'#f59e0b', preparando:'#3b82f6', enviado:'#8b5cf6', entregado:'#10b981', cancelado:'#ef4444' }
  const color = statusColors[p.status] || '#6b7280'
  const stepIdx = STATUS_STEPS.indexOf(STATUS_ALIAS[p.status] || p.status)
  const items = p.pedido_items || []

  return `
    <div class="pc-card" style="margin-bottom:14px">
      <div style="display:flex;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:8px;margin-bottom:16px">
        <div>
          <p style="font-size:0.72rem;font-family:monospace;color:var(--pc-muted);margin:0 0 2px">#${(p.id||'').substring(0,8).toUpperCase()}</p>
          <p style="font-size:0.83rem;color:var(--pc-text-4);margin:0">${new Date(p.created_at).toLocaleDateString('es-MX',{day:'2-digit',month:'long',year:'numeric'})}</p>
        </div>
        <div style="text-align:right">
          <span class="pc-status-chip" style="background:${color}20;color:${color}">${STATUS_ICONS[p.status]||''} ${STATUS_LABELS[p.status]||p.status}</span>
          <p style="font-size:1.1rem;font-weight:800;color:var(--pc-text);margin:6px 0 0">${money(p.total)}</p>
        </div>
      </div>

      <!-- Timeline -->
      ${p.status !== 'cancelado' ? `
      <div style="display:flex;align-items:center;margin-bottom:20px;overflow-x:auto;padding:4px 0">
        ${STATUS_STEPS.map((s, i) => {
          const done = i <= stepIdx
          const c = done ? '#E91E8C' : 'var(--pc-border-2)'
          return `
            <div style="display:flex;align-items:center;flex-shrink:0">
              <div style="text-align:center;min-width:70px">
                <div style="width:28px;height:28px;border-radius:50%;background:${done ? 'rgba(233,30,140,0.15)' : 'var(--pc-bg)'};border:2px solid ${c};display:flex;align-items:center;justify-content:center;margin:0 auto 5px;font-size:0.75rem">${done ? '✓' : ''}</div>
                <p style="font-size:0.6rem;color:${done ? '#E91E8C' : 'var(--pc-muted-2)'};margin:0;white-space:nowrap">${STATUS_LABELS[s]||s}</p>
              </div>
              ${i < STATUS_STEPS.length - 1 ? `<div style="flex:1;height:2px;background:${i < stepIdx ? '#E91E8C' : 'var(--pc-border)'};min-width:20px;margin:0 2px;margin-bottom:18px"></div>` : ''}
            </div>`
        }).join('')}
      </div>` : ''}

      <!-- Tracking -->
      ${p.numero_guia || p.tracking_url ? `
      <div style="background:rgba(139,92,246,0.08);border:1px solid rgba(139,92,246,0.2);border-radius:8px;padding:12px;margin-bottom:16px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px">
        <div>
          <p style="font-size:0.7rem;font-weight:700;text-transform:uppercase;letter-spacing:0.1em;color:#8b5cf6;margin:0 0 2px">${p.paqueteria || 'Paquetería'}</p>
          <p style="font-size:0.85rem;font-family:monospace;color:var(--pc-text-2);margin:0">${p.numero_guia || ''}</p>
        </div>
        ${p.tracking_url ? `<a href="${esc(p.tracking_url)}" target="_blank" class="pc-btn pc-btn-primary" style="font-size:0.78rem;padding:8px 16px;text-decoration:none">🔍 Rastrear envío</a>` : ''}
      </div>` : ''}

      <!-- Items -->
      ${items.length > 0 ? `
      <div style="border-top:1px solid var(--pc-border);padding-top:12px">
        ${items.map(i => `
          <div style="display:flex;align-items:center;gap:12px;padding:8px 0">
            ${i.variantes?.productos?.imagen_principal ? `<img src="${esc(zmImg(i.variantes.productos.imagen_principal, 128))}" style="width:44px;height:44px;object-fit:cover;border-radius:6px;background:var(--pc-bg-elev);flex-shrink:0">` : ''}
            <div style="flex:1;min-width:0">
              <p style="font-size:0.83rem;font-weight:500;color:var(--pc-text-2);margin:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(i.variantes?.productos?.nombre || 'Producto')}</p>
              <p style="font-size:0.72rem;color:var(--pc-muted);margin:0">Talla ${esc(i.variantes?.talla||'')} · ${i.cantidad} par${i.cantidad !== 1 ? 'es' : ''}</p>
            </div>
            <p style="font-weight:700;color:var(--pc-text);margin:0;flex-shrink:0">${money((i.precio_unitario||0)*i.cantidad)}</p>
          </div>`).join('')}
      </div>` : ''}
      ${['pendiente_pago','checkout_iniciado'].includes(p.status) ? `
      <button onclick="pcContinuarPago('${p.id}')" class="pc-btn pc-btn-primary" style="width:100%;margin-top:14px;font-size:0.82rem">💳 Continuar pago</button>
      <p style="font-size:0.72rem;color:var(--pc-muted);margin:6px 0 0;text-align:center">${p.status === 'checkout_iniciado' ? 'El link de pago anterior quedó a medias -- genera uno nuevo o paga por transferencia.' : 'Elige cómo pagar este pedido.'}</p>
      <button onclick="pcCancelarPedidoCliente('${p.id}')" class="pc-btn pc-btn-secondary" style="width:100%;margin-top:10px;font-size:0.78rem;color:#ef4444">✕ Ya no quiero este pedido, cancelarlo</button>` : ''}
      ${['pendiente_pago','checkout_iniciado','apartado','confirmado'].includes(p.status) ? `
      <button onclick="pcAbrirComprobantes('${p.id}')" class="pc-btn pc-btn-secondary" style="width:100%;margin-top:10px;font-size:0.82rem">📎 Subir comprobante de pago</button>` : ''}
      ${items.length > 0 ? `
      <button onclick="pcReordenar('${p.id}')" class="pc-btn pc-btn-secondary" style="width:100%;margin-top:10px;font-size:0.82rem">🔁 Pedir de nuevo</button>` : ''}
    </div>`
}

// ── COMPROBANTES DE PAGO: la clienta sube la captura/foto/PDF de su pago o anticipo ───────────────────────────
// Quedan ligados al pedido y el equipo recibe un aviso para revisarlos. Se pueden subir varios (por ejemplo, un anticipo y un segundo pago).
window.pcAbrirComprobantes = async function(pedidoId) {
  const previo = document.getElementById('pc-comprobantes-modal')
  if (previo) previo.remove()
  const modal = document.createElement('div')
  modal.id = 'pc-comprobantes-modal'
  modal.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.55);z-index:10000;display:flex;align-items:center;justify-content:center;padding:16px'
  modal.onclick = (e) => { if (e.target === modal) modal.remove() }
  modal.innerHTML = `<div class="pc-card" style="max-width:440px;width:100%;max-height:90vh;overflow:auto;padding:22px">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
      <h3 style="margin:0;font-size:1.05rem;color:var(--pc-text)">📎 Comprobantes de pago</h3>
      <button onclick="document.getElementById('pc-comprobantes-modal').remove()" style="background:none;border:none;font-size:1.2rem;cursor:pointer;color:var(--pc-muted)">✕</button>
    </div>
    <p style="font-size:0.8rem;color:var(--pc-muted);margin:0 0 14px">Sube la captura de tu transferencia, la foto de tu ticket o un PDF. Puedes subir uno por cada pago o anticipo.</p>
    <div id="pc-comp-lista" style="margin-bottom:14px"><p style="font-size:0.8rem;color:var(--pc-muted)">Cargando…</p></div>
    <div style="border-top:1px solid var(--pc-border);padding-top:14px">
      <input id="pc-comp-archivos" type="file" accept="image/*,application/pdf" multiple style="width:100%;font-size:0.8rem;margin-bottom:10px">
      <input id="pc-comp-monto" type="number" min="1" step="0.01" placeholder="Monto de este pago (opcional)" class="pc-input" style="width:100%;margin-bottom:8px">
      <input id="pc-comp-nota" type="text" maxlength="200" placeholder="Nota (opcional): por ejemplo «anticipo» o «saldo»" class="pc-input" style="width:100%;margin-bottom:12px">
      <button id="pc-comp-subir" onclick="pcSubirComprobantes('${pedidoId}')" class="pc-btn pc-btn-primary" style="width:100%">Subir comprobante</button>
      <p id="pc-comp-msg" style="font-size:0.78rem;margin:10px 0 0;text-align:center"></p>
    </div>
  </div>`
  document.body.appendChild(modal)
  pcPintarComprobantes(pedidoId)
}

async function pcPintarComprobantes(pedidoId) {
  const el = document.getElementById('pc-comp-lista')
  if (!el) return
  try {
    const r = await fetch(`${PC_API}/portal/pedidos/${pedidoId}/comprobantes`, { headers: pcAuthHeaders() })
    const d = r.ok ? await r.json() : { comprobantes: [] }
    const lista = d.comprobantes || []
    el.innerHTML = lista.length
      ? `<p style="font-size:0.75rem;font-weight:700;color:var(--pc-text-3);margin:0 0 8px">Ya subiste (${lista.length})</p>` + lista.map(c => `
        <div style="display:flex;align-items:center;gap:10px;padding:6px 0;border-bottom:1px solid var(--pc-border)">
          <a href="${esc(c.url)}" target="_blank" rel="noopener" style="flex-shrink:0">${c.tipo === 'pdf'
            ? '<span style="display:flex;align-items:center;justify-content:center;width:44px;height:44px;border-radius:8px;background:var(--pc-bg-elev);font-size:0.65rem;font-weight:700;color:#ef4444">PDF</span>'
            : `<img src="${esc(c.url)}" style="width:44px;height:44px;object-fit:cover;border-radius:8px">`}</a>
          <span style="flex:1;font-size:0.76rem;color:var(--pc-text-4)">${new Date(c.created_at).toLocaleString('es-MX', { dateStyle: 'short', timeStyle: 'short' })}${c.monto ? ' · ' + money(c.monto) : ''}${c.nota ? '<br>' + esc(c.nota) : ''}</span>
          <span style="font-size:0.7rem;font-weight:700;color:${c.revisado ? '#10b981' : '#f59e0b'}">${c.revisado ? '✔ Revisado' : 'En revisión'}</span>
        </div>`).join('')
      : '<p style="font-size:0.78rem;color:var(--pc-muted);margin:0">Aún no has subido comprobantes de este pedido.</p>'
  } catch (e) {
    el.innerHTML = ''
  }
}

window.pcSubirComprobantes = async function(pedidoId) {
  const input = document.getElementById('pc-comp-archivos')
  const msg = document.getElementById('pc-comp-msg')
  const btn = document.getElementById('pc-comp-subir')
  const archivos = Array.from(input?.files || [])
  if (!archivos.length) { msg.style.color = '#ef4444'; msg.textContent = 'Elige al menos una foto, captura o PDF.'; return }
  const monto = document.getElementById('pc-comp-monto').value
  const nota = document.getElementById('pc-comp-nota').value
  const token = localStorage.getItem('erp_token')
  btn.disabled = true
  let subidos = 0, errores = []
  for (let i = 0; i < archivos.length; i++) {
    btn.textContent = `Subiendo ${i + 1} de ${archivos.length}…`
    const fd = new FormData()
    fd.append('archivo', archivos[i])
    if (monto && archivos.length === 1) fd.append('monto', monto)   // el monto solo se liga si es un único comprobante
    if (nota) fd.append('nota', nota)
    try {
      const r = await fetch(`${PC_API}/portal/pedidos/${pedidoId}/comprobantes`, { method: 'POST', headers: token ? { Authorization: `Bearer ${token}` } : {}, body: fd })
      if (r.ok) subidos++
      else { const d = await r.json().catch(() => ({})); errores.push(d.error || ('Error ' + r.status)) }
    } catch (e) { errores.push('Sin conexión') }
  }
  btn.disabled = false
  btn.textContent = 'Subir comprobante'
  if (subidos) {
    input.value = ''
    document.getElementById('pc-comp-monto').value = ''
    document.getElementById('pc-comp-nota').value = ''
  }
  msg.style.color = errores.length ? '#ef4444' : '#10b981'
  msg.textContent = (subidos ? `✔ ${subidos} comprobante${subidos !== 1 ? 's' : ''} enviado${subidos !== 1 ? 's' : ''}. Lo revisaremos y te confirmamos.` : '') + (errores.length ? ` ${errores[0]}` : '')
  pcPintarComprobantes(pedidoId)
}

window.pcCancelarPedidoCliente = async function(pedidoId) {
  if (!confirm('¿Cancelar este pedido? No se podrá pagar después -- si cambias de opinión tendrás que hacer uno nuevo.')) return
  try {
    const res = await fetch(`${PC_API}/pedidos/${pedidoId}/cancelar`, { method: 'POST' })
    const data = await res.json().catch(() => ({}))
    if (!res.ok || data.error) throw new Error(data.error || 'No se pudo cancelar')
    if (pc.sesion?.cliente_id) {
      const rp = await fetch(`${PC_API}/auth/pedidos/${pc.sesion.cliente_id}`, { headers: pcAuthHeaders() }).catch(() => null)
      if (rp?.ok) {
        const todos = await rp.json()
        pc.pedidos = Array.isArray(todos) ? todos.filter(p => p.notas !== PC_BORRADOR_MARCA) : todos
      }
    }
    if (typeof pcMostrarExito === 'function') pcMostrarExito('Pedido cancelado')
    renderMisPedidos()
  } catch (e) { alert('Error: ' + e.message) }
}

window.pcContinuarPago = function(pedidoId) {
  const p = (pc.pedidos || []).find(x => x.id === pedidoId)
  if (!p) return
  const items = p.pedido_items || []
  const itemsParaMP = items.map(i => ({
    nombre: i.variantes?.productos?.nombre || i.nombre || 'Producto',
    cantidad: i.cantidad, precio: i.precio_unitario,
  }))
  const carritoItems = items.map(i => ({ variante_id: i.variante_id, cantidad: i.cantidad }))
  const costoEnvioActual = parseFloat(p.costo_envio || 0)
  // Si ya tiene envío elegido, p.total ya lo incluye y se usa tal cual como
  // total a mostrar/cobrar. Si no, p.total todavía es solo productos (el
  // envío se suma después, al elegirlo en el paso de envío).
  pcAbrirPagoDirecto(pedidoId, parseFloat(p.total || 0), itemsParaMP, carritoItems, costoEnvioActual)
}

window.pcReordenar = function(pedidoId) {
  const p = (pc.pedidos || []).find(x => x.id === pedidoId)
  if (!p) return
  const items = p.pedido_items || []
  let agregados = 0
  const avisos = []
  items.forEach(i => {
    const v = i.variantes
    if (!v || !v.id) return
    const stockReal = pc.inventario.filter(x => x.variante_id === v.id).reduce((s,x) => s + (x.cantidad||0), 0)
    const nombreProd = v.productos?.nombre || 'Producto'
    const etiqueta = `${nombreProd} T${v.talla||''}`
    const cantidad = Math.min(i.cantidad, stockReal)
    if (cantidad <= 0) { avisos.push(`${etiqueta}: sin existencia`); return }
    if (cantidad < i.cantidad) avisos.push(`${etiqueta}: solo ${cantidad} de ${i.cantidad}`)
    const existente = pc.carrito.find(c => c.variante_id === v.id && !c.es_corrida)
    if (existente) {
      existente.cantidad += cantidad
    } else {
      const prod = pc.productos.find(x => x.id === v.producto_id)
      pc.carrito.push({
        producto_id: v.producto_id, variante_id: v.id, nombre: nombreProd,
        sku: prod?.sku_interno || null, imagen: v.foto_url || v.productos?.imagen_principal || null,
        talla: v.talla, color: v.color, cantidad, precio_unitario: i.precio_unitario || 0, es_corrida: false,
      })
    }
    agregados++
  })
  pcGuardarCarrito()
  if (agregados === 0) {
    pcMostrarExito('Ninguno de esos productos tiene existencia ahora mismo 😔')
    return
  }
  pcMostrarExito(avisos.length ? `Agregado al carrito — revisa: ${avisos.join(', ')}` : '✅ Pedido agregado a tu carrito')
  pcIrA('carrito')
}

// ── SUGERENCIAS ──────────────────────────────────────────────
function renderSugerencias(el) {
  el = el || document.getElementById('pc-content')
  if (!el) return

  el.innerHTML = `
    <div style="margin-bottom:24px">
      <h1 style="font-size:1.4rem;font-weight:800;color:var(--pc-text);margin:0 0 4px">💡 Sugerencias</h1>
      <p style="font-size:0.83rem;color:var(--pc-muted);margin:0">¿Te gustaría alguna función nueva, una mejora o tienes alguna recomendación? Cuéntanos.</p>
    </div>

    <div class="pc-card" style="margin-bottom:16px">
      <label style="font-size:0.7rem;font-weight:700;text-transform:uppercase;letter-spacing:0.1em;color:var(--pc-muted);display:block;margin-bottom:8px">Tipo</label>
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px" id="pc-sug-tipos">
        ${[['sugerencia','💡 Sugerencia'],['funcion','✨ Función nueva'],['problema','⚠️ Problema/Error'],['otro','💬 Otro']].map(([v,l], i) => `
          <button type="button" data-tipo="${v}" onclick="pcSeleccionarTipoSugerencia('${v}')" class="pc-btn ${i===0?'pc-btn-primary':'pc-btn-secondary'}" style="padding:8px 14px;font-size:0.78rem">${l}</button>
        `).join('')}
      </div>
      <label style="font-size:0.7rem;font-weight:700;text-transform:uppercase;letter-spacing:0.1em;color:var(--pc-muted);display:block;margin-bottom:8px">Tu mensaje</label>
      <textarea id="pc-sug-mensaje" class="pc-input" style="height:120px;resize:none" placeholder="Escribe aquí tu idea, recomendación o lo que te gustaría que mejoráramos..."></textarea>
      <button onclick="pcEnviarSugerencia()" id="pc-sug-btn" class="pc-btn pc-btn-primary" style="width:100%;margin-top:14px">Enviar sugerencia</button>
      <p id="pc-sug-msg" style="font-size:0.78rem;margin-top:10px;display:none"></p>
    </div>
  `
  window._pcTipoSugerencia = 'sugerencia'
}

window.pcSeleccionarTipoSugerencia = function(tipo) {
  window._pcTipoSugerencia = tipo
  document.querySelectorAll('#pc-sug-tipos button').forEach(b => {
    const activo = b.dataset.tipo === tipo
    b.classList.toggle('pc-btn-primary', activo)
    b.classList.toggle('pc-btn-secondary', !activo)
  })
}

window.pcEnviarSugerencia = async function() {
  const mensaje = (document.getElementById('pc-sug-mensaje').value || '').trim()
  const msgEl = document.getElementById('pc-sug-msg')
  if (!mensaje) {
    msgEl.style.display = 'block'; msgEl.style.color = '#ef4444'; msgEl.textContent = 'Escribe tu mensaje antes de enviar.'
    return
  }
  const btn = document.getElementById('pc-sug-btn')
  btn.disabled = true; btn.textContent = 'Enviando...'
  try {
    const res = await fetch(`${PC_API}/sugerencias/`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        cliente_id: pc.sesion?.cliente_id || null,
        nombre_cliente: pc.sesion?.nombre || '',
        tipo: window._pcTipoSugerencia || 'sugerencia',
        mensaje
      })
    })
    if (res.ok) {
      document.getElementById('pc-sug-mensaje').value = ''
      msgEl.style.display = 'block'; msgEl.style.color = '#10b981'; msgEl.textContent = '¡Gracias! Ya recibimos tu mensaje.'
      pcMostrarExito('¡Sugerencia enviada!')
    } else {
      msgEl.style.display = 'block'; msgEl.style.color = '#ef4444'; msgEl.textContent = 'No se pudo enviar, intenta de nuevo.'
    }
  } catch (e) {
    msgEl.style.display = 'block'; msgEl.style.color = '#ef4444'; msgEl.textContent = 'Error de conexión.'
  } finally {
    btn.disabled = false; btn.textContent = 'Enviar sugerencia'
  }
}

// ── MI CUENTA ────────────────────────────────────────────────
function renderMiCuenta(el) {
  el = el || document.getElementById('pc-content')
  if (!el) return
  const c = pc.clienteData || {}
  const s = pc.sesion || {}

  el.innerHTML = `
    <div style="margin-bottom:24px">
      <h1 style="font-size:1.4rem;font-weight:800;color:var(--pc-text);margin:0 0 4px">Mi cuenta</h1>
      <p style="font-size:0.83rem;color:var(--pc-muted);margin:0">${esc(s.email||'')}</p>
    </div>

    <div class="pc-card" style="margin-bottom:14px">
      <p style="font-weight:700;color:var(--pc-text);margin:0 0 16px">Datos de contacto</p>
      <div style="display:grid;gap:12px">
        <div>
          <label style="font-size:0.7rem;font-weight:700;text-transform:uppercase;letter-spacing:0.1em;color:var(--pc-muted);display:block;margin-bottom:5px">Nombre</label>
          <input id="mc-nombre" class="pc-input" value="${esc(s.nombre||c.nombre||'')}">
        </div>
        <div>
          <label style="font-size:0.7rem;font-weight:700;text-transform:uppercase;letter-spacing:0.1em;color:var(--pc-muted);display:block;margin-bottom:5px">Teléfono</label>
          <input id="mc-tel" class="pc-input" type="tel" value="${esc(c.telefono||'')}">
        </div>
        <div>
          <label style="font-size:0.7rem;font-weight:700;text-transform:uppercase;letter-spacing:0.1em;color:var(--pc-muted);display:block;margin-bottom:5px">Ciudad / Estado</label>
          <input id="mc-ciudad" class="pc-input" placeholder="ej. Guadalajara, Jalisco" value="${esc((c.ciudad||'') + (c.estado ? ', '+c.estado : ''))}">
        </div>
      </div>
      <button onclick="pcGuardarCuenta()" class="pc-btn pc-btn-primary" style="margin-top:16px">Guardar cambios</button>
      <p id="mc-msg" style="font-size:0.78rem;margin-top:8px;display:none"></p>
    </div>

    <div class="pc-card" style="margin-bottom:14px">
      <p style="font-weight:700;color:var(--pc-text);margin:0 0 4px">Dirección de envío</p>
      <p style="font-size:0.78rem;color:var(--pc-muted);margin:0 0 16px">Se usa para armar tus pedidos del portal — sin esto el negocio no sabe a dónde enviar.</p>
      <div style="display:grid;gap:12px">
        <div>
          <label style="font-size:0.7rem;font-weight:700;text-transform:uppercase;letter-spacing:0.1em;color:var(--pc-muted);display:block;margin-bottom:5px">Calle, número y colonia</label>
          <textarea id="mc-direccion" class="pc-input" style="height:60px;resize:none" placeholder="Ej. Av. Hidalgo 123, Col. Centro">${esc(c.direccion||'')}</textarea>
        </div>
        <div>
          <label style="font-size:0.7rem;font-weight:700;text-transform:uppercase;letter-spacing:0.1em;color:var(--pc-muted);display:block;margin-bottom:5px">Código postal</label>
          <input id="mc-cp" class="pc-input" inputmode="numeric" maxlength="5" value="${esc(c.codigo_postal||'')}">
        </div>
      </div>
      <button onclick="pcGuardarDireccion()" class="pc-btn pc-btn-primary" style="margin-top:16px">Guardar dirección</button>
      <p id="mc-dir-msg" style="font-size:0.78rem;margin-top:8px;display:none"></p>
    </div>

    <div class="pc-card">
      <p style="font-weight:700;color:var(--pc-text);margin:0 0 16px">Cambiar contraseña</p>
      <div style="display:grid;gap:12px">
        <input type="password" id="mc-pass-actual" class="pc-input" placeholder="Contraseña actual">
        <input type="password" id="mc-pass-nueva" class="pc-input" placeholder="Nueva contraseña (mín. 6 caracteres)">
      </div>
      <button onclick="pcCambiarPass()" class="pc-btn pc-btn-secondary" style="margin-top:14px">Actualizar contraseña</button>
      <p id="mc-pass-msg" style="font-size:0.78rem;margin-top:8px;display:none"></p>
    </div>
  `
  window.pcGuardarCuenta = async function() {
    const msg = document.getElementById('mc-msg')
    const datos = { telefono: document.getElementById('mc-tel').value }
    const ciudadVal = document.getElementById('mc-ciudad').value.split(',')
    if (ciudadVal.length >= 2) { datos.ciudad = ciudadVal[0].trim(); datos.estado = ciudadVal.slice(1).join(',').trim() }
    try {
      const res = await fetch(`${PC_API}/clientes/${pc.sesion.cliente_id}`, { method:'PATCH', headers:{'Content-Type':'application/json'}, body:JSON.stringify(datos) })
      msg.textContent = res.ok ? '✅ Guardado correctamente' : '❌ Error al guardar'
      msg.style.color = res.ok ? '#10b981' : '#ef4444'
      if (res.ok) pc.clienteData = Object.assign(pc.clienteData || {}, datos)
    } catch { msg.textContent = 'Error de conexión'; msg.style.color = '#ef4444' }
    msg.style.display = 'block'
  }
  window.pcGuardarDireccion = async function() {
    const msg = document.getElementById('mc-dir-msg')
    const datos = {
      direccion: document.getElementById('mc-direccion').value.trim(),
      codigo_postal: document.getElementById('mc-cp').value.trim(),
    }
    try {
      const res = await fetch(`${PC_API}/clientes/${pc.sesion.cliente_id}`, { method:'PATCH', headers:{'Content-Type':'application/json'}, body:JSON.stringify(datos) })
      msg.textContent = res.ok ? '✅ Dirección guardada' : '❌ Error al guardar'
      msg.style.color = res.ok ? '#10b981' : '#ef4444'
      if (res.ok) pc.clienteData = Object.assign(pc.clienteData || {}, datos)
    } catch { msg.textContent = 'Error de conexión'; msg.style.color = '#ef4444' }
    msg.style.display = 'block'
  }
  window.pcCambiarPass = async function() {
    const msg = document.getElementById('mc-pass-msg')
    const actual = document.getElementById('mc-pass-actual').value
    const nueva = document.getElementById('mc-pass-nueva').value
    if (!actual || !nueva) { msg.textContent = 'Completa ambos campos'; msg.style.color = '#ef4444'; msg.style.display = 'block'; return }
    try {
      const res = await fetch(`${PC_API}/auth/cambiar-password`, { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({ usuario_id: pc.sesion.id, password_actual: actual, password_nueva: nueva }) })
      const d = await res.json()
      msg.textContent = res.ok ? '✅ Contraseña actualizada' : '❌ ' + (d.error || 'Error')
      msg.style.color = res.ok ? '#10b981' : '#ef4444'
    } catch { msg.textContent = 'Error de conexión'; msg.style.color = '#ef4444' }
    msg.style.display = 'block'
  }
}

// ── CERRAR SESIÓN ────────────────────────────────────────────
function pcCerrarSesion() {
  if (!confirm('¿Cerrar sesión?')) return
  localStorage.removeItem('erp_empleado')
  localStorage.removeItem('erp_token')
  localStorage.removeItem('pc_sesion')
  localStorage.removeItem(PC_CARRITO_KEY)
  pc.sesion = null
  window.location.reload()
}

window.__pcQtyGrupoCorrida = (productoId, color, d) => {
  const items = pc.carrito.filter(i => i.producto_id === productoId && i.color === color && i.es_corrida)
  const currentTotal = items.reduce((s, x) => s + x.cantidad, 0)
  const currentM = currentTotal / 6
  const newM = currentM + d
  
  if (newM <= 0) {
    pc.carrito = pc.carrito.filter(i => !(i.producto_id === productoId && i.color === color && i.es_corrida))
    pcGuardarCarrito()
    renderCarrito()
    return
  }
  
  const maxM = pcMaxCorridasDisponibles(productoId, color)
  if (newM > maxM) {
    alert(`Sin existencias para ${newM} corridas (máximo ${maxM})`)
    return
  }
  
  const newQtyMap = pcResolverItemsCorrida(productoId, color, newM)
  
  // Remove existing
  pc.carrito = pc.carrito.filter(i => !(i.producto_id === productoId && i.color === color && i.es_corrida))
  
  // Add new
  const p = pc.productos.find(x => x.id === productoId)
  const precio = precioCorrida(p)
  Object.entries(newQtyMap).forEach(([varId, cant]) => {
    if (cant <= 0) return
    const v = pc.variantes.find(x => x.id === varId)
    const foto = v.foto_url || p.imagen_principal || null
    pc.carrito.push({ producto_id: productoId, variante_id: varId, nombre: p.nombre, sku: p.sku_interno, imagen: foto, talla: v.talla, color: v.color, cantidad: cant, precio_unitario: precio, es_corrida: true })
  })
  
  pcGuardarCarrito()
  renderCarrito()
}

function pcActualizarBadgeCarritoTopbar() {
  const totalPares = (pc.carrito || []).reduce((s, i) => s + (i.cantidad || 0), 0)
  ;['pc-topbar-cart-badge', 'pc-bn-cart-badge'].forEach(id => {
    const badge = document.getElementById(id)
    if (!badge) return
    if (totalPares > 0) {
      badge.textContent = totalPares
      badge.style.display = 'flex'
    } else {
      badge.style.display = 'none'
    }
  })
  _pcActualizarBottomNavApartados()
}

// El ícono "Apartados" del bottom nav solo aparece cuando la clienta
// realmente tiene pares apartados -- no siempre, para no llenar la barra
// de algo que la mayoría de las visitas no necesita.
function _pcActualizarBottomNavApartados() {
  const nav = document.getElementById('pc-bottomnav')
  if (!nav) return
  const hayApartados = (pc.carrito || []).some(i => i.reservado)
  let btn = document.getElementById('pc-bn-apartados')
  if (hayApartados && !btn) {
    const cuentaBtn = nav.querySelector('.pc-nav-item:last-child')
    btn = document.createElement('button')
    btn.id = 'pc-bn-apartados'
    btn.className = 'pc-nav-item pc-bn-item' + (pc.tab === 'apartados' ? ' activo' : '')
    btn.setAttribute('aria-label', 'Apartados')
    btn.onclick = () => pcIrA('apartados')
    btn.innerHTML = `<span style="font-size:1.15rem;line-height:1">🔒</span><span>Apartados</span>`
    if (cuentaBtn) nav.insertBefore(btn, cuentaBtn); else nav.appendChild(btn)
  } else if (!hayApartados && btn) {
    btn.remove()
  } else if (btn) {
    btn.classList.toggle('activo', pc.tab === 'apartados')
  }
  nav.classList.toggle('pc-bn-compacto', !!document.getElementById('pc-bn-apartados'))
}


// ── CALCULADORA normal (suma, resta, multiplicación, división y %) ─────────────────────────────────────────────
window.pcAbrirCalculadora = function() {
  if (document.getElementById('pc-calc-modal')) { document.getElementById('pc-calc-modal').remove(); return }
  const m = document.createElement('div')
  m.id = 'pc-calc-modal'
  m.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.55);z-index:10000;display:flex;align-items:center;justify-content:center;padding:16px'
  m.onclick = (e) => { if (e.target === m) pcCalcCerrar() }
  const tecla = (t, v, est) => `<button onclick="pcCalcTecla('${v}')" style="padding:15px 0;border:1px solid var(--pc-border);border-radius:12px;font-family:inherit;font-size:1.15rem;font-weight:600;cursor:pointer;${est || 'background:var(--pc-bg-elev);color:var(--pc-text)'}">${t}</button>`
  const op = 'background:rgba(233,30,140,0.12);color:#E91E8C'
  m.innerHTML = `<div class="pc-card" style="width:100%;max-width:320px;padding:16px">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
      <strong style="font-size:0.95rem;color:var(--pc-text)">🧮 Calculadora</strong>
      <button onclick="pcCalcCerrar()" style="background:none;border:none;font-size:1.2rem;cursor:pointer;color:var(--pc-muted)">✕</button>
    </div>
    <div style="background:var(--pc-bg-elev);border:1px solid var(--pc-border);border-radius:12px;padding:10px 14px;margin-bottom:12px;text-align:right">
      <div id="pcc-hist" style="min-height:1.1rem;font-size:0.78rem;color:var(--pc-muted);overflow:hidden;white-space:nowrap"></div>
      <div id="pcc-pant" style="font-size:2rem;font-weight:700;color:var(--pc-text);overflow:hidden;white-space:nowrap">0</div>
    </div>
    <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:8px">
      ${tecla('C','C',op)}${tecla('⌫','B',op)}${tecla('%','%',op)}${tecla('÷','/',op)}
      ${tecla('7','7')}${tecla('8','8')}${tecla('9','9')}${tecla('×','*',op)}
      ${tecla('4','4')}${tecla('5','5')}${tecla('6','6')}${tecla('−','-',op)}
      ${tecla('1','1')}${tecla('2','2')}${tecla('3','3')}${tecla('+','+',op)}
      ${tecla('0','0')}${tecla('.','.')}${tecla('=','=','grid-column:span 2;background:#E91E8C;color:#fff;border-color:#E91E8C')}
    </div>
  </div>`
  document.body.appendChild(m)
  window._pcCalc = { a: '', op: '', b: '', fin: false }
  window._pcCalcKey = (e) => {
    if (e.key === 'Escape') return pcCalcCerrar()
    const k = e.key === 'Enter' ? '=' : e.key === 'Backspace' ? 'B' : e.key === ',' ? '.' : e.key === 'Delete' ? 'C' : e.key
    if (/^[0-9.+\-*\/%=BC]$/.test(k)) { e.preventDefault(); pcCalcTecla(k) }
  }
  document.addEventListener('keydown', window._pcCalcKey)
  pcCalcPintar()
}

window.pcCalcCerrar = function() {
  document.getElementById('pc-calc-modal')?.remove()
  if (window._pcCalcKey) document.removeEventListener('keydown', window._pcCalcKey)
}

const _pcSig = { '+': '+', '-': '−', '*': '×', '/': '÷' }
function pcCalcOperar(a, op, b) {
  const x = parseFloat(a), y = parseFloat(b)
  if (isNaN(x) || isNaN(y)) return a
  const r = op === '+' ? x + y : op === '-' ? x - y : op === '*' ? x * y : (y === 0 ? NaN : x / y)
  return isNaN(r) ? 'Error' : String(parseFloat(r.toPrecision(12)))
}
function pcCalcFmt(t) {
  if (t === 'Error' || t === '') return t || '0'
  const neg = t.startsWith('-'), [e, d] = (neg ? t.slice(1) : t).split('.')
  return (neg ? '-' : '') + Number(e || 0).toLocaleString('es-MX') + (d !== undefined ? '.' + d : '')
}
function pcCalcPintar() {
  const c = window._pcCalc, p = document.getElementById('pcc-pant'), h = document.getElementById('pcc-hist')
  if (!p) return
  p.textContent = pcCalcFmt(c.op && c.b !== '' ? c.b : (c.a || '0'))
  p.style.fontSize = p.textContent.length > 11 ? '1.3rem' : p.textContent.length > 8 ? '1.7rem' : '2rem'
  h.textContent = c.op ? pcCalcFmt(c.a) + ' ' + _pcSig[c.op] + (c.b !== '' ? ' ' + pcCalcFmt(c.b) : '') : ''
}
window.pcCalcTecla = function(k) {
  const c = window._pcCalc
  if (!c) return
  if (c.a === 'Error' && k !== 'C') c.a = ''
  if (k === 'C') { c.a = ''; c.op = ''; c.b = ''; c.fin = false }
  else if (k === 'B') { if (c.op) c.b = c.b.slice(0, -1); else if (!c.fin) c.a = c.a.slice(0, -1) }
  else if (/[0-9.]/.test(k)) {
    if (c.fin && !c.op) { c.a = ''; c.fin = false }
    const t = c.op ? 'b' : 'a'
    if (k === '.' && c[t].includes('.')) return
    if (c[t].replace(/[-.]/g, '').length >= 12) return
    c[t] = (k === '.' && c[t] === '' ? '0' : c[t]) + k
    if (c[t] === '00') c[t] = '0'
  }
  else if ('+-*/'.includes(k)) {
    if (c.a === '') { if (k === '-') c.a = '-'; else c.a = '0' }
    if (c.a === '-') return
    if (c.op && c.b !== '') c.a = pcCalcOperar(c.a, c.op, c.b)
    c.op = k; c.b = ''; c.fin = false
  }
  else if (k === '%') {
    // «a + b %» calcula el b% de a (ej. 200 + 10% = 220); solo «b %» lo vuelve fracción
    if (c.op && c.b !== '') {
      const y = parseFloat(c.b), x = parseFloat(c.a)
      c.b = String(parseFloat((['+', '-'].includes(c.op) ? x * y / 100 : y / 100).toPrecision(12)))
    } else if (!c.op && c.a !== '') c.a = String(parseFloat((parseFloat(c.a) / 100).toPrecision(12)))
  }
  else if (k === '=') {
    if (c.op && c.b !== '') { c.a = pcCalcOperar(c.a, c.op, c.b); c.op = ''; c.b = ''; c.fin = true }
  }
  pcCalcPintar()
}


iniciarMascota(() => pc.sesion)

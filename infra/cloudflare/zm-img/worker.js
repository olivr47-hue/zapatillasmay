// zm-img: sirve y guarda en caché las fotos de Cloudinary (cuenta dybdtehhs) desde img.zapatillasmay.mx
// /image/upload/... -> https://res.cloudinary.com/dybdtehhs/image/upload/...
const ORIGEN = 'https://res.cloudinary.com/dybdtehhs'
const UN_ANIO = 31536000
const SIETE_DIAS = 604800
// Espejo propio (Supabase Storage, bucket publico 'productos'): m/<ancho>/<vNNN/archivo.ext>.webp con anchos 160/480/1000.
// El espejo se sirve PRIMERO (no gasta transformaciones ni descarga de Cloudinary) y, ademas, es el respaldo si Cloudinary falla o suspende la cuenta.
const ESPEJO = 'https://zulrlnivrhvwfexqktes.supabase.co/storage/v1/object/public/productos/m'
const ANCHOS_ESPEJO = [160, 480, 1000]

// Devuelve {clave, ancho} si la transformacion pedida solo cambia el tamano (se puede resolver con el espejo);
// null si lleva recortes/rellenos/efectos que el espejo no reproduce.
function parseEspejo(pathname) {
  const m = pathname.match(/^\/image\/upload\/((?:[^/]+\/)*?)(v\d+\/.+)$/)
  if (!m) return null
  const trans = m[1].replace(/\/$/, '')
  if (trans) {
    for (const t of trans.split(/[,/]/)) {
      if (/^(c_(?!fit$|limit$|scale$)|e_|b_|a_|r_|g_|l_|o_|x_|y_|z_|fl_|dpr_|ar_)/.test(t)) return null
      if (/^f_(?!auto$|webp$|avif$|jpg$|png$)/.test(t)) return null
    }
  }
  const w = trans.match(/(?:^|[,/])w_(\d+)/)
  const pedido = w ? parseInt(w[1], 10) : 1000
  const ancho = ANCHOS_ESPEJO.find(a => a >= pedido) || ANCHOS_ESPEJO[ANCHOS_ESPEJO.length - 1]
  const clave = decodeURIComponent(m[2]).split('/').map(encodeURIComponent).join('/')
  return { clave, ancho }
}
async function deEspejo(clave, ancho) {
  try {
    const r = await fetch(`${ESPEJO}/${ancho}/${clave}.webp`, { headers: { 'User-Agent': 'zm-img-worker' } })
    return r.ok ? r : null
  } catch (e) { return null }
}

function formato(accept) {
  if (/image\/avif/i.test(accept)) return 'avif'
  if (/image\/webp/i.test(accept)) return 'webp'
  return 'otro'
}

// JPEG XL (image/jxl): con f_auto, Cloudinary lo manda a quien lo anuncia (p. ej. Safari). Como la clave de caché solo
// distinguía avif/webp/otro, una copia JXL quedaba guardada en el grupo «avif» y se servía a Chrome y otros navegadores
// que NO lo decodifican: la foto salía rota. Se quita de lo que se anuncia a Cloudinary y de la clave.
function sinJxl(accept) {
  return accept.split(',').filter(p => !/image\/jxl/i.test(p)).join(',')
}

function comunes(h) {
  h.set('Access-Control-Allow-Origin', '*')
  h.set('Timing-Allow-Origin', '*')
  h.set('Vary', 'Accept')
  return h
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url)
    if (request.method === 'OPTIONS') {
      const h = comunes(new Headers())
      h.set('Access-Control-Allow-Methods', 'GET, HEAD, OPTIONS')
      h.set('Access-Control-Max-Age', '86400')
      return new Response(null, { status: 204, headers: h })
    }
    if (request.method !== 'GET' && request.method !== 'HEAD') {
      return new Response('Método no permitido', { status: 405, headers: { Allow: 'GET, HEAD, OPTIONS' } })
    }
    if (url.pathname.startsWith('/m/')) {
      const claveM = new Request(url.origin + url.pathname, { method: 'GET' })
      let r = await caches.default.match(claveM)
      let est = 'HIT'
      if (!r) {
        est = 'MISS'
        let up
        try { up = await fetch(ESPEJO + url.pathname.slice(2), { headers: { 'User-Agent': 'zm-img-worker' } }) } catch (e) {
          return new Response('Origen no disponible', { status: 502, headers: comunes(new Headers({ 'Cache-Control': 'no-store', 'X-ZM-Cache': 'ERR' })) })
        }
        if (!up.ok) return new Response('No encontrado', { status: 404, headers: comunes(new Headers({ 'Cache-Control': 'no-store', 'X-ZM-Cache': 'ERR' })) })
        r = new Response(up.body, { status: 200, headers: { 'Content-Type': 'image/webp', 'Cache-Control': 'public, max-age=' + UN_ANIO + ', immutable' } })
        ctx.waitUntil(caches.default.put(claveM, r.clone()))
      }
      const out = new Response(request.method === 'HEAD' ? null : r.body, { status: 200, headers: new Headers(r.headers) })
      comunes(out.headers); out.headers.set('X-ZM-Cache', est)
      return out
    }
    if (!url.pathname.startsWith('/image/upload/')) {
      return new Response('No encontrado', { status: 404, headers: { 'Cache-Control': 'no-store' } })
    }

    const accept = sinJxl(request.headers.get('Accept') || '')
    const claveUrl = new URL(url.toString())
    // _zf3 (antes _zf2/_zf): clave nueva a propósito, para dejar atrás las copias JXL que ya estaban guardadas
    claveUrl.searchParams.set('_zf3', formato(accept))
    const clave = new Request(claveUrl.toString(), { method: 'GET' })
    const cache = caches.default

    let res = await cache.match(clave)
    let estado = 'HIT'
    if (!res) {
      estado = 'MISS'
      let up = null
      let ok = false
      const esp = parseEspejo(url.pathname)
      if (esp) {                     // espejo propio primero: no gasta transformaciones ni descarga de Cloudinary
        up = await deEspejo(esp.clave, esp.ancho)
        if (up) { ok = true; estado = 'MISS-ESPEJO' }
      }
      if (!ok) {
        try {
          up = await fetch(ORIGEN + url.pathname + url.search, { headers: { Accept: accept, 'User-Agent': 'zm-img-worker' } })
          ok = up.ok
        } catch (e) { up = null }
        if (!ok && esp) {            // Cloudinary caido, sin cupo o suspendido: se usa la copia mas grande del espejo
          const r2 = await deEspejo(esp.clave, 1000)
          if (r2) { up = r2; ok = true; estado = 'RESPALDO-ESPEJO' }
        }
        if (!up) return new Response('Origen no disponible', { status: 502, headers: comunes(new Headers({ 'Cache-Control': 'no-store', 'X-ZM-Cache': 'ERR' })) })
        if (!ok) {
          const h = comunes(new Headers())
          h.set('Content-Type', up.headers.get('Content-Type') || 'text/plain')
          h.set('Cache-Control', 'no-store')
          h.set('X-ZM-Cache', 'ERR')
          return new Response(request.method === 'HEAD' ? null : up.body, { status: up.status, headers: h })
        }
      }
      const versionada = /\/v\d{6,}\//.test(url.pathname)
      const h = new Headers()
      const tipo = up.headers.get('Content-Type')
      if (tipo) h.set('Content-Type', tipo)
      h.set('Cache-Control', 'public, max-age=' + (versionada ? UN_ANIO + ', immutable' : SIETE_DIAS))
      res = new Response(up.body, { status: 200, headers: h })
      ctx.waitUntil(cache.put(clave, res.clone()))
    }

    const salida = new Response(request.method === 'HEAD' ? null : res.body, { status: res.status, headers: new Headers(res.headers) })
    comunes(salida.headers)
    salida.headers.set('X-ZM-Cache', estado)
    return salida
  },
}

// Fotos de Cloudinary para PANTALLA: optimizadas (WebP/AVIF + ancho) y servidas por img.zapatillasmay.mx (Cloudflare guarda cada foto
// y Cloudinary ya no gasta descarga). Las descargas, el compartir y los PDF siguen usando la foto ORIGINAL (se toman de los datos, no de lo que se ve).
// Si img.zapatillasmay.mx falla, la foto se vuelve a pedir a Cloudinary. Interruptor de emergencia: localStorage.zm_img = 'cloudinary'
// Debe coincidir con zmCdn()/zmImg() de la tienda (frontend/tienda) y con _cdn_img() de backend/routers/seo.py.
const CLD = 'https://res.cloudinary.com/dybdtehhs/image/upload/'
const CDN = 'https://img.zapatillasmay.mx/image/upload/'

export function zmCdn(u) {
  if (typeof u !== 'string' || u.indexOf(CLD) !== 0) return u
  try { if (localStorage.getItem('zm_img') === 'cloudinary') return u } catch (e) {}
  return CDN + u.slice(CLD.length) + (u.indexOf('?') === -1 ? '?zv=2' : '&zv=2')   // zv=2: ver zmCdn() de la tienda
}

// Copia propia (espejo en Supabase, servida por el Worker): webp de 160/480/1000 px. No gasta Cloudinary.
const ESP = 'https://img.zapatillasmay.mx/m/'
const RE_CLAVE = /\/image\/upload\/(?:[^/]+\/)*?(v\d+\/[^?#]+)/
// Carpetas de Cloudinary que NO se espejan (no son fotos del catalogo)
const RE_SIN_COPIA = /^v\d+\/(wa_media|comprobantes|catalogos|catalogos_auto|resenas|resenas_tiktok|marketplace|_prueba)\//
export function zmEsp(url, w) {
  if (!url || typeof url !== 'string' || url.indexOf(CLD.slice(0, 40)) !== 0) return null
  try { if (localStorage.getItem('zm_img') === 'cloudinary') return null } catch (e) {}
  const m = url.match(RE_CLAVE)
  if (!m) return null
  if (RE_SIN_COPIA.test(m[1])) return null   // WhatsApp, comprobantes, marketplace propio, catalogos: no estan en la copia
  const a = w <= 160 ? 160 : w <= 480 ? 480 : 1000
  return ESP + a + '/' + m[1] + '.webp'
}

export function zmImg(url, w) {
  if (!url || typeof url !== 'string') return url || ''
  if (url.indexOf('/image/upload/') === -1) return url                       // no es Cloudinary
  const esp = zmEsp(url, w)
  if (esp) return esp
  if (url.indexOf('/upload/f_auto') !== -1 || url.indexOf(',f_auto') !== -1) return zmCdn(url)   // ya optimizada
  return zmCdn(url.replace('/image/upload/', `/image/upload/w_${w},f_auto,q_auto/`))
}

if (typeof window !== 'undefined' && !window.__zmImgListo) {
  window.__zmImgListo = true
  window.pcImg = zmImg   // para los onclick="" del HTML generado
  window.addEventListener('error', function (e) {
    const t = e.target
    if (!t || t.tagName !== 'IMG') return
    const estado = t.getAttribute('data-zm-fb')
    if (estado === '2') return
    const src = t.getAttribute('src') || ''
    const srcset = t.getAttribute('srcset') || ''
    if (estado !== '1' && src.indexOf(ESP) === 0) {   // la copia propia no existe: se pide el original a Cloudinary
      t.setAttribute('data-zm-fb', '1')
      const mm = src.match(/\/m\/\d+\/(v\d+\/.+)\.webp$/)
      if (mm) { t.removeAttribute('srcset'); t.setAttribute('src', CLD + mm[1]); return }
    }
    if (estado !== '1' && (src.indexOf(CDN) === 0 || srcset.indexOf(CDN) !== -1)) {
      t.setAttribute('data-zm-fb', '1')   // primera falla: se vuelve a pedir a Cloudinary
      const volver = v => v.split(CDN).join(CLD)
      if (srcset) t.setAttribute('srcset', volver(srcset))
      t.setAttribute('src', volver(src))
    } else if (estado === '1') {
      t.setAttribute('data-zm-fb', '2')   // también falló Cloudinary: ya no se insiste
    }
  }, true)
}

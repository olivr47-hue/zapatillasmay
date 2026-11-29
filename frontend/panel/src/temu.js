// ═══ TEMU (pantalla de la integración) ══════════════════════════════════════════════════════════════════════════════════
// Productos, pedidos, existencias y envíos de la tienda local de Temu México, conectados por la Open API de Temu.
// En la demo muestra datos inventados; con la tienda real lee /temu/* del servidor.
const API = '/api'
const COLOR = '#fb7701'
const esc = (v) => String(v == null ? '' : v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;')
const mxn = (n) => '$' + Number(n || 0).toLocaleString('es-MX', { maximumFractionDigits: 0 })
const card = (h) => `<div style="background:#fff;border:1px solid #eee;border-radius:14px;padding:1.3rem;box-shadow:0 1px 2px rgba(0,0,0,0.03);margin-bottom:1rem">${h}</div>`
const stat = (v, t, c = '#111', s = '') => `<div style="background:#fff;border:1px solid #eee;border-radius:14px;padding:1.1rem"><p style="font-size:1.5rem;font-weight:800;color:${c};margin:0">${v}</p><p style="font-size:0.72rem;color:#888;margin:2px 0 0;text-transform:uppercase;letter-spacing:0.04em">${t}</p>${s ? `<p style="font-size:0.72rem;color:#aaa;margin:3px 0 0">${s}</p>` : ''}</div>`
const badge = (t, c, bg) => `<span style="font-size:0.72rem;font-weight:700;padding:2px 9px;border-radius:100px;background:${bg};color:${c};white-space:nowrap">${esc(t)}</span>`
const EST = { 'Activo': ['#166534', '#dcfce7'], 'En revisión': ['#92400e', '#fef3c7'], 'Pausado': ['#555', '#eee'], 'Por enviar': ['#b45309', '#fef3c7'], 'Enviado': ['#1d4ed8', '#dbeafe'], 'Entregado': ['#166534', '#dcfce7'], 'Cancelado': ['#991b1b', '#fee2e2'] }
const est = (t) => { const [c, bg] = EST[t] || ['#555', '#eee']; return badge(t, c, bg) }
const tabla = (cols, filas, vacio) => filas.length ? `<div style="overflow-x:auto;border:1px solid var(--border);border-radius:8px"><table style="width:100%;border-collapse:collapse"><thead><tr style="background:var(--bg-secondary)">${cols.map(c => `<th style="padding:0.45rem 0.6rem;font-size:0.75rem;text-align:${c.der ? 'right' : 'left'};color:#888;white-space:nowrap">${c.t}</th>`).join('')}</tr></thead><tbody>${filas.join('')}</tbody></table></div>` : `<p style="color:#aaa;font-size:0.85rem;margin:0">${vacio}</p>`
const td = (h, der = false, ex = '') => `<td style="padding:0.45rem 0.6rem;font-size:0.82rem;border-top:1px solid var(--border);${der ? 'text-align:right;' : ''}${ex}">${h}</td>`
const btn = (t, oc, pri = false, id = '') => `<button ${id ? `id="${id}"` : ''} onclick="${oc}" style="padding:0.55rem 1rem;border:1px solid ${pri ? COLOR : '#ddd'};background:${pri ? COLOR : '#fff'};color:${pri ? '#fff' : '#333'};border-radius:8px;cursor:pointer;font-family:inherit;font-weight:600;font-size:0.84rem">${t}</button>`
const aviso = (t, tipo = 'info') => { const [c, bg] = tipo === 'error' ? ['#991b1b', '#fef2f2'] : tipo === 'ok' ? ['#166534', '#f0fdf4'] : ['#92400e', '#fffbeb']; return `<div style="padding:0.8rem 1rem;border-radius:10px;background:${bg};color:${c};font-size:0.84rem;margin-bottom:1rem">${t}</div>` }
const TABS = [{ id: 'resumen', t: 'Resumen' }, { id: 'productos', t: 'Productos' }, { id: 'subir', t: 'Subir productos' }, { id: 'pedidos', t: 'Pedidos' }, { id: 'existencias', t: 'Existencias' }, { id: 'conexion', t: 'Conexión' }]
const fecha = (v) => { try { return v ? new Date(v).toLocaleDateString('es-MX') : '—' } catch (e) { return '—' } }

async function llamar(ruta, metodo = 'GET', cuerpo) {
  const r = await fetch(`${API}/temu${ruta}`, { method: metodo, headers: cuerpo ? { 'Content-Type': 'application/json' } : undefined, body: cuerpo ? JSON.stringify(cuerpo) : undefined })
  const d = await r.json().catch(() => ({}))
  if (!r.ok) throw new Error(d.error || d.detail || ('Error ' + r.status))
  return d
}

window.cargarTemu = async () => {
  const content = document.getElementById('content')
  content.innerHTML = `<div class="mkt-page-wrap" style="padding:1.5rem 2rem;max-width:1150px">
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:0.15rem">
      <div style="width:32px;height:32px;border-radius:8px;background:${COLOR};display:flex;align-items:center;justify-content:center;font-size:16px;flex-shrink:0;color:#fff;font-weight:800">T</div>
      <h2 style="margin:0;font-size:1.25rem">Temu</h2></div>
    <p style="color:#888;font-size:0.85rem;margin:2px 0 1.25rem 42px">Productos, pedidos, existencias y envíos de tu tienda en Temu México, conectados por su API.</p>
    <div id="tm-tabs" style="display:flex;gap:2px;flex-wrap:wrap;border-bottom:1px solid #e5e5e5;margin-bottom:1.5rem">${TABS.map(t => `<button data-tab="${t.id}" onclick="window._tmTab('${t.id}')" style="padding:0.7rem 1.1rem;border:none;background:transparent;cursor:pointer;font-size:0.86rem;border-bottom:2px solid transparent;color:#666;font-weight:600;font-family:inherit">${t.t}</button>`).join('')}</div>
    <div id="tm-body"></div></div>`
  window._tmTab(window._tmTabActivo || 'resumen')
}

// ── acciones ──
window._tmSync = async (que, simular) => {
  const out = document.getElementById('tm-resultado'); if (!out) return
  out.innerHTML = '<p style="color:#888;font-size:0.84rem">Trabajando… puede tardar un minuto.</p>'
  try {
    if (que === 'stock') {
      const d = await llamar(`/sync-stock${simular ? '?simular=true' : ''}`, 'POST')
      if (d.omitida) { out.innerHTML = aviso(esc(d.omitida)); return }
      const lista = (d.detalle || []).slice(0, 40)
      out.innerHTML = aviso(`${simular ? 'Esto cambiaría: ' : 'Listo: '}<b>${d.cambios || 0}</b> talla(s) con distinta existencia · ${d.sin_cambio || 0} ya estaban iguales · ${d.sin_match || 0} sin relación con el ERP${(d.errores || []).length ? ` · <b>${d.errores.length} error(es)</b>` : ''}`, (d.errores || []).length ? 'error' : 'ok')
        + (lista.length ? tabla([{ t: 'SKU' }, { t: 'Antes', der: true }, { t: 'Después', der: true }], lista.map(c => `<tr>${td(`<span style="font-family:monospace;font-size:0.74rem">${esc(c.sku)}</span>`)}${td(c.antes, true)}${td(`<b>${c.despues}</b>`, true)}</tr>`), '') : '')
        + ((d.detalle_sin_match || []).length ? `<p style="font-size:0.78rem;color:#888;margin:10px 0 4px">Tallas de Temu cuyo SKU no coincide con ninguna variante del ERP (no se tocan): ${d.detalle_sin_match.slice(0, 8).map(x => `<code>${esc(x.sku)}</code>`).join(', ')}${d.detalle_sin_match.length > 8 ? '…' : ''}</p>` : '')
    } else {
      const d = await llamar('/sync-ventas?dias=4', 'POST')
      if (d.omitida) { out.innerHTML = aviso(esc(d.omitida)); return }
      out.innerHTML = aviso(`Revisados <b>${d.revisadas}</b> pedidos de Temu: <b>${d.procesadas}</b> nuevos registrados · ${d.enviados} enviados · ${d.entregados} entregados · ${d.cancelados} cancelados${(d.sin_match || []).length ? ` · <b>${d.sin_match.length}</b> SKU sin relación con el ERP` : ''}${(d.errores || []).length ? ` · <b>${d.errores.length} error(es)</b>: ${esc(JSON.stringify(d.errores[0]).slice(0, 160))}` : ''}`, (d.errores || []).length ? 'error' : 'ok')
    }
  } catch (e) { out.innerHTML = aviso(esc(e.message || e), 'error') }
}

window._tmInterruptor = async (clave, encendido) => {
  try {
    const r = await fetch(`${API}/conexiones/${clave}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ valor: encendido ? '1' : '0' }) })
    const d = await r.json().catch(() => ({}))
    if (!r.ok) throw new Error(d.error || 'No se pudo guardar')
    if (typeof window.mostrarToastPanel === 'function') window.mostrarToastPanel(encendido ? '✅ Encendido' : 'Apagado')
  } catch (e) { alert('No se pudo cambiar: ' + (e.message || e)) }
  window._tmTab('resumen')
}

window._tmProbar = async () => {
  const out = document.getElementById('tm-probar'); if (!out) return
  out.innerHTML = '<span style="color:#888;font-size:0.84rem">Probando…</span>'
  try {
    const d = await llamar('/ping')
    out.innerHTML = d.ok ? aviso(`✅ Conectada. Tienda #${esc(d.tienda_id)} · ${d.permisos} permisos${d.vence ? ' · el acceso vence el ' + fecha(d.vence * 1000) : ''}`, 'ok') : aviso(esc(d.motivo || 'No se pudo conectar'), 'error')
  } catch (e) { out.innerHTML = aviso(esc(e.message || e), 'error') }
}

window._tmEnviar = async (pedidoId) => {
  const guia = prompt('Número de guía:'); if (!guia) return
  let carrier = '', nombre = ''
  try {
    const d = await llamar('/paqueterias')
    const lista = d.paqueterias || []
    if (lista.length) {
      const texto = lista.slice(0, 25).map((c, i) => `${i + 1}. ${c.carrierName || c.name || c.companyName || c.shippingCompanyName || JSON.stringify(c).slice(0, 40)}`).join('\n')
      const n = parseInt(prompt('Elige la paquetería (número):\n' + texto) || '0')
      const c = lista[n - 1]; if (!c) return
      carrier = String(c.carrierId || c.id || c.companyId || c.shippingCompanyId || ''); nombre = c.carrierName || c.name || c.companyName || c.shippingCompanyName || ''
    }
  } catch (e) { /* si no se pudo leer la lista, se pide a mano */ }
  if (!carrier) { carrier = prompt('No pude leer las paqueterías de Temu. Escribe el carrierId de la paquetería:') || ''; if (!carrier) return }
  try {
    await llamar(`/pedidos/${pedidoId}/enviar`, 'POST', { guia, carrier_id: carrier, paqueteria: nombre })
    if (typeof window.mostrarToastPanel === 'function') window.mostrarToastPanel('📦 Envío confirmado en Temu')
    window._tmTab('pedidos')
  } catch (e) { alert('No se pudo confirmar el envío en Temu: ' + (e.message || e)) }
}


// ── Subir productos nuevos a Temu ──
window._tmSel = window._tmSel || new Set()
window._tmOv = window._tmOv || {}
const _tmContar = () => { const c = document.getElementById('tm-sel-n'); if (c) c.textContent = `${window._tmSel.size} de ${(window._tmModelos || []).filter(m => m.listo).length} seleccionados` }
const _tmMarcar = (fn) => { window._tmSel = new Set((window._tmModelos || []).filter(m => m.listo && fn(m)).map(m => m.sku_interno)); document.querySelectorAll('[data-tm-chk]').forEach(c => { c.checked = window._tmSel.has(c.dataset.tmChk) }); _tmContar() }
window._tmSubirChk = (sku, on) => { if (on) window._tmSel.add(sku); else window._tmSel.delete(sku); _tmContar() }
window._tmSubirListos = () => _tmMarcar(() => true)
window._tmSubirMinFotos = (n) => _tmMarcar(m => m.fotos >= n)
window._tmSubirLimpiar = () => _tmMarcar(() => false)
window._tmSubirOv = (sku, campo, v) => { (window._tmOv[sku] = window._tmOv[sku] || {})[campo] = campo === 'precio' ? (parseFloat(v) || 0) : v }
window._tmSubirEjecutar = async (confirmar) => {
  const skus = [...window._tmSel]; const out = document.getElementById('tm-subir-res'); if (!out) return
  if (!skus.length) { out.innerHTML = aviso('Marca al menos un modelo.'); return }
  if (confirmar && !confirm(`¿Subir ${skus.length} modelo(s) a Temu? Temu los revisará y, si cumplen, los publicará.\n\nSe mandan de 25 en 25 y puede tardar unos minutos.`)) return
  const ET = { enviado: ['Enviado a Temu', '#166534', '#dcfce7'], listo: ['Listo para subir', '#1d4ed8', '#dbeafe'], ya_subido: ['Ya estaba subido', '#555', '#eee'], con_problemas: ['Con problemas', '#991b1b', '#fee2e2'], error: ['Error', '#991b1b', '#fee2e2'], no_encontrado: ['No encontrado', '#991b1b', '#fee2e2'] }
  const todos = []
  try {
    for (let i = 0; i < skus.length; i += 25) {
      out.innerHTML = `<p style="color:#888;font-size:0.84rem">Trabajando… ${Math.min(i + 25, skus.length)} de ${skus.length}</p>`
      const lote = skus.slice(i, i + 25); const overrides = {}
      lote.forEach(k => { const o = window._tmOv[k]; if (o) overrides[k] = { titulo: (o.titulo || '').trim() || null, precio: o.precio || null } })
      const d = await llamar('/publicar', 'POST', { sku_internos: lote, confirmar, overrides })
      todos.push(...d.resultados)
      if (d.resultados.some(r => r.estado === 'error')) break
    }
  } catch (e) { if (!todos.length) { out.innerHTML = aviso(esc(e.message || e), 'error'); return } }
  out.innerHTML = aviso(confirmar ? `Resultado: ${todos.filter(r => r.estado === 'enviado').length} enviado(s) de ${skus.length}. Temu revisa cada producto solo; mira su estado en la pestaña Productos unos 10 minutos después.` : 'Así quedaría (no se mandó nada a Temu):', confirmar && todos.some(r => r.estado === 'error') ? 'error' : 'ok')
    + `<div style="max-height:300px;overflow-y:auto">` + tabla([{ t: 'Modelo' }, { t: 'Estado' }, { t: 'Detalle' }], todos.map(r => { const [t, c, bg] = ET[r.estado] || [r.estado, '#555', '#eee']; return `<tr>${td(`<span style="font-family:monospace;font-size:0.76rem">${esc(r.sku_interno)}</span>`)}${td(badge(t, c, bg))}${td(esc([...(r.problemas || []), r.error || '', r.goods_id ? 'ID en Temu ' + r.goods_id : '', ...(r.avisos || [])].filter(Boolean).join(' · ')))}</tr>` }), '') + '</div>'
  if (confirmar) { todos.filter(r => r.estado === 'enviado').forEach(r => window._tmSel.delete(r.sku_interno)); _tmContar() }
}
window._tmVerPreview = async (sku) => {
  const out = document.getElementById('tm-subir-prev'); if (!out) return
  out.innerHTML = '<p style="color:#888;font-size:0.84rem">Cargando…</p>'
  try {
    const d = await llamar(`/producto/${encodeURIComponent(sku)}/preview`)
    const g = d.payload.goodsBasic, sk = d.payload.skuList || []
    out.innerHTML = card(`<h3 style="margin:0 0 6px;font-size:1rem">Cómo se vería en Temu: ${esc(g.goodsName)}</h3>
      <p style="margin:0 0 8px;font-size:0.8rem;color:#888">Categoría que se pide a Temu: <b>${esc(g.extCatName)}</b> · ${(g.goodsCarouselImage || []).length} foto(s) · ${sk.length} talla(s)/color(es) · código del modelo <code>${esc(g.externalGoodsId)}</code></p>
      <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px">${(g.goodsCarouselImage || []).slice(0, 6).map(u => `<img src="${esc(u)}" style="width:64px;height:64px;object-fit:cover;border-radius:8px;border:1px solid #eee">`).join('')}</div>
      <p style="margin:0 0 10px;font-size:0.82rem;color:#555;max-width:760px">${esc((g.goodsDesc || '').slice(0, 420))}</p>
      ${tabla([{ t: 'SKU (código del ERP)' }, { t: 'Color' }, { t: 'Talla' }, { t: 'Existencias', der: true }, { t: 'Precio', der: true }], sk.map(s => `<tr>${td(`<span style="font-family:monospace;font-size:0.74rem">${esc(s.externalSkuId)}</span>`)}${td(esc((s.variations[0] || {}).value))}${td(esc((s.variations[1] || {}).value))}${td(s.quantity, true)}${td(mxn(s.price.basePrice.amount), true)}</tr>`), '')}
      ${(d.problemas || []).length ? aviso('Falta: ' + esc(d.problemas.join(', ')), 'error') : ''}${(d.avisos || []).length ? aviso(esc(d.avisos.join(', '))) : ''}`)
  } catch (e) { out.innerHTML = aviso(esc(e.message || e), 'error') }
}

window._tmTab = async (tab) => {
  window._tmTabActivo = tab
  document.querySelectorAll('#tm-tabs button').forEach(b => { const on = b.dataset.tab === tab; b.style.borderBottom = on ? `2px solid ${COLOR}` : '2px solid transparent'; b.style.color = on ? COLOR : '#666' })
  const body = document.getElementById('tm-body'); if (!body) return
  body.innerHTML = '<p style="padding:2rem;color:#aaa;font-size:0.85rem">Cargando…</p>'
  try {
    if (tab === 'resumen') {
      const d = await llamar('/resumen'), p = d.productos || {}, pe = d.pedidos_30d || {}, au = d.auto || {}
      const sw = (clave, on, titulo, ayuda) => `<div style="display:flex;justify-content:space-between;align-items:center;gap:12px;padding:10px 0;border-top:1px solid #f0f0f0"><div style="max-width:620px"><p style="margin:0;font-weight:600;font-size:0.88rem">${titulo}</p><p style="margin:2px 0 0;font-size:0.78rem;color:#888">${ayuda}</p></div>${btn(on ? 'Encendido ✓' : 'Apagado', `window._tmInterruptor('${clave}', ${!on})`, on)}</div>`
      body.innerHTML = (d.conectado ? '' : aviso(`<b>Aún no está conectada.</b> ${esc(d.motivo || d.error || '')} Mira la pestaña <b>Conexión</b>.`))
        + (d.error && d.conectado === false && d.claves && d.claves.access_token ? aviso(esc(d.error), 'error') : '')
        + card(`<div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px"><div style="display:flex;align-items:center;gap:12px">
          <div style="width:40px;height:40px;border-radius:10px;background:${COLOR};display:flex;align-items:center;justify-content:center;font-size:20px;color:#fff;font-weight:800">T</div>
          <div><h3 style="margin:0 0 2px;font-size:1.05rem">${esc(d.tienda)} ${d.conectado ? badge('Conectada', '#166534', '#dcfce7') : badge('Sin conectar', '#92400e', '#fef3c7')}</h3><p style="margin:0;font-size:0.8rem;color:#888">${esc(d.region)} · tienda local${d.token_vence ? ' · el acceso vence el ' + fecha(d.token_vence * 1000) : ''}</p></div></div>
          <div style="display:flex;gap:8px;flex-wrap:wrap">${btn('Traer pedidos ahora', "window._tmTab('existencias');setTimeout(()=>window._tmSync('ventas'),50)", false)}${btn('Probar conexión', "window._tmTab('conexion');setTimeout(()=>window._tmProbar(),50)", false)}</div></div>`)
        + `<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:12px;margin-bottom:1rem">
          ${stat(p.activos ?? 0, 'Productos activos', '#166534', `de ${p.total ?? 0} en la lista`)}${stat(p.revision ?? 0, 'En revisión de Temu', '#92400e')}${stat(pe.n ?? 0, 'Pedidos (30 días)', COLOR)}${stat(mxn(pe.total), 'Vendido (30 días)', '#166534')}${stat(d.ventas_hoy ?? 0, 'Pedidos de hoy', '#111')}</div>`
        + card(`<h3 style="margin:0 0 0.4rem;font-size:1rem">Automatización</h3>
          ${sw('TEMU_VENTAS_AUTO', !!au.ventas, 'Registrar pedidos de Temu solos (cada 10 minutos)', 'Cada pedido nuevo de Temu se guarda en Pedidos, descuenta tu inventario y suma a «Tu utilidad» con lo que Temu te paga. Enciéndelo cuando ya no captures a mano las ventas de Temu, para no contarlas doble.')}
          ${sw('TEMU_STOCK_AUTO', !!au.stock, 'Mandar tus existencias a Temu solas (cada 30 minutos)', 'Compara cada talla y color de Temu con tu inventario y manda solo las que cambiaron, para no vender de más. Antes de encenderlo usa «Ver qué cambiaría» en Existencias.')}`)
        + card(`<h3 style="margin:0 0 0.6rem;font-size:1rem">Qué hace la conexión</h3><ul style="margin:0;padding-left:18px;font-size:0.84rem;color:#555;line-height:1.7">
          <li>Relaciona cada talla de Temu con tu inventario por el <b>SKU</b> de la variante (el mismo código del ERP).</li>
          <li>Trae los pedidos de Temu a <b>Pedidos</b> y descuenta el inventario; si Temu cancela, lo regresa.</li>
          <li>Confirma en Temu la <b>guía y paquetería</b> desde la pestaña Pedidos.</li>
          <li>«Tu utilidad» de Temu = lo que Temu te paga − precio de corrida (igual que TikTok y MercadoLibre).</li></ul>`)
    } else if (tab === 'productos') {
      const d = await llamar('/productos')
      if (d.motivo) { body.innerHTML = aviso(esc(d.motivo)); return }
      body.innerHTML = card(`<h3 style="margin:0 0 0.8rem;font-size:1rem">Productos en Temu (${d.productos.length})</h3>` + tabla([{ t: 'Producto' }, { t: 'Estado' }, { t: 'Tallas', der: true }, { t: 'Con SKU del ERP', der: true }, { t: 'Existencias Temu', der: true }, { t: 'Existencias ERP', der: true }, { t: 'Precio', der: true }],
        d.productos.map(p => `<tr>${td(`<div style="display:flex;gap:10px;align-items:center">${p.imagen ? `<img src="${esc(p.imagen)}" style="width:40px;height:40px;object-fit:cover;border-radius:6px">` : ''}<div><b>${esc(p.titulo)}</b><br><span style="font-size:0.7rem;color:#aaa;font-family:monospace">${esc(p.sku)}</span></div></div>`)}${td(est(p.estado))}${td(p.skus, true)}${td(p.skus_en_erp === p.skus ? p.skus_en_erp : `<span style="color:#b45309;font-weight:700">${p.skus_en_erp ?? '—'}</span>`, true)}${td(p.stock, true)}${td(p.stock_erp ?? '—', true)}${td(mxn(p.precio), true)}</tr>`), 'Sin productos publicados en Temu.'))
    } else if (tab === 'subir') {
      const d = await llamar('/catalogo-sin-publicar')
      window._tmModelos = d.modelos
      const pend = d.modelos.filter(m => !m.publicado)
      window._tmModelos = pend
      window._tmSel = new Set(pend.filter(m => m.listo && m.fotos >= 3).map(m => m.sku_interno))
      pend.forEach(m => { window._tmOv[m.sku_interno] = { titulo: m.nombre, precio: m.precio } })
      const n3 = pend.filter(m => m.listo && m.fotos >= 3).length
      const fb = (m) => { const ok = m.fotos >= 3; return `<span style="background:${ok ? '#f0fdf4' : '#fffbeb'};color:${ok ? '#166534' : '#b45309'};font-size:0.72rem;font-weight:700;padding:2px 8px;border-radius:100px;white-space:nowrap">${m.fotos} foto${m.fotos === 1 ? '' : 's'}</span>` }
      const fila = (m) => `<div style="display:flex;align-items:center;gap:8px;padding:7px 10px;border-bottom:1px solid #f5f5f5;font-size:0.82rem;${m.listo ? '' : 'opacity:0.6'}">
        <input type="checkbox" ${m.listo ? '' : 'disabled'} ${window._tmSel.has(m.sku_interno) ? 'checked' : ''} data-tm-chk="${esc(m.sku_interno)}" onchange="window._tmSubirChk('${esc(m.sku_interno)}', this.checked)" style="width:15px;height:15px;flex-shrink:0;cursor:pointer">
        ${m.imagen ? `<img src="${esc(m.imagen)}" style="width:34px;height:34px;object-fit:cover;border-radius:6px;flex-shrink:0">` : ''}
        <input type="text" value="${esc(m.nombre)}" oninput="window._tmSubirOv('${esc(m.sku_interno)}','titulo',this.value)" style="flex:1;min-width:140px;padding:5px 7px;border:1px solid #ddd;border-radius:6px;font-size:0.8rem">
        <span style="color:#888">$</span><input type="number" step="1" min="0" value="${m.precio || 0}" oninput="window._tmSubirOv('${esc(m.sku_interno)}','precio',this.value)" style="width:80px;padding:5px 7px;border:1px solid #ddd;border-radius:6px;font-size:0.8rem">
        ${fb(m)}${m.listo ? '' : badge('Falta: ' + m.problemas.join(', '), '#991b1b', '#fee2e2')}
        <span style="color:#aaa;font-family:monospace;font-size:0.74rem">${esc(m.sku_interno)}</span>
        ${btn('Ver', `window._tmVerPreview('${esc(m.sku_interno)}')`)}</div>`
      const lk = 'cursor:pointer;color:#e8590c'
      body.innerHTML = (d.conectado ? '' : aviso('Todavía no está conectada la app: puedes revisar qué modelos están listos, pero para subirlos hay que conectar Temu (pestaña Conexión).'))
        + card(pend.length ? `<div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:0.75rem">
          <p style="margin:0;font-size:0.86rem;color:#92400e;max-width:700px"><b>${pend.length} modelo(s)</b> sin subir a Temu (${d.publicados} ya están) — <b>${n3}</b> tienen 3+ fotos y vienen marcados. Ajusta título y precio de cada uno (ya incluye +${mxn(d.ajuste_precio)} sobre el panel). El código de cada talla es el del ERP, así se relacionan solas las existencias y los pedidos.</p>
          <div style="display:flex;gap:8px;flex-wrap:wrap">${btn('Ver cómo quedaría', 'window._tmSubirEjecutar(false)')}${btn('Subir seleccionados a Temu', 'window._tmSubirEjecutar(true)', true)}</div></div>
          <div style="display:flex;gap:14px;align-items:center;margin-bottom:8px;font-size:0.78rem;flex-wrap:wrap">
            <label style="${lk}" onclick="window._tmSubirListos()">Seleccionar todos</label><label style="${lk}" onclick="window._tmSubirLimpiar()">Ninguno</label>
            <label style="${lk}" onclick="window._tmSubirMinFotos(3)">Solo con 3+ fotos</label><label style="${lk}" onclick="window._tmSubirMinFotos(5)">Solo con 5+ fotos</label>
            <span id="tm-sel-n" style="color:#888;margin-left:auto">${window._tmSel.size} de ${pend.filter(m => m.listo).length} seleccionados</span></div>
          <div style="max-height:420px;overflow-y:auto;border:1px solid #eee;border-radius:8px">${pend.map(fila).join('')}</div>
          <div id="tm-subir-res" style="margin-top:1rem"></div>` : '<p style="margin:0;color:#166534;font-size:0.86rem">Ya tienes todo tu catálogo subido a Temu.</p>')
        + '<div id="tm-subir-prev" style="margin-top:1rem"></div>'
    } else if (tab === 'pedidos') {
      const d = await llamar('/pedidos')
      body.innerHTML = card(`<h3 style="margin:0 0 0.8rem;font-size:1rem">Pedidos de Temu (últimos 30 días)</h3>` + tabla([{ t: 'Pedido' }, { t: 'Estado' }, { t: 'Artículo' }, { t: 'Total', der: true }, { t: 'Temu te paga', der: true }, { t: 'Paquetería' }, { t: 'Guía' }, { t: 'Fecha' }, { t: '' }],
        d.pedidos.map(p => `<tr>${td(`<span style="font-family:monospace;font-size:0.74rem">${esc(p.id)}</span>`)}${td(est(p.estado))}${td(esc(p.articulo))}${td(mxn(p.total), true, 'font-weight:600')}${td(p.neto != null ? mxn(p.neto) : '<span style="color:#aaa">—</span>', true)}${td(esc(p.paqueteria))}${td(p.guia ? `<span style="font-family:monospace;font-size:0.74rem">${esc(p.guia)}</span>` : '<span style="color:#aaa">—</span>')}${td(`<span style="color:#888">${fecha(p.creado)}</span>`)}${td(p.estado === 'Por enviar' && p.pedido_id ? btn('Enviar', `window._tmEnviar('${p.pedido_id}')`, true) : '')}</tr>`), 'Sin pedidos de Temu en este periodo.'))
    } else if (tab === 'existencias') {
      body.innerHTML = card(`<div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px"><div style="max-width:640px"><h3 style="margin:0 0 3px;font-size:1rem">Existencias y pedidos</h3>
        <p style="margin:0;font-size:0.82rem;color:#888">Compara cada talla y color de Temu con tu inventario y manda las que cambiaron. También puedes traer los pedidos nuevos ahora mismo.</p></div>
        <div style="display:flex;gap:8px;flex-wrap:wrap">${btn('Ver qué cambiaría', "window._tmSync('stock', true)")}${btn('Mandar existencias ahora', "if(confirm('¿Mandar a Temu las existencias de tu inventario?'))window._tmSync('stock', false)", true)}${btn('Traer pedidos ahora', "window._tmSync('ventas')")}</div></div>
        <div id="tm-resultado" style="margin-top:1rem"></div>`)
    } else {
      const d = await llamar('/resumen')
      const k = d.claves || {}
      const ok = (b) => b ? badge('Listo', '#166534', '#dcfce7') : badge('Falta', '#92400e', '#fef3c7')
      body.innerHTML = card(`<h3 style="margin:0 0 0.6rem;font-size:1rem">Conectar la app de Temu</h3>
        <p style="margin:0 0 10px;font-size:0.84rem;color:#555">Cuando Temu apruebe la app (Partner Platform → Gestión de apps), haz esto:</p>
        <ol style="margin:0 0 12px;padding-left:18px;font-size:0.84rem;color:#555;line-height:1.8">
          <li>Copia el <b>App Key</b> y el <b>App Secret</b> de tu app en Partner Platform y pégalos en <b>Conexiones → Temu</b>. ${ok(k.app_key && k.app_secret)}</li>
          <li>En el <b>Seller Center</b> de Temu (Gestión del sistema → Autorización de apps) autoriza la app y copia el <b>Access Token</b>; pégalo también en Conexiones → Temu. ${ok(k.access_token)}</li>
          <li>Regresa aquí y pulsa <b>Probar conexión</b>.</li>
          <li>Revisa la pestaña <b>Productos</b>: el SKU de cada talla en Temu debe ser el mismo código que tiene la variante en el ERP (así se relacionan existencias y pedidos).</li>
          <li>Pulsa «Ver qué cambiaría» en <b>Existencias</b> y, si todo se ve bien, enciende la automatización en <b>Resumen</b>.</li></ol>
        <p style="margin:0 0 10px;font-size:0.78rem;color:#888">Temu solo acepta llamadas desde la IP que registraste en el cuestionario de la app (la misma de SHEIN).</p>
        <div style="display:flex;gap:8px;flex-wrap:wrap">${btn('Probar conexión', 'window._tmProbar()', true)}${btn('Ir a Conexiones', "window.navegarA && window.navegarA('conexiones')")}</div><div id="tm-probar" style="margin-top:12px"></div>`)
    }
  } catch (e) { body.innerHTML = aviso(esc(e.message || e), 'error') }
}

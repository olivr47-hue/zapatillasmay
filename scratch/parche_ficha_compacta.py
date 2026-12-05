import io
p = 'frontend/tienda/producto.html'
s = io.open(p, encoding='utf-8').read()

# 1) tira compacta de 3 iconos (reemplaza entrega-card + pagos-fila)
a = s.index('    <div class="entrega-card">')
b = s.index('    <p id="viendo-counter"')
tira = '''    <div class="ficha-tira">
      <div><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 7h11v9H3zM14 10h4l3 3v3h-7z"/><circle cx="7" cy="17.5" r="1.6"/><circle cx="17" cy="17.5" r="1.6"/></svg><b>Llega en 1–3 días</b><span>A todo México</span></div>
      <div><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 12a8 8 0 0 1 14-5.3M20 12a8 8 0 0 1-14 5.3"/><path d="M18 3v4h-4M6 21v-4h4"/></svg><b>Cambio y garantía</b><span>30 días</span></div>
      <div><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/></svg><b>Pago seguro</b><span>Tarjeta · SPEI · OXXO</span></div>
    </div>
'''
s = s[:a] + tira + s[b:]

# 2) quitar tira inferior duplicada
a = s.index('    <div style="display:flex;align-items:center;justify-content:center;gap:14px;margin-top:14px;margin-bottom:4px;font-size:0.72rem;color:#8B6A54;flex-wrap:wrap">')
b = s.index('    <div id="sucursal-badge"')
s = s[:a] + s[b:]

# 3) WhatsApp en una linea
a = s.index('    <div style="background:#fff8f5;border:1px solid rgba(200,150,122,0.35);border-radius:12px;padding:14px 16px;margin-top:14px">')
b = s.index('    <div id="sucursal-badge"')
wa = '''    <a href="https://wa.me/5214792244560?text=${encodeURIComponent(`Hola, me interesa el modelo ${p.nombre} y tengo algunas dudas. ¿Me pueden ayudar?`)}" target="_blank" rel="noopener" style="display:flex;align-items:center;justify-content:center;gap:8px;margin-top:12px;padding:10px;border:1px solid rgba(37,211,102,0.5);border-radius:10px;font-size:0.84rem;font-weight:600;color:#1a8f46;text-decoration:none">¿Dudas con este modelo? Escríbenos por WhatsApp</a>

'''
s = s[:a] + wa + s[b:]

# 4) CSS
css = '''    .ficha-tira { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin: 14px 0 0; }
    .ficha-tira > div { background: #fff; border: 1px solid rgba(200,150,122,0.28); border-radius: 12px; padding: 10px 6px; text-align: center; display: flex; flex-direction: column; align-items: center; gap: 2px; }
    .ficha-tira svg { width: 22px; height: 22px; fill: none; stroke: #8B6A54; stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; margin-bottom: 2px; }
    .ficha-tira b { font-size: 0.8rem; color: var(--black); line-height: 1.25; }
    .ficha-tira span { font-size: 0.74rem; color: var(--gray); line-height: 1.25; }
    #franja-carrito { position: fixed; left: 0; right: 0; bottom: 0; z-index: 9500; background: #fff; border-top: 1px solid rgba(200,150,122,0.35); box-shadow: 0 -8px 30px rgba(42,26,14,0.18); padding: 14px 18px calc(14px + env(safe-area-inset-bottom)); transform: translateY(110%); transition: transform 0.35s var(--ease-out); }
    #franja-carrito.visible { transform: translateY(0); }
    #franja-carrito .fc-in { max-width: 560px; margin: 0 auto; }
    #franja-carrito .fc-tit { font-size: 0.9rem; font-weight: 700; color: var(--black); margin: 0 0 8px; display: flex; justify-content: space-between; gap: 10px; }
    #franja-carrito .fc-x { background: none; border: none; font-size: 1.3rem; line-height: 1; color: #999; cursor: pointer; padding: 0 4px; }
    #franja-carrito .fc-barra { height: 8px; border-radius: 100px; background: #f1e6dd; overflow: hidden; }
    #franja-carrito .fc-barra span { display: block; height: 100%; background: linear-gradient(90deg,#C8967A,#b5687a); border-radius: 100px; transition: width 0.5s; }
    #franja-carrito .fc-txt { font-size: 0.8rem; color: #5a4636; margin: 8px 0 12px; line-height: 1.4; }
    #franja-carrito .fc-btns { display: flex; gap: 10px; }
    #franja-carrito .fc-btns button, #franja-carrito .fc-btns a { flex: 1; text-align: center; padding: 13px 10px; border-radius: 100px; font-family: var(--font-body); font-size: 0.88rem; font-weight: 700; cursor: pointer; text-decoration: none; }
    #franja-carrito .fc-seguir { background: #fff; border: 1.5px solid #C8967A; color: #8B6A54; }
    #franja-carrito .fc-pagar { background: linear-gradient(135deg,#C8967A,#b5687a); border: none; color: #fff; }
'''
marker = '    .entrega-card { margin: 14px 0 0;'
assert marker in s
s = s.replace(marker, css + marker, 1)

# 5) franja JS
fn = '''function mostrarFranjaCarrito() {
  try {
    const cfg = window._cfgEnvio || { gratis_desde: 1299 }
    const c = JSON.parse(localStorage.getItem('zm_carrito') || '[]')
    const pares = c.reduce((s, i) => s + (i.es_corrida ? i.cantidad * 6 : i.cantidad), 0)
    const sub = c.reduce((s, i) => s + (pares >= 3 ? parseFloat(i.precio_mayoreo3 || i.precio_menudeo) : parseFloat(i.precio_menudeo)) * (i.es_corrida ? i.cantidad * 6 : i.cantidad), 0)
    const falta = Math.max(0, Math.round(cfg.gratis_desde - sub))
    const pct = Math.min(100, Math.round(sub / cfg.gratis_desde * 100))
    let el = document.getElementById('franja-carrito')
    if (!el) { el = document.createElement('div'); el.id = 'franja-carrito'; document.body.appendChild(el) }
    const txt = falta === 0 ? '¡Tu pedido ya lleva envío gratis!' : `Te faltan <b>$${falta.toLocaleString('es-MX')}</b> para envío gratis.`
    const ahorro = pares < 3 ? ` Con 3 pares ahorras $60 en cada uno.` : ` Ya tienes $60 de descuento en cada par.`
    el.innerHTML = `<div class="fc-in"><p class="fc-tit"><span>Agregado al carrito (${pares} par${pares !== 1 ? 'es' : ''})</span><button class="fc-x" aria-label="Cerrar" onclick="cerrarFranjaCarrito()">×</button></p><div class="fc-barra"><span style="width:${pct}%"></span></div><p class="fc-txt">${txt}${ahorro}</p><div class="fc-btns"><button class="fc-seguir" onclick="cerrarFranjaCarrito()">Seguir comprando</button><a class="fc-pagar" href="/carrito">Pagar</a></div></div>`
    requestAnimationFrame(() => el.classList.add('visible'))
    clearTimeout(window._franjaT); window._franjaT = setTimeout(cerrarFranjaCarrito, 14000)
  } catch (e) {}
}
function cerrarFranjaCarrito() { const el = document.getElementById('franja-carrito'); if (el) el.classList.remove('visible') }

function _actualizarBadgeCarrito(carrito) {'''
old = 'function _actualizarBadgeCarrito(carrito) {'
assert old in s
s = s.replace(old, fn, 1)
old2 = "  mostrarToast('✓ Agregado al carrito')\n  const _btnAgregar"
assert old2 in s
s = s.replace(old2, "  mostrarToast('✓ Agregado al carrito')\n  mostrarFranjaCarrito()\n  const _btnAgregar", 1)
io.open(p, 'w', encoding='utf-8', newline='').write(s)
print('ok')

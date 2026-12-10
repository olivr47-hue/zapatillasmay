// ═══ Link de cobro libre (solo administrador): link de Mercado Pago por un monto, sin pedido ═══════════════════════════
const esc = (v) => String(v == null ? '' : v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;')

window.cargarCobroLibre = async function () {
  const content = document.getElementById('content')
  if (window._empleadoActual?.rol !== 'admin') { content.innerHTML = '<p style="padding:2rem;color:#888">Solo para administradores.</p>'; return }
  content.innerHTML = `<div style="margin-bottom:1rem"><p style="font-size:0.7rem;font-weight:700;letter-spacing:0.1em;color:#E91E8C;text-transform:uppercase;margin:0 0 3px">Cobros</p>
    <h2 style="font-size:1.3rem;font-weight:800;margin:0">🔗 Link de cobro libre</h2>
    <p style="font-size:0.78rem;color:#64748b;margin:4px 0 0;max-width:560px">Genera un link de Mercado Pago por el monto que escribas. <strong>No crea pedido ni mueve inventario ni finanzas</strong>: el pago lo ves en tu cuenta de Mercado Pago. Úsalo para adeudos anteriores al sistema.</p></div>
    <div class="table-card" style="padding:1rem;max-width:460px">
      <label style="font-size:0.78rem;font-weight:600">Monto (MXN)</label>
      <input id="cl-monto" class="form-input" type="number" min="10" step="0.01" placeholder="560" style="margin:4px 0 10px;width:100%">
      <label style="font-size:0.78rem;font-weight:600">Concepto (lo ve quien paga)</label>
      <input id="cl-concepto" class="form-input" maxlength="120" placeholder="Adeudo anterior - Zapatillas May" style="margin:4px 0 12px;width:100%">
      <button class="btn btn-primary" id="cl-btn" onclick="generarCobroLibre()">Generar link</button>
      <div id="cl-res" style="margin-top:12px"></div>
    </div>`
}

window.generarCobroLibre = async function () {
  const monto = parseFloat(document.getElementById('cl-monto').value)
  const concepto = document.getElementById('cl-concepto').value.trim()
  const res = document.getElementById('cl-res'), btn = document.getElementById('cl-btn')
  if (!(monto >= 10)) { res.innerHTML = '<p style="color:#dc2626">Escribe un monto de al menos $10.</p>'; return }
  btn.disabled = true; res.innerHTML = '<p style="color:#888">Generando…</p>'
  try {
    const r = await fetch('/api/pagos/link-cobro-libre', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ monto, concepto }) })
    const d = await r.json().catch(() => ({}))
    if (!r.ok) throw new Error(d.error || d.detail || 'Error')
    res.innerHTML = `<p style="font-size:0.8rem;margin:0 0 6px">Link por <strong>$${Number(d.monto).toLocaleString('es-MX', { minimumFractionDigits: 2 })}</strong> · ${esc(d.concepto)}</p>
      <input id="cl-link" class="form-input" readonly value="${esc(d.link)}" style="width:100%;font-size:0.78rem" onclick="this.select()">
      <div style="margin-top:8px;display:flex;gap:8px"><button class="btn btn-secondary" onclick="navigator.clipboard.writeText(document.getElementById('cl-link').value).then(()=>{this.textContent='¡Copiado!'})">Copiar link</button>
      <a class="btn btn-secondary" style="text-decoration:none" target="_blank" rel="noopener" href="https://wa.me/?text=${encodeURIComponent('Hola, aquí tienes tu link de pago: ' + d.link)}">Enviar por WhatsApp</a></div>`
  } catch (e) { res.innerHTML = `<p style="color:#dc2626">No se pudo generar: ${esc(e.message)}</p>` }
  btn.disabled = false
}

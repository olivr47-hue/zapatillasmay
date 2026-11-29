p='frontend/panel/src/panel.js'
s=open(p,encoding='utf-8').read()
def rep(a,b,n=1):
    global s
    assert s.count(a)==n,(s.count(a),a[:80])
    s=s.replace(a,b)

rep('<div style="display:flex;gap:6px;flex-wrap:wrap">${chips}</div>','<div class="chips-tallas" style="display:flex;gap:9px;flex-wrap:wrap">${chips}</div>',5)

def region(ini, fin):
    a = s.index(ini); b = s.index(fin, a)
    return a, b

def edit_region(ini, fin, fn_add, fn_quitar):
    global s
    a, b = region(ini, fin)
    r = s[a:b]
    # apertura del chip
    ap = f"""        return `
        <button onclick="{fn_add}('${{v.id}}'"""
    assert r.count(ap)==1, ('ap', ini)
    r = r.replace(ap, f"""        return `
        <div class="chip-box" style="position:relative;display:inline-block">
        <button onclick="{fn_add}('${{v.id}}'""")
    cierre = """</span>` : ''}
        </button>
      `}).join('')"""
    assert r.count(cierre)==1, ('cierre', ini)
    r = r.replace(cierre, """</span>` : ''}
        </button>
        ${yaAgregado > 0 ? `<button type="button" class="chip-menos" onclick="%s('${v.id}')" title="Quitar 1 par" aria-label="Quitar 1 par">−</button>` : ''}
        </div>
      `}).join('')""" % fn_quitar)
    ini2 = "  resultadosDiv.innerHTML = prodsFiltrados.map(p => {"
    assert r.count(ini2)==1
    r = r.replace(ini2, "  const _stRes = resultadosDiv.scrollTop\n" + ini2)
    fin2 = """    }).join('')
  }).join('')
}"""
    assert r.rstrip().endswith(fin2), ('fin', ini)
    r = r.rstrip()[:-1] + "  resultadosDiv.scrollTop = _stRes\n}\n\n"
    s = s[:a] + r + s[b:]

edit_region("window.buscarProductoRecibir =", "window.agregarProductoRecibir =", "agregarProductoRecibir", "quitarProductoRecibir")
edit_region("window.buscarProductoNC =", "window.agregarProductoNC =", "agregarProductoNC", "quitarProductoNC")

rep("window.renderListaRecibir = () => {\n  const cont = document.getElementById('rec-lista')\n  if (!cont) return\n",
"""// Quita 1 par de esa talla (si era el último, la quita de la lista)
window.quitarProductoRecibir = (varianteId) => {
  const items = window._recibirItems || []
  const idx = items.findIndex(i => i.variante_id === varianteId)
  if (idx < 0) return
  if ((items[idx].cantidad || 1) > 1) {
    items[idx].cantidad -= 1
    if ((items[idx].a_estanteria || 0) > items[idx].cantidad) items[idx].a_estanteria = items[idx].cantidad
  } else items.splice(idx, 1)
  renderListaRecibir()
  const buscador = document.getElementById('rec-buscar')
  if (buscador) buscarProductoRecibir(buscador.value)
}

// Cantidad de un renglón con botones − / + (con 1 par, el − se apaga: para quitarlo está la ✕)
window.cambiarCantidadRecibirPaso = (idx, delta) => {
  const item = (window._recibirItems || [])[idx]
  if (!item) return
  item.cantidad = Math.max(1, (parseInt(item.cantidad) || 1) + delta)
  if ((item.a_estanteria || 0) > item.cantidad) item.a_estanteria = item.cantidad
  renderListaRecibir()
  const buscador = document.getElementById('rec-buscar')
  if (buscador) buscarProductoRecibir(buscador.value)
}

window.renderListaRecibir = () => {
  const cont = document.getElementById('rec-lista')
  if (!cont) return
  const _stLista = cont.scrollTop
""")
rep("""        <input type="number" min="1" value="${item.cantidad}" oninput="actualizarCantidadRecibir(${idx}, this.value)"
               title="Cantidad que llegó" style="width:50px;text-align:center;border:1px solid #ddd;border-radius:6px;padding:4px;font-size:0.85rem">""",
"""        <div class="stepper-cant" style="display:flex;align-items:center;gap:3px">
          <button type="button" class="stepper-btn" onclick="cambiarCantidadRecibirPaso(${idx}, -1)" aria-label="Quitar un par" ${item.cantidad <= 1 ? 'disabled' : ''}>−</button>
          <input type="number" min="1" value="${item.cantidad}" oninput="actualizarCantidadRecibir(${idx}, this.value)"
                 title="Cantidad que llegó" style="width:50px;text-align:center;border:1px solid #ddd;border-radius:6px;padding:4px;font-size:0.85rem">
          <button type="button" class="stepper-btn" onclick="cambiarCantidadRecibirPaso(${idx}, 1)" aria-label="Agregar un par">+</button>
        </div>""")
rep("""    `).join('')
  actualizarTotalRecibir()
}""","""    `).join('')
  cont.scrollTop = _stLista
  actualizarTotalRecibir()
}""")

rep("window.renderListaNC = () => {\n  const cont = document.getElementById('nc-lista')\n  if (!cont) return\n",
"""window.quitarProductoNC = (varianteId) => {
  const items = window._ncItems || []
  const idx = items.findIndex(i => i.variante_id === varianteId)
  if (idx < 0) return
  if ((items[idx].cantidad || 1) > 1) items[idx].cantidad -= 1
  else items.splice(idx, 1)
  renderListaNC()
  const buscador = document.getElementById('nc-buscar')
  if (buscador) buscarProductoNC(buscador.value)
}

window.cambiarCantidadNCPaso = (idx, delta) => {
  const item = (window._ncItems || [])[idx]
  if (!item) return
  item.cantidad = Math.max(1, (parseInt(item.cantidad) || 1) + delta)
  renderListaNC()
  const buscador = document.getElementById('nc-buscar')
  if (buscador) buscarProductoNC(buscador.value)
}

window.renderListaNC = () => {
  const cont = document.getElementById('nc-lista')
  if (!cont) return
  const _stNC = cont.scrollTop
""")
rep("""        <input type="number" min="1" value="${item.cantidad}" oninput="actualizarCantidadNC(${idx}, this.value)"
               title="Cantidad" style="width:50px;text-align:center;border:1px solid #ddd;border-radius:6px;padding:4px;font-size:0.85rem">""",
"""        <div class="stepper-cant" style="display:flex;align-items:center;gap:3px">
          <button type="button" class="stepper-btn" onclick="cambiarCantidadNCPaso(${idx}, -1)" aria-label="Quitar un par" ${item.cantidad <= 1 ? 'disabled' : ''}>−</button>
          <input type="number" min="1" value="${item.cantidad}" oninput="actualizarCantidadNC(${idx}, this.value)"
                 title="Cantidad" style="width:50px;text-align:center;border:1px solid #ddd;border-radius:6px;padding:4px;font-size:0.85rem">
          <button type="button" class="stepper-btn" onclick="cambiarCantidadNCPaso(${idx}, 1)" aria-label="Agregar un par">+</button>
        </div>""")
rep("""    `).join('')
  actualizarMontoSugeridoNC()
}""","""    `).join('')
  cont.scrollTop = _stNC
  actualizarMontoSugeridoNC()
}""")
open(p,'w',encoding='utf-8').write(s)
print('ok')

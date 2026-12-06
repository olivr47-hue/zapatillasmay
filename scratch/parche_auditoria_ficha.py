import io, re
p = 'frontend/tienda/producto.html'
s = io.open(p, encoding='utf-8').read()

def sub1(old, new):
    global s
    assert old in s, old[:60]
    s = s.replace(old, new, 1)

ICON = 'width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="flex-shrink:0;vertical-align:-3px"'
PIN = f'<svg {ICON}><path d="M12 21s-7-6.2-7-11a7 7 0 0 1 14 0c0 4.8-7 11-7 11z"/><circle cx="12" cy="10" r="2.5"/></svg>'
RULER = f'<svg {ICON}><path d="M3 17L17 3l4 4L7 21z"/><path d="M7 13l2 2M10 10l2 2M13 7l2 2"/></svg>'
EYE = f'<svg {ICON}><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>'
SAD = f'<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="#991b1b" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M8 16c1-1.4 2.4-2 4-2s3 .6 4 2M9 10h.01M15 10h.01"/></svg>'

# emojis -> iconos de linea
sub1('<span style="font-size:1.2rem;flex-shrink:0">😔</span>', f'<span style="flex-shrink:0;display:flex">{SAD}</span>')
sub1('📏 Guía de tallas', f'{RULER} Guía de tallas')
sub1('👁 <span id="viendo-num">', f'{EYE} <span id="viendo-num">')
sub1('<span>📍</span><span>También disponible', f'<span style="display:flex">{PIN}</span><span>También disponible')
sub1('<span style="font-size:1.1rem;flex-shrink:0">📍</span>', f'<span style="flex-shrink:0;display:flex;color:#166534">{PIN}</span>')

# logos de pago bajo la tira
logos = '''    <div class="pago-logos" aria-label="Formas de pago: Visa, Mastercard, OXXO, SPEI y Mercado Pago">
      <span class="pl pl-visa" aria-label="Visa">VISA</span>
      <span class="pl" aria-label="Mastercard"><svg width="30" height="19" viewBox="0 0 30 19" aria-hidden="true"><circle cx="10" cy="9.5" r="8" fill="#EB001B"/><circle cx="20" cy="9.5" r="8" fill="#F79E1B"/><path d="M15 3.2a8 8 0 0 1 0 12.6 8 8 0 0 1 0-12.6z" fill="#FF5F00"/></svg></span>
      <span class="pl pl-oxxo" aria-label="OXXO">OXXO</span>
      <span class="pl pl-spei" aria-label="SPEI">SPEI</span>
      <span class="pl pl-mp" aria-label="Mercado Pago">mercado<b>pago</b></span>
    </div>
'''
sub1('''    </div>
    <p id="viendo-counter"''', '''    </div>
''' + logos + '''    <p id="viendo-counter"''')

# indicador de horma junto a las tallas
sub1('''    <div class="talla-grid" id="talla-grid"></div>
''', '''    <div class="talla-grid" id="talla-grid"></div>
    ${(() => { const h = (p.horma || '').trim().toLowerCase(); const t = h === 'reducida' ? ['Horma reducida: corre chico, considera una talla más', '#b45309'] : h === 'amplia' ? ['Horma amplia: corre grande, considera una talla menos', '#b45309'] : ['Horma normal: elige tu talla habitual', '#166534']; return `<p class="horma-chip" style="color:${t[1]}"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12l5 5L20 7"/></svg>${t[0]}</p>` })()}
''')

# Tu talla (recuerda la ultima talla elegida)
sub1("""    return `<button class="talla-btn ${agotada ? 'agotada' : ''}" id="tbtn-${t.replace('.','_')}\"""", """    const esMia = !agotada && String(t) === String(localStorage.getItem('zm_mi_talla') || '')
    const miLabel = esMia ? `<span style="display:block;font-size:0.72rem;color:#166534;font-weight:700;line-height:1.1;margin-top:1px">Tu talla</span>` : ''
    return `<button class="talla-btn ${agotada ? 'agotada' : ''}" id="tbtn-${t.replace('.','_')}\"""")
sub1("""aria-disabled="true" title="Agotada"' : ''}>${t}${stockLabel}</button>`""", """aria-disabled="true" title="Agotada"' : ''}>${t}${stockLabel}${miLabel}</button>`""")
sub1("""  tallaSeleccionada = talla
  document.querySelectorAll('.talla-btn')""", """  tallaSeleccionada = talla
  try { localStorage.setItem('zm_mi_talla', String(talla)) } catch (e) {}
  document.querySelectorAll('.talla-btn')""")

# CSS
css = '''    .pago-logos { display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 8px; margin: 10px 0 0; }
    .pago-logos .pl { display: inline-flex; align-items: center; justify-content: center; height: 28px; min-width: 52px; padding: 0 10px; background: #fff; border: 1px solid #e5ddd6; border-radius: 6px; font-size: 0.8rem; font-weight: 800; letter-spacing: 0.02em; }
    .pago-logos .pl-visa { color: #1A1F71; font-style: italic; font-size: 0.9rem; }
    .pago-logos .pl-oxxo { color: #E31837; background: #FFD500; border-color: #FFD500; }
    .pago-logos .pl-spei { color: #1c3f94; }
    .pago-logos .pl-mp { color: #009EE3; font-weight: 600; font-size: 0.8rem; }
    .pago-logos .pl-mp b { color: #2D3277; font-weight: 800; }
    .horma-chip { display: flex; align-items: center; gap: 6px; font-size: 0.8125rem; font-weight: 600; margin: 8px 0 0; line-height: 1.3; }
'''
sub1('    .ficha-tira { display: grid;', css + '    .ficha-tira { display: grid;')
sub1('.ficha-tira span { font-size: 0.74rem;', '.ficha-tira span { font-size: 0.8125rem;')

# tamanos de texto: en el bloque de la ficha, nada por debajo de 13px
a = s.index('  sec.innerHTML = `')
b = s.index('<div class="share-row">', a)
bloque = s[a:b]
def bump(m):
    v = float(m.group(1))
    return 'font-size:0.8125rem' if v < 0.8125 and v >= 0.5 else m.group(0)
bloque2 = re.sub(r'font-size:\s*(0?\.\d+)rem', bump, bloque)
# el circulito numerado de los pasos (1, 2) no es texto de lectura: se queda en su tamano
bloque2 = bloque2.replace('border-radius:50%;font-size:0.8125rem;font-weight:700', 'border-radius:50%;font-size:0.6rem;font-weight:700')
s = s[:a] + bloque2 + s[b:]
io.open(p, 'w', encoding='utf-8', newline='').write(s)
print('ok')

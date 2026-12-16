// ═══ Entrada coreografiada de cada sección ═══════════════════════════════════════════════════════════════════════════
// Cuando se abre una sección (Productos, Inventario, Pedidos…), lo que se ve en la primera pantalla (títulos, botones, filtros, tarjetas
// de cifras y tablas) entra una pieza tras otra, de arriba hacia abajo y de izquierda a derecha, con un pequeño rebote.
// Solo es apariencia: usa la animación del navegador y no deja nada pegado a los elementos.
(function () {
  if (window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches) return
  const SEL = 'h1, h2, h3, button, select, input.form-input, .stat-card, .table-card, .table-header, .dash-card, .dash-kpi-v, .dash-kpi-mini, .dash-banner, [class*="chip"], [class*="tab"]'
  let t = null
  function correr(cont) {
    const alto = window.innerHeight || 800
    const vistos = []
    cont.querySelectorAll(SEL).forEach(e => {
      if (e.dataset.coreo || e.closest('thead, tbody, .sidebar, .topbar, #sidebar')) return
      const r = e.getBoundingClientRect()
      if (!r.width || !r.height || r.bottom < 0 || r.top > alto * 1.05) return
      // un contenedor y su contenido no se animan a la vez: se anima el de más afuera (el interior sigue por escalonado)
      if (e.parentElement && e.parentElement.closest(SEL) && e.matches('button, select, input, h1, h2, h3') === false) return
      e.dataset.coreo = '1'
      vistos.push(e)
    })
    vistos.sort((a, b) => {
      const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect()
      return (Math.round(ra.top / 40) - Math.round(rb.top / 40)) || (ra.left - rb.left)
    })
    vistos.slice(0, 48).forEach((e, i) => {
      try {
        e.animate(
          [{ opacity: 0, transform: 'translateY(26px) scale(0.93)' }, { opacity: 1, transform: 'translateY(0) scale(1)' }],
          { duration: 650, delay: Math.min(i * 40, 900), easing: 'cubic-bezier(0.34,1.35,0.64,1)', fill: 'backwards' }
        )
      } catch (er) {}
    })
  }
  function observar() {
    const cont = document.querySelector('.content')
    if (!cont) return setTimeout(observar, 400)
    new MutationObserver((muts) => {
      // solo cuando se arma la página (cambian los hijos directos de .content), no por cambios internos
      if (!muts.some(m => m.target === cont && m.addedNodes.length)) return
      clearTimeout(t); t = setTimeout(() => correr(cont), 90)
    }).observe(cont, { childList: true })
    correr(cont)
  }
  observar()
})()

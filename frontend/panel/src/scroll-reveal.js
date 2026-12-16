// ═══ Aparición al hacer scroll (como el sitio de Innovart) ═══════════════════════════════════════════════════════════
// Las tarjetas que están más abajo de la pantalla entran con un desvanecido y un pequeño ascenso, una tras otra, cuando llegas a ellas.
// Solo es apariencia: lo que ya se ve al abrir la sección no se oculta, y al terminar la animación la tarjeta vuelve a su estado normal.
(function () {
  if (window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches) return
  if (!('IntersectionObserver' in window)) return
  const SEL = '.content .dash-card, .content .dash-kpi-v, .content .dash-kpi-mini, .content .stat-card, .content .table-card, .content .dash-banner, .content #tareas-equipo-card, .content #atencion-hoy-card'
  const io = new IntersectionObserver((es) => {
    es.forEach(x => {
      if (!x.isIntersecting) return
      const e = x.target
      io.unobserve(e)
      e.classList.add('mv-in')
      setTimeout(() => { e.classList.remove('mv', 'mv-in'); e.style.removeProperty('--mvd') }, 1100)   // devuelve sus transiciones normales (hover, etc.)
    })
  }, { threshold: 0, rootMargin: '0px 0px -5% 0px' })
  const vh = () => window.innerHeight || 800
  let pendiente = false
  function revisar() {
    pendiente = false
    const grupos = new Map()
    document.querySelectorAll(SEL).forEach(e => {
      if (e.dataset.mvListo) return
      const r = e.getBoundingClientRect()
      if (!r.width || !r.height) return                                  // oculta (otra pestaña): se revisa cuando se muestre
      e.dataset.mvListo = '1'
      if (e.parentElement && e.parentElement.classList.contains('content')) return   // la página completa ya tiene su propia entrada
      if (r.top < vh() * 0.92) return                                     // ya visible al abrir: no se oculta
      if (r.height > vh() * 1.2) return                                   // listas enormes (Clientes, Pedidos): nunca se ocultan, su botón de arriba tiene que verse siempre
      const p = e.parentElement, n = grupos.get(p) || 0
      grupos.set(p, n + 1)
      e.classList.add('mv')
      e.style.setProperty('--mvd', Math.min(n, 5) * 0.08 + 's')
      io.observe(e)
    })
  }
  const pedir = () => { if (!pendiente) { pendiente = true; setTimeout(revisar, 160) } }
  new MutationObserver(pedir).observe(document.body, { childList: true, subtree: true })
  window.addEventListener('load', pedir)
  setInterval(pedir, 1500)   // por si una pestaña oculta se muestra sin cambiar el contenido
})()

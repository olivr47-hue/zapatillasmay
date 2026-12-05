import io
p = 'frontend/tienda/index.html'
s = io.open(p, encoding='utf-8').read()
a = s.index('<p class="hero-offer"')
b = s.index('</p>', a) + 4
badge = '''
    <a href="https://www.google.com/maps/search/?api=1&query=Zapatillas+May+Le%C3%B3n+Guanajuato" target="_blank" rel="noopener noreferrer" aria-label="4.7 estrellas con 22 opiniones en Google — ver reseñas" style="display:inline-flex;align-items:center;gap:8px;margin:10px 0 0 8px;padding:7px 14px;background:rgba(255,255,255,0.92);border-radius:100px;text-decoration:none;font-family:var(--font-body);font-size:0.78rem;color:#2A1A0E;vertical-align:middle"><svg width="16" height="16" viewBox="0 0 48 48" aria-hidden="true"><path fill="#4285F4" d="M45.12 24.5c0-1.56-.14-3.06-.4-4.5H24v8.51h11.84c-.51 2.75-2.06 5.08-4.39 6.64v5.52h7.11c4.16-3.83 6.56-9.47 6.56-16.17z"/><path fill="#34A853" d="M24 46c5.94 0 10.92-1.97 14.56-5.33l-7.11-5.52c-1.97 1.32-4.49 2.1-7.45 2.1-5.73 0-10.58-3.87-12.31-9.07H4.34v5.7C7.96 41.07 15.4 46 24 46z"/><path fill="#FBBC05" d="M11.69 28.18c-.44-1.32-.69-2.73-.69-4.18s.25-2.86.69-4.18v-5.7H4.34A21.99 21.99 0 0 0 2 24c0 3.55.85 6.91 2.34 9.88l7.35-5.7z"/><path fill="#EA4335" d="M24 10.75c3.23 0 6.13 1.11 8.41 3.29l6.31-6.31C34.91 4.18 29.93 2 24 2 15.4 2 7.96 6.93 4.34 14.12l7.35 5.7c1.73-5.2 6.58-9.07 12.31-9.07z"/></svg><b>4.7</b><span style="color:#FBBC05;letter-spacing:1px" aria-hidden="true">★★★★★</span><span>22 opiniones en Google</span></a>'''
s = s[:b] + badge + s[b:]
io.open(p, 'w', encoding='utf-8', newline='').write(s)
print('ok')

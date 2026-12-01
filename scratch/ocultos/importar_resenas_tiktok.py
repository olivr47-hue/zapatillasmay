import csv, os, re
M = {  # id de producto en TikTok -> sku_interno del ERP (solo coincidencias exactas por codigo de modelo)
 '1736660065646642284':'M-BOT-0304','1737485228343526508':'M-BOT-0345','1736488376438260844':'E-BTN-0137','1737485228343395436':'M-TAC-0338',
 '1737485131938301036':'M-BTN-0344','1736488376438522988':'O-TAC-0176','1737683664092759148':'M-BTN-0332','1737683664091710572':'M-TAC-0360',
 '1736488358041519212':'O-BOT-0281','1736488358045582444':'J-TAC-0257','1736488376439571564':'M-TAC-0122','1736488376444945516':'M-TAC-0248',
 '1736488358042043500':'I-TAC-0152','1731274161253811308':'J-TAC-0071'}
q = lambda s: "'" + s.replace("'", "''") + "'"
vals = []
EXCLUIR = ('no me quedaron',)   # 5 estrellas pero el texto desaconseja el modelo: no es una reseña positiva
n = 0
for x in csv.DictReader(open(os.path.expanduser('~/Downloads/20261201_tts_reviews.csv'), encoding='utf-8')):
    t = re.sub(r'\s+', ' ', x['review_text']).strip()
    if x['rating'] not in ('4', '5') or len(t) < 8 or x['product_id'] not in M:
        continue
    if any(e in t.lower() for e in EXCLUIR):
        continue
    if len(t) > 480:
        t = t[:480].rsplit(' ', 1)[0] + '…'
    n += 1
    vals.append(f"((select id from productos where sku_interno={q(M[x['product_id']])}), {int(x['rating'])}, {q(t[:500])}, 'Cliente de TikTok Shop', true, {q(x['review_date'] + '-06')}::timestamptz, 'tiktok', {q(x['order_id'] + '-' + x['product_id'] + '-' + str(n))})")
sql = "insert into resenas_producto (producto_id, calificacion, comentario, nombre_cliente, aprobada, created_at, origen, externo_id) values\n" + ",\n".join(vals) + "\non conflict do nothing returning id;"
open('scratch/ocultos/importar_resenas_tiktok.sql', 'w', encoding='utf-8').write(sql)
print(len(vals), 'reseñas')

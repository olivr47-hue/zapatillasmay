"""Limpiador de fotos local (modo IA) -- Zapatillas May.
Elige tus fotos originales de la camara; guarda las limpias en la carpeta 'limpias' (junto a las originales).
Despues sube esas fotos al panel con la casilla 'Limpiar fotos' APAGADA."""
import os, sys, threading, traceback
os.environ["LIMPIAR_CON_IA"] = "1"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tkinter as tk
from tkinter import filedialog, ttk, messagebox
import limpiar_foto as L
L.USAR_IA = True

EXT = (".jpg", ".jpeg", ".png", ".webp", ".JPG", ".JPEG", ".PNG")

def procesar(rutas, barra, estado, boton):
    ok, fallos = 0, []
    for i, r in enumerate(rutas, 1):
        estado.set(f"Limpiando {i} de {len(rutas)}: {os.path.basename(r)}")
        try:
            carpeta = os.path.join(os.path.dirname(r), "limpias")
            os.makedirs(carpeta, exist_ok=True)
            out = L.limpiar_foto(open(r, "rb").read(), lado=2000, ocupa=0.90, sombra=True)
            nombre = os.path.splitext(os.path.basename(r))[0] + ".jpg"
            open(os.path.join(carpeta, nombre), "wb").write(out)
            ok += 1
        except Exception as e:
            fallos.append(f"{os.path.basename(r)}: {e}")
        barra["value"] = i * 100 / len(rutas)
    estado.set(f"Listo: {ok} limpias" + (f", {len(fallos)} con problema" if fallos else "") + ". Estan en la carpeta 'limpias'.")
    boton.config(state="normal")
    if fallos:
        messagebox.showwarning("Algunas fotos no se pudieron limpiar", "\n".join(fallos[:15]) + "\n\nEsas sube la original.")
    if ok:
        try: os.startfile(os.path.join(os.path.dirname(rutas[0]), "limpias"))
        except Exception: pass

def elegir():
    rutas = filedialog.askopenfilenames(title="Elige las fotos originales", filetypes=[("Fotos", "*.jpg *.jpeg *.png *.webp")])
    if not rutas: return
    boton.config(state="disabled"); barra["value"] = 0
    threading.Thread(target=procesar, args=(list(rutas), barra, estado, boton), daemon=True).start()

raiz = tk.Tk(); raiz.title("Limpiador de fotos - Zapatillas May"); raiz.geometry("460x190")
ttk.Label(raiz, text="Elige las fotos originales de la camara.\nSe guardan limpias en la carpeta 'limpias'.", justify="center").pack(pady=14)
boton = ttk.Button(raiz, text="Elegir fotos...", command=elegir); boton.pack()
barra = ttk.Progressbar(raiz, length=380); barra.pack(pady=12)
estado = tk.StringVar(value="Esperando fotos"); ttk.Label(raiz, textvariable=estado).pack()
raiz.mainloop()

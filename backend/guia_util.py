"""Utilidades para las guías de envío en PDF (TikTok, SHEIN, Mercado Libre).

La estación de empaque necesita saber qué números trae impresa una guía para poder compararlos con el código que se escanea
cuando se pega en el paquete (así detecta que se pegó la guía de OTRO pedido). Los números se leen del texto del propio PDF.
"""
import io
import re


def tokens_guia(pdf_bytes, maximo=40):
    """Números/códigos largos que aparecen impresos en el PDF de la guía (sin espacios ni guiones). Lista vacía si no se pudo leer."""
    try:
        from pypdf import PdfReader
        texto = "\n".join((pg.extract_text() or "") for pg in PdfReader(io.BytesIO(pdf_bytes)).pages)
    except Exception:
        return []
    texto = texto.upper()
    vistos, sal = set(), []

    def agregar(t):
        t = re.sub(r"[^A-Z0-9]", "", t)
        if len(t) >= 8 and t not in vistos:
            vistos.add(t)
            sal.append(t)

    for t in re.findall(r"[A-Z0-9]{8,}", texto):            # códigos corridos
        agregar(t)
    for t in re.findall(r"\d(?:[\d \-]{6,}\d)", texto):     # números impresos en grupos (1234 5678 9012)
        agregar(t)
    return sal[:maximo]


def cabecera_tokens(pdf_bytes):
    """Valor para la cabecera X-Guia-Tokens (vacío si no se pudo leer nada)."""
    return ",".join(tokens_guia(pdf_bytes))

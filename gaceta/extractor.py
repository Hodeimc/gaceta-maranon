"""Agente 3 — Lector: descarga el texto completo de los artículos elegidos."""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor

import requests
import trafilatura

from .modelos import Articulo
from .recolector import UA, imagen_valida

log = logging.getLogger(__name__)


def _extraer(a: Articulo, max_palabras: int, timeout: int, min_palabras: int = 80) -> None:
    if a.texto:  # ya viene con texto completo (p. ej. la API de The Guardian)
        a.completo = True
        return
    try:
        r = requests.get(a.url, headers={"User-Agent": UA}, timeout=timeout)
        r.raise_for_status()
        texto = trafilatura.extract(r.text, include_comments=False, include_tables=False) or ""
        if not a.imagen:  # el RSS no traía foto: la principal de la página (og:image)
            meta = trafilatura.extract_metadata(r.text)
            a.imagen = imagen_valida(meta.image if meta else "")
    except Exception as e:  # noqa: BLE001
        log.info("Sin texto completo para %s (%s); uso el resumen RSS", a.url, e)
        texto = ""
    palabras = texto.split()
    a.texto = " ".join(palabras[:max_palabras]) if palabras else a.resumen
    # Un texto muy corto suele ser la entradilla de un muro de pago o un aviso de cookies
    a.completo = len(palabras) >= min_palabras


def leer_articulos(articulos: list[Articulo], cfg: dict) -> None:
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(
            lambda a: _extraer(a, cfg["palabras_por_articulo"], cfg["timeout_segundos"],
                               cfg.get("palabras_minimas_texto", 80)),
            articulos,
        ))

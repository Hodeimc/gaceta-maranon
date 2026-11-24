"""Quita duplicados obvios (misma URL o titular casi idéntico) antes de gastar tokens."""
from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlsplit

from .modelos import Articulo

_STOP = set("""
a al and de del el en for in is la las los of on or the to un una y que con por para
""".split())


def _tokens(titulo: str) -> set[str]:
    t = unicodedata.normalize("NFKD", titulo.lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return {w for w in re.findall(r"[a-z0-9]+", t) if w not in _STOP and len(w) > 2}


def _url_canonica(url: str) -> str:
    p = urlsplit(url)
    return f"{p.netloc.removeprefix('www.')}{p.path.rstrip('/')}"


def deduplicar(articulos: list[Articulo], umbral: float = 0.8) -> list[Articulo]:
    vistos_url: set[str] = set()
    resultado: list[Articulo] = []
    firmas: list[set[str]] = []
    for a in articulos:
        u = _url_canonica(a.url)
        if u in vistos_url:
            continue
        tok = _tokens(a.titulo)
        if tok and any(
            len(tok & f) / len(tok | f) >= umbral for f in firmas
        ):
            continue
        vistos_url.add(u)
        firmas.append(tok)
        resultado.append(a)
    # reasigna ids consecutivos para que el LLM trabaje con números cortos
    for i, a in enumerate(resultado):
        a.id = i
    return resultado

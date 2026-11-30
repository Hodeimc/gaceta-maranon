"""Agente 1 — Recolector: descarga los feeds RSS y normaliza las entradas."""
from __future__ import annotations

import html
import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import feedparser
import requests

from .modelos import Articulo

log = logging.getLogger(__name__)
UA = "Mozilla/5.0 (compatible; GacetaMaranon/1.0; +https://github.com/)"
_TAGS = re.compile(r"<[^>]+>")


def limpiar(texto: str, max_chars: int = 400) -> str:
    texto = html.unescape(_TAGS.sub(" ", texto or ""))
    texto = re.sub(r"\s+", " ", texto).strip()
    return texto[:max_chars] + ("…" if len(texto) > max_chars else "")


def _fecha(entry) -> datetime | None:
    for clave in ("published_parsed", "updated_parsed"):
        t = entry.get(clave)
        if t:
            return datetime(*t[:6], tzinfo=timezone.utc)
    return None


# Pedimos explícitamente RSS/XML: es lo correcto y algunos servidores lo agradecen
CABECERAS = {"User-Agent": UA,
             "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"}

GUARDIAN_API = "https://content.guardianapis.com/search"
_CLAVE_EN_URL = re.compile(r"api-key=[^&\s]+")


def imagen_valida(url: str) -> str:
    """La URL si parece una foto utilizable; "" si no. Solo https (en el email, http se bloquea
    o avisa) y nada que huela a logotipo o imagen por defecto del medio."""
    url = (url or "").strip()
    if not url.startswith("https://"):
        return ""
    if re.search(r"logo|placeholder|default|favicon|avatar|sprite|\.svg(\?|$)", url, re.I):
        return ""
    return url


# Servidores de imágenes que llevan el tamaño en la URL: pedimos la misma foto más grande.
# Hay que reescribirlas porque el RSS (BBC) o la API (The Guardian) solo dan miniaturas
# (240 y 500 px) y en la gaceta se estiran a 616 px y se ven borrosas. Tamaños comprobados.
_AMPLIAR = [
    (re.compile(r"(ichef\.bbci\.co\.uk/(?:ace/)?(?:standard|ws|news))/\d+/"), r"\1/976/"),
    (re.compile(r"(media\.guim\.co\.uk/.+)/\d+\.jpg$"), r"\1/1000.jpg"),
]


def ampliar_imagen(url: str) -> str:
    """La versión grande de una miniatura si el servidor la ofrece; si no, la URL tal cual."""
    for patron, grande in _AMPLIAR:
        url = patron.sub(grande, url)
    return url


def _imagen_rss(e) -> str:
    """Foto que trae la entrada del RSS: media:content, media:thumbnail o un enclosure de imagen."""
    candidatos = [m.get("url", "") for m in e.get("media_content", [])
                  if m.get("medium", "image") == "image" or "image" in m.get("type", "")]
    candidatos += [m.get("url", "") for m in e.get("media_thumbnail", [])]
    candidatos += [l.get("href", "") for l in e.get("links", [])
                   if l.get("rel") == "enclosure" and l.get("type", "").startswith("image")]
    return ampliar_imagen(next((u for u in map(imagen_valida, candidatos) if u), ""))


def _pedir(fuente: dict, timeout: int) -> bytes:
    if fuente.get("tipo") == "guardian_api":
        # The Guardian bloquea su RSS a clientes automáticos, pero ofrece una API oficial
        # gratuita (uso no comercial) que además devuelve el texto completo.
        r = requests.get(GUARDIAN_API, headers={"User-Agent": UA}, timeout=timeout, params={
            "section": fuente.get("seccion", "world"), "page-size": 50,
            "order-by": "newest", "show-fields": "trailText,bodyText,thumbnail",
            "api-key": os.environ["GUARDIAN_API_KEY"],
        })
    else:
        r = requests.get(fuente["url"], headers=CABECERAS, timeout=timeout)
    r.raise_for_status()
    return r.content


def descargar_feed(fuente: dict, timeout: int, reintentos: int = 2,
                   espera: float = 1.0) -> tuple[dict, bytes | None, str | None]:
    """Descarga una fuente. Devuelve el error en vez de lanzarlo (una fuente caída no tumba
    la gaceta). Reintenta con espera creciente (*backoff*: 1 s, 2 s…) porque algunos servidores
    (p. ej. Euronews) rechazan peticiones de forma intermitente."""
    if fuente.get("tipo") == "guardian_api" and not os.environ.get("GUARDIAN_API_KEY"):
        return fuente, None, "falta GUARDIAN_API_KEY"
    error = ""
    for intento in range(reintentos + 1):
        try:
            return fuente, _pedir(fuente, timeout), None
        except Exception as e:  # noqa: BLE001
            # el mensaje de requests incluye la URL: nunca dejamos la clave en los logs
            error = _CLAVE_EN_URL.sub("api-key=***", str(e))
            if intento < reintentos:
                time.sleep(espera * 2 ** intento)
    return fuente, None, error


def _parsear_guardian(fuente: dict, contenido: bytes, desde: datetime, max_items: int,
                      max_palabras: int) -> list[dict]:
    items = []
    for r in json.loads(contenido)["response"]["results"][:max_items]:
        fecha = datetime.fromisoformat(r["webPublicationDate"].replace("Z", "+00:00"))
        if fecha < desde:
            continue
        campos = r.get("fields", {})
        items.append({
            "fuente": fuente["nombre"],
            "region": fuente.get("region", ""),
            "titulo": limpiar(r["webTitle"], 300),
            "resumen": limpiar(campos.get("trailText", "")),
            "url": r["webUrl"],
            "fecha": fecha,
            # texto completo ya incluido: el extractor no tendrá que descargar la página
            "texto": " ".join(campos.get("bodyText", "").split()[:max_palabras]),
            "imagen": ampliar_imagen(imagen_valida(campos.get("thumbnail", ""))),
        })
    return items


def parsear(fuente: dict, contenido: bytes, desde: datetime, max_items: int,
            max_palabras: int = 600) -> list[dict]:
    if fuente.get("tipo") == "guardian_api":
        return _parsear_guardian(fuente, contenido, desde, max_items, max_palabras)
    feed = feedparser.parse(contenido)
    items = []
    for e in feed.entries[:max_items]:
        fecha = _fecha(e)
        if fecha and fecha < desde:
            continue
        titulo = limpiar(e.get("title", ""), 300)
        url = e.get("link", "")
        if not titulo or not url:
            continue
        items.append({
            "fuente": fuente["nombre"],
            "region": fuente.get("region", ""),
            "titulo": titulo,
            "resumen": limpiar(e.get("summary", "") or e.get("description", "")),
            "url": url,
            "fecha": fecha,
            "imagen": _imagen_rss(e),
        })
    return items


def desde_para(fuente: dict, cfg: dict, ahora: datetime | None = None) -> datetime:
    """Fecha de corte de una fuente: su propia `ventana_horas` si la tiene, si no la global.
    Las revistas que publican pocas veces por semana (Quanta, Science…) casi nunca tienen
    algo en las últimas 26 h; con una ventana más larga entran sin inflar las demás."""
    ahora = ahora or datetime.now(timezone.utc)
    return ahora - timedelta(hours=fuente.get("ventana_horas", cfg["ventana_horas"]))


def recolectar(cfg: dict) -> tuple[list[Articulo], dict[str, str]]:
    """Devuelve (artículos, errores_por_fuente)."""
    ahora = datetime.now(timezone.utc)
    errores: dict[str, str] = {}
    brutos: list[dict] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for fuente, contenido, error in pool.map(
            lambda f: descargar_feed(f, cfg["timeout_segundos"], cfg.get("reintentos_feed", 2)),
            cfg["fuentes"]
        ):
            if error:
                errores[fuente["nombre"]] = error
                log.warning("Fuente %s falló: %s", fuente["nombre"], error)
                continue
            n = parsear(fuente, contenido, desde_para(fuente, cfg, ahora), cfg["max_items_por_fuente"],
                        cfg.get("palabras_por_articulo", 600))
            log.info("%-16s %3d noticias", fuente["nombre"], len(n))
            brutos.extend(n)

    articulos = [Articulo(id=i, **b) for i, b in enumerate(brutos)]
    return articulos, errores

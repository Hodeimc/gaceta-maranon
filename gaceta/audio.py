"""Gaceta en audio: convierte la edición en un MP3 para escucharla (sin LLM).

Dos pasos:
1. `texto_para_audio()` adapta el Markdown al oído: fuera las líneas de *Fuentes*, los enlaces,
   las URLs y las marcas de formato; cada sección y cada noticia, en su propio párrafo para
   que la voz haga pausa.
2. `sintetizar()` lo lee con `edge-tts` (voces neurales de Microsoft Edge, gratis y sin clave).
   No es una API oficial: puede fallar o cambiar sin aviso. Por eso `generar_audio()` nunca
   lanza: si falla, devuelve None y la gaceta sigue en texto, como con una fuente caída.

El MP3 no se guarda en archivo/ (~5 MB al día engordarían el repo): va a `audio/`, que está
en .gitignore, y de ahí se adjunta al correo.
"""
from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

log = logging.getLogger(__name__)

_ENLACE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL = re.compile(r"https?://\S+")


def _limpiar(linea: str) -> str:
    linea = _ENLACE.sub(r"\1", linea)       # [texto](url) → texto
    linea = _URL.sub("", linea)
    linea = re.sub(r"[*_`#>]", "", linea)   # negritas, cursivas, encabezados, citas
    return re.sub(r"\s+", " ", linea).strip()


def _con_punto(frase: str) -> str:
    """Un encabezado sin punto final se leería pegado a lo siguiente: el punto marca la pausa."""
    return frase if not frase or frase[-1] in ".!?…:;»\"" else frase + "."


def texto_para_audio(md: str) -> str:
    """El Markdown de la edición, listo para leerlo en voz alta."""
    principal = md.partition("\n---\n")[0]  # el pie (fuentes no disponibles) no se lee
    bloques: list[str] = []
    for linea in principal.splitlines():
        crudo = linea.strip()
        if not crudo or crudo.startswith("*Fuentes"):
            continue
        if crudo.startswith("# "):  # «# Gaceta Marañón — jueves 26…» → dos frases
            nombre, _, fecha = crudo[2:].partition(" — ")
            bloques.append(_con_punto(_limpiar(nombre)) + " " + _con_punto(_limpiar(fecha)))
            continue
        texto = _con_punto(_limpiar(crudo))
        if texto:
            bloques.append(texto)
    # Una línea en blanco entre bloques: la voz hace una pausa más larga entre párrafos
    return "\n\n".join(bloques)


def sintetizar(texto: str, ruta: Path, voz: str, velocidad: str) -> None:
    import edge_tts  # import local: solo hace falta si el audio está activado

    ruta.parent.mkdir(parents=True, exist_ok=True)
    asyncio.run(edge_tts.Communicate(texto, voz, rate=velocidad).save(str(ruta)))


def generar_audio(md: str, carpeta: Path, fecha_iso: str, cfg: dict) -> Path | None:
    """Crea `carpeta/AAAA-MM-DD.mp3`. Devuelve la ruta, o None si algo falla (nunca lanza)."""
    voz = cfg.get("voz", "es-ES-ElviraNeural")
    velocidad = cfg.get("velocidad", "+10%")
    ruta = carpeta / f"{fecha_iso}.mp3"
    try:
        texto = texto_para_audio(md)
        sintetizar(texto, ruta, voz, velocidad)
        if not ruta.exists() or ruta.stat().st_size == 0:
            raise RuntimeError("edge-tts no generó el archivo")
    except Exception as e:  # noqa: BLE001 — servicio no oficial: cualquier fallo se registra
        log.warning("No se pudo generar el audio (%s); la gaceta sigue solo en texto", e)
        return None
    mb = ruta.stat().st_size / 1_000_000
    # ~165 palabras por minuto con la voz a +10 % (aprox.: solo para el log)
    minutos = round(len(texto.split()) / 165)
    log.info("Audio generado en %s (%.1f MB, ~%d min, voz %s %s)", ruta, mb, minutos, voz, velocidad)
    return ruta

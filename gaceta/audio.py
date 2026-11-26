"""Gaceta en audio: convierte la edición en un MP3 para escucharla (sin LLM).

Dos pasos:
1. `texto_para_audio()` adapta el Markdown al oído: fuera las líneas de *Fuentes*, los enlaces,
   las URLs y las marcas de formato; cada sección y cada noticia, en su propio párrafo para
   que la voz haga pausa.
2. `sintetizar()` lo lee con `edge-tts` (voces neurales de Microsoft Edge, gratis y sin clave),
   turnando las voces de `voces:` noticia a noticia, como en un informativo de radio con dos
   presentadores. Cada noticia se sintetiza aparte y los trozos se pegan en un solo MP3: todas
   las voces dan el mismo formato (24 kHz, mono), así que basta con escribirlos seguidos.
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


def segmentos(md: str) -> list[str]:
    """La edición en trozos para leer en voz alta: el primero es la cabecera y el resumen; luego,
    uno por noticia (breves y buenas noticias incluidas). El nombre de una sección va al
    principio de su primera noticia, para que lo diga la misma voz que la lee."""
    principal = md.partition("\n---\n")[0]  # el pie (fuentes no disponibles) no se lee
    trozos: list[str] = []
    actual: list[str] = []
    seccion = ""
    for linea in principal.splitlines():
        crudo = linea.strip()
        if not crudo or crudo.startswith("*Fuentes"):
            continue
        if crudo.startswith("# "):  # «# Gaceta Marañón — jueves 26…» → dos frases
            nombre, _, fecha = crudo[2:].partition(" — ")
            actual.append(_con_punto(_limpiar(nombre)) + " " + _con_punto(_limpiar(fecha)))
            continue
        if crudo.startswith("## "):
            seccion = _con_punto(_limpiar(crudo))
            continue
        if crudo.startswith("**"):  # titular en negrita = empieza una noticia
            if actual:
                trozos.append("\n\n".join(actual))
            actual = [seccion] if seccion else []
            seccion = ""
        texto = _con_punto(_limpiar(crudo))
        if texto:
            actual.append(texto)
    if seccion:
        actual.append(seccion)
    if actual:
        trozos.append("\n\n".join(actual))
    # Una línea en blanco entre bloques: la voz hace una pausa más larga entre párrafos
    return trozos


def texto_para_audio(md: str) -> str:
    """La edición entera, lista para leerla en voz alta (sin separar por voces)."""
    return "\n\n".join(segmentos(md))


def sintetizar(trozos: list[str], ruta: Path, voces: list[str], velocidad: str) -> None:
    """Lee cada trozo con la voz que le toca (se turnan 1 a 1) y lo escribe todo en `ruta`."""
    import edge_tts  # import local: solo hace falta si el audio está activado

    async def leer() -> None:
        with ruta.open("wb") as f:
            for i, trozo in enumerate(trozos):
                voz = voces[i % len(voces)]
                async for parte in edge_tts.Communicate(trozo, voz, rate=velocidad).stream():
                    if parte["type"] == "audio":
                        f.write(parte["data"])

    ruta.parent.mkdir(parents=True, exist_ok=True)
    asyncio.run(leer())


def generar_audio(md: str, carpeta: Path, fecha_iso: str, cfg: dict) -> Path | None:
    """Crea `carpeta/AAAA-MM-DD.mp3`. Devuelve la ruta, o None si algo falla (nunca lanza)."""
    voces = cfg.get("voces") or ["es-ES-ElviraNeural", "es-ES-AlvaroNeural"]
    velocidad = cfg.get("velocidad", "+10%")
    ruta = carpeta / f"{fecha_iso}.mp3"
    try:
        trozos = segmentos(md)
        texto = "\n\n".join(trozos)
        sintetizar(trozos, ruta, voces, velocidad)
        if not ruta.exists() or ruta.stat().st_size == 0:
            raise RuntimeError("edge-tts no generó el archivo")
    except Exception as e:  # noqa: BLE001 — servicio no oficial: cualquier fallo se registra
        log.warning("No se pudo generar el audio (%s); la gaceta sigue solo en texto", e)
        return None
    mb = ruta.stat().st_size / 1_000_000
    # ~165 palabras por minuto con la voz a +10 % (aprox.: solo para el log)
    minutos = round(len(texto.split()) / 165)
    log.info("Audio generado en %s (%.1f MB, ~%d min, %d trozos, voces %s, %s)", ruta, mb,
             minutos, len(trozos), " / ".join(voces), velocidad)
    return ruta

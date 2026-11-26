"""Gaceta en audio: convierte la edición en un MP3 para escucharla (sin LLM).

Dos pasos:
1. `segmentos()` adapta el Markdown al oído: fuera las líneas de *Fuentes*, los enlaces,
   las URLs y las marcas de formato; cada sección y cada noticia, en su propio párrafo para
   que la voz haga pausa.
2. `sintetizar()` lo lee con `edge-tts` (voces neurales de Microsoft Edge, gratis y sin clave),
   turnando las voces de `voces:` noticia a noticia, como en un informativo de radio con dos
   presentadores. Cada noticia se sintetiza aparte y los trozos se pegan en un solo MP3: todas
   las voces dan el mismo formato (24 kHz, mono), así que basta con escribirlos seguidos.
   No es una API oficial: puede fallar o cambiar sin aviso.

Dos motores, con reserva (el mismo patrón que el plan B del editor jefe):
- `google` (principal): voces Chirp 3 HD de Google Cloud, mucho más naturales. Necesita
  GOOGLE_TTS_API_KEY; ~450.000 caracteres al mes entran en el millón gratuito.
- `edge` (reserva): si no hay clave o Google falla, se rehace entero con edge-tts. Nunca se
  mezclan motores en un mismo MP3.
`generar_audio()` nunca lanza: si fallan los dos, devuelve None y la gaceta va solo en texto.

El MP3 no se guarda en archivo/ (~5 MB al día engordarían el repo): va a `audio/`, que está
en .gitignore, y de ahí se adjunta al correo.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import time
from pathlib import Path

import requests

log = logging.getLogger(__name__)

GOOGLE_TTS = "https://texttospeech.googleapis.com/v1/text:synthesize"
_MAX_BYTES_GOOGLE = 4500  # Google admite 5.000 bytes de texto por petición: dejamos margen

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


def _partir(texto: str, max_bytes: int = _MAX_BYTES_GOOGLE) -> list[str]:
    """Divide un trozo largo en piezas de ≤ max_bytes (UTF-8), cortando entre frases."""
    if len(texto.encode("utf-8")) <= max_bytes:
        return [texto]
    piezas, actual = [], ""
    for frase in re.split(r"(?<=[.!?…])\s+", texto):
        candidata = f"{actual} {frase}".strip()
        if actual and len(candidata.encode("utf-8")) > max_bytes:
            piezas.append(actual)
            candidata = frase
        actual = candidata
    if actual:
        piezas.append(actual)
    return piezas


_PASAJEROS = {429, 500, 502, 503, 504}  # saturación o caída momentánea: vale la pena reintentar


def _pedir_google(cuerpo: dict, cabeceras: dict, timeout: int, reintentos: int,
                  espera: float) -> bytes:
    """Una petición a Google TTS con reintentos y backoff (espera, 2×espera…), solo para los
    errores pasajeros (429/5xx, timeouts). Un 400/403 (voz o clave mal) falla a la primera:
    repetirlo no lo arregla. Así un 503 suelto no tira las ~40 peticiones ya hechas."""
    for intento in range(reintentos + 1):
        try:
            r = requests.post(GOOGLE_TTS, json=cuerpo, headers=cabeceras, timeout=timeout)
        except (requests.Timeout, requests.ConnectionError) as e:
            error = f"sin respuesta de Google TTS ({type(e).__name__})"
        else:
            if r.status_code == 200:
                return base64.b64decode(r.json()["audioContent"])
            error = f"Google TTS respondió {r.status_code}: {r.text[:200]}"
            if r.status_code not in _PASAJEROS:
                raise RuntimeError(error)
        if intento < reintentos:
            pausa = espera * 2 ** intento
            log.info("%s; reintento %d/%d en %.0f s", error.split(":")[0], intento + 1,
                     reintentos, pausa)
            time.sleep(pausa)
    raise RuntimeError(error)


def sintetizar_google(trozos: list[str], ruta: Path, voces: list[str], velocidad: float,
                      clave: str, timeout: int = 60, reintentos: int = 3,
                      espera: float = 5.0) -> None:
    """Como `sintetizar`, pero con la API de Google Cloud (voces Chirp 3 HD). La clave va en
    una cabecera, nunca en la URL: así no aparece en ningún mensaje de error ni en los logs."""
    cabeceras = {"X-Goog-Api-Key": clave, "Content-Type": "application/json"}
    ruta.parent.mkdir(parents=True, exist_ok=True)
    with ruta.open("wb") as f:
        for i, trozo in enumerate(trozos):
            voz = voces[i % len(voces)]
            for pieza in _partir(trozo):
                cuerpo = {"input": {"text": pieza},
                          "voice": {"languageCode": voz[:5], "name": voz},
                          "audioConfig": {"audioEncoding": "MP3"}}
                if velocidad != 1.0:
                    cuerpo["audioConfig"]["speakingRate"] = velocidad
                f.write(_pedir_google(cuerpo, cabeceras, timeout, reintentos, espera))


def generar_audio(md: str, carpeta: Path, fecha_iso: str, cfg: dict) -> Path | None:
    """Crea `carpeta/AAAA-MM-DD.mp3`. Devuelve la ruta, o None si algo falla (nunca lanza)."""
    ruta = carpeta / f"{fecha_iso}.mp3"
    trozos = segmentos(md)
    texto = "\n\n".join(trozos)
    intentos = []  # (motor, voces, función que sintetiza)
    clave = os.environ.get("GOOGLE_TTS_API_KEY", "")
    if cfg.get("motor", "google") == "google":
        if clave:
            voces_g = cfg.get("voces_google") or ["es-ES-Chirp3-HD-Aoede", "es-ES-Chirp3-HD-Charon"]
            vel_g = float(cfg.get("velocidad_google", 1.0))
            reint_g = int(cfg.get("reintentos_google", 3))
            espera_g = float(cfg.get("espera_google_segundos", 5))
            intentos.append(("Google", voces_g, lambda: sintetizar_google(
                trozos, ruta, voces_g, vel_g, clave, reintentos=reint_g, espera=espera_g)))
        else:
            log.info("Sin GOOGLE_TTS_API_KEY: el audio se hace con edge-tts")
    voces_e = cfg.get("voces") or ["es-ES-ElviraNeural", "es-ES-AlvaroNeural"]
    vel_e = cfg.get("velocidad", "+0%")
    intentos.append(("edge-tts", voces_e, lambda: sintetizar(trozos, ruta, voces_e, vel_e)))

    for motor, voces, sintetizar_con in intentos:
        try:
            sintetizar_con()
            if not ruta.exists() or ruta.stat().st_size == 0:
                raise RuntimeError("no se generó el archivo")
        except Exception as e:  # noqa: BLE001 — servicio externo: cualquier fallo se registra
            log.warning("Audio con %s falló (%s)", motor, e)
            continue
        mb = ruta.stat().st_size / 1_000_000
        minutos = round(len(texto.split()) / 160)  # aproximado, solo para el log
        log.info("Audio generado con %s en %s (%.1f MB, ~%d min, %d trozos, %d caracteres, "
                 "voces %s)", motor, ruta, mb, minutos, len(trozos), len(texto), " / ".join(voces))
        return ruta
    log.warning("No se pudo generar el audio; la gaceta sigue solo en texto")
    return None

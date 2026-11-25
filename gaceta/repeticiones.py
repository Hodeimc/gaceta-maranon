"""Guarda anti-repetición del resumen «En tres frases» y de los titulares.

Regla de Hodei: está ESTRICTAMENTE prohibido repetir en el resumen o en un titular lo que ya
se publicó en los últimos días, salvo que se cuente algo totalmente distinto. El archivista ya
filtra los TEMAS; esto vigila las FRASES que más se ven.

Tres niveles, y el código tiene siempre la última palabra:
1. Detectar (sin LLM): cada titular y cada frase del resumen se compara con lo publicado.
2. Reparar (LLM): se piden sustituciones para lo repetido, que el código valida.
3. Quitar (sin LLM): si una frase del resumen sigue repetida, se elimina. Un titular no se
   puede quitar sin romper la noticia: se deja y se avisa en el log.
"""
from __future__ import annotations

import logging
import re

from .dedup import _tokens

log = logging.getLogger(__name__)

# Coeficiente de solapamiento: |A∩B| / min(|A|,|B|). A diferencia de Jaccard, detecta también
# cuando una frase nueva contiene casi entera una antigua (o al revés) con palabras añadidas.
UMBRAL = 0.6
MIN_PALABRAS = 4  # frases muy cortas dan falsos positivos

_LINEA_RESUMEN = re.compile(r"^(>\s*\*\*En tres frases:?\*\*:?\s*)(.+)$", re.M)
_TITULAR = re.compile(r"^\*\*(.+?)\*\*", re.M)
# Fin de frase: punto precedido de minúscula, cifra, % o comillas (así «EE. UU.» no corta)
_FIN_FRASE = re.compile(r"(?<=[a-záéíóúüñ0-9%»)][.!?])\s+(?=[A-ZÁÉÍÓÚÑ¿¡«])")
_NUMERO = re.compile(r"\d+(?:[.,]\d+)*")


def frases(texto: str) -> list[str]:
    return [f.strip() for f in _FIN_FRASE.split(texto) if f.strip()]


def _parecido(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    if len(ta) < MIN_PALABRAS or len(tb) < MIN_PALABRAS:
        return 0.0
    return len(ta & tb) / min(len(ta), len(tb))


def _publicadas(previos: list[tuple[str, str, list[str]]]) -> list[tuple[str, str]]:
    """(fecha, frase) de todo lo ya publicado: frases de los resúmenes y titulares."""
    salida = []
    for fecha, resumen, titulares in previos:
        salida += [(fecha, f) for f in frases(resumen)]
        salida += [(fecha, t) for t in titulares]
    return salida


def detectar(texto: str, previos: list[tuple[str, str, list[str]]]) -> list[dict]:
    """Lista de repeticiones: {tipo: resumen|titular, fragmento, previo, fecha}."""
    publicadas = _publicadas(previos)
    encontradas = []
    m = _LINEA_RESUMEN.search(texto)
    candidatos = [("resumen", f) for f in frases(m.group(2))] if m else []
    candidatos += [("titular", t) for t in _TITULAR.findall(texto)]
    for tipo, fragmento in candidatos:
        for fecha, previo in publicadas:
            if _parecido(fragmento, previo) >= UMBRAL:
                encontradas.append({"tipo": tipo, "fragmento": fragmento, "previo": previo,
                                    "fecha": fecha})
                break
    return encontradas


PROMPT_REPARADOR = """Eres el editor de cierre de un periódico. Está ESTRICTAMENTE prohibido \
repetir en el resumen «En tres frases» o en un titular lo que ya se publicó en días anteriores. \
Recibes la edición de hoy y una lista de frases repetidas, cada una con la frase ya publicada.
Para cada una propón una sustitución:
- `original`: la frase repetida, copiada EXACTA del texto (sin los ** del titular).
- `reemplazo`:
  · en el resumen: una frase sobre OTRA noticia importante de la edición de hoy que no se \
haya publicado antes, o sobre la novedad real de hoy del mismo tema si es algo totalmente \
distinto. Si no hay nada nuevo que decir, deja `reemplazo` vacío (la frase se quitará).
  · en un titular: un titular centrado en lo que la noticia de hoy cuenta de nuevo, con \
palabras distintas del titular anterior.
Usa solo información que ya esté en el texto de hoy: no añadas datos, cifras ni nombres.
Devuelve el resultado SOLO en el formato estructurado `registrar_correcciones`."""


def _valida(texto: str, original: str, reemplazo: str, tipo: str,
            previos: list[tuple[str, str, list[str]]]) -> str | None:
    """Comprobaciones deterministas (None = se puede aplicar)."""
    if texto.count(original) != 1:
        return f"el fragmento aparece {texto.count(original)} veces"
    if tipo == "titular" and not reemplazo:
        return "un titular no puede quedar vacío"
    if "](" in reemplazo or "http" in reemplazo or "\n" in reemplazo:
        return "el reemplazo añade enlaces o saltos de línea"
    nuevos = set(_NUMERO.findall(reemplazo)) - set(_NUMERO.findall(texto))
    if nuevos:
        return f"el reemplazo trae cifras que no están en la edición ({sorted(nuevos)})"
    if reemplazo and any(_parecido(reemplazo, p) >= UMBRAL for _, p in _publicadas(previos)):
        return "el reemplazo sigue repitiendo algo ya publicado"
    return None


def _quitar_del_resumen(texto: str, frase: str) -> str:
    m = _LINEA_RESUMEN.search(texto)
    restantes = [f for f in frases(m.group(2)) if f != frase]
    return texto[:m.start(2)] + " ".join(restantes) + texto[m.end(2):]


def evitar_repeticiones(backend, texto: str, previos: list[tuple[str, str, list[str]]],
                        cfg: dict) -> tuple[str, list[dict]]:
    """Devuelve (texto sin repeticiones en resumen y titulares, registro de lo hecho)."""
    repetidas = detectar(texto, previos)
    if not repetidas:
        log.info("Anti-repetición: resumen y titulares limpios")
        return texto, []
    for r in repetidas:
        log.warning("  Repetido en %s: «%s» ≈ %s «%s»", r["tipo"], r["fragmento"][:90],
                    r["fecha"], r["previo"][:90])
    tipo_de = {r["fragmento"]: r["tipo"] for r in repetidas}
    registro = []
    lista = "\n".join(f"- [{r['tipo']}] «{r['fragmento']}» — ya publicado el {r['fecha']}: "
                      f"«{r['previo']}»" for r in repetidas)
    try:
        from .agentes import SCHEMA_CORRECCIONES
        datos = backend.estructurado(
            PROMPT_REPARADOR, f"<texto>\n{texto}\n</texto>\n\n<repetidas>\n{lista}\n</repetidas>",
            cfg.get("modelo_sesgo", cfg["modelo_seleccion"]), SCHEMA_CORRECCIONES,
            "registrar_correcciones")
    except Exception as e:  # noqa: BLE001
        log.warning("Reparador no disponible (%s); se aplica solo el nivel 3", e)
        datos = None
    for c in (datos or {}).get("correcciones", []):
        original, reemplazo = str(c.get("original", "")).strip("* "), str(c.get("reemplazo", "")).strip("* ")
        tipo = tipo_de.get(original)
        if tipo is None:
            continue  # solo se toca lo que el detector marcó
        motivo = _valida(texto, original, reemplazo, tipo, previos)
        if motivo:
            log.info("  reparación descartada: %s («%s»)", motivo, original[:80])
            continue
        if tipo == "resumen" and not reemplazo:
            texto = _quitar_del_resumen(texto, original)
        else:
            texto = texto.replace(original, reemplazo)
        log.info("  reparado: «%s» → «%s»", original[:80], reemplazo[:80] or "(quitada)")
        registro.append({"tipo": tipo, "original": original, "reemplazo": reemplazo})

    # Nivel 3: lo que siga repetido en el resumen se quita; en titulares, solo se avisa
    for r in detectar(texto, previos):
        if r["tipo"] == "resumen":
            texto = _quitar_del_resumen(texto, r["fragmento"])
            log.info("  quitada del resumen (seguía repetida): «%s»", r["fragmento"][:80])
            registro.append({"tipo": "resumen", "original": r["fragmento"], "reemplazo": ""})
        else:
            log.warning("  titular aún repetido (no se puede quitar): «%s»", r["fragmento"][:80])
    return texto, registro

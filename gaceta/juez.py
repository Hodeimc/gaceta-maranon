"""Juez de la edición: métricas deterministas + una valoración del LLM.

No es un agente ni un guardarraíl, es un EVALUADOR: no cambia la edición, la mide. Sirve para
ver con datos, día a día, si un cambio en los prompts o en las fuentes mejora o empeora la
gaceta (en vez de juzgarlo a ojo). Si el LLM falla, se guardan igualmente las métricas.
"""
from __future__ import annotations

import logging

from .agentes import REGLA_ETIQUETAS, _texto_topes_zona, contar_palabras, siglas_sin_explicar
from .modelos import Tema

log = logging.getLogger(__name__)

CRITERIOS = ["claridad", "contexto", "neutralidad", "variedad"]

PROMPT_JUEZ = """Eres un editor exigente que evalúa la edición diaria de un resumen de noticias \
para un lector general español. Puntúa de 1 (muy mal) a 5 (excelente):
- claridad: frases claras, sin jerga, cada noticia se entiende a la primera.
- contexto: explica lo que un lector medio puede no saber (lugares, grupos, antecedentes) sin \
alargarse; ninguna noticia da por sabido lo esencial.
- neutralidad: tono factual, valoraciones atribuidas, sin adjetivos cargados ni encuadres.
- variedad: equilibrio de regiones del mundo y de temas (no todo una guerra o un país), \
juzgado SEGÚN la <linea_editorial> que recibes: lo que ella prevé no es un defecto.
Sé severo: un 5 es excepcional. En `mejoras`, como mucho 3 problemas concretos y accionables, \
citando el fragmento cuando puedas. Lista vacía si no hay nada relevante.
Devuelve el resultado SOLO en el formato estructurado `registrar_evaluacion`.

""" + REGLA_ETIQUETAS

SCHEMA_EVALUACION = {
    "type": "object",
    "properties": {
        "puntuaciones": {
            "type": "object",
            "properties": {c: {"type": "integer", "minimum": 1, "maximum": 5} for c in CRITERIOS},
            "required": CRITERIOS,
            "additionalProperties": False,
        },
        "mejoras": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["puntuaciones", "mejoras"],
    "additionalProperties": False,
}


PROMPT_LINEA = """<linea_editorial>
Decisiones del director, tomadas a propósito. NO las penalices en «variedad»:
- {n} noticias principales. España va primero y lleva al menos {min_espana} (hasta {max_seccion} \
por sección): es un periódico para lectores españoles.
{breves}- Zonas del mundo: {zonas}.
- Como mucho {conflictos} noticias de conflictos.{grave}
SÍ penaliza en «variedad»: que se pasen esos límites, que las internacionales se concentren en \
una sola zona o un solo asunto, varias noticias sobre el mismo acontecimiento, o que todo sea \
política y conflictos sin ciencia, economía, sociedad o cultura.
</linea_editorial>"""


def linea_editorial(cfg: dict) -> str:
    """La línea editorial en palabras, sacada de config.yaml (no hardcodeada): así el juez no
    castiga lo que Hodei decidió (p. ej. «España primero») y, si cambia el YAML, cambia el juez.
    Sin esto, la «variedad» bajaba a 3 cada día por tener 3–4 noticias españolas."""
    breves = cfg.get("breves") or {}
    texto_breves = (f"- {breves.get('num', 0)} breves de «{breves.get('seccion')}» (noticias "
                    "locales cortas, aparte de las principales).\n" if breves.get("activar") else "")
    grave = cfg.get("secciones_solo_si_grave") or []
    return PROMPT_LINEA.format(
        n=cfg.get("num_temas", 8),
        min_espana=(cfg.get("minimo_por_seccion") or {}).get("España", 0),
        max_seccion=cfg.get("max_temas_por_seccion", 4),
        breves=texto_breves, zonas=_texto_topes_zona(cfg),
        conflictos=cfg.get("max_temas_conflicto", 3),
        grave=(f" {', '.join(grave)}: solo si ha pasado algo grave." if grave else ""))


def metricas(temas: list[Tema], final: str, *, titulares: int, errores: dict,
             descartados: list[str], auditoria: dict,
             siglas_conocidas: list[str] | tuple = ()) -> dict:
    """Datos objetivos de la edición: no gastan tokens y no se equivocan."""
    articulos = [a for t in temas for a in t.articulos]
    correcciones = auditoria.get("correcciones", [])
    return {
        "palabras": contar_palabras(final),
        "noticias": sum(1 for t in temas if not t.breve and not t.buena),
        "breves": sum(1 for t in temas if t.breve),
        "buenas_noticias": sum(1 for t in temas if t.buena),
        "temas_conflicto": sum(1 for t in temas if t.conflicto),
        "titulares_recogidos": titulares,
        "fuentes_usadas": len({a.fuente for a in articulos}),
        "regiones_usadas": len({a.region for a in articulos}),
        "texto_completo_pct": round(100 * sum(a.completo for a in articulos) / len(articulos))
        if articulos else 0,
        "repetidos_descartados": descartados,
        "seguimientos": sum(1 for t in temas if t.seguimiento),
        "alertas_sesgo": sum(len(t.alertas) for t in temas),
        "problemas_neutralidad": len(auditoria.get("problemas", [])),
        "correcciones_aplicadas": sum(1 for c in correcciones if c.get("aplicada")),
        "fuentes_caidas": sorted(errores),
        # lo que el verificador no llegó a explicar (debería tender a cero)
        "siglas_sin_explicar": siglas_sin_explicar(final, siglas_conocidas),
    }


def evaluar(backend, final: str, cfg: dict) -> dict | None:
    """Valoración del LLM (validada). None si falla: la edición ya está hecha."""
    try:
        datos = backend.estructurado(PROMPT_JUEZ + "\n\n" + linea_editorial(cfg), final,
                                     cfg.get("modelo_juez", cfg["modelo_sesgo"]),
                                     SCHEMA_EVALUACION, "registrar_evaluacion")
    except Exception as e:  # noqa: BLE001
        log.warning("Juez no disponible (%s); se guardan solo las métricas", e)
        return None
    puntos = (datos or {}).get("puntuaciones", {})
    # validar la salida del LLM: los cuatro criterios, enteros entre 1 y 5
    if not all(isinstance(puntos.get(c), int) and 1 <= puntos[c] <= 5 for c in CRITERIOS):
        log.warning("Juez: puntuaciones inválidas (%s); se descartan", puntos)
        return None
    mejoras = [str(m) for m in datos.get("mejoras", [])][:3]
    log.info("Juez: %s", " · ".join(f"{c} {puntos[c]}/5" for c in CRITERIOS))
    for m in mejoras:
        log.info("  mejora: %s", m)
    return {"puntuaciones": {c: puntos[c] for c in CRITERIOS}, "mejoras": mejoras}

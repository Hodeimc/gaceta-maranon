"""Agentes LLM: editor jefe, analista de sesgo, redactor, verificador y guardarraíl.

Todos hablan con el modelo a través de un `backend` (ver gaceta/llm.py), nunca directamente.
"""
from __future__ import annotations

import logging
from datetime import datetime

from .modelos import AlertaSesgo, Articulo, Tema

log = logging.getLogger(__name__)

TIPOS_SESGO = ["lenguaje_cargado", "encuadre", "omision", "atribucion_asimetrica",
               "opinion_como_hecho"]

# ───────────────────────── Agente 2: editor jefe ─────────────────────────

PROMPT_EDITOR = """Eres el editor jefe de «{nombre}», un resumen diario de noticias del mundo \
para un lector español informado. Hoy es {fecha}.

Recibes una lista de titulares de las últimas horas, de medios de varios países. \
Tu trabajo:
1. Agrupa los titulares que tratan el MISMO acontecimiento.
2. Elige los {n} temas más relevantes según: impacto real en mucha gente, novedad \
(hechos nuevos, no seguimientos sin cambios), relevancia para Europa/España \
(incluido el País Vasco) y \
diversidad geográfica y temática. Descarta deportes, famosos, sucesos aislados, \
opinión y contenido promocional salvo que sean de enorme trascendencia.
3. Prefiere temas cubiertos por varias fuentes distintas.
4. Asigna cada tema a una de estas secciones: {secciones}.

Devuelve el resultado SOLO en el formato estructurado `registrar_seleccion`."""

# El mismo schema sirve para los dos backends: como `input_schema` de una herramienta (API)
# o como `--json-schema` (suscripción). `additionalProperties: false` lo exige el modo strict.
SCHEMA_SELECCION = {
    "type": "object",
    "properties": {
        "temas": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "titulo": {"type": "string", "description": "Titular neutro en español"},
                    "seccion": {"type": "string"},
                    "importancia": {"type": "integer", "minimum": 1, "maximum": 5},
                    "ids": {
                        "type": "array", "items": {"type": "integer"},
                        "description": "ids de TODOS los titulares sobre este tema",
                    },
                },
                "required": ["titulo", "seccion", "importancia", "ids"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["temas"],
    "additionalProperties": False,
}


def _lista_titulares(articulos: list[Articulo]) -> str:
    return "\n".join(
        f"[{a.id}] ({a.fuente}) {a.titulo} — {a.resumen[:200]}" for a in articulos
    )


def seleccionar_temas(backend, articulos: list[Articulo], cfg: dict, hoy: datetime) -> list[Tema]:
    sistema = PROMPT_EDITOR.format(
        nombre=cfg["nombre"], fecha=hoy.strftime("%d/%m/%Y"), n=cfg["num_temas"],
        secciones=", ".join(cfg["secciones"]),
    )
    datos = backend.estructurado(sistema, _lista_titulares(articulos), cfg["modelo_seleccion"],
                                 SCHEMA_SELECCION, "registrar_seleccion")
    if not datos:
        raise RuntimeError("El editor jefe no devolvió una selección de temas")
    por_id = {a.id: a for a in articulos}
    temas = []
    for t in datos.get("temas", []):
        ids = [i for i in t["ids"] if i in por_id]  # validar: fuera ids inventados
        if not ids:
            continue
        temas.append(Tema(t["titulo"], t["seccion"], t["importancia"], ids))
    temas.sort(key=lambda t: -t.importancia)
    log.info("Editor jefe: %d temas seleccionados", len(temas))
    return temas[: cfg["num_temas"]]


def elegir_articulos(temas: list[Tema], articulos: list[Articulo], por_tema: int) -> None:
    """Para cada tema, quédate con artículos de fuentes DISTINTAS (más perspectivas)."""
    por_id = {a.id: a for a in articulos}
    for t in temas:
        vistos, elegidos = set(), []
        for i in t.ids:
            a = por_id[i]
            if a.fuente not in vistos:
                vistos.add(a.fuente)
                elegidos.append(a)
            if len(elegidos) == por_tema:
                break
        t.articulos = elegidos


def construir_dossier(temas: list[Tema]) -> str:
    """Textos de las fuentes agrupados por tema. Se construye UNA vez y lo comparten
    el analista de sesgo, el redactor y el verificador."""
    partes = []
    for n, t in enumerate(temas, 1):
        partes.append(f"=== TEMA {n}: {t.titulo} | sección: {t.seccion} | importancia {t.importancia}")
        for a in t.articulos:
            partes.append(f"--- {a.fuente} ({a.region}) — {a.url}\n{a.texto or a.resumen}")
    return "\n\n".join(partes)


# ───────────────────────── Agente 3b: analista de sesgo ─────────────────────────
# Es un AGENTE (no un guardarraíl) porque produce información nueva que cambia el trabajo
# de la etapa siguiente: el redactor recibe sus alertas y evita reproducir ese sesgo.

PROMPT_ANALISTA_SESGO = """Eres analista de sesgo mediático de un periódico que aspira a la \
neutralidad política. Recibes un dossier: para cada TEMA, el texto de varios medios sobre el \
mismo hecho.

Compara cómo cuenta cada medio el hecho y señala sesgos políticos introducidos por la fuente:
- lenguaje_cargado: términos valorativos o ideológicos donde había uno neutro \
(p. ej. «régimen» frente a «gobierno», «masacre» frente a «ataque» sin datos que lo apoyen).
- encuadre: el mismo hecho presentado desde un marco que favorece a una parte \
(qué se pone primero, a quién se presenta como causa o víctima).
- omision: un dato relevante que otras fuentes del mismo tema sí recogen y que cambia la lectura.
- atribucion_asimetrica: unos «afirman/explican» y otros «alegan/denuncian/admiten».
- opinion_como_hecho: valoraciones presentadas como hechos, sin atribuir.

Reglas:
- Juzga SOLO el texto que tienes delante, nunca la reputación o la línea editorial del medio.
- No inventes sesgos: si un tema está contado de forma neutra, no lo incluyas. Una lista \
vacía es una respuesta válida.
- `fragmento` debe ser una cita literal y breve del texto de la fuente.
- `tema` es el número del TEMA en el dossier y `fuente` el nombre del medio tal como aparece.
- `explicacion`: una frase, en español, sobre por qué es sesgo y cuál sería la versión neutra.

Devuelve el resultado SOLO en el formato estructurado `registrar_sesgos`."""

SCHEMA_SESGO = {
    "type": "object",
    "properties": {
        "alertas": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "tema": {"type": "integer", "description": "Nº de TEMA del dossier"},
                    "fuente": {"type": "string"},
                    "tipo": {"type": "string", "enum": TIPOS_SESGO},
                    "fragmento": {"type": "string", "description": "Cita literal breve"},
                    "explicacion": {"type": "string"},
                },
                "required": ["tema", "fuente", "tipo", "fragmento", "explicacion"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["alertas"],
    "additionalProperties": False,
}


def analizar_sesgo(backend, temas: list[Tema], dossier: str, cfg: dict) -> list[AlertaSesgo]:
    """Detecta sesgos de las fuentes y los asigna a `tema.alertas`. Nunca tumba la gaceta."""
    try:
        datos = backend.estructurado(PROMPT_ANALISTA_SESGO, dossier, cfg["modelo_sesgo"],
                                     SCHEMA_SESGO, "registrar_sesgos")
    except Exception as e:  # el análisis es un extra: si falla, se redacta sin alertas
        log.warning("Analista de sesgo no disponible (%s); se redacta sin alertas", e)
        return []
    validas, descartadas = [], 0
    for a in (datos or {}).get("alertas", []):
        n = a.get("tema")
        # validar la salida del LLM: el tema debe existir y la fuente pertenecer a ese tema
        if not isinstance(n, int) or not 1 <= n <= len(temas) \
                or a.get("fuente") not in {x.fuente for x in temas[n - 1].articulos} \
                or a.get("tipo") not in TIPOS_SESGO:
            descartadas += 1
            continue
        alerta = AlertaSesgo(n, a["fuente"], a["tipo"], a["fragmento"], a["explicacion"])
        temas[n - 1].alertas.append(alerta)
        validas.append(alerta)
    log.info("Analista de sesgo: %d alertas (%d descartadas)", len(validas), descartadas)
    return validas


def _bloque_alertas(temas: list[Tema]) -> str:
    lineas = []
    for n, t in enumerate(temas, 1):
        for a in t.alertas:
            lineas.append(f"- TEMA {n} · {a.fuente} · {a.tipo}: «{a.fragmento}» — {a.explicacion}")
    return "\n".join(lineas)


# ───────────────────────── Agente 4: redactor ─────────────────────────

PROMPT_REDACTOR = """Eres el redactor de «{nombre}». Escribe la edición del {fecha} en español \
de España, en Markdown, para leer en unos 5 minutos (900–1200 palabras).

Reglas:
- Usa SOLO la información de los textos de fuentes que te paso. No añadas datos, cifras ni \
contexto que no aparezcan en ellos. Si algo no está claro, dilo («según X…»).
- Tono neutro y factual, sin adjetivos valorativos. Atribuye las afirmaciones discutidas.
- Si las fuentes discrepan en cifras o interpretación, señálalo en una frase.
- Si recibes <alertas_de_sesgo>, son sesgos detectados en las fuentes: no reproduzcas ese \
lenguaje ni ese encuadre; usa términos neutros y atribuye las valoraciones a quien las hace. \
No menciones las alertas en el texto.
- Cada noticia: titular en negrita y 2–4 frases. Termina con los enlaces de las fuentes \
usadas en el formato: *Fuentes: [Medio](url), [Medio](url)*
- Agrupa por sección con encabezados `## Sección`, en este orden: {secciones}. Omite \
secciones vacías.
- Devuelve únicamente la gaceta en Markdown, sin comentarios antes ni después.

Estructura:
# {nombre} — {fecha_larga}
> **En tres frases:** resumen de lo más importante del día.

## Sección …
**Titular**. Texto…
*Fuentes: …*
"""


def redactar(backend, temas: list[Tema], dossier: str, cfg: dict, hoy: datetime,
             fecha_larga: str) -> str:
    sistema = PROMPT_REDACTOR.format(
        nombre=cfg["nombre"], fecha=hoy.strftime("%d/%m/%Y"), fecha_larga=fecha_larga,
        secciones=", ".join(cfg["secciones"]),
    )
    mensaje = f"Textos de las fuentes:\n\n{dossier}"
    alertas = _bloque_alertas(temas)
    if alertas:
        mensaje += f"\n\n<alertas_de_sesgo>\n{alertas}\n</alertas_de_sesgo>"
    # 16000: Opus 5.5 siempre razona y ese razonamiento cuenta como salida
    texto, _ = backend.texto(sistema, mensaje, cfg["modelo_redaccion"], 16000)
    log.info("Redactor: %d palabras", len(texto.split()))
    return texto


# ───────────────────────── Agente 5: verificador ─────────────────────────

PROMPT_VERIFICADOR = """Eres el verificador de datos de un periódico. Recibes los textos \
de las fuentes y un borrador. Comprueba cada afirmación, cifra, nombre y fecha del borrador \
contra las fuentes.
- Si algo no está respaldado por las fuentes, corrígelo o elimínalo.
- Si una cifra no coincide, usa la de la fuente y atribúyela.
- No cambies el estilo, la estructura ni los enlaces si son correctos.
Devuelve ÚNICAMENTE el borrador corregido en Markdown, sin comentarios."""


def verificar(backend, borrador: str, dossier: str, cfg: dict) -> str:
    corregido, completo = backend.texto(
        PROMPT_VERIFICADOR,
        f"<fuentes>\n{dossier}\n</fuentes>\n\n<borrador>\n{borrador}\n</borrador>",
        cfg["modelo_verificacion"], 16000,
    )
    # salvaguarda: si el verificador devuelve algo raro o truncado, nos quedamos con el borrador
    if not completo or len(corregido) < 0.6 * len(borrador):
        log.warning("Verificación descartada (respuesta incompleta); se usa el borrador")
        return borrador
    return corregido


# ───────────────────────── Guardarraíl: neutralidad ─────────────────────────
# Es un GUARDARRAÍL (no un agente): valida la salida final, no aporta contenido ni la reescribe.
# Si encuentra problemas solo avisa (log + .sesgo.json); nunca bloquea el envío.

PROMPT_GUARDARRAIL = """Eres el auditor de neutralidad política de un periódico. Recibes el \
texto final de la edición del día. Detecta frases que no sean políticamente neutrales:
lenguaje_cargado, encuadre favorable a una parte, atribucion_asimetrica u opinion_como_hecho \
(valoraciones sin atribuir). Las citas atribuidas («según X…», «X afirma que…») NO son sesgo \
del periódico. No juzgues la selección de temas ni la exactitud de los datos.
Marca `neutral: true` si no hay problemas relevantes; si los hay, `neutral: false` y lista cada \
problema con la frase literal, su tipo y una sugerencia neutra.
Devuelve el resultado SOLO en el formato estructurado `registrar_auditoria`."""

SCHEMA_AUDITORIA = {
    "type": "object",
    "properties": {
        "neutral": {"type": "boolean"},
        "problemas": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "frase": {"type": "string"},
                    "tipo": {"type": "string", "enum": TIPOS_SESGO},
                    "sugerencia": {"type": "string"},
                },
                "required": ["frase", "tipo", "sugerencia"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["neutral", "problemas"],
    "additionalProperties": False,
}


def auditar_neutralidad(backend, final: str, cfg: dict) -> dict:
    sin_resultado = {"neutral": None, "problemas": []}
    try:
        datos = backend.estructurado(PROMPT_GUARDARRAIL, final, cfg["modelo_sesgo"],
                                     SCHEMA_AUDITORIA, "registrar_auditoria")
    except Exception as e:
        log.warning("Guardarraíl de neutralidad no disponible (%s)", e)
        return sin_resultado
    if not datos or not isinstance(datos.get("neutral"), bool):
        return sin_resultado
    problemas = [p for p in datos.get("problemas", []) if isinstance(p, dict)]
    if datos["neutral"] and not problemas:
        log.info("Guardarraíl de neutralidad: texto neutral")
    else:
        log.warning("Guardarraíl de neutralidad: %d problemas", len(problemas))
        for p in problemas:
            log.warning("  [%s] «%s» → %s", p.get("tipo"), p.get("frase"), p.get("sugerencia"))
    return {"neutral": datos["neutral"], "problemas": problemas}

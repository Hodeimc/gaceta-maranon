"""Agentes LLM: editor jefe, archivista, analista de sesgo, redactor, verificador y guardarraíl.

Todos hablan con el modelo a través de un `backend` (ver gaceta/llm.py), nunca directamente.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from urllib.parse import urlparse

from .dedup import _tokens
from .modelos import AlertaSesgo, Articulo, Tema

log = logging.getLogger(__name__)

TIPOS_SESGO = ["lenguaje_cargado", "encuadre", "omision", "atribucion_asimetrica",
               "opinion_como_hecho"]

# Criterio ÚNICO sobre etiquetas ideológicas, compartido por analista, redactor, guardarraíl,
# corrector y juez (30/11/2026: el guardarraíl quitó «extrema derecha» de Vox y el juez criticó
# luego que se eludiera su ideología). Una sola constante para que no vuelvan a contradecirse.
# Sin llaves: se concatena a prompts que luego pasan por .format().
REGLA_ETIQUETAS = """Etiquetas ideológicas: describir a un partido o movimiento con la etiqueta \
ideológica habitual en las agencias y la prensa de referencia (p. ej. Vox, «extrema derecha» o \
«ultraderecha») es CONTEXTO objetivo, no opinión ni sesgo: no hace falta atribuirla y no se \
marca, no se suaviza ni se quita. Sí es sesgo: aplicar etiquetas de forma asimétrica (usa el \
mismo criterio para todos los lados, también «extrema izquierda» o «izquierda abertzale» \
cuando corresponda), usar términos despectivos («fascistas», «ultras», «radicales», \
«comunistas») o eludir la etiqueta con eufemismos («un partido de este espectro»)."""

# ───────────────────────── Agente 2: editor jefe ─────────────────────────

PROMPT_EDITOR = """Eres el editor jefe de «{nombre}», un resumen diario de noticias del mundo \
para un lector español informado. Hoy es {fecha}.

Recibes una lista de titulares de las últimas horas, de medios de varios países. \
Tu trabajo:
1. Agrupa los titulares que tratan el MISMO acontecimiento. UN TEMA = UN ASUNTO: no juntes \
hechos distintos aunque estén relacionados (p. ej. un ataque y un debate político en otro país \
sobre ese conflicto son dos temas; elige el más importante o ponlos por separado). Y al revés: \
un gran acontecimiento (unas elecciones, una cumbre) ocupa COMO MUCHO DOS temas: el hecho \
principal, con los resultados, cifras y reacciones dentro, y, si lo merece, una consecuencia \
distinta de peso (una dimisión, una ruptura). No hagas un tema por cada partido, reacción o \
resultado parcial.
2. Elige los {n} temas más relevantes según: impacto real en mucha gente, trascendencia \
(lo que se recordará dentro de unos días, no lo anecdótico), novedad (hechos nuevos, no \
seguimientos sin cambios) y relevancia para España. La gaceta es corta: solo entran las \
noticias claramente más importantes del día. Descarta deportes, famosos, sucesos aislados, \
opinión y contenido promocional salvo que sean de enorme trascendencia.
3. ESPAÑA PRIMERO. El lector vive en España: una noticia de España (política nacional, \
Gobierno, Congreso, tribunales, economía, sociedad) pesa más que una extranjera de \
importancia parecida. Los grandes acontecimientos de la política española (un debate \
electoral, unas elecciones, una votación clave en el Congreso, una sentencia del Supremo o del \
Constitucional, una dimisión) entran SIEMPRE, con importancia 5. Entre los {n} candidatos \
incluye al menos {candidatos_espana} temas de España.
4. Prefiere temas cubiertos por varias fuentes distintas.
5. Asigna cada tema a una de estas secciones: {secciones}.
6. Asigna a cada tema la zona geográfica del hecho, una de: {zonas}. Una noticia sobre un \
país va en la zona de ese país aunque la publique un medio extranjero (p. ej. un ciudadano \
de EE. UU. que se muda a España: América del Norte). Rusia y Ucrania cuentan como Europa; \
Irán, Israel, Gaza, Yemen y el Golfo, como Oriente Próximo. Variedad geográfica: {topes_zona}.
7. Variedad de secciones: entre los {n} temas incluye, si hay noticias que lo merezcan, al \
menos estos por sección: {minimos}; y no más de {max_seccion} en una misma sección. Estas \
secciones solo si ha pasado algo grave o de gran alcance: {solo_si_grave}.
8. Marca `conflicto: true` si el tema trata de una guerra, conflicto armado, ataque, terrorismo \
o una consecuencia directa de uno (víctimas, bajas, sanciones de guerra, ataques, negociaciones \
de paz, crisis humanitaria por la guerra), aunque se cuente desde la salud o los derechos. Como \
mucho {max_conflicto} temas de conflicto: prioriza los más importantes.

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
                    "zona": {"type": "string",
                             "description": "Zona geográfica del hecho (de la lista del prompt)"},
                    "conflicto": {"type": "boolean",
                                  "description": "Trata de una guerra, ataque, terrorismo o "
                                                 "una consecuencia directa de uno"},
                    "importancia": {"type": "integer", "minimum": 1, "maximum": 5},
                    "ids": {
                        "type": "array", "items": {"type": "integer"},
                        "description": "ids de TODOS los titulares sobre este tema",
                    },
                },
                "required": ["titulo", "seccion", "zona", "conflicto", "importancia", "ids"],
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


ZONAS_POR_DEFECTO = ["España", "Europa", "Oriente Próximo", "América del Norte",
                     "América Latina", "África", "Asia y Pacífico", "Global"]


def limitar_por_zona(temas: list[Tema], maximo: int, sin_tope: list[str],
                     topes: dict[str, int] | None = None) -> list[Tema]:
    """Como mucho `maximo` temas por zona geográfica (o el tope propio de `topes`, p. ej. 1
    para África), quedándose con los más importantes (`temas` ya viene ordenado). El editor
    etiqueta la zona; el código hace cumplir el tope, porque una regla dentro de un prompt con
    ~700 titulares no siempre se respeta.
    Los temas sin zona no cuentan (mejor dejar pasar uno que perderlo)."""
    topes = topes or {}
    cuenta: dict[str, int] = {}
    quedan = []
    for t in temas:
        if t.zona and t.zona not in sin_tope:
            tope = topes.get(t.zona, maximo)
            if cuenta.get(t.zona, 0) >= tope:
                log.info("  Tope por zona (%s, máx. %d): fuera «%s»", t.zona, tope, t.titulo)
                continue
            cuenta[t.zona] = cuenta.get(t.zona, 0) + 1
        quedan.append(t)
    return quedan


def equilibrar_secciones(temas: list[Tema], n: int, minimos: dict[str, int],
                         maximo: int, max_conflicto: int | None = None) -> list[Tema]:
    """Elige `n` temas de los candidatos (ordenados por importancia) asegurando variedad:
    1) el mínimo de cada sección de `minimos`, si hay candidatos que no sean de conflicto
       (una noticia de Gaza contada desde la salud no cubre «Sociedad»);
    2) el resto por importancia, sin pasar de `maximo` por sección ni de `max_conflicto`
       temas de conflicto en total;
    3) si aun así faltan, se completa sin topes (mejor una sección cargada que una gaceta corta).
    Devuelve los elegidos en su orden original de importancia."""
    elegidos: list[Tema] = []
    por_seccion: dict[str, int] = {}
    max_conflicto = n if max_conflicto is None else max_conflicto

    def cabe(t: Tema) -> bool:
        conflictos = sum(1 for e in elegidos if e.conflicto)
        return (t not in elegidos and por_seccion.get(t.seccion, 0) < maximo
                and not (t.conflicto and conflictos >= max_conflicto))

    def tomar(t: Tema) -> None:
        elegidos.append(t)
        por_seccion[t.seccion] = por_seccion.get(t.seccion, 0) + 1

    for seccion, minimo in minimos.items():
        for t in [t for t in temas if t.seccion == seccion and not t.conflicto][:minimo]:
            if len(elegidos) < n:
                tomar(t)
    for t in temas:
        if len(elegidos) < n and cabe(t):
            tomar(t)
    for t in temas:
        if len(elegidos) < n and t not in elegidos:
            tomar(t)
    fuera = [t.titulo for t in temas if t not in elegidos]
    if fuera:
        log.info("Equilibrio de secciones: fuera %s", "; ".join(fuera))
    log.info("Secciones: %s · %d de conflicto", ", ".join(f"{s} {c}" for s, c in por_seccion.items()),
             sum(1 for e in elegidos if e.conflicto))
    return [t for t in temas if t in elegidos]


def _secciones_portada(cfg: dict) -> list[str]:
    """Secciones para los temas principales: todas menos las extra (breves y buenas noticias),
    que tienen su propio subeditor."""
    extra = {c.get("seccion") for c in (cfg.get("breves") or {}, cfg.get("buenas_noticias") or {})
             if c.get("activar")}
    return [s for s in cfg["secciones"] if s not in extra]


def _recortar_por_fuente(articulos: list[Articulo], maximo: int) -> list[Articulo]:
    """Los primeros `maximo` titulares de cada fuente (los feeds van de más nuevo a más viejo).
    Conserva los ids originales, así la selección sigue casando con `articulos`."""
    cuenta: dict[str, int] = {}
    elegidos = []
    for a in articulos:
        cuenta[a.fuente] = cuenta.get(a.fuente, 0) + 1
        if cuenta[a.fuente] <= maximo:
            elegidos.append(a)
    return elegidos


def seleccionar_temas(backend, articulos: list[Articulo], cfg: dict, hoy: datetime,
                      reserva: int = 0) -> list[Tema]:
    """Elige `num_temas` + `reserva` temas, ordenados por importancia. La reserva cubre los
    huecos que deja el archivista al descartar temas ya publicados."""
    n = cfg["num_temas"] + reserva
    minimos = cfg.get("minimo_por_seccion", {})
    sistema = PROMPT_EDITOR.format(
        nombre=cfg["nombre"], fecha=hoy.strftime("%d/%m/%Y"), n=n,
        secciones=", ".join(_secciones_portada(cfg)),
        zonas=", ".join(cfg.get("zonas", ZONAS_POR_DEFECTO)),
        topes_zona=_texto_topes_zona(cfg),
        # El doble del mínimo: el archivista descarta a veces varios del mismo país (el 27/11
        # quitó los 4 de España y la sección se quedó vacía aunque tenía mínimo 2).
        candidatos_espana=2 * minimos.get("España", 2),
        minimos=", ".join(f"{s}: {m}" for s, m in minimos.items()) or "ninguno",
        max_seccion=cfg.get("max_temas_por_seccion", cfg["num_temas"]),
        solo_si_grave=", ".join(cfg.get("secciones_solo_si_grave", [])) or "ninguna",
        max_conflicto=cfg.get("max_temas_conflicto", cfg["num_temas"]),
    )

    def pedir(lista: list[Articulo]) -> dict | None:
        return backend.estructurado(sistema, _lista_titulares(lista), cfg["modelo_seleccion"],
                                    SCHEMA_SELECCION, "registrar_seleccion")

    # El editor es el único agente sin el que no hay gaceta, y su entrada es enorme (~1000
    # titulares). Plan B: si falla o no devuelve nada, se reintenta con menos titulares.
    try:
        datos = pedir(articulos)
    except Exception as e:  # noqa: BLE001
        log.warning("Editor jefe falló con %d titulares (%s)", len(articulos), e)
        datos = None
    if not datos:
        recorte = _recortar_por_fuente(articulos, cfg.get("editor_rescate_por_fuente", 8))
        log.warning("Editor jefe: plan B con %d titulares (máx. %d por fuente)",
                    len(recorte), cfg.get("editor_rescate_por_fuente", 8))
        datos = pedir(recorte)  # si también falla, el error sube: sin editor no hay gaceta
    if not datos:
        raise RuntimeError("El editor jefe no devolvió una selección de temas")
    por_id = {a.id: a for a in articulos}
    temas = []
    for t in datos.get("temas", []):
        ids = [i for i in t["ids"] if i in por_id]  # validar: fuera ids inventados
        if not ids:
            continue
        temas.append(Tema(t["titulo"], t["seccion"], t["importancia"], ids,
                          zona=str(t.get("zona", "")).strip(),
                          conflicto=t.get("conflicto") is True))
    temas.sort(key=lambda t: -t.importancia)
    log.info("Editor jefe: %d temas seleccionados", len(temas))
    temas = limitar_por_zona(temas, cfg.get("max_temas_por_zona", 3),
                             cfg.get("zonas_sin_tope", ["España"]), cfg.get("topes_por_zona"))
    return temas[:n]


def _texto_topes_zona(cfg: dict) -> str:
    """La regla de zonas en palabras, para el prompt del editor (el código la hace cumplir
    igualmente en `limitar_por_zona`)."""
    maximo = cfg.get("max_temas_por_zona", 3)
    sin_tope = cfg.get("zonas_sin_tope", ["España"])
    propios = ", ".join(f"{m} de {z}" for z, m in (cfg.get("topes_por_zona") or {}).items())
    texto = (f"como mucho {propios} y como mucho {maximo} de cada una de las demás zonas"
             if propios else f"como mucho {maximo} temas de la misma zona")
    if sin_tope:
        texto += f" ({', '.join(sin_tope)}, sin tope)"
    return texto


# ───────────────────────── Agente 2b: archivista (memoria entre días) ─────────────────────────
# Es un AGENTE: su veredicto cambia qué temas entran y cómo los cuenta el redactor.
# Va aparte del editor jefe a propósito: el editor ya maneja ~1000 titulares y una instrucción
# más («compara con ayer») se pierde; el archivista solo hace eso, con una entrada pequeña.

ESTADOS_MEMORIA = ["nuevo", "actualizacion", "repetido"]

PROMPT_ARCHIVISTA = """Eres el archivista de «{nombre}». Tu único trabajo es evitar que la \
gaceta de hoy repita lo que ya contaron las ediciones recientes.

Recibes la edición anterior ({fecha_previa}) completa, los titulares de las ediciones de días \
previos (si los hay) y los temas candidatos de hoy, cada uno con sus titulares. Para cada tema \
candidato decide su estado.

COMPARA ACONTECIMIENTOS, NO ASUNTOS. Una campaña electoral, una guerra, un juicio o una crisis \
duran semanas y cada día traen acontecimientos distintos: un debate entre candidatos, un mitin \
con un anuncio, la jornada electoral, un ataque nuevo, una sentencia. Un acontecimiento que las \
ediciones anteriores NO contaron es nuevo aunque su asunto ya saliera (p. ej. si ayer se \
publicaron las encuestas de la campaña, el debate electoral de anoche es nuevo).
- nuevo: ese acontecimiento no apareció en ninguna de esas ediciones.
- actualizacion: ya apareció, pero hoy ha cambiado la situación: una decisión o un resultado \
nuevo, un giro, nuevas víctimas o detenciones, una respuesta oficial que cambia el curso de los \
hechos, el desenlace de algo que estaba abierto.
- repetido: ese mismo acontecimiento ya apareció y hoy no ha cambiado nada sustancial. Cuentan como repetido las \
reacciones, análisis, opiniones, polémicas o movimientos de bolsa sobre un hecho ya contado, y \
el mismo hecho contado con otras palabras. También son repetido: investigaciones o pesquisas \
que se abren o se comentan, declaraciones, comparecencias, preguntas de periodistas o \
legisladores, advertencias, nuevas cifras de un balance que sigue igual, y cualquier detalle \
nuevo que no cambie lo esencial.
Solo es actualizacion si hay una DECISIÓN o un DESENLACE formal: una imputación o acusación \
formal, una sentencia, una votación, una dimisión o un cese, un acuerdo firmado, una ley \
aprobada o en vigor, el fin o el inicio de una operación militar, o un cambio de magnitud que \
sería noticia de portada por sí solo.
En caso de duda entre actualizacion y repetido, elige SIEMPRE repetido.

`titular_previo`: para repetido y actualizacion, copia EXACTO el titular publicado (en negrita \
en la edición anterior o de la lista de titulares) que contó ESTE MISMO acontecimiento. Si no \
encuentras ninguno que lo cuente, es que el tema es nuevo. Para nuevo, déjalo vacío.
`novedad`: para actualizacion, una frase con lo que ha cambiado respecto a lo publicado. Para \
los demás, vacío.
`tema` es el número del candidato. Devuelve un veredicto por cada candidato.
Devuelve el resultado SOLO en el formato estructurado `registrar_memoria`."""

SCHEMA_MEMORIA = {
    "type": "object",
    "properties": {
        "veredictos": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "tema": {"type": "integer", "description": "Nº de tema candidato"},
                    "estado": {"type": "string", "enum": ESTADOS_MEMORIA},
                    "novedad": {"type": "string"},
                    "titular_previo": {"type": "string"},
                },
                "required": ["tema", "estado", "novedad", "titular_previo"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["veredictos"],
    "additionalProperties": False,
}


def _candidatos(temas: list[Tema], articulos: list[Articulo], por_tema: int = 5) -> str:
    por_id = {a.id: a for a in articulos}
    partes = []
    for n, t in enumerate(temas, 1):
        titulares = "\n".join(f"  - ({por_id[i].fuente}) {por_id[i].titulo} — "
                              f"{por_id[i].resumen[:200]}" for i in t.ids[:por_tema])
        partes.append(f"CANDIDATO {n}: {t.titulo}\n{titulares}")
    return "\n\n".join(partes)


_TITULAR_MD = re.compile(r"^\*\*(.+?)\*\*", re.M)


def _titular_publicado(citado: str, publicados: list[str], umbral: float = 0.6) -> bool:
    """¿El titular que cita el archivista es (casi) uno de los publicados? Se tolera que lo
    copie con algún cambio menor: basta con que comparta el 60 % de las palabras con
    significado (`dedup._tokens`) del más corto de los dos."""
    tc = _tokens(citado)
    if not tc:
        return False
    for p in publicados:
        tp = _tokens(p)
        if tp and len(tc & tp) / min(len(tc), len(tp)) >= umbral:
            return True
    return False


def filtrar_repetidos(backend, temas: list[Tema], articulos: list[Articulo],
                      anterior: tuple[str, str] | None, cfg: dict,
                      previos: list[tuple[str, list[str]]] = (),
                      limite: int | None = None) -> tuple[list[Tema], list[str]]:
    """Quita los temas ya publicados sin novedad y marca los seguimientos.

    `anterior` es la última edición (fecha, markdown) y `previos` los titulares de días
    anteriores: así un tema que vuelve cada dos días también se detecta, sin pagar el texto
    entero de cada edición. Devuelve (temas, títulos descartados), como mucho `limite` temas
    (por defecto `num_temas`). Si no hay edición anterior o el agente falla, no se filtra."""
    limite = limite or cfg["num_temas"]
    if not anterior:
        log.info("Archivista: no hay edición anterior reciente; no se filtra nada")
        return temas[:limite], []
    fecha_previa, md_previo = anterior
    # Las líneas de *Fuentes* son solo enlaces: fuera, para ahorrar tokens
    md_previo = "\n".join(l for l in md_previo.splitlines()
                          if not l.lstrip().startswith("*Fuentes"))
    mensaje = f"<edicion_anterior fecha=\"{fecha_previa}\">\n{md_previo}\n</edicion_anterior>\n\n"
    for fecha, titulares in previos:
        lista = "\n".join(f"- {t}" for t in titulares)
        mensaje += f"<titulares_edicion fecha=\"{fecha}\">\n{lista}\n</titulares_edicion>\n\n"
    mensaje += (f"<candidatos_de_hoy>\n{_candidatos(temas, articulos)}\n</candidatos_de_hoy>")
    try:
        datos = backend.estructurado(
            PROMPT_ARCHIVISTA.format(nombre=cfg["nombre"], fecha_previa=fecha_previa), mensaje,
            cfg.get("modelo_memoria", cfg["modelo_seleccion"]), SCHEMA_MEMORIA, "registrar_memoria")
    except Exception as e:  # la memoria es un extra: si falla, se sigue como antes
        log.warning("Archivista no disponible (%s); no se filtran repetidos", e)
        return temas[:limite], []

    # Validar la salida del LLM: número de tema válido y estado conocido. Un candidato sin
    # veredicto válido se trata como nuevo (mejor repetir algo que perder una noticia).
    veredictos = {}
    for v in (datos or {}).get("veredictos", []):
        n = v.get("tema")
        if isinstance(n, int) and 1 <= n <= len(temas) and v.get("estado") in ESTADOS_MEMORIA:
            veredictos[n] = v
    # «Pruébalo»: para descartar, el archivista debe citar el titular que ya contó ese hecho, y
    # el código comprueba que existe. Si se lo inventa o no cita nada, el tema se queda (el
    # 27/11 descartó el debate electoral sin que ninguna edición lo hubiera contado).
    publicados = _TITULAR_MD.findall(md_previo) + [t for _, ts in previos for t in ts]
    quedan, descartados = [], []
    for n, t in enumerate(temas, 1):
        v = veredictos.get(n, {"estado": "nuevo"})
        if v["estado"] == "repetido" and not _titular_publicado(v.get("titular_previo", ""),
                                                                publicados):
            log.info("  Archivista dice repetido sin citar un titular publicado (%r): se queda «%s»",
                     v.get("titular_previo", ""), t.titulo)
            v = {"estado": "nuevo"}
        if v["estado"] == "repetido":
            log.info("  Archivista descarta (ya publicado): %s", t.titulo)
            descartados.append(t.titulo)
            continue
        if v["estado"] == "actualizacion":
            t.seguimiento = v.get("novedad", "").strip()
            t.titular_previo = v.get("titular_previo", "").strip()
            log.info("  Archivista: seguimiento de «%s» → %s", t.titular_previo or t.titulo,
                     t.seguimiento)
        quedan.append(t)
    log.info("Archivista: %d candidatos, %d repetidos descartados, %d seguimientos",
             len(temas), len(descartados), sum(1 for t in quedan if t.seguimiento))
    return quedan[:limite], descartados


# ───────────────────────── Agentes 2c y 2d: secciones extra ─────────────────────────
# Breves locales (Euskadi) y buenas noticias. Ninguna ganaría al editor jefe en importancia,
# así que cada una tiene un subeditor con su propia lista de titulares y su propio prompt.
# Comparten la mecánica: elegir, validar ids, marcar el tipo y no repetir la portada.

PROMPT_BREVES = """Eres el editor de la sección «{seccion}» de «{nombre}». Hoy es {fecha}.
Recibes titulares de medios de {regiones}. Elige las {n} noticias locales más relevantes para \
alguien que vive allí: política, economía, empleo, sociedad, servicios públicos, \
infraestructuras, medio ambiente. Descarta deportes, sucesos menores, agenda cultural, \
necrológicas, opinión y noticias nacionales o internacionales que no tengan un ángulo local.
Agrupa los titulares que tratan el mismo hecho: cada breve, un acontecimiento DISTINTO (nunca \
dos breves de las mismas elecciones, del mismo juicio o del mismo suceso). No elijas nada de lo \
que ya va en portada, NI otro ángulo del mismo acontecimiento: si en portada van unas \
elecciones, ninguna breve sobre ellas (ni resultados locales, ni de un partido, ni reacciones):
{portada}
Usa la sección «{seccion}», la zona «España» y `conflicto: false` en todos. Devuelve el \
resultado SOLO en el formato estructurado `registrar_seleccion`."""

PROMPT_BUENAS = """Eres el editor de la sección «{seccion}» de «{nombre}». Hoy es {fecha}.
Recibes titulares de medios de todo el mundo. Elige las {n} mejores BUENAS NOTICIAS: hechos \
reales y verificables que un lector general CELEBRARÍA de verdad, de los que te hacen decir \
«¡qué bien!» y contarlo en la mesa. Pregúntate por cada candidata: ¿me alegraría genuinamente \
saberlo? Si la respuesta es «bueno, está bien» o «¿y qué?», descártala.
Lo que sí: un avance que cambia vidas (un tratamiento aprobado, una enfermedad que retrocede, \
una vacuna que llega a quien la necesita), un problema grande que mejora con datos (récord \
mínimo de muertes, de pobreza o de contaminación), una especie o un ecosistema que se salva, \
una ley o un acuerdo que protege a muchas personas, un rescate o una gesta humana \
extraordinaria, un descubrimiento asombroso.
Lo que no: lo pequeño o anecdótico (alguien «participa» en un estudio, un astronauta vuelve, \
una cifra de población que sube un poco), lo que solo es interesante pero no alegra, \
iniciativas locales sin alcance, estudios preliminares («podría», «en ratones»), publicidad o \
productos, opinión, famosos, deportes (salvo una gesta excepcional), «buenas noticias» dentro \
de una guerra (salvo un alto el fuego o una paz real), promesas sin hechos y anuncios políticos.
Pon en `importancia` cuánto se celebraría (5 = lo celebraría casi cualquiera). Prefiere \
variedad de países y de temas.
Agrupa los titulares que tratan el mismo hecho. No elijas nada de lo que ya va en portada:
{portada}
Usa la sección «{seccion}», `conflicto: false` y la zona que corresponda. Devuelve el \
resultado SOLO en el formato estructurado `registrar_seleccion`."""


def _lista_titulares_cortos(articulos: list[Articulo]) -> str:
    """Solo el titular (sin resumen): para recorrer los ~700 titulares sin pagar ~70k tokens."""
    return "\n".join(f"[{a.id}] ({a.fuente}) {a.titulo}" for a in articulos)


def _seleccionar_extra(backend, candidatos: list[Articulo], lista: str, sistema: str,
                       conf: dict, cfg: dict, reserva: int, nombre: str,
                       **marca) -> list[Tema]:
    """Mecánica común: pedir la selección, quedarse con ids válidos y marcar el tipo de tema
    (`breve=True` o `buena=True`). Si falla, la sección simplemente no sale."""
    n = conf.get("num", 3) + reserva
    try:
        datos = backend.estructurado(sistema, lista, cfg["modelo_seleccion"],
                                     SCHEMA_SELECCION, "registrar_seleccion")
    except Exception as e:  # noqa: BLE001 — las secciones extra son un extra
        log.warning("%s no disponible (%s); sin sección %s", nombre, e, conf["seccion"])
        return []
    validos = {a.id for a in candidatos}  # validar: solo ids de la lista que se le pasó
    elegidos = []
    usados: set[int] = set()
    for t in (datos or {}).get("temas", []):
        ids = [i for i in t.get("ids", []) if i in validos]
        if usados & set(ids):
            # comparte titulares con otra ya elegida: es el mismo hecho contado dos veces
            log.info("  %s: fuera «%s» (mismo hecho que otra)", nombre, t["titulo"])
            continue
        usados |= set(ids)
        if ids:
            elegidos.append(Tema(t["titulo"], conf["seccion"], t.get("importancia", 1), ids,
                                 zona=str(t.get("zona", "")), **marca))
    elegidos.sort(key=lambda t: -t.importancia)
    log.info("%s (%s): %d seleccionadas de %d titulares", nombre, conf["seccion"],
             len(elegidos), len(candidatos))
    return elegidos[:n]


def _portada(temas: list[Tema]) -> str:
    return "\n".join(f"- {t.titulo}" for t in temas) or "- (nada)"


def seleccionar_breves(backend, articulos: list[Articulo], portada: list[Tema], cfg: dict,
                       hoy: datetime, reserva: int = 0) -> list[Tema]:
    """Breves de la sección local (`breves:` en el YAML): solo medios de esas regiones."""
    conf = cfg["breves"]
    regiones = conf.get("regiones", [])
    usados = {i for t in portada for i in t.ids}  # lo que ya cuenta la portada, ni se ofrece
    locales = [a for a in articulos if a.region in regiones and a.id not in usados]
    if not locales:
        log.info("Breves: no hay titulares de %s", ", ".join(regiones))
        return []
    sistema = PROMPT_BREVES.format(
        seccion=conf["seccion"], nombre=cfg["nombre"], fecha=hoy.strftime("%d/%m/%Y"),
        regiones=", ".join(regiones), n=conf.get("num", 3) + reserva, portada=_portada(portada))
    return _seleccionar_extra(backend, locales, _lista_titulares(locales), sistema, conf, cfg,
                              reserva, "Breves", breve=True)


def seleccionar_buenas(backend, articulos: list[Articulo], portada: list[Tema], cfg: dict,
                       hoy: datetime, reserva: int = 0) -> list[Tema]:
    """Buenas noticias (`buenas_noticias:` en el YAML): de todas las fuentes, solo titulares."""
    conf = cfg["buenas_noticias"]
    usados = {i for t in portada for i in t.ids}
    candidatos = [a for a in articulos if a.id not in usados]
    sistema = PROMPT_BUENAS.format(
        seccion=conf["seccion"], nombre=cfg["nombre"], fecha=hoy.strftime("%d/%m/%Y"),
        n=conf.get("num", 2) + reserva, portada=_portada(portada))
    return _seleccionar_extra(backend, candidatos, _lista_titulares_cortos(candidatos), sistema,
                              conf, cfg, reserva, "Buenas noticias", buena=True)


def _bloque_seguimientos(temas: list[Tema]) -> str:
    return "\n".join(f"- TEMA {n}: ya se publicó como «{t.titular_previo}». Novedad de hoy: "
                     f"{t.seguimiento}" for n, t in enumerate(temas, 1) if t.seguimiento)


def _de_pago(url: str, dominios: list[str] | tuple) -> bool:
    host = urlparse(url).netloc.lower()
    return any(host == d or host.endswith("." + d) for d in dominios)


def elegir_articulos(temas: list[Tema], articulos: list[Articulo], por_tema: int,
                     de_pago: list[str] | tuple = ()) -> None:
    """Para cada tema, hasta `por_tema` artículos de fuentes DISTINTAS (más perspectivas),
    dando prioridad a regiones distintas: primero un medio por región; luego, si faltan,
    otros medios de regiones ya cubiertas. Los de `de_pago` (muro o bloqueo casi seguro) van
    al final de la cola: solo entran si no hay otros (su resumen RSS sigue sirviendo)."""
    por_id = {a.id: a for a in articulos}
    for t in temas:
        # sorted es estable: entre los de pago y los demás se respeta el orden del editor
        candidatos = sorted((por_id[i] for i in t.ids), key=lambda a: _de_pago(a.url, de_pago))
        fuentes, regiones, elegidos = set(), set(), []
        for misma_region_vale in (False, True):
            for a in candidatos:
                if len(elegidos) == por_tema:
                    break
                if a.fuente in fuentes or (a.region in regiones and not misma_region_vale):
                    continue
                fuentes.add(a.fuente)
                regiones.add(a.region)
                elegidos.append(a)
        t.articulos = elegidos


def quedarse_con_legibles(temas: list[Tema], por_tema: int) -> None:
    """Tras leer a los candidatos: por tema, primero los que dieron texto completo (sin muro de
    pago ni bloqueo); si no llegan a `por_tema`, se completa con los que solo tienen resumen."""
    sin_texto_apartados = 0
    for t in temas:
        # sorted es estable: dentro de cada grupo se respeta el orden de preferencia
        nuevos = sorted(t.articulos, key=lambda a: not a.completo)[:por_tema]
        sin_texto_apartados += sum(1 for a in t.articulos if a not in nuevos and not a.completo)
        t.articulos = nuevos
    log.info("Lector: %d de %d artículos con texto completo (%d sin texto, apartados)",
             sum(a.completo for t in temas for a in t.articulos),
             sum(len(t.articulos) for t in temas), sin_texto_apartados)


def construir_dossier(temas: list[Tema]) -> str:
    """Textos de las fuentes agrupados por tema. Se construye UNA vez y lo comparten
    el analista de sesgo, el redactor y el verificador."""
    partes = []
    for n, t in enumerate(temas, 1):
        breve = " | BREVE" if t.breve else " | BUENA NOTICIA" if t.buena else ""
        partes.append(f"=== TEMA {n}: {t.titulo} | sección: {t.seccion} | "
                      f"importancia {t.importancia}{breve}")
        for a in t.articulos:
            # La fuente va en su propio campo: si va pegada a la región («BBC News (Reino Unido)»)
            # el analista de sesgo copia la cadena entera y sus alertas no casan con `a.fuente`.
            partes.append(f"--- FUENTE: {a.fuente} | región: {a.region} | {a.url}\n"
                          f"{a.texto or a.resumen}")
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
- `tema` es el número del TEMA en el dossier y `fuente` el nombre del medio exactamente como \
aparece tras «FUENTE:» (sin la región).
- `explicacion`: una frase, en español, sobre por qué es sesgo y cuál sería la versión neutra.

Devuelve el resultado SOLO en el formato estructurado `registrar_sesgos`.

""" + REGLA_ETIQUETAS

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
        # Red de seguridad: si aun así el modelo añade la región («BBC News (Reino Unido)»),
        # se la quitamos antes de validar en vez de perder una alerta buena.
        a["fuente"] = re.sub(r"\s*\([^)]*\)\s*$", "", str(a.get("fuente", ""))).strip()
        # validar la salida del LLM: el tema debe existir y la fuente pertenecer a ese tema.
        # Se loguea el motivo de cada descarte para poder depurar el prompt.
        motivo = None
        if not isinstance(n, int) or not 1 <= n <= len(temas):
            motivo = f"tema inexistente ({n!r})"
        elif a.get("fuente") not in {x.fuente for x in temas[n - 1].articulos}:
            motivo = (f"fuente {a.get('fuente')!r} no está en el tema {n} "
                      f"({sorted({x.fuente for x in temas[n - 1].articulos})})")
        elif a.get("tipo") not in TIPOS_SESGO:
            motivo = f"tipo desconocido ({a.get('tipo')!r})"
        if motivo:
            log.info("  alerta descartada: %s", motivo)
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
de España, en Markdown, para leer en unos {minutos} minutos. Escribes para un lector general que no \
tiene por qué conocer los antecedentes de cada noticia: cada una debe entenderse sola.

Longitud (límite estricto): entre {palabras_min} y {palabras_max} palabras de texto, sin contar \
las líneas de *Fuentes* ni las buenas noticias, que van aparte. Con {n} noticias son como \
máximo {por_noticia} palabras por noticia (y como máximo {palabras_breve} por breve), más el \
resumen inicial. Usa ese espacio para que cada noticia se entienda bien, nunca para repetir. Si \
no cabe todo, acorta las noticias de menor importancia; nunca te pases del máximo.

Reglas:
- HECHOS de la noticia (qué ha pasado, cifras, fechas, citas, quién dijo qué): usa SOLO los \
textos de fuentes que te paso. No añadas datos ni cifras que no aparezcan en ellos. Si algo no \
está claro, dilo («según X…»).
- CONTEXTO DE FONDO: aclara lo que un lector español medio puede no saber, aunque no venga en \
las fuentes. Por ejemplo, dónde está un lugar poco conocido («El Hierro, la isla más occidental \
de Canarias»), qué es una organización o un grupo («los hutíes, movimiento armado que controla \
el norte de Yemen, incluida la capital, Saná»), qué es una institución, un término técnico o un \
antecedente histórico consolidado. Límites:
  · Solo conocimiento estable y bien establecido. Nada que pueda haber cambiado hace poco: no \
digas quién ocupa hoy un cargo ni des cifras actuales (población, economía, encuestas) si no \
están en las fuentes; tu conocimiento tiene fecha de corte.
  · Neutral: usa la descripción más aceptada y atribuye las caracterizaciones discutidas («que \
EE. UU. considera organización terrorista»).
  · Partidos: da su etiqueta ideológica habitual (Vox, de extrema derecha), con el mismo \
criterio para todos (ver la regla de etiquetas al final).
  · SIEMPRE: toda noticia, incluidas las breves y las buenas noticias, lleva al menos una \
aclaración de contexto (quién es quién, qué es una empresa, un grupo o una institución, de \
dónde viene el asunto o por qué importa). Sé conciso: una aposición o una frase. No expliques \
lo obvio (dónde está Francia, qué es la UE).
  · Contexto ÚTIL, no relleno: lo que ayuda a entender ESTA noticia (por qué pasa, qué está en \
juego, de dónde viene), no definiciones de diccionario (qué es una enfermedad conocida). Si un \
dato del dossier explica la situación (p. ej. que una empresa está en concurso de acreedores, \
por qué alguien ocupa un cargo «en funciones» o «encargado», la zona afectada, la tendencia), \
inclúyelo.
  · ANTECEDENTES RECIENTES: si la noticia se apoya en algo que pasó hace días o semanas y que \
el lector puede no haber seguido (de qué guerra se habla y quién lucha, que alguien dimitió y \
luego volvió, qué se juzga en un caso), cuéntalo en una frase con lo que digan los textos del \
dossier. Puede ser posterior a tu fecha de corte: búscalo en las fuentes, no lo des por sabido.
  · Si tienes que ahorrar palabras, quita detalles secundarios, nunca el contexto.
- TÉRMINOS TÉCNICOS Y JURÍDICOS: explica en pocas palabras los que un lector no especialista no \
conoce («el tercer grado, el régimen de semilibertad», «una moción de censura, la votación para \
derribar al Gobierno»). Si un artículo de una ley no aporta nada al lector, no lo cites.
- SIN AMBIGÜEDADES: precisa los nombres que se prestan a confusión (República Democrática del \
Congo o República del Congo, nunca solo «el Congo»; qué elecciones; qué Gobierno) y usa fechas \
o días concretos en vez de «ese sábado» o «aquel día» si el lector no sabe a cuál te refieres.
- TITULARES FIELES: el titular no puede afirmar más que el cuerpo ni que las fuentes. Si los \
textos hablan de indicios, hipótesis, acusaciones o de que «no consta» algo, el titular lo \
refleja («los peritos no encuentran constancia de…», «apuntan a…»), no lo da por probado.
- Si citas una valoración o una declaración, di QUÉ dijo, no solo que la hizo. Frases completas \
y bien construidas; registro periodístico, sin coloquialismos.
- Tono neutro y factual, sin adjetivos valorativos. Atribuye las afirmaciones discutidas.
- UNA NOTICIA = UN ASUNTO. Si los textos de un tema mezclan hechos distintos, cuenta solo el \
principal; los demás, como mucho, en una frase de contexto. Nunca encadenes dos o tres noticias \
en una.
- DISCREPANCIAS MENORES entre fuentes (una fecha, una hora, una cifra parecida, un nombre mal \
escrito): NO las enseñes al lector ni enumeres qué medio dice qué. Da el dato más fiable: el de \
la fuente oficial o primaria citada, el que repite la mayoría de fuentes independientes o el \
más reciente y detallado. Si no hay forma de decidir, usa una fórmula prudente («en enero», \
«más de 300») que sea cierta para todas. Nunca escribas «las fuentes difieren», «18 o 19» ni \
«las fuentes informan»: atribuye a quien lo dice o da el dato sin más.
- DISCREPANCIAS IMPORTANTES (cambian la lectura de la noticia: cifras de víctimas muy \
distintas, versiones opuestas de quién hizo qué): menciónalas en una sola frase, atribuidas a \
las partes o a las fuentes oficiales, no a una lista de medios.
- Si recibes <alertas_de_sesgo>, son sesgos detectados en las fuentes: no reproduzcas ese \
lenguaje ni ese encuadre; usa términos neutros y atribuye las valoraciones a quien las hace. No \
menciones las alertas en el texto.
- Si recibes <ya_publicado>, son los resúmenes y titulares de los últimos días. Está \
ESTRICTAMENTE PROHIBIDO repetirlos: el resumen «En tres frases» no puede volver a contar \
nada de lo que ya contó un resumen anterior, y ningún titular puede parecerse a uno ya \
publicado. Un tema ya publicado solo puede entrar en el resumen si hoy se cuenta algo \
totalmente distinto, y entonces solo la novedad. Si no, elige para el resumen otras noticias.
- Si recibes <seguimientos>, esos temas ya se publicaron en la edición anterior. Su titular y \
su primera frase deben centrarse en la NOVEDAD de hoy, con palabras distintas del titular \
anterior; lo ya contado va después, resumido en una frase como contexto.
- Cada noticia: titular en negrita y 4–6 frases: el hecho principal, el contexto necesario para \
entenderlo y sus consecuencias. Termina con los enlaces de las \
fuentes usadas en el formato: *Fuentes: [Medio](url), [Medio](url)*
- Los temas marcados «BREVE» en el dossier son noticias locales cortas: titular en negrita y \
2–3 frases (como máximo {palabras_breve} palabras), una de ellas de contexto (quién es la persona, qué \
es la empresa u organización, por qué importa). Con su línea de *Fuentes*. Van juntos en su \
sección.
- Los temas marcados «BUENA NOTICIA» van juntos en su sección, al final: unas \
{palabras_buena} palabras cada uno, con contexto y el mismo rigor que el resto (solo hechos de \
las fuentes). Tono cálido pero factual, sin exagerar ni adornar. Fuera del presupuesto de \
palabras de arriba.
- Agrupa por sección con encabezados `## Sección`, en este orden: {secciones}. Omite \
secciones vacías.
- Devuelve únicamente la gaceta en Markdown, sin comentarios antes ni después.

Estructura:
# {nombre} — {fecha_larga}
> **En tres frases:** resumen de lo más importante del día.

## Sección …
**Titular**. Texto…
*Fuentes: …*

""" + REGLA_ETIQUETAS + "\n"


def contar_palabras(markdown: str) -> int:
    """Palabras que de verdad se leen: sin las líneas de *Fuentes: …* (son enlaces, no texto)."""
    return sum(len(linea.split()) for linea in markdown.splitlines()
               if not linea.lstrip().startswith("*Fuentes"))


def _bloque_publicado(publicado: list[tuple[str, str, list[str]]]) -> str:
    partes = []
    for fecha, resumen, titulares in publicado:
        partes.append(f"[{fecha}] En tres frases: {resumen}\n" +
                      "\n".join(f"  - {t}" for t in titulares))
    return "\n".join(partes)


PALABRAS_POR_MINUTO = 220  # lectura en pantalla; la cabecera de entrega usa la misma cifra


def presupuesto(temas: list[Tema], cfg: dict) -> tuple[int, int]:
    """(palabras por noticia principal, límite total de la edición).

    Un presupuesto por noticia es más fácil de cumplir para el modelo que un total abstracto
    (se reservan ~60 palabras para el titular de la gaceta y el resumen «En tres frases»).
    Las breves tienen su propio cupo dentro de `palabras_max`. Las buenas noticias son una
    EXTENSIÓN: van fuera del presupuesto (no quitan sitio a nadie), pero cuentan en el total,
    que es lo que mide `contar_palabras`."""
    palabras_max = cfg.get("palabras_max", 2000)
    palabras_breve = (cfg.get("breves") or {}).get("palabras", 70)
    palabras_buena = (cfg.get("buenas_noticias") or {}).get("palabras", 110)
    principales = [t for t in temas if not t.breve and not t.buena]
    n_breves = sum(1 for t in temas if t.breve)
    extension = palabras_buena * sum(1 for t in temas if t.buena)
    reservado = 60 + palabras_breve * n_breves
    por_noticia = max(40, (palabras_max - reservado) // max(1, len(principales)))
    return por_noticia, palabras_max + extension


def _limite_con_margen(limite: int, cfg: dict) -> int:
    return round(limite * (1 + cfg.get("margen_longitud", 0.05)))


def redactar(backend, temas: list[Tema], dossier: str, cfg: dict, hoy: datetime,
             fecha_larga: str, publicado: list[tuple[str, str, list[str]]] = ()) -> str:
    palabras_min = cfg.get("palabras_min", 1500)
    palabras_breve = (cfg.get("breves") or {}).get("palabras", 70)
    palabras_buena = (cfg.get("buenas_noticias") or {}).get("palabras", 110)
    principales = [t for t in temas if not t.breve and not t.buena]
    por_noticia, limite = presupuesto(temas, cfg)
    sistema = PROMPT_REDACTOR.format(
        nombre=cfg["nombre"], fecha=hoy.strftime("%d/%m/%Y"), fecha_larga=fecha_larga,
        minutos=round(limite / PALABRAS_POR_MINUTO),
        secciones=", ".join(cfg["secciones"]), palabras_min=palabras_min,
        palabras_max=cfg.get("palabras_max", 2000), n=len(principales), por_noticia=por_noticia,
        palabras_breve=palabras_breve, palabras_buena=palabras_buena,
    )
    mensaje = f"Textos de las fuentes:\n\n{dossier}"
    alertas = _bloque_alertas(temas)
    if alertas:
        mensaje += f"\n\n<alertas_de_sesgo>\n{alertas}\n</alertas_de_sesgo>"
    seguimientos = _bloque_seguimientos(temas)
    if seguimientos:
        mensaje += f"\n\n<seguimientos>\n{seguimientos}\n</seguimientos>"
    if publicado:
        mensaje += f"\n\n<ya_publicado>\n{_bloque_publicado(publicado)}\n</ya_publicado>"
    # 16000: Opus 5.5 siempre razona y ese razonamiento cuenta como salida
    texto, _ = backend.texto(sistema, mensaje, cfg["modelo_redaccion"], 16000)
    palabras = contar_palabras(texto)
    log.info("Redactor: %d palabras (objetivo %d–%d)", palabras, palabras_min, limite)
    if palabras > _limite_con_margen(limite, cfg):  # lo recorta el verificador, en su llamada
        log.info("El borrador se pasa de longitud (%d > %d palabras)", palabras, limite)
    return texto


# ───────────────────────── Agente 5: verificador ─────────────────────────

PROMPT_VERIFICADOR = """Eres el verificador de datos de un periódico. Recibes los textos \
de las fuentes y un borrador. Comprueba cada afirmación, cifra, nombre y fecha del borrador \
contra las fuentes.
- Si un hecho de la noticia (qué pasó, cifra, fecha, cita) no está respaldado por las fuentes, \
corrígelo o elimínalo.
- El borrador incluye a propósito CONTEXTO DE FONDO que no viene en las fuentes (dónde está un \
lugar, qué es una organización, un término o un antecedente histórico). Mantenlo si es correcto \
y de conocimiento general. Si es erróneo, corrígelo; si es dudoso o puede haber cambiado hace \
poco (quién ocupa un cargo, cifras actuales), elimínalo.
- Si una cifra no coincide, usa la de la fuente y atribúyela.
- Si el borrador enumera qué medio dice qué sobre un detalle menor (una fecha, una cifra \
parecida), sustitúyelo por el dato más fiable de las fuentes (oficial o primaria, o el que da \
la mayoría) o por una fórmula prudente cierta para todas (si el día de una fecha pasada no es \
seguro, deja solo el mes). Quita coletillas como «las fuentes difieren». Las discrepancias \
importantes se quedan.
- COHERENCIA INTERNA: el resumen «En tres frases» y los titulares no pueden contradecir el \
cuerpo de las noticias (fechas, días de la semana, cifras, orden de los hechos, quién hizo \
qué). Si lo hacen, corrige el resumen o el titular para que coincidan con el cuerpo, que es lo \
contrastado con las fuentes.
- TITULARES FIELES: si un titular afirma más que su cuerpo o que las fuentes (da por probado \
lo que son indicios, hipótesis o acusaciones), rebájalo para que diga lo mismo que el cuerpo.
- AMBIGÜEDADES: si el borrador dice «el Congo» sin precisar cuál, «las elecciones» sin decir \
cuáles o «ese sábado» sin fecha clara, precísalo con lo que digan las fuentes.
- FRASES ROTAS: arregla las frases mal construidas (comas dobles, incisos vacíos, frases que \
anuncian una declaración sin decir qué se dijo) con la información de las fuentes; si no está, \
quita el fragmento roto.
- NADA DADO POR SABIDO: la primera vez que aparece una persona, empresa, organización o caso \
judicial que un lector español medio puede no conocer (p. ej. una aerolínea investigada, una \
patronal autonómica, un dirigente extranjero), añade en pocas palabras quién o qué es, con lo \
que digan las fuentes o con contexto de fondo estable.
- No cambies el estilo, la estructura ni los enlaces si son correctos.
Devuelve ÚNICAMENTE el borrador corregido en Markdown, sin comentarios."""


PROMPT_RECORTE = """<longitud>
El borrador tiene {palabras} palabras de texto (sin contar las líneas de *Fuentes*) y el \
máximo es {limite}. Además de verificarlo, recorta unas {sobran} palabras, sobre todo en las \
noticias más largas: quita detalles secundarios, citas que repiten lo ya dicho y enumeraciones \
largas. Conserva en cada noticia el hecho principal y sus aclaraciones de contexto: entender \
va antes que acortar, así que si también recibes <siglas>, explícalas aunque sumen palabras. No \
toques los titulares, los enlaces, las líneas de *Fuentes* ni la sección de buenas noticias.
</longitud>"""

PROMPT_LARGAS = """<noticias_largas>
Cada noticia debería tener como máximo unas {tope} palabras. Estas se pasan; recórtalas \
primero:
{lista}
</noticias_largas>"""


def noticias_largas(texto: str, tope: int, excluir: tuple[str, ...] = ()) -> list[tuple[str, int]]:
    """(titular, palabras) de las noticias que pasan de `tope`, de más a menos larga. Una
    noticia es un párrafo que empieza por «**Titular**». Las secciones de `excluir` (buenas
    noticias) no cuentan: van fuera del presupuesto. Así el verificador sabe DÓNDE recortar."""
    largas, seccion = [], ""
    for linea in texto.split("\n"):
        if linea.startswith("## "):
            seccion = linea[3:].strip()
        elif linea.startswith("**") and seccion not in excluir:
            n = len(linea.split())
            if n > tope:
                largas.append((linea[2:].split("**")[0].strip(), n))
    return sorted(largas, key=lambda x: -x[1])


PROMPT_SIGLAS = """<siglas>
Estas siglas aparecen sin explicar: {siglas}. La primera vez que salga cada una, aclara en \
pocas palabras qué es (entre paréntesis o en una aposición: «la UDEF, la unidad de la Policía \
contra los delitos económicos»), con lo que digan las fuentes o con conocimiento general \
estable. Si una ya se entiende por el contexto, déjala como está.
</siglas>"""

# Siglas: 2+ mayúsculas, con guion opcional (PSE-EE). «EE. UU.» se quita antes de buscar.
# Fuera: pegadas a un punto (Z.AI) o seguidas de cifras (la carretera AP-636).
_SIGLA = re.compile(r"(?<![.\w])[A-ZÁÉÍÓÚÑ]{2,}(?:-[A-ZÁÉÍÓÚÑ]{2,})*\b(?!-?\d)")
_ROMANO = re.compile(r"^[IVXLCDM]+$")
_PRESENTA = ("partido", "sindicato", "organización", "agencia", "empresa", "unidad", "grupo",
             "banco", "aerolínea", "patronal", "movimiento", "coalición", "milicia", "fondo")


def siglas_conocidas(cfg: dict) -> list[str]:
    """Las de `siglas_conocidas` más los nombres de nuestros medios (DW, ABC, NPR…): se citan
    como fuente («según DW») y no hace falta explicarlos."""
    return list(cfg.get("siglas_conocidas", [])) + [f["nombre"] for f in cfg.get("fuentes", [])]


def siglas_sin_explicar(texto: str, conocidas: list[str] | tuple = ()) -> list[str]:
    """Siglas del cuerpo que no parecen explicadas en ningún sitio del texto. Heurística sin
    LLM (el código detecta, el verificador arregla): cuenta como explicada si aparece entre
    paréntesis, seguida de un paréntesis o una aposición («ELA, el sindicato…») o precedida
    de «el partido / el sindicato…». Mejor algún falso positivo que se le escape una."""
    cuerpo = "\n".join(l for l in texto.split("\n")
                       if not l.lstrip().startswith(("*Fuentes", "#", ">")))
    cuerpo = re.sub(r"\]\([^)]*\)", "]", cuerpo).replace("EE. UU.", "EEUU")
    conocidas = {s.upper() for s in conocidas}
    vistas: list[str] = []
    for s in _SIGLA.findall(cuerpo):
        if s in vistas or s in conocidas or s == "EEUU" or _ROMANO.match(s):
            continue
        vistas.append(s)
    e = re.escape
    return [s for s in vistas if not (
        f"({s})" in cuerpo or f"{s} (" in cuerpo
        or re.search(rf"\b{e(s)}, (?:el|la|los|las|un|una) ", cuerpo)
        or re.search(rf"\b(?:{'|'.join(_PRESENTA)}) {e(s)}\b", cuerpo, re.I))]


def verificar(backend, borrador: str, dossier: str, cfg: dict, limite: int | None = None,
              por_noticia: int | None = None) -> str:
    """Verifica el borrador contra las fuentes y, si pasa de `limite` palabras, lo recorta en
    la MISMA llamada: el código mide, el LLM recorta solo cuando hace falta y el código vuelve
    a medir. Si sigue largo, solo avisa (nunca se bloquea una gaceta por la longitud).
    Igual con las siglas: el código las detecta y el verificador las explica en esa llamada."""
    mensaje = f"<fuentes>\n{dossier}\n</fuentes>\n\n<borrador>\n{borrador}\n</borrador>"
    antes = contar_palabras(borrador)
    if limite and antes > _limite_con_margen(limite, cfg):
        mensaje += "\n\n" + PROMPT_RECORTE.format(palabras=antes, limite=limite,
                                                    sobran=antes - limite)
        if por_noticia:
            # tolerancia: el texto de una noticia incluye su titular (~15 palabras)
            buenas = (cfg.get("buenas_noticias") or {}).get("seccion", "Buenas noticias")
            largas = noticias_largas(borrador, round(por_noticia * 1.15), (buenas,))
            if largas:
                log.info("Noticias que se pasan de %d palabras: %s", por_noticia,
                         "; ".join(f"«{t[:50]}» {n}" for t, n in largas))
                mensaje += "\n\n" + PROMPT_LARGAS.format(
                    tope=por_noticia, lista="\n".join(f"- «{t}»: {n} palabras" for t, n in largas))
    siglas = siglas_sin_explicar(borrador, siglas_conocidas(cfg))
    if siglas:
        log.info("Siglas sin explicar en el borrador: %s", ", ".join(siglas))
        mensaje += "\n\n" + PROMPT_SIGLAS.format(siglas=", ".join(siglas))
    corregido, completo = backend.texto(PROMPT_VERIFICADOR, mensaje,
                                        cfg["modelo_verificacion"], 16000)
    # salvaguarda: si el verificador devuelve algo raro o truncado, nos quedamos con el borrador
    if not completo or len(corregido) < 0.6 * len(borrador):
        log.warning("Verificación descartada (respuesta incompleta); se usa el borrador")
        return borrador
    despues = contar_palabras(corregido)
    log.info("Verificador: %d → %d palabras", antes, despues)
    if limite and despues > _limite_con_margen(limite, cfg):
        log.warning("La edición se pasa de longitud (%d > %d palabras)", despues, limite)
    return corregido


# ───────────────────────── Guardarraíl: neutralidad ─────────────────────────
# Es un GUARDARRAÍL (no un agente): valida la salida final, no aporta contenido ni la reescribe.
# Si encuentra problemas solo avisa (log + .sesgo.json); nunca bloquea el envío.

PROMPT_GUARDARRAIL = """Eres el auditor de neutralidad política de un periódico. Recibes el \
texto final de la edición del día. Detecta frases que no sean políticamente neutrales:
lenguaje_cargado, encuadre favorable a una parte, atribucion_asimetrica u opinion_como_hecho \
(valoraciones sin atribuir). Las citas atribuidas («según X…», «X afirma que…») NO son sesgo \
del periódico. Revisa también las aclaraciones de contexto que añade el periódico (cómo \
describe un grupo, un conflicto o un territorio): ahí también puede haber encuadre. No juzgues \
la selección de temas ni la exactitud de los datos.
Marca `neutral: true` si no hay problemas relevantes; si los hay, `neutral: false` y lista cada \
problema con la frase literal, su tipo y una sugerencia neutra.
Devuelve el resultado SOLO en el formato estructurado `registrar_auditoria`.

""" + REGLA_ETIQUETAS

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


# ───────────────────────── Corrector de neutralidad ─────────────────────────
# El guardarraíl sigue sin tocar el texto. El corrector es una etapa aparte con el patrón
# «el LLM propone, el código aplica»: devuelve sustituciones {original → reemplazo} y Python solo
# aplica las que pasan las comprobaciones. Así no puede reescribir ni inventar fuera de las
# frases señaladas.

PROMPT_CORRECTOR = """Eres el corrector de estilo neutral de un periódico. Recibes la edición \
del día y una lista de problemas de neutralidad detectados por un auditor, cada uno con una \
sugerencia. Para cada problema que merezca corregirse, propón UNA sustitución:
- `original`: el fragmento EXACTO del texto, copiado carácter a carácter (una frase o parte de \
ella). Debe aparecer tal cual en el texto.
- `reemplazo`: la versión neutral. Atribuye las valoraciones a quien las hace («según X», «X \
afirma que…») usando las fuentes que el propio texto ya menciona, quita adjetivos valorativos o \
reformula el encuadre. Si la sugerencia es eliminar, deja `reemplazo` vacío.
Atribuye SIEMPRE a alguien concreto que el texto ya cite (un medio, una persona, un organismo); \
nunca «según las fuentes», «según las fuentes consultadas» ni «según los medios», que no aportan \
nada. Si no hay a quién atribuirlo, quita la valoración o reformula la frase.
Reglas: no añadas datos, cifras, nombres ni fuentes que no estén ya en el texto; no toques \
titulares de sección ni líneas de *Fuentes*; cambia lo mínimo. Si un problema no es real o no \
se puede corregir sin inventar, no lo incluyas.
Devuelve el resultado SOLO en el formato estructurado `registrar_correcciones`.

""" + REGLA_ETIQUETAS

SCHEMA_CORRECCIONES = {
    "type": "object",
    "properties": {
        "correcciones": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "original": {"type": "string", "description": "Fragmento literal del texto"},
                    "reemplazo": {"type": "string"},
                },
                "required": ["original", "reemplazo"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["correcciones"],
    "additionalProperties": False,
}

_NUMERO = re.compile(r"\d+(?:[.,]\d+)*")
# Etiquetas ideológicas que el corrector no puede quitar (ver REGLA_ETIQUETAS)
_ETIQUETA = re.compile(r"extrema (?:derecha|izquierda)|ultra ?(?:derecha|izquierda)|"
                       r"izquierda abertzale", re.I)
# «Según las fuentes (consultadas/citadas)», «según los medios»: atribuir sin decir a quién
_ATRIBUCION_VAGA = re.compile(r"según (?:las|los|diversas|varias|distintas) "
                              r"(?:fuentes|medios|informaciones)\b", re.I)


def _motivo_rechazo(texto: str, original: str, reemplazo: str) -> str | None:
    """Comprobaciones deterministas antes de aplicar una sustitución (None = se puede aplicar)."""
    if len(original.strip()) < 10:
        return "fragmento demasiado corto"
    if texto.count(original) != 1:
        return f"el fragmento aparece {texto.count(original)} veces (debe ser 1)"
    parrafo = next(p for p in texto.split("\n") if original in p)
    if parrafo.lstrip().startswith(("*Fuentes", "#", ">")):
        return "no se tocan fuentes, encabezados ni el resumen"
    if "](" in reemplazo or "http" in reemplazo:
        return "el reemplazo añade enlaces"
    if len(reemplazo) > 2 * len(original) + 120:
        return "el reemplazo es demasiado largo"
    nuevos = set(_NUMERO.findall(reemplazo)) - set(_NUMERO.findall(parrafo))
    if nuevos:
        return f"el reemplazo introduce cifras que no estaban en el párrafo ({sorted(nuevos)})"
    if len(_ETIQUETA.findall(reemplazo)) < len(_ETIQUETA.findall(original)):
        return "el reemplazo quita una etiqueta ideológica (es contexto, no sesgo)"
    if _ATRIBUCION_VAGA.search(reemplazo) and not _ATRIBUCION_VAGA.search(original):
        return "atribución vaga («según las fuentes»): hay que nombrar a quién"
    return None


def corregir_neutralidad(backend, texto: str, problemas: list[dict],
                         cfg: dict) -> tuple[str, list[dict]]:
    """Aplica las correcciones validadas. Devuelve (texto, registro de correcciones). Si falla,
    devuelve el texto tal cual: la gaceta nunca se queda sin enviar por esto."""
    if not problemas:
        return texto, []
    lista = "\n".join(f"- [{p.get('tipo')}] «{p.get('frase')}» → sugerencia: {p.get('sugerencia')}"
                      for p in problemas)
    try:
        datos = backend.estructurado(
            PROMPT_CORRECTOR, f"<texto>\n{texto}\n</texto>\n\n<problemas>\n{lista}\n</problemas>",
            cfg["modelo_sesgo"], SCHEMA_CORRECCIONES, "registrar_correcciones")
    except Exception as e:  # noqa: BLE001
        log.warning("Corrector de neutralidad no disponible (%s); se publica sin corregir", e)
        return texto, []
    registro = []
    for c in (datos or {}).get("correcciones", []):
        original, reemplazo = str(c.get("original", "")), str(c.get("reemplazo", "")).strip()
        motivo = _motivo_rechazo(texto, original, reemplazo)
        if motivo:
            log.info("  corrección descartada: %s («%s»)", motivo, original[:80])
            registro.append({"original": original, "reemplazo": reemplazo, "aplicada": False,
                             "motivo": motivo})
            continue
        if not reemplazo:  # al eliminar una frase, se va también un espacio contiguo
            if (original + " ") in texto:
                original += " "
            elif (" " + original) in texto:
                original = " " + original
        texto = texto.replace(original, reemplazo)
        log.info("  corregido: «%s» → «%s»", original[:80], reemplazo[:80])
        registro.append({"original": original, "reemplazo": reemplazo, "aplicada": True})
    log.info("Corrector de neutralidad: %d de %d correcciones aplicadas",
             sum(r["aplicada"] for r in registro), len(registro))
    return texto, registro

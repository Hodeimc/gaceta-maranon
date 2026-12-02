"""Prueba de extremo a extremo sin red: feeds y LLM simulados.

Ejecutar:  python -m pytest -q tests/   (o  python tests/test_offline.py)
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gaceta import agentes, entrega, llm  # noqa: E402
from gaceta.dedup import deduplicar  # noqa: E402
from gaceta.modelos import Tema  # noqa: E402
from gaceta.recolector import recolectar  # noqa: E402

AHORA = format_datetime(datetime.now(timezone.utc))
VIEJO = "Mon, 01 Jan 2024 08:00:00 GMT"


def rss(items: list[tuple[str, str, str]]) -> bytes:
    cuerpo = "".join(
        f"<item><title>{t}</title><link>{u}</link><description>Resumen de {t}</description>"
        f"<pubDate>{f}</pubDate></item>" for t, u, f in items)
    return f"<?xml version='1.0'?><rss version='2.0'><channel><title>x</title>{cuerpo}</channel></rss>".encode()


FEEDS = {
    "https://a.test/rss": rss([
        ("EU leaders agree new climate target", "https://a.test/1", AHORA),
        ("Earthquake hits southern Japan", "https://a.test/2", AHORA),
        ("Old story", "https://a.test/old", VIEJO),
    ]),
    "https://b.test/rss": rss([
        ("EU leaders agree new climate target", "https://b.test/1", AHORA),  # duplicado de titular
        ("Japan earthquake: magnitude 6.8 tremor strikes", "https://b.test/2", AHORA),
        ("Central bank holds rates", "https://b.test/3", AHORA),
    ]),
    "https://caida.test/rss": None,
}

CFG = {
    "nombre": "Gaceta Marañón", "zona_horaria": "Europe/Madrid", "ventana_horas": 26,
    "max_items_por_fuente": 40, "timeout_segundos": 5, "num_temas": 12,
    "articulos_por_tema": 3, "palabras_por_articulo": 50, "verificar": True,
    "reintentos_feed": 0,
    "modelo_seleccion": "m", "modelo_redaccion": "m", "modelo_verificacion": "m",
    "modelo_sesgo": "m", "analizar_sesgo": True, "guardarrail_neutralidad": True,
    "secciones": ["Internacional", "Economía", "Clima y medio ambiente"],
    "fuentes": [
        {"nombre": "Medio A", "url": "https://a.test/rss", "region": "X"},
        {"nombre": "Medio B", "url": "https://b.test/rss", "region": "Y"},
        {"nombre": "Medio Caído", "url": "https://caida.test/rss", "region": "Z"},
    ],
}


def falso_get(url, **_):
    if url in FEEDS:
        if FEEDS[url] is None:
            raise ConnectionError("timeout simulado")
        return SimpleNamespace(content=FEEDS[url], raise_for_status=lambda: None)
    html = "<html><body><article><p>" + "Texto completo del artículo. " * 30 + "</p></article></body></html>"
    return SimpleNamespace(text=html, raise_for_status=lambda: None)


class BackendFalso:
    """Sustituye a gaceta.llm: responde según el schema que le piden. Nunca llama a nada."""
    TEXTO = ("# Gaceta Marañón — prueba\n\n> **En tres frases:** ...\n\n## Internacional\n"
             "**Terremoto en Japón**. Texto de prueba suficientemente largo.\n"
             "*Fuentes: [Medio A](https://a.test/2)*")

    def __init__(self):
        self.llamadas = []

    def estructurado(self, sistema, mensaje, modelo, schema, nombre):
        self.llamadas.append({"tipo": nombre, "mensaje": mensaje})
        if nombre == "registrar_seleccion":
            assert "[0]" in mensaje
            return {"temas": [
                {"titulo": "Terremoto en Japón", "seccion": "Internacional", "importancia": 5, "ids": [1, 2]},
                {"titulo": "Acuerdo climático UE", "seccion": "Clima y medio ambiente", "importancia": 4, "ids": [0]},
                {"titulo": "Inventado", "seccion": "Economía", "importancia": 3, "ids": [999]},
            ]}
        if nombre == "registrar_sesgos":
            assert "TEMA 1:" in mensaje
            base = {"tipo": "lenguaje_cargado", "fragmento": "catástrofe", "explicacion": "valorativo"}
            return {"alertas": [
                {**base, "tema": 1, "fuente": "Medio A"},           # válida
                {**base, "tema": 1, "fuente": "Medio B (ES)"},      # válida: se quita la región
                {**base, "tema": 99, "fuente": "Medio A"},          # tema inexistente
                {**base, "tema": 2, "fuente": "Medio Inventado"},   # fuente ajena al tema
            ]}
        if nombre == "registrar_auditoria":
            return {"neutral": False, "problemas": [
                {"frase": "Texto de prueba", "tipo": "opinion_como_hecho", "sugerencia": "atribuir"}]}
        raise AssertionError(f"schema inesperado: {nombre}")

    def texto(self, sistema, mensaje, modelo, max_tokens):
        self.llamadas.append({"tipo": "texto", "mensaje": mensaje})
        return self.TEXTO, True


def test_flujo_completo(tmp_path):
    with mock.patch("gaceta.recolector.requests.get", falso_get), \
         mock.patch("gaceta.extractor.requests.get", falso_get):
        articulos, errores = recolectar(CFG)
        assert "Medio Caído" in errores
        assert all("Old story" != a.titulo for a in articulos), "filtra por fecha"
        assert len(articulos) == 5
        articulos = deduplicar(articulos)
        assert len(articulos) == 4, "elimina el titular duplicado"

        backend = BackendFalso()
        hoy = datetime.now()
        temas = agentes.seleccionar_temas(backend, articulos, CFG, hoy)
        assert [t.titulo for t in temas] == ["Terremoto en Japón", "Acuerdo climático UE"], \
            "ordena por importancia y descarta ids inexistentes"
        agentes.elegir_articulos(temas, articulos, CFG["articulos_por_tema"])
        assert {a.fuente for a in temas[0].articulos} == {"Medio A", "Medio B"}

        from gaceta.extractor import leer_articulos
        leer_articulos([a for t in temas for a in t.articulos], CFG)
        assert all(len(a.texto.split()) <= 50 for t in temas for a in t.articulos)

        dossier = agentes.construir_dossier(temas)
        assert "TEMA 1: Terremoto en Japón" in dossier

        alertas = agentes.analizar_sesgo(backend, temas, dossier, CFG)
        assert len(alertas) == 2, "descarta alertas con tema o fuente inválidos"
        assert [a.fuente for a in temas[0].alertas] == ["Medio A", "Medio B"],             "normaliza la fuente quitando la región entre paréntesis"
        assert not temas[1].alertas
        assert "FUENTE: Medio A | región:" in dossier

        borrador = agentes.redactar(backend, temas, dossier, CFG, hoy, "lunes")
        assert "<alertas_de_sesgo>" in backend.llamadas[-1]["mensaje"], "el redactor recibe las alertas"
        final = agentes.verificar(backend, borrador, dossier, CFG)
        assert final.startswith("# Gaceta")

        auditoria = agentes.auditar_neutralidad(backend, final, CFG)
        assert auditoria["neutral"] is False and len(auditoria["problemas"]) == 1
        assert len(backend.llamadas) == 5, "editor, analista, redactor, verificador, guardarraíl"

        html = entrega.a_html(final + "\n\n---\n*Fuentes no disponibles hoy: Medio Caído.*", "t",
                              CFG.get("secciones"), medios=3)
        ruta = entrega.guardar(final, html, tmp_path, "2026-11-23")
        pagina = ruta.read_text(encoding="utf-8")
        assert ruta.exists() and ">Internacional</span>" in pagina, "sección maquetada"
        assert "<h3>Terremoto en Japón</h3>" in pagina, "titular de la noticia"
        assert '<a href="https://a.test/2">Medio A</a>' in pagina, "fuentes como enlaces"
        assert "1 noticias" in pagina and "3 medios consultados" in pagina, "datos de cabecera"
        assert 'class="pie"><p><em>Fuentes no disponibles' in pagina, "nota de fuentes al pie"
        assert "family=Atkinson+Hyperlegible+Next" in pagina, "carga la letra de lectura"
        assert "'Atkinson Hyperlegible Next',Verdana" in pagina, \
            "con Verdana de reserva (Gmail no carga fuentes web)"
        assert "Helvetica" not in pagina and "Georgia" not in pagina, "una sola familia"
        # el contexto de fondo está permitido en el redactor y protegido en el verificador
        assert "CONTEXTO DE FONDO" in agentes.PROMPT_REDACTOR
        assert "CONTEXTO DE FONDO" in agentes.PROMPT_VERIFICADOR
        # 02/12/2026: lo reciente se explica con el dossier y el recorte nunca quita contexto
        assert "ANTECEDENTES RECIENTES" in agentes.PROMPT_REDACTOR
        # 02/12/2026: buenas noticias que se celebren, no anécdotas
        assert "CELEBRARÍA" in agentes.PROMPT_BUENAS and "anecdótico" in agentes.PROMPT_BUENAS
        assert "entender va antes que acortar" in agentes.PROMPT_RECORTE.replace("\n", " ")
        # una noticia por asunto y discrepancias menores resueltas, no enumeradas al lector
        assert "UN TEMA = UN ASUNTO" in agentes.PROMPT_EDITOR
        assert "UNA NOTICIA = UN ASUNTO" in agentes.PROMPT_REDACTOR
        assert "DISCREPANCIAS MENORES" in agentes.PROMPT_REDACTOR
        assert "detalle menor" in agentes.PROMPT_VERIFICADOR
        # claridad: términos explicados, sin ambigüedades, titulares fieles, frases completas
        for regla in ("TÉRMINOS TÉCNICOS", "SIN AMBIGÜEDADES", "TITULARES FIELES"):
            assert regla in agentes.PROMPT_REDACTOR, regla
        for regla in ("TITULARES FIELES", "AMBIGÜEDADES", "FRASES ROTAS"):
            assert regla in agentes.PROMPT_VERIFICADOR, regla
        # un bloque que no sigue el formato se pinta como Markdown normal, sin romper nada
        assert "<p>Párrafo suelto</p>" in entrega.a_html("Párrafo suelto", "t")
        informe = json.loads(entrega.guardar_sesgo(temas, auditoria, tmp_path, "2026-11-23")
                             .read_text(encoding="utf-8"))
        assert informe["alertas"][0]["titulo_tema"] == "Terremoto en Japón"
        assert informe["auditoria"]["neutral"] is False


def test_guardian_reintentos_y_cabeceras():
    from gaceta import recolector
    from gaceta.extractor import leer_articulos

    respuesta = {"response": {"results": [{
        "webTitle": "UK election called", "webUrl": "https://g.test/1",
        "webPublicationDate": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "fields": {"trailText": "<p>Resumen</p>", "bodyText": "palabra " * 100},
    }]}}
    llamadas = []

    def get_guardian(url, headers=None, params=None, **_):
        llamadas.append({"url": url, "headers": headers, "params": params})
        if url == recolector.GUARDIAN_API:
            return SimpleNamespace(content=json.dumps(respuesta).encode(), raise_for_status=lambda: None)
        raise AssertionError(f"no debería descargar {url}: el texto ya viene de la API")

    cfg = {**CFG, "fuentes": [{"nombre": "The Guardian", "tipo": "guardian_api", "region": "RU"}]}
    with mock.patch.dict("os.environ", {"GUARDIAN_API_KEY": "CLAVE-SECRETA"}), \
         mock.patch("gaceta.recolector.requests.get", get_guardian), \
         mock.patch("gaceta.extractor.requests.get", get_guardian):
        articulos, errores = recolectar(cfg)
        assert not errores and len(articulos) == 1
        assert articulos[0].resumen == "Resumen"
        assert len(articulos[0].texto.split()) == 50, "texto completo recortado a palabras_por_articulo"
        leer_articulos(articulos, cfg)  # no debe hacer ninguna petición más
        assert len(llamadas) == 1 and llamadas[0]["params"]["api-key"] == "CLAVE-SECRETA"

    # sin clave: la fuente falla con un mensaje claro y la gaceta sigue
    with mock.patch.dict("os.environ", {}, clear=True):
        _, _, error = recolector.descargar_feed(cfg["fuentes"][0], 5)
        assert error == "falta GUARDIAN_API_KEY"

    # un error con la URL nunca muestra la clave
    def get_falla(url, **_):
        raise ConnectionError(f"fallo en {url}?api-key=CLAVE-SECRETA&x=1")

    with mock.patch.dict("os.environ", {"GUARDIAN_API_KEY": "CLAVE-SECRETA"}), \
         mock.patch("gaceta.recolector.requests.get", get_falla):
        _, _, error = recolector.descargar_feed(cfg["fuentes"][0], 5, reintentos=0)
        assert "CLAVE-SECRETA" not in error and "api-key=***" in error

    # reintentos: falla una vez (como Euronews) y a la segunda funciona; pide RSS/XML
    intentos = []

    def get_intermitente(url, headers=None, **_):
        intentos.append(headers)
        if len(intentos) == 1:
            raise ConnectionError("406 intermitente")
        return SimpleNamespace(content=FEEDS["https://a.test/rss"], raise_for_status=lambda: None)

    with mock.patch("gaceta.recolector.requests.get", get_intermitente):
        _, contenido, error = recolector.descargar_feed(
            {"nombre": "X", "url": "https://x.test/rss"}, 5, reintentos=2, espera=0)
    assert error is None and contenido and len(intentos) == 2
    assert "application/rss+xml" in intentos[0]["Accept"]


def test_fallos_no_tumban_la_gaceta():
    """Si el analista o el guardarraíl fallan, la edición sigue (sin alertas / neutral=None)."""
    class BackendRoto:
        def estructurado(self, *a, **k):
            raise llm.ErrorLLM("límite agotado")

    temas = [Tema("t", "Internacional", 5, [0])]
    assert agentes.analizar_sesgo(BackendRoto(), temas, "dossier", CFG) == []
    assert agentes.auditar_neutralidad(BackendRoto(), "texto", CFG) == {"neutral": None, "problemas": []}


def test_longitud_redactor():
    """El prompt lleva el presupuesto de palabras del YAML y el contador ignora las fuentes."""
    md = "# Gaceta\n**Titular**. Una dos tres.\n*Fuentes: [A](http://a), [B](http://b)*"
    assert agentes.contar_palabras(md) == 6

    class BackendEco:
        def texto(self, sistema, mensaje, modelo, max_tokens):
            self.sistema = sistema
            return "texto", True

    backend = BackendEco()
    temas = [Tema(f"t{i}", "Internacional", 5, [0]) for i in range(10)]
    cfg = {**CFG, "palabras_min": 500, "palabras_max": 760}
    agentes.redactar(backend, temas, "dossier", cfg, datetime(2026, 11, 23), "lunes")
    assert "entre 500 y 760 palabras" in backend.sistema
    assert "como máximo 70 palabras por noticia" in backend.sistema  # (760 - 60) // 10
    assert "unos 3 minutos" in backend.sistema  # 760 / 220


def test_verificador_recorta():
    """Si el borrador se pasa del límite, el verificador recibe la orden de recortar (en la
    misma llamada); si no se pasa, el mensaje es el de siempre."""
    class BackendEco:
        def texto(self, sistema, mensaje, modelo, max_tokens):
            self.mensaje = mensaje
            return "corto " * 900, True

    largo = "palabra " * 1200
    backend = BackendEco()
    agentes.verificar(backend, largo, "dossier", CFG, limite=1000)
    assert "<longitud>" in backend.mensaje and "tiene 1200 palabras" in backend.mensaje
    assert "el máximo es 1000" in backend.mensaje and "recorta unas 200" in backend.mensaje
    agentes.verificar(backend, "palabra " * 1040, "dossier", CFG, limite=1000)  # dentro del 5 %
    assert "<longitud>" not in backend.mensaje
    agentes.verificar(backend, largo, "dossier", CFG)  # sin límite, nunca recorta
    assert "<longitud>" not in backend.mensaje


def test_archivista(tmp_path):
    """Memoria entre días: busca la edición anterior, descarta repetidos, marca seguimientos y
    rellena con los temas de reserva hasta num_temas."""
    from gaceta.modelos import Articulo

    # 1) edicion_anterior: la más reciente ANTES de hoy y no más vieja que max_dias
    (tmp_path / "2026-11-20.md").write_text("vieja", encoding="utf-8")
    (tmp_path / "2026-11-24.md").write_text("# Ayer\n**Huang vuelve a Nvidia**. Texto.\n"
                                            "*Fuentes: [A](https://a.test/x)*", encoding="utf-8")
    (tmp_path / "2026-11-25.md").write_text("hoy", encoding="utf-8")
    assert entrega.edicion_anterior(tmp_path, "2026-11-25", 3)[0] == "2026-11-24"
    assert entrega.edicion_anterior(tmp_path, "2026-11-28", 3)[0] == "2026-11-25", "3 días: vale"
    assert entrega.edicion_anterior(tmp_path, "2026-11-29", 3) is None, "4 días: demasiado antigua"
    anterior = entrega.edicion_anterior(tmp_path, "2026-11-25", 3)

    # 2) filtrar_repetidos con un LLM simulado
    articulos = [Articulo(i, "Medio A", "X", f"Titular {i}", "Resumen", f"https://a.test/{i}", None)
                 for i in range(4)]
    temas = [Tema("Huang y el Congreso", "Economía", 5, [0]),
             Tema("COP31 sin acuerdo", "Clima y medio ambiente", 4, [1]),
             Tema("Dron en Polonia", "Internacional", 4, [2]),
             Tema("Debate electoral a cuatro", "España", 4, [3]),
             Tema("Reserva", "Internacional", 2, [3])]

    class BackendMemoria:
        def estructurado(self, sistema, mensaje, modelo, schema, nombre):
            assert nombre == "registrar_memoria" and schema is agentes.SCHEMA_MEMORIA
            self.mensaje = mensaje
            vacio = {"novedad": "", "titular_previo": ""}
            return {"veredictos": [
                {"tema": 1, "estado": "repetido", "novedad": "",
                 "titular_previo": "Huang vuelve a Nvidia"},         # cita un titular real
                {"tema": 2, "estado": "inventado", **vacio},        # estado inválido → nuevo
                {"tema": 3, "estado": "actualizacion", "novedad": "Polonia protesta ante Moscú",
                 "titular_previo": "Un dron ruso entra en Polonia"},
                {"tema": 4, "estado": "repetido", "novedad": "",    # cita inventada (caso del
                 "titular_previo": "Debate a cuatro entre los candidatos"},  # 27/11) → se queda
                {"tema": 5, "estado": "repetido", **vacio},         # sin cita → se queda
                {"tema": 99, "estado": "repetido", **vacio},        # tema inexistente → ignorado
            ]}

    backend = BackendMemoria()
    previos = entrega.titulares_previos(tmp_path, "2026-11-25", 5, excluir="2026-11-24")
    assert previos == [("2026-11-20", [])], "días previos sin la de hoy ni la ya incluida entera"
    previos = [("2026-11-23", ["La COP31 arranca en Antalya"])]
    quedan, descartados = agentes.filtrar_repetidos(backend, temas, articulos, anterior,
                                                    {**CFG, "num_temas": 4}, previos)
    assert descartados == ["Huang y el Congreso"], "solo descarta si cita un titular publicado"
    assert "Huang vuelve a Nvidia" in backend.mensaje, "recibe la edición anterior"
    assert '<titulares_edicion fecha="2026-11-23">' in backend.mensaje and \
        "La COP31 arranca" in backend.mensaje, "y los titulares de días previos"
    assert "*Fuentes" not in backend.mensaje, "sin líneas de fuentes (ahorra tokens)"
    assert [t.titulo for t in quedan] == ["COP31 sin acuerdo", "Dron en Polonia",
                                          "Debate electoral a cuatro", "Reserva"], \
        "descarta el repetido y entra el tema de reserva"
    assert "COMPARA ACONTECIMIENTOS, NO ASUNTOS" in agentes.PROMPT_ARCHIVISTA
    assert agentes._titular_publicado("Huang vuelve a Nvidia tras la crisis",
                                      ["Huang vuelve a Nvidia"])
    assert not agentes._titular_publicado("", ["Huang vuelve a Nvidia"])
    assert quedan[1].seguimiento == "Polonia protesta ante Moscú"

    # el redactor recibe los seguimientos con el titular anterior
    class BackendEco:
        def texto(self, sistema, mensaje, modelo, max_tokens):
            self.mensaje = mensaje
            return "texto", True
    eco = BackendEco()
    agentes.redactar(eco, quedan, "dossier", CFG, datetime(2026, 11, 25), "miércoles")
    assert "<seguimientos>" in eco.mensaje and "Un dron ruso entra en Polonia" in eco.mensaje

    # sin edición anterior o si el agente falla: no se filtra nada (la gaceta sigue)
    assert len(agentes.filtrar_repetidos(backend, temas, articulos, None,
                                         {**CFG, "num_temas": 3})[0]) == 3

    class BackendRoto:
        def estructurado(self, *a, **k):
            raise llm.ErrorLLM("límite agotado")
    assert agentes.filtrar_repetidos(BackendRoto(), temas, articulos, anterior, CFG) == (temas, [])


def test_anti_repeticion(tmp_path):
    """Resumen y titulares: detectar (sin LLM), reparar (LLM validado) y quitar (sin LLM)."""
    from gaceta import repeticiones
    (tmp_path / "2026-11-24.md").write_text(
        "# Gaceta\n> **En tres frases:** Jensen Huang regresa a Nvidia tras la intervención de "
        "Donald Trump. La COP31 termina sin acuerdo en Antalya.\n\n## Economía\n"
        "**Jensen Huang regresa a Nvidia tras la intervención de Trump**. Texto.\n"
        "*Fuentes: [A](https://a.test)*", encoding="utf-8")
    publicado = entrega.ya_publicado(tmp_path, "2026-11-25", 3)
    assert publicado[0][0] == "2026-11-24" and publicado[0][1].startswith("Jensen Huang regresa")
    assert repeticiones.frases("EE. UU. pide salir de Irán. Llueve en Bilbao.") == \
        ["EE. UU. pide salir de Irán.", "Llueve en Bilbao."], "«EE. UU.» no corta la frase"

    hoy = ("# Gaceta\n> **En tres frases:** Nvidia restituyó a Jensen Huang tras la intervención "
           "de Donald Trump. El Hierro recibe 2.100 migrantes en un día. Bilbao estrena tranvía.\n\n"
           "## Economía\n**Jensen Huang vuelve a Nvidia tras la intervención de Trump**. Texto.\n"
           "*Fuentes: [A](https://a.test)*\n\n## España\n**Récord de llegadas a El Hierro**. 2.100.\n"
           "*Fuentes: [B](https://b.test)*")
    rep = repeticiones.detectar(hoy, publicado)
    assert [(r["tipo"], r["fragmento"][:20]) for r in rep] == \
        [("resumen", "Nvidia restituyó a J"), ("titular", "Jensen Huang vuelve ")]

    class BackendReparador:
        def __init__(self, correcciones):
            self.correcciones = correcciones

        def estructurado(self, sistema, mensaje, modelo, schema, nombre):
            assert "<repetidas>" in mensaje
            return {"correcciones": self.correcciones}

    # el titular se reformula; la frase del resumen se intenta cambiar por otra repetida → nivel 3
    bueno = BackendReparador([
        {"original": "Jensen Huang vuelve a Nvidia tras la intervención de Trump",
         "reemplazo": "El fiscal general imputa a la cúpula de Nvidia"},
        {"original": "Nvidia restituyó a Jensen Huang tras la intervención de Donald Trump.",
         "reemplazo": "Jensen Huang regresa a Nvidia tras la intervención de Donald Trump."},
    ])
    final, registro = repeticiones.evitar_repeticiones(bueno, hoy, publicado, CFG)
    assert "**El fiscal general imputa a la cúpula de Nvidia**" in final
    assert "> **En tres frases:** El Hierro recibe 2.100 migrantes en un día. Bilbao estrena " \
           "tranvía." in final, "la frase repetida sale del resumen aunque el reparador falle"
    assert not repeticiones.detectar(final, publicado)
    assert [r["tipo"] for r in registro] == ["titular", "resumen"]

    # sin LLM (falla): igualmente el resumen queda limpio
    class BackendRoto:
        def estructurado(self, *a, **k):
            raise llm.ErrorLLM("límite agotado")
    final, _ = repeticiones.evitar_repeticiones(BackendRoto(), hoy, publicado, CFG)
    assert "Nvidia restituyó" not in final and "El Hierro recibe" in final

    # el redactor recibe lo ya publicado
    class BackendEco:
        def texto(self, sistema, mensaje, modelo, max_tokens):
            self.mensaje = mensaje
            return "texto", True
    eco = BackendEco()
    agentes.redactar(eco, [Tema("t", "Internacional", 5, [0])], "dossier", CFG,
                     datetime(2026, 11, 25), "miércoles", publicado)
    assert "<ya_publicado>" in eco.mensaje and "[2026-11-24] En tres frases" in eco.mensaje


def test_tope_por_zona():
    """El editor etiqueta la zona; el código deja como mucho 3 por zona (salvo España)."""
    def t(titulo, zona, imp):
        return Tema(titulo, "Internacional", imp, [0], zona=zona)
    temas = [t("Irán 1", "Oriente Próximo", 5), t("Ucrania 1", "Europa", 5),
             t("Gaza", "Oriente Próximo", 5), t("Yemen", "Oriente Próximo", 4),
             t("Líbano", "Oriente Próximo", 4),                      # 4.º de la zona: fuera
             t("Elecciones", "España", 4), t("Permisos", "España", 4),
             t("Hierro", "España", 3), t("Autónomos", "España", 3),  # España sin tope
             t("Sin zona", "", 3), t("Kenia", "África", 2)]
    quedan = agentes.limitar_por_zona(temas, 3, ["España"])
    assert "Líbano" not in [x.titulo for x in quedan]
    assert [x.titulo for x in quedan if x.zona == "España"] == ["Elecciones", "Permisos", "Hierro",
                                                                 "Autónomos"]
    assert "Sin zona" in [x.titulo for x in quedan] and "Kenia" in [x.titulo for x in quedan]

    # topes propios por zona: como mucho 1 de Oriente Próximo (el más importante)
    quedan = agentes.limitar_por_zona(temas, 2, ["España"], {"Oriente Próximo": 1})
    assert [x.titulo for x in quedan if x.zona == "Oriente Próximo"] == ["Irán 1"]
    assert len([x for x in quedan if x.zona == "España"]) == 4, "España sigue sin tope"
    texto = agentes._texto_topes_zona({"max_temas_por_zona": 2, "topes_por_zona": {"África": 1}})
    assert "como mucho 1 de África" in texto and "como mucho 2 de cada una" in texto

    # integrado en el editor jefe: la reserva entra en lugar del tema que se pasa del tope
    from gaceta.modelos import Articulo
    articulos = [Articulo(i, "M", "X", f"T{i}", "R", f"https://{i}.test", None) for i in range(5)]

    class BackendEditor:
        def estructurado(self, sistema, mensaje, modelo, schema, nombre):
            assert "Oriente Próximo" in sistema and "como mucho 2" in sistema
            assert "ESPAÑA PRIMERO" in sistema and "debate" in sistema, "España tiene prioridad"
            z = "Oriente Próximo"
            return {"temas": [{"titulo": f"OP{i}", "seccion": "Internacional", "zona": z,
                               "importancia": 5, "ids": [i]} for i in range(3)] +
                    [{"titulo": "Asia", "seccion": "Internacional", "zona": "Asia y Pacífico",
                      "importancia": 2, "ids": [4]}]}

    cfg = {**CFG, "num_temas": 3, "max_temas_por_zona": 2}
    elegidos = agentes.seleccionar_temas(BackendEditor(), articulos, cfg, datetime(2026, 11, 25))
    assert [x.titulo for x in elegidos] == ["OP0", "OP1", "Asia"]


def test_equilibrio_secciones():
    """Mínimos por sección (si hay candidatos), tope por sección y gaceta siempre completa."""
    def t(titulo, seccion, imp):
        return Tema(titulo, seccion, imp, [0])
    candidatos = ([t(f"Int{i}", "Internacional", 5) for i in range(6)] +
                  [t("Esp1", "España", 4), t("Esp2", "España", 4), t("Esp3", "España", 4),
                   t("Clima", "Clima y medio ambiente", 2), t("Cultura", "Sociedad y cultura", 1)])
    minimos = {"España": 2, "Clima y medio ambiente": 1, "Sociedad y cultura": 1,
               "Ciencia y tecnología": 1}  # no hay candidatos de ciencia: no bloquea nada
    elegidos = agentes.equilibrar_secciones(candidatos, 8, minimos, maximo=3)
    titulos = [x.titulo for x in elegidos]
    assert len(elegidos) == 8
    assert {"Clima", "Cultura", "Esp1", "Esp2"} <= set(titulos), "mínimos aunque sean menos importantes"
    assert sum(x.seccion == "Internacional" for x in elegidos) == 3, "tope por sección"
    assert titulos == [x.titulo for x in candidatos if x.titulo in titulos], "orden de importancia"

    # tope de conflictos: como mucho 2, y un tema de conflicto no cubre el mínimo de una sección
    guerra = [Tema(f"Guerra{i}", "Internacional", 5, [0], conflicto=True) for i in range(4)]
    gaza_salud = Tema("Gaza salud", "Sociedad y cultura", 5, [0], conflicto=True)
    cultura = Tema("Museo", "Sociedad y cultura", 1, [0])
    paz = [Tema(f"Otro{i}", "Economía", 3, [0]) for i in range(3)]
    elegidos = agentes.equilibrar_secciones(guerra + [gaza_salud] + paz + [cultura], 6,
                                            {"Sociedad y cultura": 1}, maximo=4, max_conflicto=2)
    titulos = [x.titulo for x in elegidos]
    assert sum(x.conflicto for x in elegidos) == 2 and "Museo" in titulos
    assert "Gaza salud" not in titulos, "el conflicto contado desde la salud sigue siendo conflicto"

    # si no hay variedad suficiente, se completa saltándose el tope: nunca una gaceta corta
    solo_int = [t(f"Int{i}", "Internacional", 5) for i in range(6)]
    assert len(agentes.equilibrar_secciones(solo_int, 5, minimos, maximo=3)) == 5
    assert "COHERENCIA INTERNA" in agentes.PROMPT_VERIFICADOR


def test_breves_euskadi():
    """El subeditor solo ve medios de la región, evita la portada y sus breves llevan su cupo."""
    from gaceta.modelos import Articulo
    articulos = [Articulo(0, "BBC", "Reino Unido", "UK news", "R", "https://0.test", None),
                 Articulo(1, "Naiz", "País Vasco", "Huelga en Bizkaia", "R", "https://1.test", None),
                 Articulo(2, "El Correo", "País Vasco", "Nuevo tranvía en Vitoria", "R",
                          "https://2.test", None)]
    cfg = {**CFG, "secciones": ["Internacional", "Euskadi"],
           "breves": {"activar": True, "seccion": "Euskadi", "regiones": ["País Vasco"], "num": 3}}
    portada = [Tema("Cumbre en Bruselas", "Internacional", 5, [0])]

    class BackendBreves:
        def estructurado(self, sistema, mensaje, modelo, schema, nombre):
            self.sistema, self.mensaje = sistema, mensaje
            return {"temas": [
                {"titulo": "Huelga del metal en Bizkaia", "seccion": "X", "importancia": 4, "ids": [1]},
                {"titulo": "Colado", "seccion": "X", "importancia": 5, "ids": [0]},  # no es local
            ]}

    b = BackendBreves()
    breves = agentes.seleccionar_breves(b, articulos, portada, cfg, datetime(2026, 11, 25))
    assert "UK news" not in b.mensaje and "Huelga en Bizkaia" in b.mensaje, "solo medios locales"
    assert "Cumbre en Bruselas" in b.sistema, "le pasa la portada para no repetirla"
    assert [(t.titulo, t.seccion, t.breve) for t in breves] == \
        [("Huelga del metal en Bizkaia", "Euskadi", True)], "descarta ids de fuera de la región"
    assert "Euskadi" not in agentes._secciones_portada(cfg), "el editor jefe no usa esa sección"

    # el redactor reparte las palabras solo entre las principales (las breves tienen su cupo)
    class BackendEco:
        def texto(self, sistema, mensaje, modelo, max_tokens):
            self.sistema = sistema
            return "texto", True
    eco = BackendEco()
    temas = [Tema(f"t{i}", "Internacional", 5, [0]) for i in range(4)] + breves
    agentes.redactar(eco, temas, agentes.construir_dossier(temas),
                     {**cfg, "palabras_max": 1000}, datetime(2026, 11, 25), "miércoles")
    assert "Con 4 noticias son como máximo 217" in eco.sistema  # (1000 - 60 - 70 de una breve) // 4
    assert "2–3 frases" in eco.sistema and "SIEMPRE" in eco.sistema, "breves con contexto"

    # las buenas noticias son extensión: no cambian el reparto de las principales
    buena = Tema("Vuelve el lince", "Buenas noticias", 3, [2], buena=True)
    agentes.redactar(eco, temas + [buena], "dossier", {**cfg, "palabras_max": 1000},
                     datetime(2026, 11, 25), "miércoles")
    assert "Con 4 noticias son como máximo 217" in eco.sistema
    assert "| BUENA NOTICIA" in agentes.construir_dossier([buena])
    cfg_extra = {**cfg, "buenas_noticias": {"activar": True, "seccion": "Buenas noticias"},
                 "secciones": cfg["secciones"] + ["Buenas noticias"]}
    assert agentes._secciones_portada(cfg_extra) == ["Internacional"]

    # el subeditor de buenas noticias ve todos los titulares (sin resumen) menos los de portada
    class BackendBuenas:
        def estructurado(self, sistema, mensaje, modelo, schema, nombre):
            self.mensaje = mensaje
            return {"temas": [{"titulo": "Vuelve el lince", "seccion": "X", "zona": "España",
                               "conflicto": False, "importancia": 3, "ids": [2]},
                              {"titulo": "Colada", "seccion": "X", "zona": "X", "conflicto": False,
                               "importancia": 5, "ids": [0]}]}  # id 0 ya está en portada
    bb = BackendBuenas()
    buenas = agentes.seleccionar_buenas(bb, articulos, portada, cfg_extra, datetime(2026, 11, 25))
    assert "[0]" not in bb.mensaje and "Resumen" not in bb.mensaje and "[2]" in bb.mensaje
    assert [(t.titulo, t.seccion, t.buena) for t in buenas] == \
        [("Vuelve el lince", "Buenas noticias", True)]
    assert "| BREVE" in agentes.construir_dossier(breves)


def test_juez(tmp_path):
    """Métricas deterministas + valoración validada; el histórico no duplica días."""
    from gaceta import juez
    from gaceta.modelos import Articulo
    a1 = Articulo(0, "BBC", "Reino Unido", "t", "r", "u", None, texto="x", completo=True)
    a2 = Articulo(1, "Naiz", "País Vasco", "t", "r", "u", None, texto="r", completo=False)
    temas = [Tema("A", "Internacional", 5, [0], articulos=[a1], seguimiento="novedad"),
             Tema("B", "Euskadi", 3, [1], articulos=[a2], breve=True)]
    m = juez.metricas(temas, "**A**. Una dos tres.\n*Fuentes: [BBC](u)*", titulares=700,
                      errores={"Medio Caído": "timeout"}, descartados=["COP31"],
                      auditoria={"problemas": [{}], "correcciones": [{"aplicada": True},
                                                                     {"aplicada": False}]})
    assert m["noticias"] == 1 and m["breves"] == 1 and m["texto_completo_pct"] == 50
    assert m["regiones_usadas"] == 2 and m["seguimientos"] == 1
    assert m["correcciones_aplicadas"] == 1 and m["fuentes_caidas"] == ["Medio Caído"]

    class BackendJuez:
        def __init__(self, puntos):
            self.puntos = puntos

        def estructurado(self, sistema, mensaje, modelo, schema, nombre):
            assert nombre == "registrar_evaluacion"
            return {"puntuaciones": self.puntos, "mejoras": ["a", "b", "c", "d"]}

    buenos = {"claridad": 4, "contexto": 3, "neutralidad": 4, "variedad": 2}
    ev = juez.evaluar(BackendJuez(buenos), "texto", CFG)
    assert ev["puntuaciones"] == buenos and len(ev["mejoras"]) == 3, "máximo 3 mejoras"
    assert juez.evaluar(BackendJuez({**buenos, "variedad": 9}), "texto", CFG) is None, "fuera de 1–5"
    # el juez recibe la línea editorial (sale del YAML): no castiga «España primero»
    linea = juez.linea_editorial({**CFG, "num_temas": 8, "minimo_por_seccion": {"España": 3}})
    assert "<linea_editorial>" in linea and "al menos 3" in linea and "8 noticias" in linea

    class BackendEspia(BackendJuez):
        def estructurado(self, sistema, *a):
            assert "<linea_editorial>" in sistema, "la línea editorial va en el prompt"
            return super().estructurado(sistema, *a)
    assert juez.evaluar(BackendEspia(buenos), "texto", CFG) is not None

    class BackendRoto:
        def estructurado(self, *a, **k):
            raise llm.ErrorLLM("límite agotado")
    assert juez.evaluar(BackendRoto(), "texto", CFG) is None

    entrega.guardar_evaluacion({"fecha": "2026-11-24", "metricas": m}, tmp_path, "2026-11-24")
    entrega.guardar_evaluacion({"fecha": "2026-11-25", "metricas": m}, tmp_path, "2026-11-25")
    entrega.guardar_evaluacion({"fecha": "2026-11-25", "metricas": {}}, tmp_path, "2026-11-25")
    lineas = [json.loads(l) for l in (tmp_path / "metricas.jsonl").read_text(encoding="utf-8")
              .splitlines()]
    assert [l["fecha"] for l in lineas] == ["2026-11-24", "2026-11-25"], "regenerar no duplica"
    assert lineas[1]["metricas"] == {} and (tmp_path / "2026-11-25.juez.json").exists()


def test_lector_prefiere_legibles():
    """Se eligen candidatos de regiones distintas y se quedan los que dan texto completo."""
    from gaceta.extractor import leer_articulos
    from gaceta.modelos import Articulo
    fuentes = [("Le Monde", "Francia"), ("France 24", "Francia"), ("BBC", "Reino Unido"),
               ("El País", "España"), ("DW", "Alemania"), ("ABC", "España")]
    articulos = [Articulo(i, f, r, f"Titular {i}", "Resumen corto", f"https://{i}.test/a", None)
                 for i, (f, r) in enumerate(fuentes)]
    tema = Tema("T", "Internacional", 5, [a.id for a in articulos])

    agentes.elegir_articulos([tema], articulos, 5)
    assert [a.fuente for a in tema.articulos] == ["Le Monde", "BBC", "El País", "DW", "France 24"], \
        "primero un medio por región; luego se completa con regiones repetidas"

    def get_con_muro(url, **_):
        if url.startswith(("https://0.", "https://3.")):  # Le Monde y El País: muro de pago
            raise requests_error
        return SimpleNamespace(text="<html><body><article><p>" + "Texto del artículo. " * 60 +
                                    "</p></article></body></html>", raise_for_status=lambda: None)

    requests_error = ConnectionError("402 Payment Required")
    with mock.patch("gaceta.extractor.requests.get", get_con_muro):
        leer_articulos(tema.articulos, {**CFG, "palabras_por_articulo": 600})
    agentes.quedarse_con_legibles([tema], 3)
    assert [a.fuente for a in tema.articulos] == ["BBC", "DW", "France 24"], \
        "los de muro de pago se apartan si hay alternativas con texto"
    assert all(a.completo for a in tema.articulos)

    # si no hay alternativas, se queda con el resumen (como antes): nunca un tema sin fuentes
    solo = Tema("S", "Internacional", 5, [0])
    agentes.elegir_articulos([solo], articulos, 5)
    with mock.patch("gaceta.extractor.requests.get", get_con_muro):
        leer_articulos(solo.articulos, CFG)
    agentes.quedarse_con_legibles([solo], 3)
    assert [a.fuente for a in solo.articulos] == ["Le Monde"] and solo.articulos[0].texto == "Resumen corto"


def test_corrector_neutralidad():
    """El LLM propone sustituciones; el código solo aplica las que pasan las comprobaciones."""
    texto = ("## Internacional\n"
             "**Washington estudia atacar a la cúpula iraní**. Lo hace para forzar el fin de la "
             "guerra, según NBC News. Hubo 3 reuniones. El régimen respondió con dureza.\n"
             "*Fuentes: [NBC](https://n.test/1)*")
    problemas = [{"tipo": "encuadre", "frase": "para forzar el fin", "sugerencia": "atribuir"}]

    class BackendCorrector:
        def estructurado(self, sistema, mensaje, modelo, schema, nombre):
            assert nombre == "registrar_correcciones" and "<problemas>" in mensaje
            return {"correcciones": [
                {"original": "Lo hace para forzar el fin de la guerra, según NBC News.",
                 "reemplazo": "Según NBC News, algunos funcionarios creen que así terminaría la guerra."},
                {"original": "El régimen respondió con dureza.", "reemplazo": ""},  # eliminar
                {"original": "Hubo 3 reuniones.", "reemplazo": "Hubo 5 reuniones."},  # cifra nueva
                {"original": "frase que no existe en el texto", "reemplazo": "x"},
                {"original": "*Fuentes: [NBC](https://n.test/1)*", "reemplazo": "nada"},
            ]}

    final, registro = agentes.corregir_neutralidad(BackendCorrector(), texto, problemas, CFG)
    assert "algunos funcionarios creen que así terminaría la guerra" in final
    assert "régimen" not in final and "reuniones. \n" not in final, "elimina la frase y su espacio"
    assert "Hubo 3 reuniones." in final, "no deja meter cifras nuevas"
    assert "*Fuentes: [NBC](https://n.test/1)*" in final, "no toca las fuentes"
    assert [r["aplicada"] for r in registro] == [True, True, False, False, False]

    # sin problemas no llama al LLM; si el LLM falla, el texto sale igual
    class BackendRoto:
        def estructurado(self, *a, **k):
            raise llm.ErrorLLM("límite agotado")
    assert agentes.corregir_neutralidad(BackendRoto(), texto, [], CFG) == (texto, [])
    assert agentes.corregir_neutralidad(BackendRoto(), texto, problemas, CFG) == (texto, [])


def test_reintentos_llm():
    """ConReintentos: reintenta lo pasajero con backoff y no insiste en lo permanente."""
    class BackendFallon:
        def __init__(self, errores):
            self.errores, self.llamadas = list(errores), 0

        def texto(self, *a):
            self.llamadas += 1
            if self.errores:
                raise self.errores.pop(0)
            return "ok", True

    esperas = []
    falla_dos = BackendFallon([llm.ErrorLLM("overloaded"), llm.ErrorLLM("respuesta rota")])
    r = llm.ConReintentos(falla_dos, reintentos=2, espera=20, dormir=esperas.append)
    assert r.texto("s", "m", "modelo", 10) == ("ok", True)
    assert falla_dos.llamadas == 3 and esperas == [20, 40], "backoff 20 s, 40 s"

    for permanente in (llm.ErrorLLM("Invalid API key", reintentable=False),
                       type("AuthenticationError", (Exception,), {})("clave mala")):
        b = BackendFallon([permanente])
        try:
            llm.ConReintentos(b, reintentos=2, dormir=esperas.append).texto("s", "m", "x", 10)
            raise AssertionError("debería haber fallado")
        except Exception as e:  # noqa: BLE001
            assert e is permanente and b.llamadas == 1, "lo permanente no se reintenta"

    # se agotan los reintentos: el error sube
    b = BackendFallon([llm.ErrorLLM("x")] * 3)
    try:
        llm.ConReintentos(b, reintentos=2, dormir=lambda s: None).texto("s", "m", "x", 10)
        raise AssertionError("debería haber fallado")
    except llm.ErrorLLM:
        assert b.llamadas == 3


def test_editor_plan_b():
    """Si el editor falla con todos los titulares, reintenta con menos por fuente."""
    from gaceta.modelos import Articulo
    articulos = [Articulo(i, f"Medio {i % 2}", "X", f"Titular {i}", "R", f"https://a.test/{i}", None)
                 for i in range(20)]

    class BackendEditor:
        def __init__(self):
            self.mensajes = []

        def estructurado(self, sistema, mensaje, modelo, schema, nombre):
            self.mensajes.append(mensaje)
            if len(self.mensajes) == 1:
                raise llm.ErrorLLM("prompt is too long", reintentable=False)
            return {"temas": [{"titulo": "T", "seccion": "Internacional", "importancia": 5,
                               "ids": [0, 2]}]}

    b = BackendEditor()
    temas = agentes.seleccionar_temas(b, articulos, {**CFG, "editor_rescate_por_fuente": 3},
                                      datetime(2026, 11, 25))
    assert len(b.mensajes) == 2 and b.mensajes[1].count("\n") + 1 == 6, "3 por fuente × 2 fuentes"
    assert [t.ids for t in temas] == [[0, 2]], "los ids originales siguen valiendo"


def test_backend_suscripcion():
    """Comprueba cómo se invoca `claude -p` sin ejecutarlo de verdad."""
    capturado = {}

    def falso_run(args, **kw):
        capturado.update(args=args, **kw)
        salida = {"type": "result", "subtype": "success", "is_error": False, "result": "{}",
                  "structured_output": {"neutral": True, "problemas": []}, "usage": {}}
        return SimpleNamespace(stdout=json.dumps(salida), stderr="", returncode=0)

    backend = llm.BackendSuscripcion(timeout=5)
    with mock.patch("gaceta.llm.subprocess.run", falso_run), \
         mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-falsa"}):
        datos = backend.estructurado("sistema", "DOSSIER LARGO", "claude-sonnet-5-5",
                                     agentes.SCHEMA_AUDITORIA, "registrar_auditoria")
    assert datos == {"neutral": True, "problemas": []}
    args = capturado["args"]
    assert capturado["input"] == "DOSSIER LARGO", "el mensaje va por stdin"
    assert "DOSSIER LARGO" not in args
    assert args[args.index("--model") + 1] == "claude-sonnet-5-5"
    assert args[args.index("--tools") + 1] == "", "sin herramientas"
    assert "ANTHROPIC_API_KEY" not in capturado["env"], "siempre por el plan Pro, nunca por la API"
    assert json.loads(args[args.index("--json-schema") + 1]) == agentes.SCHEMA_AUDITORIA
    assert Path(capturado["cwd"]).resolve() != Path(__file__).resolve().parent.parent, \
        "cwd temporal: así no se carga el CLAUDE.md del repo"

    # un error de la CLI se convierte en ErrorLLM con mensaje claro
    def run_error(args, **kw):
        salida = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                  "result": "Not logged in"}
        return SimpleNamespace(stdout=json.dumps(salida), stderr="", returncode=1)

    with mock.patch("gaceta.llm.subprocess.run", run_error):
        try:
            backend.texto("s", "m", "claude-opus-5-5", 100)
            raise AssertionError("debería haber fallado")
        except llm.ErrorLLM as e:
            assert "Not logged in" in str(e)
            assert e.reintentable is False, "sin sesión no se arregla reintentando"


def test_fotos():
    from gaceta import extractor, recolector
    from gaceta.modelos import Articulo
    # RSS: media:content y enclosure de imagen; se descartan http y logotipos
    rss = b"""<?xml version="1.0"?><rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
    <channel><title>t</title>
    <item><title>Con foto</title><link>https://m.es/1</link>
      <media:content url="https://m.es/foto1.jpg" medium="image"/></item>
    <item><title>Con enclosure</title><link>https://m.es/2</link>
      <enclosure url="https://m.es/foto2.jpg" type="image/jpeg" length="1"/></item>
    <item><title>Logo</title><link>https://m.es/3</link>
      <media:content url="https://m.es/logo.png" medium="image"/></item>
    <item><title>Http</title><link>https://m.es/4</link>
      <media:thumbnail url="http://m.es/foto4.jpg"/></item>
    </channel></rss>"""
    desde = datetime(2000, 1, 1, tzinfo=timezone.utc)
    items = recolector.parsear({"nombre": "M"}, rss, desde, 10)
    assert [i["imagen"] for i in items] == ["https://m.es/foto1.jpg", "https://m.es/foto2.jpg", "", ""]

    # extractor: si el RSS no traía foto, usa la og:image de la página
    pagina = ('<html><head><meta property="og:image" content="https://m.es/og.jpg"></head>'
              '<body><p>' + "palabra " * 200 + '</p></body></html>')
    a = Articulo(0, "M", "", "t", "r", "https://m.es/1", None)
    with mock.patch("gaceta.extractor.requests.get",
                    return_value=SimpleNamespace(text=pagina, raise_for_status=lambda: None)):
        extractor._extraer(a, 600, 5)
    assert a.imagen == "https://m.es/og.jpg"

    # extractor: la og:image (grande) gana a la miniatura del RSS, salvo si es «branded»
    a = Articulo(0, "M", "", "t", "r", "https://m.es/1", None, imagen="https://m.es/mini_120.jpg")
    with mock.patch("gaceta.extractor.requests.get",
                    return_value=SimpleNamespace(text=pagina, raise_for_status=lambda: None)):
        extractor._extraer(a, 600, 5)
    assert a.imagen == "https://m.es/og.jpg"
    marca = pagina.replace("https://m.es/og.jpg", "https://ichef.bbci.co.uk/ace/branded_news/1200/x.jpg")
    a = Articulo(0, "M", "", "t", "r", "https://m.es/1", None, imagen="https://m.es/rss.jpg")
    with mock.patch("gaceta.extractor.requests.get",
                    return_value=SimpleNamespace(text=marca, raise_for_status=lambda: None)):
        extractor._extraer(a, 600, 5)
    assert a.imagen == "https://m.es/rss.jpg"

    # miniaturas de la BBC (RSS) y The Guardian (API): se pide la versión grande
    amp = recolector.ampliar_imagen
    assert amp("https://ichef.bbci.co.uk/ace/standard/240/cpsprodpb/a/b.jpg") == \
        "https://ichef.bbci.co.uk/ace/standard/976/cpsprodpb/a/b.jpg"
    assert amp("https://ichef.bbci.co.uk/ace/ws/240/cpsprodpb/a/b.png") == \
        "https://ichef.bbci.co.uk/ace/ws/976/cpsprodpb/a/b.png"
    assert amp("https://media.guim.co.uk/abc/0_0_100_80/500.jpg") == \
        "https://media.guim.co.uk/abc/0_0_100_80/1000.jpg"
    assert amp("https://m.es/foto1.jpg") == "https://m.es/foto1.jpg"

    # maqueta: foto bajo el titular, con crédito; nada en las secciones sin foto ni sin imagen
    md = ("# G — hoy\n\n## Europa\n\n**Uno**. Texto.\n*Fuentes: [M](https://m.es/1)*\n\n"
          "**Dos**. Texto.\n*Fuentes: [N](https://n.es/9)*\n\n"
          "## Euskadi\n\n**Tres**. Texto.\n*Fuentes: [M](https://m.es/1)*")
    fotos = {"https://m.es/1": ("https://m.es/og.jpg", "M")}
    pagina = entrega.a_html(md, "G", ["Europa", "Euskadi"], fotos=fotos, sin_foto={"Euskadi"})
    assert pagina.count('class="foto"') == 1 and 'src="https://m.es/og.jpg"' in pagina
    assert "Foto: M" in pagina
    assert 'class="foto"' not in entrega.a_html(md, "G", ["Europa", "Euskadi"])


def test_audio(tmp_path):
    """Texto para el oído sin fuentes ni URLs; un fallo de edge-tts no tumba nada; el MP3 va
    adjunto al correo (multipart/mixed) y, si pesa demasiado, el correo sale sin él."""
    from gaceta import audio

    md = ("# Gaceta — jueves 26\n\n> **En tres frases:** Pasa algo.\n\n## Europa\n\n"
          "**Titular uno**. Texto con [enlace](https://x.es) y https://y.es suelta.\n"
          "*Fuentes: [M](https://m.es/1)*\n\n---\n\nFuentes no disponibles: Z")
    texto = audio.texto_para_audio(md)
    assert texto.startswith("Gaceta. jueves 26.")
    assert "En tres frases: Pasa algo." in texto and "\n\nEuropa.\n\n" in texto
    assert "Titular uno. Texto con enlace y suelta." in texto
    assert "http" not in texto and "*" not in texto and "Fuentes" not in texto

    # trozos para turnar voces: cabecera + resumen, y luego uno por noticia con su sección
    md2 = md.replace("*Fuentes: [M](https://m.es/1)*", "*Fuentes: [M](https://m.es/1)*\n\n"
                     "**Titular dos**. Más.\n\n## Euskadi\n\n**Breve**. Corta.")
    assert audio.segmentos(md2) == [
        "Gaceta. jueves 26.\n\nEn tres frases: Pasa algo.",
        "Europa.\n\nTitular uno. Texto con enlace y suelta.",
        "Titular dos. Más.",
        "Euskadi.\n\nBreve. Corta.",
    ]

    # sintetizar alterna las voces 1 a 1 y pega los trozos en un solo archivo
    usadas = []

    class Falso:
        def __init__(self, texto, voz, rate):
            usadas.append(voz)

        async def stream(self):
            yield {"type": "audio", "data": b"mp3"}
            yield {"type": "WordBoundary"}

    with mock.patch.dict(sys.modules, {"edge_tts": SimpleNamespace(Communicate=Falso)}):
        audio.sintetizar(["a", "b", "c"], tmp_path / "v.mp3", ["E", "A"], "+0%")
    assert usadas == ["E", "A", "E"] and (tmp_path / "v.mp3").read_bytes() == b"mp3" * 3

    def falso(trozos, ruta, voces, velocidad):
        ruta.parent.mkdir(parents=True, exist_ok=True)
        ruta.write_bytes(b"ID3" + b"0" * 100)

    sin_clave = mock.patch.dict("os.environ", {"GOOGLE_TTS_API_KEY": ""})
    with sin_clave, mock.patch("gaceta.audio.sintetizar", falso):
        ruta = audio.generar_audio(md, tmp_path / "audio", "2026-11-26", {})
    assert ruta is not None and ruta.name == "2026-11-26.mp3"
    with sin_clave, mock.patch("gaceta.audio.sintetizar", side_effect=OSError("sin red")):
        assert audio.generar_audio(md, tmp_path / "otro", "2026-11-26", {}) is None

    # Google Chirp 3 HD: clave en cabecera (nunca en la URL), voces turnadas, textos largos
    # partidos entre frases (≤ 4.500 bytes por petición)
    largo = " ".join(["Una frase de prueba bastante larga para llenar."] * 200)
    piezas = audio._partir(largo)
    assert len(piezas) > 1 and all(len(p.encode()) <= 4500 for p in piezas)
    assert " ".join(piezas) == largo
    import base64
    peticiones = []

    def post(url, json, headers, timeout):
        peticiones.append((url, json, headers))
        return SimpleNamespace(status_code=200, text="",
                               json=lambda: {"audioContent": base64.b64encode(b"g").decode()})

    with mock.patch.dict("os.environ", {"GOOGLE_TTS_API_KEY": "CLAVE"}), \
            mock.patch("gaceta.audio.requests.post", post):
        ruta = audio.generar_audio(md2, tmp_path / "g", "2026-11-26", {})
    assert ruta.read_bytes() == b"g" * 4
    assert all("CLAVE" not in u and h["X-Goog-Api-Key"] == "CLAVE" for u, _, h in peticiones)
    assert [j["voice"]["name"] for _, j, _ in peticiones] == [
        "es-ES-Chirp3-HD-Aoede", "es-ES-Chirp3-HD-Charon"] * 2
    assert "speakingRate" not in peticiones[0][1]["audioConfig"]

    # un 503 pasajero se reintenta (con espera) y el audio sigue siendo de Google
    respuestas = iter([503, 200, 200, 200, 200])
    esperas = []

    def post_503(url, json, headers, timeout):
        codigo = next(respuestas)
        return SimpleNamespace(status_code=codigo, text="UNAVAILABLE",
                               json=lambda: {"audioContent": base64.b64encode(b"g").decode()})

    with mock.patch.dict("os.environ", {"GOOGLE_TTS_API_KEY": "CLAVE"}), \
            mock.patch("gaceta.audio.requests.post", post_503), \
            mock.patch("gaceta.audio.time.sleep", esperas.append):
        ruta = audio.generar_audio(md2, tmp_path / "g503", "2026-11-26", {})
    assert ruta.read_bytes() == b"g" * 4 and esperas == [5.0]

    # si Google falla (cuota, clave mal), se rehace entero con edge-tts; un 403 no se reintenta
    llamadas_mal = []

    def post_mal(url, json, headers, timeout):
        llamadas_mal.append(1)
        return SimpleNamespace(status_code=403, text="denegado")

    with mock.patch.dict("os.environ", {"GOOGLE_TTS_API_KEY": "CLAVE"}), \
            mock.patch("gaceta.audio.requests.post", post_mal), \
            mock.patch("gaceta.audio.time.sleep", esperas.append), \
            mock.patch("gaceta.audio.sintetizar", falso):
        ruta = audio.generar_audio(md2, tmp_path / "r", "2026-11-26", {})
    assert ruta is not None and ruta.read_bytes().startswith(b"ID3")
    assert len(llamadas_mal) == 1 and esperas == [5.0]

    msg = entrega.mensaje_email("Asunto", "a@x.es", "b@x.es", md, "<p>hola</p>", ruta)
    assert msg.get_content_type() == "multipart/mixed"
    adjuntos = [p for p in msg.walk() if p.get_content_type() == "audio/mpeg"]
    assert len(adjuntos) == 1 and adjuntos[0].get_filename() == "2026-11-26.mp3"
    sin = entrega.mensaje_email("Asunto", "a@x.es", "b@x.es", md, "<p>hola</p>", ruta, max_mb=0)
    assert sin.get_content_type() == "multipart/alternative"
    assert entrega.mensaje_email("A", "a", "b", md, "h").get_content_type() == "multipart/alternative"


def test_ventana_por_fuente():
    """Una fuente con su propia `ventana_horas` (revistas que publican poco) acepta noticias
    más antiguas que la ventana global; las demás siguen con la global."""
    from datetime import timedelta
    from gaceta.recolector import desde_para, parsear
    ahora = datetime.now(timezone.utc)
    hace_2_dias = format_datetime(ahora - timedelta(hours=48))
    rss = (f'<rss version="2.0"><channel><item><title>Un hallazgo</title>'
           f'<link>https://revista.org/a</link><pubDate>{hace_2_dias}</pubDate></item>'
           f'</channel></rss>').encode()
    cfg = {"ventana_horas": 26}
    diaria, revista = {"nombre": "Diario"}, {"nombre": "Revista", "ventana_horas": 72}
    assert parsear(diaria, rss, desde_para(diaria, cfg, ahora), 10) == []
    assert len(parsear(revista, rss, desde_para(revista, cfg, ahora), 10)) == 1


def test_etiquetas_ideologicas():
    """«Extrema derecha» es contexto, no sesgo: la regla va en los cinco prompts que juzgan o
    escriben neutralidad, y el código rechaza cualquier corrección que quite la etiqueta."""
    from gaceta import juez
    for prompt in (agentes.PROMPT_ANALISTA_SESGO, agentes.PROMPT_REDACTOR,
                   agentes.PROMPT_GUARDARRAIL, agentes.PROMPT_CORRECTOR, juez.PROMPT_JUEZ):
        assert agentes.REGLA_ETIQUETAS in prompt
    texto = ("**Titular**. Si Vox, partido de extrema derecha contrario a la inmigración "
             "irregular, entra en el Gobierno, será la primera vez.\n*Fuentes: [A](https://a.test)*")
    original = "Si Vox, partido de extrema derecha contrario a la inmigración irregular, entra"
    motivo = agentes._motivo_rechazo(texto, original,
                                     "Si Vox, partido contrario a la inmigración irregular, entra")
    assert motivo and "etiqueta" in motivo
    assert agentes._motivo_rechazo(texto, original, original.replace(
        "extrema derecha", "ultraderecha")) is None, "cambiar una etiqueta por otra sí vale"


def test_siglas_y_atribucion_vaga():
    """El código detecta siglas sin explicar (el verificador las recibe en la misma llamada) y
    el corrector no puede atribuir a «las fuentes» sin decir a quién."""
    texto = ("# G\n> **En tres frases:** La UDEF investiga.\n## España\n"
             "**La UDEF registra la sede**. La UDEF investiga a la aerolínea. Según DW, el "
             "sindicato ELA protesta; la OTAN y el PP callan. La CNMV (Comisión Nacional del "
             "Mercado de Valores) vigila. El tráfico se cortó en la AP-636 y Z.AI se retrasa. "
             "Lo apoya el PSE-EE, la rama vasca del PSOE.\n*Fuentes: [EFE](https://e.test)*")
    sig = agentes.siglas_sin_explicar(texto, ["OTAN", "PP", "PSOE", "DW"])
    assert sig == ["UDEF"], sig

    class Eco:
        def __init__(self): self.mensaje = ""
        def texto(self, sistema, mensaje, modelo, max_tokens):
            self.mensaje = mensaje
            return mensaje.split("<borrador>\n")[1].split("\n</borrador>")[0], True
    eco = Eco()
    agentes.verificar(eco, texto, "dossier", {**CFG, "siglas_conocidas": ["OTAN", "PP", "PSOE"]})
    assert "<siglas>" in eco.mensaje and "UDEF" in eco.mensaje
    assert "NADA DADO POR SABIDO" in agentes.PROMPT_VERIFICADOR

    frase = ("**T**. Los inversores ven en Trabuco una garantía de disciplina fiscal.\n"
             "*Fuentes: [Clarín](https://c.test)*")
    original = "Los inversores ven en Trabuco una garantía de disciplina fiscal."
    motivo = agentes._motivo_rechazo(frase, original, "Según las fuentes citadas, " + original)
    assert motivo and "vaga" in motivo
    assert agentes._motivo_rechazo(frase, original, "Según Clarín, " + original) is None


def test_breves_un_hecho_cada_una():
    """Dos breves con los mismos titulares son el mismo hecho: solo queda la primera. Y los
    titulares que ya usa la portada ni se ofrecen al subeditor."""
    from gaceta.modelos import Articulo
    arts = [Articulo(id=i, fuente="El Correo", region="País Vasco", titulo=f"Titular {i}",
                     resumen="", url=f"https://c.test/{i}", fecha=None) for i in range(4)]
    portada = [Tema("Elecciones", "España", 5, [0])]
    vistos = {}

    class BackendBreves:
        def estructurado(self, sistema, mensaje, modelo, schema, nombre):
            vistos["lista"] = mensaje
            return {"temas": [
                {"titulo": "Bildu, el más votado", "seccion": "Euskadi", "importancia": 3,
                 "ids": [1, 2], "zona": "España", "conflicto": False},
                {"titulo": "El PNV cae", "seccion": "Euskadi", "importancia": 2,
                 "ids": [2], "zona": "España", "conflicto": False},
                {"titulo": "Obras en Bilbao", "seccion": "Euskadi", "importancia": 1,
                 "ids": [3], "zona": "España", "conflicto": False}]}
    cfg = {**CFG, "breves": {"seccion": "Euskadi", "regiones": ["País Vasco"], "num": 3}}
    breves = agentes.seleccionar_breves(BackendBreves(), arts, portada, cfg,
                                        datetime(2026, 11, 30))
    assert [b.titulo for b in breves] == ["Bildu, el más votado", "Obras en Bilbao"]
    assert "[0]" not in vistos["lista"], "lo de portada no se le ofrece"
    assert "COMO MUCHO DOS" in agentes.PROMPT_EDITOR and "NI otro ángulo" in agentes.PROMPT_BREVES


def test_mantenimiento():
    """Noticias largas señaladas al verificador, medios de pago al final de la cola,
    recordatorios con fecha y versión en el log."""
    from gaceta import __main__ as principal
    from gaceta.modelos import Articulo
    # 1. el código dice al verificador QUÉ noticias se pasan (las buenas noticias no cuentan)
    larga = "**Larga**. " + "palabra " * 200
    texto = (f"# G\n## España\n{larga}\n*Fuentes: x*\n**Corta**. Bien.\n"
             f"## Buenas noticias\n**Buena**. {'feliz ' * 200}\n")
    assert agentes.noticias_largas(texto, 150, ("Buenas noticias",)) == [("Larga", 201)]

    class Eco:
        mensaje = ""
        def texto(self, sistema, mensaje, modelo, max_tokens):
            Eco.mensaje = mensaje
            return mensaje.split("<borrador>\n")[1].split("\n</borrador>")[0], True
    agentes.verificar(Eco(), texto, "dossier", {**CFG, "siglas_conocidas": []},
                      limite=100, por_noticia=150)
    assert "<noticias_largas>" in Eco.mensaje and "«Larga»: 201" in Eco.mensaje

    # 2. los de pago, al final: con 2 huecos entran los dos abiertos
    arts = [Articulo(id=i, fuente=f, region=f"R{i}", titulo="t", resumen="", url=u, fecha=None)
            for i, (f, u) in enumerate([("El País", "https://elpais.com/a"),
                                        ("El Mundo", "https://www.elmundo.es/b"),
                                        ("Le Monde", "https://www.lemonde.fr/c"),
                                        ("ABC", "https://www.abc.es/d")])]
    tema = Tema("T", "España", 5, [0, 1, 2, 3])
    agentes.elegir_articulos([tema], arts, 2, ["elpais.com", "lemonde.fr"])
    assert [a.fuente for a in tema.articulos] == ["El Mundo", "ABC"]

    # 3. recordatorios: solo desde su fecha
    cfg = {"recordatorios": [{"desde": "2027-02-10", "texto": "Google caduca"}]}
    assert principal.recordatorios(cfg, datetime(2027, 2, 9)) == []
    assert principal.recordatorios(cfg, datetime(2027, 2, 10)) == ["Google caduca"]
    assert principal.version()


if __name__ == "__main__":
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        test_flujo_completo(Path(d))
    test_guardian_reintentos_y_cabeceras()
    test_fallos_no_tumban_la_gaceta()
    test_longitud_redactor()
    test_verificador_recorta()
    with tempfile.TemporaryDirectory() as d:
        test_archivista(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_anti_repeticion(Path(d))
    test_tope_por_zona()
    test_equilibrio_secciones()
    test_breves_euskadi()
    with tempfile.TemporaryDirectory() as d:
        test_juez(Path(d))
    test_lector_prefiere_legibles()
    test_corrector_neutralidad()
    with tempfile.TemporaryDirectory() as d:
        test_audio(Path(d))
    test_reintentos_llm()
    test_editor_plan_b()
    test_backend_suscripcion()
    test_fotos()
    test_ventana_por_fuente()
    test_etiquetas_ideologicas()
    test_siglas_y_atribucion_vaga()
    test_breves_un_hecho_cada_una()
    test_mantenimiento()
    print("OK")

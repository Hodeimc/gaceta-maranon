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

        html = entrega.a_html(final, "t")
        ruta = entrega.guardar(final, html, tmp_path, "2026-11-23")
        assert ruta.exists() and "<h2>Internacional</h2>" in ruta.read_text(encoding="utf-8")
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
    assert "unas 70 palabras por noticia" in backend.sistema  # (760 - 60) // 10


def test_backend_suscripcion():
    """Comprueba cómo se invoca `claude -p` sin ejecutarlo de verdad."""
    capturado = {}

    def falso_run(args, **kw):
        capturado.update(args=args, **kw)
        salida = {"type": "result", "subtype": "success", "is_error": False, "result": "{}",
                  "structured_output": {"neutral": True, "problemas": []}, "usage": {}}
        return SimpleNamespace(stdout=json.dumps(salida), stderr="", returncode=0)

    backend = llm.BackendSuscripcion(timeout=5)
    with mock.patch("gaceta.llm.subprocess.run", falso_run):
        datos = backend.estructurado("sistema", "DOSSIER LARGO", "claude-sonnet-5-5",
                                     agentes.SCHEMA_AUDITORIA, "registrar_auditoria")
    assert datos == {"neutral": True, "problemas": []}
    args = capturado["args"]
    assert capturado["input"] == "DOSSIER LARGO", "el mensaje va por stdin"
    assert "DOSSIER LARGO" not in args
    assert args[args.index("--model") + 1] == "claude-sonnet-5-5"
    assert args[args.index("--tools") + 1] == "", "sin herramientas"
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


if __name__ == "__main__":
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        test_flujo_completo(Path(d))
    test_guardian_reintentos_y_cabeceras()
    test_fallos_no_tumban_la_gaceta()
    test_longitud_redactor()
    test_backend_suscripcion()
    print("OK")

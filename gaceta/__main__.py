"""Orquestador de la Gaceta Marañón.

Uso:
  python -m gaceta                   # edición de hoy (recoge, selecciona, analiza sesgo, redacta,
                                     # verifica, audita neutralidad, envía)
  python -m gaceta --sin-envio       # genera y guarda, pero no envía
  python -m gaceta --solo-recoger    # solo descarga feeds y muestra estadísticas (sin coste de API)
  python -m gaceta check-feeds       # comprueba qué fuentes responden
  python -m gaceta audio             # MP3 de la edición ya guardada de hoy (o --fecha), sin LLM
  python -m gaceta reenviar          # vuelve a mandar por correo la edición guardada + audio, sin LLM
  python -m gaceta --franja 7-24     # solo ejecuta si en Madrid son entre las 7 y las 24 y aún
                                     # no hay edición de hoy (pensado para GitHub Actions)
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv

from . import agentes, audio, entrega, juez, llm, repeticiones
from .dedup import deduplicar
from .extractor import leer_articulos
from .recolector import descargar_feed, parsear, recolectar

RAIZ = Path(__file__).resolve().parent.parent
log = logging.getLogger("gaceta")

DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
         "septiembre", "octubre", "noviembre", "diciembre"]


def fecha_larga(d: datetime) -> str:
    return f"{DIAS[d.weekday()]} {d.day} de {MESES[d.month - 1]} de {d.year}"


def version() -> str:
    """Commit con el que se ejecuta: así el log dice si producción va con lo último
    (30/11/2026: los cambios del 27/11 estuvieron 3 días sin subir y nadie lo vio)."""
    if os.environ.get("GITHUB_SHA"):
        return os.environ["GITHUB_SHA"][:7]
    try:
        import subprocess
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=RAIZ,
                           capture_output=True, text=True, timeout=5)
        return r.stdout.strip() or "desconocida"
    except Exception:  # noqa: BLE001 — solo es informativo
        return "desconocida"


def recordatorios(cfg: dict, hoy: datetime) -> list[str]:
    """Textos de `recordatorios:` cuya fecha `desde` ya ha llegado (caducidad de un token, fin
    de una prueba gratuita…). Van al log y al pie de la gaceta, que es lo que Hodei sí lee."""
    avisos = []
    for r in cfg.get("recordatorios") or []:
        if str(r.get("desde", "9999")) <= hoy.strftime("%Y-%m-%d"):
            avisos.append(str(r.get("texto", "")))
            log.warning("Recordatorio: %s", avisos[-1])
    return avisos


def check_feeds(cfg: dict) -> int:
    from .recolector import desde_para
    malos = 0
    for f in cfg["fuentes"]:
        fuente, contenido, error = descargar_feed(f, cfg["timeout_segundos"],
                                                  cfg.get("reintentos_feed", 2))
        if error:
            malos += 1
            print(f"  ✗ {f['nombre']:<18} {error[:80]}")
        else:
            n = len(parsear(fuente, contenido, desde_para(fuente, cfg), 999))
            horas = fuente.get("ventana_horas", cfg["ventana_horas"])
            print(f"  {'✓' if n else '!'} {f['nombre']:<18} {n} noticias en {horas} h")
    return 1 if malos else 0


def main() -> int:
    p = argparse.ArgumentParser(prog="gaceta")
    p.add_argument("comando", nargs="?", default="run", choices=["run", "check-feeds", "audio", "reenviar"])
    p.add_argument("--config", default=str(RAIZ / "config.yaml"))
    p.add_argument("--sin-envio", action="store_true")
    p.add_argument("--solo-recoger", action="store_true")
    p.add_argument("--franja", help="p. ej. 7-10: solo ejecuta en esa franja horaria local")
    p.add_argument("--forzar", action="store_true", help="regenera aunque ya exista la de hoy")
    p.add_argument("--fecha", help="AAAA-MM-DD: genera la edición como si fuera ese día (para "
                                   "probar la memoria contra la edición real de hoy, p. ej. "
                                   "con la fecha de mañana). Las noticias son las de ahora.")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    load_dotenv(RAIZ / ".env")
    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))

    if args.comando == "check-feeds":
        return check_feeds(cfg)

    hoy = datetime.now(ZoneInfo(cfg["zona_horaria"]))
    if args.fecha:  # solo para pruebas: cambia el día, no la hora (la franja sigue siendo la real)
        d = datetime.strptime(args.fecha, "%Y-%m-%d")
        hoy = hoy.replace(year=d.year, month=d.month, day=d.day)
    fecha_iso = hoy.strftime("%Y-%m-%d")
    carpeta = RAIZ / "archivo"

    if args.comando == "audio":  # rehace el MP3 de una edición guardada: gratis, sin LLM
        md = carpeta / f"{fecha_iso}.md"
        if not md.exists():
            log.error("No existe %s", md)
            return 1
        ruta = audio.generar_audio(md.read_text(encoding="utf-8"), RAIZ / "audio", fecha_iso,
                                   cfg.get("audio") or {})
        return 0 if ruta else 1

    if args.comando == "reenviar":  # manda otra vez la edición guardada (y su audio): sin LLM
        md, pagina = carpeta / f"{fecha_iso}.md", carpeta / f"{fecha_iso}.html"
        if not (md.exists() and pagina.exists()):
            log.error("No existe la edición de %s en %s", fecha_iso, carpeta)
            return 1
        texto = md.read_text(encoding="utf-8")
        cfg_audio = cfg.get("audio") or {}
        mp3 = (audio.generar_audio(texto, RAIZ / "audio", fecha_iso, cfg_audio)
               if cfg_audio.get("activar") else None)
        # aquí sí dejamos que falle con código 1: es un envío pedido a mano y hay que enterarse
        entrega.enviar_email(f"{cfg['nombre']} — {fecha_larga(hoy)}", texto,
                             pagina.read_text(encoding="utf-8"), adjunto=mp3,
                             max_mb=cfg_audio.get("max_mb", 20))
        return 0

    if args.franja:
        ini, fin = map(int, args.franja.split("-"))
        if not ini <= hoy.hour < fin:
            log.info("Fuera de franja (%02d:%02d en %s). Nada que hacer.",
                     hoy.hour, hoy.minute, cfg["zona_horaria"])
            return 0
    if (carpeta / f"{fecha_iso}.md").exists() and not args.forzar:
        log.info("La edición de %s ya existe. Usa --forzar para regenerarla.", fecha_iso)
        return 0

    log.info("Versión %s · %s temas · %s–%s palabras · ventana %s h · backend %s",
             version(), cfg.get("num_temas"), cfg.get("palabras_min"), cfg.get("palabras_max"),
             cfg.get("ventana_horas"), cfg.get("backend"))

    # 1. Recolectar + deduplicar
    articulos, errores = recolectar(cfg)
    articulos = deduplicar(articulos)
    log.info("Total tras deduplicar: %d titulares (%d fuentes fallaron)", len(articulos), len(errores))
    if args.solo_recoger:
        return 0
    if len(articulos) < 20:
        log.error("Demasiado pocas noticias (%d): revisa las fuentes.", len(articulos))
        return 1

    backend = llm.crear_backend(cfg)  # "suscripcion" (claude -p) o "api" (SDK)

    # 2. Editor jefe → 2b. Archivista → 3. Lector → 3b. Analista de sesgo → 4. Redactor → 5. Verificador
    #    → 5b. Guardarraíl de neutralidad
    # 2b. Archivista: el editor elige unos cuantos de reserva y el archivista quita los temas
    #     ya publicados en los últimos días sin novedad (y marca los seguimientos)
    memoria = cfg.get("memoria", False)
    temas = agentes.seleccionar_temas(backend, articulos, cfg, hoy,
                                      reserva=cfg.get("temas_reserva", 4))
    descartados: list[str] = []
    anterior, previos, publicado = None, [], []
    if memoria:
        dias = cfg.get("memoria_dias", 3)
        publicado = entrega.ya_publicado(carpeta, fecha_iso, dias)  # resúmenes y titulares
        anterior = entrega.edicion_anterior(carpeta, fecha_iso, dias)
        previos = entrega.titulares_previos(carpeta, fecha_iso, dias,
                                            excluir=anterior[0] if anterior else None)
        # sin recortar aún: quien elige los num_temas finales es el equilibrio de secciones
        temas, descartados = agentes.filtrar_repetidos(backend, temas, articulos, anterior,
                                                       cfg, previos, limite=len(temas))
    # 2d. Variedad: mínimos por sección y tope por sección, con los candidatos que quedan
    temas = agentes.equilibrar_secciones(temas, cfg["num_temas"],
                                         cfg.get("minimo_por_seccion", {}),
                                         cfg.get("max_temas_por_seccion", cfg["num_temas"]),
                                         cfg.get("max_temas_conflicto"))
    # 2c. Breves locales (Euskadi): su propio editor y también pasan por el archivista
    conf_breves = cfg.get("breves") or {}
    if conf_breves.get("activar"):
        reserva = 2 if memoria else 0
        breves = agentes.seleccionar_breves(backend, articulos, temas, cfg, hoy, reserva)
        if memoria and breves:
            breves, desc_breves = agentes.filtrar_repetidos(
                backend, breves, articulos, anterior, cfg, previos, limite=conf_breves.get("num", 3))
            descartados += desc_breves
        temas += breves[:conf_breves.get("num", 3)]
    # 2e. Buenas noticias: extensión al final (su propio subeditor, también con archivista)
    conf_buenas = cfg.get("buenas_noticias") or {}
    if conf_buenas.get("activar"):
        n_buenas = conf_buenas.get("num", 2)
        buenas = agentes.seleccionar_buenas(backend, articulos, temas, cfg, hoy,
                                            reserva=2 if memoria else 0)
        if memoria and buenas:
            buenas, desc_buenas = agentes.filtrar_repetidos(
                backend, buenas, articulos, anterior, cfg, previos, limite=n_buenas)
            descartados += desc_buenas
        temas += buenas[:n_buenas]
    # 3. Lector: se leen más candidatos de los necesarios y se quedan los que dan texto completo
    agentes.elegir_articulos(temas, articulos, cfg.get("candidatos_por_tema",
                                                       cfg["articulos_por_tema"]),
                             cfg.get("dominios_de_pago", []))
    leer_articulos([a for t in temas for a in t.articulos], cfg)
    agentes.quedarse_con_legibles(temas, cfg["articulos_por_tema"])
    dossier = agentes.construir_dossier(temas)
    if cfg.get("analizar_sesgo", False):
        agentes.analizar_sesgo(backend, temas, dossier, cfg)
    borrador = agentes.redactar(backend, temas, dossier, cfg, hoy, fecha_larga(hoy), publicado)
    por_noticia, limite = agentes.presupuesto(temas, cfg)
    final = (agentes.verificar(backend, borrador, dossier, cfg, limite, por_noticia)
             if cfg.get("verificar") else borrador)
    auditoria = {"neutral": None, "problemas": []}
    if cfg.get("guardarrail_neutralidad", False):
        auditoria = agentes.auditar_neutralidad(backend, final, cfg)
        # 5c. Corrector: aplica (validadas) las sugerencias del guardarraíl, que no reescribe
        if cfg.get("corregir_neutralidad", False) and auditoria["problemas"]:
            final, auditoria["correcciones"] = agentes.corregir_neutralidad(
                backend, final, auditoria["problemas"], cfg)
    # 5d. Anti-repetición: el resumen y los titulares no pueden repetir lo ya publicado
    #     (va al final para que ninguna etapa posterior lo reintroduzca)
    if publicado:
        final, auditoria["repeticiones"] = repeticiones.evitar_repeticiones(
            backend, final, publicado, cfg)
    if errores:
        final += "\n\n---\n*Fuentes no disponibles hoy: " + ", ".join(errores) + ".*"
    avisos = recordatorios(cfg, hoy)
    if avisos:  # en el pie, tras «---»: el audio no lo lee
        final += ("" if errores else "\n\n---") + "".join(f"\n\n*Aviso: {a}*" for a in avisos)

    # 6. Guardar y enviar
    titulo = f"{cfg['nombre']} — {fecha_larga(hoy)}"
    # Fotos: la del medio enlazado en *Fuentes* (la trae el RSS o la página); sin LLM
    img = cfg.get("imagenes") or {}
    fotos = ({a.url: (a.imagen, a.fuente) for t in temas for a in t.articulos if a.imagen}
             if img.get("activar") else None)
    html = entrega.a_html(final, titulo, cfg["secciones"],
                          medios=len(cfg["fuentes"]) - len(errores), fotos=fotos,
                          sin_foto=set(img.get("secciones_sin_foto", [])))
    if fotos is not None:
        log.info("Fotos: %d noticias con foto", html.count('class="foto"'))
    ruta = entrega.guardar(final, html, carpeta, fecha_iso)
    log.info("Edición guardada en %s", ruta)
    if cfg.get("analizar_sesgo") or cfg.get("guardarrail_neutralidad"):
        log.info("Informe de sesgo en %s", entrega.guardar_sesgo(temas, auditoria, carpeta, fecha_iso))

    # 6b. Audio (sin LLM): también con --sin-envio, para poder escucharlo en local
    mp3 = None
    if (cfg.get("audio") or {}).get("activar"):
        mp3 = audio.generar_audio(final, RAIZ / "audio", fecha_iso, cfg["audio"])

    if not args.sin_envio:
        e = cfg.get("entrega", {})
        # Un envío fallido (contraseña mal, servidor caído) nunca tumba la gaceta: ya está
        # guardada en archivo/ y el workflow tiene que poder hacer commit después.
        if e.get("email"):
            if not os.environ.get("SMTP_HOST"):
                log.warning("Email activado en config.yaml pero falta SMTP_HOST: no se envía")
            else:
                try:
                    entrega.enviar_email(titulo, final, html, adjunto=mp3,
                                         max_mb=(cfg.get("audio") or {}).get("max_mb", 20))
                except Exception as exc:  # noqa: BLE001 — cualquier fallo de envío se registra
                    log.error("No se pudo enviar el email: %s", exc)
        if e.get("telegram") and os.environ.get("TELEGRAM_BOT_TOKEN"):
            try:
                entrega.enviar_telegram(final)
            except Exception as exc:  # noqa: BLE001
                log.error("No se pudo enviar por Telegram: %s", exc)

    # 7. Juez: mide la edición DESPUÉS de enviarla (no la cambia ni retrasa la entrega)
    if cfg.get("juez", False):
        informe = {"fecha": fecha_iso,
                   "metricas": juez.metricas(temas, final, titulares=len(articulos),
                                             errores=errores, descartados=descartados,
                                             auditoria=auditoria,
                                             siglas_conocidas=agentes.siglas_conocidas(cfg)),
                   "evaluacion": juez.evaluar(backend, final, cfg)}
        log.info("Informe del juez en %s", entrega.guardar_evaluacion(informe, carpeta, fecha_iso))
    return 0


if __name__ == "__main__":
    sys.exit(main())

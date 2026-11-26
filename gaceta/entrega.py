"""Agente 6 — Repartidor: guarda la edición y la envía por email y/o Telegram."""
from __future__ import annotations

import html
import json
import logging
import os
import re
import smtplib
from datetime import date
from email.mime.audio import MIMEAudio
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import markdown
import requests

log = logging.getLogger(__name__)

# ─────────────── Maquetación HTML (archivo/ y email) ───────────────
# CSS pensado para clientes de correo: sin grid/flex, solo selectores de clase (Gmail descarta
# el <style> entero si encuentra algo que no entiende).
# Letra: Atkinson Hyperlegible Next (Braille Institute), diseñada para que cada letra se distinga
# a la primera (l/I/1, O/0, rn/m), con formas abiertas y ojo grande: leer cansa menos. Una sola
# familia para todo. La cargan Apple Mail y los navegadores; Gmail no carga fuentes web y usa
# Verdana, también pensada para pantalla. El modo oscuro: Apple Mail y navegadores; Gmail lo ignora.
FUENTE_WEB = ("https://fonts.googleapis.com/css2?family=Atkinson+Hyperlegible+Next:"
              "ital,wght@0,400;0,700;1,400&display=swap")
LETRA = "'Atkinson Hyperlegible Next',Verdana,'Segoe UI',Arial,sans-serif"
CSS = """
body{margin:0;padding:0;background:#efe9dc;color:#14120f;
font-family:%LETRA%;font-size:18px;line-height:1.65}
.hoja{max-width:680px;margin:0 auto;background:#fffdf8;padding:28px 32px 36px;
border-left:1px solid #e2dccd;border-right:1px solid #e2dccd}
.cabecera{text-align:center;border-bottom:4px double #1c1a17;padding-bottom:10px}
.lema{font-family:%LETRA%;font-size:11px;letter-spacing:.25em;
text-transform:uppercase;color:#8a1c1c;margin:0 0 6px}
.cabecera h1{font-size:44px;line-height:1.05;margin:0;font-weight:700;letter-spacing:-.01em}
.franja{font-family:%LETRA%;font-size:12px;color:#6b645a;
border-top:1px solid #1c1a17;margin-top:12px;padding-top:7px;letter-spacing:.04em}
.franja b{color:#1c1a17;text-transform:capitalize}
.entradilla{margin:22px 0 8px;padding:16px 20px;background:#f4eddf;border-left:4px solid #8a1c1c}
.entradilla .etiqueta{display:block;font-family:%LETRA%;font-size:11px;
font-weight:bold;letter-spacing:.18em;text-transform:uppercase;color:#8a1c1c;margin-bottom:6px}
.entradilla p{margin:0;font-size:19px;line-height:1.6;font-style:italic}
.seccion{margin:34px 0 4px;border-top:2px solid #1c1a17;padding-top:0}
.seccion span{display:inline-block;font-family:%LETRA%;font-size:12px;
font-weight:bold;letter-spacing:.14em;text-transform:uppercase;color:#fff;padding:5px 10px}
.noticia{padding:16px 0 18px;border-bottom:1px dotted #c9c1b1}
.noticia:last-child{border-bottom:0}
.noticia h3{font-family:%LETRA%;font-size:22px;line-height:1.3;font-weight:700;margin:0 0 8px}
.noticia p{margin:0 0 10px}
.foto{margin:2px 0 12px}
.foto img{display:block;width:100%;height:auto;border-radius:3px;background:#e9e2d3}
.foto .credito{font-family:%LETRA%;font-size:11px;color:#6b645a;margin:4px 0 0;text-align:right}
.fuentes{font-family:%LETRA%;font-size:12px;color:#6b645a;margin:0}
.fuentes .rotulo{letter-spacing:.12em;text-transform:uppercase;margin-right:4px}
.fuentes a{display:inline-block;color:#1c1a17;text-decoration:none;background:#f1ebde;
border:1px solid #e0d8c7;border-radius:10px;padding:1px 8px;margin:2px 2px 2px 0}
a{color:#8a1c1c}
.pie{margin-top:30px;border-top:4px double #1c1a17;padding-top:10px;text-align:center;
font-family:%LETRA%;font-size:12px;color:#6b645a;line-height:1.5}
.pie p{margin:4px 0}
@media (max-width:600px){.hoja{padding:20px 18px 28px}.cabecera h1{font-size:34px}
.noticia h3{font-size:20px}}
@media (prefers-color-scheme:dark){
body{background:#15130f;color:#e9e4da}.hoja{background:#1d1a15;border-color:#2c2821}
.cabecera,.pie{border-color:#e9e4da}.franja{border-color:#e9e4da;color:#a79f92}
.franja b{color:#e9e4da}.entradilla{background:#2a251d}.seccion{border-color:#e9e4da}
.noticia{border-color:#3a342b}.fuentes,.foto .credito{color:#a79f92}
.fuentes a{background:#2a251d;border-color:#3a342b;color:#e9e4da}a{color:#e58a7a}}
""".replace("%LETRA%", LETRA)

# Un color fijo por sección (según su posición en `secciones:` del YAML), para que
# «Economía» tenga el mismo color todos los días aunque falte otra sección.
COLORES_SECCION = ["#8a1c1c", "#1d4e89", "#a4561c", "#5b3f8c", "#1f6f6b", "#2e6b3a", "#7a3b63", "#6b6b1f", "#b07a12"]

_TITULAR = re.compile(r"^\*\*(.+?)\*\*\.?\s*(.*)$", re.S)
_ENLACE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")


def _md(texto: str) -> str:
    """Markdown → HTML de un fragmento, sin el <p> envolvente."""
    h = markdown.markdown(texto, extensions=["extra"]).strip()
    return h[3:-4] if h.startswith("<p>") and h.endswith("</p>") and h.count("<p>") == 1 else h


def _fuentes(linea: str) -> str:
    enlaces = "".join(f'<a href="{html.escape(u, quote=True)}">{html.escape(m)}</a>'
                      for m, u in _ENLACE.findall(linea))
    return f'<p class="fuentes"><span class="rotulo">Fuentes</span> {enlaces}</p>'


def _foto(fuentes: list[str], fotos: dict[str, tuple[str, str]]) -> str:
    """La foto del primer enlace de *Fuentes* que tenga una, con su crédito. Se enlaza desde el
    medio (no se guarda en archivo/) y lleva al artículo; "" si ninguna fuente trae foto."""
    for linea in fuentes:
        for _, url in _ENLACE.findall(linea):
            if url in fotos:
                imagen, medio = fotos[url]
                return (f'<div class="foto"><a href="{html.escape(url, quote=True)}">'
                        f'<img src="{html.escape(imagen, quote=True)}" alt="" width="616" '
                        f'style="display:block;width:100%;max-width:616px;height:auto"></a>'
                        f'<p class="credito">Foto: {html.escape(medio)}</p></div>')
    return ""


def _noticia(bloque: str, fotos: dict[str, tuple[str, str]] | None = None) -> str | None:
    """`**Titular**. Texto…\\n*Fuentes: …*` → artículo maquetado. None si no tiene esa forma.
    Con `fotos` ({url del artículo: (url de la imagen, medio)}), añade la foto bajo el titular."""
    lineas = bloque.splitlines()
    fuentes = [l for l in lineas if l.lstrip().startswith("*Fuentes")]
    texto = "\n".join(l for l in lineas if l not in fuentes).strip()
    m = _TITULAR.match(texto)
    if not m:
        return None
    cuerpo = f"<p>{_md(m.group(2))}</p>" if m.group(2).strip() else ""
    foto = _foto(fuentes, fotos) if fotos else ""
    return (f'<div class="noticia"><h3>{_md(m.group(1))}</h3>{foto}{cuerpo}'
            f'{"".join(_fuentes(f) for f in fuentes)}</div>')


def a_html(md: str, titulo: str, secciones: list[str] | None = None,
           medios: int | None = None, fotos: dict[str, tuple[str, str]] | None = None,
           sin_foto: set[str] | frozenset[str] = frozenset()) -> str:
    """Maqueta la gaceta leyendo su estructura (la fija PROMPT_REDACTOR): cabecera, «En tres
    frases», secciones y noticias. Cualquier bloque que no encaje se pinta como Markdown normal,
    así que un desvío del redactor afea un trozo pero nunca rompe la edición."""
    from .agentes import contar_palabras  # import local: entrega no depende de agentes al cargar

    principal, _, pie = md.partition("\n---\n")
    secciones = secciones or []
    n_noticias, n_seccion = 0, 0
    cuerpo: list[str] = []
    cabecera = ""
    seccion_actual = ""
    # los encabezados (# y ##) siempre van en su propio bloque, aunque el redactor no deje
    # línea en blanco antes de la primera noticia
    principal = re.sub(r"^(#{1,2} .+)$", r"\n\1\n", principal, flags=re.M)
    for bloque in re.split(r"\n\s*\n", principal.strip()):
        b = bloque.strip()
        if b.startswith("# "):
            nombre, _, fecha = b[2:].partition(" — ")
            cabecera = (f'<div class="cabecera"><p class="lema">Resumen diario de noticias</p>'
                        f'<h1>{html.escape(nombre)}</h1><p class="franja">'
                        f'<b>{html.escape(fecha)}</b>{{datos}}</p></div>')
        elif b.startswith(">"):
            texto = re.sub(r"^>\s?", "", b, flags=re.M)
            texto = re.sub(r"^\*\*En tres frases:?\*\*:?\s*", "", texto)
            cuerpo.append('<div class="entradilla"><span class="etiqueta">En tres frases</span>'
                          f"<p>{_md(texto)}</p></div>")
        elif b.startswith("## "):
            nombre = seccion_actual = b[3:].strip()
            i = secciones.index(nombre) if nombre in secciones else len(secciones) + n_seccion
            color = COLORES_SECCION[i % len(COLORES_SECCION)]
            n_seccion += 1
            cuerpo.append(f'<div class="seccion" style="border-color:{color}">'
                          f'<span style="background:{color}">{html.escape(nombre)}</span></div>')
        elif (n := _noticia(b, None if seccion_actual in sin_foto else fotos)) is not None:
            n_noticias += 1
            cuerpo.append(n)
        else:
            cuerpo.append(markdown.markdown(b, extensions=["extra"]))

    minutos = max(1, round(contar_palabras(principal) / 220))  # ~220 palabras/min leyendo
    datos = f" · {n_noticias} noticias · {minutos} min de lectura"
    if medios:
        datos += f" · {medios} medios consultados"
    cabecera = cabecera.replace("{datos}", datos) or f"<h1>{html.escape(titulo)}</h1>"
    notas = "".join(f"<p>{_md(p)}</p>" for p in re.split(r"\n\s*\n", pie.strip()) if p.strip())
    pie_html = (f'<div class="pie">{notas}<p>Elaborada cada mañana por agentes de IA a partir de '
                f"medios públicos. Cada noticia enlaza a sus fuentes.</p></div>")
    return (f"<!DOCTYPE html><html lang='es'><head><meta charset='utf-8'>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<meta name='color-scheme' content='light dark'>"
            f"<link rel='stylesheet' href='{FUENTE_WEB}'>"
            f"<title>{html.escape(titulo)}</title><style>{CSS}</style></head><body>"
            f"<div class='hoja'>{cabecera}{''.join(cuerpo)}{pie_html}</div></body></html>")


def edicion_anterior(carpeta: Path, fecha_iso: str, max_dias: int) -> tuple[str, str] | None:
    """La edición más reciente ANTERIOR a hoy, si tiene como mucho `max_dias` de antigüedad.
    Devuelve (fecha_iso, markdown). No exige que sea de ayer: si un día falló el cron, sirve la
    de anteayer. Las fechas ISO se ordenan bien como texto."""
    hoy = date.fromisoformat(fecha_iso)
    for ruta in sorted(carpeta.glob("????-??-??.md"), reverse=True):
        try:
            fecha = date.fromisoformat(ruta.stem)
        except ValueError:
            continue
        if fecha >= hoy:
            continue  # la de hoy (si se regenera con --forzar) no cuenta como «anterior»
        if (hoy - fecha).days > max_dias:
            return None
        return ruta.stem, ruta.read_text(encoding="utf-8")
    return None


_TITULAR_MD = re.compile(r"^\*\*(.+?)\*\*", re.M)


def titulares_previos(carpeta: Path, fecha_iso: str, max_dias: int,
                      excluir: str | None = None) -> list[tuple[str, list[str]]]:
    """Titulares de las ediciones de los últimos `max_dias` días (sin la de hoy ni `excluir`,
    que el archivista ya recibe entera). Más reciente primero."""
    hoy = date.fromisoformat(fecha_iso)
    salida = []
    for ruta in sorted(carpeta.glob("????-??-??.md"), reverse=True):
        try:
            fecha = date.fromisoformat(ruta.stem)
        except ValueError:
            continue
        if fecha >= hoy or ruta.stem == excluir:
            continue
        if (hoy - fecha).days > max_dias:
            break
        salida.append((ruta.stem, _TITULAR_MD.findall(ruta.read_text(encoding="utf-8"))))
    return salida


_RESUMEN_MD = re.compile(r"^>\s*\*\*En tres frases:?\*\*:?\s*(.+)$", re.M)


def ya_publicado(carpeta: Path, fecha_iso: str, max_dias: int) -> list[tuple[str, str, list[str]]]:
    """Lo que ya leyó el lector en los últimos `max_dias` días: (fecha, resumen «En tres
    frases», titulares) de cada edición anterior a hoy, más reciente primero."""
    hoy = date.fromisoformat(fecha_iso)
    salida = []
    for ruta in sorted(carpeta.glob("????-??-??.md"), reverse=True):
        try:
            fecha = date.fromisoformat(ruta.stem)
        except ValueError:
            continue
        if fecha >= hoy:
            continue
        if (hoy - fecha).days > max_dias:
            break
        md = ruta.read_text(encoding="utf-8")
        resumen = _RESUMEN_MD.search(md)
        salida.append((ruta.stem, resumen.group(1).strip() if resumen else "",
                       _TITULAR_MD.findall(md)))
    return salida


def guardar(md: str, html: str, carpeta: Path, fecha_iso: str) -> Path:
    carpeta.mkdir(parents=True, exist_ok=True)
    (carpeta / f"{fecha_iso}.md").write_text(md, encoding="utf-8")
    ruta = carpeta / f"{fecha_iso}.html"
    ruta.write_text(html, encoding="utf-8")
    return ruta


def guardar_sesgo(temas, auditoria: dict, carpeta: Path, fecha_iso: str) -> Path:
    """Informe interno de sesgo: alertas del analista + resultado del guardarraíl.
    No se envía al lector; sirve para revisar y, en el futuro, para métricas."""
    informe = {
        "fecha": fecha_iso,
        "alertas": [
            {"tema": a.tema, "titulo_tema": t.titulo, "fuente": a.fuente, "tipo": a.tipo,
             "fragmento": a.fragmento, "explicacion": a.explicacion}
            for t in temas for a in t.alertas
        ],
        "auditoria": auditoria,
    }
    carpeta.mkdir(parents=True, exist_ok=True)
    ruta = carpeta / f"{fecha_iso}.sesgo.json"
    ruta.write_text(json.dumps(informe, ensure_ascii=False, indent=2), encoding="utf-8")
    return ruta


def guardar_evaluacion(informe: dict, carpeta: Path, fecha_iso: str) -> Path:
    """Guarda el informe del juez en `AAAA-MM-DD.juez.json` y una línea por día en
    `metricas.jsonl` (formato JSON Lines: fácil de abrir con pandas o una hoja de cálculo).
    Si se regenera un día con --forzar, su línea se sustituye en vez de duplicarse."""
    carpeta.mkdir(parents=True, exist_ok=True)
    ruta = carpeta / f"{fecha_iso}.juez.json"
    ruta.write_text(json.dumps(informe, ensure_ascii=False, indent=2), encoding="utf-8")
    historico = carpeta / "metricas.jsonl"
    lineas = []
    if historico.exists():
        lineas = [l for l in historico.read_text(encoding="utf-8").splitlines()
                  if l.strip() and json.loads(l).get("fecha") != fecha_iso]
    lineas.append(json.dumps(informe, ensure_ascii=False))
    historico.write_text("\n".join(lineas) + "\n", encoding="utf-8")
    return ruta


def mensaje_email(asunto: str, remitente: str, destino: str, md: str, html: str,
                  adjunto: Path | None = None, max_mb: float = 20) -> MIMEMultipart:
    """El correo: texto + HTML como «alternativas» (el cliente elige cuál pinta) y, si hay
    audio, un mensaje «mixed» que envuelve esas alternativas y el MP3 adjunto. Gmail rechaza
    correos de más de 25 MB: un adjunto mayor que `max_mb` no se adjunta (solo se avisa)."""
    cuerpo = MIMEMultipart("alternative")
    cuerpo.attach(MIMEText(md, "plain", "utf-8"))
    cuerpo.attach(MIMEText(html, "html", "utf-8"))
    msg = cuerpo
    if adjunto is not None:
        mb = adjunto.stat().st_size / 1_000_000
        if mb > max_mb:
            log.warning("El audio ocupa %.1f MB (> %s MB): se envía sin él", mb, max_mb)
        else:
            msg = MIMEMultipart("mixed")
            msg.attach(cuerpo)
            audio = MIMEAudio(adjunto.read_bytes(), "mpeg")
            audio.add_header("Content-Disposition", "attachment", filename=adjunto.name)
            msg.attach(audio)
    msg["Subject"], msg["From"], msg["To"] = asunto, remitente, destino
    return msg


def enviar_email(asunto: str, md: str, html: str, adjunto: Path | None = None,
                 max_mb: float = 20) -> None:
    host, user = os.environ["SMTP_HOST"], os.environ["SMTP_USER"]
    msg = mensaje_email(asunto, user, os.environ["EMAIL_TO"], md, html, adjunto, max_mb)
    with smtplib.SMTP_SSL(host, int(os.environ.get("SMTP_PORT", 465))) as s:
        s.login(user, os.environ["SMTP_PASSWORD"])
        s.sendmail(user, os.environ["EMAIL_TO"].split(","), msg.as_string())
    log.info("Email enviado a %s", os.environ["EMAIL_TO"])


def enviar_telegram(md: str) -> None:
    token, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    # Telegram limita a 4096 caracteres por mensaje: troceamos por párrafos
    trozos, actual = [], ""
    for parrafo in md.split("\n\n"):
        if len(actual) + len(parrafo) + 2 > 3900:
            trozos.append(actual)
            actual = ""
        actual += parrafo + "\n\n"
    trozos.append(actual)
    for t in filter(str.strip, trozos):
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=20,
                          json={"chat_id": chat, "text": t, "disable_web_page_preview": True})
        r.raise_for_status()
    log.info("Telegram: %d mensajes enviados", len(trozos))

"""Agente 6 — Repartidor: guarda la edición y la envía por email y/o Telegram."""
from __future__ import annotations

import json
import logging
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import markdown
import requests

log = logging.getLogger(__name__)

CSS = """
body{font-family:Georgia,'Times New Roman',serif;max-width:680px;margin:24px auto;
padding:0 16px;color:#1a1a1a;line-height:1.55;font-size:17px}
h1{font-size:28px;border-bottom:3px double #1a1a1a;padding-bottom:8px}
h2{font-family:Helvetica,Arial,sans-serif;font-size:14px;letter-spacing:.08em;
text-transform:uppercase;color:#8a1c1c;margin-top:32px;border-top:1px solid #ddd;padding-top:12px}
blockquote{margin:0;padding:12px 16px;background:#f5f1e8;border-left:4px solid #8a1c1c}
a{color:#8a1c1c} em{color:#555;font-size:14px}
"""


def a_html(md: str, titulo: str) -> str:
    cuerpo = markdown.markdown(md, extensions=["extra"])
    return (f"<!DOCTYPE html><html lang='es'><head><meta charset='utf-8'>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{titulo}</title><style>{CSS}</style></head><body>{cuerpo}</body></html>")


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


def enviar_email(asunto: str, md: str, html: str) -> None:
    host, user = os.environ["SMTP_HOST"], os.environ["SMTP_USER"]
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = asunto, user, os.environ["EMAIL_TO"]
    msg.attach(MIMEText(md, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))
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

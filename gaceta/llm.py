"""Capa de acceso al LLM (patrón *adaptador*).

Los agentes no saben CÓMO se llega al modelo: solo llaman a dos métodos.

    backend.texto(sistema, mensaje, modelo, max_tokens)            -> (texto, completo)
    backend.estructurado(sistema, mensaje, modelo, schema, nombre) -> dict | None

Hay dos implementaciones intercambiables (se elige con `backend:` en config.yaml):

- BackendSuscripcion: llama al binario oficial `claude -p` (Claude Code en modo headless).
  Usa tu suscripción Pro (login local o CLAUDE_CODE_OAUTH_TOKEN). Coste de API = 0, pero
  consume de los límites del plan.
- BackendAPI: usa el SDK `anthropic` con ANTHROPIC_API_KEY. Se paga por token.

Así cambiar de una a otra es una línea en el YAML, y los tests sustituyen el backend por uno
falso sin tocar los agentes.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile

log = logging.getLogger(__name__)


class ErrorLLM(RuntimeError):
    """Fallo al hablar con el modelo (sin sesión, límite agotado, timeout…)."""


# ───────────────────────── Suscripción: `claude -p` ─────────────────────────

class BackendSuscripcion:
    def __init__(self, timeout: int = 600, ejecutable: str = "claude"):
        self.timeout = timeout
        self.ejecutable = shutil.which(ejecutable) or ejecutable

    def _llamar(self, sistema: str, mensaje: str, modelo: str, schema: dict | None) -> dict:
        args = [
            self.ejecutable, "-p",
            "--output-format", "json",
            "--model", modelo,
            "--system-prompt", sistema,   # sustituye por completo el prompt de Claude Code
            "--tools", "",                # sin herramientas: el agente solo ve lo que le pasamos
            "--strict-mcp-config",        # sin servidores MCP
            "--no-session-persistence",   # no guarda la conversación en disco
        ]
        if schema is not None:
            args += ["--json-schema", json.dumps(schema, ensure_ascii=False)]
        # cwd temporal y vacío: así Claude Code no carga el CLAUDE.md ni los ajustes del repo.
        # El mensaje va por stdin porque en Windows la línea de comandos no pasa de ~32k caracteres.
        # Sin ANTHROPIC_API_KEY: si `claude -p` la ve, la usa EN LUGAR del plan Pro (y se paga por
        # token, o falla si no es válida). Este backend debe ir siempre por la suscripción.
        entorno = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        with tempfile.TemporaryDirectory() as vacio:
            try:
                proc = subprocess.run(args, input=mensaje, capture_output=True, text=True,
                                      encoding="utf-8", cwd=vacio, timeout=self.timeout,
                                      env=entorno)
            except FileNotFoundError as e:
                raise ErrorLLM("No encuentro `claude`. Instala Claude Code o usa backend: api") from e
            except subprocess.TimeoutExpired as e:
                raise ErrorLLM(f"`claude -p` superó {self.timeout} s ({modelo})") from e
        try:
            salida = json.loads(proc.stdout)
        except json.JSONDecodeError as e:
            raise ErrorLLM(f"`claude -p` falló (código {proc.returncode}): "
                           f"{(proc.stderr or proc.stdout)[:300]}") from e
        if salida.get("is_error"):
            raise ErrorLLM(f"`claude -p` devolvió error ({salida.get('subtype')}): "
                           f"{str(salida.get('result'))[:300]}")
        u = salida.get("usage", {})
        log.info("LLM %s: %.0f s, %d tokens entrada (+%d caché), %d salida, coste teórico %.3f $",
                 modelo, salida.get("duration_ms", 0) / 1000,
                 u.get("input_tokens", 0),
                 u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0),
                 u.get("output_tokens", 0), salida.get("total_cost_usd", 0))
        return salida

    def texto(self, sistema: str, mensaje: str, modelo: str, max_tokens: int) -> tuple[str, bool]:
        # `claude -p` no tiene max_tokens: el parámetro se acepta para mantener la interfaz.
        salida = self._llamar(sistema, mensaje, modelo, None)
        return str(salida.get("result", "")).strip(), salida.get("subtype") == "success"

    def estructurado(self, sistema: str, mensaje: str, modelo: str, schema: dict,
                     nombre: str) -> dict | None:
        salida = self._llamar(sistema, mensaje, modelo, schema)
        datos = salida.get("structured_output")
        if not isinstance(datos, dict):
            log.warning("%s: el modelo no devolvió salida estructurada", nombre)
            return None
        return datos


# ───────────────────────── API: SDK de Anthropic ─────────────────────────

class BackendAPI:
    def __init__(self):
        import anthropic  # solo se importa si de verdad usamos la API
        self.cliente = anthropic.Anthropic()  # lee ANTHROPIC_API_KEY del entorno

    def texto(self, sistema: str, mensaje: str, modelo: str, max_tokens: int) -> tuple[str, bool]:
        resp = self.cliente.messages.create(
            model=modelo, max_tokens=max_tokens, system=sistema,
            messages=[{"role": "user", "content": mensaje}],
        )
        log.info("LLM %s: %d tokens de entrada, %d de salida",
                 modelo, resp.usage.input_tokens, resp.usage.output_tokens)
        txt = "".join(b.text for b in resp.content if b.type == "text").strip()
        return txt, resp.stop_reason == "end_turn"

    def estructurado(self, sistema: str, mensaje: str, modelo: str, schema: dict,
                     nombre: str) -> dict | None:
        herramienta = {"name": nombre, "description": f"Registra el resultado ({nombre}).",
                       "input_schema": schema}
        if "haiku" in modelo:
            # Haiku admite forzar una herramienta concreta
            eleccion = {"type": "tool", "name": nombre}
        else:
            # Sonnet/Opus 5.5 devuelven 400 con tool_choice forzado: auto + strict + instrucción
            eleccion = {"type": "auto"}
            herramienta["strict"] = True
            sistema += f"\n\nResponde SIEMPRE llamando a la herramienta `{nombre}`."
        resp = self.cliente.messages.create(
            model=modelo, max_tokens=16000, system=sistema,
            tools=[herramienta], tool_choice=eleccion,
            messages=[{"role": "user", "content": mensaje}],
        )
        bloque = next((b for b in resp.content if b.type == "tool_use"), None)
        if bloque is None:
            log.warning("%s: el modelo no llamó a la herramienta", nombre)
            return None
        return bloque.input


def crear_backend(cfg: dict):
    tipo = cfg.get("backend", "suscripcion")
    if tipo == "suscripcion":
        return BackendSuscripcion(timeout=cfg.get("timeout_llm_segundos", 600))
    if tipo == "api":
        return BackendAPI()
    raise ValueError(f"backend desconocido en config.yaml: {tipo!r} (usa 'suscripcion' o 'api')")

# CLAUDE.md — Gaceta Marañón

Contexto para Claude Code. Léelo antes de tocar nada.

## Qué es
Agente de IA en Python que cada mañana lee ~60 medios gratuitos (RSS), elige los temas más
importantes del día, detecta el sesgo político de las fuentes y envía un resumen en español (~9 min de lectura, 1500–2000 palabras; cada noticia explica el contexto que un lector general puede no conocer) por
email/Telegram. Se ejecuta a diario en GitHub Actions y guarda cada edición en `archivo/`.

**El autor (Hodei) está aprendiendo a construir agentes.** Cuando hagas cambios, explica
brevemente el porqué, sobre todo si introduces un patrón nuevo (tool use, reintentos,
memoria, evaluación…). Prefiere código claro a código ingenioso.

## Comandos
```bash
pip install -r requirements.txt
python tests/test_offline.py              # test E2E sin red ni API → debe imprimir OK
python -m gaceta check-feeds              # qué fuentes RSS responden
python -m gaceta --solo-recoger           # descarga y cuenta titulares, SIN llamar al LLM
python -m gaceta --sin-envio --forzar     # genera archivo/HOY.{md,html,sesgo.json} sin enviar (gasta LLM)
python -m gaceta                          # edición completa + envío
python -m gaceta --franja 7-10            # solo actúa entre 7 y 10 h de Madrid (lo usa el workflow)
```

## Arquitectura (pipeline secuencial de agentes)
```
recolector → dedup → editor jefe (LLM) → archivista (LLM) → elegir_articulos → extractor → analista de sesgo (LLM)
  → redactor (LLM) → verificador (LLM) → guardarraíl de neutralidad (LLM) → entrega
```
Todas las llamadas al LLM pasan por `gaceta/llm.py` (backend `suscripcion` = `claude -p`, o `api` = SDK).

| Archivo | Responsabilidad | ¿Usa LLM? |
|---|---|---|
| `gaceta/__main__.py` | Orquestador: CLI (argparse), carga config/.env, guardas de franja y "ya existe", crea el backend y llama a cada etapa | No |
| `gaceta/llm.py` | Adaptador: `BackendSuscripcion` (`claude -p`) y `BackendAPI` (SDK) con `texto()` y `estructurado()` | — |
| `gaceta/modelos.py` | Dataclasses `Articulo`, `Tema` y `AlertaSesgo` — el contrato de datos entre etapas | No |
| `gaceta/recolector.py` | Descarga RSS en paralelo (con reintentos y backoff), fuente `tipo: guardian_api` (API oficial con texto completo), filtra por `ventana_horas`, limpia HTML | No |
| `gaceta/dedup.py` | Quita URLs repetidas y titulares casi iguales (Jaccard ≥ 0,8); renumera ids 0..n | No |
| `gaceta/agentes.py` | `seleccionar_temas`, `filtrar_repetidos` (archivista), `elegir_articulos`, `construir_dossier`, `analizar_sesgo`, `redactar`, `verificar`, `auditar_neutralidad` + prompts y schemas | Sí |
| `gaceta/extractor.py` | Texto completo con trafilatura, recortado a `palabras_por_articulo`; fallback al resumen RSS; se salta artículos que ya traen `texto` | No |
| `gaceta/entrega.py` | Markdown→HTML con CSS de periódico, guardar en `archivo/` (+ `.sesgo.json`), email SMTP_SSL, Telegram troceado | No |
| `config.yaml` | Fuentes, secciones, modelos, tamaños, canales de entrega | — |
| `.github/workflows/gaceta.yml` | Cron diario + commit de la edición | — |
| `tests/test_offline.py` | E2E con `requests.get` y `BackendFalso`; test de `claude -p` con `subprocess.run` simulado | — |

## Decisiones de diseño (no las deshagas sin hablarlo)
- **Configuración en `config.yaml`, secretos en `.env`, lógica en `gaceta/`.** Nada de valores
  ajustables hardcodeados en el código; si añades un parámetro, va al YAML con un valor por defecto
  sensato y comentario.
- **Salida estructurada obligatoria con schema** (`SCHEMA_*` en `agentes.py`) para el editor jefe,
  el analista de sesgo y el guardarraíl. En backend `api` = tool use (forzado con Haiku; con
  Sonnet/Opus 5.5 `tool_choice` forzado da 400, así que `auto` + `strict`); en `suscripcion` =
  `claude -p --json-schema`. No lo cambies por "pídele JSON en texto".
- **Agente vs guardarraíl**: el analista de sesgo es un agente (sus alertas cambian lo que hace el
  redactor). El guardarraíl de neutralidad solo audita el texto final: **nunca reescribe ni
  bloquea**, solo avisa. Si cualquiera de los dos falla, la gaceta sigue adelante.
- **Las alertas de sesgo son internas** (log + `archivo/AAAA-MM-DD.sesgo.json`); no aparecen en la gaceta.
- **`claude -p` se ejecuta en un cwd temporal, sin herramientas y con el mensaje por stdin**
  (no carga este CLAUDE.md; no puede leer webs; evita el límite de ~32k caracteres de Windows).
- **Validar siempre la salida del LLM**: se descartan ids inexistentes y alertas con tema o fuente inválidos; el verificador se ignora si
  la respuesta viene incompleta o devuelve < 60 % de la longitud del borrador.
- **Una fuente caída nunca tumba la gaceta**: las descargas devuelven el error en vez de lanzarlo y
  al final se añade una nota con las fuentes no disponibles.
- **Hechos solo del dossier; contexto de fondo, sí** (anti-alucinación, acordado con Hodei el 25/11/2026).
  Los *hechos* de la noticia (qué pasó, cifras, fechas, citas) salen SOLO del dossier. El *contexto
  de fondo* (dónde está un lugar, qué es un grupo u organización, un término, un antecedente
  histórico consolidado) puede venir del conocimiento del modelo, con tres límites: nada que haya
  podido cambiar hace poco (cargos actuales, cifras del día), descripción neutral y atribuida, y
  breve. El verificador conserva ese contexto si es correcto y el guardarraíl también lo audita.
  Mantén la distinción en `PROMPT_REDACTOR` y `PROMPT_VERIFICADOR` (el test lo comprueba).
- **Archivista = agente aparte, no una regla más del editor jefe** (memoria entre días, 25/11/2026).
  El editor ya maneja ~1000 titulares y la instrucción «compara con ayer» se perdía (repitió
  Huang/Nvidia y la COP31). El editor elige `num_temas + temas_reserva`; el archivista lee la
  última edición de `archivo/` (≤ `memoria_dias`) y marca cada candidato como nuevo,
  actualización o repetido. Los repetidos salen y entran los de reserva; las actualizaciones
  llegan al redactor en `<seguimientos>` para titular por la novedad. Reacciones, análisis o
  bolsa sobre un hecho ya contado = repetido; en caso de duda, repetido. Si falla o no hay
  edición anterior, la gaceta sigue sin filtrar. `entrega.edicion_anterior()` busca el archivo.
- **Diversidad de fuentes**: `elegir_articulos` toma artículos de medios distintos por tema. Las fuentes
  mezclan a propósito líneas editoriales (izquierda–derecha) y países, con el País Vasco incluido.
  **Sin medios con sede en Oriente Medio** (decisión de Hodei: no reintroducir Al Jazeera, etc.).
- **Reintentos con backoff en la descarga de feeds** (`reintentos_feed`): hay servidores intermitentes.
- **The Guardian solo por su API oficial** (`GUARDIAN_API_KEY`). La clave nunca debe aparecer en los logs:
  `descargar_feed` la tapa en los mensajes de error.
- **Modelos**: Haiku para tareas mecánicas (selección, archivista, verificación), Sonnet para el sesgo
  (analista y guardarraíl), Opus para redactar.
  IDs válidos: `claude-haiku-5-5`, `claude-sonnet-5-5`, `claude-opus-5-5`.
- **`fecha_larga()` es manual** (listas de días/meses) a propósito: no depender del locale del servidor.

## Horario (detalle delicado)
GitHub Actions solo entiende UTC. El workflow dispara a 05:25 y 06:25 UTC (+ respaldo a 07:25 UTC,
porque GitHub no garantiza los `schedule`: el 25/11/2026 no saltó ninguno); `--franja 7-10` y la
comprobación de "ya existe `archivo/HOY.md`" hacen que solo una ejecución trabaje, tanto en horario
de verano como de invierno (llega ~07:30 Madrid). Si tocas esto, revisa ambos casos (UTC+1 y UTC+2).
El disparo manual (`workflow_dispatch`) usa `--forzar`.

## Convenciones
- Nombres de funciones, variables, logs y mensajes en **español** (`recolectar`, `articulos`,
  `fecha_iso`). Mantén el estilo.
- Python ≥ 3.12, `from __future__ import annotations`, type hints, `logging` (no `print`, salvo en
  `check-feeds`).
- Paralelismo con `ThreadPoolExecutor` (I/O de red), máx. 8 workers.
- Errores de red: capturar, loguear y seguir. Errores de configuración o de API: dejar que fallen
  con mensaje claro y código de salida 1.

## Tests y coste
- **Ejecuta `python tests/test_offline.py` después de cualquier cambio en `gaceta/`.**
- Los tests **nunca** llaman a internet ni a la API real; usa `mock.patch` y `BackendFalso`.
  Si añades una etapa o una llamada al LLM, amplía el test (p. ej. el assert de nº de llamadas del flujo completo, hoy 5; el archivista tiene su propio test, `test_archivista`).
- Cada ejecución real gasta ~130k tokens: con `backend: suscripcion` consume límites del plan Pro de
  Hodei; con `api`, dinero. Para probar recolección usa `--solo-recoger`;
  no lances ejecuciones completas en bucle sin avisar a Hodei.

## Seguridad
- Nunca escribas claves en el código, en `config.yaml` ni en commits. `.env` está en `.gitignore`.
- Si añades una variable secreta: `.env.example` (con valor de ejemplo) + `env:` del workflow +
  mención en README.
- No añadas fuentes que requieran login o saltarse muros de pago (tampoco falsear el User-Agent).
- Secrets actuales: `CLAUDE_CODE_OAUTH_TOKEN`, `GUARDIAN_API_KEY`, opcionales `ANTHROPIC_API_KEY`, SMTP_* y TELEGRAM_*.

## Al añadir algo, actualiza también
- `README.md` (uso y tabla de agentes) si cambia el comportamiento visible.
- `config.yaml` comentado si hay parámetros nuevos.
- `requirements.txt` si añades dependencias (evita dependencias pesadas sin necesidad).

## Ideas pendientes (roadmap)
- Herramienta `buscar_mas(tema)` para el redactor cuando un tema tenga una sola fuente.
- Agente juez que puntúe cada edición (cobertura, neutralidad, errores) y guarde métricas
  (puede partir de los `archivo/*.sesgo.json`).
- Reintentos con backoff también en las llamadas al LLM (los feeds ya los tienen).
- Canal de entrega: de momento solo `archivo/` en el repo (email/Telegram listos si se añaden los secrets).
- **Gaceta en audio (MP3) por Telegram** — siguiente tarea acordada con Hodei (24/11/2026), para
  escucharla en el móvil:
  1. Hodei crea el bot con @BotFather y añade los secrets `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID`
     (guiarle paso a paso; que no pegue el token en la conversación).
  2. Nuevo `gaceta/audio.py` (sin LLM): limpiar el Markdown para el oído (sin `*Fuentes*` ni URLs,
     pausas entre noticias) y sintetizar con `edge-tts` (voz neural es-ES, gratis, sin clave; no es
     API oficial de Microsoft → si falla, la gaceta sigue en texto, como una fuente caída).
  3. Enviar con `sendAudio` de Telegram además del texto. **No guardar el MP3 en `archivo/`**
     (~3 MB/día ≈ 1 GB/año en git).
  4. Parámetros en `config.yaml` (activar, voz, velocidad), `requirements.txt`, test offline
     con mocks y README.
  - Referencia: la edición de ~2.000 palabras da ~13–14 min de audio.
  - WhatsApp descartado: solo es automatizable con la API oficial de Meta (cuenta de desarrollador,
    plantillas aprobadas); las librerías no oficiales arriesgan el bloqueo del número. Hodei puede
    reenviar el audio de Telegram a WhatsApp a mano.

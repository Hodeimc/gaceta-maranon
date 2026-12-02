# CLAUDE.md — Gaceta Marañón

Contexto para Claude Code. Léelo antes de tocar nada.

## Qué es
Agente de IA en Python que cada mañana lee ~60 medios gratuitos (RSS), elige los temas más
importantes del día, detecta el sesgo político de las fuentes y envía un resumen en español (~7 min de lectura, 1000–1300 palabras + buenas noticias; 8 temas, España primero; cada noticia explica el contexto que un lector general puede no conocer) por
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
python -m gaceta --franja 7-24            # solo actúa desde las 7 h de Madrid (lo usa el workflow)
python -m gaceta audio [--fecha AAAA-MM-DD]  # MP3 de una edición ya guardada (gratis, sin LLM)
python -m gaceta reenviar [--fecha …]     # reenvía por correo la edición guardada + audio (sin LLM);
                                          # en Actions: Run workflow con «reenviar» marcado
python -m gaceta --sin-envio --forzar --fecha MAÑANA  # prueba realista de la memoria: compara
                                          # con la edición REAL de hoy (mueve luego archivo/MAÑANA.*)
```

## Arquitectura (pipeline secuencial de agentes)
```
recolector → dedup → editor jefe (LLM) → archivista (LLM) → breves Euskadi (LLM, + archivista) → elegir_articulos (5 candidatos) → extractor
  → quedarse_con_legibles (3) → analista de sesgo (LLM) → redactor (LLM) → verificador (LLM)
  → guardarraíl de neutralidad (LLM) → corrector de neutralidad (LLM) → audio (MP3) → entrega → juez (LLM)
```
Todas las llamadas al LLM pasan por `gaceta/llm.py` (backend `suscripcion` = `claude -p`, o `api` = SDK).

| Archivo | Responsabilidad | ¿Usa LLM? |
|---|---|---|
| `gaceta/__main__.py` | Orquestador: CLI (argparse), carga config/.env, guardas de franja y "ya existe", crea el backend y llama a cada etapa | No |
| `gaceta/llm.py` | Adaptador: `BackendSuscripcion` (`claude -p`) y `BackendAPI` (SDK) con `texto()` y `estructurado()` | — |
| `gaceta/modelos.py` | Dataclasses `Articulo`, `Tema` y `AlertaSesgo` — el contrato de datos entre etapas | No |
| `gaceta/recolector.py` | Descarga RSS en paralelo (con reintentos y backoff), fuente `tipo: guardian_api` (API oficial con texto completo), filtra por `ventana_horas` (global o propia de la fuente: revistas de ciencia/clima con 72–168 h), limpia HTML | No |
| `gaceta/dedup.py` | Quita URLs repetidas y titulares casi iguales (Jaccard ≥ 0,8); renumera ids 0..n | No |
| `gaceta/agentes.py` | `seleccionar_temas`, `filtrar_repetidos` (archivista), `elegir_articulos`, `quedarse_con_legibles`, `construir_dossier`, `analizar_sesgo`, `redactar`, `verificar`, `auditar_neutralidad`, `corregir_neutralidad` + prompts y schemas | Sí |
| `gaceta/extractor.py` | Texto completo con trafilatura, recortado a `palabras_por_articulo`; fallback al resumen RSS; se salta artículos que ya traen `texto` | No |
| `gaceta/juez.py` | Evaluador: métricas deterministas + valoración del LLM (1–5 en claridad, contexto, neutralidad, variedad) | Sí |
| `gaceta/entrega.py` | Markdown→HTML con CSS de periódico, guardar en `archivo/` (+ `.sesgo.json`, `.juez.json`, `metricas.jsonl`), ediciones y titulares previos para el archivista, email SMTP_SSL, Telegram troceado | No |
| `gaceta/audio.py` | Markdown → texto para el oído (sin *Fuentes* ni URLs) → MP3 con `edge-tts` en `audio/` (fuera de git); nunca lanza | No |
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
- **Etiquetas ideológicas = contexto, no sesgo** (30/11/2026, Hodei: «decir que Vox es de
  ultraderecha está bien, es objetivo»). El guardarraíl quitó «extrema derecha» y el juez criticó
  luego el eufemismo. Regla única `REGLA_ETIQUETAS` (en `agentes.py`) en analista, redactor,
  guardarraíl, corrector y juez: etiqueta habitual de agencias, mismo criterio para todos los
  lados, sin despectivos ni eufemismos. `_motivo_rechazo()` rechaza correcciones que la quiten.
- **Corrector de neutralidad: «el LLM propone, el código aplica»** (25/11/2026). Etapa aparte del
  guardarraíl (que sigue sin reescribir). Devuelve sustituciones `{original, reemplazo}` y
  `_motivo_rechazo()` solo aplica las que pasan: el fragmento aparece una vez, no toca fuentes,
  encabezados ni el resumen, no añade enlaces ni cifras que no estuvieran en el párrafo y no
  se dispara de longitud, no quita etiquetas ideológicas y no atribuye «según las fuentes» sin
  decir a quién (30/11/2026). Lo aplicado y lo rechazado queda en `.sesgo.json` → `correcciones`.
  Nunca le pidas que devuelva el texto entero reescrito.
- **Breves locales con su propio editor** (`breves:`). Una noticia vasca nunca gana en importancia a
  las del mundo, así que un subeditor ve solo las fuentes de `regiones`, evita lo que ya va en
  portada y elige `num` breves (1–2 frases, ~40 palabras, fuera del reparto de las principales).
  Su sección está en `secciones:` para el orden, pero el editor jefe no la usa.
- **Un acontecimiento, sin trocear** (30/11/2026, a raíz del juez: 3 portadas de las generales +
  3 breves de los resultados vascos). El editor da como mucho 2 temas a un gran acontecimiento
  (hecho + consecuencia de peso); el subeditor de breves no ve los titulares de portada ni elige
  otro ángulo de lo mismo, y el código quita la breve que comparte titulares con otra.
- **Tope de temas por zona geográfica** (`max_temas_por_zona: 2` + `topes_por_zona`, 25/11/2026,
  a raíz del juez: 6 de 7 internacionales eran Ucrania/Rusia + Oriente Próximo; 27/11/2026, Hodei:
  como mucho 1 por continente fuera de Europa y EE. UU.; Oriente Próximo cuenta aparte de Asia). El editor etiqueta `zona` (lista
  `zonas:`; Rusia/Ucrania = Europa) y `limitar_por_zona()` hace cumplir el tope en código; la
  reserva (`temas_reserva: 6`) cubre los huecos. España no tiene tope (tiene su sección).
- **España primero** (27/11/2026, Hodei: «sobre todo que haya más noticias españolas»). Sección
  la primera, `minimo_por_seccion` solo para España (3 de 8) y el editor debe proponer el doble de
  candidatos españoles: ese día el archivista quitó los 4 que había y España se quedó a cero.
  Los grandes hechos de la política española (debates, elecciones, votaciones…) entran siempre.
- **Equilibrio de secciones** (`minimo_por_seccion`, `max_temas_por_seccion: 4`). El editor propone
  `num_temas + temas_reserva` candidatos; tras el archivista, `equilibrar_secciones()` elige los
  finales: primero los mínimos (si hay candidatos), luego por importancia sin pasar del tope y,
  si faltan, sin tope (nunca una gaceta corta). Sección «Sociedad y cultura» para que no todo
  sean conflictos. El verificador también vigila la coherencia del resumen con el cuerpo.
- **Tope de conflictos** (`max_temas_conflicto: 3`). El editor marca `conflicto` (guerras, ataques,
  terrorismo y consecuencias directas, aunque se cuenten desde la salud o los derechos) y
  `equilibrar_secciones()` lo hace cumplir; un tema de conflicto no cubre el mínimo de otra
  sección. Clima sin mínimo: solo si ha pasado algo grave (`secciones_solo_si_grave`).
- **Buenas noticias = extensión** (`buenas_noticias:`, al menos 2). Subeditor propio sobre todos
  los titulares (solo el titular, sin resumen, para no pagar ~70k tokens) y archivista. Sus
  palabras van FUERA de `palabras_max`: no quitan sitio a las demás. Comparte mecánica con las
  breves (`_seleccionar_extra`).
- **Una noticia = un asunto; discrepancias menores resueltas** (25/11/2026, a raíz del juez).
  El editor no junta hechos distintos en un tema y el redactor no encadena varias noticias en
  una. Si las fuentes discrepan en un detalle menor (fecha, cifra parecida), se da el dato más
  fiable (oficial/primaria, mayoría, más reciente) o una fórmula prudente, sin enumerar medios;
  solo las discrepancias que cambian la lectura se mencionan, en una frase. El verificador lo
  vigila también.
- **Claridad** (25/11/2026, a raíz del juez): el redactor explica términos técnicos y jurídicos,
  da contexto útil (no definiciones de relleno), quita ambigüedades («el Congo», «ese sábado») y
  escribe titulares que no afirman más que el cuerpo. El verificador lo repasa y arregla frases
  rotas. El test comprueba que esas reglas siguen en los prompts.
  **Siglas: el código detecta, el verificador explica** (30/11/2026: UDEF, ELA, LZB… salían sin
  aclarar). `siglas_sin_explicar()` (heurística sin LLM; ignora `siglas_conocidas` y los nombres
  de las fuentes) manda `<siglas>` al verificador en la MISMA llamada, y el juez guarda las que
  quedan en `metricas.jsonl` → `siglas_sin_explicar` (debería tender a cero). El verificador
  también presenta personas, empresas y casos que un lector medio no conoce.
- **Longitud: el código mide, el verificador recorta** (26/11/2026: salió de 2.644 palabras;
  27/11/2026: Hodei pide recortar al 60 % → 8 temas, `palabras_max: 1300`, ~1.460 en total). `agentes.presupuesto()` da el tope por noticia
  y el total (`palabras_max` + buenas noticias); el redactor recibe «como máximo». Si el borrador
  pasa del total + `margen_longitud`, el verificador recibe `<longitud>` y recorta en la MISMA
  llamada (sin llamada extra). Si aun así sigue largo, solo avisa: nunca se bloquea una gaceta.
  Desde el 30/11/2026 además `noticias_largas()` le dice CUÁLES se pasan del tope por noticia
  (+15 %) en `<noticias_largas>` (el borrador crecía cada día: 2.472 → 2.675 palabras).
- **Contexto siempre**: toda noticia, breves incluidas (2–3 frases, `breves.palabras`), lleva al
  menos una aclaración de contexto.
- **Resumen y titulares: repetir está ESTRICTAMENTE prohibido** (regla de Hodei, 25/11/2026).
  El redactor recibe `<ya_publicado>` (resúmenes y titulares de los últimos días) y, al final
  del pipeline, `gaceta/repeticiones.py` lo hace cumplir: detecta (solapamiento de palabras
  ≥ 0,6, sin LLM), pide reparaciones validadas y, si una frase del resumen sigue repetida, la
  quita. El archivista es estricto: investigaciones, declaraciones o reacciones = repetido;
  solo cuenta como actualización una decisión o un desenlace formal.
- **Letra: Atkinson Hyperlegible Next** (una sola familia; reserva Verdana para Gmail). Elegida
  por legibilidad en lectura continua (~11 min); TikTok Sans se descartó: es para subtítulos cortos.
- **Fotos: la del propio medio, enlazada** (`imagenes:`, 25/11/2026). El recolector toma la foto
  del RSS (media:content, media:thumbnail, enclosure; The Guardian, `thumbnail` de la API) y, si
  no hay, el extractor usa la `og:image` de la página. `entrega` pone bajo el titular la foto del
  primer enlace de *Fuentes* que tenga una, con «Foto: Medio» y enlace al artículo. Sin LLM, no se
  descarga ni se guarda en `archivo/` (el repo no engorda); solo https y sin logotipos
  (`recolector.imagen_valida`). Sin foto → la noticia va sin ella. **Tamaño** (26/11/2026: salían
  borrosas): la `og:image` de la página (~1200 px) gana a la del RSS (a veces 120–240 px), salvo
  las «branded» (logo de la BBC encima), y `ampliar_imagen()` pide la versión grande a los CDN que
  llevan el tamaño en la URL (BBC 976, Guardian 1000). Nada de reescalar con IA: inventa detalle. Las breves (Euskadi) no
  llevan. Fotos de prensa: aceptable para uso personal; si la gaceta se difunde, replantearlo.
  Nada de imágenes generadas por IA (en noticias pueden pasar por reales).
- **Audio adjunto al correo** (`audio:`, 26/11/2026; en vez de Telegram, a petición de Hodei).
  Dos voces se turnan noticia a noticia; cada noticia se sintetiza aparte y los trozos MP3 se
  pegan. Motor principal **Google Chirp 3 HD** (26/11/2026: Hodei encontró las de Edge «súper
  robóticas»; `GOOGLE_TTS_API_KEY`, clave en cabecera, nunca en la URL; ~450.000 caracteres/mes,
  dentro del millón gratis; trozos > 4.500 bytes se parten entre frases). Reserva: `edge-tts`
  (no es API oficial). Si Google falla, se rehace entero con Edge (nunca motores mezclados); si
  fallan los dos, `generar_audio()` devuelve None y el correo sale solo con texto. El MP3 va a
  `audio/` (en .gitignore), **nunca a `archivo/`** (~2 GB/año en git). El correo pasa a
  `multipart/mixed` (alternativas texto/HTML + MP3); si supera `max_mb`, sale sin audio (Gmail: 25 MB).
- **Juez = evaluador, no agente ni guardarraíl**: corre DESPUÉS de enviar y no cambia nada.
  Métricas deterministas + puntuaciones 1–5 validadas. `metricas.jsonl` tiene una línea por día
  (regenerar con --forzar la sustituye). Úsalo para comparar antes/después de cada cambio.
  Recibe `<linea_editorial>` generada desde el YAML (`juez.linea_editorial`, 02/12/2026): sin
  ella castigaba cada día en «variedad» lo que es decisión de Hodei (España primero, breves vascas).
- **Contexto antes que longitud** (02/12/2026: contexto 3/5 tres días seguidos; ese día el
  verificador recibió recortar 220 palabras + 4 siglas y no hizo ninguna de las dos). El redactor
  explica los ANTECEDENTES RECIENTES con el dossier (pueden ser posteriores a su fecha de corte) y
  el recorte nunca quita aclaraciones ni deja siglas sin explicar.
- **El lector lee de más y elige** (`candidatos_por_tema: 5` → `articulos_por_tema: 3`):
  regiones distintas primero y, tras leer, se prefieren los que dan texto completo
  (`completo`, ≥ `palabras_minimas_texto`); los de muro de pago o bloqueados quedan de reserva.
  Los de `dominios_de_pago` (El País, Le Monde, SCMP, La Jornada: 403/402 a diario) van al final
  de la cola de candidatos (30/11/2026); siguen en `fuentes:` para el editor.
- **Versión y recordatorios en el log** (30/11/2026: los cambios del 27/11 estuvieron 3 días sin
  subir y nadie lo vio). Cada edición registra «Versión <commit> · N temas · palabras…».
  `recordatorios:` (fecha `desde` + texto) sale en el log y en el pie de la gaceta (tras `---`,
  que el audio no lee): caducidad de la prueba de Google Cloud y del token de cron-job.org.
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
  última edición de `archivo/` entera y los titulares de los días previos (≤ `memoria_dias`) y marca cada candidato como nuevo,
  actualización o repetido. Los repetidos salen y entran los de reserva; las actualizaciones
  llegan al redactor en `<seguimientos>` para titular por la novedad. Reacciones, análisis o
  bolsa sobre un hecho ya contado = repetido; en caso de duda, repetido. **Compara acontecimientos,
  no asuntos** y **para descartar debe citar el titular publicado** que ya lo contó; el código lo
  comprueba (`_titular_publicado`) y si no existe, el tema se queda (27/11/2026: descartó el
  último debate electoral porque la campaña ya había salido, sin que nadie hubiera contado el debate). Si falla o no hay
  edición anterior, la gaceta sigue sin filtrar. `entrega.edicion_anterior()` busca el archivo.
- **Diversidad de fuentes**: `elegir_articulos` toma artículos de medios distintos por tema. Las fuentes
  mezclan a propósito líneas editoriales (izquierda–derecha) y países, con el País Vasco incluido.
  **Sin medios con sede en Oriente Medio** (decisión de Hodei: no reintroducir Al Jazeera, etc.).
- **Ventana por fuente** (30/11/2026): las revistas que publican poco (Nature, Science, Quanta, Carbon Brief) daban 0 noticias casi a diario con 26 h; llevan su propia `ventana_horas` en `fuentes:`. El archivista evita repetir lo ya contado.
- **Reintentos con backoff en la descarga de feeds** (`reintentos_feed`): hay servidores intermitentes.
- **Reintentos en el LLM con un decorador** (`llm.ConReintentos`, envuelve cualquier backend):
  20 s y 40 s (`reintentos_llm`, `espera_llm_segundos`). Solo para lo pasajero: credenciales,
  plan agotado, timeouts y errores 4xx del SDK no se reintentan (`ErrorLLM.reintentable`).
- **El editor jefe tiene plan B**: es el único agente sin el que no hay gaceta. Si falla, se
  reintenta con `editor_rescate_por_fuente` titulares por fuente (conserva los ids originales).
  `max_items_por_fuente: 15` (con 25 llegaba a ~200k tokens, cerca del límite de contexto).
- **The Guardian solo por su API oficial** (`GUARDIAN_API_KEY`). La clave nunca debe aparecer en los logs:
  `descargar_feed` la tapa en los mensajes de error.
- **Modelos**: Haiku para tareas mecánicas (selección, archivista, verificación), Sonnet para el sesgo
  (analista y guardarraíl), Opus para redactar.
  IDs válidos: `claude-haiku-5-5`, `claude-sonnet-5-5`, `claude-opus-5-5`.
- **`fecha_larga()` es manual** (listas de días/meses) a propósito: no depender del locale del servidor.

## Horario (detalle delicado)
GitHub Actions solo entiende UTC. El workflow dispara a 05:25 y 06:25 UTC (+ respaldo a 07:25 y
rescate a 09:15 UTC), porque GitHub no garantiza los `schedule`: el 25/11/2026 no saltó ninguno a
su hora y llegaron a las 16:51 y 18:28 de Madrid. Todos usan `--franja 7-24`: nunca antes de las
7:00 de Madrid (en invierno el de 05:25 UTC cae a las 6:25 y no hace nada) y sin tope por arriba,
para que un disparo retrasado genere la edición en vez de perderse. La comprobación de "ya existe
`archivo/HOY.md`" hace que solo una ejecución trabaje. Si tocas esto, revisa ambos casos
(UTC+1 y UTC+2). El disparo manual (`workflow_dispatch`) usa `--forzar`.
**Disparo externo** (26/11/2026: ese día GitHub no lanzó ninguno de los cron de la mañana): cron-job.org
llama a la API `workflow_dispatch` con `inputs.forzar: "false"` (franja y guarda normales). El token
es de Hodei y vive solo en cron-job.org (fine-grained, *Actions: read and write*, este repo). `concurrency:
gaceta` evita dos ejecuciones simultáneas; los cron de GitHub quedan como respaldo.
Del 27 al 30/11/2026 cron-job.org disparó 4/4 días a las 7:15 Madrid (correo hacia las 7:24),
y los cron de GitHub saltaron entre las 14:25 y las 18:55 UTC (7–12 h tarde). Se mantienen:
una edición tarde es mejor que ninguna si cron-job.org falla, y sin trabajo duran ~30 s.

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
- Secrets actuales: `CLAUDE_CODE_OAUTH_TOKEN`, `GUARDIAN_API_KEY`, opcionales `ANTHROPIC_API_KEY`, `GOOGLE_TTS_API_KEY`, SMTP_* y TELEGRAM_*.

## Al añadir algo, actualiza también
- `README.md` (uso y tabla de agentes) si cambia el comportamiento visible.
- `config.yaml` comentado si hay parámetros nuevos.
- `requirements.txt` si añades dependencias (evita dependencias pesadas sin necesidad).

## Estado actual y tarea en curso (al cerrar la sesión del 26/11/2026)
**Hecho: voces de Google (Chirp 3 HD) funcionando** (26/11/2026). Proyecto de Google Cloud
`gaceta-maranon`, clave restringida a Cloud Text-to-Speech API (sin restricción de aplicación:
las IP de Actions cambian), secret `GOOGLE_TTS_API_KEY`. La primera prueba dio un 503 suelto y
cayó entera a Edge: por eso `_pedir_google()` reintenta 429/5xx/timeouts (`reintentos_google`).
Segunda prueba: «Audio generado con Google» (4,1 MB, ~16 min).
- **Prueba gratuita de Google Cloud (300 $) caduca hacia el 24/02/2027**: antes, activar la
  cuenta completa o la API dejará de responder (el audio caería a Edge, sin romper nada).
- Voces elegidas por Hodei (26/11): Enceladus + Despina intercaladas, a 1.15 (de 18 probadas).
- Opcional: la clave también en `.env` local (y `SMTP_PASSWORD` real) para probar desde el PC.

**Hecho el 26/11/2026, pendiente de ver en la edición real del 27/11** (primera con todo):
- Disparo externo de cron-job.org a las 7:05 Madrid (token fine-grained de Hodei, *Actions: read
  and write*; apuntar su caducidad). Comprobar que la edición llegó sola y a su hora.
- Longitud: log «Verificador: X → Y palabras», Y ≲ 2.420, y cabecera «11 min de lectura».
- Fotos nítidas (og:image y versión grande de BBC/Guardian).
- Correo con MP3 adjunto (~15 min, dos voces turnándose).
- El juez del 26/11 pidió más variedad (demasiado Euskadi/local, poca América Latina, cultura
  y deportes): idea a valorar con Hodei, no hecha.

## Ideas pendientes (roadmap)
- Herramienta `buscar_mas(tema)` para el redactor cuando un tema tenga una sola fuente.
- Canal de entrega: email activo (secrets SMTP_* en GitHub); Telegram listo si se añaden sus secrets.
- Audio también por Telegram (`sendAudio`) si algún día se activa ese canal; hoy va adjunto al
  correo. WhatsApp descartado: solo es automatizable con la API oficial de Meta; las librerías no
  oficiales arriesgan el bloqueo del número.

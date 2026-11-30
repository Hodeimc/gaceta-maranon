# 🗞️ Gaceta Marañón

Agente de IA que cada mañana lee unos 60 medios gratuitos y fiables de distintos países y te
envía un resumen en español de lo que pasa en el mundo (unos 7 minutos de lectura, con España primero), con
enlaces a las fuentes.

## Cómo funciona (pipeline multiagente)

```
 Recolector ─► Dedup ─► Editor jefe ─► Archivista ─► Lector ─► Analista de sesgo
  (RSS,        (sin      (Haiku: elige   (Haiku: quita  (lee 5     (Sonnet: lenguaje
  ~700 tit.)   LLM)      8+10 temas)     lo publicado   medios,    cargado, encuadre,
                                         sin novedad)   se queda   omisiones → alertas)
                                                        con 3)
     ─► Redactor ─► Verificador ─► Guardarraíl ─► Corrector ─► Repartidor ─► Juez
        (Opus:       (Haiku:        (Sonnet:        (Sonnet:      (archivo /
        hechos +     contrasta      audita la       aplica las    email /
        contexto)    cada dato)     neutralidad)    sugerencias)  Telegram)    (mide la
                                                                                 edición)
```

| Agente | Archivo | Qué hace |
|---|---|---|
| Recolector | `gaceta/recolector.py` | Descarga los feeds en paralelo y filtra las últimas 26 h. Si una fuente cae, sigue con el resto. |
| Deduplicador | `gaceta/dedup.py` | Quita URLs repetidas y titulares casi idénticos (Jaccard) para no gastar tokens. |
| Editor jefe | `gaceta/agentes.py` | Agrupa titulares del mismo hecho y elige los 8 temas más relevantes, con prioridad para España (mínimo 3) y como mucho 1 noticia por continente fuera de Europa y EE. UU. Devuelve JSON validado contra un schema. Elige 10 de reserva por si el archivista descarta alguno. |
| Archivista | `gaceta/agentes.py` | **Agente.** Lee la edición anterior (`archivo/`) y los titulares de los días previos, y descarta los temas ya publicados sin novedad: compara *acontecimientos*, no asuntos (un debate es nuevo aunque la campaña ya saliera) y, para descartar, tiene que citar el titular publicado que ya lo contó (el código comprueba que existe). Si hay una actualización real (decisión, desenlace, giro), el tema pasa como *seguimiento* y el redactor lo titula por la novedad. |
| Lector | `gaceta/extractor.py` | Para cada tema, intenta leer 5 artículos **de medios y regiones distintos** y se queda con los 3 que dan texto completo (los de muro de pago quedan de reserva). |
| Analista de sesgo | `gaceta/agentes.py` | **Agente.** Compara cómo cuenta cada medio el mismo hecho y detecta lenguaje cargado, encuadre, omisiones, atribución asimétrica y opinión presentada como hecho. Sus alertas pasan al redactor. |
| Redactor | `gaceta/agentes.py` | Escribe la gaceta con los hechos del dossier y aclara el contexto que un lector general puede no conocer (dónde está un lugar, qué es un grupo): tono neutro, discrepancias señaladas, fuentes enlazadas. Evita reproducir el sesgo señalado por el analista. |
| Verificador | `gaceta/agentes.py` | Contrasta cifras, nombres y fechas con las fuentes y corrige lo que no esté respaldado. Conserva el contexto de fondo si es correcto y quita el dudoso o que pueda haber cambiado. Si la edición se pasa de longitud, la recorta en la misma llamada. |
| Guardarraíl de neutralidad | `gaceta/agentes.py` | **Guardarraíl.** Audita el texto final. No reescribe ni bloquea: si ve problemas, avisa en el log. |
| Editor de breves | `gaceta/agentes.py` | Mira solo los medios vascos y elige 2 breves para la sección **Euskadi** (sin repetir la portada; también pasan por el archivista). |
| Editor de buenas noticias | `gaceta/agentes.py` | Busca entre todos los titulares al menos 2 hechos positivos y verificables (ciencia, naturaleza, logros sociales). Van al final como **extensión**: no quitan palabras a las demás noticias. |
| Corrector de neutralidad | `gaceta/agentes.py` | Convierte los avisos del guardarraíl en sustituciones frase a frase. El código solo aplica las seguras: no puede añadir cifras, enlaces ni tocar las fuentes. |
| Juez | `gaceta/juez.py` | **Evaluador.** Tras enviar, mide la edición: métricas (fuentes, regiones, % de texto completo, repetidos, sesgo…) y nota de 1 a 5 en claridad, contexto, neutralidad y variedad. Histórico en `archivo/metricas.jsonl`. |
| Repartidor | `gaceta/entrega.py` | Guarda `archivo/AAAA-MM-DD.md/.html` y lo envía por email (HTML con estilo de periódico) o Telegram. Cada noticia lleva la foto principal de una de sus fuentes (del RSS o la `og:image` de la página), con crédito y enlace al artículo; se enlaza, no se guarda (`imagenes:` en `config.yaml`). Guarda también el informe interno `AAAA-MM-DD.sesgo.json`. Adjunta al correo la edición en audio (MP3, ~15 min) que crea `gaceta/audio.py` con `edge-tts` (gratis; si falla, el correo sale solo con texto; `audio:` en `config.yaml`). |

### ¿Agente o guardarraíl?
- Un **agente** razona y produce información nueva que cambia lo que hace la etapa siguiente. El
  analista de sesgo es un agente: sus alertas hacen que el redactor escriba de otra forma.
- Un **guardarraíl** valida una entrada o una salida sin aportar contenido. El auditor de
  neutralidad es un guardarraíl: mira el texto final y avisa, pero nunca lo reescribe ni frena el envío.
  Quien corrige es el **corrector**, una etapa aparte: el LLM propone cambios y el código decide
  cuáles aplica.

Las alertas son de uso interno: el lector no las ve. Se revisan en el log o en `archivo/AAAA-MM-DD.sesgo.json`.

### Backends: suscripción Pro o API (`backend:` en `config.yaml`)
`gaceta/llm.py` es un *adaptador*. Los agentes llaman a `texto()` y `estructurado()` sin saber qué hay detrás:
- **`suscripcion`** (por defecto): llama a `claude -p` (Claude Code en modo headless) con tu
  plan Pro. **No cuesta dinero de API, pero cada edición gasta de los límites de 5 h y semanal
  del plan** (~130k tokens). Revisa el consumo con `/usage` en Claude Code.
- **`api`**: usa el SDK con `ANTHROPIC_API_KEY` y se paga por token en <https://platform.claude.com>.

### Fuentes (editables en `config.yaml`)
Unas 60 fuentes gratuitas, mezcladas a propósito por país y por línea editorial para que el analista
de sesgo pueda comparar cómo cuenta cada medio el mismo hecho:
- **Servicio público y multilaterales:** BBC (inglés y Mundo), DW (inglés y español), France 24 (inglés y español), NPR, ABC Australia y ONU Noticias.
- **Internacional:** The Guardian (vía API), Le Monde, Euronews, Politico Europe, The Hindu, Fox News, Africanews, Kyiv Independent, The Independent, RFI Español, Meduza (rusa independiente, con sede en Letonia) y CNBC.
- **Asia:** South China Morning Post, Japan Times y CNA.
- **Latinoamérica:** Infobae, Clarín, El Tiempo y La Jornada.
- **España:** elDiario.es, infoLibre, El País, La Vanguardia, 20minutos, Europa Press, El Confidencial, El Mundo, El Español, ABC, La Razón, The Objective, Cinco Días y Expansión; regionales: Ara y Heraldo.
- **País Vasco:** Naiz, El Correo, Diario Vasco y Berria (en euskera).
- **Ciencia, clima y tecnología:** Nature, Science, Quanta Magazine, Phys.org, The Conversation, NASA, Carbon Brief, Inside Climate News, Ars Technica y MIT Technology Review.

Ninguna exige suscripción. Cuando un artículo está tras un muro de pago, se usa el resumen del RSS.
No hay medios con sede en Oriente Medio, por decisión editorial. Reuters y AP no figuran porque no
tienen RSS público. RTVE y EITB tampoco, porque sus RSS están abandonados. Otros (El Periódico, Deia, Noticias de
Gipuzkoa, Levante-EMV, elEconomista, New Scientist) bloquean a clientes automáticos y no se fuerza.

**The Guardian** bloquea su RSS a clientes automáticos. Se lee con su API oficial gratuita, que
devuelve además el texto completo. Pide una clave en <https://open-platform.theguardian.com/access/>
y ponla en `GUARDIAN_API_KEY`, en `.env` y en los secrets de GitHub. Sin clave, esa fuente se salta y
aparece en la nota de fuentes no disponibles.

Si un feed falla, el recolector reintenta 2 veces, esperando 1 s y luego 2 s (`reintentos_feed`).
Las llamadas al LLM también reintentan lo pasajero (20 s y 40 s, `reintentos_llm`). Si el editor
jefe falla, se reintenta con menos titulares por fuente (`editor_rescate_por_fuente`). Y si a
media mañana no hay edición, un cron de rescate en GitHub Actions la genera.
Algunos servidores, como Euronews, rechazan peticiones de forma intermitente.

## Puesta en marcha (local, 5 min)

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env        # datos de email (y ANTHROPIC_API_KEY solo si usas backend: api)
# backend suscripcion: instala Claude Code e inicia sesión con tu cuenta Pro (`claude`)
python -m gaceta check-feeds        # ✓/✗ por fuente
python -m gaceta audio              # MP3 de la edición ya guardada de hoy (gratis, sin LLM)
python -m gaceta reenviar           # reenvía por correo la edición guardada + audio (sin LLM)
python -m gaceta --solo-recoger     # cuenta titulares, sin llamar al LLM
python -m gaceta --sin-envio        # genera archivo/HOY.html sin enviarlo
python -m gaceta --forzar           # edición completa + envío
```

**Email con Gmail:** activa la verificación en 2 pasos → *Contraseñas de aplicación* →
genera una y ponla en `SMTP_PASSWORD`.

**Telegram (opcional):** habla con @BotFather → `/newbot` → token. Escribe algo a tu bot y abre
`https://api.telegram.org/bot<TOKEN>/getUpdates` para ver tu `chat_id`. Pon `telegram: true` en `config.yaml`.

## Que llegue sola cada mañana a las 8:00 (GitHub Actions, gratis)

1. Crea un repositorio **privado** en GitHub y sube esta carpeta.
2. En tu PC ejecuta `claude setup-token` y copia el token que genera (va ligado a tu suscripción;
   no lo compartas).
3. *Settings → Secrets and variables → Actions → New repository secret*: añade
   `CLAUDE_CODE_OAUTH_TOKEN` (el token del paso 2), `GUARDIAN_API_KEY` y, si quieres recibirla por email, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `EMAIL_TO`, y `GOOGLE_TTS_API_KEY` para que el audio use las voces naturales de Google (Chirp 3 HD; sin ella, edge-tts)
   (y los de Telegram si los usas). `ANTHROPIC_API_KEY` solo hace falta con `backend: api`.
4. Pestaña *Actions* → «Gaceta Marañón (diaria)» → **Run workflow** para probarla ya.

El workflow se dispara a las 05:25 y 06:25 UTC (más un respaldo a las 07:25 y un rescate a las
09:15 UTC). El flag `--franja 7-24` hace que nunca trabaje antes de las 7:00 de Madrid y la guarda
de «ya existe la edición de hoy» que solo trabaje una vez: funciona igual en horario de verano y
de invierno y la gaceta llega hacia las 7:30. GitHub no garantiza la hora de los cron (a veces los
retrasa horas); sin tope por arriba, un disparo tardío genera la edición en vez de perderse. Cada
edición se guarda en `archivo/` con un commit, y así tienes una hemeroteca.

**Disparo externo (el principal):** como GitHub llega a saltarse todos los cron de un día, un
servicio gratuito, [cron-job.org](https://cron-job.org), llama cada mañana a la API de GitHub para
lanzar el workflow al minuto:
`POST https://api.github.com/repos/Hodeimc/gaceta-maranon/actions/workflows/gaceta.yml/dispatches`
con cuerpo `{"ref":"main","inputs":{"forzar":"false"}}` y cabeceras `Authorization: Bearer <token>`,
`Accept: application/vnd.github+json`. El token es *fine-grained*, solo para este repo y con
permiso *Actions: read and write* (caduca: renuévalo en GitHub y en cron-job.org). Con
`forzar: false` respeta la franja y la guarda de «ya existe», y `concurrency` impide dos
ejecuciones a la vez, así que los cron de GitHub quedan de respaldo sin gastar de más.

*Alternativa en tu ordenador:* `crontab -e` → `25 7 * * * cd /ruta/gaceta-maranon && .venv/bin/python -m gaceta`

## Coste aproximado
Cada edición hace 5 llamadas al LLM: unos 25k tokens con Haiku (selección), unos 35k con Sonnet
(análisis de sesgo), unos 35k con Opus (redacción), unos 37k con Haiku (verificación) y unos 3k
con Sonnet (guardarraíl). Son unos 130k tokens al día.
- Con `backend: suscripcion` no se paga API, pero consume de tu plan Pro. Si gasta demasiado,
  pon `modelo_redaccion: "claude-sonnet-5-5"`.
- Con `backend: api` salen unos 0,30–0,45 $ al día (consulta <https://www.anthropic.com/pricing>).
- Para abaratarlo: `analizar_sesgo: false`, `guardarrail_neutralidad: false`, `verificar: false`,
  `num_temas: 8` o `palabras_por_articulo: 400`.

## Personalizar
- **Secciones, número de temas, extensión** → `config.yaml` (`palabras_min`/`palabras_max`: el
  redactor reparte el máximo entre los temas; las líneas de fuentes no cuentan).
- **Criterio editorial** → `PROMPT_EDITOR` en `gaceta/agentes.py` (p. ej. dar más peso a tecnología o al País Vasco).
- **Estilo de redacción** → `PROMPT_REDACTOR`.
- **Qué se considera sesgo** → `PROMPT_ANALISTA_SESGO` y `PROMPT_GUARDARRAIL`.
- **Añadir medios** → añade una línea a `fuentes:` y ejecuta `check-feeds`.

## Tests
```bash
python tests/test_offline.py     # flujo completo con feeds y LLM simulados, sin red ni coste
```

## Ideas para seguir aprendiendo
- Memoria entre días: pasar al editor los titulares de ayer para que priorice novedades y marque «seguimiento».
- Agente con herramientas libres: dejar que el redactor llame a `buscar_mas(tema)` si un tema tiene una sola fuente.
- Evaluación: un agente juez que puntúe cada edición (cobertura, neutralidad, errores) y guarde métricas.
  Los `archivo/*.sesgo.json` ya son una primera serie de datos.

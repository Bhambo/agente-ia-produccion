# Agente IA en producción

Un agente con herramientas servido como web de chat: FastAPI en el servidor, una página HTML sin dependencias
en el navegador y Claude (Haiku 5.5) decidiendo cuándo usar cada herramienta.

Es el último paso de una serie de ejercicios sobre agentes: el mismo agente que antes corría en una terminal,
ahora preparado para enseñarlo por un enlace a cualquiera.

## Herramientas del agente

| Tool | Qué hace |
|---|---|
| `obtener_clima` | Tiempo actual de una ciudad (wttr.in) |
| `buscar_wikipedia` | Resumen de un artículo de la Wikipedia en español |
| `guardar_nota` / `listar_notas` | Notas de texto de cada visitante, guardadas en disco |

## Cómo correrlo

```bash
pip install -r requirements.txt
cp .env.example .env          # pon tu ANTHROPIC_API_KEY
uvicorn main:app --reload     # http://localhost:8000
```

`Procfile` lo deja listo para Railway, Render o similares.

## Qué lo hace apto para un enlace público

Un agente detrás de un enlace abierto tiene dos riesgos: que unos visitantes vean lo de otros y que alguien
agote el crédito de la API. Por eso:

- **Cada visitante tiene su conversación y sus notas**, separadas por una cookie de sesión aleatoria.
  `/reset` solo reinicia la propia.
- **Límites**: mensajes por minuto y por IP, 2000 caracteres por mensaje, 20 turnos por conversación, como mucho
  6 rondas de herramientas por mensaje, 500 conversaciones en memoria y 50 notas por visitante.
- **El bucle del agente siempre termina**: trata `max_tokens`, `refusal` y `pause_turn`, no solo `end_turn` y
  `tool_use` (con solo esos dos, una respuesta cortada por longitud volvía a llamar a la API sin fin).
- **Las notas no pueden salirse de su carpeta**: el título lo escribe el modelo y un usuario puede inducirlo
  a poner rutas, así que el nombre de fichero se sanea.
- **Nada bloquea al resto**: cliente asíncrono de Anthropic y herramientas de red y disco en hilos aparte.

Las conversaciones viven en memoria: se pierden al reiniciar y valen para un solo proceso. Para algo más
serio, iría a Redis o a una base de datos.

## Tests

```bash
pip install -r requirements-dev.txt
pytest tests
```

Usan un cliente de Claude simulado, así que no gastan crédito: comprueban el bucle (respuesta normal,
`max_tokens`, rechazo, tope de herramientas), el aislamiento entre visitantes, las notas con rutas maliciosas
y los límites.

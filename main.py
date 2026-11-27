"""
06 — Agente en Producción

Servidor FastAPI que expone un agente con tools (clima, Wikipedia y notas) como una web de chat.

Endpoints:
  GET  /          → sirve el frontend (index.html)
  POST /chat      → envía un mensaje y devuelve la respuesta del agente en JSON
  POST /reset     → empieza una conversación nueva (solo la de quien lo pide)
  GET  /health    → comprueba que el servidor está vivo

Pensado para enseñarse por un enlace público, así que cada visitante tiene su propia conversación y sus
propias notas, y hay límites para que nadie pueda agotar el crédito de la API.
"""

import asyncio
import datetime
import json
import os
import re
import secrets
import time
import urllib.parse
import urllib.request
from collections import OrderedDict, defaultdict
from pathlib import Path

import anthropic
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

load_dotenv()

# ============================================================================
# CONFIGURACIÓN
# ============================================================================

MODELO = os.environ.get("MODELO", "claude-haiku-5-5")
MAX_MENSAJE = 2000            # caracteres por mensaje del usuario
MAX_TURNOS = 20               # mensajes del usuario por conversación antes de empezar otra
MAX_PASOS_TOOLS = 6           # rondas de tools por mensaje (evita bucles)
MAX_SESIONES = 500            # conversaciones en memoria; se descartan las más antiguas
MENSAJES_POR_MINUTO = int(os.environ.get("MENSAJES_POR_MINUTO", "10"))  # por IP
MAX_NOTAS = 50                # notas por visitante
MAX_NOTA = 5000               # caracteres por nota

app = FastAPI(title="Agente IA en Producción")
cliente = anthropic.AsyncAnthropic()

CARPETA_NOTAS = Path(__file__).parent / "notas"
CARPETA_NOTAS.mkdir(exist_ok=True)

# Conversaciones por visitante (cookie de sesión), en memoria: se pierden al reiniciar el servidor.
sesiones: "OrderedDict[str, list]" = OrderedDict()
_peticiones: defaultdict = defaultdict(list)

# ============================================================================
# TOOLS
# ============================================================================


def obtener_clima(ciudad: str) -> dict:
    try:
        url = f"https://wttr.in/{urllib.parse.quote(ciudad)}?format=j1"
        req = urllib.request.Request(url, headers={"User-Agent": "agente-ia/1.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())
        current = data["current_condition"][0]
        return {
            "ciudad": ciudad,
            "temperatura_c": current["temp_C"],
            "sensacion_c": current["FeelsLikeC"],
            "descripcion": current["weatherDesc"][0]["value"],
            "humedad": current["humidity"],
            "viento_kmh": current["windspeedKmph"],
        }
    except Exception as e:
        return {"error": str(e)}


def buscar_wikipedia(termino: str) -> dict:
    try:
        termino_encoded = urllib.parse.quote(termino.replace(" ", "_"))
        url = f"https://es.wikipedia.org/api/rest_v1/page/summary/{termino_encoded}"
        req = urllib.request.Request(url, headers={"User-Agent": "agente-ia/1.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())
        return {
            "titulo": data.get("title", termino),
            "resumen": data.get("extract", "Sin resumen disponible"),
            "url": data.get("content_urls", {}).get("desktop", {}).get("page", ""),
        }
    except Exception as e:
        return {"error": str(e)}


def _carpeta_de(sesion: str) -> Path:
    carpeta = CARPETA_NOTAS / sesion
    carpeta.mkdir(exist_ok=True)
    return carpeta


def guardar_nota(sesion: str, titulo: str, contenido: str) -> dict:
    """Guarda una nota en la carpeta del visitante. El nombre de fichero nunca sale del título tal cual:
    el título lo escribe el modelo y un usuario puede inducirlo a poner rutas como '../../'."""
    carpeta = _carpeta_de(sesion)
    if len(list(carpeta.glob("*.txt"))) >= MAX_NOTAS:
        return {"error": f"Límite de {MAX_NOTAS} notas alcanzado"}
    seguro = re.sub(r"[^A-Za-z0-9_-]", "_", titulo)[:30].strip("_") or "nota"
    nombre = f"{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{seguro}.txt"
    (carpeta / nombre).write_text(f"# {titulo[:200]}\n\n{contenido[:MAX_NOTA]}", encoding="utf-8")
    return {"ok": True, "archivo": nombre}


def listar_notas(sesion: str) -> dict:
    archivos = sorted(_carpeta_de(sesion).glob("*.txt"))
    notas = [
        {
            "archivo": f.name,
            "modificado": datetime.datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
        }
        for f in archivos
    ]
    return {"notas": notas, "total": len(notas)}


TOOLS = [
    {
        "name": "obtener_clima",
        "description": "Obtiene el clima actual de una ciudad.",
        "input_schema": {
            "type": "object",
            "properties": {"ciudad": {"type": "string"}},
            "required": ["ciudad"],
        },
    },
    {
        "name": "buscar_wikipedia",
        "description": "Busca información sobre un tema en Wikipedia en español.",
        "input_schema": {
            "type": "object",
            "properties": {"termino": {"type": "string"}},
            "required": ["termino"],
        },
    },
    {
        "name": "guardar_nota",
        "description": "Guarda una nota de este usuario.",
        "input_schema": {
            "type": "object",
            "properties": {
                "titulo": {"type": "string"},
                "contenido": {"type": "string"},
            },
            "required": ["titulo", "contenido"],
        },
    },
    {
        "name": "listar_notas",
        "description": "Lista las notas guardadas por este usuario.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
]

SYSTEM = """Eres un asistente operativo accesible desde la web.
Tienes tools para consultar el clima, buscar en Wikipedia y gestionar las notas del usuario.
Úsalas cuando sean útiles. Responde siempre en español, de forma concisa y útil."""


async def ejecutar_tool(sesion: str, nombre: str, inputs: dict) -> str:
    """Las tools hacen E/S bloqueante (red y disco): en un hilo para no frenar al resto de visitantes."""
    try:
        if nombre == "obtener_clima":
            resultado = await asyncio.to_thread(obtener_clima, str(inputs.get("ciudad", "")))
        elif nombre == "buscar_wikipedia":
            resultado = await asyncio.to_thread(buscar_wikipedia, str(inputs.get("termino", "")))
        elif nombre == "guardar_nota":
            resultado = await asyncio.to_thread(
                guardar_nota, sesion, str(inputs.get("titulo", "")), str(inputs.get("contenido", ""))
            )
        elif nombre == "listar_notas":
            resultado = await asyncio.to_thread(listar_notas, sesion)
        else:
            resultado = {"error": f"Tool desconocida: {nombre}"}
    except Exception as e:
        resultado = {"error": str(e)}
    return json.dumps(resultado, ensure_ascii=False)


# ============================================================================
# AGENTE
# ============================================================================


def _texto(contenido) -> str:
    # Claude Haiku 5.5 puede empezar la respuesta con bloques de razonamiento: leer por tipo, no por posición
    return "\n".join(b.text for b in contenido if b.type == "text").strip()


async def generar_respuesta(sesion: str, mensaje: str) -> dict:
    """Ejecuta el bucle del agente para un mensaje. El historial solo se amplía (nunca se edita), y se
    devuelven al modelo los bloques tal cual, incluidos los de razonamiento."""
    historial = sesiones[sesion]
    historial.append({"role": "user", "content": mensaje})
    tools_usadas: list[str] = []

    for _ in range(MAX_PASOS_TOOLS):
        respuesta = await cliente.messages.create(
            model=MODELO,
            max_tokens=16000,
            output_config={"effort": "low"},  # chat sencillo: menos razonamiento, más rápido y barato
            system=SYSTEM,
            tools=TOOLS,
            messages=historial,
        )
        historial.append({"role": "assistant", "content": respuesta.content})

        if respuesta.stop_reason == "refusal":
            return {"texto": "No puedo ayudar con esa petición.", "tools": tools_usadas}
        if respuesta.stop_reason == "max_tokens":
            texto = _texto(respuesta.content)
            return {"texto": (texto + "\n\n[Respuesta cortada por longitud]").strip(), "tools": tools_usadas}
        if respuesta.stop_reason == "pause_turn":
            continue  # turno pausado por el servidor: reenviar para que continúe
        if respuesta.stop_reason != "tool_use":
            return {"texto": _texto(respuesta.content), "tools": tools_usadas}

        resultados = []
        for bloque in respuesta.content:
            if bloque.type == "tool_use":
                tools_usadas.append(bloque.name)
                resultados.append({
                    "type": "tool_result",
                    "tool_use_id": bloque.id,
                    "content": await ejecutar_tool(sesion, bloque.name, bloque.input),
                })
        historial.append({"role": "user", "content": resultados})

    return {"texto": "He necesitado demasiados pasos para esto. Prueba a pedirlo de otra forma.",
            "tools": tools_usadas}


# ============================================================================
# SESIONES Y LÍMITES
# ============================================================================


def _sesion(request: Request, response: Response, nueva: bool = False) -> str:
    """Cada navegador tiene su conversación, identificada por una cookie aleatoria."""
    sid = request.cookies.get("sid", "")
    if nueva or not re.fullmatch(r"[A-Za-z0-9_-]{32,64}", sid) or sid not in sesiones:
        sid = secrets.token_urlsafe(32)
        response.set_cookie("sid", sid, httponly=True, samesite="lax", secure=request.url.scheme == "https")
    sesiones.setdefault(sid, [])
    sesiones.move_to_end(sid)
    while len(sesiones) > MAX_SESIONES:
        sesiones.popitem(last=False)
    return sid


def _limitar(request: Request) -> None:
    ip = request.client.host if request.client else "?"
    ahora = time.time()
    _peticiones[ip] = [t for t in _peticiones[ip] if ahora - t < 60]
    if len(_peticiones[ip]) >= MENSAJES_POR_MINUTO:
        raise HTTPException(status_code=429, detail="Demasiados mensajes. Espera un minuto.")
    _peticiones[ip].append(ahora)


# ============================================================================
# ENDPOINTS
# ============================================================================


class MensajeRequest(BaseModel):
    mensaje: str = Field(min_length=1, max_length=MAX_MENSAJE)


@app.get("/", response_class=HTMLResponse)
async def frontend():
    return HTMLResponse(content=(Path(__file__).parent / "index.html").read_text(encoding="utf-8"))


@app.post("/chat")
async def chat(req: MensajeRequest, request: Request, response: Response):
    _limitar(request)
    sesion = _sesion(request, response)
    turnos = sum(1 for m in sesiones[sesion] if m["role"] == "user" and isinstance(m["content"], str))
    if turnos >= MAX_TURNOS:
        sesion = _sesion(request, response, nueva=True)
    try:
        resultado = await generar_respuesta(sesion, req.mensaje)
    except anthropic.RateLimitError:
        raise HTTPException(status_code=503, detail="El servicio está saturado. Prueba en un momento.")
    except (anthropic.APIStatusError, anthropic.APIConnectionError):
        sesiones.pop(sesion, None)  # un historial a medias no se puede reenviar: empezar de cero
        raise HTTPException(status_code=502, detail="No se pudo contactar con el modelo.")
    if turnos >= MAX_TURNOS:
        resultado["texto"] = "(Conversación nueva: la anterior era demasiado larga.)\n\n" + resultado["texto"]
    return resultado


@app.post("/reset")
async def reset(request: Request, response: Response):
    _sesion(request, response, nueva=True)
    return {"ok": True, "mensaje": "Conversación reiniciada"}


@app.get("/health")
async def health():
    return {"ok": True}

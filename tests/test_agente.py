"""
Tests del servidor con un cliente de Claude simulado: no gastan crédito de la API y permiten forzar
los casos difíciles (respuesta cortada, rechazo, bucles de tools).
"""
import os
from types import SimpleNamespace as NS

os.environ.setdefault("ANTHROPIC_API_KEY", "test-no-se-usa")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402


def texto(t):
    return NS(type="text", text=t)


def tool(nombre, entrada, id_="tu_1"):
    return NS(type="tool_use", name=nombre, input=entrada, id=id_)


class ClienteFalso:
    """Devuelve las respuestas del guion en orden y guarda cada petición."""

    def __init__(self, guion):
        self.guion = list(guion)
        self.peticiones = []
        self.messages = self

    async def create(self, **kwargs):
        self.peticiones.append(kwargs)
        if not self.guion:
            raise AssertionError("se ha llamado a la API más veces de las previstas")
        return self.guion.pop(0)


@pytest.fixture(autouse=True)
def limpio(tmp_path, monkeypatch):
    main.sesiones.clear()
    main._peticiones.clear()
    monkeypatch.setattr(main, "CARPETA_NOTAS", tmp_path)
    yield


def usar(monkeypatch, guion):
    falso = ClienteFalso(guion)
    monkeypatch.setattr(main, "cliente", falso)
    return falso


def test_respuesta_normal_y_modelo_actual(monkeypatch):
    falso = usar(monkeypatch, [NS(stop_reason="end_turn", content=[NS(type="thinking"), texto("Hola")])])
    r = TestClient(main.app).post("/chat", json={"mensaje": "hola"})
    assert r.json()["texto"] == "Hola"
    assert falso.peticiones[0]["model"] == "claude-haiku-5-5"


def test_max_tokens_no_entra_en_bucle(monkeypatch):
    falso = usar(monkeypatch, [NS(stop_reason="max_tokens", content=[texto("Empiezo a")])])
    r = TestClient(main.app).post("/chat", json={"mensaje": "algo largo"})
    assert "cortada" in r.json()["texto"]
    assert len(falso.peticiones) == 1


def test_rechazo_del_modelo(monkeypatch):
    usar(monkeypatch, [NS(stop_reason="refusal", content=[])])
    r = TestClient(main.app).post("/chat", json={"mensaje": "x"})
    assert r.json()["texto"] == "No puedo ayudar con esa petición."


def test_tools_con_tope_de_pasos(monkeypatch):
    bucle = [NS(stop_reason="tool_use", content=[tool("listar_notas", {}, f"t{i}")])
             for i in range(main.MAX_PASOS_TOOLS)]
    falso = usar(monkeypatch, bucle)
    r = TestClient(main.app).post("/chat", json={"mensaje": "x"})
    assert "demasiados pasos" in r.json()["texto"]
    assert len(falso.peticiones) == main.MAX_PASOS_TOOLS


def test_conversaciones_separadas_por_visitante(monkeypatch):
    falso = usar(monkeypatch, [NS(stop_reason="end_turn", content=[texto("a")]),
                               NS(stop_reason="end_turn", content=[texto("b")])])
    TestClient(main.app).post("/chat", json={"mensaje": "secreto de A"})
    TestClient(main.app).post("/chat", json={"mensaje": "soy B"})  # otro navegador: sin cookie
    historial_b = falso.peticiones[1]["messages"]
    assert all("secreto de A" not in str(m["content"]) for m in historial_b)


def test_reset_solo_afecta_a_quien_lo_pide(monkeypatch):
    usar(monkeypatch, [NS(stop_reason="end_turn", content=[texto("a")])])
    a, b = TestClient(main.app), TestClient(main.app)
    a.post("/chat", json={"mensaje": "hola"})
    sid_a = a.cookies.get("sid")
    b.post("/reset")
    assert main.sesiones[sid_a], "el reset de B no debe borrar la conversación de A"


def test_nota_con_ruta_maliciosa_queda_en_su_carpeta(monkeypatch, tmp_path):
    usar(monkeypatch, [
        NS(stop_reason="tool_use", content=[tool("guardar_nota", {"titulo": "../../../main", "contenido": "x"})]),
        NS(stop_reason="end_turn", content=[texto("guardada")]),
    ])
    c = TestClient(main.app)
    c.post("/chat", json={"mensaje": "guarda"})
    ficheros = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert len(ficheros) == 1
    assert ficheros[0].parent.parent == tmp_path and ".." not in ficheros[0].name


def test_notas_de_otro_visitante_no_se_ven(monkeypatch):
    main.guardar_nota("sesionA" + "x" * 30, "privada", "texto")
    assert main.listar_notas("sesionB" + "y" * 30)["total"] == 0


def test_limite_de_mensajes_por_minuto(monkeypatch):
    usar(monkeypatch, [NS(stop_reason="end_turn", content=[texto("ok")])] * main.MENSAJES_POR_MINUTO)
    c = TestClient(main.app)
    codigos = [c.post("/chat", json={"mensaje": "x"}).status_code for _ in range(main.MENSAJES_POR_MINUTO + 1)]
    assert codigos[-1] == 429 and set(codigos[:-1]) == {200}


def test_mensaje_demasiado_largo():
    r = TestClient(main.app).post("/chat", json={"mensaje": "x" * (main.MAX_MENSAJE + 1)})
    assert r.status_code == 422

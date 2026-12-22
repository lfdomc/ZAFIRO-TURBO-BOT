"""Pruebas de la revisión automática de "por revisar" (app/revision_auto.py)."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app import gemini_client, revision_auto, supabase_client

AHORA = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
ANTES = (AHORA - timedelta(days=2)).isoformat()
DESPUES = (AHORA + timedelta(hours=1)).isoformat()


@pytest.fixture(autouse=True)
def estado_limpio(monkeypatch):
    revision_auto._estado.update(corriendo=False, total=0, hechas=0, resueltas=0, vacios_resueltos=0, error=None, terminado_en=None)
    monkeypatch.setattr(revision_auto, "_programada", False)
    monkeypatch.setattr(revision_auto, "_repetir", False)
    monkeypatch.setattr(revision_auto, "_vacios_revisados", {})
    monkeypatch.setattr(revision_auto, "_detector", None)
    monkeypatch.setattr(revision_auto, "ESPERA_ENTRE_ITEMS", 0)


# ------------------------------------------------------------ veredicto

def test_veredicto_valido_con_y_sin_bloque_de_codigo():
    assert revision_auto.parsear_veredicto('{"contesta": true, "evidencia": "Parqueo adicional $20 por noche"}') == (True, "Parqueo adicional $20 por noche")
    assert revision_auto.parsear_veredicto('```json\n{"contesta": true, "evidencia": "x"}\n```') == (True, "x")
    assert revision_auto.parsear_veredicto('{"contesta": "true", "evidencia": "x"}') == (True, "x")


@pytest.mark.parametrize("crudo", [
    '{"contesta": false, "evidencia": ""}', "no sé", "", '{"contesta": "tal vez"}', '{"contesta": 1}', "[]",
])
def test_cualquier_cosa_rara_es_no_contesta(crudo):
    assert revision_auto.parsear_veredicto(crudo)[0] is False


def test_evidencia_respaldada_exige_que_este_en_la_informacion():
    ctx = "[Urban Escalante | servicios] Parqueo adicional disponible con un costo de $20 por noche, se paga por SINPE."
    assert revision_auto.evidencia_respaldada("Parqueo adicional disponible con un costo de $20 por noche", ctx)
    assert not revision_auto.evidencia_respaldada("El parqueo adicional cuesta cincuenta dólares mensuales", ctx)
    assert not revision_auto.evidencia_respaldada("$20", ctx)  # muy corta para respaldar nada


# ------------------------------------------------------ cuándo revisar

def test_necesita_revision_segun_estado_y_cambios():
    ultimas = {"urban": AHORA - timedelta(days=5)}
    pendiente = {"resultado": "pendiente", "property_id": "urban", "revisado_en": ANTES}
    assert revision_auto.necesita_revision(None, ultimas, None) is True
    assert revision_auto.necesita_revision({"resultado": "resuelta"}, ultimas, None) is False
    assert revision_auto.necesita_revision({**pendiente, "fijada": True}, {"urban": AHORA}, None) is False
    assert revision_auto.necesita_revision(pendiente, ultimas, None) is False  # nada cambió desde la revisión
    assert revision_auto.necesita_revision(pendiente, {"urban": AHORA}, None) is True  # su casa cambió después
    assert revision_auto.necesita_revision(pendiente, {"otra": AHORA}, None) is False  # cambió otra casa
    assert revision_auto.necesita_revision(pendiente, ultimas, AHORA) is True  # cambió la configuración general


def test_sin_casa_se_revisa_cuando_cambia_cualquier_casa():
    sin_casa = {"resultado": "sin_casa", "property_id": None, "revisado_en": ANTES}
    assert revision_auto.necesita_revision(sin_casa, {"x": AHORA}, None) is True
    assert revision_auto.necesita_revision(sin_casa, {"x": AHORA - timedelta(days=9)}, None) is False


# ------------------------------------------------------------- evaluar

def _parchar_busqueda(monkeypatch, fragmentos, veredicto, embedding=(0.1, 0.2)):
    llamadas = {"juez": 0}

    async def emb(texto):
        return list(embedding) if embedding else None

    async def buscar(pregunta, embedding, match_count=5, audiencia="admin", property_id=None):
        llamadas["property_id"] = property_id
        return fragmentos

    async def juez(contents, system_instruction=None, temperatura=0.2):
        llamadas["juez"] += 1
        return veredicto

    monkeypatch.setattr(gemini_client, "generar_embedding", emb)
    monkeypatch.setattr(supabase_client, "buscar_contexto_semantico", buscar)
    monkeypatch.setattr(gemini_client, "generar_respuesta", juez)
    return llamadas


FRAGMENTO = [{"nombre_propiedad": "Urban Escalante", "categoria": "servicios",
              "contenido": "Parqueo adicional disponible con un costo de $20 por noche."}]
VEREDICTO_OK = '{"contesta": true, "evidencia": "Parqueo adicional disponible con un costo de $20 por noche"}'


def test_evaluar_resuelve_cuando_la_informacion_contesta(monkeypatch):
    llamadas = _parchar_busqueda(monkeypatch, FRAGMENTO, VEREDICTO_OK)
    r = asyncio.run(revision_auto.evaluar("Que cuesta un parqueo adicional en urbn", "urban"))
    assert r["resultado"] == "resuelta" and "$20" in r["evidencia"] and r["property_id"] == "urban"
    assert llamadas["property_id"] == "urban"  # busca solo en esa casa


def test_evaluar_identifica_la_casa_con_el_detector_del_bot(monkeypatch):
    _parchar_busqueda(monkeypatch, FRAGMENTO, VEREDICTO_OK)

    async def detector(texto):
        return "urban", None, []

    revision_auto.registrar_detector(detector)
    r = asyncio.run(revision_auto.evaluar("Que cuesta un parqueo adicional en urbn", None))
    assert r["resultado"] == "resuelta" and r["property_id"] == "urban"


def test_evaluar_sin_casa_no_llama_a_gemini(monkeypatch):
    llamadas = _parchar_busqueda(monkeypatch, FRAGMENTO, VEREDICTO_OK)

    async def detector(texto):
        return None, None, ["A", "B"]

    revision_auto.registrar_detector(detector)
    r = asyncio.run(revision_auto.evaluar("Cuánto es el fee de las mascotas", None))
    assert r == {"resultado": "sin_casa", "property_id": None, "evidencia": None}
    assert llamadas["juez"] == 0


def test_evaluar_con_evidencia_inventada_no_resuelve(monkeypatch):
    _parchar_busqueda(monkeypatch, FRAGMENTO, '{"contesta": true, "evidencia": "El parqueo adicional cuesta cincuenta dólares al mes"}')
    assert asyncio.run(revision_auto.evaluar("¿Cuánto cuesta el parqueo?", "urban"))["resultado"] == "pendiente"


def test_evaluar_si_el_juez_dice_que_no_queda_pendiente(monkeypatch):
    _parchar_busqueda(monkeypatch, FRAGMENTO, '{"contesta": false, "evidencia": ""}')
    assert asyncio.run(revision_auto.evaluar("¿Hay gimnasio?", "urban"))["resultado"] == "pendiente"


def test_evaluar_sin_fragmentos_queda_pendiente_sin_gastar_el_juez(monkeypatch):
    llamadas = _parchar_busqueda(monkeypatch, [], VEREDICTO_OK)
    assert asyncio.run(revision_auto.evaluar("¿Hay gimnasio?", "urban"))["resultado"] == "pendiente"
    assert llamadas["juez"] == 0


def test_evaluar_devuelve_none_si_falla_el_embedding(monkeypatch):
    _parchar_busqueda(monkeypatch, FRAGMENTO, VEREDICTO_OK, embedding=None)
    assert asyncio.run(revision_auto.evaluar("¿Hay gimnasio?", "urban")) is None


# --------------------------------------------------------------- correr

def _parchar_correr(monkeypatch, consultas, estados=None, vacios=None, ultimas=None, resultados=None):
    guardados, vacios_resueltos, evaluadas = [], [], []

    async def ult():
        return ultimas or {}, None

    async def lista(desde, limite=200):
        return consultas

    async def est(ids):
        return estados or {}

    async def lvac(solo_abiertos=True):
        return vacios or []

    async def guardar(historial_id, resultado, property_id, evidencia, fijada=False):
        guardados.append((historial_id, resultado, evidencia))
        return True

    async def resolver(vacio_id, respuesta):
        vacios_resueltos.append((vacio_id, respuesta))

    async def evaluar(pregunta, property_id):
        evaluadas.append(pregunta)
        res = (resultados or {}).get(pregunta)
        if isinstance(res, Exception):
            raise res
        return res

    monkeypatch.setattr(supabase_client, "ultimas_modificaciones", ult)
    monkeypatch.setattr(supabase_client, "listar_consultas_para_revision", lista)
    monkeypatch.setattr(supabase_client, "listar_estados_revision", est)
    monkeypatch.setattr(supabase_client, "listar_vacios_informacion", lvac)
    monkeypatch.setattr(supabase_client, "guardar_estado_revision", guardar)
    monkeypatch.setattr(supabase_client, "resolver_vacio_informacion", resolver)
    monkeypatch.setattr(revision_auto, "evaluar", evaluar)
    return guardados, vacios_resueltos, evaluadas


def _res(resultado, evidencia=None, pid="urban"):
    return {"resultado": resultado, "property_id": pid, "evidencia": evidencia}


def test_correr_guarda_el_estado_de_cada_consulta_y_cuenta_las_resueltas(monkeypatch):
    consultas = [
        {"id": 1, "property_id": None, "contenido": "parqueo adicional en urbn"},
        {"id": 2, "property_id": "praia", "contenido": "gimnasio praia"},
    ]
    guardados, _, _ = _parchar_correr(monkeypatch, consultas, resultados={
        "parqueo adicional en urbn": _res("resuelta", "Parqueo $20 por noche"),
        "gimnasio praia": _res("pendiente", pid="praia"),
    })
    est = asyncio.run(revision_auto.correr())
    assert guardados == [(1, "resuelta", "Parqueo $20 por noche"), (2, "pendiente", None)]
    assert est["resueltas"] == 1 and est["hechas"] == 2 and est["total"] == 2
    assert est["corriendo"] is False and est["error"] is None and est["terminado_en"]


def test_correr_no_vuelve_a_revisar_lo_resuelto_ni_lo_que_no_cambio(monkeypatch):
    consultas = [{"id": 1, "property_id": "urban", "contenido": "a"}, {"id": 2, "property_id": "urban", "contenido": "b"}]
    estados = {
        1: {"resultado": "resuelta", "property_id": "urban", "revisado_en": ANTES},
        2: {"resultado": "pendiente", "property_id": "urban", "revisado_en": ANTES},
    }
    guardados, _, evaluadas = _parchar_correr(monkeypatch, consultas, estados, ultimas={"urban": AHORA - timedelta(days=9)})
    asyncio.run(revision_auto.correr())
    assert evaluadas == [] and guardados == []


def test_correr_revisa_de_nuevo_lo_pendiente_cuando_la_casa_cambio(monkeypatch):
    consultas = [{"id": 2, "property_id": "urban", "contenido": "b"}]
    estados = {2: {"resultado": "pendiente", "property_id": "urban", "revisado_en": ANTES}}
    guardados, _, evaluadas = _parchar_correr(monkeypatch, consultas, estados, ultimas={"urban": AHORA},
                                               resultados={"b": _res("resuelta", "dato")})
    asyncio.run(revision_auto.correr())
    assert evaluadas == ["b"] and guardados == [(2, "resuelta", "dato")]


def test_correr_cierra_vacios_con_la_evidencia_y_no_los_repite(monkeypatch):
    vacios = [
        {"id": "v1", "property_id": "providencia", "pregunta": "¿Cuánto cuesta el carrito de golf?"},
        {"id": "v2", "property_id": "praia", "pregunta": "¿Dónde está el gimnasio?"},
        {"id": "v3", "property_id": None, "pregunta": "sin casa"},
    ]
    _, resueltos, evaluadas = _parchar_correr(monkeypatch, [], vacios=vacios, resultados={
        "¿Cuánto cuesta el carrito de golf?": _res("resuelta", "6 pasajeros $95 el día", pid="providencia"),
        "¿Dónde está el gimnasio?": _res("pendiente", pid="praia"),
    })
    est = asyncio.run(revision_auto.correr())
    assert resueltos == [("v1", "[Resuelta automáticamente] 6 pasajeros $95 el día")]
    assert est["vacios_resueltos"] == 1 and "sin casa" not in evaluadas
    evaluadas.clear()
    asyncio.run(revision_auto.correr())  # segunda corrida sin cambios: no revisa los vacíos otra vez
    assert evaluadas == []


def test_un_fallo_en_una_consulta_no_frena_las_demas(monkeypatch):
    consultas = [{"id": 1, "property_id": "a", "contenido": "boom"}, {"id": 2, "property_id": "a", "contenido": "ok"}]
    guardados, _, _ = _parchar_correr(monkeypatch, consultas, resultados={"boom": RuntimeError("x"), "ok": _res("resuelta", "e", pid="a")})
    est = asyncio.run(revision_auto.correr())
    assert guardados == [(2, "resuelta", "e")] and est["hechas"] == 2 and est["error"] is None


def test_si_no_se_pudo_evaluar_no_se_guarda_nada(monkeypatch):
    guardados, _, _ = _parchar_correr(monkeypatch, [{"id": 1, "property_id": "a", "contenido": "q"}], resultados={"q": None})
    asyncio.run(revision_auto.correr())
    assert guardados == []


def test_un_error_general_queda_en_el_estado_y_libera_la_corrida(monkeypatch):
    async def explota():
        raise RuntimeError("supabase caído")

    _parchar_correr(monkeypatch, [])
    monkeypatch.setattr(supabase_client, "ultimas_modificaciones", explota)
    est = asyncio.run(revision_auto.correr())
    assert "supabase caído" in est["error"] and est["corriendo"] is False


# ------------------------------------------------------------ programar

def test_programar_sin_event_loop_no_lanza():
    revision_auto.programar(0)  # no hay loop corriendo: simplemente no agenda nada


def test_varias_senales_seguidas_se_juntan_en_una_sola_revision(monkeypatch):
    corridas = []

    async def falsa_correr():
        corridas.append(1)

    monkeypatch.setattr(revision_auto, "correr", falsa_correr)

    async def escenario():
        for _ in range(5):
            revision_auto.programar(0.01)
        await asyncio.sleep(0.1)

    asyncio.run(escenario())
    assert corridas == [1]


# ------------------------------------------------------------ endpoints

def test_reabrir_fija_la_consulta_como_pendiente(monkeypatch):
    monkeypatch.setattr(revision_auto, "_verificar", lambda k: None)
    guardados = []

    async def estados(ids):
        return {7: {"resultado": "resuelta", "property_id": "urban"}}

    async def guardar(historial_id, resultado, property_id, evidencia, fijada=False):
        guardados.append((historial_id, resultado, property_id, evidencia, fijada))
        return True

    monkeypatch.setattr(supabase_client, "listar_estados_revision", estados)
    monkeypatch.setattr(supabase_client, "guardar_estado_revision", guardar)
    assert asyncio.run(revision_auto.reabrir(7, "k")) == {"ok": True}
    assert guardados == [(7, "pendiente", "urban", None, True)]


def test_reabrir_una_consulta_sin_revision_da_404(monkeypatch):
    monkeypatch.setattr(revision_auto, "_verificar", lambda k: None)

    async def estados(ids):
        return {}

    monkeypatch.setattr(supabase_client, "listar_estados_revision", estados)
    with pytest.raises(HTTPException) as e:
        asyncio.run(revision_auto.reabrir(7, "k"))
    assert e.value.status_code == 404


# ------------------------------------------------- informe del Dashboard

class _Resp:
    def __init__(self, filas):
        self.status_code, self._filas = 200, filas

    def json(self):
        return self._filas


def _parchar_informe(monkeypatch, filas_historial, estados):
    urls = []

    class Cliente:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            urls.append(url)
            return _Resp(filas_historial)

    async def props():
        return [{"id": "urban", "nombre": "Urban Escalante", "datos": {"units": []}}]

    async def indices(*a, **k):
        return {"limpieza": {}, "mantenimiento": {}}

    async def leer_estados(ids):
        return {i: estados[i] for i in ids if i in estados}

    monkeypatch.setattr(supabase_client.httpx, "AsyncClient", Cliente)
    monkeypatch.setattr(supabase_client, "listar_propiedades_con_datos", props)
    monkeypatch.setattr(supabase_client, "_calcular_indices_servicio", indices)
    monkeypatch.setattr(supabase_client, "listar_estados_revision", leer_estados)
    return urls


def _fila(i, conf="media", tipo="informativa", pid="urban", texto=None):
    return {"id": i, "property_id": pid, "unit_id": None, "tipo_consulta": tipo, "sentimiento": "neutral",
            "confianza": conf, "contenido": texto or f"pregunta {i}", "creado_en": f"2026-12-{10 + i:02d}T15:00:00+00:00"}


def test_el_informe_saca_de_por_revisar_lo_resuelto_y_lo_muestra_aparte(monkeypatch):
    filas = [_fila(1), _fila(2), _fila(3, tipo="mantenimiento"), _fila(4, conf="alta"), _fila(5, pid=None)]
    estados = {
        1: {"resultado": "resuelta", "evidencia": "Parqueo $20 por noche", "revisado_en": ANTES},
        2: {"resultado": "pendiente", "revisado_en": ANTES},
    }
    urls = _parchar_informe(monkeypatch, filas, estados)
    inf = asyncio.run(supabase_client.generar_informe_periodo(AHORA - timedelta(days=30), AHORA, "mes"))

    assert [e["id"] for e in inf["ejemplos_por_revisar"]] == [2, 3, 5]  # la 1 salió; la 4 es de confianza alta
    assert inf["ejemplos_por_revisar"][0]["estado_revision"] == "pendiente"
    assert inf["ejemplos_por_revisar"][1]["estado_revision"] is None
    assert [e["id"] for e in inf["ejemplos_resueltos_auto"]] == [1]
    assert inf["ejemplos_resueltos_auto"][0]["evidencia"] == "Parqueo $20 por noche"
    assert inf["revision_auto"] == {"resueltas": 1, "sin_revisar": 1}  # la 5; la 3 es mantenimiento, no revisable
    assert inf["por_confianza"] == {"media": 4, "alta": 1}  # el historial real no se reescribe
    assert "order=creado_en.desc" in urls[0] and "select=id," in urls[0]


def test_el_informe_sigue_igual_si_todavia_no_hay_tabla_de_revision(monkeypatch):
    filas = [_fila(1), _fila(2)]
    _parchar_informe(monkeypatch, filas, {})
    inf = asyncio.run(supabase_client.generar_informe_periodo(AHORA - timedelta(days=30), AHORA, "mes"))
    assert [e["id"] for e in inf["ejemplos_por_revisar"]] == [1, 2]
    assert inf["ejemplos_resueltos_auto"] == [] and inf["revision_auto"] == {"resueltas": 0, "sin_revisar": 2}


def test_el_tope_de_25_cuenta_solo_las_pendientes(monkeypatch):
    filas = [_fila(i) for i in range(1, 31)]
    estados = {i: {"resultado": "resuelta", "evidencia": "e", "revisado_en": ANTES} for i in range(1, 6)}
    _parchar_informe(monkeypatch, filas, estados)
    inf = asyncio.run(supabase_client.generar_informe_periodo(AHORA - timedelta(days=30), AHORA, "mes"))
    assert len(inf["ejemplos_por_revisar"]) == 25 and inf["revision_auto"]["resueltas"] == 5


# ------------------------------------------- ajustes tras la primera corrida real

def test_veredicto_con_texto_alrededor_del_json():
    crudo = 'Claro, aquí está:\n```json\n{"contesta": true, "evidencia": "velocidad internet : 400 mbps simétricos"}\n```\nListo.'
    assert revision_auto.parsear_veredicto(crudo) == (True, "velocidad internet : 400 mbps simétricos")


def test_revisar_ahora_vuelve_a_evaluar_lo_pendiente_pero_no_lo_resuelto_ni_lo_fijado(monkeypatch):
    consultas = [{"id": i, "property_id": "praia", "contenido": f"q{i}"} for i in (1, 2, 3)]
    estados = {
        1: {"resultado": "pendiente", "property_id": "praia", "revisado_en": DESPUES},
        2: {"resultado": "resuelta", "property_id": "praia", "revisado_en": DESPUES},
        3: {"resultado": "pendiente", "property_id": "praia", "revisado_en": DESPUES, "fijada": True},
    }
    _, _, evaluadas = _parchar_correr(monkeypatch, consultas, estados, ultimas={"praia": AHORA - timedelta(days=9)},
                                      resultados={"q1": _res("resuelta", "e", pid="praia")})
    asyncio.run(revision_auto.correr())
    assert evaluadas == []  # sin forzar y sin cambios: nada
    asyncio.run(revision_auto.correr(forzar=True))
    assert evaluadas == ["q1"]


def test_responder_guarda_en_la_ficha_y_marca_la_consulta_resuelta(monkeypatch):
    from app import admin
    monkeypatch.setattr(revision_auto, "_verificar", lambda k: None)
    llamadas = {}

    async def fila(i):
        return {"id": i, "property_id": None, "unit_id": None, "contenido": "¿Hay gimnasio?"}

    async def registrar(pid, uid, pregunta):
        llamadas["vacio"] = (pid, uid, pregunta)

    async def abiertos(solo_abiertos=True):
        return [{"id": "v9", "property_id": "praia", "unit_id": None, "pregunta": "¿Hay gimnasio?"}]

    async def responder_vacio(vacio_id, payload, key):
        llamadas["ficha"] = (vacio_id, payload["respuesta"])

    async def guardar(historial_id, resultado, property_id, evidencia, fijada=False):
        llamadas["estado"] = (historial_id, resultado, property_id, evidencia)
        return True

    monkeypatch.setattr(supabase_client, "obtener_consulta_historial", fila)
    monkeypatch.setattr(supabase_client, "registrar_vacio_informacion", registrar)
    monkeypatch.setattr(supabase_client, "listar_vacios_informacion", abiertos)
    monkeypatch.setattr(supabase_client, "guardar_estado_revision", guardar)
    monkeypatch.setattr(admin, "responder_vacio_informacion", responder_vacio)

    assert asyncio.run(revision_auto.responder(5, {"respuesta": "Sí, en la casa club.", "property_id": "praia"}, "k")) == {"ok": True}
    assert llamadas["vacio"] == ("praia", None, "¿Hay gimnasio?")
    assert llamadas["ficha"] == ("v9", "Sí, en la casa club.")
    assert llamadas["estado"] == (5, "resuelta", "praia", "Sí, en la casa club.")


def test_responder_exige_respuesta_y_casa(monkeypatch):
    monkeypatch.setattr(revision_auto, "_verificar", lambda k: None)

    async def fila(i):
        return {"id": i, "property_id": None, "unit_id": None, "contenido": "x"}

    monkeypatch.setattr(supabase_client, "obtener_consulta_historial", fila)
    for payload in ({"respuesta": "  "}, {"respuesta": "algo"}):
        with pytest.raises(HTTPException) as e:
            asyncio.run(revision_auto.responder(5, payload, "k"))
        assert e.value.status_code == 400

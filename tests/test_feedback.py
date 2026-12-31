"""Pruebas de la retroalimentación 👍/👎 (app/feedback.py)."""
import asyncio
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

from app import admin, feedback, supabase_client, telegram_client


def _fila(creado_en, calificacion=None, motivo=None, property_id="arenas", estado="pendiente"):
    return {"creado_en": creado_en, "calificacion": calificacion, "motivo": motivo,
            "property_id": property_id, "estado": estado}


# ---------------------------------------------------------------- métricas

def test_resumen_cuenta_porcentajes_motivos_y_rellena_dias_vacios():
    hoy = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)  # 12:00 en Costa Rica
    filas = [
        _fila("2026-12-22T15:00:00+00:00", "buena"),
        _fila("2026-12-22T16:00:00+00:00", "buena"),
        _fila("2026-12-22T17:00:00+00:00", "mala", "dato_faltante"),
        _fila("2026-12-21T15:00:00+00:00", "mala", "tono", property_id="praia"),
        _fila("2026-12-21T16:00:00+00:00", None),
        _fila("2026-12-21T17:00:00+00:00", "mala", None, estado="revisada"),
    ]
    r = feedback.calcular_resumen(filas, 3, hoy, {"arenas": "Casa Celeste", "praia": "Praia"})
    assert (r["buenas"], r["malas"], r["sin_calificar"]) == (2, 3, 1)
    assert r["calificadas"] == 5 and r["total"] == 6
    assert r["pct_buenas"] == 40 and r["pct_calificadas"] == 83
    assert r["por_motivo"] == {"dato_incorrecto": 0, "dato_faltante": 1, "tono": 1, "sin_motivo": 1}
    assert r["por_revisar"] == 2  # la tercera mala ya está revisada
    assert [d["fecha"] for d in r["por_dia"]] == ["2026-12-20", "2026-12-21", "2026-12-22"]
    assert r["por_dia"][0] == {"fecha": "2026-12-20", "buenas": 0, "malas": 0, "sin_calificar": 0}
    assert r["por_dia"][1] == {"fecha": "2026-12-21", "buenas": 0, "malas": 2, "sin_calificar": 1}
    assert r["por_dia"][2] == {"fecha": "2026-12-22", "buenas": 2, "malas": 1, "sin_calificar": 0}


def test_resumen_usa_la_fecha_de_costa_rica_no_la_de_utc():
    hoy = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
    # 05:30 UTC del 22 = 23:30 del 21 en Costa Rica
    r = feedback.calcular_resumen([_fila("2026-12-22T05:30:00+00:00", "buena")], 2, hoy, {})
    assert r["por_dia"][0]["fecha"] == "2026-12-21" and r["por_dia"][0]["buenas"] == 1
    assert r["por_dia"][1]["buenas"] == 0


def test_resumen_sin_datos_no_divide_por_cero():
    r = feedback.calcular_resumen([], 7, datetime(2026, 12, 22, tzinfo=timezone.utc), {})
    assert r["total"] == 0 and r["pct_buenas"] is None and r["pct_calificadas"] is None
    assert len(r["por_dia"]) == 7 and r["por_propiedad"] == []


def test_resumen_por_propiedad_ordena_por_mas_malas_y_usa_el_nombre():
    hoy = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
    filas = [
        _fila("2026-12-22T15:00:00+00:00", "buena", property_id="a"),
        _fila("2026-12-22T15:01:00+00:00", "mala", "tono", property_id="b"),
        _fila("2026-12-22T15:02:00+00:00", "mala", "tono", property_id="b"),
        _fila("2026-12-22T15:03:00+00:00", "buena", property_id=None),  # sin casa: no entra por casa
    ]
    r = feedback.calcular_resumen(filas, 1, hoy, {"a": "Casa A", "b": "Casa B"})
    assert [p["nombre"] for p in r["por_propiedad"]] == ["Casa B", "Casa A"]
    assert r["por_propiedad"][0]["pct_buenas"] == 0 and r["por_propiedad"][1]["pct_buenas"] == 100
    assert r["buenas"] == 2  # la de sin casa sí cuenta en el total


def test_inicio_periodo_es_la_medianoche_de_costa_rica():
    hoy = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
    assert feedback._inicio_periodo(3, hoy) == datetime(2026, 12, 20, 6, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------- Telegram

class Telegram:
    """Registra lo que el bot le mandaría a Telegram."""

    def __init__(self, monkeypatch, prompt_id=900):
        self.editados, self.botones, self.enviados, self.callbacks = [], [], [], []
        self.prompt_id = prompt_id

        async def editar_mensaje(chat_id, message_id, texto):
            self.editados.append((chat_id, message_id, texto))

        async def editar_botones(chat_id, message_id, botones):
            self.botones.append((chat_id, message_id, botones))

        async def enviar_mensaje(chat_id, texto):
            self.enviados.append((chat_id, texto))
            return self.prompt_id

        async def responder_callback(cb_id, texto=None):
            self.callbacks.append((cb_id, texto))

        monkeypatch.setattr(telegram_client, "editar_mensaje", editar_mensaje)
        monkeypatch.setattr(telegram_client, "editar_botones", editar_botones)
        monkeypatch.setattr(telegram_client, "enviar_mensaje", enviar_mensaje)
        monkeypatch.setattr(telegram_client, "responder_callback", responder_callback)


def _callback(data, texto="🟢 Confianza: Alta · Tipo: Informativa"):
    return {"id": "cb1", "data": data, "message": {"message_id": 55, "chat": {"id": 7}, "text": texto}}


def _parchar_actualizar(monkeypatch, acepta=True):
    llamadas = []

    async def actualizar(feedback_id, campos, solo_sin_calificar=False):
        llamadas.append((feedback_id, campos, solo_sin_calificar))
        return acepta

    monkeypatch.setattr(supabase_client, "actualizar_feedback", actualizar)
    return llamadas


def test_pulgar_arriba_califica_buena_y_quita_los_botones(monkeypatch):
    tg = Telegram(monkeypatch)
    llamadas = _parchar_actualizar(monkeypatch)
    asyncio.run(feedback.manejar_callback(_callback("fb:12:b")))
    assert llamadas[0][0] == 12 and llamadas[0][1]["calificacion"] == "buena" and llamadas[0][2] is True
    assert "👍 Calificada como buena" in tg.editados[0][2]
    assert tg.callbacks == [("cb1", "Gracias ✅")]


def test_doble_toque_no_pisa_una_calificacion_previa(monkeypatch):
    tg = Telegram(monkeypatch)
    _parchar_actualizar(monkeypatch, acepta=False)
    asyncio.run(feedback.manejar_callback(_callback("fb:12:b")))
    assert tg.editados[0][2] == "🟢 Confianza: Alta · Tipo: Informativa"  # sin cambios, sin botones
    assert tg.callbacks == [("cb1", "Esta respuesta ya estaba calificada.")]


def test_pulgar_abajo_muestra_los_motivos_sin_calificar_todavia(monkeypatch):
    tg = Telegram(monkeypatch)
    llamadas = _parchar_actualizar(monkeypatch)
    asyncio.run(feedback.manejar_callback(_callback("fb:12:m")))
    assert llamadas == []
    assert tg.botones[0][2] == feedback.botones_motivo(12)
    assert tg.callbacks[0][0] == "cb1"


def test_volver_restaura_los_botones_de_calificacion(monkeypatch):
    tg = Telegram(monkeypatch)
    asyncio.run(feedback.manejar_callback(_callback("fbx:12")))
    assert tg.botones[0][2] == feedback.botones_calificacion(12)


def test_motivo_califica_mala_y_pide_la_respuesta_correcta(monkeypatch):
    tg = Telegram(monkeypatch, prompt_id=901)
    llamadas = _parchar_actualizar(monkeypatch)
    asyncio.run(feedback.manejar_callback(_callback("fbm:12:f")))
    primera, segunda = llamadas
    assert primera[1]["calificacion"] == "mala" and primera[1]["motivo"] == "dato_faltante" and primera[2] is True
    assert segunda == (12, {"prompt_message_id": 901}, False)
    assert "👎 Calificada como mala · Dato faltante" in tg.editados[0][2]
    assert "respondé a ESTE mensaje" in tg.enviados[0][1]


def test_un_fallo_interno_igual_responde_el_callback(monkeypatch):
    tg = Telegram(monkeypatch)

    async def explota(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(supabase_client, "actualizar_feedback", explota)
    asyncio.run(feedback.manejar_callback(_callback("fb:12:b")))
    assert tg.callbacks == [("cb1", None)]


def test_callback_con_datos_raros_no_rompe(monkeypatch):
    tg = Telegram(monkeypatch)
    asyncio.run(feedback.manejar_callback(_callback("fb:no_es_numero:b")))
    assert tg.callbacks == [("cb1", None)]


def test_reconoce_solo_sus_callbacks():
    assert feedback.es_callback_de_feedback("fb:1:b") and feedback.es_callback_de_feedback("fbm:1:t")
    assert feedback.es_callback_de_feedback("fbx:1")
    assert not feedback.es_callback_de_feedback("cancelar_reporte:3")
    assert not feedback.es_callback_de_feedback("epr:a:b")


# ------------------------------------------------------------ replies

def test_reply_al_pedido_guarda_la_sugerencia(monkeypatch):
    tg = Telegram(monkeypatch)
    llamadas = _parchar_actualizar(monkeypatch)

    async def por_prompt(mid):
        return {"id": 12} if mid == 901 else None

    monkeypatch.setattr(supabase_client, "obtener_feedback_por_prompt", por_prompt)
    assert asyncio.run(feedback.manejar_reply(7, 901, "  El gimnasio está en la casa club.  ")) is True
    assert llamadas == [(12, {"respuesta_sugerida": "El gimnasio está en la casa club."}, False)]
    assert "la guardé para revisión" in tg.enviados[0][1]


def test_reply_a_otro_mensaje_no_es_feedback(monkeypatch):
    Telegram(monkeypatch)

    async def nada(mid):
        return None

    monkeypatch.setattr(supabase_client, "obtener_feedback_por_prompt", nada)
    assert asyncio.run(feedback.manejar_reply(7, 123, "hola")) is False
    assert asyncio.run(feedback.manejar_reply(7, None, "hola")) is False


def test_correccion_por_reply_marca_mala_si_no_estaba_calificada(monkeypatch):
    llamadas = _parchar_actualizar(monkeypatch)

    async def por_respuesta(mid):
        return {"id": 5, "calificacion": None}

    monkeypatch.setattr(supabase_client, "obtener_feedback_por_respuesta", por_respuesta)
    asyncio.run(feedback.registrar_correccion_por_reply(40, "Versión corregida", "estilo"))
    campos = llamadas[0][1]
    assert campos["respuesta_sugerida"] == "Versión corregida"
    assert campos["calificacion"] == "mala" and campos["motivo"] == "tono"


def test_correccion_por_reply_no_pisa_una_calificacion_previa(monkeypatch):
    llamadas = _parchar_actualizar(monkeypatch)

    async def por_respuesta(mid):
        return {"id": 5, "calificacion": "buena"}

    monkeypatch.setattr(supabase_client, "obtener_feedback_por_respuesta", por_respuesta)
    asyncio.run(feedback.registrar_correccion_por_reply(40, "Otra versión", "informacion_faltante"))
    assert llamadas[0][1] == {"respuesta_sugerida": "Otra versión"}


def test_correccion_por_reply_ignora_lo_que_no_es_correccion(monkeypatch):
    llamadas = _parchar_actualizar(monkeypatch)
    asyncio.run(feedback.registrar_correccion_por_reply(40, "ok", "no_es_correccion"))
    assert llamadas == []


# ------------------------------------------------- guardar en la ficha

def _parchar_ficha(monkeypatch, fila):
    monkeypatch.setattr(feedback, "_verificar_admin_key", lambda k: None)
    registros, respondidos, actualizados = [], [], []

    async def obtener(fid):
        return fila

    async def registrar(pid, uid, pregunta):
        registros.append((pid, uid, pregunta))

    async def listar(solo_abiertos=True):
        return [{"id": "vac-1", "property_id": fila["property_id"], "unit_id": fila.get("unit_id"),
                 "pregunta": fila["pregunta"]}]

    async def responder(vacio_id, payload, key):
        respondidos.append((vacio_id, payload))

    async def actualizar(fid, campos, solo_sin_calificar=False):
        actualizados.append((fid, campos))
        return True

    monkeypatch.setattr(supabase_client, "obtener_feedback", obtener)
    monkeypatch.setattr(supabase_client, "registrar_vacio_informacion", registrar)
    monkeypatch.setattr(supabase_client, "listar_vacios_informacion", listar)
    monkeypatch.setattr(admin, "responder_vacio_informacion", responder)
    monkeypatch.setattr(supabase_client, "actualizar_feedback", actualizar)
    return registros, respondidos, actualizados


def test_guardar_en_ficha_reusa_el_circuito_de_vacios(monkeypatch):
    fila = {"id": 12, "property_id": "praia", "unit_id": None, "pregunta": "¿Dónde está el gimnasio?",
            "respuesta_sugerida": "En la casa club."}
    registros, respondidos, actualizados = _parchar_ficha(monkeypatch, fila)
    asyncio.run(feedback.guardar_en_ficha(12, None, "k"))
    assert registros == [("praia", None, "¿Dónde está el gimnasio?")]
    assert respondidos == [("vac-1", {"respuesta": "En la casa club."})]
    assert actualizados == [(12, {"estado": "en_ficha", "respuesta_sugerida": "En la casa club."})]


def test_guardar_en_ficha_prefiere_la_respuesta_ajustada_por_el_admin(monkeypatch):
    fila = {"id": 12, "property_id": "praia", "unit_id": None, "pregunta": "P", "respuesta_sugerida": "vieja"}
    _, respondidos, _ = _parchar_ficha(monkeypatch, fila)
    asyncio.run(feedback.guardar_en_ficha(12, {"respuesta": "nueva"}, "k"))
    assert respondidos[0][1] == {"respuesta": "nueva"}


@pytest.mark.parametrize("fila,detalle", [
    ({"id": 1, "property_id": None, "pregunta": "P", "respuesta_sugerida": "R"}, "casa"),
    ({"id": 1, "property_id": "praia", "pregunta": "P", "respuesta_sugerida": None}, "respuesta"),
])
def test_guardar_en_ficha_rechaza_lo_que_no_tiene_destino_o_respuesta(monkeypatch, fila, detalle):
    _parchar_ficha(monkeypatch, fila)
    with pytest.raises(HTTPException) as e:
        asyncio.run(feedback.guardar_en_ficha(1, None, "k"))
    assert e.value.status_code == 400 and detalle in e.value.detail


def test_borrar_feedback_borra_y_responde_404_si_no_existe(monkeypatch):
    monkeypatch.setattr(feedback, "_verificar_admin_key", lambda k: None)
    borrados = []

    async def eliminar(i):
        borrados.append(i)
        return i == 7

    monkeypatch.setattr(supabase_client, "eliminar_feedback", eliminar)
    assert asyncio.run(feedback.borrar_feedback(7, "k")) == {"ok": True}
    with pytest.raises(HTTPException) as e:
        asyncio.run(feedback.borrar_feedback(8, "k"))
    assert e.value.status_code == 404 and borrados == [7, 8]


def test_limpieza_de_buenas_corre_como_maximo_cada_6_horas(monkeypatch):
    monkeypatch.setattr(feedback, "_ultima_limpieza", None)
    llamadas = []

    async def vaciar(antes_de):
        llamadas.append(antes_de)
        return 2

    monkeypatch.setattr(supabase_client, "vaciar_buenas_antiguas", vaciar)
    asyncio.run(feedback._limpiar_buenas_si_toca())
    asyncio.run(feedback._limpiar_buenas_si_toca())
    assert len(llamadas) == 1
    assert (datetime.now(timezone.utc) - llamadas[0]).days == feedback.DIAS_BUENAS_VISIBLES - 1 or \
        (datetime.now(timezone.utc) - llamadas[0]).days == feedback.DIAS_BUENAS_VISIBLES

"""Pruebas del multicalendario (app/ical_calendarios.py)."""
import asyncio
from datetime import date

import pytest
from fastapi import HTTPException

from app import admin, ical_calendarios as ic, supabase_client

@pytest.fixture(autouse=True)
def _hoy_fijo(monkeypatch):
    """Las pruebas usan fechas de fin de 2026: se fija 'hoy' para que no dependan del día real."""
    monkeypatch.setattr(ic, "_hoy", lambda: date(2026, 12, 31))


ICAL_AIRBNB = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Airbnb Inc//Hosting Calendar 1.0//EN\r\nCALSCALE:GREGORIAN\r\n"
    "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20261230\r\nDTEND;VALUE=DATE:20270102\r\nSUMMARY:Reserved\r\n"
    "UID:1418fb94e984-c5a1@airbnb.com\r\n"
    "DESCRIPTION:Reservation URL: https://www.airbnb.com/hosting/reservations/details/HMJ8AYNCY8\\nPhone Num\r\n"
    " ber (Last 4 Digits): 4475\r\nEND:VEVENT\r\n"
    "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20261229\r\nDTEND;VALUE=DATE:20261230\r\n"
    "SUMMARY:Airbnb (Not available)\r\nUID:7f66-a@airbnb.com\r\nEND:VEVENT\r\n"
    "BEGIN:VEVENT\r\nSUMMARY:Sin fechas\r\nUID:x\r\nEND:VEVENT\r\n"
    "END:VCALENDAR\r\n"
)


def test_parsear_reserva_y_bloqueo_con_lineas_dobladas():
    evs = ic.parsear_ical(ICAL_AIRBNB)
    assert len(evs) == 2  # el evento sin fechas se ignora
    r = next(e for e in evs if e["tipo"] == "reserva")
    assert (r["inicio"], r["fin"]) == ("2026-12-30", "2027-01-02")
    assert r["reserva_url"] == "https://www.airbnb.com/hosting/reservations/details/HMJ8AYNCY8"
    assert r["telefono_ult4"] == "4475"
    b = next(e for e in evs if e["tipo"] == "bloqueo")
    assert b["reserva_url"] is None and b["telefono_ult4"] is None


def test_fin_invalido_o_ausente_se_vuelve_una_noche():
    evs = ic.parsear_ical("BEGIN:VEVENT\nDTSTART:20260105T150000Z\nSUMMARY:Reserved\nEND:VEVENT")
    assert (evs[0]["inicio"], evs[0]["fin"]) == ("2026-01-05", "2026-01-06")


def test_fecha_imposible_se_ignora():
    assert ic.parsear_ical("BEGIN:VEVENT\nDTSTART:20261340\nEND:VEVENT") == []


@pytest.mark.parametrize("url", [
    "http://www.airbnb.com/calendar/ical/x.ics", "https://localhost/x", "https://127.0.0.1/x",
    "https://10.0.0.5/x.ics", "https://servicio.internal/x", "https://intranet/x", "", "ftp://a.com/x",
])
def test_validar_url_rechaza_inseguras(url):
    with pytest.raises(ValueError):
        ic.validar_url(url)


def test_validar_url_acepta_airbnb():
    u = "https://www.airbnb.com/calendar/ical/t/0123456789abcdef0123456789abcdef.ics?locale=es-419"
    assert ic.validar_url("  " + u + " ") == u


def test_enmascarar_no_expone_el_token():
    u = "https://www.airbnb.com/calendar/ical/t/0123456789abcdef0123456789abcdef.ics?locale=es-419"
    m = ic.enmascarar_url(u)
    assert "0123456789abcdef0123456789abcdef" not in m and m.startswith("www.airbnb.com/")


def _fila(pid, eventos, origen="Airbnb", error=None, lectura="2026-12-31T20:00:00+00:00", unit_id=""):
    return {"id": 1, "property_id": pid, "unit_id": unit_id, "origen": origen, "eventos": eventos,
            "ultimo_error": error, "ultima_lectura": lectura}


def _ev(ini, fin, tipo="reserva", uid="u"):
    return {"uid": uid, "inicio": ini, "fin": fin, "tipo": tipo, "resumen": "Reserved"}


def test_multicalendario_recorta_ventana_oculta_bloqueo_repetido_y_marca_cambio():
    filas = [_fila("maramar", [
        _ev("2026-12-28", "2026-12-30", uid="a"),
        _ev("2026-12-30", "2027-01-02", uid="b"),
        _ev("2026-12-30", "2027-01-02", "bloqueo", uid="c"),   # duplicado de b: se oculta
        _ev("2027-03-12", "2027-03-15", "bloqueo", uid="d"),   # fuera de la ventana de 30 días
        _ev("2026-11-01", "2026-11-05", uid="e"),              # pasado
    ])]
    r = ic.armar_multicalendario(filas, {("maramar", ""): "Casa Paradise Maramar"}, date(2026, 12, 29), 30)
    casa = r["casas"][0]
    assert casa["nombre"] == "Casa Paradise Maramar"
    assert [e["uid"] for e in casa["eventos"]] == ["a", "b"]
    b = next(e for e in casa["eventos"] if e["uid"] == "b")
    assert b["cambio_mismo_dia"] is True  # b entra el día que sale a


def test_multicalendario_une_varios_calendarios_y_reporta_errores():
    filas = [
        _fila("praia", [_ev("2027-01-02", "2027-01-05", uid="a")]),
        {**_fila("praia", [_ev("2027-01-10", "2027-01-12", uid="b")], origen="Booking", error="HTTP 500",
                 lectura="2026-12-30T10:00:00+00:00"), "id": 2},
    ]
    r = ic.armar_multicalendario(filas, {}, date(2026, 12, 31), 30)
    casa = r["casas"][0]
    assert casa["nombre"] == "praia" and casa["calendarios"] == 2 and casa["errores"] == 1
    assert casa["ultima_lectura"] == "2026-12-31T20:00:00+00:00"
    assert {e["origen"] for e in casa["eventos"]} == {"Airbnb", "Booking"}


def test_sincronizar_calendario_guarda_eventos(monkeypatch):
    guardado = {}

    async def descargar(url): return ICAL_AIRBNB
    async def actualizar(cid, campos): guardado.update(campos); return True

    monkeypatch.setattr(ic, "_descargar", descargar)
    monkeypatch.setattr(supabase_client, "actualizar_calendario_ical", actualizar)
    r = asyncio.run(ic.sincronizar_calendario({"id": 1, "url": "https://x.com/a.ics", "eventos": []}))
    assert r == {"ok": True, "eventos": 2, "error": None}
    assert len(guardado["eventos"]) == 2 and guardado["ultimo_error"] is None


def test_sincronizar_calendario_con_fallo_conserva_eventos(monkeypatch):
    guardado = {}

    async def descargar(url): raise RuntimeError("El sitio respondió HTTP 403")
    async def actualizar(cid, campos): guardado.update(campos); return True

    monkeypatch.setattr(ic, "_descargar", descargar)
    monkeypatch.setattr(supabase_client, "actualizar_calendario_ical", actualizar)
    r = asyncio.run(ic.sincronizar_calendario({"id": 1, "url": "https://x.com/a.ics", "eventos": [{"uid": "viejo"}]}))
    assert r["ok"] is False and r["eventos"] == 1 and "403" in r["error"]
    assert "eventos" not in guardado and "403" in guardado["ultimo_error"]


def _props():
    return [
        {"id": "maramar", "nombre": "Casa Paradise Maramar", "datos": {"units": [{"id": "m1"}]}},
        {"id": "praia", "nombre": "Casa Praia", "datos": {"units": [{"id": "praia41", "name": "Praia 41"}, {"id": "praia42", "name": "Praia 42"}]}},
        {"id": "sinunidades", "nombre": "Sin unidades", "datos": {}},
    ]


def test_agregar_rechaza_url_http_casa_inexistente_y_unidad_invalida(monkeypatch):
    monkeypatch.setattr(admin, "_verificar_admin_key", lambda k: None)

    async def props(): return _props()
    monkeypatch.setattr(supabase_client, "listar_propiedades_con_datos", props)

    def llamar(payload):
        with pytest.raises(HTTPException) as e:
            asyncio.run(ic.agregar(payload, "k"))
        return e.value.status_code

    assert llamar({"property_id": "maramar", "url": "http://a.com/x.ics"}) == 400
    assert llamar({"property_id": "otra", "url": "https://a.com/x.ics"}) == 404
    assert llamar({"property_id": "maramar", "url": "https://a.com/x.ics", "origen": "Zzz"}) == 400
    assert llamar({"property_id": "praia", "url": "https://a.com/x.ics"}) == 400                       # falta unidad
    assert llamar({"property_id": "praia", "unit_id": "praia99", "url": "https://a.com/x.ics"}) == 400  # unidad ajena


def test_agregar_asigna_la_unica_unidad_y_guarda_la_elegida(monkeypatch):
    monkeypatch.setattr(admin, "_verificar_admin_key", lambda k: None)
    creados = []

    async def props(): return _props()
    async def crear(pid, uid, url, origen):
        creados.append((pid, uid)); return {"id": len(creados), "property_id": pid, "unit_id": uid, "url": url, "origen": origen, "eventos": []}
    async def sincronizar(fila): return {"ok": True, "eventos": 0, "error": None}
    async def listar(solo_activos=False): return []
    monkeypatch.setattr(supabase_client, "listar_propiedades_con_datos", props)
    monkeypatch.setattr(supabase_client, "crear_calendario_ical", crear)
    monkeypatch.setattr(supabase_client, "listar_calendarios_ical", listar)
    monkeypatch.setattr(ic, "sincronizar_calendario", sincronizar)
    asyncio.run(ic.agregar({"property_id": "maramar", "url": "https://a.com/x.ics"}, "k"))
    asyncio.run(ic.agregar({"property_id": "praia", "unit_id": "praia42", "url": "https://a.com/y.ics"}, "k"))
    asyncio.run(ic.agregar({"property_id": "sinunidades", "url": "https://a.com/z.ics"}, "k"))
    assert creados == [("maramar", "m1"), ("praia", "praia42"), ("sinunidades", "")]


def test_unidades_de_la_misma_propiedad_son_filas_separadas():
    filas = [
        _fila("praia", [_ev("2027-01-02", "2027-01-05", uid="a")], unit_id="praia41"),
        {**_fila("praia", [_ev("2027-01-02", "2027-01-05", uid="b")], unit_id="praia42"), "id": 2},
    ]
    nombres = ic.nombres_de_unidades(_props())
    r = ic.armar_multicalendario(filas, nombres, date(2026, 12, 31), 30)
    assert [c["nombre"] for c in r["casas"]] == ["Praia 41", "Praia 42"]
    assert all(len(c["eventos"]) == 1 for c in r["casas"])


def test_bloqueo_se_recorta_alrededor_de_reservas_de_otro_anuncio():
    # Levita 6 y 8 personas comparten casa: la reserva de uno es bloqueo en el otro.
    filas = [
        _fila("levita", [_ev("2027-01-02", "2027-01-05", uid="r6"), _ev("2027-01-06", "2027-01-10", uid="r6b")]),
        {**_fila("levita", [_ev("2026-12-29", "2027-01-12", "bloqueo", uid="b8")], origen="Airbnb"), "id": 2},
    ]
    r = ic.armar_multicalendario(filas, {}, date(2026, 12, 28), 30)
    bloqueos = [(e["inicio"], e["fin"]) for e in r["casas"][0]["eventos"] if e["tipo"] == "bloqueo"]
    assert bloqueos == [("2026-12-29", "2027-01-02"), ("2027-01-05", "2027-01-06"), ("2027-01-10", "2027-01-12")]


# ---------------------------------------------------------------- foto de Zafiro PM

def test_normalizar_foto_mapea_unidades_dedupe_y_reporta_lo_que_no_calza():
    filas = [
        ["Praia 42 · 2BR", "Sebastián Obando Paniagua", "Airbnb", "2026-12-30", "2027-01-02", ""],
        ["Casa Lévita + Studio", "Marvin Sánchez", "Airbnb", "2027-02-19", "2027-02-21", ""],
        ["Casa Levita", "Marvin Sánchez", "Airbnb", "2027-02-19", "2027-02-21", "Consulta (sin confirmar)"],  # repetida: gana la confirmada
        ["Casa Levita", "Ben", "Airbnb", "2027-01-22", "2027-01-26", "Consulta (sin confirmar) · turnover el mismo día"],
        ["Casa Calma", "Alguien", "Airbnb", "2027-01-01", "2027-01-03", ""],                          # sin equivalente
        ["Praia 41 · 2BR", "X", "Airbnb", "2027-01-05", "2027-01-05", ""],                            # salida = entrada
        ["Praia 41 · 2BR", "X", "Otra", "2027-01-05", "2027-01-07", ""],                              # origen desconocido
        {"casa": "Casa Oasis Apto #2", "huesped": "Y", "origen": "Dueño", "entrada": "2026-12-29", "salida": "2026-12-30", "nota": ""},
        ["fila corta"],
    ]
    r = ic.normalizar_foto(filas)
    assert r["sin_equivalencia"] == {"Casa Calma": 1}
    assert r["descartadas"] == 3 and r["duplicadas"] == 1
    por_uid = {x["uid"]: x for x in r["reservas"]}
    marvin = por_uid["zpm|levita|2027-02-19|2027-02-21"]
    assert marvin["tipo"] == "reserva" and marvin["property_id"] == "nosara-estates"
    assert por_uid["zpm|levita|2027-01-22|2027-01-26"]["tipo"] == "consulta"
    assert por_uid["zpm|praia42|2026-12-30|2027-01-02"]["unit_id"] == "praia42"
    assert por_uid["zpm|oasis2|2026-12-29|2026-12-30"]["origen"] == "Dueño"


def test_equivalencias_apuntan_a_unidades_que_existen_en_el_panel():
    import json, pathlib
    ruta = pathlib.Path(__file__).resolve().parents[2] / "v2/panel/airbnb-panel-app/src/propiedades.json"
    if not ruta.exists():
        pytest.skip("propiedades.json del Front no está junto al Backend")
    existentes = {(p["id"], u["id"]) for p in json.loads(ruta.read_text())["properties"] for u in p["units"]}
    faltan = [n for n, d in ic.EQUIVALENCIAS_ZAFIRO.items() if d not in existentes]
    assert faltan == []


def test_fusionar_foto_ical_manda_y_la_foto_completa_lo_que_falta():
    foto = {"capturado_en": "2026-12-31T20:41:00+00:00", "reservas": [
        {"property_id": "praia", "unit_id": "praia42", "inicio": "2027-01-02", "fin": "2027-01-05", "tipo": "reserva",
         "origen": "Airbnb", "huesped": "Pedro", "nota": "", "uid": "zpm|a"},
        {"property_id": "praia", "unit_id": "praia38", "inicio": "2027-01-05", "fin": "2027-01-08", "tipo": "reserva",
         "origen": "Airbnb", "huesped": "Hugo", "nota": "", "uid": "zpm|b"},
        {"property_id": "praia", "unit_id": "praia38", "inicio": "2027-01-10", "fin": "2027-01-12", "tipo": "consulta",
         "origen": "Directa", "huesped": "Ana", "nota": "Consulta (sin confirmar)", "uid": "zpm|c"},
    ]}
    filas = [_fila("praia", [_ev("2027-01-02", "2027-01-05", uid="ical1"),
                             _ev("2027-01-20", "2027-01-22", "bloqueo", uid="ical2")], unit_id="praia42")]
    fusion = ic.fusionar_foto(filas, foto)
    assert fusion is not filas and len(fusion) == 2
    ical = next(f for f in fusion if f["unit_id"] == "praia42")
    assert [e.get("huesped") for e in ical["eventos"]] == ["Pedro", None]     # solo las de mismas fechas
    solo_foto = next(f for f in fusion if f["unit_id"] == "praia38")
    assert solo_foto["fuente"] == "zafiro" and len(solo_foto["eventos"]) == 2

    nombres = {("praia", "praia42"): "Praia 42", ("praia", "praia38"): "Praia 38"}
    r = ic.armar_multicalendario(fusion, nombres, date(2026, 12, 31), 30)
    casas = {c["nombre"]: c for c in r["casas"]}
    assert casas["Praia 38"]["fuente"] == "zafiro" and casas["Praia 42"]["fuente"] == "ical"
    tipos = [(e["tipo"], e["origen"]) for e in casas["Praia 38"]["eventos"]]
    assert tipos == [("reserva", "Airbnb"), ("consulta", "Directa")]


def test_fusionar_sin_foto_devuelve_los_mismos_calendarios():
    filas = [_fila("praia", [], unit_id="praia42")]
    assert ic.fusionar_foto(filas, None) is filas
    assert ic.fusionar_foto(filas, {"reservas": []}) is filas


def test_cargar_foto_valida_y_guarda(monkeypatch):
    monkeypatch.setattr(admin, "_verificar_admin_key", lambda k: None)
    guardado = {}

    async def guardar(capturado, reservas): guardado.update(capturado=capturado, n=len(reservas)); return True
    monkeypatch.setattr(supabase_client, "guardar_foto_calendario", guardar)

    for malo in ({}, {"reservas": []}, {"reservas": "x"}):
        with pytest.raises(HTTPException) as e:
            asyncio.run(ic.cargar_foto(malo, "k"))
        assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        asyncio.run(ic.cargar_foto({"reservas": [["Casa Calma", "A", "Airbnb", "2027-01-01", "2027-01-03", ""]]}, "k"))
    assert e.value.status_code == 400  # nada calza con el panel

    r = asyncio.run(ic.cargar_foto({"capturado_en": "2026-12-31T20:41:00Z", "reservas": [
        ["Praia 41 · 2BR", "G", "Airbnb", "2026-12-30", "2027-01-02", ""],
        ["Casa Calma", "A", "Airbnb", "2027-01-01", "2027-01-03", ""]]}, "k"))
    assert r["guardadas"] == 1 and r["sin_equivalencia"] == {"Casa Calma": 1} and guardado["n"] == 1


def test_heavenly_highlands_no_se_administra_y_no_entra_al_calendario():
    filas = [["Heavenly Highlands", "Ana", "Airbnb", "2027-01-01", "2027-01-03", ""],
             ["Casa Celeste", "Luis", "Airbnb", "2027-01-05", "2027-01-07", ""]]
    r = ic.normalizar_foto(filas)
    assert [x["huesped"] for x in r["reservas"]] == ["Luis"]
    assert r["sin_equivalencia"] == {}  # no es un error: simplemente no se administra
    # una foto guardada antes de esta regla tampoco la dibuja
    vieja = {"capturado_en": "2026-12-31T00:00:00Z", "reservas": [
        {"property_id": "farmstay", "unit_id": "farmstay-main", "inicio": "2027-01-01", "fin": "2027-01-03", "tipo": "reserva",
         "origen": "Airbnb", "huesped": "Ana", "nota": "", "uid": "z"}]}
    assert ic.fusionar_foto([], vieja) == []


def test_marcas_de_entradas_hechas_validan_clave_y_guardan(monkeypatch):
    monkeypatch.setattr(admin, "_verificar_admin_key", lambda k: None)
    guardado = []

    async def marcar(clave, dia, hecha):
        guardado.append((clave, dia, hecha))
        return True

    async def limpiar(dia):
        guardado.append(("limpieza", dia))

    monkeypatch.setattr(supabase_client, "marcar_entrada_hecha", marcar)
    monkeypatch.setattr(supabase_client, "borrar_entradas_hechas_antes", limpiar)
    clave = "2027-01-03|hermosa-palms|u23a|2027-01-06"
    r = asyncio.run(ic.marcar_entrada({"clave": clave, "hecha": True}, "k"))
    assert r == {"clave": clave, "hecha": True}
    assert guardado[0] == (clave, "2027-01-03", True) and guardado[1][0] == "limpieza"
    asyncio.run(ic.marcar_entrada({"clave": clave, "hecha": False}, "k"))
    assert guardado[-1] == (clave, "2027-01-03", False)  # al desmarcar no hay limpieza
    for malo in ["", None, 5, "x|y|z|w", "2027-02-30|a|b|2027-03-01", "2027-01-03|a|b|2027-01-03", "2027-01-03|a;drop|b|2027-01-05", "2027-01-03|a|b|2027-01-05|extra"]:
        with pytest.raises(HTTPException) as e:
            asyncio.run(ic.marcar_entrada({"clave": malo, "hecha": True}, "k"))
        assert e.value.status_code == 400
    with pytest.raises(HTTPException):
        asyncio.run(ic.marcar_entrada({"clave": clave, "hecha": "si"}, "k"))


def test_listar_entradas_hechas_devuelve_claves_y_error_claro(monkeypatch):
    monkeypatch.setattr(admin, "_verificar_admin_key", lambda k: None)

    async def listar_ok(desde):
        return ["a"]

    async def listar_mal(desde):
        return None

    monkeypatch.setattr(supabase_client, "listar_entradas_hechas", listar_ok)
    assert asyncio.run(ic.listar_entradas_hechas("2027-01-01", "k")) == {"hechas": ["a"]}
    monkeypatch.setattr(supabase_client, "listar_entradas_hechas", listar_mal)
    with pytest.raises(HTTPException) as e:
        asyncio.run(ic.listar_entradas_hechas("2027-01-01", "k"))
    assert e.value.status_code == 502
    with pytest.raises(HTTPException) as e:
        asyncio.run(ic.listar_entradas_hechas("mañana", "k"))
    assert e.value.status_code == 400


def test_podar_eventos_quita_lo_que_termino_hace_mas_de_7_dias():
    hoy = date(2027, 1, 10)
    evs = [
        {"uid": "viejo", "inicio": "2026-12-20", "fin": "2027-01-02"},   # terminó hace 8 días: se va
        {"uid": "limite", "inicio": "2026-12-30", "fin": "2027-01-03"},  # terminó hace 7 días: se queda
        {"uid": "reciente", "inicio": "2027-01-05", "fin": "2027-01-08"},
        {"uid": "futuro", "inicio": "2027-02-01", "fin": "2027-02-05"},
        {"uid": "sin_fin"},
    ]
    assert [e["uid"] for e in ic.podar_eventos(evs, hoy)] == ["limite", "reciente", "futuro", "sin_fin"]


def test_sincronizar_guarda_solo_eventos_vigentes_y_limpia_marcas(monkeypatch):
    monkeypatch.setattr(ic, "_hoy", lambda: date(2027, 3, 1))  # la reserva del ICAL de prueba ya es vieja
    guardado = {}

    async def descargar(url):
        return ICAL_AIRBNB

    async def actualizar(id_, datos):
        guardado.update(datos)
        return True

    monkeypatch.setattr(ic, "_descargar", descargar)
    monkeypatch.setattr(supabase_client, "actualizar_calendario_ical", actualizar)
    r = asyncio.run(ic.sincronizar_calendario({"id": 1, "url": "https://x.com/a.ics", "eventos": []}))
    assert r["ok"] and guardado["eventos"] == []

    limpiezas = []

    async def listar(solo_activos=False):
        return []

    async def borrar(dia):
        limpiezas.append(dia)

    monkeypatch.setattr(supabase_client, "listar_calendarios_ical", listar)
    monkeypatch.setattr(supabase_client, "borrar_entradas_hechas_antes", borrar)
    asyncio.run(ic.sincronizar_todos())
    assert limpiezas == ["2027-02-22"]


def test_flujo_en_vivo_avisa_solo_cuando_hay_cambio_y_se_limpia_al_cerrar():
    async def caso():
        flujo = ic._flujo_eventos(espera=0.05)
        assert await flujo.__anext__() == "retry: 3000\n\n"
        assert len(ic._suscriptores) == 1  # ya está suscrito cuando avisa que conectó
        ic._difundir({"clave": "k", "hecha": True})
        assert await flujo.__anext__() == 'data: {"clave": "k", "hecha": true}\n\n'
        assert await flujo.__anext__() == ": ping\n\n"  # sin cambios solo hay latido
        await flujo.aclose()
        assert len(ic._suscriptores) == 0

    asyncio.run(caso())


def test_marcar_difunde_el_cambio_a_los_navegadores_conectados(monkeypatch):
    monkeypatch.setattr(admin, "_verificar_admin_key", lambda k: None)

    async def marcar(clave, dia, hecha):
        return True

    async def limpiar(dia):
        return None

    monkeypatch.setattr(supabase_client, "marcar_entrada_hecha", marcar)
    monkeypatch.setattr(supabase_client, "borrar_entradas_hechas_antes", limpiar)

    async def caso():
        flujo = ic._flujo_eventos(espera=1)
        await flujo.__anext__()
        await ic.marcar_entrada({"clave": "2027-01-03|praia|praia38|2027-01-05", "hecha": False}, "k")
        msg = await flujo.__anext__()
        await flujo.aclose()
        return msg

    assert asyncio.run(caso()) == 'data: {"clave": "2027-01-03|praia|praia38|2027-01-05", "hecha": false}\n\n'


def test_flujo_rechaza_mas_conexiones_del_maximo(monkeypatch):
    monkeypatch.setattr(admin, "_verificar_admin_key", lambda k: None)
    llenas = {asyncio.Queue() for _ in range(ic.MAX_SUSCRIPTORES)}
    monkeypatch.setattr(ic, "_suscriptores", llenas)
    with pytest.raises(HTTPException) as e:
        asyncio.run(ic.eventos_entradas("k"))
    assert e.value.status_code == 503


def test_clave_de_uso_solo_sirve_para_consultar_y_marcar(monkeypatch):
    """La clave de uso abre calendario y entradas del día, pero nunca edición de calendarios ni de propiedades."""
    from fastapi import HTTPException
    from app import admin as admin_mod
    monkeypatch.setattr(admin_mod.settings, "ADMIN_API_KEY", "clave-admin-de-prueba")
    monkeypatch.setenv("ZAFIRO_CLAVE_USO", "clave-uso-de-prueba")
    ic._verificar_lectura("clave-uso-de-prueba")   # consulta: permitida
    ic._verificar_lectura("clave-admin-de-prueba")  # el admin también puede
    for mala in (None, "", "otra"):
        with pytest.raises(HTTPException) as e:
            ic._verificar_lectura(mala)
        assert e.value.status_code == 403
    with pytest.raises(HTTPException) as e:  # edición: la clave de uso NO pasa
        ic._verificar("clave-uso-de-prueba")
    assert e.value.status_code == 403
    with pytest.raises(HTTPException):  # ni las rutas de propiedades
        admin_mod._verificar_admin_key("clave-uso-de-prueba")
    ic._verificar("clave-admin-de-prueba")


def test_sin_clave_de_uso_configurada_solo_entra_el_admin(monkeypatch):
    from fastapi import HTTPException
    from app import admin as admin_mod
    monkeypatch.setattr(admin_mod.settings, "ADMIN_API_KEY", "clave-admin-de-prueba")
    monkeypatch.delenv("ZAFIRO_CLAVE_USO", raising=False)
    with pytest.raises(HTTPException):
        ic._verificar_lectura("")
    ic._verificar_lectura("clave-admin-de-prueba")

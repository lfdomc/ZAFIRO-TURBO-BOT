"""Pruebas del multicalendario (app/ical_calendarios.py)."""
import asyncio
from datetime import date

import pytest
from fastapi import HTTPException

from app import admin, ical_calendarios as ic, supabase_client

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
    u = "https://www.airbnb.com/calendar/ical/t/5a47d70223b94ad4a40834b52e9556be.ics?locale=es-419"
    assert ic.validar_url("  " + u + " ") == u


def test_enmascarar_no_expone_el_token():
    u = "https://www.airbnb.com/calendar/ical/t/5a47d70223b94ad4a40834b52e9556be.ics?locale=es-419"
    m = ic.enmascarar_url(u)
    assert "5a47d70223b94ad4a40834b52e9556be" not in m and m.startswith("www.airbnb.com/")


def _fila(pid, eventos, origen="Airbnb", error=None, lectura="2026-12-31T20:00:00+00:00"):
    return {"id": 1, "property_id": pid, "origen": origen, "eventos": eventos,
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
    r = ic.armar_multicalendario(filas, {"maramar": "Casa Paradise Maramar"}, date(2026, 12, 29), 30)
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


def test_agregar_rechaza_url_http_y_casa_inexistente(monkeypatch):
    monkeypatch.setattr(admin, "_verificar_admin_key", lambda k: None)

    async def props(): return [{"id": "maramar", "nombre": "Casa Paradise Maramar"}]
    monkeypatch.setattr(supabase_client, "listar_propiedades_resumen", props)

    with pytest.raises(HTTPException) as e:
        asyncio.run(ic.agregar({"property_id": "maramar", "url": "http://a.com/x.ics"}, "k"))
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        asyncio.run(ic.agregar({"property_id": "otra", "url": "https://a.com/x.ics"}, "k"))
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        asyncio.run(ic.agregar({"property_id": "maramar", "url": "https://a.com/x.ics", "origen": "Zzz"}, "k"))
    assert e.value.status_code == 400


def test_bloqueo_se_recorta_alrededor_de_reservas_de_otro_anuncio():
    # Levita 6 y 8 personas comparten casa: la reserva de uno es bloqueo en el otro.
    filas = [
        _fila("levita", [_ev("2027-01-02", "2027-01-05", uid="r6"), _ev("2027-01-06", "2027-01-10", uid="r6b")]),
        {**_fila("levita", [_ev("2026-12-29", "2027-01-12", "bloqueo", uid="b8")], origen="Airbnb"), "id": 2},
    ]
    r = ic.armar_multicalendario(filas, {}, date(2026, 12, 28), 30)
    bloqueos = [(e["inicio"], e["fin"]) for e in r["casas"][0]["eventos"] if e["tipo"] == "bloqueo"]
    assert bloqueos == [("2026-12-29", "2027-01-02"), ("2027-01-05", "2027-01-06"), ("2027-01-10", "2027-01-12")]

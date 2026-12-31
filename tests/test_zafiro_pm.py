"""Pruebas del lector automático del portal de Zafiro PM (app/zafiro_pm.py)."""
import asyncio
import base64
import json

import httpx
import pytest

from app import admin, supabase_client, zafiro_pm as zp

REF = "abcdefghijklmnopqrst"
URL_SB = f"https://{REF}.supabase.co"
CLAVE_ANON = "eyJhbGciOiJIUzI1NiJ9." + base64.urlsafe_b64encode(b'{"role":"anon","ref":"x"}').decode().rstrip("=") + ".firmaFalsa1234567"
CLAVE_SERVICIO = "eyJhbGciOiJIUzI1NiJ9." + base64.urlsafe_b64encode(b'{"role":"service_role"}').decode().rstrip("=") + ".firmaFalsa1234567"


def _fila(casa, *reservas):
    celdas = '<div class="cal-cell wknd" style="left:200px;width:40px"></div>' * 3
    resv = "".join(
        f'<div class="cal-resv {c}" style="left:60px;width:360px;top:16px;height:26px" title="{t}" role="button">'
        f'<span class="cal-resv-ch" aria-hidden="true">A</span><span class="cal-resv-t">x</span></div>'
        for c, t in reservas
    )
    return (
        f'<div class="cal-row par" style="height:59px"><div class="cal-prop" title="Descripción · larga" role="button" '
        f'aria-label="Resaltar la fila de {casa}"><span class="cal-prop-t"><b>{casa}</b></span></div>'
        f'<div class="cal-track">{celdas}<div>{resv}</div></div></div>'
    )


HTML_CAL = (
    "<html><body><div class=\"cal-grid\"><div class=\"cal-head\"></div>"
    + _fila("Ocean Nest · Live Jaco", ("ch-airbnb", "Maddy Ade · Airbnb · 2026-12-29 → 2027-01-07 · 9 noches"))
    + _fila("Mountain &amp; City View",
            ("ch-airbnb tentativa", "Paula · Airbnb · 2027-01-02 → 2027-01-30 · 28 noches · Consulta (sin confirmar)"),
            ("ch-owner", "Francisco Gamboa · Dueño · 2027-02-01 → 2027-02-05 · 4 noches · turnover el mismo día"))
    + _fila("Casa Calma", ("ch-directo", "Alguien · Directa · 2027-03-01 → 2027-03-03 · 2 noches"))
    + "</div></body></html>"
)


def test_parsear_calendario_casas_entidades_notas_y_turnover():
    filas = zp.parsear_calendario(HTML_CAL)
    assert filas == [
        ["Ocean Nest · Live Jaco", "Maddy Ade", "Airbnb", "2026-12-29", "2027-01-07", ""],
        ["Mountain & City View", "Paula", "Airbnb", "2027-01-02", "2027-01-30", "Consulta (sin confirmar)"],
        ["Mountain & City View", "Francisco Gamboa", "Dueño", "2027-02-01", "2027-02-05", ""],
        ["Casa Calma", "Alguien", "Directa", "2027-03-01", "2027-03-03", ""],
    ]


def test_parsear_ignora_titulos_que_no_se_entienden_y_texto_sin_filas():
    html_raro = _fila("Casa Celeste", ("ch-airbnb", "sin fechas aquí"), ("ch-airbnb", "Ana · Airbnb · 2027-01-01 → 2027-01-03 · 2 noches"))
    assert [f[1] for f in zp.parsear_calendario(html_raro)] == ["Ana"]
    assert zp.parsear_calendario("<html>nada</html>") == []


def test_parsear_huesped_con_separador_en_el_nombre():
    h = _fila("Casa Celeste", ("ch-airbnb", "Ana · Luis · Airbnb · 2027-01-01 → 2027-01-03 · 2 noches"))
    assert zp.parsear_calendario(h)[0][1:3] == ["Ana · Luis", "Airbnb"]


def test_foto_del_lector_pasa_por_normalizar_foto():
    r = zp.ical_calendarios.normalizar_foto(zp.parsear_calendario(HTML_CAL))
    assert r["sin_equivalencia"] == {"Casa Calma": 1}
    tipos = {x["huesped"]: x["tipo"] for x in r["reservas"]}
    assert tipos == {"Maddy Ade": "reserva", "Paula": "consulta", "Francisco Gamboa": "reserva"}


def test_cookie_de_sesion_se_puede_decodificar_y_se_parte_si_es_larga():
    sesion = {"access_token": "a" * 50, "refresh_token": "r", "user": {"id": 1}}
    c = zp.cabecera_cookie(URL_SB, sesion)
    nombre, valor = c.split("=", 1)
    assert nombre == f"sb-{REF}-auth-token" and valor.startswith("base64-")
    cuerpo = valor[7:]
    assert json.loads(base64.urlsafe_b64decode(cuerpo + "=" * (-len(cuerpo) % 4))) == sesion
    larga = zp.cabecera_cookie(URL_SB, {"access_token": "z" * 3000})
    nombres = [p.split("=", 1)[0] for p in larga.split("; ")]
    assert nombres == [f"sb-{REF}-auth-token.0", f"sb-{REF}-auth-token.1"]


# ---------- portal simulado ----------
def _portal(usuario_ok=True, calendario=HTML_CAL, redirigir=False):
    visto = {"cookie": None, "auth_body": None}

    def handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u == f"{zp.URL_PORTAL}/login":
            return httpx.Response(200, text='<script src="/_next/static/chunks/a.js?dpl=1"></script><script src="/_next/static/chunks/b.js"></script>')
        if u.endswith("/chunks/a.js?dpl=1"):
            return httpx.Response(200, text=f'x="{URL_SB}"; k="{CLAVE_SERVICIO}"')
        if u.endswith("/chunks/b.js"):
            return httpx.Response(200, text=f'a="{CLAVE_ANON}"')
        if u == f"{URL_SB}/auth/v1/token?grant_type=password":
            visto["auth_body"] = json.loads(req.content)
            assert req.headers["apikey"] == CLAVE_ANON
            if not usuario_ok:
                return httpx.Response(400, json={"error_code": "invalid_credentials", "msg": "Invalid login credentials"})
            return httpx.Response(200, json={"access_token": "tok", "token_type": "bearer", "expires_in": 3600, "refresh_token": "ref", "user": {"id": "u"}})
        if u == f"{zp.URL_PORTAL}/dashboard/calendario":
            visto["cookie"] = req.headers.get("cookie")
            if redirigir or not (visto["cookie"] or "").startswith(f"sb-{REF}-auth-token=base64-"):
                return httpx.Response(307, headers={"location": "/login"})
            return httpx.Response(200, text=calendario)
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False), visto


@pytest.fixture(autouse=True)
def _entorno(monkeypatch):
    monkeypatch.setenv("ZAFIRO_PM_USUARIO", "correo@ejemplo.com")
    monkeypatch.setenv("ZAFIRO_PM_CLAVE", "clave-de-prueba")
    monkeypatch.delenv("ZAFIRO_PM_SUPABASE_URL", raising=False)
    monkeypatch.delenv("ZAFIRO_PM_SUPABASE_KEY", raising=False)
    zp._estado.update(corriendo=False, ultimo_error=None, ultimo_ok=None, reservas_guardadas=0)


def test_leer_portal_descubre_clave_anon_inicia_sesion_y_lee():
    client, visto = _portal()
    filas = asyncio.run(zp.leer_portal(client))
    assert len(filas) == 4
    assert visto["auth_body"] == {"email": "correo@ejemplo.com", "password": "clave-de-prueba"}
    assert visto["cookie"].startswith(f"sb-{REF}-auth-token=base64-")


def test_clave_incorrecta_da_mensaje_claro_sin_filtrar_la_clave():
    client, _ = _portal(usuario_ok=False)
    with pytest.raises(zp.ErrorPortal) as e:
        asyncio.run(zp.leer_portal(client))
    assert "rechazó" in str(e.value) and "clave-de-prueba" not in str(e.value)


def test_sesion_rechazada_y_diseno_cambiado():
    client, _ = _portal(redirigir=True)
    with pytest.raises(zp.ErrorPortal, match="no aceptó la sesión"):
        asyncio.run(zp.leer_portal(client))
    client, _ = _portal(calendario="<html>otra cosa</html>")
    with pytest.raises(zp.ErrorPortal, match="cambió su diseño"):
        asyncio.run(zp.leer_portal(client))
    client, _ = _portal(calendario='<div class="cal-row"></div>')
    with pytest.raises(zp.ErrorPortal, match="No encontré reservas"):
        asyncio.run(zp.leer_portal(client))


def _guardado(monkeypatch, previa=None):
    guardado = {}

    async def obtener():
        return previa

    async def guardar(capturado, reservas):
        guardado["reservas"] = reservas
        return True

    monkeypatch.setattr(supabase_client, "obtener_foto_calendario", obtener)
    monkeypatch.setattr(supabase_client, "guardar_foto_calendario", guardar)
    return guardado


def test_sincronizar_guarda_la_foto_y_reporta_casas_sin_equivalencia(monkeypatch):
    guardado = _guardado(monkeypatch)
    client, _ = _portal()
    est = asyncio.run(zp.sincronizar(client=client))
    assert est["ultimo_error"] is None and est["ultimo_ok"]
    assert est["reservas_guardadas"] == 3 and est["sin_equivalencia"] == {"Casa Calma": 1}
    assert len(guardado["reservas"]) == 3


def test_sincronizar_con_fallo_conserva_la_foto_anterior(monkeypatch):
    guardado = _guardado(monkeypatch)
    client, _ = _portal(usuario_ok=False)
    est = asyncio.run(zp.sincronizar(client=client))
    assert est["ultimo_error"] and "reservas" not in guardado


def test_lectura_que_cae_a_menos_de_la_mitad_se_descarta_salvo_que_se_fuerce(monkeypatch):
    previa = {"reservas": [{"uid": str(i)} for i in range(60)]}
    guardado = _guardado(monkeypatch, previa)
    client, _ = _portal()
    est = asyncio.run(zp.sincronizar(client=client))
    assert "incompleta" in est["ultimo_error"] and "reservas" not in guardado
    client, _ = _portal()
    est = asyncio.run(zp.sincronizar(forzar=True, client=client))
    assert est["ultimo_error"] is None and len(guardado["reservas"]) == 3


def test_sin_variables_no_arranca_y_el_endpoint_avisa(monkeypatch):
    monkeypatch.delenv("ZAFIRO_PM_CLAVE")
    assert not zp.configurado()
    zp.iniciar_bucle()
    assert zp._tarea_bucle is None or zp._tarea_bucle.done()
    monkeypatch.setattr(admin, "_verificar_admin_key", lambda k: None)
    with pytest.raises(Exception) as e:
        asyncio.run(zp.leer_ahora(forzar=False, x_admin_key="x"))
    assert getattr(e.value, "status_code", None) == 400


def test_horas_programadas_y_proxima_lectura_en_hora_de_costa_rica(monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.delenv("ZAFIRO_PM_HORAS", raising=False)
    assert zp.horas_programadas() == [6, 12, 19]
    cr = lambda y, m, d, h, mi=0: datetime(y, m, d, h, mi, tzinfo=zp.ZONA_CR)
    assert zp.proxima_lectura(cr(2026, 12, 31, 5, 59)) == cr(2026, 12, 31, 6)
    assert zp.proxima_lectura(cr(2026, 12, 31, 6)) == cr(2026, 12, 31, 12)  # justo a la hora: la siguiente
    assert zp.proxima_lectura(cr(2026, 12, 31, 15, 4)) == cr(2026, 12, 31, 19)
    assert zp.proxima_lectura(cr(2026, 12, 31, 19, 1)) == cr(2027, 1, 1, 6)  # cruza al día siguiente
    # una hora UTC se interpreta en Costa Rica: 01:00 UTC = 19:00 del día anterior en CR
    assert zp.proxima_lectura(datetime(2027, 1, 1, 1, 0, tzinfo=timezone.utc)) == cr(2027, 1, 1, 6)
    monkeypatch.setenv("ZAFIRO_PM_HORAS", "8, 25, x, 20")
    assert zp.horas_programadas() == [8, 20]
    monkeypatch.setenv("ZAFIRO_PM_HORAS", "basura")
    assert zp.horas_programadas() == [6, 12, 19]


def test_clave_rechazada_no_se_reintenta_pero_un_corte_de_red_si(monkeypatch):
    _guardado(monkeypatch)
    client, _ = _portal(usuario_ok=False)
    assert asyncio.run(zp.sincronizar(client=client))["reintentable"] is False
    client, _ = _portal(calendario="<html>otra cosa</html>")
    assert asyncio.run(zp.sincronizar(client=client))["reintentable"] is True


def test_foto_vieja_o_ausente_dispara_lectura_al_arrancar():
    from datetime import datetime, timedelta, timezone
    assert zp._es_vieja(None) and zp._es_vieja("basura")
    assert zp._es_vieja((datetime.now(timezone.utc) - timedelta(hours=7)).isoformat())
    assert not zp._es_vieja((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat())

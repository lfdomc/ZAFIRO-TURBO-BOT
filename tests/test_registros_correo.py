"""Pruebas del lector de correos de registro de huéspedes (app/registros_correo.py). Todos los datos son inventados."""
import asyncio
from datetime import date
from email.message import EmailMessage
from email.utils import format_datetime
from datetime import datetime, timezone

import pytest

from app import registros_correo as rc, supabase_client

AVISOS, PAGOS, SIN_ID, ETIQUETADOS_SIN_LEER = [], [], [], []


@pytest.fixture(autouse=True)
def _sin_red(monkeypatch):
    """Ninguna prueba toca Supabase ni Gmail: se registran las llamadas."""
    for lista in (AVISOS, PAGOS, SIN_ID, ETIQUETADOS_SIN_LEER):
        lista.clear()

    async def guardar_pago(p):
        PAGOS.append(p)
        return True

    async def guardar_aviso(a):
        AVISOS.append(a)
        return True

    async def nada(*a, **k):
        return None

    monkeypatch.setattr(supabase_client, "guardar_pago_pendiente", guardar_pago)
    monkeypatch.setattr(supabase_client, "guardar_aviso_correo", guardar_aviso)
    monkeypatch.setattr(supabase_client, "borrar_pagos_pendientes_antes", nada)
    monkeypatch.setattr(supabase_client, "borrar_avisos_correo_antes", nada)
    monkeypatch.setattr(rc, "_marcar_sin_identificar", lambda uids: (SIN_ID.extend(uids), len(uids))[1])


TEXTO = """Alonso Ejemplo Uno llenó el registro
Casa Oasis Apto #2 · jue 31 dic → dom 3 ene

Casa\tCasa Oasis Apto #2
Fechas\tjue 31 dic → dom 3 ene
Personas\t2 adultos
Huésped 1\tAlonso Ejemplo Uno · Cédula 100000001 (Costa Rica)
Huésped 2\tPilar Ejemplo Dos · Cédula 100000002 (Costa Rica)
Correo\tejemplo@example.com
Teléfono\t70000000
Placa\tAAA111
Información adicional\tLlegamos tipo 4, tal vez
nos atrasemos por la presa
Contrato\tAceptado por Alonso Ejemplo
Los documentos se borran solos del registro 30 días después de la salida; este correo no se borra, así que no lo reenvíes.
"""

TEXTO_SEPARADO = "\n".join(l.replace("\t", "\n") for l in TEXTO.split("\n"))


def _correo(texto=TEXTO, html=None, fecha=datetime(2026, 12, 31, 4, 32, tzinfo=timezone.utc), asunto="Registro recibido · Casa Oasis Apto #2 · jue 31 dic"):
    m = EmailMessage()
    m["From"] = "Zafiro PM <info@zafiropm.com>"
    m["Subject"] = asunto
    m["Date"] = format_datetime(fecha)
    m.set_content(texto)
    if html:
        m.add_alternative(html, subtype="html")
    return m.as_bytes()


def test_extraer_pares_con_tabuladores_y_con_lineas_separadas():
    for t in (TEXTO, TEXTO_SEPARADO):
        p = rc.extraer_pares(t)
        assert p["casa"] == "Casa Oasis Apto #2"
        assert p["fechas"] == "jue 31 dic → dom 3 ene"
        assert p["huesped 2"].startswith("Pilar Ejemplo Dos")
        assert p["telefono"] == "70000000"
        assert p["placa"] == "AAA111"
        assert p["informacion adicional"] == "Llegamos tipo 4, tal vez nos atrasemos por la presa"
        assert "contrato" in p and "documentos" not in " ".join(p)


def test_resolver_fechas_deduce_el_anio_con_el_dia_de_la_semana():
    assert rc.resolver_fechas("jue 31 dic → dom 3 ene", date(2026, 12, 30)) == ("2026-12-31", "2027-01-03")
    assert rc.resolver_fechas("sáb 9 ene → mié 13 ene", date(2026, 12, 20)) == ("2027-01-09", "2027-01-13")
    assert rc.resolver_fechas("texto raro", date(2026, 12, 30)) is None
    assert rc.resolver_fechas("lun 31 dic → dom 3 ene", date(2026, 12, 30)) is None  # el día de la semana no cuadra


def test_parsear_huesped():
    h = rc.parsear_huesped("Fernanda Ejemplo · Cédula 100000005 (Costa Rica)")
    assert h == {"nombre": "Fernanda Ejemplo", "tipo_documento": "Cédula", "documento": "100000005", "pais": "Costa Rica"}
    h = rc.parsear_huesped("John Example · Pasaporte X1234567 (Estados Unidos)")
    assert h["tipo_documento"] == "Pasaporte" and h["documento"] == "X1234567" and h["pais"] == "Estados Unidos"
    assert rc.parsear_huesped("Solo Nombre")["documento"] == ""


def test_parsear_mensaje_completo():
    r = rc.parsear_mensaje(_correo())
    assert r["clave"] == "villa-verde|oasis2|2026-12-31|2027-01-03"
    assert (r["property_id"], r["unit_id"], r["entrada"], r["salida"]) == ("villa-verde", "oasis2", "2026-12-31", "2027-01-03")
    d = r["datos"]
    assert d["personas"] == "2 adultos" and d["placa"] == "AAA111" and d["telefono"] == "70000000"
    assert [h["documento"] for h in d["huespedes"]] == ["100000001", "100000002"]
    assert d["quien_lleno"] == "Alonso Ejemplo Uno"
    assert "presa" in d["info_adicional"]


def test_parsear_mensaje_usa_el_html_si_el_texto_plano_no_trae_los_datos():
    html = "<h1>Alonso Ejemplo Uno llenó el registro</h1><table>" + "".join(
        f"<tr><td>{a}</td><td>{b}</td></tr>" for a, b in [
            ("Casa", "Casa Oasis Apto #2"), ("Fechas", "jue 31 dic → dom 3 ene"), ("Personas", "1 adulto"),
            ("Huésped 1", "Alonso Ejemplo Uno · Cédula 100000001 (Costa Rica)"), ("Placa", "AAA111")]) + "</table>"
    r = rc.parsear_mensaje(_correo(texto="Tu cliente de correo no muestra HTML.", html=html))
    assert r and r["datos"]["placa"] == "AAA111" and len(r["datos"]["huespedes"]) == 1


def test_casa_sin_equivalencia_y_correo_de_otro_formato():
    r = rc.parsear_mensaje(_correo(TEXTO.replace("Casa Oasis Apto #2", "Casa Inventada")))
    assert r["property_id"] == "" and r["clave"].startswith("casa-inventada||")
    assert rc.parsear_mensaje(_correo(texto="Hola, esto es otro tipo de correo.")) is None


def test_fecha_imap_no_depende_del_idioma():
    assert rc._fecha_imap(date(2026, 1, 5)) == "05-Jan-2026"


def test_sincronizar_guarda_y_conserva_lo_anterior_si_falla(monkeypatch):
    guardados, borrados = [], []

    async def guardar(reg):
        guardados.append(reg)
        return True

    async def borrar(salida):
        borrados.append(salida)

    monkeypatch.setattr(supabase_client, "guardar_registro_huesped", guardar)
    monkeypatch.setattr(supabase_client, "borrar_registros_huespedes_antes", borrar)
    monkeypatch.setenv("ZAFIRO_CORREO_USUARIO", "ella@example.com")
    monkeypatch.setenv("ZAFIRO_CORREO_CLAVE", "abcd efgh ijkl mnop")
    rc._vistos.clear()
    marcados = []
    monkeypatch.setattr(rc, "_marcar_procesados", lambda uids, leido=True: (marcados.extend(uids), len(uids))[1])
    monkeypatch.setattr(rc, "_leer_imap", lambda vistos: [("7", _correo()), ("8", _correo(texto="otro correo"))])
    est = asyncio.run(rc.sincronizar())
    assert est["ultimo_error"] is None and est["guardados"] == 1 and est["ilegibles"] == 1
    assert marcados == ["7"]  # el correo desconocido no se marca como procesado: se avisa y se etiqueta aparte
    assert [a["tipo"] for a in AVISOS] == ["sin_identificar"] and SIN_ID == ["8"]
    assert len(guardados) == 1 and len(borrados) == 1
    assert rc._vistos == {"7", "8"}

    def falla(vistos):
        raise rc.ErrorCorreo("Gmail rechazó el usuario")

    monkeypatch.setattr(rc, "_leer_imap", falla)
    est = asyncio.run(rc.sincronizar())
    assert "rechazó" in est["ultimo_error"] and len(guardados) == 1


def test_sin_variables_no_arranca(monkeypatch):
    monkeypatch.delenv("ZAFIRO_CORREO_USUARIO", raising=False)
    monkeypatch.delenv("ZAFIRO_CORREO_CLAVE", raising=False)
    assert not rc.configurado()
    est = asyncio.run(rc.sincronizar())
    assert "Faltan las variables" in est["ultimo_error"]


def test_no_guarda_casas_no_administradas(monkeypatch):
    guardados = []

    async def guardar(reg):
        guardados.append(reg)
        return True

    async def borrar(salida):
        return None

    monkeypatch.setattr(supabase_client, "guardar_registro_huesped", guardar)
    monkeypatch.setattr(supabase_client, "borrar_registros_huespedes_antes", borrar)
    monkeypatch.setenv("ZAFIRO_CORREO_USUARIO", "ella@example.com")
    monkeypatch.setenv("ZAFIRO_CORREO_CLAVE", "x")
    rc._vistos.clear()
    monkeypatch.setattr(rc.ical_calendarios, "PROPIEDADES_NO_ADMINISTRADAS", {"villa-verde"})
    marcados = []
    monkeypatch.setattr(rc, "_marcar_procesados", lambda uids, leido=True: (marcados.extend(uids), len(uids))[1])
    monkeypatch.setattr(rc, "_leer_imap", lambda vistos: [("1", _correo())])
    asyncio.run(rc.sincronizar())
    assert guardados == [] and marcados == ["1"]


def test_consulta_gmail_busca_lo_que_no_tiene_etiqueta(monkeypatch):
    monkeypatch.delenv("ZAFIRO_CORREO_ETIQUETA", raising=False)
    q = rc._consulta_gmail()
    assert q.startswith('"') and q.endswith('"')
    assert "-label:Zafiro-procesado" in q and "-label:Zafiro-sin-identificar" in q and "from:info@zafiropm.com" in q
    assert "subject" not in q  # se leen todos los correos del remitente y se clasifican por asunto


def test_un_fallo_al_marcar_no_pierde_lo_guardado(monkeypatch):
    guardados = []

    async def guardar(reg):
        guardados.append(reg)
        return True

    async def borrar(salida):
        return None

    def no_marca(uids, leido=True):
        raise rc.ErrorCorreo("sin permiso")

    monkeypatch.setattr(supabase_client, "guardar_registro_huesped", guardar)
    monkeypatch.setattr(supabase_client, "borrar_registros_huespedes_antes", borrar)
    monkeypatch.setenv("ZAFIRO_CORREO_USUARIO", "ella@example.com")
    monkeypatch.setenv("ZAFIRO_CORREO_CLAVE", "x")
    rc._vistos.clear()
    monkeypatch.setattr(rc, "_marcar_procesados", no_marca)
    monkeypatch.setattr(rc, "_leer_imap", lambda vistos: [("1", _correo())])
    est = asyncio.run(rc.sincronizar())
    assert len(guardados) == 1 and est["ultimo_error"] is None and "no pude marcar" in est["aviso"]
    assert "1" in rc._vistos  # no se vuelve a procesar mientras el servidor siga encendido


def test_no_guarda_registros_cuyo_retiro_ya_vencio(monkeypatch):
    guardados = []

    async def guardar(reg):
        guardados.append(reg)
        return True

    async def borrar(salida):
        return None

    monkeypatch.setattr(supabase_client, "guardar_registro_huesped", guardar)
    monkeypatch.setattr(supabase_client, "borrar_registros_huespedes_antes", borrar)
    monkeypatch.setenv("ZAFIRO_CORREO_USUARIO", "ella@example.com")
    monkeypatch.setenv("ZAFIRO_CORREO_CLAVE", "x")
    rc._vistos.clear()
    marcados = []
    monkeypatch.setattr(rc, "_marcar_procesados", lambda uids, leido=True: (marcados.extend(uids), len(uids))[1])
    # correo viejo: estadía terminada en enero de 2026 (hoy real es posterior)
    viejo = _correo(fecha=datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)).replace(b"jue 31 dic", b"vie 2 ene").replace(b"dom 3 ene", b"lun 5 ene")
    monkeypatch.setattr(rc, "_leer_imap", lambda vistos: [("5", viejo)])
    asyncio.run(rc.sincronizar())
    assert guardados == [] and marcados == ["5"]


def test_se_conserva_un_registro_futuro_y_uno_de_hace_pocos_dias(monkeypatch):
    from datetime import timedelta
    hoy = datetime.now(rc.ZONA_CR).date()
    nombres = ["lun", "mar", "mie", "jue", "vie", "sab", "dom"]
    meses = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]

    def texto_para(entrada):
        salida = entrada + timedelta(days=3)
        f = lambda d: f"{nombres[d.weekday()]} {d.day} {meses[d.month - 1]}"
        return TEXTO.replace("jue 31 dic → dom 3 ene", f"{f(entrada)} → {f(salida)}")

    guardados = []

    async def guardar(reg):
        guardados.append(reg["entrada"])
        return True

    async def borrar(entrada):
        guardados.append(("limite", entrada))

    monkeypatch.setattr(supabase_client, "guardar_registro_huesped", guardar)
    monkeypatch.setattr(supabase_client, "borrar_registros_huespedes_antes", borrar)
    monkeypatch.setenv("ZAFIRO_CORREO_USUARIO", "ella@example.com")
    monkeypatch.setenv("ZAFIRO_CORREO_CLAVE", "x")
    rc._vistos.clear()
    monkeypatch.setattr(rc, "_marcar_procesados", lambda uids, leido=True: len(uids))
    ahora = datetime.now(timezone.utc)
    futuro, reciente, viejo = hoy + timedelta(days=40), hoy - timedelta(days=5), hoy - timedelta(days=9)
    monkeypatch.setattr(rc, "_leer_imap", lambda vistos: [
        ("1", _correo(texto_para(futuro), fecha=ahora)), ("2", _correo(texto_para(reciente), fecha=ahora)), ("3", _correo(texto_para(viejo), fecha=ahora))])
    asyncio.run(rc.sincronizar())
    assert sorted(x for x in guardados if isinstance(x, str)) == sorted([futuro.isoformat(), reciente.isoformat()])
    assert ("limite", (hoy - timedelta(days=7)).isoformat()) in guardados


def test_horas_programadas_y_proxima_lectura(monkeypatch):
    monkeypatch.delenv("ZAFIRO_CORREO_HORAS", raising=False)
    assert rc.horas_programadas() == [7, 19]
    # 06:30 en Costa Rica (12:30 UTC) -> hoy 7:00; 08:00 -> hoy 19:00; 20:00 -> mañana 7:00
    assert rc.proxima_lectura(datetime(2026, 12, 31, 12, 30, tzinfo=timezone.utc)).isoformat() == "2026-12-31T07:00:00-06:00"
    assert rc.proxima_lectura(datetime(2026, 12, 31, 14, 0, tzinfo=timezone.utc)).isoformat() == "2026-12-31T19:00:00-06:00"
    assert rc.proxima_lectura(datetime(2027, 1, 1, 2, 0, tzinfo=timezone.utc)).isoformat() == "2027-01-01T07:00:00-06:00"
    monkeypatch.setenv("ZAFIRO_CORREO_HORAS", "6, 12,xx,30")
    assert rc.horas_programadas() == [6, 12]


ASUNTO_CORREGIDO = "Registro corregido · Casa Oasis Apto #2 · jue 31 dic"


def _texto_corregido():
    t = TEXTO.replace("llenó el registro", "corrigió el registro").replace("AAA111", "BBB222 Y CCC333")
    assert "corrigió el registro" in t and "BBB222" in t
    return t


def test_registro_corregido_se_interpreta_y_se_marca_como_corregido():
    r = rc.parsear_mensaje(_correo(_texto_corregido(), asunto=ASUNTO_CORREGIDO))
    assert r["datos"]["corregido"] is True
    assert r["datos"]["placa"] == "BBB222 Y CCC333"
    assert r["datos"]["quien_lleno"] == "Alonso Ejemplo Uno"
    assert r["clave"] == "villa-verde|oasis2|2026-12-31|2027-01-03"  # misma clave: la corrección reemplaza al original
    assert rc.parsear_mensaje(_correo())["datos"]["corregido"] is False


def test_si_original_y_correccion_llegan_juntos_gana_la_correccion(monkeypatch):
    guardados = []

    async def guardar(reg):
        guardados.append(reg)
        return True

    async def borrar(limite):
        return None

    monkeypatch.setattr(supabase_client, "guardar_registro_huesped", guardar)
    monkeypatch.setattr(supabase_client, "borrar_registros_huespedes_antes", borrar)
    monkeypatch.setenv("ZAFIRO_CORREO_USUARIO", "ella@example.com")
    monkeypatch.setenv("ZAFIRO_CORREO_CLAVE", "abcd efgh ijkl mnop")
    rc._vistos.clear()
    monkeypatch.setattr(rc, "_marcar_procesados", lambda uids, leido=True: len(uids))
    corregido = _correo(_texto_corregido(), fecha=datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc), asunto=ASUNTO_CORREGIDO)
    # Gmail puede devolverlos en cualquier orden: el correo más reciente debe guardarse al final.
    monkeypatch.setattr(rc, "_leer_imap", lambda vistos: [("9", corregido), ("4", _correo())])
    est = asyncio.run(rc.sincronizar())
    assert est["ultimo_error"] is None and est["guardados"] == 2
    assert guardados[-1]["datos"]["placa"] == "BBB222 Y CCC333" and guardados[-1]["datos"]["corregido"] is True


def test_listado_muestra_solo_el_registro_mas_reciente_por_casa_y_entrada(monkeypatch):
    filas = [
        {"clave": "a|u|2027-01-05|2027-01-08", "property_id": "a", "unit_id": "u", "entrada": "2027-01-05", "recibido_en": "2026-12-20T10:00:00+00:00"},
        {"clave": "a|u|2027-01-05|2027-01-07", "property_id": "a", "unit_id": "u", "entrada": "2027-01-05", "recibido_en": "2026-12-28T10:00:00+00:00"},
        {"clave": "sin-casa||2027-01-05|2027-01-07", "property_id": "", "unit_id": "", "entrada": "2027-01-05", "recibido_en": "2026-12-21T10:00:00+00:00"},
    ]

    async def listar(desde, antes):
        return filas

    monkeypatch.setattr(supabase_client, "listar_registros_huespedes", listar)
    monkeypatch.setattr(rc.ical_calendarios, "_verificar_lectura", lambda k: None)
    out = asyncio.run(rc.listar_registros(desde="2027-01-01", dias=14, x_admin_key="x"))["registros"]
    claves = sorted(f["clave"] for f in out)
    assert claves == ["a|u|2027-01-05|2027-01-07", "sin-casa||2027-01-05|2027-01-07"]


HTML_PAGO = (
    "<html><body><table><tr><td>Cobros</td></tr><tr><td><h1>Una reserva sin pagar</h1>"
    "<p><b>Praia 37 · 2BR · Huésped Ejemplo</b></p><p>Falta <b>USD 679,65</b> · VRBO</p>"
    "<p>Llega en 4 días (4 ene)</p><p>Mandale el link de pago por WhatsApp o por correo.</p>"
    "<a href='#'>Ver en el calendario</a></td></tr></table></body></html>"
)
ASUNTO_PAGO = "Falta el pago · Praia 37 · 2BR · Huésped Ejemplo · llega en 4 días"
FECHA_PAGO = datetime(2026, 12, 31, 20, 0, tzinfo=timezone.utc)  # 2:00 p.m. en Costa Rica


def _correo_pago(html=HTML_PAGO, asunto=ASUNTO_PAGO):
    return _correo("Tu cliente de correo no muestra HTML.", html=html, fecha=FECHA_PAGO, asunto=asunto)


def test_parsear_pago_lee_casa_huesped_monto_canal_y_fecha():
    items = rc.parsear_pago(_correo_pago())
    assert len(items) == 1
    p = items[0]
    assert (p["property_id"], p["unit_id"]) == ("praia", "praia37")
    assert p["casa"] == "Praia 37 · 2BR" and p["huesped"] == "Huésped Ejemplo"
    assert p["monto"] == 679.65 and p["moneda"] == "USD" and p["canal"] == "VRBO"
    assert p["entrada"] == "2027-01-04"
    assert p["clave"] == "pago|praia|praia37|2027-01-04|huesped-ejemplo"


def test_parsear_pago_sin_entender_el_cuerpo_usa_el_asunto():
    items = rc.parsear_pago(_correo_pago(html="<p>Formato nuevo que no se entiende</p>"))
    assert len(items) == 1 and items[0]["monto"] is None and items[0]["entrada"] == "2027-01-04"
    assert rc.parsear_pago(_correo_pago(html="<p>nada</p>", asunto="Otro asunto")) == []


def test_monto_acepta_coma_y_punto_decimal():
    assert rc._monto("679,65") == 679.65 and rc._monto("1.234,50") == 1234.5 and rc._monto("1,234.50") == 1234.5
    assert rc._monto("1.234") == 1234.0 and rc._monto("890.00") == 890.0 and rc._monto("890") == 890.0


def test_clasificar_asunto():
    c = rc.clasificar_asunto
    assert c("Registro recibido · Casa X · jue 31 dic") == "registro" and c("Registro corregido · Casa X") == "registro"
    assert c(ASUNTO_PAGO) == "pago"
    assert c("Reserva nueva · Casa Mistica · vie, 29 ene 2027 · Directa") == "reserva_nueva"
    assert c("Tenemos una nueva reserva de Owner.") == "reserva_nueva"
    assert c("Falta la entrada de 2 llegadas de hoy o mañana") == "falta_entrada"
    assert c("Cualquier otra cosa") == "sin_identificar" and c("") == "sin_identificar"


def test_sincronizar_procesa_lo_conocido_y_avisa_de_lo_desconocido(monkeypatch):
    async def guardar(reg):
        return True

    async def nada(*a, **k):
        return None

    monkeypatch.setattr(supabase_client, "guardar_registro_huesped", guardar)
    monkeypatch.setattr(supabase_client, "borrar_registros_huespedes_antes", nada)
    monkeypatch.setenv("ZAFIRO_CORREO_USUARIO", "ella@example.com")
    monkeypatch.setenv("ZAFIRO_CORREO_CLAVE", "x")
    rc._vistos.clear()
    llamadas = []
    monkeypatch.setattr(rc, "_marcar_procesados", lambda uids, leido=True: (llamadas.append((list(uids), leido)), len(uids))[1])
    hoy = datetime.now(timezone.utc)
    reciente = lambda asunto: _correo("texto", fecha=hoy, asunto=asunto)
    mensajes = [
        ("1", _correo()),
        ("2", _correo_pago()),
        ("3", reciente("Reserva nueva · Casa Mistica · vie, 29 ene 2027 · Directa")),
        ("4", reciente("Falta la entrada de 2 llegadas de hoy o mañana")),
        ("5", reciente("Algo que nunca vi")),
        ("6", _correo(fecha=datetime(2025, 1, 2, 12, 0, tzinfo=timezone.utc), asunto="Algo viejo que nunca vi")),
    ]
    monkeypatch.setattr(rc, "_leer_imap", lambda vistos: mensajes)
    est = asyncio.run(rc.sincronizar())
    assert est["ultimo_error"] is None and est["guardados"] == 1 and est["pagos_guardados"] == 1
    assert llamadas[0] == (["1", "2"], True)  # registro y pago: etiqueta de procesado y leídos
    assert len(PAGOS) == 1 and PAGOS[0]["entrada"] == "2027-01-04"
    tipos = sorted(a["tipo"] for a in AVISOS)
    assert tipos == ["sin_identificar"]  # «falta la entrada» y el correo viejo se etiquetan en silencio, sin aviso
    assert sorted(SIN_ID) == ["5", "6"]  # los desconocidos quedan con la etiqueta aparte
    assert (["3", "4"], False) in llamadas  # la reserva nueva y «falta la entrada» se etiquetan sin marcarlos como leídos


def test_si_no_se_puede_guardar_el_aviso_no_se_etiqueta_y_se_avisa(monkeypatch):
    async def nada(*a, **k):
        return None

    async def falla(a):
        return False

    monkeypatch.setattr(supabase_client, "guardar_aviso_correo", falla)
    monkeypatch.setattr(supabase_client, "borrar_registros_huespedes_antes", nada)
    monkeypatch.setenv("ZAFIRO_CORREO_USUARIO", "ella@example.com")
    monkeypatch.setenv("ZAFIRO_CORREO_CLAVE", "x")
    rc._vistos.clear()
    monkeypatch.setattr(rc, "_marcar_procesados", lambda uids, leido=True: len(uids))
    monkeypatch.setattr(rc, "_leer_imap", lambda vistos: [("5", _correo("texto", fecha=datetime.now(timezone.utc), asunto="Algo que nunca vi"))])
    est = asyncio.run(rc.sincronizar())
    assert SIN_ID == [] and "avisos_correo" in (est["aviso"] or "")
    assert "5" not in rc._vistos  # se vuelve a leer en la próxima lectura, aunque el servidor siga encendido


def test_descartar_pendiente_valida_la_clave(monkeypatch):
    from fastapi import HTTPException
    borrados = []

    async def borrar_pago(c):
        borrados.append(c)
        return True

    monkeypatch.setattr(rc.ical_calendarios, "_verificar_lectura", lambda k: None)
    monkeypatch.setattr(supabase_client, "borrar_pago_pendiente", borrar_pago)
    assert asyncio.run(rc.descartar_pendiente(rc.DescartarPendiente(clave="pago|praia|praia37|2027-01-04|x"), x_admin_key="k")) == {"ok": True}
    assert borrados == ["pago|praia|praia37|2027-01-04|x"]
    with pytest.raises(HTTPException) as e:
        asyncio.run(rc.descartar_pendiente(rc.DescartarPendiente(clave="registro|x"), x_admin_key="k"))
    assert e.value.status_code == 400


def test_si_no_se_puede_guardar_el_pago_no_se_pierde_y_se_reintenta(monkeypatch):
    async def nada(*a, **k):
        return None

    intentos = []

    async def guardar_pago(p):
        intentos.append(p)
        return len(intentos) > 1  # la primera lectura falla (falta la tabla); la segunda ya puede guardar

    monkeypatch.setattr(supabase_client, "guardar_pago_pendiente", guardar_pago)
    monkeypatch.setattr(supabase_client, "borrar_registros_huespedes_antes", nada)
    monkeypatch.setenv("ZAFIRO_CORREO_USUARIO", "ella@example.com")
    monkeypatch.setenv("ZAFIRO_CORREO_CLAVE", "x")
    rc._vistos.clear()
    marcados = []
    monkeypatch.setattr(rc, "_marcar_procesados", lambda uids, leido=True: (marcados.extend(uids), len(uids))[1])
    monkeypatch.setattr(rc, "_leer_imap", lambda vistos: [(u, c) for u, c in [("2", _correo_pago())] if u not in vistos])
    est = asyncio.run(rc.sincronizar())
    assert "pagos_pendientes" in (est["aviso"] or "") and marcados == [] and "2" not in rc._vistos
    est = asyncio.run(rc.sincronizar())
    assert est["pagos_guardados"] == 1 and marcados == ["2"] and "2" in rc._vistos


def test_listado_de_pendientes_oculta_los_avisos_de_falta_la_entrada(monkeypatch):
    async def pagos(desde):
        return []

    async def avisos(desde):
        return [
            {"clave": "aviso|a", "tipo": "falta_entrada", "asunto": "Falta la entrada de una llegada de hoy o mañana", "recibido_en": "2026-12-29T15:00:00+00:00"},
            {"clave": "aviso|b", "tipo": "sin_identificar", "asunto": "Algo que nunca vi", "recibido_en": "2026-12-30T15:00:00+00:00"},
        ]

    monkeypatch.setattr(rc.ical_calendarios, "_verificar_lectura", lambda k: None)
    monkeypatch.setattr(supabase_client, "listar_pagos_pendientes", pagos)
    monkeypatch.setattr(supabase_client, "listar_avisos_correo", avisos)
    r = asyncio.run(rc.listar_pendientes("x"))
    assert [a["clave"] for a in r["avisos"]] == ["aviso|b"] and r["avisos_disponibles"] is True


# ---- Formato con secciones (HUÉSPEDES / CONTACTO / CONTRATO), sin etiquetas «Casa», «Fechas»... ----
HTML_SECCIONES = """<html><body><div class="wrap">
<h1>Lucía Ejemplo llenó el registro</h1>
<div class="sub"><span>Casa Levita</span> · <span>sáb 2 ene</span> <span>→</span> <span>mar 5 ene</span> · <span>2 adultos</span></div>
<div class="sec">Huéspedes</div>
<table>
<tr><td>1</td><td><div class="n">Lucía Ejemplo</div><div class="d">Pasaporte X1234567 · Estados Unidos</div></td></tr>
<tr><td>2</td><td><div class="n">Pedro Ejemplo</div><div class="d">Pasaporte 10000000001 · Brasil</div></td></tr>
</table>
<div class="sec">Contacto</div>
<table>
<tr><td><div class="l">Correo</div><div class="v"><a href="mailto:ejemplo@example.com">ejemplo@example.com</a></div></td></tr>
<tr><td><div class="l">Teléfono</div><div class="v">+15550000000</div></td></tr>
<tr><td><div class="l">Información adicional</div><div class="v">Arriving 3 pm</div></td></tr>
</table>
<div class="sec">Contrato</div>
<div>✓ Aceptado por <b>Lucía Ejemplo</b></div>
<p>Los documentos se borran solos del registro 30 días después de la salida; este correo no se borra.</p>
</div></body></html>"""


def _correo_html(html, asunto="Registro recibido · Casa Levita · sáb 2 ene"):
    m = EmailMessage()
    m["From"] = "Zafiro PM <info@zafiropm.com>"
    m["Subject"] = asunto
    m["Date"] = format_datetime(datetime(2027, 1, 2, 12, 9, tzinfo=timezone.utc))
    m.set_content(html, subtype="html")
    return m.as_bytes()


def _verificar_registro_secciones(r):
    assert r is not None
    assert r["casa"] == "Casa Levita" and r["entrada"] == "2027-01-02" and r["salida"] == "2027-01-05"
    d = r["datos"]
    assert d["personas"] == "2 adultos" and d["correo"] == "ejemplo@example.com" and d["telefono"] == "+15550000000"
    assert d["info_adicional"] == "Arriving 3 pm" and d["placa"] == "" and d["corregido"] is False
    assert d["quien_lleno"] == "Lucía Ejemplo" and d["contrato"].startswith("Aceptado por Lucía Ejemplo")
    assert d["huespedes"] == [
        {"nombre": "Lucía Ejemplo", "tipo_documento": "Pasaporte", "documento": "X1234567", "pais": "Estados Unidos"},
        {"nombre": "Pedro Ejemplo", "tipo_documento": "Pasaporte", "documento": "10000000001", "pais": "Brasil"},
    ]


def test_parsear_mensaje_formato_con_secciones_html():
    _verificar_registro_secciones(rc.parsear_mensaje(_correo_html(HTML_SECCIONES)))


def test_parsear_mensaje_formato_con_secciones_un_texto_por_nodo():
    # cada dato en su propio elemento en línea: el encabezado se parte en varias líneas
    html = HTML_SECCIONES.replace("<span>Casa Levita</span> · ", "<span>Casa</span> <span>Levita</span> · ")
    _verificar_registro_secciones(rc.parsear_mensaje(_correo_html(html)))


def test_parsear_mensaje_formato_con_secciones_texto_plano_y_sin_fila_vacia():
    texto = """Lucía Ejemplo llenó el registro
Casa Levita · sáb 2 ene → mar 5 ene · 2 adultos
HUÉSPEDES
1
Lucía Ejemplo
Pasaporte X1234567 · Estados Unidos
2
Pedro Ejemplo
Pasaporte 10000000001 · Brasil
CONTACTO
Correo
ejemplo@example.com
Teléfono
+15550000000
Información adicional
Arriving 3 pm
CONTRATO
✓ Aceptado por
Lucía Ejemplo
"""
    _verificar_registro_secciones(rc.parsear_mensaje(_correo(texto=texto, fecha=datetime(2027, 1, 2, 12, 9, tzinfo=timezone.utc), asunto="Registro recibido · Casa Levita · sáb 2 ene")))


def test_casa_con_punto_medio_en_el_nombre_y_registro_corregido_en_secciones():
    html = HTML_SECCIONES.replace("Lucía Ejemplo llenó el registro", "Lucía Ejemplo corrigió el registro").replace("Casa Levita", "Praia 37 · 2BR")
    r = rc.parsear_mensaje(_correo_html(html, asunto="Registro corregido · Praia 37 · 2BR · sáb 2 ene"))
    assert r["casa"] == "Praia 37 · 2BR" and r["property_id"] == "praia" and r["datos"]["corregido"] is True


def test_parsear_huesped_con_pais_despues_del_punto_medio():
    h = rc.parsear_huesped("Lucía Ejemplo · Pasaporte X1234567 · Estados Unidos")
    assert h == {"nombre": "Lucía Ejemplo", "tipo_documento": "Pasaporte", "documento": "X1234567", "pais": "Estados Unidos"}


def test_diagnostico_no_incluye_contenido():
    d = rc.diagnostico_formato(_correo_html("<p>Hola Lucía Ejemplo, correo ejemplo@example.com</p>"))
    assert "Lucía" not in d and "example" not in d and "flecha=False" in d and "partes=html" in d


def test_parsear_mensaje_secciones_nombre_en_otro_nodo_que_llenó_el_registro():
    # «<b>Nombre</b> llenó el registro» parte la línea: la casa no debe arrastrar ese texto (si no, queda sin property_id)
    html = HTML_SECCIONES.replace("<h1>Lucía Ejemplo llenó el registro</h1>", "<h1><b>Lucía Ejemplo</b> llenó el registro</h1>")
    r = rc.parsear_mensaje(_correo_html(html))
    assert r["casa"] == "Casa Levita"
    assert (r["property_id"], r["unit_id"]) == ("nosara-estates", "levita")
    assert r["clave"] == "nosara-estates|levita|2027-01-02|2027-01-05"


def test_parsear_mensaje_secciones_sin_llenó_el_registro_usa_el_ultimo_titulo_con_registro():
    texto = "Registro de huésped\nLucía\nllenó el registro\nCasa Levita · sáb 2 ene → mar 5 ene · 2 adultos\nHUÉSPEDES\n1\nLucía Ejemplo\nPasaporte X1 · Brasil\nCONTACTO\nCorreo\nejemplo@example.com\nCONTRATO\n✓ Aceptado por Lucía Ejemplo"
    m = EmailMessage()
    m["Subject"] = "Registro"
    m["Date"] = format_datetime(datetime(2027, 1, 2, 12, 9, tzinfo=timezone.utc))
    m.set_content(texto)
    assert rc.parsear_mensaje(m.as_bytes())["casa"] == "Casa Levita"


def test_listar_completa_property_de_registro_guardado_con_casa_con_texto_de_mas(monkeypatch):
    fila = {"clave": "x", "property_id": "", "unit_id": "", "casa": "Lucía Ejemplo llenó el registro Casa Levita",
            "entrada": "2027-01-02", "salida": "2027-01-05", "recibido_en": "2027-01-02T12:00:00+00:00", "datos": {}}

    async def listar(a, b):
        return [fila]
    monkeypatch.setattr(supabase_client, "listar_registros_huespedes", listar)
    monkeypatch.setattr(rc.ical_calendarios, "_verificar_lectura", lambda k: None)
    out = asyncio.run(rc.listar_registros(desde="2027-01-01", dias=14, x_admin_key="x"))["registros"]
    assert len(out) == 1 and (out[0]["property_id"], out[0]["unit_id"], out[0]["casa"]) == ("nosara-estates", "levita", "Casa Levita")

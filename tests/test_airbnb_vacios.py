import asyncio
import json
import pytest
from app import airbnb_vacios as av


def _html(pdp):
    estado = {"niobeClientData": [["x", {"data": {"presentation": {"y": 1}, "node": {"pdpPresentation": pdp}}}]]}
    return '<html><script id="data-deferred-state-0" type="application/json">' + json.dumps(estado) + "</script></html>"


def _desc(t):
    return {"content": {"localizedString": t}}


PDP = {
    "title": {"content": {"localizedString": "Skyhome con vistas a la montaña (6 millas) AC",
                          "source": "Skyhome Mountain & Park Views NearAirport(6mi) AC"}},
    "rules": {"groupItems": [
        {"title": "Reglas de la casa estándar", "items": [
            {"title": "Hasta 6 huéspedes", "id": "HOUSE_RULES_PERSON_CAPACITY"},
            {"title": "No se admiten mascotas", "id": "HOUSE_RULES_PETS"},
            {"title": "Prohibido fumar", "id": "HOUSE_RULES_SMOKING_ALLOWED"},
            {"title": "Está prohibido hacer fiestas o eventos", "id": "HOUSE_RULES_EVENTS_ALLOWED"}]},
        {"title": "Reglas adicionales del anfitrión", "items": [
            {"title": "Durante la estadía", "id": "HOUSE_RULES_ADDITIONAL_RULES",
             "description": _desc("Máximo 6 huéspedes.\nNo se admiten mascotas.\nProhibido fumar.\nNo se permiten fiestas ni eventos.\nPor favor, respeta las normas del condominio.")}]}]},
    "safetyAndProperty": {"groupItems": [{"title": "Dispositivos de seguridad", "items": [
        {"title": "Cámaras de seguridad en la parte exterior de la propiedad", "description": _desc("No hay cámaras dentro del departamento.")},
        {"title": "No hay alarma de monóxido de carbono"}, {"title": "Detector de humo instalado"}]}]},
    "location": {"seeAllLocationDetails": [
        {"id": "neighborhood", "title": "Tarcoles", "content": _desc("barrio")},
        {"id": "transit", "title": "Cómo desplazarse", "content": _desc("La mejor forma de llegar es en carro.")}]},
}


def test_extrae_politicas():
    p = av.extraer_politicas(_html(PDP))
    assert p["reglas_estandar"][0] == "Hasta 6 huéspedes" and len(p["reglas_estandar"]) == 4
    assert len(p["reglas_anfitrion"]) == 5
    assert p["seguridad"][0].startswith("Cámaras de seguridad") and "No hay cámaras dentro" in p["seguridad"][0]
    assert p["como_llegar"] == "La mejor forma de llegar es en carro."


def test_bloque_no_repite_reglas_del_anfitrion():
    b = av.armar_bloque_reglas(av.extraer_politicas(_html(PDP)))
    assert b.count("mascotas") == 1 and b.count("fumar") == 1
    assert "· Por favor, respeta las normas del condominio." in b
    assert "· Detector de humo instalado" in b and b.startswith(av.ETIQUETA_REGLAS)


def test_sin_datos_lanza_error():
    with pytest.raises(ValueError):
        av.extraer_politicas("<html></html>")
    with pytest.raises(ValueError):
        av.extraer_politicas(_html({"otra": 1}).replace("pdpPresentation", "otra"))


def test_aplica_solo_si_esta_vacio():
    pol = av.extraer_politicas(_html(PDP))
    vacia = {"id": "p", "name": "P", "units": []}
    nueva, ap = av.aplicar_vacios(vacia, pol)
    assert ap == ["reglas", "como_llegar"]
    assert nueva["publicInfo"]["rules"][0].startswith(av.ETIQUETA_REGLAS)
    assert nueva["requisitosCheckIn"]["detalle"] == "La mejor forma de llegar es en carro."
    assert "publicInfo" not in vacia  # no muta el original

    llena = {"id": "p", "name": "P", "rules": ["Al salir: apagar luces"],
             "publicInfo": {"rules": ["x"]}, "requisitosCheckIn": {"detalle": "Ya está"}}
    nueva2, ap2 = av.aplicar_vacios(llena, pol)
    assert ap2 == [] and nueva2 == llena


def test_como_llegar_desde_guia_cuenta_como_dato():
    p = {"guiaDigital": {"comoLlegar": "https://maps.app.goo.gl/x"}, "rules": ["a"]}
    assert av.faltantes(p) == {"reglas": False, "como_llegar": False}


def test_ids_anuncio():
    p = {"units": [{"listing": {"airbnbUrl": "https://www.airbnb.co.cr/rooms/123456?x=1"}}, {"listing": {}}, {"listing": {"airbnbUrl": "https://airbnb.com/rooms/123456"}}]}
    assert av._ids_anuncio(p) == ["123456"]


def test_completar_vacios_dry_run_y_aplicar(monkeypatch):
    asyncio.run(_completar(monkeypatch))


async def _completar(monkeypatch):
    pol_html = _html(PDP)
    filas = [
        {"id": "a", "datos": {"id": "a", "name": "A", "units": [{"listing": {"airbnbUrl": "https://www.airbnb.co.cr/rooms/111111"}}]}},
        {"id": "b", "datos": {"id": "b", "name": "B", "rules": ["x"], "requisitosCheckIn": {"detalle": "y"}, "units": []}},
        {"id": "c", "datos": {"id": "c", "name": "C", "units": []}},
    ]

    async def listar(): return filas
    async def leer(cliente, url): return pol_html
    guardadas = []
    async def guardar(prop, origen="admin"): guardadas.append(prop["id"])
    monkeypatch.setattr(av.supabase_client, "listar_propiedades_con_datos", listar)
    monkeypatch.setattr(av, "_leer", leer)
    monkeypatch.setattr(av.property_service, "guardar_y_reindexar_property", guardar)
    async def sin_espera(_): return None
    monkeypatch.setattr(av.asyncio, "sleep", sin_espera)

    r = await av.completar_vacios(False)
    assert [x["id"] for x in r["propiedades"]] == ["a", "c"]  # b está completa: ni se consulta
    assert r["propiedades"][0]["agregaria"] == ["reglas", "como_llegar", "titulos"]
    assert "link de Airbnb" in r["propiedades"][1]["error"]
    assert guardadas == []

    r = await av.completar_vacios(True)
    assert guardadas == ["a"] and r["guardadas"] == 1


def test_titulo_y_aplicar_titulos():
    pol = av.extraer_politicas(_html(PDP))
    assert pol["titulo"] == "Skyhome Mountain & Park Views NearAirport(6mi) AC"  # original, no la traducción
    prop = {"units": [
        {"id": "u1", "name": "Qbo 1422", "listing": {"airbnbUrl": "https://www.airbnb.co.cr/rooms/111111"}},
        {"id": "u2", "name": "Con titulo", "listing": {"airbnbUrl": "https://www.airbnb.co.cr/rooms/222222", "airbnbTitle": "Ya estaba"}},
        {"id": "u3", "name": "Sin link", "listing": {}},
    ]}
    nueva, nombres = av.aplicar_titulos(prop, {"111111": pol, "222222": pol})
    assert nombres == ["Qbo 1422"]
    assert nueva["units"][0]["listing"]["airbnbTitle"] == "Skyhome Mountain & Park Views NearAirport(6mi) AC"
    assert nueva["units"][1]["listing"]["airbnbTitle"] == "Ya estaba"
    assert "airbnbTitle" not in prop["units"][0]["listing"]  # no muta
    assert av._ids_sin_titulo(prop) == ["111111"]


def test_titulo_sin_source_usa_el_texto_mostrado():
    pdp = dict(PDP); pdp["title"] = {"content": {"localizedString": "Casa Y"}}
    assert av.extraer_politicas(_html(pdp))["titulo"] == "Casa Y"


def test_titulo_desde_etiqueta_title_si_falta_en_pdp():
    pdp = dict(PDP); pdp.pop("title")
    html = _html(pdp).replace("<html>", "<html><title>Casa X · 2 hab. - Apartamentos en Costa Rica - Airbnb</title>")
    assert av.extraer_politicas(html)["titulo"] == "Casa X · 2 hab."


def test_completar_solo_titulos_cuando_lo_demas_esta_completo(monkeypatch):
    llamadas = []
    filas = [{"id": "a", "datos": {"id": "a", "name": "A", "rules": ["x"], "requisitosCheckIn": {"detalle": "y"},
              "units": [{"id": "u1", "name": "U1", "listing": {"airbnbUrl": "https://www.airbnb.co.cr/rooms/111111"}},
                        {"id": "u2", "name": "U2", "listing": {"airbnbUrl": "https://www.airbnb.co.cr/rooms/222222"}}]}}]
    async def listar(): return filas
    async def leer(c, url): llamadas.append(url); return _html(PDP)
    guardadas = []
    async def guardar(p, origen="admin"): guardadas.append(p)
    async def sin_espera(_): return None
    monkeypatch.setattr(av.supabase_client, "listar_propiedades_con_datos", listar)
    monkeypatch.setattr(av, "_leer", leer)
    monkeypatch.setattr(av.property_service, "guardar_y_reindexar_property", guardar)
    monkeypatch.setattr(av.asyncio, "sleep", sin_espera)
    r = asyncio.run(av.completar_vacios(True))
    assert len(llamadas) == 2 and r["propiedades"][0]["agregaria"] == ["titulos"]
    g = guardadas[0]
    assert g["rules"] == ["x"] and "publicInfo" not in g
    assert all(u["listing"]["airbnbTitle"] for u in g["units"])


def test_guardar_property_deja_una_version(monkeypatch):
    from app import property_service as ps
    llamadas = []
    async def upsert(*a, **k): return True
    async def version(pid, datos, origen="admin"): llamadas.append((pid, origen)); return True
    async def nada(*a, **k): return None
    monkeypatch.setattr(ps.supabase_client, "upsert_property", upsert)
    monkeypatch.setattr(ps.supabase_client, "guardar_version_property", version)
    monkeypatch.setattr(ps.supabase_client, "borrar_chunks_de_property", nada)
    monkeypatch.setattr(ps, "_chunk", nada)
    try:
        asyncio.run(ps.guardar_y_reindexar_property({"id": "p1", "name": "P1"}, origen="airbnb"))
    except Exception:
        pass  # lo que sigue al respaldo (reindexado) no se prueba acá
    assert llamadas == [("p1", "airbnb")]

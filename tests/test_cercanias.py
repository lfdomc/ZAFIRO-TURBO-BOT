"""Pruebas de app/cercanias.py (cálculo, validación, texto y respuesta directa)."""
import asyncio

import pytest

from app import cercanias


def _lugar(i, cat, lat, lon, zona="jaco", **kw):
    return {"id": i, "nombre": f"Lugar {i}", "categoria": cat, "lat": lat, "lon": lon, "zona": zona, **kw}


LUGARES = [
    _lugar("a1", "aeropuerto", 9.9981, -84.2047, zona="general", tipo="Internacional"),
    _lugar("p1", "playa", 9.6117, -84.6293),
    _lugar("p2", "playa", 9.5611, -84.5854),
    _lugar("p3", "playa", 9.6541, -84.6636),
    _lugar("p4", "playa", 10.2287, -85.8375, zona="guanacaste"),
    _lugar("h1", "hospital_publico", 9.6085, -84.6227, tipo="Clínica"),
    _lugar("r1", "restaurante", 9.6110, -84.6156, nota="Comida típica"),
]
PIN = {"lat": 9.6059, "lon": -84.6157}


def test_haversine_un_grado_de_latitud():
    assert cercanias.haversine_km((9.0, -84.0), (10.0, -84.0)) == pytest.approx(111.19, abs=0.1)
    assert cercanias.haversine_km((9.6, -84.6), (9.6, -84.6)) == 0


def test_validar_catalogo_rechaza_errores_y_aparta_no_verificados():
    cat = {"lugares": [
        _lugar("ok", "playa", 9.6, -84.6),
        _lugar("ok", "playa", 9.6, -84.6),                     # id repetido
        _lugar("mal", "volcan", 9.6, -84.6),                   # categoría inválida
        _lugar("signo", "playa", 9.6, 84.6),                   # longitud con el signo al revés
        _lugar("txt", "playa", "abc", -84.6),                  # no numérico
        _lugar("dudoso", "playa", 9.7, -84.7, verificado=False),
        {"id": "", "nombre": "", "categoria": "playa", "lat": 9.6, "lon": -84.6},
    ]}
    validos, errores = cercanias.validar_catalogo(cat)
    assert [l["id"] for l in validos] == ["ok"]
    assert len(errores) == 5
    assert any("fuera de Costa Rica" in e for e in errores)


def test_validar_pines():
    ok, err = cercanias.validar_pines({"praia": {"lat": 9.6, "lon": -84.6}, "x": {"lat": 9.6, "lon": 84.6}, "y": "z"})
    assert list(ok) == ["praia"] and len(err) == 2
    assert cercanias.validar_pines(None)[0] == {}


def test_calcular_bloque_ordena_y_respeta_topes():
    b = cercanias.calcular_bloque(PIN, LUGARES, "2026-12-21")
    assert b["metodo"] == "linea_recta" and b["fecha"] == "2026-12-21"
    playas = next(c for c in b["categorias"] if c["id"] == "playa")["items"]
    assert [i["id"] for i in playas] == ["p1", "p2", "p3"]          # Jacó 1,6 km, Hermosa ~6 km, Herradura ~7,5 km; tope 3: la de Guanacaste queda fuera
    assert [i["km"] for i in playas] == sorted(i["km"] for i in playas)
    assert all(isinstance(i["km"], float) for i in playas)
    assert cercanias.calcular_bloque({"lat": 0, "lon": 0}, LUGARES) is None
    assert cercanias.calcular_bloque(PIN, []) is None


def test_textos_chunks():
    b = cercanias.calcular_bloque(PIN, LUGARES, "2026-12-21")
    textos = cercanias.textos_chunks_propiedad("Casa Praia", b)
    assert any(t.startswith("Casa Praia — Cercanías, playas") and "Lugar p1 a 1,6 km" in t for t in textos)
    assert all("en línea recta" in t for t in textos)
    zonas = cercanias.textos_chunks_zona(LUGARES)
    assert any(t.startswith("Zona Jacó") and "Lugar a1" in t for t in zonas)          # aeropuertos "general" entran en todas
    assert any(t.startswith("Zona Guanacaste") and "Lugar p4" in t for t in zonas)
    assert not any("Zona Nosara" in t and "Lugar p1" in t for t in zonas)


@pytest.mark.parametrize("texto,cats,dist,zona,merc", [
    ("¿Qué tan lejos está el aeropuerto de Casa Praia?", ["aeropuerto"], True, None, False),
    ("a cuántos km queda el hospital", ["hospital_publico", "hospital_privado"], True, None, False),
    ("restaurantes en Jacó", ["restaurante"], False, "jaco", False),
    ("Qué hay cerca de la playa de Tamarindo", ["playa"], True, "guanacaste", False),
    ("¿A qué hora es el check-in?", [], False, None, False),
    ("mercadeo casa Praia 43 pregunta si hay playas cerca", ["playa"], True, None, True),
    ("playas en Jacó y Nosara", ["playa"], False, None, False),                      # dos zonas: no se adivina
])
def test_interpretar(texto, cats, dist, zona, merc):
    q = cercanias.interpretar(texto)
    assert (q["categorias"], q["distancia"], q["zona"], q["mercadeo"]) == (cats, dist, zona, merc)


@pytest.fixture
def falso_supabase(monkeypatch):
    estado = {"props": {}, "config": {}, "upserts": [], "borrados": [], "chunks": []}

    async def obtener_property(pid):
        return estado["props"].get(pid)

    async def obtener_config(clave, default=None):
        return estado["config"].get(clave, default)

    async def listar():
        return [{"id": k, "nombre": v["name"], "zona": v.get("zone"), "datos": v} for k, v in estado["props"].items()]

    async def upsert_property(pid, nombre, grupo, zona, owner, datos):
        estado["upserts"].append((pid, datos))
        return True

    async def borrar(pid, cat):
        estado["borrados"].append((pid, cat))

    async def insertar(texto, pid):
        estado["chunks"].append((pid, texto))

    monkeypatch.setattr(cercanias.supabase_client, "obtener_property", obtener_property)
    monkeypatch.setattr(cercanias.supabase_client, "obtener_configuracion_general", obtener_config)
    monkeypatch.setattr(cercanias.supabase_client, "listar_propiedades_con_datos", listar)
    monkeypatch.setattr(cercanias.supabase_client, "upsert_property", upsert_property)
    monkeypatch.setattr(cercanias.supabase_client, "borrar_chunks_por_categoria", borrar)
    monkeypatch.setattr(cercanias, "_insertar", insertar)
    return estado


def run(coro):
    return asyncio.run(coro)


def test_responder_propiedad(falso_supabase):
    bloque = cercanias.calcular_bloque(PIN, LUGARES, "2026-12-21")
    falso_supabase["props"]["praia"] = {"name": "Casa Praia", "cercanias": bloque}
    r = run(cercanias.responder("¿Qué tan lejos está el aeropuerto de Casa Praia?", "praia"))
    assert "Casa Praia" in r and "Lugar a1" in r and "km" in r and "línea recta" in r and "Lugar p1" not in r
    resumen = run(cercanias.responder("qué hay cerca de la casa", "praia"))
    assert "Lugar p1" in resumen and "Lugar h1" in resumen
    # sin palabra de distancia, sin categoría, con "mercadeo" o sin bloque guardado: sigue el flujo normal
    assert run(cercanias.responder("¿hay playa?", "praia")) is None
    assert run(cercanias.responder("¿qué tan lejos queda el check-in?", "praia")) is None
    assert run(cercanias.responder("mercadeo praia playas cerca", "praia")) is None
    falso_supabase["props"]["otra"] = {"name": "Otra"}
    assert run(cercanias.responder("aeropuerto cerca", "otra")) is None


def test_responder_zona(falso_supabase):
    falso_supabase["config"]["lugaresCercanos"] = {"lugares": LUGARES, "pines": {}}
    r = run(cercanias.responder("restaurantes en Jacó", None))
    assert "Jacó, Herradura y Playa Hermosa" in r and "Lugar r1 (Comida típica)" in r
    assert run(cercanias.responder("restaurantes en Jacó", None, ["Casa A", "Casa B"])) is None
    assert run(cercanias.responder("restaurantes en Nosara", None)) is None           # sin lugares de esa zona
    assert run(cercanias.responder("restaurantes", None)) is None                      # sin zona


def test_recalcular_todas(falso_supabase):
    falso_supabase["config"]["lugaresCercanos"] = {"fecha": "2026-12-21", "lugares": LUGARES, "pines": {"praia": PIN}}
    falso_supabase["props"]["praia"] = {"name": "Casa Praia", "group": "jaco", "zone": "Jacó", "units": []}
    falso_supabase["props"]["sinpin"] = {"name": "Sin pin"}
    resumen = run(cercanias.recalcular_todas())
    assert resumen["propiedades"] == 1 and resumen["sin_pin"] == ["sinpin"] and resumen["fallidas"] == []
    pid, datos = falso_supabase["upserts"][0]
    assert pid == "praia" and datos["cercanias"]["fecha"] == "2026-12-21" and datos["units"] == []
    assert ("praia", "cercanias") in falso_supabase["borrados"] and (None, "cercanias") in falso_supabase["borrados"]
    assert any(p == "praia" for p, _ in falso_supabase["chunks"]) and any(p is None for p, _ in falso_supabase["chunks"])


def test_recalcular_sin_catalogo(falso_supabase):
    with pytest.raises(ValueError):
        run(cercanias.recalcular_todas())
